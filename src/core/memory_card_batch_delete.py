"""Confirmed, sequential save deletion. A batch is not an atomic transaction.

Each successful item has its own verified full-card backup. The caller must
keep the preview unchanged through confirmation and close PCSX2 before use.
Locks are cooperative and held only by the single-save operation, not across
the batch; an uncooperative writer can race the checks.
"""

from dataclasses import dataclass
from pathlib import Path
from typing import Callable

from src.core.memory_card import MemoryCardError, card_file_identity
from src.core.memory_card_backend import MemoryCardSave, inspect_memory_card
from src.core.memory_card_operations import (
    SingleSaveDeletePreview,
    _resolve_delete_card,
    _save_snapshots,
    _selected_save,
    delete_single_save,
)


@dataclass(frozen=True)
class BatchDeletePreview:
    card_path: str
    card_identity: tuple
    saves: tuple[MemoryCardSave, ...]
    all_saves: tuple[MemoryCardSave, ...]
    snapshots: tuple
    geometry: tuple


@dataclass(frozen=True)
class BatchDeleteItemResult:
    save_name: str
    status: str  # deleted, failed, skipped, or cancelled
    backup_path: str = ""
    error: str = ""


@dataclass(frozen=True)
class BatchDeleteResult:
    items: tuple[BatchDeleteItemResult, ...]
    stop_reason: str = ""  # empty, cancelled, changed, or failure
    error: str = ""


def _geometry(inspection):
    return (
        inspection.format_name, inspection.physical_capacity_bytes,
        inspection.allocatable_capacity_bytes, inspection.page_size,
        inspection.spare_size, inspection.pages_per_cluster,
        inspection.clusters_per_card,
    )


def prepare_batch_delete(card_path: str, save_names) -> BatchDeletePreview:
    """Bind exact, distinct save IDs and complete save snapshots to one card."""
    if isinstance(save_names, (str, bytes)):
        raise MemoryCardError("Select one or more distinct save directory IDs.")
    names = tuple(save_names)
    if (not names or any(not isinstance(name, str) or not name for name in names)
            or len({name.casefold() for name in names}) != len(names)):
        raise MemoryCardError("Select one or more distinct save directory IDs.")
    card, identity = _resolve_delete_card(card_path)
    inspection = inspect_memory_card(card)
    selected = tuple(_selected_save(inspection, name) for name in names)
    snapshots = _save_snapshots(card, inspection.saves)
    if card_file_identity(str(card)) != identity:
        raise MemoryCardError("Card changed while the batch preview was prepared.")
    return BatchDeletePreview(
        str(card), identity, selected, inspection.saves,
        tuple(snapshots.items()), _geometry(inspection),
    )


def delete_batch(
    preview: BatchDeletePreview, *, confirm: bool,
    is_cancelled: Callable[[], bool] | None = None,
    on_progress: Callable[[BatchDeleteItemResult], None] | None = None,
) -> BatchDeleteResult:
    """Delete only the previewed saves, stopping on cancellation or any failure.

    Cancellation is checked between items, never during an individual delete.
    A failed item has an unknown outcome: consult its error and the card/backups
    before retrying. Remaining items are not attempted. ``on_progress``, if
    supplied, receives the result of each attempted item (not skipped or
    cancelled items). Callback errors stop the batch and preserve the results
    already reported; the callback runs outside the single-save lock.

    After each success, the new identity is accepted only after checking all
    remaining save metadata and contents against the confirmed preview. This
    cannot prove that an uncooperative writer did not replace or alter other
    parts of the card between the single-delete return and those checks.
    """
    if not isinstance(preview, BatchDeletePreview):
        raise TypeError("preview must be a BatchDeletePreview.")
    if confirm is not True:
        raise MemoryCardError("Batch deletion requires explicit confirmation.")
    if is_cancelled is not None and not callable(is_cancelled):
        raise TypeError("is_cancelled must be callable.")
    if on_progress is not None and not callable(on_progress):
        raise TypeError("on_progress must be callable.")

    card = Path(preview.card_path)
    expected_identity = preview.card_identity
    remaining = list(preview.all_saves)
    snapshots = dict(preview.snapshots)
    results = []
    reason = ""
    error = ""

    for selected in preview.saves:
        try:
            if is_cancelled is not None and is_cancelled():
                reason = "cancelled"
                break
        except Exception as exc:
            reason, error = "failure", f"Cancellation check failed: {exc}"
            break
        try:
            resolved, identity = _resolve_delete_card(card)
            if resolved != card or identity != expected_identity:
                reason, error = "changed", "Card changed after confirmation or between deletions."
                break
            if selected not in remaining or selected.dir_name not in snapshots:
                reason, error = "failure", "Preview is inconsistent; deletion was not attempted."
                break
            item_preview = SingleSaveDeletePreview(
                str(card), expected_identity, selected.dir_name, selected,
            )
            try:
                backup = delete_single_save(item_preview, confirm=True)
            except Exception as exc:
                item = BatchDeleteItemResult(
                    selected.dir_name, "failed", error=str(exc),
                )
                results.append(item)
                reason, error = "failure", str(exc)
                if on_progress is not None:
                    try:
                        on_progress(item)
                    except Exception as callback_exc:
                        error += f"; progress callback failed: {callback_exc}"
                break
            item = BatchDeleteItemResult(selected.dir_name, "deleted", backup)
            results.append(item)
            remaining.remove(selected)
            snapshots.pop(selected.dir_name)
            if on_progress is not None:
                try:
                    on_progress(item)
                except Exception as exc:
                    reason, error = "failure", f"Progress callback failed: {exc}"
                    break

            _, new_identity = _resolve_delete_card(card)
            inspection = inspect_memory_card(card)
            current_snapshots = _save_snapshots(card, inspection.saves)
            if (inspection.saves != tuple(remaining)
                    or _geometry(inspection) != preview.geometry
                    or current_snapshots != snapshots
                    or card_file_identity(str(card)) != new_identity):
                reason, error = "changed", "Card changed or could not be verified after deletion."
                break
            expected_identity = new_identity
        except Exception as exc:
            reason, error = "failure", f"Could not validate card: {exc}"
            break

    status = "cancelled" if reason == "cancelled" else "skipped"
    results.extend(
        BatchDeleteItemResult(save.dir_name, status, error=error)
        for save in preview.saves[len(results):]
    )
    return BatchDeleteResult(tuple(results), reason, error)
