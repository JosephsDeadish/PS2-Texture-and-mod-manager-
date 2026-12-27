"""Data models for PS2 Mod Manager."""

from dataclasses import dataclass, field, fields as _dataclass_fields
from enum import Enum
from typing import Optional
import json
import time


class ModType(Enum):
    TEXTURE_PACK = "texture_pack"
    PNACH = "pnach"
    COVER_ART = "cover_art"
    SAVE_FILE = "save_file"
    CHEAT = "cheat"


class ModStatus(Enum):
    ENABLED = "enabled"
    DISABLED = "disabled"
    CONFLICT = "conflict"


@dataclass
class ModInfo:
    """Represents a single mod/content item."""
    id: str
    name: str
    mod_type: ModType
    path: str
    enabled: bool = True
    version: str = "1.0.0"
    author: str = "Unknown"
    description: str = ""
    game_id: str = ""
    thumbnail_url: str = ""
    thumbnail_path: str = ""
    source_url: str = ""
    priority: int = 0
    files: list = field(default_factory=list)
    tags: list = field(default_factory=list)
    mutually_exclusive_with: list = field(default_factory=list)
    category: str = ""
    favorite: bool = False
    size_bytes: int = 0
    installed: bool = True
    has_update: bool = False
    installed_at: float = field(default_factory=time.time)  # Unix timestamp
    discovered: bool = False
    deployed_files: dict = field(default_factory=dict)
    pending_disable: bool = field(default=False, repr=False)
    download_queue_id: str = ""
    catalogue_id: str = ""

    def to_dict(self) -> dict:
        return {
            "id": self.id,
            "name": self.name,
            "mod_type": self.mod_type.value,
            "path": self.path,
            "enabled": self.enabled or self.pending_disable,
            "version": self.version,
            "author": self.author,
            "description": self.description,
            "game_id": self.game_id,
            "thumbnail_url": self.thumbnail_url,
            "thumbnail_path": self.thumbnail_path,
            "source_url": self.source_url,
            "download_queue_id": self.download_queue_id,
            "catalogue_id": self.catalogue_id,
            "priority": self.priority,
            "files": self.files,
            "tags": self.tags,
            "mutually_exclusive_with": self.mutually_exclusive_with,
            "category": self.category,
            "favorite": self.favorite,
            "size_bytes": self.size_bytes,
            "installed": self.installed,
            "has_update": self.has_update,
            "installed_at": self.installed_at,
            "discovered": self.discovered,
            "deployed_files": self.deployed_files,
        }

    @classmethod
    def from_dict(cls, data: dict) -> "ModInfo":
        data = dict(data)
        data["mod_type"] = ModType(data["mod_type"])
        # Ignore unknown keys so that a mods.json written by a newer version of
        # the app (which may contain extra fields) can be loaded by an older
        # version without crashing.  Without this filter, cls(**data) raises
        # TypeError for unexpected keyword arguments, which is caught in
        # ModDatabase._load() and silently wipes the entire mod database.
        known = {f.name for f in _dataclass_fields(cls)}
        filtered = {k: v for k, v in data.items() if k in known}
        relationships = filtered.get("mutually_exclusive_with", [])
        if not isinstance(relationships, list):
            relationships = []
        filtered["mutually_exclusive_with"] = list(dict.fromkeys(
            item.strip()[:256]
            for item in relationships
            if isinstance(item, str) and item.strip()
        ))
        return cls(**filtered)

    def to_json(self) -> str:
        return json.dumps(self.to_dict(), indent=2)


@dataclass
class ConflictInfo:
    """Represents a conflict between two mods."""
    mod_a_id: str
    mod_b_id: str
    conflicting_files: list = field(default_factory=list)
    resolution: Optional[str] = None

    def to_dict(self) -> dict:
        return {
            "mod_a_id": self.mod_a_id,
            "mod_b_id": self.mod_b_id,
            "conflicting_files": self.conflicting_files,
            "resolution": self.resolution,
        }


@dataclass
class AppConfig:
    """Application configuration."""
    pcsx2_path: str = ""
    pcsx2_discovery_cache: dict = field(default_factory=dict)
    textures_path: str = ""
    pnach_path: str = ""
    cover_art_path: str = ""
    memcards_path: str = ""
    cheats_path: str = ""
    partial_textures_path: str = ""
    mods_storage_path: str = ""
    game_library_path: str = ""
    theme: str = "dark"
    check_updates_on_start: bool = True
    show_conflict_warnings: bool = True
    first_run: bool = True
    favorite_authors: list = field(default_factory=list)
    show_nsfw: bool = False
    show_paid: bool = False
    show_account_required: bool = False
    show_incomplete: bool = True
    download_install_mode: str = "download_only"
    browse_query: str = ""
    browse_source_filter: str = ""
    browse_author_filter: str = ""
    browse_favorites_only: bool = False
    browse_sort_mode: str = "featured"
    browse_selected_tab: int = 0
    download_history_status_filter: str = "All"
    download_history_type_filter: str = "All"
    download_history_serial_filter: str = ""
    ui_state: dict = field(default_factory=dict)
    tooltip_mode: str = "normal"  # "normal", "dumbed_down", "no_filter"

    def to_dict(self) -> dict:
        return {
            "pcsx2_path": self.pcsx2_path,
            "pcsx2_discovery_cache": self.pcsx2_discovery_cache,
            "textures_path": self.textures_path,
            "pnach_path": self.pnach_path,
            "cover_art_path": self.cover_art_path,
            "memcards_path": self.memcards_path,
            "cheats_path": self.cheats_path,
            "partial_textures_path": self.partial_textures_path,
            "mods_storage_path": self.mods_storage_path,
            "game_library_path": self.game_library_path,
            "theme": self.theme,
            "check_updates_on_start": self.check_updates_on_start,
            "show_conflict_warnings": self.show_conflict_warnings,
            "first_run": self.first_run,
            "favorite_authors": self.favorite_authors,
            "show_nsfw": self.show_nsfw,
            "show_paid": self.show_paid,
            "show_account_required": self.show_account_required,
            "show_incomplete": self.show_incomplete,
            "download_install_mode": self.download_install_mode,
            "browse_query": self.browse_query,
            "browse_source_filter": self.browse_source_filter,
            "browse_author_filter": self.browse_author_filter,
            "browse_favorites_only": self.browse_favorites_only,
            "browse_sort_mode": self.browse_sort_mode,
            "browse_selected_tab": self.browse_selected_tab,
            "download_history_status_filter": self.download_history_status_filter,
            "download_history_type_filter": self.download_history_type_filter,
            "download_history_serial_filter": self.download_history_serial_filter,
            "ui_state": self.ui_state,
            "tooltip_mode": self.tooltip_mode,
        }

    @classmethod
    def from_dict(cls, data: dict) -> "AppConfig":
        valid_keys = {f.name for f in cls.__dataclass_fields__.values()}
        filtered = {k: v for k, v in data.items() if k in valid_keys}
        if not isinstance(filtered.get("pcsx2_discovery_cache", {}), dict):
            filtered["pcsx2_discovery_cache"] = {}
        if filtered.get("download_install_mode", "download_only") not in (
            "download_only", "review", "automatic",
        ):
            filtered["download_install_mode"] = "download_only"
        return cls(**filtered)
