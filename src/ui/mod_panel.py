"""Generic mod management panel for texture packs, pnach, cover art, saves, cheats."""

import logging
import os
from pathlib import Path
from typing import List

from PyQt6.QtCore import Qt, QThread, pyqtSignal
from PyQt6.QtWidgets import (
    QCheckBox,
    QFrame,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QMessageBox,
    QPushButton,
    QScrollArea,
    QTextEdit,
    QVBoxLayout,
    QWidget,
    QComboBox,
    QSplitter,
)

from src.core.config_manager import save_config
from src.core.mod_manager import ModDatabase, ModManager
from src.core.mod_search import (
    MOD_SEARCH_HELP, MOD_SEARCH_HINT, compile_mod_query,
    mod_matches_query as _mod_matches_query,
)
from src.core.game_registry import lookup_game_title
from src.models.mod import AppConfig, ModInfo, ModType
from src.ui.base_panel import BasePanel
from src.ui.import_dialog import EditModDialog, ImportModDialog
from src.ui.widgets import (
    ConflictDialog,
    EmptyStateWidget,
    ModDetailsDialog,
    ModItemWidget,
)

logger = logging.getLogger(__name__)


_TYPE_META = {
    ModType.TEXTURE_PACK: {
        "icon": "🎨",
        "label": "Texture Packs",
        "desc": "HD texture replacements for PS2 games",
        "ext_filter": "Archives (*.zip *.7z *.rar);;All Files (*)",
        "folder": True,
        "deploy_key": "textures_path",
    },
    ModType.PNACH: {
        "icon": "🔧",
        "label": "PNACH Codes & Cheats",
        "desc": "Game patches, widescreen cheats, and other code mods applied via PCSX2",
        "ext_filter": "PNACH Files (*.pnach);;All Files (*)",
        "folder": False,
        "deploy_key": "pnach_path",
    },
    ModType.COVER_ART: {
        "icon": "🖼️",
        "label": "Cover Art",
        "desc": "Game cover artwork displayed in the PCSX2 game list",
        "ext_filter": "Images (*.png *.jpg *.jpeg *.webp);;All Files (*)",
        "folder": False,
        "deploy_key": "cover_art_path",
    },
    ModType.SAVE_FILE: {
        "icon": "💾",
        "label": "Save Files",
        "desc": "PS2 game save files (.ps2 / .mcd memory cards)",
        "ext_filter": "Save Files (*.ps2 *.mcd *.mc2 *.bin);;All Files (*)",
        "folder": False,
        "deploy_key": "memcards_path",
    },
    ModType.CHEAT: {
        "icon": "🔧",
        "label": "PNACH Codes & Cheats",
        "desc": "Game patches, widescreen cheats, and other code mods applied via PCSX2",
        "ext_filter": "PNACH Files (*.pnach);;All Files (*)",
        "folder": False,
        "deploy_key": "pnach_path",
    },
}


_STATUS_FILTERS = [
    ("All statuses", "all"),
    ("Enabled", "enabled"),
    ("Disabled", "disabled"),
    ("Conflicts", "conflicts"),
    ("Completely shadowed", "shadowed"),
    ("Code issues (enabled)", "code_issues"),
]


def _mod_matches_status(mod: ModInfo, status: str, issue_state: dict) -> bool:
    if status == "enabled":
        return mod.enabled
    if status == "disabled":
        return not mod.enabled
    if status == "conflicts":
        return mod.id in issue_state["conflicting_ids"]
    if status == "shadowed":
        return mod.id in issue_state["shadowed_ids"]
    if status == "code_issues":
        validation = issue_state["pnach_validation"].get(mod.id, {})
        return bool(validation.get("errors", 0) or validation.get("warnings", 0))
    return True


def _mod_panel_empty_message(
    label: str, query: str, author: str, library_only: bool, status: str = "all",
    has_mods: bool = True,
) -> str:
    active = []
    if query.strip():
        active.append(f"search {query!r}")
    if author:
        active.append(f"author {author!r}")
    if library_only:
        active.append("library-only filter")
    if status != "all":
        status_label = next((text for text, value in _STATUS_FILTERS if value == status), status)
        active.append(f"status {status_label!r}")
    if not has_mods or not active:
        return f"No {label} yet.\nClick ➕ Import to add some."
    return (
        f"No {label.lower()} match the current filters.\n"
        "Try clearing: " + ", ".join(active) + "."
    )


def _block_signals(widget, blocked: bool) -> None:
    setter = getattr(widget, "blockSignals", None)
    if callable(setter):
        setter(blocked)


def _mod_panel_state_bucket(config: AppConfig, mod_type: ModType) -> dict:
    ui_state = getattr(config, "ui_state", None)
    if not isinstance(ui_state, dict):
        ui_state = {}
        config.ui_state = ui_state
    mod_panels = ui_state.setdefault("mod_panels", {})
    if not isinstance(mod_panels, dict):
        mod_panels = {}
        ui_state["mod_panels"] = mod_panels
    panel_state = mod_panels.setdefault(mod_type.value, {})
    if not isinstance(panel_state, dict):
        panel_state = {}
        mod_panels[mod_type.value] = panel_state
    return panel_state


def _save_mod_panel_config(config: AppConfig, context: str) -> None:
    try:
        save_config(config)
    except Exception as exc:
        logger.warning("Could not save mod panel config after %s: %s", context, exc)


