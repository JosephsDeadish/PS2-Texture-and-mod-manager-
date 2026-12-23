"""Backup and restore utilities for PS2 Mod Manager.

Creates timestamped ZIP archives of the PCSX2 managed data directories
(PNACH cheats, cover art, texture packs) and restores from those archives.

Backups are stored in a ``backups/`` sub-folder next to the application
executable (the same root as ``user_catalogue/``).

Public API::

    from src.core.backup_manager import (
        BackupEntry,
        get_backup_dir,
        create_backup,
        list_backups,
        preview_restore,
        restore_backup,
        list_restore_snapshots,
        discover_restore_snapshots,
        inspect_restore_snapshot,
        recover_restore_snapshot,
        delete_backup,
    )

    entry = create_backup(config, note="before big update")
    print(entry.label, entry.size_label)

    for e in list_backups(config):
        print(e.created_at, e.label)

    restore_backup(entry, config)

    # Recovery requires the original archive and configuration.
    delete_backup(entry)
"""

from __future__ import annotations

import logging
import datetime
import errno
import hashlib
import json
import os
import secrets
import shutil
import stat
import sys
import tempfile
import zipfile
from dataclasses import dataclass, field
from pathlib import Path
from typing import List

logger = logging.getLogger(__name__)

# Sub-directory name (relative to the exe directory) used for all archives.
BACKUP_SUBDIR = "backups"
_BACKUP_MANIFEST_COMMENT = b"PS2ModManager backup manifest v1:"
_BACKUP_CONFIG_PATHS = ("pnach_path", "cheats_path", "cover_art_path", "textures_path")


class _BackupSourceChangedError(OSError):
    """A backup input changed identity or contents while being archived."""


# ---------------------------------------------------------------------------
# BackupEntry dataclass
# ---------------------------------------------------------------------------

@dataclass
class BackupEntry:
    """Metadata for a single backup archive.

    Attributes
    ----------
    path:
        Absolute path to the ``.zip`` archive on disk.
    label:
        Human-readable filename (``backup_YYYYMMDD_HHMMSS[_note].zip``).
    created_at:
        ISO-8601 timestamp string (seconds precision).
    size_bytes:
        Total *uncompressed* size of all archived files in bytes.
    note:
        Optional user note embedded in the archive filename.
    """

    path: str
    label: str
    created_at: str
    size_bytes: int
    note: str = ""
    file_count: int = 0
    failure_count: int = 0
    inspection_error: str = ""

    @property
    def size_label(self) -> str:
        """Human-readable size string (e.g. ``~12 MB``)."""
        mb = self.size_bytes / (1024 * 1024)
        if mb >= 1024:
            return f"~{mb / 1024:.1f} GB"
        if mb >= 1:
            return f"~{mb:.0f} MB"
        kb = self.size_bytes / 1024
        return f"~{kb:.0f} KB"


@dataclass
class RestoreReport:
    """Detailed outcome; legacy restore callers still receive an integer."""

    restored: int = 0
    failed: int = 0
    skipped: int = 0
    failed_paths: list[str] = field(default_factory=list)
    recovery_path: str = ""
    rolled_back: int = 0
    rollback_failures: list[str] = field(default_factory=list)


@dataclass
class RestorePreview:
    """Advisory counts of archive files and a bounded sample of paths."""

    mapped: int = 0
    overwrites: int = 0
    skipped: int = 0
    mapped_paths: list[str] = field(default_factory=list)
    overwrite_paths: list[str] = field(default_factory=list)
    skipped_paths: list[str] = field(default_factory=list)
    destination_conflicts: int = 0
    destination_conflict_paths: list[str] = field(default_factory=list)
    duplicate_destinations: int = 0
    duplicate_destination_paths: list[str] = field(default_factory=list)


@dataclass
class RestoreSnapshotDiagnostic:
    """Bounded, advisory inspection; not a recovery safety validation."""

    path: str
    date: str = "unknown"
    snapshot_type: str = "Restore recovery"
    status: str = ""
    affected_paths: list[str] = field(default_factory=list)
    preserved_files: list[str] = field(default_factory=list)


_SNAPSHOT_SCAN_LIMIT = 2000
_SNAPSHOT_LIMIT = 100
_SNAPSHOT_DETAIL_LIMIT = 50
_SNAPSHOT_MANIFEST_LIMIT = 1024 * 1024
_SNAPSHOT_TEXT_LIMIT = 1000


def list_restore_snapshots(config):
    """Return bounded read-only diagnostics and a listing warning, if any.

    Manifest data is untrusted and advisory; this does not verify that a
    snapshot can be recovered or inspect archive contents.
    """
    from src.core.config_manager import get_exe_dir

    directory = Path(get_exe_dir()) / BACKUP_SUBDIR
    snapshots = []
    warning = ""
    try:
        with os.scandir(directory) as entries:
            for index, entry in enumerate(entries):
                if index >= _SNAPSHOT_SCAN_LIMIT or len(snapshots) >= _SNAPSHOT_LIMIT:
                    warning = "Listing truncated; additional snapshots may exist."
                    break
                if not entry.name.startswith("restore-recovery-"):
                    continue
                path = Path(entry.path)
                item = RestoreSnapshotDiagnostic(path=str(path))
                snapshots.append(item)
                try:
                    info = entry.stat(follow_symlinks=False)
                    item.date = datetime.datetime.fromtimestamp(
                        info.st_mtime
                    ).astimezone().isoformat(timespec="seconds")
                    if not stat.S_ISDIR(info.st_mode):
                        item.status = "Not a plain directory; not inspected."
                        continue
                    _inspect_restore_snapshot(path, item)
                except (OSError, ValueError, OverflowError) as exc:
                    item.status = f"Cannot inspect snapshot: {exc}"
    except FileNotFoundError:
        pass
    except OSError as exc:
        warning = f"Cannot list recovery snapshots: {exc}"
    snapshots.sort(key=lambda item: (item.date, item.path), reverse=True)
    if not _supports_interrupted_restore_recovery():
        warning = (warning + "\n" if warning else "") + (
            "Guarded recovery is unsupported on this platform; snapshots remain "
            "available for manual inspection."
        )
    return snapshots, warning


def _list_preserved_snapshot_files(path):
    truncated = False
    preserved = []
    with os.scandir(path) as entries:
        for index, entry in enumerate(entries):
            if index >= _SNAPSHOT_SCAN_LIMIT:
                truncated = True
                break
            if entry.name.endswith(".backup"):
                if len(preserved) >= _SNAPSHOT_DETAIL_LIMIT:
                    truncated = True
                    break
                kind = "file" if entry.is_file(follow_symlinks=False) else "not a regular file"
                preserved.append(f"{entry.name[:_SNAPSHOT_TEXT_LIMIT]} ({kind})")
    return preserved, truncated


