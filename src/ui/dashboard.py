"""Dashboard panel — overview and quick stats."""

import logging
import time
from PyQt6.QtCore import Qt, pyqtSignal
from PyQt6.QtWidgets import (
    QBoxLayout,
    QFrame,
    QGridLayout,
    QHBoxLayout,
    QLabel,
    QPushButton,
    QScrollArea,
    QVBoxLayout,
    QWidget,
)

from src.core.app_info import APP_NAME, PATREON_URL
from src.core.mod_manager import ModDatabase, ModManager
from src.models.mod import AppConfig, ModType
from src.ui.base_panel import BasePanel
from src.ui.url_helpers import open_external_url

logger = logging.getLogger(__name__)


class StatCard(QFrame):
    """A numeric stat card shown on the dashboard."""

    def __init__(self, icon: str, label: str, value: str, color: str = "#e94560"):
        super().__init__()
        self.setObjectName("card")
        layout = QHBoxLayout(self)
        layout.setContentsMargins(12, 10, 12, 10)
        layout.setSpacing(10)

        icon_lbl = QLabel(icon)
        icon_lbl.setStyleSheet("font-size: 22px;")
        icon_lbl.setAlignment(Qt.AlignmentFlag.AlignCenter)
        icon_lbl.setFixedWidth(30)
        layout.addWidget(icon_lbl)

        labels = QVBoxLayout()
        labels.setSpacing(2)
        val_lbl = QLabel(value)
        val_lbl.setObjectName("val_lbl")
        val_lbl.setStyleSheet(f"font-size: 23px; font-weight: bold; color: {color};")
        labels.addWidget(val_lbl)

        lbl = QLabel(label)
        lbl.setStyleSheet("color: #9090b0; font-size: 11px;")
        lbl.setWordWrap(True)
        labels.addWidget(lbl)
        layout.addLayout(labels, 1)

        self._val_lbl = val_lbl

    def set_value(self, value: str):
        self._val_lbl.setText(value)


