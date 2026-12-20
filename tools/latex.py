import asyncio
import fnmatch
import os
import re
import shutil
import subprocess
import threading
import time
from pathlib import Path
from typing import Any, Literal

import psutil
from fastmcp import FastMCP

from config import (
    LATEX_BIN_DIR,
    LATEX_DEFAULT_ENGINE,
    LATEX_DISTRO,
    LATEX_MAX_RUNS,
    LATEX_TIMEOUT_SECONDS,
    SENSITIVE_FILE_PATTERNS,
    get_allowed_dirs,
    is_path_read_only,
)
from security import ensure_not_sensitive, resolve_safe_path

LatexEngine = Literal["auto", "lualatex", "xelatex", "pdflatex"]

_COMPILE_LOCK = threading.BoundedSemaphore(1)
_ENGINE_INFO_LOCK = threading.Lock()
_ENGINE_INFO_CACHE: dict[str, tuple[str, str, str]] = {}
_ENGINE_NAMES = {"lualatex", "xelatex", "pdflatex"}
_MAGIC_PROGRAM = re.compile(
    r"^\s*%\s*!TeX\s+program\s*=\s*(\S+)",
    re.IGNORECASE,
)
_FILE_LINE_ERROR = re.compile(r"^(.*?):(\d+):\s*(.*)$")
_RERUN_MARKERS = ("Rerun to get", "Label(s) may have changed")
_WARNING_MARKERS = (
    re.compile(r"LaTeX Warning"),
    re.compile(r"Package .+ Warning"),
    re.compile(r"Overfull \\[hv]box"),
    re.compile(r"Missing character"),
)
_ERROR_MARKERS = (
    re.compile(r"\bMissing\b", re.IGNORECASE),
    re.compile(r"Undefined control sequence", re.IGNORECASE),
    re.compile(r"Font .+ not found", re.IGNORECASE),
)
_AUXILIARY_SUFFIXES = (
    ".aux",
    ".toc",
    ".out",
    ".fls",
    ".fdb_latexmk",
)


def _engine_info(binary: str, deadline: float) -> tuple[str, str, str]:
    remaining = deadline - time.monotonic()
    if remaining <= 0 or not _ENGINE_INFO_LOCK.acquire(timeout=remaining):
        raise subprocess.TimeoutExpired(binary, 0)
    try:
        cached_info = _ENGINE_INFO_CACHE.get(binary)
        if cached_info is not None:
            return cached_info
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise subprocess.TimeoutExpired(binary, 0)
        version_result = subprocess.run(
            [binary, "--version"],
            shell=False,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=min(10, remaining),
            check=False,
        )
        version_text = "\n".join((version_result.stdout, version_result.stderr)).strip()
        if version_result.returncode != 0:
            raise RuntimeError(
                f"Could not identify LaTeX distribution: {version_text[:500]}"
            )
        lowered_version = version_text.lower()
        if "miktex" in lowered_version:
            detected_distro = "miktex"
        elif "tex live" in lowered_version or "texlive" in lowered_version:
            detected_distro = "texlive"
        else:
            detected_distro = "unknown"
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise subprocess.TimeoutExpired(binary, 0)
        help_result = subprocess.run(
            [binary, "--help"],
            shell=False,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=min(10, remaining),
            check=False,
        )
        help_text = "\n".join((help_result.stdout, help_result.stderr))
        info = version_text[:1000], detected_distro, help_text
        _ENGINE_INFO_CACHE[binary] = info
        return info
    finally:
        _ENGINE_INFO_LOCK.release()


def _locate_engine(engine: str) -> str | None:
    if LATEX_BIN_DIR:
        binary = shutil.which(engine, path=LATEX_BIN_DIR)
    else:
        binary = shutil.which(engine)
    return str(Path(binary).resolve()) if binary else None


def _choose_engine(file_path: Path, requested_engine: str) -> str:
    if requested_engine != "auto":
        if requested_engine not in _ENGINE_NAMES:
            raise ValueError("engine must be 'auto', 'lualatex', 'xelatex', or 'pdflatex'.")
        return requested_engine
    with file_path.open("r", encoding="utf-8-sig", errors="replace") as source:
        for _ in range(20):
            line = source.readline()
            if not line:
                break
            match = _MAGIC_PROGRAM.match(line)
            if match:
                magic_engine = match.group(1).lower()
                if magic_engine in _ENGINE_NAMES:
                    return magic_engine
    if LATEX_DEFAULT_ENGINE not in _ENGINE_NAMES:
        raise ValueError(
            "LATEX_DEFAULT_ENGINE must be 'lualatex', 'xelatex', or 'pdflatex'."
        )
    return LATEX_DEFAULT_ENGINE


