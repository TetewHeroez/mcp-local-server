import os
import shutil
from importlib.util import find_spec
from pathlib import Path
from typing import Any

import uvicorn
from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import HTMLResponse, JSONResponse
from starlette.routing import Route

import config
from scripts.tool_flags import DEFAULTS, FLAG_TO_TOML_KEY, write_local_toml
from security import ensure_writable, read_text_file, resolve_safe_path, write_text_file

BASE_DIR = Path(__file__).resolve().parent
UI_HTML = BASE_DIR / "ui.html"

_MODULE_METADATA: tuple[dict[str, Any], ...] = (
    {
        "flag": "ENABLE_WORD_TOOLS",
        "label": "Word (DOCX)",
        "description": "Local Word document outline, reading, editing, academic tables, captions, and creation.",
        "tool_count": 3,
        "requires_sync": True,
    },
    {
        "flag": "ENABLE_PPTX_TOOLS",
        "label": "PowerPoint (PPTX)",
        "description": "Local slide template inspection, reading, non-destructive editing, and slide rendering.",
        "tool_count": 4,
        "requires_sync": True,
    },
    {
        "flag": "ENABLE_LATEX_TOOLS",
        "label": "LaTeX",
        "description": "Citation auditing, chktex linting, biber/bibtex processing, and safe compilation.",
        "tool_count": 4,
        "requires_sync": False,
    },
    {
        "flag": "ENABLE_TYPST_TOOLS",
        "label": "Typst",
        "description": "Sandboxed --root .typ compilation to PDF/PNG/SVG and local font discovery.",
        "tool_count": 2,
        "requires_sync": False,
    },
    {
        "flag": "ENABLE_SKILLS_TOOLS",
        "label": "Agent Skills",
        "description": "Progressive-disclosure reader for ~/.agents/skills with automatic multi-device usage analytics.",
        "tool_count": 3,
        "requires_sync": False,
    },
    {
        "flag": "ENABLE_LOCAL_AI_TOOLS",
        "label": "Local AI (OCR & Whisper)",
        "description": "YomiToku scanned-PDF OCR worker, OCR cache management, and faster-whisper transcription.",
        "tool_count": 2,
        "requires_sync": True,
    },
    {
        "flag": "ENABLE_MENDELEY_TOOLS",
        "label": "Mendeley Library",
        "description": "Cloud reference folders, search, metadata updates, and local DOCX citation audits.",
        "tool_count": 6,
        "requires_sync": False,
    },
)


def _norm_key(path: Path) -> str:
    return os.path.normcase(str(path.expanduser().resolve()))


def _current_workspace() -> tuple[list[Path], list[Path]]:
    allowed = config.get_allowed_dirs(require_configured=False, use_environment=False)
    read_only = config.get_read_only_dirs(use_environment=False)
    return allowed, read_only


def _save_local_config(
    *,
    allowed_dirs: list[Path] | None = None,
    read_only_dirs: list[Path] | None = None,
    tool_flags: dict[str, bool] | None = None,
) -> None:
    current_allowed, current_ro = _current_workspace()
    current_flags = config.get_tool_flags(use_environment=False)
    final_allowed = current_allowed if allowed_dirs is None else allowed_dirs
    final_ro = current_ro if read_only_dirs is None else read_only_dirs
    final_flags = current_flags if tool_flags is None else tool_flags
    write_local_toml(
        config.LOCAL_CONFIG_FILE,
        allowed_dirs=[str(path) for path in final_allowed],
        read_only_dirs=[str(path) for path in final_ro],
        tool_flags=final_flags,
    )


def save_allowed_dirs(dirs: list[Path], read_only_dirs: list[Path] | None = None) -> None:
    _save_local_config(allowed_dirs=dirs, read_only_dirs=read_only_dirs)


def _locate_typst_binary() -> str | None:
    configured = (config.TYPST_BIN or "").strip()
    if configured:
        candidate = Path(configured).expanduser()
        if candidate.is_file():
            return str(candidate.resolve())
        if candidate.is_dir():
            return shutil.which("typst", path=str(candidate))
        return shutil.which(configured)
    return shutil.which("typst")


