"""Content-based dispatch and shared conversions for supported PS2 save packages."""

import os
import stat
import tempfile
from pathlib import Path

from . import memory_card_max_cbs, memory_card_psu, memory_card_xps


_PACKAGE_ADAPTERS = {
    "max": (
        memory_card_max_cbs.inspect_max_save,
        memory_card_max_cbs.extract_max_save,
        memory_card_max_cbs.preview_max_import,
        memory_card_max_cbs.import_max_save,
    ),
    "cbs": (
        memory_card_max_cbs.inspect_cbs_save,
        memory_card_max_cbs.extract_cbs_save,
        memory_card_max_cbs.preview_cbs_import,
        memory_card_max_cbs.import_cbs_save,
    ),
    "psu": (
        memory_card_psu.inspect_psu_save,
        memory_card_psu.extract_psu_save,
        memory_card_psu.preview_psu_import,
        memory_card_psu.import_psu_save,
    ),
    "xps": (
        memory_card_xps.inspect_xps_save,
        memory_card_xps.extract_xps_save,
        memory_card_xps.preview_xps_import,
        memory_card_xps.import_xps_save,
    ),
}


def detect_save_package(source_path):
    """Detect supported formats from content, or validate an extracted folder."""
    from .memory_card import MemoryCardError, _is_reparse_point

    path = Path(source_path).expanduser()
    try:
        info = path.lstat()
        if stat.S_ISDIR(info.st_mode):
            from .memory_card import _read_extracted_save
            _read_extracted_save(path)
            return "directory"
        if not stat.S_ISREG(info.st_mode) or _is_reparse_point(info):
            raise MemoryCardError("Save package must be a regular, non-linked file.")
        if info.st_size > 80 * 1024 * 1024:
            raise MemoryCardError("Save package exceeds the safe size limit.")
        flags = os.O_RDONLY | getattr(os, "O_BINARY", 0) | getattr(os, "O_NOFOLLOW", 0)
        with os.fdopen(os.open(path, flags), "rb") as stream:
            opened = os.fstat(stream.fileno())
            if (opened.st_dev, opened.st_ino) != (info.st_dev, info.st_ino):
                raise MemoryCardError("Save package changed while opening.")
            prefix = stream.read(20)
            after = os.fstat(stream.fileno())
            current = path.lstat()
            if (
                (after.st_dev, after.st_ino, after.st_size, after.st_mtime_ns)
                != (info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns)
                or (current.st_dev, current.st_ino) != (info.st_dev, info.st_ino)
            ):
                raise MemoryCardError("Save package changed while detecting its format.")
    except MemoryCardError:
        raise
    except (OSError, ValueError) as exc:
        raise MemoryCardError(f"Could not detect save package: {exc}") from exc

    if prefix.startswith(b"Ps2PowerSave"):
        return "max"
    if prefix.startswith(b"CFU\0"):
        return "cbs"
    if prefix[4:17] == b"SharkPortSave":
        return "xps"
    return "psu"


def inspect_save_package(source_path):
    """Detect and inspect a supported package without trusting its extension."""
    package_format = detect_save_package(source_path)
    if package_format == "directory":
        from .memory_card import _read_extracted_save
        plan = _read_extracted_save(source_path)
        warnings = ()
        if any(value is None for value in (plan.attributes, plan.mode, plan.created_at, plan.modified_at)):
            warnings = ("Some extracted-save metadata is unavailable.",)
        return package_format, memory_card_max_cbs.PackageInspection(
            plan.directory_id, len(plan.files), plan.total_size_bytes, warnings, plan,
        )
    inspection = _PACKAGE_ADAPTERS[package_format][0](source_path)
    return package_format, inspection


def extract_save_package(source_path, dest_dir, *, expected_source_identity=None):
    """Extract a supported package through its format-specific validator."""
    package_format = detect_save_package(source_path)
    if package_format == "directory":
        from .memory_card import MemoryCardError, _read_extracted_save
        plan = _read_extracted_save(source_path)
        if expected_source_identity is not None and plan != expected_source_identity:
            raise MemoryCardError("Extracted save changed after inspection.")
        return str(plan.root)
    extractor = _PACKAGE_ADAPTERS[package_format][1]
    return extractor(
        source_path, dest_dir, expected_source_identity=expected_source_identity,
    )


