"""Synthetic-card, offscreen tests of the opt-in existing batch mixin."""

import os
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import patch

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PyQt6 import sip
from PyQt6.QtCore import QCoreApplication, QEvent, QThread, QTimer
from PyQt6.QtWidgets import QApplication, QFileDialog, QProgressDialog, QWidget
from mymc_py.builder import build_card

from src.core.memory_card_backend import inspect_memory_card
from src.models.mod import AppConfig
from src.ui import memcard_batch_existing as batch
from tests.test_memcard_psu_ui import _load_real_memcard_panel


@unittest.skipIf(
    sys.platform == "darwin",
    "Batch deletion requires the verified image-card exchange backend.",
)
class ExistingBatchAsyncTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])
        cls.app.setQuitOnLastWindowClosed(False)
        cls.module = _load_real_memcard_panel(cls)
        cls.panel_type = cls.module.MemoryCardPanel
        if not issubclass(cls.panel_type, batch.ExistingBatchMixin):
            cls.panel_type = type("AsyncPanel", (batch.ExistingBatchMixin, cls.panel_type), {})

    def setUp(self):
        work = tempfile.TemporaryDirectory(dir=os.getcwd())
        self.addCleanup(work.cleanup)
        self.root = Path(work.name)
        for name in ("SAVE-A", "SAVE-B", "SAVE-C"):
            folder = self.root / "saves" / name
            folder.mkdir(parents=True)
            (folder / "DATA").write_bytes(name.encode() * 100)
        self.card = self.root / "source.ps2"
        build_card(str(self.root / "saves"), str(self.card), size_mb=8)
        self.original = self.card.read_bytes()
        config = patch.object(self.module, "save_config")
        config.start()
        self.addCleanup(config.stop)
        self.panel = self.panel_type(AppConfig())
        self.addCleanup(self.cleanup_panel)
        self.panel._current_card = str(self.card)
        self.panel._load_saves()
        for index in range(self.panel._saves_list.count()):
            self.panel._saves_list.item(index).setSelected(True)
        self.names = tuple(self.panel._selected_save_directories())
        self.destination = self.root / "backups"
        self.destination.mkdir()
        self.results = []
        self.errors = []
        self.panel._show_batch_export_result = lambda *args: self.record(*args)
        self.panel._show_batch_write_result = lambda *args: self.record(*args)
        self.panel._show_card_result = lambda *args, **kwargs: self.errors.append(args)
        self.panel._confirm_batch_write = lambda *args: True

    def cleanup_panel(self):
        if not sip.isdeleted(self.panel):
            self.panel.close()
            self.panel.deleteLater()
        QCoreApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)
        self.assertEqual(getattr(self.app, "_memcard_existing_batches", {}), {})

    def record(self, *args):
        self.assertIs(QThread.currentThread(), self.app.thread())
        self.results.append(args)

    def export(self):
        with patch.object(QFileDialog, "getExistingDirectory", return_value=str(self.destination)):
            self.panel._export_selected_save_folders()

    def target_card(self, conflict=False):
        target = self.root / "target.ps2"
        saves = self.root / "target-saves"
        keep = saves / "KEEP"
        keep.mkdir(parents=True)
        (keep / "DATA").write_bytes(b"keep")
        if conflict:
            folder = saves / self.names[0]
            folder.mkdir()
            (folder / "DATA").write_bytes(b"existing")
        build_card(str(saves), str(target), size_mb=8)
        return target

    def test_real_export_no_overwrites_partial_failure(self):
        (self.destination / self.names[1]).mkdir()
        (self.destination / self.names[1] / "keep").write_bytes(b"keep")
        self.export()
        self.assertEqual(self.errors, [])
        self.assertEqual([row[1] for row in self.results[-1][2]],
                         ["Exported", "Failed", "Exported"])
        self.assertEqual((self.destination / self.names[1] / "keep").read_bytes(), b"keep")
        self.assertTrue((self.destination / self.names[0] / ".ps2mm-save-metadata.json").is_file())
        self.assertEqual(self.card.read_bytes(), self.original)
        self.assertFalse(self.panel._export_busy)

    def test_real_copy_conflict_skip_verified_backups_and_cleanup(self):
        target = self.target_card(conflict=True)
        original_target = target.read_bytes()
        with patch.object(QFileDialog, "getOpenFileName", return_value=(str(target), "")):
            self.panel._copy_selected_saves()
        self.assertEqual(self.errors, [])
        result = self.results[-1][3]
        self.assertEqual([item.status for item in result.items], ["skipped", "copied", "copied"])
        self.assertEqual(Path(result.items[1].backup_path).read_bytes(), original_target)
        self.assertEqual({save.dir_name for save in inspect_memory_card(target).saves},
                         {"KEEP", *self.names})
        self.assertEqual(self.card.read_bytes(), self.original)
        self.assertEqual(list(self.root.glob(".ps2mm-batch-copy-*")), [])

    def test_real_delete_frozen_subset_and_backups(self):
        self.panel._saves_list.item(2).setSelected(False)
        self.panel._delete_selected_saves()
        self.assertEqual(self.errors, [])
        result = self.results[-1][3]
        self.assertEqual([item.status for item in result.items], ["deleted", "deleted"])
        self.assertEqual(Path(result.items[0].backup_path).read_bytes(), self.original)
        self.assertEqual([save.dir_name for save in inspect_memory_card(self.card).saves],
                         [self.names[2]])
        self.assertFalse(self.panel._write_busy)

    def test_confirmation_selection_change_and_card_change_prevent_writes(self):
        def confirm(*args):
            self.panel._saves_list.item(1).setSelected(False)
            return True

        self.panel._confirm_batch_write = confirm
        with patch.object(batch, "delete_batch") as writer:
            self.panel._delete_selected_saves()
        writer.assert_not_called()
        self.assertIn("changed after confirmation", self.errors[-1][1])
        target = self.target_card()

        def change_card(*args):
            with target.open("ab") as stream:
                stream.write(b"changed")
            return True

        self.panel._confirm_batch_write = change_card
        with patch.object(QFileDialog, "getOpenFileName", return_value=(str(target), "")), \
                patch.object(batch, "copy_batch") as writer:
            self.panel._copy_selected_saves()
        writer.assert_not_called()
        self.assertEqual(self.card.read_bytes(), self.original)
        self.assertEqual(list(self.root.glob(".ps2mm-batch-copy-*")), [])

    def test_export_source_or_destination_change_flags_output_and_stops(self):
        original_exporter = batch.export_save_directory

        def export(*args):
            output = original_exporter(*args)
            self.destination.rename(self.root / "original-backups")
            self.destination.mkdir()
            return output

        with patch.object(batch, "export_save_directory", side_effect=export) as exporter:
            self.export()
        self.assertEqual(exporter.call_count, 1)
        self.assertEqual([row[1] for row in self.results[-1][2]],
                         ["Needs verification", "Stopped", "Stopped"])

    def test_source_changes_after_export_flags_completed_output(self):
        original_exporter = batch.export_save_directory

        def export(*args):
            output = original_exporter(*args)
            with self.card.open("ab") as stream:
                stream.write(b"external writer")
            return output

        with patch.object(batch, "export_save_directory", side_effect=export) as exporter:
            self.export()
        self.assertEqual(exporter.call_count, 1)
        self.assertEqual([row[1] for row in self.results[-1][2]],
                         ["Needs verification", "Stopped", "Stopped"])
        self.assertTrue((self.destination / self.names[0] / "DATA").is_file())

    def test_linked_destination_and_chooser_selection_change_stop_all(self):
        linked = self.root / "linked"
        linked.symlink_to(self.destination, target_is_directory=True)
        with patch.object(QFileDialog, "getExistingDirectory", return_value=str(linked)), \
                patch.object(batch, "export_save_directory") as exporter:
            self.panel._export_selected_save_folders()
        exporter.assert_not_called()
        self.assertEqual([row[1] for row in self.results[-1][2]], ["Stopped"] * 3)

        def choose(*args):
            self.panel._saves_list.item(1).setSelected(False)
            return str(self.destination)

        with patch.object(QFileDialog, "getExistingDirectory", side_effect=choose), \
                patch.object(batch, "export_save_directory") as exporter:
            self.panel._export_selected_save_folders()
        exporter.assert_not_called()
        self.assertEqual([row[0] for row in self.results[-1][2]], list(self.names))

    def test_cancel_preview_does_not_confirm_or_write(self):
        entered = threading.Event()
        release = threading.Event()
        original_prepare = batch.prepare_batch_delete
        timer = QTimer()
        timer.setInterval(1)

        def tick():
            if entered.is_set():
                timer.stop()
                self.app._memcard_existing_batches[id(self.panel)].cancel()
                release.set()

        def prepare(*args):
            self.assertIsNot(QThread.currentThread(), self.app.thread())
            entered.set()
            if not release.wait(10):
                raise RuntimeError("GUI timer did not release preview")
            return original_prepare(*args)

        timer.timeout.connect(tick)
        timer.start()
        try:
            with patch.object(batch, "prepare_batch_delete", side_effect=prepare), \
                    patch.object(self.panel, "_confirm_batch_write") as confirm, \
                    patch.object(batch, "delete_batch") as writer:
                self.panel._delete_selected_saves()
            confirm.assert_not_called()
            writer.assert_not_called()
        finally:
            release.set()
            timer.stop()
        self.assertEqual(self.card.read_bytes(), self.original)
        self.assertFalse(self.panel._write_busy)

    def test_exception_after_execution_started_warns_of_uncertain_outcome(self):
        target = self.target_card()
        recovery = self.root / "backup.ps2"
        recovery.write_bytes(target.read_bytes())
        with patch.object(QFileDialog, "getOpenFileName", return_value=(str(target), "")), \
                patch.object(batch, "copy_batch", side_effect=RuntimeError("verification failed")):
            self.panel._copy_selected_saves()
        self.assertIn("partial or uncertain", self.errors[-1][1])
        self.assertIn(str(target), self.errors[-1][1])
        self.assertTrue(recovery.is_file())
        self.assertEqual(list(self.root.glob(".ps2mm-batch-copy-*")), [])

    def test_panel_close_during_delete_finishes_save_and_retains_backup(self):
        from src.core import memory_card_batch_delete as deletion

        entered = threading.Event()
        release = threading.Event()
        original_delete = deletion.delete_single_save
        backups = []
        timer = QTimer()
        timer.setInterval(1)

        def tick():
            if entered.is_set():
                timer.stop()
                state = self.app._memcard_existing_batches[id(self.panel)]
                self.panel.close()
                self.assertTrue(self.panel._write_busy)
                self.assertTrue(state.worker.isRunning())
                release.set()

        def delete(*args, **kwargs):
            self.assertIsNot(QThread.currentThread(), self.app.thread())
            entered.set()
            if not release.wait(10):
                raise RuntimeError("GUI timer did not release write")
            backup = original_delete(*args, **kwargs)
            backups.append(backup)
            return backup

        timer.timeout.connect(tick)
        timer.start()
        try:
            with patch.object(deletion, "delete_single_save", side_effect=delete) as writer:
                self.panel._delete_selected_saves()
            self.assertEqual(writer.call_count, 1)
        finally:
            release.set()
            timer.stop()
        self.assertEqual(Path(backups[0]).read_bytes(), self.original)
        self.assertEqual(len(inspect_memory_card(self.card).saves), 2)
        self.assertEqual(self.results, [])
        self.assertFalse(self.panel._write_busy)

    def slow_operation(self, action):
        """Hold one real save until a GUI timer performs a lifetime action."""
        entered = threading.Event()
        released = threading.Event()
        calls = []
        original_exporter = batch.export_save_directory
        timer = QTimer()
        timer.setInterval(1)
        gui_ticks = []

        def tick():
            gui_ticks.append(1)
            if not entered.is_set():
                return
            timer.stop()
            registry = self.app._memcard_existing_batches
            state = registry[id(self.panel)]
            self.assertTrue(state.worker.isRunning())
            self.assertTrue(self.panel._export_busy)
            action(state)
            self.assertIn(id(self.panel), registry)
            released.set()

        def export(*args):
            calls.append(args)
            self.assertIsNot(QThread.currentThread(), self.app.thread())
            entered.set()
            if not released.wait(10):
                raise RuntimeError("GUI timer did not release worker")
            return original_exporter(*args)

        timer.timeout.connect(tick)
        timer.start()
        try:
            with patch.object(batch, "export_save_directory", side_effect=export):
                self.export()
        finally:
            released.set()
            timer.stop()
        self.assertTrue(gui_ticks)
        return calls

    def test_cancel_between_saves_keeps_completed_output_and_gui_ticks(self):
        calls = self.slow_operation(lambda state: state.dialog.canceled.emit())
        self.assertEqual(len(calls), 1)
        self.assertEqual([row[1] for row in self.results[-1][2]],
                         ["Exported", "Cancelled", "Cancelled"])
        self.assertTrue((self.destination / self.names[0] / "DATA").is_file())

    def test_execution_uses_frozen_names_not_live_selection(self):
        calls = self.slow_operation(lambda state: self.panel._saves_list.clearSelection())
        self.assertEqual([args[1] for args in calls], list(self.names))
        self.assertEqual([row[1] for row in self.results[-1][2]], ["Exported"] * 3)

    def test_dialog_close_waits_for_current_save(self):
        calls = self.slow_operation(lambda state: state.dialog.close())
        self.assertEqual(len(calls), 1)
        self.assertEqual([row[1] for row in self.results[-1][2]],
                         ["Exported", "Cancelled", "Cancelled"])

    def test_dialog_destroy_cancels_and_discards_queued_progress(self):
        def destroy(state):
            dialog = state.dialog
            dialog.deleteLater()
            QCoreApplication.sendPostedEvents(dialog, QEvent.Type.DeferredDelete)
            self.assertTrue(sip.isdeleted(dialog))
            state.update((self.names[0], "Exported", ""), 1, 3)

        self.assertEqual(len(self.slow_operation(destroy)), 1)
        self.assertEqual([row[1] for row in self.results[-1][2]],
                         ["Exported", "Cancelled", "Cancelled"])

    def test_application_shutdown_keeps_current_save_and_worker_alive(self):
        calls = self.slow_operation(lambda state: self.app.aboutToQuit.emit())
        self.assertEqual(len(calls), 1)
        self.assertTrue((self.destination / self.names[0] / "DATA").is_file())
        self.assertEqual(self.results, [])

    def test_panel_destroy_retains_worker_and_never_updates_deleted_ui(self):
        def destroy(state):
            self.panel.deleteLater()
            QCoreApplication.sendPostedEvents(self.panel, QEvent.Type.DeferredDelete)
            self.assertTrue(sip.isdeleted(self.panel))
            self.assertTrue(state.worker.isRunning())
            state.update((self.names[0], "Exported", ""), 1, 3)

        calls = self.slow_operation(destroy)
        self.assertEqual(len(calls), 1)
        self.assertEqual(self.results, [])
        self.assertEqual(self.errors, [])
        self.assertTrue((self.destination / self.names[0] / "DATA").is_file())

    def test_window_close_cancels_without_abandoning_worker(self):
        window = QWidget()
        self.panel.setParent(window)
        try:
            calls = self.slow_operation(lambda state: window.close())
            self.assertEqual(len(calls), 1)
            self.assertEqual(self.results, [])
            self.assertFalse(self.panel._export_busy)
        finally:
            self.panel.setParent(None)
            window.deleteLater()

    def test_busy_and_registry_prevent_reentrant_operation(self):
        def reenter(state):
            with patch.object(QFileDialog, "getOpenFileName") as chooser:
                self.panel._copy_selected_saves()
            chooser.assert_not_called()
            # Registry remains authoritative even if outside code resets flags.
            self.panel._export_busy = False
            with patch.object(QFileDialog, "getExistingDirectory") as chooser:
                self.panel._export_selected_save_folders()
            chooser.assert_not_called()
            state.cancel()

        self.assertEqual(len(self.slow_operation(reenter)), 1)

    def test_global_reservation_excludes_a_second_panel(self):
        other = self.panel_type(AppConfig())
        other._current_card = str(self.card)
        other._card_valid = True
        other._selected_save_directories = lambda: self.names

        def reenter(state):
            with patch.object(QFileDialog, "getExistingDirectory") as chooser:
                other._export_selected_save_folders()
            chooser.assert_not_called()
            state.cancel()

        try:
            self.assertEqual(len(self.slow_operation(reenter)), 1)
        finally:
            other.close()
            other.deleteLater()

    def test_workspace_reservation_blocks_existing_workflows(self):
        with patch.object(self.app, "_memcard_workspace_guards", {object()}, create=True), \
                patch.object(QFileDialog, "getExistingDirectory") as chooser:
            self.panel._export_selected_save_folders()
        chooser.assert_not_called()


if __name__ == "__main__":
    unittest.main()
