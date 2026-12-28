"""MAX Drive and CodeBreaker save-package adapters.

MAX export is unsupported. CBS export loses attributes and any fractional
seconds only with explicit opt-in; its title and reserved fields are written
as zero. MAX timestamps and modes do not exist in the format and are not
preserved. MAX decoded bodies are limited to 8 MiB to bound pure-Python
arithmetic-decoding work, not because of a format restriction; CBS decoded
bodies are limited to 64 MiB. The CBS reader and writer use
the public-domain format constants published by Ross Ridge in
https://github.com/ps2dev/mymc/blob/master/ps2save.py (the file explicitly
declares itself public domain). The header and record layout is also described
at https://github.com/MARKMENTAL/JAPS2ME/blob/main/docs/FORMATS.md (GPL-3.0);
no JAPS2ME code or arrays are incorporated. No third-party fixtures are used.
MAX layout: https://github.com/PCSX2/myMCpp/blob/master/docs/powersaveinfo.md
(GPL-3.0; format description only). LZARI parameters:
https://dsll32.github.io/nviewer/wiki/compression/lzari.html.
"""

import hashlib
import os
import stat
import struct
import tempfile
import zlib
from dataclasses import dataclass
from pathlib import Path


_LIMIT = 64 * 1024 * 1024
_PACKAGE_LIMIT = 80 * 1024 * 1024
_FILE_LIMIT = 4096
_MAX_DECODE_LIMIT = 8 * 1024 * 1024
_CBS_STATE = bytes.fromhex(
    "5f1f856f31aa3b1821b9ce1c074c9cb481b8ef9859aef926e380a3292d735162"
    "7c6446f4341af6e1ba3a0d82790a5c1671498eac8c9f351945943f560c91000b"
    "d7b0dd3966a176521357f3bb4ee5dcf06584b2d6df153c631d8914bdd236feb1"
    "ca8ba4c69e674737426d6a039270057d962f4090c4f13e3d01f7681ec3fc72b5"
    "54cfe741e44d835512220978fadea7060823bf0fccc19761c54ae6a011c2ea74"
    "0287d5d19db77e386053958d2577105e9b7fd86edaa22e204fcd8fcbbe5ae0ed"
    "2c9ad4e2afd0a9e8ad7abca8f2eeebf5a69928246c2b755df8d38617fbc07bb3"
    "58dbc74bff0450e98869c92aabfd5b1b8ad9ec27440e33c86b933248b63043a5"
)
_CBS_WARNING = (
    "CBS display title and reserved fields are not preserved; attributes default "
    "to zero."
)
_MAX_WARNING = (
    "MAX does not store timestamps, modes or attributes; timestamps are "
    "unavailable and standard modes and zero attributes are used. The display "
    "title is not preserved. MAX export is unsupported."
)


@dataclass(frozen=True)
class PackageInspection:
    directory_id: str
    file_count: int
    total_size_bytes: int
    metadata_warnings: tuple[str, ...]
    source_identity: tuple


def _snapshot(source_path):
    from .memory_card import MemoryCardError, _is_reparse_point, _path_identity

    try:
        path = Path(source_path).expanduser()
        info = path.lstat()
        if not stat.S_ISREG(info.st_mode) or _is_reparse_point(info):
            raise MemoryCardError("Package source must be a regular, non-linked file.")
        if info.st_size > _PACKAGE_LIMIT:
            raise MemoryCardError("Package exceeds the safe size limit.")
        flags = os.O_RDONLY | getattr(os, "O_BINARY", 0) | getattr(os, "O_NOFOLLOW", 0)
        with os.fdopen(os.open(path, flags), "rb") as stream:
            if _path_identity(os.fstat(stream.fileno())) != _path_identity(info):
                raise MemoryCardError("Package source changed while opening.")
            raw = stream.read(_PACKAGE_LIMIT + 1)
            if (len(raw) != info.st_size
                    or _path_identity(os.fstat(stream.fileno())) != _path_identity(info)
                    or _path_identity(path.lstat()) != _path_identity(info)):
                raise MemoryCardError("Package source changed while reading.")
        return raw, _path_identity(info) + (hashlib.sha256(raw).hexdigest(),)
    except MemoryCardError:
        raise
    except (OSError, ValueError, TypeError) as exc:
        raise MemoryCardError(f"Could not read package: {exc}") from exc


