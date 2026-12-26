"""Reversible, experimental write operations for PCSX2 folder memory cards.

Upstream format and behavior are pinned to PCSX2
``a06903e805d0e83612fc38d035aeb565ff3cd3e3``:

* ``MemoryCardFolder.cpp`` treats ``_pcsx2_index`` as YAML ordering and
  timestamp metadata, ignores entries beginning ``_pcsx2_``, and reconciles
  guest-side deletions by renaming removed entries to
  ``_pcsx2_deleted_<name>``. ``DeleteFromIndex`` removes the deleted key from
  the immediate parent's index.
* ``AddFolder``/``AddFile`` consume the 512-byte ``_pcsx2_meta_directory`` and
  ``_pcsx2_meta/<host-filename>`` entries. ``FileAccessHelper::WriteIndex``
  updates per-file ordering and times.
* The folder backend synthesizes the guest filesystem from host files; there
  is no independent persisted FAT/directory tree to edit or validate.

References:
https://github.com/PCSX2/pcsx2/blob/a06903e805d0e83612fc38d035aeb565ff3cd3e3/pcsx2/SIO/Memcard/MemoryCardFolder.cpp#L244-L355
https://github.com/PCSX2/pcsx2/blob/a06903e805d0e83612fc38d035aeb565ff3cd3e3/pcsx2/SIO/Memcard/MemoryCardFolder.cpp#L1710-L1760
https://github.com/PCSX2/pcsx2/blob/a06903e805d0e83612fc38d035aeb565ff3cd3e3/pcsx2/SIO/Memcard/MemoryCardFolder.cpp#L1935-L2070
https://github.com/PCSX2/pcsx2/blob/a06903e805d0e83612fc38d035aeb565ff3cd3e3/pcsx2/SIO/Memcard/MemoryCardFolder.h#L67-L128

This milestone only performs logical save deletion and exact restoration.
The root index is edited without reserializing unrelated bytes. Supported
indexes are ASCII block mappings with unquoted keys matching
``[A-Za-z_$][A-Za-z0-9_.$+-]*``, two-space-indented fields with decimal
integer values, blank lines, and comments. Mapping headers have no inline
values; fields require whitespace after the colon. Tabs, other indentation,
and all other YAML,
including quoted keys, flow collections, aliases and duplicate keys, is
refused before the save moves. An absent index is left absent. Index updates
use Linux no-replace renames; the index can be briefly absent between renames.
Interrupted restores can be resumed when the index matches a recorded state
and the retained or restored save verifies. A missing index between renames is
recoverable only with a matching, verified displaced/staged pair and a
compatible journal state; other missing-index cases require manual inspection.
An older ``deleted`` journal with
an already-restored index is also ambiguous and requires manual inspection;
only the durable ``restoring`` transition authorizes resuming that state.
The original save tree is
atomically moved into a fresh sibling recovery directory, retained there, and
verified by a stable tree digest; an additional validated
``ps2mm-extracted-save`` export is made as a portable backup. Close PCSX2 and
other writers first: the application cannot lock PCSX2, so concurrent writes
remain unsupported. Synthetic tests establish safety behavior only, not
independent PCSX2 interoperability.
"""

from dataclasses import dataclass
import ctypes
import hashlib
import json
import os
from pathlib import Path
import re
import secrets
import stat

from .memory_card_folder import (
    FolderMemoryCardError,
    export_folder_save_directory,
    inspect_folder_memory_card,
)
from .folder_card_fs_transaction import (
    FolderCardIndexTransaction,
    FolderCardTransactionError,
    _WindowsBackend,
    _windows,
    folder_card_write_support,
)


_SUPERBLOCK = "_pcsx2_superblock"
_JOURNAL = "journal.json"
_SAVE_ARCHIVE = "save"
_EXPORTED_BACKUP = "shared-save"
_INDEX = "_pcsx2_index"
_INDEX_BACKUP = "root-index.backup"
_MAX_INDEX_SIZE = 8 * 1024 * 1024
_MAX_JOURNAL_SIZE = 64 * 1024
_MAX_TREE_ENTRIES = 20_000
_MAX_SAVE_BYTES = 64 * 1024 * 1024


@dataclass(frozen=True)
class FolderSaveIdentity:
    """Snapshot required to authorize one later folder-save operation."""

    card_path: str
    card_device: int
    card_inode: int
    superblock_sha256: str
    card_index_sha256: str | None
    save_name: str
    source_relative_path: str
    save_device: int
    save_inode: int
    tree_sha256: str


@dataclass(frozen=True)
class FolderSaveWriteResult:
    """Paths and verification state for a reversible save deletion.

    ``post_index_sha256`` is the authorized root-index state after this
    transaction and can be used to verify the next operation in a batch.
    """

    recovery_directory: str
    raw_save_backup: str
    extracted_save_backup: str
    journal_path: str
    backup_sha256: str
    post_index_sha256: str | None = None


class FolderMemoryCardWriteError(FolderMemoryCardError):
    """A safe folder-card write or recovery could not be completed."""


def _plain_directory(path: Path) -> os.stat_result:
    info = path.lstat()
    if not stat.S_ISDIR(info.st_mode) or _is_reparse_point(info):
        raise FolderMemoryCardWriteError("Folder-card path is linked or not a directory.")
    return info


def _is_reparse_point(info: os.stat_result) -> bool:
    return bool(
        getattr(info, "st_file_attributes", 0)
        & getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x400)
    )


def _identity(info: os.stat_result) -> tuple[int, int]:
    return info.st_dev, info.st_ino


def _hash_file(path: Path, expected: os.stat_result) -> str:
    try:
        named_before = path.lstat()
    except OSError as exc:
        raise FolderMemoryCardWriteError(
            f"Could not inspect save while verifying it: {exc}"
        ) from exc
    if not stat.S_ISREG(named_before.st_mode) or _is_reparse_point(named_before):
        raise FolderMemoryCardWriteError("Save changed while it was being verified.")
    differences = [
        field for field in ("st_size", "st_mtime_ns")
        if getattr(named_before, field) != getattr(expected, field)
    ]
    if expected.st_ino and _identity(named_before) != _identity(expected):
        differences.extend(("st_dev", "st_ino"))
    if differences:
        raise FolderMemoryCardWriteError(
            "Save changed while it was being verified "
            f"(directory entry differs in: {', '.join(differences)})."
        )
    if not named_before.st_ino:
        raise FolderMemoryCardWriteError(
            "Filesystem does not provide a stable identity for the save file."
        )
    flags = os.O_RDONLY | getattr(os, "O_BINARY", 0) | getattr(os, "O_NOFOLLOW", 0)
    try:
        descriptor = os.open(path, flags)
        digest = hashlib.sha256()
        with os.fdopen(descriptor, "rb") as stream:
            opened = os.fstat(stream.fileno())
            if (
                not stat.S_ISREG(opened.st_mode)
                or _is_reparse_point(opened)
                or _identity(opened) != _identity(named_before)
                or opened.st_size != named_before.st_size
                or opened.st_mtime_ns != named_before.st_mtime_ns
            ):
                raise FolderMemoryCardWriteError("Save changed while it was being verified.")
            while True:
                block = stream.read(1024 * 1024)
                if not block:
                    break
                digest.update(block)
            final = os.fstat(stream.fileno())
            named = path.lstat()
            if (
                _identity(final) != _identity(named_before)
                or final.st_size != named_before.st_size
                or final.st_mtime_ns != named_before.st_mtime_ns
                or _identity(named) != _identity(named_before)
            ):
                raise FolderMemoryCardWriteError("Save changed while it was being verified.")
        return digest.hexdigest()
    except FolderMemoryCardWriteError:
        raise
    except OSError as exc:
        raise FolderMemoryCardWriteError(f"Could not verify save file: {exc}") from exc


