import fnmatch
import os
from pathlib import Path
from dotenv import dotenv_values, load_dotenv
from fastmcp import FastMCP

ENV_FILE = Path(__file__).resolve().parent / ".env"
load_dotenv(ENV_FILE)

SERVER_NAME = os.getenv("SERVER_NAME", "mcp-local-server")
MCP_HOST = os.getenv("MCP_HOST", "127.0.0.1")
MCP_PORT = int(os.getenv("MCP_PORT", "8000"))
MCP_PATH = os.getenv("MCP_PATH", "/mcp")

ALLOWED_HOSTS = [
    h.strip()
    for h in os.getenv("MCP_ALLOWED_HOSTS", "").split(",")
    if h.strip()
]

SKIP_DIRS = {
    ".git",
    ".venv",
    "venv",
    "node_modules",
    "__pycache__",
    ".mypy_cache",
    ".pytest_cache",
}
MAX_SEARCH_FILE_BYTES = 2 * 1024 * 1024

mcp = FastMCP(SERVER_NAME)


def get_allowed_dirs() -> list[Path]:
    env_data = dotenv_values(ENV_FILE)
    raw_dirs = (
        env_data.get("ALLOWED_DIRS")
        if "ALLOWED_DIRS" in env_data
        else os.getenv("ALLOWED_DIRS", "")
    )
    dirs = [
        Path(p.strip()).resolve()
        for p in (raw_dirs or "").split(";")
        if p.strip()
    ]
    if not dirs:
        raise ValueError("ALLOWED_DIRS di file .env belum diisi.")
    return dirs


def resolve_safe_path(target: str) -> Path:
    resolved = Path(target).expanduser().resolve()
    for base in get_allowed_dirs():
        if resolved.is_relative_to(base):
            return resolved
    raise PermissionError(f"Akses ditolak. Path di luar folder izin: {resolved}")


@mcp.tool(description="Menampilkan daftar folder utama yang diizinkan untuk diakses pada PC ini")
def list_allowed_dirs() -> list[str]:
    return [str(d) for d in get_allowed_dirs()]


@mcp.tool(description="Menampilkan daftar file dan subfolder di dalam sebuah direktori yang diizinkan")
def list_directory(dir_path: str) -> list[dict[str, str]]:
    target = resolve_safe_path(dir_path)
    if not target.exists() or not target.is_dir():
        raise FileNotFoundError(f"Direktori tidak ditemukan: {target}")
    items = []
    for entry in sorted(target.iterdir(), key=lambda p: (p.is_file(), p.name.lower())):
        items.append({
            "name": entry.name,
            "type": "dir" if entry.is_dir() else "file",
            "path": str(entry),
        })
    return items


@mcp.tool(description="Membaca isi file teks UTF-8 di dalam folder yang diizinkan")
def read_file(file_path: str) -> str:
    target = resolve_safe_path(file_path)
    if not target.exists() or not target.is_file():
        raise FileNotFoundError(f"File tidak ditemukan: {target}")
    return target.read_text(encoding="utf-8-sig")


@mcp.tool(description="Membuat atau menimpa file teks UTF-8 di dalam folder yang diizinkan")
def write_file(file_path: str, content: str) -> str:
    target = resolve_safe_path(file_path)
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(content, encoding="utf-8")
    return f"Berhasil menulis file: {target}"


@mcp.tool(description="Mengganti bagian teks tertentu di dalam file teks UTF-8 tanpa menimpa seluruh file")
def edit_file(
    file_path: str,
    old_text: str,
    new_text: str,
    replace_all: bool = False,
) -> str:
    target = resolve_safe_path(file_path)
    if not target.exists() or not target.is_file():
        raise FileNotFoundError(f"File tidak ditemukan: {target}")
    if not old_text:
        raise ValueError("old_text tidak boleh kosong.")
    content = target.read_text(encoding="utf-8-sig")
    count = content.count(old_text)
    if count == 0:
        raise ValueError("Teks target tidak ditemukan di dalam file.")
    if count > 1 and not replace_all:
        raise ValueError(
            f"Ditemukan {count} kecocokan. Berikan konteks lebih spesifik atau set replace_all=True."
        )
    updated = (
        content.replace(old_text, new_text)
        if replace_all
        else content.replace(old_text, new_text, 1)
    )
    target.write_text(updated, encoding="utf-8")
    replaced = count if replace_all else 1
    return f"Berhasil mengubah {replaced} bagian pada file: {target}"


@mcp.tool(description="Mencari file berdasarkan pola nama dan/atau isi teks di dalam folder yang diizinkan")
def search_files(
    dir_path: str = "",
    name_pattern: str = "*",
    content_query: str = "",
    case_sensitive: bool = False,
    max_results: int = 50,
) -> list[dict[str, str | int]]:
    roots = [resolve_safe_path(dir_path)] if dir_path.strip() else get_allowed_dirs()
    results: list[dict[str, str | int]] = []
    limit = max(1, min(max_results, 200))
    needle = content_query if case_sensitive else content_query.lower()
    pattern = name_pattern if case_sensitive else name_pattern.lower()

    for root in roots:
        if not root.exists() or not root.is_dir():
            continue
        for current_root, dirnames, filenames in os.walk(root):
            dirnames[:] = [d for d in dirnames if d not in SKIP_DIRS]
            for filename in sorted(filenames):
                candidate = filename if case_sensitive else filename.lower()
                if not fnmatch.fnmatch(candidate, pattern):
                    continue
                file_path = Path(current_root) / filename
                if not content_query:
                    results.append({"path": str(file_path), "match_type": "filename"})
                    if len(results) >= limit:
                        return results
                    continue
                try:
                    if file_path.stat().st_size > MAX_SEARCH_FILE_BYTES:
                        continue
                    text = file_path.read_text(encoding="utf-8-sig")
                except (OSError, UnicodeDecodeError):
                    continue
                for line_no, line in enumerate(text.splitlines(), start=1):
                    haystack = line if case_sensitive else line.lower()
                    if needle in haystack:
                        results.append({
                            "path": str(file_path),
                            "line": line_no,
                            "text": line.strip()[:200],
                        })
                        if len(results) >= limit:
                            return results
    return results


if __name__ == "__main__":
    get_allowed_dirs()
    mcp.run(
        transport="http",
        host=MCP_HOST,
        port=MCP_PORT,
        path=MCP_PATH,
        stateless_http=True,
        host_origin_protection=True,
        allowed_hosts=ALLOWED_HOSTS,
    )