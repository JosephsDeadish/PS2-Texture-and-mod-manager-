"""Focused offscreen tests for batch workspace integrations."""

import os
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import patch

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PyQt6 import sip
from PyQt6.QtCore import QTimer
from PyQt6.QtWidgets import (
    QApplication, QFileDialog, QInputDialog, QMessageBox, QProgressDialog, QVBoxLayout, QWidget,
)
from mymc_py.builder import build_card

from src.core.memory_card import create_formatted_memcard, export_save_directory
from src.core.memory_card_backend import inspect_memory_card
from src.models.mod import AppConfig
from tests.test_memcard_psu_ui import _load_real_memcard_panel
from tests.test_memory_card_psu import _package


class BatchWorkspaceTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])
        cls.module = _load_real_memcard_panel(cls)

    def setUp(self):
        work = tempfile.TemporaryDirectory(dir=os.getcwd())
        self.addCleanup(work.cleanup)
        self.root = Path(work.name)
        patcher = patch.object(self.module, "save_config")
        patcher.start()
        self.addCleanup(patcher.stop)
        self.panel = self.module.MemoryCardPanel(AppConfig())
        self.addCleanup(self.cleanup_panel)
        self.results = []
        self.panel._show_card_result = lambda *args, **kwargs: self.results.append((args, kwargs))
        self.package = self.root / "source.psu"
        self.package.write_bytes(_package([(b"DATA.BIN", b"save content")]))
        self.output = self.root / "output"
        self.output.mkdir()

    def cleanup_panel(self):
        if not sip.isdeleted(self.panel):
            self.panel.close()
            self.panel.deleteLater()

    def select_card(self, card):
        self.panel._current_card = str(card)
        self.panel._load_saves()

    def convert(self, sources=None, target="directory"):
        with patch.object(QFileDialog, "getOpenFileNames",
                          return_value=(sources or [str(self.package)], "")), \
                patch.object(QInputDialog, "getItem", return_value=(target, True)), \
                patch.object(QFileDialog, "getExistingDirectory", return_value=str(self.output)):
            self.panel._batch_convert_packages()

    def test_conversion_real_preview_decline_conflicts_and_source_change(self):
        confirmations = []
        self.panel._workspace_confirmation = lambda title, text, details: (
            confirmations.append((text, details)) or False
        )
        self.convert()
        self.assertFalse(list(self.output.iterdir()))
        self.assertIn("BESLES-TEST", confirmations[-1][1])
        self.panel._workspace_confirmation = lambda *args: True
        self.convert()
        output = self.output / "BESLES-TEST" / "DATA.BIN"
        self.assertEqual(output.read_bytes(), b"save content")
        self.convert()
        self.assertEqual(output.read_bytes(), b"save content")
        self.assertIn("skipped", self.results[-1][0][1])
        output.parent.rename(self.output / "existing")

        def mutate(*args):
            self.package.write_bytes(_package([(b"DATA.BIN", b"changed")]))
            return True

        self.panel._workspace_confirmation = mutate
        self.convert()
        self.assertFalse((self.output / "BESLES-TEST").exists())
        self.assertIn("failed", self.results[-1][0][1])

    def test_import_conflicts_skipped_and_partial_results(self):
        card = self.root / "card.ps2"
        create_formatted_memcard(str(card), 8)
        self.select_card(card)
        self.panel._workspace_confirmation = lambda *args: True
        invalid = self.root / "invalid.psu"
        invalid.write_bytes(b"invalid")
        with patch.object(QFileDialog, "getOpenFileNames",
                          return_value=([str(self.package), str(invalid)], "")):
            self.panel._batch_import_packages()
        self.assertEqual([x.dir_name for x in inspect_memory_card(card).saves], ["BESLES-TEST"])
        self.assertIn("succeeded", self.results[-1][0][1])
        self.assertIn("failed", self.results[-1][0][1])
        self.assertIn("Verified card backup:", self.results[-1][0][1])
        before = card.read_bytes()
        with patch.object(QFileDialog, "getOpenFileNames",
                          return_value=([str(self.package)], "")):
            self.panel._batch_import_packages()
        self.assertEqual(card.read_bytes(), before)
        self.assertIn("skipped", self.results[-1][0][1])

    def test_restore_selected_saves_and_reject_selection_change(self):
        source = self.root / "source"
        target = self.root / "target"
        for root, content in ((source, b"old"), (target, b"new")):
            for name in ("SAVE-A", "SAVE-B"):
                folder = root / name
                folder.mkdir(parents=True)
                (folder / "DATA").write_bytes(content + name.encode())
        original, card = self.root / "original.ps2", self.root / "card.ps2"
        build_card(str(source), str(original), size_mb=8)
        build_card(str(target), str(card), size_mb=8)
        backups = self.root / "folders"
        backups.mkdir()
        for name in ("SAVE-A", "SAVE-B"):
            export_save_directory(str(original), name, str(backups))
        self.select_card(card)
        self.panel._saves_list.setCurrentRow(0)
        for i in range(self.panel._saves_list.count()):
            self.panel._saves_list.item(i).setSelected(True)
        names = self.panel._selected_save_directories()
        before = card.read_bytes()

        def change(*args):
            self.panel._saves_list.item(1).setSelected(False)
            return True

        self.panel._workspace_confirmation = change
        with patch.object(QFileDialog, "getExistingDirectory",
                          side_effect=[str(backups / name) for name in names]):
            self.panel._batch_restore_selected()
        self.assertEqual(card.read_bytes(), before)
        self.assertIn("selection changed", self.results[-1][0][1])
        self.panel._saves_list.item(1).setSelected(True)
        self.panel._workspace_confirmation = lambda *args: True
        with patch.object(QFileDialog, "getExistingDirectory",
                          side_effect=[str(backups / name) for name in names]):
            self.panel._batch_restore_selected()
        self.assertIn("succeeded 2/2", self.results[-1][0][1])
        verify = self.root / "verify"
        verify.mkdir()
        for name in names:
            folder = Path(export_save_directory(str(card), name, str(verify)))
            self.assertEqual((folder / "DATA").read_bytes(), b"old" + name.encode())

    def test_confirmation_defaults_to_no(self):
        seen = []

        def decline():
            box = self.app.activeModalWidget()
            seen.append(box.standardButton(box.defaultButton()))
            box.done(QMessageBox.StandardButton.No)

        QTimer.singleShot(0, decline)
        self.assertFalse(self.panel._workspace_confirmation("Preview", "Continue?", "details"))
        self.assertEqual(seen, [QMessageBox.StandardButton.No])

    def test_actual_panel_mixin_bindings_and_image_only_move_action(self):
        from src.ui.memcard_batch_existing import ExistingBatchMixin
        from src.ui.memcard_batch_move import BatchMoveMixin

        self.assertIs(self.panel._delete_selected_saves.__func__, ExistingBatchMixin._delete_selected_saves)
        self.assertIs(self.panel._copy_selected_saves.__func__, ExistingBatchMixin._copy_selected_saves)
        self.assertIs(self.panel._export_selected_save_folders.__func__,
                      ExistingBatchMixin._export_selected_save_folders)
        self.assertIs(self.panel._move_selected_saves.__func__, BatchMoveMixin._move_selected_saves)
        self.panel._folder_card = False
        self.assertTrue(any("Move Selected" in label
                            for label, _ in self.panel._batch_save_menu_actions(1)))
        self.panel._folder_card = True
        self.assertFalse(any("Move Selected" in label
                             for label, _ in self.panel._batch_save_menu_actions(1)))

    def test_cross_workflow_app_reservations_block_actual_panel_entry(self):
        save = self.root / "saves" / "SAVE"
        save.mkdir(parents=True)
        (save / "DATA").write_bytes(b"synthetic")
        card = self.root / "card.ps2"
        build_card(str(save.parent), str(card), size_mb=8)
        self.select_card(card)
        self.panel._saves_list.setCurrentRow(0)
        self.panel._saves_list.item(0).setSelected(True)
        app = self.app
        with patch.object(QFileDialog, "getOpenFileNames") as packages, \
                patch.object(QFileDialog, "getOpenFileName") as card_dialog, \
                patch.object(QFileDialog, "getExistingDirectory") as folder_dialog:
            try:
                app._memcard_batch_move_active = True
                self.panel._batch_convert_packages()
                self.panel._export_selected_save_folders()
                app._memcard_batch_move_active = False

                app._memcard_existing_batches = {"active": object()}
                self.panel._batch_convert_packages()
                self.panel._move_selected_saves()
                app._memcard_existing_batches = {}

                app._memcard_workspace_guards = {object()}
                self.panel._move_selected_saves()
                self.panel._export_selected_save_folders()
            finally:
                app._memcard_batch_move_active = False
                app._memcard_existing_batches = {}
                app._memcard_workspace_guards = set()
        packages.assert_not_called()
        card_dialog.assert_not_called()
        folder_dialog.assert_not_called()
        self.assertEqual([result[0][0] for result in self.results],
                         ["Batch Workspace Busy", "Batch Workspace Busy"])

    def test_window_close_during_confirmation_prevents_write(self):
        window = QWidget()
        layout = QVBoxLayout(window)
        layout.addWidget(self.panel)
        self.addCleanup(lambda: None if sip.isdeleted(window) else window.deleteLater())
        window.show()
        seen = []

        def close_window(title, text, details):
            seen.append((text, details))
            window.close()
            return True

        self.panel._workspace_confirmation = close_window
        self.convert(target="xps")
        self.assertIn("explicitly accepts", seen[0][0])
        self.assertIn("WARNING:", seen[0][1])
        self.assertFalse(list(self.output.iterdir()))
        self.assertFalse(self.panel._write_busy)
        self.assertTrue(self.panel._batch_convert_btn.isEnabled())

    def test_worker_close_destroy_and_single_operation(self):
        import src.core.memory_card_batch as backend

        real_preview = backend.preview_batch_conversion
        thread_ids = []
        second = self.module.MemoryCardPanel(AppConfig())
        self.addCleanup(lambda: None if sip.isdeleted(second) else second.deleteLater())
        second_results = []
        second._show_card_result = lambda *args, **kwargs: second_results.append(args)

        def slow_preview(*args):
            thread_ids.append(threading.get_ident())
            time.sleep(0.15)
            return real_preview(*args)

        def close_and_compete():
            second._batch_convert_packages()
            sip.delete(self.panel)

        with patch.object(backend, "preview_batch_conversion", side_effect=slow_preview):
            QTimer.singleShot(30, close_and_compete)
            self.convert()
        self.assertNotEqual(thread_ids[0], threading.get_ident())
        self.assertEqual(second_results[0][0], "Batch Workspace Busy")
        self.assertTrue(sip.isdeleted(self.panel))
        self.assertFalse(list(self.output.iterdir()))

    def test_cancel_between_conversions_preserves_partial_results(self):
        import src.core.memory_card_batch as backend

        other = self.root / "other.psu"
        other.write_bytes(self.package.read_bytes().replace(b"BESLES-TEST", b"BESLES-ALT0"))
        ready, resume = threading.Event(), threading.Event()
        dialog_counts = []
        real_convert = backend.convert_batch

        def delayed_convert(preview, *, allow_metadata_loss, progress, is_cancelled):
            def after_item(item, done, total):
                progress(item, done, total)
                if done == 1:
                    ready.set()
                    resume.wait(5)
            return real_convert(preview, allow_metadata_loss=allow_metadata_loss,
                                progress=after_item, is_cancelled=is_cancelled)

        def cancel_when_ready():
            if not ready.is_set():
                QTimer.singleShot(10, cancel_when_ready)
                return
            dialogs = [widget for widget in self.app.topLevelWidgets()
                       if isinstance(widget, QProgressDialog) and widget.isVisible()]
            dialog_counts.append(len(dialogs))
            if dialogs:
                dialogs[0].canceled.emit()
            resume.set()

        self.panel._workspace_confirmation = lambda *args: True
        with patch.object(backend, "convert_batch", side_effect=delayed_convert):
            QTimer.singleShot(10, cancel_when_ready)
            self.convert([str(self.package), str(other)])
        self.assertEqual(dialog_counts, [1])
        self.assertTrue((self.output / "BESLES-TEST" / "DATA.BIN").is_file())
        self.assertFalse((self.output / "BESLES-ALT0").exists())
        self.assertIn("cancelled", self.results[-1][0][1])
        self.assertIn("succeeded 1/2", self.results[-1][0][1])

    def test_destroy_window_during_write_stops_next_item(self):
        import src.core.memory_card_batch as backend

        other = self.root / "other.psu"
        other.write_bytes(self.package.read_bytes().replace(b"BESLES-TEST", b"BESLES-ALT0"))
        ready, resume = threading.Event(), threading.Event()
        real_convert = backend.convert_batch

        def delayed_convert(preview, *, allow_metadata_loss, progress, is_cancelled):
            def after_item(item, done, total):
                progress(item, done, total)
                if done == 1:
                    ready.set()
                    resume.wait(5)
            return real_convert(preview, allow_metadata_loss=allow_metadata_loss,
                                progress=after_item, is_cancelled=is_cancelled)

        def destroy_when_ready():
            if not ready.is_set():
                QTimer.singleShot(10, destroy_when_ready)
                return
            sip.delete(self.panel)
            resume.set()

        self.panel._workspace_confirmation = lambda *args: True
        with patch.object(backend, "convert_batch", side_effect=delayed_convert):
            QTimer.singleShot(10, destroy_when_ready)
            self.convert([str(self.package), str(other)])
        self.assertTrue(sip.isdeleted(self.panel))
        self.assertTrue((self.output / "BESLES-TEST" / "DATA.BIN").is_file())
        self.assertFalse((self.output / "BESLES-ALT0").exists())
        self.assertEqual(self.results, [])


if __name__ == "__main__":
    unittest.main()
