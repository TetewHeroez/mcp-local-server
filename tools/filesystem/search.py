import fnmatch
import os
from pathlib import Path
from typing import Any

import regex
from fastmcp import FastMCP

from config import MAX_SEARCH_FILE_BYTES, SKIP_DIRS, get_allowed_dirs
from security import ensure_not_sensitive, read_text_file, resolve_safe_path
from tools.shared.safe_io import atomic_output, checked_path


def search_files(
    dir_path: str = "",
    name_pattern: str = "*",
    content_query: str = "",
    case_sensitive: bool = False,
    max_results: int = 50,
) -> list[dict[str, str | int]]:
    roots = (
        [resolve_safe_path(dir_path)]
        if dir_path.strip()
        else [resolve_safe_path(str(directory)) for directory in get_allowed_dirs()]
    )
    results: list[dict[str, str | int]] = []
    limit = max(1, min(max_results, 200))
    needle = content_query if case_sensitive else content_query.lower()
    pattern = name_pattern if case_sensitive else name_pattern.lower()

    for root in roots:
        if not root.exists() or not root.is_dir():
            continue
        for current_root, dirnames, filenames in os.walk(root):
            safe_dirnames: list[str] = []
            for dirname in dirnames:
                child = Path(current_root) / dirname
                try:
                    safe_child = resolve_safe_path(str(child))
                    ensure_not_sensitive(safe_child)
                except PermissionError:
                    continue
                if dirname.lower() not in SKIP_DIRS and safe_child.is_dir():
                    safe_dirnames.append(dirname)
            dirnames[:] = safe_dirnames
            for filename in sorted(filenames):
                file_path = Path(current_root) / filename
                try:
                    safe_file = resolve_safe_path(str(file_path))
                    ensure_not_sensitive(safe_file)
                except PermissionError:
                    continue
                candidate = filename if case_sensitive else filename.lower()
                if not fnmatch.fnmatch(candidate, pattern):
                    continue
                if not content_query:
                    results.append({"path": str(safe_file), "match_type": "filename"})
                    if len(results) >= limit:
                        return results
                    continue
                try:
                    if safe_file.stat().st_size > MAX_SEARCH_FILE_BYTES:
                        continue
                    text, _ = read_text_file(safe_file, MAX_SEARCH_FILE_BYTES)
                except (OSError, UnicodeDecodeError, ValueError):
                    continue
                for line_number, line in enumerate(text.splitlines(), start=1):
                    haystack = line if case_sensitive else line.lower()
                    if needle in haystack:
                        results.append({
                            "path": str(safe_file),
                            "line": line_number,
                            "text": line.strip()[:200],
                        })
                        if len(results) >= limit:
                            return results
    return results


def get_tree(
    dir_path: str = "",
    max_depth: int = 3,
    max_entries: int = 200,
) -> str:
    if not 1 <= max_depth <= 6:
        raise ValueError("max_depth must be between 1 and 6.")
    if not 1 <= max_entries <= 500:
        raise ValueError("max_entries must be between 1 and 500.")
    roots = (
        [resolve_safe_path(dir_path)]
        if dir_path.strip()
        else [resolve_safe_path(str(directory)) for directory in get_allowed_dirs()]
    )
    entry_count = 0
    lines: list[str] = []
    truncated = False

    def append_entries(directory: Path, prefix: str, depth: int) -> None:
        nonlocal entry_count, truncated
        entries: list[tuple[Path, Path]] = []
        for entry in directory.iterdir():
            try:
                safe_entry = resolve_safe_path(str(entry))
                ensure_not_sensitive(safe_entry)
            except PermissionError:
                continue
            if safe_entry.is_dir() and entry.name.lower() in SKIP_DIRS:
                continue
            entries.append((entry, safe_entry))
        entries.sort(key=lambda pair: (not pair[1].is_dir(), pair[0].name.lower()))
        for index, (entry, safe_entry) in enumerate(entries):
            if entry_count >= max_entries:
                lines.append(f"{prefix}└── ... (limit of {max_entries} entries reached)")
                truncated = True
                return
            entry_count += 1
            is_directory = safe_entry.is_dir()
            is_last = index == len(entries) - 1
            branch = "└── " if is_last else "├── "
            lines.append(f"{prefix}{branch}{entry.name}{'/' if is_directory else ''}")
            if is_directory and depth < max_depth:
                next_prefix = prefix + ("    " if is_last else "│   ")
                append_entries(safe_entry, next_prefix, depth + 1)
                if truncated:
                    return

    for root in roots:
        if not root.exists() or not root.is_dir():
            continue
        ensure_not_sensitive(root)
        lines.append(f"{root.name or str(root)}/")
        append_entries(root, "", 1)
        if truncated:
            break
    return "\n".join(lines)


