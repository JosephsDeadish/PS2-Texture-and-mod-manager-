"""PCSX2 folder hierarchy knowledge and utilities.

This module is the single source of truth for:

* The **PCSX2 directory structure** — what every sub-folder is for.
* **Auto-detecting** PCSX2 across Windows, Linux (native / Snap / Flatpak /
  AppImage), and macOS — including both legacy wxWidgets and modern Qt builds.
* **Resolving the correct deployment target** for each :class:`ModType` given
  the user's :class:`AppConfig`.
* **Scaffolding** the full PCSX2 folder tree so fresh installs work out-of-the-box.

PCSX2 Folder Hierarchy
-----------------------
::

    <pcsx2_root>/
    ├── bios/               PS2 BIOS images (required by emulator)
    ├── cheats/             PNACH cheat/patch files (game CRC as filename)
    ├── cheats_ws/          Widescreen PNACH patches
    ├── covers/             Game cover art (SERIAL.png, e.g. SLUS-20062.png)
    ├── inis/               Emulator configuration INI files
    ├── logs/               Log files (auto-created by PCSX2)
    ├── memcards/           PS2 memory card images (.ps2 / .mcd)
    ├── patches/            Additional game patches / cheat codes (alternate)
    ├── gamesettings/      Per-game configuration files
    ├── sstates/           Save state files (modern Qt default)
    ├── snaps/             In-game screenshots (modern Qt default)
    ├── savestates/        Legacy/custom save state folder
    ├── screenshots/       Legacy/custom screenshot folder
    └── textures/           Texture replacement packs
        └── <SERIAL>/       One folder per game, named after its disc serial
            ├── replacements/   Full / partial texture replacements (PNG/DDS)
            └── dumps/          Texture dumps captured from the emulator

Texture pack sub-hierarchy
--------------------------
PCSX2 looks for replacement textures under::

    textures/<SERIAL>/replacements/<filename>

where *<SERIAL>* is the disc serial in the normalised ``XXXX-NNNNN`` form
(e.g. ``SLUS-20062``).  Texture packs installed by this manager are stored
as a folder named after the pack's UUID (mod ID) inside the managed storage
location, and **deployed** (i.e. copied / hard-linked) into the correct
``textures/<SERIAL>/replacements/`` folder when enabled.

Usage::

    from src.core.pcsx2_layout import (
        PCSX2_HIERARCHY, auto_detect_pcsx2, get_deploy_path,
        create_pcsx2_directories, folder_description,
    )
    from src.models.mod import ModType

    root = auto_detect_pcsx2()   # -> "/home/user/.config/PCSX2" or ""
    path = get_deploy_path(config, ModType.TEXTURE_PACK)  # -> textures dir
    create_pcsx2_directories(root)  # scaffold missing dirs
"""

from __future__ import annotations

import configparser
import ntpath
import os
import re
import shutil
import sys
from collections import defaultdict
from pathlib import Path
from typing import Dict, List, Optional

from src.models.mod import ModType

_GAME_SETTINGS_FILENAME = re.compile(
    r"(?:(?P<serial>[A-Z]{4}-\d{5})_)?(?P<crc>[0-9A-F]{8})\.ini\Z",
    re.IGNORECASE,
)
_GAME_SETTINGS_FILE_LIMIT = 512
_GAME_SETTINGS_TOTAL_BYTES_LIMIT = 8 * 1024 * 1024
_GAME_SETTINGS_FILE_BYTES_LIMIT = 1024 * 1024


# ---------------------------------------------------------------------------
# PCSX2 folder hierarchy — name → description
# ---------------------------------------------------------------------------

#: Maps every standard PCSX2 sub-folder name to a human-readable description.
PCSX2_HIERARCHY: Dict[str, str] = {
    "bios": "PS2 BIOS images required by the emulator",
    "cheats": "PNACH cheat/patch files (named after game CRC, e.g. F0A235B4.pnach)",
    "cheats_ws": "Widescreen PNACH patch files",
    "covers": "Game cover art images (SERIAL.png, e.g. SLUS-20062.png)",
    "inis": "Emulator configuration INI files",
    "logs": "Emulator log files",
    "memcards": "PS2 memory card images (.ps2 / .mcd)",
    "patches": "Additional game patches / cheat codes (alternate cheats folder)",
    # Modern defaults: pcsx2/Pcsx2Config.cpp, EmuFolders::LoadConfig.
    "gamesettings": "Per-game PCSX2 configuration files",
    "sstates": "Save state files (modern PCSX2 default)",
    "snaps": "In-game screenshots (modern PCSX2 default)",
    "savestates": "Legacy/custom save state folder",
    "screenshots": "Legacy/custom screenshot folder",
    "textures": (
        "Texture replacement packs.  "
        "Layout: textures/<SERIAL>/replacements/<file> "
        "and textures/<SERIAL>/dumps/<file>"
    ),
}

#: Sub-folders created inside ``textures/<SERIAL>/`` for each game.
TEXTURE_GAME_SUBFOLDERS: tuple[str, ...] = ("replacements", "dumps")

# ---------------------------------------------------------------------------
# PCSX2 user guidance — enabling cheats and texture loading
# ---------------------------------------------------------------------------

#: Step-by-step instructions for enabling PNACH cheats/patches in PCSX2 Qt (v1.7+).
PCSX2_ENABLE_CHEATS_STEPS: tuple[str, ...] = (
    "Right-click the game in the PCSX2 game list and choose 'Properties'.",
    "Select the 'Patches' tab (or 'Cheats' tab in older builds).",
    "Tick 'Enable Cheats' at the top of the tab.",
    "Click 'OK' to save, then launch the game — patches will be applied on boot.",
)

#: Plain-English summary shown near cheat/PNACH features.
PCSX2_CHEATS_HINT: str = (
    "⚠️  PCSX2 does not apply PNACH codes by default.  "
    "To activate installed patches or cheats, right-click the game in PCSX2, "
    "open 'Properties', go to the 'Patches' tab, and tick 'Enable Cheats'.  "
    "Restart the game after making this change."
)

