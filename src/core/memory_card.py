"""Memory card utilities for PS2 Mod Manager.

PCSX2 uses PS2 memory card images (.ps2 or .mcd).
The PS2 memory card format has a well-documented layout:
  - Superblock at byte 0 (0x1F4 magic + parameters)
  - Each card is 8 MB = 8388608 bytes for a standard card

This module provides:
  - Validated filesystem inspection and extracted-save export
  - Staged extracted-save import with verified backup and filesystem/ECC checks
  - Legacy experimental raw-page export and import operations

References:
  https://github.com/G4brym/mymc-py
  https://github.com/PCSX2/pcsx2/blob/master/pcsx2/Reference/PS2-MemoryCardFileSystem.htm
"""

import errno
import ctypes
import hashlib
import json
import logging
import os
import shutil
import stat
import sys
import tempfile
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from contextlib import contextmanager
from pathlib import Path
from typing import List, Optional


# Memory card constants
# The magic string ends with a trailing space — this is part of the official
# PS2 memory card superblock format and is intentional.
MC_SUPERBLOCK_MAGIC = b"Sony PS2 Memory Card Format "  # trailing space is required by spec
MC_PAGE_SIZE = 512
MC_SPARE_SIZE = 16
MC_PAGES_PER_CLUSTER = 2
MC_PAGES_PER_BLOCK = 16
MC_CLUSTERS_PER_CARD = 8192
MC_CARD_SIZE = MC_PAGE_SIZE * MC_PAGES_PER_CLUSTER * MC_CLUSTERS_PER_CARD  # 8 MB

SUPERBLOCK_OFFSET = 0

logger = logging.getLogger(__name__)


@contextmanager
def _card_reader(path, descriptor=None):
    """Read from an existing protected card handle when one is available."""
    if descriptor is None:
        with Path(path).open("rb") as stream:
            yield stream
    else:
        with os.fdopen(os.dup(descriptor), "rb") as stream:
            stream.seek(0)
            yield stream


@dataclass
class SaveEntry:
    """Represents one save inside a memory card."""
    name: str
    dir_name: str
    size_bytes: int
    files: List[str] = field(default_factory=list)
    icon_data: bytes = b""


@dataclass(frozen=True)
class SaveImportPreview:
    directory_id: str
    file_count: int
    total_size_bytes: int
    estimated_size_bytes: int
    free_bytes: int
    replaces_existing: bool
    metadata_warnings: tuple[str, ...] = ()


@dataclass(frozen=True)
class PsuImportPreview(SaveImportPreview):
    source_identity: tuple = ()


@dataclass(frozen=True)
class PsuPackageInspection:
    directory_id: str
    file_count: int
    total_size_bytes: int
    metadata_warnings: tuple[str, ...]
    source_identity: tuple


@dataclass(frozen=True)
class _SaveImportFile:
    relative_path: str
    source_path: Path
    size_bytes: int
    attributes: int | None
    mode: int | None
    created_at: datetime | None
    modified_at: datetime | None
    sha256: str
    identity: tuple
    order: int | None = None


@dataclass(frozen=True)
class _SaveImportDirectory:
    relative_path: str
    attributes: int | None
    mode: int | None
    created_at: datetime | None
    modified_at: datetime | None
    identity: tuple


@dataclass(frozen=True)
class _SaveImportPlan:
    root: Path
    root_identity: tuple
    metadata_identity: tuple
    directory_id: str
    attributes: int | None
    mode: int | None
    created_at: datetime | None
    modified_at: datetime | None
    files: tuple[_SaveImportFile, ...]
    directories: tuple[_SaveImportDirectory, ...]
    total_size_bytes: int
    estimated_size_bytes: int


@dataclass(frozen=True)
class MemoryCardDirectory:
    """A searched card directory and its discovery status."""
    path: str
    source: str
    status: str
    diagnostic: str = ""


@dataclass
class MemoryCardDiscovery:
    """Non-destructive memory-card image discovery results."""
    cards: List[str] = field(default_factory=list)
    directories: List[MemoryCardDirectory] = field(default_factory=list)


class MemoryCardError(Exception):
    pass


def discover_memcards(config, custom_directories=()) -> MemoryCardDiscovery:
    """Find card images in configured, standard, portable, and custom locations.

    Discovery includes content-validated PCSX2 folder cards, regardless of name.
    Discovery is non-recursive and read-only. It reports missing or inaccessible
    search roots rather than treating them as empty, and includes recognized
    image extensions even when their card header is invalid so callers can show
    diagnostics for malformed files.
    """
    candidates = []

    def add(path, source):
        if not path:
            return
        try:
            directory = Path(path).expanduser()
            absolute = os.path.abspath(directory)
            key = os.path.normcase(absolute)
        except (OSError, TypeError, ValueError):
            return
        for existing, sources in candidates:
            if os.path.normcase(existing) == key:
                sources.append(source)
                return
        candidates.append((absolute, [source]))

    def add_installation(root, source, *, report_missing):
        try:
            root = Path(root).expanduser()
            if root.is_file():
                root = root.parent
            data_root = root.parent if root.name.casefold() == "inis" else root
            standard = data_root / "memcards"
            alternate = data_root / "MemoryCards"
            configured = ""
            try:
                from src.core.pcsx2_layout import discover_pcsx2
                configured = discover_pcsx2(str(root))["paths"].get("memcards_path", "")
            except (ImportError, OSError, TypeError, ValueError):
                logger.debug("Could not read PCSX2 memory-card folder settings for %s", root)
            conventional = alternate if alternate.is_dir() else standard
            configured_is_custom = bool(
                configured and os.path.normcase(os.path.abspath(configured))
                != os.path.normcase(os.path.abspath(conventional))
            )
            if configured_is_custom:
                add(configured, "PCSX2-configured memory-card directory")
            if standard.is_dir():
                add(standard, source)
            elif alternate.is_dir():
                add(alternate, source)
            elif report_missing and not configured_is_custom:
                add(standard, source)
        except (OSError, TypeError, ValueError):
            return

    add(getattr(config, "memcards_path", ""), "configured memory-card directory")

    pcsx2_path = getattr(config, "pcsx2_path", "")
    if pcsx2_path:
        try:
            root = Path(pcsx2_path).expanduser()
            if root.name.casefold() in {"memcards", "memorycards"}:
                add(root, "configured PCSX2 card directory")
            else:
                add_installation(
                    root, "configured/portable PCSX2 installation", report_missing=True,
                )
        except OSError:
            pass

    try:
        from src.core.pcsx2_layout import find_pcsx2_config_dirs
        for root in find_pcsx2_config_dirs():
            add_installation(root, "standard PCSX2 installation", report_missing=False)
    except (ImportError, OSError) as exc:
        logger.warning("Could not inspect standard PCSX2 memory-card locations: %s", exc)

    if isinstance(custom_directories, (str, os.PathLike)):
        custom_directories = [custom_directories]
    for directory in custom_directories or ():
        add(directory, "custom directory")

    result = MemoryCardDiscovery()
    seen_cards = set()
    extensions = {".ps2", ".mcd", ".mc2", ".bin", ".mcr"}
    from .memory_card_folder import FolderMemoryCardError, inspect_folder_memory_card

    def add_folder_card(folder, source):
        try:
            inspect_folder_memory_card(folder)
        except (FolderMemoryCardError, OSError) as exc:
            result.directories.append(MemoryCardDirectory(
                str(folder), source, "unsupported", f"Folder-based card inspection failed: {exc}",
            ))
            return
        card = os.path.abspath(folder)
        identity = os.path.normcase(card)
        if identity not in seen_cards:
            seen_cards.add(identity)
            result.cards.append(card)

    for path, sources in candidates:
        source = ", ".join(dict.fromkeys(sources))
        try:
            if os.path.lexists(Path(path) / "_pcsx2_superblock"):
                add_folder_card(path, source)
                result.directories.append(MemoryCardDirectory(path, source, "available"))
                continue
            with os.scandir(path) as entries:
                for entry in entries:
                    try:
                        if entry.is_dir(follow_symlinks=False):
                            if (os.path.lexists(Path(entry.path) / "_pcsx2_superblock")
                                    or Path(entry.name).suffix.casefold() in extensions):
                                add_folder_card(entry.path, source)
                            continue
                        if Path(entry.name).suffix.casefold() not in extensions:
                            continue
                        if not entry.is_file():
                            continue
                    except OSError as exc:
                        result.directories.append(MemoryCardDirectory(
                            path, source, "inaccessible",
                            f"Could not inspect {entry.path}: {exc}",
                        ))
                        continue
                    card = os.path.abspath(entry.path)
                    identity = os.path.normcase(card)
                    if identity not in seen_cards:
                        seen_cards.add(identity)
                        result.cards.append(card)
            result.directories.append(MemoryCardDirectory(path, source, "available"))
        except FileNotFoundError:
            result.directories.append(MemoryCardDirectory(
                path, source, "missing", "Directory does not exist.",
            ))
        except OSError as exc:
            result.directories.append(MemoryCardDirectory(
                path, source, "inaccessible", f"Could not read directory: {exc}",
            ))

    result.cards.sort(key=lambda card: (Path(card).name.casefold(), card.casefold()))
    return result


def _require_absent_path(path: Path) -> None:
    try:
        path.lstat()
    except FileNotFoundError:
        return
    raise FileExistsError(errno.EEXIST, "File already exists", str(path))


def _require_created_regular_path(path: Path, identity: tuple) -> None:
    current = path.lstat()
    if (
        not stat.S_ISREG(current.st_mode)
        or getattr(current, "st_file_attributes", 0)
        & getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x400)
        or (current.st_dev, current.st_ino) != identity
    ):
        raise OSError("Memory card path changed during exclusive creation")


def _ensure_backup_directory(path: Path):
    """Create and snapshot every directory component without accepting links."""
    absolute = Path(os.path.abspath(path))
    chain = list(reversed(absolute.parents)) + [absolute]
    identities = []
    for directory in chain:
        created = False
        try:
            info = directory.lstat()
        except FileNotFoundError:
            try:
                directory.mkdir()
                created = True
            except FileExistsError:
                pass
            info = directory.lstat()
        if (
            not stat.S_ISDIR(info.st_mode) or stat.S_ISLNK(info.st_mode)
            or _is_reparse_point(info)
        ):
            raise MemoryCardError(
                f"Backup directory contains a linked or non-directory path: {directory}"
            )
        identities.append((directory, (info.st_dev, info.st_ino), created))
    _verify_backup_directory(identities)
    return identities


def _verify_backup_directory(identities):
    for directory, identity, _created in identities:
        info = directory.lstat()
        if (
            not stat.S_ISDIR(info.st_mode) or stat.S_ISLNK(info.st_mode)
            or _is_reparse_point(info)
            or (info.st_dev, info.st_ino) != identity
        ):
            raise MemoryCardError(f"Backup directory changed during the operation: {directory}")


def _backup_directory_fd(path: Path, identities):
    if os.name != "posix" or os.open not in getattr(os, "supports_dir_fd", set()):
        return None
    flags = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | getattr(os, "O_NOFOLLOW", 0)
    descriptor = os.open(path, flags)
    info = os.fstat(descriptor)
    if (info.st_dev, info.st_ino) != identities[-1][1]:
        os.close(descriptor)
        raise MemoryCardError(f"Backup directory changed while being opened: {path}")
    return descriptor


def _verify_created_backup(path, name, directory_fd, directory_identities, identity):
    _verify_backup_directory(directory_identities)
    if directory_fd is not None:
        info = os.stat(name, dir_fd=directory_fd, follow_symlinks=False)
        if (
            not stat.S_ISREG(info.st_mode) or _is_reparse_point(info)
            or (info.st_dev, info.st_ino) != identity
        ):
            raise MemoryCardError(f"Verified backup path changed during writing: {path}")
    _require_created_regular_path(path, identity)


def _sync_directory(path: Path) -> None:
    """Persist directory entries where POSIX directory fsync is supported."""
    if os.name != "posix":
        return
    try:
        fd = os.open(path, os.O_RDONLY | getattr(os, "O_DIRECTORY", 0))
        try:
            os.fsync(fd)
        finally:
            os.close(fd)
    except OSError as exc:
        unsupported = {
            errno.EINVAL,
            getattr(errno, "ENOTSUP", errno.EINVAL),
            getattr(errno, "ENOSYS", errno.EINVAL),
        }
        if exc.errno not in unsupported:
            raise
        logger.warning("Directory sync is not supported for %s: %s", path, exc)


