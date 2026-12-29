import asyncio
import fnmatch
import os
import re
import shutil
import subprocess
import threading
import time
from _thread import LockType
from pathlib import Path
from typing import Any, Literal

import psutil
from fastmcp import FastMCP

from config import (
    CHKTEX_IGNORE_WARNINGS,
    LATEX_BIN_DIR,
    LATEX_DEFAULT_ENGINE,
    LATEX_DISTRO,
    LATEX_MAX_RUNS,
    LATEX_TIMEOUT_SECONDS,
    get_allowed_dirs,
    is_path_read_only,
)
from security import ensure_not_sensitive, is_sensitive_filename, resolve_safe_path
from tools.latex.references import check_bib_refs
from tools.system.jobs import JobContext, get_job_manager, track_worker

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


def _engine_info(
    binary: str, deadline: float, context: JobContext | None = None,
) -> tuple[str, str, str]:
    if not _acquire_until(_ENGINE_INFO_LOCK, deadline, context):
        raise subprocess.TimeoutExpired(binary, 0)
    try:
        cached_info = _ENGINE_INFO_CACHE.get(binary)
        if cached_info is not None:
            return cached_info
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise subprocess.TimeoutExpired(binary, 0)
        returncode, stdout, stderr = _run_bounded_command(
            [binary, "--version"], cwd=None, timeout=min(10, remaining), context=context,
        )
        version_text = "\n".join((stdout, stderr)).strip()
        if returncode != 0:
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
        _, stdout, stderr = _run_bounded_command(
            [binary, "--help"], cwd=None, timeout=min(10, remaining), context=context,
        )
        help_text = "\n".join((stdout, stderr))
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
            if is_sensitive_filename(filename):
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
    synctex: bool = True,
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
    if "synctex" not in lowered_help:
        raise RuntimeError("The LaTeX binary lacks SyncTeX control.")
    synctex_flag = "--synctex" if "--synctex" in lowered_help else "-synctex"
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
        f"{synctex_flag}={int(synctex)}",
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
    synctex_path = pdf_path.with_suffix(".synctex.gz")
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
        "synctex_path": str(synctex_path),
        "synctex_exists": synctex_path.is_file(),
        "log_path": str(log_path),
        "errors": errors[:30],
        "warnings": warnings[:30],
        "warnings_count": warnings_count,
        "errors_count": errors_count,
    }


def _validate_compile(
    file_path: str,
    engine: str,
    runs: str | int,
    output_dir: str | None,
    clean_aux: bool,
    timeout_seconds: int | None,
    synctex: bool,
    async_mode: bool,
) -> tuple[Path, Path, str, int]:
    max_timeout = 300 if async_mode else 110
    timeout = LATEX_TIMEOUT_SECONDS if timeout_seconds is None else timeout_seconds
    if (
        isinstance(timeout, bool) or not isinstance(timeout, int) or timeout < 1
        or (timeout_seconds is not None and timeout > max_timeout)
    ):
        raise ValueError(f"timeout_seconds must be an integer between 1 and {max_timeout}.")
    if not isinstance(clean_aux, bool):
        raise ValueError("clean_aux must be a boolean.")
    if not isinstance(synctex, bool):
        raise ValueError("synctex must be a boolean.")
    if runs != "auto" and (
        isinstance(runs, bool) or not isinstance(runs, int) or not 1 <= runs <= 3
    ):
        raise ValueError("runs must be 'auto' or an integer between 1 and 3.")
    if not 1 <= LATEX_MAX_RUNS <= 3:
        raise ValueError("LATEX_MAX_RUNS must be between 1 and 3.")
    if LATEX_DISTRO not in {"auto", "miktex", "texlive"}:
        raise ValueError("LATEX_DISTRO must be 'auto', 'miktex', or 'texlive'.")
    target, output = _validate_paths(file_path, output_dir)
    selected_engine = _choose_engine(target, engine)
    pdf_path = output / f"{target.stem}.pdf"
    log_path = output / f"{target.stem}.log"
    generated_paths = (
        pdf_path,
        log_path,
        pdf_path.with_suffix(".synctex.gz"),
        pdf_path.with_suffix(".synctex"),
        *(output / f"{target.stem}{suffix}" for suffix in _AUXILIARY_SUFFIXES),
    )
    for generated in generated_paths:
        _safe_output_file(generated)
    return target, output, selected_engine, min(timeout, max_timeout)


