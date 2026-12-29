import asyncio
import os
import re
import subprocess
import sys
import time
from pathlib import Path, PurePosixPath, PureWindowsPath
from typing import Any, Literal

from fastmcp import FastMCP

from config import get_allowed_dirs
from security import ensure_not_git_metadata, ensure_not_sensitive, resolve_safe_path
from tools.system.jobs import (
    JobContext,
    get_job_manager,
    terminate_process_tree_by_pid,
    track_worker,
)

TracebackMode = Literal["short", "line", "no", "auto"]

_VALID_TB_MODES = frozenset({"short", "line", "no", "auto"})
_DEFAULT_TIMEOUT_SECONDS = 120
_MAX_TIMEOUT_SECONDS = 300
_MAX_OUTPUT_CHARS = 15000
_MAX_TARGETS = 50
_MAX_KEYWORD_LEN = 200
_MAX_NODE_SUFFIX_LEN = 300

_FORBIDDEN_SHELL_CHARS = frozenset({
    "&",
    "|",
    ";",
    "<",
    ">",
    "^",
    "%",
    "!",
    "`",
    "$",
    "\r",
    "\n",
    "\x00",
    '"',
    "'",
})

_NODE_SUFFIX_PATTERN = re.compile(r"^[A-Za-z0-9_.\-\[\], :/@()+]+$")
_WINDOWS_DRIVE_PREFIX = re.compile(r"^[A-Za-z]:")
_PATH_SPLIT_PATTERN = re.compile(r"[/\\]")

_ALLOWED_ENV_VARS = (
    "PATH",
    "PATHEXT",
    "SYSTEMROOT",
    "COMSPEC",
    "TEMP",
    "TMP",
    "USERPROFILE",
    "APPDATA",
    "LOCALAPPDATA",
    "HOMEDRIVE",
    "HOMEPATH",
)


def _validate_timeout(timeout_seconds: int | None) -> int:
    timeout = _DEFAULT_TIMEOUT_SECONDS if timeout_seconds is None else timeout_seconds
    if (
        isinstance(timeout, bool)
        or not isinstance(timeout, int)
        or not 1 <= timeout <= _MAX_TIMEOUT_SECONDS
    ):
        raise ValueError(
            f"timeout_seconds must be an integer between 1 and {_MAX_TIMEOUT_SECONDS}."
        )
    return timeout


def _validate_cwd(cwd: str) -> Path:
    if not isinstance(cwd, str) or not cwd.strip() or cwd.startswith("-") or "\x00" in cwd:
        raise ValueError("cwd must be a non-empty directory path that does not start with '-'.")
    resolved = resolve_safe_path(cwd, require_writable=True)
    ensure_not_git_metadata(resolved)
    if not resolved.exists() or not resolved.is_dir():
        raise FileNotFoundError(f"Project directory not found: {resolved}")
    allowed_base: Path | None = None
    for base in get_allowed_dirs():
        if resolved.is_relative_to(base):
            allowed_base = base
            break
    if allowed_base is None:
        raise PermissionError(f"Access denied. Path is outside the allowed directories: {resolved}")
    current = resolved
    while True:
        ensure_not_sensitive(current)
        if current == allowed_base:
            break
        current = current.parent
    return resolved


def _validate_target(raw_target: str, cwd: Path) -> str:
    if not isinstance(raw_target, str) or not raw_target.strip():
        raise ValueError("Each target must be a non-empty string.")
    target = raw_target.strip()
    if target.startswith("-"):
        raise ValueError(f"Target must not start with '-': {raw_target!r}")
    if any(ch in _FORBIDDEN_SHELL_CHARS for ch in target):
        raise ValueError(f"Forbidden shell metacharacter in target: {raw_target!r}")

    path_part, sep, node_suffix = target.partition("::")
    if not path_part:
        raise ValueError(f"Target is missing a file or directory path: {raw_target!r}")
    if sep:
        if (
            not node_suffix
            or len(node_suffix) > _MAX_NODE_SUFFIX_LEN
            or not _NODE_SUFFIX_PATTERN.fullmatch(node_suffix)
        ):
            raise ValueError(f"Invalid pytest node selector in target: {raw_target!r}")

    if any(part == ".." for part in _PATH_SPLIT_PATTERN.split(path_part)):
        raise ValueError(f"Path traversal is not allowed in target: {raw_target!r}")
    if path_part.startswith("~"):
        raise PermissionError(f"Home-relative paths are not allowed in target: {raw_target!r}")

    is_win_abs = PureWindowsPath(path_part).is_absolute()
    is_posix_abs = PurePosixPath(path_part).is_absolute()
    is_rooted = path_part.startswith(("/", "\\"))
    has_drive = bool(_WINDOWS_DRIVE_PREFIX.match(path_part))
    if is_win_abs or is_posix_abs or is_rooted or has_drive:
        if has_drive and not is_win_abs:
            raise PermissionError(f"Drive-relative path is not allowed in target: {raw_target!r}")
        candidate = Path(path_part)
        if not candidate.is_absolute():
            raise PermissionError(f"Absolute path outside cwd is not allowed: {raw_target!r}")
    else:
        candidate = cwd / path_part

    resolved = candidate.resolve()
    if not resolved.is_relative_to(cwd):
        raise PermissionError(f"Target escapes cwd: {raw_target!r}")
    ensure_not_git_metadata(resolved)
    ensure_not_sensitive(resolved)
    if not resolved.exists():
        raise FileNotFoundError(f"Test target not found inside cwd: {path_part}")

    rel_posix = resolved.relative_to(cwd).as_posix()
    return f"{rel_posix}::{node_suffix}" if sep else rel_posix


