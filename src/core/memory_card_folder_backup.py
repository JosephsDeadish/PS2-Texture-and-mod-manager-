"""Experimental, verified backups of complete PCSX2 folder-card trees.

This module copies an opaque folder-card tree; it does not interpret or restore
card contents. Linux uses the existing no-replace transaction primitives.
Windows support is experimental and restricted to local NTFS; Robocopy stages
files while ACLs, native streams, attributes, and modification times are
verified. Owner, auditing, birth/access times, and other host-specific metadata
are not preserved. Reparse points, hard links, and unsafe Windows names are
rejected. No production or emulator interoperability claim is made. The
manifest is an integrity check, not an authentication mechanism; coordinated
edits to both payload and manifest are not detectable.
"""

from __future__ import annotations

import base64
import ctypes
import hashlib
import json
import os
import secrets
import stat
import subprocess
import sys
import time
from dataclasses import dataclass
from pathlib import Path

from .folder_card_fs_transaction import (
    FolderCardTransactionError,
    _LinuxBackend,
    _WindowsBackend,
    _validate_name,
    _windows,
    folder_card_write_support,
)


class FolderCardBackupError(OSError):
    """A complete backup could not be verified safely."""


class FolderCardBackupCancelled(FolderCardBackupError):
    """The caller cancelled; any exclusive staging directory is retained."""


@dataclass(frozen=True)
class FolderCardBackupResult:
    """Paths and verification summary for a committed backup bundle."""

    bundle_path: str
    card_path: str
    manifest_path: str
    entry_count: int
    total_bytes: int
    manifest_sha256: str


@dataclass(frozen=True)
class FolderCardBackupSnapshot:
    """Immutable UI-preview binding for a folder card or backup bundle."""

    source_path: str
    source_kind: str
    root_identity: tuple[int, int]
    payload_identity: tuple[int, int] | None
    manifest_identity: tuple[int, ...] | None
    manifest_sha256: str
    entry_identity_sha256: str
    entry_count: int
    total_bytes: int


@dataclass(frozen=True)
class FolderCardRestoreResult:
    """Paths and verification summary for a newly created folder card."""

    destination_path: str
    entry_count: int
    total_bytes: int
    manifest_sha256: str


_CHUNK_SIZE = 1024 * 1024
_MAX_ENTRIES = 50_000
_MAX_DEPTH = 128
_MAX_RELATIVE_PATH_BYTES = 4096
_MAX_MANIFEST_BYTES = 16 * 1024 * 1024
_MANIFEST_NAME = "manifest.json"
_CARD_NAME = "card"


def _cancelled(cancel):
    if cancel is not None and cancel():
        raise FolderCardBackupCancelled(
            "Folder-card backup cancelled; any staging output was retained."
        )


def _notify(progress, completed, total, relative_path):
    if progress is not None:
        progress(completed, total, relative_path)


def _mode(info):
    return stat.S_IMODE(info.st_mode)


def _stable_identity(info):
    return (
        info.st_dev, info.st_ino, info.st_mode, info.st_size,
        info.st_mtime_ns, info.st_ctime_ns, info.st_nlink,
    )


def _path_bytes(parts):
    return b"/".join(os.fsencode(part) for part in parts)


def _manifest_path(parts):
    return base64.b64encode(_path_bytes(parts)).decode("ascii")


def _open_child_directory(parent_fd, name):
    flags = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | getattr(os, "O_NOFOLLOW", 0)
    fd = os.open(name, flags, dir_fd=parent_fd)
    info = os.fstat(fd)
    if not stat.S_ISDIR(info.st_mode):
        os.close(fd)
        raise FolderCardBackupError("A directory entry changed type during backup.")
    return fd


def _assert_no_xattrs(fd):
    try:
        names = os.listxattr(fd)
    except (AttributeError, OSError) as exc:
        raise FolderCardBackupError(
            "Could not verify extended attributes/ACLs; refusing an incomplete backup."
        ) from exc
    if names:
        raise FolderCardBackupError(
            "The source contains extended attributes or ACL metadata that this backup "
            "does not preserve."
        )


def _check_plain_ancestors(path):
    """Reject symlink/reparse components without resolving through them."""
    raw = Path(os.path.expanduser(os.fspath(path)))
    if ".." in raw.parts:
        raise FolderCardBackupError("Parent traversal is not accepted in backup paths.")
    path = Path(os.path.abspath(os.fspath(raw)))
    current = Path(path.anchor)
    components = path.parts[1:]
    for component in components:
        current = current / component
        try:
            info = os.lstat(current)
        except OSError as exc:
            raise FolderCardBackupError(f"Path component is unavailable: {current}") from exc
        if stat.S_ISLNK(info.st_mode) or (
            getattr(info, "st_file_attributes", 0) & 0x400
        ):
            raise FolderCardBackupError(
                f"Linked or reparse path component is unsupported: {current}"
            )
        if not stat.S_ISDIR(info.st_mode):
            raise FolderCardBackupError(
                f"Path component is not a plain directory: {current}"
            )
    return path


def _validate_pcsx2_folder(root_fd):
    """Recognize a formatted card or PCSX2's marker-only empty card."""
    try:
        with os.scandir(root_fd) as entries:
            names = sorted(entry.name for entry in entries)
    except OSError as exc:
        raise FolderCardBackupError("Could not inspect the folder-card marker.") from exc
    if "_pcsx2_superblock" not in names:
        raise FolderCardBackupError(
            "The source is not a recognized PCSX2 folder card (missing _pcsx2_superblock)."
        )
    fd = os.open(
        "_pcsx2_superblock",
        os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0),
        dir_fd=root_fd,
    )
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
            raise FolderCardBackupError("The PCSX2 superblock must be a regular, unlinked file.")
        _assert_no_xattrs(fd)
        data = bytearray()
        while len(data) <= 8192:
            block = os.read(fd, min(_CHUNK_SIZE, 8193 - len(data)))
            if not block:
                break
            data.extend(block)
        if _stable_identity(os.fstat(fd)) != _stable_identity(info):
            raise FolderCardBackupError("The PCSX2 superblock changed during validation.")
        if not data:
            if names != ["_pcsx2_superblock"]:
                raise FolderCardBackupError(
                    "Only PCSX2's marker-only empty folder is accepted as unformatted."
                )
            return
        try:
            from .memory_card_folder import _superblock_geometry

            _superblock_geometry(bytes(data))
        except Exception as exc:
            raise FolderCardBackupError(
                f"The source does not contain a valid PCSX2 folder-card superblock: {exc}"
            ) from exc
    finally:
        os.close(fd)


def _entry(parts, kind, info, *, digest=None):
    relative = _path_bytes(parts)
    if len(relative) > _MAX_RELATIVE_PATH_BYTES:
        raise FolderCardBackupError("A source path exceeds the safe manifest limit.")
    record = {
        "path": _manifest_path(parts),
        "type": kind,
        "mode": _mode(info),
        "mtime_ns": info.st_mtime_ns,
    }
    if kind == "file":
        record["size"] = info.st_size
        if digest is not None:
            record["sha256"] = digest
    return record


def _walk_directory(directory_fd, parts, records, *, cancel):
    _cancelled(cancel)
    directory_info = os.fstat(directory_fd)
    if getattr(directory_info, "st_flags", 0):
        raise FolderCardBackupError("Filesystem flags are not preserved by this backend.")
    _assert_no_xattrs(directory_fd)
    records.append((parts, "directory", directory_info, None))
    if len(records) > _MAX_ENTRIES:
        raise FolderCardBackupError("The folder-card tree exceeds the entry limit.")
    if len(parts) > _MAX_DEPTH:
        raise FolderCardBackupError("The folder-card tree exceeds the nesting limit.")

    try:
        with os.scandir(directory_fd) as entries:
            names = sorted((entry.name for entry in entries), key=os.fsencode)
    except OSError as exc:
        raise FolderCardBackupError(f"Could not enumerate a source directory: {exc}") from exc
    for name in names:
        _cancelled(cancel)
        if name in (".", "..") or "/" in name or "\x00" in name:
            raise FolderCardBackupError("The source contains an invalid path component.")
        child_parts = parts + (name,)
        try:
            child_fd = os.open(
                name,
                os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
                | getattr(os, "O_NONBLOCK", 0),
                dir_fd=directory_fd,
            )
        except OSError as exc:
            raise FolderCardBackupError(
                f"Could not open source entry {os.fsdecode(_path_bytes(child_parts))!r}: {exc}"
            ) from exc
        try:
            info = os.fstat(child_fd)
            if getattr(info, "st_flags", 0):
                raise FolderCardBackupError(
                    "Filesystem flags are not preserved by this backend."
                )
            if stat.S_ISDIR(info.st_mode):
                _assert_no_xattrs(child_fd)
                _walk_directory(child_fd, child_parts, records, cancel=cancel)
            elif stat.S_ISREG(info.st_mode):
                if info.st_nlink != 1:
                    raise FolderCardBackupError(
                        "Hard-linked files are unsupported; refusing to flatten links."
                    )
                _assert_no_xattrs(child_fd)
                records.append((child_parts, "file", info, None))
                if len(records) > _MAX_ENTRIES:
                    raise FolderCardBackupError("The folder-card tree exceeds the entry limit.")
            else:
                raise FolderCardBackupError(
                    "The source contains a symlink, reparse point, special file, or "
                    "unsupported filesystem type."
                )
        finally:
            os.close(child_fd)
    after = os.fstat(directory_fd)
    if _stable_identity(directory_info) != _stable_identity(after):
        raise FolderCardBackupError("A source directory changed while it was enumerated.")


