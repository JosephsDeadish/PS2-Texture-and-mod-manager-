"""Game-centric local PNACH and patch management workspace."""

import logging
from pathlib import Path

from PyQt6.QtCore import Qt, QThread, QTimer, pyqtSignal
from PyQt6.QtWidgets import (
    QComboBox,
    QHBoxLayout,
    QLineEdit,
    QMessageBox,
    QPushButton,
    QSplitter,
    QTableWidget,
    QTableWidgetItem,
    QTextEdit,
    QVBoxLayout,
)

from src.core.mod_manager import ModManager
from src.core.pnach import extract_game_crc
from src.models.mod import AppConfig, ModType
from src.ui.base_panel import BasePanel

logger = logging.getLogger(__name__)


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
                for item in scanner(root, cancel_event=self._cancel_event):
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
        self._selected_game_serial = ""
        self._selected_game_title = ""
        self._selected_game_crcs = []
        self._managed_by_id = {}
        self._build()
        self.refresh()
        QTimer.singleShot(0, self._refresh_local)

    def _build(self):
        toolbar = QHBoxLayout()
        self._game_combo = QComboBox()
        self._game_combo.setAccessibleName("Select game for cheats and patches")
        self._game_combo.addItem("All games", "")
        self._game_combo.currentIndexChanged.connect(self._render_rows)
        toolbar.addWidget(self._game_combo)

        self._search = QLineEdit()
        self._search.setPlaceholderText("Search codes, categories, CRCs, or sources…")
        self._search.setClearButtonEnabled(True)
        self._search.textChanged.connect(self._render_rows)
        toolbar.addWidget(self._search, 1)

        self._refresh_button = QPushButton("Refresh local files")
        self._refresh_button.clicked.connect(self._refresh_local)
        toolbar.addWidget(self._refresh_button)

        self._official_button = QPushButton("Browse official patches")
        self._official_button.clicked.connect(self._browse_official)
        toolbar.addWidget(self._official_button)
        self._content_layout.addLayout(toolbar)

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
        self._count_label = QLabel("")
        actions.addWidget(self._count_label, 1)
        self._content_layout.addLayout(actions)

        splitter = QSplitter(Qt.Orientation.Horizontal)
        self._table = QTableWidget(0, 7)
        self._table.setHorizontalHeaderLabels(
            ["On", "Name", "Category", "Compatibility", "Status", "Source", "CRC"]
        )
        self._table.setSelectionBehavior(QTableWidget.SelectionBehavior.SelectRows)
        self._table.setSelectionMode(QTableWidget.SelectionMode.ExtendedSelection)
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
        self._content_layout.addWidget(splitter, 1)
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
        self._render_rows()

    def _populate_game_selector(self):
        current = self._game_combo.currentData()
        self._game_combo.blockSignals(True)
        self._game_combo.clear()
        self._game_combo.addItem("All games", "")
        serials = {
            (mod.game_id or "").upper()
            for mod in self.db.all()
            if mod.mod_type in (ModType.PNACH, ModType.CHEAT) and mod.game_id
        }
        if self._selected_game_serial:
            serials.add(self._selected_game_serial)
        from src.core.game_registry import lookup_game_title

        for serial in sorted(serials):
            title = lookup_game_title(serial) or serial
            self._game_combo.addItem(f"{title}  ·  {serial}", serial)
        index = self._game_combo.findData(current)
        self._game_combo.setCurrentIndex(index if index >= 0 else 0)
        self._game_combo.blockSignals(False)

    def refresh(self):
        self._populate_game_selector()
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
        self._render_rows()
        if error:
            QMessageBox.warning(self, "Some folders could not be scanned", error)
        self.status_message.emit(f"Local scan found {len(items)} unmanaged PNACH file(s).")

    def _on_scan_finished(self):
        self._refresh_button.setText("Refresh local files")
        self._refresh_button.setEnabled(True)

    def _visible_managed(self, mod):
        selected_serial = self._game_combo.currentData() or ""
        if selected_serial and (mod.game_id or "").upper() != selected_serial:
            return False
        query = self._search.text().strip().casefold()
        return not query or query in " ".join(
            (mod.name, mod.category, mod.author, mod.game_id, mod.path)
        ).casefold()

    def _render_rows(self, *_):
        self._managed_by_id = {
            mod.id: mod
            for mod in self.db.all()
            if mod.mod_type in (ModType.PNACH, ModType.CHEAT)
        }
        records = [mod for mod in self._managed_by_id.values() if self._visible_managed(mod)]
        selected_serial = self._game_combo.currentData() or ""
        query = self._search.text().strip().casefold()
        external = []
        managed_paths = {
            str(Path(mod.path).resolve())
            for mod in self._managed_by_id.values()
        }
        for item in self._external_items:
            if str(item.path.resolve()) in managed_paths:
                continue
            if selected_serial and item.serial != selected_serial:
                continue
            if query and query not in " ".join(
                (item.name, item.crc, item.serial, item.diagnostic, item.suggested_game)
            ).casefold():
                continue
            external.append(item)

        self._table.blockSignals(True)
        self._table.setSortingEnabled(False)
        self._table.setRowCount(len(records) + len(external))
        for row, mod in enumerate(records):
            crc = extract_game_crc(mod.path)
            category = mod.category or "Uncategorized"
            cells = [
                ("", mod.enabled, mod.id),
                (mod.name, False, mod.id),
                (category, False, mod.id),
                (
                    "Compatible CRC" if crc and crc in self._selected_game_crcs
                    else "CRC identified" if crc else "Unknown"
                , False, mod.id),
                ("Enabled" if mod.enabled else "Disabled", False, mod.id),
                (mod.author or "Unknown source", False, mod.id),
                (crc or "—", False, mod.id),
            ]
            self._set_row(row, cells, managed=True)

        offset = len(records)
        for row, item in enumerate(external, offset):
            cells = [
                ("", False, str(item.path)),
                (item.name, False, str(item.path)),
                ("Uncategorized", False, str(item.path)),
                (
                    "Compatible CRC" if item.crc and item.crc in self._selected_game_crcs
                    else "CRC identified" if item.crc else "Unknown"
                , False, str(item.path)),
                ("External · read only", False, str(item.path)),
                ("PCSX2 folder", False, str(item.path)),
                (item.crc or "—", False, str(item.path)),
            ]
            self._set_row(row, cells, managed=False)
        self._table.setSortingEnabled(True)
        self._table.blockSignals(False)
        self._count_label.setText(
            f"{len(records)} managed · {len(external)} external"
        )
        self._set_action_state()

    def _set_row(self, row, cells, *, managed):
        for column, (text, enabled, identity) in enumerate(cells):
            item = QTableWidgetItem(text)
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
            if identity in self._managed_by_id:
                ids.add(identity)
        return ids

    def _set_action_state(self):
        has_selected = bool(self._selected_ids()) if hasattr(self, "_table") else False
        self._enable_button.setEnabled(has_selected)
        self._disable_button.setEnabled(has_selected)

    def _toggle_item(self, item):
        if item.column() != 0:
            return
        mod_id = item.data(Qt.ItemDataRole.UserRole)
        if mod_id not in self._managed_by_id:
            return
        self._set_states({
            mod_id: item.checkState() == Qt.CheckState.Checked
        })

    def _set_selected_enabled(self, enabled):
        self._set_states({mod_id: enabled for mod_id in self._selected_ids()})

    def _set_states(self, states):
        if not states:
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
        self.status_message.emit("Updated selected cheat and patch states.")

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
            details = [
                mod.name,
                f"Game: {mod.game_id or 'Unknown'}",
                f"CRC: {extract_game_crc(mod.path) or 'Unknown'}",
                f"Status: {'Enabled in manager' if mod.enabled else 'Disabled in manager'}",
                f"Source: {mod.author or 'Unknown'}",
                f"Location: {mod.path}",
                f"Description: {mod.description or 'No description provided.'}",
            ]
            if path.is_file() and path.stat().st_size <= 1024 * 1024:
                try:
                    details.extend(["", "Raw PNACH preview:", path.read_text(
                        encoding="utf-8", errors="replace"
                    )[:64 * 1024]])
                except OSError as exc:
                    details.append(f"Could not read PNACH preview: {exc}")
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
            try:
                details.extend(["", "Raw PNACH preview:", item.path.read_text(
                    encoding="utf-8", errors="replace"
                )[:64 * 1024]])
            except OSError as exc:
                details.append(f"Could not read PNACH preview: {exc}")
        self._details.setPlainText("\n".join(details))
        self._set_action_state()

    def _browse_official(self):
        crcs = self._selected_game_crcs[:]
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
