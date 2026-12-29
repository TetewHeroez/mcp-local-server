import atexit
import hashlib
import json
import os
import re
import threading
import time
from pathlib import Path
from typing import Any

from fastmcp import FastMCP

from config import (
    TRANSCRIBE_CACHE_DIR,
    TRANSCRIBE_CACHE_MAX_MB,
    TRANSCRIBE_CACHE_TTL_DAYS,
    WHISPER_COMPUTE_TYPE,
    WHISPER_DEFAULT_LANGUAGE,
    WHISPER_DEVICE,
    WHISPER_MODEL,
    WHISPER_WORKER_IDLE_SECONDS,
)
from security import ensure_not_sensitive, resolve_safe_path
from tools.media.whisper_worker import (
    WhisperWorkerManager,
    make_whisper_profile,
)
from tools.shared.local_ai import audio_error
from tools.system.jobs import JobContext, get_job_manager, resolve_internal_dir

_ALLOWED_AUDIO_SUFFIXES = {".mp3", ".wav", ".m4a", ".flac", ".ogg"}
_LANGUAGE_PATTERN = re.compile(r"^[a-zA-Z]{2,8}(?:-[a-zA-Z]{2,8})?$")
_TRANSCRIBE_CACHE_LOCK = threading.Lock()
_TRANSCRIBE_CACHE_TMP_MAX_AGE_SECONDS = 300.0
_TRANSCRIBE_CACHE_CLEANUP_INTERVAL_SECONDS = 300.0
_TRANSCRIBE_CACHE_CLEANUP_WRITE_THRESHOLD = 10
_TRANSCRIBE_CACHE_LAST_CLEANUP = 0.0
_TRANSCRIBE_CACHE_WRITES_SINCE_CLEANUP = 0

_WHISPER_WORKER = WhisperWorkerManager(
    idle_seconds=WHISPER_WORKER_IDLE_SECONDS,
    stop_after_job=True,
)
atexit.register(_WHISPER_WORKER.close)


def _format_timestamp(seconds: float) -> str:
    total_ms = max(0, int(round(seconds * 1000)))
    hours, remainder = divmod(total_ms, 3_600_000)
    minutes, remainder = divmod(remainder, 60_000)
    secs, ms = divmod(remainder, 1000)
    if hours > 0:
        return f"{hours:02d}:{minutes:02d}:{secs:02d}.{ms:03d}"
    return f"{minutes:02d}:{secs:02d}.{ms:03d}"


def _format_transcript(
    segments: list[dict[str, Any]],
    plain_text: str,
    with_timestamps: bool,
) -> str:
    if not with_timestamps:
        return plain_text
    lines: list[str] = []
    for segment in segments:
        start = _format_timestamp(float(segment.get("start", 0.0)))
        end = _format_timestamp(float(segment.get("end", 0.0)))
        text = str(segment.get("text", "")).strip()
        if text:
            lines.append(f"[{start} -> {end}] {text}")
    return "\n".join(lines)


def _hash_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for block in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(block)
    return digest.hexdigest()


def _cache_key(
    file_digest: str,
    model: str,
    language: str,
    vad_filter: bool,
    compute_type: str,
) -> str:
    raw = "\0".join(
        (
            file_digest,
            model,
            language,
            str(bool(vad_filter)),
            compute_type,
        )
    )
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def _cache_path(key: str) -> Path:
    cache_dir = resolve_internal_dir(TRANSCRIBE_CACHE_DIR, ".transcribe_cache")
    return cache_dir / f"{key}.json"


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


def _cleanup_transcribe_cache_locked(
    cache_directory: Path,
    ttl_days: float | None = None,
    max_mb: float | None = None,
    now_epoch: float | None = None,
) -> dict[str, int]:
    effective_ttl = TRANSCRIBE_CACHE_TTL_DAYS if ttl_days is None else ttl_days
    effective_max_mb = TRANSCRIBE_CACHE_MAX_MB if max_mb is None else max_mb
    if effective_ttl < 0 or effective_max_mb < 0:
        raise ValueError("Transcribe cache limits must not be negative.")
    now = time.time() if now_epoch is None else now_epoch
    cache_root = cache_directory.resolve()
    if not cache_root.exists() or not cache_root.is_dir():
        return {"deleted_files": 0, "freed_bytes": 0, "remaining_files": 0, "remaining_bytes": 0}
    try:
        directory_items = list(cache_root.iterdir())
    except OSError:
        return {"deleted_files": 0, "freed_bytes": 0, "remaining_files": 0, "remaining_bytes": 0}
    deleted_files = 0
    freed_bytes = 0
    entries: list[tuple[Path, float, int]] = []
    tmp_cutoff = now - _TRANSCRIBE_CACHE_TMP_MAX_AGE_SECONDS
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