def get_package_source_identity(source_path):
    """Return a stat-and-SHA256 identity for the complete package."""
    return _snapshot(source_path)[1]


def _name(raw):
    from .memory_card import _manifest_component
    return _manifest_component(raw.split(b"\0", 1)[0].decode("latin-1"))


def _crypt(data):
    state = bytearray(_CBS_STATE)
    result = bytearray(len(data))
    i = j = 0
    for offset, value in enumerate(data):
        i = (i + 1) & 255
        j = (j + state[i]) & 255
        state[i], state[j] = state[j], state[i]
        result[offset] = value ^ state[(state[i] + state[j]) & 255]
    return bytes(result)


def _timestamp(raw):
    from .memory_card_backend import _entry_time
    value = _entry_time(struct.unpack("<BBBBBBH", raw)[1:])
    return value.isoformat() if value else None


def _parse_cbs(source_path, expected_source_identity=None):
    from mymc_py.ps2mc_dir import mode_is_dir, mode_is_file
    from .memory_card import MemoryCardError, _EXTRACTED_SAVE_METADATA

    try:
        data, identity = _snapshot(source_path)
        if expected_source_identity is not None and identity != expected_source_identity:
            raise MemoryCardError("Package source changed after the import preview.")
        if len(data) < 124 or data[:4] != b"CFU\0":
            raise ValueError("Invalid CBS header.")
        header_len, size, stored_len = struct.unpack_from("<III", data, 8)
        if not 124 <= header_len <= len(data) or size > _LIMIT:
            raise ValueError("Invalid CBS header or decompressed size.")
        encrypted = data[header_len:]
        if stored_len not in (len(data), len(encrypted)) or not encrypted:
            raise ValueError("Invalid CBS stored length.")
        directory = _name(data[20:52])
        mode = struct.unpack_from("<I", data, 76)[0]
        if mode > 0xffff or not mode_is_dir(mode):
            raise ValueError("Invalid CBS directory mode.")
        inflater = zlib.decompressobj()
        body = inflater.decompress(_crypt(encrypted), size + 1)
        if len(body) != size or not inflater.eof or inflater.unused_data or inflater.unconsumed_tail:
            raise ValueError("Invalid or oversized CBS compressed body.")
        manifest = {
            "format": "ps2mm-extracted-save", "version": 1,
            "save_directory": directory, "mode": mode, "attributes": 0,
            "created_at": _timestamp(data[52:60]),
            "modified_at": _timestamp(data[60:68]),
            "directories": [], "files": [],
        }
        files = []
        seen = {_EXTRACTED_SAVE_METADATA.casefold()}
        cursor = total = 0
        while cursor < len(body):
            if len(files) >= _FILE_LIMIT or len(body) - cursor < 64:
                raise ValueError("Invalid CBS record count or truncated record.")
            created, modified, length, file_mode, _, _, _, raw_name = struct.unpack_from(
                "<8s8sIHHII32s", body, cursor,
            )
            filename = _name(raw_name)
            if filename.casefold() in seen or not mode_is_file(file_mode):
                raise ValueError("CBS contains duplicate names or a non-file entry.")
            seen.add(filename.casefold())
            cursor += 64
            if length > len(body) - cursor:
                raise ValueError("CBS file data is truncated.")
            total += length
            payload = body[cursor:cursor + length]
            files.append((cursor, length))
            manifest["files"].append({
                "path": filename, "size_bytes": length, "mode": file_mode,
                "attributes": 0, "created_at": _timestamp(created),
                "modified_at": _timestamp(modified),
                "sha256": hashlib.sha256(payload).hexdigest(),
            })
            cursor += length
        return identity, manifest, body, files, total
    except MemoryCardError:
        raise
    except (OSError, ValueError, OverflowError, struct.error, zlib.error) as exc:
        raise MemoryCardError(f"Could not read CBS package: {exc}") from exc


