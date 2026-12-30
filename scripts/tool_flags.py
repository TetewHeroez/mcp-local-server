"""Module selection and non-secret local.toml configuration shared by bootstrap, UI, and server."""

from __future__ import annotations

import json
import os
import re
import tempfile
import tomllib
from pathlib import Path
from typing import Any

DEFAULTS = {
    "ENABLE_WORD_TOOLS": True,
    "ENABLE_PPTX_TOOLS": False,
    "ENABLE_LOCAL_AI_TOOLS": False,
    "ENABLE_LATEX_TOOLS": False,
    "ENABLE_TYPST_TOOLS": False,
    "ENABLE_SKILLS_TOOLS": False,
    "ENABLE_MENDELEY_TOOLS": True,
}

FLAG_TO_TOML_KEY = {
    "ENABLE_WORD_TOOLS": "word",
    "ENABLE_PPTX_TOOLS": "pptx",
    "ENABLE_LOCAL_AI_TOOLS": "local_ai",
    "ENABLE_LATEX_TOOLS": "latex",
    "ENABLE_TYPST_TOOLS": "typst",
    "ENABLE_SKILLS_TOOLS": "skills",
    "ENABLE_MENDELEY_TOOLS": "mendeley",
}

TOML_KEY_TO_FLAG = {toml_key: flag for flag, toml_key in FLAG_TO_TOML_KEY.items()}


def parse_flag(name: str, raw: str | bool | None) -> bool:
    if isinstance(raw, bool):
        return raw
    if raw is None:
        return DEFAULTS.get(name, False)
    if not isinstance(raw, str):
        raise ValueError(f"Invalid {name}: expected boolean or 1/0, true/false, yes/no, on/off.")
    value = raw.strip().lower()
    if not value:
        return DEFAULTS.get(name, False)
    if value in {"1", "true", "yes", "on"}:
        return True
    if value in {"0", "false", "no", "off"}:
        return False
    raise ValueError(f"Invalid {name}: expected 1/0, true/false, yes/no or on/off.")


def read_dotenv_values(path: Path) -> dict[str, str]:
    if not path.is_file():
        return {}
    values: dict[str, str] = {}
    for line in path.read_text(encoding="utf-8-sig").splitlines():
        stripped = line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        key, separator, value = line.partition("=")
        if not separator:
            continue
        key = key.strip().removeprefix("export ").strip().strip("'")
        if not key:
            continue
        value = value.strip()
        if value.startswith(("'", '"')):
            quoted = re.fullmatch(r"""(['"])(.*?)\1\s*(?:#.*)?""", value)
            if not quoted:
                raise ValueError(f"Invalid quote in {key}.")
            value = quoted.group(2)
        else:
            value = re.sub(r"\s+#.*$", "", value)
        values[key] = value
    return values


def load_local_toml(path: Path) -> dict[str, Any]:
    if not path.is_file():
        return {}
    with path.open("rb") as handle:
        data = tomllib.load(handle)
    if not isinstance(data, dict):
        raise ValueError(f"Invalid local configuration file: {path.name}")
    return data


def read_local_tool_flags(path: Path) -> dict[str, bool]:
    data = load_local_toml(path)
    tools_section = data.get("tools")
    if tools_section is None:
        return {}
    if not isinstance(tools_section, dict):
        raise ValueError(f"Invalid [tools] section in {path.name}: expected a table.")
    parsed: dict[str, bool] = {}
    for flag_name, toml_key in FLAG_TO_TOML_KEY.items():
        if toml_key in tools_section:
            parsed[flag_name] = parse_flag(flag_name, tools_section[toml_key])
    return parsed


def read_local_workspace(path: Path) -> dict[str, list[str]]:
    data = load_local_toml(path)
    workspace = data.get("workspace")
    if workspace is None:
        return {}
    if not isinstance(workspace, dict):
        raise ValueError(f"Invalid [workspace] section in {path.name}: expected a table.")
    result: dict[str, list[str]] = {}
    for key in ("allowed_dirs", "read_only_dirs"):
        if key not in workspace:
            continue
        raw = workspace[key]
        if not isinstance(raw, list) or not all(isinstance(item, str) for item in raw):
            raise ValueError(f"Invalid [workspace].{key} in {path.name}: expected a list of paths.")
        result[key] = [item.strip() for item in raw if item.strip()]
    return result


def resolve_tool_flags(
    local_toml_path: Path,
    env_path: Path,
    *,
    use_environment: bool = True,
) -> dict[str, bool]:
    local_flags = read_local_tool_flags(local_toml_path)
    dotenv_values = read_dotenv_values(env_path)
    resolved: dict[str, bool] = {}
    for flag_name in DEFAULTS:
        if use_environment and flag_name in os.environ:
            resolved[flag_name] = parse_flag(flag_name, os.environ[flag_name])
        elif flag_name in local_flags:
            resolved[flag_name] = local_flags[flag_name]
        elif flag_name in dotenv_values:
            resolved[flag_name] = parse_flag(flag_name, dotenv_values[flag_name])
        else:
            resolved[flag_name] = DEFAULTS[flag_name]
    return resolved


def _toml_str(value: str) -> str:
    return json.dumps(value, ensure_ascii=False)


def _format_string_list(key: str, items: list[str]) -> list[str]:
    if not items:
        return [f"{key} = []"]
    lines = [f"{key} = ["]
    for item in items:
        lines.append(f"    {_toml_str(item)},")
    lines.append("]")
    return lines


def format_local_toml(
    *,
    allowed_dirs: list[str],
    read_only_dirs: list[str],
    tool_flags: dict[str, bool],
) -> str:
    lines = [
        "# Local non-secret configuration for mcp-local-server (gitignored).",
        "# Managed by the local Web UI (ui.py) or edited manually.",
        "# Precedence: process environment > local.toml > .env > built-in defaults.",
        "",
        "[workspace]",
        *_format_string_list("allowed_dirs", allowed_dirs),
        *_format_string_list("read_only_dirs", read_only_dirs),
        "",
        "[tools]",
    ]
    for flag_name, toml_key in FLAG_TO_TOML_KEY.items():
        enabled = parse_flag(flag_name, tool_flags.get(flag_name, DEFAULTS[flag_name]))
        lines.append(f"{toml_key} = {'true' if enabled else 'false'}")
    lines.append("")
    return "\n".join(lines)


def write_local_toml(
    path: Path,
    *,
    allowed_dirs: list[str],
    read_only_dirs: list[str],
    tool_flags: dict[str, bool],
) -> None:
    content = format_local_toml(
        allowed_dirs=allowed_dirs,
        read_only_dirs=read_only_dirs,
        tool_flags=tool_flags,
    )
    # Round-trip validate generated TOML before publishing.
    tomllib.loads(content)
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary_path: Path | None = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w",
            encoding="utf-8",
            newline="\n",
            dir=path.parent,
            prefix=f".{path.name}.",
            suffix=".tmp",
            delete=False,
        ) as handle:
            temporary_path = Path(handle.name)
            handle.write(content)
        temporary_path.replace(path)
    finally:
        if temporary_path is not None and temporary_path.exists():
            try:
                temporary_path.unlink()
            except OSError:
                pass
