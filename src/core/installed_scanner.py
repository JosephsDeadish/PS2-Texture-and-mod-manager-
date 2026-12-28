"""Installed-content scanner for PS2 Mod Manager.

This module detects content (texture packs, PNACH patches, cheats, cover art,
and memory-card saves) that already exists inside the PCSX2 directory tree but
was *not* installed through PS2 Mod Manager. Such items can be registered in
place without treating their files as manager-owned deployments.

Typical PCSX2 layout handled by this module::

    <pcsx2_root>/
    ├── cheats/            ← .pnach files not tracked by the manager
    ├── cheats_ws/         ← widescreen .pnach files
    ├── covers/            ← cover-art images (SERIAL.png)
    ├── memcards/          ← memory-card files (.ps2 / .mcd)
    └── textures/
        └── <SERIAL>/
            └── replacements/   ← texture-pack files

Public API::

    from src.core.installed_scanner import (
        UnmanagedItem,
        scan_all,
        scan_pnach,
        scan_cheats,
        scan_cover_art,
        scan_textures,
    )

    items = scan_all(config)
    for item in items:
        print(item.item_type, item.name, item.path)
"""

from __future__ import annotations

import logging
import os
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import List, Optional, Set

from src.models.mod import ModType
from src.core.scan_diagnostics import (
    ScanCancelled,
    ScanDiagnostics,
    check_cancelled,
    directory_available,
)

logger = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

#: Matches PS2 disc serials in the form XX(X)-NNNNN, case-insensitive.
_PS2_SERIAL_RE = re.compile(r'^[A-Z]{2,4}-\d{3,5}$', re.IGNORECASE)

#: PNACH extension match; identity is parsed separately so unknown files remain visible.
_PNACH_EXTENSION_RE = re.compile(r"\.pnach$", re.IGNORECASE)


def _is_ps2_serial(name: str) -> bool:
    return bool(_PS2_SERIAL_RE.match(name))


def _dir_size_and_count(path: Path):
    """Return ``(total_bytes, file_count)`` for all files under *path*."""
    total = 0
    count = 0
    try:
        for root, _dirs, files in os.walk(path):
            for fname in files:
                try:
                    total += (Path(root) / fname).stat().st_size
                    count += 1
                except OSError as exc:
                    logger.warning(
                        "Could not stat installed file %s: %s",
                        Path(root) / fname,
                        exc,
                    )
    except PermissionError as exc:
        logger.warning("Could not read files under %s: %s", path, exc)
    return total, count


def _file_size(path: Path, on_error=None) -> int:
    try:
        return path.stat().st_size
    except OSError as exc:
        logger.warning("Could not stat installed file %s: %s", path, exc)
        if on_error:
            on_error(f"Could not stat installed file {path}: {exc}")
        return 0


def _scan_directory(path, label, on_error, cancel_event=None):
    def report(message):
        logger.warning("Could not scan installed %s directory: not a directory or inaccessible: %s", label, message)
        if on_error:
            on_error(message)

    if not directory_available(path, report):
        return []
    files = []
    try:
        for item in path.iterdir():
            check_cancelled(cancel_event)
            files.append(item)
    except OSError as exc:
        report(f"{path}: {exc}")
    return sorted(files)


def _is_file(path, on_error):
    import stat
    try:
        return stat.S_ISREG(path.stat().st_mode)
    except OSError as exc:
        logger.warning("Could not inspect installed file %s: %s", path, exc)
        if on_error:
            on_error(f"Could not inspect {path}: {exc}")
        return False


def _size_label(size_bytes: int) -> str:
    b = size_bytes
    if b < 1024:
        return f"{b} B"
    if b < 1024 ** 2:
        return f"{b / 1024:.1f} KB"
    if b < 1024 ** 3:
        return f"{b / 1024 ** 2:.0f} MB"
    return f"{b / 1024 ** 3:.2f} GB"


def _game_title(serial: str) -> str:
    """Lookup game title for a serial, returns empty string if unknown."""
    try:
        from src.core.game_registry import lookup_game_title
        return lookup_game_title(serial.upper()) or ""
    except Exception as exc:
        logger.warning("Failed to look up game title for serial %s: %s", serial, exc)
        return ""


