"""Experimental, recoverable imports into native PCSX2 folder cards."""

from dataclasses import dataclass
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import re
import secrets
import shutil
import stat
import struct
import tempfile

from .folder_card_fs_transaction import (
    FolderCardIndexTransaction,
    FolderCardTransactionError,
    _LinuxBackend,
    _WindowsBackend,
    _windows,
    folder_card_write_support,
)
from .memory_card import (
    MemoryCardError,
    _SaveImportPlan,
    _read_extracted_save,
)
from .memory_card_folder import (
    FolderMemoryCardError,
    FolderMemoryCardFile,
    FolderMemoryCardDirectory,
    FolderMemoryCardSave,
    _DEFAULT_DIRECTORY_MODE,
    _DEFAULT_FILE_MODE,
    _index_metadata,
    _safe_component,
    _set_file_times_no_follow,
    _validate_allocated_contents,
    inspect_folder_memory_card,
)
from .memory_card_folder_backup import (
    FolderCardBackupError,
    FolderCardBackupSnapshot,
    backup_folder_card,
    preview_folder_card_backup,
)
from .memory_card_folder_write import (
    FolderMemoryCardWriteError,
    FolderSaveIdentity,
    _tree_digest,
    folder_save_identity,
)
from .memory_card_packages import extract_save_package, inspect_save_package


_INDEX = "_pcsx2_index"
_SUPERBLOCK = "_pcsx2_superblock"
_META_DIRECTORY = "_pcsx2_meta_directory"
_META_DIRECTORY_NAME = "_pcsx2_meta"
_MAX_INDEX_BYTES = 8 * 1024 * 1024
_INDEX_KEY = re.compile(r"[A-Za-z_$][A-Za-z0-9_.$+-]*")


class FolderSaveImportCancelled(FolderMemoryCardWriteError):
    """The import was cancelled before live card entries were changed."""


@dataclass(frozen=True)
class FolderSaveImportPreview:
    source_path: str
    package_format: str
    directory_id: str
    file_count: int
    total_size_bytes: int
    estimated_size_bytes: int
    free_bytes: int
    destination_path: str
    destination_snapshot: FolderCardBackupSnapshot
    source_identity: object
    plan_signature: tuple
    protected_saves: tuple[FolderSaveIdentity, ...]
    metadata_warnings: tuple[str, ...] = ()
    conflicts: tuple[str, ...] = ()


@dataclass(frozen=True)
class FolderSaveImportResult:
    directory_id: str
    recovery_directory: str
    verified_backup: str
    journal_path: str
    tree_sha256: str


def _cancelled(cancel):
    return bool(cancel is not None and cancel())


def _progress(progress, done, total, message):
    if progress is not None:
        progress(done, total, message)


def _plan_signature(plan: _SaveImportPlan) -> tuple:
    return (
        plan.directory_id, plan.attributes, plan.mode, plan.created_at, plan.modified_at,
        tuple(
            (
                item.relative_path, item.size_bytes, item.attributes, item.mode,
                item.created_at, item.modified_at, item.sha256, item.order,
            )
            for item in plan.files
        ),
        tuple(
            (
                item.relative_path, item.attributes, item.mode,
                item.created_at, item.modified_at,
            )
            for item in plan.directories
        ),
    )


def _native_component(value):
    try:
        name = _safe_component(value)
    except FolderMemoryCardError as exc:
        raise FolderMemoryCardWriteError(str(exc)) from exc
    if name.startswith("_pcsx2_"):
        raise FolderMemoryCardWriteError(
            "Save paths beginning with '_pcsx2_' are reserved by PCSX2."
        )
    return name


def _native_datetime(value):
    if value is None:
        return None
    if value.tzinfo is None or value.utcoffset() is None:
        raise FolderMemoryCardWriteError("Save metadata timestamps must include a timezone.")
    return value.astimezone(timezone.utc).replace(microsecond=0)


def _native_mode(value, *, directory):
    mode = value if value is not None else (
        _DEFAULT_DIRECTORY_MODE if directory else _DEFAULT_FILE_MODE
    )
    kind = mode & 0x0030
    expected = 0x0020 if directory else 0x0010
    if not mode & 0x8000 or kind != expected:
        raise FolderMemoryCardWriteError(
            "Save metadata mode is not a supported PCSX2 file or directory mode."
        )
    return mode


def _timestamp_bytes(value):
    value = _native_datetime(value)
    if value is None:
        return b"\0" * 8
    return struct.pack(
        "<6BH", 0, value.second, value.minute, value.hour,
        value.day, value.month, value.year,
    )


