"""Configuration manager for PS2 Mod Manager."""

import json
import logging
import os
import shutil
import sys
import tempfile
from pathlib import Path
from src.models.mod import AppConfig

logger = logging.getLogger(__name__)

_CONFIG_LOAD_FAILED = False
_CONFIG_RECOVERY_BACKUP: Path | None = None

# ---------------------------------------------------------------------------
# README content placed in the user_catalogue directory
# ---------------------------------------------------------------------------

_USER_CATALOGUE_README = """\
PS2 Mod Manager — User Catalogue
=================================

Drop custom JSON files into this folder to add your own catalogue entries.
Each JSON file must contain a top-level array of entry objects.

The "type" field controls which tab an entry appears in:
  texture_pack  — Texture Packs tab
  pnach         — PNACH Patches tab
  save_file     — Save Files tab
  cheat         — Cheats tab
  cover_art     — Cover Art tab

Required fields (every entry must have all of these):
  id            Unique identifier string (e.g. "my-pack-sly2-hd")
  name          Display name
  description   Short description shown in the UI
  author        Creator's name
  url           Link to the mod page / download page
  source        Source label (e.g. "GameFront", "Personal")
  game          Full game title (e.g. "Sly 2: Band of Thieves")
  game_serial   PS2 disc serial (e.g. "SCUS-97264")
  type          Mod type (see list above)

Optional fields (all have sensible defaults if omitted):
  context             ""
  author_url          ""
  is_hub              false
  nsfw                false
  thumbnail_url       ""
  tags                []
  download_action     ""
  direct_download_url ""
  upscale_tech        ""
  is_free             true
  requires_account    false
  is_complete         true
  size_label          ""   (e.g. "~250 MB")

Example entry:
[
  {
    "id": "my-pack-sly2-hd",
    "name": "Sly 2 HD Textures",
    "description": "Hand-crafted HD texture replacement for Sly 2.",
    "author": "YourName",
    "url": "https://example.com/sly2-hd",
    "source": "Personal",
    "game": "Sly 2: Band of Thieves",
    "game_serial": "SCUS-97264",
    "type": "texture_pack",
    "size_label": "~250 MB"
  }
]

Notes:
- IDs must be unique across all catalogue files (including built-in ones).
- Files with JSON parse errors are skipped (a warning is logged).
- Restart the application after adding or editing files here.
"""


def get_exe_dir() -> Path:
    """Return the directory that contains the application executable.

    * When running as a frozen PyInstaller bundle, this is the folder that
      contains the ``.exe`` / binary.
    * When running from source (``python main.py``), this is the project root
      directory (the folder containing ``main.py``).
    """
    if getattr(sys, "frozen", False) and hasattr(sys, "_MEIPASS"):
        # PyInstaller sets sys.executable to the frozen binary path
        return Path(sys.executable).parent
    # Running from source – two levels up from this file: src/core/ → src/ → project root
    return Path(__file__).resolve().parent.parent.parent


def get_config_dir() -> Path:
    """Return the config directory (next to the executable / project root)."""
    return get_exe_dir()


def get_data_dir() -> Path:
    """Return the user data directory (``data/`` subfolder next to the exe)."""
    data_dir = get_exe_dir() / "data"
    data_dir.mkdir(parents=True, exist_ok=True)
    return data_dir


def get_user_catalogue_dir() -> Path:
    """Return the user catalogue directory (``user_catalogue/`` next to the exe).

    The directory is created automatically if it does not exist.  A
    ``README.txt`` explaining the JSON format is written on first creation so
    users know exactly what to put there.
    """
    user_cat_dir = get_exe_dir() / "user_catalogue"
    user_cat_dir.mkdir(parents=True, exist_ok=True)
    readme = user_cat_dir / "README.txt"
    if not readme.exists():
        readme.write_text(_USER_CATALOGUE_README, encoding="utf-8")
    return user_cat_dir


def ui_state_bucket(config: AppConfig, *keys: str) -> dict:
    """Return a nested mutable bucket under ``config.ui_state``.

    The bucket is created on demand and nested dictionaries are initialized as
    needed, so callers can safely store panel-specific UI state without having
    to duplicate the same boilerplate everywhere.
    """
    ui_state = getattr(config, "ui_state", None)
    if not isinstance(ui_state, dict):
        ui_state = {}
        config.ui_state = ui_state

    bucket = ui_state
    for key in keys:
        child = bucket.get(key)
        if not isinstance(child, dict):
            child = {}
            bucket[key] = child
        bucket = child
    return bucket