def _inspect_restore_snapshot(path, item):
    truncated = False
    try:
        item.preserved_files, truncated = _list_preserved_snapshot_files(path)
    except OSError as exc:
        item.status = f"Cannot list preserved files: {exc}"
        return
    try:
        manifest_path = path / "manifest.json"
        info = manifest_path.lstat()
        if not stat.S_ISREG(info.st_mode):
            raise ValueError("manifest is not a regular file")
        flags = (os.O_RDONLY | getattr(os, "O_BINARY", 0)
                 | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0))
        fd = os.open(manifest_path, flags)
        with os.fdopen(fd, "rb") as source:
            opened = os.fstat(source.fileno())
            if not stat.S_ISREG(opened.st_mode) or (info.st_dev, info.st_ino) != (opened.st_dev, opened.st_ino):
                raise ValueError("manifest changed while opening")
            data = source.read(_SNAPSHOT_MANIFEST_LIMIT + 1)
        if len(data) > _SNAPSHOT_MANIFEST_LIMIT:
            raise ValueError("manifest exceeds inspection size limit")
        manifest = json.loads(data)
        if not isinstance(manifest, dict) or type(manifest.get("version")) is not int or not isinstance(manifest.get("files"), list):
            raise ValueError("invalid manifest structure")
        records = manifest["files"]
        if any(not isinstance(record, dict) or not isinstance(record.get("destination"), str)
               for record in records):
            raise ValueError("invalid manifest file record")
        item.affected_paths = [
            record["destination"][:_SNAPSHOT_TEXT_LIMIT]
            for record in records[:_SNAPSHOT_DETAIL_LIMIT]
        ]
        if any(len(record["destination"]) > _SNAPSHOT_TEXT_LIMIT
               for record in records[:_SNAPSHOT_DETAIL_LIMIT]):
            truncated = True
        version = manifest["version"]
        item.status = (
            "Version 3 manifest; recovery eligibility has not been verified."
            if version == 3 else
            f"Version {version} manifest; unsupported by guarded version-3 recovery."
        )
        if len(records) > _SNAPSHOT_DETAIL_LIMIT:
            truncated = True
    except (OSError, ValueError, UnicodeDecodeError, RecursionError) as exc:
        item.status = f"Malformed, missing, or unreadable manifest: {exc}"
    if truncated:
        item.status += " Details truncated."

@dataclass
class RestoreSnapshotInfo:
    """Bounded, advisory metadata; support does not guarantee safe recovery."""

    path: str
    created_at: str = ""
    snapshot_type: str = "Restore recovery"
    manifest_version: object = None
    supported: bool = False
    file_count: int = 0
    paths: list[str] = field(default_factory=list)
    diagnostic: str = ""
    preserved_files: list[str] = field(default_factory=list)


@dataclass
class RestoreSnapshotDiscovery:
    snapshots: list[RestoreSnapshotInfo] = field(default_factory=list)
    truncated: bool = False


_SNAPSHOT_PATH_LIMIT = 20


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _backup_dir_path() -> Path:
    from src.core.config_manager import get_exe_dir
    return Path(get_exe_dir()) / BACKUP_SUBDIR


def get_backup_dir(config) -> Path:
    """Return the backup directory, creating it if it does not yet exist.

    Parameters
    ----------
    config:
        Any object; not used for path resolution (the backup dir is always
        placed next to the executable).  Kept for API symmetry with the
        other functions.
    """
    backup_dir = _backup_dir_path()
    backup_dir.mkdir(parents=True, exist_ok=True)
    return backup_dir


def inspect_restore_snapshot(snapshot_path, config) -> RestoreSnapshotInfo:
    """Inspect one immediate restore snapshot without modifying its contents.

    Metadata is bounded and advisory. The guarded recovery API revalidates
    the archive, configuration, journal and destinations before any writes.
    """
    path = Path(snapshot_path).absolute()
    root = _backup_dir_path().absolute()
    info = RestoreSnapshotInfo(path=str(path))
    preserved_truncated = False
    if path.parent != root or not path.name.startswith("restore-recovery-"):
        info.diagnostic = "Not a restore recovery snapshot in the backups folder."
        return info
    try:
        directory = path.lstat()
        if not stat.S_ISDIR(directory.st_mode):
            raise ValueError("Snapshot is not a plain directory.")
        info.created_at = datetime.datetime.fromtimestamp(
            directory.st_mtime, datetime.timezone.utc
        ).isoformat(timespec="seconds")
        info.preserved_files, preserved_truncated = _list_preserved_snapshot_files(path)
        manifest_path = path / "manifest.json"
        before = manifest_path.lstat()
        if not stat.S_ISREG(before.st_mode):
            raise ValueError("Manifest is not a regular file.")
        if before.st_size > _SNAPSHOT_MANIFEST_LIMIT:
            raise ValueError("Manifest exceeds the inspection size limit.")
        fd = os.open(
            manifest_path,
            os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0),
        )
        with os.fdopen(fd, "rb") as source:
            if _stat_identity(os.fstat(source.fileno())) != _stat_identity(before):
                raise OSError("Manifest changed while opening.")
            data = source.read(_SNAPSHOT_MANIFEST_LIMIT + 1)
            if len(data) > _SNAPSHOT_MANIFEST_LIMIT:
                raise ValueError("Manifest exceeds the inspection size limit.")
            if _stat_identity(os.fstat(source.fileno())) != _stat_identity(before):
                raise OSError("Manifest changed while reading.")
        manifest = json.loads(data)
        if not isinstance(manifest, dict):
            raise ValueError("Manifest is not an object.")
        version = manifest.get("version")
        info.manifest_version = version if type(version) is int else None
        records = manifest.get("files")
        if not isinstance(records, list):
            raise ValueError("Manifest file list is invalid.")
        info.file_count = len(records)
        for record in records[:_SNAPSHOT_PATH_LIMIT]:
            if isinstance(record, dict) and isinstance(record.get("destination"), str):
                info.paths.append(record["destination"][:1000])
        paths_truncated = len(records) > _SNAPSHOT_PATH_LIMIT or any(
            isinstance(record, dict) and isinstance(record.get("destination"), str)
            and len(record["destination"]) > _SNAPSHOT_TEXT_LIMIT
            for record in records[:_SNAPSHOT_PATH_LIMIT]
        )
        journal = (path / "commits.jsonl").lstat()
        if type(version) is not int or version != 3:
            raise ValueError("Manifest version is not supported for guarded recovery.")
        if not stat.S_ISREG(journal.st_mode):
            raise ValueError("Recovery journal is not a regular file.")
        if not all(
            isinstance(record, dict)
            and isinstance(record.get("archive_entry"), str)
            and isinstance(record.get("destination"), str)
            for record in records
        ):
            raise ValueError("Manifest contains invalid file records.")
        info.supported = True
        info.diagnostic = (
            "Version 3 and journal present; contents and archive match are not verified. "
            "Guarded recovery performs additional checks."
        )
        if paths_truncated:
            info.diagnostic += " Destination list truncated."
    except (OSError, ValueError, UnicodeError, OverflowError, RecursionError) as exc:
        info.diagnostic = f"Uncertain: {exc}"
    if preserved_truncated:
        info.diagnostic += " Preserved file list truncated."
    return info


def discover_restore_snapshots(config) -> RestoreSnapshotDiscovery:
    """Read bounded restore snapshot metadata; never create or remove files."""
    root = _backup_dir_path().absolute()
    result = RestoreSnapshotDiscovery()
    try:
        with os.scandir(root) as entries:
            for index, entry in enumerate(entries):
                if index >= _SNAPSHOT_SCAN_LIMIT:
                    result.truncated = True
                    break
                if not entry.name.startswith("restore-recovery-"):
                    continue
                if len(result.snapshots) >= _SNAPSHOT_LIMIT:
                    result.truncated = True
                    break
                result.snapshots.append(inspect_restore_snapshot(root / entry.name, config))
    except FileNotFoundError:
        return result
    result.snapshots.sort(key=lambda item: (item.created_at, item.path), reverse=True)
    return result


