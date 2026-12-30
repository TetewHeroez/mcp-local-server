import tempfile
import unittest
import zipfile
from importlib.util import find_spec
from io import BytesIO
from pathlib import Path
from unittest.mock import patch

if find_spec("pptx") is None:
    raise unittest.SkipTest("Enable PPTX tools (python-pptx) to run the PPTX tests.")

from PIL import Image
from pptx import Presentation
from pptx.dml.color import RGBColor
from pptx.enum.shapes import MSO_SHAPE
from pptx.enum.text import MSO_ANCHOR, MSO_AUTO_SIZE, PP_ALIGN
from pptx.oxml.ns import qn
from pptx.oxml.xmlchemy import OxmlElement
from pptx.util import Inches, Pt
from pydantic import ValidationError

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
        self.photo_tall = self.project / "portrait.jpg"

        self.enterContext(patch("security.get_allowed_dirs", return_value=[self.project]))
        self.enterContext(patch("config.get_read_only_dirs", return_value=[self.read_only]))

        self._build_template(self.template)
        Image.new("RGB", (400, 200), color=(30, 60, 120)).save(self.image)
        Image.new("RGB", (300, 600), color=(180, 70, 40)).save(self.photo_tall, format="JPEG")

    def _build_template(self, path: Path) -> None:
        prs = Presentation()
        prs.slide_width = Inches(13.333)
        prs.slide_height = Inches(7.5)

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

    def test_inspect_read_theme_and_style_introspection(self) -> None:
        info = inspect_pptx(str(self.template))
        self.assertEqual(info["slide_count"], 2)
        self.assertEqual(info["aspect_ratio"], "16:9")
        self.assertGreater(len(info["slide_layouts"]), 0)
        self.assertTrue(info["slides"][0]["has_notes"])
        self.assertIn("layout_summary", info)
        self.assertIn("layout_issues", info)

        # Theme palette & font introspection
        theme = info["theme"]
        self.assertIn("colors", theme)
        self.assertIn("accent1", theme["colors"])
        self.assertTrue(theme["colors"]["accent1"].startswith("#"))
        self.assertIsNotNone(theme["major_font"])
        self.assertIsNotNone(theme["minor_font"])

        # Shape font name & color introspection
        title_shape = next(s for s in info["slides"][0]["shapes"] if s["placeholder_idx"] == 0)
        self.assertEqual(title_shape["estimated_font_pt"], 36.0)
        self.assertEqual(title_shape["font_name"], "Georgia")
        self.assertEqual(title_shape["font_color_hex"], "#2E2966")
        self.assertGreater(title_shape["estimated_max_chars"], 10)
        self.assertIn("right_in", title_shape)
        self.assertIn("bottom_in", title_shape)
        self.assertFalse(title_shape["has_chart"])
        self.assertFalse(title_shape["has_picture"])

        limited = inspect_pptx(str(self.template), include_layouts=False, max_slides=1)
        self.assertTrue(limited["truncated"])
        self.assertEqual(limited["inspected_slides"], 1)
        self.assertNotIn("slide_layouts", limited)

        summary = inspect_pptx(str(self.template), include_layouts=False, summary_only=True, slides="2")
        self.assertEqual(summary["inspected_slides"], 1)
        self.assertEqual(summary["slides"][0]["slide_index"], 2)
        self.assertNotIn("shapes", summary["slides"][0])
        self.assertGreaterEqual(summary["slides"][0]["text_slot_count"], 2)
        self.assertEqual(summary["slides"][0]["table_count"], 1)
        self.assertEqual(summary["slides"][0]["chart_count"], 0)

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

        preview = edit_pptx(str(self.template), str(self.output), operations, confirm=False)
        self.assertFalse(preview["applied"])
        self.assertTrue(preview["preview"])
        self.assertFalse(self.output.exists())
        self.assertEqual(preview["final_slide_count"], 3)
        self.assertGreaterEqual(len(preview["overflow_warnings"]), 1)
        self.assertEqual(preview["overflow_warnings"][0]["shape_name"], "SmallBadge")
        self.assertGreaterEqual(preview["layout_summary"]["text_overflow"], 1)

        applied = edit_pptx(str(self.template), str(self.output), operations, confirm=True)
        self.assertTrue(applied["applied"])
        self.assertTrue(self.output.exists())
        self.assertEqual(applied["final_slide_count"], 3)

        reopened = Presentation(str(self.output))
        self.assertEqual(len(reopened.slides), 3)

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

        s1_sub = reopened.slides[0].placeholders[1]
        self.assertEqual(s1_sub.text_frame.text, "Author: Dr. Researcher")
        self.assertTrue(any(r.font.italic for r in s1_sub.text_frame.paragraphs[0].runs if r.text))
        self.assertEqual(reopened.slides[0].notes_slide.notes_text_frame.text, "Opening note for Dr. Researcher")

        reopened_table = next(s.table for s in reopened.slides[1].shapes if s.has_table)
        self.assertEqual(reopened_table.cell(0, 0).text, "KPI")
        self.assertTrue(reopened_table.cell(0, 0).text_frame.paragraphs[0].runs[0].font.bold)
        self.assertEqual(reopened_table.cell(1, 1).text, "98.5%")
        self.assertEqual(reopened.slides[1].notes_slide.notes_text_frame.text, "Explain table results clearly.")

        pic = next(s for s in reopened.slides[2].shapes if s.shape_type.name == "PICTURE")
        self.assertAlmostEqual(pic.width / 914400, 4.0, places=2)
        self.assertAlmostEqual(pic.height / 914400, 2.0, places=2)
        self.assertAlmostEqual(pic.left / 914400, 1.0, places=2)
        self.assertAlmostEqual(pic.top / 914400, 2.0, places=2)

    def test_replace_image_inplace_cover_and_masked_autoshape(self) -> None:
        # Create a deck with: (1) picture behind a text overlay, (2) oval AutoShape filled with an image
        src = self.project / "photo_tpl.pptx"
        prs = Presentation()
        prs.slide_width = Inches(13.333)
        prs.slide_height = Inches(7.5)
        slide = prs.slides.add_slide(prs.slide_layouts[6])

        # Square picture frame (3x3in) at index 0 in z-order
        pic = slide.shapes.add_picture(str(self.image), Inches(1.0), Inches(1.0), width=Inches(3.0), height=Inches(3.0))
        pic.name = "HeroPhoto"

        # Overlay label at index 1 in z-order
        overlay = slide.shapes.add_textbox(Inches(1.2), Inches(3.2), Inches(2.6), Inches(0.5))
        overlay.name = "OverlayCaption"
        overlay.text_frame.text = "Caption stays on top"

        # Oval AutoShape with picture fill (masked shape, like Slidesgo/Canva)
        oval = slide.shapes.add_shape(MSO_SHAPE.OVAL, Inches(5.0), Inches(1.0), Inches(3.0), Inches(3.0))
        oval.name = "MaskedOval"
        _, r_id = slide.part.get_or_add_image_part(str(self.image))
        sp_pr = oval._element.find(qn("p:spPr"))
        blip_fill = OxmlElement("a:blipFill")
        blip = OxmlElement("a:blip")
        blip.set(qn("r:embed"), r_id)
        blip_fill.append(blip)
        stretch = OxmlElement("a:stretch")
        stretch.append(OxmlElement("a:fillRect"))
        blip_fill.append(stretch)
        sp_pr.append(blip_fill)

        prs.save(str(src))

        inspected = inspect_pptx(str(src), include_layouts=False)
        shapes_by_name = {s["name"]: s for s in inspected["slides"][0]["shapes"]}
        self.assertTrue(shapes_by_name["HeroPhoto"]["has_picture"])
        self.assertTrue(shapes_by_name["MaskedOval"]["has_picture"])
        self.assertEqual(inspected["slides"][0]["picture_count"], 2)

        hero_id = shapes_by_name["HeroPhoto"]["shape_id"]
        oval_id = shapes_by_name["MaskedOval"]["shape_id"]

        # Duplicate slide 1 -> replace images on slide 2 ONLY -> slide 1 original blobs must remain untouched
        ops = [
            {"op": "duplicate_slide", "slide_index": 1, "count": 1},
            {
                "op": "replace_image",
                "slide_index": 2,
                "shape_id": hero_id,
                "image_path": str(self.photo_tall),
                "fit_mode": "cover",
            },
            {
                "op": "replace_image",
                "slide_index": 2,
                "shape_id": oval_id,
                "image_path": str(self.photo_tall),
                "fit_mode": "contain",
                "background_hex": "#F3EDE6",
            },
            {
                "op": "insert_image",
                "slide_index": 2,
                "image_path": str(self.photo_tall),
                "left_in": 9.0,
                "top_in": 1.0,
                "width_in": 3.0,
                "height_in": 2.0,
                "fit_mode": "cover",
            },
        ]
        applied = edit_pptx(str(src), str(self.output), ops, confirm=True)
        self.assertEqual(applied["final_slide_count"], 2)

        reopened = Presentation(str(self.output))
        s1_shapes = list(reopened.slides[0].shapes)
        s2_shapes = list(reopened.slides[1].shapes)

        # Z-order preserved on slide 2: HeroPhoto (0) stays behind OverlayCaption (1)
        self.assertEqual(s2_shapes[0].name, "HeroPhoto")
        self.assertEqual(s2_shapes[1].name, "OverlayCaption")
        self.assertEqual(s2_shapes[2].name, "MaskedOval")

        # Slide 1 HeroPhoto still has original 400x200 image; Slide 2 HeroPhoto has center-cropped 300x300 square!
        with Image.open(BytesIO(s1_shapes[0].image.blob)) as img1:
            self.assertEqual(img1.size, (400, 200))
        with Image.open(BytesIO(s2_shapes[0].image.blob)) as img2:
            self.assertEqual(img2.size[0], img2.size[1])
            self.assertEqual(img2.size, (300, 300))

        # MaskedOval on slide 2 updated its r:embed to a new square contain-padded image
        oval_blip = s2_shapes[2]._element.find(qn("p:spPr")).find(qn("a:blipFill")).find(qn("a:blip"))
        oval_rid = oval_blip.get(qn("r:embed"))
        oval_part = reopened.slides[1].part.related_part(oval_rid)
        with Image.open(BytesIO(oval_part.blob)) as oval_img:
            self.assertEqual(oval_img.size[0], oval_img.size[1])

        # Inserted cover image fills exact 3x2 box
        inserted_pic = s2_shapes[3]
        self.assertAlmostEqual(inserted_pic.width / 914400, 3.0, places=2)
        self.assertAlmostEqual(inserted_pic.height / 914400, 2.0, places=2)

    def test_native_chart_add_inspect_read_and_replace_data(self) -> None:
        ops_add = [
            {
                "op": "add_slide",
                "layout_index": 6,
            },
            {
                "op": "add_chart",
                "slide_index": 3,
                "chart_type": "column_clustered",
                "left_in": 1.0,
                "top_in": 1.2,
                "width_in": 6.5,
                "height_in": 4.2,
                "name": "SurvivalChart",
                "title": "Survival Rate (%)",
                "categories": ["Control", "BSF", "Superworm"],
                "series": [
                    {"name": "Week 1", "values": [95, 92, 88], "color_hex": "#A9572A"},
                    {"name": "Week 4", "values": [90, 86, 81], "color_hex": "#322A23"},
                ],
                "has_legend": True,
                "legend_position": "bottom",
                "show_data_labels": True,
            },
        ]
        added = edit_pptx(str(self.template), str(self.output), ops_add, confirm=True)
        chart_id = added["operations_summary"][1]["shape_id"]

        # Inspect sees chart metadata
        info = inspect_pptx(str(self.output), include_layouts=False, slides="3")
        self.assertEqual(info["slides"][0]["chart_count"], 1)
        cshape = next(s for s in info["slides"][0]["shapes"] if s["shape_id"] == chart_id)
        self.assertTrue(cshape["has_chart"])
        self.assertEqual(cshape["chart_info"]["title"], "Survival Rate (%)")
        self.assertEqual(cshape["chart_info"]["series_names"], ["Week 1", "Week 4"])

        # Read extracts full categories & values
        read_out = read_pptx(str(self.output), slides="3")
        chart_data = read_out["slides"][0]["shapes"][0]["chart"]
        self.assertEqual(chart_data["categories"], ["Control", "BSF", "Superworm"])
        self.assertEqual(chart_data["series"][0]["values"], [95, 92, 88])

        # Update chart data in-place with set_chart_data
        updated_path = self.project / "deck_chart_updated.pptx"
        ops_edit = [
            {
                "op": "set_chart_data",
                "slide_index": 3,
                "shape_id": chart_id,
                "title": "Updated Reduction (%)",
                "categories": ["Plastic A", "Plastic B"],
                "series": [
                    {"name": "Mass Loss", "values": [42.5, 67.8], "color_hex": "#2E7D32"},
                ],
                "number_format": "0.0",
                "has_legend": False,
            }
        ]
        edit_pptx(str(self.output), str(updated_path), ops_edit, confirm=True)
        read_updated = read_pptx(str(updated_path), slides="3")
        updated_chart = read_updated["slides"][0]["shapes"][0]["chart"]
        self.assertEqual(updated_chart["title"], "Updated Reduction (%)")
        self.assertFalse(updated_chart["has_legend"])
        self.assertEqual(updated_chart["categories"], ["Plastic A", "Plastic B"])
        self.assertEqual(updated_chart["series"][0]["name"], "Mass Loss")
        self.assertEqual(updated_chart["series"][0]["values"], [42.5, 67.8])

    def test_inline_rich_runs_superscript_subscript_and_hyperlink(self) -> None:
        ops = [
            {
                "op": "set_text",
                "slide_index": 1,
                "placeholder_idx": 1,
                "paragraphs": [
                    {
                        "align": "left",
                        "runs": [
                            {"text": "Reduksi ", "bold": True, "color_hex": "#A9572A"},
                            {"text": "CO"},
                            {"text": "2", "baseline": "subscript"},
                            {"text": " mencapai 10"},
                            {"text": "-3", "baseline": "superscript"},
                            {"text": " g/m"},
                            {"text": "2", "baseline": "superscript"},
                            {"text": " — "},
                            {
                                "text": "Referensi DOI",
                                "underline": True,
                                "color_hex": "#1B4F72",
                                "hyperlink": "https://doi.org/10.1000/xyz123",
                            },
                        ],
                    }
                ],
            }
        ]
        edit_pptx(str(self.template), str(self.output), ops, confirm=True)

        read_rich = read_pptx(str(self.output), slides="1", include_runs=True)
        sub_shape = next(s for s in read_rich["slides"][0]["shapes"] if s["placeholder_idx"] == 1)
        runs = sub_shape["paragraphs"][0]["runs"]
        self.assertEqual(len(runs), 9)
        self.assertTrue(runs[0]["bold"])
        self.assertEqual(runs[0]["color_hex"], "#A9572A")
        self.assertEqual(runs[2]["baseline"], "subscript")
        self.assertEqual(runs[4]["baseline"], "superscript")
        self.assertTrue(runs[8]["underline"])
        self.assertEqual(runs[8]["hyperlink"], "https://doi.org/10.1000/xyz123")

        # Unsafe hyperlink scheme rejected
        with self.assertRaises(ValidationError):
            edit_pptx(
                str(self.template),
                str(self.project / "bad_link.pptx"),
                [
                    {
                        "op": "set_text",
                        "slide_index": 1,
                        "placeholder_idx": 1,
                        "paragraphs": [
                            {"runs": [{"text": "Click", "hyperlink": "javascript:alert(1)"}]}
                        ],
                    }
                ],
                confirm=False,
            )

    def test_duplicate_select_and_batch_delete_slides(self) -> None:
        rich_tpl = self.project / "slidesgo_like.pptx"
        prs = Presentation(str(self.template))
        prs.slides[1].shapes.add_picture(str(self.image), Inches(8.0), Inches(1.2), width=Inches(2.0))
        slide3 = prs.slides.add_slide(prs.slide_layouts[1])
        slide3.shapes.title.text = "ALTERNATIVE RESOURCES"
        slide3.placeholders[1].text = "Use our editable graphic resources and Mercury is the closest planet."
        prs.save(str(rich_tpl))

        inspected = inspect_pptx(str(rich_tpl), include_layouts=False)
        self.assertTrue(inspected["slides"][2]["is_boilerplate"])
        self.assertGreaterEqual(inspected["layout_summary"]["template_leftover"], 1)

        ops = [
            {"op": "select_slides", "slides": [1, 2, 2]},
            {"op": "set_text", "slide_index": 2, "placeholder_idx": 0, "paragraphs": ["Section A"]},
            {"op": "set_text", "slide_index": 3, "placeholder_idx": 0, "paragraphs": ["Section B"]},
            {"op": "duplicate_slide", "slide_index": 3, "insert_at": 2, "count": 1},
            {"op": "set_text", "slide_index": 2, "placeholder_idx": 0, "paragraphs": ["Inserted Copy"]},
            {"op": "delete_slides", "slide_indices": [4, 1]},
        ]
        applied = edit_pptx(str(rich_tpl), str(self.output), ops, confirm=True)
        self.assertEqual(applied["final_slide_count"], 2)
        self.assertEqual(applied["layout_summary"]["template_leftover"], 0)

        reopened = Presentation(str(self.output))
        self.assertEqual(len(reopened.slides), 2)
        self.assertEqual(reopened.slides[0].shapes.title.text, "Inserted Copy")
        self.assertEqual(reopened.slides[1].shapes.title.text, "Section A")
        for slide in reopened.slides:
            pics = [s for s in slide.shapes if s.shape_type.name == "PICTURE"]
            self.assertEqual(len(pics), 1)
            self.assertGreater(len(pics[0].image.blob), 0)

    def test_smart_autofit_formatting_and_shape_layout_controls(self) -> None:
        deck = self.project / "layout_source.pptx"
        prs = Presentation()
        prs.slide_width = Inches(13.333)
        prs.slide_height = Inches(7.5)
        slide = prs.slides.add_slide(prs.slide_layouts[6])

        box = slide.shapes.add_textbox(Inches(0.8), Inches(0.8), Inches(4.5), Inches(1.2))
        box.name = "HeroTitle"
        r = box.text_frame.paragraphs[0].add_run()
        r.text = "SHORT"
        r.font.size = Pt(32)
        r.font.bold = True

        extra = slide.shapes.add_textbox(Inches(0.8), Inches(1.4), Inches(4.5), Inches(1.0))
        extra.name = "OverlappingCard"
        extra.text_frame.text = "Initial colliding text"

        oob = slide.shapes.add_textbox(Inches(12.5), Inches(6.8), Inches(2.0), Inches(1.0))
        oob.name = "StrayBadge"
        oob.text_frame.text = "Outside edge"

        prs.save(str(deck))

        before = inspect_pptx(str(deck), include_layouts=False)
        self.assertGreaterEqual(before["layout_summary"]["text_overlap"], 1)
        self.assertGreaterEqual(before["layout_summary"]["out_of_bounds"], 1)

        hero_id = next(s["shape_id"] for s in before["slides"][0]["shapes"] if s["name"] == "HeroTitle")
        card_id = next(s["shape_id"] for s in before["slides"][0]["shapes"] if s["name"] == "OverlappingCard")
        stray_id = next(s["shape_id"] for s in before["slides"][0]["shapes"] if s["name"] == "StrayBadge")

        ops = [
            {
                "op": "set_text",
                "slide_index": 1,
                "shape_id": hero_id,
                "paragraphs": [
                    "PENGARUH KOMPONEN NUTRISI TERHADAP REDUKSI DAN SURVIVAL RATE SUPERWORM DAN BSF"
                ],
                "align": "center",
                "vertical_anchor": "middle",
                "color_hex": "#322a23",
                "line_spacing": 1.1,
                "min_font_pt": 10.0,
            },
            {
                "op": "update_shape",
                "slide_index": 1,
                "shape_id": card_id,
                "left_in": 0.8,
                "top_in": 2.4,
                "width_in": 5.5,
                "height_in": 2.2,
                "fill_color_hex": "#f3ede6",
            },
            {
                "op": "set_text",
                "slide_index": 1,
                "shape_id": card_id,
                "paragraphs": [
                    {"text": "Point pertama yang rapi", "bullet": True, "bold": True},
                    {"text": "Point kedua tanpa tumpang tindih", "bullet": True, "italic": True},
                ],
                "font_name": "IBM Plex Sans",
                "font_size_pt": 14.0,
                "space_after_pt": 4.0,
                "margin_lr_in": 0.15,
                "margin_tb_in": 0.1,
            },
            {
                "op": "delete_shape",
                "slide_index": 1,
                "shape_id": stray_id,
            },
            {
                "op": "add_textbox",
                "slide_index": 1,
                "left_in": 6.8,
                "top_in": 2.4,
                "width_in": 5.5,
                "height_in": 2.0,
                "name": "RightNotes",
                "paragraphs": ["Catatan ringkas di kolom kanan."],
                "font_size_pt": 16.0,
                "align": "left",
                "color_hex": "#a9572a",
            },
        ]

        applied = edit_pptx(str(deck), str(self.output), ops, confirm=True)
        self.assertEqual(applied["layout_summary"]["total_issues"], 0)
        self.assertEqual(applied["overflow_warnings"], [])
        self.assertIn("auto_fitted_to_pt", applied["operations_summary"][0])
        self.assertLess(applied["operations_summary"][0]["auto_fitted_to_pt"], 32.0)

        reopened = Presentation(str(self.output))
        shapes_by_name = {s.name: s for s in reopened.slides[0].shapes}
        self.assertNotIn("StrayBadge", shapes_by_name)
        self.assertIn("RightNotes", shapes_by_name)

        hero = shapes_by_name["HeroTitle"]
        self.assertLess(hero.text_frame.paragraphs[0].runs[0].font.size.pt, 32.0)
        self.assertEqual(hero.text_frame.paragraphs[0].alignment, PP_ALIGN.CENTER)
        self.assertEqual(hero.text_frame.vertical_anchor, MSO_ANCHOR.MIDDLE)
        self.assertEqual(hero.text_frame.paragraphs[0].runs[0].font.color.rgb, RGBColor(0x32, 0x2A, 0x23))

        card = shapes_by_name["OverlappingCard"]
        self.assertAlmostEqual(card.top / 914400, 2.4, places=2)
        self.assertAlmostEqual(card.width / 914400, 5.5, places=2)
        p0_ppr = card.text_frame.paragraphs[0]._p.find(qn("a:pPr"))
        self.assertIsNotNone(p0_ppr.find(qn("a:buChar")))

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
        ro_target = self.read_only / "blocked.pptx"
        with self.assertRaises(PermissionError):
            edit_pptx(
                str(self.template),
                str(ro_target),
                [{"op": "add_slide", "layout_index": 0}],
                confirm=False,
            )

        self.output.write_bytes(b"placeholder")
        with self.assertRaises(FileExistsError):
            edit_pptx(
                str(self.template),
                str(self.output),
                [{"op": "add_slide", "layout_index": 0}],
                overwrite=False,
                confirm=False,
            )

        bad_pptx = self.project / "bad.pptx"
        with zipfile.ZipFile(bad_pptx, "w", compression=zipfile.ZIP_DEFLATED) as zf:
            zf.writestr("a.txt", "hello")
        with patch("tools.pptx.slides._MAX_UNCOMPRESSED_BYTES", 2):
            with self.assertRaisesRegex(ValueError, "uncompressed size limit"):
                inspect_pptx(str(bad_pptx))


if __name__ == "__main__":
    unittest.main()
