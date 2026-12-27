"""My Library panel — per-game view of installed mods.

Scans the user's game library folder (set in Settings → Game Library Path),
displays each discovered PS2 disc image as a clickable game card, and lets
the user enable / disable individual mods that target that game.
"""

from __future__ import annotations

import logging
import os
import re
import time
import uuid
from copy import deepcopy
from pathlib import Path
from threading import Event, Thread
from typing import List, Optional

from PyQt6.QtCore import QObject, QTimer, Qt, pyqtSignal, pyqtSlot
from PyQt6.QtWidgets import (
    QCheckBox,
    QComboBox,
    QFrame,
    QGridLayout,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QMessageBox,
    QPushButton,
    QScrollArea,
    QSizePolicy,
    QSpinBox,
    QSplitter,
    QStackedWidget,
    QTextEdit,
    QToolButton,
    QVBoxLayout,
    QWidget,
)

from src.core.config_manager import save_config
from src.core.game_library import GameEntry, pcsx2_game_cache_path, scan_library
from src.core.game_registry import lookup_game_title, normalise_serial
from src.core.mod_manager import ModDatabase, ModManager
from src.core.mod_search import (
    MOD_SEARCH_HELP, MOD_SEARCH_HINT, compile_mod_query,
    mod_matches_query as _mod_matches_query,
)
from src.models.mod import AppConfig, ModInfo, ModType
from src.ui.base_panel import BasePanel

logger = logging.getLogger(__name__)


def _format_library_size(size_bytes: int) -> str:
    try:
        value = max(0, int(size_bytes))
    except (TypeError, ValueError):
        return "—"
    if value >= 1024 ** 3:
        return f"{value / (1024 ** 3):.1f} GB"
    if value >= 1024 ** 2:
        return f"{value / (1024 ** 2):.1f} MB"
    if value >= 1024:
        return f"{value / 1024:.0f} KB"
    return f"{value} B" if value else "—"


def _serial_key(value: str) -> str:
    """Canonicalize complete PS2 serials without matching embedded text."""
    serial = value.strip().upper() if isinstance(value, str) else ""
    if re.fullmatch(r"[A-Z]{4}[-_]?\d{5}", serial):
        return normalise_serial(serial)
    return serial


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

_TYPE_ICONS = {
    ModType.TEXTURE_PACK: "🎨",
    ModType.PNACH: "🔧",
    ModType.COVER_ART: "🖼️",
    ModType.SAVE_FILE: "💾",
    ModType.CHEAT: "⚡",
}

_TYPE_LABELS = {
    ModType.TEXTURE_PACK: "Texture Packs",
    ModType.PNACH: "PNACH Patches",
    ModType.COVER_ART: "Cover Art",
    ModType.SAVE_FILE: "Save Files",
    ModType.CHEAT: "Cheats",
}


def _fmt_size(size_bytes: int) -> str:
    if size_bytes < 1024:
        return f"{size_bytes} B"
    if size_bytes < 1024 ** 2:
        return f"{size_bytes / 1024:.1f} KB"
    if size_bytes < 1024 ** 3:
        return f"{size_bytes / 1024 ** 2:.1f} MB"
    return f"{size_bytes / 1024 ** 3:.2f} GB"


def _block_signals(widget, blocked: bool) -> None:
    setter = getattr(widget, "blockSignals", None)
    if callable(setter):
        setter(blocked)


def _library_ui_state(config: AppConfig) -> dict:
    ui_state = getattr(config, "ui_state", None)
    if not isinstance(ui_state, dict):
        ui_state = {}
        config.ui_state = ui_state
    library_state = ui_state.setdefault("library_panel", {})
    if not isinstance(library_state, dict):
        library_state = {}
        ui_state["library_panel"] = library_state
    return library_state


def _save_library_config(config: AppConfig, context: str) -> None:
    try:
        save_config(config)
    except Exception as exc:
        logger.warning("Could not save library panel config after %s: %s", context, exc)


def _pcsx2_game_cache_path(config: AppConfig) -> str:
    configured_root = getattr(config, "pcsx2_path", "") or ""
    if not configured_root.strip():
        return ""
    try:
        from src.core.pcsx2_layout import discover_pcsx2
        discovered = discover_pcsx2(configured_root)
        cache_path = discovered.get("game_cache_path", "")
        if cache_path:
            return str(cache_path)
    except Exception as exc:
        logger.debug("Could not resolve PCSX2 game cache through shared discovery: %s", exc)
    return pcsx2_game_cache_path(configured_root)


def _game_matches_search(game: GameEntry, terms: list[tuple[str, str]]) -> bool:
    if not terms:
        return True
    values = (
        game.title, game.serial, game.filename, game.path,
        game.region, game.disc_type if game.path else "", *game.crcs,
    )
    normalized = [
        (value.casefold(), "".join(ch for ch in value.casefold() if ch.isalnum()))
        for value in values
    ]
    return all(
        any(text in value or (compact and compact in compact_value)
            for value, compact_value in normalized)
        for text, compact in terms
    )


def _game_cover_candidates(game: GameEntry, config: AppConfig) -> list[Path]:
    if not game.serial:
        return []
    from src.core.config_manager import THUMBNAILS_DIR
    roots = []
    cover_dir = getattr(config, "cover_art_path", "") or ""
    if cover_dir and Path(cover_dir).is_dir():
        roots.append(Path(cover_dir))
    roots.append(THUMBNAILS_DIR)
    candidates = []
    for root in roots:
        for extension in (".jpg", ".jpeg", ".png", ".webp"):
            candidates.extend((
                root / f"{game.serial}{extension}",
                root / f"{game.serial.lower()}{extension}",
                root / f"{game.serial.replace('-', '_')}{extension}",
            ))
    return candidates


def _reconcile_disc_entries(games: list[GameEntry]) -> list[GameEntry]:
    """Keep each image distinct; serial/CRC overlap cannot prove identical variants."""
    return list(games)


# ---------------------------------------------------------------------------
# Single mod row shown inside a game card's mod section
# ---------------------------------------------------------------------------

class _ModRow(QFrame):
    """A compact row showing a mod with an enable/disable toggle."""

    toggle_requested = pyqtSignal(str, bool)
    manage_game_requested = pyqtSignal(str)
    priority_requested = pyqtSignal(str, int)
    browse_textures_requested = pyqtSignal(str)

    def __init__(
        self, mod: ModInfo, db: ModDatabase, parent=None, *,
        show_game_action=False, show_priority_action=False,
    ):
        super().__init__(parent)
        self.mod = mod
        self.db = db
        self.setObjectName("mod_row")
        self.setFrameShape(QFrame.Shape.NoFrame)
        layout = QHBoxLayout(self)
        layout.setContentsMargins(4, 2, 4, 2)
        layout.setSpacing(8)

        # Type icon
        icon_lbl = QLabel(_TYPE_ICONS.get(mod.mod_type, "📦"))
        icon_lbl.setFixedWidth(20)
        icon_lbl.setStyleSheet("font-size: 13px;")
        layout.addWidget(icon_lbl)

        # Name
        name_lbl = QLabel(mod.name)
        name_lbl.setTextFormat(Qt.TextFormat.PlainText)
        name_lbl.setStyleSheet("color: #c8c8e8; font-size: 12px;")
        name_lbl.setWordWrap(True)
        name_lbl.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Preferred)
        info = QVBoxLayout()
        info.setSpacing(2)
        info.addWidget(name_lbl)
        if mod.author and mod.author not in ("Unknown", ""):
            auth_lbl = QLabel(f"by {mod.author}")
            auth_lbl.setTextFormat(Qt.TextFormat.PlainText)
            auth_lbl.setStyleSheet("color: #6070a0; font-size: 10px;")
            auth_lbl.setWordWrap(True)
            info.addWidget(auth_lbl)
        if show_game_action:
            serial = _serial_key(mod.game_id)
            game_title = lookup_game_title(serial) if serial else ""
            game_text = (
                f"Linked game · {game_title or serial} · {serial}"
                if serial else "Compatibility unknown · no game association"
            )
            game_lbl = QLabel(game_text)
            game_lbl.setObjectName("mod_compatibility")
            game_lbl.setTextFormat(Qt.TextFormat.PlainText)
            game_lbl.setStyleSheet("color: #707090; font-size: 10px;")
            game_lbl.setWordWrap(True)
            game_lbl.setToolTip(
                "The saved game association is metadata only; this view does not "
                "verify CRC or runtime compatibility."
                if serial else
                "This mod has no saved game association, so compatibility cannot be inferred."
            )
            info.addWidget(game_lbl)
        layout.addLayout(info, 1)

        # Type label
        type_lbl = QLabel(_TYPE_LABELS.get(mod.mod_type, ""))
        type_lbl.setStyleSheet("color: #50507a; font-size: 10px;")
        type_lbl.setFixedWidth(100)
        layout.addWidget(type_lbl)

        if show_game_action and _serial_key(mod.game_id):
            game_btn = QPushButton("🎮")
            game_btn.setAccessibleName(f"Manage {mod.game_id} in By Game")
            game_btn.setToolTip(
                "Open this game's shared By Game management view, including all content types."
            )
            game_btn.clicked.connect(
                lambda _checked=False, serial=mod.game_id:
                self.manage_game_requested.emit(serial)
            )
            layout.addWidget(game_btn)

        if show_game_action and mod.mod_type == ModType.TEXTURE_PACK:
            textures_btn = QPushButton("Textures")
            textures_btn.setAccessibleName(f"Browse textures and providers for {mod.name}")
            textures_btn.setToolTip("Inspect this pack in the shared texture browser.")
            textures_btn.clicked.connect(
                lambda _checked=False, mid=mod.id: self.browse_textures_requested.emit(mid)
            )
            layout.addWidget(textures_btn)

        if show_priority_action and mod.mod_type in (
            ModType.TEXTURE_PACK, ModType.PNACH, ModType.CHEAT, ModType.COVER_ART,
        ):
            priority = QSpinBox()
            priority.setRange(-1000000, 1000000)
            priority.setValue(int(mod.priority))
            priority.setAccessibleName(f"Priority for {mod.name}")
            priority.setToolTip(
                "Higher priority wins applicable deployment conflicts. "
                "Changing priority reconciles deployed files."
            )
            priority.setFixedWidth(88)
            self._priority_spin = priority
            layout.addWidget(priority)
            priority_btn = QPushButton("Apply")
            priority_btn.setAccessibleName(f"Apply priority for {mod.name}")
            priority_btn.clicked.connect(
                lambda _checked=False, mid=mod.id, spin=priority:
                self.priority_requested.emit(mid, spin.value())
            )
            layout.addWidget(priority_btn)

        # Enable/disable toggle button
        self._toggle_btn = QPushButton()
        self._toggle_btn.setFixedSize(100, 28)
        self._toggle_btn.clicked.connect(self._on_toggle)
        layout.addWidget(self._toggle_btn)
        self._refresh_toggle()

    def _refresh_toggle(self):
        action = "Disable" if self.mod.enabled else "Enable"
        self._toggle_btn.setAccessibleName(f"{action} {self.mod.name}")
        self._toggle_btn.setToolTip(
            "Change this library flag only; live memory-card files are never copied or removed."
            if self.mod.mod_type == ModType.SAVE_FILE else
            f"{action} this mod and reconcile its configured PCSX2 destination. "
            "Other enabled mods of the affected type are re-deployed to preserve priorities and shared files."
        )
        if self.mod.enabled:
            self._toggle_btn.setText("✅ Enabled")
            self._toggle_btn.setStyleSheet(
                "background:#1a4a1a; color:#60d060; border-radius:4px;"
                "font-size:10px; font-weight:bold;"
            )
        else:
            self._toggle_btn.setText("🔴 Disabled")
            self._toggle_btn.setStyleSheet(
                "background:#2a0a0a; color:#a03030; border-radius:4px;"
                "font-size:10px; font-weight:bold;"
            )

    def _on_toggle(self):
        self.toggle_requested.emit(self.mod.id, not self.mod.enabled)


# ---------------------------------------------------------------------------
# Conflict mini-badge shown on a game card
# ---------------------------------------------------------------------------

class _ConflictBadge(QLabel):
    def __init__(self, count: int, parent=None):
        super().__init__(parent)
        self.setText(f"  ⚠ {count} conflict(s)  ")
        self.setStyleSheet(
            "background:#4a1a00; color:#ff9060; border-radius:4px;"
            "font-size:11px; font-weight:bold; padding:2px 6px;"
        )
        self.setToolTip(
            "These mods share overlapping files. Use the Conflicts button "
            "in the relevant mod panel to resolve them."
        )


# ---------------------------------------------------------------------------
# Per-game detail view (right pane)
# ---------------------------------------------------------------------------

