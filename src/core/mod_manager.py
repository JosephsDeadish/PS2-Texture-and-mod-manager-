"""Mod database and management logic for PS2 Mod Manager."""

import hashlib
import binascii
import json
import logging
import os
import re
import shutil
import stat
import struct
import sys
import tempfile
import threading
import uuid
import zlib
from copy import deepcopy
from functools import wraps
from pathlib import Path, PurePosixPath, PureWindowsPath
from typing import Dict, List, Optional, Tuple

import src.core.config_manager as _cfg
from src.core.archive import _safe_name, extract_archive, is_archive
from src.models.mod import ConflictInfo, ModInfo, ModStatus, ModType

logger = logging.getLogger(__name__)

_DEPLOYMENT_OPERATION_LOCK = threading.RLock()


def _deployment_operation(method):
    """Keep live-file operations and their saved flags together within this process."""
    @wraps(method)
    def guarded(*args, **kwargs):
        if not _DEPLOYMENT_OPERATION_LOCK.acquire(blocking=False):
            raise RuntimeError(
                "Another deployment operation is running. Wait for it to finish, "
                "then retry; this request has not changed any files or enabled flags."
            )
        transaction = None
        token = None
        try:
            from src.core.deployment_transaction import (
                DeploymentTransaction, active_transaction, _ACTIVE_TRANSACTION,
            )
            if active_transaction() is None and args:
                transaction = DeploymentTransaction(
                    args[0], method.__name__, args, kwargs,
                )
                token = _ACTIVE_TRANSACTION.set(transaction)
            result = method(*args, **kwargs)
            if transaction is not None:
                transaction.finish()
            return result
        except BaseException as exc:
            if transaction is not None:
                try:
                    transaction.rollback()
                except BaseException as rollback_error:
                    try:
                        exc.add_note(
                            "Deployment rollback needs review: "
                            f"{rollback_error}. Recovery journal: {transaction.directory}"
                        )
                    except AttributeError:
                        pass
            raise
        finally:
            if token is not None:
                from src.core.deployment_transaction import _ACTIVE_TRANSACTION
                _ACTIVE_TRANSACTION.reset(token)
            _DEPLOYMENT_OPERATION_LOCK.release()
    return guarded


def _preserve_corrupt_database(path: Path) -> Path:
    suffix = 0
    while True:
        extra = "" if suffix == 0 else f".{suffix}"
        backup = path.with_name(f"{path.name}.recovery{extra}")
        try:
            with path.open("rb") as source, backup.open("xb") as destination:
                shutil.copyfileobj(source, destination)
                destination.flush()
                os.fsync(destination.fileno())
            logger.warning("Preserved incomplete mod database as %s", backup)
            return backup
        except FileExistsError:
            suffix += 1
        except OSError:
            try:
                backup.unlink(missing_ok=True)
            except OSError:
                pass
            raise


# ---------------------------------------------------------------------------
# Texture pack folder-structure helpers
# ---------------------------------------------------------------------------

#: Matches a PS2 disc serial in any valid form, e.g. SLUS-20062, SLES-54053,
#: SCUS-97131 (2-4 uppercase letters, dash, 3-5 digits).
_PS2_SERIAL_RE = re.compile(r'^[A-Z]{2,4}-\d{3,5}$', re.IGNORECASE)
_STANDARD_GAME_ID_RE = re.compile(r"^[A-Z]{4}(?:[-_]\d{5}|\d{5})$", re.IGNORECASE)
_EMBEDDED_STANDARD_GAME_ID_RE = re.compile(
    r"(?<![A-Z0-9])[A-Z]{4}(?:[-_]\d{5}|\d{5})(?!\d)", re.IGNORECASE,
)
_SERIAL_LAYOUT_NAME_RE = re.compile(
    r"^(?=.{6,16}$)(?=.*\d)(?:[A-Z][A-Z0-9]{0,9}-[A-Z0-9]{2,8}|"
    r"[A-Z][A-Z0-9]{5,15}|[A-Z]{4}_\d{5})$",
    re.IGNORECASE,
)
_WINDOWS_RESERVED_NAMES = {
    "CON", "PRN", "AUX", "NUL",
    *(f"COM{number}" for number in range(1, 10)),
    *(f"LPT{number}" for number in range(1, 10)),
}


def _is_reparse_point(path: Path, info=None) -> bool:
    """Return whether a path is a link, junction, or other reparse point."""
    info = info or path.lstat()
    return (
        stat.S_ISLNK(info.st_mode)
        or getattr(path, "is_junction", lambda: False)()
        or bool(getattr(info, "st_file_attributes", 0) & 0x400)
    )


def _validate_import_name(name: str) -> None:
    """Reject names that cannot be represented safely on Windows filesystems."""
    if (
        not name or name in (".", "..") or name[-1:] in (" ", ".")
        or any(ord(char) < 32 or char in '<>:"/\\|?*' for char in name)
        or name.split(".", 1)[0].upper() in _WINDOWS_RESERVED_NAMES
        or not _safe_name(name)
    ):
        raise ValueError(f"Unsafe import path component: {name!r}")


def _canonical_import_root(path: Path) -> Path:
    """Canonicalize only the trusted macOS system aliases used by archive code."""
    absolute = Path(os.path.abspath(path))
    if sys.platform == "darwin":
        from src.core.archive import _normalise_macos_system_alias
        absolute = _normalise_macos_system_alias(absolute)
    return absolute


def _scan_import_tree(root: Path):
    """Inventory a regular file/directory tree without traversing links."""
    absolute = _canonical_import_root(Path(root))
    current = Path(absolute.anchor)
    for component in absolute.parts[1:]:
        current /= component
        info = current.lstat()
        if _is_reparse_point(current, info):
            raise ValueError(f"Import source contains a link or reparse point: {current}")
        if current != absolute and not stat.S_ISDIR(info.st_mode):
            raise ValueError(f"Import source has a non-directory ancestor: {current}")

    root_info = absolute.lstat()
    if not (stat.S_ISDIR(root_info.st_mode) or stat.S_ISREG(root_info.st_mode)):
        raise ValueError(f"Import source is not a regular file or directory: {absolute}")
    if stat.S_ISREG(root_info.st_mode):
        return [(Path("."), "file", root_info)]

    entries = []
    seen = set()

    def visit(directory: Path, relative: Path) -> None:
        with os.scandir(directory) as children:
            ordered = sorted(children, key=lambda child: child.name)
        for child in ordered:
            _validate_import_name(child.name)
            rel = relative / child.name
            collision_key = tuple(part.casefold().rstrip(" .") for part in rel.parts)
            if collision_key in seen:
                raise ValueError(f"Case-insensitive duplicate import path: {rel}")
            seen.add(collision_key)
            path = directory / child.name
            info = path.lstat()
            if _is_reparse_point(path, info):
                raise ValueError(f"Import source contains a link or reparse point: {rel}")
            if stat.S_ISDIR(info.st_mode):
                entries.append((rel, "directory", info))
                visit(path, rel)
            elif stat.S_ISREG(info.st_mode):
                entries.append((rel, "file", info))
            else:
                raise ValueError(f"Import source contains a special file: {rel}")

    visit(absolute, Path())
    return entries


def _assert_source_entry(
    root: Path, relative: Path, expected, directory_entries=None, root_expected=None,
) -> Path:
    """Revalidate path components and the leaf against a prior no-follow scan."""
    root_info = root.lstat()
    if (
        _is_reparse_point(root, root_info)
        or not stat.S_ISDIR(root_info.st_mode)
        or (
            root_expected is not None
            and (root_info.st_dev != root_expected.st_dev or root_info.st_ino != root_expected.st_ino)
        )
    ):
        raise ValueError(f"Import source root changed during copy: {root}")
    path = root
    for index, part in enumerate(relative.parts):
        path /= part
        info = path.lstat()
        if _is_reparse_point(path, info):
            raise ValueError(f"Import source changed to a link or reparse point: {relative}")
        is_leaf = index == len(relative.parts) - 1
        if not is_leaf:
            expected_directory = (directory_entries or {}).get(Path(*relative.parts[:index + 1]))
            if not stat.S_ISDIR(info.st_mode) or (
                expected_directory is not None
                and (
                    info.st_dev != expected_directory.st_dev
                    or info.st_ino != expected_directory.st_ino
                )
            ):
                raise ValueError(f"Import source path changed during copy: {relative}")
    info = path.lstat()
    if (
        stat.S_ISLNK(info.st_mode) or info.st_dev != expected.st_dev
        or info.st_ino != expected.st_ino or info.st_mode != expected.st_mode
        or info.st_size != expected.st_size
        or info.st_mtime_ns != expected.st_mtime_ns
        or info.st_ctime_ns != expected.st_ctime_ns
    ):
        raise ValueError(f"Import source changed during copy: {relative}")
    return path


def _copy_import_file(source: Path, destination: Path, expected) -> None:
    """Copy one scanned regular file without following a leaf symlink."""
    source_flags = os.O_RDONLY | getattr(os, "O_BINARY", 0) | getattr(os, "O_NOFOLLOW", 0)
    source_fd = os.open(source, source_flags)
    try:
        opened = os.fstat(source_fd)
        if (
            not stat.S_ISREG(opened.st_mode) or opened.st_dev != expected.st_dev
            or opened.st_ino != expected.st_ino
            or opened.st_ctime_ns != expected.st_ctime_ns
        ):
            raise ValueError(f"Import source changed during copy: {source}")
        destination.parent.mkdir(parents=True, exist_ok=True)
        destination_flags = (
            os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_BINARY", 0)
            | getattr(os, "O_NOFOLLOW", 0)
        )
        destination_fd = os.open(destination, destination_flags, 0o666)
        try:
            try:
                with os.fdopen(source_fd, "rb", closefd=False) as source_file:
                    with os.fdopen(destination_fd, "wb", closefd=False) as destination_file:
                        shutil.copyfileobj(source_file, destination_file)
                    fchmod = getattr(os, "fchmod", None)
                    if fchmod is not None:
                        fchmod(destination_fd, stat.S_IMODE(expected.st_mode))
                    os.fsync(destination_fd)
            except BaseException:
                try:
                    destination.unlink()
                except OSError:
                    pass
                raise
        finally:
            os.close(destination_fd)
        after = os.fstat(source_fd)
        if (
            after.st_size != expected.st_size
            or after.st_mtime_ns != expected.st_mtime_ns
            or after.st_ctime_ns != expected.st_ctime_ns
            or after.st_ino != expected.st_ino
        ):
            destination.unlink(missing_ok=True)
            raise ValueError(f"Import source changed during copy: {source}")
        try:
            os.utime(
                destination,
                ns=(expected.st_atime_ns, expected.st_mtime_ns),
                follow_symlinks=False,
            )
        except (OSError, AttributeError, NotImplementedError):
            pass
    finally:
        os.close(source_fd)


def _copy_import_tree(source: Path, destination: Path, entries, root_expected=None) -> None:
    """Copy a prevalidated folder tree without following links."""
    root_info = root_expected or source.lstat()
    directory_entries = {
        relative: info for relative, kind, info in entries if kind == "directory"
    }
    for relative, kind, _ in entries:
        if kind == "directory":
            (destination / relative).mkdir(parents=True, exist_ok=True)
    for relative, kind, info in entries:
        if kind != "file":
            continue
        path = _assert_source_entry(
            source, relative, info, directory_entries, root_info,
        )
        _copy_import_file(path, destination / relative, info)


def _folder_has_serial_structure(folder: Path) -> bool:
    """Return whether a direct child has a serial name; log inspection errors."""
    try:
        return any(
            child.is_dir() and _PS2_SERIAL_RE.match(child.name) is not None
            for child in folder.iterdir()
        )
    except OSError as exc:
        logger.warning("Could not inspect folder structure for %s: %s", folder, exc)
        return False


def _is_junction(path: Path) -> bool:
    """Detect junctions across supported Python versions, including Python 3.10."""
    try:
        info = path.lstat()
    except FileNotFoundError:
        return False
    reparse_flag = getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x400)
    if getattr(info, "st_file_attributes", 0) & reparse_flag:
        return True
    is_junction = getattr(path, "is_junction", None)
    return bool(is_junction and is_junction())


def _validate_import_tree(folder: Path) -> None:
    """Reject links, special files, and Windows-equivalent sibling names."""
    if folder.is_symlink() or _is_junction(folder):
        raise ValueError(f"Folder imports cannot contain symlink or junction roots: {folder}")

    pending = [folder]
    while pending:
        parent = pending.pop()
        names = set()
        with os.scandir(parent) as entries:
            for entry in entries:
                path = parent / entry.name
                info = entry.stat(follow_symlinks=False)
                folded_name = entry.name.casefold()
                if not _safe_name(entry.name):
                    raise ValueError(f"Folder import contains an unsafe Windows path name: {path}")
                if folded_name in names:
                    raise ValueError(
                        f"Folder import contains Windows case-insensitive name collisions in {parent}"
                    )
                names.add(folded_name)
                reparse_flag = getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x400)
                if (
                    entry.is_symlink()
                    or stat.S_ISLNK(info.st_mode)
                    or getattr(info, "st_file_attributes", 0) & reparse_flag
                ):
                    raise ValueError(f"Folder imports cannot contain symlinks or junctions: {path}")
                if stat.S_ISDIR(info.st_mode):
                    pending.append(path)
                elif not stat.S_ISREG(info.st_mode):
                    raise ValueError(f"Folder imports cannot contain special files: {path}")


class _TextureNormalizationUncertainError(RuntimeError):
    """Signals a normalization failure whose rollback did not fully complete."""


def _atomic_json_write(path: Path, data) -> None:
    """Write *data* as JSON to *path* atomically.

    Writes and synchronizes a sibling temporary file, then replaces the target using
    :func:`os.replace` which is atomic on POSIX and best-effort on Windows.
    If writing fails the temporary file is removed and the exception is
    re-raised, leaving the original file intact.
    """
    from src.core.deployment_transaction import active_transaction, _sync_directory
    transaction = active_transaction()
    serialized = json.dumps(data, indent=2).encode("utf-8")
    if transaction is not None:
        transaction.before_metadata_write(path, serialized)
    fd, tmp_path = tempfile.mkstemp(dir=path.parent, suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(data, fh, indent=2)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp_path, str(path))
        _sync_directory(path.parent)
        if transaction is not None:
            transaction.after_metadata_write(path)
    except BaseException:
        try:
            os.unlink(tmp_path)
        except OSError as exc:
            logger.warning("Could not remove temporary mod database file %s: %s", tmp_path, exc)
        raise


def _normalise_texture_key(key: str) -> str:
    if not isinstance(key, str) or not key or "\\" in key or "\x00" in key:
        raise ValueError("Texture path must be a non-empty relative POSIX path")
    path = PurePosixPath(key)
    if path.is_absolute() or any(part in ("", ".", "..") for part in key.split("/")):
        raise ValueError("Texture path must not be absolute or traverse directories")
    return path.as_posix()


def _atomic_copy_file(source: Path, destination: Path, *, validate_png: bool = False) -> None:
    from src.core.deployment_transaction import active_transaction, _sync_directory
    source_size = Path(source).stat().st_size
    available = shutil.disk_usage(destination.parent).free
    if available < source_size + 1024 * 1024:
        raise OSError(
            "Insufficient disk space to stage deployment file: "
            f"approximately {source_size + 1024 * 1024} bytes required, "
            f"{available} bytes available."
        )
    transaction = active_transaction()
    if transaction is not None:
        transaction.before_copy(Path(source), Path(destination))
    fd, temporary = tempfile.mkstemp(dir=destination.parent, suffix=".tmp")
    os.close(fd)
    try:
        shutil.copy2(source, temporary)
        if validate_png:
            invalid_png = _validate_png(Path(temporary))
            if invalid_png:
                raise ValueError(invalid_png)
        with Path(temporary).open("r+b") as staged:
            os.fsync(staged.fileno())
        os.replace(temporary, destination)
        _sync_directory(destination.parent)
        if transaction is not None:
            transaction.after_copy(Path(destination))
    finally:
        try:
            Path(temporary).unlink(missing_ok=True)
        except OSError as exc:
            logger.warning("Could not remove temporary deployment file %s: %s", temporary, exc)