# ---------------------------------------------------------------------------
# Data class
# ---------------------------------------------------------------------------

@dataclass
class UnmanagedItem:
    """A pre-existing PCSX2 content item that is not tracked by the mod manager.

    Attributes
    ----------
    item_type:
        The :class:`~src.models.mod.ModType` that best describes this item.
    name:
        A short human-readable label (e.g. filename, serial).
    path:
        Absolute path to the file or directory.
    size_bytes:
        Total size of the item in bytes.
    file_count:
        Number of files (1 for single-file items like PNACH / cover art).
    serial:
        PS2 disc serial associated with the item if known (e.g. ``"SLUS-20062"``).
    suggested_game:
        Game title suggested from the built-in game registry (may be empty).
    crc:
        For PNACH items: the 8-char hex CRC string when recognizable.
    diagnostic:
        Identity or parsing information that should remain visible to the user.
    catalogue_matches:
        Catalogue entry IDs that might correspond to this item (filled by the
        caller after a catalogue search — not populated by the scanner itself).
    """

    item_type: ModType
    name: str
    path: Path
    size_bytes: int = 0
    file_count: int = 1
    serial: str = ""
    suggested_game: str = ""
    crc: str = ""
    diagnostic: str = ""
    catalogue_matches: List[str] = field(default_factory=list)
    unmanaged_file: Optional[Path] = None

    @property
    def size_label(self) -> str:
        return _size_label(self.size_bytes)

    @property
    def type_label(self) -> str:
        _MAP = {
            ModType.TEXTURE_PACK: "Texture Pack",
            ModType.PNACH:        "PNACH Patch",
            ModType.CHEAT:        "Widescreen Patch",
            ModType.COVER_ART:    "Cover Art",
            ModType.SAVE_FILE:    "Memory Card Save",
        }
        return _MAP.get(self.item_type, self.item_type.value)


# ---------------------------------------------------------------------------
# Per-type scanners
# ---------------------------------------------------------------------------

def scan_pnach(
    pnach_path: str,
    managed_paths: Optional[Set[str]] = None,
    *,
    _on_error=None,
    cancel_event=None,
) -> List[UnmanagedItem]:
    """Scan a configured PNACH collection and retain files without known identity.

    Parameters
    ----------
    pnach_path:
        Path to PCSX2's ``cheats/`` directory.
    managed_paths:
        Set of absolute path strings already tracked by the mod database.
        These are excluded from results.

    Returns
    -------
    list[UnmanagedItem]
        One entry per unmanaged ``.pnach`` file, sorted by CRC.
    """
    if not pnach_path:
        return []
    root = Path(pnach_path)
    managed = {str(Path(p).resolve()) for p in (managed_paths or set())}
    results: List[UnmanagedItem] = []

    files = _scan_pnach_tree(root, "PNACH", _on_error, cancel_event)

    for f in files:
        check_cancelled(cancel_event)
        if not _PNACH_EXTENSION_RE.search(f.name):
            continue
        if not _is_file(f, _on_error):
            continue
        try:
            resolved = str(f.resolve())
        except (OSError, RuntimeError) as exc:
            if _on_error:
                _on_error(f"Could not resolve {f}: {exc}")
            logger.warning("Could not resolve installed file %s: %s", f, exc)
            continue
        if resolved in managed:
            continue

        from src.core.pnach import extract_game_crc, extract_game_serial, parse_pnach

        crc = extract_game_crc(str(f))
        serial = extract_game_serial(str(f))
        size_bytes = _file_size(f, _on_error)
        diagnostic_parts = []
        if not crc:
            diagnostic_parts.append(
                "No supported CRC was found in the filename; game compatibility is unknown."
            )
        if size_bytes > 1024 * 1024:
            diagnostic_parts.append("File exceeds the 1 MiB scan-parse limit; raw content is retained.")
        else:
            try:
                parsed = parse_pnach(str(f))
                if parsed.unsupported_lines:
                    diagnostic_parts.append(
                        f"{len(parsed.unsupported_lines)} unrecognized line(s) preserved for review."
                    )
            except ValueError as exc:
                diagnostic_parts.append(f"Could not parse file: {exc}")
        if serial and not _game_title(serial):
            diagnostic_parts.append("The filename serial is not in the local game registry.")
        results.append(UnmanagedItem(
            item_type=ModType.PNACH,
            name=f.name if crc else f"Unidentified PNACH · {f.name}",
            path=f,
            size_bytes=size_bytes,
            file_count=1,
            serial=serial,
            suggested_game=_game_title(serial) if serial else "",
            crc=crc,
            diagnostic=" ".join(diagnostic_parts),
        ))

    return sorted(results, key=lambda item: (item.crc, item.name.casefold()))


