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

This milestone only performs logical save deletion and exact restoration. It
does not rewrite guest metadata or `_pcsx2_index`. The original save tree is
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
import secrets
import stat

from .memory_card_folder import (
    FolderMemoryCardError,
    export_folder_save_directory,
    inspect_folder_memory_card,
)


_SUPERBLOCK = "_pcsx2_superblock"
_JOURNAL = "journal.json"
_SAVE_ARCHIVE = "save"
_EXPORTED_BACKUP = "shared-save"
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
    """Paths and verification state for a reversible save deletion."""

    recovery_directory: str
    raw_save_backup: str
    extracted_save_backup: str
    journal_path: str
    backup_sha256: str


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
    flags = os.O_RDONLY | getattr(os, "O_BINARY", 0) | getattr(os, "O_NOFOLLOW", 0)
    try:
        descriptor = os.open(path, flags)
        digest = hashlib.sha256()
        with os.fdopen(descriptor, "rb") as stream:
            opened = os.fstat(stream.fileno())
            if (
                not stat.S_ISREG(opened.st_mode)
                or _is_reparse_point(opened)
                or _identity(opened) != _identity(expected)
                or opened.st_size != expected.st_size
                or opened.st_mtime_ns != expected.st_mtime_ns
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
                _identity(final) != _identity(expected)
                or final.st_size != expected.st_size
                or final.st_mtime_ns != expected.st_mtime_ns
                or _identity(named) != _identity(expected)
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


def delete_folder_save(
    card_path,
    save_name: str,
    *,
    expected_identity: FolderSaveIdentity,
) -> FolderSaveWriteResult:
    """Logically delete one save by moving it into verified sibling recovery.

    Pass an identity from :func:`folder_save_identity` obtained after the user
    reviews the exact save. PCSX2 and other writers must be closed. The original
    raw tree is retained; no index or metadata file is rewritten.
    """
    current = _check_expected(card_path, save_name, expected_identity)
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
            "version": 1,
            "operation": "delete",
            "status": "prepared",
            "card_path": str(root),
            "card_device": current.card_device,
            "card_inode": current.card_inode,
            "superblock_sha256": current.superblock_sha256,
            "card_index_sha256": current.card_index_sha256,
            "save_name": current.save_name,
            "source_relative_path": current.source_relative_path,
            "save_device": current.save_device,
            "save_inode": current.save_inode,
            "tree_sha256": current.tree_sha256,
            "operation_directory": operation_name,
        }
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
        journal["status"] = "deleted"
        _write_journal(operation_fd, journal)
        _sync_directory(parent_fd)
        return FolderSaveWriteResult(
            recovery_directory=str(operation_path),
            raw_save_backup=str(archived),
            extracted_save_backup=str(exported),
            journal_path=str(operation_path / _JOURNAL),
            backup_sha256=current.tree_sha256,
        )
    except FolderMemoryCardWriteError as exc:
        if operation_created and operation_path:
            state = (
                f" Retained recovery data and journal: {operation_path}."
                if moved else
                f" Original save was not moved; inspect retained preparation at {operation_path}."
            )
            raise FolderMemoryCardWriteError(f"{exc}{state}") from exc
        raise
    except (OSError, ValueError, TypeError) as exc:
        suffix = f" Retained recovery workspace: {operation_path}." if operation_created else ""
        raise FolderMemoryCardWriteError(f"Folder-card save deletion failed: {exc}.{suffix}") from exc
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
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise FolderMemoryCardWriteError("Recovery journal is malformed.") from exc
    required = {
        "format", "version", "operation", "status", "card_path", "card_device",
        "card_inode", "superblock_sha256", "save_name", "source_relative_path",
        "card_index_sha256", "save_device", "save_inode", "tree_sha256",
        "operation_directory",
    }
    if (
        not isinstance(journal, dict)
        or set(journal) != required
        or journal["format"] != "ps2mm-folder-save-recovery"
        or journal["version"] != 1
        or journal["operation"] != "delete"
        or journal["status"] not in {"prepared", "deleted", "restored"}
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


def restore_folder_save(recovery_directory) -> str:
    """Restore a retained save only to its original card and absent host path."""
    _require_linux_rename_noreplace()
    recovery = Path(recovery_directory).expanduser().absolute()
    journal = _load_journal(recovery)
    if journal["status"] == "restored":
        raise FolderMemoryCardWriteError("This recovery operation was already restored.")
    root = Path(journal["card_path"])
    card_info = _plain_directory(root)
    if (
        _identity(card_info) != (journal["card_device"], journal["card_inode"])
        or _hash_file(root / _SUPERBLOCK, (root / _SUPERBLOCK).lstat())
        != journal["superblock_sha256"]
    ):
        raise FolderMemoryCardWriteError("Original card identity changed; restore was refused.")
    if any(save.name == journal["save_name"] for save in inspect_folder_memory_card(root).saves):
        raise FolderMemoryCardWriteError(
            "A save with this logical directory ID already exists; restore was refused."
        )
    archived = recovery / _SAVE_ARCHIVE
    archived_info = _plain_directory(archived)
    if (
        _identity(archived_info) != (journal["save_device"], journal["save_inode"])
        or _tree_digest(archived) != journal["tree_sha256"]
    ):
        raise FolderMemoryCardWriteError("Retained save failed verification; restore was refused.")
    source_name = journal["source_relative_path"]
    parent_fd = card_fd = recovery_fd = None
    try:
        parent_fd, _parent_info = _open_directory(root.parent)
        card_fd, opened_card = _open_directory(root)
        recovery_fd, _recovery_info = _open_directory(recovery)
        if _identity(opened_card) != _identity(card_info):
            raise FolderMemoryCardWriteError("Original card changed while opening for restore.")
        try:
            os.stat(source_name, dir_fd=card_fd, follow_symlinks=False)
        except FileNotFoundError:
            pass
        else:
            raise FolderMemoryCardWriteError(
                "Original save path is occupied; recovery will not overwrite it."
            )
        _rename_noreplace(recovery_fd, _SAVE_ARCHIVE, card_fd, source_name)
        _sync_directory(recovery_fd)
        _sync_directory(card_fd)
        restored = root / source_name
        if _tree_digest(restored) != journal["tree_sha256"]:
            raise FolderMemoryCardWriteError(
                f"Restored save is retained at {restored} but failed verification."
            )
        journal["status"] = "restored"
        _write_journal(recovery_fd, journal)
        _sync_directory(parent_fd)
        return str(restored)
    except FolderMemoryCardWriteError:
        raise
    except OSError as exc:
        raise FolderMemoryCardWriteError(f"Could not restore folder-card save: {exc}") from exc
    finally:
        for descriptor in (recovery_fd, card_fd, parent_fd):
            if descriptor is not None:
                os.close(descriptor)