def inspect_cbs_save(source_path):
    identity, manifest, _, _, total = _parse_cbs(source_path)
    missing = sum(
        entry["created_at"] is None or entry["modified_at"] is None
        for entry in (manifest, *manifest["files"])
    )
    warnings = (_CBS_WARNING,)
    if missing:
        warnings += (f"Timestamps are unavailable for {missing} item(s).",)
    return PackageInspection(manifest["save_directory"], len(manifest["files"]),
                             total, warnings, identity)


def extract_cbs_save(source_path, dest_dir, *, expected_source_identity=None):
    from .memory_card import MemoryCardError
    from .memory_card_psu import _prepare_destination, extract_psu_save
    from .memory_card_xps import _write_staged_psu

    try:
        identity, manifest, data, files, _ = _parse_cbs(source_path, expected_source_identity)
        destination = _prepare_destination(dest_dir)
        with tempfile.TemporaryDirectory(prefix=".ps2mm-cbs-", dir=destination) as work:
            staged = Path(work) / "save.psu"
            _write_staged_psu(staged, manifest, data, files)
            return extract_psu_save(staged, destination)
    except MemoryCardError:
        raise
    except OSError as exc:
        raise MemoryCardError(f"CBS extraction failed: {exc}") from exc


def preview_cbs_import(source_path, memcard_path):
    from .memory_card import MemoryCardError, PsuImportPreview
    from .memory_card_psu import preview_psu_import
    from .memory_card_xps import _write_staged_psu

    try:
        identity, manifest, data, files, _ = _parse_cbs(source_path)
        with tempfile.TemporaryDirectory(prefix=".ps2mm-cbs-",
                                         dir=Path(memcard_path).absolute().parent) as work:
            staged = Path(work) / "save.psu"
            _write_staged_psu(staged, manifest, data, files)
            preview = preview_psu_import(staged, memcard_path)
        fields = vars(preview).copy()
        fields["source_identity"] = identity
        fields["metadata_warnings"] += (_CBS_WARNING,)
        return PsuImportPreview(**fields)
    except MemoryCardError:
        raise
    except OSError as exc:
        raise MemoryCardError(f"CBS preview failed: {exc}") from exc


def import_cbs_save(source_path, memcard_path, *, replace_existing=False,
                    expected_destination_identity=None, expected_source_identity=None):
    from .memory_card import MemoryCardError
    from .memory_card_psu import get_psu_source_identity, import_psu_save
    from .memory_card_xps import _write_staged_psu

    try:
        _, manifest, data, files, _ = _parse_cbs(source_path, expected_source_identity)
        with tempfile.TemporaryDirectory(prefix=".ps2mm-cbs-",
                                         dir=Path(memcard_path).absolute().parent) as work:
            staged = Path(work) / "save.psu"
            _write_staged_psu(staged, manifest, data, files)
            return import_psu_save(
                staged, memcard_path, replace_existing=replace_existing,
                expected_destination_identity=expected_destination_identity,
                expected_source_identity=get_psu_source_identity(staged),
            )
    except MemoryCardError:
        raise
    except OSError as exc:
        raise MemoryCardError(f"CBS import failed: {exc}") from exc


