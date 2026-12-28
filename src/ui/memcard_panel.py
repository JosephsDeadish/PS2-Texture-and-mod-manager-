"""Memory Card / Save File manager panel."""

import logging
import os
import re
import stat
import sys
import tempfile
from datetime import datetime
from functools import lru_cache
from pathlib import Path
from types import SimpleNamespace

from PyQt6.QtCore import QObject, Qt, QTimer, pyqtSlot
from PyQt6.QtWidgets import (
    QAbstractItemView,
    QComboBox,
    QCheckBox,
    QDialog,
    QDialogButtonBox,
    QFileDialog,
    QFormLayout,
    QFrame,
    QGridLayout,
    QHBoxLayout,
    QInputDialog,
    QLabel,
    QLineEdit,
    QListWidget,
    QListWidgetItem,
    QMessageBox,
    QProgressDialog,
    QPushButton,
    QScrollArea,
    QSplitter,
    QVBoxLayout,
    QWidget,
)

from src.core.memory_card import (
    MemoryCardError,
    backup_memcard,
    card_file_identity,
    copy_save_between_cards,
    create_formatted_memcard,
    MemoryCardDirectory,
    discover_memcards,
    export_extracted_save_to_psu,
    export_extracted_save_to_xps,
    export_save,
    export_save_directory,
    export_psu_save,
    export_xps_save,
    extracted_save_identity,
    extract_psu_save,
    extract_xps_save,
    get_psu_source_identity,
    import_extracted_save_directory,
    import_psu_save,
    import_xps_save,
    import_raw_save,
    is_valid_memcard,
    inspect_psu_save,
    inspect_xps_save,
    preview_extracted_save_import,
    preview_psu_import,
    preview_xps_import,
    restore_memcard,
    validate_card_restore,
)
from src.core.config_manager import save_config, ui_state_bucket
from src.core.memory_card_backend import (
    MemoryCardBackendError,
    inspect_memory_card,
)
from src.core.memory_card_folder import (
    FolderMemoryCardError,
    export_folder_save_directory,
    inspect_folder_memory_card,
)
from src.core.folder_card_fs_transaction import folder_card_write_support
from src.core.memory_card_folder_create import (
    FolderCardCreationError, create_folder_memory_card,
)
from src.core.memory_card_copy import (
    MemoryCardCopyCancelled,
    MemoryCardCopyError,
    copy_single_save,
    prepare_single_save_copy,
)
from src.core.memory_card_batch_delete import delete_batch, prepare_batch_delete
from src.core.memory_card_batch_copy import copy_batch, prepare_batch_copy
from src.core.memory_card_operations import (
    delete_single_save,
    list_pending_single_save_deletions,
    move_single_save,
    prepare_single_save_delete,
    recover_single_save_delete,
    single_save_delete_support,
)
from src.core.memory_card_max_cbs import export_cbs_save
from src.core.memory_card_ps1 import PS1CardError, export_ps1_mcs, inspect_ps1_card
from src.core.memory_card_packages import (
    convert_save_package,
    extract_save_package,
    import_save_package,
    inspect_save_package,
    preview_save_package_import,
)
from src.models.mod import AppConfig
from src.ui.base_panel import BasePanel

try:
    from PyQt6.QtCore import QThread
except ImportError:
    # Lightweight Qt stubs used by non-GUI state tests do not provide threads.
    class ExistingBatchMixin:
        pass

    class BatchMoveMixin:
        pass
else:
    from src.ui.memcard_batch_existing import ExistingBatchMixin
    from src.ui.memcard_batch_move import BatchMoveMixin

logger = logging.getLogger(__name__)

_SAVE_SORTS = ("Card order", "Name (A–Z)", "Largest first")
_SAVE_GAME_SERIAL = re.compile(r"([A-Z]{4}-\d{5})")


@lru_cache(maxsize=2048)
def _save_game_title(directory_id):
    """Best-effort offline title hint from a standard serial embedded in the save ID."""
    match = _SAVE_GAME_SERIAL.search(str(directory_id or "").upper())
    if match is None:
        return ""
    try:
        from src.core.game_registry import lookup_game_title
        return lookup_game_title(match.group(1))
    except Exception:
        logger.debug("Could not look up title for memory-card save ID %s", directory_id)
        return ""


class _FolderBackupProgress(QObject):
    def __init__(self, dialog):
        super().__init__(dialog)
        self.dialog = dialog

    @pyqtSlot(object, int, int)
    def update(self, event, completed, total):
        phase, path = event
        self.dialog.setLabelText(
            f"{phase}: {path or 'folder-card tree'}\n"
            f"{completed:,} of {total:,} bytes; cancellation is checked during processing. "
            "Any staging output is retained."
        )
        self.dialog.setValue(
            min(1000, int(completed * 1000 / total)) if total else 0
        )


def _filter_saves(saves, query, sort, labels=None):
    labels = labels or {}
    terms = query.casefold().split()
    matches = [
        save for save in saves
        if all(
            term in (
                f"{save.name} {save.dir_name} {labels.get(save.dir_name, '')} "
                f"{_save_game_title(save.dir_name)}"
            ).casefold()
            for term in terms
        )
    ]
    if sort == "Name (A–Z)":
        matches.sort(key=lambda save: (
            labels.get(save.dir_name) or _save_game_title(save.dir_name) or save.name
        ).casefold())
    elif sort == "Largest first":
        matches.sort(key=lambda save: save.size_bytes, reverse=True)
    return matches


