"""Staged, non-destructive creation of a PS2 image from one or more cards."""

import os
import sys
import tempfile
from collections import Counter
from dataclasses import dataclass
from pathlib import Path

from .folder_card_fs_transaction import (
    FolderCardTransactionError, _LinuxBackend, _WindowsBackend, _validate_name,
)
from .memory_card import card_file_identity, create_formatted_memcard
from .memory_card_backend import inspect_memory_card
from .memory_card_batch_copy import _contents, copy_batch, prepare_batch_copy
from .memory_card_copy import _resolve_card
from .memory_card_folder import inspect_folder_memory_card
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
