"""Read-only inspection of PCSX2's folder-backed PS2 memory cards.

Format evidence is pinned to PCSX2 commit
`a06903e805d0e83612fc38d035aeb565ff3cd3e3`:

* ``MemoryCardFolder.h`` defines the 512-byte page, 2-page cluster, packed
  superblock fields, and directory-entry layout.
* ``MemoryCardFolder.cpp`` stores an 8192-byte superblock as
  ``_pcsx2_superblock`` and considers it formatted when byte ``0x16`` is
  ``0x6f``. ``SetSizeInClusters`` derives its allocation and backup fields.
  ``AddFolder``/``AddFile`` map ordinary host directories/files into virtual
  card saves and use 512-byte ``_pcsx2_meta`` directory entries where needed.

References:
https://github.com/PCSX2/pcsx2/blob/a06903e805d0e83612fc38d035aeb565ff3cd3e3/pcsx2/SIO/Memcard/MemoryCardFolder.h#L19-L39
https://github.com/PCSX2/pcsx2/blob/a06903e805d0e83612fc38d035aeb565ff3cd3e3/pcsx2/SIO/Memcard/MemoryCardFolder.h#L67-L128
https://github.com/PCSX2/pcsx2/blob/a06903e805d0e83612fc38d035aeb565ff3cd3e3/pcsx2/SIO/Memcard/MemoryCardFolder.cpp#L133-L137
https://github.com/PCSX2/pcsx2/blob/a06903e805d0e83612fc38d035aeb565ff3cd3e3/pcsx2/SIO/Memcard/MemoryCardFolder.cpp#L232-L274
https://github.com/PCSX2/pcsx2/blob/a06903e805d0e83612fc38d035aeb565ff3cd3e3/pcsx2/SIO/Memcard/MemoryCardFolder.cpp#L1690-L1708
https://github.com/PCSX2/pcsx2/blob/a06903e805d0e83612fc38d035aeb565ff3cd3e3/pcsx2/SIO/Memcard/MemoryCardFolder.cpp#L506-L520
https://github.com/PCSX2/pcsx2/blob/a06903e805d0e83612fc38d035aeb565ff3cd3e3/pcsx2/SIO/Memcard/MemoryCardFolder.cpp#L2040-L2065
https://github.com/PCSX2/pcsx2/blob/a06903e805d0e83612fc38d035aeb565ff3cd3e3/pcsx2/SIO/Memcard/MemoryCardFolder.cpp#L1780-L1892

The format source has no persisted guest FAT/directory tree for this backend to
cross-check: PCSX2 reconstructs that view by enumerating the host tree. This
inspector therefore validates the formatted superblock's geometry and the
host-tree/metadata structure, not an independent guest filesystem image.
Only a narrow, unambiguous subset of ``_pcsx2_index`` is interpreted for file
ordering. Directory and fallback ordering are deterministic host-name order,
not PCSX2's host enumeration order. Numeric and non-ASCII index keys are among
the unsupported forms. Index timestamps are not interpreted; without binary
entry metadata, timestamps are withheld for entries whose parent has an index,
even if the index cannot be interpreted. Unmatched file metadata is rejected.
Fixtures are not PCSX2-produced cards.
"""

from dataclasses import dataclass
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import re
import stat
import struct
import unicodedata


class FolderMemoryCardError(Exception):
    """A folder is not a safely inspectable PCSX2 folder memory card."""


@dataclass(frozen=True)
class FolderMemoryCardFile:
    name: str
    relative_path: str
    source_relative_path: str
    size_bytes: int
    mode: int
    attributes: int
    created_at: datetime | None
    modified_at: datetime | None
    order: int | None = None


@dataclass(frozen=True)
class FolderMemoryCardDirectory:
    name: str
    relative_path: str
    source_relative_path: str
    mode: int
    attributes: int
    created_at: datetime | None
    modified_at: datetime | None


@dataclass(frozen=True)
class FolderMemoryCardSave:
    name: str
    relative_path: str
    source_relative_path: str
    size_bytes: int
    mode: int
    attributes: int
    created_at: datetime | None
    modified_at: datetime | None
    files: tuple[FolderMemoryCardFile, ...]
    directories: tuple[FolderMemoryCardDirectory, ...]


@dataclass(frozen=True)
class FolderMemoryCardInspection:
    path: str
    format_name: str
    physical_capacity_bytes: int
    clusters_per_card: int
    stored_file_bytes: int
    filesystem_valid: bool
    saves: tuple[FolderMemoryCardSave, ...]
    diagnostics: tuple[str, ...] = ()


_SUPERBLOCK_FILENAME = "_pcsx2_superblock"
_SUPERBLOCK_SIZE = 8 * 1024
_FORMATTED_MARKER_OFFSET = 0x16
_FORMATTED_MARKER = 0x6F
_SUPPORTED_CLUSTERS = {8 * 1024, 16 * 1024, 32 * 1024, 64 * 1024}
_CLUSTER_SIZE = 1024
_PAGE_SIZE = 512
_PAGES_PER_CLUSTER = 2
_PAGES_PER_BLOCK = 16
_MAX_DEPTH = 32
_MAX_ENTRIES = 20_000
_MAX_SAVES = 4_096
_MAX_INDEX_SIZE = 1024 * 1024

_MODE_FILE = 0x0010
_MODE_DIRECTORY = 0x0020
_MODE_USED = 0x8000
_DEFAULT_FILE_MODE = 0x8497
_DEFAULT_DIRECTORY_MODE = 0x8427
_META_DIR_NAME = "_pcsx2_meta"
_META_DIRECTORY_NAME = "_pcsx2_meta_directory"
_INDEX_NAME = "_pcsx2_index"


