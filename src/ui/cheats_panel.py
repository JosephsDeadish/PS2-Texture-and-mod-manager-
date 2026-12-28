"""Game-centric local PNACH and patch management workspace."""

import logging
import json
import os
import stat
import tempfile
from pathlib import Path
from zipfile import ZIP_DEFLATED, ZipFile

from PyQt6.QtCore import Qt, QThread, QTimer, pyqtSignal
from PyQt6.QtWidgets import (
    QComboBox,
    QDialog,
    QDialogButtonBox,
    QFileDialog,
    QFormLayout,
    QHeaderView,
    QHBoxLayout,
    QInputDialog,
    QLabel,
    QLineEdit,
    QMessageBox,
    QPushButton,
    QScrollArea,
    QSizePolicy,
    QSplitter,
    QTableWidget,
    QTableWidgetItem,
    QTextEdit,
    QVBoxLayout,
    QWidget,
)

from src.core.mod_manager import ModManager
from src.core.pcsx2_layout import get_deploy_path
from src.core.pnach import compare_pnach_files, extract_game_crc, parse_pnach, parse_pnach_text
from src.core.config_manager import save_config, ui_state_bucket
from src.models.mod import AppConfig, ModType
from src.ui.base_panel import BasePanel

logger = logging.getLogger(__name__)

_STRUCTURED_CHEAT_TAG = "ps2mm-structured-cheat-v1"


class PnachCheatEditor(QDialog):
    """Edit one explicitly grouped cheat; raw PNACH lines remain authoritative."""

    def __init__(self, *, name="", category="", description="", game_id="", crc="",
                 raw_text="", game_title="", parent=None):
        super().__init__(parent)
        self.setWindowTitle("Structured PNACH Cheat")
        self.setMinimumSize(680, 520)
        layout = QVBoxLayout(self)
        form = QFormLayout()
        self.name_edit = QLineEdit(name)
        self.category_edit = QLineEdit(category)
        self.description_edit = QLineEdit(description)
        self.game_edit = QLineEdit(game_id)
        self.crc_edit = QLineEdit(crc)
        self.crc_edit.setMaxLength(8)
        form.addRow("Cheat name:", self.name_edit)
        form.addRow("Category:", self.category_edit)
        form.addRow("Description:", self.description_edit)
        form.addRow("Game serial:", self.game_edit)
        form.addRow("Executable CRC:", self.crc_edit)
        layout.addLayout(form)
        layout.addWidget(QLabel("Raw PNACH code (one cheat may contain multiple patch lines):"))
        self.code_edit = QTextEdit()
        self.code_edit.setAcceptRichText(False)
        self.code_edit.setLineWrapMode(QTextEdit.LineWrapMode.NoWrap)
        self.code_edit.setPlaceholderText(
            "// Keep multi-line codes together. Unknown directives and comments are preserved."
        )
        self.code_edit.setPlainText(raw_text)
        layout.addWidget(self.code_edit, 1)
        self.warning_label = QLabel(
            "This editor represents one user-defined cheat as one managed PNACH mod. "
            "Existing files are not automatically split into logical cheats."
        )
        self.warning_label.setWordWrap(True)
        layout.addWidget(self.warning_label)
        buttons = QDialogButtonBox(
            QDialogButtonBox.StandardButton.Save | QDialogButtonBox.StandardButton.Cancel
        )
        buttons.accepted.connect(self._validate_and_accept)
        buttons.rejected.connect(self.reject)
        layout.addWidget(buttons)
        self.game_title = game_title

    def values(self):
        return {
            "name": self.name_edit.text().strip(),
            "category": self.category_edit.text().strip(),
            "description": self.description_edit.text().strip(),
            "game_id": self.game_edit.text().strip().upper(),
            "crc": self.crc_edit.text().strip().upper(),
            "raw_text": self.code_edit.toPlainText(),
        }

    def _validate_and_accept(self):
        values = self.values()
        if not values["name"]:
            QMessageBox.warning(self, "Cheat name required", "Enter a name for this cheat.")
            return
        if not len(values["crc"]) == 8 or any(
            character not in "0123456789ABCDEF" for character in values["crc"]
        ):
            QMessageBox.warning(
                self, "Executable CRC required",
                "Enter the verified eight-digit executable CRC for this cheat.",
            )
            return
        try:
            parsed = parse_pnach_text(
                values["raw_text"], game_crc=values["crc"], source="cheat editor",
            )
        except ValueError as exc:
            QMessageBox.warning(self, "Invalid PNACH", str(exc))
            return
        if not parsed.patches:
            QMessageBox.warning(
                self, "No patch lines", "A structured cheat must contain at least one valid patch= line."
            )
            return
        warnings = []
        if parsed.unsupported_lines:
            warnings.append(
                f"{len(parsed.unsupported_lines)} unrecognized line(s) will be preserved verbatim."
            )
        seen = {}
        duplicates = 0
        for patch in parsed.patches:
            if patch.dedup_key in seen:
                duplicates += 1
            seen[patch.dedup_key] = patch
        if duplicates:
            warnings.append(
                f"{duplicates} repeated processor/address write(s) detected; review for duplicate or conflicting codes."
            )
        if warnings and QMessageBox.question(
            self, "PNACH review", "\n".join(warnings) + "\n\nSave this cheat anyway?",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.No,
        ) != QMessageBox.StandardButton.Yes:
            return
        self.accept()


class _PnachScanThread(QThread):
    results_ready = pyqtSignal(object, str)

    def __init__(self, pnach_path, cheats_path, cancel_event, parent=None):
        super().__init__(parent)
        self._pnach_path = pnach_path
        self._cheats_path = cheats_path
        self._cancel_event = cancel_event

    def run(self):
        from src.core.installed_scanner import ScanCancelled, scan_cheats, scan_pnach

        found = []
        seen = set()
        errors = []
        for root, scanner in (
            (self._pnach_path, scan_pnach),
            (self._cheats_path, scan_cheats),
        ):
            if not root or self._cancel_event.is_set():
                continue
            try:
                for item in scanner(root, cancel_event=self._cancel_event, _on_error=errors.append):
                    key = str(item.path.resolve())
                    if key not in seen:
                        seen.add(key)
                        found.append(item)
            except ScanCancelled:
                break
            except Exception as exc:
                errors.append(f"{root}: {exc}")
                logger.warning("Could not scan local PNACH content in %s: %s", root, exc)
        self.results_ready.emit(found, "\n".join(errors))


