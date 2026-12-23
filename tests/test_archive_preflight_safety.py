"""Preflight archive member collisions and declared resource requirements."""

import tempfile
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


if __name__ == "__main__":
    unittest.main()
