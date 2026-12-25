import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from security import reject_sensitive_descendants, resolve_safe_path
from tools.git import repository as git_tools


class GitToolsTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temporary_directory = tempfile.TemporaryDirectory()
        self.root = Path(self.temporary_directory.name).resolve()
        self.repo = self.root / "repository"
        self.repo.mkdir()
        subprocess.run(
            ["git", "-c", "core.hooksPath=nul", "init", "-q", str(self.repo)],
            check=True,
            shell=False,
            env=git_tools._minimal_git_environment(),
        )
        self._run_git(["config", "user.name", "Test User"])
        self._run_git(["config", "user.email", "test@example.invalid"])
        self._run_git(["config", "core.autocrlf", "false"])
        (self.repo / "tracked.txt").write_text("initial\n", encoding="utf-8")
        (self.repo / ".env").write_text("sensitive\n", encoding="utf-8")
        self._run_git(["add", "--", "tracked.txt", ".env"])
        self._run_git(["commit", "-qm", "Initial commit"])
        self.patches = [
            patch("tools.git.repository.get_allowed_dirs", return_value=[self.root]),
            patch("tools.git.repository.is_path_read_only", return_value=False),
            patch("tools.git.repository.resolve_safe_path", side_effect=self._resolve_allowed),
            patch("security.get_allowed_dirs", return_value=[self.root]),
            patch("security.is_path_read_only", return_value=False),
        ]
        for context in self.patches:
            context.start()
            self.addCleanup(context.stop)

    def tearDown(self) -> None:
        self.temporary_directory.cleanup()

    def _resolve_allowed(self, path: str, require_writable: bool = False) -> Path:
        resolved = Path(path).expanduser().resolve()
        if not resolved.is_relative_to(self.root):
            raise PermissionError("outside test root")
        return resolved

    def _run_git(self, arguments: list[str]) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            [
                "git",
                "-c",
                "core.fsmonitor=false",
                "-c",
                "core.pager=cat",
                "-c",
                "core.hooksPath=nul",
                "-C",
                str(self.repo),
                *arguments,
            ],
            check=True,
            shell=False,
            env=git_tools._minimal_git_environment(),
            capture_output=True,
            text=True,
        )

    def test_status_separates_changes_and_hides_sensitive_paths(self) -> None:
        (self.repo / "tracked.txt").write_text("staged\n", encoding="utf-8")
        self._run_git(["add", "--", "tracked.txt"])
        (self.repo / "tracked.txt").write_text("unstaged\n", encoding="utf-8")
        (self.repo / "new.txt").write_text("new\n", encoding="utf-8")
        (self.repo / ".env").write_text("changed secret\n", encoding="utf-8")

        result = git_tools.git_status(str(self.repo))

        self.assertTrue(result["branch"])
        self.assertEqual(result["counts"], {
            "staged": 1,
            "unstaged": 1,
            "untracked": 1,
        })
        self.assertEqual(result["staged"][0]["path"], "tracked.txt")
        self.assertEqual(result["unstaged"][0]["path"], "tracked.txt")
        self.assertEqual(result["untracked"][0]["path"], "new.txt")
        self.assertNotIn(".env", str(result))

    def test_status_caps_total_items(self) -> None:
        for name in ("one.txt", "two.txt", "three.txt"):
            (self.repo / name).write_text(name, encoding="utf-8")

        result = git_tools.git_status(str(self.repo), max_items=1)

        self.assertEqual(sum(len(result[key]) for key in ("staged", "unstaged", "untracked")), 1)
        self.assertEqual(result["counts"]["untracked"], 3)
        self.assertTrue(result["truncated"])

    def test_diff_is_bounded_and_excludes_sensitive_file_contents(self) -> None:
        (self.repo / "tracked.txt").write_text("a" * 1000, encoding="utf-8")
        (self.repo / ".env").write_text("secret value\n", encoding="utf-8")

        result = git_tools.git_diff(str(self.repo), max_chars=64)

        self.assertTrue(result["truncated"])
        self.assertLessEqual(len(result["diff"]), 64)
        self.assertIn("[diff truncated]", result["diff"])
        self.assertNotIn("secret value", result["diff"])

    def test_diff_accepts_verified_ref_before_literal_paths(self) -> None:
        base_ref = self._run_git(["rev-parse", "HEAD"]).stdout.strip()
        (self.repo / "tracked.txt").write_text("changed\n", encoding="utf-8")

        result = git_tools.git_diff(
            str(self.repo),
            path="tracked.txt",
            ref=base_ref,
        )

        self.assertIn("+changed", result["diff"])

    def test_log_returns_structured_commits_and_safe_stats(self) -> None:
        (self.repo / "tracked.txt").write_text("updated\n", encoding="utf-8")
        (self.repo / ".env").write_text("secret changed\n", encoding="utf-8")
        self._run_git(["add", "--", "tracked.txt", ".env"])
        self._run_git(["commit", "-qm", "Update tracked file"])

        result = git_tools.git_log(str(self.repo), include_stat=True)

        self.assertEqual(result["count"], 2)
        self.assertEqual(len(result["commits"][0]["hash"]), 12)
        self.assertIn("T", result["commits"][0]["date"])
        self.assertEqual(result["commits"][0]["files_changed"], 1)
        self.assertNotIn(".env", str(result))

    def test_restore_is_dry_run_until_confirmed(self) -> None:
        (self.repo / "tracked.txt").write_text("modified\n", encoding="utf-8")

        preview = git_tools.git_restore(
            str(self.repo),
            ["tracked.txt"],
        )

        self.assertFalse(preview["restored"])
        self.assertEqual(preview["paths"], ["tracked.txt"])
        self.assertEqual((self.repo / "tracked.txt").read_text(encoding="utf-8"), "modified\n")

        result = git_tools.git_restore(
            str(self.repo),
            ["tracked.txt"],
            confirm=True,
        )

        self.assertTrue(result["restored"])
        self.assertEqual((self.repo / "tracked.txt").read_text(encoding="utf-8"), "initial\n")

    def test_restore_rejects_read_only_repository(self) -> None:
        (self.repo / "tracked.txt").write_text("modified\n", encoding="utf-8")
        with patch("tools.git.repository.is_path_read_only", return_value=True):
            with self.assertRaises(PermissionError):
                git_tools.git_restore(str(self.repo), ["tracked.txt"])

    def test_rejects_git_metadata_and_option_like_paths(self) -> None:
        with self.assertRaises(PermissionError):
            git_tools._validate_repo(str(self.repo / ".git"))
        with self.assertRaises(PermissionError):
            resolve_safe_path(
                str(self.repo / ".git" / "config"),
                require_writable=True,
            )
        with self.assertRaises(ValueError):
            git_tools._validate_repo_path("-config", self.repo)
        with self.assertRaises(PermissionError):
            reject_sensitive_descendants(self.repo)

    def test_git_environment_uses_windows_null_device(self) -> None:
        with patch("tools.git.repository.os.name", "nt"):
            self.assertEqual(git_tools._null_device(), "nul")

    def test_git_environment_does_not_inherit_server_variables(self) -> None:
        with patch.dict("os.environ", {"SERVER_SECRET": "not-forwarded"}):
            environment = git_tools._minimal_git_environment()

        self.assertNotIn("SERVER_SECRET", environment)
        self.assertEqual(environment["GIT_CONFIG_NOSYSTEM"], "1")
        self.assertEqual(environment["GIT_CONFIG_GLOBAL"], git_tools._null_device())


if __name__ == "__main__":
    unittest.main()
