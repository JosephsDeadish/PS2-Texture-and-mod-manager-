"""Offscreen Qt owner tests for complete-save card copy."""

import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PyQt6.QtCore import QTimer
from PyQt6.QtWidgets import QApplication, QFileDialog, QInputDialog, QMessageBox
from mymc_py.builder import build_card

from src.core.memory_card import create_formatted_memcard
from src.core.memory_card_backend import inspect_memory_card
from src.core.memory_card_folder import inspect_folder_memory_card
from src.models.mod import AppConfig
from tests.test_memory_card_folder_import import _folder_card
from tests.test_memcard_psu_ui import _load_real_memcard_panel


@unittest.skipIf(
    sys.platform == "darwin",
    "Save-copy UI writes require a verified memory-card transaction backend.",
)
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
                if not isinstance(box, QMessageBox):
                    QTimer.singleShot(10, callback)
                    return
                prompts.append((box.text(), box.standardButton(box.defaultButton())))
                box.done(answer)
            QTimer.singleShot(0, callback)

        with patch.object(QInputDialog, "getItem", return_value=("Image memory card", True)), \
                patch.object(QFileDialog, "getOpenFileName", return_value=(str(destination), "")):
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

        with patch.object(QInputDialog, "getItem", return_value=("Image memory card", True)), \
                patch.object(QFileDialog, "getOpenFileName", return_value=(str(destination), "")), \
                patch.object(self.module, "copy_single_save") as copier:
            respond(QMessageBox.StandardButton.No)
            self.panel._copy_filesystem_btn.click()
        copier.assert_not_called()
        self.assertIn("CONFLICT", prompts[-1][0])
        self.assertIn("Replace the existing image-card save?", prompts[-1][0])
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
            if not isinstance(box, QMessageBox):
                QTimer.singleShot(10, mutate_and_accept)
                return
            with destination.open("ab") as stream:
                stream.write(b"changed")
            box.done(QMessageBox.StandardButton.Yes)

        with patch.object(QInputDialog, "getItem", return_value=("Image memory card", True)), \
                patch.object(QFileDialog, "getOpenFileName", return_value=(str(destination), "")):
            QTimer.singleShot(0, mutate_and_accept)
            self.panel._copy_filesystem_btn.click()
        self.assertEqual(self.results[-1][0][0], "Save Copy Failed")
        self.assertIn("changed after the copy preview", self.results[-1][0][1])
        self.assertFalse((self.root / "backups").exists())
        self.assertEqual(list(self.root.glob(".ps2mm-save-copy-*")), [])

    def _accept_copy_confirmation(self, answer=QMessageBox.StandardButton.Yes):
        prompts = []

        def callback():
            box = self.app.activeModalWidget()
            if not isinstance(box, QMessageBox):
                QTimer.singleShot(10, callback)
                return
            prompts.append((box.text(), box.standardButton(box.defaultButton())))
            box.done(answer)

        QTimer.singleShot(0, callback)
        return prompts

    def _select_source_save(self, source):
        self.panel._current_card = str(source)
        self.panel._load_saves()
        self.panel._saves_list.setCurrentRow(0)
        self.assertTrue(self.panel._copy_filesystem_btn.isEnabled())

    def _accept_move_confirmation(self):
        prompts = []

        def respond():
            box = self.app.activeModalWidget()
            if not isinstance(box, QMessageBox):
                QTimer.singleShot(10, respond)
                return
            prompts.append((box.text(), box.standardButton(box.defaultButton())))
            box.done(QMessageBox.StandardButton.Yes)

        QTimer.singleShot(0, respond)
        return prompts

    def test_image_to_image_move_uses_real_workspace_ui(self):
        save = self.root / "move-image-saves" / "BESLES-MOVE0002"
        save.mkdir(parents=True)
        (save / "DATA.BIN").write_bytes(b"move between images")
        source = self.root / "image-source.ps2"
        destination = self.root / "image-destination.ps2"
        build_card(str(save.parent), str(source), size_mb=8)
        create_formatted_memcard(str(destination), 8)
        self._select_source_save(source)

        with patch.object(
            QInputDialog, "getItem", return_value=("Image memory card", True),
        ), patch.object(
            QFileDialog, "getOpenFileName", return_value=(str(destination), ""),
        ):
            prompts = self._accept_move_confirmation()
            self.panel._move_filesystem_btn.click()

        self.assertEqual(prompts[0][1], QMessageBox.StandardButton.No)
        self.assertIn("Move this save?", prompts[0][0])
        self.assertEqual(self.results[-1][0][0], "Experimental Save Move Finished")
        self.assertEqual(inspect_memory_card(source).saves, ())
        self.assertEqual(
            [item.dir_name for item in inspect_memory_card(destination).saves],
            ["BESLES-MOVE0002"],
        )
        self.assertIn("Durable move recovery record:", self.results[-1][0][1])

    def test_image_to_folder_copy_uses_real_workspace_ui(self):
        save = self.root / "saves" / "BESLES-COPY00001"
        save.mkdir(parents=True)
        (save / "DATA.BIN").write_bytes(b"copy from image")
        source = self.root / "image-source.ps2"
        build_card(str(save.parent), str(source), size_mb=8)
        destination = _folder_card(self.root, "folder-destination", {"OLD": b"keep"})
        self._select_source_save(source)
        source_before = source.read_bytes()

        with patch.object(
            QInputDialog, "getItem", return_value=("PCSX2 folder card", True),
        ), patch.object(
            QFileDialog, "getExistingDirectory", return_value=str(destination),
        ):
            prompts = self._accept_copy_confirmation()
            self.panel._copy_filesystem_btn.click()

        self.assertEqual(prompts[0][1], QMessageBox.StandardButton.No)
        self.assertEqual(self.results[-1][0][0], "Experimental Save Copy Finished")
        self.assertEqual(source.read_bytes(), source_before)
        self.assertEqual(
            [item.name for item in inspect_folder_memory_card(destination).saves],
            ["BESLES-COPY00001", "OLD"],
        )

    def test_folder_to_image_copy_uses_real_workspace_ui(self):
        source = _folder_card(self.root, "folder-source", {"SAVE": b"copy from folder"})
        destination = self.root / "image-destination.ps2"
        create_formatted_memcard(str(destination), 8)
        self._select_source_save(source)
        source_file_before = (source / "SAVE" / "DATA.BIN").read_bytes()

        with patch.object(
            QInputDialog, "getItem", return_value=("Image memory card", True),
        ), patch.object(
            QFileDialog, "getOpenFileName", return_value=(str(destination), ""),
        ):
            prompts = self._accept_copy_confirmation()
            self.panel._copy_filesystem_btn.click()

        self.assertEqual(prompts[0][1], QMessageBox.StandardButton.No)
        self.assertEqual(self.results[-1][0][0], "Experimental Save Copy Finished")
        self.assertEqual((source / "SAVE" / "DATA.BIN").read_bytes(), source_file_before)
        self.assertEqual(
            [item.dir_name for item in inspect_memory_card(destination).saves], ["SAVE"],
        )

    def test_folder_to_folder_copy_uses_real_workspace_ui(self):
        source = _folder_card(self.root, "folder-source", {"SAVE": b"copy from folder"})
        destination = _folder_card(
            self.root, "folder-destination", {"EXISTING": b"keep"},
        )
        self._select_source_save(source)
        source_file_before = (source / "SAVE" / "DATA.BIN").read_bytes()

        with patch.object(
            QInputDialog, "getItem", return_value=("PCSX2 folder card", True),
        ), patch.object(
            QFileDialog, "getExistingDirectory", return_value=str(destination),
        ):
            prompts = self._accept_copy_confirmation()
            self.panel._copy_filesystem_btn.click()

        self.assertEqual(prompts[0][1], QMessageBox.StandardButton.No)
        self.assertEqual(self.results[-1][0][0], "Experimental Save Copy Finished")
        self.assertEqual((source / "SAVE" / "DATA.BIN").read_bytes(), source_file_before)
        self.assertEqual(
            [item.name for item in inspect_folder_memory_card(destination).saves],
            ["EXISTING", "SAVE"],
        )

    def test_image_to_folder_move_uses_real_workspace_ui(self):
        save = self.root / "move-saves" / "BESLES-MOVE0001"
        save.mkdir(parents=True)
        (save / "DATA.BIN").write_bytes(b"move from image")
        source = self.root / "image-source.ps2"
        build_card(str(save.parent), str(source), size_mb=8)
        destination = _folder_card(
            self.root, "folder-destination", {"KEEP": b"keep"},
        )
        self._select_source_save(source)

        with patch.object(
            QInputDialog, "getItem", return_value=("PCSX2 folder card", True),
        ), patch.object(
            QFileDialog, "getExistingDirectory", return_value=str(destination),
        ):
            prompts = self._accept_move_confirmation()
            self.panel._move_filesystem_btn.click()

        self.assertEqual(prompts[0][1], QMessageBox.StandardButton.No)
        self.assertIn("Move this save?", prompts[0][0])
        self.assertEqual(self.results[-1][0][0], "Experimental Save Move Finished")
        self.assertEqual(inspect_memory_card(source).saves, ())
        self.assertEqual(
            {item.name for item in inspect_folder_memory_card(destination).saves},
            {"KEEP", "BESLES-MOVE0001"},
        )
        self.assertIn("Destination recovery record:", self.results[-1][0][1])

    def test_folder_to_image_move_uses_real_workspace_ui(self):
        source = _folder_card(
            self.root, "folder-source", {"SAVE": b"move from folder"},
        )
        destination = self.root / "image-destination.ps2"
        create_formatted_memcard(str(destination), 8)
        self._select_source_save(source)

        with patch.object(
            QInputDialog, "getItem", return_value=("Image memory card", True),
        ), patch.object(
            QFileDialog, "getOpenFileName", return_value=(str(destination), ""),
        ):
            prompts = self._accept_move_confirmation()
            self.panel._move_filesystem_btn.click()

        self.assertEqual(prompts[0][1], QMessageBox.StandardButton.No)
        self.assertIn("Move this save?", prompts[0][0])
        self.assertEqual(self.results[-1][0][0], "Experimental Save Move Finished")
        self.assertEqual(inspect_folder_memory_card(source).saves, ())
        self.assertEqual(
            [item.dir_name for item in inspect_memory_card(destination).saves], ["SAVE"],
        )
        self.assertIn("Source recovery record:", self.results[-1][0][1])

    def test_folder_to_folder_move_uses_real_workspace_ui(self):
        source = _folder_card(self.root, "folder-source", {"SAVE": b"move save"})
        destination = _folder_card(
            self.root, "folder-destination", {"KEEP": b"keep"},
        )
        self._select_source_save(source)

        with patch.object(
            QInputDialog, "getItem", return_value=("PCSX2 folder card", True),
        ), patch.object(
            QFileDialog, "getExistingDirectory", return_value=str(destination),
        ):
            prompts = self._accept_move_confirmation()
            self.panel._move_filesystem_btn.click()

        self.assertEqual(prompts[0][1], QMessageBox.StandardButton.No)
        self.assertEqual(self.results[-1][0][0], "Experimental Save Move Finished")
        self.assertEqual(inspect_folder_memory_card(source).saves, ())
        self.assertEqual(
            {item.name for item in inspect_folder_memory_card(destination).saves},
            {"KEEP", "SAVE"},
        )
        self.assertIn("Destination recovery record:", self.results[-1][0][1])
        self.assertIn("Source recovery record:", self.results[-1][0][1])

    def test_cancelled_move_reports_retained_source_and_recovery(self):
        save = self.root / "cancel-saves" / "BESLES-CANCEL001"
        save.mkdir(parents=True)
        (save / "DATA.BIN").write_bytes(b"cancel before deletion")
        source = self.root / "cancel-source.ps2"
        build_card(str(save.parent), str(source), size_mb=8)
        destination = _folder_card(self.root, "cancel-destination", {"KEEP": b"keep"})
        original_source = source.read_bytes()
        self._select_source_save(source)

        with patch.object(
            QInputDialog, "getItem", return_value=("PCSX2 folder card", True),
        ), patch.object(
            QFileDialog, "getExistingDirectory", return_value=str(destination),
        ), patch.object(
            self.module,
            "move_single_save",
            side_effect=self.module.MemoryCardCopyCancelled(
                "Move cancelled.\nRecovery record: move.json",
            ),
        ):
            self._accept_move_confirmation()
            self.panel._move_filesystem_btn.click()

        self.assertEqual(
            self.results[-1][0][0], "Save Move Cancelled — Source Retained",
        )
        self.assertIn("Recovery record: move.json", self.results[-1][0][1])
        self.assertEqual(source.read_bytes(), original_source)


if __name__ == "__main__":
    unittest.main()
