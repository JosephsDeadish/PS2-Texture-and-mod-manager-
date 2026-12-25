"""Experimental, non-destructive single-save copy between PS2 cards.

The two-step API is designed for dialogs: prepare a preview before asking the
user to confirm, then pass that exact preview to ``copy_single_save``. It uses
the extracted-save export/import path and never implements a move.
"""

import hashlib
import os
import stat
from dataclasses import dataclass
from pathlib import Path

from src.core.memory_card import (
    SaveImportPreview,
    card_file_identity,
    export_save_directory,
    import_extracted_save_directory,
    preview_extracted_save_import,
)


class MemoryCardCopyError(Exception):
    """A single-save copy could not safely proceed."""


@dataclass(frozen=True)
class SingleSaveCopyPreview:
    """Frozen copy inputs and the target conflict/capacity preview."""

    source_card_path: str
    destination_card_path: str
    save_name: str
    exported_directory: str
    source_identity: tuple
    destination_identity: tuple
    export_identity: tuple
    import_preview: SaveImportPreview


def _resolve_card(path):
    card = Path(path).expanduser()
    try:
        info = card.lstat()
        if (
            not stat.S_ISREG(info.st_mode)
            or stat.S_ISLNK(info.st_mode)
            or _is_reparse_point(info)
        ):
            raise MemoryCardCopyError("Card must be a regular, non-linked file.")
        resolved = card.resolve(strict=True)
        identity = card_file_identity(str(resolved))
        after = resolved.lstat()
        if (
            _path_identity(info)[:2] != _path_identity(after)[:2]
            or not stat.S_ISREG(after.st_mode)
            or _is_reparse_point(after)
        ):
            raise MemoryCardCopyError("Card path changed while its identity was captured.")
        return resolved, identity
    except MemoryCardCopyError:
        raise
    except (OSError, ValueError) as exc:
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


def _same_card(source_identity, destination_identity):
    return source_identity[:2] == destination_identity[:2]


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
                child_info = child.stat(follow_symlinks=False)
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


def prepare_single_save_copy(
    source_card_path: str,
    save_name: str,
    destination_card_path: str,
    staging_directory: str,
) -> SingleSaveCopyPreview:
    """Export one save and preview target conflict/capacity without writing cards.

    ``staging_directory`` must be an existing directory chosen by the caller.
    The export does not overwrite: use a unique staging directory per preview
    or remove a previous export before reusing the same directory and save ID.
    The exported save remains there across the confirmation dialog; the caller
    is responsible for cleanup when it is no longer needed.
    """
    source, source_identity = _resolve_card(source_card_path)
    destination, destination_identity = _resolve_card(destination_card_path)
    if _same_card(source_identity, destination_identity):
        raise MemoryCardCopyError("Source and destination are the same card.")

    exported = Path(export_save_directory(
        str(source), save_name, staging_directory,
    )).resolve(strict=True)
    if card_file_identity(str(source)) != source_identity:
        raise MemoryCardCopyError("Source card changed during save export.")
    if card_file_identity(str(destination)) != destination_identity:
        raise MemoryCardCopyError("Destination card changed during save preview.")

    import_preview = preview_extracted_save_import(str(exported), str(destination))
    export_identity = _export_identity(exported)
    if (
        card_file_identity(str(source)) != source_identity
        or card_file_identity(str(destination)) != destination_identity
    ):
        raise MemoryCardCopyError("A card changed while the copy preview was prepared.")
    return SingleSaveCopyPreview(
        source_card_path=str(source),
        destination_card_path=str(destination),
        save_name=save_name,
        exported_directory=str(exported),
        source_identity=source_identity,
        destination_identity=destination_identity,
        export_identity=export_identity,
        import_preview=import_preview,
    )


def copy_single_save(
    preview: SingleSaveCopyPreview,
    *,
    replace_existing: bool = False,
) -> str:
    """Copy the previewed save; replacement requires explicit confirmation.

    Returns the verified full-card backup path made by the underlying import
    operation. The source card is never used as a write target.
    """
    if not isinstance(preview, SingleSaveCopyPreview):
        raise TypeError("preview must be a SingleSaveCopyPreview.")
    source, source_identity = _resolve_card(preview.source_card_path)
    destination, destination_identity = _resolve_card(preview.destination_card_path)
    if _same_card(source_identity, destination_identity):
        raise MemoryCardCopyError("Source and destination are the same card.")
    if (
        source_identity != preview.source_identity
        or destination_identity != preview.destination_identity
    ):
        raise MemoryCardCopyError("A card changed after the copy preview.")
    if _export_identity(preview.exported_directory) != preview.export_identity:
        raise MemoryCardCopyError("Exported save changed after the copy preview.")

    current_preview = preview_extracted_save_import(
        preview.exported_directory, str(destination),
    )
    if current_preview != preview.import_preview:
        raise MemoryCardCopyError("Conflict or capacity state changed after the copy preview.")
    if current_preview.replaces_existing and not replace_existing:
        raise MemoryCardCopyError(
            f"Save {current_preview.directory_id} already exists; explicitly confirm replacement."
        )
    if (
        not current_preview.replaces_existing
        and current_preview.estimated_size_bytes > current_preview.free_bytes
    ):
        raise MemoryCardCopyError("Destination card does not have enough free space.")

    backup_path = import_extracted_save_directory(
        preview.exported_directory,
        str(destination),
        replace_existing=replace_existing,
        expected_destination_identity=preview.destination_identity,
    )
    if card_file_identity(str(source)) != preview.source_identity:
        raise MemoryCardCopyError(
            f"Source card changed during copy; destination backup is available at {backup_path}."
        )
    return backup_path
