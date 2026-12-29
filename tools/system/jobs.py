import json
import os
import re
import shutil
import tempfile
import threading
import time
import uuid
from collections import deque
from collections.abc import Iterator
from concurrent.futures import CancelledError
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable

import psutil
from fastmcp import FastMCP

from config import (
    JOBS_DIR,
    JOB_MAX_CONCURRENT,
    JOB_TTL_HOURS,
    get_allowed_dirs,
    get_read_only_dirs,
)

_JOB_ID_PATTERN = re.compile(r"^[a-f0-9]{12,64}$")
_TERMINAL_STATES = {"completed", "failed", "cancelled"}
_MAX_RESULT_LIMIT = 50000
_DEFAULT_RESULT_LIMIT = 15000


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _paths_overlap(first: Path, second: Path) -> bool:
    first_path = os.path.normcase(str(first.resolve()))
    second_path = os.path.normcase(str(second.resolve()))
    try:
        common = os.path.commonpath((first_path, second_path))
    except ValueError:
        return False
    return common in {first_path, second_path}


def resolve_internal_dir(preferred: Path, fallback_name: str) -> Path:
    local_root = Path(os.getenv("LOCALAPPDATA", str(Path.home() / ".cache")))
    candidates = (
        preferred,
        local_root / "mcp-local-server" / fallback_name,
        Path(tempfile.gettempdir()) / f"mcp-local-server-{fallback_name.lstrip('.')}",
    )
    protected = get_allowed_dirs(require_configured=False) + get_read_only_dirs()
    for candidate in candidates:
        resolved = candidate.resolve()
        if any(_paths_overlap(resolved, root) for root in protected):
            continue
        try:
            resolved.mkdir(parents=True, exist_ok=True)
        except OSError:
            continue
        return resolved
    raise RuntimeError(
        f"No writable internal directory outside configured roots is available for {fallback_name}."
    )


def _atomic_write_json(target: Path, payload: dict[str, Any]) -> None:
    target.parent.mkdir(parents=True, exist_ok=True)
    temporary_path: Path | None = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w",
            encoding="utf-8",
            dir=target.parent,
            suffix=".tmp",
            delete=False,
        ) as handle:
            temporary_path = Path(handle.name)
            json.dump(payload, handle, ensure_ascii=False)
        temporary_path.replace(target)
    finally:
        if temporary_path is not None and temporary_path.exists():
            try:
                temporary_path.unlink()
            except OSError:
                pass


def _read_json(target: Path) -> dict[str, Any] | None:
    try:
        data = json.loads(target.read_text(encoding="utf-8"))
    except (FileNotFoundError, OSError, UnicodeDecodeError, json.JSONDecodeError):
        return None
    return data if isinstance(data, dict) else None


def terminate_process_tree_by_pid(pid: int) -> None:
    if pid <= 0 or pid == os.getpid():
        return
    try:
        root = psutil.Process(pid)
    except psutil.NoSuchProcess:
        return
    except psutil.Error:
        return
    try:
        descendants = root.children(recursive=True)
    except psutil.Error:
        descendants = []
    for child in descendants:
        try:
            child.terminate()
        except psutil.NoSuchProcess:
            pass
    try:
        root.terminate()
    except psutil.NoSuchProcess:
        pass
    _, alive = psutil.wait_procs([*descendants, root], timeout=1.5)
    for proc in alive:
        try:
            proc.kill()
        except psutil.NoSuchProcess:
            pass
    psutil.wait_procs(alive, timeout=1.0)


def _validate_job_id(job_id: str) -> str:
    if not isinstance(job_id, str) or not _JOB_ID_PATTERN.fullmatch(job_id.strip()):
        raise ValueError("Invalid job_id format.")
    return job_id.strip()


