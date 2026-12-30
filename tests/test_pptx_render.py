import os
import subprocess
import sys
import tempfile
import unittest
import warnings
import zipfile
from pathlib import Path
from unittest.mock import patch

from PIL import Image
from pypdf import PdfWriter

from tools.pptx import render as pptx_render
from tools.pptx.render import render_pptx_slides


def _make_pdf_bytes(num_pages: int = 4, width: int = 72, height: int = 144) -> bytes:
    writer = PdfWriter()
    for _ in range(num_pages):
        writer.add_blank_page(width=width, height=height)
    with tempfile.NamedTemporaryFile(suffix=".pdf", delete=False) as handle:
        temp_path = Path(handle.name)
    try:
        writer.write(str(temp_path))
        return temp_path.read_bytes()
    finally:
        temp_path.unlink(missing_ok=True)


class FakePopen:
    def __init__(
        self,
        args,
        *,
        pdf_bytes: bytes | None = None,
        returncode: int = 0,
        out_text: str = "",
        err_text: str = "",
        timeout_on_communicate: bool = False,
        captured: list[dict] | None = None,
        **kwargs,
    ) -> None:
        self.args = list(args)
        self.kwargs = kwargs
        self.pid = 424242
        self.returncode = returncode
        self._pdf_bytes = pdf_bytes
        self._stdout = out_text
        self._stderr = err_text
        self._timeout = timeout_on_communicate
        self.stdout = None
        self.stderr = None
        self.killed = False
        if captured is not None:
            captured.append({"args": self.args, "kwargs": kwargs})

    def communicate(self, timeout=None):
        if self._timeout:
            raise subprocess.TimeoutExpired(self.args, timeout)
        if self._pdf_bytes is not None and self.returncode == 0:
            outdir_idx = self.args.index("--outdir") + 1
            outdir = Path(self.args[outdir_idx])
            input_path = Path(self.args[-1])
            (outdir / f"{input_path.stem}.pdf").write_bytes(self._pdf_bytes)
        return self._stdout, self._stderr

    def wait(self, timeout=None):
        return self.returncode

    def kill(self):
        self.killed = True


