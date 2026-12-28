"""Game library scanner — discovers PS2 ROM/ISO/CHD files on disk.

Scans a user-configured folder for PS2 disc image files and attempts to
identify them from a current PCSX2 game-list cache or their filenames. The result is used
throughout the application to:

* Filter the mod browser to show only mods compatible with owned games.
* Auto-suggest a game serial when importing a mod.
* Display a summary of the user's game collection.

Supported file extensions::

    .iso   — raw ISO 9660 disc image (most common)
    .chd   — Compressed Hunks of Data (MAME/PCSX2 format)
    .bin   — raw binary disc image (often paired with .cue)
    .img   — raw disc image
    .mdf   — Media Disc Image (paired with .mds)
    .nrg   — Nero Burning ROM image
    .cso   — Compressed ISO (PSP-style; sometimes used for PS2)
    .gz    — gzip-compressed ISO

Public API::

    from src.core.game_library import scan_library, GameEntry

    games = scan_library("/path/to/roms")
    for g in games:
        print(g.serial, g.title, g.path)
"""

from __future__ import annotations

import logging
import os
import re
import struct
from dataclasses import dataclass, field
from pathlib import Path
from typing import Dict, List, Optional

from src.core.game_registry import detect_game_serial, serial_to_display

log = logging.getLogger(__name__)

# PCSX2 GameList.cpp gamelist.cache format, version 34.
_PCSX2_CACHE_HEADER = (0x45434C47, 34)
_CACHE_LIMIT = 64 * 1024 * 1024
_CACHE_STRING_LIMIT = 64 * 1024
_CACHE_SERIAL = re.compile(r"[A-Z]{4}-\d{5}\Z")


def _cache_path_key(path: str) -> str:
    return os.path.normcase(os.path.abspath(os.path.normpath(path)))


def pcsx2_game_cache_path(pcsx2_root: str) -> str:
    """Return the PCSX2 game-list cache resolved by shared discovery."""
    root = str(pcsx2_root or "").strip()
    if not root:
        return ""
    try:
        from src.core.pcsx2_layout import discover_pcsx2
        discovered = discover_pcsx2(root).get("game_cache_path", "")
        if isinstance(discovered, str) and discovered:
            return discovered
    except (ImportError, OSError, TypeError, ValueError):
        log.debug("Could not resolve PCSX2 game cache through shared discovery")
    return str(Path(root) / "cache" / "gamelist.cache")


def _load_pcsx2_game_cache(path: str) -> dict:
    """Read supported PCSX2 cache records without modifying the emulator's cache."""
    if not path:
        return {}
    try:
        with open(path, "rb") as stream:
            data = stream.read(_CACHE_LIMIT + 1)
        if len(data) > _CACHE_LIMIT or len(data) < 8:
            raise ValueError("invalid or oversized cache")
        if struct.unpack_from("<II", data) != _PCSX2_CACHE_HEADER:
            raise ValueError("unsupported PCSX2 game cache version")
        position = 8
        records = {}
        ambiguous = set()

        def read_string():
            nonlocal position
            if position + 4 > len(data):
                raise ValueError("truncated string length")
            length = struct.unpack_from("<I", data, position)[0]
            position += 4
            if length > _CACHE_STRING_LIMIT or position + length > len(data):
                raise ValueError("invalid string length")
            value = data[position:position + length].decode("utf-8")
            position += length
            return value

        while position < len(data):
            image_path, serial, title, _sort_title, english_title = (
                read_string() for _ in range(5)
            )
            if position + 23 > len(data):
                raise ValueError("truncated game record")
            kind, _region, _size, modified, crc, _rating = struct.unpack_from(
                "<BBQQIB", data, position
            )
            position += 23
            if kind != 0 or not image_path or not os.path.isabs(image_path) or not _CACHE_SERIAL.fullmatch(serial):
                continue
            key = (_cache_path_key(image_path), modified)
            value = (serial, title or english_title, modified, crc)
            if key in records and records[key] != value:
                ambiguous.add(key)
            else:
                records[key] = value
        for key in ambiguous:
            records.pop(key, None)
        return records
    except FileNotFoundError:
        return {}
    except (OSError, UnicodeError, ValueError, struct.error) as exc:
        log.warning("Could not use PCSX2 game cache %s: %s", path, exc)
        return {}

# Lazy-loaded serial database singleton used to resolve CRCs for each
# detected game serial.  Imported here to avoid a circular import at module
# level (game_registry ← game_library ← serial_validator is safe because
# serial_validator does *not* import game_library).
_sdb = None