def _open_source_root(path):
    try:
        fd = _open_directory_chain(path)
        named = os.stat(path, follow_symlinks=False)
        if not stat.S_ISDIR(named.st_mode):
            os.close(fd)
            raise FolderCardBackupError("The source must be a plain folder-card directory.")
        opened = os.fstat(fd)
        if (opened.st_dev, opened.st_ino) != (named.st_dev, named.st_ino):
            os.close(fd)
            raise FolderCardBackupError("The source directory changed while opening.")
        return fd
    except FolderCardBackupError:
        raise
    except OSError as exc:
        raise FolderCardBackupError(f"Could not open the source folder: {exc}") from exc


def _check_pinned_child_directory(parent_fd, name, child_fd):
    try:
        named = os.stat(name, dir_fd=parent_fd, follow_symlinks=False)
        opened = os.fstat(child_fd)
    except OSError as exc:
        raise FolderCardBackupError("A pinned source directory became unavailable.") from exc
    if (
        not stat.S_ISDIR(named.st_mode)
        or (named.st_dev, named.st_ino) != (opened.st_dev, opened.st_ino)
    ):
        raise FolderCardBackupError("A pinned source directory identity changed.")


def _open_backup_bundle(bundle_path, *, progress=None, cancel=None):
    bundle_fd = _open_directory_chain(bundle_path)
    card_fd = None
    try:
        _check_named_root(bundle_path, bundle_fd)
        _assert_no_xattrs(bundle_fd)
        if getattr(os.fstat(bundle_fd), "st_flags", 0):
            raise FolderCardBackupError("Backup bundle filesystem flags are unsupported.")
        manifest_data, manifest_identity = _read_manifest(bundle_path, bundle_fd)
        card_fd = _open_child_directory(bundle_fd, _CARD_NAME)
        _check_pinned_child_directory(bundle_fd, _CARD_NAME, card_fd)
        records = []
        _walk_directory(card_fd, (), records, cancel=cancel)
        records = _hash_snapshot(
            card_fd, records, progress=progress, cancel=cancel
        )
        actual_manifest, total_bytes = _records_to_manifest(records)
        if actual_manifest != manifest_data:
            raise FolderCardBackupError(
                "Backup manifest and payload disagree; the manifest is untrusted."
            )
        _validate_pcsx2_folder(card_fd)
        _check_pinned_child_directory(bundle_fd, _CARD_NAME, card_fd)
        snapshot = _snapshot(
            bundle_path, "backup-bundle", os.fstat(bundle_fd), records,
            manifest_data, total_bytes, payload_info=os.fstat(card_fd),
            manifest_identity=manifest_identity,
        )
        return bundle_fd, card_fd, records, manifest_data, manifest_identity, total_bytes, snapshot
    except BaseException:
        if card_fd is not None:
            os.close(card_fd)
        os.close(bundle_fd)
        raise



def preview_folder_card_backup(source, *, progress=None, cancel=None):
    """Inspect and hash a PCSX2 folder card for explicit UI confirmation."""
    if not callable(progress) and progress is not None:
        raise TypeError("progress must be callable or None")
    if not callable(cancel) and cancel is not None:
        raise TypeError("cancel must be callable or None")
    source_path = _check_plain_ancestors(source)
    _check_backend(source_path, source_path.parent)
    if os.name == "nt":
        return _win_preview_card(source_path, progress=progress, cancel=cancel)
    root_fd, records, manifest_data, total_bytes = _prepare_source(
        source_path, progress=progress, cancel=cancel
    )
    try:
        _check_named_root(source_path, root_fd)
        snapshot = _snapshot(
            source_path, "folder-card", os.fstat(root_fd), records,
            manifest_data, total_bytes,
        )
        return snapshot
    finally:
        os.close(root_fd)


def preview_folder_card_restore(backup, *, progress=None, cancel=None):
    """Re-hash and validate a bundle before restore-to-new confirmation."""
    if not callable(progress) and progress is not None:
        raise TypeError("progress must be callable or None")
    if not callable(cancel) and cancel is not None:
        raise TypeError("cancel must be callable or None")
    bundle_path = _check_plain_ancestors(backup)
    _check_backend(bundle_path, bundle_path.parent)
    if os.name == "nt":
        return _win_preview_restore(bundle_path, progress=progress, cancel=cancel)
    bundle_fd, card_fd, _records, _manifest, _manifest_identity, _total, snapshot = (
        _open_backup_bundle(bundle_path, progress=progress, cancel=cancel)
    )
    try:
        _check_named_root(bundle_path, bundle_fd)
        _check_pinned_child_directory(bundle_fd, _CARD_NAME, card_fd)
        return snapshot
    finally:
        os.close(card_fd)
        os.close(bundle_fd)


def _open_directory_chain(path):
    path = _check_plain_ancestors(path)
    flags = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | getattr(os, "O_NOFOLLOW", 0)
    descriptor = os.open(path.anchor or "/", flags)
    try:
        for component in path.parts[1:]:
            child = os.open(component, flags, dir_fd=descriptor)
            os.close(descriptor)
            descriptor = child
        return descriptor
    except BaseException:
        os.close(descriptor)
        raise


def _read_and_hash(fd, expected, relative_path, progress, completed, total, cancel):
    info = os.fstat(fd)
    if _stable_identity(info) != _stable_identity(expected):
        raise FolderCardBackupError(f"Source file changed before reading: {relative_path}")
    digest = hashlib.sha256()
    size = 0
    while True:
        _cancelled(cancel)
        block = os.read(fd, _CHUNK_SIZE)
        if not block:
            break
        digest.update(block)
        size += len(block)
        completed += len(block)
        _notify(progress, completed, total, relative_path)
    after = os.fstat(fd)
    if (
        size != expected.st_size
        or _stable_identity(after) != _stable_identity(expected)
    ):
        raise FolderCardBackupError(f"Source file changed while reading: {relative_path}")
    return digest.hexdigest(), completed


def _open_relative(root_fd, parts, *, flags):
    current = os.dup(root_fd)
    try:
        for component in parts[:-1]:
            next_fd = _open_child_directory(current, component)
            os.close(current)
            current = next_fd
        result = os.open(
            parts[-1], flags | getattr(os, "O_NOFOLLOW", 0), dir_fd=current
        )
        return result
    finally:
        os.close(current)


def _open_relative_directory(root_fd, parts):
    if not parts:
        return os.dup(root_fd)
    return _open_relative(
        root_fd, parts, flags=os.O_RDONLY | getattr(os, "O_DIRECTORY", 0)
    )


def _hash_snapshot(root_fd, records, *, progress=None, cancel=None):
    total = sum(info.st_size for _parts, kind, info, _hash in records if kind == "file")
    completed = 0
    hashed = []
    for parts, kind, info, _old_hash in records:
        _cancelled(cancel)
        if kind == "directory":
            hashed.append((parts, kind, info, None))
            continue
        fd = _open_relative(
            root_fd, parts, flags=os.O_RDONLY | getattr(os, "O_NONBLOCK", 0)
        )
        try:
            relative_path = os.fsdecode(_path_bytes(parts))
            digest, completed = _read_and_hash(
                fd, info, relative_path, progress, completed, total, cancel
            )
        finally:
            os.close(fd)
        hashed.append((parts, kind, info, digest))
    return hashed


def _records_to_manifest(records):
    entries = []
    total_bytes = 0
    for parts, kind, info, digest in records:
        record = _entry(parts, kind, info, digest=digest)
        entries.append(record)
        if kind == "file":
            total_bytes += info.st_size
    entries.sort(key=lambda item: base64.b64decode(item["path"]))
    data = json.dumps(
        {"format": "ps2-folder-card-backup", "version": 1, "entries": entries},
        sort_keys=True, separators=(",", ":"), ensure_ascii=True,
    ).encode("ascii")
    if len(data) > _MAX_MANIFEST_BYTES:
        raise FolderCardBackupError("The backup manifest exceeds the safe size limit.")
    return data, total_bytes


def _copy_snapshot(source_fd, destination_fd, records, *, progress, cancel):
    total_bytes = sum(info.st_size for _parts, kind, info, _hash in records if kind == "file")
    completed = 0
    directories = []
    for parts, kind, info, digest in records:
        _cancelled(cancel)
        if kind == "directory":
            if parts:
                parent = _open_relative_directory(destination_fd, parts[:-1])
                try:
                    os.mkdir(parts[-1], 0o700, dir_fd=parent)
                finally:
                    os.close(parent)
            directories.append((parts, info))
            continue

        source_file = _open_relative(
            source_fd, parts, flags=os.O_RDONLY | getattr(os, "O_NONBLOCK", 0)
        )
        destination_parent = _open_relative_directory(destination_fd, parts[:-1])
        target_fd = None
        relative_path = os.fsdecode(_path_bytes(parts))
        try:
            before = os.fstat(source_file)
            if _stable_identity(before) != _stable_identity(info):
                raise FolderCardBackupError(f"Source file changed before copying: {relative_path}")
            target_fd = os.open(
                parts[-1],
                os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0),
                0o600, dir_fd=destination_parent,
            )
            source_hash = hashlib.sha256()
            copied = 0
            while True:
                _cancelled(cancel)
                block = os.read(source_file, _CHUNK_SIZE)
                if not block:
                    break
                source_hash.update(block)
                offset = 0
                while offset < len(block):
                    written = os.write(target_fd, block[offset:])
                    if not written:
                        raise FolderCardBackupError("Backup write made no progress.")
                    offset += written
                copied += len(block)
                completed += len(block)
                _notify(progress, completed, total_bytes, relative_path)
            after = os.fstat(source_file)
            if (
                copied != info.st_size
                or source_hash.hexdigest() != digest
                or _stable_identity(after) != _stable_identity(info)
            ):
                raise FolderCardBackupError(f"Source file changed while copying: {relative_path}")
            os.fchmod(target_fd, _mode(info))
            os.utime(
                target_fd, ns=(info.st_atime_ns, info.st_mtime_ns)
            )
            os.fsync(target_fd)
        finally:
            if target_fd is not None:
                os.close(target_fd)
            os.close(destination_parent)
            os.close(source_file)

    for parts, info in reversed(directories):
        _cancelled(cancel)
        directory_fd = (
            os.dup(destination_fd) if not parts else
            _open_relative(
                destination_fd, parts,
                flags=os.O_RDONLY | getattr(os, "O_DIRECTORY", 0),
            )
        )
        try:
            os.fchmod(directory_fd, _mode(info))
            os.utime(directory_fd, ns=(info.st_atime_ns, info.st_mtime_ns))
            os.fsync(directory_fd)
        finally:
            os.close(directory_fd)


