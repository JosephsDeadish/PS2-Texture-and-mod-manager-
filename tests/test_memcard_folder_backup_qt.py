"""Exercise the folder-card backup/restore workspace with real offscreen Qt."""

import os
from pathlib import Path
import sys
import tempfile
import threading
import time
import unittest
from unittest.mock import patch

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PyQt6.QtCore import QTimer
from PyQt6 import sip
from PyQt6.QtWidgets import QApplication, QFileDialog, QPushButton

from src.core.memory_card_folder_backup import FolderCardBackupCancelled
from src.models.mod import AppConfig
from tests.test_memcard_psu_ui import _load_real_memcard_panel
from tests.test_memory_card_folder_backup import _formatted_superblock


@unittest.skipUnless(
    sys.platform.startswith("linux") or os.name == "nt",
    "Folder-card backup is not supported on this platform.",
)
class FolderCardBackupQtTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])
        cls.module = _load_real_memcard_panel(cls)

    def setUp(self):
        work = tempfile.TemporaryDirectory(dir=os.path.dirname(__file__))
        self.addCleanup(work.cleanup)
        self.root = Path(work.name)
        self.card = self.root / "Native.ps2"
        self.card.mkdir()
        (self.card / "_pcsx2_superblock").write_bytes(_formatted_superblock())
        (self.card / "opaque-native-data").write_bytes(b"folder-card payload")
        self.panel = self.module.MemoryCardPanel(
            AppConfig(memcards_path=str(self.root))
        )
        self.addCleanup(self._delete_panel)
        self.panel._current_card = str(self.card)
        self.panel._folder_card = True
        self.panel._card_valid = True
        self.panel._card_exists = True
        self.panel._update_save_actions()
        self.panel.show()

    def _delete_panel(self):
        if not sip.isdeleted(self.panel):
            self.panel.close()
            self.panel.deleteLater()
            self.app.processEvents()

    def _button(self, object_name):
        return self.panel.findChild(QPushButton, object_name)

    def test_backup_and_restore_to_new_path_through_workspace(self):
        bundle = self.root / "native-backup"
        restored = self.root / "native-restored"
        confirmations = []
        results = []
        self.panel._workspace_confirmation = lambda title, text, details: (
            confirmations.append((title, text, details)) or True
        )
        self.panel._show_card_result = lambda title, text, **kwargs: results.append(
            (title, text, kwargs)
        )
        with patch.object(
            QFileDialog, "getSaveFileName", return_value=(str(bundle), "")
        ):
            self._button("folder_card_backup_button").click()

        self.assertEqual((bundle / "card" / "opaque-native-data").read_bytes(), b"folder-card payload")
        self.assertIn("retains any exclusive staging output", confirmations[0][1])
        platform_notice = "local NTFS" if os.name == "nt" else "Linux only"
        self.assertIn(platform_notice, confirmations[0][1])
        self.assertIn("Manifest SHA-256", confirmations[0][2])
        self.assertIn(str(bundle), results[-1][1])

        # Restore remains available even with no currently selected card.
        self.panel._current_card = ""
        self.panel._folder_card = False
        self.panel._card_valid = False
        self.panel._card_exists = False
        self.panel._update_save_actions()
        restore_button = self._button("folder_card_restore_button")
        self.assertTrue(restore_button.isEnabled())
        with patch.object(
            QFileDialog, "getExistingDirectory", return_value=str(bundle)
        ), patch.object(
            QFileDialog, "getSaveFileName", return_value=(str(restored), "")
        ):
            restore_button.click()

        self.assertEqual(
            (restored / "opaque-native-data").read_bytes(), b"folder-card payload"
        )
        self.assertIn("new card only", confirmations[-1][0].lower())
        self.assertIn("Existing files and cards are never overwritten", confirmations[-1][1])
        self.assertIn(str(restored), results[-1][1])

    def test_existing_restore_path_is_rejected_without_overwriting(self):
        from src.core.memory_card_folder_backup import (
            backup_folder_card,
            preview_folder_card_backup,
        )

        bundle = self.root / "bundle"
        backup_folder_card(
            self.card, bundle, expected_snapshot=preview_folder_card_backup(self.card)
        )
        destination = self.root / "keep-existing"
        destination.mkdir()
        (destination / "marker").write_bytes(b"keep")
        errors = []
        self.panel._workspace_confirmation = lambda *_: self.fail(
            "An existing restore target must not reach confirmation"
        )
        self.panel._show_card_result = lambda title, text, **kwargs: errors.append(text)
        with patch.object(
            QFileDialog, "getExistingDirectory", return_value=str(bundle)
        ), patch.object(
            QFileDialog, "getSaveFileName", return_value=(str(destination), "")
        ):
            self._button("folder_card_restore_button").click()
        self.assertEqual((destination / "marker").read_bytes(), b"keep")
        self.assertTrue(any("already exists" in message for message in errors))

    def test_deleting_panel_during_active_preview_cancels_and_joins_worker(self):
        entered = threading.Event()
        guard_holder = []

        def cancellable_preview(_source, *, progress=None, cancel=None):
            entered.set()
            while not cancel():
                time.sleep(0.002)
            raise FolderCardBackupCancelled(
                "Folder-card preview cancelled; no destination was selected."
            )

        def delete_owner():
            if not entered.is_set():
                QTimer.singleShot(1, delete_owner)
                return
            sip.delete(self.panel)

        with patch(
            "src.core.memory_card_folder_backup.preview_folder_card_backup",
            side_effect=cancellable_preview,
        ):
            QTimer.singleShot(1, delete_owner)
            self._button("folder_card_backup_button").click()
            guard_holder.append(self.panel._workspace_guard)

        guard = guard_holder[0]
        self.assertTrue(sip.isdeleted(self.panel))
        self.assertTrue(guard.closed)
        self.assertIsNone(guard.worker)


if __name__ == "__main__":
    unittest.main()
