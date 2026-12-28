"""Experimental sequential complete-save copies from PS2 cards to image cards.

Previews and staging exports must be retained until execution finishes. A batch
is not atomic; each import makes its own verified destination backup. Close
PCSX2 first: locks are cooperative and are not held across the whole batch.
"""

import hashlib
import os
import stat
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Callable

from .memory_card import card_file_identity, preview_extracted_save_import
from .memory_card_backend import inspect_memory_card
from .memory_card_folder import inspect_folder_memory_card
from .memory_card_copy import (
    MemoryCardCopyError, _resolve_card, _same_card, copy_single_save,
    prepare_single_save_copy,
)
from .memory_card_operations import _save_snapshots, _selected_save


@dataclass(frozen=True)
class BatchCopyPreview:
    source_card_path: str
    destination_card_path: str
    source_identity: object
    destination_identity: tuple
    items: tuple
    source_saves: tuple
    source_contents: tuple
    destination_saves: tuple
    destination_snapshots: tuple
    destination_geometry: tuple
    initial_free_bytes: int
    estimated_new_bytes: int
    capacity_note: str
    source_kind: str = "image"


@dataclass(frozen=True)
class BatchCopyItemResult:
    save_name: str
    status: str  # copied, skipped, cancelled, or uncertain
    backup_path: str = ""
    error: str = ""


@dataclass(frozen=True)
class BatchCopyResult:
    items: tuple[BatchCopyItemResult, ...]
    stop_reason: str = ""  # empty, cancelled, changed, or failure
    error: str = ""


def _geometry(inspection):
    return (
        inspection.format_name, inspection.physical_capacity_bytes,
        inspection.allocatable_capacity_bytes, inspection.page_size,
        inspection.spare_size, inspection.pages_per_cluster,
        inspection.clusters_per_card,
    )


def _folder_save_contents(exported_directory):
    """Return the same path/content digest tree used by image-card snapshots."""
    root = Path(exported_directory)

    def visit(directory, relative=""):
        try:
            before = directory.lstat()
            if not stat.S_ISDIR(before.st_mode) or stat.S_ISLNK(before.st_mode):
                raise MemoryCardCopyError("Staged folder save contains an invalid directory.")
            children = []
            with os.scandir(directory) as entries:
                for entry in sorted(entries, key=lambda item: item.name):
                    if not relative and entry.name == ".ps2mm-save-metadata.json":
                        continue
                    path = directory / entry.name
                    info = path.lstat()
                    name = entry.name.encode("latin-1")
                    if stat.S_ISDIR(info.st_mode) and not stat.S_ISLNK(info.st_mode):
                        value = visit(path, f"{relative}/{entry.name}")
                    elif stat.S_ISREG(info.st_mode) and not stat.S_ISLNK(info.st_mode):
                        digest = hashlib.sha256()
                        with path.open("rb") as stream:
                            opened = os.fstat(stream.fileno())
                            if (opened.st_dev, opened.st_ino, opened.st_size,
                                    opened.st_mtime_ns, opened.st_ctime_ns) != (
                                    info.st_dev, info.st_ino, info.st_size,
                                    info.st_mtime_ns, info.st_ctime_ns):
                                raise MemoryCardCopyError("Staged save file changed while opening.")
                            for chunk in iter(lambda: stream.read(1024 * 1024), b""):
                                digest.update(chunk)
                            after = os.fstat(stream.fileno())
                            if (after.st_dev, after.st_ino, after.st_size,
                                    after.st_mtime_ns, after.st_ctime_ns) != (
                                    info.st_dev, info.st_ino, info.st_size,
                                    info.st_mtime_ns, info.st_ctime_ns):
                                raise MemoryCardCopyError("Staged save file changed while reading.")
                        value = digest.digest()
                    else:
                        raise MemoryCardCopyError("Staged save contains an unsafe filesystem entry.")
                    children.append((name, value))
            after = directory.lstat()
            if (before.st_dev, before.st_ino, before.st_mtime_ns, before.st_ctime_ns) != (
                    after.st_dev, after.st_ino, after.st_mtime_ns, after.st_ctime_ns):
                raise MemoryCardCopyError("Staged save directory changed while reading.")
            return tuple(children)
        except MemoryCardCopyError:
            raise
        except (OSError, UnicodeEncodeError) as exc:
            raise MemoryCardCopyError(f"Could not verify staged folder save: {exc}") from exc

    return visit(root)


def _resolve_image_card(path):
    resolved, kind, identity = _resolve_card(path)
    if kind != "image":
        raise MemoryCardCopyError("Batch migration destination must be an image card.")
    return resolved, identity


def _contents(snapshot):
    """Drop allocation-dependent entry metadata but retain paths and bytes."""
    _, children = snapshot
    if isinstance(children, bytes):
        return children
    return tuple((name, _contents(child)) for name, child in children)