def preview_save_package_import(source_path, memcard_path):
    """Preview capacity and conflicts using the validated package adapter."""
    package_format = detect_save_package(source_path)
    if package_format == "directory":
        from .memory_card import preview_extracted_save_import
        return preview_extracted_save_import(source_path, memcard_path)
    return _PACKAGE_ADAPTERS[package_format][2](source_path, memcard_path)


def import_save_package(
    source_path, memcard_path, *, replace_existing=False,
    expected_destination_identity=None, expected_source_identity=None,
):
    """Import a supported package via its existing staged card writer."""
    package_format = detect_save_package(source_path)
    if package_format == "directory":
        from .memory_card import MemoryCardError, import_extracted_save_directory
        if expected_source_identity is not None:
            plan = inspect_save_package(source_path)[1].source_identity
            if plan != expected_source_identity:
                raise MemoryCardError("Extracted save changed after import preview.")
        return import_extracted_save_directory(
            source_path, memcard_path,
            replace_existing=replace_existing,
            expected_destination_identity=expected_destination_identity,
            expected_source_identity=expected_source_identity,
        )
    importer = _PACKAGE_ADAPTERS[package_format][3]
    return importer(
        source_path, memcard_path,
        replace_existing=replace_existing,
        expected_destination_identity=expected_destination_identity,
        expected_source_identity=expected_source_identity,
    )


def convert_save_package(
    source_path, destination_format, dest_dir, *, extension=None,
    expected_source_identity=None, allow_metadata_loss=False,
):
    """Convert between supported package formats through an extracted save.

    No source file or existing output is replaced. MAX encoding is unavailable;
    CBS export requires explicit opt-in when metadata would be lost.
    """
    from .memory_card import MemoryCardError

    package_format, inspection = inspect_save_package(source_path)
    if expected_source_identity is not None and inspection.source_identity != expected_source_identity:
        raise MemoryCardError("Save package changed after conversion preview.")
    destination_format = str(destination_format).casefold()
    if destination_format not in ("directory", "psu", "xps", "sps", "cbs"):
        raise MemoryCardError(
            "Supported conversion outputs are extracted directory, PSU, XPS, SPS, and CBS."
        )
    if destination_format == "directory":
        if package_format == "directory":
            raise MemoryCardError("Source is already an extracted save directory.")
        return extract_save_package(
            source_path, dest_dir,
            expected_source_identity=inspection.source_identity,
        )
    if package_format == "directory":
        extracted = str(Path(source_path).expanduser())
        return _export_converted_save(
            extracted, destination_format, dest_dir, extension, allow_metadata_loss,
            expected_source_identity=inspection.source_identity,
        )
    else:
        work = tempfile.TemporaryDirectory(prefix=".ps2mm-convert-")
        try:
            extracted = extract_save_package(
                source_path, work.name,
                expected_source_identity=inspection.source_identity,
            )
            return _export_converted_save(
                extracted, destination_format, dest_dir, extension, allow_metadata_loss,
            )
        finally:
            work.cleanup()


def _export_converted_save(
    extracted, destination_format, dest_dir, extension, allow_metadata_loss,
    *, expected_source_identity=None,
):
    from .memory_card import MemoryCardError

    if destination_format == "cbs":
        return memory_card_max_cbs.export_extracted_save_to_cbs(
            extracted, dest_dir, allow_metadata_loss=allow_metadata_loss,
            expected_source_identity=expected_source_identity,
        )
    if destination_format == "psu":
        return memory_card_psu.export_extracted_save_to_psu(
            extracted, dest_dir, expected_source_identity=expected_source_identity,
        )
    if destination_format in ("xps", "sps"):
        return memory_card_xps.export_extracted_save_to_xps(
            extracted, dest_dir, extension=extension or destination_format,
            expected_source_identity=expected_source_identity,
        )
    raise MemoryCardError("Unsupported save conversion destination.")
