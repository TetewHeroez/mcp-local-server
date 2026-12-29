import asyncio
import re
import shutil
import subprocess
import threading
import time
from _thread import LockType
from pathlib import Path
from typing import Any, Literal

from fastmcp import FastMCP

import security
from config import TYPST_BIN, TYPST_TIMEOUT_SECONDS
from tools.shared.safe_io import checked_path, is_link
from tools.system.jobs import (
    JobContext,
    get_job_manager,
    terminate_process_tree_by_pid,
    track_worker,
)

TypstFormat = Literal["pdf", "png", "svg"]

_COMPILE_LOCK = threading.BoundedSemaphore(1)
_ALLOWED_FORMATS = {"pdf", "png", "svg"}
_MAX_DIAGNOSTICS = 30
_MAX_STDERR_CHARS = 8000
_MIN_PPI = 36
_MAX_PPI = 600
_DEFAULT_PPI = 144

_PAGE_TEMPLATE_PATTERN = re.compile(r"\{(?:0?p|n)\}")
_PAGE_TOKEN_SINGLE = re.compile(r"^\d+$")
_PAGE_TOKEN_RANGE = re.compile(r"^(\d+)?-(\d+)?$")
_SHORT_DIAGNOSTIC_LOC = re.compile(
    r"^(?P<file>.+?):(?P<line>\d+):(?P<column>\d+):\s*(?P<severity>error|warning):\s*(?P<message>.+)$",
    re.IGNORECASE,
)
_SHORT_DIAGNOSTIC_GLOBAL = re.compile(
    r"^(?P<severity>error|warning):\s*(?P<message>.+)$",
    re.IGNORECASE,
)


def _acquire_until(
    lock: LockType | threading.BoundedSemaphore,
    deadline: float,
    context: JobContext | None,
) -> bool:
    while (remaining := deadline - time.monotonic()) > 0:
        if context is None:
            return lock.acquire(timeout=remaining)
        context.check_cancelled()
        if lock.acquire(timeout=min(0.1, remaining)):
            return True
    return False


def _locate_typst() -> str | None:
    configured = (TYPST_BIN or "").strip()
    if configured:
        candidate = Path(configured).expanduser()
        if candidate.is_file():
            return str(candidate.resolve())
        if candidate.is_dir():
            found = shutil.which("typst", path=str(candidate))
            return str(Path(found).resolve()) if found else None
        found = shutil.which(configured)
        return str(Path(found).resolve()) if found else None
    found = shutil.which("typst")
    return str(Path(found).resolve()) if found else None


def _find_allowed_root(target: Path) -> Path:
    resolved_target = target.resolve()
    matching = [
        base.resolve()
        for base in security.get_allowed_dirs()
        if resolved_target.is_relative_to(base.resolve())
    ]
    if not matching:
        raise PermissionError(
            f"Access denied. Path is outside the allowed directories: {resolved_target}"
        )
    # Narrow the Typst --root sandbox to the deepest enclosing allowed root.
    return max(matching, key=lambda root: (len(root.parts), len(str(root))))


def _normalize_pages(pages: str | None) -> str | None:
    if pages is None:
        return None
    if not isinstance(pages, str):
        raise ValueError("pages must be a string such as '1,3-5' or null.")
    raw = pages.strip()
    if not raw:
        raise ValueError("pages must not be empty.")
    normalized_tokens: list[str] = []
    for token in raw.split(","):
        part = token.strip()
        if not part:
            raise ValueError(f"Invalid pages specification '{pages}'.")
        if _PAGE_TOKEN_SINGLE.fullmatch(part):
            value = int(part)
            if value < 1:
                raise ValueError("Page numbers in pages must be >= 1.")
            normalized_tokens.append(str(value))
            continue
        range_match = _PAGE_TOKEN_RANGE.fullmatch(part)
        if range_match:
            start_raw, end_raw = range_match.groups()
            if start_raw is None and end_raw is None:
                raise ValueError(f"Invalid page range '{part}'.")
            start = int(start_raw) if start_raw is not None else None
            end = int(end_raw) if end_raw is not None else None
            if (start is not None and start < 1) or (end is not None and end < 1):
                raise ValueError("Page numbers in pages must be >= 1.")
            if start is not None and end is not None and start > end:
                raise ValueError(f"Invalid page range '{part}': start > end.")
            normalized_tokens.append(
                f"{start if start is not None else ''}-{end if end is not None else ''}"
            )
            continue
        raise ValueError(
            f"Invalid page selector '{part}'. Use comma-separated page numbers or ranges like '1,3-5'."
        )
    return ",".join(normalized_tokens)


