import os
import tomllib
from pathlib import Path

from dotenv import dotenv_values

from scripts.tool_flags import (
    DEFAULTS,
    parse_flag,
    read_local_tool_flags,
    read_local_workspace,
)

BASE_DIR = Path(__file__).resolve().parent
ENV_FILE = BASE_DIR / ".env"
LOCAL_CONFIG_FILE = BASE_DIR / "local.toml"
SETTINGS_FILE = BASE_DIR / "settings.toml"
_LOCAL_NON_SECRET_ENV_KEYS = frozenset(DEFAULTS) | {"ALLOWED_DIRS", "READ_ONLY_DIRS"}


def _load_dotenv_non_local_settings() -> None:
    # Keep workspace directories and tool toggles out of os.environ when loading .env
    # so local.toml overrides .env while explicit process env vars still win.
    for key, value in dotenv_values(ENV_FILE).items():
        if key in _LOCAL_NON_SECRET_ENV_KEYS or value is None:
            continue
        os.environ.setdefault(key, value)


_load_dotenv_non_local_settings()


def tool_enabled(name: str, *, use_environment: bool = True) -> bool:
    if use_environment and name in os.environ:
        return parse_flag(name, os.environ[name])
    local_flags = read_local_tool_flags(LOCAL_CONFIG_FILE)
    if name in local_flags:
        return local_flags[name]
    env_data = dotenv_values(ENV_FILE)
    if name in env_data:
        return parse_flag(name, env_data.get(name))
    return parse_flag(name, None)


def get_tool_flags(*, use_environment: bool = True) -> dict[str, bool]:
    return {
        name: tool_enabled(name, use_environment=use_environment)
        for name in DEFAULTS
    }


def mendeley_credentials() -> tuple[str, str]:
    return os.getenv("MENDELEY_CLIENT_ID", "").strip(), os.getenv("MENDELEY_CLIENT_SECRET", "").strip()


def mendeley_token_path() -> Path:
    value = os.getenv("MENDELEY_TOKEN_PATH", "").strip() or ".mendeley_tokens.json"
    return Path(os.path.abspath(BASE_DIR / Path(value).expanduser()))


def _load_settings() -> dict:
    try:
        with SETTINGS_FILE.open("rb") as handle:
            data = tomllib.load(handle)
    except FileNotFoundError:
        return {}
    return data if isinstance(data, dict) else {}


_SETTINGS = _load_settings()


def _setting(section: str, key: str, env_name: str, default: object) -> object:
    env_value = os.getenv(env_name)
    if env_value is not None:
        return env_value
    section_data = _SETTINGS.get(section)
    if isinstance(section_data, dict) and key in section_data:
        return section_data[key]
    return default


def _setting_str(section: str, key: str, env_name: str, default: str) -> str:
    value = str(_setting(section, key, env_name, default)).strip()
    return value


def _setting_int(section: str, key: str, env_name: str, default: int) -> int:
    value = _setting(section, key, env_name, default)
    if isinstance(value, bool):
        return default
    return int(value)


def _setting_float(section: str, key: str, env_name: str, default: float) -> float:
    value = _setting(section, key, env_name, default)
    if isinstance(value, bool):
        return default
    return float(value)


def _setting_bool(section: str, key: str, env_name: str, default: bool) -> bool:
    value = _setting(section, key, env_name, default)
    if isinstance(value, bool):
        return value
    return str(value).strip().lower() in {"1", "true", "yes", "on"}