def _safe_component(name: str) -> str:
    if (
        not name
        or name in {".", ".."}
        or any(char in name for char in ("/", "\\", "\0"))
        or any(ord(char) < 0x20 or char in '<>:"|?*' for char in name)
        or name.endswith((".", " "))
    ):
        raise FolderMemoryCardError("Card contains an unsafe host path component.")
    stem = name.split(".", 1)[0].upper()
    if stem in {"CON", "PRN", "AUX", "NUL"} or (
        len(stem) == 4 and stem[:3] in {"COM", "LPT"} and stem[3] in "123456789"
    ):
        raise FolderMemoryCardError("Card contains a reserved host path component.")
    try:
        encoded = name.encode("latin-1")
    except UnicodeEncodeError as exc:
        raise FolderMemoryCardError(
            "Card contains a name that cannot be represented in a PS2 directory entry."
        ) from exc
    if len(encoded) > 31:
        raise FolderMemoryCardError(
            "Card contains a name longer than the supported PS2 directory-entry limit."
        )
    return name


def _collision_key(name: str) -> str:
    return unicodedata.normalize("NFC", name).casefold()


def _check_collision(names: set[str], name: str) -> None:
    key = _collision_key(name)
    if key in names:
        raise FolderMemoryCardError(
            "Card contains names that are ambiguous on common host filesystems."
        )
    names.add(key)


def _check_plain_entry(path: Path, info: os.stat_result, *, directory: bool) -> None:
    is_reparse = bool(
        getattr(info, "st_file_attributes", 0)
        & getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x400)
    )
    valid_type = stat.S_ISDIR(info.st_mode) if directory else stat.S_ISREG(info.st_mode)
    if not valid_type or is_reparse:
        raise FolderMemoryCardError(
            f"Card contains a linked or unsupported filesystem entry: {path.name!r}."
        )


def _read_regular_file(path: Path, expected: os.stat_result, max_size: int) -> bytes:
    _check_plain_entry(path, expected, directory=False)
    if expected.st_size > max_size:
        raise FolderMemoryCardError(f"Card metadata file is too large: {path.name!r}.")
    try:
        current = path.lstat()
    except OSError as exc:
        raise FolderMemoryCardError(f"Could not inspect card metadata: {exc}") from exc
    _check_plain_entry(path, current, directory=False)
    differences = [
        field for field in ("st_size", "st_mtime_ns")
        if getattr(current, field) != getattr(expected, field)
    ]
    # Windows DirEntry.stat() does not provide file IDs. Refresh identity from
    # the path, then bind the opened handle to that identity below.
    if expected.st_ino and (
        current.st_dev != expected.st_dev or current.st_ino != expected.st_ino
    ):
        differences.extend(("st_dev", "st_ino"))
    if differences:
        raise FolderMemoryCardError(
            "Card changed while it was being inspected "
            f"(directory entry differs in: {', '.join(differences)})."
        )
    if not current.st_ino:
        raise FolderMemoryCardError(
            "Filesystem does not provide a stable identity for card metadata."
        )
    flags = os.O_RDONLY | getattr(os, "O_BINARY", 0) | getattr(os, "O_NOFOLLOW", 0)
    try:
        descriptor = os.open(path, flags)
        with os.fdopen(descriptor, "rb") as stream:
            opened = os.fstat(stream.fileno())
            differences = [
                field for field in ("st_dev", "st_ino", "st_size", "st_mtime_ns")
                if getattr(opened, field) != getattr(current, field)
            ]
            if not stat.S_ISREG(opened.st_mode):
                differences.append("file_type")
            if differences:
                raise FolderMemoryCardError(
                    "Card changed while it was being inspected "
                    f"(opened file differs in: {', '.join(differences)})."
                )
            content = stream.read(max_size + 1)
            if len(content) != current.st_size or len(content) > max_size:
                raise FolderMemoryCardError("Card metadata file changed while being read.")
            current = path.lstat()
            final = os.fstat(stream.fileno())
            snapshot = (opened.st_dev, opened.st_ino, opened.st_size, opened.st_mtime_ns)
            if any(
                (item.st_dev, item.st_ino, item.st_size, item.st_mtime_ns) != snapshot
                for item in (current, final)
            ):
                raise FolderMemoryCardError("Card changed while it was being inspected.")
            return content
    except FolderMemoryCardError:
        raise
    except OSError as exc:
        raise FolderMemoryCardError(f"Could not read card metadata: {exc}") from exc


def _decode_timestamp(value: bytes) -> datetime | None:
    # Packed PCSX2/Memcard entry date: unused, second, minute, hour, day,
    # month, little-endian year.
    if len(value) != 8:
        raise FolderMemoryCardError("Card contains malformed directory metadata.")
    _unused, second, minute, hour, day, month, year = struct.unpack("<6BH", value)
    if not any(value):
        return None
    try:
        return datetime(year, month, day, hour, minute, second, tzinfo=timezone.utc)
    except ValueError as exc:
        raise FolderMemoryCardError("Card contains an invalid metadata timestamp.") from exc


def _parse_metadata(raw: bytes, *, expected_kind: str) -> dict:
    if len(raw) != 512:
        raise FolderMemoryCardError("Card contains a malformed 512-byte metadata entry.")
    mode, length = struct.unpack_from("<II", raw, 0)
    has_file = bool(mode & _MODE_FILE)
    has_directory = bool(mode & _MODE_DIRECTORY)
    if (
        mode == 0xFFFFFFFF
        or not mode & _MODE_USED
        or has_file == has_directory
        or (expected_kind == "file" and not has_file)
        or (expected_kind == "directory" and not has_directory)
    ):
        raise FolderMemoryCardError("Card contains inconsistent save-entry metadata.")
    name_field = raw[0x40:0x60]
    name_bytes = name_field.split(b"\0", 1)[0]
    try:
        name = name_bytes.decode("latin-1")
    except UnicodeDecodeError as exc:
        raise FolderMemoryCardError("Card contains an invalid metadata name.") from exc
    _safe_component(name)
    return {
        "name": name,
        "mode": mode,
        "length": length,
        "created_at": _decode_timestamp(raw[8:16]),
        "modified_at": _decode_timestamp(raw[24:32]),
        "attributes": struct.unpack_from("<I", raw, 32)[0],
    }


