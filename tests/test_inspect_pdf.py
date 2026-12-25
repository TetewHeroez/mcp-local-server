import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from tools.pdf.reader import inspect_pdf


class InspectPdfTests(unittest.TestCase):
    def test_reports_page_coverage_without_starting_ocr(self) -> None:
        with tempfile.TemporaryDirectory() as temporary_directory:
            pdf_path = Path(temporary_directory) / "coverage.pdf"
            pdf_path.write_bytes(b"test pdf")
            fake_reader = SimpleNamespace(
                pages=[
                    SimpleNamespace(extract_text=lambda: "a b"),
                    SimpleNamespace(extract_text=lambda: "abc"),
                    SimpleNamespace(extract_text=lambda: ""),
                ]
            )
            with patch("tools.pdf.reader.resolve_safe_path", return_value=pdf_path), patch(
                "tools.pdf.reader.PdfReader",
                return_value=fake_reader,
            ), patch("tools.pdf.reader._OCR_WORKER.run") as worker:
                result = inspect_pdf(str(pdf_path), min_text_chars=3)

        self.assertEqual(result["total_pages"], 3)
        self.assertEqual(result["text_pages"], [2])
        self.assertEqual(result["scan_likely_pages"], [1])
        self.assertEqual(result["empty_pages"], [3])
        self.assertEqual(
            result["pages"],
            [
                {"page": 1, "chars_non_ws": 2, "kind": "scan_likely"},
                {"page": 2, "chars_non_ws": 3, "kind": "text"},
                {"page": 3, "chars_non_ws": 0, "kind": "empty"},
            ],
        )
        self.assertEqual(len(result["page_ranges"]), 3)
        worker.assert_not_called()

    def test_rejects_non_pdf_extension(self) -> None:
        with self.assertRaises(ValueError):
            inspect_pdf("document.tex")


if __name__ == "__main__":
    unittest.main()