#: Step-by-step instructions for enabling texture replacement in PCSX2 Qt (v1.7+).
PCSX2_ENABLE_TEXTURES_STEPS: tuple[str, ...] = (
    "Right-click the game in the PCSX2 game list and choose 'Properties'.",
    "Select the 'Graphics' tab.",
    "Under 'Texture Replacement', tick 'Load Textures'.",
    "Optionally tick 'Precache Textures' to reduce in-game stutter.",
    "Click 'OK' to save, then launch the game — replacement textures will load.",
)

#: Plain-English summary shown near texture-pack features.
PCSX2_TEXTURES_HINT: str = (
    "⚠️  PCSX2 does not load replacement textures by default.  "
    "To activate an installed texture pack, right-click the game in PCSX2, "
    "open 'Properties', go to the 'Graphics' tab, and tick 'Load Textures'.  "
    "Restart the game after making this change."
)

#: Step-by-step instructions for dumping textures in PCSX2 Qt (v1.7+).
PCSX2_DUMP_TEXTURES_STEPS: tuple[str, ...] = (
    "Right-click the game in the PCSX2 game list and choose 'Properties'.",
    "Select the 'Graphics' tab.",
    "Under 'Texture Replacement', tick 'Dump Textures'.",
    "Launch the game and navigate to areas whose textures you want to dump.",
    "Exit PCSX2 — dumped textures will be in textures/<SERIAL>/dumps/.",
    "Disable 'Dump Textures' again when finished to avoid large dumps.",
)


def get_cheats_guidance() -> dict:
    """Return structured guidance for enabling PNACH cheats in PCSX2.

    Returns
    -------
    dict
        Keys: ``"hint"`` (str), ``"steps"`` (list[str]).
    """
    return {
        "hint": PCSX2_CHEATS_HINT,
        "steps": list(PCSX2_ENABLE_CHEATS_STEPS),
    }


def get_textures_guidance() -> dict:
    """Return structured guidance for enabling texture loading in PCSX2.

    Returns
    -------
    dict
        Keys: ``"hint"`` (str), ``"steps"`` (list[str]).
    """
    return {
        "hint": PCSX2_TEXTURES_HINT,
        "steps": list(PCSX2_ENABLE_TEXTURES_STEPS),
    }


def get_dump_textures_guidance() -> dict:
    """Return structured guidance for dumping textures from PCSX2.

    Returns
    -------
    dict
        Keys: ``"hint"`` (str), ``"steps"`` (list[str]).
    """
    return {
        "hint": (
            "ℹ️  To create a new texture pack, first dump textures from PCSX2.  "
            "Enable 'Dump Textures' in game properties, play the game, then "
            "edit the dumped files and place them in the replacements folder."
        ),
        "steps": list(PCSX2_DUMP_TEXTURES_STEPS),
    }


# ---------------------------------------------------------------------------
# PNACH capabilities — what patches can and cannot do
# ---------------------------------------------------------------------------

#: Brief summary of what PNACH patches are capable of.
PNACH_WHAT_IT_DOES: str = (
    "PNACH patches are raw memory-write files applied by PCSX2 on game boot.  "
    "They can: modify game constants (health, ammo, speed), unlock features, "
    "fix frame-rate limiters (60 fps patches), enable widescreen rendering, "
    "adjust physics values, and redirect code execution via code-cave injection."
)

#: Brief summary of what PNACH patches cannot do.
PNACH_WHAT_IT_CANNOT_DO: str = (
    "PNACH patches cannot: add new game content, replace audio or video assets, "
    "change textures (use the texture replacement system instead), or run "
    "arbitrary compiled code outside the PS2 EE processor's address space.  "
    "They also have no effect if 'Enable Cheats' is not ticked in PCSX2."
)

#: Tuple of (capability, limitation) string pairs for structured display.
PNACH_CAPABILITIES: tuple[tuple[str, str], ...] = (
    ("Modify game values", "Health, ammo, money, speed, timers"),
    ("Fix frame-rate", "60 fps and frame-pacing patches via code caves"),
    ("Widescreen", "Aspect-ratio override writes to renderer constants"),
    ("Unlock features", "Force-enable debug modes, skip checks, unlock levels"),
    ("Code caves", "Redirect EE code to injected MIPS instructions"),
    ("No texture changes", "Use the texture replacement system for visuals"),
    ("No new content", "Cannot add assets that don't exist in the game binary"),
    ("CRC-specific", "Each patch file targets exactly one game CRC (disc build)"),
)


# ---------------------------------------------------------------------------
# CRC matching guidance
# ---------------------------------------------------------------------------

#: Plain-English hint explaining why CRC matching matters for PNACH patches.
CRC_MATCH_HINT: str = (
    "⚠️  Every PNACH patch file is tied to a single game CRC — the 8-character "
    "hex checksum PCSX2 computes from the disc image.  If the CRC of your disc "
    "does not exactly match the CRC in the patch filename, the patch is silently "
    "ignored.  Different regional releases, Greatest Hits pressings, or "
    "'complete edition' discs almost always have different CRCs even for the "
    "same game title.  Check the PCSX2 title bar or game properties to find "
    "your disc's CRC, and use that value when naming or selecting a patch."
)

#: Step-by-step instructions for finding a game's CRC inside PCSX2.
PCSX2_FIND_CRC_STEPS: tuple[str, ...] = (
    "Launch the game in PCSX2.",
    "Look at the PCSX2 window title bar — it shows the game CRC in brackets, "
    "e.g. 'Game Title [F0A235B4]'.",
    "Alternatively, right-click the game in the PCSX2 game list and choose "
    "'Properties' — the CRC is shown on the 'Summary' tab.",
    "Use this 8-character hex value as the name of your PNACH file, "
    "e.g. F0A235B4.pnach, and place it in the cheats/ folder.",
)


# ---------------------------------------------------------------------------
# PNACH troubleshooting guidance
# ---------------------------------------------------------------------------

