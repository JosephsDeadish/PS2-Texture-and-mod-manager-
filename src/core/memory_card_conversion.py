"""Staged, non-destructive creation of a PS2 image from one or more cards."""

import os
import sys
import tempfile
from collections import Counter
from dataclasses import dataclass
from pathlib import Path

from .folder_card_fs_transaction import (
    FolderCardTransactionError, _LinuxBackend, _WindowsBackend, _validate_name,
    folder_card_write_support,
)
from .memory_card import card_file_identity, create_formatted_memcard, export_save_directory
from .memory_card_backend import inspect_memory_card
from .memory_card_batch_copy import _contents, copy_batch, prepare_batch_copy
from .memory_card_copy import _resolve_card
from .memory_card_folder import inspect_folder_memory_card
from .memory_card_folder_backup import preview_folder_card_backup
from .memory_card_folder_import import (
    import_folder_save, preview_folder_save_import,
)
from .memory_card_operations import _save_snapshots


class CardConversionError(Exception):
    """Conversion stopped; retained staging must be inspected before retrying."""


@dataclass(frozen=True)
class CardConversionSource:
    path: str
    kind: str
    identity: object
    names: tuple[str, ...]
    batch: object


@dataclass(frozen=True)
class CardConversionPreview:
    destination: str
    size_mb: int
    parent_identity: tuple[int, int]
    recovery_directory: str
    recovery_identity: tuple[int, int]
    staged_card: str
    staged_identity: tuple
    sources: tuple[CardConversionSource, ...]
    conflicts: tuple[str, ...]
    estimated_bytes: int
    free_bytes: int


@dataclass(frozen=True)
class ImageToFolderItemPreview:
    save_name: str
    exported_path: str
    source_identity: object
    import_preview: object


@dataclass(frozen=True)
class ImageToFolderPreview:
    source: str
    source_identity: object
    destination: str
    destination_snapshot: object
    destination_save_names: tuple[str, ...]
    recovery_directory: str
    items: tuple[ImageToFolderItemPreview, ...]
    conflicts: tuple[str, ...]
    estimated_bytes: int
    free_bytes: int
    write_support_notice: str


@dataclass(frozen=True)
class ImageToFolderItemResult:
    item: ImageToFolderItemPreview
    status: str
    verified_backup: str | None = None
    recovery_directory: str | None = None
    error: str | None = None


@dataclass(frozen=True)
class ImageToFolderResult:
    items: tuple[ImageToFolderItemResult, ...]
    outcome: str
    recovery_directory: str
    stop_reason: str | None = None
    error: str | None = None


def _backend():
    if os.name == "nt":
        return _WindowsBackend()
    if sys.platform.startswith("linux"):
        return _LinuxBackend()
    raise CardConversionError("Safe no-replace image publication is unavailable on this platform.")


def _source(path):
    resolved, kind, identity = _resolve_card(path)
    if kind == "folder":
        inspection = inspect_folder_memory_card(resolved)
        names = tuple(save.name for save in inspection.saves)
    else:
        inspection = inspect_memory_card(resolved)
        names = tuple(save.dir_name for save in inspection.saves)
    if _resolve_card(resolved)[2] != identity:
        raise CardConversionError("Source changed during inspection.")
    return resolved, kind, identity, names