class _GameDetailPane(QWidget):
    """Shows mods installed for one specific game."""

    enabled_requested = pyqtSignal(object, str, bool)
    browse_requested = pyqtSignal(str)  # emits game serial
    browse_textures_requested = pyqtSignal(str)  # emits an existing texture-pack ID
    browse_game_textures_requested = pyqtSignal(object)  # emits the selected GameEntry
    workspace_requested = pyqtSignal(str, object)  # emits workspace key and GameEntry
    manage_game_patches = pyqtSignal(object)  # emits the selected GameEntry

    def __init__(self, db: ModDatabase, config: AppConfig, parent=None):
        super().__init__(parent)
        self.db = db
        self.config = config
        self._game: Optional[GameEntry] = None
        self._root = QVBoxLayout(self)
        self._root.setContentsMargins(0, 0, 0, 0)
        self._root.setSpacing(0)

        # Placeholder when no game is selected
        self._placeholder = QLabel(
            "← Select a game from the list to manage its mods"
        )
        self._placeholder.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self._placeholder.setStyleSheet("color: #50507a; font-size: 14px;")
        self._root.addWidget(self._placeholder)

        self._scroll = QScrollArea()
        self._scroll.setWidgetResizable(True)
        self._scroll.setFrameShape(QFrame.Shape.NoFrame)
        self._scroll.setVisible(False)
        self._root.addWidget(self._scroll, 1)

    def show_game(self, game: GameEntry):
        self._game = game
        self._placeholder.setVisible(False)
        self._scroll.setVisible(True)
        self._rebuild()

    def clear_game(self):
        self._game = None
        self._scroll.setVisible(False)
        self._placeholder.setVisible(True)

    def _rebuild(self):
        if not self._game:
            return

        container = QWidget()
        layout = QVBoxLayout(container)
        layout.setContentsMargins(16, 16, 16, 16)
        layout.setSpacing(12)

        serial = _serial_key(self._game.serial)
        game_mods = [
            mod for mod in self.db.all()
            if serial and mod.game_id and _serial_key(mod.game_id) == serial
        ]
        texture_mods = sorted(
            (mod for mod in game_mods if mod.mod_type == ModType.TEXTURE_PACK),
            key=lambda mod: ((mod.name or mod.id).casefold(), mod.id),
        )

        # ── Header ──────────────────────────────────────────────────────────
        header_row = QHBoxLayout()
        title_lbl = QLabel(self._game.display_name)
        title_lbl.setStyleSheet(
            "font-size: 18px; font-weight: bold; color: #e0e0ff;"
        )
        title_lbl.setWordWrap(True)  # issue #22: wrap long titles so they don't get cut off
        header_row.addWidget(title_lbl, 1)

        if self._game.serial:
            serial_lbl = QLabel(self._game.serial)
            serial_lbl.setStyleSheet(
                "font-size: 12px; color: #5070c0; font-family: monospace;"
            )
            header_row.addWidget(serial_lbl)

        layout.addLayout(header_row)
        actions_label = QLabel("Manage this game")
        actions_label.setStyleSheet("font-size: 12px; font-weight: bold; color: #a0a0d0;")
        layout.addWidget(actions_label)
        game_actions = QGridLayout()
        game_actions.setHorizontalSpacing(8)
        game_actions.setVerticalSpacing(6)
        serial = self._game.serial or ""
        linked_enabled = bool(serial)

        summary_parts = [
            f"{len(game_mods)} serial-linked mod(s)",
            f"{sum(bool(mod.enabled) for mod in game_mods)} enabled",
            f"{len(texture_mods)} texture pack(s)",
            f"{sum(mod.mod_type in (ModType.PNACH, ModType.CHEAT) for mod in game_mods)} cheats/patches",
            f"{sum(mod.mod_type == ModType.COVER_ART for mod in game_mods)} cover item(s)",
        ]
        summary = QLabel(" • ".join(summary_parts))
        summary.setObjectName("game_mod_summary")
        summary.setWordWrap(True)
        summary.setAccessibleName(f"Installed content summary for {self._game.display_name}")
        summary.setToolTip(
            "Installed mods are associated by game serial, not verified against this exact release."
        )
        layout.addWidget(summary)
        identity_note = QLabel(
            "Serial association only; release compatibility is unverified. "
            "Different modified disc images remain separate library entries."
            if serial else
            "This game has no verified serial, so installed-mod associations are unavailable."
        )
        identity_note.setObjectName("game_association_notice")
        identity_note.setWordWrap(True)
        identity_note.setStyleSheet("color:#a0a0b0; font-size:10px;")
        layout.addWidget(identity_note)

        def add_action(text, accessible, tooltip, row, column, callback, enabled=True):
            button = QPushButton(text)
            button.setAccessibleName(accessible)
            button.setToolTip(tooltip)
            button.setEnabled(enabled)
            button.setMinimumHeight(34)
            button.setSizePolicy(
                QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Preferred,
            )
            button.clicked.connect(callback)
            game_actions.addWidget(button, row, column)
            return button

        add_action(
            "🌐 Browse Catalogue", f"Browse catalogue for {serial or self._game.display_name}",
            "Open Discover filtered to this game's serial.", 0, 0,
            lambda _checked=False, value=serial: self.browse_requested.emit(value),
            linked_enabled,
        )
        add_action(
            "⬆⬇ Load Order", f"Manage load order for {serial or self._game.display_name}",
            "Manage priorities for mods associated with this serial.", 0, 1,
            lambda: self._open_load_order(serial), linked_enabled,
        )
        patches_btn = add_action(
            "🔧 Cheats && Patches", f"Manage cheats and patches for {serial or self._game.display_name}",
            "Open the existing cheats and patches workspace for this game.",
            1, 0, self._open_game_patches, bool(self._game.crcs),
        )
        patches_btn.setToolTip(
            "A known disc CRC is required for game-specific patch lookup."
            if not self._game.crcs else patches_btn.toolTip()
        )
        textures_btn = add_action(
            "🎨 Textures & Conflicts",
            f"Compare all texture providers for {self._game.display_name}",
            "Browse collections and compare all installed packs linked to this game's serial.",
            1, 1,
            lambda: self.browse_game_textures_requested.emit(self._game),
            bool(texture_mods),
        )
        textures_btn.setToolTip(
            "No installed texture pack is associated with this game's serial."
            if not texture_mods else textures_btn.toolTip()
        )
        workspace_actions = (
            ("📦 All Mods", "all_mods", "Show installed mods filtered to this serial."),
            ("👤 Profiles", "profiles", "Manage the existing mod profiles."),
            ("💾 Memory Cards & Saves", "memory_cards", "Open memory cards and save management."),
            ("🖼 Cover Artwork", "cover_art", "Open installed cover artwork for this game."),
            ("⚙ Emulator Settings", "settings", "Open emulator and application settings."),
        )
        for index, (label, key, tooltip) in enumerate(workspace_actions, start=4):
            add_action(
                label, f"{label.split(' ', 1)[-1]} for {self._game.display_name}",
                tooltip, index // 2, index % 2,
                lambda _checked=False, action=key: self.workspace_requested.emit(action, self._game),
                key != "all_mods" or linked_enabled,
            )

        layout.addLayout(game_actions)

        # ── Identity row: serial, region, disc type, CRCs, file path ────────
        id_parts: list[str] = []
        if self._game.serial:
            id_parts.append(self._game.serial)
        if self._game.region:
            id_parts.append(self._game.region)
        id_parts.append(self._game.disc_type)

        id_row = QHBoxLayout()
        id_row.setSpacing(6)

        if id_parts:
            identity_lbl = QLabel("  •  ".join(id_parts))
            identity_lbl.setStyleSheet(
                "color: #7070a0; font-size: 11px; font-family: monospace;"
            )
            id_row.addWidget(identity_lbl)

        # CRC badge(s) — each CRC is important for PCSX2
        for crc in self._game.crcs:
            crc_lbl = QLabel(f"CRC: {crc}")
            crc_lbl.setToolTip(
                f"PCSX2 CRC: {crc}\n"
                "This is the game's internal checksum used by PCSX2 to name\n"
                "PNACH cheat files and texture replacement folders."
            )
            crc_lbl.setStyleSheet(
                "background:#0a1a0a; color:#40c060; border:1px solid #205020;"
                "border-radius:3px; font-size:10px; font-family:monospace;"
                "padding:1px 5px;"
            )
            id_row.addWidget(crc_lbl)

        id_row.addStretch()
        layout.addLayout(id_row)

        if self._game.path:
            file_parts = [f"📁 {Path(self._game.path).name}"]
            if self._game.size_bytes:
                file_parts.append(_fmt_size(self._game.size_bytes))
            path_lbl = QLabel("  •  ".join(file_parts))
            path_lbl.setStyleSheet("color: #50507a; font-size: 11px;")
            path_lbl.setToolTip(self._game.path)
            layout.addWidget(path_lbl)

        self._add_pcsx2_game_settings(layout)

        sep = QFrame()
        sep.setFrameShape(QFrame.Shape.HLine)
        sep.setStyleSheet("color: #0f3460;")
        layout.addWidget(sep)

        # ── Find mods for this game ──────────────────────────────────────────
        # Detect conflicts among these mods
        mm = ModManager(self.db)
        conflicts = mm.detect_conflicts() if game_mods else []
        game_mod_ids = {m.id for m in game_mods}
        game_conflicts = [
            c for c in conflicts
            if c.mod_a_id in game_mod_ids or c.mod_b_id in game_mod_ids
        ]

        if not game_mods:
            empty_lbl = QLabel(
                "No mods installed for this game yet.\n\n"
                "Use the 🌐 Browse Catalogue button above to find mods, "
                "or import mods from the sidebar panels."
            )
            empty_lbl.setAlignment(Qt.AlignmentFlag.AlignCenter)
            empty_lbl.setStyleSheet("color: #50507a; font-size: 13px;")
            empty_lbl.setWordWrap(True)
            layout.addWidget(empty_lbl, 1)
        else:
            # ── Summary row ──────────────────────────────────────────────────
            enabled_count = sum(1 for m in game_mods if m.enabled)
            summary_row = QHBoxLayout()
            summary_lbl = QLabel(
                f"<b>{len(game_mods)}</b> mod(s) installed  •  "
                f"<b>{enabled_count}</b> enabled"
            )
            summary_lbl.setStyleSheet("color: #9090c0; font-size: 12px;")
            summary_lbl.setWordWrap(True)
            layout.addWidget(summary_lbl)

            # Quick enable-all / disable-all
            enable_count = sum(not mod.enabled for mod in game_mods)
            disable_count = len(game_mods) - enable_count
            enable_all_btn = QPushButton(f"Enable Game Mods ({enable_count})")
            enable_all_btn.setEnabled(bool(enable_count))
            enable_all_btn.setToolTip("Enable disabled mods for this game only, across all content types.")
            enable_all_btn.setFixedHeight(26)
            enable_all_btn.setStyleSheet(
                "background:#1a3a1a; color:#60d060; border-radius:4px;"
                "font-size:11px; padding:0 8px;"
            )

            disable_all_btn = QPushButton(f"Disable Game Mods ({disable_count})")
            disable_all_btn.setEnabled(bool(disable_count))
            disable_all_btn.setToolTip("Disable enabled mods for this game only, across all content types.")
            disable_all_btn.setFixedHeight(26)
            disable_all_btn.setStyleSheet(
                "background:#2a0a0a; color:#d06060; border-radius:4px;"
                "font-size:11px; padding:0 8px;"
            )

            enable_all_btn.clicked.connect(lambda: self._request_game_enabled(True))
            disable_all_btn.clicked.connect(lambda: self._request_game_enabled(False))
            summary_row.addWidget(enable_all_btn)
            summary_row.addWidget(disable_all_btn)
            layout.addLayout(summary_row)

            if game_conflicts:
                badge = _ConflictBadge(len(game_conflicts))
                layout.addWidget(badge)

            # ── Mod rows grouped by type ─────────────────────────────────────
            for mt in (
                ModType.TEXTURE_PACK,
                ModType.PNACH,
                ModType.COVER_ART,
                ModType.SAVE_FILE,
                ModType.CHEAT,
            ):
                type_mods = [m for m in game_mods if m.mod_type == mt]
                if not type_mods:
                    continue

                group_label = QLabel(
                    f"{_TYPE_ICONS[mt]}  {_TYPE_LABELS[mt]}"
                )
                group_label.setStyleSheet(
                    "font-weight: bold; color: #8090c0; font-size: 13px;"
                    "margin-top: 8px;"
                )
                layout.addWidget(group_label)

                for mod in type_mods:
                    row = _ModRow(mod, self.db)
                    row.toggle_requested.connect(self._request_mod_enabled)
                    layout.addWidget(row)

        layout.addStretch()
        self._scroll.setWidget(container)

    def _add_pcsx2_game_settings(self, layout):
        heading = QLabel("PCSX2 per-game settings (read-only)")
        heading.setStyleSheet("font-size: 13px; font-weight: bold; color: #a0a0d0;")
        layout.addWidget(heading)
        try:
            from src.core.pcsx2_layout import (
                discover_pcsx2, interpret_pcsx2_game_settings,
            )
            discovery = discover_pcsx2(getattr(self.config, "pcsx2_path", "") or "")
            matches = interpret_pcsx2_game_settings(self._game, discovery)
        except Exception as exc:
            logger.debug("Could not inspect per-game PCSX2 settings: %s", exc)
            matches = []
            discovery = {}

        if not matches:
            message = "No matching per-game configuration was discovered for this game."
            if discovery.get("game_settings_truncated"):
                message += " The bounded settings scan was truncated."
            label = QLabel(message)
            label.setWordWrap(True)
            label.setStyleSheet("color: #7070a0; font-size: 11px;")
            layout.addWidget(label)
            return

        confidence_labels = {
            "detected_crc": "CRC matches the local PCSX2 game-list identity",
            "known_crc": "CRC matches a known release; local disc CRC is unconfirmed",
            "serial_only": "Serial matches; CRC is unconfirmed",
        }
        relation_labels = {
            "overrides_shared": "per-game override",
            "matches_shared": "same as shared PCSX2.ini value",
            "game_specific": "not present in shared PCSX2.ini",
        }
        rendered_values = 0
        rendered_lines = 0
        preview_truncated = False
        for entry in matches[:5]:
            if rendered_lines >= 60:
                preview_truncated = True
                break
            lines = [
                f"{entry.get('filename', 'Per-game INI')} — "
                f"{confidence_labels.get(entry.get('match_confidence'), 'Identity unconfirmed')}",
            ]
            rendered_lines += 1
            settings = entry.get("interpretation", {})
            for section, options in sorted(
                settings.items(), key=lambda item: str(item[0]),
            ):
                if not isinstance(options, dict):
                    continue
                if rendered_lines >= 60:
                    preview_truncated = True
                    break
                lines.append(f"[{str(section)[:160]}]")
                rendered_lines += 1
                for key, value in sorted(
                    options.items(), key=lambda item: str(item[0]),
                ):
                    if rendered_values >= 40 or rendered_lines >= 60:
                        preview_truncated = True
                        break
                    if not isinstance(value, dict):
                        continue
                    relation = relation_labels.get(
                        value.get("relation"), "unclassified setting",
                    )
                    line = f"{str(key)[:120]} = {str(value.get('value', ''))[:240]}"
                    if value.get("relation") == "overrides_shared":
                        line += f" (shared: {str(value.get('shared_value', ''))[:120]})"
                    lines.append(f"{line} — {relation}")
                    rendered_values += 1
                    rendered_lines += 1
                if rendered_values >= 40 or rendered_lines >= 60:
                    break
            label = QLabel("\n".join(lines))
            label.setTextFormat(Qt.TextFormat.PlainText)
            label.setWordWrap(True)
            label.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
            label.setStyleSheet("color: #8080b0; font-size: 11px;")
            layout.addWidget(label)
            if rendered_values >= 40 or rendered_lines >= 60:
                preview_truncated = True
                break

        if len(matches) > 5 or preview_truncated:
            omitted = QLabel("Additional settings were omitted from this preview.")
            omitted.setWordWrap(True)
            omitted.setStyleSheet("color: #7070a0; font-size: 10px;")
            layout.addWidget(omitted)
        if discovery.get("game_settings_truncated"):
            truncated = QLabel("The bounded PCSX2 settings scan was truncated.")
            truncated.setStyleSheet("color: #a08050; font-size: 10px;")
            layout.addWidget(truncated)
        note = QLabel(
            "Explicit INI values are compared with PCSX2.ini; emulator defaults "
            "and fully resolved runtime behavior are not inferred."
        )
        note.setWordWrap(True)
        note.setStyleSheet("color: #7070a0; font-size: 10px;")
        layout.addWidget(note)

    def _request_mod_enabled(self, mod_id, enabled):
        self.enabled_requested.emit({mod_id: enabled}, "Single mod in By Game", False)

    def _request_game_enabled(self, enabled):
        if self._game is None or not self._game.serial:
            return
        serial = _serial_key(self._game.serial)
        states = {
            mod.id: enabled for mod in self.db.all()
            if mod.game_id and _serial_key(mod.game_id) == serial and mod.enabled != enabled
        }
        if states:
            self.enabled_requested.emit(states, f"Game {serial} — all installed content types", True)

    def _open_load_order(self, serial: str):
        """Open the Load Order dialog for *serial*."""
        from src.ui.widgets import LoadOrderDialog
        dlg = LoadOrderDialog(serial, self.db, parent=self)
        dlg.exec()

    def _open_game_patches(self):
        if not self._game:
            return
        self.manage_game_patches.emit(self._game)

    def _open_game_textures(self, texture_mods):
        if not self._game or not texture_mods:
            return
        if len(texture_mods) == 1:
            self.browse_textures_requested.emit(texture_mods[0].id)
            return
        from PyQt6.QtWidgets import QInputDialog

        labels = [
            f"{mod.name or mod.id} [{mod.id}]"
            for mod in texture_mods
        ]
        selected, accepted = QInputDialog.getItem(
            self, "Browse Game Textures",
            "Choose an installed texture pack to inspect. Provider comparison "
            "will include the other available packs for the same targets.",
            labels, 0, False,
        )
        if accepted and selected in labels:
            self.browse_textures_requested.emit(
                texture_mods[labels.index(selected)].id
            )