def _tree_digest(root: Path) -> str:
    """Hash a bounded, link-free tree including file bytes and entry metadata."""
    digest = hashlib.sha256()
    entry_count = 0
    total_bytes = 0

    def visit(directory: Path, relative: str) -> None:
        nonlocal entry_count, total_bytes
        before = _plain_directory(directory)
        try:
            entries = sorted(os.scandir(directory), key=lambda entry: entry.name)
        except OSError as exc:
            raise FolderMemoryCardWriteError(f"Could not enumerate save tree: {exc}") from exc
        for entry in entries:
            entry_count += 1
            if entry_count > _MAX_TREE_ENTRIES:
                raise FolderMemoryCardWriteError("Save tree exceeds the safe entry limit.")
            path = Path(entry.path)
            name = entry.name
            try:
                name_bytes = name.encode("utf-8", "strict")
                info = entry.stat(follow_symlinks=False)
            except (OSError, UnicodeError) as exc:
                raise FolderMemoryCardWriteError("Save tree changed or has an invalid name.") from exc
            if _is_reparse_point(info):
                raise FolderMemoryCardWriteError("Save tree contains a linked filesystem entry.")
            item_relative = f"{relative}/{name}" if relative else name
            digest.update(b"D" if stat.S_ISDIR(info.st_mode) else b"F")
            digest.update(len(name_bytes).to_bytes(4, "big"))
            digest.update(name_bytes)
            digest.update(
                f"{stat.S_IMODE(info.st_mode)}:{info.st_size}:{info.st_mtime_ns}".encode()
            )
            if stat.S_ISDIR(info.st_mode):
                visit(path, item_relative)
            elif stat.S_ISREG(info.st_mode):
                total_bytes += info.st_size
                if total_bytes > _MAX_SAVE_BYTES:
                    raise FolderMemoryCardWriteError("Save tree exceeds the safe size limit.")
                digest.update(_hash_file(path, info).encode("ascii"))
            else:
                raise FolderMemoryCardWriteError("Save tree contains a special filesystem entry.")
        after = directory.lstat()
        if (
            _identity(before) != _identity(after)
            or before.st_mtime_ns != after.st_mtime_ns
            or before.st_ctime_ns != after.st_ctime_ns
        ):
            raise FolderMemoryCardWriteError("Save tree changed while it was being verified.")

    visit(root, "")
    return digest.hexdigest()


def _sync_tree(root: Path) -> None:
    """Flush existing save data and directory entries before the atomic move."""
    if os.name == "nt":
        backend = _WindowsBackend()

        def sync(directory):
            with backend.open_directory(directory) as opened:
                for entry in os.scandir(directory):
                    info = entry.stat(follow_symlinks=False)
                    if _is_reparse_point(info):
                        raise FolderMemoryCardWriteError(
                            "Save tree contains a linked filesystem entry."
                        )
                    path = Path(entry.path)
                    if stat.S_ISDIR(info.st_mode):
                        sync(path)
                    elif stat.S_ISREG(info.st_mode):
                        handle = _windows.open_path(
                            path,
                            access=(
                                _windows.FILE_READ_ATTRIBUTES | _windows.FILE_READ_DATA
                                | _windows.FILE_WRITE_DATA
                            ),
                            share=_windows.FILE_SHARE_READ,
                            flags=_windows.FILE_FLAG_OPEN_REPARSE_POINT,
                        )
                        try:
                            identity, attributes = _windows.identity(handle)
                            if (attributes & _windows.FILE_ATTRIBUTE_REPARSE_POINT
                                    or attributes & _windows.FILE_ATTRIBUTE_DIRECTORY):
                                raise FolderMemoryCardWriteError(
                                    "Save changed while being synchronized."
                                )
                            _windows.flush_file(handle)
                        finally:
                            _windows.kernel32.CloseHandle(handle)
                # Best effort only on Windows; directory-handle flushes do
                # not establish portable directory-entry durability.
                backend.flush_directory(opened)

        try:
            sync(root)
        except (OSError, FolderCardTransactionError) as exc:
            raise FolderMemoryCardWriteError(
                f"Could not synchronize save data: {exc}"
            ) from exc
        return
    directory_fd, _ = _open_directory(root)
    try:
        for entry in os.scandir(directory_fd):
            name = entry.name
            info = entry.stat(follow_symlinks=False)
            if _is_reparse_point(info):
                raise FolderMemoryCardWriteError("Save tree contains a linked filesystem entry.")
            if stat.S_ISDIR(info.st_mode):
                _sync_tree(root / name)
            elif stat.S_ISREG(info.st_mode):
                flags = os.O_RDONLY | getattr(os, "O_BINARY", 0) | getattr(os, "O_NOFOLLOW", 0)
                descriptor = os.open(name, flags, dir_fd=directory_fd)
                try:
                    opened = os.fstat(descriptor)
                    if _identity(opened) != _identity(info) or not stat.S_ISREG(opened.st_mode):
                        raise FolderMemoryCardWriteError("Save changed while being synchronized.")
                    os.fsync(descriptor)
                finally:
                    os.close(descriptor)
            else:
                raise FolderMemoryCardWriteError("Save tree contains a special filesystem entry.")
        _sync_directory(directory_fd)
    except OSError as exc:
        raise FolderMemoryCardWriteError(f"Could not synchronize save data: {exc}") from exc
    finally:
        os.close(directory_fd)


def _select_save(inspection, save_name: str):
    if not isinstance(save_name, str) or not save_name:
        raise FolderMemoryCardWriteError("An exact save directory ID is required.")
    matches = [save for save in inspection.saves if save.name == save_name]
    if len(matches) != 1:
        raise FolderMemoryCardWriteError("Save directory ID does not match exactly one save.")
    save = matches[0]
    components = Path(save.source_relative_path).parts
    if len(components) != 1 or components[0] in {"", ".", ".."}:
        raise FolderMemoryCardWriteError("Save maps to an unsafe host directory.")
    return save