def _verify_tree(root_fd, expected, *, cancel):
    actual = []
    _walk_directory(root_fd, (), actual, cancel=cancel)
    actual_hashed = _hash_snapshot(root_fd, actual, cancel=cancel)
    expected_manifest, _ = _records_to_manifest(expected)
    actual_manifest, _ = _records_to_manifest(actual_hashed)
    if actual_manifest != expected_manifest:
        raise FolderCardBackupError("The copied tree does not match its verified source manifest.")


def _check_named_root(path, root_fd):
    try:
        _check_plain_ancestors(path)
        named = os.stat(path, follow_symlinks=False)
        opened = os.fstat(root_fd)
    except OSError as exc:
        raise FolderCardBackupError("A verified source root became unavailable.") from exc
    if (
        not stat.S_ISDIR(named.st_mode)
        or (named.st_dev, named.st_ino) != (opened.st_dev, opened.st_ino)
    ):
        raise FolderCardBackupError("A source directory identity changed during backup.")


def _read_manifest(bundle_path, bundle_fd=None):
    manifest = bundle_path / _MANIFEST_NAME
    try:
        if bundle_fd is None:
            info = os.stat(manifest, follow_symlinks=False)
            fd = os.open(manifest, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0))
        else:
            info = os.stat(_MANIFEST_NAME, dir_fd=bundle_fd, follow_symlinks=False)
            fd = os.open(
                _MANIFEST_NAME, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0),
                dir_fd=bundle_fd,
            )
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
            os.close(fd)
            raise FolderCardBackupError("The backup manifest is not a plain, unlinked file.")
        try:
            _assert_no_xattrs(fd)
            data = bytearray()
            while len(data) <= _MAX_MANIFEST_BYTES:
                block = os.read(fd, min(_CHUNK_SIZE, _MAX_MANIFEST_BYTES + 1 - len(data)))
                if not block:
                    break
                data.extend(block)
            if len(data) > _MAX_MANIFEST_BYTES:
                raise FolderCardBackupError("The backup manifest exceeds the safe size limit.")
            identity = _stable_identity(info)
            if _stable_identity(os.fstat(fd)) != identity:
                raise FolderCardBackupError("The backup manifest changed while being read.")
            named = (
                os.stat(_MANIFEST_NAME, dir_fd=bundle_fd, follow_symlinks=False)
                if bundle_fd is not None else os.stat(manifest, follow_symlinks=False)
            )
            if _stable_identity(named) != identity:
                raise FolderCardBackupError("The backup manifest path identity changed.")
            return bytes(data), identity
        finally:
            os.close(fd)
    except FolderCardBackupError:
        raise
    except OSError as exc:
        raise FolderCardBackupError(f"Could not read the backup manifest: {exc}") from exc


def _write_manifest(bundle_fd, manifest_data):
    fd = os.open(
        _MANIFEST_NAME,
        os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0),
        0o600, dir_fd=bundle_fd,
    )
    try:
        view = memoryview(manifest_data)
        while view:
            written = os.write(fd, view)
            if not written:
                raise FolderCardBackupError("Manifest write made no progress.")
            view = view[written:]
        os.fsync(fd)
    finally:
        os.close(fd)
    os.fsync(bundle_fd)


def _prepare_source(path, *, progress=None, cancel=None):
    root_fd = _open_source_root(path)
    try:
        _validate_pcsx2_folder(root_fd)
        records = []
        _walk_directory(root_fd, (), records, cancel=cancel)
        records = _hash_snapshot(root_fd, records, progress=progress, cancel=cancel)
        manifest_data, total_bytes = _records_to_manifest(records)
        _check_named_root(path, root_fd)
        return root_fd, records, manifest_data, total_bytes
    except BaseException:
        os.close(root_fd)
        raise


def _same_source_snapshot(initial, current):
    if len(initial) != len(current):
        return False
    for first, later in zip(initial, current):
        first_parts, first_kind, first_info, first_hash = first
        later_parts, later_kind, later_info, later_hash = later
        if (
            first_parts != later_parts
            or first_kind != later_kind
            or _stable_identity(first_info) != _stable_identity(later_info)
            or first_hash != later_hash
        ):
            return False
    return True


def _identity_fingerprint(records):
    entries = []
    for parts, kind, info, digest in records:
        entries.append({
            "path": _manifest_path(parts),
            "type": kind,
            "identity": list(_stable_identity(info)),
            "sha256": digest,
        })
    entries.sort(key=lambda item: base64.b64decode(item["path"]))
    payload = json.dumps(entries, sort_keys=True, separators=(",", ":")).encode("ascii")
    return hashlib.sha256(payload).hexdigest()


def _snapshot(
    path, source_kind, root_info, records, manifest_data, total_bytes,
    *, payload_info=None, manifest_identity=None,
):
    return FolderCardBackupSnapshot(
        source_path=str(path),
        source_kind=source_kind,
        root_identity=(root_info.st_dev, root_info.st_ino),
        payload_identity=(
            (payload_info.st_dev, payload_info.st_ino) if payload_info is not None else None
        ),
        manifest_identity=manifest_identity,
        manifest_sha256=hashlib.sha256(manifest_data).hexdigest(),
        entry_identity_sha256=_identity_fingerprint(records),
        entry_count=len(records),
        total_bytes=total_bytes,
    )


def _validate_destination(source_resolved, destination_path):
    try:
        parent_resolved = _check_plain_ancestors(destination_path.parent)
    except OSError as exc:
        raise FolderCardBackupError(f"Destination parent is unavailable: {exc}") from exc
    final_path = parent_resolved / destination_path.name
    try:
        final_path.relative_to(source_resolved)
    except ValueError:
        pass
    else:
        raise FolderCardBackupError("The destination must not be inside the source tree.")
    if final_path.exists() or final_path.is_symlink():
        raise FolderCardBackupError("The destination already exists; it will not be replaced.")
    if not destination_path.name or destination_path.name in (".", ".."):
        raise FolderCardBackupError("The destination must name a new directory.")
    return parent_resolved, final_path


_WIN_READ_CONTROL = 0x00020000
_WIN_DACL_SECURITY_INFORMATION = 0x00000004
_WIN_FILE_ATTRIBUTE_REPARSE_POINT = 0x00000400
_WIN_BACKUP_API = None


def _win_identity(path):
    info = os.stat(path, follow_symlinks=False)
    handle, native_identity, _attributes = _win_open(
        path,
        directory=stat.S_ISDIR(info.st_mode),
        access=_windows.FILE_READ_ATTRIBUTES,
    )
    try:
        volume, file_id = native_identity
    finally:
        _windows.kernel32.CloseHandle(handle)
    return volume, int.from_bytes(file_id, "big")


def _win_open(path, *, directory=False, access=None):
    flags = _windows.FILE_FLAG_OPEN_REPARSE_POINT
    if directory:
        flags |= _windows.FILE_FLAG_BACKUP_SEMANTICS
    handle = _windows.open_path(
        path,
        access=access or (_windows.GENERIC_READ | _WIN_READ_CONTROL
                          | _windows.FILE_READ_ATTRIBUTES),
        share=_windows.FILE_SHARE_READ,
        flags=flags,
    )
    try:
        identity, attributes = _windows.identity(handle)
        if attributes & _WIN_FILE_ATTRIBUTE_REPARSE_POINT:
            raise FolderCardBackupError(
                f"Reparse points are not supported: {path}"
            )
        if bool(attributes & _windows.FILE_ATTRIBUTE_DIRECTORY) != directory:
            raise FolderCardBackupError(f"Unexpected file type: {path}")
        return handle, identity, attributes
    except BaseException:
        _windows.kernel32.CloseHandle(handle)
        raise


def _win_open_relative(parent_handle, name, *, directory=False, pinned_stage=None):
    try:
        _validate_name(name)
    except FolderCardTransactionError as exc:
        raise FolderCardBackupError(f"Unsafe Windows filename is not supported: {name!r}") from exc
    options = (
        _windows.FILE_OPEN_REPARSE_POINT
        | _windows.FILE_SYNCHRONOUS_IO_NONALERT
        | _windows.FILE_OPEN_FOR_BACKUP_INTENT
        | (_windows.FILE_DIRECTORY_FILE if directory else _windows.FILE_NON_DIRECTORY_FILE)
    )
    share = _windows.FILE_SHARE_READ
    if pinned_stage is not None:
        # Only the restore root has a retained write/DELETE handle. That handle
        # still denies delete sharing, so another process cannot rename it.
        share |= _windows.FILE_SHARE_WRITE | 0x00000004  # FILE_SHARE_DELETE
    handle = _windows.create_relative(
        parent_handle,
        name,
        _windows.GENERIC_READ | _WIN_READ_CONTROL | _windows.FILE_READ_ATTRIBUTES,
        share,
        _windows.FILE_OPEN,
        options,
    )
    try:
        identity, attributes = _windows.identity(handle)
        if pinned_stage is not None and identity != _WindowsBackend.identity(pinned_stage):
            raise FolderCardBackupError("Restore staging identity changed during traversal.")
        if attributes & _WIN_FILE_ATTRIBUTE_REPARSE_POINT:
            raise FolderCardBackupError(f"Reparse points are not supported: {name}")
        if bool(attributes & _windows.FILE_ATTRIBUTE_DIRECTORY) != directory:
            raise FolderCardBackupError(f"Unexpected file type: {name}")
        return handle, identity, attributes
    except BaseException:
        _windows.kernel32.CloseHandle(handle)
        raise


