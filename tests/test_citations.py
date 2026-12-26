import asyncio
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, Mock, patch
from urllib.parse import parse_qs, urlsplit

from tools.citations import fetch_citation


DOI = "10.1234/research_x"
ARXIV = "2401.12345v2"
CROSSREF = {
    "DOI": DOI,
    "type": "journal-article",
    "title": ["  Research\n &amp;  practice: 50% of A_B "],
    "author": [{"given": "Ana", "family": "García"}, {"given": "Kai", "family": "Lee"}],
    "published": {"date-parts": [[2024, 6, 1]]},
    "container-title": ["  Data   &amp;\n Methods "],
    "volume": "14",
    "issue": "2",
    "page": "23-30",
}
ATOM = b"""<?xml version="1.0" encoding="utf-8"?>
<feed xmlns="http://www.w3.org/2005/Atom" xmlns:arxiv="http://arxiv.org/schemas/atom">
  <entry>
    <id>https://arxiv.org/abs/2401.12345v2</id>
    <title>Notes   &amp;
      examples</title>
    <author><name> Lin   Morgan </name></author>
    <author><name>Ravi Patel</name></author>
    <published>2024-01-22T12:00:00Z</published>
    <arxiv:doi>10.1234/preprint</arxiv:doi>
  </entry>
</feed>"""


def crossref(**fields) -> bytes:
    return json.dumps({"message": {**CROSSREF, **fields}}).encode()


class CitationTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.allowed = self.root / "project"
        self.allowed.mkdir()
        self.target = self.allowed / "references.bib"
        self.read_only = self.allowed / "readonly"
        self.read_only.mkdir()
        self.enterContext(patch("security.get_allowed_dirs", return_value=[self.allowed]))
        self.enterContext(patch("config.get_read_only_dirs", return_value=[self.read_only]))
        self.fetch = self.enterContext(patch("tools.citations._fetch_metadata", new_callable=AsyncMock))
        self.fetch.return_value = crossref()

    async def test_doi_normalizes_metadata_and_escapes_text_only(self) -> None:
        for value in (DOI, f" doi:{DOI} ", f"https://doi.org/{DOI}"):
            with self.subTest(identifier=value):
                result = await fetch_citation(value)
                url, accept = self.fetch.await_args.args
                self.assertTrue(url.lower().endswith("/works/10.1234%2fresearch_x"))
                self.assertEqual(accept, "application/json")
                metadata = result["metadata"]
                self.assertEqual(metadata["title"], "Research & practice: 50% of A_B")
                self.assertEqual(metadata["venue"], "Data & Methods")
                self.assertEqual(metadata["year"], "2024")
                self.assertEqual(metadata["entry_type"], "article")
                self.assertEqual(metadata["volume"], "14")
                self.assertEqual(metadata["issue"], "2")
                self.assertEqual(len(metadata["authors"]), 2)
                self.assertIn("García", metadata["authors"][0])
                self.assertEqual(metadata["doi"], DOI)
                self.assertRegex(result["cite_key"], r"^[A-Za-z0-9]+$")
                self.assertIn("2024", result["cite_key"])
                self.assertTrue(result["bibtex"].startswith("@article{" + result["cite_key"] + ","))
                self.assertIn(r"Research \& practice: 50\% of A\_B", result["bibtex"])
                self.assertIn(r"Data \& Methods", result["bibtex"])
                self.assertIn(DOI, result["bibtex"])
        self.assertFalse(self.target.exists())

    async def test_crossref_entry_types(self) -> None:
        for kind, entry in (
            ("proceedings-article", "inproceedings"), ("book", "book"),
            ("book-chapter", "incollection"), ("other", "misc"),
        ):
            with self.subTest(kind=kind):
                self.fetch.return_value = crossref(type=kind)
                result = await fetch_citation(DOI, bib_key="Source24")
                self.assertEqual(result["metadata"]["entry_type"], entry)
                self.assertTrue(result["bibtex"].startswith(f"@{entry}{{Source24,"))

    async def test_arxiv_atom_and_legacy_identifier(self) -> None:
        for value, expected_id in (
            (" arXiv:" + ARXIV, ARXIV), ("https://arxiv.org/abs/" + ARXIV, ARXIV),
            ("hep-th/9901001v3", "hep-th/9901001v3"),
        ):
            with self.subTest(identifier=value):
                self.fetch.return_value = ATOM.replace(ARXIV.encode(), expected_id.encode())
                result = await fetch_citation(value, bib_key="Morgan2024")
                url = self.fetch.await_args.args[0]
                self.assertEqual(parse_qs(urlsplit(url).query), {"id_list": [expected_id]})
                metadata = result["metadata"]
                self.assertEqual(metadata["arxiv_id"], expected_id)
                self.assertEqual(metadata["authors"], ["Lin Morgan", "Ravi Patel"])
                self.assertEqual(metadata["year"], "2024")
                self.assertEqual(metadata["title"], "Notes & examples")
                self.assertEqual(result["cite_key"], "Morgan2024")
                self.assertIn(r"Notes \& examples", result["bibtex"])
                self.assertIn(expected_id, result["bibtex"])

    async def test_rejects_doctype_entities_and_empty_feed(self) -> None:
        for data in (
            b'<!DOCTYPE feed [<!ENTITY x SYSTEM "file:///blocked">]><feed>&x;</feed>',
            ATOM.replace(b"<feed ", b"<!DOCTYPE feed><feed "),
            b'<feed xmlns="http://www.w3.org/2005/Atom"/>',
            b"<feed>",
        ):
            with self.subTest(data=data):
                self.fetch.return_value = data
                with self.assertRaises(ValueError):
                    await fetch_citation(ARXIV, append_to_bib=str(self.target), confirm=True)
        self.assertFalse(self.target.exists())

    async def test_mismatched_publications_cannot_be_written(self) -> None:
        for identifier, response in (
            (DOI, crossref(DOI="10.1234/another")),
            (ARXIV, ATOM.replace(ARXIV.encode(), b"2401.12346v1")),
        ):
            with self.subTest(identifier=identifier), self.assertRaises(ValueError):
                self.fetch.return_value = response
                await fetch_citation(identifier, append_to_bib=str(self.target), confirm=True)
            self.assertFalse(self.target.exists())

    async def test_invalid_requests_fail_before_http(self) -> None:
        for value in ("", "   ", "not a paper", "10.12/short", "doi:10.1234/has spaces",
                      "https://source.invalid/abs/2401.12345", "arXiv:2401.12345vX"):
            with self.subTest(identifier=value), self.assertRaises(ValueError):
                await fetch_citation(value)
        for key in ("", "has space", "unsafe,", "x}\n@article{y", r"\input{file}"):
            with self.subTest(key=key), self.assertRaises(ValueError):
                await fetch_citation(DOI, bib_key=key)
        for timeout in (0, -1, 60, True):
            with self.subTest(timeout=timeout), self.assertRaises(ValueError):
                await fetch_citation(DOI, timeout_seconds=timeout)
        self.fetch.assert_not_awaited()

    async def test_preview_create_and_atomic_append(self) -> None:
        target = str(self.target)
        preview = await fetch_citation(DOI, append_to_bib=target, bib_key="First")
        self.assertFalse(preview["confirmed"])
        self.assertFalse(preview["written"])
        self.assertFalse(preview["duplicate_found"])
        self.assertEqual(preview["target_bib_path"], target)
        self.assertFalse(self.target.exists())
        saved = await fetch_citation(DOI, append_to_bib=target, bib_key="First", confirm=True)
        self.assertTrue(saved["confirmed"])
        self.assertTrue(saved["written"])
        self.assertEqual(self.target.read_text(encoding="utf-8").strip(), preview["bibtex"].strip())

        original = b"\xef\xbb\xbf% bibliography\r\n@book{Earlier, title={First}}"
        self.target.write_bytes(original)
        with patch("os.replace", side_effect=OSError("replace failed")) as replace:
            with self.assertRaises(OSError):
                await fetch_citation(DOI, append_to_bib=target, confirm=True)
            replace.assert_called_once()
        self.assertEqual(self.target.read_bytes(), original)
        written = await fetch_citation(DOI, append_to_bib=target, confirm=True)
        self.assertTrue(self.target.read_bytes().startswith(original))
        self.assertTrue(self.target.read_text(encoding="utf-8").rstrip().endswith(written["bibtex"].strip()))
        self.assertEqual(set(self.allowed.iterdir()), {self.target, self.read_only})

    async def test_concurrent_confirmations_append_only_once(self) -> None:
        results = await asyncio.gather(*(
            fetch_citation(DOI, append_to_bib=str(self.target), confirm=True) for _ in range(2)
        ), return_exceptions=True)
        self.assertEqual(sum(isinstance(result, ValueError) for result in results), 1)
        saved, = [result for result in results if isinstance(result, dict)]
        self.assertEqual(self.target.read_text(encoding="utf-8").strip(), saved["bibtex"])

    async def test_duplicate_key_and_doi_are_case_insensitive(self) -> None:
        for entry in ('@book{Paper24, title={Book}}', '@article{Other, DOI = "10.1234/RESEARCH_X"}'):
            with self.subTest(entry=entry):
                self.target.write_text(entry, encoding="utf-8")
                options = {"bib_key": "paper24", "append_to_bib": str(self.target)}
                preview = await fetch_citation(DOI, **options)
                self.assertTrue(preview["duplicate_found"])
                self.assertFalse(preview["written"])
                with self.assertRaises(ValueError):
                    await fetch_citation(DOI, confirm=True, **options)
                self.assertEqual(self.target.read_text(encoding="utf-8"), entry)

    async def test_disallowed_targets_rejected_in_preview_and_confirm(self) -> None:
        for path, error in (
            (self.root / "outside.bib", PermissionError),
            (self.read_only / "locked.bib", PermissionError),
            (self.allowed / ".git" / "data.bib", PermissionError),
            (self.allowed / ".env" / "data.bib", PermissionError),
            (self.allowed / "paper.tex", ValueError),
        ):
            for confirm in (False, True):
                with self.subTest(target=path.name, confirm=confirm), self.assertRaises(error):
                    await fetch_citation(DOI, append_to_bib=str(path), confirm=confirm)
                self.assertFalse(path.exists())