def _validate_compile(
    file_path: str,
    output_path: str | None,
    output_format: str,
    pages: str | None,
    ppi: int,
    timeout_seconds: int | None,
    async_mode: bool,
) -> tuple[Path, Path, Path, str, str | None, int, int]:
    if not isinstance(async_mode, bool):
        raise ValueError("async_mode must be a boolean.")
    if output_format not in _ALLOWED_FORMATS:
        raise ValueError("output_format must be 'pdf', 'png', or 'svg'.")
    if isinstance(ppi, bool) or not isinstance(ppi, int) or not _MIN_PPI <= ppi <= _MAX_PPI:
        raise ValueError(f"ppi must be an integer between {_MIN_PPI} and {_MAX_PPI}.")
    normalized_pages = _normalize_pages(pages)

    max_timeout = 300 if async_mode else 110
    timeout = TYPST_TIMEOUT_SECONDS if timeout_seconds is None else timeout_seconds
    if (
        isinstance(timeout, bool)
        or not isinstance(timeout, int)
        or timeout < 1
        or (timeout_seconds is not None and timeout > max_timeout)
    ):
        raise ValueError(f"timeout_seconds must be an integer between 1 and {max_timeout}.")

    if not isinstance(file_path, str) or not file_path.strip():
        raise ValueError("file_path must be a non-empty string.")
    requested_source = Path(file_path).expanduser()
    if requested_source.suffix.lower() != ".typ":
        raise ValueError("file_path must point to a .typ file.")
    if is_link(requested_source):
        raise PermissionError("Symbolic links cannot be compiled.")
    target = checked_path(file_path, writable=False)
    if not target.exists() or not target.is_file():
        raise FileNotFoundError(f"Typst file not found: {target}")
    allowed_root = _find_allowed_root(target)

    expected_ext = f".{output_format}"
    raw_output = str(target.with_suffix(expected_ext)) if output_path is None else output_path
    if not isinstance(raw_output, str) or not raw_output.strip():
        raise ValueError("output_path must be a non-empty string or null.")
    requested_output = Path(raw_output).expanduser()
    if is_link(requested_output):
        raise PermissionError("Refusing to write to a symbolic link.")
    output = checked_path(raw_output, writable=True)
    if output.suffix.lower() != expected_ext:
        raise ValueError(
            f"output_path must end with '{expected_ext}' for output_format='{output_format}'."
        )
    if output_format == "pdf" and _PAGE_TEMPLATE_PATTERN.search(output.name):
        raise ValueError(
            "Page templates ({p}, {0p}, {n}) are only supported for 'png' and 'svg' output formats."
        )
    if output.exists() and not output.is_file():
        raise IsADirectoryError(f"Output path is not a file: {output}")
    if not output.parent.exists() or not output.parent.is_dir():
        raise FileNotFoundError(f"Output directory not found: {output.parent}")
    checked_path(output.parent, writable=True)

    return target, allowed_root, output, output_format, normalized_pages, ppi, min(timeout, max_timeout)


def _compiler_arguments(
    binary: str,
    target: Path,
    allowed_root: Path,
    output: Path,
    output_format: str,
    pages: str | None,
    ppi: int,
) -> list[str]:
    arguments = [
        binary,
        "compile",
        "--root",
        str(allowed_root),
        "--format",
        output_format,
        "--diagnostic-format",
        "short",
    ]
    if pages is not None:
        arguments.extend(["--pages", pages])
    if output_format == "png":
        arguments.extend(["--ppi", str(ppi)])
    arguments.extend([str(target), str(output)])
    return arguments


