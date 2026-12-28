"""Browse & Download panel — discover mods from public sources.

Features:
- Tabbed browsing per mod type (All / Textures / PNACH / Covers / Saves / Cheats)
- Live search across catalogue entries (name, game, serial, source, author, tags)
- Source filter dropdown (filter by hosting site)
- Author filter / favorite authors (❤ toggle to mark favorite)
- "Download from URL" dialog with Google Drive conversion
- Rich catalogue entries with upscale info, author links, context
"""

import logging
import os
import re
import shutil
from functools import lru_cache
import threading
import tempfile
import time
import uuid
from copy import deepcopy
from pathlib import Path
from typing import List, Optional
from urllib.parse import unquote, urlparse

from PyQt6.QtCore import QAbstractTableModel, QObject, Qt, QTimer, pyqtSignal, pyqtSlot
from PyQt6.QtGui import QImage, QPixmap, QAction
from PyQt6.QtWidgets import (
    QComboBox,
    QFrame,
    QGridLayout,
    QHeaderView,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QListWidget,
    QListWidgetItem,
    QMenu,
    QMessageBox,
    QPushButton,
    QScrollArea,
    QTabWidget,
    QVBoxLayout,
    QWidget,
    QDialog,
    QProgressBar,
    QSizePolicy,
    QCheckBox,
    QSlider,
    QSplitter,
    QStackedWidget,
    QTableView,
    QToolButton,
)

from src.core.catalogue_loader import (
    CATALOGUE,
    ALL_SOURCES,
    catalogue_matches_query,
    catalogue_entry_serials,
    normalize_catalogue_serial,
    is_placeholder_author,
)
from src.core.browse_layout import calculate_catalogue_columns
from src.core.config_manager import THUMBNAILS_DIR, save_config, ui_state_bucket
from src.core.downloader import (
    DownloadError,
    download_file,
    download_pcsx2_widescreen_patch,
    list_pcsx2_widescreen_patches,
    search_pcsx2_patches_by_crc,
)
from src.models.mod import AppConfig, ModInfo, ModType
from src.ui.base_panel import BasePanel
from src.ui.downloads_panel import ActiveDownloads, _download_size
from src.ui.url_helpers import open_external_url

logger = logging.getLogger(__name__)



# ---------------------------------------------------------------------------
# Browse cover-art cache
# ---------------------------------------------------------------------------


@lru_cache(maxsize=256)
def _fetch_browse_cover_art_data(url: str) -> bytes:
    """Return cached image bytes for a browse-panel thumbnail URL."""
    import urllib.request

    with urllib.request.urlopen(url, timeout=8) as resp:
        return resp.read()


# ---------------------------------------------------------------------------
# Catalogue entry attribute helpers
# ---------------------------------------------------------------------------

#: Sources that always require creating an account (even a free one) to access
#: or download content from.
_ACCOUNT_REQUIRED_SOURCES: frozenset = frozenset({
    "GBAtemp",
    "LoversLab",
    "PSX-Place",
    "PCSX2 Forums",
    "Discord",
    "ScreenScraper",
    "Patreon",
})

_DOWNLOAD_INSTALL_STATE_KEY = "download_install_dialog"

_SORT_OPTIONS = [
    ("⭐ Featured order", "featured"),
    ("🅰 Name (A→Z)", "name"),
    ("🎮 Game (A→Z)", "game"),
    ("👤 Author (A→Z)", "author"),
    ("🌐 Source (A→Z)", "source"),
    ("🆔 Serial (A→Z)", "serial"),
]


def _entry_is_free(entry: dict) -> bool:
    """Return True if this entry's content is freely available (no payment needed).

    Defaults to True — only explicitly False for paid-subscription content."""
    return bool(entry.get("is_free", True))


def _entry_requires_account(entry: dict) -> bool:
    """Return True if accessing/downloading this entry requires an account.

    Checks explicit ``requires_account`` field first; falls back to inferring
    from the source (e.g. GBAtemp, LoversLab, Patreon always need accounts)."""
    if "requires_account" in entry:
        return bool(entry["requires_account"])
    return entry.get("source", "") in _ACCOUNT_REQUIRED_SOURCES


def _entry_is_complete(entry: dict) -> bool:
    """Return True if this is a full / complete pack (not a WIP or partial coverage).

    Defaults to True — only explicitly False for incomplete or partial-coverage packs."""
    return bool(entry.get("is_complete", True))


def _entry_has_named_author(entry: dict) -> bool:
    author = entry.get("author", "")
    return isinstance(author, str) and bool(author.strip()) and not is_placeholder_author(author)


def _entry_is_in_app_downloadable(entry: dict) -> bool:
    """Return True if this entry can be fully downloaded and installed within the app.

    An entry is considered *in-app downloadable* when the application can obtain
    and install the file without the user opening a web browser or an external tool:

    * ``cover_by_id``  — cover art fetched automatically from GameTDB by serial.
    * ``cover_by_url`` — cover art fetched directly from a known URL.
    * ``pnach_crc``, ``gdrive`` and ``yandex`` — the app can resolve the direct
      download automatically when a ``direct_download_url`` is present.
    * empty action **with** a ``direct_download_url`` — the app can download the
      file directly (MediaFire and Google Drive links are resolved automatically).

    Actions that are **not** in-app:
    * ``manual`` — user must visit a web page to download the file.
    * ``download_save`` — user must browse GBAtemp to find the correct save.
    * ``manual_mega`` — user must use the MEGA desktop client or browser.
    * empty action **without** a ``direct_download_url`` — no download path.
    """
    action = entry.get("download_action", "")
    if action in ("cover_by_id", "cover_by_url"):
        return True
    if action in ("pnach_crc", "gdrive", "yandex") and bool(entry.get("direct_download_url", "")):
        return True
    if action == "" and bool(entry.get("direct_download_url", "")):
        return True
    return False


def _catalogue_identity(entry: dict) -> str:
    """Return a stable source/type/entry key used only for explicit provenance."""
    mod_type = entry.get("type")
    type_key = mod_type.value if isinstance(mod_type, ModType) else str(mod_type or "")
    return "/".join((
        str(entry.get("source", "")).strip().casefold(),
        type_key.casefold(),
        str(entry.get("id", "")).strip(),
    ))


def _comparable_version(value: str):
    """Return a numeric tuple only for plain dotted versions we can compare safely."""
    if not isinstance(value, str) or not re.fullmatch(r"\d+(?:\.\d+){0,3}", value.strip()):
        return None
    try:
        return tuple(int(part) for part in value.strip().split("."))
    except ValueError:
        return None


def _display_catalogue_serial(serial: str) -> str:
    value = str(serial or "").strip().upper()
    return re.sub(r"^([A-Z]{4})(\d{5})$", r"\1-\2", value)


def _entry_copy_url(entry: dict) -> str:
    """Return the most useful URL to copy for *entry*."""
    for field_name in ("direct_download_url", "url", "author_url"):
        value = entry.get(field_name, "")
        if isinstance(value, str):
            value = value.strip()
            if value:
                return value
    return ""


def _entry_matches_query(entry: dict, query: str, serial_db: Optional[object] = None) -> bool:
    """Return True when *entry* matches the browse search query."""
    return catalogue_matches_query(entry, query, serial_db)


class _BrowseSerialLookupCache:
    """Cache browse-time serial database lookups for a single filter pass."""

    def __init__(self, serial_db: object):
        self._serial_db = serial_db
        self.title_matches_query = getattr(serial_db, "title_matches_query", None)
        self._info_cache: dict[str, object] = {}
        self._titles_cache: dict[str, tuple[str, ...]] = {}

    def get_info(self, title: str):
        if not isinstance(title, str) or not title:
            return None
        if title not in self._info_cache:
            self._info_cache[title] = self._serial_db.get_info(title)
        return self._info_cache[title]

    def titles_for_serial(self, serial: str):
        if not isinstance(serial, str) or not serial:
            return ()
        if serial not in self._titles_cache:
            titles = self._serial_db.titles_for_serial(serial)
            if titles is None:
                cached: tuple[str, ...] = ()
            else:
                cached = tuple(titles)
            self._titles_cache[serial] = cached
        return self._titles_cache[serial]

    def __getattr__(self, name: str):
        return getattr(self._serial_db, name)


def _save_browse_config(config: AppConfig, context: str) -> None:
    try:
        save_config(config)
    except Exception as exc:
        logger.warning("Could not save browse panel config after %s: %s", context, exc)


def _browse_authors(entries: List[dict]) -> List[str]:
    """Return browse-filter author names, skipping placeholder values."""
    authors = {
        entry["author"].strip()
        for entry in entries
        if _entry_has_named_author(entry)
    }
    return sorted(authors, key=str.casefold)


def _normalise_sort_mode(sort_mode: object) -> str:
    if not isinstance(sort_mode, str):
        return "featured"
    sort_mode = sort_mode.strip().casefold()
    valid = {value for _, value in _SORT_OPTIONS}
    return sort_mode if sort_mode in valid else "featured"


def _sort_catalogue_entries(entries: List[dict], sort_mode: object) -> List[dict]:
    """Return *entries* sorted according to the browse sort mode."""
    sort_mode = _normalise_sort_mode(sort_mode)
    if sort_mode == "featured":
        return list(entries)

    def _field_key(entry: dict, field: str) -> tuple[bool, str]:
        value = entry.get(field, "")
        if not isinstance(value, str):
            value = "" if value is None else str(value)
        value = value.strip().casefold()
        return (value == "", value)

    sort_fields = {
        "name": ("name", "game", "author"),
        "game": ("game", "name", "author"),
        "author": ("author", "name", "game"),
        "source": ("source", "name", "author"),
        "serial": ("game_serial", "name", "author"),
    }
    fields = sort_fields.get(sort_mode)
    if not fields:
        return list(entries)
    return sorted(entries, key=lambda entry: tuple(_field_key(entry, field) for field in fields))


def _catalogue_empty_state_message(
    query: str,
    source: str,
    author: str,
    favs_only: bool,
    show_nsfw: bool,
    show_paid: bool,
    show_account_required: bool,
    show_incomplete: bool,
    in_app_only: bool,
    has_entries: bool = True,
    owned_only: bool = False,
) -> str:
    filters = []
    if query.strip():
        filters.append("search text")
    if source:
        filters.append("source")
    if author:
        filters.append("author")
    if favs_only:
        filters.append("favorites only")
    if not show_nsfw:
        filters.append("NSFW hidden")
    if not show_paid:
        filters.append("paid content hidden")
    if not show_account_required:
        filters.append("account-required hidden")
    if not show_incomplete:
        filters.append("partial packs hidden")
    if in_app_only:
        filters.append("in-app downloads only")
    if owned_only:
        filters.append("owned games only")

    if not has_entries or not filters:
        return (
            "No catalogue entries are available in this tab. "
            "Use Reload to re-read the catalogue files."
        )

    return (
        "No catalogue entries match the current filters. "
        "Use Clear Filters to reset the search and filters, or loosen: "
        + ", ".join(filters) + "."
    )


# Human-readable labels for each ModType in catalogue cards
_TYPE_LABELS = {
    ModType.TEXTURE_PACK: "Texture Pack",
    ModType.PNACH: "PNACH Patch",
    ModType.COVER_ART: "Cover Art",
    ModType.SAVE_FILE: "Game Save",
    ModType.CHEAT: "Cheat",
}

_SOURCE_ICONS = {
    "GBAtemp": "🧵",
    "GitHub": "🐙",
    "PCSX2 CheatDB": "🧪",
}


def _source_badge_text(source: object) -> str:
    """Return a compact source label with a small site-specific icon."""
    if not isinstance(source, str):
        return ""
    label = source.strip()
    if not label:
        return ""
    icon = _SOURCE_ICONS.get(label, "🌐")
    return f"{icon} {label}"


def _download_cover_by_url_async(
    entry: dict,
    config,
    parent_widget,
) -> None:
    """Download a cover image from entry['url'] to the configured cover art folder.

    Runs the download on a background thread and shows a Qt dialog on completion.
    Used by both _CatalogueTabContent and BrowsePanel to avoid code duplication.
    """
    url = entry.get("url", "")
    if not url:
        QMessageBox.warning(parent_widget, "No URL", "No direct image URL found for this entry.")
        return

    dest_dir = getattr(config, "cover_art_path", None) or str(THUMBNAILS_DIR)

    # Preserve the actual file extension from the URL; fall back to .png
    parsed_path = Path(unquote(urlparse(url).path))
    fname = parsed_path.name
    if not fname or not parsed_path.suffix:
        serial = entry.get("game_serial", "cover")
        suffix = parsed_path.suffix or ".png"
        fname = f"{serial}{suffix}"

    dest = str(Path(dest_dir) / fname)

    def _run():
        try:
            download_file(url, dest)
            QTimer.singleShot(0, lambda: QMessageBox.information(
                parent_widget, "Cover Downloaded",
                f"Cover art saved to:\n{dest}"
            ))
        except Exception as exc:
            logger.warning("Could not download browse cover art from %s: %s", url, exc)
            err = str(exc)
            QTimer.singleShot(0, lambda: QMessageBox.warning(
                parent_widget, "Download Failed",
                f"Could not download cover art:\n{err}"
            ))

    threading.Thread(target=_run, daemon=True).start()

# ---------------------------------------------------------------------------
# Catalogue card widget
# ---------------------------------------------------------------------------