def _setting_optional_int(
    section: str,
    key: str,
    env_name: str,
) -> int | None:
    value = _setting(section, key, env_name, "")
    if value is None or isinstance(value, bool):
        return None
    text = str(value).strip()
    return int(text) if text else None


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
OCR_DEVICE = _setting_str("ocr", "device", "OCR_DEVICE", "auto").lower() or "auto"
OCR_MAX_PAGES_PER_CALL = _setting_int("ocr", "max_pages_per_call", "OCR_MAX_PAGES_PER_CALL", 2)
OCR_MIN_TEXT_CHARS = _setting_int("ocr", "min_text_chars", "OCR_MIN_TEXT_CHARS", 20)
OCR_DEFAULT_DPI = _setting_int("ocr", "default_dpi", "OCR_DEFAULT_DPI", 200)
OCR_DEFAULT_LITE = _setting_bool("ocr", "default_lite", "OCR_DEFAULT_LITE", True)
OCR_DEFAULT_IGNORE_RUBY = _setting_bool(
    "ocr", "default_ignore_ruby", "OCR_DEFAULT_IGNORE_RUBY", False
)
OCR_TIMEOUT_SECONDS = _setting_float("ocr", "timeout_seconds", "OCR_TIMEOUT_SECONDS", 90.0)
OCR_MODE = _setting_str("ocr", "mode", "OCR_MODE", "full").lower() or "full"
OCR_MAX_BATCH_SIZE = _setting_int("ocr", "max_batch_size", "OCR_MAX_BATCH_SIZE", 16)
OCR_WIDTH_BUDGET = _setting_int("ocr", "width_budget", "OCR_WIDTH_BUDGET", 4000)
OCR_NUM_WORKERS = _setting_int("ocr", "num_workers", "OCR_NUM_WORKERS", 1)
OCR_DETECTOR_LIMIT_SIZE = _setting_optional_int(
    "ocr", "detector_limit_size", "OCR_DETECTOR_LIMIT_SIZE"
)
OCR_WORKER_IDLE_SECONDS = _setting_float(
    "ocr", "worker_idle_seconds", "OCR_WORKER_IDLE_SECONDS", 120.0
)
OCR_WORKER_MAX_PAGES = _setting_int("ocr", "worker_max_pages", "OCR_WORKER_MAX_PAGES", 5)
OCR_WORKER_MAX_RSS_MB = _setting_int("ocr", "worker_max_rss_mb", "OCR_WORKER_MAX_RSS_MB", 2048)
OCR_CACHE_DIR = BASE_DIR / ".ocr_cache"
OCR_CACHE_TTL_DAYS = _setting_float("ocr", "cache_ttl_days", "OCR_CACHE_TTL_DAYS", 7.0)
OCR_CACHE_MAX_MB = _setting_float("ocr", "cache_max_mb", "OCR_CACHE_MAX_MB", 100.0)
LATEX_DEFAULT_ENGINE = _setting_str(
    "latex", "default_engine", "LATEX_DEFAULT_ENGINE", "lualatex"
).lower()
LATEX_BIN_DIR = _setting_str("latex", "bin_dir", "LATEX_BIN_DIR", "")
LATEX_DISTRO = _setting_str("latex", "distro", "LATEX_DISTRO", "auto").lower()
LATEX_TIMEOUT_SECONDS = _setting_int("latex", "timeout_seconds", "LATEX_TIMEOUT_SECONDS", 90)
LATEX_MAX_RUNS = _setting_int("latex", "max_runs", "LATEX_MAX_RUNS", 3)
CHKTEX_IGNORE_WARNINGS = _setting_str(
    "latex", "chktex_ignore_warnings", "CHKTEX_IGNORE_WARNINGS", ""
)
TYPST_BIN = _setting_str("typst", "bin", "TYPST_BIN", "")
TYPST_TIMEOUT_SECONDS = _setting_int("typst", "timeout_seconds", "TYPST_TIMEOUT_SECONDS", 60)
LIBREOFFICE_BIN = _setting_str("pptx", "libreoffice_bin", "LIBREOFFICE_BIN", "")
PPTX_RENDER_TIMEOUT_SECONDS = _setting_int(
    "pptx", "render_timeout_seconds", "PPTX_RENDER_TIMEOUT_SECONDS", 90
)
SKILLS_AGENTS_DIR = _setting_str("skills", "dir", "SKILLS_AGENTS_DIR", "")
SKILLS_TRACK_USAGE = _setting_bool("skills", "track_usage", "SKILLS_TRACK_USAGE", True)
SKILLS_DEVICE_NAME = _setting_str("skills", "device_name", "SKILLS_DEVICE_NAME", "")
SKILLS_MAX_CHARS = _setting_int("skills", "max_chars", "SKILLS_MAX_CHARS", 40000)


def skills_agents_dir() -> Path:
    raw = os.getenv("SKILLS_AGENTS_DIR")
    value = raw.strip() if raw is not None else SKILLS_AGENTS_DIR
    if value:
        return Path(value).expanduser().resolve()
    return (Path.home() / ".agents").resolve()