def _win_read_hash(handle, *, cancel=None):
    digest = hashlib.sha256()
    total = 0
    while True:
        _cancelled(cancel)
        buffer = ctypes.create_string_buffer(_CHUNK_SIZE)
        count = ctypes.c_uint32()
        if not _windows.kernel32.ReadFile(
            handle, buffer, len(buffer), ctypes.byref(count), None
        ):
            _windows._raise_last_error()
        if not count.value:
            break
        digest.update(buffer.raw[:count.value])
        total += count.value
    return digest.hexdigest(), total


def _win_backup_api():
    global _WIN_BACKUP_API
    if _WIN_BACKUP_API is None:
        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        backup_read = kernel32.BackupRead
        backup_read.argtypes = [
            ctypes.c_void_p, ctypes.c_void_p, ctypes.c_uint32,
            ctypes.POINTER(ctypes.c_uint32), ctypes.c_int, ctypes.c_int,
            ctypes.POINTER(ctypes.c_void_p),
        ]
        backup_read.restype = ctypes.c_int
        advapi32 = ctypes.WinDLL("advapi32", use_last_error=True)
        get_security_info = advapi32.GetSecurityInfo
        get_security_info.argtypes = [
            ctypes.c_void_p, ctypes.c_int, ctypes.c_uint32,
            ctypes.c_void_p, ctypes.c_void_p, ctypes.c_void_p,
            ctypes.c_void_p, ctypes.POINTER(ctypes.c_void_p),
        ]
        get_security_info.restype = ctypes.c_uint32
        get_security_descriptor_length = advapi32.GetSecurityDescriptorLength
        get_security_descriptor_length.argtypes = [ctypes.c_void_p]
        get_security_descriptor_length.restype = ctypes.c_uint32
        kernel32.LocalFree.argtypes = [ctypes.c_void_p]
        kernel32.LocalFree.restype = ctypes.c_void_p
        _WIN_BACKUP_API = (
            kernel32, backup_read, get_security_info,
            get_security_descriptor_length,
        )
    return _WIN_BACKUP_API


def _win_stream_digest(handle, *, cancel=None):
    _kernel32, backup_read, _get_security_info, _get_length = _win_backup_api()
    context = ctypes.c_void_p()
    digest = hashlib.sha256()
    try:
        while True:
            _cancelled(cancel)
            buffer = ctypes.create_string_buffer(_CHUNK_SIZE)
            count = ctypes.c_uint32()
            if not backup_read(
                handle, buffer, len(buffer), ctypes.byref(count),
                False, False, ctypes.byref(context),
            ):
                _windows._raise_last_error()
            if not count.value:
                break
            digest.update(buffer.raw[:count.value])
    finally:
        count = ctypes.c_uint32()
        if context.value:
            backup_read(
                handle, None, 0, ctypes.byref(count),
                True, False, ctypes.byref(context),
            )
    return digest.hexdigest()


def _win_dacl_digest(handle):
    kernel32, _backup_read, get_security_info, get_length = _win_backup_api()
    descriptor = ctypes.c_void_p()
    status = get_security_info(
        handle, 1, _WIN_DACL_SECURITY_INFORMATION,
        None, None, None, None, ctypes.byref(descriptor),
    )
    if status:
        raise OSError(status, "Could not read the NTFS DACL.")
    try:
        length = get_length(descriptor)
        if not length or length > _MAX_MANIFEST_BYTES:
            raise FolderCardBackupError("The NTFS DACL has an unsafe descriptor size.")
        data = ctypes.string_at(descriptor, length)
        return hashlib.sha256(data).hexdigest()
    finally:
        kernel32.LocalFree(descriptor)


def _win_stat_identity(info):
    return (
        info.st_dev, info.st_ino, info.st_mode, info.st_size,
        info.st_mtime_ns, info.st_ctime_ns, info.st_nlink,
    )


def _win_check_case_collisions(names):
    seen = set()
    for name in names:
        folded = name.casefold()
        if folded in seen:
            raise FolderCardBackupError(
                "Case-insensitive Windows filename collision is unsupported."
            )
        seen.add(folded)


def _win_read_small_file(path, limit):
    parent = _WindowsBackend().open_directory(Path(path).parent)
    try:
        handle, _identity, _attributes = _win_open_relative(
            parent.value, Path(path).name, directory=False
        )
    finally:
        parent.close()
    try:
        data = bytearray()
        while len(data) <= limit:
            buffer = ctypes.create_string_buffer(min(_CHUNK_SIZE, limit + 1 - len(data)))
            count = ctypes.c_uint32()
            if not _windows.kernel32.ReadFile(
                handle, buffer, len(buffer), ctypes.byref(count), None
            ):
                _windows._raise_last_error()
            if not count.value:
                break
            data.extend(buffer.raw[:count.value])
        if len(data) > limit:
            raise FolderCardBackupError(f"File exceeds the safe limit: {path}")
        return bytes(data)
    finally:
        _windows.kernel32.CloseHandle(handle)


def _win_validate_card(path):
    marker = Path(path) / "_pcsx2_superblock"
    try:
        marker_info = os.stat(marker, follow_symlinks=False)
    except OSError as exc:
        raise FolderCardBackupError(
            "The source is not a recognized PCSX2 folder card."
        ) from exc
    if (not stat.S_ISREG(marker_info.st_mode)
            or marker_info.st_nlink != 1
            or getattr(marker_info, "st_file_attributes", 0)
            & _WIN_FILE_ATTRIBUTE_REPARSE_POINT):
        raise FolderCardBackupError("The PCSX2 superblock is not a plain file.")
    data = _win_read_small_file(marker, 8192)
    if not data:
        names = sorted(entry.name for entry in os.scandir(path))
        if names != ["_pcsx2_superblock"]:
            raise FolderCardBackupError(
                "Only PCSX2's marker-only empty folder is accepted as unformatted."
            )
        return
    try:
        from .memory_card_folder import _superblock_geometry

        _superblock_geometry(data)
    except Exception as exc:
        raise FolderCardBackupError(
            f"The source does not contain a valid PCSX2 folder-card superblock: {exc}"
        ) from exc


def _win_walk(path, *, cancel=None, progress=None, completed=0, total=0,
              parent=None, pinned_stage=None):
    records = []
    root_path = Path(path)

    def visit(parent_handle, name, current, parts):
        nonlocal completed
        _cancelled(cancel)
        try:
            before = os.stat(current, follow_symlinks=False)
        except OSError as exc:
            raise FolderCardBackupError(f"Could not inspect source entry {current}: {exc}") from exc
        is_directory = stat.S_ISDIR(before.st_mode)
        if not (is_directory or stat.S_ISREG(before.st_mode)):
            raise FolderCardBackupError(f"Unsupported source entry: {current}")
        if (getattr(before, "st_file_attributes", 0) & _WIN_FILE_ATTRIBUTE_REPARSE_POINT):
            raise FolderCardBackupError(f"Reparse points are not supported: {current}")
        if not is_directory and before.st_nlink != 1:
            raise FolderCardBackupError(f"Hard-linked files are not supported: {current}")
        if len(records) >= _MAX_ENTRIES or len(parts) > _MAX_DEPTH:
            raise FolderCardBackupError("The folder-card tree exceeds a safe size limit.")
        relative = _path_bytes(parts)
        if len(relative) > _MAX_RELATIVE_PATH_BYTES:
            raise FolderCardBackupError("A source path exceeds the safe manifest limit.")
        def open_entry():
            return _win_open_relative(
                parent_handle, name, directory=is_directory,
                pinned_stage=None if parts else pinned_stage,
            )

        handle, native_identity, attributes = open_entry()
        try:
            if is_directory:
                content_digest = None
                size = 0
            else:
                content_digest, size = _win_read_hash(handle, cancel=cancel)
                if size != before.st_size:
                    raise FolderCardBackupError(f"File size changed while hashing: {current}")
            stream_handle, stream_identity, _stream_attributes = open_entry()
            try:
                if stream_identity != native_identity:
                    raise FolderCardBackupError(f"Source identity changed: {current}")
                stream_digest = _win_stream_digest(stream_handle, cancel=cancel)
            finally:
                _windows.kernel32.CloseHandle(stream_handle)
            dacl_handle, dacl_identity, _dacl_attributes = open_entry()
            try:
                if dacl_identity != native_identity:
                    raise FolderCardBackupError(f"Source identity changed: {current}")
                dacl_digest = _win_dacl_digest(dacl_handle)
            finally:
                _windows.kernel32.CloseHandle(dacl_handle)
            records.append({
                "parts": parts,
                "kind": "directory" if is_directory else "file",
                "info": before,
                "identity": native_identity,
                "attributes": attributes,
                "content_sha256": content_digest,
                "stream_sha256": stream_digest,
                "dacl_sha256": dacl_digest,
            })
            if not is_directory:
                completed += size
                _notify(progress, completed, total, os.fsdecode(relative))
            else:
                try:
                    with os.scandir(current) as entries:
                        children = sorted(
                            (entry.name for entry in entries), key=os.fsencode
                        )
                except OSError as exc:
                    raise FolderCardBackupError(
                        f"Could not enumerate directory {current}: {exc}"
                    ) from exc
                _win_check_case_collisions(children)
                for child_name in children:
                    if (child_name in (".", "..") or "/" in child_name
                            or "\\" in child_name or "\x00" in child_name):
                        raise FolderCardBackupError(
                            "The source contains an invalid path component."
                        )
                    visit(handle, child_name, current / child_name, parts + (child_name,))
            after = os.stat(current, follow_symlinks=False)
            if (_win_stat_identity(before) != _win_stat_identity(after)
                    or _windows.identity(handle) != (native_identity, attributes)):
                raise FolderCardBackupError(
                    f"Source entry changed while being verified: {current}"
                )
        finally:
            _windows.kernel32.CloseHandle(handle)

    if parent is None:
        with _WindowsBackend().open_directory(root_path.parent) as opened:
            visit(opened.value, root_path.name, root_path, ())
    else:
        if (parent.path != root_path.parent or _WindowsBackend.identity(parent) != parent.identity
                or _win_identity(root_path.parent) != (
                    parent.identity[0], int.from_bytes(parent.identity[1], "big")
                )):
            raise FolderCardBackupError("Traversal parent identity changed.")
        visit(parent.value, root_path.name, root_path, ())
    return records, completed


