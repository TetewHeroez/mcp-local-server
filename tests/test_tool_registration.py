import os
import sys
import unittest
from io import StringIO
from pathlib import Path
from unittest.mock import patch

from dotenv import load_dotenv

import install
from tools import register_tools


class ToolRegistry:
    def __init__(self) -> None:
        self.tools: dict[str, object] = {}

    def tool(self, description: str = ""):
        def register(function):
            self.tools[function.__name__] = function
            return function

        return register


BASE = {
    "list_allowed_dirs", "list_directory", "read_file", "write_file", "edit_file", "get_file_info",
    "create_directory", "move_file", "trash_file", "copy_file", "hash_file", "search_replace_batch",
    "search_files", "get_tree", "read_pdf", "inspect_pdf", "render_pdf_page", "clear_ocr_cache",
    "inspect_image", "optimize_image", "archive_zip", "extract_zip", "fetch_url", "download_file",
    "run_node_cmd", "git_status", "git_diff", "git_log", "git_restore", "git_commit",
    "system_resources", "job_status", "job_result", "job_cancel", "transcribe_audio",
    "fetch_citation",
}
WORD = {"read_docx", "edit_docx", "create_docx"}
LATEX = {"compile_latex", "check_latex", "run_bib", "check_bib_refs"}
MENDELEY = {
    "mendeley_list_folders", "mendeley_create_folder", "mendeley_search_library",
    "mendeley_add_document", "mendeley_update_document", "mendeley_audit_docx",
}


class ToolRegistrationTests(unittest.TestCase):
    def setUp(self) -> None:
        self.enterContext(patch.dict(os.environ))
        os.environ.pop("ENABLE_WORD_TOOLS", None)
        os.environ.pop("ENABLE_LATEX_TOOLS", None)
        os.environ.pop("MENDELEY_CLIENT_ID", None)
        os.environ.pop("MENDELEY_CLIENT_SECRET", None)

    def registered(self) -> set[str]:
        registry = ToolRegistry()
        register_tools(registry)
        return set(registry.tools)

    def test_default_profile(self) -> None:
        self.assertEqual(self.registered(), BASE)

    def test_word_alone_skips_mendeley_import_until_both_credentials_are_set(self) -> None:
        os.environ["ENABLE_WORD_TOOLS"] = "true"
        with patch.dict(sys.modules, {"tools.mendeley": None, "tools.mendeley_client": None}):
            for client_id, secret in (("", ""), ("sample", "  "), (" ", "fixture")):
                with self.subTest(client_id=client_id):
                    os.environ.update(MENDELEY_CLIENT_ID=client_id, MENDELEY_CLIENT_SECRET=secret)
                    self.assertEqual(self.registered(), BASE | WORD)

    @patch.dict(os.environ, MENDELEY_CLIENT_ID="sample", MENDELEY_CLIENT_SECRET="fixture")
    def test_mendeley_follows_word_with_credentials_before_first_login(self) -> None:
        with patch.dict(sys.modules, {"tools.mendeley": None, "tools.mendeley_client": None}):
            self.assertEqual(self.registered(), BASE)
            os.environ["ENABLE_LATEX_TOOLS"] = "true"
            self.assertEqual(self.registered(), BASE | LATEX)
        os.environ.update(ENABLE_WORD_TOOLS="true", ENABLE_LATEX_TOOLS="false")
        self.assertEqual(self.registered(), BASE | MENDELEY | WORD)
        os.environ["ENABLE_LATEX_TOOLS"] = "true"
        self.assertEqual(self.registered(), BASE | MENDELEY | WORD | LATEX)

    @patch("install.find_spec", return_value=object())
    def test_installer_and_registry_share_dotenv_flags(self, find_spec) -> None:
        cases = [
            ("", "requirements-base.txt", BASE),
            ("ENABLE_WORD_TOOLS=\nENABLE_LATEX_TOOLS=", "requirements-base.txt", BASE),
            ("ENABLE_WORD_TOOLS=' Yes '", "requirements-word.txt", BASE | WORD),
            ("ENABLE_LATEX_TOOLS=ON", "requirements-base.txt", BASE | LATEX),
            ("ENABLE_WORD_TOOLS=1\nENABLE_LATEX_TOOLS=true", "requirements.txt", BASE | WORD | LATEX),
        ]
        for contents, requirements, expected in cases:
            with self.subTest(contents=contents), patch.dict(os.environ), patch("install.subprocess.run") as run:
                load_dotenv(stream=StringIO(contents))
                install.main()
                run.assert_called_once_with(
                    [sys.executable, "-m", "pip", "install", "-r", requirements],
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
        for word, latex in ((True, True), (True, False), (False, True), (False, False)):
            with self.subTest(word=word, latex=latex):
                os.environ["ENABLE_WORD_TOOLS"] = str(word).lower()
                os.environ["ENABLE_LATEX_TOOLS"] = str(latex).lower()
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
                with patch.dict(sys.modules, missing):
                    self.assertEqual(self.registered(), expected)

    def test_boolean_spellings_and_empty_defaults(self) -> None:
        for value in ("", "  ", "1", " TrUe ", "YES", "on", "0", "FALSE", " No ", "Off"):
            with self.subTest(value=value):
                os.environ.update(ENABLE_WORD_TOOLS=value, ENABLE_LATEX_TOOLS=value)
                enabled = value.strip().lower() in {"1", "true", "yes", "on"}
                self.assertEqual(self.registered(), BASE | WORD | LATEX if enabled else BASE)

    @patch("install.find_spec", return_value=object())
    def test_invalid_flag_names_the_setting(self, find_spec) -> None:
        for name in ("ENABLE_WORD_TOOLS", "ENABLE_LATEX_TOOLS"):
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
            with self.assertRaisesRegex(RuntimeError, r"python-docx.*python install\.py"):
                self.registered()


if __name__ == "__main__":
    unittest.main()
