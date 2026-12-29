"""Look up public research identifiers and optionally append one BibTeX entry."""

import asyncio
import html
import json
import re
import threading
import unicodedata
import xml.etree.ElementTree as ET
from pathlib import Path
from typing import Any
from urllib.parse import quote, unquote

from fastmcp import FastMCP

from config import MAX_READ_BYTES
from tools.shared.bibtex import bib_path, parse_bibtex, read_bib
from tools.shared.safe_io import atomic_output
from tools.web.fetch import fetch_metadata as _fetch_metadata

_DOI_PREFIX = re.compile(r"^(?:doi:\s*|https?://(?:dx\.)?doi\.org/)", re.I)
_ARXIV_PREFIX = re.compile(r"^(?:arxiv:\s*|https?://arxiv\.org/abs/)", re.I)
_DOI = re.compile(r"10\.[0-9]{4,9}/[^\s\\{}]+")
_ARXIV = re.compile(
    r"(?:[0-9]{2}(?:0[1-9]|1[0-2])\.[0-9]{4,5}|"
    r"[a-zA-Z][a-zA-Z.-]*/[0-9]{2}(?:0[1-9]|1[0-2])[0-9]{3})(?:v[1-9][0-9]*)?"
)
_KEY = re.compile(r"[a-zA-Z0-9][a-zA-Z0-9_.:+-]{0,127}")
_ENTRY_TYPES = {
    "journal-article": "article", "proceedings-article": "inproceedings",
    "book": "book", "monograph": "book", "edited-book": "book",
    "book-chapter": "incollection", "book-section": "incollection", "reference-entry": "incollection",
}
_APPEND_LOCK = threading.Lock()


def _identifier(value: str) -> tuple[str, str]:
    if not isinstance(value, str) or len(value) > 2048:
        raise ValueError("Expected a DOI or arXiv ID of at most 2048 characters.")
    value = value.strip()
    doi = _DOI_PREFIX.sub("", value)
    if value.lower().startswith(("https://", "http://")):
        doi = unquote(doi)
    if _DOI.fullmatch(doi) and doi.isprintable():
        return "doi", doi
    arxiv = _ARXIV_PREFIX.sub("", value)
    if _ARXIV.fullmatch(arxiv):
        return "arxiv", arxiv
    raise ValueError("Invalid identifier. Expected a DOI or an arXiv ID.")


def _clean(value: Any) -> str:
    if isinstance(value, list):
        value = value[0] if value else ""
    if not isinstance(value, (str, int)):
        return ""
    return " ".join(html.unescape(str(value)).split())


def _crossref_year(work: dict) -> str:
    for name in ("published-print", "published-online", "published", "issued", "created"):
        date = work.get(name)
        if isinstance(date, dict):
            parts = date.get("date-parts")
            if isinstance(parts, list) and parts and isinstance(parts[0], list) and parts[0]:
                year = str(parts[0][0])
                if re.fullmatch(r"[0-9]{4}", year):
                    return year
    return ""


def _crossref(body: bytes, doi: str) -> tuple[dict, str, str]:
    try:
        payload = json.loads(body)
    except (ValueError, RecursionError) as exc:
        raise ValueError("Invalid Crossref JSON response.") from exc
    work = payload.get("message") if isinstance(payload, dict) else None
    if not isinstance(work, dict) or not _clean(work.get("title")):
        raise ValueError("Crossref returned no publication title.")
    if work.get("DOI") and _clean(work["DOI"]).casefold() != doi.casefold():
        raise ValueError("Crossref returned a different DOI.")

    role = "author" if work.get("author") else "editor"
    names = []
    surname = ""
    people = work.get(role) or []
    if not isinstance(people, list):
        raise ValueError("Invalid Crossref contributor list.")
    for person in people:
        if not isinstance(person, dict):
            continue
        family = _clean(person.get("family"))
        name = " ".join(filter(None, (_clean(person.get("given")), family))) or _clean(person.get("name"))
        if name:
            names.append(name)
            if not surname:
                surname = family or name.split()[-1]
    url = _clean(work.get("URL"))
    if not url.startswith(("https://", "http://")) or re.search(r"[\\{}\s]", url):
        url = "https://doi.org/" + doi
    return {
        "title": _clean(work["title"]), "authors": names, "year": _crossref_year(work),
        "venue": _clean(work.get("container-title")), "volume": _clean(work.get("volume")),
        "issue": _clean(work.get("issue")), "pages": _clean(work.get("page")),
        "doi": doi, "arxiv_id": "", "url": url,
        "entry_type": _ENTRY_TYPES.get(_clean(work.get("type")), "misc"),
    }, surname, role


