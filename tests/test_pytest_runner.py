import asyncio
import os
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

import config
from tools import register_tools
from tools.system import jobs, pytest_runner


class _ToolRegistry:
    def __init__(self) -> None:
        self.tools: dict[str, object] = {}

    def tool(self, description: str = "", annotations=None):
        def register(function):
            self.tools[function.__name__] = function
            return function

        return register


def _fake_popen(
    returncode: int = 0,
    stdout: str = "2 passed in 0.12s\n",
    stderr: str = "",
    timeout_once: bool = False,
) -> MagicMock:
    proc = MagicMock()
    proc.pid = 43210
    proc.returncode = returncode
    proc.stdout = MagicMock()
    proc.stderr = MagicMock()

    if timeout_once:
        def communicate(timeout=None):
            if not getattr(communicate, "called", False):
                communicate.called = True
                raise subprocess.TimeoutExpired(cmd=["pytest"], timeout=timeout or 1)
            return stdout, stderr

        proc.communicate.side_effect = communicate
    else:
        proc.communicate.return_value = (stdout, stderr)
    return proc


class PytestRunnerTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.project = self.temp / "project"
        self.tests_dir = self.project / "tests"
        self.tests_dir.mkdir(parents=True)
        self.test_file = self.tests_dir / "test_sample.py"
        self.test_file.write_text("def test_ok():\n    assert True\n", encoding="utf-8")
        self.outside = self.temp / "outside"
        self.outside.mkdir()
        self.outside_file = self.outside / "test_escape.py"
        self.outside_file.write_text("def test_bad():\n    assert True\n", encoding="utf-8")

        self.enterContext(patch("tools.system.pytest_runner.get_allowed_dirs", return_value=[self.project]))
        self.enterContext(patch("security.get_allowed_dirs", return_value=[self.project]))
        self.enterContext(patch("security.is_path_read_only", return_value=False))

    def test_run_pytest_is_registered_in_base(self) -> None:
        with patch.object(config, "LOCAL_CONFIG_FILE", self.temp / "local.toml"), patch.object(
            config, "ENV_FILE", self.temp / ".env"
        ), patch.dict(os.environ, {"ENABLE_WORD_TOOLS": "false"}, clear=False):
            reg = _ToolRegistry()
            register_tools(reg)
            self.assertIn("run_pytest", reg.tools)

    def test_preview_does_not_execute_and_builds_expected_command(self) -> None:
        with patch("tools.system.pytest_runner.subprocess.Popen") as popen:
            preview = asyncio.run(
                pytest_runner.run_pytest(
                    cwd=str(self.project),
                    targets=["tests/test_sample.py::test_ok"],
                    keyword="ok and not slow",
                    maxfail=2,
                    tb="line",
                    quiet=True,
                    confirm=False,
                )
            )
            popen.assert_not_called()

        self.assertFalse(preview["confirmed"])
        self.assertFalse(preview["executed"])
        self.assertEqual(preview["cwd"], str(self.project))
        self.assertEqual(preview["targets"], ["tests/test_sample.py::test_ok"])
        cmd = preview["resolved_command"]
        self.assertEqual(cmd[0], sys.executable)
        self.assertEqual(
            cmd[1:],
            [
                "-m",
                "pytest",
                "-p",
                "no:cacheprovider",
                "--tb=line",
                "-q",
                "--maxfail=2",
                "-k",
                "ok and not slow",
                "tests/test_sample.py::test_ok",
            ],
        )

    def test_prefers_project_venv_python_when_present(self) -> None:
        venv_python = self.project / ".venv" / "Scripts" / "python.exe"
        venv_python.parent.mkdir(parents=True)
        venv_python.write_bytes(b"")
        preview = asyncio.run(pytest_runner.run_pytest(cwd=str(self.project), confirm=False))
        self.assertEqual(preview["resolved_command"][0], str(venv_python))

    def test_rejects_flag_injection_traversal_escape_and_sensitive_targets(self) -> None:
        (self.project / ".env").write_text("SECRET=1\n", encoding="utf-8")

        for bad_target, exc_type in (
            (["--rootdir=.."], ValueError),
            (["-c"], ValueError),
            (["tests/test_sample.py;whoami"], ValueError),
            (["../outside/test_escape.py"], ValueError),
            (["~/test.py"], PermissionError),
            ([str(self.outside_file)], PermissionError),
            ([".env"], PermissionError),
            (["tests/missing.py"], FileNotFoundError),
            (["tests/test_sample.py::bad;node"], ValueError),
        ):
            with self.subTest(bad_target=bad_target):
                with self.assertRaises(exc_type):
                    asyncio.run(
                        pytest_runner.run_pytest(
                            cwd=str(self.project),
                            targets=bad_target,
                            confirm=False,
                        )
                    )

    def test_rejects_read_only_cwd_and_outside_cwd(self) -> None:
        with self.assertRaises(PermissionError):
            asyncio.run(pytest_runner.run_pytest(cwd=str(self.outside), confirm=False))

        with patch("security.is_path_read_only", return_value=True):
            with self.assertRaises(PermissionError):
                asyncio.run(pytest_runner.run_pytest(cwd=str(self.project), confirm=False))

    def test_rejects_invalid_options(self) -> None:
        for kwargs in (
            {"timeout_seconds": 0},
            {"timeout_seconds": 301},
            {"timeout_seconds": True},
            {"maxfail": 0},
            {"maxfail": True},
            {"tb": "long"},
            {"keyword": "bad\nline"},
            {"confirm": "yes"},
            {"async_mode": "true"},
        ):
            with self.subTest(kwargs=kwargs):
                with self.assertRaises(ValueError):
                    asyncio.run(pytest_runner.run_pytest(cwd=str(self.project), **kwargs))

    def test_confirmed_execution_sanitizes_env_and_bounds_output_keeping_tail(self) -> None:
        huge_stdout = ("A" * 2500) + ("M" * 20000) + "\n275 passed in 10.00s\n"
        proc = _fake_popen(returncode=0, stdout=huge_stdout, stderr="")
        with patch.dict(
            os.environ,
            {
                "MCP_PATH": "/super-secret-path",
                "MENDELEY_CLIENT_SECRET": "top-secret-token",
                "ALLOWED_DIRS": str(self.project),
                "API_SECRET_KEY": "do-not-leak",
            },
            clear=False,
        ), patch("tools.system.pytest_runner.subprocess.Popen", return_value=proc) as popen:
            result = asyncio.run(
                pytest_runner.run_pytest(
                    cwd=str(self.project),
                    targets=["tests/test_sample.py"],
                    confirm=True,
                )
            )

        self.assertTrue(result["confirmed"])
        self.assertTrue(result["executed"])
        self.assertTrue(result["passed"])
        self.assertEqual(result["exit_code"], 0)
        self.assertEqual(result["summary_line"], "275 passed in 10.00s")
        self.assertTrue(result["truncated"])
        self.assertIn("275 passed in 10.00s", result["stdout"])
        self.assertIn("[output truncated]", result["stdout"])

        passed_env = popen.call_args.kwargs["env"]
        for secret_key in ("MCP_PATH", "MENDELEY_CLIENT_SECRET", "ALLOWED_DIRS", "API_SECRET_KEY"):
            self.assertNotIn(secret_key, passed_env)
        self.assertEqual(passed_env["PYTHONDONTWRITEBYTECODE"], "1")
        self.assertEqual(passed_env["NO_COLOR"], "1")
        self.assertFalse(popen.call_args.kwargs["shell"])

    def test_timeout_kills_process_tree_and_marks_not_passed(self) -> None:
        proc = _fake_popen(returncode=1, stdout="partial", stderr="", timeout_once=True)
        with patch("tools.system.pytest_runner.subprocess.Popen", return_value=proc), patch(
            "tools.system.pytest_runner.terminate_process_tree_by_pid"
        ) as kill_tree:
            result = asyncio.run(
                pytest_runner.run_pytest(
                    cwd=str(self.project),
                    confirm=True,
                    timeout_seconds=1,
                )
            )
        kill_tree.assert_called_once_with(proc.pid)
        self.assertTrue(result["timed_out"])
        self.assertFalse(result["passed"])

    def test_async_mode_runs_through_job_manager_and_returns_structured_result(self) -> None:
        manager = jobs.JobManager(jobs_dir=self.temp / "jobs", max_concurrent=1, ttl_hours=1)
        proc = _fake_popen(returncode=0, stdout="9 passed in 1.23s\n", stderr="")
        with patch.object(jobs, "_JOB_MANAGER", manager), patch(
            "tools.system.pytest_runner.subprocess.Popen", return_value=proc
        ):
            job = asyncio.run(
                pytest_runner.run_pytest(
                    cwd=str(self.project),
                    targets=["tests/test_sample.py"],
                    confirm=True,
                    async_mode=True,
                )
            )
            self.assertEqual(job["job_type"], "run_pytest")
            self.assertIn(job["status"], {"queued", "running"})

            deadline = time.monotonic() + 5
            while time.monotonic() < deadline:
                status = jobs.job_status(job["job_id"])
                if status["status"] not in {"queued", "running"}:
                    self.assertEqual(status["status"], "completed", status["error"])
                    result = jobs.job_result(job["job_id"])["result"]
                    self.assertTrue(result["passed"])
                    self.assertEqual(result["summary_line"], "9 passed in 1.23s")
                    return
                time.sleep(0.05)
            self.fail("Async run_pytest job did not complete in time.")


if __name__ == "__main__":
    unittest.main()
