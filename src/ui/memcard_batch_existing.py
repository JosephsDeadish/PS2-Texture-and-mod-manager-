"""Background versions of the existing selected-save workflows.

Integration (no constructor changes required)::

    from src.ui.memcard_batch_existing import ExistingBatchMixin
    class MemoryCardPanel(ExistingBatchMixin, BasePanel):
        ...

Put this mixin before bases defining the same three action handlers. Existing
menu bindings, confirmation/result dialogs and single-save actions are retained.
Only pure-data operations run on the worker; panel helpers run on the GUI thread.
"""

import stat
import tempfile
from pathlib import Path
from threading import Event

from PyQt6 import sip
from PyQt6.QtCore import QEvent, QEventLoop, QObject, Qt, pyqtSlot
from PyQt6.QtWidgets import (
    QAbstractItemView, QApplication, QDialog, QDialogButtonBox, QFileDialog,
    QInputDialog, QLabel, QListWidget, QListWidgetItem, QMessageBox,
    QProgressDialog, QPushButton, QVBoxLayout,
)

from src.core.memory_card import card_file_identity, discover_memcards, export_save_directory
from src.core.memory_card_batch_copy import copy_batch, prepare_batch_copy
from src.core.memory_card_copy import _resolve_card
from src.core.memory_card_conversion import (
    convert_card, convert_image_to_folder, prepare_card_conversion,
    prepare_image_to_folder,
)
from src.core.memory_card_batch_delete import delete_batch, prepare_batch_delete
from src.core.memory_card_folder import (
    export_folder_save_directory, inspect_folder_memory_card,
)
from src.core.memory_card_folder_write import (
    delete_folder_save, folder_save_identity, folder_save_recovery_preview,
    restore_folder_save,
)
from src.core.folder_card_fs_transaction import folder_card_write_support
from src.ui.memcard_batch_worker import BatchWorker


def _export_identity(card, folder):
    if not folder:
        return card_file_identity(card)
    inspection = inspect_folder_memory_card(card)
    root = Path(card)
    identities = []
    for path in [root, *sorted(root.rglob("*"))]:
        info = path.lstat()
        if _linked(path, info):
            raise RuntimeError("Folder card contains a linked entry.")
        if stat.S_ISREG(info.st_mode):
            identity = card_file_identity(str(path))
        elif stat.S_ISDIR(info.st_mode):
            identity = (info.st_dev, info.st_ino, info.st_mtime_ns, info.st_ctime_ns)
        else:
            raise RuntimeError("Folder card contains an unsupported entry.")
        identities.append((str(path.relative_to(root)), identity))
    return inspection, tuple(identities)


def _linked(path, info):
    return path.is_symlink() or (
        getattr(info, "st_file_attributes", 0)
        & getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x400)
    )


def _destination_identity(destination):
    root = Path(destination)
    info = root.lstat()
    if not stat.S_ISDIR(info.st_mode) or _linked(root, info):
        raise RuntimeError("Destination must be a regular, non-linked directory.")
    return info.st_dev, info.st_ino


def _export_folders(card, names, folder, identity, destination, root_identity,
                    cancelled, progress):
    """Preserve complete outputs, marking uncertain outputs instead of retrying."""
    exporter = export_folder_save_directory if folder else export_save_directory
    results = []

    def check():
        if _export_identity(card, folder) != identity:
            raise RuntimeError("Source card changed; remaining exports were stopped.")
        if _destination_identity(destination) != root_identity:
            raise RuntimeError("Destination changed; remaining exports were stopped.")

    for index, name in enumerate(names):
        if cancelled():
            results.extend((rest, "Cancelled", "") for rest in names[index:])
            break
        try:
            check()
        except Exception as exc:
            results.extend((rest, "Stopped", str(exc)) for rest in names[index:])
            break
        try:
            exported = exporter(card, name, destination)
        except Exception as exc:
            results.append((name, "Failed", str(exc)))
        else:
            try:
                check()
            except Exception as exc:
                results.append((name, "Needs verification", f"{exported}\n{exc}"))
                results.extend((rest, "Stopped", str(exc)) for rest in names[index + 1:])
                break
            results.append((name, "Exported", exported))
        progress(results[-1], len(results), len(names))
    return results