class CatalogueCard(QFrame):
    """A card in the mod browser showing one catalogue entry."""

    open_url = pyqtSignal(str)
    copy_url = pyqtSignal(str)
    download_cover = pyqtSignal(dict)
    favorite_toggled = pyqtSignal(str, bool)   # author, is_favorite
    install_direct = pyqtSignal(dict)           # entry dict — in-app install requested
    selected = pyqtSignal(object)

    def __init__(self, entry: dict, config: AppConfig, parent=None):
        super().__init__(parent)
        self.entry = entry
        self.config = config
        self.setObjectName("card")
        self.setMinimumWidth(180)
        self.setMaximumWidth(420)
        self._fav_btn = None   # set to a QLabel widget inside _build() for non-hub entries; hub entries skip the favourite button entirely, so callers must guard with `if self._fav_btn`
        self._detail_widgets = []
        self._build()
        self.set_compact(bool(ui_state_bucket(config, "browse_panel").get("compact_cards", False)))

    def _build(self):
        # Outer layout: cover art on the left, all existing content on the right
        outer = QHBoxLayout(self)
        self._outer_layout = outer
        outer.setContentsMargins(10, 10, 10, 10)
        outer.setSpacing(10)

        # ── Left: cover art / game image panel ──────────────────────────────
        # Shown for entries with a game_serial or explicit thumbnail_url.
        # Size matches typical PS2 cover aspect ratio (2:3 → 60 × 88).
        self._cover_lbl = QLabel()
        self._cover_lbl.setFixedSize(60, 88)
        self._cover_lbl.setAlignment(
            Qt.AlignmentFlag.AlignCenter | Qt.AlignmentFlag.AlignVCenter
        )
        self._cover_lbl.setStyleSheet(
            "background: #0a0f20; border: 1px solid #1a2050; border-radius: 4px;"
        )

        type_icons = {
            ModType.TEXTURE_PACK: "🎨",
            ModType.PNACH: "🔧",
            ModType.COVER_ART: "🖼️",
            ModType.SAVE_FILE: "💾",
            ModType.CHEAT: "⚡",
        }
        icon = type_icons.get(self.entry["type"], "📦")
        self._cover_lbl.setText(icon)
        self._cover_lbl.setStyleSheet(
            "background: #0a0f20; border: 1px solid #1a2050; border-radius: 4px;"
            "font-size: 28px;"
        )

        outer.addWidget(self._cover_lbl, 0, Qt.AlignmentFlag.AlignTop)

        # Kick off image loading (GameTDB from serial, then thumbnail_url fallback)
        self._thumb_lbl = self._cover_lbl  # alias — _load_thumbnail updates this
        serial = self.entry.get("game_serial", "")
        thumbnail_url = self.entry.get("thumbnail_url", "")
        if serial:
            # Try GameTDB cover art first; if that fails, fall back to thumbnail_url
            from src.core.downloader import gametdb_cover_url as _gcu
            cover_url = _gcu(serial)
            threading.Thread(
                target=self._load_cover_with_fallback,
                args=(cover_url, thumbnail_url),
                daemon=True,
            ).start()
        elif thumbnail_url:
            threading.Thread(
                target=self._load_thumbnail,
                args=(thumbnail_url,),
                daemon=True,
            ).start()

        # ── Right: all existing card content ────────────────────────────────
        layout = QVBoxLayout()
        self._body_layout = layout
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(8)
        outer.addLayout(layout, 1)

        # Header row: type badge + source badge + status badges
        header = QHBoxLayout()

        _entry_type_label = _TYPE_LABELS.get(self.entry["type"], self.entry["type"].value.replace("_", " ").title())
        type_lbl = QLabel(_entry_type_label)
        type_lbl.setStyleSheet(
            "background:#0f3460; color:#80b0ff; border-radius:9px;"
            "padding: 2px 8px; font-size:11px;"
        )
        header.addWidget(type_lbl)

        # Source badge
        source_label = _source_badge_text(self.entry.get("source", ""))
        src_lbl = QLabel(source_label)
        src_lbl.setStyleSheet(
            "background:#1a2050; color:#8080c0; border-radius:9px;"
            "padding: 2px 8px; font-size:10px;"
        )
        src_lbl.setToolTip(f"Source site: {self.entry.get('source', '')}")
        header.addWidget(src_lbl)

        # Status badges: 💰 Paid / 🔐 Account Required / 🔧 WIP or Partial
        if not _entry_is_free(self.entry):
            paid_lbl = QLabel("💰 Paid")
            paid_lbl.setStyleSheet(
                "background:#3d2000; color:#f0a000; border-radius:9px;"
                "padding: 2px 7px; font-size:10px;"
            )
            paid_lbl.setToolTip("This content requires a paid subscription to access.")
            header.addWidget(paid_lbl)
        if _entry_requires_account(self.entry):
            acct_lbl = QLabel("🔐 Account")
            acct_lbl.setStyleSheet(
                "background:#001a3d; color:#60a8e0; border-radius:9px;"
                "padding: 2px 7px; font-size:10px;"
            )
            acct_lbl.setToolTip(
                "Requires creating a free (or paid) account to access or download."
            )
            header.addWidget(acct_lbl)
        if not _entry_is_complete(self.entry):
            wip_lbl = QLabel("🔧 WIP/Partial")
            wip_lbl.setStyleSheet(
                "background:#1a1000; color:#d08040; border-radius:9px;"
                "padding: 2px 7px; font-size:10px;"
            )
            wip_lbl.setToolTip(
                "This pack is incomplete, a work-in-progress, or only covers "
                "part of the game (e.g. specific characters or areas)."
            )
            header.addWidget(wip_lbl)

        header.addStretch()
        layout.addLayout(header)

        # Title
        title = QLabel(self.entry["name"])
        title_color = self._theme_text_color("#ffffff", "#182033")
        title.setStyleSheet(f"font-weight: bold; font-size: 13px; color: {title_color};")
        title.setWordWrap(True)
        details = "\n\n".join(
            text for text in (
                self.entry["description"],
                self.entry.get("context", ""),
                ", ".join(self.entry.get("tags", [])),
            ) if text
        )
        title.setToolTip(details)
        self.setAccessibleDescription(details)
        layout.addWidget(title)

        # Game badge — shows game name AND serial (e.g. "🎮 God of War  ·  SCUS-97399")
        if self.entry.get("game"):
            serial_part = (
                f"  ·  <span style='color:#506080;'>{serial}</span>"
                if serial else ""
            )
            game_lbl = QLabel(
                f"<span style='color:{self._theme_text_color('#80b0ff', '#315b9a')};'>"
                f"🎮 {self.entry['game']}</span>"
                + serial_part
            )
            game_lbl.setStyleSheet("font-size: 11px;")
            game_lbl.setTextFormat(Qt.TextFormat.RichText)
            layout.addWidget(game_lbl)
        elif serial:
            # No game name field, but we have a serial — show the serial alone
            serial_lbl = QLabel(
                f"<span style='color:#506080; font-size:10px;'>{serial}</span>"
            )
            serial_lbl.setTextFormat(Qt.TextFormat.RichText)
            layout.addWidget(serial_lbl)

        # Author row — distinguishes a specific named author from a community hub
        is_hub = self.entry.get("is_hub", False)
        author_row = QHBoxLayout()

        if is_hub:
            # Hub entry: multiple authors, no specific person to credit
            author_lbl = QLabel(
                f"🔍 Multiple authors — see source for individual uploaders"
            )
            author_lbl.setStyleSheet(
                "color: #507090; font-size: 10px; font-style: italic;"
            )
            author_row.addWidget(author_lbl, 1)
        else:
            author_name = self.entry.get("author", "")
            has_named_author = _entry_has_named_author(self.entry)
            if has_named_author:
                # Specific person: show their name with a generic linked-page button.
                author_lbl = QLabel(f"👤 {author_name}")
                author_lbl.setStyleSheet(
                    f"color: {self._theme_text_color('#a0a0c0', '#4b5364')}; font-size: 11px;"
                )
            else:
                # Placeholder/unknown author: treat the linked page as the source entry.
                author_lbl = QLabel("🔍 Source page" if self.entry.get("author_url") else f"👤 {author_name or 'Unknown'}")
                author_lbl.setStyleSheet(
                    "color: #607090; font-size: 11px; font-style: italic;"
                )
            author_row.addWidget(author_lbl)
            author_row.addStretch()

            if has_named_author:
                # Favorite author button (only for known individuals)
                is_fav = author_name in getattr(self.config, "favorite_authors", [])
                self._fav_btn = QPushButton("❤" if is_fav else "🤍")
                self._fav_btn.setFixedSize(26, 22)
                self._fav_btn.setStyleSheet(
                    "border: none; background: transparent; font-size: 14px;"
                    + ("color: #e94560;" if is_fav else "color: #505080;")
                )
                self._fav_btn.setToolTip(
                    "Remove from favorites" if is_fav else "Add author to favorites"
                )
                self._fav_btn.setAccessibleName("Toggle favorite author")
                self._fav_btn.setAccessibleDescription(
                    f"{'Remove' if is_fav else 'Add'} {author_name} {'from' if is_fav else 'to'} favorite authors"
                )
                self._fav_btn.clicked.connect(self._toggle_favorite)
                author_row.addWidget(self._fav_btn)

            if self.entry.get("author_url"):
                author_link = QPushButton("🔗")
                author_link.setFixedSize(26, 22)
                author_link.setStyleSheet(
                    "border: none; background: transparent; font-size: 14px; color: #5080d0;"
                )
                author_link.setToolTip(
                    f"Open the linked page for this entry on {self.entry.get('source', 'the source site')}"
                )
                author_link.setAccessibleName("Open author link")
                author_link.setAccessibleDescription(
                    f"Open the linked page for this entry on {self.entry.get('source', 'the source site')}"
                )
                author_link.clicked.connect(
                    lambda: self.open_url.emit(self.entry["author_url"])
                )
                author_row.addWidget(author_link)

        # For hub entries, still allow a "Browse source" link
        if is_hub and self.entry.get("author_url"):
            browse_link = QPushButton("🔍 Browse")
            browse_link.setFixedWidth(72)
            browse_link.setStyleSheet(
                "border: none; background: transparent; font-size: 10px;"
                "color: #507090; text-decoration: underline;"
            )
            browse_link.setToolTip(
                f"Browse all mods on {self.entry.get('source', 'this source')}"
            )
            browse_link.setAccessibleName("Browse source entries")
            browse_link.setAccessibleDescription(
                f"Browse all mods on {self.entry.get('source', 'this source')}"
            )
            browse_link.clicked.connect(
                lambda: self.open_url.emit(self.entry["author_url"])
            )
            author_row.addWidget(browse_link)

        layout.addLayout(author_row)

        # Description
        desc = QLabel(self.entry["description"])
        desc.setStyleSheet(
            f"color: {self._theme_text_color('#c0c6d8', '#555f73')}; font-size: 12px;"
        )
        desc.setWordWrap(True)
        desc.setMaximumHeight(60)
        layout.addWidget(desc)
        self._detail_widgets.append(desc)

        # Context info (collapsible-style tooltip hint)
        if self.entry.get("context"):
            ctx_lbl = QLabel(f"ℹ {self.entry['context'][:120]}{'…' if len(self.entry['context']) > 120 else ''}")
            ctx_lbl.setStyleSheet(
                "color: #607090; font-size: 10px; font-style: italic;"
                "background: #0a1428; border-radius: 4px; padding: 4px 6px;"
            )
            ctx_lbl.setWordWrap(True)
            ctx_lbl.setToolTip(self.entry["context"])
            layout.addWidget(ctx_lbl)
            self._detail_widgets.append(ctx_lbl)

        # Upscale tech + size label row
        meta_row = QHBoxLayout()
        meta_row.setSpacing(8)
        if self.entry.get("upscale_tech"):
            tech_lbl = QLabel(f"⚙ {self.entry['upscale_tech']}")
            tech_lbl.setStyleSheet("color: #6080a0; font-size: 10px;")
            meta_row.addWidget(tech_lbl)
        if self.entry.get("size_label"):
            size_lbl = QLabel(f"📦 {self.entry['size_label']}")
            size_lbl.setStyleSheet(
                "color: #60a060; font-size: 10px; font-weight: bold;"
            )
            size_lbl.setToolTip("Approximate download size of this pack")
            meta_row.addWidget(size_lbl)
        meta_row.addStretch()
        if meta_row.count() > 1:  # only add row if at least one item present
            layout.addLayout(meta_row)

        # Tags
        if self.entry.get("tags"):
            tags_widget = QWidget()
            tags_widget.setStyleSheet("background: transparent;")
            tags_row = QHBoxLayout(tags_widget)
            tags_row.setContentsMargins(0, 0, 0, 0)
            tags_row.setSpacing(4)
            for tag in self.entry["tags"][:4]:
                tag_lbl = QLabel(tag)
                tag_lbl.setStyleSheet(
                    "background:#1a2050; color:#8080c0; border-radius:6px;"
                    "padding: 2px 6px; font-size:10px;"
                )
                tags_row.addWidget(tag_lbl)
            tags_row.addStretch()
            layout.addWidget(tags_widget)
            self._detail_widgets.append(tags_widget)

        layout.addStretch()

        # Button row — context-aware based on download_action
        action_row = QVBoxLayout()
        action_row.setSpacing(6)
        source_row = QHBoxLayout()
        source_row.setSpacing(6)

        visit_btn = QPushButton("🌐 Source")
        visit_btn.setObjectName("primary_btn")
        visit_btn.setToolTip("Open the original catalogue source page")
        visit_btn.setAccessibleName("Visit Source")
        visit_btn.clicked.connect(lambda: self.open_url.emit(self.entry["url"]))
        source_row.addWidget(visit_btn, 1)

        copy_btn = QPushButton("📋 Copy")
        copy_btn.setToolTip(
            "Copy the direct download link if available, otherwise the source page URL."
        )
        copy_btn.setAccessibleName("Copy catalogue link")
        copy_btn.setAccessibleDescription(
            "Copy the most useful link for this catalogue entry to the clipboard."
        )
        copy_target = _entry_copy_url(self.entry)
        copy_btn.setEnabled(bool(copy_target))
        copy_btn.clicked.connect(lambda: self.copy_url.emit(copy_target))
        source_row.addWidget(copy_btn, 1)
        action_row.addLayout(source_row)

        download_action = self.entry.get("download_action", "")
        has_direct = bool(self.entry.get("direct_download_url"))

        if download_action == "cover_by_id":
            # Cover art downloadable by game serial via GameTDB
            cover_btn = QPushButton("🖼 Get Cover Art")
            cover_btn.setObjectName("primary_btn")
            cover_btn.setToolTip("Download PS2 cover art from GameTDB by game serial")
            cover_btn.clicked.connect(lambda: self.download_cover.emit(self.entry))
            action_row.addWidget(cover_btn, 1)

        elif download_action == "cover_by_url":
            # Cover art where the entry URL is a direct image link
            cover_url_btn = QPushButton("⬇ Download Cover")
            cover_url_btn.setObjectName("primary_btn")
            cover_url_btn.setToolTip("Download this cover art image directly")
            cover_url_btn.clicked.connect(lambda: self.download_cover.emit(self.entry))
            action_row.addWidget(cover_url_btn, 1)

        elif download_action == "manual_mega":
            # MEGA-hosted content — must be downloaded manually
            if has_direct:
                mega_btn = QPushButton("📥 MEGA Link")
                mega_btn.setObjectName("primary_btn")
                mega_btn.setToolTip(
                    "This mod is hosted on MEGA.\n"
                    "Click to open the download dialog with the MEGA link pre-filled.\n"
                    "You will need the MEGA desktop client or browser to download."
                )
                mega_btn.clicked.connect(lambda: self.install_direct.emit(self.entry))
            else:
                mega_btn = QPushButton("📥 Get from MEGA")
                mega_btn.setObjectName("primary_btn")
                mega_btn.setToolTip(
                    "This mod is hosted on MEGA.\n"
                    "Visit the source page to find the MEGA download link.\n"
                    "You will need the MEGA desktop client or browser to download."
                )
                mega_btn.clicked.connect(lambda: self.open_url.emit(self.entry["url"]))
            action_row.addWidget(mega_btn, 1)

        elif download_action in ("manual", "download_save"):
            # Manual download — user must browse to the source page
            find_btn = QPushButton("🔍 Find download")
            find_btn.setObjectName("primary_btn")
            find_btn.setToolTip(
                "Opens the GBAtemp page where you can find and download this file.\n"
                "After downloading, use ➕ Import in the relevant mod panel to install it."
            )
            find_btn.clicked.connect(lambda: self.open_url.emit(self.entry["url"]))
            action_row.addWidget(find_btn, 1)

        else:
            # Generic: direct download available or user can paste a URL
            dl_label = "⬇ Download"
            dl_btn = QPushButton(dl_label)
            dl_btn.setObjectName("primary_btn")
            dl_btn.setToolTip(
                "Download and install this mod directly in PS2 Mod Manager.\n"
                "Paste a direct download link (ZIP, 7z, PNACH, Google Drive…) "
                "to download and install a mod."
            )
            dl_btn.clicked.connect(lambda: self.install_direct.emit(self.entry))
            action_row.addWidget(dl_btn, 1)

        layout.addLayout(action_row)

    def _theme_text_color(self, dark_theme_color, light_theme_color):
        light = self.palette().window().color().lightness() > 160
        return light_theme_color if light else dark_theme_color

    def set_compact(self, compact: bool) -> None:
        """Change card density without restarting thumbnail downloads."""
        margin = 6 if compact else 10
        self._outer_layout.setContentsMargins(margin, margin, margin, margin)
        self._outer_layout.setSpacing(6 if compact else 10)
        self._body_layout.setSpacing(4 if compact else 8)
        for widget in self._detail_widgets:
            widget.setVisible(not compact)

    def set_card_size(self, size: int) -> None:
        self.setMinimumWidth(max(180, int(size) - 24))
        self.setMaximumWidth(max(220, int(size)))

    def mousePressEvent(self, event):
        if event.button() == Qt.MouseButton.LeftButton:
            self.selected.emit(self.entry)
        super().mousePressEvent(event)

    def _toggle_favorite(self):
        author = self.entry["author"]
        favs = list(getattr(self.config, "favorite_authors", []))
        is_fav = author in favs
        if is_fav:
            favs.remove(author)
        else:
            favs.append(author)
        self.config.favorite_authors = favs
        _save_browse_config(self.config, "updating favorites")

        new_fav = not is_fav
        self._fav_btn.setText("❤" if new_fav else "🤍")
        self._fav_btn.setStyleSheet(
            "border: none; background: transparent; font-size: 14px;"
            + ("color: #e94560;" if new_fav else "color: #505080;")
        )
        self._fav_btn.setToolTip("Remove from favorites" if new_fav else "Add author to favorites")
        self._fav_btn.setAccessibleDescription(
            f"{'Remove' if new_fav else 'Add'} {author} {'from' if new_fav else 'to'} favorite authors"
        )
        self.favorite_toggled.emit(author, new_fav)

    def _load_cover_with_fallback(self, primary_url: str, fallback_url: str):
        """Try *primary_url* (GameTDB cover); if it yields a null/empty image try *fallback_url*."""
        success = self._fetch_and_display(primary_url)
        if not success and fallback_url:
            self._fetch_and_display(fallback_url)

    def _load_thumbnail(self, url: str):
        """Load an image from *url* and display it in the cover art label."""
        self._fetch_and_display(url)

    def _fetch_and_display(self, url: str) -> bool:
        """Download *url* to a temp file, scale it to the cover art label size,
        and update the label on the main thread.  Returns True on success."""
        if not url:
            return False
        try:
            data = _fetch_browse_cover_art_data(url)
        except Exception as exc:
            logger.warning("Could not fetch browse cover art from %s: %s", url, exc)
            return False
        if len(data) < 512:
            # Too small — likely a 404 placeholder or empty response
            logger.warning(
                "Browse cover art response from %s was too small (%d bytes); "
                "keeping placeholder icon",
                url,
                len(data),
            )
            return False
        image = QImage.fromData(data)
        if image.isNull():
            logger.warning(
                "Browse cover art from %s was not a valid image; "
                "keeping placeholder icon",
                url,
            )
            return False
        with tempfile.NamedTemporaryFile(suffix=".jpg", delete=False) as f:
            tmp = f.name
            f.write(data)

        def _update():
            if not self._cover_lbl:
                return
            pix = QPixmap(tmp).scaled(
                60, 88,
                Qt.AspectRatioMode.KeepAspectRatio,
                Qt.TransformationMode.SmoothTransformation,
            )
            if not pix.isNull():
                self._cover_lbl.setPixmap(pix)
                self._cover_lbl.setText("")
                self._cover_lbl.setStyleSheet(
                    "background: #0a0f20; border: 1px solid #1a2050; border-radius: 4px;"
                )
            else:
                logger.warning(
                    "Browse cover art from %s was not a valid image; "
                    "keeping placeholder icon",
                    url,
                )
            try:
                os.unlink(tmp)
            except OSError as exc:
                logger.warning("Could not remove temporary browse cover art file %s: %s", tmp, exc)

        QTimer.singleShot(0, _update)
        return True


# ---------------------------------------------------------------------------
# Cover art download dialog
# ---------------------------------------------------------------------------

class _CoverDownloadResult(QObject):
    finished = pyqtSignal(str, object, str)
    progress = pyqtSignal(str, int, str)


def _run_cover_job(result, request_id, operation, values, stop):
    """Perform cover I/O without retaining any dialog or widget."""
    from src.core.downloader import fetch_cover_art, normalize_cover_serial

    payload = None
    error = ""
    try:
        if operation == "scan":
            from src.core.game_library import scan_library
            from src.core.game_registry import lookup_game_title
            seen = set()
            payload = []
            for game in scan_library(
                values["library"], strict=True,
                pcsx2_cache_path=values.get("pcsx2_cache_path", ""),
            ):
                serial = normalize_cover_serial(game.serial or "")
                if serial and serial not in seen:
                    seen.add(serial)
                    payload.append((serial, game.title or lookup_game_title(serial) or serial))
            payload.sort(key=lambda item: (item[1].casefold(), item[0]))
        elif operation == "single":
            payload = fetch_cover_art(values["serial"], values["destination"], values["region"])
        else:
            ok = skipped = failed = 0
            remaining = []
            serials = values["serials"]
            for index, (serial, title) in enumerate(serials):
                if stop.is_set():
                    remaining.extend(serials[index:])
                    break
                result.progress.emit(request_id, index, "downloading")
                try:
                    if values["skip_existing"] and (Path(values["destination"]) / f"{serial}.jpg").is_file():
                        skipped += 1
                        outcome = "skipped, exists"
                    elif fetch_cover_art(serial, values["destination"], values["region"]):
                        ok += 1
                        outcome = "downloaded"
                    else:
                        failed += 1
                        remaining.append((serial, title))
                        outcome = "not found or failed"
                except Exception as exc:
                    logger.warning("Could not download cover for %s: %s", serial, exc)
                    failed += 1
                    remaining.append((serial, title))
                    outcome = "not found or failed"
                result.progress.emit(request_id, index, outcome)
            payload = {"ok": ok, "skipped": skipped, "failed": failed, "remaining": remaining,
                       "stopped": stop.is_set()}
    except Exception as exc:
        logger.warning("Cover %s failed: %s", operation, exc)
        error = str(exc) or type(exc).__name__
    finally:
        result.finished.emit(request_id, payload, error)
        result.deleteLater()


