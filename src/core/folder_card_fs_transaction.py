"""Handle-oriented filesystem transactions for PCSX2 folder cards.

Windows moves use NtSetInformationFile(FileRenameInformation) with a
destination directory handle and replacement disabled. Windows file creation
is relative to an open directory handle via NtCreateFile. Directory-entry
durability is not guaranteed on Windows: FlushFileBuffers on a directory
handle is best-effort and filesystem/driver dependent. Transactions keep
verified originals and fail closed when restart recovery cannot establish an
unambiguous state. They cannot protect against storage hardware or filesystem
failures that lose both the live entry and its recovery copy.
"""

from __future__ import annotations

import ctypes
import hashlib
import json
import os
import stat
import sys
import threading
from dataclasses import dataclass
from pathlib import Path


class FolderCardTransactionError(OSError):
    """A transaction could not establish or preserve its filesystem invariants."""


@dataclass
class _WindowsHandle:
    value: int
    identity: tuple
    path: Path

    def close(self):
        if self.value:
            _windows.kernel32.CloseHandle(self.value)
            self.value = 0

    def __enter__(self):
        return self

    def __exit__(self, *_exc):
        self.close()


@dataclass
class _LinuxHandle:
    value: int

    def close(self):
        if self.value >= 0:
            os.close(self.value)
            self.value = -1

    def __enter__(self):
        return self

    def __exit__(self, *_exc):
        self.close()


class _LinuxBackend:
    def open_directory(self, path):
        flags = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | getattr(os, "O_NOFOLLOW", 0)
        descriptor = os.open(path, flags)
        info = os.fstat(descriptor)
        named = os.stat(path, follow_symlinks=False)
        if not stat.S_ISDIR(info.st_mode) or (info.st_dev, info.st_ino) != (
            named.st_dev, named.st_ino
        ):
            os.close(descriptor)
            raise FolderCardTransactionError("Directory changed or is not a plain directory.")
        return _LinuxHandle(descriptor)

    @staticmethod
    def identity(handle):
        info = os.fstat(handle.value if isinstance(handle, _LinuxHandle) else handle)
        return info.st_dev, info.st_ino

    @staticmethod
    def path_identity(path):
        info = os.stat(path, follow_symlinks=False)
        return info.st_dev, info.st_ino

    def create_exclusive(self, directory, name, data):
        _validate_name(name)
        flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0)
        descriptor = os.open(name, flags, 0o600, dir_fd=directory.value)
        try:
            _write_all(descriptor, data)
            os.fsync(descriptor)
            return self.identity(descriptor)
        finally:
            os.close(descriptor)

    def read_file(self, directory, name):
        descriptor = self._open_child(directory.value, name, os.O_RDONLY)
        try:
            info = os.fstat(descriptor)
            if not stat.S_ISREG(info.st_mode):
                raise FolderCardTransactionError("Transaction file is not regular.")
            with os.fdopen(os.dup(descriptor), "rb") as stream:
                return stream.read()
        finally:
            os.close(descriptor)

    @staticmethod
    def _open_child(directory, name, flags):
        _validate_name(name)
        descriptor = os.open(
            name, flags | getattr(os, "O_NOFOLLOW", 0), dir_fd=directory
        )
        info = os.fstat(descriptor)
        if stat.S_ISLNK(info.st_mode):
            os.close(descriptor)
            raise FolderCardTransactionError("Refusing a linked transaction file.")
        return descriptor

    def append_record(self, directory, name, data):
        descriptor = self._open_child(directory.value, name, os.O_WRONLY | os.O_APPEND)
        try:
            _write_all(descriptor, data)
            os.fsync(descriptor)
        finally:
            os.close(descriptor)

    def move_noreplace(self, source, destination_directory, destination_name,
                       expected_identity, expected_sha256=None):
        _validate_name(destination_name)
        source = Path(source)
        source_directory = self.open_directory(source.parent)
        try:
            source_info = os.stat(
                source.name, dir_fd=source_directory.value, follow_symlinks=False
            )
            identity = source_info.st_dev, source_info.st_ino
            if identity != expected_identity:
                raise FolderCardTransactionError("Source identity changed before move.")
            if stat.S_ISLNK(source_info.st_mode) or not (
                stat.S_ISREG(source_info.st_mode) or stat.S_ISDIR(source_info.st_mode)
            ):
                raise FolderCardTransactionError("Source is linked or not a regular file/directory.")
            if expected_sha256 is not None:
                if not stat.S_ISREG(source_info.st_mode):
                    raise FolderCardTransactionError("Content verification requires a regular file.")
                descriptor = self._open_child(
                    source_directory.value, source.name, os.O_RDONLY
                )
                try:
                    digest = _sha256_fd(descriptor)
                finally:
                    os.close(descriptor)
                if digest != expected_sha256:
                    raise FolderCardTransactionError("Source content changed before move.")
            libc = ctypes.CDLL(None, use_errno=True)
            renameat2 = getattr(libc, "renameat2", None)
            if renameat2 is None:
                raise FolderCardTransactionError("Linux renameat2(RENAME_NOREPLACE) is unavailable.")
            renameat2.argtypes = [
                ctypes.c_int, ctypes.c_char_p, ctypes.c_int, ctypes.c_char_p, ctypes.c_uint
            ]
            renameat2.restype = ctypes.c_int
            def rename_noreplace(source_dir, source_name, destination_dir, destination_name):
                if renameat2(
                    source_dir, os.fsencode(source_name),
                    destination_dir, os.fsencode(destination_name), 1,
                ):
                    error = ctypes.get_errno()
                    raise OSError(error, os.strerror(error), source_name)

            rename_noreplace(
                source_directory.value, source.name,
                destination_directory.value, destination_name,
            )
            moved = os.stat(
                destination_name, dir_fd=destination_directory.value, follow_symlinks=False
            )
            moved_identity = moved.st_dev, moved.st_ino
            valid = moved_identity == identity and (
                stat.S_ISDIR(moved.st_mode) if stat.S_ISDIR(source_info.st_mode)
                else stat.S_ISREG(moved.st_mode)
            )
            if valid and expected_sha256 is not None:
                moved_fd = self._open_child(
                    destination_directory.value, destination_name, os.O_RDONLY
                )
                try:
                    valid = _sha256_fd(moved_fd) == expected_sha256
                finally:
                    os.close(moved_fd)
            if not valid:
                try:
                    rename_noreplace(
                        destination_directory.value, destination_name,
                        source_directory.value, source.name,
                    )
                except OSError as rollback_error:
                    raise FolderCardTransactionError(
                        "Source changed during move; unexpected entry retained in recovery."
                    ) from rollback_error
                raise FolderCardTransactionError(
                    "Source changed during move; the entry was returned without replacement."
                )
            return identity
        finally:
            source_directory.close()

    @staticmethod
    def flush_directory(directory):
        os.fsync(directory.value)
        return True