def folder_save_identity(card_path, save_name: str) -> FolderSaveIdentity:
    """Return a content-validated identity snapshot to confirm a future write."""
    try:
        inspection = inspect_folder_memory_card(card_path)
        root = Path(inspection.path)
        root_info = _plain_directory(root)
        save = _select_save(inspection, save_name)
        save_path = root / save.source_relative_path
        save_info = _plain_directory(save_path)
        superblock = root / _SUPERBLOCK
        superblock_info = superblock.lstat()
        if not stat.S_ISREG(superblock_info.st_mode) or _is_reparse_point(superblock_info):
            raise FolderMemoryCardWriteError("Folder-card superblock changed.")
        superblock_hash = _hash_file(superblock, superblock_info)
        card_index = root / "_pcsx2_index"
        try:
            index_info = card_index.lstat()
        except FileNotFoundError:
            index_hash = None
        else:
            if not stat.S_ISREG(index_info.st_mode) or _is_reparse_point(index_info):
                raise FolderMemoryCardWriteError("Folder-card ordering metadata is linked or invalid.")
            index_hash = _hash_file(card_index, index_info)
        tree_hash = _tree_digest(save_path)
        return FolderSaveIdentity(
            card_path=str(root),
            card_device=root_info.st_dev,
            card_inode=root_info.st_ino,
            superblock_sha256=superblock_hash,
            card_index_sha256=index_hash,
            save_name=save.name,
            source_relative_path=save.source_relative_path,
            save_device=save_info.st_dev,
            save_inode=save_info.st_ino,
            tree_sha256=tree_hash,
        )
    except FolderMemoryCardWriteError:
        raise
    except FolderMemoryCardError:
        raise
    except (OSError, ValueError, TypeError) as exc:
        raise FolderMemoryCardWriteError(f"Could not snapshot folder-card save: {exc}") from exc


def _check_expected(card_path, save_name, expected_identity) -> FolderSaveIdentity:
    if not isinstance(expected_identity, FolderSaveIdentity):
        raise FolderMemoryCardWriteError("A fresh save identity confirmation is required.")
    current = folder_save_identity(card_path, save_name)
    if current != expected_identity:
        raise FolderMemoryCardWriteError(
            "Folder card or selected save changed after confirmation; no change was made."
        )
    return current


def _open_directory(path: Path) -> tuple[int, os.stat_result]:
    flags = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | getattr(os, "O_NOFOLLOW", 0)
    descriptor = os.open(path, flags)
    info = os.fstat(descriptor)
    named = path.lstat()
    if (
        not stat.S_ISDIR(info.st_mode)
        or _is_reparse_point(info)
        or _identity(info) != _identity(named)
    ):
        os.close(descriptor)
        raise FolderMemoryCardWriteError("Folder-card directory changed while opening.")
    return descriptor, info


def _require_linux_rename_noreplace() -> None:
    if os.name != "posix" or not hasattr(ctypes.CDLL(None), "renameat2"):
        raise FolderMemoryCardWriteError(
            "Safe no-overwrite directory moves require Linux renameat2; this platform is unsupported."
        )


def _rename_noreplace(source_fd: int, source_name: str, dest_fd: int, dest_name: str) -> None:
    _require_linux_rename_noreplace()
    libc = ctypes.CDLL(None, use_errno=True)
    renameat2 = libc.renameat2
    renameat2.argtypes = [ctypes.c_int, ctypes.c_char_p, ctypes.c_int, ctypes.c_char_p, ctypes.c_uint]
    renameat2.restype = ctypes.c_int
    result = renameat2(
        source_fd, os.fsencode(source_name), dest_fd, os.fsencode(dest_name), 1
    )
    if result != 0:
        error = ctypes.get_errno()
        raise OSError(error, os.strerror(error), source_name)


def _sync_directory(descriptor: int) -> None:
    os.fsync(descriptor)


def _read_index(path: Path) -> bytes | None:
    try:
        info = path.lstat()
    except FileNotFoundError:
        return None
    if not stat.S_ISREG(info.st_mode) or _is_reparse_point(info) or info.st_size > _MAX_INDEX_SIZE:
        raise FolderMemoryCardWriteError("Root index is linked, invalid, or too large.")
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_BINARY", 0)
    with os.fdopen(os.open(path, flags), "rb") as stream:
        opened = os.fstat(stream.fileno())
        raw = stream.read(_MAX_INDEX_SIZE + 1)
        final = os.fstat(stream.fileno())
    named = path.lstat()
    if (
        _identity(opened) != _identity(info)
        or _identity(named) != _identity(info)
        or opened.st_size != info.st_size
        or final.st_size != info.st_size
        or final.st_mtime_ns != info.st_mtime_ns
        or final.st_ctime_ns != info.st_ctime_ns
        or len(raw) != info.st_size
    ):
        raise FolderMemoryCardWriteError("Root index changed while reading.")
    return raw


def _index_without_entry(raw: bytes, selected: str) -> bytes:
    """Accept only a small, unambiguous subset of the upstream YAML format."""
    try:
        text = raw.decode("ascii")
    except UnicodeDecodeError as exc:
        raise FolderMemoryCardWriteError("Unsupported root index YAML: non-ASCII text.") from exc
    if any((ord(c) < 32 and c not in "\r\n") or ord(c) == 127 for c in text):
        raise FolderMemoryCardWriteError("Unsupported root index YAML: control character.")
    header = re.compile(r"([A-Za-z_$][A-Za-z0-9_.$+-]*):(?:[ ]+(?:#.*)?|)$")
    field = re.compile(r"  ([A-Za-z_$][A-Za-z0-9_.$+-]*):[ ]+[-+]?[0-9]+(?:[ ]+(?:#.*)?|)$")
    seen = set()
    fields = set()
    active = None
    kept = []
    for line in text.splitlines(keepends=True):
        body = line.removesuffix("\n").removesuffix("\r")
        if "\r" in body or any(ord(c) < 32 and c != "\t" for c in body):
            raise FolderMemoryCardWriteError("Unsupported root index YAML.")
        if not body.strip() or body.lstrip(" ").startswith("#"):
            kept.append(line)
            continue
        match = header.fullmatch(body)
        if match:
            active = match.group(1)
            if active in seen:
                raise FolderMemoryCardWriteError("Duplicate root index key.")
            seen.add(active)
            fields = set()
            if active != selected:
                kept.append(line)
            continue
        match = field.fullmatch(body)
        if match and active is not None:
            key = match.group(1)
            if key in fields:
                raise FolderMemoryCardWriteError("Duplicate root index field.")
            fields.add(key)
            if active != selected:
                kept.append(line)
            continue
        raise FolderMemoryCardWriteError("Unsupported or malformed root index YAML.")
    return "".join(kept).encode("ascii")


def _index_hash(raw: bytes | None) -> str | None:
    return None if raw is None else hashlib.sha256(raw).hexdigest()


def _write_index_file(directory_fd: int, name: str, raw: bytes, mode: int = 0o600) -> None:
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0)
    with os.fdopen(os.open(name, flags, mode, dir_fd=directory_fd), "wb") as stream:
        os.fchmod(stream.fileno(), mode)
        stream.write(raw)
        stream.flush()
        os.fsync(stream.fileno())
    _sync_directory(directory_fd)


