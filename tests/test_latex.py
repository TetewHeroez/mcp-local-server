import asyncio
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

import psutil

from tools.latex import compiler as latex
from tools.latex.references import check_bib_refs


class BibReferenceTests(unittest.TestCase):
    def setUp(self) -> None:
        temporary = self.enterContext(tempfile.TemporaryDirectory())
        self.root = Path(temporary).resolve() / "paper"
        self.root.mkdir()
        self.tex = self.root / "main.tex"
        self.enterContext(patch("security.get_allowed_dirs", return_value=[self.root]))
        self.enterContext(patch("security.is_path_read_only", return_value=True))

    def test_bib_refs_nested_sources_and_structured_diagnostics(self) -> None:
        chapters = self.root / "chapters"
        chapters.mkdir()
        section = chapters / "first.tex"
        appendix = chapters / "appendix.tex"
        self.tex.write_text(
            "% \\cite{ghost} \\input{ghost}\n"
            "\\cite{Alpha, beta, Lost}\n"
            "\\input{chapters/first}\n"
            "\\bibliography{refs,extra.bib}\n", encoding="utf-8",
        )
        section.write_text(
            "\\citep[see][p. 1]{ALPHA} % \\cite{ignored}\n"
            "\\include{appendix.tex}\n"
            "\\addbibresource[location=local]{../refs.bib}", encoding="utf-8",
        )
        appendix.write_text(
            "\\subfile{../main}\n"
            "50\\% \\textcite*[before]\n[after]{lost, gamma}\n"
            "\\nocite{*}", encoding="utf-8",
        )
        refs = self.root / "refs.bib"
        refs.write_text(
            "% @book{ghost,}\n@comment{ @article{hidden,} }\n"
            '@string{short = "Abbr."}\n@preamble{"Text"}\n'
            '@article{alpha, AUTHOR={A}, title={Nested {one, two}}, year=2020}\n'
            '@book(beta, editor="B, C", title="One, {Two}", date={2021-01})\n'
            '@misc{Unused, title={ }, author={}, date=""}\n', encoding="utf-8",
        )
        extra = self.root / "extra.bib"
        extra.write_text(
            '@misc{Gamma,author={G},title={Third},year=2000}\n'
            '@book{ALPHA,title={Again},editor={Ed},year=2018}', encoding="utf-8",
        )
        result = check_bib_refs(str(self.tex))
        self.assertEqual(result["tex_files_scanned"], [str(self.tex), str(section), str(appendix)])
        self.assertEqual(result["bib_files_scanned"], [str(refs), str(extra)])
        self.assertEqual(result["total_cited_keys"], 4)
        self.assertEqual(result["total_bib_entries"], 5)
        self.assertTrue(result["has_nocite_star"])
        self.assertIn(r"\nocite{*}", result["warnings"][0])
        self.assertEqual(result["skipped_files"], [])
        self.assertEqual(result["missing_in_bib"], [{
            "key": "Lost", "locations": [{"file": str(self.tex), "line": 2}, {"file": str(appendix), "line": 2}],
        }])
        self.assertEqual(result["unused_in_tex"], ["Unused"])
        self.assertEqual(result["duplicate_bib_keys"], [{
            "key": "alpha", "locations": [{"file": str(refs), "line": 5}, {"file": str(extra), "line": 2}],
        }])
        self.assertEqual(result["incomplete_entries"], [{
            "key": "Unused", "file": str(refs), "line": 7,
            "missing_fields": ["author/editor", "title", "year/date"],
        }])

    def test_bib_refs_variants_and_explicit_bibliography(self) -> None:
        variants = (
            "cite", "citep", "citet", "citealp", "citealt", "citeauthor", "citeyear",
            "autocite", "textcite", "parencite", "footcite", "fullcite", "nocite",
        )
        self.tex.write_text(
            "\n".join(rf"\{command}[see][p. 2]{{key{i}}}" for i, command in enumerate(variants))
            + "\n" + r"\\cite{ignored}\addbibresource{missing.bib}", encoding="utf-8",
        )
        bib = self.root / "library.bib"
        bib.write_text("@book{key1, title={Found}}", encoding="utf-8")
        result = check_bib_refs(str(self.tex), [bib.name, str(bib)])
        self.assertEqual(result["total_cited_keys"], len(variants))
        self.assertEqual(result["total_bib_entries"], 1)
        self.assertFalse(result["has_nocite_star"])
        self.assertEqual(result["skipped_files"], [])
        self.assertEqual([issue["key"] for issue in result["missing_in_bib"]],
                         [f"key{i}" for i in range(len(variants)) if i != 1])

    def test_bib_refs_depth_limit_and_disabled_inputs(self) -> None:
        self.tex.write_text(r"\cite{a}\input{child}", encoding="utf-8")
        (self.root / "child.tex").write_text(r"\cite{b}\include{next}", encoding="utf-8")
        (self.root / "next.tex").write_text(r"\cite{c}", encoding="utf-8")
        self.assertEqual(check_bib_refs(str(self.tex), follow_inputs=False)["total_cited_keys"], 1)
        self.assertEqual(check_bib_refs(str(self.tex), max_depth=0)["total_cited_keys"], 1)
        result = check_bib_refs(str(self.tex), max_depth=1)
        self.assertEqual(result["total_cited_keys"], 2)
        self.assertEqual(result["skipped_files"][0]["reason"], "max_depth")
        for depth in (-1, True, 21):
            with self.subTest(depth=depth), self.assertRaises(ValueError):
                check_bib_refs(str(self.tex), max_depth=depth)

    def test_bib_refs_project_relative_paths_and_aggregate_limits(self) -> None:
        folder = self.root / "section"
        folder.mkdir()
        self.tex.write_text(r"\input{section/start}", encoding="utf-8")
        (folder / "start.tex").write_text(r"\input{section/end}", encoding="utf-8")
        (folder / "end.tex").write_text(r"\cite{done}", encoding="utf-8")
        self.assertEqual(check_bib_refs(str(self.tex))["total_cited_keys"], 1)
        for limit in ("_MAX_FILES", "_MAX_BYTES"):
            with self.subTest(limit=limit), patch(f"tools.latex.references.{limit}", 2):
                with self.assertRaisesRegex(ValueError, "limit"):
                    check_bib_refs(str(self.tex))

    def test_bib_refs_denies_explicit_paths_and_skips_unsafe_inputs(self) -> None:
        outside = self.root.parent / "outside.tex"
        outside.write_text(r"\cite{denied}", encoding="utf-8")
        outside_bib = outside.with_suffix(".bib")
        outside_bib.write_text("@article{denied,}", encoding="utf-8")
        self.tex.write_text(
            r"\input{../outside}\input{absent}\input{.git/hidden}\bibliography{../outside}",
            encoding="utf-8",
        )
        result = check_bib_refs(str(self.tex))
        self.assertEqual(result["total_cited_keys"], 0)
        self.assertEqual(result["total_bib_entries"], 0)
        self.assertEqual([item["reason"] for item in result["skipped_files"]],
                         ["PermissionError", "FileNotFoundError", "PermissionError", "PermissionError"])
        with self.assertRaises(PermissionError):
            check_bib_refs(str(outside))
        with self.assertRaises(PermissionError):
            check_bib_refs(str(self.tex), [str(outside_bib)])
        with self.assertRaises(PermissionError):
            check_bib_refs(str(self.tex), [".git/metadata.bib"])
        with self.assertRaises(ValueError):
            check_bib_refs(str(self.tex), [str(self.tex)])


