import fnmatch
from pathlib import Path

from config import MAX_READ_BYTES, get_allowed_dirs

SENSITIVE_FILE_PATTERNS = (
    ".env",
    ".env.*",
    "*.pem",
    "*.key",
    "*.p12",
    "*.pfx",
    "credentials",
    "credentials.json",
    "credentials.*",
    "credential",
    "credential.*",
    "secrets",
    "secrets.*",
    "secret",
    "secret.*",
    "token",
    "token.*",
    "access_token",
    "refresh_token",
    "api_key",
    "apikey",
    "access_key",
    "private_key",
    "*_credentials.*",
    "*_credential.*",
    "*_secrets.*",
    "*_secret.*",
    "*_token",
    "*_token.*",
    "*-token",
    "*-token.*",
    "*_secrets",
    "*_api_key.*",
    "*_api-key.*",
    "*_apikey.*",
    "*_access_key.*",
    "*_private_key.*",
    "*-secret",
    "*-secret.*",
    "id_rsa",
    "id_ed25519",
    ".netrc",
    "*token*.json",
    "*token*.yaml",
    "*token*.yml",
    "*token*.toml",
    "*token*.ini",
    "*token*.txt",
    "*token*.env",
    "*secret*.json",
    "*secret*.yaml",
    "*secret*.yml",
    "*secret*.toml",
    "*secret*.ini",
    "*secret*.txt",
    "*secret*.env",
    "*apikey*.json",
    "*api_key*.json",
    "*api-key*.json",
)


def resolve_safe_path(target: str) -> Path:
    resolved = Path(target).expanduser().resolve()
    for base in get_allowed_dirs():
        if resolved.is_relative_to(base):
            return resolved
    raise PermissionError(f"Akses ditolak. Path di luar folder izin: {resolved}")


def is_sensitive_path(target: Path) -> bool:
    filename = target.name.lower()
    return any(fnmatch.fnmatchcase(filename, pattern) for pattern in SENSITIVE_FILE_PATTERNS)


def ensure_not_sensitive(target: Path) -> None:
    if is_sensitive_path(target):
        raise PermissionError(f"Akses ke file sensitif ditolak: {target.name}")


def read_limited_bytes(target: Path) -> bytes:
    if target.stat().st_size > MAX_READ_BYTES:
        raise ValueError(f"Ukuran file melebihi batas baca {MAX_READ_BYTES} byte.")
    with target.open("rb") as file:
        content = file.read(MAX_READ_BYTES + 1)
    if len(content) > MAX_READ_BYTES:
        raise ValueError(f"Ukuran file melebihi batas baca {MAX_READ_BYTES} byte.")
    return content


def normalize_newlines(content: str) -> str:
    return content.replace("\r\n", "\n").replace("\r", "\n")


def read_limited_text(target: Path) -> str:
    return normalize_newlines(read_limited_bytes(target).decode("utf-8-sig"))


def write_normalized_text(target: Path, content: str) -> None:
    target.write_text(normalize_newlines(content), encoding="utf-8", newline="\n")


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