def _sync_directory_fd(fd: int, path: Path) -> None:
    try:
        os.fsync(fd)
    except OSError as exc:
        unsupported = {
            errno.EINVAL,
            getattr(errno, "ENOTSUP", errno.EINVAL),
            getattr(errno, "ENOSYS", errno.EINVAL),
        }
        if exc.errno not in unsupported:
            raise
        logger.warning("Directory sync is not supported for %s: %s", path, exc)


def _stable_card_identity(identity):
    return identity[:4] + (identity[5],)


def _exchange_card_paths(first: Path, second: Path) -> bool:
    """Atomically exchange Linux directory entries when renameat2 is available."""
    if not sys.platform.startswith("linux") or first.parent != second.parent:
        return False
    libc = ctypes.CDLL(None, use_errno=True)
    renameat2 = getattr(libc, "renameat2", None)
    if renameat2 is None:
        return False
    renameat2.argtypes = (
        ctypes.c_int, ctypes.c_char_p, ctypes.c_int, ctypes.c_char_p, ctypes.c_uint,
    )
    renameat2.restype = ctypes.c_int
    before = first.parent.lstat()
    if not stat.S_ISDIR(before.st_mode) or stat.S_ISLNK(before.st_mode) or _is_reparse_point(before):
        raise MemoryCardError("Memory-card directory changed before staged replacement.")
    flags = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | getattr(os, "O_NOFOLLOW", 0)
    parent_fd = os.open(first.parent, flags)
    try:
        opened = os.fstat(parent_fd)
        if (opened.st_dev, opened.st_ino) != (before.st_dev, before.st_ino):
            raise MemoryCardError("Memory-card directory changed while being opened.")
        result = renameat2(
            parent_fd, os.fsencode(first.name),
            parent_fd, os.fsencode(second.name),
            2,  # RENAME_EXCHANGE
        )
        if result == 0:
            return True
        error = ctypes.get_errno()
        if error in (
            errno.ENOSYS, errno.EINVAL, getattr(errno, "EOPNOTSUPP", errno.EINVAL),
        ):
            return False
        raise OSError(error, os.strerror(error))
    finally:
        os.close(parent_fd)


def _replace_card_path_windows(staged: Path, destination: Path, expected_identity):
    """Atomically publish a verified image through a handle-relative rename."""
    if os.name != "nt":
        raise OSError("Handle-relative image publication is Windows-only.")
    import msvcrt
    from src.core.folder_card_fs_transaction import _windows

    source_fd = None
    source_handle = None
    parent_handle = None
    check_handle = None
    renamed = False
    try:
        source_handle = _windows.open_path(
            staged,
            access=(
                _windows.GENERIC_READ | _windows.DELETE
                | _windows.FILE_READ_ATTRIBUTES | _windows.FILE_WRITE_ATTRIBUTES
            ),
            share=_windows.FILE_SHARE_READ | _windows.FILE_SHARE_DELETE,
            flags=_windows.FILE_FLAG_OPEN_REPARSE_POINT,
        )
        source_fd = msvcrt.open_osfhandle(
            int(source_handle), os.O_RDONLY | getattr(os, "O_BINARY", 0),
        )
        source_handle = None
        source_info = os.fstat(source_fd)
        source_named = staged.lstat()
        if (
            not stat.S_ISREG(source_info.st_mode)
            or _path_identity(source_info)[:2] != expected_identity
            or _path_identity(source_named)[:2] != expected_identity
            or stat.S_ISLNK(source_named.st_mode)
            or _is_reparse_point(source_named)
        ):
            raise MemoryCardError("Staged image changed before atomic publication.")

        parent_handle = _windows.open_path(
            destination.parent,
            access=(
                _windows.FILE_LIST_DIRECTORY | _windows.FILE_READ_ATTRIBUTES
                | _windows.FILE_ADD_FILE | _windows.FILE_DELETE_CHILD
            ),
            share=(
                _windows.FILE_SHARE_READ | _windows.FILE_SHARE_WRITE
                | _windows.FILE_SHARE_DELETE
            ),
            flags=(
                _windows.FILE_FLAG_BACKUP_SEMANTICS
                | _windows.FILE_FLAG_OPEN_REPARSE_POINT
            ),
        )
        parent_identity, parent_attributes = _windows.identity(parent_handle)
        if (
            not parent_attributes & _windows.FILE_ATTRIBUTE_DIRECTORY
            or parent_attributes & _windows.FILE_ATTRIBUTE_REPARSE_POINT
        ):
            raise MemoryCardError("Destination parent is not a plain directory.")
        check_handle = _windows.open_path(
            destination.parent,
            access=_windows.FILE_READ_ATTRIBUTES,
            share=(
                _windows.FILE_SHARE_READ | _windows.FILE_SHARE_WRITE
                | _windows.FILE_SHARE_DELETE
            ),
            flags=_windows.FILE_FLAG_BACKUP_SEMANTICS | _windows.FILE_FLAG_OPEN_REPARSE_POINT,
        )
        if _windows.identity(check_handle)[0] != parent_identity:
            raise MemoryCardError("Destination parent changed before publication.")

        _windows.rename_handle_replace(
            msvcrt.get_osfhandle(source_fd), parent_handle, destination.name,
        )
        renamed = True
        return source_fd
    finally:
        if source_handle is not None:
            _windows.kernel32.CloseHandle(source_handle)
        if check_handle is not None:
            _windows.kernel32.CloseHandle(check_handle)
        if parent_handle is not None:
            _windows.kernel32.CloseHandle(parent_handle)
        if source_fd is not None and not renamed:
            os.close(source_fd)


def is_valid_memcard(path: str) -> bool:
    """Return True if the file looks like a PS2 memory card image."""
    try:
        p = Path(path)
        if not p.is_file():
            return False
        size = p.stat().st_size
        if size < MC_PAGE_SIZE:
            return False
        with open(path, "rb") as f:
            magic = f.read(len(MC_SUPERBLOCK_MAGIC))
        return magic == MC_SUPERBLOCK_MAGIC
    except OSError as exc:
        logger.warning("Could not inspect memory card %s: %s", path, exc)
        return False


def list_saves(memcard_path: str) -> List[SaveEntry]:
    """Return saves only after full read-only filesystem and ECC validation."""
    from src.core.memory_card_backend import (
        MemoryCardBackendError,
        inspect_memory_card,
    )
    try:
        inspection = inspect_memory_card(memcard_path)
    except (MemoryCardBackendError, OSError) as exc:
        logger.warning("Could not inspect memory card %s: %s", memcard_path, exc)
        raise MemoryCardError(f"Failed to inspect memory card: {exc}") from exc

    return [
        SaveEntry(
            name=save.dir_name,
            dir_name=save.dir_name,
            size_bytes=save.size_bytes,
            files=[file.relative_path for file in save.files],
        )
        for save in inspection.saves
    ]


def _safe_export_component(component: str) -> str:
    if (
        not component
        or component in (".", "..")
        or component.endswith((".", " "))
        or any(ord(char) < 32 or char in '<>:"/\\|?*' for char in component)
        or component.split(".")[0].upper() in (
            "CON", "PRN", "AUX", "NUL",
            *(f"COM{i}" for i in range(1, 10)), *(f"LPT{i}" for i in range(1, 10)),
        )
    ):
        raise MemoryCardError(
            f"Save contains a name that cannot be safely exported: {component!r}"
        )
    return component