def _collect_paths(config) -> List[Path]:
    """Return the list of existing PCSX2 data directories to back up."""
    return [
        path
        for path, _archive_name, _attr in _configured_archive_roots(config)
        if path.exists()
    ]


def _write_backup_file(zf, item: Path, arcname: str) -> int:
    """Archive a regular file opened without following a final-component link."""
    before = item.lstat()
    if not stat.S_ISREG(before.st_mode):
        raise OSError(f"Not a regular file: {item}")
    flags = os.O_RDONLY | getattr(os, "O_BINARY", 0) | getattr(os, "O_NOFOLLOW", 0)
    fd = os.open(item, flags)
    with os.fdopen(fd, "rb") as source:
        opened = os.fstat(source.fileno())
        if (not stat.S_ISREG(opened.st_mode)
                or (opened.st_dev, opened.st_ino) != (before.st_dev, before.st_ino)):
            raise _BackupSourceChangedError(f"Backup source changed while opening: {item}")
        with zf.open(arcname, "w") as destination:
            shutil.copyfileobj(source, destination)
        after = os.fstat(source.fileno())
        if (opened.st_size, opened.st_mtime_ns) != (after.st_size, after.st_mtime_ns):
            raise _BackupSourceChangedError(f"Backup source changed while reading: {item}")
        return after.st_size


def _configured_archive_roots(config) -> List[tuple[Path, str, str]]:
    """Return unique configured directories and their unambiguous archive roots."""
    paths: List[Path] = []
    seen = set()
    attributes: List[str] = []
    for attr in _BACKUP_CONFIG_PATHS:
        raw = getattr(config, attr, "") or ""
        if raw:
            p = Path(raw)
            try:
                identity = p.resolve()
            except OSError as exc:
                logger.warning("Could not resolve backup folder %s: %s", p, exc)
                identity = p.absolute()
            if identity not in seen:
                seen.add(identity)
                paths.append(p)
                attributes.append(attr)

    name_counts: dict[str, int] = {}
    for path in paths:
        key = path.name.casefold()
        name_counts[key] = name_counts.get(key, 0) + 1

    roots: List[tuple[Path, str, str]] = []
    used_names = set()
    for path, attr in zip(paths, attributes):
        archive_name = path.name
        if name_counts[path.name.casefold()] > 1:
            archive_name = f"{path.name}__{attr}"
            while (
                archive_name.casefold() in used_names
                or archive_name.casefold() in name_counts
            ):
                archive_name = f"_{archive_name}"
        while archive_name.casefold() in used_names:
            archive_name = f"_{archive_name}"
        used_names.add(archive_name.casefold())
        roots.append((path, archive_name, attr))
    return roots


# ---------------------------------------------------------------------------
# Public API
# ---------------------------------------------------------------------------

def create_backup(config, note: str = "") -> BackupEntry:
    """Create a ZIP backup of PCSX2 managed data directories.

    The archive is written to ``<exe_dir>/backups/backup_YYYYMMDD_HHMMSS.zip``
    (or ``backup_YYYYMMDD_HHMMSS_<note>.zip`` when *note* is provided).
    Collisions receive a numeric suffix; existing files are never replaced.

    Only directories that exist at the time of the call are included.  An
    empty archive is created if none of the configured paths exist.

    Parameters
    ----------
    config:
        :class:`~src.models.mod.AppConfig` (or any object) with
        ``pnach_path``, ``cheats_path``, ``cover_art_path`` and
        ``textures_path`` attributes.
    note:
        Optional short note to embed in the filename (alphanumeric / spaces
        / hyphens / underscores only; truncated to 40 characters).

    Returns
    -------
    BackupEntry
        Metadata for the newly-created archive.
    """
    backup_dir = get_backup_dir(config)
    ts = datetime.datetime.now().strftime("%Y%m%d_%H%M%S")

    # Sanitise the note for use in a filename.
    safe_note = (
        "".join(c for c in note if c.isalnum() or c in " _-")[:40]
        .strip()
        .replace(" ", "_")
    )
    filename = "backup_" + ts + (f"_{safe_note}" if safe_note else "") + ".zip"
    zip_path = backup_dir / filename

    configured_roots = _configured_archive_roots(config)
    archive_roots = {path: archive_name for path, archive_name, _attr in configured_roots}
    manifest = {
        "version": 1,
        "roots": {archive_name: attr for _path, archive_name, attr in configured_roots},
    }
    paths_to_include = _collect_paths(config)
    total_size = 0

    fd, tmp_name = tempfile.mkstemp(dir=backup_dir, suffix=".tmp")
    os.close(fd)
    tmp_path = Path(tmp_name)
    reserved = False
    try:
        failures = 0
        written_files = 0
        first_error: Exception | None = None
        with zipfile.ZipFile(tmp_path, "w", zipfile.ZIP_DEFLATED, compresslevel=6) as zf:
            for folder in paths_to_include:
                folder_name = archive_roots[folder]
                try:
                    items = sorted(folder.rglob("*"))
                except OSError as exc:
                    failures += 1
                    if first_error is None:
                        first_error = exc
                    logger.warning("Failed to enumerate backup folder %s: %s", folder, exc)
                    continue
                for item in items:
                    arcname = folder_name + "/" + str(item.relative_to(folder))
                    try:
                        size = _write_backup_file(zf, item, arcname)
                        written_files += 1
                        total_size += size
                    except _BackupSourceChangedError:
                        raise
                    except OSError as exc:
                        failures += 1
                        if first_error is None:
                            first_error = exc
                        logger.warning("Failed to add backup file %s: %s", item, exc)
                        continue
            zf.comment = _BACKUP_MANIFEST_COMMENT + json.dumps(
                manifest, separators=(",", ":"), ensure_ascii=True
            ).encode("ascii")
        if failures and written_files:
            logger.warning(
                "Created backup archive %s with %s recoverable failure(s)",
                zip_path,
                failures,
            )
        if first_error is not None and written_files == 0:
            raise first_error
        for attempt in range(10000):
            suffix = f"_{attempt}" if attempt else ""
            zip_path = backup_dir / f"{Path(filename).stem}{suffix}.zip"
            try:
                with zip_path.open("xb"):
                    pass
            except FileExistsError:
                continue
            reserved = True
            os.replace(tmp_path, zip_path)
            break
        else:
            raise FileExistsError("Too many backup filename collisions")
    except Exception as exc:
        logger.warning("Failed to create backup archive %s: %s", zip_path, exc)
        try:
            tmp_path.unlink()
        except OSError as cleanup_exc:
            logger.warning("Could not remove temporary backup archive %s: %s", tmp_path, cleanup_exc)
        if reserved:
            try:
                zip_path.unlink()
            except OSError as cleanup_exc:
                logger.warning("Could not remove incomplete backup %s: %s", zip_path, cleanup_exc)
        raise

    created_at = datetime.datetime.now().isoformat(timespec="seconds")
    return BackupEntry(
        path=str(zip_path),
        label=zip_path.name,
        created_at=created_at,
        size_bytes=total_size,
        note=note,
        file_count=written_files,
        failure_count=failures,
    )