def _validate_directory(directory: Path, require_writable: bool) -> Path:
    resolved = resolve_safe_path(str(directory), require_writable=require_writable)
    if not resolved.exists() or not resolved.is_dir():
        raise FileNotFoundError(f"Directory not found: {resolved}")
    allowed_base: Path | None = None
    for base in get_allowed_dirs():
        if resolved.is_relative_to(base):
            allowed_base = base
            break
    if allowed_base is None:
        raise PermissionError("Directory is outside the allowed directories.")
    current = resolved
    while True:
        ensure_not_sensitive(current)
        if current == allowed_base:
            break
        current = current.parent
    if require_writable and is_path_read_only(resolved):
        raise PermissionError("Compilation directory is read-only.")
    return resolved


def _ensure_no_sensitive_descendants(directory: Path) -> None:
    def raise_walk_error(error: OSError) -> None:
        raise error

    for current_root, dirnames, filenames in os.walk(
        directory,
        followlinks=False,
        onerror=raise_walk_error,
    ):
        for dirname in dirnames:
            if (Path(current_root) / dirname).is_symlink():
                raise PermissionError(
                    f"Compilation directory contains a symbolic link: {dirname}"
                )
        for filename in filenames:
            entry = Path(current_root) / filename
            if entry.is_symlink():
                raise PermissionError(
                    f"Compilation directory contains a symbolic link: {filename}"
                )
            if any(
                fnmatch.fnmatchcase(filename.lower(), pattern)
                for pattern in SENSITIVE_FILE_PATTERNS
            ):
                raise PermissionError(
                    f"Compilation directory contains a sensitive file: {filename}"
                )


def _validate_paths(file_path: str, output_dir: str | None) -> tuple[Path, Path]:
    requested_source = Path(file_path).expanduser()
    if requested_source.suffix.lower() != ".tex":
        raise ValueError("file_path must point to a .tex file.")
    if requested_source.is_symlink():
        raise PermissionError("Symbolic links cannot be compiled.")
    target = resolve_safe_path(file_path)
    ensure_not_sensitive(target)
    if not target.exists() or not target.is_file():
        raise FileNotFoundError(f"TeX file not found: {target}")
    source_dir = _validate_directory(target.parent, require_writable=True)
    if output_dir is None:
        output = source_dir
    else:
        requested_output = Path(output_dir).expanduser()
        if requested_output.is_symlink():
            raise PermissionError("Symbolic-link output directories are not allowed.")
        output = _validate_directory(requested_output, require_writable=True)
    _ensure_no_sensitive_descendants(source_dir)
    if output != source_dir:
        _ensure_no_sensitive_descendants(output)
    return target, output


def _compiler_arguments(
    binary: str,
    engine: str,
    distro: str,
    help_text: str,
    target: Path,
    output_dir: Path,
) -> list[str]:
    lowered_help = help_text.lower()
    if distro == "miktex":
        shell_disable = "--disable-write18"
        installer = ["--disable-installer"]
        if "disable-write18" not in lowered_help or "disable-installer" not in lowered_help:
            raise RuntimeError("The MiKTeX binary lacks required security flags.")
    elif distro == "texlive":
        shell_disable = "-no-shell-escape"
        installer = []
        if "no-shell-escape" not in lowered_help:
            raise RuntimeError("The TeX Live binary lacks the no-shell-escape flag.")
    else:
        raise RuntimeError("Could not identify the LaTeX distribution.")
    if "interaction=" not in lowered_help:
        raise RuntimeError("The LaTeX binary lacks non-interactive mode support.")
    if "halt-on-error" not in lowered_help:
        raise RuntimeError("The LaTeX binary lacks the halt-on-error flag.")
    file_line_flag_match = re.search(
        r"(?m)^\s*(-{1,2}file-line-error)(?:\s|$|=)",
        help_text,
    )
    if file_line_flag_match:
        file_line_flag = file_line_flag_match.group(1)
    elif re.search(r"(?m)^\s*-{1,2}c-style-errors(?:\s|$|=)", help_text):
        file_line_flag = "-c-style-errors"
    else:
        raise RuntimeError("The LaTeX binary lacks file-line diagnostic support.")
    if "synctex=number" in lowered_help:
        synctex = "--synctex=0" if "--synctex" in lowered_help else "-synctex=0"
    elif "synctex" in lowered_help:
        synctex = "-synctex=0"
    else:
        raise RuntimeError("The LaTeX binary lacks SyncTeX control.")
    output_option = (
        "--output-directory="
        if "--output-directory" in lowered_help
        else "-output-directory="
    )
    arguments = [
        binary,
        "--interaction=nonstopmode",
        "--halt-on-error",
        file_line_flag,
        synctex,
        shell_disable,
        *installer,
    ]
    nosocket_flag = re.search(r"(?m)^\s*(-{1,2}nosocket)(?:\s|$|=)", help_text)
    if engine == "lualatex" and nosocket_flag:
        arguments.append(nosocket_flag.group(1))
    if output_dir != target.parent:
        arguments.append(f"{output_option}{output_dir}")
    arguments.append(f".{os.sep}{target.name}")
    return arguments


