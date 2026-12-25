"""Read-only XPS/SPS save-package support using the validated PSU workflow.

The XPS and SPS containers share the SharkPort header. This adapter accepts
their uncompressed, flat-save body and stages a canonical PSU package so the
existing extraction, preview, backup, conflict, and card-import checks remain
the single implementation of those operations.

Format references:
* https://github.com/root670/PS2SaveUtility (MIT; read-only XPS/SPS support)
* https://github.com/bucanero/apollo-ps2/blob/main/source/import_ps2.c
  and include/ps2mc.h (GPL-3.0; independent PS2 importer / structure reference)
No source code from either project is incorporated. XPS/SPS export is not
implemented.
"""

import hashlib
import os
import stat
import struct
import tempfile
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path


_XPS_MAGIC = b"SharkPortSave\x00\x00\x00"
_XPS_PREFIX_SIZE = 0x15
_XPS_ENTRY_MIN_SIZE = 242
_XPS_ENTRY_MAX_SIZE = 4096
_XPS_MAX_PACKAGE_SIZE = 80 * 1024 * 1024
_XPS_MAX_FILE_BYTES = 64 * 1024 * 1024
_XPS_METADATA_WARNING = (
    "XPS/SPS attributes and original descriptive titles/comments are not preserved; "
    "PS2 attributes default to zero."
)


@dataclass(frozen=True)
class XpsPackageInspection:
    directory_id: str
    file_count: int
    total_size_bytes: int
    metadata_warnings: tuple[str, ...]
    source_identity: tuple


@dataclass(frozen=True)
class XpsImportPreview:
    directory_id: str
    file_count: int
    total_size_bytes: int
    estimated_size_bytes: int
    free_bytes: int
    replaces_existing: bool
    metadata_warnings: tuple[str, ...]
    source_identity: tuple


def _source_snapshot(source_path):
    from .memory_card import MemoryCardError, _is_reparse_point, _path_identity

    path = Path(source_path).expanduser()
    try:
        info = path.lstat()
        if not stat.S_ISREG(info.st_mode) or _is_reparse_point(info):
            raise MemoryCardError("XPS/SPS source must be a regular, non-linked file.")
        if info.st_size > _XPS_MAX_PACKAGE_SIZE:
            raise MemoryCardError("XPS/SPS package exceeds the safe size limit.")
        flags = os.O_RDONLY | getattr(os, "O_BINARY", 0) | getattr(os, "O_NOFOLLOW", 0)
        stream = os.fdopen(os.open(path, flags), "rb")
        if _path_identity(os.fstat(stream.fileno())) != _path_identity(info):
            stream.close()
            raise MemoryCardError("XPS/SPS source changed while opening.")
        with stream:
            raw = stream.read(_XPS_MAX_PACKAGE_SIZE + 1)
            if len(raw) != info.st_size or len(raw) > _XPS_MAX_PACKAGE_SIZE:
                raise MemoryCardError("XPS/SPS source changed or exceeds the safe size limit.")
            if (
                _path_identity(os.fstat(stream.fileno())) != _path_identity(info)
                or _path_identity(path.lstat()) != _path_identity(info)
            ):
                raise MemoryCardError("XPS/SPS source changed while reading.")
        return path, info, raw, _path_identity(info) + (hashlib.sha256(raw).hexdigest(),)
    except MemoryCardError:
        raise
    except (OSError, TypeError, ValueError) as exc:
        raise MemoryCardError(f"Could not read XPS/SPS package: {exc}") from exc


def get_xps_source_identity(source_path):
    """Return a stat-and-SHA256 identity for the complete XPS/SPS file."""
    return _source_snapshot(source_path)[3]


def _read_c_string(data, offset, width):
    raw = data[offset:offset + width]
    if len(raw) != width:
        raise ValueError("truncated fixed-width XPS/SPS name")
    return raw.split(b"\0", 1)[0].decode("latin-1")