def _locate_libreoffice_binary() -> str | None:
    configured = (config.LIBREOFFICE_BIN or "").strip()
    if configured:
        candidate = Path(configured).expanduser()
        if candidate.is_file():
            return str(candidate.resolve())
        if candidate.is_dir():
            for exe_name in ("soffice.exe", "soffice", "libreoffice"):
                nested = candidate / exe_name
                if nested.is_file():
                    return str(nested.resolve())
        resolved = shutil.which(configured)
        if resolved:
            return resolved
    for name in ("soffice", "libreoffice"):
        found = shutil.which(name)
        if found:
            return found
    if os.name == "nt":
        for env_key in ("PROGRAMFILES", "PROGRAMFILES(X86)"):
            base = os.environ.get(env_key, "").strip()
            if base:
                candidate = Path(base) / "LibreOffice" / "program" / "soffice.exe"
                if candidate.is_file():
                    return str(candidate.resolve())
        local_app_data = os.environ.get("LOCALAPPDATA", "").strip()
        if local_app_data:
            candidate = Path(local_app_data) / "Programs" / "LibreOffice" / "program" / "soffice.exe"
            if candidate.is_file():
                return str(candidate.resolve())
    return None


def _module_readiness(flag: str, effective_flags: dict[str, bool]) -> tuple[bool, str]:
    if flag == "ENABLE_WORD_TOOLS":
        ready = find_spec("docx") is not None
        return ready, "python-docx installed" if ready else r"Missing python-docx — run .\setup.ps1"
    if flag == "ENABLE_PPTX_TOOLS":
        if find_spec("pptx") is None:
            return False, r"Missing python-pptx — run .\setup.ps1"
        if _locate_libreoffice_binary() is not None:
            return True, "python-pptx & LibreOffice detected"
        return (
            True,
            "python-pptx installed (LibreOffice not found — render_pptx_slides requires soffice or LIBREOFFICE_BIN)",
        )
    if flag == "ENABLE_LOCAL_AI_TOOLS":
        has_ocr = find_spec("yomitoku") is not None
        has_whisper = find_spec("faster_whisper") is not None
        if has_ocr and has_whisper:
            return True, "yomitoku & faster-whisper installed"
        if has_ocr:
            return False, r"Missing faster-whisper — run .\setup.ps1"
        if has_whisper:
            return False, r"Missing yomitoku — run .\setup.ps1"
        return False, r"Missing AI packages — run .\setup.ps1"
    if flag == "ENABLE_LATEX_TOOLS":
        bin_dir = (config.LATEX_BIN_DIR or "").strip() or None
        found = [
            name
            for name in ("lualatex", "xelatex", "pdflatex", "chktex", "biber", "bibtex")
            if shutil.which(name, path=bin_dir) is not None
        ]
        if found:
            return True, "Detected: " + ", ".join(found[:4])
        return False, "No TeX CLI detected (check_bib_refs still works)"
    if flag == "ENABLE_TYPST_TOOLS":
        ready = _locate_typst_binary() is not None
        return (
            ready,
            "typst CLI detected" if ready else "typst CLI not found — install or set TYPST_BIN in .env",
        )
    if flag == "ENABLE_SKILLS_TOOLS":
        skills_dir = config.skills_agents_dir() / "skills"
        if skills_dir.is_dir():
            count = sum(1 for _ in skills_dir.glob("*/SKILL.md"))
            return True, f"Detected {count} skill(s) in {skills_dir}"
        return False, f"Skills directory not found: {skills_dir}"
    if flag == "ENABLE_MENDELEY_TOOLS":
        has_creds = all(config.mendeley_credentials())
        if not has_creds:
            return False, "Set MENDELEY_CLIENT_ID & SECRET in .env"
        if not effective_flags.get("ENABLE_WORD_TOOLS", False):
            return False, "Requires Word (DOCX) module enabled"
        return True, "Credentials configured"
    return True, "Ready"


