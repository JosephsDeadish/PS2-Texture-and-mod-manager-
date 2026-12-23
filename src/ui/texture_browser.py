"""Installed texture-pack inspection with bounded asynchronous previews."""

from __future__ import annotations

import logging
import os
from collections import OrderedDict
from dataclasses import dataclass
from pathlib import Path
from threading import Event

from PyQt6.QtCore import (
    QObject, QRunnable, QSize, QThreadPool, QTimer, Qt, pyqtSignal, pyqtSlot,
)
from PyQt6.QtGui import QIcon, QImage, QImageReader, QPixmap
from PyQt6.QtWidgets import (
    QComboBox,
    QDialog,
    QDialogButtonBox,
    QGridLayout,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QListWidget,
    QListWidgetItem,
    QPushButton,
    QSlider,
    QSplitter,
    QStackedWidget,
    QTableWidget,
    QTableWidgetItem,
    QVBoxLayout,
    QWidget,
)

from src.core.texture_hash_db import TEXTURE_EXTENSIONS

logger = logging.getLogger(__name__)

_THUMBNAIL_CACHE_LIMIT = 32
_MAX_PENDING_THUMBNAILS = 12
_MAX_TEXTURES = 50_000
_IMAGE_SIZE = 240


@dataclass(frozen=True)
class _Texture:
    path: str
    name: str
    size: int


class _WorkerSignals(QObject):
    finished = pyqtSignal(int, object, str)


class _TextureTask(QRunnable):
    def __init__(self, token: int, kind: str, value: str, size: int = _IMAGE_SIZE):
        super().__init__()
        self.token = token
        self.kind = kind
        self.value = value
        self.size = size
        self.signals = _WorkerSignals()
        self.cancel_event = Event()

    def cancel(self):
        self.cancel_event.set()

    def run(self):
        try:
            if self.cancel_event.is_set():
                return
            if self.kind == "scan":
                result = self._scan(self.value, self.cancel_event)
            else:
                result = self._read_thumbnail(self.value, self.size)
            if self.cancel_event.is_set():
                return
            self.signals.finished.emit(self.token, result, "")
        except Exception as exc:
            self.signals.finished.emit(self.token, None, str(exc))

    @staticmethod
    def _scan(source: str, cancel_event: Event):
        root = Path(source)
        if root.is_file():
            paths = [root] if root.suffix.lower() in TEXTURE_EXTENSIONS else []
        elif root.is_dir():
            paths = []
            for directory, dirs, names in os.walk(root, followlinks=False):
                if cancel_event.is_set():
                    return [], False
                dirs[:] = [
                    name for name in dirs
                    if not (Path(directory) / name).is_symlink()
                ]
                for name in names:
                    if cancel_event.is_set():
                        return [], False
                    path = Path(directory) / name
                    try:
                        if path.suffix.lower() in TEXTURE_EXTENSIONS and not path.is_symlink():
                            paths.append(path)
                    except OSError:
                        continue
                    if len(paths) >= _MAX_TEXTURES:
                        break
                if len(paths) >= _MAX_TEXTURES:
                    break
        else:
            return [], False

        records = []
        for path in sorted(paths, key=lambda item: str(item).casefold()):
            try:
                records.append(_Texture(str(path), path.name, path.stat().st_size))
            except OSError:
                continue
        return records, len(paths) >= _MAX_TEXTURES

    @staticmethod
    def _read_thumbnail(path: str, size: int):
        reader = QImageReader(path)
        reader.setAutoTransform(True)
        detected_format = bytes(reader.format()).decode("ascii", "replace").upper()
        original_size = reader.size()
        if original_size.isValid():
            scale = min(size / original_size.width(), size / original_size.height(), 1.0)
            reader.setScaledSize(QSize(
                max(1, round(original_size.width() * scale)),
                max(1, round(original_size.height() * scale)),
            ))
        image = reader.read()
        if image.isNull():
            return None
        fmt = detected_format or Path(path).suffix.lstrip(".").upper() or "Unknown"
        dimensions = (
            f"{original_size.width()} × {original_size.height()}"
            if original_size.isValid() else "Unknown"
        )
        return image, dimensions, fmt, image.hasAlphaChannel()