def _decode_lzari(source, length):
    """Decode the 4 KiB-window, 15-bit adaptive LZARI bitstream."""
    if not length:
        if source:
            raise ValueError("Nonempty compressed stream for empty MAX body.")
        return b""
    bit = 0

    def next_bit():
        nonlocal bit
        if bit >= len(source) * 8 + 32:
            raise ValueError("Truncated MAX compressed stream.")
        value = (source[bit // 8] >> (7 - bit % 8)) & 1 if bit < len(source) * 8 else 0
        bit += 1
        return value

    quarter = 1 << 15
    low, high, code = 0, quarter * 4, 0
    for _ in range(17):
        code = code * 2 + next_bit()
    frequency = [0] + [1] * 314
    cumulative = list(range(314, -1, -1))
    symbols = list(range(-1, 314))
    positions = [0] * 4097
    for i in range(4096, 0, -1):
        positions[i - 1] = positions[i] + 10000 // (200 + i)

    def decode(table):
        nonlocal low, high, code
        span = high - low
        value = ((code - low + 1) * table[0] - 1) // span
        if not 0 <= value < table[0]:
            raise ValueError("Invalid MAX arithmetic stream.")
        left, right = 1, len(table) - 1
        while left < right:
            mid = (left + right) // 2
            if table[mid] > value:
                left = mid + 1
            else:
                right = mid
        index = left
        high = low + span * table[index - 1] // table[0]
        low += span * table[index] // table[0]
        while True:
            if low >= 2 * quarter:
                low -= 2 * quarter
                high -= 2 * quarter
                code -= 2 * quarter
            elif low >= quarter and high <= 3 * quarter:
                low -= quarter
                high -= quarter
                code -= quarter
            elif high > 2 * quarter:
                break
            low *= 2
            high *= 2
            code = 2 * code + next_bit()
        return index

    output = bytearray()
    history = bytearray(b" " * 4036 + b"\0" * 60)
    position = 4036
    while len(output) < length:
        index = decode(cumulative)
        symbol = symbols[index]
        if cumulative[0] >= 32767:
            total = 0
            for n in range(314, 0, -1):
                cumulative[n] = total
                frequency[n] = (frequency[n] + 1) // 2
                total += frequency[n]
            cumulative[0] = total
        first = index
        while first > 1 and frequency[first - 1] == frequency[index]:
            first -= 1
        symbols[first], symbols[index] = symbols[index], symbols[first]
        frequency[first] += 1
        for n in range(first):
            cumulative[n] += 1
        if symbol < 256:
            values = (symbol,)
        else:
            match_length = symbol - 253
            distance = decode(positions)
            if match_length > length - len(output):
                raise ValueError("MAX match exceeds decompressed size.")
            values = None
        if values is not None:
            output.append(symbol)
            history[position] = symbol
            position = (position + 1) & 4095
        else:
            read = (position - distance) & 4095
            for _ in range(match_length):
                value = history[read]
                read = (read + 1) & 4095
                output.append(value)
                history[position] = value
                position = (position + 1) & 4095
    if bit + 32 < len(source) * 8:
        raise ValueError("Unexpected trailing MAX compressed data.")
    return bytes(output)


def _parse_max(source_path, expected_source_identity=None):
    from .memory_card import MemoryCardError, _EXTRACTED_SAVE_METADATA

    try:
        data, identity = _snapshot(source_path)
        if expected_source_identity is not None and identity != expected_source_identity:
            raise MemoryCardError("Package source changed after the import preview.")
        if len(data) < 92 or data[:12] != b"Ps2PowerSave":
            raise ValueError("Invalid MAX header.")
        crc = struct.unpack_from("<I", data, 12)[0]
        if zlib.crc32(data[:12] + bytes(4) + data[16:]) != crc:
            raise ValueError("MAX CRC mismatch.")
        directory = _name(data[16:48])
        compressed_size, count, size = struct.unpack_from("<III", data, 80)
        if (count > _FILE_LIMIT or size > _MAX_DECODE_LIMIT
                or compressed_size not in (len(data) - 88, size)):
            raise ValueError("Invalid MAX lengths or file count.")
        body = _decode_lzari(data[92:], size)
        manifest = {
            "format": "ps2mm-extracted-save", "version": 1,
            "save_directory": directory, "mode": 0x8427, "attributes": 0,
            "created_at": None, "modified_at": None, "directories": [], "files": [],
        }
        files = []
        seen = {_EXTRACTED_SAVE_METADATA.casefold()}
        cursor = total = 0
        for _ in range(count):
            if len(body) - cursor < 36:
                raise ValueError("Truncated MAX file header.")
            length = struct.unpack_from("<I", body, cursor)[0]
            filename = _name(body[cursor + 4:cursor + 36])
            if filename.casefold() in seen:
                raise ValueError("MAX contains duplicate or reserved filenames.")
            seen.add(filename.casefold())
            cursor += 36
            if length > len(body) - cursor:
                raise ValueError("Truncated MAX file data.")
            payload = body[cursor:cursor + length]
            files.append((cursor, length))
            total += length
            manifest["files"].append({
                "path": filename, "size_bytes": length, "mode": 0x8497,
                "attributes": 0, "created_at": None, "modified_at": None,
                "sha256": hashlib.sha256(payload).hexdigest(),
            })
            end = cursor + length
            cursor = ((end + 23) // 16) * 16 - 8
            if cursor > len(body) or any(body[end:cursor]):
                raise ValueError("Invalid MAX record padding.")
        if cursor != len(body):
            raise ValueError("Unexpected trailing MAX record data.")
        return identity, manifest, body, files, total
    except MemoryCardError:
        raise
    except (OSError, ValueError, OverflowError, struct.error) as exc:
        raise MemoryCardError(f"Could not read MAX package: {exc}") from exc


def inspect_max_save(source_path):
    identity, manifest, _, _, total = _parse_max(source_path)
    return PackageInspection(manifest["save_directory"], len(manifest["files"]),
                             total, (_MAX_WARNING,), identity)


def extract_max_save(source_path, dest_dir, *, expected_source_identity=None):
    from .memory_card import MemoryCardError
    from .memory_card_psu import _prepare_destination, extract_psu_save
    from .memory_card_xps import _write_staged_psu

    try:
        _, manifest, data, files, _ = _parse_max(source_path, expected_source_identity)
        destination = _prepare_destination(dest_dir)
        with tempfile.TemporaryDirectory(prefix=".ps2mm-max-", dir=destination) as work:
            staged = Path(work) / "save.psu"
            _write_staged_psu(staged, manifest, data, files)
            return extract_psu_save(staged, destination)
    except MemoryCardError:
        raise
    except OSError as exc:
        raise MemoryCardError(f"MAX extraction failed: {exc}") from exc


def preview_max_import(source_path, memcard_path):
    from .memory_card import MemoryCardError, PsuImportPreview
    from .memory_card_psu import preview_psu_import
    from .memory_card_xps import _write_staged_psu

    try:
        identity, manifest, data, files, _ = _parse_max(source_path)
        with tempfile.TemporaryDirectory(prefix=".ps2mm-max-",
                                         dir=Path(memcard_path).absolute().parent) as work:
            staged = Path(work) / "save.psu"
            _write_staged_psu(staged, manifest, data, files)
            preview = preview_psu_import(staged, memcard_path)
        fields = vars(preview).copy()
        fields["source_identity"] = identity
        fields["metadata_warnings"] += (_MAX_WARNING,)
        return PsuImportPreview(**fields)
    except MemoryCardError:
        raise
    except OSError as exc:
        raise MemoryCardError(f"MAX preview failed: {exc}") from exc


def import_max_save(source_path, memcard_path, *, replace_existing=False,
                    expected_destination_identity=None, expected_source_identity=None):
    from .memory_card import MemoryCardError
    from .memory_card_psu import get_psu_source_identity, import_psu_save
    from .memory_card_xps import _write_staged_psu

    try:
        _, manifest, data, files, _ = _parse_max(source_path, expected_source_identity)
        with tempfile.TemporaryDirectory(prefix=".ps2mm-max-",
                                         dir=Path(memcard_path).absolute().parent) as work:
            staged = Path(work) / "save.psu"
            _write_staged_psu(staged, manifest, data, files)
            return import_psu_save(
                staged, memcard_path, replace_existing=replace_existing,
                expected_destination_identity=expected_destination_identity,
                expected_source_identity=get_psu_source_identity(staged),
            )
    except MemoryCardError:
        raise
    except OSError as exc:
        raise MemoryCardError(f"MAX import failed: {exc}") from exc


def _convert_to_psu(parser, source_path, dest_dir, expected_source_identity):
    from .memory_card import MemoryCardError
    from .memory_card_psu import _prepare_destination, inspect_psu_save
    from .memory_card_xps import _write_staged_psu

    try:
        _, manifest, data, files, _ = parser(source_path, expected_source_identity)
        destination = _prepare_destination(dest_dir)
        output = destination / (manifest["save_directory"] + ".psu")
        with tempfile.TemporaryDirectory(prefix=".ps2mm-convert-", dir=destination) as work:
            staged = Path(work) / "save.psu"
            _write_staged_psu(staged, manifest, data, files)
            inspect_psu_save(staged)
            os.link(staged, output)
        return str(output)
    except MemoryCardError:
        raise
    except OSError as exc:
        raise MemoryCardError(f"Package conversion failed: {exc}") from exc


def convert_max_to_psu(source_path, dest_dir, *, expected_source_identity=None):
    """Convert to PSU, with the metadata losses described by inspection."""
    return _convert_to_psu(_parse_max, source_path, dest_dir, expected_source_identity)


def convert_cbs_to_psu(source_path, dest_dir, *, expected_source_identity=None):
    """Convert to PSU, with the metadata losses described by inspection."""
    return _convert_to_psu(_parse_cbs, source_path, dest_dir, expected_source_identity)


def export_extracted_save_to_cbs(
    source_directory, dest_dir, *, allow_metadata_loss=False,
    expected_source_identity=None,
):
    """Write a flat extracted save as CBS, without replacing an existing file.

    Nonzero attributes and fractional-second timestamps require explicit
    ``allow_metadata_loss=True``. Title and reserved CBS fields are zero because
    the extracted-save representation does not contain them.
    """
    from mymc_py.ps2mc_dir import mode_is_dir, mode_is_file
    from .memory_card import (
        MemoryCardError, _EXTRACTED_SAVE_METADATA, _path_identity,
        _ps2_timestamp, _read_extracted_save,
    )
    from .memory_card_psu import _prepare_destination

    def timestamp(value):
        if value is None:
            return bytes(8)
        if value.microsecond and not allow_metadata_loss:
            raise MemoryCardError("CBS export would discard fractional timestamp seconds.")
        return struct.pack("<BBBBBBH", 0, *_ps2_timestamp(value))

    try:
        plan = _read_extracted_save(source_directory)
        if expected_source_identity is not None and plan != expected_source_identity:
            raise MemoryCardError("Extracted save changed after conversion preview.")
        if plan.directories:
            raise MemoryCardError("CBS export does not support nested directories.")
        if len(plan.files) > _FILE_LIMIT or plan.total_size_bytes + 64 * len(plan.files) > _LIMIT:
            raise MemoryCardError("CBS save exceeds the safe size or file-count limit.")
        if not mode_is_dir(plan.mode) or any(not mode_is_file(item.mode) for item in plan.files):
            raise MemoryCardError("Save has unsupported filesystem entry types.")
        if not allow_metadata_loss and any(
            item.attributes for item in (plan, *plan.files)
        ):
            raise MemoryCardError("CBS export would discard nonzero attributes.")

        root_created = timestamp(plan.created_at)
        root_modified = timestamp(plan.modified_at)
        body = bytearray()
        flags = os.O_RDONLY | getattr(os, "O_BINARY", 0) | getattr(os, "O_NOFOLLOW", 0)
        for item in plan.files:
            body.extend(struct.pack(
                "<8s8sIHHII32s", timestamp(item.created_at), timestamp(item.modified_at),
                item.size_bytes, item.mode, 0, 0, 0, item.relative_path.encode("latin-1"),
            ))
            digest = hashlib.sha256()
            count = 0
            with os.fdopen(os.open(item.source_path, flags), "rb") as source:
                if _path_identity(os.fstat(source.fileno())) != item.identity:
                    raise MemoryCardError("Extracted save changed during CBS export.")
                for chunk in iter(lambda: source.read(64 * 1024), b""):
                    count += len(chunk)
                    if count > item.size_bytes:
                        raise MemoryCardError("Extracted save changed during CBS export.")
                    digest.update(chunk)
                    body.extend(chunk)
                if (count != item.size_bytes or digest.hexdigest() != item.sha256
                        or _path_identity(os.fstat(source.fileno())) != item.identity):
                    raise MemoryCardError("Extracted save changed during CBS export.")
        if (_path_identity(plan.root.lstat()) != plan.root_identity
                or _path_identity((plan.root / _EXTRACTED_SAVE_METADATA).lstat())
                != plan.metadata_identity):
            raise MemoryCardError("Extracted save changed during CBS export.")

        compressed = _crypt(zlib.compress(body))
        header = bytearray(124)
        struct.pack_into("<4sIIII32s8s8s", header, 0, b"CFU\0", 0, len(header),
                         len(body), len(header) + len(compressed),
                         plan.directory_id.encode("latin-1"), root_created, root_modified)
        struct.pack_into("<I", header, 76, plan.mode)
        destination = _prepare_destination(dest_dir)
        output = destination / (plan.directory_id + ".cbs")
        with tempfile.TemporaryDirectory(prefix=".ps2mm-cbs-", dir=destination) as work:
            staged = Path(work) / "save.cbs"
            with staged.open("xb") as stream:
                stream.write(header)
                stream.write(compressed)
                stream.flush()
                os.fsync(stream.fileno())
            _parse_cbs(staged)
            os.link(staged, output)
        return str(output)
    except MemoryCardError:
        raise
    except (OSError, ValueError, OverflowError, struct.error, zlib.error) as exc:
        raise MemoryCardError(f"CBS export failed: {exc}") from exc


def export_cbs_save(memcard_path, save_name, dest_dir, *, allow_metadata_loss=False):
    """Export a card save to CBS using the validated extracted-save workflow."""
    from .memory_card import MemoryCardError, export_save_directory
    from .memory_card_psu import _prepare_destination

    try:
        destination = _prepare_destination(dest_dir)
        with tempfile.TemporaryDirectory(prefix=".ps2mm-cbs-", dir=destination) as work:
            extracted = export_save_directory(memcard_path, save_name, work)
            return export_extracted_save_to_cbs(
                extracted, destination, allow_metadata_loss=allow_metadata_loss,
            )
    except MemoryCardError:
        raise
    except OSError as exc:
        raise MemoryCardError(f"CBS export failed: {exc}") from exc


def convert_psu_to_cbs(source_path, dest_dir, *, expected_source_identity=None,
                       allow_metadata_loss=False):
    """Convert a PSU to CBS through the validated extracted-save workflow."""
    from .memory_card import MemoryCardError
    from .memory_card_psu import _prepare_destination, extract_psu_save

    try:
        destination = _prepare_destination(dest_dir)
        with tempfile.TemporaryDirectory(prefix=".ps2mm-cbs-", dir=destination) as work:
            extracted = extract_psu_save(
                source_path, work, expected_source_identity=expected_source_identity,
            )
            return export_extracted_save_to_cbs(
                extracted, destination, allow_metadata_loss=allow_metadata_loss,
            )
    except MemoryCardError:
        raise
    except OSError as exc:
        raise MemoryCardError(f"PSU to CBS conversion failed: {exc}") from exc