def _compile_sync(
    file_path: str,
    engine: str,
    runs: str | int,
    output_dir: str | None,
    clean_aux: bool,
    timeout_seconds: int | None,
    synctex: bool = True,
    context: JobContext | None = None,
) -> dict[str, Any]:
    started_at = time.monotonic()
    target, output, selected_engine, effective_timeout = _validate_compile(
        file_path, engine, runs, output_dir, clean_aux, timeout_seconds, synctex,
        async_mode=context is not None,
    )
    pdf_path = output / f"{target.stem}.pdf"
    log_path = output / f"{target.stem}.log"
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
    try:
        _, detected_distro, help_text = _engine_info(
            binary,
            started_at + effective_timeout,
            context,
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
            synctex,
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
    if not _acquire_until(_COMPILE_LOCK, started_at + effective_timeout, context):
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
            if context is not None:
                context.check_cancelled()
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
                with track_worker(context, process.pid):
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
    synctex: bool = True,
    async_mode: bool = False,
) -> dict[str, Any]:
    if engine not in {"auto", "lualatex", "xelatex", "pdflatex"}:
        raise ValueError("engine must be 'auto', 'lualatex', 'xelatex', or 'pdflatex'.")
    if not isinstance(async_mode, bool):
        raise ValueError("async_mode must be a boolean.")
    inputs = (file_path, engine, runs, output_dir, clean_aux, timeout_seconds, synctex)
    if not async_mode:
        return await asyncio.to_thread(_compile_sync, *inputs)

    target, output, selected_engine, timeout = await asyncio.to_thread(
        _validate_compile, *inputs, async_mode=True,
    )

    def runner(context: JobContext) -> dict[str, Any]:
        # Revalidate the resolved paths before executing a queued compilation.
        return _compile_sync(
            str(target), selected_engine, runs, str(output), clean_aux, timeout, synctex, context,
        )

    job = get_job_manager().submit("compile_latex", runner)
    return {"job_id": job["job_id"], "job_type": job["type"], "status": job["status"]}


BibTool = Literal["auto", "biber", "bibtex"]

_AUX_TOOL_INFO_LOCK = threading.Lock()
_AUX_TOOL_INFO_CACHE: dict[str, tuple[str | None, str]] = {}
_CHKTEX_FIELD_SEP = "\x1f"
_CHKTEX_FORMAT = (
    f"%f{_CHKTEX_FIELD_SEP}%l{_CHKTEX_FIELD_SEP}%c{_CHKTEX_FIELD_SEP}"
    f"%d{_CHKTEX_FIELD_SEP}%k{_CHKTEX_FIELD_SEP}%n{_CHKTEX_FIELD_SEP}%m\n"
)
_CHKTEX_VERSION_PATTERN = re.compile(r"ChkTeX\s+v?(\d+\.\d+(?:\.\d+)?)", re.IGNORECASE)
_CHKTEX_IGNORE_TOKEN = re.compile(r"^\d{1,2}$")
_CHKTEX_LONG_LINE_WARNING = re.compile(
    r"does not handle lines over|over\s+\d+\s+bytes",
    re.IGNORECASE,
)
_BIBER_VERSION_PATTERN = re.compile(r"biber\s+version:\s*(\S+)", re.IGNORECASE)
_BIBER_ERROR_LINE = re.compile(r"(?:^|>\s*)(ERROR|FATAL)\s*-\s*(.+)$")
_BIBER_WARN_LINE = re.compile(r"(?:^|>\s*)WARN\s*-\s*(.+)$")
_BIBER_MISSING_CITE = re.compile(
    r"(?:I didn't find a database entry for|could not find (?:a )?database entry for)\s+['\"]([^'\"]+)['\"]",
    re.IGNORECASE,
)
_BIBER_SUMMARY_ERRORS = re.compile(r"INFO\s*-\s*ERRORS:\s*(\d+)")
_BIBER_SUMMARY_WARNINGS = re.compile(r"INFO\s*-\s*WARNINGS:\s*(\d+)")
_BIBTEX_MISSING_CITE = re.compile(
    r"""Warning--I didn't find a database entry for\s+"([^"]+)" """.rstrip()
)
_BIBTEX_ERROR_PATTERNS = (
    re.compile(r"---line\s+\d+\s+of\s+file\s+"),
    re.compile(r"^I couldn't open "),
    re.compile(r"^I found no "),
    re.compile(r"^Illegal, another "),
    re.compile(r"^Repeated entry"),
    re.compile(r"^White space in argument"),
    re.compile(r"^Too many commas in name"),
    re.compile(r"^Error:\s*"),
)
_BIB_ALLOWED_SUFFIXES = {".tex", ".aux", ".bcf"}
_MAX_BIB_MISSING_CITATIONS = 50