def _superblock_geometry(raw: bytes) -> tuple[int, int]:
    if not raw:
        raise FolderMemoryCardError(
            "Empty superblock: this may be an unformatted PCSX2 folder card. "
            "Format it in PCSX2 before inspection; a formatted superblock is 8192 bytes."
        )
    if len(raw) != _SUPERBLOCK_SIZE:
        raise FolderMemoryCardError(
            "Folder-card superblock must be exactly 8192 bytes."
        )
    if raw[_FORMATTED_MARKER_OFFSET] != _FORMATTED_MARKER:
        raise FolderMemoryCardError(
            "Folder does not contain a formatted PCSX2 folder-card superblock."
        )
    page_len, pages_per_cluster, pages_per_block = struct.unpack_from("<HHH", raw, 0x28)
    clusters, alloc_offset, alloc_end, root_cluster, backup1, backup2 = (
        struct.unpack_from("<6I", raw, 0x30)
    )
    if (
        page_len != _PAGE_SIZE
        or pages_per_cluster != _PAGES_PER_CLUSTER
        or pages_per_block != _PAGES_PER_BLOCK
        or clusters not in _SUPPORTED_CLUSTERS
    ):
        raise FolderMemoryCardError("Folder-card superblock has unsupported geometry.")
    expected_offset = clusters // 0x100 + 9
    expected_end = clusters - 0x10 - expected_offset
    block_count = clusters // 8
    if (
        alloc_offset != expected_offset
        or alloc_end != expected_end
        or not 0 <= root_cluster < alloc_end
        or backup1 != block_count - 1
        or backup2 != block_count - 2
    ):
        raise FolderMemoryCardError(
            "Folder-card superblock contains inconsistent allocation geometry."
        )
    return clusters, alloc_end


def _index_metadata(path: Path, info: os.stat_result) -> dict | None:
    if info.st_size > _MAX_INDEX_SIZE:
        raise FolderMemoryCardError("Folder-card ordering metadata is too large.")
    raw = _read_regular_file(path, info, _MAX_INDEX_SIZE)
    try:
        text = raw.decode("ascii")
    except UnicodeDecodeError:
        return None
    if any(ord(c) < 32 and c not in "\r\n" or ord(c) == 127 for c in text):
        return None
    # Accept only block mappings with plain, unambiguous string keys and
    # canonical decimal integer values; never partially interpret YAML.
    header = re.compile(r"([A-Za-z_$][A-Za-z0-9_.$+-]*):(?: +\#.*| *)")
    field = re.compile(r"  (order|timeCreated|timeModified): +(-?(?:0|[1-9][0-9]*))(?: +\#.*| *)")
    result = {}
    active = None
    for line in text.split("\n"):
        line = line.removesuffix("\r")
        if "\r" in line:
            return None
        if not line.strip(" ") or line.lstrip(" ").startswith("#"):
            continue
        match = header.fullmatch(line)
        if match:
            name = match[1]
            if name.lower() in {"null", "true", "false", "yes", "no", "on", "off"} or name in result:
                return None
            result[name] = {}
            active = result[name]
            continue
        match = field.fullmatch(line)
        if not match or active is None or match[1] in active:
            return None
        value_text = match[2]
        if len(value_text) > 20 or value_text == "-0":
            return None
        value = int(value_text)
        if match[1] == "order":
            if not 0 <= value <= 0xFFFFFFFF:
                return None
        elif not -(2**63) <= value < 2**63:
            return None
        active[match[1]] = value
    if not result or any(not fields for fields in result.values()):
        return None
    return result


def _record_index(path: Path, info: os.stat_result, source_relative: str, counters: dict):
    index = _index_metadata(path, info)
    counters["indexes"].add(source_relative)
    if index is None:
        counters["index_fallbacks"].append(source_relative or ".")
    return index