#: Plain-English hint shown when a user reports that patches are not working.
PNACH_TROUBLESHOOT_HINT: str = (
    "🔧  If a PNACH patch is not taking effect, work through the checklist below.  "
    "The most common cause is a CRC mismatch — the patch file name must exactly "
    "match the 8-character hex CRC that PCSX2 shows for your disc."
)

#: Step-by-step troubleshooting checklist for PNACH patches not working.
PNACH_TROUBLESHOOT_STEPS: tuple[str, ...] = (
    "Confirm 'Enable Cheats' is ticked: right-click the game → Properties → "
    "Patches tab → tick 'Enable Cheats'.",
    "Check the CRC: the patch filename (e.g. F0A235B4.pnach) must exactly match "
    "the CRC shown in the PCSX2 title bar or game Properties → Summary.",
    "Verify the patch file is in the correct folder: "
    "<pcsx2_root>/cheats/<CRC>.pnach  (not in patches/ or cheats_ws/).",
    "Restart the game completely — patches are only applied on boot, not mid-session.",
    "Open the PCSX2 log (View → Log Window) and look for lines mentioning the "
    "patch file; warnings such as 'not found' or 'bad CRC' indicate the problem.",
    "If using a Greatest Hits, Platinum, or non-NTSC disc, obtain a patch file "
    "built for that specific CRC — the addresses differ between pressings.",
    "Confirm the patch uses valid EE address ranges (0x00000000–0x01FFFFFF for "
    "main RAM); addresses outside this range will not be applied.",
)


# ---------------------------------------------------------------------------
# Texture replacement troubleshooting guidance
# ---------------------------------------------------------------------------

#: Plain-English hint shown when texture replacements are not loading.
TEXTURE_TROUBLESHOOT_HINT: str = (
    "🔧  If replacement textures are not appearing in-game, work through the "
    "checklist below.  The path layout must be exact: PCSX2 is case-sensitive "
    "on Linux and expects the serial in 'XXXX-NNNNN' format."
)

#: Step-by-step troubleshooting checklist for texture replacement issues.
TEXTURE_TROUBLESHOOT_STEPS: tuple[str, ...] = (
    "Enable texture loading: right-click the game → Properties → Graphics tab → "
    "tick 'Load Textures'.",
    "Verify the folder layout: textures/<SERIAL>/replacements/<filename>.  "
    "The serial must be in normalised form, e.g. SLUS-20062 (uppercase, hyphen).",
    "Confirm the texture filenames match the names dumped by PCSX2 exactly — "
    "including capitalisation.  On Linux the filesystem is case-sensitive.",
    "Check that the texture files are PNG or DDS — other formats are not loaded "
    "by PCSX2's texture replacement system.",
    "If textures still do not load, enable 'Dump Textures' for one session to "
    "see what filenames PCSX2 expects, then rename your replacements to match.",
    "Tick 'Precache Textures' to avoid stutter when textures are loaded lazily "
    "for the first time during gameplay.",
    "Restart the game after making any changes — texture replacements are loaded "
    "on game boot, not during an active session.",
)


# ---------------------------------------------------------------------------
# Cover art guidance
# ---------------------------------------------------------------------------

#: Plain-English hint explaining how cover art is used in PCSX2.
COVER_ART_HINT: str = (
    "ℹ️  PCSX2 displays cover art in the game list when an image named after the "
    "disc serial is placed in the covers/ folder.  The file must be named "
    "<SERIAL>.png (e.g. SLUS-20062.png) and placed directly in covers/ — "
    "sub-folders are not searched.  Recommended resolution is 512 × 512 px or "
    "a standard game-box aspect ratio (2:3).  JPEG files are also accepted "
    "(.jpg extension) but PNG is preferred for quality."
)

#: Step-by-step instructions for adding cover art in PCSX2.
PCSX2_ADD_COVER_ART_STEPS: tuple[str, ...] = (
    "Find or create a cover image for the game (PNG recommended, ~512 × 512 px).",
    "Rename the file to match the disc serial in 'XXXX-NNNNN' form, "
    "e.g. SLUS-20062.png.",
    "Copy the file into <pcsx2_root>/covers/.",
    "Refresh the PCSX2 game list (right-click → Refresh or restart PCSX2) — "
    "the cover art will appear next to the game entry.",
)


def get_pnach_troubleshoot_guidance() -> dict:
    """Return structured troubleshooting guidance for PNACH patches.

    Returns
    -------
    dict
        Keys: ``"hint"`` (str), ``"steps"`` (list[str]).
    """
    return {
        "hint": PNACH_TROUBLESHOOT_HINT,
        "steps": list(PNACH_TROUBLESHOOT_STEPS),
    }


def get_texture_troubleshoot_guidance() -> dict:
    """Return structured troubleshooting guidance for texture replacement.

    Returns
    -------
    dict
        Keys: ``"hint"`` (str), ``"steps"`` (list[str]).
    """
    return {
        "hint": TEXTURE_TROUBLESHOOT_HINT,
        "steps": list(TEXTURE_TROUBLESHOOT_STEPS),
    }


def get_pnach_capabilities() -> dict:
    """Return a structured summary of PNACH patch capabilities and limits.

    Returns
    -------
    dict
        Keys: ``"can_do"`` (str), ``"cannot_do"`` (str),
        ``"capabilities"`` (list[dict] with ``"feature"`` and ``"notes"`` keys).
    """
    return {
        "can_do": PNACH_WHAT_IT_DOES,
        "cannot_do": PNACH_WHAT_IT_CANNOT_DO,
        "capabilities": [
            {"feature": feat, "notes": notes}
            for feat, notes in PNACH_CAPABILITIES
        ],
    }


def get_crc_match_guidance() -> dict:
    """Return structured guidance explaining CRC matching for PNACH patches.

    Returns
    -------
    dict
        Keys: ``"hint"`` (str), ``"steps"`` (list[str]).
    """
    return {
        "hint": CRC_MATCH_HINT,
        "steps": list(PCSX2_FIND_CRC_STEPS),
    }


