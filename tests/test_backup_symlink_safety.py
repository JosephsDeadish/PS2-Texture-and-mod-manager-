"""Backups must not follow symlinks out of configured data roots."""

import tempfile
import unittest
import zipfile
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from src.core.backup_manager import create_backup


class BackupSymlinkSafetyTests(unittest.TestCase):
    def test_backup_skips_symlink_files_and_includes_regular_files(self):
        with tempfile.TemporaryDirectory() as root:
            root = Path(root)
            source = root / "textures"
            source.mkdir()
            (source / "regular.png").write_bytes(b"managed")
            outside = root / "private.txt"
            outside.write_bytes(b"private information")
            try:
                (source / "linked.txt").symlink_to(outside)
            except OSError:
                self.skipTest("symlinks are unavailable")
            config = SimpleNamespace(
                textures_path=str(source), pnach_path="", cheats_path="", cover_art_path="",
            )
            backup_dir = root / "backups"
            backup_dir.mkdir()
            with patch("src.core.backup_manager.get_backup_dir", return_value=backup_dir):
                entry = create_backup(config)
            with zipfile.ZipFile(entry.path) as archive:
                self.assertEqual(archive.namelist(), ["textures/regular.png"])
                self.assertEqual(archive.read("textures/regular.png"), b"managed")

    def test_backup_refuses_link_swapped_between_inspection_and_open(self):
        with tempfile.TemporaryDirectory() as root:
            root = Path(root)
            source = root / "textures"
            source.mkdir()
            candidate = source / "regular.txt"
            candidate.write_bytes(b"managed")
            outside = root / "private.txt"
            outside.write_bytes(b"private information")
            config = SimpleNamespace(
                textures_path=str(source), pnach_path="", cheats_path="", cover_art_path="",
            )
            backup_dir = root / "backups"
            backup_dir.mkdir()
            original_lstat = Path.lstat
            swapped = False

            def swap_after_inspection(path, *args, **kwargs):
                nonlocal swapped
                result = original_lstat(path, *args, **kwargs)
                if path == candidate and not swapped:
                    swapped = True
                    candidate.unlink()
                    candidate.symlink_to(outside)
                return result

            with patch("src.core.backup_manager.get_backup_dir", return_value=backup_dir), \
                 patch.object(Path, "lstat", swap_after_inspection):
                with self.assertRaises(OSError):
                    create_backup(config)
            backups = list(backup_dir.iterdir())
            self.assertEqual(backups, [])

    def test_backup_aborts_if_regular_source_changes_while_reading(self):
        with tempfile.TemporaryDirectory() as root:
            root = Path(root)
            source = root / "textures"
            source.mkdir()
            candidate = source / "regular.png"
            candidate.write_bytes(b"initial")
            config = SimpleNamespace(
                textures_path=str(source), pnach_path="", cheats_path="", cover_art_path="",
            )
            backup_dir = root / "backups"
            backup_dir.mkdir()
            original_copy = __import__("shutil").copyfileobj

            def mutate_source(stream, archive_member):
                original_copy(stream, archive_member)
                candidate.write_bytes(b"changed while reading")

            with patch("src.core.backup_manager.get_backup_dir", return_value=backup_dir), \
                 patch("src.core.backup_manager.shutil.copyfileobj", side_effect=mutate_source):
                with self.assertRaisesRegex(OSError, "changed while reading"):
                    create_backup(config)
            self.assertEqual(list(backup_dir.iterdir()), [])


if __name__ == "__main__":
    unittest.main()