def _scan_card_directory(
    directory: Path,
    source_relative: str,
    logical_relative: str,
    *,
    depth: int,
    counters: dict,
) -> tuple[list[FolderMemoryCardFile], list[FolderMemoryCardDirectory], int]:
    if depth > _MAX_DEPTH:
        raise FolderMemoryCardError("Folder-card directory nesting exceeds the safe limit.")
    try:
        directory_info = directory.lstat()
        _check_plain_entry(directory, directory_info, directory=True)
        entries = list(os.scandir(directory))
    except FolderMemoryCardError:
        raise
    except OSError as exc:
        raise FolderMemoryCardError(f"Could not enumerate folder card: {exc}") from exc
    counters["entries"] += len(entries)
    if counters["entries"] > _MAX_ENTRIES:
        raise FolderMemoryCardError("Folder card contains too many entries to inspect safely.")

    by_name = {}
    seen_names: set[str] = set()
    for entry in entries:
        _safe_component(entry.name)
        _check_collision(seen_names, entry.name)
        try:
            info = entry.stat(follow_symlinks=False)
        except OSError as exc:
            raise FolderMemoryCardError(f"Could not inspect card entry: {exc}") from exc
        _check_plain_entry(Path(entry.path), info, directory=stat.S_ISDIR(info.st_mode))
        by_name[entry.name] = (Path(entry.path), info)

    directory_metadata = None
    if _META_DIRECTORY_NAME in by_name:
        path, info = by_name[_META_DIRECTORY_NAME]
        directory_metadata = _parse_metadata(
            _read_regular_file(path, info, 512), expected_kind="directory"
        )
        del by_name[_META_DIRECTORY_NAME]

    file_metadata: dict[str, dict] = {}
    if _META_DIR_NAME in by_name:
        meta_dir, meta_info = by_name.pop(_META_DIR_NAME)
        _check_plain_entry(meta_dir, meta_info, directory=True)
        try:
            meta_entries = list(os.scandir(meta_dir))
        except OSError as exc:
            raise FolderMemoryCardError(f"Could not enumerate card metadata: {exc}") from exc
        counters["entries"] += len(meta_entries)
        if counters["entries"] > _MAX_ENTRIES:
            raise FolderMemoryCardError("Folder card contains too many entries to inspect safely.")
        meta_names: set[str] = set()
        for item in meta_entries:
            _safe_component(item.name)
            _check_collision(meta_names, item.name)
            try:
                info = item.stat(follow_symlinks=False)
            except OSError as exc:
                raise FolderMemoryCardError(f"Could not inspect card metadata: {exc}") from exc
            path = Path(item.path)
            _check_plain_entry(path, info, directory=False)
            parsed = _parse_metadata(
                _read_regular_file(path, info, 512), expected_kind="file"
            )
            file_metadata[item.name] = parsed
        if not meta_entries:
            # Empty metadata directories are harmless remnants of PCSX2's
            # metadata cleanup and carry no ambiguity.
            pass

    index = None
    has_index = _INDEX_NAME in by_name
    if has_index:
        path, info = by_name.pop(_INDEX_NAME)
        index = _record_index(path, info, source_relative, counters)

    for name in tuple(by_name):
        if name.startswith("_pcsx2_"):
            path, info = by_name.pop(name)
            # PCSX2 ignores all such artifacts while synthesizing the card.
            # Still reject links/special files, but do not claim their content
            # is part of a save.
            if not (stat.S_ISREG(info.st_mode) or stat.S_ISDIR(info.st_mode)):
                raise FolderMemoryCardError("Card contains an unsupported PCSX2 metadata entry.")
            if stat.S_ISDIR(info.st_mode):
                _check_plain_entry(path, info, directory=True)
            else:
                _check_plain_entry(path, info, directory=False)

    files: list[FolderMemoryCardFile] = []
    directories: list[FolderMemoryCardDirectory] = []
    total_size = 0
    logical_names: set[str] = set()
    names = sorted(by_name, key=lambda value: (_collision_key(value), value))
    file_orders = {}
    if index is not None:
        regular_names = [name for name in names if stat.S_ISREG(by_name[name][1].st_mode)]
        orders = [index.get(name, {}).get("order") for name in regular_names]
        if any(order is None for order in orders) or len(set(orders)) != len(orders):
            counters["index_fallbacks"].append(source_relative or ".")
        else:
            file_orders = {
                name: index[name]["order"] for name in regular_names
            }
            # PCSX2 orders directories before files; its directory order is
            # host-dependent, so retain deterministic ordering for those.
            names.sort(key=lambda name: (
                0 if stat.S_ISDIR(by_name[name][1].st_mode) else 1,
                0 if stat.S_ISDIR(by_name[name][1].st_mode) else index[name]["order"],
            ))
    for name in names:
        path, info = by_name[name]
        if stat.S_ISDIR(info.st_mode):
            child_source = f"{source_relative}/{name}" if source_relative else name
            child_files, child_dirs, child_size = _scan_card_directory(
                path, child_source, "", depth=depth + 1, counters=counters
            )
            metadata = _take_directory_metadata(counters, child_source)
            logical_name = metadata["name"] if metadata else name
            _check_collision(logical_names, logical_name)
            child_logical = (
                f"{logical_relative}/{logical_name}" if logical_relative else logical_name
            )
            # Rebuild nested relative paths from the physical tree plus the
            # guest names stored in the entries. The recursive call above
            # starts at a directory boundary, so prefix its descendants here.
            child_files = [
                FolderMemoryCardFile(
                    name=item.name,
                    relative_path=f"{child_logical}/{item.relative_path}",
                    source_relative_path=item.source_relative_path,
                    size_bytes=item.size_bytes,
                    mode=item.mode,
                    attributes=item.attributes,
                    created_at=item.created_at,
                    modified_at=item.modified_at,
                    order=item.order,
                )
                for item in child_files
            ]
            child_dirs = [
                FolderMemoryCardDirectory(
                    name=item.name,
                    relative_path=f"{child_logical}/{item.relative_path}",
                    source_relative_path=item.source_relative_path,
                    mode=item.mode,
                    attributes=item.attributes,
                    created_at=item.created_at,
                    modified_at=item.modified_at,
                )
                for item in child_dirs
            ]
            directories.append(FolderMemoryCardDirectory(
                name=logical_name,
                relative_path=child_logical,
                source_relative_path=child_source,
                mode=metadata["mode"] if metadata else _DEFAULT_DIRECTORY_MODE,
                attributes=metadata["attributes"] if metadata else 0,
                created_at=metadata["created_at"] if metadata else (
                    _host_created_time(info) if source_relative not in counters["indexes"] else None
                ),
                modified_at=metadata["modified_at"] if metadata else (
                    _host_time(info.st_mtime) if source_relative not in counters["indexes"] else None
                ),
            ))
            files.extend(child_files)
            directories.extend(child_dirs)
            total_size += child_size
            continue

        _check_plain_entry(path, info, directory=False)
        metadata = file_metadata.pop(name, None)
        if metadata and metadata["length"] != info.st_size:
            raise FolderMemoryCardError(
                f"File metadata size does not match {name!r}."
            )
        logical_name = metadata["name"] if metadata else name
        _check_collision(logical_names, logical_name)
        file_relative = (
            f"{logical_relative}/{logical_name}" if logical_relative else logical_name
        )
        index_affects_times = source_relative in counters["indexes"]
        files.append(FolderMemoryCardFile(
            name=logical_name,
            relative_path=file_relative,
            source_relative_path=f"{source_relative}/{name}" if source_relative else name,
            size_bytes=info.st_size,
            mode=metadata["mode"] if metadata else _DEFAULT_FILE_MODE,
            attributes=metadata["attributes"] if metadata else 0,
            created_at=metadata["created_at"] if metadata else (
                _host_created_time(info) if not index_affects_times else None
            ),
            modified_at=metadata["modified_at"] if metadata else (
                _host_time(info.st_mtime) if not index_affects_times else None
            ),
            order=file_orders.get(name),
        ))
        total_size += info.st_size

    if file_metadata:
        raise FolderMemoryCardError(
            "Folder card has file metadata with no corresponding save file."
        )
    if source_relative:
        counters["directory_metadata"][source_relative] = directory_metadata
    elif directory_metadata is not None:
        raise FolderMemoryCardError("Folder-card root has unexpected save-directory metadata.")

    current = directory.lstat()
    if (current.st_dev, current.st_ino, current.st_mtime_ns) != (
        directory_info.st_dev, directory_info.st_ino, directory_info.st_mtime_ns
    ):
        raise FolderMemoryCardError("Card changed while it was being inspected.")
    return files, directories, total_size