class TexturePackBrowserDialog(QDialog):
    """Browse one installed texture pack without rewriting texture contents."""

    def __init__(self, mod, config=None, conflicts=None, parent=None):
        super().__init__(parent)
        self.mod = mod
        self.config = config
        self._conflicts = conflicts or {}
        self._records = []
        self._filtered_records = []
        self._visible_records = []
        self._truncated = False
        self._page = 0
        self._page_size = 200
        self._cache = OrderedDict()
        self._failed_paths = set()
        self._workers = {}
        self._task_paths = {}
        self._pending_paths = set()
        self._next_token = 0
        self._scan_token = -1
        self._selected_path = ""
        self._closed = False
        self._pool = QThreadPool(self)
        self._pool.setMaxThreadCount(2)
        self.setWindowTitle(f"Textures — {mod.name}")
        self.resize(1040, 680)
        self.setMinimumSize(680, 440)
        self._build()
        self._start_scan()

    def _build(self):
        root = QVBoxLayout(self)
        toolbar = QHBoxLayout()
        self._search = QLineEdit()
        self._search.setPlaceholderText("Search filenames and texture IDs…")
        self._search.setClearButtonEnabled(True)
        self._search.setAccessibleName("Search textures in pack")
        self._search_timer = QTimer(self)
        self._search_timer.setSingleShot(True)
        self._search_timer.setInterval(120)
        self._search_timer.timeout.connect(self._apply_filter)
        self._search.textChanged.connect(self._on_search_changed)
        toolbar.addWidget(self._search, 1)

        self._view = QComboBox()
        self._view.addItems(["Gallery", "Table"])
        self._view.setAccessibleName("Texture browser view")
        toolbar.addWidget(self._view)
        toolbar.addWidget(QLabel("Thumbnail size"))
        self._size = QSlider(Qt.Orientation.Horizontal)
        self._size.setRange(64, 224)
        self._size.setValue(128)
        self._size.setFixedWidth(120)
        self._size.setAccessibleName("Texture thumbnail size")
        self._size.valueChanged.connect(self._resize_thumbnails)
        toolbar.addWidget(self._size)
        root.addLayout(toolbar)

        splitter = QSplitter(Qt.Orientation.Horizontal)
        self._gallery = QListWidget()
        self._gallery.setViewMode(QListWidget.ViewMode.IconMode)
        self._gallery.setResizeMode(QListWidget.ResizeMode.Adjust)
        self._gallery.setMovement(QListWidget.Movement.Static)
        self._gallery.setWordWrap(True)
        self._gallery.setSpacing(8)
        self._gallery.currentItemChanged.connect(self._gallery_selection_changed)
        self._gallery.verticalScrollBar().valueChanged.connect(self._schedule_visible_thumbnails)

        self._table = QTableWidget(0, 6)
        self._table.setHorizontalHeaderLabels(
            ["Texture ID / file", "Size", "Dimensions", "Format", "Alpha", "Conflict"]
        )
        self._table.setSelectionBehavior(QTableWidget.SelectionBehavior.SelectRows)
        self._table.setSelectionMode(QTableWidget.SelectionMode.SingleSelection)
        self._table.setEditTriggers(QTableWidget.EditTrigger.NoEditTriggers)
        self._table.verticalHeader().setVisible(False)
        for column, width in enumerate((150, 70, 92, 60, 58, 110)):
            self._table.setColumnWidth(column, width)
        self._table.currentCellChanged.connect(self._table_selection_changed)
        self._table.verticalScrollBar().valueChanged.connect(self._schedule_visible_thumbnails)

        self._stack = QStackedWidget()
        self._stack.addWidget(self._gallery)
        self._stack.addWidget(self._table)
        self._view.currentIndexChanged.connect(self._stack.setCurrentIndex)
        splitter.addWidget(self._stack)

        preview = QWidget()
        preview_layout = QVBoxLayout(preview)
        preview_layout.setContentsMargins(8, 0, 0, 0)
        self._preview_title = QLabel("Select a texture")
        self._preview_title.setWordWrap(True)
        self._preview_title.setStyleSheet("font-weight:bold; font-size:14px;")
        preview_layout.addWidget(self._preview_title)
        self._preview_grid = QGridLayout()
        self._replacement_title = QLabel("Installed replacement")
        self._original_title = QLabel("PCSX2 original dump")
        self._preview_grid.addWidget(self._replacement_title, 0, 0)
        self._preview_grid.addWidget(self._original_title, 0, 1)
        self._replacement = self._preview_label("Replacement")
        self._original = self._preview_label("Original dump unavailable")
        self._preview_grid.addWidget(self._replacement, 1, 0)
        self._preview_grid.addWidget(self._original, 1, 1)
        preview_layout.addLayout(self._preview_grid)
        self._metadata = QLabel("Texture dimensions, format, transparency and file size appear here.")
        self._metadata.setWordWrap(True)
        self._metadata.setTextFormat(Qt.TextFormat.PlainText)
        preview_layout.addWidget(self._metadata)
        self._conflict_label = QLabel("")
        self._conflict_label.setWordWrap(True)
        self._conflict_label.setTextFormat(Qt.TextFormat.PlainText)
        self._conflict_label.setStyleSheet("color:#ffb060;")
        preview_layout.addWidget(self._conflict_label)
        preview_layout.addStretch()
        splitter.addWidget(preview)
        splitter.setStretchFactor(0, 3)
        splitter.setStretchFactor(1, 2)
        root.addWidget(splitter, 1)

        self._status = QLabel("Scanning texture pack…")
        page_row = QHBoxLayout()
        page_row.addWidget(self._status, 1)
        self._previous_page = QPushButton("← Previous")
        self._previous_page.clicked.connect(self._go_previous_page)
        page_row.addWidget(self._previous_page)
        self._page_status = QLabel("")
        page_row.addWidget(self._page_status)
        self._next_page = QPushButton("Next →")
        self._next_page.clicked.connect(self._go_next_page)
        page_row.addWidget(self._next_page)
        root.addLayout(page_row)
        buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Close)
        buttons.rejected.connect(self.reject)
        root.addWidget(buttons)

    @staticmethod
    def _preview_label(text):
        label = QLabel(text)
        label.setAlignment(Qt.AlignmentFlag.AlignCenter)
        label.setMinimumSize(120, 120)
        label.setMaximumSize(240, 240)
        label.setWordWrap(True)
        label.setStyleSheet("background:#0d0d1a; color:#8b8ba8; border:1px solid #30304a;")
        return label

    def _start_scan(self):
        self._scan_token = self._submit("scan", self.mod.path)

    def _submit(self, kind, value, size=_IMAGE_SIZE):
        self._next_token += 1
        token = self._next_token
        worker = _TextureTask(token, kind, value, size)
        worker.signals.finished.connect(self._task_finished)
        self._workers[token] = worker
        self._pool.start(worker)
        return token

    @pyqtSlot(int, object, str)
    def _task_finished(self, token, result, error):
        self._workers.pop(token, None)
        if self._closed:
            return
        if token == self._scan_token:
            if error:
                logger.warning("Could not scan texture pack %s: %s", self.mod.path, error)
                self._status.setText(f"Could not scan this pack: {error}")
                return
            self._records, truncated = result
            self._truncated = truncated
            self._apply_filter()
            return
        if isinstance(result, tuple) and len(result) == 4 and isinstance(result[0], QImage):
            image_data = result
            path = self._task_paths.pop(token, "")
            self._pending_paths.discard(path)
            if path:
                self._cache[path] = image_data
                self._cache.move_to_end(path)
                while len(self._cache) > _THUMBNAIL_CACHE_LIMIT:
                    self._cache.popitem(last=False)
                self._update_items_for_path(path, image_data[0])
                if path == self._selected_path or self._is_selected_original(path):
                    self._show_selected()
        else:
            path = self._task_paths.pop(token, "")
            self._pending_paths.discard(path)
            if path:
                self._failed_paths.add(path)
                self._update_failed_items(path)
                if path == self._selected_path or self._is_selected_original(path):
                    self._show_selected()
        self._schedule_visible_thumbnails()

    def _on_search_changed(self, *_):
        self._page = 0
        self._search_timer.start()

    def _apply_filter(self):
        query = self._search.text().strip().casefold()
        selected = self._selected_path
        self._filtered_records = [
            record for record in self._records
            if not query or query in record.name.casefold() or query in Path(record.name).stem.casefold()
        ]
        page_count = max(1, (len(self._filtered_records) + self._page_size - 1) // self._page_size)
        self._page = min(self._page, page_count - 1)
        start = self._page * self._page_size
        self._visible_records = self._filtered_records[start:start + self._page_size]
        self._gallery.clear()
        self._table.setRowCount(0)
        for record in self._visible_records:
            cached = self._cache.get(record.path)
            failed = record.path in self._failed_paths
            gallery_item = QListWidgetItem(
                QIcon(self._pixmap_for(cached[0])) if cached else QIcon(),
                record.name,
            )
            gallery_item.setData(Qt.ItemDataRole.UserRole, record.path)
            gallery_item.setToolTip(f"{record.name}\n{self._format_size(record.size)}")
            if failed:
                gallery_item.setToolTip(
                    f"{record.name}\n{self._format_size(record.size)}\nPreview unavailable."
                )
            self._gallery.addItem(gallery_item)

            row = self._table.rowCount()
            self._table.insertRow(row)
            file_item = QTableWidgetItem(record.name)
            file_item.setData(Qt.ItemDataRole.UserRole, record.path)
            if cached:
                file_item.setIcon(QIcon(self._pixmap_for(cached[0])))
            self._table.setItem(row, 0, file_item)
            self._table.setItem(row, 1, QTableWidgetItem(self._format_size(record.size)))
            details = cached[1:] if cached else (
                ("Unreadable", "Unsupported", "—")
                if failed else ("Loading…", "—", "—")
            )
            self._table.setItem(row, 2, QTableWidgetItem(details[0]))
            self._table.setItem(row, 3, QTableWidgetItem(details[1]))
            self._table.setItem(row, 4, QTableWidgetItem(
                "Yes" if cached and details[2] else "No" if cached else "—"
            ))
            self._table.setItem(row, 5, QTableWidgetItem(
                self._conflict_table_label(record.name)
            ))
        total = len(self._filtered_records)
        if self._records:
            if total:
                end = min(start + len(self._visible_records), total)
                self._status.setText(
                    f"Showing {start + 1:,}–{end:,} of {total:,} matching textures"
                    + (" (scan capped at 50,000 files)" if self._truncated else "")
                )
            else:
                self._status.setText("No textures match this search.")
        else:
            self._status.setText("No supported texture images found.")
        self._page_status.setText(f"Page {self._page + 1} of {page_count}")
        self._previous_page.setEnabled(self._page > 0)
        self._next_page.setEnabled(self._page + 1 < page_count)
        if selected and any(record.path == selected for record in self._visible_records):
            self._select_path(selected)
        else:
            self._selected_path = ""
            self._preview_title.setText("Select a texture")
            self._metadata.setText("Texture dimensions, format, transparency and file size appear here.")
            self._replacement.clear()
            self._replacement.setText("Replacement")
            self._original.clear()
            self._original.setText("Original dump unavailable")
            self._conflict_label.clear()
        self._schedule_visible_thumbnails()

    def _go_previous_page(self):
        if self._page > 0:
            self._page -= 1
            self._apply_filter()

    def _go_next_page(self):
        if (self._page + 1) * self._page_size < len(self._filtered_records):
            self._page += 1
            self._apply_filter()

    @staticmethod
    def _format_size(size):
        if size < 1024:
            return f"{size} B"
        if size < 1024 ** 2:
            return f"{size / 1024:.1f} KB"
        if size < 1024 ** 3:
            return f"{size / 1024 ** 2:.1f} MB"
        return f"{size / 1024 ** 3:.2f} GB"

    @staticmethod
    def _pixmap_for(image):
        return QPixmap.fromImage(image)

    def _resize_thumbnails(self, value):
        self._gallery.setIconSize(QSize(value, value))
        self._gallery.setGridSize(QSize(value + 42, value + 56))
        self._schedule_visible_thumbnails()

    def _gallery_selection_changed(self, current, _previous):
        if current:
            self._select_path(current.data(Qt.ItemDataRole.UserRole))

    def _table_selection_changed(self, row, _column, _previous_row, _previous_column):
        item = self._table.item(row, 0) if row >= 0 else None
        if item:
            self._select_path(item.data(Qt.ItemDataRole.UserRole))

    def _select_path(self, path):
        self._selected_path = path or ""
        self._show_selected()
        self._schedule_visible_thumbnails()

    def _show_selected(self):
        record = next((item for item in self._records if item.path == self._selected_path), None)
        if not record:
            return
        self._preview_title.setText(record.name)
        conflict = self._conflict_status(record.name)
        self._conflict_label.setText(conflict)
        cached = self._cache.get(record.path)
        if cached:
            image, dimensions, fmt, has_alpha = cached
            self._replacement.setPixmap(self._pixmap_for(image).scaled(
                230, 190, Qt.AspectRatioMode.KeepAspectRatio,
                Qt.TransformationMode.SmoothTransformation,
            ))
            self._replacement.setText("")
            self._metadata.setText(
                f"{dimensions} • {fmt} • "
                f"{'Alpha channel' if has_alpha else 'No alpha channel'} • "
                f"{self._format_size(record.size)}"
            )
        else:
            if record.path in self._failed_paths:
                self._replacement.setText("Preview unavailable")
                self._metadata.setText(
                    f"File size: {self._format_size(record.size)} • "
                    "Image is unreadable or unsupported."
                )
            else:
                self._replacement.setText("Loading replacement preview…")
                self._metadata.setText(f"File size: {self._format_size(record.size)} • Loading image metadata…")
                self._request_thumbnail(record.path)
        original = self._original_dump(record)
        if original:
            original_data = self._cache.get(original)
            if original_data:
                self._original.setPixmap(self._pixmap_for(original_data[0]).scaled(
                    230, 190, Qt.AspectRatioMode.KeepAspectRatio,
                    Qt.TransformationMode.SmoothTransformation,
                ))
                self._original.setText("")
            else:
                if original in self._failed_paths:
                    self._original.setText("Original dump preview unavailable")
                else:
                    self._original.setText("Loading original dump…")
                    self._request_thumbnail(original)
        else:
            self._original.clear()
            self._original.setText("Original dump unavailable")

    def _original_dump(self, record):
        serial = getattr(self.mod, "game_id", "")
        root = getattr(self.config, "textures_path", "") if self.config else ""
        if not serial or not root:
            return ""
        try:
            from src.core.game_registry import is_valid_serial
            if not is_valid_serial(serial):
                return ""
            from src.core.pcsx2_layout import get_texture_dumps_path
            path = Path(get_texture_dumps_path(root, serial)) / record.name
            return str(path) if path.is_file() and not path.is_symlink() else ""
        except (OSError, ValueError):
            return ""

    def _is_selected_original(self, path):
        record = next(
            (item for item in self._records if item.path == self._selected_path),
            None,
        )
        return bool(record and self._original_dump(record) == path)

    def _conflict_status(self, filename):
        matches = self._conflicts.get(filename.casefold(), [])
        if not matches:
            return ""
        descriptions = []
        for winner_id, winner_name, loser_id, loser_name in matches:
            if winner_id == self.mod.id:
                descriptions.append(f"wins over {loser_name}")
            elif loser_id == self.mod.id:
                descriptions.append(f"overridden by {winner_name}")
        if not descriptions:
            return "Conflicts with another enabled pack."
        return "Conflict: " + "; ".join(dict.fromkeys(descriptions))

    def _conflict_table_label(self, filename):
        status = self._conflict_status(filename)
        if not status:
            return "—"
        if "wins over" in status:
            return "Winning"
        if "overridden by" in status:
            return "Overridden"
        return "Conflict"

    def _schedule_visible_thumbnails(self, *_):
        if self._closed or len(self._pending_paths) >= _MAX_PENDING_THUMBNAILS:
            return
        if self._stack.currentIndex() == 0:
            visible = []
            viewport = self._gallery.viewport().rect()
            for index in range(self._gallery.count()):
                item = self._gallery.item(index)
                if self._gallery.visualItemRect(item).intersects(viewport):
                    visible.append(item.data(Qt.ItemDataRole.UserRole))
        else:
            visible = []
            viewport = self._table.viewport().rect()
            for row in range(self._table.rowCount()):
                item = self._table.item(row, 0)
                if item and self._table.visualItemRect(item).intersects(viewport):
                    visible.append(item.data(Qt.ItemDataRole.UserRole))
        candidates = visible[:_MAX_PENDING_THUMBNAILS]
        if self._selected_path:
            candidates.append(self._selected_path)
            original = self._original_dump(next(
                (record for record in self._records if record.path == self._selected_path),
                _Texture("", "", 0),
            ))
            if original:
                candidates.append(original)
        for path in dict.fromkeys(candidates):
            if path and path not in self._cache and path not in self._pending_paths:
                self._request_thumbnail(path)
                if len(self._pending_paths) >= _MAX_PENDING_THUMBNAILS:
                    break

    def _request_thumbnail(self, path):
        if path in self._pending_paths or path in self._cache or path in self._failed_paths:
            return
        self._pending_paths.add(path)
        token = self._submit("thumbnail", path, _IMAGE_SIZE)
        self._task_paths[token] = path

    def _update_items_for_path(self, path, image):
        pixmap = self._pixmap_for(image)
        for index in range(self._gallery.count()):
            item = self._gallery.item(index)
            if item.data(Qt.ItemDataRole.UserRole) == path:
                item.setIcon(QIcon(pixmap))
                break
        data = self._cache.get(path)
        if not data:
            return
        for row in range(self._table.rowCount()):
            item = self._table.item(row, 0)
            if item and item.data(Qt.ItemDataRole.UserRole) == path:
                item.setIcon(QIcon(pixmap))
                self._table.item(row, 2).setText(data[1])
                self._table.item(row, 3).setText(data[2])
                self._table.item(row, 4).setText("Yes" if data[3] else "No")
                break

    def _update_failed_items(self, path):
        for row in range(self._table.rowCount()):
            item = self._table.item(row, 0)
            if item and item.data(Qt.ItemDataRole.UserRole) == path:
                self._table.item(row, 2).setText("Unreadable")
                self._table.item(row, 3).setText("Unsupported")
                self._table.item(row, 4).setText("—")
                break

    def closeEvent(self, event):
        self._closed = True
        for worker in self._workers.values():
            worker.cancel()
        self._pool.clear()
        self._workers.clear()
        self._task_paths.clear()
        self._pending_paths.clear()
        super().closeEvent(event)