class LatexTests(unittest.TestCase):
    def _patch_allowed_root(self, root: Path):
        return (
            patch("tools.latex.compiler.get_allowed_dirs", return_value=[root.resolve()]),
            patch("tools.latex.compiler.is_path_read_only", return_value=False),
            patch("security.get_allowed_dirs", return_value=[root.resolve()]),
            patch("security.is_path_read_only", return_value=False),
        )

    def _write_document(self, path: Path, content: str) -> None:
        path.write_text(content, encoding="utf-8")

    def _compile_in_directory(
        self,
        root: Path,
        source: Path,
        output_dir: Path | None = None,
        clean_aux: bool = False,
        engine: str = "auto",
    ) -> dict[str, object]:
        patches = self._patch_allowed_root(root)
        with patches[0], patches[1], patches[2], patches[3], patch(
            "tools.latex.compiler.LATEX_DEFAULT_ENGINE",
            "lualatex",
        ), patch(
            "tools.latex.compiler.LATEX_DISTRO",
            "auto",
        ):
            return latex._compile_sync(
                str(source),
                engine,
                1,
                str(output_dir) if output_dir else None,
                clean_aux,
                45,
            )

    def test_log_parser_returns_bounded_structured_diagnostics(self) -> None:
        errors, warnings, error_count, warning_count = latex._parse_log(
            "chapter.tex:12: Undefined control sequence.\n"
            "! Missing $ inserted.\n"
            "l.12 \\badcommand\n"
            "LaTeX Warning: Label(s) may have changed.\n"
            "Overfull \\hbox (1.0pt too wide)\n"
            "Missing character: There is no glyph in the font.\n"
        )

        self.assertEqual(error_count, 2)
        self.assertEqual(warning_count, 3)
        self.assertEqual(errors[0]["line"], 12)
        self.assertIn("Undefined control sequence", errors[0]["message"])
        self.assertEqual(len(errors[1]["context"]), 1)
        self.assertEqual(len(warnings), 3)

    def test_rejects_non_tex_file(self) -> None:
        with self.assertRaises(ValueError):
            latex._validate_paths("document.txt", None)

    def test_rejects_source_directory_with_sensitive_files(self) -> None:
        with tempfile.TemporaryDirectory() as temporary_directory:
            root = Path(temporary_directory).resolve()
            source = root / "document.tex"
            self._write_document(source, "")
            (root / "credentials.json").write_text("blocked", encoding="utf-8")
            patches = self._patch_allowed_root(root)
            with patches[0], patches[1], patches[2], patches[3]:
                with self.assertRaises(PermissionError):
                    latex._validate_paths(str(source), None)

    def test_terminates_compiler_child_process_tree(self) -> None:
        parent = subprocess.Popen(
            [
                sys.executable,
                "-u",
                "-c",
                "import subprocess,sys,time; "
                "child=subprocess.Popen([sys.executable,'-c','import time; time.sleep(60)']); "
                "print(child.pid,flush=True); time.sleep(60)",
            ],
            stdout=subprocess.PIPE,
            text=True,
        )
        child_pid = int(parent.stdout.readline())
        try:
            latex._terminate_process_tree(parent)
            deadline = time.monotonic() + 2
            while psutil.pid_exists(child_pid) and time.monotonic() < deadline:
                time.sleep(0.02)
            self.assertFalse(psutil.pid_exists(child_pid))
            self.assertIsNotNone(parent.poll())
        finally:
            if parent.poll() is None:
                latex._terminate_process_tree(parent)
            if psutil.pid_exists(child_pid):
                psutil.Process(child_pid).kill()
            parent.stdout.close()

    def test_synctex_flags_and_auxiliary_cleanup(self) -> None:
        for distro, prefix, security_flags in (
            ("miktex", "--", "--disable-write18 --disable-installer"),
            ("texlive", "-", "-no-shell-escape"),
        ):
            help_text = (
                f"{security_flags} {prefix}interaction=MODE {prefix}halt-on-error\n"
                f"{prefix}file-line-error\n{prefix}synctex=NUMBER\n{prefix}nosocket\n"
            )
            for options, value in (({}, 1), ({"synctex": False}, 0)):
                with (
                    self.subTest(distro=distro, options=options),
                    tempfile.TemporaryDirectory() as tmp,
                ):
                    root = Path(tmp).resolve()
                    source = root / "main.tex"
                    source.touch()
                    output = root / "build"
                    output.mkdir()
                    for suffix in (".pdf", ".aux", ".log"):
                        (output / f"main{suffix}").touch()
                    sync_file = output / "main.synctex.gz"
                    plain_file = output / "main.synctex"
                    if value:
                        sync_file.touch()
                        plain_file.touch()

                    patches = self._patch_allowed_root(root)
                    with patches[0], patches[1], patches[2], patches[3], patch(
                        "tools.latex.compiler.LATEX_DISTRO", "auto",
                    ), patch(
                        "tools.latex.compiler._locate_engine", return_value="lualatex",
                    ), patch(
                        "tools.latex.compiler._engine_info", return_value=("", distro, help_text),
                    ), patch("tools.latex.compiler.subprocess.Popen") as popen:
                        popen.return_value.returncode = 0
                        result = asyncio.run(
                            latex.compile_latex(
                                str(source),
                                engine="lualatex",
                                output_dir=str(output),
                                clean_aux=True,
                                **options,
                            )
                        )

                    self.assertEqual(result["status"], "success", result["warnings"])
                    flags = [arg for arg in popen.call_args.args[0] if "synctex=" in arg]
                    self.assertEqual(flags, [f"{prefix}synctex={value}"])
                    self.assertEqual(result["synctex_path"], str(sync_file))
                    self.assertEqual(result["synctex_exists"], bool(value))
                    self.assertEqual(sync_file.is_file(), bool(value))
                    self.assertEqual(plain_file.is_file(), bool(value))
                    self.assertTrue((output / "main.pdf").is_file())
                    self.assertFalse((output / "main.aux").exists())

    def test_compiles_simple_tex_to_pdf(self) -> None:
        if latex._locate_engine("lualatex") is None:
            self.skipTest("No LaTeX engine is installed.")
        with tempfile.TemporaryDirectory() as temporary_directory:
            root = Path(temporary_directory).resolve()
            source_directory = root / "source"
            output_directory = root / "output"
            source_directory.mkdir()
            output_directory.mkdir()
            source = source_directory / "simple.tex"
            for suffix in (".aux", ".toc", ".out", ".fls", ".fdb_latexmk"):
                (output_directory / f"simple{suffix}").write_text(
                    "\\relax\n" if suffix == ".aux" else "temporary",
                    encoding="utf-8",
                )
            self._write_document(
                source,
                "\\documentclass{article}\n"
                "\\begin{document}\n"
                "A short test document.\n"
                "\\end{document}\n",
            )

            result = self._compile_in_directory(
                root,
                source,
                output_directory,
                clean_aux=True,
            )
            generated_auxiliaries = [
                output_directory / f"simple{suffix}"
                for suffix in (".aux", ".toc", ".out", ".fls", ".fdb_latexmk")
            ]
            source_exists = source.exists()
            pdf_exists_after = Path(result["pdf_path"]).is_file()
            synctex_exists_after = (output_directory / "simple.synctex.gz").is_file()
            auxiliaries_exist = [path.exists() for path in generated_auxiliaries]

        self.assertEqual(result["status"], "success", result["warnings"])
        self.assertEqual(result["engine"], "lualatex")
        self.assertTrue(result["pdf_exists"])
        self.assertGreater(result["pdf_size_bytes"], 0)
        self.assertEqual(result["runs_executed"], 1)
        self.assertTrue(source_exists)
        self.assertTrue(pdf_exists_after)
        self.assertTrue(synctex_exists_after)
        self.assertTrue(all(not exists for exists in auxiliaries_exist))

    def test_available_engine_flags_compile_minimal_documents(self) -> None:
        installed = [
            engine
            for engine in ("lualatex", "xelatex", "pdflatex")
            if latex._locate_engine(engine) is not None
        ]
        if not installed:
            self.skipTest("No LaTeX engine is installed.")
        with tempfile.TemporaryDirectory() as temporary_directory:
            root = Path(temporary_directory).resolve()
            results: dict[str, dict[str, object]] = {}
            for engine in installed:
                source_directory = root / engine
                source_directory.mkdir()
                source = source_directory / "minimal.tex"
                self._write_document(
                    source,
                    "\\documentclass{article}\n"
                    "\\begin{document}\n"
                    "Engine flag test.\n"
                    "\\end{document}\n",
                )
                results[engine] = self._compile_in_directory(
                    root,
                    source,
                    engine=engine,
                )

        for engine, result in results.items():
            self.assertEqual(result["status"], "success", (engine, result))
            self.assertTrue(result["pdf_exists"], engine)

    def test_reports_errors_from_invalid_tex(self) -> None:
        if latex._locate_engine("lualatex") is None:
            self.skipTest("No LaTeX engine is installed.")
        with tempfile.TemporaryDirectory() as temporary_directory:
            root = Path(temporary_directory).resolve()
            source = root / "invalid.tex"
            self._write_document(
                source,
                "\\documentclass{article}\n"
                "\\begin{document}\n"
                "\\undefinedcommand\n"
                "\\end{document}\n",
            )

            result = self._compile_in_directory(root, source)
            log_exists = Path(result["log_path"]).is_file()

        self.assertEqual(result["status"], "error")
        self.assertGreater(result["errors_count"], 0)
        self.assertTrue(
            any(
                "Undefined control sequence" in error["message"]
                for error in result["errors"]
            ),
            result["errors"],
        )
        self.assertTrue(log_exists)


if __name__ == "__main__":
    unittest.main()
