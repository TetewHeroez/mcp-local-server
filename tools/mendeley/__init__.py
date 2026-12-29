"""Cloud library operations with previews, plus a read-only Mendeley Cite audit."""

import asyncio
import re
from contextlib import nullcontext
from typing import Any

from fastmcp import FastMCP

from tools.citations import _identifier, fetch_citation
from tools.mendeley.audit import _normalize_doi, _normalize_title, audit_docx, read_markers
from tools.mendeley.client import MendeleyClient, MendeleyError

# Recheck the current library inside the lock on confirmation, never from a stale preview.
_CREATE_LOCK = asyncio.Lock()
_CORE_FIELDS = ("title", "authors", "year", "source")
_DOCUMENT_FIELDS = ("title", "type", "authors", "year", "source", "volume", "issue", "pages", "abstract")
_CROSSREF_TYPES = {"book": "book", "incollection": "book_section", "inproceedings": "conference_proceedings"}


def _id(value: str) -> str:
    if not isinstance(value, str) or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_-]{0,127}", value):
        raise ValueError("Invalid folder or document ID.")
    return value


def _doi(value: str) -> str:
    kind, identifier = _identifier(value)
    if kind != "doi":
        raise ValueError("Expected a DOI.")
    return identifier.casefold()


def _names(people: list) -> list[str]:
    names = []
    for person in people:
        if isinstance(person, str):
            name = person.strip()
        elif isinstance(person, dict):
            name = " ".join(filter(None, (person.get("first_name"), person.get("last_name")))).strip()
        else:
            continue
        if name:
            names.append(name)
    return names


def _authors(names: list[str]) -> list[dict]:
    people = []
    for name in names:
        name = " ".join(name.split())
        if not name:
            raise ValueError("Author names cannot be blank.")
        if "," in name:
            last, first = name.split(",", 1)
        else:
            first, _, last = name.rpartition(" ")
        if not last.strip():
            raise ValueError("Each author needs a family name.")
        person = {"last_name": last.strip()}
        if first.strip():
            person["first_name"] = first.strip()
        people.append(person)
    return people


def _summary(doc: dict) -> dict:
    identifiers = doc.get("identifiers") or {}
    result = {
        "id": doc["id"], "title": doc.get("title") or "", "type": doc.get("type"),
        "authors": _names(doc.get("authors") or []), "year": doc.get("year"),
        "source": doc.get("source") or "", "volume": doc.get("volume"),
        "issue": doc.get("issue"), "pages": doc.get("pages"),
        "doi": _normalize_doi(identifiers.get("doi") or doc.get("doi")),
    }
    result["incomplete_fields"] = [field for field in _CORE_FIELDS if not str(result[field] or "").strip()]
    return result


async def _members(client: MendeleyClient, folder_id: str) -> set[str]:
    items = await client.pages(f"/folders/{_id(folder_id)}/documents")
    return {item["id"] for item in items}


async def _documents(client: MendeleyClient, folder_id: str | None = None) -> list[dict]:
    # Fetch metadata in bulk instead of making one request per document ID.
    members = await _members(client, folder_id) if folder_id is not None else None
    if members is not None and len(members) == 0:
        return []
    records = await client.pages("/documents", params={"view": "all"})
    return [doc for doc in records if members is None or doc["id"] in members]


async def mendeley_list_folders() -> dict[str, Any]:
    """List Mendeley folders and their complete parent paths."""
    rows = await MendeleyClient().pages("/folders", media="folder")
    by_id = {row["id"]: row for row in rows}
    folders = []
    for row in rows:
        names = []
        seen = set()
        current = row
        while current and current["id"] not in seen:
            seen.add(current["id"])
            names.append(current["name"])
            current = by_id.get(current.get("parent_id"))
        folders.append({
            "id": row["id"], "name": row["name"], "parent_id": row.get("parent_id"),
            "full_path": " / ".join(reversed(names)),
        })
    return {"folders": folders, "count": len(folders)}


async def mendeley_create_folder(name: str, parent_id: str | None = None, confirm: bool = False) -> dict[str, Any]:
    """Preview a folder under the specified parent. Repeat with confirm=true to create it once."""
    name = name.strip()
    if not name:
        raise ValueError("Folder name must be non-empty.")
    if type(confirm) is not bool:
        raise ValueError("confirm must be a boolean.")
    payload = {"name": name}
    if parent_id is not None:
        payload["parent_id"] = _id(parent_id)
    client = MendeleyClient()
    async with _CREATE_LOCK if confirm else nullcontext():
        rows = await client.pages("/folders", media="folder")
        if parent_id is not None and not any(row["id"] == parent_id for row in rows):
            raise ValueError("Parent folder does not exist.")
        existing = next((
            row for row in rows
            if row.get("parent_id") == parent_id and row["name"].strip().casefold() == name.casefold()
        ), None)
        created = confirm and existing is None
        result = existing
        if created:
            result = await client.request("POST", "/folders", media="folder", json=payload)
        folder = {**payload, "parent_id": parent_id, "id": result.get("id") if result else None}
        if existing:
            folder["name"] = existing["name"]
        return {"confirmed": confirm, "created": created, "duplicate_found": existing is not None, "folder": folder}


