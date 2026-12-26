"""Path checks and BibTeX parsing shared by citation lookup and LaTeX audits."""

import re
from dataclasses import dataclass
from pathlib import Path

from config import MAX_READ_BYTES
from security import normalize_newlines
from tools.shared.safe_io import checked_path

_ENTRY = re.compile(r"%[^\r\n]*|@([\w-]+)\s*([({])")


@dataclass
class BibEntry:
    key: str
    line: int
    fields: dict[str, str]


def bib_path(value: str, *, writable: bool = False) -> Path:
    path = checked_path(value, writable=writable)
    if path.suffix.casefold() != ".bib":
        raise ValueError("Expected a .bib file.")
    if path.exists() and not path.is_file():
        raise IsADirectoryError(str(path))
    return path


def read_bib(path: Path) -> str:
    # Keep the BOM and original line endings intact for atomic appends.
    with path.open("rb") as stream:
        data = stream.read(MAX_READ_BYTES + 1)
    if len(data) > MAX_READ_BYTES:
        raise ValueError(f"Bibliography exceeds the {MAX_READ_BYTES}-byte read limit.")
    return data.decode("utf-8")


def _entry_parts(text: str, start: int, closing: str, *, comment: bool) -> tuple[list[str], int]:
    """Split only on top-level commas, preserving nested titles and quoted text."""
    parts = []
    fragments = []
    depth = 0
    quoted = False
    # A comment body is arbitrary prose. Only its matching delimiters matter.
    opening = "(" if comment and closing == ")" else "{"
    nested_close = ")" if opening == "(" else "}"
    pos = start
    while pos < len(text):
        char = text[pos]
        if char == "\\":
            pos += 2
            continue
        if char == opening:
            depth += 1
        elif depth and char == nested_close:
            depth -= 1
        elif comment:
            if char == closing:
                return [], pos + 1
        elif depth == 0:
            if char == '"':
                quoted = not quoted
            elif not quoted and char == "%":
                fragments.append(text[start:pos])
                pos = text.find("\n", pos)
                if pos < 0:
                    break
                start = pos
            elif not quoted and char in (",", closing):
                fragments.append(text[start:pos])
                parts.append("".join(fragments).strip())
                if char == closing:
                    return parts, pos + 1
                fragments.clear()
                start = pos + 1
        pos += 1
    raise ValueError("Unterminated BibTeX entry.")


def parse_bibtex(text: str) -> list[BibEntry]:
    """Read keys with original spelling and fields with case-insensitive names."""
    text = normalize_newlines(text)
    entries = []
    offset = 0
    line = 1
    while match := _ENTRY.search(text, offset):
        line += text.count("\n", offset, match.start())
        offset = match.end()
        if match[1] is None:  # A comment outside an entry.
            continue
        closing = "}" if match[2] == "{" else ")"
        kind = match[1].casefold()
        parts, end = _entry_parts(text, offset, closing, comment=kind == "comment")
        if kind not in {"string", "preamble", "comment"} and parts[0]:
            fields = {}
            for part in parts[1:]:
                name, separator, value = part.partition("=")
                if separator:
                    value = value.strip()
                    if (value.startswith("{") and value.endswith("}")) or (
                        value.startswith('"') and value.endswith('"')
                    ):
                        value = value[1:-1].strip()
                    fields[name.strip().casefold()] = value
            entries.append(BibEntry(parts[0], line, fields))
        line += text.count("\n", match.start(), end)
        offset = end
    return entries