def get_cover_art_guidance() -> dict:
    """Return structured guidance for adding cover art in PCSX2.

    Returns
    -------
    dict
        Keys: ``"hint"`` (str), ``"steps"`` (list[str]).
    """
    return {
        "hint": COVER_ART_HINT,
        "steps": list(PCSX2_ADD_COVER_ART_STEPS),
    }


# ---------------------------------------------------------------------------
# ModType → PCSX2 folder mapping
# ---------------------------------------------------------------------------

#: Maps each ModType to the AppConfig attribute name that holds its target path.
_MOD_TYPE_TO_CONFIG_ATTR: Dict[ModType, str] = {
    ModType.TEXTURE_PACK: "textures_path",
    ModType.PNACH:        "pnach_path",
    ModType.COVER_ART:    "cover_art_path",
    ModType.SAVE_FILE:    "memcards_path",
    ModType.CHEAT:        "cheats_path",
}

#: Default PCSX2 sub-folder for each ModType (relative to pcsx2 root).
_MOD_TYPE_TO_SUBFOLDER: Dict[ModType, str] = {
    ModType.TEXTURE_PACK: "textures",
    ModType.PNACH:        "cheats",
    ModType.COVER_ART:    "covers",
    ModType.SAVE_FILE:    "memcards",
    ModType.CHEAT:        "cheats_ws",
}


def folder_description(folder_name: str) -> str:
    """Return the human-readable description for a PCSX2 sub-folder name."""
    return PCSX2_HIERARCHY.get(folder_name, "")


def get_deploy_path(config, mod_type: ModType) -> str:
    """
    Return the correct filesystem path for deploying mods of *mod_type*.

    Reads the path from *config* (an :class:`~src.models.mod.AppConfig`).
    Falls back to ``""`` if the path is not configured.

    Example::

        path = get_deploy_path(config, ModType.TEXTURE_PACK)
        # -> "/home/user/.config/PCSX2/textures"
    """
    attr = _MOD_TYPE_TO_CONFIG_ATTR.get(mod_type, "")
    if attr:
        return getattr(config, attr, "") or ""
    return ""


def get_texture_replacements_path(textures_root: str, serial: str) -> str:
    """
    Return the PCSX2 texture replacement path for a specific game serial.

    This is the folder that PCSX2 watches for texture replacements::

        <textures_root>/<serial>/replacements/

    Example::

        get_texture_replacements_path("/data/pcsx2/textures", "SLUS-20062")
        # -> "/data/pcsx2/textures/SLUS-20062/replacements"
    """
    if not textures_root or not serial:
        return ""
    return str(Path(textures_root) / serial / "replacements")


def get_texture_dumps_path(textures_root: str, serial: str) -> str:
    """Return the PCSX2 texture dump path for a game serial."""
    if not textures_root or not serial:
        return ""
    return str(Path(textures_root) / serial / "dumps")


# ---------------------------------------------------------------------------
# PCSX2 auto-detection
# ---------------------------------------------------------------------------

def _candidate_paths() -> List[Path]:
    """
    Return an ordered list of candidate PCSX2 config/data directories to probe,
    covering every major platform variant.
    """
    home = Path.home()
    candidates: List[Path] = []

    if sys.platform == "win32":
        # Modern PCSX2 Qt (1.7+) stores config in AppData\Roaming\PCSX2
        appdata = Path(
            __import__("os").environ.get("APPDATA", str(home / "AppData" / "Roaming"))
        )
        local = Path(
            __import__("os").environ.get(
                "LOCALAPPDATA", str(home / "AppData" / "Local")
            )
        )
        docs = _windows_documents_directory(home)
        candidates += [
            appdata / "PCSX2",           # Qt PCSX2 1.7+
            local / "PCSX2",             # Some installations
            docs / "PCSX2",              # Older wxWidgets PCSX2
            Path("C:/Program Files/PCSX2"),
            Path("C:/Program Files (x86)/PCSX2"),
        ]

    elif sys.platform == "darwin":
        candidates += [
            home / "Library" / "Application Support" / "PCSX2",
            home / ".config" / "PCSX2",
            Path("/Applications/PCSX2.app/Contents/Resources"),
        ]

    else:  # Linux / BSD / etc.
        candidates += [
            # Snap (Ubuntu default install)
            home / "snap" / "pcsx2" / "current" / ".config" / "PCSX2",
            home / "snap" / "pcsx2" / "current" / ".local" / "share" / "PCSX2",
            # Flatpak
            home / ".var" / "app" / "net.pcsx2.PCSX2" / "config" / "PCSX2",
            home / ".var" / "app" / "net.pcsx2.PCSX2" / "data" / "PCSX2",
            # AppImage / distro package / native build
            home / ".config" / "PCSX2",
            home / ".local" / "share" / "PCSX2",
            # Legacy wxWidgets paths
            home / ".pcsx2",
            Path("/usr/share/pcsx2"),
            Path("/opt/pcsx2"),
        ]

    return candidates


def _windows_documents_directory(home: Path) -> Path:
    """Return the redirected Documents location when Windows exposes one."""
    try:
        import winreg

        with winreg.OpenKey(
            winreg.HKEY_CURRENT_USER,
            r"Software\Microsoft\Windows\CurrentVersion\Explorer\User Shell Folders",
        ) as key:
            value, _kind = winreg.QueryValueEx(key, "Personal")
        return Path(os.path.expandvars(value)).expanduser()
    except (ImportError, OSError):
        return home / "Documents"


def _pcsx2_executable_candidates() -> List[Path]:
    names = ("pcsx2-qt", "pcsx2") if sys.platform != "win32" else (
        "pcsx2-qt.exe", "pcsx2.exe",
    )
    candidates = [Path(found) for name in names if (found := shutil.which(name))]
    if sys.platform == "win32":
        for variable in ("PROGRAMFILES", "PROGRAMFILES(X86)"):
            base = os.environ.get(variable)
            if base:
                candidates.extend(Path(base) / "PCSX2" / name for name in names)
    elif sys.platform == "darwin":
        candidates.extend((
            Path("/Applications/PCSX2.app/Contents/MacOS/PCSX2"),
            Path.home() / "Applications/PCSX2.app/Contents/MacOS/PCSX2",
        ))
    else:
        candidates.extend((
            Path("/usr/bin/pcsx2-qt"),
            Path("/usr/games/pcsx2"),
            Path("/usr/local/bin/pcsx2-qt"),
        ))
    found = []
    seen = set()
    for candidate in candidates:
        try:
            if candidate.is_file():
                identity = str(candidate.resolve())
                if identity not in seen:
                    seen.add(identity)
                    found.append(candidate)
        except OSError:
            continue
    return found