def list_backups(config) -> List[BackupEntry]:
    """Return all existing backup archives sorted newest-first.

    Parameters
    ----------
    config:
        Used only to locate the backup directory via :func:`get_backup_dir`.
    """
    backup_dir = get_backup_dir(config)
    entries: List[BackupEntry] = []

    for zp in sorted(backup_dir.iterdir(), reverse=True):
        if not (zp.name.startswith("backup_") and zp.name.endswith(".zip")):
            continue
        try:
            stat = zp.stat()
        except OSError as exc:
            logger.warning("Failed to inspect backup archive metadata %s: %s", zp, exc)
            continue
        inspection_error = ""
        file_count = 0
        try:
            with zipfile.ZipFile(zp) as zf:
                size_bytes = sum(i.file_size for i in zf.infolist())
                file_count = sum(not i.is_dir() for i in zf.infolist())
        except Exception as exc:
            logger.warning("Failed to inspect backup archive %s: %s", zp, exc)
            size_bytes = stat.st_size
            inspection_error = str(exc)

        entries.append(
            BackupEntry(
                path=str(zp),
                label=zp.name,
                created_at=datetime.datetime.fromtimestamp(stat.st_mtime).isoformat(
                    timespec="seconds"
                ),
                size_bytes=size_bytes,
                file_count=file_count,
                inspection_error=inspection_error,
            )
        )
    return entries


def _restore_mappings(zf: zipfile.ZipFile, config):
    """Yield each file and its safe destination, or None when skipped."""
    # Build a map from current archive roots to destinations. Legacy archives
    # used the directory basename, so only restore those when it is unambiguous.
    configured_roots = _configured_archive_roots(config)
    folder_map = {archive_name: dest for dest, archive_name, _attr in configured_roots}
    basename_counts: dict[str, int] = {}
    for dest, _archive_name, _attr in configured_roots:
        key = dest.name.casefold()
        basename_counts[key] = basename_counts.get(key, 0) + 1
    ambiguous_legacy_roots = {
        dest.name.casefold() for dest, _archive_name, _attr in configured_roots
        if basename_counts[dest.name.casefold()] > 1
    }
    configured_by_attr = {
        attr: Path(getattr(config, attr))
        for attr in _BACKUP_CONFIG_PATHS
        if getattr(config, attr, "") or ""
    }

    manifest = None
    if zf.comment.startswith(_BACKUP_MANIFEST_COMMENT):
        try:
            candidate = json.loads(zf.comment[len(_BACKUP_MANIFEST_COMMENT):].decode("ascii"))
            roots = candidate.get("roots") if isinstance(candidate, dict) else None
            if (
                candidate.get("version") == 1
                and isinstance(roots, dict)
                and all(
                    isinstance(root, str)
                    and root not in ("", ".", "..")
                    and "/" not in root
                    and "\\" not in root
                    and attr in _BACKUP_CONFIG_PATHS
                    for root, attr in roots.items()
                )
                and len(set(roots.values())) == len(roots)
            ):
                manifest = roots
            else:
                raise ValueError("unsupported or invalid backup manifest")
        except (UnicodeDecodeError, json.JSONDecodeError, AttributeError, ValueError) as exc:
            logger.warning("Ignoring invalid backup manifest in %s: %s", zf.filename, exc)
    for info in zf.infolist():
        if info.is_dir():
            continue
        parts = info.filename.split("/", 1)
        if len(parts) < 2:
            yield info, None
            continue
        top_folder, rel_path = parts
        if manifest is not None:
            attr = manifest.get(top_folder)
            dest_root = configured_by_attr.get(attr)
        elif top_folder.casefold() in ambiguous_legacy_roots:
            logger.warning(
                "Skipping ambiguous legacy backup folder %s; multiple "
                "configured destinations share this name",
                top_folder,
            )
            yield info, None
            continue
        else:
            dest_root = folder_map.get(top_folder)
        if dest_root is None:
            yield info, None
            continue
        dest_file = dest_root / rel_path
        # Guard against zip-slip: reject any path that escapes dest_root.
        try:
            dest_file = dest_file.resolve()
            dest_file.relative_to(dest_root.resolve())
        except ValueError:
            logger.warning(
                "Skipping backup archive entry outside destination %s: %s",
                dest_root,
                info.filename,
            )
            yield info, None
            continue
        yield info, dest_file


def _duplicate_restore_destinations(mappings):
    seen = set()
    duplicates = set()
    for _info, destination in mappings:
        if destination is None:
            continue
        key = os.path.normcase(str(destination))
        if key in seen:
            duplicates.add(key)
        seen.add(key)
    return duplicates


def _check_restore_space(mappings, config, *, recovery):
    """Fail before writes when snapshot or per-file staging space is unavailable."""
    snapshot_bytes = 0
    destination_requirements = {}
    for info, destination in mappings:
        if destination is None:
            continue
        before = _destination_identity(destination)
        if recovery and before is not None and stat.S_ISREG(before[2]):
            snapshot_bytes += before[3]

        current = destination.parent
        while not current.is_dir():
            parent = current.parent
            if parent == current:
                raise OSError(f"Cannot find a directory for restore destination: {destination}")
            current = parent
        device = current.stat().st_dev
        staged_bytes = max(info.file_size, before[3] if (
            recovery and before is not None and stat.S_ISREG(before[2])
        ) else 0)
        required, paths = destination_requirements.get(device, (0, []))
        destination_requirements[device] = (max(required, staged_bytes), paths + [current])

    reserve = 1024 * 1024
    if recovery and any(destination is not None for _, destination in mappings):
        backup_dir = get_backup_dir(config)
        snapshot_free = shutil.disk_usage(backup_dir).free
        if snapshot_free < snapshot_bytes + reserve:
            raise OSError(
                "Insufficient disk space for the restore recovery snapshot: "
                f"approximately {snapshot_bytes + reserve} bytes required, "
                f"{snapshot_free} bytes available."
            )

    for required, paths in destination_requirements.values():
        available = min(shutil.disk_usage(path).free for path in paths)
        if available < required + reserve:
            raise OSError(
                "Insufficient disk space to stage a restore file: "
                f"approximately {required + reserve} bytes required, "
                f"{available} bytes available."
            )


def _destination_identity(path):
    try:
        info = path.lstat()
    except FileNotFoundError:
        return None
    except OSError as exc:
        raise OSError(f"Cannot inspect restore destination {path}: {exc}") from exc
    return _stat_identity(info)


def _stat_identity(info):
    return (info.st_dev, info.st_ino, info.st_mode, info.st_size,
            info.st_mtime_ns, info.st_ctime_ns)


def _open_restore_parent(path):
    """Open or create a destination parent without following POSIX links."""
    if (os.name != "posix" or not hasattr(os, "O_NOFOLLOW")
            or os.open not in os.supports_dir_fd or os.mkdir not in os.supports_dir_fd):
        current = Path(path.anchor)
        for component in path.parts[1:]:
            current /= component
            if current.is_symlink() or getattr(current, "is_junction", lambda: False)():
                raise OSError(f"Restore parent contains a link: {current}")
            try:
                current.mkdir()
            except FileExistsError:
                pass
            if not current.is_dir():
                raise OSError(f"Restore parent is not a directory: {current}")
        return None

    flags = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | os.O_NOFOLLOW
    descriptor = os.open(path.anchor, flags)
    try:
        for component in path.parts[1:]:
            try:
                next_descriptor = os.open(component, flags, dir_fd=descriptor)
            except FileNotFoundError:
                os.mkdir(component, dir_fd=descriptor)
                next_descriptor = os.open(component, flags, dir_fd=descriptor)
            os.close(descriptor)
            descriptor = next_descriptor
        return descriptor
    except Exception:
        os.close(descriptor)
        raise


