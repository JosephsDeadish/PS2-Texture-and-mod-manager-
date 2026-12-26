"""Memory-card creation never truncates an existing path."""

import errno
import os
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from src.core import memory_card
from src.core.memory_card import (
    MemoryCardError,
    create_formatted_memcard,
    create_memcard,
)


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

    def test_existing_dangling_link_is_rejected_before_a_following_open(self):
        target = self.root / "missing.ps2"
        try:
            self.card.symlink_to(target)
        except (OSError, NotImplementedError):
            self.skipTest("Symlinks unavailable")
        original_open = open

        def following_open(path, mode="r", *args, **kwargs):
            if Path(path) == self.card and mode == "xb":
                return original_open(target, mode, *args, **kwargs)
            return original_open(path, mode, *args, **kwargs)

        with patch("src.core.memory_card.open", side_effect=following_open) as opened:
            with self.assertRaisesRegex(memory_card.MemoryCardError, "File already exists"):
                memory_card.create_memcard(str(self.card), size_mb=1)

        opened.assert_not_called()
        self.assertTrue(self.card.is_symlink())
        self.assertFalse(target.exists())

    def test_link_substituted_at_open_is_rejected_before_writing(self):
        target = self.root / "racing-target.ps2"
        probe = self.root / "symlink-probe"
        try:
            probe.symlink_to(target)
            probe.unlink()
        except (OSError, NotImplementedError):
            self.skipTest("Symlinks unavailable")
        original_open = open

        def following_open(path, mode="r", *args, **kwargs):
            if Path(path) == self.card and mode == "xb":
                self.card.symlink_to(target)
                return original_open(target, mode, *args, **kwargs)
            return original_open(path, mode, *args, **kwargs)

        with patch("src.core.memory_card.open", side_effect=following_open):
            with self.assertRaisesRegex(memory_card.MemoryCardError, "path changed"):
                memory_card.create_memcard(str(self.card), size_mb=1)

        self.assertTrue(self.card.is_symlink())
        self.assertEqual(target.read_bytes(), b"")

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


class MemoryCardCreationConcurrentSafetyTests(unittest.TestCase):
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


class CreatorLinkTests(unittest.TestCase):
    def test_shared_support_link_is_the_requested_creator_page(self):
        from src.core.app_info import PATREON_URL

        self.assertEqual(PATREON_URL, "https://www.patreon.com/DeadOnTheInside")


class FormattedMemoryCardCreationTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.root = Path(self.directory.name)

    def test_creates_exclusive_ecc_formatted_and_validated_card(self):
        from src.core.memory_card_backend import inspect_memory_card

        card = self.root / "formatted.ps2"
        result = create_formatted_memcard(str(card), 8)

        inspection = inspect_memory_card(result)
        self.assertTrue(inspection.filesystem_valid)
        self.assertEqual(inspection.physical_capacity_bytes, 8 * 1024 * 1024)
        self.assertEqual(inspection.format_name, "PS2 raw image (512-byte pages + ECC spare)")
        self.assertEqual(inspection.saves, ())

    def test_refuses_unverified_sizes_and_preserves_existing_output(self):
        card = self.root / "formatted.ps2"
        with self.assertRaisesRegex(MemoryCardError, "8, 16, 32, or 64"):
            create_formatted_memcard(str(card), 12)
        self.assertFalse(card.exists())

        card.write_bytes(b"keep")
        with self.assertRaisesRegex(MemoryCardError, "File already exists"):
            create_formatted_memcard(str(card), 8)
        self.assertEqual(card.read_bytes(), b"keep")


class MemoryCardFilenameTests(unittest.TestCase):
    def setUp(self):
        import sys
        from tests.test_core import TestMemoryCardPanelStatePersistence

        modules = patch.dict(sys.modules)
        modules.start()
        self.addCleanup(modules.stop)
        sys.modules.pop("src.ui.memcard_panel", None)
        self.module = TestMemoryCardPanelStatePersistence()._import_memcard_panel()

    def test_ui_rejects_paths_and_reserved_windows_filenames(self):
        from src.models.mod import AppConfig

        memcard_panel = self.module
        panel = SimpleNamespace(config=AppConfig(memcards_path="/cards"))
        for name in (
            "../escape", "/absolute", r"..\escape", r"C:\card",
            "card.", "CON", "lpt1.ps2", "NUL.extra", "tab\tname", "a:b",
        ):
            with self.subTest(name=name), \
                 patch.object(memcard_panel.QInputDialog, "getText", return_value=(name, True), create=True), \
                 patch.object(memcard_panel.QMessageBox, "warning", create=True) as warning, \
                 patch.object(memcard_panel, "create_formatted_memcard") as create:
                memcard_panel.MemoryCardPanel._create_card(panel)
            create.assert_not_called()
            warning.assert_called_once()

    def test_ui_keeps_existing_uppercase_extension_and_selected_directory(self):
        from src.models.mod import AppConfig

        memcard_panel = self.module
        panel = SimpleNamespace(
            config=AppConfig(memcards_path="/cards"),
            emit_status=MagicMock(), _select_card_path=MagicMock(),
        )
        with patch.object(memcard_panel.QInputDialog, "getText", return_value=("Card.PS2", True), create=True), \
             patch.object(memcard_panel.QInputDialog, "getItem", return_value=("8 MiB (most compatible)", True), create=True), \
             patch.object(memcard_panel.QMessageBox, "information", create=True), \
             patch.object(memcard_panel, "create_formatted_memcard", return_value="/cards/Card.PS2") as create:
            memcard_panel.MemoryCardPanel._create_card(panel)
        create.assert_called_once_with(str(Path("/cards") / "Card.PS2"), size_mb=8)