def _get_sdb():
    global _sdb
    if _sdb is None:
        from src.core.serial_validator import SerialDatabase
        _sdb = SerialDatabase()
    return _sdb

# ---------------------------------------------------------------------------
# Supported disc-image extensions (lower-case, with leading dot)
# ---------------------------------------------------------------------------

GAME_EXTENSIONS: frozenset = frozenset({
    ".iso",
    ".chd",
    ".bin",
    ".img",
    ".mdf",
    ".nrg",
    ".cso",
    ".gz",
})


# ---------------------------------------------------------------------------
# Data class
# ---------------------------------------------------------------------------

@dataclass
class GameEntry:
    """A single discovered PS2 disc image file."""

    #: Absolute path to the file.
    path: str

    #: Filename without parent directory (convenience attribute).
    filename: str

    #: Detected PS2 serial (e.g. ``"SLUS-20062"``), or empty string if unknown.
    serial: str

    #: Human-readable title from the local registry, or empty string if unknown.
    title: str

    #: File size in bytes.
    size_bytes: int = 0

    #: Known CRCs for this game, looked up from the serial database.
    #: An empty list means the serial was not found in the DB or no CRCs
    #: are recorded for this game.
    crcs: List[str] = field(default_factory=list)

    #: Source of the serial, or an explanation when identity is unavailable.
    identity_source: str = ""

    #: All verified disc-image paths grouped into this serial's library record.
    disc_paths: List[str] = field(default_factory=list, compare=False)

    #: CRCs read from the matching PCSX2 cache entry, when present.
    detected_crcs: List[str] = field(default_factory=list, compare=False)

    #: Library favorite flag restored from UI configuration, not the PCSX2 cache.
    favorite: bool = field(default=False, compare=False)

    @property
    def display_name(self) -> str:
        """Return a title-first label, falling back only when metadata is absent."""
        if self.title:
            return self.title
        if self.serial:
            return self.serial
        return self.filename

    @property
    def extension(self) -> str:
        return Path(self.path).suffix.lower()

    @property
    def disc_type(self) -> str:
        """Return the disc image format as an upper-case string.

        Common values: ``"ISO"``, ``"CHD"``, ``"BIN"``, ``"IMG"``, ``"MDF"``,
        ``"NRG"``, ``"CSO"``, ``"GZ"``.  Falls back to the extension without
        the leading dot (upper-cased) for any other extension.

        Examples::

            GameEntry(path="/roms/game.iso", ...).disc_type  # "ISO"
            GameEntry(path="/roms/game.chd", ...).disc_type  # "CHD"
        """
        _EXT_MAP = {
            ".iso": "ISO", ".chd": "CHD", ".bin": "BIN",
            ".img": "IMG", ".mdf": "MDF", ".nrg": "NRG",
            ".cso": "CSO", ".gz":  "GZ",
        }
        ext = self.extension
        return _EXT_MAP.get(ext, ext.lstrip(".").upper() or "Unknown")

    @property
    def region(self) -> str:
        """Return the region derived from the detected serial prefix.

        Returns one of ``"NTSC-U"``, ``"PAL"``, ``"NTSC-J"``, ``"NTSC-K"``,
        ``"Asia"``, or an empty string when the serial is missing/unknown.

        Examples::

            GameEntry(serial="SLUS-20062", ...).region  # "NTSC-U"
            GameEntry(serial="SLES-50000", ...).region  # "PAL"
            GameEntry(serial="SLPS-25000", ...).region  # "NTSC-J"
        """
        from src.core.game_registry import serial_to_region
        return serial_to_region(self.serial)


# ---------------------------------------------------------------------------
# Scanner
# ---------------------------------------------------------------------------