def _replace_index(root: Path, card_fd: int, recovery: Path, recovery_fd: int,
                   expected: bytes, replacement: bytes) -> None:
    """Replace via no-overwrite moves, retaining any displaced file on failure."""
    if _read_index(root / _INDEX) != expected:
        raise FolderMemoryCardWriteError("Root index changed externally; no index update was made.")
    token = secrets.token_hex(12)
    staged = f"index-staged-{token}"
    displaced = f"index-displaced-{token}"
    mode = stat.S_IMODE((root / _INDEX).lstat().st_mode)
    _write_index_file(recovery_fd, staged, replacement, mode)
    if _read_index(recovery / staged) != replacement:
        raise FolderMemoryCardWriteError("Staged root index failed verification.")
    moved = False
    try:
        _rename_noreplace(card_fd, _INDEX, recovery_fd, displaced)
        moved = True
        _sync_directory(card_fd)
        _sync_directory(recovery_fd)
        if _read_index(recovery / displaced) != expected:
            raise FolderMemoryCardWriteError("Root index changed externally during update.")
        _rename_noreplace(recovery_fd, staged, card_fd, _INDEX)
        _sync_directory(card_fd)
        _sync_directory(recovery_fd)
        if _read_index(root / _INDEX) != replacement:
            raise FolderMemoryCardWriteError("Installed root index failed verification.")
        os.unlink(displaced, dir_fd=recovery_fd)
        _sync_directory(recovery_fd)
    except BaseException:
        if moved:
            try:
                _rename_noreplace(recovery_fd, displaced, card_fd, _INDEX)
                _sync_directory(card_fd)
                _sync_directory(recovery_fd)
            except OSError:
                pass
        raise


def _interrupted_index_pair(recovery: Path, journal: dict, original: bytes | None,
                            updated: bytes | None, archive_exists: bool) -> str | None:
    """Identify one unambiguous in-flight replacement, retaining both files."""
    if (journal["version"] != 2 or not archive_exists or original is None
            or updated is None or original == updated):
        return None
    if journal["status"] == "prepared":
        displaced_bytes, staged_bytes = original, updated
    elif journal["status"] == "restoring":
        displaced_bytes, staged_bytes = updated, original
    else:
        return None
    names = [entry.name for entry in os.scandir(recovery)
             if entry.name.startswith(("index-displaced-", "index-staged-"))]
    displaced = [name for name in names if name.startswith("index-displaced-")]
    staged = [name for name in names if name.startswith("index-staged-")]
    if len(displaced) != 1 or len(staged) != 1:
        return None
    token = displaced[0].removeprefix("index-displaced-")
    if (not re.fullmatch(r"[0-9a-f]{24}", token)
            or staged[0] != f"index-staged-{token}"):
        return None
    if (_read_index(recovery / displaced[0]) != displaced_bytes
            or _read_index(recovery / staged[0]) != staged_bytes):
        return None
    return displaced[0]


def _write_journal(directory_fd: int, journal: dict) -> None:
    raw = json.dumps(journal, sort_keys=True, separators=(",", ":")).encode("utf-8")
    if len(raw) > _MAX_JOURNAL_SIZE:
        raise FolderMemoryCardWriteError("Recovery journal exceeds its safe size limit.")
    temp_name = f"journal-{secrets.token_hex(8)}.tmp"
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0)
    descriptor = os.open(temp_name, flags, 0o600, dir_fd=directory_fd)
    try:
        with os.fdopen(descriptor, "wb") as stream:
            stream.write(raw)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temp_name, _JOURNAL, src_dir_fd=directory_fd, dst_dir_fd=directory_fd)
        _sync_directory(directory_fd)
    except BaseException:
        try:
            os.unlink(temp_name, dir_fd=directory_fd)
        except OSError:
            pass
        raise


def _export_shared_backup(card_path: Path, save_name: str, export_parent: Path, save) -> Path:
    from .memory_card import extracted_save_identity

    export_dir = Path(export_folder_save_directory(card_path, save_name, export_parent))
    plan = extracted_save_identity(export_dir)
    expected_files = {}
    source_root = card_path / save.source_relative_path
    for item in save.files:
        source_path = source_root.joinpath(*item.source_relative_path.split("/")[1:])
        info = source_path.lstat()
        expected_files[item.relative_path] = (
            item.size_bytes, _hash_file(source_path, info)
        )
    actual_files = {
        item.relative_path: (item.size_bytes, item.sha256)
        for item in plan.files
    }
    if actual_files != expected_files:
        raise FolderMemoryCardWriteError(
            "Shared extracted-save backup does not match the inspected save contents."
        )
    return export_dir


def _windows_append_state(directory: Path, status: str) -> None:
    backend = _WindowsBackend()
    with backend.open_directory(directory) as opened:
        backend.append_record(
            opened, "states.jsonl",
            (json.dumps({"status": status}, separators=(",", ":")) + "\n").encode("ascii"),
        )
        backend.flush_directory(opened)


def _windows_index_replace(root: Path, recovery: Path, replacement: bytes) -> Path:
    backend = _WindowsBackend()
    token = secrets.token_hex(12)
    name = f"index-transaction-{token}"
    with backend.open_directory(recovery) as opened:
        index_recovery = backend.create_directory_exclusive(opened, name)
    index_recovery.close()
    transaction = FolderCardIndexTransaction(root, recovery / name)
    try:
        transaction.replace_index(replacement)
    except (OSError, FolderCardTransactionError) as exc:
        try:
            transaction.recover()
        except (OSError, FolderCardTransactionError):
            pass
        raise FolderMemoryCardWriteError(
            f"Root index transaction did not complete; retain recovery data: {exc}"
        ) from exc
    return recovery / name


