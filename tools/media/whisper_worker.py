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
from typing import Any, Callable

_REPO_ROOT = str(Path(__file__).resolve().parents[2])
if _REPO_ROOT not in sys.path:
    sys.path.insert(0, _REPO_ROOT)

ALLOWED_WHISPER_MODELS = (
    "base",
    "small",
    "medium",
    "large-v3-turbo",
    "large-v3",
)
ALLOWED_WHISPER_DEVICES = {"auto", "cpu", "cuda"}


class WhisperWorkerError(RuntimeError):
    def __init__(self, message: str, is_oom: bool = False) -> None:
        super().__init__(message)
        self.is_oom = is_oom


class WhisperWorkerCancelled(RuntimeError):
    pass


def is_whisper_oom_error(message: str) -> bool:
    if not isinstance(message, str):
        return False
    lowered = message.lower()
    return (
        "memoryerror" in lowered
        or "out of memory" in lowered
        or "not enough memory" in lowered
        or "cannot allocate memory" in lowered
        or "bad allocation" in lowered
        or "failed to allocate" in lowered
        or "cublas_status_alloc_failed" in lowered
    )


def resolve_whisper_device(device_setting: str) -> str:
    normalized = (device_setting or "auto").strip().lower()
    if normalized not in ALLOWED_WHISPER_DEVICES:
        raise ValueError("WHISPER_DEVICE must be 'auto', 'cpu', or 'cuda'.")
    if normalized != "auto":
        return normalized
    try:
        import ctranslate2

        if ctranslate2.get_cuda_device_count() > 0:
            return "cuda"
    except Exception:
        return "cpu"
    return "cpu"


def resolve_whisper_compute_type(compute_setting: str, resolved_device: str) -> str:
    normalized = (compute_setting or "auto").strip().lower()
    if normalized != "auto":
        return normalized
    return "int8_float16" if resolved_device == "cuda" else "int8"


def make_whisper_profile(
    model: str,
    device_setting: str,
    compute_setting: str,
    language: str,
    vad_filter: bool,
) -> dict[str, Any]:
    if model not in ALLOWED_WHISPER_MODELS:
        allowed_list = ", ".join(ALLOWED_WHISPER_MODELS)
        raise ValueError(f"Unsupported Whisper model '{model}'. Allowed: {allowed_list}.")
    resolved_device = resolve_whisper_device(device_setting)
    resolved_compute = resolve_whisper_compute_type(compute_setting, resolved_device)
    return {
        "model": model,
        "device": resolved_device,
        "compute_type": resolved_compute,
        "language": language,
        "vad_filter": bool(vad_filter),
    }


def whisper_profile_summary(profile: dict[str, Any]) -> str:
    return (
        f"model={profile.get('model')}, device={profile.get('device')}, "
        f"compute_type={profile.get('compute_type')}, "
        f"language={profile.get('language')}, vad_filter={profile.get('vad_filter')}"
    )


