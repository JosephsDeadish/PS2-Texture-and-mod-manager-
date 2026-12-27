"""Experimental selected-save MOVE workflow for image-card workspaces.

Integration in memcard_panel.py::

    from src.ui.memcard_batch_move import BatchMoveMixin
    class MemoryCardPanel(BatchMoveMixin, BasePanel):
        ...

In ``_batch_save_menu_actions``, inside the existing image-card-only branch,
append ``(self._batch_move_menu_action(selected_count),)`` to ``actions``.
"""

import tempfile
import threading
from pathlib import Path

from PyQt6 import sip
from PyQt6.QtCore import QEvent, QEventLoop, QObject, QThread, Qt, pyqtSignal, pyqtSlot
from PyQt6.QtWidgets import QApplication, QFileDialog, QMessageBox, QProgressDialog

from src.core.memory_card_batch_move import move_batch, prepare_batch_move
from src.core.memory_card_copy import _resolve_card


_active_move = False
_active_workers = set()


class _CloseGuard(QObject):
    def __init__(self, owner, cancelled):
        super().__init__()
        self.cancelled = cancelled
        self.closed = False
        self.targets = [owner]
        window = owner.window()
        if window is not owner:
            self.targets.append(window)
        for target in self.targets:
            target.installEventFilter(self)
            target.destroyed.connect(self.on_destroyed)
        QApplication.instance().aboutToQuit.connect(cancelled.set)

    def eventFilter(self, watched, event):
        if event.type() in (QEvent.Type.Close, QEvent.Type.DeferredDelete):
            self.closed = True
            self.cancelled.set()
        return False

    def on_destroyed(self):
        self.closed = True
        self.cancelled.set()

    def release(self):
        for target in self.targets:
            if not sip.isdeleted(target):
                target.removeEventFilter(self)
                target.destroyed.disconnect(self.on_destroyed)
        QApplication.instance().aboutToQuit.disconnect(self.cancelled.set)


class _MoveWorker(QThread):
    progress = pyqtSignal(object, int, int)

    def __init__(self, operation):
        super().__init__()
        self.operation = operation
        self.result = None
        self.error = None

    def run(self):
        try:
            self.result = self.operation(self.progress.emit)
        except Exception as exc:
            self.error = exc


class _ProgressReceiver(QObject):
    def __init__(self, dialog):
        super().__init__()
        self.dialog = dialog

    @pyqtSlot(object, int, int)
    def update(self, item, completed, total):
        if not sip.isdeleted(self.dialog):
            self.dialog.setLabelText(
                f"{completed}/{total}: {item.save_name} — {item.status}\n"
                "Cancellation stops before the next save; the current save must finish."
            )
            self.dialog.setValue(completed)


def _run_worker(operation, title, count=0, owner=None, cancelled=None):
    """Run one bounded worker while Qt processes events; never abandon it."""
    if _active_workers:
        raise RuntimeError("Another batch MOVE worker is still running.")
    cancelled = cancelled if cancelled is not None else threading.Event()
    dialog = QProgressDialog(
        "Preparing… Cancellation takes effect between saves.", "Cancel", 0, count
    )
    dialog.setWindowTitle(title)
    dialog.setAttribute(Qt.WidgetAttribute.WA_QuitOnClose, False)
    dialog.setWindowModality(Qt.WindowModality.ApplicationModal)
    dialog.setMinimumDuration(0)
    dialog.setAutoClose(False)
    dialog.setAutoReset(False)
    dialog.canceled.connect(cancelled.set)
    if owner is not None:
        owner.destroyed.connect(cancelled.set)
    receiver = _ProgressReceiver(dialog)
    worker = _MoveWorker(lambda progress: operation(cancelled, progress))
    worker.progress.connect(receiver.update)
    loop = QEventLoop()
    worker.finished.connect(loop.quit)
    dialog.show()
    QApplication.instance()._memcard_batch_move_workers = _active_workers
    _active_workers.add(worker)
    try:
        worker.start()
        loop.exec()
    finally:
        # Application shutdown can end the nested event loop before the worker.
        if worker.isRunning():
            cancelled.set()
            worker.wait()
        if owner is not None and not sip.isdeleted(owner):
            owner.destroyed.disconnect(cancelled.set)
        dialog.canceled.disconnect(cancelled.set)
        dialog.close()
        dialog.deleteLater()
        _active_workers.discard(worker)
    if worker.error is not None:
        raise worker.error
    return worker.result, cancelled.is_set()


