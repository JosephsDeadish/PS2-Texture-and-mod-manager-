"""PSU package conversion via the validated extracted-save workflow.

PSU is a flat save container; nested directories are not supported.
"""

import hashlib
import json
import os
import stat
import tempfile
from contextlib import nullcontext
from pathlib import Path


_PSU_DIRENT_WARNING = (
    "PSU dot-entry metadata, allocation pointers, and other reserved "
    "directory-entry bytes are not preserved."
)


def _read_exact(stream, size):
    data = stream.read(size)
    if len(data) != size:
        from .memory_card import MemoryCardError
        raise MemoryCardError("PSU package is truncated.")
    return data


def _prepare_destination(dest_dir):
    from .memory_card import MemoryCardError, _is_reparse_point

    destination = Path(dest_dir)
    destination.mkdir(parents=True, exist_ok=True)
    info = destination.lstat()
    if not stat.S_ISDIR(info.st_mode) or _is_reparse_point(info):
        raise MemoryCardError("Export destination must be a regular, non-linked directory.")
    return destination


def _source_digest(stream):
    digest = hashlib.sha256()
    stream.seek(0)
    for chunk in iter(lambda: stream.read(64 * 1024), b""):
        digest.update(chunk)
    stream.seek(0)
    return digest.hexdigest()


class _HashingReader:
    def __init__(self, stream):
        self.stream = stream
        self.digest = hashlib.sha256()

    def read(self, size):
        data = self.stream.read(size)
        self.digest.update(data)
        return data


def _open_source(source_path):
    from .memory_card import MemoryCardError, _is_reparse_point, _path_identity

    path = Path(source_path).expanduser()
    info = path.lstat()
    if not stat.S_ISREG(info.st_mode) or _is_reparse_point(info):
        raise MemoryCardError("PSU source must be a regular, non-linked file.")
    if info.st_size > 64 * 1024 * 1024 + 16 * 1024 * 1024:
        raise MemoryCardError("PSU package exceeds the safe size limit.")
    flags = os.O_RDONLY | getattr(os, "O_BINARY", 0) | getattr(os, "O_NOFOLLOW", 0)
    stream = os.fdopen(os.open(path, flags), "rb")
    if _path_identity(os.fstat(stream.fileno())) != _path_identity(info):
        stream.close()
        raise MemoryCardError("PSU source changed while opening.")
    return path, info, stream


def _check_source(path, info, stream):
    from .memory_card import MemoryCardError, _path_identity

    if (_path_identity(os.fstat(stream.fileno())) != _path_identity(info)
            or _path_identity(path.lstat()) != _path_identity(info)):
        raise MemoryCardError("PSU source changed while reading.")


def get_psu_source_identity(source_path):
    """Return a stat-and-SHA256 identity for the complete PSU file."""
    from .memory_card import MemoryCardError, _path_identity

    try:
        path, info, stream = _open_source(source_path)
        with stream:
            digest = _source_digest(stream)
            _check_source(path, info, stream)
            return _path_identity(info) + (digest,)
    except MemoryCardError:
        raise
    except OSError as exc:
        raise MemoryCardError(f"Could not read PSU package: {exc}") from exc