async def mendeley_search_library(
    query: str | None = None,
    folder_id: str | None = None,
    doi: str | None = None,
    author: str | None = None,
    year: int | None = None,
    include_annotations: bool = False,
    limit: int = 25,
) -> dict[str, Any]:
    """Search titles, abstracts and sources. Optionally fetch notes and highlights for the first 10 results."""
    if type(limit) is not int or not 1 <= limit <= 500:
        raise ValueError("limit must be between 1 and 500.")
    query = (query or "").strip().casefold()
    author = (author or "").strip().casefold()
    doi = _doi(doi) if doi else None
    client = MendeleyClient()
    documents = []
    total = 0
    for raw in await _documents(client, folder_id):
        if query and not any(
            query in (raw.get(field) or "").casefold() for field in ("title", "abstract", "source")
        ):
            continue
        doc = _summary(raw)
        if doi and doi != doc["doi"]:
            continue
        if author and not any(author in name.casefold() for name in doc["authors"]):
            continue
        if year is not None and str(year) != str(doc["year"]):
            continue
        total += 1
        if len(documents) < limit:
            documents.append(doc)
    if include_annotations:
        for doc in documents[:10]:
            notes = await client.pages("/annotations", params={"document_id": doc["id"]}, media="annotation")
            doc["annotations"] = [
                {key: note[key] for key in ("id", "type", "text", "positions", "color") if key in note}
                for note in notes
            ]
    return {"documents": documents, "count": len(documents), "total_matches": total}


def _fields(
    title: str | None, doc_type: str | None, authors: list[str] | None, year: int | None,
    source: str | None, volume: str | None, issue: str | None, pages: str | None,
    abstract: str | None,
) -> dict:
    result = {}
    for key, value in (
        ("title", title), ("type", doc_type), ("source", source), ("volume", volume),
        ("issue", issue), ("pages", pages), ("abstract", abstract),
    ):
        if value is not None:
            result[key] = value.strip()
    for key in ("title", "type"):
        if key in result and not result[key]:
            raise ValueError(f"{key} must not be blank.")
    if year is not None:
        if type(year) is not int or not 1 <= year <= 9999:
            raise ValueError("year must be an integer from 1 to 9999.")
        result["year"] = year
    if authors is not None:
        if not isinstance(authors, list) or not all(isinstance(item, str) for item in authors):
            raise ValueError("authors must be a list of names.")
        result["authors"] = _authors(authors)
    return result


async def _lookup(client: MendeleyClient, doi: str) -> tuple[dict, list[str]]:
    try:
        papers = await client.pages("/catalog", params={"doi": doi, "view": "all"})
    except MendeleyError as exc:
        if exc.status_code != 404:
            raise
        papers = []
    # A DOI lookup must never attribute a different work to the requested identifier.
    paper = next((
        row for row in papers
        if _normalize_doi((row.get("identifiers") or {}).get("doi") or row.get("doi")) in ("", doi)
    ), {})
    fields = {field: paper[field] for field in _DOCUMENT_FIELDS if str(paper.get(field) or "").strip()}
    if "authors" in fields and not _names(fields["authors"]):
        del fields["authors"]
    warnings = []
    if not all(fields.get(name) for name in _CORE_FIELDS):
        try:
            metadata = (await fetch_citation(doi))["metadata"]
        except (ValueError, OSError):
            warnings.append("Crossref lookup unavailable. Review the remaining metadata before confirming.")
        else:
            for field in ("title", "volume", "issue", "pages", "abstract"):
                if metadata.get(field):
                    fields.setdefault(field, metadata[field])
            if metadata.get("venue"):
                fields.setdefault("source", metadata["venue"])
            if metadata.get("authors"):
                fields.setdefault("authors", _authors(metadata["authors"]))
            if str(metadata.get("year") or "").isdigit():
                fields.setdefault("year", int(metadata["year"]))
            if metadata.get("entry_type") in _CROSSREF_TYPES:
                fields.setdefault("type", _CROSSREF_TYPES[metadata["entry_type"]])
    fields["identifiers"] = {"doi": doi}
    return fields, warnings


def _duplicate(documents: list[dict], payload: dict) -> str | None:
    doi = (payload.get("identifiers") or {}).get("doi")
    title = _normalize_title(payload.get("title") or "")
    year = payload.get("year")
    title_match = None
    for record in documents:
        existing = (record.get("identifiers") or {}).get("doi") or record.get("doi")
        if doi and doi == _normalize_doi(existing):
            return _id(record["id"])
        if (
            title and year and str(year) == str(record.get("year"))
            and title == _normalize_title(record.get("title") or "")
        ):
            title_match = _id(record["id"])
    return title_match


