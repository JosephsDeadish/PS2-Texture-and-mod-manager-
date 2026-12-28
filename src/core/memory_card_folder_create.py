"""Create the unformatted folder-card representation used by PCSX2.

PCSX2's FileMcd_CreateNewCard creates a directory containing an empty
``_pcsx2_superblock``. It does not create a formatted filesystem or index.
The guest formats the card; PCSX2 subsequently persists the superblock.
https://github.com/PCSX2/pcsx2/blob/a06903e805d0e83612fc38d035aeb565ff3cd3e3/pcsx2/SIO/Memcard/MemoryCardFile.cpp#L919-L979
https://github.com/PCSX2/pcsx2/blob/a06903e805d0e83612fc38d035aeb565ff3cd3e3/pcsx2/SIO/Memcard/MemoryCardFile.cpp#L1019-L1044
https://github.com/PCSX2/pcsx2/blob/a06903e805d0e83612fc38d035aeb565ff3cd3e3/pcsx2/SIO/Memcard/MemoryCardFolder.cpp#L230-L268
"""

import ctypes
import os
from pathlib import Path
import stat
import sys
import uuid

from src.core.folder_card_fs_transaction import (
    FolderCardTransactionError, _LinuxBackend, _LinuxHandle, _WindowsBackend, _windows,
)


class FolderCardCreationError(Exception):
    """Creation failed or its outcome requires manual inspection."""


def _validate_destination(path):
    dest = Path(path)
    if ".." in dest.parts or not dest.name.endswith(".ps2"):
        raise FolderCardCreationError("Use a single card name ending in lowercase .ps2.")
    name = dest.name
    if (
        name in {".ps2", ".", ".."}
        or name.endswith((".", " "))
        or any(ord(c) < 32 or c in '<>:"/\\|?*' for c in name)
        or name.split(".", 1)[0].upper() in {
            "CON", "PRN", "AUX", "NUL",
            *(f"COM{i}" for i in range(1, 10)), *(f"LPT{i}" for i in range(1, 10)),
        }
    ):
        raise FolderCardCreationError("Invalid or reserved folder-card name.")
    return dest.absolute()


def _open_linux_parent(path):
    # Open every ancestor without following symlinks, retaining the final fd.
    flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
    fd = os.open(path.anchor, flags)
    try:
        for component in path.parts[1:]:
            child = os.open(component, flags, dir_fd=fd)
            os.close(fd)
            fd = child
        return _LinuxHandle(fd)
    except BaseException:
        os.close(fd)
        raise


def _assert_named(backend, path, identity):
    if backend.path_identity(path) != identity:
        raise FolderCardTransactionError("Directory path changed during creation.")


def _assert_empty_marker(backend, directory, marker_identity):
    name = "_pcsx2_superblock"
    if os.name == "nt":
        handle = _windows.create_relative(
            directory.value, name, _windows.FILE_READ_DATA | _windows.FILE_READ_ATTRIBUTES,
            _windows.FILE_SHARE_READ, _windows.FILE_OPEN,
            _windows.FILE_NON_DIRECTORY_FILE | _windows.FILE_SYNCHRONOUS_IO_NONALERT
            | _windows.FILE_OPEN_REPARSE_POINT,
        )
        try:
            identity, attributes = _windows.identity(handle)
            if identity != marker_identity or attributes & _windows.FILE_ATTRIBUTE_REPARSE_POINT:
                raise FolderCardTransactionError("New card marker changed externally.")
            buffer = ctypes.create_string_buffer(1)
            count = ctypes.c_uint32()
            if not _windows.kernel32.ReadFile(handle, buffer, 1, ctypes.byref(count), None):
                _windows._raise_last_error()
            if count.value:
                raise FolderCardTransactionError("New card marker changed externally.")
        finally:
            _windows.kernel32.CloseHandle(handle)
    else:
        fd = backend._open_child(directory.value, name, os.O_RDONLY)
        try:
            opened = os.fstat(fd)
            named = os.stat(name, dir_fd=directory.value, follow_symlinks=False)
            if (
                not stat.S_ISREG(opened.st_mode)
                or (opened.st_dev, opened.st_ino) != marker_identity
                or (named.st_dev, named.st_ino) != marker_identity
                or os.read(fd, 1)
            ):
                raise FolderCardTransactionError("New card marker changed externally.")
        finally:
            os.close(fd)


def _assert_contents(backend, directory, path, identity, marker_identity):
    _assert_named(backend, path, identity)
    if backend.identity(directory) != identity:
        raise FolderCardTransactionError("Staging directory identity changed.")
    if sys.platform.startswith("linux") and os.name != "nt":
        names = os.listdir(directory.value)
    else:
        names = os.listdir(path)
    if names != ["_pcsx2_superblock"]:
        raise FolderCardTransactionError("New card changed externally during creation.")
    _assert_empty_marker(backend, directory, marker_identity)
    _assert_named(backend, path, identity)


def create_folder_memory_card(dest_path):
    """Publish a new, unformatted PCSX2 folder card without replacing anything.

    The parent must already exist and have no linked ancestors. Interrupted
    staging directories are retained for manual inspection, never deleted.
    """
    dest = _validate_destination(dest_path)
    stage_path = None
    published = False
    try:
        if os.name == "nt":
            backend = _WindowsBackend()
        elif sys.platform.startswith("linux"):
            backend = _LinuxBackend()
        else:
            raise FolderCardTransactionError(
                "Folder-card creation is unsupported on this platform. "
                "Use a memory-card image, or create a folder card on Linux or local NTFS."
            )
        parent_handle = (
            backend.open_directory(dest.parent) if os.name == "nt"
            else _open_linux_parent(dest.parent)
        )
        with parent_handle as parent:
            parent_id = backend.identity(parent)
            _assert_named(backend, dest.parent, parent_id)
            if os.path.lexists(dest):
                raise FolderCardTransactionError("Destination already exists.")
            stage_name = ".folder-card-create-" + uuid.uuid4().hex
            stage_path = dest.parent / stage_name
            if os.name == "nt":
                stage = backend.create_directory_exclusive(parent, stage_name)
            else:
                os.mkdir(stage_name, 0o700, dir_fd=parent.value)
                fd = os.open(
                    stage_name, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW,
                    dir_fd=parent.value,
                )
                stage = _LinuxHandle(fd)
            with stage:
                stage_id = backend.identity(stage)
                _assert_named(backend, stage_path, stage_id)
                marker_id = backend.create_exclusive(stage, "_pcsx2_superblock", b"")
                _assert_contents(backend, stage, stage_path, stage_id, marker_id)
                backend.flush_directory(stage)
            backend.flush_directory(parent)
            _assert_named(backend, dest.parent, parent_id)
            with backend.open_directory(stage_path) as stage:
                _assert_contents(backend, stage, stage_path, stage_id, marker_id)
            _assert_named(backend, dest.parent, parent_id)
            backend.move_noreplace(stage_path, parent, dest.name, stage_id)
            published = True
            _assert_named(backend, dest.parent, parent_id)
            with backend.open_directory(dest) as result:
                _assert_contents(backend, result, dest, stage_id, marker_id)
            backend.flush_directory(parent)
            return str(dest)
    except BaseException as exc:
        if not isinstance(exc, Exception):
            raise
        state = (
            f"The destination {dest} may have been created; inspect it before retrying."
            if published else
            f"The destination may have been created; inspect {dest} and any staging directory "
            f"{stage_path or '(not created)'} before retrying."
        )
        raise FolderCardCreationError(f"Folder-card creation failed: {exc}. {state}") from exc