class _WindowsBackend:
    def __init__(self):
        if os.name != "nt":
            raise OSError("The Windows folder-card backend is available only on Windows.")

    def open_directory(self, path):
        path = Path(path).absolute()
        if not path.drive or str(path).startswith("\\\\"):
            raise FolderCardTransactionError(
                "Windows folder-card transactions require a local drive path."
            )
        if (
            _windows.drive_type(path.anchor) not in (
                _windows.DRIVE_REMOVABLE, _windows.DRIVE_FIXED,
            )
            or _windows.filesystem_name(path) != "NTFS"
        ):
            raise FolderCardTransactionError(
                "Windows folder-card transactions are supported only on local NTFS volumes."
            )
        components = path.parts[1:]
        access = _windows.FILE_LIST_DIRECTORY | _windows.FILE_READ_ATTRIBUTES
        if not components:
            access |= _windows.GENERIC_WRITE
        handle = _windows.open_path(
            path.anchor,
            access=access,
            share=_windows.FILE_SHARE_READ | _windows.FILE_SHARE_WRITE,
            flags=_windows.FILE_FLAG_BACKUP_SEMANTICS | _windows.FILE_FLAG_OPEN_REPARSE_POINT,
        )
        try:
            identity, attributes = _windows.identity(handle)
            if not attributes & _windows.FILE_ATTRIBUTE_DIRECTORY or (
                attributes & _windows.FILE_ATTRIBUTE_REPARSE_POINT
            ):
                raise FolderCardTransactionError("Transaction ancestor is not a plain directory.")
            for index, component in enumerate(components):
                child_access = _windows.FILE_LIST_DIRECTORY | _windows.FILE_READ_ATTRIBUTES
                if index == len(components) - 1:
                    child_access |= _windows.GENERIC_WRITE
                child = _windows.create_relative(
                    handle,
                    component,
                    child_access,
                    _windows.FILE_SHARE_READ | _windows.FILE_SHARE_WRITE,
                    _windows.FILE_OPEN,
                    _windows.FILE_DIRECTORY_FILE
                    | _windows.FILE_SYNCHRONOUS_IO_NONALERT
                    | _windows.FILE_OPEN_REPARSE_POINT,
                )
                _windows.kernel32.CloseHandle(handle)
                handle = child
                identity, attributes = _windows.identity(handle)
                if not attributes & _windows.FILE_ATTRIBUTE_DIRECTORY or (
                    attributes & _windows.FILE_ATTRIBUTE_REPARSE_POINT
                ):
                    raise FolderCardTransactionError(
                        "Transaction path contains a reparse point or non-directory."
                    )
            return _WindowsHandle(handle, identity, path)
        except BaseException:
            _windows.kernel32.CloseHandle(handle)
            raise

    @staticmethod
    def identity(handle):
        return _windows.identity(handle.value)[0]

    @staticmethod
    def path_identity(path):
        handle = _windows.open_path(
            path,
            access=_windows.FILE_READ_ATTRIBUTES,
            share=_windows.FILE_SHARE_READ | _windows.FILE_SHARE_WRITE,
            flags=_windows.FILE_FLAG_OPEN_REPARSE_POINT | _windows.FILE_FLAG_BACKUP_SEMANTICS,
        )
        try:
            return _windows.identity(handle)[0]
        finally:
            _windows.kernel32.CloseHandle(handle)

    def create_exclusive(self, directory, name, data):
        _validate_name(name)
        handle = _windows.create_relative(
            directory.value, name, _windows.FILE_WRITE_DATA | _windows.FILE_READ_ATTRIBUTES,
            _windows.FILE_SHARE_READ, _windows.FILE_CREATE,
            _windows.FILE_NON_DIRECTORY_FILE | _windows.FILE_SYNCHRONOUS_IO_NONALERT
            | _windows.FILE_OPEN_REPARSE_POINT,
        )
        try:
            identity, attributes = _windows.identity(handle)
            if attributes & _windows.FILE_ATTRIBUTE_REPARSE_POINT:
                raise FolderCardTransactionError("Created transaction file is a reparse point.")
            _windows.write_all(handle, data)
            _windows.flush_file(handle)
            return identity
        finally:
            _windows.kernel32.CloseHandle(handle)

    def create_directory_exclusive(self, directory, name, *, moveable=False):
        _validate_name(name)
        access = (
            _windows.FILE_LIST_DIRECTORY | _windows.FILE_READ_ATTRIBUTES
            | _windows.FILE_ADD_FILE | _windows.FILE_ADD_SUBDIRECTORY
        )
        if moveable:
            access |= _windows.DELETE
        handle = _windows.create_relative(
            directory.value, name, access,
            _windows.FILE_SHARE_READ | _windows.FILE_SHARE_WRITE,
            _windows.FILE_CREATE,
            _windows.FILE_DIRECTORY_FILE | _windows.FILE_SYNCHRONOUS_IO_NONALERT
            | _windows.FILE_OPEN_REPARSE_POINT | _windows.FILE_OPEN_FOR_BACKUP_INTENT,
        )
        try:
            identity, attributes = _windows.identity(handle)
            if (not attributes & _windows.FILE_ATTRIBUTE_DIRECTORY
                    or attributes & _windows.FILE_ATTRIBUTE_REPARSE_POINT):
                raise FolderCardTransactionError(
                    "Created transaction directory is a reparse point or non-directory."
                )
            return _WindowsHandle(handle, identity, directory.path / name)
        except BaseException:
            _windows.kernel32.CloseHandle(handle)
            raise

    def read_file(self, directory, name):
        _validate_name(name)
        handle = _windows.create_relative(
            directory.value, name, _windows.FILE_READ_DATA | _windows.FILE_READ_ATTRIBUTES,
            _windows.FILE_SHARE_READ, _windows.FILE_OPEN,
            _windows.FILE_NON_DIRECTORY_FILE | _windows.FILE_SYNCHRONOUS_IO_NONALERT
            | _windows.FILE_OPEN_REPARSE_POINT,
        )
        try:
            _identity, attributes = _windows.identity(handle)
            if attributes & _windows.FILE_ATTRIBUTE_REPARSE_POINT:
                raise FolderCardTransactionError("Refusing a reparse-point transaction file.")
            return _windows.read_all(handle)
        finally:
            _windows.kernel32.CloseHandle(handle)

    def append_record(self, directory, name, data):
        _validate_name(name)
        handle = _windows.create_relative(
            directory.value, name, _windows.FILE_APPEND_DATA | _windows.FILE_READ_ATTRIBUTES,
            _windows.FILE_SHARE_READ, _windows.FILE_OPEN,
            _windows.FILE_NON_DIRECTORY_FILE | _windows.FILE_SYNCHRONOUS_IO_NONALERT
            | _windows.FILE_OPEN_REPARSE_POINT,
        )
        try:
            _identity, attributes = _windows.identity(handle)
            if attributes & _windows.FILE_ATTRIBUTE_REPARSE_POINT:
                raise FolderCardTransactionError("Refusing a reparse-point transaction journal.")
            _windows.write_all(handle, data)
            _windows.flush_file(handle)
        finally:
            _windows.kernel32.CloseHandle(handle)

    def move_noreplace(self, source, destination_directory, destination_name,
                       expected_identity, expected_sha256=None):
        _validate_name(destination_name)
        source = Path(source)
        flags = _windows.FILE_FLAG_OPEN_REPARSE_POINT
        handle = _windows.open_path(
            source,
            access=_windows.DELETE | _windows.FILE_READ_ATTRIBUTES | _windows.FILE_READ_DATA,
            share=_windows.FILE_SHARE_READ,
            flags=flags | _windows.FILE_FLAG_BACKUP_SEMANTICS,
        )
        try:
            identity, attributes = _windows.identity(handle)
            if attributes & _windows.FILE_ATTRIBUTE_REPARSE_POINT:
                raise FolderCardTransactionError("Refusing to move a reparse point.")
            if identity != expected_identity:
                raise FolderCardTransactionError("Source identity changed before move.")
            if expected_sha256 is not None:
                if attributes & _windows.FILE_ATTRIBUTE_DIRECTORY:
                    raise FolderCardTransactionError("Content verification requires a regular file.")
                if hashlib.sha256(_windows.read_all(handle)).hexdigest() != expected_sha256:
                    raise FolderCardTransactionError("Source content changed before move.")
            _windows.rename_handle_noreplace(handle, destination_directory.value, destination_name)
            if _windows.identity(handle)[0] != expected_identity:
                raise FolderCardTransactionError("Moved file identity changed unexpectedly.")
            return identity
        finally:
            _windows.kernel32.CloseHandle(handle)

    @staticmethod
    def move_handle_noreplace(source_handle, destination_directory,
                              destination_name, expected_identity):
        _validate_name(destination_name)
        handle = source_handle.value
        identity, attributes = _windows.identity(handle)
        if attributes & _windows.FILE_ATTRIBUTE_REPARSE_POINT:
            raise FolderCardTransactionError("Refusing to move a reparse point.")
        if identity != expected_identity:
            raise FolderCardTransactionError("Source identity changed before move.")
        _windows.rename_handle_noreplace(
            handle, destination_directory.value, destination_name
        )
        if _windows.identity(handle)[0] != expected_identity:
            raise FolderCardTransactionError("Moved directory identity changed unexpectedly.")
        return identity

    @staticmethod
    def flush_directory(directory):
        # Windows does not document portable directory-handle flush semantics.
        # Report best-effort success only when the filesystem accepts the call.
        return bool(_windows.kernel32.FlushFileBuffers(directory.value))


