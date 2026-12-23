import os
from pathlib import Path

from dotenv import dotenv_values, load_dotenv

ENV_FILE = Path(__file__).resolve().parent / ".env"
load_dotenv(ENV_FILE)

SERVER_NAME = os.getenv("SERVER_NAME", "mcp-local-server")
MCP_HOST = os.getenv("MCP_HOST", "127.0.0.1")
MCP_PORT = int(os.getenv("MCP_PORT", "8000"))
MCP_PATH = os.getenv("MCP_PATH", "/mcp")
UI_HOST = os.getenv("UI_HOST", "127.0.0.1")
UI_PORT = int(os.getenv("UI_PORT", "8001"))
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
OCR_DEVICE = os.getenv("OCR_DEVICE", "auto").strip().lower() or "auto"
OCR_MAX_PAGES_PER_CALL = int(os.getenv("OCR_MAX_PAGES_PER_CALL", "2"))
OCR_MIN_TEXT_CHARS = int(os.getenv("OCR_MIN_TEXT_CHARS", "20"))
OCR_DEFAULT_DPI = int(os.getenv("OCR_DEFAULT_DPI", "200"))
OCR_DEFAULT_LITE = os.getenv("OCR_DEFAULT_LITE", "true").strip().lower() in {
    "1",
    "true",
    "yes",
    "on",
}
OCR_DEFAULT_IGNORE_RUBY = os.getenv(
    "OCR_DEFAULT_IGNORE_RUBY",
    "false",
).strip().lower() in {"1", "true", "yes", "on"}
OCR_TIMEOUT_SECONDS = float(os.getenv("OCR_TIMEOUT_SECONDS", "90"))
OCR_MODE = os.getenv("OCR_MODE", "full").strip().lower() or "full"
OCR_MAX_BATCH_SIZE = int(os.getenv("OCR_MAX_BATCH_SIZE", "16"))
OCR_WIDTH_BUDGET = int(os.getenv("OCR_WIDTH_BUDGET", "4000"))
OCR_NUM_WORKERS = int(os.getenv("OCR_NUM_WORKERS", "1"))
OCR_DETECTOR_LIMIT_SIZE = (
    int(os.getenv("OCR_DETECTOR_LIMIT_SIZE", "").strip())
    if os.getenv("OCR_DETECTOR_LIMIT_SIZE", "").strip()
    else None
)
OCR_WORKER_IDLE_SECONDS = float(os.getenv("OCR_WORKER_IDLE_SECONDS", "120"))
OCR_WORKER_MAX_PAGES = int(os.getenv("OCR_WORKER_MAX_PAGES", "5"))
OCR_WORKER_MAX_RSS_MB = int(os.getenv("OCR_WORKER_MAX_RSS_MB", "2048"))
OCR_CACHE_DIR = Path(__file__).resolve().parent / ".ocr_cache"
OCR_CACHE_TTL_DAYS = float(os.getenv("OCR_CACHE_TTL_DAYS", "7"))
OCR_CACHE_MAX_MB = float(os.getenv("OCR_CACHE_MAX_MB", "100"))
LATEX_DEFAULT_ENGINE = os.getenv("LATEX_DEFAULT_ENGINE", "lualatex").strip().lower()
LATEX_BIN_DIR = os.getenv("LATEX_BIN_DIR", "").strip()
LATEX_DISTRO = os.getenv("LATEX_DISTRO", "auto").strip().lower()
LATEX_TIMEOUT_SECONDS = int(os.getenv("LATEX_TIMEOUT_SECONDS", "90"))
LATEX_MAX_RUNS = int(os.getenv("LATEX_MAX_RUNS", "3"))
CHKTEX_IGNORE_WARNINGS = os.getenv("CHKTEX_IGNORE_WARNINGS", "").strip()
JOBS_DIR = Path(__file__).resolve().parent / ".jobs"
JOB_MAX_CONCURRENT = int(os.getenv("JOB_MAX_CONCURRENT", "1"))
JOB_TTL_HOURS = float(os.getenv("JOB_TTL_HOURS", "24"))
TRANSCRIBE_CACHE_DIR = Path(__file__).resolve().parent / ".transcribe_cache"
TRANSCRIBE_CACHE_TTL_DAYS = float(os.getenv("TRANSCRIBE_CACHE_TTL_DAYS", "7"))
TRANSCRIBE_CACHE_MAX_MB = float(os.getenv("TRANSCRIBE_CACHE_MAX_MB", "50"))
WHISPER_DEVICE = os.getenv("WHISPER_DEVICE", "auto").strip().lower() or "auto"
WHISPER_COMPUTE_TYPE = os.getenv("WHISPER_COMPUTE_TYPE", "auto").strip().lower() or "auto"
WHISPER_MODEL = os.getenv("WHISPER_MODEL", "small").strip() or "small"
WHISPER_DEFAULT_LANGUAGE = os.getenv("WHISPER_DEFAULT_LANGUAGE", "ja").strip().lower() or "ja"
WHISPER_WORKER_IDLE_SECONDS = float(os.getenv("WHISPER_WORKER_IDLE_SECONDS", "60"))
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


def get_allowed_dirs(
    require_configured: bool = True,
    use_environment: bool = True,
) -> list[Path]:
    env_data = dotenv_values(ENV_FILE)
    if "ALLOWED_DIRS" in env_data:
        raw_dirs = env_data.get("ALLOWED_DIRS")
    elif use_environment:
        raw_dirs = os.getenv("ALLOWED_DIRS", "")
    else:
        raw_dirs = ""
    dirs = [
        Path(path.strip()).resolve()
        for path in (raw_dirs or "").split(";")
        if path.strip()
    ]
    if not dirs and require_configured:
        raise ValueError("ALLOWED_DIRS is not configured in .env.")
    return dirs


def get_read_only_dirs() -> list[Path]:
    env_data = dotenv_values(ENV_FILE)
    raw_dirs = env_data.get("READ_ONLY_DIRS") or ""
    return [
        Path(path.strip()).expanduser().resolve()
        for path in raw_dirs.split(";")
        if path.strip()
    ]


def is_path_read_only(path: Path) -> bool:
    normalized_path = os.path.normcase(str(path.expanduser().resolve()))
    for read_only_dir in get_read_only_dirs():
        normalized_root = os.path.normcase(str(read_only_dir))
        try:
            if os.path.commonpath((normalized_path, normalized_root)) == normalized_root:
                return True
        except ValueError:
            continue
    return False
