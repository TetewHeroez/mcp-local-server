import hashlib
import os
import shutil
from datetime import datetime
from pathlib import Path

from fastmcp import FastMCP
from send2trash import send2trash

from config import MAX_READ_BYTES, get_allowed_dirs, is_path_read_only
from security import (
    ensure_not_sensitive,
    normalize_newlines,
    reject_sensitive_descendants,
    read_text_file,
    resolve_safe_path,
    write_text_file,
)


def list_allowed_dirs() -> list[dict[str, str]]:
    return [
        {
            "path": str(directory),
            "mode": "read-only" if is_path_read_only(directory) else "read-write",
        }
        for directory in get_allowed_dirs()
    ]


def list_directory(dir_path: str) -> list[dict[str, str]]:
    target = resolve_safe_path(dir_path)
    ensure_not_sensitive(target)
    if not target.exists() or not target.is_dir():
        raise FileNotFoundError(f"Directory not found: {target}")
    items: list[dict[str, str]] = []
    safe_entries: list[tuple[Path, Path]] = []
    for entry in target.iterdir():
        try:
            safe_entry = resolve_safe_path(str(entry))
            ensure_not_sensitive(safe_entry)
        except PermissionError:
            continue
        safe_entries.append((entry, safe_entry))
    for entry, safe_entry in sorted(
        safe_entries,
        key=lambda pair: (not pair[1].is_dir(), pair[0].name.lower()),
    ):
        items.append({
            "name": entry.name,
            "type": "dir" if safe_entry.is_dir() else "file",
            "path": str(safe_entry),
        })
    return items


def read_file(
    file_path: str,
    start_line: int | None = None,
    end_line: int | None = None,
    with_line_numbers: bool = False,
) -> str:
    target = resolve_safe_path(file_path)
    ensure_not_sensitive(target)
    if not target.exists() or not target.is_file():
        raise FileNotFoundError(f"File not found: {target}")
    if start_line is not None and start_line < 1:
        raise ValueError("start_line must be at least 1.")
    if end_line is not None and end_line < 1:
        raise ValueError("end_line must be at least 1.")
    if start_line is not None and end_line is not None and end_line < start_line:
        raise ValueError("end_line must not be less than start_line.")
    text, _ = read_text_file(target)
    if start_line is None and end_line is None and not with_line_numbers:
        return text
    lines = text.splitlines()
    first_line = start_line or 1
    last_line = end_line or len(lines)
    selected = lines[first_line - 1:last_line]
    if with_line_numbers:
        return "\n".join(
            f"{line_number}: {line}"
            for line_number, line in enumerate(selected, start=first_line)
        )
    return "\n".join(selected)


def write_file(file_path: str, content: str) -> str:
    target = resolve_safe_path(file_path, require_writable=True)
    ensure_not_sensitive(target)
    target.parent.mkdir(parents=True, exist_ok=True)
    write_text_file(target, content)
    return f"File written successfully: {target}"


def edit_file(
    file_path: str,
    old_text: str,
    new_text: str,
    replace_all: bool = False,
) -> str:
    target = resolve_safe_path(file_path, require_writable=True)
    ensure_not_sensitive(target)
    if not target.exists() or not target.is_file():
        raise FileNotFoundError(f"File not found: {target}")
    if not old_text:
        raise ValueError("old_text must not be empty.")
    content, line_ending = read_text_file(target)
    normalized_old_text = normalize_newlines(old_text)
    normalized_new_text = normalize_newlines(new_text)
    count = content.count(normalized_old_text)
    if count == 0:
        raise ValueError("Target text was not found in the file.")
    if count > 1 and not replace_all:
        raise ValueError(
            f"Found {count} matches. Provide more specific context or set replace_all=True."
        )
    updated = (
        content.replace(normalized_old_text, normalized_new_text)
        if replace_all
        else content.replace(normalized_old_text, normalized_new_text, 1)
    )
    write_text_file(target, updated, line_ending)
    replaced = count if replace_all else 1
    return f"Successfully replaced {replaced} occurrence(s) in: {target}"


def get_file_info(file_path: str) -> dict[str, str | int | None]:
    target = resolve_safe_path(file_path)
    ensure_not_sensitive(target)
    if not target.exists():
        raise FileNotFoundError(f"Path not found: {target}")
    stat_result = target.stat()
    file_type = "directory" if target.is_dir() else "file"
    line_count: int | None = None
    if target.is_file() and stat_result.st_size <= MAX_READ_BYTES:
        try:
            content, _ = read_text_file(target)
        except (UnicodeDecodeError, ValueError):
            pass
        else:
            line_count = len(content.splitlines())
    return {
        "path": str(target),
        "type": file_type,
        "size_bytes": stat_result.st_size,
        "modified_at": datetime.fromtimestamp(stat_result.st_mtime).astimezone().isoformat(),
        "line_count": line_count,
    }


def create_directory(dir_path: str) -> str:
    target = resolve_safe_path(dir_path, require_writable=True)
    ensure_not_sensitive(target)
    target.mkdir(parents=True, exist_ok=True)
    return f"Directory created successfully: {target}"


