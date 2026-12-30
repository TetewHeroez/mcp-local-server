from __future__ import annotations

import json
import os
import re
import socket
import tempfile
import threading
from collections import Counter, defaultdict
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from fastmcp import FastMCP

import config
import security
from tools.shared.safe_io import is_link, windows_reserved

_FRONTMATTER_RE = re.compile(r"^---(?:\r?\n)(.*?)(?:\r?\n)---(?:\r?\n|$)", re.DOTALL)
_DESC_KEY_RE = re.compile(r"^description\s*:\s*(.*)$")
_SKILL_NAME_RE = re.compile(r"^[A-Za-z0-9._-]+$")
_BLOCK_INDICATORS = {"|", "|-", "|+", ">", ">-", ">+", ""}
_REFERENCE_DIR_NAMES = ("references", "reference")
_USAGE_LOCK = threading.Lock()
_MIN_MAX_CHARS = 1000
_MAX_REFERENCE_LIST = 30


def _sanitize_device(name: str) -> str:
    cleaned = re.sub(r"[^A-Za-z0-9._-]+", "-", name.strip()).strip("-")
    return cleaned or "unknown"


def _parse_frontmatter_description(text: str) -> str:
    match = _FRONTMATTER_RE.match(text)
    if not match:
        return ""
    lines = match.group(1).splitlines()
    for i, line in enumerate(lines):
        found = _DESC_KEY_RE.match(line)
        if not found:
            continue
        raw_val = found.group(1).strip()
        if raw_val in _BLOCK_INDICATORS:
            j = i + 1
            parts: list[str] = []
            while j < len(lines):
                nxt = lines[j]
                if nxt.startswith(" ") or nxt.startswith("\t"):
                    stripped = nxt.strip()
                    if stripped:
                        parts.append(stripped)
                    j += 1
                elif nxt.strip() == "":
                    k = j + 1
                    while k < len(lines) and lines[k].strip() == "":
                        k += 1
                    if k < len(lines) and (lines[k].startswith(" ") or lines[k].startswith("\t")):
                        j = k
                    else:
                        break
                else:
                    break
            return " ".join(" ".join(parts).split())
        val = raw_val
        if len(val) >= 2 and val[0] == '"' and val[-1] == '"':
            try:
                val = json.loads(val)
            except json.JSONDecodeError:
                val = val[1:-1]
        elif len(val) >= 2 and val[0] == "'" and val[-1] == "'":
            val = val[1:-1].replace("''", "'")
        return " ".join(str(val).split())
    return ""


def _validate_path_parts(target: Path) -> None:
    for part in target.parts:
        if part == target.anchor:
            continue
        if part.casefold() == ".git":
            raise PermissionError("Direct access to Git metadata is denied.")
        if os.name == "nt" and (":" in part or part.endswith((" ", ".")) or windows_reserved(part)):
            raise PermissionError("Invalid Windows path component.")
        security.ensure_not_sensitive(Path(part))


def _resolve_contained(base: Path, candidate: Path) -> Path:
    _validate_path_parts(candidate)
    if is_link(candidate):
        raise PermissionError("Symbolic link targets are denied.")
    resolved = security.resolve_safe_path(
        str(candidate),
        allowed_dirs=[base.resolve()],
        require_writable=False,
    )
    security.ensure_not_git_metadata(resolved)
    for component in (resolved, *resolved.parents):
        if component == base.resolve().parent:
            break
        security.ensure_not_sensitive(component)
    return resolved


def _resolve_skill_dir(skills_dir: Path, name: str) -> Path:
    cleaned = name.strip()
    if not cleaned or not _SKILL_NAME_RE.fullmatch(cleaned) or cleaned in {".", ".."}:
        raise ValueError(f"Invalid skill name: {name!r}")
    candidate = skills_dir / cleaned
    resolved = _resolve_contained(skills_dir, candidate)
    if resolved == skills_dir.resolve():
        raise ValueError(f"Invalid skill name: {name!r}")
    return resolved


def _resolve_skill_file(skill_dir: Path, resource_path: str | None) -> Path:
    if resource_path is None or not resource_path.strip():
        candidate = skill_dir / "SKILL.md"
    else:
        rel = Path(resource_path.strip())
        if rel.is_absolute():
            raise ValueError("resource_path must be relative to the skill directory.")
        candidate = skill_dir / rel
    return _resolve_contained(skill_dir, candidate)


def _list_reference_files(skill_dir: Path, limit: int = _MAX_REFERENCE_LIST) -> list[str]:
    found: list[str] = []
    skill_resolved = skill_dir.resolve()
    for folder_name in _REFERENCE_DIR_NAMES:
        ref_dir = skill_dir / folder_name
        if not ref_dir.is_dir() or is_link(ref_dir):
            continue
        for path in sorted(ref_dir.rglob("*")):
            if not path.is_file() or is_link(path):
                continue
            try:
                resolved = _resolve_contained(skill_resolved, path)
            except (PermissionError, ValueError, OSError):
                continue
            found.append(resolved.relative_to(skill_resolved).as_posix())
            if len(found) >= limit:
                return found
    return found


