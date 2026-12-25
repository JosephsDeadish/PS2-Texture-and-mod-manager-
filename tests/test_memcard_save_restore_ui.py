"""Offscreen tests for restoring one selected save from a folder backup."""

import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PyQt6.QtCore import QTimer
from PyQt6.QtWidgets import QApplication, QFileDialog, QMessageBox
from mymc_py.builder import build_card

from src.core.memory_card import (
    MemoryCardError,
    create_formatted_memcard,
    export_save_directory,
    extracted_save_identity,
    import_extracted_save_directory,
)
from src.core.memory_card_backend import inspect_memory_card
from src.models.mod import AppConfig
from tests.test_memcard_psu_ui import _load_real_memcard_panel


class SaveRestoreUiTests(unittest.TestCase):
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

        source = self.root / "source" / "SAVE"
        source.mkdir(parents=True)
        (source / "DATA").write_bytes(b"backup content")
        original = self.root / "original.ps2"
        build_card(str(source.parent), str(original), size_mb=8)
        target = self.root / "target" / "SAVE"
        target.mkdir(parents=True)
        (target / "DATA").write_bytes(b"new content")
        other = self.root / "target" / "OTHER"
        other.mkdir()
        (other / "DATA").write_bytes(b"other content")
        self.card = self.root / "card.ps2"
        build_card(str(target.parent), str(self.card), size_mb=8)
        self.panel._current_card = str(original)
        self.panel._load_saves()
        self.panel._saves_list.setCurrentRow(0)
        self.backup_root = self.root / "save-backups"
        self.backup_root.mkdir()
        with patch.object(QFileDialog, "getExistingDirectory", return_value=str(self.backup_root)), \
                patch.object(QMessageBox, "information"):
            self.panel._export_folder_btn.click()
        self.backup = self.backup_root / "SAVE"
        self.panel._current_card = str(self.card)
        self.panel._load_saves()
        for index, save in enumerate(self.panel._shown_saves):
            if save.dir_name == "SAVE":
                self.panel._saves_list.setCurrentRow(index)
                break

    def restore(self, answer=QMessageBox.StandardButton.Yes, callback=None):
        prompts = []

        def respond():
            box = self.app.activeModalWidget()
            prompts.append((box.text(), box.standardButton(box.defaultButton())))
            if callback:
                callback()
            box.done(answer)

        with patch.object(QFileDialog, "getExistingDirectory", return_value=str(self.backup)):
            QTimer.singleShot(0, respond)
            self.panel._restore_save_btn.click()
        return prompts

    def test_backup_and_restore_selected_save_preserves_other_save_and_card_backup(self):
        self.assertTrue(self.panel._restore_save_btn.isEnabled())
        before = self.card.read_bytes()
        prompts = self.restore()
        self.assertIn("Restore this save?", prompts[0][0])
        self.assertEqual(prompts[0][1], QMessageBox.StandardButton.No)
        self.assertEqual(self.results[-1][0][0], "Experimental Save Restore Finished")
        backups = list((self.root / "backups").iterdir())
        self.assertEqual(len(backups), 1)
        self.assertEqual(backups[0].read_bytes(), before)
        self.assertIn(str(backups[0]), self.results[-1][0][1])
        self.assertEqual({save.dir_name for save in inspect_memory_card(self.card).saves}, {"SAVE", "OTHER"})
        output = self.root / "verify"
        output.mkdir()
        self.assertEqual((Path(export_save_directory(str(self.card), "SAVE", str(output))) / "DATA").read_bytes(),
                         b"backup content")
        self.assertEqual((Path(export_save_directory(str(self.card), "OTHER", str(output))) / "DATA").read_bytes(),
                         b"other content")

    def test_decline_and_changes_during_confirmation_never_write(self):
        for scenario in ("decline", "card", "selection", "backup"):
            with self.subTest(scenario=scenario):
                before = self.card.read_bytes()

                def change():
                    if scenario == "card":
                        with self.card.open("ab") as stream:
                            stream.write(b"changed")
                    elif scenario == "selection":
                        self.panel._saves_list.setCurrentRow(-1)
                    elif scenario == "backup":
                        (self.backup / "DATA").write_bytes(b"changed")

                with patch.object(
                    self.module, "import_extracted_save_directory",
                    wraps=self.module.import_extracted_save_directory,
                ) as importer:
                    prompts = self.restore(
                        QMessageBox.StandardButton.No if scenario == "decline" else QMessageBox.StandardButton.Yes,
                        change,
                    )
                self.assertEqual(prompts[0][1], QMessageBox.StandardButton.No)
                if scenario == "backup":
                    importer.assert_called_once()
                    self.assertIn("does not match its manifest", self.results[-1][0][1])
                else:
                    importer.assert_not_called()
                self.assertFalse((self.root / "backups").exists())
                if scenario != "card":
                    self.assertEqual(self.card.read_bytes(), before)
                if scenario == "card":
                    self.card.write_bytes(before)
                if scenario == "backup":
                    (self.backup / "DATA").write_bytes(b"backup content")
                self.panel._load_saves()
                for index, save in enumerate(self.panel._shown_saves):
                    if save.dir_name == "SAVE":
                        self.panel._saves_list.setCurrentRow(index)
                        break

    def test_valid_folder_swap_at_import_boundary_is_rejected(self):
        for save_id in ("SAVE", "OTHER"):
            with self.subTest(save_id=save_id):
                alternate_root = self.root / f"alternate-{save_id}"
                alternate_root.mkdir()
                alternate = Path(export_save_directory(str(self.card), save_id, str(alternate_root)))
                original_backup = self.backup_root / "saved-original"
                before = self.card.read_bytes()
                real_import = self.module.import_extracted_save_directory

                def swap_then_import(source, *args, **kwargs):
                    self.backup.rename(original_backup)
                    alternate.rename(self.backup)
                    return real_import(source, *args, **kwargs)

                try:
                    with patch.object(
                        self.module, "import_extracted_save_directory", side_effect=swap_then_import,
                    ) as importer:
                        self.restore()
                    importer.assert_called_once()
                    self.assertEqual(self.results[-1][0][0], "Save Restore Failed")
                    self.assertIn("changed after preview", self.results[-1][0][1])
                    self.assertEqual(self.card.read_bytes(), before)
                    self.assertFalse((self.root / "backups").exists())
                finally:
                    self.backup.rename(alternate)
                    original_backup.rename(self.backup)

    def test_wrong_save_and_backup_failure_leave_card_unchanged(self):
        before = self.card.read_bytes()
        other_backup = self.root / "other-backup"
        other_backup.mkdir()
        other = export_save_directory(str(self.card), "OTHER", str(other_backup))
        with patch.object(QFileDialog, "getExistingDirectory", return_value=other), \
                patch.object(self.module, "import_extracted_save_directory") as importer:
            self.panel._restore_save_btn.click()
        importer.assert_not_called()
        self.assertIn("must match", self.results[-1][0][1])

        with patch("src.core.memory_card.backup_memcard", side_effect=MemoryCardError("backup failed")):
            self.restore()
        self.assertEqual(self.results[-1][0][0], "Save Restore Failed")
        self.assertIn("backup failed", self.results[-1][0][1])
        self.assertEqual(self.card.read_bytes(), before)
        self.assertFalse((self.root / "backups").exists())

    def test_import_enforces_confirmed_id_and_existing_save_independently(self):
        before = self.card.read_bytes()
        identity = extracted_save_identity(str(self.backup))
        with self.assertRaisesRegex(MemoryCardError, "does not match"):
            import_extracted_save_directory(
                str(self.backup), str(self.card), replace_existing=True,
                expected_source_identity=identity, expected_save_id="OTHER",
            )
        with self.assertRaisesRegex(MemoryCardError, "replacement was not authorized"):
            import_extracted_save_directory(
                str(self.backup), str(self.card), replace_existing=False,
                expected_source_identity=identity, expected_save_id="SAVE",
            )
        empty_card = self.root / "empty.ps2"
        create_formatted_memcard(str(empty_card), 8)
        empty_before = empty_card.read_bytes()
        with self.assertRaisesRegex(MemoryCardError, "no longer exists"):
            import_extracted_save_directory(
                str(self.backup), str(empty_card), replace_existing=True,
                expected_source_identity=identity, expected_save_id="SAVE",
            )
        self.assertEqual(empty_card.read_bytes(), empty_before)
        self.assertEqual(self.card.read_bytes(), before)
        self.assertFalse((self.root / "backups").exists())


if __name__ == "__main__":
    unittest.main()
