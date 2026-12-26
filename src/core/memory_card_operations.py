"""Confirmed, transactional deletion of a single PS2 memory-card save.

The caller must retain the preview for confirmation. Deletion requires an
atomic path exchange; platforms without that primitive are rejected rather
than falling back to an unguarded replacement.
"""

import hashlib
import json
import os
import secrets
import shutil
import stat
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


def delete_single_save(preview: SingleSaveDeletePreview, *, confirm: bool) -> str:
    """Delete the previewed save and return the verified full-card backup path.

    The operation holds the existing cooperative card lock through validation,
    backup, exchange and any rollback. Uncooperative writers are not excluded.
    """
    from mymc_py.ps2mc import ps2mc
    from mymc_py.ps2mc_dir import DF_EXISTS, mode_is_dir

    if not isinstance(preview, SingleSaveDeletePreview):
        raise TypeError("preview must be a SingleSaveDeletePreview.")
    if confirm is not True:
        raise MemoryCardError("Deletion requires explicit confirmation.")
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

        if not _exchange_card_paths(stage, card):
            raise MemoryCardError("Atomic card exchange is unavailable; deletion was not committed.")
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
            deletion_backup = delete_single_save(source_delete_preview, confirm=True)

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
        deletion_backup = delete_single_save(delete_preview, confirm=True)
        state.update({
            "status": "complete",
            "deletion_backup": deletion_backup,
        })
        journal_inode = _write_move_recovery_record(journal_path, state, journal_inode)
        _move_progress(progress, 4, 4, "Move complete; recovery data retained")
        return SingleSaveMoveResult(
            destination_backup, source_backup, deletion_backup, str(journal_path),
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
