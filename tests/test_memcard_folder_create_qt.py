"""Exercise the actual New Card dialogs and button using offscreen Qt."""

import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PyQt6.QtCore import QTimer
from PyQt6.QtWidgets import QApplication, QFileDialog, QInputDialog, QMessageBox, QPushButton

from src.core.memory_card_backend import inspect_memory_card
from src.models.mod import AppConfig
from tests.test_memcard_psu_ui import _load_real_memcard_panel


class FolderCreationQtTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])
        cls.module = _load_real_memcard_panel(cls)

    def setUp(self):
        work = tempfile.TemporaryDirectory(dir=os.getcwd())
        self.addCleanup(work.cleanup)
        self.root = Path(work.name)
        self.panel = self.module.MemoryCardPanel(AppConfig(memcards_path=str(self.root)))
        self.addCleanup(self.panel.deleteLater)
        self.addCleanup(self.panel.close)
        self.panel.show()

    def test_create_folder_through_actual_dialogs(self):
        seen = []

        def finish():
            box = self.app.activeModalWidget()
            seen.append(box.text())
            box.accept()

        def choose_type():
            dialog = self.app.activeModalWidget()
            self.assertIsInstance(dialog, QInputDialog)
            dialog.setTextValue("Folder card (experimental, unformatted)")
            QTimer.singleShot(0, finish)
            dialog.accept()

        def enter_name():
            dialog = self.app.activeModalWidget()
            self.assertIsInstance(dialog, QInputDialog)
            dialog.setTextValue("Native.PS2")
            QTimer.singleShot(0, choose_type)
            dialog.accept()

        button = next(b for b in self.panel.findChildren(QPushButton) if "New Card" in b.text())
        with patch.object(self.module, "save_config"):
            QTimer.singleShot(0, enter_name)
            button.click()
        if sys.platform == "darwin":
            self.assertFalse((self.root / "Native.ps2").exists())
            self.assertIn("unsupported on this platform", seen[0])
            self.assertIn("memory-card image", seen[0])
            return
        self.assertEqual((self.root / "Native.ps2" / "_pcsx2_superblock").read_bytes(), b"")
        self.assertIn("Unformatted", seen[0])
        self.assertIn("format it", seen[0])
        self.assertIn("virtual capacity", seen[0])
        self.assertIn("not selected", seen[0])
        with patch.object(QFileDialog, "getExistingDirectory", return_value=str(self.root / "Native.ps2")), \
                patch.object(QMessageBox, "warning") as warning:
            self.panel._browse_folder_card()
        self.assertIn("unformatted", warning.call_args.args[2])

    def test_create_image_through_actual_dialogs(self):
        seen = []

        def finish():
            box = self.app.activeModalWidget()
            seen.append(box.text())
            box.accept()

        def choose_type():
            dialog = self.app.activeModalWidget()
            self.assertIsInstance(dialog, QInputDialog)
            QTimer.singleShot(0, finish)
            dialog.accept()

        def enter_name():
            dialog = self.app.activeModalWidget()
            dialog.setTextValue("Image")
            QTimer.singleShot(0, choose_type)
            dialog.accept()

        button = next(b for b in self.panel.findChildren(QPushButton) if "New Card" in b.text())
        with patch.object(self.module, "save_config"):
            QTimer.singleShot(0, enter_name)
            button.click()
        inspection = inspect_memory_card(self.root / "Image.ps2")
        self.assertTrue(inspection.filesystem_valid)
        self.assertEqual(inspection.physical_capacity_bytes, 8 * 1024 * 1024)
        self.assertIn("Formatted 8 MiB", seen[0])


if __name__ == "__main__":
    unittest.main()
