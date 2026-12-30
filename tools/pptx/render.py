import io
import math
import os
import re
import shutil
import subprocess
import tempfile
import threading
import time
import zipfile
from contextlib import closing
from pathlib import Path
from typing import Any

import pypdfium2

from config import LIBREOFFICE_BIN, PPTX_RENDER_TIMEOUT_SECONDS
from tools.pdf.reader import _MAX_RENDER_PIXELS, _PDFIUM_LOCK, _render_page_numbers
from tools.shared.safe_io import atomic_output, check_output, checked_path, is_link
from tools.system.jobs import terminate_process_tree_by_pid

_MAX_COMPRESSED_BYTES = 50 * 1024 * 1024
_MAX_UNCOMPRESSED_BYTES = 150 * 1024 * 1024
_MAX_ARCHIVE_ENTRIES = 3000
_MAX_SLIDES_LIMIT = 20
_MAX_TIMEOUT_SECONDS = 180
_MAX_DIAGNOSTIC_CHARS = 2000
_COPY_CHUNK_BYTES = 64 * 1024

_LIBREOFFICE_LOCK = threading.BoundedSemaphore(1)
_SLIDE_PART_PATTERN = re.compile(r"^([0-9]+)(?:\s*-\s*([0-9]+))?$")
_REQUIRED_OOXML_ENTRIES = ("[Content_Types].xml", "ppt/presentation.xml")

_SAFE_ENV_KEYS = (
    "PATH",
    "PATHEXT",
    "SYSTEMROOT",
    "WINDIR",
    "COMSPEC",
    "OS",
    "SYSTEMDRIVE",
    "NUMBER_OF_PROCESSORS",
    "PROCESSOR_ARCHITECTURE",
    "PROGRAMFILES",
    "PROGRAMFILES(X86)",
    "COMMONPROGRAMFILES",
    "LANG",
    "LC_ALL",
    "LC_CTYPE",
    "XDG_RUNTIME_DIR",
    "FONTCONFIG_PATH",
    "FONTCONFIG_FILE",
)


def _windows_libreoffice_candidates() -> list[Path]:
    if os.name != "nt":
        return []
    candidates: list[Path] = []
    for env_key in ("PROGRAMFILES", "PROGRAMFILES(X86)"):
        base = os.environ.get(env_key, "").strip()
        if base:
            candidates.append(Path(base) / "LibreOffice" / "program" / "soffice.exe")
    local_app_data = os.environ.get("LOCALAPPDATA", "").strip()
    if local_app_data:
        candidates.append(Path(local_app_data) / "Programs" / "LibreOffice" / "program" / "soffice.exe")
    return candidates


def _locate_libreoffice() -> str | None:
    configured = LIBREOFFICE_BIN.strip()
    if configured:
        candidate = Path(configured).expanduser()
        if candidate.is_file():
            return str(candidate.resolve())
        if candidate.is_dir():
            for exe_name in ("soffice.exe", "soffice", "libreoffice"):
                nested = candidate / exe_name
                if nested.is_file():
                    return str(nested.resolve())
        resolved = shutil.which(configured)
        if resolved:
            return resolved
    for name in ("soffice", "libreoffice"):
        found = shutil.which(name)
        if found:
            return found
    for candidate in _windows_libreoffice_candidates():
        if candidate.is_file():
            return str(candidate.resolve())
    return None


def _prevalidate_slides_arg(slides: str | list[int] | None, max_slides: int) -> None:
    if slides is None:
        return
    if isinstance(slides, str):
        parts = slides.split(",")
        count = 0
        for part in parts:
            match = _SLIDE_PART_PATTERN.fullmatch(part.strip())
            if not match:
                raise ValueError("Use slide numbers or ranges such as '1,3-5'.")
            start = int(match[1])
            end = int(match[2] or match[1])
            if start < 1 or start > end:
                raise ValueError("Slide ranges must use positive ascending numbers.")
            count += end - start + 1
            if count > max_slides:
                raise ValueError(f"At most {max_slides} slides may be rendered.")
        return
    if isinstance(slides, list):
        if not 1 <= len(slides) <= max_slides:
            raise ValueError(f"Choose between 1 and {max_slides} slides.")
        if any(type(n) is not int or n < 1 for n in slides):
            raise ValueError("Slide numbers must be positive integers.")
        return
    raise ValueError("slides must be None, a range string such as '1,3-5', or a list of integers.")