CONFIG_FILE = get_config_dir() / "config.json"
MODS_DB_FILE = get_data_dir() / "mods.json"
THUMBNAILS_DIR = get_data_dir() / "thumbnails"
LOAD_ORDER_FILE = get_data_dir() / "load_order.json"
PROFILES_FILE = get_data_dir() / "profiles.json"


def ensure_dirs():
    """Create necessary directories."""
    get_config_dir().mkdir(parents=True, exist_ok=True)
    get_data_dir().mkdir(parents=True, exist_ok=True)
    THUMBNAILS_DIR.mkdir(parents=True, exist_ok=True)


def load_config() -> AppConfig:
    """Load configuration from disk."""
    global _CONFIG_LOAD_FAILED, _CONFIG_RECOVERY_BACKUP
    _CONFIG_LOAD_FAILED = False
    _CONFIG_RECOVERY_BACKUP = None
    ensure_dirs()
    if CONFIG_FILE.exists():
        try:
            with open(CONFIG_FILE, "r", encoding="utf-8") as f:
                data = json.load(f)
            if not isinstance(data, dict):
                raise ValueError("expected a JSON object at the top level")
            return AppConfig.from_dict(data)
        except (OSError, json.JSONDecodeError, KeyError, TypeError) as exc:
            logger.warning("Failed to load config file %s: %s", CONFIG_FILE, exc)
            _CONFIG_LOAD_FAILED = True
        except ValueError as exc:
            logger.warning("Failed to load config file %s: %s", CONFIG_FILE, exc)
            _CONFIG_LOAD_FAILED = True
    return AppConfig()


def _backup_unreadable_config() -> None:
    global _CONFIG_RECOVERY_BACKUP
    if not _CONFIG_LOAD_FAILED or _CONFIG_RECOVERY_BACKUP is not None or not CONFIG_FILE.exists():
        return
    with CONFIG_FILE.open("rb") as source:
        suffix = 0
        while True:
            extra = "" if suffix == 0 else f".{suffix}"
            backup = CONFIG_FILE.with_name(f"{CONFIG_FILE.name}.corrupt{extra}")
            try:
                destination = backup.open("xb")
            except FileExistsError:
                suffix += 1
                continue
            try:
                with destination:
                    shutil.copyfileobj(source, destination)
                    destination.flush()
                    os.fsync(destination.fileno())
            except BaseException:
                try:
                    backup.unlink(missing_ok=True)
                except OSError:
                    pass
                raise
            _CONFIG_RECOVERY_BACKUP = backup
            logger.warning(
                "Preserved unreadable configuration as %s before replacing it",
                backup,
            )
            return


def save_config(config: AppConfig):
    """Save configuration to disk without replacing it until the write succeeds."""
    global _CONFIG_LOAD_FAILED, _CONFIG_RECOVERY_BACKUP
    ensure_dirs()
    CONFIG_FILE.parent.mkdir(parents=True, exist_ok=True)
    _backup_unreadable_config()
    fd, tmp_path = tempfile.mkstemp(
        dir=str(CONFIG_FILE.parent),
        prefix=f".{CONFIG_FILE.name}.",
        suffix=".tmp",
    )
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(config.to_dict(), f, indent=2)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp_path, CONFIG_FILE)
        _CONFIG_LOAD_FAILED = False
        _CONFIG_RECOVERY_BACKUP = None
    except BaseException:
        try:
            os.unlink(tmp_path)
        except OSError as exc:
            logger.warning("Could not remove temporary config file %s: %s", tmp_path, exc)
        raise


def detect_pcsx2_paths(pcsx2_root: str) -> dict:
    """
    Given a PCSX2 install/config directory, auto-detect sub-folders.

    Uses :func:`src.core.pcsx2_layout.detect_pcsx2_subfolders` for the full
    platform-aware detection.  Returns a dict with keys:
    ``textures_path``, ``pnach_path``, ``cover_art_path``, ``memcards_path``,
    ``cheats_path``, ``partial_textures_path``.
    """
    from src.core.pcsx2_layout import discover_pcsx2, detect_pcsx2_subfolders
    return discover_pcsx2(pcsx2_root)["paths"] or detect_pcsx2_subfolders(pcsx2_root)


def auto_detect_pcsx2(selected_path: str = "") -> str:
    """
    Probe all known platform-specific PCSX2 install locations and return the
    first valid config directory found, or ``""`` if PCSX2 cannot be located.

    Delegates to :func:`src.core.pcsx2_layout.auto_detect_pcsx2`.
    """
    from src.core.pcsx2_layout import auto_detect_pcsx2 as _detect
    return _detect(selected_path)
