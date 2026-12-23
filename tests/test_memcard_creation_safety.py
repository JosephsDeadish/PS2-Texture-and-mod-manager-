"""Memory-card creation never truncates an existing path."""

import errno
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from src.core import memory_card


class MemoryCardCreationSafetyTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.root = Path(self.directory.name)
        self.card = self.root / "card.ps2"

    def test_existing_card_is_preserved(self):
        self.card.write_bytes(b"existing card")
        with self.assertRaisesRegex(memory_card.MemoryCardError, "File already exists"):
            memory_card.create_memcard(str(self.card), size_mb=1)
        self.assertEqual(self.card.read_bytes(), b"existing card")

    def test_dangling_symlink_is_preserved_without_creating_target(self):
        target = self.root / "unrelated.ps2"
        try:
            self.card.symlink_to(target)
        except (OSError, NotImplementedError):
            self.skipTest("Symlinks unavailable")
        with self.assertRaisesRegex(memory_card.MemoryCardError, "File already exists"):
            memory_card.create_memcard(str(self.card), size_mb=1)
        self.assertTrue(self.card.is_symlink())
        self.assertFalse(target.exists())

    def test_exclusive_creation_refuses_file_appearing_at_open(self):
        original_open = open

        def raced_open(path, mode="r", *args, **kwargs):
            if Path(path) == self.card and mode == "xb":
                self.card.write_bytes(b"new user file")
            return original_open(path, mode, *args, **kwargs)

        with patch("src.core.memory_card.open", side_effect=raced_open):
            with self.assertRaisesRegex(memory_card.MemoryCardError, "File already exists"):
                memory_card.create_memcard(str(self.card), size_mb=1)
        self.assertEqual(self.card.read_bytes(), b"new user file")

    def test_file_sync_failure_removes_only_partial_new_card(self):
        with patch("src.core.memory_card.os.fsync", side_effect=OSError(errno.EIO, "sync failed")):
            with self.assertRaisesRegex(memory_card.MemoryCardError, "Failed to create"):
                memory_card.create_memcard(str(self.card), size_mb=1)
        self.assertFalse(self.card.exists())

    def test_cleanup_preserves_externally_replaced_path(self):
        displaced = self.root / "partial.ps2"

        def replace_then_fail(_fd):
            if os.name == "nt":
                raise OSError(errno.EIO, "sync failed")
            self.card.rename(displaced)
            self.card.write_bytes(b"external replacement")
            raise OSError(errno.EIO, "sync failed")

        if os.name == "nt":
            self.skipTest("Windows does not support renaming this open file")
        with patch("src.core.memory_card.os.fsync", side_effect=replace_then_fail):
            with self.assertRaises(memory_card.MemoryCardError):
                memory_card.create_memcard(str(self.card), size_mb=1)
        self.assertEqual(self.card.read_bytes(), b"external replacement")
        self.assertTrue(displaced.exists())

    def test_directory_sync_failure_preserves_completed_card(self):
        with patch("src.core.memory_card._sync_directory", side_effect=OSError(errno.EIO, "sync failed")):
            with self.assertRaisesRegex(memory_card.MemoryCardError, "was created.*before retrying"):
                memory_card.create_memcard(str(self.card), size_mb=1)
        self.assertEqual(self.card.stat().st_size, 1024 * 1024)
        self.assertTrue(memory_card.is_valid_memcard(str(self.card)))

    def test_successful_creation_syncs_file_before_directory(self):
        events = []
        with patch("src.core.memory_card.os.fsync", side_effect=lambda fd: events.append("file")), \
             patch("src.core.memory_card._sync_directory", side_effect=lambda path: events.append("directory")):
            memory_card.create_memcard(str(self.card), size_mb=1)
        self.assertEqual(events, ["file", "directory"])
        self.assertTrue(memory_card.is_valid_memcard(str(self.card)))


class CreatorLinkTests(unittest.TestCase):
    def test_shared_support_link_is_the_requested_creator_page(self):
        from src.core.app_info import PATREON_URL

        self.assertEqual(PATREON_URL, "https://www.patreon.com/DeadOnTheInside")
