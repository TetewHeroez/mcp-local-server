import unittest
from copy import deepcopy
from unittest.mock import AsyncMock, patch

from tools import mendeley
from tools.mendeley_client import MendeleyError


DOI = "10.1234/alpha"
PAPER = {
    "id": "paper-one", "type": "journal", "title": "Spatial Evidence",
    "authors": [{"first_name": "Ana", "last_name": "Morgan"}],
    "year": 2023, "source": "Data Review", "volume": "2", "issue": "4", "pages": "1-9",
    "abstract": "Survey of coastal change", "identifiers": {"doi": DOI, "pmid": "123"},
}


class LibraryTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        # Each mock stands in for a complete paginated API response.
        self.library = []
        self.catalog = []
        self.folders = [
            {"id": "root", "name": "Thesis"},
            {"id": "chapter", "name": "Chapter", "parent_id": "root"},
        ]
        self.members = []
        self.api = self.enterContext(patch("tools.mendeley.MendeleyClient", autospec=True)).return_value
        self.api.pages.side_effect = self.pages
        self.api.request.return_value = None
        self.crossref = self.enterContext(patch("tools.mendeley.fetch_citation", new_callable=AsyncMock))
        self.crossref.side_effect = AssertionError("Unexpected Crossref call.")

    async def pages(self, path, *, params=None, media="document"):
        if path == "/folders":
            return deepcopy(self.folders)
        if path == "/documents":
            return deepcopy(self.library)
        if path == "/folders/chapter/documents":
            return [{"id": item} for item in self.members]
        if path == "/catalog":
            self.assertEqual(params["view"], "all")
            self.assertEqual(params["doi"].casefold(), DOI)
            if isinstance(self.catalog, MendeleyError):
                raise self.catalog
            return deepcopy(self.catalog)
        if path == "/annotations":
            return [{"id": "note", "type": "note", "text": "Notes for " + params["document_id"]}]
        self.fail(f"Unexpected list request: {path}")

    async def test_invalid_writes_fail_before_network(self) -> None:
        for tool, options in (
            (mendeley.mendeley_create_folder, {"name": "Thesis", "confirm": "false"}),
            (mendeley.mendeley_add_document, {"title": "Thesis", "confirm": "false"}),
            (mendeley.mendeley_update_document, {"document_id": "paper", "title": "A", "confirm": "false"}),
            (mendeley.mendeley_add_document, {"title": "  "}),
            (mendeley.mendeley_add_document, {"doi": "not a DOI"}),
            (mendeley.mendeley_add_document, {"title": "Study", "folder_id": "../folder"}),
            (mendeley.mendeley_update_document, {"document_id": "../other", "title": "Another"}),
        ):
            with self.subTest(tool=tool.__name__, options=options), self.assertRaises(ValueError):
                await tool(**options)
        self.api.pages.assert_not_awaited()
        self.api.request.assert_not_awaited()
        self.crossref.assert_not_awaited()

    async def test_folder_tree_with_unordered_ancestors(self) -> None:
        self.folders.insert(0, {"id": "part", "name": "Methods", "parent_id": "chapter"})
        result = await mendeley.mendeley_list_folders()
        folders = {item["id"]: item for item in result["folders"]}
        self.assertEqual(folders["part"]["full_path"], "Thesis / Chapter / Methods")
        self.assertEqual(folders["root"]["full_path"], "Thesis")
        self.assertEqual(folders["chapter"]["parent_id"], "root")

    async def test_create_folder_preview_confirm_and_duplicate_under_same_parent(self) -> None:
        with self.assertRaises(ValueError):
            await mendeley.mendeley_create_folder("   ", confirm=True)
        preview = await mendeley.mendeley_create_folder("Chapter", parent_id="chapter")
        self.assertFalse(preview["confirmed"])
        self.assertFalse(preview["created"])
        self.api.request.assert_not_awaited()
        self.api.request.return_value = {"id": "new", "parent_id": "chapter", "name": "Chapter"}
        saved = await mendeley.mendeley_create_folder("Chapter", parent_id="chapter", confirm=True)
        self.assertTrue(saved["created"])
        self.api.request.assert_awaited_once()
        request = self.api.request.await_args
        self.assertEqual(request.args, ("POST", "/folders"))
        self.assertEqual(request.kwargs["json"], {"name": "Chapter", "parent_id": "chapter"})
        self.assertEqual(request.kwargs["media"], "folder")
        existing = await mendeley.mendeley_create_folder("Chapter", parent_id="root", confirm=True)
        self.assertTrue(existing["duplicate_found"])
        self.assertFalse(existing["created"])
        self.api.request.assert_awaited_once()

    async def test_search_folder_and_metadata_filters_with_annotations(self) -> None:
        self.library = [PAPER, {**PAPER, "id": "outside"}, {"id": "blank"}]
        self.members = ["paper-one", "blank"]
        result = await mendeley.mendeley_search_library(
            query="CoASTal", folder_id="chapter", doi=DOI.upper(), author="mORgAN",
            year=2023, include_annotations=True,
        )
        paper, = result["documents"]
        self.assertEqual(paper["id"], "paper-one")
        self.assertEqual(paper["authors"], ["Ana Morgan"])
        self.assertEqual(paper["doi"], DOI)
        self.assertEqual(paper["incomplete_fields"], [])
        self.assertEqual(paper["annotations"][0]["text"], "Notes for paper-one")
        paths = [call.args[0] for call in self.api.pages.await_args_list]
        self.assertCountEqual(paths, ["/folders/chapter/documents", "/documents", "/annotations"])
        for query in ("spatial", "REVIEW"):
            by_query = await mendeley.mendeley_search_library(query=query, limit=1)
            self.assertEqual(len(by_query["documents"]), 1)
            self.assertNotIn("annotations", by_query["documents"][0])
        for key, value in (("author", "Other"), ("year", 2020), ("doi", "10.1234/other")):
            with self.subTest(key=key):
                empty = await mendeley.mendeley_search_library(**{key: value})
                self.assertEqual(empty["documents"], [])

    async def test_annotations_fetched_for_at_most_ten_documents(self) -> None:
        self.library = [{**PAPER, "id": f"paper-{n}"} for n in range(14)]
        result = await mendeley.mendeley_search_library(include_annotations=True, limit=12)
        self.assertEqual(len(result["documents"]), 12)
        ids = [
            call.kwargs["params"]["document_id"] for call in self.api.pages.await_args_list
            if call.args[0] == "/annotations"
        ]
        self.assertEqual(len(ids), 10)
        self.assertEqual(len(set(ids)), 10)

    async def test_catalog_lookup_keeps_metadata_and_manual_overrides_in_preview(self) -> None:
        self.catalog = [PAPER]
        preview = await mendeley.mendeley_add_document(
            doi=" DOI: " + DOI.upper(), title="Preferred Title", source="New Journal", year=2025,
        )
        self.assertFalse(preview["duplicate_found"])
        self.assertFalse(preview["confirmed"])
        payload = preview["payload"]
        self.assertEqual(payload["title"], "Preferred Title")
        self.assertEqual(payload["source"], "New Journal")
        self.assertEqual(payload["year"], 2025)
        self.assertEqual(payload["identifiers"]["doi"].casefold(), DOI)
        self.assertEqual(payload["authors"], PAPER["authors"])
        self.assertNotIn("id", payload)
        self.crossref.assert_not_awaited()
        self.api.request.assert_not_awaited()

    async def test_fallback_crossref_supplies_missing_catalog_fields(self) -> None:
        self.crossref.side_effect = None
        self.crossref.return_value = {"metadata": {
            "title": "Fallback", "authors": ["Lin Lee"], "venue": "Example Review",
            "year": "2024", "volume": "4", "issue": "2", "pages": "11-15", "doi": DOI,
        }}
        for records in ([], [{"title": "Catalog title"}], MendeleyError("Not found", status_code=404)):
            with self.subTest(records=records):
                self.catalog = records
                result = await mendeley.mendeley_add_document(doi=DOI, pages="1-3")
                payload = result["payload"]
                expected = "Catalog title" if isinstance(records, list) and records else "Fallback"
                self.assertEqual(payload["title"], expected)
                self.assertEqual(payload["year"], 2024)
                self.assertEqual(payload["source"], "Example Review")
                self.assertEqual(payload["pages"], "1-3")
                self.assertEqual(payload["authors"], [{"first_name": "Lin", "last_name": "Lee"}])
                self.assertEqual(payload["identifiers"]["doi"], DOI)
        self.assertEqual(self.crossref.await_count, 3)
        self.api.request.assert_not_awaited()

    async def test_catalog_rate_limit_is_not_treated_as_a_lookup_miss(self) -> None:
        self.catalog = MendeleyError("Rate limit", status_code=429)
        with self.assertRaises(MendeleyError):
            await mendeley.mendeley_add_document(doi=DOI, confirm=True)
        self.crossref.assert_not_awaited()
        self.api.request.assert_not_awaited()

    async def test_duplicate_doi_still_assigns_when_both_sources_lack_metadata(self) -> None:
        self.crossref.side_effect = TimeoutError()
        self.library = [PAPER]
        result = await mendeley.mendeley_add_document(doi=DOI, folder_id="chapter", confirm=True)
        self.assertTrue(result["duplicate_found"])
        self.assertFalse(result["created"])
        self.assertTrue(result["added_to_folder"])
        self.assertTrue(result["warnings"])
        self.api.request.assert_awaited_once()
        assign = self.api.request.await_args
        self.assertEqual(assign.args, ("POST", "/folders/chapter/documents"))
        self.assertEqual(assign.kwargs["json"], {"id": PAPER["id"]})

    async def test_unknown_doi_without_title_never_creates_a_blank_document(self) -> None:
        self.crossref.side_effect = ValueError("Publication not found")
        with self.assertRaises(ValueError):
            await mendeley.mendeley_add_document(doi=DOI, confirm=True)
        self.api.request.assert_not_awaited()

    async def test_manual_add_preview_then_create_and_assign_in_order(self) -> None:
        options = {
            "title": "A Study", "authors": ["Ana Morgan"], "year": 2025,
            "source": "Journal", "folder_id": "chapter",
        }
        preview = await mendeley.mendeley_add_document(**options)
        self.assertFalse(preview["created"])
        self.assertEqual(preview["folder_id"], "chapter")
        self.assertEqual(preview["payload"]["authors"], PAPER["authors"])
        self.api.request.assert_not_awaited()
        self.api.request.side_effect = [{"id": "published", **preview["payload"]}, None]
        saved = await mendeley.mendeley_add_document(**options, confirm=True)
        self.assertTrue(saved["created"])
        self.assertTrue(saved["added_to_folder"])
        create, assign = self.api.request.await_args_list
        self.assertEqual(create.args, ("POST", "/documents"))
        self.assertEqual(create.kwargs["json"], preview["payload"])
        self.assertEqual(assign.args, ("POST", "/folders/chapter/documents"))
        self.assertEqual(assign.kwargs["json"], {"id": "published"})

    async def test_duplicate_doi_assigns_only_existing_document_when_missing_from_folder(self) -> None:
        self.library = [PAPER]
        self.catalog = [PAPER]
        options = {"doi": DOI.upper(), "title": "Another name", "folder_id": "chapter"}
        preview = await mendeley.mendeley_add_document(**options)
        self.assertTrue(preview["duplicate_found"])
        self.assertEqual(preview["existing_document_id"], "paper-one")
        self.api.request.assert_not_awaited()
        saved = await mendeley.mendeley_add_document(**options, confirm=True)
        self.assertTrue(saved["added_to_folder"])
        self.assertFalse(saved["created"])
        self.api.request.assert_awaited_once()
        assign = self.api.request.await_args
        self.assertEqual(assign.args, ("POST", "/folders/chapter/documents"))
        self.assertEqual(assign.kwargs["json"], {"id": "paper-one"})
        self.members = ["paper-one"]
        repeated = await mendeley.mendeley_add_document(**options, confirm=True)
        self.assertFalse(repeated["added_to_folder"])
        self.api.request.assert_awaited_once()

    async def test_duplicate_title_requires_same_year(self) -> None:
        self.library = [PAPER]
        title = "  SPATIAL   evidence  "
        duplicate = await mendeley.mendeley_add_document(title=title, year=2023, confirm=True)
        self.assertTrue(duplicate["duplicate_found"])
        self.assertEqual(duplicate["existing_document_id"], PAPER["id"])
        self.api.request.assert_not_awaited()
        other_year = await mendeley.mendeley_add_document(title=title, year=2022)
        self.assertFalse(other_year["duplicate_found"])
        self.api.request.assert_not_awaited()

    async def test_update_without_changes_never_patches(self) -> None:
        self.api.request.return_value = PAPER
        result = await mendeley.mendeley_update_document(PAPER["id"], title=PAPER["title"], confirm=True)
        self.assertFalse(result["updated"])
        self.assertEqual(result["before"], {})
        self.assertEqual(result["after"], {})
        self.api.request.assert_awaited_once()
        self.assertEqual(self.api.request.await_args.args[0], "GET")

    async def test_update_diff_preserves_existing_identifiers(self) -> None:
        current = deepcopy(PAPER)
        current["identifiers"]["external_catalog"] = "local-record"
        self.api.request.return_value = deepcopy(current)
        changes = {"title": "New findings", "doi": "10.1234/changed", "year": 2023}
        preview = await mendeley.mendeley_update_document("paper-one", **changes)
        self.assertFalse(preview["updated"])
        self.assertEqual(preview["before"]["title"], PAPER["title"])
        self.assertEqual(preview["after"]["title"], changes["title"])
        self.assertNotIn("year", preview["before"])
        self.assertNotIn("source", preview["after"])
        self.api.request.assert_awaited_once()
        self.assertEqual(self.api.request.await_args.args, ("GET", "/documents/paper-one"))
        self.api.request.reset_mock()
        identifiers = {**current["identifiers"], "doi": changes["doi"]}
        self.api.request.side_effect = [current, {**current, "title": changes["title"], "identifiers": identifiers}]
        saved = await mendeley.mendeley_update_document("paper-one", **changes, confirm=True)
        self.assertTrue(saved["updated"])
        self.assertEqual(saved["document"]["title"], changes["title"])
        read, update = self.api.request.await_args_list
        self.assertEqual(read.args, ("GET", "/documents/paper-one"))
        self.assertEqual(update.args, ("PATCH", "/documents/paper-one"))
        self.assertEqual(update.kwargs["json"], {"title": changes["title"], "identifiers": identifiers})