def _build_tool_flags_payload() -> dict[str, Any]:
    saved_flags = config.get_tool_flags(use_environment=False)
    effective_flags = config.get_tool_flags(use_environment=True)
    modules: list[dict[str, Any]] = []
    for meta in _MODULE_METADATA:
        flag = meta["flag"]
        ready, status_note = _module_readiness(flag, effective_flags)
        modules.append(
            {
                "flag": flag,
                "key": FLAG_TO_TOML_KEY[flag],
                "label": meta["label"],
                "description": meta["description"],
                "tool_count": meta["tool_count"],
                "requires_sync": meta["requires_sync"],
                "enabled": saved_flags[flag],
                "effective_enabled": effective_flags[flag],
                "env_override": flag in os.environ,
                "ready": ready,
                "status_note": status_note,
            }
        )
    return {
        "modules": modules,
        "flags": saved_flags,
        "config_file": config.LOCAL_CONFIG_FILE.name,
        "config_exists": config.LOCAL_CONFIG_FILE.is_file(),
    }


def _build_dirs_payload(dirs: list[Path], read_only_dirs: list[Path]) -> dict[str, Any]:
    return {
        "dirs": [str(directory) for directory in dirs],
        "read_only_dirs": [str(directory) for directory in read_only_dirs],
        "config_file": config.LOCAL_CONFIG_FILE.name,
        "config_exists": config.LOCAL_CONFIG_FILE.is_file(),
    }


def resolve_ui_path(target: str) -> Path:
    return resolve_safe_path(
        target,
        config.get_allowed_dirs(require_configured=False, use_environment=False),
        error_prefix="",
    )


async def index(request: Request) -> HTMLResponse:
    return HTMLResponse(UI_HTML.read_text(encoding="utf-8"))


async def allowed_dirs_handler(request: Request) -> JSONResponse:
    dirs, read_only_dirs = _current_workspace()
    if request.method == "GET":
        return JSONResponse(_build_dirs_payload(dirs, read_only_dirs))

    try:
        data = await request.json()
    except Exception:
        return JSONResponse({"error": "Invalid JSON body."}, status_code=400)
    if not isinstance(data, dict):
        return JSONResponse({"error": "JSON object expected."}, status_code=400)

    raw_path = (data.get("path") or "").strip() if isinstance(data.get("path"), str) else ""
    if not raw_path:
        return JSONResponse({"error": "Directory path cannot be empty."}, status_code=400)

    target = Path(raw_path).expanduser().resolve()
    target_key = _norm_key(target)

    if request.method == "POST":
        if not target.exists() or not target.is_dir():
            return JSONResponse({"error": f"Directory not found: {target}"}, status_code=404)
        read_only_flag = bool(data.get("read_only", False))
        if all(_norm_key(directory) != target_key for directory in dirs):
            dirs.append(target)
        if read_only_flag and all(_norm_key(directory) != target_key for directory in read_only_dirs):
            read_only_dirs.append(target)
        save_allowed_dirs(dirs, read_only_dirs)
        return JSONResponse(_build_dirs_payload(dirs, read_only_dirs))

    if request.method == "PATCH":
        if "read_only" not in data or not isinstance(data["read_only"], bool):
            return JSONResponse({"error": "read_only boolean is required."}, status_code=400)
        if all(_norm_key(directory) != target_key for directory in dirs):
            return JSONResponse({"error": f"Directory is not in allowed_dirs: {target}"}, status_code=404)
        if data["read_only"]:
            if all(_norm_key(directory) != target_key for directory in read_only_dirs):
                read_only_dirs.append(target)
        else:
            read_only_dirs = [directory for directory in read_only_dirs if _norm_key(directory) != target_key]
        save_allowed_dirs(dirs, read_only_dirs)
        return JSONResponse(_build_dirs_payload(dirs, read_only_dirs))

    if request.method == "DELETE":
        remaining = [directory for directory in dirs if _norm_key(directory) != target_key]
        if len(remaining) < 1:
            return JSONResponse({"error": "At least one allowed directory must remain."}, status_code=400)
        read_only_dirs = [directory for directory in read_only_dirs if _norm_key(directory) != target_key]
        save_allowed_dirs(remaining, read_only_dirs)
        return JSONResponse(_build_dirs_payload(remaining, read_only_dirs))

    return JSONResponse({"error": "Method not supported."}, status_code=405)


