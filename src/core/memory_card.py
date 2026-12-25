"""Memory card utilities for PS2 Mod Manager.

PCSX2 uses PS2 memory card images (.ps2 or .mcd).
The PS2 memory card format has a well-documented layout:
  - Superblock at byte 0 (0x1F4 magic + parameters)
  - Each card is 8 MB = 8388608 bytes for a standard card

This module provides:
  - Read-only filesystem inspection through the pinned mymc-py backend
  - Legacy experimental raw-page export and import operations

References:
  https://github.com/G4brym/mymc-py
  https://github.com/PCSX2/pcsx2/blob/master/pcsx2/Reference/PS2-MemoryCardFileSystem.htm
"""

import errno
import hashlib
import json
import logging
import os
import shutil
import stat
import tempfile
from dataclasses import dataclass, field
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


@dataclass
class SaveEntry:
    """Represents one save inside a memory card."""
    name: str
    dir_name: str
    size_bytes: int
    files: List[str] = field(default_factory=list)
    icon_data: bytes = b""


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
            key = os.path.normcase(os.path.abspath(directory))
        except (OSError, TypeError, ValueError):
            return
        for existing, sources in candidates:
            if existing == key:
                sources.append(source)
                return
        candidates.append((key, [source]))

    def add_installation(root, source, *, report_missing):
        try:
            root = Path(root).expanduser()
            if root.is_file():
                root = root.parent
            standard = root / "memcards"
            alternate = root / "MemoryCards"
            if standard.is_dir():
                add(standard, source)
            elif alternate.is_dir():
                add(alternate, source)
            elif report_missing:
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
    extensions = {".ps2", ".mcd", ".mc2", ".bin"}
    for path, sources in candidates:
        source = ", ".join(dict.fromkeys(sources))
        try:
            with os.scandir(path) as entries:
                for entry in entries:
                    if Path(entry.name).suffix.casefold() not in extensions:
                        continue
                    try:
                        if not entry.is_file():
                            if entry.is_dir(follow_symlinks=False):
                                result.directories.append(MemoryCardDirectory(
                                    entry.path, source, "unsupported",
                                    "Folder-based memory-card candidates are not supported.",
                                ))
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


def export_save_directory(memcard_path: str, save_name: str, dest_dir: str) -> str:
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
        source_identity = card_file_identity(memcard_path)
        inspection = inspect_memory_card(memcard_path)
        if card_file_identity(memcard_path) != source_identity:
            raise MemoryCardError("Memory card changed during validation; export was stopped.")
        save = next(
            (item for item in inspection.saves if item.dir_name == save_name),
            None,
        )
        if save is None:
            raise MemoryCardError(f"Save {save_name!r} is not present on the validated card.")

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
            with Path(memcard_path).open("rb") as source:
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
                                exported.flush()
                                os.fsync(exported.fileno())
                        finally:
                            card_file.close()
                        if count != item.size_bytes:
                            raise MemoryCardError(
                                f"Save file {item.relative_path!r} changed or was truncated during export."
                            )
                        if item.modified_at is not None:
                            timestamp = item.modified_at.timestamp()
                            os.utime(target, (timestamp, timestamp), follow_symlinks=False)
                        exported_files.append({
                            "path": "/".join(components),
                            "size_bytes": count,
                            "attributes": item.attributes,
                            "mode": item.mode,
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
                "modified_at": save.modified_at.isoformat() if save.modified_at else None,
                "directories": [
                    {
                        "path": "/".join(components),
                        "attributes": entry.attributes if entry else None,
                        "mode": entry.mode if entry else None,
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

            if save.modified_at is not None:
                timestamp = save.modified_at.timestamp()
                os.utime(output, (timestamp, timestamp), follow_symlinks=False)
            if card_file_identity(memcard_path) != source_identity:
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
            raise MemoryCardError("Export path escapes the destination folder")
        if (
            out_path.resolve() == Path(memcard_path).resolve()
            or (out_path.exists() and out_path.samefile(memcard_path))
        ):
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


def backup_memcard(src_path: str, backup_dir: str) -> str:
    """
    Back up a memory card image by copying it to *backup_dir*.

    The backup filename is derived from the original filename with a
    timestamp suffix and a collision suffix when necessary. Existing files
    (including symlinks) are never replaced.

    Returns the full path to the backup file.
    """
    import shutil
    from datetime import datetime

    src = Path(src_path)
    dest = Path(backup_dir)
    stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    backup_path = None
    created = False
    created_identity = None
    try:
        if not src.is_file():
            raise MemoryCardError(f"Source card not found: {src_path}")
        source_identity = card_file_identity(str(src))
        missing_directories = []
        ancestor = dest
        while not ancestor.exists():
            missing_directories.append(ancestor)
            if ancestor.parent == ancestor:
                break
            ancestor = ancestor.parent
        dest.mkdir(parents=True, exist_ok=True)
        with src.open("rb") as source:
            for attempt in range(10000):
                suffix = f"_{attempt}" if attempt else ""
                backup_path = dest / f"{src.stem}_backup_{stamp}{suffix}{src.suffix}"
                try:
                    _require_absent_path(backup_path)
                    output = backup_path.open("xb")
                except FileExistsError:
                    continue
                created = True
                with output:
                    info = os.fstat(output.fileno())
                    created_identity = (info.st_dev, info.st_ino)
                    _require_created_regular_path(backup_path, created_identity)
                    shutil.copyfileobj(source, output)
                    output.flush()
                    os.fsync(output.fileno())
                shutil.copystat(src, backup_path)
                directories_to_sync = [dest]
                directories_to_sync.extend(directory.parent for directory in missing_directories)
                for directory in dict.fromkeys(directories_to_sync):
                    _sync_directory(directory)
                copies_match = (
                    card_file_identity(str(src)) == source_identity
                    and _card_copies_match(src, backup_path)
                )
                if not copies_match or card_file_identity(str(src)) != source_identity:
                    raise MemoryCardError(
                        "Backup verification failed; unverified backup, do not rely on it: "
                        f"{backup_path}"
                    )
                return str(backup_path)
        raise MemoryCardError("Too many backup filename collisions; choose another folder")
    except OSError as exc:
        logger.warning("Failed to back up memory card %s to %s: %s", src_path, backup_dir, exc)
        if created and created_identity is not None:
            try:
                current = backup_path.lstat()
                if (
                    (current.st_dev, current.st_ino) == created_identity
                    and not backup_path.is_symlink()
                ):
                    backup_path.unlink()
            except FileNotFoundError:
                pass
            except OSError as cleanup_exc:
                logger.warning("Could not remove partial backup %s: %s", backup_path, cleanup_exc)
        raise MemoryCardError(f"Backup failed: {exc}") from exc


def card_file_identity(path: str) -> tuple:
    """Return identity, modification metadata, and a complete content fingerprint."""
    card = Path(path)

    def metadata():
        info = card.stat()
        return (info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns)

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
    with first.open("rb") as left, second.open("rb") as right:
        while True:
            left_chunk = left.read(1024 * 1024)
            right_chunk = right.read(1024 * 1024)
            if left_chunk != right_chunk:
                return False
            if not left_chunk:
                return True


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
