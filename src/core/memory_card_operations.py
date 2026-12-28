"""Confirmed, recoverable deletion of a single PS2 memory-card save.

The caller must retain the preview for confirmation. Linux uses atomic path
exchange; Windows uses a journaled, handle-relative no-replace transaction.
"""

import ctypes
import hashlib
import json
import os
import secrets
import shutil
import stat
import sys
import tempfile
from dataclasses import asdict, dataclass, is_dataclass
from pathlib import Path

from src.core.memory_card import (
    MemoryCardError,
    _card_copies_match,
    _card_copies_match_descriptor,
    _card_reader,
    _close_exclusive_card_access,
    _exchange_card_paths,
    _is_reparse_point,
    _open_exclusive_card_access,
    _stable_card_identity,
    _sync_directory,
    backup_memcard,
    card_file_identity,
    export_save_directory,
    extracted_save_identity,
)
from src.core.memory_card_backend import MemoryCardSave, inspect_memory_card
from src.core.memory_card_copy import (
    MemoryCardCopyCancelled,
    MemoryCardCopyError,
    _resolve_card,
    copy_single_save,
)
from src.core.memory_card_folder import (
    export_folder_save_directory,
    inspect_folder_memory_card,
)
from src.core.memory_card_folder_import import FolderSaveImportResult
from src.core.memory_card_folder_write import (
    delete_folder_save,
    folder_save_identity,
)


@dataclass(frozen=True)
class SingleSaveDeletePreview:
    card_path: str
    card_identity: tuple
    save_name: str
    save: MemoryCardSave


@dataclass(frozen=True)
class SingleSaveMoveResult:
    destination_backup: str
    source_backup: str
    deletion_backup: str
    recovery_record: str
    destination_recovery_record: str = ""
    source_recovery_record: str = ""
    deletion_recovery_record: str = ""


def single_save_delete_support():
    """Report whether this platform has the required image-card commit primitive."""
    if os.name == "nt":
        return True, "Windows uses a journaled, handle-relative image-card transaction."
    if sys.platform.startswith("linux"):
        libc = ctypes.CDLL(None, use_errno=True)
        if getattr(libc, "renameat2", None) is not None:
            return True, "Linux atomic image-card exchange is available."
        return False, (
            "Atomic image-card exchange is unavailable because Linux renameat2 is missing. "
            "No save deletion will be committed."
        )
    return False, (
        "Single-save image-card deletion is unsupported on this platform because atomic "
        "card exchange is unavailable. No changes will be committed; use Linux or Windows, "
        "or a dedicated memory-card tool."
    )


def _resolve_delete_card(path):
    try:
        card, kind, identity = _resolve_card(path)
        if kind != "image":
            raise MemoryCardError("Single-save image deletion requires a memory-card image.")
        return card, identity
    except MemoryCardError:
        raise
    except MemoryCardCopyError as exc:
        raise MemoryCardError(str(exc)) from exc


def _selected_save(inspection, name):
    if not isinstance(name, str) or not name:
        raise MemoryCardError("A valid save directory ID is required.")
    matches = [save for save in inspection.saves if save.dir_name.casefold() == name.casefold()]
    if len(matches) != 1 or matches[0].dir_name != name:
        raise MemoryCardError("Save does not exist exactly or its directory ID is ambiguous.")
    return matches[0]


def prepare_single_save_delete(card_path: str, save_name: str) -> SingleSaveDeletePreview:
    """Inspect the entire card and bind the selected save to its full identity."""
    card, identity = _resolve_delete_card(card_path)
    inspection = inspect_memory_card(card)
    selected = _selected_save(inspection, save_name)
    if card_file_identity(str(card)) != identity:
        raise MemoryCardError("Card changed while the delete preview was prepared.")
    return SingleSaveDeletePreview(str(card), identity, save_name, selected)


def _freeze(value):
    if isinstance(value, (tuple, list)):
        return tuple(_freeze(item) for item in value)
    return value


def _save_snapshots(path, saves, *, descriptor=None):
    """Capture raw entry metadata and all file contents of unrelated saves."""
    from mymc_py.ps2mc import ps2mc
    from mymc_py.ps2mc_dir import DF_EXISTS, mode_is_dir, mode_is_file

    snapshots = {}
    with _card_reader(path, descriptor) as stream:
        mc = ps2mc(stream, ignore_ecc=False)
        try:
            def visit(card_path, entry, depth):
                if depth > 32:
                    raise MemoryCardError("Save directory nesting exceeds the safe limit.")
                metadata = _freeze(entry)
                if mode_is_dir(entry[0]):
                    directory = mc.dir_open(card_path)
                    try:
                        children = [directory[i] for i in range(2, len(directory))
                                    if directory[i][0] & DF_EXISTS]
                    finally:
                        directory.close()
                    result = []
                    for child in children:
                        name = child[8]
                        if not isinstance(name, bytes) or not name or b"/" in name or name in (b".", b".."):
                            raise MemoryCardError("Invalid save entry name.")
                        result.append((name, visit(card_path + b"/" + name, child, depth + 1)))
                    return metadata, tuple(sorted(result))
                if not mode_is_file(entry[0]):
                    raise MemoryCardError("Unsupported save entry type.")
                digest = hashlib.sha256()
                count = 0
                source = mc.open(card_path, "rb")
                try:
                    for chunk in iter(lambda: source.read(64 * 1024), b""):
                        count += len(chunk)
                        digest.update(chunk)
                finally:
                    source.close()
                if count != entry[2]:
                    raise MemoryCardError("Save file length changed during validation.")
                return metadata, digest.digest()

            for save in saves:
                root = b"/" + save.dir_name.encode("latin-1")
                snapshots[save.dir_name] = visit(root, mc.get_dirent(root), 0)
        finally:
            mc.close()
    return snapshots


def _snapshot_contents(snapshot):
    """Keep every entry path and file digest, excluding allocation metadata."""
    _, children = snapshot
    if isinstance(children, bytes):
        return children
    return tuple((name, _snapshot_contents(child)) for name, child in children)