class BatchMoveMixin:
    """Mixin exposing an opt-in experimental image-card batch MOVE action."""

    def _batch_move_menu_action(self, selected_count):
        return (
            f"Move Selected Saves to Card… ({selected_count}, Experimental)",
            self._move_selected_saves,
        )

    def _move_selected_saves(self):
        global _active_move
        app = QApplication.instance()
        if (getattr(self, "_folder_card", False) or self._write_busy or self._export_busy
                or not self._card_valid or not self._current_card or _active_move
                or getattr(app, "_memcard_batch_move_active", False)
                or getattr(app, "_memcard_existing_batches", None)
                or getattr(app, "_memcard_workspace_guards", None)):
            return
        names = self._selected_save_directories()
        if not names:
            return
        source = self._current_card
        execution_started = False
        cancelled = threading.Event()
        _active_move = True
        app._memcard_batch_move_active = True
        guard = None
        try:
            guard = _CloseGuard(self, cancelled)
            self._write_busy = True
            self._update_save_actions()
            source_capture, was_cancelled = _run_worker(
                lambda cancel, progress: _resolve_card(source), "Checking Source Card",
                cancelled=cancelled,
            )
            if was_cancelled or sip.isdeleted(self):
                return
            source_path, _source_kind, source_identity = source_capture
            if not self._batch_write_selection_matches(source, names):
                raise RuntimeError("Source or selection changed; no move was attempted.")
            destination, _ = QFileDialog.getOpenFileName(
                self, "Move Selected Saves to an Image Card",
                self._last_paths_bucket().get("memcard_copy_card_dir", self.config.memcards_path or ""),
                "Memory Cards (*.ps2 *.mcd *.mc2 *.bin);;All Files (*)",
            )
            if not destination or sip.isdeleted(self):
                return
            if not self._batch_write_selection_matches(source, names):
                raise RuntimeError("Source or selection changed; no move was attempted.")
            # Keep the exported preview alive through confirmation and execution.
            with tempfile.TemporaryDirectory(
                prefix=".ps2mm-batch-move-", dir=str(Path(destination).absolute().parent)
            ) as staging:
                def prepare(cancel, progress):
                    if _resolve_card(source) != source_capture:
                        raise RuntimeError("Source changed while choosing the destination; no move was attempted.")
                    target_capture = _resolve_card(destination)
                    preview = prepare_batch_move(source, names, destination, staging)
                    if (str(source_path) != preview.copy_preview.source_card_path
                            or source_identity != preview.source_identity
                            or str(target_capture[0]) != preview.copy_preview.destination_card_path
                            or target_capture[2] != preview.destination_identity
                            or _resolve_card(source) != source_capture
                            or _resolve_card(destination) != target_capture):
                        raise RuntimeError("A card changed during preview; no move was attempted.")
                    return preview, target_capture

                prepared, was_cancelled = _run_worker(
                    prepare, "Preparing Move Preview", cancelled=guard.cancelled
                )
                if was_cancelled or sip.isdeleted(self):
                    return
                preview, target_capture = prepared
                if not self._batch_write_selection_matches(source, names):
                    raise RuntimeError("Source or selection changed during preview; no move was attempted.")
                conflicts = sum(item.import_preview.replaces_existing for item in preview.items)
                if not self._confirm_batch_write(
                    "Move Selected Saves — Experimental",
                    f"MOVE {len(names)} selected saves from:\n{source}\nTo:\n{destination}\n\n"
                    "Moved saves are deleted from the source after copying and verification. "
                    "This is experimental; close PCSX2. Locks are cooperative and cannot "
                    "exclude external writers.\n"
                    f"Conflicts to skip: {conflicts}; existing saves will NOT be replaced.\n"
                    f"Initial free space: {preview.initial_free_bytes:,} bytes\n"
                    f"Estimated new allocation: {preview.estimated_new_bytes:,} bytes\n"
                    f"{preview.capacity_note}\n\nMove these saves?",
                    "\n\n".join(
                        f"{item.save_name}: "
                        + ("CONFLICT — will be skipped" if item.import_preview.replaces_existing
                           else f"{item.import_preview.total_size_bytes:,} bytes; "
                                f"estimated allocation {item.import_preview.estimated_size_bytes:,} bytes")
                        + "\n" + "\n".join(item.import_preview.metadata_warnings)
                        for item in preview.items
                    ),
                ):
                    return
                if guard.cancelled.is_set() or sip.isdeleted(self):
                    return
                if not self._batch_write_selection_matches(source, names):
                    raise RuntimeError("Source or selection changed after confirmation; no move was attempted.")

                def execute(cancel, progress):
                    if cancel.is_set():
                        raise RuntimeError("Move cancelled before execution; no move was attempted.")
                    if (_resolve_card(source) != source_capture
                            or _resolve_card(destination) != target_capture):
                        raise RuntimeError("A card changed after confirmation; no move was attempted.")
                    return move_batch(
                        preview, confirm=True, replace_save_names=(),
                        is_cancelled=cancel.is_set, progress=progress,
                    )

                execution_started = True
                result, _ = _run_worker(
                    execute, "Moving Selected Saves", len(names),
                    cancelled=guard.cancelled,
                )
            if guard.closed or sip.isdeleted(self):
                return
            refresh_error = ""
            if self._current_card == source:
                try:
                    self._load_saves()
                except Exception as exc:
                    refresh_error = str(exc)
            self._show_batch_move_result(source, destination, result)
            if refresh_error and not sip.isdeleted(self):
                self._show_card_result("Card Refresh Failed", refresh_error, failed=True)
        except Exception as exc:
            if not sip.isdeleted(self) and (guard is None or not guard.closed):
                message = str(exc)
                if execution_started:
                    message += (
                        f"\n\nMove outcome may be partial or uncertain. Inspect both cards:\n"
                        f"{source}\n{destination}\nand their backups and recovery records before retrying."
                    )
                self._show_card_result("Batch Save Move Stopped", message, failed=True)
        finally:
            if guard is not None:
                guard.release()
            _active_move = False
            app._memcard_batch_move_active = False
            if not sip.isdeleted(self):
                self._write_busy = False
                self._update_save_actions()

    def _show_batch_move_result(self, source, destination, result):
        moved = sum(item.status == "moved" for item in result.items)
        box = QMessageBox(self)
        box.setWindowTitle("Selected Save Move Results")
        box.setTextFormat(Qt.TextFormat.PlainText)
        box.setIcon(
            QMessageBox.Icon.Information
            if moved == len(result.items) and not result.stop_reason else QMessageBox.Icon.Warning
        )
        box.setText(
            f"Moved {moved} of {len(result.items)} selected save(s).\n"
            f"Source: {source}\nDestination: {destination}\n"
            f"Stop reason: {result.stop_reason or 'finished'}\n{result.error}\n\n"
            "The batch is not atomic. An uncertain item may have modified either card. "
            "Inspect both cards, the recovery record and all backups before retrying; "
            "keep the backups and verify compatibility in PCSX2."
        )
        box.setDetailedText("\n\n".join(
            f"{item.save_name}: {item.status}\n"
            f"Destination backup: {item.destination_backup or '(none returned)'}\n"
            f"Source backup: {item.source_backup or '(none returned)'}\n"
            f"Deletion backup: {item.deletion_backup or '(none returned)'}\n"
            f"Recovery record: {item.recovery_record or '(none returned)'}"
            + (f"\nError: {item.error}" if item.error else "")
            for item in result.items
        ))
        box.exec()
        self.emit_status(f"Selected Save Move: moved {moved}/{len(result.items)} saves.")
