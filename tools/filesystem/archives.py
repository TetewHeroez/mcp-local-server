import os
import stat
import zipfile
from pathlib import Path
from typing import Any

from fastmcp import FastMCP

from security import ensure_not_sensitive
from tools.shared.safe_io import atomic_output, check_output, checked_path, is_link, windows_reserved

_MAX_FILES = 2000
_MAX_INPUT = 250 * 1024 * 1024
_MAX_ENTRIES = 1000
_MAX_EXTRACT = 200 * 1024 * 1024
_MAX_RATIO = 500


def _zip_path(value: str, *, writable: bool = False) -> Path:
    path = checked_path(value, writable=writable)
    if path.suffix.lower() != ".zip":
        raise ValueError("Expected a .zip path.")
    return path


def _entry_parts(name: str) -> list[str]:
    # Validate both separator styles and Windows aliases on every platform.
    parts = name.replace("\\", "/").removesuffix("/").split("/")
    for part in parts:
        if (
            part in {"", ".", ".."}
            or part.endswith((" ", "."))
            or any(char in '<>:"|?*' or ord(char) < 32 for char in part)
            or windows_reserved(part)
        ):
            raise ValueError("Unsafe ZIP entry name.")
        if part.casefold() == ".git":
            raise PermissionError("Git metadata in ZIP entry.")
        ensure_not_sensitive(Path(part))
    return parts


def _source_files(source: Path):
    if source.is_file():
        yield source
        return
    if not source.is_dir():
        raise FileNotFoundError(str(source))
    for folder, dirs, files in os.walk(source):
        parent = Path(folder)
        for name in sorted(dirs):
            child = parent / name
            try:
                checked_path(child)
            except OSError:
                dirs.remove(name)
                yield None
        dirs.sort()
        for name in sorted(files):
            yield parent / name


def archive_zip(
    source_paths: list[str], output_zip_path: str, overwrite: bool = False,
) -> dict[str, Any]:
    if not source_paths or not isinstance(source_paths, list):
        raise ValueError("Provide at least one source path.")
    output = _zip_path(output_zip_path, writable=True)
    check_output(output, overwrite)
    sources = [checked_path(value) for value in source_paths]
    entries: dict[str, Path] = {}
    names: set[str] = set()
    total = skipped = 0
    for source in sources:
        for path in _source_files(source):
            if path is None or path == output:
                skipped += 1
                continue
            try:
                if checked_path(path) != path or not path.is_file():
                    skipped += 1
                    continue
            except OSError:
                skipped += 1
                continue
            name = path.relative_to(source.parent).as_posix()
            _entry_parts(name)
            if name.casefold() in names:
                raise ValueError(f"Duplicate ZIP entry: {name}")
            names.add(name.casefold())
            entries[name] = path
            total += path.stat().st_size
            if len(entries) > _MAX_FILES or total > _MAX_INPUT:
                raise ValueError("Archive input exceeds the file count or size limit.")

    written = 0
    with atomic_output(output, overwrite) as temp:
        with zipfile.ZipFile(temp, "w", compression=zipfile.ZIP_DEFLATED) as archive:
            for name, path in entries.items():
                if checked_path(path) != path:
                    raise PermissionError("Archive source changed.")
                with path.open("rb") as source_file, archive.open(name, "w") as member:
                    while chunk := source_file.read(65536):
                        written += len(chunk)
                        if written > _MAX_INPUT:
                            raise ValueError("Archive input exceeds the size limit.")
                        member.write(chunk)
    return {
        "output_zip_path": str(output),
        "files_added": len(entries),
        "skipped_items": skipped,
        "uncompressed_bytes": written,
        "zip_size_bytes": output.stat().st_size,
    }