class CoverDownloadDialog(QDialog):
    """Download PS2 cover art from GameTDB by game serial or game title.

    Tabs:
    * **Single Download** — search by game name to get serial suggestions, then
      download the cover for the chosen serial.
    * **Bulk Download** — download cover art for every game detected in the
      configured game library folder in one click.
    """

    def __init__(self, config: AppConfig, parent=None, initial_serial: str = ""):
        super().__init__(parent)
        self.config = config
        self._closed = False
        self._operation = ""
        self._request_id = ""
        self._stop_event = None
        self._retry_serials = []
        self._bulk_library = ""
        self._job_values = {}
        self.setWindowTitle("Download Cover Art")
        self.setMinimumWidth(560)
        self.setMinimumHeight(480)
        self._build()
        self._restore_state()
        self._wire_state_persistence()
        if initial_serial:
            self._tabs.setCurrentIndex(0)
            self._id_edit.setText(initial_serial)

    def _build(self):
        from src.core.game_registry import title_to_serials

        layout = QVBoxLayout(self)
        layout.setSpacing(10)
        layout.setContentsMargins(16, 16, 16, 16)

        # Header
        hdr = QLabel(
            "Download PS2 cover art from "
            "<a href='https://www.gametdb.com'>GameTDB</a> — free, high-quality scans."
        )
        hdr.setOpenExternalLinks(True)
        hdr.setWordWrap(True)
        layout.addWidget(hdr)

        # ── Tabbed UI ─────────────────────────────────────────────────────
        self._tabs = QTabWidget()
        layout.addWidget(self._tabs, 1)

        # ── Tab 1: Single download ────────────────────────────────────────
        single_widget = QWidget()
        single_layout = QVBoxLayout(single_widget)
        single_layout.setSpacing(10)
        single_layout.setContentsMargins(12, 12, 12, 12)

        sep1 = QFrame()
        sep1.setFrameShape(QFrame.Shape.HLine)
        sep1.setFrameShadow(QFrame.Shadow.Sunken)
        single_layout.addWidget(sep1)

        single_layout.addWidget(QLabel(
            "<b>Step 1 (optional):</b> Search by game name to find its serial:"
        ))
        search_row = QHBoxLayout()
        self._search_edit = QLineEdit()
        self._search_edit.setPlaceholderText("e.g. God of War, Persona 4, Crash Bandicoot…")
        self._search_edit.textChanged.connect(self._on_search_changed)
        search_row.addWidget(self._search_edit, 1)
        clear_search_btn = QPushButton("✕")
        clear_search_btn.setFixedWidth(28)
        clear_search_btn.setToolTip("Clear search")
        clear_search_btn.setAccessibleName("Clear search field")
        clear_search_btn.setAccessibleDescription("Clear the browse search query")
        clear_search_btn.clicked.connect(self._search_edit.clear)
        search_row.addWidget(clear_search_btn)
        single_layout.addLayout(search_row)

        # Results list — hidden until there are suggestions
        self._suggestions = QListWidget()
        self._suggestions.setMaximumHeight(140)
        self._suggestions.hide()
        self._suggestions.itemClicked.connect(self._on_suggestion_clicked)
        single_layout.addWidget(self._suggestions)

        # ── Serial / ID field ─────────────────────────────────────────────
        sep2 = QFrame()
        sep2.setFrameShape(QFrame.Shape.HLine)
        sep2.setFrameShadow(QFrame.Shadow.Sunken)
        single_layout.addWidget(sep2)

        single_layout.addWidget(QLabel(
            "<b>Step 2:</b> Enter (or confirm) the game serial and click Download:"
        ))
        id_row = QHBoxLayout()
        id_row.addWidget(QLabel("Serial:"))
        self._id_edit = QLineEdit()
        self._id_edit.setPlaceholderText("e.g. SLUS-20062")
        id_row.addWidget(self._id_edit, 1)
        single_layout.addLayout(id_row)

        region_row = QHBoxLayout()
        region_row.addWidget(QLabel("Region:"))
        self._region_combo = QComboBox()
        self._region_combo.addItems(["EN", "US", "EU", "JP", "KO", "ZHCN"])
        region_row.addWidget(self._region_combo)
        region_row.addStretch()
        single_layout.addLayout(region_row)

        # Status + progress
        self._status = QLabel("")
        self._status.setTextFormat(Qt.TextFormat.PlainText)
        self._status.setWordWrap(True)
        single_layout.addWidget(self._status)

        self._progress = QProgressBar()
        self._progress.setRange(0, 0)
        self._progress.hide()
        single_layout.addWidget(self._progress)

        single_layout.addStretch()

        # Buttons
        btns = QHBoxLayout()
        self._dl_btn = QPushButton("⬇ Download Cover")
        self._dl_btn.setObjectName("primary_btn")
        self._dl_btn.clicked.connect(self._download)
        btns.addWidget(self._dl_btn)
        close_btn1 = QPushButton("Close")
        close_btn1.clicked.connect(self.reject)
        close_btn1.setAutoDefault(False)
        btns.addWidget(close_btn1)
        single_layout.addLayout(btns)

        self._tabs.addTab(single_widget, "🖼 Single Download")

        # ── Tab 2: Bulk download ──────────────────────────────────────────
        bulk_widget = QWidget()
        bulk_layout = QVBoxLayout(bulk_widget)
        bulk_layout.setSpacing(10)
        bulk_layout.setContentsMargins(12, 12, 12, 12)

        bulk_info = QLabel(
            "<b>Bulk Download</b> — automatically download cover art for every game "
            "found in your game library folder. Uses the serial embedded in each "
            "game's filename (e.g. <code>SLUS-20062</code>). Games with no recognised "
            "serial are skipped."
        )
        bulk_info.setWordWrap(True)
        bulk_layout.addWidget(bulk_info)

        lib_row = QHBoxLayout()
        lib_row.addWidget(QLabel("Library folder:"))
        self._lib_lbl = QLabel(
            self.config.game_library_path or "Not configured — set in Settings"
        )
        self._lib_lbl.setTextFormat(Qt.TextFormat.PlainText)
        self._lib_lbl.setWordWrap(True)
        self._lib_lbl.setStyleSheet("color: #8090b0; font-size: 11px;")
        lib_row.addWidget(self._lib_lbl, 1)
        bulk_layout.addLayout(lib_row)

        bulk_region_row = QHBoxLayout()
        bulk_region_row.addWidget(QLabel("Region for bulk download:"))
        self._bulk_region_combo = QComboBox()
        self._bulk_region_combo.addItems(["EN", "US", "EU", "JP", "KO", "ZHCN"])
        bulk_region_row.addWidget(self._bulk_region_combo)
        bulk_region_row.addStretch()
        bulk_layout.addLayout(bulk_region_row)

        self._skip_existing_check = QCheckBox("Skip games that already have a cover downloaded")
        self._skip_existing_check.setChecked(True)
        bulk_layout.addWidget(self._skip_existing_check)

        # Game list + results
        bulk_layout.addWidget(QLabel("Games found in library:"))
        self._bulk_list = QListWidget()
        self._bulk_list.setSelectionMode(QListWidget.SelectionMode.NoSelection)
        bulk_layout.addWidget(self._bulk_list, 1)

        self._bulk_status = QLabel("")
        self._bulk_status.setTextFormat(Qt.TextFormat.PlainText)
        self._bulk_status.setWordWrap(True)
        bulk_layout.addWidget(self._bulk_status)

        self._bulk_progress = QProgressBar()
        self._bulk_progress.setRange(0, 100)
        self._bulk_progress.hide()
        bulk_layout.addWidget(self._bulk_progress)

        bulk_btns = QHBoxLayout()
        self._bulk_scan_btn = QPushButton("🔍 Scan Library")
        self._bulk_scan_btn.clicked.connect(self._bulk_scan)
        bulk_btns.addWidget(self._bulk_scan_btn)
        self._bulk_dl_btn = QPushButton("⬇ Download All Covers")
        self._bulk_dl_btn.setObjectName("primary_btn")
        self._bulk_dl_btn.setEnabled(False)
        self._bulk_dl_btn.clicked.connect(self._bulk_download)
        bulk_btns.addWidget(self._bulk_dl_btn)
        self._bulk_retry_btn = QPushButton("Retry Remaining")
        self._bulk_retry_btn.setEnabled(False)
        self._bulk_retry_btn.clicked.connect(self._retry_bulk_download)
        bulk_btns.addWidget(self._bulk_retry_btn)
        self._bulk_stop_btn = QPushButton("Stop After Current")
        self._bulk_stop_btn.setEnabled(False)
        self._bulk_stop_btn.clicked.connect(self._stop_bulk_download)
        bulk_layout.addWidget(self._bulk_stop_btn)
        close_btn2 = QPushButton("Close")
        close_btn2.clicked.connect(self.reject)
        close_btn2.setAutoDefault(False)
        bulk_btns.addWidget(close_btn2)
        bulk_layout.addLayout(bulk_btns)

        self._tabs.addTab(bulk_widget, "📦 Bulk Download (Library)")

        # Keep reference so the inner lambda can call it
        self._title_to_serials = title_to_serials
        # Cache for bulk scan results: list of (serial, display_name)
        self._bulk_serials: list = []
        for button in (self._dl_btn, self._bulk_scan_btn, self._bulk_dl_btn,
                       self._bulk_retry_btn, self._bulk_stop_btn):
            button.setAutoDefault(False)

    def _cover_state_bucket(self) -> dict:
        return ui_state_bucket(self.config, _COVER_DOWNLOAD_STATE_KEY)

    def _cover_state(self) -> dict:
        try:
            selected_tab = int(getattr(self._tabs, "currentIndex", lambda: 0)() or 0)
        except (TypeError, ValueError):
            selected_tab = 0
        search_query = getattr(self._search_edit, "text", lambda: "")() or ""
        single_region = getattr(self._region_combo, "currentText", lambda: "EN")() or "EN"
        bulk_region = getattr(self._bulk_region_combo, "currentText", lambda: "EN")() or "EN"
        skip_existing = bool(getattr(self._skip_existing_check, "isChecked", lambda: True)())
        return {
            "selected_tab": selected_tab,
            "search_query": search_query.strip(),
            "single_region": single_region,
            "bulk_region": bulk_region,
            "skip_existing": skip_existing,
        }

    def _save_state(self, *_args, context: str = "updating cover download dialog state") -> None:
        bucket = self._cover_state_bucket()
        bucket.update(self._cover_state())
        _save_browse_config(self.config, context)

    def _restore_state(self) -> None:
        bucket = self._cover_state_bucket()
        state_changed = False
        search_query = str(bucket.get("search_query", "") or "")
        stripped_query = search_query.strip()
        if stripped_query != search_query:
            state_changed = True
        search_query = stripped_query
        if hasattr(self, "_search_edit") and hasattr(self._search_edit, "setText"):
            self._search_edit.setText(search_query)
        single_region = bucket.get("single_region", "EN")
        if not self._set_combo_text(self._region_combo, single_region):
            logger.warning(
                "Saved cover download single-region %r is no longer available; using EN",
                single_region,
            )
            state_changed = True
        bulk_region = bucket.get("bulk_region", "EN")
        if not self._set_combo_text(self._bulk_region_combo, bulk_region):
            logger.warning(
                "Saved cover download bulk-region %r is no longer available; using EN",
                bulk_region,
            )
            state_changed = True
        self._skip_existing_check.setChecked(bool(bucket.get("skip_existing", True)))
        raw_selected_tab = bucket.get("selected_tab", 0)
        try:
            selected_tab = int(raw_selected_tab or 0)
        except (TypeError, ValueError):
            logger.warning(
                "Saved cover download tab index %r is invalid; using the first tab",
                raw_selected_tab,
            )
            selected_tab = 0
            state_changed = True
        tab_count = self._tabs.count() if hasattr(self._tabs, "count") else 0
        if tab_count > 0:
            clamped_tab = max(0, min(selected_tab, tab_count - 1))
            if clamped_tab != selected_tab:
                logger.warning(
                    "Saved cover download tab index %r is no longer available; using %d",
                    raw_selected_tab,
                    clamped_tab,
                )
                state_changed = True
            self._tabs.setCurrentIndex(clamped_tab)
        elif selected_tab != 0:
            logger.warning(
                "Saved cover download tab index %r is invalid for an empty dialog; using the first tab",
                raw_selected_tab,
            )
            state_changed = True
        if state_changed:
            self._save_state(context="sanitizing cover download dialog state")

    def _wire_state_persistence(self) -> None:
        self._tabs.currentChanged.connect(self._save_state)
        self._region_combo.currentIndexChanged.connect(self._save_state)
        self._bulk_region_combo.currentIndexChanged.connect(self._save_state)
        self._skip_existing_check.stateChanged.connect(self._save_state)

    @staticmethod
    def _set_combo_text(combo, value: object) -> bool:
        text = value if isinstance(value, str) else str(value or "")
        finder = getattr(combo, "findText", None)
        index = finder(text) if callable(finder) else -1
        if index >= 0:
            combo.setCurrentIndex(index)
            return True
        return False

    # ------------------------------------------------------------------
    # Game-name search helpers
    # ------------------------------------------------------------------

    def _apply_serial_selection(self, serial: str):
        """Fill the serial field and show the download hint for *serial*."""
        if not serial:
            return
        self._id_edit.setText(serial)
        self._suggestions.hide()
        if hasattr(self, "_status"):
            self._status.setText(
                f"Serial set to {serial} — click Download to fetch cover art."
            )

    def _on_search_changed(self, text: str):
        """Populate the suggestions list from the game registry."""
        self._suggestions.clear()
        text = text.strip()
        if len(text) < 2:
            self._suggestions.hide()
            return
        hits = self._title_to_serials(text)
        if not hits:
            self._suggestions.hide()
            return
        if len(hits) == 1:
            serial, _title = hits[0]
            self._apply_serial_selection(serial)
            return
        for serial, title in hits[:20]:
            item = QListWidgetItem(f"{serial}  —  {title}")
            item.setData(Qt.ItemDataRole.UserRole, serial)
            self._suggestions.addItem(item)
        self._suggestions.show()

    def _on_suggestion_clicked(self, item: "QListWidgetItem"):
        """Fill the serial field when the user clicks a suggestion."""
        serial = item.data(Qt.ItemDataRole.UserRole)
        if serial:
            self._apply_serial_selection(serial)

    # ------------------------------------------------------------------
    # Single download
    # ------------------------------------------------------------------

    def _download(self):
        from src.core.downloader import normalize_cover_serial
        if self._closed or self._operation:
            return
        game_id = normalize_cover_serial(self._id_edit.text())
        if not game_id:
            self._status.setText("⚠  Enter a serial such as SLUS-20062, or search by name above.")
            return
        self._id_edit.setText(game_id)
        self._progress.show()
        self._status.setText(f"Downloading cover for {game_id}…")
        self._start_cover_job("single", {
            "serial": game_id, "destination": self.config.cover_art_path or str(THUMBNAILS_DIR),
            "region": self._region_combo.currentText(),
        })

    # ------------------------------------------------------------------
    # Bulk download helpers
    # ------------------------------------------------------------------

    def _bulk_scan(self):
        """Scan the game library and populate the list with found serials."""
        if self._closed or self._operation:
            return
        lib_path = self.config.game_library_path or ""
        if not lib_path:
            self._bulk_status.setText(
                "⚠  No game library path configured. Set it in Settings → Paths."
            )
            return
        if not getattr(self.config, "mods_storage_path", ""):
            QMessageBox.warning(
                self, "Mod Storage Not Configured",
                "Configure a Mod Storage folder in Settings before installing patches.",
            )
            return

        self._bulk_status.setText("Scanning library…")
        self._bulk_list.clear()
        self._bulk_serials = []
        self._retry_serials = []
        self._bulk_library = lib_path
        self._lib_lbl.setText(lib_path)
        from src.core.game_library import pcsx2_game_cache_path
        self._start_cover_job("scan", {
            "library": lib_path,
            "pcsx2_cache_path": pcsx2_game_cache_path(
                getattr(self.config, "pcsx2_path", "")
            ),
        })

    def _bulk_download(self):
        """Download covers for all serials found by the last scan."""
        self._begin_bulk_download(self._bulk_serials)

    def _retry_bulk_download(self):
        self._begin_bulk_download(self._retry_serials)

    def _begin_bulk_download(self, serials):
        if self._closed or self._operation or not serials:
            return
        if self._bulk_library != (self.config.game_library_path or ""):
            self._bulk_status.setText("Library folder changed. Scan Library again before downloading.")
            return
        serials = tuple(serials)
        self._bulk_list.clear()
        for serial, title in serials:
            self._bulk_list.addItem(f"{serial}  —  {title}")
        self._bulk_progress.setValue(0)
        self._bulk_progress.setRange(0, len(serials))
        self._bulk_progress.show()
        self._bulk_status.setText(f"Starting {len(serials)} cover download(s)…")
        self._start_cover_job("bulk", {
            "serials": serials, "destination": self.config.cover_art_path or str(THUMBNAILS_DIR),
            "region": self._bulk_region_combo.currentText(),
            "skip_existing": self._skip_existing_check.isChecked(),
        })

    def _start_cover_job(self, operation, values):
        self._operation = operation
        self._job_values = values
        self._stop_event = threading.Event()
        self.destroyed.connect(lambda _obj=None, stop=self._stop_event: stop.set())
        self._request_id = request_id = uuid.uuid4().hex
        result = _CoverDownloadResult()
        result.finished.connect(self._on_cover_finished)
        result.progress.connect(self._on_cover_progress)
        self._update_cover_controls()
        try:
            threading.Thread(target=_run_cover_job,
                             args=(result, request_id, operation, values, self._stop_event),
                             daemon=True).start()
        except RuntimeError as exc:
            result.deleteLater()
            self._on_cover_finished(request_id, None, str(exc))

    def _update_cover_controls(self):
        busy = bool(self._operation)
        for widget in (self._dl_btn, self._id_edit, self._search_edit, self._suggestions,
                       self._region_combo, self._bulk_region_combo, self._skip_existing_check,
                       self._bulk_scan_btn):
            widget.setEnabled(not busy)
        self._bulk_dl_btn.setEnabled(not busy and bool(self._bulk_serials))
        self._bulk_retry_btn.setEnabled(not busy and bool(self._retry_serials))
        self._bulk_stop_btn.setEnabled(self._operation == "bulk")

    def _stop_bulk_download(self):
        if self._operation == "bulk":
            self._stop_event.set()
            self._bulk_stop_btn.setEnabled(False)
            self._bulk_status.setText("Stopping after the current file; remaining games can be retried.")

    @pyqtSlot(str, int, str)
    def _on_cover_progress(self, request_id, index, outcome):
        if self._closed or self._operation != "bulk" or request_id != self._request_id:
            return
        serials = self._job_values["serials"]
        serial, title = serials[index]
        item = self._bulk_list.item(index)
        if item:
            item.setText(f"{serial}  —  {title}  ({outcome})")
        self._bulk_progress.setValue(index if outcome == "downloading" else index + 1)
        if not self._stop_event.is_set():
            self._bulk_status.setText(f"{index + 1}/{len(serials)}: {serial} — {outcome}")

    @pyqtSlot(str, object, str)
    def _on_cover_finished(self, request_id, payload, error):
        if self._closed or not self._operation or request_id != self._request_id:
            return
        operation, values = self._operation, self._job_values
        self._operation = ""
        self._progress.hide()
        self._bulk_progress.hide()
        if operation == "single":
            self._status.setText(
                f"✅  Saved to: {payload}" if payload and not error else
                f"❌  {error or 'Cover not found or download failed.'} Try another region or retry."
            )
        elif operation == "scan":
            if values["library"] != (self.config.game_library_path or ""):
                self._bulk_status.setText("Library folder changed. Scan Library again.")
            elif error:
                self._bulk_status.setText(f"❌  Scan failed: {error}\nCheck the folder and retry Scan Library.")
            else:
                self._bulk_serials = list(payload)
                for serial, title in payload:
                    self._bulk_list.addItem(f"{serial}  —  {title}")
                self._bulk_status.setText(
                    f"Found {len(payload)} game(s) with recognised serials." if payload else
                    "No games with recognisable serials found. Check filenames or use Single Download."
                )
        elif error:
            self._retry_serials = list(values["serials"])
            self._bulk_status.setText(f"❌  Could not start/finish downloads: {error}\nRetry Remaining to try again.")
        else:
            self._retry_serials = list(payload["remaining"])
            self._bulk_status.setText(
                f"{'Stopped' if payload['stopped'] else 'Done'} — {payload['ok']} downloaded, "
                f"{payload['skipped']} skipped, {payload['failed']} failed/not found. "
                f"{len(self._retry_serials)} remaining."
            )
        self._update_cover_controls()

    def done(self, result):
        self._closed = True
        if self._stop_event is not None:
            self._stop_event.set()
        self._save_state(context="closing cover download dialog")
        super().done(result)


# ---------------------------------------------------------------------------
# Download-from-URL install dialog
# ---------------------------------------------------------------------------

class _DownloadInstallResult(QObject):
    phase = pyqtSignal(str, str)
    progress = pyqtSignal(str, object, object)
    finished = pyqtSignal(str, bool, str)
    installed = pyqtSignal()
    prepared = pyqtSignal(object, str)
    registration_failed = pyqtSignal(str, object)

    def __init__(self, request_id, state, mod_type, config, db):
        from PyQt6.QtCore import QCoreApplication

        super().__init__(QCoreApplication.instance())
        self._request_id = request_id
        self._state = state
        self._mod_type = mod_type
        self._config = config
        self._db = db
        self._completed = False
        self.prepared.connect(self._complete_install)

    @pyqtSlot(object, str)
    def _complete_install(self, payload, error):
        """Commit shared state on the UI thread, independently of dialog lifetime."""
        if self._completed:
            return
        self._completed = True
        state = self._state
        success = False
        message = error
        try:
            if payload is not None:
                mod = payload["mod"]
                try:
                    if not Path(mod.path).is_dir():
                        raise FileNotFoundError(f"The prepared folder is missing: {mod.path}")
                    if mod.catalogue_id and any(
                        existing.installed
                        and getattr(existing, "catalogue_id", "") == mod.catalogue_id
                        for existing in self._db.all()
                    ):
                        raise ValueError(
                            "This exact catalogue entry is already installed; review it in the Mod Manager."
                        )
                    self._db.add(mod)
                except Exception as exc:
                    logger.warning("Could not register downloaded mod %s: %s", mod.name, exc)
                    message = (
                        f"❌  Library save failed: {exc}\n"
                        f"Prepared folder: {mod.path}\n"
                        "Retry Library Save reuses these files without downloading again. "
                        "If you close this dialog, use Import with that folder to recover them."
                    )
                    self.registration_failed.emit(self._request_id, {
                        **payload, "state": state, "config": self._config,
                    })
                else:
                    success = True
                    message = f"✅  Installed: {mod.name}"
            try:
                from src.core.download_history import record_event, STATUS_SUCCESS, STATUS_FAILED
                record_event(
                    self._config, mod_name=payload["mod"].name if payload else (
                        state["name"] or Path(urlparse(state["url"]).path).name or "downloaded_mod"
                    ),
                    mod_type=self._mod_type.value, serial=state["game"],
                    source_url=state["source_url"] or state["url"],
                    status=STATUS_SUCCESS if success else STATUS_FAILED,
                    size_bytes=payload["size"] if payload else 0,
                    note="" if success else message,
                )
            except Exception as exc:
                if success:
                    logger.warning("Could not record browse download history for %s: %s", state["name"], exc)
                else:
                    logger.warning("Could not record failed browse download history for %s: %s", state["name"], exc)
                message += "\nDownload history could not be saved."
            if success:
                self.installed.emit()
        finally:
            ActiveDownloads.finish(self._request_id)
            self.finished.emit(self._request_id, success, message)
            self.deleteLater()


def _is_download_url(url: str) -> bool:
    try:
        parsed = urlparse(url)
        return parsed.scheme in ("http", "https") and bool(parsed.hostname)
    except ValueError:
        return False


def _run_direct_download(result, request_id, state, mod_type, config, url=None):
    """Run from immutable request values, never retaining a dialog or its widgets."""
    tmpdir = None
    downloaded_archive = None
    phase = "resolving"
    source_url = state["source_url"] or state["url"]
    payload = None
    error = ""
    try:
        if url is None:
            url = DownloadInstallDialog._convert_url(state["url"])
        if not url or not _is_download_url(url):
            raise DownloadError(
                "Could not resolve a direct file URL. Open the source in your browser "
                "and copy a direct file link, or download manually and use Import."
            )
        phase = "downloading"
        ActiveDownloads.set_phase(request_id, phase)
        result.phase.emit(request_id, phase)
        fname = Path(unquote(urlparse(url).path)).name
        if fname in ("", ".", ".."):
            fname = "downloaded_mod"
        if not Path(fname).suffix:
            fname += ".zip"
        tmpdir = tempfile.mkdtemp(prefix="ps2mm_dl_")
        dest = str(Path(tmpdir) / fname)
        last_progress = 0.0

        def progress(received, total):
            nonlocal last_progress
            ActiveDownloads.update(request_id, received, total)
            now = time.monotonic()
            if now - last_progress >= 0.1 or (total > 0 and received >= total):
                result.progress.emit(request_id, received, total)
                last_progress = now

        download_file(url, dest, progress)
        downloaded_archive = dest
        phase = "installing"
        ActiveDownloads.set_installing(request_id)
        result.phase.emit(request_id, phase)
        from src.core.mod_manager import ModManager
        mod = ModManager.prepare_install(
            source_path=dest, mod_type=mod_type, dest_base=config.mods_storage_path,
            name=state["name"] or Path(fname).stem, author=state["author"],
            version=state.get("catalogue_version", ""),
            game_id=state["game"], description=state["description"], source_url=source_url,
        )
        mod.catalogue_id = state.get("catalogue_id", "")
        try:
            installed_size = Path(dest).stat().st_size
        except OSError as exc:
            logger.warning("Could not determine downloaded size for %s: %s", dest, exc)
            installed_size = 0
        payload = {"mod": mod, "size": installed_size}
    except Exception as exc:
        error = str(exc) or type(exc).__name__
        logger.warning("Direct download %s failed: %s", phase, error)
        if downloaded_archive is not None:
            error = (
                f"❌  {phase.capitalize()} failed: {error}\n"
                f"The downloaded file was kept at: {downloaded_archive}\n"
                "Use Import to retry installation from that file without downloading again. "
                "Move it to a permanent location if it must survive temporary-file cleanup."
            )
            tmpdir = None
        else:
            error = (
                f"❌  {phase.capitalize()} failed: {error}\n"
                "Your entries are preserved. Retry starts a new download; it does not resume a partial file."
            )
    finally:
        if tmpdir:
            shutil.rmtree(tmpdir, ignore_errors=True)
        result.prepared.emit(payload, error)