def _win_manifest(records):
    entries = []
    total_bytes = 0
    for record in records:
        info = record["info"]
        item = {
            "path": _manifest_path(record["parts"]),
            "type": record["kind"],
            "mode": _mode(info),
            "mtime_ns": info.st_mtime_ns,
            "native_stream_sha256": record["stream_sha256"],
            "dacl_sha256": record["dacl_sha256"],
            "file_attributes": record["attributes"],
        }
        if record["kind"] == "file":
            item["size"] = info.st_size
            item["sha256"] = record["content_sha256"]
            total_bytes += info.st_size
        entries.append(item)
    entries.sort(key=lambda item: base64.b64decode(item["path"]))
    data = json.dumps(
        {"format": "ps2-folder-card-backup", "version": 1, "entries": entries},
        sort_keys=True, separators=(",", ":"), ensure_ascii=True,
    ).encode("ascii")
    if len(data) > _MAX_MANIFEST_BYTES:
        raise FolderCardBackupError("The backup manifest exceeds the safe size limit.")
    return data, total_bytes


def _win_identity_fingerprint(records):
    values = []
    for record in records:
        values.append({
            "path": _manifest_path(record["parts"]),
            "type": record["kind"],
            "identity": list(_win_stat_identity(record["info"])),
            "file_id": [
                record["identity"][0], record["identity"][1].hex(),
            ],
            "native_stream_sha256": record["stream_sha256"],
            "dacl_sha256": record["dacl_sha256"],
        })
    values.sort(key=lambda item: base64.b64decode(item["path"]))
    payload = json.dumps(values, sort_keys=True, separators=(",", ":")).encode("ascii")
    return hashlib.sha256(payload).hexdigest()


def _win_snapshot(path, kind, records, manifest_data, total_bytes, *,
                  payload_path=None, manifest_path=None):
    payload_identity = _win_identity(payload_path) if payload_path is not None else None
    manifest_identity = None
    if manifest_path is not None:
        info = os.stat(manifest_path, follow_symlinks=False)
        manifest_identity = _win_stat_identity(info)
    return FolderCardBackupSnapshot(
        source_path=str(path),
        source_kind=kind,
        root_identity=_win_identity(path),
        payload_identity=payload_identity,
        manifest_identity=manifest_identity,
        manifest_sha256=hashlib.sha256(manifest_data).hexdigest(),
        entry_identity_sha256=_win_identity_fingerprint(records),
        entry_count=len(records),
        total_bytes=total_bytes,
    )


def _win_preview_card(source, *, progress=None, cancel=None):
    source_path = _check_plain_ancestors(source)
    _check_backend(source_path, source_path.parent)
    _win_validate_card(source_path)
    records, completed = _win_walk(source_path, progress=progress, cancel=cancel)
    data, total = _win_manifest(records)
    if completed != total:
        raise FolderCardBackupError("Source byte count changed during preview.")
    return _win_snapshot(source_path, "folder-card", records, data, total)


def _win_read_manifest(bundle_path):
    manifest_path = bundle_path / _MANIFEST_NAME
    try:
        info = os.stat(manifest_path, follow_symlinks=False)
    except OSError as exc:
        raise FolderCardBackupError(f"Could not inspect backup manifest: {exc}") from exc
    if (not stat.S_ISREG(info.st_mode) or info.st_nlink != 1
            or getattr(info, "st_file_attributes", 0) & _WIN_FILE_ATTRIBUTE_REPARSE_POINT):
        raise FolderCardBackupError("The backup manifest is not a plain file.")
    data = _win_read_small_file(manifest_path, _MAX_MANIFEST_BYTES)
    if _win_stat_identity(os.stat(manifest_path, follow_symlinks=False)) != _win_stat_identity(info):
        raise FolderCardBackupError("The backup manifest changed while being read.")
    try:
        manifest = json.loads(data.decode("ascii"))
    except (UnicodeError, json.JSONDecodeError) as exc:
        raise FolderCardBackupError("The backup manifest is malformed.") from exc
    if (not isinstance(manifest, dict)
            or manifest.get("format") != "ps2-folder-card-backup"
            or manifest.get("version") != 1):
        raise FolderCardBackupError("The backup manifest format is unsupported.")
    return data, _win_stat_identity(info)


def _win_preview_restore(backup, *, progress=None, cancel=None):
    bundle_path = _check_plain_ancestors(backup)
    _check_backend(bundle_path, bundle_path.parent)
    card_path = bundle_path / _CARD_NAME
    try:
        with os.scandir(bundle_path) as entries:
            names = sorted(entry.name for entry in entries)
    except OSError as exc:
        raise FolderCardBackupError(f"Could not enumerate the backup bundle: {exc}") from exc
    if names != [_CARD_NAME, _MANIFEST_NAME]:
        raise FolderCardBackupError("The backup bundle has unexpected or missing entries.")
    data, manifest_identity = _win_read_manifest(bundle_path)
    _win_validate_card(card_path)
    records, completed = _win_walk(card_path, progress=progress, cancel=cancel)
    actual, total = _win_manifest(records)
    if actual != data or completed != total:
        raise FolderCardBackupError(
            "The backup payload does not match its native metadata manifest."
        )
    snapshot = _win_snapshot(
        bundle_path, "backup-bundle", records, data, total,
        payload_path=card_path, manifest_path=bundle_path / _MANIFEST_NAME,
    )
    if snapshot.manifest_identity != manifest_identity:
        raise FolderCardBackupError("The backup manifest identity changed during preview.")
    return snapshot


def _win_robocopy(
    source, destination, *, progress=None, cancel=None, total=0,
    destination_identity=None,
):
    if os.path.lexists(destination):
        if destination_identity is None:
            raise FolderCardBackupError(f"Staging card path already exists: {destination}")
        info = os.stat(destination, follow_symlinks=False)
        if (
            not stat.S_ISDIR(info.st_mode)
            or getattr(info, "st_file_attributes", 0) & _WIN_FILE_ATTRIBUTE_REPARSE_POINT
            or _win_identity(destination) != destination_identity
        ):
            raise FolderCardBackupError(
                f"Staging card directory identity changed: {destination}"
            )
        with os.scandir(destination) as entries:
            if next(entries, None) is not None:
                raise FolderCardBackupError(
                    f"Staging card directory is not empty: {destination}"
                )
    elif destination_identity is not None:
        raise FolderCardBackupError(f"Staging card directory disappeared: {destination}")
    system_root = os.environ.get("SystemRoot")
    if not system_root:
        raise FolderCardBackupError("Windows SystemRoot is unavailable; safe copy cannot start.")
    robocopy = Path(system_root) / "System32" / "robocopy.exe"
    try:
        robocopy_info = os.stat(robocopy, follow_symlinks=False)
    except OSError as exc:
        raise FolderCardBackupError(f"Windows Robocopy is unavailable: {exc}") from exc
    if (not stat.S_ISREG(robocopy_info.st_mode)
            or getattr(robocopy_info, "st_file_attributes", 0)
            & _WIN_FILE_ATTRIBUTE_REPARSE_POINT):
        raise FolderCardBackupError("Windows Robocopy is not a plain system executable.")
    command = [
        os.fspath(robocopy), os.fspath(source), os.fspath(destination),
        "/E", "/COPY:DATS", "/DCOPY:DAT", "/XJ", "/SL", "/R:0", "/W:0",
        "/NFL", "/NDL", "/NJH", "/NJS", "/NP",
    ]
    _notify(progress, 0, total, "Copying native folder-card tree")
    try:
        process = subprocess.Popen(
            command, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        )
    except OSError as exc:
        raise FolderCardBackupError(f"Could not start Windows Robocopy: {exc}") from exc
    while process.poll() is None:
        if cancel is not None and cancel():
            process.terminate()
            try:
                process.wait(timeout=5)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait()
            raise FolderCardBackupCancelled(
                f"Folder-card operation cancelled; staging was retained at {destination.parent}."
            )
        time.sleep(0.05)
    if process.returncode >= 8:
        raise FolderCardBackupError(
            f"Robocopy failed with exit code {process.returncode}; "
            f"staging was retained at {destination.parent}."
        )
    if (
        destination_identity is not None
        and _win_identity(destination) != destination_identity
    ):
        raise FolderCardBackupError(
            f"Staging card directory identity changed during copy: {destination}"
        )
    _notify(progress, total, total, "Verified copy staged")