def _validate_targets(targets: list[str] | None, cwd: Path) -> list[str]:
    if targets is None:
        return []
    if not isinstance(targets, list):
        raise ValueError("targets must be a list of relative test paths or pytest node IDs.")
    if len(targets) > _MAX_TARGETS:
        raise ValueError(f"At most {_MAX_TARGETS} targets may be specified per run.")
    return [_validate_target(item, cwd) for item in targets]


def _validate_keyword(keyword: str | None) -> str | None:
    if keyword is None:
        return None
    if not isinstance(keyword, str):
        raise ValueError("keyword must be a string.")
    cleaned = keyword.strip()
    if not cleaned:
        return None
    if len(cleaned) > _MAX_KEYWORD_LEN:
        raise ValueError(f"keyword must be at most {_MAX_KEYWORD_LEN} characters.")
    if any(ord(ch) < 32 or ch == "\x7f" for ch in cleaned):
        raise ValueError("keyword must not contain control characters.")
    return cleaned


def _validate_maxfail(maxfail: int | None) -> int | None:
    if maxfail is None:
        return None
    if isinstance(maxfail, bool) or not isinstance(maxfail, int) or not 1 <= maxfail <= 100:
        raise ValueError("maxfail must be an integer between 1 and 100.")
    return maxfail


def _resolve_python_executable(cwd: Path) -> str:
    candidates = (
        cwd / ".venv" / "Scripts" / "python.exe",
        cwd / ".venv" / "bin" / "python",
    )
    for candidate in candidates:
        if candidate.is_file():
            return str(candidate)
    return sys.executable


def _build_pytest_command(
    cwd: Path,
    targets: list[str],
    keyword: str | None,
    maxfail: int | None,
    tb: str,
    quiet: bool,
) -> list[str]:
    python_exe = _resolve_python_executable(cwd)
    command = [python_exe, "-m", "pytest", "-p", "no:cacheprovider", f"--tb={tb}"]
    if quiet:
        command.append("-q")
    if maxfail is not None:
        command.append(f"--maxfail={maxfail}")
    if keyword is not None:
        command.extend(["-k", keyword])
    command.extend(targets)
    return command


def _sanitized_pytest_environment() -> dict[str, str]:
    env = {
        name: os.environ[name]
        for name in _ALLOWED_ENV_VARS
        if os.environ.get(name)
    }
    env["NO_COLOR"] = "1"
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    env["PYTHONUTF8"] = "1"
    return env