def _parse_xps(source_path, expected_source_identity=None):
    from mymc_py.ps2mc_dir import mode_is_dir, mode_is_file

    from .memory_card import (
        MemoryCardError, _EXTRACTED_SAVE_ENTRY_LIMIT, _EXTRACTED_SAVE_METADATA,
        _manifest_component,
    )
    from .memory_card_backend import _entry_time

    try:
        _, _, data, identity = _source_snapshot(source_path)
        if expected_source_identity is not None and identity != expected_source_identity:
            raise MemoryCardError("XPS/SPS source changed after the import preview.")
        if (
            len(data) < _XPS_PREFIX_SIZE
            or struct.unpack_from("<I", data, 0)[0] != 13
            or data[4:20] != _XPS_MAGIC
        ):
            raise ValueError("XPS/SPS header is invalid.")

        cursor = _XPS_PREFIX_SIZE
        for _ in range(3):
            if cursor + 4 > len(data):
                raise ValueError("XPS/SPS variable header is truncated.")
            string_size = struct.unpack_from("<I", data, cursor)[0]
            cursor += 4
            if string_size > len(data) - cursor:
                raise ValueError("XPS/SPS variable header exceeds the package.")
            cursor += string_size

        if cursor + 4 > len(data):
            raise ValueError("XPS/SPS body length is missing.")
        body_size = struct.unpack_from("<I", data, cursor)[0]
        cursor += 4
        body_start = cursor
        body_end = body_start + body_size
        if body_size < _XPS_ENTRY_MIN_SIZE or body_end > len(data):
            raise ValueError("XPS/SPS body is truncated or invalid.")
        trailer_size = len(data) - body_end
        if trailer_size not in (0, 4):
            raise ValueError("XPS/SPS package has unsupported trailing data.")
        if trailer_size == 4:
            stored_checksum = struct.unpack_from("<I", data, body_end)[0]
            checksum = 0
            for byte in data[body_start:body_end]:
                checksum = (checksum + (byte << (checksum % 24))) & 0xFFFFFFFF
            if stored_checksum not in (0, checksum):
                raise ValueError("XPS/SPS body checksum does not match.")

        def entry_header(offset):
            if offset + 2 > body_end:
                raise ValueError("XPS/SPS entry header is truncated.")
            header_size = struct.unpack_from("<H", data, offset)[0]
            if (
                header_size < _XPS_ENTRY_MIN_SIZE
                or header_size > _XPS_ENTRY_MAX_SIZE
                or header_size > body_end - offset
            ):
                raise ValueError("XPS/SPS entry header size is unsupported.")
            name = _read_c_string(data, offset + 2, 64)
            length = struct.unpack_from("<I", data, offset + 66)[0]
            mode = struct.unpack_from("<I", data, offset + 78)[0] & 0xFFFF
            created_raw = data[offset + 82:offset + 90]
            modified_raw = data[offset + 90:offset + 98]
            if len(modified_raw) != 8:
                raise ValueError("XPS/SPS entry timestamp is truncated.")
            created_fields = struct.unpack("<BBBBBBH", created_raw)[1:]
            modified_fields = struct.unpack("<BBBBBBH", modified_raw)[1:]
            created = _entry_time(created_fields)
            modified = _entry_time(modified_fields)
            if modified is None:
                raise ValueError("XPS/SPS entry has an invalid modification timestamp.")
            return header_size, name, length, mode, created, modified

        root_header_size, directory_name, entry_count, root_mode, root_created, root_modified = (
            entry_header(body_start)
        )
        directory_name = _manifest_component(directory_name)
        if not mode_is_dir(root_mode) or not 2 <= entry_count <= _EXTRACTED_SAVE_ENTRY_LIMIT + 2:
            raise ValueError("XPS/SPS save directory header is invalid.")
        cursor = body_start + root_header_size
        manifest_files = []
        payloads = []
        seen = {_EXTRACTED_SAVE_METADATA.casefold()}
        total_size = 0
        for _ in range(entry_count - 2):
            header_size, filename, size, mode, created, modified = entry_header(cursor)
            filename = _manifest_component(filename)
            key = filename.casefold()
            if key in seen or not mode_is_file(mode):
                raise ValueError("XPS/SPS contains a duplicate name or unsupported entry.")
            seen.add(key)
            cursor += header_size
            if size > body_end - cursor:
                raise ValueError("XPS/SPS file data is truncated.")
            total_size += size
            if total_size > _XPS_MAX_FILE_BYTES:
                raise ValueError("XPS/SPS exceeds the maximum supported card capacity.")
            payloads.append((cursor, size))
            payload_hash = hashlib.sha256(data[cursor:cursor + size]).hexdigest()
            manifest_files.append({
                "path": filename,
                "size_bytes": size,
                "mode": mode,
                "attributes": 0,
                "created_at": created.isoformat() if created else None,
                "modified_at": modified.isoformat(),
                "sha256": payload_hash,
            })
            cursor += size
        if cursor != body_end:
            raise ValueError("XPS/SPS body contains unrecognized trailing data.")

        manifest = {
            "format": "ps2mm-extracted-save",
            "version": 1,
            "save_directory": directory_name,
            "mode": root_mode,
            "attributes": 0,
            "created_at": root_created.isoformat() if root_created else None,
            "modified_at": root_modified.isoformat(),
            "directories": [],
            "files": manifest_files,
        }
        return identity, manifest, data, payloads, total_size
    except MemoryCardError:
        raise
    except (OSError, ValueError, OverflowError, struct.error) as exc:
        raise MemoryCardError(f"Could not read XPS/SPS package: {exc}") from exc


