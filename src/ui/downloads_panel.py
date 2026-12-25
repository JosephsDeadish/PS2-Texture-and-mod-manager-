"""Downloads panel — active downloads and history.

Shows currently in-progress downloads with progress indicators, and an
inline download-history log that was previously only accessible as a
pop-up dialog from the Browse panel.
"""

from __future__ import annotations

import html
import logging
import threading as _threading
import tempfile
import webbrowser
import uuid
from pathlib import Path
from typing import List
from urllib.parse import urlparse

from PyQt6.QtCore import QObject, Qt, QTimer, pyqtSignal, pyqtSlot
from PyQt6.QtWidgets import (
    QComboBox,
    QFrame,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QListWidget,
    QMessageBox,
    QPushButton,
    QScrollArea,
    QSplitter,
    QVBoxLayout,
    QWidget,
)

from src.core.config_manager import save_config, ui_state_bucket
from src.models.mod import AppConfig, ModType
from src.ui.base_panel import BasePanel
from src.ui.url_helpers import open_external_url

logger = logging.getLogger(__name__)

_queue_install_lock = _threading.Lock()
_queue_install_inflight: set[str] = set()


def _catalogue_key(entry):
    kind = entry.get("type")
    kind = kind.value if isinstance(kind, ModType) else str(kind or "")
    return "/".join((
        str(entry.get("source", "")).strip().casefold(),
        kind.casefold(),
        str(entry.get("id", "")).strip(),
    ))


class _QueueInstallResult(QObject):
    prepared = pyqtSignal(object, str)
    installed = pyqtSignal()
    finished = pyqtSignal(str)

    def __init__(self, queue_id, db, config, queue=None, *, group_id="", automatic=False):
        from PyQt6.QtCore import QCoreApplication

        super().__init__(QCoreApplication.instance())
        self._queue_id = queue_id
        self._db = db
        self._config = config
        self._queue = queue
        self._group_id = group_id
        self._automatic = automatic
        self.prepared.connect(self._complete)

    @pyqtSlot(object, str)
    def _complete(self, mod, error):
        message = error
        success = False
        try:
            if mod is not None:
                try:
                    if self._automatic:
                        owners = {
                            path for existing in self._db.all() if existing.installed
                            for path in existing.files
                        }
                        conflicts = owners.intersection(mod.files)
                        if conflicts:
                            import shutil
                            storage = Path(self._config.mods_storage_path).resolve()
                            prepared = Path(mod.path)
                            if prepared.parent.resolve() == storage:
                                shutil.rmtree(prepared, ignore_errors=True)
                            raise ValueError(
                                "The archive conflicts with existing installed mod ownership; review is required."
                            )
                    if any(
                        m.installed and (
                            m.download_queue_id == self._queue_id
                            or (
                                mod.catalogue_id
                                and getattr(m, "catalogue_id", "") == mod.catalogue_id
                            )
                        )
                        for m in self._db.all()
                    ):
                        raise ValueError("This download is already registered in the mod library.")
                    mod.enabled = False
                    self._db.add(mod)
                except Exception as exc:
                    message = (
                        f"Installation registration failed: {exc}. "
                        f"Prepared files remain at {mod.path}; the original archive was kept."
                    )
                else:
                    success = True
                    message = f"Installed {mod.name} disabled. Enable and deploy it in the Mod Manager."
                    if self._queue is not None:
                        if self._group_id:
                            self._queue.set_group_installation_state(self._group_id, "installed")
                        else:
                            self._queue.set_installation_state(self._queue_id, "installed")
                    try:
                        from src.core.download_history import record_event, STATUS_SUCCESS
                        record_event(
                            self._config, mod_name=mod.name, mod_type=mod.mod_type.value,
                            serial=mod.game_id, source_url="", status=STATUS_SUCCESS,
                            size_bytes=mod.size_bytes, note="Installed from completed download; disabled.",
                        )
                    except Exception:
                        logger.exception("Could not record completed download installation")
                        message += " Installation history could not be saved."
                    self.installed.emit()
            if self._queue is not None and not success:
                if self._group_id:
                    self._queue.set_group_installation_state(
                        self._group_id, "awaiting_review", message,
                    )
                else:
                    self._queue.set_installation_state(
                        self._queue_id, "awaiting_review", message,
                    )
            self.finished.emit(message)
        finally:
            with _queue_install_lock:
                _queue_install_inflight.discard(self._queue_id)
            self.deleteLater()


def _prepare_queued_install(
    result, queue, entry_id, path, mod_type, storage, metadata,
    *, group_id="", automatic=False,
):
    try:
        from src.core.archive import (
            find_multipart_parts, is_archive, is_multipart_archive,
        )
        from src.core.mod_manager import ModManager

        with tempfile.TemporaryDirectory(prefix="ps2mm_queue_install_") as directory:
            if group_id:
                staged_parts = queue.stage_group_completed(group_id, directory)
                if not staged_parts:
                    raise ValueError("Multipart group has no downloaded parts.")
                staged = staged_parts[0]
                if not is_multipart_archive(str(staged)):
                    raise ValueError("Selected parts do not form a supported multipart archive.")
                found_parts = find_multipart_parts(str(staged))
                if {Path(part).name.casefold() for part in found_parts} != {
                    part.name.casefold() for part in staged_parts
                }:
                    raise ValueError(
                        "Grouped files do not exactly match one supported multipart archive."
                    )
                staged = Path(found_parts[0])
            else:
                if is_multipart_archive(path):
                    raise ValueError(
                        "This is a multipart archive. Group every part in Downloads before installation."
                    )
                staged = queue.stage_completed(entry_id, directory)
                if is_multipart_archive(str(staged)):
                    raise ValueError(
                        "This is a multipart archive. Group every part in Downloads before installation."
                    )
            if not is_archive(str(staged)):
                raise ValueError("Only supported archive downloads can be installed from the queue.")
            mod = ModManager.prepare_install(
                source_path=str(staged), mod_type=mod_type, dest_base=storage,
                name=metadata.get("name", ""), author=metadata.get("author", ""),
                version=metadata.get("version", ""), game_id=metadata.get("game_id", ""),
                description=metadata.get("description", ""),
                source_url=metadata.get("source_url", ""),
            )
        mod.version = metadata.get("version", "")
        mod.enabled = False
        mod.download_queue_id = group_id or entry_id
        mod.catalogue_id = metadata.get("catalogue_id", "")
        result.prepared.emit(mod, "")
    except Exception as exc:
        reason = str(exc) or type(exc).__name__
        prefix = "Automatic installation moved to review" if automatic else "Installation failed"
        result.prepared.emit(
            None, f"{prefix}: {reason}. The downloaded archive was kept."
        )


def _automatic_install_problem(entry, queue, storage):
    """Return why an automatic install is unsafe, or an empty string if eligible."""
    from src.core.archive import is_archive, is_multipart_archive
    from src.core.game_registry import is_valid_serial

    metadata = entry.get("install_metadata", {})
    try:
        ModType(metadata.get("mod_type", ""))
    except ValueError:
        return "No supported mod type was supplied."
    game_id = metadata.get("game_id", "")
    if not game_id or not is_valid_serial(game_id):
        return "A reliable PS2 game serial is required."
    if not storage:
        return "Configure a mod storage folder before automatic installation."
    root = Path(storage)
    try:
        for current in (root, *root.parents):
            info = current.lstat()
            if current != Path(current.anchor) and not current.is_dir():
                return "The mod storage path has a non-directory component."
            if current.is_symlink() or getattr(info, "st_file_attributes", 0) & 0x400:
                return "The mod storage path contains a link or reparse point."
        if not root.is_dir():
            return "The mod storage folder is missing."
    except OSError:
        return "The mod storage folder cannot be inspected safely."
    if entry.get("group_id"):
        group = next(
            (item for item in queue.groups() if item["id"] == entry["group_id"]),
            None,
        )
        if group is None or group["status"] != "completed":
            return "All required multipart files must finish downloading first."
        if not is_multipart_archive(entry["destination"]):
            return "The selected group is not a recognized multipart archive."
    else:
        if is_multipart_archive(entry["destination"]):
            return "Group all archive parts in Downloads before automatic installation."
        if not is_archive(entry["destination"]):
            return "Only supported ZIP, 7z, or RAR archives can be installed automatically."
    return ""


def _history_summary_message(
    entry_count: int, filters_active: bool, total: int | None = None,
) -> str:
    """Return a compact history summary for the current filter state."""
    if entry_count <= 0:
        if filters_active:
            return "No history entries match the current filters. Clear filters to see more."
        return "No download history entries recorded yet. Finished downloads will appear here."

    noun = "entry" if entry_count == 1 else "entries"
    if total is not None and filters_active:
        return f"Showing {entry_count} of {total} download history entries."
    if filters_active:
        return f"Showing {entry_count} matching download history {noun}."
    return f"Showing {entry_count} download history {noun}."


_HISTORY_SORTS = ("Newest first", "Oldest first", "Name (A–Z)", "Largest first")
_QUEUE_STATUS_FILTERS = (
    ("All statuses", "all"),
    ("In progress", "active"),
    ("Queued", "queued"),
    ("Paused", "paused"),
    ("Completed", "completed"),
    ("Failed", "failed"),
    ("Cancelled", "cancelled"),
)


def _filter_queue_entries(entries, status_filter):
    active_statuses = {"downloading", "pausing", "retrying"}
    if status_filter == "all":
        return list(entries)
    if status_filter == "active":
        return [entry for entry in entries if entry.get("status") in active_statuses]
    return [entry for entry in entries if entry.get("status") == status_filter]


def _filter_history(entries, status, mod_type, serial, query, sort):
    serial = "".join(c for c in serial.casefold() if c.isalnum())
    terms = query.casefold().split()
    matches = []
    for entry in entries:
        if status and entry.status != status:
            continue
        entry_type = "save" if entry.mod_type == "save_file" else entry.mod_type
        if mod_type and entry_type != mod_type:
            continue
        normalized_serial = "".join(c for c in str(entry.serial or "").casefold() if c.isalnum())
        if serial and serial not in normalized_serial:
            continue
        searchable = " ".join(str(value or "") for value in (
            entry.mod_name, entry.serial, entry.source_url, entry.note,
            entry.type_label, entry.status_label,
        )).casefold()
        if all(term in searchable for term in terms):
            matches.append(entry)
    # The history log is already newest-first; retain that order for ties.
    if sort == "Oldest first":
        matches.reverse()
    elif sort == "Name (A–Z)":
        matches.sort(key=lambda entry: entry.mod_name.casefold())
    elif sort == "Largest first":
        matches.sort(key=lambda entry: entry.size_bytes, reverse=True)
    return matches