def _entry_target(root: Path, info: zipfile.ZipInfo) -> Path:
    parts = _entry_parts(info.orig_filename)
    kind = stat.S_IFMT(info.external_attr >> 16)
    expected = stat.S_IFDIR if info.is_dir() else stat.S_IFREG
    if kind not in (0, expected) or info.external_attr & stat.FILE_ATTRIBUTE_REPARSE_POINT:
        raise ValueError("ZIP links and special files are denied.")
    if info.flag_bits & 1 or info.compress_type not in (zipfile.ZIP_STORED, zipfile.ZIP_DEFLATED):
        raise ValueError("Encrypted or unsupported ZIP compression.")
    if info.file_size > _MAX_RATIO * info.compress_size or (info.is_dir() and info.file_size):
        raise ValueError("Unsafe compression ratio or directory size.")
    path = root
    for part in parts:
        path /= part
        if is_link(path):
            raise PermissionError("ZIP entry crosses a symbolic link.")
    if checked_path(path, writable=True) != path or not path.is_relative_to(root):
        raise PermissionError("ZIP entry outside the destination.")
    return path


def extract_zip(
    zip_path: str, dest_dir: str, confirm: bool = False, overwrite: bool = False,
) -> dict[str, Any]:
    if not isinstance(confirm, bool) or not isinstance(overwrite, bool):
        raise ValueError("confirm and overwrite must be booleans.")
    source = _zip_path(zip_path)
    root = checked_path(dest_dir, writable=True)
    if root.exists() and not root.is_dir():
        raise NotADirectoryError(str(root))
    conflicts = []
    targets = {}
    files = set()
    directories = set()
    total = 0
    with zipfile.ZipFile(source) as archive:
        if len(archive.filelist) > _MAX_ENTRIES:
            raise ValueError("Too many ZIP entries.")
        for info in archive.infolist():
            total += info.file_size
            if total > _MAX_EXTRACT:
                raise ValueError("Uncompressed ZIP size exceeds the limit.")
            target = _entry_target(root, info)
            if target in targets or target == source:
                raise ValueError("Duplicate or self-overwriting ZIP entry.")
            parents = target.relative_to(root).parents
            ancestors = {root / parent for parent in parents}
            if ancestors & files or (target in directories and not info.is_dir()):
                raise ValueError("Conflicting ZIP entry types.")
            directories.update(ancestors)
            if not info.is_dir():
                files.add(target)
            if target.exists():
                if target.is_dir() != info.is_dir() or (not info.is_dir() and not target.is_file()):
                    raise ValueError("ZIP entry conflicts with a different file type.")
                if not info.is_dir():
                    conflicts.append(str(target))
            targets[target] = info

        preview = {
            "confirmed": confirm,
            "extracted": False,
            "dest_dir": str(root),
            "entry_count": len(targets),
            "total_uncompressed_bytes": total,
            "sample_entries": [info.filename[:250] for info in archive.filelist[:20]],
            "conflicts": conflicts,
        }
        if not confirm:
            return preview
        if conflicts and not overwrite:
            raise FileExistsError("ZIP entries already exist. Set overwrite=True to replace them.")
        root.mkdir(parents=True, exist_ok=True)
        for target, info in targets.items():
            if _entry_target(root, info) != target:
                raise PermissionError("Extraction path changed.")
            if info.is_dir():
                target.mkdir(parents=True, exist_ok=True)
                continue
            with archive.open(info) as member, atomic_output(target, overwrite) as temp:
                with temp.open("wb") as output:
                    written = 0
                    while chunk := member.read(65536):
                        written += len(chunk)
                        if written > info.file_size:
                            raise ValueError("ZIP entry exceeds its declared size.")
                        output.write(chunk)
                    if written != info.file_size:
                        raise ValueError("Incomplete ZIP entry.")
        return {**preview, "extracted": True, "files_extracted": len(files)}


def register_archive_tools(mcp: FastMCP) -> None:
    from tools.shared.annotations import WRITE_DESTRUCTIVE_LOCAL, WRITE_LOCAL

    mcp.tool(
        description="Create a bounded ZIP from allowed files and directories",
        annotations=WRITE_LOCAL,
    )(archive_zip)
    mcp.tool(
        description="Preview ZIP entries and conflicts, then confirm safe extraction",
        annotations=WRITE_DESTRUCTIVE_LOCAL,
    )(extract_zip)