# ---------------------------------------------------------------------------
# Game card shown in the left list
# ---------------------------------------------------------------------------

class _GameCard(QFrame):
    """A clickable card representing one game in the library."""

    clicked = pyqtSignal(object)  # emits the GameEntry
    favorite_requested = pyqtSignal(str, bool)

    def __init__(self, game: GameEntry, mod_count: int, parent=None, config=None, thumbnail_pool=None):
        super().__init__(parent)
        self.game = game
        self.mod_count = mod_count
        self._config = config
        self._thumbnail_pool = thumbnail_pool or getattr(parent, "_thumbnail_pool", None)
        self._thumbnail_started = False
        self.setObjectName("card")
        self.setCursor(Qt.CursorShape.PointingHandCursor)

        focus_policy = getattr(getattr(Qt, "FocusPolicy", None), "StrongFocus", None)
        if focus_policy is not None:
            self.setFocusPolicy(focus_policy)
        self.setAccessibleName(f"Game card: {game.display_name}")
        self.setAccessibleDescription(
            "Press Enter or Space to select this game and manage its mods."
        )
        self._selected = False
        state = _library_ui_state(config) if config else {}
        self.cover_size = state.get("gallery_cover_size", 136)
        if type(self.cover_size) is not int or self.cover_size not in (96, 136, 176):
            self.cover_size = 136

        layout = QVBoxLayout(self)
        layout.setContentsMargins(10, 10, 10, 10)
        layout.setSpacing(6)
        self.setMinimumWidth(170)

        # Cover art is presentation-only; never trigger network access here.
        thumb_lbl = QLabel()
        cover_height = round(self.cover_size * 1.4)
        thumb_lbl.setFixedSize(self.cover_size, cover_height)
        thumb_lbl.setAlignment(Qt.AlignmentFlag.AlignCenter)
        thumb_lbl.setStyleSheet(
            "background:#10182b; border:1px solid #303d58; border-radius:5px;"
        )
        thumb_lbl.setText("🎮" if game.serial else "❔")
        thumb_lbl.setToolTip(
            "Cover artwork not available yet" if game.serial
            else "Unidentified disc image; no serial-based cover lookup is possible"
        )
        thumb_lbl.setStyleSheet(
            f"font-size:{max(28, self.cover_size // 2)}px; background:#10182b; "
            "border:1px solid #303d58; border-radius:5px;"
        )
        self._cover_label = thumb_lbl
        layout.addWidget(thumb_lbl, 0, Qt.AlignmentFlag.AlignHCenter)

        title_row = QHBoxLayout()
        name_lbl = QLabel(game.title or game.filename or game.serial or "Unidentified game")
        name_lbl.setObjectName("library_game_title")
        name_lbl.setTextFormat(Qt.TextFormat.PlainText)
        tooltip = game.path or "Tracked game with installed content; no disc image found"
        if len(getattr(game, "disc_paths", [])) > 1:
            tooltip += "\nDisc images:\n" + "\n".join(game.disc_paths)
        identity_source = getattr(game, "identity_source", "")
        if identity_source:
            tooltip += "\n" + identity_source
        name_lbl.setToolTip(tooltip)
        name_lbl.setStyleSheet("font-weight:700; color:#e4e9f5; font-size:13px;")
        name_lbl.setWordWrap(True)
        name_lbl.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Preferred)
        title_row.addWidget(name_lbl, 1)
        favorite = bool(getattr(game, "favorite", False))
        favorite_btn = QPushButton("★" if favorite else "☆")
        favorite_btn.setObjectName("library_game_favorite")
        favorite_btn.setCheckable(True)
        favorite_btn.setChecked(favorite)
        favorite_btn.setFlat(True)
        favorite_btn.setFixedSize(26, 26)
        favorite_btn.setAccessibleName(
            f"{'Remove' if favorite else 'Add'} {game.display_name} {'from' if favorite else 'to'} favorites"
        )
        self._favorite_button = favorite_btn
        favorite_btn.clicked.connect(
            lambda checked, serial=game.serial, path=game.path:
                self.favorite_requested.emit(path or serial, checked)
        )
        title_row.addWidget(favorite_btn)
        layout.addLayout(title_row)
        sub_parts = []
        if game.serial:
            sub_parts.append(game.serial)
        elif game.path:
            sub_parts.append("Unidentified disc")
        if game.region:
            sub_parts.append(game.region)
        sub_parts.append(game.disc_type if game.path else "No disc image")
        if game.size_bytes:
            sub_parts.append(_fmt_size(game.size_bytes))
        if len(getattr(game, "disc_paths", [])) > 1:
            sub_parts.append(f"{len(game.disc_paths)} discs")
        if sub_parts:
            sub_lbl = QLabel("  •  ".join(sub_parts))
            sub_lbl.setObjectName("library_game_identity")
            sub_lbl.setStyleSheet("color:#8794ad; font-size:10px;")
            sub_lbl.setWordWrap(True)
            layout.addWidget(sub_lbl)

        mod_label = f"{mod_count} installed mod(s)" if mod_count else "No installed mods"
        availability = "Owned disc" if game.path else "Tracked only"
        status = QLabel(f"{availability}  ·  {mod_label}")
        status.setObjectName("library_game_status")
        status.setStyleSheet("color:#90a4c5; font-size:10px;")
        status.setWordWrap(True)
        layout.addWidget(status)
        self.setMaximumWidth(self.cover_size + 52)

    def set_favorite(self, favorite: bool):
        favorite = bool(favorite)
        self.game.favorite = favorite
        self._favorite_button.blockSignals(True)
        self._favorite_button.setChecked(favorite)
        self._favorite_button.setText("★" if favorite else "☆")
        self._favorite_button.setAccessibleName(
            f"{'Remove' if favorite else 'Add'} {self.game.display_name} "
            f"{'from' if favorite else 'to'} favorites"
        )
        self._favorite_button.blockSignals(False)

    def showEvent(self, event):
        super().showEvent(event)
        if self._thumbnail_started or self._thumbnail_pool is None or not self.game.serial:
            return
        cover_path = next(
            (path for path in _game_cover_candidates(self.game, self._config) if path.is_file()),
            None,
        )
        if cover_path is None:
            return
        try:
            from PyQt6.QtCore import QObject, QRunnable, pyqtSignal

            class _Signals(QObject):
                loaded = pyqtSignal(str, object)

            class _Loader(QRunnable):
                def __init__(loader_self, path, size):
                    super().__init__()
                    loader_self.path = str(path)
                    loader_self.size = size
                    loader_self.signals = _Signals()

                def run(loader_self):
                    try:
                        from PyQt6.QtCore import QSize
                        from PyQt6.QtGui import QImageReader
                        reader = QImageReader(loader_self.path)
                        reader.setAutoTransform(True)
                        source = reader.size()
                        if source.isValid():
                            scale = min(
                                loader_self.size[0] / source.width(),
                                loader_self.size[1] / source.height(),
                            )
                            reader.setScaledSize(QSize(
                                max(1, round(source.width() * scale)),
                                max(1, round(source.height() * scale)),
                            ))
                        image = reader.read()
                        if image.isNull():
                            image = None
                    except Exception:
                        logger.debug("Could not load library cover thumbnail %s", loader_self.path)
                        image = None
                    loader_self.signals.loaded.emit(loader_self.path, image)

            loader = _Loader(cover_path, (self.cover_size, round(self.cover_size * 1.4)))
            loader.signals.loaded.connect(self._set_cover_image)
            self._cover_loader = loader
            self._thumbnail_started = True
            self._thumbnail_pool.start(loader)
        except (ImportError, AttributeError, RuntimeError):
            logger.debug("Asynchronous cover thumbnail loading is unavailable.")

    @pyqtSlot(str, object)
    def _set_cover_image(self, path, image):
        if image is None or self._cover_label is None:
            return
        from PyQt6.QtGui import QPixmap
        pixmap = QPixmap.fromImage(image)
        if not pixmap.isNull():
            self._cover_label.setText("")
            self._cover_label.setToolTip(path)
            self._cover_label.setPixmap(pixmap)

    def set_selected(self, selected: bool):
        self._selected = selected
        if selected:
            self.setStyleSheet(
                "QFrame#card { background: #1a2a4a; border: 1px solid #3060c0; }"
            )
        else:
            self.setStyleSheet("")

    def mousePressEvent(self, event):
        super().mousePressEvent(event)
        self.clicked.emit(self.game)

    def keyPressEvent(self, event):
        key = getattr(event, "key", lambda: None)()
        activate_keys = {
            getattr(getattr(Qt, "Key", None), "Key_Return", None),
            getattr(getattr(Qt, "Key", None), "Key_Enter", None),
            getattr(getattr(Qt, "Key", None), "Key_Space", None),
        }
        if key in activate_keys:
            accept = getattr(event, "accept", None)
            if callable(accept):
                accept()
            self.clicked.emit(self.game)
            return
        key_press = getattr(super(), "keyPressEvent", None)
        if callable(key_press):
            key_press(event)


# ---------------------------------------------------------------------------
# "View All Mods" flat pane — searchable, filterable list of all mods
# ---------------------------------------------------------------------------