def inspect_xps_save(source_path):
    identity, manifest, _, _, total_size = _parse_xps(source_path)
    return XpsPackageInspection(
        manifest["save_directory"],
        len(manifest["files"]),
        total_size,
        _xps_warnings(manifest),
        identity,
    )


def _xps_warnings(manifest):
    warnings = [_XPS_METADATA_WARNING]
    missing = sum(
        entry["created_at"] is None
        for entry in (manifest, *manifest["files"])
    )
    if missing:
        warnings.append(f"Creation timestamps are unavailable for {missing} item(s).")
    return tuple(warnings)


def _write_staged_psu(path, manifest, data, payloads):
    from mymc_py.ps2mc_dir import pack_dirent

    def timestamp(value):
        if value is None:
            return (0, 0, 0, 0, 0, 0)
        from .memory_card import _ps2_timestamp
        return tuple(_ps2_timestamp(datetime.fromisoformat(value)))

    def entry(name, size, mode, created, modified):
        return pack_dirent((
            mode, 0, size, timestamp(created), 0, 0, timestamp(modified), 0,
            name.encode("latin-1"),
        ))

    root_time = manifest["created_at"] or manifest["modified_at"]
    with Path(path).open("xb") as output:
        output.write(entry(
            manifest["save_directory"], len(manifest["files"]) + 2,
            manifest["mode"], manifest["created_at"], manifest["modified_at"],
        ))
        for name in (".", ".."):
            output.write(entry(name, 0, 0x8427, root_time, root_time))
        for item, (offset, size) in zip(manifest["files"], payloads):
            output.write(entry(
                item["path"], size, item["mode"],
                item["created_at"], item["modified_at"],
            ))
            output.write(memoryview(data)[offset:offset + size])
            output.write(b"\0" * ((-size) % 1024))
        output.flush()
        os.fsync(output.fileno())


def extract_xps_save(source_path, dest_dir, *, expected_source_identity=None):
    from .memory_card import MemoryCardError
    from .memory_card_psu import (
        _prepare_destination, extract_psu_save, get_psu_source_identity,
    )

    try:
        destination = _prepare_destination(dest_dir)
        _, manifest, data, payloads, _ = _parse_xps(
            source_path, expected_source_identity,
        )
        with tempfile.TemporaryDirectory(prefix=".ps2mm-xps-", dir=destination) as work:
            staged = Path(work) / "converted.psu"
            _write_staged_psu(staged, manifest, data, payloads)
            return extract_psu_save(
                str(staged), str(destination),
                expected_source_identity=get_psu_source_identity(staged),
            )
    except MemoryCardError:
        raise
    except OSError as exc:
        raise MemoryCardError(f"XPS/SPS extraction failed: {exc}") from exc


