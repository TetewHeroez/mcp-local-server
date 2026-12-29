import asyncio
import atexit
import hashlib
import json
import math
import os
import re
import tempfile
import threading
import time
from contextlib import closing
from pathlib import Path
from typing import Any, Literal, TypedDict

import pypdfium2
from fastmcp import FastMCP
from pypdf import PdfReader

from config import (
    OCR_CACHE_DIR,
    OCR_CACHE_MAX_MB,
    OCR_CACHE_TTL_DAYS,
    OCR_DEFAULT_DPI,
    OCR_DEFAULT_IGNORE_RUBY,
    OCR_DEFAULT_LITE,
    OCR_DEVICE,
    OCR_DETECTOR_LIMIT_SIZE,
    OCR_MAX_BATCH_SIZE,
    OCR_MODE,
    OCR_MAX_PAGES_PER_CALL,
    OCR_MIN_TEXT_CHARS,
    OCR_NUM_WORKERS,
    OCR_TIMEOUT_SECONDS,
    OCR_WIDTH_BUDGET,
    OCR_WORKER_IDLE_SECONDS,
    OCR_WORKER_MAX_PAGES,
    OCR_WORKER_MAX_RSS_MB,
    get_allowed_dirs,
    get_read_only_dirs,
)
from security import ensure_not_sensitive, resolve_safe_path
from tools.pdf.ocr_worker import (
    OCRWorkerError,
    OCRWorkerManager,
    OCRWorkerTimeout,
    fallback_profile,
    make_profile,
    profile_summary,
)
from tools.shared.local_ai import ocr_error
from tools.shared.safe_io import atomic_output, checked_path

OCRMethod = Literal["text", "ocr", "ocr_cache"]

# PDFium cannot be called concurrently from multiple server threads.
_PDFIUM_LOCK = threading.Lock()
_MAX_RENDER_PIXELS = 40_000_000
_OCR_CACHE_LOCK = threading.Lock()
_OCR_CACHE_TMP_MAX_AGE_SECONDS = 300.0
_OCR_CACHE_CLEANUP_INTERVAL_SECONDS = 300.0
_OCR_CACHE_CLEANUP_WRITE_THRESHOLD = 20
_OCR_CACHE_LAST_CLEANUP = 0.0
_OCR_CACHE_WRITES_SINCE_CLEANUP = 0

_OCR_WORKER = OCRWorkerManager(
    idle_seconds=OCR_WORKER_IDLE_SECONDS,
    max_pages=OCR_WORKER_MAX_PAGES,
    max_rss_mb=OCR_WORKER_MAX_RSS_MB,
)
atexit.register(_OCR_WORKER.close)


class PDFPage(TypedDict):
    page: int
    method: OCRMethod
    text: str


def _paths_overlap(first: Path, second: Path) -> bool:
    first_path = os.path.normcase(str(first.resolve()))
    second_path = os.path.normcase(str(second.resolve()))
    try:
        common_path = os.path.commonpath((first_path, second_path))
    except ValueError:
        return False
    return common_path in {first_path, second_path}


def _get_cache_directory(warnings: list[str]) -> Path | None:
    local_cache_root = Path(
        os.getenv("LOCALAPPDATA", str(Path.home() / ".cache"))
    )
    candidates = (
        OCR_CACHE_DIR,
        local_cache_root / "mcp-local-server" / ".ocr_cache",
        Path(tempfile.gettempdir()) / "mcp-local-server-ocr-cache",
    )
    protected_roots = get_allowed_dirs(require_configured=False) + get_read_only_dirs()
    for candidate in candidates:
        resolved = candidate.resolve()
        if any(_paths_overlap(resolved, root) for root in protected_roots):
            continue
        try:
            resolved.mkdir(parents=True, exist_ok=True)
        except OSError as exc:
            warnings.append(f"OCR cache is unavailable at {resolved}: {exc}")
            continue
        return resolved
    warnings.append(
        "OCR cache is disabled because no cache directory outside configured roots is available."
    )
    return None


def _hash_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as file:
        for block in iter(lambda: file.read(1024 * 1024), b""):
            digest.update(block)
    return digest.hexdigest()


