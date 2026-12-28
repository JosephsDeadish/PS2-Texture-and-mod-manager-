"""Preview and safely execute ordered batches of save-package card imports.

Capacity and conflicts are revalidated immediately before each import because
earlier items can change both. The batch is sequential, not atomic; every
successful item has the verified backup returned by the existing staged
single-save importer.
"""

from dataclasses import dataclass
from pathlib import Path
from typing import Callable

from .memory_card import MemoryCardError, card_file_identity
from .memory_card_backend import inspect_memory_card
from .memory_card_copy import MemoryCardCopyError, _resolve_card
from .memory_card_packages import (
    import_save_package,
    inspect_save_package,
    preview_save_package_import,
)


_CAPACITY_NOTICE = (
    "Capacity previews describe the card at batch-preview time; execution "
    "revalidates capacity before each item."
)


@dataclass(frozen=True)
class BatchPackageImportItemPreview:
    source_path: str
    package_format: str | None = None
    directory_id: str | None = None
    source_identity: object = None
    import_preview: object = None
    conflicts: tuple[str, ...] = ()
    error: str | None = None


@dataclass(frozen=True)
class BatchPackageImportPreview:
    card_path: str
    card_identity: tuple
    items: tuple[BatchPackageImportItemPreview, ...]
    capacity_is_cumulative: bool = False
    capacity_notice: str = _CAPACITY_NOTICE


@dataclass(frozen=True)
class BatchPackageImportItemResult:
    item: BatchPackageImportItemPreview
    status: str  # succeeded, failed, skipped, uncertain, cancelled, not_attempted
    backup_path: str | None = None
    error: str | None = None


@dataclass(frozen=True)
class BatchPackageImportResult:
    items: tuple[BatchPackageImportItemResult, ...]
    outcome: str  # completed, partial, failed, cancelled, or uncertain
    stop_reason: str | None = None
    error: str | None = None


def _resolve_import_card(path):
    try:
        card, kind, identity = _resolve_card(path)
    except MemoryCardCopyError as exc:
        raise MemoryCardError(str(exc)) from exc
    if kind != "image":
        raise MemoryCardError("Batch package import requires an image memory card.")
    return card, identity


def preview_batch_package_import(source_paths, card_path):
    """Freeze source order and identities and preview each import against a card.

    The capacity values are snapshots, not a fictional cumulative estimate;
    :func:`import_batch_package_saves` checks actual capacity before every
    item. Conflicts with the card and duplicate save IDs within the batch are
    recorded explicitly for the caller's per-item choice.
    """
    if isinstance(source_paths, (str, bytes, Path)):
        raise TypeError("source_paths must be an iterable of paths, not a single path.")
    card, card_identity = _resolve_import_card(card_path)
    items = []
    seen_ids = set()
    for source in source_paths:
        try:
            path = str(Path(source).expanduser().absolute())
        except (OSError, TypeError, ValueError) as exc:
            items.append(BatchPackageImportItemPreview(str(source), error=str(exc)))
            continue
        try:
            package_format, inspection = inspect_save_package(path)
            current_preview = preview_save_package_import(path, str(card))
            confirmed_format, confirmed_inspection = inspect_save_package(path)
            if (
                confirmed_format != package_format
                or confirmed_inspection.source_identity != inspection.source_identity
                or confirmed_inspection.directory_id != inspection.directory_id
            ):
                raise MemoryCardError("Save package changed while the batch preview was prepared.")
            if card_file_identity(str(card)) != card_identity:
                raise MemoryCardError("Card changed while the batch preview was prepared.")

            conflicts = []
            if current_preview.replaces_existing:
                conflicts.append("Save already exists on the card.")
            key = inspection.directory_id.casefold()
            if key in seen_ids:
                conflicts.append("An earlier batch item has the same save directory ID.")
            seen_ids.add(key)
            items.append(BatchPackageImportItemPreview(
                source_path=path,
                package_format=package_format,
                directory_id=inspection.directory_id,
                source_identity=inspection.source_identity,
                import_preview=current_preview,
                conflicts=tuple(conflicts),
            ))
        except Exception as exc:
            items.append(BatchPackageImportItemPreview(source_path=path, error=str(exc)))

    if card_file_identity(str(card)) != card_identity:
        raise MemoryCardError("Card changed during batch preview.")
    return BatchPackageImportPreview(str(card), card_identity, tuple(items))


def _validate_item_selection(selection, name, count):
    if isinstance(selection, (str, bytes)):
        raise TypeError(f"{name} must be an iterable of zero-based item indexes.")
    try:
        values = tuple(selection)
    except TypeError as exc:
        raise TypeError(f"{name} must be an iterable of zero-based item indexes.") from exc
    if any(type(index) is not int or index < 0 or index >= count for index in values):
        raise ValueError(f"{name} contains an invalid item index.")
    if len(set(values)) != len(values):
        raise ValueError(f"{name} contains duplicate item indexes.")
    return frozenset(values)