def _configuration_ini(root: Path) -> Optional[Path]:
    if root.name.casefold() == "inis":
        candidates = (root / "PCSX2.ini",)
    else:
        candidates = (root / "inis" / "PCSX2.ini", root / "PCSX2.ini")
    return next((path for path in candidates if path.is_file()), None)


def _is_portable_install(root: Path) -> bool:
    return any((root / marker).is_file() for marker in ("portable.ini", "portable.txt"))


def _is_install_folder(root: Path) -> bool:
    return any((root / name).is_file() for name in (
        "pcsx2-qt", "pcsx2", "pcsx2-qt.exe", "pcsx2.exe",
    ))


def _read_pcsx2_settings(
    root: Path,
) -> tuple[Optional[Path], Dict[str, Dict[str, str]], Dict[str, List[str]]]:
    ini_path = _configuration_ini(root)
    if ini_path is None:
        return None, {}, {}
    try:
        with ini_path.open("rb") as stream:
            contents = stream.read(1024 * 1024 + 1)
        if len(contents) > 1024 * 1024:
            return ini_path, {}, {}
        parser = configparser.ConfigParser(interpolation=None, strict=False)
        decoded = contents.decode("utf-8-sig")
        parser.read_string(decoded)
        settings = {
            section: dict(parser.items(section, raw=True))
            for section in parser.sections()
        }
        lists: Dict[str, List[str]] = defaultdict(list)
        section_name = ""
        for line in decoded.splitlines():
            stripped = line.strip()
            if not stripped or stripped.startswith(("#", ";")):
                continue
            if stripped.startswith("[") and stripped.endswith("]"):
                section_name = stripped[1:-1].strip().casefold()
                continue
            if section_name != "gamelist" or "=" not in stripped:
                continue
            key, value = stripped.split("=", 1)
            if key.strip().casefold() in ("paths", "recursivepaths"):
                lists[key.strip().casefold()].append(value.strip())
        return ini_path, settings, dict(lists)
    except (OSError, UnicodeDecodeError, configparser.Error):
        return ini_path, {}, {}


def _discover_game_settings(directory: str) -> tuple[List[Dict[str, object]], bool]:
    """Read PCSX2's CRC-named per-game INI files without modifying them."""
    try:
        with os.scandir(directory) as entries:
            candidates = sorted(
                (entry for entry in entries
                 if _GAME_SETTINGS_FILENAME.fullmatch(entry.name)
                 and entry.is_file(follow_symlinks=False)),
                key=lambda entry: entry.name.casefold(),
            )
    except OSError:
        return [], False

    truncated = len(candidates) > _GAME_SETTINGS_FILE_LIMIT
    found: List[Dict[str, object]] = []
    bytes_read = 0
    for entry in candidates[:_GAME_SETTINGS_FILE_LIMIT]:
        try:
            size = entry.stat(follow_symlinks=False).st_size
            if size > _GAME_SETTINGS_FILE_BYTES_LIMIT:
                continue
            if bytes_read + size > _GAME_SETTINGS_TOTAL_BYTES_LIMIT:
                truncated = True
                break
            with open(entry.path, "rb") as stream:
                content = stream.read(_GAME_SETTINGS_FILE_BYTES_LIMIT + 1)
            if len(content) > _GAME_SETTINGS_FILE_BYTES_LIMIT:
                continue
            bytes_read += len(content)
            parser = configparser.ConfigParser(interpolation=None, strict=False)
            parser.read_string(content.decode("utf-8-sig"))
        except (OSError, UnicodeDecodeError, configparser.Error):
            continue

        match = _GAME_SETTINGS_FILENAME.fullmatch(entry.name)
        if match is None:
            continue
        found.append({
            "path": entry.path,
            "filename": entry.name,
            "serial": (match.group("serial") or "").upper(),
            "crc": match.group("crc").upper(),
            "settings": {
                section: dict(parser.items(section, raw=True))
                for section in parser.sections()
            },
        })
    return found, truncated


def match_pcsx2_game_settings(game, entries: object) -> List[Dict[str, object]]:
    """Associate discovered per-game INIs with a game using available identity.

    A CRC from PCSX2's local game-list cache is strongest. Registry CRCs are
    reported separately because they describe known releases, not the user's
    actual disc. Serial-only matches are retained with an explicit warning
    confidence rather than being presented as confirmed settings.
    """
    if not isinstance(entries, list):
        return []

    def serial_key(value: object) -> str:
        if not isinstance(value, str):
            return ""
        normalized = value.strip().upper().replace("_", "-")
        return normalized if re.fullmatch(r"[A-Z]{4}-\d{5}", normalized) else ""

    def crc_keys(values: object) -> set[str]:
        if not isinstance(values, (list, tuple, set)):
            return set()
        return {
            value.strip().upper()
            for value in values
            if isinstance(value, str)
            and re.fullmatch(r"[0-9A-Fa-f]{8}", value.strip())
        }

    game_serial = serial_key(getattr(game, "serial", ""))
    detected_crcs = crc_keys(getattr(game, "detected_crcs", []))
    known_crcs = crc_keys(getattr(game, "crcs", []))
    matched = []
    for entry in entries:
        if not isinstance(entry, dict):
            continue
        crc = str(entry.get("crc", "")).strip().upper()
        if not re.fullmatch(r"[0-9A-F]{8}", crc):
            continue
        entry_serial = serial_key(entry.get("serial", ""))
        if entry_serial and game_serial and entry_serial != game_serial:
            continue

        if detected_crcs:
            if crc not in detected_crcs:
                continue
            confidence = "detected_crc"
        elif crc in known_crcs:
            confidence = "known_crc"
        elif entry_serial and entry_serial == game_serial:
            confidence = "serial_only"
        else:
            continue

        settings = entry.get("settings")
        if not isinstance(settings, dict):
            continue
        matched.append({**entry, "match_confidence": confidence})
    return matched


