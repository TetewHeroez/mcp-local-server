import asyncio
import os
import sys
import tempfile
import unittest
from importlib.util import find_spec
from types import SimpleNamespace
from io import StringIO
from pathlib import Path
from unittest.mock import patch

from dotenv import load_dotenv
from fastmcp import FastMCP

import config
import install
from tools import register_tools


class ToolRegistry:
    def __init__(self) -> None:
        self.tools: dict[str, object] = {}
        self.annotations: dict[str, object] = {}

    def tool(self, description: str = "", annotations=None):
        def register(function):
            self.tools[function.__name__] = function
            self.annotations[function.__name__] = annotations
            return function

        return register


BASE = {
    "list_allowed_dirs", "list_directory", "read_file", "write_file", "edit_file", "get_file_info",
    "create_directory", "move_file", "trash_file", "copy_file", "hash_file", "search_replace_batch",
    "search_files", "get_tree", "read_pdf", "inspect_pdf", "render_pdf_page",
    "inspect_image", "optimize_image", "archive_zip", "extract_zip", "fetch_url", "download_file",
    "run_node_cmd", "run_pytest", "git_status", "git_diff", "git_log", "git_restore", "git_commit",
    "system_resources", "job_status", "job_result", "job_cancel",
    "fetch_citation",
}
WORD = {"read_docx", "edit_docx", "create_docx"}
PPTX = {"inspect_pptx", "read_pptx", "edit_pptx", "render_pptx_slides"}
LOCAL_AI = {"transcribe_audio", "clear_ocr_cache"}
LATEX = {"compile_latex", "check_latex", "run_bib", "check_bib_refs"}
TYPST = {"compile_typst", "list_typst_fonts"}
SKILLS = {"list_skills", "get_skill", "skill_usage_report"}
MENDELEY = {
    "mendeley_list_folders", "mendeley_create_folder", "mendeley_search_library",
    "mendeley_add_document", "mendeley_update_document", "mendeley_audit_docx",
}


class ToolRegistrationTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp_dir = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.enterContext(patch.object(config, "LOCAL_CONFIG_FILE", self.temp_dir / "local.toml"))
        self.enterContext(patch.object(config, "ENV_FILE", self.temp_dir / ".env"))
        self.enterContext(patch.dict(os.environ))
        os.environ["ENABLE_WORD_TOOLS"] = "false"
        os.environ.pop("ENABLE_PPTX_TOOLS", None)
        os.environ.pop("ENABLE_MENDELEY_TOOLS", None)
        os.environ.pop("ENABLE_LATEX_TOOLS", None)
        os.environ.pop("ENABLE_TYPST_TOOLS", None)
        os.environ.pop("ENABLE_SKILLS_TOOLS", None)
        os.environ.pop("ENABLE_LOCAL_AI_TOOLS", None)
        os.environ.pop("MENDELEY_CLIENT_ID", None)
        os.environ.pop("MENDELEY_CLIENT_SECRET", None)
        if find_spec("docx") is None:
            # Exercise registration independently of the optional document backend.
            def register_docx_tools(mcp):
                for name in WORD:
                    mcp.tool()(type(name, (), {}))

            self.enterContext(patch.dict(sys.modules, {"tools.word.docx": SimpleNamespace(
                register_docx_tools=register_docx_tools,
            )}))
        if find_spec("pptx") is None:
            def register_pptx_tools(mcp):
                for name in PPTX:
                    mcp.tool()(type(name, (), {}))

            self.enterContext(patch.dict(sys.modules, {"tools.pptx.slides": SimpleNamespace(
                register_pptx_tools=register_pptx_tools,
            )}))

    def registered(self) -> set[str]:
        registry = ToolRegistry()
        register_tools(registry)
        return set(registry.tools)

    def test_default_word_enabled(self) -> None:
        os.environ.pop("ENABLE_WORD_TOOLS")
        self.assertEqual(self.registered(), BASE | WORD)

    def test_default_profile(self) -> None:
        with patch.dict(sys.modules, {"tools.media.audio": None, "tools.media.whisper_worker": None}):
            self.assertEqual(self.registered(), BASE)
            os.environ["ENABLE_LOCAL_AI_TOOLS"] = "false"
            self.assertEqual(self.registered(), BASE)

    @patch.dict(os.environ, ENABLE_LOCAL_AI_TOOLS="true")
    def test_local_ai_registration_does_not_load_models(self) -> None:
        with patch.dict(sys.modules, {"torch": None, "yomitoku": None, "faster_whisper": None}):
            self.assertEqual(self.registered(), BASE | LOCAL_AI)

    def test_word_alone_skips_mendeley_import_until_both_credentials_are_set(self) -> None:
        os.environ["ENABLE_WORD_TOOLS"] = "true"
        with patch.dict(sys.modules, {"tools.mendeley": None, "tools.mendeley.client": None}):
            for client_id, secret in (("", ""), ("sample", "  "), (" ", "fixture")):
                with self.subTest(client_id=client_id):
                    os.environ.update(MENDELEY_CLIENT_ID=client_id, MENDELEY_CLIENT_SECRET=secret)
                    self.assertEqual(self.registered(), BASE | WORD)

    @patch.dict(os.environ, MENDELEY_CLIENT_ID="sample", MENDELEY_CLIENT_SECRET="fixture")
    def test_mendeley_follows_word_with_credentials_before_first_login(self) -> None:
        with patch.dict(sys.modules, {"tools.mendeley": None, "tools.mendeley.client": None}):
            self.assertEqual(self.registered(), BASE)
            os.environ["ENABLE_LATEX_TOOLS"] = "true"
            self.assertEqual(self.registered(), BASE | LATEX)
        os.environ.update(ENABLE_WORD_TOOLS="true", ENABLE_LATEX_TOOLS="false")
        self.assertEqual(self.registered(), BASE | MENDELEY | WORD)
        os.environ["ENABLE_LATEX_TOOLS"] = "true"
        self.assertEqual(self.registered(), BASE | MENDELEY | WORD | LATEX)
        os.environ["ENABLE_MENDELEY_TOOLS"] = "false"
        self.assertEqual(self.registered(), BASE | WORD | LATEX)

    @patch("install.find_spec", return_value=object())
    def test_installer_and_registry_share_dotenv_flags(self, find_spec) -> None:
        cases = [
            ("", "requirements-word.txt", BASE | WORD),
            ("ENABLE_WORD_TOOLS=\nENABLE_LATEX_TOOLS=", "requirements-word.txt", BASE | WORD),
            ("ENABLE_WORD_TOOLS=' Yes '", "requirements-word.txt", BASE | WORD),
            ("ENABLE_WORD_TOOLS=off\nENABLE_LATEX_TOOLS=ON", "requirements-base.txt", BASE | LATEX),
            ("ENABLE_WORD_TOOLS=off\nENABLE_TYPST_TOOLS=ON", "requirements-base.txt", BASE | TYPST),
            ("ENABLE_WORD_TOOLS=off\nENABLE_SKILLS_TOOLS=ON", "requirements-base.txt", BASE | SKILLS),
            ("ENABLE_WORD_TOOLS=1\nENABLE_LATEX_TOOLS=true", "requirements-word.txt", BASE | WORD | LATEX),
            ("ENABLE_WORD_TOOLS=0\nENABLE_PPTX_TOOLS=true", "requirements-base.txt -r requirements-pptx.txt", BASE | PPTX),
            ("ENABLE_WORD_TOOLS=1\nENABLE_PPTX_TOOLS=true", "requirements-word.txt -r requirements-pptx.txt", BASE | WORD | PPTX),
            ("ENABLE_WORD_TOOLS=0\nENABLE_LOCAL_AI_TOOLS=true", "requirements-base.txt -r requirements-ai.txt", BASE | LOCAL_AI),
            ("ENABLE_WORD_TOOLS=1\nENABLE_LOCAL_AI_TOOLS=yes", "requirements.txt", BASE | WORD | LOCAL_AI),
        ]
        for contents, requirements, expected in cases:
            with self.subTest(contents=contents), patch.dict(os.environ), patch("install.subprocess.run") as run:
                os.environ.pop("ENABLE_WORD_TOOLS")
                load_dotenv(stream=StringIO(contents))
                install.main()
                run.assert_called_once_with(
                    [sys.executable, "-m", "pip", "install", "-r", *requirements.split()],
                    cwd=Path(install.__file__).resolve().parent, check=True,
                )
                self.assertEqual(self.registered(), expected)

    @patch("install.find_spec", return_value=None)
    def test_installer_bootstraps_dotenv_without_pip(self, find_spec) -> None:
        with patch("install.subprocess.run") as run:
            install.main()
            self.assertEqual(run.call_count, 3)
            self.assertEqual(run.call_args_list[0].args[0], [sys.executable, "-m", "ensurepip"])
            self.assertTrue(run.call_args_list[1].args[0][-1].startswith("python-dotenv"))
            self.assertEqual(run.call_args_list[2].args[0][-1], "requirements-base.txt")

    def test_profiles_skip_disabled_imports(self) -> None:
        for word, latex, typst in (
            (True, True, True),
            (True, False, False),
            (False, True, False),
            (False, False, True),
            (False, False, False),
        ):
            with self.subTest(word=word, latex=latex, typst=typst):
                os.environ["ENABLE_WORD_TOOLS"] = str(word).lower()
                os.environ["ENABLE_LATEX_TOOLS"] = str(latex).lower()
                os.environ["ENABLE_TYPST_TOOLS"] = str(typst).lower()
                missing = {"faster_whisper": None}
                expected = BASE.copy()
                if word:
                    expected.update(WORD)
                else:
                    missing.update({"tools.word.docx": None, "docx": None})
                if latex:
                    expected.update(LATEX)
                else:
                    missing["tools.latex.compiler"] = None
                    missing["tools.latex.references"] = None
                if typst:
                    expected.update(TYPST)
                else:
                    missing["tools.typst.compiler"] = None
                with patch.dict(sys.modules, missing):
                    self.assertEqual(self.registered(), expected)

    def test_boolean_spellings_and_empty_defaults(self) -> None:
        for value in ("", "  ", "1", " TrUe ", "YES", "on", "0", "FALSE", " No ", "Off"):
            with self.subTest(value=value):
                os.environ.update(
                    ENABLE_WORD_TOOLS=value,
                    ENABLE_LATEX_TOOLS=value,
                    ENABLE_TYPST_TOOLS=value,
                    ENABLE_SKILLS_TOOLS=value,
                    ENABLE_LOCAL_AI_TOOLS=value,
                )
                enabled = value.strip().lower() in {"1", "true", "yes", "on"}
                expected = BASE | WORD | LATEX | TYPST | SKILLS | LOCAL_AI if enabled else BASE
                self.assertEqual(self.registered(), expected | WORD if not value.strip() else expected)

    @patch("install.find_spec", return_value=object())
    def test_invalid_flag_names_the_setting(self, find_spec) -> None:
        for name in (
            "ENABLE_WORD_TOOLS",
            "ENABLE_PPTX_TOOLS",
            "ENABLE_LATEX_TOOLS",
            "ENABLE_TYPST_TOOLS",
            "ENABLE_SKILLS_TOOLS",
            "ENABLE_LOCAL_AI_TOOLS",
            "ENABLE_MENDELEY_TOOLS",
        ):
            with self.subTest(name=name), patch.dict(os.environ, {name: "sometimes"}):
                with self.assertRaisesRegex(ValueError, name):
                    self.registered()
                with patch("install.subprocess.run") as run, self.assertRaisesRegex(ValueError, name):
                    install.main()
                run.assert_not_called()

    @patch.dict(os.environ, ENABLE_WORD_TOOLS="true")
    def test_missing_docx_reports_word_install_command(self) -> None:
        with patch.dict(sys.modules, {"docx": None}):
            sys.modules.pop("tools.word.docx", None)
            with self.assertLogs("tools", level="WARNING") as logs:
                self.assertEqual(self.registered(), BASE)
            self.assertIn("setup.ps1", logs.output[0])

    @patch.dict(os.environ, ENABLE_PPTX_TOOLS="true")
    def test_missing_pptx_reports_setup_command(self) -> None:
        with patch.dict(sys.modules, {"pptx": None}):
            sys.modules.pop("tools.pptx.slides", None)
            with self.assertLogs("tools", level="WARNING") as logs:
                self.assertEqual(self.registered(), BASE)
            self.assertIn("setup.ps1", logs.output[0])

    def test_all_registered_tools_define_valid_annotations(self) -> None:
        os.environ.update(
            ENABLE_LATEX_TOOLS="true",
            ENABLE_TYPST_TOOLS="true",
            ENABLE_SKILLS_TOOLS="true",
            ENABLE_LOCAL_AI_TOOLS="true",
            ENABLE_WORD_TOOLS="true" if find_spec("docx") is not None else "false",
            ENABLE_PPTX_TOOLS="true" if find_spec("pptx") is not None else "false",
            ENABLE_MENDELEY_TOOLS="true",
            MENDELEY_CLIENT_ID="sample",
            MENDELEY_CLIENT_SECRET="fixture",
        )
        registry = ToolRegistry()
        register_tools(registry)
        if find_spec("docx") is None:
            from tools.mendeley import register_mendeley_tools

            register_mendeley_tools(registry)

        expected_keys = {"readOnlyHint", "destructiveHint", "idempotentHint", "openWorldHint"}
        for name, ann in registry.annotations.items():
            with self.subTest(tool=name):
                self.assertIsInstance(ann, dict)
                self.assertEqual(set(ann), expected_keys)
                for key in expected_keys:
                    self.assertIsInstance(ann[key], bool)

        for ro_local in (
            "list_allowed_dirs",
            "list_directory",
            "read_file",
            "search_files",
            "git_status",
            "check_latex",
            "list_typst_fonts",
            "list_skills",
            "get_skill",
            "skill_usage_report",
            "job_status",
        ):
            self.assertTrue(registry.annotations[ro_local]["readOnlyHint"])
            self.assertFalse(registry.annotations[ro_local]["destructiveHint"])
            self.assertFalse(registry.annotations[ro_local]["openWorldHint"])

        for ro_ext in ("fetch_url", "mendeley_list_folders", "mendeley_search_library", "mendeley_audit_docx"):
            self.assertTrue(registry.annotations[ro_ext]["readOnlyHint"])
            self.assertTrue(registry.annotations[ro_ext]["openWorldHint"])

        for destructive in ("write_file", "edit_file", "trash_file", "git_restore", "run_pytest", "run_node_cmd"):
            self.assertFalse(registry.annotations[destructive]["readOnlyHint"])
            self.assertTrue(registry.annotations[destructive]["destructiveHint"])

    def test_fastmcp_accepts_and_serializes_tool_annotations(self) -> None:
        os.environ.update(
            ENABLE_WORD_TOOLS="false",
            ENABLE_PPTX_TOOLS="false",
            ENABLE_LATEX_TOOLS="true",
            ENABLE_TYPST_TOOLS="true",
            ENABLE_SKILLS_TOOLS="true",
            ENABLE_LOCAL_AI_TOOLS="true",
        )
        server = FastMCP("test-annotations")
        register_tools(server)
        tools = asyncio.run(server.list_tools())
        by_name = {tool.name: tool for tool in tools}

        self.assertIn("read_file", by_name)
        self.assertIn("fetch_url", by_name)
        self.assertIn("trash_file", by_name)
        for name, tool in by_name.items():
            with self.subTest(tool=name):
                self.assertIsNotNone(tool.annotations)

        read_wire = by_name["read_file"].to_mcp_tool().model_dump(
            by_alias=True, exclude_none=True
        )["annotations"]
        self.assertEqual(
            read_wire,
            {
                "readOnlyHint": True,
                "destructiveHint": False,
                "idempotentHint": True,
                "openWorldHint": False,
            },
        )
        fetch_wire = by_name["fetch_url"].to_mcp_tool().model_dump(
            by_alias=True, exclude_none=True
        )["annotations"]
        self.assertTrue(fetch_wire["readOnlyHint"])
        self.assertTrue(fetch_wire["openWorldHint"])
        trash_wire = by_name["trash_file"].to_mcp_tool().model_dump(
            by_alias=True, exclude_none=True
        )["annotations"]
        self.assertFalse(trash_wire["readOnlyHint"])
        self.assertTrue(trash_wire["destructiveHint"])


if __name__ == "__main__":
    unittest.main()
