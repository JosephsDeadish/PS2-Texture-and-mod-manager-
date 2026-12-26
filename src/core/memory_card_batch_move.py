"""Sequential, confirmed save moves between memory-card images.

Each item delegates its copy, verification, source deletion, backups, and
durable recovery journal to the single-save move operation. A batch is not
atomic; any uncertainty or external change stops later items. Cooperative
card locks do not exclude uncooperative writers, so verification is repeated
immediately before source deletion.
"""

import json
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Callable

from src.core.memory_card import (
    MemoryCardError,
    card_file_identity,
    preview_extracted_save_import,
)
from src.core.memory_card_backend import inspect_memory_card
from src.core.memory_card_batch_copy import (
    BatchCopyPreview,
    _contents,
    _geometry,
    prepare_batch_copy,
)
from src.core.memory_card_copy import (
    MemoryCardCopyError,
    _resolve_card,
)
from src.core.memory_card_operations import (
    _save_snapshots,
    move_single_save,
)


def _resolve_image_card(path):
    resolved, kind, identity = _resolve_card(path)
    if kind != "image":
        raise MemoryCardCopyError("Batch transfers currently support image cards only.")
    return resolved, identity


@dataclass(frozen=True)
class BatchMovePreview:
    """Frozen card identities, selected save snapshots, and copy estimates."""

    copy_preview: BatchCopyPreview
    source_all_saves: tuple
    source_snapshots: tuple
    source_geometry: tuple

    @property
    def items(self):
        return self.copy_preview.items

    @property
    def source_identity(self):
        return self.copy_preview.source_identity

    @property
    def destination_identity(self):
        return self.copy_preview.destination_identity

    @property
    def initial_free_bytes(self):
        return self.copy_preview.initial_free_bytes

    @property
    def estimated_new_bytes(self):
        return self.copy_preview.estimated_new_bytes

    @property
    def capacity_note(self):
        return self.copy_preview.capacity_note


@dataclass(frozen=True)
class BatchMoveItemResult:
    save_name: str
    status: str  # moved, skipped, cancelled, or uncertain
    destination_backup: str = ""
    source_backup: str = ""
    deletion_backup: str = ""
    recovery_record: str = ""
    error: str = ""


@dataclass(frozen=True)
class BatchMoveResult:
    items: tuple[BatchMoveItemResult, ...]
    stop_reason: str = ""  # empty, cancelled, changed, or failure
    error: str = ""


def prepare_batch_move(
    source_card_path,
    save_names,
    destination_card_path,
    staging_directory,
) -> BatchMovePreview:
    """Freeze selected saves and preview destination conflicts and capacity."""
    try:
        copy_preview = prepare_batch_copy(
            source_card_path,
            save_names,
            destination_card_path,
            staging_directory,
        )
        source = Path(copy_preview.source_card_path)
        resolved, identity = _resolve_image_card(source)
        inspection = inspect_memory_card(source)
        snapshots = _save_snapshots(source, inspection.saves)
        if (resolved != source or identity != copy_preview.source_identity
                or card_file_identity(str(source)) != identity
                or card_file_identity(copy_preview.destination_card_path)
                != copy_preview.destination_identity):
            raise MemoryCardError("Source changed while the batch move preview was prepared.")
        return BatchMovePreview(
            copy_preview,
            inspection.saves,
            tuple(snapshots.items()),
            _geometry(inspection),
        )
    except MemoryCardCopyError:
        raise


def _verify_pre_move(
    source,
    destination,
    expected_source,
    expected_destination,
    expected_source_saves,
    expected_source_snapshots,
    expected_destination_saves,
    expected_destination_snapshots,
    expected_source_geometry,
    expected_geometry,
):
    source_path, source_identity = _resolve_image_card(source)
    destination_path, destination_identity = _resolve_image_card(destination)
    if (source_path != source or destination_path != destination
            or source_identity != expected_source
            or destination_identity != expected_destination):
        raise MemoryCardError("Source or destination card changed unexpectedly.")

    source_state = inspect_memory_card(source)
    destination_state = inspect_memory_card(destination)
    current_source_snapshots = _save_snapshots(source, source_state.saves)
    current_destination_snapshots = _save_snapshots(destination, destination_state.saves)
    if (
        source_state.saves != tuple(expected_source_saves)
        or current_source_snapshots != expected_source_snapshots
        or {save.dir_name: save for save in destination_state.saves}
        != expected_destination_saves
        or current_destination_snapshots != expected_destination_snapshots
        or _geometry(source_state) != expected_source_geometry
        or _geometry(destination_state) != expected_geometry
        or card_file_identity(str(source)) != expected_source
        or card_file_identity(str(destination)) != expected_destination
    ):
        raise MemoryCardError("Source or destination contents changed unexpectedly.")