class _WindowsApi:
    DRIVE_REMOVABLE = 2
    DRIVE_FIXED = 3
    GENERIC_READ = 0x80000000
    GENERIC_WRITE = 0x40000000
    FILE_LIST_DIRECTORY = 0x0001
    FILE_ADD_FILE = 0x0002
    FILE_ADD_SUBDIRECTORY = 0x0004
    FILE_DELETE_CHILD = 0x0040
    FILE_READ_DATA = 0x0001
    FILE_WRITE_DATA = 0x0002
    FILE_APPEND_DATA = 0x0004
    FILE_READ_ATTRIBUTES = 0x0080
    FILE_WRITE_ATTRIBUTES = 0x0100
    DELETE = 0x00010000
    SYNCHRONIZE = 0x00100000
    FILE_SHARE_READ = 0x00000001
    FILE_SHARE_WRITE = 0x00000002
    FILE_SHARE_DELETE = 0x00000004
    FILE_FLAG_OPEN_REPARSE_POINT = 0x00200000
    FILE_FLAG_BACKUP_SEMANTICS = 0x02000000
    FILE_ATTRIBUTE_DIRECTORY = 0x00000010
    FILE_ATTRIBUTE_REPARSE_POINT = 0x00000400
    FILE_CREATE = 2
    FILE_OPEN = 1
    OPEN_EXISTING = 3
    FILE_NON_DIRECTORY_FILE = 0x00000040
    FILE_DIRECTORY_FILE = 0x00000001
    FILE_SYNCHRONOUS_IO_NONALERT = 0x00000020
    FILE_OPEN_FOR_BACKUP_INTENT = 0x00004000
    FILE_OPEN_REPARSE_POINT = 0x00200000
    FILE_ATTRIBUTE_TAG_INFO_CLASS = 9
    FILE_ID_INFO_CLASS = 18
    FILE_RENAME_INFORMATION_CLASS = 10
    FILE_RENAME_INFORMATION_EX_CLASS = 65
    FILE_RENAME_REPLACE_IF_EXISTS = 0x00000001
    FILE_RENAME_POSIX_SEMANTICS = 0x00000002

    def __init__(self):
        self.kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        self.ntdll = ctypes.WinDLL("ntdll")
        self._configure_functions()

    def _configure_functions(self):
        w = ctypes.WinDLL("kernel32", use_last_error=True)
        w.CreateFileW.argtypes = [
            ctypes.c_wchar_p, ctypes.c_uint32, ctypes.c_uint32, ctypes.c_void_p,
            ctypes.c_uint32, ctypes.c_uint32, ctypes.c_void_p,
        ]
        w.CreateFileW.restype = ctypes.c_void_p
        w.GetFileInformationByHandleEx.argtypes = [
            ctypes.c_void_p, ctypes.c_int, ctypes.c_void_p, ctypes.c_uint32,
        ]
        w.GetFileInformationByHandleEx.restype = ctypes.c_int
        w.SetFileInformationByHandle.argtypes = [
            ctypes.c_void_p, ctypes.c_int, ctypes.c_void_p, ctypes.c_uint32,
        ]
        w.SetFileInformationByHandle.restype = ctypes.c_int
        w.WriteFile.argtypes = [
            ctypes.c_void_p, ctypes.c_void_p, ctypes.c_uint32,
            ctypes.POINTER(ctypes.c_uint32), ctypes.c_void_p,
        ]
        w.WriteFile.restype = ctypes.c_int
        w.ReadFile.argtypes = [
            ctypes.c_void_p, ctypes.c_void_p, ctypes.c_uint32,
            ctypes.POINTER(ctypes.c_uint32), ctypes.c_void_p,
        ]
        w.ReadFile.restype = ctypes.c_int
        w.FlushFileBuffers.argtypes = [ctypes.c_void_p]
        w.FlushFileBuffers.restype = ctypes.c_int
        w.GetVolumePathNameW.argtypes = [
            ctypes.c_wchar_p, ctypes.c_wchar_p, ctypes.c_uint32,
        ]
        w.GetVolumePathNameW.restype = ctypes.c_int
        w.GetDriveTypeW.argtypes = [ctypes.c_wchar_p]
        w.GetDriveTypeW.restype = ctypes.c_uint32
        w.GetVolumeInformationW.argtypes = [
            ctypes.c_wchar_p, ctypes.c_wchar_p, ctypes.c_uint32,
            ctypes.POINTER(ctypes.c_uint32), ctypes.POINTER(ctypes.c_uint32),
            ctypes.POINTER(ctypes.c_uint32), ctypes.c_wchar_p, ctypes.c_uint32,
        ]
        w.GetVolumeInformationW.restype = ctypes.c_int
        w.CloseHandle.argtypes = [ctypes.c_void_p]
        w.CloseHandle.restype = ctypes.c_int
        self.kernel32 = w
        self.ntdll.NtCreateFile.argtypes = [
            ctypes.POINTER(ctypes.c_void_p), ctypes.c_uint32, ctypes.c_void_p,
            ctypes.c_void_p, ctypes.c_void_p, ctypes.c_uint32, ctypes.c_uint32,
            ctypes.c_uint32, ctypes.c_uint32, ctypes.c_void_p, ctypes.c_uint32,
        ]
        self.ntdll.NtCreateFile.restype = ctypes.c_long
        self.ntdll.NtSetInformationFile.argtypes = [
            ctypes.c_void_p, ctypes.c_void_p, ctypes.c_void_p, ctypes.c_uint32,
            ctypes.c_int,
        ]
        self.ntdll.NtSetInformationFile.restype = ctypes.c_long

    def drive_type(self, root):
        return self.kernel32.GetDriveTypeW(os.fspath(root))

    def filesystem_name(self, path):
        volume_path = ctypes.create_unicode_buffer(32768)
        if not self.kernel32.GetVolumePathNameW(
            os.fspath(path), volume_path, len(volume_path)
        ):
            self._raise_last_error()
        filesystem = ctypes.create_unicode_buffer(256)
        serial = ctypes.c_uint32()
        maximum_component = ctypes.c_uint32()
        flags = ctypes.c_uint32()
        if not self.kernel32.GetVolumeInformationW(
            volume_path.value, None, 0, ctypes.byref(serial),
            ctypes.byref(maximum_component), ctypes.byref(flags),
            filesystem, len(filesystem),
        ):
            self._raise_last_error()
        return filesystem.value.upper()

    def open_path(self, path, *, access, share, flags):
        handle = self.kernel32.CreateFileW(
            os.fspath(path), access, share, None, self.OPEN_EXISTING,
            flags, None,
        )
        if self._invalid(handle):
            self._raise_last_error()
        return handle

    @staticmethod
    def _invalid(handle):
        return handle in (None, ctypes.c_void_p(-1).value)

    @staticmethod
    def _raise_last_error():
        raise ctypes.WinError(ctypes.get_last_error())

    def identity(self, handle):
        class FileIdInfo(ctypes.Structure):
            _fields_ = [
                ("VolumeSerialNumber", ctypes.c_ulonglong),
                ("FileId", ctypes.c_ubyte * 16),
            ]

        class FileAttributeTagInfo(ctypes.Structure):
            _fields_ = [("FileAttributes", ctypes.c_uint32), ("ReparseTag", ctypes.c_uint32)]

        file_id = FileIdInfo()
        attrs = FileAttributeTagInfo()
        if not self.kernel32.GetFileInformationByHandleEx(
            handle, self.FILE_ID_INFO_CLASS, ctypes.byref(file_id), ctypes.sizeof(file_id)
        ):
            self._raise_last_error()
        if not self.kernel32.GetFileInformationByHandleEx(
            handle, self.FILE_ATTRIBUTE_TAG_INFO_CLASS, ctypes.byref(attrs), ctypes.sizeof(attrs)
        ):
            self._raise_last_error()
        return (file_id.VolumeSerialNumber, bytes(file_id.FileId)), attrs.FileAttributes

    def create_relative(self, directory_handle, name, access, share, disposition, options):
        class UnicodeString(ctypes.Structure):
            _fields_ = [
                ("Length", ctypes.c_ushort),
                ("MaximumLength", ctypes.c_ushort),
                ("Buffer", ctypes.c_wchar_p),
            ]

        class ObjectAttributes(ctypes.Structure):
            _fields_ = [
                ("Length", ctypes.c_ulong),
                ("RootDirectory", ctypes.c_void_p),
                ("ObjectName", ctypes.POINTER(UnicodeString)),
                ("Attributes", ctypes.c_ulong),
                ("SecurityDescriptor", ctypes.c_void_p),
                ("SecurityQualityOfService", ctypes.c_void_p),
            ]

        class IoStatusBlock(ctypes.Structure):
            _fields_ = [("Status", ctypes.c_void_p), ("Information", ctypes.c_size_t)]

        name_buffer = ctypes.create_unicode_buffer(name)
        unicode_name = UnicodeString(
            len(name.encode("utf-16-le")), len(name.encode("utf-16-le")) + 2,
            ctypes.cast(name_buffer, ctypes.c_wchar_p),
        )
        attributes = ObjectAttributes(
            ctypes.sizeof(ObjectAttributes), directory_handle,
            ctypes.pointer(unicode_name), 0x40, None, None,
        )
        io_status = IoStatusBlock()
        output = ctypes.c_void_p()
        status = self.ntdll.NtCreateFile(
            ctypes.byref(output), access | self.SYNCHRONIZE,
            ctypes.byref(attributes), ctypes.byref(io_status), None,
            0x80, share, disposition, options, None, 0,
        )
        status = ctypes.c_long(status).value
        if status < 0:
            convert = self.ntdll.RtlNtStatusToDosError
            convert.argtypes = [ctypes.c_long]
            convert.restype = ctypes.c_ulong
            raise ctypes.WinError(convert(status))
        return output.value

    def write_all(self, handle, data):
        offset = 0
        while offset < len(data):
            block = data[offset:offset + 1024 * 1024]
            buffer = ctypes.create_string_buffer(block)
            written = ctypes.c_uint32()
            if not self.kernel32.WriteFile(
                handle, buffer, len(block), ctypes.byref(written), None
            ):
                self._raise_last_error()
            if not written.value:
                raise FolderCardTransactionError("Windows file write made no progress.")
            offset += written.value

    def read_all(self, handle):
        chunks = []
        while True:
            buffer = ctypes.create_string_buffer(1024 * 1024)
            count = ctypes.c_uint32()
            if not self.kernel32.ReadFile(
                handle, buffer, len(buffer), ctypes.byref(count), None
            ):
                self._raise_last_error()
            if not count.value:
                return b"".join(chunks)
            chunks.append(buffer.raw[:count.value])

    def flush_file(self, handle):
        if not self.kernel32.FlushFileBuffers(handle):
            self._raise_last_error()

    def rename_handle_noreplace(self, source_handle, destination_directory, name):
        self._rename_handle(source_handle, destination_directory, name, replace=False)

    def rename_handle_replace(self, source_handle, destination_directory, name):
        self._rename_handle(source_handle, destination_directory, name, replace=True)

    def _rename_handle(self, source_handle, destination_directory, name, *, replace):
        encoded = name.encode("utf-16-le")
        class RenameInfo(ctypes.Structure):
            _fields_ = [
                (("Flags", ctypes.c_uint32) if replace
                 else ("ReplaceIfExists", ctypes.c_ubyte)),
                ("RootDirectory", ctypes.c_void_p),
                ("FileNameLength", ctypes.c_uint32),
                ("FileName", ctypes.c_wchar * 1),
            ]

        class IoStatusBlock(ctypes.Structure):
            _fields_ = [("Status", ctypes.c_void_p), ("Information", ctypes.c_size_t)]

        offset = RenameInfo.FileName.offset
        storage = ctypes.create_string_buffer(offset + len(encoded))
        info = ctypes.cast(storage, ctypes.POINTER(RenameInfo)).contents
        if replace:
            # POSIX replacement keeps existing handles valid while atomically
            # redirecting the name, including our write-excluding destination handle.
            info.Flags = (
                self.FILE_RENAME_REPLACE_IF_EXISTS
                | self.FILE_RENAME_POSIX_SEMANTICS
            )
        else:
            info.ReplaceIfExists = 0
        info.RootDirectory = destination_directory
        info.FileNameLength = len(encoded)
        ctypes.memmove(ctypes.addressof(storage) + offset, encoded, len(encoded))
        io_status = IoStatusBlock()
        information_class = (
            self.FILE_RENAME_INFORMATION_EX_CLASS
            if replace else self.FILE_RENAME_INFORMATION_CLASS
        )
        status = self.ntdll.NtSetInformationFile(
            source_handle, ctypes.byref(io_status), storage, len(storage), information_class,
        )
        status = ctypes.c_long(status).value
        if status < 0:
            convert = self.ntdll.RtlNtStatusToDosError
            convert.argtypes = [ctypes.c_long]
            convert.restype = ctypes.c_ulong
            raise ctypes.WinError(convert(status))


