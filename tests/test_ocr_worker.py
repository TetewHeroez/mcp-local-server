import asyncio
import io
import json
import os
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from typing import Any
from unittest.mock import patch

from tools.pdf.ocr_worker import (
    OCRWorkerError,
    OCRWorkerManager,
    OCRWorkerTimeout,
    _worker_main,
    fallback_profile,
    make_profile,
)


_RESPONDING_WORKER = """
import json
import sys
import time

for line in sys.stdin:
    request = json.loads(line)
    if request.get("sleep"):
        time.sleep(request["sleep"])
    if request.get("oom"):
        print(json.dumps({"ok": False, "error": "DefaultCPUAllocator: not enough memory", "oom": True}), flush=True)
    else:
        print(json.dumps({"ok": True, "text": "recognized"}), flush=True)
"""

_CRASHING_WORKER = """
import sys

sys.stderr.write("DefaultCPUAllocator: not enough memory\\n")
sys.stderr.flush()
"""

_NESTED_WORKER = """
import json
import subprocess
import sys

child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"])
for line in sys.stdin:
    print(json.dumps({"ok": True, "text": str(child.pid)}), flush=True)
"""


def _run_coroutine_synchronously(coroutine: Any) -> Any:
    try:
        coroutine.send(None)
    except StopIteration as completed:
        return completed.value
    finally:
        coroutine.close()
    raise AssertionError("Coroutine unexpectedly yielded.")


class _FakeLoop:
    @staticmethod
    def time() -> float:
        return time.monotonic()


class OCRWorkerManagerTests(unittest.TestCase):
    def setUp(self) -> None:
        self.started: list[subprocess.Popen[str]] = []
        self.real_popen = subprocess.Popen
        self.popen_patch = patch(
            "tools.pdf.ocr_worker.subprocess.Popen",
            side_effect=self._record_process,
        )
        self.popen_patch.start()
        self.addCleanup(self.popen_patch.stop)

    def _record_process(self, *args: Any, **kwargs: Any) -> subprocess.Popen[str]:
        process = self.real_popen(*args, **kwargs)
        self.started.append(process)
        return process

    def _manager(
        self,
        *,
        idle_seconds: float = 10,
        max_pages: int = 5,
        max_rss_mb: int = 0,
        command: list[str] | None = None,
    ) -> OCRWorkerManager:
        return OCRWorkerManager(
            idle_seconds=idle_seconds,
            max_pages=max_pages,
            max_rss_mb=max_rss_mb,
            command=command or [sys.executable, "-u", "-c", _RESPONDING_WORKER],
        )

    def _profile(self) -> dict[str, object]:
        return make_profile(
            mode="full",
            lite=True,
            max_batch_size=16,
            width_budget=4000,
            num_workers=1,
            detector_limit_size=None,
            device="cpu",
            ignore_ruby=False,
        )

    def test_recycles_after_max_pages(self) -> None:
        manager = self._manager(max_pages=1)
        self.addCleanup(manager.close)

        self.assertEqual(manager.run({}, self._profile(), 2), "recognized")
        first_process = self.started[-1]
        self.assertIsNotNone(first_process.poll())

        self.assertEqual(manager.run({}, self._profile(), 2), "recognized")
        self.assertEqual(len(self.started), 2)
        self.assertNotEqual(first_process.pid, self.started[-1].pid)

    def test_idle_worker_is_terminated(self) -> None:
        manager = self._manager(idle_seconds=0.1)
        self.addCleanup(manager.close)

        manager.run({}, self._profile(), 2)
        process = self.started[-1]
        deadline = time.monotonic() + 2
        while process.poll() is None and time.monotonic() < deadline:
            time.sleep(0.02)

        self.assertIsNotNone(process.poll())

    def test_rss_limit_terminates_worker(self) -> None:
        manager = self._manager(max_rss_mb=1)
        self.addCleanup(manager.close)

        manager.run({}, self._profile(), 2)

        self.assertIsNotNone(self.started[-1].poll())

    def test_recycling_terminates_worker_descendants(self) -> None:
        import psutil

        manager = self._manager(
            max_pages=1,
            command=[sys.executable, "-u", "-c", _NESTED_WORKER],
        )
        self.addCleanup(manager.close)

        child_pid = int(manager.run({}, self._profile(), 2))

        try:
            self.assertFalse(psutil.pid_exists(child_pid))
        finally:
            if psutil.pid_exists(child_pid):
                psutil.Process(child_pid).kill()

    def test_timeout_terminates_worker(self) -> None:
        manager = self._manager()
        self.addCleanup(manager.close)

        with self.assertRaises(OCRWorkerTimeout):
            manager.run({"sleep": 5}, self._profile(), 0.1)

        self.assertIsNotNone(self.started[-1].poll())

    def test_worker_oom_is_classified_and_terminated(self) -> None:
        manager = self._manager()
        self.addCleanup(manager.close)

        with self.assertRaises(OCRWorkerError) as error:
            manager.run({"oom": True}, self._profile(), 2)

        self.assertTrue(error.exception.is_oom)
        self.assertIsNotNone(self.started[-1].poll())

    def test_worker_crash_oom_is_classified_from_stderr(self) -> None:
        manager = self._manager(
            command=[sys.executable, "-u", "-c", _CRASHING_WORKER],
        )
        self.addCleanup(manager.close)

        with self.assertRaises(OCRWorkerError) as error:
            manager.run({}, self._profile(), 2)

        self.assertTrue(error.exception.is_oom)
        self.assertIn("DefaultCPUAllocator", str(error.exception))

    def test_worker_protocol_escapes_unicode_for_legacy_stdout_encoding(self) -> None:
        output_bytes = io.BytesIO()
        protocol_stdout = io.TextIOWrapper(output_bytes, encoding="cp1252")
        with patch("tools.pdf.ocr_worker.sys.stdin", io.StringIO("{}\n")), patch(
            "tools.pdf.ocr_worker.sys.stdout",
            protocol_stdout,
        ), patch(
            "tools.pdf.ocr_worker.sys.stderr",
            io.StringIO(),
        ), patch(
            "tools.pdf.ocr_worker._process_request",
            return_value="日本語",
        ), patch(
            "tools.pdf.ocr_worker.threading.Thread",
        ):
            _worker_main()
        protocol_stdout.flush()

        response = json.loads(output_bytes.getvalue().decode("cp1252"))
        self.assertEqual(response["text"], "日本語")

    def test_fallback_profile_reduces_resource_use(self) -> None:
        fallback = fallback_profile(self._profile())

        self.assertEqual(fallback["mode"], "ocr_only")
        self.assertTrue(fallback["lite"])
        self.assertLess(fallback["max_batch_size"], 16)
        self.assertLess(fallback["width_budget"], 4000)
        self.assertEqual(fallback["num_workers"], 1)

    def test_oom_retries_with_fallback_profile(self) -> None:
        from tools.pdf import reader as pdf

        profile = self._profile()

        async def immediate_to_thread(function: Any, *args: Any) -> Any:
            return function(*args)

        with patch.object(
            pdf._OCR_WORKER,
            "run",
            side_effect=[
                OCRWorkerError("DefaultCPUAllocator: not enough memory", True),
                "recovered",
            ],
        ) as run, patch.object(
            pdf.asyncio,
            "get_running_loop",
            return_value=_FakeLoop(),
        ), patch.object(
            pdf.asyncio,
            "to_thread",
            new=immediate_to_thread,
        ):
            async def run_fallback() -> tuple[str, bool, str | None]:
                return await pdf._run_ocr_with_fallback(
                    Path("document.pdf"),
                    1,
                    200,
                    profile,
                    _FakeLoop.time() + 10,
                )

            result = _run_coroutine_synchronously(run_fallback())

        self.assertEqual(result[0], "recovered")
        self.assertTrue(result[1])
        self.assertEqual(run.call_count, 2)
        self.assertEqual(run.call_args_list[1].args[1]["mode"], "ocr_only")