class ModPanel(BasePanel):
    """
    Unified panel for managing mods of a specific type.
    Shows a searchable, scrollable list of mod items with
    enable/disable toggles, priority controls, conflict detection,
    and import/deploy actions.
    """

    # Emitted when the user asks to view mods by an author in a *different* panel type.
    # Payload: (author: str, target_mod_type: ModType)
    navigate_to_author_type = pyqtSignal(str, object)
    _update_results_ready = pyqtSignal(object)

    def __init__(self, mod_type: ModType, db: ModDatabase, config: AppConfig,
                 extra_types: list = None, parent=None):
        meta = _TYPE_META[mod_type]
        super().__init__(
            f"{meta['icon']}  {meta['label']}",
            meta["desc"],
            parent=parent,
        )
        self.mod_type = mod_type
        self.extra_types: list = list(extra_types or [])
        self.db = db
        self.config = config
        self.manager = ModManager(db)
        self._state_persistence_enabled = False
        self._library_serials_cache_path = ""
        self._library_serials_cache = frozenset()
        self._issue_state_cache = None
        self._shown_mod_ids = ()
        self._workspace_widgets = {}
        self._active_profile_cache = ""
        self._mod_table = None
        self._table_rendering = False
        self._selected_mod_ids = set()
        self._active_selected_mod_id = ""
        self._batch_busy = False
        self._batch_retry_states = {}
        self._update_checker = None
        self._update_results_ready.connect(self._show_update_results)
        self._build()

    def _all_mods(self) -> list:
        """Return all mods for the primary type and any extra types, deduped by id."""
        seen: set = set()
        result = []
        for mt in [self.mod_type] + self.extra_types:
            for m in self.db.by_type(mt):
                if m.id not in seen:
                    seen.add(m.id)
                    result.append(m)
        return result


    # ------------------------------------------------------------------
    # Build
    # ------------------------------------------------------------------

    def _build(self):
        content = self._content_layout

        # ---- Toolbar ----
        toolbar = QHBoxLayout()
        toolbar.setSpacing(8)

        # Search
        self._search = QLineEdit()
        self._search.setPlaceholderText("Search mods, games, authors, tags, or files…")
        self._search.setAccessibleName("Search installed mods")
        self._search.setClearButtonEnabled(True)
        self._search.setToolTip(MOD_SEARCH_HELP)
        self._search.setObjectName("search_bar")
        self._search.textChanged.connect(self._apply_filter)
        toolbar.addWidget(self._search, 1)

        # Sort
        self._sort_combo = QComboBox()
        self._sort_combo.addItems([
            "Name ↑", "Name ↓", "Priority ↑", "Priority ↓ · highest wins", "Size",
        ])
        self._sort_combo.currentIndexChanged.connect(self._apply_filter)
        toolbar.addWidget(self._sort_combo)

        # Import button
        import_btn = QPushButton("➕ Import")
        import_btn.setObjectName("primary_btn")
        import_btn.clicked.connect(self._import_mod)
        toolbar.addWidget(import_btn)

        # Conflicts button
        conflict_btn = QPushButton("⚠ Conflicts")
        conflict_btn.clicked.connect(self._show_conflicts)
        toolbar.addWidget(conflict_btn)

        # Check for Updates button
        updates_btn = QPushButton("🔔 Updates")
        updates_btn.setToolTip("Check for updates for mods that have a GitHub source URL")
        updates_btn.clicked.connect(self._check_updates)
        self._updates_btn = updates_btn
        toolbar.addWidget(updates_btn)

        # PNACH Code Builder button — only visible on PNACH panel
        if self.mod_type == ModType.PNACH:
            builder_btn = QPushButton("🧩 Build from DB")
            builder_btn.setToolTip(
                "Open the PNACH Code Builder — select effects from the known-address\n"
                "database for your game and generate a merged .pnach file"
            )
            builder_btn.setObjectName("primary_btn")
            builder_btn.clicked.connect(self._open_code_builder)
            toolbar.addWidget(builder_btn)

        content.addLayout(toolbar)
        search_hint = QLabel(MOD_SEARCH_HINT)
        search_hint.setWordWrap(True)
        search_hint.setToolTip(MOD_SEARCH_HELP)
        content.addWidget(search_hint)

        # ---- Author + library filter row ----
        author_row = QHBoxLayout()
        author_row.setSpacing(6)

        author_label = QLabel("👤 Author:")
        author_label.setStyleSheet("color: #7070a0; font-size: 12px;")
        author_row.addWidget(author_label)

        self._author_filter = QComboBox()
        self._author_filter.setMinimumWidth(160)
        self._author_filter.addItem("All Authors", "")
        self._author_filter.currentIndexChanged.connect(self._apply_filter)
        author_row.addWidget(self._author_filter)

        self._category_filter = QComboBox()
        self._category_filter.setMinimumWidth(120)
        self._category_filter.addItem("All Categories", "")
        self._category_filter.setAccessibleName("Filter mods by category")
        self._category_filter.currentIndexChanged.connect(self._apply_filter)
        author_row.addWidget(self._category_filter)

        self._favorites_only = QCheckBox("★ Favorites")
        self._favorites_only.setToolTip("Show only mods marked as favorites.")
        self._favorites_only.stateChanged.connect(self._apply_filter)
        author_row.addWidget(self._favorites_only)

        refresh_authors_btn = QPushButton("↺")
        refresh_authors_btn.setFixedWidth(28)
        refresh_authors_btn.setToolTip("Refresh author list")
        refresh_authors_btn.clicked.connect(self._refresh_author_filter)
        author_row.addWidget(refresh_authors_btn)

        # Game library filter — only show mods for games you own
        self._library_filter_check = QCheckBox("🎮 My Library Only")
        self._library_filter_check.setStyleSheet("color: #80b0ff; font-size: 12px;")
        self._library_filter_check.stateChanged.connect(self._apply_filter)
        author_row.addWidget(self._library_filter_check)

        self._status_filter = QComboBox()
        for label, value in _STATUS_FILTERS:
            if value == "shadowed" and self.mod_type != ModType.TEXTURE_PACK:
                continue
            if value == "code_issues" and not any(
                mt in (ModType.PNACH, ModType.CHEAT) for mt in [self.mod_type] + self.extra_types
            ):
                continue
            self._status_filter.addItem(label, value)
        self._status_filter.setAccessibleName("Filter mods by status")
        self._status_filter.setToolTip(
            "Narrow this list by enabled state or detected issues.\n"
            "Code checks cover enabled PNACH/cheat mods only.\n"
            "Enable All and Disable All still affect every mod in this panel."
        )
        self._status_filter.currentIndexChanged.connect(self._apply_filter)
        author_row.addWidget(self._status_filter)

        author_row.addStretch()
        content.addLayout(author_row)

        # ---- Enable-all / Disable-all ----
        batch_row = QHBoxLayout()
        batch_row.addWidget(QLabel("All mods in this panel:"))
        enable_all = QPushButton("✅ Enable All")
        enable_all.setObjectName("success_btn")
        enable_all.clicked.connect(self._enable_all)
        self._enable_all_btn = enable_all
        batch_row.addWidget(enable_all)
        disable_all = QPushButton("🚫 Disable All")
        disable_all.clicked.connect(self._disable_all)
        self._disable_all_btn = disable_all
        batch_row.addWidget(disable_all)
        batch_row.addStretch()

        clear_filters = QPushButton("✖ Clear Filters")
        clear_filters.setToolTip("Reset search, sort, author, library, and status filters")
        clear_filters.clicked.connect(self._clear_filters)
        batch_row.addWidget(clear_filters)

        # Status / conflict label — acts as a clickable link when conflicts exist
        # Issue #20: placed on its own row below the toolbar to avoid triggering a scrollbar
        self._count_lbl = QPushButton("")
        self._count_lbl.setFlat(True)
        self._count_lbl.setStyleSheet("color: #7070a0; font-size: 12px; text-align: left; border: none;")
        self._count_lbl.setCursor(Qt.CursorShape.ArrowCursor)
        self._count_lbl.clicked.connect(self._on_count_lbl_clicked)
        content.addLayout(batch_row)
        shown_row = QHBoxLayout()
        shown_row.addWidget(QLabel("Shown results only:"))
        self._enable_shown_btn = QPushButton("Enable Shown")
        self._enable_shown_btn.setToolTip("Enable only disabled mods matching the current search and filters.")
        self._enable_shown_btn.clicked.connect(lambda: self._set_batch_enabled(True, shown=True))
        shown_row.addWidget(self._enable_shown_btn)
        self._disable_shown_btn = QPushButton("Disable Shown")
        self._disable_shown_btn.setToolTip("Disable only enabled mods matching the current search and filters.")
        self._disable_shown_btn.clicked.connect(lambda: self._set_batch_enabled(False, shown=True))
        shown_row.addWidget(self._disable_shown_btn)
        shown_row.addStretch()
        content.addLayout(shown_row)
        self._batch_feedback = QTextEdit()
        self._batch_feedback.setReadOnly(True)
        self._batch_feedback.setAccessibleName("Batch action result")
        self._batch_feedback.setMaximumHeight(100)
        self._batch_feedback.hide()
        content.addWidget(self._batch_feedback)
        recovery_row = QHBoxLayout()
        self._batch_retry_btn = QPushButton("Retry Batch")
        self._batch_retry_btn.setToolTip(
            "Review and retry the original batch, not the current filtered results. "
            "Already-saved enabled flags are reconciled again."
        )
        self._batch_retry_btn.clicked.connect(self._retry_batch)
        self._batch_retry_btn.hide()
        recovery_row.addWidget(self._batch_retry_btn)
        self._batch_dismiss_btn = QPushButton("Dismiss Result")
        self._batch_dismiss_btn.setToolTip(
            "Hide this result and forget its retry snapshot. This does not undo saved flags or file changes."
        )
        self._batch_dismiss_btn.clicked.connect(self._dismiss_batch_result)
        self._batch_dismiss_btn.hide()
        recovery_row.addWidget(self._batch_dismiss_btn)
        recovery_row.addStretch()
        content.addLayout(recovery_row)
        content.addWidget(self._count_lbl)

        # ---- PCSX2 guidance banner (texture / pnach / cheat panels only) ----
        if self.mod_type in (ModType.TEXTURE_PACK, ModType.PNACH, ModType.CHEAT):
            self._guidance_banner = self._make_guidance_banner()
            content.addWidget(self._guidance_banner)

        # ---- Compact table workspace ----
        self._build_mod_table()
        self._workspace_splitter = QSplitter(Qt.Orientation.Horizontal)
        self._workspace_splitter.setObjectName("mod_workspace_splitter")
        self._workspace_splitter.addWidget(self._mod_table)
        self._inspector = self._build_mod_inspector()
        self._workspace_splitter.addWidget(self._inspector)
        self._workspace_splitter.setStretchFactor(0, 4)
        self._workspace_splitter.setStretchFactor(1, 1)
        self._workspace_splitter.setCollapsible(0, False)
        self._workspace_splitter.setCollapsible(1, True)
        self._workspace_splitter.setSizes([760, 300])
        state = _mod_panel_state_bucket(self.config, self.mod_type)
        saved_sizes = state.get("workspace_splitter_sizes", [])
        if isinstance(saved_sizes, list) and len(saved_sizes) == 2 and all(
            type(size) is int and size > 0 for size in saved_sizes
        ):
            self._workspace_splitter.setSizes(saved_sizes)
        if state.get("inspector_collapsed") is True:
            self._saved_inspector_sizes = (
                saved_sizes if isinstance(saved_sizes, list) and len(saved_sizes) == 2
                and all(type(size) is int and size > 0 for size in saved_sizes)
                else [760, 300]
            )
            self._workspace_splitter.setSizes([1, 0])
        self._workspace_splitter.splitterMoved.connect(self._save_workspace_layout)
        content.addWidget(self._workspace_splitter, 1)

        self._priority_hint = QLabel("Priority order: highest wins and appears first. Drag rows to reorder.")
        self._priority_hint.setWordWrap(True)
        self._priority_hint.setStyleSheet("color:#8094b8; font-size:11px;")
        content.insertWidget(content.indexOf(self._workspace_splitter), self._priority_hint)
        priority_actions = QHBoxLayout()
        self._selection_count = QLabel("Select with ⠿; Ctrl-click adds/removes")
        self._selection_count.setStyleSheet("color:#8291ae; font-size:11px;")
        priority_actions.addWidget(self._selection_count, 1)
        self._move_top_btn = QPushButton("Move selected to top")
        self._move_top_btn.clicked.connect(lambda: self._move_selected_priority("top"))
        self._move_bottom_btn = QPushButton("Move selected to bottom")
        self._move_bottom_btn.clicked.connect(lambda: self._move_selected_priority("bottom"))
        self._move_position_btn = QPushButton("Move to position…")
        self._move_position_btn.setToolTip("Place selected mods at a specific priority rank.")
        self._move_position_btn.clicked.connect(self._prompt_selected_priority)
        self._priority_menu_btn = QPushButton("Priority actions ▾")
        self._priority_menu_btn.clicked.connect(self._show_priority_menu)
        priority_actions.addWidget(self._priority_menu_btn)
        self._inspector_toggle_btn = QPushButton("Hide inspector")
        self._inspector_toggle_btn.setCheckable(True)
        if state.get("inspector_collapsed") is True:
            self._inspector_toggle_btn.setChecked(True)
            self._inspector_toggle_btn.setText("Show inspector")
        self._inspector_toggle_btn.clicked.connect(self._toggle_inspector)
        priority_actions.addWidget(self._inspector_toggle_btn)
        content.insertLayout(content.indexOf(self._workspace_splitter), priority_actions)

        group_actions = QHBoxLayout()
        self._active_profile_lbl = QLabel("Profile: loading…")
        self._active_profile_lbl.setObjectName("active_profile_indicator")
        self._active_profile_lbl.setToolTip("The active mod profile controls enabled states, priorities, and texture choices.")
        group_actions.addWidget(self._active_profile_lbl)
        group_actions.addStretch(1)
        group_actions.addWidget(QLabel("Groups:"))
        self._group_target_combo = QComboBox()
        self._group_target_combo.setAccessibleName("Target mod group")
        self._group_target_combo.setMinimumWidth(120)
        self._group_target_combo.currentIndexChanged.connect(self._update_group_action_state)
        group_actions.addWidget(self._group_target_combo)
        self._create_group_btn = QPushButton("New group")
        self._create_group_btn.clicked.connect(self._prompt_create_group)
        group_actions.addWidget(self._create_group_btn)
        self._rename_group_btn = QPushButton("Rename")
        self._rename_group_btn.clicked.connect(self._prompt_rename_group)
        self._move_group_up_btn = QPushButton("Group ↑")
        self._move_group_up_btn.setToolTip("Move the selected visual group earlier; mod priorities are unchanged.")
        self._move_group_up_btn.clicked.connect(lambda: self._move_group(-1))
        self._move_group_down_btn = QPushButton("Group ↓")
        self._move_group_down_btn.setToolTip("Move the selected visual group later; mod priorities are unchanged.")
        self._move_group_down_btn.clicked.connect(lambda: self._move_group(1))
        self._remove_group_btn = QPushButton("Remove")
        self._remove_group_btn.clicked.connect(self._remove_selected_group)
        self._assign_group_btn = QPushButton("Move selected")
        self._assign_group_btn.setToolTip(
            "Move selected mods into the chosen visual group; deployment priority is unchanged."
        )
        self._assign_group_btn.clicked.connect(self._assign_selected_group)
        self._group_menu_btn = QPushButton("Group actions ▾")
        self._group_menu_btn.clicked.connect(self._show_group_menu)
        group_actions.addWidget(self._group_menu_btn)
        self._columns_btn = QPushButton("Columns")
        self._columns_btn.setToolTip("Choose visible columns; drag headers to rearrange.")
        self._columns_btn.clicked.connect(self._show_column_menu)
        group_actions.addWidget(self._columns_btn)
        content.insertLayout(content.indexOf(self._workspace_splitter), group_actions)

        # Apply mode-aware tooltips to toolbar buttons (issue #31)
        self._apply_panel_tooltips(import_btn, conflict_btn, enable_all, disable_all)

        self._refresh_author_filter()
        self._refresh_category_filter()
        self._refresh_group_controls()
        self._restore_filter_state()
        self.refresh()
        self._state_persistence_enabled = True

    def _build_mod_table(self):
        from PyQt6.QtCore import QMimeData, pyqtSignal
        from PyQt6.QtWidgets import QAbstractItemView, QHeaderView, QTableWidget, QTableWidgetItem

        class _PriorityTable(QTableWidget):
            reorder_requested = pyqtSignal(object, str)

            def mimeData(self, items):
                mime = QMimeData()
                ids = []
                for index in self.selectionModel().selectedRows():
                    item = self.item(index.row(), 0)
                    mod_id = item.data(Qt.ItemDataRole.UserRole) if item else None
                    if mod_id and mod_id not in ids:
                        ids.append(mod_id)
                mime.setData("application/x-ps2-mod-ids", "\n".join(ids).encode("utf-8"))
                return mime

            def dropEvent(self, event):
                if not event.mimeData().hasFormat("application/x-ps2-mod-ids"):
                    event.ignore()
                    return
                target = self.itemAt(event.position().toPoint())
                target_id = target.data(Qt.ItemDataRole.UserRole) if target else None
                if not target_id:
                    event.ignore()
                    return
                try:
                    source_ids = bytes(
                        event.mimeData().data("application/x-ps2-mod-ids")
                    ).decode("utf-8").splitlines()
                except UnicodeError:
                    event.ignore()
                    return
                source_ids = [value for value in source_ids if value]
                if source_ids:
                    self.reorder_requested.emit(source_ids, target_id)
                    event.acceptProposedAction()
                else:
                    event.ignore()

        columns = (
            ("enabled", "On", 36),
            ("name", "Mod", 125),
            ("game", "Game", 90),
            ("priority", "Priority ↓", 62),
            ("conflict", "Conflicts", 82),
            ("deployment", "Deploy", 96),
            ("version", "Version", 55),
            ("author", "Author", 80),
            ("category", "Category", 76),
            ("files", "Files", 40),
        )
        self._table_columns = columns
        table = _PriorityTable(0, len(columns))
        table.setObjectName("mod_priority_table")
        table.setAccessibleName("Installed mods and deployment priorities")
        table.setHorizontalHeaderLabels([column[1] for column in columns])
        table.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        table.setSelectionMode(QAbstractItemView.SelectionMode.ExtendedSelection)
        table.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        table.setAlternatingRowColors(True)
        table.setShowGrid(False)
        table.setWordWrap(False)
        table.verticalHeader().setVisible(False)
        header = table.horizontalHeader()
        header.setSectionsMovable(True)
        header.setSectionResizeMode(QHeaderView.ResizeMode.Interactive)
        header.setStretchLastSection(False)
        table.setHorizontalScrollMode(QAbstractItemView.ScrollMode.ScrollPerPixel)
        table.setVerticalScrollMode(QAbstractItemView.ScrollMode.ScrollPerPixel)
        table.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
        table.customContextMenuRequested.connect(self._show_mod_context_menu)
        table.itemChanged.connect(self._on_table_item_changed)
        table.currentCellChanged.connect(self._on_table_current_changed)
        table.cellClicked.connect(self._on_table_cell_clicked)
        table.cellDoubleClicked.connect(self._on_table_double_clicked)
        table.reorder_requested.connect(self._on_table_reorder)
        table.horizontalHeader().sectionResized.connect(self._save_table_layout)
        table.horizontalHeader().sectionMoved.connect(self._save_table_layout)
        table.setDragEnabled(True)
        table.setAcceptDrops(True)
        table.setDropIndicatorShown(True)
        table.setDragDropMode(QAbstractItemView.DragDropMode.DragDrop)
        table.verticalHeader().setDefaultSectionSize(28)
        self._apply_saved_table_layout(table, columns)
        self._mod_table = table
        table.selectionModel().selectionChanged.connect(self._on_table_selection_changed)

    def _apply_saved_table_layout(self, table, columns):
        from PyQt6.QtWidgets import QHeaderView

        state = _mod_panel_state_bucket(self.config, self.mod_type)
        raw_widths = state.get("table_column_widths", {})
        if isinstance(raw_widths, dict):
            for index, (key, _title, default_width) in enumerate(columns):
                width = raw_widths.get(key, default_width)
                if type(width) is int and 36 <= width <= 1200:
                    table.setColumnWidth(index, width)
                else:
                    table.setColumnWidth(index, default_width)
        raw_order = state.get("table_column_order", [])
        keys = [column[0] for column in columns]
        if (
            isinstance(raw_order, list) and len(raw_order) == len(keys)
            and set(raw_order) == set(keys)
        ):
            header = table.horizontalHeader()
            for visual, key in enumerate(raw_order):
                logical = keys.index(key)
                current = header.visualIndex(logical)
                if current != visual:
                    header.moveSection(current, visual)
        raw_visible = state.get("table_visible_columns")
        if isinstance(raw_visible, list):
            visible = {key for key in raw_visible if key in keys}
            visible.add("name")
            for index, (key, _title, _width) in enumerate(columns):
                table.setColumnHidden(index, key not in visible)

    def _table_layout_payload(self):
        table = self.__dict__.get("_mod_table")
        columns = self.__dict__.get("_table_columns")
        if table is None or not columns:
            return None
        header = table.horizontalHeader()
        return {
            "table_column_widths": {
                key: table.columnWidth(index)
                for index, (key, _title, _width) in enumerate(columns)
            },
            "table_column_order": [
                key for logical in sorted(
                    range(len(columns)), key=header.visualIndex,
                ) for key, _title, _width in [columns[logical]]
            ],
            "table_visible_columns": [
                key for index, (key, _title, _width) in enumerate(columns)
                if not table.isColumnHidden(index)
            ],
        }

    def _save_table_layout(self, *_args):
        if not self.__dict__.get("_state_persistence_enabled", False):
            return
        payload = self._table_layout_payload()
        if payload is None:
            return
        _mod_panel_state_bucket(self.config, self.mod_type).update(payload)
        _save_mod_panel_config(self.config, "saving mod table layout")

    def _show_column_menu(self):
        from PyQt6.QtWidgets import QMenu
        menu = QMenu(self)
        for index, (key, title, _width) in enumerate(self._table_columns):
            action = menu.addAction(title)
            action.setCheckable(True)
            action.setChecked(not self._mod_table.isColumnHidden(index))
            action.setEnabled(key != "name")
            action.toggled.connect(
                lambda visible, col=index, name=key: self._set_table_column_visible(col, name, visible)
            )
        menu.exec(self._columns_btn.mapToGlobal(self._columns_btn.rect().bottomLeft()))

    def _show_priority_menu(self):
        from PyQt6.QtWidgets import QMenu
        menu = QMenu(self)
        actions = [
            menu.addAction("Move selected to top"),
            menu.addAction("Move selected to bottom"),
            menu.addAction("Move to specific position…"),
        ]
        for action, button in zip(actions, (
            self._move_top_btn, self._move_bottom_btn, self._move_position_btn,
        )):
            action.setEnabled(button.isEnabled())
        chosen = menu.exec(
            self._priority_menu_btn.mapToGlobal(self._priority_menu_btn.rect().bottomLeft())
        )
        if chosen is actions[0]:
            self._move_selected_priority("top")
        elif chosen is actions[1]:
            self._move_selected_priority("bottom")
        elif chosen is actions[2]:
            self._prompt_selected_priority()

    def _show_group_menu(self):
        from PyQt6.QtWidgets import QMenu
        menu = QMenu(self)
        rename = menu.addAction("Rename selected group")
        rename.setEnabled(self._rename_group_btn.isEnabled())
        move_group = menu.addMenu("Reorder selected group")
        move_up = move_group.addAction("Move group earlier")
        move_up.setEnabled(self._move_group_up_btn.isEnabled())
        move_down = move_group.addAction("Move group later")
        move_down.setEnabled(self._move_group_down_btn.isEnabled())
        menu.addSeparator()
        assign = menu.addAction("Move selected mods to chosen group")
        assign.setEnabled(self._assign_group_btn.isEnabled())
        remove = menu.addAction("Remove selected group")
        remove.setEnabled(self._remove_group_btn.isEnabled())
        chosen = menu.exec(
            self._group_menu_btn.mapToGlobal(self._group_menu_btn.rect().bottomLeft())
        )
        if chosen is rename:
            self._prompt_rename_group()
        elif chosen is move_up:
            self._move_group(-1)
        elif chosen is move_down:
            self._move_group(1)
        elif chosen is assign:
            self._assign_selected_group()
        elif chosen is remove:
            self._remove_selected_group()

    def _set_table_column_visible(self, index, key, visible):
        if key == "name":
            visible = True
        self._mod_table.setColumnHidden(index, not visible)
        self._save_table_layout()

    def _toggle_inspector(self, collapsed):
        if collapsed:
            self._saved_inspector_sizes = self._workspace_splitter.sizes()
            if len(self._saved_inspector_sizes) == 2 and all(self._saved_inspector_sizes):
                _mod_panel_state_bucket(self.config, self.mod_type)[
                    "workspace_splitter_sizes"
                ] = list(self._saved_inspector_sizes)
            self._workspace_splitter.setSizes([1, 0])
            self._inspector_toggle_btn.setText("Show inspector")
        else:
            sizes = getattr(self, "_saved_inspector_sizes", [760, 300])
            self._workspace_splitter.setSizes(sizes)
            self._inspector_toggle_btn.setText("Hide inspector")
        state = _mod_panel_state_bucket(self.config, self.mod_type)
        state["inspector_collapsed"] = bool(collapsed)
        _save_mod_panel_config(self.config, "toggling the mod inspector")

    def _active_profile_name(self):
        if self._active_profile_cache:
            return self._active_profile_cache
        try:
            from src.core.config_manager import PROFILES_FILE
            from src.core.mod_profile import ModProfileManager
            profile = ModProfileManager(str(PROFILES_FILE)).get_active()
            self._active_profile_cache = profile.name if profile else "Default"
        except Exception as exc:
            logger.warning("Could not read the active mod profile: %s", exc)
            self._active_profile_cache = "Profile unavailable"
        return self._active_profile_cache

    def _show_mod_context_menu(self, position):
        from PyQt6.QtWidgets import QMenu
        row = self._mod_table.rowAt(position.y())
        if row >= 0:
            item = self._mod_table.item(row, 0)
            mod_id = item.data(Qt.ItemDataRole.UserRole) if item else None
            if mod_id and row not in {idx.row() for idx in self._mod_table.selectionModel().selectedRows()}:
                self._mod_table.selectRow(row)
        ids = self._selected_table_mod_ids()
        if not ids:
            return
        menu = QMenu(self)
        enable = menu.addAction("Enable selected")
        disable = menu.addAction("Disable selected")
        menu.addSeparator()
        details = menu.addAction("Open details")
        browse = menu.addAction("Browse textures")
        conflicts = menu.addAction("Review conflicts")
        favorite = menu.addAction("Toggle favorite")
        menu.addSeparator()
        top = menu.addAction("Move selected to top")
        bottom = menu.addAction("Move selected to bottom")
        assign = menu.addMenu("Move selected to group")
        group_action = assign.addAction("Ungrouped")
        group_action.setData("")
        _state, groups, _assignments, _collapsed = self._group_state()
        for group in groups:
            action = assign.addAction(group)
            action.setData(group)
        remove = menu.addAction("Uninstall selected…")
        remove.setEnabled(len(ids) == 1)
        selected = menu.exec(self._mod_table.viewport().mapToGlobal(position))
        if selected == enable:
            self._run_batch({mid: True for mid in ids}, "Enable selected table rows")
        elif selected == disable:
            self._run_batch({mid: False for mid in ids}, "Disable selected table rows")
        elif selected == details and len(ids) == 1:
            self._on_details(ids[0])
        elif selected == browse and len(ids) == 1:
            self._browse_textures(ids[0])
        elif selected == conflicts:
            self._show_conflicts()
        elif selected == favorite:
            for mod_id in ids:
                mod = self.db.get(mod_id)
                if mod:
                    self._set_favorite(mod_id, not mod.favorite)
        elif selected == top and self._can_reorder_visible():
            self._selected_mod_ids = set(ids)
            self._move_selected_priority("top")
        elif selected == bottom and self._can_reorder_visible():
            self._selected_mod_ids = set(ids)
            self._move_selected_priority("bottom")
        elif selected in assign.actions():
            target = selected.data() or ""
            combo = self._group_target_combo
            index = combo.findData(target)
            if index >= 0:
                combo.setCurrentIndex(index)
                self._selected_mod_ids = set(ids)
                self._assign_selected_group()
        elif selected == remove:
            for mod_id in ids:
                self._on_remove(mod_id)

    def _selected_table_mod_ids(self):
        ids = []
        if self._mod_table is None:
            return ids
        for index in self._mod_table.selectionModel().selectedRows():
            item = self._mod_table.item(index.row(), 0)
            mod_id = item.data(Qt.ItemDataRole.UserRole) if item else None
            if mod_id and mod_id not in ids:
                ids.append(mod_id)
        return ids

    def _on_table_item_changed(self, item):
        if self._table_rendering or item.column() != 0:
            return
        mod_id = item.data(Qt.ItemDataRole.UserRole)
        if mod_id:
            self._on_toggle(
                mod_id,
                item.checkState() == Qt.CheckState.Checked,
            )

    def _on_table_current_changed(self, row, _column, _previous_row, _previous_column):
        if self._table_rendering or row < 0:
            return
        item = self._mod_table.item(row, 0)
        mod_id = item.data(Qt.ItemDataRole.UserRole) if item else None
        if not mod_id:
            return
        self._active_selected_mod_id = mod_id
        self._selected_mod_ids = set(self._selected_table_mod_ids())
        if mod_id not in self._selected_mod_ids:
            self._selected_mod_ids.add(mod_id)
        self._update_mod_inspector()
        self._update_priority_controls()

    def _on_table_selection_changed(self, *_args):
        if self._table_rendering or self._mod_table is None:
            return
        self._selected_mod_ids = set(self._selected_table_mod_ids())
        current = self._mod_table.currentRow()
        item = self._mod_table.item(current, 0) if current >= 0 else None
        mod_id = item.data(Qt.ItemDataRole.UserRole) if item else None
        if mod_id:
            self._active_selected_mod_id = mod_id
            self._update_mod_inspector()
        self._update_priority_controls()

    def _on_table_cell_clicked(self, row, _column):
        item = self._mod_table.item(row, 0)
        if item and item.data(Qt.ItemDataRole.UserRole + 1) == "group":
            group = item.data(Qt.ItemDataRole.UserRole + 2)
            self._toggle_group_collapsed(group)

    def _on_table_double_clicked(self, row, _column):
        item = self._mod_table.item(row, 0)
        mod_id = item.data(Qt.ItemDataRole.UserRole) if item else None
        if mod_id:
            self._on_details(mod_id)

    def _table_conflict_text(self, mod, conflicts, mods_by_id, stable_order):
        wins = losses = manual = 0
        for conflict in conflicts:
            if mod.id not in (conflict.mod_a_id, conflict.mod_b_id):
                continue
            other_id = conflict.mod_b_id if conflict.mod_a_id == mod.id else conflict.mod_a_id
            other = mods_by_id.get(other_id)
            if other is None:
                continue
            for relative_path in conflict.conflicting_files:
                preferred = None
                if mod.mod_type == ModType.TEXTURE_PACK:
                    try:
                        candidate = self.manager.get_texture_winner(relative_path)
                    except (TypeError, ValueError):
                        candidate = None
                    if candidate in (mod.id, other.id) and other.enabled and mod.enabled:
                        preferred = candidate
                        if candidate == mod.id:
                            manual += 1
                winner = preferred or max(
                    (mod, other),
                    key=lambda item: (item.priority, -stable_order.get(item.id, 0)),
                ).id
                if winner == mod.id:
                    wins += 1
                else:
                    losses += 1
        if not wins and not losses:
            return "—"
        parts = []
        if wins:
            parts.append(f"{'Manual ' if manual else ''}wins {wins}")
        if losses:
            parts.append(f"overridden {losses}")
        return " · ".join(parts)

    def _table_conflict_tooltip(self, mod, conflicts, mods_by_id, stable_order):
        counts = {}
        for conflict in conflicts:
            if mod.id not in (conflict.mod_a_id, conflict.mod_b_id):
                continue
            other_id = conflict.mod_b_id if conflict.mod_a_id == mod.id else conflict.mod_a_id
            other = mods_by_id.get(other_id)
            if other is None or not mod.enabled or not other.enabled:
                continue
            for relative_path in conflict.conflicting_files:
                preferred = None
                if mod.mod_type == ModType.TEXTURE_PACK:
                    try:
                        candidate = self.manager.get_texture_winner(relative_path)
                    except (TypeError, ValueError):
                        candidate = None
                    if candidate in (mod.id, other.id):
                        preferred = candidate
                winner = preferred or max(
                    (mod, other),
                    key=lambda item: (item.priority, -stable_order.get(item.id, 0)),
                ).id
                role = "wins against" if winner == mod.id else "overridden by"
                key = (role, other.name, other.priority)
                counts[key] = counts.get(key, 0) + 1
        if not counts:
            return "Conflicts are resolved by manual texture choices or mod priority."
        return "Conflict providers (files):\n" + "\n".join(
            f"{role} {name} (priority {priority}): {count}"
            for (role, name, priority), count in sorted(counts.items())
        )

    def _populate_mod_table(
        self, mods, all_mods, conflicts, conflicting_ids, shadowed_ids,
        pnach_validation, stable_order,
    ):
        from PyQt6.QtGui import QColor
        from PyQt6.QtWidgets import QTableWidgetItem

        table = self._mod_table
        vertical_scroll = table.verticalScrollBar().value()
        self._table_rendering = True
        selected = set(self._selected_mod_ids)
        current_id = self._active_selected_mod_id
        table.blockSignals(True)
        table.setSortingEnabled(False)
        table.clearContents()
        table.setRowCount(0)
        self._workspace_widgets = {}
        mods_by_id = {mod.id: mod for mod in all_mods}
        _state, groups, assignments, collapsed = self._group_state()
        group_specs = []
        if groups:
            grouped = {group: [] for group in groups}
            grouped["Ungrouped"] = []
            for mod in mods:
                grouped.get(assignments.get(mod.id, "Ungrouped"), grouped["Ungrouped"]).append(mod)
            group_specs = [
                (group, grouped[group])
                for group in groups + ["Ungrouped"]
                if grouped[group] or group in groups
            ]
        else:
            group_specs = [("", mods)]
        for group, group_mods in group_specs:
            if group:
                row = table.rowCount()
                table.insertRow(row)
                item = QTableWidgetItem(
                    f"{'▸' if group in collapsed else '▾'}  {group}  ·  {len(group_mods)}"
                )
                item.setData(Qt.ItemDataRole.UserRole + 1, "group")
                item.setData(Qt.ItemDataRole.UserRole + 2, group)
                item.setFlags(Qt.ItemFlag.ItemIsEnabled)
                item.setToolTip("Click to collapse or expand this visual group.")
                table.setItem(row, 0, item)
                table.setSpan(row, 0, 1, len(self._table_columns))
                table.setRowHeight(row, 25)
                if group in collapsed:
                    continue
            for mod in group_mods:
                row = table.rowCount()
                table.insertRow(row)
                conflict_text = self._table_conflict_text(
                    mod, conflicts, mods_by_id, stable_order,
                )
                if mod.discovered:
                    deployment = "Detected"
                elif not mod.enabled:
                    deployment = "Disabled"
                elif mod.deployed_files:
                    deployment = f"Managed · {len(mod.deployed_files)}"
                else:
                    deployment = "Enabled · unverified"
                game_title = lookup_game_title(mod.game_id) if mod.game_id else ""
                values = [
                    ("✓" if mod.enabled else "○"),
                    f"{'★ ' if mod.favorite else ''}{mod.name}",
                    game_title or mod.game_id or "Unassigned",
                    str(mod.priority),
                    conflict_text,
                    deployment,
                    mod.version or "—",
                    mod.author or "Unknown",
                    mod.category or "—",
                    str(len(mod.files)),
                ]
                for column, value in enumerate(values):
                    item = QTableWidgetItem(value)
                    item.setData(Qt.ItemDataRole.UserRole, mod.id)
                    item.setFlags(
                        Qt.ItemFlag.ItemIsEnabled | Qt.ItemFlag.ItemIsSelectable
                    )
                    if column == 0:
                        item.setText("")
                        item.setCheckState(
                            Qt.CheckState.Checked if mod.enabled else Qt.CheckState.Unchecked
                        )
                        item.setFlags(
                            item.flags() | Qt.ItemFlag.ItemIsUserCheckable
                        )
                        item.setToolTip("Enable or disable this mod through normal deployment.")
                    elif column == 1:
                        item.setToolTip(mod.description or mod.name)
                    elif column == 2 and mod.game_id:
                        item.setToolTip(f"{game_title or 'Unknown game'} · {mod.game_id}")
                    elif column == 3:
                        item.setText(f"{mod.priority} ↓")
                        item.setToolTip("Higher priority wins; sorting other columns never changes load order.")
                    elif column == 4 and conflict_text != "—":
                        item.setForeground(QColor("#f0bd68" if "overridden" in conflict_text.lower() else "#7ad79c"))
                        item.setToolTip(self._table_conflict_tooltip(
                            mod, conflicts, mods_by_id, stable_order,
                        ))
                    elif column == 5:
                        item.setToolTip(
                            "Detected means not managed by the mod manager. Enabled without ownership records "
                            "is not represented as a successful deployment."
                        )
                    elif column == 9:
                        item.setText(str(len(mod.files)))
                    if not item.toolTip():
                        item.setToolTip(value)
                    table.setItem(row, column, item)
                table.setRowHeight(row, 29)
                self._workspace_widgets[mod.id] = row
        for row in range(table.rowCount()):
            item = table.item(row, 0)
            if item and item.data(Qt.ItemDataRole.UserRole) in selected:
                table.selectRow(row)
            if item and item.data(Qt.ItemDataRole.UserRole) == current_id:
                table.setCurrentCell(row, 1)
        table.blockSignals(False)
        self._table_rendering = False
        table.verticalScrollBar().setValue(vertical_scroll)
        if current_id in mods_by_id:
            self._active_selected_mod_id = current_id
        elif self._selected_mod_ids:
            self._active_selected_mod_id = next(iter(self._selected_mod_ids))
        self._selected_mod_ids = selected.intersection({mod.id for mod in all_mods})
        self._update_mod_inspector()

    def _on_table_reorder(self, source_ids, target_id):
        if not self._can_reorder_visible():
            self.emit_status("Clear filters and groups before changing deployment priority.")
            return
        self._selected_mod_ids = set(source_ids)
        order = list(self._shown_mod_ids)
        moving = [mod_id for mod_id in order if mod_id in self._selected_mod_ids]
        remaining = [mod_id for mod_id in order if mod_id not in self._selected_mod_ids]
        target_index = remaining.index(target_id) if target_id in remaining else len(remaining)
        self._apply_priority_order(remaining[:target_index] + moving + remaining[target_index:])

    def _build_mod_inspector(self):
        panel = QFrame()
        panel.setObjectName("mod_inspector")
        layout = QVBoxLayout(panel)
        layout.setContentsMargins(14, 12, 12, 12)
        layout.setSpacing(8)
        heading = QLabel("MOD INSPECTOR")
        heading.setStyleSheet("font-weight:bold; color:#8195bb; font-size:11px;")
        layout.addWidget(heading)
        self._inspector_name = QLabel("Select a mod")
        self._inspector_name.setWordWrap(True)
        self._inspector_name.setStyleSheet("font-weight:bold; font-size:16px;")
        layout.addWidget(self._inspector_name)
        self._inspector_meta = QLabel("Details, deployment state and texture conflicts appear here.")
        self._inspector_meta.setWordWrap(True)
        self._inspector_meta.setStyleSheet("color:#8e9bb2; font-size:11px;")
        layout.addWidget(self._inspector_meta)
        self._inspector_description = QLabel("")
        self._inspector_description.setWordWrap(True)
        self._inspector_description.setTextFormat(Qt.TextFormat.PlainText)
        self._inspector_description.setStyleSheet("color:#c2cad8;")
        layout.addWidget(self._inspector_description)
        layout.addSpacing(8)
        self._inspector_details_btn = QPushButton("Open full details")
        self._inspector_details_btn.clicked.connect(
            lambda: self._on_details(self._active_selected_mod_id)
        )
        layout.addWidget(self._inspector_details_btn)
        self._inspector_textures_btn = QPushButton("Browse textures")
        self._inspector_textures_btn.clicked.connect(
            lambda: self._browse_textures(self._active_selected_mod_id)
        )
        layout.addWidget(self._inspector_textures_btn)
        self._inspector_conflicts_btn = QPushButton("Review conflicts")
        self._inspector_conflicts_btn.clicked.connect(self._show_conflicts)
        layout.addWidget(self._inspector_conflicts_btn)
        layout.addStretch()
        return panel

    def _save_workspace_layout(self, *_):
        toggle = self.__dict__.get("_inspector_toggle_btn")
        if getattr(self, "_state_persistence_enabled", False) and (
            toggle is None or not toggle.isChecked()
        ):
            state = _mod_panel_state_bucket(self.config, self.mod_type)
            state["workspace_splitter_sizes"] = list(self._workspace_splitter.sizes())

    def _persist_workspace_layout(self):
        state = _mod_panel_state_bucket(self.config, self.mod_type)
        toggle = self.__dict__.get("_inspector_toggle_btn")
        sizes = list(self._workspace_splitter.sizes())
        if toggle is None or not toggle.isChecked():
            state["workspace_splitter_sizes"] = sizes
        _save_mod_panel_config(self.config, "saving mod workspace layout")

    def hideEvent(self, event):
        if getattr(self, "_state_persistence_enabled", False):
            self._persist_workspace_layout()
        super().hideEvent(event)

    def _update_mod_inspector(self):
        mod = self.db.get(self._active_selected_mod_id) if self._active_selected_mod_id else None
        if mod is None:
            self._inspector_name.setText("Select a mod")
            self._inspector_meta.setText("Details, deployment state and texture conflicts appear here.")
            self._inspector_description.setText("")
            self._inspector_details_btn.setEnabled(False)
            self._inspector_textures_btn.setEnabled(False)
            self._inspector_conflicts_btn.setEnabled(False)
            return
        self._inspector_name.setText(mod.name)
        self._inspector_meta.setText(
            "  •  ".join(part for part in (
                f"Priority {mod.priority} · higher wins",
                "Enabled" if mod.enabled else "Disabled",
                f"Version {mod.version}" if mod.version else "",
                f"By {mod.author}" if mod.author else "Author unknown",
                f"{len(mod.files)} files" if mod.files else "",
                f"Game {mod.game_id}" if mod.game_id else "",
            ) if part)
        )
        self._inspector_description.setText(mod.description or "No description provided.")
        is_texture = mod.mod_type == ModType.TEXTURE_PACK
        self._inspector_details_btn.setEnabled(True)
        self._inspector_textures_btn.setEnabled(is_texture)
        self._inspector_conflicts_btn.setEnabled(mod.id in self._issue_state()["conflicting_ids"])

    def _apply_panel_tooltips(
        self,
        import_btn: QPushButton,
        conflict_btn: QPushButton,
        enable_all: QPushButton,
        disable_all: QPushButton,
    ) -> None:
        """Set tooltip mode-aware tooltips on the panel toolbar buttons."""
        from src.ui.tooltips import get_tip as _tip
        _m = getattr(self.config, "tooltip_mode", "normal") if self.config else "normal"
        import_btn.setToolTip(_tip("import", _m))
        conflict_btn.setToolTip(_tip("conflicts", _m))
        enable_all.setToolTip(_tip("enable_all", _m))
        disable_all.setToolTip(_tip("disable_all", _m))
        if hasattr(self, "_library_filter_check"):
            self._library_filter_check.setToolTip(_tip("library_only", _m))

    # ------------------------------------------------------------------
    # Refresh
    # ------------------------------------------------------------------

    def refresh(self):
        self._invalidate_library_serial_cache()
        self._invalidate_issue_state_cache()
        self._active_profile_cache = ""
        self._refresh_author_filter()
        self._refresh_category_filter()
        self._refresh_group_controls()
        self._apply_filter()

    def focus_mod(self, mod_id: str) -> bool:
        """Filter this manager to a known mod and select its stable ID row."""
        mod = self.db.get(mod_id)
        if mod is None:
            return False
        self._search.setText(mod.name)
        self._apply_filter()
        row = self._workspace_widgets.get(mod_id)
        if isinstance(row, int) and self._mod_table.rowCount() > row:
            self._mod_table.setCurrentCell(row, 1)
            self._mod_table.selectRow(row)
            item = self._mod_table.item(row, 1)
            if item is not None:
                self._mod_table.scrollToItem(item)
            return True
        if row is not None:
            row.setFocus()
            return True
        return False

    def _invalidate_library_serial_cache(self) -> None:
        self._library_serials_cache_path = ""
        self._library_serials_cache = frozenset()

    def _invalidate_issue_state_cache(self) -> None:
        self._issue_state_cache = None

    def _issue_state(self) -> dict:
        cache = getattr(self, "_issue_state_cache", None)
        if isinstance(cache, dict):
            return cache

        conflicts = []
        for mt in [self.mod_type] + self.extra_types:
            try:
                conflicts.extend(self.manager.detect_conflicts(mt))
            except Exception as exc:
                logger.warning("Could not detect conflicts for %s: %s", mt.value, exc)

        pnach_conflicts = []
        for mt in [self.mod_type] + self.extra_types:
            if mt in (ModType.PNACH, ModType.CHEAT):
                try:
                    pnach_conflicts.extend(self.manager.detect_pnach_conflicts(mt))
                except Exception as exc:
                    logger.warning("Could not detect PNACH conflicts for %s: %s", mt.value, exc)

        conflicting_ids = set()
        for conflict in conflicts:
            conflicting_ids.add(conflict.mod_a_id)
            conflicting_ids.add(conflict.mod_b_id)
        for conflict in pnach_conflicts:
            conflicting_ids.update((conflict["mod_a_id"], conflict["mod_b_id"]))

        shadowed_ids: set = set()
        if self.mod_type == ModType.TEXTURE_PACK:
            try:
                shadowed_map = self.manager.detect_shadowed_mods(self.mod_type)
                shadowed_ids = set(shadowed_map.keys())
            except Exception as exc:
                logger.warning(
                    "Could not detect shadowed texture packs for %s: %s",
                    self.mod_type.value,
                    exc,
                )

        pnach_validation: dict = {}
        if any(mt in (ModType.PNACH, ModType.CHEAT) for mt in [self.mod_type] + self.extra_types):
            try:
                raw = self.manager.validate_all_pnach()
                for mid, issues in raw.items():
                    errors = sum(1 for iss in issues if iss.severity == "error")
                    warnings = sum(1 for iss in issues if iss.severity == "warning")
                    pnach_validation[mid] = {"errors": errors, "warnings": warnings}
            except Exception as exc:
                logger.warning("Could not validate PNACH status for %s: %s", self.mod_type.value, exc)

        cache = {
            "conflicts": conflicts,
            "pnach_conflicts": pnach_conflicts,
            "conflicting_ids": conflicting_ids,
            "shadowed_ids": shadowed_ids,
            "pnach_validation": pnach_validation,
        }
        self._issue_state_cache = cache
        return cache

    def _make_guidance_banner(self) -> QWidget:
        """Build a dismissable PCSX2 guidance banner for texture/pnach/cheat panels."""
        from src.core.pcsx2_layout import PCSX2_TEXTURES_HINT, PCSX2_CHEATS_HINT

        if self.mod_type == ModType.TEXTURE_PACK:
            hint = PCSX2_TEXTURES_HINT
            detail = (
                "Right-click the game → Properties → Graphics tab → "
                "tick <b>Load Textures</b>."
            )
        else:  # PNACH or CHEAT
            hint = PCSX2_CHEATS_HINT
            detail = (
                "Right-click the game → Properties → Patches tab → "
                "tick <b>Enable Cheats</b>."
            )

        banner = QFrame()
        banner.setObjectName("guidance_banner")
        banner.setStyleSheet(
            "QFrame#guidance_banner {"
            "  background: #1a2a1a; border: 1px solid #2a5a2a;"
            "  border-radius: 4px; margin: 2px 0;"
            "}"
        )
        row = QHBoxLayout(banner)
        row.setContentsMargins(10, 6, 6, 6)
        row.setSpacing(8)

        icon_lbl = QLabel("ℹ️")
        icon_lbl.setFixedWidth(20)
        row.addWidget(icon_lbl)

        text_col = QVBoxLayout()
        text_col.setSpacing(2)
        short_lbl = QLabel(hint)
        short_lbl.setWordWrap(True)
        short_lbl.setStyleSheet("color: #90d090; font-size: 11px;")
        text_col.addWidget(short_lbl)
        detail_lbl = QLabel(detail)
        detail_lbl.setWordWrap(True)
        detail_lbl.setStyleSheet("color: #60a060; font-size: 10px;")
        text_col.addWidget(detail_lbl)
        row.addLayout(text_col, 1)

        dismiss_btn = QPushButton("✕")
        dismiss_btn.setFixedSize(22, 22)
        dismiss_btn.setToolTip("Dismiss this hint")
        dismiss_btn.setAccessibleName("Dismiss hint")
        dismiss_btn.setAccessibleDescription("Hide this informational message")
        dismiss_btn.setStyleSheet(
            "QPushButton { background: transparent; color: #60a060; "
            "border: none; font-size: 12px; }"
            "QPushButton:hover { color: #a0d0a0; }"
        )
        dismiss_btn.clicked.connect(banner.hide)
        row.addWidget(dismiss_btn)

        return banner

    def _refresh_author_filter(self):
        """Rebuild the author dropdown from the current mod list."""
        current = self._author_filter.currentData() or ""
        _block_signals(self._author_filter, True)
        self._author_filter.clear()
        self._author_filter.addItem("All Authors", "")

        authors = sorted(
            {m.author for m in self._all_mods() if m.author and m.author != "Unknown"},
        )
        for a in authors:
            # Mark favorite authors with a heart
            is_fav = (
                hasattr(self, "config")
                and self.config
                and a in getattr(self.config, "favorite_authors", [])
            )
            label = f"❤ {a}" if is_fav else a
            self._author_filter.addItem(label, a)

        # Restore previous selection
        idx = self._author_filter.findData(current)
        if idx >= 0:
            self._author_filter.setCurrentIndex(idx)
        _block_signals(self._author_filter, False)

    def _refresh_category_filter(self):
        category_filter = self.__dict__.get("_category_filter")
        if category_filter is None:
            return
        current = category_filter.currentData() or ""
        _block_signals(category_filter, True)
        category_filter.clear()
        category_filter.addItem("All Categories", "")
        categories = sorted({
            category.strip()
            for mod in self._all_mods()
            if isinstance((category := getattr(mod, "category", "")), str) and category.strip()
        }, key=str.casefold)
        for category in categories:
            category_filter.addItem(category, category)
        index = category_filter.findData(current)
        category_filter.setCurrentIndex(max(0, index))
        _block_signals(category_filter, False)

    def _group_state(self):
        state = _mod_panel_state_bucket(self.config, self.mod_type)
        raw_groups = state.get("mod_groups", [])
        groups = []
        seen = set()
        if isinstance(raw_groups, list):
            for value in raw_groups:
                if not isinstance(value, str):
                    continue
                name = value.strip()[:64]
                key = name.casefold()
                if name and key != "ungrouped" and key not in seen:
                    groups.append(name)
                    seen.add(key)
        raw_assignments = state.get("mod_group_assignments", {})
        assignments = {}
        if isinstance(raw_assignments, dict):
            for mod_id, group in raw_assignments.items():
                if isinstance(mod_id, str) and group in groups:
                    assignments[mod_id] = group
        raw_collapsed = state.get("collapsed_mod_groups", [])
        if not isinstance(raw_collapsed, list):
            raw_collapsed = []
        collapsed = {
            value for value in raw_collapsed
            if isinstance(value, str) and value in groups + ["Ungrouped"]
        }
        state["mod_groups"] = groups
        state["mod_group_assignments"] = assignments
        state["collapsed_mod_groups"] = sorted(collapsed)
        return state, groups, assignments, collapsed

    def _refresh_group_controls(self):
        combo = self.__dict__.get("_group_target_combo")
        if combo is None:
            return
        _state, groups, _assignments, _collapsed = self._group_state()
        selected = combo.currentData()
        _block_signals(combo, True)
        combo.clear()
        combo.addItem("Ungrouped", "")
        for group in groups:
            combo.addItem(group, group)
        index = combo.findData(selected)
        combo.setCurrentIndex(max(0, index))
        _block_signals(combo, False)
        self._update_group_action_state()

    def _update_group_action_state(self, *_args):
        combo = self.__dict__.get("_group_target_combo")
        if combo is None:
            return
        selected = bool(combo.currentData())
        self._rename_group_btn.setEnabled(selected)
        self._remove_group_btn.setEnabled(selected)
        self._assign_group_btn.setEnabled(bool(self._selected_mod_ids))
        _state, groups, _assignments, _collapsed = self._group_state()
        index = groups.index(combo.currentData()) if combo.currentData() in groups else -1
        self._move_group_up_btn.setEnabled(index > 0)
        self._move_group_down_btn.setEnabled(index >= 0 and index < len(groups) - 1)

    def _save_group_state(self, context):
        _state, groups, assignments, collapsed = self._group_state()
        state = _mod_panel_state_bucket(self.config, self.mod_type)
        state["mod_groups"] = groups
        state["mod_group_assignments"] = assignments
        state["collapsed_mod_groups"] = sorted(collapsed)
        _save_mod_panel_config(self.config, context)

    def _create_group(self, name):
        name = str(name or "").strip()[:64]
        if not name or name.casefold() == "ungrouped":
            return False
        _state, groups, _assignments, _collapsed = self._group_state()
        if any(group.casefold() == name.casefold() for group in groups):
            return False
        groups.append(name)
        state = _mod_panel_state_bucket(self.config, self.mod_type)
        state["mod_groups"] = groups
        self._refresh_group_controls()
        self._apply_filter()
        self._save_group_state("creating a mod group")
        return True

    def _prompt_create_group(self):
        from PyQt6.QtWidgets import QInputDialog
        name, accepted = QInputDialog.getText(self, "New mod group", "Group name:")
        if accepted and not self._create_group(name):
            QMessageBox.information(self, "Mod group", "Enter a unique group name.")

    def _rename_group(self, old_name, new_name):
        new_name = str(new_name or "").strip()[:64]
        _state, groups, assignments, collapsed = self._group_state()
        if old_name not in groups or not new_name or new_name.casefold() == "ungrouped":
            return False
        if any(group != old_name and group.casefold() == new_name.casefold() for group in groups):
            return False
        groups[groups.index(old_name)] = new_name
        assignments = {
            mod_id: new_name if group == old_name else group
            for mod_id, group in assignments.items()
        }
        collapsed = {new_name if group == old_name else group for group in collapsed}
        state = _mod_panel_state_bucket(self.config, self.mod_type)
        state["mod_groups"] = groups
        state["mod_group_assignments"] = assignments
        state["collapsed_mod_groups"] = sorted(collapsed)
        self._refresh_group_controls()
        self._apply_filter()
        self._save_group_state("renaming a mod group")
        return True

    def _prompt_rename_group(self):
        from PyQt6.QtWidgets import QInputDialog
        group = self._group_target_combo.currentData()
        if not group:
            return
        name, accepted = QInputDialog.getText(self, "Rename mod group", "Group name:", text=group)
        if accepted and not self._rename_group(group, name):
            QMessageBox.information(self, "Mod group", "Enter a unique group name.")

    def _move_group(self, offset):
        group = self._group_target_combo.currentData()
        state, groups, _assignments, _collapsed = self._group_state()
        if group not in groups:
            return
        index = groups.index(group)
        target = index + int(offset)
        if not 0 <= target < len(groups):
            return
        groups[index], groups[target] = groups[target], groups[index]
        state["mod_groups"] = groups
        self._refresh_group_controls()
        self._group_target_combo.setCurrentIndex(self._group_target_combo.findData(group))
        self._apply_filter()
        self._save_group_state("moving a mod group")

    def _remove_selected_group(self):
        group = self._group_target_combo.currentData()
        if not group:
            return
        state, groups, assignments, collapsed = self._group_state()
        if group not in groups:
            return
        groups.remove(group)
        assignments = {mod_id: value for mod_id, value in assignments.items() if value != group}
        collapsed.discard(group)
        state["mod_groups"] = groups
        state["mod_group_assignments"] = assignments
        state["collapsed_mod_groups"] = sorted(collapsed)
        self._refresh_group_controls()
        self._apply_filter()
        self._save_group_state("removing a mod group")

    def _assign_selected_group(self):
        selected = set(self._selected_mod_ids) & set(self._shown_mod_ids)
        if not selected:
            self.emit_status("Select one or more visible mods to move into a group.")
            return
        group = self._group_target_combo.currentData()
        _state, groups, assignments, _collapsed = self._group_state()
        if group and group not in groups:
            self.emit_status("That mod group is no longer available.")
            return
        for mod_id in selected:
            if group:
                assignments[mod_id] = group
            else:
                assignments.pop(mod_id, None)
        state = _mod_panel_state_bucket(self.config, self.mod_type)
        state["mod_group_assignments"] = assignments
        self._apply_filter()
        self._save_group_state("moving selected mods between groups")
        self.emit_status(f"Moved {len(selected)} mod(s) to {group or 'Ungrouped'}; priorities are unchanged.")

    def _toggle_group_collapsed(self, group):
        state, _groups, _assignments, collapsed = self._group_state()
        if group in collapsed:
            collapsed.remove(group)
        else:
            collapsed.add(group)
        state["collapsed_mod_groups"] = sorted(collapsed)
        self._apply_filter()
        self._save_group_state("collapsing or expanding a mod group")

    def _restore_filter_state(self):
        """Restore the saved search/sort/author/library filter state."""
        state = _mod_panel_state_bucket(self.config, self.mod_type)
        if not state:
            return

        should_save = False
        category_filter = self.__dict__.get("_category_filter")
        favorites_only_filter = self.__dict__.get("_favorites_only")
        _block_signals(self._search, True)
        _block_signals(self._sort_combo, True)
        _block_signals(self._author_filter, True)
        _block_signals(category_filter, True)
        _block_signals(favorites_only_filter, True)
        _block_signals(self._library_filter_check, True)
        _block_signals(self._status_filter, True)
        try:
            query = str(state.get("query", ""))
            self._search.setText(query)
            state["query"] = query

            sort_idx = state.get("sort_index", 0)
            try:
                sort_idx = int(sort_idx)
            except (TypeError, ValueError):
                sort_idx = 0
            if 0 <= sort_idx < self._sort_combo.count():
                self._sort_combo.setCurrentIndex(sort_idx)
                state["sort_index"] = sort_idx
            else:
                logger.warning(
                    "Saved mod-panel sort index %r is no longer available; using the default sort order",
                    sort_idx,
                )
                self._sort_combo.setCurrentIndex(0)
                state["sort_index"] = 0
                should_save = True

            author = str(state.get("author", "") or "")
            if author:
                idx = self._author_filter.findData(author)
                if idx >= 0:
                    self._author_filter.setCurrentIndex(idx)
                    state["author"] = author
                else:
                    logger.warning(
                        "Saved mod-panel author filter %r is no longer available; using All Authors",
                        author,
                    )
                    self._author_filter.setCurrentIndex(0)
                    state["author"] = ""
                    should_save = True
            else:
                self._author_filter.setCurrentIndex(0)
                state["author"] = ""

            if category_filter is not None:
                category = str(state.get("category", "") or "")
                category_idx = category_filter.findData(category)
                if category and category_idx < 0:
                    logger.warning(
                        "Saved mod-panel category filter %r is no longer available; using All Categories",
                        category,
                    )
                    category = ""
                    should_save = True
                category_filter.setCurrentIndex(max(0, category_idx))
                state["category"] = category

            if favorites_only_filter is not None:
                favorites_only = bool(state.get("favorites_only", False))
                favorites_only_filter.setChecked(favorites_only)
                state["favorites_only"] = favorites_only

            library_only = bool(state.get("library_only", False))
            self._library_filter_check.setChecked(library_only)
            state["library_only"] = library_only

            status = state.get("status", "all")
            status_idx = self._status_filter.findData(status)
            if status_idx < 0:
                logger.warning(
                    "Saved mod-panel status filter %r is no longer available; using All statuses",
                    status,
                )
                status_idx = 0
                should_save = True
            self._status_filter.setCurrentIndex(status_idx)
            state["status"] = self._status_filter.currentData() or "all"
        finally:
            _block_signals(self._search, False)
            _block_signals(self._sort_combo, False)
            _block_signals(self._author_filter, False)
            _block_signals(category_filter, False)
            _block_signals(favorites_only_filter, False)
            _block_signals(self._library_filter_check, False)
            _block_signals(self._status_filter, False)

        if should_save:
            _save_mod_panel_config(self.config, "sanitizing mod panel filter state")

    def _save_filter_state(self, context: str):
        if not getattr(self, "_state_persistence_enabled", False):
            return
        state = _mod_panel_state_bucket(self.config, self.mod_type)
        category_filter = self.__dict__.get("_category_filter")
        favorites_only_filter = self.__dict__.get("_favorites_only")
        state.update({
            "query": self._search.text(),
            "sort_index": self._sort_combo.currentIndex(),
            "author": self._author_filter.currentData() or "",
            "library_only": self._library_filter_check.isChecked(),
            "status": self._status_filter.currentData() or "all",
        })
        if category_filter is not None:
            state["category"] = category_filter.currentData() or ""
        if favorites_only_filter is not None:
            state["favorites_only"] = favorites_only_filter.isChecked()
        _save_mod_panel_config(self.config, context)

    def _apply_filter(self):
        query = self._search.text()
        author_filter = self._author_filter.currentData() or ""
        category_widget = self.__dict__.get("_category_filter")
        favorites_widget = self.__dict__.get("_favorites_only")
        category_filter = category_widget.currentData() or "" if category_widget else ""
        favorites_only = favorites_widget.isChecked() if favorites_widget else False
        library_only = self._library_filter_check.isChecked()
        all_mods = self._all_mods()
        mods = all_mods
        status_filter = self._status_filter.currentData() or "all"
        sort_idx = self._sort_combo.currentIndex()

        if query:
            search = compile_mod_query(query)
            mods = [m for m in mods if search.matches(m)]

        if author_filter:
            mods = [m for m in mods if m.author == author_filter]

        if category_filter:
            mods = [m for m in mods if getattr(m, "category", "") == category_filter]
        if favorites_only:
            mods = [m for m in mods if getattr(m, "favorite", False)]

        if library_only:
            lib_serials = self._get_library_serials()
            if lib_serials:
                mods = [
                    m for m in mods
                    if m.game_id and m.game_id.upper() in lib_serials
                ]
            # If library is empty / unset, show nothing to avoid confusion
            else:
                mods = []

        sort_keys = [
            lambda m: m.name.lower(),
            lambda m: m.name.lower(),
            lambda m: m.priority,
            lambda m: m.priority,
            lambda m: m.size_bytes,
        ]
        reverse = [False, True, False, True, True]
        mods = sorted(mods, key=sort_keys[sort_idx], reverse=reverse[sort_idx])

        issue_state = self._issue_state()
        conflicts = issue_state["conflicts"]
        conflicting_ids = issue_state["conflicting_ids"]
        shadowed_ids = issue_state["shadowed_ids"]
        pnach_validation = issue_state["pnach_validation"]
        mods = [m for m in mods if _mod_matches_status(m, status_filter, issue_state)]
        self._shown_mod_ids = tuple(mod.id for mod in mods)
        self._update_batch_actions(all_mods)

        mods_by_id = {mod.id: mod for mod in all_mods}
        stable_order = {mod.id: index for index, mod in enumerate(all_mods)}
        if self.__dict__.get("_mod_table") is not None:
            self._populate_mod_table(
                mods, all_mods, issue_state["conflicts"], conflicting_ids,
                shadowed_ids, pnach_validation, stable_order,
            )
            if "_active_profile_lbl" in self.__dict__:
                self._active_profile_lbl.setText(f"Profile: {self._active_profile_name()}")
        else:
            self._populate_legacy_mod_list(
                mods, all_mods, query, author_filter, library_only,
                status_filter, conflicting_ids, shadowed_ids, pnach_validation,
                issue_state["conflicts"], stable_order,
            )

        if "_priority_hint" in self.__dict__:
            self._update_priority_controls()

        enabled_count = sum(1 for m in all_mods if m.enabled)
        total_count = len(all_mods)
        panel_validation = [pnach_validation[m.id] for m in all_mods if m.id in pnach_validation]
        invalid_mods = sum(1 for v in panel_validation if v.get("errors", 0))
        warning_mods = sum(1 for v in panel_validation if v.get("warnings", 0) and not v.get("errors", 0))
        pnach_conflicts = issue_state["pnach_conflicts"]
        has_conflicts = bool(conflicts or pnach_conflicts)
        has_any_issue = bool(has_conflicts or shadowed_ids or invalid_mods or warning_mods)
        # Issue #4: clarify what the count refers to using the panel's mod type label
        type_label = _TYPE_META[self.mod_type].get("label", "mod(s)")
        status = f"Showing {len(mods)} of {total_count} {type_label}  •  {enabled_count} enabled"
        issue_notes = []
        if conflicts:
            issue_notes.append(f"{len(conflicts)} file conflict pair(s)")
        if pnach_conflicts:
            issue_notes.append(f"{len(pnach_conflicts)} PNACH address overlap(s)")
        if shadowed_ids:
            issue_notes.append(f"{len(shadowed_ids)} shadowed")
        if invalid_mods:
            issue_notes.append(f"{invalid_mods} invalid")
        if warning_mods:
            issue_notes.append(f"{warning_mods} with code warnings")
        if has_conflicts:
            issue_notes.append("Click to review conflicts")
        if issue_notes:
            status += "\n" + "  •  ".join(issue_notes)
        self._count_lbl.setText(status)
        self._count_lbl.setToolTip(
            "Counts cover every mod in this panel, including hidden results.\n"
            "Click to review file and PNACH address conflicts."
            if has_conflicts else
            "Counts cover every mod in this panel, including hidden results.\n"
            "Use the status filter to find shadowed mods or code issues."
        )
        self._count_lbl.setCursor(
            Qt.CursorShape.PointingHandCursor if has_conflicts else Qt.CursorShape.ArrowCursor
        )
        self._count_lbl.setStyleSheet(
            "color: #ff8080; font-size: 12px; text-align: left; border: none;"
            if has_any_issue else
            "color: #7070a0; font-size: 12px; text-align: left; border: none;"
        )
        if "_inspector_name" in self.__dict__:
            self._update_mod_inspector()

    def _populate_legacy_mod_list(
        self, mods, all_mods, query, author_filter, library_only, status_filter,
        conflicting_ids, shadowed_ids, pnach_validation, conflicts, stable_order,
    ):
        while self._list_layout.count() > 1:
            item = self._list_layout.takeAt(0)
            if item.widget():
                item.widget().deleteLater()
        self._workspace_widgets = {}
        if not mods:
            empty = EmptyStateWidget(
                _TYPE_META[self.mod_type]["icon"],
                _mod_panel_empty_message(
                    _TYPE_META[self.mod_type]["label"], query, author_filter,
                    library_only, status_filter, has_mods=bool(all_mods),
                ),
            )
            action = QPushButton("✖ Clear Filters" if all_mods else "➕ Import")
            action.setObjectName("primary_btn")
            action.clicked.connect(self._clear_filters if all_mods else self._import_mod)
            empty.layout().addWidget(action)
            self._list_layout.insertWidget(0, empty)
            return
        group_state = {}
        groups, assignments = [], {}
        if "_group_target_combo" in self.__dict__:
            group_state, groups, assignments, _collapsed = self._group_state()
        grouped_mods = {group: [] for group in groups}
        grouped_mods["Ungrouped"] = []
        for mod in mods:
            grouped_mods.get(assignments.get(mod.id, "Ungrouped"), grouped_mods["Ungrouped"]).append(mod)
        group_specs = [
            (group, grouped_mods[group])
            for group in groups + ["Ungrouped"]
            if grouped_mods[group] or group in groups
        ] if groups else [("", mods)]
        widget_index = 0
        for group, group_mods in group_specs:
            is_collapsed = bool(group and group in group_state.get("collapsed_mod_groups", []))
            if group:
                heading = QPushButton(
                    f"{'▸' if is_collapsed else '▾'}  {group}  ·  {len(group_mods)}"
                )
                heading.setObjectName("mod_group_heading")
                heading.setFlat(True)
                heading.clicked.connect(
                    lambda _checked=False, group_name=group: self._toggle_group_collapsed(group_name)
                )
                self._list_layout.insertWidget(widget_index, heading)
                widget_index += 1
            if is_collapsed:
                continue
            for mod in group_mods:
                validation = pnach_validation.get(mod.id, {})
                widget = ModItemWidget(
                    mod, has_conflict=(mod.id in conflicting_ids),
                    is_shadowed=(mod.id in shadowed_ids),
                    validation_errors=validation.get("errors", 0),
                    validation_warnings=validation.get("warnings", 0),
                    workspace_selected=(mod.id in self.__dict__.get("_selected_mod_ids", set())),
                    conflict_role=self._workspace_conflict_role(
                        mod, conflicts, {item.id: item for item in all_mods}, stable_order,
                    ),
                    tooltip_mode=getattr(self.config, "tooltip_mode", "normal") if self.config else "normal",
                )
                widget.toggled.connect(self._on_toggle)
                widget.remove_requested.connect(self._on_remove)
                widget.priority_up.connect(self._on_priority_up)
                widget.priority_down.connect(self._on_priority_down)
                widget.details_requested.connect(self._on_details)
                widget.edit_requested.connect(self._on_edit)
                widget.filter_by_author.connect(self._filter_by_author)
                widget.conflicts_requested.connect(self._show_conflicts)
                widget.selection_requested.connect(self._on_workspace_selection)
                widget.priority_reorder_requested.connect(self._on_priority_reorder)
                widget.favorite_requested.connect(self._set_favorite)
                self._list_layout.insertWidget(widget_index, widget)
                widget_index += 1
                self._workspace_widgets[mod.id] = widget

    def _workspace_conflict_role(self, mod, conflicts, mods_by_id, stable_order):
        selected_id = self.__dict__.get("_active_selected_mod_id", "")
        if not selected_id or selected_id == mod.id:
            return ""
        wins = losses = manual_wins = manual_losses = 0
        for conflict in conflicts:
            pair = {conflict.mod_a_id, conflict.mod_b_id}
            if mod.id not in pair or selected_id not in pair:
                continue
            other_id = selected_id
            other = mods_by_id.get(other_id)
            if other is None:
                continue
            for relative_path in conflict.conflicting_files:
                winner_id = None
                if mod.mod_type == ModType.TEXTURE_PACK:
                    try:
                        preferred = self.manager.get_texture_winner(relative_path)
                        preferred_mod = mods_by_id.get(preferred)
                        if preferred_mod and preferred_mod.enabled:
                            if preferred not in pair:
                                continue
                            winner_id = preferred
                            if winner_id == mod.id:
                                manual_wins += 1
                            elif winner_id == other_id:
                                manual_losses += 1
                    except (TypeError, ValueError):
                        pass
                if winner_id not in (mod.id, other_id):
                    winner_id = max(
                        (mod, other),
                        key=lambda item: (item.priority, -stable_order.get(item.id, 0)),
                    ).id
                if winner_id == mod.id:
                    wins += 1
                else:
                    losses += 1
        if wins and losses:
            return "Mixed conflicts with selected"
        if manual_wins:
            return "Manual override of selected"
        if manual_losses:
            return "Manually overridden by selected"
        if wins:
            return "Overrides selected"
        if losses:
            return "Overridden by selected"
        return ""

    def _on_workspace_selection(self, mod_id: str, modifiers: int):
        ctrl = Qt.KeyboardModifier.ControlModifier.value
        if modifiers & ctrl:
            if mod_id in self._selected_mod_ids:
                self._selected_mod_ids.remove(mod_id)
            else:
                self._selected_mod_ids.add(mod_id)
                self._active_selected_mod_id = mod_id
        else:
            self._selected_mod_ids = {mod_id}
            self._active_selected_mod_id = mod_id
        if self._active_selected_mod_id not in self._selected_mod_ids:
            self._active_selected_mod_id = next(iter(self._selected_mod_ids), "")
        self._apply_filter()

    def _can_reorder_visible(self):
        category_filter = self.__dict__.get("_category_filter")
        favorites_only = self.__dict__.get("_favorites_only")
        grouped = collapsed = False
        if "_group_target_combo" in self.__dict__:
            _state, _groups, assignments, collapsed_groups = self._group_state()
            grouped = bool(assignments)
            collapsed = bool(collapsed_groups)
        return (
            self._sort_combo.currentIndex() == 3
            and not self._search.text().strip()
            and not (self._author_filter.currentData() or "")
            and not (category_filter.currentData() if category_filter else "")
            and not (favorites_only.isChecked() if favorites_only else False)
            and not self._library_filter_check.isChecked()
            and (self._status_filter.currentData() or "all") == "all"
            and len(self._shown_mod_ids) == len(self._all_mods())
            and not grouped
            and not collapsed
        )

    def _update_priority_controls(self):
        enabled = self._can_reorder_visible()
        if self.__dict__.get("_mod_table") is None:
            for widget in self._workspace_widgets.values():
                widget._priority_handle.set_drag_enabled(enabled)
        selection_count = len(self._selected_mod_ids)
        self._priority_hint.setText(
            "Priority order: highest wins and appears first. Drag ⠿ handles to reorder; "
            "name/size sorts are display-only."
            if enabled else
            "Reordering is available only in “Priority ↓ · highest wins” with filters cleared."
        )
        self._move_top_btn.setEnabled(enabled and selection_count > 0)
        self._move_bottom_btn.setEnabled(enabled and selection_count > 0)
        move_position = self.__dict__.get("_move_position_btn")
        if move_position is not None:
            move_position.setEnabled(enabled and selection_count > 0)
        if "_group_target_combo" in self.__dict__:
            self._update_group_action_state()
        if "_inspector_toggle_btn" in self.__dict__:
            self._inspector_toggle_btn.setText(
                "Show inspector" if self._inspector_toggle_btn.isChecked() else "Hide inspector"
            )
        self._selection_count.setText(
            f"{selection_count} selected · higher priority overrides lower priority"
            if selection_count else "Select with ⠿; Ctrl-click adds/removes"
        )

    def _on_priority_reorder(self, source_id: str, target_id: str):
        if not self._can_reorder_visible() or source_id not in self._shown_mod_ids \
                or target_id not in self._shown_mod_ids:
            self.emit_status("Clear filters and use priority order before dragging mods.")
            return
        selected = set(self._selected_mod_ids)
        selected.add(source_id)
        order = list(self._shown_mod_ids)
        moving = [mod_id for mod_id in order if mod_id in selected]
        remaining = [mod_id for mod_id in order if mod_id not in selected]
        target_index = remaining.index(target_id) if target_id in remaining else len(remaining)
        order = remaining[:target_index] + moving + remaining[target_index:]
        self._apply_priority_order(order)

    def _move_selected_priority(self, destination: str):
        if not self._can_reorder_visible() or not self._selected_mod_ids:
            return
        selected = set(self._selected_mod_ids)
        order = list(self._shown_mod_ids)
        moving = [mod_id for mod_id in order if mod_id in selected]
        remaining = [mod_id for mod_id in order if mod_id not in selected]
        order = moving + remaining if destination == "top" else remaining + moving
        self._apply_priority_order(order)

    def _prompt_selected_priority(self):
        if not self._can_reorder_visible() or not self._selected_mod_ids:
            return
        from PyQt6.QtWidgets import QInputDialog
        position, accepted = QInputDialog.getInt(
            self,
            "Move selected mods",
            "Priority position (1 is highest; selected mods stay together):",
            1,
            1,
            max(1, len(self._shown_mod_ids)),
        )
        if accepted:
            self._move_selected_to_position(position)

    def _move_selected_to_position(self, position: int):
        if not self._can_reorder_visible() or not self._selected_mod_ids:
            return
        order = list(self._shown_mod_ids)
        selected = set(self._selected_mod_ids)
        moving = [mod_id for mod_id in order if mod_id in selected]
        remaining = [mod_id for mod_id in order if mod_id not in selected]
        try:
            position = int(position)
        except (TypeError, ValueError):
            return
        if not 1 <= position <= len(order):
            return
        insert_at = min(position - 1, len(remaining))
        order = remaining[:insert_at] + moving + remaining[insert_at:]
        self._apply_priority_order(order)

    def _apply_priority_order(self, order):
        priorities = {
            mod_id: len(order) - index
            for index, mod_id in enumerate(order)
        }
        try:
            _count, warnings = self.manager.set_priorities_many(priorities, self.config)
        except Exception as exc:
            QMessageBox.warning(self, "Priority update incomplete", str(exc))
            warnings = []
        if warnings:
            QMessageBox.warning(
                self, "Priority deployment warnings",
                "Some deployed files need attention:\n\n" + "\n".join(warnings),
            )
        self._invalidate_issue_state_cache()
        self._apply_filter()
        self._save_filter_state("updating mod panel filters")

    def _clear_filters(self):
        """Reset the mod search, sort, author, library-only, and status filters."""
        category_filter = self.__dict__.get("_category_filter")
        favorites_only = self.__dict__.get("_favorites_only")
        widgets = [self._search, self._sort_combo, self._author_filter,
                   category_filter, favorites_only,
                   self._library_filter_check, self._status_filter]
        widgets = [widget for widget in widgets if widget is not None]
        for widget in widgets:
            _block_signals(widget, True)

        self._search.clear()
        self._sort_combo.setCurrentIndex(0)
        self._author_filter.setCurrentIndex(0)
        if category_filter is not None:
            category_filter.setCurrentIndex(0)
        if favorites_only is not None:
            favorites_only.setChecked(False)
        self._library_filter_check.setChecked(False)
        self._status_filter.setCurrentIndex(0)

        for widget in widgets:
            _block_signals(widget, False)

        self._save_filter_state("clearing mod panel filters")
        self._apply_filter()

    # ------------------------------------------------------------------
    # Handlers
    # ------------------------------------------------------------------

    def _on_toggle(self, mod_id: str, enabled: bool):
        mod = self.db.get(mod_id)
        name = mod.name if mod else mod_id
        action = "Enabled" if enabled else "Disabled"

        # set_enabled always deploys/undeploys immediately
        count, warnings = self.manager.set_enabled(mod_id, enabled, self.config)
        if warnings:
            QMessageBox.warning(self, "Mod Deployment Warnings", "\n".join(warnings))
        if mod and mod.enabled != enabled:
            action = "Could not enable" if enabled else "Could not disable"

        meta = _TYPE_META[self.mod_type]
        target_path = getattr(self.config, meta["deploy_key"], "")

        if target_path:
            if warnings:
                self.emit_status(
                    f"{action} '{name}' — deployed with {len(warnings)} warning(s)"
                )
            else:
                self.emit_status(
                    f"{action} '{name}' — deployed {count} {meta['label'].lower()} to PCSX2"
                )
        else:
            self.emit_status(
                f"{action} '{name}' (configure PCSX2 path in Settings to auto-deploy)"
            )

        # Cover art: warn if multiple art enabled for same game serial
        if enabled and self.mod_type == ModType.COVER_ART:
            self._check_cover_art_duplicates(mod_id)

        self._invalidate_issue_state_cache()
        self._apply_filter()

    def _set_favorite(self, mod_id: str, favorite: bool):
        mod = self.db.get(mod_id)
        if mod is None:
            return
        try:
            self.manager.update_metadata(
                mod_id, favorite=bool(favorite), fetch_thumbnail=False,
            )
        except Exception as exc:
            QMessageBox.warning(self, "Could not update favorite", str(exc))
            return
        self._apply_filter()
        self.emit_status(
            f"{'Added' if favorite else 'Removed'} {mod.name} "
            f"{'to' if favorite else 'from'} favorites."
        )

    def _check_cover_art_duplicates(self, newly_enabled_id: str):
        """
        For Cover Art: warn when more than one cover art is enabled for the
        same game serial, and offer to automatically disable the others.
        """
        conflicts = self.manager.detect_cover_art_conflicts()
        if not conflicts:
            return

        for serial, mods in conflicts:
            ids_in_conflict = [m.id for m in mods]
            if newly_enabled_id not in ids_in_conflict:
                continue

            others = {m.id: False for m in mods if m.id != newly_enabled_id}
            if others:
                self._run_batch(others, f"Disable duplicate cover art for {serial}")

    def _on_remove(self, mod_id: str):
        mod = self.db.get(mod_id)
        if not mod:
            return
        reply = QMessageBox.question(
            self,
            "Remove Mod",
            f"Remove '{mod.name}'?\nPath: {mod.path}\n"
            "Detected files or texture replacement folders will be deleted from PCSX2. "
            "Overlapping sources and uncertain ownership are protected. Managed files "
            "are removed only when their deployment can be verified.",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.No,
        )
        if reply == QMessageBox.StandardButton.Yes:
            try:
                self.manager.remove_mod(mod_id, config=self.config, confirm_existing=True)
            except Exception as exc:
                logger.warning("Could not remove mod %s: %s", mod_id, exc)
                QMessageBox.warning(
                    self,
                    "Mod Removal Incomplete",
                    f"Could not finish removing '{mod.name}'. Check its library entry and "
                    f"storage files before retrying.\n\n{exc}",
                )
                self._invalidate_issue_state_cache()
                self._apply_filter()
                return
            self.emit_status(f"Removed '{mod.name}'")
            self._invalidate_issue_state_cache()
            self._apply_filter()

    def _on_priority_up(self, mod_id: str):
        mod = self.db.get(mod_id)
        if mod:
            self._change_priority(mod_id, mod.priority + 1)

    def _on_priority_down(self, mod_id: str):
        mod = self.db.get(mod_id)
        if mod and mod.priority > 0:
            self._change_priority(mod_id, mod.priority - 1)

    def _change_priority(self, mod_id: str, priority: int):
        try:
            _count, warnings = self.manager.set_priority(mod_id, priority, self.config)
        except Exception as exc:
            logger.warning("Could not change mod priority for %s: %s", mod_id, exc)
            QMessageBox.warning(
                self, "Priority Update Incomplete",
                f"Could not finish updating priority: {exc}\n\n"
                "The priority may have been saved, but installed files may not match. "
                "Check the mod and PCSX2 folders before continuing.",
            )
        else:
            if warnings:
                QMessageBox.warning(
                    self, "Priority Deployment Warnings",
                    "The priority was saved, but deployment needs attention:\n\n"
                    + "\n".join(warnings),
                )
            else:
                self.emit_status("Priority updated and deployment reconciled.")
        finally:
            self._invalidate_issue_state_cache()
            self._apply_filter()

    def _on_details(self, mod_id: str):
        mod = self.db.get(mod_id)
        if mod:
            dlg = ModDetailsDialog(mod, self)
            dlg.see_more_by_author.connect(self._on_see_more_by_author)
            dlg.edit_requested.connect(self._on_edit)
            dlg.browse_textures_requested.connect(self._browse_textures)
            dlg.exec()

    def _browse_textures(self, mod_id: str):
        mod = self.db.get(mod_id)
        if not mod or mod.mod_type != ModType.TEXTURE_PACK:
            return
        conflicts = {}
        ordered_mods = self.db.by_type(ModType.TEXTURE_PACK)
        mods_by_id = {
            item.id: item for item in ordered_mods
            if not getattr(item, "discovered", False)
            and getattr(item, "author", "") != "Existing Installation"
        }
        order = {item.id: index for index, item in enumerate(ordered_mods)}
        try:
            for conflict in self.manager.detect_conflicts(ModType.TEXTURE_PACK):
                if mod_id not in (conflict.mod_a_id, conflict.mod_b_id):
                    continue
                for relative_path in conflict.conflicting_files:
                    path = Path(relative_path)
                    if path.is_absolute() or ".." in path.parts:
                        continue
                    providers = conflicts.setdefault(path.as_posix(), set())
                    providers.update((conflict.mod_a_id, conflict.mod_b_id))
            conflicts = {
                path: [
                    (item.id, item.name, item.priority,
                     item.path if Path(item.path).is_file() else str(Path(item.path) / path))
                    for item in sorted(
                        (mods_by_id[mod_id] for mod_id in ids if mod_id in mods_by_id),
                        key=lambda item: (-item.priority, order[item.id]),
                    )
                ]
                for path, ids in conflicts.items()
            }
        except Exception as exc:
            logger.warning("Could not prepare texture conflict details: %s", exc)
            conflicts = {}
        from src.ui.texture_browser import TexturePackBrowserDialog
        TexturePackBrowserDialog(
            mod, self.config, conflicts, self, manager=self.manager
        ).exec()

    def _on_see_more_by_author(self, author: str, target_type: object):
        """
        Called when the user clicks "See more by [author]" in the details dialog.
        If *target_type* matches the current panel's mod type, filter in-panel.
        Otherwise emit navigate_to_author_type so MainWindow can switch panels.
        """
        if target_type == self.mod_type:
            self._filter_by_author(author)
        else:
            self.navigate_to_author_type.emit(author, target_type)

    def _get_library_serials(self) -> frozenset:
        """Return the set of game serials detected in the configured game library.

        Returns an empty frozenset if no library path is configured or no
        disc images with recognisable serials are found.
        """
        path = getattr(self.config, "game_library_path", "")
        if not path:
            self._invalidate_library_serial_cache()
            return frozenset()
        if (
            getattr(self, "_library_serials_cache_path", "") == path
            and isinstance(getattr(self, "_library_serials_cache", None), frozenset)
        ):
            return self._library_serials_cache
        try:
            from src.core.game_library import get_library_serials
            serials = get_library_serials(path)
        except Exception as exc:
            logger.warning("Could not load library serials for mod panel: %s", exc)
            serials = frozenset()
        self._library_serials_cache_path = path
        self._library_serials_cache = serials
        return serials

    def _filter_by_author(self, author: str):
        """Set the author filter dropdown to *author* and refresh the list."""
        idx = self._author_filter.findData(author)
        if idx >= 0:
            self._author_filter.setCurrentIndex(idx)
        else:
            # Author not yet in dropdown (e.g. after new import) — refresh first
            self._refresh_author_filter()
            idx = self._author_filter.findData(author)
            if idx >= 0:
                self._author_filter.setCurrentIndex(idx)
        self.emit_status(f"Showing mods by {author}")

    def _on_edit(self, mod_id: str):
        mod = self.db.get(mod_id)
        if not mod:
            return
        def save_metadata(meta):
            if self.db.get(mod_id) is None:
                raise ValueError("This mod is no longer installed.")
            self.manager.update_metadata(mod_id, **meta, fetch_thumbnail=False)

        dlg = EditModDialog(mod, self, save_callback=save_metadata)
        if dlg.exec() == dlg.DialogCode.Accepted:
            meta = dlg.updated_meta
            self.emit_status(f"Updated '{meta.get('name', mod.name)}'")
            self._refresh_author_filter()
            self._refresh_category_filter()
            self._invalidate_issue_state_cache()
            self._apply_filter()

    def _enable_all(self):
        self._set_batch_enabled(True)

    def _disable_all(self):
        self._set_batch_enabled(False)

    def _update_batch_actions(self, mods):
        shown = set(self._shown_mod_ids)
        for enabled, visible, button, label in (
            (True, False, self._enable_all_btn, "Enable All"),
            (False, False, self._disable_all_btn, "Disable All"),
            (True, True, self._enable_shown_btn, "Enable Shown"),
            (False, True, self._disable_shown_btn, "Disable Shown"),
        ):
            count = sum(mod.enabled != enabled and (not visible or mod.id in shown) for mod in mods)
            button.setText(f"{label} ({count})")
            button.setEnabled(bool(count) and not self._batch_busy)
        self._batch_retry_btn.setVisible(bool(self._batch_retry_states))
        self._batch_retry_btn.setEnabled(not self._batch_busy)
        self._batch_dismiss_btn.setEnabled(not self._batch_busy)

    def _set_batch_enabled(self, enabled, *, shown=False):
        if self._batch_busy:
            return
        shown_ids = set(self._shown_mod_ids)
        states = {
            mod.id: enabled for mod in self._all_mods()
            if mod.enabled != enabled and (not shown or mod.id in shown_ids)
        }
        if not states:
            self.emit_status("No mods need this change in the chosen scope. Use Retry Batch for an earlier incomplete operation.")
            return
        self._run_batch(
            states,
            "Shown results captured before this action" if shown else "All mods in this panel, including hidden results",
        )

    def _confirm_batch(self, states, scope, skipped=0):
        from src.core.pcsx2_layout import get_deploy_path
        mods = [self.db.get(mid) for mid in states]
        action = "Enable" if next(iter(states.values())) else "Disable"
        changed = sum(mod.enabled != states[mod.id] for mod in mods)
        box = QMessageBox(self)
        box.setWindowTitle(f"{action} Mods")
        box.setTextFormat(Qt.TextFormat.PlainText)
        box.setText(
            f"{action} {len(mods)} mod(s)?\nScope: {scope}\n"
            f"{changed} enabled flag(s) will change; {len(mods) - changed} already match and will be reconciled again."
        )
        details = []
        for kind in dict.fromkeys(mod.mod_type for mod in mods):
            if kind == ModType.SAVE_FILE:
                details.append("Save files: library flags only; live memory cards are never copied or removed.")
            else:
                target = get_deploy_path(self.config, kind) if self.config is not None else ""
                details.append(f"{kind.value}: {target or 'No destination configured — set it in Settings, then retry.'}")
        box.setInformativeText(
            "Only the listed enabled flags change. Deployment rebuilds affected content using all enabled mods, "
            "including hidden ones, to preserve shared files and priorities. Back up installed content first.\n\n"
            + "\n".join(details)
            + (f"\n{skipped} original mod(s) were removed or moved out of this panel and will be skipped." if skipped else "")
            + ("\nApplying this batch replaces the earlier retry snapshot; it does not finish that earlier batch."
               if self._batch_retry_states and self._batch_retry_states != states else "")
            + "\n\nShow Details lists every mod in this batch."
        )
        box.setDetailedText("\n".join(
            f"{mod.name} [{mod.id}] • {mod.mod_type.value} • "
            f"{'Enabled' if mod.enabled else 'Disabled'} → {'Enabled' if states[mod.id] else 'Disabled'}"
            for mod in mods
        ))
        box.setStandardButtons(QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No)
        box.setDefaultButton(QMessageBox.StandardButton.No)
        return box.exec() == QMessageBox.StandardButton.Yes

    def _run_batch(self, states, scope, *, skipped=0):
        if self._batch_busy:
            return
        self._batch_busy = True
        self._update_batch_actions(self._all_mods())
        attempted = False
        try:
            if not self._confirm_batch(states, scope, skipped):
                self.emit_status("Batch action cancelled; no changes made.")
                return
            # Freeze the confirmed IDs before status filters can hide changed mods.
            self._batch_retry_states = dict(states)
            attempted = True
            action = "Enable" if next(iter(states.values())) else "Disable"
            self.emit_status(f"{action}: applying batch of {len(states)} mod(s)…")
            try:
                count, warnings = self.manager.set_enabled_many(states, self.config)
            except Exception as exc:
                logger.warning("Could not complete mod batch (%s): %s", scope, exc)
                message = (
                    f"{action} batch could not finish: {exc or type(exc).__name__}\nScope: {scope}\n"
                    "Library changes may already be saved, but installed files may be incomplete. "
                    "Correct the problem and use Retry Batch to review the original mods, even if filters now hide them."
                )
            else:
                message = f"{action} batch: saved enabled flags for {len(states)} mod(s).\nScope: {scope}"
                if self.config is None:
                    message += "\nNo deployment configuration supplied; installed files were not changed."
                elif all(self.db.get(mid).mod_type == ModType.SAVE_FILE for mid in states):
                    message += "\nLive memory-card files were not changed."
                elif not warnings:
                    message += f"\nDeployment reconciled ({count} item(s)); live memory cards were not changed."
                if warnings:
                    message += "\n" + "\n".join(warnings) + "\nCorrect the problem and use Retry Batch."
                else:
                    self._batch_retry_states = {}
            if skipped:
                message += f"\nSkipped {skipped} original mod(s) no longer in this panel."
            self._batch_feedback.setPlainText(message)
            self._batch_feedback.show()
            self._batch_dismiss_btn.show()
            self.emit_status(message.splitlines()[0])
        finally:
            self._batch_busy = False
            if attempted:
                self._invalidate_issue_state_cache()
                self._apply_filter()
            else:
                self._update_batch_actions(self._all_mods())

    def _retry_batch(self):
        if self._batch_busy or not self._batch_retry_states:
            return
        panel_ids = {mod.id for mod in self._all_mods()}
        states = {mid: enabled for mid, enabled in self._batch_retry_states.items() if mid in panel_ids}
        skipped = len(self._batch_retry_states) - len(states)
        if not states:
            self._batch_retry_states = {}
            self._batch_feedback.setPlainText(
                "None of the original batch mods remain in this panel. No changes made."
            )
            self._update_batch_actions(self._all_mods())
            return
        self._run_batch(states, "Retry original batch — not current filters", skipped=skipped)

    def _dismiss_batch_result(self):
        if self._batch_busy:
            return
        self._batch_retry_states = {}
        self._batch_feedback.hide()
        self._batch_dismiss_btn.hide()
        self._update_batch_actions(self._all_mods())

    def _on_count_lbl_clicked(self):
        """Click handler for the status/count label — opens conflict resolver if issues exist."""
        issues = self._issue_state()
        if issues["conflicts"] or issues["pnach_conflicts"]:
            self._show_conflicts()

    def _show_conflicts(self):
        issue_state = self._issue_state()
        conflicts = list(issue_state["conflicts"])
        pnach_conflicts = list(issue_state["pnach_conflicts"])

        if not conflicts and not pnach_conflicts:
            QMessageBox.information(
                self, "No Conflicts", "No conflicts detected between enabled mods! ✅"
            )
            return
        dlg = ConflictDialog(
            conflicts, self.db, self, pnach_conflicts=pnach_conflicts,
            manager=self.manager, config=self.config,
        )
        dlg.exec()
        self._invalidate_issue_state_cache()
        self._apply_filter()

    def _open_code_builder(self):
        """Open the PNACH Code Builder dialog for the current game context."""
        from src.ui.widgets import PnachCodeBuilderDialog
        cheats_dir = (
            getattr(self.config, "cheats_path", "")
            or getattr(self.config, "pnach_path", "")
            or ""
        )
        try:
            pcsx2_root = getattr(self.config, "pcsx2_path", "") or ""
            if pcsx2_root and not cheats_dir:
                from src.core.pcsx2_layout import discover_pcsx2
                paths = discover_pcsx2(pcsx2_root).get("paths", {})
                cheats_dir = paths.get("cheats_path") or paths.get("pnach_path") or cheats_dir
        except Exception as exc:
            logger.warning("Could not determine cheats folder for PNACH code builder: %s", exc)

        # Try to pre-fill the game serial from the current library filter
        serial = ""
        try:
            if hasattr(self, '_library_filter_check') and self._library_filter_check.isChecked():
                # Get currently shown mods and infer serial from them
                mods = self.manager.list_mods(self.mod_type)
                enabled_serials = {m.game_id for m in mods if m.enabled and m.game_id}
                if len(enabled_serials) == 1:
                    serial = enabled_serials.pop()
        except Exception as exc:
            logger.warning("Could not infer current game serial for PNACH code builder: %s", exc)

        dlg = PnachCodeBuilderDialog(
            game_serial=serial,
            cheats_dir=cheats_dir,
            config=self.config,
            parent=self,
        )
        dlg.exec()
        self._invalidate_issue_state_cache()
        self._apply_filter()

    def _check_updates(self):
        """
        Run the update checker for all mods in this panel that have a source URL.
        Results are shown in a summary dialog; mods with available updates get an
        "↑ Update" badge and the list is refreshed.
        """
        from src.core.updater import UpdateChecker

        if self._update_checker is not None:
            return
        mods_with_source = [
            m for m in self._all_mods()
            if m.source_url
        ]
        if not mods_with_source:
            QMessageBox.information(
                self,
                "No Checkable Mods",
                "None of the mods in this panel have a source URL set.\n\n"
                "Add a GitHub Releases URL in a mod's Edit dialog to enable update checking."
            )
            return

        self.emit_status("Checking for updates…")
        self._updates_btn.setEnabled(False)

        # We collect results; since this is a background thread we accumulate
        # and show a dialog when done.
        results: list = []
        names = {mod.id: mod.name for mod in mods_with_source}

        def _on_result(mod_id: str, has_update):
            results.append((names.get(mod_id, mod_id), has_update))

        def _on_complete(updates_found: int):
            self._update_results_ready.emit((results, len(mods_with_source), updates_found))

        # Use a temporarily-scoped db view for just this panel's mods
        class _ScopedDB:
            """Minimal DB wrapper that only returns mods in the current panel."""
            def __init__(self, db, mod_ids):
                self._db = db
                self._ids = set(mod_ids)
            def all(self):
                return [m for m in self._db.all() if m.id in self._ids]
            def apply_update_status(self, mod_id, source, version, has_update):
                return mod_id in self._ids and self._db.apply_update_status(
                    mod_id, source, version, has_update
                )

        scoped_db = _ScopedDB(self.db, [m.id for m in mods_with_source])
        self._update_checker = UpdateChecker(scoped_db)
        try:
            self._update_checker.start(on_result=_on_result, on_complete=_on_complete)
        except Exception as exc:
            self._update_checker = None
            self._updates_btn.setEnabled(True)
            logger.warning("Could not start update check: %s", exc)
            QMessageBox.warning(self, "Update Check Failed", f"Could not start update check: {exc}")

    def _show_update_results(self, result):
        results, total, updates_found = result
        self._update_checker = None
        self._updates_btn.setEnabled(True)
        self._apply_filter()
        unknown = total - sum(status is not None for _, status in results)
        if updates_found:
            update_names = "\n".join(f"  • {name}" for name, status in results if status is True)
            message = (
                f"🔔 {updates_found} update(s) available:\n\n{update_names}\n\n"
                "Mods with available updates are marked with '↑ Update'.\n"
                "To update, remove the mod and re-import the new version, "
                "or use 'Download from URL' in the Browse panel."
            )
        else:
            message = "No updates were found among the successfully checked mods."
        if unknown:
            message += (
                f"\n\n{unknown} mod(s) could not be checked. Only GitHub latest "
                "releases with numeric dotted versions are supported."
            )
        QMessageBox.information(self, "Update Check", message)
        self.emit_status(f"Update check complete — {updates_found} update(s) available")

    # ------------------------------------------------------------------
    # Import
    # ------------------------------------------------------------------

    def _import_mod(self):
        storage = self.config.mods_storage_path
        if not storage:
            QMessageBox.warning(
                self,
                "Storage Not Configured",
                "Please configure a Mod Storage folder in Settings first.",
            )
            return

        dlg = ImportModDialog(self.mod_type, self)
        if dlg.exec() != dlg.DialogCode.Accepted:
            return

        path = dlg.source_path
        meta = dlg.meta

        try:
            mod = self.manager.install_from_folder(
                source_path=path,
                mod_type=self.mod_type,
                dest_base=storage,
                name=meta.get("name", ""),
                author=meta.get("author", ""),
                version=meta.get("version", ""),
                description=meta.get("description", ""),
                game_id=meta.get("game_id", ""),
                source_url=meta.get("source_url", ""),
            )
            # Mod is enabled by default — deploy it immediately
            type_meta = _TYPE_META[self.mod_type]
            target_path = getattr(self.config, type_meta["deploy_key"], "")
            if target_path:
                count, warnings = self.manager.deploy_mod(mod.id, self.config)
                self.emit_status(f"Imported '{mod.name}' — deployed {count} to PCSX2")
                if warnings:
                    QMessageBox.warning(self, "Mod Deployment Warnings", "\n".join(warnings))
            else:
                self.emit_status(
                    f"Imported '{mod.name}' (configure PCSX2 path in Settings to deploy)"
                )
            self._invalidate_issue_state_cache()
            self._apply_filter()
        except Exception as exc:
            logger.warning("Could not import mod in mod panel: %s", exc)
            QMessageBox.critical(self, "Import Error", str(exc))