def prepare_card_conversion(source_paths, destination, size_mb, *, cancel=None):
    """Stage an empty image and inspect every source; no input is modified.

    The exclusive recovery directory is retained even after cancellation or
    errors. Conflicts prevent publication; no provider is silently selected.
    """
    if isinstance(source_paths, (str, bytes, os.PathLike)):
        raise TypeError("source_paths must be an iterable of cards.")
    paths = tuple(source_paths)
    if not paths or size_mb not in (8, 16, 32, 64) or isinstance(size_mb, bool):
        raise CardConversionError("Choose source cards and an 8/16/32/64 MiB image capacity.")
    dest = Path(destination).expanduser().absolute()
    _validate_name(dest.name)
    backend = _backend()
    with backend.open_directory(dest.parent) as parent:
        parent_id = backend.identity(parent)
        if backend.path_identity(dest.parent) != parent_id:
            raise CardConversionError("Destination directory changed.")
        if os.path.lexists(dest):
            raise CardConversionError("Destination already exists; nothing was replaced.")
    resolved_sources = []
    for path in paths:
        if cancel and cancel():
            raise CardConversionError("Cancelled before staging.")
        resolved, kind, identity, names = _source(path)
        if any(_same_source(kind, identity, other[1], other[2]) for other in resolved_sources):
            raise CardConversionError("The same source card was selected more than once.")
        if kind == "folder" and (dest.parent == resolved or resolved in dest.parent.parents):
            raise CardConversionError("Destination cannot be inside a source folder card.")
        resolved_sources.append((resolved, kind, identity, names))

    stage = None
    try:
        stage = Path(tempfile.mkdtemp(prefix=".ps2mm-card-conversion-", dir=dest.parent))
        stage_id = backend.path_identity(stage)
        if backend.path_identity(dest.parent) != parent_id:
            raise CardConversionError("Destination directory changed during staging.")
        card = stage / "card.ps2"
        create_formatted_memcard(str(card), size_mb)
        staged_identity = card_file_identity(str(card))
        inspection = inspect_memory_card(card)
        sources = []
        for index, (source, kind, identity, names) in enumerate(resolved_sources):
            if cancel and cancel():
                raise CardConversionError("Cancelled during preparation.")
            if _resolve_card(source)[2] != identity:
                raise CardConversionError("Source changed during preparation.")
            batch = None
            if names:
                directory = stage / f"source-{index}"
                directory.mkdir()
                batch = prepare_batch_copy(source, names, card, directory)
                if batch.source_identity != identity or batch.destination_identity != staged_identity:
                    raise CardConversionError("A card changed during preparation.")
            sources.append(CardConversionSource(str(source), kind, identity, names, batch))
        counts = Counter(name.casefold() for item in sources for name in item.names)
        conflicts = tuple(sorted(name for name, count in counts.items() if count > 1))
        estimate = sum(item.batch.estimated_new_bytes for item in sources if item.batch)
        return CardConversionPreview(
            str(dest), size_mb, parent_id, str(stage), stage_id, str(card), staged_identity,
            tuple(sources), conflicts, estimate, inspection.free_bytes,
        )
    except Exception as exc:
        raise CardConversionError(
            f"{exc}\nRecovery directory retained: {stage or '(none created)'}"
        ) from exc


def _same_source(kind, identity, other_kind, other_identity):
    if kind != other_kind:
        return False
    if kind == "folder":
        return identity.root_identity == other_identity.root_identity
    return identity[:2] == other_identity[:2]


def convert_card(preview, *, confirm, cancel=None, progress=None):
    """Populate and verify a staged image, then publish it without replacement."""
    if not isinstance(preview, CardConversionPreview) or confirm is not True:
        raise CardConversionError("An explicitly confirmed conversion preview is required.")
    if preview.conflicts:
        raise CardConversionError(
            f"Conflicting save IDs must be resolved before conversion. "
            f"Recovery retained: {preview.recovery_directory}"
        )
    if preview.estimated_bytes > preview.free_bytes:
        raise CardConversionError(
            f"Estimated save allocation exceeds available image capacity. "
            f"Recovery retained: {preview.recovery_directory}"
        )
    stage = Path(preview.recovery_directory)
    card = Path(preview.staged_card)
    dest = Path(preview.destination)
    backend = _backend()
    total = sum(len(item.names) for item in preview.sources)
    done = 0
    expected_names = []
    expected_contents = {}
    expected_card = preview.staged_identity
    try:
        if (backend.path_identity(stage) != preview.recovery_identity
                or card_file_identity(str(card)) != expected_card):
            raise CardConversionError("Staged image changed after preview.")
        for index, source in enumerate(preview.sources):
            if cancel and cancel():
                raise CardConversionError("Conversion cancelled before the next card.")
            if _resolve_card(source.path)[2] != source.identity:
                raise CardConversionError("Source changed after preview.")
            if not source.names:
                continue
            if (backend.path_identity(stage) != preview.recovery_identity
                    or card_file_identity(str(card)) != expected_card):
                raise CardConversionError("Staged image changed between source cards.")
            directory = stage / f"execute-{index}"
            directory.mkdir()
            batch = prepare_batch_copy(source.path, source.names, card, directory)
            if (batch.source_identity != source.identity
                    or batch.source_contents != source.batch.source_contents):
                raise CardConversionError("Source save content changed after preview.")
            if any(item.import_preview.replaces_existing for item in batch.items):
                raise CardConversionError("Unexpected destination conflict.")
            def report(item, completed, _total):
                if progress:
                    progress(item, done + completed, total)
            result = copy_batch(batch, confirm=True, is_cancelled=cancel, progress=report)
            if result.stop_reason or any(item.status != "copied" for item in result.items):
                raise CardConversionError(
                    f"Conversion stopped ({result.stop_reason or 'incomplete'}): {result.error}"
                )
            done += len(source.names)
            expected_names.extend(source.names)
            expected_contents.update(source.batch.source_contents)
            expected_card = card_file_identity(str(card))
        if cancel and cancel():
            raise CardConversionError("Conversion cancelled before publication.")
        for source in preview.sources:
            if _resolve_card(source.path)[2] != source.identity:
                raise CardConversionError("A source changed before publication.")
        inspection = inspect_memory_card(card)
        snapshots = _save_snapshots(card, inspection.saves)
        if (inspection.physical_capacity_bytes != preview.size_mb * 1024 * 1024
                or sorted(save.dir_name for save in inspection.saves) != sorted(expected_names)
                or {name: _contents(value) for name, value in snapshots.items()} != expected_contents
                or card_file_identity(str(card)) != expected_card):
            raise CardConversionError("Final image contents did not match the preview.")
        identity = expected_card
        with backend.open_directory(dest.parent) as parent:
            if (backend.identity(parent) != preview.parent_identity
                    or backend.path_identity(dest.parent) != preview.parent_identity
                    or backend.path_identity(stage) != preview.recovery_identity):
                raise CardConversionError("Destination directory changed before publication.")
            backend.move_noreplace(card, parent, dest.name, identity[:2], identity[-1].hex())
            backend.flush_directory(parent)
        if card_file_identity(str(dest))[-1] != identity[-1]:
            raise CardConversionError("Published image failed verification.")
        return str(dest)
    except Exception as exc:
        raise CardConversionError(
            f"{exc}\nInspect destination {dest} and retained recovery directory {stage} before retrying."
        ) from exc


