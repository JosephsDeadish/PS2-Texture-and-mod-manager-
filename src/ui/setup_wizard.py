"""Initial Setup Wizard for PS2 Mod Manager."""

import os
import logging
from dataclasses import replace
from pathlib import Path

from PyQt6.QtCore import QObject, Qt, pyqtSignal, pyqtSlot
from PyQt6.QtGui import QPixmap
from PyQt6.QtWidgets import (
    QDialog,
    QDialogButtonBox,
    QFileDialog,
    QFrame,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QPushButton,
    QScrollArea,
    QStackedWidget,
    QVBoxLayout,
    QWidget,
    QCheckBox,
    QMessageBox,
)

from src.core.app_info import APP_NAME
from src.models.mod import AppConfig
from src.core.config_manager import detect_pcsx2_paths, save_config
from src.ui.widgets import PathChooser

logger = logging.getLogger(__name__)

_SETUP_FIELDS = (
    "pcsx2_path", "pcsx2_discovery_cache", "textures_path", "pnach_path", "cover_art_path",
    "memcards_path", "cheats_path", "partial_textures_path",
    "mods_storage_path", "game_library_path",
)


class _SetupLibraryScanResult(QObject):
    finished = pyqtSignal(int, str, object, str)


class SetupWizard(QDialog):
    """
    Multi-page setup wizard shown on first launch.
    Guides the user through selecting PCSX2 paths.
    """

    setup_complete = pyqtSignal(AppConfig)

    _PAGES = ["Welcome", "PCSX2 Location", "Advanced Paths", "Mod Storage", "Game Library", "Done"]

    def __init__(self, config: AppConfig, parent=None):
        # Use Qt.WindowType.Window so the wizard shows in the taskbar (issue #1)
        super().__init__(parent, Qt.WindowType.Window)
        self._original_config = config
        self.config = replace(config)
        self.setWindowTitle(f"{APP_NAME} — Setup")
        screen_getter = getattr(self, "screen", None)
        screen = screen_getter() if callable(screen_getter) else None
        available = screen.availableGeometry() if screen else None
        minimum_width = min(280, available.width()) if available else 280
        minimum_height = min(220, available.height()) if available else 220
        self.setMinimumSize(minimum_width, minimum_height)
        self.setModal(True)
        self._page_index = 0
        self._game_lib_scan_generation = 0
        self._game_lib_scan_active = None
        self._game_lib_scan_pending = None
        self._setup_summary_lines = None
        self._pcsx2_extra_paths = {}
        self._pcsx2_game_paths = []
        self._pcsx2_game_settings = []
        self._pcsx2_game_settings_truncated = False
        self._pcsx2_config_path = ""
        self._pcsx2_detected_paths = {}
        self._pcsx2_detected_game_library = ""
        self._pcsx2_using_cached_discovery = False
        self._build_ui()

    # ------------------------------------------------------------------
    # UI Construction
    # ------------------------------------------------------------------

    def _build_ui(self):
        screen_getter = getattr(self, "screen", None)
        screen = screen_getter() if callable(screen_getter) else None
        available = screen.availableGeometry() if screen else None
        width = (
            max(min(280, available.width()), min(680, available.width() - 32))
            if available else 680
        )
        height = (
            max(min(220, available.height()), min(520, available.height() - 64))
            if available else 520
        )
        self.resize(width, height)
        root = QVBoxLayout(self)
        root.setContentsMargins(0, 0, 0, 0)
        root.setSpacing(0)

        # ---- Title bar ----
        title_bar = QFrame()
        title_bar.setStyleSheet(
            "background: qlineargradient(x1:0,y1:0,x2:1,y2:0,"
            "stop:0 #0f3460, stop:1 #e94560);"
            "min-height: 80px; max-height: 80px;"
        )
        tb_layout = QVBoxLayout(title_bar)
        tb_layout.setContentsMargins(28, 12, 28, 12)

        title_lbl = QLabel(f"⚙️  {APP_NAME} Setup")
        title_lbl.setStyleSheet("font-size: 22px; font-weight: bold; color: #ffffff;")
        tb_layout.addWidget(title_lbl)

        self._step_lbl = QLabel(self._step_text())
        self._step_lbl.setStyleSheet("color: #c0c0e0; font-size: 12px;")
        tb_layout.addWidget(self._step_lbl)

        root.addWidget(title_bar)

        # ---- Page stack ----
        self._stack = QStackedWidget()
        for page in (
            self._page_welcome(), self._page_pcsx2(), self._page_advanced(),
            self._page_storage(), self._page_game_library(), self._page_done(),
        ):
            scroll = QScrollArea()
            scroll.setWidgetResizable(True)
            scroll.setFrameShape(QFrame.Shape.NoFrame)
            scroll.setAccessibleName("Setup page content")
            scroll.setWidget(page)
            self._stack.addWidget(scroll)
        root.addWidget(self._stack, 1)

        # ---- Navigation ----
        nav_frame = QFrame()
        nav_frame.setStyleSheet("background: #16213e; border-top: 1px solid #0f3460;")
        nav_layout = QHBoxLayout(nav_frame)
        nav_layout.setContentsMargins(20, 12, 20, 12)

        self._back_btn = QPushButton("← Back")
        self._back_btn.setEnabled(False)
        self._back_btn.clicked.connect(self._go_back)
        nav_layout.addWidget(self._back_btn)
        nav_layout.addStretch()

        self._skip_btn = QPushButton("Skip Setup")
        self._skip_btn.setStyleSheet("color: #7070a0;")
        self._skip_btn.clicked.connect(self._skip)
        nav_layout.addWidget(self._skip_btn)

        self._next_btn = QPushButton("Next →")
        self._next_btn.setObjectName("primary_btn")
        self._next_btn.clicked.connect(self._go_next)
        nav_layout.addWidget(self._next_btn)

        root.addWidget(nav_frame)

    # ------------------------------------------------------------------
    # Pages
    # ------------------------------------------------------------------

    def _page_welcome(self) -> QWidget:
        w = QWidget()
        layout = QVBoxLayout(w)
        layout.setContentsMargins(40, 30, 40, 20)
        layout.setSpacing(14)

        layout.addStretch()
        hero = QLabel("🎮")
        hero.setStyleSheet("font-size: 72px;")
        hero.setAlignment(Qt.AlignmentFlag.AlignCenter)
        layout.addWidget(hero)

        title = QLabel(f"Welcome to {APP_NAME}")
        title.setStyleSheet("font-size: 24px; font-weight: bold; color: #ffffff;")
        title.setAlignment(Qt.AlignmentFlag.AlignCenter)
        layout.addWidget(title)

        desc = QLabel(
            f"This wizard will help you configure {APP_NAME} by locating your\n"
            "PCSX2 installation and setting up mod folders.\n\n"
            "You can re-run this wizard at any time from Settings."
        )
        desc.setStyleSheet("color: #9090b0; font-size: 14px;")
        desc.setAlignment(Qt.AlignmentFlag.AlignCenter)
        desc.setWordWrap(True)
        layout.addWidget(desc)
        layout.addStretch()

        return w

    def _page_pcsx2(self) -> QWidget:
        w = QWidget()
        layout = QVBoxLayout(w)
        layout.setContentsMargins(40, 30, 40, 20)
        layout.setSpacing(14)

        layout.addWidget(_h("PCSX2 Installation"))
        layout.addWidget(_p(
            "Select a PCSX2 installation or config directory, or browse for its executable. "
            "Settings are inspected without changing PCSX2 files.\n"
            f"{APP_NAME} will automatically detect sub-folders "
            "(textures, covers, memory cards, etc.)."
        ))

        self._pcsx2_chooser = PathChooser("PCSX2 Config Dir:", "e.g. ~/snap/pcsx2/current/.config/PCSX2")
        self._pcsx2_chooser.set_path(self.config.pcsx2_path)
        self._pcsx2_chooser.path_browsed.connect(self._on_pcsx2_path_changed)
        layout.addWidget(self._pcsx2_chooser)

        auto_btn = QPushButton("🔍 Auto-detect PCSX2")
        auto_btn.clicked.connect(self._auto_detect)
        layout.addWidget(auto_btn)

        executable_btn = QPushButton("Browse for PCSX2 executable…")
        executable_btn.clicked.connect(self._browse_pcsx2_executable)
        layout.addWidget(executable_btn)

        self._pcsx2_status = QLabel("")
        self._pcsx2_status.setWordWrap(True)
        layout.addWidget(self._pcsx2_status)

        self._pcsx2_preview = QLabel(
            "Detected PCSX2 folder paths will appear here. You can review and "
            "correct each destination on the Advanced Paths page."
        )
        self._pcsx2_preview.setObjectName("pcsx2_path_preview")
        self._pcsx2_preview.setWordWrap(True)
        self._pcsx2_preview.setTextFormat(Qt.TextFormat.PlainText)
        layout.addWidget(self._pcsx2_preview)

        layout.addStretch()
        return w

    def _page_advanced(self) -> QWidget:
        w = QWidget()
        layout = QVBoxLayout(w)
        layout.setContentsMargins(40, 24, 40, 20)
        layout.setSpacing(10)

        layout.addWidget(_h("PCSX2 Folder Paths"))
        layout.addWidget(_p(
            "These paths are auto-filled if you selected a PCSX2 directory.\n"
            "You can adjust them individually here. Scroll down to see every folder."
        ))

        self._tex_chooser = PathChooser("Textures:", "textures folder")
        self._tex_chooser.set_path(self.config.textures_path)
        layout.addWidget(self._tex_chooser)

        self._pnach_chooser = PathChooser("PNACH/Patches:", "cheats/patches folder")
        self._pnach_chooser.set_path(self.config.pnach_path)
        layout.addWidget(self._pnach_chooser)

        self._covers_chooser = PathChooser("Cover Art:", "covers folder")
        self._covers_chooser.set_path(self.config.cover_art_path)
        layout.addWidget(self._covers_chooser)

        self._memcards_chooser = PathChooser("Memory Cards:", "memcards folder")
        self._memcards_chooser.set_path(self.config.memcards_path)
        layout.addWidget(self._memcards_chooser)

        self._cheats_chooser = PathChooser("Cheats/WS:", "cheats_ws folder")
        self._cheats_chooser.set_path(self.config.cheats_path)
        layout.addWidget(self._cheats_chooser)

        for chooser in (
            self._tex_chooser, self._pnach_chooser, self._covers_chooser,
            self._memcards_chooser, self._cheats_chooser,
        ):
            chooser.path_changed.connect(self._update_pcsx2_preview)

        layout.addStretch()
        return w

    def _page_storage(self) -> QWidget:
        w = QWidget()
        layout = QVBoxLayout(w)
        layout.setContentsMargins(40, 30, 40, 20)
        layout.setSpacing(14)

        layout.addWidget(_h("Download Library & Staging Location"))
        layout.addWidget(_p(
            f"Choose a folder where {APP_NAME} will download and stage your files\n"
            "(texture packs, PNACH codes, cover art, and other content)\n"
            "before deploying them to PCSX2.\n\n"
            "When you enable a mod it is copied from this staging folder into PCSX2.\n"
            "When you disable it, it is removed from PCSX2 (but kept here for re-use).\n"
            "Think of this as your download library — not the PCSX2 game folder itself."
        ))

        from src.core.config_manager import get_data_dir
        default_storage = str(get_data_dir() / "mods")

        self._storage_chooser = PathChooser("Download Library Folder:", default_storage)
        self._storage_chooser.set_path(self.config.mods_storage_path or default_storage)
        layout.addWidget(self._storage_chooser)

        note = QLabel(
            "ℹ  Downloaded files are stored here and deployed automatically.\n"
            "Toggling a mod ON copies it to PCSX2; toggling OFF removes it."
        )
        note.setStyleSheet("color: #7070a0; font-size: 12px;")
        note.setWordWrap(True)
        layout.addWidget(note)

        # ── Automatic folder creation ──
        sep = QFrame()
        sep.setFrameShape(QFrame.Shape.HLine)
        layout.addWidget(sep)

        layout.addWidget(_h("Automatic Folder Creation"))
        layout.addWidget(_p(
            f"Let {APP_NAME} create any missing PCSX2 sub-folders\n"
            "(textures/, covers/, cheats/, memcards/, etc.) when you finish setup."
        ))

        self._auto_create_dirs_check = QCheckBox(
            "Create missing PCSX2 folders automatically"
        )
        self._auto_create_dirs_check.setChecked(False)
        layout.addWidget(self._auto_create_dirs_check)

        layout.addStretch()
        return w

    def _page_game_library(self) -> QWidget:
        w = QWidget()
        layout = QVBoxLayout(w)
        layout.setContentsMargins(40, 24, 40, 20)
        layout.setSpacing(12)

        layout.addWidget(_h("Game Library  (optional)"))
        layout.addWidget(_p(
            f"Point {APP_NAME} to the folder where your PS2 disc images are stored\n"
            "(ISO, CHD, BIN, IMG …).  The app will scan for game serials so you can\n"
            "filter your mods to show only what's compatible with games you own.\n\n"
            "You can skip this step and configure the folder later in Settings. "
            "Scanning runs in the background; you can continue without waiting."
        ))

        self._game_lib_chooser = PathChooser("Game Library:", "folder containing .iso / .chd files")
        self._game_lib_chooser.set_path(self.config.game_library_path)
        self._game_lib_chooser.path_changed.connect(self._on_game_lib_changed)
        layout.addWidget(self._game_lib_chooser)

        # Preview area
        preview_row = QHBoxLayout()
        scan_btn = QPushButton("🔍 Scan Now")
        scan_btn.clicked.connect(self._scan_game_library)
        self._game_lib_scan_btn = scan_btn
        preview_row.addWidget(scan_btn)
        self._game_lib_count_lbl = QLabel("")
        self._game_lib_count_lbl.setStyleSheet("color: #7070a0; font-size: 12px;")
        self._game_lib_count_lbl.setWordWrap(True)
        self._game_lib_count_lbl.setTextFormat(Qt.TextFormat.PlainText)
        preview_row.addWidget(self._game_lib_count_lbl)
        preview_row.addStretch()
        layout.addLayout(preview_row)

        self._game_lib_scroll = QScrollArea()
        self._game_lib_scroll.setWidgetResizable(True)
        self._game_lib_scroll.setMaximumHeight(180)
        self._game_lib_scroll.setFrameShape(QFrame.Shape.StyledPanel)
        self._game_lib_list_widget = QWidget()
        self._game_lib_list_layout = QVBoxLayout(self._game_lib_list_widget)
        self._game_lib_list_layout.setContentsMargins(4, 4, 4, 4)
        self._game_lib_list_layout.setSpacing(2)
        self._game_lib_list_layout.addStretch()
        self._game_lib_scroll.setWidget(self._game_lib_list_widget)
        layout.addWidget(self._game_lib_scroll)

        layout.addStretch()
        return w

    def _on_game_lib_changed(self, path: str):
        self._game_lib_scan_generation += 1
        self._clear_game_lib_preview()
        if path:
            self._game_lib_scan_pending = (
                self._game_lib_scan_generation, path
            )
            self._game_lib_count_lbl.setText("  Waiting for the previous scan to finish…")
            self._update_setup_game_library_summary("🎮 Game Library: scan in progress…")
            self._start_game_lib_scan()
        else:
            self._game_lib_scan_pending = None
            self._game_lib_count_lbl.setText("  No folder selected")
            self._update_setup_game_library_summary("🎮 Game Library: not configured")

    def _scan_game_library(self):
        path = self._game_lib_chooser.get_path()
        if not path:
            self._on_game_lib_changed("")
            return
        if self._game_lib_scan_active and self._game_lib_scan_active[1] == path:
            return
        if self._game_lib_scan_pending and self._game_lib_scan_pending[1] == path:
            return
        self._game_lib_scan_generation += 1
        self._game_lib_scan_pending = (self._game_lib_scan_generation, path)
        self._start_game_lib_scan()

    def _start_game_lib_scan(self):
        if self._game_lib_scan_active is not None or self._game_lib_scan_pending is None:
            return
        import threading
        from src.core.game_library import pcsx2_game_cache_path, scan_library

        generation, path = self._game_lib_scan_pending
        pcsx2_chooser = getattr(self, "_pcsx2_chooser", None)
        pcsx2_root = (
            pcsx2_chooser.get_path() if pcsx2_chooser is not None else
            getattr(getattr(self, "config", None), "pcsx2_path", "")
        )
        cache_path = pcsx2_game_cache_path(pcsx2_root)
        self._game_lib_scan_pending = None
        self._game_lib_scan_active = (generation, path)
        self._game_lib_scan_btn.setEnabled(False)
        self._game_lib_count_lbl.setText("  Scanning disc images in the background…")
        result = _SetupLibraryScanResult()
        result.finished.connect(self._on_game_lib_scan_finished)

        def run():
            games, error = [], ""
            try:
                games = scan_library(path, strict=True, pcsx2_cache_path=cache_path)
            except Exception as exc:
                logger.warning("Could not scan game library during setup: %s", exc)
                error = "missing_folder" if isinstance(exc, FileNotFoundError) else (
                    str(exc) or type(exc).__name__
                )
            result.finished.emit(generation, path, games, error)
            result.deleteLater()

        try:
            threading.Thread(target=run, daemon=True).start()
        except RuntimeError as exc:
            logger.warning("Could not start setup game library scan: %s", exc)
            self._game_lib_scan_active = None
            self._game_lib_count_lbl.setText("  Could not scan that folder")
            self._game_lib_scan_btn.setEnabled(True)
            result.deleteLater()
            self._update_setup_game_library_summary("⚠️  Could not scan game library.")

    @pyqtSlot(int, str, object, str)
    def _on_game_lib_scan_finished(self, generation, path, games, error):
        if self._game_lib_scan_active != (generation, path):
            return
        self._game_lib_scan_active = None
        self._game_lib_scan_btn.setEnabled(True)
        if (
            generation == self._game_lib_scan_generation
            and path == self._game_lib_chooser.get_path()
        ):
            status = self._show_game_lib_scan_result(games, error)
            self._update_setup_game_library_summary(status)
        pending = self._game_lib_scan_pending
        if pending and pending[1] == self._game_lib_chooser.get_path():
            self._start_game_lib_scan()

    def _clear_game_lib_preview(self):
        while self._game_lib_list_layout.count() > 1:
            item = self._game_lib_list_layout.takeAt(0)
            if item.widget():
                item.widget().deleteLater()

    def _show_game_lib_scan_result(self, games, error):
        self._clear_game_lib_preview()
        if error:
            status = (
                "⚠️  Could not scan game library: folder not found."
                if error == "missing_folder"
                else f"⚠️  Could not scan game library: {error}"
            )
            self._game_lib_count_lbl.setText(
                "  Folder not found" if error == "missing_folder"
                else "  Could not scan that folder"
            )
        elif games:
            status = f"🎮 Game Library: {len(games)} disc image(s) found"
            self._game_lib_count_lbl.setText(f"  {len(games)} disc image(s) found")
            for game in games[:50]:
                label = QLabel(f"  {'✅' if game.serial else '❓'}  {game.display_name}")
                label.setStyleSheet("font-size: 11px; color: #9090b0;")
                self._game_lib_list_layout.insertWidget(
                    self._game_lib_list_layout.count() - 1, label
                )
            if len(games) > 50:
                more = QLabel(f"  … and {len(games) - 50} more")
                more.setStyleSheet("font-size: 11px; color: #606080;")
                self._game_lib_list_layout.insertWidget(
                    self._game_lib_list_layout.count() - 1, more
                )
        else:
            status = "🎮 Game Library: no disc images found"
            self._game_lib_count_lbl.setText("  No disc images found in that folder")
        return status

    def _update_setup_game_library_summary(self, status):
        lines = getattr(self, "_setup_summary_lines", None)
        if not lines:
            return
        for index, line in enumerate(lines):
            if line.startswith("🎮 Game Library:") or line.startswith("⚠️  Could not scan game library"):
                lines[index] = status
                self._done_summary.setText("\n".join(lines))
                return

    def _page_done(self) -> QWidget:
        w = QWidget()
        layout = QVBoxLayout(w)
        layout.setContentsMargins(40, 30, 40, 20)
        layout.setSpacing(14)

        layout.addStretch()
        hero = QLabel("✅")
        hero.setStyleSheet("font-size: 72px;")
        hero.setAlignment(Qt.AlignmentFlag.AlignCenter)
        layout.addWidget(hero)

        title = QLabel("Setup Complete!")
        title.setStyleSheet("font-size: 24px; font-weight: bold; color: #ffffff;")
        title.setAlignment(Qt.AlignmentFlag.AlignCenter)
        layout.addWidget(title)

        self._done_summary = QLabel(
            f"{APP_NAME} is ready to use.\n"
            "You can change these settings at any time from the Settings panel."
        )
        self._done_summary.setStyleSheet("color: #9090b0; font-size: 14px;")
        self._done_summary.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self._done_summary.setWordWrap(True)
        layout.addWidget(self._done_summary)
        layout.addStretch()

        return w

    # ------------------------------------------------------------------
    # Navigation
    # ------------------------------------------------------------------

    def _step_text(self) -> str:
        total = len(self._PAGES)
        current = self._page_index + 1
        name = self._PAGES[self._page_index]
        return f"Step {current} of {total}  —  {name}"

    def _go_next(self):
        if self._page_index == len(self._PAGES) - 1:
            self._finish()
            return

        self._collect_current_page()
        self._page_index += 1
        self._stack.setCurrentIndex(self._page_index)
        self._step_lbl.setText(self._step_text())
        self._back_btn.setEnabled(self._page_index > 0)

        if self._page_index == len(self._PAGES) - 1:
            # Entering "Done" page — run automatic actions and update summary
            self._run_automatic_setup()
            self._next_btn.setText("Finish ✓")
            self._next_btn.setObjectName("success_btn")
            # Force Qt to re-evaluate the stylesheet after objectName change (issue #34)
            self._next_btn.style().unpolish(self._next_btn)
            self._next_btn.style().polish(self._next_btn)
            self._skip_btn.hide()
        else:
            self._next_btn.setText("Next →")

    def _go_back(self):
        if self._page_index > 0:
            self._page_index -= 1
            self._stack.setCurrentIndex(self._page_index)
            self._step_lbl.setText(self._step_text())
            self._back_btn.setEnabled(self._page_index > 0)
            self._next_btn.setText("Next →")
            self._next_btn.setObjectName("primary_btn")
            # Force Qt to re-evaluate stylesheet after objectName change (issue #34)
            self._next_btn.style().unpolish(self._next_btn)
            self._next_btn.style().polish(self._next_btn)
            self._skip_btn.show()

    def _collect_current_page(self):
        """Persist values from the current page into self.config."""
        page = self._page_index
        if page == 1:
            self.config.pcsx2_path = self._pcsx2_chooser.get_path()
        elif page == 2:
            self.config.textures_path = self._tex_chooser.get_path()
            self.config.pnach_path = self._pnach_chooser.get_path()
            self.config.cover_art_path = self._covers_chooser.get_path()
            self.config.memcards_path = self._memcards_chooser.get_path()
            self.config.cheats_path = self._cheats_chooser.get_path()
        elif page == 3:
            self.config.mods_storage_path = self._storage_chooser.get_path()
        elif page == 4:
            self.config.game_library_path = self._game_lib_chooser.get_path()

    def _run_automatic_setup(self):
        """Update the Done-page summary with the selected setup actions."""
        summary_lines = []

        if (
            hasattr(self, "_auto_create_dirs_check")
            and self._auto_create_dirs_check.isChecked()
            and self.config.pcsx2_path
        ):
            summary_lines.append("📁 Missing PCSX2 folders will be created on Finish.")

        if self.config.pcsx2_path:
            summary_lines.append(f"📂 PCSX2: {self.config.pcsx2_path}")
        if self.config.textures_path:
            summary_lines.append(f"🖼  Textures: {self.config.textures_path}")
        if self.config.pnach_path:
            summary_lines.append(f"📝 PNACH: {self.config.pnach_path}")
        if self.config.cover_art_path:
            summary_lines.append(f"🎨 Covers: {self.config.cover_art_path}")
        if self.config.memcards_path:
            summary_lines.append(f"💾 Memory Cards: {self.config.memcards_path}")
        if self.config.mods_storage_path:
            summary_lines.append(f"📦 Mod Storage: {self.config.mods_storage_path}")
        if self.config.game_library_path:
            summary_lines.append("🎮 Game Library: scan in progress…")
        missing = [
            label for label, path in (
                ("Textures", self.config.textures_path),
                ("PNACH", self.config.pnach_path),
                ("Cheats", self.config.cheats_path),
                ("Cover Art", self.config.cover_art_path),
                ("Memory Cards", self.config.memcards_path),
            ) if not path
        ]
        if missing:
            summary_lines.append("⚠️ Not configured: " + ", ".join(missing) + ".")
            summary_lines.append(
                "You can browse and import mods now. Configure missing folders in Settings before using those features."
            )
        else:
            summary_lines.append("⚡ Mods deploy automatically when toggled on/off")

        if summary_lines:
            self._setup_summary_lines = summary_lines
            self._done_summary.setText("\n".join(summary_lines))
        if self.config.game_library_path:
            self._scan_game_library()

    def _finish(self):
        self._collect_current_page()
        values = {key: getattr(self.config, key) for key in _SETUP_FIELDS}
        values["first_run"] = False
        candidate = replace(self._original_config, **values)
        try:
            save_config(candidate)
        except Exception as exc:
            logger.warning("Could not save setup wizard configuration: %s", exc)
            QMessageBox.critical(self, "Error", f"Could not save configuration: {exc}")
            return
        for key, value in values.items():
            setattr(self._original_config, key, value)
        if (
            hasattr(self, "_auto_create_dirs_check")
            and self._auto_create_dirs_check.isChecked()
            and candidate.pcsx2_path
        ):
            if not Path(candidate.pcsx2_path).is_dir():
                logger.warning(
                    "Could not create PCSX2 folders: selected directory is unavailable: %s",
                    candidate.pcsx2_path,
                )
                QMessageBox.warning(
                    self, "Folder Creation Failed",
                    "Settings were saved, but PCSX2 folders were not created because "
                    "the selected PCSX2 directory does not exist or is not accessible:\n"
                    f"{candidate.pcsx2_path}",
                )
            else:
                try:
                    from src.core.pcsx2_layout import create_pcsx2_directories
                    create_pcsx2_directories(candidate.pcsx2_path)
                except Exception as exc:
                    logger.warning("Could not create PCSX2 folders during setup: %s", exc)
                    QMessageBox.warning(
                        self, "Folder Creation Failed",
                        f"Settings were saved, but PCSX2 folders could not all be created: {exc}",
                    )
        self.setup_complete.emit(self._original_config)
        self.accept()

    def _skip(self):
        if not self._original_config.first_run:
            self.reject()
            return
        candidate = replace(self._original_config, first_run=False)
        try:
            save_config(candidate)
        except Exception as exc:
            logger.warning("Could not save skipped setup configuration: %s", exc)
            QMessageBox.critical(self, "Error", f"Could not save configuration: {exc}")
            return
        self._original_config.first_run = False
        self.setup_complete.emit(self._original_config)
        self.reject()

    # ------------------------------------------------------------------
    # Auto-detect
    # ------------------------------------------------------------------

    def _on_pcsx2_path_changed(self, path: str):
        if path:
            self._auto_fill_from_path(path)

    def _auto_detect(self):
        selected_path = self._pcsx2_chooser.get_path().strip()
        if selected_path:
            selected = Path(selected_path)
            if not selected.is_dir() and not selected.is_file():
                self._auto_fill_from_path(selected_path)
                if self._pcsx2_using_cached_discovery:
                    self._pcsx2_status.setText(
                        "⚠ PCSX2 configuration is unavailable. Showing saved locations "
                        "for this selection; paths will be checked again when refreshed."
                    )
                else:
                    self._pcsx2_status.setText(
                        "⚠ The selected PCSX2 location is unavailable and has no saved "
                        "discovery. Choose an existing folder or clear the field to search known locations."
                    )
                return
            try:
                from src.core.pcsx2_layout import auto_detect_pcsx2
                found = auto_detect_pcsx2(selected_path)
            except Exception as exc:
                logger.warning("Could not inspect selected PCSX2 location %s: %s", selected_path, exc)
                found = ""
            if not found:
                self._pcsx2_status.setText(
                    "⚠ Could not locate a PCSX2 configuration for this selection. "
                    "Choose a configuration folder or clear the field to search known locations."
                )
                return
            self._pcsx2_chooser.set_path(found)
            self._auto_fill_from_path(found)
            if self._pcsx2_using_cached_discovery:
                self._pcsx2_status.setText(
                    f"⚠ Showing saved PCSX2 locations; current configuration is unavailable: {found}"
                )
            else:
                self._pcsx2_status.setText(f"✅ Read PCSX2 folder settings from: {found}")
            return

        # Try the new comprehensive detector first
        try:
            from src.core.pcsx2_layout import auto_detect_pcsx2, find_pcsx2_config_dirs
            found = auto_detect_pcsx2()
            if found:
                candidates = find_pcsx2_config_dirs()
                if len(candidates) > 1:
                    from PyQt6.QtWidgets import QInputDialog
                    selected, accepted = QInputDialog.getItem(
                        self, "Select PCSX2 configuration",
                        "Multiple PCSX2 folders were found. Choose one:",
                        candidates, candidates.index(found) if found in candidates else 0,
                        False,
                    )
                    if not accepted:
                        return
                    found = selected
                self._pcsx2_chooser.set_path(found)
                self._auto_fill_from_path(found)
                if self._pcsx2_using_cached_discovery:
                    self._pcsx2_status.setText(
                        f"⚠ Showing saved PCSX2 locations; current configuration is unavailable: {found}"
                    )
                else:
                    self._pcsx2_status.setText(f"✅ Found: {found}")
                return
        except Exception as exc:
            logger.warning("Auto-detecting PCSX2 failed: %s", exc)
            self._pcsx2_status.setText(
                f"⚠ Auto-detecting PCSX2 failed: {exc}\n"
                "Please browse for the folder manually."
            )

        # Fallback to legacy candidate list
        candidates = [
            Path.home() / "snap" / "pcsx2" / "current" / ".config" / "PCSX2",
            Path.home() / ".config" / "PCSX2",
            Path.home() / "AppData" / "Roaming" / "PCSX2",
            Path("/Applications/PCSX2.app/Contents/Resources"),
        ]
        for candidate in candidates:
            if candidate.exists():
                self._pcsx2_chooser.set_path(str(candidate))
                self._auto_fill_from_path(str(candidate))
                if self._pcsx2_using_cached_discovery:
                    self._pcsx2_status.setText(
                        f"⚠ Showing saved PCSX2 locations; current configuration is unavailable: {candidate}"
                    )
                else:
                    self._pcsx2_status.setText(f"✅ Found: {candidate}")
                return
        self._pcsx2_status.setText(
            "❌ Could not auto-detect PCSX2. Please browse manually."
        )

    def _browse_pcsx2_executable(self):
        path, _filter = QFileDialog.getOpenFileName(
            self,
            "Select PCSX2 executable",
            self._pcsx2_chooser.get_path(),
            "PCSX2 executable (pcsx2*);;All files (*)",
        )
        if path:
            self._pcsx2_chooser.set_path(path)
            self._auto_detect()

    def _auto_fill_from_path(self, path: str):
        try:
            from src.core.pcsx2_layout import discover_pcsx2
            discovery = discover_pcsx2(path)
            paths = detect_pcsx2_paths(path) or discovery.get("paths", {})
        except Exception as exc:
            logger.warning("Could not auto-fill PCSX2 subfolders from %s: %s", path, exc)
            self._pcsx2_status.setText(
                "⚠ Could not inspect the selected PCSX2 folder.\n"
                "Please browse for the folder manually."
            )
            return
        root = str(discovery.get("root", "") or path)
        cache = getattr(self.config, "pcsx2_discovery_cache", {})
        cache = cache if isinstance(cache, dict) else {}
        cache_key = os.path.normcase(os.path.normpath(os.path.abspath(
            os.path.expanduser(root),
        )))
        cached = cache.get(cache_key)
        cached_paths = cached.get("paths", {}) if isinstance(cached, dict) else {}
        cached_games = cached.get("game_paths", []) if isinstance(cached, dict) else []
        cached_settings = cached.get("game_settings", []) if isinstance(cached, dict) else []
        has_cached_discovery = (
            isinstance(cached_paths, dict)
            and any(
                key in paths and key.endswith("_path")
                and isinstance(value, str) and value.strip()
                for key, value in cached_paths.items()
            )
        ) or (
            isinstance(cached_games, list)
            and any(
                isinstance(entry, dict)
                and isinstance(entry.get("path"), str)
                and entry["path"].strip()
                for entry in cached_games
            )
        ) or (
            isinstance(cached_settings, list)
            and any(
                isinstance(entry, dict)
                and isinstance(entry.get("crc"), str)
                and bool(entry["crc"].strip())
                and isinstance(entry.get("settings"), dict)
                for entry in cached_settings
            )
        )
        self._pcsx2_using_cached_discovery = (
            not discovery.get("config_available", False) and has_cached_discovery
        )
        if discovery.get("config_available"):
            cached_paths = {
                key: value for key, value in paths.items()
                if key.endswith("_path") and isinstance(value, str)
            }
            cached_games = [
                {"path": entry["path"], "recursive": bool(entry.get("recursive", False))}
                for entry in discovery.get("game_paths", [])
                if isinstance(entry, dict) and isinstance(entry.get("path"), str)
            ]
            cached_settings = [
                {
                    **{
                        key: entry[key] for key in ("path", "filename", "serial", "crc")
                        if isinstance(entry.get(key), str)
                    },
                    "settings": {
                        str(section): {}
                        for section in entry.get("settings", {})
                        if isinstance(section, str)
                    },
                }
                for entry in discovery.get("game_settings", [])
                if isinstance(entry, dict)
                and isinstance(entry.get("settings"), dict)
            ]
            cache = {
                **cache,
                cache_key: {
                    "paths": cached_paths,
                    "game_paths": cached_games,
                    "game_settings": cached_settings,
                    "game_settings_truncated": bool(
                        discovery.get("game_settings_truncated", False)
                    ),
                    "config_path": discovery.get("config_path", ""),
                },
            }
            self.config.pcsx2_discovery_cache = cache
            cached = cache[cache_key]
        elif has_cached_discovery:
            if isinstance(cached_paths, dict):
                paths = {
                    **paths,
                    **{
                        key: value for key, value in cached_paths.items()
                        if key in paths and key.endswith("_path")
                        and isinstance(value, str) and value.strip()
                    },
                }
            if isinstance(cached_games, list):
                self._pcsx2_game_paths = [
                    {
                        "path": entry["path"],
                        "recursive": bool(entry.get("recursive", False)),
                        "available": Path(entry["path"]).is_dir(),
                    }
                    for entry in cached_games
                    if isinstance(entry, dict) and isinstance(entry.get("path"), str)
                    and entry["path"].strip()
                ]
            self._pcsx2_game_settings = [
                entry for entry in cached_settings
                if isinstance(entry, dict)
                and isinstance(entry.get("crc"), str)
                and isinstance(entry.get("settings"), dict)
            ] if isinstance(cached_settings, list) else []
            self._pcsx2_game_settings_truncated = bool(
                cached.get("game_settings_truncated", False)
            )
            self._pcsx2_config_path = str(cached.get("config_path", "") or "")
        if not self._pcsx2_using_cached_discovery:
            self._pcsx2_game_paths = discovery.get("game_paths", [])
            self._pcsx2_game_settings = discovery.get("game_settings", [])
            self._pcsx2_game_settings_truncated = bool(
                discovery.get("game_settings_truncated", False)
            )
            self._pcsx2_config_path = discovery.get("config_path", "")
        self._pcsx2_extra_paths = {
            key: value for key, value in paths.items()
            if key.endswith("_path") and key not in {
                "textures_path", "pnach_path", "cover_art_path", "memcards_path",
                "cheats_path", "partial_textures_path",
            }
        }
        chooser_fields = (
            (self._tex_chooser, "textures_path"),
            (self._pnach_chooser, "pnach_path"),
            (self._covers_chooser, "cover_art_path"),
            (self._memcards_chooser, "memcards_path"),
            (self._cheats_chooser, "cheats_path"),
        )
        for chooser, key in chooser_fields:
            current = chooser.get_path().strip()
            if not current or current == self._pcsx2_detected_paths.get(key, ""):
                chooser.set_path(paths.get(key, ""))
        current_partial = self.config.partial_textures_path
        detected_partial = self._pcsx2_detected_paths.get("partial_textures_path", "")
        if not current_partial or current_partial == detected_partial:
            self.config.partial_textures_path = paths.get("partial_textures_path", "")
        self._pcsx2_detected_paths = {
            key: paths.get(key, "") for _chooser, key in chooser_fields
        }
        self._pcsx2_detected_paths["partial_textures_path"] = paths.get(
            "partial_textures_path", "",
        )
        if len(self._pcsx2_game_paths) == 1:
            current_library = self._game_lib_chooser.get_path().strip()
            if not current_library or current_library == self._pcsx2_detected_game_library:
                self._game_lib_chooser.set_path(self._pcsx2_game_paths[0]["path"])
                self._pcsx2_detected_game_library = self._pcsx2_game_paths[0]["path"]
        self._update_pcsx2_preview()

    def _update_pcsx2_preview(self, _path: str = ""):
        paths = (
            ("Textures", self._tex_chooser.get_path()),
            ("PNACH/Patches", self._pnach_chooser.get_path()),
            ("Cover art", self._covers_chooser.get_path()),
            ("Memory cards", self._memcards_chooser.get_path()),
            ("Cheats/WS", self._cheats_chooser.get_path()),
        )
        details = "\n".join(
            f"{label}: {path or 'Not configured'}" for label, path in paths
        )
        if self._pcsx2_using_cached_discovery:
            details = (
                "Saved locations (the current PCSX2 configuration could not be read):\n"
                + details
            )
        if self._pcsx2_config_path:
            details = f"Configuration file: {self._pcsx2_config_path}\n\n{details}"
        if self._pcsx2_extra_paths:
            details += "\n\nOther PCSX2 folders:\n" + "\n".join(
                f"{key.removesuffix('_path').replace('_', ' ').title()}: {path}"
                for key, path in sorted(self._pcsx2_extra_paths.items())
            )
        if self._pcsx2_game_paths:
            details += "\n\nPCSX2 game directories:\n" + "\n".join(
                f"{entry['path']} ({'recursive' if entry['recursive'] else 'not recursive'}"
                f"; {'available' if entry['available'] else 'currently unavailable'})"
                for entry in self._pcsx2_game_paths
            )
        if self._pcsx2_game_settings:
            details += "\n\nPer-game PCSX2 settings (read-only):\n" + "\n".join(
                f"{entry.get('serial') or 'CRC-only'} — {entry.get('crc', '')} "
                f"({', '.join(sorted(entry.get('settings', {}).keys())) or 'empty settings'})"
                for entry in self._pcsx2_game_settings
                if isinstance(entry, dict)
            )
        if self._pcsx2_game_settings_truncated:
            details += "\nAdditional per-game settings were omitted from this preview."
        self._pcsx2_preview.setText(
            "Current PCSX2 resource paths (editable on Advanced Paths):\n" + details
        )


# ---------------------------------------------------------------------------
# Helper label factories
# ---------------------------------------------------------------------------

def _h(text: str) -> QLabel:
    lbl = QLabel(text)
    lbl.setStyleSheet("font-size: 18px; font-weight: bold; color: #ffffff;")
    return lbl


def _p(text: str) -> QLabel:
    lbl = QLabel(text)
    lbl.setStyleSheet("color: #9090b0; font-size: 13px;")
    lbl.setWordWrap(True)
    return lbl
