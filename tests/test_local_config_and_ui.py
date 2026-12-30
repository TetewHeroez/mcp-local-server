import asyncio
import json
import os
import tempfile
import tomllib
import unittest
from pathlib import Path
from unittest.mock import patch

from starlette.requests import Request

import config
import security
import ui
from scripts.tool_flags import write_local_toml
from tools.git import repository as git_tools
from tools.latex import compiler as latex_compiler


def _make_request(method: str, path: str, body: dict | None = None) -> Request:
    payload = json.dumps(body).encode("utf-8") if body is not None else b""
    sent = False

    async def receive():
        nonlocal sent
        if sent:
            return {"type": "http.request", "body": b"", "more_body": False}
        sent = True
        return {"type": "http.request", "body": payload, "more_body": False}

    scope = {
        "type": "http",
        "method": method,
        "path": path,
        "query_string": b"",
        "headers": [(b"content-type", b"application/json")] if body is not None else [],
    }
    return Request(scope, receive)


class SensitiveFileExemptionTests(unittest.TestCase):
    def test_env_example_is_exempt_while_real_env_files_remain_blocked(self) -> None:
        root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        example = root / ".env.example"
        example.write_text("ENABLE_TYPST_TOOLS=false\n", encoding="utf-8")

        self.assertFalse(security.is_sensitive_filename(".env.example"))
        self.assertFalse(security.is_sensitive_filename(".ENV.EXAMPLE"))
        self.assertFalse(security.is_sensitive_path(example))
        security.ensure_not_sensitive(example)
        self.assertFalse(git_tools._is_sensitive_relative(".env.example"))
        self.assertFalse(git_tools._is_sensitive_relative("sub/.env.example"))
        # LaTeX directory scan should allow .env.example in the tree
        latex_compiler._ensure_no_sensitive_descendants(root)

        for blocked in (".env", ".env.local", ".env.production", ".env.backup", "secrets.json"):
            with self.subTest(blocked=blocked):
                self.assertTrue(security.is_sensitive_filename(blocked))
                self.assertTrue(security.is_sensitive_path(root / blocked))
                self.assertTrue(git_tools._is_sensitive_relative(blocked))
                with self.assertRaises(PermissionError):
                    security.ensure_not_sensitive(root / blocked)

        (root / ".env.local").write_text("SECRET=1\n", encoding="utf-8")
        with self.assertRaises(PermissionError):
            latex_compiler._ensure_no_sensitive_descendants(root)