def scan_cheats(
    cheats_path: str,
    managed_paths: Optional[Set[str]] = None,
    *,
    _on_error=None,
    cancel_event=None,
) -> List[UnmanagedItem]:
    """Scan *cheats_path* (PCSX2 ``cheats_ws/`` folder) for unmanaged widescreen/cheat
    ``.pnach`` files.

    Unknown and malformed ``.pnach`` files are retained with diagnostics.

    Parameters
    ----------
    cheats_path:
        Path to PCSX2's ``cheats_ws/`` directory (or alternate cheats folder).
    managed_paths:
        Set of absolute path strings already tracked by the mod database.

    Returns
    -------
    list[UnmanagedItem]
        One entry per unmanaged widescreen ``.pnach`` file, sorted by CRC.
    """
    if not cheats_path:
        return []
    root = Path(cheats_path)
    managed = {str(Path(p).resolve()) for p in (managed_paths or set())}
    results: List[UnmanagedItem] = []

    files = _scan_pnach_tree(root, "cheats", _on_error, cancel_event)

    for f in files:
        check_cancelled(cancel_event)
        if not _PNACH_EXTENSION_RE.search(f.name):
            continue
        if not _is_file(f, _on_error):
            continue
        try:
            resolved = str(f.resolve())
        except (OSError, RuntimeError) as exc:
            if _on_error:
                _on_error(f"Could not resolve {f}: {exc}")
            logger.warning("Could not resolve installed file %s: %s", f, exc)
            continue
        if resolved in managed:
            continue

        from src.core.pnach import extract_game_crc, extract_game_serial, parse_pnach

        crc = extract_game_crc(str(f))
        serial = extract_game_serial(str(f))
        size_bytes = _file_size(f, _on_error)
        diagnostic_parts = []
        if not crc:
            diagnostic_parts.append(
                "No supported CRC was found in the filename; game compatibility is unknown."
            )
        if size_bytes > 1024 * 1024:
            diagnostic_parts.append("File exceeds the 1 MiB scan-parse limit; raw content is retained.")
        else:
            try:
                parsed = parse_pnach(str(f))
                if parsed.unsupported_lines:
                    diagnostic_parts.append(
                        f"{len(parsed.unsupported_lines)} unrecognized line(s) preserved for review."
                    )
            except ValueError as exc:
                diagnostic_parts.append(f"Could not parse file: {exc}")
        if serial and not _game_title(serial):
            diagnostic_parts.append("The filename serial is not in the local game registry.")
        results.append(UnmanagedItem(
            item_type=ModType.CHEAT,
            name=f.name if crc else f"Unidentified PNACH · {f.name}",
            path=f,
            size_bytes=size_bytes,
            file_count=1,
            serial=serial,
            suggested_game=_game_title(serial) if serial else "",
            crc=crc,
            diagnostic=" ".join(diagnostic_parts),
        ))

    return sorted(results, key=lambda item: (item.crc, item.name.casefold()))


