"""Settings panel for PS2 Mod Manager."""

import logging
from dataclasses import replace
from pathlib import Path
from PyQt6.QtCore import QObject, pyqtSignal, pyqtSlot, Qt, QTimer
from PyQt6.QtWidgets import (
    QCheckBox,
    QComboBox,
    QFrame,
    QHBoxLayout,
    QLabel,
    QMessageBox,
    QPushButton,
    QScrollArea,
    QVBoxLayout,
    QWidget,
)

from src.core.app_info import APP_NAME, APP_VERSION, PATREON_URL
from src.core.config_manager import save_config
from src.core.link_checker import LinkChecker
from src.models.mod import AppConfig
from src.ui.base_panel import BasePanel
from src.ui.widgets import PathChooser
from src.ui.url_helpers import open_external_url
from src.ui.theme import THEME_KEYS, apply_theme

logger = logging.getLogger(__name__)


class _GameLibraryScanResult(QObject):
    finished = pyqtSignal(int, str, object, str)


_PATH_FIELDS = (
    ("_pcsx2_chooser", "pcsx2_path", "PCSX2 Config Dir"),
    ("_tex_chooser", "textures_path", "Textures Folder"),
    ("_pnach_chooser", "pnach_path", "PNACH Folder"),
    ("_cheats_chooser", "cheats_path", "Cheats Folder"),
    ("_covers_chooser", "cover_art_path", "Cover Art Folder"),
    ("_memcards_chooser", "memcards_path", "Memory Cards Folder"),
    ("_partial_tex_chooser", "partial_textures_path", "Partial Textures Folder"),
    ("_storage_chooser", "mods_storage_path", "Mod Storage Folder"),
    ("_game_lib_chooser", "game_library_path", "Game Library Folder"),
)


def _folder_status(path: str) -> tuple[bool, str]:
    if not path:
        return True, "Not configured — leave blank if you do not use this feature."
    try:
        if Path(path).is_dir():
            return True, "Folder found."
        if Path(path).exists():
            return False, "This is a file, not a folder."
    except (OSError, ValueError) as exc:
        logger.warning("Could not inspect settings folder %r: %s", path, exc)
        return False, "Cannot inspect this folder. Check its path and permissions."
    return False, "Folder not found. Choose an existing folder or leave this field blank."