def _remaining_status(reason):
    return "cancelled" if reason == "cancelled" else "skipped"


def _read_recovery_details(source, destination, save_name, previous_records):
    """Find this move's durable journal and backups after an ambiguous error."""
    candidates = []
    for path in source.parent.glob(".ps2mm-save-move-*.json"):
        if path in previous_records:
            continue
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
            if (data.get("operation") == "single-save-move"
                    and data.get("source_card") == str(source)
                    and data.get("destination_card") == str(destination)
                    and data.get("save_directory") == save_name):
                candidates.append((path, data))
        except (OSError, ValueError, TypeError):
            continue
    if not candidates:
        return "", "", "", ""
    record_path, record = max(candidates, key=lambda pair: pair[1].get("version", 0))
    return (
        str(record.get("destination_backup") or ""),
        str(record.get("source_backup") or ""),
        str(record.get("deletion_backup") or ""),
        str(record_path),
    )


def move_batch(
    preview: BatchMovePreview,
    *,
    confirm: bool,
    replace_save_names=(),
    is_cancelled: Callable[[], bool] | None = None,
    progress: Callable[[BatchMoveItemResult, int, int], None] | None = None,
) -> BatchMoveResult:
    """Move selected saves in order, stopping on failure or external change.

    Replacement is explicit per conflicting save. Cancellation and progress
    callbacks run between items. A failed item is ``uncertain``; consult its
    retained recovery record and backups before retrying.
    """
    if not isinstance(preview, BatchMovePreview):
        raise TypeError("preview must be a BatchMovePreview.")
    if confirm is not True:
        raise MemoryCardError("Batch move requires explicit confirmation.")
    if isinstance(replace_save_names, (str, bytes)):
        raise TypeError("replace_save_names must be an iterable of exact save IDs.")
    replacements = tuple(replace_save_names)
    conflicts = {
        item.save_name for item in preview.items
        if item.import_preview.replaces_existing
    }
    if (any(not isinstance(name, str) for name in replacements)
            or len(set(replacements)) != len(replacements)
            or not set(replacements) <= conflicts):
        raise MemoryCardError("Replacement authorization must name previewed conflicts exactly.")
    if is_cancelled is not None and not callable(is_cancelled):
        raise TypeError("is_cancelled must be callable.")
    if progress is not None and not callable(progress):
        raise TypeError("progress must be callable.")

    source = Path(preview.copy_preview.source_card_path)
    destination = Path(preview.copy_preview.destination_card_path)
    expected_source = preview.source_identity
    expected_destination = preview.destination_identity
    expected_source_saves = list(preview.source_all_saves)
    expected_source_snapshots = dict(preview.source_snapshots)
    expected_destination_saves = {
        save.dir_name: save for save in preview.copy_preview.destination_saves
    }
    expected_destination_snapshots = dict(preview.copy_preview.destination_snapshots)
    results = []
    reason = error = ""

    for item in preview.items:
        previous_records = set(source.parent.glob(".ps2mm-save-move-*.json"))
        try:
            if is_cancelled is not None and is_cancelled():
                reason = "cancelled"
                break
        except Exception as exc:
            reason, error = "failure", f"Cancellation callback failed: {exc}"
            break
        try:
            _verify_pre_move(
                source,
                destination,
                expected_source,
                expected_destination,
                expected_source_saves,
                expected_source_snapshots,
                expected_destination_saves,
                expected_destination_snapshots,
                preview.source_geometry,
                preview.copy_preview.destination_geometry,
            )
        except Exception as exc:
            reason, error = "changed", str(exc)
            break

        if item.import_preview.replaces_existing and item.save_name not in replacements:
            result = BatchMoveItemResult(
                item.save_name, "skipped", error="Replacement not authorized.",
            )
            results.append(result)
        else:
            try:
                current = preview_extracted_save_import(
                    item.exported_directory, str(destination),
                )
                if (
                    current.directory_id != item.import_preview.directory_id
                    or current.file_count != item.import_preview.file_count
                    or current.total_size_bytes != item.import_preview.total_size_bytes
                    or current.estimated_size_bytes != item.import_preview.estimated_size_bytes
                    or current.replaces_existing != item.import_preview.replaces_existing
                    or current.metadata_warnings != item.import_preview.metadata_warnings
                ):
                    raise MemoryCardError("Destination conflict or save preview changed.")
                if current.estimated_size_bytes > current.free_bytes:
                    result = BatchMoveItemResult(
                        item.save_name, "skipped", error="Insufficient destination capacity.",
                    )
                    results.append(result)
                    reason, error = "failure", result.error
                    if progress is not None:
                        try:
                            progress(result, len(results), len(preview.items))
                        except Exception as callback_exc:
                            error += f"; progress callback failed: {callback_exc}"
                    break

                refreshed = replace(
                    item,
                    source_identity=expected_source,
                    destination_identity=expected_destination,
                    import_preview=current,
                )
                moved = move_single_save(refreshed, confirm=True)
                result = BatchMoveItemResult(
                    item.save_name,
                    "moved",
                    moved.destination_backup,
                    moved.source_backup,
                    moved.deletion_backup,
                    moved.recovery_record,
                )
            except Exception as exc:
                destination_backup, source_backup, deletion_backup, recovery_record = (
                    _read_recovery_details(
                        source, destination, item.save_name, previous_records,
                    )
                )
                result = BatchMoveItemResult(
                    item.save_name,
                    "uncertain" if recovery_record else "skipped",
                    destination_backup,
                    source_backup,
                    deletion_backup,
                    recovery_record,
                    str(exc),
                )
                results.append(result)
                reason, error = "failure", str(exc)
                if progress is not None:
                    try:
                        progress(result, len(results), len(preview.items))
                    except Exception as callback_exc:
                        error += f"; progress callback failed: {callback_exc}"
                break

            results.append(result)
            try:
                expected_source_saves = [
                    save for save in expected_source_saves
                    if save.dir_name != item.save_name
                ]
                expected_source_snapshots.pop(item.save_name, None)
                expected_destination_saves[item.save_name] = next(
                    save for save in preview.copy_preview.source_saves
                    if save.dir_name == item.save_name
                )
                current_source, expected_source = _resolve_image_card(source)
                current_destination, expected_destination = _resolve_image_card(destination)
                source_state = inspect_memory_card(current_source)
                destination_state = inspect_memory_card(current_destination)
                source_current_snapshots = _save_snapshots(source, source_state.saves)
                destination_current_snapshots = _save_snapshots(
                    destination, destination_state.saves,
                )
                destination_current_saves = {
                    save.dir_name: save for save in destination_state.saves
                }
                if (
                    source_state.saves != tuple(expected_source_saves)
                    or source_current_snapshots != expected_source_snapshots
                    or destination_current_saves != expected_destination_saves
                    or _geometry(destination_state)
                    != preview.copy_preview.destination_geometry
                    or _geometry(source_state) != preview.source_geometry
                    or _contents(destination_current_snapshots[item.save_name])
                    != dict(preview.copy_preview.source_contents)[item.save_name]
                    or any(
                        destination_current_snapshots.get(name) != snapshot
                        for name, snapshot in expected_destination_snapshots.items()
                        if name != item.save_name
                    )
                    or card_file_identity(str(source)) != expected_source
                    or card_file_identity(str(destination)) != expected_destination
                ):
                    raise MemoryCardError("Card changed or failed verification after the move.")
                expected_destination_snapshots = destination_current_snapshots
            except Exception as exc:
                reason, error = "changed", str(exc) or (
                    f"{type(exc).__name__} during post-move verification."
                )
                result = replace(result, status="uncertain", error=error)
                results[-1] = result

        if progress is not None:
            try:
                progress(result, len(results), len(preview.items))
            except Exception as exc:
                if reason:
                    error += f"; progress callback failed: {exc}"
                else:
                    reason, error = "failure", f"Progress callback failed: {exc}"
        if reason:
            break

    remaining = preview.items[len(results):]
    status = _remaining_status(reason)
    results.extend(
        BatchMoveItemResult(item.save_name, status, error=error or "Not attempted.")
        for item in remaining
    )
    return BatchMoveResult(tuple(results), reason, error)