def _run_bounded_command(
    arguments: list[str],
    cwd: Path | None,
    timeout: float,
    context: JobContext | None = None,
) -> tuple[int, str, str]:
    if context is not None:
        context.check_cancelled()
    process = subprocess.Popen(
        arguments,
        cwd=cwd,
        shell=False,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        encoding="utf-8",
        errors="replace",
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
    try:
        with track_worker(context, process.pid):
            stdout, stderr = process.communicate(timeout=timeout)
    except subprocess.TimeoutExpired:
        terminate_process_tree_by_pid(process.pid)
        try:
            process.wait(timeout=2)
        except subprocess.TimeoutExpired:
            process.kill()
            process.wait()
        if process.stdout is not None:
            process.stdout.close()
        if process.stderr is not None:
            process.stderr.close()
        raise
    return process.returncode, stdout or "", stderr or ""


def _bound_stderr(raw: str) -> tuple[str, bool]:
    cleaned = raw.strip()
    if len(cleaned) <= _MAX_STDERR_CHARS:
        return cleaned, False
    return cleaned[:_MAX_STDERR_CHARS].rstrip() + "\n... [truncated]", True


def _parse_diagnostics(
    stderr_text: str,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]], int, int]:
    errors: list[dict[str, Any]] = []
    warnings: list[dict[str, Any]] = []
    errors_count = 0
    warnings_count = 0

    for line in stderr_text.splitlines():
        stripped = line.strip()
        if not stripped:
            continue
        loc_match = _SHORT_DIAGNOSTIC_LOC.match(stripped)
        if loc_match:
            severity = loc_match.group("severity").lower()
            entry: dict[str, Any] = {
                "file": loc_match.group("file").strip()[:300],
                "line": int(loc_match.group("line")),
                "column": int(loc_match.group("column")),
                "severity": severity,
                "message": loc_match.group("message").strip()[:500],
            }
        else:
            global_match = _SHORT_DIAGNOSTIC_GLOBAL.match(stripped)
            if not global_match:
                continue
            severity = global_match.group("severity").lower()
            entry = {
                "severity": severity,
                "message": global_match.group("message").strip()[:500],
            }

        if severity == "error":
            errors_count += 1
            if len(errors) < _MAX_DIAGNOSTICS:
                errors.append(entry)
        else:
            warnings_count += 1
            if len(warnings) < _MAX_DIAGNOSTICS:
                warnings.append(entry)

    return errors, warnings, errors_count, warnings_count


def _natural_sort_key(path: Path) -> list[int | str]:
    parts = re.split(r"(\d+)", path.name)
    return [int(part) if part.isdigit() else part.casefold() for part in parts]


def _collect_output_files(output: Path) -> tuple[list[str], bool, int | None]:
    if not _PAGE_TEMPLATE_PATTERN.search(output.name):
        exists = output.is_file() and not is_link(output)
        if not exists:
            return [], False, None
        return [str(output)], True, output.stat().st_size

    segments = _PAGE_TEMPLATE_PATTERN.split(output.name)
    pattern = "^" + r"\d+".join(re.escape(segment) for segment in segments) + "$"
    matcher = re.compile(pattern)
    matched: list[Path] = []
    if output.parent.is_dir():
        for entry in output.parent.iterdir():
            if entry.is_file() and not is_link(entry) and matcher.fullmatch(entry.name):
                matched.append(entry)
    matched.sort(key=_natural_sort_key)
    if not matched:
        return [], False, None
    total_size = sum(path.stat().st_size for path in matched)
    return [str(path) for path in matched], True, total_size


def _compile_result(
    *,
    status: str,
    target: Path,
    allowed_root: Path,
    output_format: str,
    output: Path,
    started_at: float,
    exit_code: int | None,
    errors: list[dict[str, Any]],
    warnings: list[dict[str, Any]],
    errors_count: int,
    warnings_count: int,
    stderr_text: str = "",
    collect_outputs: bool = True,
) -> dict[str, Any]:
    if collect_outputs:
        output_files, output_exists, output_size_bytes = _collect_output_files(output)
    else:
        output_files, output_exists, output_size_bytes = [], False, None
    bounded_stderr, stderr_truncated = _bound_stderr(stderr_text)
    return {
        "status": status,
        "file_path": str(target),
        "root_dir": str(allowed_root),
        "output_format": output_format,
        "output_path": str(output),
        "output_files": output_files,
        "output_exists": output_exists,
        "output_size_bytes": output_size_bytes,
        "duration_seconds": round(time.monotonic() - started_at, 3),
        "exit_code": exit_code,
        "errors": errors[:_MAX_DIAGNOSTICS],
        "warnings": warnings[:_MAX_DIAGNOSTICS],
        "errors_count": errors_count,
        "warnings_count": warnings_count,
        "stderr": bounded_stderr,
        "stderr_truncated": stderr_truncated,
    }