class CheatsPanel(BasePanel):
    """Manage game-specific PNACH records without texture-pack controls."""

    navigate_to_author_type = pyqtSignal(str, object)

    def __init__(self, db, config: AppConfig, parent=None):
        super().__init__(
            "🔧  Cheats & Patches",
            "Inspect local PNACH files and manage compatible game codes",
            parent,
        )
        self.db = db
        self.config = config
        self.manager = ModManager(db)
        self._scan_thread = None
        self._cancel_scan = None
        self._external_items = []
        self._scan_complete = False
        self._selected_game_serial = ""
        self._selected_game_title = ""
        self._selected_game_crcs = []
        self._game_crc_map = {}
        self._game_title_map = {}
        self._managed_by_id = {}
        self._workspace_state = ui_state_bucket(config, "cheats_panel")
        self._saved_game_serial = str(self._workspace_state.get("game_serial", "") or "")
        self._persist_timer = QTimer(self)
        self._persist_timer.setSingleShot(True)
        self._persist_timer.setInterval(350)
        self._persist_timer.timeout.connect(self._persist_workspace_preferences)
        self._build()
        self.refresh()
        QTimer.singleShot(0, self._refresh_local)

    def _build(self):
        controls = QWidget()
        controls_layout = QVBoxLayout(controls)
        controls_layout.setContentsMargins(0, 0, 0, 0)
        controls_layout.setSpacing(12)
        toolbar = QHBoxLayout()
        self._game_combo = QComboBox()
        self._game_combo.setAccessibleName("Select game for cheats and patches")
        self._game_combo.addItem("All games", "")
        self._game_combo.currentIndexChanged.connect(self._on_game_filter_changed)
        toolbar.addWidget(self._game_combo)

        self._search = QLineEdit()
        self._search.setPlaceholderText("Search codes, categories, CRCs, or sources…")
        self._search.setClearButtonEnabled(True)
        self._search.textChanged.connect(self._on_filter_changed)
        toolbar.addWidget(self._search, 1)

        self._refresh_button = QPushButton("Refresh local files")
        self._refresh_button.clicked.connect(self._refresh_local)
        toolbar.addWidget(self._refresh_button)

        self._official_button = QPushButton("Browse official patches")
        self._official_button.clicked.connect(self._browse_official)
        toolbar.addWidget(self._official_button)
        controls_layout.addLayout(toolbar)

        filter_row = QHBoxLayout()
        filter_row.addWidget(QLabel("Show:"))
        self._state_filter = QComboBox()
        self._state_filter.setAccessibleName("Cheat availability and compatibility filter")
        self._state_filter.addItems([
            "Any state", "Installed", "Available", "Enabled", "Disabled",
            "Compatible", "Incompatible", "Unknown compatibility",
        ])
        self._state_filter.setToolTip(
            "Installed includes manager records and detected PCSX2 files; Available means "
            "a mod-database record marked not installed. Revision filters compare explicit CRCs."
        )
        self._state_filter.currentIndexChanged.connect(self._on_filter_changed)
        filter_row.addWidget(self._state_filter)
        self._finding_filter = QComboBox()
        self._finding_filter.setAccessibleName("Cheat conflict and warning filter")
        self._finding_filter.addItems([
            "Any findings", "Conflicts", "Warnings", "Conflicts or warnings",
            "No conflicts or warnings",
        ])
        self._finding_filter.setToolTip(
            "Conflicts use supported PNACH write comparisons. Warnings include unreadable, "
            "unsupported, or incomplete local sources; this does not prove emulator behavior."
        )
        self._finding_filter.currentIndexChanged.connect(self._on_filter_changed)
        filter_row.addWidget(self._finding_filter)
        self._revision_combo = QComboBox()
        self._revision_combo.setAccessibleName("Executable revision CRC")
        self._revision_combo.addItem("All revisions", "")
        self._revision_combo.currentIndexChanged.connect(self._on_filter_changed)
        filter_row.addWidget(self._revision_combo)
        self._count_label = QLabel("")
        filter_row.addWidget(self._count_label, 1)
        controls_layout.addLayout(filter_row)

        actions = QHBoxLayout()
        self._enable_button = QPushButton("Enable selected")
        self._enable_button.clicked.connect(lambda: self._set_selected_enabled(True))
        actions.addWidget(self._enable_button)
        self._disable_button = QPushButton("Disable selected")
        self._disable_button.clicked.connect(lambda: self._set_selected_enabled(False))
        actions.addWidget(self._disable_button)
        self._import_button = QPushButton("Import PNACH")
        self._import_button.clicked.connect(self._import_pnach)
        actions.addWidget(self._import_button)
        controls_layout.addLayout(actions)

        editor_actions = QHBoxLayout()
        self._new_cheat_button = QPushButton("New cheat")
        self._new_cheat_button.clicked.connect(self._create_cheat)
        editor_actions.addWidget(self._new_cheat_button)
        self._edit_cheat_button = QPushButton("Edit")
        self._edit_cheat_button.clicked.connect(self._edit_selected_cheat)
        editor_actions.addWidget(self._edit_cheat_button)
        self._duplicate_cheat_button = QPushButton("Duplicate")
        self._duplicate_cheat_button.clicked.connect(self._duplicate_selected_cheat)
        editor_actions.addWidget(self._duplicate_cheat_button)
        self._remove_cheat_button = QPushButton("Remove")
        self._remove_cheat_button.clicked.connect(self._remove_selected_cheats)
        editor_actions.addWidget(self._remove_cheat_button)
        self._export_cheat_button = QPushButton("Export selected")
        self._export_cheat_button.clicked.connect(self._export_selected_cheats)
        editor_actions.addWidget(self._export_cheat_button)
        self._import_structured_button = QPushButton("Import cheat(s)")
        self._import_structured_button.clicked.connect(self._import_structured_cheats)
        editor_actions.addWidget(self._import_structured_button)
        self._profiles_button = QPushButton("Profiles")
        self._profiles_button.clicked.connect(self._open_profiles)
        editor_actions.addWidget(self._profiles_button)
        editor_actions.addStretch(1)
        controls_layout.addLayout(editor_actions)

        variant_actions = QHBoxLayout()
        self._mark_exclusive_button = QPushButton("Mark selected as alternatives")
        self._mark_exclusive_button.setToolTip(
            "Create explicit mutual-exclusion relationships between the selected managed cheats."
        )
        self._mark_exclusive_button.clicked.connect(self._mark_selected_exclusive)
        variant_actions.addWidget(self._mark_exclusive_button)
        self._clear_exclusive_button = QPushButton("Clear selected alternative links")
        self._clear_exclusive_button.clicked.connect(self._clear_selected_exclusive)
        variant_actions.addWidget(self._clear_exclusive_button)
        variant_actions.addStretch(1)
        controls_layout.addLayout(variant_actions)

        controls_scroll = self._controls_scroll = QScrollArea()
        controls_scroll.setWidgetResizable(True)
        controls_scroll.setFrameShape(QScrollArea.Shape.NoFrame)
        controls_scroll.setVerticalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        controls_scroll.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Fixed)
        controls_scroll.setWidget(controls)
        controls_scroll.setFixedHeight(
            controls.sizeHint().height() + controls_scroll.horizontalScrollBar().sizeHint().height()
        )
        self._content_layout.addWidget(controls_scroll)

        splitter = QSplitter(Qt.Orientation.Horizontal)
        self._table = QTableWidget(0, 7)
        self._table.setHorizontalHeaderLabels(
            ["On", "Name", "Category", "Compatibility", "Status", "Source", "CRC"]
        )
        self._table.setSelectionBehavior(QTableWidget.SelectionBehavior.SelectRows)
        self._table.setSelectionMode(QTableWidget.SelectionMode.ExtendedSelection)
        self._table.verticalHeader().setVisible(False)
        self._table.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        header = self._table.horizontalHeader()
        header.setSectionResizeMode(QHeaderView.ResizeMode.Interactive)
        header.setSectionResizeMode(1, QHeaderView.ResizeMode.Stretch)
        for column, width in {
            0: 42, 2: 100, 3: 110, 4: 125, 5: 120, 6: 90,
        }.items():
            self._table.setColumnWidth(column, width)
        self._table.setSortingEnabled(True)
        self._table.itemChanged.connect(self._toggle_item)
        self._table.itemSelectionChanged.connect(self._show_details)
        splitter.addWidget(self._table)

        self._details = QTextEdit()
        self._details.setReadOnly(True)
        self._details.setPlaceholderText("Select a cheat or patch to inspect its details.")
        splitter.addWidget(self._details)
        splitter.setStretchFactor(0, 3)
        splitter.setStretchFactor(1, 2)
        splitter.splitterMoved.connect(self._queue_persist_workspace_preferences)
        saved_sizes = self._workspace_state.get("splitter_sizes")
        if (
            isinstance(saved_sizes, list) and len(saved_sizes) == 2
            and all(isinstance(size, int) and size >= 0 for size in saved_sizes)
        ):
            splitter.setSizes(saved_sizes)
        self._content_layout.addWidget(splitter, 1)
        self._search.setText(str(self._workspace_state.get("search", "") or ""))
        self._state_filter.setCurrentText(
            self._workspace_state.get("state_filter", "Any state")
        )
        self._finding_filter.setCurrentText(
            self._workspace_state.get("finding_filter", "Any findings")
        )
        self._restore_game_crc = str(self._workspace_state.get("revision_crc", "") or "")
        self._set_action_state()

    def set_game(self, game):
        """Select a Game Library entry while preserving its executable CRCs."""
        self._selected_game_serial = (getattr(game, "serial", "") or "").upper()
        self._selected_game_title = (
            getattr(game, "title", "") or getattr(game, "display_name", "") or ""
        )
        self._selected_game_crcs = sorted({
            str(crc).upper() for crc in getattr(game, "crcs", [])
            if len(str(crc)) == 8
        })
        if self._selected_game_serial:
            self._game_crc_map[self._selected_game_serial] = self._selected_game_crcs[:]
            if self._selected_game_title:
                self._game_title_map[self._selected_game_serial] = self._selected_game_title
        self._populate_game_selector()
        index = self._game_combo.findData(self._selected_game_serial)
        if index >= 0:
            self._game_combo.setCurrentIndex(index)
        else:
            self._game_combo.addItem(
                self._selected_game_title or self._selected_game_serial,
                self._selected_game_serial,
            )
            self._game_combo.setCurrentIndex(self._game_combo.count() - 1)
        self._populate_revision_selector()
        self._render_rows()

    def _on_game_filter_changed(self, *_):
        serial = (self._game_combo.currentData() or "").upper()
        if not serial:
            self._selected_game_serial = ""
            self._selected_game_title = ""
            self._selected_game_crcs = []
        else:
            self._selected_game_serial = serial
            self._selected_game_title = self._game_combo.currentText().split("  ·  ", 1)[0]
            self._selected_game_crcs = list(self._game_crc_map.get(serial, []))
        self._populate_revision_selector()
        self._on_filter_changed()

    def _populate_revision_selector(self):
        current = self._revision_combo.currentData() or self._restore_game_crc
        self._revision_combo.blockSignals(True)
        self._revision_combo.clear()
        self._revision_combo.addItem("All revisions", "")
        for crc in self._selected_game_crcs:
            self._revision_combo.addItem(crc, crc)
        index = self._revision_combo.findData(current)
        self._revision_combo.setCurrentIndex(max(index, 0))
        self._revision_combo.blockSignals(False)
        if index >= 0:
            self._restore_game_crc = ""

    def _populate_game_selector(self):
        current = self._game_combo.currentData()
        if not current:
            current = self._saved_game_serial
        self._game_combo.blockSignals(True)
        self._game_combo.clear()
        self._game_combo.addItem("All games", "")
        serials = {
            (mod.game_id or "").upper()
            for mod in self.db.all()
            if mod.mod_type in (ModType.PNACH, ModType.CHEAT) and mod.game_id
        }
        for mod in self.db.all():
            serial = (mod.game_id or "").upper()
            if serial:
                self._game_crc_map[serial] = sorted(
                    set(self._game_crc_map.get(serial, [])) | set(self._mod_crcs(mod))
                )
        serials.update(
            item.serial.upper()
            for item in self._external_items
            if item.serial
        )
        for item in self._external_items:
            if item.serial and item.crc:
                serial = item.serial.upper()
                self._game_crc_map[serial] = sorted(
                    set(self._game_crc_map.get(serial, [])) | {item.crc.upper()}
                )
        if self._selected_game_serial:
            serials.add(self._selected_game_serial)
        from src.core.game_registry import lookup_game_title

        for serial in sorted(serials):
            title = self._game_title_map.get(serial) or lookup_game_title(serial) or serial
            self._game_combo.addItem(f"{title}  ·  {serial}", serial)
        index = self._game_combo.findData(current)
        self._game_combo.setCurrentIndex(index if index >= 0 else 0)
        self._game_combo.blockSignals(False)
        selected = self._game_combo.currentData() or ""
        if selected:
            self._saved_game_serial = selected
            self._selected_game_serial = selected
            self._selected_game_title = self._game_combo.currentText().split("  ·  ", 1)[0]
            self._selected_game_crcs = list(self._game_crc_map.get(selected, []))

    def refresh(self):
        self._populate_game_selector()
        self._selected_game_crcs = list(
            self._game_crc_map.get(self._game_combo.currentData() or "", [])
        )
        self._populate_revision_selector()
        self._managed_by_id = {
            mod.id: mod
            for mod in self.db.all()
            if mod.mod_type in (ModType.PNACH, ModType.CHEAT)
        }
        self._render_rows()

    def _refresh_local(self):
        if self._scan_thread and self._scan_thread.isRunning():
            if self._cancel_scan:
                self._cancel_scan.set()
            self._refresh_button.setText("Stopping…")
            return
        import threading

        self._scan_complete = False
        self._render_rows()
        self._cancel_scan = threading.Event()
        self._refresh_button.setText("Cancel scan")
        self._refresh_button.setEnabled(True)
        self._scan_thread = _PnachScanThread(
            getattr(self.config, "pnach_path", ""),
            getattr(self.config, "cheats_path", ""),
            self._cancel_scan,
            self,
        )
        self._scan_thread.results_ready.connect(self._on_scan_results)
        self._scan_thread.finished.connect(self._on_scan_finished)
        self._scan_thread.start()
        self.status_message.emit("Scanning configured PCSX2 cheat and patch folders…")

    def _on_scan_results(self, items, error):
        self._external_items = items
        has_scanned_roots = bool(
            items or getattr(self.config, "pnach_path", "")
            or getattr(self.config, "cheats_path", "")
        )
        self._scan_complete = bool(
            has_scanned_roots and not error
            and not (self._cancel_scan and self._cancel_scan.is_set())
        )
        self._populate_game_selector()
        self._render_rows()
        if error:
            QMessageBox.warning(self, "Some folders could not be scanned", error)
        self.status_message.emit(f"Local scan found {len(items)} unmanaged PNACH file(s).")

    def _on_scan_finished(self):
        self._refresh_button.setText("Refresh local files")
        self._refresh_button.setEnabled(True)

    def _visible_managed(self, mod):
        selected_serial = self._game_combo.currentData() or ""
        mod_crcs = self._mod_crcs(mod)
        serial = (mod.game_id or "").upper()
        if selected_serial and serial != selected_serial:
            if serial or not set(mod_crcs).intersection(self._selected_game_crcs):
                return False
        if not self._matches_search(
            mod.name, mod.description, mod.category, mod.author, mod.source_url,
            mod.game_id, self._mod_crcs(mod), mod.path,
        ):
            return False
        if not self._matches_state(mod):
            return False
        return self._matches_findings(mod=mod)

    def _matches_search(self, *values):
        query = self._search.text().strip().casefold()
        if not query:
            return True
        return query in " ".join(
            str(value or "") for value in values
        ).casefold()

    def _compatibility_state(self, crcs):
        revision = self._revision_combo.currentData()
        selected_crcs = [revision] if revision else self._selected_game_crcs
        if not selected_crcs:
            return "unknown"
        if set(crcs).intersection(selected_crcs):
            return "compatible"
        return "incompatible" if crcs else "unknown"

    def _matches_state(self, mod):
        selected = self._state_filter.currentText()
        installed = bool(getattr(mod, "installed", True))
        managed = self._is_manager_managed(mod)
        enabled = managed and bool(mod.enabled)
        state = self._compatibility_state(self._mod_crcs(mod))
        return {
            "Any state": True,
            "Installed": installed,
            "Available": not installed,
            "Enabled": enabled,
            "Disabled": managed and not mod.enabled,
            "Compatible": state == "compatible",
            "Incompatible": state == "incompatible",
            "Unknown compatibility": state == "unknown",
        }.get(selected, True)

    def _matches_external_state(self, item):
        selected = self._state_filter.currentText()
        compatibility = self._compatibility_state(
            [item.crc.upper()] if item.crc else []
        )
        return {
            "Any state": True,
            "Installed": True,
            "Available": False,
            "Enabled": False,
            "Disabled": False,
            "Compatible": compatibility == "compatible",
            "Incompatible": compatibility == "incompatible",
            "Unknown compatibility": compatibility == "unknown",
        }.get(selected, True)

    def _finding_kinds(self, *, mod=None, external=None):
        kinds = set()
        if external is not None:
            if external.diagnostic:
                kinds.add("warning")
            return kinds

        source_paths = [
            Path(mod.path) if Path(mod.path).suffix.lower() == ".pnach" else path
            for path in [Path(mod.path), *self._mod_source_paths(mod)]
            if Path(path).suffix.lower() == ".pnach"
        ]
        if not source_paths or not self._mod_crcs(mod):
            kinds.add("warning")
        for path in source_paths[:10]:
            try:
                if path.stat().st_size > 128 * 1024:
                    kinds.add("warning")
                    continue
                parsed = parse_pnach(str(path), strict=True)
                if parsed.unsupported_lines:
                    kinds.add("warning")
            except (OSError, ValueError):
                kinds.add("warning")
        for line in self._comparison_details(mod, source_paths[0]) if source_paths else []:
            if line.startswith("• ") and ("conflict" in line.casefold() or "overlap" in line.casefold()):
                kinds.add("conflict")
            elif "unavailable" in line.casefold() or "omitted" in line.casefold():
                kinds.add("warning")
        return kinds

    def _matches_findings(self, *, mod=None, external=None):
        selected = self._finding_filter.currentText()
        if selected == "Any findings":
            return True
        kinds = self._finding_kinds(mod=mod, external=external)
        has_conflict = "conflict" in kinds
        has_warning = "warning" in kinds
        return {
            "Conflicts": has_conflict,
            "Warnings": has_warning,
            "Conflicts or warnings": has_conflict or has_warning,
            "No conflicts or warnings": not has_conflict and not has_warning,
        }.get(selected, True)

    def _on_filter_changed(self, *_):
        self._render_rows()
        self._queue_persist_workspace_preferences()

    def _queue_persist_workspace_preferences(self, *_):
        self._persist_timer.start()

    def _persist_workspace_preferences(self):
        self._workspace_state.update({
            "game_serial": self._game_combo.currentData() or "",
            "revision_crc": self._revision_combo.currentData() or "",
            "search": self._search.text(),
            "state_filter": self._state_filter.currentText(),
            "finding_filter": self._finding_filter.currentText(),
            "splitter_sizes": list(self.findChild(QSplitter).sizes())
            if self.findChild(QSplitter) else [],
        })
        try:
            save_config(self.config)
        except Exception as exc:
            logger.warning("Could not save Cheats & Patches workspace preferences: %s", exc)

    def closeEvent(self, event):
        self._persist_timer.stop()
        self._persist_workspace_preferences()
        super().closeEvent(event)

    def _render_rows(self, *_):
        selected_items = {
            self._table.item(index.row(), 0).data(Qt.ItemDataRole.UserRole)
            for index in self._table.selectionModel().selectedRows()
            if self._table.item(index.row(), 0)
        }
        self._managed_by_id = {
            mod.id: mod
            for mod in self.db.all()
            if mod.mod_type in (ModType.PNACH, ModType.CHEAT)
        }
        records = [mod for mod in self._managed_by_id.values() if self._visible_managed(mod)]
        selected_serial = self._game_combo.currentData() or ""
        external = []
        managed_paths = {
            self._path_key(path)
            for mod in self._managed_by_id.values()
            for path in [mod.path, *self._mod_source_paths(mod), *mod.deployed_files.keys()]
        }
        for item in self._external_items:
            if self._path_key(item.path) in managed_paths:
                continue
            if selected_serial and item.serial.upper() != selected_serial:
                if item.serial or not item.crc or item.crc not in self._selected_game_crcs:
                    continue
            if not self._matches_search(
                item.name, item.crc, item.serial, item.diagnostic,
                item.suggested_game, "PCSX2 folder", item.path,
            ):
                continue
            if not self._matches_external_state(item):
                continue
            if not self._matches_findings(external=item):
                continue
            external.append(item)

        self._table.blockSignals(True)
        self._table.setSortingEnabled(False)
        self._table.setRowCount(len(records) + len(external))
        for row, mod in enumerate(records):
            crcs = self._mod_crcs(mod)
            crc = ", ".join(crcs) or ""
            category = mod.category or "Uncategorized"
            read_only = not self._is_manager_managed(mod)
            cells = [
                ("", mod.enabled, mod.id),
                (mod.name, False, mod.id),
                (category, False, mod.id),
                (self._compatibility(crcs), False, mod.id),
                (
                    "Direct PCSX2 · read only" if read_only else
                    "Enabled" if mod.enabled else "Disabled",
                    False,
                    mod.id,
                ),
                (mod.author or "Unknown source", False, mod.id),
                (crc or "—", False, mod.id),
            ]
            self._set_row(row, cells, managed=not read_only)

        offset = len(records)
        for row, item in enumerate(external, offset):
            cells = [
                ("", False, str(item.path)),
                (item.name, False, str(item.path)),
                ("Uncategorized", False, str(item.path)),
                (self._compatibility([item.crc] if item.crc else []), False, str(item.path)),
                ("External · read only", False, str(item.path)),
                ("PCSX2 folder", False, str(item.path)),
                (item.crc or "—", False, str(item.path)),
            ]
            self._set_row(row, cells, managed=False)
        self._table.setSortingEnabled(True)
        self._table.blockSignals(False)
        for row in range(self._table.rowCount()):
            first = self._table.item(row, 0)
            if first and first.data(Qt.ItemDataRole.UserRole) in selected_items:
                self._table.selectRow(row)
        external_count = str(len(external)) if self._scan_complete else "unknown"
        self._count_label.setText(
            f"{len(records)} installed · {sum(bool(mod.enabled) for mod in records)} enabled"
            f" · {external_count} external (read-only)"
        )
        self._set_action_state()

    def _set_row(self, row, cells, *, managed):
        for column, (text, enabled, identity) in enumerate(cells):
            item = QTableWidgetItem(text)
            item.setToolTip(text)
            item.setFlags(item.flags() & ~Qt.ItemFlag.ItemIsEditable)
            item.setData(Qt.ItemDataRole.UserRole, identity)
            if column == 0 and managed:
                item.setFlags(item.flags() | Qt.ItemFlag.ItemIsUserCheckable)
                item.setCheckState(
                    Qt.CheckState.Checked if enabled else Qt.CheckState.Unchecked
                )
            elif column == 0 or not managed:
                item.setFlags(item.flags() & ~Qt.ItemFlag.ItemIsEditable)
            if column == 0 and not managed:
                item.setText("—")
            self._table.setItem(row, column, item)

    def _selected_ids(self):
        ids = set()
        for index in self._table.selectionModel().selectedRows():
            item = self._table.item(index.row(), 0)
            identity = item.data(Qt.ItemDataRole.UserRole) if item else ""
            if identity in self._managed_by_id and self._is_manager_managed(
                self._managed_by_id[identity]
            ):
                ids.add(identity)
        return ids

    @staticmethod
    def _path_key(path):
        try:
            return str(Path(path).resolve())
        except (OSError, RuntimeError):
            return str(Path(path).absolute())

    @staticmethod
    def _mod_source_paths(mod):
        base = Path(mod.path)
        return [
            base / relative
            for relative in mod.files
            if str(relative).lower().endswith(".pnach")
        ]

    def _mod_crcs(self, mod):
        paths = [Path(mod.path)] if Path(mod.path).suffix.lower() == ".pnach" else self._mod_source_paths(mod)
        return sorted({
            crc for crc in (extract_game_crc(str(path)) for path in paths) if crc
        })

    def _compatibility(self, crcs):
        revision = self._revision_combo.currentData()
        selected_crcs = [revision] if revision else self._selected_game_crcs
        if selected_crcs:
            if set(crcs).intersection(selected_crcs):
                return "Compatible CRC"
            return "CRC mismatch" if crcs else "Unknown"
        return "CRC identified" if crcs else "Unknown"

    def _is_manager_managed(self, mod):
        if mod.discovered:
            return False
        source = Path(mod.path)
        if source.suffix.lower() == ".pnach":
            roots = [
                getattr(self.config, "pnach_path", ""),
                getattr(self.config, "cheats_path", ""),
            ]
            for root in roots:
                if not root:
                    continue
                try:
                    if source.resolve().is_relative_to(Path(root).resolve()):
                        return False
                except (OSError, RuntimeError):
                    continue
        return True

    def _set_action_state(self):
        has_selected = bool(self._selected_ids()) if hasattr(self, "_table") else False
        self._enable_button.setEnabled(has_selected)
        self._disable_button.setEnabled(has_selected)
        selected_structured = self._selected_structured_mods()
        self._edit_cheat_button.setEnabled(len(selected_structured) == 1)
        self._duplicate_cheat_button.setEnabled(len(selected_structured) == 1)
        self._remove_cheat_button.setEnabled(bool(selected_structured))
        self._export_cheat_button.setEnabled(bool(selected_structured))
        self._mark_exclusive_button.setEnabled(len(selected_structured) >= 2)
        self._clear_exclusive_button.setEnabled(len(selected_structured) >= 2)

    def _selected_structured_mods(self):
        return [
            self._managed_by_id[mod_id]
            for mod_id in sorted(self._selected_ids())
            if _STRUCTURED_CHEAT_TAG in getattr(self._managed_by_id[mod_id], "tags", [])
        ]

    def _structured_source(self, mod):
        if (
            mod.mod_type != ModType.CHEAT
            or _STRUCTURED_CHEAT_TAG not in getattr(mod, "tags", [])
            or mod.discovered
        ):
            raise ValueError("Only manager-created structured cheats can be edited here.")
        storage = Path(getattr(self.config, "mods_storage_path", "") or "")
        if not storage.is_absolute() or not storage.exists():
            raise ValueError("Configure the managed Mod Storage folder first.")
        root = Path(mod.path)
        if root.is_symlink() or not root.is_dir():
            raise ValueError("The structured cheat storage folder is missing or unsafe.")
        resolved_root = root.resolve(strict=True)
        if not resolved_root.is_relative_to(storage.resolve(strict=True)):
            raise ValueError("The structured cheat is outside managed Mod Storage.")
        pnach_files = [
            path for path in resolved_root.rglob("*")
            if path.suffix.lower() == ".pnach" and path.is_file() and not path.is_symlink()
        ]
        if len(pnach_files) != 1:
            raise ValueError("Expected exactly one PNACH source for this structured cheat.")
        source = pnach_files[0]
        if source.stat().st_size > 1024 * 1024:
            raise ValueError("PNACH editing is limited to files up to 1 MiB.")
        return source

    @staticmethod
    def _atomic_source_write(path, content):
        info = path.lstat()
        if not stat.S_ISREG(info.st_mode):
            raise ValueError("PNACH source is not a regular file.")
        fd, temporary = tempfile.mkstemp(prefix=".ps2mm-cheat-", suffix=".tmp", dir=path.parent)
        try:
            with os.fdopen(fd, "wb") as target:
                target.write(content)
                target.flush()
                os.fsync(target.fileno())
            os.chmod(temporary, stat.S_IMODE(info.st_mode))
            os.replace(temporary, path)
            try:
                dir_fd = os.open(path.parent, os.O_RDONLY | getattr(os, "O_DIRECTORY", 0))
                try:
                    os.fsync(dir_fd)
                finally:
                    os.close(dir_fd)
            except OSError:
                pass
        finally:
            try:
                os.unlink(temporary)
            except FileNotFoundError:
                pass

    def _toggle_item(self, item):
        if item.column() != 0:
            return
        mod_id = item.data(Qt.ItemDataRole.UserRole)
        if (
            mod_id not in self._managed_by_id
            or not self._is_manager_managed(self._managed_by_id[mod_id])
        ):
            return
        self._set_states({
            mod_id: item.checkState() == Qt.CheckState.Checked
        })

    def _are_mutually_exclusive(self, first_id, second_id):
        first = self._managed_by_id.get(first_id)
        second = self._managed_by_id.get(second_id)
        return bool(
            first and second and (
                second_id in getattr(first, "mutually_exclusive_with", [])
                or first_id in getattr(second, "mutually_exclusive_with", [])
            )
        )

    def _mark_selected_exclusive(self):
        selected = self._selected_structured_mods()
        if len(selected) < 2:
            return
        previous = {
            mod.id: list(getattr(mod, "mutually_exclusive_with", []))
            for mod in selected
        }
        try:
            for index, first in enumerate(selected):
                links = set(getattr(first, "mutually_exclusive_with", []))
                for second in selected[index + 1:]:
                    links.add(second.id)
                    second_links = set(getattr(second, "mutually_exclusive_with", []))
                    second_links.add(first.id)
                    second.mutually_exclusive_with = sorted(second_links)
                first.mutually_exclusive_with = sorted(links)
            for mod in selected:
                self.db_update(mod)
        except Exception as exc:
            for mod in selected:
                mod.mutually_exclusive_with = previous[mod.id]
                try:
                    self.db_update(mod)
                except Exception:
                    pass
            QMessageBox.warning(self, "Could not save variant relationships", str(exc))
            self.refresh()
            return
        self.refresh()
        self.status_message.emit(
            f"Marked {len(selected)} selected cheats as explicitly mutually exclusive."
        )

    def _clear_selected_exclusive(self):
        selected = self._selected_structured_mods()
        if len(selected) < 2:
            return
        selected_ids = {mod.id for mod in selected}
        changed = []
        previous = {}
        for mod in self._managed_by_id.values():
            links = list(getattr(mod, "mutually_exclusive_with", []))
            filtered = [
                other_id for other_id in links
                if not (mod.id in selected_ids and other_id in selected_ids)
            ]
            if filtered != links:
                previous[mod.id] = links
                mod.mutually_exclusive_with = filtered
                changed.append(mod)
        try:
            for mod in changed:
                self.db_update(mod)
        except Exception as exc:
            for mod in changed:
                mod.mutually_exclusive_with = previous[mod.id]
                try:
                    self.db_update(mod)
                except Exception:
                    logger.exception(
                        "Could not restore alternative relationships for %s", mod.id,
                    )
            QMessageBox.warning(self, "Could not clear variant relationships", str(exc))
            self.refresh()
            return
        self.refresh()
        self.status_message.emit("Cleared explicit relationships among the selected cheats.")

    def _set_selected_enabled(self, enabled):
        self._set_states({mod_id: enabled for mod_id in self._selected_ids()})

    def _set_states(self, states):
        if not states:
            return
        requested = {
            mod_id for mod_id, enabled in states.items()
            if enabled and mod_id in self._managed_by_id
        }
        selected_conflicts = [
            (first, second)
            for index, first in enumerate(sorted(requested))
            for second in sorted(requested)[index + 1:]
            if self._are_mutually_exclusive(first, second)
        ]
        if selected_conflicts:
            names = [
                f"{self._managed_by_id[first].name} ↔ {self._managed_by_id[second].name}"
                for first, second in selected_conflicts
            ]
            QMessageBox.warning(
                self, "Choose one cheat variant",
                "These selected cheats are explicitly marked as mutually exclusive. "
                "Enable one alternative at a time:\n\n" + "\n".join(names),
            )
            self.refresh()
            return
        active_conflicts = {
            other_id
            for mod_id in requested
            for other_id, other in self._managed_by_id.items()
            if other.enabled and other_id not in states
            and self._are_mutually_exclusive(mod_id, other_id)
        }
        if active_conflicts:
            names = [
                self._managed_by_id[other_id].name
                for other_id in sorted(active_conflicts)
            ]
            answer = QMessageBox.question(
                self, "Switch mutually exclusive variant",
                "The active alternative(s) must be disabled before enabling this cheat:\n\n"
                + "\n".join(names) + "\n\nSwitch to the selected variant?",
                QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
                QMessageBox.StandardButton.No,
            )
            if answer != QMessageBox.StandardButton.Yes:
                self.refresh()
                return
            states = dict(states)
            states.update({mod_id: False for mod_id in active_conflicts})
        revision = self._revision_combo.currentData()
        incompatible = [
            self._managed_by_id[mod_id].name
            for mod_id, enabled in states.items()
            if enabled and mod_id in self._managed_by_id and revision
            and revision not in self._mod_crcs(self._managed_by_id[mod_id])
        ]
        if incompatible:
            QMessageBox.warning(
                self, "Executable revision mismatch",
                "The selected revision does not match these cheats, or their CRC is unknown:\n\n"
                + "\n".join(incompatible),
            )
            self.refresh()
            return
        try:
            _count, warnings = self.manager.set_enabled_many(states, self.config)
        except Exception as exc:
            QMessageBox.warning(self, "Could not update codes", str(exc))
            self.refresh()
            return
        self.refresh()
        if warnings:
            QMessageBox.warning(self, "Code deployment notices", "\n".join(warnings))
            self.status_message.emit(
                "Cheat state changes need review; deployment reported warnings."
            )
        else:
            self.status_message.emit("Updated selected cheat and patch states.")

    def _open_cheat_editor(self, *, mod=None, duplicate=False):
        source = None
        original_bytes = None
        crc = ""
        if mod is not None:
            try:
                source = self._structured_source(mod)
                original_bytes = source.read_bytes()
                raw_text = original_bytes.decode("utf-8", errors="strict")
                crc = extract_game_crc(str(source))
            except (OSError, UnicodeError, ValueError) as exc:
                QMessageBox.warning(self, "Cheat cannot be edited", str(exc))
                return
            name = f"{mod.name} (copy)" if duplicate else mod.name
            game_id = mod.game_id
            category = mod.category
            description = mod.description
        else:
            raw_text = "patch=1,EE,00123456,word,00000001\n"
            name = ""
            game_id = self._selected_game_serial
            category = ""
            description = ""
            crc = self._revision_combo.currentData() or (
                self._selected_game_crcs[0] if len(self._selected_game_crcs) == 1 else ""
            )
        editor = PnachCheatEditor(
            name=name,
            category=category,
            description=description,
            game_id=game_id,
            crc=crc,
            raw_text=raw_text,
            game_title=self._selected_game_title,
            parent=self,
        )
        if mod is not None and not duplicate:
            editor.crc_edit.setReadOnly(True)
        if editor.exec() != QDialog.DialogCode.Accepted:
            return
        values = editor.values()
        if mod is None or duplicate:
            self._create_managed_cheat(values)
        else:
            self._save_managed_cheat(mod, source, values, expected_source=original_bytes)

    def _create_cheat(self):
        self._open_cheat_editor()

    def _edit_selected_cheat(self):
        selected = self._selected_structured_mods()
        if len(selected) == 1:
            self._open_cheat_editor(mod=selected[0])

    def _duplicate_selected_cheat(self):
        selected = self._selected_structured_mods()
        if len(selected) == 1:
            self._open_cheat_editor(mod=selected[0], duplicate=True)

    def _create_managed_cheat(self, values):
        try:
            mod = self._install_managed_cheat(values)
        except Exception as exc:
            logger.warning("Could not create structured cheat: %s", exc)
            QMessageBox.critical(self, "Cheat creation failed", str(exc))
            return None
        self.refresh()
        self.status_message.emit(f"Created '{mod.name}' as an inactive managed cheat.")
        return mod

    def _install_managed_cheat(self, values):
        storage = getattr(self.config, "mods_storage_path", "")
        if not storage:
            raise ValueError("Configure a Mod Storage folder before creating managed cheats.")
        if not Path(storage).is_absolute() or not Path(storage).is_dir():
            raise ValueError("Managed Mod Storage must be an existing absolute folder.")
        raw_text = values["raw_text"]
        parsed = parse_pnach_text(raw_text, game_crc=values["crc"])
        if not parsed.game_title and self._selected_game_title:
            title = " ".join(self._selected_game_title.splitlines())
            raw_text = f"gametitle={title}\n{raw_text}"
        with tempfile.TemporaryDirectory(prefix="ps2mm-cheat-") as temporary:
            root = Path(temporary)
            source = root / f"{values['crc']}.pnach"
            source.write_text(raw_text, encoding="utf-8", newline="")
            mod = self.manager.install_from_folder(
                source_path=str(root),
                mod_type=ModType.CHEAT,
                dest_base=storage,
                name=values["name"],
                author="User",
                description=values["description"],
                game_id=values["game_id"],
            )
        mod.category = values["category"]
        mod.tags = list(dict.fromkeys([*mod.tags, _STRUCTURED_CHEAT_TAG]))
        # Creation is staged as disabled; user must explicitly activate it.
        mod.enabled = False
        self.db_update(mod)
        return mod

    def db_update(self, mod):
        self.db.update(mod)

    def _save_managed_cheat(self, mod, source, values, *, expected_source=None):
        try:
            parsed = parse_pnach_text(
                values["raw_text"], game_crc=extract_game_crc(str(source)),
                source=str(source),
            )
            if not parsed.patches:
                raise ValueError("A cheat must contain at least one valid patch= line.")
            if parsed.unsupported_lines:
                logger.info(
                    "Saving structured cheat %s with %d preserved unsupported lines",
                    mod.id, len(parsed.unsupported_lines),
                )
            original_bytes = source.read_bytes()
            if len(original_bytes) > 1024 * 1024:
                raise ValueError("PNACH editing is limited to files up to 1 MiB.")
            if expected_source is not None and original_bytes != expected_source:
                raise ValueError(
                    "The cheat source changed while the editor was open. "
                    "Reopen it to review the external changes; nothing was saved."
                )
            if mod.enabled and not get_deploy_path(self.config, mod.mod_type):
                raise ValueError("Configure the PCSX2 cheat folder before editing an enabled cheat.")
            old_values = (mod.name, mod.category, mod.description, mod.game_id)
            raw_text = values["raw_text"]
            if not parsed.game_title and self._selected_game_title:
                title = " ".join(self._selected_game_title.splitlines())
                raw_text = f"gametitle={title}\n{raw_text}"
            self._atomic_source_write(source, raw_text.encode("utf-8"))
            mod.name = values["name"]
            mod.category = values["category"]
            mod.description = values["description"]
            mod.game_id = values["game_id"]
            try:
                self.db_update(mod)
                if mod.enabled and get_deploy_path(self.config, mod.mod_type):
                    _count, warnings = self.manager.deploy_mod(mod.id, self.config)
                    if warnings:
                        raise RuntimeError("\n".join(warnings))
            except Exception:
                self._atomic_source_write(source, original_bytes)
                mod.name, mod.category, mod.description, mod.game_id = old_values
                self.db_update(mod)
                if mod.enabled and get_deploy_path(self.config, mod.mod_type):
                    self.manager.deploy_mod(mod.id, self.config)
                raise
        except Exception as exc:
            logger.warning("Could not update structured cheat %s: %s", mod.id, exc)
            QMessageBox.critical(
                self, "Cheat update failed",
                f"The edit was not accepted. Review the current source before retrying.\n\n{exc}",
            )
            self.refresh()
            return
        self.refresh()
        self.status_message.emit(f"Updated '{mod.name}'.")

    def _remove_selected_cheats(self):
        selected = self._selected_structured_mods()
        if not selected:
            return
        names = "\n".join(f"• {mod.name}" for mod in selected)
        if QMessageBox.question(
            self, "Remove structured cheats",
            f"Remove {len(selected)} managed cheat(s) and their deployed PNACH content?\n\n{names}",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.No,
        ) != QMessageBox.StandardButton.Yes:
            return
        failures = []
        for mod in selected:
            try:
                self._structured_source(mod)
                self.manager.remove_mod(mod.id, delete_files=True, config=self.config)
            except Exception as exc:
                failures.append(f"{mod.name}: {exc}")
        self.refresh()
        if failures:
            QMessageBox.warning(self, "Some cheats were not removed", "\n".join(failures))
        else:
            self.status_message.emit(f"Removed {len(selected)} structured cheat(s).")

    def _export_selected_cheats(self):
        selected = self._selected_structured_mods()
        if not selected:
            return
        if len(selected) == 1:
            mod = selected[0]
            path, _ = QFileDialog.getSaveFileName(
                self, "Export structured cheat", f"{mod.name}.ps2mm-cheat.json",
                "Structured cheat (*.ps2mm-cheat.json)",
            )
            if not path:
                return
            try:
                source = self._structured_source(mod)
                raw_text = source.read_text(encoding="utf-8", errors="strict")
                document = self._portable_cheat_record(
                    mod, source.name, extract_game_crc(str(source)), raw_text,
                )
                Path(path).write_text(
                    json.dumps({"format": "ps2mm-cheat", "version": 1, **document}, indent=2),
                    encoding="utf-8",
                )
            except (OSError, UnicodeError, ValueError) as exc:
                QMessageBox.warning(self, "Export failed", str(exc))
            return
        path, _ = QFileDialog.getSaveFileName(
            self, "Export cheat collection", "cheats.zip", "ZIP archives (*.zip)",
        )
        if not path:
            return
        try:
            records = []
            with ZipFile(path, "w", compression=ZIP_DEFLATED) as archive:
                for index, mod in enumerate(selected, 1):
                    source = self._structured_source(mod)
                    code_path = f"cheats/{index:03d}_{source.name}"
                    raw_text = source.read_text(encoding="utf-8", errors="strict")
                    archive.writestr(code_path, raw_text)
                    records.append(self._portable_cheat_record(
                        mod, code_path, extract_game_crc(str(source)), raw_text,
                    ))
                archive.writestr(
                    "manifest.json",
                    json.dumps({
                        "format": "ps2mm-cheat-collection",
                        "version": 1,
                        "cheats": records,
                    }, indent=2),
                )
        except (OSError, UnicodeError, ValueError) as exc:
            Path(path).unlink(missing_ok=True)
            QMessageBox.warning(self, "Export failed", str(exc))

    @staticmethod
    def _portable_cheat_record(mod, code_path, crc, raw_text):
        return {
            "name": mod.name,
            "category": mod.category,
            "description": mod.description,
            "game_id": mod.game_id,
            "crc": crc,
            "code_file": code_path,
            "raw_text": raw_text,
        }

    def _import_structured_cheats(self):
        path, _ = QFileDialog.getOpenFileName(
            self, "Import structured cheat(s)", "",
            "Cheat files (*.ps2mm-cheat.json *.ps2mm-cheats.zip *.pnach);;All files (*)",
        )
        if not path:
            return
        try:
            records = self._read_portable_cheats(Path(path))
            installed = []
            try:
                for values in records:
                    installed.append(self._install_managed_cheat(values))
            except Exception:
                for mod in reversed(installed):
                    try:
                        self.manager.remove_mod(mod.id, delete_files=True)
                    except Exception:
                        logger.exception("Could not roll back imported cheat %s", mod.id)
                raise
        except Exception as exc:
            logger.warning("Could not import structured cheats from %s: %s", path, exc)
            QMessageBox.warning(self, "Cheat import failed", str(exc))
            self.refresh()
            return
        self.refresh()
        self.status_message.emit(f"Imported {len(installed)} inactive structured cheat(s).")

    def _read_portable_cheats(self, path):
        if not path.is_file() or path.is_symlink() or path.stat().st_size > 20 * 1024 * 1024:
            raise ValueError("Choose a regular cheat file or collection smaller than 20 MiB.")
        if path.suffix.lower() == ".pnach":
            raw = path.read_text(encoding="utf-8", errors="strict")
            crc = extract_game_crc(str(path))
            if not crc and len(self._selected_game_crcs) == 1:
                crc = self._selected_game_crcs[0]
            return [self._validated_portable_record({
                "name": path.stem,
                "category": "",
                "description": "",
                "game_id": self._selected_game_serial,
                "crc": crc,
                "raw_text": raw,
            })]
        if path.name.lower().endswith(".json"):
            document = json.loads(path.read_text(encoding="utf-8"))
            if (
                not isinstance(document, dict)
                or document.get("format") != "ps2mm-cheat"
                or document.get("version") != 1
            ):
                raise ValueError("Unsupported structured cheat file format.")
            return [self._validated_portable_record(document)]
        if path.suffix.lower() != ".zip":
            raise ValueError("Choose a structured JSON cheat, exported ZIP collection, or PNACH file.")
        with ZipFile(path) as archive:
            infos = archive.infolist()
            if len(infos) > 101 or sum(info.file_size for info in infos) > 20 * 1024 * 1024:
                raise ValueError("Cheat collection exceeds the entry or expanded-size limit.")
            members = {}
            for info in infos:
                name = info.filename.replace("\\", "/")
                parts = name.split("/")
                mode = info.external_attr >> 16
                if (
                    name.startswith("/") or any(part in ("", ".", "..") for part in parts)
                    or (mode and stat.S_ISLNK(mode))
                ):
                    raise ValueError("Cheat collection contains an unsafe archive path.")
                if name in members:
                    raise ValueError("Cheat collection contains duplicate archive paths.")
                members[name] = info
            manifest_info = members.get("manifest.json")
            if not manifest_info or manifest_info.file_size > 1024 * 1024:
                raise ValueError("Cheat collection has no valid manifest.")
            manifest = json.loads(archive.read(manifest_info).decode("utf-8"))
            if (
                not isinstance(manifest, dict)
                or manifest.get("format") != "ps2mm-cheat-collection"
                or manifest.get("version") != 1
                or not isinstance(manifest.get("cheats"), list)
                or not 1 <= len(manifest["cheats"]) <= 100
            ):
                raise ValueError("Unsupported or empty cheat collection.")
            records = []
            for entry in manifest["cheats"]:
                if not isinstance(entry, dict):
                    raise ValueError("Cheat collection contains an invalid entry.")
                code_path = entry.get("code_file")
                info = members.get(code_path) if isinstance(code_path, str) else None
                if info is None or info.file_size > 1024 * 1024:
                    raise ValueError("Cheat collection references missing or oversized PNACH content.")
                record = dict(entry)
                record["raw_text"] = archive.read(info).decode("utf-8", errors="strict")
                records.append(self._validated_portable_record(record))
            return records

    @staticmethod
    def _validated_portable_record(record):
        if not isinstance(record, dict):
            raise ValueError("Invalid structured cheat record.")
        name = record.get("name")
        crc = str(record.get("crc", "")).upper()
        raw_text = record.get("raw_text")
        if not isinstance(name, str) or not name.strip() or len(name) > 160:
            raise ValueError("Cheat name is missing or too long.")
        if len(crc) != 8 or any(character not in "0123456789ABCDEF" for character in crc):
            raise ValueError("Cheat record requires an explicit eight-digit CRC.")
        if not isinstance(raw_text, str) or len(raw_text.encode("utf-8")) > 1024 * 1024:
            raise ValueError("Cheat PNACH content is missing or exceeds 1 MiB.")
        parsed = parse_pnach_text(raw_text, game_crc=crc, source="imported cheat")
        if not parsed.patches:
            raise ValueError("Cheat PNACH content has no supported patch lines.")
        return {
            "name": name.strip(),
            "category": str(record.get("category", "") or "")[:64],
            "description": str(record.get("description", "") or "")[:2000],
            "game_id": str(record.get("game_id", "") or "").upper()[:16],
            "crc": crc,
            "raw_text": raw_text,
        }

    def _show_details(self):
        rows = self._table.selectionModel().selectedRows()
        if not rows:
            self._details.clear()
            self._set_action_state()
            return
        row = rows[0].row()
        identity = self._table.item(row, 0).data(Qt.ItemDataRole.UserRole)
        mod = self._managed_by_id.get(identity)
        if mod:
            path = Path(mod.path)
            manager_managed = self._is_manager_managed(mod)
            mod_crcs = self._mod_crcs(mod)
            details = [
                mod.name,
                f"Game: {mod.game_id or 'Unknown'}",
                f"CRC: {', '.join(mod_crcs) or 'Unknown'}",
                (
                    f"Status: {'Enabled in manager' if mod.enabled else 'Disabled in manager'}"
                    if manager_managed else "Status: Direct PCSX2 content · read only"
                ),
                "Manager state does not confirm PCSX2 runtime activation.",
                f"Source: {mod.author or 'Unknown'}",
                f"Location: {mod.path}",
                f"Description: {mod.description or 'No description provided.'}",
            ]
            linked_variants = [
                self._managed_by_id[linked_id].name
                for linked_id in getattr(mod, "mutually_exclusive_with", [])
                if linked_id in self._managed_by_id
            ]
            if linked_variants:
                details.extend([
                    "Mutual-exclusion warning: this cheat is explicitly marked as an "
                    "alternative to " + ", ".join(linked_variants) + ".",
                    "Only one linked variant may be enabled at a time.",
                ])
            elif getattr(mod, "mutually_exclusive_with", []):
                details.append(
                    "Warning: one or more linked alternative cheats are not installed."
                )
            preview_path = path if path.suffix.lower() == ".pnach" else next(
                (
                    path / relative for relative in mod.files
                    if str(relative).lower().endswith(".pnach")
                ),
                None,
            )
            if preview_path:
                try:
                    if preview_path.stat().st_size > 1024 * 1024:
                        details.append(
                            "Warning: file exceeds the 1 MiB inspection limit; "
                            "only a bounded raw preview is shown."
                        )
                    else:
                        parsed = parse_pnach(str(preview_path))
                    if (
                        preview_path.stat().st_size <= 1024 * 1024
                        and parsed.unsupported_lines
                    ):
                        details.append(
                            f"Warning: {len(parsed.unsupported_lines)} unrecognized line(s) "
                            "are preserved and may not be interpreted by this manager."
                        )
                except (OSError, ValueError) as exc:
                    details.append(f"Warning: PNACH parsing failed: {exc}")
                details.extend(self._comparison_details(mod, preview_path))
            preview = self._read_preview(preview_path) if preview_path else ""
            if preview:
                details.extend(["", "Raw PNACH preview:", preview])
        else:
            item = next(
                (candidate for candidate in self._external_items
                 if str(candidate.path) == identity),
                None,
            )
            if item is None:
                self._details.clear()
                return
            details = [
                item.name,
                f"Game: {item.suggested_game or item.serial or 'Unidentified'}",
                f"Serial: {item.serial or 'Unknown'}",
                f"CRC: {item.crc or 'Unknown'}",
                "Status: External file · not manager-controlled",
                f"Location: {item.path}",
                f"Diagnostic: {item.diagnostic or 'No scan warnings.'}",
            ]
            preview = self._read_preview(item.path)
            if preview:
                details.extend(["", "Raw PNACH preview:", preview])
        self._details.setPlainText("\n".join(details))
        self._set_action_state()

    def _comparison_details(self, mod, source):
        """Bound synchronous comparisons to small files for an interactive inspector."""
        try:
            if source.stat().st_size > 128 * 1024:
                return ["Conflict comparison skipped: source exceeds 128 KiB."]
            current = parse_pnach(str(source), strict=True)
            if len(current.patches) > 200:
                return ["Conflict comparison skipped: source exceeds 200 patch lines."]
        except (OSError, ValueError) as exc:
            return [f"Conflict comparison unavailable: {exc}"]
        if not current.game_crc:
            return ["Conflict comparison unavailable: source CRC is unknown."]
        results = []
        skipped = 0
        candidates = [
            other for other in self._managed_by_id.values()
            if other.id != mod.id and mod.game_id
            and (other.game_id or "").upper() == mod.game_id.upper()
            and current.game_crc in self._mod_crcs(other)
        ]
        if len(candidates) > 10:
            skipped += len(candidates) - 10
        for other in candidates[:10]:
            paths = [Path(other.path)] if Path(other.path).suffix.lower() == ".pnach" else self._mod_source_paths(other)
            if len(paths) > 10:
                skipped += len(paths) - 10
            for path in paths[:10]:
                if extract_game_crc(str(path)) != current.game_crc:
                    continue
                try:
                    if path.stat().st_size > 128 * 1024:
                        skipped += 1
                        continue
                    parsed = parse_pnach(str(path), strict=True)
                    if len(parsed.patches) > 200:
                        skipped += 1
                        continue
                    findings = compare_pnach_files(current, parsed)
                    available = max(0, 20 - len(results))
                    skipped += max(0, len(findings) - available)
                    for finding in findings[:available]:
                        location = (
                            f" (lines {finding.line_a or '?'} / {finding.line_b or '?'})"
                            if finding.line_a or finding.line_b else ""
                        )
                        results.append(
                            f"• {other.name}: {finding.certainty} {finding.kind.replace('_', ' ')}"
                            f"{location}. {finding.message}"
                        )
                except (OSError, ValueError):
                    skipped += 1
        details = ["", "Conflict review (structural comparisons):"]
        details.extend(results or ["No supported conflicts or duplicate codes found."])
        if skipped:
            details.append(f"{skipped} comparison(s) or result(s) omitted or unavailable.")
        details.append(
            "Flag-0 writes, conditional and extended codes and runtime effects are not analyzed."
        )
        return details

    @staticmethod
    def _read_preview(path):
        if path is None:
            return ""
        try:
            with path.open("r", encoding="utf-8", errors="replace") as source:
                return source.read(64 * 1024)
        except OSError as exc:
            logger.warning("Could not read PNACH preview from %s: %s", path, exc)
            return f"Could not read PNACH preview: {exc}"

    def _browse_official(self):
        revision = self._revision_combo.currentData()
        crcs = [revision] if revision else self._selected_game_crcs[:]
        if not crcs:
            crcs = sorted({
                extract_game_crc(mod.path)
                for mod in self._managed_by_id.values()
                if extract_game_crc(mod.path)
            })
        if not crcs:
            QMessageBox.information(
                self, "No verified CRC", "Select a game with a known executable CRC first."
            )
            return
        from src.ui.browse_panel import PnachGitHubDialog

        dialog = PnachGitHubDialog(
            self.config,
            self.db,
            parent=self,
            initial_crcs=crcs,
            game_title=self._selected_game_title,
        )
        dialog.exec()
        self.refresh()

    def _open_profiles(self):
        from src.ui.widgets import ModProfilesDialog

        dialog = ModProfilesDialog(self.db, self.config, self)
        dialog.profile_applied.connect(lambda _name: self.refresh())
        dialog.exec()
        self.refresh()

    def _import_pnach(self):
        if not getattr(self.config, "mods_storage_path", ""):
            QMessageBox.warning(
                self, "Storage Not Configured",
                "Configure a Mod Storage folder in Settings before importing PNACH files.",
            )
            return
        from src.ui.import_dialog import ImportModDialog

        dialog = ImportModDialog(ModType.PNACH, self)
        if dialog.exec() != dialog.DialogCode.Accepted:
            return
        meta = dialog.meta
        try:
            mod = self.manager.install_from_folder(
                source_path=dialog.source_path,
                mod_type=ModType.PNACH,
                dest_base=self.config.mods_storage_path,
                name=meta.get("name", ""),
                author=meta.get("author", ""),
                description=meta.get("description", ""),
                game_id=meta.get("game_id", self._selected_game_serial),
                source_url=meta.get("source_url", ""),
            )
            if self.config.pnach_path:
                _count, warnings = self.manager.deploy_mod(mod.id, self.config)
            else:
                warnings = ["Configure the PCSX2 PNACH folder to deploy this import."]
            self.refresh()
            if warnings:
                QMessageBox.warning(self, "Import completed with notices", "\n".join(warnings))
        except Exception as exc:
            logger.warning("Could not import PNACH file: %s", exc)
            QMessageBox.critical(self, "Import failed", str(exc))

    def closeEvent(self, event):
        if self._cancel_scan:
            self._cancel_scan.set()
        thread = self._scan_thread
        if thread and thread.isRunning():
            thread.wait()
        super().closeEvent(event)

    def resizeEvent(self, event):
        compact = event.size().width() < 1000
        self._table.setColumnHidden(2, compact)
        self._table.setColumnHidden(5, compact)
        super().resizeEvent(event)