def _metadata_record(name, length, mode, attributes, created, modified):
    encoded = name.encode("latin-1")
    if not encoded or len(encoded) > 31:
        raise FolderMemoryCardWriteError("Save metadata name exceeds the PCSX2 entry limit.")
    raw = bytearray(512)
    struct.pack_into("<II", raw, 0, mode, length)
    raw[8:16] = _timestamp_bytes(created)
    raw[24:32] = _timestamp_bytes(modified)
    struct.pack_into("<I", raw, 32, attributes or 0)
    raw[0x40:0x40 + len(encoded)] = encoded
    return bytes(raw)


def _write_exclusive(path, data, *, mode=0o600):
    flags = (
        os.O_WRONLY | os.O_CREAT | os.O_EXCL
        | getattr(os, "O_BINARY", 0) | getattr(os, "O_NOFOLLOW", 0)
    )
    descriptor = os.open(path, flags, mode)
    with os.fdopen(descriptor, "wb") as stream:
        stream.write(data)
        stream.flush()
        os.fsync(stream.fileno())


def _copy_plan_file(item, target, *, modified_at, progress, done, total, cancel):
    source = item.source_path
    info = source.lstat()
    if (
        not stat.S_ISREG(info.st_mode)
        or (
            info.st_dev, info.st_ino, info.st_mode, info.st_size,
            info.st_mtime_ns, info.st_ctime_ns,
        ) != item.identity
    ):
        raise FolderMemoryCardWriteError("Save source changed after preview.")
    flags = os.O_RDONLY | getattr(os, "O_BINARY", 0) | getattr(os, "O_NOFOLLOW", 0)
    descriptor = os.open(source, flags)
    digest = hashlib.sha256()
    count = 0
    try:
        opened = os.fstat(descriptor)
        if (
            not stat.S_ISREG(opened.st_mode)
            or (
                opened.st_dev, opened.st_ino, opened.st_mode, opened.st_size,
                opened.st_mtime_ns, opened.st_ctime_ns,
            ) != item.identity
        ):
            raise FolderMemoryCardWriteError("Save source changed while being opened.")
        out_flags = (
            os.O_WRONLY | os.O_CREAT | os.O_EXCL
            | getattr(os, "O_BINARY", 0) | getattr(os, "O_NOFOLLOW", 0)
        )
        output = os.open(target, out_flags, 0o600)
        with os.fdopen(descriptor, "rb") as input_stream, os.fdopen(output, "wb") as out_stream:
            descriptor = -1
            while True:
                if _cancelled(cancel):
                    raise FolderSaveImportCancelled("Import cancelled during safe staging.")
                chunk = input_stream.read(64 * 1024)
                if not chunk:
                    break
                count += len(chunk)
                if count > item.size_bytes:
                    raise FolderMemoryCardWriteError("Save source exceeded its inspected size.")
                digest.update(chunk)
                out_stream.write(chunk)
                _progress(progress, done + count, total, f"Staging {item.relative_path}")
            out_stream.flush()
            if modified_at is not None:
                _set_file_times_no_follow(
                    target, out_stream.fileno(), modified_at.timestamp(),
                )
                out_stream.flush()
            os.fsync(out_stream.fileno())
            final = os.fstat(input_stream.fileno())
        current = source.lstat()
        if (
            count != item.size_bytes or digest.hexdigest() != item.sha256
            or (
                final.st_dev, final.st_ino, final.st_mode, final.st_size,
                final.st_mtime_ns, final.st_ctime_ns,
            ) != item.identity
            or (
                current.st_dev, current.st_ino, current.st_mode, current.st_size,
                current.st_mtime_ns, current.st_ctime_ns,
            ) != item.identity
        ):
            raise FolderMemoryCardWriteError("Save source changed while being copied.")
    finally:
        if descriptor >= 0:
            os.close(descriptor)