async def tool_flags_handler(request: Request) -> JSONResponse:
    if request.method == "GET":
        return JSONResponse(_build_tool_flags_payload())

    try:
        data = await request.json()
    except Exception:
        return JSONResponse({"error": "Invalid JSON body."}, status_code=400)
    if not isinstance(data, dict) or not isinstance(data.get("flags"), dict):
        return JSONResponse({"error": "Expected JSON object with a 'flags' dictionary."}, status_code=400)

    updates = data["flags"]
    if not updates:
        return JSONResponse({"error": "No tool flags supplied."}, status_code=400)
    for key, value in updates.items():
        if key not in DEFAULTS:
            return JSONResponse({"error": f"Unsupported tool flag: {key}"}, status_code=400)
        if not isinstance(value, bool):
            return JSONResponse({"error": f"Flag '{key}' must be a boolean."}, status_code=400)

    current_flags = config.get_tool_flags(use_environment=False)
    current_flags.update(updates)
    _save_local_config(tool_flags=current_flags)

    payload = _build_tool_flags_payload()
    sync_required = any(
        module["enabled"] and module["requires_sync"] and not module["ready"]
        for module in payload["modules"]
    )
    payload["restart_required"] = True
    payload["sync_required"] = sync_required
    return JSONResponse(payload)


async def list_dir_handler(request: Request) -> JSONResponse:
    raw_path = request.query_params.get("path", "")
    try:
        target = resolve_ui_path(raw_path)
        if not target.exists() or not target.is_dir():
            return JSONResponse({"error": f"Directory not found: {target}"}, status_code=404)

        parent = None
        if target.parent != target:
            for base in config.get_allowed_dirs(
                require_configured=False,
                use_environment=False,
            ):
                if target.parent.is_relative_to(base):
                    parent = str(target.parent)
                    break

        items = [
            {
                "name": entry.name,
                "type": "dir" if entry.is_dir() else "file",
                "path": str(entry),
            }
            for entry in sorted(target.iterdir(), key=lambda path: (path.is_file(), path.name.lower()))
        ]
        return JSONResponse({"path": str(target), "parent": parent, "items": items})
    except (PermissionError, OSError) as exc:
        return JSONResponse({"error": str(exc)}, status_code=403)


async def file_handler(request: Request) -> JSONResponse:
    if request.method == "GET":
        raw_path = request.query_params.get("path", "")
        try:
            target = resolve_ui_path(raw_path)
            if not target.exists() or not target.is_file():
                return JSONResponse({"error": f"File not found: {target}"}, status_code=404)
            content, _ = read_text_file(target, max_bytes=None)
            return JSONResponse({"path": str(target), "content": content})
        except UnicodeDecodeError:
            return JSONResponse({"error": "Binary files cannot be edited as text."}, status_code=400)
        except (PermissionError, OSError) as exc:
            return JSONResponse({"error": str(exc)}, status_code=403)

    data = await request.json()
    raw_path = (data.get("path") or "").strip()
    content = data.get("content", "")
    try:
        target = resolve_ui_path(raw_path)
        ensure_writable(target)
        target.parent.mkdir(parents=True, exist_ok=True)
        write_text_file(target, content)
        return JSONResponse({"status": "ok", "path": str(target)})
    except (PermissionError, OSError) as exc:
        return JSONResponse({"error": str(exc)}, status_code=403)


app = Starlette(
    routes=[
        Route("/", index, methods=["GET"]),
        Route("/api/allowed-dirs", allowed_dirs_handler, methods=["GET", "POST", "PATCH", "DELETE"]),
        Route("/api/tool-flags", tool_flags_handler, methods=["GET", "POST"]),
        Route("/api/list", list_dir_handler, methods=["GET"]),
        Route("/api/file", file_handler, methods=["GET", "POST"]),
    ]
)

if __name__ == "__main__":
    uvicorn.run(app, host=config.UI_HOST, port=config.UI_PORT)