_windows = _WindowsApi() if os.name == "nt" else None
_backend_lock = threading.Lock()


def _validate_name(name):
    if (
        not isinstance(name, str) or not name or name in {".", ".."}
        or "/" in name or "\\" in name or "\x00" in name or ":" in name
    ):
        raise FolderCardTransactionError("Transaction entry name must be one plain component.")
    if os.name == "nt" and (
        any(char in name for char in '<>"|?*')
        or any(ord(char) < 32 for char in name)
        or name.endswith((".", " "))
        or name.split(".", 1)[0].upper() in {
            "CON", "PRN", "AUX", "NUL",
            "CONIN$", "CONOUT$",
            *(f"COM{number}" for number in range(1, 10)),
            *(f"LPT{number}" for number in range(1, 10)),
            *(f"COM{number}" for number in "¹²³"),
            *(f"LPT{number}" for number in "¹²³"),
        }
    ):
        raise FolderCardTransactionError("Transaction entry name is not a safe Windows name.")


def folder_card_write_support(path):
    """Describe the verified write backend available for a folder-card path."""
    if sys.platform.startswith("linux"):
        libc = ctypes.CDLL(None, use_errno=True)
        if getattr(libc, "renameat2", None) is None:
            return False, "Linux renameat2(RENAME_NOREPLACE) is unavailable."
        return True, (
            "Experimental folder-card writes use Linux renameat2; the filesystem must support "
            "same-filesystem no-replace renames and directory synchronization."
        )
    if os.name == "nt":
        try:
            backend = _WindowsBackend()
            with backend.open_directory(path):
                pass
        except (OSError, FolderCardTransactionError) as exc:
            return False, str(exc)
        return True, (
            "Experimental writes require local NTFS. File and journal flushes are checked, but "
            "Windows does not provide a portable guarantee that directory-entry changes reached "
            "stable storage; keep the recovery directory."
        )
    return False, (
        "No verified folder-card transaction backend exists for this platform. "
        "Folder-card backup, export, and modification require Linux or local NTFS; "
        "use a memory-card image for changes."
    )