def _terminate_process_tree(process: subprocess.Popen[str]) -> None:
    try:
        root = psutil.Process(process.pid)
        descendants = root.children(recursive=True)
        for child in descendants:
            try:
                child.terminate()
            except psutil.NoSuchProcess:
                pass
        try:
            root.terminate()
        except psutil.NoSuchProcess:
            pass
        _, alive = psutil.wait_procs([*descendants, root], timeout=1)
        for child in alive:
            try:
                child.kill()
            except psutil.NoSuchProcess:
                pass
        psutil.wait_procs(alive, timeout=1)
    except psutil.Error:
        if process.poll() is None:
            process.kill()
    try:
        process.wait(timeout=2)
    except subprocess.TimeoutExpired:
        process.kill()
        process.wait()


def _read_log(log_path: Path) -> str:
    try:
        return log_path.read_text(encoding="utf-8", errors="replace")
    except FileNotFoundError:
        return ""


def _parse_log(log_text: str) -> tuple[list[dict[str, Any]], list[str], int, int]:
    lines = log_text.splitlines()
    errors: list[dict[str, Any]] = []
    warnings: list[str] = []
    errors_count = 0
    warnings_count = 0
    for index, line in enumerate(lines):
        stripped = line.strip()
        file_match = _FILE_LINE_ERROR.match(stripped)
        error_message: str | None = None
        error_line: int | None = None
        error_path: str | None = None
        if file_match:
            error_path = file_match.group(1)
            error_line = int(file_match.group(2))
            error_message = file_match.group(3).strip()
        elif stripped.startswith("! "):
            error_message = stripped[2:].strip()
        elif (
            not any(marker.search(stripped) for marker in _WARNING_MARKERS)
            and any(marker.search(stripped) for marker in _ERROR_MARKERS)
        ):
            error_message = stripped
        if error_message:
            errors_count += 1
            context: list[str] = []
            for context_line in lines[index + 1:index + 5]:
                context_text = context_line.strip()
                if not context_text:
                    continue
                if (
                    context_text.startswith("! ")
                    or _FILE_LINE_ERROR.match(context_text)
                    or any(
                        marker.search(context_text)
                        for marker in _WARNING_MARKERS
                    )
                ):
                    break
                context.append(context_text[:300])
                if len(context) == 2:
                    break
            record: dict[str, Any] = {
                "message": error_message[:500],
                "context": context,
            }
            if error_line is not None:
                record["line"] = error_line
            if error_path:
                record["path"] = error_path[:300]
            if len(errors) < 30:
                errors.append(record)
        if any(marker.search(stripped) for marker in _WARNING_MARKERS):
            warnings_count += 1
            if len(warnings) < 30:
                warnings.append(stripped[:500])
    return errors, warnings, errors_count, warnings_count


def _needs_rerun(log_text: str) -> bool:
    return any(marker in log_text for marker in _RERUN_MARKERS)


def _safe_output_file(path: Path) -> None:
    if path.is_symlink():
        raise PermissionError(f"Refusing to overwrite symbolic link: {path.name}")
    if path.exists() and not path.is_file():
        raise IsADirectoryError(f"Output path is not a file: {path.name}")


