"""Offscreen integration tests for the opt-in workspace batch MOVE action."""

import os
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import patch

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PyQt6 import sip
from PyQt6.QtCore import QPoint, QTimer, Qt
from PyQt6.QtWidgets import QApplication, QFileDialog, QMenu, QMessageBox, QProgressDialog, QWidget
from mymc_py.builder import build_card

from src.core.memory_card import create_formatted_memcard
from src.core.memory_card_backend import inspect_memory_card
from src.core.memory_card_batch_move import BatchMoveItemResult, BatchMoveResult
from src.models.mod import AppConfig
from src.ui import memcard_batch_move as workflow
from tests.test_memcard_psu_ui import _load_real_memcard_panel


@unittest.skipIf(
    sys.platform == "darwin",
    "Batch move UI writes require a verified memory-card transaction backend.",
)
class BatchMoveUiTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])
        cls.panel_module = _load_real_memcard_panel(cls)
        cls.Panel = cls.panel_module.MemoryCardPanel

    def setUp(self):
        work = tempfile.TemporaryDirectory(dir=os.getcwd(), prefix=".batch-move-ui-test-")
        self.addCleanup(work.cleanup)
        self.root = Path(work.name)
        saves = self.root / "saves"
        for name in ("SAVE-A", "SAVE-B", "KEEP"):
            folder = saves / name
            folder.mkdir(parents=True)
            (folder / "DATA").write_bytes(name.encode() * 100)
        self.source = self.root / "source.ps2"
        self.destination = self.root / "destination.ps2"
        build_card(str(saves), str(self.source), size_mb=8)
        create_formatted_memcard(str(self.destination), 8)
        self.config_patch = patch.object(self.panel_module, "save_config")
        self.config_patch.start()
        self.addCleanup(self.config_patch.stop)
        self.panel = self.Panel(AppConfig())
        def cleanup_panel():
            if not sip.isdeleted(self.panel):
                self.panel.close()
                self.panel.deleteLater()

        self.addCleanup(cleanup_panel)
        self.panel._current_card = str(self.source)
        self.panel._load_saves()
        self.panel._saves_list.setCurrentRow(0)
        for i in range(self.panel._saves_list.count()):
            item = self.panel._saves_list.item(i)
            item.setSelected(item.data(Qt.ItemDataRole.UserRole) != "KEEP")
        self.names = self.panel._selected_save_directories()
        self.results = []
        self.errors = []
        self.prompts = []
        self.panel._show_batch_move_result = lambda *args: self.results.append(args)
        self.panel._show_card_result = lambda *args, **kwargs: self.errors.append(args)

    def run_move(self, confirm=True, chooser=None):
        def answer(title, text, details):
            self.prompts.append((title, text, details))
            return confirm

        with patch.object(self.panel, "_confirm_batch_write", side_effect=answer), \
                patch.object(QFileDialog, "getOpenFileName",
                             side_effect=chooser or (lambda *args: (str(self.destination), ""))):
            self.panel._move_selected_saves()
        self.assertFalse(self.panel._write_busy)
        self.assertEqual(list(self.root.glob(".ps2mm-batch-move-*")), [])

    def test_decline_preview_is_non_destructive_and_identifies_selection(self):
        before_source = self.source.read_bytes()
        before_destination = self.destination.read_bytes()
        with patch.object(workflow, "move_batch") as move:
            self.run_move(confirm=False)
        move.assert_not_called()
        self.assertEqual(self.source.read_bytes(), before_source)
        self.assertEqual(self.destination.read_bytes(), before_destination)
        self.assertIn("deleted from the source", self.prompts[0][1])
        self.assertIn("NOT be replaced", self.prompts[0][1])
        self.assertTrue(all(name in self.prompts[0][2] for name in self.names))

    def test_panel_context_menu_runs_move_and_folder_card_hides_it(self):
        labels = []

        def trigger(menu, *args):
            actions = menu.actions()
            labels.extend(action.text() for action in actions)
            next(action for action in actions if action.text().startswith("Move Selected")).trigger()

        with patch.object(QMenu, "exec", trigger), \
                patch.object(QFileDialog, "getOpenFileName", return_value=(str(self.destination), "")), \
                patch.object(self.panel, "_confirm_batch_write", return_value=False) as confirm, \
                patch.object(workflow, "move_batch") as move:
            self.panel._show_batch_save_menu(QPoint())
        self.assertTrue(any("Move Selected" in label for label in labels))
        self.assertIn("Move Selected Saves", confirm.call_args.args[0])
        move.assert_not_called()
        self.panel._folder_card = True
        self.assertFalse(any("Move Selected" in label
                             for label, _ in self.panel._batch_save_menu_actions(len(self.names))))

    def test_real_move_skips_conflict_and_retains_recovery_paths(self):
        saves = self.root / "target"
        conflict = saves / self.names[0]
        conflict.mkdir(parents=True)
        (conflict / "DATA").write_bytes(b"existing")
        self.destination.unlink()
        build_card(str(saves), str(self.destination), size_mb=8)
        self.run_move()
        self.assertEqual(self.errors, [])
        result = self.results[0][2]
        self.assertEqual([item.status for item in result.items], ["skipped", "moved"])
        self.assertIn("CONFLICT", self.prompts[0][2])
        moved = result.items[1]
        for path in (moved.destination_backup, moved.source_backup,
                     moved.deletion_backup, moved.recovery_record):
            self.assertTrue(Path(path).is_file(), path)
        self.assertEqual({save.dir_name for save in inspect_memory_card(self.source).saves},
                         {"KEEP", self.names[0]})
        self.assertEqual({save.dir_name for save in inspect_memory_card(self.destination).saves},
                         set(self.names))

    def test_source_change_during_chooser_stops(self):
        def choose(*args):
            with self.source.open("ab") as stream:
                stream.write(b"changed")
            return str(self.destination), ""

        with patch.object(workflow, "move_batch") as move:
            self.run_move(chooser=choose)
        move.assert_not_called()
        self.assertIn("Source changed", self.errors[-1][1])

    def test_target_change_after_confirmation_stops(self):
        def confirm(*args):
            with self.destination.open("ab") as stream:
                stream.write(b"changed")
            return True

        with patch.object(self.panel, "_confirm_batch_write", side_effect=confirm), \
                patch.object(QFileDialog, "getOpenFileName", return_value=(str(self.destination), "")), \
                patch.object(workflow, "move_batch") as move:
            self.panel._move_selected_saves()
        move.assert_not_called()
        self.assertIn("changed after confirmation", self.errors[-1][1])
        self.assertFalse(self.panel._write_busy)
        self.assertEqual(list(self.root.glob(".ps2mm-batch-move-*")), [])

    def test_selection_change_after_confirmation_stops(self):
        def confirm(*args):
            self.panel._saves_list.clearSelection()
            return True

        with patch.object(self.panel, "_confirm_batch_write", side_effect=confirm), \
                patch.object(QFileDialog, "getOpenFileName", return_value=(str(self.destination), "")), \
                patch.object(workflow, "move_batch") as move:
            self.panel._move_selected_saves()
        move.assert_not_called()
        self.assertIn("selection changed", self.errors[-1][1])
        self.assertFalse(self.panel._write_busy)

    def test_cancel_between_real_moves_keeps_result_and_journal(self):
        delivered = threading.Event()
        original_move = workflow.move_batch

        def move(preview, **kwargs):
            progress = kwargs["progress"]

            def synchronize(item, completed, total):
                progress(item, completed, total)
                self.assertTrue(delivered.wait(30))

            kwargs["progress"] = synchronize
            return original_move(preview, **kwargs)

        timer = QTimer()

        def cancel():
            for widget in self.app.topLevelWidgets():
                if isinstance(widget, QProgressDialog) and widget.labelText().startswith("1/"):
                    widget.canceled.emit()
                    delivered.set()
                    timer.stop()

        timer.timeout.connect(cancel)
        timer.start(10)
        self.addCleanup(timer.stop)
        with patch.object(workflow, "move_batch", side_effect=move):
            self.run_move()
        result = self.results[0][2]
        self.assertEqual([item.status for item in result.items], ["moved", "cancelled"])
        self.assertEqual(result.stop_reason, "cancelled")
        self.assertTrue(Path(result.items[0].recovery_record).is_file())
        self.assertEqual(self.panel._saves_list.count(), 2)

    def test_folder_and_busy_guards(self):
        self.panel._folder_card = True
        with patch.object(workflow, "_run_worker") as worker:
            self.panel._move_selected_saves()
            self.panel._folder_card = False
            self.panel._write_busy = True
            self.panel._move_selected_saves()
        worker.assert_not_called()

    def test_other_workspace_reservations_block_move(self):
        for attribute, value in (("_memcard_existing_batches", {1: object()}),
                                 ("_memcard_workspace_guards", {object()})):
            with self.subTest(attribute=attribute), \
                    patch.object(self.app, attribute, value, create=True), \
                    patch.object(workflow, "_run_worker") as worker:
                self.panel._move_selected_saves()
                worker.assert_not_called()

    def test_real_confirmation_defaults_to_no(self):
        answers = []

        def reject():
            box = self.app.activeModalWidget()
            answers.append(box.standardButton(box.defaultButton()))
            box.done(QMessageBox.StandardButton.No)

        with patch.object(QFileDialog, "getOpenFileName", return_value=(str(self.destination), "")), \
                patch.object(workflow, "move_batch") as move:
            # Confirmation occurs after asynchronous preview, so schedule on entry.
            original = self.panel._confirm_batch_write

            def confirm(*args):
                QTimer.singleShot(0, reject)
                return original(*args)

            with patch.object(self.panel, "_confirm_batch_write", side_effect=confirm):
                self.panel._move_selected_saves()
        move.assert_not_called()
        self.assertEqual(answers, [QMessageBox.StandardButton.No])

    def test_uncertain_results_display_all_recovery_paths(self):
        result = BatchMoveResult((
            BatchMoveItemResult("SAVE-A", "uncertain", "dst-backup", "src-backup",
                                "delete-backup", "journal", "failed verification"),
            BatchMoveItemResult("SAVE-B", "skipped", error="not attempted"),
        ), "failure", "failed verification")
        boxes = []

        def inspect():
            box = self.app.activeModalWidget()
            boxes.append((box.text(), box.detailedText()))
            box.accept()

        QTimer.singleShot(0, inspect)
        self.Panel._show_batch_move_result(self.panel, str(self.source), str(self.destination), result)
        self.assertIn("Moved 0 of 2", boxes[0][0])
        self.assertIn("uncertain", boxes[0][0])
        for text in ("dst-backup", "src-backup", "delete-backup", "journal", "not attempted"):
            self.assertIn(text, boxes[0][1])

    def test_worker_stays_responsive_and_cancels_when_owner_destroyed(self):
        owner = QWidget()
        timer_fired = []

        def destroy():
            timer_fired.append(True)
            owner.deleteLater()

        QTimer.singleShot(10, destroy)
        result, cancelled = workflow._run_worker(
            lambda event, progress: event.wait(5), "Testing", owner=owner
        )
        self.assertTrue(timer_fired)
        self.assertTrue(result)
        self.assertTrue(cancelled)

    def test_closing_window_cancels_worker_and_blocks_another_panel(self):
        window = QWidget()
        self.panel.setParent(window)
        self.addCleanup(window.deleteLater)
        other = self.Panel(AppConfig())
        self.addCleanup(other.deleteLater)
        other._current_card = str(self.source)
        other._load_saves()
        other._saves_list.setCurrentRow(0)
        other._show_card_result = lambda *args, **kwargs: None
        entered = threading.Event()
        other_attempted = []

        def move(preview, **kwargs):
            entered.set()
            for _ in range(1000):
                if kwargs["is_cancelled"]():
                    break
                threading.Event().wait(0.01)
            else:
                raise RuntimeError("close did not cancel worker")
            kwargs["progress"](BatchMoveItemResult(self.names[0], "cancelled"), 1, len(self.names))
            return BatchMoveResult(tuple(
                BatchMoveItemResult(name, "cancelled") for name in self.names
            ), "cancelled")

        timer = QTimer()

        def close_and_retry():
            if not entered.is_set():
                return
            other_attempted.append(len(workflow._active_workers))
            other_attempted.append(self.app._memcard_batch_move_active)
            window.close()
            other._move_selected_saves()
            timer.stop()

        timer.timeout.connect(close_and_retry)
        timer.start(10)
        self.addCleanup(timer.stop)
        with patch.object(workflow, "move_batch", side_effect=move) as mover:
            self.run_move()
        self.assertEqual(other_attempted, [1, True])
        mover.assert_called_once()
        self.assertEqual(self.results, [])
        self.assertFalse(workflow._active_workers)
        self.assertFalse(workflow._active_move)
        self.assertFalse(self.app._memcard_batch_move_active)

    def test_destroying_panel_during_move_waits_for_worker_without_ui_callbacks(self):
        entered = threading.Event()

        def move(preview, **kwargs):
            entered.set()
            for _ in range(1000):
                if kwargs["is_cancelled"]():
                    break
                threading.Event().wait(0.01)
            else:
                raise RuntimeError("destruction did not cancel worker")
            kwargs["progress"](BatchMoveItemResult(self.names[0], "cancelled"), 1, len(self.names))
            return BatchMoveResult(tuple(
                BatchMoveItemResult(name, "cancelled") for name in self.names
            ), "cancelled")

        timer = QTimer()

        def destroy():
            if entered.is_set():
                self.panel.deleteLater()
                timer.stop()

        timer.timeout.connect(destroy)
        timer.start(10)
        self.addCleanup(timer.stop)
        with patch.object(workflow, "move_batch", side_effect=move), \
                patch.object(self.panel, "_confirm_batch_write", return_value=True), \
                patch.object(QFileDialog, "getOpenFileName", return_value=(str(self.destination), "")):
            self.panel._move_selected_saves()
        self.assertTrue(sip.isdeleted(self.panel))
        self.assertEqual(self.results, [])
        self.assertEqual(self.errors, [])
        self.assertFalse(workflow._active_workers)
        self.assertFalse(workflow._active_move)
        self.assertEqual(list(self.root.glob(".ps2mm-batch-move-*")), [])


if __name__ == "__main__":
    unittest.main()