def _identity_at(parent_fd, name, path):
    try:
        info = os.stat(name, dir_fd=parent_fd, follow_symlinks=False) if parent_fd is not None else path.lstat()
    except FileNotFoundError:
        return None
    return _stat_identity(info)


def _validate_plain_directory_chain(path):
    current = Path(path.anchor)
    for component in path.parts[1:]:
        current /= component
        info = current.lstat()
        if (not stat.S_ISDIR(info.st_mode) or current.is_symlink()
                or getattr(current, "is_junction", lambda: False)()):
            return False
    return True


def _parent_still_matches(path, parent_fd):
    check_fd = None
    try:
        check_fd = _open_restore_parent(path)
        if check_fd is None:
            return _validate_plain_directory_chain(path)
        info, expected = os.fstat(check_fd), os.fstat(parent_fd)
        return (info.st_dev, info.st_ino) == (expected.st_dev, expected.st_ino)
    except OSError:
        return False
    finally:
        if check_fd is not None:
            os.close(check_fd)


def _stage_restore_file(
    destination, expected_identity, write_contents, finalize_output=None, verify_output=None,
    before_publish=None,
):
    """Stage and atomically publish a restore file without following parent links."""
    destination = Path(destination)
    parent_fd = _open_restore_parent(destination.parent)
    temp_name = None
    temp_path = None
    try:
        current = _identity_at(parent_fd, destination.name, destination)
        if current != expected_identity:
            raise OSError("Destination changed before restore; not overwritten")
        if current is not None and not stat.S_ISREG(current[2]):
            raise OSError("Destination is not a regular file; not overwritten")

        if parent_fd is not None:
            flags = os.O_RDWR | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW
            for _attempt in range(10):
                temp_name = f".{destination.name}.{secrets.token_hex(8)}.tmp"
                try:
                    descriptor = os.open(
                        temp_name, flags, 0o600, dir_fd=parent_fd,
                    )
                    break
                except FileExistsError:
                    continue
            else:
                raise FileExistsError("Could not allocate a temporary restore file")
            output = os.fdopen(descriptor, "w+b")
        else:
            fd, temp_path = tempfile.mkstemp(dir=destination.parent, suffix=".tmp")
            temp_name = Path(temp_path).name
            output = os.fdopen(fd, "w+b")
        with output:
            write_contents(output)
            output.flush()
            if verify_output is not None:
                verify_output(output)
            if finalize_output is not None:
                finalize_output(output)
            os.fsync(output.fileno())
            if before_publish is not None:
                before_publish(output)

        if not _parent_still_matches(destination.parent, parent_fd):
            raise OSError("Destination parent changed during restore")
        if _identity_at(parent_fd, destination.name, destination) != expected_identity:
            raise OSError("Destination changed during restore; not overwritten")

        if parent_fd is not None:
            os.replace(temp_name, destination.name, src_dir_fd=parent_fd, dst_dir_fd=parent_fd)
        else:
            os.replace(temp_path, destination)
        if parent_fd is not None:
            try:
                os.fsync(parent_fd)
            except OSError as exc:
                logger.warning("Could not sync restore destination directory %s: %s", destination.parent, exc)
        return _identity_at(parent_fd, destination.name, destination)
    finally:
        if temp_name is not None:
            try:
                if parent_fd is not None:
                    os.unlink(temp_name, dir_fd=parent_fd)
                elif temp_path:
                    Path(temp_path).unlink(missing_ok=True)
            except FileNotFoundError:
                pass
        if parent_fd is not None:
            os.close(parent_fd)


def _remove_restored_file(destination, expected_identity):
    destination = Path(destination)
    parent_fd = _open_restore_parent(destination.parent)
    try:
        if not _parent_still_matches(destination.parent, parent_fd):
            raise OSError("Destination parent changed after restore; not removed during rollback")
        if _identity_at(parent_fd, destination.name, destination) != expected_identity:
            raise OSError("Destination changed after restore; not removed during rollback")
        if parent_fd is not None:
            os.unlink(destination.name, dir_fd=parent_fd)
            os.fsync(parent_fd)
        else:
            destination.unlink()
    finally:
        if parent_fd is not None:
            os.close(parent_fd)


def _copy_destination_to_snapshot(destination, snapshot, expected_identity):
    destination = Path(destination)
    parent_fd = _open_restore_parent(destination.parent)
    source_fd = None
    try:
        flags = os.O_RDONLY | getattr(os, "O_BINARY", 0) | getattr(os, "O_NOFOLLOW", 0)
        source_fd = (
            os.open(destination.name, flags, dir_fd=parent_fd)
            if parent_fd is not None else os.open(destination, flags)
        )
        source_stat = os.fstat(source_fd)
        if (not stat.S_ISREG(source_stat.st_mode)
                or _stat_identity(source_stat) != expected_identity):
            raise OSError(f"Destination changed before recovery snapshot: {destination}")
        with os.fdopen(source_fd, "rb") as source:
            source_fd = None
            with Path(snapshot).open("xb") as target:
                shutil.copyfileobj(source, target)
                target.flush()
                if hasattr(os, "fchmod"):
                    os.fchmod(target.fileno(), source_stat.st_mode & 0o7777)
                if os.utime in os.supports_fd:
                    os.utime(
                        target.fileno(),
                        ns=(source_stat.st_atime_ns, source_stat.st_mtime_ns),
                    )
                os.fsync(target.fileno())
            after = os.fstat(source.fileno())
            if _stat_identity(after) != expected_identity:
                raise OSError(f"Destination changed during recovery snapshot: {destination}")
            source.seek(0)
            with Path(snapshot).open("rb") as verification:
                while True:
                    original_chunk = source.read(1024 * 1024)
                    copied_chunk = verification.read(1024 * 1024)
                    if original_chunk != copied_chunk:
                        raise OSError(f"Could not verify recovery copy of {destination}")
                    if not original_chunk:
                        break
        if not _parent_still_matches(destination.parent, parent_fd):
            raise OSError(f"Destination parent changed during recovery snapshot: {destination}")
    finally:
        if source_fd is not None:
            os.close(source_fd)
        if parent_fd is not None:
            os.close(parent_fd)


def _sync_directory(path):
    if os.name != "posix":
        return
    try:
        fd = os.open(path, os.O_RDONLY | getattr(os, "O_DIRECTORY", 0))
        try:
            os.fsync(fd)
        finally:
            os.close(fd)
    except OSError as exc:
        if exc.errno not in (errno.EINVAL, errno.ENOTSUP, errno.ENOSYS):
            raise
        logger.warning("Directory sync is not supported for %s: %s", path, exc)


def _sha256_file(path):
    """Hash a regular file without following its final path component."""
    descriptor = os.open(
        path,
        os.O_RDONLY | getattr(os, "O_BINARY", 0) | getattr(os, "O_NOFOLLOW", 0),
    )
    try:
        info = os.fstat(descriptor)
        if not stat.S_ISREG(info.st_mode):
            raise OSError(f"Expected a regular file: {path}")
        digest = hashlib.sha256()
        with os.fdopen(descriptor, "rb") as source:
            descriptor = None
            while True:
                chunk = source.read(1024 * 1024)
                if not chunk:
                    break
                digest.update(chunk)
            if _stat_identity(os.fstat(source.fileno())) != _stat_identity(info):
                raise OSError(f"File changed while being verified: {path}")
        return digest.hexdigest()
    finally:
        if descriptor is not None:
            os.close(descriptor)