def interpret_pcsx2_game_settings(game, discovery: object) -> List[Dict[str, object]]:
    """Compare each matching game INI value with the shared PCSX2 setting.

    This identifies explicit overrides and values that match or are absent from
    ``PCSX2.ini``. It deliberately does not infer PCSX2 defaults or claim the
    emulator's fully resolved runtime configuration.
    """
    if not isinstance(discovery, dict):
        return []
    shared = discovery.get("settings", {})
    if not isinstance(shared, dict):
        shared = {}
    shared_sections = {
        str(section).casefold(): options
        for section, options in shared.items()
        if isinstance(options, dict)
    }
    interpreted = []
    for entry in match_pcsx2_game_settings(
        game, discovery.get("game_settings", []),
    ):
        details = {}
        for section, options in entry.get("settings", {}).items():
            if not isinstance(options, dict):
                continue
            shared_options = shared_sections.get(str(section).casefold(), {})
            normalized_options = {
                str(key).casefold(): value for key, value in shared_options.items()
            }
            details[section] = {}
            for key, value in options.items():
                shared_value = normalized_options.get(str(key).casefold())
                relation = (
                    "matches_shared" if shared_value == value
                    else "overrides_shared" if shared_value is not None
                    else "game_specific"
                )
                details[section][key] = {
                    "value": value,
                    "shared_value": shared_value,
                    "relation": relation,
                }
        interpreted.append({**entry, "interpretation": details})
    return interpreted


def interpret_pcsx2_memory_card_assignments(game, discovery: object) -> List[Dict[str, object]]:
    """Report explicit shared and identity-matched PCSX2 card-file assignments.

    PCSX2 stores the first two card filenames in the ``MemoryCards`` settings
    section. Relative filenames are joined to the discovered memory-card
    directory, matching ``Pcsx2Config::FullpathToMcd``. This is read-only
    configuration evidence; it does not establish that a card is currently
    mounted or safe to modify.
    """
    if not isinstance(discovery, dict):
        return []
    paths = discovery.get("paths", {})
    card_root = str(paths.get("memcards_path", "") or "") if isinstance(paths, dict) else ""

    def section_options(settings):
        if not isinstance(settings, dict):
            return {}
        return next(
            (
                options for section, options in settings.items()
                if str(section).casefold() == "memorycards" and isinstance(options, dict)
            ),
            {},
        )

    def entries_for(settings, *, scope, match_confidence="", game_settings_path="",
                    ambiguous=False, crc=""):
        options = {
            str(key).casefold(): value for key, value in section_options(settings).items()
        }
        pad_options = {
            str(key).casefold(): value
            for section, values in (settings.items() if isinstance(settings, dict) else ())
            if str(section).casefold() == "pad" and isinstance(values, dict)
            for key, value in values.items()
        }
        entries = []
        slot_keys = (
            (1, "Slot1_Filename", "Slot1_Enable", "", ""),
            (2, "Slot2_Filename", "Slot2_Enable", "", ""),
            (3, "Multitap1_Slot1_Filename", "Multitap1_Slot1_Enable", "Port 1", "Slot 1"),
            (4, "Multitap1_Slot2_Filename", "Multitap1_Slot2_Enable", "Port 1", "Slot 2"),
            (5, "Multitap1_Slot3_Filename", "Multitap1_Slot3_Enable", "Port 1", "Slot 3"),
            (6, "Multitap2_Slot1_Filename", "Multitap2_Slot1_Enable", "Port 2", "Slot 1"),
            (7, "Multitap2_Slot2_Filename", "Multitap2_Slot2_Enable", "Port 2", "Slot 2"),
            (8, "Multitap2_Slot3_Filename", "Multitap2_Slot3_Enable", "Port 2", "Slot 3"),
        )
        for slot, filename_key, enabled_key, port, port_slot in slot_keys:
            filename = str(options.get(filename_key.casefold(), "") or "").strip()
            enabled_value = options.get(enabled_key.casefold())
            enabled = (
                str(enabled_value).strip().casefold() in {"true", "1", "yes"}
                if enabled_value is not None
                else None
            )
            if not filename and enabled_value is None:
                continue
            expanded = os.path.expandvars(filename).replace("\\", os.sep)
            windows_path = bool(ntpath.splitdrive(filename)[0])
            if not filename:
                path = ""
            elif windows_path and os.name != "nt":
                path = ntpath.normpath(filename)
            else:
                configured = Path(expanded).expanduser()
                if not configured.is_absolute() and card_root:
                    configured = Path(card_root) / configured
                path = os.path.normpath(str(configured))
            entries.append({
                "slot": slot,
                "slot_label": f"Slot {slot}" if slot <= 2 else f"{port} multitap {port_slot}",
                "filename": filename,
                "path": path,
                "enabled": enabled,
                "enabled_explicit": enabled_value is not None,
                "multitap_enabled": (
                    str(pad_options.get(
                        f"multitapport{1 if slot <= 5 else 2}",
                        "",
                    )).strip().casefold() in {"true", "1", "yes"}
                    if slot > 2 and f"multitapport{1 if slot <= 5 else 2}" in pad_options
                    else None
                ),
                "scope": scope,
                "match_confidence": match_confidence,
                "game_settings_path": game_settings_path,
                "game_settings_crc": crc,
                "ambiguous": ambiguous,
            })
        for port in (1, 2):
            key = f"multitapport{port}"
            if key not in pad_options:
                continue
            entries.append({
                "slot": f"multitap{port}",
                "slot_label": f"Port {port} multitap",
                "filename": "",
                "path": "",
                "enabled": None,
                "enabled_explicit": False,
                "multitap_enabled": (
                    str(pad_options[key]).strip().casefold() in {"true", "1", "yes"}
                ),
                "scope": scope,
                "match_confidence": match_confidence,
                "game_settings_path": game_settings_path,
                "game_settings_crc": crc,
                "ambiguous": ambiguous,
                "is_multitap_control": True,
            })
        return entries

    assignments = entries_for(
        discovery.get("settings", {}), scope="shared",
    )
    matches = match_pcsx2_game_settings(game, discovery.get("game_settings", []))
    ambiguous = len(matches) > 1
    for entry in matches:
        assignments.extend(entries_for(
            entry.get("settings", {}),
            scope="per_game",
            match_confidence=str(entry.get("match_confidence", "")),
            game_settings_path=str(entry.get("path", "") or ""),
            ambiguous=ambiguous,
            crc=str(entry.get("crc", "") or ""),
        ))
    return assignments