def import_batch_package_saves(
    preview: BatchPackageImportPreview, *,
    skip_items=(), replace_items=(),
    progress: Callable[[BatchPackageImportItemResult, int, int], None] | None = None,
    is_cancelled: Callable[[], bool] | None = None,
):
    """Import an ordered preview, with explicit skips/replacement authorizations.

    ``skip_items`` and ``replace_items`` contain zero-based preview indexes.
    Conflicts default to skip. Replacement is allowed only for a conflict
    shown in that frozen preview and explicitly authorized for that item.
    Cancellation and progress callbacks run between items. Any unexpected
    destination change or uncertain mutation stops the batch; no import is
    retried. Successful results carry the staged importer's verified backup.
    """
    if not isinstance(preview, BatchPackageImportPreview):
        raise TypeError("preview must be a BatchPackageImportPreview.")
    if progress is not None and not callable(progress):
        raise TypeError("progress must be callable.")
    if is_cancelled is not None and not callable(is_cancelled):
        raise TypeError("is_cancelled must be callable.")
    skipped = _validate_item_selection(skip_items, "skip_items", len(preview.items))
    replacements = _validate_item_selection(replace_items, "replace_items", len(preview.items))
    if skipped & replacements:
        raise ValueError("An item cannot be both skipped and authorized for replacement.")

    results = []
    expected_identity = preview.card_identity
    stop_reason = None
    batch_error = None
    cancelled = False

    for index, item in enumerate(preview.items):
        try:
            if is_cancelled is not None and is_cancelled():
                cancelled = True
                stop_reason = "cancelled"
                break
        except Exception as exc:
            stop_reason = "failure"
            batch_error = f"Cancellation callback failed: {exc}"
            break

        backup_path = None
        result = None
        if index in skipped:
            result = BatchPackageImportItemResult(item, "skipped", error="Skipped by user.")
        elif item.error:
            result = BatchPackageImportItemResult(item, "failed", error=item.error)
        else:
            try:
                card, actual_identity = _resolve_import_card(preview.card_path)
                if card != Path(preview.card_path) or actual_identity != expected_identity:
                    raise MemoryCardError("Card changed outside this batch; no import was attempted.")

                package_format, inspection = inspect_save_package(item.source_path)
                if (
                    package_format != item.package_format
                    or inspection.source_identity != item.source_identity
                    or inspection.directory_id != item.directory_id
                ):
                    raise MemoryCardError("Save package changed after batch preview.")
                current = preview_save_package_import(item.source_path, str(card))
                if card_file_identity(str(card)) != expected_identity:
                    raise MemoryCardError("Card changed during per-item import validation.")

                if current.replaces_existing:
                    if index not in replacements or not item.conflicts:
                        result = BatchPackageImportItemResult(
                            item, "skipped",
                            error="Save conflicts with the current card; replacement was not authorized.",
                        )
                    # The staged importer checks free space after removing the
                    # specifically authorized save; do not guess reclaimed space.
                elif current.estimated_size_bytes > current.free_bytes:
                    result = BatchPackageImportItemResult(
                        item, "failed", error="Not enough free card space for this save.",
                    )

                if result is None:
                    backup_digest = expected_identity[-1]
                    backup_size = expected_identity[2]
                    backup_path = import_save_package(
                        item.source_path, str(card),
                        replace_existing=bool(current.replaces_existing and index in replacements),
                        expected_destination_identity=expected_identity,
                        expected_source_identity=item.source_identity,
                    )
                    installed_identity = card_file_identity(str(card))
                    backup, backup_identity = _resolve_import_card(backup_path)
                    if (
                        backup_identity[:2] in (
                            expected_identity[:2], installed_identity[:2],
                        )
                        or backup_identity[2] != backup_size
                        or backup_identity[-1] != backup_digest
                    ):
                        raise MemoryCardError(
                            f"Imported card backup could not be verified against the "
                            f"pre-import card: {backup_path}"
                        )
                    installed = inspect_memory_card(str(card))
                    if (
                        card_file_identity(str(card)) != installed_identity
                        or not any(save.dir_name == item.directory_id for save in installed.saves)
                    ):
                        result = BatchPackageImportItemResult(
                            item, "uncertain", str(backup_path),
                            "Card changed or imported save could not be verified after commit.",
                        )
                        stop_reason = "uncertain"
                        batch_error = result.error
                    else:
                        expected_identity = installed_identity
                        result = BatchPackageImportItemResult(
                            item, "succeeded", str(backup_path),
                        )
            except Exception as exc:
                try:
                    _, after_error_identity = _resolve_import_card(preview.card_path)
                except Exception:
                    after_error_identity = None
                if after_error_identity != expected_identity:
                    result = BatchPackageImportItemResult(
                        item, "uncertain", str(backup_path) if backup_path else None,
                        f"Import outcome is uncertain; stopped without retrying: {exc}",
                    )
                    stop_reason = "uncertain"
                    batch_error = result.error
                else:
                    result = BatchPackageImportItemResult(
                        item, "failed", str(backup_path) if backup_path else None, str(exc),
                    )

        results.append(result)
        if progress is not None:
            try:
                progress(result, len(results), len(preview.items))
            except Exception as exc:
                stop_reason = "failure"
                batch_error = f"Progress callback failed: {exc}"
                break
        if stop_reason == "uncertain":
            break

    if cancelled:
        remainder_status = "cancelled"
        remainder_error = "Cancelled before this item was attempted."
    else:
        remainder_status = "not_attempted"
        remainder_error = (
            "Not attempted after the batch stopped." if stop_reason else
            "Not attempted."
        )
    for item in preview.items[len(results):]:
        results.append(BatchPackageImportItemResult(
            item, remainder_status, error=remainder_error,
        ))

    statuses = [result.status for result in results]
    if stop_reason == "uncertain":
        outcome = "uncertain"
    elif cancelled:
        outcome = "cancelled"
    elif any(status in ("failed", "not_attempted") for status in statuses):
        outcome = "partial" if "succeeded" in statuses else "failed"
    elif "skipped" in statuses:
        outcome = "partial" if "succeeded" in statuses else "completed"
    else:
        outcome = "completed"
    return BatchPackageImportResult(
        tuple(results), outcome, stop_reason, batch_error,
    )
