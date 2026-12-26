"""Confirmed, non-atomic batches of extracted-save replacements.

Each item uses the staged single-save importer and its full-card backup.
Close PCSX2 first: locks are cooperative and do not span the batch.
"""

from dataclasses import dataclass
from pathlib import Path
from typing import Callable

from .memory_card import (
    MemoryCardError,
    card_file_identity,
    extracted_save_identity,
    import_extracted_save_directory,
    preview_extracted_save_import,
)
from .memory_card_backend import inspect_memory_card
from .memory_card_copy import MemoryCardCopyError, _resolve_card
from .memory_card_operations import _save_snapshots, _selected_save


@dataclass(frozen=True)
class BatchRestoreItemPreview:
    save_id: str
    source_directory: str
    source_identity: object
    import_preview: object


@dataclass(frozen=True)
class BatchRestorePreview:
    card_path: str
    card_identity: tuple
    items: tuple[BatchRestoreItemPreview, ...]
    snapshots: tuple
    geometry: tuple
    capacity_is_cumulative: bool = False
    capacity_notice: str = (
        "Capacity is shown for the initial card, not cumulatively. Replacement "
        "may reclaim space; the importer checks actual capacity for each item."
    )


@dataclass(frozen=True)
class BatchRestoreItemResult:
    item: BatchRestoreItemPreview
    status: str  # succeeded, failed, uncertain, cancelled, not_attempted
    backup_path: str | None = None  # only independently verified backups
    error: str | None = None


@dataclass(frozen=True)
class BatchRestoreResult:
    items: tuple[BatchRestoreItemResult, ...]
    outcome: str  # completed, partial, failed, cancelled, uncertain
    stop_reason: str | None = None
    error: str | None = None


def _card(path):
    try:
        card, kind, identity = _resolve_card(path)
    except MemoryCardCopyError as exc:
        raise MemoryCardError(str(exc)) from exc
    if kind != "image":
        raise MemoryCardError("Batch save restore requires an image memory card.")
    return card, identity


def _geometry(inspection):
    return (
        inspection.format_name, inspection.physical_capacity_bytes,
        inspection.allocatable_capacity_bytes, inspection.page_size,
        inspection.spare_size, inspection.pages_per_cluster,
        inspection.clusters_per_card,
    )


def preview_batch_restore(selections, card_path) -> BatchRestorePreview:
    """Preview ordered ``(exact_save_id, extracted_folder)`` replacements.

    Every ID must exist exactly once on the card and match its folder's
    manifest. Duplicate, including case-colliding, selected IDs are rejected.
    No card is written during preview.
    """
    if isinstance(selections, (str, bytes, Path)):
        raise TypeError("selections must contain (save_id, folder) pairs.")
    pairs = tuple(selections)
    if not pairs:
        raise MemoryCardError("Select at least one save to restore.")
    card, identity = _card(card_path)
    inspection = inspect_memory_card(card)
    snapshots = _save_snapshots(card, inspection.saves)
    items = []
    seen = set()
    for pair in pairs:
        try:
            save_id, source = pair
        except (ValueError, TypeError) as exc:
            raise MemoryCardError("Each selection must contain a save ID and folder.") from exc
        if not isinstance(save_id, str) or not save_id or save_id.casefold() in seen:
            raise MemoryCardError("Save IDs must be nonempty and distinct.")
        seen.add(save_id.casefold())
        _selected_save(inspection, save_id)
        source = str(Path(source).expanduser().absolute())
        plan = extracted_save_identity(source)
        if plan.directory_id != save_id:
            raise MemoryCardError("Backup folder ID does not match the selected save.")
        summary = preview_extracted_save_import(source, str(card))
        if summary.directory_id != save_id or not summary.replaces_existing:
            raise MemoryCardError("Selected save no longer exists on the card.")
        if extracted_save_identity(source) != plan:
            raise MemoryCardError("Backup folder changed during preview.")
        items.append(BatchRestoreItemPreview(save_id, source, plan, summary))
    if card_file_identity(str(card)) != identity:
        raise MemoryCardError("Card changed during batch restore preview.")
    return BatchRestorePreview(str(card), identity, tuple(items),
                               tuple(snapshots.items()), _geometry(inspection))


def _matches_source(snapshot, plan):
    """Compare every staged save file and directory with the confirmed plan."""
    from mymc_py.ps2mc_dir import mode_is_dir, mode_is_file

    files = {}
    directories = set()

    def visit(node, path):
        metadata, content = node
        if mode_is_dir(metadata[0]):
            if path:
                directories.add(path)
            for name, child in content:
                part = name.decode("latin-1")
                visit(child, f"{path}/{part}" if path else part)
        elif mode_is_file(metadata[0]):
            files[path] = content.hex()
        else:
            raise MemoryCardError("Restored save has an unsupported entry.")

    visit(snapshot, "")
    return (
        files == {file.relative_path: file.sha256 for file in plan.files}
        and directories == {directory.relative_path for directory in plan.directories}
    )