def _replace_text(
    text: str, expression: regex.Pattern, replacement: str, is_regex: bool,
) -> tuple[str, int, int]:
    # Bound expansion even for zero-width matches and repeated capture groups.
    pieces = []
    start = size = count = first = 0
    for match in expression.finditer(text, timeout=1):
        if match.start() < start or match.end() < match.start():
            raise ValueError("Batch replacements require forward, non-overlapping matches.")
        if count == 0:
            first = match.start()
        value = match.expand(replacement) if is_regex else replacement
        size += match.start() - start + len(value)
        if size > MAX_SEARCH_FILE_BYTES or count >= 200_000:
            raise ValueError("Too many replacements or output too large.")
        pieces.extend((text[start:match.start()], value))
        start = match.end()
        count += 1
    pieces.append(text[start:])
    return "".join(pieces), count, first


def _line_preview(text: str, position: int) -> str:
    start = max(text.rfind("\n", 0, position) + 1, position - 80)
    return text[start:start + 200].partition("\n")[0].rstrip("\r")


def search_replace_batch(
    dir_path: str,
    pattern: str,
    replacement: str,
    file_glob: str = "*",
    is_regex: bool = False,
    case_sensitive: bool = True,
    max_files: int = 50,
    confirm: bool = False,
) -> dict[str, Any]:
    root = checked_path(dir_path, writable=True)
    if not root.is_dir():
        raise NotADirectoryError(str(root))
    if not pattern or not file_glob:
        raise ValueError("pattern and file_glob must not be empty.")
    if type(max_files) is not int or not 1 <= max_files <= 200:
        raise ValueError("max_files must be between 1 and 200.")
    if not all(isinstance(flag, bool) for flag in (confirm, is_regex, case_sensitive)):
        raise ValueError("confirm, is_regex and case_sensitive must be booleans.")
    try:
        expression = regex.compile(
            pattern if is_regex else regex.escape(pattern),
            0 if case_sensitive else regex.IGNORECASE,
        )
    except regex.error as exc:
        raise ValueError(f"Invalid regular expression: {exc}") from exc
    if expression.flags & regex.REVERSE:
        raise ValueError("Batch replacements require forward matching.")

    changes = []
    skipped = scanned = total = 0
    truncated = False
    for directory, dirs, files in os.walk(root):
        parent = Path(directory)
        for name in sorted(dirs):
            try:
                checked_path(parent / name, writable=True)
            except OSError:
                dirs.remove(name)
                skipped += 1
        dirs.sort()
        for name in sorted(files):
            path = parent / name
            relative = path.relative_to(root)
            if not relative.match(file_glob) and not (
                file_glob.startswith("**/") and relative.match(file_glob[3:])
            ):
                continue
            if scanned >= max_files:
                truncated = True
                break
            scanned += 1
            try:
                if checked_path(path, writable=True) != path or not path.is_file():
                    raise PermissionError("Unsafe target.")
                if path.stat().st_size > MAX_SEARCH_FILE_BYTES:
                    skipped += 1
                    continue
                with path.open("rb") as stream:
                    data = stream.read(MAX_SEARCH_FILE_BYTES + 1)
                if len(data) > MAX_SEARCH_FILE_BYTES or b"\0" in data:
                    skipped += 1
                    continue
                text = data.decode("utf-8")
            except (OSError, UnicodeDecodeError):
                skipped += 1
                continue
            updated, count, first = _replace_text(text, expression, replacement, is_regex)
            if not count:
                continue
            encoded = updated.encode("utf-8")
            if len(encoded) > MAX_SEARCH_FILE_BYTES:
                raise ValueError("Replacement would exceed the file size limit.")
            changes.append({
                "path": str(path),
                "matches": count,
                "before": _line_preview(text, first),
                "after": _line_preview(updated, first),
            })
            total += count
            if confirm and data != encoded:
                with atomic_output(path, overwrite=True) as temp:
                    temp.write_bytes(encoded)
                    temp.chmod(path.stat().st_mode)
                    if checked_path(path, writable=True) != path:
                        raise PermissionError("Target changed during replacement.")
                    with path.open("rb") as current:
                        if current.read(MAX_SEARCH_FILE_BYTES + 1) != data:
                            raise RuntimeError(f"File changed during replacement: {path}")
        if truncated:
            break
    return {
        "confirmed": confirm,
        "applied": confirm and bool(changes),
        "files_matched": len(changes),
        "total_replacements": total,
        "skipped_files": skipped,
        "changes": changes,
        "truncated": truncated,
    }


def register_search_tools(mcp: FastMCP) -> None:
    from tools.shared.annotations import READ_ONLY_LOCAL, WRITE_DESTRUCTIVE_LOCAL

    mcp.tool(
        description="Preview recursive UTF-8 replacements, then repeat with confirm=true to apply",
        annotations=WRITE_DESTRUCTIVE_LOCAL,
    )(search_replace_batch)
    mcp.tool(
        description="Search for names or content in non-sensitive files within allowed directories",
        annotations=READ_ONLY_LOCAL,
    )(search_files)
    mcp.tool(
        description="Display a compact directory tree for allowed locations",
        annotations=READ_ONLY_LOCAL,
    )(get_tree)