def _win_stage(parent, destination_name, *, moveable=True):
    backend = _WindowsBackend()
    parent_handle = backend.open_directory(parent)
    stage_handle = None
    try:
        parent_identity = backend.identity(parent_handle)
        name = f".{destination_name}.staging-{secrets.token_hex(12)}"
        stage_handle = backend.create_directory_exclusive(
            parent_handle, name, moveable=moveable
        )
        stage_identity = backend.identity(stage_handle)
        return (
            backend, parent_handle, parent_identity, parent / name,
            stage_identity, stage_handle,
        )
    except BaseException:
        if stage_handle is not None:
            stage_handle.close()
        parent_handle.close()
        raise


def _win_publish(stage_path, final_path, backend, parent_handle,
                 parent_identity, stage_identity, *, cancel=None,
                 on_published=None, source_handle=None):
    if backend.identity(parent_handle) != parent_identity:
        raise FolderCardBackupError("Destination parent changed before publication.")
    if _win_identity(final_path.parent) != (
        parent_identity[0], int.from_bytes(parent_identity[1], "big")
    ):
        raise FolderCardBackupError("Destination parent path identity changed.")
    _cancelled(cancel)
    if source_handle is None:
        backend.move_noreplace(
            stage_path, parent_handle, final_path.name, stage_identity
        )
    else:
        backend.move_handle_noreplace(
            source_handle, parent_handle, final_path.name, stage_identity
        )
    if on_published is not None:
        on_published()
    if not backend.flush_directory(parent_handle):
        raise FolderCardBackupError(
            f"Output may be published but Windows directory durability is uncertain: {final_path}"
        )


def _win_backup_folder_card(source, destination, *, expected_snapshot, progress, cancel):
    source_path = _check_plain_ancestors(source)
    destination_path = Path(destination)
    parent_path, final_path = _validate_destination(source_path, destination_path)
    _check_backend(source_path, parent_path)
    snapshot = _win_preview_card(source_path, cancel=cancel)
    if snapshot != expected_snapshot:
        raise FolderCardBackupError(
            "Folder card changed since preview; review it again before backup."
        )
    source_records, completed = _win_walk(source_path, cancel=cancel)
    manifest_data, total = _win_manifest(source_records)
    if (completed != total or _win_snapshot(
            source_path, "folder-card", source_records, manifest_data, total
    ) != snapshot):
        raise FolderCardBackupError("Folder card changed before staging began.")

    (
        backend, parent_handle, parent_identity, stage_path,
        stage_identity, stage_handle,
    ) = _win_stage(parent_path, final_path.name)
    published = False
    card_handle = None
    try:
        if backend.identity(stage_handle) != stage_identity:
            raise FolderCardBackupError("Backup staging identity changed before copy.")
        card_handle = backend.create_directory_exclusive(stage_handle, _CARD_NAME)
        card_identity = backend.identity(card_handle)
        _win_robocopy(
            source_path, stage_path / _CARD_NAME, progress=progress, cancel=cancel,
            total=total,
            destination_identity=(
                card_identity[0], int.from_bytes(card_identity[1], "big")
            ),
        )
        current_source, source_bytes = _win_walk(source_path, cancel=cancel)
        current_data, current_total = _win_manifest(current_source)
        if (
            current_data != manifest_data
            or source_bytes != total
            or current_total != total
            or _win_snapshot(
                source_path, "folder-card", current_source, current_data, current_total
            ) != snapshot
        ):
            raise FolderCardBackupError(
                f"Source changed during backup; staging was retained at {stage_path}."
            )
        card_handle.close()
        card_handle = None
        copied_records, copied_bytes = _win_walk(
            stage_path / _CARD_NAME, cancel=cancel, parent=stage_handle
        )
        if copied_records[0]["identity"] != card_identity:
            raise FolderCardBackupError("Staged card identity changed before verification.")
        if _win_manifest(copied_records)[0] != manifest_data or copied_bytes != total:
            raise FolderCardBackupError(
                f"Staged backup failed NTFS metadata or content verification: {stage_path}"
            )
        manifest_path = stage_path / _MANIFEST_NAME
        with open(manifest_path, "xb") as stream:
            stream.write(manifest_data)
            stream.flush()
            os.fsync(stream.fileno())
        if _win_identity(stage_path) != (
            stage_identity[0], int.from_bytes(stage_identity[1], "big")
        ):
            raise FolderCardBackupError("Backup staging identity changed before publication.")
        _cancelled(cancel)
        def mark_published():
            nonlocal stage_path, published
            stage_path = final_path
            published = True

        _win_publish(
            stage_path, final_path, backend, parent_handle,
            parent_identity, stage_identity, cancel=cancel,
            on_published=mark_published, source_handle=stage_handle,
        )
        stage_handle.close()
        verified = _win_preview_restore(final_path, cancel=cancel)
        if verified.root_identity != (stage_identity[0], int.from_bytes(stage_identity[1], "big")):
            raise FolderCardBackupError("Published backup identity changed.")
        if verified.manifest_sha256 != snapshot.manifest_sha256:
            raise FolderCardBackupError(
                f"Published backup is uncertain; preserve it for review: {final_path}"
            )
        return FolderCardBackupResult(
            bundle_path=str(final_path),
            card_path=str(final_path / _CARD_NAME),
            manifest_path=str(final_path / _MANIFEST_NAME),
            entry_count=len(source_records),
            total_bytes=total,
            manifest_sha256=snapshot.manifest_sha256,
        )
    except FolderCardBackupCancelled as exc:
        raise FolderCardBackupCancelled(
            f"{exc} Staging was retained at {stage_path}."
        ) from exc
    except BaseException as exc:
        if not isinstance(exc, Exception):
            raise
        location = (
            f"Published output may require inspection at {final_path}."
            if published else f"Staging was retained at {stage_path}."
        )
        raise FolderCardBackupError(f"Folder-card backup failed: {exc}. {location}") from exc
    finally:
        if card_handle is not None:
            card_handle.close()
        stage_handle.close()
        parent_handle.close()


def _win_restore_folder_card(backup, destination, *, expected_snapshot, progress, cancel):
    bundle_path = _check_plain_ancestors(backup)
    destination_path = Path(destination)
    parent_path, final_path = _validate_destination(bundle_path, destination_path)
    _check_backend(bundle_path, parent_path)
    snapshot = _win_preview_restore(bundle_path, cancel=cancel)
    if snapshot != expected_snapshot:
        raise FolderCardBackupError(
            "Backup changed since preview; review it again before restore."
        )
    expected_records, total = _win_walk(bundle_path / _CARD_NAME, cancel=cancel)
    expected_manifest, _ = _win_manifest(expected_records)
    if _win_snapshot(
        bundle_path, "backup-bundle", expected_records, expected_manifest,
        total, payload_path=bundle_path / _CARD_NAME,
        manifest_path=bundle_path / _MANIFEST_NAME,
    ) != snapshot:
        raise FolderCardBackupError("Backup payload changed while restore staging began.")
    (
        backend, parent_handle, parent_identity, stage_path,
        stage_identity, stage_handle,
    ) = _win_stage(parent_path, final_path.name, moveable=False)
    published = False
    try:
        if backend.identity(stage_handle) != stage_identity:
            raise FolderCardBackupError("Restore staging identity changed before copy.")
        _win_robocopy(
            bundle_path / _CARD_NAME, stage_path, progress=progress, cancel=cancel,
            total=total,
            destination_identity=(
                stage_identity[0], int.from_bytes(stage_identity[1], "big")
            ),
        )
        restored_records, restored_bytes = _win_walk(
            stage_path, cancel=cancel, parent=parent_handle, pinned_stage=stage_handle
        )
        restored_manifest = _win_manifest(restored_records)[0]
        if (restored_manifest != expected_manifest
                or restored_bytes != total):
            expected_entries = json.loads(expected_manifest)["entries"]
            restored_entries = json.loads(restored_manifest)["entries"]
            difference = f"byte totals {restored_bytes}/{total}"
            if len(expected_entries) != len(restored_entries):
                difference = f"entry totals {len(restored_entries)}/{len(expected_entries)}"
            else:
                for expected_entry, restored_entry in zip(expected_entries, restored_entries):
                    if expected_entry != restored_entry:
                        difference = "; ".join(
                            f"{key}: {restored_entry.get(key)!r} (expected {value!r})"
                            for key, value in expected_entry.items()
                            if restored_entry.get(key) != value
                        )
                        difference = f"entry {expected_entry['path']!r}: {difference}"
                        break
            raise FolderCardBackupError(
                f"Restored staging failed NTFS metadata or content verification: "
                f"{stage_path} ({difference})"
            )
        if _win_preview_restore(bundle_path, cancel=cancel) != snapshot:
            raise FolderCardBackupError(
                f"Backup changed during restore; staging was retained at {stage_path}."
            )
        _cancelled(cancel)
        def mark_published():
            nonlocal stage_path, published
            stage_path = final_path
            published = True

        # Robocopy cannot open a destination with a retained DELETE handle.
        # Keep the non-delete pin through verification, then let publication
        # acquire its identity-checked, exclusive rename handle.
        stage_handle.close()
        _win_publish(
            stage_path, final_path, backend, parent_handle,
            parent_identity, stage_identity, cancel=cancel,
            on_published=mark_published,
        )
        final_records, final_bytes = _win_walk(
            final_path, cancel=cancel, parent=parent_handle
        )
        if (final_records[0]["identity"] != stage_identity
                or _win_manifest(final_records)[0] != expected_manifest
                or final_bytes != total):
            raise FolderCardBackupError(
                f"Restored card is uncertain; preserve it for review: {final_path}"
            )
        return FolderCardRestoreResult(
            destination_path=str(final_path),
            entry_count=len(final_records),
            total_bytes=total,
            manifest_sha256=snapshot.manifest_sha256,
        )
    except FolderCardBackupCancelled as exc:
        raise FolderCardBackupCancelled(
            f"{exc} Staging was retained at {stage_path}."
        ) from exc
    except BaseException as exc:
        if not isinstance(exc, Exception):
            raise
        location = (
            f"Published card may require inspection at {final_path}."
            if published else f"Staging was retained at {stage_path}."
        )
        raise FolderCardBackupError(f"Folder-card restore failed: {exc}. {location}") from exc
    finally:
        stage_handle.close()
        parent_handle.close()


