"""Unsafe archive links must never be extracted or followed."""

import importlib.util
import os
import tempfile
import types
import unittest
import stat
import zipfile
from pathlib import Path
from unittest.mock import MagicMock, patch

from src.core.archive import ArchiveError, _extract_7z, _extract_rar, _extract_zip


class ArchiveLinkSafetyTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.dest = self.root / "destination"
        self.dest.mkdir()

    def fake_rar(self, member):
        archive = MagicMock()
        archive.__enter__.return_value = archive
        archive.infolist.return_value = [member]
        module = types.SimpleNamespace(RarFile=lambda _: archive,
                                       BadRarFile=type("BadRarFile", (Exception,), {}),
                                       RarCannotExec=type("RarCannotExec", (Exception,), {}))
        return module, archive

    def test_rar_link_and_redirect_rejected_before_extraction(self):
        for is_link, redirect in ((True, None), (False, (4, 0, "outside"))):
            with self.subTest(is_link=is_link, redirect=redirect):
                member = MagicMock(filename="link", file_redir=redirect)
                member.filename = "link"
                member.is_symlink.return_value = is_link
                member.is_dir.return_value = False
                member.is_file.return_value = True
                module, archive = self.fake_rar(member)
                with patch.dict("sys.modules", {"rarfile": module}):
                    with self.assertRaises(ArchiveError):
                        _extract_rar(self.root / "input.rar", self.dest)
                archive.extractall.assert_not_called()

    def test_rar_regular_file_extracts_via_staging(self):
        member = MagicMock(file_redir=None)
        member.filename = "nested/file"
        member.is_symlink.return_value = False
        member.is_dir.return_value = False
        member.is_file.return_value = True
        module, archive = self.fake_rar(member)

        def extract(path):
            output = Path(path) / member.filename
            output.parent.mkdir()
            output.write_bytes(b"content")

        archive.extractall.side_effect = extract
        with patch.dict("sys.modules", {"rarfile": module}):
            self.assertEqual(_extract_rar(self.root / "input.rar", self.dest), ["nested/file"])
        self.assertEqual((self.dest / "nested/file").read_bytes(), b"content")

    @unittest.skipUnless(importlib.util.find_spec("py7zr"), "py7zr is not installed")
    def test_real_7z_symlink_rejected_before_extraction(self):
        import py7zr
        source = self.root / "source"
        source.mkdir()
        (self.root / "outside").write_bytes(b"outside")
        (source / "link").symlink_to(self.root / "outside")
        archive = self.root / "input.7z"
        with py7zr.SevenZipFile(archive, "w", dereference=False) as writer:
            writer.write(source / "link", "link")
        with self.assertRaisesRegex(ArchiveError, "link or special"):
            _extract_7z(archive, self.dest)
        self.assertEqual(list(self.dest.iterdir()), [])

    @unittest.skipUnless(importlib.util.find_spec("py7zr"), "py7zr is not installed")
    def test_real_7z_benign_file_extracts(self):
        import py7zr
        source = self.root / "file"
        source.write_bytes(b"content")
        archive = self.root / "input.7z"
        with py7zr.SevenZipFile(archive, "w") as writer:
            writer.write(source, "nested/file")
        self.assertEqual(_extract_7z(archive, self.dest), ["nested/file"])
        self.assertEqual((self.dest / "nested/file").read_bytes(), b"content")

    @unittest.skipUnless(hasattr(os, "symlink"), "symlinks not supported")
    def test_destination_symlink_is_rejected_before_publication(self):
        from src.core.archive import _publish_regular_extraction
        staging = self.root / "staging"
        (staging / "nested").mkdir(parents=True)
        (staging / "nested/file").write_bytes(b"new")
        outside = self.root / "outside"
        outside.mkdir()
        (outside / "file").write_bytes(b"original")
        (self.dest / "nested").symlink_to(outside, target_is_directory=True)
        with self.assertRaisesRegex(ArchiveError, "link"):
            _publish_regular_extraction(staging, self.dest)
        self.assertEqual((outside / "file").read_bytes(), b"original")

    @unittest.skipUnless(hasattr(os, "symlink"), "symlinks not supported")
    def test_staged_symlink_is_rejected_before_publication(self):
        from src.core.archive import _publish_regular_extraction
        staging = self.root / "staging"
        staging.mkdir()
        (staging / "link").symlink_to(self.root, target_is_directory=True)
        (staging / "safe").write_bytes(b"content")
        with self.assertRaisesRegex(ArchiveError, "non-regular"):
            _publish_regular_extraction(staging, self.dest)
        self.assertEqual(list(self.dest.iterdir()), [])

    def test_zip_symlink_member_is_rejected_before_extraction(self):
        archive = self.root / "link.zip"
        with zipfile.ZipFile(archive, "w") as zf:
            member = zipfile.ZipInfo("link")
            member.create_system = 3
            member.external_attr = (stat.S_IFLNK | 0o777) << 16
            zf.writestr(member, "../outside")
            zf.writestr("safe.txt", "safe")
        with self.assertRaisesRegex(ArchiveError, "link or special"):
            _extract_zip(archive, self.dest)
        self.assertEqual(list(self.dest.iterdir()), [])

    def test_zip_absolute_and_windows_path_forms_are_rejected(self):
        unsafe_names = (
            "/outside/file",
            r"C:\outside\file",
            r"C:outside\file",
            r"\\server\share\file",
            "../outside/file",
            r"..\outside\file",
        )
        for index, name in enumerate(unsafe_names):
            with self.subTest(name=name):
                archive = self.root / f"unsafe-{index}.zip"
                with zipfile.ZipFile(archive, "w") as zf:
                    zf.writestr(name, b"unsafe")
                    zf.writestr("safe.txt", b"safe")
                with self.assertRaisesRegex(ArchiveError, "unsafe path"):
                    _extract_zip(archive, self.dest)
                self.assertEqual(list(self.dest.iterdir()), [])

    def test_zip_publish_rejects_existing_destination_symlink(self):
        archive = self.root / "safe.zip"
        with zipfile.ZipFile(archive, "w") as zf:
            zf.writestr("nested/file", b"new")
        outside = self.root / "outside"
        outside.mkdir()
        (outside / "file").write_bytes(b"original")
        (self.dest / "nested").symlink_to(outside, target_is_directory=True)
        with self.assertRaisesRegex(ArchiveError, "Destination contains a link"):
            _extract_zip(archive, self.dest)
        self.assertEqual((outside / "file").read_bytes(), b"original")

    def test_macos_system_alias_normalisation_requires_expected_target(self):
        from src.core.archive import _normalise_macos_system_alias
        canonical = self.root / "private-var"
        canonical.mkdir()
        alias = self.root / "var"
        try:
            alias.symlink_to(canonical, target_is_directory=True)
        except (NotImplementedError, OSError) as exc:
            self.skipTest(f"symlink creation is unavailable: {exc}")
        aliased_path = alias / "folders" / "destination"

        self.assertEqual(
            _normalise_macos_system_alias(
                aliased_path,
                aliases=((alias, canonical),),
            ),
            canonical / "folders" / "destination",
        )
        self.assertEqual(
            _normalise_macos_system_alias(
                aliased_path,
                aliases=((alias, self.root / "other"),),
            ),
            aliased_path,
        )

    def test_system_alias_accepts_target_with_aliased_parent(self):
        from src.core.archive import _normalise_macos_system_alias
        real_parent = self.root / "real"
        real_parent.mkdir()
        (real_parent / "target").mkdir()
        parent_alias = self.root / "parent-alias"
        parent_alias.symlink_to(real_parent, target_is_directory=True)
        alias = self.root / "alias"
        alias.symlink_to(real_parent / "target", target_is_directory=True)
        target = parent_alias / "target"
        self.assertEqual(
            _normalise_macos_system_alias(alias / "file", aliases=((alias, target),)),
            target / "file",
        )

    @unittest.skipUnless(os.name == "posix", "POSIX directory descriptors are required")
    def test_archive_parent_swapped_to_symlink_during_publication_is_not_followed(self):
        from src.core.archive import _publish_regular_extraction
        staging = self.root / "staging"
        staging.mkdir()
        (staging / "file").write_bytes(b"new")
        outside = self.root / "outside"
        outside.mkdir()
        (outside / "file").write_bytes(b"external")
        moved = self.root / "moved-destination"
        original_copy = __import__("shutil").copyfileobj

        def swap_destination(source, target):
            original_copy(source, target)
            self.dest.rename(moved)
            self.dest.symlink_to(outside, target_is_directory=True)

        with patch("src.core.archive.shutil.copyfileobj", side_effect=swap_destination):
            with self.assertRaisesRegex(ArchiveError, "parent changed"):
                _publish_regular_extraction(staging, self.dest)
        self.assertEqual((outside / "file").read_bytes(), b"external")
        self.assertFalse((moved / "file").exists())


if __name__ == "__main__":
    unittest.main()