def _destination_sha256(path, expected_identity):
    """Hash a destination through its opened parent, refusing links and races."""
    path = Path(path)
    parent_fd = _open_restore_parent(path.parent)
    source_fd = None
    try:
        if _identity_at(parent_fd, path.name, path) != expected_identity:
            raise OSError(f"Destination changed during recovery: {path}")
        if expected_identity is None:
            return None
        if not stat.S_ISREG(expected_identity[2]):
            raise OSError(f"Destination is not a regular file: {path}")
        flags = os.O_RDONLY | getattr(os, "O_BINARY", 0) | getattr(os, "O_NOFOLLOW", 0)
        source_fd = (
            os.open(path.name, flags, dir_fd=parent_fd)
            if parent_fd is not None else os.open(path, flags)
        )
        source_stat = os.fstat(source_fd)
        if not stat.S_ISREG(source_stat.st_mode) or _stat_identity(source_stat) != expected_identity:
            raise OSError(f"Destination changed during recovery: {path}")
        digest = hashlib.sha256()
        with os.fdopen(source_fd, "rb") as source:
            source_fd = None
            while True:
                chunk = source.read(1024 * 1024)
                if not chunk:
                    break
                digest.update(chunk)
            if _stat_identity(os.fstat(source.fileno())) != expected_identity:
                raise OSError(f"Destination changed during recovery: {path}")
        if not _parent_still_matches(path.parent, parent_fd):
            raise OSError(f"Destination parent changed during recovery: {path}")
        return digest.hexdigest()
    finally:
        if source_fd is not None:
            os.close(source_fd)
        if parent_fd is not None:
            os.close(parent_fd)


def _rollback_restore_file(destination, before, restored_identity, recovery_file=None):
    if restored_identity is None:
        raise OSError("Cannot verify destination state after restore; manual recovery is required")
    if _destination_identity(destination) != restored_identity:
        raise OSError("Destination changed after restore; not overwritten during rollback")
    if before is None:
        _remove_restored_file(destination, restored_identity)
        return
    if not stat.S_ISREG(before[2]) or recovery_file is None:
        raise OSError("Destination was not a regular file before restore")

    if not stat.S_ISREG(recovery_file.lstat().st_mode):
        raise OSError("Recovery snapshot is not a regular file")

    def write_snapshot(staged):
        with recovery_file.open("rb") as source:
            shutil.copyfileobj(source, staged)
        if hasattr(os, "fchmod"):
            os.fchmod(staged.fileno(), before[2] & 0o7777)

    def verify_snapshot(staged):
        staged.seek(0)
        with recovery_file.open("rb") as source:
            while True:
                staged_chunk = staged.read(1024 * 1024)
                source_chunk = source.read(1024 * 1024)
                if staged_chunk != source_chunk:
                    raise OSError(f"Could not verify rollback copy for {destination}")
                if not source_chunk:
                    break

    _stage_restore_file(
        destination,
        restored_identity,
        write_snapshot,
        finalize_output=(
            (lambda staged: os.utime(staged.fileno(), ns=(before[4], before[4])))
            if os.utime in os.supports_fd else None
        ),
        verify_output=verify_snapshot,
    )


def _create_restore_snapshot(mappings, config, restore_digests):
    """Save the pre-restore state and a manual recovery manifest."""
    directory = Path(tempfile.mkdtemp(prefix="restore-recovery-", dir=get_backup_dir(config)))
    identities = {}
    records = []
    try:
        for index, (info, destination) in enumerate(mappings):
            if destination is None:
                continue
            before = _destination_identity(destination)
            identities[destination] = before
            record = {
                "archive_entry": info.filename,
                "destination": str(destination),
                "restore_sha256": (
                    restore_digests[id(info)] if restore_digests is not None else ""
                ),
            }
            if before is None:
                record["state"] = "absent"
            elif stat.S_ISREG(before[2]):
                name = f"{index:08d}.backup"
                copy = directory / name
                _copy_destination_to_snapshot(destination, copy, before)
                record.update(state="file", recovery_file=name)
                if restore_digests is not None:
                    record["before_sha256"] = _sha256_file(copy)
            else:
                record["state"] = "non-file"
            records.append(record)
        with (directory / "manifest.json").open("x", encoding="utf-8") as manifest:
            json.dump({"version": 3, "files": records}, manifest, indent=2)
            manifest.flush()
            os.fsync(manifest.fileno())
        (directory / "commits.jsonl").open("x").close()
        _sync_directory(directory)
        _sync_directory(directory.parent)
        return str(directory), identities
    except Exception:
        try:
            shutil.rmtree(directory)
        except OSError as cleanup_exc:
            logger.warning("Could not remove incomplete restore snapshot %s: %s", directory, cleanup_exc)
        raise


def _recovery_file_identity(info):
    """Return identity fields stable across the staged file's atomic rename."""
    if not isinstance(info.st_ino, int) or info.st_ino <= 0:
        return None
    return [info.st_dev, info.st_ino, info.st_mode, info.st_size, info.st_mtime_ns]


def _matches_recovery_file_identity(expected, current):
    return (
        isinstance(expected, list)
        and len(expected) == 5
        and all(type(value) is int for value in expected)
        and expected[1] > 0
        and current[1] > 0
        and expected == _recovery_file_identity_from_stat(current)
    )


def _recovery_file_identity_from_stat(identity):
    return [identity[0], identity[1], identity[2], identity[3], identity[4]]


def _append_recovery_journal(snapshot_dir, archive_entry, destination, identity):
    """Durably record ownership before publishing a staged restore file."""
    path = Path(snapshot_dir) / "commits.jsonl"
    flags = os.O_WRONLY | os.O_APPEND | getattr(os, "O_NOFOLLOW", 0)
    descriptor = os.open(path, flags)
    try:
        if not stat.S_ISREG(os.fstat(descriptor).st_mode):
            raise OSError("Restore recovery journal is not a regular file")
        encoded = (
            json.dumps(
                {"archive_entry": archive_entry, "destination": destination, "identity": identity},
                separators=(",", ":"),
            ).encode("utf-8") + b"\n"
        )
        remaining = memoryview(encoded)
        while remaining:
            written = os.write(descriptor, remaining)
            if written <= 0:
                raise OSError("Could not write restore recovery journal")
            remaining = remaining[written:]
        os.fsync(descriptor)
    finally:
        os.close(descriptor)


def _supports_interrupted_restore_recovery():
    return (
        sys.platform.startswith("linux")
        and os.name == "posix"
        and hasattr(os, "O_NOFOLLOW")
        and os.open in os.supports_dir_fd
    )


def _read_recovery_journal(snapshot_dir, mapped):
    path = Path(snapshot_dir) / "commits.jsonl"
    info = path.lstat()
    if not stat.S_ISREG(info.st_mode) or path.is_symlink():
        raise ValueError("Restore recovery journal is not a regular file")
    descriptor = os.open(path, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0))
    try:
        if _stat_identity(os.fstat(descriptor)) != _stat_identity(info):
            raise OSError("Restore recovery journal changed while being opened")
        journal = {}
        with os.fdopen(descriptor, "rb") as source:
            descriptor = None
            while True:
                line = source.readline()
                if not line or not line.endswith(b"\n"):
                    break
                try:
                    record = json.loads(line)
                except (UnicodeDecodeError, json.JSONDecodeError) as exc:
                    raise ValueError("Restore recovery journal contains an invalid entry") from exc
                if not isinstance(record, dict):
                    raise ValueError("Restore recovery journal contains an invalid entry")
                key = (record.get("archive_entry"), record.get("destination"))
                identity = record.get("identity")
                if (
                    not all(isinstance(part, str) for part in key)
                    or key not in mapped
                    or key in journal
                    or (
                        identity is not None
                        and (
                            not isinstance(identity, list)
                            or len(identity) != 5
                            or not all(type(value) is int for value in identity)
                            or identity[1] <= 0
                        )
                    )
                ):
                    raise ValueError("Restore recovery journal contains an invalid or duplicate identity")
                journal[key] = identity
            if _stat_identity(os.fstat(source.fileno())) != _stat_identity(info):
                raise OSError("Restore recovery journal changed while being read")
    finally:
        if descriptor is not None:
            os.close(descriptor)
    return journal