def _read_and_validate_pptx_bytes(source: Path) -> bytes:
    if is_link(source):
        raise PermissionError("Symbolic link targets are denied.")
    size = source.stat().st_size
    if size <= 0:
        raise ValueError("PPTX file is empty.")
    if size > _MAX_COMPRESSED_BYTES:
        raise ValueError(
            f"PPTX file exceeds the {_MAX_COMPRESSED_BYTES // (1024 * 1024)} MiB size limit."
        )
    raw_bytes = source.read_bytes()
    if len(raw_bytes) > _MAX_COMPRESSED_BYTES:
        raise ValueError(
            f"PPTX file exceeds the {_MAX_COMPRESSED_BYTES // (1024 * 1024)} MiB size limit."
        )
    try:
        with zipfile.ZipFile(io.BytesIO(raw_bytes), "r") as archive:
            infos = archive.infolist()
            if len(infos) > _MAX_ARCHIVE_ENTRIES:
                raise ValueError(
                    f"PPTX archive exceeds the {_MAX_ARCHIVE_ENTRIES}-entry safety limit."
                )
            seen_names: set[str] = set()
            declared_uncompressed = 0
            for info in infos:
                if info.flag_bits & 0x1:
                    raise ValueError("Encrypted PPTX archives are not supported.")
                if info.filename in seen_names:
                    raise ValueError(f"Duplicate ZIP entry in PPTX archive: {info.filename}")
                seen_names.add(info.filename)
                declared_uncompressed += max(0, info.file_size)
                if declared_uncompressed > _MAX_UNCOMPRESSED_BYTES:
                    raise ValueError(
                        f"PPTX archive exceeds the {_MAX_UNCOMPRESSED_BYTES // (1024 * 1024)} MiB "
                        "uncompressed size limit."
                    )
            for required in _REQUIRED_OOXML_ENTRIES:
                if required not in seen_names:
                    raise ValueError(f"Invalid PPTX package: missing required entry '{required}'.")
            actual_uncompressed = 0
            for info in infos:
                if info.is_dir():
                    continue
                with archive.open(info, "r") as member:
                    while True:
                        chunk = member.read(_COPY_CHUNK_BYTES)
                        if not chunk:
                            break
                        actual_uncompressed += len(chunk)
                        if actual_uncompressed > _MAX_UNCOMPRESSED_BYTES:
                            raise ValueError(
                                f"PPTX archive exceeds the {_MAX_UNCOMPRESSED_BYTES // (1024 * 1024)} MiB "
                                "uncompressed size limit."
                            )
    except zipfile.BadZipFile as exc:
        raise ValueError(f"Corrupted or invalid PPTX ZIP archive: {exc}") from exc
    return raw_bytes


def _sanitized_libreoffice_env(profile_dir: Path, tmp_dir: Path) -> dict[str, str]:
    env: dict[str, str] = {}
    for key in _SAFE_ENV_KEYS:
        value = os.environ.get(key)
        if value is not None:
            env[key] = value
    env["TEMP"] = str(tmp_dir)
    env["TMP"] = str(tmp_dir)
    env["TMPDIR"] = str(tmp_dir)
    env["HOME"] = str(profile_dir)
    if os.name == "nt":
        env["USERPROFILE"] = str(profile_dir)
        env["APPDATA"] = str(profile_dir)
        env["LOCALAPPDATA"] = str(profile_dir)
    else:
        env["XDG_CONFIG_HOME"] = str(profile_dir / "config")
        env["XDG_CACHE_HOME"] = str(profile_dir / "cache")
    return env