class _AllModsPane(QWidget):
    """Flat list of every mod in the database with search/filter controls."""

    enabled_requested = pyqtSignal(object, str, bool)
    manage_game_requested = pyqtSignal(str)
    priority_requested = pyqtSignal(str, int)
    browse_textures_requested = pyqtSignal(str)

    def __init__(self, db: ModDatabase, config: AppConfig, parent=None):
        super().__init__(parent)
        self.db = db
        self.config = config
        self._state_persistence_enabled = False
        self._rows: list[_ModRow] = []
        self._build()
        self.refresh()

    # ------------------------------------------------------------------
    def _build(self):
        layout = QVBoxLayout(self)
        layout.setContentsMargins(8, 8, 8, 8)
        layout.setSpacing(6)

        # ── Filter bar ──────────────────────────────────────────────
        filter_bar = QHBoxLayout()
        filter_bar.setSpacing(6)

        search_lbl = QLabel("🔍")
        search_lbl.setStyleSheet("color: #70a0d0; font-size: 13px;")
        filter_bar.addWidget(search_lbl)

        self._search_edit = QLineEdit()
        self._search_edit.setPlaceholderText(
            "Search by name, game title, serial, author, tag, file, or source URL…"
        )
        self._search_edit.setClearButtonEnabled(True)
        self._search_edit.setAccessibleName("Search all installed mods")
        self._search_edit.setToolTip(MOD_SEARCH_HELP)
        self._search_edit.textChanged.connect(self._apply_filter)
        filter_bar.addWidget(self._search_edit, 1)

        type_lbl = QLabel("Type:")
        type_lbl.setStyleSheet("color: #9090b0; font-size: 11px;")
        filter_bar.addWidget(type_lbl)

        self._type_combo = QComboBox()
        self._type_combo.addItem("All types", "")
        for mt in ModType:
            self._type_combo.addItem(mt.value, mt.value)
        self._type_combo.currentIndexChanged.connect(self._apply_filter)
        filter_bar.addWidget(self._type_combo)

        status_lbl = QLabel("Status:")
        status_lbl.setStyleSheet("color: #9090b0; font-size: 11px;")
        filter_bar.addWidget(status_lbl)

        self._status_combo = QComboBox()
        self._status_combo.addItem("All", "all")
        self._status_combo.addItem("✅ Enabled", "enabled")
        self._status_combo.addItem("🔴 Disabled", "disabled")
        self._status_combo.currentIndexChanged.connect(self._apply_filter)
        filter_bar.addWidget(self._status_combo)

        layout.addLayout(filter_bar)
        scope_bar = QHBoxLayout()
        scope_bar.addWidget(QLabel("Game:"))
        self._game_combo = QComboBox()
        self._game_combo.setAccessibleName("Filter installed mods by game")
        self._game_combo.currentIndexChanged.connect(self._apply_filter)
        scope_bar.addWidget(self._game_combo, 1)
        scope_bar.addWidget(QLabel("Profile:"))
        self._profile_combo = QComboBox()
        self._profile_combo.setAccessibleName("Filter installed mods by profile")
        self._profile_combo.currentIndexChanged.connect(self._apply_filter)
        scope_bar.addWidget(self._profile_combo, 1)
        layout.addLayout(scope_bar)
        help_row = QHBoxLayout()
        hint = QLabel(MOD_SEARCH_HINT)
        hint.setWordWrap(True)
        hint.setToolTip(MOD_SEARCH_HELP)
        help_row.addWidget(hint, 1)
        self._clear_filters_btn = QPushButton("Clear Filters")
        self._clear_filters_btn.clicked.connect(self._clear_filters)
        help_row.addWidget(self._clear_filters_btn)
        layout.addLayout(help_row)

        self._count_lbl = QLabel("")
        self._count_lbl.setStyleSheet("color: #606080; font-size: 11px;")
        layout.addWidget(self._count_lbl)
        self._empty_lbl = QLabel()
        self._empty_lbl.setWordWrap(True)
        layout.addWidget(self._empty_lbl)

        # ── Scrollable mod list ──────────────────────────────────────
        scroll = QScrollArea()
        self._scroll = scroll
        scroll.setWidgetResizable(True)
        scroll.setFrameShape(QFrame.Shape.NoFrame)

        self._list_container = QWidget()
        self._list_layout = QVBoxLayout(self._list_container)
        self._list_layout.setContentsMargins(0, 0, 0, 0)
        self._list_layout.setSpacing(2)
        self._list_layout.addStretch()
        scroll.setWidget(self._list_container)
        layout.addWidget(scroll, 1)

    def _state_bucket(self) -> dict:
        state = _library_ui_state(self.config)
        pane_state = state.setdefault("all_mods", {})
        if not isinstance(pane_state, dict):
            pane_state = {}
            state["all_mods"] = pane_state
        return pane_state

    def restore_filter_state(self, state: dict) -> None:
        if not isinstance(state, dict):
            return

        should_save = False
        controls = [
            widget for widget in (
                self._search_edit, self._type_combo, self._status_combo,
                getattr(self, "_game_combo", None),
                getattr(self, "_profile_combo", None),
            ) if widget is not None
        ]
        for widget in controls:
            _block_signals(widget, True)
        try:
            self._search_edit.setText(str(state.get("search", "")))

            type_filter = str(state.get("type", "") or "")
            type_idx = self._type_combo.findData(type_filter)
            if type_idx >= 0:
                self._type_combo.setCurrentIndex(type_idx)
                state["type"] = type_filter
            else:
                logger.warning(
                    "Saved library-panel type filter %r is no longer available; using All Types",
                    type_filter,
                )
                self._type_combo.setCurrentIndex(0)
                state["type"] = ""
                should_save = True

            status_filter = str(state.get("status", "all") or "all")
            status_idx = self._status_combo.findData(status_filter)
            if status_idx >= 0:
                self._status_combo.setCurrentIndex(status_idx)
                state["status"] = status_filter
            else:
                logger.warning(
                    "Saved library-panel status filter %r is no longer available; using All",
                    status_filter,
                )
                self._status_combo.setCurrentIndex(0)
                state["status"] = "all"
                should_save = True
            for widget, key, default in (
                (getattr(self, "_game_combo", None), "game", ""),
                (getattr(self, "_profile_combo", None), "profile", ""),
            ):
                if widget is None:
                    continue
                value = str(state.get(key, default) or default)
                index = widget.findData(value)
                if index >= 0:
                    widget.setCurrentIndex(index)
                    state[key] = value
                else:
                    widget.setCurrentIndex(0)
                    state[key] = default
                    should_save = should_save or bool(value)
        finally:
            for widget in controls:
                _block_signals(widget, False)

        if should_save:
            _save_library_config(self.config, "sanitizing library panel filter state")

    def current_filter_state(self) -> dict:
        return {
            "search": self._search_edit.text(),
            "type": self._type_combo.currentData() or "",
            "status": self._status_combo.currentData() or "all",
            "game": (
                self._game_combo.currentData() or ""
                if hasattr(self, "_game_combo") else ""
            ),
            "profile": (
                self._profile_combo.currentData() or ""
                if hasattr(self, "_profile_combo") else ""
            ),
        }

    def filter_by_game(self, serial: str) -> bool:
        """Show the serial-linked inventory without changing other saved filters."""
        key = _serial_key(serial)
        if not key:
            return False
        index = self._game_combo.findData(key)
        if index < 0:
            return False
        self._game_combo.setCurrentIndex(index)
        return True

    def _save_filter_state(self, context: str) -> None:
        if not getattr(self, "_state_persistence_enabled", False):
            return
        self._state_bucket().update(self.current_filter_state())
        _save_library_config(self.config, context)

    # ------------------------------------------------------------------
    def refresh(self):
        """Reload all mods from the DB and re-apply the filter."""
        game_value = self._game_combo.currentData() or ""
        profile_value = self._profile_combo.currentData() or ""
        # Clear existing rows
        while self._list_layout.count():
            item = self._list_layout.takeAt(0)
            if item.widget():
                item.widget().deleteLater()
        self._rows.clear()

        all_mods = self.db.all()
        self._populate_scope_filters(all_mods, game_value, profile_value)
        for mod in sorted(all_mods, key=lambda m: (m.name or "").lower()):
            row = _ModRow(
                mod, self.db, show_game_action=True, show_priority_action=True,
            )
            row.toggle_requested.connect(self._request_mod_enabled)
            row.manage_game_requested.connect(self.manage_game_requested)
            row.priority_requested.connect(self.priority_requested)
            row.browse_textures_requested.connect(self.browse_textures_requested)
            self._rows.append(row)
            self._list_layout.addWidget(row)
        self._list_layout.addStretch()

        self._apply_filter()

    def _populate_scope_filters(self, mods, game_value, profile_value):
        self._game_combo.blockSignals(True)
        self._profile_combo.blockSignals(True)
        try:
            self._game_combo.clear()
            self._game_combo.addItem("All games", "")
            game_ids = sorted({
                _serial_key(mod.game_id)
                for mod in mods if _serial_key(mod.game_id)
            })
            for serial in game_ids:
                title = lookup_game_title(serial)
                self._game_combo.addItem(
                    f"{title} · {serial}" if title and title != serial else serial,
                    serial,
                )
            if any(not _serial_key(mod.game_id) for mod in mods):
                self._game_combo.addItem("Unassigned", "__unassigned__")
            game_index = self._game_combo.findData(game_value)
            self._game_combo.setCurrentIndex(max(0, game_index))

            self._profile_combo.clear()
            self._profile_combo.addItem("Any profile", "")
            self._profile_mod_ids = {}
            try:
                from src.core.config_manager import PROFILES_FILE
                from src.core.mod_profile import ModProfileManager
                profiles = ModProfileManager(str(PROFILES_FILE))
                active_name = profiles.get_active_name()
                if active_name:
                    active = profiles.get_active()
                    if active is not None:
                        self._profile_mod_ids["active"] = set(active.enabled_mods)
                        self._profile_combo.addItem(
                            f"Active profile · {active_name}", "active",
                        )
                for name in profiles.list_profiles():
                    profile = profiles.get_profile(name)
                    if profile is None:
                        continue
                    key = f"profile:{name}"
                    self._profile_mod_ids[key] = set(profile.enabled_mods)
                    self._profile_combo.addItem(name, key)
            except Exception as exc:
                logger.warning("Could not load profiles for All Mods filtering: %s", exc)
            profile_index = self._profile_combo.findData(profile_value)
            self._profile_combo.setCurrentIndex(max(0, profile_index))
        finally:
            self._game_combo.blockSignals(False)
            self._profile_combo.blockSignals(False)

    def focus_mod(self, mod_id: str) -> bool:
        mod = self.db.get(mod_id)
        if mod is None:
            return False
        self._search_edit.setText(mod.name)
        for row in self._rows:
            if row.mod.id == mod_id:
                self._scroll.ensureWidgetVisible(row)
                return True
        return False

    def _request_mod_enabled(self, mod_id, enabled):
        self.enabled_requested.emit({mod_id: enabled}, "Single mod in All Mods", False)

    def _request_priority(self, mod_id, priority):
        self.priority_requested.emit(mod_id, priority)

    # ------------------------------------------------------------------
    def _apply_filter(self):
        needle = self._search_edit.text().strip()
        search = compile_mod_query(needle)
        type_filter = self._type_combo.currentData() or ""
        status_filter = self._status_combo.currentData() or "all"
        game_filter = self._game_combo.currentData() or ""
        profile_filter = self._profile_combo.currentData() or ""
        profile_mod_ids = getattr(self, "_profile_mod_ids", {}).get(profile_filter)

        shown = 0
        for row in self._rows:
            mod = row.mod

            # Rich metadata search across local mod and game fields
            if not search.matches(mod):
                row.setVisible(False)
                continue

            game_id = _serial_key(mod.game_id)
            if game_filter == "__unassigned__" and game_id:
                row.setVisible(False)
                continue
            if game_filter and game_filter != "__unassigned__" and game_id != game_filter:
                row.setVisible(False)
                continue
            if profile_filter and (
                profile_mod_ids is None or mod.id not in profile_mod_ids
            ):
                row.setVisible(False)
                continue

            # Type filter
            if type_filter and mod.mod_type and mod.mod_type.value != type_filter:
                row.setVisible(False)
                continue

            # Status filter
            if status_filter == "enabled" and not mod.enabled:
                row.setVisible(False)
                continue
            if status_filter == "disabled" and mod.enabled:
                row.setVisible(False)
                continue

            row.setVisible(True)
            shown += 1

        total = len(self._rows)
        self._count_lbl.setText(
            f"Showing {shown} of {total} tracked mod(s) in library"
            + (" — no mods installed yet" if total == 0 else "")
        )
        self._empty_lbl.setText(
            "No mods match these filters. Use Clear Filters to show all installed mods."
            if total else "No installed mods yet. Import mods from a content panel or Browse."
        )
        self._empty_lbl.setVisible(shown == 0)
        self._save_filter_state("updating all-mods filters")

    def _clear_filters(self):
        for widget in (
            self._search_edit, self._type_combo, self._status_combo,
            self._game_combo, self._profile_combo,
        ):
            _block_signals(widget, True)
        try:
            self._search_edit.clear()
            self._type_combo.setCurrentIndex(0)
            self._status_combo.setCurrentIndex(0)
            self._game_combo.setCurrentIndex(0)
            self._profile_combo.setCurrentIndex(0)
        finally:
            for widget in (
                self._search_edit, self._type_combo, self._status_combo,
                self._game_combo, self._profile_combo,
            ):
                _block_signals(widget, False)
        self._apply_filter()


# ---------------------------------------------------------------------------
# My Library Panel
# ---------------------------------------------------------------------------

class _LibraryScanResult(QObject):
    finished = pyqtSignal(int, str, object, str)


class _LibraryCoverResult(QObject):
    progress = pyqtSignal(str, int, int, str)
    finished = pyqtSignal(str, object, str)


class _InstalledScanResult(QObject):
    finished = pyqtSignal(int, object, object, str)


def _installed_config_key(config):
    return tuple(getattr(config, name, "") or "" for name in (
        "pcsx2_path", "textures_path", "pnach_path", "cheats_path",
        "cover_art_path", "memcards_path", "partial_textures_path",
        "mods_storage_path",
    ))


def _installed_ownership_key(mods):
    return frozenset(
        (mod.id, mod.path, mod.discovered, frozenset(mod.deployed_files))
        for mod in mods
    )