def _bound_output(text: str, limit: int = _MAX_OUTPUT_CHARS) -> tuple[str, bool]:
    if len(text) <= limit:
        return text, False
    marker = "\n... [output truncated] ...\n"
    head_len = min(2000, max(0, (limit - len(marker)) // 4))
    tail_len = max(0, limit - len(marker) - head_len)
    return f"{text[:head_len]}{marker}{text[-tail_len:]}", True


def _extract_summary_line(stdout: str, stderr: str) -> str:
    for stream in (stdout, stderr):
        lines = [line.strip() for line in stream.splitlines() if line.strip()]
        if lines:
            return lines[-1][:300]
    return ""


def _collect_output(process: subprocess.Popen[str], timeout: int) -> tuple[str, str, bool]:
    try:
        stdout, stderr = process.communicate(timeout=timeout)
        return stdout, stderr, False
    except subprocess.TimeoutExpired:
        terminate_process_tree_by_pid(process.pid)
        try:
            stdout, stderr = process.communicate(timeout=2)
        except (subprocess.TimeoutExpired, OSError, ValueError):
            if process.stdout is not None:
                process.stdout.close()
            if process.stderr is not None:
                process.stderr.close()
            try:
                process.wait(timeout=2)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait()
            return "", "", True
        return stdout, stderr, True


def _run_pytest_sync(
    cwd: str,
    targets: list[str] | None,
    keyword: str | None,
    maxfail: int | None,
    tb: str,
    quiet: bool,
    confirm: bool,
    timeout_seconds: int | None,
    context: JobContext | None = None,
) -> dict[str, Any]:
    if not isinstance(confirm, bool):
        raise ValueError("confirm must be a boolean.")
    if not isinstance(quiet, bool):
        raise ValueError("quiet must be a boolean.")
    if tb not in _VALID_TB_MODES:
        raise ValueError("tb must be one of: 'short', 'line', 'no', 'auto'.")

    effective_timeout = _validate_timeout(timeout_seconds)
    effective_maxfail = _validate_maxfail(maxfail)
    effective_keyword = _validate_keyword(keyword)
    resolved_cwd = _validate_cwd(cwd)
    validated_targets = _validate_targets(targets, resolved_cwd)
    command = _build_pytest_command(
        resolved_cwd,
        validated_targets,
        effective_keyword,
        effective_maxfail,
        tb,
        quiet,
    )

    if not confirm:
        return {
            "confirmed": False,
            "executed": False,
            "cwd": str(resolved_cwd),
            "targets": validated_targets,
            "resolved_command": command,
            "timeout_seconds": effective_timeout,
        }

    if context is not None:
        context.check_cancelled()
    started_at = time.monotonic()
    process = subprocess.Popen(
        command,
        cwd=resolved_cwd,
        env=_sanitized_pytest_environment(),
        shell=False,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        encoding="utf-8",
        errors="replace",
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )

    with track_worker(context, process.pid):
        stdout, stderr, timed_out = _collect_output(process, effective_timeout)

    stdout_raw = stdout or ""
    stderr_raw = stderr or ""
    stdout_out, stdout_truncated = _bound_output(stdout_raw)
    stderr_out, stderr_truncated = _bound_output(stderr_raw)
    return {
        "confirmed": True,
        "executed": True,
        "passed": (not timed_out) and process.returncode == 0,
        "cwd": str(resolved_cwd),
        "targets": validated_targets,
        "resolved_command": command,
        "timeout_seconds": effective_timeout,
        "timed_out": timed_out,
        "exit_code": process.returncode,
        "duration_seconds": round(time.monotonic() - started_at, 3),
        "summary_line": _extract_summary_line(stdout_raw, stderr_raw),
        "stdout": stdout_out,
        "stderr": stderr_out,
        "truncated": stdout_truncated or stderr_truncated,
    }


async def run_pytest(
    cwd: str,
    targets: list[str] | None = None,
    keyword: str | None = None,
    maxfail: int | None = None,
    tb: TracebackMode = "short",
    quiet: bool = True,
    confirm: bool = False,
    timeout_seconds: int | None = None,
    async_mode: bool = False,
) -> dict[str, Any]:
    if not isinstance(async_mode, bool):
        raise ValueError("async_mode must be a boolean.")
    if async_mode and confirm is True:
        frozen_targets = targets.copy() if isinstance(targets, list) else targets
        preview = await asyncio.to_thread(
            _run_pytest_sync,
            cwd,
            frozen_targets,
            keyword,
            maxfail,
            tb,
            quiet,
            False,
            timeout_seconds,
        )

        def runner(context: JobContext) -> dict[str, Any]:
            return _run_pytest_sync(
                preview["cwd"],
                frozen_targets,
                keyword,
                maxfail,
                tb,
                quiet,
                True,
                preview["timeout_seconds"],
                context,
            )

        job = get_job_manager().submit("run_pytest", runner)
        return {"job_id": job["job_id"], "job_type": job["type"], "status": job["status"]}

    return await asyncio.to_thread(
        _run_pytest_sync,
        cwd,
        targets,
        keyword,
        maxfail,
        tb,
        quiet,
        confirm,
        timeout_seconds,
    )


def register_pytest_tools(mcp: FastMCP) -> None:
    from tools.shared.annotations import WRITE_DESTRUCTIVE_LOCAL

    mcp.tool(
        description=(
            "Preview (confirm=false) or run pytest (confirm=true) inside an allowed read-write "
            "project directory without shell access, using a sanitized environment and disabled "
            "cacheprovider. Use async_mode=true for longer full-suite runs."
        ),
        annotations=WRITE_DESTRUCTIVE_LOCAL,
    )(run_pytest)
