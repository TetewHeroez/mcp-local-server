import os
import subprocess
import tempfile
import unittest
from contextlib import redirect_stdout
from io import StringIO
from pathlib import Path
from unittest.mock import call, patch

from scripts import sync_env


class SyncEnvTests(unittest.TestCase):
    def setUp(self) -> None:
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(patch.object(sync_env, "ROOT", self.root))
        self.enterContext(patch.dict(os.environ, clear=True))
        self.run = self.enterContext(patch("scripts.sync_env.subprocess.run"))
        self.output = self.enterContext(redirect_stdout(StringIO()))

    def configure(self, content: str) -> None:
        (self.root / ".env").write_text(content, encoding="utf-8-sig")

    def test_profiles(self) -> None:
        cases = [
            ("", ["word"]),
            ("ENABLE_WORD_TOOLS=false", []),
            ("ENABLE_WORD_TOOLS=' Yes ' # enabled", ["word"]),
            ('export ENABLE_WORD_TOOLS = "No"# disabled', []),
            ("ENABLE_WORD_TOOLS=OFF\nENABLE_LATEX_TOOLS=on", []),
            ("ENABLE_WORD_TOOLS=OFF\nENABLE_TYPST_TOOLS=on", []),
            ("ENABLE_WORD_TOOLS=OFF\nENABLE_SKILLS_TOOLS=on", []),
            ("ENABLE_WORD_TOOLS=0\nENABLE_PPTX_TOOLS=true", ["pptx"]),
            ("ENABLE_WORD_TOOLS=true\nENABLE_PPTX_TOOLS=1", ["word", "pptx"]),
            ("ENABLE_WORD_TOOLS=0\nENABLE_LOCAL_AI_TOOLS=1", ["ai"]),
            ("ENABLE_WORD_TOOLS=true\nENABLE_PPTX_TOOLS=yes\nENABLE_LOCAL_AI_TOOLS=On\n"
             "ENABLE_LATEX_TOOLS=yes\nENABLE_MENDELEY_TOOLS=true", ["word", "pptx", "ai"]),
        ]
        for content, extras in cases:
            with self.subTest(content=content):
                self.configure(content)
                self.run.reset_mock()
                self.assertEqual(sync_env.main([]), 0)
                command = ["uv", "sync"]
                for name in extras:
                    command.extend(["--extra", name])
                self.run.assert_called_once_with(command, cwd=self.root, check=True)

    def test_prune_after_success_and_dev_extra(self) -> None:
        self.configure("ENABLE_WORD_TOOLS=false")
        self.assertEqual(sync_env.main(["--dev", "--prune-cache"]), 0)
        self.assertEqual(self.run.call_args_list, [
            call(["uv", "sync", "--extra", "dev"], cwd=self.root, check=True),
            call(["uv", "cache", "prune"], cwd=self.root, check=True),
        ])

    def test_failed_sync_skips_prune(self) -> None:
        self.configure("")
        self.run.side_effect = subprocess.CalledProcessError(2, ["uv", "sync"])
        self.assertEqual(sync_env.main(["--prune-cache"]), 2)
        self.run.assert_called_once()

    def test_dry_run_respects_process_overrides_and_prints_only_flags(self) -> None:
        self.configure("ENABLE_WORD_TOOLS=false\nOTHER=private-fixture")
        os.environ["ENABLE_WORD_TOOLS"] = "1"
        self.assertEqual(sync_env.main(["--dry-run", "--prune-cache"]), 0)
        self.run.assert_not_called()
        output = self.output.getvalue()
        self.assertIn("uv sync --extra word", output)
        self.assertIn("uv cache prune", output)
        self.assertIn("ENABLE_TYPST_TOOLS=false", output)
        self.assertIn("ENABLE_SKILLS_TOOLS=false", output)
        self.assertIn("ENABLE_LOCAL_AI_TOOLS=false", output)
        self.assertNotIn("private-fixture", output)

    def test_local_toml_overrides_dotenv_and_supports_local_toml_only(self) -> None:
        # local.toml alone works even when .env is absent
        (self.root / "local.toml").write_text(
            "[tools]\nword = false\npptx = true\nlocal_ai = false\ntypst = true\n",
            encoding="utf-8",
        )
        self.assertEqual(sync_env.main([]), 0)
        self.run.assert_called_once_with(["uv", "sync", "--extra", "pptx"], cwd=self.root, check=True)

        # local.toml overrides .env values
        self.configure("ENABLE_WORD_TOOLS=true\nENABLE_PPTX_TOOLS=false\nENABLE_LOCAL_AI_TOOLS=true")
        self.run.reset_mock()
        self.assertEqual(sync_env.main([]), 0)
        self.run.assert_called_once_with(["uv", "sync", "--extra", "pptx"], cwd=self.root, check=True)

        # Process environment still overrides local.toml
        os.environ["ENABLE_LOCAL_AI_TOOLS"] = "true"
        self.run.reset_mock()
        self.assertEqual(sync_env.main([]), 0)
        self.run.assert_called_once_with(
            ["uv", "sync", "--extra", "pptx", "--extra", "ai"],
            cwd=self.root,
            check=True,
        )

    def test_missing_or_invalid_config_stops_before_sync(self) -> None:
        for content, message in ((None, ".env.example"), ("ENABLE_LOCAL_AI_TOOLS=maybe", "ENABLE_LOCAL_AI_TOOLS")):
            with self.subTest(content=content), patch("sys.stderr", new_callable=StringIO) as error:
                if content is not None:
                    self.configure(content)
                with self.assertRaises(SystemExit):
                    sync_env.main([])
                self.assertIn(message, error.getvalue())
                self.run.assert_not_called()