class PptxRenderTests(unittest.TestCase):
    def setUp(self) -> None:
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.read_only = self.root / "read_only"
        self.read_only.mkdir()
        self.enterContext(patch("security.get_allowed_dirs", return_value=[self.root]))
        self.enterContext(patch("config.get_read_only_dirs", return_value=[self.read_only]))

    def _write_pptx(
        self,
        name: str = "sample.pptx",
        directory: Path | None = None,
        extra_entries: dict[str, bytes] | None = None,
    ) -> Path:
        target = (self.read_only if directory is None else directory) / name
        with zipfile.ZipFile(target, "w", compression=zipfile.ZIP_DEFLATED) as archive:
            archive.writestr("[Content_Types].xml", "<Types/>")
            archive.writestr("ppt/presentation.xml", "<p:presentation/>")
            if extra_entries:
                for entry_name, payload in extra_entries.items():
                    archive.writestr(entry_name, payload)
        return target

    def test_render_ranges_list_clamped_dpi_keep_pdf_and_sanitized_env(self) -> None:
        source = self._write_pptx("-leading-dash.pptx")
        out = self.root / "renders"
        pdf_bytes = _make_pdf_bytes(num_pages=4, width=72, height=144)
        captured: list[dict] = []

        def fake_popen(args, **kwargs):
            return FakePopen(args, pdf_bytes=pdf_bytes, captured=captured, **kwargs)

        with (
            patch.dict(os.environ, {"SUPER_SECRET_TOKEN": "top-secret-value"}),
            patch.object(pptx_render, "_locate_libreoffice", return_value="/usr/bin/soffice"),
            patch.object(pptx_render.subprocess, "Popen", side_effect=fake_popen),
        ):
            result = render_pptx_slides(str(source), "1,3-4", str(out), dpi=10)

        self.assertEqual(result["source_pptx"], str(source))
        self.assertEqual(result["output_dir"], str(out))
        self.assertEqual(result["total_slides"], 4)
        self.assertEqual(result["dpi"], 72)
        self.assertFalse(result["truncated"])
        self.assertIsNone(result["next_slide"])
        self.assertIsNone(result["pdf_path"])

        entries = result["rendered_slides"]
        self.assertEqual([entry["slide"] for entry in entries], [1, 3, 4])
        for entry in entries:
            path = out / f"-leading-dash_slide_{entry['slide']}.png"
            self.assertEqual(Path(entry["path"]), path)
            self.assertEqual(entry["size_bytes"], path.stat().st_size)
            self.assertEqual((entry["width"], entry["height"]), (72, 144))
            with Image.open(path) as img:
                self.assertEqual(img.format, "PNG")
                self.assertEqual(img.size, (72, 144))

        self.assertEqual(len(captured), 1)
        call = captured[0]
        self.assertFalse(call["kwargs"]["shell"])
        self.assertEqual(call["kwargs"]["stdin"], subprocess.DEVNULL)
        self.assertNotIn("SUPER_SECRET_TOKEN", call["kwargs"]["env"])
        self.assertTrue(any(arg.startswith("-env:UserInstallation=file:") for arg in call["args"]))
        self.assertEqual(Path(call["args"][-1]).name, "input.pptx")

        with (
            patch.object(pptx_render, "_locate_libreoffice", return_value="/usr/bin/soffice"),
            patch.object(pptx_render.subprocess, "Popen", side_effect=fake_popen),
        ):
            result2 = render_pptx_slides(str(source), [2], str(out), dpi=500, keep_pdf=True)

        self.assertEqual(result2["dpi"], 300)
        self.assertEqual(result2["rendered_slides"][0]["slide"], 2)
        self.assertEqual(result2["rendered_slides"][0]["width"], 300)
        pdf_path = Path(result2["pdf_path"])
        self.assertEqual(pdf_path, out / "-leading-dash.pdf")
        self.assertTrue(pdf_path.is_file())
        self.assertTrue(pdf_path.read_bytes().startswith(b"%PDF"))

    def test_render_default_slides_none_truncates_at_max_slides(self) -> None:
        source = self._write_pptx()
        out = self.root / "renders"
        pdf_bytes = _make_pdf_bytes(num_pages=5, width=72, height=72)

        def fake_popen(args, **kwargs):
            return FakePopen(args, pdf_bytes=pdf_bytes, **kwargs)

        with (
            patch.object(pptx_render, "_locate_libreoffice", return_value="/usr/bin/soffice"),
            patch.object(pptx_render.subprocess, "Popen", side_effect=fake_popen),
        ):
            truncated_res = render_pptx_slides(str(source), output_dir=str(out), max_slides=2)
            full_res = render_pptx_slides(str(source), output_dir=str(out), max_slides=5)

        self.assertEqual(truncated_res["total_slides"], 5)
        self.assertTrue(truncated_res["truncated"])
        self.assertEqual(truncated_res["next_slide"], 3)
        self.assertEqual([s["slide"] for s in truncated_res["rendered_slides"]], [1, 2])

        self.assertEqual(full_res["total_slides"], 5)
        self.assertFalse(full_res["truncated"])
        self.assertIsNone(full_res["next_slide"])
        self.assertEqual([s["slide"] for s in full_res["rendered_slides"]], [1, 2, 3, 4, 5])

    def test_invalid_arguments_fail_before_spawning_libreoffice(self) -> None:
        source = self._write_pptx()
        out = self.root / "renders"
        non_pptx = self.read_only / "notes.pdf"
        non_pptx.write_bytes(b"%PDF-1.4\n")

        with patch.object(pptx_render.subprocess, "Popen") as popen_mock:
            with self.assertRaises(ValueError):
                render_pptx_slides(str(non_pptx), output_dir=str(out))
            with self.assertRaises(FileNotFoundError):
                render_pptx_slides(str(self.read_only / "missing.pptx"), output_dir=str(out))
            for bad_slides in ("", "0", "2-1", "1-4", "abc", [], [True], [0], [1, 2, 3, 4], 123):
                with self.subTest(slides=bad_slides), self.assertRaises(ValueError):
                    render_pptx_slides(str(source), bad_slides, str(out), max_slides=3)
            for bad_max in (0, 21, True, "5"):
                with self.subTest(max_slides=bad_max), self.assertRaises(ValueError):
                    render_pptx_slides(str(source), output_dir=str(out), max_slides=bad_max)
            for bad_dpi in (True, "150", 150.5):
                with self.subTest(dpi=bad_dpi), self.assertRaises(ValueError):
                    render_pptx_slides(str(source), output_dir=str(out), dpi=bad_dpi)
            with self.assertRaises(ValueError):
                render_pptx_slides(str(source), output_dir=str(out), keep_pdf="yes")  # type: ignore[arg-type]
            for bad_timeout in (0, 181, True, "30"):
                with self.subTest(timeout=bad_timeout), self.assertRaises(ValueError):
                    render_pptx_slides(
                        str(source), output_dir=str(out), timeout_seconds=bad_timeout
                    )
            popen_mock.assert_not_called()
        self.assertFalse(out.exists())

    def test_out_of_range_slide_and_oversized_pixel_limit(self) -> None:
        source = self._write_pptx()
        out = self.root / "renders"
        small_pdf = _make_pdf_bytes(num_pages=4, width=72, height=144)
        huge_pdf = _make_pdf_bytes(num_pages=1, width=10000, height=10000)

        with (
            patch.object(pptx_render, "_locate_libreoffice", return_value="/usr/bin/soffice"),
            patch.object(
                pptx_render.subprocess,
                "Popen",
                side_effect=lambda args, **kw: FakePopen(args, pdf_bytes=small_pdf, **kw),
            ),
            self.assertRaises(ValueError),
        ):
            render_pptx_slides(str(source), "5", str(out))

        with (
            patch.object(pptx_render, "_locate_libreoffice", return_value="/usr/bin/soffice"),
            patch.object(
                pptx_render.subprocess,
                "Popen",
                side_effect=lambda args, **kw: FakePopen(args, pdf_bytes=huge_pdf, **kw),
            ),
            self.assertRaises(ValueError),
        ):
            render_pptx_slides(str(source), "1", str(out))
        self.assertFalse(out.exists())

    def test_zip_security_guards_reject_bad_packages(self) -> None:
        out = self.root / "renders"
        corrupt = self.read_only / "corrupt.pptx"
        corrupt.write_bytes(b"not a zip archive")

        missing_pres = self.read_only / "missing_pres.pptx"
        with zipfile.ZipFile(missing_pres, "w") as archive:
            archive.writestr("[Content_Types].xml", "<Types/>")

        dup_zip = self.read_only / "dup.pptx"
        with warnings.catch_warnings():
            warnings.simplefilter("ignore", UserWarning)
            with zipfile.ZipFile(dup_zip, "w") as archive:
                archive.writestr("[Content_Types].xml", "<Types/>")
                archive.writestr("ppt/presentation.xml", "<p:presentation/>")
                archive.writestr("ppt/presentation.xml", "<p:presentation/>")

        valid_big = self._write_pptx(
            "big.pptx", extra_entries={"ppt/media/blob.bin": b"A" * 4096}
        )

        with patch.object(pptx_render.subprocess, "Popen") as popen_mock:
            with self.assertRaises(ValueError):
                render_pptx_slides(str(corrupt), output_dir=str(out))
            with self.assertRaises(ValueError):
                render_pptx_slides(str(missing_pres), output_dir=str(out))
            with self.assertRaises(ValueError):
                render_pptx_slides(str(dup_zip), output_dir=str(out))
            with patch.object(pptx_render, "_MAX_UNCOMPRESSED_BYTES", 200):
                with self.assertRaises(ValueError):
                    render_pptx_slides(str(valid_big), output_dir=str(out))
            with patch.object(pptx_render, "_MAX_ARCHIVE_ENTRIES", 2):
                with self.assertRaises(ValueError):
                    render_pptx_slides(str(valid_big), output_dir=str(out))
            popen_mock.assert_not_called()

    def test_permissions_and_sensitive_paths(self) -> None:
        source = self._write_pptx()
        for directory in (self.read_only, self.root / ".git", self.root / ".env"):
            with self.subTest(directory=directory), self.assertRaises(PermissionError):
                render_pptx_slides(str(source), output_dir=str(directory))
        with self.assertRaises(PermissionError):
            render_pptx_slides(str(source))
        secret_file = self.root / "secret.pptx"
        secret_file.write_bytes(source.read_bytes())
        with self.assertRaises(PermissionError):
            render_pptx_slides(str(secret_file), output_dir=str(self.root / "renders"))
        existing_file = self.root / "not_a_dir.txt"
        existing_file.write_text("hi", encoding="utf-8")
        with self.assertRaises(NotADirectoryError):
            render_pptx_slides(str(source), output_dir=str(existing_file))

    def test_locate_libreoffice_and_missing_binary_error(self) -> None:
        fake_dir = self.root / "lo"
        fake_dir.mkdir()
        fake_bin = fake_dir / "soffice.exe"
        fake_bin.write_text("", encoding="utf-8")

        with patch.object(pptx_render, "LIBREOFFICE_BIN", str(fake_bin)):
            self.assertEqual(pptx_render._locate_libreoffice(), str(fake_bin.resolve()))
        with patch.object(pptx_render, "LIBREOFFICE_BIN", str(fake_dir)):
            self.assertEqual(pptx_render._locate_libreoffice(), str(fake_bin.resolve()))
        with (
            patch.object(pptx_render, "LIBREOFFICE_BIN", ""),
            patch.object(pptx_render.shutil, "which", side_effect=[None, "/usr/bin/libreoffice"]),
        ):
            self.assertEqual(pptx_render._locate_libreoffice(), "/usr/bin/libreoffice")

        source = self._write_pptx()
        with (
            patch.object(pptx_render, "LIBREOFFICE_BIN", ""),
            patch.object(pptx_render.shutil, "which", return_value=None),
            patch.object(pptx_render, "_windows_libreoffice_candidates", return_value=[]),
            self.assertRaisesRegex(RuntimeError, "LIBREOFFICE_BIN"),
        ):
            render_pptx_slides(str(source), output_dir=str(self.root / "renders"))

    def test_timeout_kills_process_tree_and_failures_raise_runtime_error(self) -> None:
        source = self._write_pptx()
        out = self.root / "renders"

        with (
            patch.object(pptx_render, "_locate_libreoffice", return_value="/usr/bin/soffice"),
            patch.object(
                pptx_render.subprocess,
                "Popen",
                side_effect=lambda args, **kw: FakePopen(args, timeout_on_communicate=True, **kw),
            ),
            patch.object(pptx_render, "terminate_process_tree_by_pid") as kill_mock,
            self.assertRaises(TimeoutError),
        ):
            render_pptx_slides(str(source), output_dir=str(out), timeout_seconds=5)
        kill_mock.assert_called_once_with(424242)

        with (
            patch.object(pptx_render, "_locate_libreoffice", return_value="/usr/bin/soffice"),
            patch.object(
                pptx_render.subprocess,
                "Popen",
                side_effect=lambda args, **kw: FakePopen(
                    args, returncode=1, err_text="conversion failed cleanly", **kw
                ),
            ),
            self.assertRaisesRegex(RuntimeError, "conversion failed cleanly"),
        ):
            render_pptx_slides(str(source), output_dir=str(out))

        with (
            patch.object(pptx_render, "_locate_libreoffice", return_value="/usr/bin/soffice"),
            patch.object(
                pptx_render.subprocess,
                "Popen",
                side_effect=lambda args, **kw: FakePopen(args, returncode=0, pdf_bytes=None, **kw),
            ),
            self.assertRaisesRegex(RuntimeError, "valid PDF"),
        ):
            render_pptx_slides(str(source), output_dir=str(out))

    def test_lazy_package_import_works_without_python_pptx(self) -> None:
        with patch.dict(sys.modules, {"pptx": None}):
            sys.modules.pop("tools.pptx", None)
            sys.modules.pop("tools.pptx.slides", None)
            import tools.pptx as pptx_pkg

            self.assertIs(pptx_pkg.render_pptx_slides, render_pptx_slides)


if __name__ == "__main__":
    unittest.main()