def _run_bounded_command(
    arguments: list[str],
    cwd: Path | None,
    timeout: float,
    capture_output: bool = True,
    context: JobContext | None = None,
) -> tuple[int, str, str]:
    if context is not None:
        context.check_cancelled()
    stdout_target = subprocess.PIPE if capture_output else subprocess.DEVNULL
    stderr_target = subprocess.PIPE if capture_output else subprocess.DEVNULL
    process = subprocess.Popen(
        arguments,
        cwd=cwd,
        shell=False,
        stdin=subprocess.DEVNULL,
        stdout=stdout_target,
        stderr=stderr_target,
        text=capture_output,
        encoding="utf-8" if capture_output else None,
        errors="replace" if capture_output else None,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
    try:
        with track_worker(context, process.pid):
            stdout, stderr = process.communicate(timeout=timeout)
    except subprocess.TimeoutExpired:
        _terminate_process_tree(process)
        if process.stdout is not None:
            process.stdout.close()
        if process.stderr is not None:
            process.stderr.close()
        raise
    return process.returncode, stdout or "", stderr or ""


def _aux_tool_info(binary: str, deadline: float) -> tuple[str | None, str]:
    remaining = deadline - time.monotonic()
    if remaining <= 0 or not _AUX_TOOL_INFO_LOCK.acquire(timeout=remaining):
        raise subprocess.TimeoutExpired(binary, 0)
    try:
        cached = _AUX_TOOL_INFO_CACHE.get(binary)
        if cached is not None:
            return cached
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise subprocess.TimeoutExpired(binary, 0)
        version_rc, version_out, version_err = _run_bounded_command(
            [binary, "--version"],
            cwd=None,
            timeout=min(30, remaining),
            capture_output=True,
        )
        version_text = "\n".join(part for part in (version_out, version_err) if part).strip()
        if version_rc != 0 and not version_text:
            raise RuntimeError("Could not query tool version.")
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise subprocess.TimeoutExpired(binary, 0)
        help_rc, help_out, help_err = _run_bounded_command(
            [binary, "--help"],
            cwd=None,
            timeout=min(30, remaining),
            capture_output=True,
        )
        help_text = "\n".join(part for part in (help_out, help_err) if part)
        if help_rc != 0 and not help_text.strip():
            raise RuntimeError("Could not query tool help output.")
        info = (version_text[:1000] if version_text else None, help_text)
        _AUX_TOOL_INFO_CACHE[binary] = info
        return info
    finally:
        _AUX_TOOL_INFO_LOCK.release()


def _parse_chktex_ignore_warnings(raw_value: str) -> list[str]:
    if not raw_value.strip():
        return []
    flags: list[str] = []
    seen: set[str] = set()
    for token in re.split(r"[\s,]+", raw_value.strip()):
        if not token:
            continue
        if not _CHKTEX_IGNORE_TOKEN.fullmatch(token):
            raise ValueError(
                "CHKTEX_IGNORE_WARNINGS must contain comma- or space-separated warning numbers."
            )
        number = int(token)
        if number < 1 or number > 99:
            raise ValueError(
                "CHKTEX_IGNORE_WARNINGS warning numbers must be between 1 and 99."
            )
        normalized = str(number)
        if normalized not in seen:
            seen.add(normalized)
            flags.append(f"-n{normalized}")
    return flags


def _extract_chktex_version(version_text: str | None) -> str | None:
    if not version_text:
        return None
    match = _CHKTEX_VERSION_PATTERN.search(version_text)
    if match:
        return match.group(1)
    first_line = next((line.strip() for line in version_text.splitlines() if line.strip()), "")
    return first_line[:120] or None


def _chktex_windows_note(version: str | None) -> str | None:
    if os.name != "nt":
        return None
    match = re.match(r"^(\d+)\.(\d+)(?:\.(\d+))?$", (version or "").strip())
    if match is None:
        return (
            "Could not verify the ChkTeX version on Windows; older builds may "
            "mishandle lines longer than 509 bytes."
        )
    parsed = (
        int(match.group(1)),
        int(match.group(2)),
        int(match.group(3) or "0"),
    )
    if parsed < (1, 7, 10):
        return (
            f"ChkTeX {version} on Windows may mishandle lines longer than 509 bytes "
            "(BUFSIZ limit), which can shift line numbers or miss issues. Wrap long "
            "lines or upgrade ChkTeX when a newer build is available."
        )
    return None


def _validate_check_latex_path(file_path: str) -> Path:
    requested = Path(file_path).expanduser()
    if requested.suffix.lower() != ".tex":
        raise ValueError("file_path must point to a .tex file.")
    if requested.is_symlink():
        raise PermissionError("Symbolic links cannot be checked.")
    target = resolve_safe_path(file_path, require_writable=False)
    ensure_not_sensitive(target)
    if not target.exists() or not target.is_file():
        raise FileNotFoundError(f"TeX file not found: {target}")
    _validate_directory(target.parent, require_writable=False)
    return target


def _chktex_arguments(
    binary: str,
    help_text: str,
    target: Path,
    ignore_flags: list[str],
) -> list[str]:
    if not re.search(r"(?m)^\s*-f\b", help_text):
        raise RuntimeError("chktex does not support the required -f format flag.")
    if ignore_flags and not re.search(r"(?m)^\s*-n\b", help_text):
        raise RuntimeError("chktex does not support the -n warning suppression flag.")
    arguments = [binary, "-q", "-v0"]
    if re.search(r"(?m)^\s*-I\b", help_text):
        arguments.append("-I0")
    arguments.extend(["-f", _CHKTEX_FORMAT])
    arguments.extend(ignore_flags)
    arguments.append(f".{os.sep}{target.name}")
    return arguments


def _to_int(value: str) -> int:
    try:
        return int(value.strip())
    except ValueError:
        return 0


def _parse_chktex_output(
    output: str,
    max_issues: int,
) -> tuple[list[dict[str, Any]], int, bool]:
    issues: list[dict[str, Any]] = []
    issues_count = 0
    for line in output.splitlines():
        if not line.strip():
            continue
        parts = line.split(_CHKTEX_FIELD_SEP, 6)
        if len(parts) != 7:
            continue
        file_name, line_str, col_str, len_str, kind, code_str, message = parts
        issues_count += 1
        if len(issues) < max_issues:
            issues.append(
                {
                    "file": file_name.strip()[:300],
                    "line": _to_int(line_str),
                    "column": _to_int(col_str),
                    "length": _to_int(len_str),
                    "kind": kind.strip()[:50],
                    "code": _to_int(code_str),
                    "message": message.strip()[:500],
                }
            )
    return issues, issues_count, issues_count > max_issues


def _chktex_result(
    status: str,
    target: Path,
    chktex_version: str | None,
    issues: list[dict[str, Any]],
    issues_count: int,
    truncated: bool,
    started_at: float,
    note: str | None,
    warnings: list[str],
) -> dict[str, Any]:
    return {
        "status": status,
        "file_path": str(target),
        "chktex_version": chktex_version,
        "issues": issues,
        "issues_count": issues_count,
        "truncated": truncated,
        "duration_seconds": round(time.monotonic() - started_at, 3),
        "note": note,
        "warnings": warnings[:20],
    }


def _check_latex_sync(
    file_path: str,
    max_issues: int,
    timeout_seconds: int,
) -> dict[str, Any]:
    started_at = time.monotonic()
    if isinstance(max_issues, bool) or not isinstance(max_issues, int) or not 1 <= max_issues <= 500:
        raise ValueError("max_issues must be an integer between 1 and 500.")
    if (
        isinstance(timeout_seconds, bool)
        or not isinstance(timeout_seconds, int)
        or not 1 <= timeout_seconds <= 110
    ):
        raise ValueError("timeout_seconds must be an integer between 1 and 110.")
    target = _validate_check_latex_path(file_path)
    ignore_flags = _parse_chktex_ignore_warnings(CHKTEX_IGNORE_WARNINGS)
    binary = _locate_engine("chktex")
    if binary is None:
        return _chktex_result(
            "unavailable",
            target,
            None,
            [],
            0,
            False,
            started_at,
            None,
            [
                "chktex was not found. Install MiKTeX or TeX Live with chktex, "
                "or configure LATEX_BIN_DIR."
            ],
        )
    try:
        version_text, help_text = _aux_tool_info(binary, started_at + timeout_seconds)
    except subprocess.TimeoutExpired:
        return _chktex_result(
            "timeout",
            target,
            None,
            [],
            0,
            False,
            started_at,
            None,
            ["Timed out while inspecting chktex."],
        )
    except (OSError, subprocess.SubprocessError, RuntimeError) as exc:
        return _chktex_result(
            "unavailable",
            target,
            None,
            [],
            0,
            False,
            started_at,
            None,
            [f"Could not inspect chktex: {exc}"],
        )
    chktex_version = _extract_chktex_version(version_text)
    note = _chktex_windows_note(chktex_version)
    try:
        arguments = _chktex_arguments(binary, help_text, target, ignore_flags)
    except RuntimeError as exc:
        return _chktex_result(
            "unavailable",
            target,
            chktex_version,
            [],
            0,
            False,
            started_at,
            note,
            [str(exc)],
        )
    remaining = timeout_seconds - (time.monotonic() - started_at)
    if remaining <= 0:
        return _chktex_result(
            "timeout",
            target,
            chktex_version,
            [],
            0,
            False,
            started_at,
            note,
            ["Timed out while preparing chktex."],
        )
    try:
        returncode, stdout, stderr = _run_bounded_command(
            arguments,
            cwd=target.parent,
            timeout=remaining,
            capture_output=True,
        )
    except subprocess.TimeoutExpired:
        return _chktex_result(
            "timeout",
            target,
            chktex_version,
            [],
            0,
            False,
            started_at,
            note,
            ["chktex timed out."],
        )
    except OSError as exc:
        return _chktex_result(
            "unavailable",
            target,
            chktex_version,
            [],
            0,
            False,
            started_at,
            note,
            [f"Could not start chktex: {exc}"],
        )
    issues, issues_count, truncated = _parse_chktex_output(stdout, max_issues)
    warnings = [
        line.strip()[:500]
        for line in stderr.splitlines()
        if line.strip()
    ][:20]
    for warning in warnings:
        if _CHKTEX_LONG_LINE_WARNING.search(warning) and note is None:
            note = warning
            break
    has_fatal_stderr = any(
        "Unable to open" in warning or "ERROR --" in warning
        for warning in warnings
    )
    if returncode in {0, 2, 3} and not (returncode == 0 and issues_count == 0 and has_fatal_stderr):
        status = "success"
    else:
        status = "error"
    return _chktex_result(
        status,
        target,
        chktex_version,
        issues,
        issues_count,
        truncated,
        started_at,
        note,
        warnings,
    )


async def check_latex(
    file_path: str,
    max_issues: int = 50,
    timeout_seconds: int = 30,
) -> dict[str, Any]:
    return await asyncio.to_thread(
        _check_latex_sync,
        file_path,
        max_issues,
        timeout_seconds,
    )


def _extract_bib_version(tool: str, version_text: str | None) -> str | None:
    if not version_text:
        return None
    if tool == "biber":
        match = _BIBER_VERSION_PATTERN.search(version_text)
        if match:
            return match.group(1)
    first_line = next((line.strip() for line in version_text.splitlines() if line.strip()), "")
    return first_line[:160] or None


def _validate_bib_paths(
    file_path: str,
    requested_tool: str,
) -> tuple[str, Path, Path, Path, Path]:
    if requested_tool not in {"auto", "biber", "bibtex"}:
        raise ValueError("tool must be 'auto', 'biber', or 'bibtex'.")
    requested = Path(file_path).expanduser()
    suffix = requested.suffix.lower()
    if suffix not in _BIB_ALLOWED_SUFFIXES:
        raise ValueError("file_path must point to a .tex, .aux, or .bcf file.")
    if requested.is_symlink():
        raise PermissionError("Symbolic links cannot be processed.")
    target = resolve_safe_path(file_path, require_writable=True)
    ensure_not_sensitive(target)
    work_dir = _validate_directory(target.parent, require_writable=True)
    _ensure_no_sensitive_descendants(work_dir)
    job = target.stem
    bcf_path = work_dir / f"{job}.bcf"
    aux_path = work_dir / f"{job}.aux"
    bbl_path = work_dir / f"{job}.bbl"
    log_path = work_dir / f"{job}.blg"
    _safe_output_file(bbl_path)
    _safe_output_file(log_path)
    if suffix == ".tex" and not target.is_file():
        raise FileNotFoundError(f"TeX file not found: {target}")
    if suffix in {".aux", ".bcf"} and not target.is_file():
        raise FileNotFoundError(
            f"Auxiliary file not found: {target.name}. Run compile_latex first."
        )
    if requested_tool == "auto":
        if bcf_path.is_symlink():
            raise PermissionError(f"Symbolic link is not allowed: {bcf_path.name}")
        if bcf_path.is_file():
            selected_tool = "biber"
            input_file = bcf_path
        else:
            if aux_path.is_symlink():
                raise PermissionError(f"Symbolic link is not allowed: {aux_path.name}")
            if aux_path.is_file():
                selected_tool = "bibtex"
                input_file = aux_path
            else:
                raise FileNotFoundError(
                    f"No bibliography auxiliary file ({bcf_path.name} or {aux_path.name}) "
                    "found. Run compile_latex first."
                )
    elif requested_tool == "biber":
        if bcf_path.is_symlink():
            raise PermissionError(f"Symbolic link is not allowed: {bcf_path.name}")
        if not bcf_path.is_file():
            raise FileNotFoundError(
                f"Biber control file not found: {bcf_path.name}. Run compile_latex first."
            )
        selected_tool = "biber"
        input_file = bcf_path
    else:
        if aux_path.is_symlink():
            raise PermissionError(f"Symbolic link is not allowed: {aux_path.name}")
        if not aux_path.is_file():
            raise FileNotFoundError(
                f"BibTeX auxiliary file not found: {aux_path.name}. Run compile_latex first."
            )
        selected_tool = "bibtex"
        input_file = aux_path
    ensure_not_sensitive(input_file)
    return selected_tool, work_dir, input_file, bbl_path, log_path


def _bib_arguments(
    binary: str,
    tool: str,
    help_text: str,
    input_file: Path,
    validate_datamodel: bool,
) -> list[str]:
    arguments = [binary]
    if tool == "biber":
        if re.search(r"(?m)^\s*--onlylog(?:\s|$|=|,)", help_text):
            arguments.append("--onlylog")
        if validate_datamodel:
            if not re.search(r"(?m)^\s*--validate-datamodel(?:\s|$|=|\|)", help_text):
                raise RuntimeError(
                    "The installed biber binary does not support --validate-datamodel."
                )
            arguments.append("--validate-datamodel")
    else:
        disable_installer = re.search(
            r"(?m)^\s*(-{1,2}disable-installer)(?:\s|$|=)",
            help_text,
        )
        if disable_installer:
            arguments.append(disable_installer.group(1))
    arguments.append(f".{os.sep}{input_file.name}")
    return arguments


def _append_unique(items: list[str], seen: set[str], value: str, limit: int) -> None:
    cleaned = value.strip()
    if not cleaned or cleaned in seen:
        return
    seen.add(cleaned)
    if len(items) < limit:
        items.append(cleaned[:200])


def _parse_biber_log(
    log_text: str,
) -> tuple[list[str], list[str], list[str], int, int]:
    errors: list[str] = []
    warnings: list[str] = []
    missing_citations: list[str] = []
    missing_seen: set[str] = set()
    errors_count = 0
    warnings_count = 0
    summary_errors = 0
    summary_warnings = 0
    for line in log_text.splitlines():
        stripped = line.strip()
        if not stripped:
            continue
        error_match = _BIBER_ERROR_LINE.search(stripped)
        if error_match:
            errors_count += 1
            if len(errors) < 30:
                errors.append(error_match.group(2).strip()[:500])
            continue
        warn_match = _BIBER_WARN_LINE.search(stripped)
        if warn_match:
            message = warn_match.group(1).strip()
            warnings_count += 1
            if len(warnings) < 30:
                warnings.append(message[:500])
            cite_match = _BIBER_MISSING_CITE.search(message)
            if cite_match:
                _append_unique(
                    missing_citations,
                    missing_seen,
                    cite_match.group(1),
                    _MAX_BIB_MISSING_CITATIONS,
                )
            continue
        err_sum = _BIBER_SUMMARY_ERRORS.search(stripped)
        if err_sum:
            summary_errors = max(summary_errors, int(err_sum.group(1)))
            continue
        warn_sum = _BIBER_SUMMARY_WARNINGS.search(stripped)
        if warn_sum:
            summary_warnings = max(summary_warnings, int(warn_sum.group(1)))
    errors_count = max(errors_count, summary_errors)
    warnings_count = max(warnings_count, summary_warnings)
    return errors, warnings, missing_citations, errors_count, warnings_count


def _parse_bibtex_log(
    log_text: str,
) -> tuple[list[str], list[str], list[str], int, int]:
    errors: list[str] = []
    warnings: list[str] = []
    missing_citations: list[str] = []
    missing_seen: set[str] = set()
    errors_count = 0
    warnings_count = 0
    for line in log_text.splitlines():
        stripped = line.strip()
        if not stripped:
            continue
        if stripped.startswith("Warning--"):
            warnings_count += 1
            if len(warnings) < 30:
                warnings.append(stripped[:500])
            cite_match = _BIBTEX_MISSING_CITE.search(stripped)
            if cite_match:
                _append_unique(
                    missing_citations,
                    missing_seen,
                    cite_match.group(1),
                    _MAX_BIB_MISSING_CITATIONS,
                )
            continue
        if any(pattern.search(stripped) for pattern in _BIBTEX_ERROR_PATTERNS):
            errors_count += 1
            if len(errors) < 30:
                errors.append(stripped[:500])
    return errors, warnings, missing_citations, errors_count, warnings_count


def _parse_bib_log(
    tool: str,
    log_text: str,
) -> tuple[list[str], list[str], list[str], int, int]:
    if tool == "biber":
        return _parse_biber_log(log_text)
    return _parse_bibtex_log(log_text)


def _bib_result(
    status: str,
    tool: str,
    tool_version: str | None,
    validate_datamodel: bool,
    started_at: float,
    bbl_path: Path,
    log_path: Path,
    errors: list[str],
    warnings: list[str],
    missing_citations: list[str],
    errors_count: int,
    warnings_count: int,
) -> dict[str, Any]:
    return {
        "status": status,
        "tool": tool,
        "tool_version": tool_version,
        "validate_datamodel": validate_datamodel,
        "duration_seconds": round(time.monotonic() - started_at, 3),
        "bbl_path": str(bbl_path),
        "bbl_exists": bbl_path.is_file(),
        "log_path": str(log_path),
        "errors": errors[:30],
        "warnings": warnings[:30],
        "missing_citations": missing_citations[:_MAX_BIB_MISSING_CITATIONS],
        "errors_count": errors_count,
        "warnings_count": warnings_count,
    }


def _run_bib_sync(
    file_path: str,
    tool: str,
    validate_datamodel: bool,
    timeout_seconds: int,
) -> dict[str, Any]:
    started_at = time.monotonic()
    if not isinstance(validate_datamodel, bool):
        raise ValueError("validate_datamodel must be a boolean.")
    if (
        isinstance(timeout_seconds, bool)
        or not isinstance(timeout_seconds, int)
        or not 1 <= timeout_seconds <= 110
    ):
        raise ValueError("timeout_seconds must be an integer between 1 and 110.")
    selected_tool, work_dir, input_file, bbl_path, log_path = _validate_bib_paths(
        file_path,
        tool,
    )
    binary = _locate_engine(selected_tool)
    if binary is None:
        return _bib_result(
            "unavailable",
            selected_tool,
            None,
            validate_datamodel,
            started_at,
            bbl_path,
            log_path,
            [],
            [
                f"{selected_tool} was not found. Install MiKTeX or TeX Live, "
                "or configure LATEX_BIN_DIR."
            ],
            [],
            0,
            1,
        )
    try:
        version_text, help_text = _aux_tool_info(binary, started_at + timeout_seconds)
    except subprocess.TimeoutExpired:
        return _bib_result(
            "timeout",
            selected_tool,
            None,
            validate_datamodel,
            started_at,
            bbl_path,
            log_path,
            [],
            [f"Timed out while inspecting {selected_tool}."],
            [],
            0,
            1,
        )
    except (OSError, subprocess.SubprocessError, RuntimeError) as exc:
        return _bib_result(
            "unavailable",
            selected_tool,
            None,
            validate_datamodel,
            started_at,
            bbl_path,
            log_path,
            [],
            [f"Could not inspect {selected_tool}: {exc}"],
            [],
            0,
            1,
        )
    tool_version = _extract_bib_version(selected_tool, version_text)
    try:
        arguments = _bib_arguments(
            binary,
            selected_tool,
            help_text,
            input_file,
            validate_datamodel,
        )
    except RuntimeError as exc:
        return _bib_result(
            "unavailable",
            selected_tool,
            tool_version,
            validate_datamodel,
            started_at,
            bbl_path,
            log_path,
            [],
            [str(exc)],
            [],
            0,
            1,
        )
    remaining = timeout_seconds - (time.monotonic() - started_at)
    if remaining <= 0:
        return _bib_result(
            "timeout",
            selected_tool,
            tool_version,
            validate_datamodel,
            started_at,
            bbl_path,
            log_path,
            [],
            [f"Timed out while preparing {selected_tool}."],
            [],
            0,
            1,
        )
    if not _COMPILE_LOCK.acquire(timeout=remaining):
        return _bib_result(
            "timeout",
            selected_tool,
            tool_version,
            validate_datamodel,
            started_at,
            bbl_path,
            log_path,
            [],
            ["Timed out waiting for another LaTeX or bibliography task to finish."],
            [],
            0,
            1,
        )
    try:
        remaining = timeout_seconds - (time.monotonic() - started_at)
        if remaining <= 0:
            return _bib_result(
                "timeout",
                selected_tool,
                tool_version,
                validate_datamodel,
                started_at,
                bbl_path,
                log_path,
                [],
                [f"Timed out while preparing {selected_tool}."],
                [],
                0,
                1,
            )
        try:
            returncode, stdout, stderr = _run_bounded_command(
                arguments,
                cwd=work_dir,
                timeout=remaining,
                capture_output=True,
            )
        except subprocess.TimeoutExpired:
            return _bib_result(
                "timeout",
                selected_tool,
                tool_version,
                validate_datamodel,
                started_at,
                bbl_path,
                log_path,
                [],
                [f"{selected_tool} timed out."],
                [],
                0,
                1,
            )
        except OSError as exc:
            return _bib_result(
                "unavailable",
                selected_tool,
                tool_version,
                validate_datamodel,
                started_at,
                bbl_path,
                log_path,
                [],
                [f"Could not start {selected_tool}: {exc}"],
                [],
                0,
                1,
            )
        log_text = _read_log(log_path)
        if not log_text and (stdout or stderr):
            log_text = "\n".join(part for part in (stdout, stderr) if part)
        errors, warnings, missing_citations, errors_count, warnings_count = _parse_bib_log(
            selected_tool,
            log_text,
        )
        if validate_datamodel and selected_tool == "bibtex":
            warnings.append(
                "validate_datamodel only applies to biber and was ignored for bibtex."
            )
            warnings_count += 1
        if not log_path.is_file():
            warnings.append(f"{selected_tool} did not produce a .blg log file.")
            warnings_count += 1
        if returncode != 0 or errors_count > 0 or (not log_path.is_file() and not bbl_path.is_file()):
            status = "error"
        else:
            status = "success"
        return _bib_result(
            status,
            selected_tool,
            tool_version,
            validate_datamodel,
            started_at,
            bbl_path,
            log_path,
            errors,
            warnings,
            missing_citations,
            errors_count,
            warnings_count,
        )
    finally:
        _COMPILE_LOCK.release()


async def run_bib(
    file_path: str,
    tool: BibTool = "auto",
    validate_datamodel: bool = False,
    timeout_seconds: int = 60,
) -> dict[str, Any]:
    if tool not in {"auto", "biber", "bibtex"}:
        raise ValueError("tool must be 'auto', 'biber', or 'bibtex'.")
    return await asyncio.to_thread(
        _run_bib_sync,
        file_path,
        tool,
        validate_datamodel,
        timeout_seconds,
    )


def register_latex_tools(mcp: FastMCP) -> None:
    from tools.shared.annotations import READ_ONLY_LOCAL, WRITE_LOCAL

    mcp.tool(
        description=(
            "Compile a trusted .tex document inside allowed writable directories "
            "with shell escape disabled and return structured PDF and log diagnostics. "
            "Use async_mode for background jobs up to 300 seconds"
        ),
        annotations=WRITE_LOCAL,
    )(compile_latex)
    mcp.tool(
        description=(
            "Lint a .tex document inside allowed directories with chktex using "
            "fixed safe flags and return structured issues"
        ),
        annotations=READ_ONLY_LOCAL,
    )(check_latex)
    mcp.tool(description=check_bib_refs.__doc__, annotations=READ_ONLY_LOCAL)(check_bib_refs)
    mcp.tool(
        description=(
            "Run biber or bibtex for a .tex, .aux, or .bcf file inside allowed "
            "writable directories and return bounded .blg diagnostics"
        ),
        annotations=WRITE_LOCAL,
    )(run_bib)