class ReadPdfTests(unittest.TestCase):
    def test_ocr_fallback_without_local_ai(self) -> None:
        from pypdf import PdfWriter
        from tools.pdf import reader as pdf

        with tempfile.TemporaryDirectory() as directory:
            target = Path(directory) / "scan.pdf"
            writer = PdfWriter()
            for _ in range(5):
                writer.add_blank_page(width=100, height=100)
            writer.write(str(target))

            for flag, status in (("false", "disabled"), ("true", "unavailable")):
                with (
                    self.subTest(flag=flag),
                    patch.dict(os.environ, ENABLE_LOCAL_AI_TOOLS=flag),
                    patch("importlib.util.find_spec", return_value=None) as find_spec,
                    patch.object(pdf, "resolve_safe_path", return_value=target),
                    patch.object(pdf, "OCR_MIN_TEXT_CHARS", 20),
                    patch("pypdf.PageObject.extract_text", side_effect=["", "abc", "", "", "Digital text " * 5]),
                    patch.object(pdf, "_get_cache_directory") as cache,
                    patch.object(pdf._OCR_WORKER, "run") as run,
                ):
                    result = asyncio.run(pdf.read_pdf(str(target), use_ocr="auto"))
                    self.assertEqual(result["ocr_skipped_pages"], [1, 2, 3, 4])
                    self.assertEqual(len(result["pages"]), 5)
                    self.assertEqual(result["pages"][1]["text"], "abc")
                    self.assertIn("Digital text", result["content"])
                    self.assertFalse(result["truncated"])
                    self.assertIsNone(result["ocr_engine"])
                    self.assertIn("render_pdf_page", result["warnings"][0])

                    error = asyncio.run(pdf.read_pdf(str(target), use_ocr="always"))
                    self.assertEqual(error["status"], status)
                    self.assertIn(r".\setup.ps1", error["error"])
                    if flag == "false":
                        self.assertIn("ENABLE_LOCAL_AI_TOOLS=true", error["error"])
                        find_spec.assert_not_called()
                    else:
                        self.assertIn("requirements-ai.txt", error["error"])
                    cache.assert_not_called()
                    run.assert_not_called()

    def test_never_ocr_preserves_structured_result(self) -> None:
        from pypdf import PdfWriter
        from tools.pdf.reader import read_pdf

        with tempfile.TemporaryDirectory() as directory:
            pdf_path = Path(directory) / "document.pdf"
            writer = PdfWriter()
            writer.add_blank_page(width=100, height=100)
            with pdf_path.open("wb") as file:
                writer.write(file)

            with patch("tools.pdf.reader.ocr_error", side_effect=AssertionError("Unexpected OCR check")), patch(
                "tools.pdf.reader.resolve_safe_path",
                return_value=pdf_path,
            ), patch(
                "tools.pdf.reader.asyncio.get_running_loop",
                return_value=_FakeLoop(),
            ):
                result = _run_coroutine_synchronously(
                    read_pdf(str(pdf_path), use_ocr="never")
                )

        self.assertEqual(
            result["pages"],
            [{"page": 1, "method": "text", "text": ""}],
        )
        self.assertIsNone(result["ocr_engine"])
        self.assertFalse(result["truncated"])
        self.assertEqual(result["content"], "")
        self.assertEqual(
            result["warnings"],
            ["No extractable text found on page 1."],
        )


if __name__ == "__main__":
    unittest.main()