class MemoryCardPanel(ExistingBatchMixin, BatchMoveMixin, BasePanel):
    """Panel for browsing and managing PS2 memory cards and saves."""

    def __init__(self, config: AppConfig, parent=None):
        super().__init__("💾  Memory Cards", "Manage PS2 save files and memory cards", parent=parent)
        self.config = config
        self._current_card: str = ""
        self._all_saves = []
        self._shown_saves = []
        self._export_busy = False
        self._write_busy = False
        self._card_exists = False
        self._card_valid = False
        self._folder_card = False
        self._ps1_card = False
        self._game_context = None
        self._game_assignments = []
        self._filter_timer = QTimer(self)
        self._filter_timer.setSingleShot(True)
        self._filter_timer.setInterval(200)
        self._filter_timer.timeout.connect(self._on_save_filter_changed)
        self._build()
        from src.ui.memcard_workspace_layout import install_memcard_workspace_layout
        install_memcard_workspace_layout(self)

    def _last_paths_bucket(self) -> dict:
        return ui_state_bucket(self.config, "last_paths")

    def _panel_state_bucket(self) -> dict:
        return ui_state_bucket(self.config, "memcard_panel")

    def _selected_save_bucket(self) -> dict:
        bucket = self._panel_state_bucket().setdefault("selected_save_dir_by_card", {})
        if not isinstance(bucket, dict):
            bucket = {}
            self._panel_state_bucket()["selected_save_dir_by_card"] = bucket
        return bucket

    def _save_labels(self):
        labels = self._panel_state_bucket().get("save_labels_by_card", {})
        if not isinstance(labels, dict):
            return {}
        labels = labels.get(self._current_card, {})
        if not isinstance(labels, dict):
            return {}
        return {
            key: value for key, value in labels.items()
            if isinstance(key, str) and isinstance(value, str) and value.strip()
        }

    def _edit_save_label(self):
        save = self._selected_save() if self._card_valid else None
        if save is None:
            return
        card = self._current_card
        labels = self._save_labels()
        label, accepted = QInputDialog.getText(
            self, "Save Display Label",
            "User-defined label (leave blank to clear). The card is not modified:",
            text=labels.get(save.dir_name, ""),
        )
        if not accepted or self._current_card != card:
            return
        label = label.strip()
        if label:
            labels[save.dir_name] = label
        else:
            labels.pop(save.dir_name, None)
        bucket = self._panel_state_bucket()
        all_labels = bucket.get("save_labels_by_card")
        if not isinstance(all_labels, dict):
            all_labels = {}
            bucket["save_labels_by_card"] = all_labels
        if labels:
            all_labels[self._current_card] = labels
        else:
            all_labels.pop(self._current_card, None)
        try:
            save_config(self.config)
        except Exception as exc:
            logger.warning("Could not save memory card display label: %s", exc)
            self.emit_status("Display label changed for this session, but could not be saved.")
        self._apply_save_filters()

    def _remember_last_path(self, key: str, path: str) -> None:
        self._last_paths_bucket()[key] = path
        try:
            save_config(self.config)
        except Exception as exc:
            logger.warning("Could not save memory card panel state after %s: %s", key, exc)

    def _remember_selected_card(self, path: str) -> None:
        self._panel_state_bucket()["selected_card"] = path
        try:
            save_config(self.config)
        except Exception as exc:
            logger.warning("Could not save memory card selection: %s", exc)

    def _remember_selected_save(self, save_name: str) -> None:
        if not self._current_card or not save_name:
            return
        bucket = self._selected_save_bucket()
        if bucket.get(self._current_card) == save_name:
            return
        bucket[self._current_card] = save_name
        try:
            save_config(self.config)
        except Exception as exc:
            logger.warning("Could not save memory card save selection: %s", exc)

    def _clear_selected_save_state(self, context: str) -> None:
        if not self._current_card:
            return
        bucket = self._panel_state_bucket().get("selected_save_dir_by_card", {})
        if not isinstance(bucket, dict) or self._current_card not in bucket:
            return
        bucket.pop(self._current_card, None)
        if not bucket:
            self._panel_state_bucket().pop("selected_save_dir_by_card", None)
        try:
            save_config(self.config)
        except Exception as exc:
            logger.warning("Could not save memory card save selection after %s: %s", context, exc)

    def _set_saves_placeholder_visible(self, visible: bool) -> None:
        placeholder = getattr(self, "_saves_empty_state", None)
        setter = getattr(placeholder, "setVisible", None)
        if callable(setter):
            setter(visible)
        elif placeholder is not None:
            toggler = getattr(placeholder, "show" if visible else "hide", None)
            if callable(toggler):
                toggler()

        saves_list = getattr(self, "_saves_list", None)
        setter = getattr(saves_list, "setVisible", None)
        if callable(setter):
            setter(not visible)
        elif saves_list is not None:
            toggler = getattr(saves_list, "hide" if visible else "show", None)
            if callable(toggler):
                toggler()

    def _validated_splitter_sizes(self, sizes, *, action: str):
        if not isinstance(sizes, (list, tuple)):
            logger.warning(
                "Ignoring invalid memory card splitter state while %s: expected a list, got %r",
                action,
                sizes,
            )
            return None
        try:
            cleaned = [int(size) for size in sizes]
        except (TypeError, ValueError) as exc:
            logger.warning(
                "Ignoring invalid memory card splitter state while %s: %s",
                action,
                exc,
            )
            return None
        if len(cleaned) < 2:
            logger.warning(
                "Ignoring invalid memory card splitter state while %s: expected at least 2 sizes, got %r",
                action,
                cleaned,
            )
            return None
        return cleaned

    def _save_splitter_sizes(self, *_args) -> None:
        splitter = getattr(self, "_splitter", None)
        if splitter is None:
            return
        cleaned = self._validated_splitter_sizes(
            getattr(splitter, "sizes", lambda: [])(),
            action="saving",
        )
        if cleaned is None:
            return
        self._panel_state_bucket()["splitter_sizes"] = cleaned
        try:
            save_config(self.config)
        except Exception as exc:
            logger.warning("Could not save memory card splitter sizes: %s", exc)

    def _restore_splitter_sizes(self) -> None:
        splitter = getattr(self, "_splitter", None)
        if splitter is None:
            return
        cleaned = self._validated_splitter_sizes(
            self._panel_state_bucket().get("splitter_sizes", []),
            action="restoring",
        )
        if cleaned is None:
            return
        if hasattr(splitter, "setSizes"):
            splitter.setSizes(cleaned)

    def _restore_selected_card(self) -> None:
        selected = self._current_card or self._panel_state_bucket().get("selected_card", "") or ""
        if not selected:
            self._current_card = ""
            return

        idx = self._card_combo.findData(selected)
        if idx < 0 and isinstance(selected, str):
            try:
                if Path(selected).is_file():
                    self._card_combo.addItem(Path(selected).name, selected)
                    idx = self._card_combo.findData(selected)
                elif Path(selected).is_dir():
                    inspect_folder_memory_card(selected)
                    self._card_combo.addItem(
                        Path(selected).name + " [Folder · read-only experimental]", selected,
                    )
                    idx = self._card_combo.findData(selected)
            except (OSError, FolderMemoryCardError) as exc:
                logger.warning("Could not inspect saved memory card %s: %s", selected, exc)
        if idx >= 0:
            self._card_combo.setCurrentIndex(idx)
            self._current_card = selected
            return

        logger.warning(
            "Saved memory card selection %r is no longer available; using the default entry",
            selected,
        )
        self._current_card = ""
        self._card_combo.setCurrentIndex(0)

    def _restore_selected_save(self) -> None:
        if not self._current_card:
            return
        bucket = self._panel_state_bucket().get("selected_save_dir_by_card", {})
        if not isinstance(bucket, dict):
            logger.warning(
                "Saved memory card save selection state is invalid; clearing selection"
            )
            self._panel_state_bucket().pop("selected_save_dir_by_card", None)
            try:
                save_config(self.config)
            except Exception as exc:
                logger.warning("Could not save memory card save selection reset: %s", exc)
            return
        save_name = bucket.get(self._current_card, "")
        if not isinstance(save_name, str) or not save_name:
            return

        for idx in range(self._saves_list.count()):
            item = self._saves_list.item(idx)
            if item is None:
                continue
            if item.data(Qt.ItemDataRole.UserRole) != save_name:
                continue
            self._save_selection_syncing = True
            try:
                self._saves_list.setCurrentRow(idx)
            finally:
                self._save_selection_syncing = False
            return

        if any(save.dir_name == save_name for save in self._all_saves):
            return  # Filtering temporarily hides the selected save.
        logger.warning(
            "Saved memory card save %r for %r is no longer available; clearing selection",
            save_name,
            self._current_card,
        )
        self._clear_selected_save_state("clearing missing memory card save selection")

    def _update_save_actions(self):
        item = self._saves_list.currentItem()
        selected_items = getattr(self._saves_list, "selectedItems", None)
        selection = selected_items() if callable(selected_items) else None
        selected_count = (
            len(selection) if isinstance(selection, (list, tuple))
            else int(item is not None)
        )
        selected = bool(
            selected_count == 1 and item and item.data(Qt.ItemDataRole.UserRole)
        )
        busy = self._export_busy or self._write_busy
        if hasattr(self, "_copy_all_card_btn"):
            self._copy_all_card_btn.setEnabled(
                self._card_valid and bool(self._all_saves) and not busy
                and not getattr(self, "_ps1_card", False)
            )
        if hasattr(self, "_convert_card_btn"):
            self._convert_card_btn.setEnabled(
                self._card_valid and not busy and not getattr(self, "_ps1_card", False)
            )
        if hasattr(self, "_export_mcs_btn"):
            self._export_mcs_btn.setEnabled(
                getattr(self, "_ps1_card", False) and selected and not busy
            )
        folder_writes = False
        folder_write_reason = "Select a validated folder card to check transaction support."
        if getattr(self, "_folder_card", False) and self._card_valid and self._current_card:
            folder_writes, folder_write_reason = folder_card_write_support(self._current_card)
        self._export_btn.setEnabled(self._card_valid and selected and not busy)
        if hasattr(self, "_export_folder_btn"):
            self._export_folder_btn.setEnabled(
                self._card_valid and selected and not busy
                and (not self._folder_card or folder_writes)
            )
            if self._folder_card:
                self._export_folder_btn.setToolTip(
                    "Export a validated save folder without replacing existing output. "
                    f"{folder_write_reason}"
                )
        if hasattr(self, "_restore_save_btn"):
            self._restore_save_btn.setEnabled(self._card_valid and selected and not busy)
        if hasattr(self, "_export_psu_btn"):
            self._export_psu_btn.setEnabled(self._card_valid and selected and not busy)
        if hasattr(self, "_export_xps_btn"):
            self._export_xps_btn.setEnabled(self._card_valid and selected and not busy)
        if hasattr(self, "_export_cbs_btn"):
            self._export_cbs_btn.setEnabled(self._card_valid and selected and not busy)
        self._copy_btn.setEnabled(self._card_valid and selected and not busy)
        if hasattr(self, "_copy_filesystem_btn"):
            self._copy_filesystem_btn.setEnabled(
                self._card_valid and selected and not busy
                and (not self._folder_card or folder_writes)
            )
            if self._folder_card:
                self._copy_filesystem_btn.setToolTip(
                    "Copy a complete save between cards using validated staging and backups. "
                    f"{folder_write_reason}"
                )
        if hasattr(self, "_move_filesystem_btn"):
            self._move_filesystem_btn.setEnabled(
                self._card_valid and selected and not busy
                and (not self._folder_card or folder_writes)
            )
            if self._folder_card:
                self._move_filesystem_btn.setToolTip(
                    "Move a complete save between cards only after verified destination "
                    f"recovery. {folder_write_reason}"
                )
        if hasattr(self, "_delete_save_btn"):
            if self._folder_card:
                delete_supported, delete_reason = folder_writes, folder_write_reason
            else:
                delete_supported, delete_reason = single_save_delete_support()
            self._delete_save_btn.setEnabled(
                self._card_valid and selected and not busy and delete_supported
            )
            if not delete_supported:
                self._delete_save_btn.setToolTip(delete_reason)
        self._copy_id_btn.setEnabled(self._card_valid and selected)
        if hasattr(self, "_label_btn"):
            self._label_btn.setEnabled(self._card_valid and selected)
        self._import_btn.setEnabled(self._card_valid and not busy)
        if hasattr(self, "_import_folder_btn"):
            self._import_folder_btn.setEnabled(self._card_valid and not busy)
        if hasattr(self, "_import_psu_btn"):
            self._import_psu_btn.setEnabled(self._card_valid and not busy)
        if hasattr(self, "_import_xps_btn"):
            self._import_xps_btn.setEnabled(self._card_valid and not busy)
        if hasattr(self, "_extract_psu_btn"):
            self._extract_psu_btn.setEnabled(not busy)
            self._folder_to_psu_btn.setEnabled(not busy)
        if hasattr(self, "_extract_xps_btn"):
            self._extract_xps_btn.setEnabled(not busy)
            self._convert_package_btn.setEnabled(not busy)
            self._convert_folder_btn.setEnabled(not busy)
            self._folder_to_xps_btn.setEnabled(not busy)
        self._export_all_btn.setEnabled(self._card_valid and bool(self._all_saves) and not busy)
        self._export_shown_btn.setEnabled(self._card_valid and bool(self._shown_saves) and not busy)
        self._export_shown_btn.setText(
            f"Export Shown Raw Pages ({len(self._shown_saves)})"
        )
        self._backup_btn.setEnabled(self._card_exists and not busy)
        if hasattr(self, "_folder_backup_btn"):
            self._folder_backup_btn.setEnabled(
                getattr(self, "_folder_card", False) and self._card_valid
                and folder_writes and not busy
            )
            self._folder_backup_btn.setToolTip(
                "Create a verified, non-overwriting whole-tree backup. "
                f"{folder_write_reason}"
            )
            self._folder_restore_btn.setEnabled(
                not busy and (
                    folder_writes if self._folder_card
                    else sys.platform.startswith("linux") or os.name == "nt"
                )
            )
            if not self._folder_restore_btn.isEnabled() and not self._folder_card:
                self._folder_restore_btn.setToolTip(
                    "Restore is unavailable because this platform has no verified "
                    "folder-card transaction backend. Use Linux or local NTFS."
                )
        if hasattr(self, "_restore_card_btn"):
            self._restore_card_btn.setEnabled(self._card_valid and not busy)
        if hasattr(self, "_batch_import_btn"):
            self._batch_import_btn.setEnabled(self._card_valid and not busy)
            self._batch_restore_btn.setEnabled(self._card_valid and selected_count > 0 and not busy)
            self._batch_convert_btn.setEnabled(not busy)
        image_only = (
            "_export_btn", "_export_psu_btn", "_export_xps_btn", "_export_cbs_btn",
            "_copy_btn", "_delete_save_btn",
            "_restore_save_btn", "_import_btn", "_import_psu_btn",
            "_export_all_btn", "_export_shown_btn", "_backup_btn",
            "_restore_card_btn", "_batch_import_btn", "_batch_restore_btn",
        )
        for name in image_only:
            button = getattr(self, name, None)
            if button is None:
                continue
            if getattr(self, "_folder_card", False):
                if not hasattr(button, "_image_tooltip"):
                    button._image_tooltip = button.toolTip()
                button.setEnabled(False)
                button.setToolTip(
                    "Unsupported for experimental folder cards. Browsing, local display "
                    "labels and complete save-folder export are available; save deletion "
                    "and recovery require a verified filesystem backend."
                )
            elif hasattr(button, "_image_tooltip"):
                button.setToolTip(button._image_tooltip)
                del button._image_tooltip
        if hasattr(self, "_delete_save_btn"):
            if getattr(self, "_folder_card", False):
                self._delete_save_btn.setText("Delete Folder-Card Save… (Experimental)")
                self._delete_save_btn.setEnabled(
                    folder_writes and selected and not busy
                )
                self._delete_save_btn.setToolTip(
                    "Move one save into verified recovery on a supported filesystem. "
                    f"{folder_write_reason}"
                )
            else:
                self._delete_save_btn.setText("Delete Selected Save… (Experimental)")
        for name in ("_import_folder_btn", "_import_xps_btn"):
            button = getattr(self, name, None)
            if button is not None and getattr(self, "_folder_card", False):
                button.setEnabled(folder_writes and not busy)
                button.setToolTip(
                    "Import one new save without replacing existing saves. The source and "
                    "destination are validated, capacity is checked, a verified full-card "
                    "backup is retained, and native save metadata is staged and verified. "
                    f"{folder_write_reason}"
                )
        if hasattr(self, "_restore_save_btn"):
            if getattr(self, "_folder_card", False):
                self._restore_save_btn.setText("Restore Selected Save from Recovery… (Experimental)")
                self._restore_save_btn.setEnabled(
                    folder_writes and selected_count <= 1 and not busy
                )
                self._restore_save_btn.setToolTip(
                    "Resume an interrupted restore or restore a retained folder-card save. "
                    f"{folder_write_reason}"
                )
            else:
                self._restore_save_btn.setText(
                    "Restore Selected Save from Folder… (Experimental)"
                )
        save = self._selected_save()
        label = self._save_labels().get(save.dir_name, "") if save else ""
        game_title = _save_game_title(save.dir_name) if save else ""
        self._selected_save_info.setText(
            (
                (f"User label: {label}\n" if label else "")
                + f"Game title (save-ID hint; unverified): {game_title or 'unavailable'}\n"
                f"Internal save ID: {save.dir_name}\n"
                f"Save data size: {save.size_bytes:,} bytes\n"
                f"Modified: {self._format_save_date(getattr(save, 'modified_at', None))}\n"
                f"Files: {self._format_save_files(getattr(save, 'files', ()))}"
            )
            if save else "Select a save to inspect its internal ID and file metadata."
        )

    @staticmethod
    def _format_save_date(value):
        if value is None:
            return "unknown"
        try:
            return value.astimezone().strftime("%Y-%m-%d %H:%M %Z")
        except (AttributeError, OSError, OverflowError, ValueError):
            return "unknown"

    @staticmethod
    def _format_save_files(files):
        names = []
        for item in files:
            name = getattr(item, "relative_path", item)
            if isinstance(name, str):
                names.append(name)
        if not names:
            return "unavailable"
        shown = names[:12]
        summary = ", ".join(shown)
        if len(names) > len(shown):
            summary += f", and {len(names) - len(shown)} more"
        return summary

    def _selected_save(self):
        item = self._saves_list.currentItem()
        directory = item.data(Qt.ItemDataRole.UserRole) if item else None
        return next((save for save in self._all_saves if save.dir_name == directory), None)

    def _copy_save_id(self):
        save = self._selected_save() if self._card_valid else None
        if save is None:
            return
        try:
            from PyQt6.QtWidgets import QApplication
            clipboard = QApplication.clipboard()
            if clipboard is None:
                raise RuntimeError("clipboard unavailable")
            clipboard.setText(save.dir_name)
        except Exception as exc:
            logger.warning("Could not copy memory card save directory ID: %s", exc)
            self.emit_status("Could not copy the save directory ID.")
            return
        self.emit_status("Copied save directory ID.")

    def _show_saves_empty(self, message, action, label):
        self._saves_empty_message.setText(message)
        self._empty_action = action
        self._saves_empty_action.setText(label)
        self._set_saves_placeholder_visible(True)

    def _on_empty_action(self):
        {
            "browse": self._browse_card,
            "import": self._import_save,
            "refresh": self._load_saves,
            "clear": self._clear_save_search,
        }[self._empty_action]()

    def _clear_save_search(self):
        self._search_edit.blockSignals(True)
        self._search_edit.clear()
        self._search_edit.blockSignals(False)
        self._on_save_filter_changed()

    def _restore_save_filters(self):
        bucket = self._panel_state_bucket()
        query = bucket.get("query", "")
        sort = bucket.get("sort", _SAVE_SORTS[0])
        self._search_edit.setText(query if isinstance(query, str) else "")
        self._sort_combo.setCurrentIndex(_SAVE_SORTS.index(sort) if sort in _SAVE_SORTS else 0)

    def _on_save_filter_changed(self, *_args):
        self._filter_timer.stop()
        self._panel_state_bucket().update({
            "query": self._search_edit.text().strip(),
            "sort": self._sort_combo.currentText(),
        })
        try:
            save_config(self.config)
        except Exception as exc:
            logger.warning("Could not save memory card search settings: %s", exc)
        if self._card_valid or getattr(self, "_ps1_card", False):
            self._apply_save_filters()

    def hideEvent(self, event):
        if self._filter_timer.isActive():
            self._on_save_filter_changed()
        super().hideEvent(event)

    def _apply_save_filters(self):
        self._saves_loading = True
        try:
            self._saves_list.clear()
            labels = self._save_labels()
            saves = _filter_saves(
                self._all_saves, self._search_edit.text(), self._sort_combo.currentText(), labels,
            )
            self._shown_saves = saves
            total = len(self._all_saves)
            self._saves_summary.setText(
                f"Showing {len(saves)} of {total} saves · "
                f"{sum(save.size_bytes for save in self._all_saves):,} bytes listed"
            )
            if not self._all_saves and getattr(self, "_ps1_card", False):
                self._show_saves_empty("No saves found on this PS1 card.", "browse", "Browse Cards")
            elif not self._all_saves:
                self._show_saves_empty(
                    "No saves found on this validated card.",
                    "import",
                    "Import Raw Pages (experimental)",
                )
            elif not saves:
                self._show_saves_empty("No saves match your search.", "clear", "Clear Search")
            else:
                self._set_saves_placeholder_visible(False)
                for save in saves:
                    modified = self._format_save_date(
                        getattr(save, "modified_at", None)
                    )
                    label = labels.get(save.dir_name)
                    title = _save_game_title(save.dir_name)
                    display_name = (
                        f"{label} (user label)" if label
                        else f"{title} (save-ID hint)" if title
                        else save.name if getattr(self, "_ps1_card", False)
                        else "Unknown game"
                    )
                    item = QListWidgetItem(
                        f"💾  {display_name} · {save.dir_name}\n"
                        f"{save.size_bytes:,} bytes · Modified {modified}"
                    )
                    item.setData(Qt.ItemDataRole.UserRole, save.dir_name)
                    item.setToolTip(f"{save.dir_name}\nSize: {save.size_bytes:,} bytes")
                    self._saves_list.addItem(item)
            self._restore_selected_save()
        finally:
            self._saves_loading = False
            self._update_save_actions()

    def _build(self):
        content = self._content_layout

        game_context_row = QHBoxLayout()
        self._game_context_lbl = QLabel("")
        self._game_context_lbl.setObjectName("memcard_game_context")
        self._game_context_lbl.setWordWrap(True)
        self._game_context_lbl.setTextFormat(Qt.TextFormat.PlainText)
        self._game_context_lbl.setAccessibleName("Game-specific PCSX2 memory card assignments")
        game_context_row.addWidget(self._game_context_lbl, 1)
        self._edit_assignments_btn = QPushButton("Edit PCSX2 assignments…")
        self._edit_assignments_btn.setAccessibleName("Edit PCSX2 memory card assignments")
        self._edit_assignments_btn.setToolTip(
            "Review shared or detected-release card slots and multitap assignments. "
            "Changes require confirmation and a verified configuration backup."
        )
        self._edit_assignments_btn.clicked.connect(self._edit_pcsx2_card_assignments)
        game_context_row.addWidget(self._edit_assignments_btn)
        self._clear_game_context_btn = QPushButton("Clear game")
        self._clear_game_context_btn.setAccessibleName("Clear selected game memory card context")
        self._clear_game_context_btn.clicked.connect(self.clear_game_context)
        game_context_row.addWidget(self._clear_game_context_btn)
        content.addLayout(game_context_row)
        self._render_game_context()

        # ---- Card selection row ----
        card_row = QHBoxLayout()
        card_row.setSpacing(8)

        card_row.addWidget(QLabel("Memory Card:"))
        self._card_combo = QComboBox()
        self._card_combo.setSizePolicy(
            self._card_combo.sizePolicy().horizontalPolicy(),
            self._card_combo.sizePolicy().verticalPolicy()
        )
        self._card_combo.setMinimumWidth(180)
        self._card_combo.setSizeAdjustPolicy(QComboBox.SizeAdjustPolicy.AdjustToMinimumContentsLengthWithIcon)
        self._card_combo.setMinimumContentsLength(16)
        self._card_combo.currentIndexChanged.connect(self._on_card_selected)
        card_row.addWidget(self._card_combo, 1)

        refresh_btn = QPushButton("🔄 Refresh")
        refresh_btn.clicked.connect(self.refresh)
        card_row.addWidget(refresh_btn)

        browse_btn = QPushButton("📁 Browse")
        browse_btn.clicked.connect(self._browse_card)
        browse_btn.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
        browse_btn.customContextMenuRequested.connect(
            lambda _position: self._browse_folder_card()
        )
        browse_btn.setToolTip("Browse for an image; right-click to open an experimental folder card.")
        card_row.addWidget(browse_btn)

        add_folder_btn = QPushButton("Add Folder")
        add_folder_btn.setToolTip("Search another folder for card images and content-validated folder cards")
        add_folder_btn.clicked.connect(self._add_card_directory)
        card_row.addWidget(add_folder_btn)

        content.addLayout(card_row)
        self._discovery_status = QLabel()
        self._discovery_status.setWordWrap(True)
        self._discovery_status.setTextFormat(Qt.TextFormat.PlainText)
        content.addWidget(self._discovery_status)
        card_actions = QHBoxLayout()
        new_btn = QPushButton("➕ New Card")
        new_btn.setToolTip("Create a new blank PS2 memory card")
        new_btn.setObjectName("primary_btn")
        new_btn.clicked.connect(self._create_card)
        card_actions.addWidget(new_btn)
        self._copy_all_card_btn = QPushButton("Copy / Merge All Saves…")
        self._copy_all_card_btn.setToolTip(
            "Copy every save on this source card to a PS2 image card, independent of search "
            "and selection. This merges into the destination, skips conflicts, preserves the "
            "source, and keeps a verified destination backup for each copied save."
        )
        self._copy_all_card_btn.clicked.connect(self._copy_entire_card)
        card_actions.addWidget(self._copy_all_card_btn)
        self._convert_card_btn = QPushButton("Convert / Resize Card…")
        self._convert_card_btn.setToolTip(
            "Create a new image card or import image-card saves into an existing formatted "
            "PCSX2 folder card. Sources remain untouched; conflicts are skipped, never replaced."
        )
        self._convert_card_btn.clicked.connect(self._convert_cards)
        card_actions.addWidget(self._convert_card_btn)
        safety_hint = QLabel(
            "Close PCSX2 before changing saves. Save imports and copies are experimental and "
            "require a full destination-card backup."
        )
        safety_hint.setWordWrap(True)
        card_actions.addWidget(safety_hint, 1)

        content.addLayout(card_actions)

        # ---- Splitter: card info + saves list ----
        splitter = QSplitter(Qt.Orientation.Horizontal)
        splitter.setChildrenCollapsible(True)

        # Left: card info
        info_frame = QFrame()
        info_frame.setObjectName("card")
        info_layout = QVBoxLayout(info_frame)
        info_layout.setContentsMargins(12, 12, 12, 12)
        info_layout.setSpacing(8)

        info_title = QLabel("Card Info")
        info_title.setStyleSheet("font-weight: bold; color: #b0b0d0;")
        info_layout.addWidget(info_title)

        self._info_lbl = QLabel("No card selected")
        self._info_lbl.setStyleSheet("color: #7070a0; font-size: 12px;")
        self._info_lbl.setWordWrap(True)
        self._info_lbl.setTextFormat(Qt.TextFormat.PlainText)
        self._info_lbl.setMinimumWidth(0)
        info_layout.addWidget(self._info_lbl)
        info_layout.addStretch()

        export_all_btn = QPushButton("📤 Export All Saves")
        self._export_all_btn = export_all_btn
        export_all_btn.setText("📤 Export All Raw Pages")
        export_all_btn.setToolTip(
            "Experimental raw-page dumps for every save, including saves hidden by search"
        )
        export_all_btn.clicked.connect(self._export_all)
        info_layout.addWidget(export_all_btn)

        backup_btn = QPushButton("🗄 Backup Card")
        self._backup_btn = backup_btn
        backup_btn.setToolTip("Create a timestamped backup copy of this memory card")
        backup_btn.clicked.connect(self._backup_card)
        info_layout.addWidget(backup_btn)

        restore_btn = QPushButton("Restore Full Card…")
        self._restore_card_btn = restore_btn
        restore_btn.setToolTip("Replace the selected card with a full card image after confirmation")
        restore_btn.clicked.connect(self._restore_card)
        info_layout.addWidget(restore_btn)

        folder_backup_btn = QPushButton("Back Up Folder Card…")
        folder_backup_btn.setObjectName("folder_card_backup_button")
        folder_backup_btn.setToolTip(
            "Create a verified, non-overwriting whole-tree backup of the selected PCSX2 folder card. "
            "Experimental; Linux or local NTFS only. Failures and cancellation retain any "
            "exclusive staging output."
        )
        folder_backup_btn.clicked.connect(self._backup_folder_card)
        self._folder_backup_btn = folder_backup_btn
        info_layout.addWidget(folder_backup_btn)

        folder_restore_btn = QPushButton("Restore Folder Backup to New Card…")
        folder_restore_btn.setObjectName("folder_card_restore_button")
        folder_restore_btn.setToolTip(
            "Verify a folder-card backup and restore it to a new, non-existing path. "
            "Existing cards are never replaced. Experimental; Linux or local NTFS only."
        )
        folder_restore_btn.clicked.connect(self._restore_folder_card_backup)
        self._folder_restore_btn = folder_restore_btn
        info_layout.addWidget(folder_restore_btn)

        splitter.addWidget(info_frame)

        # Right: saves list
        right_widget = QWidget()
        right_layout = QVBoxLayout(right_widget)
        right_layout.setContentsMargins(0, 0, 0, 0)
        right_layout.setSpacing(8)

        saves_title = QLabel("Save Files")
        saves_title.setStyleSheet("font-weight: bold; color: #b0b0d0;")
        right_layout.addWidget(saves_title)

        self._search_edit = QLineEdit()
        self._search_edit.setPlaceholderText("Search save names or directory IDs…")
        self._search_edit.setAccessibleName("Search memory card saves")
        self._search_edit.setClearButtonEnabled(True)
        right_layout.addWidget(self._search_edit)
        sort_row = QHBoxLayout()
        sort_row.addWidget(QLabel("Sort:"))
        self._sort_combo = QComboBox()
        self._sort_combo.addItems(_SAVE_SORTS)
        sort_row.addWidget(self._sort_combo)
        sort_row.addStretch()
        right_layout.addLayout(sort_row)
        self._saves_summary = QLabel()
        self._saves_summary.setWordWrap(True)
        right_layout.addWidget(self._saves_summary)

        self._saves_empty_state = QWidget()
        empty_layout = QVBoxLayout(self._saves_empty_state)
        empty_layout.addStretch()
        self._saves_empty_message = QLabel()
        self._saves_empty_message.setWordWrap(True)
        self._saves_empty_message.setTextFormat(Qt.TextFormat.PlainText)
        empty_layout.addWidget(self._saves_empty_message)
        self._saves_empty_action = QPushButton()
        self._saves_empty_action.clicked.connect(self._on_empty_action)
        empty_layout.addWidget(self._saves_empty_action)
        empty_layout.addStretch()
        right_layout.addWidget(self._saves_empty_state, 1)

        self._saves_list = QListWidget()
        self._saves_list.setWordWrap(True)
        self._saves_list.setSelectionMode(
            QAbstractItemView.SelectionMode.ExtendedSelection
        )
        self._saves_list.setAccessibleName("Memory card saves")
        self._saves_list.setToolTip(
            "Use Ctrl/Shift to select saves, then right-click for batch folder backups "
            "or experimental image-card deletion/copy and supported folder-card deletion. "
            "Single-save buttons require exactly one save."
        )
        self._saves_list.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
        self._saves_list.customContextMenuRequested.connect(self._show_batch_save_menu)
        self._saves_list.setStyleSheet(
            "QListWidget { background: #0f1830; border-radius: 6px; }"
            "QListWidget::item { padding: 8px; color: #e0e0e0; }"
            "QListWidget::item:selected { background: #e94560; }"
        )
        save_selection_changed = getattr(self._saves_list, "currentRowChanged", None)
        if callable(getattr(save_selection_changed, "connect", None)):
            save_selection_changed.connect(self._on_save_selected)
        selection_changed = getattr(self._saves_list, "itemSelectionChanged", None)
        if callable(getattr(selection_changed, "connect", None)):
            selection_changed.connect(self._update_save_actions)
        right_layout.addWidget(self._saves_list, 1)
        self._set_saves_placeholder_visible(True)

        self._selected_save_info = QLabel("Select a save to see its directory ID and listed size.")
        self._selected_save_info.setWordWrap(True)
        self._selected_save_info.setTextFormat(Qt.TextFormat.PlainText)
        self._selected_save_info.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        self._selected_save_info.setTextFormat(Qt.TextFormat.PlainText)
        right_layout.addWidget(self._selected_save_info)
        self._copy_id_btn = QPushButton("Copy Directory ID")
        self._copy_id_btn.clicked.connect(self._copy_save_id)
        right_layout.addWidget(self._copy_id_btn)
        self._label_btn = QPushButton("Edit Display Label…")
        self._label_btn.setToolTip("Set a local label without changing the card or identifying the game")
        self._label_btn.clicked.connect(self._edit_save_label)
        right_layout.addWidget(self._label_btn)

        save_action_buttons = []
        self._export_mcs_btn = QPushButton("Export PS1 Save as MCS… (Experimental)")
        self._export_mcs_btn.setToolTip(
            "Export the selected complete PS1 save without replacing an existing file. "
            "Close PCSX2 first; interoperability needs additional independent testing."
        )
        self._export_mcs_btn.clicked.connect(self._export_ps1_save)
        save_action_buttons.append(self._export_mcs_btn)
        export_folder_btn = QPushButton("Back Up / Export Save Folder…")
        export_folder_btn.setToolTip(
            "Extract all save files and preserve PS2 metadata in a hidden sidecar; "
            "existing folders are never replaced. Keep the entire folder, including the sidecar, "
            "to restore it later."
        )
        self._export_folder_btn = export_folder_btn
        export_folder_btn.clicked.connect(self._export_save_folder)
        save_action_buttons.append(export_folder_btn)

        self._export_psu_btn = QPushButton("Export PSU… (Experimental)")
        self._export_psu_btn.setToolTip(
            "Export the selected flat save as a PSU package; existing files are never overwritten."
        )
        self._export_psu_btn.clicked.connect(self._export_psu)
        save_action_buttons.append(self._export_psu_btn)

        self._export_xps_btn = QPushButton("Export XPS/SPS… (Experimental)")
        self._export_xps_btn.setToolTip(
            "Convert the selected flat save to XPS or SPS. Format-specific attributes and "
            "descriptive comments are not represented; existing packages are never replaced."
        )
        self._export_xps_btn.clicked.connect(self._export_xps)
        save_action_buttons.append(self._export_xps_btn)

        self._export_cbs_btn = QPushButton("Export CBS… (Experimental)")
        self._export_cbs_btn.setToolTip(
            "Export the selected flat save as CBS. The format discards attributes and fractional "
            "seconds; conversion requires explicit confirmation. Existing packages are not replaced."
        )
        self._export_cbs_btn.clicked.connect(self._export_cbs)
        save_action_buttons.append(self._export_cbs_btn)

        export_btn = QPushButton("📤 Export Raw Pages…")
        self._export_btn = export_btn
        export_btn.clicked.connect(self._export_selected)
        save_action_buttons.append(export_btn)

        copy_btn = QPushButton("📋 Copy Raw Pages…")
        copy_btn.setToolTip("Experimental raw-page transfer; not a validated save copy")
        self._copy_btn = copy_btn
        copy_btn.setToolTip("Confirm a best-effort raw copy; a full destination-card backup is required first")
        copy_btn.clicked.connect(self._copy_save_to_other_card)
        save_action_buttons.append(copy_btn)

        save_actions = QGridLayout()
        for index, button in enumerate(save_action_buttons):
            save_actions.addWidget(button, index // 2, index % 2)
        right_layout.addLayout(save_actions)

        self._copy_filesystem_btn = QPushButton("Copy Complete Save to Card… (Experimental)")
        self._copy_filesystem_btn.setToolTip(
            "Copy a complete save between image and PCSX2 folder cards using validated staging, "
            "destination backups, conflict review, and content verification."
        )
        self._copy_filesystem_btn.clicked.connect(self._copy_filesystem_save)
        right_layout.addWidget(self._copy_filesystem_btn)

        self._move_filesystem_btn = QPushButton("Move Complete Save… (Experimental)")
        self._move_filesystem_btn.setToolTip(
            "Move between image and PCSX2 folder cards. The complete destination save is "
            "verified and recovery data retained before deleting the source."
        )
        self._move_filesystem_btn.clicked.connect(self._move_filesystem_save)
        right_layout.addWidget(self._move_filesystem_btn)

        self._delete_save_btn = QPushButton("Delete Selected Save… (Experimental)")
        self._delete_save_btn.setToolTip(
            "Delete one save only after a verified full-card backup and staged validation."
        )
        self._delete_save_btn.clicked.connect(self._delete_selected_save)
        right_layout.addWidget(self._delete_save_btn)

        self._restore_save_btn = QPushButton("Restore Selected Save from Folder… (Experimental)")
        self._restore_save_btn.setToolTip(
            "Replace only the selected save with a matching exported save folder. "
            "A verified full-card backup is required."
        )
        self._restore_save_btn.clicked.connect(self._restore_selected_save_folder)
        right_layout.addWidget(self._restore_save_btn)

        self._batch_restore_btn = QPushButton("Restore Selected Saves from Folders… (Experimental)")
        self._batch_restore_btn.clicked.connect(self._batch_restore_selected)
        right_layout.addWidget(self._batch_restore_btn)

        self._export_shown_btn = QPushButton("Export Shown (0)")
        self._export_shown_btn.setToolTip("Export only saves matching the current search; existing dumps are never overwritten")
        self._export_shown_btn.clicked.connect(self._export_shown)
        right_layout.addWidget(self._export_shown_btn)
        export_hint = QLabel(
            "Raw page exports are best-effort dumps (up to 64 KiB), not full save archives. "
            "PSU export is experimental and supports flat saves only. Use Backup Card for a complete image."
        )
        export_hint.setWordWrap(True)
        right_layout.addWidget(export_hint)

        import_btn = QPushButton("📥 Import Raw Pages…")
        import_btn.setToolTip("Experimental raw-page import; compatible save packages are unsupported")
        self._import_btn = import_btn
        import_btn.setToolTip("Confirm a best-effort raw import; a full destination-card backup is required first")
        import_btn.setObjectName("primary_btn")
        import_btn.clicked.connect(self._import_save)
        right_layout.addWidget(import_btn)

        import_folder_btn = QPushButton("Import Extracted Save Folder… (Experimental)")
        import_folder_btn.setToolTip(
            "Validate an exported save folder, preview conflicts and capacity, then write "
            "to a staged card image with a verified full-card backup."
        )
        import_folder_btn.clicked.connect(self._import_save_folder)
        self._import_folder_btn = import_folder_btn
        right_layout.addWidget(import_folder_btn)

        self._import_psu_btn = QPushButton("Import PSU… (Experimental)")
        self._import_psu_btn.setToolTip(
            "Preview a flat PSU save and conflicts before a staged import with a verified card backup."
        )
        self._import_psu_btn.clicked.connect(self._import_psu)
        right_layout.addWidget(self._import_psu_btn)

        self._import_xps_btn = QPushButton("Import Compatible Save Package… (Experimental)")
        self._import_xps_btn.setToolTip(
            "Detect PSU, XPS/SPS, MAX, or CBS by package contents, then preview conflicts "
            "and capacity before staged import."
        )
        self._import_xps_btn.clicked.connect(self._import_xps)
        right_layout.addWidget(self._import_xps_btn)

        self._batch_import_btn = QPushButton("Batch Import Save Packages… (Experimental)")
        self._batch_import_btn.clicked.connect(self._batch_import_packages)
        right_layout.addWidget(self._batch_import_btn)

        self._extract_psu_btn = QPushButton("Inspect and Extract PSU… (Experimental)")
        self._extract_psu_btn.setToolTip(
            "Inspect a PSU package and extract a save folder without replacing existing output."
        )
        self._extract_psu_btn.clicked.connect(self._extract_psu)
        right_layout.addWidget(self._extract_psu_btn)
        self._extract_xps_btn = QPushButton("Inspect and Extract Save Package…")
        self._extract_xps_btn.setToolTip(
            "Detect and inspect supported PSU, XPS/SPS, MAX, and CBS packages by contents, "
            "then extract without overwriting."
        )
        self._extract_xps_btn.clicked.connect(self._extract_xps)
        right_layout.addWidget(self._extract_xps_btn)
        self._convert_package_btn = QPushButton("Convert Save Package… (Experimental)")
        self._convert_package_btn.setToolTip(
            "Inspect a supported package and convert through the shared extracted-save representation. "
            "MAX output is unavailable; CBS output may lose metadata."
        )
        self._convert_package_btn.clicked.connect(self._convert_package)
        right_layout.addWidget(self._convert_package_btn)
        self._convert_folder_btn = QPushButton("Convert Extracted Save Folder… (Experimental)")
        self._convert_folder_btn.setToolTip(
            "Convert a validated flat or nested extracted save to PSU, XPS/SPS, or CBS "
            "without replacing existing output."
        )
        self._convert_folder_btn.clicked.connect(self._convert_save_folder)
        right_layout.addWidget(self._convert_folder_btn)
        self._batch_convert_btn = QPushButton("Batch Convert Save Packages… (Experimental)")
        self._batch_convert_btn.clicked.connect(self._batch_convert_packages)
        right_layout.addWidget(self._batch_convert_btn)
        self._folder_to_psu_btn = QPushButton("Convert Extracted Save Folder to PSU… (Experimental)")
        self._folder_to_psu_btn.setToolTip(
            "Convert an extracted save folder to PSU without overwriting; nested directories are unsupported."
        )
        self._folder_to_psu_btn.clicked.connect(self._folder_to_psu)
        right_layout.addWidget(self._folder_to_psu_btn)
        self._folder_to_xps_btn = QPushButton("Convert Extracted Save Folder to XPS/SPS… (Experimental)")
        self._folder_to_xps_btn.setToolTip(
            "Convert one flat extracted save without replacing an existing package."
        )
        self._folder_to_xps_btn.clicked.connect(self._folder_to_xps)
        right_layout.addWidget(self._folder_to_xps_btn)

        right_scroll = QScrollArea()
        right_scroll.setWidgetResizable(True)
        right_scroll.setFrameShape(QFrame.Shape.NoFrame)
        right_scroll.setMinimumWidth(0)
        right_widget.setMinimumWidth(0)
        right_scroll.setWidget(right_widget)
        self._right_scroll = right_scroll
        splitter.addWidget(right_scroll)
        splitter.setSizes([240, 460])
        self._splitter = splitter
        splitter_moved = getattr(splitter, "splitterMoved", None)
        if callable(getattr(splitter_moved, "connect", None)):
            splitter_moved.connect(self._save_splitter_sizes)
        self._restore_splitter_sizes()

        content.addWidget(splitter, 1)

        self._restore_save_filters()
        self._search_edit.textChanged.connect(lambda *_: self._filter_timer.start())
        self._sort_combo.currentIndexChanged.connect(self._on_save_filter_changed)
        self.refresh()

    def _on_save_selected(self, idx: int) -> None:
        self._update_save_actions()
        if getattr(self, "_saves_loading", False) or getattr(self, "_save_selection_syncing", False):
            return
        item = self._saves_list.currentItem()
        if item is None:
            self._clear_selected_save_state("clearing memory card save selection")
            return
        save_name = item.data(Qt.ItemDataRole.UserRole)
        if not isinstance(save_name, str) or not save_name:
            self._clear_selected_save_state("clearing memory card save selection")
            return
        self._remember_selected_save(save_name)

    def set_game_context(self, game, assignments=()):
        """Show read-only PCSX2 slot assignments for a Library-selected game."""
        self._game_context = game
        self._game_assignments = [
            item for item in assignments if isinstance(item, dict)
        ]
        self._render_game_context()

    def clear_game_context(self):
        self._game_context = None
        self._game_assignments = []
        self._render_game_context()

    def _render_game_context(self):
        label = getattr(self, "_game_context_lbl", None)
        button = getattr(self, "_clear_game_context_btn", None)
        if label is None or button is None:
            return
        if self._game_context is None:
            label.setText("No game selected from My Library.")
            label.setToolTip("")
            button.setEnabled(False)
            return
        button.setEnabled(True)
        game_name = (
            getattr(self._game_context, "display_name", "")
            or getattr(self._game_context, "title", "")
            or getattr(self._game_context, "filename", "")
            or "Selected game"
        )
        lines = [f"From My Library: {game_name}"]
        if not self._game_assignments:
            lines.append(
                "No explicit card filename or enabled-slot assignment was found in the selected PCSX2 configuration."
            )
        else:
            for item in self._game_assignments:
                scope = "Shared config" if item.get("scope") == "shared" else "Per-game config"
                confidence = item.get("match_confidence", "")
                if item.get("ambiguous"):
                    scope += " · ambiguous match"
                elif confidence == "detected_crc":
                    scope += " · detected CRC match"
                elif confidence == "known_crc":
                    scope += " · known CRC only"
                elif confidence == "serial_only":
                    scope += " · serial only"
                if item.get("is_multitap_control"):
                    state = "on" if item.get("multitap_enabled") else "off"
                    lines.append(f"{item.get('slot_label')}: {state} ({scope})")
                    continue
                state = (
                    "enabled" if item.get("enabled") is True
                    else "disabled" if item.get("enabled") is False
                    else "enable state inherited/default"
                )
                filename = item.get("path") or item.get("filename") or "no explicit filename"
                multitap = item.get("multitap_enabled")
                if multitap is not None:
                    state += f"; multitap {'on' if multitap else 'off'}"
                slot_label = item.get("slot_label") or f"Slot {item.get('slot')}"
                lines.append(
                    f"{slot_label}: {filename} · {state} ({scope})"
                )
        lines.append(
            "Configuration values are not confirmed runtime state. Close PCSX2 before changing settings or cards."
        )
        label.setText("\n".join(lines))
        label.setToolTip("\n".join(lines))

    def _edit_pcsx2_card_assignments(self):
        """Edit only explicit PCSX2 card settings after preview and confirmation."""
        from src.core.pcsx2_layout import (
            discover_pcsx2,
            match_pcsx2_game_settings,
        )
        from src.core.pcsx2_memory_card_config import (
            PCSX2CardConfigError,
            apply_pcsx2_card_config_edit,
            preview_pcsx2_card_config_edit,
        )

        selected = str(getattr(self.config, "pcsx2_path", "") or "")
        if not selected or not Path(selected).exists():
            selected = QFileDialog.getExistingDirectory(
                self, "Select PCSX2 configuration folder",
                str(Path.home()),
            )
            if not selected:
                return
        try:
            discovery = discover_pcsx2(selected)
            if not discovery.get("config_path"):
                raise PCSX2CardConfigError(
                    "No PCSX2 configuration file was found under that selection."
                )
            matches = (
                match_pcsx2_game_settings(
                    self._game_context, discovery.get("game_settings", [])
                )
                if self._game_context is not None else []
            )
            detected_matches = [
                item for item in matches
                if item.get("match_confidence") == "detected_crc"
            ]
            scopes = ["Shared configuration"]
            if len(detected_matches) == 1:
                scopes.append("Selected release (detected CRC)")
            scope_label, accepted = QInputDialog.getItem(
                self, "PCSX2 assignment scope",
                "Choose which configuration to edit:",
                scopes, 0, False,
            )
            if not accepted:
                return
            per_game = scope_label.startswith("Selected release")
            game_entry = detected_matches[0] if per_game else None
            target_path = str(game_entry.get("path")) if per_game else str(discovery["config_path"])
            target_settings = (
                game_entry.get("settings", {}) if per_game
                else discovery.get("settings", {})
            )
            options_by_section = {}
            for section, options in (target_settings or {}).items():
                if isinstance(options, dict):
                    options_by_section[str(section).casefold()] = {
                        str(key).casefold(): value for key, value in options.items()
                    }
            shared_options = {}
            if per_game:
                for section, options in (discovery.get("settings", {}) or {}).items():
                    if isinstance(options, dict):
                        shared_options[str(section).casefold()] = {
                            str(key).casefold(): value for key, value in options.items()
                        }

            dialog = QDialog(self)
            dialog.setWindowTitle("PCSX2 memory-card assignments")
            dialog.setMinimumWidth(560)
            form = QFormLayout(dialog)
            form.addRow(QLabel(
                f"Target: {'per-game release settings' if per_game else 'shared settings'}\n"
                f"{target_path}"
            ))
            slot_controls = []
            slots = [
                ("Slot 1", "Slot1"),
                ("Slot 2", "Slot2"),
                ("Port 1 · multitap slot 1", "Multitap1_Slot1"),
                ("Port 1 · multitap slot 2", "Multitap1_Slot2"),
                ("Port 1 · multitap slot 3", "Multitap1_Slot3"),
                ("Port 2 · multitap slot 1", "Multitap2_Slot1"),
                ("Port 2 · multitap slot 2", "Multitap2_Slot2"),
                ("Port 2 · multitap slot 3", "Multitap2_Slot3"),
            ]
            for label_text, prefix in slots:
                section = "memorycards"
                filename_key = f"{prefix}_Filename".casefold()
                enabled_key = f"{prefix}_Enable".casefold()
                explicit = options_by_section.get(section, {})
                inherited = shared_options.get(section, {})
                filename_edit = QLineEdit()
                filename_edit.setClearButtonEnabled(True)
                filename_edit.setAccessibleName(f"{label_text} card file")
                if filename_key in explicit:
                    filename_edit.setText(str(explicit[filename_key]))
                elif per_game and filename_key in inherited:
                    filename_edit.setPlaceholderText(
                        f"Inherited: {inherited[filename_key]}"
                    )
                else:
                    filename_edit.setPlaceholderText("Not explicitly configured")
                enabled = QCheckBox("Enabled")
                enabled.setTristate(True)
                enabled.setAccessibleName(f"{label_text} enabled state")
                if enabled_key in explicit:
                    enabled.setCheckState(
                        Qt.CheckState.Checked
                        if str(explicit[enabled_key]).casefold() in {"true", "1", "yes"}
                        else Qt.CheckState.Unchecked
                    )
                elif per_game and enabled_key in inherited:
                    enabled.setCheckState(
                        Qt.CheckState.Checked
                        if str(inherited[enabled_key]).casefold() in {"true", "1", "yes"}
                        else Qt.CheckState.Unchecked
                    )
                else:
                    enabled.setCheckState(Qt.CheckState.PartiallyChecked)
                row = QWidget()
                row_layout = QHBoxLayout(row)
                row_layout.setContentsMargins(0, 0, 0, 0)
                row_layout.addWidget(filename_edit, 1)
                row_layout.addWidget(enabled)
                form.addRow(label_text, row)
                slot_controls.append((
                    prefix, filename_edit, enabled,
                    filename_edit.text(), enabled.checkState(),
                ))

            multitap_controls = []
            for port_num in (1, 2):
                key = f"multitapport{port_num}"
                explicit = options_by_section.get("pad", {})
                inherited = shared_options.get("pad", {})
                control = QCheckBox(f"Enable multitap on port {port_num}")
                control.setTristate(True)
                control.setAccessibleName(f"Enable PCSX2 multitap on port {port_num}")
                value = explicit.get(key)
                if value is None and per_game:
                    value = inherited.get(key)
                control.setCheckState(
                    Qt.CheckState.PartiallyChecked if value is None
                    else Qt.CheckState.Checked
                    if str(value).casefold() in {"true", "1", "yes"}
                    else Qt.CheckState.Unchecked
                )
                form.addRow(control)
                multitap_controls.append((key, control, control.checkState()))

            buttons = QDialogButtonBox(
                QDialogButtonBox.StandardButton.Ok
                | QDialogButtonBox.StandardButton.Cancel
            )
            buttons.accepted.connect(dialog.accept)
            buttons.rejected.connect(dialog.reject)
            form.addRow(buttons)
            if dialog.exec() != QDialog.DialogCode.Accepted:
                return

            changes = {"MemoryCards": {}, "Pad": {}}
            for prefix, filename_edit, enabled, old_filename, old_enabled in slot_controls:
                filename = filename_edit.text()
                if filename != old_filename:
                    changes["MemoryCards"][f"{prefix}_Filename"] = filename
                if enabled.checkState() != old_enabled:
                    if enabled.checkState() != Qt.CheckState.PartiallyChecked:
                        changes["MemoryCards"][f"{prefix}_Enable"] = (
                            enabled.checkState() == Qt.CheckState.Checked
                        )
            for key, control, old_state in multitap_controls:
                if control.checkState() != old_state:
                    if control.checkState() != Qt.CheckState.PartiallyChecked:
                        changes["Pad"][f"MultitapPort{key[-1]}"] = (
                            control.checkState() == Qt.CheckState.Checked
                        )
            changes = {section: values for section, values in changes.items() if values}
            if not changes:
                QMessageBox.information(
                    self, "No changes", "No PCSX2 assignment values were changed."
                )
                return

            preview = preview_pcsx2_card_config_edit(
                discovery, changes,
                scope="per_game" if per_game else "shared",
                game=self._game_context if per_game else None,
            )
            change_lines = [
                f"[{section}] {key} = {value}"
                for section, key, value in preview.changes
            ]
            confirmation = QMessageBox(self)
            confirmation.setIcon(QMessageBox.Icon.Warning)
            confirmation.setWindowTitle("Confirm PCSX2 configuration change")
            confirmation.setText(
                "Close PCSX2 before continuing. A verified backup will be created before "
                "the selected settings are changed."
            )
            confirmation.setInformativeText(
                f"Target: {preview.config_path}\n\n" + "\n".join(change_lines)
                + "\n\nContinue?"
            )
            confirmation.setStandardButtons(
                QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No
            )
            confirmation.setDefaultButton(QMessageBox.StandardButton.No)
            if confirmation.exec() != QMessageBox.StandardButton.Yes:
                return
            backup = apply_pcsx2_card_config_edit(preview, confirm=True)
            refreshed = discover_pcsx2(selected)
            if self._game_context is not None:
                from src.core.pcsx2_layout import interpret_pcsx2_memory_card_assignments
                self.set_game_context(
                    self._game_context,
                    interpret_pcsx2_memory_card_assignments(
                        self._game_context, refreshed
                    ),
                )
            QMessageBox.information(
                self, "Assignments updated",
                f"PCSX2 settings were updated and verified.\n\nBackup:\n{backup}",
            )
        except Exception as exc:
            QMessageBox.warning(self, "PCSX2 assignment update failed", str(exc))

    def refresh(self):
        """Reload cards from configured, detected, and user-added locations."""
        self._card_combo.blockSignals(True)
        self._card_combo.clear()
        self._card_combo.addItem("— Select a memory card —", "")

        panel_state = self._panel_state_bucket()
        custom_directories = panel_state.get("discovery_directories", [])
        if not isinstance(custom_directories, list):
            custom_directories = []
        discovery = discover_memcards(self.config, custom_directories)
        if os.name == "nt":
            pending = []
            for location in discovery.directories:
                if location.status == "available":
                    pending.extend(list_pending_single_save_deletions(location.path))
            pending = list(dict.fromkeys(pending))
            if pending:
                answer = QMessageBox.question(
                    self,
                    "Recover interrupted memory-card deletion",
                    f"{len(pending)} interrupted image-card deletion transaction(s) "
                    "were found. Recovery restores the original image when its "
                    "identity is unambiguous and never overwrites an unexpected file. "
                    "Continue?",
                    QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
                    QMessageBox.StandardButton.No,
                )
                failures = []
                if answer == QMessageBox.StandardButton.Yes:
                    for journal in pending:
                        try:
                            recover_single_save_delete(journal)
                        except Exception as exc:
                            failures.append((journal, str(exc)))
                    if len(failures) < len(pending):
                        self.emit_status(
                            f"Checked {len(pending)} interrupted image-card deletion "
                            "transaction(s); see discovery warnings for any unresolved state."
                        )
                    discovery = discover_memcards(self.config, custom_directories)
                else:
                    failures = [
                        (journal, "Interrupted deletion remains pending; recovery was not started.")
                        for journal in pending
                    ]
                for journal, detail in failures:
                    discovery.directories.append(MemoryCardDirectory(
                        str(Path(journal).parent),
                        "image-card deletion recovery",
                        "recovery required",
                        f"{Path(journal).name}: {detail}",
                    ))
        name_counts = {}
        for path in discovery.cards:
            name_counts[Path(path).name.casefold()] = (
                name_counts.get(Path(path).name.casefold(), 0) + 1
            )
        assignment_labels = {}
        for assignment in self._game_assignments:
            if assignment.get("ambiguous") or (
                assignment.get("scope") == "per_game"
                and assignment.get("match_confidence") != "detected_crc"
            ):
                continue
            assigned_path = assignment.get("path", "")
            if not assigned_path:
                continue
            if not assigned_path:
                continue
            identity = os.path.normcase(os.path.abspath(assigned_path))
            label = f"Slot {assignment.get('slot')} configured"
            assignment_labels.setdefault(identity, []).append(label)
        for path in discovery.cards:
            card_path = Path(path)
            label = card_path.name
            if card_path.is_dir():
                label += " [Folder · read-only experimental]"
            if name_counts[card_path.name.casefold()] > 1:
                label = f"{label} — {card_path.parent.name}"
            tags = assignment_labels.get(os.path.normcase(os.path.abspath(path)), [])
            if tags:
                label += " [" + ", ".join(dict.fromkeys(tags)) + "]"
            self._card_combo.addItem(label, path)
            set_item_data = getattr(self._card_combo, "setItemData", None)
            if callable(set_item_data):
                set_item_data(self._card_combo.count() - 1, path, Qt.ItemDataRole.ToolTipRole)

        status = getattr(self, "_discovery_status", None)
        if status is not None:
            warnings = [item for item in discovery.directories if item.status != "available"]
            if discovery.cards:
                message = f"{len(discovery.cards)} memory card(s) found (images and validated folders)."
            else:
                message = "No cards found. Browse for an image, right-click Browse for a folder card, or add a search folder."
            if warnings:
                message += f" {len(warnings)} search location(s) need attention:"
                message += "\n" + "\n".join(
                    f"• {item.path}: {item.diagnostic}"
                    for item in warnings[:4]
                )
                if len(warnings) > 4:
                    message += f"\n• {len(warnings) - 4} additional location(s) not shown."
            status.setText(message)

        self._restore_selected_card()
        self._card_combo.blockSignals(False)
        self._load_saves()

    def _add_card_directory(self):
        panel_state = self._panel_state_bucket()
        current = panel_state.get("discovery_directories", [])
        directories = list(current) if isinstance(current, list) else []
        path = QFileDialog.getExistingDirectory(
            self,
            "Add Memory Card Search Folder",
            directories[-1] if directories else (self.config.memcards_path or ""),
        )
        if not path:
            return
        identity = os.path.normcase(os.path.abspath(path))
        if not any(
            os.path.normcase(os.path.abspath(item)) == identity
            for item in directories
            if isinstance(item, str)
        ):
            directories.append(path)
        panel_state["discovery_directories"] = directories
        try:
            save_config(self.config)
        except Exception as exc:
            logger.warning("Could not save memory card search folders: %s", exc)
        self.refresh()

    def _on_card_selected(self, idx: int):
        path = self._card_combo.itemData(idx)
        self._current_card = path or ""
        self._remember_selected_card(self._current_card)
        self._load_saves()

    def _browse_card(self):
        last_paths = self._last_paths_bucket()
        path, _ = QFileDialog.getOpenFileName(
            self,
            "Open Memory Card",
            last_paths.get("memcard_card_dir", self.config.memcards_path or ""),
            "Memory Cards (*.ps2 *.mcd *.mc2 *.bin *.mcr);;All Files (*)",
        )
        if path:
            self._remember_last_path("memcard_card_dir", str(Path(path).parent))
            self._select_card_path(path)

    def _select_card_path(self, path):
        idx = self._card_combo.findData(path)
        if idx < 0:
            self._card_combo.addItem(Path(path).name, path)
            idx = self._card_combo.count() - 1
        self._card_combo.setCurrentIndex(idx)

    def _browse_folder_card(self):
        path = QFileDialog.getExistingDirectory(
            self, "Open PCSX2 Folder Card (Experimental)",
            self._last_paths_bucket().get("memcard_card_dir", self.config.memcards_path or ""),
        )
        if path:
            try:
                inspect_folder_memory_card(path)
            except (FolderMemoryCardError, OSError) as exc:
                QMessageBox.warning(self, "Folder Card Not Opened", str(exc))
                return
            state = self._panel_state_bucket()
            current = state.get("discovery_directories", [])
            directories = list(current) if isinstance(current, list) else []
            identity = os.path.normcase(os.path.abspath(path))
            if not any(
                os.path.normcase(os.path.abspath(item)) == identity
                for item in directories if isinstance(item, str)
            ):
                directories.append(path)
            state["discovery_directories"] = directories
            self._remember_last_path("memcard_card_dir", str(Path(path).parent))
            self._select_card_path(path)
            self.refresh()

    def _load_saves(self):
        self._saves_loading = True
        self._all_saves = []
        self._shown_saves = []
        self._card_exists = False
        self._card_valid = False
        self._folder_card = False
        self._ps1_card = False
        self._saves_summary.setText("")
        try:
            self._saves_list.clear()

            if not self._current_card:
                self._info_lbl.setText(
                    "No memory card selected\n"
                    "Choose a card above or browse for a card image."
                )
                self._show_saves_empty("Choose a memory card to browse its saves.", "browse", "Browse Cards")
                return

            card_path = Path(self._current_card)
            if not card_path.is_file() and card_path.is_dir():
                self._folder_card = True
                self._load_folder_saves(card_path)
                return
            if not card_path.is_file():
                self._info_lbl.setText(
                    "File not found\n"
                    f"The selected memory card no longer exists:\n{card_path}"
                )
                self._show_saves_empty("The selected card no longer exists.", "browse", "Browse Cards")
                return

            self._card_exists = True
            card_stat = card_path.stat()
            size_bytes = card_stat.st_size
            if size_bytes == 131072:
                try:
                    inspection = inspect_ps1_card(card_path)
                except PS1CardError as exc:
                    self._info_lbl.setText(
                        f"File: {card_path.name}\n128 KiB image; PS1 inspection failed: {exc}"
                    )
                    self._show_saves_empty("PS1 card is invalid or unsupported.", "browse", "Choose Another Card")
                    return
                self._ps1_card = True
                self._card_exists = False
                self._all_saves = list(inspection.saves)
                self._info_lbl.setText(
                    f"File: {card_path.name}\nPS1 raw card · 128 KiB · experimental read-only\n"
                    f"{len(inspection.saves)} saves · {inspection.free_blocks} of 15 blocks free\n"
                    "Close PCSX2 before reading. PS1 card writes are unavailable."
                )
                self._apply_save_filters()
                return
            valid = is_valid_memcard(self._current_card)
            self._set_saves_placeholder_visible(False)

            try:
                modified = (
                    datetime.fromtimestamp(card_stat.st_mtime).astimezone().strftime(
                        "%Y-%m-%d %H:%M"
                    )
                    if isinstance(getattr(card_stat, "st_mtime", None), (int, float))
                    else "unavailable"
                )
            except (OSError, OverflowError, ValueError):
                modified = "unavailable"
            card_info = (
                f"File: {card_path.name}\n"
                f"Image size: {size_bytes:,} bytes\n"
                f"Last modified: {modified}\n"
                "Recognition: PS2 image header detected; filesystem inspection in progress."
            )
            self._info_lbl.setText(card_info)

            if not valid:
                self._info_lbl.setText(
                    f"File: {card_path.name}\n"
                    f"Image size: {size_bytes:,} bytes\n"
                    "Recognition: Unrecognized or malformed image."
                )
                self._show_saves_empty("This file is not a valid PS2 memory card.", "browse", "Choose Another Card")
                return

            try:
                inspection = inspect_memory_card(self._current_card)
                self._all_saves = list(inspection.saves)
                self._card_valid = True
            except (MemoryCardBackendError, MemoryCardError) as exc:
                logger.warning("Failed to load memory card saves for %s: %s", self._current_card, exc)
                self._info_lbl.setText(
                    card_info
                    + f"Filesystem: damaged or unsupported — {exc}\n"
                    "Writable filesystem operations are unavailable."
                )
                self._show_saves_empty(f"Card inspection failed: {exc}", "refresh", "Retry")
                return
            self._info_lbl.setText(
                f"File: {card_path.name}\n"
                f"Image size: {size_bytes:,} bytes · {inspection.format_name}\n"
                f"Filesystem: validated, read-only inspection · {len(inspection.saves)} save directory(ies)\n"
                f"Card geometry: {inspection.physical_capacity_bytes:,} bytes data capacity\n"
                f"Filesystem allocation: {inspection.used_bytes:,} used / "
                f"{inspection.allocatable_capacity_bytes:,} bytes · "
                f"{inspection.free_bytes:,} free\n"
                f"ECC pages checked: {inspection.ecc_pages_checked:,}"
            )
            self._apply_save_filters()
        except OSError as exc:
            logger.warning("Could not inspect memory card %s: %s", self._current_card, exc)
            self._info_lbl.setText(f"Could not read card: {exc}")
            self._show_saves_empty(f"Could not read card: {exc}", "refresh", "Retry")
        finally:
            self._saves_loading = False
            self._update_save_actions()

    def _load_folder_saves(self, card_path):
        self._card_exists = True
        try:
            inspection = inspect_folder_memory_card(card_path)
        except FolderMemoryCardError as exc:
            self._info_lbl.setText(
                f"Folder: {card_path.name}\nExperimental read-only folder card\n"
                f"Inspection failed: {exc}\nNo save or card modifications are available."
            )
            self._show_saves_empty(f"Folder-card inspection failed: {exc}", "refresh", "Retry")
            return
        self._all_saves = [
            SimpleNamespace(**vars(save), dir_name=save.name) for save in inspection.saves
        ]
        self._card_valid = True
        folder_writes, write_reason = folder_card_write_support(card_path)
        transaction_guidance = (
            "Folder-card transactions are unavailable: "
            f"{write_reason} Use a memory-card image for changes.\n"
            if not folder_writes else
            "Selected-save deletion, recovery, export, and single-save imports are "
            "experimental and require the verified filesystem backend. Copy, move, "
            "batch operations, raw-page operations and whole-card restore remain unavailable.\n"
        )
        self._info_lbl.setText(
            f"Folder: {card_path.name}\n{inspection.format_name}\n"
            f"Experimental · {len(inspection.saves)} save directory(ies)\n"
            f"Declared virtual capacity: {inspection.physical_capacity_bytes:,} bytes\n"
            f"Stored save files: {inspection.stored_file_bytes:,} bytes\n"
            f"{transaction_guidance}"
            "No independent guest filesystem validation. Unsupported or ambiguous ordering "
            "metadata falls back to deterministic host-name order; index-controlled timestamps "
            "may be unknown. Compatibility is not emulator-verified.\n"
            + "\n".join(inspection.diagnostics)
        )
        self._apply_save_filters()
        if not inspection.saves:
            self._show_saves_empty(
                "No saves found. This experimental folder card is read-only.", "refresh", "Refresh",
            )

    def _save_export_identity(self, card):
        if not getattr(self, "_folder_card", False):
            return card_file_identity(card)
        inspection = inspect_folder_memory_card(card)
        root = Path(card)
        paths = [root, *sorted(root.rglob("*"))]
        identities = []
        for path in paths:
            info = path.lstat()
            if (path.is_symlink()
                    or getattr(info, "st_file_attributes", 0)
                    & getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x400)):
                raise FolderMemoryCardError("Folder card contains a linked entry.")
            if stat.S_ISREG(info.st_mode):
                identity = card_file_identity(str(path))
            elif stat.S_ISDIR(info.st_mode):
                identity = (info.st_dev, info.st_ino, info.st_mtime_ns, info.st_ctime_ns)
            else:
                raise FolderMemoryCardError("Folder card contains an unsupported entry.")
            identities.append((str(path.relative_to(root)), identity))
        return inspection, tuple(identities)

    def _export_complete_save_directory(self, card, directory, destination):
        if getattr(self, "_folder_card", False):
            return export_folder_save_directory(card, directory, destination)
        return export_save_directory(card, directory, destination)

    def _create_card(self):
        """Create a formatted image or an unformatted native folder card."""
        # Get destination folder — prefer configured memcards dir
        cards_dir = self.config.memcards_path
        if not cards_dir:
            last_paths = self._last_paths_bucket()
            cards_dir = QFileDialog.getExistingDirectory(
                self,
                "Choose folder for new memory card",
                last_paths.get("memcard_new_card_dir", ""),
            )
            if not cards_dir:
                return
            self._remember_last_path("memcard_new_card_dir", cards_dir)

        name, ok = QInputDialog.getText(
            self,
            "New Memory Card",
            "Card filename (without extension):",
            text="MemoryCard1",
        )
        if not ok or not name.strip():
            return

        filename = name.strip()
        if (
            filename.endswith(".")
            or any(ord(char) < 32 or char in '<>:"/\\|?*' for char in filename)
            or filename.split(".")[0].upper() in (
                "CON", "PRN", "AUX", "NUL",
                *(f"COM{i}" for i in range(1, 10)), *(f"LPT{i}" for i in range(1, 10)),
            )
        ):
            QMessageBox.warning(
                self, "Invalid Card Filename",
                "Enter a single filename, not a path. Avoid Windows reserved "
                "names, special characters, and a trailing period.",
            )
            return
        capacity, accepted = QInputDialog.getItem(
            self,
            "Memory Card Capacity",
            "Choose a formatted image capacity or an experimental folder card:",
            ["8 MiB (most compatible)", "16 MiB", "32 MiB (may have game compatibility issues)",
             "64 MiB (may have game compatibility issues)",
             "Folder card (experimental, unformatted)"],
            0,
            False,
        )
        if not accepted:
            return
        folder_card = capacity.startswith("Folder card")
        if folder_card:
            if filename.lower().endswith(".ps2"):
                filename = filename[:-4] + ".ps2"
            else:
                filename += ".ps2"
        elif not filename.lower().endswith(".ps2"):
            filename += ".ps2"
        dest_path = str(Path(cards_dir) / filename)

        try:
            if folder_card:
                path = create_folder_memory_card(dest_path)
                QMessageBox.information(
                    self, "Folder Card Created",
                    f"Unformatted PCSX2 folder card created at:\n{path}\n\n"
                    "Select it in PCSX2 and format it in the PS2 browser before use. "
                    "This application cannot inspect it until PCSX2 has written a formatted "
                    "superblock, so it is not selected here. No index or guest metadata was "
                    "fabricated. Folder cards "
                    "are subject to PCSX2's virtual capacity and filtering, and host storage "
                    "limits; no capacity is configured here. Compatibility has not been tested "
                    "in PCSX2. On Windows, directory durability is best-effort.",
                )
                self.emit_status(f"Created unformatted folder card: {filename}")
                return
            size_mb = int(capacity.split()[0])
            path = create_formatted_memcard(dest_path, size_mb=size_mb)
            QMessageBox.information(
                self,
                "Memory Card Created",
                f"Formatted {size_mb} MiB memory-card image created and validated at:\n{path}\n\n"
                "PCSX2 notes that 32 and 64 MiB cards may have game compatibility issues. "
                "The card was not tested in PCSX2 by this application.",
            )
            self.emit_status(f"Created memory card: {filename}")
            self._select_card_path(path)
        except (MemoryCardError, FolderCardCreationError) as exc:
            QMessageBox.critical(self, "Error", str(exc))

    def _export_selected(self):
        save = self._selected_save()
        if save is None:
            QMessageBox.information(self, "No Selection", "Please select a save to export.")
            return
        self._export_saves("Selected Save", [save])

    def _export_ps1_save(self):
        save = self._selected_save()
        if not self._ps1_card or save is None or self._export_busy or self._write_busy:
            return
        card = self._current_card
        try:
            identity = card_file_identity(card)
            path, _ = QFileDialog.getSaveFileName(
                self, "Export PS1 Save", "save.mcs", "PS1 MCS Save (*.mcs)",
            )
            if not path:
                return
            if (self._current_card != card or self._selected_save() != save
                    or card_file_identity(card) != identity):
                raise PS1CardError("Card or selection changed; refresh and try again.")
            export_ps1_mcs(card, save.dir_name, path, expected_identity=identity)
            self.emit_status("PS1 save exported; existing files were not replaced.")
        except (PS1CardError, MemoryCardError, OSError) as exc:
            QMessageBox.warning(self, "PS1 Export Failed", str(exc))

    def _export_save_folder(self):
        if self._export_busy or self._write_busy or not self._card_valid:
            return
        folder_card = getattr(self, "_folder_card", False)
        save = self._selected_save()
        if save is None:
            QMessageBox.information(self, "No Selection", "Select a save folder to export.")
            return

        if folder_card:
            self._export_single_folder_card_save()
            return

        card = self._current_card
        save_name = save.dir_name
        self._export_busy = True
        self._update_save_actions()
        try:
            identity = (
                self._save_export_identity(card) if folder_card else None
            )
            destination = QFileDialog.getExistingDirectory(
                self, "Export Complete Save Folder",
                self._last_paths_bucket().get("memcard_export_dir", ""),
            )
            if not destination:
                return
            if (
                self._current_card != card
                or not self._card_valid
                or self._selected_save() is None
                or self._selected_save().dir_name != save_name
                or (identity is not None and self._save_export_identity(card) != identity)
            ):
                raise MemoryCardError(
                    "Card or save selection changed while choosing the destination; no export was made."
                )
            self._remember_last_path("memcard_export_dir", destination)
            exported = self._export_complete_save_directory(card, save_name, destination)
            if identity is not None and self._save_export_identity(card) != identity:
                raise MemoryCardError(
                    f"Source changed during export. Keep the output for verification:\n{exported}"
                )
            QMessageBox.information(
                self, "Save Folder Exported",
                f"Complete save files were extracted to:\n{exported}\n\n"
                "The source card was not modified. The hidden metadata sidecar "
                "preserves PS2 attributes and timestamps.",
            )
            self.emit_status(f"Exported save folder {save_name}.")
        except (MemoryCardError, FolderMemoryCardError, OSError) as exc:
            QMessageBox.warning(self, "Save Export Failed", str(exc))
        finally:
            self._export_busy = False
            self._update_save_actions()

    def _selected_save_directories(self):
        selected = {
            item.data(Qt.ItemDataRole.UserRole)
            for item in self._saves_list.selectedItems()
        }
        return tuple(save.dir_name for save in self._shown_saves if save.dir_name in selected)

    def _show_batch_save_menu(self, position):
        from PyQt6.QtWidgets import QMenu

        menu = QMenu(self)
        directories = self._selected_save_directories()
        enabled = (
            bool(directories) and self._card_valid
            and not (self._export_busy or self._write_busy)
        )
        for label, callback in self._batch_save_menu_actions(len(directories)):
            action = menu.addAction(label)
            action.setEnabled(enabled)
            action.triggered.connect(callback)
        menu.exec(self._saves_list.viewport().mapToGlobal(position))

    def _batch_save_menu_actions(self, selected_count):
        """Extension point for additional selected-save batch workflows."""
        if getattr(self, "_folder_card", False):
            if not self._card_valid or not self._current_card:
                return ()
        actions = (
            (f"Back Up Selected Save Folders… ({selected_count})", self._export_selected_save_folders),
        )
        if getattr(self, "_folder_card", False):
            actions += (
                (f"Copy Selected Saves to Image Card… ({selected_count}, Experimental)",
                 self._copy_selected_saves),
            )
            if self._card_valid and self._current_card:
                supported, _reason = folder_card_write_support(self._current_card)
                if supported:
                    actions += (
                        (
                            f"Delete Selected Folder-Card Saves… ({selected_count}, Experimental)",
                            self._delete_selected_folder_saves,
                        ),
                    )
        else:
            actions += (
                (f"Delete Selected Saves… ({selected_count}, Experimental)", self._delete_selected_saves),
                (f"Copy Selected Saves to Card… ({selected_count}, Experimental)", self._copy_selected_saves),
                self._batch_move_menu_action(selected_count),
            )
        return actions

    def _confirm_batch_write(self, title, text, details, *, folder_card=False):
        question = QMessageBox(self)
        question.setWindowTitle(title)
        question.setTextFormat(Qt.TextFormat.PlainText)
        question.setIcon(QMessageBox.Icon.Warning)
        if folder_card:
            safeguard = (
                "\n\nClose PCSX2 first. Keep the verified raw save, extracted backup, "
                "root-index backup and recovery record. Cancellation is checked between saves "
                "and during staging; allow an active transaction to finish or roll back. "
                "Inspect retained recovery data after any failed or interrupted operation."
            )
        else:
            safeguard = (
                "\n\nClose PCSX2 first. This batch is not atomic: every attempted write "
                "requires its own verified full-card backup. Cancellation stops between saves. "
                "Inspect the card and backups before retrying any failed or uncertain item."
            )
        question.setText(text + safeguard)
        question.setDetailedText(details)
        question.setStandardButtons(QMessageBox.StandardButton(
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No
        ))
        question.setDefaultButton(QMessageBox.StandardButton.No)
        return question.exec() == QMessageBox.StandardButton.Yes

    def _batch_write_selection_matches(self, card, names):
        return (
            self._current_card == card and self._card_valid
            and not getattr(self, "_folder_card", False)
            and self._selected_save_directories() == names
        )

    def _run_workspace_phase(self, title, count, operation):
        from PyQt6.QtCore import QEventLoop
        from PyQt6.QtWidgets import QProgressDialog
        from src.ui.memcard_batch_worker import BatchProgress, BatchWorker

        worker = BatchWorker(operation)
        dialog = QProgressDialog(
            "Working in the background. Cancellation takes effect between items.",
            "Cancel", 0, count, None,
        )
        dialog.setWindowTitle(title)
        dialog.setAttribute(Qt.WidgetAttribute.WA_QuitOnClose, False)
        dialog.setWindowModality(Qt.WindowModality.ApplicationModal)
        dialog.setMinimumDuration(0)
        dialog.setAutoClose(False)
        dialog.setAutoReset(False)
        dialog.canceled.connect(worker.cancel_event.set)
        receiver = BatchProgress(dialog)
        worker.progress.connect(receiver.update, Qt.ConnectionType.QueuedConnection)
        loop = QEventLoop()
        worker.finished.connect(loop.quit)
        self._workspace_guard.worker = worker
        if self._workspace_guard.closed:
            worker.cancel_event.set()
        dialog.show()
        worker.start()
        try:
            loop.exec()
        finally:
            # Application shutdown can end nested loops before the worker.
            if worker.isRunning():
                worker.cancel_event.set()
            worker.wait()
            self._workspace_guard.worker = None
            cancelled = worker.cancel_event.is_set()
            dialog.canceled.disconnect(worker.cancel_event.set)
            dialog.close()
            dialog.deleteLater()
            worker.deleteLater()
        if worker.error is not None:
            raise worker.error
        return worker.result, cancelled

    def _workspace_confirmation(self, title, text, details):
        box = QMessageBox(self)
        box.setWindowTitle(title)
        box.setTextFormat(Qt.TextFormat.PlainText)
        box.setIcon(QMessageBox.Icon.Warning)
        box.setText(text)
        box.setDetailedText(details)
        box.setStandardButtons(QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No)
        box.setDefaultButton(QMessageBox.StandardButton.No)
        return box.exec() == QMessageBox.StandardButton.Yes

    @staticmethod
    def _workspace_preview_details(preview):
        lines = []
        for index, item in enumerate(preview.items, 1):
            source = getattr(item, "source_path", None) or getattr(item, "source_directory", "")
            save_id = getattr(item, "directory_id", None) or getattr(item, "save_id", None)
            lines.append(f"{index}. {source}\nSave ID: {save_id or '(unavailable)'}")
            output = getattr(item, "output_path", None)
            if output:
                lines.append(f"Output: {output}")
            plan = getattr(item, "import_preview", None)
            if plan is not None:
                lines.append(
                    f"Size: {plan.total_size_bytes:,} bytes; initial free: {plan.free_bytes:,} bytes; "
                    f"estimated card space: {plan.estimated_size_bytes:,} bytes"
                )
            for warning in (tuple(getattr(item, "conflicts", ()))
                            + tuple(getattr(item, "metadata_warnings", ()))
                            + tuple(getattr(plan, "metadata_warnings", ()))):
                lines.append(f"WARNING: {warning}")
            if getattr(item, "error", None):
                lines.append(f"ERROR: {item.error}")
            lines.append("")
        return "\n".join(lines)

    def _show_workspace_result(self, title, result):
        lines = []
        for entry in result.items:
            item = entry.item
            source = getattr(item, "source_path", None) or getattr(item, "source_directory", "")
            lines.append(f"{source}: {entry.status}")
            if getattr(entry, "output_path", None):
                lines.append(f"Output: {entry.output_path}")
            if getattr(entry, "backup_path", None):
                lines.append(f"Verified card backup: {entry.backup_path}")
            if entry.error:
                lines.append(f"Details: {entry.error}")
            lines.append("")
        error = getattr(result, "error", None)
        outcome = getattr(result, "outcome", None) or (
            "cancelled" if getattr(result, "cancelled", False) else "finished"
        )
        succeeded = sum(entry.status == "succeeded" for entry in result.items)
        self._show_card_result(
            title,
            f"Outcome: {outcome}; succeeded {succeeded}/{len(result.items)}.\n"
            f"Stop reason: {getattr(result, 'stop_reason', None) or 'none'}\n"
            f"{error or ''}\n\n" + "\n".join(lines)
            + "\nBatches are not atomic. Inspect failures and uncertain outcomes before retrying; "
              "retain verified backups and verify saves in PCSX2.",
            failed=bool(error or succeeded != len(result.items)),
        )

    def _workspace_execute(self, title, prepare, execute, matches, summary):
        preview, cancelled = self._run_workspace_phase(
            f"{title} — Preview", 0, lambda cancel, progress: prepare(),
        )
        if cancelled or self._workspace_guard.closed:
            return
        if not matches():
            raise MemoryCardError("Card or selection changed during preview; nothing was written.")
        if not self._workspace_confirmation(
            title, summary(preview), self._workspace_preview_details(preview),
        ):
            return
        if self._workspace_guard.closed:
            return
        if not matches():
            raise MemoryCardError("Card or selection changed after confirmation; nothing was written.")
        result, _ = self._run_workspace_phase(
            title, len(preview.items),
            lambda cancel, progress: execute(preview, cancel, progress),
        )
        if self._workspace_guard.closed:
            logger.warning(
                "%s finished after its window closed: %s",
                title, "; ".join(
                    f"{getattr(item.item, 'source_path', None) or getattr(item.item, 'source_directory', '')}: "
                    f"{item.status}; backup={getattr(item, 'backup_path', None)}; "
                    f"output={getattr(item, 'output_path', None)}; error={item.error}"
                    for item in result.items
                ),
            )
        else:
            self._show_workspace_result(f"{title} — Results", result)

    def _begin_workspace(self):
        from src.ui.memcard_batch_worker import BatchGuard

        try:
            self._workspace_guard = BatchGuard(self)
        except RuntimeError as exc:
            self._show_card_result("Batch Workspace Busy", str(exc), failed=True)
            return False
        self._write_busy = True
        self._update_save_actions()
        return True

    def _finish_workspace(self, card=None):
        self._release_workspace(self._workspace_guard, card)

    def _release_workspace(self, guard, card=None):
        from PyQt6 import sip

        guard.release()
        self._write_busy = False
        if sip.isdeleted(self):
            return
        if card is not None and self._current_card == card:
            self._load_saves()
        self._update_save_actions()

    def _workspace_error(self, title, exc):
        from PyQt6 import sip

        if self._workspace_guard.closed or sip.isdeleted(self):
            logger.warning("%s after window closed: %s", title, exc)
        else:
            self._show_card_result(title, str(exc), failed=True)

    def _run_folder_backup_phase(self, title, operation):
        from PyQt6.QtCore import QEventLoop
        from src.ui.memcard_batch_worker import BatchWorker

        guard = self._workspace_guard
        worker = BatchWorker(operation)
        dialog = QProgressDialog(
            "Verifying the complete folder-card tree. Cancellation is checked during processing; "
            "any staging output is retained.",
            "Cancel", 0, 1000, None,
        )
        dialog.setWindowTitle(title)
        dialog.setAttribute(Qt.WidgetAttribute.WA_QuitOnClose, False)
        dialog.setWindowModality(Qt.WindowModality.ApplicationModal)
        dialog.setMinimumDuration(0)
        dialog.setAutoClose(False)
        dialog.setAutoReset(False)
        dialog.canceled.connect(worker.cancel_event.set)
        receiver = _FolderBackupProgress(dialog)
        worker.progress.connect(receiver.update, Qt.ConnectionType.QueuedConnection)
        loop = QEventLoop()
        worker.finished.connect(loop.quit)
        guard.worker = worker
        if guard.closed:
            worker.cancel_event.set()
        dialog.show()
        worker.start()
        try:
            loop.exec()
        finally:
            if worker.isRunning():
                worker.cancel_event.set()
            worker.wait()
            guard.worker = None
            cancelled = worker.cancel_event.is_set()
            dialog.canceled.disconnect(worker.cancel_event.set)
            dialog.close()
            dialog.deleteLater()
            worker.deleteLater()
        if worker.error is not None:
            raise worker.error
        return worker.result, cancelled, guard.closed

    @staticmethod
    def _folder_backup_linux_only():
        if sys.platform.startswith("linux") or os.name == "nt":
            return True
        QMessageBox.warning(
            None, "Folder-Card Backup Unavailable",
            "Whole-folder backup and restore are supported only on Linux and experimental "
            "Windows local NTFS. No source or destination was changed.",
        )
        return False

    @staticmethod
    def _folder_backup_limitations():
        if os.name == "nt":
            return (
                "Experimental Windows support requires local NTFS; bundles are backend-specific "
                "and must be restored on Windows. DACLs, alternate data streams, file attributes "
                "and modification times are verified. Reparse points, hard links, unsafe Windows "
                "names and case-insensitive path collisions are rejected. Owner, auditing, "
                "creation/access times and other host-specific metadata are not preserved."
            )
        return (
            "Linux only; bundles are backend-specific and must be restored on Linux. Extended "
            "attributes/ACLs and filesystem flags are rejected rather than preserved; "
            "alternate-stream preservation is not claimed. Ownership, birth/access times and "
            "other host-specific metadata are not preserved."
        )

    @staticmethod
    def _folder_backup_details(snapshot):
        return (
            f"Source: {snapshot.source_path}\n"
            f"Source type: {snapshot.source_kind}\n"
            f"Entries: {snapshot.entry_count:,}\n"
            f"Total file bytes: {snapshot.total_bytes:,}\n"
            f"Manifest SHA-256: {snapshot.manifest_sha256}\n"
            f"Entry identity SHA-256: {snapshot.entry_identity_sha256}"
        )

    def _backup_folder_card(self):
        from src.core.memory_card_folder_backup import (
            FolderCardBackupCancelled,
            FolderCardBackupError,
            backup_folder_card,
            preview_folder_card_backup,
        )

        if self._write_busy or self._export_busy:
            return
        if not self._folder_backup_linux_only():
            return
        if not self._folder_card or not self._card_valid or not self._current_card:
            QMessageBox.information(
                self, "Select a Folder Card",
                "Select a validated PCSX2 folder card before creating a whole-tree backup.",
            )
            return
        card = self._current_card
        if not self._begin_workspace():
            return
        guard = self._workspace_guard
        try:
            snapshot, cancelled, owner_closed = self._run_folder_backup_phase(
                "Preview Folder-Card Backup",
                lambda cancel, report: preview_folder_card_backup(
                    card,
                    progress=lambda done, total, path: report(
                        ("Previewing", path), int(done * 1000 / total) if total else 0, 1000
                    ),
                    cancel=cancel,
                ),
            )
            if cancelled or owner_closed or guard.closed:
                return
            matches = lambda: (
                self._current_card == card and self._folder_card and self._card_valid
            )
            if not matches():
                raise FolderCardBackupError(
                    "Selected folder card changed during preview; nothing was written."
                )
            default_parent = (
                self._last_paths_bucket().get("memcard_export_dir")
                or self.config.memcards_path or str(Path(card).parent)
            )
            suggested = (
                f"{Path(card).name}-backup-"
                f"{datetime.now().astimezone().strftime('%Y%m%d-%H%M%S')}"
            )
            destination, _ = QFileDialog.getSaveFileName(
                self, "Choose New Folder-Card Backup Bundle",
                str(Path(default_parent) / suggested),
                "Backup bundle directory (*)",
            )
            if not destination or guard.closed:
                return
            destination = Path(destination)
            self._remember_last_path("memcard_export_dir", str(destination.parent))
            if os.path.lexists(destination):
                raise FolderCardBackupError(
                    f"Backup destination already exists and will not be overwritten: {destination}"
                )
            if not matches():
                raise FolderCardBackupError(
                    "Selected folder card changed before confirmation; nothing was written."
                )
            confirmation = (
                f"Create a verified whole-tree backup?\n\n"
                f"{self._folder_backup_details(snapshot)}\n\n"
                f"New bundle: {destination}\n\n"
                "This copies the opaque folder-card tree without interpreting its contents. "
                "The preview snapshot is bound to this source and is rechecked before and "
                "during copying. Existing destinations are never replaced. Cancellation or "
                "failure retains any exclusive staging output for manual review; it is not "
                "automatically cleaned up. "
                f"{self._folder_backup_limitations()} No independent emulator validation is claimed."
            )
            if not self._workspace_confirmation(
                "Back Up Folder Card — Experimental",
                confirmation, self._folder_backup_details(snapshot),
            ):
                return
            if guard.closed:
                return
            if not matches():
                raise FolderCardBackupError(
                    "Selected folder card changed after confirmation; nothing was written."
                )
            result, cancelled, owner_closed = self._run_folder_backup_phase(
                "Back Up Folder Card",
                lambda cancel, report: backup_folder_card(
                    card, destination, expected_snapshot=snapshot, cancel=cancel,
                    progress=lambda done, total, path: report(
                        ("Backing up", path), int(done * 1000 / total) if total else 0, 1000
                    ),
                ),
            )
            if owner_closed or guard.closed:
                if result is not None:
                    logger.warning(
                        "Verified folder-card backup completed after workspace close: %s",
                        result.bundle_path,
                    )
                return
            if result is None:
                return
            cancel_note = (
                "Cancellation arrived after completion; the verified output is committed.\n"
                if cancelled else ""
            )
            self._show_card_result(
                "Folder-Card Backup Finished",
                cancel_note +
                f"Verified backup bundle:\n{result.bundle_path}\n"
                f"Entries: {result.entry_count:,}; file bytes: {result.total_bytes:,}\n"
                f"Manifest SHA-256: {result.manifest_sha256}\n\n"
                "The source card was not modified. Retain the complete bundle. "
                f"{self._folder_backup_limitations()} This experimental format has not "
                "been independently validated in an emulator.",
            )
        except (FolderCardBackupCancelled, FolderCardBackupError, OSError, RuntimeError) as exc:
            if guard.closed:
                logger.warning("Folder-card backup stopped after workspace close: %s", exc)
            else:
                self._workspace_error("Folder-Card Backup Stopped", exc)
        finally:
            self._release_workspace(guard, card)

    def _restore_folder_card_backup(self):
        from src.core.memory_card_folder_backup import (
            FolderCardBackupCancelled,
            FolderCardBackupError,
            preview_folder_card_restore,
            restore_folder_card_backup,
        )

        if self._write_busy or self._export_busy:
            return
        if not self._folder_backup_linux_only():
            return
        if not self._begin_workspace():
            return
        guard = self._workspace_guard
        try:
            backup = QFileDialog.getExistingDirectory(
                self, "Choose Folder-Card Backup Bundle",
                self._last_paths_bucket().get("memcard_export_dir", "")
                or self.config.memcards_path or "",
            )
            if not backup or guard.closed:
                return
            backup = str(Path(backup))
            self._remember_last_path("memcard_export_dir", str(Path(backup).parent))
            snapshot, cancelled, owner_closed = self._run_folder_backup_phase(
                "Preview Folder-Card Restore",
                lambda cancel, report: preview_folder_card_restore(
                    backup,
                    progress=lambda done, total, path: report(
                        ("Verifying backup", path),
                        int(done * 1000 / total) if total else 0, 1000,
                    ),
                    cancel=cancel,
                ),
            )
            if cancelled or owner_closed or guard.closed:
                return
            suggested_parent = self.config.memcards_path or str(Path(backup).parent)
            suggested = Path(suggested_parent) / f"{Path(backup).name}-restored"
            destination, _ = QFileDialog.getSaveFileName(
                self, "Restore to a New Folder Card",
                str(suggested), "Folder card directory (*)",
            )
            if not destination or guard.closed:
                return
            destination = Path(destination)
            if os.path.lexists(destination):
                raise FolderCardBackupError(
                    f"Restore destination already exists. Restore never replaces an existing card: "
                    f"{destination}"
                )
            self._remember_last_path("memcard_card_dir", str(destination.parent))
            confirmation = (
                f"Restore this verified bundle to a NEW folder-card path?\n\n"
                f"{self._folder_backup_details(snapshot)}\n\n"
                f"New card path: {destination}\n\n"
                "Existing files and cards are never overwritten. The bundle is rechecked against "
                "this preview before restore. Cancellation or failure retains any exclusive "
                "staging output for manual review; it is not automatically cleaned up. "
                f"{self._folder_backup_limitations()} No independent emulator validation is claimed."
            )
            if not self._workspace_confirmation(
                "Restore Folder-Card Backup — New Card Only",
                confirmation, self._folder_backup_details(snapshot),
            ):
                return
            if guard.closed:
                return
            if os.path.lexists(destination):
                raise FolderCardBackupError(
                    f"Restore destination appeared after selection; no card was replaced: {destination}"
                )
            result, cancelled, owner_closed = self._run_folder_backup_phase(
                "Restore Folder Card to New Path",
                lambda cancel, report: restore_folder_card_backup(
                    backup, destination, expected_snapshot=snapshot, cancel=cancel,
                    progress=lambda done, total, path: report(
                        ("Restoring", path), int(done * 1000 / total) if total else 0, 1000
                    ),
                ),
            )
            if owner_closed or guard.closed:
                if result is not None:
                    logger.warning(
                        "Folder-card restore completed after workspace close; verified new path: %s",
                        result.destination_path,
                    )
                return
            if result is None:
                return
            cancel_note = (
                "Cancellation arrived after completion; the verified new card is committed.\n"
                if cancelled else ""
            )
            self._show_card_result(
                "Folder-Card Restore Finished",
                cancel_note +
                f"New folder card:\n{result.destination_path}\n"
                f"Entries: {result.entry_count:,}; file bytes: {result.total_bytes:,}\n"
                f"Manifest SHA-256: {result.manifest_sha256}\n\n"
                "The source bundle was not modified. The restore created a new path only. "
                f"{self._folder_backup_limitations()} This experimental format "
                "has not been independently validated in an emulator.",
            )
        except (FolderCardBackupCancelled, FolderCardBackupError, OSError, RuntimeError) as exc:
            if guard.closed:
                logger.warning("Folder-card restore stopped after workspace close: %s", exc)
            else:
                self._workspace_error("Folder-Card Restore Stopped", exc)
        finally:
            self._release_workspace(guard)

    def _batch_import_packages(self):
        if (self._write_busy or self._export_busy or not self._card_valid
                or not self._current_card or self._folder_card):
            return
        from src.core.memory_card_batch_import import (
            import_batch_package_saves, preview_batch_package_import,
        )

        card = self._current_card
        if not self._begin_workspace():
            return
        try:
            sources, _ = QFileDialog.getOpenFileNames(
                self, "Select Save Packages to Import", self.config.memcards_path or "",
                "Save Packages (*.psu *.xps *.sps *.max *.cbs);;All Files (*)",
            )
            if not sources or self._workspace_guard.closed:
                return
            sources = tuple(sources)
            matches = lambda: self._current_card == card and self._card_valid and not self._folder_card
            if not matches():
                raise MemoryCardError("Card selection changed; nothing was written.")
            self._workspace_execute(
                "Batch Package Import — Experimental",
                lambda: preview_batch_package_import(sources, card),
                lambda preview, cancel, progress: import_batch_package_saves(
                    preview,
                    skip_items=tuple(i for i, item in enumerate(preview.items) if item.conflicts),
                    is_cancelled=cancel, progress=progress,
                ),
                matches,
                lambda preview: (
                    f"Import {len(preview.items)} packages to:\n{preview.card_path}\n\n"
                    "Review every item and warning in Show Details. Conflicts are always skipped; "
                    "no replacements are authorized. " + preview.capacity_notice
                    + "\n\nClose PCSX2. Each attempted write requires a verified full-card backup. "
                    "This batch is non-atomic; cancellation stops between saves. Continue?"
                ),
            )
        except Exception as exc:
            self._workspace_error("Batch Import Stopped", exc)
        finally:
            self._finish_workspace(card)

    def _batch_restore_selected(self):
        if (self._write_busy or self._export_busy or not self._card_valid
                or not self._current_card or self._folder_card):
            return
        from src.core.memory_card_batch_restore import preview_batch_restore, restore_batch

        card = self._current_card
        names = self._selected_save_directories()
        if not names:
            return
        if not self._begin_workspace():
            return
        try:
            pairs = []
            for name in names:
                folder = QFileDialog.getExistingDirectory(
                    self, f"Select Backup Folder for {name}", self.config.memcards_path or "",
                )
                if not folder or self._workspace_guard.closed:
                    return
                pairs.append((name, folder))
                if not self._batch_write_selection_matches(card, names):
                    raise MemoryCardError("Card or selection changed; nothing was written.")
            self._workspace_execute(
                "Batch Restore — Experimental",
                lambda: preview_batch_restore(tuple(pairs), card),
                lambda preview, cancel, progress: restore_batch(
                    preview, confirm_replacements=True, is_cancelled=cancel, progress=progress,
                ),
                lambda: self._batch_write_selection_matches(card, names),
                lambda preview: (
                    f"Replace {len(preview.items)} selected saves on:\n{preview.card_path}\n"
                    f"Save IDs: {', '.join(names)}\n\n"
                    "Review the exact folders and warnings in Show Details. "
                    + preview.capacity_notice
                    + "\n\nClose PCSX2. Each replacement needs a verified full-card backup. "
                    "This batch is non-atomic; cancellation stops between saves. "
                    "Confirm all listed replacements?"
                ),
            )
        except Exception as exc:
            self._workspace_error("Batch Restore Stopped", exc)
        finally:
            self._finish_workspace(card)

    def _batch_convert_packages(self):
        if self._write_busy or self._export_busy:
            return
        from src.core.memory_card_batch import convert_batch, preview_batch_conversion

        if not self._begin_workspace():
            return
        try:
            sources, _ = QFileDialog.getOpenFileNames(
                self, "Select Save Packages to Convert", "",
                "Save Packages (*.psu *.xps *.sps *.max *.cbs);;All Files (*)",
            )
            if not sources or self._workspace_guard.closed:
                return
            choices = ("directory", "psu", "xps", "sps", "cbs")
            target, accepted = QInputDialog.getItem(
                self, "Batch Conversion", "Destination format:", choices, 0, False,
            )
            if not accepted or target not in choices or self._workspace_guard.closed:
                return
            destination = QFileDialog.getExistingDirectory(self, "Select Conversion Destination", "")
            if not destination or self._workspace_guard.closed:
                return
            sources = tuple(sources)
            self._workspace_execute(
                "Batch Conversion — Experimental",
                lambda: preview_batch_conversion(sources, target, destination),
                lambda preview, cancel, progress: convert_batch(
                    preview, allow_metadata_loss=preview.requires_metadata_loss_opt_in,
                    is_cancelled=cancel, progress=progress,
                ),
                lambda: True,
                lambda preview: (
                    f"Convert {len(preview.items)} packages to {preview.destination_format.upper()} in:\n"
                    f"{preview.destination_directory}\n\n"
                    "Review each source, output, conflict and warning in Show Details. "
                    "Existing or duplicate outputs are skipped and never replaced.\n"
                    + ("Confirming explicitly accepts the metadata losses shown in details.\n"
                       if preview.requires_metadata_loss_opt_in else "")
                    + "\nThis batch is non-atomic; cancellation stops between items. Continue?"
                ),
            )
        except Exception as exc:
            self._workspace_error("Batch Conversion Stopped", exc)
        finally:
            self._finish_workspace()

    def _batch_write_progress(self, title, count):
        from PyQt6.QtWidgets import QProgressDialog

        progress = QProgressDialog(
            "Preparing confirmed batch…\nCancellation stops between saves.", "Cancel", 0, count, self,
        )
        progress.setWindowTitle(title)
        progress.setWindowModality(Qt.WindowModality.ApplicationModal)
        progress.setMinimumDuration(0)
        progress.setAutoClose(False)
        progress.setAutoReset(False)
        progress.show()
        return progress

    @staticmethod
    def _batch_write_cancelled(progress):
        from PyQt6.QtWidgets import QApplication

        QApplication.processEvents()
        return progress.wasCanceled()

    def _show_batch_write_result(self, title, source, destination, result):
        succeeded = sum(item.status in ("deleted", "copied") for item in result.items)
        box = QMessageBox(self)
        box.setWindowTitle(title)
        box.setTextFormat(Qt.TextFormat.PlainText)
        box.setText(
            f"Completed {succeeded} of {len(result.items)} selected save(s).\n"
            f"Source: {source}\n"
            + (f"Destination: {destination}\n" if destination else "")
            + f"Stop reason: {result.stop_reason or 'finished'}\n{result.error}\n\n"
            "The batch is not atomic. Keep all full-card backups shown in details.\n"
            "Failed deletion outcomes and uncertain copies may have modified the card. "
            "Inspect the card and recovery paths before retrying. Verify compatibility in PCSX2."
        )
        box.setIcon(
            QMessageBox.Icon.Information
            if succeeded == len(result.items) and not result.stop_reason else QMessageBox.Icon.Warning
        )
        box.setDetailedText("\n\n".join(
            f"{item.save_name}: "
            + ("failed — outcome unknown" if item.status == "failed" else item.status)
            + f"\nVerified backup returned: {item.backup_path or '(none returned; inspect error details)'}"
            + (f"\n{item.error}" if item.error else "")
            for item in result.items
        ))
        box.exec()
        self.emit_status(f"{title}: completed {succeeded}/{len(result.items)} saves.")

    def _legacy_delete_selected_saves(self):
        if (getattr(self, "_folder_card", False) or self._write_busy or self._export_busy
                or not self._card_valid or not self._current_card):
            return
        names = self._selected_save_directories()
        if not names:
            return
        card = self._current_card
        progress = None
        self._write_busy = True
        self._update_save_actions()
        try:
            preview = prepare_batch_delete(card, names)
            if (not self._batch_write_selection_matches(card, names)
                    or card_file_identity(card) != preview.card_identity):
                raise MemoryCardError("Card or selection changed during preview; no deletion was attempted.")
            if not self._confirm_batch_write(
                "Delete Selected Saves — Experimental",
                f"Delete {len(names)} selected saves from:\n{card}\n\n"
                "Deletion cannot be undone without restoring the relevant full-card backup.\n"
                "See details for the exact frozen save IDs. Delete these saves?",
                "\n".join(
                    f"{save.dir_name}: {save.size_bytes:,} bytes" for save in preview.saves
                ),
            ):
                return
            if (not self._batch_write_selection_matches(card, names)
                    or card_file_identity(card) != preview.card_identity):
                raise MemoryCardError("Card or selection changed after confirmation; no deletion was attempted.")
            progress = self._batch_write_progress("Deleting Selected Saves", len(names))
            completed = 0

            def on_progress(item):
                nonlocal completed
                completed += 1
                progress.setLabelText(
                    f"{item.save_name}: {item.status}\nBackup: {item.backup_path or '(none returned)'}\n"
                    "Cancellation stops before the next save."
                )
                progress.setValue(completed)

            result = delete_batch(
                preview, confirm=True,
                is_cancelled=lambda: self._batch_write_cancelled(progress),
                on_progress=on_progress,
            )
            progress.close()
            self._load_saves()
            self._show_batch_write_result("Selected Save Deletion Results", card, "", result)
        except (MemoryCardError, MemoryCardBackendError, OSError, RuntimeError) as exc:
            self._show_card_result("Batch Save Deletion Stopped", str(exc), failed=True)
        finally:
            if progress is not None:
                progress.close()
                progress.deleteLater()
            self._write_busy = False
            self._update_save_actions()

    def _legacy_copy_selected_saves(self):
        if (getattr(self, "_folder_card", False) or self._write_busy or self._export_busy
                or not self._card_valid or not self._current_card):
            return
        names = self._selected_save_directories()
        if not names:
            return
        source = self._current_card
        progress = None
        self._write_busy = True
        self._update_save_actions()
        try:
            source_identity = card_file_identity(source)
            destination, _ = QFileDialog.getOpenFileName(
                self, "Copy Selected Saves to an Image Card",
                self._last_paths_bucket().get("memcard_copy_card_dir", self.config.memcards_path or ""),
                "Memory Cards (*.ps2 *.mcd *.mc2 *.bin);;All Files (*)",
            )
            if not destination:
                return
            if (not self._batch_write_selection_matches(source, names)
                    or card_file_identity(source) != source_identity):
                raise MemoryCardCopyError("Source or selection changed; no copy was attempted.")
            if not Path(destination).is_file():
                raise MemoryCardCopyError("Destination must be an image card; folder-card writes are unsupported.")
            destination_identity = card_file_identity(destination)
            with tempfile.TemporaryDirectory(
                prefix=".ps2mm-batch-copy-", dir=str(Path(destination).absolute().parent),
            ) as staging:
                preview = prepare_batch_copy(source, names, destination, staging)
                if (preview.source_identity != source_identity
                        or preview.destination_identity != destination_identity
                        or not self._batch_write_selection_matches(source, names)):
                    raise MemoryCardCopyError("A card or selection changed during preview; no copy was attempted.")
                conflicts = sum(item.import_preview.replaces_existing for item in preview.items)
                if not self._confirm_batch_write(
                    "Copy Selected Saves — Experimental",
                    f"Copy {len(names)} selected saves from:\n{source}\nTo:\n{destination}\n\n"
                    f"Conflicting saves to skip: {conflicts}. Existing saves will NOT be replaced.\n"
                    f"Initial free space: {preview.initial_free_bytes:,} bytes\n"
                    f"Estimated new allocation: {preview.estimated_new_bytes:,} bytes\n"
                    f"{preview.capacity_note}\n\nThe source is not modified. Copy these saves?",
                    "\n\n".join(
                        f"{item.save_name}: "
                        + ("CONFLICT — will be skipped" if item.import_preview.replaces_existing
                           else f"{item.import_preview.total_size_bytes:,} bytes")
                        + "\n" + "\n".join(item.import_preview.metadata_warnings)
                        for item in preview.items
                    ),
                ):
                    return
                if (not self._batch_write_selection_matches(source, names)
                        or card_file_identity(source) != source_identity
                        or card_file_identity(destination) != destination_identity):
                    raise MemoryCardCopyError("Card or selection changed after confirmation; no copy was attempted.")
                self._remember_last_path("memcard_copy_card_dir", str(Path(destination).parent))
                progress = self._batch_write_progress("Copying Selected Saves", len(names))

                def on_progress(item, completed, total):
                    progress.setLabelText(
                        f"{completed}/{total}: {item.save_name} — {item.status}\n"
                        f"Backup: {item.backup_path or '(none returned)'}\n"
                        "Final outcomes require post-write verification. Cancellation stops between saves."
                    )
                    progress.setValue(completed)

                result = copy_batch(
                    preview, confirm=True, replace_save_names=(),
                    is_cancelled=lambda: self._batch_write_cancelled(progress),
                    progress=on_progress,
                )
            progress.close()
            self._show_batch_write_result("Selected Save Copy Results", source, destination, result)
        except (MemoryCardCopyError, MemoryCardError, MemoryCardBackendError, OSError, RuntimeError) as exc:
            self._show_card_result("Batch Save Copy Stopped", str(exc), failed=True)
        finally:
            if progress is not None:
                progress.close()
                progress.deleteLater()
            self._write_busy = False
            self._update_save_actions()

    def _legacy_export_selected_save_folders(self):
        """Export a frozen selection; cancellation takes effect between complete saves."""
        from PyQt6.QtWidgets import QApplication, QProgressDialog

        if self._export_busy or self._write_busy or not self._card_valid or not self._current_card:
            return
        directories = self._selected_save_directories()
        if not directories:
            return
        card = self._current_card
        self._export_busy = True
        self._update_save_actions()
        progress = None
        results = []
        destination = ""
        try:
            identity = self._save_export_identity(card)
            destination = QFileDialog.getExistingDirectory(
                self, f"Back Up {len(directories)} Selected Save Folders",
                self._last_paths_bucket().get("memcard_export_dir", ""),
            )
            if not destination:
                return
            if self._selected_save_directories() != directories:
                raise MemoryCardError("Save selection changed; no export was made.")
            root = Path(destination)
            info = root.lstat()
            if (not stat.S_ISDIR(info.st_mode) or root.is_symlink()
                    or getattr(info, "st_file_attributes", 0)
                    & getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x400)):
                raise MemoryCardError("Destination must be a regular, non-linked directory.")
            root_identity = (info.st_dev, info.st_ino)

            def check_identity():
                if (self._current_card != card or not self._card_valid
                        or self._save_export_identity(card) != identity):
                    raise MemoryCardError("Source card changed; remaining exports were stopped.")
                current = root.lstat()
                if (root.is_symlink() or not stat.S_ISDIR(current.st_mode)
                        or (current.st_dev, current.st_ino) != root_identity):
                    raise MemoryCardError("Destination changed; remaining exports were stopped.")

            check_identity()
            self._remember_last_path("memcard_export_dir", destination)
            progress = QProgressDialog(
                "Preparing save folder backups…", "Cancel", 0, len(directories), self,
            )
            progress.setWindowTitle("Back Up Selected Saves")
            progress.setWindowModality(Qt.WindowModality.ApplicationModal)
            progress.setMinimumDuration(0)
            progress.setAutoClose(False)
            progress.setAutoReset(False)
            progress.show()
            for index, directory in enumerate(directories):
                progress.setLabelText(
                    f"Save {index + 1}/{len(directories)}: {directory}\n"
                    "Cancellation stops before the next save; existing folders are never replaced."
                )
                progress.setValue(index)
                QApplication.processEvents()
                if progress.wasCanceled():
                    results.extend((name, "Cancelled", "") for name in directories[index:])
                    break
                try:
                    check_identity()
                except (MemoryCardError, FolderMemoryCardError, OSError, RuntimeError) as exc:
                    results.extend((name, "Stopped", str(exc)) for name in directories[index:])
                    break
                try:
                    exported = self._export_complete_save_directory(card, directory, destination)
                except (MemoryCardError, FolderMemoryCardError, MemoryCardBackendError, OSError, RuntimeError) as exc:
                    results.append((directory, "Failed", str(exc)))
                else:
                    try:
                        check_identity()
                    except (MemoryCardError, FolderMemoryCardError, OSError, RuntimeError) as exc:
                        results.append((directory, "Needs verification", f"{exported}\n{exc}"))
                        results.extend((name, "Stopped", str(exc)) for name in directories[index + 1:])
                        break
                    results.append((directory, "Exported", exported))
            progress.setValue(len(results))
            progress.close()
            self._show_batch_export_result(card, destination, results)
        except (MemoryCardError, FolderMemoryCardError, MemoryCardBackendError, OSError, RuntimeError) as exc:
            results.extend((name, "Stopped", str(exc)) for name in directories[len(results):])
            self._show_batch_export_result(card, destination, results)
        finally:
            if progress is not None:
                progress.close()
                progress.deleteLater()
            self._export_busy = False
            self._update_save_actions()

    def _show_batch_export_result(self, card, destination, results):
        exported = sum(status == "Exported" for _, status, _ in results)
        result = QMessageBox(self)
        result.setWindowTitle("Selected Save Backup Results")
        result.setTextFormat(Qt.TextFormat.PlainText)
        result.setText(
            f"Exported {exported} of {len(results)} selected save folders.\n"
            f"Source: {card}\nDestination: {destination or '(not chosen)'}\n\n"
            "Existing folders were not overwritten. This operation does not modify the card.\n"
            "Keep each complete folder, including its hidden metadata sidecar, for restore.\n"
            "See details for each save's result."
        )
        result.setIcon(
            QMessageBox.Icon.Information if exported == len(results) else QMessageBox.Icon.Warning
        )
        result.setDetailedText("\n\n".join(
            f"{directory}: {status}\n{detail}" for directory, status, detail in results
        ))
        result.exec()
        self.emit_status(f"Selected save backups: exported {exported}/{len(results)}.")

    def _export_psu(self):
        if getattr(self, "_folder_card", False):
            return
        if self._export_busy or self._write_busy or not self._card_valid or not self._current_card:
            return
        save = self._selected_save()
        if save is None:
            QMessageBox.information(self, "No Selection", "Select a save to export.")
            return
        card, save_name = self._current_card, save.dir_name
        self._export_busy = True
        self._update_save_actions()
        try:
            identity = card_file_identity(card)
            destination = QFileDialog.getExistingDirectory(
                self, "Export PSU Save",
                self._last_paths_bucket().get("memcard_export_dir", ""),
            )
            if not destination:
                return
            selected = self._selected_save()
            if (self._current_card != card or not self._card_valid or selected is None
                    or selected.dir_name != save_name or card_file_identity(card) != identity):
                raise MemoryCardError("Card or save selection changed; no export was made.")
            self._remember_last_path("memcard_export_dir", destination)
            exported = export_psu_save(card, save_name, destination)
            QMessageBox.information(
                self, "Experimental PSU Export Finished",
                f"Exported PSU package:\n{exported}\n\n"
                "The source card was not modified. Verify compatibility before relying on this package.",
            )
            self.emit_status(f"Exported experimental PSU save {save_name}.")
        except (MemoryCardError, MemoryCardBackendError, OSError, RuntimeError) as exc:
            QMessageBox.warning(self, "PSU Export Failed", str(exc))
        finally:
            self._export_busy = False
            self._update_save_actions()

    def _choose_xps_extension(self, title):
        selected, accepted = QInputDialog.getItem(
            self, title, "Output package format:", ("XPS (.xps)", "SPS (.sps)"), 0, False,
        )
        if not accepted:
            return ""
        return "sps" if selected.startswith("SPS") else "xps"

    def _export_xps(self):
        if getattr(self, "_folder_card", False):
            return
        if self._export_busy or self._write_busy or not self._card_valid or not self._current_card:
            return
        save = self._selected_save()
        if save is None:
            QMessageBox.information(self, "No Selection", "Select a save to export.")
            return
        card, save_name = self._current_card, save.dir_name
        extension = self._choose_xps_extension("Export XPS/SPS Save")
        if not extension:
            return
        self._export_busy = True
        self._update_save_actions()
        try:
            identity = card_file_identity(card)
            destination = QFileDialog.getExistingDirectory(
                self, "Export XPS/SPS Save",
                self._last_paths_bucket().get("memcard_export_dir", ""),
            )
            if not destination:
                return
            selected = self._selected_save()
            if (self._current_card != card or not self._card_valid or selected is None
                    or selected.dir_name != save_name or card_file_identity(card) != identity):
                raise MemoryCardError("Card or save selection changed; no export was made.")
            exported = export_xps_save(
                card, save_name, destination, extension=extension,
            )
            warning = (
                "XPS/SPS cannot store all source attributes or descriptive comments; "
                "those fields are not preserved."
            )
            QMessageBox.information(
                self, "Experimental XPS/SPS Export Finished",
                f"Exported package:\n{exported}\n\n{warning}\n"
                "The source card was not modified.",
            )
            self.emit_status(f"Exported experimental {extension.upper()} save {save_name}.")
        except (MemoryCardError, MemoryCardBackendError, OSError, RuntimeError) as exc:
            logger.warning("XPS/SPS export failed: %s", exc)
            self._show_card_result("XPS/SPS Export Failed", str(exc), failed=True)
        finally:
            self._export_busy = False
            self._update_save_actions()

    def _export_cbs(self):
        if getattr(self, "_folder_card", False):
            return
        if self._export_busy or self._write_busy or not self._card_valid or not self._current_card:
            return
        save = self._selected_save()
        if save is None:
            QMessageBox.information(self, "No Selection", "Select one save to export.")
            return
        card, save_name = self._current_card, save.dir_name
        self._export_busy = True
        self._update_save_actions()
        try:
            identity = card_file_identity(card)
            destination = QFileDialog.getExistingDirectory(
                self, "Export CBS Save",
                self._last_paths_bucket().get("memcard_export_dir", ""),
            )
            if not destination:
                return
            selected = self._selected_save()
            if (self._current_card != card or not self._card_valid or selected is None
                    or selected.dir_name != save_name or card_file_identity(card) != identity):
                raise MemoryCardError("Card or save selection changed; no export was made.")
            output_preview = Path(destination) / f"{save_name}.cbs"
            question = QMessageBox(self)
            question.setWindowTitle("Export CBS — Experimental")
            question.setTextFormat(Qt.TextFormat.PlainText)
            question.setIcon(QMessageBox.Icon.Warning)
            question.setText(
                f"Save: {save_name}\nOutput preview: {output_preview}\n\n"
                "CBS cannot preserve PS2 attributes or fractional timestamp seconds; title and "
                "reserved fields are not available. Only flat saves are supported. Existing "
                "packages will not be overwritten. Export with these metadata losses?"
            )
            question.setStandardButtons(QMessageBox.StandardButton(
                QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No
            ))
            question.setDefaultButton(QMessageBox.StandardButton.No)
            if question.exec() != QMessageBox.StandardButton.Yes:
                return
            if (self._current_card != card or not self._card_valid
                    or card_file_identity(card) != identity):
                raise MemoryCardError("Card changed after export preview; no export was made.")
            self._remember_last_path("memcard_export_dir", destination)
            output = export_cbs_save(
                card, save_name, destination, allow_metadata_loss=True,
            )
            self._show_card_result(
                "Experimental CBS Export Finished",
                f"Exported CBS package:\n{output}\n\n"
                "The card was not modified. Attributes and fractional timestamp seconds were lost.",
            )
            self.emit_status(f"Exported experimental CBS save {save_name}.")
        except (MemoryCardError, MemoryCardBackendError, OSError, RuntimeError) as exc:
            logger.warning("CBS export failed: %s", exc)
            self._show_card_result("CBS Export Failed", str(exc), failed=True)
        finally:
            self._export_busy = False
            self._update_save_actions()

    def _export_shown(self):
        if self._filter_timer.isActive():
            self._on_save_filter_changed()
        self._export_saves("Shown Saves", self._shown_saves)

    def _export_all(self):
        self._export_saves("All Saves (including hidden)", self._all_saves)

    def _export_saves(self, scope, saves):
        if getattr(self, "_folder_card", False):
            return
        if self._export_busy or self._write_busy or not self._current_card or not self._card_valid:
            return
        card = self._current_card
        # Freeze identity before the native folder chooser runs its event loop.
        snapshot = tuple({save.dir_name: save.name for save in saves}.items())
        if not snapshot:
            return
        self._export_busy = True
        self._update_save_actions()
        try:
            dest = QFileDialog.getExistingDirectory(
                self, f"Export {scope} — {len(snapshot)} save(s)",
                self._last_paths_bucket().get("memcard_export_dir", ""),
            )
            if not dest:
                return
            self._remember_last_path("memcard_export_dir", dest)
            errors = []
            paths = []
            for directory, name in snapshot:
                try:
                    paths.append(export_save(card, directory, dest, overwrite=False))
                except MemoryCardError as exc:
                    errors.append(f"{name} [{directory}]: {exc}")
            summary = (
                f"{scope}: exported {len(paths)} of {len(snapshot)} save(s).\n"
                f"Source card: {card}\nDestination: {dest}\n\n"
                "Existing files were not overwritten. The source card was not modified.\n"
                "These are best-effort raw page dumps, not full save archives."
            )
            result = QMessageBox(self)
            result.setWindowTitle("Export Results")
            result.setTextFormat(Qt.TextFormat.PlainText)
            result.setText(summary)
            result.setIcon(QMessageBox.Icon.Warning if errors else QMessageBox.Icon.Information)
            result.setDetailedText(
                "\n".join(["Exported:", *paths, "", "Not exported:", *errors])
            )
            result.exec()
            self.emit_status(f"{scope}: exported {len(paths)}/{len(snapshot)} saves.")
        finally:
            self._export_busy = False
            self._update_save_actions()

    # ------------------------------------------------------------------
    # Backup card
    # ------------------------------------------------------------------

    def _backup_card(self):
        """Back up the current memory card to a timestamped file."""
        if getattr(self, "_folder_card", False):
            return
        if self._write_busy or self._export_busy:
            return
        if not self._current_card:
            QMessageBox.information(self, "No Card", "Please select a memory card first.")
            return

        card = self._current_card
        self._write_busy = True
        self._update_save_actions()
        try:
            dest_dir = QFileDialog.getExistingDirectory(
                self, "Choose backup destination folder",
                self._last_paths_bucket().get("memcard_backup_dir", self.config.memcards_path or ""),
            )
            if not dest_dir:
                return
            self._remember_last_path("memcard_backup_dir", dest_dir)
            backup_path = backup_memcard(card, dest_dir)
            self._show_card_result("Backup Complete", f"Source card: {card}\n\nBackup: {backup_path}")
            self.emit_status(f"Backup saved: {Path(backup_path).name}")
        except MemoryCardError as exc:
            self._show_card_result("Backup Error", str(exc), failed=True)
        finally:
            self._write_busy = False
            self._update_save_actions()

    def _show_card_result(self, title, text, *, failed=False):
        result = QMessageBox(self)
        result.setWindowTitle(title)
        result.setTextFormat(Qt.TextFormat.PlainText)
        result.setIcon(QMessageBox.Icon.Warning if failed else QMessageBox.Icon.Information)
        result.setText(text)
        result.exec()

    def _restore_card(self):
        if getattr(self, "_folder_card", False):
            return
        if self._write_busy or self._export_busy or not self._card_valid:
            return
        self._write_busy = True
        self._update_save_actions()
        try:
            destination = str(Path(self._current_card).resolve(strict=True))
            source, _ = QFileDialog.getOpenFileName(
                self, "Choose full memory-card backup",
                self._last_paths_bucket().get("memcard_backup_dir", self.config.memcards_path or ""),
                "Memory card images (*.ps2 *.mcd);;All files (*)",
            )
            if not source:
                return
            source = str(Path(source).resolve(strict=True))
            size = validate_card_restore(source, destination)
            source_identity = card_file_identity(source)
            destination_identity = card_file_identity(destination)
            question = QMessageBox(self)
            question.setWindowTitle("Restore Full Memory Card")
            question.setTextFormat(Qt.TextFormat.PlainText)
            question.setIcon(QMessageBox.Icon.Warning)
            question.setText(
                f"Backup image: {source}\nDestination card: {destination}\n"
                f"Image size: {size:,} bytes\n\n"
                "This replaces the entire destination card. Close PCSX2 first. "
                "The current destination will be backed up in its backups folder before replacement; "
                "the restore stops if that backup fails. Header and size checks do not prove "
                "the image is intact or compatible.\n\nRestore this card?"
            )
            question.setStandardButtons(QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No)
            question.setDefaultButton(QMessageBox.StandardButton.No)
            if question.exec() != QMessageBox.StandardButton.Yes:
                return
            if (str(Path(self._current_card).resolve(strict=True)) != destination
                    or card_file_identity(source) != source_identity
                    or card_file_identity(destination) != destination_identity):
                raise MemoryCardError("Source or destination changed; no restore was attempted.")
            recovery = restore_memcard(source, destination)
            self._show_card_result(
                "Card Restored",
                f"Restored card: {destination}\nPre-restore backup: {recovery}\n\n"
                "Verify the card in PCSX2 before discarding the backup.",
            )
            self.emit_status(f"Card restored; previous card backup: {recovery}")
            self._load_saves()
        except (MemoryCardError, OSError, RuntimeError) as exc:
            logger.warning("Memory card restore failed: %s", exc)
            self._show_card_result("Card Restore Failed", str(exc), failed=True)
        finally:
            self._write_busy = False
            self._update_save_actions()

    def _write_save_with_backup(self, source, destination, directory, *, copying):
        backup_path = ""
        action = "Copy" if copying else "Import"
        try:
            source = str(Path(source).resolve(strict=True))
            destination = str(Path(destination).resolve(strict=True))
            if Path(source).samefile(destination):
                raise MemoryCardError("Source and destination are the same file (or aliases of it).")
            if not is_valid_memcard(destination):
                raise MemoryCardError("Destination is not a valid PS2 memory card image.")
            destination_identity = card_file_identity(destination)
            backup_dir = str(Path(destination).parent / "backups")
            question = QMessageBox(self)
            question.setWindowTitle(f"{action} Save — Back Up and Write")
            question.setTextFormat(Qt.TextFormat.PlainText)
            question.setIcon(QMessageBox.Icon.Warning)
            question.setText(
                f"Directory ID: {directory}\nSource: {source}\n"
                f"Destination card: {destination}\n\n"
                f"A full destination-card backup will be created in:\n{backup_dir}\n"
                "The write is cancelled if backup creation fails.\n\n"
                "Close PCSX2 before continuing. This is a best-effort raw page operation, "
                "not a full save-archive import. It may replace existing pages or append data "
                "and may damage the card; compatibility is not guaranteed. "
                "Use mymc for compatible save archives.\n\nBack up and write?"
            )
            question.setStandardButtons(QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No)
            question.setDefaultButton(QMessageBox.StandardButton.No)
            if question.exec() != QMessageBox.StandardButton.Yes:
                return
            # Recheck after the confirmation's nested event loop, before backup/write.
            if (Path(source).samefile(destination) or not is_valid_memcard(destination)
                    or card_file_identity(destination) != destination_identity):
                raise MemoryCardError("Source or destination changed; no write was attempted.")
            backup_path = backup_memcard(destination, backup_dir)
            if card_file_identity(destination) != destination_identity:
                raise MemoryCardError(
                    "Destination card changed after backup; no save write was attempted."
                )
            if copying:
                import tempfile
                with tempfile.TemporaryDirectory() as tmp:
                    found = copy_save_between_cards(
                        source,
                        directory,
                        destination,
                        tmp,
                        expected_destination_identity=destination_identity,
                    )
            else:
                found = import_raw_save(
                    source,
                    destination,
                    directory,
                    expected_destination_identity=destination_identity,
                )
            if not is_valid_memcard(destination):
                raise MemoryCardError("The destination no longer has a valid memory-card header after writing.")
            self._show_card_result(
                f"{action} Finished",
                f"Raw data {'replaced matching pages' if found else 'was appended'} "
                f"for '{directory}'.\nDestination card: {destination}\n\n"
                f"Full card backup: {backup_path}\n\n"
                "Verify the save in PCSX2 before discarding the backup. "
                "This operation does not validate save compatibility.",
            )
            self.emit_status(f"{action} finished; full card backup: {backup_path}")
        except (MemoryCardError, OSError, RuntimeError) as exc:
            logger.warning("Memory card %s failed for %s: %s", action.lower(), destination, exc)
            recovery = (
                f"\n\nFull pre-write backup: {backup_path}\n"
                "The destination may be partially changed. Close PCSX2 and restore this "
                "full image manually if needed before retrying."
                if backup_path else "\n\nNo save write was attempted."
            )
            self._show_card_result(f"{action} Failed", f"{exc}{recovery}", failed=True)
        finally:
            if backup_path:
                self._load_saves()

    # ------------------------------------------------------------------
    # Import save into card
    # ------------------------------------------------------------------

    def _extract_psu(self):
        if self._write_busy or self._export_busy:
            return
        self._export_busy = True
        self._update_save_actions()
        try:
            source, _ = QFileDialog.getOpenFileName(
                self, "Select PSU to Inspect",
                self._last_paths_bucket().get("memcard_import_psu_dir", ""),
                "PSU save packages (*.psu *.PSU);;All files (*)",
            )
            if not source:
                return
            inspection = inspect_psu_save(source)
            destination = QFileDialog.getExistingDirectory(
                self, "Choose PSU Extraction Destination",
                self._last_paths_bucket().get("memcard_export_dir", ""),
            )
            if not destination:
                return
            warnings = (
                "\n\nMetadata warnings:\n• " + "\n• ".join(inspection.metadata_warnings)
                if inspection.metadata_warnings else ""
            )
            question = QMessageBox(self)
            question.setWindowTitle("Inspect and Extract PSU — Experimental")
            question.setTextFormat(Qt.TextFormat.PlainText)
            question.setIcon(QMessageBox.Icon.Warning)
            question.setText(
                f"Source package: {source}\nDirectory ID: {inspection.directory_id}\n"
                f"Files: {inspection.file_count} · data: {inspection.total_size_bytes:,} bytes\n"
                f"Destination folder: {destination}{warnings}\n\n"
                "An existing save folder will not be overwritten. PSU support is experimental. "
                "Extract this package?"
            )
            question.setStandardButtons(QMessageBox.StandardButton(
                QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No
            ))
            question.setDefaultButton(QMessageBox.StandardButton.No)
            if question.exec() != QMessageBox.StandardButton.Yes:
                return
            if get_psu_source_identity(source) != inspection.source_identity:
                raise MemoryCardError("PSU package changed after inspection; no extraction was attempted.")
            self._remember_last_path("memcard_import_psu_dir", str(Path(source).parent))
            self._remember_last_path("memcard_export_dir", destination)
            output = extract_psu_save(
                source, destination, expected_source_identity=inspection.source_identity,
            )
            self._show_card_result(
                "Experimental PSU Extraction Finished",
                f"Extracted save folder:\n{output}\n\n"
                "The source package was not modified. Verify the save before relying on it.",
            )
            self.emit_status(f"Extracted experimental PSU save {inspection.directory_id}.")
        except (MemoryCardError, MemoryCardBackendError, OSError, RuntimeError) as exc:
            logger.warning("PSU extraction failed: %s", exc)
            self._show_card_result("PSU Extraction Failed", str(exc), failed=True)
        finally:
            self._export_busy = False
            self._update_save_actions()

    def _folder_to_psu(self):
        if self._write_busy or self._export_busy:
            return
        self._export_busy = True
        self._update_save_actions()
        try:
            source = QFileDialog.getExistingDirectory(
                self, "Select Extracted Save Folder",
                self._last_paths_bucket().get("memcard_import_folder_dir", ""),
            )
            if not source:
                return
            destination = QFileDialog.getExistingDirectory(
                self, "Choose PSU Export Destination",
                self._last_paths_bucket().get("memcard_export_dir", ""),
            )
            if not destination:
                return
            question = QMessageBox(self)
            question.setWindowTitle("Convert Save Folder to PSU — Experimental")
            question.setTextFormat(Qt.TextFormat.PlainText)
            question.setIcon(QMessageBox.Icon.Warning)
            question.setText(
                f"Source folder: {source}\nDestination folder: {destination}\n\n"
                "Only flat extracted save folders are supported; nested directories are rejected. "
                "Existing PSU packages will not be overwritten. Convert this folder?"
            )
            question.setStandardButtons(QMessageBox.StandardButton(
                QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No
            ))
            question.setDefaultButton(QMessageBox.StandardButton.No)
            if question.exec() != QMessageBox.StandardButton.Yes:
                return
            self._remember_last_path("memcard_import_folder_dir", str(Path(source).parent))
            self._remember_last_path("memcard_export_dir", destination)
            output = export_extracted_save_to_psu(source, destination)
            self._show_card_result(
                "Experimental PSU Conversion Finished",
                f"Converted PSU package:\n{output}\n\n"
                "The source folder was not modified. Verify compatibility before relying on it.",
            )
            self.emit_status("Converted an extracted save folder to experimental PSU.")
        except (MemoryCardError, MemoryCardBackendError, OSError, RuntimeError) as exc:
            logger.warning("PSU conversion failed: %s", exc)
            self._show_card_result("PSU Conversion Failed", str(exc), failed=True)
        finally:
            self._export_busy = False
            self._update_save_actions()

    def _import_psu(self):
        if getattr(self, "_folder_card", False):
            return
        if self._write_busy or self._export_busy or not self._card_valid or not self._current_card:
            return
        card = self._current_card
        self._write_busy = True
        self._update_save_actions()
        try:
            source, _ = QFileDialog.getOpenFileName(
                self, "Select PSU Save", self._last_paths_bucket().get(
                    "memcard_import_psu_dir", self.config.memcards_path or "",
                ), "PSU save packages (*.psu *.PSU);;All files (*)",
            )
            if not source:
                return
            if self._current_card != card or not self._card_valid:
                raise MemoryCardError("Destination card selection changed; no import was attempted.")
            self._remember_last_path("memcard_import_psu_dir", str(Path(source).parent))
            identity = card_file_identity(card)
            preview = preview_psu_import(source, card)
            if (self._current_card != card or not self._card_valid
                    or card_file_identity(card) != identity):
                raise MemoryCardError("Destination card changed during preview; no import was attempted.")
            conflict = (
                f"\n\nCONFLICT: Existing save {preview.directory_id} will be replaced."
                if preview.replaces_existing else ""
            )
            warnings = (
                "\n\nMetadata warnings:\n• " + "\n• ".join(preview.metadata_warnings)
                if preview.metadata_warnings else ""
            )
            question = QMessageBox(self)
            question.setWindowTitle("Import PSU Save — Experimental")
            question.setTextFormat(Qt.TextFormat.PlainText)
            question.setIcon(QMessageBox.Icon.Warning)
            question.setText(
                f"Source package: {source}\nDirectory ID: {preview.directory_id}\n"
                f"Files: {preview.file_count} · data: {preview.total_size_bytes:,} bytes\n"
                f"Destination card: {card}\nAvailable before import: {preview.free_bytes:,} bytes\n"
                f"Estimated allocation: at least {preview.estimated_size_bytes:,} bytes"
                f"{conflict}{warnings}\n\n"
                "A verified full-card backup is required. The write is staged and the original "
                "card is replaced only after filesystem and ECC validation. Close PCSX2 first. "
                "PSU support is experimental and interoperability is unverified. "
                "Verify the save in PCSX2 before relying on it.\n\n"
                + ("Replace the existing save?" if preview.replaces_existing else "Import this save?")
            )
            question.setStandardButtons(QMessageBox.StandardButton(
                QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No
            ))
            question.setDefaultButton(QMessageBox.StandardButton.No)
            if question.exec() != QMessageBox.StandardButton.Yes:
                return
            if (self._current_card != card or not self._card_valid
                    or card_file_identity(card) != identity):
                raise MemoryCardError("Destination card changed after preview; no import was attempted.")
            if get_psu_source_identity(source) != preview.source_identity:
                raise MemoryCardError("PSU package changed after preview; no import was attempted.")
            backup = import_psu_save(
                source, card, replace_existing=preview.replaces_existing,
                expected_destination_identity=identity,
                expected_source_identity=preview.source_identity,
            )
            self._show_card_result(
                "Experimental PSU Import Finished",
                f"Imported {preview.directory_id} to:\n{card}\n\n"
                f"Verified pre-import full-card backup:\n{backup}\n\n"
                + ("Metadata warnings:\n• " + "\n• ".join(preview.metadata_warnings) + "\n\n"
                   if preview.metadata_warnings else "")
                + "Filesystem and applicable ECC checks passed on the staged image. "
                "Interoperability is unverified; test the card in PCSX2.",
            )
            self.emit_status(f"Experimental PSU import finished; backup: {backup}")
        except (MemoryCardError, MemoryCardBackendError, OSError, RuntimeError) as exc:
            logger.warning("PSU import failed: %s", exc)
            self._show_card_result("PSU Import Failed", str(exc), failed=True)
        finally:
            self._write_busy = False
            self._update_save_actions()
            if self._card_valid and self._current_card == card:
                self._load_saves()

    def _import_xps(self):
        if getattr(self, "_folder_card", False):
            self._import_native_folder_save(package=True)
            return
        if self._write_busy or self._export_busy or not self._card_valid or not self._current_card:
            return
        card = self._current_card
        self._write_busy = True
        self._update_save_actions()
        try:
            source, _ = QFileDialog.getOpenFileName(
                self, "Select Compatible Save Package",
                self._last_paths_bucket().get("memcard_import_psu_dir", self.config.memcards_path or ""),
                "PS2 save packages (*.psu *.xps *.sps *.max *.cbs);;All files (*)",
            )
            if not source:
                return
            if self._current_card != card or not self._card_valid:
                raise MemoryCardError("Destination card selection changed; no import was attempted.")
            identity = card_file_identity(card)
            package_format, package_inspection = inspect_save_package(source)
            preview = preview_save_package_import(source, card)
            if self._current_card != card or not self._card_valid or card_file_identity(card) != identity:
                raise MemoryCardError("Destination card changed during preview; no import was attempted.")
            conflict = (
                f"\n\nCONFLICT: Existing save {preview.directory_id} will be replaced."
                if preview.replaces_existing else ""
            )
            warnings = (
                "\n\nMetadata warnings:\n• " + "\n• ".join(preview.metadata_warnings)
                if preview.metadata_warnings else ""
            )
            question = QMessageBox(self)
            question.setWindowTitle(f"Import {package_format.upper()} Save — Experimental")
            question.setTextFormat(Qt.TextFormat.PlainText)
            question.setIcon(QMessageBox.Icon.Warning)
            question.setText(
                f"Source package: {source}\nSave directory: {preview.directory_id}\n"
                f"Files: {preview.file_count} · data: {preview.total_size_bytes:,} bytes\n"
                f"Destination card: {card}\nAvailable: {preview.free_bytes:,} bytes\n"
                f"Estimated allocation: at least {preview.estimated_size_bytes:,} bytes"
                f"{conflict}{warnings}\n\n"
                "The card is staged, validated, and backed up before replacement. Close PCSX2 first. "
                "All package imports remain experimental; independently verify the imported save.\n\n"
                + ("Replace the existing save?" if preview.replaces_existing else "Import this save?")
            )
            question.setStandardButtons(QMessageBox.StandardButton(
                QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No
            ))
            question.setDefaultButton(QMessageBox.StandardButton.No)
            if question.exec() != QMessageBox.StandardButton.Yes:
                return
            if self._current_card != card or not self._card_valid or card_file_identity(card) != identity:
                raise MemoryCardError("Destination card changed after preview; no import was attempted.")
            if inspect_save_package(source)[1].source_identity != package_inspection.source_identity:
                raise MemoryCardError("Save package changed after preview; no import was attempted.")
            backup = import_save_package(
                source, card,
                replace_existing=preview.replaces_existing,
                expected_destination_identity=identity,
                expected_source_identity=preview.source_identity,
            )
            self._remember_last_path("memcard_import_psu_dir", str(Path(source).parent))
            self._show_card_result(
                f"Experimental {package_format.upper()} Import Finished",
                f"Imported {preview.directory_id} to:\n{card}\n\n"
                f"Verified pre-import full-card backup:\n{backup}\n\n"
                + ("Metadata warnings:\n• " + "\n• ".join(preview.metadata_warnings) + "\n\n"
                   if preview.metadata_warnings else "")
                + "Close PCSX2 before testing this card.",
            )
            self.emit_status(f"Experimental {package_format.upper()} import finished; backup: {backup}")
        except (MemoryCardError, MemoryCardBackendError, OSError, RuntimeError) as exc:
            logger.warning("Save package import failed: %s", exc)
            self._show_card_result("Save Package Import Failed", str(exc), failed=True)
        finally:
            self._write_busy = False
            self._update_save_actions()
            if self._card_valid and self._current_card == card:
                self._load_saves()

    def _extract_xps(self):
        if self._write_busy or self._export_busy:
            return
        self._export_busy = True
        self._update_save_actions()
        try:
            source, _ = QFileDialog.getOpenFileName(
                self, "Inspect Save Package",
                self._last_paths_bucket().get("memcard_import_psu_dir", ""),
                "PS2 save packages (*.psu *.xps *.sps *.max *.cbs);;All files (*)",
            )
            if not source:
                return
            package_format, inspection = inspect_save_package(source)
            destination = QFileDialog.getExistingDirectory(
                self, "Choose Save Extraction Destination",
                self._last_paths_bucket().get("memcard_export_dir", ""),
            )
            if not destination:
                return
            warnings = (
                "\n\nMetadata warnings:\n• " + "\n• ".join(inspection.metadata_warnings)
                if inspection.metadata_warnings else ""
            )
            question = QMessageBox(self)
            question.setWindowTitle(f"Inspect and Extract {package_format.upper()}")
            question.setTextFormat(Qt.TextFormat.PlainText)
            question.setIcon(QMessageBox.Icon.Warning)
            question.setText(
                f"Package: {source}\nSave directory: {inspection.directory_id}\n"
                f"Files: {inspection.file_count} · data: {inspection.total_size_bytes:,} bytes\n"
                f"Destination: {destination}{warnings}\n\n"
                "Extraction will not replace an existing save folder. Extract?"
            )
            question.setStandardButtons(QMessageBox.StandardButton(
                QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No
            ))
            question.setDefaultButton(QMessageBox.StandardButton.No)
            if question.exec() != QMessageBox.StandardButton.Yes:
                return
            self._remember_last_path("memcard_import_psu_dir", str(Path(source).parent))
            self._remember_last_path("memcard_export_dir", destination)
            extracted = extract_save_package(
                source, destination, expected_source_identity=inspection.source_identity,
            )
            self._show_card_result(
                f"{package_format.upper()} Extraction Finished",
                f"Extracted save folder:\n{extracted}\n\n"
                "The original package was not modified.",
            )
            self.emit_status(f"Extracted {package_format.upper()} save {inspection.directory_id}.")
        except (MemoryCardError, MemoryCardBackendError, OSError, RuntimeError) as exc:
            logger.warning("Save package inspection or extraction failed: %s", exc)
            self._show_card_result("Save Package Operation Failed", str(exc), failed=True)
        finally:
            self._export_busy = False
            self._update_save_actions()

    def _convert_package(self):
        if self._write_busy or self._export_busy:
            return
        self._export_busy = True
        self._update_save_actions()
        try:
            source, _ = QFileDialog.getOpenFileName(
                self, "Select Save Package",
                self._last_paths_bucket().get("memcard_import_psu_dir", ""),
                "PS2 save packages (*.psu *.xps *.sps *.max *.cbs);;All files (*)",
            )
            if not source:
                return
            package_format, inspection = inspect_save_package(source)
            choices = ["Extracted folder", "PSU", "XPS", "SPS", "CBS"]
            target, accepted = QInputDialog.getItem(
                self, "Convert Save Package", "Destination format:", choices, 1, False,
            )
            if not accepted or not target:
                return
            destination_format = {
                "Extracted folder": "directory", "PSU": "psu", "XPS": "xps",
                "SPS": "sps", "CBS": "cbs",
            }[target]
            destination = QFileDialog.getExistingDirectory(
                self, "Choose Conversion Destination",
                self._last_paths_bucket().get("memcard_export_dir", ""),
            )
            if not destination:
                return
            warnings = list(inspection.metadata_warnings)
            if destination_format in ("xps", "sps"):
                warnings.append(
                    "XPS/SPS do not preserve PS2 attribute bits or descriptive comments."
                )
            elif destination_format == "cbs":
                warnings.append(
                    "CBS export discards attributes and fractional timestamp seconds; "
                    "title and reserved fields are unavailable."
                )
            warning_text = (
                "\n\nMetadata warnings:\n• " + "\n• ".join(warnings) if warnings else ""
            )
            if destination_format == "directory":
                preview = Path(destination) / inspection.directory_id
            else:
                preview = Path(destination) / f"{inspection.directory_id}.{destination_format}"
            question = QMessageBox(self)
            question.setWindowTitle("Convert Save Package — Experimental")
            question.setTextFormat(Qt.TextFormat.PlainText)
            question.setIcon(QMessageBox.Icon.Warning)
            question.setText(
                f"Source: {source} ({package_format.upper()})\n"
                f"Save directory: {inspection.directory_id}\n"
                f"Files: {inspection.file_count} · data: {inspection.total_size_bytes:,} bytes\n"
                f"Output preview: {preview}{warning_text}\n\n"
                "The source remains unchanged. Existing outputs are never replaced. "
                "Conversion is experimental; proceed?"
            )
            question.setStandardButtons(QMessageBox.StandardButton(
                QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No
            ))
            question.setDefaultButton(QMessageBox.StandardButton.No)
            if question.exec() != QMessageBox.StandardButton.Yes:
                return
            output = convert_save_package(
                source, destination_format, destination,
                extension=destination_format if destination_format in ("xps", "sps") else None,
                expected_source_identity=inspection.source_identity,
                allow_metadata_loss=destination_format == "cbs",
            )
            self._show_card_result(
                "Save Conversion Finished",
                f"Converted {package_format.upper()} to {target}:\n{output}\n\n"
                "The original source was not modified."
                + ("\n\nMetadata warnings:\n• " + "\n• ".join(warnings) if warnings else ""),
            )
            self.emit_status(f"Converted {package_format.upper()} save to {target}.")
        except (MemoryCardError, MemoryCardBackendError, OSError, RuntimeError) as exc:
            logger.warning("Save package conversion failed: %s", exc)
            self._show_card_result("Save Conversion Failed", str(exc), failed=True)
        finally:
            self._export_busy = False
            self._update_save_actions()

    def _convert_save_folder(self):
        if self._write_busy or self._export_busy:
            return
        self._export_busy = True
        self._update_save_actions()
        try:
            source = QFileDialog.getExistingDirectory(
                self, "Select Extracted Save Folder",
                self._last_paths_bucket().get("memcard_import_folder_dir", ""),
            )
            if not source:
                return
            package_format, inspection = inspect_save_package(source)
            if package_format != "directory":
                raise MemoryCardError("Selected folder is not a validated extracted save.")
            choices = ["PSU", "XPS", "SPS", "CBS"]
            target, accepted = QInputDialog.getItem(
                self, "Convert Extracted Save", "Destination format:", choices, 0, False,
            )
            if not accepted or not target:
                return
            destination_format = target.casefold()
            destination = QFileDialog.getExistingDirectory(
                self, "Choose Conversion Destination",
                self._last_paths_bucket().get("memcard_export_dir", ""),
            )
            if not destination:
                return
            warnings = list(inspection.metadata_warnings)
            if destination_format in ("xps", "sps"):
                warnings.append(
                    "XPS/SPS do not preserve PS2 attribute bits or descriptive comments."
                )
            elif destination_format == "cbs":
                warnings.append(
                    "CBS export discards attributes and fractional timestamp seconds; "
                    "title and reserved fields are unavailable."
                )
            preview = Path(destination) / f"{inspection.directory_id}.{destination_format}"
            question = QMessageBox(self)
            question.setWindowTitle("Convert Extracted Save — Experimental")
            question.setTextFormat(Qt.TextFormat.PlainText)
            question.setIcon(QMessageBox.Icon.Warning)
            question.setText(
                f"Source folder: {source}\nSave directory: {inspection.directory_id}\n"
                f"Files: {inspection.file_count} · data: {inspection.total_size_bytes:,} bytes\n"
                f"Output preview: {preview}"
                + ("\n\nMetadata warnings:\n• " + "\n• ".join(warnings) if warnings else "")
                + "\n\nThe source remains unchanged and existing outputs are never replaced. Convert?"
            )
            question.setStandardButtons(QMessageBox.StandardButton(
                QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No
            ))
            question.setDefaultButton(QMessageBox.StandardButton.No)
            if question.exec() != QMessageBox.StandardButton.Yes:
                return
            output = convert_save_package(
                source, destination_format, destination,
                extension=destination_format if destination_format in ("xps", "sps") else None,
                expected_source_identity=inspection.source_identity,
                allow_metadata_loss=destination_format == "cbs",
            )
            self._show_card_result(
                "Save Conversion Finished",
                f"Converted extracted save to {target}:\n{output}\n\n"
                "The source folder was not modified."
                + ("\n\nMetadata warnings:\n• " + "\n• ".join(warnings) if warnings else ""),
            )
            self.emit_status(f"Converted extracted save to {target}.")
        except (MemoryCardError, MemoryCardBackendError, OSError, RuntimeError) as exc:
            logger.warning("Extracted save conversion failed: %s", exc)
            self._show_card_result("Save Conversion Failed", str(exc), failed=True)
        finally:
            self._export_busy = False
            self._update_save_actions()

    def _folder_to_xps(self):
        if self._write_busy or self._export_busy:
            return
        extension = self._choose_xps_extension("Convert Save Folder to XPS/SPS")
        if not extension:
            return
        self._export_busy = True
        self._update_save_actions()
        try:
            source = QFileDialog.getExistingDirectory(
                self, "Select Extracted Save Folder",
                self._last_paths_bucket().get("memcard_import_folder_dir", ""),
            )
            if not source:
                return
            destination = QFileDialog.getExistingDirectory(
                self, "Choose XPS/SPS Conversion Destination",
                self._last_paths_bucket().get("memcard_export_dir", ""),
            )
            if not destination:
                return
            question = QMessageBox(self)
            question.setWindowTitle("Convert Save Folder to XPS/SPS — Experimental")
            question.setTextFormat(Qt.TextFormat.PlainText)
            question.setIcon(QMessageBox.Icon.Warning)
            question.setText(
                f"Source folder: {source}\nDestination: {destination}\nFormat: {extension.upper()}\n\n"
                "Only flat extracted save folders are supported. PS2 attribute bits and original "
                "descriptive comments are not represented in XPS/SPS. Existing output is not "
                "overwritten. Convert this save?"
            )
            question.setStandardButtons(QMessageBox.StandardButton(
                QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No
            ))
            question.setDefaultButton(QMessageBox.StandardButton.No)
            if question.exec() != QMessageBox.StandardButton.Yes:
                return
            output = export_extracted_save_to_xps(
                source, destination, extension=extension,
            )
            self._remember_last_path("memcard_import_folder_dir", str(Path(source).parent))
            self._remember_last_path("memcard_export_dir", destination)
            self._show_card_result(
                "XPS/SPS Conversion Finished",
                f"Converted package:\n{output}\n\n"
                "The source was not modified; unsupported metadata was not preserved.",
            )
        except (MemoryCardError, MemoryCardBackendError, OSError, RuntimeError) as exc:
            logger.warning("XPS/SPS conversion failed: %s", exc)
            self._show_card_result("XPS/SPS Conversion Failed", str(exc), failed=True)
        finally:
            self._export_busy = False
            self._update_save_actions()

    def _restore_selected_save_folder(self):
        if getattr(self, "_folder_card", False):
            self._restore_selected_folder_save()
            return
        if self._write_busy or self._export_busy or not self._card_valid or not self._current_card:
            return
        save = self._selected_save()
        if save is None:
            return
        card, save_name = self._current_card, save.dir_name
        self._write_busy = True
        self._update_save_actions()
        try:
            identity = card_file_identity(card)
            source = QFileDialog.getExistingDirectory(
                self, "Select Backed-up Save Folder",
                self._last_paths_bucket().get(
                    "memcard_import_folder_dir", self.config.memcards_path or "",
                ),
            )
            if not source:
                return

            def check_target():
                selected = self._selected_save()
                if (
                    self._current_card != card or not self._card_valid
                    or selected is None or selected.dir_name != save_name
                    or card_file_identity(card) != identity
                ):
                    raise MemoryCardError(
                        "Card or save selection changed; no restore was attempted."
                    )

            check_target()
            source_identity = extracted_save_identity(source)
            preview = preview_extracted_save_import(source, card)
            if extracted_save_identity(source) != source_identity:
                raise MemoryCardError("Backup folder changed during preview; no restore was attempted.")
            check_target()
            if preview.directory_id != save_name or not preview.replaces_existing:
                raise MemoryCardError(
                    f"Backup folder must match the selected existing save {save_name!r}; "
                    "no restore was attempted. Use Import Extracted Save Folder for other saves."
                )
            self._remember_last_path("memcard_import_folder_dir", str(Path(source).parent))
            warnings = (
                "\n\nMetadata warnings:\n• " + "\n• ".join(preview.metadata_warnings)
                if preview.metadata_warnings else ""
            )
            question = QMessageBox(self)
            question.setWindowTitle("Restore Selected Save — Experimental")
            question.setTextFormat(Qt.TextFormat.PlainText)
            question.setIcon(QMessageBox.Icon.Warning)
            question.setText(
                f"Backup folder: {source}\nSave to replace: {save_name}\n"
                f"Files: {preview.file_count} · data: {preview.total_size_bytes:,} bytes\n"
                f"Destination card: {card}{warnings}\n\n"
                "The selected save will be replaced. A verified full-card backup is required "
                "before the staged card is installed. Close PCSX2 first. This operation is "
                "experimental; verify the restored save in PCSX2 before relying on it.\n\n"
                "Restore this save?"
            )
            question.setStandardButtons(QMessageBox.StandardButton(
                QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No
            ))
            question.setDefaultButton(QMessageBox.StandardButton.No)
            if question.exec() != QMessageBox.StandardButton.Yes:
                return
            check_target()
            backup = import_extracted_save_directory(
                source, card, replace_existing=True, expected_destination_identity=identity,
                expected_source_identity=source_identity, expected_save_id=save_name,
            )
            self._show_card_result(
                "Experimental Save Restore Finished",
                f"Restored {save_name} on:\n{card}\n\n"
                f"Verified pre-restore full-card backup:\n{backup}\n\n"
                "Verify the restored save in PCSX2 before relying on it.",
            )
            self.emit_status(f"Experimental save restore finished; backup: {backup}")
        except (MemoryCardCopyError, MemoryCardError, MemoryCardBackendError, OSError, RuntimeError) as exc:
            logger.warning("Save restore failed: %s", exc)
            self._show_card_result("Save Restore Failed", str(exc), failed=True)
        finally:
            self._write_busy = False
            self._update_save_actions()
            if self._card_valid and self._current_card == card:
                self._load_saves()

    def _import_native_folder_save(self, *, package):
        """Preview and worker-import one new save into a native folder card."""
        if (
            self._write_busy or self._export_busy or not self._card_valid
            or not getattr(self, "_folder_card", False) or not self._current_card
        ):
            return
        card = self._current_card
        if not self._begin_workspace():
            return
        try:
            if package:
                source, _selected_filter = QFileDialog.getOpenFileName(
                    self,
                    "Select Save Package for Folder Card",
                    self._last_paths_bucket().get(
                        "memcard_import_psu_dir", self.config.memcards_path or "",
                    ),
                    "PS2 save packages (*.psu *.xps *.sps *.max *.cbs);;All files (*)",
                )
            else:
                source = QFileDialog.getExistingDirectory(
                    self,
                    "Select Extracted Save Folder",
                    self._last_paths_bucket().get(
                        "memcard_import_folder_dir", self.config.memcards_path or "",
                    ),
                )
            if not source:
                return

            from src.core.memory_card_folder_import import (
                import_folder_save,
                preview_folder_save_import,
            )

            def adapt_progress(callback):
                def report(done, total, message):
                    value = min(1000, int(done * 1000 / max(1, total)))
                    item = SimpleNamespace(directory_id=message)
                    callback(SimpleNamespace(item=item, status=message), value, 1000)
                return report

            preview, cancelled = self._run_workspace_phase(
                "Preview Native Folder-Card Import",
                1000,
                lambda cancel, progress: preview_folder_save_import(
                    source, card, progress=adapt_progress(progress), cancel=cancel,
                ),
            )
            if cancelled or self._workspace_guard.closed:
                return
            if preview.conflicts:
                raise FolderMemoryCardError("; ".join(preview.conflicts))
            if (
                self._current_card != card or not self._card_valid
                or not getattr(self, "_folder_card", False)
            ):
                raise MemoryCardError(
                    "Destination folder card changed during preview; no import was attempted."
                )
            self._remember_last_path(
                "memcard_import_psu_dir" if package else "memcard_import_folder_dir",
                str(Path(source).parent if package else source),
            )
            warnings = (
                "\n\nSource metadata warnings:\n• "
                + "\n• ".join(preview.metadata_warnings)
                if preview.metadata_warnings else ""
            )
            question = QMessageBox(self)
            question.setWindowTitle("Import Save to Folder Card — Experimental")
            question.setTextFormat(Qt.TextFormat.PlainText)
            question.setIcon(QMessageBox.Icon.Warning)
            question.setText(
                f"Source: {source} ({preview.package_format.upper()})\n"
                f"Save directory: {preview.directory_id}\n"
                f"Files: {preview.file_count} · data: {preview.total_size_bytes:,} bytes\n"
                f"Destination folder card: {card}\n"
                f"Available virtual capacity: approximately {preview.free_bytes:,} bytes\n"
                f"Estimated allocation: approximately {preview.estimated_size_bytes:,} bytes"
                f"{warnings}\n\n"
                "Existing saves are never replaced. A verified full-card backup is made "
                "before the staged save is published. Native metadata and a new ordering "
                "entry are verified; the complete recovery directory is retained. Close "
                "PCSX2 and other writers first. Folder-card writes are experimental and "
                "independent PCSX2 interoperability is not established.\n\n"
                "Import this save?"
            )
            question.setStandardButtons(
                QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            )
            question.setDefaultButton(QMessageBox.StandardButton.No)
            if question.exec() != QMessageBox.StandardButton.Yes:
                return
            if (
                self._workspace_guard.closed or self._current_card != card
                or not self._card_valid or not getattr(self, "_folder_card", False)
            ):
                raise MemoryCardError(
                    "Destination folder card changed after confirmation; no import was attempted."
                )
            result, cancelled = self._run_workspace_phase(
                "Import Native Folder-Card Save",
                1000,
                lambda cancel, progress: import_folder_save(
                    preview, progress=adapt_progress(progress), cancel=cancel,
                ),
            )
            if cancelled or self._workspace_guard.closed:
                logger.warning(
                    "Folder-card import stopped or window closed; inspect recovery directory %s",
                    getattr(result, "recovery_directory", ""),
                )
                return
            self._show_card_result(
                "Folder-Card Save Import Finished",
                f"Imported and verified {result.directory_id} on:\n{card}\n\n"
                f"Verified pre-import full-card backup:\n{result.verified_backup}\n\n"
                f"Recovery journal and retained transaction data:\n{result.recovery_directory}\n\n"
                "Verify the imported save in PCSX2 before relying on it.",
            )
            self.emit_status(
                f"Folder-card save import finished; recovery: {result.recovery_directory}"
            )
        except (MemoryCardError, FolderMemoryCardError, OSError, RuntimeError, ValueError) as exc:
            logger.warning("Native folder-card save import failed: %s", exc)
            self._workspace_error("Folder-Card Save Import Failed", exc)
        finally:
            if getattr(self, "_workspace_guard", None) is not None:
                self._finish_workspace(card)

    def _import_save_folder(self):
        """Import a validated extracted save folder as an experimental staged write."""
        if getattr(self, "_folder_card", False):
            self._import_native_folder_save(package=False)
            return
        if self._write_busy or self._export_busy or not self._card_valid or not self._current_card:
            return
        card = self._current_card
        self._write_busy = True
        self._update_save_actions()
        try:
            source = QFileDialog.getExistingDirectory(
                self,
                "Select Extracted Save Folder",
                self._last_paths_bucket().get(
                    "memcard_import_folder_dir", self.config.memcards_path or "",
                ),
            )
            if not source:
                return
            self._remember_last_path("memcard_import_folder_dir", str(Path(source).parent))
            identity = card_file_identity(card)
            preview = preview_extracted_save_import(source, card)
            conflict = (
                f"\n\nExisting save {preview.directory_id} will be replaced on the staged image."
                if preview.replaces_existing else ""
            )
            metadata_warning = (
                "\n\nMetadata loss warning:\n• " + "\n• ".join(preview.metadata_warnings)
                if preview.metadata_warnings else ""
            )
            question = QMessageBox(self)
            question.setWindowTitle("Import Extracted Save — Experimental")
            question.setTextFormat(Qt.TextFormat.PlainText)
            question.setIcon(QMessageBox.Icon.Warning)
            question.setText(
                f"Source folder: {source}\nDirectory ID: {preview.directory_id}\n"
                f"Files: {preview.file_count} · data: {preview.total_size_bytes:,} bytes\n"
                f"Destination card: {card}\nAvailable before import: {preview.free_bytes:,} bytes\n"
                f"Estimated allocation: at least {preview.estimated_size_bytes:,} bytes"
                f"{conflict}{metadata_warning}\n\n"
                "A verified full-card backup is required. The write is staged and the original "
                "card is replaced only after filesystem and ECC validation. Close PCSX2 first. "
                "Independent interoperability has not been established; this operation is "
                "experimental. Verify the save in PCSX2 before relying on it.\n\nImport this save?"
            )
            question.setStandardButtons(
                QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            )
            question.setDefaultButton(QMessageBox.StandardButton.No)
            if question.exec() != QMessageBox.StandardButton.Yes:
                return
            if (
                self._current_card != card
                or card_file_identity(card) != identity
            ):
                raise MemoryCardError("Destination card changed after preview; no import was attempted.")
            backup = import_extracted_save_directory(
                source,
                card,
                replace_existing=preview.replaces_existing,
                expected_destination_identity=identity,
            )
            self._show_card_result(
                "Experimental Save Import Finished",
                f"Imported {preview.directory_id} to:\n{card}\n\n"
                f"Verified pre-import full-card backup:\n{backup}\n\n"
                + (
                    "Metadata loss warning:\n• "
                    + "\n• ".join(preview.metadata_warnings)
                    + "\n\n"
                    if preview.metadata_warnings else ""
                )
                + "Filesystem and applicable ECC checks passed on the staged image. "
                "Independent interoperability is unverified; test the card in PCSX2.",
            )
            self.emit_status(f"Experimental save import finished; backup: {backup}")
        except (MemoryCardError, MemoryCardBackendError, OSError, RuntimeError) as exc:
            logger.warning("Extracted save import failed: %s", exc)
            self._show_card_result("Save Import Failed", str(exc), failed=True)
        finally:
            self._write_busy = False
            self._update_save_actions()
            if not self._write_busy and self._card_valid and self._current_card == card:
                self._load_saves()

    def _import_save(self):
        """Import a .bin save dump into the current memory card."""
        if getattr(self, "_folder_card", False):
            return
        if self._write_busy or self._export_busy or not self._card_valid:
            return
        if not self._current_card:
            QMessageBox.information(self, "No Card", "Please select a memory card first.")
            return

        card = self._current_card
        self._write_busy = True
        self._update_save_actions()
        try:
            src_path, _ = QFileDialog.getOpenFileName(
                self, "Select Raw Save Dump to Import",
                self._last_paths_bucket().get("memcard_import_file_dir", self.config.memcards_path or ""),
                "Raw Save Dumps (*.bin);;All Files (*)",
            )
            if not src_path:
                return
            self._remember_last_path("memcard_import_file_dir", str(Path(src_path).parent))
            save_name, ok = QInputDialog.getText(
                self, "Save Directory ID",
                "Enter the save directory ID (1–32 printable ASCII characters, no slashes):",
                text=Path(src_path).stem,
            )
            if not ok or not save_name.strip():
                return
            directory = save_name.strip()
            if (
                len(directory) > 32 or directory in (".", "..")
                or any(not 32 <= ord(char) <= 126 or char in "/\\" for char in directory)
            ):
                self._show_card_result(
                    "Invalid Directory ID",
                    "Use 1–32 printable ASCII characters without slashes. No save write was attempted.",
                    failed=True,
                )
                return
            self._write_save_with_backup(src_path, card, directory, copying=False)
        finally:
            self._write_busy = False
            self._update_save_actions()

    # ------------------------------------------------------------------
    # Copy save to another card
    # ------------------------------------------------------------------

    def _delete_selected_save(self):
        if getattr(self, "_folder_card", False):
            self._delete_selected_folder_save()
            return
        if self._write_busy or self._export_busy or not self._card_valid or not self._current_card:
            return
        save = self._selected_save()
        if save is None:
            QMessageBox.information(self, "No Selection", "Select one save to delete.")
            return
        card, save_name = self._current_card, save.dir_name
        backup = ""
        self._write_busy = True
        self._update_save_actions()
        try:
            preview = prepare_single_save_delete(card, save_name)
            if self._current_card != card or card_file_identity(card) != preview.card_identity:
                raise MemoryCardError("Card changed during delete preview; no deletion was attempted.")
            question = QMessageBox(self)
            question.setWindowTitle("Delete Save — Experimental")
            question.setTextFormat(Qt.TextFormat.PlainText)
            question.setIcon(QMessageBox.Icon.Warning)
            question.setText(
                f"Delete {save_name} from:\n{card}\n\n"
                "A verified full-card backup and staged filesystem validation are required. "
                "Close PCSX2 before proceeding. This operation cannot be undone without "
                "restoring the full-card backup.\n\nDelete this save?"
            )
            question.setStandardButtons(QMessageBox.StandardButton(
                QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No
            ))
            question.setDefaultButton(QMessageBox.StandardButton.No)
            if question.exec() != QMessageBox.StandardButton.Yes:
                return
            selected = self._selected_save()
            if (self._current_card != card or not self._card_valid or selected is None
                    or selected.dir_name != save_name
                    or card_file_identity(card) != preview.card_identity):
                raise MemoryCardError("Card or selection changed after preview; no deletion was attempted.")
            backup = delete_single_save(preview, confirm=True)
            self._load_saves()
            self._show_card_result(
                "Experimental Save Deletion Finished",
                f"Deleted {save_name}.\n\n"
                f"Verified pre-deletion full-card backup:\n{backup}\n\n"
                "Verify the remaining card contents in PCSX2 before relying on them.",
            )
            self.emit_status(f"Experimental save deletion finished; backup: {backup}")
        except (MemoryCardError, MemoryCardBackendError, OSError, RuntimeError) as exc:
            logger.warning("Single-save deletion failed: %s", exc)
            message = str(exc)
            if backup:
                message += f"\n\nVerified pre-deletion full-card backup:\n{backup}"
            self._show_card_result("Save Deletion Failed", message, failed=True)
        finally:
            self._write_busy = False
            self._update_save_actions()

    def _copy_filesystem_save(self):
        from src.core.memory_card_folder_import import FolderSaveImportResult

        if self._write_busy or self._export_busy or not self._card_valid or not self._current_card:
            return
        save = self._selected_save()
        if save is None:
            QMessageBox.information(self, "No Selection", "Please select a save to copy.")
            return
        source, save_name = self._current_card, save.dir_name
        if not self._begin_workspace():
            return
        try:
            destination_kind, accepted = QInputDialog.getItem(
                self,
                "Choose Destination Card Type",
                "Copy this save to:",
                ("Image memory card", "PCSX2 folder card"),
                0,
                False,
            )
            if not accepted:
                return
            last_path = self._last_paths_bucket().get(
                "memcard_copy_card_dir", self.config.memcards_path or "",
            )
            if destination_kind == "PCSX2 folder card":
                destination = QFileDialog.getExistingDirectory(
                    self, "Select Destination PCSX2 Folder Card", last_path,
                )
            else:
                destination, _ = QFileDialog.getOpenFileName(
                    self, "Select Destination Image Memory Card", last_path,
                    "Memory Cards (*.ps2 *.mcd *.mc2 *.bin);;All Files (*)",
                )
            if not destination:
                return
            selected = self._selected_save()
            if (self._current_card != source or not self._card_valid or selected is None
                    or selected.dir_name != save_name):
                raise MemoryCardCopyError(
                    "Source card or selection changed; no copy was attempted."
                )
            self._remember_last_path(
                "memcard_copy_card_dir",
                str(Path(destination).parent if destination_kind == "Image memory card" else destination),
            )
            with tempfile.TemporaryDirectory(prefix=".ps2mm-save-copy-") as staging:
                def adapt_progress(callback):
                    def report(done, total, message):
                        value = min(1000, int(done * 1000 / max(1, total)))
                        item = SimpleNamespace(directory_id=message)
                        callback(SimpleNamespace(item=item, status=message), value, 1000)
                    return report

                preview, cancelled = self._run_workspace_phase(
                    "Preview Complete Save Copy",
                    1000,
                    lambda cancel, progress: prepare_single_save_copy(
                        source, save_name, destination, staging,
                        progress=adapt_progress(progress), cancel=cancel,
                    ),
                )
                if cancelled or self._workspace_guard.closed:
                    return
                selected = self._selected_save()
                if (self._current_card != source or not self._card_valid or selected is None
                        or selected.dir_name != save_name):
                    raise MemoryCardCopyError(
                        "Source card or selection changed during preview; no copy was attempted."
                    )
                details = preview.import_preview
                warnings = tuple(getattr(details, "metadata_warnings", ()))
                warning_text = (
                    "\n\nMetadata warnings:\n• " + "\n• ".join(warnings)
                    if warnings else ""
                )
                if preview.conflicts:
                    conflict_text = "\n".join(preview.conflicts)
                    if preview.destination_kind == "folder":
                        self._show_card_result(
                            "Save Copy Conflict",
                            f"Save {save_name} already exists on the destination folder card; "
                            "folder-card copies never replace saves.\n\n"
                            f"Destination: {destination}\n{conflict_text}",
                            failed=True,
                        )
                        return
                conflict = (
                    f"\n\nCONFLICT: Existing save {details.directory_id} will be replaced."
                    if preview.replaces_existing else ""
                )
                question = QMessageBox(self)
                question.setWindowTitle("Copy Complete Save — Experimental")
                question.setTextFormat(Qt.TextFormat.PlainText)
                question.setIcon(QMessageBox.Icon.Warning)
                question.setText(
                    f"Source card: {source}\nSave directory: {details.directory_id}\n"
                    f"Files: {details.file_count} · data: {details.total_size_bytes:,} bytes\n"
                    f"Destination card: {destination}\nAvailable: {details.free_bytes:,} bytes\n"
                    f"Estimated allocation: at least {details.estimated_size_bytes:,} bytes"
                    f"{conflict}{warning_text}\n\n"
                    "The source is read-only. A verified destination backup is required and "
                    "the save is staged and verified before publication. Close PCSX2 first. "
                    "Verify the copied save in PCSX2 before relying on it.\n\n"
                    + ("Replace the existing image-card save?" if preview.replaces_existing
                       else "Copy this save?")
                )
                question.setStandardButtons(
                    QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
                )
                question.setDefaultButton(QMessageBox.StandardButton.No)
                if question.exec() != QMessageBox.StandardButton.Yes:
                    return
                selected = self._selected_save()
                if (self._current_card != source or not self._card_valid or selected is None
                        or selected.dir_name != save_name):
                    raise MemoryCardCopyError(
                        "Source card or selection changed after preview; no copy was attempted."
                    )
                result, cancelled = self._run_workspace_phase(
                    "Copy Complete Save",
                    1000,
                    lambda cancel, progress: copy_single_save(
                        preview,
                        replace_existing=preview.replaces_existing,
                        progress=adapt_progress(progress),
                        cancel=cancel,
                    ),
                )
            if isinstance(result, FolderSaveImportResult):
                recovery_details = (
                    f"Verified destination backup:\n{result.verified_backup}\n\n"
                    f"Recovery journal:\n{result.journal_path}\n"
                    f"Recovery directory retained:\n{result.recovery_directory}"
                )
            else:
                recovery_details = f"Verified pre-copy full-card backup:\n{result}"
            self._show_card_result(
                "Experimental Save Copy Finished",
                f"Copied {save_name} to:\n{destination}\n\n"
                f"{recovery_details}\n\n"
                + ("The cancellation request arrived after publication completed. "
                   if cancelled else "")
                + "Verify the copied save in PCSX2 before relying on it.",
            )
            self.emit_status(f"Experimental save copy finished: {destination}")
        except MemoryCardCopyCancelled as exc:
            logger.info("Complete save copy cancelled: %s", exc)
            self._show_card_result("Save Copy Cancelled — Source Retained", str(exc))
        except (
            MemoryCardCopyError, MemoryCardError, MemoryCardBackendError,
            FolderMemoryCardError, OSError, RuntimeError,
        ) as exc:
            logger.warning("Complete save copy failed: %s", exc)
            self._show_card_result("Save Copy Failed", str(exc), failed=True)
        finally:
            self._finish_workspace()

    def _move_filesystem_save(self):
        if self._write_busy or self._export_busy or not self._card_valid or not self._current_card:
            return
        save = self._selected_save()
        if save is None:
            QMessageBox.information(self, "No Selection", "Select one save to move.")
            return
        source, save_name = self._current_card, save.dir_name
        folder_source = bool(getattr(self, "_folder_card", False))
        if not self._begin_workspace():
            return
        try:
            source_identity = None if folder_source else card_file_identity(source)
            destination_kind, accepted = QInputDialog.getItem(
                self,
                "Choose Destination Card Type",
                "Move this save to:",
                ("Image memory card", "PCSX2 folder card"),
                0,
                False,
            )
            if not accepted:
                return
            last_path = self._last_paths_bucket().get(
                "memcard_copy_card_dir", self.config.memcards_path or "",
            )
            if destination_kind == "PCSX2 folder card":
                destination = QFileDialog.getExistingDirectory(
                    self, "Select Destination PCSX2 Folder Card", last_path,
                )
            else:
                destination, _ = QFileDialog.getOpenFileName(
                    self, "Select Destination Image Memory Card", last_path,
                    "Memory Cards (*.ps2 *.mcd *.mc2 *.bin);;All Files (*)",
                )
            if not destination:
                return
            selected = self._selected_save()
            current_source_identity = (
                None if folder_source else card_file_identity(source)
            )
            if (self._current_card != source or not self._card_valid or selected is None
                    or selected.dir_name != save_name
                    or (not folder_source and current_source_identity != source_identity)):
                raise MemoryCardCopyError("Source card or selection changed; no move was attempted.")
            self._remember_last_path(
                "memcard_copy_card_dir",
                str(Path(destination).parent if destination_kind == "Image memory card" else destination),
            )
            with tempfile.TemporaryDirectory(
                prefix=".ps2mm-save-move-", dir=str(Path(destination).absolute().parent),
            ) as staging:
                def adapt_progress(callback):
                    def report(done, total, message):
                        value = min(1000, int(done * 1000 / max(1, total)))
                        item = SimpleNamespace(directory_id=message)
                        callback(SimpleNamespace(item=item, status=message), value, 1000)
                    return report

                preview, cancelled = self._run_workspace_phase(
                    "Preview Complete Save Move",
                    1000,
                    lambda cancel, progress: prepare_single_save_copy(
                        source, save_name, destination, staging,
                        progress=adapt_progress(progress), cancel=cancel,
                    ),
                )
                if cancelled or self._workspace_guard.closed:
                    return
                selected = self._selected_save()
                current_source_identity = (
                    None if folder_source else card_file_identity(source)
                )
                if (self._current_card != source or not self._card_valid or selected is None
                        or selected.dir_name != save_name
                        or (
                            not folder_source
                            and (
                                preview.source_identity != source_identity
                                or current_source_identity != source_identity
                            )
                        )):
                    raise MemoryCardCopyError("A card or selection changed during preview; no move was attempted.")
                if preview.destination_kind == "folder" and preview.conflicts:
                    self._show_card_result(
                        "Save Move Conflict",
                        f"Save {save_name} cannot be moved to the destination folder card.\n\n"
                        f"Destination: {destination}\n" + "\n".join(preview.conflicts),
                        failed=True,
                    )
                    return
                details = preview.import_preview
                conflict = (
                    f"\n\nCONFLICT: Existing destination save {details.directory_id} "
                    "will be replaced."
                    if preview.replaces_existing else ""
                )
                warnings = (
                    "\n\nMetadata warnings:\n• " + "\n• ".join(details.metadata_warnings)
                    if details.metadata_warnings else ""
                )
                question = QMessageBox(self)
                question.setWindowTitle("Move Complete Save — Experimental")
                question.setTextFormat(Qt.TextFormat.PlainText)
                question.setIcon(QMessageBox.Icon.Warning)
                question.setText(
                    f"Source card: {source}\nSave: {details.directory_id}\n"
                    f"Files: {details.file_count} · data: {details.total_size_bytes:,} bytes\n"
                    f"Destination card: {destination}\nAvailable: {details.free_bytes:,} bytes\n"
                    f"Estimated allocation: at least {details.estimated_size_bytes:,} bytes"
                    f"{conflict}{warnings}\n\n"
                    "The destination save is independently verified before source deletion. "
                    "Verified destination/source backups and durable recovery records are "
                    "retained. If anything fails before source deletion is confirmed, keep "
                    "both cards and inspect the recovery data. Close PCSX2 first.\n\n"
                    + (
                        "Replace destination save and move?"
                        if preview.replaces_existing else "Move this save?"
                    )
                )
                question.setStandardButtons(QMessageBox.StandardButton(
                    QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No
                ))
                question.setDefaultButton(QMessageBox.StandardButton.No)
                if question.exec() != QMessageBox.StandardButton.Yes:
                    return
                selected = self._selected_save()
                current_source_identity = (
                    None if folder_source else card_file_identity(source)
                )
                if (self._current_card != source or not self._card_valid or selected is None
                        or selected.dir_name != save_name
                        or (not folder_source and current_source_identity != source_identity)):
                    raise MemoryCardCopyError("Card or selection changed after preview; no move was attempted.")
                result, cancelled = self._run_workspace_phase(
                    "Move Complete Save",
                    1000,
                    lambda cancel, progress: move_single_save(
                        preview,
                        confirm=True,
                        progress=adapt_progress(progress),
                        cancel=cancel,
                    ),
                )
            self._load_saves()
            self._show_card_result(
                "Experimental Save Move Finished",
                f"Moved {save_name} to:\n{destination}\n\n"
                f"Verified destination backup:\n{result.destination_backup}\n"
                + (
                    f"Destination recovery record:\n{result.destination_recovery_record}\n"
                    if result.destination_recovery_record else ""
                )
                + f"\nSource pre-delete backup:\n{result.source_backup}\n\n"
                + f"Deletion backup:\n{result.deletion_backup}\n\n"
                + (
                    f"Source recovery record:\n{result.source_recovery_record}\n\n"
                    if result.source_recovery_record else ""
                )
                + f"Durable move recovery record:\n{result.recovery_record}\n\n"
                + (
                    "A cancellation request arrived after the move completed. "
                    if cancelled else ""
                )
                + "Verify the moved save in PCSX2 before relying on it.",
            )
            self.emit_status(f"Experimental save move finished; recovery: {result.recovery_record}")
        except MemoryCardCopyCancelled as exc:
            logger.info("Complete save move cancelled: %s", exc)
            self._show_card_result("Save Move Cancelled — Source Retained", str(exc))
        except (
            MemoryCardCopyError, MemoryCardError, MemoryCardBackendError,
            FolderMemoryCardError, OSError, RuntimeError,
        ) as exc:
            logger.warning("Complete save move failed: %s", exc)
            self._show_card_result("Save Move Failed or Partial", str(exc), failed=True)
        finally:
            self._finish_workspace(source)

    def _copy_save_to_other_card(self):
        """Copy the selected save to a different memory card."""
        if getattr(self, "_folder_card", False):
            return
        if self._write_busy or self._export_busy or not self._card_valid:
            return
        save = self._selected_save()
        if save is None:
            QMessageBox.information(self, "No Selection", "Please select a save to copy.")
            return

        card, directory = self._current_card, save.dir_name
        self._write_busy = True
        self._update_save_actions()
        try:
            dest_card, _ = QFileDialog.getOpenFileName(
                self, "Select Destination Memory Card",
                self._last_paths_bucket().get("memcard_copy_card_dir", self.config.memcards_path or ""),
                "Memory Cards (*.ps2 *.mcd *.mc2 *.bin);;All Files (*)",
            )
            if not dest_card:
                return
            self._remember_last_path("memcard_copy_card_dir", str(Path(dest_card).parent))
            self._write_save_with_backup(card, dest_card, directory, copying=True)
        finally:
            self._write_busy = False
            self._update_save_actions()
