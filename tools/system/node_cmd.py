import asyncio
import os
import re
import shutil
import subprocess
import time
from pathlib import Path, PurePosixPath, PureWindowsPath
from typing import Any, Literal

from fastmcp import FastMCP

from config import get_allowed_dirs
from security import ensure_not_git_metadata, ensure_not_sensitive, resolve_safe_path
from tools.system.jobs import JobContext, get_job_manager, terminate_process_tree_by_pid, track_worker

NodeTool = Literal["npx", "npm", "pnpm"]

_VALID_TOOLS = {"npx", "npm", "pnpm"}
_DEFAULT_TIMEOUT_SECONDS = 120
_MAX_TIMEOUT_SECONDS = 300
_MAX_OUTPUT_CHARS = 15000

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

_ALLOWED_PM_SUBCOMMANDS = frozenset({
    "install",
    "i",
    "add",
    "remove",
    "uninstall",
    "ci",
    "run",
    "list",
    "ls",
    "outdated",
    "audit",
    "init",
})

_FORBIDDEN_PM_SUBCOMMANDS = frozenset({
    "exec",
    "eval",
    "publish",
    "login",
    "token",
    "config",
    "set",
    "org",
    "owner",
    "access",
})

_FORBIDDEN_NPX_FLAGS = frozenset({
    "-c",
    "--call",
    "-e",
    "--eval",
    "--shell",
    "--node-arg",
})