class JobContext:
    def __init__(self, manager: "JobManager", job_id: str, cancel_event: threading.Event) -> None:
        self._manager = manager
        self.job_id = job_id
        self.cancel_event = cancel_event

    def is_cancelled(self) -> bool:
        return self.cancel_event.is_set()

    def check_cancelled(self) -> None:
        if self.is_cancelled():
            raise CancelledError()

    def register_pid(self, pid: int | None) -> None:
        self._manager._set_worker_pid(self.job_id, pid)

    def update_progress(self, progress: dict[str, Any]) -> None:
        self._manager._update_progress(self.job_id, progress)


JobRunner = Callable[[JobContext], dict[str, Any]]


@contextmanager
def track_worker(context: JobContext | None, pid: int) -> Iterator[None]:
    if context is None:
        yield
        return
    # Registering after a concurrent cancel also terminates the new process.
    try:
        context.register_pid(pid)
    except Exception:
        terminate_process_tree_by_pid(pid)
        raise
    try:
        yield
    finally:
        context.register_pid(None)
    context.check_cancelled()


class JobManager:
    def __init__(
        self,
        jobs_dir: Path | None = None,
        max_concurrent: int | None = None,
        ttl_hours: float | None = None,
    ) -> None:
        self._configured_dir = jobs_dir
        self._resolved_dir: Path | None = None
        effective_max = JOB_MAX_CONCURRENT if max_concurrent is None else max_concurrent
        effective_ttl = JOB_TTL_HOURS if ttl_hours is None else ttl_hours
        if isinstance(effective_max, bool) or not isinstance(effective_max, int) or effective_max < 1:
            raise ValueError("JOB_MAX_CONCURRENT must be an integer >= 1.")
        if effective_ttl < 0:
            raise ValueError("JOB_TTL_HOURS must not be negative.")
        self.max_concurrent = effective_max
        self.ttl_seconds = float(effective_ttl) * 3600.0
        self._lock = threading.RLock()
        self._pending: deque[tuple[str, JobRunner]] = deque()
        self._cancel_events: dict[str, threading.Event] = {}
        self._active_count = 0
        self._last_cleanup = 0.0

    def _jobs_root(self) -> Path:
        if self._configured_dir is not None:
            resolved = self._configured_dir.resolve()
            resolved.mkdir(parents=True, exist_ok=True)
            return resolved
        if self._resolved_dir is None:
            self._resolved_dir = resolve_internal_dir(JOBS_DIR, ".jobs")
        return self._resolved_dir

    def _job_dir(self, job_id: str) -> Path:
        safe_id = _validate_job_id(job_id)
        return self._jobs_root() / safe_id

    def _meta_path(self, job_id: str) -> Path:
        return self._job_dir(job_id) / "meta.json"

    def _result_path(self, job_id: str) -> Path:
        return self._job_dir(job_id) / "result.json"

    def _load_meta_locked(self, job_id: str) -> dict[str, Any] | None:
        return _read_json(self._meta_path(job_id))

    def _save_meta_locked(self, job_id: str, meta: dict[str, Any]) -> None:
        _atomic_write_json(self._meta_path(job_id), meta)

    def _cleanup_expired_locked(self, force: bool = False) -> int:
        if self.ttl_seconds <= 0:
            return 0
        now = time.monotonic()
        if not force and (now - self._last_cleanup) < 60.0:
            return 0
        self._last_cleanup = now
        root = self._jobs_root()
        cutoff = time.time() - self.ttl_seconds
        removed = 0
        for entry in root.iterdir():
            if not entry.is_dir() or not _JOB_ID_PATTERN.fullmatch(entry.name):
                continue
            meta = _read_json(entry / "meta.json")
            status = meta.get("status") if meta else None
            if status not in _TERMINAL_STATES and meta is not None:
                continue
            timestamp_value = None
            if meta and isinstance(meta.get("finished_epoch"), (int, float)):
                timestamp_value = float(meta["finished_epoch"])
            else:
                try:
                    timestamp_value = entry.stat().st_mtime
                except OSError:
                    continue
            if timestamp_value < cutoff:
                try:
                    shutil.rmtree(entry)
                    removed += 1
                except OSError:
                    pass
                self._cancel_events.pop(entry.name, None)
        return removed

    def cleanup_expired(self) -> int:
        with self._lock:
            return self._cleanup_expired_locked(force=True)

    def create_completed_job(
        self,
        job_type: str,
        result_data: dict[str, Any],
        summary: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        job_id = uuid.uuid4().hex
        now_iso = _now_iso()
        now_epoch = time.time()
        with self._lock:
            self._cleanup_expired_locked()
            _atomic_write_json(self._result_path(job_id), result_data)
            meta: dict[str, Any] = {
                "job_id": job_id,
                "type": job_type,
                "status": "completed",
                "created_at": now_iso,
                "started_at": now_iso,
                "finished_at": now_iso,
                "created_epoch": now_epoch,
                "started_epoch": now_epoch,
                "finished_epoch": now_epoch,
                "duration_seconds": 0.0,
                "worker_pid": None,
                "progress": {"percent": 100.0},
                "summary": summary or {},
                "error": None,
            }
            self._save_meta_locked(job_id, meta)
            return self._public_status(meta)

    def submit(
        self,
        job_type: str,
        runner: JobRunner,
        initial_progress: dict[str, Any] | None = None,
        summary: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        job_id = uuid.uuid4().hex
        now_iso = _now_iso()
        now_epoch = time.time()
        with self._lock:
            self._cleanup_expired_locked()
            meta: dict[str, Any] = {
                "job_id": job_id,
                "type": job_type,
                "status": "queued",
                "created_at": now_iso,
                "started_at": None,
                "finished_at": None,
                "created_epoch": now_epoch,
                "started_epoch": None,
                "finished_epoch": None,
                "duration_seconds": None,
                "worker_pid": None,
                "progress": dict(initial_progress or {}),
                "summary": dict(summary or {}),
                "error": None,
            }
            self._save_meta_locked(job_id, meta)
            self._cancel_events[job_id] = threading.Event()
            self._pending.append((job_id, runner))
            self._dispatch_locked()
            latest = self._load_meta_locked(job_id) or meta
            return self._public_status(latest)

    def _dispatch_locked(self) -> None:
        while self._active_count < self.max_concurrent and self._pending:
            job_id, runner = self._pending.popleft()
            meta = self._load_meta_locked(job_id)
            if meta is None or meta.get("status") != "queued":
                self._cancel_events.pop(job_id, None)
                continue
            now_epoch = time.time()
            meta["status"] = "running"
            meta["started_at"] = _now_iso()
            meta["started_epoch"] = now_epoch
            self._save_meta_locked(job_id, meta)
            cancel_event = self._cancel_events.setdefault(job_id, threading.Event())
            self._active_count += 1
            worker_thread = threading.Thread(
                target=self._run_job,
                args=(job_id, runner, cancel_event),
                daemon=True,
            )
            worker_thread.start()

    def _run_job(
        self,
        job_id: str,
        runner: JobRunner,
        cancel_event: threading.Event,
    ) -> None:
        context = JobContext(self, job_id, cancel_event)
        try:
            result_data = runner(context)
        except Exception as exc:
            message = f"{type(exc).__name__}: {exc}"[:2000]
            with self._lock:
                meta = self._load_meta_locked(job_id)
                if meta is not None and meta.get("status") not in _TERMINAL_STATES:
                    if cancel_event.is_set():
                        self._mark_cancelled_locked(job_id, meta)
                    else:
                        now_epoch = time.time()
                        meta["status"] = "failed"
                        meta["finished_at"] = _now_iso()
                        meta["finished_epoch"] = now_epoch
                        meta["duration_seconds"] = self._elapsed(meta, now_epoch)
                        meta["worker_pid"] = None
                        meta["error"] = message
                        self._save_meta_locked(job_id, meta)
        else:
            with self._lock:
                meta = self._load_meta_locked(job_id)
                if meta is not None and meta.get("status") not in _TERMINAL_STATES:
                    if cancel_event.is_set():
                        self._mark_cancelled_locked(job_id, meta)
                    else:
                        _atomic_write_json(self._result_path(job_id), result_data)
                        now_epoch = time.time()
                        meta["status"] = "completed"
                        meta["finished_at"] = _now_iso()
                        meta["finished_epoch"] = now_epoch
                        meta["duration_seconds"] = self._elapsed(meta, now_epoch)
                        meta["worker_pid"] = None
                        progress = dict(meta.get("progress") or {})
                        progress["percent"] = 100.0
                        meta["progress"] = progress
                        if isinstance(result_data.get("summary"), dict):
                            meta["summary"] = result_data["summary"]
                        self._save_meta_locked(job_id, meta)
        finally:
            with self._lock:
                self._cancel_events.pop(job_id, None)
                self._active_count = max(0, self._active_count - 1)
                self._dispatch_locked()

    def _elapsed(self, meta: dict[str, Any], now_epoch: float) -> float:
        started = meta.get("started_epoch") or meta.get("created_epoch") or now_epoch
        return round(max(0.0, now_epoch - float(started)), 3)

    def _mark_cancelled_locked(self, job_id: str, meta: dict[str, Any]) -> None:
        now_epoch = time.time()
        meta["status"] = "cancelled"
        meta["finished_at"] = _now_iso()
        meta["finished_epoch"] = now_epoch
        meta["duration_seconds"] = self._elapsed(meta, now_epoch)
        meta["worker_pid"] = None
        self._save_meta_locked(job_id, meta)

    def _set_worker_pid(self, job_id: str, pid: int | None) -> None:
        with self._lock:
            meta = self._load_meta_locked(job_id)
            if meta is None or meta.get("status") in _TERMINAL_STATES:
                if pid is not None:
                    terminate_process_tree_by_pid(pid)
                return
            meta["worker_pid"] = pid
            self._save_meta_locked(job_id, meta)

    def _update_progress(self, job_id: str, progress: dict[str, Any]) -> None:
        with self._lock:
            meta = self._load_meta_locked(job_id)
            if meta is None or meta.get("status") in _TERMINAL_STATES:
                return
            merged = dict(meta.get("progress") or {})
            merged.update(progress)
            meta["progress"] = merged
            self._save_meta_locked(job_id, meta)

    def _public_status(self, meta: dict[str, Any]) -> dict[str, Any]:
        job_id = str(meta["job_id"])
        status = str(meta["status"])
        duration = meta.get("duration_seconds")
        if status == "running" and meta.get("started_epoch"):
            duration = self._elapsed(meta, time.time())
        return {
            "job_id": job_id,
            "type": meta.get("type"),
            "status": status,
            "created_at": meta.get("created_at"),
            "started_at": meta.get("started_at"),
            "finished_at": meta.get("finished_at"),
            "duration_seconds": duration,
            "progress": meta.get("progress") or {},
            "summary": meta.get("summary") or {},
            "error": meta.get("error"),
            "has_result": self._result_path(job_id).is_file(),
        }

    def status(self, job_id: str) -> dict[str, Any]:
        safe_id = _validate_job_id(job_id)
        with self._lock:
            self._cleanup_expired_locked()
            meta = self._load_meta_locked(safe_id)
            if meta is None:
                raise FileNotFoundError(f"Job not found: {safe_id}")
            return self._public_status(meta)

    def cancel(self, job_id: str) -> dict[str, Any]:
        safe_id = _validate_job_id(job_id)
        pid_to_kill: int | None = None
        with self._lock:
            self._cleanup_expired_locked()
            meta = self._load_meta_locked(safe_id)
            if meta is None:
                raise FileNotFoundError(f"Job not found: {safe_id}")
            if meta.get("status") in _TERMINAL_STATES:
                return self._public_status(meta)
            cancel_event = self._cancel_events.get(safe_id)
            if cancel_event is not None:
                cancel_event.set()
            if meta.get("status") == "queued":
                self._pending = deque(
                    item for item in self._pending if item[0] != safe_id
                )
            pid_value = meta.get("worker_pid")
            if isinstance(pid_value, int) and pid_value > 0:
                pid_to_kill = pid_value
            self._mark_cancelled_locked(safe_id, meta)
            result = self._public_status(meta)
        if pid_to_kill is not None:
            terminate_process_tree_by_pid(pid_to_kill)
        return result

    def result(
        self,
        job_id: str,
        offset: int = 0,
        limit: int = _DEFAULT_RESULT_LIMIT,
    ) -> dict[str, Any]:
        safe_id = _validate_job_id(job_id)
        if isinstance(offset, bool) or not isinstance(offset, int) or offset < 0:
            raise ValueError("offset must be an integer >= 0.")
        if (
            isinstance(limit, bool)
            or not isinstance(limit, int)
            or not 1 <= limit <= _MAX_RESULT_LIMIT
        ):
            raise ValueError(f"limit must be an integer between 1 and {_MAX_RESULT_LIMIT}.")
        with self._lock:
            self._cleanup_expired_locked()
            meta = self._load_meta_locked(safe_id)
            if meta is None:
                raise FileNotFoundError(f"Job not found: {safe_id}")
            status = str(meta.get("status"))
            if status != "completed":
                return {
                    "job_id": safe_id,
                    "type": meta.get("type"),
                    "status": status,
                    "ready": False,
                    "error": meta.get("error"),
                    "offset": offset,
                    "limit": limit,
                    "total_chars": 0,
                    "truncated": False,
                    "next_offset": None,
                    "content": "",
                }
            data = _read_json(self._result_path(safe_id))
            if data is None:
                raise FileNotFoundError(f"Result data is missing for job: {safe_id}")
        if meta.get("type") in {"compile_latex", "compile_typst", "run_node_cmd", "run_pytest"}:
            return {
                "job_id": safe_id,
                "type": meta.get("type"),
                "status": status,
                "ready": True,
                "summary": meta.get("summary") or {},
                "result": data,
            }
        full_text = str(data.get("text", ""))
        total_chars = len(full_text)
        sliced = full_text[offset:offset + limit]
        next_offset = offset + len(sliced)
        truncated = next_offset < total_chars
        response: dict[str, Any] = {
            "job_id": safe_id,
            "type": meta.get("type"),
            "status": status,
            "ready": True,
            "summary": meta.get("summary") or {},
            "offset": offset,
            "limit": limit,
            "total_chars": total_chars,
            "truncated": truncated,
            "next_offset": next_offset if truncated else None,
            "content": sliced,
        }
        segments = data.get("segments")
        if isinstance(segments, list):
            response["segments_count"] = len(segments)
        return response


_JOB_MANAGER = JobManager()


def get_job_manager() -> JobManager:
    return _JOB_MANAGER


def job_status(job_id: str) -> dict[str, Any]:
    return _JOB_MANAGER.status(job_id)


def job_result(
    job_id: str,
    offset: int = 0,
    limit: int = _DEFAULT_RESULT_LIMIT,
) -> dict[str, Any]:
    return _JOB_MANAGER.result(job_id, offset=offset, limit=limit)


def job_cancel(job_id: str) -> dict[str, Any]:
    return _JOB_MANAGER.cancel(job_id)


def register_job_tools(mcp: FastMCP) -> None:
    from tools.shared.annotations import READ_ONLY_LOCAL, WRITE_DESTRUCTIVE_LOCAL

    mcp.tool(
        description="Return status, timestamps, progress, and error summary for an async job",
        annotations=READ_ONLY_LOCAL,
    )(job_status)
    mcp.tool(
        description="Return structured command results or paginated text for a completed job",
        annotations=READ_ONLY_LOCAL,
    )(job_result)
    mcp.tool(
        description="Cancel a queued or running async job and terminate its worker process tree",
        annotations=WRITE_DESTRUCTIVE_LOCAL,
    )(job_cancel)