def recover_restore_snapshot(snapshot_path, entry: BackupEntry, config) -> int:
    """Roll back an interrupted restore from its durable recovery snapshot.

    Use a ``restore-recovery-*`` directory under ``get_backup_dir(config)``,
    along with the same archive entry and configuration used for the restore.
    Version-3 snapshots append and sync each staged file's identity before
    publishing it. Only a destination matching that identity and the archived
    payload is considered owned by the interrupted restore; already recovered
    files are left alone, and unexpected concurrent changes are preserved
    with an error. Re-running this operation after another interruption is
    safe. Older snapshots remain untouched for existing manual recovery
    workflows, but lack the journal needed for this guarded operation.

    On Linux, recovery-mode restore hashes the archive and durably journals
    each staged file before publication. This is O(total archive bytes +
    mapped files), with one additional journal fsync per restored file;
    storage latency can therefore be significant for very large archives.
    Ordinary ``recovery=False`` restores do not hash payloads or write a
    journal. Other platforms retain the manual snapshot but automatic
    interrupted recovery is disabled until separately tested.
    The GUI Recovery Center requires explicit selection of the original archive.
    The snapshot is retained for inspection/manual recovery. Returns the
    number of files changed.
    """
    if not _supports_interrupted_restore_recovery():
        raise NotImplementedError(
            "Automatic interrupted-restore recovery is currently validated only on Linux; "
            "the durable snapshot remains available for manual recovery."
        )
    snapshot_dir = Path(snapshot_path)
    backup_dir = Path(get_backup_dir(config)).resolve()
    snapshot_info = snapshot_dir.lstat()
    if (
        not stat.S_ISDIR(snapshot_info.st_mode)
        or snapshot_dir.is_symlink()
        or not snapshot_dir.name.startswith("restore-recovery-")
        or snapshot_dir.resolve().parent != backup_dir
    ):
        raise ValueError(
            "Restore snapshot must be a plain restore-recovery-* directory "
            "in the backup directory"
        )

    manifest_path = snapshot_dir / "manifest.json"
    if not stat.S_ISREG(manifest_path.lstat().st_mode) or manifest_path.is_symlink():
        raise ValueError("Restore snapshot manifest is not a regular file")
    with manifest_path.open("r", encoding="utf-8") as source:
        manifest = json.load(source)
    if (
        not isinstance(manifest, dict)
        or manifest.get("version") != 3
        or not isinstance(manifest.get("files"), list)
    ):
        raise ValueError("Snapshot is not a supported, verifiable version-3 restore snapshot")
    if not Path(entry.path).is_file():
        raise FileNotFoundError(f"Backup archive not found: {entry.path}")

    with zipfile.ZipFile(entry.path, "r") as zf:
        archive_digests = {}
        for info in zf.infolist():
            if info.is_dir():
                continue
            digest = hashlib.sha256()
            with zf.open(info) as source:
                while True:
                    chunk = source.read(1024 * 1024)
                    if not chunk:
                        break
                    digest.update(chunk)
            archive_digests[id(info)] = digest.hexdigest()
        mappings = list(_restore_mappings(zf, config))
        if _duplicate_restore_destinations(mappings):
            raise ValueError("Backup has duplicate restore destinations; snapshot recovery is unsafe")
        mapped = {
            (info.filename, str(destination)): archive_digests[id(info)]
            for info, destination in mappings
            if destination is not None
        }
    journal = _read_recovery_journal(snapshot_dir, mapped)

    records = manifest["files"]
    if not all(
        isinstance(record, dict)
        and isinstance(record.get("archive_entry"), str)
        and isinstance(record.get("destination"), str)
        for record in records
    ):
        raise ValueError("Restore snapshot contains an invalid file record")
    manifest_keys = [
        (record["archive_entry"], record["destination"])
        for record in records
    ]
    if len(set(manifest_keys)) != len(manifest_keys) or set(manifest_keys) != set(mapped):
        raise ValueError("Snapshot destinations no longer match the archive and configuration")

    actions = []
    for record in records:
        key = (record["archive_entry"], record["destination"])
        archive_digest = mapped[key]
        if record.get("restore_sha256") != archive_digest:
            raise ValueError("Backup payload changed since the recovery snapshot was created")

        destination = Path(record["destination"])
        current_identity = _destination_identity(destination)
        current_digest = (
            _destination_sha256(destination, current_identity)
            if current_identity is not None and stat.S_ISREG(current_identity[2])
            else None
        )
        state = record.get("state")
        if state == "absent":
            if current_identity is None:
                continue
            if (
                current_digest != archive_digest
                or not _matches_recovery_file_identity(
                    journal.get(key), current_identity,
                )
            ):
                raise OSError(f"Destination changed after interruption; not removed: {destination}")
            actions.append(("remove", destination, current_identity, None))
        elif state == "file":
            name = record.get("recovery_file")
            if not isinstance(name, str) or Path(name).name != name or not name.endswith(".backup"):
                raise ValueError("Restore snapshot contains an unsafe recovery file name")
            recovery_file = snapshot_dir / name
            recovery_info = recovery_file.lstat()
            if not stat.S_ISREG(recovery_info.st_mode) or recovery_file.is_symlink():
                raise ValueError("Restore snapshot recovery copy is not a regular file")
            before_digest = record.get("before_sha256")
            if _sha256_file(recovery_file) != before_digest:
                raise ValueError(f"Recovery copy failed verification: {recovery_file}")
            if current_identity is None:
                raise OSError(f"Destination changed after interruption; not restored: {destination}")
            journal_identity = journal.get(key)
            identity_matches = _matches_recovery_file_identity(journal_identity, current_identity)
            if current_digest == before_digest and not identity_matches:
                if key not in journal:
                    continue
                if (
                    isinstance(journal_identity, list)
                    and journal_identity[1] > 0
                    and current_identity[1] > 0
                ):
                    continue
                raise OSError(f"Cannot establish destination ownership after interruption: {destination}")
            if current_digest != archive_digest or not identity_matches:
                raise OSError(f"Destination changed after interruption; not overwritten: {destination}")
            actions.append(("restore", destination, current_identity, recovery_file))
        elif state == "non-file":
            if current_identity is None or stat.S_ISREG(current_identity[2]):
                raise OSError(f"Non-file destination changed after interruption: {destination}")
        else:
            raise ValueError(f"Snapshot contains an unknown state for {destination}")

    changed = 0
    for action, destination, expected_identity, recovery_file in actions:
        if action == "remove":
            _remove_restored_file(destination, expected_identity)
        else:
            recovery_info = recovery_file.stat()

            def write_snapshot(staged):
                with recovery_file.open("rb") as source:
                    shutil.copyfileobj(source, staged)

            def finalize_snapshot(staged):
                if hasattr(os, "fchmod"):
                    os.fchmod(staged.fileno(), recovery_info.st_mode & 0o7777)
                if os.utime in os.supports_fd:
                    os.utime(
                        staged.fileno(),
                        ns=(recovery_info.st_atime_ns, recovery_info.st_mtime_ns),
                    )

            def verify_snapshot(staged):
                staged.seek(0)
                with recovery_file.open("rb") as source:
                    while True:
                        staged_chunk = staged.read(1024 * 1024)
                        source_chunk = source.read(1024 * 1024)
                        if staged_chunk != source_chunk:
                            raise OSError(f"Could not verify recovery copy for {destination}")
                        if not source_chunk:
                            break

            _stage_restore_file(
                destination,
                expected_identity,
                write_snapshot,
                finalize_output=finalize_snapshot,
                verify_output=verify_snapshot,
            )
        changed += 1
    return changed


