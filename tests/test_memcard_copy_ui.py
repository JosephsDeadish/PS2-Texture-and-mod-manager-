"""Offscreen Qt owner tests for complete-save card copy."""

import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PyQt6.QtCore import QTimer
from PyQt6.QtWidgets import QApplication, QFileDialog, QMessageBox
from mymc_py.builder import build_card

from src.core.memory_card import create_formatted_memcard
from src.core.memory_card_backend import inspect_memory_card
from src.models.mod import AppConfig
from tests.test_memcard_psu_ui import _load_real_memcard_panel


class SaveCopyUiTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])
        cls.module = _load_real_memcard_panel(cls)

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(dir=os.getcwd())
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        patcher = patch.object(self.module, "save_config")
        patcher.start()
        self.addCleanup(patcher.stop)
        self.panel = self.module.MemoryCardPanel(AppConfig())
        self.addCleanup(self.panel.deleteLater)
        self.addCleanup(self.panel.close)
        self.results = []
        self.panel._show_card_result = lambda *args, **kwargs: self.results.append((args, kwargs))

    def test_real_copy_and_conflict_decline(self):
        save = self.root / "saves" / "BESLES-COPY00001"
        save.mkdir(parents=True)
        (save / "DATA.BIN").write_bytes(b"copy me" * 100)
        source = self.root / "source.ps2"
        destination = self.root / "destination.ps2"
        build_card(str(save.parent), str(source), size_mb=8)
        create_formatted_memcard(str(destination), 8)
        original_source = source.read_bytes()
        original_destination = destination.read_bytes()
        self.panel._current_card = str(source)
        self.panel._load_saves()
        self.panel._saves_list.setCurrentRow(0)
        self.assertTrue(self.panel._copy_filesystem_btn.isEnabled())
        self.assertTrue(self.panel._copy_btn.isEnabled())
        prompts = []

        def respond(answer):
            def callback():
                box = self.app.activeModalWidget()
                prompts.append((box.text(), box.standardButton(box.defaultButton())))
                box.done(answer)
            QTimer.singleShot(0, callback)

        with patch.object(QFileDialog, "getOpenFileName", return_value=(str(destination), "")):
            respond(QMessageBox.StandardButton.Yes)
            self.panel._copy_filesystem_btn.click()
        self.assertIn("Copy this save?", prompts[-1][0])
        self.assertEqual(prompts[-1][1], QMessageBox.StandardButton.No)
        self.assertEqual(self.results[-1][0][0], "Experimental Save Copy Finished")
        backups = list((self.root / "backups").iterdir())
        self.assertEqual(len(backups), 1)
        self.assertEqual(backups[0].read_bytes(), original_destination)
        self.assertIn(str(backups[0]), self.results[-1][0][1])
        self.assertEqual(source.read_bytes(), original_source)
        self.assertEqual([item.dir_name for item in inspect_memory_card(destination).saves],
                         ["BESLES-COPY00001"])
        copied_destination = destination.read_bytes()

        with patch.object(QFileDialog, "getOpenFileName", return_value=(str(destination), "")), \
                patch.object(self.module, "copy_single_save") as copier:
            respond(QMessageBox.StandardButton.No)
            self.panel._copy_filesystem_btn.click()
        copier.assert_not_called()
        self.assertIn("CONFLICT", prompts[-1][0])
        self.assertIn("Replace the existing save?", prompts[-1][0])
        self.assertEqual(prompts[-1][1], QMessageBox.StandardButton.No)
        self.assertEqual(destination.read_bytes(), copied_destination)
        self.assertEqual(source.read_bytes(), original_source)
        self.assertEqual(len(list((self.root / "backups").iterdir())), 1)
        self.assertEqual(list(self.root.glob(".ps2mm-save-copy-*")), [])

    def test_destination_change_after_preview_aborts(self):
        save = self.root / "saves" / "SAVE"
        save.mkdir(parents=True)
        (save / "DATA").write_bytes(b"data")
        source = self.root / "source.ps2"
        destination = self.root / "destination.ps2"
        build_card(str(save.parent), str(source), size_mb=8)
        create_formatted_memcard(str(destination), 8)
        self.panel._current_card = str(source)
        self.panel._load_saves()
        self.panel._saves_list.setCurrentRow(0)

        def mutate_and_accept():
            box = self.app.activeModalWidget()
            with destination.open("ab") as stream:
                stream.write(b"changed")
            box.done(QMessageBox.StandardButton.Yes)

        with patch.object(QFileDialog, "getOpenFileName", return_value=(str(destination), "")), \
                patch.object(self.module, "copy_single_save") as copier:
            QTimer.singleShot(0, mutate_and_accept)
            self.panel._copy_filesystem_btn.click()
        copier.assert_not_called()
        self.assertEqual(self.results[-1][0][0], "Save Copy Failed")
        self.assertIn("changed after preview", self.results[-1][0][1])
        self.assertFalse((self.root / "backups").exists())
        self.assertEqual(list(self.root.glob(".ps2mm-save-copy-*")), [])


if __name__ == "__main__":
    unittest.main()