def _take_directory_metadata(counters: dict, relative: str) -> dict | None:
    return counters["directory_metadata"].pop(relative, None)


def _host_time(value: float) -> datetime | None:
    try:
        return datetime.fromtimestamp(value, tz=timezone.utc)
    except (OverflowError, OSError, ValueError):
        return None


def _set_file_times_no_follow(path: Path, descriptor: int, timestamp: float) -> None:
    nanoseconds = int(timestamp * 1_000_000_000)
    if os.utime in getattr(os, "supports_fd", set()):
        os.utime(descriptor, ns=(nanoseconds, nanoseconds))
        return
    if os.name == "nt":
        import ctypes
        import msvcrt

        class FileTime(ctypes.Structure):
            _fields_ = [("low", ctypes.c_uint32), ("high", ctypes.c_uint32)]

        ticks = int(timestamp * 10_000_000) + 116_444_736_000_000_000
        file_time = FileTime(ticks & 0xFFFFFFFF, ticks >> 32)
        set_file_time = ctypes.WinDLL("kernel32", use_last_error=True).SetFileTime
        set_file_time.argtypes = [
            ctypes.c_void_p,
            ctypes.POINTER(FileTime),
            ctypes.POINTER(FileTime),
            ctypes.POINTER(FileTime),
        ]
        set_file_time.restype = ctypes.c_int
        handle = msvcrt.get_osfhandle(descriptor)
        if not set_file_time(
            handle, None, ctypes.byref(file_time), ctypes.byref(file_time)
        ):
            raise ctypes.WinError(ctypes.get_last_error())
        return
    os.utime(path, ns=(nanoseconds, nanoseconds), follow_symlinks=False)


def _host_created_time(info: os.stat_result) -> datetime | None:
    birthtime = getattr(info, "st_birthtime", None)
    return _host_time(birthtime) if birthtime is not None else None