def _check_backend(source, parent):
    supported, reason = folder_card_write_support(source)
    if not supported:
        raise FolderCardBackupError(f"Folder-card backup is unavailable: {reason}")
    supported, reason = folder_card_write_support(parent)
    if not supported:
        raise FolderCardBackupError(f"Backup destination is unavailable: {reason}")
    if os.name == "nt":
        return
    if not sys.platform.startswith("linux"):
        raise FolderCardBackupError("No verified whole-folder backup backend exists for this platform.")


def _new_stage(parent_fd, parent_path, destination_name):
    name = f".{destination_name}.staging-{secrets.token_hex(12)}"
    os.mkdir(name, 0o700, dir_fd=parent_fd)
    path = parent_path / name
    try:
        fd = os.open(
            name,
            os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | getattr(os, "O_NOFOLLOW", 0),
            dir_fd=parent_fd,
        )
    except OSError as exc:
        raise FolderCardBackupError(
            f"Exclusive staging may exist at {path}; inspect it before retrying: {exc}"
        ) from exc
    return path, fd


def _publish_stage(
    stage_path, final_path, parent_fd, backend,
    *, expected_stage_identity, expected_parent_identity, cancel=None,
    on_published=None,
):
    parent_path = final_path.parent
    if backend.identity(parent_fd) != expected_parent_identity:
        raise FolderCardBackupError("Destination parent handle identity changed.")
    _check_plain_ancestors(parent_path)
    if backend.path_identity(parent_path) != expected_parent_identity:
        raise FolderCardBackupError("Destination parent path identity changed.")
    if backend.path_identity(stage_path) != expected_stage_identity:
        raise FolderCardBackupError("Verified staging directory identity changed.")
    _cancelled(cancel)
    parent_handle = _directory_handle(parent_fd)
    backend.move_noreplace(
        stage_path, parent_handle, final_path.name, expected_stage_identity
    )
    if on_published is not None:
        on_published()
    backend.flush_directory(parent_handle)
    final_identity = backend.path_identity(final_path)
    if final_identity != expected_stage_identity:
        raise FolderCardBackupError(
            "Published directory identity changed; output was retained for review."
        )
    if (
        backend.identity(parent_fd) != expected_parent_identity
        or backend.path_identity(parent_path) != expected_parent_identity
    ):
        raise FolderCardBackupError(
            "Destination parent changed during publication; output was retained for review."
        )
    _check_plain_ancestors(parent_path)
    return expected_stage_identity


def _verify_pinned_manifest(directory_fd, manifest_fd, expected_identity, expected_data):
    try:
        opened = os.fstat(manifest_fd)
        named = os.stat(_MANIFEST_NAME, dir_fd=directory_fd, follow_symlinks=False)
        if (
            not stat.S_ISREG(named.st_mode)
            or named.st_nlink != 1
            or _stable_identity(opened) != expected_identity
            or _stable_identity(named) != expected_identity
        ):
            raise FolderCardBackupError(
                "The named manifest identity differs from the verified manifest file."
            )
        check_fd = os.open(
            _MANIFEST_NAME,
            os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0),
            dir_fd=directory_fd,
        )
        try:
            if _stable_identity(os.fstat(check_fd)) != expected_identity:
                raise FolderCardBackupError("The named manifest changed while opening.")
            data = bytearray()
            while len(data) <= _MAX_MANIFEST_BYTES:
                block = os.read(
                    check_fd, min(_CHUNK_SIZE, _MAX_MANIFEST_BYTES + 1 - len(data))
                )
                if not block:
                    break
                data.extend(block)
            if bytes(data) != expected_data:
                raise FolderCardBackupError("The named manifest content changed.")
            if (
                _stable_identity(os.fstat(check_fd)) != expected_identity
                or _stable_identity(os.stat(
                    _MANIFEST_NAME, dir_fd=directory_fd, follow_symlinks=False
                )) != expected_identity
            ):
                raise FolderCardBackupError("The named manifest identity changed during verification.")
        finally:
            os.close(check_fd)
    except OSError as exc:
        raise FolderCardBackupError(f"Could not verify the named manifest: {exc}") from exc


def backup_folder_card(
    source,
    destination,
    *,
    expected_snapshot,
    progress=None,
    cancel=None,
) -> FolderCardBackupResult:
    """Create a new verified bundle containing a whole folder-card tree.

    ``destination`` is the final, non-existent bundle directory. Its parent
    must already exist. The bundle contains ``card/`` (the complete native
    tree) and a deterministic ``manifest.json``. ``progress`` is called as
    ``progress(completed_bytes, total_bytes, relative_path)`` while hashing or
    copying files; ``cancel`` is a callable returning truthy to stop work.
    ``expected_snapshot`` must be the frozen result from
    :func:`preview_folder_card_backup`, obtained before user confirmation.
    Exclusive staging is retained on failure or cancellation for conservative
    recovery; it is never automatically overwritten or removed.
    """
    if not isinstance(expected_snapshot, FolderCardBackupSnapshot):
        raise TypeError("expected_snapshot must come from preview_folder_card_backup")
    if not callable(progress) and progress is not None:
        raise TypeError("progress must be callable or None")
    if not callable(cancel) and cancel is not None:
        raise TypeError("cancel must be callable or None")

    source_path = _check_plain_ancestors(source)
    destination_path = Path(destination)
    parent_resolved, final_path = _validate_destination(source_path, destination_path)
    _check_backend(source_path, parent_resolved)
    if os.name == "nt":
        return _win_backup_folder_card(
            source_path, destination_path, expected_snapshot=expected_snapshot,
            progress=progress, cancel=cancel,
        )

    backend = _LinuxBackend()
    source_fd, source_records, manifest_data, total_bytes = _prepare_source(
        source_path, progress=progress, cancel=cancel
    )
    source_snapshot = _snapshot(
        source_path, "folder-card", os.fstat(source_fd), source_records,
        manifest_data, total_bytes,
    )
    if source_snapshot != expected_snapshot:
        os.close(source_fd)
        raise FolderCardBackupError(
            "Folder card changed since preview; review it again before backup."
        )
    parent_fd = None
    stage_path = None
    published = False
    try:
        parent_fd = os.open(
            parent_resolved,
            os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | getattr(os, "O_NOFOLLOW", 0),
        )
        if not stat.S_ISDIR(os.fstat(parent_fd).st_mode):
            raise FolderCardBackupError("The destination parent is not a plain directory.")
        parent_identity = backend.identity(parent_fd)
        stage_path, stage_fd = _new_stage(
            parent_fd, parent_resolved, destination_path.name
        )
        try:
            os.mkdir(_CARD_NAME, 0o700, dir_fd=stage_fd)
            card_fd = _open_child_directory(stage_fd, _CARD_NAME)
            try:
                card_identity = backend.identity(card_fd)
                _copy_snapshot(
                    source_fd, card_fd, source_records,
                    progress=progress, cancel=cancel,
                )
                _verify_tree(card_fd, source_records, cancel=cancel)

                current_source = []
                _walk_directory(source_fd, (), current_source, cancel=cancel)
                current_source = _hash_snapshot(
                    source_fd, current_source, cancel=cancel
                )
                _check_named_root(source_path, source_fd)
                if not _same_source_snapshot(source_records, current_source):
                    raise FolderCardBackupError(
                        "The source changed during backup; staged data was retained."
                    )

                _write_manifest(stage_fd, manifest_data)
                manifest_fd = os.open(
                    _MANIFEST_NAME,
                    os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0),
                    dir_fd=stage_fd,
                )
                try:
                    manifest_identity = _stable_identity(os.fstat(manifest_fd))
                    if os.read(manifest_fd, len(manifest_data) + 1) != manifest_data:
                        raise FolderCardBackupError("The staged manifest failed verification.")
                    _verify_pinned_manifest(
                        stage_fd, manifest_fd, manifest_identity, manifest_data
                    )
                    _verify_tree(card_fd, source_records, cancel=cancel)
                    os.fsync(card_fd)
                    os.fsync(stage_fd)
                    if backend.identity(card_fd) != card_identity:
                        raise FolderCardBackupError("Verified card staging identity changed.")
                    stage_identity = backend.identity(stage_fd)
                    _check_plain_ancestors(parent_resolved)
                    if (
                        backend.identity(parent_fd) != parent_identity
                        or backend.path_identity(parent_resolved) != parent_identity
                    ):
                        raise FolderCardBackupError("Destination parent changed before publication.")
                    os.fsync(parent_fd)

                    def mark_published():
                        nonlocal stage_path, published
                        stage_path = final_path
                        published = True

                    _publish_stage(
                        stage_path, final_path, parent_fd, backend,
                        expected_stage_identity=stage_identity,
                        expected_parent_identity=parent_identity,
                        cancel=cancel,
                        on_published=mark_published,
                    )
                    if backend.identity(stage_fd) != stage_identity:
                        raise FolderCardBackupError("Published bundle handle identity changed.")
                    if backend.path_identity(final_path / _CARD_NAME) != card_identity:
                        raise FolderCardBackupError("Published card identity changed.")
                    _verify_tree(card_fd, source_records, cancel=cancel)
                    _verify_pinned_manifest(
                        stage_fd, manifest_fd, manifest_identity, manifest_data
                    )
                finally:
                    os.close(manifest_fd)
            finally:
                os.close(card_fd)
        finally:
            os.close(stage_fd)

        current_source = []
        _walk_directory(source_fd, (), current_source, cancel=cancel)
        current_source = _hash_snapshot(source_fd, current_source, cancel=cancel)
        _check_named_root(source_path, source_fd)
        if not _same_source_snapshot(source_records, current_source):
            raise FolderCardBackupError(
                "The source changed before backup completion; published output was retained."
            )
        return FolderCardBackupResult(
            bundle_path=str(final_path),
            card_path=str(final_path / _CARD_NAME),
            manifest_path=str(final_path / _MANIFEST_NAME),
            entry_count=len(source_records),
            total_bytes=total_bytes,
            manifest_sha256=hashlib.sha256(manifest_data).hexdigest(),
        )
    except FolderCardBackupCancelled as exc:
        if stage_path is not None:
            state = "Published output retained" if published else "Staging retained"
            raise FolderCardBackupCancelled(f"{exc} {state} at {stage_path}") from exc
        raise
    except (FolderCardBackupError, FolderCardTransactionError) as exc:
        if stage_path is not None:
            state = "Published output retained" if published else "Staging retained"
            raise FolderCardBackupError(f"{exc} {state} at {stage_path}") from exc
        raise
    except OSError as exc:
        state = "Published output retained" if published else "Staging retained"
        location = f" {state} at {stage_path}." if stage_path is not None else ""
        raise FolderCardBackupError(f"Whole-folder backup failed: {exc}.{location}") from exc
    finally:
        if parent_fd is not None:
            os.close(parent_fd)
        os.close(source_fd)