class CitationTransportTests(unittest.IsolatedAsyncioTestCase):
    async def test_metadata_uses_json_and_user_agent_on_validated_https_connection(self) -> None:
        reader = asyncio.StreamReader()
        reader.feed_data(b"HTTP/1.1 200 OK\r\nContent-Type: application/json\r\nConnection: close\r\n\r\n")
        reader.feed_data(crossref())
        reader.feed_eof()
        writer = Mock()
        writer.drain = AsyncMock()
        records = [(0, 0, 0, "", ("11.12.13.14", 443))]
        with (
            patch.object(asyncio.get_running_loop(), "getaddrinfo", return_value=records),
            patch("asyncio.open_connection", return_value=(reader, writer)) as connect,
        ):
            result = await fetch_citation(DOI)
        self.assertEqual(result["metadata"]["doi"], DOI)
        self.assertEqual(connect.await_args.args, ("11.12.13.14", 443))
        self.assertIsNotNone(connect.await_args.kwargs["ssl"])
        request = b"".join(call.args[0] for call in writer.write.call_args_list).lower()
        self.assertIn(b"accept: application/json\r\n", request)
        self.assertIn(b"user-agent: ", request)
        writer.close.assert_called_once()

    async def test_private_dns_answer_blocked_before_connection(self) -> None:
        loop = asyncio.get_running_loop()
        records = [(0, 0, 0, "", ("127.0.0.1", 443))]
        with (
            patch.object(loop, "getaddrinfo", return_value=records) as dns,
            patch("asyncio.open_connection", new_callable=AsyncMock) as connect,
        ):
            with self.assertRaises(PermissionError):
                await fetch_citation(DOI)
            dns.assert_awaited_once()
            connect.assert_not_awaited()


if __name__ == "__main__":
    unittest.main()