def inspect_pdf(file_path: str, min_text_chars: int = 20) -> dict[str, Any]:
    requested_path = Path(file_path).expanduser()
    if requested_path.suffix.lower() != ".pdf":
        raise ValueError("file_path must point to a .pdf file.")
    if requested_path.is_symlink():
        raise PermissionError("Symbolic links cannot be inspected.")
    target = resolve_safe_path(file_path)
    ensure_not_sensitive(target)
    if not target.exists() or not target.is_file():
        raise FileNotFoundError(f"PDF file not found: {target}")
    if isinstance(min_text_chars, bool) or not isinstance(min_text_chars, int):
        raise ValueError("min_text_chars must be an integer.")
    if min_text_chars < 0:
        raise ValueError("min_text_chars must not be negative.")
    reader = PdfReader(str(target))
    pages: list[dict[str, int | str]] = []
    for page_number, page in enumerate(reader.pages, start=1):
        extracted = page.extract_text() or ""
        chars_non_ws = len(re.sub(r"\s+", "", extracted))
        kind = (
            "empty"
            if chars_non_ws == 0
            else "scan_likely"
            if chars_non_ws < min_text_chars
            else "text"
        )
        pages.append({
            "page": page_number,
            "chars_non_ws": chars_non_ws,
            "kind": kind,
        })
    page_numbers = {
        kind: [page["page"] for page in pages if page["kind"] == kind]
        for kind in ("text", "scan_likely", "empty")
    }
    page_ranges: list[dict[str, int | str]] = []
    for page in pages:
        kind = str(page["kind"])
        page_number = int(page["page"])
        if (
            page_ranges
            and page_ranges[-1]["kind"] == kind
            and page_ranges[-1]["end_page"] == page_number - 1
        ):
            page_ranges[-1]["end_page"] = page_number
        else:
            page_ranges.append({
                "kind": kind,
                "start_page": page_number,
                "end_page": page_number,
            })
    return {
        "file_path": str(target),
        "size_bytes": target.stat().st_size,
        "total_pages": len(reader.pages),
        "text_pages": page_numbers["text"],
        "scan_likely_pages": page_numbers["scan_likely"],
        "empty_pages": page_numbers["empty"],
        "summary": {
            "text_pages": len(page_numbers["text"]),
            "scan_likely_pages": len(page_numbers["scan_likely"]),
            "empty_pages": len(page_numbers["empty"]),
        },
        "page_ranges": page_ranges,
        "pages": pages,
    }


def _render_page_numbers(pages: str | list[int], total: int, limit: int) -> list[int]:
    if isinstance(pages, str):
        numbers = []
        for part in pages.split(","):
            match = re.fullmatch(r"([0-9]+)(?:\s*-\s*([0-9]+))?", part.strip())
            if not match:
                raise ValueError("Use page numbers or ranges such as '1,3-5'.")
            start = int(match[1])
            end = int(match[2] or match[1])
            if not 1 <= start <= end <= total:
                raise ValueError(f"Page ranges must be between 1 and {total}.")
            if len(numbers) + end - start + 1 > limit:
                raise ValueError(f"At most {limit} pages may be rendered.")
            numbers.extend(range(start, end + 1))
    elif isinstance(pages, list):
        numbers = pages
        if not 1 <= len(numbers) <= limit:
            raise ValueError(f"Choose between 1 and {limit} pages.")
        if any(type(n) is not int or not 1 <= n <= total for n in numbers):
            raise ValueError(f"Page numbers must be integers between 1 and {total}.")
    else:
        raise ValueError("pages must be a range string or a list of integers.")
    return list(dict.fromkeys(numbers))


