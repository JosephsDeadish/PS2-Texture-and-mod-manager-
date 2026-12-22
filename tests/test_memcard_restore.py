"""Whole-card restore safety checks."""

import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from src.core.memory_card import MC_SUPERBLOCK_MAGIC, MemoryCardError, restore_memcard


class MemoryCardRestoreTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.source = self.root / "backup.ps2"
        self.destination = self.root / "card.ps2"
        self.old = MC_SUPERBLOCK_MAGIC + b"A" * (512 - len(MC_SUPERBLOCK_MAGIC))
        self.new = MC_SUPERBLOCK_MAGIC + b"B" * (512 - len(MC_SUPERBLOCK_MAGIC))
        self.destination.write_bytes(self.old)
        self.source.write_bytes(self.new)

    def restore(self):
        return restore_memcard(str(self.source), str(self.destination))

    def test_restores_image_and_preserves_original_in_backup(self):
        recovery = Path(self.restore())
        self.assertEqual(self.destination.read_bytes(), self.new)
        self.assertEqual(recovery.read_bytes(), self.old)
        self.assertEqual(self.source.read_bytes(), self.new)

    def test_rejects_bad_header_size_and_aliases_without_writing(self):
        for data in (b"not a card", self.new + b"x"):
            with self.subTest(data=data[:30]):
                self.source.write_bytes(data)
                with self.assertRaises(MemoryCardError):
                    self.restore()
                self.assertEqual(self.destination.read_bytes(), self.old)
                self.assertFalse((self.root / "backups").exists())
        self.source.unlink()
        self.source.hardlink_to(self.destination)
        with self.assertRaises(MemoryCardError):
            self.restore()
        self.assertEqual(self.destination.read_bytes(), self.old)

    def test_backup_failure_prevents_replacement(self):
        with patch("src.core.memory_card.backup_memcard", side_effect=MemoryCardError("disk full")):
            with self.assertRaisesRegex(MemoryCardError, "disk full"):
                self.restore()
        self.assertEqual(self.destination.read_bytes(), self.old)

    def test_bad_recovery_copy_aborts_before_replacement(self):
        recovery = self.root / "bad-recovery.ps2"
        for data in (self.old[:-1], self.old[:-1] + b"Z"):
            with self.subTest(length=len(data)):
                recovery.write_bytes(data)
                with patch("src.core.memory_card.backup_memcard", return_value=str(recovery)), \
                     patch("src.core.memory_card.os.replace") as replace:
                    with self.assertRaisesRegex(MemoryCardError, "backup verification failed") as error:
                        self.restore()
                self.assertIn(str(recovery), str(error.exception))
                self.assertIn("Unverified pre-restore backup", str(error.exception))
                replace.assert_not_called()
                self.assertEqual(self.destination.read_bytes(), self.old)

    def test_comparison_checks_beyond_first_chunk(self):
        recovery = self.root / "bad-recovery.ps2"
        self.old += b"A" * (1024 * 1024)
        self.new += b"B" * (1024 * 1024)
        self.destination.write_bytes(self.old)
        self.source.write_bytes(self.new)
        recovery.write_bytes(self.old[:-1] + b"Z")
        with patch("src.core.memory_card.backup_memcard", return_value=str(recovery)):
            with self.assertRaisesRegex(MemoryCardError, "backup verification failed"):
                self.restore()
        self.assertEqual(self.destination.read_bytes(), self.old)

    def test_corrupted_staged_image_aborts_before_replacement(self):
        from src.core import memory_card

        original_copy = memory_card.shutil.copyfileobj

        def corrupt_staging(source, destination, *args, **kwargs):
            original_copy(source, destination, *args, **kwargs)
            if Path(destination.name).parent == self.root:
                destination.seek(-1, 2)
                destination.write(b"Z")

        with patch("src.core.memory_card.shutil.copyfileobj", side_effect=corrupt_staging), \
             patch("src.core.memory_card.os.replace") as replace:
            with self.assertRaisesRegex(MemoryCardError, "Staged card image verification failed"):
                self.restore()
        replace.assert_not_called()
        self.assertEqual(self.destination.read_bytes(), self.old)
        recovery, = (self.root / "backups").iterdir()
        self.assertEqual(recovery.read_bytes(), self.old)

    def test_metadata_copy_failure_preserves_card(self):
        from src.core import memory_card

        original_copystat = memory_card.shutil.copystat

        def fail_staged_metadata(source, destination, *args, **kwargs):
            if Path(destination).parent == self.root:
                raise OSError("metadata write failed")
            return original_copystat(source, destination, *args, **kwargs)

        with patch("src.core.memory_card.shutil.copystat", side_effect=fail_staged_metadata):
            with self.assertRaisesRegex(MemoryCardError, "Pre-restore backup:"):
                self.restore()
        self.assertEqual(self.destination.read_bytes(), self.old)
        recovery, = (self.root / "backups").iterdir()
        self.assertEqual(recovery.read_bytes(), self.old)
        self.assertEqual({p.name for p in self.root.iterdir()}, {"backup.ps2", "card.ps2", "backups"})

    def test_staging_failure_preserves_card_and_reports_backup(self):
        with patch("src.core.memory_card.os.fsync", side_effect=OSError("disk full")):
            with self.assertRaisesRegex(MemoryCardError, "Pre-restore backup:"):
                self.restore()
        self.assertEqual(self.destination.read_bytes(), self.old)
        recovery, = (self.root / "backups").iterdir()
        self.assertEqual(recovery.read_bytes(), self.old)
        self.assertEqual({p.name for p in self.root.iterdir()}, {"backup.ps2", "card.ps2", "backups"})

    def test_failed_replace_preserves_original_and_reports_backup(self):
        with patch("src.core.memory_card.os.replace", side_effect=OSError("disk full")):
            with self.assertRaises(MemoryCardError) as error:
                self.restore()
        self.assertIn("Pre-restore backup:", str(error.exception))
        self.assertEqual(self.destination.read_bytes(), self.old)
        recovery, = (self.root / "backups").iterdir()
        self.assertEqual(recovery.read_bytes(), self.old)
        self.assertEqual({p.name for p in self.root.iterdir()}, {"backup.ps2", "card.ps2", "backups"})

    def test_changed_destination_is_not_overwritten(self):
        from src.core import memory_card

        original_backup = memory_card.backup_memcard

        def mutate_after_backup(*args):
            recovery = original_backup(*args)
            self.destination.write_bytes(self.new)
            return recovery

        with patch.object(memory_card, "backup_memcard", side_effect=mutate_after_backup):
            with self.assertRaisesRegex(MemoryCardError, "changed during restore"):
                self.restore()
        self.assertEqual(self.destination.read_bytes(), self.new)

    def test_ui_cancel_and_confirmation(self):
        from tests.test_core import TestMemoryCardPanelStatePersistence

        fixture = TestMemoryCardPanelStatePersistence()
        module = fixture._import_memcard_panel()
        panel = fixture._make_panel(module)
        panel._current_card = str(self.destination)
        panel._card_valid = True
        panel._show_card_result = MagicMock()
        panel._load_saves = MagicMock()
        panel.emit_status = MagicMock()
        for answer in (2, 1):
            dialog = MagicMock()
            dialog.exec.return_value = answer
            message_box = MagicMock(return_value=dialog)
            message_box.StandardButton = SimpleNamespace(Yes=1, No=2)
            message_box.Icon = SimpleNamespace(Warning=1)
            with patch.object(module, "QFileDialog") as picker, \
                 patch.object(module, "QMessageBox", message_box), \
                 patch.object(module, "restore_memcard", return_value="/recovery.ps2") as restore:
                picker.getOpenFileName.return_value = (str(self.source), "")
                panel._restore_card()
            dialog.setDefaultButton.assert_called_once_with(2)
            if answer == 2:
                restore.assert_not_called()
            else:
                restore.assert_called_once_with(str(self.source), str(self.destination))
                self.assertIn("/recovery.ps2", panel._show_card_result.call_args.args[1])
            self.assertFalse(panel._write_busy)

    def test_ui_refuses_changed_backup_after_confirmation(self):
        from tests.test_core import TestMemoryCardPanelStatePersistence

        fixture = TestMemoryCardPanelStatePersistence()
        module = fixture._import_memcard_panel()
        panel = fixture._make_panel(module)
        panel._current_card = str(self.destination)
        panel._card_valid = True
        panel._show_card_result = MagicMock()
        panel._load_saves = MagicMock()
        panel.emit_status = MagicMock()
        dialog = MagicMock()

        def change_backup():
            self.source.write_bytes(self.old)
            return 1

        dialog.exec.side_effect = change_backup
        message_box = MagicMock(return_value=dialog)
        message_box.StandardButton = SimpleNamespace(Yes=1, No=2)
        message_box.Icon = SimpleNamespace(Warning=1)
        with patch.object(module, "QFileDialog") as picker, \
             patch.object(module, "QMessageBox", message_box), \
             patch.object(module, "restore_memcard") as restore:
            picker.getOpenFileName.return_value = (str(self.source), "")
            panel._restore_card()
        restore.assert_not_called()
        self.assertIn("changed", panel._show_card_result.call_args.args[1])
        self.assertEqual(self.destination.read_bytes(), self.old)


if __name__ == "__main__":
    unittest.main()