class WhisperWorkerManager:
    def __init__(
        self,
        idle_seconds: float = 60.0,
        stop_after_job: bool = True,
        command: list[str] | None = None,
    ) -> None:
        if idle_seconds <= 0:
            raise ValueError("WHISPER_WORKER_IDLE_SECONDS must be positive.")
        self.idle_seconds = idle_seconds
        self.stop_after_job = stop_after_job
        self.command = command or [
            sys.executable,
            "-u",
            str(Path(__file__).resolve()),
        ]
        self._lock = threading.Lock()
        self._process: subprocess.Popen[str] | None = None
        self._messages: queue.Queue[str | None] | None = None
        self._stderr: deque[str] = deque(maxlen=32)
        self._stderr_lock = threading.Lock()
        self._stderr_done = threading.Event()
        self._stderr_done.set()
        self._last_used = 0.0
        self._idle_timer: threading.Timer | None = None

    def run(
        self,
        request: dict[str, Any],
        profile: dict[str, Any],
        on_pid: Callable[[int | None], None] | None = None,
        on_progress: Callable[[dict[str, Any]], None] | None = None,
        cancel_event: threading.Event | None = None,
    ) -> dict[str, Any]:
        with self._lock:
            self._cancel_idle_timer_locked()
            process = self._ensure_worker_locked()
            if on_pid is not None:
                on_pid(process.pid)
            if process.stdin is None or self._messages is None:
                self._stop_worker_locked(on_pid)
                raise WhisperWorkerError("Whisper worker pipes are unavailable.")
            payload = {**request, "profile": profile}
            try:
                process.stdin.write(json.dumps(payload) + "\n")
                process.stdin.flush()
            except (BrokenPipeError, OSError) as exc:
                details = self._stderr_summary_locked()
                self._stop_worker_locked(on_pid)
                message = details or "Whisper worker stopped unexpectedly."
                raise WhisperWorkerError(message, is_whisper_oom_error(message)) from exc
            try:
                while True:
                    if cancel_event is not None and cancel_event.is_set():
                        self._stop_worker_locked(on_pid)
                        raise WhisperWorkerCancelled("Transcription job was cancelled.")
                    try:
                        raw_line = self._messages.get(timeout=0.25)
                    except queue.Empty:
                        if process.poll() is not None and self._messages.empty():
                            details = self._stderr_summary_locked()
                            self._stop_worker_locked(on_pid)
                            message = details or "Whisper worker exited before returning a result."
                            raise WhisperWorkerError(message, is_whisper_oom_error(message))
                        continue
                    if raw_line is None:
                        details = self._stderr_summary_locked()
                        self._stop_worker_locked(on_pid)
                        message = details or "Whisper worker exited before returning a result."
                        raise WhisperWorkerError(message, is_whisper_oom_error(message))
                    try:
                        message_obj = json.loads(raw_line)
                    except json.JSONDecodeError as exc:
                        details = self._stderr_summary_locked()
                        self._stop_worker_locked(on_pid)
                        message = details or "Whisper worker returned an invalid response."
                        raise WhisperWorkerError(message, is_whisper_oom_error(message)) from exc
                    if not isinstance(message_obj, dict):
                        self._stop_worker_locked(on_pid)
                        raise WhisperWorkerError("Whisper worker returned an invalid payload.")
                    event_type = message_obj.get("event")
                    if event_type == "progress":
                        if on_progress is not None:
                            progress_data = {
                                key: message_obj[key]
                                for key in (
                                    "percent",
                                    "last_timestamp",
                                    "duration",
                                    "segments_count",
                                    "language",
                                )
                                if key in message_obj
                            }
                            on_progress(progress_data)
                        continue
                    if not isinstance(message_obj.get("ok"), bool):
                        self._stop_worker_locked(on_pid)
                        raise WhisperWorkerError("Whisper worker returned an invalid result.")
                    if not message_obj["ok"]:
                        err_text = str(message_obj.get("error", "Whisper worker failed."))
                        is_oom = bool(message_obj.get("oom")) or is_whisper_oom_error(err_text)
                        self._stop_worker_locked(on_pid)
                        if is_oom:
                            err_text = (
                                f"Out of memory during transcription with profile "
                                f"({whisper_profile_summary(profile)}): {err_text}"
                            )
                        raise WhisperWorkerError(err_text, is_oom=is_oom)
                    self._last_used = time.monotonic()
                    if self.stop_after_job:
                        self._stop_worker_locked(on_pid)
                    else:
                        if on_pid is not None:
                            on_pid(None)
                        self._schedule_idle_timer_locked()
                    return message_obj
            except WhisperWorkerCancelled:
                raise
            except WhisperWorkerError:
                raise
            except Exception:
                self._stop_worker_locked(on_pid)
                raise

    def close(self) -> None:
        with self._lock:
            self._stop_worker_locked(None)

    def _ensure_worker_locked(self) -> subprocess.Popen[str]:
        if self._process is not None and self._process.poll() is None:
            return self._process
        self._stop_worker_locked(None)
        try:
            process = subprocess.Popen(
                self.command,
                cwd=Path(__file__).resolve().parents[2],
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                encoding="utf-8",
                bufsize=1,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
        except OSError as exc:
            raise WhisperWorkerError("Could not start the Whisper worker.") from exc
        self._process = process
        self._messages = queue.Queue()
        self._stderr = deque(maxlen=32)
        self._stderr_done = threading.Event()
        threading.Thread(
            target=self._read_stdout,
            args=(process, self._messages),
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
        messages: queue.Queue[str | None],
    ) -> None:
        if process.stdout is None:
            messages.put(None)
            return
        try:
            for line in process.stdout:
                messages.put(line.rstrip("\r\n"))
        except (OSError, ValueError):
            pass
        finally:
            messages.put(None)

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
            if time.monotonic() - self._last_used >= self.idle_seconds:
                self._stop_worker_locked(None)
            else:
                self._schedule_idle_timer_locked()

    def _cancel_idle_timer_locked(self) -> None:
        timer = self._idle_timer
        self._idle_timer = None
        if timer is not None:
            timer.cancel()

    def _stop_worker_locked(self, on_pid: Callable[[int | None], None] | None) -> None:
        self._cancel_idle_timer_locked()
        process = self._process
        self._process = None
        self._messages = None
        if on_pid is not None:
            on_pid(None)
        if process is None:
            return
        try:
            from tools.system.jobs import terminate_process_tree_by_pid

            terminate_process_tree_by_pid(process.pid)
            if process.poll() is None:
                try:
                    process.wait(timeout=2)
                except subprocess.TimeoutExpired:
                    process.kill()
                    process.wait(timeout=2)
            else:
                process.wait(timeout=0.5)
        finally:
            for pipe in (process.stdin, process.stdout, process.stderr):
                if pipe is not None:
                    try:
                        pipe.close()
                    except (OSError, ValueError):
                        pass


def _emit(stream: Any, payload: dict[str, Any]) -> None:
    stream.write(json.dumps(payload, ensure_ascii=True) + "\n")
    stream.flush()


def _transcribe_request(
    request: dict[str, Any],
    protocol_stdout: Any,
    model_state: dict[str, Any],
) -> dict[str, Any]:
    from faster_whisper import WhisperModel

    profile = request["profile"]
    model_key = json.dumps(
        {
            "model": profile["model"],
            "device": profile["device"],
            "compute_type": profile["compute_type"],
        },
        sort_keys=True,
    )
    if model_state.get("key") != model_key:
        model_state.clear()
        gc.collect()
        model_state["model"] = WhisperModel(
            profile["model"],
            device=profile["device"],
            compute_type=profile["compute_type"],
        )
        model_state["key"] = model_key
    model = model_state["model"]
    language_arg = None if profile["language"] == "auto" else profile["language"]
    segments_iter, info = model.transcribe(
        request["file_path"],
        language=language_arg,
        vad_filter=bool(profile["vad_filter"]),
    )
    duration = float(getattr(info, "duration", 0.0) or 0.0)
    detected_language = getattr(info, "language", None) or language_arg
    segments: list[dict[str, Any]] = []
    text_parts: list[str] = []
    last_emit = 0.0
    for segment in segments_iter:
        start = round(float(segment.start), 3)
        end = round(float(segment.end), 3)
        seg_text = str(segment.text or "").strip()
        segments.append({
            "start": start,
            "end": end,
            "text": seg_text,
        })
        if seg_text:
            text_parts.append(seg_text)
        now = time.monotonic()
        if (now - last_emit) >= 2.0 or len(segments) % 5 == 0:
            last_emit = now
            percent = (
                round(min(99.0, (end / duration) * 100.0), 1)
                if duration > 0
                else None
            )
            _emit(
                protocol_stdout,
                {
                    "event": "progress",
                    "percent": percent,
                    "last_timestamp": end,
                    "duration": round(duration, 3),
                    "segments_count": len(segments),
                    "language": detected_language,
                },
            )
    return {
        "event": "result",
        "ok": True,
        "language": detected_language,
        "duration": round(duration, 3),
        "segments": segments,
        "plain_text": "\n".join(text_parts),
        "model": profile["model"],
        "device": profile["device"],
        "compute_type": profile["compute_type"],
        "vad_filter": bool(profile["vad_filter"]),
    }


def _worker_main() -> None:
    protocol_stdout = sys.stdout
    model_state: dict[str, Any] = {}

    def exit_if_parent_gone() -> None:
        try:
            import psutil
        except ImportError:
            return
        parent_pid = os.getppid()
        while True:
            time.sleep(1)
            if not psutil.pid_exists(parent_pid):
                from tools.system.jobs import terminate_process_tree_by_pid

                terminate_process_tree_by_pid(os.getpid())
                os._exit(0)

    threading.Thread(target=exit_if_parent_gone, daemon=True).start()
    with contextlib.redirect_stdout(sys.stderr):
        for line in sys.stdin:
            try:
                request = json.loads(line)
                response = _transcribe_request(request, protocol_stdout, model_state)
            except Exception as exc:
                message = f"{type(exc).__name__}: {exc}"[:2000]
                response = {
                    "event": "result",
                    "ok": False,
                    "error": message,
                    "oom": isinstance(exc, MemoryError) or is_whisper_oom_error(message),
                }
                model_state.clear()
                gc.collect()
            _emit(protocol_stdout, response)


def main() -> None:
    _worker_main()


if __name__ == "__main__":
    main()
