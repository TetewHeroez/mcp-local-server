import os
from pathlib import Path
import uvicorn
from dotenv import dotenv_values, set_key
from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import HTMLResponse, JSONResponse
from starlette.routing import Route

BASE_DIR = Path(__file__).resolve().parent
ENV_FILE = BASE_DIR / ".env"
UI_HTML = BASE_DIR / "ui.html"
UI_HOST = os.getenv("UI_HOST", "127.0.0.1")
UI_PORT = int(os.getenv("UI_PORT", "8001"))


def get_allowed_dirs() -> list[Path]:
    env_data = dotenv_values(ENV_FILE)
    raw_dirs = env_data.get("ALLOWED_DIRS") or ""
    return [
        Path(p.strip()).resolve()
        for p in raw_dirs.split(";")
        if p.strip()
    ]


def save_allowed_dirs(dirs: list[Path]) -> None:
    value = ";".join(str(d) for d in dirs)
    set_key(str(ENV_FILE), "ALLOWED_DIRS", value, quote_mode="never")


def resolve_safe_path(target: str) -> Path:
    resolved = Path(target).expanduser().resolve()
    for base in get_allowed_dirs():
        if resolved.is_relative_to(base):
            return resolved
    raise PermissionError(f"Path di luar folder izin: {resolved}")


async def index(request: Request) -> HTMLResponse:
    return HTMLResponse(UI_HTML.read_text(encoding="utf-8"))


async def allowed_dirs_handler(request: Request) -> JSONResponse:
    if request.method == "GET":
        return JSONResponse({"dirs": [str(d) for d in get_allowed_dirs()]})

    data = await request.json()
    raw_path = (data.get("path") or "").strip()
    if not raw_path:
        return JSONResponse({"error": "Path folder tidak boleh kosong."}, status_code=400)

    target = Path(raw_path).expanduser().resolve()
    dirs = get_allowed_dirs()

    if request.method == "POST":
        if not target.exists() or not target.is_dir():
            return JSONResponse({"error": f"Folder tidak ditemukan: {target}"}, status_code=404)
        if target not in dirs:
            dirs.append(target)
            save_allowed_dirs(dirs)
        return JSONResponse({"dirs": [str(d) for d in dirs]})

    if request.method == "DELETE":
        if len(dirs) <= 1:
            return JSONResponse({"error": "Minimal harus ada satu folder izin."}, status_code=400)
        dirs = [d for d in dirs if d != target]
        save_allowed_dirs(dirs)
        return JSONResponse({"dirs": [str(d) for d in dirs]})

    return JSONResponse({"error": "Method tidak didukung."}, status_code=405)


async def list_dir_handler(request: Request) -> JSONResponse:
    raw_path = request.query_params.get("path", "")
    try:
        target = resolve_safe_path(raw_path)
        if not target.exists() or not target.is_dir():
            return JSONResponse({"error": f"Direktori tidak ditemukan: {target}"}, status_code=404)

        parent = None
        if target.parent != target:
            for base in get_allowed_dirs():
                if target.parent.is_relative_to(base):
                    parent = str(target.parent)
                    break

        items = [
            {
                "name": entry.name,
                "type": "dir" if entry.is_dir() else "file",
                "path": str(entry),
            }
            for entry in sorted(target.iterdir(), key=lambda p: (p.is_file(), p.name.lower()))
        ]
        return JSONResponse({"path": str(target), "parent": parent, "items": items})
    except (PermissionError, OSError) as exc:
        return JSONResponse({"error": str(exc)}, status_code=403)


async def file_handler(request: Request) -> JSONResponse:
    if request.method == "GET":
        raw_path = request.query_params.get("path", "")
        try:
            target = resolve_safe_path(raw_path)
            if not target.exists() or not target.is_file():
                return JSONResponse({"error": f"File tidak ditemukan: {target}"}, status_code=404)
            content = target.read_text(encoding="utf-8-sig")
            return JSONResponse({"path": str(target), "content": content})
        except UnicodeDecodeError:
            return JSONResponse({"error": "File biner tidak dapat diedit sebagai teks."}, status_code=400)
        except (PermissionError, OSError) as exc:
            return JSONResponse({"error": str(exc)}, status_code=403)

    data = await request.json()
    raw_path = (data.get("path") or "").strip()
    content = data.get("content", "")
    try:
        target = resolve_safe_path(raw_path)
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(content, encoding="utf-8")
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