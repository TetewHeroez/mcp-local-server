import os
from pathlib import Path

from dotenv import dotenv_values, load_dotenv

ENV_FILE = Path(__file__).resolve().parent / ".env"
load_dotenv(ENV_FILE)

SERVER_NAME = os.getenv("SERVER_NAME", "mcp-local-server")
MCP_HOST = os.getenv("MCP_HOST", "127.0.0.1")
MCP_PORT = int(os.getenv("MCP_PORT", "8000"))
MCP_PATH = os.getenv("MCP_PATH", "/mcp")
ALLOWED_HOSTS = [
    host.strip()
    for host in os.getenv("MCP_ALLOWED_HOSTS", "").split(",")
    if host.strip()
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
MAX_READ_BYTES = 2 * 1024 * 1024
MAX_SEARCH_FILE_BYTES = 2 * 1024 * 1024


def get_allowed_dirs() -> list[Path]:
    env_data = dotenv_values(ENV_FILE)
    raw_dirs = (
        env_data.get("ALLOWED_DIRS")
        if "ALLOWED_DIRS" in env_data
        else os.getenv("ALLOWED_DIRS", "")
    )
    dirs = [
        Path(path.strip()).resolve()
        for path in (raw_dirs or "").split(";")
        if path.strip()
    ]
    if not dirs:
        raise ValueError("ALLOWED_DIRS di file .env belum diisi.")
    return dirs