def _matches_metadata(save, plan):
    def matches(actual, expected):
        return all(
            getattr(expected, name) is None
            or getattr(actual, name) == getattr(expected, name)
            for name in ("mode", "attributes", "created_at", "modified_at")
        )

    files = {entry.relative_path[len(plan.directory_id) + 1:]: entry
             for entry in save.files}
    directories = {entry.relative_path[len(plan.directory_id) + 1:]: entry
                   for entry in save.directories}
    return (
        matches(save, plan)
        and set(files) == {entry.relative_path for entry in plan.files}
        and set(directories) == {entry.relative_path for entry in plan.directories}
        and all(matches(files[entry.relative_path], entry) for entry in plan.files)
        and all(matches(directories[entry.relative_path], entry) for entry in plan.directories)
    )


def restore_batch(
    preview: BatchRestorePreview, *, confirm_replacements: bool,
    progress: Callable[[BatchRestoreItemResult, int, int], None] | None = None,
    is_cancelled: Callable[[], bool] | None = None,
) -> BatchRestoreResult:
    """Restore the exact previewed replacements, stopping after any failure.

    ``progress(item, completed, total)`` runs after an attempted item and
    outside the card lock; callers must not modify the card in callbacks.
    Cancellation is checked between items. An importer exception is always
    uncertain: it may have committed even if the card currently looks unchanged.
    The operation does not protect against uncooperative writers or a card
    substitution between the individual import returning and post-validation,
    or against changes after the last post-validation (including in callbacks).
    """
    if not isinstance(preview, BatchRestorePreview):
        raise TypeError("preview must be a BatchRestorePreview.")
    if confirm_replacements is not True:
        raise MemoryCardError("Explicit confirmation of replacements is required.")
    if progress is not None and not callable(progress):
        raise TypeError("progress must be callable.")
    if is_cancelled is not None and not callable(is_cancelled):
        raise TypeError("is_cancelled must be callable.")

    results = []
    expected_identity = preview.card_identity
    snapshots = dict(preview.snapshots)
    stop_reason = None
    error = None

    for item in preview.items:
        try:
            if is_cancelled is not None and is_cancelled():
                stop_reason = "cancelled"
                break
        except Exception as exc:
            stop_reason, error = "failure", f"Cancellation callback failed: {exc}"
            break
        attempted = False
        verified_backup = None
        backup = None
        try:
            card, identity = _card(preview.card_path)
            if card != Path(preview.card_path) or identity != expected_identity:
                raise MemoryCardError("Card changed outside this batch.")
            if extracted_save_identity(item.source_directory) != item.source_identity:
                raise MemoryCardError("Backup folder changed after preview.")
            current = preview_extracted_save_import(item.source_directory, str(card))
            if current.directory_id != item.save_id or not current.replaces_existing:
                raise MemoryCardError("Confirmed replacement no longer exists.")
            if card_file_identity(str(card)) != expected_identity:
                raise MemoryCardError("Card changed during restore validation.")

            attempted = True
            backup = import_extracted_save_directory(
                item.source_directory, str(card), replace_existing=True,
                expected_destination_identity=expected_identity,
                expected_source_identity=item.source_identity,
                expected_save_id=item.save_id,
            )
            card, new_identity = _card(preview.card_path)
            if card != Path(preview.card_path):
                raise MemoryCardError("Card path changed after restore.")
            backup_file, backup_identity = _card(backup)
            if (backup_identity[:2] in (expected_identity[:2], new_identity[:2])
                    or backup_identity[2] != expected_identity[2]
                    or backup_identity[-1] != expected_identity[-1]):
                raise MemoryCardError(f"Could not verify returned backup: {backup}")
            verified_backup = str(backup_file)
            inspection = inspect_memory_card(card)
            actual = _save_snapshots(card, inspection.saves)
            restored = _selected_save(inspection, item.save_id)
            if (card_file_identity(str(card)) != new_identity
                    or _geometry(inspection) != preview.geometry
                    or set(actual) != set(snapshots)
                    or any(actual[name] != snapshot for name, snapshot in snapshots.items()
                           if name != item.save_id)
                    or not _matches_source(actual[item.save_id], item.source_identity)
                    or not _matches_metadata(restored, item.source_identity)
                    or card_file_identity(str(backup_file)) != backup_identity
                    or card_file_identity(str(card)) != new_identity):
                raise MemoryCardError("Restored card or backup could not be verified.")
            snapshots = actual
            expected_identity = new_identity
            result = BatchRestoreItemResult(item, "succeeded", verified_backup)
        except Exception as exc:
            status = "uncertain" if attempted else "failed"
            message = str(exc)
            if backup and not verified_backup:
                message += f" Returned backup not independently verified: {backup}"
            result = BatchRestoreItemResult(item, status, verified_backup, message)
            stop_reason, error = status, message

        results.append(result)
        if progress is not None:
            try:
                progress(result, len(results), len(preview.items))
            except Exception as exc:
                callback_error = f"Progress callback failed: {exc}"
                error = f"{error}; {callback_error}" if error else callback_error
                if stop_reason != "uncertain":
                    stop_reason = "failure"
                break
        if stop_reason:
            break

    remainder = "cancelled" if stop_reason == "cancelled" else "not_attempted"
    results.extend(
        BatchRestoreItemResult(item, remainder, error="Not attempted after batch stopped.")
        for item in preview.items[len(results):]
    )
    if stop_reason == "uncertain":
        outcome = "uncertain"
    elif stop_reason == "cancelled":
        outcome = "cancelled"
    elif stop_reason:
        outcome = "partial" if any(item.status == "succeeded" for item in results) else "failed"
    else:
        outcome = "completed"
    return BatchRestoreResult(tuple(results), outcome, stop_reason, error)
