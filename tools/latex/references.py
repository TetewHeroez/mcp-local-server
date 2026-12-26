"""Read-only citation checks for TeX sources and BibTeX databases."""

import re
from collections import defaultdict, deque
from collections.abc import Iterator
from pathlib import Path
from typing import Any

from security import read_text_file
from tools.shared.bibtex import bib_path, parse_bibtex, read_bib
from tools.shared.safe_io import checked_path

_MAX_FILES = 200
_MAX_BYTES = 10 * 1024 * 1024
_INPUTS = {"input", "include", "subfile"}
_BIB_COMMANDS = {"bibliography", "addbibresource"}
_CITATIONS = {
    "cite", "citep", "citet", "citealp", "citealt", "citeauthor", "citeyear",
    "autocite", "textcite", "parencite", "footcite", "fullcite", "nocite",
}
_CONTROL = re.compile(r"\\([a-zA-Z]+|.)")
_ARGUMENT = re.compile(r"\*?\s*(?:\[(?:\\.|[^\]\\{}]|\{[^{}]*\})*\]\s*){0,2}\{([^{}]*)\}")
_COMMENT = re.compile(r"\\[^\n]|%[^\n]*")


def _commands(text: str) -> Iterator[tuple[str, str, int]]:
    # Consume escaped pairs before checking for %, retaining source line numbers.
    text = _COMMENT.sub(lambda m: "" if m[0][0] == "%" else m[0], text)
    line = 1
    previous = 0
    for match in _CONTROL.finditer(text):
        command = match[1]
        if command not in _CITATIONS and command not in _INPUTS and command not in _BIB_COMMANDS:
            continue
        argument = _ARGUMENT.match(text, match.end())
        if argument:
            line += text.count("\n", previous, match.start())
            previous = match.start()
            for item in argument[1].split(","):
                if item.strip():
                    yield command, item.strip(), line


def _reference_path(value: str, directory: Path, suffix: str, *, root: Path | None = None) -> Path:
    # Only auto-detected paths get an implicit extension and project-root fallback.
    if root is not None and not value.lower().endswith(suffix):
        value += suffix
    name = Path(value)
    # Resolve leading parent references before Windows path-component checks.
    while name.parts and name.parts[0] == "..":
        directory = directory.parent
        name = Path(*name.parts[1:])
    bases = (directory,) if root is None or name.is_absolute() or directory == root else (directory, root)
    for base in bases:
        candidate = base / name
        path = checked_path(candidate) if suffix == ".tex" else bib_path(str(candidate))
        if path.is_file():
            return path
    raise FileNotFoundError(value)


def check_bib_refs(
    tex_path: str,
    bib_paths: list[str] | None = None,
    follow_inputs: bool = True,
    max_depth: int = 5,
) -> dict[str, Any]:
    """Audit citations and BibTeX entries without compiling or writing files.

    Follow input, include and subfile commands up to max_depth (0-20). Supply
    bib_paths to override bibliography declarations in the source documents.
    """
    if type(follow_inputs) is not bool:
        raise ValueError("follow_inputs must be a boolean.")
    if type(max_depth) is not int or not 0 <= max_depth <= 20:
        raise ValueError("max_depth must be an integer between 0 and 20.")
    if bib_paths is not None and (
        not isinstance(bib_paths, list) or any(not isinstance(p, str) or not p.strip() for p in bib_paths)
    ):
        raise ValueError("bib_paths must be a list of non-empty paths.")

    main = checked_path(tex_path)
    if main.suffix.lower() != ".tex":
        raise ValueError("Expected a .tex file.")
    if not main.is_file():
        raise FileNotFoundError(f"TeX file not found: {main}")
    pending = deque([(main, 0)])
    tex_files = {}
    bib_files = {}
    size = 0

    def add_file(group: dict[Path, None], path: Path) -> None:
        nonlocal size
        if path in group:
            return
        group[path] = None
        size += path.stat().st_size
        if len(tex_files) + len(bib_files) > _MAX_FILES or size > _MAX_BYTES:
            raise ValueError("Citation audit exceeds the 200-file or 10 MiB limit.")

    add_file(tex_files, main)
    for value in bib_paths or []:
        add_file(bib_files, _reference_path(value, main.parent, ".bib"))

    cited = defaultdict(list)
    entries = defaultdict(list)
    cited_names = {}
    entry_names = {}
    incomplete = []
    skipped = []
    has_star = False

    # Breadth-first traversal visits each file at its shortest depth, even in cycles.
    while pending:
        source, depth = pending.popleft()
        text, _ = read_text_file(source)
        for command, value, line in _commands(text):
            location = {"file": str(source), "line": line}
            if command in _CITATIONS:
                if command == "nocite" and value == "*":
                    has_star = True
                else:
                    key = value.casefold()
                    cited_names.setdefault(key, value)
                    cited[key].append(location)
                continue
            is_input = command in _INPUTS
            if (is_input and not follow_inputs) or (not is_input and bib_paths is not None):
                continue
            try:
                path = _reference_path(value, source.parent, ".tex" if is_input else ".bib", root=main.parent)
            except (OSError, ValueError, RuntimeError) as exc:
                skipped.append({**location, "path": value, "reason": type(exc).__name__})
                continue
            if not is_input:
                add_file(bib_files, path)
            elif path not in tex_files:
                if depth >= max_depth:
                    skipped.append({**location, "path": value, "reason": "max_depth"})
                else:
                    add_file(tex_files, path)
                    pending.append((path, depth + 1))

    for path in bib_files:
        for entry in parse_bibtex(read_bib(path)):
            key = entry.key.casefold()
            entry_names.setdefault(key, entry.key)
            location = {"file": str(path), "line": entry.line}
            entries[key].append(location)
            missing = [
                "/".join(group)
                for group in (("author", "editor"), ("title",), ("year", "date"))
                if not any(entry.fields.get(field, "").strip() for field in group)
            ]
            if missing:
                incomplete.append({"key": entry.key, **location, "missing_fields": missing})

    return {
        "tex_files_scanned": [str(path) for path in tex_files],
        "bib_files_scanned": [str(path) for path in bib_files],
        "total_cited_keys": len(cited),
        "total_bib_entries": sum(map(len, entries.values())),
        "has_nocite_star": has_star,
        "missing_in_bib": [
            {"key": cited_names[key], "locations": locations}
            for key, locations in cited.items() if key not in entries
        ],
        "unused_in_tex": [name for key, name in entry_names.items() if key not in cited],
        "duplicate_bib_keys": [
            {"key": entry_names[key], "locations": locations}
            for key, locations in entries.items() if len(locations) > 1
        ],
        "incomplete_entries": incomplete,
        "skipped_files": skipped,
        "warnings": [
            r"\nocite{*} includes all entries. unused_in_tex lists keys without explicit citations."
        ] if has_star else [],
    }
