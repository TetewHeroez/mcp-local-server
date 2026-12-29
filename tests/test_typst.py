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
from tools.system import jobs
from tools.typst import compiler as typst


class _DummyRegistry:
    def __init__(self) -> None:
        self.tools: dict[str, object] = {}

    def tool(self, description: str = "", annotations=None):
        def register(function):
            self.tools[function.__name__] = function
            return function

        return register


def _fake_popen(
    returncode: int = 0,
    stdout: str = "",
    stderr: str = "",
    *,
    on_communicate=None,
    raise_timeout: bool = False,
):
    process = MagicMock()
    process.pid = 99999
    process.returncode = returncode
    process.stdout = MagicMock()
    process.stderr = MagicMock()

    def communicate(timeout=None):
        if raise_timeout:
            raise subprocess.TimeoutExpired(cmd=["typst"], timeout=timeout or 1)
        if on_communicate is not None:
            on_communicate()
        return stdout, stderr

    process.communicate.side_effect = communicate
    process.wait.return_value = returncode
    return process


class TypstToolsTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.workspace = self.temp / "workspace"
        self.project = self.workspace / "project"
        self.read_only = self.workspace / "read_only"
        self.outside = self.temp / "outside"
        for directory in (self.workspace, self.project, self.read_only, self.outside):
            directory.mkdir(parents=True, exist_ok=True)

        self.source = self.project / "main.typ"
        self.source.write_text("= Hello Typst\n", encoding="utf-8")
        self.ro_source = self.read_only / "ref.typ"
        self.ro_source.write_text("= Read Only Source\n", encoding="utf-8")
        self.outside_source = self.outside / "leak.typ"
        self.outside_source.write_text("= Outside\n", encoding="utf-8")

        self.enterContext(
            patch("security.get_allowed_dirs", return_value=[self.workspace, self.project])
        )
        self.enterContext(
            patch("config.get_read_only_dirs", return_value=[self.read_only])
        )

    def test_registration_respects_enable_typst_tools_flag(self) -> None:
        with patch.object(config, "LOCAL_CONFIG_FILE", self.temp / "local.toml"), patch.object(
            config, "ENV_FILE", self.temp / ".env"
        ), patch.dict(os.environ, {"ENABLE_WORD_TOOLS": "false"}, clear=False):
            os.environ.pop("ENABLE_TYPST_TOOLS", None)
            reg_default = _DummyRegistry()
            register_tools(reg_default)
            self.assertNotIn("compile_typst", reg_default.tools)
            self.assertNotIn("list_typst_fonts", reg_default.tools)

            os.environ["ENABLE_TYPST_TOOLS"] = "true"
            reg_enabled = _DummyRegistry()
            register_tools(reg_enabled)
            self.assertIn("compile_typst", reg_enabled.tools)
            self.assertIn("list_typst_fonts", reg_enabled.tools)

    def test_locate_typst_prefers_typst_bin_and_falls_back_to_which(self) -> None:
        fake_bin = self.temp / "typst.exe"
        fake_bin.write_bytes(b"binary")

        with patch.object(typst, "TYPST_BIN", str(fake_bin)):
            self.assertEqual(typst._locate_typst(), str(fake_bin.resolve()))

        with patch.object(typst, "TYPST_BIN", str(self.temp / "missing-typst.exe")), patch(
            "shutil.which", return_value=None
        ):
            self.assertIsNone(typst._locate_typst())

        with patch.object(typst, "TYPST_BIN", ""), patch(
            "shutil.which", return_value=str(fake_bin)
        ) as which_mock:
            self.assertEqual(typst._locate_typst(), str(fake_bin.resolve()))
            which_mock.assert_called_once_with("typst")

    def test_rejects_outside_allowed_readonly_output_and_invalid_inputs(self) -> None:
        with self.assertRaises(PermissionError):
            asyncio.run(typst.compile_typst(str(self.outside_source)))

        # Default output in read-only directory must be rejected
        with self.assertRaises(PermissionError):
            asyncio.run(typst.compile_typst(str(self.ro_source)))

        # Explicit output inside read-only directory must be rejected
        with self.assertRaises(PermissionError):
            asyncio.run(
                typst.compile_typst(
                    str(self.source),
                    output_path=str(self.read_only / "blocked.pdf"),
                )
            )

        # Output outside allowed directories must be rejected
        with self.assertRaises(PermissionError):
            asyncio.run(
                typst.compile_typst(
                    str(self.source),
                    output_path=str(self.outside / "escaped.pdf"),
                )
            )

        # Non-.typ source rejected
        txt = self.project / "notes.txt"
        txt.write_text("hi", encoding="utf-8")
        with self.assertRaises(ValueError):
            asyncio.run(typst.compile_typst(str(txt)))

        # Format / extension mismatch rejected
        with self.assertRaises(ValueError):
            asyncio.run(
                typst.compile_typst(
                    str(self.source),
                    output_path=str(self.project / "out.pdf"),
                    output_format="png",
                )
            )

        # Invalid pages selector / flag injection rejected
        for bad_pages in ("", "0", "5-2", "-", "--root", "1,abc"):
            with self.subTest(pages=bad_pages), self.assertRaises(ValueError):
                asyncio.run(typst.compile_typst(str(self.source), pages=bad_pages))

        # Invalid ppi or timeout rejected
        for bad_ppi in (True, 10, 1000):
            with self.subTest(ppi=bad_ppi), self.assertRaises(ValueError):
                asyncio.run(typst.compile_typst(str(self.source), ppi=bad_ppi))
        with self.assertRaises(ValueError):
            asyncio.run(typst.compile_typst(str(self.source), timeout_seconds=111, async_mode=False))
        with self.assertRaises(ValueError):
            asyncio.run(typst.compile_typst(str(self.source), timeout_seconds=301, async_mode=True))

    def test_compile_pdf_success_builds_root_sandbox_args_without_shell(self) -> None:
        expected_output = self.project / "main.pdf"
        proc = _fake_popen(
            returncode=0,
            on_communicate=lambda: expected_output.write_bytes(b"%PDF-1.7\n"),
        )
        with patch.object(typst, "_locate_typst", return_value="/usr/bin/typst"), patch(
            "tools.typst.compiler.subprocess.Popen", return_value=proc
        ) as popen_mock:
            result = asyncio.run(typst.compile_typst(str(self.source), pages="1, 3-5"))

        self.assertEqual(result["status"], "success")
        self.assertTrue(result["output_exists"])
        self.assertEqual(result["output_path"], str(expected_output))
        self.assertEqual(result["output_files"], [str(expected_output)])
        self.assertEqual(result["output_size_bytes"], len(b"%PDF-1.7\n"))
        self.assertEqual(result["root_dir"], str(self.project))
        self.assertEqual(result["errors"], [])
        self.assertEqual(result["warnings"], [])
        self.assertEqual(result["exit_code"], 0)
        self.assertGreaterEqual(result["duration_seconds"], 0)

        args, kwargs = popen_mock.call_args
        self.assertFalse(kwargs["shell"])
        self.assertEqual(
            args[0],
            [
                "/usr/bin/typst",
                "compile",
                "--root",
                str(self.project),
                "--format",
                "pdf",
                "--diagnostic-format",
                "short",
                "--pages",
                "1,3-5",
                str(self.source),
                str(expected_output),
            ],
        )

    def test_compile_from_readonly_source_to_writable_png_template(self) -> None:
        template_out = self.project / "slide-{0p}.png"

        def write_pages() -> None:
            (self.project / "slide-01.png").write_bytes(b"PNG1")
            (self.project / "slide-02.png").write_bytes(b"PNG22")

        proc = _fake_popen(returncode=0, on_communicate=write_pages)
        with patch.object(typst, "_locate_typst", return_value="/usr/bin/typst"), patch(
            "tools.typst.compiler.subprocess.Popen", return_value=proc
        ) as popen_mock:
            result = asyncio.run(
                typst.compile_typst(
                    str(self.ro_source),
                    output_path=str(template_out),
                    output_format="png",
                    ppi=200,
                )
            )

        self.assertEqual(result["status"], "success")
        self.assertEqual(result["root_dir"], str(self.workspace))
        self.assertEqual(
            result["output_files"],
            [str(self.project / "slide-01.png"), str(self.project / "slide-02.png")],
        )
        self.assertEqual(result["output_size_bytes"], 9)
        cli_args = popen_mock.call_args.args[0]
        self.assertIn("--ppi", cli_args)
        self.assertIn("200", cli_args)
        self.assertEqual(cli_args[cli_args.index("--root") + 1], str(self.workspace))

    def test_compile_error_parses_short_diagnostics_and_bounds_stderr(self) -> None:
        long_tail = "x" * (typst._MAX_STDERR_CHARS + 500)
        stderr = (
            f"{self.source}:12:5: error: unknown variable: foo\n"
            f"{self.source}:4:1: warning: block may not fit\n"
            "error: failed to load font\n"
            f"{long_tail}\n"
        )
        proc = _fake_popen(returncode=1, stderr=stderr)
        with patch.object(typst, "_locate_typst", return_value="/usr/bin/typst"), patch(
            "tools.typst.compiler.subprocess.Popen", return_value=proc
        ):
            result = asyncio.run(typst.compile_typst(str(self.source)))

        self.assertEqual(result["status"], "error")
        self.assertEqual(result["exit_code"], 1)
        self.assertEqual(result["errors_count"], 2)
        self.assertEqual(result["warnings_count"], 1)
        self.assertEqual(result["errors"][0]["file"], str(self.source))
        self.assertEqual(result["errors"][0]["line"], 12)
        self.assertEqual(result["errors"][0]["column"], 5)
        self.assertEqual(result["errors"][0]["message"], "unknown variable: foo")
        self.assertEqual(result["errors"][1]["message"], "failed to load font")
        self.assertEqual(result["warnings"][0]["line"], 4)
        self.assertTrue(result["stderr_truncated"])
        self.assertLessEqual(len(result["stderr"]), typst._MAX_STDERR_CHARS + 32)

    def test_compile_unavailable_and_timeout(self) -> None:
        with patch.object(typst, "_locate_typst", return_value=None):
            unavailable = asyncio.run(typst.compile_typst(str(self.source)))
        self.assertEqual(unavailable["status"], "unavailable")
        self.assertIn("TYPST_BIN", unavailable["errors"][0]["message"])

        proc = _fake_popen(raise_timeout=True)
        with patch.object(typst, "_locate_typst", return_value="/usr/bin/typst"), patch(
            "tools.typst.compiler.subprocess.Popen", return_value=proc
        ), patch("tools.typst.compiler.terminate_process_tree_by_pid") as kill_mock:
            timed_out = asyncio.run(typst.compile_typst(str(self.source), timeout_seconds=5))
        self.assertEqual(timed_out["status"], "timeout")
        kill_mock.assert_called_once_with(proc.pid)

    def test_compile_async_mode_runs_through_job_manager(self) -> None:
        manager = jobs.JobManager(jobs_dir=self.temp / "jobs", max_concurrent=1, ttl_hours=1)
        expected_output = self.project / "async.pdf"
        proc = _fake_popen(
            returncode=0,
            on_communicate=lambda: expected_output.write_bytes(b"%PDF-1.7\n"),
        )
        with patch.object(jobs, "_JOB_MANAGER", manager), patch.object(
            typst, "_locate_typst", return_value="/usr/bin/typst"
        ), patch("tools.typst.compiler.subprocess.Popen", return_value=proc):
            job = asyncio.run(
                typst.compile_typst(
                    str(self.source),
                    output_path=str(expected_output),
                    timeout_seconds=200,
                    async_mode=True,
                )
            )
            self.assertEqual(job["job_type"], "compile_typst")
            self.assertIn(job["status"], {"queued", "running"})
            deadline = time.monotonic() + 5
            while time.monotonic() < deadline:
                status = jobs.job_status(job["job_id"])
                if status["status"] not in {"queued", "running"}:
                    self.assertEqual(status["status"], "completed", status["error"])
                    result = jobs.job_result(job["job_id"])["result"]
                    self.assertEqual(result["status"], "success")
                    self.assertEqual(result["output_path"], str(expected_output))
                    break
                time.sleep(0.02)
            else:
                self.fail("Typst async job did not finish in time.")

    def test_list_typst_fonts_filters_truncates_and_handles_errors(self) -> None:
        stdout = "DejaVu Sans\nIBM Plex Sans\nIBM Plex Serif\nIBM Plex Mono\nIBM Plex Sans\nTimes New Roman\n"
        proc = _fake_popen(returncode=0, stdout=stdout)
        with patch.object(typst, "_locate_typst", return_value="/usr/bin/typst"), patch(
            "tools.typst.compiler.subprocess.Popen", return_value=proc
        ) as popen_mock:
            res = asyncio.run(typst.list_typst_fonts(query="ibm plex", max_results=2))

        self.assertEqual(res["status"], "success")
        self.assertEqual(res["fonts"], ["IBM Plex Sans", "IBM Plex Serif"])
        self.assertEqual(res["returned_count"], 2)
        self.assertEqual(res["matched_count"], 3)
        self.assertEqual(res["total_fonts"], 5)
        self.assertTrue(res["truncated"])
        self.assertEqual(popen_mock.call_args.args[0], ["/usr/bin/typst", "fonts"])
        self.assertFalse(popen_mock.call_args.kwargs["shell"])

        with patch.object(typst, "_locate_typst", return_value=None):
            missing = asyncio.run(typst.list_typst_fonts())
        self.assertEqual(missing["status"], "unavailable")
        self.assertIn("TYPST_BIN", missing["error"])

        fail_proc = _fake_popen(returncode=2, stderr="font cache error")
        with patch.object(typst, "_locate_typst", return_value="/usr/bin/typst"), patch(
            "tools.typst.compiler.subprocess.Popen", return_value=fail_proc
        ):
            failed = asyncio.run(typst.list_typst_fonts())
        self.assertEqual(failed["status"], "error")
        self.assertIn("font cache error", failed["error"])


if __name__ == "__main__":
    unittest.main()