def _validate_allocated_contents(saves, alloc_end: int) -> None:
    """Reject trees PCSX2 would partially omit for lack of virtual clusters."""
    data_cluster_limit = (alloc_end // 1000) * 1000 - 1
    available_clusters = data_cluster_limit - 1  # root directory cluster is reserved
    if available_clusters < 0:
        raise FolderMemoryCardError("Folder-card superblock has no usable data clusters.")
    required = max(0, (2 + len(saves) + 1) // 2 - 1)
    for save in saves:
        files_by_parent: dict[str, list[FolderMemoryCardFile]] = {}
        directories_by_parent: dict[str, list[FolderMemoryCardDirectory]] = {}
        for item in save.files:
            parent = item.relative_path.rpartition("/")[0]
            files_by_parent.setdefault(parent, []).append(item)
        for item in save.directories:
            parent = item.relative_path.rpartition("/")[0]
            directories_by_parent.setdefault(parent, []).append(item)

        def directory_clusters(relative: str) -> int:
            files = files_by_parent.get(relative, [])
            directories = directories_by_parent.get(relative, [])
            entry_clusters = (2 + len(files) + len(directories) + 1) // 2
            file_clusters = sum(
                (item.size_bytes + _CLUSTER_SIZE - 1) // _CLUSTER_SIZE
                for item in files
            )
            return entry_clusters + file_clusters + sum(
                directory_clusters(item.relative_path) for item in directories
            )

        required += directory_clusters("")
    if required > available_clusters:
        raise FolderMemoryCardError(
            "Folder-card contents exceed the declared virtual capacity; PCSX2 may omit saves."
        )
    return required


def inspect_folder_memory_card(path) -> FolderMemoryCardInspection:
    """Validate and enumerate a PCSX2 folder-based memory card without writes.

    The folder must contain a complete, formatted PCSX2 superblock whose
    declared 8/16/32/64 MiB geometry is internally consistent. Saves are
    represented by immediate child directories; their regular files and
    subdirectories are enumerated recursively. Symlinks/reparse points,
    special filesystem entries, unsafe/colliding names, malformed recognized
    metadata, and inconsistent file metadata are rejected.
    """
    try:
        root = Path(path).expanduser().absolute()
        root_info = root.lstat()
        _check_plain_entry(root, root_info, directory=True)
        superblock_path = root / _SUPERBLOCK_FILENAME
        superblock_info = superblock_path.lstat()
        _check_plain_entry(superblock_path, superblock_info, directory=False)
        superblock = _read_regular_file(
            superblock_path, superblock_info, _SUPERBLOCK_SIZE
        )
        clusters, alloc_end = _superblock_geometry(superblock)

        counters = {
            "entries": 0,
            "indexes": set(),
            "index_fallbacks": [],
            "directory_metadata": {},
        }
        root_entries = _list_root_entries(root, counters)
        saves = []
        seen_save_names: set[str] = set()
        for host_name, info in root_entries:
            child_files, child_dirs, save_size = _scan_card_directory(
                root / host_name,
                host_name,
                "",
                depth=1,
                counters=counters,
            )
            directory_metadata = _take_directory_metadata(counters, host_name)
            save_name = directory_metadata["name"] if directory_metadata else host_name
            _check_collision(seen_save_names, save_name)
            saves.append(FolderMemoryCardSave(
                name=save_name,
                relative_path=save_name,
                source_relative_path=host_name,
                size_bytes=save_size,
                mode=directory_metadata["mode"] if directory_metadata else _DEFAULT_DIRECTORY_MODE,
                attributes=directory_metadata["attributes"] if directory_metadata else 0,
                created_at=directory_metadata["created_at"] if directory_metadata else (
                    _host_created_time(info) if "" not in counters["indexes"] else None
                ),
                modified_at=directory_metadata["modified_at"] if directory_metadata else (
                    _host_time(info.st_mtime) if "" not in counters["indexes"] else None
                ),
                files=tuple(child_files),
                directories=tuple(child_dirs),
            ))
            if len(saves) > _MAX_SAVES:
                raise FolderMemoryCardError("Folder card contains too many save directories.")
        _validate_allocated_contents(saves, alloc_end)

        root_current = root.lstat()
        if (root_current.st_dev, root_current.st_ino, root_current.st_mtime_ns) != (
            root_info.st_dev, root_info.st_ino, root_info.st_mtime_ns
        ):
            raise FolderMemoryCardError("Card changed while it was being inspected.")
        diagnostics = ()
        if counters["indexes"]:
            diagnostics = (
                "PCSX2 directory ordering uses deterministic host-name order; "
                "index timestamps are not interpreted. Without binary entry metadata, "
                "timestamps are unknown when the parent has an index, including "
                "unsupported or incomplete indexes.",
            ) + tuple(
                f"Unsupported, malformed, incomplete, or ambiguous PCSX2 ordering metadata in {name!r}; entries use host-name order."
                for name in sorted(counters["index_fallbacks"])
            )
        return FolderMemoryCardInspection(
            path=str(root.resolve(strict=True)),
            format_name="PCSX2 folder-based PS2 memory card",
            physical_capacity_bytes=clusters * _CLUSTER_SIZE,
            clusters_per_card=clusters,
            stored_file_bytes=sum(save.size_bytes for save in saves),
            filesystem_valid=True,
            saves=tuple(saves),
            diagnostics=diagnostics,
        )
    except FolderMemoryCardError:
        raise
    except (OSError, ValueError, TypeError, OverflowError) as exc:
        raise FolderMemoryCardError(f"Could not inspect folder memory card: {exc}") from exc


def export_folder_save_directory(
    folder_path, save_name: str, dest_dir, *, progress=None, cancel=None,
) -> str:
    """Export one validated save to the shared ``ps2mm-extracted-save`` format.

    Card files are opened read-only. The destination save directory and all
    files are created exclusively, so an existing output is never replaced.
    The manifest carries PCSX2 file/directory modes, attributes, and timestamps
    when present in binary entry metadata. Standard modes and attributes are
    reconstructed from PCSX2's documented defaults. Host timestamps are used
    only when there is no relevant ``_pcsx2_index``; timestamps affected by an
    index are left unknown because this backend does not interpret its timestamps.
    Per-file ordering is carried when the inspected PCSX2 index represents it.
    """
    from .memory_card import (
        MemoryCardError,
        _EXTRACTED_SAVE_METADATA,
        _manifest_component,
        _read_extracted_save,
    )

    def component(value: str) -> str:
        try:
            return _manifest_component(value)
        except MemoryCardError as exc:
            raise FolderMemoryCardError(str(exc)) from exc

    from .memory_card_folder_backup import (
        FolderCardBackupError,
        preview_folder_card_backup,
    )

    try:
        source_root = Path(folder_path).expanduser().resolve(strict=True)
        destination_root = Path(dest_dir).expanduser()
        prospective_destination = destination_root.resolve(strict=False)
        if (
            prospective_destination == source_root
            or source_root in prospective_destination.parents
        ):
            raise FolderMemoryCardError(
                "Export destination cannot be inside the source folder card."
            )
    except FolderMemoryCardError:
        raise
    except OSError as exc:
        raise FolderMemoryCardError(f"Could not inspect export paths: {exc}") from exc

    try:
        card_snapshot = preview_folder_card_backup(folder_path)
        inspection = inspect_folder_memory_card(folder_path)
    except FolderCardBackupError as exc:
        raise FolderMemoryCardError(f"Could not snapshot source folder card: {exc}") from exc
    if not isinstance(save_name, str) or not save_name:
        raise FolderMemoryCardError("A valid save directory ID is required.")
    selected = [save for save in inspection.saves if save.name == save_name]
    if len(selected) != 1:
        raise FolderMemoryCardError(
            "Save does not exist exactly or its directory ID is ambiguous."
        )
    save = selected[0]
    if cancel is not None and cancel():
        raise FolderMemoryCardError("Save export cancelled before copying.")
    if (
        save.size_bytes > 64 * 1024 * 1024
        or len(save.files) > 10_000
        or len(save.directories) > 10_000
    ):
        raise FolderMemoryCardError(
            "Save exceeds the limits of the shared extracted-save representation."
        )
    root = Path(inspection.path)
    destination_root = Path(dest_dir).expanduser()
    try:
        prospective_destination = destination_root.resolve(strict=False)
        if prospective_destination == root or root in prospective_destination.parents:
            raise FolderMemoryCardError(
                "Export destination cannot be inside the source folder card."
            )
        destination_root.mkdir(parents=True, exist_ok=True)
        destination_info = destination_root.lstat()
        _check_plain_entry(destination_root, destination_info, directory=True)
        destination_root = destination_root.resolve(strict=True)
        if destination_root == root or root in destination_root.parents:
            raise FolderMemoryCardError(
                "Export destination cannot be inside the source folder card."
            )
        output = destination_root / component(save.name)
        output.mkdir()
    except FolderMemoryCardError:
        raise
    except FileExistsError as exc:
        raise FolderMemoryCardError("Export destination already exists.") from exc
    except OSError as exc:
        raise FolderMemoryCardError(f"Could not create export destination: {exc}") from exc

    owned: list[tuple[Path, int, int, bool]] = []

    def remember_created(path: Path, is_directory: bool) -> None:
        info = path.lstat()
        expected = stat.S_ISDIR(info.st_mode) if is_directory else stat.S_ISREG(info.st_mode)
        if not expected:
            raise FolderMemoryCardError("Export path changed while it was being created.")
        owned.append((path, info.st_dev, info.st_ino, is_directory))

    remember_created(output, True)

    def cleanup() -> None:
        for path, device, inode, is_directory in reversed(owned):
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

    def output_path(relative_path: str) -> tuple[str, ...]:
        if not isinstance(relative_path, str) or not relative_path:
            raise FolderMemoryCardError("Save contains an invalid relative path.")
        parts = relative_path.split("/")
        if any(not part for part in parts):
            raise FolderMemoryCardError("Save contains an invalid relative path.")
        return tuple(component(part) for part in parts)

    try:
        file_records = {}
        directory_records = {}
        for item in save.files:
            parts = output_path(item.relative_path)
            key = "/".join(parts).casefold()
            if key == _EXTRACTED_SAVE_METADATA.casefold() or key in file_records:
                raise FolderMemoryCardError("Save contains duplicate or reserved export paths.")
            file_records[key] = (parts, item)
        for item in save.directories:
            parts = output_path(item.relative_path)
            key = "/".join(parts).casefold()
            if key in directory_records or key in file_records:
                raise FolderMemoryCardError("Save contains duplicate or conflicting export paths.")
            directory_records[key] = (parts, item)

        for parts, _item in file_records.values():
            for index in range(1, len(parts)):
                prefix = parts[:index]
                key = "/".join(prefix).casefold()
                if key in file_records:
                    raise FolderMemoryCardError("Save path is both a file and a directory.")
                directory_records.setdefault(key, (prefix, None))

        for key in directory_records:
            if key in file_records:
                raise FolderMemoryCardError("Save path is both a file and a directory.")

        for parts, _item in sorted(
            directory_records.values(), key=lambda value: (len(value[0]), value[0])
        ):
            current = output
            for part in parts:
                current = current / part
                try:
                    current.mkdir()
                    remember_created(current, True)
                except FileExistsError:
                    info = current.lstat()
                    _check_plain_entry(current, info, directory=True)

        source_root = root / save.source_relative_path
        source_root_info = source_root.lstat()
        _check_plain_entry(source_root, source_root_info, directory=True)
        source_snapshots = []
        exported_files = []
        copied_bytes = 0
        for parts, item in sorted(file_records.values(), key=lambda value: value[0]):
            source_relative = item.source_relative_path
            source_parts = tuple(_safe_component(part) for part in source_relative.split("/"))
            if not source_parts or source_parts[0] != save.source_relative_path:
                raise FolderMemoryCardError("Save source path does not match its inspected directory.")
            source = root.joinpath(*source_parts)
            parent = root
            for part in source_parts[:-1]:
                parent = parent / part
                parent_info = parent.lstat()
                _check_plain_entry(parent, parent_info, directory=True)
            source_info = source.lstat()
            _check_plain_entry(source, source_info, directory=False)
            if source_info.st_size != item.size_bytes:
                raise FolderMemoryCardError("Save file changed after inspection.")
            flags = os.O_RDONLY | getattr(os, "O_BINARY", 0) | getattr(os, "O_NOFOLLOW", 0)
            descriptor = os.open(source, flags)
            target = output.joinpath(*parts)
            digest = hashlib.sha256()
            count = 0
            with os.fdopen(descriptor, "rb") as source_stream:
                opened = os.fstat(source_stream.fileno())
                identity = (
                    opened.st_dev, opened.st_ino, opened.st_mode, opened.st_size,
                    opened.st_mtime_ns, opened.st_ctime_ns,
                )
                if (
                    not stat.S_ISREG(opened.st_mode)
                    or identity != (
                        source_info.st_dev, source_info.st_ino, source_info.st_mode,
                        source_info.st_size, source_info.st_mtime_ns, source_info.st_ctime_ns,
                    )
                ):
                    raise FolderMemoryCardError("Save file changed while being opened.")
                out_flags = (
                    os.O_WRONLY | os.O_CREAT | os.O_EXCL
                    | getattr(os, "O_BINARY", 0) | getattr(os, "O_NOFOLLOW", 0)
                )
                output_fd = os.open(target, out_flags, 0o600)
                remember_created(target, False)
                with os.fdopen(output_fd, "wb") as target_stream:
                    while True:
                        if cancel is not None and cancel():
                            raise FolderMemoryCardError(
                                "Save export cancelled during safe staging."
                            )
                        chunk = source_stream.read(64 * 1024)
                        if not chunk:
                            break
                        count += len(chunk)
                        if count > item.size_bytes or count > 64 * 1024 * 1024:
                            raise FolderMemoryCardError("Save file exceeded its inspected size.")
                        digest.update(chunk)
                        target_stream.write(chunk)
                        copied_bytes += len(chunk)
                        if progress is not None:
                            progress(
                                copied_bytes, max(1, save.size_bytes),
                                f"Exporting {item.relative_path}",
                            )
                    target_stream.flush()
                    if item.modified_at is not None:
                        _set_file_times_no_follow(
                            target, target_stream.fileno(), item.modified_at.timestamp(),
                        )
                        target_stream.flush()
                    os.fsync(target_stream.fileno())
                final = os.fstat(source_stream.fileno())
                final_identity = (
                    final.st_dev, final.st_ino, final.st_mode, final.st_size,
                    final.st_mtime_ns, final.st_ctime_ns,
                )
                current = source.lstat()
                if (
                    count != item.size_bytes
                    or final_identity != identity
                    or (current.st_dev, current.st_ino) != (opened.st_dev, opened.st_ino)
                ):
                    raise FolderMemoryCardError("Save file changed during export.")
                source_snapshots.append((source, identity))
            exported_files.append({
                "path": "/".join(parts),
                "size_bytes": count,
                "attributes": item.attributes,
                "mode": item.mode,
                "created_at": item.created_at.isoformat() if item.created_at else None,
                "modified_at": item.modified_at.isoformat() if item.modified_at else None,
                "sha256": digest.hexdigest(),
                **({"order": item.order} if item.order is not None else {}),
            })

        manifest = {
            "format": "ps2mm-extracted-save",
            "version": 1,
            "save_directory": save.name,
            "attributes": save.attributes,
            "mode": save.mode,
            "created_at": save.created_at.isoformat() if save.created_at else None,
            "modified_at": save.modified_at.isoformat() if save.modified_at else None,
            "directories": [
                {
                    "path": "/".join(parts),
                    "attributes": item.attributes if item else None,
                    "mode": item.mode if item else None,
                    "created_at": item.created_at.isoformat()
                    if item and item.created_at else None,
                    "modified_at": item.modified_at.isoformat()
                    if item and item.modified_at else None,
                }
                for parts, item in sorted(
                    directory_records.values(), key=lambda value: value[0]
                )
            ],
            "files": exported_files,
        }
        manifest_path = output / _EXTRACTED_SAVE_METADATA
        fd = os.open(
            manifest_path,
            os.O_WRONLY | os.O_CREAT | os.O_EXCL
            | getattr(os, "O_BINARY", 0) | getattr(os, "O_NOFOLLOW", 0),
            0o600,
        )
        remember_created(manifest_path, False)
        with os.fdopen(fd, "wb") as stream:
            stream.write((json.dumps(manifest, ensure_ascii=False, indent=2) + "\n").encode("utf-8"))
            stream.flush()
            os.fsync(stream.fileno())

        # Revalidate the shared manifest contract and verify no source file was
        # replaced or modified while the export was being produced.
        plan = _read_extracted_save(output)
        if plan.directory_id != save.name or plan.total_size_bytes != save.size_bytes:
            raise FolderMemoryCardError("Exported save failed shared-format validation.")
        for source, identity in source_snapshots:
            current = source.lstat()
            if (
                current.st_dev, current.st_ino, current.st_mode, current.st_size,
                current.st_mtime_ns, current.st_ctime_ns,
            ) != identity:
                raise FolderMemoryCardError("Card changed during save export.")
        try:
            unchanged = preview_folder_card_backup(root) == card_snapshot
        except FolderCardBackupError as exc:
            raise FolderMemoryCardError(
                f"Could not revalidate source folder card: {exc}"
            ) from exc
        if not unchanged:
            raise FolderMemoryCardError("Card changed during save export.")
        return str(output)
    except FolderMemoryCardError:
        cleanup()
        raise
    except (MemoryCardError, OSError, ValueError, TypeError, OverflowError) as exc:
        cleanup()
        raise FolderMemoryCardError(f"Could not safely export folder-card save: {exc}") from exc


def _list_root_entries(
    root: Path, counters: dict
) -> list[tuple[str, os.stat_result]]:
    try:
        entries = list(os.scandir(root))
    except OSError as exc:
        raise FolderMemoryCardError(f"Could not enumerate folder card: {exc}") from exc
    counters["entries"] += len(entries)
    if counters["entries"] > _MAX_ENTRIES:
        raise FolderMemoryCardError("Folder card contains too many entries to inspect safely.")
    names: set[str] = set()
    saves = []
    for entry in entries:
        _safe_component(entry.name)
        _check_collision(names, entry.name)
        if entry.name == _SUPERBLOCK_FILENAME or entry.name.startswith("_pcsx2_"):
            try:
                info = entry.stat(follow_symlinks=False)
            except OSError as exc:
                raise FolderMemoryCardError(f"Could not inspect folder-card entry: {exc}") from exc
            if entry.name == _SUPERBLOCK_FILENAME:
                continue
            entry_path = Path(entry.path)
            if entry.name == _INDEX_NAME:
                _record_index(entry_path, info, "", counters)
            elif entry.name == _META_DIR_NAME:
                _check_plain_entry(entry_path, info, directory=True)
            else:
                _check_plain_entry(
                    entry_path, info, directory=stat.S_ISDIR(info.st_mode)
                )
            continue
        try:
            info = entry.stat(follow_symlinks=False)
        except OSError as exc:
            raise FolderMemoryCardError(f"Could not inspect folder-card entry: {exc}") from exc
        if stat.S_ISDIR(info.st_mode):
            _check_plain_entry(Path(entry.path), info, directory=True)
            saves.append((entry.name, info))
        elif stat.S_ISREG(info.st_mode):
            # PCSX2's AddFolder skips ordinary files at the root.
            _check_plain_entry(Path(entry.path), info, directory=False)
        else:
            _check_plain_entry(Path(entry.path), info, directory=False)
    return sorted(saves, key=lambda item: (_collision_key(item[0]), item[0]))