# ---------------------------------------------------------------------------
# Single active-download row widget
# ---------------------------------------------------------------------------

def _download_size(value: int) -> str:
    size = max(0, value)
    for unit in ("B", "KiB", "MiB", "GiB", "TiB"):
        if size < 1024 or unit == "TiB":
            return f"{size:.0f} B" if unit == "B" else f"{size:.1f} {unit}"
        size /= 1024
    return ""


def _download_source_url(value: str) -> str:
    """Only offer browser actions for a complete HTTP(S) source URL."""
    try:
        url = value.strip()
        parsed = urlparse(url)
        if parsed.scheme in ("http", "https") and parsed.hostname:
            return url
    except (AttributeError, ValueError):
        pass
    return ""


def _history_download_details(entry):
    if entry is None:
        return None
    url = _download_source_url(entry.source_url)
    try:
        mod_type = ModType("save_file" if entry.mod_type == "save" else entry.mod_type)
    except (TypeError, ValueError):
        return None
    if not url:
        return None
    return {
        "url": url, "type": mod_type, "name": str(entry.mod_name or ""),
        "game": str(entry.serial or ""), "source_url": url,
    }


class _ActiveDownloadRow(QWidget):
    """Stable row for one transfer, including its post-download installation."""

    status_message = pyqtSignal(str)

    def __init__(self, name: str, parent=None):
        super().__init__(parent)
        from PyQt6.QtWidgets import QProgressBar
        layout = QVBoxLayout(self)
        layout.setContentsMargins(8, 6, 8, 6)
        header = QHBoxLayout()
        self._name_lbl = QLabel(name)
        self._name_lbl.setStyleSheet("color: #c0c0e0;")
        self._name_lbl.setTextFormat(Qt.TextFormat.PlainText)
        self._name_lbl.setWordWrap(True)
        header.addWidget(self._name_lbl, 1)
        self._open_source_btn = QPushButton("Open Source")
        self._open_source_btn.clicked.connect(self._open_source)
        header.addWidget(self._open_source_btn)
        self._copy_source_btn = QPushButton("Copy URL")
        self._copy_source_btn.clicked.connect(self._copy_source)
        header.addWidget(self._copy_source_btn)
        layout.addLayout(header)
        self._status_lbl = QLabel()
        self._status_lbl.setTextFormat(Qt.TextFormat.PlainText)
        self._status_lbl.setWordWrap(True)
        layout.addWidget(self._status_lbl)
        self._bar = QProgressBar()
        self._bar.setRange(0, 0)   # indeterminate by default
        self._bar.setFixedHeight(14)
        layout.addWidget(self._bar)
        self._source_url = ""
        self.update_entry({"name": name, "received": 0, "total": 0})

    def update_entry(self, entry):
        name = entry["name"]
        self._name_lbl.setText(name)
        self._name_lbl.setToolTip(name)
        self.setAccessibleName(f"Active download: {name}")
        self._source_url = _download_source_url(entry.get("source_url", ""))
        for button in (self._open_source_btn, self._copy_source_btn):
            button.setEnabled(bool(self._source_url))
            button.setToolTip(self._source_url or "No HTTP(S) source URL available")
        received, total = entry["received"], entry["total"]
        if entry.get("phase") == "resolving":
            self._bar.setRange(0, 0)
            text = "Resolving • finding the direct download link"
        elif entry.get("phase") == "installing":
            self._bar.setRange(0, 0)
            text = f"Installing • transfer finished • {_download_size(received)} received"
        else:
            self.set_progress(received, total)
            if total > 0:
                percent = min(100, max(0, received) * 100 // total)
                text = f"Downloading • {percent}% • {_download_size(received)} / {_download_size(total)}"
            elif received > 0:
                text = f"Downloading • {_download_size(received)} received • total unknown"
            else:
                text = "Connecting • waiting for file data"
        self._status_lbl.setText(text)
        self._bar.setAccessibleName(text)

    def set_progress(self, received: int, total: int):
        if total > 0:
            # Qt progress values are signed 32-bit integers, unlike byte counts.
            self._bar.setRange(0, 1000)
            self._bar.setValue(min(1000, max(0, received) * 1000 // total))
        else:
            self._bar.setRange(0, 0)

    def set_done(self):
        self._bar.setRange(0, 1)
        self._bar.setValue(1)

    def _open_source(self):
        if self._source_url and open_external_url(
            self._source_url, parent=self, context="active download source",
        ):
            self.status_message.emit("Opened the active download source in your browser.")

    def _copy_source(self):
        if not self._source_url:
            return
        try:
            from PyQt6.QtWidgets import QApplication
            clipboard = QApplication.clipboard()
            if clipboard is None:
                raise RuntimeError("clipboard unavailable")
            clipboard.setText(self._source_url)
        except Exception as exc:
            logger.warning("Could not copy active download source: %s", exc)
            self.status_message.emit("Could not copy the active download source URL.")
            return
        self.status_message.emit("Copied the active download source URL.")


# ---------------------------------------------------------------------------
# Singleton registry of active downloads (app-wide, used by browse_panel too)
# ---------------------------------------------------------------------------


class ActiveDownloads:
    """Lightweight app-wide registry for in-progress downloads.

    Browse panel code calls :meth:`register` when a download starts and
    :meth:`finish` when it completes.  The :class:`DownloadsPanel` polls
    this registry to populate the "Active" section.
    """

    _entries: dict[str, dict] = {}
    _lock = _threading.Lock()

    @classmethod
    def register(cls, download_id: str, name: str, *, source_url: str = "", phase: str = "downloading") -> None:
        with cls._lock:
            cls._entries[download_id] = {
                "id": download_id, "name": name, "received": 0, "total": 0,
                "source_url": source_url, "phase": phase,
            }

    @classmethod
    def update(cls, download_id: str, received: int, total: int) -> None:
        with cls._lock:
            if download_id in cls._entries:
                cls._entries[download_id]["received"] = received
                cls._entries[download_id]["total"] = total

    @classmethod
    def set_installing(cls, download_id: str) -> None:
        cls.set_phase(download_id, "installing")

    @classmethod
    def set_phase(cls, download_id: str, phase: str) -> None:
        with cls._lock:
            if download_id in cls._entries:
                cls._entries[download_id]["phase"] = phase

    @classmethod
    def finish(cls, download_id: str) -> None:
        with cls._lock:
            cls._entries.pop(download_id, None)

    @classmethod
    def all(cls) -> list[dict]:
        with cls._lock:
            return [dict(entry) for entry in cls._entries.values()]

    @classmethod
    def count(cls) -> int:
        with cls._lock:
            return len(cls._entries)


# ---------------------------------------------------------------------------
# Downloads panel
# ---------------------------------------------------------------------------

class DownloadsPanel(BasePanel):
    """Full-page panel for active downloads and download history."""

    mod_installed = pyqtSignal()
    queue_state_changed = pyqtSignal()
    _queue_ready = pyqtSignal(object)
    _queue_feedback = pyqtSignal(str)

    def __init__(self, config: AppConfig, parent=None, *, db=None):
        super().__init__("📥  Downloads", "Active downloads and installation history", parent)
        self.config = config
        self._db = db
        self._history_download_open = False
        self._history_entries: list = []
        self._all_history_entries: list = []
        self._history_stamp = None
        self._selected_source_url: str = ""
        self._active_rows: dict[str, _ActiveDownloadRow] = {}
        self._download_queue = None
        self._queue_ready.connect(self._on_queue_ready)
        self._queue_feedback.connect(self._on_queue_feedback)
        self._filter_timer = QTimer(self)
        self._filter_timer.setSingleShot(True)
        self._filter_timer.setInterval(200)
        self._filter_timer.timeout.connect(self._on_history_filter_changed)
        self._build()
        from src.core.config_manager import get_exe_dir
        queue_path = Path(get_exe_dir()) / "download_queue.json"
        def load_queue():
            from src.core.resumable_downloads import DownloadQueue
            state = ui_state_bucket(self.config, "downloads_panel")
            queue = DownloadQueue(
                queue_path,
                max_concurrent=state.get("queue_concurrency", 3),
                retry_limit=state.get("queue_retries", 2),
            )
            try:
                self._queue_ready.emit(queue)
            except RuntimeError:
                pass
        _threading.Thread(target=load_queue, daemon=True).start()
        # Poll active downloads when the panel is visible
        self._poll_timer = QTimer(self)
        self._poll_timer.setInterval(1000)
        self._poll_timer.timeout.connect(self._poll_downloads)

    def _last_paths_bucket(self) -> dict:
        return ui_state_bucket(self.config, "last_paths")

    def _history_panel_bucket(self) -> dict:
        return ui_state_bucket(self.config, "downloads_panel")

    def _save_panel_config(self, context: str) -> None:
        try:
            save_config(self.config)
        except Exception as exc:
            logger.warning("Could not save downloads panel config after %s: %s", context, exc)
            self._notify_status("Could not save downloads panel settings right now.")

    def _validated_splitter_sizes(self, sizes, *, action: str):
        if not isinstance(sizes, (list, tuple)):
            logger.warning(
                "Ignoring invalid download history splitter state while %s: expected a list, got %r",
                action,
                sizes,
            )
            return None
        try:
            cleaned = [int(size) for size in sizes]
        except (TypeError, ValueError) as exc:
            logger.warning(
                "Ignoring invalid download history splitter state while %s: %s",
                action,
                exc,
            )
            return None
        if len(cleaned) < 2:
            logger.warning(
                "Ignoring invalid download history splitter state while %s: expected at least 2 sizes, got %r",
                action,
                cleaned,
            )
            return None
        return cleaned

    def _notify_status(self, message: str) -> None:
        emitter = getattr(getattr(self, "status_message", None), "emit", None)
        if callable(emitter):
            emitter(message)
        else:
            logger.info(message)

    def _set_history_summary(self, message: str) -> None:
        summary_lbl = getattr(self, "_history_summary_lbl", None)
        setter = getattr(summary_lbl, "setText", None)
        if callable(setter):
            setter(message)

    def _save_history_splitter(self, *_args) -> None:
        splitter = getattr(self, "_history_splitter", None)
        if splitter is None:
            return
        sizes = self._validated_splitter_sizes(
            getattr(splitter, "sizes", lambda: [])(),
            action="saving",
        )
        if sizes is None:
            return
        self._history_panel_bucket()["history_splitter_sizes"] = sizes
        self._save_panel_config("updating download history splitter")

    def _restore_history_splitter(self) -> None:
        splitter = getattr(self, "_history_splitter", None)
        if splitter is None:
            return
        sizes = self._validated_splitter_sizes(
            self._history_panel_bucket().get("history_splitter_sizes", []),
            action="restoring",
        )
        if sizes is None:
            return
        if hasattr(splitter, "setSizes"):
            splitter.setSizes(sizes)

    def _save_history_selection(self, row: int) -> None:
        if getattr(self, "_history_state_syncing", False):
            return
        if row < 0 or row >= len(self._history_entries):
            return
        config = getattr(self, "config", None)
        if config is None:
            return
        entry = self._history_entries[row]
        entry_id = getattr(entry, "id", "")
        if not entry_id:
            return
        bucket = ui_state_bucket(config, "downloads_panel")
        if bucket.get("history_selected_entry_id") == entry_id:
            return
        bucket["history_selected_entry_id"] = str(entry_id)
        self._save_panel_config("updating download history selection")

    def _restore_history_selection(self) -> None:
        config = getattr(self, "config", None)
        if config is None:
            return
        entry_id = ui_state_bucket(config, "downloads_panel").get("history_selected_entry_id", "")
        if not isinstance(entry_id, str):
            logger.warning(
                "Saved download history entry %r is invalid; clearing selection",
                entry_id,
            )
            self._clear_history_selection_state(
                "clearing invalid download history selection",
            )
            return
        if not entry_id:
            return
        for row, entry in enumerate(self._history_entries):
            if getattr(entry, "id", "") != entry_id:
                continue
            self._history_state_syncing = True
            try:
                setter = getattr(self._list_widget, "setCurrentRow", None)
                if callable(setter):
                    setter(row)
                else:
                    self._on_selection_changed(row)
            finally:
                self._history_state_syncing = False
            return
        if any(entry.id == entry_id for entry in self._all_history_entries):
            return  # A filter temporarily hides the saved selection.
        logger.warning(
            "Saved download history entry %r is no longer available; clearing selection",
            entry_id,
        )
        self._clear_history_selection_state(
            "clearing missing download history selection",
        )

    def _clear_history_selection_state(self, context: str) -> None:
        config = getattr(self, "config", None)
        if config is None:
            return
        bucket = ui_state_bucket(config, "downloads_panel")
        if "history_selected_entry_id" not in bucket:
            return
        bucket.pop("history_selected_entry_id", None)
        self._save_panel_config(context)

    def _clear_history_filters(self) -> None:
        widgets = (self._status_combo, self._type_combo, self._serial_edit, self._search_edit)
        self._filter_timer.stop()
        for widget in widgets:
            setter = getattr(widget, "blockSignals", None)
            if callable(setter):
                setter(True)
        try:
            status_idx = self._status_combo.findText("All")
            if status_idx >= 0:
                self._status_combo.setCurrentIndex(status_idx)
            type_idx = self._type_combo.findText("All")
            if type_idx >= 0:
                self._type_combo.setCurrentIndex(type_idx)
            self._serial_edit.setText("")
            self._search_edit.setText("")
        finally:
            for widget in widgets:
                setter = getattr(widget, "blockSignals", None)
                if callable(setter):
                    setter(False)
        self._save_history_filters()
        self._apply_history_filters()

    def showEvent(self, event):
        super().showEvent(event)
        self._refresh_active()
        self._poll_timer.start()

    def hideEvent(self, event):
        if self._filter_timer.isActive():
            self._on_history_filter_changed()
        super().hideEvent(event)
        self._poll_timer.stop()

    # ------------------------------------------------------------------
    # Build
    # ------------------------------------------------------------------

    def _build(self):
        from PyQt6.QtWidgets import (
            QAbstractItemView,
            QHeaderView,
            QMenu,
            QTableWidget,
        )

        content = self._content_layout

        # ── Active downloads section ──────────────────────────────────────
        self._active_summary = QLabel("⬇  Active Downloads")
        self._active_summary.setStyleSheet("font-weight: bold; font-size: 13px; color: #a0a0d0;")
        self._active_summary.setWordWrap(True)
        content.addWidget(self._active_summary)

        self._active_container = QWidget()
        self._active_layout = QVBoxLayout(self._active_container)
        self._active_layout.setContentsMargins(0, 0, 0, 0)
        self._active_layout.setSpacing(2)

        self._active_placeholder = QLabel(
            "No downloads in progress.\n"
            "Start a download from Browse to see transfer and installation progress here."
        )
        self._active_placeholder.setStyleSheet("color: #50507a; font-size: 12px;")
        self._active_placeholder.setWordWrap(True)
        self._active_layout.addWidget(self._active_placeholder)

        self._active_scroll = QScrollArea()
        self._active_scroll.setWidgetResizable(True)
        self._active_scroll.setFrameShape(QFrame.Shape.NoFrame)
        self._active_scroll.setMaximumHeight(240)
        self._active_scroll.setWidget(self._active_container)
        content.addWidget(self._active_scroll)

        queue_header = QHBoxLayout()
        queue_title = QLabel("Resumable direct downloads")
        queue_title.setStyleSheet("font-weight: bold; color: #a0a0d0;")
        queue_header.addWidget(queue_title)
        queue_header.addWidget(QLabel("Parallel:"))
        self._queue_concurrency = QComboBox()
        self._queue_concurrency.setAccessibleName("Maximum simultaneous direct downloads")
        for count in (1, 2, 3, 4, 6, 8):
            self._queue_concurrency.addItem(str(count), count)
        saved_queue_state = ui_state_bucket(self.config, "downloads_panel")
        concurrency = saved_queue_state.get("queue_concurrency", 3)
        self._queue_concurrency.setCurrentIndex(max(
            0, self._queue_concurrency.findData(concurrency)
        ))
        self._queue_concurrency.currentIndexChanged.connect(self._queue_policy_changed)
        queue_header.addWidget(self._queue_concurrency)
        queue_header.addWidget(QLabel("Retries:"))
        self._queue_retries = QComboBox()
        self._queue_retries.setAccessibleName("Automatic transient retry limit")
        for count in range(6):
            self._queue_retries.addItem(str(count), count)
        retries = saved_queue_state.get("queue_retries", 2)
        self._queue_retries.setCurrentIndex(max(0, self._queue_retries.findData(retries)))
        self._queue_retries.currentIndexChanged.connect(self._queue_policy_changed)
        queue_header.addWidget(self._queue_retries)
        queue_header.addWidget(QLabel("Show:"))
        self._queue_status_filter = QComboBox()
        self._queue_status_filter.setAccessibleName("Filter resumable downloads by status")
        for label, value in _QUEUE_STATUS_FILTERS:
            self._queue_status_filter.addItem(label, value)
        saved_status_filter = saved_queue_state.get("queue_status_filter", "all")
        status_index = self._queue_status_filter.findData(saved_status_filter)
        self._queue_status_filter.setCurrentIndex(max(0, status_index))
        self._queue_status_filter.currentIndexChanged.connect(self._queue_filter_changed)
        queue_header.addWidget(self._queue_status_filter)
        queue_header.addStretch(1)
        content.addLayout(queue_header)

        queue_workspace = QSplitter(Qt.Orientation.Horizontal)
        self._queue_list = QTableWidget(0, 6)
        self._queue_list.setAccessibleName("Resumable download queue")
        self._queue_list.setHorizontalHeaderLabels(
            ["File", "Status", "Downloaded", "Speed", "ETA", "Installation"]
        )
        self._queue_list.setSelectionBehavior(
            QAbstractItemView.SelectionBehavior.SelectRows
        )
        self._queue_list.setSelectionMode(
            QAbstractItemView.SelectionMode.ExtendedSelection
        )
        self._queue_list.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        self._queue_list.verticalHeader().setVisible(False)
        self._queue_list.setSortingEnabled(False)
        self._queue_list.setMaximumHeight(210)
        self._queue_list.horizontalHeader().setSectionResizeMode(
            0, QHeaderView.ResizeMode.Stretch
        )
        for column, width in ((1, 96), (2, 150), (3, 90), (4, 70), (5, 120)):
            self._queue_list.setColumnWidth(column, width)
        self._queue_list.currentCellChanged.connect(self._queue_selection_changed)
        queue_workspace.addWidget(self._queue_list)
        self._queue_location = QLabel("Select a download to see its destination.")
        self._queue_location.setWordWrap(True)
        self._queue_location.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        self._queue_location.setMinimumWidth(170)
        queue_workspace.addWidget(self._queue_location)
        queue_workspace.setStretchFactor(0, 4)
        queue_workspace.setStretchFactor(1, 2)
        content.addWidget(queue_workspace)
        queue_controls = QHBoxLayout()
        for label, callback in (
            ("New download", self._queue_add),
            ("Pause", self._queue_pause),
            ("Resume / Retry", self._queue_resume),
            ("Cancel", self._queue_cancel),
            ("Pause all", self._queue_pause_all),
            ("Resume all", self._queue_resume_all),
        ):
            button = QPushButton(label)
            button.clicked.connect(callback)
            queue_controls.addWidget(button)
        more_button = QPushButton("More")
        more_button.setToolTip("Additional actions for the selected download")
        more_menu = QMenu(more_button)
        more_menu.addAction("Review and install…", self._queue_review_install)
        more_menu.addAction("Group selected as multipart…", self._queue_group_selected)
        more_menu.addAction("Retry selected part only…", self._queue_resume_part)
        more_menu.addAction("Open archive folder", self._queue_open_folder)
        more_menu.addSeparator()
        more_menu.addAction("Refresh source…", self._queue_refresh_source)
        more_menu.addAction("Move up", lambda: self._queue_move(-1))
        more_menu.addAction("Move down", lambda: self._queue_move(1))
        more_button.setMenu(more_menu)
        queue_controls.addWidget(more_button)
        content.addLayout(queue_controls)
        self._queue_message = QLabel(
            "Automatic installation is opt-in in Settings and only runs when archive and target checks pass. "
            "Use More to review installation or open the archive folder. Mods stay disabled; "
            "signed/private URLs may need to be re-entered after restart."
        )
        self._queue_message.setWordWrap(True)
        content.addWidget(self._queue_message)

        sep = QFrame()
        sep.setFrameShape(QFrame.Shape.HLine)
        sep.setStyleSheet("color: #1a1a3a;")
        content.addWidget(sep)

        # ── History section ───────────────────────────────────────────────
        hist_hdr = QLabel("📋  Download History")
        hist_hdr.setStyleSheet("font-weight: bold; font-size: 13px; color: #a0a0d0;")
        content.addWidget(hist_hdr)

        search_row = QHBoxLayout()
        self._search_edit = QLineEdit()
        self._search_edit.setPlaceholderText("Search names, sources, notes…")
        self._search_edit.setClearButtonEnabled(True)
        self._search_edit.setAccessibleName("Search download history")
        self._search_edit.textChanged.connect(self._on_history_text_changed)
        search_row.addWidget(self._search_edit, 1)
        search_row.addWidget(QLabel("Sort:"))
        self._sort_combo = QComboBox()
        self._sort_combo.addItems(_HISTORY_SORTS)
        self._sort_combo.currentIndexChanged.connect(self._on_history_filter_changed)
        search_row.addWidget(self._sort_combo)
        content.addLayout(search_row)

        # Filter row
        filter_row = QHBoxLayout()
        filter_row.setSpacing(8)

        filter_row.addWidget(QLabel("Status:"))
        self._status_combo = QComboBox()
        self._status_combo.addItems(["All", "✅ Success", "❌ Failed", "⏭ Skipped"])
        self._status_combo.currentIndexChanged.connect(self._on_history_filter_changed)
        filter_row.addWidget(self._status_combo)

        filter_row.addWidget(QLabel("Type:"))
        self._type_combo = QComboBox()
        self._type_combo.addItems([
            "All", "🎨 Texture Pack", "🔧 PNACH Patch",
            "🖼 Cover Art", "💾 Game Save", "🕹 Cheat", "📦 Other",
        ])
        self._type_combo.currentIndexChanged.connect(self._on_history_filter_changed)
        filter_row.addWidget(self._type_combo)

        filter_row.addWidget(QLabel("Serial:"))
        self._serial_edit = QLineEdit()
        self._serial_edit.setPlaceholderText("Serial or fragment")
        self._serial_edit.setMaximumWidth(130)
        self._serial_edit.setToolTip("Match part of a serial, ignoring case and punctuation")
        self._serial_edit.textChanged.connect(self._on_history_text_changed)
        filter_row.addWidget(self._serial_edit)

        filter_row.addStretch()
        content.addLayout(filter_row)

        self._history_summary_lbl = QLabel("")
        self._history_summary_lbl.setAlignment(Qt.AlignmentFlag.AlignRight)
        self._history_summary_lbl.setStyleSheet("color: #5060a0; font-size: 11px;")
        self._history_summary_lbl.setWordWrap(True)
        content.addWidget(self._history_summary_lbl)

        self._empty_filters_btn = QPushButton("Clear Filters")
        self._empty_filters_btn.clicked.connect(self._clear_history_filters)
        self._empty_filters_btn.hide()
        content.addWidget(self._empty_filters_btn)

        # Splitter: list (left) | detail (right)
        splitter = QSplitter(Qt.Orientation.Horizontal)

        left = QWidget()
        ll = QVBoxLayout(left)
        ll.setContentsMargins(0, 0, 0, 0)
        self._list_widget = QListWidget()
        self._list_widget.setWordWrap(True)
        self._list_widget.setSpacing(3)
        self._list_widget.setAlternatingRowColors(True)
        self._list_widget.currentRowChanged.connect(self._on_selection_changed)
        ll.addWidget(self._list_widget)
        splitter.addWidget(left)

        right = QWidget()
        rl = QVBoxLayout(right)
        rl.setContentsMargins(0, 0, 0, 0)
        self._detail_label = QLabel("← Select an entry to see details")
        self._detail_label.setWordWrap(True)
        self._detail_label.setAlignment(Qt.AlignmentFlag.AlignTop)
        self._detail_label.setTextFormat(Qt.TextFormat.RichText)
        detail_scroll = QScrollArea()
        detail_scroll.setWidgetResizable(True)
        detail_scroll.setFrameShape(QFrame.Shape.NoFrame)
        detail_scroll.setWidget(self._detail_label)
        rl.addWidget(detail_scroll, 1)

        right_sep = QFrame()
        right_sep.setFrameShape(QFrame.Shape.HLine)
        rl.addWidget(right_sep)

        self._review_download_btn = QPushButton("Review Download…")
        self._review_download_btn.setAccessibleName("Review a new download from selected history entry")
        self._review_download_btn.setEnabled(False)
        self._review_download_btn.setToolTip(
            "Select an entry with a supported mod type and HTTP(S) source to review a new download."
        )
        self._review_download_btn.clicked.connect(self._review_history_download)
        rl.addWidget(self._review_download_btn)

        btn_row = QHBoxLayout()
        self._delete_btn = QPushButton("🗑  Delete Entry")
        self._delete_btn.setToolTip("Remove this entry from the history log")
        self._delete_btn.setEnabled(False)
        self._delete_btn.clicked.connect(self._on_delete_entry)
        rl.addWidget(self._delete_btn)

        self._open_source_btn = QPushButton("🌐 Open Source")
        self._open_source_btn.setToolTip("Open the selected entry's source page in your browser")
        self._open_source_btn.setEnabled(False)
        self._open_source_btn.clicked.connect(self._open_selected_source)
        btn_row.addWidget(self._open_source_btn)

        self._copy_source_btn = QPushButton("📋 Copy Source URL")
        self._copy_source_btn.setToolTip("Copy the selected entry's source URL to the clipboard")
        self._copy_source_btn.setEnabled(False)
        self._copy_source_btn.clicked.connect(self._copy_selected_source)
        btn_row.addWidget(self._copy_source_btn)

        btn_row.addStretch()
        rl.addLayout(btn_row)

        splitter.addWidget(right)
        splitter.setStretchFactor(0, 3)
        splitter.setStretchFactor(1, 2)
        self._history_splitter = splitter
        splitter_moved = getattr(splitter, "splitterMoved", None)
        if callable(getattr(splitter_moved, "connect", None)):
            splitter_moved.connect(self._save_history_splitter)
        content.addWidget(splitter, 1)

        # Bottom actions
        bottom_row = QHBoxLayout()
        refresh_hist_btn = QPushButton("🔄 Refresh")
        refresh_hist_btn.setToolTip("Reload the history log from disk")
        refresh_hist_btn.clicked.connect(self._refresh_history)
        bottom_row.addWidget(refresh_hist_btn)

        clear_hist_btn = QPushButton("✖ Clear Filters")
        clear_hist_btn.setToolTip("Reset history search, status, type, and serial filters")
        clear_hist_btn.clicked.connect(self._clear_history_filters)
        bottom_row.addWidget(clear_hist_btn)

        clear_btn = QPushButton("🗑  Clear All History")
        clear_btn.setToolTip("Permanently delete every entry in the history log")
        clear_btn.clicked.connect(self._on_clear)
        bottom_row.addWidget(clear_btn)

        export_btn = QPushButton("📤 Export CSV")
        export_btn.setToolTip("Save the history log as a CSV file")
        export_btn.clicked.connect(self._on_export_csv)
        bottom_row.addWidget(export_btn)

        bottom_row.addStretch()
        content.addLayout(bottom_row)

        self._restore_history_view()
        self._restore_history_filters()
        self._restore_history_splitter()

        # Initial load
        self._refresh_history()

    # ------------------------------------------------------------------
    # History filter state
    # ------------------------------------------------------------------

    def _history_filter_state(self) -> tuple[str, str, str]:
        return (
            self._status_combo.currentText(),
            self._type_combo.currentText(),
            self._serial_edit.text().strip(),
        )

    def _save_history_filters(self) -> None:
        status, mod_type, serial = self._history_filter_state()
        self.config.download_history_status_filter = status or "All"
        self.config.download_history_type_filter = mod_type or "All"
        self.config.download_history_serial_filter = serial
        self._history_panel_bucket().update({
            "query": self._search_edit.text().strip(),
            "sort": self._sort_combo.currentText(),
        })
        self._save_panel_config("updating download history filters")

    def _restore_history_view(self) -> None:
        bucket = self._history_panel_bucket()
        query = bucket.get("query", "")
        sort = bucket.get("sort", _HISTORY_SORTS[0])
        for widget in (self._search_edit, self._sort_combo):
            widget.blockSignals(True)
        try:
            self._search_edit.setText(query if isinstance(query, str) else "")
            self._sort_combo.setCurrentIndex(
                _HISTORY_SORTS.index(sort) if sort in _HISTORY_SORTS else 0
            )
        finally:
            for widget in (self._search_edit, self._sort_combo):
                widget.blockSignals(False)

    def _update_history_source_actions(self, entry=None) -> None:
        enabled = bool(self._selected_source_url.strip())
        for attr in ("_open_source_btn", "_copy_source_btn"):
            button = getattr(self, attr, None)
            setter = getattr(button, "setEnabled", None)
            if callable(setter):
                setter(enabled)
        button = getattr(self, "_review_download_btn", None)
        if button is not None:
            details = _history_download_details(entry)
            available = details is not None and self._db is not None
            button.setEnabled(available and not self._history_download_open)
            button.setToolTip(
                "Review a new full download; nothing starts until Download & Install is pressed."
                if available else
                "Requires a supported mod type, an HTTP(S) source URL, and a loaded mod database."
            )

    def _review_history_download(self):
        if self._history_download_open:
            return
        row = self._list_widget.currentRow()
        entry = self._history_entries[row] if 0 <= row < len(self._history_entries) else None
        details = _history_download_details(entry)
        if details is None or self._db is None:
            self._notify_status("Select a history entry with a supported type and HTTP(S) source.")
            return
        self._history_download_open = True
        self._review_download_btn.setEnabled(False)
        dialog = None
        try:
            # Import lazily: Browse also imports the active-download registry.
            from src.ui.browse_panel import DownloadInstallDialog
            dialog = DownloadInstallDialog(self.config, self._db, self)
            dialog.setWindowTitle("Review New Download from History")
            dialog._url_edit.setText(details["url"])
            dialog._source_url_edit.setText(details["source_url"])
            dialog._name_edit.setText(details["name"])
            dialog._game_edit.setText(details["game"])
            # History does not store authors or descriptions; don't reuse a
            # different download's saved metadata (or treat error notes as it).
            dialog._author_edit.clear()
            dialog._desc_edit.clear()
            dialog._type_combo.setCurrentIndex(dialog._type_combo.findData(details["type"]))
            dialog._status.setText(
                "Review the URL, mod type, and metadata before downloading.\n"
                "History stores a source URL, which may be a web page rather than a file. "
                "If needed, open/copy the source and replace the URL with a direct file link.\n"
                "This starts a new full download, not a resume or repair. Existing mods are not "
                "replaced; installing again may create a duplicate. The original history entry is kept."
            )
            dialog.exec()
        except Exception as exc:
            logger.warning("Could not open history download review: %s", exc)
            self._notify_status("Could not open download review. Please try again.")
        finally:
            if dialog is not None:
                dialog.deleteLater()
            self._history_download_open = False
            row = self._list_widget.currentRow()
            entry = self._history_entries[row] if 0 <= row < len(self._history_entries) else None
            self._update_history_source_actions(entry)

    def _restore_history_filters(self) -> None:
        state_changed = False
        status = getattr(self.config, "download_history_status_filter", "All") or "All"
        mod_type = getattr(self.config, "download_history_type_filter", "All") or "All"
        serial = getattr(self.config, "download_history_serial_filter", "") or ""
        if not isinstance(status, str):
            logger.warning(
                "Saved download history status filter %r is invalid; using All",
                status,
            )
            status = str(status)
            state_changed = True
        if not isinstance(mod_type, str):
            logger.warning(
                "Saved download history type filter %r is invalid; using All",
                mod_type,
            )
            mod_type = str(mod_type)
            state_changed = True
        if not isinstance(serial, str):
            logger.warning(
                "Saved download history serial filter %r is invalid; using text form",
                serial,
            )
            serial = str(serial)
            state_changed = True

        for widget in (self._status_combo, self._type_combo, self._serial_edit):
            widget.blockSignals(True)

        all_status_idx = self._status_combo.findText("All")
        idx = self._status_combo.findText(status)
        if idx >= 0:
            self._status_combo.setCurrentIndex(idx)
        elif status != "All":
            logger.warning(
                "Saved download history status filter %r is no longer available; using All",
                status,
            )
            if all_status_idx >= 0:
                self._status_combo.setCurrentIndex(all_status_idx)
            state_changed = True
        all_type_idx = self._type_combo.findText("All")
        idx = self._type_combo.findText(mod_type)
        if idx >= 0:
            self._type_combo.setCurrentIndex(idx)
        elif mod_type != "All":
            logger.warning(
                "Saved download history type filter %r is no longer available; using All",
                mod_type,
            )
            if all_type_idx >= 0:
                self._type_combo.setCurrentIndex(all_type_idx)
            state_changed = True
        self._serial_edit.setText(serial)

        for widget in (self._status_combo, self._type_combo, self._serial_edit):
            widget.blockSignals(False)

        if state_changed:
            self._save_history_filters()

    def _on_history_filter_changed(self, *_args):
        self._filter_timer.stop()
        self._save_history_filters()
        self._apply_history_filters()

    def _on_history_text_changed(self, *_args):
        self._filter_timer.start()

    # ------------------------------------------------------------------
    # Active downloads
    # ------------------------------------------------------------------

    def _on_queue_ready(self, queue):
        self._download_queue = queue
        queue.configure(
            max_concurrent=self._queue_concurrency.currentData(),
            retry_limit=self._queue_retries.currentData(),
        )
        self._refresh_queue()

    def _queue_policy_changed(self, *_):
        concurrency = self._queue_concurrency.currentData()
        retries = self._queue_retries.currentData()
        state = self._history_panel_bucket()
        state.update({
            "queue_concurrency": concurrency,
            "queue_retries": retries,
        })
        self._save_panel_config("updating direct-download queue policy")
        if self._download_queue is not None:
            self._queue_dispatch(
                lambda: self._download_queue.configure(
                    max_concurrent=concurrency,
                    retry_limit=retries,
                ),
                "Download queue policy updated.",
                "Could not update download queue policy.",
            )

    def _queue_filter_changed(self, *_):
        self._history_panel_bucket()["queue_status_filter"] = (
            self._queue_status_filter.currentData() or "all"
        )
        self._save_panel_config("updating direct-download status filter")
        self._refresh_queue()

    def _on_queue_feedback(self, message):
        self._notify_status(message)
        self._refresh_queue()

    def _queue_dispatch(self, operation, success, failure):
        def run():
            try:
                operation()
                message = success
            except Exception:
                message = failure
            try:
                self._queue_feedback.emit(message)
            except RuntimeError:
                pass
        _threading.Thread(target=run, daemon=True).start()

    def _refresh_queue(self):
        if self._download_queue is None:
            return
        from PyQt6.QtWidgets import QTableWidgetItem

        selected = {
            self._queue_list.item(index.row(), 0).data(Qt.ItemDataRole.UserRole)
            for index in self._queue_list.selectionModel().selectedRows()
            if self._queue_list.item(index.row(), 0)
        }
        current_row = self._queue_list.currentRow()
        current_item = self._queue_list.item(current_row, 0) if current_row >= 0 else None
        current_id = current_item.data(Qt.ItemDataRole.UserRole) if current_item else None
        entries = _filter_queue_entries(
            self._download_queue.entries(),
            self._queue_status_filter.currentData() or "all",
        )
        database_available = False
        installed_ids = set()
        if self._db is not None:
            try:
                installed_ids = {
                    mod.download_queue_id for mod in self._db.all()
                    if mod.download_queue_id and mod.installed
                }
                database_available = True
            except Exception:
                logger.exception(
                    "Could not read installed downloads while refreshing the queue"
                )
        self._queue_list.setSortingEnabled(False)
        self._queue_list.setRowCount(len(entries))
        for row, entry in enumerate(entries):
            path = Path(entry["destination"])
            install_key = entry.get("group_id") or entry["id"]
            downloaded = _download_size(entry["received"])
            if entry["total"]:
                downloaded += " / " + _download_size(entry["total"])
                downloaded += f" ({entry['received'] * 100 // entry['total']}%)"
            else:
                downloaded += " / size unknown"
            speed = entry.get("speed_bps", 0.0)
            eta = entry.get("eta_seconds")
            speed_text = f"{_download_size(int(speed))}/s" if speed else "—"
            eta_text = self._format_eta(eta)
            if not database_available:
                installation = "Unknown"
            elif install_key in installed_ids or entry.get("install_state") == "installed":
                installation = "Installed"
            elif entry.get("install_state") == "installing":
                installation = "Installing…"
            elif entry["status"] == "completed" and entry.get("install_state") == "awaiting_review":
                installation = "Awaiting review"
            elif entry.get("install_mode") == "automatic":
                installation = "Auto if safe"
            elif entry.get("install_mode") == "review":
                installation = "Review after download"
            else:
                installation = "Download only"
            if entry.get("group_id"):
                path_name = (
                    f"{entry['group_label'] or 'Multipart'} "
                    f"({entry['group_index']}/{entry['group_count']}) · {path.name}"
                )
            else:
                path_name = path.name
            values = (
                path_name, entry["status"].capitalize(), downloaded, speed_text,
                eta_text, installation,
            )
            for column, text in enumerate(values):
                item = QTableWidgetItem(text)
                item.setToolTip(text)
                if column == 0:
                    item.setData(Qt.ItemDataRole.UserRole, entry["id"])
                if entry.get("error"):
                    item.setToolTip(f"{text}\n{entry['error']}")
                if column == 5 and entry.get("install_error"):
                    item.setToolTip(f"{text}\n{entry['install_error']}")
                self._queue_list.setItem(row, column, item)
            if entry["id"] in selected:
                self._queue_list.selectRow(row)
            if entry["id"] == current_id:
                self._queue_list.setCurrentCell(row, 0)
        self._queue_list.setSortingEnabled(False)
        if self._download_queue.load_error:
            self._queue_message.setText(self._download_queue.load_error)
        self._start_automatic_installs()
        self._queue_selection_changed()
        self.queue_state_changed.emit()

    def enqueue_catalogue_entry(self, entry):
        """Create a persisted queue entry using the active installation preference."""
        if self._download_queue is None:
            self._notify_status("Download queue is still loading. Try again in a moment.")
            return ""
        url = str(entry.get("direct_download_url", "") or "").strip()
        if not url:
            self._notify_status("This catalogue entry has no direct in-app download link.")
            return ""
        from urllib.parse import unquote, urlsplit
        from src.core.config_manager import get_exe_dir
        import re

        source_name = Path(unquote(urlsplit(url).path.replace("\\", "/"))).name
        suffix = Path(source_name).suffix
        if not re.fullmatch(r"\.[A-Za-z0-9]{1,8}", suffix):
            suffix = ".zip"
        download_dir = Path(get_exe_dir()) / "downloads"
        try:
            download_dir.mkdir(parents=True, exist_ok=True)
            metadata = {
                "name": str(entry.get("name", "") or "")[:512],
                "author": str(entry.get("author", "") or "")[:512],
                "version": str(entry.get("version", "") or "")[:512],
                "description": str(entry.get("description", "") or "")[:512],
                "game_id": str(entry.get("game_serial", "") or "")[:512],
                "mod_type": entry.get("type").value,
                "catalogue_id": _catalogue_key(entry)[:512],
            }
            source_url = str(entry.get("url", "") or "")
            if len(source_url) <= 512:
                from src.core.resumable_downloads import _safe_to_persist_url
                if _safe_to_persist_url(source_url):
                    metadata["source_url"] = source_url
            destination = download_dir / (
                f"catalogue-{uuid.uuid4().hex}{suffix.lower()}"
            )
            mode = getattr(self.config, "download_install_mode", "download_only")
            entry_id = self._download_queue.add(
                url, str(destination), install_mode=mode, metadata=metadata,
            )
            _threading.Thread(
                target=self._start_catalogue_queue_entry,
                args=(entry_id,),
                daemon=True,
            ).start()
        except Exception as exc:
            logger.warning("Could not queue catalogue entry %s: %s", entry.get("id"), exc)
            self._notify_status(f"Could not queue this catalogue download: {exc}")
            return ""
        self._refresh_queue()
        self._notify_status(f"Queued {entry.get('name', 'catalogue download')}.")
        return entry_id

    def _start_catalogue_queue_entry(self, entry_id):
        try:
            self._download_queue.start(entry_id)
        except Exception as exc:
            logger.warning("Could not start catalogue queue entry: %s", exc)
            try:
                self._queue_feedback.emit("Could not start catalogue download; retry is available.")
            except RuntimeError:
                pass

    def focus_queue_entry(self, entry_id):
        if self._download_queue is None:
            return False
        self._queue_status_filter.setCurrentIndex(
            max(0, self._queue_status_filter.findData("all"))
        )
        self._refresh_queue()
        for row in range(self._queue_list.rowCount()):
            item = self._queue_list.item(row, 0)
            if item is not None and item.data(Qt.ItemDataRole.UserRole) == entry_id:
                self._queue_list.setCurrentCell(row, 0)
                self._queue_list.selectRow(row)
                return True
        return False

    def _start_automatic_installs(self):
        if (
            self._download_queue is None
            or getattr(self.config, "download_install_mode", "download_only") != "automatic"
        ):
            return
        entries = self._download_queue.entries()
        by_group = {
            group["id"]: group for group in self._download_queue.groups()
        }
        for entry in entries:
            if (
                entry.get("install_mode") != "automatic"
                or entry["status"] != "completed"
                or entry.get("install_state") in ("installing", "installed")
                or entry.get("install_error")
            ):
                continue
            group_id = entry.get("group_id", "")
            if group_id:
                group = by_group.get(group_id)
                if not group or entry["id"] != group["entries"][0]["id"]:
                    continue
            install_key = group_id or entry["id"]
            if self._db is None:
                problem = "Load the mod library before automatic installation."
            elif not self.config.mods_storage_path:
                problem = "Configure a mod storage folder before automatic installation."
            else:
                problem = _automatic_install_problem(
                    entry, self._download_queue, self.config.mods_storage_path,
                )
            if problem:
                try:
                    if group_id:
                        self._download_queue.set_group_installation_state(
                            group_id, "awaiting_review", problem,
                        )
                    else:
                        self._download_queue.set_installation_state(
                            entry["id"], "awaiting_review", problem,
                        )
                except Exception:
                    logger.warning("Could not persist automatic-install review state")
                continue
            if any(
                mod.download_queue_id == install_key and mod.installed
                for mod in self._db.all()
            ):
                if group_id:
                    self._download_queue.set_group_installation_state(group_id, "installed")
                else:
                    self._download_queue.set_installation_state(entry["id"], "installed")
                continue
            catalogue_id = entry.get("install_metadata", {}).get("catalogue_id", "")
            if catalogue_id and any(
                mod.installed and getattr(mod, "catalogue_id", "") == catalogue_id
                for mod in self._db.all()
            ):
                problem = (
                    "A mod with this exact catalogue provenance is already installed. "
                    "Review the downloaded update instead of installing it automatically."
                )
                if group_id:
                    self._download_queue.set_group_installation_state(
                        group_id, "awaiting_review", problem,
                    )
                else:
                    self._download_queue.set_installation_state(
                        entry["id"], "awaiting_review", problem,
                    )
                continue
            with _queue_install_lock:
                if install_key in _queue_install_inflight:
                    continue
                try:
                    if not self._download_queue.claim_install(entry["id"], automatic=True):
                        continue
                except Exception:
                    logger.warning("Could not claim completed download for automatic installation")
                    continue
                _queue_install_inflight.add(install_key)
            try:
                metadata = dict(entry.get("install_metadata", {}))
                mod_type = ModType(metadata["mod_type"])
                install_entry = group["entries"][0] if group_id else entry
                result = _QueueInstallResult(
                    install_key, self._db, self.config, self._download_queue,
                    group_id=group_id, automatic=True,
                )
                result.installed.connect(self.mod_installed)
                result.finished.connect(self._queue_feedback)
                _threading.Thread(
                    target=_prepare_queued_install,
                    args=(
                        result, self._download_queue, install_entry["id"],
                        install_entry["destination"], mod_type,
                        self.config.mods_storage_path, metadata,
                    ),
                    kwargs={"group_id": group_id, "automatic": True},
                    daemon=True,
                ).start()
            except Exception as exc:
                with _queue_install_lock:
                    _queue_install_inflight.discard(install_key)
                try:
                    if group_id:
                        self._download_queue.set_group_installation_state(
                            group_id, "awaiting_review", str(exc),
                        )
                    else:
                        self._download_queue.set_installation_state(
                            entry["id"], "awaiting_review", str(exc),
                        )
                except Exception:
                    logger.warning("Could not record interrupted automatic-install setup")

    @staticmethod
    def _format_eta(seconds):
        if not isinstance(seconds, (int, float)) or seconds < 0:
            return "—"
        seconds = int(seconds)
        if seconds < 60:
            return f"{seconds}s"
        minutes, seconds = divmod(seconds, 60)
        if minutes < 60:
            return f"{minutes}m {seconds:02d}s"
        hours, minutes = divmod(minutes, 60)
        return f"{hours}h {minutes:02d}m"

    def _queue_selection_changed(self, *_args):
        row = self._queue_list.currentRow()
        current = self._queue_list.item(row, 0) if row >= 0 else None
        if current is None or self._download_queue is None:
            self._queue_location.setText("Select a download to inspect its status and destination.")
            return
        entry_id = current.data(Qt.ItemDataRole.UserRole)
        entry = next(
            (candidate for candidate in self._download_queue.entries()
             if candidate["id"] == entry_id),
            None,
        )
        if entry is None:
            self._queue_location.setText("Selected download is no longer in the queue.")
            return
        destination = Path(entry["destination"])
        source = self._download_queue.source_host(entry_id) or "source URL must be re-entered"
        status = entry["status"].capitalize()
        install_key = entry.get("group_id") or entry_id
        installed = self._db is not None and any(
            mod.download_queue_id == install_key and mod.installed for mod in self._db.all()
        )
        lines = [
            f"<b>{html.escape(destination.name)}</b>",
            f"Status: {html.escape(status)}",
            f"Source host: {html.escape(source)}",
            f"Destination: {html.escape(str(destination))}",
            ("Installed in the mod library." if installed else
             "Installation status unknown." if self._db is None else
             "Not installed through this download."),
        ]
        if entry.get("total"):
            lines.append(
                f"Transfer: {_download_size(entry['received'])} of {_download_size(entry['total'])}"
            )
        if entry.get("group_id"):
            group = next(
                (item for item in self._download_queue.groups()
                 if item["id"] == entry["group_id"]),
                None,
            )
            if group:
                aggregate = _download_size(group["received"])
                if group["total"]:
                    aggregate += f" of {_download_size(group['total'])}"
                else:
                    aggregate += " (part sizes not fully known)"
                lines.append(
                    f"Multipart group: {html.escape(group['label'])} — "
                    f"{html.escape(group['status'])}; {html.escape(aggregate)}"
                )
                if group["missing_parts"]:
                    missing = ", ".join(map(str, group["missing_parts"]))
                    lines.append(f"Missing queued part number(s): {html.escape(missing)}")
                lines.append(
                    f"Parts: {sum(item['status'] == 'completed' for item in group['entries'])}"
                    f"/{group['count']} completed."
                )
        if entry.get("install_error"):
            lines.append(f"Installation: {html.escape(entry['install_error'])}")
        if entry.get("retry_count"):
            lines.append(f"Automatic retries: {entry['retry_count']}")
        if entry.get("error"):
            lines.append(f"Diagnostic: {html.escape(entry['error'])}")
        if entry["status"] == "completed":
            lines.append(
                "Transfer length and local partial-file integrity were checked; no publisher checksum was provided."
            )
        self._queue_location.setText("<br>".join(lines))

    def _queue_selected(self):
        row = self._queue_list.currentRow()
        item = self._queue_list.item(row, 0) if row >= 0 else None
        if item is None:
            self._notify_status("Select a resumable download first.")
            return None
        return item.data(Qt.ItemDataRole.UserRole)

    def _queue_selected_ids(self):
        return [
            self._queue_list.item(index.row(), 0).data(Qt.ItemDataRole.UserRole)
            for index in self._queue_list.selectionModel().selectedRows()
            if self._queue_list.item(index.row(), 0)
        ]

    def _queue_open_folder(self):
        from PyQt6.QtCore import QUrl
        from PyQt6.QtGui import QDesktopServices

        entry_id = self._queue_selected()
        if not entry_id or self._download_queue is None:
            return
        entry = next((e for e in self._download_queue.entries() if e["id"] == entry_id), None)
        if not entry:
            return
        if not QDesktopServices.openUrl(QUrl.fromLocalFile(str(Path(entry["destination"]).parent))):
            self._notify_status("Could not open the download folder.")

    def _queue_review_install(self):
        from PyQt6.QtWidgets import QInputDialog
        from src.ui.import_dialog import ImportModDialog

        entry_id = self._queue_selected()
        if not entry_id or self._download_queue is None:
            return
        entry = next((e for e in self._download_queue.entries() if e["id"] == entry_id), None)
        if not entry or entry["status"] != "completed":
            self._notify_status("Select a completed download to review installation.")
            return
        group_id = entry.get("group_id", "")
        group = next(
            (item for item in self._download_queue.groups() if item["id"] == group_id),
            None,
        ) if group_id else None
        if group_id and (group is None or group["status"] != "completed"):
            missing = group.get("missing_parts", []) if group else []
            detail = f" Missing part numbers: {', '.join(map(str, missing))}." if missing else ""
            self._notify_status("Complete every multipart part before installation." + detail)
            return
        if group:
            entry = group["entries"][0]
        install_key = group_id or entry_id
        if self._db is None or not self.config.mods_storage_path:
            self._notify_status("Configure mod storage and load the mod library before installation.")
            return
        if any(m.download_queue_id == install_key and m.installed for m in self._db.all()):
            self._notify_status("This download is already installed in the mod library.")
            return
        catalogue_id = entry.get("install_metadata", {}).get("catalogue_id", "")
        if catalogue_id and any(
            mod.installed and getattr(mod, "catalogue_id", "") == catalogue_id
            for mod in self._db.all()
        ):
            self._notify_status(
                "This catalogue entry already has an installed mod; review or remove it before installing another copy."
            )
            return
        kinds = (
            ("Texture pack", ModType.TEXTURE_PACK),
            ("PNACH patch", ModType.PNACH),
            ("Cover art", ModType.COVER_ART),
            ("Game save", ModType.SAVE_FILE),
            ("Cheat", ModType.CHEAT),
        )
        selected, ok = QInputDialog.getItem(
            self, "Review installation", "Choose the mod type:", [x[0] for x in kinds], 0, False
        )
        if not ok:
            return
        mod_type = next((kind for name, kind in kinds if name == selected), None)
        if mod_type is None:
            return
        dialog = ImportModDialog(mod_type, self)
        dialog._src_edit.setText(entry["destination"])
        dialog._name_edit.setText(Path(entry["destination"]).stem)
        if dialog.exec() != dialog.DialogCode.Accepted:
            return
        if dialog.source_path != entry["destination"]:
            self._notify_status("The source changed; select its own queue entry instead.")
            return
        with _queue_install_lock:
            if install_key in _queue_install_inflight:
                self._notify_status("This download is already being installed.")
                return
            if not self._download_queue.claim_install(entry["id"]):
                self._notify_status("This download is already being installed or was already installed.")
                return
            _queue_install_inflight.add(install_key)
        result = _QueueInstallResult(
            install_key, self._db, self.config, self._download_queue, group_id=group_id,
        )
        result.installed.connect(self.mod_installed)
        result.finished.connect(self._queue_feedback)
        try:
            _threading.Thread(
                target=_prepare_queued_install,
                args=(result, self._download_queue, entry["id"], entry["destination"], mod_type,
                      self.config.mods_storage_path, dict(dialog.meta)),
                kwargs={"group_id": group_id},
                daemon=True,
            ).start()
        except Exception:
            with _queue_install_lock:
                _queue_install_inflight.discard(install_key)
            if group_id:
                self._download_queue.set_group_installation_state(
                    group_id, "awaiting_review", "Could not start installation; retry is available.",
                )
            else:
                self._download_queue.set_installation_state(
                    entry["id"], "awaiting_review", "Could not start installation; retry is available.",
                )
            result.deleteLater()
            self._notify_status("Could not start installation; the archive was kept.")
            return
        self._notify_status("Verifying and preparing the archive in the background.")

    def _queue_add(self):
        from PyQt6.QtWidgets import QFileDialog, QInputDialog
        if self._download_queue is None:
            self._notify_status("Download queue is still loading.")
            return
        url, ok = QInputDialog.getText(self, "New direct download", "Direct HTTP(S) URL:")
        if not ok or not url.strip():
            return
        destination, _ = QFileDialog.getSaveFileName(self, "Save download as")
        if not destination:
            return
        install_mode = getattr(self.config, "download_install_mode", "download_only")
        metadata = {}
        if install_mode == "automatic":
            kinds = (
                ("Texture pack", ModType.TEXTURE_PACK),
                ("PNACH patch", ModType.PNACH),
                ("Cover art", ModType.COVER_ART),
                ("Game save", ModType.SAVE_FILE),
                ("Cheat", ModType.CHEAT),
            )
            selected, ok = QInputDialog.getItem(
                self, "Automatic installation details", "Mod type:",
                [name for name, _kind in kinds], 0, False,
            )
            if not ok:
                return
            game_id, ok = QInputDialog.getText(
                self, "Automatic installation details", "PS2 game serial (required):",
            )
            if not ok:
                return
            name, ok = QInputDialog.getText(
                self, "Automatic installation details", "Mod name:",
                text=Path(destination).stem,
            )
            if not ok:
                return
            mod_type = next(kind for label, kind in kinds if label == selected)
            metadata = {
                "mod_type": mod_type.value, "game_id": game_id.strip(),
                "name": name.strip(),
            }
        def add_and_start():
            entry_id = self._download_queue.add(
                url, destination, install_mode=install_mode, metadata=metadata,
            )
            self._download_queue.start(entry_id)
        self._queue_dispatch(add_and_start, "Download started.",
                             "Could not start download. Check the URL and destination.")

    def _queue_group_selected(self):
        from PyQt6.QtWidgets import QInputDialog

        if self._download_queue is None:
            return
        entry_ids = self._queue_selected_ids()
        if len(entry_ids) < 2:
            self._notify_status("Select at least two queue parts to create a multipart group.")
            return
        label, ok = QInputDialog.getText(
            self, "Group multipart downloads", "Group name (optional):",
        )
        if not ok:
            return
        def create_group():
            group_id = self._download_queue.group_entries(entry_ids, label=label.strip())
            return group_id
        self._queue_dispatch(
            create_group, "Selected downloads grouped. Parts are not installed until all complete.",
            "Could not group the selected downloads. Check their status and filenames.",
        )

    def _queue_pause(self):
        entry_ids = self._queue_selected_ids()
        if entry_ids:
            entries = {entry["id"]: entry for entry in self._download_queue.entries()}
            groups = {entries[entry_id].get("group_id") for entry_id in entry_ids
                      if entry_id in entries and entries[entry_id].get("group_id")}
            singles = [entry_id for entry_id in entry_ids
                       if entry_id in entries and not entries[entry_id].get("group_id")]
            self._queue_dispatch(
                lambda: (
                    [self._download_queue.pause_group(group_id) for group_id in groups]
                    + [self._download_queue.pause(entry_id) for entry_id in singles]
                ),
                "Selected downloads paused.",
                "Could not pause every selected download.",
            )

    def _queue_resume(self):
        from PyQt6.QtWidgets import QInputDialog
        entry_ids = self._queue_selected_ids()
        if not entry_ids:
            entry_id = self._queue_selected()
            if not entry_id:
                return
            entry_ids = [entry_id]
        current_entries = {entry["id"]: entry for entry in self._download_queue.entries()}
        groups = {
            current_entries[entry_id].get("group_id")
            for entry_id in entry_ids if entry_id in current_entries
            and current_entries[entry_id].get("group_id")
        }
        if groups:
            missing_urls = [
                member for group in self._download_queue.groups() if group["id"] in groups
                for member in group["entries"]
                if self._download_queue.needs_url(member["id"])
                and member["status"] in ("paused", "failed")
            ]
            refreshed = []
            for member in missing_urls:
                url, ok = QInputDialog.getText(
                    self, "Resume multipart part",
                    f"Re-enter the original URL for part {member['group_index']}:",
                )
                if not ok:
                    return
                refreshed.append((member["id"], url))
            singles = [entry_id for entry_id in entry_ids
                       if entry_id in current_entries
                       and not current_entries[entry_id].get("group_id")]
            for single_id in singles:
                if self._download_queue.needs_url(single_id):
                    url, ok = QInputDialog.getText(
                        self, "Resume download", "Re-enter the original URL:",
                    )
                    if not ok:
                        return
                    refreshed.append((single_id, url))
            self._queue_dispatch(
                lambda: (
                    [self._download_queue.start(part_id, url) for part_id, url in refreshed]
                    + [self._download_queue.resume_group(group_id) for group_id in groups]
                    + [self._download_queue.start(entry_id) for entry_id in singles
                       if not self._download_queue.needs_url(entry_id)]
                ),
                "Selected downloads resumed or queued.",
                "Could not resume every selected download.",
            )
            return
        if len(entry_ids) > 1 and any(
            self._download_queue.needs_url(entry_id) for entry_id in entry_ids
        ):
            self._notify_status(
                "One or more selected downloads need their original URL re-entered; resume those individually."
            )
            return
        url = None
        if len(entry_ids) == 1 and self._download_queue.needs_url(entry_ids[0]):
            url, ok = QInputDialog.getText(self, "Resume download", "Re-enter the original URL:")
            if not ok:
                return
        self._queue_dispatch(
            lambda: [self._download_queue.start(entry_id, url) for entry_id in entry_ids],
            "Selected downloads resumed or queued.",
            "Could not resume every selected download. Check the URL and download state.",
        )

    def _queue_resume_part(self):
        from PyQt6.QtWidgets import QInputDialog

        entry_id = self._queue_selected()
        if not entry_id or self._download_queue is None:
            return
        entry = next(
            (item for item in self._download_queue.entries() if item["id"] == entry_id),
            None,
        )
        if not entry or entry["status"] not in ("paused", "failed", "queued"):
            self._notify_status("Select a paused or failed part to retry.")
            return
        url = None
        if self._download_queue.needs_url(entry_id):
            url, ok = QInputDialog.getText(
                self, "Retry download part", "Re-enter the original URL for this part:",
            )
            if not ok:
                return
        self._queue_dispatch(
            lambda: self._download_queue.start(entry_id, url),
            "Selected part resumed or queued.",
            "Could not retry this part. Check its original URL and state.",
        )

    def _queue_pause_all(self):
        if self._download_queue is not None:
            self._queue_dispatch(
                self._download_queue.pause_all,
                "All direct downloads paused.",
                "Could not pause all direct downloads.",
            )

    def _queue_resume_all(self):
        if self._download_queue is not None:
            self._queue_dispatch(
                self._download_queue.resume_all,
                "Eligible direct downloads resumed or queued.",
                "Could not resume direct downloads.",
            )

    def _queue_refresh_source(self):
        from PyQt6.QtWidgets import QInputDialog
        entry_id = self._queue_selected()
        if not entry_id:
            return
        answer = QMessageBox.question(
            self, "Refresh download source",
            "The existing partial file will be discarded and downloaded again from the refreshed URL. Continue?",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.No,
        )
        if answer != QMessageBox.StandardButton.Yes:
            return
        url, ok = QInputDialog.getText(self, "Refresh download source", "New direct HTTP(S) URL:")
        if not ok or not url.strip():
            return

        def refresh_and_start():
            self._download_queue.replace_source(entry_id, url)
            self._download_queue.start(entry_id)

        self._queue_dispatch(
            refresh_and_start, "Source refreshed; download restarted.",
            "Could not refresh the source. Check the URL and queue state.",
        )

    def _queue_move(self, offset: int):
        entry_id = self._queue_selected()
        if not entry_id:
            return
        self._queue_dispatch(
            lambda: self._download_queue.move(entry_id, offset),
            "Download queue order updated.", "Could not change the download queue order.",
        )

    def _queue_cancel(self):
        entry_ids = self._queue_selected_ids()
        if not entry_ids:
            entry_id = self._queue_selected()
            if not entry_id:
                return
            entry_ids = [entry_id]
        def cancel_selected():
            errors = []
            entries = {entry["id"]: entry for entry in self._download_queue.entries()}
            groups = {
                entries[entry_id].get("group_id")
                for entry_id in entry_ids if entry_id in entries
                and entries[entry_id].get("group_id")
            }
            selected = [
                entry_id for entry_id in entry_ids
                if entry_id in entries and not entries[entry_id].get("group_id")
            ]
            for group_id in groups:
                try:
                    self._download_queue.cancel_group(group_id)
                except Exception as exc:
                    errors.append(str(exc))
            for entry_id in selected:
                try:
                    self._download_queue.cancel(entry_id)
                except Exception as exc:
                    errors.append(str(exc))
            if errors:
                raise RuntimeError("; ".join(errors))
        if not self._download_queue:
            return
        self._queue_dispatch(
            cancel_selected, "Selected downloads cancelled.",
            "Could not cancel one or more downloads. Pause active transfers and retry.",
        )

    def _refresh_active(self):
        active = ActiveDownloads.all()
        active_ids = {entry["id"] for entry in active}
        for download_id in list(self._active_rows):
            if download_id not in active_ids:
                row = self._active_rows.pop(download_id)
                self._active_layout.removeWidget(row)
                row.hide()
                row.deleteLater()
        for entry in active:
            row = self._active_rows.get(entry["id"])
            if row is None:
                row = _ActiveDownloadRow(entry["name"])
                row.status_message.connect(self._notify_status)
                self._active_rows[entry["id"]] = row
                self._active_layout.addWidget(row)
            row.update_entry(entry)
        self._active_placeholder.setVisible(not active)
        installing = sum(entry["phase"] == "installing" for entry in active)
        resolving = sum(entry["phase"] == "resolving" for entry in active)
        self._active_summary.setText(
            f"⬇  Active Downloads: {len(active)}"
            f" • {len(active) - installing - resolving} downloading • {installing} installing"
            + (f" • {resolving} resolving" if resolving else "")
            if active else "⬇  Active Downloads: none"
        )

    # ------------------------------------------------------------------
    # History
    # ------------------------------------------------------------------

    _STATUS_MAP = {
        "All": None,
        "✅ Success": "success",
        "❌ Failed": "failed",
        "⏭ Skipped": "skipped",
    }

    _TYPE_MAP = {
        "All": None,
        "🎨 Texture Pack": "texture_pack",
        "🔧 PNACH Patch": "pnach",
        "🖼 Cover Art": "cover_art",
        "💾 Game Save": "save",
        "🕹 Cheat": "cheat",
        "📦 Other": "other",
    }

    def _history_file_stamp(self):
        from src.core.download_history import get_history_file
        try:
            stat = get_history_file(self.config).stat()
            return stat.st_mtime_ns, stat.st_size
        except FileNotFoundError:
            return None
        except OSError as exc:
            logger.warning("Could not inspect download history: %s", exc)
            return None

    def _poll_downloads(self):
        self._refresh_active()
        if getattr(self, "_download_queue", None) is not None:
            self._refresh_queue()
        if self._history_file_stamp() != self._history_stamp:
            self._refresh_history()

    def _refresh_history(self):
        if self._filter_timer.isActive():
            self._filter_timer.stop()
            self._save_history_filters()
        self._history_stamp = self._history_file_stamp()
        try:
            from src.core.download_history import list_history
            self._all_history_entries = list_history(self.config)
        except Exception as exc:
            logger.warning("Failed to load download history: %s", exc)
            self._all_history_entries = []
            self._apply_history_filters()
            empty_msg = f"Could not read history: {exc}"
            self._list_widget.clear()
            self._list_widget.addItem(empty_msg)
            self._detail_label.setText(f"<i>{html.escape(empty_msg)}</i>")
            self._set_history_summary("Could not read download history.")
            return
        self._apply_history_filters()

    def _apply_history_filters(self):
        status_filter = self._STATUS_MAP.get(self._status_combo.currentText())
        type_filter = self._TYPE_MAP.get(self._type_combo.currentText())
        serial_text = self._serial_edit.text().strip()
        serial_filter = serial_text if serial_text else None
        query = self._search_edit.text().strip()
        filters_active = bool(status_filter or type_filter or serial_filter or query)
        self._list_widget.clear()
        self._history_entries = []
        self._detail_label.setText("← Select an entry to see details")
        self._selected_source_url = ""
        self._update_history_source_actions()
        self._delete_btn.setEnabled(False)

        self._history_entries = _filter_history(
            self._all_history_entries, status_filter, type_filter,
            serial_text, query, self._sort_combo.currentText(),
        )
        self._empty_filters_btn.setVisible(not self._history_entries and filters_active)

        for entry in self._history_entries:
            label = (
                f"{entry.status_label}  {entry.mod_name}\n"
                f"{entry.timestamp[:16].replace('T', ' ')}  ·  {entry.type_label}"
                + (f"  ·  {entry.serial}" if entry.serial else "")
            )
            self._list_widget.addItem(label)

        if not self._history_entries:
            if not filters_active:
                empty_msg = "No download history entries recorded yet."
            else:
                empty_msg = "No history entries match the current filters."
            self._list_widget.addItem(empty_msg)
            self._detail_label.setText(f"<i>{empty_msg}</i>")
            self._selected_source_url = ""
            self._update_history_source_actions()
            self._set_history_summary(_history_summary_message(0, filters_active))
        else:
            self._set_history_summary(
                _history_summary_message(
                    len(self._history_entries), filters_active, len(self._all_history_entries),
                )
            )
            self._restore_history_selection()

    def _on_selection_changed(self, row: int):
        if row < 0 or row >= len(self._history_entries):
            self._detail_label.setText("← Select an entry to see details")
            self._delete_btn.setEnabled(False)
            self._selected_source_url = ""
            self._update_history_source_actions()
            return

        e = self._history_entries[row]
        self._selected_source_url = str(getattr(e, "source_url", "") or "").strip()
        self._update_history_source_actions(e)

        try:
            from src.core.download_history import STATUS_COLOR
            color = STATUS_COLOR.get(e.status, "#555")
        except Exception as exc:
            logger.warning("Failed to resolve download history status color: %s", exc)
            color = "#555"

        mod_name = html.escape(str(e.mod_name))
        type_label = html.escape(str(e.type_label))
        status_label = html.escape(str(e.status_label))
        timestamp = html.escape(str(e.timestamp))
        serial = html.escape(str(e.serial))
        source_url = html.escape(str(getattr(e, "source_url", "")))
        size_label = html.escape(str(e.size_label))
        note = html.escape(str(e.note))
        entry_id = html.escape(str(e.id))

        details_html = (
            f"<b>{mod_name}</b><br><br>"
            f"<b>Type:</b> {type_label}<br>"
            f"<b>Status:</b> <span style='color:{color}'>{status_label}</span><br>"
            f"<b>Timestamp:</b> {timestamp}<br>"
        )
        if e.serial:
            details_html += f"<b>Serial:</b> {serial}<br>"
        if getattr(e, "source_url", ""):
            details_html += f"<b>Source:</b> <code>{source_url}</code><br>"
        if e.size_bytes > 0:
            details_html += f"<b>Size:</b> {size_label}<br>"
        if e.note:
            details_html += f"<b>Note:</b> {note}<br>"
        details_html += f"<br><small><i>ID: {entry_id}</i></small>"

        self._detail_label.setText(details_html)
        self._delete_btn.setEnabled(True)
        self._save_history_selection(row)

    def _open_selected_source(self) -> None:
        url = self._selected_source_url.strip()
        if not url:
            self._notify_status("No source URL is available for this history entry.")
            return
        try:
            opened = webbrowser.open(url, new=2)
        except Exception as exc:
            logger.warning("Failed to open download history source URL %s: %s", url, exc)
            self._notify_status("Could not open the selected source URL.")
            return
        if not opened:
            logger.warning("Failed to open download history source URL %s: browser refused", url)
            self._notify_status("Could not open the selected source URL.")
            return
        self._notify_status("Opened the selected source URL in your browser.")

    def _copy_selected_source(self) -> None:
        url = self._selected_source_url.strip()
        if not url:
            self._notify_status("No source URL is available to copy.")
            return
        try:
            from PyQt6.QtWidgets import QApplication
            clipboard = QApplication.clipboard()
            if clipboard is None:
                raise RuntimeError("clipboard unavailable")
            clipboard.setText(url)
        except Exception as exc:
            logger.warning("Failed to copy download history source URL %s: %s", url, exc)
            self._notify_status("Could not copy the selected source URL.")
            return
        self._notify_status("Copied the selected source URL to the clipboard.")

    def _on_delete_entry(self):
        row = self._list_widget.currentRow()
        if row < 0 or row >= len(self._history_entries):
            return
        entry = self._history_entries[row]
        reply = QMessageBox.question(
            self,
            "Delete Entry",
            f"Remove this entry from the history log?\n\n{entry.mod_name}",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
        )
        if reply != QMessageBox.StandardButton.Yes:
            return
        from src.core.download_history import delete_entry
        try:
            delete_entry(entry, self.config)
        except Exception as exc:
            logger.warning("Failed to delete download history entry: %s", exc)
            QMessageBox.critical(self, "Delete Failed", str(exc))
            return
        self._refresh_history()

    def _on_clear(self):
        reply = QMessageBox.question(
            self,
            "Clear History",
            "Delete ALL entries from the history log?\n\nThis cannot be undone.",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
        )
        if reply != QMessageBox.StandardButton.Yes:
            return
        from src.core.download_history import clear_history
        try:
            count = clear_history(self.config)
        except Exception as exc:
            logger.warning("Failed to clear download history: %s", exc)
            QMessageBox.critical(self, "Clear Failed", str(exc))
            return
        self._refresh_history()
        QMessageBox.information(
            self,
            "✅ History Cleared",
            f"Removed {count} entr{'y' if count == 1 else 'ies'} from the history log.",
        )

    def _on_export_csv(self):
        from PyQt6.QtWidgets import QFileDialog
        last_paths = self._last_paths_bucket()
        path, _ = QFileDialog.getSaveFileName(
            self,
            "Export History CSV",
            last_paths.get("download_history_export_dir", "download_history.csv"),
            "CSV files (*.csv)",
        )
        if not path:
            return
        self._last_paths_bucket()["download_history_export_dir"] = str(Path(path).parent)
        self._save_panel_config("updating history export folder")
        try:
            from src.core.download_history import export_history_csv
            result = export_history_csv(self.config, path=path)
        except Exception as exc:
            logger.warning("Failed to export download history CSV: %s", exc)
            QMessageBox.critical(self, "Export Failed", str(exc))
            return
        QMessageBox.information(
            self,
            "✅ Export Complete",
            f"History exported to:\n{result}",
        )

    def refresh(self):
        """Called when the user navigates to this panel."""
        self._refresh_active()
        self._refresh_history()
