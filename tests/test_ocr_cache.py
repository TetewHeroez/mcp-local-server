import json
import os
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from tools import register_tools
from tools.pdf import reader as pdf


class ToolRegistry:
    def __init__(self) -> None:
        self.tools: dict[str, object] = {}

    def tool(self, description: str = "", annotations=None):
        def register(function):
            self.tools[function.__name__] = function
            return function

        return register


class OcrCacheTests(unittest.TestCase):
    def _make_entry(self, directory: Path, name: str, size_bytes: int, age_seconds: float, now: float) -> Path:
        path = directory / name
        payload = json.dumps({"text": "x" * max(1, size_bytes - 12)})
        path.write_text(payload, encoding="utf-8")
        target_time = now - age_seconds
        os.utime(path, (target_time, target_time))
        return path

    @patch.dict(os.environ, ENABLE_LOCAL_AI_TOOLS="true")
    def test_clear_ocr_cache_is_registered(self) -> None:
        registry = ToolRegistry()

        register_tools(registry)

        self.assertIn("clear_ocr_cache", registry.tools)

    def test_cache_hit_refreshes_mtime(self) -> None:
        with tempfile.TemporaryDirectory() as temporary_directory:
            cache_dir = Path(temporary_directory).resolve()
            now = time.time()
            entry = self._make_entry(cache_dir, "hit.json", 64, 3600, now)
            old_mtime = entry.stat().st_mtime
            warnings: list[str] = []

            found, text = pdf._read_cached_text(entry, warnings)

            self.assertTrue(found)
            self.assertTrue(text.startswith("x"))
            self.assertGreater(entry.stat().st_mtime, old_mtime)
            self.assertEqual(warnings, [])

    def test_cleanup_removes_stale_tmp_and_expired_ttl_entries(self) -> None:
        with tempfile.TemporaryDirectory() as temporary_directory:
            cache_dir = Path(temporary_directory).resolve()
            now = time.time()
            stale_tmp = cache_dir / "old.tmp"
            stale_tmp.write_text("partial", encoding="utf-8")
            os.utime(stale_tmp, (now - 600, now - 600))
            fresh_tmp = cache_dir / "fresh.tmp"
            fresh_tmp.write_text("writing", encoding="utf-8")
            os.utime(fresh_tmp, (now - 30, now - 30))
            old_json = self._make_entry(cache_dir, "old.json", 100, 10 * 86400, now)
            new_json = self._make_entry(cache_dir, "new.json", 100, 2 * 86400, now)

            result = pdf._cleanup_ocr_cache_locked(
                cache_dir,
                ttl_days=5,
                max_mb=0,
                now_epoch=now,
            )

            self.assertFalse(stale_tmp.exists())
            self.assertTrue(fresh_tmp.exists())
            self.assertFalse(old_json.exists())
            self.assertTrue(new_json.exists())
            self.assertEqual(result["deleted_files"], 2)
            self.assertEqual(result["remaining_files"], 1)

            disabled = pdf._cleanup_ocr_cache_locked(
                cache_dir,
                ttl_days=0,
                max_mb=0,
                now_epoch=now + 100 * 86400,
            )
            self.assertTrue(new_json.exists())
            self.assertEqual(disabled["remaining_files"], 1)

    def test_cleanup_evicts_oldest_down_to_80_percent_quota(self) -> None:
        with tempfile.TemporaryDirectory() as temporary_directory:
            cache_dir = Path(temporary_directory).resolve()
            now = time.time()
            sizes = []
            created = []
            for idx, age in enumerate((500, 400, 300, 200, 100)):
                entry = self._make_entry(cache_dir, f"e{idx}.json", 300000, age, now)
                created.append(entry)
                sizes.append(entry.stat().st_size)

            result = pdf._cleanup_ocr_cache_locked(
                cache_dir,
                ttl_days=0,
                max_mb=1.0,
                now_epoch=now,
            )

            target_bytes = int(1.0 * 1024 * 1024 * 0.8)
            self.assertLessEqual(result["remaining_bytes"], target_bytes)
            self.assertFalse(created[0].exists())
            self.assertFalse(created[1].exists())
            self.assertTrue(created[4].exists())
            self.assertGreater(result["deleted_files"], 0)

    def test_cleanup_handles_locked_files_and_skips_symlinks(self) -> None:
        with tempfile.TemporaryDirectory() as temporary_directory:
            base = Path(temporary_directory).resolve()
            cache_dir = base / ".ocr_cache"
            cache_dir.mkdir()
            outside = base / "outside.json"
            outside.write_text('{"text":"keep"}', encoding="utf-8")
            now = time.time()
            old_entry = self._make_entry(cache_dir, "locked.json", 120, 40 * 86400, now)
            fake_link = cache_dir / "link.json"
            fake_link.write_text('{"text":"link"}', encoding="utf-8")
            real_is_symlink = Path.is_symlink

            def patched_is_symlink(self_path: Path) -> bool:
                if self_path.name == "link.json":
                    return True
                return real_is_symlink(self_path)

            real_unlink = Path.unlink

            def patched_unlink(self_path: Path, missing_ok: bool = False) -> None:
                if self_path == old_entry:
                    raise PermissionError("file in use")
                return real_unlink(self_path, missing_ok=missing_ok)

            with (
                patch.object(Path, "is_symlink", patched_is_symlink),
                patch.object(Path, "unlink", patched_unlink),
            ):
                result = pdf._cleanup_ocr_cache_locked(
                    cache_dir,
                    ttl_days=1,
                    max_mb=0,
                    now_epoch=now,
                )

            self.assertTrue(outside.exists())
            self.assertTrue(fake_link.exists())
            self.assertTrue(old_entry.exists())
            self.assertEqual(result["deleted_files"], 0)
            self.assertEqual(result["remaining_files"], 1)

    def test_throttled_cleanup_after_writes(self) -> None:
        with tempfile.TemporaryDirectory() as temporary_directory:
            cache_dir = Path(temporary_directory).resolve()
            with (
                patch.object(pdf, "_OCR_CACHE_LAST_CLEANUP", time.monotonic()),
                patch.object(pdf, "_OCR_CACHE_WRITES_SINCE_CLEANUP", 0),
                patch("tools.pdf.reader._cleanup_ocr_cache_locked") as cleanup_mock,
            ):
                warnings: list[str] = []
                pdf._write_cached_text(cache_dir / "first.json", "hello", warnings)
                cleanup_mock.assert_not_called()
                pdf._OCR_CACHE_WRITES_SINCE_CLEANUP = pdf._OCR_CACHE_CLEANUP_WRITE_THRESHOLD - 1
                pdf._write_cached_text(cache_dir / "second.json", "world", warnings)
                cleanup_mock.assert_called_once_with(cache_dir)

    @patch.dict(os.environ, ENABLE_LOCAL_AI_TOOLS="true")
    def test_clear_ocr_cache_unavailable(self) -> None:
        with patch("importlib.util.find_spec", return_value=None), patch.object(
            pdf, "_get_cache_directory"
        ) as cache:
            result = pdf.clear_ocr_cache()
        self.assertEqual(result["status"], "unavailable")
        self.assertIn("requirements-ai.txt", result["error"])
        cache.assert_not_called()

    @patch("tools.pdf.reader.ocr_error", return_value=None)
    def test_clear_ocr_cache_dry_run_and_max_age_days(self, _ocr_error) -> None:
        with tempfile.TemporaryDirectory() as temporary_directory:
            cache_dir = Path(temporary_directory).resolve()
            now = time.time()
            old_entry = self._make_entry(cache_dir, "old.json", 200, 10 * 86400, now)
            new_entry = self._make_entry(cache_dir, "new.json", 200, 1 * 86400, now)
            with patch("tools.pdf.reader._get_cache_directory", return_value=cache_dir):
                dry = pdf.clear_ocr_cache(max_age_days=5, dry_run=True)
                self.assertTrue(dry["dry_run"])
                self.assertEqual(dry["deleted_files"], 1)
                self.assertEqual(dry["remaining_files"], 1)
                self.assertTrue(old_entry.exists())
                self.assertTrue(new_entry.exists())

                pruned = pdf.clear_ocr_cache(max_age_days=5, dry_run=False)
                self.assertFalse(pruned["dry_run"])
                self.assertEqual(pruned["deleted_files"], 1)
                self.assertEqual(pruned["remaining_files"], 1)
                self.assertFalse(old_entry.exists())
                self.assertTrue(new_entry.exists())

                cleared = pdf.clear_ocr_cache(max_age_days=None, dry_run=False)
                self.assertEqual(cleared["deleted_files"], 1)
                self.assertEqual(cleared["remaining_files"], 0)
                self.assertEqual(cleared["remaining_bytes"], 0)
                self.assertFalse(new_entry.exists())

                with self.assertRaises(ValueError):
                    pdf.clear_ocr_cache(max_age_days=-1)


if __name__ == "__main__":
    unittest.main()
