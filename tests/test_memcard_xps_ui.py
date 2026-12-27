"""Offscreen Qt acceptance for selected-save XPS/SPS actions."""

import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PyQt6.QtCore import QTimer
from PyQt6.QtWidgets import QApplication, QFileDialog, QMessageBox, QInputDialog
from mymc_py.builder import build_card

from src.core.memory_card import inspect_xps_save
from src.core.memory_card_backend import inspect_memory_card
from src.core.memory_card_packages import detect_save_package
from src.models.mod import AppConfig
from tests.test_memcard_psu_ui import _load_real_memcard_panel
from tests.test_memory_card_max_cbs import _max
from tests.test_memory_card_xps import _xps


class XpsUiTests(unittest.TestCase):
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

        source_saves = self.root / "source-saves" / "BESLES-TEST"
        source_saves.mkdir(parents=True)
        (source_saves / "DATA.BIN").write_bytes(b"selected save")
        self.card = self.root / "source.ps2"
        build_card(str(source_saves.parent), str(self.card), size_mb=8)
        self.package = self.root / "incoming.sps"
        self.package.write_bytes(_xps([("IMPORTED.BIN", b"incoming data")]))
        self.output = self.root / "output"
        self.output.mkdir()

    def respond(self, answer):
        timer = QTimer(self.panel)
        timer.setInterval(10)

        def callback():
            box = self.app.activeModalWidget()
            if not isinstance(box, QMessageBox):
                return
            timer.stop()
            self.prompts.append((box.text(), box.standardButton(box.defaultButton())))
            box.done(answer)
        timer.timeout.connect(callback)
        self.addCleanup(timer.stop)
        timer.start()

    def select_card(self):
        self.panel._select_card_path(str(self.card))
        self.panel._saves_list.setCurrentRow(0)
        self.assertTrue(self.panel._card_valid)

    def test_selected_save_export_to_sps_uses_no_clobber_codec(self):
        self.select_card()
        with patch.object(QInputDialog, "getItem", return_value=("SPS (.sps)", True)), \
                patch.object(QFileDialog, "getExistingDirectory", return_value=str(self.output)), \
                patch.object(QMessageBox, "information"):
            self.panel._export_xps_btn.click()
        package, = self.output.glob("*.sps")
        inspection = inspect_xps_save(package)
        self.assertEqual((inspection.directory_id, inspection.file_count), ("BESLES-TEST", 1))
        original = package.read_bytes()
        with patch.object(QInputDialog, "getItem", return_value=("SPS (.sps)", True)), \
                patch.object(QFileDialog, "getExistingDirectory", return_value=str(self.output)), \
                patch.object(QMessageBox, "warning"):
            self.panel._export_xps_btn.click()
        self.assertEqual(package.read_bytes(), original)

    def test_xps_import_conflict_preview_defaults_no_and_writes_on_yes(self):
        self.select_card()
        with patch.object(QFileDialog, "getOpenFileName", return_value=(str(self.package), "")):
            self.respond(QMessageBox.StandardButton.No)
            self.panel._import_xps_btn.click()
        self.assertEqual(self.prompts[-1][1], QMessageBox.StandardButton.No)
        self.assertIn("Save directory: BESLES-TEST", self.prompts[-1][0])
        self.assertNotIn("IMPORTED.BIN", {
            entry.name for save in inspect_memory_card(self.card).saves for entry in save.files
        })

        with patch.object(QFileDialog, "getOpenFileName", return_value=(str(self.package), "")):
            self.respond(QMessageBox.StandardButton.Yes)
            self.panel._import_xps_btn.click()
        self.assertEqual(self.results[-1][0][0], "Experimental XPS Import Finished")
        saves = inspect_memory_card(self.card).saves
        imported = next(save for save in saves if save.dir_name == "BESLES-TEST")
        self.assertEqual([entry.name for entry in imported.files], ["IMPORTED.BIN"])

    def test_unsupported_image_deletion_is_disabled_and_preserves_card(self):
        with patch.object(self.module, "single_save_delete_support",
                          return_value=(False, "Atomic exchange unavailable")):
            self.select_card()
            original = self.card.read_bytes()
            self.assertFalse(self.panel._delete_save_btn.isEnabled())
            self.assertIn("Atomic exchange unavailable", self.panel._delete_save_btn.toolTip())
            self.panel._delete_save_btn.click()
            self.assertEqual(self.card.read_bytes(), original)
            self.assertFalse(self.results)
            self.assertFalse((self.root / "backups").exists())

    def test_selected_save_deletion_defaults_no_and_requires_backup(self):
        if sys.platform == "darwin":
            capability = patch.object(self.module, "single_save_delete_support",
                                      return_value=(True, "test UI confirmation"))
            capability.start()
            self.addCleanup(capability.stop)
        self.select_card()
        with patch.object(QMessageBox, "question") as question:
            question.return_value = QMessageBox.StandardButton.No
            self.respond(QMessageBox.StandardButton.No)
            self.panel._delete_save_btn.click()
        self.assertEqual(len(inspect_memory_card(self.card).saves), 1)

        original = self.card.read_bytes()
        self.respond(QMessageBox.StandardButton.Yes)
        self.panel._delete_save_btn.click()
        if sys.platform == "darwin":
            self.assertEqual(self.results[-1][0][0], "Save Deletion Failed")
            self.assertIn("exchange is unavailable", self.results[-1][0][1])
            self.assertEqual(self.card.read_bytes(), original)
            self.assertFalse((self.root / "backups").exists())
            return
        self.assertEqual(self.results[-1][0][0], "Experimental Save Deletion Finished")
        self.assertEqual(inspect_memory_card(self.card).saves, ())
        backup = Path(self.results[-1][0][1].split("Verified pre-deletion full-card backup:\n", 1)[1]
                      .split("\n\n", 1)[0])
        self.assertTrue(backup.is_file())

    def test_package_conversion_exposes_metadata_warning_and_cbs_output(self):
        destination = self.root / "converted"
        destination.mkdir()
        with patch.object(QFileDialog, "getOpenFileName", return_value=(str(self.package), "")), \
                patch.object(QInputDialog, "getItem", return_value=("CBS", True)), \
                patch.object(QFileDialog, "getExistingDirectory", return_value=str(destination)):
            self.respond(QMessageBox.StandardButton.Yes)
            self.panel._convert_package_btn.click()
        self.assertIn("CBS export discards attributes", self.prompts[-1][0])
        self.assertEqual(self.results[-1][0][0], "Save Conversion Finished")
        self.assertEqual(detect_save_package(next(destination.iterdir())), "cbs")

    def test_move_copies_and_validates_before_removing_source(self):
        destination_saves = self.root / "destination-saves"
        destination_save = destination_saves / "BESLES-DEST0001"
        destination_save.mkdir(parents=True)
        (destination_save / "OTHER.BIN").write_bytes(b"other save")
        destination = self.root / "destination.ps2"
        build_card(str(destination_saves), str(destination), size_mb=8)
        self.select_card()
        with patch.object(QInputDialog, "getItem", return_value=("Image memory card", True)), \
                patch.object(QFileDialog, "getOpenFileName", return_value=(str(destination), "")):
            self.respond(QMessageBox.StandardButton.Yes)
            self.panel._move_filesystem_btn.click()
        self.assertEqual(self.prompts[-1][1], QMessageBox.StandardButton.No)
        if sys.platform == "darwin":
            self.assertEqual(self.results[-1][0][0], "Save Move Failed or Partial")
            self.assertIn("exchange is unavailable", self.results[-1][0][1])
            self.assertIn("Recovery record:", self.results[-1][0][1])
            self.assertEqual(
                {save.dir_name for save in inspect_memory_card(self.card).saves},
                {"BESLES-TEST"},
            )
            self.assertEqual(
                {save.dir_name for save in inspect_memory_card(destination).saves},
                {"BESLES-DEST0001", "BESLES-TEST"},
            )
            return
        self.assertEqual(inspect_memory_card(self.card).saves, ())
        saves = inspect_memory_card(destination).saves
        self.assertEqual({save.dir_name for save in saves},
                         {"BESLES-DEST0001", "BESLES-TEST"})
        self.assertIn("Durable move recovery record", self.results[-1][0][1])

    def test_selected_save_cbs_export_requires_loss_confirmation(self):
        self.select_card()
        with patch.object(QFileDialog, "getExistingDirectory", return_value=str(self.output)):
            self.respond(QMessageBox.StandardButton.Yes)
            self.panel._export_cbs_btn.click()
        self.assertIn("cannot preserve PS2 attributes", self.prompts[-1][0])
        self.assertEqual(self.prompts[-1][1], QMessageBox.StandardButton.No)
        package, = self.output.glob("*.cbs")
        self.assertEqual(detect_save_package(package), "cbs")

    def test_generic_package_import_detects_max_content_not_extension(self):
        source = self.root / "not-a-max-extension.dat"
        source.write_bytes(_max([("REPLACED.BIN", b"from max package")]))
        self.select_card()
        with patch.object(QFileDialog, "getOpenFileName", return_value=(str(source), "")):
            self.respond(QMessageBox.StandardButton.Yes)
            self.panel._import_xps_btn.click()
        self.assertIn("MAX Import Finished", self.results[-1][0][0])
        save, = [save for save in inspect_memory_card(self.card).saves
                 if save.dir_name == "BESLES-TEST"]
        self.assertEqual([entry.name for entry in save.files], ["REPLACED.BIN"])


if __name__ == "__main__":
    unittest.main()