def render_pdf_page(
    file_path: str,
    pages: str | list[int] = "1",
    output_dir: str | None = None,
    dpi: int = 150,
    max_pages: int = 10,
) -> dict[str, Any]:
    source = checked_path(file_path)
    if source.suffix.lower() != ".pdf":
        raise ValueError("file_path must point to a .pdf file.")
    if not source.is_file():
        raise FileNotFoundError(f"PDF file not found: {source}")
    directory = checked_path(source.parent if output_dir is None else output_dir, writable=True)
    if directory.exists() and not directory.is_dir():
        raise NotADirectoryError(f"Expected an output directory: {directory}")
    if type(max_pages) is not int or not 1 <= max_pages <= 20:
        raise ValueError("max_pages must be an integer between 1 and 20.")
    if type(dpi) is not int:
        raise ValueError("dpi must be an integer.")
    dpi = min(300, max(72, dpi))
    scale = dpi / 72
    rendered_pages = []
    with _PDFIUM_LOCK, closing(pypdfium2.PdfDocument(str(source))) as document:
        numbers = _render_page_numbers(pages, len(document), max_pages)
        destinations = [
            checked_path(directory / f"{source.stem}_page_{number}.png", writable=True)
            for number in numbers
        ]
        for number, path in zip(numbers, destinations):
            with closing(document[number - 1]) as page:
                width = math.ceil(page.get_width() * scale)
                height = math.ceil(page.get_height() * scale)
                if width * height > _MAX_RENDER_PIXELS:
                    raise ValueError(f"Page {number} exceeds the {_MAX_RENDER_PIXELS}-pixel limit.")
                with closing(page.render(scale=scale)) as bitmap, bitmap.to_pil() as image:
                    with atomic_output(path, overwrite=True) as temporary:
                        image.save(temporary, format="PNG", dpi=(dpi, dpi))
                    rendered_pages.append({
                        "page": number,
                        "path": str(path),
                        "width": image.width,
                        "height": image.height,
                        "size_bytes": path.stat().st_size,
                    })
    return {
        "source_pdf": str(source),
        "output_dir": str(directory),
        "dpi": dpi,
        "rendered_pages": rendered_pages,
    }


def _cache_file_path(
    cache_directory: Path,
    file_digest: str,
    page_number: int,
    mode: str,
    lite: bool,
    dpi: int,
    ignore_ruby: bool,
    detector_limit_size: int | None = None,
) -> Path:
    engine_name = "DocumentAnalyzer" if mode == "full" else "OCR"
    cache_parts = [
        file_digest,
        str(page_number),
        f"yomitoku.{engine_name}",
        str(lite),
        str(dpi),
        str(ignore_ruby),
    ]
    if detector_limit_size is not None:
        cache_parts.append(f"detector_limit_size={detector_limit_size}")
    cache_key = "\0".join(cache_parts)
    key_digest = hashlib.sha256(cache_key.encode("utf-8")).hexdigest()
    return cache_directory / f"{key_digest}.json"


def _is_safe_cache_file(entry: Path, cache_root: Path) -> bool:
    if entry.is_symlink():
        return False
    if entry.suffix.lower() not in {".json", ".tmp"}:
        return False
    try:
        resolved = entry.resolve()
    except OSError:
        return False
    if resolved == cache_root or not resolved.is_relative_to(cache_root):
        return False
    try:
        return resolved.is_file()
    except OSError:
        return False


def _cleanup_ocr_cache_locked(
    cache_directory: Path,
    ttl_days: float | None = None,
    max_mb: float | None = None,
    now_epoch: float | None = None,
) -> dict[str, int]:
    effective_ttl = OCR_CACHE_TTL_DAYS if ttl_days is None else ttl_days
    effective_max_mb = OCR_CACHE_MAX_MB if max_mb is None else max_mb
    if effective_ttl < 0 or effective_max_mb < 0:
        raise ValueError("OCR cache limits must not be negative.")
    now = time.time() if now_epoch is None else now_epoch
    cache_root = cache_directory.resolve()
    if not cache_root.exists() or not cache_root.is_dir():
        return {"deleted_files": 0, "freed_bytes": 0, "remaining_files": 0, "remaining_bytes": 0}
    deleted_files = 0
    freed_bytes = 0
    entries: list[tuple[Path, float, int]] = []
    try:
        directory_items = list(cache_root.iterdir())
    except OSError:
        return {"deleted_files": 0, "freed_bytes": 0, "remaining_files": 0, "remaining_bytes": 0}
    tmp_cutoff = now - _OCR_CACHE_TMP_MAX_AGE_SECONDS
    ttl_cutoff = now - (effective_ttl * 86400.0) if effective_ttl > 0 else None
    for entry in directory_items:
        if not _is_safe_cache_file(entry, cache_root):
            continue
        try:
            stat_result = entry.stat()
        except OSError:
            continue
        file_size = stat_result.st_size
        file_mtime = stat_result.st_mtime
        if entry.suffix.lower() == ".tmp":
            if file_mtime < tmp_cutoff:
                try:
                    entry.unlink()
                    deleted_files += 1
                    freed_bytes += file_size
                except OSError:
                    pass
            continue
        if ttl_cutoff is not None and file_mtime < ttl_cutoff:
            try:
                entry.unlink()
                deleted_files += 1
                freed_bytes += file_size
                continue
            except OSError:
                pass
        entries.append((entry, file_mtime, file_size))
    total_bytes = sum(item[2] for item in entries)
    if effective_max_mb > 0:
        max_bytes = int(effective_max_mb * 1024 * 1024)
        if total_bytes > max_bytes:
            target_bytes = int(max_bytes * 0.8)
            remaining_entries: list[tuple[Path, float, int]] = []
            for entry, file_mtime, file_size in sorted(entries, key=lambda item: item[1]):
                if total_bytes > target_bytes:
                    try:
                        entry.unlink()
                        deleted_files += 1
                        freed_bytes += file_size
                        total_bytes -= file_size
                        continue
                    except OSError:
                        pass
                remaining_entries.append((entry, file_mtime, file_size))
            entries = remaining_entries
    return {
        "deleted_files": deleted_files,
        "freed_bytes": freed_bytes,
        "remaining_files": len(entries),
        "remaining_bytes": total_bytes,
    }