def _delete_folder_save_windows(
    current: FolderSaveIdentity, save_name: str, updated_index: bytes | None
) -> FolderSaveWriteResult:
    root = Path(current.card_path)
    host_name = Path(current.source_relative_path).name
    original_index = _read_index(root / _INDEX)
    inspection = inspect_folder_memory_card(root)
    save = _select_save(inspection, save_name)
    support, reason = folder_card_write_support(root)
    if not support:
        raise FolderMemoryCardWriteError(reason)
    backend = _WindowsBackend()
    parent = root.parent
    operation_path = None
    moved = False
    try:
        with backend.open_directory(parent) as parent_handle:
            card_stat = root.lstat()
            if (card_stat.st_dev, card_stat.st_ino) != (
                current.card_device, current.card_inode
            ):
                raise FolderMemoryCardWriteError("Folder card changed before deletion.")
            source_stat = (root / host_name).lstat()
            if (
                not stat.S_ISDIR(source_stat.st_mode)
                or _is_reparse_point(source_stat)
                or (source_stat.st_dev, source_stat.st_ino)
                != (current.save_device, current.save_inode)
                or _tree_digest(root / host_name) != current.tree_sha256
            ):
                raise FolderMemoryCardWriteError("Selected save changed before deletion.")
            for _attempt in range(8):
                operation_name = (
                    f".{root.name}-folder-card-recovery-{secrets.token_hex(12)}"
                )
                try:
                    operation_handle = backend.create_directory_exclusive(
                        parent_handle, operation_name,
                    )
                except FileExistsError:
                    continue
                operation_path = parent / operation_name
                backend.flush_directory(parent_handle)
                break
            else:
                raise FolderMemoryCardWriteError(
                    "Could not reserve a unique folder-card recovery directory."
                )
            with operation_handle:
                journal = {
                    "format": "ps2mm-folder-save-recovery",
                    "version": 2,
                    "operation": "delete",
                    "status": "prepared",
                    "card_path": str(root),
                    "card_device": current.card_device,
                    "card_inode": current.card_inode,
                    "superblock_sha256": current.superblock_sha256,
                    "card_index_sha256": current.card_index_sha256,
                    "post_index_sha256": _index_hash(updated_index),
                    "save_name": current.save_name,
                    "source_relative_path": current.source_relative_path,
                    "save_device": current.save_device,
                    "save_inode": current.save_inode,
                    "tree_sha256": current.tree_sha256,
                    "operation_directory": operation_name,
                }
                if original_index is not None:
                    backend.create_exclusive(
                        operation_handle, _INDEX_BACKUP, original_index,
                    )
                    if backend.read_file(operation_handle, _INDEX_BACKUP) != original_index:
                        raise FolderMemoryCardWriteError(
                            "Root index backup failed verification."
                        )
                journal_raw = (
                    json.dumps(journal, sort_keys=True, separators=(",", ":"))
                    .encode("utf-8")
                )
                backend.create_exclusive(operation_handle, _JOURNAL, journal_raw)
                backend.create_exclusive(operation_handle, "states.jsonl", b"")
                backend.flush_directory(operation_handle)
                export_parent = operation_path / _EXPORTED_BACKUP
                export_parent.mkdir(mode=0o700)
                exported = _export_shared_backup(root, save_name, export_parent, save)
                _sync_tree(exported)
                backend.flush_directory(operation_handle)
                if folder_save_identity(root, save_name) != current:
                    raise FolderMemoryCardWriteError(
                        "Selected save changed while preparing its backup."
                    )
                with backend.open_directory(root) as card_handle:
                    if backend.identity(card_handle)[0] != backend.identity(operation_handle)[0]:
                        raise FolderMemoryCardWriteError(
                            "Recovery directory is not on the card's NTFS volume."
                        )
                    card_stat = root.lstat()
                    source_stat = (root / host_name).lstat()
                    if (
                        (card_stat.st_dev, card_stat.st_ino)
                        != (current.card_device, current.card_inode)
                        or not stat.S_ISDIR(source_stat.st_mode)
                        or _is_reparse_point(source_stat)
                        or (source_stat.st_dev, source_stat.st_ino)
                        != (current.save_device, current.save_inode)
                        or _tree_digest(root / host_name) != current.tree_sha256
                    ):
                        raise FolderMemoryCardWriteError(
                            "Card or selected save changed while preparing its backup."
                        )
                    _sync_tree(root / host_name)
                    if folder_save_identity(root, save_name) != current:
                        raise FolderMemoryCardWriteError(
                            "Selected save changed before the atomic move."
                        )
                    source_identity = backend.path_identity(root / host_name)
                    backend.move_noreplace(
                        root / host_name, operation_handle, _SAVE_ARCHIVE, source_identity,
                    )
                    moved = True
                    backend.flush_directory(card_handle)
                    backend.flush_directory(operation_handle)
                    _windows_append_state(operation_path, "save_moved")
                    archived = operation_path / _SAVE_ARCHIVE
                    archived_info = _plain_directory(archived)
                    if (
                        (archived_info.st_dev, archived_info.st_ino)
                        != (source_stat.st_dev, source_stat.st_ino)
                        or _tree_digest(archived) != current.tree_sha256
                    ):
                        raise FolderMemoryCardWriteError(
                            "Moved save failed verification; preserve recovery data."
                        )
                    if original_index != updated_index and original_index is not None:
                        _windows_index_replace(root, operation_path, updated_index)
                    elif _read_index(root / _INDEX) != original_index:
                        raise FolderMemoryCardWriteError(
                            "Root index changed before deletion completed."
                        )
                    _windows_append_state(operation_path, "index_updated")
                    _windows_append_state(operation_path, "deleted")
                    return FolderSaveWriteResult(
                        recovery_directory=str(operation_path),
                        raw_save_backup=str(archived),
                        extracted_save_backup=str(exported),
                        journal_path=str(operation_path / _JOURNAL),
                        backup_sha256=current.tree_sha256,
                        post_index_sha256=_index_hash(updated_index),
                    )
    except (FolderMemoryCardWriteError, OSError, ValueError, TypeError) as exc:
        if operation_path is not None:
            detail = (
                " The original save or its verified backup may be in the recovery directory; "
                "preserve it for recovery."
                if moved else
                " Preparation data was retained if created; inspect it before retrying."
            )
            raise FolderMemoryCardWriteError(f"{exc}{detail}") from exc
        if isinstance(exc, FolderMemoryCardWriteError):
            raise
        raise FolderMemoryCardWriteError(
            f"Folder-card save deletion failed: {exc}"
        ) from exc