def _add_root_index_entry(raw, name):
    if not _INDEX_KEY.fullmatch(name):
        raise FolderMemoryCardWriteError(
            "Save directory ID cannot be represented safely in the PCSX2 index."
        )
    if raw is None:
        raw = b""
    if len(raw) > _MAX_INDEX_BYTES:
        raise FolderMemoryCardWriteError("Root ordering index exceeds its safe size limit.")
    try:
        text = raw.decode("ascii")
    except UnicodeDecodeError as exc:
        raise FolderMemoryCardWriteError(
            "Unsupported root index YAML: non-ASCII text."
        ) from exc
    if any((ord(char) < 32 and char not in "\r\n") or ord(char) == 127 for char in text):
        raise FolderMemoryCardWriteError("Unsupported root index YAML: control character.")
    header = re.compile(r"([A-Za-z_$][A-Za-z0-9_.$+-]*):(?:[ ]+(?:#.*)?|)$")
    field = re.compile(r"  ([A-Za-z_$][A-Za-z0-9_.$+-]*):[ ]+[-+]?[0-9]+(?:[ ]+(?:#.*)?|)$")
    seen = set()
    active = None
    orders = []
    for line in text.splitlines():
        if not line.strip() or line.lstrip(" ").startswith("#"):
            continue
        match = header.fullmatch(line)
        if match:
            active = match.group(1)
            folded = active.casefold()
            if folded in seen:
                raise FolderMemoryCardWriteError("Duplicate root index key.")
            seen.add(folded)
            continue
        match = field.fullmatch(line)
        if not match or active is None:
            raise FolderMemoryCardWriteError("Unsupported or malformed root index YAML.")
        key = match.group(1)
        try:
            value = int(line.split(":", 1)[1].split("#", 1)[0].strip())
        except ValueError as exc:
            raise FolderMemoryCardWriteError("Malformed root index integer.") from exc
        if key == "order":
            if not 0 <= value <= 0xFFFFFFFF:
                raise FolderMemoryCardWriteError("Root index order is outside the supported range.")
            orders.append(value)
    if name.casefold() in seen:
        raise FolderMemoryCardWriteError(
            "Root index already contains this save ID; resolve the stale entry first."
        )
    if raw and not raw.endswith((b"\n", b"\r")):
        raw += b"\n"
    order = max(orders, default=-1) + 1
    if order > 0xFFFFFFFF:
        raise FolderMemoryCardWriteError("No supported PCSX2 root-index order remains.")
    return raw + f"{name}:\n  order: {order}\n".encode("ascii")


def _build_candidate(plan):
    file_records = []
    directories = []
    for item in plan.files:
        components = tuple(_native_component(part) for part in item.relative_path.split("/"))
        file_records.append(FolderMemoryCardFile(
            name=components[-1],
            relative_path="/".join(components),
            source_relative_path=f"{plan.directory_id}/{'/'.join(components)}",
            size_bytes=item.size_bytes,
            mode=_native_mode(item.mode, directory=False),
            attributes=item.attributes or 0,
            created_at=_native_datetime(item.created_at),
            modified_at=_native_datetime(item.modified_at),
            order=item.order,
        ))
    for item in plan.directories:
        components = tuple(_native_component(part) for part in item.relative_path.split("/"))
        directories.append(FolderMemoryCardDirectory(
            name=components[-1],
            relative_path="/".join(components),
            source_relative_path=f"{plan.directory_id}/{'/'.join(components)}",
            mode=_native_mode(item.mode, directory=True),
            attributes=item.attributes or 0,
            created_at=_native_datetime(item.created_at),
            modified_at=_native_datetime(item.modified_at),
        ))
    directory_id = _native_component(plan.directory_id)
    return FolderMemoryCardSave(
        name=directory_id,
        relative_path=directory_id,
        source_relative_path=directory_id,
        size_bytes=plan.total_size_bytes,
        mode=_native_mode(plan.mode, directory=True),
        attributes=plan.attributes or 0,
        created_at=_native_datetime(plan.created_at),
        modified_at=_native_datetime(plan.modified_at),
        files=tuple(file_records),
        directories=tuple(directories),
    )


def _write_index(directory, files):
    if not files:
        return
    if any(not _INDEX_KEY.fullmatch(item.name) for item in files):
        raise FolderMemoryCardWriteError(
            "A save filename cannot be represented safely in PCSX2 ordering metadata."
        )
    order_values = [item.order for item in files]
    preserve_orders = (
        all(type(order) is int and 0 <= order <= 0xFFFFFFFF for order in order_values)
        and len(set(order_values)) == len(order_values)
    )
    if preserve_orders:
        ordered = sorted(files, key=lambda item: (item.order, item.name))
    else:
        ordered = sorted(files, key=lambda item: item.name)
    raw = "".join(
        f"{item.name}:\n  order: {item.order if preserve_orders else index}\n"
        for index, item in enumerate(ordered)
    ).encode("ascii")
    _write_exclusive(directory / _INDEX, raw)