def _bound_output(stdout: str, stderr: str) -> str:
    combined = "\n".join(part.strip() for part in (stderr, stdout) if part and part.strip()).strip()
    if len(combined) <= _MAX_DIAGNOSTIC_CHARS:
        return combined
    return combined[:_MAX_DIAGNOSTIC_CHARS].rstrip() + "\n... [truncated]"


def _convert_pptx_to_pdf(
    soffice_bin: str,
    staging_input: Path,
    profile_dir: Path,
    out_dir: Path,
    tmp_dir: Path,
    timeout_seconds: int,
) -> Path:
    deadline = time.monotonic() + timeout_seconds
    if not _LIBREOFFICE_LOCK.acquire(timeout=timeout_seconds):
        raise TimeoutError(
            f"Timed out waiting for another LibreOffice conversion after {timeout_seconds} seconds."
        )
    try:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise TimeoutError(f"LibreOffice conversion timed out after {timeout_seconds} seconds.")
        args = [
            soffice_bin,
            f"-env:UserInstallation={profile_dir.resolve().as_uri()}",
            "--headless",
            "--nologo",
            "--nodefault",
            "--norestore",
            "--nolockcheck",
            "--invisible",
            "--convert-to",
            "pdf",
            "--outdir",
            str(out_dir),
            str(staging_input),
        ]
        env = _sanitized_libreoffice_env(profile_dir, tmp_dir)
        process = subprocess.Popen(
            args,
            cwd=str(out_dir),
            env=env,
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
            stdout, stderr = process.communicate(timeout=remaining)
        except subprocess.TimeoutExpired as exc:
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
            raise TimeoutError(
                f"LibreOffice PDF conversion timed out after {timeout_seconds} seconds."
            ) from exc

        if process.returncode != 0:
            details = _bound_output(stdout or "", stderr or "")
            suffix = f": {details}" if details else ""
            raise RuntimeError(
                f"LibreOffice failed to convert PPTX to PDF (exit code {process.returncode}){suffix}"
            )
        expected_pdf = out_dir / f"{staging_input.stem}.pdf"
        if not expected_pdf.is_file() or is_link(expected_pdf) or expected_pdf.stat().st_size == 0:
            details = _bound_output(stdout or "", stderr or "")
            suffix = f": {details}" if details else ""
            raise RuntimeError(f"LibreOffice did not produce a valid PDF file{suffix}")
        return expected_pdf
    finally:
        _LIBREOFFICE_LOCK.release()


def render_pptx_slides(
    file_path: str,
    slides: str | list[int] | None = None,
    output_dir: str | None = None,
    dpi: int = 150,
    max_slides: int = 10,
    keep_pdf: bool = False,
    timeout_seconds: int | None = None,
) -> dict[str, Any]:
    """Render PowerPoint (.pptx) slides to PNG images via headless LibreOffice and PDFium, replacing previous renders of the same name and returning metadata."""
    source = checked_path(file_path, writable=False)
    if source.suffix.lower() != ".pptx":
        raise ValueError("file_path must point to a .pptx file.")
    if not source.is_file():
        raise FileNotFoundError(f"PPTX file not found: {source}")
    directory = checked_path(source.parent if output_dir is None else output_dir, writable=True)
    if directory.exists() and not directory.is_dir():
        raise NotADirectoryError(f"Expected an output directory: {directory}")
    if type(max_slides) is not int or not 1 <= max_slides <= _MAX_SLIDES_LIMIT:
        raise ValueError(f"max_slides must be an integer between 1 and {_MAX_SLIDES_LIMIT}.")
    if type(dpi) is not int:
        raise ValueError("dpi must be an integer.")
    if not isinstance(keep_pdf, bool):
        raise ValueError("keep_pdf must be a boolean.")
    if timeout_seconds is None:
        effective_timeout = max(1, min(_MAX_TIMEOUT_SECONDS, int(PPTX_RENDER_TIMEOUT_SECONDS)))
    elif type(timeout_seconds) is not int or not 1 <= timeout_seconds <= _MAX_TIMEOUT_SECONDS:
        raise ValueError(f"timeout_seconds must be an integer between 1 and {_MAX_TIMEOUT_SECONDS}.")
    else:
        effective_timeout = timeout_seconds

    _prevalidate_slides_arg(slides, max_slides)
    dpi = min(300, max(72, dpi))
    scale = dpi / 72

    pdf_output_path: Path | None = None
    if keep_pdf:
        pdf_output_path = checked_path(directory / f"{source.stem}.pdf", writable=True)
        check_output(pdf_output_path, overwrite=True)

    raw_bytes = _read_and_validate_pptx_bytes(source)

    soffice_bin = _locate_libreoffice()
    if soffice_bin is None:
        raise RuntimeError(
            "LibreOffice (soffice) was not found. Install LibreOffice or set LIBREOFFICE_BIN "
            "in .env or settings.toml."
        )

    rendered_slides: list[dict[str, Any]] = []
    with tempfile.TemporaryDirectory(prefix="mcp_pptx_render_") as temp_dir_name:
        temp_root = Path(temp_dir_name)
        staging_input = temp_root / "input.pptx"
        profile_dir = temp_root / "profile"
        out_temp_dir = temp_root / "out"
        tmp_env_dir = temp_root / "tmp"
        profile_dir.mkdir()
        out_temp_dir.mkdir()
        tmp_env_dir.mkdir()
        staging_input.write_bytes(raw_bytes)

        converted_pdf = _convert_pptx_to_pdf(
            soffice_bin=soffice_bin,
            staging_input=staging_input,
            profile_dir=profile_dir,
            out_dir=out_temp_dir,
            tmp_dir=tmp_env_dir,
            timeout_seconds=effective_timeout,
        )

        with _PDFIUM_LOCK, closing(pypdfium2.PdfDocument(str(converted_pdf))) as document:
            total_slides = len(document)
            if total_slides < 1:
                raise RuntimeError("LibreOffice produced a PDF with 0 pages.")
            if slides is None:
                count = min(total_slides, max_slides)
                numbers = list(range(1, count + 1))
                truncated = total_slides > max_slides
                next_slide: int | None = count + 1 if truncated else None
            else:
                numbers = _render_page_numbers(slides, total_slides, max_slides)
                truncated = False
                next_slide = None

            destinations = [
                checked_path(directory / f"{source.stem}_slide_{number}.png", writable=True)
                for number in numbers
            ]
            for number in numbers:
                with closing(document[number - 1]) as page:
                    width = math.ceil(page.get_width() * scale)
                    height = math.ceil(page.get_height() * scale)
                    if width * height > _MAX_RENDER_PIXELS:
                        raise ValueError(
                            f"Slide {number} exceeds the {_MAX_RENDER_PIXELS}-pixel limit."
                        )

            for number, path in zip(numbers, destinations):
                with closing(document[number - 1]) as page:
                    with closing(page.render(scale=scale)) as bitmap, bitmap.to_pil() as image:
                        with atomic_output(path, overwrite=True) as temporary:
                            image.save(temporary, format="PNG", dpi=(dpi, dpi))
                        rendered_slides.append({
                            "slide": number,
                            "path": str(path),
                            "width": image.width,
                            "height": image.height,
                            "size_bytes": path.stat().st_size,
                        })

        if pdf_output_path is not None:
            with atomic_output(pdf_output_path, overwrite=True) as temporary:
                shutil.copyfile(converted_pdf, temporary)

    return {
        "source_pptx": str(source),
        "output_dir": str(directory),
        "total_slides": total_slides,
        "dpi": dpi,
        "truncated": truncated,
        "next_slide": next_slide,
        "rendered_slides": rendered_slides,
        "pdf_path": str(pdf_output_path) if pdf_output_path is not None else None,
    }
