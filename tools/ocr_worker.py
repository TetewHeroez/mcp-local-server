import contextlib
import gc
import json
import os
import queue
import subprocess
import sys
import threading
import time
from collections import deque
from pathlib import Path
from typing import Any


class OCRWorkerError(RuntimeError):
    def __init__(self, message: str, is_oom: bool = False) -> None:
        super().__init__(message)
        self.is_oom = is_oom


class OCRWorkerTimeout(TimeoutError):
    pass


def is_oom_error(message: str) -> bool:
    if not isinstance(message, str):
        return False
    lowered = message.lower()
    return (
        "memoryerror" in lowered
        or "defaultcpuallocator" in lowered
        or "not enough memory" in lowered
        or "out of memory" in lowered
        or "cannot allocate memory" in lowered
    )


def make_profile(
    mode: str,
    lite: bool,
    max_batch_size: int,
    width_budget: int,
    num_workers: int,
    detector_limit_size: int | None,
    device: str,
    ignore_ruby: bool,
) -> dict[str, Any]:
    if mode not in {"full", "ocr_only"}:
        raise ValueError("OCR_MODE must be 'full' or 'ocr_only'.")
    if max_batch_size < 1 or width_budget < 1 or num_workers < 1:
        raise ValueError("OCR batch, width, and worker settings must be positive.")
    if detector_limit_size is not None and detector_limit_size < 1:
        raise ValueError("OCR_DETECTOR_LIMIT_SIZE must be positive when configured.")
    return {
        "mode": mode,
        "lite": lite,
        "max_batch_size": max_batch_size,
        "width_budget": width_budget,
        "num_workers": num_workers,
        "detector_limit_size": detector_limit_size,
        "device": device,
        "ignore_ruby": ignore_ruby,
    }