def _scan_pnach_tree(root: Path, label: str, on_error, cancel_event=None) -> List[Path]:
    """Collect PNACH candidates recursively without traversing directory symlinks."""
    first_level = _scan_directory(root, label, on_error, cancel_event)
    files: List[Path] = []
    pending: List[Path] = []
    for path in first_level:
        check_cancelled(cancel_event)
        try:
            if path.is_symlink():
                continue
            if path.is_dir():
                pending.append(path)
            else:
                files.append(path)
        except OSError as exc:
            if on_error:
                on_error(f"Could not inspect {path}: {exc}")
            logger.warning("Could not inspect PNACH candidate %s: %s", path, exc)
    while pending:
        directory = pending.pop()
        for path in _scan_directory(directory, label, on_error, cancel_event):
            check_cancelled(cancel_event)
            try:
                if path.is_symlink():
                    continue
                if path.is_dir():
                    pending.append(path)
                else:
                    files.append(path)
            except OSError as exc:
                if on_error:
                    on_error(f"Could not inspect {path}: {exc}")
                logger.warning("Could not inspect PNACH candidate %s: %s", path, exc)
    return sorted(files, key=lambda path: str(path).casefold())


def scan_cover_art(
    cover_art_path: str,
    managed_paths: Optional[Set[str]] = None,
    *,
    _on_error=None,
    cancel_event=None,
) -> List[UnmanagedItem]:
    """Scan *cover_art_path* (PCSX2 ``covers/`` folder) for unmanaged cover images.

    PCSX2 stores cover art as ``<SERIAL>.png`` (or ``.jpg`` / ``.jpeg``).
    Only files whose base name matches a PS2 serial are returned.

    Parameters
    ----------
    cover_art_path:
        Path to PCSX2's ``covers/`` directory.
    managed_paths:
        Set of absolute path strings already tracked by the mod database.

    Returns
    -------
    list[UnmanagedItem]
        One entry per unmanaged cover image, sorted by serial.
    """
    if not cover_art_path:
        return []
    root = Path(cover_art_path)
    managed = {str(Path(p).resolve()) for p in (managed_paths or set())}
    results: List[UnmanagedItem] = []

    files = _scan_directory(root, "cover art", _on_error, cancel_event)

    for f in files:
        check_cancelled(cancel_event)
        if f.suffix.lower() not in {".png", ".jpg", ".jpeg"}:
            continue
        serial = f.stem.upper()
        if not _is_ps2_serial(serial):
            continue
        if not _is_file(f, _on_error):
            continue
        try:
            resolved = str(f.resolve())
        except (OSError, RuntimeError) as exc:
            if _on_error:
                _on_error(f"Could not resolve {f}: {exc}")
            logger.warning("Could not resolve installed file %s: %s", f, exc)
            continue
        if resolved in managed:
            continue

        suggested = _game_title(serial)
        results.append(UnmanagedItem(
            item_type=ModType.COVER_ART,
            name=f.name,
            path=f,
            size_bytes=_file_size(f, _on_error),
            file_count=1,
            serial=serial,
            suggested_game=suggested,
        ))

    return results


def scan_textures(
    textures_path: str,
    managed_paths: Optional[Set[str]] = None,
    *,
    lightweight: bool = False,
    _on_error=None,
    cancel_event=None,
) -> List[UnmanagedItem]:
    """Scan *textures_path* for unmanaged texture packs.

    Delegates to :func:`~src.core.texture_scanner.scan_unmanaged_texture_packs`
    and converts results to :class:`UnmanagedItem` objects.

    Parameters
    ----------
    textures_path:
        Path to PCSX2's ``textures/`` directory.
    managed_paths:
        Set of absolute path strings already tracked by the mod database.

    Returns
    -------
    list[UnmanagedItem]
        One entry per unmanaged texture pack directory, sorted by serial.
    """
    from src.core.texture_scanner import scan_unmanaged_texture_packs
    packs = scan_unmanaged_texture_packs(
        textures_path, managed_paths, lightweight=lightweight,
        _on_error=_on_error, cancel_event=cancel_event,
    )
    results: List[UnmanagedItem] = []
    for pack in packs:
        check_cancelled(cancel_event)
        results.append(UnmanagedItem(
            item_type=ModType.TEXTURE_PACK,
            name=f"{pack.serial} Texture Pack",
            path=pack.path,
            size_bytes=pack.size_bytes,
            file_count=pack.file_count,
            serial=pack.serial,
            suggested_game=pack.suggested_game,
            unmanaged_file=pack.unmanaged_file,
        ))
    return results


