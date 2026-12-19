from pathlib import Path

import uvicorn
from dotenv import set_key
from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import HTMLResponse, JSONResponse
from starlette.routing import Route

from config import ENV_FILE, UI_HOST, UI_PORT, get_allowed_dirs
from security import ensure_writable, read_text_file, resolve_safe_path, write_text_file

BASE_DIR = Path(__file__).resolve().parent
UI_HTML = BASE_DIR / "ui.html"


def save_allowed_dirs(dirs: list[Path]) -> None:
    value = ";".join(str(directory) for directory in dirs)
    set_key(str(ENV_FILE), "ALLOWED_DIRS", value, quote_mode="never")


def resolve_ui_path(target: str) -> Path:
    return resolve_safe_path(
        target,
        get_allowed_dirs(require_configured=False, use_environment=False),
        error_prefix="",
    )


async def index(request: Request) -> HTMLResponse:
    return HTMLResponse(UI_HTML.read_text(encoding="utf-8"))


async def allowed_dirs_handler(request: Request) -> JSONResponse:
    if request.method == "GET":
        return JSONResponse({
            "dirs": [
                str(directory)
                for directory in get_allowed_dirs(
                    require_configured=False,
                    use_environment=False,
                )
            ]
        })

    data = await request.json()
    raw_path = (data.get("path") or "").strip()
    if not raw_path:
        return JSONResponse({"error": "Directory path cannot be empty."}, status_code=400)

    target = Path(raw_path).expanduser().resolve()
    dirs = get_allowed_dirs(require_configured=False, use_environment=False)

    if request.method == "POST":
        if not target.exists() or not target.is_dir():
            return JSONResponse({"error": f"Directory not found: {target}"}, status_code=404)
        if target not in dirs:
            dirs.append(target)
            save_allowed_dirs(dirs)
        return JSONResponse({"dirs": [str(directory) for directory in dirs]})

    if request.method == "DELETE":
        if len(dirs) <= 1:
            return JSONResponse({"error": "At least one allowed directory must remain."}, status_code=400)
        dirs = [directory for directory in dirs if directory != target]
        save_allowed_dirs(dirs)
        return JSONResponse({"dirs": [str(directory) for directory in dirs]})

    return JSONResponse({"error": "Method not supported."}, status_code=405)


async def list_dir_handler(request: Request) -> JSONResponse:
    raw_path = request.query_params.get("path", "")
    try:
        target = resolve_ui_path(raw_path)
        if not target.exists() or not target.is_dir():
            return JSONResponse({"error": f"Directory not found: {target}"}, status_code=404)

        parent = None
        if target.parent != target:
            for base in get_allowed_dirs(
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
        Route("/api/allowed-dirs", allowed_dirs_handler, methods=["GET", "POST", "DELETE"]),
        Route("/api/list", list_dir_handler, methods=["GET"]),
        Route("/api/file", file_handler, methods=["GET", "POST"]),
    ]
)

if __name__ == "__main__":
    uvicorn.run(app, host=UI_HOST, port=UI_PORT)