def prepare_batch_copy(source_card_path, save_names, destination_card_path, staging_directory):
    """Freeze exact save IDs, card identities, exports and per-item previews.

    The existing staging directory must be dedicated to this preview; exports
    remain there and are caller-owned. A folder card may be a read-only source;
    the destination must be an image card. Per-item free space is the initial
    card state, not a reservation. Replacement capacity is unknown until staged.
    """
    if isinstance(save_names, (str, bytes)):
        raise MemoryCardCopyError("Select one or more distinct save directory IDs.")
    names = tuple(save_names)
    if (not names or any(not isinstance(name, str) or not name for name in names)
            or len({name.casefold() for name in names}) != len(names)):
        raise MemoryCardCopyError("Select one or more distinct save directory IDs.")
    source, source_kind, source_identity = _resolve_card(source_card_path)
    destination, destination_kind, destination_identity = _resolve_card(
        destination_card_path, destination=True,
    )
    if destination_kind != "image":
        raise MemoryCardCopyError("Batch migration destination must be a validated image card.")
    if _same_card(source_kind, source_identity, destination_kind, destination_identity):
        raise MemoryCardCopyError("Source and destination are the same card.")
    if source_kind == "folder":
        source_inspection = inspect_folder_memory_card(source)
        saves_by_name = {save.name: save for save in source_inspection.saves}
        if len(saves_by_name) != len(source_inspection.saves):
            raise MemoryCardCopyError("Folder card contains ambiguous save directory IDs.")
        saves = tuple(saves_by_name.get(name) for name in names)
        if any(save is None for save in saves):
            raise MemoryCardCopyError("A selected save no longer exists on the source card.")
    else:
        source_inspection = inspect_memory_card(source)
        saves = tuple(_selected_save(source_inspection, name) for name in names)
        contents = _save_snapshots(source, saves)
    target_inspection = inspect_memory_card(destination)
    snapshots = _save_snapshots(destination, target_inspection.saves)
    items = tuple(
        prepare_single_save_copy(str(source), name, str(destination), staging_directory)
        for name in names
    )
    if source_kind == "folder":
        contents = {
            item.save_name: _folder_save_contents(item.exported_directory) for item in items
        }
    if (_resolve_card(str(source))[2] != source_identity
            or card_file_identity(str(destination)) != destination_identity
            or any(item.source_identity != source_identity
                   or item.destination_identity != destination_identity for item in items)):
        raise MemoryCardCopyError("A card changed while the batch preview was prepared.")
    return BatchCopyPreview(
        str(source), str(destination), source_identity, destination_identity,
        items, saves, tuple((name, _contents(contents[name]) if source_kind == "image"
                            else contents[name]) for name in names),
        target_inspection.saves, tuple(snapshots.items()), _geometry(target_inspection),
        target_inspection.free_bytes,
        sum(item.import_preview.estimated_size_bytes for item in items
            if not item.import_preview.replaces_existing),
        "Estimates are not reservations; actual sequential capacity may differ. "
        "Space recoverable by replacements is unknown until each staged import.",
        source_kind,
    )