def cleanup_transcribe_cache(
    cache_directory: Path | None = None,
    ttl_days: float | None = None,
    max_mb: float | None = None,
) -> dict[str, int]:
    global _TRANSCRIBE_CACHE_LAST_CLEANUP, _TRANSCRIBE_CACHE_WRITES_SINCE_CLEANUP
    target_dir = (
        cache_directory
        if cache_directory is not None
        else resolve_internal_dir(TRANSCRIBE_CACHE_DIR, ".transcribe_cache")
    )
    with _TRANSCRIBE_CACHE_LOCK:
        result = _cleanup_transcribe_cache_locked(
            target_dir,
            ttl_days=ttl_days,
            max_mb=max_mb,
        )
        _TRANSCRIBE_CACHE_LAST_CLEANUP = time.monotonic()
        _TRANSCRIBE_CACHE_WRITES_SINCE_CLEANUP = 0
        return result


def _maybe_cleanup_after_write_locked(cache_directory: Path) -> None:
    global _TRANSCRIBE_CACHE_LAST_CLEANUP, _TRANSCRIBE_CACHE_WRITES_SINCE_CLEANUP
    _TRANSCRIBE_CACHE_WRITES_SINCE_CLEANUP += 1
    now = time.monotonic()
    elapsed = now - _TRANSCRIBE_CACHE_LAST_CLEANUP
    if (
        _TRANSCRIBE_CACHE_WRITES_SINCE_CLEANUP >= _TRANSCRIBE_CACHE_CLEANUP_WRITE_THRESHOLD
        or elapsed >= _TRANSCRIBE_CACHE_CLEANUP_INTERVAL_SECONDS
    ):
        _cleanup_transcribe_cache_locked(cache_directory)
        _TRANSCRIBE_CACHE_LAST_CLEANUP = now
        _TRANSCRIBE_CACHE_WRITES_SINCE_CLEANUP = 0


def _read_cache(target: Path) -> dict[str, Any] | None:
    with _TRANSCRIBE_CACHE_LOCK:
        try:
            data = json.loads(target.read_text(encoding="utf-8"))
        except (FileNotFoundError, OSError, UnicodeDecodeError, json.JSONDecodeError):
            return None
        if not isinstance(data, dict) or not isinstance(data.get("segments"), list):
            return None
        try:
            os.utime(target, None)
        except OSError:
            pass
        return data


def _write_cache(target: Path, payload: dict[str, Any]) -> None:
    temporary_path = target.with_suffix(".tmp")
    with _TRANSCRIBE_CACHE_LOCK:
        try:
            temporary_path.write_text(
                json.dumps(payload, ensure_ascii=False),
                encoding="utf-8",
            )
            temporary_path.replace(target)
            _maybe_cleanup_after_write_locked(target.parent)
        except OSError:
            if temporary_path.exists():
                try:
                    temporary_path.unlink()
                except OSError:
                    pass


def _build_job_output(
    raw_data: dict[str, Any],
    with_timestamps: bool,
    cached: bool,
) -> tuple[dict[str, Any], dict[str, Any]]:
    segments = list(raw_data.get("segments") or [])
    plain_text = str(raw_data.get("plain_text") or "")
    formatted_text = _format_transcript(segments, plain_text, with_timestamps)
    summary = {
        "language": raw_data.get("language"),
        "duration": raw_data.get("duration"),
        "segments_count": len(segments),
        "text_length": len(formatted_text),
        "model": raw_data.get("model"),
        "device": raw_data.get("device"),
        "compute_type": raw_data.get("compute_type"),
        "vad_filter": bool(raw_data.get("vad_filter", True)),
        "with_timestamps": with_timestamps,
        "cached": cached,
    }
    output = {
        "language": raw_data.get("language"),
        "duration": raw_data.get("duration"),
        "segments": segments,
        "text": formatted_text,
        "plain_text": plain_text,
        "summary": summary,
    }
    return output, summary


