"""Preflight archive member collisions and declared resource requirements."""

import tempfile
import stat
import types
import unittest
import zipfile
from collections import namedtuple
from pathlib import Path
from unittest.mock import Mock, patch

from src.core.archive import ArchiveError, _extract_7z, _extract_rar, _extract_zip, extract_archive


class ArchivePreflightSafetyTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name)
        self.destination = self.root / "installed"
        self.destination.mkdir()

    def make_zip(self, name, members):
        path = self.root / name
        with zipfile.ZipFile(path, "w") as archive:
            for member, content in members:
                archive.writestr(member, content)
        return path

    def assert_existing_file_unchanged(self, relative_path, original=b"installed"):
        target = self.destination / relative_path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(original)
        return target

    def test_zip_duplicate_destination_is_rejected_before_publication(self):
        archive = self.make_zip(
            "duplicate.zip",
            [("same.bin", b"first"), ("same.bin", b"second")],
        )
        existing = self.assert_existing_file_unchanged("same.bin")

        with self.assertRaisesRegex(ArchiveError, "duplicate member destination"):
            _extract_zip(archive, self.destination)

        self.assertEqual(existing.read_bytes(), b"installed")

    def test_windows_case_insensitive_component_collisions_are_rejected(self):
        cases = (
            [("Folder/first.bin", b"1"), ("folder/second.bin", b"2")],
            [("Texture.bin", b"1"), ("texture.BIN", b"2")],
        )
        for index, members in enumerate(cases):
            with self.subTest(members=members):
                archive = self.make_zip(f"case-{index}.zip", members)
                with self.assertRaisesRegex(ArchiveError, "case-insensitive path collision"):
                    _extract_zip(archive, self.destination)
                self.assertEqual(list(self.destination.iterdir()), [])

    def test_file_directory_prefix_conflict_is_rejected_before_publication(self):
        archive = self.make_zip(
            "prefix.zip",
            [("folder/child.bin", b"child"), ("folder", b"file")],
        )

        with self.assertRaisesRegex(ArchiveError, "file/directory path conflict"):
            _extract_zip(archive, self.destination)

        self.assertEqual(list(self.destination.iterdir()), [])

    def test_explicit_relative_root_directory_entries_are_ignored(self):
        for index, name in enumerate((".", "./")):
            with self.subTest(name=name):
                archive_path = self.root / f"root-directory-{index}.zip"
                with zipfile.ZipFile(archive_path, "w") as archive:
                    if name == ".":
                        root = zipfile.ZipInfo(name)
                        root.create_system = 3
                        root.external_attr = (stat.S_IFDIR | 0o755) << 16
                        archive.writestr(root, b"")
                    else:
                        archive.writestr(name, b"")
                    archive.writestr("safe.bin", b"data")

                self.assertEqual(_extract_zip(archive_path, self.destination), ["safe.bin"])
                self.assertEqual((self.destination / "safe.bin").read_bytes(), b"data")
                (self.destination / "safe.bin").unlink()

    def test_root_file_and_absolute_root_directory_are_not_ignored(self):
        root_file = self.root / "root-file.zip"
        with zipfile.ZipFile(root_file, "w") as archive:
            root = zipfile.ZipInfo(".")
            root.create_system = 3
            root.external_attr = (stat.S_IFREG | 0o644) << 16
            archive.writestr(root, b"root file")
        with self.assertRaisesRegex(ArchiveError, "unsafe Windows path component"):
            _extract_zip(root_file, self.destination)

        absolute_directory = self.make_zip("absolute-root.zip", [("/", b"")])
        with self.assertRaisesRegex(ArchiveError, "unsafe path"):
            _extract_zip(absolute_directory, self.destination)
        self.assertEqual(list(self.destination.iterdir()), [])

    def test_windows_unsafe_archive_components_are_rejected_without_normalizing(self):
        unsafe_names = (
            "file:stream.bin",
            "NUL",
            "CON.txt",
            "COM1.log",
            "LPT9.data",
            "trailing.",
            "trailing ",
            "control\x01.bin",
        )
        for index, name in enumerate(unsafe_names):
            with self.subTest(name=name):
                archive = self.make_zip(f"windows-name-{index}.zip", [(name, b"data")])
                with self.assertRaisesRegex(ArchiveError, "unsafe Windows path component"):
                    _extract_zip(archive, self.destination)
                self.assertEqual(list(self.destination.iterdir()), [])

    def test_rar_and_7z_duplicate_destinations_are_rejected_before_extraction(self):
        class FakeRarMember:
            file_redir = None
            file_size = 1

            def __init__(self, filename):
                self.filename = filename

            def is_symlink(self):
                return False

            def is_file(self):
                return True

            def is_dir(self):
                return False

        rar_archive = Mock()
        rar_archive.__enter__ = Mock(return_value=rar_archive)
        rar_archive.__exit__ = Mock(return_value=False)
        rar_archive.infolist.return_value = [
            FakeRarMember("same.bin"),
            FakeRarMember("same.bin"),
        ]
        rar_module = types.SimpleNamespace(
            RarFile=Mock(return_value=rar_archive),
            BadRarFile=type("BadRarFile", (Exception,), {}),
            RarCannotExec=type("RarCannotExec", (Exception,), {}),
        )
        rar_path = self.root / "duplicate.rar"
        rar_path.write_bytes(b"fake")
        with patch.dict("sys.modules", {"rarfile": rar_module}):
            with self.assertRaisesRegex(ArchiveError, "duplicate member destination"):
                _extract_rar(rar_path, self.destination)
        rar_archive.extractall.assert_not_called()

        seven_zip_archive = Mock()
        seven_zip_archive.__enter__ = Mock(return_value=seven_zip_archive)
        seven_zip_archive.__exit__ = Mock(return_value=False)
        seven_zip_archive.files = [
            types.SimpleNamespace(
                filename="same.bin",
                is_symlink=False,
                is_junction=False,
                is_socket=False,
                st_fmt=None,
                is_directory=False,
                uncompressed=1,
            ),
            types.SimpleNamespace(
                filename="same.bin",
                is_symlink=False,
                is_junction=False,
                is_socket=False,
                st_fmt=None,
                is_directory=False,
                uncompressed=1,
            ),
        ]
        py7zr_module = types.SimpleNamespace(SevenZipFile=Mock(return_value=seven_zip_archive))
        seven_zip_path = self.root / "duplicate.7z"
        seven_zip_path.write_bytes(b"fake")
        with patch.dict("sys.modules", {"py7zr": py7zr_module}):
            with self.assertRaisesRegex(ArchiveError, "duplicate member destination"):
                _extract_7z(seven_zip_path, self.destination)
        seven_zip_archive.extractall.assert_not_called()

    def test_named_multipart_collision_is_rejected_before_any_part_extracts(self):
        first = self.make_zip("Pack_Part1.zip", [("shared.bin", b"first")])
        self.make_zip("Pack_Part2.zip", [("shared.bin", b"second")])
        existing = self.assert_existing_file_unchanged("shared.bin")

        with self.assertRaisesRegex(ArchiveError, "duplicate member destination"):
            extract_archive(str(first), str(self.destination))

        self.assertEqual(existing.read_bytes(), b"installed")

    def test_duplicate_numbered_multipart_siblings_have_actionable_error(self):
        first = self.make_zip("Set_Part1.zip", [("first.bin", b"1")])
        self.make_zip("Set_Part01.zip", [("other.bin", b"2")])
        existing = self.assert_existing_file_unchanged("first.bin")

        with self.assertRaisesRegex(ArchiveError, r"Duplicate multipart part number.*part 1"):
            extract_archive(str(first), str(self.destination))

        self.assertEqual(existing.read_bytes(), b"installed")

    def test_declared_uncompressed_size_cap_is_enforced(self):
        archive = self.make_zip("large.zip", [("large.bin", b"12345678")])
        existing = self.assert_existing_file_unchanged("large.bin")

        with patch("src.core.archive._MAX_UNCOMPRESSED_SIZE", 4):
            with self.assertRaisesRegex(ArchiveError, "declares too much extracted data"):
                _extract_zip(archive, self.destination)

        self.assertEqual(existing.read_bytes(), b"installed")

    def test_insufficient_disk_space_is_reported_before_publication(self):
        archive = self.make_zip("full.zip", [("large.bin", b"12345678")])
        existing = self.assert_existing_file_unchanged("large.bin")
        usage = namedtuple("DiskUsage", "total used free")(100, 100, 0)

        with patch("src.core.archive.shutil.disk_usage", return_value=usage):
            with self.assertRaisesRegex(ArchiveError, "Insufficient disk space"):
                _extract_zip(archive, self.destination)

        self.assertEqual(existing.read_bytes(), b"installed")

    def test_same_filesystem_budget_includes_staging_and_publication_peak(self):
        archive = self.make_zip("peak.zip", [("large.bin", b"12345678")])
        existing = self.assert_existing_file_unchanged("large.bin")
        usage = namedtuple("DiskUsage", "total used free")(100, 88, 12)

        with patch("src.core.archive._nearest_existing_path", return_value=self.root), patch(
            "src.core.archive.shutil.disk_usage", return_value=usage
        ):
            with self.assertRaisesRegex(ArchiveError, "16 bytes for staging and publication"):
                _extract_zip(archive, self.destination)

        self.assertEqual(existing.read_bytes(), b"installed")


if __name__ == "__main__":
    unittest.main()