_ALLOWED_ENV_VARS = (
    "PATH",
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

_WINDOWS_DRIVE_PREFIX = re.compile(r"^[A-Za-z]:")
_PATH_SPLIT_PATTERN = re.compile(r"[/\\]")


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


def _check_path_value(value: str, cwd: Path, original_arg: str) -> None:
    if not value:
        return
    candidate = value
    if candidate.lower().startswith("file:"):
        candidate = candidate[5:]
        if not candidate:
            return
    if any(part == ".." for part in _PATH_SPLIT_PATTERN.split(candidate)):
        raise ValueError(f"Path traversal is not allowed in argument: {original_arg}")
    if candidate.startswith("~"):
        raise PermissionError(f"Home-relative paths are not allowed in argument: {original_arg}")
    is_win_abs = PureWindowsPath(candidate).is_absolute()
    is_posix_abs = PurePosixPath(candidate).is_absolute()
    is_rooted = candidate.startswith(("/", "\\"))
    has_drive = bool(_WINDOWS_DRIVE_PREFIX.match(candidate))
    if is_win_abs or is_posix_abs or is_rooted or has_drive:
        if has_drive and not is_win_abs:
            raise PermissionError(
                f"Drive-relative path is not allowed in argument: {original_arg}"
            )
        native_path = Path(candidate)
        if not native_path.is_absolute():
            raise PermissionError(
                f"Absolute path outside cwd is not allowed in argument: {original_arg}"
            )
        resolved_arg = native_path.resolve()
        if not resolved_arg.is_relative_to(cwd):
            raise PermissionError(
                f"Absolute path escapes cwd in argument: {original_arg}"
            )


def _validate_args(tool: str, args: list[str], cwd: Path) -> list[str]:
    if not isinstance(args, list) or not args:
        raise ValueError("args must be a non-empty list of strings.")
    validated: list[str] = []
    for arg in args:
        if not isinstance(arg, str) or not arg:
            raise ValueError("Each element of args must be a non-empty string.")
        bad_chars = [ch for ch in arg if ch in _FORBIDDEN_SHELL_CHARS]
        if bad_chars:
            raise ValueError(f"Forbidden shell metacharacter in argument: {arg!r}")
        _check_path_value(arg, cwd, arg)
        if "=" in arg:
            _, rhs = arg.split("=", 1)
            _check_path_value(rhs, cwd, arg)
        validated.append(arg)

    if tool in {"npm", "pnpm"}:
        subcommand = validated[0].lower()
        if subcommand in _FORBIDDEN_PM_SUBCOMMANDS:
            raise PermissionError(
                f"Subcommand '{validated[0]}' is forbidden for {tool}."
            )
        if subcommand not in _ALLOWED_PM_SUBCOMMANDS:
            raise PermissionError(
                f"Subcommand '{validated[0]}' is not allowed for {tool}."
            )
    elif tool == "npx":
        for arg in validated:
            lowered = arg.lower()
            flag_name = lowered.split("=", 1)[0]
            if flag_name in _FORBIDDEN_NPX_FLAGS:
                raise PermissionError(
                    f"Flag '{arg}' is forbidden for npx."
                )
    return validated


def _resolve_node_command(tool: str, args: list[str]) -> list[str]:
    node_binary = shutil.which("node")
    tool_binary = shutil.which(tool)
    candidates: list[Path] = []
    if tool in {"npm", "npx"}:
        script_name = f"{tool}-cli.js"
        if node_binary:
            candidates.append(
                Path(node_binary).resolve().parent / "node_modules" / "npm" / "bin" / script_name
            )
        if tool_binary:
            candidates.append(
                Path(tool_binary).resolve().parent / "node_modules" / "npm" / "bin" / script_name
            )
    elif tool == "pnpm":
        for entry_name in ("pnpm.mjs", "pnpm.cjs"):
            if tool_binary:
                candidates.append(
                    Path(tool_binary).resolve().parent / "node_modules" / "pnpm" / "bin" / entry_name
                )
            if node_binary:
                candidates.append(
                    Path(node_binary).resolve().parent / "node_modules" / "pnpm" / "bin" / entry_name
                )
            appdata = os.environ.get("APPDATA")
            if appdata:
                candidates.append(
                    Path(appdata) / "npm" / "node_modules" / "pnpm" / "bin" / entry_name
                )

    if node_binary:
        for entrypoint in candidates:
            if entrypoint.is_file():
                return [str(Path(node_binary).resolve()), str(entrypoint.resolve()), *args]

    if tool_binary:
        return [str(Path(tool_binary).resolve()), *args]

    raise FileNotFoundError(f"Executable for '{tool}' was not found on PATH.")


def _sanitized_node_environment() -> dict[str, str]:
    env = {
        name: os.environ[name]
        for name in _ALLOWED_ENV_VARS
        if os.environ.get(name)
    }
    env["CI"] = "true"
    env["npm_config_yes"] = "true"
    env["NO_COLOR"] = "1"
    return env


def _bound_output(text: str, limit: int = _MAX_OUTPUT_CHARS) -> tuple[str, bool]:
    if len(text) > limit:
        return text[:limit], True
    return text, False


def _run_node_cmd_sync(
    cwd: str,
    tool: str,
    args: list[str],
    confirm: bool,
    timeout_seconds: int | None,
    context: JobContext | None = None,
) -> dict[str, Any]:
    if tool not in _VALID_TOOLS:
        raise ValueError("tool must be one of: 'npx', 'npm', 'pnpm'.")
    if not isinstance(confirm, bool):
        raise ValueError("confirm must be a boolean.")
    effective_timeout = _validate_timeout(timeout_seconds)
    resolved_cwd = _validate_cwd(cwd)
    validated_args = _validate_args(tool, args, resolved_cwd)
    command = _resolve_node_command(tool, validated_args)

    if not confirm:
        return {
            "confirmed": False,
            "executed": False,
            "tool": tool,
            "cwd": str(resolved_cwd),
            "resolved_command": command,
            "timeout_seconds": effective_timeout,
        }

    if context is not None:
        context.check_cancelled()
    started_at = time.monotonic()
    process = subprocess.Popen(
        command,
        cwd=resolved_cwd,
        env=_sanitized_node_environment(),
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

    stdout_out, stdout_truncated = _bound_output(stdout or "")
    stderr_out, stderr_truncated = _bound_output(stderr or "")
    return {
        "confirmed": True,
        "executed": True,
        "tool": tool,
        "cwd": str(resolved_cwd),
        "resolved_command": command,
        "timeout_seconds": effective_timeout,
        "timed_out": timed_out,
        "exit_code": process.returncode,
        "duration_seconds": round(time.monotonic() - started_at, 3),
        "stdout": stdout_out,
        "stderr": stderr_out,
        "truncated": stdout_truncated or stderr_truncated,
    }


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


async def run_node_cmd(
    cwd: str,
    tool: NodeTool,
    args: list[str],
    confirm: bool = False,
    timeout_seconds: int | None = None,
    async_mode: bool = False,
) -> dict[str, Any]:
    if not isinstance(async_mode, bool):
        raise ValueError("async_mode must be a boolean.")
    if async_mode and confirm is True:
        # Freeze the previewed arguments and revalidate the directory when dequeued.
        arguments = args.copy() if isinstance(args, list) else args
        preview = await asyncio.to_thread(
            _run_node_cmd_sync, cwd, tool, arguments, False, timeout_seconds,
        )

        def runner(context: JobContext) -> dict[str, Any]:
            return _run_node_cmd_sync(
                preview["cwd"], tool, arguments, True, preview["timeout_seconds"], context,
            )

        job = get_job_manager().submit("run_node_cmd", runner)
        return {"job_id": job["job_id"], "job_type": job["type"], "status": job["status"]}
    return await asyncio.to_thread(
        _run_node_cmd_sync,
        cwd,
        tool,
        args,
        confirm,
        timeout_seconds,
    )


def register_node_cmd_tools(mcp: FastMCP) -> None:
    from tools.shared.annotations import WRITE_DESTRUCTIVE_EXTERNAL

    mcp.tool(
        description=(
            "Preview or confirm running restricted npm, npx, or pnpm commands "
            "inside an allowed read-write project directory without shell access. "
            "Use async_mode for confirmed background jobs"
        ),
        annotations=WRITE_DESTRUCTIVE_EXTERNAL,
    )(run_node_cmd)
