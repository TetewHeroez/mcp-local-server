import asyncio
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import patch

import psutil

from tools.latex import compiler as latex
from tools.system import jobs, node_cmd


class AsyncCommandTests(unittest.TestCase):
    def setUp(self) -> None:
        temp = self.enterContext(tempfile.TemporaryDirectory())
        self.root = Path(temp).resolve()
        self.project = self.root / "project"
        self.project.mkdir()
        self.source = self.project / "main.tex"
        self.source.touch()
        self.manager = jobs.JobManager(
            jobs_dir=self.root / "jobs", max_concurrent=1, ttl_hours=1,
        )
        self.enterContext(patch.object(jobs, "_JOB_MANAGER", self.manager))
        for module in ("security", "tools.latex.compiler", "tools.system.node_cmd"):
            self.enterContext(patch(f"{module}.get_allowed_dirs", return_value=[self.project]))
        for module in ("security", "tools.latex.compiler"):
            self.enterContext(patch(f"{module}.is_path_read_only", return_value=False))
        self.resolve_node = self.enterContext(patch.object(
            node_cmd, "_resolve_node_command", return_value=[sys.executable, "-c", "print(42)"],
        ))
        self.enterContext(patch.object(latex, "_locate_engine", return_value=sys.executable))
        self.enterContext(patch.object(latex, "_engine_info", return_value=("", "texlive", "")))
        self.compiler = self.enterContext(patch.object(
            latex, "_compiler_arguments",
            return_value=[
                sys.executable, "-c",
                "from pathlib import Path; Path('main.pdf').touch(); "
                "Path('main.synctex.gz').touch(); Path('main.log').touch()",
            ],
        ))

    def wait_for_result(self, job: dict) -> dict:
        self.assertIn(job["status"], {"queued", "running"})
        deadline = time.monotonic() + 10
        while time.monotonic() < deadline:
            status = jobs.job_status(job["job_id"])
            if status["status"] not in {"queued", "running"}:
                self.assertEqual(status["status"], "completed", status["error"])
                return jobs.job_result(job["job_id"])
            time.sleep(0.02)
        jobs.job_cancel(job["job_id"])
        self.fail("The worker did not finish in time.")

    def test_preview_and_invalid_requests_never_queue(self) -> None:
        with patch.object(self.manager, "submit") as submit, patch("subprocess.Popen") as popen:
            preview = asyncio.run(node_cmd.run_node_cmd(
                str(self.project), "npm", ["run", "build"], async_mode=True,
            ))
            self.assertFalse(preview["confirmed"])
            self.assertFalse(preview["executed"])
            self.assertNotIn("job_id", preview)
            with self.assertRaises(PermissionError):
                asyncio.run(node_cmd.run_node_cmd(
                    str(self.project), "npm", ["publish"], confirm=True, async_mode=True,
                ))
            for background, timeout in ((False, 111), (True, 301)):
                with self.assertRaises(ValueError):
                    asyncio.run(latex.compile_latex(
                        str(self.source), timeout_seconds=timeout, async_mode=background,
                    ))
            with patch("security.is_path_read_only", return_value=True):
                with self.assertRaises(PermissionError):
                    asyncio.run(latex.compile_latex(str(self.source), async_mode=True))
                with self.assertRaises(PermissionError):
                    asyncio.run(node_cmd.run_node_cmd(
                        str(self.project), "npm", ["list"], confirm=True, async_mode=True,
                    ))
            submit.assert_not_called()
            popen.assert_not_called()

    def test_confirmed_node_job_returns_structured_output(self) -> None:
        job = asyncio.run(node_cmd.run_node_cmd(
            str(self.project), "npm", ["run", "build"], confirm=True, async_mode=True,
        ))
        self.assertEqual(job["job_type"], "run_node_cmd")
        result = self.wait_for_result(job)["result"]
        self.assertEqual(result["exit_code"], 0)
        self.assertEqual(result["stdout"].strip(), "42")
        self.assertEqual(result["stderr"], "")
        self.assertFalse(result["truncated"])
        self.assertFalse(result["timed_out"])
        self.assertGreaterEqual(result["duration_seconds"], 0)

    def test_latex_job_preserves_diagnostics_and_synctex(self) -> None:
        job = asyncio.run(latex.compile_latex(
            str(self.source), timeout_seconds=300, async_mode=True,
        ))
        self.assertEqual(job["job_type"], "compile_latex")
        result = self.wait_for_result(job)["result"]
        self.assertEqual(result["status"], "success")
        self.assertEqual(result["errors"], [])
        self.assertEqual(result["warnings"], [])
        self.assertTrue(Path(result["pdf_path"]).is_file())
        self.assertTrue(Path(result["synctex_path"]).is_file())

    def test_cancel_stops_running_worker_and_prevents_latex_rerun(self) -> None:
        sleeper = [sys.executable, "-c", "import time; time.sleep(60)"]
        self.resolve_node.return_value = sleeper
        self.compiler.return_value = sleeper
        for request in (
            node_cmd.run_node_cmd(str(self.project), "npm", ["list"], confirm=True, async_mode=True),
            latex.compile_latex(str(self.source), runs=3, async_mode=True),
        ):
            with self.subTest(tool=request.__name__):
                started = threading.Event()
                registered = []
                original = jobs.JobContext.register_pid

                def register(context, pid):
                    original(context, pid)
                    if pid is not None:
                        registered.append(pid)
                        started.set()

                with patch.object(jobs.JobContext, "register_pid", register):
                    job = asyncio.run(request)
                    try:
                        self.assertTrue(started.wait(timeout=5))
                        self.assertTrue(psutil.pid_exists(registered[0]))
                    finally:
                        cancelled = jobs.job_cancel(job["job_id"])
                    self.assertEqual(cancelled["status"], "cancelled")
                    self.assertFalse(psutil.pid_exists(registered[0]))
                    self.assertFalse(jobs.job_result(job["job_id"])["ready"])
                    # A subsequent job waits for the cancelled worker to finish unwinding.
                    self.wait_for_result(self.manager.submit("sentinel", lambda ctx: {}))
                    self.assertEqual(len(registered), 1)

    def test_cancel_queued_commands_never_starts_processes(self) -> None:
        gate = threading.Event()
        blocker = self.manager.submit("blocker", lambda ctx: {"text": str(gate.wait(timeout=5))})
        with patch("subprocess.Popen") as popen:
            try:
                node = asyncio.run(node_cmd.run_node_cmd(
                    str(self.project), "npm", ["list"], confirm=True, async_mode=True,
                ))
                compile_job = asyncio.run(latex.compile_latex(str(self.source), async_mode=True))
                for job in (node, compile_job):
                    self.assertEqual(job["status"], "queued")
                    self.assertEqual(jobs.job_cancel(job["job_id"])["status"], "cancelled")
            finally:
                gate.set()
            self.wait_for_result(blocker)
            self.wait_for_result(self.manager.submit("sentinel", lambda ctx: {"text": "done"}))
            popen.assert_not_called()


if __name__ == "__main__":
    unittest.main()