def copy_batch(
    preview: BatchCopyPreview, *, confirm: bool, replace_save_names=(),
    is_cancelled: Callable[[], bool] | None = None,
    progress: Callable[[BatchCopyItemResult, int, int], None] | None = None,
) -> BatchCopyResult:
    """Copy confirmed saves in order. Conflicts are skipped unless named explicitly.

    Cancellation and progress callbacks run between saves. Progress receives a
    provisional ``verifying`` status for successful writes; the returned result
    is only marked ``copied`` after the callback and subsequent revalidation.
    A write exception or failed post-write verification is ``uncertain``, not
    a confirmed failure: inspect the destination and backups before retrying.
    Remaining items are skipped. Successful items include verified backup paths.
    Uncooperative writers can race between the single-copy commit and our
    verification; this service does not provide whole-batch isolation.
    """
    if not isinstance(preview, BatchCopyPreview):
        raise TypeError("preview must be a BatchCopyPreview.")
    if confirm is not True:
        raise MemoryCardCopyError("Batch copy requires explicit confirmation.")
    if isinstance(replace_save_names, (str, bytes)):
        raise TypeError("replace_save_names must be an iterable of exact save IDs.")
    replacements = tuple(replace_save_names)
    conflicts = {item.save_name for item in preview.items if item.import_preview.replaces_existing}
    if (any(not isinstance(name, str) for name in replacements)
            or len(set(replacements)) != len(replacements)
            or not set(replacements) <= conflicts):
        raise MemoryCardCopyError("Replacement authorization must name previewed conflicts exactly.")
    if is_cancelled is not None and not callable(is_cancelled):
        raise TypeError("is_cancelled must be callable.")
    if progress is not None and not callable(progress):
        raise TypeError("progress must be callable.")

    source, destination = Path(preview.source_card_path), Path(preview.destination_card_path)
    expected = preview.destination_identity
    expected_saves = {save.dir_name: save for save in preview.destination_saves}
    expected_snapshots = dict(preview.destination_snapshots)
    source_saves = {
        (save.dir_name if preview.source_kind == "image" else save.name): save
        for save in preview.source_saves
    }
    source_contents = dict(preview.source_contents)
    results = []
    reason = error = ""
    for item in preview.items:
        try:
            if is_cancelled is not None and is_cancelled():
                reason = "cancelled"
                break
        except Exception as exc:
            reason, error = "failure", f"Cancellation callback failed: {exc}"
            break
        try:
            source_path, source_kind, source_id = _resolve_card(source)
            target_path, target_kind, target_id = _resolve_card(destination, destination=True)
            if (source_path != source or source_kind != preview.source_kind
                    or target_path != destination or target_kind != "image"
                    or source_id != preview.source_identity or target_id != expected):
                reason, error = "changed", "Source or destination card changed unexpectedly."
                break
            if item.import_preview.replaces_existing and item.save_name not in replacements:
                result = BatchCopyItemResult(item.save_name, "skipped", error="Replacement not authorized.")
            else:
                current = preview_extracted_save_import(item.exported_directory, str(destination))
                if replace(current, free_bytes=item.import_preview.free_bytes) != item.import_preview:
                    reason, error = "changed", "Conflict or save preview changed unexpectedly."
                    break
                if not current.replaces_existing and current.estimated_size_bytes > current.free_bytes:
                    result = BatchCopyItemResult(item.save_name, "skipped", error="Insufficient free space.")
                else:
                    refreshed = replace(item, destination_identity=expected, import_preview=current)
                    backup = ""
                    try:
                        backup = copy_single_save(
                            refreshed, replace_existing=item.save_name in replacements,
                        )
                        _, backup_identity = _resolve_image_card(backup)
                        if (backup_identity[:2] == expected[:2]
                                or (preview.source_kind == "image"
                                    and backup_identity[:2] == preview.source_identity[:2])
                                or backup_identity[-1] != expected[-1]):
                            raise MemoryCardCopyError("Destination backup could not be verified.")
                        _, new_identity = _resolve_image_card(destination)
                        if backup_identity[:2] == new_identity[:2]:
                            raise MemoryCardCopyError("Destination backup aliases the installed card.")
                        inspection = inspect_memory_card(destination)
                        snapshots = _save_snapshots(destination, inspection.saves)
                        actual_saves = {save.dir_name: save for save in inspection.saves}
                        if preview.source_kind == "image":
                            expected_saves[item.save_name] = source_saves[item.save_name]
                        else:
                            expected_saves[item.save_name] = actual_saves.get(item.save_name)
                        if (len(actual_saves) != len(inspection.saves)
                                or expected_saves[item.save_name] is None
                                or actual_saves != expected_saves
                                or _geometry(inspection) != preview.destination_geometry
                                or _contents(snapshots[item.save_name]) != source_contents[item.save_name]
                                or any(snapshots.get(name) != snapshot for name, snapshot
                                       in expected_snapshots.items() if name != item.save_name)
                                or card_file_identity(str(destination)) != new_identity
                                or card_file_identity(backup) != backup_identity
                                or _resolve_card(str(source))[2] != preview.source_identity):
                            raise MemoryCardCopyError("Post-copy card verification failed.")
                        expected_snapshots = snapshots
                        expected = new_identity
                        result = BatchCopyItemResult(item.save_name, "copied", backup)
                    except Exception as exc:
                        result = BatchCopyItemResult(item.save_name, "uncertain", backup, str(exc))
                        reason, error = "failure", str(exc)
            if progress is not None:
                callback_error = ""
                try:
                    reported = (replace(result, status="verifying")
                                if result.status == "copied" else result)
                    progress(reported, len(results) + 1, len(preview.items))
                except Exception as exc:
                    callback_error = f"Progress callback failed: {exc}"
                if result.status in ("copied", "skipped"):
                    try:
                        source_path, source_kind, source_id = _resolve_card(source)
                        target_path, target_id = _resolve_image_card(destination)
                        if (source_path != source or source_kind != preview.source_kind
                                or target_path != destination
                                or source_id != preview.source_identity or target_id != expected):
                            raise MemoryCardCopyError("Source or destination card changed.")
                        if result.status == "copied":
                            inspection = inspect_memory_card(destination)
                            copied = _selected_save(inspection, item.save_name)
                            snapshots = _save_snapshots(destination, (copied,))
                            if ((preview.source_kind == "image"
                                 and copied != source_saves[item.save_name])
                                    or _contents(snapshots[item.save_name])
                                    != source_contents[item.save_name]
                                    or card_file_identity(result.backup_path) != backup_identity
                                    or card_file_identity(str(destination)) != expected
                                    or _resolve_card(str(source))[2] != preview.source_identity):
                                raise MemoryCardCopyError("Copied save or card backup changed.")
                    except Exception as exc:
                        reason = "changed"
                        error = f"Could not verify card after progress callback: {exc}"
                        if callback_error:
                            error += f" {callback_error}"
                        if result.status == "copied":
                            result = replace(result, status="uncertain", error=error)
                if callback_error and not reason:
                    reason, error = "failure", callback_error
            results.append(result)
            if reason:
                break
        except Exception as exc:
            reason, error = "failure", f"Could not validate copy: {exc}"
            break

    status = "cancelled" if reason == "cancelled" else "skipped"
    results.extend(BatchCopyItemResult(item.save_name, status, error=error or "Not attempted.")
                   for item in preview.items[len(results):])
    return BatchCopyResult(tuple(results), reason, error)