def scan_library(
    directory: str,
    *,
    recursive: bool = False,
    strict: bool = False,
    pcsx2_cache_path: str = "",
) -> List[GameEntry]:
    """Scan *directory* for PS2 disc image files and return a list of
    :class:`GameEntry` objects sorted by display name.

    Parameters
    ----------
    directory:
        Path to the folder containing ROM/ISO/CHD files.
    recursive:
        When *True*, descend into sub-directories.  Defaults to *False*
        because most users keep all ISOs in a single flat folder.
    strict:
        Raise folder traversal errors instead of treating unreadable or missing
        folders as empty. Metadata lookup failures remain recoverable.
    pcsx2_cache_path:
        Optional path to PCSX2's version-34 gamelist.cache. Only exact image
        paths with matching modification times are used.

    Returns
    -------
    list[GameEntry]
        Discovered entries, sorted by :attr:`GameEntry.display_name`.
        An empty list is returned if *directory* does not exist or is empty.
    """
    root = Path(directory)
    if not root.is_dir():
        log.warning("game_library: directory not found: %s", directory)
        if strict:
            raise FileNotFoundError(f"Game library folder not found: {directory}")
        return []

    entries: List[GameEntry] = []
    seen_paths: set = set()
    cached_games = _load_pcsx2_game_cache(pcsx2_cache_path)

    def _walk_with_errors(root_dir: str):
        def _onerror(exc: OSError) -> None:
            log.warning("Could not scan game library folder %s: %s", exc.filename or root_dir, exc)
            if strict:
                raise exc

        yield from os.walk(root_dir, onerror=_onerror)

    walk_fn = _walk_with_errors if recursive else lambda path: _flat_walk(path, strict=strict)
    for dirpath, _dirs, filenames in walk_fn(str(root)):
        for fname in filenames:
            ext = Path(fname).suffix.lower()
            if ext not in GAME_EXTENSIONS:
                continue

            full = str(Path(dirpath) / fname)
            if full in seen_paths:
                continue
            seen_paths.add(full)

            try:
                image_stat = Path(full).stat()
                size = image_stat.st_size
            except OSError as exc:
                log.warning("Could not determine file size for %s: %s", full, exc)
                image_stat = None
                size = 0

            cached = cached_games.get((_cache_path_key(full), int(image_stat.st_mtime))) if image_stat else None
            try:
                serial = cached[0] if cached else detect_game_serial(fname)
                if not serial:
                    serial = detect_game_serial(full)
            except Exception as exc:
                log.warning("Failed to detect game serial for %s: %s", full, exc)
                serial = ""

            identity_source = (
                "PCSX2 game cache" if cached else
                "Filename or directory" if serial else
                "Unidentified: PCSX2 cache has no current identity for this image."
            )
            title = cached[1].strip() if cached and isinstance(cached[1], str) else ""
            detected_crcs = []
            if cached and isinstance(cached[3], int) and cached[3]:
                detected_crcs.append(f"{cached[3]:08X}")
            crcs: List[str] = []
            if serial:
                try:
                    display = serial_to_display(serial)
                except Exception as exc:
                    log.warning("Failed to resolve game title for %s: %s", serial, exc)
                    display = serial
                # serial_to_display returns "SERIAL — Title" or just "SERIAL"
                if not title and " — " in display:
                    title = display.split(" — ", 1)[1]
                try:
                    crcs = _get_sdb().crcs_for_serial(serial)
                except Exception as exc:
                    log.warning("Failed to resolve CRCs for %s (%s): %s", serial, full, exc)
                    crcs = []

            entries.append(GameEntry(
                path=full,
                filename=fname,
                serial=serial,
                title=title,
                size_bytes=size,
                crcs=crcs,
                identity_source=identity_source,
                disc_paths=[full],
                detected_crcs=detected_crcs,
            ))

    entries.sort(key=lambda e: (
        e.display_name.casefold(), e.serial.casefold(), e.path.casefold(),
    ))
    log.debug("game_library: found %d file(s) in %s", len(entries), directory)
    return entries


def get_library_serials(directory: str) -> frozenset:
    """Return a frozenset of all detected serials in *directory*.

    Serials are upper-cased and normalised (dash separator).
    Empty-string serials (undetected) are excluded.
    """
    return frozenset(
        e.serial.upper()
        for e in scan_library(directory)
        if e.serial
    )


# ---------------------------------------------------------------------------
# Internal helpers
# ---------------------------------------------------------------------------

def _flat_walk(root: str, *, strict: bool = False):
    """Yield a single ``(dirpath, dirs, files)`` tuple for the top-level
    directory only — equivalent to ``os.walk`` with depth=1."""
    p = Path(root)
    try:
        names = list(os.scandir(root))
    except OSError as exc:
        log.warning("Could not scan game library folder %s: %s", root, exc)
        if strict:
            raise
        return
    files = []
    dirs = []
    for entry in names:
        try:
            if entry.is_file(follow_symlinks=True):
                files.append(entry.name)
            elif entry.is_dir(follow_symlinks=True):
                dirs.append(entry.name)
        except OSError as exc:
            log.warning("Could not inspect game library entry %s: %s", entry.path, exc)
            if strict:
                raise
    yield str(p), dirs, files