def _new_staged_file(card):
    for _ in range(100):
        path = card.parent / f".{card.name}.save-delete-{secrets.token_hex(16)}.tmp"
        try:
            fd = os.open(path, os.O_CREAT | os.O_EXCL | os.O_RDWR
                         | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_BINARY", 0), 0o600)
            return path, fd
        except FileExistsError:
            continue
    raise MemoryCardError("Could not allocate a unique staged card path.")


def _windows_stable_identity(identity):
    if len(identity) == 5:
        return identity
    return identity[:4] + (identity[5],)


def _windows_identity_to_json(identity):
    return [*identity[:4], identity[4].hex()]


def _windows_identity_from_json(value):
    if (
        not isinstance(value, list) or len(value) != 5
        or any(type(item) is not int for item in value[:4])
        or not isinstance(value[4], str)
    ):
        raise MemoryCardError("Image deletion recovery identity is malformed.")
    try:
        digest = bytes.fromhex(value[4])
    except ValueError as exc:
        raise MemoryCardError("Image deletion recovery digest is malformed.") from exc
    if len(digest) != hashlib.sha256().digest_size:
        raise MemoryCardError("Image deletion recovery digest has an invalid length.")
    return (*value[:4], digest)


def _windows_card_path_identity(path, *, descriptor=None):
    path = Path(path)
    before = path.lstat()
    if (
        not stat.S_ISREG(before.st_mode) or stat.S_ISLNK(before.st_mode)
        or _is_reparse_point(before)
    ):
        raise MemoryCardError(f"Refusing a non-regular image transaction path: {path}")
    identity = card_file_identity(str(path), descriptor=descriptor)
    after = path.lstat()
    if (
        _is_reparse_point(after)
        or (before.st_dev, before.st_ino) != (after.st_dev, after.st_ino)
        or (after.st_dev, after.st_ino) != identity[:2]
    ):
        raise MemoryCardError(f"Image transaction path changed during inspection: {path}")
    return identity


def _windows_open_image_parent(path):
    from src.core.folder_card_fs_transaction import _windows

    parent = Path(path).parent
    handle = _windows.open_path(
        parent,
        access=(
            _windows.FILE_LIST_DIRECTORY | _windows.FILE_ADD_FILE
            | _windows.FILE_DELETE_CHILD | _windows.FILE_READ_ATTRIBUTES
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
    try:
        identity, attributes = _windows.identity(handle)
        if (
            not attributes & _windows.FILE_ATTRIBUTE_DIRECTORY
            or attributes & _windows.FILE_ATTRIBUTE_REPARSE_POINT
        ):
            raise MemoryCardError("Image-card parent is not a plain directory.")
        return handle, identity
    except BaseException:
        _windows.kernel32.CloseHandle(handle)
        raise


def _windows_assert_parent_identity(path, expected_identity):
    from src.core.folder_card_fs_transaction import _windows

    handle = _windows.open_path(
        Path(path).parent,
        access=_windows.FILE_READ_ATTRIBUTES,
        share=(
            _windows.FILE_SHARE_READ | _windows.FILE_SHARE_WRITE
            | _windows.FILE_SHARE_DELETE
        ),
        flags=(
            _windows.FILE_FLAG_BACKUP_SEMANTICS
            | _windows.FILE_FLAG_OPEN_REPARSE_POINT
        ),
    )
    try:
        identity, attributes = _windows.identity(handle)
        if (
            identity != expected_identity
            or not attributes & _windows.FILE_ATTRIBUTE_DIRECTORY
            or attributes & _windows.FILE_ATTRIBUTE_REPARSE_POINT
        ):
            raise MemoryCardError("Image-card parent changed during its transaction.")
    finally:
        _windows.kernel32.CloseHandle(handle)


def _windows_move_image_noreplace(
    source, parent_handle, destination_name, expected_identity, *, descriptor=None,
):
    """Move a verified image by handle, without replacing any directory entry."""
    import msvcrt
    from src.core.folder_card_fs_transaction import _windows

    source = Path(source)
    destination = source.parent / destination_name
    if source.parent != destination.parent:
        raise MemoryCardError("Image recovery moves must remain in the same directory.")
    if os.path.lexists(destination):
        raise MemoryCardError(f"Refusing to overwrite unexpected image path: {destination}")
    owned_descriptor = descriptor is None
    if descriptor is None:
        descriptor = _open_exclusive_card_access(source)
    try:
        actual = card_file_identity(str(source), descriptor=descriptor)
        info = os.fstat(descriptor)
        if (
            _windows_stable_identity(actual) != _windows_stable_identity(expected_identity)
            or (info.st_dev, info.st_ino) != actual[:2]
        ):
            raise MemoryCardError(f"Image changed before no-replace move: {source}")
        named = source.lstat()
        if (
            (named.st_dev, named.st_ino) != actual[:2]
            or stat.S_ISLNK(named.st_mode)
            or _is_reparse_point(named)
        ):
            raise MemoryCardError(f"Image path was substituted before move: {source}")
        file_handle = msvcrt.get_osfhandle(descriptor)
        file_identity, attributes = _windows.identity(file_handle)
        if attributes & _windows.FILE_ATTRIBUTE_REPARSE_POINT:
            raise MemoryCardError("Refusing to move a reparse-point image.")
        _windows.rename_handle_noreplace(
            file_handle, parent_handle, destination_name,
        )
        if (
            _windows.identity(file_handle)[0] != file_identity
            or card_file_identity(str(destination), descriptor=descriptor)[:2]
            != expected_identity[:2]
            or _windows_stable_identity(
                card_file_identity(str(destination), descriptor=descriptor)
            ) != _windows_stable_identity(expected_identity)
        ):
            raise MemoryCardError(
                f"Image identity changed during no-replace move to {destination}."
            )
        return descriptor
    except BaseException:
        if owned_descriptor:
            _close_exclusive_card_access(descriptor)
        raise


def _windows_remove_verified_stage(path, expected_identity, *, descriptor=None):
    """Delete only the transaction's staged file, through its verified handle."""
    import msvcrt
    from src.core.folder_card_fs_transaction import _windows

    owned_descriptor = descriptor is None
    if descriptor is None:
        descriptor = _open_exclusive_card_access(path)
    try:
        actual = card_file_identity(str(path), descriptor=descriptor)
        info = os.fstat(descriptor)
        if (
            _windows_stable_identity(actual) != _windows_stable_identity(expected_identity)
            or (info.st_dev, info.st_ino) != actual[:2]
        ):
            return False

        class FileDispositionInfo(ctypes.Structure):
            _fields_ = [("DeleteFile", ctypes.c_ubyte)]

        disposition = FileDispositionInfo(1)
        handle = msvcrt.get_osfhandle(descriptor)
        if not _windows.kernel32.SetFileInformationByHandle(
            handle, 4, ctypes.byref(disposition), ctypes.sizeof(disposition),
        ):
            return False
        return True
    except OSError:
        return False
    finally:
        if owned_descriptor:
            _close_exclusive_card_access(descriptor)


def _windows_delete_journal(card, stage, state):
    prefix = f".{card.name}.save-delete-"
    token = stage.name[len(prefix):-len(".tmp")]
    if len(token) != 32 or any(char not in "0123456789abcdef" for char in token):
        raise MemoryCardError("Staged image has an invalid transaction name.")
    displaced = card.parent / f"{prefix}{token}.original"
    journal = card.parent / f".ps2mm-save-delete-{token}.json"
    if os.path.lexists(displaced) or os.path.lexists(journal):
        raise MemoryCardError("Image deletion recovery path unexpectedly exists.")
    state.update({
        "operation": "single-save-image-delete",
        "version": 1,
        "status": "prepared",
        "card_path": str(card),
        "stage_name": stage.name,
        "displaced_name": displaced.name,
    })
    inode = _write_move_recovery_record(journal, state)
    return displaced, journal, inode


def recover_single_save_delete(journal_path, *, _locked_descriptors=None):
    """Conservatively restore an interrupted Windows image-card deletion.

    Recovery never replaces a path. Complete deletions are verified and left
    intact; interrupted states restore the original image when its identity is
    unambiguous. Unexpected paths and incomplete evidence are preserved.
    """
    if os.name != "nt":
        raise MemoryCardError("Image deletion recovery is available only on Windows.")
    from src.core.folder_card_fs_transaction import _windows

    journal = Path(journal_path)
    journal_info = journal.lstat()
    if (
        not stat.S_ISREG(journal_info.st_mode) or stat.S_ISLNK(journal_info.st_mode)
        or _is_reparse_point(journal_info) or journal_info.st_size > 64 * 1024
    ):
        raise MemoryCardError("Image deletion recovery journal is not a safe regular file.")
    try:
        state = json.loads(journal.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise MemoryCardError(f"Could not read image deletion recovery journal: {exc}") from exc
    after_read = journal.lstat()
    if (after_read.st_dev, after_read.st_ino) != (
        journal_info.st_dev, journal_info.st_ino,
    ):
        raise MemoryCardError("Image deletion recovery journal changed while being read.")
    if (
        not isinstance(state, dict)
        or state.get("operation") != "single-save-image-delete"
        or state.get("version") != 1
        or not isinstance(state.get("card_path"), str)
        or not isinstance(state.get("status"), str)
    ):
        raise MemoryCardError("Image deletion recovery journal is malformed.")
    card = Path(state["card_path"])
    if journal.parent != card.parent or not card.is_absolute():
        raise MemoryCardError("Image deletion recovery paths do not share a parent.")
    prefix = f".{card.name}.save-delete-"
    stage_name = state.get("stage_name")
    displaced_name = state.get("displaced_name")
    token = (
        stage_name[len(prefix):-len(".tmp")]
        if isinstance(stage_name, str) and stage_name.startswith(prefix)
        and stage_name.endswith(".tmp") else ""
    )
    if (
        not isinstance(stage_name, str) or not isinstance(displaced_name, str)
        or len(token) != 32
        or any(char not in "0123456789abcdef" for char in token)
        or displaced_name != f"{prefix}{token}.original"
        or journal.name != f".ps2mm-save-delete-{token}.json"
        or Path(stage_name).name != stage_name or Path(displaced_name).name != displaced_name
    ):
        raise MemoryCardError("Image deletion recovery names are invalid.")
    stage = card.parent / stage_name
    displaced = card.parent / displaced_name
    original_identity = _windows_identity_from_json(state.get("original_identity"))
    staged_identity = _windows_identity_from_json(state.get("staged_identity"))
    backup_identity = _windows_identity_from_json(state.get("backup_identity"))
    backup_value = state.get("backup_path")
    if not isinstance(backup_value, str):
        raise MemoryCardError("Image deletion recovery backup path is malformed.")
    backup = Path(backup_value)
    if backup.parent != card.parent / "backups":
        raise MemoryCardError("Image deletion recovery backup path is invalid.")
    parent_identity_value = state.get("parent_identity")
    if (
        not isinstance(parent_identity_value, list) or len(parent_identity_value) != 2
        or type(parent_identity_value[0]) is not int
        or not isinstance(parent_identity_value[1], str)
    ):
        raise MemoryCardError("Image deletion recovery parent identity is malformed.")
    try:
        parent_identity = (parent_identity_value[0], bytes.fromhex(parent_identity_value[1]))
    except ValueError as exc:
        raise MemoryCardError("Image deletion recovery parent identity is malformed.") from exc
    if len(parent_identity[1]) != 16:
        raise MemoryCardError("Image deletion recovery parent identity has an invalid length.")

    parent_handle, opened_parent_identity = _windows_open_image_parent(card)
    locked = dict(_locked_descriptors or {})
    owned = set()
    try:
        if opened_parent_identity != parent_identity:
            raise MemoryCardError("Image-card parent was substituted; recovery was refused.")
        _windows_assert_parent_identity(card, parent_identity)

        def current_identity(path):
            if not os.path.lexists(path):
                return None
            return _windows_card_path_identity(
                path, descriptor=locked.get(str(path)),
            )

        card_identity = current_identity(card)
        stage_identity = current_identity(stage)
        displaced_identity = current_identity(displaced)

        def matches(actual, expected):
            return actual is not None and (
                _windows_stable_identity(actual) == _windows_stable_identity(expected)
            )

        if card_identity is not None and not (
            matches(card_identity, original_identity)
            or matches(card_identity, staged_identity)
        ):
            raise MemoryCardError("Unexpected card image found; all recovery data was preserved.")
        if stage_identity is not None and not matches(stage_identity, staged_identity):
            raise MemoryCardError("Unexpected staged image found; all recovery data was preserved.")
        if displaced_identity is not None and not matches(
            displaced_identity, original_identity,
        ):
            raise MemoryCardError(
                "Unexpected displaced image found; all recovery data was preserved."
            )

        status = state["status"]
        if status not in {
            "prepared", "displace-started", "original-displaced",
            "publish-started", "replacement-published", "complete", "rolled-back",
        }:
            raise MemoryCardError("Image deletion recovery state is unknown.")
        if status == "complete":
            try:
                backup_matches = _windows_stable_identity(
                    _windows_card_path_identity(backup)
                ) == backup_identity
            except OSError as exc:
                raise MemoryCardError(
                    "Verified original backup is unavailable; journal and displaced "
                    "original were preserved."
                ) from exc
            if not backup_matches:
                raise MemoryCardError(
                    "Verified original backup changed; journal and displaced original "
                    "were preserved."
                )
            if not matches(card_identity, staged_identity) or not matches(
                displaced_identity, original_identity,
            ):
                raise MemoryCardError(
                    "Completed deletion no longer matches its journal; data was preserved."
                )
            descriptor = locked.get(str(card))
            if descriptor is None:
                descriptor = _open_exclusive_card_access(card)
                owned.add(descriptor)
                locked[str(card)] = descriptor
            installed_identity = card_file_identity(str(card), descriptor=descriptor)
            if not matches(installed_identity, staged_identity):
                raise MemoryCardError(
                    "Published image changed while acquiring recovery access."
                )
            with _card_reader(card, descriptor) as stream:
                installed = inspect_memory_card(card, stream=stream)
            if (
                not installed.filesystem_valid
                or card_file_identity(str(card), descriptor=descriptor)
                != installed_identity
            ):
                raise MemoryCardError(
                    "Published card no longer matches the completed deletion journal."
                )
            return str(card)
        if status == "rolled-back":
            if not matches(card_identity, original_identity) or displaced_identity is not None:
                raise MemoryCardError("Rolled-back image state changed; recovery was refused.")
            if matches(stage_identity, staged_identity):
                _windows_remove_verified_stage(stage, staged_identity)
            return str(card)

        if displaced_identity is not None and not matches(displaced_identity, original_identity):
            raise MemoryCardError("Original image identity is uncertain; recovery was refused.")
        if matches(card_identity, original_identity):
            if displaced_identity is not None:
                raise MemoryCardError(
                    "Original image has multiple names; recovery was refused."
                )
            if stage_identity is not None and not matches(stage_identity, staged_identity):
                raise MemoryCardError("Staged image is uncertain; recovery was refused.")
            state["status"] = "rolled-back"
            _write_move_recovery_record(journal, state, (
                journal_info.st_dev, journal_info.st_ino,
            ))
            if matches(stage_identity, staged_identity):
                _windows_remove_verified_stage(stage, staged_identity)
            return str(card)
        if displaced_identity is None or not matches(
            displaced_identity, original_identity,
        ):
            raise MemoryCardError(
                "A verified displaced original is unavailable; backup and journal were preserved."
            )

        if matches(card_identity, staged_identity):
            descriptor = locked.get(str(card))
            if descriptor is None:
                descriptor = _open_exclusive_card_access(card)
                owned.add(descriptor)
                locked[str(card)] = descriptor
            moved = _windows_move_image_noreplace(
                card, parent_handle, stage.name, staged_identity, descriptor=descriptor,
            )
            locked.pop(str(card), None)
            locked[str(stage)] = moved
            stage_identity = card_file_identity(
                str(stage), descriptor=moved,
            )
        elif card_identity is not None:
            raise MemoryCardError("Card path is occupied by an unexpected image.")

        _windows_assert_parent_identity(card, parent_identity)
        original_descriptor = locked.get(str(displaced))
        if original_descriptor is None:
            original_descriptor = _open_exclusive_card_access(displaced)
            owned.add(original_descriptor)
            locked[str(displaced)] = original_descriptor
        moved = _windows_move_image_noreplace(
            displaced, parent_handle, card.name, original_identity,
            descriptor=original_descriptor,
        )
        locked.pop(str(displaced), None)
        locked[str(card)] = moved
        restored = card_file_identity(str(card), descriptor=moved)
        if _windows_stable_identity(restored) != _windows_stable_identity(original_identity):
            raise MemoryCardError("Restored original image failed identity verification.")
        state["status"] = "rolled-back"
        _write_move_recovery_record(journal, state, (
            journal_info.st_dev, journal_info.st_ino,
        ))
        staged_descriptor = locked.get(str(stage))
        if matches(stage_identity, staged_identity):
            _windows_remove_verified_stage(
                stage, staged_identity, descriptor=staged_descriptor,
            )
        return str(card)
    finally:
        for descriptor in owned:
            _close_exclusive_card_access(descriptor)
        _windows.kernel32.CloseHandle(parent_handle)


def list_pending_single_save_deletions(directory):
    """List nonterminal Windows image-delete journals in a memory-card folder."""
    if os.name != "nt":
        return ()
    pending = []
    for journal in sorted(Path(directory).glob(".ps2mm-save-delete-*.json")):
        try:
            info = journal.lstat()
            if (
                not stat.S_ISREG(info.st_mode) or stat.S_ISLNK(info.st_mode)
                or _is_reparse_point(info) or info.st_size > 64 * 1024
            ):
                pending.append(str(journal))
                continue
            state = json.loads(journal.read_text(encoding="utf-8"))
            status = state.get("status") if isinstance(state, dict) else None
            if status != "complete" and (
                status != "rolled-back"
                or not isinstance(state.get("stage_name"), str)
                or os.path.lexists(journal.parent / state["stage_name"])
            ):
                pending.append(str(journal))
        except (OSError, ValueError, TypeError):
            pending.append(str(journal))
    return tuple(pending)


def _commit_windows_image_delete(
    card, descriptor, original_identity, stage, staged_identity, backup,
    backup_identity, inspection, remaining_saves, snapshots, *, recovery_callback=None,
):
    from src.core.folder_card_fs_transaction import _windows

    parent_handle, parent_identity = _windows_open_image_parent(card)
    published_descriptor = None
    journal = None
    journal_inode = None
    try:
        _windows_assert_parent_identity(card, parent_identity)
        state = {
            "original_identity": _windows_identity_to_json(
                _windows_stable_identity(original_identity),
            ),
            "staged_identity": _windows_identity_to_json(
                _windows_stable_identity(staged_identity),
            ),
            "backup_identity": _windows_identity_to_json(
                _windows_stable_identity(backup_identity),
            ),
            "backup_path": str(backup),
            "parent_identity": [parent_identity[0], parent_identity[1].hex()],
        }
        displaced, journal, journal_inode = _windows_delete_journal(card, stage, state)
        if recovery_callback is not None:
            recovery_callback(str(journal))
        if card_file_identity(str(card), descriptor=descriptor) != original_identity:
            raise MemoryCardError("Original image changed before Windows publication.")
        if _windows_card_path_identity(backup) != backup_identity:
            raise MemoryCardError("Verified original backup changed before publication.")
        if _windows_card_path_identity(stage) != staged_identity:
            raise MemoryCardError("Staged replacement changed before publication.")

        state["status"] = "displace-started"
        journal_inode = _write_move_recovery_record(journal, state, journal_inode)
        _windows_move_image_noreplace(
            card, parent_handle, displaced.name, original_identity,
            descriptor=descriptor,
        )
        _windows_assert_parent_identity(card, parent_identity)
        if _windows_card_path_identity(
            displaced, descriptor=descriptor,
        )[:2] != original_identity[:2]:
            raise MemoryCardError("Displaced original image failed identity verification.")
        state["status"] = "original-displaced"
        journal_inode = _write_move_recovery_record(journal, state, journal_inode)

        state["status"] = "publish-started"
        journal_inode = _write_move_recovery_record(journal, state, journal_inode)
        published_descriptor = _windows_move_image_noreplace(
            stage, parent_handle, card.name, staged_identity,
        )
        _windows_assert_parent_identity(card, parent_identity)
        state["status"] = "replacement-published"
        journal_inode = _write_move_recovery_record(journal, state, journal_inode)

        installed_identity = card_file_identity(
            str(card), descriptor=published_descriptor,
        )
        if _windows_stable_identity(installed_identity) != _windows_stable_identity(
            staged_identity,
        ):
            raise MemoryCardError("Newly published image failed identity verification.")
        with _card_reader(card, published_descriptor) as stream:
            installed = inspect_memory_card(card, stream=stream)
        if (
            installed.saves != tuple(remaining_saves)
            or _save_snapshots(card, installed.saves, descriptor=published_descriptor)
            != snapshots
            or card_file_identity(str(card), descriptor=published_descriptor)
            != installed_identity
        ):
            raise MemoryCardError("Newly published image failed save verification.")
        if (
            _windows_stable_identity(_windows_card_path_identity(
                displaced, descriptor=descriptor,
            ))
            != _windows_stable_identity(original_identity)
            or _windows_stable_identity(_windows_card_path_identity(backup))
            != _windows_stable_identity(backup_identity)
        ):
            raise MemoryCardError(
                "Displaced original or verified backup changed after publication."
            )
        _sync_directory(card.parent)
        state["status"] = "complete"
        journal_inode = _write_move_recovery_record(journal, state, journal_inode)
        return str(backup)
    except Exception as exc:
        if journal is not None:
            try:
                displaced_path = locals().get("displaced")
                recover_single_save_delete(
                    journal,
                    _locked_descriptors={
                        str(card): descriptor,
                        **({str(card): published_descriptor}
                           if published_descriptor is not None else {}),
                        **({str(displaced_path): descriptor}
                           if displaced_path is not None else {}),
                    },
                )
            except Exception as recovery_error:
                raise MemoryCardError(
                    f"Windows image deletion stopped safely ({exc}); automatic recovery "
                    f"could not be confirmed ({recovery_error}). Recovery record: {journal}. "
                    f"Verified original backup: {backup}"
                ) from recovery_error
            raise MemoryCardError(
                f"Windows image deletion failed; original restored: {exc}. "
                f"Recovery record: {journal}. Verified original backup: {backup}"
            ) from exc
        raise
    finally:
        if published_descriptor is not None:
            _close_exclusive_card_access(published_descriptor)
        _windows.kernel32.CloseHandle(parent_handle)


def delete_single_save(
    preview: SingleSaveDeletePreview, *, confirm: bool, _recovery_callback=None,
) -> str:
    """Delete the previewed save and return the verified full-card backup path.

    The operation holds the existing cooperative card lock through validation,
    backup, publication and rollback. Windows publication is journaled and
    multi-step rather than atomic. Uncooperative writers are not excluded.
    """
    from mymc_py.ps2mc import ps2mc
    from mymc_py.ps2mc_dir import DF_EXISTS, mode_is_dir

    if not isinstance(preview, SingleSaveDeletePreview):
        raise TypeError("preview must be a SingleSaveDeletePreview.")
    if confirm is not True:
        raise MemoryCardError("Deletion requires explicit confirmation.")
    supported, reason = single_save_delete_support()
    if not supported:
        raise MemoryCardError(reason)
    card, identity = _resolve_delete_card(preview.card_path)
    if identity != preview.card_identity:
        raise MemoryCardError("Card changed after the delete preview.")
    descriptor = _open_exclusive_card_access(card)
    stage = None
    stage_inode = None
    backup = ""
    try:
        if card_file_identity(str(card), descriptor=descriptor) != identity or (
            os.fstat(descriptor).st_dev, os.fstat(descriptor).st_ino
        ) != identity[:2]:
            raise MemoryCardError("Card changed before delete validation.")
        with _card_reader(card, descriptor) as stream:
            inspection = inspect_memory_card(card, stream=stream)
        if _selected_save(inspection, preview.save_name) != preview.save:
            raise MemoryCardError("Selected save changed after preview.")
        others = tuple(save for save in inspection.saves if save.dir_name != preview.save_name)
        snapshots = _save_snapshots(card, others, descriptor=descriptor)
        if card_file_identity(str(card), descriptor=descriptor) != identity:
            raise MemoryCardError("Card changed during delete validation.")

        stage, fd = _new_staged_file(card)
        info = os.fstat(fd)
        stage_inode = (info.st_dev, info.st_ino)
        with os.fdopen(fd, "wb") as target, _card_reader(card, descriptor) as source:
            shutil.copyfileobj(source, target, length=1024 * 1024)
            target.flush()
            os.fsync(target.fileno())
        shutil.copystat(card, stage)
        if (card_file_identity(str(card), descriptor=descriptor) != identity
                or card_file_identity(str(stage))[:2] != stage_inode
                or not _card_copies_match_descriptor(descriptor, card, stage)):
            raise MemoryCardError("Card changed while staging deletion.")

        with stage.open("r+b") as stream:
            mc = ps2mc(stream, ignore_ecc=False)
            try:
                def remove_tree(path):
                    directory = mc.dir_open(path)
                    try:
                        children = [(directory[i][8], mode_is_dir(directory[i][0]))
                                    for i in range(2, len(directory))
                                    if directory[i][0] & DF_EXISTS]
                    finally:
                        directory.close()
                    for name, is_dir in children:
                        child = path + b"/" + name
                        if is_dir:
                            remove_tree(child)
                        mc.remove(child)

                root = b"/" + preview.save_name.encode("latin-1")
                remove_tree(root)
                mc.remove(root)
                mc.flush()
            finally:
                mc.close()
            stream.flush()
            os.fsync(stream.fileno())

        staged_identity = card_file_identity(str(stage))
        if staged_identity[:2] != stage_inode:
            raise MemoryCardError("Staged card path changed during deletion.")
        after = inspect_memory_card(stage)
        geometry = lambda value: (
            value.format_name, value.physical_capacity_bytes,
            value.allocatable_capacity_bytes, value.page_size, value.spare_size,
            value.pages_per_cluster, value.clusters_per_card,
        )
        if (geometry(after) != geometry(inspection) or after.saves != others
                or _save_snapshots(stage, after.saves) != snapshots):
            raise MemoryCardError("Staged deletion did not preserve unrelated saves.")
        if card_file_identity(str(stage)) != staged_identity:
            raise MemoryCardError("Staged card changed during validation.")
        if card_file_identity(str(card), descriptor=descriptor) != identity:
            raise MemoryCardError("Card changed while deletion was staged.")
        backup = backup_memcard(
            str(card), str(card.parent / "backups"), source_descriptor=descriptor,
        )
        backup_identity = card_file_identity(backup)
        if (backup_identity[:2] in (identity[:2], staged_identity[:2])
                or card_file_identity(str(card), descriptor=descriptor) != identity
                or not _card_copies_match_descriptor(descriptor, card, Path(backup))
                or card_file_identity(backup) != backup_identity
                or card_file_identity(str(card), descriptor=descriptor) != identity
                or card_file_identity(str(stage)) != staged_identity):
            raise MemoryCardError("Card, staged image, or backup changed before commit.")

        if os.name == "nt":
            def retain_stage_for_recovery(path):
                nonlocal stage_inode
                stage_inode = None
                if _recovery_callback is not None:
                    _recovery_callback(path)

            return _commit_windows_image_delete(
                card, descriptor, identity, stage, staged_identity, Path(backup),
                backup_identity, inspection, others, snapshots,
                recovery_callback=retain_stage_for_recovery,
            )
        if not _exchange_card_paths(stage, card):
            raise MemoryCardError(
                "Atomic card exchange is unavailable; deletion was not committed. "
                "The original card remains unchanged."
            )
        stage_inode = identity[:2]
        try:
            installed = card_file_identity(str(card))
            displaced = card_file_identity(str(stage), descriptor=descriptor)
            if (_stable_card_identity(installed) != _stable_card_identity(staged_identity)
                    or _stable_card_identity(displaced) != _stable_card_identity(identity)):
                raise MemoryCardError("Card or staged image changed during atomic exchange.")
            _sync_directory(card.parent)
        except Exception as exc:
            try:
                if (_stable_card_identity(card_file_identity(str(card)))
                        != _stable_card_identity(staged_identity)
                        or _stable_card_identity(
                            card_file_identity(str(stage), descriptor=descriptor)
                        )
                        != _stable_card_identity(identity)):
                    raise MemoryCardError("Exchange paths changed; automatic rollback is unsafe.")
                if not _exchange_card_paths(stage, card):
                    raise MemoryCardError("Atomic exchange rollback is unavailable.")
                stage_inode = staged_identity[:2]
                _sync_directory(card.parent)
            except Exception as rollback_exc:
                # The displaced original may still be at the staged path.
                stage_inode = None
                raise MemoryCardError(
                    f"Deletion commit failed ({exc}); rollback could not be confirmed "
                    f"({rollback_exc}). Original backup: {backup}"
                ) from rollback_exc
            raise MemoryCardError(
                f"Deletion commit failed; original restored. Backup: {backup}. {exc}"
            ) from exc
        return backup
    except MemoryCardError as exc:
        if backup and backup not in str(exc):
            raise MemoryCardError(f"{exc} Original-card backup: {backup}") from exc
        raise
    except Exception as exc:
        suffix = f" Original backup: {backup}" if backup else ""
        raise MemoryCardError(f"Single-save deletion failed: {exc}.{suffix}") from exc
    finally:
        try:
            _close_exclusive_card_access(descriptor)
        finally:
            if stage is not None and stage_inode is not None:
                try:
                    info = stage.lstat()
                    if (stat.S_ISREG(info.st_mode) and not _is_reparse_point(info)
                            and (info.st_dev, info.st_ino) == stage_inode):
                        stage.unlink()
                except FileNotFoundError:
                    pass
                except OSError:
                    pass


def _write_move_recovery_record(path, payload, expected_identity=None):
    parent = path.parent
    descriptor, temporary = tempfile.mkstemp(prefix=".ps2mm-move-", dir=parent)
    temp_path = Path(temporary)
    try:
        with os.fdopen(descriptor, "w", encoding="utf-8") as stream:
            json.dump(payload, stream, sort_keys=True)
            stream.flush()
            os.fsync(stream.fileno())
        if expected_identity is not None:
            info = path.lstat()
            if (info.st_dev, info.st_ino) != expected_identity or _is_reparse_point(info):
                raise MemoryCardError("Move recovery record changed unexpectedly.")
        if expected_identity is None:
            os.link(temp_path, path)
            temp_path.unlink()
        else:
            os.replace(temp_path, path)
        _sync_directory(parent)
        current = path.lstat()
        return current.st_dev, current.st_ino
    finally:
        try:
            temp_path.unlink()
        except FileNotFoundError:
            pass


def _identity_for_recovery(identity):
    if is_dataclass(identity):
        identity = asdict(identity)
    if isinstance(identity, bytes):
        return identity.hex()
    if isinstance(identity, dict):
        return {
            str(key): _identity_for_recovery(value)
            for key, value in identity.items()
        }
    if isinstance(identity, (tuple, list)):
        return [_identity_for_recovery(value) for value in identity]
    return identity


def _move_progress(progress, done, total, message):
    if progress is not None:
        progress(done, total, message)


def _transfer_signature(directory):
    """Compare supported save data/metadata, excluding staging filesystem identities."""
    plan = extracted_save_identity(str(directory))
    return (
        plan.directory_id,
        plan.attributes,
        plan.mode,
        plan.created_at,
        plan.modified_at,
        tuple(
            (
                item.relative_path, item.attributes, item.mode,
                item.created_at, item.modified_at,
            )
            for item in plan.directories
        ),
        tuple(
            (
                item.relative_path, item.size_bytes, item.attributes, item.mode,
                item.created_at, item.modified_at, item.sha256, item.order,
            )
            for item in plan.files
        ),
    )


def _transfer_signatures_match(expected, actual, *, check_order):
    if expected[:3] != actual[:3] or len(expected[5]) != len(actual[5]) \
            or len(expected[6]) != len(actual[6]):
        return False
    if expected[4] is not None and expected[4] != actual[4]:
        return False
    if expected[3] is not None and expected[3] != actual[3]:
        return False
    for expected_directory, actual_directory in zip(expected[5], actual[5]):
        if expected_directory[0] != actual_directory[0]:
            return False
        if any(
            wanted is not None and wanted != found
            for wanted, found in zip(expected_directory[1:], actual_directory[1:])
        ):
            return False
    for expected_file, actual_file in zip(expected[6], actual[6]):
        if expected_file[:2] != actual_file[:2] or expected_file[6] != actual_file[6]:
            return False
        if any(
            wanted is not None and wanted != found
            for wanted, found in zip(expected_file[2:6], actual_file[2:6])
        ):
            return False
        if (
            check_order and expected_file[7] is not None
            and expected_file[7] != actual_file[7]
        ):
            return False
    return True


def _export_card_save(
    card, kind, save_name, destination, *, progress=None, cancel=None, descriptor=None,
):
    if kind == "folder":
        return export_folder_save_directory(
            str(card), save_name, str(destination), progress=progress, cancel=cancel,
        )
    return export_save_directory(
        str(card), save_name, str(destination), progress=progress, cancel=cancel,
        source_descriptor=descriptor,
    )


def _verify_card_save(
    card, kind, save_name, expected_signature, *, progress=None, cancel=None,
    descriptor=None,
):
    with tempfile.TemporaryDirectory(prefix=".ps2mm-move-verify-") as staging:
        exported = _export_card_save(
            card, kind, save_name, staging, progress=progress, cancel=cancel,
            descriptor=descriptor,
        )
        actual_signature = _transfer_signature(exported)
    if not _transfer_signatures_match(
        expected_signature,
        actual_signature,
        check_order=kind == "folder",
    ):
        raise MemoryCardError(
            "Source or destination save data, metadata, or supported file ordering changed."
        )


def _folder_move_recovery_record(source, save_name):
    prefix = f".{source.name}-folder-card-recovery-"
    try:
        entries = tuple(source.parent.iterdir())
    except OSError:
        return ""
    for directory in entries:
        if not directory.name.startswith(prefix):
            continue
        try:
            directory_info = directory.lstat()
            journal = directory / "journal.json"
            journal_info = journal.lstat()
            if (
                not stat.S_ISDIR(directory_info.st_mode)
                or _is_reparse_point(directory_info)
                or not stat.S_ISREG(journal_info.st_mode)
                or _is_reparse_point(journal_info)
                or journal_info.st_size > 64 * 1024
            ):
                continue
            record = json.loads(journal.read_text(encoding="utf-8"))
            if (
                record.get("card_path") == str(source)
                and record.get("save_name") == save_name
            ):
                return str(journal)
        except (OSError, ValueError, TypeError):
            continue
    return ""


def _move_cross_format_save(copy_preview, *, cancel=None, progress=None):
    """Move when either endpoint is a native PCSX2 folder card."""
    from src.core.memory_card_copy import (
        SingleSaveCopyPreview,
        _assert_card_unchanged,
        copy_single_save,
    )

    if not isinstance(copy_preview, SingleSaveCopyPreview):
        raise TypeError("copy_preview must be a SingleSaveCopyPreview.")
    source = Path(copy_preview.source_card_path)
    destination = Path(copy_preview.destination_card_path)
    source_path, source_kind, source_identity = _resolve_card(source)
    destination_path, destination_kind, destination_identity = _resolve_card(
        destination, destination=True,
    )
    if source_path != source or destination_path != destination:
        raise MemoryCardError("Source or destination card path changed.")
    if (
        source_kind != copy_preview.source_kind
        or destination_kind != copy_preview.destination_kind
        or source_identity != copy_preview.source_identity
        or destination_identity != copy_preview.destination_identity
    ):
        raise MemoryCardError("Source or destination card changed after the move preview.")
    if destination_kind == "folder" and copy_preview.conflicts:
        raise MemoryCardError("; ".join(copy_preview.conflicts))

    expected_save = _transfer_signature(copy_preview.exported_directory)
    image_source_save = None
    folder_source_save = None
    if source_kind == "image":
        source_inspection = inspect_memory_card(source)
        image_source_save = _selected_save(source_inspection, copy_preview.save_name)
        image_source_snapshot = _save_snapshots(source, (image_source_save,))
        if card_file_identity(str(source)) != source_identity:
            raise MemoryCardError("Source card changed while validating the move preview.")
    else:
        folder_source_save = folder_save_identity(source, copy_preview.save_name)

    if cancel is not None and cancel():
        raise MemoryCardCopyCancelled("Move cancelled before destination staging.")

    state = {
        "operation": "single-save-move",
        "version": 2,
        "status": "copy-in-progress",
        "save_directory": copy_preview.save_name,
        "source_card": str(source),
        "destination_card": str(destination),
        "source_identity": _identity_for_recovery(copy_preview.source_identity),
        "destination_identity": _identity_for_recovery(copy_preview.destination_identity),
        "export_identity": _identity_for_recovery(copy_preview.export_identity),
        "destination_backup": "",
        "destination_recovery_record": "",
        "source_backup": "",
        "source_recovery_record": "",
        "deletion_backup": "",
        "deletion_recovery_record": "",
    }
    journal_path = source.parent / f".ps2mm-save-move-{secrets.token_hex(16)}.json"
    journal_inode = _write_move_recovery_record(journal_path, state)
    destination_descriptor = None
    destination_backup = source_backup = deletion_backup = ""
    destination_recovery_record = source_recovery_record = ""
    try:
        destination_result = copy_single_save(
            copy_preview,
            replace_existing=bool(getattr(
                copy_preview.import_preview, "replaces_existing", False,
            )),
            progress=lambda done, total, message: _move_progress(
                progress, min(2, 1 + done / max(1, total)), 4, message,
            ),
            cancel=cancel,
        )
        if isinstance(destination_result, FolderSaveImportResult):
            destination_backup = destination_result.verified_backup
            destination_recovery_record = destination_result.journal_path
        else:
            destination_backup = str(destination_result)
        resolved_destination, current_kind, post_copy_destination_identity = _resolve_card(
            destination, destination=True,
        )
        if resolved_destination != destination or current_kind != destination_kind:
            raise MemoryCardError("Destination card changed after the copy.")
        state.update({
            "status": "destination-copy-created",
            "destination_backup": destination_backup,
            "destination_recovery_record": destination_recovery_record,
            "post_copy_destination_identity": _identity_for_recovery(
                post_copy_destination_identity,
            ),
        })
        journal_inode = _write_move_recovery_record(
            journal_path, state, journal_inode,
        )

        if destination_kind == "image":
            destination_descriptor = _open_exclusive_card_access(destination)
            descriptor_info = os.fstat(destination_descriptor)
            path_info = destination.lstat()
            if (descriptor_info.st_dev, descriptor_info.st_ino) != (
                path_info.st_dev, path_info.st_ino
            ):
                raise MemoryCardError("Destination path changed while acquiring its lock.")

        _assert_card_unchanged(source, source_kind, copy_preview.source_identity)
        _verify_card_save(
            destination, destination_kind, copy_preview.save_name, expected_save,
            progress=lambda done, total, message: _move_progress(
                progress, 1.5 + min(.5, .5 * done / max(1, total)), 4, message,
            ),
            cancel=cancel, descriptor=destination_descriptor,
        )
        if source_kind == "image":
            if (
                card_file_identity(str(source)) != copy_preview.source_identity
                or _save_snapshots(source, (image_source_save,)) != image_source_snapshot
            ):
                raise MemoryCardError("Source save changed after the destination copy.")
        elif folder_save_identity(source, copy_preview.save_name) != folder_source_save:
            raise MemoryCardError("Source folder-card save changed after the destination copy.")

        state.update({"status": "destination-verified"})
        journal_inode = _write_move_recovery_record(
            journal_path, state, journal_inode,
        )
        _move_progress(progress, 2, 4, "Destination save independently verified")
        if cancel is not None and cancel():
            raise MemoryCardCopyCancelled(
                "Move cancelled after copy verification; the source save remains."
            )

        source_delete_preview = None
        if source_kind == "image":
            source_delete_preview = prepare_single_save_delete(
                str(source), copy_preview.save_name,
            )
            if (
                source_delete_preview.card_identity != copy_preview.source_identity
                or source_delete_preview.save != image_source_save
            ):
                raise MemoryCardError("Source changed before move deletion; source remains.")
            source_backup = backup_memcard(
                str(source), str(source.parent / "backups"),
            )
            backup_identity = card_file_identity(source_backup)
            aliased_card_identities = [copy_preview.source_identity[:2]]
            if destination_kind == "image":
                aliased_card_identities.append(copy_preview.destination_identity[:2])
            if (
                backup_identity[:2] in aliased_card_identities
                or not _card_copies_match(source, Path(source_backup))
                or card_file_identity(source_backup) != backup_identity
                or card_file_identity(str(source)) != copy_preview.source_identity
            ):
                raise MemoryCardError("Could not verify source backup; source was not removed.")
        else:
            if folder_save_identity(source, copy_preview.save_name) != folder_source_save:
                raise MemoryCardError("Source changed before move deletion; source remains.")

        state.update({
            "status": "destination-verified-source-backed-up",
            "source_backup": source_backup,
        })
        journal_inode = _write_move_recovery_record(
            journal_path, state, journal_inode,
        )
        if cancel is not None and cancel():
            raise MemoryCardCopyCancelled(
                "Move cancelled before source deletion; both saves are retained."
            )

        state["status"] = "source-deletion-in-progress"
        journal_inode = _write_move_recovery_record(
            journal_path, state, journal_inode,
        )
        _move_progress(progress, 3, 4, "Revalidating destination before source deletion")
        if cancel is not None and cancel():
            raise MemoryCardCopyCancelled(
                "Move cancelled before source deletion; both saves are retained."
            )

        if destination_kind == "image":
            descriptor_info = os.fstat(destination_descriptor)
            path_info = destination.lstat()
            if (descriptor_info.st_dev, descriptor_info.st_ino) != (
                path_info.st_dev, path_info.st_ino
            ):
                raise MemoryCardError("Destination card path changed before source deletion.")
        current_destination = _resolve_card(
            destination, destination=True, descriptor=destination_descriptor,
        )
        if (
            current_destination[0] != destination
            or current_destination[1] != destination_kind
            or current_destination[2] != post_copy_destination_identity
        ):
            raise MemoryCardError("Destination card changed before source deletion.")
        _verify_card_save(
            destination, destination_kind, copy_preview.save_name, expected_save,
            progress=lambda done, total, message: _move_progress(
                progress, 2.5 + min(.5, .5 * done / max(1, total)), 4, message,
            ),
            cancel=cancel, descriptor=destination_descriptor,
        )
        _assert_card_unchanged(source, source_kind, copy_preview.source_identity)
        if source_kind == "image":
            if (
                card_file_identity(str(source)) != copy_preview.source_identity
                or _save_snapshots(source, (image_source_save,)) != image_source_snapshot
            ):
                raise MemoryCardError("Source changed before move deletion; source remains.")
        elif folder_save_identity(source, copy_preview.save_name) != folder_source_save:
            raise MemoryCardError("Source changed before move deletion; source remains.")

        if source_kind == "folder":
            folder_delete_result = delete_folder_save(
                source,
                copy_preview.save_name,
                expected_identity=folder_source_save,
            )
            source_backup = folder_delete_result.extracted_save_backup
            deletion_backup = folder_delete_result.raw_save_backup
            source_recovery_record = folder_delete_result.journal_path
        else:
            def record_deletion_journal(path):
                nonlocal journal_inode
                state["deletion_recovery_record"] = path
                journal_inode = _write_move_recovery_record(
                    journal_path, state, journal_inode,
                )

            deletion_backup = delete_single_save(
                source_delete_preview,
                confirm=True,
                _recovery_callback=record_deletion_journal,
            )

        if source_kind == "folder":
            remaining = inspect_folder_memory_card(source).saves
            if any(save.name == copy_preview.save_name for save in remaining):
                raise MemoryCardError("Source save remains after its folder-card deletion.")
        else:
            remaining = inspect_memory_card(source).saves
            if any(save.dir_name == copy_preview.save_name for save in remaining):
                raise MemoryCardError("Source save remains after its image-card deletion.")

        state.update({
            "status": "complete",
            "destination_backup": destination_backup,
            "destination_recovery_record": destination_recovery_record,
            "source_backup": source_backup,
            "source_recovery_record": source_recovery_record,
            "deletion_backup": deletion_backup,
            "deletion_recovery_record": state["deletion_recovery_record"],
        })
        journal_inode = _write_move_recovery_record(
            journal_path, state, journal_inode,
        )
        _move_progress(progress, 4, 4, "Move complete; recovery data retained")
        return SingleSaveMoveResult(
            destination_backup,
            source_backup,
            deletion_backup,
            str(journal_path),
            destination_recovery_record,
            source_recovery_record,
            state["deletion_recovery_record"],
        )
    except Exception as exc:
        if source_kind == "folder" and not source_recovery_record:
            source_recovery_record = _folder_move_recovery_record(
                source, copy_preview.save_name,
            )
        state["status"] = "partial-or-recovery-required"
        state.update({
            "destination_backup": destination_backup,
            "destination_recovery_record": destination_recovery_record,
            "source_backup": source_backup,
            "source_recovery_record": source_recovery_record,
            "deletion_backup": deletion_backup,
            "deletion_recovery_record": state["deletion_recovery_record"],
        })
        try:
            journal_inode = _write_move_recovery_record(
                journal_path, state, journal_inode,
            )
        except Exception:
            pass
        details = [
            f"Move did not complete safely: {exc}",
            *([f"Destination backup: {destination_backup}"] if destination_backup else []),
            *([f"Source backup: {source_backup}"] if source_backup else []),
            *([f"Source recovery record: {source_recovery_record}"]
              if source_recovery_record else []),
            f"Recovery record: {journal_path}",
        ]
        cancelled = isinstance(exc, MemoryCardCopyCancelled)
        if not cancelled and state.get("status") != "source-deletion-in-progress":
            try:
                cancelled = bool(cancel is not None and cancel())
            except Exception:
                pass
        if cancelled:
            raise MemoryCardCopyCancelled("\n".join(details)) from exc
        raise MemoryCardError("\n".join(details)) from exc
    finally:
        if destination_descriptor is not None:
            _close_exclusive_card_access(destination_descriptor)


def move_single_save(
    copy_preview, *, confirm: bool, progress=None, cancel=None,
) -> SingleSaveMoveResult:
    """Copy, independently verify, then delete a save with durable recovery state.

    The operation is deliberately non-atomic across cards. Any failure after
    destination installation leaves a clearly journaled duplicate rather than
    removing the only verified copy. Image-card destinations remain locked
    through source deletion; folder destinations are snapshot- and
    content-revalidated immediately beforehand. Uncooperative writers can
    still race folder-card checks.
    """
    from src.core.memory_card_copy import SingleSaveCopyPreview, copy_single_save

    if not isinstance(copy_preview, SingleSaveCopyPreview):
        raise TypeError("copy_preview must be a SingleSaveCopyPreview.")
    if confirm is not True:
        raise MemoryCardError("Moving a save requires explicit confirmation.")
    if progress is not None and not callable(progress):
        raise TypeError("progress must be callable.")
    if cancel is not None and not callable(cancel):
        raise TypeError("cancel must be callable.")
    if copy_preview.source_kind != "image" or copy_preview.destination_kind != "image":
        return _move_cross_format_save(
            copy_preview, cancel=cancel, progress=progress,
        )
    if cancel is not None and cancel():
        raise MemoryCardCopyCancelled("Move cancelled before destination staging.")
    source = Path(copy_preview.source_card_path)
    destination = Path(copy_preview.destination_card_path)
    if _resolve_delete_card(source)[0] == _resolve_delete_card(destination)[0]:
        raise MemoryCardError("Source and destination must be different memory cards.")
    if card_file_identity(str(source)) != copy_preview.source_identity:
        raise MemoryCardError("Source card changed after the move preview.")
    initial_source = inspect_memory_card(source)
    selected = _selected_save(initial_source, copy_preview.save_name)
    selected_snapshot = _snapshot_contents(
        _save_snapshots(source, (selected,))[selected.dir_name]
    )
    if card_file_identity(str(source)) != copy_preview.source_identity:
        raise MemoryCardError("Source card changed while validating the move preview.")
    destination_backup = ""
    source_backup = ""
    deletion_backup = ""
    journal_path = None
    journal_inode = None
    destination_descriptor = None
    state = {
        "operation": "single-save-move",
        "version": 1,
        "status": "copy-in-progress",
        "save_directory": copy_preview.save_name,
        "source_card": str(source),
        "destination_card": str(destination),
        "source_identity": _identity_for_recovery(copy_preview.source_identity),
        "destination_identity": _identity_for_recovery(copy_preview.destination_identity),
        "export_identity": _identity_for_recovery(copy_preview.export_identity),
        "destination_backup": "",
        "source_backup": "",
        "deletion_backup": "",
        "deletion_recovery_record": "",
    }
    try:
        # A durable record must predate the first operation that can replace the
        # destination. An interruption during copy is therefore recoverable too.
        journal_path = source.parent / f".ps2mm-save-move-{secrets.token_hex(16)}.json"
        journal_inode = _write_move_recovery_record(journal_path, state)
        destination_backup = copy_single_save(
            copy_preview,
            replace_existing=copy_preview.import_preview.replaces_existing,
            progress=lambda done, total, message: _move_progress(
                progress, min(1.5, 1.5 * done / max(1, total)), 4, message,
            ),
            cancel=cancel,
        )
        state.update({
            "status": "destination-copy-created",
            "destination_backup": destination_backup,
        })
        journal_inode = _write_move_recovery_record(journal_path, state, journal_inode)
        destination_descriptor = _open_exclusive_card_access(destination)
        destination_fd_identity = os.fstat(destination_descriptor)
        destination_path_identity = destination.lstat()
        if ((destination_fd_identity.st_dev, destination_fd_identity.st_ino)
                != (destination_path_identity.st_dev, destination_path_identity.st_ino)):
            raise MemoryCardError("Destination path changed while acquiring its lock.")
        locked_destination_identity = card_file_identity(
            str(destination), descriptor=destination_descriptor,
        )
        with _card_reader(destination, destination_descriptor) as stream:
            destination_state = inspect_memory_card(destination, stream=stream)
        matches = [save for save in destination_state.saves
                   if save.dir_name == copy_preview.save_name]
        if (len(matches) != 1 or matches[0] != selected
                or _snapshot_contents(
                    _save_snapshots(
                        destination, matches, descriptor=destination_descriptor,
                    )[copy_preview.save_name]
                ) != selected_snapshot):
            raise MemoryCardError(
                f"Destination copy contents or metadata were not identical; source remains. "
                f"Destination backup: {destination_backup}"
            )
        if (card_file_identity(str(destination), descriptor=destination_descriptor)
                != locked_destination_identity
                or card_file_identity(str(source)) != copy_preview.source_identity
                or _snapshot_contents(
                    _save_snapshots(source, (selected,))[selected.dir_name]
                ) != selected_snapshot):
            raise MemoryCardError(
                f"Source or destination changed after destination copy; source was not removed. "
                f"Destination backup: {destination_backup}"
            )

        state.update({
            "status": "destination-verified",
            "destination_backup": destination_backup,
        })
        journal_inode = _write_move_recovery_record(journal_path, state, journal_inode)
        _move_progress(progress, 2, 4, "Destination save independently verified")
        if cancel is not None and cancel():
            raise MemoryCardCopyCancelled(
                "Move cancelled after copy verification; the source save remains."
            )
        source_backup = backup_memcard(str(source), str(source.parent / "backups"))
        backup_identity = card_file_identity(source_backup)
        if (not _card_copies_match(source, Path(source_backup))
                or card_file_identity(source_backup) != backup_identity
                or card_file_identity(str(source)) != copy_preview.source_identity):
            raise MemoryCardError("Could not verify source backup; source was not removed.")

        state.update({
            "status": "destination-verified-source-backed-up",
            "source_backup": source_backup,
        })
        journal_inode = _write_move_recovery_record(journal_path, state, journal_inode)

        delete_preview = prepare_single_save_delete(source, copy_preview.save_name)
        if (delete_preview.card_identity != copy_preview.source_identity
                or delete_preview.save != selected):
            raise MemoryCardError("Source changed before move deletion; source remains.")
        if cancel is not None and cancel():
            raise MemoryCardCopyCancelled(
                "Move cancelled before source deletion; both saves are retained."
            )
        state.update({
            "status": "source-deletion-in-progress",
            "source_backup": source_backup,
        })
        journal_inode = _write_move_recovery_record(journal_path, state, journal_inode)
        destination_descriptor_info = os.fstat(destination_descriptor)
        destination_path_info = destination.lstat()
        if ((destination_descriptor_info.st_dev, destination_descriptor_info.st_ino)
                != (destination_path_info.st_dev, destination_path_info.st_ino)
                or card_file_identity(str(destination), descriptor=destination_descriptor)
                != locked_destination_identity):
            raise MemoryCardError(
                "Destination changed before source deletion; source remains."
            )
        with _card_reader(destination, destination_descriptor) as stream:
            destination_state = inspect_memory_card(destination, stream=stream)
        matches = [save for save in destination_state.saves
                   if save.dir_name == copy_preview.save_name]
        if (len(matches) != 1 or matches[0] != selected
                or _snapshot_contents(
                    _save_snapshots(
                        destination, matches, descriptor=destination_descriptor,
                    )[copy_preview.save_name]
                ) != selected_snapshot):
            raise MemoryCardError(
                "Destination save changed before source deletion; source remains."
            )
        _move_progress(progress, 3, 4, "Destination verified; removing source save")
        def record_deletion_journal(path):
            nonlocal journal_inode
            state["deletion_recovery_record"] = path
            journal_inode = _write_move_recovery_record(
                journal_path, state, journal_inode,
            )

        deletion_backup = delete_single_save(
            delete_preview,
            confirm=True,
            _recovery_callback=record_deletion_journal,
        )
        state.update({
            "status": "complete",
            "deletion_backup": deletion_backup,
            "deletion_recovery_record": state["deletion_recovery_record"],
        })
        journal_inode = _write_move_recovery_record(journal_path, state, journal_inode)
        _move_progress(progress, 4, 4, "Move complete; recovery data retained")
        return SingleSaveMoveResult(
            destination_backup,
            source_backup,
            deletion_backup,
            str(journal_path),
            deletion_recovery_record=state["deletion_recovery_record"],
        )
    except Exception as exc:
        if journal_path is not None:
            state["status"] = "partial-or-recovery-required"
            state["deletion_backup"] = deletion_backup
            try:
                journal_inode = _write_move_recovery_record(journal_path, state, journal_inode)
            except Exception:
                pass
        details = [
            f"Move did not complete safely: {exc}",
            *( [f"Destination backup: {destination_backup}"] if destination_backup else [] ),
            *( [f"Source backup: {source_backup}"] if source_backup else [] ),
            *( [f"Recovery record: {journal_path}"] if journal_path else [] ),
        ]
        cancelled = isinstance(exc, MemoryCardCopyCancelled)
        if not cancelled and state.get("status") != "source-deletion-in-progress":
            try:
                cancelled = bool(cancel is not None and cancel())
            except Exception:
                pass
        if cancelled:
            raise MemoryCardCopyCancelled("\n".join(details)) from exc
        raise MemoryCardError("\n".join(details)) from exc
    finally:
        if destination_descriptor is not None:
            _close_exclusive_card_access(destination_descriptor)
