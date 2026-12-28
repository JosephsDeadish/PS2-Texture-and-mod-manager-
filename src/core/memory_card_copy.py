"""Experimental, non-destructive single-save copies between PS2 cards."""

import hashlib
import os
import stat
from dataclasses import dataclass
from pathlib import Path

from src.core.folder_card_fs_transaction import folder_card_write_support
from src.core.memory_card import (
    SaveImportPreview,
    card_file_identity,
    export_save_directory,
    import_extracted_save_directory,
    preview_extracted_save_import,
)
from src.core.memory_card_folder import (
    FolderMemoryCardError,
    export_folder_save_directory,
    inspect_folder_memory_card,
)
from src.core.memory_card_folder_backup import (
    FolderCardBackupError,
    FolderCardBackupSnapshot,
    preview_folder_card_backup,
)
from src.core.memory_card_folder_import import (
    FolderSaveImportCancelled,
    FolderSaveImportPreview,
    FolderSaveImportResult,
    import_folder_save,
    preview_folder_save_import,
)
from src.core.memory_card_folder_write import FolderMemoryCardWriteError


class MemoryCardCopyError(Exception):
    """A single-save copy could not safely proceed."""


class MemoryCardCopyCancelled(MemoryCardCopyError):
    """A single-save copy was cancelled before destination publication."""


@dataclass(frozen=True)
class SingleSaveCopyPreview:
    """Frozen source, destination, and shared-save transfer preview."""

    source_card_path: str
    destination_card_path: str
    save_name: str
    exported_directory: str
    source_identity: object
    destination_identity: object
    export_identity: tuple
    import_preview: object
    source_kind: str
    destination_kind: str

    @property
    def conflicts(self):
        return tuple(getattr(self.import_preview, "conflicts", ()))

    @property
    def replaces_existing(self):
        return bool(getattr(self.import_preview, "replaces_existing", False))


def _resolve_card(path, *, destination=False, descriptor=None):
    card = Path(path).expanduser()
    try:
        info = card.lstat()
        if stat.S_ISDIR(info.st_mode):
            if stat.S_ISLNK(info.st_mode) or _is_reparse_point(info):
                raise MemoryCardCopyError("Folder card must not be a link or reparse point.")
            resolved = card.resolve(strict=True)
            snapshot = preview_folder_card_backup(resolved)
            inspect_folder_memory_card(resolved)
            if destination:
                supported, reason = folder_card_write_support(resolved)
                if not supported:
                    raise MemoryCardCopyError(reason)
            return resolved, "folder", snapshot
        if (
            not stat.S_ISREG(info.st_mode)
            or stat.S_ISLNK(info.st_mode)
            or _is_reparse_point(info)
        ):
            raise MemoryCardCopyError("Card must be a regular, non-linked file or folder card.")
        resolved = card.resolve(strict=True)
        identity = card_file_identity(str(resolved), descriptor=descriptor)
        after = resolved.lstat()
        if (
            _path_identity(info)[:2] != _path_identity(after)[:2]
            or not stat.S_ISREG(after.st_mode)
            or _is_reparse_point(after)
        ):
            raise MemoryCardCopyError("Card path changed while its identity was captured.")
        return resolved, "image", identity
    except MemoryCardCopyError:
        raise
    except (FolderCardBackupError, FolderMemoryCardError, OSError, ValueError) as exc:
        raise MemoryCardCopyError(f"Could not identify card {card}: {exc}") from exc


def _path_identity(info):
    return (
        info.st_dev,
        info.st_ino,
        info.st_mode,
        info.st_size,
        info.st_mtime_ns,
        info.st_ctime_ns,
    )


def _is_reparse_point(info):
    return bool(
        getattr(info, "st_file_attributes", 0)
        & getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x400)
    )


def _same_card(source_kind, source_identity, destination_kind, destination_identity):
    if source_kind != destination_kind:
        return False
    if source_kind == "folder":
        return source_identity.root_identity == destination_identity.root_identity
    return source_identity[:2] == destination_identity[:2]


def _folder_cards_overlap(source, destination):
    source = Path(source)
    destination = Path(destination)
    return (
        source == destination
        or source in destination.parents
        or destination in source.parents
    )


