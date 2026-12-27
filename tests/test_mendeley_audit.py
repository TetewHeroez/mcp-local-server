import os
import sys
import tempfile
import unittest
import zipfile
from importlib.util import find_spec
from pathlib import Path
from unittest.mock import patch

if find_spec("docx") is not None:
    from docx import Document
    from docx.oxml import OxmlElement
    from docx.oxml.ns import qn

from security import ensure_not_sensitive
from tools.filesystem.files import copy_file, list_directory, read_file
from tools.filesystem.search import search_files
from tools.mendeley import mendeley_audit_docx


class PrivateFilesTests(unittest.TestCase):
    def test_tokens_are_hidden_from_file_tools_including_custom_name(self) -> None:
        root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.enterContext(patch("security.get_allowed_dirs", return_value=[root]))
        self.enterContext(patch("security.is_path_read_only", return_value=False))
        self.enterContext(patch.dict(os.environ, MENDELEY_TOKEN_PATH=str(root / "custom.store")))
        for name in (".mendeley_tokens.json", "MY-MENDELEY-TOKEN.backup", ".mendeley_token_tmp", "custom.store"):
            token = root / name
            token.write_text("private fixture", encoding="utf-8")
            with self.subTest(name=name):
                with self.assertRaises(PermissionError):
                    ensure_not_sensitive(token)
                with self.assertRaises(PermissionError):
                    read_file(str(token))
                with self.assertRaises(PermissionError):
                    copy_file(str(token), str(root / "copy.txt"))
        self.assertEqual(search_files(str(root), content_query="private fixture"), [])
        self.assertEqual(list_directory(str(root)), [])
        self.assertFalse((root / "copy.txt").exists())


@unittest.skipUnless(find_spec("docx"), "Enable Word for DOCX audits.")
class MendeleyAuditTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.allowed = self.root / "papers"
        self.allowed.mkdir()
        self.path = self.allowed / "draft.docx"
        self.enterContext(patch("security.get_allowed_dirs", return_value=[self.allowed]))
        self.enterContext(patch("security.is_path_read_only", return_value=True))
        self.client = self.enterContext(patch("tools.mendeley.MendeleyClient", autospec=True)).return_value
        self.client.pages.side_effect = self.pages

    async def pages(self, path, **kwargs):
        if path == "/folders/chapter/documents":
            return [{"id": "a"}, {"id": "b"}, {"id": "c"}]
        self.assertEqual(path, "/documents")
        return [
            {"id": "a", "title": "Study of Rain", "authors": [{"last_name": "Lee"}],
             "year": 2023, "source": "Studies", "identifiers": {"doi": "10.1234/abc"}},
            {"id": "b", "title": "Another paper", "identifiers": {"doi": "DOI:10.1234/ABC"}},
            {"id": "c", "title": "Thesis Example", "identifiers": {"doi": "10.1234/unique"}},
            {"id": "outside", "title": "Missing"},
        ]

    async def test_read_only_markers_in_body_and_table_and_split_fields(self) -> None:
        document = Document()
        paragraph = document.add_paragraph("[ci")
        paragraph.add_run("Te: Study of Rain] [CITE: Missing]")
        cell = document.add_table(rows=1, cols=1).cell(0, 0)
        cell.text = "[CITE: 10.1234/unique]"
        control = OxmlElement("w:sdt")
        properties = OxmlElement("w:sdtPr")
        tag = OxmlElement("w:tag")
        tag.set(qn("w:val"), "MENDELEY_CITATION_v3_example")
        properties.append(tag)
        control.append(properties)
        cell.paragraphs[0]._p.append(control)
        field = document.add_paragraph()
        for part in (" ADDIN CSL_", "CITATION {} "):
            code = OxmlElement("w:instrText")
            code.text = part
            field.add_run()._r.append(code)
        document.save(self.path)
        original = self.path.read_bytes()

        report = await mendeley_audit_docx(str(self.path), folder_id="chapter")
        self.assertEqual(self.path.read_bytes(), original)
        self.assertEqual(report["cite_placeholders_total"], 3)
        self.assertEqual([p["document_id"] for p in report["matched_placeholders"]], ["a", "c"])
        self.assertEqual([p["paragraph_index"] for p in report["matched_placeholders"]], [0, 1])
        self.assertEqual(report["unmatched_placeholders"][0]["marker"], "[CITE: Missing]")
        self.assertEqual(report["mendeley_v3_citations_count"], 1)
        self.assertEqual(report["legacy_csl_fields_count"], 1)
        self.assertTrue(report["has_mixed_citation_formats"])
        self.assertEqual(report["library_duplicate_dois"], [{"doi": "10.1234/abc", "document_ids": ["a", "b"]}])
        self.assertEqual(report["library_incomplete_metadata"][0]["missing_fields"], ["authors", "year", "source"])
        self.client.request.assert_not_awaited()
        self.assertEqual(self.client.pages.await_count, 2)

    async def test_ambiguous_titles_and_author_year_in_header(self) -> None:
        document = Document()
        document.add_paragraph("[CITE: Study] [CITE: Study]")
        document.sections[0].header.paragraphs[0].text = "[CITE: Lee, 2023]"
        document.save(self.path)
        self.client.pages.side_effect = None
        self.client.pages.return_value = [
            {"id": "a", "title": "Study One", "authors": [{"last_name": "Lee"}], "year": 2023},
            {"id": "b", "title": "Study Two", "authors": [{"last_name": "Lee"}], "year": 2024},
        ]
        report = await mendeley_audit_docx(str(self.path))
        self.assertEqual(report["matched_placeholders"][0]["document_id"], "a")
        self.assertEqual(len(report["unmatched_placeholders"]), 2)
        self.assertEqual(report["unmatched_placeholders"][0]["reason"], "ambiguous")
        self.assertFalse(report["has_mixed_citation_formats"])

    async def test_unsafe_paths_and_zip_preflight_fail_before_remote_calls(self) -> None:
        for source in (self.root / "outside.docx", self.allowed / ".git" / "ref.docx", self.allowed / ".env.docx"):
            with self.subTest(name=source.name), self.assertRaises(PermissionError):
                await mendeley_audit_docx(str(source))
        with zipfile.ZipFile(self.path, "w") as package:
            package.writestr("word/document.xml", b"invalid")
        with self.assertRaises(ValueError):
            await mendeley_audit_docx(str(self.path))
        self.client.pages.assert_not_awaited()

    async def test_missing_optional_word_dependency_gives_install_hint(self) -> None:
        with patch.dict(sys.modules, {"docx": None, "docx.oxml.ns": None}):
            with self.assertRaisesRegex(RuntimeError, "requirements-word.txt"):
                await mendeley_audit_docx(str(self.path))
        self.client.pages.assert_not_awaited()