def move_file(
    source_path: str,
    destination_path: str,
    overwrite: bool = False,
) -> str:
    source = resolve_safe_path(source_path, require_writable=True)
    destination = resolve_safe_path(destination_path, require_writable=True)
    ensure_not_sensitive(source)
    ensure_not_sensitive(destination)
    if not source.exists() or not source.is_file():
        raise FileNotFoundError(f"Source file not found: {source}")
    if source == destination:
        raise ValueError("Source and destination paths must be different.")
    if not destination.parent.exists() or not destination.parent.is_dir():
        raise FileNotFoundError(f"Destination directory not found: {destination.parent}")
    if destination.exists():
        if not overwrite:
            raise FileExistsError(f"Destination file already exists: {destination}")
        if not destination.is_file():
            raise IsADirectoryError(f"Destination is not a file: {destination}")
    shutil.move(str(source), str(destination))
    return f"File moved successfully to: {destination}"


def trash_file(target_path: str) -> str:
    target = resolve_safe_path(target_path, require_writable=True)
    ensure_not_sensitive(target)
    allowed_roots = [resolve_safe_path(str(directory)) for directory in get_allowed_dirs()]
    if target in allowed_roots:
        raise PermissionError("An allowed root directory cannot be moved to the Recycle Bin.")
    if not target.exists():
        raise FileNotFoundError(f"Path not found: {target}")
    if target.is_dir():
        reject_sensitive_descendants(target)
    send2trash(str(target))
    return f"Moved to the Recycle Bin: {target}"


def copy_file(
    source_path: str,
    destination_path: str,
    overwrite: bool = False,
) -> str:
    source = resolve_safe_path(source_path, require_writable=False)
    destination = resolve_safe_path(destination_path, require_writable=True)
    ensure_not_sensitive(source)
    ensure_not_sensitive(destination)
    if not source.exists() or not source.is_file():
        raise FileNotFoundError(f"Source file not found: {source}")
    if os.path.normcase(str(source)) == os.path.normcase(str(destination)):
        raise ValueError("Source and destination paths must be different.")
    if destination.exists():
        if not overwrite:
            raise FileExistsError(f"Destination file already exists: {destination}")
        if not destination.is_file():
            raise IsADirectoryError(f"Destination is not a file: {destination}")
    destination.parent.mkdir(parents=True, exist_ok=True)
    shutil.copy2(source, destination)
    return f"File copied successfully to: {destination}"


def hash_file(file_path: str) -> dict[str, str | int]:
    target = resolve_safe_path(file_path, require_writable=False)
    ensure_not_sensitive(target)
    if not target.exists() or not target.is_file():
        raise FileNotFoundError(f"File not found: {target}")
    digest = hashlib.sha256()
    size_bytes = 0
    with target.open("rb") as file:
        for block in iter(lambda: file.read(65536), b""):
            digest.update(block)
            size_bytes += len(block)
    return {
        "path": str(target),
        "algorithm": "sha256",
        "sha256": digest.hexdigest(),
        "size_bytes": size_bytes,
    }


def register_file_tools(mcp: FastMCP) -> None:
    from tools.shared.annotations import (
        READ_ONLY_LOCAL,
        WRITE_DESTRUCTIVE_LOCAL,
        WRITE_LOCAL_IDEMPOTENT,
    )

    mcp.tool(
        description=(
            "List allowed root directories and indicate whether each is read-only "
            "or read-write"
        ),
        annotations=READ_ONLY_LOCAL,
    )(list_allowed_dirs)
    mcp.tool(
        description="List non-sensitive files and subdirectories in an allowed directory",
        annotations=READ_ONLY_LOCAL,
    )(list_directory)
    mcp.tool(
        description="Read a UTF-8 text file with an optional line range and line numbers",
        annotations=READ_ONLY_LOCAL,
    )(read_file)
    mcp.tool(
        description="Create or overwrite a non-sensitive UTF-8 text file in an allowed directory",
        annotations=WRITE_DESTRUCTIVE_LOCAL,
    )(write_file)
    mcp.tool(
        description="Replace specific text in a non-sensitive UTF-8 text file",
        annotations=WRITE_DESTRUCTIVE_LOCAL,
    )(edit_file)
    mcp.tool(
        description="Get a file's type, size, modification time, and line count",
        annotations=READ_ONLY_LOCAL,
    )(get_file_info)
    mcp.tool(
        description="Create a directory and any missing parent directories in an allowed location",
        annotations=WRITE_LOCAL_IDEMPOTENT,
    )(create_directory)
    mcp.tool(
        description="Move a file between allowed directories while protecting sensitive files",
        annotations=WRITE_DESTRUCTIVE_LOCAL,
    )(move_file)
    mcp.tool(
        description="Move a file or directory to the Windows Recycle Bin",
        annotations=WRITE_DESTRUCTIVE_LOCAL,
    )(trash_file)
    mcp.tool(
        description="Copy a file between allowed directories while protecting sensitive files",
        annotations=WRITE_DESTRUCTIVE_LOCAL,
    )(copy_file)
    mcp.tool(
        description="Calculate the SHA-256 hash of a file without loading it into memory",
        annotations=READ_ONLY_LOCAL,
    )(hash_file)