def _export_identity(root):
    """Fingerprint the exported tree so a dialog cannot substitute its input."""
    root = Path(root)
    entries = []

    def visit(directory, relative):
        before = directory.lstat()
        if (
            not stat.S_ISDIR(before.st_mode)
            or stat.S_ISLNK(before.st_mode)
            or _is_reparse_point(before)
        ):
            raise MemoryCardCopyError("Exported save contains a linked or invalid directory.")
        entries.append((relative, _path_identity(before)))
        try:
            with os.scandir(directory) as scan:
                children = sorted(scan, key=lambda entry: entry.name)
            for child in children:
                child_path = directory / child.name
                child_info = child_path.lstat()
                child_relative = f"{relative}/{child.name}" if relative else child.name
                if stat.S_ISDIR(child_info.st_mode):
                    visit(child_path, child_relative)
                elif stat.S_ISREG(child_info.st_mode) and not _is_reparse_point(child_info):
                    digest = hashlib.sha256()
                    flags = os.O_RDONLY | getattr(os, "O_BINARY", 0) | getattr(os, "O_NOFOLLOW", 0)
                    descriptor = os.open(child_path, flags)
                    with os.fdopen(descriptor, "rb") as stream:
                        opened = os.fstat(stream.fileno())
                        if _path_identity(opened) != _path_identity(child_info):
                            raise MemoryCardCopyError("Exported save changed during preview.")
                        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
                            digest.update(chunk)
                        if _path_identity(os.fstat(stream.fileno())) != _path_identity(child_info):
                            raise MemoryCardCopyError("Exported save changed during preview.")
                    entries.append((child_relative, _path_identity(child_info), digest.digest()))
                else:
                    raise MemoryCardCopyError("Exported save contains an unsupported filesystem entry.")
        finally:
            after = directory.lstat()
            if _path_identity(after) != _path_identity(before):
                raise MemoryCardCopyError("Exported save changed during preview.")

    try:
        visit(root, "")
    except MemoryCardCopyError:
        raise
    except OSError as exc:
        raise MemoryCardCopyError(f"Could not fingerprint exported save: {exc}") from exc
    return tuple(entries)


def _assert_card_unchanged(path, kind, expected, *, destination=False):
    _resolved, current_kind, current_identity = _resolve_card(
        path, destination=destination,
    )
    if current_kind != kind or current_identity != expected:
        raise MemoryCardCopyError("A card changed after the copy preview.")


def _copy_progress(progress, done, total, message):
    if progress is not None:
        progress(done, total, message)


def _copy_cancelled(cancel):
    return bool(cancel is not None and cancel())


def prepare_single_save_copy(
    source_card_path: str,
    save_name: str,
    destination_card_path: str,
    staging_directory: str,
    *,
    progress=None,
    cancel=None,
) -> SingleSaveCopyPreview:
    """Export one save and preview target conflict/capacity without writing cards."""
    source, source_kind, source_identity = _resolve_card(source_card_path)
    destination, destination_kind, destination_identity = _resolve_card(
        destination_card_path, destination=True,
    )
    if _same_card(source_kind, source_identity, destination_kind, destination_identity):
        raise MemoryCardCopyError("Source and destination are the same card.")
    if (
        source_kind == destination_kind == "folder"
        and _folder_cards_overlap(source, destination)
    ):
        raise MemoryCardCopyError(
            "Folder cards cannot be copied when one is inside the other."
        )
    if _copy_cancelled(cancel):
        raise MemoryCardCopyCancelled("Copy preview cancelled before save export.")

    _copy_progress(progress, 0, 3, "Exporting save to the shared representation")
    if source_kind == "folder":
        exported = export_folder_save_directory(
            str(source), save_name, staging_directory, progress=progress, cancel=cancel,
        )
    else:
        exported = export_save_directory(
            str(source), save_name, staging_directory, progress=progress, cancel=cancel,
        )
    exported = str(Path(exported).resolve(strict=True))
    _assert_card_unchanged(source, source_kind, source_identity)
    _assert_card_unchanged(destination, destination_kind, destination_identity, destination=True)
    if _copy_cancelled(cancel):
        raise MemoryCardCopyCancelled("Copy preview cancelled after save export.")

    _copy_progress(progress, 1, 3, "Validating destination conflict and capacity")
    try:
        if destination_kind == "folder":
            import_preview = preview_folder_save_import(
                exported, str(destination), progress=lambda done, total, message: _copy_progress(
                    progress, 1 + min(1, done / max(1, total)), 3, message,
                ), cancel=cancel,
            )
        else:
            import_preview = preview_extracted_save_import(exported, str(destination))
    except (FolderMemoryCardWriteError, FolderMemoryCardError, MemoryCardCopyError):
        raise
    except Exception as exc:
        raise MemoryCardCopyError(f"Could not preview save destination: {exc}") from exc

    export_identity = _export_identity(exported)
    _assert_card_unchanged(source, source_kind, source_identity)
    _assert_card_unchanged(destination, destination_kind, destination_identity, destination=True)
    _copy_progress(progress, 3, 3, "Copy preview ready")
    return SingleSaveCopyPreview(
        source_card_path=str(source),
        destination_card_path=str(destination),
        save_name=save_name,
        exported_directory=exported,
        source_identity=source_identity,
        destination_identity=destination_identity,
        export_identity=export_identity,
        import_preview=import_preview,
        source_kind=source_kind,
        destination_kind=destination_kind,
    )


