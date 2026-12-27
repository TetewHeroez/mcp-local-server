import os
import tempfile
import unittest
import zipfile
from importlib.util import find_spec
from pathlib import Path
from unittest.mock import patch

if find_spec("docx") is None:
    raise unittest.SkipTest("Enable Word to run the DOCX tests.")

from docx import Document
from docx.document import Document as WordDocument
from docx.enum.section import WD_ORIENT
from docx.enum.style import WD_STYLE_TYPE
from docx.enum.table import WD_CELL_VERTICAL_ALIGNMENT, WD_TABLE_ALIGNMENT
from docx.enum.text import WD_ALIGN_PARAGRAPH
from docx.oxml import OxmlElement, parse_xml
from docx.oxml.ns import qn
from docx.shared import Cm, Inches
from PIL import Image

from tools.word import docx as docx_tools
from tools.word.docx import create_docx, edit_docx, read_docx


_FONT_THEMES = ("asciiTheme", "hAnsiTheme", "cstheme", "eastAsiaTheme")


def _seed_theme_fonts(target) -> None:
    fonts = target.element.get_or_add_rPr().get_or_add_rFonts()
    for attr in _FONT_THEMES:
        fonts.set(qn(f"w:{attr}"), "majorAscii")


class DocxToolsTests(unittest.TestCase):
    def setUp(self) -> None:
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.project = self.root / "project"
        self.project.mkdir()
        self.read_only = self.project / "read_only"
        self.read_only.mkdir()
        self.source = self.project / "notes.docx"
        self.target = self.project / "copy.docx"
        self.enterContext(patch("security.get_allowed_dirs", return_value=[self.project]))
        self.enterContext(patch("config.get_read_only_dirs", return_value=[self.read_only]))

    def assert_update_fields_enabled(self, path: Path) -> None:
        with zipfile.ZipFile(path) as archive:
            settings = parse_xml(archive.read("word/settings.xml"))
        updates = settings.findall(qn("w:updateFields"))
        self.assertEqual(len(updates), 1)
        self.assertEqual(updates[0].get(qn("w:val")), "true")

    def assert_complex_field(self, paragraph, instruction: str, placeholder: str) -> None:
        runs = paragraph.runs
        self.assertEqual(len(runs), 5)
        for position, kind in ((0, "begin"), (2, "separate"), (4, "end")):
            marker = runs[position].element.find(qn("w:fldChar"))
            self.assertIsNotNone(marker)
            self.assertEqual(marker.get(qn("w:fldCharType")), kind)
            if kind == "begin":
                self.assertEqual(marker.get(qn("w:dirty")), "true")
        code = runs[1].element.find(qn("w:instrText"))
        self.assertEqual(code.get(qn("xml:space")), "preserve")
        self.assertEqual(code.text, f" {instruction} ")
        self.assertEqual(runs[3].element.find(qn("w:t")).text, placeholder)

    def test_protected_elements_and_body_indices_inside_content_controls(self) -> None:
        doc = Document()
        doc.add_paragraph("Ordinary")
        wrapped = doc.add_paragraph("Citation")
        control = OxmlElement("w:sdt")
        wrapped._p.addprevious(control)
        content = OxmlElement("w:sdtContent")
        control.append(content)
        content.append(wrapped._p)
        doc.add_paragraph("Simple")._p.append(OxmlElement("w:fldSimple"))
        mixed = doc.add_paragraph("Mixed")
        mixed._p.append(OxmlElement("w:sdt"))
        mixed.add_run()._r.append(OxmlElement("w:fldChar"))
        mixed._p.append(OxmlElement("m:oMath"))
        doc.add_paragraph("Formula")._p.append(OxmlElement("m:oMathPara"))
        doc.save(str(self.source))

        result = read_docx(str(self.source))
        self.assertEqual(result["section_count"], 1)
        self.assertEqual(result["paragraph_count"], 5)
        self.assertEqual([p["protected_elements"] for p in result["paragraphs"]], [
            [], ["sdt"], ["field"], ["sdt", "field", "equation"], ["equation"],
        ])
        self.assertEqual(result["paragraphs"][1]["text"], "Citation")
        update = {"op": "update_paragraph", "index": 1, "text": "Revised"}
        for index, kind in ((1, "sdt"), (2, "field"), (3, "equation"), (4, "equation")):
            with self.subTest(index=index), self.assertRaisesRegex(ValueError, rf"{index}.*{kind}"):
                edit_docx(str(self.source), [{**update, "index": index}])
        edit_docx(str(self.source), [{**update, "allow_overwrite_protected": True}], confirm=True)
        self.assertEqual(read_docx(str(self.source))["paragraphs"][1]["text"], "Revised")

    def test_protected_replacements_skip_original_indices_and_allow_explicit_override(self) -> None:
        doc = Document()
        doc.add_paragraph("Old")
        for tag in ("w:sdt", "w:fldSimple", "m:oMath"):
            doc.add_paragraph("Old")._p.append(OxmlElement(tag))
        doc.save(str(self.source))
        original = self.source.read_bytes()
        replace = {"op": "replace_text", "old_text": "Old", "new_text": "New"}
        operations = [
            {"op": "insert_paragraph", "index": 0, "text": "Introduction"},
            {"op": "format_paragraphs", "indices": [1, 2, 3], "bold": True},
            replace,
        ]
        preview = edit_docx(str(self.source), operations)
        self.assertEqual(preview["skipped_protected_paragraphs"], [1, 2, 3])
        self.assertEqual(self.source.read_bytes(), original)
        saved = edit_docx(str(self.source), operations, confirm=True)
        self.assertEqual(saved["skipped_protected_paragraphs"], [1, 2, 3])
        paragraphs = Document(str(self.source)).paragraphs
        self.assertEqual([p.text for p in paragraphs], ["Introduction", "New", "Old", "Old", "Old"])
        for paragraph, tag in zip(paragraphs[2:], ("w:sdt", "w:fldSimple", "m:oMath"), strict=True):
            self.assertTrue(paragraph.runs[0].bold)
            self.assertIsNotNone(paragraph._p.find(qn(tag)))

        result = edit_docx(str(self.source), [{**replace, "allow_overwrite_protected": True}], confirm=True)
        self.assertEqual(result["skipped_protected_paragraphs"], [])
        self.assertEqual(result["changes_count"], 3)
        self.assertEqual([p.text for p in Document(str(self.source)).paragraphs[2:]], ["New"] * 3)

    def test_protected_override_replaces_cached_results_and_math_without_editing_field_code(self) -> None:
        doc = Document()
        paragraph = doc.add_paragraph()
        control = OxmlElement("w:sdt")
        content = OxmlElement("w:sdtContent")
        control.append(content)
        paragraph._p.append(control)
        field = OxmlElement("w:fldSimple")
        field.set(qn("w:instr"), " REF Old ")
        paragraph._p.append(field)
        equation = OxmlElement("m:oMath")
        paragraph._p.append(equation)
        for parent, prefix in ((content, "w"), (field, "w"), (equation, "m")):
            run = OxmlElement(f"{prefix}:r")
            node = OxmlElement(f"{prefix}:t")
            node.text = "Old"
            run.append(node)
            parent.append(run)
        doc.save(str(self.source))

        result = edit_docx(str(self.source), [{
            "op": "replace_text", "old_text": "Old", "new_text": "New", "allow_overwrite_protected": True,
        }], confirm=True)
        self.assertEqual(result["changes_count"], 3)
        saved = Document(str(self.source)).paragraphs[0]._p
        self.assertEqual([node.text for node in saved.xpath(".//w:t | .//m:t")], ["New"] * 3)
        self.assertEqual(saved.find(qn("w:fldSimple")).get(qn("w:instr")), " REF Old ")

    def test_insert_toc_preview_then_atomic_save_before_original_anchor(self) -> None:
        doc = Document()
        doc.add_paragraph("Cover")
        doc.add_heading("Introduction", level=1)
        doc.add_heading("Detail", level=4)
        doc.save(str(self.source))
        original = self.source.read_bytes()
        operations = [
            {"op": "insert_paragraph", "index": 1, "text": "Preface"},
            {"op": "insert_toc", "index": 1, "page_break_after": True},
        ]
        with patch.object(WordDocument, "save") as save:
            preview = edit_docx(str(self.source), operations)
            save.assert_not_called()
        self.assertFalse(preview["confirmed"])
        self.assertFalse(preview["applied"])
        self.assertEqual(self.source.read_bytes(), original)
        self.assertEqual(preview["changes"][1]["detected_headings_count"], 1)
        self.assertIn("Update Field", preview["changes"][1]["note"])

        with patch("os.replace", wraps=os.replace) as replace:
            result = edit_docx(str(self.source), operations, confirm=True)
        replace.assert_called_once()
        temporary, destination = map(Path, replace.call_args.args)
        self.assertEqual(destination, self.source)
        self.assertEqual(temporary.parent, self.source.parent)
        self.assertFalse(temporary.exists())
        self.assertTrue(result["applied"])
        self.assertEqual(result["changes"], preview["changes"])
        before, preface, title, field, page, chapter, detail = Document(str(self.source)).paragraphs
        self.assertEqual([p.text for p in (before, preface, chapter, detail)], [
            "Cover", "Preface", "Introduction", "Detail",
        ])
        self.assertEqual(title.text, "DAFTAR ISI")
        self.assertEqual(title.style.name, "Normal")
        self.assertTrue(title.runs[0].bold)
        self.assertEqual(title.alignment, WD_ALIGN_PARAGRAPH.CENTER)
        self.assert_complex_field(
            field, r'TOC \o "1-3" \h \z \u',
            "Klik kanan lalu pilih 'Update Field' di Microsoft Word untuk memperbarui Daftar Isi.",
        )
        self.assertEqual(page._p.xpath("./w:r/w:br/@w:type"), ["page"])
        self.assert_update_fields_enabled(self.source)

    def test_toc_at_end_respects_range_outline_levels_and_reuses_update_flag(self) -> None:
        doc = Document()
        doc.add_heading("Chapter", level=1)
        doc.add_heading("Section", level=2)
        doc.add_heading("Appendix", level=9)
        for paragraph, value in (
            (doc.paragraphs[1], 1),  # Heading 2 with an explicit level counts once.
            (doc.add_paragraph("Custom heading"), 2),  # Word stores level 3 as 2.
            (doc.add_paragraph("Body"), 9),
        ):
            level = OxmlElement("w:outlineLvl")
            level.set(qn("w:val"), str(value))
            paragraph._p.get_or_add_pPr().append(level)
        flag = OxmlElement("w:updateFields")
        flag.set(qn("w:val"), "false")
        doc.settings.element.append(flag)
        doc.save(str(self.source))
        operation = {
            "op": "insert_toc", "index": "end", "title": None, "min_level": 2, "max_level": 3,
            "hyperlinks": False, "hide_in_web": False, "placeholder_text": "Update <TOC> & pages",
        }
        summary = edit_docx(str(self.source), [operation], confirm=True)["changes"][0]
        self.assertEqual(summary["detected_headings_count"], 2)
        paragraphs = Document(str(self.source)).paragraphs
        self.assertEqual(len(paragraphs), 6)
        self.assert_complex_field(paragraphs[-1], r'TOC \o "2-3" \u', operation["placeholder_text"])
        self.assert_update_fields_enabled(self.source)

        edit_docx(str(self.source), [
            {**operation, "title": "", "use_outline_levels": False},
            {**operation, "title": "Contents", "title_align": "right", "title_style": "Title"},
        ], confirm=True)
        paragraphs = Document(str(self.source)).paragraphs
        self.assertEqual(len(paragraphs), 9)
        self.assert_complex_field(paragraphs[-3], r'TOC \o "2-3"', operation["placeholder_text"])
        self.assertEqual(paragraphs[-2].style.name, "Title")
        self.assertEqual(paragraphs[-2].alignment, WD_ALIGN_PARAGRAPH.RIGHT)
        self.assert_update_fields_enabled(self.source)

    def test_toc_warns_without_headings_and_counts_subsequent_edits(self) -> None:
        doc = Document()
        doc.add_paragraph("Ordinary text")
        doc.save(str(self.source))
        toc = {"op": "insert_toc", "index": 0}
        for confirm in (False, True):
            summary = edit_docx(str(self.source), [toc], str(self.target), confirm=confirm)["changes"][0]
            self.assertEqual(summary["detected_headings_count"], 0)
            self.assertIn("Heading", summary["warning"])
            self.assertIn("Update Field", summary["note"])
        preview = edit_docx(str(self.source), [
            toc, {"op": "update_paragraph", "index": 0, "text": "Section", "style": "Heading 2"},
        ])
        self.assertEqual(preview["changes"][0]["detected_headings_count"], 1)
        self.assertFalse(preview["changes"][0].get("warning"))

    def test_caption_fields_chapter_number_and_explicit_run_formatting(self) -> None:
        doc = Document()
        doc.add_heading("Chapter", level=1)
        doc.add_paragraph("Anchor")
        doc.save(str(self.source))
        operations = [
            {"op": "insert_caption", "index": 1, "label": "Gambar", "text": "System overview"},
            {
                "op": "insert_caption", "index": "end", "label": "Tabel", "text": "Results & data",
                "include_chapter_number": True, "chapter_separator": "-", "separator": ": ",
                "align": "right", "font_name": "Times New Roman", "font_size_pt": 11,
                "bold": True, "italic": False, "color_hex": "#1a2B3c", "keep_with_next": True,
            },
        ]
        edit_docx(str(self.source), operations, confirm=True)
        _, figure, anchor, table = Document(str(self.source)).paragraphs
        self.assertEqual(anchor.text, "Anchor")
        self.assertEqual(figure.style.name, "Caption")
        self.assertEqual(figure.alignment, WD_ALIGN_PARAGRAPH.CENTER)
        self.assertTrue(figure.text.startswith("Gambar "))
        self.assertTrue(figure.text.endswith(". System overview"))
        self.assertEqual(figure._p.xpath("./w:r/w:instrText/text()"), [r" SEQ Gambar \* ARABIC "])
        self.assertEqual(table._p.xpath("./w:r/w:instrText/text()"), [
            r" STYLEREF 1 \s ", r" SEQ Tabel \* ARABIC \s 1 ",
        ])
        self.assertEqual(table._p.xpath("./w:r/w:fldChar/@w:fldCharType"),
                         ["begin", "separate", "end"] * 2)
        self.assertEqual(table._p.xpath("./w:r/w:fldChar/@w:dirty"), ["true", "true"])
        self.assertEqual(table.alignment, WD_ALIGN_PARAGRAPH.RIGHT)
        self.assertTrue(table.paragraph_format.keep_with_next)
        self.assertTrue(table.text.startswith("Tabel "))
        self.assertIn("-", table.text)
        self.assertTrue(table.text.endswith(": Results & data"))
        for run in table.runs:
            if not run.text:
                continue
            self.assert_explicit_font(run, "Times New Roman")
            self.assertEqual(run.font.size.pt, 11)
            self.assertTrue(run.bold)
            self.assertIs(run.italic, False)
            self.assertEqual(str(run.font.color.rgb), "1A2B3C")
        self.assert_update_fields_enabled(self.source)

    def test_caption_custom_style_and_fallback_without_caption_style(self) -> None:
        doc = Document()
        doc.styles["Caption"].delete()
        doc.save(str(self.source))
        caption = {
            "op": "insert_caption", "index": "end", "label": "Gambar", "text": "Example",
        }
        edit_docx(str(self.source), [
            caption, {**caption, "style": "Quote", "include_chapter_number": True, "chapter_heading_level": 3},
        ], confirm=True)
        plain, custom = Document(str(self.source)).paragraphs
        self.assertEqual(plain.style.name, "Normal")
        self.assertFalse(plain.paragraph_format.keep_with_next)
        self.assertEqual(custom.style.name, "Quote")
        self.assertEqual(custom._p.xpath("./w:r/w:instrText/text()"), [
            r" STYLEREF 3 \s ", r" SEQ Gambar \* ARABIC \s 3 ",
        ])
        self.assert_update_fields_enabled(self.source)

    def test_lof_lot_uses_exact_labels_and_final_batch_counts(self) -> None:
        doc = Document()
        doc.add_paragraph("First chapter")
        doc.save(str(self.source))
        original = self.source.read_bytes()
        figure = {"op": "insert_lof_lot", "index": 0, "title": "DAFTAR GAMBAR", "label": "Gambar"}
        table = {**figure, "title": "DAFTAR TABEL", "label": "Tabel", "page_break_after": True}
        operations = [
            figure, table,
            {"op": "insert_caption", "index": "end", "label": "Gambar", "text": "First"},
            {"op": "insert_caption", "index": "end", "label": "Gambar", "text": "Second"},
            {"op": "insert_caption", "index": "end", "label": "Tabel", "text": "Results",
             "include_chapter_number": True},
        ]
        preview = edit_docx(str(self.source), operations, str(self.target))
        self.assertFalse(self.target.exists())
        result = edit_docx(str(self.source), operations, str(self.target), confirm=True)
        self.assertEqual(self.source.read_bytes(), original)
        self.assertEqual(preview["changes"], result["changes"])
        self.assertEqual([item["detected_captions_count"] for item in result["changes"][:2]], [2, 1])
        self.assertFalse(any(item.get("warning") for item in result["changes"][:2]))
        paragraphs = Document(str(self.target)).paragraphs
        self.assertEqual(paragraphs[5].text, "First chapter")
        for i, label in ((0, "Gambar"), (2, "Tabel")):
            title = paragraphs[i]
            self.assertEqual(title.text, "DAFTAR " + label.upper())
            self.assertTrue(title.runs[0].bold)
            self.assertEqual(title.style.name, "Normal")
            self.assert_complex_field(
                paragraphs[i + 1], rf'TOC \h \z \c "{label}"',
                "Klik kanan lalu pilih 'Update Field' di Microsoft Word untuk memperbarui daftar ini.",
            )
        self.assertEqual(paragraphs[4]._p.xpath("./w:r/w:br/@w:type"), ["page"])
        self.assert_update_fields_enabled(self.target)

    def test_lof_lot_reads_existing_complex_and_simple_fields_and_warns_for_missing_labels(self) -> None:
        doc = Document()
        # Word can split the instruction across runs and store captions inside a table.
        caption = doc.add_table(rows=1, cols=1).cell(0, 0).paragraphs[0]
        begin = OxmlElement("w:fldChar")
        begin.set(qn("w:fldCharType"), "begin")
        caption.add_run().element.append(begin)
        for part in (" SEQ Gam", r"bar \* ARABIC "):
            node = OxmlElement("w:instrText")
            node.text = part
            caption.add_run().element.append(node)
        separate = OxmlElement("w:fldChar")
        separate.set(qn("w:fldCharType"), "separate")
        caption.add_run().element.append(separate)
        caption.add_run("1")
        end = OxmlElement("w:fldChar")
        end.set(qn("w:fldCharType"), "end")
        caption.add_run().element.append(end)
        for label in ("Gambar", "Gambar2"):
            field = OxmlElement("w:fldSimple")
            field.set(qn("w:instr"), rf' SEQ "{label}" \* ARABIC ')
            doc.add_paragraph()._p.append(field)
        doc.add_paragraph(r"SEQ Gambar \* ARABIC")  # Plain text is not a Word field.
        doc.save(str(self.source))
        operation = {
            "op": "insert_lof_lot", "index": "end", "label": "Gambar",
            "hyperlinks": False, "hide_in_web": False, "placeholder_text": "Update list",
        }
        operations = [operation, {**operation, "label": "Tabel"}]
        for confirm in (False, True):
            result = edit_docx(str(self.source), operations, confirm=confirm)
            figure, table = result["changes"]
            self.assertEqual(figure["detected_captions_count"], 2)
            self.assertEqual(table["detected_captions_count"], 0)
            self.assertIn("SEQ", table["warning"])
            self.assertIn("insert_caption", table["warning"])
        paragraphs = Document(str(self.source)).paragraphs
        self.assertEqual(len(paragraphs), 5)
        self.assert_complex_field(paragraphs[-2], r'TOC \c "Gambar"', "Update list")
        self.assert_complex_field(paragraphs[-1], r'TOC \c "Tabel"', "Update list")
        self.assert_update_fields_enabled(self.source)

    def test_multiword_sequence_counts_split_codes_and_shared_headers_only_once(self) -> None:
        doc = Document()
        header = doc.sections[0].header.paragraphs[0]
        simple = OxmlElement("w:fldSimple")
        simple.set(qn("w:instr"), r' SEQ "Gambar Uji" \* ARABIC ')
        header._p.append(simple)
        doc.add_section()
        existing = doc.add_paragraph()
        for part in (' SEQ "Gambar ', r'Uji" \* ARABIC '):
            instruction = OxmlElement("w:instrText")
            instruction.text = part
            existing.add_run().element.append(instruction)
        doc.save(str(self.source))

        operations = [
            {"op": "insert_lof_lot", "index": 0, "label": "Gambar Uji"},
            {"op": "insert_caption", "index": "end", "label": "Gambar Uji", "text": "Hasil"},
            {"op": "insert_caption", "index": "end", "label": "Gambar", "text": "Lain"},
        ]
        result = edit_docx(str(self.source), operations, confirm=True)
        self.assertEqual(result["changes"][0]["detected_captions_count"], 3)
        updated = Document(str(self.source))
        self.assertEqual(updated.paragraphs[-2]._p.xpath("./w:r/w:instrText/text()"), [
            r' SEQ "Gambar Uji" \* ARABIC ',
        ])

    def test_complex_field_without_cached_text_or_dirty_flag(self) -> None:
        paragraph = Document().add_paragraph()
        docx_tools._append_complex_field(paragraph, ' TOC ', dirty=False)
        self.assertEqual(len(paragraph.runs), 4)
        self.assertEqual(paragraph._p.xpath("./w:r/w:fldChar/@w:fldCharType"), [
            "begin", "separate", "end",
        ])
        self.assertEqual(paragraph._p.xpath("./w:r/w:fldChar/@w:dirty"), [])
        self.assertEqual(paragraph._p.xpath("./w:r/w:t"), [])

    def test_field_operations_reject_unsafe_labels_and_bad_parameters_before_editing(self) -> None:
        doc = Document()
        doc.add_paragraph("Keep")
        doc.save(str(self.source))
        original = self.source.read_bytes()
        toc = {"op": "insert_toc", "index": 0}
        caption = {"op": "insert_caption", "index": 0, "label": "Gambar", "text": "Example"}
        figures = {"op": "insert_lof_lot", "index": 0, "label": "Gambar"}
        invalid = [
            {**toc, "min_level": 0}, {**toc, "max_level": 10}, {**toc, "min_level": 4},
            {**toc, "min_level": 3, "max_level": 2}, {**toc, "title_align": "justify"},
            {**toc, "title_style": "Missing"}, {**figures, "title_style": "Missing"},
            {**caption, "style": "Missing"}, {**caption, "style": "Default Paragraph Font"},
            {**caption, "font_size_pt": 5.9}, {**caption, "font_size_pt": 72.1},
            {**caption, "color_hex": "ZZZZZZ"}, {**caption, "align": "justify"},
            {**caption, "include_chapter_number": True, "chapter_heading_level": 0},
            {**caption, "include_chapter_number": True, "chapter_heading_level": 10},
            {**caption, "chapter_separator": "...."}, {**caption, "chapter_separator": "\\"},
        ]
        for op in (caption, figures):
            for label in ("", "  ", "X" * 41, "A/B", "A\nB", 'A"B', r"Gambar \r 1", "{SEQ}"):
                invalid.append({**op, "label": label})
        for op in (toc, caption, figures):
            for index in (-1, 1, True, "start"):
                invalid.append({**op, "index": index})
        first = {"op": "update_paragraph", "index": 0, "text": "Changed"}
        with patch.object(docx_tools, "_update_paragraph") as update:
            for operation in invalid:
                with self.subTest(operation=operation), self.assertRaises(ValueError):
                    edit_docx(str(self.source), [first, operation], confirm=True)
            update.assert_not_called()
        for operation in (toc, caption, figures):
            with self.subTest(op=operation["op"]), self.assertRaises(ValueError):
                edit_docx(str(self.source), [{"op": "delete_paragraph", "index": 0}, operation])
        self.assertEqual(self.source.read_bytes(), original)

    def test_create_full_document_and_overwrite(self) -> None:
        image = self.read_only / "chart.png"
        Image.new("RGB", (80, 40), "blue").save(image)
        blocks = [
            {"type": "heading", "level": 2, "text": "Intro"},
            {"type": "paragraph", "text": "Body", "bold": True, "italic": True, "align": "center"},
            {"type": "bullet_list", "items": ["One", "Two"]},
            {"type": "numbered_list", "items": ["First", "Second"]},
            {"type": "table", "headers": ["Key", "Value"], "rows": [["a", "1"]]},
            {"type": "page_break"},
            {"type": "image", "path": str(image), "width_inches": 2.0},
        ]
        result = create_docx(str(self.source), blocks, title="Notes")
        document = Document(str(self.source))
        self.assertTrue(result["created"])
        self.assertEqual(Path(result["path"]), self.source)
        self.assertEqual(result["size_bytes"], self.source.stat().st_size)
        self.assertEqual(result["paragraph_count"], len(document.paragraphs))
        self.assertEqual(result["table_count"], 1)
        paragraphs = document.paragraphs
        self.assertEqual([p.text for p in paragraphs[:7]], [
            "Notes", "Intro", "Body", "One", "Two", "First", "Second",
        ])
        self.assertEqual(paragraphs[0].style.name, "Title")
        self.assertEqual(paragraphs[1].style.name, "Heading 2")
        for name in ("Normal", "Title", "Heading 1", "Heading 2", "Heading 9", "Heading 1 Char"):
            with self.subTest(style=name):
                self.assert_explicit_font(document.styles[name], "Times New Roman")
        defaults = document.styles.element.xpath("./w:docDefaults/w:rPrDefault/w:rPr/w:rFonts")
        self.assertEqual(defaults[0].get(qn("w:ascii")), "Times New Roman")
        self.assertNotIn(qn("w:asciiTheme"), defaults[0].attrib)
        self.assertTrue(paragraphs[2].runs[0].bold)
        self.assertTrue(paragraphs[2].runs[0].italic)
        self.assertEqual(paragraphs[2].alignment, WD_ALIGN_PARAGRAPH.CENTER)
        self.assertEqual(paragraphs[3].style.name, "List Bullet")
        self.assertEqual(paragraphs[5].style.name, "List Number")
        self.assertEqual(document.tables[0].cell(0, 1).text, "Value")
        self.assertEqual(document.tables[0].cell(1, 1).text, "1")
        self.assertIn('w:type="page"', document.element.xml)
        self.assertEqual(len(document.inline_shapes), 1)
        self.assertEqual(document.inline_shapes[0].width, Inches(2))
        original = self.source.read_bytes()
        blocks = [{"type": "heading", "text": "New"}]
        with self.assertRaises(FileExistsError):
            create_docx(str(self.source), blocks)
        self.assertEqual(self.source.read_bytes(), original)
        create_docx(str(self.source), blocks, overwrite=True)
        self.assertEqual(Document(str(self.source)).paragraphs[0].style.name, "Heading 1")

    def test_create_rejects_bad_blocks_and_unsafe_image_paths(self) -> None:
        for image in (
            self.root / "outside.png",
            self.project / ".git" / "icon.png",
            self.project / "secret.png",
        ):
            image.parent.mkdir(exist_ok=True)
            Image.new("RGB", (2, 2)).save(image)
            with self.subTest(image=image), self.assertRaises(PermissionError):
                create_docx(str(self.source), [{"type": "image", "path": str(image)}])
        valid = self.project / "image.png"
        Image.new("RGB", (2, 2)).save(valid)
        unsupported = valid.with_suffix(".svg")
        unsupported.write_bytes(valid.read_bytes())
        for block in (
            {"type": "image", "path": str(unsupported)},
            {"type": "unknown"},
            {"type": "heading", "level": 5, "text": "Too deep"},
            {"type": "paragraph", "text": "Invalid", "align": "top"},
            {"type": "table", "headers": ["A", "B"], "rows": [["one"]]},
            {"type": "image", "path": str(valid), "width_inches": 0.1},
            {"type": "image", "path": str(valid), "width_inches": 8.0},
        ):
            with self.subTest(block=block), self.assertRaises(ValueError):
                create_docx(str(self.source), [block])
        with self.assertRaises(ValueError):
            create_docx(str(self.source), [])
        self.assertFalse(self.source.exists())

    def assert_image_dimensions(self, paragraph, width_cm: float, height_cm: float) -> None:
        for path in (".//wp:inline/wp:extent", ".//pic:spPr/a:xfrm/a:ext"):
            extents = paragraph._p.xpath(path)
            self.assertEqual(len(extents), 1)
            self.assertEqual(int(extents[0].get("cx")), Cm(width_cm))
            self.assertEqual(int(extents[0].get("cy")), Cm(height_cm))

    def test_insert_image_preview_and_resize_by_original_paragraph_index(self) -> None:
        image = self.read_only / "chart.png"
        Image.new("RGB", (72, 36), "blue").save(image)
        doc = Document()
        doc.add_paragraph("Title")
        doc.add_picture(str(image), width=Cm(4))
        doc.save(str(self.source))
        original = self.source.read_bytes()
        operations = [
            {"op": "insert_image", "index": 1, "image_path": str(image), "width_cm": 8},
            {"op": "format_images", "indices": [1], "width_cm": 6, "align": "right", "keep_with_next": False},
            {"op": "insert_image", "index": "end", "image_path": str(image), "align": "left"},
        ]
        preview = edit_docx(str(self.source), operations, output_path=str(self.target))
        self.assertFalse(self.target.exists())
        self.assertEqual(self.source.read_bytes(), original)
        result = edit_docx(str(self.source), operations, output_path=str(self.target), confirm=True)
        self.assertEqual(result["changes"], preview["changes"])
        title, inserted, resized, natural = Document(str(self.target)).paragraphs
        self.assertEqual(title.text, "Title")
        self.assert_image_dimensions(inserted, 8, 4)
        self.assertEqual(inserted.alignment, WD_ALIGN_PARAGRAPH.CENTER)
        self.assertTrue(inserted.paragraph_format.keep_with_next)
        self.assert_image_dimensions(resized, 6, 3)
        self.assertEqual(resized.alignment, WD_ALIGN_PARAGRAPH.RIGHT)
        self.assertFalse(resized.paragraph_format.keep_with_next)
        self.assertEqual(natural.alignment, WD_ALIGN_PARAGRAPH.LEFT)
        self.assert_image_dimensions(natural, 2.54, 1.27)

    def test_format_images_max_width_only_shrinks_large_pictures(self) -> None:
        image = self.project / "chart.jpg"
        Image.new("RGB", (40, 80)).save(image)
        doc = Document()
        doc.add_paragraph("Title")
        doc.add_picture(str(image), width=Cm(8))
        doc.add_picture(str(image), width=Cm(2))
        doc.save(str(self.source))
        edit_docx(str(self.source), [
            {"op": "format_images", "max_width_cm": 5, "align": "left", "keep_with_next": True},
        ], confirm=True)
        title, large, small = Document(str(self.source)).paragraphs
        self.assertIsNone(title.alignment)
        self.assertIsNone(title.paragraph_format.keep_with_next)
        self.assert_image_dimensions(large, 5, 10)
        self.assert_image_dimensions(small, 2, 4)
        for paragraph in (large, small):
            self.assertEqual(paragraph.alignment, WD_ALIGN_PARAGRAPH.LEFT)
            self.assertTrue(paragraph.paragraph_format.keep_with_next)

    def test_image_edits_reject_unsafe_paths_and_invalid_parameters(self) -> None:
        doc = Document()
        doc.add_paragraph("Original")
        doc.save(str(self.source))
        original = self.source.read_bytes()
        image = self.project / "chart.png"
        Image.new("RGB", (80, 40)).save(image)
        insert = {"op": "insert_image", "index": "end", "image_path": str(image)}
        for path in (self.root / "outside.png", self.project / ".git" / "chart.png", self.project / "secret.png"):
            path.parent.mkdir(exist_ok=True)
            path.write_bytes(image.read_bytes())
            with self.subTest(path=path), self.assertRaises(PermissionError):
                edit_docx(str(self.source), [{**insert, "image_path": str(path)}])
        unsupported = image.with_suffix(".svg")
        unsupported.write_bytes(image.read_bytes())
        corrupt = self.project / "broken.png"
        corrupt.write_bytes(b"invalid")
        resize = {"op": "format_images", "width_cm": 5}
        for operation in (
            {**insert, "image_path": str(unsupported)}, {**insert, "image_path": str(corrupt)},
            {**insert, "index": 1}, {**insert, "align": "justify"},
            {**insert, "width_cm": 0.9}, {**insert, "width_cm": 18.1},
            {**resize, "indices": []}, {**resize, "indices": [-1]}, {**resize, "indices": [1]},
            {**resize, "width_cm": 0.9}, {**resize, "width_cm": 18.1},
            {**resize, "max_width_cm": 4}, {**resize, "align": "justify"},
            {"op": "format_images", "max_width_cm": 0.9}, {"op": "format_images", "max_width_cm": 18.1},
        ):
            with self.subTest(operation=operation), self.assertRaises(ValueError):
                edit_docx(str(self.source), [insert, operation], confirm=True)
        self.assertEqual(self.source.read_bytes(), original)

    def test_read_preserves_indices_tables_and_optional_section_text(self) -> None:
        doc = Document()
        doc.add_heading("Heading", level=1)
        doc.add_paragraph()
        doc.add_paragraph("Text")
        table = doc.add_table(rows=1, cols=2)
        table.cell(0, 0).text = "A"
        table.cell(0, 1).text = "B"
        doc.sections[0].header.paragraphs[0].text = "Top"
        doc.sections[0].footer.paragraphs[0].text = "Bottom"
        doc.save(str(self.source))
        result = read_docx(str(self.source))
        self.assertNotIn("headers_footers", result)
        self.assertEqual(Path(result["path"]), self.source)
        self.assertEqual(result["size_bytes"], self.source.stat().st_size)
        self.assertFalse(result["truncated"])
        self.assertEqual(result["paragraph_count"], 3)
        self.assertEqual(result["returned_paragraph_range"], [0, 2])
        self.assertFalse(result["has_more_paragraphs"])
        self.assertIsNone(result["next_start_paragraph"])
        self.assertEqual(result["table_count"], 1)
        self.assertEqual(result["paragraphs"][0], {
            "index": 0, "style": "Heading 1", "text": "Heading", "align": None,
            "protected_elements": [],
        })
        self.assertEqual(result["paragraphs"][-1]["index"], 2)
        self.assertEqual(result["paragraphs"][-1]["text"], "Text")
        self.assertEqual(result["tables"], [
            {"table_index": 0, "rows": 1, "cols": 2, "data": [["A", "B"]]},
        ])
        # The original three positional arguments remain valid.
        sections = read_docx(str(self.source), True, 25000)["headers_footers"]
        self.assertEqual(len(sections), 1)
        self.assertEqual(sections[0]["header"], "Top")
        self.assertEqual(sections[0]["footer"], "Bottom")

    def test_read_inclusive_paragraph_pages_keep_original_indices(self) -> None:
        doc = Document()
        for text in ("Opening", "", "Section", "Body", "End"):
            doc.add_paragraph(text)
        doc.save(str(self.source))

        page = read_docx(str(self.source), start_paragraph=1, end_paragraph=2)
        self.assertEqual(page["paragraph_count"], 5)
        self.assertEqual([(p["index"], p["text"]) for p in page["paragraphs"]], [(1, ""), (2, "Section")])
        self.assertEqual(page["returned_paragraph_range"], [1, 2])
        self.assertTrue(page["has_more_paragraphs"])
        self.assertEqual(page["next_start_paragraph"], 3)
        self.assertFalse(page["truncated"])

        last = read_docx(str(self.source), start_paragraph=page["next_start_paragraph"], end_paragraph=99)
        self.assertEqual(last["returned_paragraph_range"], [3, 4])
        self.assertEqual([p["text"] for p in last["paragraphs"]], ["Body", "End"])
        self.assertFalse(last["has_more_paragraphs"])
        self.assertIsNone(last["next_start_paragraph"])

    def test_read_character_pages_defer_unfinished_paragraph_and_resume_without_gaps(self) -> None:
        doc = Document()
        texts = ["One", "Second", "Third", "A"]
        for value in texts:
            doc.add_paragraph(value)
        doc.save(str(self.source))
        start = 0
        collected = []
        for expected_range, cursor in (([0, 0], 1), ([1, 1], 2), ([2, 3], None)):
            page = read_docx(str(self.source), start_paragraph=start, max_chars=6)
            self.assertEqual(page["returned_paragraph_range"], expected_range)
            self.assertEqual(page["next_start_paragraph"], cursor)
            self.assertEqual(page["has_more_paragraphs"], cursor is not None)
            self.assertEqual(page["truncated"], cursor is not None)
            collected.extend((p["index"], p["text"]) for p in page["paragraphs"])
            start = cursor
        self.assertEqual(collected, list(enumerate(texts)))

        # A single paragraph larger than the whole page must still advance the cursor.
        clipped = read_docx(str(self.source), start_paragraph=1, max_chars=3)
        self.assertEqual(clipped["paragraphs"][0]["text"], "Sec")
        self.assertTrue(clipped["truncated"])
        self.assertEqual(clipped["truncated_paragraph_index"], 1)
        self.assertEqual(clipped["next_start_paragraph"], 2)

    def test_read_empty_paragraphs_continue_after_structural_limit(self) -> None:
        doc = Document()
        for _ in range(2000):
            doc.add_paragraph()
        doc.add_paragraph("Last")
        doc.save(str(self.source))

        page = read_docx(str(self.source), max_chars=4)
        self.assertEqual(page["returned_paragraph_range"], [0, 1999])
        self.assertTrue(page["truncated"])
        self.assertTrue(page["has_more_paragraphs"])
        self.assertEqual(page["next_start_paragraph"], 2000)
        last = read_docx(str(self.source), start_paragraph=page["next_start_paragraph"], max_chars=4)
        self.assertEqual(last["paragraphs"][0]["text"], "Last")
        self.assertEqual(last["returned_paragraph_range"], [2000, 2000])
        self.assertIsNone(last["next_start_paragraph"])
        self.assertFalse(last["truncated"])
        self.assertNotIn("truncated_paragraph_index", last)

    def test_outline_returns_only_structural_paragraphs_and_first_table_row(self) -> None:
        doc = Document()
        doc.add_heading("Report", level=0)
        doc.add_paragraph("Overview", style="Subtitle")
        doc.add_paragraph("Body " * 100)
        doc.styles.add_style("Custom hEaDiNg label", WD_STYLE_TYPE.PARAGRAPH)
        doc.add_paragraph("Chapter", style="Custom hEaDiNg label")
        doc.add_paragraph("Heading in ordinary text")
        custom = doc.add_paragraph("Method")
        custom.alignment = WD_ALIGN_PARAGRAPH.RIGHT
        level = OxmlElement("w:outlineLvl")
        level.set(qn("w:val"), "2")
        custom._p.get_or_add_pPr().append(level)
        table = doc.add_table(rows=2, cols=2)
        table.cell(0, 0).text = "Term"
        table.cell(0, 1).text = "Count"
        table.cell(1, 0).text = "Data " * 200
        doc.save(str(self.source))

        outline = read_docx(str(self.source), outline_only=True, max_chars=50)
        self.assertEqual([p["index"] for p in outline["paragraphs"]], [0, 1, 3, 5])
        self.assertEqual(outline["paragraphs"][-1], {
            "index": 5, "style": "Normal", "align": "right", "text": "Method",
            "protected_elements": [],
        })
        self.assertEqual(outline["returned_paragraph_range"], [0, 5])
        self.assertEqual(outline["tables"], [
            {"table_index": 0, "rows": 2, "cols": 2, "header_preview": ["Term", "Count"]},
        ])
        full = read_docx(str(self.source))
        for key in (
            "path", "size_bytes", "paragraph_count", "table_count", "available_styles", "page_setup",
        ):
            self.assertEqual(outline[key], full[key])
        self.assertFalse(outline["truncated"])

        body = read_docx(str(self.source), start_paragraph=2, end_paragraph=2, outline_only=True)
        self.assertEqual(body["paragraphs"], [])
        self.assertIsNone(body["returned_paragraph_range"])
        self.assertTrue(body["has_more_paragraphs"])
        self.assertEqual(body["next_start_paragraph"], 3)

    def test_outline_table_preview_respects_remaining_character_budget(self) -> None:
        doc = Document()
        doc.add_heading("Title", level=1)
        table = doc.add_table(rows=2, cols=2)
        table.cell(0, 0).text = "Long header " * 80
        table.cell(1, 0).text = "Hidden body"
        doc.save(str(self.source))

        result = read_docx(str(self.source), max_chars=15, outline_only=True)
        header = result["tables"][0]["header_preview"]
        self.assertTrue(header)
        self.assertLessEqual(sum(map(len, header)), 10)
        self.assertNotIn("data", result["tables"][0])
        self.assertTrue(result["truncated"])
        self.assertFalse(result["has_more_paragraphs"])
        self.assertIsNone(result["next_start_paragraph"])

    def test_select_tables_by_original_indices_and_skip_table_text(self) -> None:
        doc = Document()
        doc.add_paragraph("Body")
        for value in ("First", "Second", "Third"):
            table = doc.add_table(rows=2, cols=1)
            table.cell(0, 0).text = value
            table.cell(1, 0).text = "Data"
        doc.save(str(self.source))

        text_only = read_docx(str(self.source), include_tables=False, max_chars=4)
        self.assertEqual(text_only["table_count"], 3)
        self.assertEqual(text_only["tables"], [])
        self.assertFalse(text_only["truncated"])
        self.assertFalse(text_only["has_more_paragraphs"])
        self.assertIsNone(text_only["next_start_paragraph"])
        selected = read_docx(str(self.source), table_indices=[2, 0])
        self.assertEqual(selected["table_count"], 3)
        self.assertEqual(
            [(t["table_index"], t["data"]) for t in selected["tables"]],
            [(2, [["Third"], ["Data"]]), (0, [["First"], ["Data"]])],
        )
        self.assertEqual(read_docx(str(self.source), table_indices=[])["tables"], [])
        outline = read_docx(str(self.source), outline_only=True, table_indices=[1])
        self.assertEqual(outline["tables"], [
            {"table_index": 1, "rows": 2, "cols": 1, "header_preview": ["Second"]},
        ])
        for indices in ([0, 3], [-1], [True], [1.5], ["1"]):
            with self.subTest(indices=indices), self.assertRaises(ValueError):
                read_docx(str(self.source), max_chars=1, table_indices=indices)

    def test_read_range_validation_and_table_only_document(self) -> None:
        doc = Document()
        doc.add_paragraph("Intro")
        doc.add_paragraph("Body")
        doc.save(str(self.source))
        for args in (
            {"start_paragraph": -1}, {"start_paragraph": 2}, {"end_paragraph": -1},
            {"start_paragraph": 1, "end_paragraph": 0}, {"start_paragraph": True},
            {"end_paragraph": 0.5}, {"outline_only": 1}, {"include_tables": "false"},
        ):
            with self.subTest(args=args), self.assertRaises(ValueError):
                read_docx(str(self.source), **args)

        doc = Document()
        doc.add_table(rows=1, cols=1).cell(0, 0).text = "Only"
        doc.save(str(self.source))
        empty = read_docx(str(self.source), start_paragraph=7)
        self.assertEqual(empty["paragraph_count"], 0)
        self.assertEqual(empty["paragraphs"], [])
        self.assertIsNone(empty["returned_paragraph_range"])
        self.assertFalse(empty["has_more_paragraphs"])
        self.assertIsNone(empty["next_start_paragraph"])
        self.assertEqual(empty["tables"][0]["data"], [["Only"]])

    def test_read_lists_paragraph_styles_alignment_and_first_section_setup(self) -> None:
        doc = Document()
        doc.styles.add_style("Abstract text", WD_STYLE_TYPE.PARAGRAPH)
        doc.styles.add_style("Inline emphasis", WD_STYLE_TYPE.CHARACTER)
        for alignment in (
            WD_ALIGN_PARAGRAPH.LEFT, WD_ALIGN_PARAGRAPH.CENTER,
            WD_ALIGN_PARAGRAPH.RIGHT, WD_ALIGN_PARAGRAPH.JUSTIFY, None,
        ):
            doc.add_paragraph("Body").alignment = alignment
        section = doc.sections[0]
        section.orientation = WD_ORIENT.LANDSCAPE
        section.page_width, section.page_height = Cm(29.7), Cm(21)
        section.top_margin, section.bottom_margin = Cm(4), Cm(3)
        section.left_margin, section.right_margin = Cm(4), Cm(3)
        doc.save(str(self.source))

        result = read_docx(str(self.source))
        for name in ("Normal", "Heading 1", "Heading 2", "Heading 3", "Abstract text"):
            self.assertIn(name, result["available_styles"])
        self.assertNotIn("Inline emphasis", result["available_styles"])
        self.assertEqual(
            [item["align"] for item in result["paragraphs"]],
            ["left", "center", "right", "justify", None],
        )
        setup = result["page_setup"]
        self.assertEqual(setup["orientation"], "landscape")
        for key, cm in (
            ("page_width_cm", 29.7), ("page_height_cm", 21),
            ("margin_top_cm", 4), ("margin_bottom_cm", 3),
            ("margin_left_cm", 4), ("margin_right_cm", 3),
        ):
            self.assertAlmostEqual(setup[key], cm, delta=0.01)

    def test_read_limits_across_paragraphs_tables_and_sections(self) -> None:
        doc = Document()
        doc.add_paragraph("short")
        doc.add_table(rows=1, cols=1).cell(0, 0).text = "table"
        doc.sections[0].header.paragraphs[0].text = "header"
        doc.save(str(self.source))
        result = read_docx(str(self.source), include_headers_footers=True, max_chars=7)
        self.assertTrue(result["truncated"])
        texts = [p["text"] for p in result["paragraphs"]]
        for table in result["tables"]:
            for row in table["data"]:
                texts.extend(row)
        for section in result["headers_footers"]:
            texts.extend([section["header"], section["footer"]])
        self.assertLessEqual(sum(map(len, texts)), 7)
        self.assertEqual(result["table_count"], 1)

    def test_default_and_maximum_read_limits(self) -> None:
        doc = Document()
        doc.add_paragraph("x" * 60001)
        doc.save(str(self.source))
        for options, limit in (({}, 25000), ({"max_chars": 60000}, 60000)):
            result = read_docx(str(self.source), **options)
            self.assertTrue(result["truncated"])
            self.assertEqual(len(result["paragraphs"][0]["text"]), limit)

        with self.assertRaises(ValueError):
            read_docx(str(self.source), max_chars=60001)

    def test_zip_limits_precede_parsing_for_reads_and_edits(self) -> None:
        doc = Document()
        doc.add_paragraph("Keep")
        doc.save(str(self.source))
        original = self.source.read_bytes()
        with zipfile.ZipFile(self.source) as archive:
            entries = archive.infolist()
            expanded = sum(entry.file_size for entry in entries)
        edit = {"op": "update_paragraph", "index": 0, "text": "New"}
        # Lower each limit separately on a real Word package, without creating a large archive.
        with patch("docx.api.Package.open") as parser:
            for name, limit in (
                ("_MAX_ARCHIVE_BYTES", len(original) - 1),
                ("_MAX_ENTRIES", len(entries) - 1),
                ("_MAX_UNCOMPRESSED_BYTES", expanded - 1),
            ):
                with self.subTest(name=name), patch.object(docx_tools, name, limit):
                    with self.assertRaises(ValueError):
                        read_docx(str(self.source))
                    for confirm in (False, True):
                        with self.assertRaises(ValueError):
                            edit_docx(str(self.source), [edit], confirm=confirm)
            parser.assert_not_called()
        self.assertEqual(self.source.read_bytes(), original)

    def test_rejects_corrupt_zip(self) -> None:
        self.source.write_bytes(b"Not a Word package")
        with self.assertRaises(ValueError):
            read_docx(str(self.source))
        with self.assertRaises(ValueError):
            edit_docx(str(self.source), [{"op": "delete_paragraph", "index": 0}], confirm=True)
        self.assertEqual(self.source.read_bytes(), b"Not a Word package")

    def test_docx_only_and_path_permissions(self) -> None:
        block = {"type": "paragraph", "text": "Sample"}
        edit = {"op": "delete_paragraph", "index": 0}
        create_docx(str(self.source), [block])
        legacy = self.project / "old.doc"
        legacy.write_bytes(self.source.read_bytes())
        with self.assertRaisesRegex(ValueError, r"\.docx"):
            read_docx(str(legacy))
        with self.assertRaisesRegex(ValueError, r"\.docx"):
            edit_docx(str(legacy), [edit])
        with self.assertRaisesRegex(ValueError, r"\.docx"):
            create_docx(str(legacy), [block])
        with self.assertRaisesRegex(ValueError, r"\.docx"):
            edit_docx(str(self.source), [edit], str(legacy), overwrite=True)
        for path in (
            self.root / "outside.docx", self.project / ".git" / "data.docx",
            self.project / "secret.docx",
        ):
            path.parent.mkdir(exist_ok=True)
            path.write_bytes(self.source.read_bytes())
            with self.subTest(path=path):
                with self.assertRaises(PermissionError):
                    read_docx(str(path))
                with self.assertRaises(PermissionError):
                    edit_docx(str(path), [edit], str(self.target))
                with self.assertRaises(PermissionError):
                    create_docx(str(path), [block], overwrite=True)
                with self.assertRaises(PermissionError):
                    edit_docx(str(self.source), [edit], str(path), overwrite=True)

    def assert_explicit_font(self, target, name: str) -> None:
        self.assertEqual(target.font.name, name)
        fonts = target.element.find(qn("w:rPr")).find(qn("w:rFonts"))
        for attr in ("ascii", "hAnsi", "cs", "eastAsia"):
            self.assertEqual(fonts.get(qn(f"w:{attr}")), name)
        for attr in _FONT_THEMES:
            self.assertNotIn(qn(f"w:{attr}"), fonts.attrib)

    def test_format_all_by_style_preserves_runs_and_previews_without_writes(self) -> None:
        doc = Document()
        doc.add_heading("Title", level=1)
        body = doc.add_paragraph()
        for text in ("First ", "second", " and third"):
            run = body.add_run(text)
            run.underline = True
            _seed_theme_fonts(run)
        doc.add_paragraph("Other")
        doc.save(str(self.source))
        original = self.source.read_bytes()
        operation = {
            "op": "format_paragraphs", "indices": "all", "style_filter": "Normal",
            "font_name": "Times New Roman", "font_size_pt": 12, "color_hex": "#1a2B3c",
            "bold": True, "italic": True, "underline": False, "align": "justify",
            "line_spacing": 1.5, "first_line_indent_cm": 1.25, "left_indent_cm": 0.5,
            "space_before_pt": 6, "space_after_pt": 0,
        }
        with patch.object(WordDocument, "save") as save:
            preview = edit_docx(str(self.source), [operation])
            save.assert_not_called()
        self.assertFalse(preview["applied"])
        self.assertEqual(preview["changes_count"], 2)
        change = preview["changes"][0]
        self.assertEqual(change["paragraphs_count"], 2)
        self.assertEqual(change["properties"]["font_name"], "Times New Roman")
        self.assertFalse(change["properties"]["underline"])
        self.assertEqual(change["properties"]["space_after_pt"], 0)
        self.assertEqual(self.source.read_bytes(), original)

        with patch("os.replace", wraps=os.replace) as replace:
            result = edit_docx(str(self.source), [operation], confirm=True)
        replace.assert_called_once()
        self.assertEqual(Path(replace.call_args.args[1]), self.source)
        self.assertTrue(result["applied"])
        self.assertEqual(result["changes_count"], preview["changes_count"])
        heading, body, other = Document(str(self.source)).paragraphs
        self.assertIsNone(heading.alignment)
        self.assertIsNone(heading.runs[0].font.name)
        self.assertEqual(other.alignment, WD_ALIGN_PARAGRAPH.JUSTIFY)
        self.assertEqual([run.text for run in body.runs], ["First ", "second", " and third"])
        for run in body.runs:
            self.assert_explicit_font(run, "Times New Roman")
            self.assertEqual(run.font.size.pt, 12)
            self.assertIs(run.bold, True)
            self.assertIs(run.italic, True)
            self.assertIs(run.underline, False)
            self.assertEqual(str(run.font.color.rgb), "1A2B3C")
        fmt = body.paragraph_format
        self.assertEqual(body.alignment, WD_ALIGN_PARAGRAPH.JUSTIFY)
        self.assertAlmostEqual(fmt.line_spacing, 1.5)
        self.assertAlmostEqual(fmt.first_line_indent.cm, 1.25, delta=0.01)
        self.assertAlmostEqual(fmt.left_indent.cm, 0.5, delta=0.01)
        self.assertEqual(fmt.space_before.pt, 6)
        self.assertEqual(fmt.space_after.pt, 0)

    def test_format_original_index_in_writable_copy_preserves_unspecified_properties(self) -> None:
        doc = Document()
        doc.add_paragraph("Remove")
        doc.add_paragraph().add_run("Original").italic = True
        protected = self.read_only / self.source.name
        doc.save(str(protected))
        original = protected.read_bytes()
        edits = [
            {"op": "delete_paragraph", "index": 0},
            {"op": "insert_paragraph", "index": 1, "text": "Inserted"},
            {"op": "format_paragraphs", "indices": [1], "style": "Heading 2",
             "align": "center", "first_line_indent_cm": -1, "color_hex": "000000"},
        ]
        with self.assertRaises(PermissionError):
            edit_docx(str(protected), edits, confirm=True)
        edit_docx(str(protected), edits, str(self.target), confirm=True)
        self.assertEqual(original, protected.read_bytes())
        inserted, changed = Document(str(self.target)).paragraphs
        self.assertEqual(inserted.style.name, "Normal")
        self.assertEqual(changed.text, "Original")
        self.assertEqual(changed.style.name, "Heading 2")
        self.assertEqual(changed.alignment, WD_ALIGN_PARAGRAPH.CENTER)
        self.assertAlmostEqual(changed.paragraph_format.first_line_indent.cm, -1, delta=0.01)
        self.assertIs(changed.runs[0].italic, True)
        self.assertEqual(str(changed.runs[0].font.color.rgb), "000000")

    def test_update_style_replaces_theme_fonts_and_retains_direct_formatting(self) -> None:
        doc = Document()
        doc.add_paragraph("Body").runs[0].bold = True
        doc.add_heading("Chapter", level=1)
        for name in ("Normal", "Heading 1"):
            _seed_theme_fonts(doc.styles[name])
        doc.save(str(self.source))
        operations = [
            {"op": "update_style", "style_name": "Normal", "font_name": "Times New Roman",
             "font_size_pt": 12, "align": "justify", "line_spacing": 1.5, "italic": True,
             "space_after_pt": 0, "first_line_indent_cm": 1.25},
            {"op": "update_style", "style_name": "Heading 1", "font_name": "Times New Roman",
             "font_size_pt": 14, "bold": True, "align": "center", "color_hex": "112233",
             "space_before_pt": 18, "left_indent_cm": 1},
        ]
        result = edit_docx(str(self.source), operations, confirm=True)
        self.assertEqual(result["changes_count"], 2)
        self.assertEqual([c["styles_count"] for c in result["changes"]], [1, 1])
        updated = Document(str(self.source))
        normal = updated.styles["Normal"]
        heading = updated.styles["Heading 1"]
        for style in (normal, heading):
            self.assert_explicit_font(style, "Times New Roman")
        self.assertEqual(normal.font.size.pt, 12)
        self.assertTrue(normal.font.italic)
        self.assertEqual(normal.paragraph_format.alignment, WD_ALIGN_PARAGRAPH.JUSTIFY)
        self.assertAlmostEqual(normal.paragraph_format.line_spacing, 1.5)
        self.assertAlmostEqual(normal.paragraph_format.first_line_indent.cm, 1.25, delta=0.01)
        self.assertEqual(normal.paragraph_format.space_after.pt, 0)
        self.assertEqual(heading.font.size.pt, 14)
        self.assertTrue(heading.font.bold)
        self.assertEqual(str(heading.font.color.rgb), "112233")
        self.assertEqual(heading.paragraph_format.alignment, WD_ALIGN_PARAGRAPH.CENTER)
        self.assertEqual(heading.paragraph_format.space_before.pt, 18)
        self.assertAlmostEqual(heading.paragraph_format.left_indent.cm, 1, delta=0.01)
        self.assertTrue(updated.paragraphs[0].runs[0].bold)
        self.assertIsNone(updated.paragraphs[0].runs[0].font.name)
        self.assertEqual([p["align"] for p in read_docx(str(self.source))["paragraphs"]],
                         ["justify", "center"])

    def test_page_setup_all_sections_and_orientation_round_trip(self) -> None:
        doc = Document()
        doc.add_section()
        doc.save(str(self.source))
        setup = {
            "op": "set_page_setup", "paper_size": "A4", "orientation": "portrait",
            "margin_top_cm": 4, "margin_left_cm": 4, "margin_bottom_cm": 3, "margin_right_cm": 3,
        }
        result = edit_docx(str(self.source), [setup], confirm=True)
        self.assertEqual(result["changes"][0]["sections_count"], 2)
        self.assertEqual(result["changes"][0]["properties"]["paper_size"], "A4")
        for section in Document(str(self.source)).sections:
            self.assertAlmostEqual(section.page_width.cm, 21, delta=0.01)
            self.assertAlmostEqual(section.page_height.cm, 29.7, delta=0.01)
            for side, cm in (("top", 4), ("left", 4), ("bottom", 3), ("right", 3)):
                self.assertAlmostEqual(getattr(section, f"{side}_margin").cm, cm, delta=0.01)

        landscape = {"op": "set_page_setup", "section_index": 1, "orientation": "landscape"}
        for orientation, width, height in (
            ("landscape", 29.7, 21), ("landscape", 29.7, 21), ("portrait", 21, 29.7),
        ):
            with self.subTest(orientation=orientation):
                edit_docx(str(self.source), [{**landscape, "orientation": orientation}], confirm=True)
                first, second = Document(str(self.source)).sections
                self.assertEqual(first.orientation, WD_ORIENT.PORTRAIT)
                self.assertAlmostEqual(second.page_width.cm, width, delta=0.01)
                self.assertAlmostEqual(second.page_height.cm, height, delta=0.01)
                self.assertAlmostEqual(second.left_margin.cm, 4, delta=0.01)
                self.assertAlmostEqual(second.bottom_margin.cm, 3, delta=0.01)

        edit_docx(str(self.source), [
            {"op": "set_page_setup", "paper_size": "Letter", "orientation": "landscape"},
        ], confirm=True)
        for section in Document(str(self.source)).sections:
            self.assertEqual(section.orientation, WD_ORIENT.LANDSCAPE)
            self.assertAlmostEqual(section.page_width.inches, 11, delta=0.001)
            self.assertAlmostEqual(section.page_height.inches, 8.5, delta=0.001)

    def test_layout_preflight_checks_deleted_breaks_and_implicit_dimensions(self) -> None:
        doc = Document()
        doc.add_section()
        doc.sections[1]._sectPr._remove_pgSz()
        doc.save(str(self.source))
        original = self.source.read_bytes()
        rotate = {"op": "set_page_setup", "section_index": 1, "orientation": "landscape"}

        with self.assertRaisesRegex(ValueError, "paper_size"):
            edit_docx(str(self.source), [rotate], confirm=True)
        with self.assertRaisesRegex(ValueError, "section_index"):
            edit_docx(str(self.source), [
                {"op": "delete_paragraph", "index": 0},
                {**rotate, "paper_size": "A4"},
            ], confirm=True)
        self.assertEqual(self.source.read_bytes(), original)

        edit_docx(str(self.source), [
            {"op": "set_page_setup", "section_index": 1, "paper_size": "A4"}, rotate,
        ], confirm=True)
        second = Document(str(self.source)).sections[1]
        self.assertAlmostEqual(second.page_width.cm, 29.7, delta=0.01)
        self.assertAlmostEqual(second.page_height.cm, 21, delta=0.01)

    def test_format_preview_counts_unique_targets_and_bounds_index_samples(self) -> None:
        doc = Document()
        for index in range(60):
            doc.add_paragraph(str(index))
        doc.save(str(self.source))
        operation = {"op": "format_paragraphs", "indices": "all", "align": "right"}
        result = edit_docx(str(self.source), [operation, {**operation, "indices": [2, 2, 3]}])
        self.assertEqual(result["changes_count"], 62)
        self.assertFalse(result["changes_truncated"])
        first, second = result["changes"]
        self.assertEqual(first["indices"], list(range(20)))
        self.assertTrue(first["indices_truncated"])
        self.assertEqual(second["indices"], [2, 3])
        self.assertFalse(second["indices_truncated"])

    def test_format_all_tables_previews_then_preserves_cell_content_and_font_slots(self) -> None:
        doc = Document()
        for label in ("First", "Second"):
            table = doc.add_table(rows=4, cols=2)
            for i, row in enumerate(table.rows):
                for j, cell in enumerate(row.cells):
                    paragraph = cell.paragraphs[0]
                    for value in (label, f" {i}-{j}"):
                        run = paragraph.add_run(value)
                        run.italic = True
                        _seed_theme_fonts(run)
                    cell.add_paragraph("Extra")
        doc.save(str(self.source))
        original = self.source.read_bytes()
        operation = {
            "op": "format_table", "table_index": "all", "table_align": "center",
            "border_style": "three_line", "header_row_count": 2, "column_widths_cm": [3, 5.5],
            "repeat_header": True, "prevent_row_split": True, "header_shading_hex": "#D9e1F2",
            "font_name": "Times New Roman", "font_size_pt": 11, "color_hex": "123456",
            "line_spacing": 1, "space_before_pt": 0, "space_after_pt": 3,
            "header_bold": True, "header_align": "center", "body_align": "justify",
            "vertical_align": "center", "cell_padding_pt": 4.5,
        }
        with patch.object(WordDocument, "save") as save:
            preview = edit_docx(str(self.source), [operation])
            save.assert_not_called()
        self.assertFalse(preview["confirmed"])
        self.assertFalse(preview["applied"])
        self.assertEqual(self.source.read_bytes(), original)
        self.assertEqual([c["table_index"] for c in preview["changes"]], [0, 1])
        for change in preview["changes"]:
            self.assertEqual(change["properties"]["font_name"], "Times New Roman")
            self.assertEqual(change["properties"]["space_before_pt"], 0)

        with patch("os.replace", wraps=os.replace) as replace:
            result = edit_docx(str(self.source), [operation], confirm=True)
        replace.assert_called_once()
        self.assertEqual(Path(replace.call_args.args[1]), self.source)
        self.assertEqual(result["changes"], preview["changes"])
        for label, table in zip(("First", "Second"), Document(str(self.source)).tables, strict=True):
            self.assertEqual(table.alignment, WD_TABLE_ALIGNMENT.CENTER)
            self.assertFalse(table.autofit)
            padding = table._tbl.tblPr.find(qn("w:tblCellMar"))
            for side in ("top", "bottom", "left", "right"):
                edge = padding.find(qn(f"w:{side}"))
                self.assertEqual(edge.get(qn("w:w")), "90")
                self.assertEqual(edge.get(qn("w:type")), "dxa")
            self.assert_table_borders(table, {"top", "bottom"})
            for i, row in enumerate(table.rows):
                header = i < 2
                tr_pr = row._tr.trPr
                self.assertEqual(tr_pr.find(qn("w:tblHeader")) is not None, header)
                self.assertIsNotNone(tr_pr.find(qn("w:cantSplit")))
                for j, cell in enumerate(row.cells):
                    self.assertEqual(cell.text, f"{label} {i}-{j}\nExtra")
                    self.assertEqual(cell.vertical_alignment, WD_CELL_VERTICAL_ALIGNMENT.CENTER)
                    width = (3, 5.5)[j]
                    self.assertAlmostEqual(table.columns[j].width.cm, width, delta=0.01)
                    self.assertAlmostEqual(cell.width.cm, width, delta=0.01)
                    shading = cell._tc.tcPr.find(qn("w:shd"))
                    if header:
                        self.assertEqual(shading.get(qn("w:fill")), "D9E1F2")
                    else:
                        self.assertIsNone(shading)
                    self.assert_header_rule(cell, i == 1)
                    self.assertTrue(cell.paragraphs[0].runs[0].italic)
                    for paragraph in cell.paragraphs:
                        align = WD_ALIGN_PARAGRAPH.CENTER if header else WD_ALIGN_PARAGRAPH.JUSTIFY
                        self.assertEqual(paragraph.alignment, align)
                        fmt = paragraph.paragraph_format
                        self.assertAlmostEqual(fmt.line_spacing, 1.0)
                        self.assertEqual(fmt.space_before.pt, 0)
                        self.assertEqual(fmt.space_after.pt, 3)
                        for run in paragraph.runs:
                            self.assert_explicit_font(run, "Times New Roman")
                            self.assertEqual(run.font.size.pt, 11)
                            self.assertEqual(str(run.font.color.rgb), "123456")
                            self.assertIs(run.bold, True if header else None)

    def assert_table_borders(self, table, visible: set[str]) -> None:
        borders = table._tbl.tblPr.find(qn("w:tblBorders"))
        self.assertIsNotNone(borders)
        for side in ("top", "bottom", "left", "right", "insideH", "insideV"):
            edge = borders.find(qn(f"w:{side}"))
            self.assertIsNotNone(edge, side)
            if side in visible:
                self.assertEqual(edge.get(qn("w:val")), "single")
            else:
                self.assertIn(edge.get(qn("w:val")), {"nil", "none"})

    def assert_header_rule(self, cell, visible: bool) -> None:
        bottom = cell._tc.tcPr.find(f"{qn('w:tcBorders')}/{qn('w:bottom')}")
        value = None if bottom is None else bottom.get(qn("w:val"))
        if visible:
            self.assertEqual(value, "single")
        else:
            self.assertIn(value, {None, "nil", "none"})

    def test_format_single_table_replaces_previous_borders_and_clears_row_flags(self) -> None:
        doc = Document()
        doc.add_table(rows=1, cols=1).cell(0, 0).text = "Untouched"
        doc.add_table(rows=3, cols=2)
        doc.save(str(self.source))
        options = {"op": "format_table", "table_index": 1}
        edit_docx(str(self.source), [
            {**options, "border_style": "three_line", "repeat_header": True,
             "prevent_row_split": True, "header_row_count": 2, "header_shading_hex": "ABCDEF"},
            {**options, "border_style": "grid", "repeat_header": False, "prevent_row_split": False},
        ], confirm=True)
        untouched, grid = Document(str(self.source)).tables
        self.assertIsNone(untouched._tbl.tblPr.find(qn("w:tblBorders")))
        self.assertEqual(untouched.cell(0, 0).text, "Untouched")
        self.assert_table_borders(grid, {"top", "bottom", "left", "right", "insideH", "insideV"})
        self.assertIsNone(grid._tbl.find(".//" + qn("w:tblHeader")))
        self.assertIsNone(grid._tbl.find(".//" + qn("w:cantSplit")))
        for row in grid.rows:
            for cell in row.cells:
                self.assert_header_rule(cell, False)
        edit_docx(str(self.source), [{**options, "border_style": "none"}], confirm=True)
        self.assert_table_borders(Document(str(self.source)).tables[1], set())

    def test_zero_header_keeps_body_emphasis_and_uses_merged_width(self) -> None:
        doc = Document()
        table = doc.add_table(rows=2, cols=3)
        title = table.cell(0, 0).merge(table.cell(0, 1))
        title.paragraphs[0].add_run("Spanning").bold = True
        doc.save(str(self.source))
        operation = {
            "op": "format_table", "table_index": 0, "column_widths_cm": [2.5, 3, 4],
            "border_style": "three_line", "header_row_count": 0, "header_shading_hex": "FFFFFF",
            "repeat_header": True, "header_bold": False, "body_align": "right", "cell_padding_pt": 0,
        }
        edit_docx(str(self.source), [operation], confirm=True)
        table = Document(str(self.source)).tables[0]
        self.assertIsNone(table._tbl.find(".//" + qn("w:tblHeader")))
        self.assertIsNone(table._tbl.find(".//" + qn("w:shd")))
        title = table.cell(0, 0)
        self.assert_header_rule(title, False)
        self.assertEqual(title.text, "Spanning")
        self.assertAlmostEqual(title.width.cm, 5.5, delta=0.01)
        self.assertAlmostEqual(table.cell(0, 2).width.cm, 4, delta=0.01)
        self.assertEqual(title.paragraphs[0].alignment, WD_ALIGN_PARAGRAPH.RIGHT)
        self.assertTrue(title.paragraphs[0].runs[0].bold)

    def test_delete_row_then_update_and_append_use_current_row_indices(self) -> None:
        doc = Document()
        table = doc.add_table(rows=3, cols=2)
        for i, row in enumerate(table.rows):
            row.cells[0].text = f"row {i}"
            row.cells[1].text = str(i)
        doc.save(str(self.source))
        original = self.source.read_bytes()
        operations = [
            {"op": "delete_table_row", "table_index": 0, "row": 1},
            {"op": "update_table_cell", "table_index": 0, "row": 1, "col": 1, "text": "Updated"},
            {"op": "add_table_row", "table_index": 0, "cells": ["New", "3"]},
        ]
        preview = edit_docx(str(self.source), operations, str(self.target))
        self.assertFalse(self.target.exists())
        deletion = preview["changes"][0]
        self.assertEqual(deletion["table_index"], 0)
        self.assertEqual(deletion["row"], 1)
        self.assertIn("row 1", deletion["before"])

        edit_docx(str(self.source), operations, str(self.target), confirm=True)
        self.assertEqual(self.source.read_bytes(), original)
        self.assertEqual(read_docx(str(self.target))["tables"][0]["data"], [
            ["row 0", "0"], ["row 2", "Updated"], ["New", "3"],
        ])

    def test_delete_top_row_of_vertical_merge_keeps_remaining_cells_addressable(self) -> None:
        doc = Document()
        table = doc.add_table(rows=3, cols=2)
        table.cell(0, 0).merge(table.cell(2, 0)).text = "Merged"
        table.cell(1, 1).text = "Keep"
        doc.save(str(self.source))
        edit_docx(str(self.source), [
            {"op": "delete_table_row", "table_index": 0, "row": 0},
            {"op": "update_table_cell", "table_index": 0, "row": 0, "col": 0, "text": "New"},
        ], confirm=True)
        table = Document(str(self.source)).tables[0]
        self.assertEqual(len(table.rows), 2)
        self.assertEqual(table.cell(0, 1).text, "Keep")
        self.assertEqual(table.cell(0, 0).text, "New")
        self.assertEqual(table.cell(1, 0).text, "New")

    def test_rejects_invalid_row_deletions_including_last_remaining_row(self) -> None:
        doc = Document()
        doc.add_table(rows=2, cols=1)
        doc.save(str(self.source))
        original = self.source.read_bytes()
        delete = {"op": "delete_table_row", "table_index": 0, "row": 0}
        for operations in (
            [{**delete, "row": -1}], [{**delete, "row": 2}],
            [{**delete, "table_index": 1}], [delete, delete],
            [delete, {"op": "update_table_cell", "table_index": 0, "row": 1, "col": 0, "text": "X"}],
        ):
            with self.subTest(operations=operations), self.assertRaises(ValueError):
                edit_docx(str(self.source), operations, confirm=True)
        self.assertEqual(self.source.read_bytes(), original)
        doc = Document()
        doc.add_table(rows=1, cols=2)
        doc.save(str(self.source))
        with self.assertRaisesRegex(ValueError, "last|only|one|single|1 row"):
            edit_docx(str(self.source), [delete])

    def test_insert_before_original_paragraph_and_end_then_format_by_document_order(self) -> None:
        doc = Document()
        doc.add_paragraph("Start")
        doc.add_paragraph("Anchor")
        doc.add_table(rows=1, cols=1).cell(0, 0).text = "Existing"
        doc.save(str(self.source))
        original = self.source.read_bytes()
        operations = [
            {"op": "insert_paragraph", "index": 1, "text": "Caption"},
            {"op": "insert_table", "index": 1, "headers": ["Item", "Score"],
             "rows": [["A", "1"], ["B", "2"]], "border_style": "three_line", "table_align": "right"},
            {"op": "format_table", "table_index": 0, "column_widths_cm": [4, 3], "header_bold": True},
            {"op": "insert_table", "index": "end", "rows": [["Last"]]},
        ]
        preview = edit_docx(str(self.source), operations)
        self.assertFalse(preview["applied"])
        self.assertEqual(self.source.read_bytes(), original)
        inserted = [item for item in preview["changes"] if item["op"] == "insert_table"]
        self.assertEqual([(item["table_index"], item["rows"]) for item in inserted], [(0, 3), (2, 1)])
        edit_docx(str(self.source), operations, confirm=True)
        updated = Document(str(self.source))
        order = [
            block.text if hasattr(block, "text") else block.cell(0, 0).text
            for block in updated.iter_inner_content()
        ]
        self.assertEqual(order, ["Start", "Caption", "Item", "Anchor", "Existing", "Last"])
        first, existing, last = updated.tables
        self.assertEqual(first.alignment, WD_TABLE_ALIGNMENT.RIGHT)
        self.assert_table_borders(first, {"top", "bottom"})
        self.assert_header_rule(first.cell(0, 0), True)
        self.assertEqual(first.cell(2, 1).text, "2")
        self.assertAlmostEqual(first.cell(1, 0).width.cm, 4, delta=0.01)
        self.assertIsNone(existing.alignment)
        self.assertEqual(last.alignment, WD_TABLE_ALIGNMENT.CENTER)
        self.assert_table_borders(last, {"top", "bottom", "left", "right", "insideH", "insideV"})

    def test_validation_precedes_simulation_for_all_table_targets_and_inserted_rows(self) -> None:
        doc = Document()
        doc.add_paragraph("Keep")
        doc.add_table(rows=2, cols=2)
        doc.add_table(rows=1, cols=1)
        doc.add_table(rows=6, cols=2)
        doc.save(str(self.source))
        original = self.source.read_bytes()
        valid = {"op": "update_paragraph", "index": 0, "text": "Changed"}
        fmt = {"op": "format_table", "table_index": 0}
        insert = {"op": "insert_table", "index": "end", "rows": [["A", "B"]]}
        invalid = [
            {**insert, "index": 1}, {**insert, "headers": ["A"]},
            {**insert, "rows": []}, {**insert, "rows": [[]]},
            {**insert, "rows": [["one"], ["two", "three"]]},
            {**fmt, "table_index": -1}, {**fmt, "table_index": 3},
            {**fmt, "table_index": 2, "header_row_count": 6},
            {**fmt, "column_widths_cm": [2]}, {**fmt, "column_widths_cm": [2, 0.49]},
            {**fmt, "column_widths_cm": [2, 25.1]},
            {**fmt, "table_index": "all", "column_widths_cm": [2, 2]},
            {**fmt, "header_shading_hex": "#XXXXXX"}, {**fmt, "color_hex": "12345"},
            {**fmt, "header_align": "bad"}, {**fmt, "font_name": " "},
            {**fmt, "header_row_count": -1}, {**fmt, "header_row_count": 3},
            {**fmt, "table_index": "all", "header_row_count": 2},
            {**fmt, "border_style": "double"}, {**fmt, "table_align": "justify"},
            {**fmt, "body_align": "top"}, {**fmt, "vertical_align": "right"},
        ]
        for field, low, high in (
            ("font_size_pt", 6, 72), ("line_spacing", 0.5, 4),
            ("space_before_pt", 0, 72), ("space_after_pt", 0, 72), ("cell_padding_pt", 0, 24),
        ):
            invalid.extend(({**fmt, field: low - 0.1}, {**fmt, field: high + 0.1}))
        with patch.object(docx_tools, "_update_paragraph") as update:
            for operation in invalid:
                with self.subTest(operation=operation), self.assertRaises(ValueError):
                    edit_docx(str(self.source), [valid, operation], confirm=True)
            with self.assertRaises(ValueError):
                edit_docx(str(self.source), [
                    valid, insert, {**fmt, "table_index": 3, "column_widths_cm": [3]},
                ], confirm=True)
            with self.assertRaises(ValueError):
                edit_docx(str(self.source), [
                    valid, {"op": "delete_table_row", "table_index": 0, "row": 1},
                    {**fmt, "header_row_count": 2},
                ], confirm=True)
            update.assert_not_called()
        self.assertEqual(self.source.read_bytes(), original)

    def test_bad_formatting_is_rejected_before_any_operation_runs(self) -> None:
        doc = Document()
        doc.add_paragraph("Original")
        doc.save(str(self.source))
        original = self.source.read_bytes()
        valid = {"op": "update_paragraph", "index": 0, "text": "Changed"}
        paragraph = {"op": "format_paragraphs", "indices": [0], "bold": True}
        style = {"op": "update_style", "style_name": "Normal", "italic": True}
        page = {"op": "set_page_setup", "paper_size": "A4"}
        invalid = [
            {**paragraph, "indices": [-1]}, {**paragraph, "indices": [0, 1]},
            {**paragraph, "style": "Absent"}, {**paragraph, "style_filter": "Absent"},
            {**style, "style_name": "Absent"}, {**style, "style_name": "Default Paragraph Font"},
            {**style, "color_hex": "#12345g"}, {**paragraph, "color_hex": "abc"},
            {**paragraph, "align": "top"}, {**style, "font_name": " "},
            {**page, "section_index": -1}, {**page, "section_index": 1},
            {**page, "margin_left_cm": -1}, {**page, "margin_right_cm": 10.1},
            {**page, "margin_top_cm": 0.49}, {**page, "margin_bottom_cm": 15},
            {**page, "paper_size": "A3"}, {**page, "orientation": "horizontal"},
        ]
        for field, low, high in (
            ("font_size_pt", 6, 72), ("line_spacing", 0.5, 4),
            ("space_before_pt", 0, 144), ("space_after_pt", 0, 144),
            ("first_line_indent_cm", -5, 10), ("left_indent_cm", 0, 10),
        ):
            invalid.extend([{**paragraph, field: low - 0.1}, {**style, field: high + 0.1}])
        with patch.object(docx_tools, "_update_paragraph") as update:
            for operation in invalid:
                with self.subTest(operation=operation), self.assertRaises(ValueError):
                    edit_docx(str(self.source), [valid, operation], confirm=True)
            update.assert_not_called()
        self.assertEqual(self.source.read_bytes(), original)

    def test_preview_and_commit_cross_run_replacement_preserve_formatting(self) -> None:
        doc = Document()
        paragraph = doc.add_paragraph()
        paragraph.add_run("Before ").italic = True
        paragraph.add_run("pre AB").bold = True
        paragraph.add_run("CD post").underline = True
        paragraph.add_run(" tail").italic = True
        doc.save(str(self.source))
        original = self.source.read_bytes()
        edits = [{"op": "replace_text", "old_text": "ABCD", "new_text": "New"}]
        with patch.object(WordDocument, "save") as save:
            preview = edit_docx(str(self.source), edits)
            save.assert_not_called()
        self.assertFalse(preview["confirmed"])
        self.assertFalse(preview["applied"])
        self.assertEqual(preview["operations_count"], 1)
        self.assertEqual(preview["changes_count"], 1)
        self.assertEqual(Path(preview["source_path"]), self.source)
        self.assertEqual(Path(preview["target_path"]), self.source)
        self.assertIn("ABCD", preview["changes"][0]["before"])
        self.assertIn("New", preview["changes"][0]["after"])
        self.assertEqual(self.source.read_bytes(), original)
        result = edit_docx(str(self.source), edits, confirm=True)
        self.assertTrue(result["confirmed"])
        self.assertTrue(result["applied"])
        self.assertEqual(result["size_bytes"], self.source.stat().st_size)
        self.assertEqual(result["changes_count"], preview["changes_count"])
        paragraph = Document(str(self.source)).paragraphs[0]
        self.assertEqual(paragraph.text, "Before pre New post tail")
        self.assertTrue(paragraph.runs[0].italic)
        self.assertTrue(paragraph.runs[1].bold)
        self.assertEqual(paragraph.runs[1].text, "pre New")
        self.assertEqual(paragraph.runs[2].text, " post")
        self.assertTrue(paragraph.runs[2].underline)
        self.assertTrue(paragraph.runs[-1].italic)

    def test_replacement_preserves_inline_image_in_matching_run(self) -> None:
        chart = self.project / "chart.png"
        Image.new("RGB", (10, 5), "green").save(chart)
        doc = Document()
        run = doc.add_paragraph().add_run("Fig. 1")
        run.bold = True
        run.add_picture(str(chart), width=Inches(1))
        doc.save(str(self.source))

        edit_docx(str(self.source), [
            {"op": "replace_text", "old_text": "Fig. 1", "new_text": "Figure A"},
        ], confirm=True)

        updated = Document(str(self.source))
        self.assertEqual(updated.paragraphs[0].text, "Figure A")
        self.assertTrue(updated.paragraphs[0].runs[0].bold)
        self.assertEqual(len(updated.inline_shapes), 1)
        self.assertEqual(updated.inline_shapes[0].width, Inches(1))

    def test_original_indices_and_table_edits_to_new_output(self) -> None:
        doc = Document()
        doc.add_paragraph("Remove")
        doc.add_paragraph()
        doc.add_paragraph().add_run("Before").bold = True
        table = doc.add_table(rows=1, cols=2)
        table.cell(0, 0).paragraphs[0].add_run("A").italic = True
        table.cell(0, 1).text = "B"
        doc.save(str(self.source))
        original = self.source.read_bytes()
        edits = [
            {"op": "insert_paragraph", "index": 1, "text": "First"},
            {"op": "delete_paragraph", "index": 0},
            {"op": "update_paragraph", "index": 2, "text": "Updated", "style": "Heading 2"},
            {"op": "update_table_cell", "table_index": 0, "row": 0, "col": 0, "text": "A2"},
            {"op": "add_table_row", "table_index": 0, "cells": ["C", "D"]},
            {"op": "insert_paragraph", "index": "end", "text": "Last"},
        ]
        target = self.project / "exports" / "copy.docx"
        preview = edit_docx(str(self.source), edits, str(target))
        self.assertEqual(preview["changes_count"], len(edits))
        self.assertFalse(target.parent.exists())
        result = edit_docx(str(self.source), edits, str(target), confirm=True)
        self.assertEqual(Path(result["target_path"]), target)
        self.assertEqual(self.source.read_bytes(), original)
        output = Document(str(target))
        self.assertEqual([p.text for p in output.paragraphs], ["First", "", "Updated", "Last"])
        self.assertEqual(output.paragraphs[2].style.name, "Heading 2")
        self.assertTrue(output.paragraphs[2].runs[0].bold)
        cell = output.tables[0].cell(0, 0)
        self.assertEqual(cell.text, "A2")
        self.assertTrue(cell.paragraphs[0].runs[0].italic)
        self.assertEqual([c.text for c in output.tables[0].rows[-1].cells], ["C", "D"])

    def test_replace_multiple_literal_matches_in_one_run(self) -> None:
        doc = Document()
        paragraph = doc.add_paragraph()
        paragraph.add_run("a.b axb a.b").italic = True
        paragraph.add_run(" suffix").bold = True
        doc.save(str(self.source))
        operation = {"op": "replace_text", "old_text": "a.b", "new_text": "item"}
        result = edit_docx(str(self.source), [operation], confirm=True)
        self.assertEqual(result["changes_count"], 2)
        edited = Document(str(self.source)).paragraphs[0]
        self.assertEqual(edited.text, "item axb item suffix")
        self.assertTrue(edited.runs[0].italic)
        self.assertTrue(edited.runs[-1].bold)

    def test_replacement_scope_and_first_match(self) -> None:
        doc = Document()
        doc.add_paragraph("OLD old")
        doc.add_table(rows=1, cols=1).cell(0, 0).text = "old"
        doc.sections[0].header.paragraphs[0].text = "old"
        doc.sections[0].footer.paragraphs[0].text = "old"
        doc.save(str(self.source))
        edits = [
            {"op": "replace_text", "old_text": "old", "new_text": "once",
             "case_sensitive": False, "replace_all": False, "include_tables": False},
            {"op": "replace_text", "old_text": "old", "new_text": "default"},
            {"op": "replace_text", "old_text": "old", "new_text": "section",
             "include_headers_footers": True},
        ]
        result = edit_docx(str(self.source), edits, confirm=True)
        self.assertEqual(result["changes_count"], 5)
        updated = Document(str(self.source))
        self.assertEqual(updated.paragraphs[0].text, "once default")
        self.assertEqual(updated.tables[0].cell(0, 0).text, "default")
        self.assertEqual(updated.sections[0].header.paragraphs[0].text, "section")
        self.assertEqual(updated.sections[0].footer.paragraphs[0].text, "section")

    def test_bounded_change_summary(self) -> None:
        doc = Document()
        doc.save(str(self.source))
        preview = edit_docx(str(self.source), [
            {"op": "insert_paragraph", "index": "end", "text": str(i)} for i in range(55)
        ])
        self.assertEqual(preview["changes_count"], 55)
        self.assertEqual(len(preview["changes"]), 50)
        self.assertTrue(preview["changes_truncated"])

    def test_replace_visits_shared_headers_and_merged_cells_once(self) -> None:
        doc = Document()
        doc.sections[0].header.paragraphs[0].text = "unit"
        doc.add_section()
        table = doc.add_table(rows=1, cols=2)
        table.cell(0, 0).merge(table.cell(0, 1)).text = "unit"
        doc.save(str(self.source))
        edit = {
            "op": "replace_text", "old_text": "unit", "new_text": "unit 1",
            "include_headers_footers": True,
        }
        result = edit_docx(str(self.source), [edit], confirm=True)
        self.assertEqual(result["changes_count"], 2)
        data = read_docx(str(self.source), include_headers_footers=True)
        self.assertEqual([s["header"] for s in data["headers_footers"]], ["unit 1", "unit 1"])
        self.assertEqual(data["tables"][0]["data"], [["unit 1", "unit 1"]])

    def test_read_only_source_can_be_edited_only_as_a_writable_copy(self) -> None:
        protected = self.read_only / "notes.docx"
        with self.assertRaises(PermissionError):
            create_docx(str(protected), [{"type": "paragraph", "text": "old"}])
        doc = Document()
        doc.add_paragraph("old")
        doc.save(str(protected))
        original = protected.read_bytes()
        self.assertEqual(read_docx(str(protected))["paragraphs"][0]["text"], "old")
        edits = [{"op": "update_paragraph", "index": 0, "text": "new"}]
        for confirm in (False, True):
            for target in (None, str(protected)):
                with self.assertRaises(PermissionError):
                    edit_docx(str(protected), edits, target, confirm=confirm, overwrite=True)
        edit_docx(str(protected), edits, str(self.target), confirm=True)
        with self.assertRaises(PermissionError):
            edit_docx(str(self.target), edits, str(protected), confirm=True, overwrite=True)
        self.assertEqual(protected.read_bytes(), original)
        self.assertEqual(Document(str(self.target)).paragraphs[0].text, "new")
        for confirm in (False, True):
            with self.assertRaises(FileExistsError):
                edit_docx(str(protected), edits, str(self.target), confirm=confirm)
        edits[0]["text"] = "Updated copy"
        edit_docx(str(protected), edits, str(self.target), confirm=True, overwrite=True)
        self.assertEqual(Document(str(self.target)).paragraphs[0].text, "Updated copy")
        self.assertEqual(protected.read_bytes(), original)

    def test_invalid_operations_do_not_publish_partial_changes(self) -> None:
        doc = Document()
        doc.add_paragraph("Keep")
        doc.add_table(rows=1, cols=2)
        doc.save(str(self.source))
        original = self.source.read_bytes()
        valid = {"op": "update_paragraph", "index": 0, "text": "New"}
        for operation in (
            {"op": "unknown"},
            {"op": "update_paragraph", "index": 1, "text": "Missing"},
            {"op": "update_paragraph", "index": 0, "text": "X", "style": "Missing style"},
            {"op": "insert_paragraph", "index": -1, "text": "X"},
            {"op": "delete_paragraph", "index": 4},
            {"op": "update_table_cell", "table_index": 0, "row": 1, "col": 0, "text": "X"},
            {"op": "update_table_cell", "table_index": 1, "row": 0, "col": 0, "text": "X"},
            {"op": "add_table_row", "table_index": 0, "cells": ["Only one"]},
            {"op": "replace_text", "old_text": "", "new_text": "X"},
        ):
            with self.subTest(operation=operation), self.assertRaises(ValueError):
                edit_docx(str(self.source), [valid, operation], confirm=True)
        for operations in ([], [valid] * 101):
            with self.assertRaises(ValueError):
                edit_docx(str(self.source), operations, confirm=True)
        self.assertEqual(self.source.read_bytes(), original)

    def test_locked_target_preserves_source_and_cleans_completed_temporary_file(self) -> None:
        create_docx(str(self.source), [{"type": "paragraph", "text": "Keep"}])
        original = self.source.read_bytes()
        edit = {"op": "update_paragraph", "index": 0, "text": "Revised"}
        with patch("os.replace", side_effect=PermissionError("File is locked")) as replace:
            with self.assertRaises(PermissionError):
                edit_docx(str(self.source), [edit], confirm=True)
        replace.assert_called_once()
        temporary, destination = replace.call_args.args
        self.assertEqual(Path(destination), self.source)
        self.assertFalse(Path(temporary).exists())
        self.assertEqual(self.source.read_bytes(), original)

    def test_failed_saves_preserve_original_and_clean_temporary_files(self) -> None:
        doc = Document()
        doc.add_paragraph("Keep")
        doc.save(str(self.source))
        original = self.source.read_bytes()

        def fail_save(document, path):
            temporary = Path(path)
            self.assertEqual(temporary.parent, self.source.parent)
            self.assertNotEqual(temporary, self.source)
            temporary.write_bytes(b"incomplete")
            raise OSError("Interrupted save")

        with patch.object(WordDocument, "save", fail_save):
            with self.assertRaises(OSError):
                create_docx(str(self.source), [{"type": "page_break"}], overwrite=True)
            with self.assertRaises(OSError):
                edit_docx(str(self.source), [{"op": "delete_paragraph", "index": 0}], confirm=True)
        self.assertEqual(self.source.read_bytes(), original)
        self.assertEqual(set(self.project.iterdir()), {self.source, self.read_only})

    def test_academic_page_break_and_keep_on_paragraph_and_style(self) -> None:
        doc = Document()
        doc.add_heading("Chapter", level=1)
        doc.save(str(self.source))
        for enabled in (True, False):
            flags = {"page_break_before": enabled, "keep_with_next": enabled}
            edit_docx(str(self.source), [
                {"op": "update_style", "style_name": "Heading 1", **flags},
                {"op": "format_paragraphs", "indices": [0], **flags},
            ], confirm=True)
            saved = Document(str(self.source))
            for target in (saved.styles["Heading 1"], saved.paragraphs[0]):
                self.assertIs(target.paragraph_format.page_break_before, enabled)
                self.assertIs(target.paragraph_format.keep_with_next, enabled)

    def assert_page_field(self, story, alignment) -> None:
        self.assertFalse(story.is_linked_to_previous)
        codes = story._element.xpath(".//w:instrText")
        self.assertEqual([code.text for code in codes], [" PAGE "])
        paragraph = next(p for p in story.paragraphs if p._p.xpath(".//w:instrText"))
        self.assertEqual(paragraph.alignment, alignment)
        self.assertEqual(paragraph._p.xpath(".//w:fldChar/@w:fldCharType"),
                         ["begin", "separate", "end"])

    def test_academic_sections_and_page_numbers_preview_then_save(self) -> None:
        doc = Document()
        for title in ("Cover", "Preface", "Chapter"):
            doc.add_paragraph(title)
        doc.save(str(self.source))
        original = self.source.read_bytes()
        operations = [
            {"op": "set_page_setup", "paper_size": "A4", "margin_left_cm": 4},
            {"op": "insert_section_break", "index": 1},
            {"op": "insert_section_break", "index": 2, "break_type": "next_page"},
            {"op": "set_page_numbers", "number_format": "none"},
            {"op": "set_page_numbers", "section_index": 1, "number_format": "lower_roman",
             "start_at": 1},
            {"op": "set_page_numbers", "section_index": 2, "start_at": 1,
             "position": "top_right", "different_first_page": True,
             "first_page_position": "bottom_center", "font_name": "Times New Roman",
             "font_size_pt": 12},
        ]
        with patch.object(WordDocument, "save") as save:
            preview = edit_docx(str(self.source), operations, confirm=False)
            save.assert_not_called()
        self.assertFalse(preview["applied"])
        self.assertEqual(self.source.read_bytes(), original)
        edit_docx(str(self.source), operations, confirm=True)
        saved = Document(str(self.source))
        self.assertEqual(read_docx(str(self.source))["section_count"], 3)
        self.assertEqual([p.text for p in saved.paragraphs], ["Cover", "", "Preface", "", "Chapter"])
        for index in (1, 3):
            self.assertEqual(saved.paragraphs[index]._p.xpath("./w:pPr/w:sectPr/w:type/@w:val"),
                             ["nextPage"])
        for section in saved.sections:
            self.assertAlmostEqual(section.page_width.cm, 21, delta=0.01)
            self.assertAlmostEqual(section.page_height.cm, 29.7, delta=0.01)
            self.assertAlmostEqual(section.left_margin.cm, 4, delta=0.01)
        cover, preface, chapter = saved.sections
        for story in (cover.header, cover.footer):
            self.assertFalse(story._element.xpath(".//w:instrText"))
        for section, fmt in ((preface, "lowerRoman"), (chapter, "decimal")):
            self.assertEqual(section._sectPr.xpath("./w:pgNumType/@w:fmt"), [fmt])
            self.assertEqual(section._sectPr.xpath("./w:pgNumType/@w:start"), ["1"])
            self.assertFalse(section.header.is_linked_to_previous)
            self.assertFalse(section.footer.is_linked_to_previous)
        self.assert_page_field(preface.footer, WD_ALIGN_PARAGRAPH.CENTER)
        self.assertTrue(chapter.different_first_page_header_footer)
        self.assertFalse(chapter.first_page_header.is_linked_to_previous)
        self.assert_page_field(chapter.header, WD_ALIGN_PARAGRAPH.RIGHT)
        self.assert_page_field(chapter.first_page_footer, WD_ALIGN_PARAGRAPH.CENTER)
        for story in (chapter.header, chapter.first_page_footer):
            run = next(run for p in story.paragraphs for run in p.runs
                       if run.element.find(qn("w:instrText")) is not None)
            self.assert_explicit_font(run, "Times New Roman")
            self.assertEqual(run.font.size.pt, 12)

    def test_academic_section_break_types_at_end(self) -> None:
        doc = Document()
        doc.add_paragraph("Body")
        doc.save(str(self.source))
        breaks = {"continuous": "continuous", "odd_page": "oddPage", "even_page": "evenPage"}
        edit_docx(str(self.source), [
            {"op": "insert_section_break", "index": "end", "break_type": kind}
            for kind in breaks
        ], confirm=True)
        saved = Document(str(self.source))
        self.assertEqual(len(saved.sections), 4)
        # Each section's properties describe how that section starts, including
        # the final section whose properties are stored directly under w:body.
        self.assertEqual([s._sectPr.xpath("./w:type/@w:val")[0] for s in list(saved.sections)[1:]],
                         list(breaks.values()))

    def test_academic_repeat_continue_and_remove_page_numbers_preserves_footer(self) -> None:
        doc = Document()
        doc.sections[0].footer.paragraphs[0].text = "Department"
        doc.add_section()
        doc.save(str(self.source))
        numbers = {"op": "set_page_numbers", "section_index": "all", "position": "bottom_left"}
        edit_docx(str(self.source), [{**numbers, "start_at": 7}], confirm=True)
        continued = {**numbers, "number_format": "upper_roman", "start_at": None}
        edit_docx(str(self.source), [continued, continued], confirm=True)
        for section in Document(str(self.source)).sections:
            self.assertEqual(section._sectPr.xpath("./w:pgNumType/@w:fmt"), ["upperRoman"])
            self.assertFalse(section._sectPr.xpath("./w:pgNumType/@w:start"))
            self.assert_page_field(section.footer, WD_ALIGN_PARAGRAPH.LEFT)
        for option in ({"position": "none"}, {"number_format": "none"}):
            edit_docx(str(self.source), [{"op": "set_page_numbers", **option}], confirm=True)
            first, second = Document(str(self.source)).sections
            self.assertFalse(first.footer._element.xpath(".//w:instrText"))
            self.assertIn("Department", first.footer._element.xpath(".//w:t/text()"))
            self.assert_page_field(second.footer, WD_ALIGN_PARAGRAPH.LEFT)
            edit_docx(str(self.source), [numbers], confirm=True)

    def test_academic_clear_page_only_in_middle_of_linked_sections(self) -> None:
        doc = Document()
        footer = doc.sections[0].footer.paragraphs[0]
        footer.add_run("Report ")
        docx_tools._append_complex_field(footer, " PAGE ", "3")
        footer.add_run(" / ")
        docx_tools._append_complex_field(footer, " NUMPAGES ", "12")
        doc.add_section()
        doc.add_section()
        doc.save(str(self.source))
        edit_docx(str(self.source), [
            {"op": "set_page_numbers", "section_index": 1, "position": "none"},
        ], confirm=True)
        saved = Document(str(self.source))
        for index, section in enumerate(saved.sections):
            paragraph = section.footer.paragraphs[0]
            codes = paragraph._p.xpath(".//w:instrText/text()")
            self.assertEqual(codes, [" NUMPAGES "] if index == 1 else [" PAGE ", " NUMPAGES "])
            self.assertEqual(paragraph.text, "Report  / 12" if index == 1 else "Report 3 / 12")

    def test_academic_invalid_section_and_numbering_before_edits(self) -> None:
        doc = Document()
        doc.add_paragraph("Body")
        doc.save(str(self.source))
        original = self.source.read_bytes()
        invalid = [
            {"op": "insert_section_break", "index": 9},
            {"op": "insert_section_break", "index": 0, "break_type": "page"},
            *({"op": "set_page_numbers", **options} for options in (
                {"section_index": 1}, {"section_index": -1}, {"start_at": 0},
                {"number_format": "roman"}, {"position": "center"},
                {"first_page_position": "left"}, {"font_size_pt": 5}, {"font_size_pt": 25},
            )),
        ]
        update = {"op": "update_paragraph", "index": 0, "text": "Changed"}
        with patch.object(docx_tools, "_update_paragraph") as mutate:
            for operation in invalid:
                with self.subTest(operation=operation), self.assertRaises(ValueError):
                    edit_docx(str(self.source), [update, operation], confirm=True)
            mutate.assert_not_called()
        self.assertEqual(self.source.read_bytes(), original)


if __name__ == "__main__":
    unittest.main()
