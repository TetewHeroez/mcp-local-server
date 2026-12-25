import os
import sys
import unittest
from unittest.mock import patch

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
}
WORD = {"read_docx", "edit_docx", "create_docx"}
LATEX = {"compile_latex", "check_latex", "run_bib"}


class ToolRegistrationTests(unittest.TestCase):
    def setUp(self) -> None:
        self.enterContext(patch.dict(os.environ))
        os.environ.pop("ENABLE_WORD_TOOLS", None)
        os.environ.pop("ENABLE_LATEX_TOOLS", None)

    def registered(self) -> set[str]:
        registry = ToolRegistry()
        register_tools(registry)
        return set(registry.tools)

    def test_default_profile(self) -> None:
        self.assertEqual(self.registered(), BASE | WORD | LATEX)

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
                    missing.update({"tools.docx_tools": None, "docx": None})
                if latex:
                    expected.update(LATEX)
                else:
                    missing["tools.latex"] = None
                with patch.dict(sys.modules, missing):
                    self.assertEqual(self.registered(), expected)

    def test_boolean_spellings_and_empty_defaults(self) -> None:
        for value in ("", "  ", "1", " TrUe ", "YES", "on", "0", "FALSE", " No ", "Off"):
            with self.subTest(value=value):
                os.environ.update(ENABLE_WORD_TOOLS=value, ENABLE_LATEX_TOOLS=value)
                enabled = value.strip().lower() not in {"0", "false", "no", "off"}
                self.assertEqual(self.registered(), BASE | WORD | LATEX if enabled else BASE)

    def test_invalid_flag_names_the_setting(self) -> None:
        for name in ("ENABLE_WORD_TOOLS", "ENABLE_LATEX_TOOLS"):
            with self.subTest(name=name), patch.dict(os.environ, {name: "sometimes"}):
                with self.assertRaisesRegex(ValueError, name):
                    self.registered()

    def test_missing_docx_reports_word_install_command(self) -> None:
        with patch.dict(sys.modules, {"docx": None}):
            sys.modules.pop("tools.docx_tools", None)
            with self.assertRaisesRegex(RuntimeError, r"python-docx.*pip install -r requirements-word\.txt"):
                self.registered()


if __name__ == "__main__":
    unittest.main()