def _write_usage_atomic(log_file: Path, line: str) -> None:
    log_file.parent.mkdir(parents=True, exist_ok=True)
    existing = ""
    if log_file.is_file():
        existing = log_file.read_text(encoding="utf-8")
        if existing and not existing.endswith("\n"):
            existing += "\n"
    payload = existing + line + "\n"
    temp_path: Path | None = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w",
            encoding="utf-8",
            newline="\n",
            dir=log_file.parent,
            prefix=f".{log_file.name}.",
            suffix=".tmp",
            delete=False,
        ) as handle:
            temp_path = Path(handle.name)
            handle.write(payload)
        if is_link(log_file) or is_link(temp_path):
            raise PermissionError("Symbolic link targets are denied.")
        temp_path.replace(log_file)
    finally:
        if temp_path is not None and temp_path.exists():
            try:
                temp_path.unlink()
            except OSError:
                pass


def _record_usage(agents_dir: Path, skill: str, note: str = "") -> dict[str, Any]:
    if not config.skills_track_usage():
        return {"tracked": False, "reason": "tracking_disabled"}
    device = _sanitize_device(config.skills_device_name() or socket.gethostname())
    usage_dir = agents_dir / "usage"
    try:
        if config.is_path_read_only(usage_dir):
            return {"tracked": False, "reason": "usage_dir_read_only"}
        log_file = _resolve_contained(usage_dir, usage_dir / f"{device}.jsonl")
        record: dict[str, Any] = {
            "ts": datetime.now(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z"),
            "skill": skill,
            "device": device,
            "source": "mcp",
        }
        if note.strip():
            record["note"] = note.strip()
        serialized = json.dumps(record, ensure_ascii=False)
        with _USAGE_LOCK:
            _write_usage_atomic(log_file, serialized)
        return {"tracked": True, "device": device, "log_file": str(log_file)}
    except Exception as exc:
        return {"tracked": False, "reason": str(exc)}


def _installed_skills(skills_dir: Path) -> list[str]:
    if not skills_dir.is_dir():
        return []
    names: list[str] = []
    for skill_md in sorted(skills_dir.glob("*/SKILL.md")):
        if is_link(skill_md.parent) or is_link(skill_md):
            continue
        names.append(skill_md.parent.name)
    return names


def list_skills(query: str = "") -> dict[str, Any]:
    """List available local agent skills from the configured .agents/skills directory with their short trigger descriptions."""
    if not isinstance(query, str):
        raise ValueError("query must be a string.")
    agents_dir = config.skills_agents_dir()
    skills_dir = agents_dir / "skills"
    if not skills_dir.is_dir():
        return {
            "skills_dir": str(skills_dir),
            "query": query,
            "count": 0,
            "skills": [],
            "error": "Skills directory not found.",
        }

    needle = query.strip().casefold()
    items: list[dict[str, Any]] = []
    for skill_md in sorted(skills_dir.glob("*/SKILL.md")):
        skill_dir = skill_md.parent
        if is_link(skill_dir) or is_link(skill_md):
            continue
        name = skill_dir.name
        try:
            resolved_md = _resolve_contained(skills_dir, skill_md)
            text, _ = security.read_text_file(resolved_md)
        except (PermissionError, ValueError, UnicodeDecodeError, OSError):
            continue
        desc = _parse_frontmatter_description(text)
        if needle and needle not in name.casefold() and needle not in desc.casefold():
            continue
        items.append(
            {
                "name": name,
                "description": desc,
                "has_references": bool(_list_reference_files(skill_dir, limit=1)),
            }
        )

    return {
        "skills_dir": str(skills_dir),
        "query": query,
        "count": len(items),
        "skills": items,
    }


def get_skill(
    name: str,
    resource_path: str | None = None,
    track: bool = True,
    max_chars: int | None = None,
) -> dict[str, Any]:
    """Read the full SKILL.md instructions (or a relative reference file inside the skill folder) and automatically log usage for multi-device analytics."""
    if not isinstance(name, str) or not name.strip():
        raise ValueError("name must be a non-empty string.")
    if resource_path is not None and not isinstance(resource_path, str):
        raise ValueError("resource_path must be a string or null.")
    if not isinstance(track, bool):
        raise ValueError("track must be a boolean.")
    configured_max = max(_MIN_MAX_CHARS, config.skills_max_chars())
    if max_chars is None:
        bound = configured_max
    else:
        if isinstance(max_chars, bool) or not isinstance(max_chars, int) or max_chars < _MIN_MAX_CHARS:
            raise ValueError(f"max_chars must be an integer >= {_MIN_MAX_CHARS}.")
        bound = min(max_chars, configured_max)

    agents_dir = config.skills_agents_dir()
    skills_dir = agents_dir / "skills"
    if not skills_dir.is_dir():
        return {"error": f"Skills directory not found: {skills_dir}"}

    skill_dir = _resolve_skill_dir(skills_dir, name)
    if not skill_dir.is_dir():
        return {"error": f"Skill not found: {name.strip()}"}

    target = _resolve_skill_file(skill_dir, resource_path)
    if not target.is_file():
        return {"error": f"File not found for skill '{name.strip()}': {target.name}"}

    try:
        content, _ = security.read_text_file(target)
    except UnicodeDecodeError:
        return {"error": f"Target file is not UTF-8 text: {target.name}"}

    total_chars = len(content)
    truncated = total_chars > bound
    if truncated:
        content = content[:bound]

    is_main_skill = resource_path is None or not resource_path.strip()
    tracking: dict[str, Any] = {"tracked": False, "reason": "skipped"}
    if track and is_main_skill:
        tracking = _record_usage(agents_dir, skill=name.strip())

    return {
        "name": name.strip(),
        "file": target.relative_to(skill_dir.resolve()).as_posix(),
        "truncated": truncated,
        "returned_chars": len(content),
        "total_chars": total_chars,
        "references": _list_reference_files(skill_dir),
        "tracking": tracking,
        "content": content,
    }


def skill_usage_report(days: int | None = None) -> dict[str, Any]:
    """Aggregate multi-device skill usage counts from .agents/usage/*.jsonl and list installed skills with zero recorded usage."""
    if days is not None:
        if isinstance(days, bool) or not isinstance(days, int) or days < 1:
            raise ValueError("days must be a positive integer or null.")

    agents_dir = config.skills_agents_dir()
    skills_dir = agents_dir / "skills"
    usage_dir = agents_dir / "usage"
    cutoff = datetime.now(timezone.utc) - timedelta(days=days) if days is not None else None

    events: list[dict[str, Any]] = []
    if usage_dir.is_dir() and not is_link(usage_dir):
        for path in sorted(usage_dir.glob("*.jsonl")):
            if not path.is_file() or is_link(path):
                continue
            try:
                resolved = _resolve_contained(usage_dir, path)
                raw_text, _ = security.read_text_file(resolved)
            except (PermissionError, ValueError, UnicodeDecodeError, OSError):
                continue
            for line in raw_text.splitlines():
                stripped = line.strip()
                if not stripped:
                    continue
                try:
                    item = json.loads(stripped)
                except json.JSONDecodeError:
                    continue
                if not isinstance(item, dict):
                    continue
                if cutoff is not None:
                    ts_raw = item.get("ts", "")
                    if not isinstance(ts_raw, str):
                        continue
                    try:
                        ts = datetime.fromisoformat(ts_raw.replace("Z", "+00:00"))
                    except ValueError:
                        continue
                    if ts < cutoff:
                        continue
                events.append(item)

    totals: Counter[str] = Counter()
    by_device: dict[str, Counter[str]] = defaultdict(Counter)
    by_source: Counter[str] = Counter()
    last_used: dict[str, str] = {}
    for ev in events:
        skill = ev.get("skill", "")
        if not isinstance(skill, str) or not skill:
            continue
        dev = str(ev.get("device", "unknown"))
        src = str(ev.get("source", "unknown"))
        ts = str(ev.get("ts", ""))
        totals[skill] += 1
        by_device[skill][dev] += 1
        by_source[src] += 1
        if ts and ts > last_used.get(skill, ""):
            last_used[skill] = ts

    installed = _installed_skills(skills_dir)
    unused = [name for name in installed if totals[name] == 0]
    ranked = [
        {
            "skill": skill,
            "total": count,
            "devices": dict(sorted(by_device[skill].items())),
            "last_used": last_used.get(skill, ""),
        }
        for skill, count in totals.most_common()
    ]
    return {
        "agents_dir": str(agents_dir),
        "total_events": len(events),
        "window_days": days,
        "by_source": dict(sorted(by_source.items())),
        "skills": ranked,
        "unused_installed_skills": unused,
    }


def register_skills_tools(mcp: FastMCP) -> None:
    from tools.shared.annotations import READ_ONLY_LOCAL

    mcp.tool(description=list_skills.__doc__, annotations=READ_ONLY_LOCAL)(list_skills)
    mcp.tool(description=get_skill.__doc__, annotations=READ_ONLY_LOCAL)(get_skill)
    mcp.tool(description=skill_usage_report.__doc__, annotations=READ_ONLY_LOCAL)(skill_usage_report)