def _materialize_save(plan, save, destination, *, progress, cancel):
    destination.mkdir(mode=0o700)
    directories = {item.relative_path: item for item in save.directories}
    directories[""] = None
    for relative in sorted(directories, key=lambda value: (value.count("/"), value)):
        if relative:
            path = destination.joinpath(*relative.split("/"))
            path.mkdir(mode=0o700)
        else:
            path = destination
        metadata = save if not relative else directories[relative]
        name = save.name if not relative else metadata.name
        mode = metadata.mode
        attributes = metadata.attributes
        created = metadata.created_at
        modified = metadata.modified_at
        _write_exclusive(
            path / _META_DIRECTORY,
            _metadata_record(name, 2, mode, attributes, created, modified),
        )

    by_relative = {item.relative_path: item for item in plan.files}
    done = 0
    for file_record in save.files:
        item = by_relative[file_record.relative_path]
        target = destination.joinpath(*file_record.relative_path.split("/"))
        _copy_plan_file(
            item, target, modified_at=file_record.modified_at,
            progress=progress, done=done,
            total=max(1, plan.total_size_bytes), cancel=cancel,
        )
        done += item.size_bytes
        parent = target.parent
        meta_dir = parent / _META_DIRECTORY_NAME
        if not meta_dir.exists():
            meta_dir.mkdir(mode=0o700)
        metadata_path = meta_dir / target.name
        _write_exclusive(
            metadata_path,
            _metadata_record(
                file_record.name, file_record.size_bytes, file_record.mode,
                file_record.attributes, file_record.created_at, file_record.modified_at,
            ),
        )

    children = {}
    for item in save.files:
        children.setdefault(item.relative_path.rpartition("/")[0], []).append(item)
    for relative, files in children.items():
        directory = destination.joinpath(*relative.split("/")) if relative else destination
        _write_index(directory, files)
    return _tree_digest(destination)


def _candidate_card(recovery, card, save, root_index):
    validation = recovery / "validation-card"
    validation.mkdir(mode=0o700)
    (validation / _SUPERBLOCK).write_bytes((card / _SUPERBLOCK).read_bytes())
    shutil.copytree(recovery / "staged-save", validation / save.source_relative_path)
    (validation / _INDEX).write_bytes(root_index)
    staged_inspection = inspect_folder_memory_card(validation)
    candidate = next(
        (item for item in staged_inspection.saves if item.name == save.name), None,
    )
    if candidate is None:
        raise FolderMemoryCardWriteError("Staged save failed native folder-card inspection.")
    return candidate


def _create_operation_directory(card):
    parent = card.parent
    if os.name == "nt":
        backend = _WindowsBackend()
    else:
        backend = _LinuxBackend()
    with backend.open_directory(parent) as parent_handle:
        for _ in range(8):
            name = f".{card.name}-folder-import-{secrets.token_hex(12)}"
            try:
                if os.name == "nt":
                    operation_handle = backend.create_directory_exclusive(
                        parent_handle, name,
                    )
                    operation_identity = backend.identity(operation_handle)
                    operation_handle.close()
                else:
                    os.mkdir(name, mode=0o700, dir_fd=parent_handle.value)
                    os.fsync(parent_handle.value)
                    with backend.open_directory(parent / name) as operation_handle:
                        operation_identity = backend.identity(operation_handle)
                return parent / name, operation_identity
            except FileExistsError:
                continue
    raise FolderMemoryCardWriteError("Could not reserve a unique import recovery directory.")


def _verify_operation_directory(path, identity):
    backend = _WindowsBackend() if os.name == "nt" else _LinuxBackend()
    with backend.open_directory(path) as handle:
        if backend.identity(handle) != identity:
            raise FolderMemoryCardWriteError("Import recovery directory identity changed.")


def _protected_save_matches(before, after):
    return (
        before.card_path == after.card_path
        and before.card_device == after.card_device
        and before.card_inode == after.card_inode
        and before.superblock_sha256 == after.superblock_sha256
        and before.save_name == after.save_name
        and before.source_relative_path == after.source_relative_path
        and before.save_device == after.save_device
        and before.save_inode == after.save_inode
        and before.tree_sha256 == after.tree_sha256
    )


def _validate_index_key_set(index_raw, save_names):
    text = index_raw.decode("ascii", errors="strict")
    headers = {
        match.group(1).casefold()
        for line in text.splitlines()
        if (match := re.fullmatch(
            r"([A-Za-z_$][A-Za-z0-9_.$+-]*):(?:[ ]+(?:#.*)?|)", line
        ))
    }
    return all(name.casefold() in headers for name in save_names)