def export_save_directory(
    memcard_path: str,
    save_name: str,
    dest_dir: str,
    *,
    progress=None,
    cancel=None,
    source_descriptor=None,
) -> str:
    """Extract one validated PS2 save as files plus a metadata sidecar.

    The source is never modified. The destination save directory is created
    exclusively; existing files and folders are never replaced. The hidden
    sidecar retains PS2 mode, attribute and timestamp metadata not represented
    by ordinary host filesystems.
    """
    from src.core.memory_card_backend import (
        MemoryCardBackendError,
        inspect_memory_card,
    )

    try:
        source_identity = card_file_identity(memcard_path, descriptor=source_descriptor)
        with _card_reader(memcard_path, source_descriptor) as source:
            inspection = inspect_memory_card(memcard_path, stream=source)
        if card_file_identity(memcard_path, descriptor=source_descriptor) != source_identity:
            raise MemoryCardError("Memory card changed during validation; export was stopped.")
        save = next(
            (item for item in inspection.saves if item.dir_name == save_name),
            None,
        )
        if save is None:
            raise MemoryCardError(f"Save {save_name!r} is not present on the validated card.")
        if cancel is not None and cancel():
            raise MemoryCardError("Save export cancelled before copying.")

        destination_root = Path(dest_dir)
        destination_root.mkdir(parents=True, exist_ok=True)
        root_info = destination_root.lstat()
        if (
            not stat.S_ISDIR(root_info.st_mode)
            or destination_root.is_symlink()
            or getattr(root_info, "st_file_attributes", 0)
            & getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x400)
        ):
            raise MemoryCardError("Export destination must be a regular, non-linked directory.")

        save_component = _safe_export_component(save.dir_name)
        output = destination_root / save_component
        output.mkdir()
        created = {output: (output.lstat().st_dev, output.lstat().st_ino, True)}
        metadata_name = ".ps2mm-save-metadata.json"
        file_paths = {}
        directories = {}

        def cleanup_created_paths():
            for path, (device, inode, is_directory) in reversed(tuple(created.items())):
                try:
                    info = path.lstat()
                    if (info.st_dev, info.st_ino) != (device, inode):
                        continue
                    if is_directory:
                        path.rmdir()
                    else:
                        path.unlink()
                except (FileNotFoundError, OSError):
                    pass

        def relative_components(relative_path):
            parts = relative_path.split("/")
            if len(parts) < 2 or parts[0] != save.dir_name:
                raise MemoryCardError("Save file path does not match its inspected directory.")
            return tuple(_safe_export_component(part) for part in parts[1:])

        try:
            for directory in save.directories:
                components = relative_components(directory.relative_path)
                directory_key = "/".join(components).casefold()
                previous = directories.get(directory_key)
                if previous is not None and previous[0] != components:
                    raise MemoryCardError("Save contains case-colliding directory names.")
                directories[directory_key] = (components, directory)
            for item in save.files:
                components = relative_components(item.relative_path)
                key = "/".join(components).casefold()
                if key == metadata_name.casefold() or key in file_paths:
                    raise MemoryCardError("Save contains duplicate or reserved export filenames.")
                file_paths[key] = (components, item)

            all_directory_keys = set(directories)
            for components, _item in file_paths.values():
                for index in range(1, len(components)):
                    parent_components = components[:index]
                    parent = "/".join(parent_components).casefold()
                    if parent not in all_directory_keys:
                        directories[parent] = (parent_components, None)
                        all_directory_keys.add(parent)
            for key in directories:
                if key in file_paths:
                    raise MemoryCardError("Save path is both a file and a directory.")

            def mkdir_owned(path):
                path.mkdir()
                info = path.lstat()
                if not stat.S_ISDIR(info.st_mode):
                    raise MemoryCardError("Export directory changed during extraction.")
                created[path] = (info.st_dev, info.st_ino, True)

            for components, _entry in sorted(
                directories.values(), key=lambda value: (len(value[0]), value[0]),
            ):
                parent = output
                for component in components:
                    child = parent / component
                    if not child.exists():
                        mkdir_owned(child)
                    elif not child.is_dir() or child.is_symlink():
                        raise MemoryCardError("Save contains a conflicting export path.")
                    parent = child
        except Exception:
            cleanup_created_paths()
            raise

        try:
            from mymc_py.ps2mc import ps2mc

            exported_files = []
            copied_bytes = 0
            from .memory_card_folder import _set_file_times_no_follow
            with _card_reader(memcard_path, source_descriptor) as source:
                mc = ps2mc(source, ignore_ecc=False)
                try:
                    for components, item in sorted(file_paths.values()):
                        card_file = mc.open(
                            b"/" + save_component.encode("latin-1")
                            + b"/" + b"/".join(part.encode("latin-1") for part in components),
                            "rb",
                        )
                        target = output.joinpath(*components)
                        digest = hashlib.sha256()
                        count = 0
                        try:
                            with target.open("xb") as exported:
                                info = os.fstat(exported.fileno())
                                created[target] = (info.st_dev, info.st_ino, False)
                                while True:
                                    if cancel is not None and cancel():
                                        raise MemoryCardError(
                                            "Save export cancelled during safe staging."
                                        )
                                    chunk = card_file.read(64 * 1024)
                                    if not chunk:
                                        break
                                    count += len(chunk)
                                    if count > item.size_bytes:
                                        raise MemoryCardError(
                                            f"Save file {item.relative_path!r} exceeded its inspected size."
                                        )
                                    digest.update(chunk)
                                    exported.write(chunk)
                                    copied_bytes += len(chunk)
                                    if progress is not None:
                                        progress(
                                            copied_bytes, max(1, save.size_bytes),
                                            f"Exporting {item.relative_path}",
                                        )
                                if item.modified_at is not None:
                                    _set_file_times_no_follow(
                                        target, exported.fileno(),
                                        item.modified_at.timestamp(),
                                    )
                                    exported.flush()
                                exported.flush()
                                os.fsync(exported.fileno())
                        finally:
                            card_file.close()
                        if count != item.size_bytes:
                            raise MemoryCardError(
                                f"Save file {item.relative_path!r} changed or was truncated during export."
                            )
                        exported_files.append({
                            "path": "/".join(components),
                            "size_bytes": count,
                            "attributes": item.attributes,
                            "mode": item.mode,
                            "created_at": item.created_at.isoformat()
                            if item.created_at else None,
                            "modified_at": item.modified_at.isoformat()
                            if item.modified_at else None,
                            "sha256": digest.hexdigest(),
                        })
                finally:
                    mc.close()

            manifest = {
                "format": "ps2mm-extracted-save",
                "version": 1,
                "save_directory": save.dir_name,
                "attributes": save.attributes,
                "mode": save.mode,
                "created_at": save.created_at.isoformat() if save.created_at else None,
                "modified_at": save.modified_at.isoformat() if save.modified_at else None,
                "directories": [
                    {
                        "path": "/".join(components),
                        "attributes": entry.attributes if entry else None,
                        "mode": entry.mode if entry else None,
                        "created_at": entry.created_at.isoformat()
                        if entry and entry.created_at else None,
                        "modified_at": entry.modified_at.isoformat()
                        if entry and entry.modified_at else None,
                    }
                    for components, entry in sorted(
                        directories.values(), key=lambda value: value[0],
                    )
                ],
                "files": exported_files,
            }
            metadata_path = output / metadata_name
            with metadata_path.open("xb") as metadata:
                info = os.fstat(metadata.fileno())
                created[metadata_path] = (info.st_dev, info.st_ino, False)
                metadata.write(
                    (json.dumps(manifest, ensure_ascii=False, indent=2) + "\n").encode("utf-8")
                )
                metadata.flush()
                os.fsync(metadata.fileno())

            actual_files = set()
            actual_directories = set()

            def walk_error(exc):
                raise exc

            for current, dirnames, filenames in os.walk(
                output, topdown=True, followlinks=False, onerror=walk_error,
            ):
                current_path = Path(current)
                for directory_name in dirnames:
                    child = current_path / directory_name
                    info = child.lstat()
                    if (
                        not stat.S_ISDIR(info.st_mode)
                        or child.is_symlink()
                        or getattr(info, "st_file_attributes", 0)
                        & getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x400)
                    ):
                        raise MemoryCardError("Export contains a linked or unexpected directory.")
                    actual_directories.add(child.relative_to(output).as_posix().casefold())
                for filename in filenames:
                    child = current_path / filename
                    info = child.lstat()
                    if (
                        not stat.S_ISREG(info.st_mode)
                        or child.is_symlink()
                        or getattr(info, "st_file_attributes", 0)
                        & getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x400)
                    ):
                        raise MemoryCardError("Export contains a linked or unexpected file.")
                    actual_files.add(child.relative_to(output).as_posix().casefold())
            expected_files = {
                "/".join(components).casefold()
                for components, _item in file_paths.values()
            } | {metadata_name.casefold()}
            expected_directories = set(directories)
            if actual_files != expected_files or actual_directories != expected_directories:
                raise MemoryCardError("Extracted save layout did not match the validated contents.")
            if json.loads(metadata_path.read_text(encoding="utf-8")) != manifest:
                raise MemoryCardError("Export metadata sidecar failed validation.")
            for item in exported_files:
                path = output.joinpath(*item["path"].split("/"))
                if path.stat().st_size != item["size_bytes"]:
                    raise MemoryCardError(f"Exported file {item['path']!r} failed size validation.")
                digest = hashlib.sha256()
                with path.open("rb") as exported:
                    for chunk in iter(lambda: exported.read(64 * 1024), b""):
                        digest.update(chunk)
                if digest.hexdigest() != item["sha256"]:
                    raise MemoryCardError(f"Exported file {item['path']!r} failed hash validation.")

            if save.modified_at is not None and os.name != "nt":
                timestamp = save.modified_at.timestamp()
                os.utime(output, (timestamp, timestamp), follow_symlinks=False)
            if card_file_identity(memcard_path, descriptor=source_descriptor) != source_identity:
                raise MemoryCardError(
                    "Memory card changed during extraction; review the exported files before relying on them."
                )
            return str(output)
        except Exception:
            for path, (device, inode, is_directory) in reversed(tuple(created.items())):
                try:
                    info = path.lstat()
                    if (info.st_dev, info.st_ino) != (device, inode):
                        continue
                    if is_directory:
                        path.rmdir()
                    else:
                        path.unlink()
                except (FileNotFoundError, OSError):
                    pass
            raise
    except Exception as exc:
        if isinstance(exc, MemoryCardError):
            raise
        logger.warning(
            "Failed to extract save %r from memory card %s to %s: %s",
            save_name, memcard_path, dest_dir, exc,
        )
        raise MemoryCardError(f"Save extraction failed: {exc}") from exc


_EXTRACTED_SAVE_METADATA = ".ps2mm-save-metadata.json"
_EXTRACTED_SAVE_MANIFEST_LIMIT = 1024 * 1024
_EXTRACTED_SAVE_ENTRY_LIMIT = 10000
_PS2_TIMEZONE = timezone(timedelta(hours=9))


def _path_identity(info):
    return (
        info.st_dev, info.st_ino, info.st_mode, info.st_size,
        info.st_mtime_ns, info.st_ctime_ns,
    )


def _is_reparse_point(info):
    return bool(
        getattr(info, "st_file_attributes", 0)
        & getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x400)
    )


def _manifest_datetime(value, field_name):
    if value is None:
        return None
    if not isinstance(value, str):
        raise MemoryCardError(f"Save metadata has an invalid {field_name} timestamp.")
    try:
        result = datetime.fromisoformat(value)
    except ValueError as exc:
        raise MemoryCardError(f"Save metadata has an invalid {field_name} timestamp.") from exc
    if result.tzinfo is None or result.utcoffset() is None:
        raise MemoryCardError(f"Save metadata has a timezone-free {field_name} timestamp.")
    return result.astimezone(timezone.utc)


def _manifest_component(value):
    if not isinstance(value, str):
        raise MemoryCardError("Save metadata contains a non-text path component.")
    component = _safe_export_component(value)
    try:
        encoded = component.encode("latin-1")
    except UnicodeEncodeError as exc:
        raise MemoryCardError(
            f"Save path component {component!r} cannot be represented on a PS2 card."
        ) from exc
    if len(encoded) > 32:
        raise MemoryCardError(f"Save path component {component!r} exceeds 32 card bytes.")
    return component


def _manifest_relative_path(value):
    if (
        not isinstance(value, str) or not value or value.startswith("/")
        or "\\" in value or "\x00" in value
    ):
        raise MemoryCardError("Save metadata contains an unsafe relative path.")
    parts = value.split("/")
    if any(part in ("", ".", "..") for part in parts):
        raise MemoryCardError("Save metadata contains an unsafe relative path.")
    components = tuple(_manifest_component(part) for part in parts)
    return components


def _manifest_int(value, name, *, maximum=0xFFFFFFFF):
    if type(value) is not int or not 0 <= value <= maximum:
        raise MemoryCardError(f"Save metadata contains an invalid {name}.")
    return value


