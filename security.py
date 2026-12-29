import fnmatch
from pathlib import Path

from config import (
    MAX_READ_BYTES,
    SENSITIVE_FILE_EXCEPTIONS,
    SENSITIVE_FILE_PATTERNS,
    get_allowed_dirs,
    is_path_read_only,
    mendeley_token_path,
)


def ensure_writable(path: Path) -> None:
    ensure_not_git_metadata(path)
    if is_path_read_only(path):
        raise PermissionError(f"Write denied. Path is inside a read-only directory: {path}")


def resolve_safe_path(
    target: str,
    allowed_dirs: list[Path] | None = None,
    error_prefix: str = "Access denied. ",
    require_writable: bool = False,
) -> Path:
    resolved = Path(target).expanduser().resolve()
    bases = allowed_dirs if allowed_dirs is not None else get_allowed_dirs()
    for base in bases:
        if resolved.is_relative_to(base):
            if require_writable:
                ensure_writable(resolved)
            return resolved
    raise PermissionError(f"{error_prefix}Path is outside the allowed directories: {resolved}")


def is_sensitive_filename(filename: str) -> bool:
    lowered = filename.lower()
    if lowered in SENSITIVE_FILE_EXCEPTIONS:
        return False
    return any(fnmatch.fnmatchcase(lowered, pattern) for pattern in SENSITIVE_FILE_PATTERNS)


def is_sensitive_path(target: Path) -> bool:
    if is_sensitive_filename(target.name):
        return True
    # A custom token filename also needs protection inside a managed directory.
    return target.absolute() == mendeley_token_path()


def ensure_not_sensitive(target: Path) -> None:
    if is_sensitive_path(target):
        raise PermissionError(f"Access to sensitive files is denied: {target.name}")


def normalize_newlines(content: str) -> str:
    return content.replace("\r\n", "\n").replace("\r", "\n")


def read_text_file(
    target: Path,
    max_bytes: int | None = MAX_READ_BYTES,
) -> tuple[str, str]:
    if max_bytes is not None and target.stat().st_size > max_bytes:
        raise ValueError(f"File exceeds the {max_bytes}-byte read limit.")
    with target.open("r", encoding="utf-8-sig", newline="") as file:
        content = file.read(max_bytes + 1 if max_bytes is not None else -1)
    if max_bytes is not None and (
        len(content) > max_bytes or target.stat().st_size > max_bytes
    ):
        raise ValueError(f"File exceeds the {max_bytes}-byte read limit.")
    line_ending = "\r\n" if "\r\n" in content else "\n"
    return normalize_newlines(content), line_ending


def write_text_file(
    target: Path,
    content: str,
    line_ending: str = "\n",
) -> None:
    if line_ending not in {"\n", "\r\n"}:
        raise ValueError("line_ending must be LF or CRLF.")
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
            ensure_not_git_metadata(resolved_entry)
            ensure_not_sensitive(resolved_entry)
            if resolved_entry.is_dir():
                pending.append(resolved_entry)


def ensure_not_git_metadata(target: Path) -> None:
    if any(part.casefold() == ".git" for part in target.resolve().parts):
        raise PermissionError("Direct access to Git metadata is denied.")