def _rollback_import_publication(
    card, recovery, save_name, save_digest, published_identity,
    original_index, installed_index, transaction,
):
    backend = _WindowsBackend() if os.name == "nt" else _LinuxBackend()
    with backend.open_directory(card) as card_handle, \
            backend.open_directory(recovery) as recovery_handle:
        if original_index is not None and transaction is not None:
            try:
                transaction.recover()
            except (OSError, FolderCardTransactionError):
                pass
        try:
            current_index = backend.read_file(card_handle, _INDEX)
        except FileNotFoundError:
            current_index = None
        if current_index != original_index:
            if current_index != installed_index:
                raise FolderMemoryCardWriteError(
                    "Root index is externally modified; the published save was retained."
                )
            if original_index is None:
                index_identity = backend.path_identity(card / _INDEX)
                backend.move_noreplace(
                    card / _INDEX, recovery_handle, "root-index-installed",
                    index_identity, hashlib.sha256(installed_index).hexdigest(),
                )
            else:
                rollback_directory = recovery / "index-rollback"
                rollback_directory.mkdir(mode=0o700)
                rollback = FolderCardIndexTransaction(card, rollback_directory)
                rollback.replace_index(
                    original_index, expected_original=installed_index,
                )
        if original_index is not None:
            if backend.read_file(card_handle, _INDEX) != original_index:
                raise FolderMemoryCardWriteError(
                    "Original root index was not restored; save retained for recovery."
                )
        else:
            try:
                backend.read_file(card_handle, _INDEX)
            except FileNotFoundError:
                pass
            else:
                raise FolderMemoryCardWriteError(
                    "Root index could not be returned to its original absent state."
                )
        published_path = card / save_name
        if backend.path_identity(published_path) != published_identity:
            raise FolderMemoryCardWriteError(
                "Published save identity changed; it was retained for manual recovery."
            )
        if _tree_digest(published_path) != save_digest:
            raise FolderMemoryCardWriteError(
                "Published save changed; it was retained for manual recovery."
            )
        backend.move_noreplace(
            published_path, recovery_handle, "staged-save", published_identity,
        )
        backend.flush_directory(card_handle)
        backend.flush_directory(recovery_handle)
        if _tree_digest(recovery / "staged-save") != save_digest:
            raise FolderMemoryCardWriteError(
                "Rolled-back save failed verification; preserve the recovery directory."
            )


