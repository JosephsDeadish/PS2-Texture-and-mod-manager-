"""Preview and run non-overwriting batches of save-package conversions.

The destination must already exist. Preview is read-only and records individual
source identities and conflicts; execution never retries or replaces an output.
Cancellation is cooperative between items, not during a conversion.
"""

import os
import stat
from collections import Counter
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Callable

from .memory_card import MemoryCardError, _is_reparse_point, _manifest_component
from .memory_card_packages import convert_save_package, inspect_save_package


_FORMATS = frozenset(("directory", "psu", "xps", "sps", "cbs"))
_LOSSY = {
    "xps": "XPS export cannot preserve all PS2 attributes or original comments.",
    "sps": "SPS export cannot preserve all PS2 attributes or original comments.",
    "cbs": "CBS export may discard attributes and fractional timestamps; title and reserved fields are not preserved.",
}


@dataclass(frozen=True)
class BatchItemPreview:
    source_path: str
    source_format: str | None = None
    directory_id: str | None = None
    source_identity: object = None
    output_path: str | None = None
    metadata_warnings: tuple[str, ...] = ()
    requires_metadata_loss_opt_in: bool = False
    conflicts: tuple[str, ...] = ()
    error: str | None = None


@dataclass(frozen=True)
class BatchConversionPreview:
    destination_directory: str
    destination_identity: tuple[int, int]
    destination_format: str
    items: tuple[BatchItemPreview, ...]
    requires_metadata_loss_opt_in: bool


@dataclass(frozen=True)
class BatchItemResult:
    item: BatchItemPreview
    status: str  # succeeded, failed, skipped, or cancelled
    output_path: str | None = None
    error: str | None = None


@dataclass(frozen=True)
class BatchConversionResult:
    items: tuple[BatchItemResult, ...]
    cancelled: bool = False
    error: str | None = None


def _destination(path):
    try:
        path = Path(path).expanduser().absolute()
        info = path.lstat()
        if not stat.S_ISDIR(info.st_mode) or _is_reparse_point(info):
            raise MemoryCardError("Destination must be an existing non-linked directory.")
        path = path.resolve(strict=True)
        current = path.lstat()
        if (info.st_dev, info.st_ino) != (current.st_dev, current.st_ino):
            raise MemoryCardError("Destination changed while opening.")
        return path, (info.st_dev, info.st_ino)
    except MemoryCardError:
        raise
    except (OSError, ValueError) as exc:
        raise MemoryCardError(f"Cannot access batch destination: {exc}") from exc


def _names(destination):
    try:
        with os.scandir(destination) as entries:
            return {entry.name.casefold() for entry in entries}
    except OSError as exc:
        raise MemoryCardError(f"Cannot inspect batch destination: {exc}") from exc


def preview_batch_conversion(source_paths, destination_format, destination_directory):
    """Inspect explicit sources by content, reporting invalid items and conflicts.

    The returned frozen preview is the input to :func:`convert_batch`. Existing
    names and multiple outputs in the batch conflict case-insensitively.
    """
    if not isinstance(destination_format, str) or destination_format.casefold() not in _FORMATS:
        raise MemoryCardError("Unsupported batch conversion destination format.")
    destination_format = destination_format.casefold()
    if isinstance(source_paths, (str, bytes, os.PathLike)):
        raise TypeError("source_paths must be an iterable of paths, not a single path.")
    destination, identity = _destination(destination_directory)
    existing = _names(destination)
    items = []
    for source in source_paths:
        try:
            path = str(Path(source).expanduser().absolute())
        except (TypeError, ValueError, OSError) as exc:
            items.append(BatchItemPreview(source_path=str(source), error=str(exc)))
            continue
        try:
            source_format, inspection = inspect_save_package(path)
            name = _manifest_component(inspection.directory_id)
            if source_format == "directory" and destination_format == "directory":
                raise MemoryCardError("Source is already an extracted save directory.")
            if destination_format != "directory":
                name += "." + destination_format
            warnings = tuple(inspection.metadata_warnings)
            requires_opt_in = bool(warnings) or destination_format in _LOSSY
            if destination_format in _LOSSY:
                warnings += (_LOSSY[destination_format],)
            items.append(BatchItemPreview(
                source_path=path, source_format=source_format,
                directory_id=inspection.directory_id,
                source_identity=inspection.source_identity,
                output_path=str(destination / name), metadata_warnings=warnings,
                requires_metadata_loss_opt_in=requires_opt_in,
            ))
        except Exception as exc:
            items.append(BatchItemPreview(source_path=path, error=str(exc)))
    counts = Counter(Path(item.output_path).name.casefold() for item in items if item.output_path)
    for index, item in enumerate(items):
        if item.output_path:
            key = Path(item.output_path).name.casefold()
            conflicts = ()
            if key in existing:
                conflicts += ("Output already exists.",)
            if counts[key] > 1:
                conflicts += ("Another batch item has the same output name.",)
            items[index] = replace(item, conflicts=conflicts)
    if _destination(destination)[1] != identity:
        raise MemoryCardError("Destination changed during batch preview.")
    return BatchConversionPreview(
        str(destination), identity, destination_format, tuple(items),
        any(item.requires_metadata_loss_opt_in for item in items),
    )


def convert_batch(
    preview: BatchConversionPreview, *, allow_metadata_loss=False,
    progress: Callable[[BatchItemResult, int, int], None] | None = None,
    is_cancelled: Callable[[], bool] | None = None,
):
    """Execute a preview, returning one result per item, including partial work.

    ``progress(result, completed, total)`` runs after each attempted or skipped
    item. Callback errors stop the batch and are returned in ``result.error``.
    Other item errors do not stop subsequent items. An opt-in is required for
    CBS, XPS and SPS, and for sources whose inspection reports metadata loss
    or unavailable metadata. This is deliberately conservative.
    """
    if not isinstance(preview, BatchConversionPreview):
        raise TypeError("preview must be a BatchConversionPreview.")
    results = []
    cancelled = False
    batch_error = None
    for item in preview.items:
        try:
            if is_cancelled is not None and is_cancelled():
                cancelled = True
                break
        except Exception as exc:
            batch_error = f"Cancellation callback failed: {exc}"
            break
        if item.error:
            result = BatchItemResult(item, "failed", error=item.error)
        elif item.conflicts:
            result = BatchItemResult(item, "skipped", error=" ".join(item.conflicts))
        elif item.requires_metadata_loss_opt_in and allow_metadata_loss is not True:
            result = BatchItemResult(item, "skipped", error="Metadata loss requires explicit opt-in.")
        else:
            try:
                destination, identity = _destination(preview.destination_directory)
                if identity != preview.destination_identity:
                    raise MemoryCardError("Destination changed after batch preview.")
                if Path(item.output_path).name.casefold() in _names(destination):
                    raise MemoryCardError("Output already exists.")
                output = convert_save_package(
                    item.source_path, preview.destination_format, str(destination),
                    expected_source_identity=item.source_identity,
                    allow_metadata_loss=allow_metadata_loss is True,
                )
                result = BatchItemResult(item, "succeeded", output_path=str(output))
            except Exception as exc:
                result = BatchItemResult(item, "failed", error=str(exc))
        results.append(result)
        if progress is not None:
            try:
                progress(result, len(results), len(preview.items))
            except Exception as exc:
                batch_error = f"Progress callback failed: {exc}"
                break
    for item in preview.items[len(results):]:
        results.append(BatchItemResult(
            item, "cancelled" if cancelled else "skipped",
            error="Cancelled before conversion." if cancelled else "Not attempted after batch error.",
        ))
    return BatchConversionResult(tuple(results), cancelled, batch_error)
