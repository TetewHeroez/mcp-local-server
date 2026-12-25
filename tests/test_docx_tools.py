import tempfile
import unittest
import zipfile
from pathlib import Path
from unittest.mock import patch

from docx import Document
from docx.document import Document as WordDocument
from docx.enum.text import WD_ALIGN_PARAGRAPH
from docx.shared import Inches
from PIL import Image

from tools import docx_tools
from tools.docx_tools import create_docx, edit_docx, read_docx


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
        self.assertEqual(result["table_count"], 1)
        self.assertEqual(result["paragraphs"][0], {
            "index": 0, "style": "Heading 1", "text": "Heading",
        })
        self.assertEqual(result["paragraphs"][-1]["index"], 2)
        self.assertEqual(result["paragraphs"][-1]["text"], "Text")
        self.assertEqual(result["tables"], [
            {"table_index": 0, "rows": 1, "cols": 2, "data": [["A", "B"]]},
        ])
        sections = read_docx(str(self.source), include_headers_footers=True)["headers_footers"]
        self.assertEqual(len(sections), 1)
        self.assertEqual(sections[0]["header"], "Top")
        self.assertEqual(sections[0]["footer"], "Bottom")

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


if __name__ == "__main__":
    unittest.main()
