import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from tools.system.resources import system_resources


class SystemResourcesTests(unittest.TestCase):
    def test_returns_resource_metrics_and_active_worker_summary(self) -> None:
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