def _write_all(descriptor, data):
    view = memoryview(data)
    while view:
        count = os.write(descriptor, view)
        if count <= 0:
            raise FolderCardTransactionError("File write made no progress.")
        view = view[count:]


def _sha256_fd(descriptor):
    digest = hashlib.sha256()
    os.lseek(descriptor, 0, os.SEEK_SET)
    while True:
        block = os.read(descriptor, 1024 * 1024)
        if not block:
            return digest.hexdigest()
        digest.update(block)


class FolderCardIndexTransaction:
    """Crash-recoverable, no-overwrite index replacement used by the PoC tests."""

    def __init__(self, card_directory, recovery_directory):
        self.card_path = Path(card_directory)
        self.recovery_path = Path(recovery_directory)
        if os.name == "nt":
            self.backend = _WindowsBackend()
        elif sys.platform.startswith("linux"):
            self.backend = _LinuxBackend()
        else:
            raise FolderCardTransactionError("No verified folder-card transaction backend exists.")

    @staticmethod
    def _digest(data):
        return hashlib.sha256(data).hexdigest()

    @staticmethod
    def _identity_record(identity):
        return [item.hex() if isinstance(item, bytes) else int(item) for item in identity]

    def _append(self, recovery, event):
        self.backend.append_record(
            recovery, "transaction.jsonl",
            (json.dumps(event, sort_keys=True, separators=(",", ":")) + "\n").encode("utf-8"),
        )

    def replace_index(self, replacement, *, fail_install=False, expected_original=None):
        replacement = bytes(replacement)
        with _backend_lock:
            with self.backend.open_directory(self.card_path) as card, \
                    self.backend.open_directory(self.recovery_path) as recovery:
                card_identity = self.backend.identity(card)
                recovery_identity = self.backend.identity(recovery)
                if card_identity[0] != recovery_identity[0]:
                    raise FolderCardTransactionError(
                        "Card and recovery directory must be on the same filesystem."
                    )
                original = self.backend.read_file(card, "_pcsx2_index")
                if expected_original is not None and original != expected_original:
                    raise FolderCardTransactionError(
                        "Root index changed before the transaction; no update was made."
                    )
                original_hash = self._digest(original)
                replacement_hash = self._digest(replacement)
                token = hashlib.sha256(os.urandom(32)).hexdigest()[:24]
                staged = f"index-staged-{token}"
                displaced = f"index-displaced-{token}"
                journal = {
                    "version": 1, "status": "prepared",
                    "staged": staged, "displaced": displaced,
                    "original_sha256": original_hash,
                    "replacement_sha256": replacement_hash,
                    "card_identity": self._identity_record(card_identity),
                    "recovery_identity": self._identity_record(recovery_identity),
                }
                self.backend.create_exclusive(recovery, "transaction.jsonl", b"")
                self.backend.flush_directory(recovery)
                self._append(recovery, journal)
                self.backend.create_exclusive(recovery, staged, replacement)
                self.backend.flush_directory(recovery)
                original_identity = self._file_identity(card, "_pcsx2_index")
                self.backend.move_noreplace(
                    self.card_path / "_pcsx2_index", recovery, displaced,
                    original_identity, original_hash,
                )
                self.backend.flush_directory(card)
                self.backend.flush_directory(recovery)
                self._append(recovery, {"status": "displaced"})
                if fail_install:
                    raise FolderCardTransactionError("Injected staged-index installation failure.")
                staged_identity = self._file_identity(recovery, staged)
                self.backend.move_noreplace(
                    self.recovery_path / staged, card, "_pcsx2_index",
                    staged_identity, replacement_hash,
                )
                self.backend.flush_directory(card)
                self.backend.flush_directory(recovery)
                self._append(recovery, {"status": "installed"})
                if self.backend.read_file(card, "_pcsx2_index") != replacement:
                    raise FolderCardTransactionError("Installed index failed verification.")
                self._append(recovery, {"status": "completed"})
                self.backend.flush_directory(card)
                self.backend.flush_directory(recovery)
                return self.recovery_path / displaced

    def recover(self, *, allowed_subsequent_index_hashes=None):
        if allowed_subsequent_index_hashes is not None:
            if not isinstance(allowed_subsequent_index_hashes, (set, frozenset)) or any(
                digest is not None
                and (
                    not isinstance(digest, str)
                    or len(digest) != 64
                    or any(char not in "0123456789abcdef" for char in digest)
                )
                for digest in allowed_subsequent_index_hashes
            ):
                raise FolderCardTransactionError(
                    "Allowed subsequent index hashes are invalid."
                )
        with _backend_lock:
            with self.backend.open_directory(self.card_path) as card, \
                    self.backend.open_directory(self.recovery_path) as recovery:
                raw = self.backend.read_file(recovery, "transaction.jsonl")
                records = []
                lines = raw.splitlines(keepends=True)
                if lines and not lines[-1].endswith(b"\n"):
                    lines.pop()
                for line in lines:
                    try:
                        item = json.loads(line)
                    except (UnicodeDecodeError, ValueError) as exc:
                        raise FolderCardTransactionError(
                            "A complete transaction journal record is malformed."
                        ) from exc
                    if not isinstance(item, dict):
                        raise FolderCardTransactionError("Transaction journal record is invalid.")
                    records.append(item)
                if not records:
                    raise FolderCardTransactionError("Transaction journal is incomplete.")
                initial = records[0]
                required = {
                    "version", "status", "staged", "displaced",
                    "original_sha256", "replacement_sha256",
                    "card_identity", "recovery_identity",
                }
                if initial.get("version") != 1 or set(initial) != required:
                    raise FolderCardTransactionError("Transaction journal is invalid.")
                if (
                    initial["card_identity"] != self._identity_record(
                        self.backend.identity(card)
                    )
                    or initial["recovery_identity"] != self._identity_record(
                        self.backend.identity(recovery)
                    )
                ):
                    raise FolderCardTransactionError(
                        "Card or recovery directory identity changed; recovery was refused."
                    )
                staged, displaced = initial["staged"], initial["displaced"]
                _validate_name(staged)
                _validate_name(displaced)
                if (
                    initial.get("status") != "prepared"
                    or not staged.startswith("index-staged-")
                    or not displaced.startswith("index-displaced-")
                    or staged.removeprefix("index-staged-")
                    != displaced.removeprefix("index-displaced-")
                    or len(staged.removeprefix("index-staged-")) != 24
                    or any(
                        char not in "0123456789abcdef"
                        for char in staged.removeprefix("index-staged-")
                    )
                ):
                    raise FolderCardTransactionError("Transaction journal names are invalid.")
                old_hash = initial["original_sha256"]
                new_hash = initial["replacement_sha256"]
                for digest in (old_hash, new_hash):
                    if (
                        not isinstance(digest, str) or len(digest) != 64
                        or any(char not in "0123456789abcdef" for char in digest)
                    ):
                        raise FolderCardTransactionError("Transaction journal digest is invalid.")
                status = "prepared"
                for record in records[1:]:
                    if set(record) != {"status"} or record["status"] not in {
                        "displaced", "installed", "completed", "rolled_back"
                    }:
                        raise FolderCardTransactionError("Transaction journal transition is invalid.")
                    next_status = record["status"]
                    permitted = {
                        "prepared": {"displaced"},
                        "displaced": {"installed", "rolled_back"},
                        "installed": {"completed", "rolled_back"},
                        "completed": set(),
                        "rolled_back": set(),
                    }
                    if next_status not in permitted[status]:
                        raise FolderCardTransactionError(
                            "Transaction journal transitions are invalid."
                        )
                    status = next_status
                if records[-1].get("status") == "completed":
                    completed_index = self._maybe_read(card, "_pcsx2_index")
                    completed_backup = self._maybe_read(recovery, displaced)
                    completed_stage = self._maybe_read(recovery, staged)
                    completed_index_hash = (
                        self._digest(completed_index)
                        if completed_index is not None else None
                    )
                    if (
                        completed_backup is not None
                        and self._digest(completed_backup) == old_hash
                        and completed_stage is None
                    ):
                        if (
                            (
                                allowed_subsequent_index_hashes is not None
                                and completed_index_hash
                                in allowed_subsequent_index_hashes
                            )
                            or (
                                completed_index is not None
                                and self._digest(completed_index) == new_hash
                            )
                        ):
                            return "already completed"
                    raise FolderCardTransactionError(
                        "Completed transaction artifacts changed; all available data was preserved."
                    )
                if records[-1].get("status") == "rolled_back":
                    rolled_back_index = self._maybe_read(card, "_pcsx2_index")
                    if (
                        rolled_back_index is not None
                        and self._digest(rolled_back_index) == old_hash
                        and self._maybe_read(recovery, displaced) is None
                    ):
                        return "already rolled back"
                    raise FolderCardTransactionError(
                        "Rolled-back journal no longer matches the installed index."
                    )
                current = self._maybe_read(card, "_pcsx2_index")
                old_copy = self._maybe_read(recovery, displaced)
                new_copy = self._maybe_read(recovery, staged)
                if current is not None:
                    current_hash = self._digest(current)
                    if current_hash == old_hash and old_copy is None:
                        return "original index is still installed"
                    if current_hash == new_hash and old_copy is not None and self._digest(old_copy) == old_hash:
                        if new_copy is not None:
                            raise FolderCardTransactionError("Recovery found duplicate staged content.")
                        identity = self._file_identity(card, "_pcsx2_index")
                        self.backend.move_noreplace(
                            self.card_path / "_pcsx2_index", recovery, staged,
                            identity, new_hash,
                        )
                        self.backend.flush_directory(card)
                        self.backend.flush_directory(recovery)
                        current = None
                    else:
                        raise FolderCardTransactionError(
                            "External or unknown index state preserved; recovery needs review."
                        )
                if current is None:
                    if old_copy is None or self._digest(old_copy) != old_hash:
                        raise FolderCardTransactionError("Verified original index is unavailable.")
                    identity = self._file_identity(recovery, displaced)
                    self.backend.move_noreplace(
                        self.recovery_path / displaced, card, "_pcsx2_index",
                        identity, old_hash,
                    )
                    self.backend.flush_directory(card)
                    self.backend.flush_directory(recovery)
                    self._append(recovery, {"status": "rolled_back"})
                    return "rolled back"

    def _file_identity(self, directory, name):
        if sys.platform.startswith("linux"):
            info = os.stat(name, dir_fd=directory.value, follow_symlinks=False)
            if not stat.S_ISREG(info.st_mode):
                raise FolderCardTransactionError("Transaction entry is not a regular file.")
            return info.st_dev, info.st_ino
        handle = _windows.create_relative(
            directory.value, name, _windows.FILE_READ_ATTRIBUTES | _windows.FILE_READ_DATA,
            _windows.FILE_SHARE_READ, _windows.FILE_OPEN,
            _windows.FILE_NON_DIRECTORY_FILE | _windows.FILE_SYNCHRONOUS_IO_NONALERT
            | _windows.FILE_OPEN_REPARSE_POINT
            | _windows.FILE_OPEN_FOR_BACKUP_INTENT,
        )
        try:
            identity, attributes = _windows.identity(handle)
            if attributes & (_windows.FILE_ATTRIBUTE_DIRECTORY | _windows.FILE_ATTRIBUTE_REPARSE_POINT):
                raise FolderCardTransactionError("Transaction entry is not a plain file.")
            return identity
        finally:
            _windows.kernel32.CloseHandle(handle)

    def _maybe_read(self, directory, name):
        try:
            return self.backend.read_file(directory, name)
        except FileNotFoundError:
            return None
        except OSError as exc:
            if getattr(exc, "winerror", None) == 2:
                return None
            raise


def folder_card_backend_name():
    if os.name == "nt":
        return "windows-handle-relative"
    if sys.platform.startswith("linux"):
        return "linux-renameat2"
    return "unsupported"