def preview_xps_import(source_path, memcard_path):
    from .memory_card import MemoryCardError
    from .memory_card_psu import preview_psu_import

    try:
        identity, manifest, data, payloads, _ = _parse_xps(source_path)
        with tempfile.TemporaryDirectory(
            prefix=".ps2mm-xps-", dir=Path(memcard_path).absolute().parent,
        ) as work:
            staged = Path(work) / "converted.psu"
            _write_staged_psu(staged, manifest, data, payloads)
            preview = preview_psu_import(str(staged), memcard_path)
        return XpsImportPreview(
            preview.directory_id, preview.file_count, preview.total_size_bytes,
            preview.estimated_size_bytes, preview.free_bytes,
            preview.replaces_existing, preview.metadata_warnings + _xps_warnings(manifest),
            identity,
        )
    except MemoryCardError:
        raise
    except OSError as exc:
        raise MemoryCardError(f"Could not stage XPS/SPS package: {exc}") from exc


def import_xps_save(
    source_path, memcard_path, *, replace_existing=False,
    expected_destination_identity=None, expected_source_identity=None,
):
    from .memory_card import MemoryCardError
    from .memory_card_psu import (
        get_psu_source_identity, import_psu_save,
    )

    try:
        _, manifest, data, payloads, _ = _parse_xps(
            source_path, expected_source_identity,
        )
        with tempfile.TemporaryDirectory(
            prefix=".ps2mm-xps-", dir=Path(memcard_path).absolute().parent,
        ) as work:
            staged = Path(work) / "converted.psu"
            _write_staged_psu(staged, manifest, data, payloads)
            return import_psu_save(
                str(staged), memcard_path,
                replace_existing=replace_existing,
                expected_destination_identity=expected_destination_identity,
                expected_source_identity=get_psu_source_identity(staged),
            )
    except MemoryCardError:
        raise
    except OSError as exc:
        raise MemoryCardError(f"XPS/SPS import failed: {exc}") from exc