class LocalTomlAndUiTests(unittest.TestCase):
    def setUp(self) -> None:
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.dir_a = self.root / "workspace_a"
        self.dir_b = self.root / "workspace_b"
        self.dir_a.mkdir()
        self.dir_b.mkdir()
        self.env_file = self.root / ".env"
        self.local_file = self.root / "local.toml"

        self.env_file.write_text(
            f"ALLOWED_DIRS={self.dir_a}\n"
            f"READ_ONLY_DIRS=\n"
            "ENABLE_WORD_TOOLS=false\n"
            "ENABLE_LATEX_TOOLS=true\n"
            "ENABLE_TYPST_TOOLS=false\n",
            encoding="utf-8",
        )
        self.enterContext(patch.object(config, "ENV_FILE", self.env_file))
        self.enterContext(patch.object(config, "LOCAL_CONFIG_FILE", self.local_file))
        self.enterContext(patch.dict(os.environ))
        for key in (
            "ALLOWED_DIRS",
            "READ_ONLY_DIRS",
            "ENABLE_WORD_TOOLS",
            "ENABLE_PPTX_TOOLS",
            "ENABLE_LOCAL_AI_TOOLS",
            "ENABLE_LATEX_TOOLS",
            "ENABLE_TYPST_TOOLS",
            "ENABLE_SKILLS_TOOLS",
            "ENABLE_MENDELEY_TOOLS",
            "MENDELEY_CLIENT_ID",
            "MENDELEY_CLIENT_SECRET",
        ):
            os.environ.pop(key, None)

    def test_precedence_process_env_over_local_toml_over_dotenv(self) -> None:
        # Fallback to .env before local.toml exists
        self.assertEqual(config.get_allowed_dirs(), [self.dir_a])
        self.assertEqual(config.get_read_only_dirs(), [])
        self.assertFalse(config.tool_enabled("ENABLE_WORD_TOOLS"))
        self.assertTrue(config.tool_enabled("ENABLE_LATEX_TOOLS"))
        self.assertFalse(config.tool_enabled("ENABLE_TYPST_TOOLS"))

        # local.toml overrides .env
        write_local_toml(
            self.local_file,
            allowed_dirs=[str(self.dir_a), str(self.dir_b)],
            read_only_dirs=[str(self.dir_b)],
            tool_flags={
                "ENABLE_WORD_TOOLS": True,
                "ENABLE_PPTX_TOOLS": True,
                "ENABLE_LOCAL_AI_TOOLS": False,
                "ENABLE_LATEX_TOOLS": False,
                "ENABLE_TYPST_TOOLS": True,
                "ENABLE_MENDELEY_TOOLS": True,
            },
        )
        self.assertEqual(config.get_allowed_dirs(), [self.dir_a, self.dir_b])
        self.assertEqual(config.get_read_only_dirs(), [self.dir_b])
        self.assertTrue(config.tool_enabled("ENABLE_WORD_TOOLS"))
        self.assertTrue(config.tool_enabled("ENABLE_PPTX_TOOLS"))
        self.assertFalse(config.tool_enabled("ENABLE_LATEX_TOOLS"))
        self.assertTrue(config.tool_enabled("ENABLE_TYPST_TOOLS"))

        # Process environment overrides local.toml
        os.environ["ENABLE_TYPST_TOOLS"] = "false"
        self.assertFalse(config.tool_enabled("ENABLE_TYPST_TOOLS"))
        self.assertTrue(config.tool_enabled("ENABLE_TYPST_TOOLS", use_environment=False))

    def test_ui_allowed_dirs_crud_and_read_only_toggle_saves_local_toml(self) -> None:
        # Initial GET falls back to .env
        get_res = asyncio.run(ui.allowed_dirs_handler(_make_request("GET", "/api/allowed-dirs")))
        get_data = json.loads(get_res.body)
        self.assertEqual(get_data["dirs"], [str(self.dir_a)])
        self.assertEqual(get_data["read_only_dirs"], [])
        self.assertFalse(get_data["config_exists"])

        # POST adds dir_b as read-only and creates local.toml
        post_res = asyncio.run(
            ui.allowed_dirs_handler(
                _make_request(
                    "POST",
                    "/api/allowed-dirs",
                    {"path": str(self.dir_b), "read_only": True},
                )
            )
        )
        self.assertEqual(post_res.status_code, 200)
        post_data = json.loads(post_res.body)
        self.assertEqual(post_data["dirs"], [str(self.dir_a), str(self.dir_b)])
        self.assertEqual(post_data["read_only_dirs"], [str(self.dir_b)])
        self.assertTrue(self.local_file.is_file())

        # PATCH flips dir_b back to read-write
        patch_res = asyncio.run(
            ui.allowed_dirs_handler(
                _make_request(
                    "PATCH",
                    "/api/allowed-dirs",
                    {"path": str(self.dir_b), "read_only": False},
                )
            )
        )
        self.assertEqual(patch_res.status_code, 200)
        self.assertEqual(json.loads(patch_res.body)["read_only_dirs"], [])

        # DELETE removes dir_b, then blocks deleting the last remaining dir
        del_res = asyncio.run(
            ui.allowed_dirs_handler(
                _make_request("DELETE", "/api/allowed-dirs", {"path": str(self.dir_b)})
            )
        )
        self.assertEqual(del_res.status_code, 200)
        self.assertEqual(json.loads(del_res.body)["dirs"], [str(self.dir_a)])

        last_del = asyncio.run(
            ui.allowed_dirs_handler(
                _make_request("DELETE", "/api/allowed-dirs", {"path": str(self.dir_a)})
            )
        )
        self.assertEqual(last_del.status_code, 400)

    def test_ui_tool_flags_get_post_validation_and_secret_isolation(self) -> None:
        os.environ["MENDELEY_CLIENT_ID"] = "secret-client-id-123"
        os.environ["MENDELEY_CLIENT_SECRET"] = "top-secret-value-999"

        get_res = asyncio.run(ui.tool_flags_handler(_make_request("GET", "/api/tool-flags")))
        self.assertEqual(get_res.status_code, 200)
        raw_body = get_res.body.decode("utf-8")
        self.assertNotIn("secret-client-id-123", raw_body)
        self.assertNotIn("top-secret-value-999", raw_body)
        get_data = json.loads(raw_body)
        self.assertEqual(len(get_data["modules"]), 7)
        self.assertTrue(get_data["flags"]["ENABLE_LATEX_TOOLS"])
        self.assertFalse(get_data["flags"]["ENABLE_TYPST_TOOLS"])
        self.assertFalse(get_data["flags"]["ENABLE_SKILLS_TOOLS"])

        # Reject unknown flag and non-boolean values
        bad_key = asyncio.run(
            ui.tool_flags_handler(
                _make_request("POST", "/api/tool-flags", {"flags": {"MCP_PATH": True}})
            )
        )
        self.assertEqual(bad_key.status_code, 400)
        bad_val = asyncio.run(
            ui.tool_flags_handler(
                _make_request("POST", "/api/tool-flags", {"flags": {"ENABLE_TYPST_TOOLS": "yes"}})
            )
        )
        self.assertEqual(bad_val.status_code, 400)

        # Toggle Typst ON and LaTeX OFF; preserves existing allowed_dirs in local.toml
        post_res = asyncio.run(
            ui.tool_flags_handler(
                _make_request(
                    "POST",
                    "/api/tool-flags",
                    {"flags": {"ENABLE_TYPST_TOOLS": True, "ENABLE_LATEX_TOOLS": False}},
                )
            )
        )
        self.assertEqual(post_res.status_code, 200)
        post_data = json.loads(post_res.body)
        self.assertTrue(post_data["restart_required"])
        self.assertTrue(post_data["flags"]["ENABLE_TYPST_TOOLS"])
        self.assertFalse(post_data["flags"]["ENABLE_LATEX_TOOLS"])

        # Verify persisted TOML structure cleanly separates non-secret config
        parsed = tomllib.loads(self.local_file.read_text(encoding="utf-8"))
        self.assertEqual(parsed["workspace"]["allowed_dirs"], [str(self.dir_a)])
        self.assertTrue(parsed["tools"]["typst"])
        self.assertFalse(parsed["tools"]["latex"])


if __name__ == "__main__":
    unittest.main()