def delete_folder_save(
    card_path,
    save_name: str,
    *,
    expected_identity: FolderSaveIdentity,
) -> FolderSaveWriteResult:
    """Logically delete one save by moving it into verified sibling recovery.

    Pass an identity from :func:`folder_save_identity` obtained after the user
    reviews the exact save. PCSX2 and other writers must be closed. The original
    raw tree and a verified root-index backup are retained.
    """
    current = _check_expected(card_path, save_name, expected_identity)
    original_index = _read_index(Path(current.card_path) / _INDEX)
    if _index_hash(original_index) != current.card_index_sha256:
        raise FolderMemoryCardWriteError("Root index changed after confirmation.")
    updated_index = (
        _index_without_entry(original_index, Path(current.source_relative_path).name)
        if original_index is not None else None
    )
    if os.name == "nt":
        return _delete_folder_save_windows(current, save_name, updated_index)
    _require_linux_rename_noreplace()
    root = Path(current.card_path)
    save_name_on_host = Path(current.source_relative_path).name
    inspection = inspect_folder_memory_card(root)
    save = _select_save(inspection, save_name)
    parent = root.parent
    parent_fd = card_fd = None
    operation_fd = None
    operation_path = None
    operation_created = False
    moved = False
    try:
        parent_fd, parent_info = _open_directory(parent)
        card_fd, card_info = _open_directory(root)
        if (
            _identity(card_info) != (current.card_device, current.card_inode)
            or _identity(parent_info) != _identity(parent.lstat())
        ):
            raise FolderMemoryCardWriteError("Folder card path changed before deletion.")
        source_info = os.stat(save_name_on_host, dir_fd=card_fd, follow_symlinks=False)
        if (
            not stat.S_ISDIR(source_info.st_mode)
            or _is_reparse_point(source_info)
            or _identity(source_info) != (current.save_device, current.save_inode)
            or _tree_digest(root / save_name_on_host) != current.tree_sha256
        ):
            raise FolderMemoryCardWriteError("Selected save changed before deletion.")

        operation_name = f".{root.name}-folder-card-recovery-{secrets.token_hex(12)}"
        os.mkdir(operation_name, mode=0o700, dir_fd=parent_fd)
        operation_created = True
        _sync_directory(parent_fd)
        operation_path = parent / operation_name
        operation_fd, operation_info = _open_directory(operation_path)
        if operation_info.st_dev != card_info.st_dev:
            raise FolderMemoryCardWriteError(
                "Recovery directory is not on the card's filesystem; no save was moved."
            )

        journal = {
            "format": "ps2mm-folder-save-recovery",
            "version": 2,
            "operation": "delete",
            "status": "prepared",
            "card_path": str(root),
            "card_device": current.card_device,
            "card_inode": current.card_inode,
            "superblock_sha256": current.superblock_sha256,
            "card_index_sha256": current.card_index_sha256,
            "post_index_sha256": _index_hash(updated_index),
            "save_name": current.save_name,
            "source_relative_path": current.source_relative_path,
            "save_device": current.save_device,
            "save_inode": current.save_inode,
            "tree_sha256": current.tree_sha256,
            "operation_directory": operation_name,
        }
        if original_index is not None:
            _write_index_file(operation_fd, _INDEX_BACKUP, original_index)
            if _read_index(operation_path / _INDEX_BACKUP) != original_index:
                raise FolderMemoryCardWriteError("Root index backup failed verification.")
        _write_journal(operation_fd, journal)
        export_root = operation_path / _EXPORTED_BACKUP
        export_root.mkdir(mode=0o700)
        exported = _export_shared_backup(root, save_name, export_root, save)
        if folder_save_identity(root, save_name) != current:
            raise FolderMemoryCardWriteError(
                "Selected save changed while preparing its backup; no save was moved."
            )
        _sync_tree(root / save_name_on_host)
        if folder_save_identity(root, save_name) != current:
            raise FolderMemoryCardWriteError(
                "Selected save changed before the atomic move; no save was moved."
            )
        _rename_noreplace(card_fd, save_name_on_host, operation_fd, _SAVE_ARCHIVE)
        moved = True
        _sync_directory(card_fd)
        _sync_directory(operation_fd)
        archived = operation_path / _SAVE_ARCHIVE
        archived_info = _plain_directory(archived)
        if (
            _identity(archived_info) != (current.save_device, current.save_inode)
            or _tree_digest(archived) != current.tree_sha256
        ):
            raise FolderMemoryCardWriteError(
                f"Moved save is retained but did not verify; preserve recovery directory: {operation_path}"
            )
        if original_index != updated_index:
            _replace_index(root, card_fd, operation_path, operation_fd, original_index, updated_index)
        elif _read_index(root / _INDEX) != original_index:
            raise FolderMemoryCardWriteError("Root index changed before deletion completed.")
        journal["status"] = "deleted"
        _write_journal(operation_fd, journal)
        _sync_directory(parent_fd)
        return FolderSaveWriteResult(
            recovery_directory=str(operation_path),
            raw_save_backup=str(archived),
            extracted_save_backup=str(exported),
            journal_path=str(operation_path / _JOURNAL),
            backup_sha256=current.tree_sha256,
            post_index_sha256=_index_hash(updated_index),
        )
    except (FolderMemoryCardWriteError, OSError, ValueError, TypeError) as exc:
        if moved and operation_fd is not None and card_fd is not None:
            try:
                index_now = _read_index(root / _INDEX)
                if original_index != updated_index and index_now == updated_index:
                    _replace_index(root, card_fd, operation_path, operation_fd, updated_index, original_index)
                _rename_noreplace(operation_fd, _SAVE_ARCHIVE, card_fd, save_name_on_host)
                _sync_directory(card_fd)
                _sync_directory(operation_fd)
                moved = False
            except (OSError, FolderMemoryCardWriteError):
                pass
        if operation_created and operation_path:
            state = (
                f" Retained recovery data and journal: {operation_path}."
                if moved else
                f" Original save is in place; inspect retained preparation at {operation_path}."
            )
            raise FolderMemoryCardWriteError(f"{exc}{state}") from exc
        if isinstance(exc, FolderMemoryCardWriteError):
            raise
        raise FolderMemoryCardWriteError(f"Folder-card save deletion failed: {exc}") from exc
    finally:
        for descriptor in (operation_fd, card_fd, parent_fd):
            if descriptor is not None:
                os.close(descriptor)


def _load_journal(recovery_directory: Path) -> dict:
    info = _plain_directory(recovery_directory)
    journal_path = recovery_directory / _JOURNAL
    journal_info = journal_path.lstat()
    if (
        not stat.S_ISREG(journal_info.st_mode)
        or _is_reparse_point(journal_info)
        or journal_info.st_size > _MAX_JOURNAL_SIZE
    ):
        raise FolderMemoryCardWriteError("Recovery journal is missing, linked, or too large.")
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_BINARY", 0)
    descriptor = os.open(journal_path, flags)
    with os.fdopen(descriptor, "rb") as stream:
        raw = stream.read(_MAX_JOURNAL_SIZE + 1)
        opened = os.fstat(stream.fileno())
        if _identity(opened) != _identity(journal_info) or len(raw) > _MAX_JOURNAL_SIZE:
            raise FolderMemoryCardWriteError("Recovery journal changed while being read.")
    def unique_keys(items):
        parsed = {}
        for key, value in items:
            if key in parsed:
                raise ValueError("duplicate key")
            parsed[key] = value
        return parsed

    try:
        journal = json.loads(raw.decode("utf-8"), object_pairs_hook=unique_keys)
    except (UnicodeDecodeError, ValueError) as exc:
        raise FolderMemoryCardWriteError("Recovery journal is malformed.") from exc
    required = {
        "format", "version", "operation", "status", "card_path", "card_device",
        "card_inode", "superblock_sha256", "save_name", "source_relative_path",
        "card_index_sha256", "save_device", "save_inode", "tree_sha256",
        "operation_directory",
    }
    if (
        not isinstance(journal, dict)
        or set(journal) != (required | ({"post_index_sha256"} if journal.get("version") == 2 else set()))
        or journal["format"] != "ps2mm-folder-save-recovery"
        or journal["version"] not in {1, 2}
        or journal["operation"] != "delete"
        or journal["status"] not in {"prepared", "deleted", "restoring", "restored"}
        or not isinstance(journal["card_path"], str)
        or not Path(journal["card_path"]).is_absolute()
        or not isinstance(journal["source_relative_path"], str)
        or Path(journal["source_relative_path"]).name != journal["source_relative_path"]
        or journal["source_relative_path"] in {"", ".", ".."}
        or not isinstance(journal["operation_directory"], str)
        or recovery_directory.name != journal["operation_directory"]
        or (
            journal["card_index_sha256"] is not None
            and (
                not isinstance(journal["card_index_sha256"], str)
                or len(journal["card_index_sha256"]) != 64
                or any(c not in "0123456789abcdef" for c in journal["card_index_sha256"])
            )
        )
    ):
        raise FolderMemoryCardWriteError("Recovery journal fields are invalid.")
    if journal["version"] == 2:
        post_hash = journal["post_index_sha256"]
        if post_hash is not None and (
            not isinstance(post_hash, str)
            or len(post_hash) != 64
            or any(c not in "0123456789abcdef" for c in post_hash)
        ):
            raise FolderMemoryCardWriteError("Recovery journal fields are invalid.")
    root = Path(journal["card_path"])
    if root.resolve(strict=True) != root:
        raise FolderMemoryCardWriteError("Recorded card path is not canonical.")
    prefix = f".{root.name}-folder-card-recovery-"
    suffix = recovery_directory.name.removeprefix(prefix)
    if (
        not recovery_directory.name.startswith(prefix)
        or len(suffix) != 24
        or any(char not in "0123456789abcdef" for char in suffix)
        or recovery_directory.parent != root.parent
        or recovery_directory.resolve(strict=True) != recovery_directory
    ):
        raise FolderMemoryCardWriteError("Recovery directory is not the expected card sibling.")
    _plain_directory(recovery_directory)
    return journal


