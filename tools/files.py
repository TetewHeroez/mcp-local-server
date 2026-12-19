import shutil
from datetime import datetime
from pathlib import Path

from fastmcp import FastMCP
from send2trash import send2trash

from config import MAX_READ_BYTES, get_allowed_dirs
from security import (
    ensure_not_sensitive,
    normalize_newlines,
    reject_sensitive_descendants,
    read_text_file,
    resolve_safe_path,
    write_text_file,
)


def list_allowed_dirs() -> list[str]:
    return [str(directory) for directory in get_allowed_dirs()]


def list_directory(dir_path: str) -> list[dict[str, str]]:
    target = resolve_safe_path(dir_path)
    ensure_not_sensitive(target)
    if not target.exists() or not target.is_dir():
        raise FileNotFoundError(f"Direktori tidak ditemukan: {target}")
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
        raise FileNotFoundError(f"File tidak ditemukan: {target}")
    if start_line is not None and start_line < 1:
        raise ValueError("start_line harus bernilai minimal 1.")
    if end_line is not None and end_line < 1:
        raise ValueError("end_line harus bernilai minimal 1.")
    if start_line is not None and end_line is not None and end_line < start_line:
        raise ValueError("end_line tidak boleh lebih kecil dari start_line.")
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
    target = resolve_safe_path(file_path)
    ensure_not_sensitive(target)
    target.parent.mkdir(parents=True, exist_ok=True)
    write_text_file(target, content)
    return f"Berhasil menulis file: {target}"


def edit_file(
    file_path: str,
    old_text: str,
    new_text: str,
    replace_all: bool = False,
) -> str:
    target = resolve_safe_path(file_path)
    ensure_not_sensitive(target)
    if not target.exists() or not target.is_file():
        raise FileNotFoundError(f"File tidak ditemukan: {target}")
    if not old_text:
        raise ValueError("old_text tidak boleh kosong.")
    content, line_ending = read_text_file(target)
    normalized_old_text = normalize_newlines(old_text)
    normalized_new_text = normalize_newlines(new_text)
    count = content.count(normalized_old_text)
    if count == 0:
        raise ValueError("Teks target tidak ditemukan di dalam file.")
    if count > 1 and not replace_all:
        raise ValueError(
            f"Ditemukan {count} kecocokan. Berikan konteks lebih spesifik atau set replace_all=True."
        )
    updated = (
        content.replace(normalized_old_text, normalized_new_text)
        if replace_all
        else content.replace(normalized_old_text, normalized_new_text, 1)
    )
    write_text_file(target, updated, line_ending)
    replaced = count if replace_all else 1
    return f"Berhasil mengubah {replaced} bagian pada file: {target}"


def get_file_info(file_path: str) -> dict[str, str | int | None]:
    target = resolve_safe_path(file_path)
    ensure_not_sensitive(target)
    if not target.exists():
        raise FileNotFoundError(f"Path tidak ditemukan: {target}")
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
    target = resolve_safe_path(dir_path)
    ensure_not_sensitive(target)
    target.mkdir(parents=True, exist_ok=True)
    return f"Berhasil membuat direktori: {target}"


def move_file(
    source_path: str,
    destination_path: str,
    overwrite: bool = False,
) -> str:
    source = resolve_safe_path(source_path)
    destination = resolve_safe_path(destination_path)
    ensure_not_sensitive(source)
    ensure_not_sensitive(destination)
    if not source.exists() or not source.is_file():
        raise FileNotFoundError(f"File sumber tidak ditemukan: {source}")
    if source == destination:
        raise ValueError("Path sumber dan tujuan tidak boleh sama.")
    if not destination.parent.exists() or not destination.parent.is_dir():
        raise FileNotFoundError(f"Direktori tujuan tidak ditemukan: {destination.parent}")
    if destination.exists():
        if not overwrite:
            raise FileExistsError(f"File tujuan sudah ada: {destination}")
        if not destination.is_file():
            raise IsADirectoryError(f"Tujuan bukan file: {destination}")
    shutil.move(str(source), str(destination))
    return f"Berhasil memindahkan file ke: {destination}"


def trash_file(target_path: str) -> str:
    target = resolve_safe_path(target_path)
    ensure_not_sensitive(target)
    allowed_roots = [resolve_safe_path(str(directory)) for directory in get_allowed_dirs()]
    if target in allowed_roots:
        raise PermissionError("Folder izin utama tidak boleh dipindahkan ke Recycle Bin.")
    if not target.exists():
        raise FileNotFoundError(f"Path tidak ditemukan: {target}")
    if target.is_dir():
        reject_sensitive_descendants(target)
    send2trash(str(target))
    return f"Berhasil memindahkan ke Recycle Bin: {target}"


def register_file_tools(mcp: FastMCP) -> None:
    mcp.tool(
        description="Menampilkan daftar folder utama yang diizinkan untuk diakses pada PC ini"
    )(list_allowed_dirs)
    mcp.tool(
        description="Menampilkan daftar file dan subfolder yang tidak sensitif di dalam direktori yang diizinkan"
    )(list_directory)
    mcp.tool(
        description="Membaca file teks UTF-8 dengan batas ukuran dan rentang baris opsional"
    )(read_file)
    mcp.tool(
        description="Membuat atau menimpa file teks UTF-8 yang tidak sensitif di folder yang diizinkan"
    )(write_file)
    mcp.tool(
        description="Mengganti teks tertentu di dalam file teks UTF-8 yang tidak sensitif"
    )(edit_file)
    mcp.tool(
        description="Menampilkan tipe, ukuran, waktu perubahan, dan jumlah baris file"
    )(get_file_info)
    mcp.tool(
        description="Membuat direktori beserta direktori induk di dalam folder yang diizinkan"
    )(create_directory)
    mcp.tool(
        description="Memindahkan file di antara folder yang diizinkan dengan perlindungan file sensitif"
    )(move_file)
    mcp.tool(description="Memindahkan file atau direktori ke Recycle Bin Windows")(trash_file)