def fallback_profile(profile: dict[str, Any]) -> dict[str, Any]:
    detector_limit_size = profile["detector_limit_size"] or 1600
    return {
        **profile,
        "mode": "ocr_only",
        "lite": True,
        "max_batch_size": max(1, min(profile["max_batch_size"] // 2, 4)),
        "width_budget": max(1, profile["width_budget"] // 2),
        "num_workers": 1,
        "detector_limit_size": min(detector_limit_size, 1024),
    }


def profile_summary(profile: dict[str, Any]) -> str:
    return (
        f"{profile['mode']}, lite={profile['lite']}, "
        f"max_batch_size={profile['max_batch_size']}, "
        f"width_budget={profile['width_budget']}, "
        f"num_workers={profile['num_workers']}, "
        f"detector_limit_size={profile['detector_limit_size'] or 'default'}"
    )


def _terminate_descendants(pid: int) -> None:
    try:
        import psutil
    except ImportError:
        return
    try:
        descendants = psutil.Process(pid).children(recursive=True)
    except psutil.NoSuchProcess:
        return
    for child in descendants:
        try:
            child.terminate()
        except psutil.NoSuchProcess:
            pass
    _, alive = psutil.wait_procs(descendants, timeout=1)
    for child in alive:
        try:
            child.kill()
        except psutil.NoSuchProcess:
            pass


class OCRWorkerManager:
    def __init__(
        self,
        idle_seconds: float,
        max_pages: int,
        max_rss_mb: int,
        command: list[str] | None = None,
    ) -> None:
        if idle_seconds <= 0 or max_pages < 1 or max_rss_mb < 0:
            raise ValueError("Invalid OCR worker recycling configuration.")
        self.idle_seconds = idle_seconds
        self.max_pages = max_pages
        self.max_rss_bytes = max_rss_mb * 1024 * 1024
        self.command = command or [
            sys.executable,
            "-u",
            str(Path(__file__).resolve()),
        ]
        self._lock = threading.Lock()
        self._process: subprocess.Popen[str] | None = None
        self._responses: queue.Queue[str | None] | None = None
        self._stderr: deque[str] = deque(maxlen=32)
        self._profile_key: str | None = None
        self._pages_processed = 0
        self._last_used = 0.0
        self._idle_timer: threading.Timer | None = None
        self._stderr_lock = threading.Lock()
        self._stderr_done = threading.Event()
        self._stderr_done.set()

    def run(
        self,
        request: dict[str, Any],
        profile: dict[str, Any],
        timeout: float,
    ) -> str:
        profile_key = json.dumps(profile, sort_keys=True)
        with self._lock:
            if self._profile_key is not None and self._profile_key != profile_key:
                self._stop_worker_locked()
            process = self._ensure_worker_locked(profile_key)
            if process.stdin is None or self._responses is None:
                self._stop_worker_locked()
                raise OCRWorkerError("OCR worker pipes are unavailable.")
            self._cancel_idle_timer_locked()
            payload = {**request, "profile": profile}
            try:
                process.stdin.write(json.dumps(payload) + "\n")
                process.stdin.flush()
                response_line = self._responses.get(timeout=max(timeout, 0.01))
            except queue.Empty as exc:
                self._stop_worker_locked()
                raise OCRWorkerTimeout("OCR worker exceeded the time limit.") from exc
            except (BrokenPipeError, OSError) as exc:
                details = self._stderr_summary_locked()
                self._stop_worker_locked()
                message = details or "OCR worker stopped unexpectedly."
                raise OCRWorkerError(message, is_oom_error(message)) from exc
            if response_line is None:
                details = self._stderr_summary_locked()
                self._stop_worker_locked()
                message = details or "OCR worker exited before returning a result."
                raise OCRWorkerError(message, is_oom_error(message))
            try:
                response = json.loads(response_line)
            except json.JSONDecodeError as exc:
                details = self._stderr_summary_locked()
                self._stop_worker_locked()
                message = details or "OCR worker returned an invalid response."
                raise OCRWorkerError(message, is_oom_error(message)) from exc
            if not isinstance(response, dict) or not isinstance(response.get("ok"), bool):
                self._stop_worker_locked()
                raise OCRWorkerError("OCR worker returned an invalid response.")
            if not response["ok"]:
                message = str(response.get("error", "OCR worker failed"))
                is_oom = bool(response.get("oom")) or is_oom_error(message)
                self._stop_worker_locked()
                raise OCRWorkerError(message, is_oom)
            text = response.get("text")
            if not isinstance(text, str):
                self._stop_worker_locked()
                raise OCRWorkerError("OCR worker returned invalid text.")
            self._pages_processed += 1
            self._last_used = time.monotonic()
            if self._pages_processed >= self.max_pages or self._rss_limit_exceeded_locked():
                self._stop_worker_locked()
            else:
                self._schedule_idle_timer_locked()
            return text

    def close(self) -> None:
        with self._lock:
            self._stop_worker_locked()

    def status(self) -> dict[str, int | float | bool] | None:
        with self._lock:
            process = self._process
            if process is None or process.poll() is not None:
                return None
            status: dict[str, int | float | bool] = {
                "alive": True,
                "pages_processed": self._pages_processed,
            }
            try:
                import psutil

                status["rss_mb"] = round(
                    psutil.Process(process.pid).memory_info().rss / (1024 * 1024),
                    1,
                )
            except ImportError:
                pass
            except psutil.Error:
                pass
            return status

    def _ensure_worker_locked(self, profile_key: str) -> subprocess.Popen[str]:
        if self._process is not None and self._process.poll() is None:
            return self._process
        self._stop_worker_locked()
        try:
            process = subprocess.Popen(
                self.command,
                cwd=Path(__file__).resolve().parents[1],
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                encoding="utf-8",
                bufsize=1,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
        except OSError as exc:
            raise OCRWorkerError("Could not start the OCR worker.") from exc
        self._process = process
        self._profile_key = profile_key
        self._responses = queue.Queue()
        self._stderr = deque(maxlen=32)
        self._stderr_done = threading.Event()
        self._pages_processed = 0
        threading.Thread(
            target=self._read_stdout,
            args=(process, self._responses),
            daemon=True,
        ).start()
        threading.Thread(
            target=self._read_stderr,
            args=(process, self._stderr, self._stderr_lock, self._stderr_done),
            daemon=True,
        ).start()
        return process

    def _read_stdout(
        self,
        process: subprocess.Popen[str],
        responses: queue.Queue[str | None],
    ) -> None:
        if process.stdout is None:
            responses.put(None)
            return
        try:
            for line in process.stdout:
                responses.put(line.rstrip("\r\n"))
        except (OSError, ValueError):
            pass
        finally:
            responses.put(None)

    def _read_stderr(
        self,
        process: subprocess.Popen[str],
        stderr: deque[str],
        stderr_lock: threading.Lock,
        stderr_done: threading.Event,
    ) -> None:
        if process.stderr is None:
            stderr_done.set()
            return
        try:
            for line in process.stderr:
                with stderr_lock:
                    stderr.append(line.strip()[:2000])
        except (OSError, ValueError):
            pass
        finally:
            stderr_done.set()

    def _stderr_summary_locked(self) -> str:
        if self._process is not None and self._process.poll() is not None:
            self._stderr_done.wait(timeout=1)
        with self._stderr_lock:
            return " ".join(line for line in self._stderr if line)[-4000:]

    def _rss_limit_exceeded_locked(self) -> bool:
        if self.max_rss_bytes == 0 or self._process is None:
            return False
        try:
            import psutil

            rss = psutil.Process(self._process.pid).memory_info().rss
        except ImportError:
            return False
        except psutil.Error:
            return False
        return rss >= self.max_rss_bytes

    def _schedule_idle_timer_locked(self) -> None:
        self._cancel_idle_timer_locked()
        timer = threading.Timer(self.idle_seconds, self._expire_if_idle)
        timer.daemon = True
        self._idle_timer = timer
        timer.start()

    def _expire_if_idle(self) -> None:
        with self._lock:
            if self._process is None:
                return
            idle_for = time.monotonic() - self._last_used
            if idle_for >= self.idle_seconds:
                self._stop_worker_locked()
            else:
                self._schedule_idle_timer_locked()

    def _cancel_idle_timer_locked(self) -> None:
        timer = self._idle_timer
        self._idle_timer = None
        if timer is not None:
            timer.cancel()

    def _stop_worker_locked(self) -> None:
        self._cancel_idle_timer_locked()
        process = self._process
        self._process = None
        self._responses = None
        self._profile_key = None
        self._pages_processed = 0
        if process is None:
            return
        try:
            _terminate_descendants(process.pid)
        finally:
            try:
                if process.poll() is None:
                    process.terminate()
                    try:
                        process.wait(timeout=2)
                    except subprocess.TimeoutExpired:
                        process.kill()
                        process.wait()
            finally:
                for pipe in (process.stdin, process.stdout, process.stderr):
                    if pipe is not None:
                        try:
                            pipe.close()
                        except (OSError, ValueError):
                            pass


def _create_analyzer(profile: dict[str, Any]) -> tuple[Any, Any]:
    import torch
    from yomitoku import DocumentAnalyzer, OCR

    device_setting = profile["device"]
    if device_setting == "auto":
        device = "cuda" if torch.cuda.is_available() else "cpu"
    elif device_setting == "cpu":
        device = "cpu"
    elif device_setting == "cuda" or device_setting.startswith("cuda:"):
        if not torch.cuda.is_available():
            raise RuntimeError("OCR_DEVICE requests CUDA, but CUDA is unavailable.")
        device = device_setting
    else:
        raise ValueError("OCR_DEVICE must be 'auto', 'cpu', or 'cuda'.")

    lite = bool(profile["lite"])
    model_name = "parseq-tiny-dynw-v4" if lite else "parseq-middle-dynw-v5"
    text_recognizer = {
        "model_name": model_name,
        "device": device,
        "visualize": False,
        "dynamic_width": True,
        "batch_bucketing": True,
        "source_downscale": lite,
    }
    text_detector = {"device": device, "visualize": False}
    configs = {
        "text_detector": text_detector,
        "text_recognizer": text_recognizer,
    }
    if profile["mode"] == "full":
        analyzer = DocumentAnalyzer(
            configs={"ocr": configs},
            device=device,
            visualize=False,
            ignore_ruby=bool(profile["ignore_ruby"]),
            enable_dewarp=False,
        )
    else:
        analyzer = OCR(configs=configs, device=device, visualize=False)
    if profile["mode"] == "full":
        detector = analyzer.text_detector
        recognizer = analyzer.text_recognizer
    else:
        detector = analyzer.detector
        recognizer = analyzer.recognizer
    recognizer._cfg.data.max_batch_size = int(profile["max_batch_size"])
    recognizer._cfg.data.width_budget = int(profile["width_budget"])
    recognizer._cfg.data.num_workers = int(profile["num_workers"])
    detector_limit_size = profile["detector_limit_size"]
    if detector_limit_size is not None:
        detector._cfg.data.limit_size = int(detector_limit_size)
    return analyzer, torch


def _extract_text(result: Any, mode: str) -> str:
    if mode == "full":
        parts: list[str] = []
        for paragraph in getattr(result, "paragraphs", ()):
            text = getattr(paragraph, "contents", "")
            if isinstance(text, str) and text.strip():
                parts.append(text.strip())
        for table in getattr(result, "tables", ()):
            for cell in getattr(table, "cells", ()):
                text = getattr(cell, "contents", "")
                if isinstance(text, str) and text.strip():
                    parts.append(text.strip())
        return "\n".join(parts)
    return "\n".join(
        word.content
        for word in getattr(result, "words", ())
        if isinstance(getattr(word, "content", None), str)
        and word.content.strip()
    )


def _process_request(
    request: dict[str, Any],
    analyzer_state: dict[str, Any],
) -> str:
    import numpy as np
    import pypdfium2

    profile = request["profile"]
    profile_key = json.dumps(profile, sort_keys=True)
    if analyzer_state.get("profile_key") != profile_key:
        analyzer_state.clear()
        analyzer_state["analyzer"], analyzer_state["torch"] = _create_analyzer(profile)
        analyzer_state["profile_key"] = profile_key
    torch = analyzer_state["torch"]
    document = pypdfium2.PdfDocument(request["file_path"])
    rendered = None
    image = None
    try:
        page = document[int(request["page_number"]) - 1]
        try:
            bitmap = page.render(scale=int(request["dpi"]) / 72)
            try:
                rendered = np.array(bitmap.to_numpy(), copy=True)
            finally:
                bitmap.close()
        finally:
            page.close()
    finally:
        document.close()
    if rendered.ndim != 3 or rendered.shape[2] < 3:
        raise RuntimeError("The PDF renderer did not produce a color page image.")
    image = np.ascontiguousarray(rendered[:, :, :3])
    inference_mode = getattr(torch, "inference_mode", None)
    context = inference_mode() if inference_mode is not None else contextlib.nullcontext()
    try:
        with context:
            result = analyzer_state["analyzer"](image)
        if not result:
            return ""
        return _extract_text(result[0], profile["mode"])
    finally:
        del image
        del rendered
        gc.collect()
        if str(profile["device"]).startswith("cuda") and torch.cuda.is_available():
            torch.cuda.empty_cache()


def _worker_main() -> None:
    protocol_stdout = sys.stdout
    analyzer_state: dict[str, Any] = {}

    def exit_if_parent_gone() -> None:
        try:
            import psutil
        except ImportError:
            return
        parent_pid = os.getppid()
        while True:
            time.sleep(1)
            if not psutil.pid_exists(parent_pid):
                _terminate_descendants(os.getpid())
                os._exit(0)

    threading.Thread(target=exit_if_parent_gone, daemon=True).start()
    with contextlib.redirect_stdout(sys.stderr):
        for line in sys.stdin:
            try:
                request = json.loads(line)
                text = _process_request(request, analyzer_state)
                response = {"ok": True, "text": text}
            except Exception as exc:
                message = f"{type(exc).__name__}: {exc}"[:2000]
                response = {
                    "ok": False,
                    "error": message,
                    "oom": isinstance(exc, MemoryError) or is_oom_error(message),
                }
                analyzer_state.clear()
                gc.collect()
            protocol_stdout.write(json.dumps(response, ensure_ascii=True) + "\n")
            protocol_stdout.flush()


def main() -> None:
    _worker_main()


if __name__ == "__main__":
    main()