def preview_restore(entry: BackupEntry, config) -> RestorePreview:
    """Inspect ZIP metadata and destination state without reading file payloads.

    Counts are per archive file; overwrites and non-file destination conflicts
    describe existing paths at preview time. Results are advisory.
    """
    preview = RestorePreview()
    with zipfile.ZipFile(entry.path, "r") as zf:
        mappings = list(_restore_mappings(zf, config))
        duplicates = _duplicate_restore_destinations(mappings)
        preview.duplicate_destinations = len(duplicates)
        preview.duplicate_destination_paths = sorted(duplicates)[:5]
        for info, dest_file in mappings:
            if dest_file is None:
                preview.skipped += 1
                if len(preview.skipped_paths) < 5:
                    preview.skipped_paths.append(info.filename)
                continue
            preview.mapped += 1
            if len(preview.mapped_paths) < 5:
                preview.mapped_paths.append(f"{info.filename} → {dest_file}")
            if dest_file.is_file():
                preview.overwrites += 1
                if len(preview.overwrite_paths) < 5:
                    preview.overwrite_paths.append(str(dest_file))
            elif dest_file.exists():
                preview.destination_conflicts += 1
                if len(preview.destination_conflict_paths) < 5:
                    preview.destination_conflict_paths.append(str(dest_file))
    return preview


def restore_backup(
    entry: BackupEntry, config, *, detailed: bool = False, recovery: bool = False,
) -> int | RestoreReport:
    """Restore mapped files, rechecking archive mappings and path safety.

    Returns the number restored, or a RestoreReport when detailed is True.
    Unknown, ambiguous and unsafe paths are skipped.
    """
    zip_path = Path(entry.path)
    if not zip_path.exists():
        raise FileNotFoundError(f"Backup archive not found: {zip_path}")

    restored = 0
    failures = 0
    skipped = 0
    failed_paths: list[str] = []
    rollback_failures: list[str] = []
    recovery_path = ""
    committed: list[tuple[Path, tuple | None]] = []
    snapshot_files = {}
    rolled_back = 0
    try:
        with zipfile.ZipFile(zip_path, "r") as zf:
            # Validate each ZipInfo separately: testzip() opens entries by
            # filename and can miss a corrupt entry when names are duplicated.
            journal_enabled = recovery and _supports_interrupted_restore_recovery()
            restore_digests = {} if journal_enabled else None
            for info in zf.infolist():
                digest = hashlib.sha256() if journal_enabled else None
                with zf.open(info) as source:
                    while True:
                        chunk = source.read(1024 * 1024)
                        if not chunk:
                            break
                        if digest is not None:
                            digest.update(chunk)
                if digest is not None:
                    restore_digests[id(info)] = digest.hexdigest()
            mappings = list(_restore_mappings(zf, config))
            duplicates = _duplicate_restore_destinations(mappings)
            if duplicates:
                raise ValueError(
                    f"Backup contains multiple entries targeting {len(duplicates)} "
                    "destination(s); restore aborted before changing files."
                )
            _check_restore_space(mappings, config, recovery=recovery)
            identities = {}
            if recovery and any(destination is not None for _, destination in mappings):
                recovery_path, identities = _create_restore_snapshot(
                    mappings, config, restore_digests,
                )
                snapshot_files = {
                    destination: Path(recovery_path) / f"{index:08d}.backup"
                    for index, (_info, destination) in enumerate(mappings)
                    if destination is not None and identities[destination] is not None
                    and stat.S_ISREG(identities[destination][2])
                }
            for (info, planned_dest), (_current_info, dest_file) in zip(
                mappings, _restore_mappings(zf, config)
            ):
                if dest_file != planned_dest:
                    logger.warning("Skipping backup entry whose destination changed: %s", info.filename)
                    skipped += 1
                    continue
                if dest_file is None:
                    skipped += 1
                    continue
                try:
                    expected = (
                        identities[dest_file] if recovery
                        else _destination_identity(dest_file)
                    )

                    def write_member(dst):
                        with zf.open(info) as src:
                            shutil.copyfileobj(src, dst)
                    def journal_staged_output(staged):
                        if journal_enabled:
                            _append_recovery_journal(
                                recovery_path,
                                info.filename,
                                str(dest_file),
                                _recovery_file_identity(os.fstat(staged.fileno())),
                            )

                    restored_identity = _stage_restore_file(
                        dest_file,
                        expected,
                        write_member,
                        before_publish=journal_staged_output if recovery else None,
                    )
                    if recovery:
                        committed.append((dest_file, restored_identity))
                    restored += 1
                except Exception as exc:
                    failures += 1
                    if len(failed_paths) < 5:
                        failed_paths.append(f"{info.filename} → {dest_file}")
                    logger.warning(
                        "Failed to restore backup entry %s to %s: %s",
                        info.filename,
                        dest_file,
                        exc,
                    )
                    if recovery:
                        break
                    continue
            if recovery and failures and committed:
                for destination, restored_identity in reversed(committed):
                    try:
                        before = identities[destination]
                        _rollback_restore_file(
                            destination, before, restored_identity, snapshot_files.get(destination),
                        )
                        restored -= 1
                        rolled_back += 1
                    except Exception as exc:
                        if len(failed_paths) < 5:
                            failed_paths.append(f"Rollback → {destination}")
                        logger.warning("Failed to roll back restored destination %s: %s", destination, exc)
                        # The failure details are kept separately from restore failures.
                        rollback_failures.append(f"{destination}: {exc}")
    except Exception as exc:
        logger.warning("Failed to restore backup archive %s: %s", zip_path, exc)
        if recovery_path:
            raise RuntimeError(f"{exc}\nRecovery snapshot: {recovery_path}") from exc
        raise

    if failures:
        logger.warning(
            "Restored %s file(s) from %s with %s failure(s)",
            restored,
            zip_path,
            failures,
        )

    return RestoreReport(
        restored, failures, skipped, failed_paths, recovery_path,
        rolled_back, rollback_failures,
    ) if detailed else restored


def delete_backup(entry: BackupEntry) -> bool:
    """Delete a backup archive from disk.

    Parameters
    ----------
    entry:
        A :class:`BackupEntry` to remove.

    Returns
    -------
    bool
        ``True`` on success, ``False`` if the file could not be deleted.
    """
    try:
        Path(entry.path).unlink()
        return True
    except Exception as exc:
        logger.warning("Failed to delete backup %s: %s", entry.path, exc)
        return False
