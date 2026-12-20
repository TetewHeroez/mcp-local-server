import asyncio
import atexit
import hashlib
import json
import os
import tempfile
from pathlib import Path
from typing import Any, Literal, TypedDict

from fastmcp import FastMCP
from pypdf import PdfReader

from config import (
    OCR_CACHE_DIR,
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
from tools.ocr_worker import (
    OCRWorkerError,
    OCRWorkerManager,
    OCRWorkerTimeout,
    fallback_profile,
    make_profile,
    profile_summary,
)

OCRMethod = Literal["text", "ocr", "ocr_cache"]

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


def _read_cached_text(cache_path: Path, warnings: list[str]) -> tuple[bool, str]:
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
    return True, cached_data["text"]


def _write_cached_text(
    cache_path: Path,
    text: str,
    warnings: list[str],
) -> None:
    temporary_path: Path | None = None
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
    effective_ignore_ruby = (
        OCR_DEFAULT_IGNORE_RUBY if ignore_ruby is None else ignore_ruby
    )
    effective_dpi = OCR_DEFAULT_DPI if dpi is None else dpi
    effective_lite = OCR_DEFAULT_LITE if lite is None else lite
    ocr_profile: dict[str, Any] | None = None
    if use_ocr != "never":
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
        if use_ocr == "never"
        else "yomitoku.DocumentAnalyzer"
        if OCR_MODE == "full"
        else "yomitoku.OCR"
    )

    for page_number, text in page_texts.items():
        needs_ocr = use_ocr == "always" or (
            use_ocr == "auto" and len(text.strip()) < OCR_MIN_TEXT_CHARS
        )
        if not needs_ocr:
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
        "truncated": truncated,
        "next_start_page": next_start_page,
        "warnings": warnings,
        "path": str(target),
        "start_page": start_page,
        "end_page": final_page,
        "content": content,
    }


def register_pdf_tools(mcp: FastMCP) -> None:
    mcp.tool(
        description=(
            "Extract text from a PDF page range, with optional YomiToku OCR for "
            "scanned pages and text-only structured results"
        )
    )(read_pdf)
