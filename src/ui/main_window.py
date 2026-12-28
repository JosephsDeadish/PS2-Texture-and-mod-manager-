"""Main application window for PS2 Mod Manager."""

import logging

from PyQt6.QtCore import Qt, QSize, pyqtSignal, QObject
from PyQt6.QtGui import QFont, QIcon
from PyQt6.QtWidgets import (
    QFrame,
    QHBoxLayout,
    QLabel,
    QMainWindow,
    QPushButton,
    QScrollArea,
    QSizePolicy,
    QSpacerItem,
    QStackedWidget,
    QStatusBar,
    QVBoxLayout,
    QWidget,
)

from src.core.config_manager import load_config, save_config, ui_state_bucket
from src.core.app_info import APP_NAME, PATREON_URL
from src.core.mod_manager import ModDatabase, ModManager
from src.models.mod import AppConfig, ModType
from src.ui.browse_panel import BrowsePanel
from src.ui.cheats_panel import CheatsPanel
from src.ui.dashboard import DashboardPanel
from src.ui.downloads_panel import DownloadsPanel
from src.ui.library_panel import LibraryPanel, _serial_key
from src.ui.memcard_panel import MemoryCardPanel
from src.ui.mod_panel import ModPanel
from src.ui.settings_panel import SettingsPanel
from src.ui.setup_wizard import SetupWizard
from src.ui.url_helpers import open_external_url

logger = logging.getLogger(__name__)


# ---------------------------------------------------------------------------
# Helper: bridge object so the update checker thread can emit Qt signals
# ---------------------------------------------------------------------------

class _UpdateSignals(QObject):
    updates_found = pyqtSignal(int)   # number of mods with updates


def _main_window_state(config: AppConfig) -> dict:
    return ui_state_bucket(config, "main_window")


def _save_main_window_config(config: AppConfig, context: str) -> None:
    try:
        save_config(config)
    except Exception as exc:
        logger.warning("Could not save main window config after %s: %s", context, exc)


def _selected_nav_index_from_state(state: dict, nav_count: int) -> int:
    """Return a safe nav index from saved state."""
    raw_index = state.get("selected_nav_index", 0)
    try:
        selected = int(raw_index or 0)
    except (TypeError, ValueError):
        logger.warning(
            "Saved main window panel index %r is invalid; using the first panel",
            raw_index,
        )
        return 0
    if nav_count <= 0:
        return 0
    clamped = max(0, min(selected, nav_count - 1))
    if clamped != selected:
        logger.warning(
            "Saved main window panel index %r is no longer available; using %d",
            raw_index,
            clamped,
        )
    return clamped


# ---------------------------------------------------------------------------
# Sidebar navigation button
# ---------------------------------------------------------------------------

class NavButton(QPushButton):
    """Sidebar navigation button with a stable accessible label."""

    def __init__(self, icon: str, label: str, parent=None, *, position=None, total=None):
        self.icon = icon
        self.label = label
        self._compact = False
        super().__init__(f"  {icon}  {label}", parent)
        self.setObjectName("nav_btn")
        self.setCheckable(True)
        self.setFixedHeight(44)
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self.setAccessibleName(label)
        position_hint = f"Navigation item {position} of {total}. " if position and total else ""
        self.setAccessibleDescription(f"{position_hint}Show the {label} panel")
        self.setToolTip(label)
        self.setStatusTip(f"Open the {label} panel")

    def set_compact(self, compact: bool):
        """Show only the icon when space is limited; retain the accessible name."""
        self._compact = compact
        self.setText(self.icon if compact else f"  {self.icon}  {self.label}")
        self.setStyleSheet(
            "QPushButton#nav_btn { text-align: center; padding: 0px; margin: 2px 4px; }"
            if compact else ""
        )

    def focusInEvent(self, event):
        super().focusInEvent(event)
        parent = self.parentWidget()
        while parent is not None and not isinstance(parent, QScrollArea):
            parent = parent.parentWidget()
        if parent is not None:
            parent.ensureWidgetVisible(self, 0, 0)


# ---------------------------------------------------------------------------
# Main Window
# ---------------------------------------------------------------------------

