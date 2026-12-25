import stat
import tempfile
import unittest
import zipfile
from pathlib import Path
from unittest.mock import patch

from tools.filesystem import archives


class ArchiveTests(unittest.TestCase):
    def setUp(self) -> None:
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name).resolve()
        self.source = self.root / "source"
        self.source.mkdir()
        self.file = self.source / "first.txt"
        self.file.write_bytes(b"first")
        self.output = self.root / "bundle.zip"
        self.destination = self.root / "out"
        self.enterContext(patch("security.get_allowed_dirs", return_value=[self.root]))
        self.enterContext(patch(
            "security.is_path_read_only",
            side_effect=lambda path: path.is_relative_to(self.root / "readonly"),
        ))

    def test_archive_skips_sensitive_files_and_git_metadata(self) -> None:
        (self.source / ".git").mkdir()
        (self.source / ".git" / "config").touch()
        (self.source / ".env").touch()
        (self.source / "nested").mkdir()
        (self.source / "nested" / "second.txt").write_bytes(b"second")
        result = archives.archive_zip([str(self.source)], str(self.output))
        self.assertEqual(result["files_added"], 2)
        self.assertEqual(result["skipped_items"], 2)
        self.assertEqual(result["uncompressed_bytes"], 11)
        self.assertEqual(result["zip_size_bytes"], self.output.stat().st_size)
        with zipfile.ZipFile(self.output) as archive:
            self.assertCountEqual(archive.namelist(), ["source/first.txt", "source/nested/second.txt"])
        with self.assertRaises(FileExistsError):
            archives.archive_zip([str(self.file)], str(self.output))
        archives.archive_zip([str(self.file)], str(self.output), overwrite=True)
        with zipfile.ZipFile(self.output) as archive:
            self.assertEqual(archive.namelist(), ["first.txt"])

    def test_preview_then_confirm_and_resolve_conflicts(self) -> None:
        archives.archive_zip([str(self.source)], str(self.output))
        preview = archives.extract_zip(str(self.output), str(self.destination))
        self.assertFalse(preview["confirmed"])
        self.assertFalse(preview["extracted"])
        self.assertEqual(preview["entry_count"], 1)
        self.assertEqual(preview["total_uncompressed_bytes"], 5)
        self.assertEqual(preview["sample_entries"], ["source/first.txt"])
        self.assertFalse(self.destination.exists())
        result = archives.extract_zip(str(self.output), str(self.destination), confirm=True)
        self.assertTrue(result["confirmed"])
        self.assertTrue(result["extracted"])
        self.assertEqual(result["files_extracted"], 1)
        file = self.destination / "source" / "first.txt"
        self.assertEqual(file.read_bytes(), b"first")
        file.write_bytes(b"existing")
        preview = archives.extract_zip(str(self.output), str(self.destination))
        self.assertEqual(preview["conflicts"], [str(file)])
        with self.assertRaises(FileExistsError):
            archives.extract_zip(str(self.output), str(self.destination), confirm=True)
        self.assertEqual(file.read_bytes(), b"existing")
        archives.extract_zip(str(self.output), str(self.destination), confirm=True, overwrite=True)
        self.assertEqual(file.read_bytes(), b"first")

    def test_rejects_unsafe_entry_names_before_writing_any_files(self) -> None:
        for name in (
            "../evil.txt", "child/../../evil.txt", r"..\evil.txt", "/absolute.txt",
            "C:/absolute.txt", "C:drive-relative.txt", r"\\host\share\file",
            "file:stream", "nul.txt", "nested/.git/config", ".GiT/config",
            "nested/.env", "credentials/data.txt",
        ):
            with self.subTest(name=name):
                with zipfile.ZipFile(self.output, "w") as archive:
                    archive.writestr("valid.txt", b"valid")
                    archive.writestr(name, b"invalid")
                for confirm in (False, True):
                    with self.assertRaises((ValueError, PermissionError)):
                        archives.extract_zip(str(self.output), str(self.destination), confirm=confirm)
                self.assertFalse(self.destination.exists())
                self.assertFalse((self.root / "evil.txt").exists())

    def test_special_file_types_are_rejected(self) -> None:
        for mode in (stat.S_IFLNK, stat.S_IFIFO, stat.S_IFCHR, stat.S_IFBLK, stat.S_IFSOCK):
            with self.subTest(mode=mode):
                info = zipfile.ZipInfo("special")
                info.create_system = 3
                info.external_attr = (mode | 0o644) << 16
                with zipfile.ZipFile(self.output, "w") as archive:
                    archive.writestr(info, b"target")
                with self.assertRaises(ValueError):
                    archives.extract_zip(str(self.output), str(self.destination), confirm=True)
                self.assertFalse(self.destination.exists())

    def test_extreme_compression_ratio_and_total_limits(self) -> None:
        with zipfile.ZipFile(self.output, "w", compression=zipfile.ZIP_DEFLATED) as archive:
            archive.writestr("compressed.txt", b"A" * 1024 * 1024)
        with self.assertRaises(ValueError):
            archives.extract_zip(str(self.output), str(self.destination), confirm=True)
        with zipfile.ZipFile(self.output, "w") as archive:
            archive.writestr("one", b"abc")
            archive.writestr("two", b"def")
        for field, limit in (("_MAX_EXTRACT", 5), ("_MAX_ENTRIES", 1)):
            with patch.object(archives, field, limit), self.assertRaises(ValueError):
                archives.extract_zip(str(self.output), str(self.destination), confirm=True)
        self.assertFalse(self.destination.exists())

    def test_creation_limits_preserve_old_archive(self) -> None:
        (self.source / "second.txt").write_bytes(b"second")
        self.output.write_bytes(b"previous")
        for field, limit in (("_MAX_FILES", 1), ("_MAX_INPUT", 10)):
            with patch.object(archives, field, limit), self.assertRaises(ValueError):
                archives.archive_zip([str(self.source)], str(self.output), overwrite=True)
            self.assertEqual(self.output.read_bytes(), b"previous")

    def test_rejects_disallowed_read_and_write_paths(self) -> None:
        outside = self.root.parent / "outside.zip"
        for source in (self.source / ".env", self.source / ".git", outside):
            with self.assertRaises(PermissionError):
                archives.archive_zip([str(source)], str(self.output))
        archives.archive_zip([str(self.source)], str(self.output))
        for target in (self.root / "readonly", self.root / ".git", self.root / "secrets", outside):
            with self.subTest(target=target):
                with self.assertRaises(PermissionError):
                    archives.archive_zip([str(self.file)], str(target / "data.zip"))
                with self.assertRaises(PermissionError):
                    archives.extract_zip(str(self.output), str(target), confirm=True)
        with self.assertRaises(PermissionError):
            archives.extract_zip(str(outside), str(self.destination))

    def test_skip_source_links_and_reject_existing_destination_links(self) -> None:
        target = self.root / "another"
        target.mkdir()
        (target / "outside.txt").touch()
        self.destination.mkdir()
        source_link = self.source / "link"
        dest_link = self.destination / "source"
        try:
            source_link.symlink_to(target, target_is_directory=True)
        except OSError:
            # Windows may restrict symlink creation. Simulate link detection
            # while retaining the actual directory walk and ZIP operations.
            source_link.mkdir()
            (source_link / "outside.txt").touch()
            dest_link.mkdir()
            self.enterContext(patch("tools.shared.safe_io.is_link", side_effect=lambda path: path == source_link))
            self.enterContext(patch("tools.filesystem.archives.is_link", side_effect=lambda path: path == dest_link))
        else:
            dest_link.symlink_to(target, target_is_directory=True)
        archives.archive_zip([str(self.source)], str(self.output))
        with zipfile.ZipFile(self.output) as archive:
            self.assertEqual(archive.namelist(), ["source/first.txt"])
        with self.assertRaises(PermissionError):
            archives.extract_zip(str(self.output), str(self.destination), confirm=True)
        self.assertFalse((dest_link / "first.txt").exists())


if __name__ == "__main__":
    unittest.main()
