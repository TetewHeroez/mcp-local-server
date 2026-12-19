import sys
from pathlib import Path
from runpy import run_path


def main() -> None:
    project_root = Path(__file__).resolve().parents[2]
    server_file = project_root / "server.py"
    if not server_file.is_file():
        raise FileNotFoundError(f"File server tidak ditemukan: {server_file}")
    if str(project_root) not in sys.path:
        sys.path.insert(0, str(project_root))
    run_path(str(server_file), run_name="__main__")