def _transactional_unlink(path: Path):
    from src.core.deployment_transaction import active_transaction, _sync_directory
    transaction = active_transaction()
    if transaction is not None:
        transaction.before_delete(path)
    path.unlink()
    if transaction is not None:
        transaction.after_delete(path)
        _sync_directory(path.parent)


def _transactional_remove_tree(root: Path):
    """Journal and remove a plain file tree without following links."""
    from src.core.deployment_transaction import active_transaction
    root = Path(root)
    transaction = active_transaction()
    if transaction is None:
        shutil.rmtree(root)
        return
    files, directories = [], []
    pending = [root]
    while pending:
        directory = pending.pop()
        info = directory.lstat()
        if _is_reparse_point(directory, info) or not stat.S_ISDIR(info.st_mode):
            raise OSError(f"Refusing to remove a linked or changed mod directory: {directory}")
        directories.append(directory)
        with os.scandir(directory) as children:
            entries = sorted(children, key=lambda item: item.name)
        for entry in entries:
            path = directory / entry.name
            child_info = entry.stat(follow_symlinks=False)
            if _is_reparse_point(path, child_info):
                raise OSError(f"Refusing to remove a mod tree containing a link: {path}")
            if stat.S_ISDIR(child_info.st_mode):
                pending.append(path)
            elif stat.S_ISREG(child_info.st_mode):
                files.append(path)
            else:
                raise OSError(f"Refusing to remove a mod tree containing a special file: {path}")
    for path in files:
        transaction.before_delete(path)
    for path in directories:
        transaction.before_directory_delete(path)
    for path in files:
        _transactional_unlink(path)
    for path in reversed(directories):
        path.rmdir()
        transaction.after_directory_delete(path)