def prepare_image_to_folder(source_path, destination_path, *, cancel=None, progress=None):
    """Preview save-level reconstruction into an existing formatted folder card.

    The folder-card structure is supplied and formatted by PCSX2. This
    operation never fabricates a superblock or replaces the destination card.
    """
    source, source_kind, source_identity = _resolve_card(source_path)
    if source_kind != "image":
        raise CardConversionError("Image-to-folder conversion requires a PS2 image source.")
    destination, destination_kind, _destination_identity = _resolve_card(destination_path)
    if destination_kind != "folder":
        raise CardConversionError("Choose an existing, formatted PCSX2 folder card.")
    if not callable(progress) and progress is not None:
        raise TypeError("progress must be callable or None.")
    supported, notice = folder_card_write_support(destination)
    if not supported:
        raise CardConversionError(notice)
    source_inspection = inspect_memory_card(source)
    save_names = tuple(save.dir_name for save in source_inspection.saves)
    if not save_names:
        raise CardConversionError("The source image contains no saves to convert.")
    def report(index, count, save_name, message):
        if progress:
            progress((save_name, "Preparing", message), index, count)

    destination_snapshot = preview_folder_card_backup(
        destination,
        progress=lambda done, total, name: report(0, len(save_names), "Destination", name),
        cancel=cancel,
    )
    destination_inspection = inspect_folder_memory_card(destination)
    if preview_folder_card_backup(destination, cancel=cancel) != destination_snapshot:
        raise CardConversionError("Destination folder card changed during inspection.")
    if card_file_identity(source) != source_identity:
        raise CardConversionError("Source image changed while conversion was prepared.")

    stage = None
    try:
        stage = Path(tempfile.mkdtemp(
            prefix=".ps2mm-image-to-folder-", dir=str(Path(destination).parent),
        ))
        exports = stage / "exports"
        exports.mkdir()
        items = []
        for index, name in enumerate(save_names):
            if cancel and cancel():
                raise CardConversionError("Conversion preview cancelled.")
            if card_file_identity(source) != source_identity:
                raise CardConversionError("Source image changed during conversion preview.")
            exported = export_save_directory(
                source, name, str(exports), cancel=cancel,
                progress=lambda done, total, message: report(index, len(save_names), name, message),
            )
            import_preview = preview_folder_save_import(
                exported, destination, cancel=cancel,
                progress=lambda done, total, message: report(index, len(save_names), name, message),
            )
            if card_file_identity(source) != source_identity:
                raise CardConversionError("Source image changed during conversion preview.")
            items.append(ImageToFolderItemPreview(
                name, exported, import_preview.source_identity, import_preview,
            ))
            report(index + 1, len(save_names), name, "Save preview verified.")
        if card_file_identity(source) != source_identity:
            raise CardConversionError("Source image changed after conversion preview.")
        if preview_folder_card_backup(destination, cancel=cancel) != destination_snapshot:
            raise CardConversionError("Destination folder card changed during conversion preview.")
        conflicts = tuple(
            item.save_name for item in items if item.import_preview.conflicts
        )
        return ImageToFolderPreview(
            str(source), source_identity, str(destination), destination_snapshot,
            tuple(item.name for item in destination_inspection.saves), str(stage),
            tuple(items), conflicts,
            sum(
                item.import_preview.estimated_size_bytes
                for item in items if not item.import_preview.conflicts
            ),
            min(item.import_preview.free_bytes for item in items),
            notice,
        )
    except Exception as exc:
        raise CardConversionError(
            f"{exc}\nRecovery directory retained: {stage or '(none created)'}"
        ) from exc