def restore_folder_card_backup(
    backup,
    destination,
    *,
    expected_snapshot,
    progress=None,
    cancel=None,
) -> FolderCardRestoreResult:
    """Materialize a verified backup as a NEW folder card, never replacing one.

    ``destination`` must not exist and its parent must already exist. The
    backup's manifest and payload are fully checked before exclusive staging;
    the new tree is copied, compared against that snapshot, and published with
    a no-replace rename. ``expected_snapshot`` must come from
    :func:`preview_folder_card_restore`, obtained before confirmation.
    Existing-destination restore is intentionally absent. A matching manifest
    detects accidental corruption only; it does not authenticate a backup
    against coordinated payload-and-manifest tampering.
    """
    if not isinstance(expected_snapshot, FolderCardBackupSnapshot):
        raise TypeError("expected_snapshot must come from preview_folder_card_restore")
    if expected_snapshot.source_kind != "backup-bundle":
        raise FolderCardBackupError("Restore requires a backup-bundle preview snapshot.")
    if not callable(progress) and progress is not None:
        raise TypeError("progress must be callable or None")
    if not callable(cancel) and cancel is not None:
        raise TypeError("cancel must be callable or None")
    if os.name == "nt":
        bundle_path = _check_plain_ancestors(backup)
        destination_path = Path(destination)
        return _win_restore_folder_card(
            bundle_path, destination_path, expected_snapshot=expected_snapshot,
            progress=progress, cancel=cancel,
        )
    bundle_path = _check_plain_ancestors(backup)
    bundle_fd, card_fd, records, manifest_data, manifest_identity, total_bytes, actual_snapshot = (
        _open_backup_bundle(bundle_path, progress=progress, cancel=cancel)
    )
    parent_fd = None
    stage_fd = None
    stage_path = None
    published = False
    try:
        if actual_snapshot != expected_snapshot:
            raise FolderCardBackupError(
                "Backup bundle changed since preview; review it again before restore."
            )
        source_identity = _snapshot(
            bundle_path, "backup-bundle", os.fstat(bundle_fd), records,
            manifest_data, total_bytes, payload_info=os.fstat(card_fd),
            manifest_identity=manifest_identity,
        )
        if source_identity != expected_snapshot:
            raise FolderCardBackupError("Backup bundle identity does not match its preview.")

        destination_path = Path(destination)
        parent_resolved, final_path = _validate_destination(bundle_path, destination_path)
        _check_backend(bundle_path, parent_resolved)
        backend = _LinuxBackend()
        parent_fd = _open_directory_chain(parent_resolved)
        parent_identity = backend.identity(parent_fd)
        stage_path, stage_fd = _new_stage(
            parent_fd, parent_resolved, destination_path.name
        )
        stage_identity = backend.identity(stage_fd)

        _copy_snapshot(
            card_fd, stage_fd, records, progress=progress, cancel=cancel
        )
        _verify_tree(stage_fd, records, cancel=cancel)
        _validate_pcsx2_folder(stage_fd)
        actual_source = []
        _walk_directory(card_fd, (), actual_source, cancel=cancel)
        actual_source = _hash_snapshot(card_fd, actual_source, cancel=cancel)
        _check_named_root(bundle_path, bundle_fd)
        _check_pinned_child_directory(bundle_fd, _CARD_NAME, card_fd)
        checked_manifest, checked_manifest_identity = _read_manifest(bundle_path, bundle_fd)
        current_snapshot = _snapshot(
            bundle_path, "backup-bundle", os.fstat(bundle_fd), actual_source,
            checked_manifest, total_bytes, payload_info=os.fstat(card_fd),
            manifest_identity=checked_manifest_identity,
        )
        if (
            checked_manifest != manifest_data
            or checked_manifest_identity != manifest_identity
            or not _same_source_snapshot(records, actual_source)
            or current_snapshot != expected_snapshot
        ):
            raise FolderCardBackupError(
                "The backup changed during restore; staged output was retained."
            )

        os.fsync(stage_fd)
        _check_plain_ancestors(parent_resolved)
        if (
            backend.identity(parent_fd) != parent_identity
            or backend.path_identity(parent_resolved) != parent_identity
        ):
            raise FolderCardBackupError("Destination parent changed before publication.")
        os.fsync(parent_fd)
        def mark_published():
            nonlocal stage_path, published
            stage_path = final_path
            published = True

        _publish_stage(
            stage_path, final_path, parent_fd, backend,
            expected_stage_identity=stage_identity,
            expected_parent_identity=parent_identity,
            cancel=cancel,
            on_published=mark_published,
        )
        if backend.identity(stage_fd) != stage_identity:
            raise FolderCardBackupError(
                "Published destination identity is uncertain; inspect it before retrying."
            )
        _verify_tree(stage_fd, records, cancel=cancel)
        _validate_pcsx2_folder(stage_fd)

        checked_manifest, checked_manifest_identity = _read_manifest(bundle_path, bundle_fd)
        actual_source = []
        _walk_directory(card_fd, (), actual_source, cancel=cancel)
        actual_source = _hash_snapshot(card_fd, actual_source, cancel=cancel)
        _check_named_root(bundle_path, bundle_fd)
        _check_pinned_child_directory(bundle_fd, _CARD_NAME, card_fd)
        final_snapshot = _snapshot(
            bundle_path, "backup-bundle", os.fstat(bundle_fd), actual_source,
            checked_manifest, total_bytes, payload_info=os.fstat(card_fd),
            manifest_identity=checked_manifest_identity,
        )
        if (
            checked_manifest != manifest_data
            or checked_manifest_identity != manifest_identity
            or not _same_source_snapshot(records, actual_source)
            or final_snapshot != expected_snapshot
        ):
            raise FolderCardBackupError(
                "Backup changed after publication; the new destination was retained "
                "as an uncertain outcome."
            )
        return FolderCardRestoreResult(
            destination_path=str(final_path),
            entry_count=len(records),
            total_bytes=total_bytes,
            manifest_sha256=hashlib.sha256(manifest_data).hexdigest(),
        )
    except FolderCardBackupCancelled as exc:
        location = (
            f" Destination {final_path} may already be published."
            if published else
            f" Staging retained at {stage_path}." if stage_path is not None else ""
        )
        raise FolderCardBackupCancelled(f"{exc}{location}") from exc
    except (FolderCardBackupError, FolderCardTransactionError) as exc:
        if stage_path is not None:
            state = "Published output retained" if published else "Staging retained"
            raise FolderCardBackupError(f"{exc} {state} at {stage_path}") from exc
        raise
    except OSError as exc:
        location = (
            f" Destination {final_path} may already be published."
            if published else
            f" Staging retained at {stage_path}." if stage_path is not None else ""
        )
        raise FolderCardBackupError(
            f"Restore-to-new-folder-card failed: {exc}.{location}"
        ) from exc
    finally:
        if stage_fd is not None:
            os.close(stage_fd)
        if parent_fd is not None:
            os.close(parent_fd)
        os.close(card_fd)
        os.close(bundle_fd)


class _directory_handle:
    """Adapter for the transaction backend's directory-handle protocol."""

    def __init__(self, descriptor):
        self.value = descriptor

    def __enter__(self):
        return self

    def __exit__(self, *_exc):
        return None