def discover_pcsx2(selected_path: str = "") -> Dict[str, object]:
    """Return a read-only snapshot of detected PCSX2 installations and paths.

    A selected configuration folder takes precedence over standard roots.
    Portable installs use their own configuration; a recognizable nonportable
    install without local configuration uses the standard user roots instead.
    """
    selected = Path(selected_path).expanduser() if selected_path else None
    executable_candidates = _pcsx2_executable_candidates()
    install_root = None
    selected_folder = None
    if selected is not None:
        try:
            if selected.is_file():
                install_root = selected.parent
                executable_candidates.insert(0, selected)
            elif (
                selected.is_dir()
                and _is_install_folder(selected)
                and not _is_portable_install(selected)
                and not _configuration_ini(selected)
            ):
                install_root = selected
            else:
                selected_folder = selected
        except OSError:
            selected_folder = selected

    config_roots = find_pcsx2_config_dirs()
    roots: List[Path] = []
    if selected_folder is not None:
        roots.append(selected_folder)
    elif install_root is not None and (
        _is_portable_install(install_root) or _configuration_ini(install_root)
    ):
        roots.append(install_root)
    roots.extend(Path(root) for root in config_roots if Path(root) not in roots)
    if install_root is not None and not roots:
        roots.append(install_root)

    root = roots[0] if roots else None
    if root is None and executable_candidates:
        executable_root = executable_candidates[0].parent
        if _is_portable_install(executable_root) or _configuration_ini(executable_root):
            root = executable_root

    ini_path = None
    settings: Dict[str, Dict[str, str]] = {}
    game_paths = []
    game_settings: List[Dict[str, object]] = []
    game_settings_truncated = False
    paths: Dict[str, str] = {}
    if root is not None:
        ini_path, settings, game_lists = _read_pcsx2_settings(root)
        paths = detect_pcsx2_subfolders(str(root))
        for key, value in _configured_folder_paths(root, settings).items():
            paths[key] = value
        paths["partial_textures_path"] = paths.get(
            "textures_path", paths.get("partial_textures_path", ""),
        )
        paths["cheats_path"] = paths.get(
            "cheats_path", paths.get("pnach_path", ""),
        )
        data_root = root.parent if root.name.casefold() == "inis" else root
        game_settings_root = Path(paths.get(
            "gamesettings_path", str(data_root / "gamesettings"),
        ))
        paths["gamesettings_path"] = str(game_settings_root)
        game_settings, game_settings_truncated = _discover_game_settings(
            str(game_settings_root),
        )
        seen_game_paths = set()
        for key, recursive in (("paths", False), ("recursivepaths", True)):
            for value in game_lists.get(key, []):
                if not value:
                    continue
                path = Path(os.path.expandvars(value)).expanduser()
                if not path.is_absolute():
                    path = data_root / path
                normalized = os.path.normpath(str(path))
                identity = os.path.normcase(normalized)
                if identity in seen_game_paths:
                    continue
                seen_game_paths.add(identity)
                try:
                    available = path.is_dir()
                except OSError:
                    available = False
                game_paths.append({
                    "path": normalized,
                    "recursive": recursive,
                    "available": available,
                })

    return {
        "root": str(root) if root is not None else "",
        "config_path": str(ini_path) if ini_path is not None else "",
        "config_available": bool(ini_path and settings),
        "settings": settings,
        "paths": paths,
        "game_cache_path": str(
            (root.parent if root.name.casefold() == "inis" else root)
            / "cache" / "gamelist.cache"
        ) if root is not None else "",
        "game_paths": game_paths,
        "game_settings": game_settings,
        "game_settings_truncated": game_settings_truncated,
        "config_roots": [str(path) for path in roots],
        "executables": [str(path) for path in executable_candidates],
    }


def auto_detect_pcsx2(selected_path: str = "") -> str:
    """
    Return the path of the first existing PCSX2 config directory found, or
    ``""`` if none can be found on this machine.

    The function probes all known platform-specific candidate locations:

    * **Windows**: ``%APPDATA%\\PCSX2``, ``%LOCALAPPDATA%\\PCSX2``,
      ``Documents\\PCSX2``, ``C:\\Program Files\\PCSX2``
    * **Linux Snap**: ``~/snap/pcsx2/current/.config/PCSX2``
    * **Linux Flatpak**: ``~/.var/app/net.pcsx2.PCSX2/config/PCSX2``
    * **Linux native/AppImage**: ``~/.config/PCSX2``, ``~/.local/share/PCSX2``
    * **Legacy wxWidgets**: ``~/.pcsx2``
    * **macOS**: ``~/Library/Application Support/PCSX2``

    The candidate that contains a ``bios/``, ``textures/``, ``cheats/``, or
    ``covers/`` subdirectory is preferred over a plain-existence match.
    """
    if selected_path:
        discovery = discover_pcsx2(selected_path)
        if discovery["root"]:
            return str(discovery["root"])
    candidates = _candidate_paths()
    scored: List[tuple[int, Path]] = []

    for c in candidates:
        if not c.exists():
            continue
        # Score by how many recognisable PCSX2 sub-folders are present
        score = sum(
            1 for sub in ("bios", "textures", "cheats", "covers", "memcards", "inis")
            if (c / sub).exists()
        )
        scored.append((score, c))

    if not scored:
        discovery = discover_pcsx2()
        return str(discovery["root"])

    # Return the candidate with the highest score (most PCSX2 sub-dirs)
    scored.sort(key=lambda x: x[0], reverse=True)
    return str(scored[0][1])