class MainWindow(QMainWindow):
    """The main application window."""

    _mod_state_changed = pyqtSignal()

    def __init__(self, config: AppConfig):
        super().__init__()
        self.config = config
        self.db = ModDatabase()
        self.setWindowTitle(APP_NAME)
        self.setMinimumSize(640, 480)
        self._nav_buttons: list[NavButton] = []
        self._compact_navigation: bool | None = None
        self._update_signals = _UpdateSignals()
        self._update_signals.updates_found.connect(self._on_updates_found)
        self._build_ui()
        self._mod_state_changed.connect(self._refresh_shared_mod_state)
        self.db.subscribe_changed(self._mod_state_changed.emit)
        self._fit_to_available_screen()
        self._check_first_run()
        self._maybe_start_update_checker()
        # Validate geometry against screen bounds so window never opens off-screen (issue #19)
        self._clamp_to_screen()

    def _fit_to_available_screen(self):
        """Allow the window to shrink to the usable area on small displays."""
        try:
            screen = self.screen()
            if screen is None:
                return
            available = screen.availableGeometry()
            width = max(1, available.width())
            height = max(1, available.height())
            self.setMinimumSize(min(640, width), min(480, height))
            self.resize(min(self.width(), width), min(self.height(), height))
        except Exception as exc:
            logger.warning("Failed to fit main window to screen: %s", exc)

    def _clamp_to_screen(self):
        """Ensure the window is fully visible on the current screen."""
        try:
            from PyQt6.QtWidgets import QApplication
            screen = QApplication.primaryScreen()
            if screen is None:
                return
            available = screen.availableGeometry()
            geo = self.frameGeometry()
            # Clamp position so the window stays within the available area
            x = max(available.left(), min(geo.x(), available.right() - geo.width()))
            y = max(available.top(), min(geo.y(), available.bottom() - geo.height()))
            self.move(x, y)
        except Exception as exc:
            logger.warning("Failed to clamp main window to screen: %s", exc)

    # ------------------------------------------------------------------
    # UI Construction
    # ------------------------------------------------------------------

    def _build_ui(self):
        central = QWidget()
        self.setCentralWidget(central)
        root_layout = QHBoxLayout(central)
        root_layout.setContentsMargins(0, 0, 0, 0)
        root_layout.setSpacing(0)

        # ---- Sidebar ----
        sidebar = QWidget()
        self._sidebar = sidebar
        sidebar.setObjectName("sidebar")
        sidebar.setSizePolicy(QSizePolicy.Policy.Fixed, QSizePolicy.Policy.Expanding)
        sidebar_outer_layout = QVBoxLayout(sidebar)
        sidebar_outer_layout.setContentsMargins(0, 0, 0, 0)
        sidebar_outer_layout.setSpacing(0)
        sidebar_scroll = QScrollArea()
        self._sidebar_scroll = sidebar_scroll
        sidebar_scroll.setObjectName("sidebar_scroll")
        sidebar_scroll.setWidgetResizable(True)
        sidebar_scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        sidebar_scroll.viewport().setObjectName("sidebar_viewport")
        sidebar_scroll.setStyleSheet(
            "#sidebar_scroll { background: transparent; border: none; }"
            "#sidebar_viewport, #sidebar_body { background: transparent; }"
        )
        sidebar_body = QWidget()
        sidebar_body.setObjectName("sidebar_body")
        sidebar_scroll.setWidget(sidebar_body)
        sidebar_outer_layout.addWidget(sidebar_scroll)
        sidebar_layout = QVBoxLayout(sidebar_body)
        sidebar_layout.setContentsMargins(0, 0, 0, 0)
        sidebar_layout.setSpacing(0)

        # Logo
        logo = QLabel("PS2")
        self._sidebar_logo = logo
        logo.setObjectName("sidebar_logo")
        sidebar_layout.addWidget(logo)

        sub = QLabel("Mod Manager")
        self._sidebar_subtitle = sub
        sub.setObjectName("sidebar_subtitle")
        sidebar_layout.addWidget(sub)

        sep = QFrame()
        self._sidebar_separator = sep
        sep.setFrameShape(QFrame.Shape.HLine)
        sep.setStyleSheet("color: #0f3460; margin: 0 12px;")
        sidebar_layout.addWidget(sep)

        sidebar_layout.addSpacing(8)

        # Navigation items
        nav_items = [
            ("🏠", "Dashboard"),
            ("🌐", "Discover"),
            ("🎮", "My Library"),
            ("📥", "Downloads"),
            ("🎨", "Texture Packs"),
            ("🔧", "PNACH Codes && Cheats"),
            ("🖼️", "Cover Art"),
            ("💾", "Memory Cards"),
        ]

        for position, (icon, label) in enumerate(nav_items, start=1):
            btn = NavButton(icon, label, position=position, total=len(nav_items) + 1)
            btn.clicked.connect(self._make_nav_handler(len(self._nav_buttons)))
            sidebar_layout.addWidget(btn)
            self._nav_buttons.append(btn)

        sidebar_layout.addStretch()

        sep2 = QFrame()
        self._sidebar_footer_separator = sep2
        sep2.setFrameShape(QFrame.Shape.HLine)
        sep2.setStyleSheet("color: #0f3460; margin: 0 12px;")
        sidebar_layout.addWidget(sep2)

        # Patreon support banner
        patreon_btn = QPushButton("❤  Support on Patreon")
        self._patreon_button = patreon_btn
        patreon_btn.setObjectName("patreon_btn")
        patreon_btn.setAccessibleName("Support on Patreon")
        patreon_btn.setAccessibleDescription("Open the Patreon support page")
        patreon_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        patreon_btn.setToolTip(PATREON_URL)
        patreon_btn.clicked.connect(self._open_patreon)
        sidebar_layout.addWidget(patreon_btn)

        sidebar_layout.addSpacing(4)

        # Settings button
        settings_btn = NavButton(
            "⚙️", "Settings", position=len(nav_items) + 1, total=len(nav_items) + 1,
        )
        settings_btn.clicked.connect(self._make_nav_handler(len(self._nav_buttons)))
        sidebar_layout.addWidget(settings_btn)
        self._nav_buttons.append(settings_btn)

        sidebar_layout.addSpacing(12)
        root_layout.addWidget(sidebar)

        # ---- Content stack ----
        self._stack = QStackedWidget()
        self._stack.setObjectName("content_area")
        root_layout.addWidget(self._stack, 1)

        # Pages (must match nav_items order + settings at end)
        self._dashboard = DashboardPanel(self.db, self.config)
        self._dashboard.action_requested.connect(self._on_dashboard_action)
        self._stack.addWidget(self._dashboard)          # index 0

        self._browse_panel = BrowsePanel(self.config)
        self._browse_panel.set_db(self.db)
        self._browse_panel.mod_installed.connect(self._on_mod_installed)
        for signal_name, handler in (
            ("catalogue_download_requested", self._queue_catalogue_download),
            ("view_download_requested", self._open_download_entry),
            ("view_mod_requested", self._open_installed_mod),
        ):
            signal = getattr(self._browse_panel, signal_name, None)
            if signal is not None:
                signal.connect(handler)
        self._stack.addWidget(self._browse_panel)       # index 1

        self._library_panel = LibraryPanel(self.db, self.config)
        self._library_panel.browse_game.connect(self._on_library_browse_game)
        self._library_panel.manage_game_patches.connect(self._on_library_manage_patches)
        self._library_panel.open_workspace_requested.connect(
            self._on_library_workspace_requested,
        )
        self._stack.addWidget(self._library_panel)      # index 2

        self._downloads_panel = DownloadsPanel(self.config, db=self.db)
        self._downloads_panel.mod_installed.connect(self._on_mod_installed)
        queue_ready = getattr(self._downloads_panel, "_queue_ready", None)
        if queue_ready is not None:
            queue_ready.connect(self._browse_panel.set_download_queue)
        queue_state_changed = getattr(self._downloads_panel, "queue_state_changed", None)
        if queue_state_changed is not None:
            queue_state_changed.connect(self._browse_panel._refresh_catalogue_status)
        initial_queue = getattr(self._downloads_panel, "_download_queue", None)
        if initial_queue is not None:
            self._browse_panel.set_download_queue(
                initial_queue
            )
        self._stack.addWidget(self._downloads_panel)    # index 3

        self._texture_panel = ModPanel(ModType.TEXTURE_PACK, self.db, self.config)
        self._stack.addWidget(self._texture_panel)      # index 4

        self._pnach_panel = CheatsPanel(self.db, self.config)
        self._stack.addWidget(self._pnach_panel)        # index 5

        self._cover_panel = ModPanel(ModType.COVER_ART, self.db, self.config)
        self._stack.addWidget(self._cover_panel)        # index 6

        self._memcard_panel = MemoryCardPanel(self.config)
        self._stack.addWidget(self._memcard_panel)      # index 7

        self._settings_panel = SettingsPanel(self.config)
        self._settings_panel.settings_saved.connect(self._on_settings_saved)
        self._settings_panel.rerun_wizard.connect(self._run_wizard)
        self._stack.addWidget(self._settings_panel)     # index 8

        # Wire cross-panel "see more by author" navigation
        _panel_nav_index = {
            ModType.TEXTURE_PACK: 4,
            ModType.PNACH: 5,
            ModType.COVER_ART: 6,
            ModType.CHEAT: 5,   # merged into PNACH panel
        }
        for panel in (
            self._texture_panel,
            self._pnach_panel,
            self._cover_panel,
        ):
            panel.navigate_to_author_type.connect(
                lambda author, mod_type, _nav=_panel_nav_index: self._navigate_to_author_type(
                    author, mod_type, _nav
                )
            )

        # Connect status messages
        for panel in (
            self._dashboard,
            self._texture_panel,
            self._pnach_panel,
            self._cover_panel,
            self._memcard_panel,
            self._browse_panel,
            self._library_panel,
            self._downloads_panel,
            self._settings_panel,
        ):
            panel.status_message.connect(self._show_status)

        # Status bar
        self._status_bar = QStatusBar()
        self._status_bar.showMessage("Ready")
        self.setStatusBar(self._status_bar)
        from src.core.deployment_transaction import list_deployment_transactions
        from src.core import config_manager
        transactions, transaction_warning = list_deployment_transactions(
            config_manager.MODS_DB_FILE,
        )
        pending = [
            item for item in transactions
            if item.get("status") in (
                "in_progress", "rollback_in_progress", "recovery_in_progress",
                "recovery_required", "uncertain",
            )
        ]
        if pending or transaction_warning:
            self._status_bar.showMessage(
                f"{len(pending)} deployment transaction(s) need recovery review. "
                "Open Backup Manager → Recovery Center."
                + (f" {transaction_warning}" if transaction_warning else "")
            )

        # Activate first nav button
        state = _main_window_state(self.config)
        initial_index = _selected_nav_index_from_state(state, len(self._nav_buttons))
        self._activate_nav(initial_index, persist=False)
        self._update_navigation_layout(self.width(), self.height())

    def _update_navigation_layout(self, width: int, height: int):
        """Collapse the sidebar on narrow or short displays without losing navigation."""
        compact = width < 900 or height < 560
        if compact == self._compact_navigation:
            return
        self._compact_navigation = compact
        sidebar_width = 64 if compact else 220
        self._sidebar.setStyleSheet(
            f"#sidebar {{ min-width: {sidebar_width}px; max-width: {sidebar_width}px; }}"
        )
        self._sidebar.setFixedWidth(sidebar_width)
        for button in self._nav_buttons:
            button.set_compact(compact)
        for widget in (
            self._sidebar_logo,
            self._sidebar_subtitle,
            self._sidebar_separator,
            self._sidebar_footer_separator,
            self._patreon_button,
        ):
            widget.setVisible(not compact)

    def resizeEvent(self, event):
        self._update_navigation_layout(self.width(), self.height())
        super().resizeEvent(event)

    # ------------------------------------------------------------------
    # Navigation
    # ------------------------------------------------------------------

    def _make_nav_handler(self, index: int):
        def _handler():
            self._activate_nav(index)
        return _handler

    def _activate_nav(self, index: int, *, persist: bool = True):
        for i, btn in enumerate(self._nav_buttons):
            btn.setChecked(i == index)
        self._stack.setCurrentIndex(index)
        # Refresh the panel
        panel = self._stack.currentWidget()
        if hasattr(panel, "refresh"):
            panel.refresh()
        if persist:
            _main_window_state(self.config)["selected_nav_index"] = index
            _save_main_window_config(self.config, f"switching to panel {index}")

    def _navigate_to_author_type(self, author: str, mod_type, nav_index: dict):
        """Navigate to the target mod panel and pre-filter by *author*."""
        idx = nav_index.get(mod_type)
        if idx is None:
            return
        self._activate_nav(idx)
        # Get the now-active panel and apply the author filter
        panel = self._stack.currentWidget()
        if hasattr(panel, "_filter_by_author"):
            panel._filter_by_author(author)

    # ------------------------------------------------------------------
    # Handlers
    # ------------------------------------------------------------------

    def _on_dashboard_action(self, action: str):
        routes = {
            "discover": 1,
            "import_textures": 4,
            "download_url": 1,
            "downloads": 3,
            "settings": 8,
        }
        index = routes.get(action)
        if index is None:
            return
        self._activate_nav(index)
        if action == "import_textures":
            self._texture_panel._import_mod()
        elif action == "download_url":
            self._browse_panel._open_download_dialog()

    def _on_mod_installed(self):
        """Refresh shared workspace state after a completed installation."""
        self._refresh_shared_mod_state()

    def _refresh_shared_mod_state(self):
        """Refresh each workspace after a durable mod-database mutation."""
        for panel in (
            self._dashboard,
            self._browse_panel,
            self._downloads_panel,
            self._library_panel,
            self._texture_panel,
            self._pnach_panel,
            self._cover_panel,
        ):
            try:
                panel.refresh()
            except Exception as exc:
                logger.warning(
                    "Failed to refresh %s after mod database change: %s",
                    panel.__class__.__name__,
                    exc,
                )

    def _on_library_browse_game(self, serial: str):
        """Navigate to the Discover panel and pre-filter by *serial*."""
        self._activate_nav(1)  # Discover is at index 1
        scanned_games = getattr(self._library_panel, "_library_scan_cache", ())
        if hasattr(self._browse_panel, "set_owned_game_serials"):
            self._browse_panel.set_owned_game_serials(
                game.serial for game in scanned_games if getattr(game, "serial", "")
            )
        if hasattr(self._browse_panel, "filter_by_serial"):
            self._browse_panel.filter_by_serial(serial)
        game_title = next(
            (
                getattr(game, "title", "") or getattr(game, "name", "")
                for game in scanned_games
                if getattr(game, "serial", "").casefold() == serial.casefold()
            ),
            "",
        )
        if not game_title:
            try:
                from src.core.game_registry import lookup_game_title
                game_title = lookup_game_title(serial)
            except Exception:
                game_title = ""
        self._show_status(
            f"Browsing catalogue for {game_title} · {serial}"
            if game_title else f"Browsing catalogue for {serial}"
        )

    def _queue_catalogue_download(self, entry):
        entry_id = self._downloads_panel.enqueue_catalogue_entry(entry)
        if not entry_id:
            return
        self._activate_nav(3)
        self._downloads_panel.focus_queue_entry(entry_id)

    def _open_download_entry(self, entry_id):
        self._activate_nav(3)
        self._downloads_panel.focus_queue_entry(entry_id)

    def _open_installed_mod(self, mod_id):
        mod = self.db.get(mod_id)
        if mod is None:
            self._show_status("That installed mod is no longer in the library.")
            self._refresh_shared_mod_state()
            return
        panel_index = {
            ModType.TEXTURE_PACK: 4,
            ModType.PNACH: 5,
            ModType.CHEAT: 5,
            ModType.COVER_ART: 6,
        }.get(mod.mod_type)
        if panel_index is None:
            self._activate_nav(2)
            if hasattr(self._library_panel, "focus_mod"):
                self._library_panel.focus_mod(mod_id)
            return
        self._activate_nav(panel_index)
        panel = self._stack.widget(panel_index)
        if hasattr(panel, "focus_mod"):
            panel.focus_mod(mod_id)

    def _on_library_manage_patches(self, game):
        self._pnach_panel.set_game(game)
        self._activate_nav(5)

    def _on_library_workspace_requested(self, action, game):
        if action == "memory_cards":
            assignments = []
            try:
                from src.core.pcsx2_layout import (
                    discover_pcsx2, interpret_pcsx2_memory_card_assignments,
                )
                discovery = discover_pcsx2(getattr(self.config, "pcsx2_path", "") or "")
                assignments = interpret_pcsx2_memory_card_assignments(game, discovery)
            except Exception as exc:
                logger.warning("Could not interpret PCSX2 card assignments for Library game: %s", exc)
                self._show_status("Could not read PCSX2 memory-card assignment details.")
            self._memcard_panel.set_game_context(game, assignments)
            self._activate_nav(7)
            serial = getattr(game, "serial", "") or "unknown serial"
            self._show_status(
                f"Memory cards and saves opened for {getattr(game, 'display_name', 'game')}; "
                f"save ownership is not inferred from serial {serial}."
            )
        elif action == "cover_art":
            self._activate_nav(6)
            serial = _serial_key(getattr(game, "serial", ""))
            matches = [
                mod for mod in self.db.by_type(ModType.COVER_ART)
                if serial and _serial_key(getattr(mod, "game_id", "")) == serial
                and not getattr(mod, "discovered", False)
            ]
            if len(matches) == 1 and hasattr(self._cover_panel, "focus_mod"):
                self._cover_panel.focus_mod(matches[0].id)
            elif len(matches) > 1:
                self._show_status(
                    "Cover artwork is associated by serial; several items match, so none was selected."
                )
        elif action == "settings":
            self._activate_nav(8)

    def _on_settings_saved(self, config: AppConfig):
        self.config = config
        self._dashboard.config = config
        self._texture_panel.config = config
        self._pnach_panel.config = config
        self._cover_panel.config = config
        self._memcard_panel.config = config
        self._browse_panel.config = config
        self._library_panel.config = config
        self._downloads_panel.config = config
        self._dashboard.refresh()

    def _show_status(self, msg: str):
        self._status_bar.showMessage(msg, 5000)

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

    # ------------------------------------------------------------------
    # First-run / Setup Wizard
    # ------------------------------------------------------------------

    def _check_first_run(self):
        if self.config.first_run:
            self._run_wizard()

    def _run_wizard(self):
        parent = self if self.isVisible() else None
        wizard = SetupWizard(self.config, parent)
        wizard.setup_complete.connect(self._on_setup_complete)
        wizard.exec()

    def _on_setup_complete(self, config: AppConfig):
        self.config = config
        self._on_settings_saved(config)
        self._settings_panel.reload_config(config)
        self._show_status("Setup complete ✅")

    # ------------------------------------------------------------------
    # Update checker
    # ------------------------------------------------------------------

    def _maybe_start_update_checker(self):
        if not self.config.check_updates_on_start:
            return
        try:
            from src.core.updater import UpdateChecker
            self._update_checker = UpdateChecker(self.db)
            self._update_checker.start(
                on_complete=self._update_signals.updates_found.emit
            )
        except Exception as exc:
            logger.warning("Failed to start update checker: %s", exc)

    def _on_updates_found(self, count: int):
        if count > 0:
            self._status_bar.showMessage(
                f"🔔 {count} mod update(s) available — check individual mod panels for details",
                10_000,
            )
        # Refresh after zero updates too, so cleared badges disappear.
        for panel in (
            self._texture_panel,
            self._pnach_panel,
            self._cover_panel,
        ):
            try:
                panel._apply_filter()
            except Exception as exc:
                logger.warning(
                    "Failed to refresh %s after update check: %s",
                    panel.__class__.__name__,
                    exc,
                )
        try:
            self._library_panel.refresh()
        except Exception as exc:
            logger.warning("Failed to refresh library panel after update check: %s", exc)
