import fnmatch
from pathlib import Path

from config import MAX_READ_BYTES, SENSITIVE_FILE_PATTERNS, get_allowed_dirs


def resolve_safe_path(
    target: str,
    allowed_dirs: list[Path] | None = None,
    error_prefix: str = "Akses ditolak. ",
) -> Path:
    resolved = Path(target).expanduser().resolve()
    bases = allowed_dirs if allowed_dirs is not None else get_allowed_dirs()
    for base in bases:
        if resolved.is_relative_to(base):
            return resolved
    raise PermissionError(f"{error_prefix}Path di luar folder izin: {resolved}")


def is_sensitive_path(target: Path) -> bool:
    filename = target.name.lower()
    return any(fnmatch.fnmatchcase(filename, pattern) for pattern in SENSITIVE_FILE_PATTERNS)


def ensure_not_sensitive(target: Path) -> None:
    if is_sensitive_path(target):
        raise PermissionError(f"Akses ke file sensitif ditolak: {target.name}")


def normalize_newlines(content: str) -> str:
    return content.replace("\r\n", "\n").replace("\r", "\n")


def read_text_file(
    target: Path,
    max_bytes: int | None = MAX_READ_BYTES,
) -> tuple[str, str]:
    if max_bytes is not None and target.stat().st_size > max_bytes:
        raise ValueError(f"Ukuran file melebihi batas baca {max_bytes} byte.")
    with target.open("r", encoding="utf-8-sig", newline="") as file:
        content = file.read(max_bytes + 1 if max_bytes is not None else -1)
    if max_bytes is not None and (
        len(content) > max_bytes or target.stat().st_size > max_bytes
    ):
        raise ValueError(f"Ukuran file melebihi batas baca {max_bytes} byte.")
    line_ending = "\r\n" if "\r\n" in content else "\n"
    return normalize_newlines(content), line_ending


def write_text_file(
    target: Path,
    content: str,
    line_ending: str = "\n",
) -> None:
    if line_ending not in {"\n", "\r\n"}:
        raise ValueError("line_ending harus berupa LF atau CRLF.")
    normalized = normalize_newlines(content)
    if line_ending == "\r\n":
        normalized = normalized.replace("\n", "\r\n")
    with target.open("w", encoding="utf-8", newline="") as file:
        file.write(normalized)


def reject_sensitive_descendants(directory: Path) -> None:
    pending = [directory]
    visited: set[Path] = set()
    while pending:
        current = pending.pop()
        resolved_current = resolve_safe_path(str(current))
        if resolved_current in visited:
            continue
        visited.add(resolved_current)
        for entry in resolved_current.iterdir():
            resolved_entry = resolve_safe_path(str(entry))
            ensure_not_sensitive(resolved_entry)
            if resolved_entry.is_dir():
                pending.append(resolved_entry)
