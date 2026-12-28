"""Offscreen Qt tests for standalone PSU inspection and conversion."""

import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PyQt6.QtCore import QTimer
from PyQt6.QtWidgets import QApplication, QFileDialog, QMessageBox

from src.core.memory_card import extract_psu_save
from src.models.mod import AppConfig
from tests.test_memcard_psu_ui import _load_real_memcard_panel
from tests.test_memory_card_psu import _package


class PsuConversionUiTests(unittest.TestCase):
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
        self.prompts = []
        self.panel._show_card_result = lambda *args, **kwargs: self.results.append((args, kwargs))
        self.source = self.root / "source.psu"
        self.source.write_bytes(_package([(b"DATA.BIN", b"save content")]))
        self.extract_dir = self.root / "extract"
        self.extract_dir.mkdir()
        self.output_dir = self.root / "output"
        self.output_dir.mkdir()

    def respond(self, answer, before=None):
        def callback():
            box = self.app.activeModalWidget()
            self.prompts.append((box.text(), box.standardButton(box.defaultButton())))
            if before:
                before()
            box.done(answer)
        QTimer.singleShot(0, callback)

    def extract(self, answer, before=None):
        with patch.object(QFileDialog, "getOpenFileName", return_value=(str(self.source), "")), \
                patch.object(QFileDialog, "getExistingDirectory", return_value=str(self.extract_dir)):
            self.respond(answer, before)
            self.panel._extract_psu_btn.click()

    def convert(self, folder, answer):
        with patch.object(QFileDialog, "getExistingDirectory",
                          side_effect=[str(folder), str(self.output_dir)]):
            self.respond(answer)
            self.panel._folder_to_psu_btn.click()

    def test_real_inspection_conversion_declines_and_no_overwrite(self):
        self.assertFalse(self.panel._card_valid)
        self.assertTrue(self.panel._extract_psu_btn.isEnabled())
        self.assertTrue(self.panel._folder_to_psu_btn.isEnabled())
        folder = self.extract_dir / "BESLES-TEST"
        self.extract(QMessageBox.StandardButton.No)
        self.assertIn("Directory ID: BESLES-TEST", self.prompts[-1][0])
        self.assertIn("Files: 1", self.prompts[-1][0])
        self.assertEqual(self.prompts[-1][1], QMessageBox.StandardButton.No)
        self.assertFalse(folder.exists())

        self.extract(QMessageBox.StandardButton.Yes)
        self.assertEqual(self.results[-1][0][0], "Experimental PSU Extraction Finished")
        self.assertEqual((folder / "DATA.BIN").read_bytes(), b"save content")
        self.extract(QMessageBox.StandardButton.Yes)
        self.assertEqual(self.results[-1][0][0], "PSU Extraction Failed")
        self.assertEqual((folder / "DATA.BIN").read_bytes(), b"save content")

        package = self.output_dir / "BESLES-TEST.psu"
        self.convert(folder, QMessageBox.StandardButton.No)
        self.assertEqual(self.prompts[-1][1], QMessageBox.StandardButton.No)
        self.assertFalse(package.exists())
        self.convert(folder, QMessageBox.StandardButton.Yes)
        self.assertEqual(self.results[-1][0][0], "Experimental PSU Conversion Finished")
        self.assertTrue(package.is_file())
        original = package.read_bytes()
        self.convert(folder, QMessageBox.StandardButton.Yes)
        self.assertEqual(self.results[-1][0][0], "PSU Conversion Failed")
        self.assertEqual(package.read_bytes(), original)
        readback = Path(extract_psu_save(str(package), str(self.root / "readback")))
        self.assertEqual((readback / "DATA.BIN").read_bytes(), b"save content")

        metadata = folder / ".ps2mm-save-metadata.json"
        manifest = json.loads(metadata.read_text())
        (folder / "nested").mkdir()
        manifest["directories"].append(
            {"path": "nested", "mode": 0x8427, "attributes": 0, "modified_at": None}
        )
        metadata.write_text(json.dumps(manifest))
        self.convert(folder, QMessageBox.StandardButton.Yes)
        self.assertEqual(self.results[-1][0][0], "PSU Conversion Failed")
        self.assertIn("nested", self.results[-1][0][1].lower())
        self.assertEqual(package.read_bytes(), original)

    def test_changed_psu_after_inspection_is_rejected(self):
        def replace_source():
            self.source.write_bytes(_package([(b"DATA.BIN", b"changed")]))

        with patch.object(self.module, "extract_psu_save") as extract:
            self.extract(QMessageBox.StandardButton.Yes, replace_source)
        extract.assert_not_called()
        self.assertEqual(self.results[-1][0][0], "PSU Extraction Failed")
        self.assertIn("changed after inspection", self.results[-1][0][1])
        self.assertEqual(list(self.extract_dir.iterdir()), [])


if __name__ == "__main__":
    unittest.main()
