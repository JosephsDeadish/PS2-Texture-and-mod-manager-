"""PS2 memory-card filesystem inspection.

The backend wraps the pinned, pure-Python mymc-py filesystem implementation.
Inspection is read-only. Experimental staged save writes are orchestrated in
``memory_card`` and remain unverified for independent interoperability.
"""

from contextlib import nullcontext, redirect_stdout
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from io import StringIO
from pathlib import Path


class MemoryCardBackendError(Exception):
    """The card is unsupported, damaged, or could not be inspected safely."""


@dataclass(frozen=True)
class MemoryCardFile:
    name: str
    relative_path: str
    size_bytes: int
    attributes: int
    mode: int
    created_at: datetime | None
    modified_at: datetime | None


@dataclass(frozen=True)
class MemoryCardSave:
    name: str
    dir_name: str
    size_bytes: int
    created_at: datetime | None
    modified_at: datetime | None
    attributes: int
    mode: int
    files: tuple[MemoryCardFile, ...] = ()
    directories: tuple["MemoryCardDirectoryEntry", ...] = ()


@dataclass(frozen=True)
class MemoryCardDirectoryEntry:
    relative_path: str
    attributes: int
    mode: int
    created_at: datetime | None
    modified_at: datetime | None


@dataclass(frozen=True)
class MemoryCardInspection:
    path: str
    format_name: str
    physical_capacity_bytes: int
    allocatable_capacity_bytes: int
    used_bytes: int
    free_bytes: int
    page_size: int
    spare_size: int
    pages_per_cluster: int
    clusters_per_card: int
    ecc_pages_checked: int
    ecc_corrected_pages: int
    filesystem_valid: bool
    saves: tuple[MemoryCardSave, ...] = field(default_factory=tuple)
    diagnostics: tuple[str, ...] = field(default_factory=tuple)


def _decode_name(value):
    if isinstance(value, bytes):
        return value.decode("latin-1")
    if isinstance(value, str):
        return value
    raise MemoryCardBackendError("Filesystem directory contains an invalid name.")


def _entry_time(value):
    if not value or len(value) < 6 or not any(value):
        return None
    try:
        seconds, minutes, hours, day, month, year = value[:6]
        return datetime(
            year, month, day, hours, minutes, seconds,
            tzinfo=timezone(timedelta(hours=9)),
        ).astimezone(timezone.utc)
    except (TypeError, ValueError, OverflowError):
        return None


def _safe_component(name):
    if not name or name in (".", "..") or "/" in name or "\x00" in name:
        raise MemoryCardBackendError(
            "Filesystem contains an invalid directory or file name."
        )
    return name.encode("latin-1")


def _list_directory(mc, path, save_name, *, depth=0, directories=None):
    from mymc_py.ps2mc_dir import DF_EXISTS, mode_is_dir

    if directories is None:
        directories = []
    if depth > 32:
        raise MemoryCardBackendError("Save directory nesting exceeds the safe inspection limit.")

    directory = mc.dir_open(path)
    files = []
    try:
        for index in range(2, len(directory)):
            entry = directory[index]
            mode = entry[0]
            if not mode & DF_EXISTS:
                continue
            name = _decode_name(entry[8])
            component = _safe_component(name)
            child_path = path.rstrip(b"/") + b"/" + component
            if mode_is_dir(mode):
                directories.append(MemoryCardDirectoryEntry(
                    relative_path=child_path.decode("latin-1").lstrip("/"),
                    attributes=int(entry[7]),
                    mode=int(mode),
                    created_at=_entry_time(entry[3]),
                    modified_at=_entry_time(entry[6]),
                ))
                files.extend(
                    _list_directory(
                        mc, child_path, save_name, depth=depth + 1,
                        directories=directories,
                    )
                )
                continue
            modified = _entry_time(entry[6])
            relative_path = child_path.decode("latin-1").lstrip("/")
            files.append(MemoryCardFile(
                name=name,
                relative_path=relative_path,
                size_bytes=int(entry[2]),
                attributes=int(entry[7]),
                mode=int(mode),
                created_at=_entry_time(entry[3]),
                modified_at=modified,
            ))
            if len(files) > 10000:
                raise MemoryCardBackendError(
                    "Save contains too many files for safe inspection."
                )
    finally:
        directory.close()
    return files


