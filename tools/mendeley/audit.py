"""Read-only comparison of Word references and a Mendeley library snapshot."""

import re
import unicodedata
from collections import defaultdict

from tools.citations import _DOI_PREFIX
from tools.shared.safe_io import checked_path

_PLACEHOLDER = re.compile(r"\[CITE:\s*([^\[\]]+)\]", re.IGNORECASE)
_LEGACY = re.compile(r"^\s*ADDIN\s+CSL_CITATION\b", re.IGNORECASE)


def _normalize_doi(value: str | None) -> str:
    return _DOI_PREFIX.sub("", (value or "").strip()).casefold()


def _normalize_title(value: str) -> str:
    return "".join(c for c in unicodedata.normalize("NFKC", value).casefold() if c.isalnum())


def read_markers(file_path: str) -> dict:
    """Scan paragraphs in document order, including table cells, without creating new parts."""
    path = checked_path(file_path)
    if path.suffix.casefold() != ".docx":
        raise ValueError("Expected a .docx file.")
    try:
        from docx.oxml.ns import qn
        from tools.word.docx import _field_instructions, _field_stories, _open_document
    except ModuleNotFoundError as exc:
        if exc.name != "docx" and not (exc.name or "").startswith("docx."):
            raise
        raise RuntimeError("DOCX audit needs python-docx. Run python -m pip install -r requirements-word.txt.") from exc

    document, _ = _open_document(path)
    modern = legacy = 0
    placeholders = []
    paragraphs = 0
    for root in _field_stories(document):
        for properties in root.iter(qn("w:sdtPr")):
            tag = properties.find(qn("w:tag"))
            if tag is not None and tag.get(qn("w:val"), "").startswith("MENDELEY_CITATION_v3"):
                modern += 1
        legacy += sum(bool(_LEGACY.match(code)) for code in _field_instructions(root))
        for paragraph in root.iter(qn("w:p")):
            # Markers can span runs, hyperlinks and inline controls.
            text = "".join(node.text or "" for node in paragraph.iter(qn("w:t")))
            for match in _PLACEHOLDER.finditer(text):
                if match[1].strip():
                    placeholders.append({"paragraph_index": paragraphs, "marker": match[0]})
            paragraphs += 1
    return {
        "placeholders": placeholders,
        "mendeley_v3_citations_count": modern,
        "legacy_csl_fields_count": legacy,
        "has_mixed_citation_formats": bool(modern and legacy),
    }


def audit_docx(markers: dict, documents: list[dict]) -> dict:
    """Match only unique references. Ambiguous markers remain available for manual review."""
    by_doi = defaultdict(list)
    by_title = defaultdict(list)
    by_author_year = defaultdict(list)
    incomplete = []
    for doc in documents:
        doi = _normalize_doi(doc.get("doi"))
        if doi:
            by_doi[doi].append(doc)
        if doc.get("title"):
            by_title[_normalize_title(doc["title"])].append(doc)
        if doc["authors"] and doc["year"]:
            surname = doc["authors"][0].split()[-1]
            by_author_year[_normalize_title(surname + str(doc["year"]))].append(doc)
        missing = doc["incomplete_fields"]
        if missing:
            incomplete.append({"document_id": doc["id"], "title": doc["title"], "missing_fields": missing})

    matched = []
    unmatched = []
    for marker in markers["placeholders"]:
        value = _PLACEHOLDER.fullmatch(marker["marker"])[1].strip()
        doi = _normalize_doi(value)
        title = _normalize_title(value)
        candidates = by_doi.get(doi) or by_title.get(title) or by_author_year.get(title)
        if not candidates and len(title) >= 4 and not doi.startswith("10."):
            # A short title fragment may refer to multiple publications.
            candidates = []
            for key, group in by_title.items():
                if title in key:
                    candidates.extend(group)
                    if len(candidates) > 1:
                        break
        if candidates and len(candidates) == 1:
            doc = candidates[0]
            matched.append({**marker, "document_id": doc["id"], "title": doc["title"]})
        else:
            unmatched.append({**marker, "reason": "ambiguous" if candidates else "not_found"})

    return {
        **{name: value for name, value in markers.items() if name != "placeholders"},
        "cite_placeholders_total": len(markers["placeholders"]),
        "matched_placeholders": matched, "unmatched_placeholders": unmatched,
        "library_incomplete_metadata": incomplete,
        "library_duplicate_dois": [
            {"doi": doi, "document_ids": [doc["id"] for doc in group]}
            for doi, group in by_doi.items() if len(group) > 1
        ],
    }