def find_pcsx2_config_dirs() -> List[str]:
    """Return existing standard PCSX2 configuration roots without modifying them."""
    found = []
    seen = set()
    candidates = list(_candidate_paths())
    candidates.extend(
        executable.parent for executable in _pcsx2_executable_candidates()
        if _is_portable_install(executable.parent) or _configuration_ini(executable.parent)
    )
    for candidate in candidates:
        try:
            if not candidate.is_dir():
                continue
            identity = str(candidate.resolve())
        except OSError:
            continue
        if identity not in seen:
            seen.add(identity)
            found.append(str(candidate))
    return found


def _configured_folder_paths(
    pcsx2_root: Path,
    settings: Optional[Dict[str, Dict[str, str]]] = None,
) -> Dict[str, str]:
    """Read configured PCSX2 folder overrides without creating or probing targets."""
    data_root = pcsx2_root.parent if pcsx2_root.name.casefold() == "inis" else pcsx2_root
    if settings is None:
        _ini_path, settings, _game_lists = _read_pcsx2_settings(pcsx2_root)
    folders = settings.get("Folders", {})
    if not folders:
        return {}

    configured = {
        "textures_path": ("textures",),
        "pnach_path": ("patches",),
        "cover_art_path": ("covers",),
        "memcards_path": ("memorycards",),
        "cheats_path": ("cheats",),
        "bios_path": ("bios",),
        "snapshots_path": ("snapshots",),
        "savestates_path": ("savestates",),
        "logs_path": ("logs",),
        "gamesettings_path": ("gamesettings",),
        "resources_path": ("resources",),
        "user_resources_path": ("userresources",),
        "cache_path": ("cache",),
        "input_profiles_path": ("inputprofiles",),
        "videos_path": ("videos",),
    }
    folder_values = {key.casefold(): value.strip() for key, value in folders.items()}
    result = {}
    for output_key, setting_keys in configured.items():
        value = next((folder_values.get(key, "") for key in setting_keys
                      if folder_values.get(key, "")), "")
        if not value:
            continue
        path = Path(os.path.expandvars(value)).expanduser()
        if not path.is_absolute():
            path = data_root / path
        result[output_key] = os.path.normpath(str(path))
    return result


def detect_pcsx2_subfolders(pcsx2_root: str) -> Dict[str, str]:
    """
    Given a PCSX2 root directory, return relevant folder paths.

    Keys returned:
        ``textures_path``, ``pnach_path``, ``cover_art_path``,
        ``memcards_path``, ``cheats_path``, ``partial_textures_path``

    Existing PCSX2.ini folder overrides take precedence. Missing or malformed
    settings fall back to existing sub-folder inference and canonical defaults.
    This discovery is read-only; it never creates the root or configured paths.
    """
    root = Path(pcsx2_root)
    configured_paths = _configured_folder_paths(root)
    folder_root = root.parent if root.name.casefold() == "inis" else root
    # Map config-attribute → list of candidate sub-folder names in priority order
    folder_candidates: Dict[str, List[str]] = {
        "textures_path":         ["textures", "Textures"],
        "pnach_path":            ["cheats", "Cheats", "patches", "Patches"],
        "cover_art_path":        ["covers", "Covers", "cover art"],
        "memcards_path":         ["memcards", "MemoryCards"],
        "partial_textures_path": ["textures", "Textures"],  # same root, sub-structured by serial
    }

    try:
        actual_names = {entry.name for entry in root.iterdir()}
    except OSError:
        actual_names = set()

    result: Dict[str, str] = {}
    for key, names in folder_candidates.items():
        if key in configured_paths:
            result[key] = configured_paths[key]
            continue
        found = ""
        for name in names:
            p = folder_root / name
            if p.exists():
                # On case-insensitive filesystems, exists() can match a
                # differently cased name; return the directory's real spelling.
                actual = name if name in actual_names else next(
                    (entry for entry in sorted(actual_names)
                     if entry.casefold() == name.casefold()),
                    name,
                )
                found = str(folder_root / actual)
                break
        if not found:
            # Use the first (canonical) name as the default even if it doesn't exist
            found = str(folder_root / names[0])
        result[key] = found

    result.update({
        key: value for key, value in configured_paths.items()
        if key not in result
    })
    result["partial_textures_path"] = configured_paths.get(
        "textures_path", result["textures_path"],
    )
    result["cheats_path"] = configured_paths.get(
        "cheats_path", result["pnach_path"],
    )

    return result


# ---------------------------------------------------------------------------
# Directory scaffolding
# ---------------------------------------------------------------------------

def create_pcsx2_directories(pcsx2_root: str) -> List[str]:
    """
    Create the standard PCSX2 sub-folder tree under *pcsx2_root*.

    Only creates missing directories; existing ones are left untouched.
    Returns a list of paths that were newly created.

    This is called during automatic setup when the user opts to let PS2 Mod
    Manager configure their PCSX2 folder structure.
    """
    root = Path(pcsx2_root)
    root.mkdir(parents=True, exist_ok=True)

    created: List[str] = []
    for folder in PCSX2_HIERARCHY:
        p = root / folder
        if not p.exists():
            p.mkdir(parents=True, exist_ok=True)
            created.append(str(p))

    return created


def ensure_texture_game_dirs(textures_root: str, serial: str) -> Dict[str, str]:
    """
    Create (if missing) the per-game texture sub-folders for *serial*::

        <textures_root>/<serial>/replacements/
        <textures_root>/<serial>/dumps/

    Returns a dict with keys ``"replacements"`` and ``"dumps"`` pointing to
    the created/existing paths.
    """
    base = Path(textures_root) / serial
    result: Dict[str, str] = {}
    for sub in TEXTURE_GAME_SUBFOLDERS:
        p = base / sub
        p.mkdir(parents=True, exist_ok=True)
        result[sub] = str(p)
    return result