def inspect_memory_card(path, *, stream=None) -> MemoryCardInspection:
    """Validate and inspect a standard 512-byte-page PS2 card without writes.

    This checks declared geometry and exact image length, every ECC page when
    present, and the backend filesystem chain check before exposing saves.
    Correctable ECC errors are reported as damage rather than silently repaired.
    """
    try:
        from mymc_py.ps2mc import ecc_error, ps2mc
        from mymc_py.ps2mc_ecc import (
            ECC_CHECK_CORRECTED,
            ECC_CHECK_FAILED,
            ecc_check_page,
        )
        from mymc_py.ps2mc_dir import DF_EXISTS, mode_is_dir
    except ImportError as exc:
        raise MemoryCardBackendError(
            "The PS2 filesystem backend is unavailable; reinstall the application."
        ) from exc

    card_path = Path(path)
    try:
        if not card_path.is_file():
            raise MemoryCardBackendError("Memory card image does not exist.")
        file_size = card_path.stat().st_size
        standard_sizes = {
            8 * 1024 * 1024,
            16 * 1024 * 1024,
            32 * 1024 * 1024,
            64 * 1024 * 1024,
        }
        possible_sizes = set()
        for capacity in standard_sizes:
            pages = capacity // 512
            possible_sizes.add(capacity)
            possible_sizes.add(capacity + pages * 16)
        if file_size not in possible_sizes:
            raise MemoryCardBackendError(
                "Image length is not a standard PCSX2-supported 8/16/32/64 MiB PS2 card layout."
            )
        with (card_path.open("rb") if stream is None else nullcontext(stream)) as stream:
            stream.seek(0)
            try:
                mc = ps2mc(stream, ignore_ecc=False)
            except Exception as exc:
                raise MemoryCardBackendError(
                    f"Could not open the PS2 filesystem: {exc}"
                ) from exc

            try:
                if (
                    mc.page_size != 512
                    or mc.pages_per_cluster != 2
                    or mc.pages_per_erase_block != 16
                    or mc.clusters_per_card not in (8192, 16384, 32768, 65536)
                ):
                    raise MemoryCardBackendError(
                        "Unsupported PS2 card geometry; only standard 8/16/32/64 MiB "
                        "512-byte-page layouts are inspected."
                    )

                erase_blocks = (
                    mc.clusters_per_card * mc.pages_per_cluster
                    // mc.pages_per_erase_block
                )
                if (
                    not 0 <= mc.good_block1 < erase_blocks
                    or not 0 <= mc.good_block2 < erase_blocks
                    or mc.good_block1 == mc.good_block2
                    or not 0 <= mc.allocatable_cluster_offset < mc.clusters_per_card
                    or not 1 <= mc.allocatable_cluster_end <= mc.clusters_per_card
                    or mc.allocatable_cluster_offset + mc.allocatable_cluster_end
                    > mc.clusters_per_card
                    or not 0 <= mc.rootdir_fat_cluster < mc.allocatable_cluster_end
                    or not 1 <= mc.allocatable_cluster_limit
                    or mc.allocatable_cluster_end > mc.allocatable_cluster_limit
                ):
                    raise MemoryCardBackendError(
                        "Filesystem allocation geometry is outside the declared card."
                    )

                fat_entries_per_cluster = mc.entries_per_cluster
                required_indirect_fats = (
                    (mc.allocatable_cluster_end - 1)
                    // (fat_entries_per_cluster * fat_entries_per_cluster)
                    + 1
                )
                if (
                    required_indirect_fats > len(mc.indirect_fat_cluster_list)
                    or any(
                        not 0 <= cluster < mc.clusters_per_card
                        for cluster in mc.indirect_fat_cluster_list[
                            :required_indirect_fats
                        ]
                    )
                ):
                    raise MemoryCardBackendError(
                        "Filesystem allocation table points outside the card."
                    )

                pages = mc.clusters_per_card * mc.pages_per_cluster
                data_capacity = pages * mc.page_size
                ecc_spare_size = (mc.page_size + 127) // 128 * 4
                ecc_image_size = pages * (mc.page_size + ecc_spare_size)
                if file_size == data_capacity:
                    if mc.raw_page_size != mc.page_size:
                        raise MemoryCardBackendError(
                            "Card geometry conflicts with the image's no-ECC length."
                        )
                    spare_size = 0
                    format_name = "PS2 raw image (no spare/ECC)"
                elif file_size == ecc_image_size:
                    if mc.raw_page_size != mc.page_size + ecc_spare_size:
                        raise MemoryCardBackendError(
                            "ECC validation failed on the first page or the image layout "
                            "does not match the declared geometry."
                        )
                    spare_size = ecc_spare_size
                    format_name = "PS2 raw image (512-byte pages + ECC spare)"
                else:
                    raise MemoryCardBackendError(
                        "Image length does not match the declared standard 8/16/32/64 MiB "
                        "card geometry."
                    )

                corrected_pages = 0
                if spare_size:
                    for page_index in range(pages):
                        stream.seek(page_index * (mc.page_size + spare_size))
                        data = stream.read(mc.page_size)
                        spare = stream.read(spare_size)
                        if len(data) != mc.page_size or len(spare) != spare_size:
                            raise MemoryCardBackendError(
                                f"Card ended while checking ECC page {page_index}."
                            )
                        if data == b"\xff" * mc.page_size and spare == b"\xff" * spare_size:
                            continue
                        status, _checked_data, _checked_spare = ecc_check_page(data, spare)
                        if status == ECC_CHECK_FAILED:
                            raise MemoryCardBackendError(
                                f"Unrecoverable ECC error on page {page_index}."
                            )
                        if status == ECC_CHECK_CORRECTED:
                            corrected_pages += 1
                    if corrected_pages:
                        raise MemoryCardBackendError(
                            f"{corrected_pages} page(s) contain correctable ECC damage; "
                            "inspection stops without changing the card."
                        )

                output = StringIO()
                try:
                    with redirect_stdout(output):
                        filesystem_valid = bool(mc.check())
                except Exception as exc:
                    raise MemoryCardBackendError(
                        f"Filesystem integrity check failed: {exc}"
                    ) from exc
                if not filesystem_valid:
                    details = output.getvalue().strip()
                    raise MemoryCardBackendError(
                        "Filesystem integrity check found invalid chains or lost "
                        f"clusters{': ' + details if details else '.'}"
                    )

                root = mc.dir_open(b"/")
                saves = []
                try:
                    for index in range(2, len(root)):
                        entry = root[index]
                        mode = entry[0]
                        if not mode & DF_EXISTS or not mode_is_dir(mode):
                            continue
                        name = _decode_name(entry[8])
                        component = _safe_component(name)
                        save_path = b"/" + component
                        directories = []
                        files = _list_directory(
                            mc, save_path, name, directories=directories,
                        )
                        saves.append(MemoryCardSave(
                            name=name,
                            dir_name=name,
                            size_bytes=sum(file.size_bytes for file in files),
                            created_at=_entry_time(entry[3]),
                            modified_at=_entry_time(entry[6]),
                            attributes=int(entry[7]),
                            mode=int(mode),
                            files=tuple(files),
                            directories=tuple(directories),
                        ))
                        if len(saves) > 4096:
                            raise MemoryCardBackendError(
                                "Card contains too many save directories for safe inspection."
                            )
                finally:
                    root.close()

                allocatable = int(mc.get_allocatable_space())
                free = int(mc.get_free_space())
                if free < 0 or free > allocatable:
                    raise MemoryCardBackendError(
                        "Filesystem space accounting is outside the declared allocation range."
                    )
                return MemoryCardInspection(
                    path=str(card_path.resolve()),
                    format_name=format_name,
                    physical_capacity_bytes=data_capacity,
                    allocatable_capacity_bytes=allocatable,
                    used_bytes=allocatable - free,
                    free_bytes=free,
                    page_size=mc.page_size,
                    spare_size=spare_size,
                    pages_per_cluster=mc.pages_per_cluster,
                    clusters_per_card=mc.clusters_per_card,
                    ecc_pages_checked=pages if spare_size else 0,
                    ecc_corrected_pages=corrected_pages,
                    filesystem_valid=True,
                    saves=tuple(saves),
                    diagnostics=(),
                )
            finally:
                mc.close()
    except MemoryCardBackendError:
        raise
    except (OSError, ValueError, TypeError, OverflowError, ecc_error) as exc:
        raise MemoryCardBackendError(f"Could not inspect memory card: {exc}") from exc