def cleanup_ocr_cache(
    cache_directory: Path | None = None,
    ttl_days: float | None = None,
    max_mb: float | None = None,
) -> dict[str, int]:
    global _OCR_CACHE_LAST_CLEANUP, _OCR_CACHE_WRITES_SINCE_CLEANUP
    warnings: list[str] = []
    target_dir = (
        cache_directory
        if cache_directory is not None
        else _get_cache_directory(warnings)
    )
    if target_dir is None:
        return {"deleted_files": 0, "freed_bytes": 0, "remaining_files": 0, "remaining_bytes": 0}
    with _OCR_CACHE_LOCK:
        result = _cleanup_ocr_cache_locked(
            target_dir,
            ttl_days=ttl_days,
            max_mb=max_mb,
        )
        _OCR_CACHE_LAST_CLEANUP = time.monotonic()
        _OCR_CACHE_WRITES_SINCE_CLEANUP = 0
        return result


def _maybe_cleanup_after_write_locked(cache_directory: Path) -> None:
    global _OCR_CACHE_LAST_CLEANUP, _OCR_CACHE_WRITES_SINCE_CLEANUP
    _OCR_CACHE_WRITES_SINCE_CLEANUP += 1
    now = time.monotonic()
    elapsed = now - _OCR_CACHE_LAST_CLEANUP
    if (
        _OCR_CACHE_WRITES_SINCE_CLEANUP >= _OCR_CACHE_CLEANUP_WRITE_THRESHOLD
        or elapsed >= _OCR_CACHE_CLEANUP_INTERVAL_SECONDS
    ):
        _cleanup_ocr_cache_locked(cache_directory)
        _OCR_CACHE_LAST_CLEANUP = now
        _OCR_CACHE_WRITES_SINCE_CLEANUP = 0


def clear_ocr_cache(
    max_age_days: float | None = None,
    dry_run: bool = False,
) -> dict[str, int | bool | str]:
    issue = ocr_error()
    if issue:
        return issue
    if not isinstance(dry_run, bool):
        raise ValueError("dry_run must be a boolean.")
    if max_age_days is not None:
        if (
            isinstance(max_age_days, bool)
            or not isinstance(max_age_days, (int, float))
            or max_age_days < 0
        ):
            raise ValueError("max_age_days must be a number >= 0.")
    warnings: list[str] = []
    cache_directory = _get_cache_directory(warnings)
    if cache_directory is None:
        return {
            "deleted_files": 0,
            "freed_bytes": 0,
            "remaining_files": 0,
            "remaining_bytes": 0,
            "dry_run": dry_run,
        }
    cutoff = (
        time.time() - (float(max_age_days) * 86400.0)
        if max_age_days is not None
        else None
    )
    deleted_files = 0
    freed_bytes = 0
    remaining_files = 0
    remaining_bytes = 0
    with _OCR_CACHE_LOCK:
        cache_root = cache_directory.resolve()
        try:
            directory_items = list(cache_root.iterdir())
        except OSError:
            return {
                "deleted_files": 0,
                "freed_bytes": 0,
                "remaining_files": 0,
                "remaining_bytes": 0,
                "dry_run": dry_run,
            }
        for entry in directory_items:
            if not _is_safe_cache_file(entry, cache_root):
                continue
            try:
                stat_result = entry.stat()
            except OSError:
                continue
            file_size = stat_result.st_size
            file_mtime = stat_result.st_mtime
            should_delete = cutoff is None or file_mtime < cutoff
            if should_delete:
                if dry_run:
                    deleted_files += 1
                    freed_bytes += file_size
                    continue
                try:
                    entry.unlink()
                    deleted_files += 1
                    freed_bytes += file_size
                    continue
                except OSError:
                    pass
            remaining_files += 1
            remaining_bytes += file_size
    return {
        "deleted_files": deleted_files,
        "freed_bytes": freed_bytes,
        "remaining_files": remaining_files,
        "remaining_bytes": remaining_bytes,
        "dry_run": dry_run,
    }