def _extract_psu(source_path, root, expected_source_identity=None):
    from mymc_py.ps2mc_dir import mode_is_dir, mode_is_file, unpack_dirent
    from .memory_card import (
        MemoryCardError, _EXTRACTED_SAVE_ENTRY_LIMIT, _EXTRACTED_SAVE_MANIFEST_LIMIT,
        _EXTRACTED_SAVE_METADATA,
        _manifest_component, _path_identity,
    )
    from .memory_card_backend import _entry_time

    def timestamp(value):
        result = _entry_time(value)
        return result.isoformat() if result else None

    def entry(stream):
        return unpack_dirent(_read_exact(stream, 512))

    def name(ent):
        return _manifest_component(ent[8].decode("latin-1"))

    try:
        path, info, stream = _open_source(source_path)
        with stream:
            identity = _path_identity(info) + (_source_digest(stream),)
            _check_source(path, info, stream)
            if expected_source_identity is not None and identity != expected_source_identity:
                raise MemoryCardError("PSU source changed after the import preview.")
            reader = _HashingReader(stream)
            directory, dot, dotdot = entry(reader), entry(reader), entry(reader)
            if (
                not all(mode_is_dir(ent[0]) for ent in (directory, dot, dotdot))
                or dot[8] != b"." or dotdot[8] != b".."
                or not 2 <= directory[2] <= _EXTRACTED_SAVE_ENTRY_LIMIT + 2
            ):
                raise MemoryCardError("PSU directory header is invalid.")
            directory_name = name(directory)
            manifest = {
                "format": "ps2mm-extracted-save", "version": 1,
                "save_directory": directory_name,
                "mode": directory[0], "attributes": directory[7],
                "created_at": timestamp(directory[3]),
                "modified_at": timestamp(directory[6]),
                "directories": [], "files": [],
            }
            seen = {_EXTRACTED_SAVE_METADATA.casefold()}
            total = 0
            for _ in range(directory[2] - 2):
                ent = entry(reader)
                if not mode_is_file(ent[0]):
                    raise MemoryCardError("PSU contains an unsupported non-file entry.")
                filename = name(ent)
                if filename.casefold() in seen:
                    raise MemoryCardError("PSU contains duplicate or reserved filenames.")
                seen.add(filename.casefold())
                size = ent[2]
                total += size
                if total > 64 * 1024 * 1024:
                    raise MemoryCardError("PSU exceeds the maximum supported card capacity.")
                digest = hashlib.sha256()
                target_file = (root / filename).open("xb") if root is not None else nullcontext()
                with target_file as target:
                    remaining = size
                    while remaining:
                        chunk = _read_exact(reader, min(remaining, 64 * 1024))
                        if target is not None:
                            target.write(chunk)
                        digest.update(chunk)
                        remaining -= len(chunk)
                _read_exact(reader, (-size) % 1024)
                manifest["files"].append({
                    "path": filename, "size_bytes": size,
                    "mode": ent[0], "attributes": ent[7],
                    "created_at": timestamp(ent[3]), "modified_at": timestamp(ent[6]),
                    "sha256": digest.hexdigest(),
                })
            if reader.read(1):
                raise MemoryCardError("PSU contains trailing data.")
            if reader.digest.hexdigest() != identity[-1] or _source_digest(stream) != identity[-1]:
                raise MemoryCardError("PSU source changed while reading.")
            _check_source(path, info, stream)
        manifest_bytes = json.dumps(manifest, ensure_ascii=False).encode("utf-8")
        if len(manifest_bytes) > _EXTRACTED_SAVE_MANIFEST_LIMIT:
            raise MemoryCardError("PSU metadata exceeds the safe import limit.")
        if root is not None:
            (root / _EXTRACTED_SAVE_METADATA).write_text(
                json.dumps(manifest, ensure_ascii=False), encoding="utf-8",
            )
        return identity, manifest
    except MemoryCardError:
        raise
    except (OSError, ValueError, OverflowError) as exc:
        raise MemoryCardError(f"Could not read PSU package: {exc}") from exc


def preview_psu_import(source_path, memcard_path):
    from .memory_card import MemoryCardError, PsuImportPreview, preview_extracted_save_import

    try:
        with tempfile.TemporaryDirectory(prefix=".ps2mm-psu-", dir=Path(memcard_path).absolute().parent) as work:
            root = Path(work)
            identity, _ = _extract_psu(source_path, root)
            preview = preview_extracted_save_import(str(root), memcard_path)
            fields = vars(preview).copy()
            fields["metadata_warnings"] += (_PSU_DIRENT_WARNING,)
            return PsuImportPreview(**fields, source_identity=identity)
    except OSError as exc:
        raise MemoryCardError(f"Could not stage PSU package: {exc}") from exc


def import_psu_save(source_path, memcard_path, *, replace_existing=False,
                    expected_destination_identity=None, expected_source_identity=None):
    from .memory_card import MemoryCardError, import_extracted_save_directory

    try:
        with tempfile.TemporaryDirectory(prefix=".ps2mm-psu-", dir=Path(memcard_path).absolute().parent) as work:
            root = Path(work)
            _extract_psu(source_path, root, expected_source_identity)
            return import_extracted_save_directory(
                str(root), memcard_path, replace_existing=replace_existing,
                expected_destination_identity=expected_destination_identity,
            )
    except OSError as exc:
        raise MemoryCardError(f"Could not stage PSU package: {exc}") from exc


