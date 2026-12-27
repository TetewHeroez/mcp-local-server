"""Synchronize the project's optional dependencies before the server starts."""

import argparse
import os
import re
import subprocess
import sys
from pathlib import Path

if __package__:
    from .tool_flags import DEFAULTS, parse_flag
else:
    from tool_flags import DEFAULTS, parse_flag


ROOT = Path(__file__).resolve().parents[1]


def read_flags(path: Path) -> dict[str, bool]:
    values = {}
    for line in path.read_text(encoding="utf-8-sig").splitlines():
        key, separator, value = line.partition("=")
        key = key.strip().removeprefix("export ").strip().strip("'")
        if key in DEFAULTS and separator:
            value = value.strip()
            if value.startswith(("'", '"')):
                quoted = re.fullmatch(r"""(['"])(.*?)\1\s*(?:#.*)?""", value)
                if not quoted:
                    raise ValueError(f"Invalid quote in {key}.")
                value = quoted.group(2)
            else:
                value = re.sub(r"\s+#.*$", "", value)
            values[key] = value
    return {key: parse_flag(key, os.getenv(key, values.get(key))) for key in DEFAULTS}


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--dev", action="store_true", help="Include the test dependencies.")
    parser.add_argument("--dry-run", action="store_true", help="Preview commands without making changes.")
    parser.add_argument("--prune-cache", action="store_true", help="Prune the uv cache after a successful sync.")
    args = parser.parse_args(argv)

    try:
        flags = read_flags(ROOT / ".env")
    except FileNotFoundError:
        parser.error("Missing .env. Copy .env.example to .env and configure the tool flags first.")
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