def scan_all(config, managed_paths: Optional[Set[str]] = None, *, lightweight: bool = False,
             diagnostics: Optional[ScanDiagnostics] = None, cancel_event=None) -> List[UnmanagedItem]:
    """Scan all PCSX2 content directories for unmanaged items.

    Runs all individual scanners (:func:`scan_textures`, :func:`scan_pnach`,
    :func:`scan_cheats`, :func:`scan_cover_art`) and returns a combined list
    sorted by type then name.

    Parameters
    ----------
    config:
        An :class:`~src.models.mod.AppConfig` instance (or any object with the
        attributes ``textures_path``, ``pnach_path``, ``cheats_path``,
        ``cover_art_path``).
    managed_paths:
        Set of absolute path strings already tracked by the mod database.
        Pass ``None`` to return every unmanaged item found.
    diagnostics:
        Optional :class:`ScanDiagnostics` instance to receive bounded failure
        details. Unconfigured paths are skipped; configured unavailable paths
        and encountered I/O failures are reported.

    Returns
    -------
    list[UnmanagedItem]
        All unmanaged items across all scan types.
    """
    results: List[UnmanagedItem] = []

    textures_path = getattr(config, "textures_path", "") or ""
    pnach_path    = getattr(config, "pnach_path", "")    or ""
    cheats_path   = getattr(config, "cheats_path", "")   or ""
    cover_art_path = getattr(config, "cover_art_path", "") or ""

    def _extend_scan(label: str, scanner, *args, **kwargs) -> None:
        def report(message):
            if diagnostics is not None:
                diagnostics.add(label, message)

        try:
            check_cancelled(cancel_event)
            kwargs["cancel_event"] = cancel_event
            results.extend(scanner(*args, _on_error=report, **kwargs))
        except ScanCancelled:
            raise
        except Exception as exc:
            logger.warning("Could not scan unmanaged %s: %s", label, exc)
            report(str(exc))

    _extend_scan(
        "texture packs", scan_textures, textures_path, managed_paths,
        lightweight=lightweight,
    )
    _extend_scan("PNACH files", scan_pnach, pnach_path, managed_paths)
    _extend_scan("cheats", scan_cheats, cheats_path, managed_paths)
    _extend_scan("cover art", scan_cover_art, cover_art_path, managed_paths)

    return results


# ---------------------------------------------------------------------------
# Catalogue matching helper
# ---------------------------------------------------------------------------

def find_catalogue_matches(
    item: UnmanagedItem,
    catalogue: list,
    *,
    limit: int = 5,
) -> List[dict]:
    """Return up to *limit* catalogue entries that could match *item*.

    Matching is done by comparing the item's serial and/or game title against
    catalogue entry ``game_serial`` and ``game`` fields.  Results are sorted by
    relevance (serial match first, then name substring match).

    Parameters
    ----------
    item:
        The unmanaged item to find matches for.
    catalogue:
        Full catalogue list (list of entry dicts), e.g. from
        :data:`src.core.catalogue_loader.CATALOGUE`.
    limit:
        Maximum number of matches to return.

    Returns
    -------
    list[dict]
        Matching catalogue entry dicts, most relevant first.
    """
    serial_upper = item.serial.upper() if item.serial else ""
    game_lower   = item.suggested_game.lower() if item.suggested_game else ""

    by_serial: List[dict] = []
    by_game:   List[dict] = []

    for entry in catalogue:
        # Only consider same type
        if entry.get("type") and entry["type"] != item.item_type:
            continue
        entry_serial = str(entry.get("game_serial", "")).upper()
        entry_game   = str(entry.get("game", "")).lower()

        if serial_upper and entry_serial == serial_upper:
            by_serial.append(entry)
        elif game_lower and game_lower in entry_game:
            by_game.append(entry)

    combined: List[dict] = []
    seen: set = set()
    for e in by_serial + by_game:
        eid = e.get("id")
        if eid and eid not in seen:
            seen.add(eid)
            combined.append(e)
        if len(combined) >= limit:
            break

    return combined
