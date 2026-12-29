"""Synchronize the project's optional dependencies before the server starts."""

import argparse
import subprocess
import sys
from pathlib import Path

if __package__:
    from .tool_flags import resolve_tool_flags
else:
    from tool_flags import resolve_tool_flags


ROOT = Path(__file__).resolve().parents[1]


def read_flags(
    env_path: Path,
    local_toml_path: Path | None = None,
) -> dict[str, bool]:
    local_path = local_toml_path if local_toml_path is not None else env_path.parent / "local.toml"
    if not env_path.is_file() and not local_path.is_file():
        raise FileNotFoundError(str(env_path))
    return resolve_tool_flags(local_path, env_path, use_environment=True)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--dev", action="store_true", help="Include the test dependencies.")
    parser.add_argument("--dry-run", action="store_true", help="Preview commands without making changes.")
    parser.add_argument("--prune-cache", action="store_true", help="Prune the uv cache after a successful sync.")
    args = parser.parse_args(argv)

    try:
        flags = read_flags(ROOT / ".env", ROOT / "local.toml")
    except FileNotFoundError:
        parser.error(
            "Missing .env and local.toml. Copy .env.example to .env (or configure local.toml via the UI) first."
        )
    except (OSError, ValueError) as exc:
        parser.error(str(exc))

    for key, enabled in flags.items():
        print(f"{key}={str(enabled).lower()}")
    sync = ["uv", "sync"]
    if flags["ENABLE_WORD_TOOLS"]:
        sync.extend(["--extra", "word"])
    if flags["ENABLE_PPTX_TOOLS"]:
        sync.extend(["--extra", "pptx"])
    if flags["ENABLE_LOCAL_AI_TOOLS"]:
        sync.extend(["--extra", "ai"])
    if args.dev:
        sync.extend(["--extra", "dev"])
    commands = [sync]
    if args.prune_cache:
        commands.append(["uv", "cache", "prune"])
    for command in commands:
        print(" ".join(command), flush=True)
        if args.dry_run:
            continue
        try:
            subprocess.run(command, cwd=ROOT, check=True)
        except FileNotFoundError:
            parser.error("uv was not found. Install uv and reopen your terminal.")
        except subprocess.CalledProcessError as exc:
            return exc.returncode
    return 0


if __name__ == "__main__":
    sys.exit(main())
