import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from src.core.memory_card import MemoryCardError, create_memcard


class MemoryCardCreationSafetyTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.root = Path(self.directory.name)
        self.card = self.root / "card.ps2"

    def test_existing_card_is_not_truncated_or_removed(self):
        self.card.write_bytes(b"existing saves")
        with self.assertRaises(MemoryCardError):
            create_memcard(str(self.card), 1)
        self.assertEqual(self.card.read_bytes(), b"existing saves")

    def test_dangling_symlink_does_not_create_target(self):
        target = self.root / "missing.ps2"
        try:
            self.card.symlink_to(target)
        except OSError:
            self.skipTest("Symlinks are unavailable")
        with self.assertRaises(MemoryCardError):
            create_memcard(str(self.card), 1)
        self.assertTrue(self.card.is_symlink())
        self.assertFalse(target.exists())

    def test_racing_creator_is_preserved(self):
        original_open = open

        def racing_open(path, mode="r", *args, **kwargs):
            if Path(path) == self.card and mode == "xb":
                self.card.write_bytes(b"another creator")
            return original_open(path, mode, *args, **kwargs)

        with patch("src.core.memory_card.open", side_effect=racing_open):
            with self.assertRaises(MemoryCardError):
                create_memcard(str(self.card), 1)
        self.assertEqual(self.card.read_bytes(), b"another creator")

    def test_sync_failure_removes_only_new_image(self):
        with patch("src.core.memory_card.os.fsync", side_effect=OSError("disk full")):
            with self.assertRaisesRegex(MemoryCardError, "disk full"):
                create_memcard(str(self.card), 1)
        self.assertFalse(self.card.exists())

    def test_interruption_cleans_new_image_and_allows_retry(self):
        with patch("src.core.memory_card.os.fsync", side_effect=KeyboardInterrupt):
            with self.assertRaises(KeyboardInterrupt):
                create_memcard(str(self.card), 1)
        self.assertFalse(self.card.exists())
        create_memcard(str(self.card), 1)
        self.assertEqual(self.card.stat().st_size, 1024 * 1024)

    def test_failure_does_not_remove_concurrent_replacement(self):
        replacement = self.root / "replacement.ps2"
        replacement.write_bytes(b"newer card")

        def replace_then_fail(_fd):
            try:
                os.replace(replacement, self.card)
            except PermissionError:
                self.skipTest("Cannot replace an open file on this platform")
            raise OSError("sync failed")

        with patch("src.core.memory_card.os.fsync", side_effect=replace_then_fail):
            with self.assertRaises(MemoryCardError):
                create_memcard(str(self.card), 1)
        self.assertEqual(self.card.read_bytes(), b"newer card")

    def test_boolean_size_is_not_a_valid_capacity(self):
        with self.assertRaises(MemoryCardError):
            create_memcard(str(self.card), True)
        self.assertFalse(self.card.exists())