def _compile_sync(
    file_path: str,
    output_path: str | None,
    output_format: str,
    pages: str | None,
    ppi: int,
    timeout_seconds: int | None,
    context: JobContext | None = None,
) -> dict[str, Any]:
    started_at = time.monotonic()
    target, allowed_root, output, fmt, normalized_pages, effective_ppi, effective_timeout = (
        _validate_compile(
            file_path,
            output_path,
            output_format,
            pages,
            ppi,
            timeout_seconds,
            async_mode=context is not None,
        )
    )
    binary = _locate_typst()
    if binary is None:
        message = (
            "typst was not found. Install Typst and ensure it is on PATH, "
            "or configure TYPST_BIN."
        )
        return _compile_result(
            status="unavailable",
            target=target,
            allowed_root=allowed_root,
            output_format=fmt,
            output=output,
            started_at=started_at,
            exit_code=None,
            errors=[{"severity": "error", "message": message}],
            warnings=[],
            errors_count=1,
            warnings_count=0,
            collect_outputs=False,
        )

    arguments = _compiler_arguments(
        binary, target, allowed_root, output, fmt, normalized_pages, effective_ppi
    )
    if not _acquire_until(_COMPILE_LOCK, started_at + effective_timeout, context):
        message = "Timed out waiting for another Typst compilation to finish."
        return _compile_result(
            status="timeout",
            target=target,
            allowed_root=allowed_root,
            output_format=fmt,
            output=output,
            started_at=started_at,
            exit_code=None,
            errors=[{"severity": "error", "message": message}],
            warnings=[],
            errors_count=1,
            warnings_count=0,
            collect_outputs=False,
        )

    try:
        remaining = effective_timeout - (time.monotonic() - started_at)
        if remaining <= 0:
            message = f"Typst compilation timed out after {effective_timeout} seconds."
            return _compile_result(
                status="timeout",
                target=target,
                allowed_root=allowed_root,
                output_format=fmt,
                output=output,
                started_at=started_at,
                exit_code=None,
                errors=[{"severity": "error", "message": message}],
                warnings=[],
                errors_count=1,
                warnings_count=0,
                collect_outputs=False,
            )
        try:
            returncode, stdout, stderr = _run_bounded_command(
                arguments,
                cwd=target.parent,
                timeout=remaining,
                context=context,
            )
        except subprocess.TimeoutExpired:
            message = f"Typst compilation timed out after {effective_timeout} seconds."
            return _compile_result(
                status="timeout",
                target=target,
                allowed_root=allowed_root,
                output_format=fmt,
                output=output,
                started_at=started_at,
                exit_code=None,
                errors=[{"severity": "error", "message": message}],
                warnings=[],
                errors_count=1,
                warnings_count=0,
                collect_outputs=False,
            )
        except OSError as exc:
            message = f"Could not start typst: {exc}"
            return _compile_result(
                status="unavailable",
                target=target,
                allowed_root=allowed_root,
                output_format=fmt,
                output=output,
                started_at=started_at,
                exit_code=None,
                errors=[{"severity": "error", "message": message}],
                warnings=[],
                errors_count=1,
                warnings_count=0,
                collect_outputs=False,
            )

        errors, warnings, errors_count, warnings_count = _parse_diagnostics(stderr)
        if returncode != 0:
            if errors_count == 0:
                fallback = (stderr or stdout).strip()[:500] or f"typst exited with code {returncode}."
                errors.append({"severity": "error", "message": fallback})
                errors_count = 1
            return _compile_result(
                status="error",
                target=target,
                allowed_root=allowed_root,
                output_format=fmt,
                output=output,
                started_at=started_at,
                exit_code=returncode,
                errors=errors,
                warnings=warnings,
                errors_count=errors_count,
                warnings_count=warnings_count,
                stderr_text=stderr,
                collect_outputs=False,
            )

        result = _compile_result(
            status="success",
            target=target,
            allowed_root=allowed_root,
            output_format=fmt,
            output=output,
            started_at=started_at,
            exit_code=returncode,
            errors=errors,
            warnings=warnings,
            errors_count=errors_count,
            warnings_count=warnings_count,
            stderr_text=stderr,
            collect_outputs=True,
        )
        if not result["output_exists"]:
            result["status"] = "error"
            result["errors"].append(
                {
                    "severity": "error",
                    "message": "typst exited cleanly but no expected output file was found.",
                }
            )
            result["errors_count"] += 1
        return result
    finally:
        _COMPILE_LOCK.release()