async def mendeley_add_document(
    doi: str | None = None,
    title: str | None = None,
    doc_type: str = "journal",
    authors: list[str] | None = None,
    year: int | None = None,
    source: str | None = None,
    volume: str | None = None,
    issue: str | None = None,
    pages: str | None = None,
    abstract: str | None = None,
    folder_id: str | None = None,
    confirm: bool = False,
) -> dict[str, Any]:
    """Preview a reference by DOI or title. Repeat with confirm=true to add it or link an existing paper.

    Authors are display names or 'Family, Given' strings. Manual metadata overrides provider fields.
    """
    if type(confirm) is not bool:
        raise ValueError("confirm must be a boolean.")
    if folder_id is not None:
        _id(folder_id)
    if not doi and not (title or "").strip():
        raise ValueError("Supply a DOI or title.")
    manual = _fields(title, doc_type, authors, year, source, volume, issue, pages, abstract)
    doi = _doi(doi) if doi else None
    client = MendeleyClient()
    payload, warnings = await _lookup(client, doi) if doi else ({}, [])
    # Keep a catalog book or conference paper when the caller left the default type.
    if doc_type == "journal" and payload.get("type"):
        manual.pop("type")
    payload.update(manual)
    async with _CREATE_LOCK if confirm else nullcontext():
        # Check against the full library even when assigning to a specific folder.
        existing = _duplicate(await _documents(client), payload)
        if not existing and not payload.get("title"):
            raise ValueError("No publication title found for this DOI. Supply title manually.")
        members = await _members(client, folder_id) if folder_id else set()
        assign = folder_id is not None and existing not in members
        create = existing is None
        document_id = existing
        if confirm and create:
            saved = await client.request("POST", "/documents", json=payload)
            if not saved or not saved.get("id"):
                raise MendeleyError("Missing document ID after creation. Check your library before retrying.")
            document_id = _id(saved["id"])
        if confirm and assign:
            try:
                await client.request("POST", f"/folders/{folder_id}/documents", json={"id": document_id})
            except MendeleyError as exc:
                if not create:
                    raise
                raise MendeleyError(
                    f"Document {document_id} created but folder assignment failed. "
                    f"Retry with the same metadata to link the existing document. {exc}", exc.status_code,
                ) from None
    return {
        "confirmed": confirm, "created": confirm and create, "added_to_folder": confirm and assign,
        "duplicate_found": existing is not None, "existing_document_id": existing,
        "document_id": document_id, "folder_id": folder_id, "payload": payload,
        "will_create": create, "will_add_to_folder": assign, "warnings": warnings,
    }


async def mendeley_update_document(
    document_id: str,
    title: str | None = None,
    doc_type: str | None = None,
    authors: list[str] | None = None,
    year: int | None = None,
    source: str | None = None,
    volume: str | None = None,
    issue: str | None = None,
    pages: str | None = None,
    doi: str | None = None,
    abstract: str | None = None,
    confirm: bool = False,
) -> dict[str, Any]:
    """Preview changed Mendeley metadata fields only, then repeat with confirm=true to apply the patch."""
    if type(confirm) is not bool:
        raise ValueError("confirm must be a boolean.")
    path = f"/documents/{_id(document_id)}"
    fields = _fields(title, doc_type, authors, year, source, volume, issue, pages, abstract)
    if doi is not None:
        doi = _doi(doi)
    client = MendeleyClient()
    current = await client.request("GET", path, params={"view": "all"})
    if not current:
        raise ValueError("Document not found.")
    identifiers = current.get("identifiers") or {}
    if doi is not None and _normalize_doi(identifiers.get("doi")) != doi:
        fields["identifiers"] = {**identifiers, "doi": doi}
    after = {key: value for key, value in fields.items() if current.get(key) != value}
    before = {key: current.get(key) for key in after}
    updated = confirm and bool(after)
    if updated:
        saved = await client.request("PATCH", path, json=after)
        current = {**current, **after, **(saved or {})}
    return {
        "confirmed": confirm, "updated": updated, "document_id": document_id,
        "before": before, "after": after, "document": {**_summary(current), "abstract": current.get("abstract")},
    }


async def mendeley_audit_docx(file_path: str, folder_id: str | None = None) -> dict[str, Any]:
    """Read a Word manuscript and compare [CITE: ...] markers with a library or folder. Never modify the file."""
    markers = await asyncio.to_thread(read_markers, file_path)
    documents = [_summary(doc) for doc in await _documents(MendeleyClient(), folder_id)]
    return await asyncio.to_thread(audit_docx, markers, documents)


def register_mendeley_tools(mcp: FastMCP) -> None:
    from tools.shared.annotations import (
        READ_ONLY_EXTERNAL,
        WRITE_DESTRUCTIVE_EXTERNAL,
        WRITE_EXTERNAL,
    )

    annotated_tools = (
        (mendeley_list_folders, READ_ONLY_EXTERNAL),
        (mendeley_create_folder, WRITE_EXTERNAL),
        (mendeley_search_library, READ_ONLY_EXTERNAL),
        (mendeley_add_document, WRITE_EXTERNAL),
        (mendeley_update_document, WRITE_DESTRUCTIVE_EXTERNAL),
        (mendeley_audit_docx, READ_ONLY_EXTERNAL),
    )
    for tool, annotations in annotated_tools:
        mcp.tool(description=tool.__doc__, annotations=annotations)(tool)
