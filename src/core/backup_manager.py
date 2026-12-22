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
        delete_backup,
    )

    entry = create_backup(config, note="before big update")
    print(entry.label, entry.size_label)

    for e in list_backups(config):
        print(e.created_at, e.label)

    restore_backup(entry, config)
    delete_backup(entry)
"""

from __future__ import annotations

import logging
import datetime
import errno
import json
import os
import secrets
import shutil
import stat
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


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def get_backup_dir(config) -> Path:
    """Return the backup directory, creating it if it does not yet exist.

    Parameters
    ----------
    config:
        Any object; not used for path resolution (the backup dir is always
        placed next to the executable).  Kept for API symmetry with the
        other functions.
    """
    from src.core.config_manager import get_exe_dir
    backup_dir = Path(get_exe_dir()) / BACKUP_SUBDIR
    backup_dir.mkdir(parents=True, exist_ok=True)
    return backup_dir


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


def _create_restore_snapshot(mappings, config):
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
            record = {"archive_entry": info.filename, "destination": str(destination)}
            if before is None:
                record["state"] = "absent"
            elif stat.S_ISREG(before[2]):
                name = f"{index:08d}.backup"
                copy = directory / name
                _copy_destination_to_snapshot(destination, copy, before)
                with copy.open("rb") as recovery_file:
                    os.fsync(recovery_file.fileno())
                record.update(state="file", recovery_file=name)
            else:
                record["state"] = "non-file"
            records.append(record)
        with (directory / "manifest.json").open("x", encoding="utf-8") as manifest:
            json.dump({"version": 1, "files": records}, manifest, indent=2)
            manifest.flush()
            os.fsync(manifest.fileno())
        _sync_directory(directory)
        _sync_directory(directory.parent)
        return str(directory), identities
    except Exception:
        try:
            shutil.rmtree(directory)
        except OSError as cleanup_exc:
            logger.warning("Could not remove incomplete restore snapshot %s: %s", directory, cleanup_exc)
        raise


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
            for info in zf.infolist():
                with zf.open(info) as source:
                    while source.read(1024 * 1024):
                        pass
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
                recovery_path, identities = _create_restore_snapshot(mappings, config)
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
                    restored_identity = _stage_restore_file(dest_file, expected, write_member)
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