class _BatchLifetime(QObject):
    """App-owned reservation: survives panel destruction until every worker stops."""

    def __init__(self, owner, registry):
        super().__init__(QApplication.instance())
        self.key = id(owner)
        self.registry = registry
        self.cancelled = Event()
        self.closed = False
        self.worker = None
        self.dialog = None
        self.watched = [owner]
        window = owner.window()
        if window is not owner:
            self.watched.append(window)
        for widget in self.watched:
            widget.installEventFilter(self)
            widget.destroyed.connect(self.owner_destroyed)

    @pyqtSlot()
    def owner_destroyed(self):
        self.closed = True
        self.cancel()

    @pyqtSlot()
    def cancel(self):
        self.cancelled.set()
        if self.worker is not None:
            self.worker.cancel_event.set()

    def eventFilter(self, watched, event):
        if event.type() in (QEvent.Type.Close, QEvent.Type.DeferredDelete):
            self.owner_destroyed()
        return False

    @pyqtSlot(object, int, int)
    def update(self, item, completed, total):
        dialog = self.dialog
        if self.closed or dialog is None or sip.isdeleted(dialog):
            return
        if isinstance(item, tuple):
            name, status, detail = item
        else:
            name, status = item.save_name, item.status
            detail = f"Backup: {item.backup_path or '(none returned)'}"
        dialog.setLabelText(
            f"{completed}/{total}: {name} — {status}\n{detail}\n"
            "Cancellation stops between complete saves; keep all backups."
        )
        dialog.setValue(completed)

    def phase(self, title, count, operation):
        if self.cancelled.is_set():
            return None
        worker = BatchWorker(operation)
        # Both app-owned state and this stack retain the parentless QThread.
        self.worker = worker
        dialog = QProgressDialog(
            "Working in the background. Cancellation stops between complete saves.",
            "Cancel", 0, count,
        )
        self.dialog = dialog
        dialog.setWindowTitle(title)
        dialog.setWindowModality(Qt.WindowModality.ApplicationModal)
        dialog.setMinimumDuration(0)
        dialog.setAutoClose(False)
        dialog.setAutoReset(False)
        dialog.canceled.connect(self.cancel)
        dialog.destroyed.connect(self.cancel)
        worker.progress.connect(self.update, Qt.ConnectionType.QueuedConnection)
        loop = QEventLoop()
        worker.finished.connect(loop.quit)
        app = QApplication.instance()
        app.aboutToQuit.connect(self.owner_destroyed)
        dialog.show()
        worker.start()
        try:
            loop.exec()
        finally:
            # Shutdown may exit nested loops early. Never abandon/terminate a
            # write in flight or let its QThread wrapper be garbage collected.
            if worker.isRunning():
                self.cancel()
            worker.wait()
            app.aboutToQuit.disconnect(self.owner_destroyed)
            self.dialog = None
            if not sip.isdeleted(dialog):
                dialog.canceled.disconnect(self.cancel)
                dialog.destroyed.disconnect(self.cancel)
                dialog.close()
                dialog.deleteLater()
            self.worker = None
            worker.deleteLater()
        if worker.error is not None:
            raise worker.error
        return worker.result

    def release(self):
        assert self.worker is None
        for widget in self.watched:
            if not sip.isdeleted(widget):
                widget.removeEventFilter(self)
                widget.destroyed.disconnect(self.owner_destroyed)
        self.registry.pop(self.key, None)
        self.deleteLater()