def preview_folder_save_import(source_path, card_path, *, progress=None, cancel=None):
    """Validate one extracted folder or supported package for native import."""
    if not callable(progress) and progress is not None:
        raise TypeError("progress must be callable or None.")
    if not callable(cancel) and cancel is not None:
        raise TypeError("cancel must be callable or None.")
    try:
        source = str(Path(source_path).expanduser().absolute())
        card = Path(card_path).expanduser().absolute().resolve(strict=True)
        support, reason = folder_card_write_support(card)
        if not support:
            raise FolderMemoryCardWriteError(reason)
        package_format, source_info = inspect_save_package(source)
        source_identity = source_info.source_identity
        with tempfile.TemporaryDirectory(prefix=".ps2mm-folder-import-") as staging:
            extracted = extract_save_package(
                source, staging, expected_source_identity=source_identity,
            )
            plan = _read_extracted_save(extracted)
            signature = _plan_signature(plan)
            if _cancelled(cancel):
                raise FolderSaveImportCancelled("Import preview cancelled.")
            snapshot = preview_folder_card_backup(
                card, progress=lambda done, total, name: _progress(
                    progress, done, total, f"Validating card: {name}"
                ), cancel=cancel,
            )
            inspection = inspect_folder_memory_card(card)
            save = _build_candidate(plan)
            existing_names = {item.name.casefold() for item in inspection.saves}
            conflicts = (
                (f"Save {save.name!r} already exists; folder-card imports never overwrite.",)
                if save.name.casefold() in existing_names else ()
            )
            if _INDEX_KEY.fullmatch(save.name) is None:
                raise FolderMemoryCardWriteError(
                    "Save directory ID cannot be represented safely in the PCSX2 index."
                )
            root_index_path = card / _INDEX
            try:
                root_index_info = root_index_path.lstat()
            except FileNotFoundError:
                root_index = None
            else:
                if not stat.S_ISREG(root_index_info.st_mode) or root_index_info.st_size > _MAX_INDEX_BYTES:
                    raise FolderMemoryCardWriteError("Root ordering index is invalid or too large.")
                root_index = root_index_path.read_bytes()
                if _index_metadata(root_index_path, root_index_info) is None:
                    raise FolderMemoryCardWriteError(
                        "Root ordering index is unsupported or ambiguous; import was refused."
                    )
            if not conflicts:
                _add_root_index_entry(root_index, save.name)
            for current in inspection.saves:
                current_id = current.source_relative_path
                if root_index is not None and not _validate_index_key_set(
                    root_index, (current_id,)
                ):
                    raise FolderMemoryCardWriteError(
                        "Root ordering index contains unsupported or incomplete save entries."
                    )
            alloc_end = (
                inspection.clusters_per_card - 0x10
                - (inspection.clusters_per_card // 0x100 + 9)
            )
            used_clusters = _validate_allocated_contents(inspection.saves, alloc_end)
            required_clusters = (
                used_clusters if conflicts else _validate_allocated_contents(
                    (*inspection.saves, save), alloc_end,
                )
            )
            available_clusters = (alloc_end // 1000) * 1000 - 2
            _progress(progress, 1, 1, "Validated destination capacity and conflicts")
        protected = tuple(
            folder_save_identity(card, item.name) for item in inspection.saves
        )
        fresh = preview_folder_card_backup(card, cancel=cancel)
        if fresh != snapshot:
            raise FolderMemoryCardWriteError(
                "Destination changed while the import preview was prepared."
            )
        warnings = tuple(source_info.metadata_warnings)
        return FolderSaveImportPreview(
            source_path=source,
            package_format=package_format,
            directory_id=save.name,
            file_count=len(plan.files),
            total_size_bytes=plan.total_size_bytes,
            estimated_size_bytes=max(0, required_clusters - used_clusters) * 1024,
            free_bytes=max(0, available_clusters - used_clusters) * 1024,
            destination_path=str(card),
            destination_snapshot=snapshot,
            source_identity=source_identity,
            plan_signature=signature,
            protected_saves=protected,
            metadata_warnings=warnings,
            conflicts=conflicts,
        )
    except (FolderMemoryCardWriteError, FolderMemoryCardError, MemoryCardError):
        raise
    except (OSError, ValueError, TypeError, FolderCardBackupError) as exc:
        raise FolderMemoryCardWriteError(f"Could not preview folder-card import: {exc}") from exc


def import_folder_save(
    preview: FolderSaveImportPreview, *, progress=None, cancel=None,
):
    """Back up, stage, verify and atomically publish one new folder-card save."""
    if not isinstance(preview, FolderSaveImportPreview):
        raise TypeError("preview must be a FolderSaveImportPreview.")
    if not callable(progress) and progress is not None:
        raise TypeError("progress must be callable or None.")
    if not callable(cancel) and cancel is not None:
        raise TypeError("cancel must be callable or None.")
    if preview.conflicts:
        raise FolderMemoryCardWriteError("; ".join(preview.conflicts))
    card = Path(preview.destination_path)
    source = preview.source_path
    if _cancelled(cancel):
        raise FolderSaveImportCancelled("Import cancelled before any changes.")
    try:
        package_format, source_info = inspect_save_package(source)
        if (
            package_format != preview.package_format
            or source_info.source_identity != preview.source_identity
        ):
            raise FolderMemoryCardWriteError("Save source changed after import preview.")
        recovery, recovery_identity = _create_operation_directory(card)
        _verify_operation_directory(recovery, recovery_identity)
        journal = {
            "format": "ps2mm-folder-save-import",
            "version": 1,
            "status": "prepared",
            "card_path": str(card),
            "save_directory": preview.directory_id,
            "source_path": source,
            "source_format": preview.package_format,
            "source_identity": repr(preview.source_identity),
            "destination_manifest_sha256": preview.destination_snapshot.manifest_sha256,
            "destination_entry_sha256": preview.destination_snapshot.entry_identity_sha256,
            "verified_backup": str(recovery / "verified-backup"),
            "staged_save": str(recovery / "staged-save"),
        }
        backend = _WindowsBackend() if os.name == "nt" else _LinuxBackend()
        with backend.open_directory(recovery) as operation_handle:
            backend.create_exclusive(
                operation_handle, "operation.json",
                json.dumps(journal, sort_keys=True, separators=(",", ":")).encode("utf-8"),
            )
            backend.create_exclusive(operation_handle, "states.jsonl", b"")
            backend.append_record(
                operation_handle, "states.jsonl", b'{"status":"prepared"}\n',
            )
        backup_result = None
        published = False
        published_identity = None
        transaction = None
        try:
            with tempfile.TemporaryDirectory(
                prefix=".ps2mm-folder-import-source-", dir=str(card.parent),
            ) as source_staging:
                extracted = extract_save_package(
                    source, source_staging,
                    expected_source_identity=preview.source_identity,
                )
                plan = _read_extracted_save(extracted)
                if _plan_signature(plan) != preview.plan_signature:
                    raise FolderMemoryCardWriteError("Save contents changed after import preview.")
                if preview_folder_card_backup(card, cancel=cancel) != preview.destination_snapshot:
                    raise FolderMemoryCardWriteError(
                        "Destination card changed after preview; no import was attempted."
                    )
                inspection = inspect_folder_memory_card(card)
                for frozen in preview.protected_saves:
                    current = folder_save_identity(card, frozen.save_name)
                    if not _protected_save_matches(frozen, current):
                        raise FolderMemoryCardWriteError(
                            "An existing destination save changed after preview."
                        )
                if any(
                    item.name.casefold() == preview.directory_id.casefold()
                    for item in inspection.saves
                ):
                    raise FolderMemoryCardWriteError(
                        "Destination save ID became occupied; no save was overwritten."
                    )
                index_path = card / _INDEX
                original_index = index_path.read_bytes() if index_path.exists() else None
                backup_snapshot = preview_folder_card_backup(card, cancel=cancel)
                backup_result = backup_folder_card(
                    card,
                    recovery / "verified-backup",
                    expected_snapshot=backup_snapshot,
                    progress=lambda done, total, name: _progress(
                        progress, done, total, f"Backing up card: {name}"
                    ),
                    cancel=cancel,
                )
                with backend.open_directory(recovery) as operation_handle:
                    backend.append_record(
                        operation_handle, "states.jsonl",
                        b'{"status":"backup_verified"}\n',
                    )
                if preview_folder_card_backup(card, cancel=cancel) != preview.destination_snapshot:
                    raise FolderMemoryCardWriteError(
                        "Destination card changed while its backup was being made."
                    )
                save = _build_candidate(plan)
                candidate_root_index = _add_root_index_entry(original_index, save.name)
                staged_save = recovery / "staged-save"
                save_digest = _materialize_save(
                    plan, save, staged_save, progress=progress, cancel=cancel,
                )
                with backend.open_directory(recovery) as operation_handle:
                    backend.append_record(
                        operation_handle, "states.jsonl",
                        b'{"status":"save_staged"}\n',
                    )
                staged_inspection = inspect_folder_memory_card(card)
                alloc_end = (
                    staged_inspection.clusters_per_card - 0x10
                    - (staged_inspection.clusters_per_card // 0x100 + 9)
                )
                _validate_allocated_contents(
                    (*staged_inspection.saves, save), alloc_end,
                )
                candidate = _candidate_card(recovery, card, save, candidate_root_index)
                if (
                    candidate.name != save.name
                    or candidate.size_bytes != save.size_bytes
                    or len(candidate.files) != len(save.files)
                    or len(candidate.directories) != len(save.directories)
                ):
                    raise FolderMemoryCardWriteError(
                        "Staged save metadata did not pass native folder-card validation."
                    )
                if _tree_digest(staged_save) != save_digest:
                    raise FolderMemoryCardWriteError("Staged save changed before publication.")
                from .memory_card_folder_write import _sync_tree
                _sync_tree(staged_save)
                if _cancelled(cancel):
                    raise FolderSaveImportCancelled(
                        "Import cancelled before the live card transaction."
                    )
                with backend.open_directory(card) as card_handle, \
                        backend.open_directory(recovery) as operation_handle:
                    card_identity = backend.path_identity(card)
                    if os.name == "nt":
                        card_identity = (
                            card_identity[0], int.from_bytes(card_identity[1], "big"),
                        )
                    if card_identity != preview.destination_snapshot.root_identity:
                        raise FolderMemoryCardWriteError(
                            "Destination folder-card identity changed before publication."
                        )
                    if (card / preview.directory_id).exists():
                        raise FolderMemoryCardWriteError(
                            "Destination save ID became occupied; no save was overwritten."
                        )
                    staged_identity = backend.path_identity(staged_save)
                    backend.move_noreplace(
                        staged_save, card_handle, preview.directory_id, staged_identity,
                    )
                    published = True
                    published_identity = backend.path_identity(card / preview.directory_id)
                    backend.flush_directory(card_handle)
                    backend.flush_directory(operation_handle)
                    backend.append_record(
                        operation_handle, "states.jsonl",
                        b'{"status":"save_published"}\n',
                    )
                if _tree_digest(card / preview.directory_id) != save_digest:
                    raise FolderMemoryCardWriteError(
                        "Published save failed content verification; preserve recovery data."
                    )
                if original_index is not None:
                    transaction = FolderCardIndexTransaction(card, recovery)
                    transaction.replace_index(
                        candidate_root_index, expected_original=original_index,
                    )
                else:
                    with backend.open_directory(recovery) as operation_handle, \
                            backend.open_directory(card) as card_handle:
                        staged_index = "root-index-staged"
                        backend.create_exclusive(
                            operation_handle, staged_index, candidate_root_index,
                        )
                        identity = backend.path_identity(recovery / staged_index)
                        backend.move_noreplace(
                            recovery / staged_index, card_handle, _INDEX, identity,
                        )
                        backend.flush_directory(card_handle)
                        backend.flush_directory(operation_handle)
                with backend.open_directory(recovery) as operation_handle:
                    backend.append_record(
                        operation_handle, "states.jsonl",
                        b'{"status":"index_updated"}\n',
                    )
                for frozen in preview.protected_saves:
                    current = folder_save_identity(card, frozen.save_name)
                    if not _protected_save_matches(frozen, current):
                        raise FolderMemoryCardWriteError(
                            "An existing destination save changed during import; "
                            "preserve the backup and recovery journal."
                        )
                verified = inspect_folder_memory_card(card)
                imported = [
                    item for item in verified.saves
                    if item.name == preview.directory_id
                ]
                if len(imported) != 1 or imported[0].size_bytes != save.size_bytes:
                    raise FolderMemoryCardWriteError(
                        "Imported save did not pass final native folder-card verification."
                    )
                if (card / _INDEX).read_bytes() != candidate_root_index:
                    raise FolderMemoryCardWriteError(
                        "Root save ordering index changed during import."
                    )
                with backend.open_directory(recovery) as operation_handle:
                    backend.append_record(
                        operation_handle, "states.jsonl",
                        b'{"status":"verified"}\n',
                    )
                journal["status"] = "verified"
                journal["tree_sha256"] = save_digest
                journal["backup_manifest_sha256"] = backup_result.manifest_sha256
                with backend.open_directory(recovery) as operation_handle:
                    backend.create_exclusive(
                        operation_handle, "result.json",
                        json.dumps(journal, sort_keys=True, separators=(",", ":")).encode(),
                    )
                _progress(progress, 1, 1, "Imported save verified")
                return FolderSaveImportResult(
                    preview.directory_id, str(recovery), backup_result.bundle_path,
                    str(recovery / "result.json"), save_digest,
                )
        except BaseException as exc:
            rollback_error = None
            if published:
                try:
                    _rollback_import_publication(
                        card, recovery, preview.directory_id, save_digest,
                        published_identity, original_index, candidate_root_index,
                        transaction,
                    )
                    with backend.open_directory(recovery) as operation_handle:
                        backend.append_record(
                            operation_handle, "states.jsonl",
                            b'{"status":"rolled_back"}\n',
                        )
                except (OSError, FolderMemoryCardWriteError, FolderCardTransactionError) as rollback_exc:
                    rollback_error = rollback_exc
                    try:
                        with backend.open_directory(recovery) as operation_handle:
                            backend.append_record(
                                operation_handle, "states.jsonl",
                                b'{"status":"rollback_uncertain"}\n',
                            )
                    except (OSError, FolderCardTransactionError):
                        pass
            rollback_status = (
                f" Live save was rolled back; verified backup retained at "
                f"{backup_result.bundle_path}."
                if published and rollback_error is None and backup_result is not None
                else (
                    f" Rollback is uncertain ({rollback_error}); preserve all recovery data."
                    if rollback_error is not None else ""
                )
            )
            if isinstance(exc, (FolderMemoryCardWriteError, FolderMemoryCardError, MemoryCardError)):
                raise FolderMemoryCardWriteError(
                    f"{exc}{rollback_status} Recovery directory retained: {recovery}"
                ) from exc
            if isinstance(exc, FolderCardBackupError):
                raise FolderMemoryCardWriteError(
                    f"{exc} Recovery directory retained: {recovery}"
                ) from exc
            if isinstance(exc, (OSError, ValueError, TypeError, FolderCardTransactionError)):
                raise FolderMemoryCardWriteError(
                    f"Folder-card save import failed: {exc}{rollback_status} "
                    f"Recovery directory retained: {recovery}"
                ) from exc
            raise
    except FolderMemoryCardWriteError:
        raise
    except (FolderCardBackupError, FolderCardTransactionError, OSError, ValueError, TypeError) as exc:
        raise FolderMemoryCardWriteError(f"Folder-card save import failed: {exc}") from exc
