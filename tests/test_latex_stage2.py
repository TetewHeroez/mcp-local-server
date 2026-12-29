import os
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

import psutil

from tools import register_tools
from tools.latex import compiler as latex


class ToolRegistry:
    def __init__(self) -> None:
        self.tools: dict[str, object] = {}

    def tool(self, description: str = "", annotations=None):
        def register(function):
            self.tools[function.__name__] = function
            return function

        return register


class LatexStageTwoTests(unittest.TestCase):
    def _patch_allowed_root(self, root: Path, read_only: bool = False):
        return (
            patch("tools.latex.compiler.get_allowed_dirs", return_value=[root.resolve()]),
            patch("tools.latex.compiler.is_path_read_only", return_value=read_only),
            patch("security.get_allowed_dirs", return_value=[root.resolve()]),
            patch("security.is_path_read_only", return_value=read_only),
        )

    @patch.dict(os.environ, ENABLE_LATEX_TOOLS="true")
    def test_stage_two_tools_are_registered(self) -> None:
        registry = ToolRegistry()

        register_tools(registry)

        self.assertTrue(
            {"compile_latex", "check_latex", "run_bib"}.issubset(registry.tools)
        )

    def test_check_latex_rejects_non_tex_file(self) -> None:
        with self.assertRaises(ValueError):
            latex._check_latex_sync("notes.txt", 50, 30)

    def test_check_latex_allows_read_only_directory_and_unavailable_binary(self) -> None:
        with tempfile.TemporaryDirectory() as temporary_directory:
            root = Path(temporary_directory).resolve()
            source = root / "doc.tex"
            source.write_text("\\documentclass{article}\n", encoding="utf-8")
            patches = self._patch_allowed_root(root, read_only=True)
            with patches[0], patches[1], patches[2], patches[3], patch(
                "tools.latex.compiler._locate_engine",
                return_value=None,
            ):
                result = latex._check_latex_sync(str(source), 50, 30)

        self.assertEqual(result["status"], "unavailable")
        self.assertEqual(result["issues_count"], 0)
        self.assertTrue(result["warnings"])
        self.assertIn("chktex", result["warnings"][0].lower())

    def test_chktex_ignore_warnings_validation(self) -> None:
        self.assertEqual(latex._parse_chktex_ignore_warnings(""), [])
        self.assertEqual(
            latex._parse_chktex_ignore_warnings("1, 8 13, 8"),
            ["-n1", "-n8", "-n13"],
        )
        with self.assertRaises(ValueError):
            latex._parse_chktex_ignore_warnings("-l evil.rc")
        with self.assertRaises(ValueError):
            latex._parse_chktex_ignore_warnings("100")

    def test_chktex_parser_and_windows_version_note(self) -> None:
        sample = "\n".join(
            f".\\doc.tex\x1f{index}\x1f1\x1f2\x1fWarning\x1f18\x1fSample issue {index}"
            for index in range(1, 5)
        )
        issues, count, truncated = latex._parse_chktex_output(sample, max_issues=2)
        self.assertEqual(count, 4)
        self.assertEqual(len(issues), 2)
        self.assertTrue(truncated)
        self.assertEqual(issues[0]["line"], 1)
        self.assertEqual(issues[0]["code"], 18)
        self.assertEqual(issues[0]["kind"], "Warning")
        with patch("tools.latex.compiler.os.name", "nt"):
            self.assertIsNotNone(latex._chktex_windows_note("1.7.9"))
            self.assertIsNotNone(latex._chktex_windows_note(None))
            self.assertIsNone(latex._chktex_windows_note("1.7.10"))

    def test_check_latex_validates_help_and_builds_safe_args(self) -> None:
        help_text = (
            "    -q  --quiet\n"
            "    -v  --verbosity\n"
            "    -I  --inputfiles\n"
            "    -f  --format\n"
            "    -n  --nowarn\n"
        )
        args = latex._chktex_arguments(
            "chktex",
            help_text,
            Path("sample.tex"),
            ["-n8"],
        )
        self.assertEqual(args[0], "chktex")
        self.assertIn("-q", args)
        self.assertIn("-v0", args)
        self.assertIn("-I0", args)
        self.assertIn("-f", args)
        self.assertIn("-n8", args)
        self.assertEqual(args[-1], f".{os.sep}sample.tex")
        with self.assertRaises(RuntimeError):
            latex._chktex_arguments("chktex", "-q -v", Path("sample.tex"), [])

    def test_run_bib_rejects_invalid_suffix_and_read_only_dir(self) -> None:
        with self.assertRaises(ValueError):
            latex._run_bib_sync("notes.txt", "auto", False, 60)
        with tempfile.TemporaryDirectory() as temporary_directory:
            root = Path(temporary_directory).resolve()
            tex = root / "paper.tex"
            tex.write_text("\\documentclass{article}\n", encoding="utf-8")
            (root / "paper.aux").write_text("\\relax\n", encoding="utf-8")
            patches = self._patch_allowed_root(root, read_only=True)
            with patches[0], patches[1], patches[2], patches[3]:
                with self.assertRaises(PermissionError):
                    latex._run_bib_sync(str(tex), "auto", False, 60)

    def test_run_bib_auto_selection_and_missing_aux_error(self) -> None:
        with tempfile.TemporaryDirectory() as temporary_directory:
            root = Path(temporary_directory).resolve()
            tex = root / "paper.tex"
            tex.write_text("\\documentclass{article}\n", encoding="utf-8")
            patches = self._patch_allowed_root(root)
            with patches[0], patches[1], patches[2], patches[3]:
                with self.assertRaises(FileNotFoundError) as missing:
                    latex._validate_bib_paths(str(tex), "auto")
                self.assertIn("compile_latex", str(missing.exception))
                (root / "paper.aux").write_text("\\relax\n", encoding="utf-8")
                selected, _, input_file, _, _ = latex._validate_bib_paths(str(tex), "auto")
                self.assertEqual(selected, "bibtex")
                self.assertEqual(input_file.name, "paper.aux")
                (root / "paper.bcf").write_text("<bcf/>\n", encoding="utf-8")
                selected, _, input_file, _, _ = latex._validate_bib_paths(str(tex), "auto")
                self.assertEqual(selected, "biber")
                self.assertEqual(input_file.name, "paper.bcf")

    def test_run_bib_unavailable_binary_returns_status(self) -> None:
        with tempfile.TemporaryDirectory() as temporary_directory:
            root = Path(temporary_directory).resolve()
            aux = root / "paper.aux"
            aux.write_text("\\relax\n", encoding="utf-8")
            patches = self._patch_allowed_root(root)
            with patches[0], patches[1], patches[2], patches[3], patch(
                "tools.latex.compiler._locate_engine",
                return_value=None,
            ):
                result = latex._run_bib_sync(str(aux), "auto", False, 60)

        self.assertEqual(result["status"], "unavailable")
        self.assertEqual(result["tool"], "bibtex")
        self.assertTrue(result["warnings"])

    def test_bib_arguments_verify_help_flags(self) -> None:
        biber_help = (
            "    --onlylog\n"
            "        Do not write any message to screen.\n"
            "    --validate-datamodel|-V\n"
            "        Validate the data against a data model.\n"
        )
        biber_args = latex._bib_arguments(
            "biber",
            "biber",
            biber_help,
            Path("paper.bcf"),
            True,
        )
        self.assertEqual(
            biber_args,
            ["biber", "--onlylog", "--validate-datamodel", f".{os.sep}paper.bcf"],
        )
        with self.assertRaises(RuntimeError):
            latex._bib_arguments("biber", "biber", "--onlylog\n", Path("paper.bcf"), True)
        bibtex_help = "      -disable-installer\n      -quiet\n"
        bibtex_args = latex._bib_arguments(
            "bibtex",
            "bibtex",
            bibtex_help,
            Path("paper.aux"),
            False,
        )
        self.assertEqual(
            bibtex_args,
            ["bibtex", "-disable-installer", f".{os.sep}paper.aux"],
        )

    def test_bib_log_parsers_bound_results_and_extract_missing_citations(self) -> None:
        biber_lines = [
            "[1] Biber.pm:100> INFO - Processing section 0",
            "[2] Biber.pm:101> WARN - I didn't find a database entry for 'missingA' (section 0)",
            "[3] Biber.pm:102> WARN - I didn't find a database entry for 'missingA' (section 0)",
            "[4] Biber.pm:103> WARN - Datamodel: Entry 'entry1' missing author",
        ]
        biber_lines.extend(
            f"[{i}] Biber.pm:200> ERROR - Syntax error {i}" for i in range(1, 36)
        )
        biber_lines.append("[99] Biber.pm:300> INFO - WARNINGS: 3")
        biber_lines.append("[99] Biber.pm:301> INFO - ERRORS: 35")
        errors, warnings, missing, errors_count, warnings_count = latex._parse_biber_log(
            "\n".join(biber_lines)
        )
        self.assertEqual(errors_count, 35)
        self.assertEqual(len(errors), 30)
        self.assertEqual(warnings_count, 3)
        self.assertEqual(len(warnings), 3)
        self.assertEqual(missing, ["missingA"])

        bibtex_lines = [
            'Warning--I didn\'t find a database entry for "missingB"',
            "I was expecting a `,' or a `}'---line 4 of file refs.bib",
        ]
        bibtex_lines.extend(f"Warning--extra warning {i}" for i in range(1, 35))
        errors, warnings, missing, errors_count, warnings_count = latex._parse_bibtex_log(
            "\n".join(bibtex_lines)
        )
        self.assertEqual(errors_count, 1)
        self.assertEqual(warnings_count, 35)
        self.assertEqual(len(warnings), 30)
        self.assertEqual(missing, ["missingB"])

    def test_run_bounded_command_terminates_process_tree_on_timeout(self) -> None:
        with tempfile.TemporaryDirectory() as temporary_directory:
            pid_file = Path(temporary_directory) / "child.pid"
            command = [
                sys.executable,
                "-c",
                "import pathlib,subprocess,sys,time; "
                "child=subprocess.Popen([sys.executable,'-c','import time; time.sleep(60)']); "
                f"pathlib.Path({str(pid_file)!r}).write_text(str(child.pid)); "
                "time.sleep(60)",
            ]
            with self.assertRaises(subprocess.TimeoutExpired):
                latex._run_bounded_command(command, cwd=None, timeout=1.5, capture_output=True)
            deadline = time.monotonic() + 2
            while not pid_file.exists() and time.monotonic() < deadline:
                time.sleep(0.05)
            if pid_file.exists():
                child_pid = int(pid_file.read_text(encoding="utf-8"))
                deadline = time.monotonic() + 2
                while psutil.pid_exists(child_pid) and time.monotonic() < deadline:
                    time.sleep(0.05)
                if psutil.pid_exists(child_pid):
                    psutil.Process(child_pid).kill()
                    self.fail("Child process survived timeout termination.")

    def test_check_latex_real_chktex(self) -> None:
        if latex._locate_engine("chktex") is None:
            self.skipTest("chktex is not installed.")
        with tempfile.TemporaryDirectory() as temporary_directory:
            root = Path(temporary_directory).resolve()
            source = root / "lint.tex"
            source.write_text(
                "\\documentclass{article}\n"
                "\\begin{document}\n"
                'Hello "world"...\n'
                "\\end{document}\n",
                encoding="utf-8",
            )
            patches = self._patch_allowed_root(root, read_only=True)
            with patches[0], patches[1], patches[2], patches[3]:
                result = latex._check_latex_sync(str(source), 2, 30)

        self.assertEqual(result["status"], "success", result)
        self.assertGreater(result["issues_count"], 2)
        self.assertEqual(len(result["issues"]), 2)
        self.assertTrue(result["truncated"])
        self.assertIsNotNone(result["chktex_version"])
        if os.name == "nt":
            self.assertIsNotNone(result["note"])

    def test_run_bib_real_bibtex(self) -> None:
        if latex._locate_engine("bibtex") is None or latex._locate_engine("pdflatex") is None:
            self.skipTest("bibtex or pdflatex is not installed.")
        with tempfile.TemporaryDirectory() as temporary_directory:
            root = Path(temporary_directory).resolve()
            bib = root / "refs.bib"
            bib.write_text(
                "@article{known2020,\n"
                "  author = {Doe, Jane},\n"
                "  title = {Sample Article},\n"
                "  journal = {Journal of Examples},\n"
                "  year = {2020},\n"
                "}\n",
                encoding="utf-8",
            )
            tex = root / "paper.tex"
            tex.write_text(
                "\\documentclass{article}\n"
                "\\begin{document}\n"
                "See \\cite{known2020} and \\cite{missingkey}.\n"
                "\\bibliographystyle{plain}\n"
                "\\bibliography{refs}\n"
                "\\end{document}\n",
                encoding="utf-8",
            )
            patches = self._patch_allowed_root(root)
            with patches[0], patches[1], patches[2], patches[3], patch(
                "tools.latex.compiler.LATEX_DISTRO",
                "auto",
            ):
                compile_result = latex._compile_sync(str(tex), "pdflatex", 1, None, False, 45)
                self.assertEqual(compile_result["status"], "success", compile_result)
                bib_result = latex._run_bib_sync(str(tex), "auto", False, 60)

        self.assertEqual(bib_result["status"], "success", bib_result)
        self.assertEqual(bib_result["tool"], "bibtex")
        self.assertTrue(bib_result["bbl_exists"])
        self.assertIn("missingkey", bib_result["missing_citations"])
        self.assertGreater(bib_result["warnings_count"], 0)
        self.assertTrue(bib_result["log_path"].endswith(".blg"))


if __name__ == "__main__":
    unittest.main()