class SettingsPanel(BasePanel):
    """Settings/preferences panel."""

    settings_saved = pyqtSignal(AppConfig)
    rerun_wizard = pyqtSignal()
    theme_changed = pyqtSignal(str)  # emits the new theme key when changed

    def __init__(self, config: AppConfig, parent=None):
        super().__init__("⚙️  Settings", f"Configure {APP_NAME}", parent=parent)
        self.config = config
        self._syncing = False
        self._game_lib_scan_generation = 0
        self._game_lib_scan_active = None
        self._validation_timer = QTimer(self)
        self._validation_timer.setSingleShot(True)
        self._validation_timer.setInterval(200)
        self._validation_timer.timeout.connect(self._update_form_state)
        self._build()

    def _build(self):
        content = self._content_layout

        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        scroll.setFrameShape(QFrame.Shape.NoFrame)
        container = QWidget()
        layout = QVBoxLayout(container)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(20)

        # ---- PCSX2 Paths ----
        layout.addWidget(_section("PCSX2 Paths"))

        self._pcsx2_chooser = PathChooser("PCSX2 Config Dir:")
        self._pcsx2_chooser.set_path(self.config.pcsx2_path)
        layout.addWidget(self._pcsx2_chooser)

        auto_btn = QPushButton("🔍 Auto-detect from PCSX2 path")
        auto_btn.clicked.connect(self._auto_detect)
        layout.addWidget(auto_btn)

        self._tex_chooser = PathChooser("Textures Folder:")
        self._tex_chooser.set_path(self.config.textures_path)
        layout.addWidget(self._tex_chooser)

        self._pnach_chooser = PathChooser("PNACH Folder:")
        self._pnach_chooser.set_path(self.config.pnach_path)
        layout.addWidget(self._pnach_chooser)

        self._cheats_chooser = PathChooser("Cheats Folder:")
        self._cheats_chooser.set_path(self.config.cheats_path)
        self._cheats_chooser.setToolTip(
            "Destination for cheat mods. It may be the same folder as PNACH patches."
        )
        layout.addWidget(self._cheats_chooser)

        self._covers_chooser = PathChooser("Cover Art Folder:")
        self._covers_chooser.set_path(self.config.cover_art_path)
        layout.addWidget(self._covers_chooser)

        self._memcards_chooser = PathChooser("Memory Cards Folder:")
        self._memcards_chooser.set_path(self.config.memcards_path)
        layout.addWidget(self._memcards_chooser)

        self._partial_tex_chooser = PathChooser("Partial Textures Folder:")
        self._partial_tex_chooser.set_path(self.config.partial_textures_path)
        layout.addWidget(self._partial_tex_chooser)

        self._storage_chooser = PathChooser("Mod Storage Folder:")
        self._storage_chooser.set_path(self.config.mods_storage_path)
        layout.addWidget(self._storage_chooser)

        layout.addWidget(_sep())

        # ---- Game Library ----
        layout.addWidget(_section("Game Library"))

        game_lib_note = QLabel(
            "Select the folder where your PS2 disc images are stored\n"
            f"(ISO, CHD, BIN, IMG, MDF …).  {APP_NAME} will scan for game\n"
            "serials so you can filter mods to only show what you own."
        )
        game_lib_note.setStyleSheet("color: #7070a0; font-size: 12px;")
        game_lib_note.setWordWrap(True)
        layout.addWidget(game_lib_note)

        self._game_lib_chooser = PathChooser("Game Library Folder:")
        self._game_lib_chooser.set_path(self.config.game_library_path)
        self._game_lib_chooser.path_changed.connect(self._on_game_lib_changed)
        layout.addWidget(self._game_lib_chooser)

        scan_row = QHBoxLayout()
        scan_btn = QPushButton("🔍 Scan Library")
        scan_btn.setToolTip("Scan the folder for disc images and detect game serials")
        scan_btn.clicked.connect(self._scan_game_library)
        self._game_lib_scan_btn = scan_btn
        scan_row.addWidget(scan_btn)
        self._game_lib_count_lbl = QLabel("")
        self._game_lib_count_lbl.setStyleSheet("color: #7070a0; font-size: 12px;")
        scan_row.addWidget(self._game_lib_count_lbl)
        scan_row.addStretch()
        layout.addLayout(scan_row)

        self._game_lib_count_lbl.setWordWrap(True)
        self._on_game_lib_changed(self.config.game_library_path)

        layout.addWidget(_sep())

        # ---- Catalogue Quality ----
        layout.addWidget(_section("Catalogue Quality"))

        catalogue_note = QLabel(
            "Validate catalogue URLs, placeholder authors, and user-imported JSON entries."
        )
        catalogue_note.setStyleSheet("color: #7070a0; font-size: 12px;")
        catalogue_note.setWordWrap(True)
        layout.addWidget(catalogue_note)

        catalogue_btn = QPushButton("🔗 Check Catalogue Links")
        catalogue_btn.setToolTip(
            "Run the static catalogue metadata checker and report malformed, deprecated, suspicious, or placeholder metadata."
        )
        catalogue_btn.clicked.connect(self._check_catalogue_links)
        layout.addWidget(catalogue_btn)

        layout.addWidget(_sep())

        # ---- Behaviour ----
        layout.addWidget(_section("Behaviour"))

        self._conflicts_check = QCheckBox("Show conflict warnings before deploying")
        self._conflicts_check.setChecked(self.config.show_conflict_warnings)
        layout.addWidget(self._conflicts_check)

        self._updates_check = QCheckBox("Check for mod updates on startup")
        self._updates_check.setChecked(self.config.check_updates_on_start)
        layout.addWidget(self._updates_check)

        install_row = QHBoxLayout()
        install_row.addWidget(QLabel("Completed downloads:"))
        self._download_install_mode = QComboBox()
        self._download_install_mode.setAccessibleName("Completed download installation mode")
        self._download_install_mode.addItem("Download only", "download_only")
        self._download_install_mode.addItem("Download and review installation", "review")
        self._download_install_mode.addItem("Download and automatically install when safe", "automatic")
        install_mode = getattr(self.config, "download_install_mode", "download_only")
        install_index = self._download_install_mode.findData(install_mode)
        self._download_install_mode.setCurrentIndex(max(0, install_index))
        install_row.addWidget(self._download_install_mode, 1)
        layout.addLayout(install_row)

        install_note = QLabel(
            "Automatic installation is off by default. It requires a verified archive, "
            "a reliable game serial, a supported unambiguous layout, and no ownership "
            "or safety conflicts. Anything uncertain remains downloaded for review; "
            "installed mods stay disabled and are never deployed automatically."
        )
        install_note.setStyleSheet("color: #7070a0; font-size: 12px;")
        install_note.setWordWrap(True)
        layout.addWidget(install_note)

        deploy_note = QLabel(
            "ℹ  Enabling or disabling imported mods updates their PCSX2 files. "
            "Existing content detected in PCSX2 stays in place and is not copied "
            "or automatically removed. Save-file mod toggles do not change "
            "live memory cards. Check action warnings for files that could not be updated."
        )
        deploy_note.setObjectName("deployment_guidance")
        deploy_note.setStyleSheet("color: #7070a0; font-size: 12px;")
        deploy_note.setWordWrap(True)
        layout.addWidget(deploy_note)

        layout.addWidget(_sep())

        # ---- Wizard ----
        layout.addWidget(_section("Setup"))

        wizard_btn = QPushButton("🧙 Re-run Setup Wizard")
        wizard_btn.clicked.connect(self._start_wizard)
        layout.addWidget(wizard_btn)

        layout.addWidget(_sep())

        # ---- Theme ----
        layout.addWidget(_section("Appearance"))

        theme_row = QHBoxLayout()
        theme_row.addWidget(QLabel("Theme:"))
        self._theme_combo = QComboBox()
        for key, display in THEME_KEYS.items():
            self._theme_combo.addItem(display, key)
        # Select currently active theme
        current_key = getattr(self.config, "theme", "dark")
        idx = self._theme_combo.findData(current_key)
        if idx >= 0:
            self._theme_combo.setCurrentIndex(idx)
        self._theme_combo.currentIndexChanged.connect(self._on_theme_changed)
        theme_row.addWidget(self._theme_combo)
        theme_row.addStretch()
        layout.addLayout(theme_row)

        theme_note = QLabel(
            "ℹ  Theme changes preview immediately. Save settings to keep them, "
            "or choose Revert Changes to restore the saved theme."
        )
        theme_note.setStyleSheet("color: #7070a0; font-size: 12px;")
        layout.addWidget(theme_note)

        layout.addWidget(_sep())

        # ---- Tooltip Mode (issue #30/31) ----
        layout.addWidget(_section("Tooltip Mode"))

        tooltip_note = QLabel(
            "Choose the style of tooltip hints shown throughout the app."
        )
        tooltip_note.setStyleSheet("color: #7070a0; font-size: 12px;")
        tooltip_note.setWordWrap(True)
        layout.addWidget(tooltip_note)

        tooltip_row = QHBoxLayout()
        tooltip_row.addWidget(QLabel("Tooltip Style:"))
        self._tooltip_combo = QComboBox()
        self._tooltip_combo.addItem("💬 Normal (helpful tips)", "normal")
        self._tooltip_combo.addItem("🤔 Dumbed Down (simplified, calls you out)", "dumbed_down")
        self._tooltip_combo.addItem("🔥 No Filter (vulgar but always helpful)", "no_filter")
        current_mode = getattr(self.config, "tooltip_mode", "normal")
        tip_idx = self._tooltip_combo.findData(current_mode)
        if tip_idx >= 0:
            self._tooltip_combo.setCurrentIndex(tip_idx)
        tooltip_row.addWidget(self._tooltip_combo)
        tooltip_row.addStretch()
        layout.addLayout(tooltip_row)

        layout.addWidget(_sep())

        # ---- Favourite Authors (issue #24) ----
        layout.addWidget(_section("Favourite Authors"))

        fav_note = QLabel(
            "Authors marked as favourites get a ❤ in mod dropdowns.\n"
            "Enter one author name per line."
        )
        fav_note.setStyleSheet("color: #7070a0; font-size: 12px;")
        fav_note.setWordWrap(True)
        layout.addWidget(fav_note)

        from PyQt6.QtWidgets import QTextEdit as _QTextEdit
        self._fav_authors_edit = _QTextEdit()
        self._fav_authors_edit.setMaximumHeight(80)
        self._fav_authors_edit.setPlaceholderText("e.g.\nCoolModder\nTextureMaster")
        fav_list = getattr(self.config, "favorite_authors", [])
        self._fav_authors_edit.setPlainText("\n".join(fav_list))
        layout.addWidget(self._fav_authors_edit)

        layout.addWidget(_sep())

        # ---- About / Patreon ----
        layout.addWidget(_section("About"))

        about_lbl = QLabel(
            f"<b>{APP_NAME}</b>  v{APP_VERSION}<br>"
            "A free mod manager for PCSX2.<br><br>"
            "Manage texture packs, PNACH patches, cover art, memory cards, and cheats "
            "all in one place.<br><br>"
            "If you enjoy this app, please consider supporting the developer with the button below."
        )
        about_lbl.setWordWrap(True)
        about_lbl.setStyleSheet("color: #9090b0; font-size: 12px; line-height: 1.6;")
        layout.addWidget(about_lbl)

        patreon_btn = QPushButton("❤  Support on Patreon")
        patreon_btn.setObjectName("patreon_btn")
        patreon_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        patreon_btn.clicked.connect(self._open_patreon)
        layout.addWidget(patreon_btn)

        layout.addStretch()
        self._path_status_labels = {}
        for chooser_attr, key, _label in _PATH_FIELDS:
            chooser = getattr(self, chooser_attr)
            status = QLabel()
            status.setWordWrap(True)
            status.setTextFormat(Qt.TextFormat.PlainText)
            status.setStyleSheet("font-size: 11px;")
            layout.insertWidget(layout.indexOf(chooser) + 1, status)
            self._path_status_labels[key] = status
            chooser.path_changed.connect(self._on_form_changed)
        for signal in (
            self._conflicts_check.toggled, self._updates_check.toggled,
            self._download_install_mode.currentIndexChanged,
            self._theme_combo.currentIndexChanged, self._tooltip_combo.currentIndexChanged,
            self._fav_authors_edit.textChanged,
        ):
            signal.connect(self._on_form_changed)
        scroll.setWidget(container)
        content.addWidget(scroll, 1)

        self._feedback_lbl = QLabel()
        self._feedback_lbl.setWordWrap(True)
        self._feedback_lbl.setTextFormat(Qt.TextFormat.PlainText)
        content.addWidget(self._feedback_lbl)
        actions = QHBoxLayout()
        self._revert_btn = QPushButton("Revert Changes")
        self._revert_btn.setToolTip("Restore saved settings, including the previewed theme")
        self._revert_btn.clicked.connect(self._revert_changes)
        actions.addWidget(self._revert_btn)
        self._save_btn = QPushButton("💾 Save Settings")
        self._save_btn.setObjectName("primary_btn")
        self._save_btn.clicked.connect(self._save)
        actions.addWidget(self._save_btn)
        content.addLayout(actions)
        self._saved_values = self._draft_values()
        self._update_form_state()

    def _draft_values(self):
        values = {
            key: getattr(self, chooser).get_path().strip()
            for chooser, key, _label in _PATH_FIELDS
        }
        install_mode_widget = getattr(self, "_download_install_mode", None)
        install_mode = (
            install_mode_widget.currentData()
            if install_mode_widget is not None else
            getattr(getattr(self, "config", None), "download_install_mode", None)
        )
        values.update(
            show_conflict_warnings=self._conflicts_check.isChecked(),
            check_updates_on_start=self._updates_check.isChecked(),
            download_install_mode=install_mode or "download_only",
            theme=self._theme_combo.currentData() or "dark",
            tooltip_mode=self._tooltip_combo.currentData() or "normal",
            favorite_authors=[
                line.strip() for line in self._fav_authors_edit.toPlainText().splitlines()
                if line.strip()
            ],
        )
        return values

    def refresh(self):
        baseline = self._saved_values["favorite_authors"]
        current = list(self.config.favorite_authors)
        if current == baseline:
            return
        draft = self._draft_values()["favorite_authors"]
        merged = [
            author for author in draft
            if author not in baseline or author in current
        ]
        merged.extend(
            author for author in current
            if author not in baseline and author not in merged
        )
        self._syncing = True
        try:
            self._saved_values["favorite_authors"] = current
            self._fav_authors_edit.setPlainText("\n".join(merged))
        finally:
            self._syncing = False
        self._update_form_state()

    def _on_form_changed(self, *_args):
        if self._syncing:
            return
        dirty = self._draft_values() != self._saved_values
        self._revert_btn.setEnabled(dirty)
        self._save_btn.setEnabled(False)
        self._feedback_lbl.setText(
            "Unsaved changes — checking folders…" if dirty else "No unsaved changes."
        )
        self._validation_timer.start()

    def _update_form_state(self):
        self._validation_timer.stop()
        values = self._draft_values()
        invalid = []
        for _chooser, key, label in _PATH_FIELDS:
            valid, message = _folder_status(values[key])
            status = self._path_status_labels[key]
            status.setText(message)
            status.setStyleSheet(
                f"font-size: 11px; color: {'#7070a0' if valid else '#e0a040'};"
            )
            if not valid:
                invalid.append(label)
        dirty = values != self._saved_values
        self._save_btn.setEnabled(dirty and not invalid)
        self._revert_btn.setEnabled(dirty)
        if invalid:
            message = "Check these folders before saving: " + ", ".join(invalid) + "."
        else:
            message = "Unsaved changes — ready to save." if dirty else "No unsaved changes."
        self._feedback_lbl.setText(message)

    def _revert_changes(self):
        self.reload_config(self.config)
        self._on_theme_changed(0)
        self._feedback_lbl.setText("Changes reverted.")

    def _start_wizard(self):
        if self._draft_values() != self._saved_values:
            choice = QMessageBox.warning(
                self,
                "Unsaved Settings",
                "Save or discard your settings changes before opening the setup wizard?",
                QMessageBox.StandardButton.Save
                | QMessageBox.StandardButton.Discard
                | QMessageBox.StandardButton.Cancel,
                QMessageBox.StandardButton.Cancel,
            )
            if choice == QMessageBox.StandardButton.Save:
                self._save()
                if self._draft_values() != self._saved_values:
                    return
            elif choice == QMessageBox.StandardButton.Discard:
                self._revert_changes()
            else:
                return
        self.rerun_wizard.emit()

    def _save(self):
        self._validation_timer.stop()
        values = self._draft_values()
        invalid_paths = [
            (label, values[key]) for _chooser, key, label in _PATH_FIELDS
            if not _folder_status(values[key])[0]
        ]

        if invalid_paths:
            logger.warning(
                "Not saving settings because these paths are invalid: %s",
                "; ".join(f"{label}={path}" for label, path in invalid_paths),
            )
            QMessageBox.warning(
                self,
                "Invalid Settings Paths",
                "Please choose existing folders before saving:\n\n"
                + "\n".join(f"• {label}: {path}" for label, path in invalid_paths),
            )
            self._update_form_state()
            return

        try:
            save_config(replace(self.config, **values))
        except Exception as exc:
            logger.warning("Could not save settings: %s", exc)
            self._update_form_state()
            self._feedback_lbl.setText("Could not save settings. Your changes are still available to retry.")
            QMessageBox.critical(self, "Error", f"Could not save settings: {exc}")
            return
        for key, value in values.items():
            setattr(self.config, key, value)
        self._saved_values = values
        self._update_form_state()
        self._feedback_lbl.setText("Settings saved ✅")
        self.settings_saved.emit(self.config)
        self.emit_status("Settings saved ✅")

    def _on_theme_changed(self, _index: int):
        """Apply the newly selected theme immediately as a live preview.

        Note: the config object is *not* updated here — the theme is only
        persisted when the user clicks "Save Settings".
        """
        from PyQt6.QtWidgets import QApplication
        theme_key = self._theme_combo.currentData() or "dark"
        app = QApplication.instance()
        if app:
            apply_theme(app, theme_key)
        self.theme_changed.emit(theme_key)

    def _on_game_lib_changed(self, path: str):
        self._game_lib_scan_generation += 1
        self._game_lib_count_lbl.setText(
            "  Folder selected — click Scan Library to count disc images."
            if path else "  No folder selected"
        )

    def _scan_game_library(self):
        path = self._game_lib_chooser.get_path()
        if not path:
            self._game_lib_count_lbl.setText("  No folder selected")
            return
        if self._game_lib_scan_active is not None:
            return
        self._game_lib_scan_generation += 1
        generation = self._game_lib_scan_generation
        self._game_lib_scan_active = (generation, path)
        self._game_lib_scan_btn.setEnabled(False)
        self._game_lib_count_lbl.setText("  Scanning disc images…")

        import threading
        from src.core.game_library import pcsx2_game_cache_path, scan_library
        cache_path = pcsx2_game_cache_path(
            getattr(getattr(self, "config", None), "pcsx2_path", "")
        )

        result = _GameLibraryScanResult()
        result.finished.connect(self._on_game_lib_scan_finished)

        def run():
            games, error = [], ""
            try:
                games = scan_library(path, strict=True, pcsx2_cache_path=cache_path)
            except Exception as exc:
                logger.warning("Could not scan game library %s: %s", path, exc)
                error = (
                    "missing_folder" if isinstance(exc, FileNotFoundError)
                    else str(exc) or type(exc).__name__
                )
            result.finished.emit(generation, path, games, error)
            result.deleteLater()

        try:
            threading.Thread(target=run, daemon=True).start()
        except RuntimeError as exc:
            logger.warning("Could not start game library scan: %s", exc)
            self._game_lib_scan_active = None
            self._game_lib_scan_btn.setEnabled(True)
            result.deleteLater()
            self._game_lib_count_lbl.setText("  Could not scan that folder")

    @pyqtSlot(int, str, object, str)
    def _on_game_lib_scan_finished(self, generation, path, games, error):
        if self._game_lib_scan_active != (generation, path):
            return
        self._game_lib_scan_active = None
        self._game_lib_scan_btn.setEnabled(True)
        if (
            generation != self._game_lib_scan_generation
            or path != self._game_lib_chooser.get_path()
        ):
            return
        if error:
            self._game_lib_count_lbl.setText(
                "  Folder not found" if error == "missing_folder"
                else "  Could not scan that folder"
            )
            return
        identified = sum(1 for g in games if g.serial)
        if games:
            self._game_lib_count_lbl.setText(
                f"  {len(games)} disc image(s)  —  {identified} with detected serial"
            )
        else:
            self._game_lib_count_lbl.setText("  No disc images found in that folder")

    def _check_catalogue_links(self):
        try:
            report = LinkChecker().check_all_catalogues()
        except Exception as exc:
            logger.warning("Could not check catalogue links: %s", exc)
            QMessageBox.critical(
                self,
                "Catalogue Link Check Failed",
                f"Could not check catalogue links:\n{exc}",
            )
            return

        total = int(report.get("total_issues", 0) or 0)
        summary = report.get("summary", "Catalogue link check completed.")
        if total == 0:
            QMessageBox.information(self, "Catalogue Link Check", summary)
            return

        lines = [summary, ""]
        issue_counts = report.get("issue_count_by_type", {}) or {}
        if issue_counts:
            breakdown = ", ".join(
                f"{issue_type}×{count}"
                for issue_type, count in sorted(issue_counts.items())
            )
            lines.append(f"Breakdown: {breakdown}")
            lines.append("")
        shown = 0
        for source_file, issues in report.get("issues_by_file", {}).items():
            if not issues:
                continue
            lines.append(f"{source_file}:")
            for issue in issues:
                idx = issue.get("entry_index", -1)
                field = issue.get("field", "(field)")
                issue_type = issue.get("issue_type", "issue")
                url = issue.get("url", "")
                detail = issue.get("detail", "")
                line = f"  • [{idx}] {field}: {issue_type}"
                if url:
                    line += f" — {url}"
                if detail:
                    line += f" ({detail})"
                lines.append(line)
                shown += 1
                if shown >= 10:
                    break
            if shown >= 10:
                break
        if total > shown:
            lines.append(f"... and {total - shown} more issue(s).")

        QMessageBox.warning(self, "Catalogue Link Check", "\n".join(lines))

    def _auto_detect(self):
        from src.core.config_manager import detect_pcsx2_paths
        path = self._pcsx2_chooser.get_path()
        if not path:
            QMessageBox.warning(self, "No Path", "Please set the PCSX2 config directory first.")
            return
        selected = Path(path).expanduser()
        executable = selected.is_file() and selected.name.casefold().startswith("pcsx2")
        if not selected.is_dir() and not executable:
            logger.warning("PCSX2 config directory not found: %s", path)
            QMessageBox.warning(
                self,
                "PCSX2 Path Not Found",
                "Could not auto-detect PCSX2 subfolders because the selected "
                f"folder does not exist or is not a PCSX2 executable:\n{path}",
            )
            return
        try:
            paths = detect_pcsx2_paths(path)
        except Exception as exc:
            logger.warning("Could not auto-detect PCSX2 paths for %s: %s", path, exc)
            QMessageBox.warning(
                self,
                "Auto-detect Failed",
                "Could not auto-detect PCSX2 subfolders from:\n"
                f"{path}\n\n{exc}",
            )
            return
        if not any(
            isinstance(paths.get(key), str)
            and paths[key]
            and Path(paths[key]).exists()
            for key in ("textures_path", "pnach_path", "cover_art_path", "memcards_path")
        ):
            logger.warning(
                "Could not recognize any PCSX2 subfolders under %s; using canonical defaults",
                path,
            )
            QMessageBox.warning(
                self,
                "PCSX2 Folders Not Found",
                "I couldn't find any PCSX2 subfolders in the selected directory.\n\n"
                "The fields were filled with the expected locations, but you may "
                "need to choose the actual PCSX2 config folder or create the "
                "folders first.",
            )
        self._tex_chooser.set_path(paths.get("textures_path", ""))
        self._pnach_chooser.set_path(paths.get("pnach_path", ""))
        self._cheats_chooser.set_path(paths.get("cheats_path", ""))
        self._covers_chooser.set_path(paths.get("cover_art_path", ""))
        self._memcards_chooser.set_path(paths.get("memcards_path", ""))
        self._partial_tex_chooser.set_path(paths.get("partial_textures_path", ""))

    def _open_patreon(self):
        open_external_url(
            PATREON_URL,
            parent=self,
            context="Patreon page",
            title="Patreon Link Unavailable",
            failure_message=(
                "Could not open the Patreon page. Please copy the URL into your browser."
            ),
        )

    def reload_config(self, config: AppConfig):
        """Update displayed values when config changes."""
        self._syncing = True
        try:
            self.config = config
            for chooser, key, _label in _PATH_FIELDS:
                getattr(self, chooser).set_path(getattr(config, key))
            self._on_game_lib_changed(config.game_library_path)
            self._conflicts_check.setChecked(config.show_conflict_warnings)
            self._updates_check.setChecked(config.check_updates_on_start)
            if hasattr(self, "_download_install_mode"):
                install_idx = self._download_install_mode.findData(
                    getattr(config, "download_install_mode", "download_only")
                )
                if install_idx >= 0:
                    self._download_install_mode.setCurrentIndex(install_idx)
            idx = self._theme_combo.findData(getattr(config, "theme", "dark"))
            if idx >= 0:
                self._theme_combo.blockSignals(True)
                self._theme_combo.setCurrentIndex(idx)
                self._theme_combo.blockSignals(False)
            tip_idx = self._tooltip_combo.findData(getattr(config, "tooltip_mode", "normal"))
            if tip_idx >= 0:
                self._tooltip_combo.setCurrentIndex(tip_idx)
            self._fav_authors_edit.setPlainText("\n".join(config.favorite_authors))
            self._saved_values = self._draft_values()
        finally:
            self._syncing = False
        self._update_form_state()


def _section(title: str) -> QLabel:
    lbl = QLabel(title)
    lbl.setStyleSheet("font-size: 15px; font-weight: bold; color: #b0b0d0;")
    return lbl


def _sep() -> QFrame:
    f = QFrame()
    f.setFrameShape(QFrame.Shape.HLine)
    return f