def convert_image_to_folder(
    preview: ImageToFolderPreview, *, confirm, skip_save_names=(),
    cancel=None, progress=None,
):
    """Import selected image saves sequentially with a verified card backup per save."""
    if not isinstance(preview, ImageToFolderPreview) or confirm is not True:
        raise CardConversionError("An explicitly confirmed conversion preview is required.")
    if not callable(progress) and progress is not None:
        raise TypeError("progress must be callable or None.")
    if not callable(cancel) and cancel is not None:
        raise TypeError("cancel must be callable or None.")
    try:
        skipped = tuple(skip_save_names)
    except TypeError as exc:
        raise TypeError("skip_save_names must be an iterable of save IDs.") from exc
    names = tuple(item.save_name for item in preview.items)
    if len(set(skipped)) != len(skipped) or any(name not in names for name in skipped):
        raise CardConversionError("Skip selection contains an unknown or duplicate save ID.")
    unresolved = set(preview.conflicts) - set(skipped)
    if unresolved:
        raise CardConversionError(
            "Resolve destination save conflicts by explicitly skipping them: "
            + ", ".join(sorted(unresolved))
        )
    stage = Path(preview.recovery_directory)
    if card_file_identity(preview.source) != preview.source_identity:
        raise CardConversionError(f"Source changed after preview. Recovery retained: {stage}")
    if preview_folder_card_backup(preview.destination) != preview.destination_snapshot:
        raise CardConversionError(f"Destination changed after preview. Recovery retained: {stage}")

    results = []
    expected_names = set(preview.destination_save_names)
    expected_snapshot = preview.destination_snapshot
    stop_reason = None
    error = None
    outcome = "completed"
    for index, item in enumerate(preview.items):
        if cancel is not None and cancel():
            stop_reason = "cancelled"
            outcome = "cancelled"
            break
        if item.save_name in skipped:
            results.append(ImageToFolderItemResult(item, "skipped", error="Skipped by user."))
            if progress:
                progress(
                    (item.save_name, "Skipped", "Conflict left unchanged."),
                    index + 1, len(preview.items),
                )
            continue
        imported = None
        mutation_started = False
        try:
            if card_file_identity(preview.source) != preview.source_identity:
                raise CardConversionError("Source image changed; remaining imports stopped.")
            if preview_folder_card_backup(preview.destination) != expected_snapshot:
                raise CardConversionError("Destination changed outside this conversion.")
            current = preview_folder_save_import(
                item.exported_path, preview.destination, cancel=cancel,
            )
            if (
                current.source_identity != item.source_identity
                or current.conflicts
                or item.import_preview.conflicts
            ):
                raise CardConversionError(
                    "Save or destination changed after preview; no import was attempted."
                )

            def report(_done, _total, message):
                if progress:
                    progress((item.save_name, "Working", message), index, len(preview.items))

            mutation_started = True
            imported = import_folder_save(
                current, progress=report, cancel=cancel,
            )
            expected_names.add(item.save_name)
            actual_snapshot = preview_folder_card_backup(preview.destination)
            actual_inspection = inspect_folder_memory_card(preview.destination)
            actual_names = {save.name for save in actual_inspection.saves}
            if actual_names != expected_names:
                raise CardConversionError(
                    "Destination save set differs from the verified conversion results."
                )
            # Each importer publishes one new save and protects all existing
            # saves; retain the new identity as the baseline for the next item.
            expected_snapshot = actual_snapshot
            if progress:
                progress(
                    (item.save_name, "Imported", f"Verified backup: {imported.verified_backup}"),
                    index + 1, len(preview.items),
                )
        except Exception as exc:
            results.append(ImageToFolderItemResult(
                item, "uncertain" if mutation_started else "failed",
                imported.verified_backup if imported else None,
                imported.recovery_directory if imported else None,
                str(exc),
            ))
            stop_reason = "write_or_verification_failure" if mutation_started else "preflight_failure"
            outcome = (
                "uncertain" if mutation_started
                else "partial" if any(result.status == "imported" for result in results)
                else "failed"
            )
            error = str(exc)
            if progress:
                progress((item.save_name, "Stopped", str(exc)), index + 1, len(preview.items))
            break
        results.append(ImageToFolderItemResult(
            item, "imported", imported.verified_backup, imported.recovery_directory,
        ))
    if outcome == "completed" and any(item.status == "skipped" for item in results):
        outcome = "partial"
    return ImageToFolderResult(tuple(results), outcome, str(stage), stop_reason, error)
