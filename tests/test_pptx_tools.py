import tempfile
import unittest
import zipfile
from importlib.util import find_spec
from pathlib import Path
from unittest.mock import patch

if find_spec("pptx") is None:
    raise unittest.SkipTest("Enable PPTX tools (python-pptx) to run the PPTX tests.")

from PIL import Image
from pptx import Presentation
from pptx.dml.color import RGBColor
from pptx.enum.text import MSO_AUTO_SIZE
from pptx.util import Inches, Pt

from tools.pptx.slides import edit_pptx, inspect_pptx, read_pptx


class PptxToolsTests(unittest.TestCase):
    def setUp(self) -> None:
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.project = self.root / "project"
        self.project.mkdir()
        self.read_only = self.project / "read_only"
        self.read_only.mkdir()
        self.template = self.read_only / "template.pptx"
        self.output = self.project / "deck.pptx"
        self.image = self.project / "chart.png"

        self.enterContext(patch("security.get_allowed_dirs", return_value=[self.project]))
        self.enterContext(patch("config.get_read_only_dirs", return_value=[self.read_only]))

        self._build_template(self.template)
        Image.new("RGB", (400, 200), color=(30, 60, 120)).save(self.image)

    def _build_template(self, path: Path) -> None:
        prs = Presentation()
        prs.slide_width = Inches(13.333)
        prs.slide_height = Inches(7.5)

        # Slide 1: Title + Subtitle with explicit run styling and split placeholder
        slide1 = prs.slides.add_slide(prs.slide_layouts[0])
        title = slide1.shapes.title
        title.text = ""
        p = title.text_frame.paragraphs[0]
        r = p.add_run()
        r.text = "Template Title"
        r.font.name = "Georgia"
        r.font.size = Pt(36)
        r.font.bold = True
        r.font.color.rgb = RGBColor(0x2E, 0x29, 0x66)

        subtitle = slide1.placeholders[1]
        subtitle.text = ""
        sp = subtitle.text_frame.paragraphs[0]
        for chunk in ("Author: ", "{{", "NAME", "}}"):
            sr = sp.add_run()
            sr.text = chunk
            sr.font.name = "Calibri"
            sr.font.size = Pt(20)
            sr.font.italic = True
        slide1.notes_slide.notes_text_frame.text = "Opening note for {{NAME}}"

        # Slide 2: Content + Table + small box for overflow testing
        slide2 = prs.slides.add_slide(prs.slide_layouts[1])
        slide2.shapes.title.text = "Agenda"
        body = slide2.placeholders[1]
        body.text = "Point one"
        p2 = body.text_frame.add_paragraph()
        p2.text = "Sub point"
        p2.level = 1

        tbl_shape = slide2.shapes.add_table(2, 2, Inches(1.0), Inches(4.5), Inches(5.0), Inches(1.5))
        cell00 = tbl_shape.table.cell(0, 0)
        cell00.text = ""
        cr = cell00.text_frame.paragraphs[0].add_run()
        cr.text = "Metric"
        cr.font.bold = True
        tbl_shape.table.cell(0, 1).text = "Value"
        tbl_shape.table.cell(1, 0).text = "Accuracy"
        tbl_shape.table.cell(1, 1).text = "90%"

        small_box = slide2.shapes.add_textbox(Inches(8.0), Inches(5.0), Inches(2.0), Inches(0.6))
        small_box.name = "SmallBadge"
        sb_run = small_box.text_frame.paragraphs[0].add_run()
        sb_run.text = "Short"
        sb_run.font.size = Pt(18)

        prs.save(str(path))

    def test_inspect_and_read_pptx(self) -> None:
        info = inspect_pptx(str(self.template))
        self.assertEqual(info["slide_count"], 2)
        self.assertEqual(info["aspect_ratio"], "16:9")
        self.assertGreater(len(info["slide_layouts"]), 0)
        self.assertTrue(info["slides"][0]["has_notes"])
        title_shape = next(s for s in info["slides"][0]["shapes"] if s["placeholder_idx"] == 0)
        self.assertEqual(title_shape["estimated_font_pt"], 36.0)
        self.assertGreater(title_shape["estimated_max_chars"], 10)

        # Truncation limit works safely without slicing Slides directly
        limited = inspect_pptx(str(self.template), include_layouts=False, max_slides=1)
        self.assertTrue(limited["truncated"])
        self.assertEqual(limited["inspected_slides"], 1)
        self.assertNotIn("slide_layouts", limited)

        # Read filtered slide range
        read_all = read_pptx(str(self.template))
        self.assertEqual(read_all["read_slides"], 2)
        read_two = read_pptx(str(self.template), slides="2")
        self.assertEqual(read_two["read_slides"], 1)
        self.assertEqual(read_two["slides"][0]["slide_index"], 2)
        table_shapes = [s for s in read_two["slides"][0]["shapes"] if "table" in s]
        self.assertEqual(len(table_shapes), 1)
        self.assertEqual(table_shapes[0]["table"][1], ["Accuracy", "90%"])

    def test_edit_preview_overflow_and_apply_preserving_styles(self) -> None:
        info = inspect_pptx(str(self.template))
        slide2_shapes = info["slides"][1]["shapes"]
        small_box = next(s for s in slide2_shapes if s["name"] == "SmallBadge")
        table_shape = next(s for s in slide2_shapes if s["has_table"])

        long_text = " ".join(["Overflowing sentence content"] * 12)
        operations = [
            {
                "op": "set_text",
                "slide_index": 1,
                "placeholder_idx": 0,
                "paragraphs": ["Final Research Deck", "Subtitle Line"],
            },
            {
                "op": "replace_text",
                "find": "{{NAME}}",
                "replace": "Dr. Researcher",
                "include_notes": True,
            },
            {
                "op": "set_text",
                "slide_index": 2,
                "shape_id": small_box["shape_id"],
                "paragraphs": [long_text],
            },
            {
                "op": "set_table",
                "slide_index": 2,
                "shape_id": table_shape["shape_id"],
                "cells": [
                    {"row": 0, "col": 0, "text": "KPI"},
                    {"row": 1, "col": 1, "text": "98.5%"},
                ],
            },
            {
                "op": "set_notes",
                "slide_index": 2,
                "text": "Explain table results clearly.",
            },
            {
                "op": "add_slide",
                "layout_index": 1,
            },
            {
                "op": "insert_image",
                "slide_index": 3,
                "image_path": str(self.image),
                "left_in": 1.0,
                "top_in": 1.0,
                "width_in": 4.0,
                "height_in": 4.0,
            },
        ]

        # Step 1: Preview must not write output file and must detect overflow
        preview = edit_pptx(str(self.template), str(self.output), operations, confirm=False)
        self.assertFalse(preview["applied"])
        self.assertTrue(preview["preview"])
        self.assertFalse(self.output.exists())
        self.assertEqual(preview["final_slide_count"], 3)
        self.assertGreaterEqual(len(preview["overflow_warnings"]), 1)
        self.assertEqual(preview["overflow_warnings"][0]["shape_name"], "SmallBadge")

        # Step 2: Apply writes valid PPTX preserving styling, autofit, and image aspect ratio
        applied = edit_pptx(str(self.template), str(self.output), operations, confirm=True)
        self.assertTrue(applied["applied"])
        self.assertTrue(self.output.exists())
        self.assertEqual(applied["final_slide_count"], 3)

        reopened = Presentation(str(self.output))
        self.assertEqual(len(reopened.slides), 3)

        # Style preservation & normAutofit on slide 1 title
        s1_title = reopened.slides[0].shapes.title
        self.assertEqual([p.text for p in s1_title.text_frame.paragraphs], ["Final Research Deck", "Subtitle Line"])
        first_run = s1_title.text_frame.paragraphs[0].runs[0]
        second_run = s1_title.text_frame.paragraphs[1].runs[0]
        self.assertEqual(first_run.font.name, "Georgia")
        self.assertEqual(first_run.font.size, Pt(36))
        self.assertTrue(first_run.font.bold)
        self.assertEqual(first_run.font.color.rgb, RGBColor(0x2E, 0x29, 0x66))
        self.assertEqual(second_run.font.name, "Georgia")
        self.assertEqual(s1_title.text_frame.auto_size, MSO_AUTO_SIZE.TEXT_TO_FIT_SHAPE)

        # Cross-run placeholder replacement preserved run italic styling
        s1_sub = reopened.slides[0].placeholders[1]
        self.assertEqual(s1_sub.text_frame.text, "Author: Dr. Researcher")
        self.assertTrue(any(r.font.italic for r in s1_sub.text_frame.paragraphs[0].runs if r.text))
        self.assertEqual(reopened.slides[0].notes_slide.notes_text_frame.text, "Opening note for Dr. Researcher")

        # Table cell styling preserved
        reopened_table = next(s.table for s in reopened.slides[1].shapes if s.has_table)
        self.assertEqual(reopened_table.cell(0, 0).text, "KPI")
        self.assertTrue(reopened_table.cell(0, 0).text_frame.paragraphs[0].runs[0].font.bold)
        self.assertEqual(reopened_table.cell(1, 1).text, "98.5%")
        self.assertEqual(reopened.slides[1].notes_slide.notes_text_frame.text, "Explain table results clearly.")

        # Proportional image fit (400x200 into 4x4 box -> 4.0in x 2.0in, centered at top=2.0in)
        pic = next(s for s in reopened.slides[2].shapes if s.shape_type.name == "PICTURE")
        self.assertAlmostEqual(pic.width / 914400, 4.0, places=2)
        self.assertAlmostEqual(pic.height / 914400, 2.0, places=2)
        self.assertAlmostEqual(pic.left / 914400, 1.0, places=2)
        self.assertAlmostEqual(pic.top / 914400, 2.0, places=2)

    def test_reorder_and_delete_slides(self) -> None:
        ops = [
            {"op": "reorder_slides", "order": [2, 1]},
            {"op": "delete_slide", "slide_index": 2},
        ]
        result = edit_pptx(str(self.template), str(self.output), ops, confirm=True)
        self.assertEqual(result["final_slide_count"], 1)
        data = read_pptx(str(self.output))
        self.assertEqual(data["slide_count"], 1)
        titles = [p["text"] for s in data["slides"][0]["shapes"] if s["placeholder_idx"] == 0 for p in s["paragraphs"]]
        self.assertEqual(titles, ["Agenda"])

    def test_security_overwrite_readonly_and_zip_guards(self) -> None:
        # Read-only output target rejected
        ro_target = self.read_only / "blocked.pptx"
        with self.assertRaises(PermissionError):
            edit_pptx(
                str(self.template),
                str(ro_target),
                [{"op": "add_slide", "layout_index": 0}],
                confirm=False,
            )

        # Existing output rejected when overwrite=False
        self.output.write_bytes(b"placeholder")
        with self.assertRaises(FileExistsError):
            edit_pptx(
                str(self.template),
                str(self.output),
                [{"op": "add_slide", "layout_index": 0}],
                overwrite=False,
                confirm=False,
            )

        # Oversized/invalid ZIP guard
        bad_pptx = self.project / "bad.pptx"
        with zipfile.ZipFile(bad_pptx, "w", compression=zipfile.ZIP_DEFLATED) as zf:
            zf.writestr("a.txt", "hello")
        with patch("tools.pptx.slides._MAX_UNCOMPRESSED_BYTES", 2):
            with self.assertRaisesRegex(ValueError, "uncompressed size limit"):
                inspect_pptx(str(bad_pptx))


if __name__ == "__main__":
    unittest.main()
