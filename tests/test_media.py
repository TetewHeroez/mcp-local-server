import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from PIL import Image
from pypdf import PdfWriter

from tools.media.images import inspect_image, optimize_image
from tools.pdf.reader import render_pdf_page


class MediaTests(unittest.TestCase):
    def setUp(self) -> None:
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.read_only = self.root / "read_only"
        self.read_only.mkdir()
        self.enterContext(patch("security.get_allowed_dirs", return_value=[self.root]))
        self.enterContext(patch("config.get_read_only_dirs", return_value=[self.read_only]))

    def _write_pdf(self, width: int = 72, height: int = 144) -> str:
        source = self.read_only / "sample.pdf"
        writer = PdfWriter()
        for _ in range(4):
            writer.add_blank_page(width=width, height=height)
        writer.write(str(source))
        return str(source)

    def _write_image(self) -> str:
        source = self.read_only / "sample.png"
        image = Image.new("RGBA", (100, 60), (255, 0, 0, 128))
        exif = Image.Exif()
        exif[270] = "Test caption"
        image.save(source, exif=exif)
        return str(source)

    def test_render_pdf_ranges_and_list_at_clamped_dpi(self) -> None:
        source = self._write_pdf()
        out = self.root / "renders"
        with patch("tools.pdf.reader._OCR_WORKER.run") as worker:
            result = render_pdf_page(source, "1,3-4", str(out), dpi=10)
            worker.assert_not_called()
        self.assertEqual(result["dpi"], 72)
        entries = result["rendered_pages"]
        self.assertEqual([entry["page"] for entry in entries], [1, 3, 4])
        for entry in entries:
            path = out / f"sample_page_{entry['page']}.png"
            self.assertEqual(Path(entry["path"]), path)
            self.assertEqual(entry["size_bytes"], path.stat().st_size)
            self.assertEqual((entry["width"], entry["height"]), (72, 144))
            with Image.open(path) as page:
                self.assertEqual(page.format, "PNG")
                self.assertEqual(page.size, (72, 144))
        result = render_pdf_page(source, [2], str(out), dpi=500)
        self.assertEqual(result["dpi"], 300)
        self.assertEqual(result["rendered_pages"][0]["width"], 300)

    def test_render_rejects_invalid_pages_and_oversized_output(self) -> None:
        source = self._write_pdf()
        out = self.root / "renders"
        for pages in ("", "5", "0", "2-1", "1,3-5", "1-4", [], [True], [1, 2, 3, 4]):
            with self.subTest(pages=pages), self.assertRaises(ValueError):
                render_pdf_page(source, pages, str(out), max_pages=3)
        with self.assertRaises(ValueError):
            render_pdf_page(source, output_dir=str(out), max_pages=21)
        with self.assertRaises(ValueError):
            render_pdf_page(self._write_pdf(10000, 10000), output_dir=str(out))
        self.assertFalse(out.exists())

    def test_media_permissions(self) -> None:
        pdf = self._write_pdf()
        image = self._write_image()
        for directory in (self.read_only, self.root / ".git", self.root / ".env"):
            with self.subTest(directory=directory), self.assertRaises(PermissionError):
                render_pdf_page(pdf, output_dir=str(directory))
            with self.subTest(directory=directory), self.assertRaises(PermissionError):
                optimize_image(image, str(directory / "out.png"))
        with self.assertRaises(PermissionError):
            render_pdf_page(pdf)
        with self.assertRaises(PermissionError):
            optimize_image(image)
        with self.assertRaises(PermissionError):
            inspect_image(str(self.root / "secret.png"))

    def test_inspection_and_optimization_strip_metadata(self) -> None:
        source = self._write_image()
        metadata = inspect_image(source)
        self.assertEqual(metadata["format"], "PNG")
        self.assertEqual(metadata["mode"], "RGBA")
        self.assertEqual((metadata["width"], metadata["height"]), (100, 60))
        self.assertTrue(metadata["has_alpha"])
        self.assertTrue(metadata["has_exif"])
        self.assertNotIn("exif", metadata)
        for suffix, output_format in (("jpg", "JPEG"), ("webp", "WEBP"), ("png", "PNG")):
            with self.subTest(suffix=suffix):
                target = self.root / f"preview.{suffix}"
                result = optimize_image(
                    source, str(target), crop_box=[10, 10, 90, 50], max_height=20,
                )
                self.assertEqual((result["width"], result["height"]), (40, 20))
                self.assertEqual(result["original_size_bytes"], metadata["size_bytes"])
                self.assertEqual(result["optimized_size_bytes"], target.stat().st_size)
                after = inspect_image(str(target))
                self.assertEqual(after["format"], output_format)
                self.assertFalse(after["has_exif"])
                self.assertEqual(after["has_alpha"], output_format != "JPEG")
                with self.assertRaises(FileExistsError):
                    optimize_image(source, str(target))
                optimize_image(source, str(target), max_width=200, overwrite=True)
                self.assertEqual(inspect_image(str(target))["width"], 100)

    def test_optimize_default_destination_and_limits(self) -> None:
        source = self.root / "photo.png"
        source.write_bytes(Path(self._write_image()).read_bytes())
        for options in (
            {"crop_box": [0, 0, 200, 60]},
            {"crop_box": [1, 0, 1, 2]},
            {"max_width": -1},
            {"quality": 96},
            {"format": "GIF"},
        ):
            with self.subTest(options=options), self.assertRaises(ValueError):
                optimize_image(str(source), **options)
        with patch("tools.media.images._MAX_PIXELS", 100), self.assertRaises(ValueError):
            inspect_image(str(source))
        result = optimize_image(str(source), format="WEBP", max_width=25)
        self.assertEqual(Path(result["output_path"]), self.root / "photo_optimized.webp")
        self.assertEqual((result["width"], result["height"]), (25, 15))


if __name__ == "__main__":
    unittest.main()
