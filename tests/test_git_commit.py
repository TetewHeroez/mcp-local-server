import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from tools.git import repository as git_tools


class GitCommitTests(unittest.TestCase):
    def setUp(self) -> None:
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name).resolve()
        self.repo = self.root / "repository"
        self.repo.mkdir()
        self.enterContext(patch("tools.git.repository.get_allowed_dirs", return_value=[self.root]))
        self.enterContext(patch("security.get_allowed_dirs", return_value=[self.root]))
        self.enterContext(patch("tools.git.repository.is_path_read_only", return_value=False))
        self.enterContext(patch("security.is_path_read_only", return_value=False))
        self.git("init", "-q")
        self.git("config", "user.name", "Test User")
        self.git("config", "user.email", "test@example.invalid")
        self.git("config", "core.autocrlf", "false")
        self.tracked = self.repo / "tracked file.txt"
        self.tracked.write_text("initial\n", encoding="utf-8")
        self.git("add", "--", self.tracked.name)
        self.git("commit", "-qm", "Initial")

    def git(self, *arguments: str) -> str:
        return git_tools._git_command(self.repo, list(arguments)).strip()

    def test_preview_preserves_index_and_commit_only_includes_selected_files(self) -> None:
        self.tracked.write_text("modified\n", encoding="utf-8")
        (self.repo / "unselected.txt").touch()
        original = self.git("rev-parse", "HEAD")
        index = self.repo / ".git" / "index"
        before = index.read_bytes()
        preview = git_tools.git_commit(str(self.repo), "Edit file", paths=[self.tracked.name])
        self.assertFalse(preview["confirmed"])
        self.assertFalse(preview["committed"])
        self.assertEqual(preview["files_to_commit"], [self.tracked.name])
        self.assertEqual(preview["branch"], self.git("branch", "--show-current"))
        self.assertEqual(preview["message"], "Edit file")
        self.assertEqual(index.read_bytes(), before)
        self.assertEqual(self.git("rev-parse", "HEAD"), original)

        result = git_tools.git_commit(
            str(self.repo), "Edit file", paths=[self.tracked.name], confirm=True,
        )
        self.assertTrue(result["confirmed"])
        self.assertTrue(result["committed"])
        self.assertIn("Edit file", result["summary"])
        self.assertEqual(result["commit_hash"], self.git("rev-parse", "HEAD"))
        self.assertNotEqual(original, result["commit_hash"])
        self.assertEqual(result["files_to_commit"], [self.tracked.name])
        self.assertEqual(self.git("show", "--format=", "--name-only", "HEAD"), self.tracked.name)
        self.assertEqual(self.git("status", "--porcelain"), "?? unselected.txt")

    def test_all_changes_includes_additions_and_deletions(self) -> None:
        self.tracked.unlink()
        (self.repo / "new.txt").write_text("new", encoding="utf-8")
        result = git_tools.git_commit(str(self.repo), "Replace", all_changes=True, confirm=True)
        self.assertTrue(result["committed"])
        self.assertCountEqual(result["files_to_commit"], [self.tracked.name, "new.txt"])
        self.assertEqual(self.git("status", "--porcelain"), "")

    def test_sensitive_files_block_entire_operation_before_add(self) -> None:
        folder = self.repo / "folder"
        folder.mkdir()
        (folder / "safe.txt").touch()
        (folder / ".env").touch()
        with patch.object(git_tools, "_git_command", wraps=git_tools._git_command) as command:
            for options in (
                {"paths": ["folder/.env"]},
                {"paths": ["folder"]},
                {"all_changes": True},
            ):
                for confirm in (False, True):
                    with self.subTest(options=options, confirm=confirm):
                        with self.assertRaises(PermissionError):
                            git_tools.git_commit(str(self.repo), "Edit", confirm=confirm, **options)
            self.assertFalse(any("add" in call.args[1] for call in command.call_args_list))
        self.assertEqual(self.git("diff", "--cached", "--name-only"), "")

    def test_rejects_unrelated_staged_file_before_add(self) -> None:
        (self.repo / ".env").touch()
        self.git("add", "--", ".env")
        self.tracked.write_text("modified", encoding="utf-8")
        with self.assertRaises(PermissionError):
            git_tools.git_commit(str(self.repo), "Edit", paths=[self.tracked.name], confirm=True)
        self.assertEqual(self.git("diff", "--cached", "--name-only"), ".env")

    def test_rejects_other_staged_changes_and_read_only_metadata(self) -> None:
        (self.repo / "other.txt").touch()
        self.git("add", "--", "other.txt")
        self.tracked.write_text("modified", encoding="utf-8")
        with self.assertRaises(git_tools.GitCommandError):
            git_tools.git_commit(str(self.repo), "Edit", paths=[self.tracked.name], confirm=True)
        with patch("tools.git.repository.is_path_read_only", side_effect=lambda path: path == self.repo / ".git"):
            with self.assertRaises(PermissionError):
                git_tools.git_commit(str(self.repo), "Edit", all_changes=True, confirm=True)
        self.assertEqual(self.git("diff", "--cached", "--name-only"), "other.txt")

    def test_read_only_root_and_child_are_rejected(self) -> None:
        self.tracked.write_text("modified", encoding="utf-8")
        for protected in (self.repo, self.tracked):
            with patch("security.is_path_read_only", side_effect=lambda path: path == protected):
                with self.assertRaises(PermissionError):
                    git_tools.git_commit(str(self.repo), "Edit", all_changes=True, confirm=True)

    def test_identity_must_be_local_before_add(self) -> None:
        self.git("config", "--unset", "user.email")
        self.tracked.write_text("modified", encoding="utf-8")
        with self.assertRaisesRegex(git_tools.GitCommandError, "user.email"):
            git_tools.git_commit(str(self.repo), "Edit", all_changes=True, confirm=True)
        self.assertEqual(self.git("diff", "--cached", "--name-only"), "")

    def test_invalid_requests_are_rejected(self) -> None:
        for options in (
            {}, {"paths": []}, {"paths": [""]}, {"paths": ["-x"]},
            {"paths": [self.tracked.name], "all_changes": True},
        ):
            with self.subTest(options=options), self.assertRaises(ValueError):
                git_tools.git_commit(str(self.repo), "Edit", **options)
        for path in (".git/config", "../outside"):
            with self.assertRaises(PermissionError):
                git_tools.git_commit(str(self.repo), "Edit", paths=[path])
        with self.assertRaises(ValueError):
            git_tools.git_commit(str(self.repo), "   ", all_changes=True)
        self.assertEqual(git_tools._minimal_git_environment()["GIT_TERMINAL_PROMPT"], "0")


if __name__ == "__main__":
    unittest.main()