def export_extracted_save_to_xps(
    source_directory, dest_dir, *, extension="xps", expected_source_identity=None,
):
    """Encode a flat extracted save as a non-overwriting XPS or SPS package.

    The XPS container can represent file modes and timestamps, but not the
    application's full PS2 attribute fields or original SharkPort comments.
    """
    from mymc_py.ps2mc_dir import mode_is_dir, mode_is_file

    from .memory_card import (
        MemoryCardError, _EXTRACTED_SAVE_METADATA, _manifest_component,
        _path_identity, _ps2_timestamp, _read_extracted_save,
    )
    from .memory_card_psu import _prepare_destination

    if extension not in ("xps", "sps"):
        raise MemoryCardError("XPS export extension must be 'xps' or 'sps'.")
    try:
        destination = _prepare_destination(dest_dir)
        plan = _read_extracted_save(source_directory)
        if expected_source_identity is not None and plan != expected_source_identity:
            raise MemoryCardError("Extracted save changed after conversion preview.")
        if plan.directories:
            raise MemoryCardError("XPS/SPS export does not support nested directories.")
        if not mode_is_dir(plan.mode) or any(not mode_is_file(item.mode) for item in plan.files):
            raise MemoryCardError("Save has unsupported filesystem entry types.")

        def fixed_name(value, width, description):
            try:
                encoded = value.encode("latin-1")
            except UnicodeEncodeError as exc:
                raise MemoryCardError(
                    f"{description} cannot be represented in XPS/SPS."
                ) from exc
            if not encoded or b"\0" in encoded or len(encoded) > width:
                raise MemoryCardError(f"{description} does not fit the XPS/SPS field.")
            return encoded.ljust(width, b"\0")

        def timestamp(value):
            fields = _ps2_timestamp(value) if value is not None else [0] * 6
            return struct.pack("<BBBBBBH", 0, *fields)

        def entry_header(name, size, mode, created, modified, *, title=b"", title_sjis=b""):
            header_size = 250
            record = bytearray(header_size)
            struct.pack_into("<H", record, 0, header_size)
            record[2:66] = fixed_name(name, 64, "Save entry name")
            struct.pack_into("<IIII", record, 66, size, 0, 0, mode)
            record[82:90] = timestamp(created)
            record[90:98] = timestamp(modified)
            record[98:106] = bytes(8)
            record[106:114] = timestamp(modified)
            if title:
                record[114:178] = title[:64].ljust(64, b"\0")
            if title_sjis:
                record[178:242] = title_sjis[:64].ljust(64, b"\0")
            return record

        output = destination / f"{_manifest_component(plan.directory_id)}.{extension}"
        with tempfile.TemporaryDirectory(prefix=".ps2mm-xps-", dir=destination) as work:
            staged = Path(work) / "package"
            body_length = 250 + sum(250 + item.size_bytes for item in plan.files)
            with staged.open("xb") as stream:
                stream.write(struct.pack("<I", 13))
                stream.write(b"SharkPortSave" + bytes(4))
                title = plan.directory_id.encode("latin-1")
                stream.write(struct.pack("<I", len(title)) + title)
                stream.write(struct.pack("<I", 0))
                stream.write(struct.pack("<I", 0))
                stream.write(struct.pack("<I", body_length))
                stream.write(entry_header(
                    plan.directory_id, len(plan.files) + 2, plan.mode,
                    plan.created_at, plan.modified_at,
                    title=title,
                ))
                for item in plan.files:
                    stream.write(entry_header(
                        item.relative_path, item.size_bytes, item.mode,
                        item.created_at, item.modified_at,
                    ))
                    flags = (
                        os.O_RDONLY | getattr(os, "O_BINARY", 0)
                        | getattr(os, "O_NOFOLLOW", 0)
                    )
                    descriptor = os.open(item.source_path, flags)
                    digest = hashlib.sha256()
                    count = 0
                    with os.fdopen(descriptor, "rb") as source:
                        if _path_identity(os.fstat(source.fileno())) != item.identity:
                            raise MemoryCardError("Save changed during XPS/SPS export.")
                        while True:
                            chunk = source.read(64 * 1024)
                            if not chunk:
                                break
                            count += len(chunk)
                            if count > item.size_bytes:
                                raise MemoryCardError("Save changed during XPS/SPS export.")
                            digest.update(chunk)
                            stream.write(chunk)
                        if (
                            count != item.size_bytes
                            or _path_identity(os.fstat(source.fileno())) != item.identity
                            or digest.hexdigest() != item.sha256
                        ):
                            raise MemoryCardError("Save changed during XPS/SPS export.")
                stream.flush()
                os.fsync(stream.fileno())
            if (
                _path_identity(plan.root.lstat()) != plan.root_identity
                or _path_identity(
                    (plan.root / _EXTRACTED_SAVE_METADATA).lstat()
                ) != plan.metadata_identity
                or any(
                    _path_identity(Path(item.source_path).lstat()) != item.identity
                    for item in plan.files
                )
            ):
                raise MemoryCardError("Save changed during XPS/SPS export.")
            os.link(staged, output)
        return str(output)
    except MemoryCardError:
        raise
    except (OSError, ValueError, OverflowError, struct.error) as exc:
        raise MemoryCardError(f"XPS/SPS export failed: {exc}") from exc


def export_xps_save(memcard_path, save_name, dest_dir, *, extension="xps"):
    from .memory_card import MemoryCardError, export_save_directory

    try:
        destination = Path(dest_dir).expanduser()
        destination.mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryDirectory(prefix=".ps2mm-xps-", dir=destination) as work:
            extracted = export_save_directory(memcard_path, save_name, work)
            return export_extracted_save_to_xps(
                extracted, dest_dir, extension=extension,
            )
    except MemoryCardError:
        raise
    except OSError as exc:
        raise MemoryCardError(f"XPS/SPS export failed: {exc}") from exc
