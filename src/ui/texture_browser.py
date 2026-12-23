"""Installed texture-pack inspection with bounded asynchronous previews."""

from __future__ import annotations

import logging
import os
from collections import OrderedDict
from dataclasses import dataclass
from pathlib import Path
from threading import Event

from PyQt6.QtCore import (
    QObject, QPoint, QRunnable, QSize, QThreadPool, QTimer, Qt, pyqtSignal, pyqtSlot,
)
from PyQt6.QtGui import QColor, QIcon, QImage, QImageReader, QPainter, QPixmap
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


class _ImagePreview(QLabel):
    """Image preview with checkerboard transparency, wheel zoom and drag pan."""

    def __init__(self, text):
        super().__init__(text)
        self._zoom = 1.0
        self._offset = QPoint()
        self._drag_origin = None
        self.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.setMinimumSize(120, 120)
        self.setMaximumSize(240, 240)
        self.setWordWrap(True)
        self.setToolTip("Use the mouse wheel to zoom and drag to pan. Double-click to reset.")

    def paintEvent(self, event):
        painter = QPainter(self)
        tile = 12
        for y in range(0, self.height(), tile):
            for x in range(0, self.width(), tile):
                painter.fillRect(x, y, tile, tile, QColor(
                    "#737373" if (x // tile + y // tile) % 2 else "#a5a5a5"
                ))
        pixmap = self.pixmap()
        if pixmap and not pixmap.isNull():
            scaled = pixmap.scaled(
                self.size() * self._zoom, Qt.AspectRatioMode.KeepAspectRatio,
                Qt.TransformationMode.SmoothTransformation,
            )
            point = QPoint((self.width() - scaled.width()) // 2, (self.height() - scaled.height()) // 2)
            painter.drawPixmap(point + self._offset, scaled)
        else:
            painter.setPen(QColor("#151515"))
            painter.drawText(self.rect(), Qt.AlignmentFlag.AlignCenter | Qt.TextFlag.TextWordWrap, self.text())
        painter.end()

    def wheelEvent(self, event):
        self._zoom = min(8.0, max(1.0, self._zoom * (1.25 if event.angleDelta().y() > 0 else 0.8)))
        if self._zoom == 1.0:
            self._offset = QPoint()
        self.update()
        event.accept()

    def mousePressEvent(self, event):
        if event.button() == Qt.MouseButton.LeftButton:
            self._drag_origin = event.position().toPoint()
            event.accept()

    def mouseMoveEvent(self, event):
        if self._drag_origin is not None and event.buttons() & Qt.MouseButton.LeftButton:
            point = event.position().toPoint()
            self._offset += point - self._drag_origin
            self._drag_origin = point
            self.update()
            event.accept()

    def mouseReleaseEvent(self, event):
        self._drag_origin = None
        super().mouseReleaseEvent(event)

    def mouseDoubleClickEvent(self, event):
        self._zoom = 1.0
        self._offset = QPoint()
        self.update()
        event.accept()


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

    def __init__(self, mod, config=None, conflicts=None, parent=None, manager=None):
        super().__init__(parent)
        self.mod = mod
        self.config = config
        self.manager = manager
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
        self.finished.connect(self._cancel_tasks)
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
        self._gallery.setSelectionMode(QListWidget.SelectionMode.ExtendedSelection)
        self._gallery.setWordWrap(True)
        self._gallery.setSpacing(8)
        self._gallery.currentItemChanged.connect(self._gallery_selection_changed)
        self._gallery.verticalScrollBar().valueChanged.connect(self._schedule_visible_thumbnails)

        self._table = QTableWidget(0, 6)
        self._table.setHorizontalHeaderLabels(
            ["Texture ID / file", "Size", "Dimensions", "Format", "Alpha", "Conflict"]
        )
        self._table.setSelectionBehavior(QTableWidget.SelectionBehavior.SelectRows)
        self._table.setSelectionMode(QTableWidget.SelectionMode.ExtendedSelection)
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
        self._comparison = QComboBox()
        self._comparison.setAccessibleName("Compare texture with")
        self._comparison.currentIndexChanged.connect(self._show_selected)
        self._preview_grid.addWidget(self._replacement_title, 0, 0)
        self._preview_grid.addWidget(self._comparison, 0, 1)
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
        decision_row = QHBoxLayout()
        self._choose_winner = QPushButton("Use comparison pack")
        self._choose_winner.clicked.connect(self._apply_texture_winner)
        self._reset_winner = QPushButton("Reset to priority")
        self._reset_winner.clicked.connect(self._reset_texture_winner)
        decision_row.addWidget(self._choose_winner)
        decision_row.addWidget(self._reset_winner)
        preview_layout.addLayout(decision_row)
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
        return _ImagePreview(text)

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
                if path == self._selected_path or path == self._comparison.currentData():
                    self._show_selected()
        else:
            path = self._task_paths.pop(token, "")
            self._pending_paths.discard(path)
            if path:
                self._failed_paths.add(path)
                self._update_failed_items(path)
                if path == self._selected_path or path == self._comparison.currentData():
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
                self._conflict_table_label(record)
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
        previous_comparison = self._comparison.currentData() if path == self._selected_path else None
        self._selected_path = path or ""
        record = next((item for item in self._records if item.path == self._selected_path), None)
        self._comparison.blockSignals(True)
        self._comparison.clear()
        original = self._original_dump(record) if record else ""
        self._comparison.addItem("Original dump" if original else "Original dump unavailable", original)
        for provider_id, name, priority, source in self._providers(record):
            if provider_id != self.mod.id:
                self._comparison.addItem(f"{name} · priority {priority}", source)
                self._comparison.setItemData(
                    self._comparison.count() - 1, provider_id, Qt.ItemDataRole.UserRole + 1
                )
        if previous_comparison:
            index = self._comparison.findData(previous_comparison)
            if index >= 0:
                self._comparison.setCurrentIndex(index)
        self._comparison.blockSignals(False)
        self._show_selected()
        self._schedule_visible_thumbnails()

    def _show_selected(self, *_):
        record = next((item for item in self._records if item.path == self._selected_path), None)
        if not record:
            return
        self._preview_title.setText(record.name)
        conflict = self._conflict_status(record)
        self._conflict_label.setText(conflict)
        providers = self._providers(record)
        key = self._conflict_key(record)
        selected_keys = [
            self._conflict_key(item) for item in self._selected_records_for_decision()
        ]
        saved_winner = self.manager.get_texture_winner(key) if self.manager and key else None
        self._choose_winner.setEnabled(
            bool(self.manager and len(providers) > 1
                 and self._comparison.currentData(Qt.ItemDataRole.UserRole + 1))
        )
        self._reset_winner.setEnabled(bool(self.manager and any(
            self.manager.get_texture_winner(item_key) for item_key in selected_keys if item_key
        )))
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
        original = self._comparison.currentData() or ""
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
                    self._original.setText("Comparison preview unavailable")
                else:
                    self._original.setText("Loading comparison preview…")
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

    def _providers(self, record):
        if record is None:
            return []
        root = Path(self.mod.path)
        try:
            key = Path(record.path).relative_to(root).as_posix() if root.is_dir() else record.name
        except ValueError:
            return []
        return self._conflicts.get(key, [])

    def _conflict_key(self, record):
        if record is None:
            return ""
        try:
            root = Path(self.mod.path)
            return Path(record.path).relative_to(root).as_posix() if root.is_dir() else record.name
        except ValueError:
            return ""

    def _selected_records_for_decision(self):
        selected_paths = set()
        if self._stack.currentIndex() == 0:
            selected_paths.update(
                item.data(Qt.ItemDataRole.UserRole) for item in self._gallery.selectedItems()
            )
        else:
            selected_paths.update(
                item.data(Qt.ItemDataRole.UserRole)
                for item in self._table.selectedItems() if item.column() == 0
            )
        return [
            record for record in self._records
            if record.path in selected_paths
        ]

    def _conflict_status(self, record):
        providers = self._providers(record)
        key = self._conflict_key(record)
        saved = self.manager.get_texture_winner(key) if self.manager and key else None
        if not saved:
            if len(providers) < 2:
                return ""
        else:
            saved_mod = self.manager.db.get(saved)
            saved_source = (
                self.manager._texture_source(saved_mod, key)
                if saved_mod and saved_mod.enabled
                and not getattr(saved_mod, "discovered", False)
                and getattr(saved_mod, "author", "") != "Existing Installation"
                else None
            )
            if saved_source is None:
                label = saved_mod.name if saved_mod else saved
                return f"Unresolved manual preference: {label} unavailable · automatic priority fallback"
            winner = next((provider for provider in providers if provider[0] == saved), None)
            if winner:
                return f"Manual preference: {winner[1]} · {len(providers)} enabled providers"
            return f"Manual preference: {saved_mod.name} · no active competing provider"
        if len(providers) < 2:
            return ""
        leader = providers[0]
        role = "Priority leader" if leader[0] == self.mod.id else f"Priority leader: {leader[1]}"
        return f"Automatic priority winner: {role} · {len(providers)} enabled providers"

    def _apply_texture_winner(self):
        provider_id = self._comparison.currentData(Qt.ItemDataRole.UserRole + 1)
        provider = self.manager.db.get(provider_id) if self.manager and provider_id else None
        records = self._selected_records_for_decision()
        if not provider:
            return
        if not records:
            from PyQt6.QtWidgets import QMessageBox
            QMessageBox.information(self, "No textures selected", "Select one or more textures to change.")
            return
        choices = {}
        skipped = []
        for record in records:
            key = self._conflict_key(record)
            if len(self._providers(record)) < 2:
                skipped.append(key)
                continue
            source = self.manager._texture_source(provider, key)
            if source is not None:
                choices[key] = provider_id
            else:
                skipped.append(key)
        if not choices:
            QMessageBox.information(
                self, "No applicable texture decisions",
                "The selected provider does not compete for any selected texture.",
            )
            return
        preview = "\n".join(f"  {key} → {provider.name}" for key in list(choices)[:12])
        if len(choices) > 12:
            preview += f"\n  … and {len(choices) - 12} more"
        if skipped:
            preview += f"\n\n{len(skipped)} selected texture(s) are not provided by {provider.name} and will be skipped."
        from PyQt6.QtWidgets import QMessageBox
        answer = QMessageBox.question(
            self, "Preview texture winner change",
            f"Apply {provider.name} as the manual preference for {len(choices)} selected texture(s)?\n\n"
            f"{preview}\n\n"
            "This reconciles the selected texture files through the guarded PCSX2 deployment path.",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.No,
        )
        if answer != QMessageBox.StandardButton.Yes:
            return
        try:
            _count, warnings = self.manager.set_texture_winners(choices, self.config)
        except Exception as exc:
            self._show_selected()
            QMessageBox.warning(self, "Texture decision not completed", str(exc))
            return
        self._show_selected()
        self._refresh_conflict_cells()
        if warnings:
            QMessageBox.warning(
                self, "Texture preference saved with deployment warnings",
                "\n".join(warnings),
            )
        else:
            QMessageBox.information(
                self, "Texture winner applied",
                f"{len(choices)} selected texture(s) now prefer {provider.name}.",
            )

    def _reset_texture_winner(self):
        keys = [
            self._conflict_key(record)
            for record in self._selected_records_for_decision()
            if self._conflict_key(record)
            and self.manager.get_texture_winner(self._conflict_key(record))
        ]
        if not self.manager:
            return
        if not keys:
            from PyQt6.QtWidgets import QMessageBox
            QMessageBox.information(self, "No texture choices selected", "Select textures with saved choices to reset.")
            return
        from PyQt6.QtWidgets import QMessageBox
        answer = QMessageBox.question(
            self, "Reset texture winner",
            f"Remove manual choices for {len(keys)} selected texture(s) and deploy by mod priority?",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.No,
        )
        if answer != QMessageBox.StandardButton.Yes:
            return
        try:
            _count, warnings = self.manager.reset_texture_winners(keys, self.config)
        except Exception as exc:
            self._show_selected()
            QMessageBox.warning(self, "Texture decision not completed", str(exc))
            return
        self._show_selected()
        self._refresh_conflict_cells()
        if warnings:
            QMessageBox.warning(self, "Texture choice reset with deployment warnings", "\n".join(warnings))
        else:
            QMessageBox.information(self, "Texture winner reset", "Priority-based deployment is restored.")

    def _refresh_conflict_cells(self):
        for row in range(self._table.rowCount()):
            item = self._table.item(row, 0)
            if item:
                record = next(
                    (entry for entry in self._visible_records
                     if entry.path == item.data(Qt.ItemDataRole.UserRole)),
                    None,
                )
                if record:
                    self._table.item(row, 5).setText(self._conflict_table_label(record))

    def _conflict_table_label(self, record):
        providers = self._providers(record)
        key = self._conflict_key(record)
        saved = self.manager.get_texture_winner(key) if self.manager and key else None
        if saved:
            mod = self.manager.db.get(saved)
            available = (
                mod and mod.enabled and not getattr(mod, "discovered", False)
                and getattr(mod, "author", "") != "Existing Installation"
                and self.manager._texture_source(mod, key) is not None
            )
            if not available:
                return "Unresolved choice"
            return "Manual preference"
        if len(providers) < 2:
            return "—"
        return "Priority leader" if providers[0][0] == self.mod.id else "Lower priority"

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
            original = self._comparison.currentData() or ""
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
        self._cancel_tasks()
        super().closeEvent(event)

    def _cancel_tasks(self, *_):
        self._closed = True
        for worker in self._workers.values():
            worker.cancel()
        self._pool.clear()
        self._workers.clear()
        self._task_paths.clear()
        self._pending_paths.clear()
