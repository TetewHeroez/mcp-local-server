import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from tools.system.resources import system_resources
from tools.shared.local_ai import audio_error, ocr_error


class SystemResourcesTests(unittest.TestCase):
    @patch.dict(os.environ, ENABLE_LOCAL_AI_TOOLS="true")
    def test_partial_installations_check_each_feature_separately(self) -> None:
        for missing, available, unavailable in (
            ("faster_whisper", ocr_error, audio_error),
            ("yomitoku", audio_error, ocr_error),
        ):
            with self.subTest(missing=missing), patch(
                "importlib.util.find_spec", side_effect=lambda name: None if name == missing else object()
            ):
                self.assertIsNone(available())
                self.assertIn(r".\setup.ps1", unavailable()["error"])

    @patch("tools.system.resources.get_allowed_dirs", return_value=[])
    def test_disabled_or_missing_ocr_skips_worker(self, get_allowed_dirs) -> None:
        with (
            patch("tools.system.resources._OCR_WORKER.status") as status,
            patch("importlib.util.find_spec", return_value=None) as find_spec,
            patch.dict(os.environ, ENABLE_LOCAL_AI_TOOLS="false"),
        ):
            self.assertEqual(system_resources()["ocr_worker"], "disabled")
            find_spec.assert_not_called()
            os.environ["ENABLE_LOCAL_AI_TOOLS"] = "true"
            self.assertEqual(system_resources()["ocr_worker"], "unavailable")
            status.assert_not_called()

    @patch("tools.system.resources.ocr_error", return_value=None)
    def test_returns_resource_metrics_and_active_worker_summary(self, ocr_error) -> None:
        with tempfile.TemporaryDirectory() as temporary_directory:
            root = Path(temporary_directory).resolve()
            with patch("tools.system.resources.get_allowed_dirs", return_value=[root]), patch(
                "tools.system.resources._OCR_WORKER.status",
                return_value={"alive": True, "rss_mb": 80.5, "pages_processed": 2},
            ):
                result = system_resources()

        self.assertIn("total_mb", result["ram"])
        self.assertIn("available_mb", result["ram"])
        self.assertIn("used_percent", result["ram"])
        self.assertIn("free_mb", result["swap"])
        self.assertTrue(result["disks"][0]["available"])
        self.assertEqual(result["ocr_worker"]["pages_processed"], 2)
        self.assertNotIn("processes", result)


if __name__ == "__main__":
    unittest.main()