def _clean_auxiliary_files(
    output_dir: Path,
    stem: str,
    log_path: Path,
    keep_log: bool,
) -> list[str]:
    warnings: list[str] = []
    for suffix in _AUXILIARY_SUFFIXES:
        path = output_dir / f"{stem}{suffix}"
        try:
            _safe_output_file(path)
            if path.exists():
                path.unlink()
        except OSError as exc:
            warnings.append(f"Could not remove auxiliary file {path.name}: {exc}")
    if not keep_log:
        try:
            _safe_output_file(log_path)
            if log_path.exists():
                log_path.unlink()
        except OSError as exc:
            warnings.append(f"Could not remove log file {log_path.name}: {exc}")
    return warnings


def _result(
    status: str,
    engine: str,
    distro: str | None,
    runs_executed: int,
    started_at: float,
    pdf_path: Path,
    log_path: Path,
    errors: list[dict[str, Any]],
    warnings: list[str],
    errors_count: int,
    warnings_count: int,
) -> dict[str, Any]:
    pdf_exists = pdf_path.is_file()
    pdf_size = pdf_path.stat().st_size if pdf_exists else None
    return {
        "status": status,
        "engine": engine,
        "distro": distro,
        "runs_executed": runs_executed,
        "duration_seconds": round(time.monotonic() - started_at, 3),
        "pdf_path": str(pdf_path),
        "pdf_size_bytes": pdf_size,
        "pdf_exists": pdf_exists,
        "log_path": str(log_path),
        "errors": errors[:30],
        "warnings": warnings[:30],
        "warnings_count": warnings_count,
        "errors_count": errors_count,
    }


