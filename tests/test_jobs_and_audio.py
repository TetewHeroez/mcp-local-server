import json
import os
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import patch

import psutil

from tools import register_tools
from tools.media import audio
from tools.media.whisper_worker import WhisperWorkerError, WhisperWorkerManager, make_whisper_profile
from tools.system.jobs import JobContext, JobManager


class ToolRegistry:
    def __init__(self) -> None:
        self.tools: dict[str, object] = {}

    def tool(self, description: str = "", annotations=None):
        def register(function):
            self.tools[function.__name__] = function
            return function

        return register


class JobsAndAudioTests(unittest.TestCase):
    @patch.dict(os.environ, ENABLE_LOCAL_AI_TOOLS="true")
    def test_stage_three_tools_are_registered(self) -> None:
        registry = ToolRegistry()

        register_tools(registry)

        self.assertTrue(
            {"job_status", "job_result", "job_cancel", "transcribe_audio"}.issubset(
                registry.tools
            )
        )

    def test_job_lifecycle_queued_to_completed_and_result_pagination(self) -> None:
        with tempfile.TemporaryDirectory() as temporary_directory:
            manager = JobManager(
                jobs_dir=Path(temporary_directory) / ".jobs",
                max_concurrent=1,
                ttl_hours=24,
            )
            gate = threading.Event()

            def runner(context: JobContext) -> dict[str, object]:
                gate.wait(timeout=5)
                context.update_progress({"percent": 50.0, "last_timestamp": 1.5})
                return {
                    "text": "0123456789abcdefghij",
                    "segments": [{"start": 0.0, "end": 1.5, "text": "sample"}],
                    "summary": {"segments_count": 1},
                }

            first = manager.submit("demo", runner)
            second = manager.submit("demo", runner)
            self.assertEqual(first["status"], "running")
            self.assertEqual(second["status"], "queued")

            not_ready = manager.result(second["job_id"], offset=0, limit=5)
            self.assertFalse(not_ready["ready"])
            self.assertEqual(not_ready["status"], "queued")

            gate.set()
            deadline = time.monotonic() + 5
            while time.monotonic() < deadline:
                s1 = manager.status(first["job_id"])
                s2 = manager.status(second["job_id"])
                if s1["status"] == "completed" and s2["status"] == "completed":
                    break
                time.sleep(0.02)

            self.assertEqual(manager.status(first["job_id"])["status"], "completed")
            self.assertEqual(manager.status(second["job_id"])["status"], "completed")

            page1 = manager.result(first["job_id"], offset=0, limit=8)
            self.assertTrue(page1["ready"])
            self.assertEqual(page1["content"], "01234567")
            self.assertEqual(page1["total_chars"], 20)
            self.assertTrue(page1["truncated"])
            self.assertEqual(page1["next_offset"], 8)
            self.assertEqual(page1["segments_count"], 1)

            page2 = manager.result(first["job_id"], offset=8, limit=8)
            self.assertEqual(page2["content"], "89abcdef")
            self.assertTrue(page2["truncated"])
            self.assertEqual(page2["next_offset"], 16)

            page3 = manager.result(first["job_id"], offset=16, limit=8)
            self.assertEqual(page3["content"], "ghij")
            self.assertFalse(page3["truncated"])
            self.assertIsNone(page3["next_offset"])

    def test_job_cancel_queued_and_running_subprocess_tree(self) -> None:
        with tempfile.TemporaryDirectory() as temporary_directory:
            jobs_root = Path(temporary_directory) / ".jobs"
            child_pid_file = Path(temporary_directory) / "child.pid"
            manager = JobManager(jobs_dir=jobs_root, max_concurrent=1, ttl_hours=24)
            started = threading.Event()

            def long_runner(context: JobContext) -> dict[str, object]:
                process = subprocess.Popen(
                    [
                        sys.executable,
                        "-c",
                        "import pathlib,subprocess,sys,time; "
                        "child=subprocess.Popen([sys.executable,'-c','import time; time.sleep(60)']); "
                        f"pathlib.Path({str(child_pid_file)!r}).write_text(str(child.pid)); "
                        "time.sleep(60)",
                    ],
                    creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
                )
                context.register_pid(process.pid)
                started.set()
                process.wait(timeout=30)
                return {"text": "should not complete"}

            running = manager.submit("long", long_runner)
            queued = manager.submit("long", lambda ctx: {"text": "never"})
            self.assertEqual(queued["status"], "queued")
            self.assertTrue(started.wait(timeout=5))

            cancelled_queued = manager.cancel(queued["job_id"])
            self.assertEqual(cancelled_queued["status"], "cancelled")

            deadline = time.monotonic() + 5
            while not child_pid_file.exists() and time.monotonic() < deadline:
                time.sleep(0.05)
            child_pid = int(child_pid_file.read_text(encoding="utf-8"))

            cancelled_running = manager.cancel(running["job_id"])
            self.assertEqual(cancelled_running["status"], "cancelled")

            deadline = time.monotonic() + 3
            while psutil.pid_exists(child_pid) and time.monotonic() < deadline:
                time.sleep(0.05)
            self.assertFalse(psutil.pid_exists(child_pid))
            time.sleep(0.1)
            self.assertEqual(manager.status(running["job_id"])["status"], "cancelled")

    def test_job_failure_and_ttl_cleanup_and_invalid_id(self) -> None:
        with tempfile.TemporaryDirectory() as temporary_directory:
            jobs_root = Path(temporary_directory) / ".jobs"
            manager = JobManager(jobs_dir=jobs_root, max_concurrent=1, ttl_hours=1)
            with self.assertRaises(ValueError):
                manager.status("../secret")

            def failing_runner(context: JobContext) -> dict[str, object]:
                raise RuntimeError("boom")

            job = manager.submit("fail_test", failing_runner)
            deadline = time.monotonic() + 5
            while time.monotonic() < deadline:
                status = manager.status(job["job_id"])
                if status["status"] == "failed":
                    break
                time.sleep(0.02)
            self.assertEqual(status["status"], "failed")
            self.assertIn("boom", status["error"])

            meta_path = jobs_root / job["job_id"] / "meta.json"
            meta = json.loads(meta_path.read_text(encoding="utf-8"))
            meta["finished_epoch"] = time.time() - 7200
            meta_path.write_text(json.dumps(meta), encoding="utf-8")

            removed = manager.cleanup_expired()
            self.assertEqual(removed, 1)
            self.assertFalse((jobs_root / job["job_id"]).exists())

    def test_transcribe_audio_validation_and_cache_keys(self) -> None:
        with self.assertRaises(ValueError):
            audio.transcribe_audio("notes.txt")
        with tempfile.TemporaryDirectory() as temporary_directory:
            root = Path(temporary_directory).resolve()
            sample = root / "clip.wav"
            sample.write_bytes(b"RIFFdata")
            with (
                patch("tools.media.audio.resolve_safe_path", return_value=sample),
                patch("tools.media.audio.audio_error", return_value=None),
            ):
                with self.assertRaises(ValueError):
                    audio.transcribe_audio(str(sample), model="invalid-model")
                with self.assertRaises(ValueError):
                    audio.transcribe_audio(str(sample), language="bad language!")

        base = audio._cache_key("abc", "small", "ja", True, "int8")
        self.assertNotEqual(base, audio._cache_key("def", "small", "ja", True, "int8"))
        self.assertNotEqual(base, audio._cache_key("abc", "medium", "ja", True, "int8"))
        self.assertNotEqual(base, audio._cache_key("abc", "small", "auto", True, "int8"))
        self.assertNotEqual(base, audio._cache_key("abc", "small", "ja", False, "int8"))
        self.assertNotEqual(base, audio._cache_key("abc", "small", "ja", True, "float16"))

    @patch.dict(os.environ, ENABLE_LOCAL_AI_TOOLS="true")
    def test_transcribe_audio_missing_whisper_skips_job_creation(self) -> None:
        with (
            patch.dict(sys.modules, {"faster_whisper": None}),
            patch("tools.media.audio._validate_audio_path", return_value=Path("clip.wav")),
            patch("tools.media.audio.get_job_manager") as manager,
            patch("tools.media.audio._hash_file") as hash_file,
        ):
            result = audio.transcribe_audio("clip.wav")

        self.assertEqual(result["status"], "unavailable")
        self.assertIn(r".\setup.ps1", result["error"])
        self.assertIn("requirements-ai.txt", result["error"])
        hash_file.assert_not_called()
        manager.assert_not_called()

    @patch.dict(os.environ, ENABLE_LOCAL_AI_TOOLS="true")
    def test_transcribe_audio_cache_hit_and_async_fake_worker(self) -> None:
        with tempfile.TemporaryDirectory() as temporary_directory:
            root = Path(temporary_directory).resolve()
            sample = root / "clip.mp3"
            sample.write_bytes(b"audio-bytes")
            jobs_root = root / ".jobs"
            cache_root = root / ".transcribe_cache"
            cache_root.mkdir()
            manager = JobManager(jobs_dir=jobs_root, max_concurrent=1, ttl_hours=24)

            worker_script = root / "fake_whisper.py"
            worker_script.write_text(
                "import json, sys\n"
                "line = sys.stdin.readline()\n"
                "req = json.loads(line)\n"
                "prof = req['profile']\n"
                "print(json.dumps({'event':'progress','percent':50.0,'last_timestamp':1.0,'duration':2.0,'segments_count':1,'language':'ja'}), flush=True)\n"
                "print(json.dumps({'event':'result','ok':True,'language':'ja','duration':2.0,'segments':[{'start':0.0,'end':1.0,'text':'hello'},{'start':1.0,'end':2.0,'text':'world'}],'plain_text':'hello\\nworld','model':prof['model'],'device':prof['device'],'compute_type':prof['compute_type'],'vad_filter':prof['vad_filter']}), flush=True)\n",
                encoding="utf-8",
            )
            fake_worker = WhisperWorkerManager(
                idle_seconds=60,
                stop_after_job=True,
                command=[sys.executable, "-u", str(worker_script)],
            )
            with (
                patch(
                    "importlib.util.find_spec",
                    side_effect=lambda name: None if name in {"torch", "yomitoku"} else object(),
                ),
                patch("tools.media.audio.resolve_safe_path", return_value=sample),
                patch("tools.media.audio.get_job_manager", return_value=manager),
                patch("tools.media.audio._WHISPER_WORKER", fake_worker),
                patch("tools.media.audio.TRANSCRIBE_CACHE_DIR", cache_root),
                patch("tools.media.audio.WHISPER_DEVICE", "cpu"),
                patch("tools.media.audio.WHISPER_COMPUTE_TYPE", "auto"),
                patch("tools.media.audio.resolve_internal_dir", return_value=cache_root),
            ):
                queued = audio.transcribe_audio(
                    str(sample),
                    language="ja",
                    model="small",
                    vad_filter=True,
                    with_timestamps=True,
                    force_refresh=False,
                )
                self.assertFalse(queued["cached"])
                self.assertIn(queued["status"], {"queued", "running", "completed"})

                deadline = time.monotonic() + 5
                while time.monotonic() < deadline:
                    st = manager.status(queued["job_id"])
                    if st["status"] == "completed":
                        break
                    time.sleep(0.02)
                self.assertEqual(manager.status(queued["job_id"])["status"], "completed")
                self.assertIsNone(fake_worker._process)

                res = manager.result(queued["job_id"], offset=0, limit=100)
                self.assertTrue(res["ready"])
                self.assertIn("[00:00.000 -> 00:01.000] hello", res["content"])
                self.assertEqual(res["segments_count"], 2)

                hit = audio.transcribe_audio(
                    str(sample),
                    language="ja",
                    model="small",
                    vad_filter=True,
                    with_timestamps=False,
                    force_refresh=False,
                )
                self.assertTrue(hit["cached"])
                self.assertEqual(hit["status"], "completed")
                hit_res = manager.result(hit["job_id"], offset=0, limit=100)
                self.assertEqual(hit_res["content"], "hello\nworld")

    def test_whisper_worker_reports_oom_with_profile_details(self) -> None:
        with tempfile.TemporaryDirectory() as temporary_directory:
            worker_script = Path(temporary_directory) / "oom_whisper.py"
            worker_script.write_text(
                "import json, sys\n"
                "sys.stdin.readline()\n"
                "print(json.dumps({'event':'result','ok':False,'oom':True,'error':'MemoryError: cannot allocate'}), flush=True)\n",
                encoding="utf-8",
            )
            manager = WhisperWorkerManager(
                idle_seconds=60,
                stop_after_job=True,
                command=[sys.executable, "-u", str(worker_script)],
            )
            profile = make_whisper_profile("small", "cpu", "auto", "ja", True)
            with self.assertRaises(WhisperWorkerError) as caught:
                manager.run({"file_path": "clip.wav"}, profile)
            self.assertTrue(caught.exception.is_oom)
            self.assertIn("model=small", str(caught.exception))
            self.assertIn("compute_type=int8", str(caught.exception))
            self.assertIsNone(manager._process)

    def test_transcribe_cache_hit_refreshes_mtime_and_cleans_expired_and_quota(self) -> None:
        with tempfile.TemporaryDirectory() as temporary_directory:
            cache_dir = Path(temporary_directory).resolve()
            now = time.time()

            stale_tmp = cache_dir / "old.tmp"
            stale_tmp.write_text("partial", encoding="utf-8")
            os.utime(stale_tmp, (now - 600, now - 600))

            fresh_tmp = cache_dir / "fresh.tmp"
            fresh_tmp.write_text("writing", encoding="utf-8")
            os.utime(fresh_tmp, (now - 30, now - 30))

            expired_json = cache_dir / "expired.json"
            expired_json.write_text(json.dumps({"segments": [], "plain_text": "old"}), encoding="utf-8")
            os.utime(expired_json, (now - 10 * 86400, now - 10 * 86400))

            active_json = cache_dir / "active.json"
            active_json.write_text(json.dumps({"segments": [], "plain_text": "ok"}), encoding="utf-8")
            old_active_time = now - 3 * 86400
            os.utime(active_json, (old_active_time, old_active_time))

            data = audio._read_cache(active_json)
            self.assertIsNotNone(data)
            self.assertGreater(active_json.stat().st_mtime, old_active_time)

            result = audio._cleanup_transcribe_cache_locked(
                cache_dir,
                ttl_days=7,
                max_mb=0,
                now_epoch=now,
            )
            self.assertFalse(stale_tmp.exists())
            self.assertTrue(fresh_tmp.exists())
            self.assertFalse(expired_json.exists())
            self.assertTrue(active_json.exists())
            self.assertEqual(result["deleted_files"], 2)
            self.assertEqual(result["remaining_files"], 1)

            created: list[Path] = []
            for idx, age in enumerate((500, 400, 300, 200, 100)):
                entry = cache_dir / f"q{idx}.json"
                entry.write_text(json.dumps({"segments": [], "plain_text": "x" * 300000}), encoding="utf-8")
                t = now - age
                os.utime(entry, (t, t))
                created.append(entry)

            quota_result = audio._cleanup_transcribe_cache_locked(
                cache_dir,
                ttl_days=0,
                max_mb=1.0,
                now_epoch=now,
            )
            target_bytes = int(1.0 * 1024 * 1024 * 0.8)
            self.assertLessEqual(quota_result["remaining_bytes"], target_bytes)
            self.assertFalse(created[0].exists())
            self.assertTrue(created[4].exists())

    @patch.dict(os.environ, ENABLE_LOCAL_AI_TOOLS="false")
    def test_server_cleans_only_jobs_when_ai_disabled(self) -> None:
        import server

        with (
            patch("tools.pdf.reader.cleanup_ocr_cache") as ocr,
            patch("tools.media.audio.cleanup_transcribe_cache") as transcribe,
            patch("server.get_job_manager") as manager,
        ):
            server._run_cache_cleanups()

        ocr.assert_not_called()
        transcribe.assert_not_called()
        manager.return_value.cleanup_expired.assert_called_once_with()

    @patch.dict(os.environ, ENABLE_LOCAL_AI_TOOLS="true")
    def test_server_run_cache_cleanups_runs_all_targets_resiliently(self) -> None:
        import server

        fake_manager = type("FakeManager", (), {"cleanup_expired": lambda self: calls.append("jobs")})()
        calls: list[str] = []

        def fail_ocr() -> None:
            calls.append("ocr")
            raise RuntimeError("ocr fail")

        with (
            patch("tools.pdf.reader.cleanup_ocr_cache", side_effect=fail_ocr),
            patch("tools.media.audio.cleanup_transcribe_cache", side_effect=lambda: calls.append("transcribe")),
            patch("server.get_job_manager", return_value=fake_manager),
        ):
            server._run_cache_cleanups()

        self.assertEqual(calls, ["ocr", "transcribe", "jobs"])


if __name__ == "__main__":
    unittest.main()
