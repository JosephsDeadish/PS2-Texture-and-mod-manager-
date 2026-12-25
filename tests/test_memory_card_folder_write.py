import hashlib
import os
from pathlib import Path
import struct
import tempfile
import unittest

from src.core.memory_card_folder import FolderMemoryCardError, inspect_folder_memory_card
from src.core.memory_card_folder_write import (
    FolderMemoryCardWriteError,
    delete_folder_save,
    folder_save_identity,
    restore_folder_save,
)


def _superblock():
    clusters = 8 * 1024
    raw = bytearray(b"\xff" * 8192)
    raw[0x16] = 0x6F
    offset = clusters // 0x100 + 9
    end = clusters - 0x10 - offset
    blocks = clusters // 8
    struct.pack_into("<HHH", raw, 0x28, 512, 2, 16)
    struct.pack_into(
        "<6I", raw, 0x30, clusters, offset, end, 2, blocks - 1, blocks - 2,
    )
    return bytes(raw)


def _directory_entry(name):
    raw = bytearray(512)
    struct.pack_into("<II", raw, 0, 0x8427, 2)
    struct.pack_into("<6BH", raw, 8, 0, 5, 4, 3, 2, 1, 2020)
    struct.pack_into("<6BH", raw, 24, 0, 10, 9, 8, 7, 6, 2021)
    encoded = name.encode("latin-1")
    raw[0x40:0x40 + len(encoded)] = encoded
    return bytes(raw)


class FolderMemoryCardWriteTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(
            dir=Path(__file__).resolve().parent,
            prefix=".folder-card-write-test-",
        )
        self.addCleanup(self.temp.cleanup)
        self.parent = Path(self.temp.name)
        self.card = self.parent / "folder-card"
        self.card.mkdir()
        (self.card / "_pcsx2_superblock").write_bytes(_superblock())
        (self.card / "_pcsx2_index").write_text(
            "$ROOT:\n  timeCreated: 1\nHOSTSAVE:\n  order: 2\n",
            encoding="utf-8",
        )
        self.save = self.card / "HOSTSAVE"
        self.save.mkdir()
        (self.save / "_pcsx2_meta_directory").write_bytes(
            _directory_entry("BESLES-TEST00001")
        )
        (self.save / "DATA.BIN").write_bytes(b"synthetic fixture payload")
        (self.save / "_pcsx2_index").write_text(
            "$ROOT:\n  timeCreated: 1\nDATA.BIN:\n  order: 4\n",
            encoding="utf-8",
        )

    def test_delete_retains_verified_raw_and_shared_backups_and_restore_is_exact(self):
        original_digest = hashlib.sha256(
            (self.save / "DATA.BIN").read_bytes()
            + (self.save / "_pcsx2_meta_directory").read_bytes()
            + (self.save / "_pcsx2_index").read_bytes()
        ).hexdigest()
        root_index_before = (self.card / "_pcsx2_index").read_bytes()
        identity = folder_save_identity(self.card, "BESLES-TEST00001")

        result = delete_folder_save(
            self.card, "BESLES-TEST00001", expected_identity=identity,
        )

        self.assertFalse(self.save.exists())
        self.assertEqual((self.card / "_pcsx2_index").read_bytes(), root_index_before)
        self.assertTrue((Path(result.raw_save_backup) / "_pcsx2_index").is_file())
        self.assertTrue(
            (Path(result.extracted_save_backup) / "DATA.BIN").is_file()
        )
        self.assertEqual(result.backup_sha256, identity.tree_sha256)
        self.assertEqual(
            inspect_folder_memory_card(self.card).saves,
            (),
        )
        self.assertIn('"status":"deleted"', Path(result.journal_path).read_text())

        restored = Path(restore_folder_save(result.recovery_directory))

        self.assertEqual(restored, self.save)
        self.assertEqual(
            hashlib.sha256(
                (restored / "DATA.BIN").read_bytes()
                + (restored / "_pcsx2_meta_directory").read_bytes()
                + (restored / "_pcsx2_index").read_bytes()
            ).hexdigest(),
            original_digest,
        )
        self.assertEqual(
            inspect_folder_memory_card(self.card).saves[0].name,
            "BESLES-TEST00001",
        )
        with self.assertRaisesRegex(FolderMemoryCardWriteError, "already restored"):
            restore_folder_save(result.recovery_directory)

    def test_stale_identity_and_occupied_restore_path_are_refused(self):
        identity = folder_save_identity(self.card, "BESLES-TEST00001")
        (self.save / "DATA.BIN").write_bytes(b"changed after confirmation")
        with self.assertRaisesRegex(FolderMemoryCardWriteError, "changed after confirmation"):
            delete_folder_save(
                self.card, "BESLES-TEST00001", expected_identity=identity,
            )
        self.assertTrue(self.save.exists())

        fresh = folder_save_identity(self.card, "BESLES-TEST00001")
        result = delete_folder_save(
            self.card, "BESLES-TEST00001", expected_identity=fresh,
        )
        occupied = self.card / "HOSTSAVE"
        occupied.mkdir()
        with self.assertRaisesRegex(FolderMemoryCardWriteError, "will not overwrite"):
            restore_folder_save(result.recovery_directory)
        self.assertTrue((Path(result.raw_save_backup) / "DATA.BIN").is_file())

    @unittest.skipUnless(hasattr(os, "symlink"), "symlinks are unavailable")
    def test_link_inside_save_is_rejected_without_moving_save(self):
        outside = self.parent / "outside.bin"
        outside.write_bytes(b"must remain untouched")
        (self.save / "LINK.BIN").symlink_to(outside)
        with self.assertRaises(FolderMemoryCardError):
            folder_save_identity(self.card, "BESLES-TEST00001")
        self.assertTrue(self.save.is_dir())
        self.assertEqual(outside.read_bytes(), b"must remain untouched")