def export_extracted_save_to_psu(
    source_directory, dest_dir, *, expected_source_identity=None,
):
    from mymc_py.ps2mc_dir import mode_is_dir, mode_is_file, pack_dirent
    from .memory_card import (
        MemoryCardError, _PS2_TIMEZONE, _manifest_component, _path_identity,
        _ps2_timestamp, _read_extracted_save,
    )

    def encode_entry(name, size, mode, attributes, created, modified):
        return pack_dirent((
            mode, 0, size, _ps2_timestamp(created),
            0, 0, _ps2_timestamp(modified), attributes,
            name.encode("latin-1"),
        ))

    try:
        destination = _prepare_destination(dest_dir)
        plan = _read_extracted_save(source_directory)
        if expected_source_identity is not None and plan != expected_source_identity:
            raise MemoryCardError("Extracted save changed after conversion preview.")
        name = _manifest_component(plan.directory_id)
        output = destination / (name + ".psu")
        for item, item_name in ((plan, plan.directory_id), *((item, item.relative_path) for item in plan.files)):
            for kind, value in (("creation", item.created_at), ("modification", item.modified_at)):
                if value is None or value.astimezone(_PS2_TIMEZONE).microsecond:
                    raise MemoryCardError(
                        f"PSU export cannot preserve the missing or sub-second "
                        f"{kind} timestamp for {item_name!r}."
                    )
        with tempfile.TemporaryDirectory(prefix=".ps2mm-psu-", dir=destination) as work:
            if plan.directories:
                raise MemoryCardError("PSU export does not support nested directories.")
            if not mode_is_dir(plan.mode) or any(not mode_is_file(item.mode) for item in plan.files):
                raise MemoryCardError("Save has unsupported filesystem entry types.")
            staged = Path(work) / "package.psu"
            with staged.open("xb") as stream:
                stream.write(encode_entry(plan.directory_id, len(plan.files) + 2, plan.mode,
                                          plan.attributes, plan.created_at, plan.modified_at))
                for dot in (".", ".."):
                    stream.write(encode_entry(dot, 0, 0x8427, 0, plan.created_at, plan.created_at))
                for item in plan.files:
                    stream.write(encode_entry(item.relative_path, item.size_bytes, item.mode,
                                              item.attributes, item.created_at, item.modified_at))
                    digest = hashlib.sha256()
                    flags = os.O_RDONLY | getattr(os, "O_BINARY", 0) | getattr(os, "O_NOFOLLOW", 0)
                    fd = os.open(item.source_path, flags)
                    with os.fdopen(fd, "rb") as source:
                        if _path_identity(os.fstat(source.fileno())) != item.identity:
                            raise MemoryCardError("Extracted save changed during PSU export.")
                        count = 0
                        for chunk in iter(lambda: source.read(64 * 1024), b""):
                            count += len(chunk)
                            if count > item.size_bytes:
                                raise MemoryCardError("Extracted save changed during PSU export.")
                            digest.update(chunk)
                            stream.write(chunk)
                        if count != item.size_bytes or _path_identity(os.fstat(source.fileno())) != item.identity or digest.hexdigest() != item.sha256:
                            raise MemoryCardError("Extracted save changed during PSU export.")
                    stream.write(b"\0" * ((-item.size_bytes) % 1024))
                stream.flush()
                os.fsync(stream.fileno())
            os.link(staged, output)
        return str(output)
    except MemoryCardError:
        raise
    except (OSError, ValueError, OverflowError) as exc:
        raise MemoryCardError(f"PSU export failed: {exc}") from exc


def export_psu_save(memcard_path, save_name, dest_dir):
    from .memory_card import MemoryCardError, export_save_directory

    try:
        destination = _prepare_destination(dest_dir)
        with tempfile.TemporaryDirectory(prefix=".ps2mm-psu-", dir=destination) as work:
            extracted = export_save_directory(memcard_path, save_name, work)
            return export_extracted_save_to_psu(extracted, dest_dir)
    except MemoryCardError:
        raise
    except OSError as exc:
        raise MemoryCardError(f"PSU export failed: {exc}") from exc


def inspect_psu_save(source_path):
    from .memory_card import PsuPackageInspection

    identity, manifest = _extract_psu(source_path, None)
    missing = sum(
        item["created_at"] is None or item["modified_at"] is None
        for item in (manifest, *manifest["files"])
    )
    warnings = (f"Timestamps are unavailable for {missing} item(s).",) if missing else ()
    warnings += (_PSU_DIRENT_WARNING,)
    return PsuPackageInspection(
        manifest["save_directory"], len(manifest["files"]),
        sum(item["size_bytes"] for item in manifest["files"]), warnings, identity,
    )


def extract_psu_save(source_path, dest_dir, *, expected_source_identity=None):
    from .memory_card import MemoryCardError, _read_extracted_save

    try:
        destination = _prepare_destination(dest_dir)
        with tempfile.TemporaryDirectory(prefix=".ps2mm-psu-", dir=destination) as work:
            root = Path(work)
            _extract_psu(source_path, root, expected_source_identity)
            plan = _read_extracted_save(work)
            output = destination / plan.directory_id
            output.mkdir()
            output_info = output.lstat()
            output_identity = (output_info.st_dev, output_info.st_ino)
            created = []
            try:
                for path in root.iterdir():
                    info = output.lstat()
                    if (info.st_dev, info.st_ino) != output_identity or not stat.S_ISDIR(info.st_mode):
                        raise MemoryCardError("PSU extraction destination changed.")
                    os.link(path, output / path.name)
                    info = path.lstat()
                    created.append((output / path.name, (info.st_dev, info.st_ino)))
            except Exception:
                try:
                    info = output.lstat()
                    if (info.st_dev, info.st_ino) == output_identity and stat.S_ISDIR(info.st_mode):
                        for path, identity in created:
                            info = path.lstat()
                            if (info.st_dev, info.st_ino) == identity:
                                path.unlink()
                        output.rmdir()
                except OSError:
                    pass
                raise
            return str(output)
    except MemoryCardError:
        raise
    except OSError as exc:
        raise MemoryCardError(f"PSU extraction failed: {exc}") from exc