def _read_extracted_save(source_directory):
    """Validate and snapshot an extracted-save folder without following links."""
    root = Path(source_directory).expanduser()
    try:
        root_info = root.lstat()
        if (
            not stat.S_ISDIR(root_info.st_mode) or stat.S_ISLNK(root_info.st_mode)
            or _is_reparse_point(root_info)
        ):
            raise MemoryCardError("Extracted save source must be a regular, non-linked directory.")
        root = root.resolve(strict=True)
        metadata_path = root / _EXTRACTED_SAVE_METADATA
        metadata_info = metadata_path.lstat()
        if (
            not stat.S_ISREG(metadata_info.st_mode) or stat.S_ISLNK(metadata_info.st_mode)
            or _is_reparse_point(metadata_info)
            or metadata_info.st_size > _EXTRACTED_SAVE_MANIFEST_LIMIT
        ):
            raise MemoryCardError("Save metadata is missing, linked, or too large.")
        flags = os.O_RDONLY | getattr(os, "O_BINARY", 0) | getattr(os, "O_NOFOLLOW", 0)
        descriptor = os.open(metadata_path, flags)
        with os.fdopen(descriptor, "rb") as stream:
            opened = os.fstat(stream.fileno())
            if (
                not stat.S_ISREG(opened.st_mode)
                or _path_identity(opened) != _path_identity(metadata_info)
            ):
                raise MemoryCardError("Save metadata changed while being opened.")
            raw_manifest = stream.read(_EXTRACTED_SAVE_MANIFEST_LIMIT + 1)
            if len(raw_manifest) > _EXTRACTED_SAVE_MANIFEST_LIMIT:
                raise MemoryCardError("Save metadata exceeds the safe import limit.")
            if _path_identity(os.fstat(stream.fileno())) != _path_identity(metadata_info):
                raise MemoryCardError("Save metadata changed while being read.")

        def unique_keys(items):
            result = {}
            for key, value in items:
                if key in result:
                    raise MemoryCardError("Save metadata contains duplicate object keys.")
                result[key] = value
            return result

        try:
            manifest = json.loads(
                raw_manifest.decode("utf-8"), object_pairs_hook=unique_keys,
            )
        except (json.JSONDecodeError, UnicodeDecodeError, RecursionError) as exc:
            raise MemoryCardError(f"Save metadata is malformed: {exc}") from exc
        required_fields = {
            "format", "version", "save_directory", "attributes", "mode",
            "modified_at", "directories", "files",
        }
        allowed_fields = required_fields | {"created_at"}
        if (
            not isinstance(manifest, dict)
            or not required_fields.issubset(manifest)
            or not set(manifest).issubset(allowed_fields)
            or manifest["format"] != "ps2mm-extracted-save"
            or type(manifest["version"]) is not int
            or manifest["version"] != 1
        ):
            raise MemoryCardError("Save metadata format or version is unsupported.")
        directory_id = _manifest_component(manifest["save_directory"])
        root_attributes = _manifest_int(manifest["attributes"], "directory attributes")
        root_mode = _manifest_int(manifest["mode"], "directory mode", maximum=0xFFFF)
        root_created = _manifest_datetime(manifest.get("created_at"), "creation")
        root_modified = _manifest_datetime(manifest["modified_at"], "modification")
        file_records = manifest["files"]
        directory_records = manifest["directories"]
        if (
            not isinstance(file_records, list) or not isinstance(directory_records, list)
            or len(file_records) > _EXTRACTED_SAVE_ENTRY_LIMIT
            or len(directory_records) > _EXTRACTED_SAVE_ENTRY_LIMIT
        ):
            raise MemoryCardError("Save metadata has too many or invalid entries.")

        files_by_key = {}
        total_size = 0
        for record in file_records:
            fields = {
                "path", "size_bytes", "attributes", "mode",
                "modified_at", "sha256",
            }
            if (
                not isinstance(record, dict) or not fields.issubset(record)
                or not set(record).issubset(fields | {"created_at", "order"})
            ):
                raise MemoryCardError("Save metadata contains an invalid file record.")
            components = _manifest_relative_path(record["path"])
            key = "/".join(components).casefold()
            if key == _EXTRACTED_SAVE_METADATA.casefold() or key in files_by_key:
                raise MemoryCardError("Save metadata contains duplicate or reserved file paths.")
            digest = record["sha256"]
            if (
                not isinstance(digest, str) or len(digest) != 64
                or any(char not in "0123456789abcdefABCDEF" for char in digest)
            ):
                raise MemoryCardError("Save metadata contains an invalid file digest.")
            size = _manifest_int(record["size_bytes"], "file size", maximum=64 * 1024 * 1024)
            order = (
                _manifest_int(record["order"], "file order")
                if "order" in record else None
            )
            total_size += size
            if total_size > 64 * 1024 * 1024:
                raise MemoryCardError("Save exceeds the maximum supported card capacity.")
            files_by_key[key] = (
                components, size,
                _manifest_int(record["attributes"], "file attributes"),
                _manifest_int(record["mode"], "file mode", maximum=0xFFFF),
                _manifest_datetime(record.get("created_at"), "creation"),
                _manifest_datetime(record["modified_at"], "modification"),
                digest.lower(), order,
            )

        directories_by_key = {}
        for record in directory_records:
            fields = {"path", "attributes", "mode", "modified_at"}
            if (
                not isinstance(record, dict) or not fields.issubset(record)
                or not set(record).issubset(fields | {"created_at"})
            ):
                raise MemoryCardError("Save metadata contains an invalid directory record.")
            components = _manifest_relative_path(record["path"])
            key = "/".join(components).casefold()
            if key in directories_by_key or key in files_by_key:
                raise MemoryCardError("Save metadata contains duplicate or conflicting paths.")
            attributes = record["attributes"]
            mode = record["mode"]
            if attributes is not None:
                attributes = _manifest_int(attributes, "directory attributes")
            if mode is not None:
                mode = _manifest_int(mode, "directory mode", maximum=0xFFFF)
            directories_by_key[key] = (
                components, attributes, mode,
                _manifest_datetime(record.get("created_at"), "creation"),
                _manifest_datetime(record["modified_at"], "modification"),
            )

        for components, *_ in files_by_key.values():
            for index in range(1, len(components)):
                parent_key = "/".join(components[:index]).casefold()
                if parent_key not in directories_by_key:
                    raise MemoryCardError("Save metadata omits a parent directory.")
        for components, *_ in directories_by_key.values():
            for index in range(1, len(components)):
                parent_key = "/".join(components[:index]).casefold()
                if parent_key not in directories_by_key:
                    raise MemoryCardError("Save metadata omits a parent directory.")

        actual_files = {}
        actual_directories = {}
        def walk_error(exc):
            raise exc

        for current, dirnames, filenames in os.walk(
            root, topdown=True, followlinks=False, onerror=walk_error,
        ):
            current_path = Path(current)
            dirnames.sort()
            filenames.sort()
            for name in tuple(dirnames):
                path = current_path / name
                info = path.lstat()
                if (
                    not stat.S_ISDIR(info.st_mode) or stat.S_ISLNK(info.st_mode)
                    or _is_reparse_point(info)
                ):
                    raise MemoryCardError("Extracted save contains a linked or special directory.")
                relative = path.relative_to(root).as_posix()
                components = _manifest_relative_path(relative)
                key = "/".join(components).casefold()
                if key in actual_directories or key in actual_files:
                    raise MemoryCardError("Extracted save contains case-colliding paths.")
                actual_directories[key] = (relative, path, _path_identity(info))
                if len(actual_directories) > _EXTRACTED_SAVE_ENTRY_LIMIT:
                    raise MemoryCardError("Extracted save contains too many directories.")
            for name in filenames:
                path = current_path / name
                info = path.lstat()
                if (
                    not stat.S_ISREG(info.st_mode) or stat.S_ISLNK(info.st_mode)
                    or _is_reparse_point(info)
                ):
                    raise MemoryCardError("Extracted save contains a linked or special file.")
                relative = path.relative_to(root).as_posix()
                if relative == _EXTRACTED_SAVE_METADATA:
                    continue
                components = _manifest_relative_path(relative)
                key = "/".join(components).casefold()
                if key in actual_files or key in actual_directories:
                    raise MemoryCardError("Extracted save contains case-colliding paths.")
                actual_files[key] = (relative, path, info)
                if len(actual_files) > _EXTRACTED_SAVE_ENTRY_LIMIT:
                    raise MemoryCardError("Extracted save contains too many files.")

        if (
            set(actual_files) != set(files_by_key)
            or set(actual_directories) != set(directories_by_key)
        ):
            raise MemoryCardError("Extracted save contents do not match the metadata manifest.")

        import_files = []
        for key, (
            components, size, attributes, mode, created, modified, expected_hash, order,
        ) in files_by_key.items():
            relative, path, info = actual_files[key]
            if relative != "/".join(components) or info.st_size != size:
                raise MemoryCardError(f"Save file {relative!r} does not match its manifest.")
            flags = os.O_RDONLY | getattr(os, "O_BINARY", 0) | getattr(os, "O_NOFOLLOW", 0)
            descriptor = os.open(path, flags)
            digest = hashlib.sha256()
            count = 0
            with os.fdopen(descriptor, "rb") as stream:
                opened = os.fstat(stream.fileno())
                if (
                    not stat.S_ISREG(opened.st_mode)
                    or _path_identity(opened) != _path_identity(info)
                ):
                    raise MemoryCardError(f"Save file {relative!r} changed while opening.")
                for chunk in iter(lambda: stream.read(64 * 1024), b""):
                    count += len(chunk)
                    if count > size:
                        raise MemoryCardError(f"Save file {relative!r} exceeds its manifest size.")
                    digest.update(chunk)
                if _path_identity(os.fstat(stream.fileno())) != _path_identity(info):
                    raise MemoryCardError(f"Save file {relative!r} changed while validating.")
            if count != size or digest.hexdigest() != expected_hash:
                raise MemoryCardError(f"Save file {relative!r} failed size or hash validation.")
            import_files.append(_SaveImportFile(
                relative_path="/".join(components),
                source_path=path,
                size_bytes=size,
                attributes=attributes,
                mode=mode,
                created_at=created,
                modified_at=modified,
                sha256=expected_hash,
                identity=_path_identity(info),
                order=order,
            ))

        import_directories = []
        for key, (components, attributes, mode, created, modified) in directories_by_key.items():
            relative, path, identity = actual_directories[key]
            if relative != "/".join(components):
                raise MemoryCardError("Save directory structure does not match its manifest.")
            import_directories.append(_SaveImportDirectory(
                relative_path=relative,
                attributes=attributes,
                mode=mode,
                created_at=created,
                modified_at=modified,
                identity=identity,
            ))

        # One minimum allocation cluster per imported directory/file chain.
        estimated_size = sum(
            ((item.size_bytes + 1023) // 1024) * 1024
            for item in import_files if item.size_bytes
        ) + (len(import_directories) + 1) * 1024
        metadata_info_after = metadata_path.lstat()
        root_info_after = root.lstat()
        if (
            _path_identity(metadata_info_after) != _path_identity(metadata_info)
            or _path_identity(root_info_after) != _path_identity(root_info)
        ):
            raise MemoryCardError("Extracted save changed during validation.")
        return _SaveImportPlan(
            root=root,
            root_identity=_path_identity(root_info),
            metadata_identity=_path_identity(metadata_info),
            directory_id=directory_id,
            attributes=root_attributes,
            mode=root_mode,
            created_at=root_created,
            modified_at=root_modified,
            files=tuple(import_files),
            directories=tuple(import_directories),
            total_size_bytes=total_size,
            estimated_size_bytes=estimated_size,
        )
    except MemoryCardError:
        raise
    except (OSError, ValueError, TypeError, OverflowError) as exc:
        raise MemoryCardError(f"Could not validate extracted save: {exc}") from exc


def extracted_save_identity(source_directory: str):
    """Return an opaque, validated snapshot for a later confirmed import."""
    return _read_extracted_save(source_directory)


def preview_extracted_save_import(source_directory: str, memcard_path: str) -> SaveImportPreview:
    """Return a validated save summary and target-card capacity/conflict state."""
    from src.core.memory_card_backend import inspect_memory_card

    plan = _read_extracted_save(source_directory)
    inspection = inspect_memory_card(memcard_path)
    case_matches = [
        save for save in inspection.saves
        if save.dir_name.casefold() == plan.directory_id.casefold()
    ]
    if len(case_matches) > 1:
        raise MemoryCardError("Target card contains ambiguous save directory IDs.")
    warnings = []
    missing_created = int(plan.created_at is None) + sum(
        item.created_at is None for item in (*plan.files, *plan.directories)
    )
    missing_modified = int(plan.modified_at is None) + sum(
        item.modified_at is None for item in (*plan.files, *plan.directories)
    )
    missing_modes = sum(
        item.mode is None or item.attributes is None
        for item in plan.directories
    )
    if missing_created:
        warnings.append(
            f"Creation timestamps are unavailable for {missing_created} item(s); "
            "the card assigns new times."
        )
    if missing_modified:
        warnings.append(
            f"Modification timestamps are unavailable for {missing_modified} item(s); "
            "the card assigns new times."
        )
    if missing_modes:
        warnings.append(
            f"Permissions or attributes are unavailable for {missing_modes} directory(ies)."
        )
    return SaveImportPreview(
        directory_id=plan.directory_id,
        file_count=len(plan.files),
        total_size_bytes=plan.total_size_bytes,
        estimated_size_bytes=plan.estimated_size_bytes,
        free_bytes=inspection.free_bytes,
        replaces_existing=bool(case_matches),
        metadata_warnings=tuple(warnings),
    )


def _ps2_timestamp(value):
    if value is None:
        return None
    local = value.astimezone(_PS2_TIMEZONE)
    return [local.second, local.minute, local.hour, local.day, local.month, local.year]


def _set_imported_entry_metadata(mc, path, *, mode, attributes, created_at, modified_at):
    entry = mc.get_dirent(path)
    updates = [None] * len(entry)
    if mode is not None:
        updates[0] = mode
    if created_at is not None:
        updates[3] = _ps2_timestamp(created_at)
    if modified_at is not None:
        updates[6] = _ps2_timestamp(modified_at)
    if attributes is not None:
        updates[7] = attributes
    mc.set_dirent(path, updates)


def _open_exclusive_card_access(path):
    """Prevent competing writers and verify the opened path is the card."""
    flags = os.O_RDWR | getattr(os, "O_BINARY", 0) | getattr(os, "O_NOFOLLOW", 0)
    descriptor = None
    native_handle = None
    try:
        if os.name == "nt":
            import msvcrt
            from src.core.folder_card_fs_transaction import _windows

            native_handle = _windows.open_path(
                path,
                access=_windows.GENERIC_READ | _windows.GENERIC_WRITE | _windows.DELETE,
                share=_windows.FILE_SHARE_READ | _windows.FILE_SHARE_DELETE,
                flags=_windows.FILE_FLAG_OPEN_REPARSE_POINT,
            )
            descriptor = msvcrt.open_osfhandle(int(native_handle), flags)
            native_handle = None
        else:
            descriptor = os.open(path, flags)
        opened = os.fstat(descriptor)
        named = Path(path).lstat()
        if (
            not stat.S_ISREG(opened.st_mode) or stat.S_ISLNK(named.st_mode)
            or _is_reparse_point(named)
            or _path_identity(opened) != _path_identity(named)
        ):
            raise MemoryCardError("Memory card path changed or is not a regular file.")
        if os.name != "nt":
            import fcntl
            fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
        return descriptor
    except BaseException as exc:
        if descriptor is not None:
            try:
                os.close(descriptor)
            except OSError:
                pass
        if native_handle is not None:
            try:
                from src.core.folder_card_fs_transaction import _windows
                _windows.kernel32.CloseHandle(native_handle)
            except OSError:
                pass
        if not isinstance(exc, OSError):
            raise
        raise MemoryCardError(
            "Could not obtain exclusive access to the card. Close PCSX2 and retry."
        ) from exc


def _close_exclusive_card_access(descriptor):
    try:
        if os.name != "nt":
            import fcntl
            fcntl.flock(descriptor, fcntl.LOCK_UN)
    finally:
        os.close(descriptor)


def import_extracted_save_directory(
    source_directory: str,
    memcard_path: str,
    *,
    replace_existing: bool = False,
    expected_destination_identity: tuple | None = None,
    expected_source_identity=None,
    expected_save_id: str | None = None,
    progress=None,
    cancel=None,
) -> str:
    """Import one validated extracted save through a staged mymc filesystem write.

    The original card is not modified during staging. A verified full-card
    backup is required before the staged, filesystem/ECC-checked image is
    atomically installed. This operation remains unverified for independent
    interoperability and must not be presented as production-validated.

    For a confirmed restore, pass the snapshot from extracted_save_identity
    and the confirmed directory ID. The parsed plan must match both, and that
    exact save must still exist and be explicitly authorized for replacement.
    """
    from src.core.memory_card_backend import inspect_memory_card
    from mymc_py.ps2mc import ps2mc
    from mymc_py.ps2mc_dir import DF_EXISTS, mode_is_dir, mode_is_file

    if not callable(progress) and progress is not None:
        raise TypeError("progress must be callable or None.")
    if not callable(cancel) and cancel is not None:
        raise TypeError("cancel must be callable or None.")
    plan = _read_extracted_save(source_directory)
    if cancel is not None and cancel():
        raise MemoryCardError("Save import cancelled before staging.")
    if expected_source_identity is not None and plan != expected_source_identity:
        raise MemoryCardError("Extracted save changed after preview; no import was attempted.")
    if expected_save_id is not None and plan.directory_id != expected_save_id:
        raise MemoryCardError("Extracted save ID does not match the confirmed save.")
    destination = Path(memcard_path).expanduser()
    descriptor = None
    try:
        initial_info = destination.lstat()
        if (
            not stat.S_ISREG(initial_info.st_mode) or stat.S_ISLNK(initial_info.st_mode)
            or _is_reparse_point(initial_info)
        ):
            raise MemoryCardError("Destination card must be a regular, non-linked file.")
        destination = destination.resolve(strict=True)
        descriptor = _open_exclusive_card_access(destination)
        destination_identity = card_file_identity(
            str(destination), descriptor=descriptor,
        )
        if (
            expected_destination_identity is not None
            and destination_identity != expected_destination_identity
        ):
            raise MemoryCardError("Destination card changed after the import preview.")
    except MemoryCardError:
        if descriptor is not None:
            _close_exclusive_card_access(descriptor)
        raise
    except OSError as exc:
        if descriptor is not None:
            _close_exclusive_card_access(descriptor)
        raise MemoryCardError(f"Could not access destination card: {exc}") from exc

    staged_path = None
    staged_path_file_identity = None
    backup_path = ""
    try:
        with _card_reader(destination, descriptor) as locked_card:
            inspection = inspect_memory_card(destination, stream=locked_card)
        matches = [
            save for save in inspection.saves
            if save.dir_name.casefold() == plan.directory_id.casefold()
        ]
        if len(matches) > 1:
            raise MemoryCardError("Destination card has ambiguous save directory IDs.")
        if matches and matches[0].dir_name != plan.directory_id:
            raise MemoryCardError(
                "Destination contains a case-colliding save ID; import is unsafe."
            )
        if expected_save_id is not None and (not matches or not replace_existing):
            raise MemoryCardError("Confirmed save no longer exists or replacement was not authorized.")
        if matches and not replace_existing:
            raise MemoryCardError(
                f"Save {plan.directory_id} already exists; review the replacement before continuing."
            )
        if not matches and plan.estimated_size_bytes > inspection.free_bytes:
            raise MemoryCardError("Destination card does not have enough free space for this save.")
        if card_file_identity(str(destination), descriptor=descriptor) != destination_identity:
            raise MemoryCardError("Destination card changed during import validation.")

        fd, staged_name = tempfile.mkstemp(
            dir=str(destination.parent),
            prefix=f".{destination.name}.save-import-",
            suffix=".tmp",
        )
        staged_path = Path(staged_name)
        staged_info = os.fstat(fd)
        staged_path_file_identity = (staged_info.st_dev, staged_info.st_ino)
        with os.fdopen(fd, "wb") as staged, _card_reader(destination, descriptor) as original:
            if card_file_identity(str(destination), descriptor=descriptor) != destination_identity:
                raise MemoryCardError("Destination card changed before staging.")
            original.seek(0)
            shutil.copyfileobj(original, staged, length=1024 * 1024)
            staged.flush()
            os.fsync(staged.fileno())
        shutil.copystat(destination, staged_path)
        if card_file_identity(str(destination), descriptor=descriptor) != destination_identity:
            raise MemoryCardError("Destination card changed while staging; no write was attempted.")

        with staged_path.open("r+b") as stream:
            mc = ps2mc(stream, ignore_ecc=False)
            try:
                if matches:
                    def remove_tree(path):
                        directory = mc.dir_open(path)
                        children = []
                        try:
                            for index in range(2, len(directory)):
                                entry = directory[index]
                                if entry[0] & DF_EXISTS:
                                    children.append((entry[8], mode_is_dir(entry[0])))
                        finally:
                            directory.close()
                        for name, is_directory in children:
                            child_path = path.rstrip(b"/") + b"/" + name
                            if is_directory:
                                remove_tree(child_path)
                            mc.remove(child_path)

                    existing_path = b"/" + plan.directory_id.encode("latin-1")
                    remove_tree(existing_path)
                    mc.remove(existing_path)
                if plan.estimated_size_bytes > mc.get_free_space():
                    raise MemoryCardError(
                        "Destination card does not have enough free space after conflict review."
                    )
                root_path = b"/" + plan.directory_id.encode("latin-1")
                mc.mkdir(root_path)
                staged_bytes = 0
                for directory in sorted(
                    plan.directories,
                    key=lambda item: (item.relative_path.count("/"), item.relative_path),
                ):
                    card_path = root_path + b"/" + directory.relative_path.encode("latin-1")
                    mc.mkdir(card_path)
                for item in plan.files:
                    card_file_path = root_path + b"/" + item.relative_path.encode("latin-1")
                    flags = (
                        os.O_RDONLY | getattr(os, "O_BINARY", 0)
                        | getattr(os, "O_NOFOLLOW", 0)
                    )
                    source_fd = os.open(item.source_path, flags)
                    digest = hashlib.sha256()
                    count = 0
                    with os.fdopen(source_fd, "rb") as source:
                        info = os.fstat(source.fileno())
                        if (
                            not stat.S_ISREG(info.st_mode)
                            or _path_identity(info) != item.identity
                        ):
                            raise MemoryCardError(
                                f"Save file {item.relative_path!r} changed after preview."
                            )
                        output = mc.open(card_file_path, "wb")
                        try:
                            for chunk in iter(lambda: source.read(64 * 1024), b""):
                                if cancel is not None and cancel():
                                    raise MemoryCardError(
                                        "Save import cancelled during safe staging."
                                    )
                                count += len(chunk)
                                if count > item.size_bytes:
                                    raise MemoryCardError(
                                        f"Save file {item.relative_path!r} changed while importing."
                                    )
                                digest.update(chunk)
                                output.write(chunk)
                                staged_bytes += len(chunk)
                                if progress is not None:
                                    progress(
                                        staged_bytes,
                                        max(1, plan.total_size_bytes),
                                        f"Staging {item.relative_path}",
                                    )
                        finally:
                            output.close()
                        if (
                            count != item.size_bytes
                            or digest.hexdigest() != item.sha256
                            or _path_identity(os.fstat(source.fileno())) != item.identity
                        ):
                            raise MemoryCardError(
                                f"Save file {item.relative_path!r} failed import verification."
                            )
                for item in plan.files:
                    card_file_path = root_path + b"/" + item.relative_path.encode("latin-1")
                    _set_imported_entry_metadata(
                        mc, card_file_path, mode=item.mode, attributes=item.attributes,
                        created_at=item.created_at, modified_at=item.modified_at,
                    )
                for item in sorted(
                    plan.directories,
                    key=lambda value: (value.relative_path.count("/"), value.relative_path),
                    reverse=True,
                ):
                    card_path = root_path + b"/" + item.relative_path.encode("latin-1")
                    _set_imported_entry_metadata(
                        mc, card_path, mode=item.mode, attributes=item.attributes,
                        created_at=item.created_at, modified_at=item.modified_at,
                    )
                _set_imported_entry_metadata(
                    mc, root_path, mode=plan.mode, attributes=plan.attributes,
                    created_at=plan.created_at, modified_at=plan.modified_at,
                )
                mc.flush()
            finally:
                mc.close()
            stream.flush()
            os.fsync(stream.fileno())

        if card_file_identity(str(destination), descriptor=descriptor) != destination_identity:
            raise MemoryCardError("Destination card changed while the save was staged.")
        staged_inspection = inspect_memory_card(staged_path)
        imported = next(
            (save for save in staged_inspection.saves if save.dir_name == plan.directory_id),
            None,
        )
        if imported is None:
            raise MemoryCardError("Staged card does not contain the imported save.")
        imported_files = {
            item.relative_path[len(plan.directory_id) + 1:]: item
            for item in imported.files
        }
        expected_files = {item.relative_path: item for item in plan.files}
        if (
            imported.size_bytes != plan.total_size_bytes
            or set(imported_files) != set(expected_files)
        ):
            raise MemoryCardError("Staged card filesystem does not match the imported save.")
        for relative_path, expected in expected_files.items():
            actual = imported_files[relative_path]
            if (
                actual.size_bytes != expected.size_bytes
                or (expected.mode is not None and actual.mode != expected.mode)
                or (expected.attributes is not None and actual.attributes != expected.attributes)
                or (expected.created_at is not None and actual.created_at != expected.created_at)
                or (expected.modified_at is not None and actual.modified_at != expected.modified_at)
            ):
                raise MemoryCardError(
                    f"Staged save file {relative_path!r} did not preserve its metadata."
                )
        imported_directories = {
            item.relative_path[len(plan.directory_id) + 1:]: item
            for item in imported.directories
        }
        expected_directories = {
            item.relative_path: item for item in plan.directories
        }
        if set(imported_directories) != set(expected_directories):
            raise MemoryCardError("Staged save directories do not match the import manifest.")
        for relative_path, expected in expected_directories.items():
            actual = imported_directories[relative_path]
            if (
                (expected.mode is not None and actual.mode != expected.mode)
                or (expected.attributes is not None and actual.attributes != expected.attributes)
                or (expected.created_at is not None and actual.created_at != expected.created_at)
                or (expected.modified_at is not None and actual.modified_at != expected.modified_at)
            ):
                raise MemoryCardError(
                    f"Staged save directory {relative_path!r} did not preserve its metadata."
                )
        if plan.mode is not None and imported.mode != plan.mode:
            raise MemoryCardError("Staged save directory mode did not preserve its metadata.")
        if plan.attributes is not None and imported.attributes != plan.attributes:
            raise MemoryCardError("Staged save directory attributes did not preserve metadata.")
        if plan.created_at is not None and imported.created_at != plan.created_at:
            raise MemoryCardError("Staged save directory creation time did not preserve metadata.")
        if plan.modified_at is not None and imported.modified_at != plan.modified_at:
            raise MemoryCardError("Staged save directory modification time did not preserve metadata.")
        with staged_path.open("rb") as stream:
            mc = ps2mc(stream, ignore_ecc=False)
            try:
                for item in plan.files:
                    card_file_path = (
                        b"/" + plan.directory_id.encode("latin-1") + b"/"
                        + item.relative_path.encode("latin-1")
                    )
                    imported_file = mc.open(card_file_path, "rb")
                    digest = hashlib.sha256()
                    try:
                        for chunk in iter(lambda: imported_file.read(64 * 1024), b""):
                            digest.update(chunk)
                    finally:
                        imported_file.close()
                    if digest.hexdigest() != item.sha256:
                        raise MemoryCardError(
                            f"Staged save file {item.relative_path!r} failed hash validation."
                        )
            finally:
                mc.close()
        if (
            _path_identity(plan.root.lstat()) != plan.root_identity
            or _path_identity((plan.root / _EXTRACTED_SAVE_METADATA).lstat())
            != plan.metadata_identity
            or any(_path_identity(item.source_path.lstat()) != item.identity for item in plan.files)
            or any(
                _path_identity((plan.root / item.relative_path).lstat()) != item.identity
                for item in plan.directories
            )
        ):
            raise MemoryCardError("Extracted save source changed while the card was staged.")
        if cancel is not None and cancel():
            raise MemoryCardError(
                "Save import cancelled after staging; the destination card was not replaced."
            )
        backup_path = backup_memcard(
            str(destination), str(destination.parent / "backups"),
            source_descriptor=descriptor,
        )
        if (
            card_file_identity(str(destination), descriptor=descriptor) != destination_identity
            or not _card_copies_match_descriptor(descriptor, destination, Path(backup_path))
        ):
            raise MemoryCardError(
                f"Destination changed or backup verification failed; card was not replaced. "
                f"Backup: {backup_path}"
            )
        if card_file_identity(str(destination), descriptor=descriptor) != destination_identity:
            raise MemoryCardError("Destination card changed before import commit.")
        if cancel is not None and cancel():
            raise MemoryCardError(
                f"Save import cancelled before publication; verified backup remains at {backup_path}."
            )
        staged_image_identity = card_file_identity(str(staged_path))
        exchanged = _exchange_card_paths(staged_path, destination)
        if exchanged:
            staged_path_file_identity = destination_identity[:2]
            try:
                installed_identity = card_file_identity(str(destination))
                displaced_identity = card_file_identity(str(staged_path))
                if (
                    _stable_card_identity(installed_identity)
                    != _stable_card_identity(staged_image_identity)
                    or _stable_card_identity(displaced_identity)
                    != _stable_card_identity(destination_identity)
                ):
                    raise MemoryCardError(
                        "Card path changed during atomic exchange; no replacement was accepted."
                    )
            except Exception:
                try:
                    if not _exchange_card_paths(destination, staged_path):
                        raise OSError("atomic exchange rollback is unavailable")
                    staged_path_file_identity = staged_image_identity[:2]
                except Exception as rollback_error:
                    raise MemoryCardError(
                        f"Card path changed during atomic exchange and rollback failed; "
                        f"verified original backup remains at {backup_path}: {rollback_error}"
                    )
                raise
        else:
            if os.name == "nt":
                published_descriptor = _replace_card_path_windows(
                    staged_path, destination, staged_path_file_identity,
                )
                previous_descriptor = descriptor
                descriptor = published_descriptor
                os.close(previous_descriptor)
            else:
                os.replace(staged_path, destination)
            staged_path = None
            staged_path_file_identity = None
            installed_identity = card_file_identity(
                str(destination),
                descriptor=descriptor if os.name == "nt" else None,
            )
            if (
                _stable_card_identity(installed_identity)
                != _stable_card_identity(staged_image_identity)
            ):
                raise MemoryCardError(
                    "Destination path changed during replacement; verified original backup "
                    f"remains at {backup_path}."
                )
        try:
            _sync_directory(destination.parent)
        except OSError as sync_error:
            if exchanged:
                try:
                    installed_identity = card_file_identity(str(destination))
                    displaced_identity = card_file_identity(str(staged_path))
                    if (
                        _stable_card_identity(installed_identity)
                        != _stable_card_identity(staged_image_identity)
                        or _stable_card_identity(displaced_identity)
                        != _stable_card_identity(destination_identity)
                    ):
                        raise MemoryCardError(
                            "Card changed after atomic exchange; original backup remains at "
                            f"{backup_path}."
                        )
                    if not _exchange_card_paths(destination, staged_path):
                        raise OSError("atomic exchange rollback is unavailable")
                    staged_path_file_identity = staged_image_identity[:2]
                    _sync_directory(destination.parent)
                except Exception as rollback_error:
                    raise MemoryCardError(
                        f"Directory sync failed after atomic exchange ({sync_error}); "
                        f"original-card backup remains at {backup_path}. "
                        f"Automatic exchange rollback failed: {rollback_error}"
                    ) from rollback_error
                raise MemoryCardError(
                    f"Directory sync failed after exchange; original card restored from "
                    f"{backup_path}: {sync_error}"
                ) from sync_error
            rollback_path = None
            rollback_restored = False
            try:
                committed_identity = card_file_identity(
                    str(destination),
                    descriptor=descriptor if os.name == "nt" else None,
                )
                rollback_fd, rollback_name = tempfile.mkstemp(
                    dir=str(destination.parent),
                    prefix=f".{destination.name}.save-rollback-",
                    suffix=".tmp",
                )
                rollback_path = Path(rollback_name)
                with os.fdopen(rollback_fd, "wb") as rollback, Path(backup_path).open("rb") as backup:
                    shutil.copyfileobj(backup, rollback, length=1024 * 1024)
                    rollback.flush()
                    os.fsync(rollback.fileno())
                if (
                    not _card_copies_match(Path(backup_path), rollback_path)
                    or card_file_identity(
                        str(destination),
                        descriptor=descriptor if os.name == "nt" else None,
                    ) != committed_identity
                ):
                    raise MemoryCardError("Card changed or verified backup changed during rollback.")
                if os.name == "nt":
                    rollback_info = rollback_path.lstat()
                    restored_descriptor = _replace_card_path_windows(
                        rollback_path, destination,
                        (rollback_info.st_dev, rollback_info.st_ino),
                    )
                    previous_descriptor = descriptor
                    descriptor = restored_descriptor
                    os.close(previous_descriptor)
                else:
                    os.replace(rollback_path, destination)
                rollback_path = None
                rollback_restored = True
                _sync_directory(destination.parent)
            except Exception as rollback_error:
                if rollback_restored:
                    raise MemoryCardError(
                        f"Original card was restored from {backup_path}, but its directory "
                        f"could not be confirmed durable: {rollback_error}"
                    ) from rollback_error
                raise MemoryCardError(
                    f"Directory sync failed after card replacement ({sync_error}); "
                    f"original-card backup remains at {backup_path}. "
                    f"Automatic rollback failed: {rollback_error}"
                ) from rollback_error
            finally:
                if rollback_path is not None:
                    try:
                        rollback_path.unlink(missing_ok=True)
                    except OSError:
                        pass
            raise MemoryCardError(
                f"Directory sync failed after replacement; the original card was restored "
                f"from verified backup {backup_path}: {sync_error}"
            ) from sync_error
        return backup_path
    except MemoryCardError:
        raise
    except Exception as exc:
        recovery = f" Verified original-card backup: {backup_path}" if backup_path else ""
        raise MemoryCardError(f"Extracted save import failed: {exc}.{recovery}") from exc
    finally:
        _close_exclusive_card_access(descriptor)
        if staged_path is not None:
            try:
                info = staged_path.lstat()
                if (
                    staged_path_file_identity is not None
                    and stat.S_ISREG(info.st_mode)
                    and not stat.S_ISLNK(info.st_mode)
                    and not _is_reparse_point(info)
                    and (info.st_dev, info.st_ino) == staged_path_file_identity
                ):
                    staged_path.unlink()
                else:
                    logger.warning(
                        "Staged save import path changed; preserving %s",
                        staged_path,
                    )
            except OSError as exc:
                logger.warning("Could not remove staged save import %s: %s", staged_path, exc)


from src.core.memory_card_psu import (
    export_extracted_save_to_psu, export_psu_save, extract_psu_save,
    get_psu_source_identity, import_psu_save, inspect_psu_save, preview_psu_import,
)
from src.core.memory_card_xps import (
    export_extracted_save_to_xps, export_xps_save, extract_xps_save,
    get_xps_source_identity, import_xps_save,
    inspect_xps_save, preview_xps_import,
)


def export_save(
    memcard_path: str, save_name: str, dest_dir: str, *, overwrite: bool = True,
) -> str:
    """
    Export a save directory from a memory card to *dest_dir*.
    Returns the path of the exported file.

    This creates a raw binary dump of the relevant pages.
    For full compatibility, use mymc (GPL-2.0) as an external tool.
    Set *overwrite* to False to create a new dump without replacing existing files.
    """
    if (
        not isinstance(save_name, str) or not save_name
        or save_name.endswith((".", " "))
        or any(ord(char) < 32 or char in '<>:"/\\|?*' for char in save_name)
        or save_name.split(".")[0].upper() in (
            "CON", "PRN", "AUX", "NUL",
            *(f"COM{i}" for i in range(1, 10)), *(f"LPT{i}" for i in range(1, 10)),
        )
    ):
        raise MemoryCardError("Save directory ID is not a safe export filename")
    dest = Path(dest_dir)
    try:
        dest.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        logger.warning("Could not create export directory %s: %s", dest_dir, exc)
        raise MemoryCardError(f"Export failed: {exc}") from exc
    out_path = dest / f"{save_name}.bin"
    created = False
    created_identity = None

    try:
        if out_path.resolve().parent != dest.resolve():
            logger.warning(
                "Refusing export destination outside its directory: %s", out_path,
            )
            raise MemoryCardError("Export path escapes the destination folder")
        if (
            out_path.resolve() == Path(memcard_path).resolve()
            or (out_path.exists() and out_path.samefile(memcard_path))
        ):
            logger.warning(
                "Refusing to export save %r over its source memory card %s",
                save_name, memcard_path,
            )
            raise MemoryCardError("Cannot export over the source memory card")
        with open(memcard_path, "rb") as f:
            data = f.read()

        start = data.find(save_name.encode("ascii", errors="replace"))
        if start == -1:
            logger.warning("Save %r was not found in memory card %s", save_name, memcard_path)
            raise MemoryCardError(f"Save '{save_name}' not found in card")

        # Align to page boundary and copy 64 KB (rough heuristic)
        page_start = (start // MC_PAGE_SIZE) * MC_PAGE_SIZE
        chunk = data[page_start : page_start + 64 * 1024]

        if not overwrite:
            _require_absent_path(out_path)
        with open(out_path, "wb" if overwrite else "xb") as f:
            created = True
            if not overwrite:
                info = os.fstat(f.fileno())
                created_identity = (info.st_dev, info.st_ino)
                _require_created_regular_path(out_path, created_identity)
            f.write(chunk)

        return str(out_path)
    except (OSError, RuntimeError) as exc:
        logger.warning(
            "Failed to export save %r from memory card %s to %s: %s",
            save_name,
            memcard_path,
            dest_dir,
            exc,
        )
        if created:
            try:
                if overwrite:
                    out_path.unlink(missing_ok=True)
                elif created_identity is not None:
                    current = out_path.lstat()
                    if (
                        (current.st_dev, current.st_ino) == created_identity
                        and not out_path.is_symlink()
                    ):
                        out_path.unlink()
            except FileNotFoundError:
                pass
            except OSError as cleanup_exc:
                logger.warning("Could not remove partial export %s: %s", out_path, cleanup_exc)
        raise MemoryCardError(f"Export failed: {exc}") from exc


def backup_memcard(
    src_path: str, backup_dir: str, *, source_descriptor: int | None = None,
) -> str:
    """
    Back up a memory card image by copying it to *backup_dir*.

    The backup filename is derived from the original filename with a
    timestamp suffix and a collision suffix when necessary. Existing files
    (including symlinks) are never replaced.

    Returns the full path to the backup file.
    """
    import shutil
    from datetime import datetime

    src = Path(src_path).expanduser()
    dest = Path(backup_dir).expanduser()
    if sys.platform == "darwin":
        from src.core.archive import _normalise_macos_system_alias
        dest = _normalise_macos_system_alias(Path(os.path.abspath(dest)))
    stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    backup_path = None
    created = False
    created_identity = None
    source_fd = None
    directory_fd = None
    directory_identities = []
    try:
        source_info = src.lstat()
        if (
            not stat.S_ISREG(source_info.st_mode) or stat.S_ISLNK(source_info.st_mode)
            or _is_reparse_point(source_info)
        ):
            raise MemoryCardError(f"Source card not found: {src_path}")
        source_flags = (
            os.O_RDONLY | getattr(os, "O_BINARY", 0) | getattr(os, "O_NOFOLLOW", 0)
        )
        source_fd = (
            os.dup(source_descriptor) if source_descriptor is not None
            else os.open(src, source_flags)
        )
        opened_source = os.fstat(source_fd)
        if (
            not stat.S_ISREG(opened_source.st_mode)
            or (opened_source.st_dev, opened_source.st_ino)
            != (source_info.st_dev, source_info.st_ino)
        ):
            raise MemoryCardError("Source card changed while opening its backup.")
        source_identity = card_file_identity(
            str(src), descriptor=source_fd if source_descriptor is not None else None,
        )
        if (
            source_identity[:5] != (
                opened_source.st_dev, opened_source.st_ino, opened_source.st_size,
                opened_source.st_mtime_ns, opened_source.st_ctime_ns,
            )
        ):
            raise MemoryCardError("Source card changed while opening its backup.")
        directory_identities = _ensure_backup_directory(dest)
        dest = directory_identities[-1][0]
        directory_fd = _backup_directory_fd(dest, directory_identities)
        with os.fdopen(source_fd, "rb") as source:
            source_fd = None
            source.seek(0)
            for attempt in range(10000):
                suffix = f"_{attempt}" if attempt else ""
                backup_path = dest / f"{src.stem}_backup_{stamp}{suffix}{src.suffix}"
                backup_name = backup_path.name
                try:
                    _verify_backup_directory(directory_identities)
                    _require_absent_path(backup_path)
                    output_flags = (
                        os.O_WRONLY | os.O_CREAT | os.O_EXCL
                        | getattr(os, "O_BINARY", 0)
                        | getattr(os, "O_NOFOLLOW", 0)
                    )
                    if directory_fd is not None:
                        output_fd = os.open(
                            backup_name, output_flags, 0o666, dir_fd=directory_fd,
                        )
                    else:
                        output_fd = os.open(backup_path, output_flags, 0o666)
                except FileExistsError:
                    continue
                created = True
                with os.fdopen(output_fd, "wb") as output:
                    output_fd = None
                    info = os.fstat(output.fileno())
                    created_identity = (info.st_dev, info.st_ino)
                    _verify_created_backup(
                        backup_path, backup_name, directory_fd,
                        directory_identities, created_identity,
                    )
                    shutil.copyfileobj(source, output)
                    after_copy = os.fstat(output.fileno())
                    if (
                        not stat.S_ISREG(after_copy.st_mode)
                        or (after_copy.st_dev, after_copy.st_ino) != created_identity
                    ):
                        raise MemoryCardError(
                            f"Backup file changed while being written: {backup_path}"
                        )
                    output.flush()
                    if hasattr(os, "fchmod"):
                        os.fchmod(output.fileno(), stat.S_IMODE(source_info.st_mode))
                    if os.utime in getattr(os, "supports_fd", set()):
                        os.utime(
                            output.fileno(),
                            ns=(source_info.st_atime_ns, source_info.st_mtime_ns),
                        )
                    os.fsync(output.fileno())
                if directory_fd is not None:
                    _sync_directory_fd(directory_fd, dest)
                else:
                    _verify_backup_directory(directory_identities)
                    _sync_directory(dest)
                directories_to_sync = [
                    directory.parent
                    for directory, _identity, was_created in directory_identities
                    if was_created
                ]
                for directory in dict.fromkeys(directories_to_sync):
                    _verify_backup_directory(directory_identities)
                    _sync_directory(directory)
                _verify_created_backup(
                    backup_path, backup_name, directory_fd,
                    directory_identities, created_identity,
                )
                if source_descriptor is not None:
                    copies_match = (
                        card_file_identity(str(src), descriptor=source.fileno())
                        == source_identity
                        and _card_file_identity_matches(source_identity, backup_path)
                    )
                else:
                    copies_match = (
                        card_file_identity(str(src)) == source_identity
                        and _card_copies_match(src, backup_path)
                    )
                if (
                    not copies_match
                    or card_file_identity(
                        str(src),
                        descriptor=source.fileno() if source_descriptor is not None else None,
                    ) != source_identity
                    or _path_identity(os.fstat(source.fileno()))
                    != _path_identity(opened_source)
                ):
                    raise MemoryCardError(
                        "Backup verification failed; unverified backup, do not rely on it: "
                        f"{backup_path}"
                    )
                _verify_created_backup(
                    backup_path, backup_name, directory_fd,
                    directory_identities, created_identity,
                )
                return str(backup_path)
        raise MemoryCardError("Too many backup filename collisions; choose another folder")
    except OSError as exc:
        logger.warning("Failed to back up memory card %s to %s: %s", src_path, backup_dir, exc)
        if created and created_identity is not None:
            try:
                if directory_fd is not None:
                    current = os.stat(
                        backup_path.name, dir_fd=directory_fd, follow_symlinks=False,
                    )
                    if (current.st_dev, current.st_ino) == created_identity:
                        os.unlink(backup_path.name, dir_fd=directory_fd)
                else:
                    _verify_backup_directory(directory_identities)
                    current = backup_path.lstat()
                    if (
                        (current.st_dev, current.st_ino) == created_identity
                        and not stat.S_ISLNK(current.st_mode)
                    ):
                        backup_path.unlink()
            except FileNotFoundError:
                pass
            except OSError as cleanup_exc:
                logger.warning("Could not remove partial backup %s: %s", backup_path, cleanup_exc)
        raise MemoryCardError(f"Backup failed: {exc}") from exc
    finally:
        if source_fd is not None:
            os.close(source_fd)
        if directory_fd is not None:
            os.close(directory_fd)


def _card_file_identity_matches(identity, path):
    return card_file_identity(path)[-1] == identity[-1]


def card_file_identity(path: str, *, descriptor: int | None = None) -> tuple:
    """Return identity, modification metadata, and a complete content fingerprint.

    When a validated descriptor is supplied, hash through that already-open
    handle. This supports Windows transactions whose write-excluding handle
    intentionally prevents a second read-only open with incompatible sharing.
    """
    card = Path(path)

    def metadata():
        info = card.stat()
        return (info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns)

    if descriptor is not None:
        before = os.fstat(descriptor)
        before_identity = (
            before.st_dev, before.st_ino, before.st_size,
            before.st_mtime_ns, before.st_ctime_ns,
        )
        if metadata() != before_identity:
            raise OSError("Memory card path no longer names the locked file")
        digest = hashlib.sha256()
        duplicate = os.dup(descriptor)
        try:
            os.lseek(duplicate, 0, os.SEEK_SET)
            with os.fdopen(duplicate, "rb") as source:
                duplicate = None
                for chunk in iter(lambda: source.read(1024 * 1024), b""):
                    digest.update(chunk)
        finally:
            if duplicate is not None:
                os.close(duplicate)
        after = os.fstat(descriptor)
        after_identity = (
            after.st_dev, after.st_ino, after.st_size,
            after.st_mtime_ns, after.st_ctime_ns,
        )
        if after_identity != before_identity or metadata() != before_identity:
            raise OSError("Memory card changed while its identity was being captured")
        return (*before_identity, digest.digest())

    before = metadata()
    digest = hashlib.sha256()
    with card.open("rb") as source:
        for chunk in iter(lambda: source.read(1024 * 1024), b""):
            digest.update(chunk)
    if metadata() != before:
        raise OSError("Memory card changed while its identity was being captured")
    return (*before, digest.digest())


def validate_card_restore(backup_path: str, destination_path: str) -> int:
    """Validate a whole-card restore and return the image size in bytes."""
    try:
        source = Path(backup_path)
        destination = Path(destination_path)
        if not is_valid_memcard(str(source)):
            raise MemoryCardError("Backup is not a readable PS2 memory card image.")
        if not is_valid_memcard(str(destination)):
            raise MemoryCardError("Destination is not a readable PS2 memory card image.")
        if source.samefile(destination):
            raise MemoryCardError("Backup and destination refer to the same file.")
        size = source.stat().st_size
        if size != destination.stat().st_size:
            raise MemoryCardError("Backup and destination card sizes do not match.")
        return size
    except OSError as exc:
        raise MemoryCardError(f"Cannot inspect card images: {exc}") from exc


def _card_copies_match(first: Path, second: Path) -> bool:
    """Compare complete images without loading them into memory."""
    descriptors = []
    try:
        opened = []
        for path in (first, second):
            before = path.lstat()
            if (
                not stat.S_ISREG(before.st_mode) or stat.S_ISLNK(before.st_mode)
                or _is_reparse_point(before)
            ):
                return False
            flags = os.O_RDONLY | getattr(os, "O_BINARY", 0) | getattr(os, "O_NOFOLLOW", 0)
            descriptor = os.open(path, flags)
            descriptors.append(descriptor)
            info = os.fstat(descriptor)
            if (
                not stat.S_ISREG(info.st_mode)
                or _path_identity(info) != _path_identity(before)
            ):
                return False
            opened.append((path, _path_identity(info)))
        with os.fdopen(descriptors[0], "rb") as left, os.fdopen(descriptors[1], "rb") as right:
            descriptors.clear()
            while True:
                left_chunk = left.read(1024 * 1024)
                right_chunk = right.read(1024 * 1024)
                if left_chunk != right_chunk:
                    return False
                if not left_chunk:
                    return all(
                        _path_identity(path.lstat()) == identity
                        and _path_identity(os.fstat(stream.fileno())) == identity
                        for path, identity, stream in (
                            (opened[0][0], opened[0][1], left),
                            (opened[1][0], opened[1][1], right),
                        )
                    )
    except OSError:
        return False
    finally:
        for descriptor in descriptors:
            try:
                os.close(descriptor)
            except OSError:
                pass


def _card_copies_match_descriptor(descriptor: int, path: Path, backup: Path) -> bool:
    before = backup.lstat()
    if (
        not stat.S_ISREG(before.st_mode)
        or stat.S_ISLNK(before.st_mode)
        or _is_reparse_point(before)
    ):
        return False
    source_identity = card_file_identity(str(path), descriptor=descriptor)
    backup_identity = card_file_identity(str(backup))
    return (
        _path_identity(backup.lstat()) == _path_identity(before)
        and (before.st_dev, before.st_ino) == backup_identity[:2]
        and source_identity[2] == backup_identity[2]
        and source_identity[-1] == backup_identity[-1]
    )


def restore_memcard(backup_path: str, destination_path: str) -> str:
    """Replace a whole card after backing it up; return the pre-restore backup."""
    recovery_path = ""
    recovery_verified = False
    replacement_complete = False
    temp_path = None
    try:
        destination = Path(destination_path).resolve(strict=True)
        source = Path(backup_path).resolve(strict=True)
        size = validate_card_restore(backup_path, destination_path)
        source_stat = card_file_identity(str(source))
        destination_stat = card_file_identity(str(destination))
        recovery_path = backup_memcard(str(destination), str(destination.parent / "backups"))
        if card_file_identity(str(destination)) != destination_stat:
            raise MemoryCardError("A card image changed during restore; no replacement was attempted.")
        if not _card_copies_match(destination, Path(recovery_path)):
            raise MemoryCardError("Pre-restore backup verification failed; do not rely on this copy.")
        if card_file_identity(str(destination)) != destination_stat:
            raise MemoryCardError("A card image changed during restore; no replacement was attempted.")
        recovery_verified = True
        with source.open("rb") as src:
            with tempfile.NamedTemporaryFile(mode="wb", dir=destination.parent, delete=False) as dst:
                temp_path = Path(dst.name)
                shutil.copyfileobj(src, dst)
                dst.flush()
                os.fsync(dst.fileno())
        if temp_path.stat().st_size != size or not is_valid_memcard(str(temp_path)):
            raise MemoryCardError("Staged backup image is incomplete or invalid.")
        if not _card_copies_match(source, temp_path):
            raise MemoryCardError("Staged card image verification failed; no replacement was attempted.")
        if (card_file_identity(str(source)) != source_stat
                or card_file_identity(str(destination)) != destination_stat):
            raise MemoryCardError("A card image changed during restore; no replacement was attempted.")
        shutil.copystat(destination, temp_path)
        os.replace(temp_path, destination)
        replacement_complete = True
        _sync_directory(destination.parent)
        return recovery_path
    except (OSError, MemoryCardError) as exc:
        if recovery_path:
            label = "Pre-restore backup" if recovery_verified else "Unverified pre-restore backup; do not rely on it"
            recovery = f"\n{label}: {recovery_path}"
        else:
            recovery = ""
        if replacement_complete:
            raise MemoryCardError(
                f"Card restore was applied, but its directory entry could not be confirmed durable: "
                f"{exc}{recovery}"
            ) from exc
        raise MemoryCardError(f"Card restore failed: {exc}{recovery}") from exc
    finally:
        if temp_path is not None:
            try:
                temp_path.unlink(missing_ok=True)
            except OSError as exc:
                logger.warning("Could not remove temporary card restore %s: %s", temp_path, exc)


def import_raw_save(
    src_path: str,
    memcard_path: str,
    save_name: str,
    *,
    expected_destination_identity: Optional[tuple] = None,
) -> bool:
    """
    Write a raw save dump (produced by :func:`export_save`) back into a
    memory card image, overwriting the region that contains *save_name*.

    Returns True if the data was written, False if the save directory
    entry was not found and the data was placed after the used area.

    .. note::
        Full, byte-perfect round-trip injection requires implementing the
        complete PS2 FAT format. This is a best-effort raw-page operation
        that may replace unrelated data, append data, or corrupt the card;
        it does not validate save compatibility. Always back up your memory
        card before using this function.

    If *expected_destination_identity* is provided, the import aborts if the
    destination has changed since that identity was captured.
    Empty dumps, invalid directory IDs, and matches in the first two reserved
    pages are rejected before staging; this is not filesystem validation.
    """
    if (
        not isinstance(save_name, str) or not save_name.strip()
        or len(save_name) > 32 or save_name in (".", "..")
        or any(not 32 <= ord(char) <= 126 or char in "/\\" for char in save_name)
    ):
        raise MemoryCardError("Save directory ID must be 1–32 printable ASCII characters without slashes")

    src = Path(src_path)
    if not src.is_file():
        logger.warning("Source save file not found: %s", src_path)
        raise MemoryCardError(f"Source save file not found: {src_path}")

    mc = Path(memcard_path)
    if not mc.is_file():
        logger.warning("Memory card not found: %s", memcard_path)
        raise MemoryCardError(f"Memory card not found: {memcard_path}")

    try:
        if src.samefile(mc):
            raise MemoryCardError(
                "Source and destination are the same file (or aliases of it)."
            )
    except OSError as exc:
        raise MemoryCardError(f"Could not verify source and destination files: {exc}") from exc

    try:
        destination_identity = card_file_identity(memcard_path)
    except OSError as exc:
        raise MemoryCardError(f"Could not inspect destination memory card: {exc}") from exc
    if (expected_destination_identity is not None
            and destination_identity != expected_destination_identity):
        raise MemoryCardError("Destination memory card changed before save import; no write was attempted.")

    if not is_valid_memcard(memcard_path):
        logger.warning("Destination is not a valid PS2 memory card image: %s", memcard_path)
        raise MemoryCardError("Destination is not a valid PS2 memory card image")

    try:
        if card_file_identity(memcard_path) != destination_identity:
            raise MemoryCardError(
                "Destination memory card changed before save import; no write was attempted."
            )
        with open(src_path, "rb") as f:
            save_data = f.read()

        if not save_data:
            raise MemoryCardError("Source save file is empty; no write was attempted.")

        if card_file_identity(memcard_path) != destination_identity:
            raise MemoryCardError(
                "Destination memory card changed before save import; no write was attempted."
            )
        with open(memcard_path, "r+b") as f:
            card_data = bytearray(f.read())

        # Try to find existing entry to overwrite
        needle = save_name.encode("ascii")
        pos = card_data.find(needle)

        if pos != -1:
            # Align to page boundary and overwrite that region
            page_start = (pos // MC_PAGE_SIZE) * MC_PAGE_SIZE
            if page_start < MC_PAGE_SIZE * MC_PAGES_PER_CLUSTER:
                raise MemoryCardError(
                    "Save directory ID matched the memory card superblock; no write was attempted."
                )
            end = page_start + len(save_data)
            if end > len(card_data):
                raise MemoryCardError(
                    "Not enough space in memory card for this save"
                )
            card_data[page_start:end] = save_data
            found = True
        else:
            # Append to the end of the used area.
            # Scan backward to find the last non-zero byte, but stop at the
            # beginning of the card to avoid missing superblock-only data.
            used_end = MC_PAGE_SIZE * 2   # default: just after superblock
            for i in range(len(card_data) - 1, 0, -1):
                if card_data[i] != 0:
                    used_end = ((i // MC_PAGE_SIZE) + 2) * MC_PAGE_SIZE
                    break
            if used_end + len(save_data) > len(card_data):
                raise MemoryCardError(
                    "Not enough space in memory card for this save"
                )
            card_data[used_end : used_end + len(save_data)] = save_data
            found = False

        fd, staged_path = tempfile.mkstemp(
            dir=str(Path(memcard_path).parent),
            prefix=f".{Path(memcard_path).name}.",
            suffix=".tmp",
        )
        try:
            with os.fdopen(fd, "wb") as f:
                f.write(card_data)
                f.flush()
                os.fsync(f.fileno())
            shutil.copystat(memcard_path, staged_path)
            if card_file_identity(memcard_path) != destination_identity:
                raise MemoryCardError(
                    "Destination memory card changed while save was being staged; "
                    "no write was attempted."
                )
            os.replace(staged_path, memcard_path)
        except BaseException:
            try:
                os.unlink(staged_path)
            except OSError as cleanup_exc:
                logger.warning("Could not remove staged memory card %s: %s", staged_path, cleanup_exc)
            raise

        return found
    except OSError as exc:
        logger.warning("Failed to import save %s into memory card %s: %s", src_path, memcard_path, exc)
        raise MemoryCardError(f"Import failed: {exc}") from exc


def copy_save_between_cards(
    src_card: str,
    save_name: str,
    dest_card: str,
    temp_dir: str,
    *,
    expected_destination_identity: Optional[tuple] = None,
) -> bool:
    """
    Copy a save from *src_card* to *dest_card*.

    Internally:
    1. Exports the save into a private temporary directory under *temp_dir*.
    2. Imports it into the destination card.

    If *expected_destination_identity* is provided, it is checked before
    exporting and passed through to the import.

    Returns True if the save was found and written to the destination.
    Raises :class:`MemoryCardError` on any failure.
    """
    source = Path(src_card)
    destination = Path(dest_card)
    if expected_destination_identity is not None:
        try:
            if card_file_identity(str(destination)) != expected_destination_identity:
                raise MemoryCardError(
                    "Destination memory card changed before save copy; no write was attempted."
                )
        except OSError as exc:
            raise MemoryCardError(f"Could not inspect destination memory card: {exc}") from exc
    if source.is_file() and destination.is_file():
        try:
            if source.samefile(destination):
                raise MemoryCardError(
                    "Source and destination cards are the same file (or aliases of it)."
                )
        except OSError as exc:
            raise MemoryCardError(
                f"Could not verify source and destination cards: {exc}"
            ) from exc

    tmp = Path(temp_dir)
    try:
        tmp.mkdir(parents=True, exist_ok=True)
        work_dir = Path(tempfile.mkdtemp(prefix=".memcard-copy-", dir=str(tmp)))
    except OSError as exc:
        logger.warning("Could not create temporary directory for save copy %s: %s", temp_dir, exc)
        raise MemoryCardError(f"Copy failed: {exc}") from exc

    try:
        export_path = export_save(src_card, save_name, str(work_dir), overwrite=False)
        return import_raw_save(
            export_path,
            dest_card,
            save_name,
            expected_destination_identity=expected_destination_identity,
        )
    finally:
        try:
            shutil.rmtree(work_dir)
        except OSError as exc:
            logger.warning("Could not remove temporary save copy directory %s: %s", work_dir, exc)


def list_memcard_files(memcards_dir: str) -> List[str]:
    """Return paths to files with common PS2 memory-card image extensions.

    Extensions are candidates only; this function does not validate image data.
    """
    result = []
    d = Path(memcards_dir)
    if not d.is_dir():
        return result
    try:
        for p in sorted(d.iterdir()):
            if p.suffix.lower() in (".ps2", ".mcd", ".mc2", ".bin"):
                result.append(str(p))
    except OSError as exc:
        logger.warning("Could not list memory card files under %s: %s", memcards_dir, exc)
    return result


def create_memcard(dest_path: str, size_mb: int = 8) -> str:
    """
    Exclusively create a blank image placeholder at *dest_path*.

    The file is zeroed-out except for the superblock magic at byte 0,
    and does not contain a validated PS2 filesystem. Format the image in
    PCSX2 before relying on it for saves.

    Existing links are rejected before opening, and the opened path is
    checked before writing. On systems whose exclusive open follows a
    concurrently substituted dangling link, an empty target can still be
    created before that substitution is detected.

    Args:
        dest_path: Full path including filename (e.g. ~/memcards/Slot1.ps2).
        size_mb:   Card size in megabytes.  8 MB is the standard PS2 card size.
                   Must be between 1 and 64 (inclusive).

    Returns:
        The absolute path of the created file.
    """
    if isinstance(size_mb, bool) or not isinstance(size_mb, int) or size_mb < 1 or size_mb > 64:
        logger.warning("Invalid memory card size requested for %s: %s MB", dest_path, size_mb)
        raise MemoryCardError(
            f"Invalid memory card size: {size_mb} MB. "
            "Valid range is 1–64 MB (standard PS2 card is 8 MB)."
        )

    dest = Path(dest_path).absolute()
    try:
        dest.parent.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        logger.warning("Could not create memory card directory %s: %s", dest.parent, exc)
        raise MemoryCardError(f"Failed to create memory card: {exc}") from exc

    total_bytes = size_mb * 1024 * 1024
    created_identity = None
    complete = False
    try:
        # Windows exclusive opens can follow an existing dangling symlink.
        _require_absent_path(dest)
        with open(dest, "xb") as f:
            info = os.fstat(f.fileno())
            created_identity = (info.st_dev, info.st_ino)
            _require_created_regular_path(dest, created_identity)
            # Write superblock magic followed by zeroes
            f.write(MC_SUPERBLOCK_MAGIC)
            remaining = total_bytes - len(MC_SUPERBLOCK_MAGIC)
            # Write in 64 KB chunks to avoid allocating the whole card at once
            chunk = b"\x00" * 65536
            while remaining > 0:
                to_write = min(remaining, 65536)
                f.write(chunk[:to_write])
                remaining -= to_write
            f.flush()
            os.fsync(f.fileno())
        complete = True
        _sync_directory(dest.parent)
    except BaseException as exc:
        if isinstance(exc, FileExistsError) and created_identity is None:
            raise MemoryCardError(f"File already exists: {dest_path}") from exc
        if complete and isinstance(exc, OSError):
            logger.warning("Failed to sync memory card directory for %s: %s", dest_path, exc)
            raise MemoryCardError(
                f"Memory card was created at {dest_path}, but its directory entry "
                f"could not be confirmed durable: {exc}. Inspect the file before retrying."
            ) from exc
        if created_identity is not None and not complete:
            try:
                current = dest.lstat()
                if (current.st_dev, current.st_ino) == created_identity and not dest.is_symlink():
                    dest.unlink()
            except FileNotFoundError:
                pass
            except OSError as cleanup_exc:
                logger.warning("Could not remove partially created memory card %s: %s", dest, cleanup_exc)
        if isinstance(exc, OSError):
            logger.warning("Failed to create memory card %s: %s", dest_path, exc)
            raise MemoryCardError(f"Failed to create memory card: {exc}") from exc
        raise

    return str(dest)


def create_formatted_memcard(dest_path: str, size_mb: int = 8) -> str:
    """Create and verify a new ECC-formatted PCSX2 PS2 image card exclusively."""
    capacities = (8, 16, 32, 64)
    if isinstance(size_mb, bool) or not isinstance(size_mb, int) or size_mb not in capacities:
        raise MemoryCardError(
            "Formatted PS2 cards must use a PCSX2 capacity of 8, 16, 32, or 64 MiB."
        )

    dest = Path(dest_path).absolute()
    try:
        dest.parent.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        raise MemoryCardError(f"Could not create card directory: {exc}") from exc

    created_identity = None
    complete = False
    try:
        _require_absent_path(dest)
        with open(dest, "x+b") as stream:
            info = os.fstat(stream.fileno())
            created_identity = (info.st_dev, info.st_ino)
            _require_created_regular_path(dest, created_identity)
            try:
                from mymc_py.ps2mc import ps2mc
            except ImportError as exc:
                raise MemoryCardError(
                    "The PS2 filesystem formatter is unavailable; reinstall the application."
                ) from exc
            filesystem = ps2mc(
                stream,
                ignore_ecc=True,
                params=(True, MC_PAGE_SIZE, MC_PAGES_PER_BLOCK,
                        size_mb * 1024 * 1024 // MC_PAGE_SIZE),
            )
            filesystem.close()
            stream.flush()
            os.fsync(stream.fileno())

        from src.core.memory_card_backend import inspect_memory_card
        inspection = inspect_memory_card(dest)
        if (
            not inspection.filesystem_valid
            or inspection.physical_capacity_bytes != size_mb * 1024 * 1024
            or inspection.ecc_corrected_pages
        ):
            raise MemoryCardError("Formatted card did not pass filesystem/ECC validation.")
        _require_created_regular_path(dest, created_identity)
        complete = True
        try:
            _sync_directory(dest.parent)
        except OSError as exc:
            raise MemoryCardError(
                f"Formatted card was created at {dest}, but directory durability "
                f"could not be confirmed: {exc}. Inspect the card before retrying."
            ) from exc
        return str(dest)
    except BaseException as exc:
        if isinstance(exc, FileExistsError) and created_identity is None:
            raise MemoryCardError(f"File already exists: {dest}") from exc
        if created_identity is not None and not complete:
            try:
                current = dest.lstat()
                if (
                    (current.st_dev, current.st_ino) == created_identity
                    and not dest.is_symlink()
                ):
                    dest.unlink()
            except FileNotFoundError:
                pass
            except OSError as cleanup_exc:
                logger.warning("Could not remove partial formatted card %s: %s", dest, cleanup_exc)
        if isinstance(exc, MemoryCardError):
            raise
        if not isinstance(exc, Exception):
            raise
        logger.warning("Failed to create formatted memory card %s: %s", dest, exc)
        raise MemoryCardError(f"Failed to create formatted card: {exc}") from exc
