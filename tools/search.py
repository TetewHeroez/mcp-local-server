import fnmatch
import os
from pathlib import Path

from fastmcp import FastMCP

from config import MAX_SEARCH_FILE_BYTES, SKIP_DIRS, get_allowed_dirs
from security import ensure_not_sensitive, read_text_file, resolve_safe_path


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
        raise ValueError("max_depth harus berada di antara 1 dan 6.")
    if not 1 <= max_entries <= 500:
        raise ValueError("max_entries harus berada di antara 1 dan 500.")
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
                lines.append(f"{prefix}└── … (batas {max_entries} entri tercapai)")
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


def register_search_tools(mcp: FastMCP) -> None:
    mcp.tool(
        description="Mencari nama dan isi file yang tidak sensitif di folder yang diizinkan"
    )(search_files)
    mcp.tool(
        description="Menampilkan struktur pohon direktori yang diizinkan secara ringkas"
    )(get_tree)