def _arxiv(body: bytes, arxiv_id: str) -> tuple[dict, str, str]:
    try:
        xml = body.decode("utf-8-sig")
        if "\x00" in xml or re.search(r"<!\s*(?:DOCTYPE|ENTITY)\b", xml, re.I):
            raise ValueError("DOCTYPE and entity declarations are forbidden in arXiv XML.")
        root = ET.fromstring(xml)
    except (UnicodeDecodeError, ET.ParseError) as exc:
        raise ValueError("Invalid arXiv Atom XML.") from exc
    entry = root.find("{*}entry")
    if entry is None:
        raise ValueError("No matching arXiv entry.")
    # A lookup without an explicit version can return the latest version.
    entry_id = _ARXIV_PREFIX.sub("", _clean(entry.findtext("{*}id")))
    if entry_id and entry_id != arxiv_id and re.sub(r"v[0-9]+$", "", entry_id) != arxiv_id:
        raise ValueError("arXiv returned a different identifier.")
    title = _clean(entry.findtext("{*}title"))
    if not title or title.casefold() == "error":
        raise ValueError("No matching arXiv title.")
    authors = (_clean(node.text) for node in entry.findall("{*}author/{*}name"))
    names = [name for name in authors if name]
    published = _clean(entry.findtext("{*}published"))
    doi = _clean(entry.findtext("{*}doi"))
    if doi and not _DOI.fullmatch(doi):
        raise ValueError("Invalid DOI in arXiv metadata.")
    return {
        "title": title, "authors": names, "year": published[:4] if published[:4].isdigit() else "",
        "venue": _clean(entry.findtext("{*}journal_ref")) or "arXiv",
        "volume": "", "issue": "", "pages": "", "doi": doi,
        "arxiv_id": arxiv_id, "url": "https://arxiv.org/abs/" + arxiv_id, "entry_type": "misc",
    }, names[0].split()[-1] if names else "", "author"


def _ascii_words(text: str) -> list[str]:
    ascii_text = unicodedata.normalize("NFKD", text).encode("ascii", "ignore").decode()
    return re.findall("[a-zA-Z0-9]+", ascii_text)


def _auto_key(metadata: dict, surname: str) -> str:
    words = _ascii_words(metadata["title"])
    first = next((word for word in words if word.lower() not in {"a", "an", "the", "of", "on", "in", "and"}), "")
    author = "".join(_ascii_words(surname)) or "Anon"
    return author[:48] + metadata["year"] + (first or "Work")[:48]


_ESCAPES = str.maketrans({
    **{char: "\\" + char for char in "&%$#_{}"},
    "\\": r"\textbackslash{}", "~": r"\textasciitilde{}", "^": r"\textasciicircum{}",
})