async def compile_typst(
    file_path: str,
    output_path: str | None = None,
    output_format: TypstFormat = "pdf",
    pages: str | None = None,
    ppi: int = _DEFAULT_PPI,
    timeout_seconds: int | None = None,
    async_mode: bool = False,
) -> dict[str, Any]:
    """Compile a .typ document inside allowed directories using Typst sandboxed to --root and return structured output metadata and diagnostics. Use async_mode for background jobs up to 300 seconds."""
    if not isinstance(async_mode, bool):
        raise ValueError("async_mode must be a boolean.")
    inputs = (file_path, output_path, output_format, pages, ppi, timeout_seconds)
    if not async_mode:
        return await asyncio.to_thread(_compile_sync, *inputs)

    target, _, output, fmt, normalized_pages, effective_ppi, timeout = await asyncio.to_thread(
        _validate_compile,
        *inputs,
        async_mode=True,
    )

    def runner(context: JobContext) -> dict[str, Any]:
        return _compile_sync(
            str(target),
            str(output),
            fmt,
            normalized_pages,
            effective_ppi,
            timeout,
            context,
        )

    job = get_job_manager().submit("compile_typst", runner)
    return {"job_id": job["job_id"], "job_type": job["type"], "status": job["status"]}


def _list_typst_fonts_sync(
    query: str | None,
    max_results: int,
    timeout_seconds: int,
) -> dict[str, Any]:
    started_at = time.monotonic()
    if query is not None and not isinstance(query, str):
        raise ValueError("query must be a string or null.")
    if (
        isinstance(max_results, bool)
        or not isinstance(max_results, int)
        or not 1 <= max_results <= 500
    ):
        raise ValueError("max_results must be an integer between 1 and 500.")
    if (
        isinstance(timeout_seconds, bool)
        or not isinstance(timeout_seconds, int)
        or not 1 <= timeout_seconds <= 60
    ):
        raise ValueError("timeout_seconds must be an integer between 1 and 60.")

    binary = _locate_typst()
    if binary is None:
        return {
            "status": "unavailable",
            "query": query,
            "fonts": [],
            "returned_count": 0,
            "matched_count": 0,
            "total_fonts": 0,
            "truncated": False,
            "duration_seconds": round(time.monotonic() - started_at, 3),
            "error": (
                "typst was not found. Install Typst and ensure it is on PATH, "
                "or configure TYPST_BIN."
            ),
        }

    try:
        returncode, stdout, stderr = _run_bounded_command(
            [binary, "fonts"],
            cwd=None,
            timeout=timeout_seconds,
        )
    except subprocess.TimeoutExpired:
        return {
            "status": "timeout",
            "query": query,
            "fonts": [],
            "returned_count": 0,
            "matched_count": 0,
            "total_fonts": 0,
            "truncated": False,
            "duration_seconds": round(time.monotonic() - started_at, 3),
            "error": f"typst fonts timed out after {timeout_seconds} seconds.",
        }
    except OSError as exc:
        return {
            "status": "unavailable",
            "query": query,
            "fonts": [],
            "returned_count": 0,
            "matched_count": 0,
            "total_fonts": 0,
            "truncated": False,
            "duration_seconds": round(time.monotonic() - started_at, 3),
            "error": f"Could not start typst: {exc}",
        }

    if returncode != 0:
        bounded_err, _ = _bound_stderr(stderr or stdout)
        return {
            "status": "error",
            "query": query,
            "fonts": [],
            "returned_count": 0,
            "matched_count": 0,
            "total_fonts": 0,
            "truncated": False,
            "duration_seconds": round(time.monotonic() - started_at, 3),
            "error": bounded_err or f"typst fonts exited with code {returncode}.",
        }

    all_fonts: list[str] = []
    seen: set[str] = set()
    for line in stdout.splitlines():
        name = line.strip()
        if not name or name in seen:
            continue
        seen.add(name)
        all_fonts.append(name)

    needle = (query or "").strip().casefold()
    matched = [font for font in all_fonts if needle in font.casefold()] if needle else all_fonts
    returned = matched[:max_results]
    return {
        "status": "success",
        "query": query,
        "fonts": returned,
        "returned_count": len(returned),
        "matched_count": len(matched),
        "total_fonts": len(all_fonts),
        "truncated": len(matched) > max_results,
        "duration_seconds": round(time.monotonic() - started_at, 3),
        "error": None,
    }


async def list_typst_fonts(
    query: str | None = None,
    max_results: int = 100,
    timeout_seconds: int = 30,
) -> dict[str, Any]:
    """List fonts discovered by Typst with optional case-insensitive substring filtering and a maximum result cap."""
    return await asyncio.to_thread(
        _list_typst_fonts_sync,
        query,
        max_results,
        timeout_seconds,
    )


def register_typst_tools(mcp: FastMCP) -> None:
    from tools.shared.annotations import READ_ONLY_LOCAL, WRITE_LOCAL

    mcp.tool(description=compile_typst.__doc__, annotations=WRITE_LOCAL)(compile_typst)
    mcp.tool(description=list_typst_fonts.__doc__, annotations=READ_ONLY_LOCAL)(list_typst_fonts)