def _read_cached_text(cache_path: Path, warnings: list[str]) -> tuple[bool, str]:
    with _OCR_CACHE_LOCK:
        try:
            cached_data = json.loads(cache_path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            return False, ""
        except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
            warnings.append(f"Could not read OCR cache entry {cache_path}: {exc}")
            return False, ""
        if not isinstance(cached_data, dict) or not isinstance(cached_data.get("text"), str):
            warnings.append(f"Ignoring invalid OCR cache entry: {cache_path}")
            return False, ""
        try:
            os.utime(cache_path, None)
        except OSError:
            pass
        return True, cached_data["text"]


def _write_cached_text(
    cache_path: Path,
    text: str,
    warnings: list[str],
) -> None:
    temporary_path: Path | None = None
    with _OCR_CACHE_LOCK:
        try:
            with tempfile.NamedTemporaryFile(
                mode="w",
                encoding="utf-8",
                dir=cache_path.parent,
                suffix=".tmp",
                delete=False,
            ) as file:
                temporary_path = Path(file.name)
                json.dump({"text": text}, file, ensure_ascii=False)
            temporary_path.replace(cache_path)
            _maybe_cleanup_after_write_locked(cache_path.parent)
        except OSError as exc:
            warnings.append(f"Could not write OCR cache entry {cache_path}: {exc}")
        finally:
            if temporary_path is not None and temporary_path.exists():
                try:
                    temporary_path.unlink()
                except OSError as exc:
                    warnings.append(f"Could not remove temporary OCR cache file: {exc}")


async def _run_ocr_with_fallback(
    target: Path,
    page_number: int,
    dpi: int,
    profile: dict[str, Any],
    deadline: float,
) -> tuple[str, bool, str | None]:
    request = {
        "file_path": str(target),
        "page_number": page_number,
        "dpi": dpi,
    }
    remaining = deadline - asyncio.get_running_loop().time()
    if remaining <= 0:
        raise OCRWorkerTimeout("OCR timed out before the worker could start.")
    try:
        text = await asyncio.to_thread(_OCR_WORKER.run, request, profile, remaining)
        return text, False, None
    except OCRWorkerError as initial_error:
        if not initial_error.is_oom:
            raise
        reduced_profile = fallback_profile(profile)
        fallback_remaining = max(
            deadline - asyncio.get_running_loop().time(),
            min(30.0, OCR_TIMEOUT_SECONDS),
        )
        try:
            text = await asyncio.to_thread(
                _OCR_WORKER.run,
                request,
                reduced_profile,
                fallback_remaining,
            )
        except (OCRWorkerError, OCRWorkerTimeout) as fallback_error:
            fallback_cause = (
                fallback_error.is_oom
                if isinstance(fallback_error, OCRWorkerError)
                else False
            )
            raise OCRWorkerError(
                "OCR ran out of memory with profile "
                f"({profile_summary(profile)}) and fallback profile "
                f"({profile_summary(reduced_profile)}) also failed: "
                f"{fallback_error}",
                is_oom=fallback_cause,
            ) from fallback_error
        return text, True, profile_summary(reduced_profile)


async def read_pdf(
    file_path: str,
    start_page: int = 1,
    end_page: int | None = None,
    use_ocr: Literal["auto", "always", "never"] = "auto",
    ignore_ruby: bool | None = None,
    dpi: int | None = None,
    lite: bool | None = None,
) -> dict[str, object]:
    target = resolve_safe_path(file_path)
    ensure_not_sensitive(target)
    if not target.exists() or not target.is_file():
        raise FileNotFoundError(f"File not found: {target}")
    if use_ocr not in {"auto", "always", "never"}:
        raise ValueError("use_ocr must be 'auto', 'always', or 'never'.")
    issue = ocr_error() if use_ocr != "never" else None
    if use_ocr == "always" and issue:
        return {**issue, "file_path": str(target), "ocr_engine": None}
    effective_ignore_ruby = (
        OCR_DEFAULT_IGNORE_RUBY if ignore_ruby is None else ignore_ruby
    )
    effective_dpi = OCR_DEFAULT_DPI if dpi is None else dpi
    effective_lite = OCR_DEFAULT_LITE if lite is None else lite
    ocr_profile: dict[str, Any] | None = None
    if use_ocr != "never" and not issue:
        if not 72 <= effective_dpi <= 300:
            raise ValueError("dpi must be between 72 and 300.")
        if not 1 <= OCR_MAX_PAGES_PER_CALL <= 3:
            raise ValueError("OCR_MAX_PAGES_PER_CALL must be between 1 and 3.")
        if OCR_TIMEOUT_SECONDS <= 0:
            raise ValueError("OCR_TIMEOUT_SECONDS must be greater than zero.")
        ocr_profile = make_profile(
            mode=OCR_MODE,
            lite=effective_lite,
            max_batch_size=OCR_MAX_BATCH_SIZE,
            width_budget=OCR_WIDTH_BUDGET,
            num_workers=OCR_NUM_WORKERS,
            detector_limit_size=OCR_DETECTOR_LIMIT_SIZE,
            device=OCR_DEVICE,
            ignore_ruby=effective_ignore_ruby,
        )
    if use_ocr == "auto" and OCR_MIN_TEXT_CHARS < 0:
        raise ValueError("OCR_MIN_TEXT_CHARS must not be negative.")

    reader = PdfReader(str(target))
    total_pages = len(reader.pages)
    final_page = end_page if end_page is not None else total_pages
    if start_page < 1 or final_page < start_page or final_page > total_pages:
        raise ValueError(f"Page range must be between 1 and {total_pages}.")
    if final_page - start_page + 1 > 20:
        raise ValueError("A maximum of 20 PDF pages can be read per request.")

    page_texts = {
        page_number: reader.pages[page_number - 1].extract_text() or ""
        for page_number in range(start_page, final_page + 1)
    }
    warnings: list[str] = []
    pages: list[PDFPage] = []
    ocr_skipped_pages: list[int] = []
    ocr_pages = 0
    file_digest: str | None = None
    cache_directory: Path | None = None
    truncated = False
    next_start_page: int | None = None
    fallback_used = False
    loop = asyncio.get_running_loop()
    ocr_deadline = loop.time() + OCR_TIMEOUT_SECONDS
    ocr_engine = (
        None
        if ocr_profile is None
        else "yomitoku.DocumentAnalyzer"
        if OCR_MODE == "full"
        else "yomitoku.OCR"
    )

    for page_number, text in page_texts.items():
        needs_ocr = use_ocr == "always" or (
            use_ocr == "auto" and len(text.strip()) < OCR_MIN_TEXT_CHARS
        )
        if not needs_ocr or issue:
            if needs_ocr:
                ocr_skipped_pages.append(page_number)
            pages.append({"page": page_number, "method": "text", "text": text})
            continue
        if fallback_used:
            truncated = True
            next_start_page = page_number
            warnings.append(
                f"OCR fallback processed one page; continue from page {page_number}."
            )
            break
        if ocr_pages >= OCR_MAX_PAGES_PER_CALL:
            truncated = True
            next_start_page = page_number
            warnings.append(
                f"OCR page limit reached after {OCR_MAX_PAGES_PER_CALL} pages; continue from page {page_number}."
            )
            break
        ocr_pages += 1
        if cache_directory is None:
            cache_directory = _get_cache_directory(warnings)
        cache_path: Path | None = None
        fallback_cache_path: Path | None = None
        if cache_directory is not None:
            remaining = ocr_deadline - loop.time()
            if remaining <= 0:
                truncated = True
                next_start_page = page_number
                warnings.append("OCR timed out before the next page could be processed.")
                break
            try:
                if file_digest is None:
                    file_digest = await asyncio.wait_for(
                        asyncio.to_thread(_hash_file, target),
                        timeout=remaining,
                    )
                cache_path = _cache_file_path(
                    cache_directory,
                    file_digest,
                    page_number,
                    OCR_MODE,
                    effective_lite,
                    effective_dpi,
                    effective_ignore_ruby,
                    OCR_DETECTOR_LIMIT_SIZE,
                )
                if ocr_profile is not None:
                    reduced_profile = fallback_profile(ocr_profile)
                    fallback_cache_path = _cache_file_path(
                        cache_directory,
                        file_digest,
                        page_number,
                        str(reduced_profile["mode"]),
                        bool(reduced_profile["lite"]),
                        effective_dpi,
                        effective_ignore_ruby,
                        reduced_profile["detector_limit_size"],
                    )
            except asyncio.TimeoutError:
                truncated = True
                next_start_page = page_number
                warnings.append(
                    "OCR timed out while preparing the cache key; continue from this page."
                )
                break
        cache_candidates = [
            path
            for path in (cache_path, fallback_cache_path)
            if path is not None
        ]
        for candidate in dict.fromkeys(cache_candidates):
            cache_found, cached_text = _read_cached_text(candidate, warnings)
            if cache_found:
                pages.append(
                    {"page": page_number, "method": "ocr_cache", "text": cached_text}
                )
                if not cached_text.strip():
                    warnings.append(f"OCR returned no text for page {page_number}.")
                break
        else:
            cache_found = False
        if cache_found:
            continue
        remaining = ocr_deadline - loop.time()
        if remaining <= 0:
            truncated = True
            next_start_page = page_number
            warnings.append("OCR timed out before the next page could be processed.")
            break
        try:
            if ocr_profile is None:
                raise RuntimeError("OCR profile was not initialized.")
            ocr_text, used_fallback, fallback_summary = await _run_ocr_with_fallback(
                target,
                page_number,
                effective_dpi,
                ocr_profile,
                ocr_deadline,
            )
        except OCRWorkerTimeout as exc:
            truncated = True
            next_start_page = page_number
            warnings.append(
                f"OCR worker timed out on page {page_number}: {exc}"
            )
            break
        except OCRWorkerError as exc:
            truncated = True
            next_start_page = page_number
            failed_profile = (
                profile_summary(ocr_profile)
                if ocr_profile is not None
                else "unavailable"
            )
            warnings.append(
                f"OCR could not process page {page_number} with profile "
                f"({failed_profile}): {exc}"
            )
            break
        if used_fallback:
            fallback_used = True
            warnings.append(
                f"OCR recovered from memory pressure using fallback profile "
                f"({fallback_summary})."
            )
        pages.append({"page": page_number, "method": "ocr", "text": ocr_text})
        if not ocr_text.strip():
            warnings.append(f"OCR returned no text for page {page_number}.")
        successful_cache_path = (
            fallback_cache_path if used_fallback else cache_path
        )
        if successful_cache_path is not None:
            _write_cached_text(successful_cache_path, ocr_text, warnings)

    if ocr_skipped_pages and issue:
        warnings.append(f"OCR skipped for pages {ocr_skipped_pages}. {issue['error']}")
    if use_ocr == "never":
        warnings.extend(
            f"No extractable text found on page {page['page']}."
            for page in pages
            if not page["text"].strip()
        )
    content = "\n\n".join(page["text"] for page in pages)
    return {
        "file_path": str(target),
        "total_pages": total_pages,
        "pages": pages,
        "ocr_engine": ocr_engine,
        "ocr_skipped_pages": ocr_skipped_pages,
        "truncated": truncated,
        "next_start_page": next_start_page,
        "warnings": warnings,
        "path": str(target),
        "start_page": start_page,
        "end_page": final_page,
        "content": content,
    }


def register_pdf_tools(mcp: FastMCP) -> None:
    from tools.shared.annotations import READ_ONLY_LOCAL, WRITE_LOCAL_IDEMPOTENT

    mcp.tool(
        description=(
            "Extract text from a PDF page range, with optional YomiToku OCR for "
            "scanned pages and text-only structured results"
        ),
        annotations=READ_ONLY_LOCAL,
    )(read_pdf)
    mcp.tool(
        description=(
            "Inspect page text coverage in an allowed PDF without starting OCR"
        ),
        annotations=READ_ONLY_LOCAL,
    )(inspect_pdf)
    mcp.tool(
        description=(
            "Render PDF pages (e.g. '1,3-5') as PNG files in a writable folder, "
            "replacing previous renders of the same name and returning metadata."
        ),
        annotations=WRITE_LOCAL_IDEMPOTENT,
    )(render_pdf_page)


def register_ocr_tools(mcp: FastMCP) -> None:
    from tools.shared.annotations import WRITE_DESTRUCTIVE_LOCAL

    mcp.tool(
        description=(
            "Remove expired or all files inside the internal OCR cache directory "
            "with optional dry-run reporting"
        ),
        annotations=WRITE_DESTRUCTIVE_LOCAL,
    )(clear_ocr_cache)