def folder_save_recovery_preview(recovery_directory) -> dict:
    """Return verified, non-mutating details for one retained save recovery."""
    recovery = Path(recovery_directory).expanduser().absolute()
    journal = _load_journal(recovery)
    if journal["version"] == 2 and journal["card_index_sha256"] is not None:
        index_backup = _read_index(recovery / _INDEX_BACKUP)
        if _index_hash(index_backup) != journal["card_index_sha256"]:
            raise FolderMemoryCardWriteError("Root index backup failed verification.")
    archived = recovery / _SAVE_ARCHIVE
    if archived.exists():
        info = _plain_directory(archived)
        if (
            info.st_dev != journal["save_device"]
            or info.st_ino != journal["save_inode"]
            or _tree_digest(archived) != journal["tree_sha256"]
        ):
            raise FolderMemoryCardWriteError("Retained save backup failed verification.")
    return {
        "card_path": journal["card_path"],
        "save_name": journal["save_name"],
        "tree_sha256": journal["tree_sha256"],
        "recovery_directory": str(recovery),
        "archived_save_present": archived.exists(),
    }


def _windows_recovery_states(recovery: Path) -> tuple[str, ...]:
    backend = _WindowsBackend()
    try:
        with backend.open_directory(recovery) as opened:
            raw = backend.read_file(opened, "states.jsonl")
    except FileNotFoundError:
        return ()
    lines = raw.splitlines(keepends=True)
    if lines and not lines[-1].endswith(b"\n"):
        lines.pop()
    states = []
    permitted = {
        None: {"save_moved"},
        "save_moved": {"index_updated", "restore_started"},
        "index_updated": {"deleted", "restore_started"},
        "deleted": {"restore_started"},
        "restore_started": {"index_restored"},
        "index_restored": {"save_restored"},
        "save_restored": {"restored"},
        "restored": set(),
    }
    current = None
    for line in lines:
        try:
            record = json.loads(line)
        except (UnicodeDecodeError, ValueError) as exc:
            raise FolderMemoryCardWriteError(
                "A complete folder-card recovery state is malformed."
            ) from exc
        if (
            not isinstance(record, dict) or set(record) != {"status"}
            or record["status"] not in permitted.get(current, set())
        ):
            raise FolderMemoryCardWriteError(
                "Folder-card recovery states are invalid or out of order."
            )
        current = record["status"]
        states.append(current)
    return tuple(states)


def _windows_restore_folder_save(
    recovery: Path, journal: dict, expected_save_name: str | None
) -> str:
    root = Path(journal["card_path"])
    if expected_save_name is not None and expected_save_name != journal["save_name"]:
        raise FolderMemoryCardWriteError(
            "Recovery save ID does not match the selected save."
        )
    support, reason = folder_card_write_support(root)
    if not support:
        raise FolderMemoryCardWriteError(reason)
    backend = _WindowsBackend()
    card_info = _plain_directory(root)
    if (
        (card_info.st_dev, card_info.st_ino)
        != (journal["card_device"], journal["card_inode"])
        or _hash_file(root / _SUPERBLOCK, (root / _SUPERBLOCK).lstat())
        != journal["superblock_sha256"]
    ):
        raise FolderMemoryCardWriteError(
            "Original card identity changed; restore was refused."
        )
    save_name = journal["source_relative_path"]
    archive = recovery / _SAVE_ARCHIVE
    restored = root / save_name
    original_index = None
    updated_index = None
    if journal["version"] == 2 and journal["card_index_sha256"] is not None:
        original_index = _read_index(recovery / _INDEX_BACKUP)
        if _index_hash(original_index) != journal["card_index_sha256"]:
            raise FolderMemoryCardWriteError("Root index backup failed verification.")
        updated_index = _index_without_entry(original_index, save_name)
    if journal["version"] == 2 and _index_hash(updated_index) != journal["post_index_sha256"]:
        raise FolderMemoryCardWriteError("Recovery journal index state failed verification.")

    with backend.open_directory(root) as card_handle, \
            backend.open_directory(recovery) as recovery_handle:
        if backend.identity(card_handle)[0] != backend.identity(recovery_handle)[0]:
            raise FolderMemoryCardWriteError(
                "Card and recovery data are no longer on the same NTFS volume."
            )
        states = _windows_recovery_states(recovery)
        # Complete any interrupted index swap before interpreting the card.
        for entry in recovery.iterdir():
            if not entry.name.startswith("index-transaction-"):
                continue
            transaction = FolderCardIndexTransaction(root, entry)
            try:
                allowed_index_hashes = {
                    _index_hash(original_index),
                    _index_hash(updated_index),
                }
                if states and states[-1] == "restore_started":
                    allowed_index_hashes.add(None)
                transaction.recover(
                    allowed_subsequent_index_hashes=allowed_index_hashes
                )
            except FolderCardTransactionError as exc:
                raise FolderMemoryCardWriteError(
                    "Root index changed externally or its transaction state is "
                    "inconsistent; all recovery data was preserved."
                ) from exc
        archive_exists = archive.exists()
        restored_exists = restored.exists()
        if archive_exists and restored_exists:
            raise FolderMemoryCardWriteError(
                "Both save locations exist; recovery will not overwrite either and "
                "requires manual review."
            )
        if not archive_exists and not restored_exists:
            raise FolderMemoryCardWriteError(
                "Retained save is missing; recovery data was not changed."
            )
        save_path = archive if archive_exists else restored
        info = _plain_directory(save_path)
        if (
            info.st_dev != journal["save_device"]
            or info.st_ino != journal["save_inode"]
            or _tree_digest(save_path) != journal["tree_sha256"]
        ):
            raise FolderMemoryCardWriteError("Save failed verification; restore was refused.")
        if restored_exists:
            if not any(state in states for state in ("restore_started", "save_restored", "restored")):
                raise FolderMemoryCardWriteError(
                    "The save path changed outside a recorded restore; preserve recovery data."
                )
            if _read_index(root / _INDEX) != original_index:
                raise FolderMemoryCardWriteError(
                    "Root index changed externally; recovery data was preserved."
                )
            if states[-1] != "restored":
                if states[-1] == "restore_started":
                    _windows_append_state(recovery, "index_restored")
                    _windows_append_state(recovery, "save_restored")
                elif states[-1] == "index_restored":
                    _windows_append_state(recovery, "save_restored")
                _windows_append_state(recovery, "restored")
            return str(restored)

        current_index = _read_index(root / _INDEX)
        allowed_indexes = [updated_index]
        if not states or states[-1] in {
            "save_moved", "index_updated", "restore_started", "index_restored",
        }:
            allowed_indexes.append(original_index)
        if current_index not in allowed_indexes:
            raise FolderMemoryCardWriteError(
                "Root index changed externally; recovery data was preserved."
            )
        if not states:
            _windows_append_state(recovery, "save_moved")
            states = ("save_moved",)
        if not states or states[-1] not in {"restore_started", "index_restored"}:
            _windows_append_state(recovery, "restore_started")
        if current_index != original_index:
            if original_index is None:
                raise FolderMemoryCardWriteError(
                    "Original root index is unavailable; recovery data was preserved."
                )
            _windows_index_replace(root, recovery, original_index)
        if _read_index(root / _INDEX) != original_index:
            raise FolderMemoryCardWriteError(
                "Restored root index failed verification; recovery data was preserved."
            )
        states = _windows_recovery_states(recovery)
        if states[-1] == "restore_started":
            _windows_append_state(recovery, "index_restored")
        archived_identity = backend.path_identity(archive)
        backend.move_noreplace(
            archive, card_handle, save_name, archived_identity,
        )
        backend.flush_directory(recovery_handle)
        backend.flush_directory(card_handle)
        if _tree_digest(restored) != journal["tree_sha256"]:
            raise FolderMemoryCardWriteError(
                "Restored save failed verification; preserve both recovery paths."
            )
        _windows_append_state(recovery, "save_restored")
        _windows_append_state(recovery, "restored")
        return str(restored)