class ExistingBatchMixin:
    """One bounded worker at a time, with frozen selections and GUI-only hooks."""

    def _existing_batch(
        self, writing, action, *, single=False, folder_writes=False,
        allow_empty_folder_selection=False, allow_folder_source=False,
        save_names=None,
    ):
        if (self._write_busy or self._export_busy or not self._card_valid
                or not self._current_card
                or (writing and getattr(self, "_folder_card", False)
                    and not folder_writes and not allow_folder_source)):
            return
        save = self._selected_save() if single else None
        names = (
            (save.dir_name,) if save is not None else
            tuple(save_names) if save_names is not None else
            () if single else tuple(self._selected_save_directories())
        )
        if not names and not allow_empty_folder_selection:
            return
        app = QApplication.instance()
        registry = getattr(app, "_memcard_existing_batches", None)
        if registry is None:
            registry = app._memcard_existing_batches = {}
        if (registry or getattr(app, "_memcard_workspace_guards", None)
                or getattr(app, "_memcard_batch_move_active", False)):
            return
        state = _BatchLifetime(self, registry)
        registry[id(self)] = state
        busy = "_write_busy" if writing else "_export_busy"
        setattr(self, busy, True)
        card = self._current_card
        try:
            self._update_save_actions()
            action(state, card, names)
        finally:
            try:
                if not sip.isdeleted(self):
                    setattr(self, busy, False)
                    if not state.closed:
                        self._update_save_actions()
            finally:
                state.release()

    def _existing_matches(self, state, card, names, folder=False, *, single=False):
        save = self._selected_save() if single and not sip.isdeleted(self) else None
        all_names = tuple(
            item.dir_name for item in getattr(self, "_all_saves", ())
        )
        all_saves_match = bool(all_names) and names == all_names
        selection_matches = (
            save is not None and (save.dir_name,) == names if single
            else tuple(item.dir_name for item in self._all_saves) == names
            if all_saves_match else tuple(self._selected_save_directories()) == names
        )
        return (
            not state.closed and not sip.isdeleted(self)
            and self._current_card == card and self._card_valid
            and getattr(self, "_folder_card", False) == folder
            and selection_matches
        )

    def _existing_write_error(self, state, title, exc, started, cards, *, folder_card=False):
        if state.closed or sip.isdeleted(self):
            return
        text = str(exc)
        if started:
            if folder_card:
                text += (
                    "\n\nOutcome may be partial or uncertain. Preserve the original save, "
                    "recovery journal and all verified backups for examination:\n" + cards
                )
            else:
                text += (
                    "\n\nBatch outcome may be partial or uncertain. Inspect the cards "
                    "and all full-card backups before retrying:\n" + cards
                )
        self._show_card_result(title, text, failed=True)

    def _delete_selected_saves(self):
        self._existing_batch(True, self._existing_delete)

    def _delete_selected_folder_save(self):
        self._existing_batch(
            True, self._existing_folder_delete, single=True, folder_writes=True,
        )

    def _delete_selected_folder_saves(self):
        self._existing_batch(
            True, self._existing_folder_delete_batch, folder_writes=True,
        )

    def _existing_folder_delete_batch(self, state, card, names):
        started = False
        try:
            identities = state.phase(
                "Verifying Selected Folder-Card Saves",
                0,
                lambda cancel, progress: tuple(
                    folder_save_identity(card, name) for name in names
                ),
            )
            if identities is None or state.cancelled.is_set():
                return
            supported, reason = folder_card_write_support(card)
            if not supported:
                raise RuntimeError(reason)
            if not self._existing_matches(state, card, names, folder=True):
                raise RuntimeError("Card or selection changed; no deletion was attempted.")
            if not self._confirm_batch_write(
                "Delete Selected Folder-Card Saves — Experimental",
                f"Delete {len(names)} selected saves from:\n{card}\n\n"
                "Each save is deleted as a separate transaction with its own verified raw "
                "save, extracted backup, prior index and recovery journal. The batch is "
                "not atomic; cancellation takes effect between saves. Close PCSX2 and "
                "all other writers first. Continue?",
                "\n".join(
                    f"{identity.save_name}: SHA-256 {identity.tree_sha256}"
                    for identity in identities
                ),
                folder_card=True,
            ):
                return
            if not self._existing_matches(state, card, names, folder=True):
                raise RuntimeError(
                    "Card or selection changed after confirmation; no deletion was attempted."
                )
            confirmed = state.phase(
                "Revalidating Selected Folder-Card Saves",
                0,
                lambda cancel, progress: tuple(
                    folder_save_identity(card, name) for name in names
                ),
            )
            if state.cancelled.is_set():
                return
            if confirmed != identities:
                raise RuntimeError(
                    "Card, selected save, or root index changed after confirmation; "
                    "no deletion was attempted."
                )

            def execute(cancel, progress):
                outcomes = []
                expected_index = identities[0].card_index_sha256
                for index, expected in enumerate(identities):
                    if cancel():
                        outcomes.extend(
                            (remaining.save_name, "Cancelled", "")
                            for remaining in identities[index:]
                        )
                        break
                    transaction_started = False
                    try:
                        current = folder_save_identity(card, expected.save_name)
                        if (
                            current.card_path != expected.card_path
                            or current.card_device != expected.card_device
                            or current.card_inode != expected.card_inode
                            or current.superblock_sha256 != expected.superblock_sha256
                            or current.save_name != expected.save_name
                            or current.source_relative_path != expected.source_relative_path
                            or current.save_device != expected.save_device
                            or current.save_inode != expected.save_inode
                            or current.tree_sha256 != expected.tree_sha256
                            or current.card_index_sha256 != expected_index
                        ):
                            raise RuntimeError(
                                "Card, save, or expected index state changed; "
                                "remaining saves were not deleted."
                            )
                        transaction_started = True
                        result = delete_folder_save(
                            card, expected.save_name, expected_identity=current,
                        )
                        recovery = folder_save_recovery_preview(result.recovery_directory)
                        if (
                            recovery["card_path"] != str(Path(card))
                            or recovery["save_name"] != expected.save_name
                            or recovery["tree_sha256"] != expected.tree_sha256
                            or not recovery["archived_save_present"]
                            or result.backup_sha256 != expected.tree_sha256
                            or result.post_index_sha256 is None
                            and current.card_index_sha256 is not None
                        ):
                            raise RuntimeError(
                                "Deleted save or retained recovery failed verification; "
                                f"preserve recovery directory: {result.recovery_directory}"
                            )
                        expected_index = result.post_index_sha256
                        detail = (
                            f"Recovery: {result.recovery_directory}\n"
                            f"Raw backup: {result.raw_save_backup}\n"
                            f"Extracted backup: {result.extracted_save_backup}\n"
                            f"Verified tree SHA-256: {result.backup_sha256}\n"
                            f"Post-delete index SHA-256: {result.post_index_sha256 or '(index absent)'}"
                        )
                        outcomes.append((expected.save_name, "Deleted", detail))
                    except Exception as exc:
                        outcomes.append((
                            expected.save_name,
                            "Outcome uncertain" if transaction_started else "Stopped",
                            str(exc),
                        ))
                        outcomes.extend(
                            (remaining.save_name, "Stopped", str(exc))
                            for remaining in identities[index + 1:]
                        )
                        progress(outcomes[index], index + 1, len(names))
                        break
                    progress(outcomes[-1], len(outcomes), len(names))
                return outcomes

            started = True
            results = state.phase(
                "Deleting Selected Folder-Card Saves",
                len(names),
                execute,
            )
            if results is None or state.closed:
                return
            if self._current_card == card:
                self._load_saves()
            self._show_folder_batch_delete_result(card, results)
        except Exception as exc:
            self._existing_write_error(
                state,
                "Folder-Card Batch Deletion Stopped",
                exc,
                started,
                card,
                folder_card=True,
            )

    def _show_folder_batch_delete_result(self, card, results):
        deleted = sum(status == "Deleted" for _name, status, _detail in results)
        box = QMessageBox(self)
        box.setWindowTitle("Folder-Card Batch Deletion Results — Experimental")
        box.setTextFormat(Qt.TextFormat.PlainText)
        box.setText(
            f"Deleted {deleted} of {len(results)} selected save(s).\n"
            f"Card: {card}\n\n"
            "Each completed save has its own retained recovery directory. The batch is "
            "not atomic; preserve every recovery path and inspect any uncertain outcome "
            "before retrying. Verify the card in PCSX2 before relying on it."
        )
        box.setIcon(
            QMessageBox.Icon.Information
            if deleted == len(results) and results
            else QMessageBox.Icon.Warning
        )
        box.setDetailedText("\n\n".join(
            f"{name}: {status}\n{detail}" for name, status, detail in results
        ))
        box.exec()
        self.emit_status(
            f"Folder-card batch deletion: deleted {deleted}/{len(results)} saves."
        )

    def _existing_folder_delete(self, state, card, names):
        started = False
        try:
            identity = state.phase(
                "Verifying Folder-Card Save",
                0,
                lambda cancel, progress: folder_save_identity(card, names[0]),
            )
            if state.cancelled.is_set():
                return
            supported, reason = folder_card_write_support(card)
            if not supported:
                raise RuntimeError(reason)
            if not self._existing_matches(state, card, names, folder=True, single=True):
                raise RuntimeError("Card or selection changed; no deletion was attempted.")
            if not self._confirm_batch_write(
                "Delete Folder-Card Save — Experimental",
                f"Move {names[0]} out of the card and retain verified recovery copies:\n"
                f"{card}\n\nClose PCSX2 and all other writers first. Directory-entry "
                "persistence after power loss depends on Windows, the NTFS driver and "
                "storage hardware. Keep the recovery directory. Continue?",
                f"Save tree SHA-256: {identity.tree_sha256}\n"
                "The original save tree, extracted save backup and prior root index are retained.",
                folder_card=True,
            ):
                return
            if not self._existing_matches(state, card, names, folder=True, single=True):
                raise RuntimeError("Card or selection changed after confirmation; no deletion was attempted.")

            def execute(cancel, progress):
                if cancel():
                    raise RuntimeError("Deletion cancelled before the filesystem transaction began.")
                return delete_folder_save(card, names[0], expected_identity=identity)

            started = True
            result = state.phase("Deleting Folder-Card Save", 1, execute)
            if result is None or state.closed:
                return
            self._load_saves()
            self._show_card_result(
                "Folder-Card Save Deleted — Experimental",
                f"Save: {names[0]}\nRecovery directory:\n{result.recovery_directory}\n\n"
                f"Verified raw save tree: {result.backup_sha256}\n"
                f"Extracted backup:\n{result.extracted_save_backup}\n\n"
                "Keep all recovery data. Verify the card in PCSX2 before relying on it.",
            )
        except Exception as exc:
            self._existing_write_error(
                state, "Folder-Card Save Deletion Stopped", exc, started, card,
                folder_card=True,
            )

    def _restore_selected_folder_save(self):
        self._existing_batch(
            True, self._existing_folder_restore, folder_writes=True,
            allow_empty_folder_selection=True,
        )

    def _existing_folder_restore(self, state, card, names):
        started = False
        recovery = ""
        try:
            if len(names) > 1:
                raise RuntimeError(
                    "Select no more than one save before restoring from recovery."
                )
            supported, reason = folder_card_write_support(card)
            if not supported:
                raise RuntimeError(reason)
            recovery = QFileDialog.getExistingDirectory(
                self,
                (f"Select Recovery Directory for {names[0]}" if names
                 else "Select Folder-Card Save Recovery"),
                str(Path(card).parent),
            )
            if not recovery or state.closed:
                return
            preview = state.phase(
                "Verifying Folder-Card Recovery",
                0,
                lambda cancel, progress: folder_save_recovery_preview(recovery),
            )
            if state.cancelled.is_set():
                return
            if (names and preview["save_name"] != names[0]
                    or Path(preview["card_path"]) != Path(card)):
                raise RuntimeError(
                    "Recovery is not for the selected save on this exact card."
                )
            if not preview["archived_save_present"]:
                raise RuntimeError("The verified raw save archive is unavailable.")
            if not self._existing_matches(state, card, names, folder=True):
                raise RuntimeError("Card or selection changed; no restore was attempted.")
            if not self._confirm_batch_write(
                "Restore Folder-Card Save — Experimental",
                f"Restore {preview['save_name']} to:\n{card}\n\nRecovery source:\n{recovery}\n\n"
                "The operation refuses occupied paths or changed card/index state. "
                "Keep the recovery directory after restoration. Continue?",
                f"Verified save tree SHA-256: {preview['tree_sha256']}",
                folder_card=True,
            ):
                return
            if not self._existing_matches(state, card, names, folder=True):
                raise RuntimeError("Card or selection changed after confirmation; no restore was attempted.")

            def execute(cancel, progress):
                if cancel():
                    raise RuntimeError("Restore cancelled before the filesystem transaction began.")
                return restore_folder_save(
                    recovery, expected_save_name=preview["save_name"],
                )

            started = True
            restored = state.phase("Restoring Folder-Card Save", 1, execute)
            if restored is None or state.closed:
                return
            self._load_saves()
            self._show_card_result(
                "Folder-Card Save Restored — Experimental",
                f"Restored save:\n{restored}\n\nRecovery data remains at:\n{recovery}\n\n"
                "Verify the card in PCSX2 before relying on it.",
            )
        except Exception as exc:
            self._existing_write_error(
                state, "Folder-Card Save Restore Stopped", exc, started,
                f"{card}\n{recovery}", folder_card=True,
            )

    def _existing_delete(self, state, card, names):
        started = False
        try:
            preview = state.phase("Preparing Selected Save Deletion", 0,
                                  lambda cancel, progress: prepare_batch_delete(card, names))
            if state.cancelled.is_set():
                return
            if not self._existing_matches(state, card, names):
                raise RuntimeError("Card or selection changed during preview; no deletion was attempted.")
            if not self._confirm_batch_write(
                "Delete Selected Saves — Experimental",
                f"Delete {len(names)} selected saves from:\n{card}\n\n"
                "Deletion cannot be undone without restoring the relevant full-card backup.\n"
                "See details for the exact frozen save IDs. Delete these saves?",
                "\n".join(f"{save.dir_name}: {save.size_bytes:,} bytes" for save in preview.saves),
            ):
                return
            if not self._existing_matches(state, card, names):
                raise RuntimeError("Card or selection changed after confirmation; no deletion was attempted.")

            def execute(cancel, progress):
                if card_file_identity(card) != preview.card_identity:
                    raise RuntimeError("Card changed after confirmation; no deletion was attempted.")
                completed = 0

                def report(item):
                    nonlocal completed
                    completed += 1
                    progress(item, completed, len(names))

                return delete_batch(preview, confirm=True, is_cancelled=cancel, on_progress=report)

            started = True
            result = state.phase("Deleting Selected Saves", len(names), execute)
            if state.closed or result is None:
                return
            if self._current_card == card:
                self._load_saves()
            self._show_batch_write_result("Selected Save Deletion Results", card, "", result)
        except Exception as exc:
            self._existing_write_error(state, "Batch Save Deletion Stopped", exc, started, card)

    def _copy_selected_saves(self):
        self._existing_batch(True, self._existing_copy, allow_folder_source=True)

    def _copy_entire_card(self):
        if not self._card_valid or getattr(self, "_ps1_card", False):
            return
        names = tuple(item.dir_name for item in self._all_saves)
        if not names:
            return
        self._existing_batch(
            True, self._existing_copy, allow_folder_source=True, save_names=names,
        )

    def _convert_cards(self):
        names = tuple(item.dir_name for item in self._all_saves)
        self._existing_batch(
            True, self._convert_to_image, allow_folder_source=True,
            allow_empty_folder_selection=True, save_names=names,
        )

    def _convert_to_image(self, state, source, names):
        folder = getattr(self, "_folder_card", False)
        preview = None
        try:
            destinations = (
                ("New PS2 image card",) if folder
                else ("New PS2 image card", "Existing formatted PCSX2 folder card")
            )
            destination_kind, accepted = QInputDialog.getItem(
                self, "Convert Memory Card", "Destination:",
                destinations, 0, False,
            )
            if not accepted or state.closed:
                return
            if destination_kind == "Existing formatted PCSX2 folder card":
                return self._convert_image_to_folder(state, source, names)
            modes = (
                "Selected card only",
                "Selected card and additional image cards",
                "Selected card and additional PCSX2 folder cards",
                "Selected card and additional image and folder cards",
            )
            mode, accepted = QInputDialog.getItem(
                self, "New Image Card", "Sources:",
                modes, 0, False,
            )
            if not accepted or state.closed:
                return
            sources = [source]
            if mode in (modes[1], modes[3]):
                extra, _ = QFileDialog.getOpenFileNames(
                    self, "Select Additional Image Cards", self.config.memcards_path or "",
                    "PS2 Images (*.ps2 *.mcd *.mc2 *.bin);;All Files (*)",
                )
                if not extra or state.closed:
                    return
                sources.extend(extra)
            if mode in (modes[2], modes[3]):
                extra_folders = self._select_folder_card_sources(exclude=(source,))
                if extra_folders is None or state.closed:
                    return
                sources.extend(extra_folders)
            capacity, accepted = QInputDialog.getItem(
                self, "New Image Card", "Destination capacity:",
                ("8 MiB", "16 MiB", "32 MiB", "64 MiB"), 0, False,
            )
            if not accepted or state.closed:
                return
            size = int(capacity.split()[0])
            destination, _ = QFileDialog.getSaveFileName(
                self, "Create New Image Card", self.config.memcards_path or "",
                "PS2 Image (*.ps2);;All Files (*)",
            )
            if not destination or state.closed:
                return
            if not self._existing_matches(state, source, names, folder):
                raise RuntimeError("Source selection changed; conversion was not prepared.")
            preview = state.phase(
                "Preparing Card Conversion", 0,
                lambda cancel, progress: prepare_card_conversion(
                    tuple(sources), destination, size, cancel=cancel,
                ),
            )
            if preview is None or state.closed:
                return
            if state.cancelled.is_set():
                QMessageBox.information(
                    self, "Conversion Cancelled",
                    f"No destination was published. Recovery retained:\n{preview.recovery_directory}",
                )
                return
            if not self._existing_matches(state, source, names, folder):
                raise RuntimeError(
                    f"Source selection changed. Recovery retained: {preview.recovery_directory}"
                )
            details = "\n\n".join(
                f"{item.path}\nSaves: {', '.join(item.names) or '(none)'}"
                for item in preview.sources
            )
            details += "\n\nDuplicate save IDs: " + (", ".join(preview.conflicts) or "none")
            for item in preview.sources:
                if item.batch:
                    for save in item.batch.items:
                        if save.import_preview.metadata_warnings:
                            details += (f"\n{save.save_name}: "
                                        + "; ".join(save.import_preview.metadata_warnings))
            blocked = bool(preview.conflicts or preview.estimated_bytes > preview.free_bytes)
            summary = (
                f"Create a new {size} MiB image at:\n{preview.destination}\n\n"
                f"Estimated new allocation: {preview.estimated_bytes:,} bytes\n"
                f"Available image allocation: {preview.free_bytes:,} bytes\n"
                "Estimates are not reservations. Duplicate IDs or insufficient estimated "
                "capacity block conversion. Some metadata may be unavailable.\n\n"
                f"Recovery directory: {preview.recovery_directory}\n"
                "Sources are not modified. Close PCSX2 first. Existing destinations are never "
                "replaced. The operation retains staging and per-write backups; cancellation "
                "stops between saves. This is save-level reconstruction, not a byte-identical "
                "card clone. Continue?"
            )
            if blocked:
                QMessageBox.warning(
                    self, "Conversion Blocked",
                    summary + "\n\n" + details,
                )
                return
            if not self._confirm_batch_write("Create New Image — Experimental", summary, details):
                QMessageBox.information(
                    self, "Conversion Cancelled",
                    f"No destination was published. Recovery retained:\n{preview.recovery_directory}",
                )
                return
            if not self._existing_matches(state, source, names, folder):
                raise RuntimeError(
                    f"Source selection changed. Recovery retained: {preview.recovery_directory}"
                )
            result = state.phase(
                "Creating Image Card", sum(len(item.names) for item in preview.sources),
                lambda cancel, progress: convert_card(
                    preview, confirm=True, cancel=cancel, progress=progress,
                ),
            )
            if result and not state.closed:
                QMessageBox.information(
                    self, "Image Card Created",
                    f"Verified image created:\n{result}\n\n"
                    f"Recovery and backups retained:\n{preview.recovery_directory}\n\n"
                    "Verify compatibility in PCSX2 before relying on this image.",
                )
                self.emit_status("Created a verified new image card.")
        except Exception as exc:
            self._existing_write_error(
                state, "Card Conversion Stopped", exc, False,
                preview.recovery_directory if preview else source,
            )

    def _select_folder_card_sources(self, *, exclude=()):
        """Select multiple validated folder-card sources without enabling writes."""
        dialog = QDialog(self)
        dialog.setWindowTitle("Select Additional PCSX2 Folder Cards")
        dialog.setMinimumWidth(560)
        layout = QVBoxLayout(dialog)
        instructions = QLabel(
            "Choose formatted PCSX2 folder cards to include as read-only sources. "
            "Duplicate save IDs across cards block conversion."
        )
        instructions.setWordWrap(True)
        layout.addWidget(instructions)
        cards = QListWidget(dialog)
        cards.setSelectionMode(QAbstractItemView.SelectionMode.ExtendedSelection)
        cards.setAccessibleName("Additional validated folder-card sources")
        layout.addWidget(cards, 1)
        excluded = {str(Path(path).expanduser().absolute()).casefold() for path in exclude}
        listed = set()

        def add_card(path):
            try:
                candidate = Path(path).expanduser().absolute()
                if not candidate.is_dir():
                    return False
                inspection = inspect_folder_memory_card(candidate)
                resolved = inspection.path
                key = str(Path(resolved).absolute()).casefold()
                if key in excluded or key in listed:
                    return False
                item = QListWidgetItem(
                    f"{candidate.name} · {len(inspection.saves)} saves · "
                    f"{inspection.physical_capacity_bytes // (1024 * 1024)} MiB\n{resolved}"
                )
                item.setData(Qt.ItemDataRole.UserRole, resolved)
                item.setToolTip(resolved)
                cards.addItem(item)
                listed.add(key)
                return True
            except (OSError, ValueError, FolderMemoryCardError):
                return False

        try:
            for path in discover_memcards(self.config).cards:
                if Path(path).is_dir():
                    add_card(path)
        except (OSError, ValueError):
            logger.debug("Could not list discovered folder cards", exc_info=True)

        browse_button = QPushButton("Browse and Add Folder Card…")
        layout.addWidget(browse_button)

        def browse():
            path = QFileDialog.getExistingDirectory(
                dialog, "Add Formatted PCSX2 Folder Card",
                self.config.memcards_path or "",
            )
            if path and not add_card(path):
                QMessageBox.information(
                    dialog, "Folder Card Not Added",
                    "The folder is invalid, unsupported, already listed, or is the source card.",
                )

        browse_button.clicked.connect(browse)
        buttons = QDialogButtonBox(
            QDialogButtonBox.StandardButton.Ok | QDialogButtonBox.StandardButton.Cancel,
            parent=dialog,
        )
        buttons.accepted.connect(dialog.accept)
        buttons.rejected.connect(dialog.reject)
        layout.addWidget(buttons)
        if dialog.exec() != QDialog.DialogCode.Accepted:
            return None
        selected = tuple(item.data(Qt.ItemDataRole.UserRole) for item in cards.selectedItems())
        return selected or None

    def _convert_image_to_folder(self, state, source, names):
        preview = None
        try:
            destination = QFileDialog.getExistingDirectory(
                self, "Choose Formatted PCSX2 Folder Card",
                self.config.memcards_path or "",
            )
            if not destination or state.closed:
                return
            if not self._existing_matches(state, source, names, False):
                raise RuntimeError("Source selection changed; conversion was not prepared.")
            preview = state.phase(
                "Preparing Image-to-Folder Conversion", len(names),
                lambda cancel, progress: prepare_image_to_folder(
                    source, destination, cancel=cancel, progress=progress,
                ),
            )
            if preview is None or state.closed:
                return
            if state.cancelled.is_set():
                QMessageBox.information(
                    self, "Conversion Cancelled",
                    f"No saves were imported. Recovery retained:\n{preview.recovery_directory}",
                )
                return
            if not self._existing_matches(state, source, names, False):
                raise RuntimeError(
                    f"Source selection changed. Recovery retained: {preview.recovery_directory}"
                )
            details = []
            for item in preview.items:
                status = (
                    "will be skipped; existing destination save is never replaced"
                    if item.save_name in preview.conflicts else "ready"
                )
                details.append(f"{item.save_name}: {status}")
                details.extend(
                    f"  Metadata: {warning}"
                    for warning in item.import_preview.metadata_warnings
                )
            blocked = preview.estimated_bytes > preview.free_bytes
            summary = (
                f"Import {len(preview.items) - len(preview.conflicts)} save(s) from:\n"
                f"{preview.source}\n\nInto this existing formatted PCSX2 folder card:\n"
                f"{preview.destination}\n\n"
                f"Estimated allocation: {preview.estimated_bytes:,} bytes\n"
                f"Currently available: {preview.free_bytes:,} bytes\n"
                "Capacity is an estimate, not a reservation; each save is revalidated. "
                "Existing save IDs are explicitly skipped, never replaced. The source image "
                "is preserved. This is save-level reconstruction, not a byte-identical card "
                "clone. Each imported save gets a verified card backup and recovery journal; "
                "the batch is sequential and may be partial if interrupted. "
                f"\n\n{preview.write_support_notice}\n\n"
                "Close PCSX2 before continuing. Keep all recovery data. Continue?"
            )
            if blocked:
                QMessageBox.warning(
                    self, "Conversion Blocked", summary + "\n\n" + "\n".join(details),
                )
                return
            if not self._confirm_batch_write(
                "Import Image Saves to Folder Card — Experimental",
                summary, "\n".join(details), folder_card=True,
            ):
                return
            if not self._existing_matches(state, source, names, False):
                raise RuntimeError(
                    f"Source selection changed. Recovery retained: {preview.recovery_directory}"
                )
            result = state.phase(
                "Importing Saves to Folder Card", len(preview.items),
                lambda cancel, progress: convert_image_to_folder(
                    preview, confirm=True, skip_save_names=preview.conflicts,
                    cancel=cancel, progress=progress,
                ),
            )
            if result is None or state.closed:
                return
            result_lines = [
                f"{item.item.save_name}: {item.status}"
                + (f"\n  Verified backup: {item.verified_backup}" if item.verified_backup else "")
                + (f"\n  Recovery: {item.recovery_directory}" if item.recovery_directory else "")
                + (f"\n  {item.error}" if item.error else "")
                for item in result.items
            ]
            message = (
                f"Conversion outcome: {result.outcome}\n\n"
                + "\n".join(result_lines)
                + f"\n\nStaged source exports retained:\n{result.recovery_directory}"
            )
            if result.outcome in ("uncertain", "cancelled", "partial"):
                message += (
                    "\n\nThe operation was not an all-or-nothing batch. Inspect the folder "
                    "card and every listed backup/recovery directory before retrying."
                )
            self._show_card_result(
                "Image-to-Folder Conversion", message,
                failed=result.outcome in ("uncertain", "cancelled", "partial"),
            )
            if result.outcome == "completed":
                self.emit_status("Imported image-card saves into a folder card.")
        except Exception as exc:
            self._existing_write_error(
                state, "Image-to-Folder Conversion Stopped", exc,
                bool(preview), preview.recovery_directory if preview else source,
                folder_card=True,
            )

    def _existing_copy(self, state, source, names):
        started = False
        destination = ""
        folder = getattr(self, "_folder_card", False)
        all_source_names = tuple(item.dir_name for item in self._all_saves)
        whole_card = bool(all_source_names) and names == all_source_names
        try:
            source_identity = state.phase(
                "Checking Source Card", 0,
                lambda cancel, progress: _resolve_card(source)[2],
            )
            if state.cancelled.is_set():
                return
            destination, _ = QFileDialog.getOpenFileName(
                self, "Copy Selected Saves to an Image Card",
                self._last_paths_bucket().get("memcard_copy_card_dir", self.config.memcards_path or ""),
                "Memory Cards (*.ps2 *.mcd *.mc2 *.bin);;All Files (*)",
            )
            if not destination or state.closed:
                return
            if not self._existing_matches(state, source, names, folder):
                raise RuntimeError("Source or selection changed; no copy was attempted.")
            with tempfile.TemporaryDirectory(
                prefix=".ps2mm-batch-copy-", dir=str(Path(destination).absolute().parent),
            ) as staging:
                def prepare(cancel, progress):
                    if _resolve_card(source)[2] != source_identity:
                        raise RuntimeError("Source changed; no copy was attempted.")
                    if not Path(destination).is_file():
                        raise RuntimeError("Destination must be an image card; folder-card writes are unsupported.")
                    target_identity = card_file_identity(destination)
                    preview = prepare_batch_copy(source, names, destination, staging)
                    if (preview.source_identity != source_identity
                            or preview.source_kind != ("folder" if folder else "image")
                            or preview.destination_identity != target_identity):
                        raise RuntimeError("A card changed during preview; no copy was attempted.")
                    return preview

                preview = state.phase("Preparing Selected Save Copy", 0, prepare)
                if state.cancelled.is_set():
                    return
                if not self._existing_matches(state, source, names, folder):
                    raise RuntimeError("Source or selection changed during preview; no copy was attempted.")
                conflicts = sum(item.import_preview.replaces_existing for item in preview.items)
                if not self._confirm_batch_write(
                    ("Copy / Merge All Saves — Experimental" if whole_card
                     else "Copy Selected Saves — Experimental"),
                    f"Copy {'all' if whole_card else 'selected'} {len(names)} saves "
                    f"from:\n{source}\nTo:\n{destination}\n\n"
                    f"Conflicting saves to skip: {conflicts}. Existing saves will NOT be replaced.\n"
                    f"Initial free space: {preview.initial_free_bytes:,} bytes\n"
                    f"Estimated new allocation: {preview.estimated_new_bytes:,} bytes\n"
                    f"{preview.capacity_note}\n\n"
                    + ("Folder-card metadata may be normalized to the PS2 image backend's "
                       "supported representation. The folder-card source remains read-only.\n\n"
                       if folder else "")
                    + "Close PCSX2 first. Each attempted destination write retains a verified "
                    "full-card backup. The batch is sequential, not atomic. Copy these saves?",
                    "\n\n".join(
                        f"{item.save_name}: "
                        + ("CONFLICT — will be skipped" if item.import_preview.replaces_existing
                           else f"{item.import_preview.total_size_bytes:,} bytes")
                        + "\n" + "\n".join(item.import_preview.metadata_warnings)
                        for item in preview.items
                    ),
                ):
                    return
                if not self._existing_matches(state, source, names, folder):
                    raise RuntimeError("Card or selection changed after confirmation; no copy was attempted.")
                self._remember_last_path("memcard_copy_card_dir", str(Path(destination).parent))

                def execute(cancel, progress):
                    if (_resolve_card(source)[2] != source_identity
                            or card_file_identity(destination) != preview.destination_identity):
                        raise RuntimeError("Card changed after confirmation; no copy was attempted.")
                    return copy_batch(preview, confirm=True, replace_save_names=(),
                                      is_cancelled=cancel, progress=progress)

                started = True
                result = state.phase("Copying Selected Saves", len(names), execute)
            if not state.closed and result is not None:
                self._show_batch_write_result(
                    "Whole-Card Copy / Merge Results" if whole_card
                    else "Selected Save Copy Results",
                    source, destination, result,
                )
        except Exception as exc:
            self._existing_write_error(state, "Batch Save Copy Stopped", exc, started,
                                       f"{source}\n{destination}")

    def _export_selected_save_folders(self):
        self._existing_batch(False, self._existing_export)

    def _export_single_folder_card_save(self):
        self._existing_batch(
            False, lambda state, card, names: self._existing_export(
                state, card, names, single=True,
            ), single=True,
        )

    def _existing_export(self, state, card, names, *, single=False):
        folder = getattr(self, "_folder_card", False)
        destination = ""
        try:
            identity = state.phase("Checking Source Card", 0,
                                  lambda cancel, progress: _export_identity(card, folder))
            if state.cancelled.is_set():
                return
            destination = QFileDialog.getExistingDirectory(
                self, f"Back Up {len(names)} Selected Save Folders",
                self._last_paths_bucket().get("memcard_export_dir", ""),
            )
            if not destination or state.closed:
                return
            if not self._existing_matches(state, card, names, folder, single=single):
                raise RuntimeError("Card or save selection changed; no export was made.")
            root_identity = state.phase("Checking Backup Destination", 0,
                                        lambda cancel, progress: _destination_identity(destination))
            if state.cancelled.is_set():
                return
            if not self._existing_matches(state, card, names, folder, single=single):
                raise RuntimeError("Card or save selection changed; no export was made.")
            self._remember_last_path("memcard_export_dir", destination)
            results = state.phase(
                "Back Up Selected Saves", len(names),
                lambda cancel, progress: _export_folders(
                    card, names, folder, identity, destination, root_identity, cancel, progress,
                ),
            )
            if not state.closed and results is not None:
                self._show_batch_export_result(card, destination, results)
        except Exception as exc:
            if not state.closed and not sip.isdeleted(self):
                self._show_batch_export_result(
                    card, destination, [(name, "Stopped", str(exc)) for name in names],
                )
