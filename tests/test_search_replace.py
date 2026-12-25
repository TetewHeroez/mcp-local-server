import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from tools.filesystem.search import search_replace_batch


class SearchReplaceTests(unittest.TestCase):
    def setUp(self) -> None:
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.project = self.root / "project"
        self.project.mkdir()
        self.read_only = self.project / "read_only"
        self.read_only.mkdir()
        self.enterContext(patch("security.get_allowed_dirs", return_value=[self.root]))
        self.enterContext(patch("config.get_read_only_dirs", return_value=[self.read_only]))

    def test_rejects_protected_roots_even_in_preview(self) -> None:
        for directory in (self.read_only, self.project / ".git", self.project / ".env"):
            for confirm in (False, True):
                with self.subTest(directory=directory, confirm=confirm):
                    with self.assertRaises(PermissionError):
                        search_replace_batch(str(directory), "old", "new", confirm=confirm)

    def test_literal_preview_then_apply_skips_unsafe_inputs(self) -> None:
        source = self.project / "notes.txt"
        original = b"v.1 v.1 vx1\r\nV.1\r\n"
        source.write_bytes(original)
        nested = self.project / "docs" / "notes.txt"
        nested.parent.mkdir()
        nested.write_text("v.1", encoding="utf-8")
        skipped = {
            self.project / ".git" / "config": b"v.1",
            self.project / ".env": b"v.1",
            self.project / "secret.txt": b"v.1",
            self.read_only / "notes.txt": b"v.1",
            self.project / "binary.bin": b"v.1\0",
            self.project / "invalid.txt": b"v.1\xff",
            self.project / "large.txt": b"v.1" + b" " * (2 * 1024 * 1024),
        }
        for path, data in skipped.items():
            path.parent.mkdir(exist_ok=True)
            path.write_bytes(data)

        preview = search_replace_batch(str(self.project), "v.1", r"\1")
        self.assertFalse(preview["confirmed"])
        self.assertFalse(preview["applied"])
        self.assertEqual(preview["files_matched"], 2)
        self.assertEqual(preview["total_replacements"], 3)
        self.assertGreater(preview["skipped_files"], 0)
        changes = {Path(change["path"]): change for change in preview["changes"]}
        self.assertEqual(set(changes), {source, nested})
        self.assertEqual(changes[source]["matches"], 2)
        self.assertEqual(changes[source]["before"], "v.1 v.1 vx1")
        self.assertEqual(changes[source]["after"], r"\1 \1 vx1")
        self.assertEqual(source.read_bytes(), original)
        self.assertEqual(nested.read_bytes(), b"v.1")

        result = search_replace_batch(str(self.project), "v.1", r"\1", confirm=True)
        self.assertTrue(result["confirmed"])
        self.assertTrue(result["applied"])
        self.assertEqual(result["total_replacements"], 3)
        self.assertEqual(source.read_bytes(), b"\\1 \\1 vx1\r\nV.1\r\n")
        self.assertEqual(nested.read_bytes(), b"\\1")
        for path, data in skipped.items():
            with self.subTest(path=path):
                self.assertEqual(path.read_bytes(), data)

    def test_regex_capture_groups_case_insensitive_and_glob(self) -> None:
        source = self.project / "data.md"
        other = self.project / "data.txt"
        for path in (source, other):
            path.write_text("item-22 ITEM-3", encoding="utf-8")
        result = search_replace_batch(
            str(self.project),
            r"item-(\d+)",
            r"ID:\1",
            file_glob="*.md",
            is_regex=True,
            case_sensitive=False,
            confirm=True,
        )
        self.assertEqual(result["total_replacements"], 2)
        self.assertEqual(source.read_text(encoding="utf-8"), "ID:22 ID:3")
        self.assertEqual(other.read_text(encoding="utf-8"), "item-22 ITEM-3")

    def test_validates_options_and_bounds_replacements_and_preview(self) -> None:
        for options in (
            {"pattern": ""},
            {"pattern": "(", "is_regex": True},
            {"pattern": "old", "max_files": 0},
            {"pattern": "old", "max_files": 201},
            {"pattern": "old", "confirm": "false"},
        ):
            with self.subTest(options=options), self.assertRaises(ValueError):
                search_replace_batch(str(self.project), replacement="new", **options)
        long_line = "old" + "a" * 1000
        for name in ("a.txt", "b.txt"):
            (self.project / name).write_text(long_line, encoding="utf-8")
        result = search_replace_batch(
            str(self.project), "old", "new", max_files=1, confirm=True,
        )
        self.assertTrue(result["truncated"])
        self.assertEqual(result["files_matched"], 1)
        self.assertLessEqual(len(result["changes"][0]["before"]), 200)
        self.assertLessEqual(len(result["changes"][0]["after"]), 200)
        values = [path.read_text(encoding="utf-8") for path in self.project.glob("*.txt")]
        self.assertCountEqual(values, [long_line, long_line.replace("old", "new")])

    def test_skips_links_outside_requested_tree_even_if_target_is_allowed(self) -> None:
        outside = self.root / "other.txt"
        outside.write_bytes(b"old")
        link = self.project / "link.txt"
        try:
            link.symlink_to(outside)
        except OSError:
            # Windows may require elevated rights for creating real symbolic links.
            link.write_bytes(b"old")
            self.enterContext(patch("tools.shared.safe_io.is_link", side_effect=lambda path: path == link))
        result = search_replace_batch(str(self.project), "old", "new", confirm=True)
        self.assertEqual(result["files_matched"], 0)
        self.assertEqual(link.read_bytes(), b"old")
        self.assertEqual(outside.read_bytes(), b"old")


if __name__ == "__main__":
    unittest.main()