class DownloadInstallDialog(QDialog):
    """
    Download any direct URL (ZIP, 7z, PNACH, PNG) and import it as a mod.
    Google Drive share links are auto-converted. MEGA links get guidance.
    """

    def __init__(self, config: AppConfig, db, parent=None):
        super().__init__(parent)
        self.config = config
        self.db = db
        self._busy = False
        self._closed = False
        self._request_id = ""
        self._prepared_download = None
        self.setWindowTitle("Download & Install Mod from URL")
        self.setMinimumSize(480, 380)
        self.resize(640, 620)
        self._build()
        self._restore_state()

    def _build(self):
        outer = QVBoxLayout(self)
        body = QWidget()
        layout = QVBoxLayout(body)
        layout.setSpacing(12)
        layout.setContentsMargins(20, 20, 20, 20)

        info = QLabel(
            "<b>Paste a direct download URL below.</b><br>"
            "Supported: HTTPS links to ZIP, 7z, RAR, PNACH, PNG, Google Drive, "
            "<span style='color:#60b0e0;'>MediaFire</span> (auto-resolved).<br>"
            "<span style='color:#a0c070;'>RAR files</span> are extracted automatically "
            "(requires the <code>unrar</code> command-line tool on your system PATH).<br>"
            "MEGA links must be downloaded manually.<br>"
            "<span style='color:#a08040;'>🔒 Patreon attachments:</span> "
            "log in to Patreon, open the post, download <b>all parts</b> to the same "
            "folder, then use <b>📦 Archive</b> import in the Texture Packs panel — "
            "select Part 1 and the app will find and extract all other parts automatically."
        )
        info.setTextFormat(Qt.TextFormat.RichText)
        info.setWordWrap(True)
        layout.addWidget(info)

        url_row = QHBoxLayout()
        url_row.addWidget(QLabel("URL:"))
        self._url_edit = QLineEdit()
        self._url_edit.setAccessibleName("Download file URL")
        self._url_edit.setPlaceholderText("https://example.com/texture_pack.zip")
        url_row.addWidget(self._url_edit, 1)
        layout.addLayout(url_row)

        type_row = QHBoxLayout()
        type_row.addWidget(QLabel("Mod type:"))
        self._type_combo = QComboBox()
        self._type_combo.addItem("🎨 Texture Pack", ModType.TEXTURE_PACK)
        self._type_combo.addItem("🔧 PNACH Patch", ModType.PNACH)
        self._type_combo.addItem("🖼️ Cover Art", ModType.COVER_ART)
        self._type_combo.addItem("💾 Save File", ModType.SAVE_FILE)
        self._type_combo.addItem("⚡ Cheat", ModType.CHEAT)
        type_row.addWidget(self._type_combo)
        type_row.addStretch()
        layout.addLayout(type_row)

        meta_frame = QFrame()
        meta_frame.setObjectName("card")
        meta_layout = QVBoxLayout(meta_frame)
        meta_layout.setContentsMargins(10, 8, 10, 8)
        meta_layout.setSpacing(6)
        meta_layout.addWidget(QLabel("Optional metadata:"))

        self._name_edit = QLineEdit()
        self._name_edit.setPlaceholderText("Mod name (auto from filename)")
        self._author_edit = QLineEdit()
        self._author_edit.setPlaceholderText("Author name")
        self._game_edit = QLineEdit()
        self._game_edit.setPlaceholderText("Game name or serial ID (e.g. SLUS-20062)")
        self._desc_edit = QLineEdit()
        self._desc_edit.setPlaceholderText("Short description of the mod")
        self._source_url_edit = QLineEdit()
        self._source_url_edit.setPlaceholderText("Source page URL (e.g. https://gbatemp.net/threads/…)")

        for label, edit in [
            ("Name:", self._name_edit),
            ("Author:", self._author_edit),
            ("Game:", self._game_edit),
            ("Desc:", self._desc_edit),
            ("Source:", self._source_url_edit),
        ]:
            row = QHBoxLayout()
            lbl = QLabel(label)
            lbl.setFixedWidth(60)
            lbl.setBuddy(edit)
            row.addWidget(lbl)
            row.addWidget(edit, 1)
            meta_layout.addLayout(row)
        layout.addWidget(meta_frame)

        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        scroll.setFrameShape(QFrame.Shape.NoFrame)
        scroll.setWidget(body)
        outer.addWidget(scroll, 1)
        layout = outer
        self._status = QLabel("")
        self._status.setTextFormat(Qt.TextFormat.PlainText)
        self._status.setWordWrap(True)
        self._status.setStyleSheet("color: #9090b0;")
        layout.addWidget(self._status)

        self._progress = QProgressBar()
        self._progress.setRange(0, 100)
        self._progress.hide()
        layout.addWidget(self._progress)

        btns = QHBoxLayout()
        self._dl_btn = QPushButton("⬇ Download && Install")
        self._dl_btn.setObjectName("primary_btn")
        self._dl_btn.clicked.connect(self._download)
        btns.addWidget(self._dl_btn)
        self._new_download_btn = QPushButton("New Download")
        self._new_download_btn.setToolTip(
            "Keep the prepared files for manual recovery and edit a new download request."
        )
        self._new_download_btn.clicked.connect(self._new_download)
        self._new_download_btn.hide()
        btns.addWidget(self._new_download_btn)
        self._close_btn = QPushButton("Close")
        self._close_btn.clicked.connect(self.reject)
        btns.addWidget(self._close_btn)
        layout.addLayout(btns)

    def _dialog_state_bucket(self) -> dict:
        return ui_state_bucket(self.config, _DOWNLOAD_INSTALL_STATE_KEY)

    def _dialog_state(self) -> dict:
        mod_type = self._type_combo.currentData()
        if hasattr(mod_type, "value"):
            mod_type = mod_type.value
        elif mod_type is None:
            mod_type = ""
        else:
            mod_type = str(mod_type)
        return {
            "url": self._url_edit.text().strip(),
            "type": mod_type,
            "name": self._name_edit.text().strip(),
            "author": self._author_edit.text().strip(),
            "game": self._game_edit.text().strip(),
            "description": self._desc_edit.text().strip(),
            "source_url": self._source_url_edit.text().strip(),
        }

    def _save_state(self, context: str) -> None:
        bucket = self._dialog_state_bucket()
        bucket.update(self._dialog_state())
        _save_browse_config(self.config, context)

    def _restore_state(self) -> None:
        bucket = self._dialog_state_bucket()
        self._url_edit.setText(str(bucket.get("url", "") or ""))
        self._name_edit.setText(str(bucket.get("name", "") or ""))
        self._author_edit.setText(str(bucket.get("author", "") or ""))
        self._game_edit.setText(str(bucket.get("game", "") or ""))
        self._desc_edit.setText(str(bucket.get("description", "") or ""))
        self._source_url_edit.setText(str(bucket.get("source_url", "") or ""))
        saved_type = bucket.get("type", "")
        state_changed = False
        if saved_type and not self._set_combo_value(self._type_combo, saved_type):
            logger.warning(
                "Saved direct-download mod type %r is no longer available; using default",
                saved_type,
            )
            state_changed = True
        if state_changed:
            self._save_state("sanitizing direct download dialog state")

    @staticmethod
    def _set_combo_value(combo, value: object) -> bool:
        if combo is None:
            return False
        if hasattr(value, "value") and not isinstance(value, str):
            value = getattr(value, "value")
        if value in (None, ""):
            return False
        target = str(value)
        count = getattr(combo, "count", lambda: 0)()
        item_data = getattr(combo, "itemData", None)
        if not callable(item_data):
            return False
        for index in range(count):
            data = item_data(index)
            if data == value:
                combo.setCurrentIndex(index)
                return True
            if hasattr(data, "value") and getattr(data, "value") == value:
                combo.setCurrentIndex(index)
                return True
            if str(data) == target:
                combo.setCurrentIndex(index)
                return True
        return False

    def done(self, result):
        self._closed = True
        self._save_state("closing direct download dialog")
        super().done(result)

    @staticmethod
    def _convert_url(url: str) -> Optional[str]:
        """Convert a share-page URL to a direct download URL where possible.

        Handles:
        * Google Drive share links → direct ``uc?export=download`` URL
        * Dropbox share links → direct download (``dl=1``)
        * GitHub blob links → raw.githubusercontent.com
        * MediaFire file-page links → resolved via :func:`resolve_mediafire_url`
        * Yandex Disk share links → resolved via :func:`resolve_yandex_disk_url`

        Returns the converted URL, or the original *url* unchanged if no
        conversion was needed.  Returns ``None`` when the URL requires manual
        download (e.g. Google Drive folders / MediaFire folders / Patreon pages)
        or when an attempted host-specific resolution fails.
        """
        if not url:
            return url

        from src.core.downloader import (
            convert_share_url,
            resolve_mediafire_url,
            resolve_yandex_disk_url,
        )
        url = convert_share_url(url)
        try:
            import urllib.parse as _up
            _psd = _up.urlparse(url)
            _netloc = _psd.netloc.lower()
            _path = _psd.path.lower()
        except Exception as exc:
            logger.warning("Could not inspect browse download URL %s: %s", url, exc)
            return url

        # Google Drive folder pages are not direct file downloads.
        if _netloc in ("drive.google.com", "www.drive.google.com") and "/drive/folders/" in _path:
            return None

        # MediaFire folders are not direct single-file download links.
        if _netloc in ("www.mediafire.com", "mediafire.com") and "/folder/" in _path:
            return None

        # Patreon links require browser login and cannot be directly downloaded.
        if _netloc == "patreon.com" or _netloc.endswith(".patreon.com"):
            return None

        # MediaFire file page — resolve to direct download URL
        _is_mf = (_netloc in ("www.mediafire.com", "mediafire.com") and "/file/" in _path)
        if _is_mf:
            resolved = resolve_mediafire_url(url)
            return resolved  # None if resolution failed

        # Yandex Disk public share pages require API resolution.
        if _netloc in ("disk.yandex.ru", "www.disk.yandex.ru", "yadi.sk", "www.yadi.sk"):
            resolved = resolve_yandex_disk_url(url)
            return resolved

        return url

    def _download(self):
        if self._busy or self._closed:
            return
        if self._prepared_download is not None:
            self._retry_registration()
            return
        raw_url = self._url_edit.text().strip()
        if not _is_download_url(raw_url):
            self._status.setText("⚠  Enter a complete http(s) file URL.")
            self._url_edit.setFocus()
            return
        host = urlparse(raw_url).hostname.lower()
        if any(host == domain or host.endswith("." + domain) for domain in ("mega.nz", "mega.co.nz")):
            QMessageBox.information(
                self, "MEGA Link",
                "MEGA links require the MEGA desktop client.\n\n"
                "Please download the file manually, then use\n"
                "the ➕ Import button in the relevant mod panel.",
            )
            return
        self._run_download(raw_url)

    def _run_download(self, raw_url: str, url: Optional[str] = None):
        """Capture a request on the UI thread before any network work starts."""
        if self._busy or self._closed or self._prepared_download is not None:
            return
        mod_type = self._type_combo.currentData()
        if not self.config.mods_storage_path:
            self._status.setText("⚠  Configure a Mod Storage folder in Settings before downloading.")
            return
        if self.db is None:
            self._status.setText("⚠  The mod database is not ready. Please try again after startup.")
            return
        if not isinstance(mod_type, ModType):
            self._status.setText("⚠  Choose a mod type before downloading.")
            return
        state = self._dialog_state()
        state["url"] = raw_url
        state["catalogue_id"] = self.__dict__.get("_catalogue_id", "")
        state["catalogue_version"] = self.__dict__.get("_catalogue_version", "")
        config = deepcopy(self.config)
        self._save_state("starting direct download")
        self._request_id = request_id = uuid.uuid4().hex
        result = self._download_result(state, mod_type, config)
        self._set_download_busy(True)
        self._on_download_phase(request_id, "resolving")
        ActiveDownloads.register(
            request_id, state["name"] or Path(urlparse(raw_url).path).name or "downloaded_mod",
            source_url=state["source_url"] or raw_url, phase="resolving",
        )
        try:
            threading.Thread(
                target=_run_direct_download,
                args=(result, request_id, state, mod_type, config, url),
                daemon=True,
            ).start()
        except RuntimeError as exc:
            logger.warning("Could not start direct download worker: %s", exc)
            result._complete_install(None, f"Could not start download: {exc}\nPlease retry.")

    def _download_result(self, state, mod_type, config):
        result = _DownloadInstallResult(self._request_id, state, mod_type, config, self.db)
        result.phase.connect(self._on_download_phase)
        result.progress.connect(self._on_download_progress)
        result.finished.connect(self._on_download_finished)
        result.registration_failed.connect(self._on_registration_failed)
        parent = self.parent()
        while parent is not None:
            installed_signal = getattr(parent, "mod_installed", None)
            if installed_signal is not None:
                # Signal-to-signal delivery survives closing/deleting this dialog.
                result.installed.connect(installed_signal)
                break
            parent = parent.parent()
        return result

    @pyqtSlot(str, object)
    def _on_registration_failed(self, request_id, payload):
        if not self._closed and self._busy and request_id == self._request_id:
            self._prepared_download = payload

    def _retry_registration(self):
        payload = self._prepared_download
        self._request_id = uuid.uuid4().hex
        result = self._download_result(payload["state"], payload["mod"].mod_type, payload["config"])
        self._set_download_busy(True)
        ActiveDownloads.register(
            self._request_id, payload["mod"].name,
            source_url=payload["mod"].source_url, phase="installing",
        )
        result._complete_install(payload, "")

    def _new_download(self):
        if self._busy or self._closed or self._prepared_download is None:
            return
        path = self._prepared_download["mod"].path
        self._prepared_download = None
        self._set_download_busy(False)
        self._dl_btn.setText("⬇ Download & Install")
        self._status.setText(f"Previous prepared files were kept at: {path}\nEdit the fields to start a new download.")

    def _set_download_busy(self, busy):
        self._busy = busy
        for widget in (
            self._url_edit, self._type_combo, self._name_edit, self._author_edit,
            self._game_edit, self._desc_edit, self._source_url_edit,
        ):
            widget.setEnabled(not busy and self._prepared_download is None)
        self._dl_btn.setEnabled(not busy)
        self._new_download_btn.setVisible(self._prepared_download is not None)
        self._new_download_btn.setEnabled(not busy)
        self._close_btn.setText("Continue in Background" if busy else "Close")

    @pyqtSlot(str, str)
    def _on_download_phase(self, request_id, phase):
        if self._closed or not self._busy or request_id != self._request_id:
            return
        text = {
            "resolving": "Resolving download link…",
            "downloading": "Downloading…",
            "installing": "Installing into managed storage…",
        }.get(phase, phase)
        self._status.setText(text + "\nYou can close this dialog; work continues in Downloads while the app is open.")
        self._progress.setRange(0, 0)
        self._progress.show()

    @pyqtSlot(str, object, object)
    def _on_download_progress(self, request_id, received, total):
        if self._closed or not self._busy or request_id != self._request_id:
            return
        if total > 0:
            percent = min(100, max(0, received) * 100 // total)
            self._progress.setRange(0, 100)
            self._progress.setValue(percent)
            text = f"Downloading • {percent}% • {_download_size(received)} / {_download_size(total)}"
        else:
            self._progress.setRange(0, 0)
            text = f"Downloading • {_download_size(received)} received • total unknown"
        self._status.setText(text + "\nYou can close this dialog; work continues in Downloads while the app is open.")

    @pyqtSlot(str, bool, str)
    def _on_download_finished(self, request_id, success, message):
        if self._closed or not self._busy or request_id != self._request_id:
            return
        if success:
            self._prepared_download = None
        self._set_download_busy(False)
        self._dl_btn.setText(
            "Retry Library Save" if self._prepared_download is not None else
            "⬇ Download & Install" if success else "Retry Download"
        )
        if success:
            self._progress.setRange(0, 100)
            self._progress.setValue(100)
        else:
            self._progress.hide()
        self._status.setText(message)


# ---------------------------------------------------------------------------
# PNACH GitHub browser dialog
# ---------------------------------------------------------------------------

#: Maximum number of widescreen-patch rows displayed at once in PnachGitHubDialog.
#: The PCSX2 repo has 500+ patches; rendering them all at once degrades UI
#: performance, so additional matches are revealed in batches.
_MAX_PATCH_DISPLAY = 200


class _PnachBrowserResult(QObject):
    finished = pyqtSignal(str, object, str)
    installed = pyqtSignal()


class _PnachInstallResult(_PnachBrowserResult):
    transferred = pyqtSignal(object, str)

    def __init__(self, request_id, crc, config, db):
        from PyQt6.QtCore import QCoreApplication

        super().__init__(QCoreApplication.instance())
        self._request_id = request_id
        self._crc = crc
        self._config = config
        self._db = db
        self.transferred.connect(self._complete_install)

    @pyqtSlot(object, str)
    def _complete_install(self, payload, error):
        """Persist on the UI thread, even after the initiating dialog is deleted."""
        crc = self._crc
        source_url = "https://github.com/PCSX2/pcsx2_patches"
        name = f"Widescreen Patch ({crc})"
        try:
            if payload:
                warnings = payload["warnings"]
                if self._db is not None:
                    try:
                        self._db.add(payload["mod"])
                        payload["registered"] = True
                        from src.core.mod_manager import ModManager

                        deployed_count, deploy_warnings = ModManager(self._db).deploy_mod(
                            payload["mod"].id, self._config,
                        )
                        payload["deployed"] = not deploy_warnings
                        payload["deployed_count"] = deployed_count
                        warnings.extend(deploy_warnings)
                    except Exception as exc:
                        logger.warning("PNACH registration/deployment warning for %s: %s", crc, exc)
                        warnings.append(
                            "The download is retained in Mod Storage, but registration or "
                            f"deployment needs attention: {exc}"
                        )
                else:
                    warnings.append("The download is retained in Mod Storage, but the database is unavailable.")
            try:
                from src.core.download_history import record_event, STATUS_FAILED, STATUS_SUCCESS
                record_event(
                    self._config, mod_name=name, mod_type="pnach", source_url=source_url,
                    status=(
                        STATUS_SUCCESS
                        if payload and payload.get("registered") and payload.get("deployed")
                        else STATUS_FAILED
                    ),
                    size_bytes=payload["size"] if payload else 0,
                    note="\n".join(payload["warnings"]) if payload else error,
                )
            except Exception as exc:
                if payload:
                    logger.warning("Could not record PNACH download history for %s: %s", crc, exc)
                else:
                    logger.warning("Could not record failed PNACH download history for %s: %s", crc, exc)
                if payload:
                    payload["warnings"].append("Download history could not be saved.")
            if payload and payload.get("registered"):
                self.installed.emit()
        finally:
            ActiveDownloads.finish(self._request_id)
            self.finished.emit(self._request_id, payload, error)
            self.deleteLater()


def _run_pnach_lookup(result, request_id, crc):
    try:
        if crc:
            patches = search_pcsx2_patches_by_crc(crc, timeout=10, strict=True)
        else:
            patches = list_pcsx2_widescreen_patches(timeout=15, strict=True)
        result.finished.emit(request_id, patches, "")
    except Exception as exc:
        logger.warning("PCSX2 patch lookup failed: %s", exc)
        result.finished.emit(request_id, None, str(exc) or type(exc).__name__)
    finally:
        result.deleteLater()


def _run_pnach_install(result, request_id, crc, config):
    """Download into managed storage; the UI-thread completion deploys transactionally."""
    payload = None
    error = ""
    try:
        if not re.fullmatch(r"[0-9A-F]{8}", crc):
            raise DownloadError("A patch CRC must contain exactly 8 hexadecimal digits")
        storage = getattr(config, "mods_storage_path", "")
        if not storage:
            raise DownloadError(
                "Configure a Mod Storage folder before installing official patches."
            )
        with tempfile.TemporaryDirectory(prefix="ps2mm_pnach_") as staging:
            path = download_pcsx2_widescreen_patch(crc, staging, timeout=15)
            if not path:
                raise DownloadError("The patch could not be downloaded. Check your connection and retry.")
            ActiveDownloads.set_installing(request_id)
            from src.core.mod_manager import ModManager

            mod = ModManager.prepare_install(
                source_path=path,
                mod_type=ModType.PNACH,
                dest_base=storage,
                name=f"Widescreen Patch ({crc})",
                author="PCSX2 patch repository",
                source_url="https://github.com/PCSX2/pcsx2_patches",
            )
        payload = {
            "crc": crc,
            "path": mod.path,
            "mod": mod,
            "size": mod.size_bytes,
            "warnings": [],
            "registered": False,
            "deployed": False,
            "deployed_count": 0,
        }
    except Exception as exc:
        error = str(exc) or type(exc).__name__
        logger.warning("PCSX2 patch installation failed for %s: %s", crc, error)
    finally:
        result.transferred.emit(payload, error)


class PnachGitHubDialog(QDialog):
    """
    Browse and download official PCSX2 widescreen PNACH patches directly
    from the PCSX2 GitHub repository.

    Allows users to:
    - Load the full index of available patches from GitHub
    - Search by 8-digit game CRC
    - Add patches to managed storage and deploy them through the manager
    """

    def __init__(
        self, config: AppConfig, db, parent=None, *,
        initial_crcs=(), game_title: str = "",
    ):
        super().__init__(parent)
        self.config = config
        self.db = db
        self._game_title = str(game_title or "").strip()
        initial_crcs = (initial_crcs,) if isinstance(initial_crcs, str) else (initial_crcs or ())
        self._initial_crcs = {
            str(crc).strip().upper()
            for crc in (initial_crcs or ())
            if re.fullmatch(r"[0-9A-Fa-f]{8}", str(crc).strip())
        }
        self._game_filter_active = bool(self._initial_crcs)
        self.setWindowTitle("🔧 Fetch PNACH from PCSX2 GitHub")
        self.setMinimumSize(620, 500)
        self._patches: List[dict] = []
        self._checked_patches = {}
        self._installed_paths = {}
        self._index_loaded = False
        self._closed = False
        self._request_id = ""
        self._operation = ""
        self._request_crc = ""
        self._display_limit = _MAX_PATCH_DISPLAY
        self._filter_timer = QTimer(self)
        self._filter_timer.setSingleShot(True)
        self._filter_timer.setInterval(150)
        self._filter_timer.timeout.connect(self._refresh_list)
        self._build()
        self._refresh_list()
        if self._game_filter_active:
            self._load_index()

    def _build(self):
        layout = QVBoxLayout(self)
        layout.setSpacing(10)
        layout.setContentsMargins(18, 18, 18, 18)

        info = QLabel(
            "<b>Browse PNACH patches from the official PCSX2 patch repository.</b><br>"
            "Files are retrieved from the upstream repository when you select an install action. "
            "No redistribution license is asserted here."
        )
        info.setTextFormat(Qt.TextFormat.RichText)
        info.setWordWrap(True)
        layout.addWidget(info)

        if self._game_title or self._initial_crcs:
            title = self._game_title or "Selected game"
            crcs = ", ".join(sorted(self._initial_crcs)) or "No CRCs available"
            game_context = QLabel(f"Game: {title}\nKnown CRCs: {crcs}")
            game_context.setTextFormat(Qt.TextFormat.PlainText)
            game_context.setWordWrap(True)
            game_context.setStyleSheet(
                "background:#202038; color:#c8c8e8; border-radius:4px; "
                "padding:7px 9px; font-size:11px;"
            )
            layout.addWidget(game_context)

        # CRC search row
        search_row = QHBoxLayout()
        search_row.addWidget(QLabel("Game CRC (8 hex digits):"))
        self._crc_edit = QLineEdit()
        self._crc_edit.setPlaceholderText("e.g. F0A235B4")
        self._crc_edit.setAccessibleName("Filter patches by CRC")
        self._crc_edit.setMaxLength(8)
        self._crc_edit.textChanged.connect(self._filter_list)
        search_row.addWidget(self._crc_edit, 1)
        clear_btn = QPushButton("Clear Search")
        clear_btn.setAutoDefault(False)
        clear_btn.clicked.connect(self._crc_edit.clear)
        search_row.addWidget(clear_btn)

        self._check_btn = QPushButton("🔍 Check CRC")
        self._check_btn.setDefault(True)
        self._check_btn.clicked.connect(self._check_single_crc)
        search_row.addWidget(self._check_btn)
        layout.addLayout(search_row)

        # Index browser
        index_row = QHBoxLayout()
        self._load_btn = QPushButton("📋 Load Full Patch Index")
        self._load_btn.setAutoDefault(False)
        self._load_btn.setObjectName("primary_btn")
        self._load_btn.setToolTip("Fetch the complete list of widescreen patches from PCSX2 GitHub (requires internet)")
        self._load_btn.clicked.connect(self._load_index)
        index_row.addWidget(self._load_btn)

        self._count_lbl = QLabel("")
        self._count_lbl.setStyleSheet("color: #7070a0; font-size: 11px;")
        index_row.addWidget(self._count_lbl)
        index_row.addStretch()
        layout.addLayout(index_row)

        # Patch list
        self._list_widget = QScrollArea()
        self._list_widget.setWidgetResizable(True)
        self._list_widget.setFrameShape(QFrame.Shape.StyledPanel)
        self._list_container = QWidget()
        self._list_layout = QVBoxLayout(self._list_container)
        self._list_layout.setContentsMargins(4, 4, 4, 4)
        self._list_layout.setSpacing(4)
        self._list_layout.addStretch()
        self._list_widget.setWidget(self._list_container)
        layout.addWidget(self._list_widget, 1)
        self._more_btn = QPushButton("Show More Patches")
        self._more_btn.setAutoDefault(False)
        self._more_btn.clicked.connect(self._show_more)
        layout.addWidget(self._more_btn)

        # Progress / status
        self._progress = QProgressBar()
        self._progress.setRange(0, 0)
        self._progress.hide()
        layout.addWidget(self._progress)

        self._status = QLabel("")
        self._status.setTextFormat(Qt.TextFormat.PlainText)
        self._status.setWordWrap(True)
        self._status.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        self._status.setStyleSheet("color: #9090b0; font-size: 12px;")
        layout.addWidget(self._status)

        btns = QHBoxLayout()
        close_btn = QPushButton("Close")
        close_btn.setAutoDefault(False)
        close_btn.clicked.connect(self.reject)
        btns.addStretch()
        btns.addWidget(close_btn)
        layout.addLayout(btns)

    def _load_index(self):
        self._start_request("index")

    def _check_single_crc(self):
        crc = self._crc_edit.text().strip().upper()
        if not re.fullmatch(r"[0-9A-F]{8}", crc):
            self._status.setText("⚠  Please enter a valid 8-digit hex CRC (e.g. F0A235B4)")
            self._crc_edit.setFocus()
            return
        self._start_request("check", crc)

    def _start_request(self, operation, crc=""):
        if self._closed or self._operation:
            return
        self._operation = operation
        self._request_crc = crc
        self._request_id = request_id = uuid.uuid4().hex
        if operation == "install":
            config = deepcopy(self.config)
            result = _PnachInstallResult(request_id, crc, config, self.db)
            parent = self.parent()
            while parent is not None:
                installed_signal = getattr(parent, "mod_installed", None)
                if installed_signal is not None:
                    result.installed.connect(installed_signal)
                    break
                parent = parent.parent()
            source_url = "https://github.com/PCSX2/pcsx2_patches"
            ActiveDownloads.register(request_id, f"Widescreen Patch ({crc})", source_url=source_url)
            target = _run_pnach_install
            args = (result, request_id, crc, config)
            text = f"Installing patch {crc}… You can close this dialog and follow progress in Downloads."
        else:
            result = _PnachBrowserResult()
            target = _run_pnach_lookup
            args = (result, request_id, crc)
            text = f"Checking CRC {crc}…" if crc else "Fetching patch index from PCSX2 GitHub…"
        result.finished.connect(self._on_request_finished)
        self._progress.show()
        self._status.setText(text)
        self._refresh_list()
        try:
            threading.Thread(target=target, args=args, daemon=True).start()
        except RuntimeError as exc:
            ActiveDownloads.finish(request_id)
            result.deleteLater()
            self._on_request_finished(request_id, None, f"Could not start worker: {exc}")

    @pyqtSlot(str, object, str)
    def _on_request_finished(self, request_id, payload, error):
        if self._closed or request_id != self._request_id or not self._operation:
            return
        operation, crc = self._operation, self._request_crc
        self._operation = ""
        self._progress.hide()
        if error:
            text = f"❌  {error}\nPrevious results are kept. Retry with the same action."
        elif operation == "index":
            self._patches = payload
            self._index_loaded = True
            text = f"Loaded {len(payload)} patches. Search by CRC or check a complete CRC online."
        elif operation == "check":
            if payload:
                self._checked_patches[crc] = payload
                text = f"✅  Patch found for {crc}. The full index is unchanged."
            else:
                text = f"No patch found for {crc} (GitHub returned 404). Previous results are kept."
        else:
            if payload.get("registered"):
                deployed = bool(payload.get("deployed"))
                self._installed_paths[crc] = {
                    "path": payload["path"],
                    "deployed": deployed,
                }
                text = (
                    f"✅  Added to Mod Storage and deployed {payload.get('deployed_count', 0)} "
                    "file(s) through the manager."
                    if deployed else
                    f"⚠  Download retained in Mod Storage: {payload['path']}. "
                    "Registration or deployment needs attention."
                )
            else:
                text = (
                    f"⚠  Download retained in Mod Storage: {payload['path']}. "
                    "It was not registered with the manager."
                )
            if payload["warnings"]:
                text += "\n" + "\n".join(payload["warnings"])
        self._status.setText(text)
        self._filter_timer.stop()
        self._refresh_list()

    def _filter_list(self, text: str):
        self._display_limit = _MAX_PATCH_DISPLAY
        self._filter_timer.start()

    @pyqtSlot()
    def _refresh_list(self):
        if self._closed:
            return
        patches = {patch["crc"]: patch for patch in self._patches}
        patches.update(self._checked_patches)
        q = self._crc_edit.text().strip().upper()
        filtered = [
            patches[crc] for crc in sorted(patches)
            if q in crc and (
                bool(q)
                or not self._game_filter_active
                or crc in self._initial_crcs
            )
        ]
        self._count_lbl.setText(
            f"Showing {min(len(filtered), self._display_limit)} of {len(filtered)} matches"
            f" • {len(patches)} known patches"
        )
        self._load_btn.setEnabled(not self._operation)
        self._check_btn.setEnabled(not self._operation)
        self._more_btn.setVisible(len(filtered) > self._display_limit)
        self._populate_list(filtered)

    def _show_more(self):
        self._display_limit += _MAX_PATCH_DISPLAY
        self._refresh_list()

    def _populate_list(self, patches: List[dict]):
        # Remove all existing widgets except the trailing stretch
        while self._list_layout.count() > 1:
            item = self._list_layout.takeAt(0)
            if item.widget():
                item.widget().deleteLater()

        for patch in patches[:self._display_limit]:
            row = self._make_patch_row(patch)
            self._list_layout.insertWidget(self._list_layout.count() - 1, row)

        if not patches:
            text = (
                "Load Full Patch Index, or enter an 8-digit CRC and choose Check CRC."
                if not self._index_loaded and not self._checked_patches else
                "No patches match this CRC filter. Clear Search or check a complete CRC online."
            )
            lbl = QLabel(text)
            lbl.setWordWrap(True)
            lbl.setStyleSheet("color: #606080; font-size: 12px; padding: 8px;")
            self._list_layout.insertWidget(0, lbl)

    def _make_patch_row(self, patch: dict) -> QFrame:
        frame = QFrame()
        frame.setObjectName("card")
        frame.setMaximumHeight(44)
        row = QHBoxLayout(frame)
        row.setContentsMargins(8, 4, 8, 4)
        row.setSpacing(8)

        crc_lbl = QLabel(patch["crc"])
        crc_lbl.setTextFormat(Qt.TextFormat.PlainText)
        crc_lbl.setStyleSheet("font-family: monospace; font-size: 12px; color: #80b0ff;")
        crc_lbl.setFixedWidth(110)
        row.addWidget(crc_lbl)

        file_lbl = QLabel(patch["filename"])
        file_lbl.setTextFormat(Qt.TextFormat.PlainText)
        file_lbl.setStyleSheet("color: #9090b0; font-size: 11px;")
        row.addWidget(file_lbl, 1)

        dl_btn = QPushButton("⬇ Install")
        dl_btn.setAutoDefault(False)
        dl_btn.setFixedWidth(80)
        dl_btn.setObjectName("primary_btn")
        installed = self._installed_paths.get(patch["crc"])
        if installed:
            dl_btn.setText("Installed" if installed["deployed"] else "Needs Attention")
            dl_btn.setEnabled(False)
        else:
            dl_btn.setEnabled(not self._operation)
        dl_btn.clicked.connect(lambda _checked, p=patch: self._install_patch(p, dl_btn))
        row.addWidget(dl_btn)

        return frame

    def _install_patch(self, patch: dict, btn: QPushButton):
        if self._closed or self._operation:
            return
        crc = patch["crc"].strip().upper()
        if not re.fullmatch(r"[0-9A-F]{8}", crc):
            self._status.setText("⚠  The patch CRC must contain exactly 8 hexadecimal digits.")
            return
        pnach_dir = self.config.pnach_path
        if not pnach_dir:
            QMessageBox.warning(
                self, "PNACH Folder Not Configured",
                "Please configure a PNACH folder in Settings before installing patches.",
            )
            return
        self._start_request("install", crc)

    def done(self, result):
        self._closed = True
        self._filter_timer.stop()
        super().done(result)


# ---------------------------------------------------------------------------
# GBAtemp thread scraper dialog
# ---------------------------------------------------------------------------

class GBATempScraperDialog(QDialog):
    """Paste a GBAtemp or PS2-Home post URL to auto-discover author info and download links.

    The dialog:
    1. Detects whether the URL is a GBAtemp page (threads or downloads) or a PS2-Home forum topic
    2. Fetches and parses the page via the appropriate scraper
    3. Shows the detected title, author, game serial, and every download link found
    4. Lets the user one-click-install any of the discovered variants
    """

    def __init__(self, config: AppConfig, db, parent=None):
        super().__init__(parent)
        self.config = config
        self.db = db
        self.setWindowTitle("🔍 Scan GBAtemp / PS2-Home Post")
        self.setMinimumSize(720, 560)
        self._build()

    def _build(self):
        layout = QVBoxLayout(self)
        layout.setSpacing(10)
        layout.setContentsMargins(18, 18, 18, 18)

        intro = QLabel(
            "<b>Paste a GBAtemp or PS2-Home URL</b> to automatically discover the author, "
            "game serial, and all download links (MediaFire, Google Drive, MEGA, etc.).<br>"
            "Supported: GBAtemp threads, GBAtemp Downloads pages, and PS2-Home forum topics."
        )
        intro.setTextFormat(Qt.TextFormat.RichText)
        intro.setWordWrap(True)
        layout.addWidget(intro)

        url_row = QHBoxLayout()
        url_row.addWidget(QLabel("URL:"))
        self._url_edit = QLineEdit()
        self._url_edit.setPlaceholderText(
            "https://gbatemp.net/threads/…  or  https://gbatemp.net/download/…  or  https://www.ps2-home.com/forum/viewtopic.php?…"
        )
        url_row.addWidget(self._url_edit, 1)
        self._scan_btn = QPushButton("🔍 Scan")
        self._scan_btn.setObjectName("primary_btn")
        self._scan_btn.clicked.connect(self._scan)
        url_row.addWidget(self._scan_btn)
        layout.addLayout(url_row)

        # Results area (hidden until a scan completes)
        self._results_frame = QFrame()
        self._results_frame.setObjectName("card")
        self._results_frame.hide()
        self._results_layout = QVBoxLayout(self._results_frame)
        self._results_layout.setContentsMargins(12, 10, 12, 10)
        self._results_layout.setSpacing(8)
        layout.addWidget(self._results_frame)

        self._status = QLabel("")
        self._status.setWordWrap(True)
        self._status.setStyleSheet("color: #9090b0;")
        layout.addWidget(self._status)

        self._progress = QProgressBar()
        self._progress.setRange(0, 0)
        self._progress.hide()
        layout.addWidget(self._progress)

        close_btn = QPushButton("Close")
        close_btn.clicked.connect(self.reject)
        layout.addWidget(close_btn, 0, Qt.AlignmentFlag.AlignRight)

    @staticmethod
    def _classify_url(url: str) -> str:
        """Return 'gbatemp', 'ps2home', or '' for unrecognised URLs.

        Uses ``urllib.parse`` for domain validation to prevent substring-match
        bypasses (e.g. ``evil.com/gbatemp.net``).
        """
        import urllib.parse as _up
        try:
            netloc = _up.urlparse(url).netloc.lower()
        except Exception as exc:
            logger.warning("Could not classify browse URL %s: %s", url, exc)
            return ""
        # Match exact domain or subdomain (e.g. www.gbatemp.net)
        if netloc == "gbatemp.net" or netloc.endswith(".gbatemp.net"):
            return "gbatemp"
        if netloc == "ps2-home.com" or netloc.endswith(".ps2-home.com"):
            return "ps2home"
        return ""

    # ------------------------------------------------------------------
    def _scan(self):
        url = self._url_edit.text().strip()
        if not url:
            self._status.setText("⚠  Please enter a GBAtemp or PS2-Home URL")
            return
        kind = self._classify_url(url)
        if not kind:
            self._status.setText(
                "⚠  URL does not appear to be a GBAtemp or PS2-Home page.\n"
                "Supported: gbatemp.net/threads/…, gbatemp.net/download/…, "
                "ps2-home.com/forum/viewtopic.php?…"
            )
            return

        self._scan_btn.setEnabled(False)
        self._progress.show()
        self._status.setText("Fetching page…")
        # Clear previous results
        while self._results_layout.count():
            item = self._results_layout.takeAt(0)
            if item.widget():
                item.widget().deleteLater()
        self._results_frame.hide()

        def _run():
            if kind == "gbatemp":
                from src.core.downloader import scrape_gbatemp_thread
                data = scrape_gbatemp_thread(url)
            else:
                from src.core.downloader import scrape_ps2home_post
                data = scrape_ps2home_post(url)
            QTimer.singleShot(0, lambda: self._show_results(data, kind))

        threading.Thread(target=_run, daemon=True).start()

    def _show_results(self, data: dict, kind: str):
        self._progress.hide()
        self._scan_btn.setEnabled(True)

        if not data.get("title") and not data.get("download_urls"):
            site = "GBAtemp" if kind == "gbatemp" else "PS2-Home"
            self._status.setText(
                f"❌  Could not parse the {site} post. "
                "Check that the URL is a public page and try again."
            )
            return

        self._status.setText("")
        rl = self._results_layout

        # ── Meta row ────────────────────────────────────────────────────
        title_lbl = QLabel(f"<b>{data.get('title', '(unknown title)')}</b>")
        title_lbl.setTextFormat(Qt.TextFormat.RichText)
        title_lbl.setWordWrap(True)
        rl.addWidget(title_lbl)

        meta_row = QHBoxLayout()
        if data.get("author"):
            author_lbl = QLabel(f"👤 {data['author']}")
            author_lbl.setStyleSheet("color: #8080c0;")
            meta_row.addWidget(author_lbl)
        if data.get("game_serial"):
            serial_lbl = QLabel(f"🎮 {data['game_serial']}")
            serial_lbl.setStyleSheet("color: #80b0ff;")
            meta_row.addWidget(serial_lbl)
        meta_row.addStretch()
        rl.addLayout(meta_row)

        download_urls = data.get("download_urls", [])
        if not download_urls:
            rl.addWidget(QLabel("ℹ  No recognised download links found in this post."))
            self._results_frame.show()
            return

        rl.addWidget(QLabel(f"Found <b>{len(download_urls)}</b> download link(s):"))

        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        scroll.setMaximumHeight(260)
        scroll.setFrameShape(QFrame.Shape.NoFrame)
        links_widget = QWidget()
        links_layout = QVBoxLayout(links_widget)
        links_layout.setSpacing(6)
        links_layout.setContentsMargins(0, 0, 0, 0)
        scroll.setWidget(links_widget)
        rl.addWidget(scroll)

        for dl in download_urls:
            row_frame = QFrame()
            row_frame.setObjectName("card")
            row_layout = QHBoxLayout(row_frame)
            row_layout.setContentsMargins(8, 6, 8, 6)

            host_lbl = QLabel(f"[{dl['host']}]")
            host_lbl.setStyleSheet("color: #6090c0; font-size: 10px; min-width: 80px;")
            row_layout.addWidget(host_lbl)

            label_lbl = QLabel(dl["label"])
            label_lbl.setStyleSheet("color: #c0c0e0; font-size: 11px;")
            label_lbl.setWordWrap(True)
            row_layout.addWidget(label_lbl, 1)

            # Open button (browser)
            open_btn = QPushButton("🌐")
            open_btn.setFixedSize(28, 26)
            open_btn.setToolTip("Open in browser")
            open_btn.setStyleSheet("border: none; background: transparent; font-size: 14px;")
            dl_url = dl["url"]  # capture for lambda
            open_btn.clicked.connect(
                lambda _checked, u=dl_url: open_external_url(
                    u,
                    parent=self,
                    context="download link",
                    title="Download Link Unavailable",
                    failure_message="Could not open this download link. Please copy the URL into your browser.",
                )
            )
            row_layout.addWidget(open_btn)

            # Install button
            install_btn = QPushButton("⬇ Install")
            install_btn.setObjectName("primary_btn")
            install_btn.setFixedWidth(80)
            install_btn.setToolTip("Download and install this mod in PS2 Mod Manager")
            author = data.get("author", "")
            serial = data.get("game_serial", "")
            title = data.get("title", "")
            source = data.get("source_url", "")
            install_btn.clicked.connect(
                lambda _checked, u=dl_url, a=author, s=serial, t=title, src=source:
                    self._install(u, a, s, t, src)
            )
            row_layout.addWidget(install_btn)

            links_layout.addWidget(row_frame)

        links_layout.addStretch()
        self._results_frame.show()

    def _install(self, url: str, author: str, serial: str, title: str, source_url: str):
        """Open the DownloadInstallDialog pre-filled from a scraped link."""
        dlg = DownloadInstallDialog(self.config, self.db, self)
        dlg._url_edit.setText(url)
        dlg._author_edit.setText(author)
        if serial:
            dlg._game_edit.setText(serial)
        if title:
            dlg._name_edit.setText(title)
        dlg._source_url_edit.setText(source_url)
        dlg.exec()


# ---------------------------------------------------------------------------
# Tab content widget
# ---------------------------------------------------------------------------

#: Number of catalogue cards rendered per page.  Rendering the full catalogue
#: (2,500+ entries) at once blocks the UI thread for several seconds on most
#: machines and spawns hundreds of simultaneous network threads for cover art.
#: Limiting the initial render to _PAGE_SIZE cards keeps startup instant while
#: the user can still load more entries on demand.
_PAGE_SIZE = 30
_COVER_DOWNLOAD_STATE_KEY = "cover_download_dialog"


_CATALOGUE_COLUMNS = (
    ("name", "Name"),
    ("game", "Game"),
    ("serial", "Serial"),
    ("creator", "Creator"),
    ("type", "Type"),
    ("source", "Source"),
    ("version", "Version"),
    ("status", "Status"),
)


class _CatalogueTableModel(QAbstractTableModel):
    def __init__(self, parent=None):
        super().__init__(parent)
        self._entries = []
        self._columns = [key for key, _label in _CATALOGUE_COLUMNS]
        self._sort_column = 0
        self._sort_order = Qt.SortOrder.AscendingOrder
        self._status_provider = None

    def rowCount(self, _parent=None):
        return len(self._entries)

    def columnCount(self, _parent=None):
        return len(self._columns)

    def headerData(self, section, orientation, role=None):
        if role != Qt.ItemDataRole.DisplayRole:
            return None
        if orientation == Qt.Orientation.Horizontal and 0 <= section < len(self._columns):
            return dict(_CATALOGUE_COLUMNS).get(self._columns[section], "")
        if orientation == Qt.Orientation.Vertical:
            return str(section + 1)
        return None

    def data(self, index, role=None):
        if not index.isValid() or not (0 <= index.row() < len(self._entries)):
            return None
        entry = self._entries[index.row()]
        if role == Qt.ItemDataRole.UserRole:
            return entry
        if role not in (Qt.ItemDataRole.DisplayRole, Qt.ItemDataRole.ToolTipRole):
            return None
        key = self._columns[index.column()]
        if key == "serial":
            return ", ".join(
                _display_catalogue_serial(value)
                for value in sorted(catalogue_entry_serials(entry))
            )
        if key == "creator":
            return entry.get("author", "") or "Unknown"
        if key == "type":
            return _TYPE_LABELS.get(entry.get("type"), "")
        if key == "version":
            return entry.get("version", "") or "—"
        if key == "status":
            return self._status_provider(entry) if self._status_provider else "Unknown"
        return str(entry.get(key, "") or "")

    def set_entries(self, entries):
        self.beginResetModel()
        self._entries = list(entries)
        self._sort_entries()
        self.endResetModel()

    def set_columns(self, columns):
        valid = [key for key, _label in _CATALOGUE_COLUMNS]
        selected = [key for key in columns if key in valid]
        if not selected:
            selected = ["name"]
        if selected == self._columns:
            return
        self.beginResetModel()
        self._columns = selected
        self.endResetModel()

    def set_status_provider(self, provider):
        self._status_provider = provider
        if self._entries and self._columns:
            self.dataChanged.emit(
                self.index(0, 0), self.index(len(self._entries) - 1, len(self._columns) - 1),
                [Qt.ItemDataRole.DisplayRole],
            )

    def entry_at(self, row):
        return self._entries[row] if 0 <= row < len(self._entries) else None

    def sort(self, column, order=None):
        if not (0 <= column < len(self._columns)):
            return
        if order is None:
            order = Qt.SortOrder.AscendingOrder
        self.layoutAboutToBeChanged.emit()
        self._sort_column = column
        self._sort_order = order
        self._sort_entries()
        self.layoutChanged.emit()

    def _sort_entries(self):
        if not self._entries or not self._columns:
            return
        key = self._columns[min(self._sort_column, len(self._columns) - 1)]
        reverse = self._sort_order == Qt.SortOrder.DescendingOrder
        if key == "status":
            value = lambda entry: (
                self._status_provider(entry) if self._status_provider else "Unknown"
            ).casefold()
        elif key == "serial":
            value = lambda entry: ", ".join(
                _display_catalogue_serial(serial)
                for serial in sorted(catalogue_entry_serials(entry))
            ).casefold()
        elif key == "creator":
            value = lambda entry: str(entry.get("author", "")).casefold()
        elif key == "type":
            value = lambda entry: str(_TYPE_LABELS.get(entry.get("type"), "")).casefold()
        else:
            value = lambda entry: str(entry.get(key, "")).casefold()
        self._entries.sort(key=value, reverse=reverse)


class _CatalogueTabContent(QWidget):
    favorite_toggled = pyqtSignal(str, bool)
    copy_url = pyqtSignal(str)
    install_direct = pyqtSignal(dict)   # emitted when a card's Install button is clicked
    result_count_changed = pyqtSignal(int, int)  # (visible, total)
    clear_filters_requested = pyqtSignal()
    reload_requested = pyqtSignal()
    selected_entry = pyqtSignal(object)

    def __init__(self, entries: list, config: AppConfig, parent=None):
        super().__init__(parent)
        self._all_entries = entries
        self.config = config
        self._current_query = ""
        self._current_source = ""
        self._current_author = ""
        self._current_sort = "featured"
        self._show_favs_only = False
        self._show_nsfw = False
        self._show_paid = False
        self._show_account_required = False
        self._show_incomplete = True
        self._in_app_only = False
        self._owned_only = False
        self._owned_serials: set[str] = set()
        self._last_filter_key = None
        self._compact = bool(ui_state_bucket(config, "browse_panel").get("compact_cards", False))
        browse_state = ui_state_bucket(config, "browse_panel")
        try:
            self._card_size = max(200, min(420, int(browse_state.get("card_size", 300))))
        except (TypeError, ValueError):
            self._card_size = 300
        self._view_mode = browse_state.get("view_mode", "gallery")
        self._table_columns = browse_state.get(
            "table_columns", [key for key, _label in _CATALOGUE_COLUMNS]
        )
        self._cards = []
        self._empty_widget = None

        # Pagination state – updated by _populate / _append_cards
        self._all_filtered: list = []   # current filter-result set
        self._shown_count: int = 0      # how many cards are currently in the grid
        self._load_more_btn = None      # QPushButton or None
        self._current_columns = 3
        self._serial_db = None

        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        self._scroll = QScrollArea()
        self._scroll.setWidgetResizable(True)
        self._scroll.setFrameShape(QFrame.Shape.NoFrame)
        self._cards_container = QWidget()
        self._cards_layout = QGridLayout(self._cards_container)
        self._cards_layout.setContentsMargins(4, 8, 4, 8)
        self._cards_layout.setSpacing(8 if self._compact else 14)
        self._scroll.setWidget(self._cards_container)
        self._view_stack = QStackedWidget()
        self._view_stack.addWidget(self._scroll)
        self._table = QTableView()
        self._table.setObjectName("catalogue_table")
        self._table.setAlternatingRowColors(True)
        self._table.setSelectionBehavior(QTableView.SelectionBehavior.SelectRows)
        self._table.setSelectionMode(QTableView.SelectionMode.SingleSelection)
        self._table.setSortingEnabled(True)
        self._table_model = _CatalogueTableModel(self._table)
        self._table_model.set_columns(self._table_columns)
        self._table.setModel(self._table_model)
        header = self._table.horizontalHeader()
        header.setSectionResizeMode(QHeaderView.ResizeMode.Interactive)
        header.setStretchLastSection(True)
        self._table.selectionModel().currentRowChanged.connect(self._table_row_selected)
        self._view_stack.addWidget(self._table)
        self._view_stack.setCurrentIndex(1 if self._view_mode == "table" else 0)
        layout.addWidget(self._view_stack, 1)
        self._table_model.sort(0, Qt.SortOrder.AscendingOrder)
        # Cards are created only when this tab becomes active.

    def set_view_mode(self, mode):
        self._view_mode = "table" if mode == "table" else "gallery"
        self._view_stack.setCurrentIndex(1 if self._view_mode == "table" else 0)
        self._apply_responsive_table_columns()

    def set_card_size(self, size):
        self._card_size = max(200, min(420, int(size)))
        for card in self._cards:
            card.set_card_size(self._card_size)
        self._reflow_cards()

    def set_table_columns(self, columns):
        self._table_columns = list(columns)
        self._apply_responsive_table_columns()

    def _apply_responsive_table_columns(self):
        configured = list(self._table_columns)
        width = self._table.viewport().width()
        if width < 700:
            priority = ("name", "game", "serial", "status")
        elif width < 940:
            priority = ("name", "game", "serial", "creator", "status")
        else:
            priority = configured
        columns = [key for key in configured if key in priority]
        self._table_model.set_columns(columns or configured[:4])
        header = self._table.horizontalHeader()
        header.setSectionResizeMode(
            QHeaderView.ResizeMode.Stretch
            if width < 700 else QHeaderView.ResizeMode.Interactive
        )

    def set_status_provider(self, provider):
        self._table_model.set_status_provider(provider)

    def refresh_entry_states(self):
        self._table_model.set_status_provider(self._table_model._status_provider)

    def _table_row_selected(self, current, _previous):
        self.selected_entry.emit(self._table_model.entry_at(current.row()) if current.isValid() else None)

    def apply_filters(self, query: str = "", source: str = "",
                      author: str = "", favs_only: bool = False,
                      show_nsfw: bool = False,
                      show_paid: bool = False,
                      show_account_required: bool = False,
                      show_incomplete: bool = True,
                      in_app_only: bool = False,
                      sort_mode: str = "featured",
                      owned_serials=(),
                      owned_only: bool = False):
        normalized_owned = frozenset(
            normalize_catalogue_serial(serial)
            for serial in owned_serials
            if normalize_catalogue_serial(serial)
        )
        filter_key = (
            query, source, author, favs_only, show_nsfw, show_paid,
            show_account_required, show_incomplete, in_app_only, sort_mode,
            normalized_owned, owned_only,
            tuple(getattr(self.config, "favorite_authors", [])),
        )
        if filter_key == self._last_filter_key:
            self.result_count_changed.emit(len(self._all_filtered), len(self._all_entries))
            return
        self._current_query = query
        self._current_source = source
        self._current_author = author
        self._current_sort = sort_mode
        self._show_favs_only = favs_only
        self._show_nsfw = show_nsfw
        self._show_paid = show_paid
        self._show_account_required = show_account_required
        self._show_incomplete = show_incomplete
        self._in_app_only = in_app_only
        self._owned_serials = set(normalized_owned)
        self._owned_only = bool(owned_only)

        q = query.strip()
        fav_authors = getattr(self.config, "favorite_authors", [])
        favorite_entries = set(
            ui_state_bucket(self.config, "browse_panel").get("catalogue_favorites", [])
        )

        # Resolve alias-aware game title matching via the serial database.
        # This lets users search "DMC3", "GoW", "GTA III" etc. and find entries
        # whose catalogue "game" field uses the full canonical title.
        _sdb = self._serial_db
        if q and _sdb is None:
            try:
                from src.core.serial_validator import SerialDatabase
                _sdb = SerialDatabase()
                self._serial_db = _sdb
            except Exception as exc:
                logger.warning("Could not load serial database for alias-aware browse filters: %s", exc)
                self._serial_db = False
                _sdb = None

        if q and _sdb not in (None, False):
            _sdb = _BrowseSerialLookupCache(_sdb)

        filtered = []
        for e in self._all_entries:
            # NSFW filter — hide adult-content entries unless the user enables them
            if e.get("nsfw", False) and not show_nsfw:
                continue
            # Paid filter — hide paid content unless the user opts in
            if not _entry_is_free(e) and not show_paid:
                continue
            # Account-required filter
            if _entry_requires_account(e) and not show_account_required:
                continue
            # Incomplete/partial filter
            if not _entry_is_complete(e) and not show_incomplete:
                continue
            # In-app download filter — hide entries that require a browser or external tool
            if in_app_only and not _entry_is_in_app_downloadable(e):
                continue
            if owned_only and normalized_owned and not catalogue_entry_serials(e).intersection(normalized_owned):
                continue
            if q and not _entry_matches_query(e, q, _sdb):
                continue
            if source and e.get("source", "") != source:
                continue
            if author and e.get("author", "") != author:
                continue
            if favs_only and (
                e.get("author", "") not in fav_authors
                and _catalogue_identity(e) not in favorite_entries
            ):
                continue
            filtered.append(e)

        filtered = _sort_catalogue_entries(filtered, sort_mode)
        self._populate(filtered)
        self._last_filter_key = filter_key

    def set_entries(self, entries: list) -> None:
        """Replace the backing catalogue entries for this tab."""
        self._all_entries = entries
        self._last_filter_key = None

    def set_compact(self, compact: bool) -> None:
        self._compact = compact
        self._cards_layout.setSpacing(8 if compact else 14)
        for card in self._cards:
            card.set_compact(compact)

    def _populate(self, entries: list, shown_count: Optional[int] = None):
        # Clear every widget currently in the grid (cards, spacers, load-more btn)
        while self._cards_layout.count():
            item = self._cards_layout.takeAt(0)
            if item.widget():
                item.widget().deleteLater()

        self._all_filtered = entries
        table_model = getattr(self, "_table_model", None)
        if table_model is not None:
            table_model.set_entries(entries)
        self._shown_count = 0
        self._load_more_btn = None
        self._cards = []
        self._empty_widget = None

        initial_count = _PAGE_SIZE if shown_count is None else shown_count
        if not entries:
            self._empty_widget = QWidget()
            empty_layout = QVBoxLayout(self._empty_widget)
            empty_lbl = QLabel(
                _catalogue_empty_state_message(
                    self._current_query,
                    self._current_source,
                    self._current_author,
                    self._show_favs_only,
                    self._show_nsfw,
                    self._show_paid,
                    self._show_account_required,
                    self._show_incomplete,
                    self._in_app_only,
                    has_entries=bool(self._all_entries),
                    owned_only=getattr(self, "_owned_only", False),
                )
            )
            empty_lbl.setWordWrap(True)
            empty_lbl.setAlignment(Qt.AlignmentFlag.AlignCenter)
            empty_lbl.setStyleSheet(
                "color: #7080a0; font-size: 13px; padding: 30px 20px;"
            )
            empty_layout.addWidget(empty_lbl)
            actions = QHBoxLayout()
            actions.addStretch()
            if self._all_entries:
                clear_btn = QPushButton("✖ Clear Filters")
                clear_btn.setObjectName("primary_btn")
                clear_btn.clicked.connect(lambda: self.clear_filters_requested.emit())
                actions.addWidget(clear_btn)
            reload_btn = QPushButton("🔄 Reload catalogue")
            reload_btn.clicked.connect(lambda: self.reload_requested.emit())
            actions.addWidget(reload_btn)
            actions.addStretch()
            empty_layout.addLayout(actions)
            self._reflow_cards()
            self.result_count_changed.emit(0, len(self._all_entries))
            return
        self._append_cards(initial_count)

        # Emit filter-match count (total entries that pass the filter, not how
        # many cards are rendered — the result-count label reflects the filter).
        self.result_count_changed.emit(len(entries), len(self._all_entries))

    def _append_cards(self, count: int):
        """Render up to *count* more cards starting from self._shown_count."""
        entries = self._all_filtered
        start = self._shown_count
        end = min(start + count, len(entries))
        for i in range(start, end):
            entry = entries[i]
            card = CatalogueCard(entry, self.config)
            card.open_url.connect(self._open_url)
            card.copy_url.connect(self.copy_url.emit)
            card.download_cover.connect(self._download_cover)
            card.favorite_toggled.connect(self.favorite_toggled)
            card.install_direct.connect(self.install_direct.emit)
            card.selected.connect(self.selected_entry.emit)
            card.set_card_size(self._card_size)
            self._cards.append(card)

        self._shown_count = end
        self._reflow_cards()

    def _reflow_cards(self):
        """Move existing cards to their new grid positions without rebuilding them."""
        while self._cards_layout.count():
            widget = self._cards_layout.takeAt(0).widget()
            if widget is not None and widget not in self._cards and widget is not self._empty_widget:
                widget.deleteLater()
        self._load_more_btn = None
        cols = calculate_catalogue_columns(
            self._scroll.viewport().width(), getattr(self, "_card_size", 274),
        )
        self._current_columns = cols
        if self._empty_widget is not None:
            self._cards_layout.addWidget(self._empty_widget, 0, 0, 1, cols)
            return
        for i, card in enumerate(self._cards):
            self._cards_layout.addWidget(card, i // cols, i % cols)

        n_remaining = len(self._all_filtered) - self._shown_count
        if n_remaining > 0:
            # Place "Load More" button spanning all columns in the next row
            load_row = (self._shown_count + cols - 1) // cols
            btn = QPushButton(f"⬇  Load more  ({n_remaining} remaining)")
            btn.setObjectName("primary_btn")
            btn.clicked.connect(self._load_more)
            self._load_more_btn = btn
            self._cards_layout.addWidget(btn, load_row, 0, 1, cols)
        else:
            # Last page — fill any incomplete row with invisible spacers so
            # cards in the last row don't stretch to fill the full width.
            remainder = self._shown_count % cols
            if remainder and self._cards:
                for j in range(cols - remainder):
                    spacer = QWidget()
                    spacer.setSizePolicy(
                        QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Preferred
                    )
                    self._cards_layout.addWidget(
                        spacer, self._shown_count // cols, remainder + j
                    )

    def resizeEvent(self, event):
        super().resizeEvent(event)
        QTimer.singleShot(0, self._reflow_responsive_views)

    def _reflow_responsive_views(self):
        self._reflow_cards()
        self._apply_responsive_table_columns()

    def _load_more(self):
        """Append the next page of catalogue cards."""
        self._append_cards(_PAGE_SIZE)

    def _open_url(self, url: str):
        return open_external_url(
            url,
            parent=self,
            context="browse link",
            title="Browse Link Unavailable",
            failure_message="Could not open the selected link. Please copy the URL into your browser.",
        )

    def _download_cover(self, entry: dict):
        download_action = entry.get("download_action", "")
        if download_action == "cover_by_url":
            # The entry's url IS the direct image URL — download it right away
            self._download_cover_by_url(entry)
        else:
            # cover_by_id or generic: open the CoverDownloadDialog
            initial_serial = entry.get("game_serial", "")
            dlg = CoverDownloadDialog(self.config, self, initial_serial=initial_serial)
            dlg.exec()

    def _download_cover_by_url(self, entry: dict):
        """Download a cover image directly from entry['url'] (cover_by_url action)."""
        _download_cover_by_url_async(entry, self.config, self)


# ---------------------------------------------------------------------------
# Browse panel
# ---------------------------------------------------------------------------

class BrowsePanel(BasePanel):
    """Panel for discovering and downloading mods from public sources."""

    mod_installed = pyqtSignal()   # emitted after a successful browse-triggered install
    catalogue_download_requested = pyqtSignal(object)
    view_download_requested = pyqtSignal(str)
    view_mod_requested = pyqtSignal(str)

    def __init__(self, config: AppConfig, parent=None):
        super().__init__(
            "🌐  Discover",
            "Discover community mods and resources",
            parent=parent,
        )
        self.config = config
        self._db = None
        self._download_queue = None
        self._queue_loaded = False
        self._owned_game_serials: set[str] = set()
        self._selected_entry = None
        self._selected_mod_id = ""
        self._selected_queue_id = ""
        self._build()

    def set_db(self, db):
        self._db = db
        self._apply_filters()

    def set_download_queue(self, queue):
        self._download_queue = queue
        self._queue_loaded = queue is not None
        self._refresh_catalogue_status()

    def _refresh_catalogue_status(self):
        for tab in getattr(self, "_tab_contents", ()):
            tab.refresh_entry_states()
        if self._selected_entry is not None:
            self._show_entry_details(self._selected_entry)

    def _entry_state(self, entry):
        if self._db is None:
            return "Unknown status", None, None
        identity = _catalogue_identity(entry)
        installed = [
            mod for mod in self._db.all()
            if getattr(mod, "catalogue_id", "") == identity
        ]
        if len(installed) > 1:
            return "Installed · duplicate provenance", installed[0], None
        if installed:
            mod = installed[0]
            catalogue_version = _comparable_version(entry.get("version", ""))
            installed_version = _comparable_version(getattr(mod, "version", ""))
            if (
                catalogue_version is not None
                and installed_version is not None
                and catalogue_version > installed_version
            ):
                return "Update available", mod, None
            return ("Enabled" if mod.enabled else "Installed · disabled"), mod, None
        if not self._queue_loaded:
            return "Unknown status", None, None
        matches = [
            item for item in self._download_queue.entries()
            if item.get("install_metadata", {}).get("catalogue_id") == identity
        ]
        priority = {
            "downloading": 0, "queued": 1, "paused": 2, "failed": 3,
            "completed": 4, "cancelled": 5,
        }
        matches.sort(key=lambda item: priority.get(item.get("status"), 6))
        if not matches:
            return "Available", None, None
        item = matches[0]
        if item.get("install_state") == "installing":
            label = "Installing"
        elif item.get("install_state") == "awaiting_review":
            label = "Awaiting installation review"
        elif item.get("install_state") == "installed":
            label = "Installed"
        elif item.get("status") == "completed":
            label = "Downloaded"
        elif item.get("status") == "downloading":
            label = "Downloading"
        elif item.get("status") in ("queued", "paused"):
            label = "Queued"
        elif item.get("status") == "failed":
            label = "Failed download"
        else:
            label = "Unknown status"
        return label, None, item

    def _build_details_inspector(self):
        inspector = QFrame()
        inspector.setObjectName("browse_details_inspector")
        inspector.setMinimumWidth(230)
        inspector.setMaximumWidth(520)
        layout = QVBoxLayout(inspector)
        layout.setContentsMargins(12, 12, 12, 12)
        layout.setSpacing(8)
        self._details_title = QLabel("Select a catalogue entry")
        self._details_title.setWordWrap(True)
        self._details_title.setStyleSheet("font-size: 16px; font-weight: bold;")
        layout.addWidget(self._details_title)
        self._details_status = QLabel("Browse entries to inspect their details.")
        self._details_status.setWordWrap(True)
        layout.addWidget(self._details_status)
        self._details_game = QLabel()
        self._details_game.setWordWrap(True)
        layout.addWidget(self._details_game)
        self._details_creator = QLabel()
        self._details_creator.setWordWrap(True)
        layout.addWidget(self._details_creator)
        self._details_version = QLabel()
        layout.addWidget(self._details_version)
        self._details_description = QLabel()
        self._details_description.setWordWrap(True)
        self._details_description.setTextInteractionFlags(
            Qt.TextInteractionFlag.TextSelectableByMouse
        )
        layout.addWidget(self._details_description, 1)
        self._details_context = QLabel()
        self._details_context.setWordWrap(True)
        layout.addWidget(self._details_context)
        self._details_tags = QLabel()
        self._details_tags.setWordWrap(True)
        layout.addWidget(self._details_tags)
        actions = QHBoxLayout()
        self._details_favorite = QPushButton("☆ Favorite")
        self._details_favorite.clicked.connect(self._toggle_catalogue_favorite)
        actions.addWidget(self._details_favorite)
        self._details_source = QPushButton("Open source")
        self._details_source.clicked.connect(self._open_selected_source)
        actions.addWidget(self._details_source)
        layout.addLayout(actions)
        self._details_action = QPushButton("Download")
        self._details_action.setObjectName("primary_btn")
        self._details_action.clicked.connect(self._activate_selected_catalogue_item)
        layout.addWidget(self._details_action)
        self._details_existing = QPushButton("View related download")
        self._details_existing.clicked.connect(self._open_selected_download)
        self._details_existing.hide()
        layout.addWidget(self._details_existing)
        self._details_mod = QPushButton("View installed mod")
        self._details_mod.clicked.connect(self._open_selected_mod)
        self._details_mod.hide()
        layout.addWidget(self._details_mod)
        layout.addStretch(1)
        return inspector

    def _show_entry_details(self, entry):
        self._selected_entry = entry
        if entry is None:
            self._details_title.setText("Select a catalogue entry")
            self._details_status.setText("Browse entries to inspect their details.")
            self._details_game.clear()
            self._details_creator.clear()
            self._details_version.clear()
            self._details_description.clear()
            self._details_context.clear()
            self._details_tags.clear()
            self._details_mod.hide()
            self._details_existing.hide()
            self._details_action.setText("Download")
            return
        title = entry.get("name", "Untitled")
        self._details_title.setText(title)
        status, mod, queued = self._entry_state(entry)
        self._details_status.setText(f"Status: {status}")
        serials = [
            _display_catalogue_serial(serial)
            for serial in sorted(catalogue_entry_serials(entry))
        ]
        serials_text = ", ".join(serials) if serials else "Game serial not specified"
        game = entry.get("game", "") or "Unknown game"
        regions = entry.get("regions", [])
        region_text = ", ".join(regions) if isinstance(regions, list) else str(regions or "")
        self._details_game.setText(
            f"Game: {game}\nSupported serials: {serials_text}"
            + (f"\nRegions: {region_text}" if region_text else "")
        )
        creator = entry.get("author", "") or "Unknown creator"
        self._details_creator.setText(f"Creator: {creator}")
        self._details_version.setText(
            f"Version: {entry.get('version') or 'Not provided'}  ·  "
            f"Category: {entry.get('category') or _TYPE_LABELS.get(entry.get('type'), 'Mod')}"
        )
        self._details_description.setText(entry.get("description", "") or "No description provided.")
        self._details_context.setText(entry.get("context", "") or "")
        tags = entry.get("tags", [])
        self._details_tags.setText("Tags: " + (", ".join(tags) if tags else "None"))
        favorite_ids = set(
            ui_state_bucket(self.config, "browse_panel").get("catalogue_favorites", [])
        )
        favorite = _catalogue_identity(entry) in favorite_ids
        self._details_favorite.setText("★ Favorited" if favorite else "☆ Favorite")
        self._details_mod_id = getattr(mod, "id", "")
        self._selected_mod_id = self._details_mod_id
        self._selected_queue_id = queued.get("id", "") if queued else ""
        self._details_mod.setVisible(bool(mod))
        self._details_existing.setVisible(bool(queued))
        if mod and status == "Update available":
            self._details_action.setText("Download update")
            self._details_action.setEnabled(True)
        elif mod:
            self._details_action.setText("View installed mod")
            self._details_action.setEnabled(True)
        elif queued and queued.get("status") == "completed":
            self._details_action.setText("Install completed download")
            self._details_action.setEnabled(True)
        elif queued:
            self._details_action.setText("Retry download" if queued.get("status") == "failed" else "View download")
            self._details_action.setEnabled(True)
        else:
            self._details_action.setText("Download")
            self._details_action.setEnabled(True)

    def _toggle_catalogue_favorite(self):
        if self._selected_entry is None:
            return
        state = ui_state_bucket(self.config, "browse_panel")
        favorites = set(state.get("catalogue_favorites", []))
        key = _catalogue_identity(self._selected_entry)
        if key in favorites:
            favorites.remove(key)
        else:
            favorites.add(key)
        state["catalogue_favorites"] = sorted(favorites)
        _save_browse_config(self.config, "updating catalogue favorites")
        self._show_entry_details(self._selected_entry)
        self._apply_filters()

    def _open_selected_source(self):
        if self._selected_entry:
            self._open_url(self._selected_entry.get("url", ""))

    def _activate_selected_catalogue_item(self):
        status, _mod, _queued = self._entry_state(self._selected_entry) if self._selected_entry else ("", None, None)
        if self._selected_mod_id and status != "Update available":
            self.view_mod_requested.emit(self._selected_mod_id)
        elif self._selected_queue_id:
            self.view_download_requested.emit(self._selected_queue_id)
        elif self._selected_entry:
            self._install_catalogue_entry(self._selected_entry)

    def _open_selected_download(self):
        if self._selected_queue_id:
            self.view_download_requested.emit(self._selected_queue_id)

    def _open_selected_mod(self):
        if self._selected_mod_id:
            self.view_mod_requested.emit(self._selected_mod_id)

    def _browse_state(self) -> tuple[str, str, str, bool, str, int]:
        tabs = getattr(self, "_tabs", None)
        tab_count = tabs.count() if tabs and hasattr(tabs, "count") else 0
        tab_index = tabs.currentIndex() if tabs and hasattr(tabs, "currentIndex") else 0
        if tab_count > 0:
            tab_index = max(0, min(tab_index, tab_count - 1))
        else:
            tab_index = 0
        return (
            getattr(self._search, "text", lambda: "")(),
            getattr(self._source_filter, "currentData", lambda: "")() or "",
            getattr(self._author_filter, "currentData", lambda: "")() or "",
            bool(getattr(self._favs_check, "isChecked", lambda: False)()),
            getattr(self._sort_filter, "currentData", lambda: "featured")() or "featured",
            tab_index,
        )

    def _restore_browse_state(self) -> None:
        state_changed = False
        query = getattr(self.config, "browse_query", "")
        if query is None:
            query = ""
        elif not isinstance(query, str):
            logger.warning(
                "Saved browse search query %r is invalid; using text form",
                query,
            )
            query = str(query)
            state_changed = True

        source = getattr(self.config, "browse_source_filter", "")
        if source is None:
            source = ""
        elif not isinstance(source, str):
            logger.warning(
                "Saved browse source filter %r is invalid; using text form",
                source,
            )
            source = str(source)
            state_changed = True

        author = getattr(self.config, "browse_author_filter", "")
        if author is None:
            author = ""
        elif not isinstance(author, str):
            logger.warning(
                "Saved browse author filter %r is invalid; using text form",
                author,
            )
            author = str(author)
            state_changed = True

        raw_sort_mode = getattr(self.config, "browse_sort_mode", "featured")
        sort_mode = _normalise_sort_mode(raw_sort_mode)
        if not isinstance(raw_sort_mode, str):
            logger.warning(
                "Saved browse sort mode %r is invalid; using featured order",
                raw_sort_mode,
            )
            state_changed = True
        elif raw_sort_mode and raw_sort_mode.strip() != sort_mode:
            logger.warning(
                "Saved browse sort mode %r is no longer available; using %r",
                raw_sort_mode,
                sort_mode,
            )
            state_changed = True
        favs_only = bool(getattr(self.config, "browse_favorites_only", False))
        try:
            selected_tab = int(getattr(self.config, "browse_selected_tab", 0) or 0)
        except (TypeError, ValueError):
            logger.warning(
                "Saved browse tab index %r is invalid; using the first tab",
                getattr(self.config, "browse_selected_tab", 0),
            )
            selected_tab = 0
            state_changed = True

        self._search.setText(query)

        source_index = self._source_filter.findData(source) if source else -1
        if source_index >= 0:
            self._source_filter.setCurrentIndex(source_index)
        elif source:
            logger.warning(
                "Saved browse source filter %r is no longer available; using All Sources",
                source,
            )
            source = ""
            state_changed = True

        author_index = self._author_filter.findData(author) if author else -1
        if author_index >= 0:
            self._author_filter.setCurrentIndex(author_index)
        elif author:
            logger.warning(
                "Saved browse author filter %r is no longer available; using All Authors",
                author,
            )
            author = ""
            state_changed = True

        sort_index = self._sort_filter.findData(sort_mode) if sort_mode else -1
        if sort_index >= 0:
            self._sort_filter.setCurrentIndex(sort_index)
        elif sort_mode:
            logger.warning(
                "Saved browse sort mode %r is no longer available; using featured order",
                sort_mode,
            )
            sort_mode = "featured"
            state_changed = True

        self._favs_check.setChecked(favs_only)
        browse_state = ui_state_bucket(self.config, "browse_panel")
        self._in_app_check.setChecked(bool(browse_state.get("in_app_only", False)))
        owned_check = self.__dict__.get("_owned_only_check")
        if owned_check is not None:
            owned_check.setChecked(bool(browse_state.get("owned_only", False)))

        if getattr(self, "_tabs", None) is not None:
            tab_count = self._tabs.count() if hasattr(self._tabs, "count") else 0
            if tab_count > 0:
                clamped = max(0, min(selected_tab, tab_count - 1))
                if clamped != selected_tab:
                    logger.warning(
                        "Saved browse tab index %s is out of range for %s tabs; using %s",
                        selected_tab,
                        tab_count,
                        clamped,
                    )
                    selected_tab = clamped
                    state_changed = True
                self._tabs.setCurrentIndex(clamped)

        if state_changed:
            self._save_browse_state("sanitizing browse state")

    def _save_browse_state(self, context: str) -> None:
        query, source, author, favs_only, sort_mode, tab_index = self._browse_state()
        browse_state = ui_state_bucket(self.config, "browse_panel")
        self.config.browse_query = query
        self.config.browse_source_filter = source
        self.config.browse_author_filter = author
        self.config.browse_favorites_only = favs_only
        self.config.browse_sort_mode = _normalise_sort_mode(sort_mode)
        self.config.browse_selected_tab = tab_index
        browse_state["in_app_only"] = self._in_app_check.isChecked()
        owned_check = self.__dict__.get("_owned_only_check")
        browse_state["owned_only"] = bool(
            getattr(owned_check, "isChecked", lambda: browse_state.get("owned_only", False))()
        )
        _save_browse_config(self.config, context)

    def _build(self):
        content = self._content_layout

        # ── Row 1: Search bar + primary actions ─────────────────────────
        toolbar = QHBoxLayout()
        toolbar.setSpacing(8)

        self._search = QLineEdit()
        self._search.setPlaceholderText("🔍  Search by name, game, author, tag…")
        self._search.setObjectName("search_bar")
        toolbar.addWidget(self._search, 1)

        dl_btn = QPushButton("⬇ Download from URL")
        dl_btn.setObjectName("primary_btn")
        dl_btn.setToolTip(
            "Paste a direct download link (ZIP, 7z, PNACH, Google Drive…) "
            "to download and install a mod"
        )
        dl_btn.clicked.connect(self._open_download_dialog)
        toolbar.addWidget(dl_btn)

        cover_art_btn = QPushButton("🖼 Cover Art")
        cover_art_btn.setToolTip(
            "Download PS2 cover art from GameTDB.\n"
            "Search by game name to find the serial automatically,\n"
            "or type a SCUS/SLUS serial directly."
        )
        cover_art_btn.clicked.connect(self._open_cover_art_dialog)
        toolbar.addWidget(cover_art_btn)

        reload_btn = QPushButton("🔄 Reload")
        reload_btn.setToolTip("Clear all filters and reload the catalogue")
        reload_btn.clicked.connect(self._reload_catalogue)
        toolbar.addWidget(reload_btn)

        content.addLayout(toolbar)

        # ── Row 2: Utility tools (secondary actions) ────────────────────
        tools_row = QHBoxLayout()
        tools_row.setSpacing(6)

        create_card_btn = QPushButton("✏ New Custom Card")
        create_card_btn.setToolTip(
            "Create a catalogue card for a mod not in the built-in catalogue.\n"
            "Cards are saved to your personal user_catalogue/ folder."
        )
        create_card_btn.clicked.connect(self._open_custom_card_dialog)
        tools_row.addWidget(create_card_btn)

        backup_btn = QPushButton("💾 Backup / Restore")
        backup_btn.setToolTip(
            "Create, browse and restore ZIP backups of your PCSX2 managed content:\n"
            "• PNACH cheat files\n"
            "• Cover art images\n"
            "• Texture packs"
        )
        backup_btn.clicked.connect(self._open_backup_manager)
        tools_row.addWidget(backup_btn)

        tools_row.addStretch()
        self._compact_check = QCheckBox("Compact cards")
        self._compact_check.setChecked(
            bool(ui_state_bucket(self.config, "browse_panel").get("compact_cards", False))
        )
        self._compact_check.setToolTip(
            "Show more entries with tighter spacing and fewer detail rows.\n"
            "Hover over a title for its description, context, and tags."
        )
        self._compact_check.toggled.connect(self._on_compact_toggled)
        tools_row.addWidget(self._compact_check)
        tools_row.addWidget(QLabel("View:"))
        self._view_mode_combo = QComboBox()
        self._view_mode_combo.addItem("Gallery", "gallery")
        self._view_mode_combo.addItem("Table", "table")
        current_mode = ui_state_bucket(self.config, "browse_panel").get("view_mode", "gallery")
        mode_index = self._view_mode_combo.findData(current_mode)
        self._view_mode_combo.setCurrentIndex(max(0, mode_index))
        self._view_mode_combo.currentIndexChanged.connect(self._on_view_mode_changed)
        tools_row.addWidget(self._view_mode_combo)
        tools_row.addWidget(QLabel("Card size:"))
        self._card_size_slider = QSlider(Qt.Orientation.Horizontal)
        self._card_size_slider.setRange(220, 380)
        self._card_size_slider.setFixedWidth(100)
        try:
            saved_card_size = max(
                220, min(380, int(ui_state_bucket(self.config, "browse_panel").get("card_size", 300)))
            )
        except (TypeError, ValueError):
            saved_card_size = 300
        self._card_size_slider.setValue(saved_card_size)
        self._card_size_slider.valueChanged.connect(self._on_card_size_changed)
        tools_row.addWidget(self._card_size_slider)
        self._card_size_save_timer = QTimer(self)
        self._card_size_save_timer.setSingleShot(True)
        self._card_size_save_timer.setInterval(350)
        self._card_size_save_timer.timeout.connect(self._persist_card_size)
        self._columns_button = QToolButton()
        self._columns_button.setText("Columns ▾")
        self._columns_button.setPopupMode(QToolButton.ToolButtonPopupMode.InstantPopup)
        columns_menu = QMenu(self._columns_button)
        self._table_column_actions = {}
        saved_columns = ui_state_bucket(self.config, "browse_panel").get(
            "table_columns", [key for key, _label in _CATALOGUE_COLUMNS]
        )
        for key, label in _CATALOGUE_COLUMNS:
            action = QAction(label, columns_menu)
            action.setCheckable(True)
            action.setChecked(key in saved_columns)
            action.setData(key)
            action.toggled.connect(self._on_table_column_toggled)
            columns_menu.addAction(action)
            self._table_column_actions[key] = action
        self._columns_button.setMenu(columns_menu)
        tools_row.addWidget(self._columns_button)
        self._inspector_toggle = QCheckBox("Details")
        self._inspector_toggle.setChecked(
            bool(ui_state_bucket(self.config, "browse_panel").get("show_inspector", True))
        )
        self._inspector_toggle.toggled.connect(self._on_inspector_toggled)
        tools_row.addWidget(self._inspector_toggle)
        content.addLayout(tools_row)

        # ── Filter row ───────────────────────────────────────────────────
        filter_row = QGridLayout()
        filter_row.setHorizontalSpacing(10)
        filter_row.setVerticalSpacing(4)

        def _filter_cell(label, control):
            cell = QWidget()
            row = QHBoxLayout(cell)
            row.setContentsMargins(0, 0, 0, 0)
            row.setSpacing(6)
            row.addWidget(QLabel(label))
            row.addWidget(control, 1)
            return cell

        # Source filter
        self._source_filter = QComboBox()
        self._source_filter.setMinimumWidth(90)
        self._source_filter.addItem("All Sources", "")
        for src in ALL_SOURCES:
            self._source_filter.addItem(src, src)
        filter_row.addWidget(_filter_cell("🌐 Source:", self._source_filter), 0, 0)

        # Author filter — only shows named (non-hub) authors with a real profile
        self._author_filter = QComboBox()
        self._author_filter.setMinimumWidth(90)
        self._author_filter.addItem("All Authors", "")
        named_authors = _browse_authors(CATALOGUE)
        for a in named_authors:
            fav = a in getattr(self.config, "favorite_authors", [])
            self._author_filter.addItem(("❤ " if fav else "") + a, a)
        filter_row.addWidget(_filter_cell("👤 Author:", self._author_filter), 0, 1)

        self._sort_filter = QComboBox()
        self._sort_filter.setMinimumWidth(100)
        for label, value in _SORT_OPTIONS:
            self._sort_filter.addItem(label, value)
        filter_row.addWidget(_filter_cell("⇅ Sort:", self._sort_filter), 0, 2)

        # Favorites only checkbox
        self._favs_check = QCheckBox("❤ Favorites Only")
        self._favs_check.setStyleSheet("color: #c08090; font-size: 12px;")
        filter_row.addWidget(self._favs_check, 1, 0)

        self._owned_only_check = QCheckBox("Owned games")
        self._owned_only_check.setToolTip(
            "Show entries only for game serials found in the configured disc library scan."
        )
        filter_row.addWidget(self._owned_only_check, 1, 1)

        # NSFW toggle — hidden by default; LoversLab results etc. are NSFW-adjacent
        self._nsfw_check = QCheckBox("🔞 Show NSFW")
        self._nsfw_check.setChecked(getattr(self.config, "show_nsfw", False))
        self._nsfw_check.setStyleSheet("color: #c06060; font-size: 12px;")
        self._nsfw_check.setToolTip(
            "LoversLab and similar sources may contain adult content.\n"
            "Enable this to show those results in the browser."
        )
        filter_row.addWidget(self._nsfw_check, 1, 2)
        content.addLayout(filter_row)

        # ── Content-type filter row ───────────────────────────────────────
        type_filter_row = QGridLayout()
        type_filter_row.setHorizontalSpacing(10)
        type_filter_row.setVerticalSpacing(4)

        # Paid content toggle
        self._paid_check = QCheckBox("💰 Show Paid")
        self._paid_check.setChecked(getattr(self.config, "show_paid", False))
        self._paid_check.setStyleSheet("color: #e0a040; font-size: 12px;")
        self._paid_check.setToolTip(
            "By default only free content is shown.\n"
            "Enable this to also see paid / subscription-only texture packs and mods."
        )
        type_filter_row.addWidget(self._paid_check, 0, 0)

        # Account-required toggle
        self._acct_check = QCheckBox("🔐 Show Account-Required")
        self._acct_check.setChecked(getattr(self.config, "show_account_required", False))
        self._acct_check.setStyleSheet("color: #60a8e0; font-size: 12px;")
        self._acct_check.setToolTip(
            "Some sources (GBAtemp, LoversLab, Patreon, PCSX2 Forums, Discord) \n"
            "require a free or paid account to download files.\n"
            "Uncheck to hide those entries and only show account-free sources."
        )
        type_filter_row.addWidget(self._acct_check, 0, 1)

        # Incomplete / partial packs toggle
        self._incomplete_check = QCheckBox("🔧 Show Incomplete/Partial")
        self._incomplete_check.setChecked(getattr(self.config, "show_incomplete", True))
        self._incomplete_check.setStyleSheet("color: #d08040; font-size: 12px;")
        self._incomplete_check.setToolTip(
            "Show work-in-progress (WIP) or partial-coverage texture packs.\n"
            "Partial packs only replace textures for specific characters, areas,\n"
            "or body types rather than covering the whole game.\n"
            "Uncheck to show only complete, whole-game texture packs."
        )
        type_filter_row.addWidget(self._incomplete_check, 0, 2)

        # In-app download toggle
        self._in_app_check = QCheckBox("📥 In-App Downloads Only")
        self._in_app_check.setChecked(
            bool(ui_state_bucket(self.config, "browse_panel").get("in_app_only", False))
        )
        self._in_app_check.setStyleSheet("color: #50d090; font-size: 12px;")
        self._in_app_check.setToolTip(
            "Show only entries that can be downloaded and installed directly\n"
            "within PS2 Mod Manager — no browser or external tool required.\n"
            "\n"
            "Includes: cover art (GameTDB / direct URL) and mods with a\n"
            "pre-configured MediaFire or Google Drive download link.\n"
            "\n"
            "When unchecked, all entries (including manual downloads) are shown."
        )
        type_filter_row.addWidget(self._in_app_check, 1, 0)

        # Clear Filters button — resets all filters to defaults
        clear_btn = QPushButton("✖ Clear Filters")
        clear_btn.setToolTip("Reset all search and filter controls to their defaults")
        clear_btn.setFixedWidth(110)
        clear_btn.clicked.connect(self._clear_filters)
        type_filter_row.addWidget(clear_btn, 1, 2, alignment=Qt.AlignmentFlag.AlignRight)

        content.addLayout(type_filter_row)

        # ── Result count label ────────────────────────────────────────────
        self._result_count_lbl = QLabel("")
        self._result_count_lbl.setStyleSheet("color: #5060a0; font-size: 11px;")
        self._result_count_lbl.setAlignment(Qt.AlignmentFlag.AlignRight)
        content.addWidget(self._result_count_lbl)

        note = QLabel(
            "ℹ  Community-maintained public resources. "
            "PS2 Mod Manager does not host or distribute any copyrighted content."
        )
        note.setStyleSheet(
            "background: #0f1830; color: #7070a0; font-size: 12px;"
            "border-radius: 6px; padding: 8px 12px;"
        )
        note.setWordWrap(True)
        content.addWidget(note)

        # ── Tabs ─────────────────────────────────────────────────────────
        self._tabs = QTabWidget()
        self._tabs.setDocumentMode(True)

        tab_defs = [
            ("All", None),
            ("🎨 Textures", ModType.TEXTURE_PACK),
            ("🔧 PNACH", ModType.PNACH),
            ("🖼️ Covers", ModType.COVER_ART),
            ("💾 Saves", ModType.SAVE_FILE),
            ("⚡ Cheats", ModType.CHEAT),
        ]

        self._tab_contents: List[_CatalogueTabContent] = []
        self._tab_mod_types: List[Optional[ModType]] = []
        for label, mod_type in tab_defs:
            entries = (
                CATALOGUE if mod_type is None
                else [e for e in CATALOGUE if e["type"] == mod_type]
            )
            tab = _CatalogueTabContent(entries, self.config)
            tab.favorite_toggled.connect(self._on_favorite_toggled)
            tab.copy_url.connect(self._copy_url)
            tab.install_direct.connect(self._install_catalogue_entry)
            tab.selected_entry.connect(self._show_entry_details)
            tab.set_status_provider(self._entry_status_text)
            tab.result_count_changed.connect(self._on_result_count_changed)
            tab.clear_filters_requested.connect(self._clear_filters)
            tab.reload_requested.connect(self._reload_catalogue)
            self._tab_contents.append(tab)
            self._tab_mod_types.append(mod_type)
            self._tabs.addTab(tab, label)

        self._workspace_splitter = QSplitter(Qt.Orientation.Horizontal)
        self._workspace_splitter.setObjectName("browse_workspace_splitter")
        self._workspace_splitter.addWidget(self._tabs)
        self._details_inspector = self._build_details_inspector()
        self._workspace_splitter.addWidget(self._details_inspector)
        self._workspace_splitter.setStretchFactor(0, 1)
        self._workspace_splitter.setCollapsible(0, False)
        self._workspace_splitter.setCollapsible(1, True)
        sizes = ui_state_bucket(self.config, "browse_panel").get("splitter_sizes")
        if isinstance(sizes, (list, tuple)) and len(sizes) == 2:
            try:
                self._workspace_splitter.setSizes([max(1, int(value)) for value in sizes])
            except (TypeError, ValueError):
                self._workspace_splitter.setSizes([760, 320])
        else:
            self._workspace_splitter.setSizes([760, 320])
        self._workspace_splitter.splitterMoved.connect(self._save_inspector_splitter)
        self._inspector_save_timer = QTimer(self)
        self._inspector_save_timer.setSingleShot(True)
        self._inspector_save_timer.setInterval(350)
        self._inspector_save_timer.timeout.connect(self._persist_inspector_splitter)
        self._details_inspector.setVisible(self._inspector_toggle.isChecked())
        content.addWidget(self._workspace_splitter, 1)

        self._restore_browse_state()

        self._search_timer = QTimer(self)
        self._search_timer.setSingleShot(True)
        self._search_timer.setInterval(200)
        self._search_timer.timeout.connect(self._on_search_timeout)
        self._search.textChanged.connect(self._on_search_changed)
        self._search.editingFinished.connect(self._on_search_timeout)
        self._source_filter.currentIndexChanged.connect(self._on_source_filter_changed)
        self._author_filter.currentIndexChanged.connect(self._on_author_filter_changed)
        self._sort_filter.currentIndexChanged.connect(self._on_sort_changed)
        self._favs_check.stateChanged.connect(self._on_favs_only_toggled)
        self._nsfw_check.stateChanged.connect(self._on_nsfw_toggled)
        self._paid_check.stateChanged.connect(self._on_paid_toggled)
        self._acct_check.stateChanged.connect(self._on_acct_toggled)
        self._incomplete_check.stateChanged.connect(self._on_incomplete_toggled)
        self._in_app_check.stateChanged.connect(self._on_in_app_toggled)
        self._owned_only_check.stateChanged.connect(self._on_owned_only_toggled)
        self._tabs.currentChanged.connect(self._on_tab_changed)

        self._apply_filters()

    def _filter_args(self):
        query = self._search.text()
        source = self._source_filter.currentData() or ""
        author = self._author_filter.currentData() or ""
        sort_mode = self._sort_filter.currentData() or "featured"
        favs_only = self._favs_check.isChecked()
        show_nsfw = self._nsfw_check.isChecked()
        show_paid = self._paid_check.isChecked()
        show_account_required = self._acct_check.isChecked()
        show_incomplete = self._incomplete_check.isChecked()
        in_app_only = self._in_app_check.isChecked()
        return (
            query, source, author, favs_only, show_nsfw,
            show_paid, show_account_required, show_incomplete,
            in_app_only, sort_mode,
            self._owned_game_serials,
            bool(self.__dict__.get("_owned_only_check")
                 and self._owned_only_check.isChecked()),
        )

    def _active_tab_index(self) -> int:
        tabs = getattr(self, "_tabs", None)
        if tabs is None or not hasattr(tabs, "currentIndex"):
            return -1
        try:
            return tabs.currentIndex()
        except Exception as exc:
            logger.warning("Could not read active browse tab index: %s", exc)
            return -1

    def _refresh_active_tab(self):
        args = self._filter_args()
        index = self._active_tab_index()
        if 0 <= index < len(self._tab_contents):
            self._tab_contents[index].apply_filters(*args)

    def _entry_status_text(self, entry):
        return self._entry_state(entry)[0]

    def _on_view_mode_changed(self, *_):
        mode = self._view_mode_combo.currentData() or "gallery"
        ui_state_bucket(self.config, "browse_panel")["view_mode"] = mode
        _save_browse_config(self.config, "changing catalogue view")
        for tab in self._tab_contents:
            tab.set_view_mode(mode)

    def _on_card_size_changed(self, size):
        ui_state_bucket(self.config, "browse_panel")["card_size"] = int(size)
        for tab in self._tab_contents:
            tab.set_card_size(size)
        self._card_size_save_timer.start()

    def _persist_card_size(self):
        _save_browse_config(self.config, "changing catalogue card size")

    def _on_table_column_toggled(self, *_):
        columns = [
            key for key, _label in _CATALOGUE_COLUMNS
            if self._table_column_actions[key].isChecked()
        ]
        if not columns:
            # Keep at least one visible column without silently removing the last choice.
            action = self.sender()
            if action is not None:
                action.blockSignals(True)
                action.setChecked(True)
                action.blockSignals(False)
            return
        ui_state_bucket(self.config, "browse_panel")["table_columns"] = columns
        _save_browse_config(self.config, "configuring catalogue table columns")
        for tab in self._tab_contents:
            tab.set_table_columns(columns)

    def _on_inspector_toggled(self, visible):
        self._details_inspector.setVisible(bool(visible))
        ui_state_bucket(self.config, "browse_panel")["show_inspector"] = bool(visible)
        _save_browse_config(self.config, "showing or hiding catalogue details")

    def _save_inspector_splitter(self, *_):
        ui_state_bucket(self.config, "browse_panel")["splitter_sizes"] = (
            self._workspace_splitter.sizes()
        )
        self._inspector_save_timer.start()

    def _persist_inspector_splitter(self):
        _save_browse_config(self.config, "resizing catalogue details inspector")

    def _apply_filters(self):
        self._search_timer.stop()
        self._refresh_active_tab()

    def _on_search_changed(self, _text: str):
        self._search_timer.start()

    def _on_search_timeout(self):
        self._save_browse_state("updating search filter")
        self._apply_filters()

    def _on_compact_toggled(self, compact: bool):
        ui_state_bucket(self.config, "browse_panel")["compact_cards"] = compact
        _save_browse_config(self.config, "updating browse card density")
        for tab in self._tab_contents:
            tab.set_compact(compact)

    def _on_source_filter_changed(self, _index: int):
        self._save_browse_state("updating source filter")
        self._apply_filters()

    def _on_author_filter_changed(self, _index: int):
        self._save_browse_state("updating author filter")
        self._apply_filters()

    def _on_sort_changed(self, _index: int):
        self._save_browse_state("updating sort order")
        self._apply_filters()

    def _on_favs_only_toggled(self, _state: int):
        self._save_browse_state("updating favorites filter")
        self._apply_filters()

    def _on_nsfw_toggled(self, state: int):
        """Persist the NSFW preference and re-apply filters."""
        show_nsfw = bool(state)
        self.config.show_nsfw = show_nsfw
        self._save_browse_state("updating NSFW preference")
        self._apply_filters()

    def _on_paid_toggled(self, state: int):
        """Persist the show-paid preference and re-apply filters."""
        self.config.show_paid = bool(state)
        self._save_browse_state("updating paid-content preference")
        self._apply_filters()

    def _on_acct_toggled(self, state: int):
        """Persist the show-account-required preference and re-apply filters."""
        self.config.show_account_required = bool(state)
        self._save_browse_state("updating account-required preference")
        self._apply_filters()

    def _on_incomplete_toggled(self, state: int):
        """Persist the show-incomplete preference and re-apply filters."""
        self.config.show_incomplete = bool(state)
        self._save_browse_state("updating incomplete-content preference")
        self._apply_filters()

    def _on_in_app_toggled(self, state: int):
        """Persist the in-app-only preference and re-apply filters."""
        self._save_browse_state("updating in-app-only preference")
        self._apply_filters()

    def _on_owned_only_toggled(self, _state: int):
        self._save_browse_state("updating owned-games filter")
        self._apply_filters()

    def set_owned_game_serials(self, serials) -> None:
        """Update the set of serials found in the user's scanned disc library."""
        self._owned_game_serials = {
            normalized
            for serial in serials
            if (normalized := normalize_catalogue_serial(serial))
        }
        self._apply_filters()

    def _on_result_count_changed(self, visible: int, total: int):
        """Update the result count label when the active tab's filter changes."""
        if self._owned_only_check.isChecked() and not self._owned_game_serials:
            self._result_count_lbl.setText(
                f"Showing {visible} of {total} entries • Visit My Library to load scanned games"
            )
            return
        if visible == total:
            self._result_count_lbl.setText(f"Showing all {total} entries")
        else:
            self._result_count_lbl.setText(f"Showing {visible} of {total} entries")

    def _on_tab_changed(self, index: int):
        """Sync the result count label when the user switches tabs."""
        if 0 <= index < len(self._tab_contents):
            self._save_browse_state("switching browse tabs")
            self._apply_filters()

    def _clear_filters(self):
        """Reset all search and filter controls to their default state."""
        owned_check = self.__dict__.get("_owned_only_check")
        # Block signals while resetting to avoid multiple filter refreshes
        widgets = [
            self._search,
            self._source_filter,
            self._author_filter,
            self._sort_filter,
            self._favs_check,
            self._nsfw_check,
            self._paid_check,
            self._acct_check,
            self._incomplete_check,
            self._in_app_check,
        ]
        if owned_check is not None:
            widgets.append(owned_check)
        for widget in widgets:
            widget.blockSignals(True)

        self._search.clear()
        self._source_filter.setCurrentIndex(0)
        self._author_filter.setCurrentIndex(0)
        self._sort_filter.setCurrentIndex(0)
        self._favs_check.setChecked(False)
        self._nsfw_check.setChecked(getattr(self.config, "show_nsfw", False))
        self._paid_check.setChecked(False)
        self.config.show_paid = False
        self._acct_check.setChecked(False)
        self.config.show_account_required = False
        self._incomplete_check.setChecked(True)
        self.config.show_incomplete = True
        self._in_app_check.setChecked(False)
        if owned_check is not None:
            owned_check.setChecked(False)
        ui_state_bucket(self.config, "browse_panel")["in_app_only"] = False
        ui_state_bucket(self.config, "browse_panel")["owned_only"] = False

        for widget in widgets:
            widget.blockSignals(False)

        self._save_browse_state("clearing browse filters")
        self._apply_filters()

    def _on_favorite_toggled(self, author: str, is_fav: bool):
        """Rebuild author dropdown when favorites change."""
        current = self._author_filter.currentData() or ""
        self._refresh_author_filter(CATALOGUE, current)
        self._refresh_active_tab()

    def _refresh_source_filter(self, sources: List[str], selected: str = "") -> None:
        """Rebuild the source filter dropdown from the supplied source list."""
        self._source_filter.blockSignals(True)
        self._source_filter.clear()
        self._source_filter.addItem("All Sources", "")
        for src in sources:
            self._source_filter.addItem(src, src)
        if selected:
            idx = self._source_filter.findData(selected)
            if idx >= 0:
                self._source_filter.setCurrentIndex(idx)
        self._source_filter.blockSignals(False)

    def _refresh_author_filter(self, entries: List[dict], selected: str = "") -> None:
        """Rebuild the author filter dropdown from the supplied entries."""
        self._author_filter.blockSignals(True)
        self._author_filter.clear()
        self._author_filter.addItem("All Authors", "")
        named_authors = _browse_authors(entries)
        for a in named_authors:
            fav = a in getattr(self.config, "favorite_authors", [])
            self._author_filter.addItem(("❤ " if fav else "") + a, a)
        if selected:
            idx = self._author_filter.findData(selected)
            if idx >= 0:
                self._author_filter.setCurrentIndex(idx)
        self._author_filter.blockSignals(False)

    def _refresh_catalogue_data(self, entries: List[dict]) -> None:
        """Replace the in-memory catalogue data and refresh all browse tabs."""
        selected_source = self._source_filter.currentData() or ""
        selected_author = self._author_filter.currentData() or ""

        CATALOGUE[:] = list(entries)
        ALL_SOURCES[:] = sorted({e["source"] for e in CATALOGUE})

        self._refresh_source_filter(ALL_SOURCES, selected_source)
        self._refresh_author_filter(CATALOGUE, selected_author)

        for tab, mod_type in zip(self._tab_contents, self._tab_mod_types):
            tab_entries = CATALOGUE if mod_type is None else [e for e in CATALOGUE if e["type"] == mod_type]
            tab.set_entries(tab_entries)

        self._apply_filters()

    def _open_download_dialog(self):
        dlg = DownloadInstallDialog(self.config, self._db, self)
        dlg.exec()

    def _install_catalogue_entry(self, entry: dict):
        """Open the appropriate download dialog pre-filled from a catalogue entry."""
        download_action = entry.get("download_action", "")
        direct_url = entry.get("direct_download_url", "")
        source_url = entry.get("url", "")

        if direct_url and not download_action:
            self.catalogue_download_requested.emit(dict(entry))
            return

        # MEGA entries: show MEGA instructions
        if download_action == "manual_mega":
            if direct_url and ("mega.nz" in direct_url or "mega.co.nz" in direct_url):
                # We have the MEGA link — open dialog so user sees it
                dlg = DownloadInstallDialog(self.config, self._db, self)
                dlg._url_edit.setText(direct_url)
                self._prefill_dialog(dlg, entry)
                dlg._status.setText(
                    "📥  This file is hosted on MEGA.\n"
                    "Copy the MEGA link from the URL field above, open MEGA in your browser\n"
                    "or desktop client, download the file, then use ➕ Import in the\n"
                    "Texture Packs panel to install it."
                )
                dlg.exec()
            else:
                # No direct MEGA link — send user to the source page
                msg = (
                    "This mod is hosted on MEGA.  The source page lists the download links.\n\n"
                    f"Source: {source_url}\n\n"
                    "Download the file from MEGA (using the MEGA app or browser),\n"
                    "then use ➕ Import in the Texture Packs panel to install it."
                )
                QMessageBox.information(self, "MEGA Download Required", msg)
            return

        # cover_by_id / cover_by_url: these are handled by _download_cover via the card button;
        # if this method is somehow called for them, open CoverDownloadDialog
        if download_action in ("cover_by_id", "cover_by_url"):
            from src.core.config_manager import THUMBNAILS_DIR
            if download_action == "cover_by_url" and source_url:
                self._install_cover_by_url(entry)
            else:
                initial_serial = entry.get("game_serial", "")
                dlg = CoverDownloadDialog(self.config, self, initial_serial=initial_serial)
                dlg.exec()
            return

        # manual / download_save: user must browse to the source page themselves
        if download_action in ("manual", "download_save"):
            msg = (
                "This content must be downloaded manually from the source page.\n\n"
                f"Source: {source_url}\n\n"
                "After downloading, use ➕ Import in the relevant mod panel to install it."
            )
            QMessageBox.information(self, "Manual Download Required", msg)
            return

        # Default: open the DownloadInstallDialog (URL paste / direct download)
        dlg = DownloadInstallDialog(self.config, self._db, self)
        dlg._url_edit.setText(direct_url)
        self._prefill_dialog(dlg, entry)
        if not direct_url:
            hint = (
                "ℹ  No automatic download link is available for this entry.\n"
                "Please visit the source page to get the direct download URL,\n"
                "then paste it into the URL field above."
            )
            if source_url:
                hint += f"\n\nSource page: {source_url}"
            dlg._status.setText(hint)
        dlg.exec()

    def _prefill_dialog(self, dlg, entry: dict):
        """Prefill a DownloadInstallDialog with metadata from a catalogue entry."""
        dlg._catalogue_id = _catalogue_identity(entry)
        dlg._catalogue_version = str(entry.get("version", "") or "")
        dlg._name_edit.setText(entry.get("name", ""))
        dlg._author_edit.setText(entry.get("author", ""))
        dlg._game_edit.setText(entry.get("game", ""))
        dlg._desc_edit.setText(entry.get("description", "")[:200])
        dlg._source_url_edit.setText(entry.get("url", ""))
        mod_type = entry.get("type")
        if mod_type is not None:
            for i in range(dlg._type_combo.count()):
                if dlg._type_combo.itemData(i) == mod_type:
                    dlg._type_combo.setCurrentIndex(i)
                    break

    def _install_cover_by_url(self, entry: dict):
        """Download cover art directly from entry['url'] (cover_by_url entries)."""
        _download_cover_by_url_async(entry, self.config, self)


    def _open_pnach_github_dialog(self):
        dlg = PnachGitHubDialog(self.config, self._db, self)
        dlg.exec()

    def _open_gbatemp_scraper(self):
        dlg = GBATempScraperDialog(self.config, self._db, self)
        dlg.exec()

    def _open_cover_art_dialog(self):
        """Open the Cover Art download dialog from the toolbar."""
        dlg = CoverDownloadDialog(self.config, self)
        dlg.exec()

    def _open_installed_scanner(self):
        """Open the Installed Content Scanner dialog."""
        from src.ui.widgets import InstalledScannerDialog
        dlg = InstalledScannerDialog(self.config, self)
        dlg.exec()

    def _open_custom_card_dialog(self):
        """Open the Custom Card creator dialog."""
        from src.ui.widgets import CustomCardDialog
        dlg = CustomCardDialog(self)
        dlg.exec()

    def _open_conflict_resolver(self):
        """Open the Conflict Resolver dialog."""
        from src.ui.widgets import ConflictResolverDialog
        dlg = ConflictResolverDialog(self.config, self)
        dlg.exec()

    def _open_backup_manager(self):
        """Open the Backup Manager dialog."""
        from src.ui.widgets import BackupManagerDialog
        dlg = BackupManagerDialog(self.config, self)
        dlg.exec()

    def _open_download_history(self):
        """Open the Download History dialog."""
        from src.ui.widgets import DownloadHistoryDialog
        dlg = DownloadHistoryDialog(self.config, self)
        dlg.exec()

    def _open_mod_notes(self):
        """Open the Mod Notes dialog."""
        from src.ui.widgets import ModNotesDialog
        dlg = ModNotesDialog(self.config, self)
        dlg.exec()

    def _open_url(self, url: str):
        return open_external_url(
            url,
            parent=self,
            context="browse link",
            title="Browse Link Unavailable",
            failure_message="Could not open the selected link. Please copy the URL into your browser.",
        )

    def _copy_url(self, url: str):
        url = (url or "").strip()
        if not url:
            self.emit_status("No link is available to copy for this entry.")
            return False
        try:
            from PyQt6.QtWidgets import QApplication

            clipboard = QApplication.clipboard()
            if clipboard is None:
                raise RuntimeError("clipboard unavailable")
            clipboard.setText(url)
        except Exception as exc:
            logger.warning("Could not copy browse link %s: %s", url, exc)
            self.emit_status("Could not copy the selected link.")
            return False
        self.emit_status("Copied the selected link to the clipboard.")
        return True

    def _reload_catalogue(self):
        """Reload catalogue from disk, refresh filters and cards.

        Because the catalogue now lives in JSON files (``data/catalogue/``),
        calling this picks up any entries that were added since the app started
        without needing a full restart.
        """
        import importlib
        import src.core.catalogue_loader as _cl

        try:
            # Reload the module from disk so freshly-added JSON entries are picked up
            # even if Python has already cached the old catalogue in memory.
            importlib.reload(_cl)
        except Exception as exc:
            logger.warning("Could not reload catalogue from disk: %s", exc)
            self.emit_status(f"Could not reload catalogue: {exc}")
            return

        new_entries = list(_cl.CATALOGUE)
        self._refresh_catalogue_data(new_entries)
        self.emit_status(f"Catalogue reloaded — {len(new_entries)} entries")

    def refresh(self):
        self._apply_filters()

    def filter_by_serial(self, serial: str):
        """Pre-fill the search bar with *serial* and apply filters.

        Called from the Library panel's "Browse Catalogue" button to jump
        directly to catalogue entries for a specific game.
        """
        if hasattr(self, "_search") and serial:
            self._search.setText(serial)
            self._on_search_timeout()