class LibraryPanel(BasePanel):
    """
    Shows all PS2 disc images from the user's game library folder.
    Clicking a game opens a per-game mod management view on the right.
    """

    # Emitted when the user clicks "Browse Catalogue" for a specific serial
    browse_game = pyqtSignal(str)  # emits game serial
    manage_game_patches = pyqtSignal(object)  # emits the selected GameEntry
    open_workspace_requested = pyqtSignal(str, object)

    @property
    def config(self):
        return self._config

    @config.setter
    def config(self, config):
        self._config = config
        all_mods_pane = getattr(self, "_all_mods_pane", None)
        if all_mods_pane is not None:
            all_mods_pane.config = config

    def __init__(self, db: ModDatabase, config: AppConfig, parent=None):
        super().__init__("🎮  My Library", "Enable and disable mods for each game", parent)
        self.db = db
        self.config = config
        self.manager = ModManager(self.db)
        self._cards: list[_GameCard] = []
        self._shown_cards: list[_GameCard] = []
        self._selected_card: Optional[_GameCard] = None
        self._library_scan_cache_path: Optional[str] = None
        self._library_scan_cache: list[GameEntry] = []
        self._last_library_status: str = ""
        self._library_scan_error: str = ""
        self._library_scan_error_path: Optional[str] = None
        self._scan_generation = 0
        self._scan_requested_path: Optional[str] = None
        self._scan_requested_cache_path: Optional[str] = None
        self._scan_active = None
        self._scan_pending = None
        self._rendered_library_path: Optional[str] = None
        self._state_persistence_enabled = False
        self._library_view = "gallery"
        self._table_rendering = False
        self._cover_request_id = ""
        self._cover_stop = Event()
        self._cover_worker_result = None
        self._cover_thread = None
        self._mod_action_busy = False
        self._library_notice = ""
        self._mod_retry_states = {}
        self._mod_retry_scope = ""
        self._installed_generation = 0
        self._installed_active = None
        self._installed_pending = None
        self._installed_error = ""
        self._installed_stop = Event()
        stop = self._installed_stop
        cover_stop = self._cover_stop
        self.destroyed.connect(lambda *_: (stop.set(), cover_stop.set()))
        from PyQt6.QtWidgets import QApplication
        app = QApplication.instance()
        if app is not None:
            app.aboutToQuit.connect(self._stop_installed_discovery)
        self._build()

    # ------------------------------------------------------------------
    # Build
    # ------------------------------------------------------------------

    def _build(self):
        content = self._content_layout
        self._layout_state_timer = QTimer(self)
        self._layout_state_timer.setSingleShot(True)
        self._layout_state_timer.setInterval(250)
        self._layout_state_timer.timeout.connect(
            lambda: self._save_view_state("remembering Game Library layout")
        )

        # ── Toolbar ──────────────────────────────────────────────────────
        toolbar = QHBoxLayout()
        toolbar.setSpacing(8)

        refresh_btn = QPushButton("↺ Scan Library")
        refresh_btn.setObjectName("primary_btn")
        refresh_btn.setToolTip("Re-scan your game library folder and refresh the list")
        refresh_btn.clicked.connect(self.refresh)
        toolbar.addWidget(refresh_btn)

        # Issue #7: "Port installed content" button removed — content is detected automatically.
        # The conflict resolver is still available for manual conflict management.

        conflict_btn = QPushButton("⚠ Resolve Conflicts")
        conflict_btn.setToolTip(
            "Scan your installed PCSX2 content for conflicts:\n"
            "• Duplicate PNACH files across cheats/ and cheats_ws/\n"
            "• PNACH patches writing to the same memory address\n"
            "• Multiple cover-art images for the same serial\n"
            "• Duplicate texture files with identical content"
        )
        conflict_btn.clicked.connect(self._open_conflict_resolver)
        toolbar.addWidget(conflict_btn)

        from PyQt6.QtWidgets import QMenu
        self._covers_button = QToolButton()
        self._covers_button.setText("🎨 Covers")
        self._covers_button.setPopupMode(QToolButton.ToolButtonPopupMode.InstantPopup)
        self._covers_button.setToolTip("Download missing or refresh selected game artwork.")
        self._covers_menu = QMenu(self._covers_button)
        self._download_covers_action = self._covers_menu.addAction(
            "Download Missing Covers", self._download_missing_covers
        )
        self._refresh_cover_action = self._covers_menu.addAction(
            "Refresh Selected Cover", self._refresh_selected_cover
        )
        self._covers_button.setMenu(self._covers_menu)
        toolbar.addWidget(self._covers_button)

        toolbar.addStretch()

        # ── Profiles button ───────────────────────────────────────────────
        profiles_btn = QPushButton("👤 Profiles")
        profiles_btn.setToolTip(
            "Manage named mod profiles — save, load, and switch between "
            "preset configurations like 'Vanilla+' or 'HD Graphics'"
        )
        profiles_btn.clicked.connect(self._open_profiles_dialog)
        toolbar.addWidget(profiles_btn)

        # ── View mode toggle ──────────────────────────────────────────────
        self._by_game_btn = QPushButton("🎮 By Game")
        self._by_game_btn.setCheckable(True)
        self._by_game_btn.setChecked(True)
        self._by_game_btn.setToolTip("View mods grouped by game (default)")
        self._by_game_btn.clicked.connect(self._switch_to_by_game)
        toolbar.addWidget(self._by_game_btn)

        self._all_mods_btn = QPushButton("📋 All Mods")
        self._all_mods_btn.setCheckable(True)
        self._all_mods_btn.setChecked(False)
        self._all_mods_btn.setToolTip("View all installed mods in a flat searchable list")
        self._all_mods_btn.clicked.connect(self._switch_to_all_mods)
        toolbar.addWidget(self._all_mods_btn)

        self._gallery_btn = QPushButton("▦ Gallery")
        self._gallery_btn.setCheckable(True)
        self._gallery_btn.setChecked(True)
        self._gallery_btn.setToolTip("Show the responsive cover gallery.")
        self._gallery_btn.clicked.connect(lambda: self._switch_game_view("gallery"))
        toolbar.addWidget(self._gallery_btn)
        self._table_btn = QPushButton("☷ Table")
        self._table_btn.setCheckable(True)
        self._table_btn.setToolTip("Show the compact sortable game table.")
        self._table_btn.clicked.connect(lambda: self._switch_game_view("table"))
        toolbar.addWidget(self._table_btn)
        self._cover_size_combo = QComboBox()
        for label, size in (("Small covers", 96), ("Medium covers", 136), ("Large covers", 176)):
            self._cover_size_combo.addItem(label, size)
        self._cover_size_combo.setCurrentIndex(1)
        self._cover_size_combo.currentIndexChanged.connect(self._on_cover_size_changed)
        self._cover_size_combo.setAccessibleName("Game cover size")
        toolbar.addWidget(self._cover_size_combo)

        # Issue #20: count label placed on its own row below toolbar to avoid overflow
        content.addLayout(toolbar)

        # Count label on its own row so it never forces a horizontal scroll bar (issue #20)
        self._count_lbl = QLabel("")
        self._count_lbl.setStyleSheet("color: #7070a0; font-size: 12px;")
        self._count_lbl.setWordWrap(True)
        content.addWidget(self._count_lbl)
        self._scan_status = QLabel()
        self._scan_status.setWordWrap(True)
        self._scan_status.setTextFormat(Qt.TextFormat.PlainText)
        self._scan_status.setAccessibleName("Library scan status")
        self._scan_status.hide()
        content.addWidget(self._scan_status)
        from PyQt6.QtWidgets import QProgressBar
        self._scan_progress = QProgressBar()
        self._scan_progress.setRange(0, 0)
        self._scan_progress.setTextVisible(False)
        self._scan_progress.setAccessibleName("Background scan in progress")
        self._scan_progress.setToolTip("Scan duration is unknown; no percentage is available.")
        self._scan_progress.hide()
        content.addWidget(self._scan_progress)
        self._cover_progress_row = QHBoxLayout()
        self._cover_progress = QProgressBar()
        self._cover_progress.setTextVisible(True)
        self._cover_progress.setAccessibleName("Missing cover download progress")
        self._cover_progress.hide()
        self._cover_progress_row.addWidget(self._cover_progress, 1)
        self._cover_cancel_btn = QPushButton("Cancel cover downloads")
        self._cover_cancel_btn.clicked.connect(self._cancel_cover_downloads)
        self._cover_cancel_btn.hide()
        self._cover_progress_row.addWidget(self._cover_cancel_btn)
        content.addLayout(self._cover_progress_row)
        self._cover_status = QLabel()
        self._cover_status.setWordWrap(True)
        self._cover_status.hide()
        content.addWidget(self._cover_status)
        self._mod_feedback = QTextEdit()
        self._mod_feedback.setReadOnly(True)
        self._mod_feedback.setMaximumHeight(110)
        self._mod_feedback.setAccessibleName("Library mod action result")
        self._mod_feedback.hide()
        content.addWidget(self._mod_feedback)
        result_actions = QHBoxLayout()
        self._mod_retry_btn = QPushButton("Retry Original Action")
        self._mod_retry_btn.setToolTip(
            "Review and retry only the original mod IDs and requested states, even if filters now hide them."
        )
        self._mod_retry_btn.clicked.connect(self._retry_mod_action)
        self._mod_retry_btn.hide()
        result_actions.addWidget(self._mod_retry_btn)
        self._mod_dismiss_btn = QPushButton("Dismiss Result")
        self._mod_dismiss_btn.setToolTip("Forget this result and retry snapshot; this does not undo saved changes.")
        self._mod_dismiss_btn.clicked.connect(self._dismiss_mod_result)
        self._mod_dismiss_btn.hide()
        result_actions.addWidget(self._mod_dismiss_btn)
        result_actions.addStretch()
        content.addLayout(result_actions)

        # ── Mode stack: By Game (index 0) | All Mods (index 1) ──────────
        self._mode_stack = QStackedWidget()

        # ── By-Game widget ────────────────────────────────────────────────
        by_game_widget = QWidget()
        by_game_layout = QVBoxLayout(by_game_widget)
        by_game_layout.setContentsMargins(0, 0, 0, 0)

        self._game_search = QLineEdit()
        self._game_search.setPlaceholderText("Search titles, serials, files, paths, regions, or CRCs…")
        self._game_search.setAccessibleName("Search library games")
        self._game_search.setClearButtonEnabled(True)
        self._game_search.setToolTip(
            "All words must match, even across different game fields. "
            "Matching ignores case and punctuation. Search does not scan your folders."
        )
        self._game_search_timer = QTimer(self)
        self._game_search_timer.setSingleShot(True)
        self._game_search_timer.setInterval(180)
        self._game_search_timer.timeout.connect(self._on_game_filters_changed)
        self._game_search.textChanged.connect(lambda: self._game_search_timer.start())
        by_game_layout.addWidget(self._game_search)

        filters = QHBoxLayout()
        self._game_filter = QComboBox()
        self._game_filter.setAccessibleName("Filter library games")
        for label, value in (
            ("All games", "all"), ("With installed mods", "with_mods"),
            ("Without installed mods", "without_mods"), ("Disc images only", "disc"),
            ("Owned disc images", "owned"), ("Tracked only (no disc)", "tracked"),
            ("Favorites", "favorites"), ("Recently managed", "recent"),
        ):
            self._game_filter.addItem(label, value)
        self._game_filter.currentIndexChanged.connect(self._on_game_filters_changed)
        filters.addWidget(self._game_filter, 1)
        self._game_sort = QComboBox()
        self._game_sort.setAccessibleName("Sort library games")
        for label, value in (
            ("Title A–Z", "title"), ("Title Z–A", "title_desc"),
            ("Most installed mods", "mods"), ("Largest disc images", "size"),
            ("Serial", "serial"),
        ):
            self._game_sort.addItem(label, value)
        self._game_sort.currentIndexChanged.connect(self._on_game_filters_changed)
        filters.addWidget(self._game_sort, 1)
        self._clear_game_filters_btn = QPushButton("Clear Filters")
        self._clear_game_filters_btn.clicked.connect(self._clear_game_filters)
        filters.addWidget(self._clear_game_filters_btn)
        by_game_layout.addLayout(filters)
        self._game_empty = QLabel()
        self._game_empty.setWordWrap(True)
        self._game_empty.setTextFormat(Qt.TextFormat.PlainText)
        self._game_empty.hide()
        by_game_layout.addWidget(self._game_empty)

        try:
            from PyQt6.QtCore import QThreadPool
            self._thumbnail_pool = QThreadPool(self)
            self._thumbnail_pool.setMaxThreadCount(2)
        except (ImportError, AttributeError):
            self._thumbnail_pool = None

        self._splitter = QSplitter(Qt.Orientation.Horizontal)
        self._splitter.setChildrenCollapsible(False)
        self._splitter.splitterMoved.connect(
            lambda *_: self._schedule_layout_state_save()
        )
        self._splitter.setHandleWidth(4)

        # Left: game list
        left_widget = QWidget()
        left_layout = QVBoxLayout(left_widget)
        left_layout.setContentsMargins(0, 0, 0, 0)
        left_layout.setSpacing(0)

        from PyQt6.QtWidgets import QAbstractItemView, QHeaderView, QGridLayout, QTableWidget, QTableWidgetItem

        class _ResponsiveGameGridLayout(QGridLayout):
            def __init__(self, parent):
                super().__init__(parent)
                self.columns = 1
                self.setContentsMargins(4, 4, 4, 4)
                self.setHorizontalSpacing(10)
                self.setVerticalSpacing(10)

            def insertWidget(self, index, widget):
                index = max(0, int(index))
                self.addWidget(widget, index // self.columns, index % self.columns)

            def addStretch(self, _stretch=0):
                self.setRowStretch(max(0, (self.count() + self.columns - 1) // self.columns), 1)

            def set_columns(self, columns):
                columns = max(1, int(columns))
                if columns == self.columns:
                    return
                widgets = [self.itemAt(i).widget() for i in range(self.count())]
                widgets = [widget for widget in widgets if widget is not None]
                self.columns = columns
                for widget in widgets:
                    self.removeWidget(widget)
                for index, widget in enumerate(widgets):
                    self.addWidget(widget, index // columns, index % columns)
                for col in range(columns):
                    self.setColumnStretch(col, 1)

        self._scroll = QScrollArea()
        self._scroll.setWidgetResizable(True)
        self._scroll.setFrameShape(QFrame.Shape.NoFrame)

        self._list_container = QWidget()
        self._list_layout = _ResponsiveGameGridLayout(self._list_container)

        self._scroll.setWidget(self._list_container)
        self._game_view_stack = QStackedWidget()
        self._game_view_stack.addWidget(self._scroll)
        self._game_table = QTableWidget(0, 2)
        self._game_table.setAccessibleName("Game library table")
        self._game_table.setHorizontalHeaderLabels(
            ["Game", "Details"]
        )
        self._game_table.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        self._game_table.setSelectionMode(QAbstractItemView.SelectionMode.SingleSelection)
        self._game_table.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        self._game_table.setWordWrap(False)
        self._game_table.setSortingEnabled(True)
        self._game_table.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self._game_table.setWordWrap(True)
        header = self._game_table.horizontalHeader()
        header.setSectionResizeMode(0, QHeaderView.ResizeMode.Stretch)
        header.setSectionResizeMode(1, QHeaderView.ResizeMode.Interactive)
        self._game_table.setColumnWidth(1, 150)
        self._game_table.itemSelectionChanged.connect(self._on_game_table_selection)
        game_header = self._game_table.horizontalHeader()
        game_header.sectionResized.connect(lambda *_: self._schedule_layout_state_save())
        game_header.sectionMoved.connect(lambda *_: self._schedule_layout_state_save())
        game_header.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
        game_header.customContextMenuRequested.connect(self._show_game_column_menu)
        self._game_view_stack.addWidget(self._game_table)
        self._game_view_stack.setCurrentIndex(0)
        left_layout.addWidget(self._game_view_stack, 1)
        left_widget.setMinimumWidth(300)

        # Right: detail pane
        self._detail = _GameDetailPane(self.db, self.config)
        self._detail.enabled_requested.connect(self._run_mod_action)
        self._detail.browse_requested.connect(self.browse_game)
        self._detail.browse_textures_requested.connect(self._browse_mod_textures)
        self._detail.browse_game_textures_requested.connect(self._browse_game_textures)
        self._detail.workspace_requested.connect(self._on_game_workspace_requested)
        self._detail.manage_game_patches.connect(self.manage_game_patches)

        self._splitter.addWidget(left_widget)
        self._splitter.addWidget(self._detail)
        self._splitter.setStretchFactor(0, 1)
        self._splitter.setStretchFactor(1, 2)

        by_game_layout.addWidget(self._splitter)
        self._mode_stack.addWidget(by_game_widget)

        # ── All-Mods widget ───────────────────────────────────────────────
        self._all_mods_pane = _AllModsPane(self.db, self.config)
        self._all_mods_pane.enabled_requested.connect(self._run_mod_action)
        self._all_mods_pane.manage_game_requested.connect(
            self._manage_game_from_all_mods,
        )
        self._all_mods_pane.priority_requested.connect(self._apply_mod_priority)
        self._all_mods_pane.browse_textures_requested.connect(self._browse_mod_textures)
        self._mode_stack.addWidget(self._all_mods_pane)

        content.addWidget(self._mode_stack, 1)

        # Show tracked content immediately; discover live content independently.
        self._sync_installed_content()

        # Initial populate (By Game mode)
        self._populate()
        self._restore_view_state()
        self._all_mods_pane._state_persistence_enabled = True
        self._state_persistence_enabled = True

    # ------------------------------------------------------------------
    # View mode switching
    # ------------------------------------------------------------------

    def _switch_to_by_game(self):
        self._by_game_btn.setChecked(True)
        self._all_mods_btn.setChecked(False)
        self._mode_stack.setCurrentIndex(0)
        self._populate()
        self._save_view_state("switching library view to by-game")

    def _switch_to_all_mods(self):
        self._by_game_btn.setChecked(False)
        self._all_mods_btn.setChecked(True)
        self._mode_stack.setCurrentIndex(1)
        self._all_mods_pane.config = self.config
        self._all_mods_pane.refresh()
        total = len(self.db.all())
        enabled = sum(1 for m in self.db.all() if m.enabled)
        self._count_lbl.setText(
            f"Tracked mods in library: {total} total  •  {enabled} enabled"
        )
        self._save_view_state("switching library view to all-mods")

    def _manage_game_from_all_mods(self, serial: str):
        serial = _serial_key(serial)
        if not serial:
            return
        self._switch_to_by_game()
        self._game_filter.setCurrentIndex(0)
        self._game_search.setText(serial)
        self._game_search_timer.stop()
        self._apply_game_filters()
        cards = [
            item for item in self._shown_cards
            if _serial_key(item.game.serial) == serial
        ]
        if not cards:
            self.emit_status(
                f"No game record is currently available for {serial}; "
                "the mod remains accessible in All Mods."
            )
            return
        if len(cards) > 1:
            self.emit_status(
                f"Several distinct images match {serial}. Choose the intended "
                "variant in By Game; they were not combined."
            )
            return
        card = cards[0]
        self._on_game_clicked(card.game)
        self._scroll.ensureWidgetVisible(card)

    def _restore_view_state(self):
        state = _library_ui_state(self.config)
        self._restore_game_filter_state(state.get("by_game", {}))
        view = state.get("game_view", "gallery")
        self._switch_game_view(view if view in ("gallery", "table") else "gallery", save=False)
        if "_cover_size_combo" in self.__dict__:
            cover_size = state.get("gallery_cover_size", 136)
            cover_index = self._cover_size_combo.findData(cover_size)
            self._cover_size_combo.setCurrentIndex(cover_index if cover_index >= 0 else 1)
        splitter_sizes = state.get("workspace_splitter_sizes", [])
        if (
            "_splitter" in self.__dict__
            and isinstance(splitter_sizes, list) and len(splitter_sizes) == 2
            and all(type(value) is int and value > 0 for value in splitter_sizes)
        ):
            self._splitter.setSizes(splitter_sizes)
        widths = state.get("game_table_column_widths", [])
        if (
            "_game_table" in self.__dict__ and isinstance(widths, list)
            and len(widths) == self._game_table.columnCount()
        ):
            for index, value in enumerate(widths):
                if type(value) is int and value > 0:
                    self._game_table.setColumnWidth(index, value)
        visibility = state.get("game_table_hidden_columns", [])
        if (
            "_game_table" in self.__dict__ and isinstance(visibility, list)
            and len(visibility) == self._game_table.columnCount()
        ):
            for index, hidden in enumerate(visibility):
                if type(hidden) is bool:
                    self._game_table.setColumnHidden(index, hidden)
        order = state.get("game_table_column_order", [])
        if (
            "_game_table" in self.__dict__ and isinstance(order, list)
            and len(order) == self._game_table.columnCount()
        ):
            header = self._game_table.horizontalHeader()
            if all(type(visual) is int and 0 <= visual < len(order) for visual in order):
                for visual in range(len(order)):
                    logical = order.index(visual)
                    current = header.visualIndex(logical)
                    if current != visual:
                        header.moveSection(current, visual)
        all_mods_state = state.get("all_mods", {})
        if isinstance(all_mods_state, dict):
            self._all_mods_pane.restore_filter_state(all_mods_state)

        mode = str(state.get("mode", "by_game") or "by_game")
        if mode == "all_mods":
            self._switch_to_all_mods()
        else:
            self._switch_to_by_game()

    def _save_view_state(self, context: str):
        if not getattr(self, "_state_persistence_enabled", False):
            return
        state = _library_ui_state(self.config)
        state["mode"] = "all_mods" if self._mode_stack.currentIndex() == 1 else "by_game"
        state["game_view"] = getattr(self, "_library_view", "gallery")
        if "_cover_size_combo" in self.__dict__:
            state["gallery_cover_size"] = self._cover_size_combo.currentData() or 136
        if "_splitter" in self.__dict__:
            state["workspace_splitter_sizes"] = list(self._splitter.sizes())
        if "_game_table" in self.__dict__:
            state["game_table_column_widths"] = [
                self._game_table.columnWidth(index)
                for index in range(self._game_table.columnCount())
            ]
            header = self._game_table.horizontalHeader()
            state["game_table_column_order"] = [
                header.visualIndex(index) for index in range(self._game_table.columnCount())
            ]
            state["game_table_hidden_columns"] = [
                self._game_table.isColumnHidden(index)
                for index in range(self._game_table.columnCount())
            ]
        state["all_mods"] = self._all_mods_pane.current_filter_state()
        state["by_game"] = self._current_game_filter_state()
        selected_game = self._selected_game_state()
        if selected_game:
            state["selected_game"] = selected_game
        _save_library_config(self.config, context)

    def _schedule_layout_state_save(self):
        timer = self.__dict__.get("_layout_state_timer")
        if timer is not None and self._state_persistence_enabled:
            timer.start()

    def _show_game_column_menu(self, position):
        from PyQt6.QtWidgets import QMenu

        menu = QMenu(self)
        for column in range(self._game_table.columnCount()):
            action = menu.addAction(self._game_table.horizontalHeaderItem(column).text())
            action.setCheckable(True)
            action.setChecked(not self._game_table.isColumnHidden(column))
            action.toggled.connect(
                lambda visible, index=column: self._set_game_column_visible(index, visible)
            )
        menu.exec(self._game_table.horizontalHeader().mapToGlobal(position))

    def _set_game_column_visible(self, column, visible):
        visible_columns = [
            index for index in range(self._game_table.columnCount())
            if index != column and not self._game_table.isColumnHidden(index)
        ]
        if not visible and not visible_columns:
            return
        self._game_table.setColumnHidden(column, not visible)
        self._schedule_layout_state_save()

    def _switch_game_view(self, view: str, *, save=True):
        if view not in ("gallery", "table"):
            view = "gallery"
        self._library_view = view
        if "_game_view_stack" in self.__dict__:
            self._game_view_stack.setCurrentIndex(0 if view == "gallery" else 1)
            self._gallery_btn.setChecked(view == "gallery")
            self._table_btn.setChecked(view == "table")
            self._cover_size_combo.setVisible(view == "gallery")
            self._update_gallery_columns()
        if save:
            self._save_view_state("changing Game Library presentation")

    def _on_cover_size_changed(self, *_args):
        if not hasattr(self, "_cards"):
            return
        for card in self._cards:
            card.deleteLater()
        self._populate()
        self._save_view_state("changing Game Library cover size")

    def _update_gallery_columns(self):
        layout = self.__dict__.get("_list_layout")
        scroll = self.__dict__.get("_scroll")
        if (
            layout is None or scroll is None or "_cover_size_combo" not in self.__dict__
            or not hasattr(layout, "set_columns")
        ):
            return
        cover_size = self._cover_size_combo.currentData() or 136
        width = max(1, scroll.viewport().width())
        columns = max(1, min(8, width // (cover_size + 58)))
        for card in self._shown_cards:
            layout.removeWidget(card)
        layout.set_columns(columns)
        for index, card in enumerate(self._shown_cards):
            layout.insertWidget(index, card)

    def resizeEvent(self, event):
        super().resizeEvent(event)
        self._update_gallery_columns()

    def _current_game_filter_state(self) -> dict:
        return {
            "search": self._game_search.text(),
            "filter": self._game_filter.currentData(),
            "sort": self._game_sort.currentData(),
        }

    def _restore_game_filter_state(self, state):
        corrected = not isinstance(state, dict)
        state = state if isinstance(state, dict) else {}
        search = state.get("search", "")
        if not isinstance(search, str):
            search = ""
            corrected = True
        _block_signals(self._game_search, True)
        self._game_search.setText(search)
        _block_signals(self._game_search, False)
        for widget, key, default in (
            (self._game_filter, "filter", "all"), (self._game_sort, "sort", "title"),
        ):
            value = state.get(key, default)
            index = widget.findData(value) if isinstance(value, str) else -1
            if index < 0:
                index = 0
                corrected = True
            _block_signals(widget, True)
            widget.setCurrentIndex(index)
            _block_signals(widget, False)
        if corrected:
            logger.warning("Invalid saved Library game filters; restoring valid defaults")
            _library_ui_state(self.config)["by_game"] = self._current_game_filter_state()
            _save_library_config(self.config, "repairing Library game filters")

    def _on_game_filters_changed(self, *_args):
        self._game_search_timer.stop()
        if self._mode_stack.currentIndex() == 0:
            self._apply_game_filters()
        self._save_view_state("filtering Library games")

    def _clear_game_filters(self):
        self._game_search_timer.stop()
        for widget in (self._game_search, self._game_filter, self._game_sort):
            _block_signals(widget, True)
        self._game_search.clear()
        self._game_filter.setCurrentIndex(0)
        self._game_sort.setCurrentIndex(0)
        for widget in (self._game_search, self._game_filter, self._game_sort):
            _block_signals(widget, False)
        self._on_game_filters_changed()

    def _apply_game_filters(self):
        query = self._game_search.text().casefold()
        terms = [(word, "".join(ch for ch in word if ch.isalnum())) for word in query.split()]
        mode = self._game_filter.currentData()
        order = self._game_sort.currentData()

        def title_key(card):
            game = card.game
            return (
                (game.title or game.filename or game.serial).casefold(),
                game.serial.casefold(), game.path.casefold(),
            )

        ordered = sorted(self._cards, key=title_key, reverse=order == "title_desc")
        if order == "mods":
            ordered.sort(key=lambda card: -card.mod_count)
        elif order == "size":
            ordered.sort(key=lambda card: -card.game.size_bytes)
        elif order == "serial":
            ordered.sort(key=lambda card: (not bool(card.game.serial), card.game.serial.casefold()))
        self._shown_cards = []
        for card in self._cards:
            self._list_layout.removeWidget(card)
        state = _library_ui_state(self.config)
        favorite_values = state.get("favorite_game_keys", [])
        recent_values = state.get("recent_game_keys", [])
        favorite_keys = {
            value for value in favorite_values
            if isinstance(value, str)
        } if isinstance(favorite_values, list) else set()
        recent_keys = {
            value for value in recent_values
            if isinstance(value, str)
        } if isinstance(recent_values, list) else set()
        for card in ordered:
            card.game.favorite = self._game_key(card.game) in favorite_keys
            set_favorite = getattr(card, "set_favorite", None)
            if callable(set_favorite):
                set_favorite(card.game.favorite)
            visible = (
                (mode != "with_mods" or card.mod_count > 0)
                and (mode != "without_mods" or card.mod_count == 0)
                and (mode != "disc" or bool(card.game.path))
                and (mode != "owned" or bool(card.game.path))
                and (mode != "tracked" or not card.game.path)
                and (mode != "favorites" or card.game.favorite)
                and (mode != "recent" or self._game_key(card.game) in recent_keys)
                and _game_matches_search(card.game, terms)
            )
            card.setVisible(visible)
            if visible:
                self._list_layout.insertWidget(len(self._shown_cards), card)
                self._shown_cards.append(card)
        if self._selected_card is not None and self._selected_card not in self._shown_cards:
            self._selected_card.set_selected(False)
            self._selected_card = None
            self._detail.clear_game()
        if self._selected_card is None:
            self._restore_selected_game()
        self._render_game_table()
        self._update_gallery_columns()
        self._update_selected_cover_button()
        active = bool(terms) or mode != "all"
        self._clear_game_filters_btn.setEnabled(active or order != "title")
        if self._scan_active or self._scan_pending:
            message = (
                "No available games match yet; disc images are still loading. "
                "Use Clear Filters to show all available games."
            )
        else:
            message = "No games match these filters. Use Clear Filters to show all available games."
        library_notice = getattr(self, "_library_notice", "")
        if library_notice and not self._shown_cards:
            message = library_notice
        self._game_empty.setText(message)
        self._game_empty.setVisible(
            not self._shown_cards and (active or bool(library_notice))
        )
        if self._cards or active:
            prefix = "Library games"
            if self._scan_active or self._scan_pending:
                prefix = "Scanning disc images"
            elif self._library_scan_error:
                prefix = "Scan failed"
            disc_count = sum(
                len(getattr(card.game, "disc_paths", []) or ([card.game.path] if card.game.path else []))
                for card in self._shown_cards
            )
            game_records_with_disc = sum(bool(card.game.path) for card in self._shown_cards)
            with_mods = sum(card.mod_count > 0 for card in self._shown_cards)
            unidentified = sum(
                bool(card.game.path) and not card.game.serial for card in self._shown_cards
            )
            disc_summary = f"{disc_count} disc images"
            if disc_count != game_records_with_disc:
                disc_summary += f" across {game_records_with_disc} game record(s)"
            self._count_lbl.setText(
                f"{prefix}: {len(self._shown_cards)}/{len(self._cards)} shown"
                f" • {with_mods} with installed mods\n"
                f"{disc_summary}"
                f" • {len(self._shown_cards) - game_records_with_disc} tracked only"
                + (f" • {unidentified} unidentified" if unidentified else "")
            )

    @staticmethod
    def _game_key(game):
        path = str(getattr(game, "path", "") or "")
        if path:
            return f"path:{os.path.normcase(os.path.abspath(path))}"
        serial = _serial_key(str(getattr(game, "serial", "") or ""))
        return f"serial:{serial}" if serial else ""

    def _render_game_table(self):
        if "_game_table" not in self.__dict__:
            return
        from PyQt6.QtCore import Qt
        from PyQt6.QtWidgets import QTableWidgetItem

        table = self._game_table
        self._table_rendering = True
        sorting = table.isSortingEnabled()
        table.setSortingEnabled(False)
        table.setRowCount(len(self._shown_cards))
        selected_row = -1
        for row, card in enumerate(self._shown_cards):
            game = card.game
            identity = " · ".join(
                value for value in (
                    str(getattr(game, "serial", "") or ""),
                    str(getattr(game, "region", "") or ""),
                ) if value
            )
            status = "Owned disc" if game.path else "Tracked only"
            if game.path and not game.serial:
                status = "Unidentified disc"
            detail_text = " · ".join(
                value for value in (
                    identity,
                    status,
                    f"{card.mod_count} mod(s)",
                ) if value
            )
            values = (game.display_name, detail_text)
            for column, value in enumerate(values):
                item = QTableWidgetItem(value)
                item.setData(Qt.ItemDataRole.UserRole, self._game_key(game))
                item.setToolTip(
                    f"{game.display_name}\n{identity or 'No verified identity'}\n"
                    f"{status} · {card.mod_count} installed mod(s) · "
                    f"{_format_library_size(getattr(game, 'size_bytes', 0))}"
                    + (
                        "\nDisc images:\n" + "\n".join(game.disc_paths)
                        if len(getattr(game, "disc_paths", [])) > 1 else
                        ("\n" + game.path if game.path else "")
                    )
                )
                table.setItem(row, column, item)
            if card is self._selected_card:
                selected_row = row
        table.resizeRowsToContents()
        table.setSortingEnabled(sorting)
        if selected_row >= 0:
            selected_key = self._game_key(self._selected_card.game)
            for row in range(table.rowCount()):
                item = table.item(row, 0)
                if item is not None and item.data(Qt.ItemDataRole.UserRole) == selected_key:
                    table.selectRow(row)
                    break
        self._table_rendering = False

    def _on_game_table_selection(self):
        if self._table_rendering:
            return
        selected = self._game_table.selectedItems()
        if not selected:
            return
        key = selected[0].data(Qt.ItemDataRole.UserRole)
        card = next((card for card in self._shown_cards if self._game_key(card.game) == key), None)
        if card is not None:
            self._on_game_clicked(card.game)

    def _on_game_favorite_toggled(self, _identity: str, favorite: bool):
        state = _library_ui_state(self.config)
        saved_favorites = state.get("favorite_game_keys", [])
        favorites = {
            value for value in saved_favorites if isinstance(value, str)
        } if isinstance(saved_favorites, list) else set()
        game = next(
            (card.game for card in self._cards
             if _identity in (str(card.game.serial or ""), str(card.game.path or ""))),
            None,
        )
        key = self._game_key(game) if game else ""
        if favorite and key:
            favorites.add(key)
        else:
            favorites.discard(key)
        state["favorite_game_keys"] = sorted(favorites)
        self._apply_game_filters()
        self._save_view_state("updating Game Library favorites")

    def _selected_game_state(self) -> dict:
        card = getattr(self, "_selected_card", None)
        game = getattr(card, "game", None)
        if game is None:
            return {}
        path = str(getattr(game, "path", "") or "")
        serial = str(getattr(game, "serial", "") or "")
        title = str(getattr(game, "title", "") or "")
        if not any((path, serial, title)):
            return {}
        return {
            "path": path,
            "serial": _serial_key(serial),
            "title": title,
        }

    def _restore_selected_game(self) -> None:
        state = _library_ui_state(self.config)
        selected = state.get("selected_game", {})
        if not isinstance(selected, dict):
            logger.warning(
                "Saved library selected game state is invalid; clearing stale selection"
            )
            if state.pop("selected_game", None) is not None:
                _save_library_config(self.config, "clearing invalid selected game state")
            return

        target_path = str(selected.get("path", "") or "")
        target_serial = _serial_key(selected.get("serial", ""))
        if not target_path and not target_serial:
            return

        # Prefer an exact disc-image path before falling back to another disc
        # for the same serial.
        candidates = sorted(
            self._cards,
            key=lambda card: str(getattr(card.game, "path", "") or "") != target_path,
        )
        hidden_match = False
        for card in candidates:
            game = getattr(card, "game", None)
            if game is None:
                continue
            game_path = str(getattr(game, "path", "") or "")
            game_serial = _serial_key(getattr(game, "serial", ""))
            if target_path and game_path == target_path:
                if card not in self._shown_cards:
                    return
                card.set_selected(True)
                self._selected_card = card
                self._detail.show_game(game)
                return
            if (
                target_serial and game_serial == target_serial
                and not (target_path and (
                    self._scan_active or self._scan_pending or self._library_scan_error
                ))
            ):
                if card not in self._shown_cards:
                    hidden_match = True
                    continue
                card.set_selected(True)
                self._selected_card = card
                self._detail.show_game(game)
                return

        if hidden_match or self._scan_active or self._scan_pending or self._library_scan_error:
            return
        logger.warning(
            "Saved library selection path=%r serial=%r no longer matches a visible game; "
            "clearing stale selection",
            target_path,
            target_serial,
        )
        if state.pop("selected_game", None) is not None:
            _save_library_config(self.config, "clearing stale selected game state")

    # ------------------------------------------------------------------
    # Populate game list
    # ------------------------------------------------------------------

    def _populate(self):
        self._library_notice = ""
        self._last_library_status = ""
        library_path = getattr(self.config, "game_library_path", "") or ""
        if library_path != self._scan_requested_path:
            self._invalidate_library_scan_cache()
        games = self._scan_library(library_path) if library_path else []
        pending = games is None
        self._update_scan_status()
        using_previous = (
            (pending or bool(self._library_scan_error))
            and self._rendered_library_path == library_path
        )
        if using_previous:
            games = [card.game for card in self._cards if card.game.path]
        if games and not pending and not using_previous:
            games = _reconcile_disc_entries(games)
        if pending:
            self._last_library_status = "Scanning game library in the background…"
        elif self._library_scan_error:
            self._last_library_status = f"Could not scan game library folder: {library_path}"
            self.emit_status(self._last_library_status)

        # Clear current list
        while self._list_layout.count():
            item = self._list_layout.takeAt(0)
            if item.widget():
                item.widget().deleteLater()
        self._cards.clear()
        self._selected_card = None
        self._detail.clear_game()
        self._rendered_library_path = (
            library_path if using_previous or (not pending and not self._library_scan_error) else None
        )

        if not library_path:
            self._library_notice = (
                "Set a Game Library folder in Settings to discover disc images. "
                "Tracked games with installed content remain available."
            )
            self._last_library_status = "Game library path not configured."
            # Try to auto-detect from pcsx2_path
            pcsx2_path = getattr(self.config, "pcsx2_path", "") or ""
            auto_hint = ""
            if pcsx2_path:
                for sub in ("roms", "ISOs", "iso", "games", "Games"):
                    candidate = str(Path(pcsx2_path) / sub)
                    if Path(candidate).is_dir():
                        auto_hint = candidate
                        break

            if auto_hint:
                self._library_notice += f" A possible folder was found: {auto_hint}"
            self._count_lbl.setText("Not configured")
            self.emit_status(self._last_library_status)

            # Still show DB-tracked games even without a library path
            self._populate_db_games()
            self._apply_game_filters()
            return

        if pending and not using_previous:
            self._library_notice = "Scanning the configured folder for disc images…"
            self._populate_db_games()
            self._count_lbl.setText(f"Scanning disc images • {len(self._cards)} tracked game(s) available")
            self._apply_game_filters()
            return

        if self._library_scan_error and not using_previous:
            self._library_notice = (
                "Could not scan this folder. Check the path in Settings or use Scan Library to retry. "
                f"Tracked installed games remain available. Details: {self._library_scan_error}"
            )
            self._count_lbl.setText("Scan failed — showing installed mods only")
            self._populate_db_games()
            self._apply_game_filters()
            return

        if not games:
            self._library_notice = (
                "No PS2 disc images found. Check that the selected folder contains .iso, .chd, "
                "or other supported PS2 disc images."
            )
            self._count_lbl.setText("0 games")

            # Still show DB-tracked games even if no ISO files were found
            self._populate_db_games()
            self._apply_game_filters()
            return

        # Count mods per serial
        all_mods = self.db.all()
        mods_by_serial: dict[str, int] = {}
        for m in all_mods:
            if m.game_id:
                key = _serial_key(m.game_id)
                mods_by_serial[key] = mods_by_serial.get(key, 0) + 1

        # Track which serials are covered by library files
        library_serials: set[str] = set()
        for game in games:
            serial_key = _serial_key(game.serial)
            mod_count = mods_by_serial.get(serial_key, 0)
            card_options = {"config": self.config}
            if getattr(self, "_thumbnail_pool", None) is not None:
                card_options["thumbnail_pool"] = self._thumbnail_pool
            card = _GameCard(game, mod_count, **card_options)
            card.clicked.connect(self._on_game_clicked)
            card.favorite_requested.connect(self._on_game_favorite_toggled)
            self._list_layout.addWidget(card)
            self._cards.append(card)
            if serial_key:
                library_serials.add(serial_key)

        # Add DB-only games (have mods but no matching ISO in the library)
        db_only_games = self._get_db_only_games(library_serials, mods_by_serial)
        if db_only_games:
            for game, mod_count in db_only_games:
                card_options = {"config": self.config}
                if getattr(self, "_thumbnail_pool", None) is not None:
                    card_options["thumbnail_pool"] = self._thumbnail_pool
                card = _GameCard(game, mod_count, **card_options)
                card.clicked.connect(self._on_game_clicked)
                card.favorite_requested.connect(self._on_game_favorite_toggled)
                self._list_layout.addWidget(card)
                self._cards.append(card)

        self._list_layout.addStretch()

        total = len(games) + len(db_only_games)
        games_with_mods = sum(1 for g in games if mods_by_serial.get(_serial_key(g.serial), 0) > 0)
        games_with_mods += len(db_only_games)
        self._count_lbl.setText(
            f"Library games: {total} total  •  {games_with_mods} with installed mods"
        )
        self._apply_game_filters()

    def _invalidate_library_scan_cache(self) -> None:
        self._scan_generation += 1
        self._scan_requested_path = None
        self._scan_requested_cache_path = None
        self._scan_pending = None
        self._library_scan_cache_path = None
        self._library_scan_cache = []
        self._library_scan_error_path = None
        self._library_scan_error = ""

    def _scan_library(self, library_path: str) -> Optional[list[GameEntry]]:
        cache_path = _pcsx2_game_cache_path(self.config)
        if self.__dict__.get("_scan_requested_cache_path") != cache_path:
            self._invalidate_library_scan_cache()
            self._scan_requested_cache_path = cache_path
        if self._library_scan_cache_path == library_path:
            return list(self._library_scan_cache)
        if self._library_scan_error_path == library_path:
            return []
        if self._scan_requested_path != library_path:
            self._scan_generation += 1
            self._scan_requested_path = library_path
            self._scan_pending = (self._scan_generation, library_path)
            self._start_next_scan()
            if self._library_scan_error_path == library_path:
                return []
        return None

    def _start_next_scan(self):
        if self._scan_active is not None or self._scan_pending is None:
            return
        import threading
        generation, path = self._scan_pending
        cache_path = self._scan_requested_cache_path
        self._scan_pending = None
        self._scan_active = (generation, path)
        # A worker owns the relay independently of panel lifetime.
        result = _LibraryScanResult()
        result.finished.connect(self._on_library_scan_finished)

        def run():
            games, error = [], ""
            try:
                games = scan_library(path, recursive=True, strict=True, pcsx2_cache_path=cache_path)
            except Exception as exc:
                logger.warning("Could not scan game library folder %s: %s", path, exc)
                error = str(exc) or type(exc).__name__
            result.finished.emit(generation, path, games, error)
            result.deleteLater()

        try:
            threading.Thread(target=run, daemon=True).start()
        except RuntimeError as exc:
            logger.warning("Could not start game library scan: %s", exc)
            result.deleteLater()
            # Avoid re-entering list construction if thread creation fails.
            self._scan_active = None
            self._library_scan_error_path = path
            self._library_scan_error = str(exc) or type(exc).__name__

    @pyqtSlot(int, str, object, str)
    def _on_library_scan_finished(self, generation, path, games, error):
        if self._scan_active != (generation, path):
            return
        self._scan_active = None
        current_path = getattr(self.config, "game_library_path", "") or ""
        if (
            current_path != self._scan_requested_path
            or _pcsx2_game_cache_path(self.config) != self._scan_requested_cache_path
        ):
            self._invalidate_library_scan_cache()
            if current_path:
                self._scan_library(current_path)
        elif generation == self._scan_generation:
            if error:
                self._library_scan_error_path = path
                self._library_scan_error = error
            else:
                self._library_scan_cache_path = path
                self._library_scan_cache = list(games)
                self._library_scan_error_path = None
                self._library_scan_error = ""
        self._start_next_scan()
        self._update_scan_status()
        if self._mode_stack.currentIndex() == 0:
            self._populate()
        elif error and generation == self._scan_generation:
            self.emit_status("Game library scan failed; use Scan Library to retry.")

    def _update_scan_status(self):
        disc_active = bool(
            self._scan_pending or (
                self._scan_active
                and self._scan_active[1] == getattr(self, "_scan_requested_path", None)
            )
        )
        installed_active = bool(
            getattr(self, "_installed_active", None) or getattr(self, "_installed_pending", None)
        )
        if self._library_scan_error:
            message = (
                f"Disc-image scan failed: {self._library_scan_error}\n"
                "Showing previous results for this folder when available, plus tracked mods. "
                "Check Settings and use Scan Library to retry."
            )
        elif disc_active:
            message = (
                "Scanning disc images in the background; you can use the library or switch views. "
                "Previous results for the same folder and tracked mods remain available."
            )
            if self._scan_pending:
                message += " The latest folder is queued until the current scan finishes."
        else:
            message = ""
        if getattr(self, "_installed_error", ""):
            message += (
                f"\nInstalled-content scan failed: {self._installed_error}\n"
                "Tracked mods are still available. Use Scan Library to retry."
            )
        elif installed_active:
            message += "\nDiscovering installed content in the background; tracked mods remain available."
            if self._installed_pending:
                message += " The latest refresh is queued until the current scan finishes."
        message = message.lstrip("\n")
        self._scan_status.setText(message)
        self._scan_status.setVisible(bool(message))
        progress = getattr(self, "_scan_progress", None)
        if progress is not None:
            progress.setVisible(disc_active or installed_active)

    # ------------------------------------------------------------------
    # DB-game helpers
    # ------------------------------------------------------------------

    def _get_db_only_games(
        self,
        exclude_serials: set[str],
        serial_counts: Optional[dict[str, int]] = None,
    ) -> list[tuple[GameEntry, int]]:
        """Build GameEntry objects for serials in the mod DB that aren't in exclude_serials."""
        from src.core.game_registry import lookup_game_title
        if serial_counts is None:
            all_mods = self.db.all()
            serial_counts = {}
            for m in all_mods:
                if m.game_id:
                    key = _serial_key(m.game_id)
                    serial_counts[key] = serial_counts.get(key, 0) + 1

        result: list[tuple[GameEntry, int]] = []
        for serial, mod_count in sorted(serial_counts.items()):
            if serial in exclude_serials:
                continue
            title = lookup_game_title(serial) or serial
            entry = GameEntry(
                path="",
                filename="",
                serial=serial,
                title=title,
                size_bytes=0,
            )
            result.append((entry, mod_count))
        return result

    def _populate_db_games(self):
        """Add game cards for all serials that have mods in the DB."""
        db_only = self._get_db_only_games(set())
        if not db_only:
            return
        for game, mod_count in db_only:
            card_options = {"config": self.config}
            if getattr(self, "_thumbnail_pool", None) is not None:
                card_options["thumbnail_pool"] = self._thumbnail_pool
            card = _GameCard(game, mod_count, **card_options)
            card.clicked.connect(self._on_game_clicked)
            card.favorite_requested.connect(self._on_game_favorite_toggled)
            self._list_layout.addWidget(card)
            self._cards.append(card)
        self._list_layout.addStretch()
        self._count_lbl.setText(f"Tracked games with installed mods: {len(db_only)}")

    # ------------------------------------------------------------------
    # Handlers
    # ------------------------------------------------------------------

    def _on_game_clicked(self, game: GameEntry):
        card = next((card for card in self._shown_cards if card.game is game), None)
        if card is None:
            return
        # Deselect previous
        if self._selected_card:
            self._selected_card.set_selected(False)

        # Select new
        card.set_selected(True)
        self._selected_card = card
        state = _library_ui_state(self.config)
        saved_recent = state.get("recent_game_keys", [])
        if not isinstance(saved_recent, list):
            saved_recent = []
        recent = [
            item for item in saved_recent
            if isinstance(item, str) and item != self._game_key(game)
        ]
        if self._game_key(game):
            recent.insert(0, self._game_key(game))
        state["recent_game_keys"] = recent[:20]

        self._detail.show_game(game)
        self._update_selected_cover_button()
        self._save_view_state("selecting game in library")

    def _download_missing_covers(self):
        state = _library_ui_state(self.config)
        failed_at = state.get("cover_failure_times", {})
        if not isinstance(failed_at, dict):
            failed_at = {}
        now = time.time()
        failed_at = {
            key: value for key, value in failed_at.items()
            if isinstance(key, str) and self._is_recent_cover_failure(value, now, 30 * 24 * 60 * 60)
        }
        state["cover_failure_times"] = failed_at
        targets = {}
        skipped_recent = 0
        for card in self._cards:
            game = card.game
            serial = _serial_key(game.serial)
            if not serial or any(path.is_file() for path in _game_cover_candidates(game, self.config)):
                continue
            failure = failed_at.get(serial)
            if self._is_recent_cover_failure(failure, now, 24 * 60 * 60):
                skipped_recent += 1
                continue
            targets.setdefault(serial, game.title or game.display_name)
        self._start_cover_downloads(targets, skipped_recent=skipped_recent)

    @staticmethod
    def _is_recent_cover_failure(value, now, max_age):
        try:
            age = now - float(value)
        except (TypeError, ValueError):
            return False
        return 0 <= age < max_age

    def _refresh_selected_cover(self):
        if self._selected_card is None:
            return
        serial = _serial_key(self._selected_card.game.serial)
        if not serial:
            return
        self._start_cover_downloads(
            {serial: self._selected_card.game.title or self._selected_card.game.display_name},
        )

    def _start_cover_downloads(self, targets, *, skipped_recent=0):
        if self._cover_thread is not None and self._cover_thread.is_alive():
            return
        if not targets:
            message = "No missing covers found."
            if skipped_recent:
                message += f" {skipped_recent} recently failed download(s) were skipped."
            self._cover_status.setText(message)
            self._cover_status.show()
            return
        from PyQt6.QtCore import QCoreApplication
        from src.core.config_manager import THUMBNAILS_DIR
        from src.core.downloader import fetch_xlenore_cover_art

        request_id = uuid.uuid4().hex
        self._cover_request_id = request_id
        self._cover_stop.clear()
        stop = self._cover_stop
        relay = _LibraryCoverResult(QCoreApplication.instance())
        relay.progress.connect(self._on_library_cover_progress)
        relay.finished.connect(self._on_library_cover_finished)
        self._cover_worker_result = relay
        items = list(targets.items())
        destination = str(THUMBNAILS_DIR)
        self._cover_progress.setRange(0, len(items))
        self._cover_progress.setValue(0)
        self._cover_progress.setFormat("%v / %m covers")
        self._cover_progress.show()
        self._cover_cancel_btn.show()
        self._cover_status.setText(f"Preparing {len(items)} cover download(s)…")
        self._cover_status.show()
        self._update_selected_cover_button()
        self._cover_thread = Thread(
            target=self._run_library_cover_downloads,
            args=(request_id, items, destination, stop, relay, fetch_xlenore_cover_art, skipped_recent),
            daemon=True,
            name="library-cover-download",
        )
        self._cover_thread.start()

    @staticmethod
    def _run_library_cover_downloads(
        request_id, items, destination, stop, relay, fetch_cover, skipped_recent
    ):

        successes = []
        failures = []
        for index, (serial, title) in enumerate(items, start=1):
            if stop.is_set():
                break
            relay.progress.emit(request_id, index - 1, len(items), f"Downloading {title} ({serial})")
            try:
                result = fetch_cover(serial, destination)
            except Exception:
                logger.exception("Unexpected error downloading cover for %s", serial)
                result = None
            if result:
                successes.append((serial, result))
            else:
                failures.append(serial)
            relay.progress.emit(request_id, index, len(items), f"{title}: {'saved' if result else 'not available'}")
        relay.finished.emit(
            request_id,
            {
                "successes": successes,
                "failures": failures,
                "stopped": stop.is_set(),
                "completed": len(successes) + len(failures),
                "total": len(items),
                "finished_at": time.time(),
                "skipped_recent": skipped_recent,
            },
            "",
        )

    @pyqtSlot(str, int, int, str)
    def _on_library_cover_progress(self, request_id, current, total, message):
        if request_id != self._cover_request_id:
            return
        self._cover_progress.setRange(0, total)
        self._cover_progress.setValue(current)
        self._cover_status.setText(message)

    @pyqtSlot(str, object, str)
    def _on_library_cover_finished(self, request_id, result, error):
        if request_id != self._cover_request_id:
            return
        self._cover_progress.hide()
        self._cover_cancel_btn.hide()
        self._cover_thread = None
        self._update_selected_cover_button()
        if error or not isinstance(result, dict):
            self._cover_status.setText(f"Cover download failed: {error or 'unknown worker error'}")
            self._cover_status.show()
            return
        state = _library_ui_state(self.config)
        failures = state.get("cover_failure_times", {})
        if not isinstance(failures, dict):
            failures = {}
        for serial, _path in result["successes"]:
            failures.pop(serial, None)
        for serial in result["failures"]:
            failures[serial] = result["finished_at"]
        state["cover_failure_times"] = failures
        count = len(result["successes"])
        status = "Cancelled" if result["stopped"] else "Finished"
        self._cover_status.setText(
            f"{status}: {count} cover(s) saved, {len(result['failures'])} unavailable. "
            f"{result.get('skipped_recent', 0)} recently failed cover(s) skipped. "
            "Unavailable covers will be retried after 24 hours; use Refresh Selected Cover to retry now."
        )
        self._cover_status.show()
        self._save_view_state("saving Game Library cover results")
        self._populate()

    def _cancel_cover_downloads(self):
        self._cover_stop.set()
        self._cover_status.setText("Cancelling after the current cover request completes…")

    def _update_selected_cover_button(self):
        card = self._selected_card
        if "_refresh_cover_action" not in self.__dict__:
            return
        self._refresh_cover_action.setEnabled(
            card is not None and bool(_serial_key(getattr(card.game, "serial", "")))
            and not (self._cover_thread is not None and self._cover_thread.is_alive())
        )
        if "_download_covers_action" in self.__dict__:
            self._download_covers_action.setEnabled(
                not (self._cover_thread is not None and self._cover_thread.is_alive())
            )

    def _on_mod_toggled(self):
        """Refresh the game list counts after a mod toggle."""
        if self._mode_stack.currentIndex() == 1:
            self._switch_to_all_mods()
            return
        self._save_view_state("refreshing library after mod toggle")
        self._populate()

    def _confirm_mod_action(self, states, scope, skipped=0):
        from src.core.pcsx2_layout import get_deploy_path
        mods = [self.db.get(mid) for mid in states]
        box = QMessageBox(self)
        box.setWindowTitle("Review Library Mod Action")
        box.setTextFormat(Qt.TextFormat.PlainText)
        changed = sum(mod.enabled != states[mod.id] for mod in mods)
        box.setText(
            f"Apply the requested state to {len(mods)} mod(s)?\nScope: {scope}\n"
            f"{changed} flag(s) will change; {len(mods) - changed} already match and will be reconciled again."
        )
        details = []
        for kind in dict.fromkeys(mod.mod_type for mod in mods):
            if kind == ModType.SAVE_FILE:
                details.append("Save files: library flags only; live memory cards are never copied or removed.")
            else:
                target = get_deploy_path(self.config, kind)
                details.append(f"{kind.value}: {target or 'No destination configured — check Settings, then retry.'}")
        box.setInformativeText(
            "Only the listed flags change. Affected destinations are rebuilt using all enabled mods, "
            "including other games and hidden results, to preserve priorities and shared files. "
            "Back up installed content first.\n\n"
            + "\n".join(details)
            + (f"\n{skipped} original mod(s) were removed and will be skipped." if skipped else "")
            + ("\nThis action replaces the earlier retry snapshot; it does not finish that earlier action."
               if self._mod_retry_states and self._mod_retry_states != states else "")
            + "\n\nShow Details lists every mod and requested state."
        )
        box.setDetailedText("\n".join(
            f"{mod.name} [{mod.id}] • {mod.mod_type.value} • "
            f"{'Enabled' if mod.enabled else 'Disabled'} → {'Enabled' if states[mod.id] else 'Disabled'}"
            for mod in mods
        ))
        box.setStandardButtons(QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No)
        box.setDefaultButton(QMessageBox.StandardButton.No)
        return box.exec() == QMessageBox.StandardButton.Yes

    def _browse_mod_textures(self, mod_id: str):
        mod = self.db.get(mod_id)
        if mod is None or mod.mod_type != ModType.TEXTURE_PACK:
            return
        from src.ui.texture_browser import TexturePackBrowserDialog, texture_provider_map
        providers = texture_provider_map(self.db, self.manager, mod_id)
        TexturePackBrowserDialog(
            mod, self.config, providers, self, manager=self.manager,
        ).exec()

    def _browse_game_textures(self, game):
        serial = _serial_key(getattr(game, "serial", ""))
        if not serial:
            return
        texture_mods = sorted(
            (
                mod for mod in self.db.by_type(ModType.TEXTURE_PACK)
                if mod.game_id and _serial_key(mod.game_id) == serial
                and not getattr(mod, "discovered", False)
                and getattr(mod, "author", "") != "Existing Installation"
            ),
            key=lambda mod: (not mod.enabled, (mod.name or mod.id).casefold(), mod.id),
        )
        if not texture_mods:
            self.emit_status(f"No installed texture packs are linked to {serial}.")
            return
        from src.ui.texture_browser import (
            TexturePackBrowserDialog, texture_provider_map_for_mods,
        )
        providers = texture_provider_map_for_mods(
            self.db, self.manager, {mod.id for mod in texture_mods},
        )
        TexturePackBrowserDialog(
            texture_mods[0], self.config, providers, self, manager=self.manager,
            source_mods=texture_mods,
        ).exec()

    def _on_game_workspace_requested(self, action, game):
        if action == "all_mods":
            serial = getattr(game, "serial", "")
            if not _serial_key(serial):
                return
            self._mode_stack.setCurrentIndex(1)
            self._all_mods_pane.refresh()
            self._all_mods_pane.filter_by_game(serial)
            return
        if action == "profiles":
            self._open_profiles_dialog()
            return
        if action == "discover":
            serial = getattr(game, "serial", "")
            if serial:
                self.browse_game.emit(serial)
            return
        self.open_workspace_requested.emit(action, game)

    def _apply_mod_priority(self, mod_id: str, priority: int):
        if self._mod_action_busy:
            return
        mod = self.db.get(mod_id)
        if mod is None:
            self.emit_status("That mod is no longer installed; priority was not changed.")
            return
        box = QMessageBox(self)
        box.setWindowTitle("Review Deployment Priority")
        box.setTextFormat(Qt.TextFormat.PlainText)
        box.setText(
            f"Set {mod.name} priority from {mod.priority} to {priority}?"
        )
        box.setInformativeText(
            "The priority is saved to the existing mod record. If enabled, affected "
            "deployment files are reconciled using all enabled mods of this type. "
            "Save files and live memory cards are not modified."
        )
        box.setStandardButtons(QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No)
        box.setDefaultButton(QMessageBox.StandardButton.No)
        if box.exec() != QMessageBox.StandardButton.Yes:
            return
        try:
            count, warnings = self.manager.set_priority(mod_id, priority, self.config)
        except Exception as exc:
            logger.warning("Could not change priority for %s: %s", mod_id, exc)
            self.emit_status(f"Priority was not changed: {exc or type(exc).__name__}")
            return
        if warnings:
            self.emit_status(
                f"Priority saved; deployment needs attention: {'; '.join(warnings)}"
            )
        else:
            self.emit_status(f"Priority saved and deployment reconciled ({count} item(s)).")
        if self._mode_stack.currentIndex() == 1:
            self._switch_to_all_mods()
        else:
            self._populate()

    def _run_mod_action(self, states, scope, confirm=True, *, retry=False, skipped=0):
        if self._mod_action_busy:
            return
        states = {mid: enabled for mid, enabled in states.items() if self.db.get(mid) is not None}
        if not states:
            self.emit_status("No requested mods remain installed; no changes made.")
            return
        self._mod_action_busy = True
        self._mod_retry_btn.setEnabled(False)
        self._mod_dismiss_btn.setEnabled(False)
        attempted = False
        display_scope = f"Retry original action — {scope}" if retry else scope
        try:
            replacing = bool(self._mod_retry_states and self._mod_retry_states != states)
            if (confirm or replacing) and not self._confirm_mod_action(states, display_scope, skipped):
                self.emit_status("Library mod action cancelled; no changes made.")
                return
            # Keep requested states, not the inverse of possibly already-saved flags.
            self._mod_retry_states = dict(states)
            self._mod_retry_scope = scope
            attempted = True
            requested = "\n".join(
                f"{self.db.get(mid).name} [{mid}] → {'Enabled' if enabled else 'Disabled'}"
                for mid, enabled in states.items()
            )
            try:
                count, warnings = self.manager.set_enabled_many(states, self.config)
            except Exception as exc:
                logger.warning("Could not complete Library mod action (%s): %s", scope, exc)
                message = (
                    f"Library mod action could not finish: {exc or type(exc).__name__}\nScope: {display_scope}\n"
                    "Flags may already be saved, but installed files may be incomplete. "
                    "Correct the problem and use Retry Original Action; do not toggle again to retry."
                )
            else:
                message = f"Saved requested enabled flags for {len(states)} mod(s).\nScope: {display_scope}"
                if warnings:
                    message += "\n" + "\n".join(warnings) + "\nCorrect the problem and use Retry Original Action."
                else:
                    self._mod_retry_states = {}
                    if all(self.db.get(mid).mod_type == ModType.SAVE_FILE for mid in states):
                        message += "\nSave-file flags only; no live files were deployed or removed."
                    else:
                        message += f"\nDeployment reconciled ({count} item(s))."
                message += "\nLive memory-card files were not changed."
            message += "\n\nRequested states:\n" + requested
            if skipped:
                message += f"\nSkipped {skipped} original mod(s) that were removed."
            self._mod_feedback.setPlainText(message)
            self._mod_feedback.show()
            self._mod_dismiss_btn.show()
            self.emit_status(message.splitlines()[0])
        finally:
            self._mod_action_busy = False
            self._mod_retry_btn.setVisible(bool(self._mod_retry_states))
            self._mod_retry_btn.setEnabled(True)
            self._mod_dismiss_btn.setEnabled(True)
            if attempted:
                self._on_mod_toggled()

    def _retry_mod_action(self):
        if self._mod_action_busy or not self._mod_retry_states:
            return
        states = {mid: enabled for mid, enabled in self._mod_retry_states.items() if self.db.get(mid) is not None}
        if not states:
            self._mod_retry_states = {}
            self._mod_retry_btn.hide()
            self._mod_feedback.setPlainText("None of the original mods remain installed. No changes made.")
            return
        skipped = len(self._mod_retry_states) - len(states)
        self._run_mod_action(states, self._mod_retry_scope, True, retry=True, skipped=skipped)

    def _dismiss_mod_result(self):
        if self._mod_action_busy:
            return
        self._mod_retry_states = {}
        self._mod_retry_scope = ""
        self._mod_feedback.hide()
        self._mod_retry_btn.hide()
        self._mod_dismiss_btn.hide()

    def focus_mod(self, mod_id: str) -> bool:
        if self.db.get(mod_id) is None:
            return False
        self._switch_to_all_mods()
        return self._all_mods_pane.focus_mod(mod_id)

    def refresh(self):
        self._invalidate_library_scan_cache()
        self._sync_installed_content()
        if self._mode_stack.currentIndex() == 1:
            self._last_library_status = ""
            library_path = getattr(self.config, "game_library_path", "") or ""
            if library_path:
                self._scan_library(library_path)
            self._update_scan_status()
            self._switch_to_all_mods()
            self.emit_status("Library refreshed; disc-image scan runs in the background")
        else:
            self._populate()
            if not self._last_library_status:
                self.emit_status("Library refreshed")

    def _sync_installed_content(self):
        """Queue a read-only scan, coalescing refreshes to the latest settings."""
        if self._installed_stop.is_set():
            return
        self._installed_generation += 1
        self._installed_error = ""
        self._installed_pending = (self._installed_generation, deepcopy(self.config))
        self._start_next_installed_scan()
        self._update_scan_status()

    def _start_next_installed_scan(self):
        if self._installed_stop.is_set() or self._installed_active is not None or self._installed_pending is None:
            return
        import threading
        generation, config = self._installed_pending
        self._installed_pending = None
        key = _installed_config_key(config)
        self._installed_active = (generation, key)
        result = _InstalledScanResult()
        result.finished.connect(self._on_installed_scan_finished)
        stop = self._installed_stop
        try:
            mods = deepcopy(self.db.all())
            self._installed_ownership = _installed_ownership_key(mods)
            scan = ModManager.scan_installed_content

            def run():
                snapshot, error = None, ""
                try:
                    if not stop.is_set():
                        snapshot = scan(config, mods)
                except Exception as exc:
                    logger.warning("Could not discover installed content: %s", exc)
                    error = str(exc) or type(exc).__name__
                try:
                    if not stop.is_set():
                        result.finished.emit(generation, key, snapshot, error)
                    result.deleteLater()
                except RuntimeError:
                    # Qt may already be shutting down; the scan never writes.
                    pass

            threading.Thread(target=run, daemon=True).start()
        except Exception as exc:
            result.deleteLater()
            self._installed_active = None
            self._installed_error = str(exc) or type(exc).__name__
            logger.warning("Could not start installed-content scan: %s", exc)

    @pyqtSlot(int, object, object, str)
    def _on_installed_scan_finished(self, generation, key, snapshot, error):
        if self._installed_stop.is_set() or self._installed_active != (generation, key):
            return
        self._installed_active = None
        if key != _installed_config_key(self.config):
            # Settings can change without an explicit library refresh.
            self._sync_installed_content()
        elif generation == self._installed_generation:
            if not error:
                try:
                    ownership_changed = (
                        _installed_ownership_key(self.db.all()) != self._installed_ownership
                    )
                    imported = self.manager.apply_installed_content(snapshot, self.config)
                except Exception as exc:
                    logger.warning("Could not register installed content: %s", exc)
                    error = str(exc) or type(exc).__name__
                else:
                    self._on_mod_toggled()
                    if imported:
                        self.emit_status(f"Detected and added {imported} installed item(s)")
                    if ownership_changed:
                        # Revisit trees skipped because a deployment changed
                        # while this read-only snapshot was being collected.
                        self._sync_installed_content()
            self._installed_error = error
        self._start_next_installed_scan()
        self._update_scan_status()

    @pyqtSlot()
    def _stop_installed_discovery(self):
        """Do not wait for read-only filesystem work when the app exits."""
        self._installed_stop.set()
        self._installed_generation += 1
        self._installed_pending = None

    def _open_installed_scanner(self):
        """Open the Installed Content Scanner dialog (import from PCSX2 folder)."""
        from src.ui.widgets import InstalledScannerDialog
        dlg = InstalledScannerDialog(self.config, self)
        dlg.exec()
        # Refresh whichever mode is active
        self.refresh()

    def _open_conflict_resolver(self):
        """Open the Conflict Resolver dialog."""
        from src.ui.widgets import ConflictResolverDialog
        dlg = ConflictResolverDialog(self.config, self)
        dlg.exec()

    def _open_profiles_dialog(self):
        """Open the Mod Profiles management dialog."""
        from src.ui.widgets import ModProfilesDialog
        dlg = ModProfilesDialog(self.db, self.config, self)
        dlg.profile_applied.connect(self._on_profile_applied)
        dlg.exec()

    def _on_profile_applied(self, name: str):
        """Refresh the library after a profile is applied."""
        self.refresh()
        self.emit_status(f"Profile '{name}' processed — check the dialog for deployment details")