def _bibtex(metadata: dict, key: str, role: str) -> str:
    kind = metadata["entry_type"]
    venue_field = {
        "article": "journal", "inproceedings": "booktitle", "incollection": "booktitle",
    }.get(kind, "howpublished")
    fields = {
        role: " and ".join(metadata["authors"]),
        "title": metadata["title"], "year": metadata["year"], venue_field: metadata["venue"],
        "volume": metadata["volume"], "number": metadata["issue"], "pages": metadata["pages"],
        "doi": metadata["doi"], "url": metadata["url"],
    }
    if metadata["arxiv_id"]:
        fields.update(eprint=metadata["arxiv_id"], archivePrefix="arXiv")
    lines = []
    for field, value in fields.items():
        if value:
            text = value if field in {"doi", "url"} else value.translate(_ESCAPES)
            lines.append(f"  {field} = {{{text}}}")
    return f"@{kind}{{{key},\n" + ",\n".join(lines) + "\n}"


def _update_bib(target: Path, key: str, metadata: dict, bibtex: str, confirm: bool) -> dict:
    # Serialize local read-check-replace cycles, including simultaneous confirmations.
    with _APPEND_LOCK:
        if bib_path(str(target), writable=True) != target:
            raise PermissionError("Target path changed during citation lookup.")
        exists = target.exists()
        original = read_bib(target) if exists else ""
        doi = metadata["doi"].casefold()
        duplicate = False
        for entry in parse_bibtex(original):
            existing = _DOI_PREFIX.sub("", entry.fields.get("doi", "").strip()).casefold()
            if entry.key.casefold() == key.casefold() or (doi and existing == doi):
                duplicate = True
                break
        if confirm and duplicate:
            raise ValueError("Duplicate citation key or DOI in the target bibliography.")
        if confirm:
            newline = "\r\n" if "\r\n" in original else "\n"
            separator = "" if not original or original.endswith(("\n", "\r")) else newline
            data = (original + separator + bibtex.replace("\n", newline) + newline).encode("utf-8")
            if len(data) > MAX_READ_BYTES:
                raise ValueError("Appending this citation would exceed the bibliography size limit.")
            with atomic_output(target, overwrite=exists) as temporary:
                temporary.write_bytes(data)
        return {
            "confirmed": confirm, "written": confirm, "duplicate_found": duplicate,
            "target_bib_path": str(target),
        }


async def fetch_citation(
    identifier: str,
    bib_key: str | None = None,
    append_to_bib: str | None = None,
    confirm: bool = False,
    timeout_seconds: int = 20,
) -> dict[str, Any]:
    """Look up a DOI or arXiv ID and generate BibTeX. Preview append_to_bib first, then repeat with confirm=true."""
    source, value = _identifier(identifier)
    if bib_key is not None and (not isinstance(bib_key, str) or not _KEY.fullmatch(bib_key)):
        raise ValueError(
            "Invalid bib_key. Start with a letter or digit and use only ASCII letters, digits or ._:+- (max 128)."
        )
    if type(confirm) is not bool:
        raise ValueError("confirm must be a boolean.")
    if type(timeout_seconds) is not int or not 1 <= timeout_seconds < 60:
        raise ValueError("timeout_seconds must be between 1 and 59.")
    target = bib_path(append_to_bib, writable=True) if append_to_bib is not None else None
    encoded = quote(value, safe="")
    async with asyncio.timeout(timeout_seconds):
        if source == "doi":
            body = await _fetch_metadata(f"https://api.crossref.org/works/{encoded}", "application/json")
            metadata, surname, role = _crossref(body, value)
        else:
            body = await _fetch_metadata(f"https://export.arxiv.org/api/query?id_list={encoded}", "application/atom+xml")
            metadata, surname, role = _arxiv(body, value)
    key = bib_key or _auto_key(metadata, surname)
    bibtex = _bibtex(metadata, key, role)
    result = {"metadata": metadata, "cite_key": key, "bibtex": bibtex}
    if target is not None:
        result.update(await asyncio.to_thread(_update_bib, target, key, metadata, bibtex, confirm))
    return result


def register_citation_tools(mcp: FastMCP) -> None:
    from tools.shared.annotations import WRITE_EXTERNAL

    mcp.tool(description=fetch_citation.__doc__, annotations=WRITE_EXTERNAL)(fetch_citation)
