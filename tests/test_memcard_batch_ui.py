"""Real Qt tests for selected-save folder batch backups."""

import os
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import patch

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PyQt6.QtCore import QPoint, QTimer
from PyQt6.QtWidgets import QApplication, QFileDialog, QInputDialog, QMenu, QMessageBox
from mymc_py.builder import build_card

from src.core.memory_card_folder import inspect_folder_memory_card
from src.models.mod import AppConfig
from src.ui import memcard_batch_existing as batch
from tests.test_memcard_psu_ui import _load_real_memcard_panel
from tests.test_memory_card_folder import _superblock


class BatchSaveUiTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])
        cls.module = _load_real_memcard_panel(cls)

    def setUp(self):
        work = tempfile.TemporaryDirectory(dir=os.getcwd())
        self.addCleanup(work.cleanup)
        self.root = Path(work.name)
        self.card = self.root / "source.ps2"
        for name in ("SAVE-A", "SAVE-B", "SAVE-C"):
            folder = self.root / "saves" / name
            folder.mkdir(parents=True)
            (folder / "DATA").write_bytes(name.encode() * 100)
        build_card(str(self.root / "saves"), str(self.card), size_mb=8)
        self.original_card = self.card.read_bytes()
        config = patch.object(self.module, "save_config")
        config.start()
        self.addCleanup(config.stop)
        self.panel = self.module.MemoryCardPanel(AppConfig())
        self.addCleanup(self.panel.deleteLater)
        self.addCleanup(self.panel.close)
        self.panel._current_card = str(self.card)
        self.panel._load_saves()
        self.panel._saves_list.setCurrentRow(0)
        for index in range(self.panel._saves_list.count()):
            self.panel._saves_list.item(index).setSelected(True)
        self.names = self.panel._selected_save_directories()
        self.destination = self.root / "backups"
        self.destination.mkdir()
        self.results = []
        self.panel._show_batch_export_result = lambda card, dest, results: self.results.append(
            (card, dest, list(results))
        )

    def run_batch(self, chooser=None):
        with patch.object(
            QFileDialog, "getExistingDirectory",
            side_effect=chooser if chooser else None,
            return_value=str(self.destination),
        ):
            self.panel._export_selected_save_folders()
        self.assertFalse(self.panel._export_busy)

    def statuses(self):
        return [status for _, status, _ in self.results[-1][2]]

    def cancel_after_first_worker_item(self):
        ready = threading.Event()
        release = threading.Event()
        timer = QTimer()
        timer.setInterval(5)

        def cancel():
            if not ready.is_set():
                return
            timer.stop()
            state = getattr(self.app, "_memcard_existing_batches", {}).get(id(self.panel))
            if state is not None:
                state.cancel()
            release.set()

        def wait_for_cancel():
            ready.set()
            if not release.wait(10):
                raise RuntimeError("The GUI did not process the cancellation request.")

        timer.timeout.connect(cancel)
        timer.start()
        self.addCleanup(timer.stop)
        self.addCleanup(release.set)
        return wait_for_cancel

    def test_real_batch_partial_failure_and_no_overwrites(self):
        conflict = self.destination / self.names[1]
        conflict.mkdir()
        (conflict / "keep").write_bytes(b"existing backup")
        self.run_batch()
        self.assertEqual(self.statuses(), ["Exported", "Failed", "Exported"])
        self.assertEqual((conflict / "keep").read_bytes(), b"existing backup")
        for name in (self.names[0], self.names[2]):
            self.assertEqual((self.destination / name / "DATA").read_bytes(), name.encode() * 100)
            self.assertTrue((self.destination / name / ".ps2mm-save-metadata.json").is_file())
        self.assertEqual(self.card.read_bytes(), self.original_card)
        self.run_batch()
        self.assertEqual(self.statuses(), ["Failed"] * 3)

    def test_context_menu_and_single_save_actions(self):
        self.assertFalse(self.panel._export_folder_btn.isEnabled())
        with patch.object(QMenu, "exec") as execute:
            self.panel._show_batch_save_menu(QPoint(0, 0))
        execute.assert_called_once()
        self.panel._saves_list.clearSelection()
        self.panel._saves_list.item(0).setSelected(True)
        self.assertTrue(self.panel._export_folder_btn.isEnabled())
        with patch.object(QFileDialog, "getExistingDirectory", return_value=str(self.destination)), \
                patch.object(self.module.QMessageBox, "information"):
            self.panel._export_save_folder()
        self.assertTrue((self.destination / self.names[0] / "DATA").is_file())

    def test_only_selected_visible_saves_are_exported(self):
        self.panel._saves_list.item(1).setSelected(False)
        self.run_batch()
        self.assertEqual([name for name, _, _ in self.results[-1][2]],
                         [self.names[0], self.names[2]])
        self.assertFalse((self.destination / self.names[1]).exists())

    def test_menu_extension_and_busy_guard(self):
        menus = []

        def inspect_menu(menu, *args):
            menus.append([(action.text(), action.isEnabled()) for action in menu.actions()])

        actions = (("Additional batch action", lambda: None),)
        with patch.object(self.panel, "_batch_save_menu_actions", return_value=actions), \
                patch.object(QMenu, "exec", inspect_menu):
            self.panel._show_batch_save_menu(QPoint(0, 0))
            self.panel._write_busy = True
            self.panel._show_batch_save_menu(QPoint(0, 0))
        self.assertEqual(menus, [[("Additional batch action", True)],
                                 [("Additional batch action", False)]])
        with patch.object(QFileDialog, "getExistingDirectory") as chooser:
            self.panel._export_selected_save_folders()
        chooser.assert_not_called()
        self.panel._write_busy = False

    def test_source_change_in_folder_chooser_stops_every_item(self):
        def choose(*args):
            with self.card.open("ab") as stream:
                stream.write(b"changed")
            return str(self.destination)

        with patch.object(batch, "export_save_directory") as exporter:
            self.run_batch(choose)
        exporter.assert_not_called()
        self.assertEqual(self.statuses(), ["Stopped"] * 3)
        self.assertEqual(list(self.destination.iterdir()), [])

    def test_selection_change_in_folder_chooser_is_rejected(self):
        def choose(*args):
            self.panel._saves_list.item(1).setSelected(False)
            return str(self.destination)

        with patch.object(batch, "export_save_directory") as exporter:
            self.run_batch(choose)
        exporter.assert_not_called()
        self.assertEqual(self.statuses(), ["Stopped"] * 3)

    def test_card_switch_in_folder_chooser_is_rejected(self):
        def choose(*args):
            self.panel._current_card = str(self.root / "other.ps2")
            return str(self.destination)

        with patch.object(batch, "export_save_directory") as exporter:
            self.run_batch(choose)
        exporter.assert_not_called()
        self.assertEqual(self.statuses(), ["Stopped"] * 3)
        self.assertEqual(self.card.read_bytes(), self.original_card)

    def test_cancel_chooser_does_not_export_or_show_results(self):
        with patch.object(QFileDialog, "getExistingDirectory", return_value=""), \
                patch.object(batch, "export_save_directory") as exporter:
            self.panel._export_selected_save_folders()
        exporter.assert_not_called()
        self.assertEqual(self.results, [])
        self.assertFalse(self.panel._export_busy)

    def test_cancellation_keeps_completed_backup_and_marks_remaining(self):
        wait_for_cancel = self.cancel_after_first_worker_item()
        original_exporter = batch.export_save_directory

        def export(*args):
            path = original_exporter(*args)
            wait_for_cancel()
            return path

        with patch.object(batch, "export_save_directory", side_effect=export) as exporter:
            self.run_batch()
        self.assertEqual(exporter.call_count, 1)
        self.assertEqual(self.statuses(), ["Exported", "Cancelled", "Cancelled"])
        self.assertEqual(self.card.read_bytes(), self.original_card)
        self.assertTrue((self.destination / self.names[0] / "DATA").is_file())
        self.assertFalse((self.destination / self.names[1]).exists())

    def test_source_change_after_export_stops_and_flags_output(self):
        original_exporter = batch.export_save_directory

        def export(*args):
            path = original_exporter(*args)
            with self.card.open("ab") as stream:
                stream.write(b"changed")
            return path

        with patch.object(batch, "export_save_directory", side_effect=export) as exporter:
            self.run_batch()
        self.assertEqual(exporter.call_count, 1)
        self.assertEqual(self.statuses(), ["Needs verification", "Stopped", "Stopped"])
        self.assertTrue((self.destination / self.names[0] / "DATA").is_file())

    def test_destination_replacement_stops_remaining_exports(self):
        original_exporter = batch.export_save_directory

        def export(*args):
            path = original_exporter(*args)
            self.destination.rename(self.root / "original-backups")
            self.destination.mkdir()
            return path

        with patch.object(batch, "export_save_directory", side_effect=export) as exporter:
            self.run_batch()
        self.assertEqual(exporter.call_count, 1)
        self.assertEqual(self.statuses(), ["Needs verification", "Stopped", "Stopped"])
        self.assertEqual(list(self.destination.iterdir()), [])

    def test_symlink_destination_is_rejected(self):
        link = self.root / "linked"
        link.symlink_to(self.destination, target_is_directory=True)
        with patch.object(QFileDialog, "getExistingDirectory", return_value=str(link)), \
                patch.object(batch, "export_save_directory") as exporter:
            self.panel._export_selected_save_folders()
        exporter.assert_not_called()
        self.assertEqual(self.statuses(), ["Stopped"] * 3)
        self.assertFalse(self.panel._export_busy)


class BatchWriteUiTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        BatchSaveUiTests.setUpClass.__func__(cls)

    def setUp(self):
        BatchSaveUiTests.setUp(self)
        self.write_results = []
        self.errors = []
        self.prompts = []
        self._response_timers = []
        self._response_errors = []
        self.addCleanup(self.finish_responses)
        self.panel._show_batch_write_result = (
            lambda title, source, destination, result:
            self.write_results.append((title, source, destination, result))
        )
        self.panel._show_card_result = lambda *args, **kwargs: self.errors.append((args, kwargs))

    def finish_responses(self):
        for timer in self._response_timers:
            timer.stop()
        if self._response_errors:
            raise self._response_errors[0]

    def respond(self, answer, before=None):
        timer = QTimer()
        self._response_timers.append(timer)

        def callback():
            box = self.app.activeModalWidget()
            if not isinstance(box, QMessageBox):
                return
            timer.stop()
            try:
                self.prompts.append((box.text(), box.detailedText(),
                                     box.standardButton(box.defaultButton())))
                if before:
                    before()
            except Exception as exc:
                self._response_errors.append(exc)
            finally:
                box.done(answer)
        timer.timeout.connect(callback)
        timer.start(5)

    def destination_card(self, *, conflict=False):
        destination = self.root / "destination.ps2"
        saves = self.root / "target-saves"
        keep = saves / "KEEP"
        keep.mkdir(parents=True)
        (keep / "DATA").write_bytes(b"keep me")
        if conflict:
            save = saves / self.names[0]
            save.mkdir()
            (save / "DATA").write_bytes(b"existing target save")
        build_card(str(saves), str(destination), size_mb=8)
        return destination

    def test_create_new_image_has_default_no_and_verified_saves(self):
        from PyQt6.QtWidgets import QInputDialog
        from src.core.memory_card_backend import inspect_memory_card

        destination = self.root / "resized.ps2"
        self.respond(QMessageBox.StandardButton.Yes)
        with patch.object(QInputDialog, "getItem", side_effect=[
                ("New PS2 image card", True), ("Selected card only", True),
                ("8 MiB", True)]), \
                patch.object(QFileDialog, "getSaveFileName", return_value=(str(destination), "")), \
                patch.object(QMessageBox, "information") as notice:
            self.panel._convert_card_btn.click()
        self.assertEqual(self.errors, [])
        self.assertEqual(self.prompts[-1][2], QMessageBox.StandardButton.No)
        self.assertIn("Estimated new allocation", self.prompts[-1][0])
        self.assertEqual({save.dir_name for save in inspect_memory_card(destination).saves},
                         set(self.names))
        self.assertEqual(self.card.read_bytes(), self.original_card)
        self.assertTrue(notice.called)

    @unittest.skipIf(sys.platform == "darwin", "Folder-card writes need a verified backend.")
    def test_convert_action_imports_into_formatted_folder_card_with_explicit_confirmation(self):
        destination = self.root / "folder-card"
        destination.mkdir()
        (destination / "_pcsx2_superblock").write_bytes(_superblock())
        self.respond(QMessageBox.StandardButton.Yes)

        with patch.object(
            QInputDialog, "getItem",
            return_value=("Existing formatted PCSX2 folder card", True),
        ), patch.object(
            QFileDialog, "getExistingDirectory", return_value=str(destination),
        ):
            self.panel._convert_card_btn.click()

        self.assertEqual(len(self.errors), 1)
        self.assertIn("Conversion outcome: completed", self.errors[-1][0][1])
        self.assertEqual(self.prompts[-1][2], QMessageBox.StandardButton.No)
        self.assertIn("Existing save IDs are explicitly skipped", self.prompts[-1][0])
        self.assertIn("Close PCSX2 before continuing", self.prompts[-1][0])
        self.assertEqual(
            {save.name for save in inspect_folder_memory_card(destination).saves},
            set(self.names),
        )
        self.assertIn("Verified backup:", self.errors[-1][0][1])
        self.assertFalse(self.panel._write_busy)

    def test_delete_decline_defaults_to_no_and_writes_nothing(self):
        self.respond(self.module.QMessageBox.StandardButton.No)
        with patch.object(batch, "delete_batch") as deleter:
            self.panel._delete_selected_saves()
        deleter.assert_not_called()
        self.assertEqual(self.card.read_bytes(), self.original_card)
        self.assertEqual(self.prompts[-1][2], self.module.QMessageBox.StandardButton.No)
        self.assertIn("not atomic", self.prompts[-1][0])
        self.assertTrue(all(name in self.prompts[-1][1] for name in self.names))
        self.assertFalse(self.panel._write_busy)
        self.assertEqual(self.write_results, [])

    @unittest.skipIf(
        sys.platform == "darwin",
        "Batch deletion requires the verified image-card exchange backend.",
    )
    def test_real_batch_delete_reports_each_backup_and_preserves_unselected_save(self):
        from src.core.memory_card_backend import inspect_memory_card

        self.panel._saves_list.item(2).setSelected(False)
        self.respond(self.module.QMessageBox.StandardButton.Yes)
        self.panel._delete_selected_saves()
        result = self.write_results[-1][3]
        self.assertEqual([item.status for item in result.items], ["deleted", "deleted"])
        self.assertEqual([save.dir_name for save in inspect_memory_card(self.card).saves],
                         [self.names[2]])
        self.assertEqual(Path(result.items[0].backup_path).read_bytes(), self.original_card)
        self.assertTrue(Path(result.items[1].backup_path).is_file())
        self.assertEqual(self.panel._saves_list.count(), 1)
        self.assertFalse(self.panel._write_busy)

    def test_delete_selection_change_after_confirmation_aborts(self):
        self.respond(
            self.module.QMessageBox.StandardButton.Yes,
            lambda: self.panel._saves_list.item(1).setSelected(False),
        )
        with patch.object(batch, "delete_batch") as deleter:
            self.panel._delete_selected_saves()
        deleter.assert_not_called()
        self.assertIn("changed after confirmation", self.errors[-1][0][1])
        self.assertEqual(self.card.read_bytes(), self.original_card)

    @unittest.skipIf(
        sys.platform == "darwin",
        "Batch deletion requires the verified image-card exchange backend.",
    )
    def test_delete_cancellation_between_items_retains_completed_backup(self):
        self.respond(self.module.QMessageBox.StandardButton.Yes)
        wait_for_cancel = BatchSaveUiTests.cancel_after_first_worker_item(self)
        original = batch.delete_batch

        def delete(preview, *, confirm, is_cancelled, on_progress):
            def progress(item):
                on_progress(item)
                wait_for_cancel()
            return original(preview, confirm=confirm, is_cancelled=is_cancelled,
                            on_progress=progress)

        with patch.object(batch, "delete_batch", side_effect=delete):
            self.panel._delete_selected_saves()
        result = self.write_results[-1][3]
        self.assertEqual([item.status for item in result.items], ["deleted", "cancelled", "cancelled"])
        self.assertEqual(result.stop_reason, "cancelled")
        self.assertTrue(Path(result.items[0].backup_path).is_file())
        self.assertEqual(self.panel._saves_list.count(), 2)

    def test_copy_decline_defaults_to_no_and_cleans_staging(self):
        destination = self.destination_card()
        before = destination.read_bytes()
        self.respond(self.module.QMessageBox.StandardButton.No)
        with patch.object(QFileDialog, "getOpenFileName", return_value=(str(destination), "")), \
                patch.object(batch, "copy_batch") as copier:
            self.panel._copy_selected_saves()
        copier.assert_not_called()
        self.assertEqual(destination.read_bytes(), before)
        self.assertEqual(self.card.read_bytes(), self.original_card)
        self.assertEqual(self.prompts[-1][2], self.module.QMessageBox.StandardButton.No)
        self.assertIn("NOT be replaced", self.prompts[-1][0])
        self.assertEqual(list(self.root.glob(".ps2mm-batch-copy-*")), [])
        self.assertFalse(self.panel._write_busy)

    def test_real_batch_copy_skips_conflict_and_reports_verified_backups(self):
        from src.core.memory_card_backend import inspect_memory_card

        destination = self.destination_card(conflict=True)
        before = destination.read_bytes()
        self.respond(self.module.QMessageBox.StandardButton.Yes)
        with patch.object(QFileDialog, "getOpenFileName", return_value=(str(destination), "")):
            self.panel._copy_selected_saves()
        self.assertEqual(self.errors, [])
        result = self.write_results[-1][3]
        self.assertEqual([item.status for item in result.items], ["skipped", "copied", "copied"])
        self.assertIn("CONFLICT", self.prompts[-1][1])
        self.assertEqual(Path(result.items[1].backup_path).read_bytes(), before)
        self.assertTrue(Path(result.items[2].backup_path).is_file())
        self.assertEqual({save.dir_name for save in inspect_memory_card(destination).saves},
                         {"KEEP", *self.names})
        self.assertEqual(self.card.read_bytes(), self.original_card)
        self.assertEqual(list(self.root.glob(".ps2mm-batch-copy-*")), [])

    def test_copy_card_change_after_confirmation_aborts(self):
        destination = self.destination_card()

        def change():
            with destination.open("ab") as stream:
                stream.write(b"changed")

        self.respond(self.module.QMessageBox.StandardButton.Yes, change)
        with patch.object(QFileDialog, "getOpenFileName", return_value=(str(destination), "")), \
                patch.object(batch, "copy_batch") as copier:
            self.panel._copy_selected_saves()
        copier.assert_not_called()
        self.assertIn("changed after confirmation", self.errors[-1][0][1])
        self.assertEqual(list(self.root.glob(".ps2mm-batch-copy-*")), [])

    def test_partial_uncertain_result_is_shown_without_claiming_success(self):
        from src.core.memory_card_batch_copy import BatchCopyItemResult, BatchCopyResult

        result = BatchCopyResult(
            (BatchCopyItemResult("SAVE-A", "uncertain", "/recovery/card.ps2", "verification failed"),
             BatchCopyItemResult("SAVE-B", "skipped", error="not attempted")),
            "failure", "verification failed",
        )
        self.respond(self.module.QMessageBox.StandardButton.Ok)
        self.module.MemoryCardPanel._show_batch_write_result(
            self.panel, "Copy Results", str(self.card), "destination.ps2", result,
        )
        text, details, _ = self.prompts[-1]
        self.assertIn("Completed 0 of 2", text)
        self.assertIn("may have modified", text)
        self.assertIn("uncertain", details)
        self.assertIn("/recovery/card.ps2", details)
        self.assertIn("verification failed", details)

    def test_folder_guards_hide_write_actions_and_block_both_handlers(self):
        self.panel._folder_card = True
        with patch.object(self.module, "folder_card_write_support", return_value=(False, "unsupported")):
            actions = self.panel._batch_save_menu_actions(3)
            self.assertEqual(actions, ())
        with patch.object(self.module, "folder_card_write_support", return_value=(False, "unsupported")), \
                patch.object(batch, "prepare_batch_delete") as preview_delete, \
                patch.object(QFileDialog, "getOpenFileName") as chooser:
            self.panel._delete_selected_saves()
            self.panel._copy_selected_saves()
        preview_delete.assert_not_called()
        chooser.assert_not_called()
        self.assertEqual(self.card.read_bytes(), self.original_card)


if __name__ == "__main__":
    unittest.main()