def restore_folder_save(
    recovery_directory, *, expected_save_name: str | None = None
) -> str:
    """Resume restoration only when recorded index and save identities still match."""
    recovery = Path(recovery_directory).expanduser().absolute()
    journal = _load_journal(recovery)
    if os.name == "nt":
        return _windows_restore_folder_save(recovery, journal, expected_save_name)
    _require_linux_rename_noreplace()
    if expected_save_name is not None and expected_save_name != journal["save_name"]:
        raise FolderMemoryCardWriteError(
            "Recovery save ID does not match the selected save."
        )
    root = Path(journal["card_path"])
    card_info = _plain_directory(root)
    if (
        _identity(card_info) != (journal["card_device"], journal["card_inode"])
        or _hash_file(root / _SUPERBLOCK, (root / _SUPERBLOCK).lstat())
        != journal["superblock_sha256"]
    ):
        raise FolderMemoryCardWriteError("Original card identity changed; restore was refused.")
    source_name = journal["source_relative_path"]
    archived = recovery / _SAVE_ARCHIVE
    restored = root / source_name

    def exists(path):
        try:
            path.lstat()
            return True
        except FileNotFoundError:
            return False

    def verify_save(path):
        info = _plain_directory(path)
        if (
            _identity(info) != (journal["save_device"], journal["save_inode"])
            or _tree_digest(path) != journal["tree_sha256"]
        ):
            raise FolderMemoryCardWriteError("Save failed verification; restore was refused.")

    archive_exists = exists(archived)
    source_exists = exists(restored)
    if source_exists and (archive_exists or journal["status"] not in {"restoring", "restored"}):
        raise FolderMemoryCardWriteError(
            "Original save path is occupied; recovery will not overwrite it."
        )
    if not archive_exists and not source_exists:
        raise FolderMemoryCardWriteError("Retained save is missing; restore was refused.")
    if journal["status"] == "restored" and archive_exists:
        raise FolderMemoryCardWriteError("Restored save state is inconsistent; restore was refused.")
    verify_save(archived if archive_exists else restored)
    if any(
        save.name == journal["save_name"]
        and (not source_exists or save.source_relative_path != source_name)
        for save in inspect_folder_memory_card(root).saves
    ):
        raise FolderMemoryCardWriteError(
            "A save with this logical directory ID already exists; restore was refused."
        )
    original_index = updated_index = None
    if journal["version"] == 2:
        if journal["card_index_sha256"] is not None:
            original_index = _read_index(recovery / _INDEX_BACKUP)
            if _index_hash(original_index) != journal["card_index_sha256"]:
                raise FolderMemoryCardWriteError("Root index backup failed verification.")
            updated_index = _index_without_entry(original_index, journal["source_relative_path"])
        if _index_hash(updated_index) != journal["post_index_sha256"]:
            raise FolderMemoryCardWriteError("Recovery journal index state failed verification.")
        index_now = _read_index(root / _INDEX)
        allowed = [updated_index]
        if journal["status"] in {"prepared", "restoring"} and archive_exists:
            allowed.append(original_index)
        if not archive_exists:
            allowed = [original_index]
        if (index_now not in allowed and not (
            index_now is None and _interrupted_index_pair(
                recovery, journal, original_index, updated_index, archive_exists
            )
        )):
            raise FolderMemoryCardWriteError("Root index changed externally; restore was refused.")
    parent_fd = card_fd = recovery_fd = None
    try:
        parent_fd, _parent_info = _open_directory(root.parent)
        card_fd, opened_card = _open_directory(root)
        recovery_fd, _recovery_info = _open_directory(recovery)
        if _identity(opened_card) != _identity(card_info):
            raise FolderMemoryCardWriteError("Original card changed while opening for restore.")
        if exists(archived) != archive_exists or exists(restored) != source_exists:
            raise FolderMemoryCardWriteError(
                "Save location changed; recovery will not overwrite it."
            )
        verify_save(archived if archive_exists else restored)
        if journal["version"] == 2:
            index_now = _read_index(root / _INDEX)
            allowed = [updated_index]
            if journal["status"] in {"prepared", "restoring"} and archive_exists:
                allowed.append(original_index)
            if not archive_exists:
                allowed = [original_index]
            if index_now not in allowed:
                displaced = (
                    _interrupted_index_pair(
                        recovery, journal, original_index, updated_index, archive_exists
                    ) if index_now is None else None
                )
                if displaced is None:
                    raise FolderMemoryCardWriteError("Root index changed externally; restore was refused.")
                expected_displaced = (
                    original_index if journal["status"] == "prepared" else updated_index
                )
                _rename_noreplace(recovery_fd, displaced, card_fd, _INDEX)
                _sync_directory(recovery_fd)
                _sync_directory(card_fd)
                index_now = _read_index(root / _INDEX)
                if index_now != expected_displaced:
                    raise FolderMemoryCardWriteError(
                        "Recovered root index failed verification; restore was refused."
                    )
        if journal["status"] == "restored":
            return str(restored)
        if journal["status"] != "restoring":
            journal["status"] = "restoring"
            _write_journal(recovery_fd, journal)
        if archive_exists:
            if journal["version"] == 2 and index_now != original_index:
                _replace_index(root, card_fd, recovery, recovery_fd, updated_index, original_index)
            if journal["version"] == 2 and _read_index(root / _INDEX) != original_index:
                raise FolderMemoryCardWriteError("Root index changed externally; restore was refused.")
            _rename_noreplace(recovery_fd, _SAVE_ARCHIVE, card_fd, source_name)
        _sync_directory(recovery_fd)
        _sync_directory(card_fd)
        verify_save(restored)
        if journal["version"] == 2 and _read_index(root / _INDEX) != original_index:
            raise FolderMemoryCardWriteError("Root index changed externally; restore was refused.")
        journal["status"] = "restored"
        _write_journal(recovery_fd, journal)
        _sync_directory(parent_fd)
        return str(restored)
    except (FolderMemoryCardWriteError, OSError) as exc:
        if isinstance(exc, FolderMemoryCardWriteError):
            raise
        raise FolderMemoryCardWriteError(
            f"Could not restore folder-card save: {exc}; retain the recovery directory and retry."
        ) from exc
    finally:
        for descriptor in (recovery_fd, card_fd, parent_fd):
            if descriptor is not None:
                os.close(descriptor)