class DashboardPanel(BasePanel):
    """Main dashboard with stats and recent activity."""

    action_requested = pyqtSignal(str)

    def __init__(self, db: ModDatabase, config: AppConfig, parent=None):
        super().__init__("🏠  Dashboard", parent=parent)
        self.db = db
        self.config = config
        self._build()

    def _build(self):
        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        scroll.setFrameShape(QFrame.Shape.NoFrame)
        container = QWidget()
        content = QVBoxLayout(container)
        content.setContentsMargins(0, 0, 0, 0)
        content.setSpacing(12)

        # ---- Welcome message ----
        welcome = QLabel(f"Welcome to {APP_NAME}")
        welcome.setObjectName("section_title")
        content.addWidget(welcome)

        sub = QLabel("Manage your PCSX2 texture packs, patches, saves, and more.")
        sub.setObjectName("section_subtitle")
        content.addWidget(sub)

        actions = QGridLayout()
        actions.setSpacing(8)
        for i, (label, action, tip) in enumerate((
            ("🌐 Discover Mods", "discover", "Browse the community catalogue"),
            ("➕ Import Textures", "import_textures", "Choose a texture pack to import"),
            ("⬇ Download from URL", "download_url", "Paste a download link to install a mod"),
            ("📥 Downloads / History", "downloads", "View running downloads and previous installs"),
        )):
            button = QPushButton(label)
            button.setAccessibleName(label)
            button.setToolTip(tip)
            button.setMinimumHeight(38)
            button.clicked.connect(lambda _checked=False, action=action: self.action_requested.emit(action))
            actions.addWidget(button, i // 2, i % 2)
        content.addLayout(actions)

        # ---- Stats row ----
        stats_row = QGridLayout()
        stats_row.setContentsMargins(0, 0, 0, 0)
        stats_row.setSpacing(8)

        all_mods = self.db.all()
        enabled_mods = [m for m in all_mods if m.enabled]
        conflicts = ModManager(self.db).detect_conflicts()

        self._card_total = StatCard("📦", "Installed Mods", str(len(all_mods)), "#6080d0")
        self._card_total.setToolTip("All installed mods across every mod type")
        self._card_enabled = StatCard("✅", "Enabled", str(len(enabled_mods)), "#22c870")
        self._card_texture = StatCard(
            "🎨", "Texture Packs",
            str(len(self.db.by_type(ModType.TEXTURE_PACK))), "#e94560"
        )
        self._card_pnach = StatCard(
            "🔧", "PNACH / Cheats",
            str(sum(1 for mod in all_mods if mod.mod_type in (ModType.PNACH, ModType.CHEAT))), "#e09030"
        )
        self._card_saves = StatCard(
            "💾", "Save Mods",
            str(len(self.db.by_type(ModType.SAVE_FILE))), "#30a0c0"
        )
        self._card_saves.setToolTip(
            "Installed save-file mods only; actual PCSX2 memory-card saves are managed separately."
        )
        self._card_conflicts = StatCard(
            "⚠", "Conflicts",
            str(len(conflicts)),
            "#e94560" if conflicts else "#22c870"
        )

        for i, card in enumerate((
            self._card_total, self._card_enabled,
            self._card_texture, self._card_pnach,
            self._card_saves, self._card_conflicts,
        )):
            card.setMinimumWidth(0)
            stats_row.addWidget(card, i // 3, i % 3)

        content.addLayout(stats_row)

        sep = QFrame()
        sep.setFrameShape(QFrame.Shape.HLine)
        content.addWidget(sep)

        # ---- Conflict warning ----
        if conflicts:
            warn_frame = QFrame()
            warn_frame.setObjectName("card")
            warn_frame.setStyleSheet(
                "QFrame#card { border: 1px solid #e94560; background: #1e0a0a; }"
            )
            warn_layout = QHBoxLayout(warn_frame)
            warn_layout.setContentsMargins(16, 12, 16, 12)

            icon = QLabel("⚠")
            icon.setStyleSheet("font-size: 28px;")
            warn_layout.addWidget(icon)

            msg = QLabel(
                f"<b>{len(conflicts)} mod conflict(s) detected.</b><br>"
                "Some mods share the same files. Go to the relevant section to resolve them."
            )
            msg.setStyleSheet("color: #ff8080;")
            msg.setWordWrap(True)
            warn_layout.addWidget(msg, 1)
            content.addWidget(warn_frame)

        # ---- PCSX2 config status ----
        self._summary_row = QBoxLayout(QBoxLayout.Direction.LeftToRight)
        self._summary_row.setSpacing(12)
        cfg_frame = QFrame()
        cfg_frame.setObjectName("card")
        cfg_layout = QVBoxLayout(cfg_frame)
        cfg_layout.setContentsMargins(16, 12, 16, 12)
        cfg_layout.setSpacing(6)

        cfg_header = QHBoxLayout()
        cfg_title = QLabel("⚙  Setup status")
        cfg_title.setStyleSheet("font-weight: bold; color: #b0b0d0; font-size: 14px;")
        cfg_header.addWidget(cfg_title, 1)
        settings_btn = QPushButton("⚙ Open Settings")
        settings_btn.clicked.connect(lambda: self.action_requested.emit("settings"))
        cfg_header.addWidget(settings_btn)
        cfg_layout.addLayout(cfg_header)

        paths = {
            "PCSX2 Root": self.config.pcsx2_path,
            "Textures": self.config.textures_path,
            "PNACH / Cheats": self.config.pnach_path,
            "Cover Art": self.config.cover_art_path,
            "Memory Cards": self.config.memcards_path,
        }

        for key, val in paths.items():
            row = QHBoxLayout()
            path_label = QLabel(f"{key}:")
            path_label.setMinimumWidth(92)
            row.addWidget(path_label)
            status = "✅" if val else "❌ Not configured"
            disp = QLabel(f"{status}  {val}" if val else status)
            disp.setStyleSheet(
                "color: #22c870;" if val else "color: #e94560;"
            )
            disp.setWordWrap(True)
            row.addWidget(disp, 1)
            cfg_layout.addLayout(row)

        self._summary_row.addWidget(cfg_frame, 1)

        # ---- Recently Added ----
        recent_all = sorted(self.db.all(), key=lambda m: getattr(m, "installed_at", 0), reverse=True)
        recent = recent_all[:6]
        recent_frame = QFrame()
        recent_frame.setObjectName("card")
        recent_layout = QVBoxLayout(recent_frame)
        recent_layout.setContentsMargins(16, 12, 16, 12)
        recent_layout.setSpacing(6)

        recent_title = QLabel("🕐  Recently Added")
        recent_title.setStyleSheet("font-weight: bold; color: #b0b0d0; font-size: 14px;")
        recent_layout.addWidget(recent_title)

        _type_icons = {
            "texture_pack": "🎨",
            "pnach": "🔧",
            "cover_art": "🖼️",
            "save_file": "💾",
            "cheat": "⚡",
        }

        for mod in recent:
            row = QHBoxLayout()
            type_icon = _type_icons.get(mod.mod_type.value, "📦")
            icon_lbl = QLabel(type_icon)
            icon_lbl.setFixedWidth(24)
            icon_lbl.setStyleSheet("font-size: 14px;")
            row.addWidget(icon_lbl)

            name_lbl = QLabel(mod.name)
            name_lbl.setStyleSheet("color: #d0d0e8; font-size: 12px;")
            name_lbl.setWordWrap(True)
            row.addWidget(name_lbl, 1)

            if mod.author and mod.author != "Unknown":
                auth_lbl = QLabel(f"by {mod.author}")
                auth_lbl.setStyleSheet("color: #7070a0; font-size: 11px;")
                row.addWidget(auth_lbl)

            ts = getattr(mod, "installed_at", 0)
            if ts:
                from datetime import datetime
                try:
                    dt = datetime.fromtimestamp(ts)
                    time_str = dt.strftime("%b %d, %H:%M")
                except Exception as exc:
                    logger.warning("Failed to format recent activity timestamp for %s: %s", mod.id, exc)
                    time_str = ""
                if time_str:
                    time_lbl = QLabel(time_str)
                    time_lbl.setStyleSheet("color: #50507a; font-size: 10px;")
                    row.addWidget(time_lbl)

            enabled_dot = QLabel("●" if mod.enabled else "○")
            enabled_dot.setStyleSheet(
                "color: #22c870; font-size: 10px;" if mod.enabled else "color: #555570; font-size: 10px;"
            )
            enabled_dot.setToolTip("Enabled" if mod.enabled else "Disabled")
            row.addWidget(enabled_dot)

            recent_layout.addLayout(row)

        if not recent:
            empty = QLabel(
                "No mods installed yet. Discover a pack or use Import Textures to get started."
            )
            empty.setWordWrap(True)
            empty.setStyleSheet("color: #9090b0; font-size: 12px; padding: 8px;")
            recent_layout.addWidget(empty)

        self._summary_row.addWidget(recent_frame, 1)
        content.addLayout(self._summary_row)

        # ---- Patreon / About banner ----
        about_frame = QFrame()
        about_frame.setObjectName("card")
        about_frame.setStyleSheet(
            "QFrame#card { border: 1px solid #f96854; background: #1e1010; }"
        )
        about_layout = QHBoxLayout(about_frame)
        about_layout.setContentsMargins(16, 14, 16, 14)
        about_layout.setSpacing(16)

        heart_lbl = QLabel("❤")
        heart_lbl.setStyleSheet("font-size: 36px;")
        about_layout.addWidget(heart_lbl)

        msg_col = QVBoxLayout()
        msg_col.setSpacing(4)
        msg_title = QLabel(f"<b>{APP_NAME} is free!</b>")
        msg_title.setStyleSheet("font-size: 14px; color: #f96854;")
        msg_col.addWidget(msg_title)
        msg_sub = QLabel(
            "If you enjoy this tool, please consider supporting the developer on Patreon.\n"
            "Your support helps keep the project alive and funded!"
        )
        msg_sub.setStyleSheet("color: #c0a0a0; font-size: 12px;")
        msg_sub.setWordWrap(True)
        msg_col.addWidget(msg_sub)
        about_layout.addLayout(msg_col, 1)

        patreon_btn = QPushButton("❤  Support on Patreon")
        patreon_btn.setObjectName("patreon_btn")
        patreon_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        patreon_btn.setFixedWidth(180)
        patreon_btn.clicked.connect(self._open_patreon)
        about_layout.addWidget(patreon_btn)

        content.addWidget(about_frame)
        content.addStretch()
        scroll.setWidget(container)
        self._content_layout.addWidget(scroll)
        self._update_summary_layout()

    def _update_summary_layout(self):
        if hasattr(self, "_summary_row"):
            direction = (
                QBoxLayout.Direction.TopToBottom
                if self.width() < 960 else QBoxLayout.Direction.LeftToRight
            )
            self._summary_row.setDirection(direction)

    def resizeEvent(self, event):
        super().resizeEvent(event)
        self._update_summary_layout()

    def refresh(self):
        """Rebuild the dashboard with fresh data."""
        while self._content_layout.count():
            item = self._content_layout.takeAt(0)
            if item.widget():
                item.widget().deleteLater()
        self._build()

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