def _validate_png(source: Path) -> Optional[str]:
    """Return a reason when *source* is not a structurally valid PNG."""
    try:
        with source.open("rb") as image_file:
            if image_file.read(8) != b"\x89PNG\r\n\x1a\n":
                return "invalid PNG signature"
            saw_ihdr = saw_idat = saw_iend = idat_ended = False
            decompressor = None
            decoded_size = 0
            expected_decoded_size = 0
            max_decoded_size = 512 * 1024 * 1024
            while not saw_iend:
                header = image_file.read(8)
                if len(header) != 8:
                    return "truncated PNG chunk header"
                length, chunk_type = struct.unpack(">I4s", header)
                if (
                    not all(65 <= byte <= 90 or 97 <= byte <= 122 for byte in chunk_type)
                    or (chunk_type[2] & 0x20)
                ):
                    return "invalid PNG chunk type"
                if not saw_ihdr and (chunk_type != b"IHDR" or length != 13):
                    return "missing or invalid PNG header"
                if chunk_type[0] & 0x20 == 0 and chunk_type not in (
                    b"IHDR", b"PLTE", b"IDAT", b"IEND",
                ):
                    return "unknown critical PNG chunk"
                if chunk_type == b"IHDR":
                    if saw_ihdr or length != 13:
                        return "invalid PNG header"
                elif not saw_ihdr:
                    return "PNG header must be the first chunk"
                if chunk_type == b"IDAT":
                    if idat_ended:
                        return "PNG image data chunks are not consecutive"
                    saw_idat = True
                    if decompressor is None:
                        decompressor = zlib.decompressobj()
                elif saw_idat and chunk_type != b"IEND":
                    idat_ended = True
                if chunk_type == b"IEND" and (length != 0 or not saw_idat):
                    return "invalid PNG end chunk"

                crc = binascii.crc32(chunk_type)
                chunk_data = bytearray() if chunk_type == b"IHDR" else None
                remaining = length
                while remaining:
                    block = image_file.read(min(remaining, 64 * 1024))
                    if not block:
                        return "truncated PNG chunk data"
                    crc = binascii.crc32(block, crc)
                    if chunk_data is not None:
                        chunk_data.extend(block)
                    if chunk_type == b"IDAT":
                        pending = block
                        while True:
                            decoded = decompressor.decompress(pending, 1024 * 1024)
                            decoded_size += len(decoded)
                            if decoded_size > max_decoded_size:
                                return "PNG image exceeds the safe decode size limit"
                            if decompressor.unused_data:
                                return "unexpected data after PNG image stream"
                            pending = decompressor.unconsumed_tail
                            if pending:
                                if not decoded:
                                    return "invalid PNG compressed image data"
                                continue
                            if len(decoded) == 1024 * 1024:
                                pending = b""
                                continue
                            break
                    remaining -= len(block)
                stored_crc = image_file.read(4)
                if len(stored_crc) != 4 or struct.unpack(">I", stored_crc)[0] != crc & 0xFFFFFFFF:
                    return "invalid PNG chunk checksum"
                if chunk_type == b"IHDR":
                    width, height, bit_depth, color_type, compression, filtering, interlace = struct.unpack(
                        ">IIBBBBB", chunk_data,
                    )
                    if (
                        not width or not height or width > 0x7FFFFFFF or height > 0x7FFFFFFF
                        or bit_depth not in (1, 2, 4, 8, 16)
                        or color_type not in (0, 2, 3, 4, 6)
                        or compression != 0 or filtering != 0 or interlace not in (0, 1)
                        or (color_type == 0 and bit_depth not in (1, 2, 4, 8, 16))
                        or (color_type == 2 and bit_depth not in (8, 16))
                        or (color_type == 3 and bit_depth not in (1, 2, 4, 8))
                        or (color_type == 4 and bit_depth not in (8, 16))
                        or (color_type == 6 and bit_depth not in (8, 16))
                    ):
                        return "invalid PNG image header values"
                    channels = {0: 1, 2: 3, 3: 1, 4: 2, 6: 4}[color_type]
                    passes = (
                        ((0, 0, 1, 1),)
                        if interlace == 0 else
                        ((0, 0, 8, 8), (4, 0, 8, 8), (0, 4, 4, 8),
                         (2, 0, 4, 4), (0, 2, 2, 4), (1, 0, 2, 2), (0, 1, 1, 2))
                    )
                    expected_decoded_size = 0
                    for start_x, start_y, step_x, step_y in passes:
                        pass_width = max(0, (width - start_x + step_x - 1) // step_x)
                        pass_height = max(0, (height - start_y + step_y - 1) // step_y)
                        if pass_width and pass_height:
                            row_bytes = (pass_width * channels * bit_depth + 7) // 8
                            expected_decoded_size += (row_bytes + 1) * pass_height
                    if expected_decoded_size > max_decoded_size:
                        return "PNG image exceeds the safe decode size limit"
                    saw_ihdr = True
                if chunk_type == b"IDAT":
                    saw_idat = True
                elif chunk_type == b"IEND":
                    saw_iend = True
                    if (
                        decompressor is None
                        or not decompressor.eof
                        or decoded_size != expected_decoded_size
                    ):
                        return "invalid or incomplete PNG image data"
                if chunk_type == b"PLTE" and (
                    not length or length > 768 or length % 3
                ):
                    return "invalid PNG palette"
            if image_file.read(1):
                return "unexpected data after PNG end chunk"
    except OSError as exc:
        return str(exc)
    except (struct.error, OverflowError, zlib.error) as exc:
        return f"invalid PNG structure: {exc}"

    try:
        from PIL import Image
    except ImportError:
        return None
    try:
        with Image.open(str(source)) as image:
            image.verify()
    except Exception as exc:
        return f"image decoder rejected PNG: {exc}"
    return None


class ModDatabase:
    """Persistent mod database backed by JSON."""

    def __init__(self):
        import threading
        _cfg.ensure_dirs()
        self._mods: Dict[str, ModInfo] = {}
        self._lock = threading.RLock()
        self._change_callbacks = []
        self._recovery_required = False
        self._recovery_backup = None
        self._texture_winners: Dict[str, str] = {}
        self._texture_winners_recovery_required = False
        self._load()
        self._load_texture_winners()

    # ------------------------------------------------------------------
    # Persistence
    # ------------------------------------------------------------------

    def _load(self):
        db_file = _cfg.MODS_DB_FILE
        if db_file.exists():
            try:
                with open(db_file, "r", encoding="utf-8") as f:
                    raw = json.load(f)
                if not isinstance(raw, dict):
                    logger.warning(
                        "Failed to load mod database %s: expected a JSON object at the top level",
                        db_file,
                    )
                    self._recovery_required = True
                    self._mods = {}
                    return
                # Load entries individually so a single corrupt record does not
                # wipe the entire mod database.
                mods: Dict[str, ModInfo] = {}
                for k, v in raw.items():
                    try:
                        mods[k] = ModInfo.from_dict(v)
                    except (KeyError, TypeError, ValueError) as exc:
                        logger.warning("Skipping corrupt mod entry %s: %s", k, exc)
                        self._recovery_required = True
                self._mods = mods
            except (OSError, json.JSONDecodeError, TypeError) as exc:
                logger.warning("Failed to load mod database %s: %s", db_file, exc)
                self._recovery_required = True
                self._mods = {}

    def save(self):
        with self._lock:
            db_file = _cfg.MODS_DB_FILE
            db_file.parent.mkdir(parents=True, exist_ok=True)
            if self._recovery_required and self._recovery_backup is None and db_file.exists():
                self._recovery_backup = _preserve_corrupt_database(db_file)
            data = {k: v.to_dict() for k, v in self._mods.items()}
            _atomic_json_write(db_file, data)
            self._recovery_required = False
            self._recovery_backup = None
            callbacks = tuple(self._change_callbacks)
        for callback in callbacks:
            try:
                callback()
            except Exception:
                logger.exception("Mod database change callback failed")

    def subscribe_changed(self, callback):
        """Register an application callback for durable mod database changes."""
        if not callable(callback):
            raise TypeError("Mod database change callback must be callable.")
        with self._lock:
            if callback not in self._change_callbacks:
                self._change_callbacks.append(callback)

    def reload(self):
        """Reload mod and texture-preference state after an explicit recovery."""
        with self._lock:
            self._mods = {}
            self._recovery_required = False
            self._recovery_backup = None
            self._texture_winners = {}
            self._texture_winners_recovery_required = False
            self._load()
            self._load_texture_winners()

    def refresh_deployed_ownership_signatures(self, *, persist=True):
        """Refresh identity signatures after journal rollback atomically restored files."""
        changed = False
        with self._lock:
            for mod in self._mods.values():
                for path, record in mod.deployed_files.items():
                    if not isinstance(record, dict):
                        continue
                    try:
                        info = Path(path).stat()
                    except OSError:
                        continue
                    signature = [
                        info.st_dev, info.st_ino, info.st_size,
                        info.st_mtime_ns, info.st_ctime_ns,
                    ]
                    if record.get("stat") != signature:
                        record["stat"] = signature
                        changed = True
            if changed and persist:
                self.save()
        return changed

    @staticmethod
    def _texture_winners_file() -> Path:
        return _cfg.get_data_dir() / "texture_winners.json"

    def _load_texture_winners(self):
        path = self._texture_winners_file()
        if not path.exists():
            return
        try:
            with path.open("r", encoding="utf-8") as handle:
                data = json.load(handle)
            if not isinstance(data, dict):
                raise ValueError("expected an object mapping texture paths to mod IDs")
            for key, provider_id in data.items():
                try:
                    normalized = _normalise_texture_key(key)
                    if not isinstance(provider_id, str) or not provider_id:
                        raise ValueError("provider ID must be a non-empty string")
                except ValueError as exc:
                    logger.warning("Ignoring invalid saved texture winner %r: %s", key, exc)
                    self._texture_winners_recovery_required = True
                    continue
                self._texture_winners[normalized] = provider_id
        except (OSError, json.JSONDecodeError, TypeError, ValueError) as exc:
            logger.warning("Could not load texture winner preferences %s: %s", path, exc)
            self._texture_winners_recovery_required = True

    def get_texture_winners(self) -> Dict[str, str]:
        with self._lock:
            return dict(self._texture_winners)

    def set_texture_winners(self, winners: Dict[str, str]):
        if not isinstance(winners, dict):
            raise ValueError("Texture winners must be a mapping")
        normalized = {}
        for key, provider_id in winners.items():
            key = _normalise_texture_key(key)
            if not isinstance(provider_id, str) or not provider_id:
                raise ValueError("Texture winner provider IDs must be non-empty strings")
            normalized[key] = provider_id
        with self._lock:
            previous = self._texture_winners
            self._texture_winners = normalized
            path = self._texture_winners_file()
            try:
                path.parent.mkdir(parents=True, exist_ok=True)
                if self._texture_winners_recovery_required and path.exists():
                    _preserve_corrupt_database(path)
                _atomic_json_write(path, self._texture_winners)
                self._texture_winners_recovery_required = False
            except Exception:
                self._texture_winners = previous
                raise

    # ------------------------------------------------------------------
    # CRUD
    # ------------------------------------------------------------------

    def add(self, mod: ModInfo):
        with self._lock:
            previous = self._mods.get(mod.id)
            self._mods[mod.id] = mod
            try:
                self.save()
            except Exception:
                if previous is None:
                    self._mods.pop(mod.id, None)
                else:
                    self._mods[mod.id] = previous
                raise

    def add_many(self, mods: List[ModInfo], enable_existing=()):
        """Persist a discovery batch atomically, restoring memory on failure."""
        with self._lock:
            previous = self._mods.copy()
            enabled = [(mod, mod.enabled) for mod in enable_existing]
            try:
                for mod in enable_existing:
                    mod.enabled = True
                for mod in mods:
                    self._mods[mod.id] = mod
                if mods or enabled:
                    self.save()
            except Exception:
                self._mods = previous
                for mod, state in enabled:
                    mod.enabled = state
                raise

    def remove(self, mod_id: str):
        with self._lock:
            previous = self._mods.pop(mod_id, None)
            try:
                self.save()
            except Exception:
                if previous is not None:
                    self._mods[mod_id] = previous
                raise

    def get(self, mod_id: str) -> Optional[ModInfo]:
        with self._lock:
            return self._mods.get(mod_id)

    def all(self) -> List[ModInfo]:
        with self._lock:
            return list(self._mods.values())

    def by_type(self, mod_type: ModType) -> List[ModInfo]:
        with self._lock:
            return [m for m in self._mods.values() if m.mod_type == mod_type]

    def update(self, mod: ModInfo):
        with self._lock:
            self._mods[mod.id] = mod
            self.save()

    def apply_update_status(self, mod_id: str, source: str, version: str, has_update: bool) -> bool:
        """Persist a check only if the mod and checked metadata are still current."""
        with self._lock:
            mod = self._mods.get(mod_id)
            if mod is None or (mod.source_url, mod.version) != (source, version):
                return False
            if mod.has_update == has_update:
                return True
            previous = mod.has_update
            mod.has_update = has_update
            try:
                self.save()
            except Exception:
                mod.has_update = previous
                raise
            return True


class ModManager:
    """High-level mod management operations."""

    def __init__(self, db: ModDatabase):
        self.db = db
        self._deployment_depth = 0
        self._affected_paths = None
        self._affected_texture_paths = None
        self._live_roots = ()

    def get_texture_winner(self, relative_path: str) -> Optional[str]:
        """Return the saved provider ID for one deployment-relative texture path."""
        key = _normalise_texture_key(relative_path)
        winners = self._get_texture_winners()
        return winners.get(key) if isinstance(winners, dict) else None

    def _get_texture_winners(self) -> Dict[str, str]:
        getter = getattr(self.db, "get_texture_winners", None)
        winners = getter() if callable(getter) else {}
        return dict(winners) if isinstance(winners, dict) else {}

    def get_texture_winners(self) -> Dict[str, str]:
        """Return a detached snapshot of all saved texture provider choices."""
        return self._get_texture_winners()

    def _store_texture_winners(self, winners: Dict[str, str]):
        setter = getattr(self.db, "set_texture_winners", None)
        if not callable(setter):
            raise TypeError("Mod database does not support persistent texture winner preferences")
        setter(winners)

    @staticmethod
    def _sync_active_profile_texture_winners(winners: Dict[str, str], previous=None, keys=None):
        """Keep the active profile snapshot aligned with texture-browser edits."""
        from src.core.config_manager import PROFILES_FILE
        from src.core.mod_profile import ModProfileManager

        path = Path(PROFILES_FILE)
        if not path.exists():
            return
        profiles = ModProfileManager(str(path))
        if profiles.load_error:
            raise ValueError(f"Could not update active profile texture choices: {profiles.load_error}")
        active = profiles.get_active()
        if active is None:
            return
        if active.texture_rules and previous is not None:
            fixed = dict(active.texture_winners or {})
            for key in keys if keys is not None else set(winners) | set(previous):
                if key in winners:
                    fixed[key] = winners[key]
                else:
                    fixed.pop(key, None)
            active.texture_winners = fixed
        else:
            active.texture_winners = dict(winners)
        profiles.save()

    def _store_texture_winners_and_profile(
        self, winners: Dict[str, str], previous: Dict[str, str], keys=None,
    ):
        self._store_texture_winners(winners)
        try:
            self._sync_active_profile_texture_winners(winners, previous, keys)
        except Exception as exc:
            try:
                self._store_texture_winners(previous)
            except Exception as rollback_exc:
                raise RuntimeError(
                    "Texture choices were saved, but updating the active profile failed "
                    "and the global preference rollback also failed."
                ) from rollback_exc
            raise RuntimeError(
                "Active profile texture choices could not be saved; prior choices were restored."
            ) from exc

    @staticmethod
    def _validate_texture_winner_snapshot(winners: Dict[str, str]) -> Dict[str, str]:
        if not isinstance(winners, dict):
            raise ValueError("Texture winners must be a mapping")
        normalized = {}
        for key, provider_id in winners.items():
            normalized_key = _normalise_texture_key(key)
            if not isinstance(provider_id, str) or not provider_id:
                raise ValueError("Texture winner provider IDs must be non-empty strings")
            normalized[normalized_key] = provider_id
        return normalized

    def preview_dynamic_texture_rules(self, profile, rules=None, metadata=None, config=None, *, enabled_ids=None):
        """Evaluate exact manifest-scoped rules; fixed paths win, then first rule wins.

        Returns ``targets`` (path to provider_id/status/reason/rule_id) and
        ``warnings``. Unresolved decisions never authorize changing a winner.
        Default metadata is freshly loaded on every call.
        """
        from src.core.mod_profile import validate_texture_rules
        from src.core.texture_metadata_provider import OfflineTextureMetadataLibrary, TextureMetadataQuery

        rules = validate_texture_rules(profile.texture_rules if rules is None else rules)
        fixed = self._validate_texture_winner_snapshot(profile.texture_winners or {})
        library = metadata if metadata is not None else OfflineTextureMetadataLibrary()
        active = [rule for rule in rules if rule["enabled"]]
        warnings = []
        manifests = {rule["manifest_id"]: library.get_manifest(rule["manifest_id"]) for rule in active}
        missing = {key for key, value in manifests.items() if value is None}
        warnings.extend(f"Metadata manifest {key!r} is unavailable." for key in sorted(missing))
        serials = {rule["game_serial"] for rule in active}
        serial_lookup = {serial.casefold(): serial for serial in serials}
        roots = self._configured_live_roots(config)
        mods = [mod for mod in self.db.by_type(ModType.TEXTURE_PACK)
                if mod.installed and not mod.discovered and mod.author != "Existing Installation"
                and not self._existing(mod, config)
                and not any(root.is_relative_to(Path(mod.path).resolve()) for root in roots)]
        by_id = {mod.id: mod for mod in mods}
        if enabled_ids is not None:
            if not isinstance(enabled_ids, (list, tuple, set, frozenset)) or any(
                not isinstance(id, str) or not id for id in enabled_ids
            ):
                raise ValueError("Enabled IDs must be a collection of mod IDs")
            enabled_ids = set(enabled_ids)
        def enabled(mod):
            return mod.enabled if enabled_ids is None else mod.id in enabled_ids

        unavailable = {rule["id"] for rule in active
                       if rule["provider_id"] not in by_id or not enabled(by_id[rule["provider_id"]])}
        warnings.extend(f"Texture rule {id!r} has an unavailable provider." for id in sorted(unavailable))
        candidates = {}
        for mod in mods:
            source = Path(mod.path)
            files = (path for path in source.rglob("*") if path.is_file()) if source.is_dir() else [source]
            for path in files:
                try:
                    key = _normalise_texture_key(path.relative_to(source).as_posix() if source.is_dir() else path.name)
                except ValueError:
                    continue
                if self._texture_source(mod, key) is None:
                    continue
                scoped = {serial_lookup[part.casefold()] for part in PurePosixPath(key).parts[:-1]
                          if part.casefold() in serial_lookup}
                game_id = getattr(mod, "game_id", "")
                if isinstance(game_id, str) and game_id.casefold() in serial_lookup:
                    scoped.add(serial_lookup[game_id.casefold()])
                if scoped:
                    candidates.setdefault(key, set()).update(scoped)
                    if len(candidates) > 100_000:
                        raise ValueError("Too many dynamic texture targets")
        targets = {}
        for key in sorted(candidates):
            matching = []
            queries = {}
            for rule in active:
                serial = rule["game_serial"]
                if serial not in candidates[key]:
                    continue
                query_key = (
                    serial, rule["release_crc"], rule["release_region"],
                    rule["release_revision"],
                )
                if query_key not in queries:
                    queries[query_key] = library.find(
                        TextureMetadataQuery(
                            serial, PurePosixPath(key).name, rule["release_crc"],
                            rule["release_region"], rule["release_revision"],
                        )
                    )
                field = {"entity": "entity_id", "category": "category", "lod_family": "lod_family"}[rule["kind"]]
                records = [record for record in queries[query_key]
                           if record.manifest_id == rule["manifest_id"]
                           and getattr(record, field) == rule["collection_id"]]
                if records:
                    matching.append((rule, records))
            if not matching:
                continue
            rule, records = matching[0]
            if len(matching) > 1:
                warnings.append(f"Overlapping texture rules for {key}; first rule {rule['id']!r} takes precedence.")
            if key in fixed:
                targets[key] = {"provider_id": fixed[key], "status": "fixed",
                                "reason": "Explicit path choice takes precedence.", "rule_id": rule["id"]}
            elif len(candidates[key]) > 1 or any(record.ambiguous for record in records):
                targets[key] = {"provider_id": rule["provider_id"], "status": "unresolved",
                                "reason": "Ambiguous metadata or game scope.", "rule_id": rule["id"]}
            else:
                provider = by_id.get(rule["provider_id"])
                if provider is None or not enabled(provider) or self._texture_source(provider, key) is None:
                    targets[key] = {"provider_id": rule["provider_id"], "status": "unresolved",
                                    "reason": "Provider unavailable or missing target.", "rule_id": rule["id"]}
                else:
                    targets[key] = {"provider_id": rule["provider_id"], "status": "resolved",
                                    "reason": "Matching dynamic rule.", "rule_id": rule["id"]}
            if targets[key]["status"] == "unresolved":
                warnings.append(f"Unresolved texture rule for {key}: {targets[key]['reason']}")
        rules_by_id = {rule["id"]: rule for rule in active}
        for key, entry in profile.texture_rule_snapshot.items():
            old_rule = rules_by_id.get(entry["rule_id"])
            if old_rule is None or key in targets or key in fixed:
                continue
            provider = by_id.get(old_rule["provider_id"])
            if (old_rule["manifest_id"] in missing or provider is None or not enabled(provider)
                    or self._texture_source(provider, key) is None):
                targets[key] = {"provider_id": old_rule["provider_id"], "status": "unresolved",
                                "reason": "Previous rule target is unavailable.", "rule_id": old_rule["id"]}
                warnings.append(f"Unresolved texture rule for {key}: Previous rule target is unavailable.")
        proposed = {
            key: {"provider_id": item["provider_id"], "rule_id": item["rule_id"]}
            for key, item in targets.items() if item["status"] == "resolved"
        }
        missing_rule_ids = {rule["id"] for rule in active if rule["manifest_id"] in missing}
        for key, value in profile.texture_rule_snapshot.items():
            if (value["rule_id"] in missing_rule_ids or
                    (key in targets and targets[key]["status"] == "unresolved")) and key not in fixed:
                proposed.setdefault(key, dict(value))
        current_winners = self._get_texture_winners()
        desired = dict(fixed)
        desired.update({key: value["provider_id"] for key, value in proposed.items()})
        return {"profile_name": profile.name, "rules": rules, "fixed": fixed,
                "targets": targets, "warnings": warnings,
                "current_winners": current_winners,
                "needs_apply": (proposed != profile.texture_rule_snapshot
                                or any(current_winners.get(key) != value for key, value in desired.items())),
                "needs_review": bool(missing or unavailable or any(item["status"] == "unresolved" for item in targets.values()))}

    @_deployment_operation
    def apply_dynamic_texture_rules(self, profile, rules=None, metadata=None, config=None, *, profiles=None,
                                    expected_plan=None, expected_active=None):
        """Persist a profile's rules and apply its fixed and resolved dynamic snapshot.

        ``profiles`` may supply the owning ModProfileManager. Otherwise the
        configured profile store is loaded. Other profiles are not modified.
        """
        from src.core.mod_profile import ModProfileManager, validate_texture_rules
        from src.core.texture_metadata_provider import OfflineTextureMetadataLibrary
        if config is None:
            raise ValueError("Configure a PCSX2 texture destination before applying rules")
        rules = validate_texture_rules(profile.texture_rules if rules is None else rules)
        if profiles is None:
            profiles = ModProfileManager(str(_cfg.PROFILES_FILE))
        if profiles.load_error:
            raise ValueError(f"Could not load profiles: {profiles.load_error}")
        supplied = profiles.get_profile(profile.name)
        current = ModProfileManager(str(profiles._path))
        if current.load_error:
            raise ValueError(f"Could not load profiles: {current.load_error}")
        if expected_active is not None and current.get_active_name() != expected_active:
            raise ValueError("Active profile changed; reload and preview before applying rules")
        stored = current.get_profile(profile.name)
        if stored is None or supplied is None:
            raise ValueError("Profile is not present in the profile store")
        if stored.to_dict() != profile.to_dict():
            raise ValueError("Profile changed; reload and preview before applying rules")
        library = metadata if metadata is not None else OfflineTextureMetadataLibrary()
        plan = self.preview_dynamic_texture_rules(stored, rules, library, config)
        if expected_plan is None:
            raise ValueError("A confirmed dynamic texture preview is required")
        if expected_plan != plan:
            raise ValueError("Dynamic texture preview is stale; preview again")
        previous = self._get_texture_winners()
        snapshot = dict(profile.texture_winners or {})
        missing_rule_ids = {
            rule["id"] for rule in rules if rule["enabled"]
            and library.get_manifest(rule["manifest_id"]) is None
        }
        dynamic = {key: dict(value) for key, value in stored.texture_rule_snapshot.items()
                   if value["rule_id"] in missing_rule_ids and key not in snapshot}
        snapshot.update({key: value["provider_id"] for key, value in dynamic.items()})
        for key, decision in plan["targets"].items():
            if decision["status"] == "resolved":
                snapshot[key] = decision["provider_id"]
                dynamic[key] = {"provider_id": decision["provider_id"], "rule_id": decision["rule_id"]}
            elif decision["status"] == "unresolved" and key in previous:
                snapshot[key] = previous[key]
                old = stored.texture_rule_snapshot.get(key)
                if old and old["provider_id"] == previous[key]:
                    dynamic[key] = dict(old)
        old_rules, old_snapshot = stored.texture_rules, stored.texture_rule_snapshot
        try:
            stored.texture_rules = validate_texture_rules(rules)
            stored.texture_rule_snapshot = dynamic
            current.save()
            count, warnings = self.apply_texture_winner_snapshot(snapshot, config)
        except BaseException:
            stored.texture_rules = old_rules
            stored.texture_rule_snapshot = old_snapshot
            raise
        profile.texture_rules = validate_texture_rules(rules)
        profile.texture_rule_snapshot = deepcopy(dynamic)
        supplied.texture_rules = validate_texture_rules(rules)
        supplied.texture_rule_snapshot = deepcopy(dynamic)
        return count, list(dict.fromkeys(plan["warnings"] + warnings))

    def refresh_dynamic_texture_rules(self, config, *, metadata=None, profiles=None):
        """Preview active rules after changes, without deploying or persisting."""
        from src.core.mod_profile import ModProfileManager
        if profiles is None:
            profiles = ModProfileManager(str(_cfg.PROFILES_FILE))
        if profiles.load_error:
            raise ValueError(f"Could not load profiles: {profiles.load_error}")
        active = profiles.get_active()
        if active is None or not (active.texture_rules or active.texture_rule_snapshot):
            return None
        return self.preview_dynamic_texture_rules(active, metadata=metadata, config=config)

    @_deployment_operation
    def apply_texture_winner_snapshot(
        self, winners: Dict[str, str], config=None,
    ) -> Tuple[int, List[str]]:
        """Replace effective texture choices and reconcile every changed texture path.

        Unavailable provider IDs remain saved as unresolved preferences; the
        deployment selector safely falls back to the enabled priority winner.
        """
        normalized = self._validate_texture_winner_snapshot(winners)
        previous = self._get_texture_winners()
        changed = {
            key for key in set(previous) | set(normalized)
            if previous.get(key) != normalized.get(key)
        }
        if not changed:
            return 0, []
        try:
            self._store_texture_winners(normalized)
        except Exception as exc:
            raise RuntimeError("Profile texture choices could not be saved; deployment was not started.") from exc
        if config is None:
            return 0, []
        providers = [
            mod for mod in self.db.by_type(ModType.TEXTURE_PACK)
            if mod.enabled and not getattr(mod, "discovered", False)
            and getattr(mod, "author", "") != "Existing Installation"
            and any(self._texture_source(mod, key) is not None for key in changed)
        ]
        covered = {
            key for key in changed
            if any(self._texture_source(mod, key) is not None for mod in providers)
        }
        warnings = [
            f"No enabled managed texture provider remains for {key}; the existing output was left for review."
            for key in sorted(changed - covered)
        ]
        if not providers:
            return 0, warnings
        try:
            count, notices = self._reconcile_deployment(
                providers, config, only_texture_paths=changed,
            )
        except Exception as exc:
            try:
                self._store_texture_winners(previous)
                _rollback_count, rollback_notices = self._reconcile_deployment(
                    providers, config, only_texture_paths=changed,
                )
                if rollback_notices:
                    raise RuntimeError("; ".join(rollback_notices))
            except Exception as rollback_exc:
                raise RuntimeError(
                    "Profile texture deployment failed; restoring the previous preference snapshot "
                    "and deployed files failed or reported warnings. Review texture deployment state."
                ) from rollback_exc
            raise RuntimeError(
                "Profile texture deployment did not complete; the previous preference snapshot "
                "and affected deployed files were restored."
            ) from exc
        return count, list(dict.fromkeys(warnings + notices))

    @staticmethod
    def _texture_source(mod: ModInfo, relative_path: str) -> Optional[Path]:
        source = Path(mod.path)
        candidate = source / relative_path if source.is_dir() else source
        if source.is_file() and (
            source.name != Path(relative_path).name or "/" in relative_path
            or source.is_symlink()
        ):
            return None
        if not candidate.is_file() or candidate.is_symlink():
            return None
        root = source.resolve() if source.is_dir() else source.parent.resolve()
        try:
            return candidate if candidate.resolve().is_relative_to(root) else None
        except OSError:
            return None

    @_deployment_operation
    def set_texture_winner(
        self, relative_path: str, provider_id: str, config,
    ) -> Tuple[int, List[str]]:
        """Persist a per-file provider choice and reconcile through guarded deployment."""
        return self.set_texture_winners({relative_path: provider_id}, config)

    @_deployment_operation
    def set_texture_collection_winner(
        self, relative_paths, provider_id: str, config, *, preserve_exceptions: bool = True,
    ) -> Tuple[int, List[str]]:
        """Apply a provider to explicit metadata-derived paths, without inferring members.

        Existing different-provider per-path choices take precedence when
        preserving exceptions. Otherwise this snapshot intentionally overrides
        those choices, including choices made by an earlier collection.
        """
        if not isinstance(relative_paths, (list, tuple, set, frozenset)):
            raise ValueError("Texture collection paths must be an explicit bounded collection")
        if not relative_paths or len(relative_paths) > 100_000:
            raise ValueError("Texture collection must contain between 1 and 100000 paths")
        if not isinstance(preserve_exceptions, bool):
            raise ValueError("preserve_exceptions must be a boolean")
        if not isinstance(provider_id, str) or not provider_id.strip():
            raise ValueError("Texture winner provider ID must be a non-empty string")
        if config is None:
            raise ValueError("Configure a PCSX2 texture destination before applying a winner")
        keys = {_normalise_texture_key(path) for path in relative_paths}
        if any(not _safe_name(key) for key in keys):
            raise ValueError("Texture collection contains an unsafe path")
        provider = next(
            (mod for mod in self.db.by_type(ModType.TEXTURE_PACK) if mod.id == provider_id),
            None,
        )
        roots = self._configured_live_roots(config)
        if (
            provider is None or not provider.enabled or self._existing(provider, config)
            or not Path(provider.path).exists()
            or any(root.is_relative_to(Path(provider.path).resolve()) for root in roots)
        ):
            raise ValueError(f"Provider {provider_id!r} is unavailable")
        previous = self._get_texture_winners()
        choices = {
            key: provider_id for key in keys
            if not preserve_exceptions or previous.get(key) in (None, provider_id)
        }
        if not choices:
            return 0, []
        return self.set_texture_winners(choices, config)

    @_deployment_operation
    def set_texture_winners(
        self, choices: Dict[str, str], config,
    ) -> Tuple[int, List[str]]:
        """Apply multiple validated per-texture choices in one reconciliation."""
        if not isinstance(choices, dict) or not choices:
            raise ValueError("At least one texture winner choice is required")
        if config is None:
            raise ValueError("Configure a PCSX2 texture destination before applying a winner")
        mods_by_id = {mod.id: mod for mod in self.db.by_type(ModType.TEXTURE_PACK)}
        normalized = {}
        providers = {}
        for relative_path, provider_id in choices.items():
            key = _normalise_texture_key(relative_path)
            provider = mods_by_id.get(provider_id)
            if (
                provider is None or not provider.enabled
                or provider.discovered or provider.author == "Existing Installation"
                or self._existing(provider, config)
                or self._texture_source(provider, key) is None
            ):
                raise ValueError(
                    f"Provider {provider_id!r} is unavailable or does not contain {key}"
                )
            normalized[key] = provider_id
            providers[provider.id] = provider
        previous = self._get_texture_winners()
        winners = dict(previous)
        winners.update(normalized)
        try:
            self._store_texture_winners_and_profile(winners, previous, set(normalized))
        except Exception as exc:
            raise RuntimeError("Texture preference could not be saved; deployment was not started.") from exc
        try:
            return self._reconcile_deployment(
                list(providers.values()), config, only_texture_paths=set(normalized)
            )
        except Exception as exc:
            raise RuntimeError(
                "Texture preferences were saved, but deployment did not complete. "
                "Retry the decision after resolving the reported error."
            ) from exc

    @_deployment_operation
    def reset_texture_winner(
        self, relative_path: str, config,
    ) -> Tuple[int, List[str]]:
        """Remove one manual choice and restore priority-based deployment."""
        return self.reset_texture_winners([relative_path], config)

    @_deployment_operation
    def reset_texture_winners(
        self, relative_paths: List[str], config,
    ) -> Tuple[int, List[str]]:
        """Reset several manual choices and reconcile by ordinary priorities."""
        if not isinstance(relative_paths, (list, tuple, set)):
            raise ValueError("Texture paths to reset must be a sequence")
        keys = {_normalise_texture_key(path) for path in relative_paths}
        if not keys:
            return 0, []
        previous = self._get_texture_winners()
        changed = keys.intersection(previous)
        if not changed:
            return 0, []
        if config is None:
            raise ValueError("Configure a PCSX2 texture destination before resetting a winner")
        winners = dict(previous)
        for key in changed:
            del winners[key]
        try:
            self._store_texture_winners_and_profile(winners, previous, changed)
        except Exception as exc:
            raise RuntimeError("Texture preference could not be saved; deployment was not started.") from exc
        sources = [mod for mod in self.db.by_type(ModType.TEXTURE_PACK) if mod.enabled and any(
            self._texture_source(mod, key) is not None for key in changed
        )]
        if not sources:
            target = _cfg.get_data_dir()
            if config is not None:
                from src.core.pcsx2_layout import get_deploy_path
                configured = get_deploy_path(config, ModType.TEXTURE_PACK)
                if configured:
                    target = Path(configured)
            return 0, [
                f"Texture preference reset; no enabled provider remains for {key}."
                + (
                    f" An existing output was left untouched for review: {Path(target) / key}."
                    if (Path(target) / key).exists() else ""
                )
                for key in sorted(changed)
            ]
        try:
            return self._reconcile_deployment(sources, config, only_texture_paths=changed)
        except Exception as exc:
            raise RuntimeError(
                "Texture preferences were reset, but deployment did not complete. "
                "Retry the reset after resolving the reported error."
            ) from exc

    def _begin_deployment(self):
        if self._deployment_depth == 0:
            mods = self.db.all()
            self._source_roots = {Path(m.path).resolve() for m in mods}
            self._deployment_owners = {key: m for m in mods for key in m.deployed_files}
            self._pending_deployments = 0
        self._deployment_depth += 1

    def _end_deployment(self):
        self._deployment_depth -= 1
        if self._deployment_depth == 0 and self._pending_deployments:
            self.db.save()
            self._pending_deployments = 0

    # ------------------------------------------------------------------
    # Installed-content sync
    # ------------------------------------------------------------------

    def auto_import_unmanaged_content(self, config) -> int:
        """Import unmanaged installed PCSX2 content into the mod database.

        Returns the number of new items imported.
        """
        snapshot = self.scan_installed_content(config, self.db.all())
        return self.apply_installed_content(snapshot, config)

    @staticmethod
    def scan_installed_content(config, mods):
        """Scan detached mod records without accessing the database."""
        from src.core.installed_scanner import scan_all
        tracked = {str(Path(m.path).resolve()) for m in mods if m.discovered}
        # A recorded deployment is not evidence that its entire texture
        # directory belongs to us, so only exclude individual output files.
        tracked.update(path for m in mods for path in m.deployed_files)
        return scan_all(config, tracked, lightweight=True), tracked

    def apply_installed_content(self, snapshot, config) -> int:
        """Register a scan against current records without rescanning the disk."""
        from src.core.pcsx2_layout import get_deploy_path
        unmanaged, scanned_tracked = snapshot
        mods = self.db.all()
        tracked = {str(Path(m.path).resolve()) for m in mods if m.discovered}
        tracked.update(path for m in mods for path in m.deployed_files)
        changed_paths = [Path(path).resolve() for path in tracked.symmetric_difference(scanned_tracked)]
        imported = []
        for item in unmanaged:
            path = str(item.path.resolve())
            if path in tracked:
                continue
            configured = get_deploy_path(config, item.item_type)
            if not configured or not Path(path).is_relative_to(Path(configured).resolve()):
                continue
            if item.item_type == ModType.TEXTURE_PACK:
                if not item.path.is_dir():
                    continue
                witness = getattr(item, "unmanaged_file", None)
                if (
                    witness is None or not witness.is_file()
                    or not witness.resolve().is_relative_to(Path(path))
                    or str(witness.resolve()) in tracked
                ):
                    continue
            elif not item.path.is_file():
                continue
            if item.item_type == ModType.TEXTURE_PACK and any(
                changed.is_relative_to(Path(path)) for changed in changed_paths
            ):
                continue
            try:
                imported.append(ModInfo(
                    id=str(uuid.uuid4()),
                    path=path,
                    mod_type=item.item_type,
                    name=f"{item.name} (Detected)",
                    author="Existing Installation",
                    description="Auto-detected from existing PCSX2 content.",
                    game_id=(item.serial or "").upper(),
                    discovered=True,
                ))
                tracked.add(path)
            except Exception as exc:
                logger.warning("Auto-import failed for %s: %s", item.path, exc)
                continue

        live_roots = self._configured_live_roots(config)
        to_enable = [mod for mod in mods if not mod.enabled and self._existing(mod, roots=live_roots)]
        try:
            self.db.add_many(imported, to_enable)
        except Exception as exc:
            logger.warning("Auto-import failed while saving detected content: %s", exc)
            raise
        return len(imported)

    @staticmethod
    def _configured_live_roots(config):
        if config is None:
            return ()
        from src.core.pcsx2_layout import get_deploy_path
        roots = []
        for kind in ModType:
            path = get_deploy_path(config, kind)
            if path:
                root = Path(os.path.abspath(path))
                roots.extend((root, root.resolve()))
        return tuple(roots)

    def _existing(self, mod: ModInfo, config=None, target=None, *, roots=None) -> bool:
        if mod.discovered or mod.author == "Existing Installation":
            return True
        roots = (self._configured_live_roots(config) if roots is None else roots) + self._live_roots
        if target is not None:
            root = Path(os.path.abspath(target))
            roots += (root, root.resolve())
        source = Path(os.path.abspath(mod.path))
        return any(candidate == root or candidate.is_relative_to(root)
                   for candidate in (source, source.resolve()) for root in roots)

    @staticmethod
    def _signature(path: Path):
        stat = path.stat()
        return [stat.st_dev, stat.st_ino, stat.st_size, stat.st_mtime_ns, stat.st_ctime_ns]

    def _owner(self, dest: Path):
        key = str(dest.resolve())
        candidates = ([self._deployment_owners[key]] if key in self._deployment_owners else []) if self._deployment_depth else self.db.all()
        for mod in candidates:
            record = mod.deployed_files.get(key)
            if isinstance(record, dict) and dest.is_file():
                try:
                    if record.get("stat") == self._signature(dest):
                        return mod, record
                except OSError:
                    pass
        return None, None

    def _can_write(self, dest: Path, sources: List[Path], warnings: List[str]) -> bool:
        resolved = dest.resolve()
        if dest.is_symlink():
            warnings.append(f"Skipped symlink destination: {dest}")
            return False
        if any(resolved == src.resolve() for src in sources):
            warnings.append(f"Skipped self-copy: {dest}")
            return False
        roots = self._source_roots if self._deployment_depth else {Path(mod.path).resolve() for mod in self.db.all()}
        if resolved in roots or any(parent in roots for parent in resolved.parents):
            warnings.append(f"Skipped destination overlapping a mod source: {dest}")
            return False
        if dest.exists() or dest.is_symlink():
            owner, _ = self._owner(dest)
            if not owner:
                warnings.append(f"Skipped unowned or modified destination: {dest}")
                return False
        return True

    def _source_signatures(self, sources: List[Path]):
        # Snapshot before staging so a concurrent edit cannot make stale output
        # appear current, or prevent ownership being recorded after replacement.
        return [[str(src.resolve()), self._signature(src)] for src in sources]

    def _record_write(self, mod: ModInfo, dest: Path, source_signatures):
        key = str(dest.resolve())
        previous = self._deployment_owners.get(key)
        record = {
            "stat": self._signature(dest),
            "sources": source_signatures,
        }
        if previous is not None:
            previous.deployed_files.pop(key, None)
        mod.deployed_files[key] = record
        self._deployment_owners[key] = mod
        self._pending_deployments += 1

    def _unchanged(self, dest: Path, sources: List[Path]) -> bool:
        _, record = self._owner(dest)
        if not record:
            return False
        try:
            return record.get("sources") == [
                [str(src.resolve()), self._signature(src)] for src in sources
            ]
        except OSError:
            return False

    def _disable_warning(self, mod: ModInfo, config) -> str:
        self._begin_deployment()
        try:
            return self._disable_warning_impl(mod, config)
        finally:
            self._end_deployment()

    def _disable_warning_impl(self, mod: ModInfo, config) -> str:
        if self._existing(mod, config):
            return f"Existing content '{mod.name}' cannot be disabled safely."
        if mod.mod_type == ModType.SAVE_FILE:
            return ""
        if config is None:
            return f"Cannot disable '{mod.name}' without a configured PCSX2 destination."
        from src.core.pcsx2_layout import get_deploy_path
        path = get_deploy_path(config, mod.mod_type)
        if not path:
            return f"No target path configured for {mod.mod_type.value}."
        target, src = Path(path), Path(mod.path)
        root, source = target.resolve(), src.resolve()
        if source == root or source.is_relative_to(root) or root.is_relative_to(source):
            return f"Source for '{mod.name}' overlaps its PCSX2 folder."
        if not src.exists():
            return f"Missing source for '{mod.name}'; cannot safely disable it."
        if mod.mod_type == ModType.COVER_ART:
            from src.core.game_registry import detect_game_serial, detect_serial_from_path, normalise_serial
            serial = normalise_serial(mod.game_id) if mod.game_id else ""
            serial = serial or detect_game_serial(str(src)) or detect_serial_from_path(str(src))
            destinations = [target / (f"{serial}.png" if serial else src.name)]
        elif mod.mod_type in (ModType.PNACH, ModType.CHEAT):
            from src.core.pnach import extract_game_crc
            files = src.rglob("*.pnach") if src.is_dir() else [src]
            destinations = [target / (f"{extract_game_crc(str(f))}.pnach" if extract_game_crc(str(f)) else f.name) for f in files]
        else:
            files = (f for f in src.rglob("*") if f.is_file()) if src.is_dir() else [src]
            destinations = [target / (f.relative_to(src) if src.is_dir() else f.name) for f in files]
        for name in mod.files:
            relative = Path(name.replace("\\", "/"))
            if relative.is_absolute() or PureWindowsPath(name).drive or ".." in relative.parts or relative == Path("."):
                return f"Cannot disable '{mod.name}': unsafe inventory path {name}"
            if mod.mod_type in (ModType.PNACH, ModType.CHEAT) and relative.suffix.lower() == ".pnach":
                from src.core.pnach import extract_game_crc
                crc = extract_game_crc(str(relative))
                destinations.append(target / (f"{crc}.pnach" if crc else relative.name))
            elif mod.mod_type == ModType.TEXTURE_PACK:
                destinations.append(target / relative)
        for dest in destinations:
            if not dest.resolve().is_relative_to(root):
                return f"Cannot disable '{mod.name}': destination outside target: {dest}"
            if (dest.exists() or dest.is_symlink()) and self._owner(dest)[0] is None:
                return f"Cannot disable '{mod.name}': destination is unowned or modified: {dest}"
        return ""

    # ------------------------------------------------------------------
    # Install / Remove
    # ------------------------------------------------------------------

    def install_from_folder(
        self,
        source_path: str,
        mod_type: ModType,
        dest_base: str,
        name: str = "",
        author: str = "",
        version: str = "",
        description: str = "",
        game_id: str = "",
        source_url: str = "",
    ) -> ModInfo:
        """Prepare files in managed storage, then persist their library record."""
        mod = self.prepare_install(
            source_path, mod_type, dest_base, name, author, version,
            description, game_id, source_url,
        )
        self.db.add(mod)
        return mod

    @classmethod
    def prepare_install(
        cls,
        source_path: str,
        mod_type: ModType,
        dest_base: str,
        name: str = "",
        author: str = "",
        version: str = "",
        description: str = "",
        game_id: str = "",
        source_url: str = "",
    ) -> ModInfo:
        """
        Prepare a mod in a fresh managed folder without accessing a database.

        Archive contents are extracted automatically. Failed preparation removes
        the new folder. Successful files remain available if later registration
        fails, so callers can retry persistence without copying/downloading again.
        """
        source = _canonical_import_root(Path(source_path))
        if not source.exists():
            raise FileNotFoundError(f"Source path not found: {source_path}")

        source_entries = _scan_import_tree(source)
        source_info = source.lstat()
        source_is_dir = stat.S_ISDIR(source_info.st_mode)
        mod_id = str(uuid.uuid4())
        dest_dir = _canonical_import_root(Path(dest_base) / mod_id)
        if source_is_dir:
            source_real = source.resolve(strict=True)
            dest_real = dest_dir.resolve(strict=False)
            if (
                dest_real.is_relative_to(source_real)
                or source_real.is_relative_to(dest_real)
            ):
                raise ValueError("Mod storage overlaps the source folder; refusing recursive self-copy.")
        dest_dir.mkdir(parents=True, exist_ok=False)

        try:
            if source_is_dir:
                _copy_import_tree(source, dest_dir, source_entries, source_info)
                _validate_import_tree(dest_dir)
            elif is_archive(str(source)):
                extract_archive(str(source), str(dest_dir))
            else:
                _copy_import_file(source, dest_dir / source.name, source_entries[0][2])

            # Many packs use "replacement(s)" rather than the PS2 disc serial.
            if mod_type == ModType.TEXTURE_PACK and game_id:
                normalized = cls._normalize_texture_structure(dest_dir, game_id)
                if normalized is False:
                    raise OSError("Could not inspect texture pack structure; import was not completed.")

            files = cls._list_files(dest_dir)
            final_entries = _scan_import_tree(dest_dir)
            size = sum(
                info.st_size for _, kind, info in final_entries if kind == "file"
            )

            thumbnail_path = (cls._fetch_thumbnail(game_id) or "") if game_id else ""

            return ModInfo(
                id=mod_id,
                name=name or source.name,
                mod_type=mod_type,
                path=str(dest_dir),
                enabled=True,
                author=author,
                version=version or "1.0.0",
                description=description,
                game_id=game_id,
                source_url=source_url,
                thumbnail_path=thumbnail_path,
                files=files,
                size_bytes=size,
            )
        except _TextureNormalizationUncertainError:
            logger.error(
                "Texture import staging folder retained after uncertain normalization failure: %s",
                dest_dir,
            )
            raise
        except BaseException:
            shutil.rmtree(str(dest_dir), ignore_errors=True)
            raise

    @_deployment_operation
    def remove_mod(self, mod_id: str, delete_files: bool = True, config=None, *, confirm_existing: bool = False):
        """Remove a mod, cleaning its deployment before deleting its source.

        When a deployment configuration is supplied, non-save mods are
        undeployed and the remaining enabled mods are reconciled first. If
        cleanup or redeployment reports warnings, keep the mod and its source
        available so the user can resolve the problem and retry.
        """
        mod = self.db.get(mod_id)
        if mod is None:
            return

        if self._existing(mod, config):
            source = Path(mod.path)
            if not mod.discovered and mod.author != "Existing Installation":
                raise RuntimeError(
                    "The mod source overlaps a configured PCSX2 folder. No files were removed; "
                    "move the source to a separate mod-storage folder first."
                )
            if config is None or not mod.discovered or not confirm_existing or source.is_symlink():
                raise RuntimeError("Existing installation content is protected; confirmation and configuration are required.")
            resolved = source.resolve()
            from src.core.pcsx2_layout import get_deploy_path
            configured = get_deploy_path(config, mod.mod_type)
            root = Path(configured).resolve() if configured else None
            if not root or not resolved.is_relative_to(root) or resolved == root:
                raise RuntimeError("Detected content is outside its configured PCSX2 folder.")
            if not source.absolute().is_relative_to(root):
                raise RuntimeError("Detected path no longer matches its configured PCSX2 folder.")
            for parent in (source, *source.parents):
                if parent == root:
                    break
                if parent.is_symlink():
                    raise RuntimeError("Detected path contains a symlink; nothing was removed.")
            is_folder = source.is_dir()
            if is_folder:
                if (mod.mod_type != ModType.TEXTURE_PACK or source.name != "replacements"
                        or source.parent.parent.resolve() != root):
                    raise RuntimeError("Only a detected replacements folder can be removed.")
                for walk_root, dirs, files in os.walk(source, followlinks=False):
                    if any((Path(walk_root) / name).is_symlink() for name in dirs + files):
                        raise RuntimeError("Detected folder contains symlinks; nothing was removed.")
            elif not source.is_file():
                raise RuntimeError("Detected file no longer exists.")
            for other in self.db.all():
                if other.id == mod.id:
                    continue
                other_path = Path(other.path).resolve()
                if resolved == other_path or resolved.is_relative_to(other_path) or other_path.is_relative_to(resolved):
                    raise RuntimeError("Another mod source overlaps this file; nothing was removed.")
                if any(
                    Path(key).resolve() == resolved
                    or (is_folder and Path(key).resolve().is_relative_to(resolved))
                    for key in other.deployed_files
                ):
                    raise RuntimeError("Managed deployments overlap this folder; nothing was removed.")
            self.db.remove(mod_id)
            try:
                if delete_files:
                    if is_folder:
                        _transactional_remove_tree(source)
                    else:
                        _transactional_unlink(source)
            except Exception as exc:
                try:
                    self.db.add(mod)
                except Exception as restore_exc:
                    raise RuntimeError(
                        f"Could not remove detected content: {exc}. Could not restore its "
                        f"library entry: {restore_exc}. Check {source}; files may be partially removed."
                    ) from restore_exc
                if is_folder:
                    raise RuntimeError(
                        f"Could not finish removing detected folder {source}: {exc}. "
                        "The library entry was restored, but some files may already have been removed."
                    ) from exc
                raise
            return

        if delete_files:
            source = Path(mod.path).resolve()
            for other in self.db.all():
                if other.id == mod.id:
                    continue
                other_path = Path(other.path).resolve()
                if source == other_path or source.is_relative_to(other_path) or other_path.is_relative_to(source):
                    raise RuntimeError("Mod sources overlap; no files were removed.")

        if config is not None:
            from src.core.pcsx2_layout import get_deploy_path
            source = Path(mod.path).resolve()
            for kind in (ModType.TEXTURE_PACK, ModType.PNACH, ModType.CHEAT,
                         ModType.COVER_ART, ModType.SAVE_FILE):
                configured_path = get_deploy_path(config, kind)
                if not configured_path:
                    continue
                target = Path(configured_path).resolve()
                if source == target or source.is_relative_to(target) or target.is_relative_to(source):
                    raise RuntimeError(
                        "The mod source overlaps a configured PCSX2 folder. No files were removed; "
                        "move the source to a separate mod-storage folder first."
                    )

        if config is not None and mod.mod_type != ModType.SAVE_FILE:
            warning = self._disable_warning(mod, config)
            if warning:
                raise RuntimeError(warning)
            target_path = get_deploy_path(config, mod.mod_type)
            if not target_path:
                raise RuntimeError(
                    f"No target path configured for {mod.mod_type.value}. "
                    "Configure its PCSX2 folder before removing this mod."
                )
            previous_enabled = mod.enabled
            if previous_enabled:
                mod.enabled = False
                mod.pending_disable = True
                try:
                    self.db.update(mod)
                except Exception:
                    mod.enabled = previous_enabled
                    mod.pending_disable = False
                    raise
            try:
                _count, warnings = self._reconcile_deployment([mod], config)
            except Exception:
                mod.enabled = previous_enabled
                mod.pending_disable = False
                raise
            if warnings:
                mod.enabled = previous_enabled
                mod.pending_disable = False
                self.db.update(mod)
                raise RuntimeError("\n".join(warnings))

        self.db.remove(mod_id)
        try:
            if delete_files:
                p = Path(mod.path)
                if p.is_dir():
                    _transactional_remove_tree(p)
                elif p.is_file():
                    _transactional_unlink(p)
        except Exception as exc:
            try:
                mod.enabled = previous_enabled if config is not None and mod.mod_type != ModType.SAVE_FILE else mod.enabled
                mod.pending_disable = False
                self.db.add(mod)
            except Exception as restore_exc:
                raise RuntimeError(
                    f"Could not remove mod files: {exc}. Could not restore the library entry: "
                    f"{restore_exc}. Check the mod storage at {mod.path}."
                ) from restore_exc
            raise

    # ------------------------------------------------------------------
    # Enable / Disable  (always triggers deploy / undeploy immediately)
    # ------------------------------------------------------------------

    def set_enabled(
        self,
        mod_id: str,
        enabled: bool,
        config=None,
    ) -> Tuple[int, List[str]]:
        """
        Toggle a mod on or off and immediately deploy/undeploy it.

        When *enabled* is ``True`` the mod's type is re-deployed to the
        appropriate PCSX2 folder (all currently-enabled mods of that type are
        written, which correctly handles priority ordering and PNACH merging).

        When *enabled* is ``False`` the mod is removed from the PCSX2 target
        folder and the remaining enabled mods are re-deployed so nothing is lost.

        Disabling deployed content requires a configuration so its live
        destination can be checked. Save-file flags are database-only.

        Returns ``(deployed_count, warnings)`` — same as :meth:`deploy`.
        """
        if self.db.get(mod_id) is None:
            return 0, []
        return self.set_enabled_many({mod_id: enabled}, config)

    @_deployment_operation
    def set_enabled_many(
        self, states: Dict[str, bool], config=None,
    ) -> Tuple[int, List[str]]:
        """Reconcile requested states, deploying each affected type only once.

        Unchanged flags are also reconciled so retrying after a deployment
        failure does not mistake persisted flags for successfully copied files.
        Save-file flags are updated without touching live memory cards.
        """
        requested = [mod for mod in self.db.all() if mod.id in states]
        blocked = {mod.id: self._disable_warning(mod, config) for mod in requested if not states[mod.id]}
        warnings = [warning for warning in blocked.values() if warning]
        existing = [mod for mod in requested if self._existing(mod, config)]
        existing_ids = {mod.id for mod in existing}
        mods = [mod for mod in requested if mod.id not in existing_ids and not blocked.get(mod.id)]
        previous = {mod.id: mod.enabled for mod in mods + existing}
        for mod in existing:
            mod.enabled = True
        for mod in mods:
            mod.enabled = states[mod.id]
            mod.pending_disable = bool(config is not None and not mod.enabled and previous[mod.id])
        try:
            self.db.save()
        except Exception:
            for mod in mods + existing:
                mod.enabled = previous[mod.id]
                mod.pending_disable = False
            raise
        try:
            count, notices = self._reconcile_deployment(mods, config)
        except Exception:
            for mod in mods:
                if not states[mod.id] and previous[mod.id]:
                    mod.enabled = True
                mod.pending_disable = False
            self.db.save()
            raise
        pending = [mod for mod in mods if mod.pending_disable]
        if pending:
            for mod in pending:
                mod.pending_disable = False
            try:
                self.db.save()
            except Exception:
                for mod in pending:
                    mod.enabled = True
                raise
        return count, list(dict.fromkeys(warnings + notices))

    @_deployment_operation
    def deploy_mod(self, mod_id: str, config) -> Tuple[int, List[str]]:
        """Reconcile only outputs affected by a single installed mod."""
        mod = self.db.get(mod_id)
        if mod is None:
            return 0, [f"Mod not found: {mod_id}"]
        return self._reconcile_deployment([mod], config)

    @_deployment_operation
    def _reconcile_deployment(
        self, mods: List[ModInfo], config=None, *, only_texture_paths=None,
    ) -> Tuple[int, List[str]]:
        if config is None:
            return 0, []
        from src.core.pcsx2_layout import get_deploy_path
        from src.core.pnach import extract_game_crc
        from src.core.game_registry import detect_game_serial, detect_serial_from_path, normalise_serial

        live_roots = self._configured_live_roots(config)
        warnings = []
        if (only_texture_paths is None
                and any(mod.mod_type == ModType.TEXTURE_PACK for mod in mods)
                and Path(_cfg.PROFILES_FILE).exists()):
            plan = self.refresh_dynamic_texture_rules(config)
            if plan is not None and (plan["needs_apply"] or plan["needs_review"]):
                warnings.append("Dynamic texture rules need review; preview and confirm before applying changes.")
        safe_mods = []
        for mod in mods:
            if self._existing(mod, roots=live_roots):
                if only_texture_paths is not None and mod.mod_type == ModType.TEXTURE_PACK:
                    warnings.append(
                        f"Texture provider '{mod.name}' is existing PCSX2 content and cannot be managed."
                    )
                continue
            source = Path(mod.path).resolve()
            if any(root.is_relative_to(source) for root in live_roots):
                warnings.append(f"Source for '{mod.name}' overlaps a configured PCSX2 folder.")
            else:
                safe_mods.append(mod)
        mods = safe_mods
        if not mods:
            return 0, warnings
        affected = set()
        texture_paths = set()
        desired = {}
        roots = {Path(mod.path).resolve() for mod in mods}
        requested_ids = {mod.id for mod in mods}
        for owner in self.db.all():
            for path, record in owner.deployed_files.items():
                if not isinstance(record, dict):
                    continue
                recorded = record.get("sources", [])
                if isinstance(recorded, dict):
                    source_paths = recorded
                elif isinstance(recorded, list):
                    source_paths = [entry[0] for entry in recorded
                                    if isinstance(entry, list) and entry and isinstance(entry[0], str)]
                else:
                    source_paths = []
                if owner.id in requested_ids or any(
                    Path(source) in roots or any(parent in roots for parent in Path(source).parents)
                    for source in source_paths
                ):
                    affected.add(path)
                    if owner.mod_type == ModType.TEXTURE_PACK:
                        target = get_deploy_path(config, owner.mod_type)
                        if target:
                            source_root = Path(owner.path).resolve()
                            for recorded_source in source_paths:
                                source_path = Path(recorded_source)
                                if source_path.is_relative_to(source_root):
                                    texture_paths.add(str(
                                        (Path(target) / source_path.relative_to(source_root)).absolute()
                                    ))
                            if not source_paths:
                                texture_paths.add(path)
        for mod in mods:
            configured = get_deploy_path(config, mod.mod_type)
            if not configured:
                continue
            target, source = Path(configured), Path(mod.path)
            desired[mod.id] = set()
            if only_texture_paths is not None and mod.mod_type == ModType.TEXTURE_PACK:
                continue
            if mod.mod_type == ModType.COVER_ART:
                serial = normalise_serial(mod.game_id) if mod.game_id else ""
                serial = serial or detect_game_serial(str(source)) or detect_serial_from_path(str(source))
                desired[mod.id].add(str((target / (f"{serial}.png" if serial else source.name)).resolve()))
            elif mod.mod_type in (ModType.PNACH, ModType.CHEAT):
                files = source.rglob("*.pnach") if source.is_dir() else [source]
                for file in files:
                    crc = extract_game_crc(str(file))
                    desired[mod.id].add(str((target / (f"{crc}.pnach" if crc else file.name)).resolve()))
            else:
                files = (f for f in source.rglob("*") if f.is_file()) if source.is_dir() else [source]
                for file in files:
                    dest = target / (file.relative_to(source) if source.is_dir() else file.name)
                    desired[mod.id].add(str(dest.resolve()))
                    if mod.mod_type == ModType.TEXTURE_PACK:
                        texture_paths.add(str(dest.absolute()))
            affected.update(desired[mod.id])
        if only_texture_paths is not None:
            target = get_deploy_path(config, ModType.TEXTURE_PACK)
            if not target:
                return 0, ["No target path configured for texture packs."]
            requested_paths = {
                str((Path(target) / _normalise_texture_key(key)).resolve())
                for key in only_texture_paths
            }
            affected = requested_paths
            texture_paths = {
                str((Path(target) / _normalise_texture_key(key)).absolute())
                for key in only_texture_paths
            }
        previous = self._affected_paths
        previous_roots = self._live_roots
        previous_texture_paths = self._affected_texture_paths
        self._affected_paths = affected
        self._affected_texture_paths = texture_paths
        self._live_roots = live_roots
        try:
            count, notices = self._reconcile_deployment_impl(mods, config)
            warnings.extend(notices)
            if only_texture_paths is None:
                for mod in mods:
                    if mod.enabled and mod.id in desired:
                        for path in mod.deployed_files:
                            if path not in desired[mod.id] and Path(path).exists():
                                warnings.append(f"Previous deployment left in place for review: {path}")
            return count, list(dict.fromkeys(warnings))
        finally:
            self._affected_paths = previous
            self._live_roots = previous_roots
            self._affected_texture_paths = previous_texture_paths

    def _reconcile_deployment_impl(self, mods: List[ModInfo], config=None) -> Tuple[int, List[str]]:
        if config is None:
            return 0, []

        from src.core.pcsx2_layout import get_deploy_path
        deployed = 0
        warnings: List[str] = []
        targets = {}
        for mod_type in dict.fromkeys(mod.mod_type for mod in mods):
            if mod_type == ModType.SAVE_FILE:
                continue
            target_path = get_deploy_path(config, mod_type)
            if not target_path:
                warnings.append(
                    f"No target path configured for {mod_type.value}. "
                    "Check Settings → PCSX2 Paths."
                )
                continue
            targets[mod_type] = target_path
        # Finish cleanup before deploying: different types can share a target.
        for mod in mods:
            if mod.mod_type in targets and not mod.enabled:
                try:
                    _count, notices = self.undeploy_mod(mod.id, config, redeploy=False)
                except Exception:
                    mod.enabled = True
                    self.db.update(mod)
                    raise
                warnings.extend(notices)
                if notices:
                    mod.enabled = True
                    self.db.update(mod)
        if warnings:
            return 0, warnings
        code_targets = set()
        for mod_type, target_path in targets.items():
            if mod_type in (ModType.PNACH, ModType.CHEAT):
                target = Path(target_path).resolve()
                if target in code_targets:
                    continue
                code_targets.add(target)
                shared_types = {
                    kind for kind in (ModType.PNACH, ModType.CHEAT)
                    if get_deploy_path(config, kind)
                    and Path(get_deploy_path(config, kind)).resolve() == target
                }
                code_mods = sorted(
                    [mod for mod in self.db.all() if mod.enabled and mod.mod_type in shared_types],
                    key=lambda mod: mod.priority, reverse=True,
                )
                target.mkdir(parents=True, exist_ok=True)
                notices = []
                count, notices = self._deploy_pnach(code_mods, target, notices)
            else:
                count, notices = self.deploy(mod_type, target_path)
            deployed += count
            warnings.extend(notices)
        return deployed, warnings

    @_deployment_operation
    def undeploy_mod(self, mod_id: str, config, *, redeploy: bool = True) -> Tuple[int, List[str]]:
        """
        Remove a single mod's deployed files from the PCSX2 target folder then
        re-deploy all remaining *enabled* mods so nothing is accidentally lost.

        Returns ``(deployed_count, warnings)`` from the re-deploy step.
        Batch updates can defer that step with ``redeploy=False``.
        """
        mod = self.db.get(mod_id)
        if not mod:
            return 0, []
        if self._existing(mod, config):
            return 0, [f"Existing content '{mod.name}' is protected."]
        if redeploy:
            if mod.enabled:
                return 0, [f"Disable '{mod.name}' before undeploying it."]
            return self._reconcile_deployment([mod], config)

        return self._undeploy_owned(mod, config)

    def _undeploy_owned(self, mod: ModInfo, config):
        self._begin_deployment()
        try:
            return self._undeploy_owned_impl(mod, config)
        finally:
            self._end_deployment()

    def _undeploy_owned_impl(self, mod: ModInfo, config):
        warnings = []
        from src.core.pcsx2_layout import get_deploy_path
        configured = get_deploy_path(config, mod.mod_type)
        if not configured:
            return 0, [f"No target path configured for {mod.mod_type.value}."]
        root = Path(configured).resolve()
        source_roots = {Path(other.path).resolve() for other in self.db.all()}
        for key in list(mod.deployed_files):
            dest = Path(key)
            try:
                resolved = dest.resolve()
                if not dest.is_absolute() or dest.is_symlink() or not resolved.is_relative_to(root) or resolved == root:
                    warnings.append(f"Skipped deployed-file cleanup outside target: {dest}")
                    continue
            except (OSError, RuntimeError):
                warnings.append(f"Skipped unsafe deployed-file cleanup: {dest}")
                continue
            owner, _ = self._owner(dest)
            if not dest.exists():
                mod.deployed_files.pop(key, None)
                continue
            if owner is not mod:
                warnings.append(f"Skipped unowned or modified destination: {dest}")
                continue
            if resolved in source_roots or any(parent in source_roots for parent in resolved.parents):
                warnings.append(f"Skipped destination overlapping a mod source: {dest}")
                continue
            try:
                from src.core.deployment_transaction import active_transaction, _sync_directory
                transaction = active_transaction()
                if transaction is not None:
                    transaction.before_delete(dest)
                dest.unlink()
                _sync_directory(dest.parent)
                if transaction is not None:
                    transaction.after_delete(dest)
                mod.deployed_files.pop(key, None)
            except OSError as exc:
                message = f"Could not remove deployed file {dest}: {exc}"
                logger.warning(message)
                warnings.append(message)
        self.db.save()
        return 0, warnings

    @_deployment_operation
    def set_priority(self, mod_id: str, priority: int, config=None) -> Tuple[int, List[str]]:
        """Persist priority with rollback, then reconcile files when configured.

        Reapplying the same priority retries deployment after a partial failure.
        """
        mod = self.db.get(mod_id)
        if not mod:
            return 0, [f"Mod not found: {mod_id}"]
        previous = mod.priority
        try:
            mod.priority = priority
            self.db.update(mod)
        except Exception:
            mod.priority = previous
            raise
        return self._reconcile_deployment([mod], config)

    @_deployment_operation
    def set_priorities_many(
        self, priorities: Dict[str, int], config=None,
    ) -> Tuple[int, List[str]]:
        """Persist a group of priorities and reconcile affected deployment types once."""
        if not isinstance(priorities, dict) or any(
            not isinstance(mod_id, str) or not mod_id
            or type(priority) is not int
            for mod_id, priority in priorities.items()
        ):
            raise ValueError("Priorities must map non-empty mod IDs to integer priorities")

        mods_by_id = {mod.id: mod for mod in self.db.all()}
        selected = [
            (mods_by_id[mod_id], priority)
            for mod_id, priority in priorities.items()
            if mod_id in mods_by_id
        ]
        warnings = [
            f"Mod not found while applying profile priority: {mod_id}"
            for mod_id in priorities if mod_id not in mods_by_id
        ]
        if not selected:
            return 0, warnings

        changed = [(mod, priority) for mod, priority in selected if mod.priority != priority]
        if changed:
            previous = {mod.id: mod.priority for mod, _priority in changed}
            for mod, priority in changed:
                mod.priority = priority
            try:
                self.db.save()
            except Exception:
                for mod, _priority in changed:
                    mod.priority = previous[mod.id]
                raise

        count, notices = self._reconcile_deployment(
            [mod for mod, _priority in selected], config,
        )
        return count, list(dict.fromkeys(warnings + notices))

    # ------------------------------------------------------------------
    # Metadata update
    # ------------------------------------------------------------------

    def update_metadata(
        self,
        mod_id: str,
        name: Optional[str] = None,
        author: Optional[str] = None,
        description: Optional[str] = None,
        game_id: Optional[str] = None,
        version: Optional[str] = None,
        source_url: Optional[str] = None,
        tags: Optional[List[str]] = None,
        category: Optional[str] = None,
        favorite: Optional[bool] = None,
        *,
        thumbnail_path: Optional[str] = None,
        fetch_thumbnail: bool = True,
    ):
        """Update editable metadata fields on an existing mod."""
        mod = self.db.get(mod_id)
        if not mod:
            return
        original = deepcopy(vars(mod))
        try:
            if name:
                mod.name = name
            for field, value in (
                ("author", author), ("description", description), ("version", version),
                ("source_url", source_url), ("tags", tags), ("thumbnail_path", thumbnail_path),
                ("category", category), ("favorite", favorite),
            ):
                if value is not None:
                    setattr(mod, field, value)

            # UI editors fetch explicitly in the background instead of on Save.
            if game_id is not None:
                changed = game_id != mod.game_id
                mod.game_id = game_id
                if changed and game_id and not mod.thumbnail_path and fetch_thumbnail:
                    mod.thumbnail_path = self._fetch_thumbnail(game_id) or ""
            self.db.update(mod)
        except Exception:
            vars(mod).update(original)
            raise

    # ------------------------------------------------------------------
    # Thumbnail helpers
    # ------------------------------------------------------------------

    @staticmethod
    def _fetch_thumbnail(game_id: str, region: str = "EN") -> Optional[str]:
        """
        Try to download a cover art thumbnail from GameTDB.
        Returns local file path on success, None on failure.
        Runs synchronously; callers that want non-blocking behaviour should
        call this in a background thread.
        """
        try:
            from src.core.downloader import fetch_cover_art
            thumb_dir = str(_cfg.THUMBNAILS_DIR)
            return fetch_cover_art(game_id, thumb_dir, region)
        except Exception as exc:
            logger.warning("Thumbnail fetch failed for %s: %s", game_id, exc)
            return None

    @staticmethod
    def _normalize_texture_structure(dest_dir: Path, game_id: str) -> None:
        """Safely normalize an imported texture pack to PCSX2's layout.

        Changed files are staged and copied into their final locations before
        their originals are removed, so normalization preflights roughly twice
        the moving file bytes as free space.
        """
        from src.core.game_registry import normalise_serial
        from src.core.game_registry import is_valid_serial

        raw_game_id = str(game_id).strip() if game_id else ""
        if not raw_game_id:
            return
        valid_assignment = bool(
            _STANDARD_GAME_ID_RE.fullmatch(raw_game_id)
            and is_valid_serial(raw_game_id)
        )
        if not valid_assignment and _EMBEDDED_STANDARD_GAME_ID_RE.search(raw_game_id):
            raise ValueError(
                f"Invalid game serial: game ID must be exactly one valid PS2 serial: "
                f"{game_id!r}"
            )
        serial = normalise_serial(raw_game_id) if valid_assignment else ""
        if serial and not _PS2_SERIAL_RE.fullmatch(serial):
            raise ValueError(f"Invalid PS2 game serial: {game_id!r}")

        dest_dir = _canonical_import_root(Path(dest_dir))
        root_info = dest_dir.lstat()
        entries = _scan_import_tree(dest_dir)
        files = {path: info for path, kind, info in entries if kind == "file"}
        directories = {path: info for path, kind, info in entries if kind == "directory"}

        serial_dirs = [
            relative for relative in directories
            if _SERIAL_LAYOUT_NAME_RE.fullmatch(relative.name)
        ]
        replacement_dirs = [
            relative for relative in directories
            if relative.name.casefold() in ("replacement", "replacements")
        ]
        if serial_dirs:
            serial_keys = [relative.name.casefold() for relative in serial_dirs]
            if len(set(serial_keys)) != len(serial_keys):
                raise ValueError("Texture pack has duplicate explicit serial folders")
            if raw_game_id.casefold() not in serial_keys and (
                not serial or serial.casefold() not in serial_keys
            ):
                raise ValueError(
                    f"Texture pack serial folders do not include selected game serial {game_id}"
                )
        if not valid_assignment and not serial_dirs:
            raise ValueError(f"Invalid game serial: {game_id!r}")

        serial_replacement_roots = {}
        if serial_dirs:
            for serial_dir in serial_dirs:
                if any(
                    other != serial_dir and other in serial_dir.parents
                    for other in serial_dirs
                ):
                    raise ValueError(
                        f"Nested serial folders make the texture layout ambiguous: {serial_dir}"
                    )
                child_replacements = [
                    relative for relative in replacement_dirs
                    if relative.parent == serial_dir
                ]
                if serial_dir.parent == Path(".") and not child_replacements:
                    continue
                if len(child_replacements) != 1:
                    raise ValueError(
                        f"Wrapped serial folder {serial_dir} must contain exactly one "
                        "'replacement' or 'replacements' directory; unwrap it manually."
                    )
                layout_serial = serial_dir.name.upper()
                if (
                    _STANDARD_GAME_ID_RE.fullmatch(layout_serial)
                    and is_valid_serial(layout_serial)
                ):
                    layout_serial = normalise_serial(layout_serial)
                if (
                    serial_dir.parent == Path(".")
                    and child_replacements[0].name == "replacements"
                ):
                    continue
                serial_replacement_roots[child_replacements[0]] = (
                    Path(layout_serial) / "replacements"
                )
            unrelated_replacements = [
                relative for relative in replacement_dirs
                if not any(
                    serial_dir == relative or serial_dir in relative.parents
                    for serial_dir in serial_dirs
                )
            ]
            if unrelated_replacements:
                raise ValueError(
                    "Texture pack mixes wrapped serial folders with a separate "
                    "replacement directory; normalize it manually."
                )
            replacement_dir = None
        else:
            if len(replacement_dirs) > 1:
                raise ValueError("Texture pack has multiple replacement folders; refusing to choose one.")
            replacement_dir = replacement_dirs[0] if replacement_dirs else None
        target_root = Path(serial) / "replacements"

        documentation_dirs = {
            "doc", "docs", "documentation", "license", "licenses", "metadata",
        }
        documentation_stems = (
            "readme", "license", "copying", "changelog", "authors",
            "contributors", "notice", "credits", "preview", "cover", "screenshot",
        )
        documentation_suffixes = {
            ".txt", ".md", ".rst", ".pdf", ".rtf", ".doc", ".docx",
            ".html", ".htm", ".url", ".ini", ".cfg", ".json",
        }

        def is_documentation(relative: Path) -> bool:
            if any(part.casefold() in documentation_dirs for part in relative.parts):
                return True
            name = relative.name.casefold()
            stem = Path(name).stem
            return (
                any(stem == known or stem.startswith(known + "-") for known in documentation_stems)
                or Path(name).suffix in documentation_suffixes
            )

        def map_relative(relative: Path) -> Path:
            serial_replacement = next(
                (
                    (root, target)
                    for root, target in serial_replacement_roots.items()
                    if relative == root or root in relative.parents
                ),
                None,
            )
            if serial_replacement is not None:
                replacement_root, mapped_root = serial_replacement
                suffix = relative.relative_to(replacement_root)
                return mapped_root / suffix if suffix.parts else mapped_root
            if serial_dirs:
                for serial_dir in serial_dirs:
                    if serial_dir.parent != Path(".") and (
                        relative == serial_dir or serial_dir in relative.parents
                    ):
                        suffix = relative.relative_to(serial_dir)
                        return Path(serial_dir.name) / suffix
                return relative
            if replacement_dir is not None:
                if relative == replacement_dir or replacement_dir in relative.parents:
                    suffix = relative.relative_to(replacement_dir)
                    return target_root / suffix if suffix.parts else target_root
            if is_documentation(relative):
                return relative
            return target_root / relative

        mapping = {
            relative: map_relative(relative)
            for relative in files
        }
        preserved_directory_parents = {
            parent
            for relative, mapped in mapping.items()
            if relative == mapped
            for parent in relative.parents
            if parent != Path(".")
        }
        mapping.update({
            relative: (
                relative if relative in preserved_directory_parents
                else map_relative(relative)
            )
            for relative in directories
        })

        # Validate every output path and collision before creating any directories.
        source_paths = {}
        destination_paths = {}

        def key_for(path: Path):
            return tuple(part.casefold().rstrip(" .") for part in path.parts)

        for relative, kind, _ in entries:
            source_paths[key_for(relative)] = (relative, kind)
        planned_directories = {
            mapped for relative, mapped in mapping.items()
            if relative in directories
        }
        for mapped in mapping.values():
            parent = mapped.parent
            while parent != Path("."):
                planned_directories.add(parent)
                parent = parent.parent
        for relative, mapped in mapping.items():
            _validate_import_name(mapped.parts[0])
            mapped_key = key_for(mapped)
            kind = "directory" if relative in directories else "file"
            prior = destination_paths.get(mapped_key)
            if prior is not None and prior != (relative, kind):
                raise ValueError(f"Duplicate normalized texture destination: {mapped}")
            destination_paths[mapped_key] = (relative, kind)
            existing = source_paths.get(mapped_key)
            if existing is not None and existing != (relative, kind):
                raise FileExistsError(f"Texture destination already exists: {mapped}")
        mapped_directory_sources = {
            key_for(mapped): relative
            for relative, mapped in mapping.items() if relative in directories
        }
        for directory in planned_directories:
            directory_key = key_for(directory)
            existing = source_paths.get(directory_key)
            if existing is not None and (
                existing[1] != "directory"
                or mapped_directory_sources.get(directory_key) != existing[0]
            ):
                raise FileExistsError(f"Texture destination already exists: {directory}")
            prior = destination_paths.get(directory_key)
            if prior is not None and prior[1] != "directory":
                raise FileExistsError(f"Texture destination conflicts with a file: {directory}")
            destination_paths[directory_key] = (
                mapped_directory_sources.get(directory_key, directory), "directory",
            )

        if all(relative == mapped for relative, mapped in mapping.items()):
            return

        moving_bytes = sum(
            files[relative].st_size
            for relative, mapped in mapping.items()
            if relative in files and relative != mapped
        )
        required_bytes = 2 * moving_bytes
        available_bytes = shutil.disk_usage(dest_dir).free
        if available_bytes < required_bytes:
            raise OSError(
                "Insufficient free space to safely normalize texture files: "
                f"approximately {required_bytes} bytes required for staging and publication, "
                f"{available_bytes} bytes available."
            )

        created_directories = []
        created_files = []
        published_directories = dict(directories)
        removed_sources = []
        keep_staging = False
        staging = Path(tempfile.mkdtemp(prefix=".texture-normalize-", dir=dest_dir))
        try:
            for relative, mapped in mapping.items():
                if relative not in files or relative == mapped:
                    continue
                stage_file = staging / mapped
                stage_file.parent.mkdir(parents=True, exist_ok=True)
                source_path = _assert_source_entry(
                    dest_dir, relative, files[relative], directories, root_info,
                )
                _copy_import_file(source_path, stage_file, files[relative])

            for directory in sorted(planned_directories, key=lambda item: (len(item.parts), item.parts)):
                final = dest_dir / directory
                if final.exists():
                    if not final.is_dir() or final.is_symlink():
                        raise FileExistsError(f"Texture destination is not a directory: {final}")
                    continue
                final.mkdir(parents=True, exist_ok=False)
                created_directories.append(final)
                published_directories[directory] = final.lstat()

            for relative, mapped in mapping.items():
                if relative not in files or relative == mapped:
                    continue
                staged_file = staging / mapped
                final = dest_dir / mapped
                _copy_import_file(staged_file, final, staged_file.lstat())
                try:
                    os.utime(
                        final,
                        ns=(files[relative].st_atime_ns, files[relative].st_mtime_ns),
                        follow_symlinks=False,
                    )
                except (OSError, AttributeError, NotImplementedError):
                    pass
                created_files.append((final, mapped, final.lstat()))

            for relative, mapped in mapping.items():
                if relative in files and relative != mapped:
                    source_path = _assert_source_entry(
                        dest_dir, relative, files[relative], directories, root_info,
                    )
                    source_path.unlink()
                    removed_sources.append((relative, mapped))

            # Only remove directories that are verified empty; never recursively
            # delete wrappers, because they may hold readmes, licenses, or sidecars.
            for relative in sorted(directories, key=lambda item: len(item.parts), reverse=True):
                directory = dest_dir / relative
                try:
                    info = directory.lstat()
                except FileNotFoundError:
                    continue
                if _is_reparse_point(directory, info) or not stat.S_ISDIR(info.st_mode):
                    raise ValueError(f"Texture source directory changed during normalization: {relative}")
                with os.scandir(directory) as children:
                    empty = next(children, None) is None
                if empty:
                    directory.rmdir()
        except BaseException as exc:
            rollback_errors = []
            for relative, mapped in reversed(removed_sources):
                try:
                    original = dest_dir / relative
                    if original.exists() or original.is_symlink():
                        raise FileExistsError(f"Original path reappeared: {original}")
                    backup = staging / mapped
                    _copy_import_file(backup, original, backup.lstat())
                except BaseException as rollback_exc:
                    rollback_errors.append(f"{relative}: {rollback_exc}")
            if not rollback_errors:
                for created, mapped, expected in reversed(created_files):
                    try:
                        _assert_source_entry(
                            dest_dir, mapped, expected, published_directories, root_info,
                        )
                        # Metadata alone cannot prove unchanged bytes on all platforms.
                        flags = (
                            os.O_RDONLY | getattr(os, "O_BINARY", 0)
                            | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
                        )
                        with os.fdopen(os.open(created, flags), "rb") as current, (staging / mapped).open("rb") as saved:
                            opened = os.fstat(current.fileno())
                            if (
                                not stat.S_ISREG(opened.st_mode)
                                or (opened.st_dev, opened.st_ino) != (expected.st_dev, expected.st_ino)
                            ):
                                raise ValueError(f"Published texture was replaced during rollback: {mapped}")
                            while True:
                                current_chunk = current.read(1024 * 1024)
                                saved_chunk = saved.read(1024 * 1024)
                                if current_chunk != saved_chunk:
                                    raise ValueError(f"Published texture changed during normalization: {mapped}")
                                if not current_chunk:
                                    break
                        _assert_source_entry(
                            dest_dir, mapped, expected, published_directories, root_info,
                        )
                        created.unlink()
                    except (OSError, ValueError) as rollback_exc:
                        rollback_errors.append(f"{created}: {rollback_exc}")
                for created in sorted(created_directories, key=lambda item: len(item.parts), reverse=True):
                    try:
                        created.rmdir()
                    except OSError:
                        if created.exists():
                            rollback_errors.append(f"could not remove {created}")
            if rollback_errors:
                keep_staging = True
                raise _TextureNormalizationUncertainError(
                    f"Texture normalization failed ({exc}); rollback incomplete: "
                    + "; ".join(rollback_errors)
                    + f". Recovery copies retained at {staging}. Keep this folder and "
                    "review changed files before retrying the import from the original source."
                ) from exc
            raise
        finally:
            if not keep_staging:
                shutil.rmtree(staging, ignore_errors=True)

    def refresh_thumbnail(self, mod_id: str, region: str = "EN") -> bool:
        """Re-fetch the thumbnail for *mod_id* from GameTDB. Returns True on success."""
        mod = self.db.get(mod_id)
        if not mod or not mod.game_id:
            return False
        path = self._fetch_thumbnail(mod.game_id, region)
        if path:
            mod.thumbnail_path = path
            self.db.update(mod)
            return True
        return False

    # ------------------------------------------------------------------
    # Apply mods (deploy to PCSX2 folders)
    # ------------------------------------------------------------------

    @_deployment_operation
    def deploy(self, mod_type: ModType, target_path: str) -> Tuple[int, List[str]]:
        self._begin_deployment()
        try:
            return self._deploy(mod_type, target_path)
        finally:
            self._end_deployment()

    def _deploy(self, mod_type: ModType, target_path: str) -> Tuple[int, List[str]]:
        """
        Copy enabled mods of *mod_type* into *target_path* in priority order.

        For ``ModType.PNACH`` and ``ModType.CHEAT``: PNACH files for the *same
        game CRC* are automatically **merged** into a single output file so that
        patch lines from multiple enabled mods are all applied.  Files that have
        no CRC in their filename (non-standard names) are copied as-is.

        For ``ModType.COVER_ART``: files are renamed to ``{SERIAL}.png``
        (e.g. ``SLUS-20062.png``) so PCSX2 can find them automatically.
        Only the highest-priority cover art for each game serial is deployed.

        Returns (count_deployed, warnings).
        """
        target = Path(target_path)
        target.mkdir(parents=True, exist_ok=True)

        mods = sorted(
            [m for m in self.db.by_type(mod_type) if m.enabled and not self._existing(m, target=target)],
            key=lambda m: m.priority,
            reverse=True,
        )

        deployed = 0
        warnings: List[str] = []

        # ── PNACH / Cheat: merge by game CRC ─────────────────────────────
        if mod_type in (ModType.PNACH, ModType.CHEAT):
            return self._deploy_pnach(mods, target, warnings)

        # ── Cover Art: rename to {SERIAL}.png, one per game serial ────────
        if mod_type == ModType.COVER_ART:
            return self._deploy_cover_art(mods, target, warnings)

        # Select winners first: reconciliation must not repeatedly copy lower
        # priority files only to overwrite them again.
        outputs = {}
        for mod in mods:
            src = Path(mod.path)
            if target.resolve().is_relative_to(src.resolve()):
                warnings.append(f"Source for '{mod.name}' overlaps its PCSX2 folder.")
                continue
            if not src.exists():
                warnings.append(f"Missing path for mod '{mod.name}': {mod.path}")
                continue
            if self._affected_paths is not None and src.is_dir():
                files = []
                for path in self._affected_texture_paths or self._affected_paths:
                    dest = Path(path)
                    if dest.is_relative_to(target.absolute()):
                        candidate = src / dest.relative_to(target.absolute())
                        if candidate.is_file():
                            files.append(candidate)
            else:
                files = (f for f in src.rglob("*") if f.is_file()) if src.is_dir() else [src]
            for file in files:
                dest = target / (file.relative_to(src) if src.is_dir() else file.name)
                outputs.setdefault(dest, []).append((mod, file))
        manual_winners = self._get_texture_winners()
        deployed_mods = set()
        for dest, candidates in outputs.items():
            mod, file = candidates[0]
            if mod_type == ModType.TEXTURE_PACK:
                try:
                    relative_key = dest.relative_to(target).as_posix()
                    preferred_id = manual_winners.get(relative_key)
                except ValueError:
                    preferred_id = None
                if preferred_id:
                    selected = next(
                        (candidate for candidate in candidates if candidate[0].id == preferred_id),
                        None,
                    )
                    if selected:
                        mod, file = selected
            if self._affected_paths is not None and str(dest.resolve()) not in self._affected_paths:
                continue
            if not dest.resolve().is_relative_to(target.resolve()):
                warnings.append(f"Skipped destination outside target: {dest}")
                continue
            if self._unchanged(dest, [file]):
                continue
            if not self._can_write(dest, [file], warnings):
                continue
            dest.parent.mkdir(parents=True, exist_ok=True)
            source_signatures = self._source_signatures([file])
            _atomic_copy_file(file, dest)
            self._record_write(mod, dest, source_signatures)
            deployed_mods.add(mod.id)

        return len(deployed_mods), warnings

    def _deploy_cover_art(
        self,
        mods: List,
        target: Path,
        warnings: List[str],
    ) -> Tuple[int, List[str]]:
        """
        Deploy cover art mods to *target*, renaming each file to the PCSX2
        format: ``{SERIAL}.png``  (e.g. ``SLUS-20062.png``).

        PCSX2 loads cover art from its covers directory by looking for a file
        named exactly after the game's disc serial.  Only the highest-priority
        cover art for each serial is copied; lower-priority duplicates are
        skipped with a warning.
        """
        from src.core.game_registry import (
            detect_game_serial,
            detect_serial_from_path,
            normalise_serial,
        )

        deployed = 0
        # Track which serials have already been deployed (highest priority first)
        deployed_serials: set = set()

        for mod in mods:
            src = Path(mod.path)
            if target.resolve().is_relative_to(src.resolve()):
                warnings.append(f"Source for '{mod.name}' overlaps its PCSX2 folder.")
                continue
            if not src.exists():
                warnings.append(f"Missing path for mod '{mod.name}': {mod.path}")
                continue

            # Determine the serial: prefer stored game_id, then filename, then path
            serial = ""
            if mod.game_id:
                serial = normalise_serial(mod.game_id)
            if not serial:
                serial = detect_game_serial(str(src))
            if not serial:
                serial = detect_serial_from_path(str(src))

            if not serial:
                if not src.is_file():
                    warnings.append(
                        f"Cover art '{mod.name}' has no game serial set; "
                        "cannot deploy a folder without a game serial."
                    )
                    continue
                dest = target / src.name
                if self._affected_paths is not None and str(dest.resolve()) not in self._affected_paths:
                    continue
                if self._unchanged(dest, [src]):
                    continue
                if not self._can_write(dest, [src], warnings):
                    continue
                try:
                    source_signatures = self._source_signatures([src])
                    _atomic_copy_file(
                        src, target / src.name, validate_png=src.suffix.lower() == ".png",
                    )
                except ValueError as exc:
                    logger.warning("Skipping invalid PNG cover %s: %s", src, exc)
                    warnings.append(f"Cover art '{mod.name}' is not a valid PNG: {exc}")
                    continue
                except OSError as exc:
                    logger.warning("Could not deploy cover art %s: %s", src, exc)
                    warnings.append(f"Cover art '{mod.name}' could not be copied: {exc}")
                    continue
                warnings.append(
                    f"Cover art '{mod.name}' has no game serial set; "
                    "copied with original filename. PCSX2 may not find it."
                )
                self._record_write(mod, dest, source_signatures)
                deployed += 1
                continue

            if serial in deployed_serials:
                warnings.append(
                    f"Cover art '{mod.name}' skipped — a higher-priority cover "
                    f"for {serial} was already deployed."
                )
                continue

            # Determine source image (use src directly if it's a file)
            img_src: Optional[Path] = None
            if src.is_file():
                img_src = src
            elif src.is_dir():
                # Look for an image in the folder
                for img in src.iterdir():
                    if img.is_file() and img.suffix.lower() in (".png", ".jpg", ".jpeg", ".webp"):
                        img_src = img
                        break

            if img_src is None:
                warnings.append(f"Cover art '{mod.name}' has no image file.")
                continue

            # Always save as PNG to match PCSX2 expectations
            dest = target / f"{serial}.png"
            if self._affected_paths is not None and str(dest.resolve()) not in self._affected_paths:
                continue
            if self._unchanged(dest, [img_src]):
                deployed_serials.add(serial)
                continue
            if not self._can_write(dest, [img_src], warnings):
                deployed_serials.add(serial)
                continue
            try:
                source_signatures = self._source_signatures([img_src])
            except OSError as exc:
                logger.warning("Could not deploy cover art %s: %s", img_src, exc)
                warnings.append(f"Cover art '{mod.name}' could not be copied: {exc}")
                continue
            if img_src.suffix.lower() == ".png":
                try:
                    _atomic_copy_file(img_src, dest, validate_png=True)
                except ValueError as exc:
                    logger.warning("Skipping invalid PNG cover %s: %s", img_src, exc)
                    warnings.append(f"Cover art '{mod.name}' is not a valid PNG: {exc}")
                    continue
                except OSError as exc:
                    logger.warning("Could not deploy cover art %s: %s", img_src, exc)
                    warnings.append(f"Cover art '{mod.name}' could not be copied: {exc}")
                    continue
            else:
                try:
                    from PIL import Image
                except ImportError:
                    warnings.append(
                        f"Pillow not installed; '{mod.name}' could not be converted to PNG."
                    )
                    continue
                tmp_path = None
                try:
                    with tempfile.NamedTemporaryFile(dir=target, suffix=".tmp", delete=False) as tmp:
                        tmp_path = Path(tmp.name)
                    with Image.open(str(img_src)) as im:
                        im.save(str(tmp_path), "PNG")
                    os.replace(tmp_path, dest)
                except (OSError, ValueError) as exc:
                    logger.warning("Could not deploy cover art %s: %s", img_src, exc)
                    warnings.append(f"Cover art '{mod.name}' could not be converted: {exc}")
                    continue
                finally:
                    if tmp_path is not None:
                        try:
                            tmp_path.unlink(missing_ok=True)
                        except OSError as exc:
                            logger.warning("Could not remove temporary cover %s: %s", tmp_path, exc)

            deployed_serials.add(serial)
            self._record_write(mod, dest, source_signatures)
            deployed += 1

        return deployed, warnings

    def detect_cover_art_conflicts(self) -> List[Tuple[str, List]]:
        """
        Return a list of ``(serial, [mod_list])`` tuples where more than one
        *enabled* cover art mod targets the same game serial.
        """
        from src.core.game_registry import normalise_serial, detect_game_serial

        by_serial: Dict[str, List] = {}
        for mod in self.db.by_type(ModType.COVER_ART):
            if not mod.enabled:
                continue
            serial = normalise_serial(mod.game_id) if mod.game_id else detect_game_serial(mod.path)
            if serial:
                by_serial.setdefault(serial, []).append(mod)

        return [(s, mods) for s, mods in by_serial.items() if len(mods) > 1]

    def _deploy_pnach(self, mods: List, target: Path, warnings: List[str]) -> Tuple[int, List[str]]:
        self._begin_deployment()
        try:
            return self._deploy_pnach_impl(mods, target, warnings)
        finally:
            self._end_deployment()

    def _deploy_pnach_impl(
        self,
        mods: List,
        target: Path,
        warnings: List[str],
    ) -> Tuple[int, List[str]]:
        """
        Deploy PNACH/Cheat mods, merging multiple files for the same game CRC.

        Strategy:
        1. Collect all .pnach files from enabled mods, grouped by CRC.
        2. For each CRC group with >1 file: merge into a combined .pnach.
        3. For each CRC group with 1 file: copy directly.
        4. Files without a recognisable CRC filename are copied as-is.
        """
        from src.core.pnach import extract_game_crc, merge_pnach_files
        import tempfile

        # Map CRC → [(priority, pnach_file_path), …]
        crc_files = {}
        no_crc_files = []
        deployed = 0

        for mod in mods:
            if self._existing(mod, target=target):
                continue
            src = Path(mod.path)
            if target.resolve().is_relative_to(src.resolve()):
                warnings.append(f"Source for '{mod.name}' overlaps its PCSX2 folder.")
                continue
            if not src.exists():
                warnings.append(f"Missing path for mod '{mod.name}': {mod.path}")
                continue

            # Collect all .pnach files from mod
            if src.is_dir():
                pnach_files = list(src.rglob("*.pnach"))
            elif src.suffix.lower() == ".pnach":
                pnach_files = [src]
            else:
                pnach_files = []

            for pf in pnach_files:
                crc = extract_game_crc(str(pf))
                if crc:
                    crc_files.setdefault(crc, []).append((mod.priority, str(pf), mod))
                else:
                    no_crc_files.append((mod.priority, str(pf), mod))

        # Sort each CRC group by priority (highest first)
        for crc, entries in crc_files.items():
            entries.sort(key=lambda e: e[0], reverse=True)
            paths = [e[1] for e in entries]
            sources = [Path(p) for p in paths]
            dest = target / f"{crc}.pnach"
            if self._affected_paths is not None and str(dest.resolve()) not in self._affected_paths:
                continue
            if self._unchanged(dest, sources):
                continue
            if not self._can_write(dest, sources, warnings):
                continue

            source_signatures = self._source_signatures(sources)
            if len(paths) == 1:
                _atomic_copy_file(sources[0], dest)
            else:
                with tempfile.TemporaryDirectory(dir=target) as tmp:
                    try:
                        merged = merge_pnach_files(paths, tmp, game_crc=crc, strict=True)
                    except Exception as exc:
                        logger.warning(
                            "Failed to merge PNACH for CRC %s: %s. Using highest-priority file instead.",
                            crc,
                            exc,
                        )
                        warnings.append(
                            f"Failed to merge PNACH for CRC {crc}: {exc}. "
                            "Using highest-priority file instead."
                        )
                        merged = sources[0]
                        source_signatures = source_signatures[:1]
                    _atomic_copy_file(Path(merged), dest)
            deployed += 1
            self._record_write(entries[0][2], dest, source_signatures)

        # Copy no-CRC files directly
        unique_no_crc = {}
        for entry in sorted(no_crc_files, key=lambda item: item[0], reverse=True):
            unique_no_crc.setdefault(Path(entry[1]).name, entry)
        for _prio, path, mod in unique_no_crc.values():
            dest = target / Path(path).name
            if self._affected_paths is not None and str(dest.resolve()) not in self._affected_paths:
                continue
            if self._unchanged(dest, [Path(path)]) or not self._can_write(dest, [Path(path)], warnings):
                continue
            source_signatures = self._source_signatures([Path(path)])
            _atomic_copy_file(Path(path), dest)
            self._record_write(mod, dest, source_signatures)
            deployed += 1

        return deployed, warnings

    # ------------------------------------------------------------------
    # Conflict detection
    # ------------------------------------------------------------------

    def detect_conflicts(self, mod_type: Optional[ModType] = None) -> List[ConflictInfo]:
        """Detect file-level conflicts between enabled mods."""
        mods = self.db.by_type(mod_type) if mod_type else self.db.all()
        enabled = [m for m in mods if m.enabled]

        file_owners: Dict[str, List[str]] = {}
        for mod in enabled:
            for rel_path in mod.files:
                file_owners.setdefault(rel_path, []).append(mod.id)

        conflicts: List[ConflictInfo] = []
        seen = set()

        for rel_path, owners in file_owners.items():
            if len(owners) > 1:
                for i in range(len(owners)):
                    for j in range(i + 1, len(owners)):
                        pair = tuple(sorted([owners[i], owners[j]]))
                        if pair not in seen:
                            seen.add(pair)
                            conflicts.append(
                                ConflictInfo(
                                    mod_a_id=pair[0],
                                    mod_b_id=pair[1],
                                    conflicting_files=[rel_path],
                                )
                            )
                        else:
                            for c in conflicts:
                                if c.mod_a_id == pair[0] and c.mod_b_id == pair[1]:
                                    c.conflicting_files.append(rel_path)

        return conflicts

    def detect_shadowed_mods(self, mod_type: Optional[ModType] = None) -> Dict[str, List[str]]:
        """
        Return mods whose every file is overridden by a higher-priority enabled mod.

        A mod is *completely shadowed* when every path in ``mod.files`` is also
        claimed by at least one enabled mod with a **higher** priority.  Disabled
        mods and mods with an empty file list are never considered shadowed.

        Returns a ``{mod_id: [shadowing_mod_id, ...]}`` dict for each shadowed mod.
        """
        mods = self.db.by_type(mod_type) if mod_type else self.db.all()
        enabled = [m for m in mods if m.enabled and m.files]

        # Build a map: relative_path → list of (priority, mod_id) sorted high→low
        file_owners: Dict[str, List[tuple]] = {}
        for mod in enabled:
            for rel_path in mod.files:
                file_owners.setdefault(rel_path, []).append((mod.priority, mod.id))

        for owners in file_owners.values():
            owners.sort(key=lambda x: x[0], reverse=True)

        shadowed: Dict[str, List[str]] = {}
        for mod in enabled:
            if not mod.files:
                continue
            shadowers: set = set()
            fully_shadowed = True
            for rel_path in mod.files:
                owners = file_owners.get(rel_path, [])
                higher = [mid for prio, mid in owners if prio > mod.priority and mid != mod.id]
                if not higher:
                    fully_shadowed = False
                    break
                shadowers.update(higher)
            if fully_shadowed:
                shadowed[mod.id] = list(shadowers)

        return shadowed

    def detect_pnach_conflicts(
        self, mod_type: Optional[ModType] = None
    ) -> List[dict]:
        """
        Detect address-level conflicts in PNACH/Cheat mods.

        Returns a list of dicts with keys:
        ``address``, ``processor``, ``mod_a_id``, ``value_a``,
        ``mod_b_id``, ``value_b``.
        """
        from src.core.pnach import find_pnach_conflicts, extract_game_crc
        from pathlib import Path as _Path

        pnach_types = (ModType.PNACH, ModType.CHEAT)
        types_to_check = [mod_type] if mod_type and mod_type in pnach_types else pnach_types

        result = []
        for mt in types_to_check:
            enabled = [m for m in self.db.by_type(mt) if m.enabled]
            for mod in enabled:
                src = _Path(mod.path)
                pnach_files = (
                    list(src.rglob("*.pnach")) if src.is_dir()
                    else [src] if src.suffix.lower() == ".pnach" else []
                )
                for pf in pnach_files:
                    crc = extract_game_crc(str(pf))
                    if not crc:
                        continue
                    # Find other mods that also have a file for this CRC
                    siblings = []
                    for other in enabled:
                        if other.id == mod.id:
                            continue
                        other_src = _Path(other.path)
                        ofiles = (
                            list(other_src.rglob("*.pnach")) if other_src.is_dir()
                            else [other_src] if other_src.suffix.lower() == ".pnach" else []
                        )
                        for opf in ofiles:
                            if extract_game_crc(str(opf)) == crc:
                                siblings.append((other.id, str(opf)))

                    if siblings:
                        for sibling_id, sibling_path in siblings:
                            conflicts = find_pnach_conflicts([str(pf), sibling_path])
                            for c in conflicts:
                                result.append({
                                    "address": c.address,
                                    "processor": c.processor,
                                    "mod_a_id": mod.id,
                                    "value_a": c.value_a,
                                    "mod_b_id": sibling_id,
                                    "value_b": c.value_b,
                                    "game_crc": crc,
                                })
        # Deduplicate
        seen_keys = set()
        deduped = []
        for r in result:
            key = (r["address"], r["processor"], r["game_crc"],
                   tuple(sorted([r["mod_a_id"], r["mod_b_id"]])))
            if key not in seen_keys:
                seen_keys.add(key)
                deduped.append(r)
        return deduped

    def validate_all_pnach(self) -> Dict[str, list]:
        """
        Run :func:`src.core.pnach.validate_pnach_file` on all enabled
        PNACH and CHEAT mods.

        Returns a dict mapping ``mod_id`` → list of
        :class:`~src.core.pnach.ValidationIssue`.  Only mods with at least
        one issue are included; mods that pass cleanly are omitted.
        """
        from src.core.pnach import validate_pnach_file
        from pathlib import Path as _Path

        results: Dict[str, list] = {}
        for mt in (ModType.PNACH, ModType.CHEAT):
            for mod in self.db.by_type(mt):
                if not mod.enabled:
                    continue
                src = _Path(mod.path)
                pnach_files = (
                    list(src.rglob("*.pnach")) if src.is_dir()
                    else [src] if src.suffix.lower() == ".pnach" else []
                )
                all_issues = []
                for pf in pnach_files:
                    try:
                        issues = validate_pnach_file(str(pf))
                        all_issues.extend(issues)
                    except Exception as exc:
                        logger.warning("Could not validate PNACH file %s: %s", pf, exc)
                if all_issues:
                    results[mod.id] = all_issues
        return results

    @_deployment_operation
    def resolve_conflict(
        self,
        conflict: ConflictInfo,
        winner_id: str,
    ) -> bool:
        """
        Resolve a conflict by giving *winner_id* a higher priority than the
        other mod in the conflict pair.

        Returns ``True`` if the resolution was applied, ``False`` if either
        mod is not found in the database.
        """
        if winner_id not in (conflict.mod_a_id, conflict.mod_b_id):
            logger.warning(
                "Could not resolve conflict between %s and %s: winner %s is not part of the conflict",
                conflict.mod_a_id,
                conflict.mod_b_id,
                winner_id,
            )
            return False
        loser_id = (
            conflict.mod_b_id if winner_id == conflict.mod_a_id else conflict.mod_a_id
        )
        winner = self.db.get(winner_id)
        loser = self.db.get(loser_id)
        if not winner or not loser:
            missing = []
            if not winner:
                missing.append(winner_id)
            if not loser:
                missing.append(loser_id)
            logger.warning(
                "Could not resolve conflict between %s and %s: missing mod(s) %s",
                conflict.mod_a_id,
                conflict.mod_b_id,
                ", ".join(missing),
            )
            return False
        winner.priority = max(winner.priority, loser.priority) + 1
        self.db.update(winner)
        return True

    @_deployment_operation
    def resolve_conflict_disable_loser(
        self,
        conflict: ConflictInfo,
        winner_id: str,
    ) -> bool:
        """
        Resolve a conflict by **disabling** the losing mod entirely.

        Returns ``True`` if the resolution was applied, ``False`` if either
        mod is not found.
        """
        if winner_id not in (conflict.mod_a_id, conflict.mod_b_id):
            logger.warning(
                "Could not disable conflict loser between %s and %s: winner %s is not part of the conflict",
                conflict.mod_a_id,
                conflict.mod_b_id,
                winner_id,
            )
            return False
        loser_id = (
            conflict.mod_b_id if winner_id == conflict.mod_a_id else conflict.mod_a_id
        )
        loser = self.db.get(loser_id)
        if not loser:
            logger.warning(
                "Could not disable conflict loser between %s and %s: missing mod %s",
                conflict.mod_a_id,
                conflict.mod_b_id,
                loser_id,
            )
            return False
        loser.enabled = False
        self.db.update(loser)
        return True

    def summary_for_game(self, serial: str) -> dict:
        """
        Return a summary dict for the given PS2 game serial containing:
        ``total``, ``enabled``, ``disabled``, ``conflicts`` counts,
        and ``mods`` (list of ModInfo).

        Useful for the Library panel and dashboard game-specific views.
        """
        serial = (serial or "").upper()
        mods = [m for m in self.db.all() if (m.game_id or "").upper() == serial]
        enabled = [m for m in mods if m.enabled]
        disabled = [m for m in mods if not m.enabled]
        conflicts = self.detect_conflicts()
        mod_ids = {m.id for m in mods}
        game_conflicts = [
            c for c in conflicts
            if c.mod_a_id in mod_ids or c.mod_b_id in mod_ids
        ]
        return {
            "total": len(mods),
            "enabled": len(enabled),
            "disabled": len(disabled),
            "conflicts": len(game_conflicts),
            "mods": mods,
        }

    # ------------------------------------------------------------------
    # Helpers
    # ------------------------------------------------------------------

    @staticmethod
    def _list_files(directory: Path) -> List[str]:
        """Return relative regular-file paths without following links."""
        return [
            relative.as_posix()
            for relative, kind, _ in _scan_import_tree(directory)
            if kind == "file"
        ]

    @staticmethod
    def file_hash(path: str) -> str:
        """SHA-256 hash of a file (first 64KB for performance)."""
        h = hashlib.sha256()
        try:
            with open(path, "rb") as f:
                h.update(f.read(65536))
        except OSError as exc:
            logger.warning("Could not hash file %s: %s", path, exc)
            return ""
        return h.hexdigest()