def _compile_sync(
    file_path: str,
    engine: str,
    runs: str | int,
    output_dir: str | None,
    clean_aux: bool,
    timeout_seconds: int | None,
) -> dict[str, Any]:
    started_at = time.monotonic()
    timeout = LATEX_TIMEOUT_SECONDS if timeout_seconds is None else timeout_seconds
    if isinstance(timeout, bool) or not isinstance(timeout, int) or timeout < 1:
        raise ValueError("timeout_seconds must be an integer between 1 and 110.")
    if timeout_seconds is not None and timeout > 110:
        raise ValueError("timeout_seconds must be an integer between 1 and 110.")
    effective_timeout = min(timeout, 110)
    if not isinstance(clean_aux, bool):
        raise ValueError("clean_aux must be a boolean.")
    if runs != "auto" and (
        isinstance(runs, bool) or not isinstance(runs, int) or not 1 <= runs <= 3
    ):
        raise ValueError("runs must be 'auto' or an integer between 1 and 3.")
    if not 1 <= LATEX_MAX_RUNS <= 3:
        raise ValueError("LATEX_MAX_RUNS must be between 1 and 3.")
    target, output = _validate_paths(file_path, output_dir)
    selected_engine = _choose_engine(target, engine)
    pdf_path = output / f"{target.stem}.pdf"
    log_path = output / f"{target.stem}.log"
    generated_paths = (
        pdf_path,
        log_path,
        *(output / f"{target.stem}{suffix}" for suffix in _AUXILIARY_SUFFIXES),
    )
    for generated in generated_paths:
        _safe_output_file(generated)
    binary = _locate_engine(selected_engine)
    if binary is None:
        message = (
            f"{selected_engine} was not found. Install MiKTeX or TeX Live, "
            "or configure LATEX_BIN_DIR."
        )
        return _result(
            "unavailable",
            selected_engine,
            None,
            0,
            started_at,
            pdf_path,
            log_path,
            [],
            [message],
            0,
            1,
        )
    if LATEX_DISTRO not in {"auto", "miktex", "texlive"}:
        raise ValueError("LATEX_DISTRO must be 'auto', 'miktex', or 'texlive'.")
    try:
        _, detected_distro, help_text = _engine_info(
            binary,
            started_at + effective_timeout,
        )
    except subprocess.TimeoutExpired:
        return _result(
            "timeout",
            selected_engine,
            None,
            0,
            started_at,
            pdf_path,
            log_path,
            [],
            ["Timed out while inspecting the LaTeX engine."],
            0,
            1,
        )
    except (OSError, subprocess.SubprocessError, RuntimeError) as exc:
        return _result(
            "unavailable",
            selected_engine,
            None,
            0,
            started_at,
            pdf_path,
            log_path,
            [],
            [f"Could not inspect {selected_engine}: {exc}"],
            0,
            1,
        )
    distro = detected_distro if LATEX_DISTRO == "auto" else LATEX_DISTRO
    try:
        arguments = _compiler_arguments(
            binary,
            selected_engine,
            distro,
            help_text,
            target,
            output,
        )
    except RuntimeError as exc:
        return _result(
            "unavailable",
            selected_engine,
            distro,
            0,
            started_at,
            pdf_path,
            log_path,
            [],
            [str(exc)],
            0,
            1,
        )
    remaining = effective_timeout - (time.monotonic() - started_at)
    if remaining <= 0:
        return _result(
            "timeout",
            selected_engine,
            distro,
            0,
            started_at,
            pdf_path,
            log_path,
            [],
            ["Timed out while preparing the LaTeX compiler."],
            0,
            1,
        )
    if not _COMPILE_LOCK.acquire(timeout=remaining):
        return _result(
            "timeout",
            selected_engine,
            distro,
            0,
            started_at,
            pdf_path,
            log_path,
            [],
            ["Timed out waiting for another LaTeX compilation to finish."],
            0,
            1,
        )
    runs_executed = 0
    status = "error"
    process_timeout = False
    try:
        max_runs = LATEX_MAX_RUNS if runs == "auto" else runs
        for _ in range(max_runs):
            remaining = effective_timeout - (time.monotonic() - started_at)
            if remaining <= 0:
                process_timeout = True
                status = "timeout"
                break
            environment = os.environ.copy()
            environment["max_print_line"] = "2000"
            try:
                process = subprocess.Popen(
                    arguments,
                    cwd=target.parent,
                    env=environment,
                    shell=False,
                    stdin=subprocess.DEVNULL,
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.STDOUT,
                    creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
                )
            except OSError as exc:
                return _result(
                    "unavailable",
                    selected_engine,
                    distro,
                    runs_executed,
                    started_at,
                    pdf_path,
                    log_path,
                    [],
                    [f"Could not start {selected_engine}: {exc}"],
                    0,
                    1,
                )
            runs_executed += 1
            try:
                process.wait(timeout=remaining)
            except subprocess.TimeoutExpired:
                process_timeout = True
                _terminate_process_tree(process)
                status = "timeout"
                break
            log_text = _read_log(log_path)
            if process.returncode != 0:
                status = "error"
                break
            if runs == "auto" and runs_executed < max_runs and _needs_rerun(log_text):
                continue
            status = "success" if pdf_path.is_file() else "error"
            break
        log_text = _read_log(log_path)
        errors, warnings, errors_count, warnings_count = _parse_log(log_text)
        if process_timeout:
            status = "timeout"
        elif status == "success" and errors_count:
            status = "error"
        if not log_path.is_file():
            warnings.append("The LaTeX engine did not produce a log file.")
            warnings_count += 1
        if clean_aux and status == "success":
            cleanup_warnings = _clean_auxiliary_files(
                output,
                target.stem,
                log_path,
                keep_log=bool(errors_count or warnings_count),
            )
            warnings_count += len(cleanup_warnings)
            warnings = (warnings + cleanup_warnings)[:30]
        return _result(
            status,
            selected_engine,
            distro,
            runs_executed,
            started_at,
            pdf_path,
            log_path,
            errors,
            warnings,
            errors_count,
            warnings_count,
        )
    finally:
        _COMPILE_LOCK.release()


async def compile_latex(
    file_path: str,
    engine: LatexEngine = "auto",
    runs: str | int = "auto",
    output_dir: str | None = None,
    clean_aux: bool = False,
    timeout_seconds: int | None = None,
) -> dict[str, Any]:
    if engine not in {"auto", "lualatex", "xelatex", "pdflatex"}:
        raise ValueError("engine must be 'auto', 'lualatex', 'xelatex', or 'pdflatex'.")
    return await asyncio.to_thread(
        _compile_sync,
        file_path,
        engine,
        runs,
        output_dir,
        clean_aux,
        timeout_seconds,
    )


def register_latex_tools(mcp: FastMCP) -> None:
    mcp.tool(
        description=(
            "Compile a trusted .tex document inside allowed writable directories "
            "with shell escape disabled and return structured PDF and log diagnostics"
        )
    )(compile_latex)