def copy_single_save(
    preview: SingleSaveCopyPreview,
    *,
    replace_existing: bool = False,
    progress=None,
    cancel=None,
):
    """Copy the previewed save without modifying its source card."""
    if not isinstance(preview, SingleSaveCopyPreview):
        raise TypeError("preview must be a SingleSaveCopyPreview.")
    if _copy_cancelled(cancel):
        raise MemoryCardCopyCancelled("Copy cancelled before destination staging.")
    source, source_kind, source_identity = _resolve_card(preview.source_card_path)
    destination, destination_kind, destination_identity = _resolve_card(
        preview.destination_card_path, destination=True,
    )
    if _same_card(source_kind, source_identity, destination_kind, destination_identity):
        raise MemoryCardCopyError("Source and destination are the same card.")
    if (
        source_kind == destination_kind == "folder"
        and _folder_cards_overlap(source, destination)
    ):
        raise MemoryCardCopyError(
            "Folder cards cannot be copied when one is inside the other."
        )
    if (
        source_kind != preview.source_kind
        or destination_kind != preview.destination_kind
        or source_identity != preview.source_identity
        or destination_identity != preview.destination_identity
    ):
        raise MemoryCardCopyError("A card changed after the copy preview.")
    if _export_identity(preview.exported_directory) != preview.export_identity:
        raise MemoryCardCopyError("Exported save changed after the copy preview.")

    _copy_progress(progress, 0, 3, "Revalidating copy preview")
    if destination_kind == "folder":
        current_preview = preview_folder_save_import(
            preview.exported_directory, str(destination),
            progress=lambda done, total, message: _copy_progress(
                progress, min(1, done / max(1, total)), 3, message,
            ), cancel=cancel,
        )
    else:
        current_preview = preview_extracted_save_import(
            preview.exported_directory, str(destination),
        )
    if current_preview != preview.import_preview:
        raise MemoryCardCopyError("Conflict or capacity state changed after the copy preview.")
    conflicts = tuple(getattr(current_preview, "conflicts", ()))
    if conflicts:
        raise MemoryCardCopyError("; ".join(conflicts))
    replaces_existing = bool(getattr(current_preview, "replaces_existing", False))
    if replaces_existing and not replace_existing:
        raise MemoryCardCopyError(
            f"Save {current_preview.directory_id} already exists; explicitly confirm replacement."
        )
    if (
        not replaces_existing
        and current_preview.estimated_size_bytes > current_preview.free_bytes
    ):
        raise MemoryCardCopyError("Destination card does not have enough free space.")
    _assert_card_unchanged(source, source_kind, preview.source_identity)
    _assert_card_unchanged(
        destination, destination_kind, preview.destination_identity, destination=True,
    )
    if _copy_cancelled(cancel):
        raise MemoryCardCopyCancelled("Copy cancelled before destination publication.")

    _copy_progress(progress, 1, 3, "Copying save into destination card")
    if destination_kind == "folder":
        result = import_folder_save(
            current_preview,
            progress=lambda done, total, message: _copy_progress(
                progress, 1 + min(1, done / max(1, total)), 3, message,
            ),
            cancel=cancel,
        )
    else:
        result = import_extracted_save_directory(
            preview.exported_directory,
            str(destination),
            replace_existing=replace_existing,
            expected_destination_identity=preview.destination_identity,
            progress=lambda done, total, message: _copy_progress(
                progress, 1 + min(1, done / max(1, total)), 3, message,
            ),
            cancel=cancel,
        )
    _assert_card_unchanged(source, source_kind, preview.source_identity)
    _copy_progress(progress, 3, 3, "Destination save verified")
    return result