def skills_track_usage() -> bool:
    raw = os.getenv("SKILLS_TRACK_USAGE")
    if raw is not None:
        return raw.strip().lower() in {"1", "true", "yes", "on"}
    return SKILLS_TRACK_USAGE


def skills_device_name() -> str:
    raw = os.getenv("SKILLS_DEVICE_NAME")
    return raw.strip() if raw is not None else SKILLS_DEVICE_NAME


def skills_max_chars() -> int:
    raw = os.getenv("SKILLS_MAX_CHARS")
    if raw is not None and raw.strip():
        return int(raw.strip())
    return SKILLS_MAX_CHARS


JOBS_DIR = BASE_DIR / ".jobs"
JOB_MAX_CONCURRENT = _setting_int("jobs", "max_concurrent", "JOB_MAX_CONCURRENT", 1)
JOB_TTL_HOURS = _setting_float("jobs", "ttl_hours", "JOB_TTL_HOURS", 24.0)
TRANSCRIBE_CACHE_DIR = BASE_DIR / ".transcribe_cache"
TRANSCRIBE_CACHE_TTL_DAYS = _setting_float(
    "whisper", "cache_ttl_days", "TRANSCRIBE_CACHE_TTL_DAYS", 7.0
)
TRANSCRIBE_CACHE_MAX_MB = _setting_float(
    "whisper", "cache_max_mb", "TRANSCRIBE_CACHE_MAX_MB", 50.0
)
WHISPER_DEVICE = _setting_str("whisper", "device", "WHISPER_DEVICE", "auto").lower() or "auto"
WHISPER_COMPUTE_TYPE = (
    _setting_str("whisper", "compute_type", "WHISPER_COMPUTE_TYPE", "auto").lower() or "auto"
)
WHISPER_MODEL = _setting_str("whisper", "model", "WHISPER_MODEL", "small") or "small"
WHISPER_DEFAULT_LANGUAGE = (
    _setting_str("whisper", "default_language", "WHISPER_DEFAULT_LANGUAGE", "ja").lower() or "ja"
)
WHISPER_WORKER_IDLE_SECONDS = _setting_float(
    "whisper", "worker_idle_seconds", "WHISPER_WORKER_IDLE_SECONDS", 60.0
)
SENSITIVE_FILE_PATTERNS = (
    ".mendeley_tokens.json",
    "*mendeley*token*",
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
SENSITIVE_FILE_EXCEPTIONS = frozenset({
    ".env.example",
})


def get_allowed_dirs(
    require_configured: bool = True,
    use_environment: bool = True,
) -> list[Path]:
    workspace = read_local_workspace(LOCAL_CONFIG_FILE)
    if "allowed_dirs" in workspace:
        raw_list = workspace["allowed_dirs"]
    else:
        env_data = dotenv_values(ENV_FILE)
        if "ALLOWED_DIRS" in env_data:
            raw_dirs = env_data.get("ALLOWED_DIRS")
        elif use_environment:
            raw_dirs = os.getenv("ALLOWED_DIRS", "")
        else:
            raw_dirs = ""
        raw_list = [path.strip() for path in (raw_dirs or "").split(";") if path.strip()]
    dirs = [Path(path).expanduser().resolve() for path in raw_list if path.strip()]
    if not dirs and require_configured:
        raise ValueError("ALLOWED_DIRS is not configured in local.toml or .env.")
    return dirs


def get_read_only_dirs(use_environment: bool = False) -> list[Path]:
    workspace = read_local_workspace(LOCAL_CONFIG_FILE)
    if "read_only_dirs" in workspace:
        raw_list = workspace["read_only_dirs"]
    else:
        env_data = dotenv_values(ENV_FILE)
        if "READ_ONLY_DIRS" in env_data:
            raw_dirs = env_data.get("READ_ONLY_DIRS") or ""
        elif use_environment:
            raw_dirs = os.getenv("READ_ONLY_DIRS", "")
        else:
            raw_dirs = ""
        raw_list = [path.strip() for path in raw_dirs.split(";") if path.strip()]
    return [Path(path).expanduser().resolve() for path in raw_list if path.strip()]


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