def _validate_audio_path(file_path: str) -> Path:
    requested = Path(file_path).expanduser()
    if requested.suffix.lower() not in _ALLOWED_AUDIO_SUFFIXES:
        allowed_text = ", ".join(sorted(_ALLOWED_AUDIO_SUFFIXES))
        raise ValueError(f"file_path must point to a supported audio file ({allowed_text}).")
    if requested.is_symlink():
        raise PermissionError("Symbolic links cannot be transcribed.")
    target = resolve_safe_path(file_path, require_writable=False)
    ensure_not_sensitive(target)
    if not target.exists() or not target.is_file():
        raise FileNotFoundError(f"Audio file not found: {target}")
    return target


def _normalize_language(language: str | None) -> str:
    value = (WHISPER_DEFAULT_LANGUAGE if language is None else language).strip().lower()
    if value == "auto":
        return "auto"
    if not _LANGUAGE_PATTERN.fullmatch(value):
        raise ValueError("language must be 'auto' or a valid language code.")
    return value


def transcribe_audio(
    file_path: str,
    language: str | None = None,
    model: str | None = None,
    vad_filter: bool = True,
    with_timestamps: bool = True,
    force_refresh: bool = False,
) -> dict[str, Any]:
    if not isinstance(vad_filter, bool):
        raise ValueError("vad_filter must be a boolean.")
    if not isinstance(with_timestamps, bool):
        raise ValueError("with_timestamps must be a boolean.")
    if not isinstance(force_refresh, bool):
        raise ValueError("force_refresh must be a boolean.")
    target = _validate_audio_path(file_path)
    normalized_language = _normalize_language(language)
    problem = audio_error()
    if problem:
        return problem
    selected_model = (WHISPER_MODEL if model is None else model).strip()
    profile = make_whisper_profile(
        model=selected_model,
        device_setting=WHISPER_DEVICE,
        compute_setting=WHISPER_COMPUTE_TYPE,
        language=normalized_language,
        vad_filter=vad_filter,
    )
    digest = _hash_file(target)
    key = _cache_key(
        digest,
        profile["model"],
        profile["language"],
        profile["vad_filter"],
        profile["compute_type"],
    )
    cache_file = _cache_path(key)
    manager = get_job_manager()
    if not force_refresh:
        cached_data = _read_cache(cache_file)
        if cached_data is not None:
            output, summary = _build_job_output(
                cached_data,
                with_timestamps=with_timestamps,
                cached=True,
            )
            job = manager.create_completed_job(
                job_type="transcribe_audio",
                result_data=output,
                summary=summary,
            )
            return {
                "job_id": job["job_id"],
                "status": job["status"],
                "cached": True,
                "summary": summary,
                "preview": output["text"][:500],
            }

    def runner(context: JobContext) -> dict[str, Any]:
        raw_result = _WHISPER_WORKER.run(
            request={"file_path": str(target)},
            profile=profile,
            on_pid=context.register_pid,
            on_progress=context.update_progress,
            cancel_event=context.cancel_event,
        )
        cache_payload = {
            "language": raw_result.get("language"),
            "duration": raw_result.get("duration"),
            "segments": raw_result.get("segments") or [],
            "plain_text": raw_result.get("plain_text") or "",
            "model": raw_result.get("model") or profile["model"],
            "device": raw_result.get("device") or profile["device"],
            "compute_type": raw_result.get("compute_type") or profile["compute_type"],
            "vad_filter": bool(raw_result.get("vad_filter", profile["vad_filter"])),
        }
        _write_cache(cache_file, cache_payload)
        output, _ = _build_job_output(
            cache_payload,
            with_timestamps=with_timestamps,
            cached=False,
        )
        return output

    job = manager.submit(
        job_type="transcribe_audio",
        runner=runner,
        initial_progress={
            "percent": 0.0,
            "last_timestamp": 0.0,
            "segments_count": 0,
        },
        summary={
            "model": profile["model"],
            "device": profile["device"],
            "compute_type": profile["compute_type"],
            "language": profile["language"],
            "vad_filter": profile["vad_filter"],
            "with_timestamps": with_timestamps,
            "cached": False,
        },
    )
    return {
        "job_id": job["job_id"],
        "status": job["status"],
        "cached": False,
        "summary": job["summary"],
    }


def register_audio_tools(mcp: FastMCP) -> None:
    from tools.shared.annotations import WRITE_LOCAL_IDEMPOTENT

    mcp.tool(
        description=(
            "Transcribe an allowed audio file locally with faster-whisper as an async job "
            "and retrieve output with job_status and job_result"
        ),
        annotations=WRITE_LOCAL_IDEMPOTENT,
    )(transcribe_audio)
