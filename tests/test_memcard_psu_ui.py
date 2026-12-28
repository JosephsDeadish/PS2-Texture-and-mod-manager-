"""Offscreen Qt owner tests for experimental PSU actions."""

import os
import importlib
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PyQt6.QtCore import QTimer
from PyQt6.QtWidgets import QApplication, QFileDialog, QMessageBox
from mymc_py.builder import build_card

from src.core.memory_card import create_formatted_memcard
from src.core.memory_card_backend import inspect_memory_card
from src.models.mod import AppConfig


def _load_real_memcard_panel(test_class):
    """Keep the real panel out of other tests' stub-based import contexts."""
    import src.ui

    missing = object()
    previous_module = sys.modules.pop("src.ui.memcard_panel", missing)
    previous_attribute = getattr(src.ui, "memcard_panel", missing)

    def restore():
        sys.modules.pop("src.ui.memcard_panel", None)
        if previous_module is not missing:
            sys.modules["src.ui.memcard_panel"] = previous_module
        if previous_attribute is missing:
            if hasattr(src.ui, "memcard_panel"):
                delattr(src.ui, "memcard_panel")
        else:
            src.ui.memcard_panel = previous_attribute

    test_class.addClassCleanup(restore)
    return importlib.import_module("src.ui.memcard_panel")


class PsuUiTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])
        cls.module = _load_real_memcard_panel(cls)

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(dir=os.getcwd())
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.config_patch = patch.object(self.module, "save_config")
        self.config_patch.start()
        self.addCleanup(self.config_patch.stop)
        self.panel = self.module.MemoryCardPanel(AppConfig())
        self.addCleanup(self.panel.deleteLater)
        self.addCleanup(self.panel.close)
        self.results = []
        self.panel._show_card_result = lambda *args, **kwargs: self.results.append((args, kwargs))

    def test_real_export_import_and_conflict_decline(self):
        saves = self.root / "saves" / "BESLES-TEST00001"
        saves.mkdir(parents=True)
        (saves / "SAVEDATA.BIN").write_bytes(b"save data" * 100)
        source_card = self.root / "source.ps2"
        destination_card = self.root / "destination.ps2"
        build_card(str(saves.parent), str(source_card), size_mb=8)
        create_formatted_memcard(str(destination_card), 8)
        self.panel._current_card = str(source_card)
        self.panel._load_saves()
        self.panel._saves_list.setCurrentRow(0)
        self.assertTrue(self.panel._export_psu_btn.isEnabled())
        with patch.object(QFileDialog, "getExistingDirectory", return_value=str(self.root)), \
                patch.object(QMessageBox, "information"):
            self.panel._export_psu_btn.click()
        package = self.root / "BESLES-TEST00001.psu"
        self.assertTrue(package.is_file())
        before = package.read_bytes()
        with patch.object(QFileDialog, "getExistingDirectory", return_value=str(self.root)), \
                patch.object(QMessageBox, "warning") as warning:
            self.panel._export_psu_btn.click()
        warning.assert_called_once()
        self.assertEqual(package.read_bytes(), before)

        self.panel._current_card = str(destination_card)
        self.panel._load_saves()
        seen = []

        def decline_import():
            box = self.app.activeModalWidget()
            seen.append((box.text(), box.standardButton(box.defaultButton())))
            box.done(QMessageBox.StandardButton.No)

        original_card = destination_card.read_bytes()
        with patch.object(QFileDialog, "getOpenFileName", return_value=(str(package), "")), \
                patch.object(self.module, "import_psu_save") as importer:
            QTimer.singleShot(0, decline_import)
            self.panel._import_psu_btn.click()
        importer.assert_not_called()
        self.assertIn("Import this save?", seen[-1][0])
        self.assertEqual(seen[-1][1], QMessageBox.StandardButton.No)
        self.assertEqual(destination_card.read_bytes(), original_card)
        self.assertFalse((self.root / "backups").exists())

        def answer():
            box = self.app.activeModalWidget()
            seen.append((box.text(), box.standardButton(box.defaultButton())))
            box.done(QMessageBox.StandardButton.Yes)

        with patch.object(QFileDialog, "getOpenFileName", return_value=(str(package), "")):
            QTimer.singleShot(0, answer)
            self.panel._import_psu_btn.click()
        self.assertIn("Experimental PSU Import Finished", self.results[-1][0][0])
        self.assertEqual(seen[-1][1], QMessageBox.StandardButton.No)
        self.assertEqual([s.dir_name for s in inspect_memory_card(destination_card).saves],
                         ["BESLES-TEST00001"])
        backups = list((self.root / "backups").iterdir())
        self.assertEqual(len(backups), 1)
        unchanged = destination_card.read_bytes()

        def decline():
            box = self.app.activeModalWidget()
            seen.append((box.text(), box.standardButton(box.defaultButton())))
            box.done(QMessageBox.StandardButton.No)

        with patch.object(QFileDialog, "getOpenFileName", return_value=(str(package), "")), \
                patch.object(self.module, "import_psu_save") as importer:
            QTimer.singleShot(0, decline)
            self.panel._import_psu_btn.click()
        importer.assert_not_called()
        self.assertIn("CONFLICT", seen[-1][0])
        self.assertIn("Replace the existing save?", seen[-1][0])
        self.assertEqual(seen[-1][1], QMessageBox.StandardButton.No)
        self.assertEqual(destination_card.read_bytes(), unchanged)
        self.assertEqual(len(list((self.root / "backups").iterdir())), 1)

    def test_identity_changes_abort_before_import(self):
        card = self.root / "card.ps2"
        package = self.root / "save.psu"
        card.write_bytes(b"card")
        package.write_bytes(b"package")
        self.panel._current_card = str(card)
        self.panel._card_valid = True
        preview = SimpleNamespace(
            directory_id="SAVE", file_count=1, total_size_bytes=10, free_bytes=100,
            estimated_size_bytes=10, replaces_existing=False, metadata_warnings=[],
            source_identity=("source",),
        )
        for changed in ("during preview", "card after confirmation", "package after confirmation"):
            with self.subTest(changed=changed):
                card.write_bytes(b"card")
                self.panel._card_valid = True

                def preview_save(*args):
                    if changed == "during preview":
                        card.write_bytes(b"changed")
                    return preview

                def confirm():
                    box = self.app.activeModalWidget()
                    if changed == "card after confirmation":
                        card.write_bytes(b"changed")
                    box.done(QMessageBox.StandardButton.Yes)

                source_id = ("changed",) if changed == "package after confirmation" else ("source",)
                with patch.object(QFileDialog, "getOpenFileName", return_value=(str(package), "")), \
                        patch.object(self.module, "preview_psu_import", side_effect=preview_save), \
                        patch.object(self.module, "get_psu_source_identity", return_value=source_id), \
                        patch.object(self.module, "import_psu_save") as importer, \
                        patch.object(self.panel, "_load_saves"):
                    if changed != "during preview":
                        QTimer.singleShot(0, confirm)
                    self.panel._import_psu()
                importer.assert_not_called()
                self.assertEqual(self.results[-1][0][0], "PSU Import Failed")
                self.assertFalse(self.panel._write_busy)


if __name__ == "__main__":
    unittest.main()
