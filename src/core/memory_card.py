"""Memory card utilities for PS2 Mod Manager.

PCSX2 uses PS2 memory card images (.ps2 or .mcd).
The PS2 memory card format has a well-documented layout:
  - Superblock at byte 0 (0x1F4 magic + parameters)
  - Each card is 8 MB = 8388608 bytes for a standard card

This module provides:
  - Listing saves from a memory card image
  - Extracting individual saves
  - Importing saves back into a card image

References:
  https://psx-scene.com/forums/f291/ps2-memcard-format-60806/
  mymc source (open source PS2 memory card manager, GPL-2.0)
"""

import errno
import hashlib
import logging
import os
import shutil
import stat
import struct
import tempfile
from dataclasses import dataclass, field
from pathlib import Path
from typing import List, Optional


# Memory card constants
# The magic string ends with a trailing space — this is part of the official
# PS2 memory card superblock format and is intentional.
MC_SUPERBLOCK_MAGIC = b"Sony PS2 Memory Card Format "  # trailing space is required by spec
MC_PAGE_SIZE = 512
MC_SPARE_SIZE = 16
MC_PAGES_PER_CLUSTER = 2
MC_PAGES_PER_BLOCK = 16
MC_CLUSTERS_PER_CARD = 8192
MC_CARD_SIZE = MC_PAGE_SIZE * MC_PAGES_PER_CLUSTER * MC_CLUSTERS_PER_CARD  # 8 MB

SUPERBLOCK_OFFSET = 0

logger = logging.getLogger(__name__)


@dataclass
class SaveEntry:
    """Represents one save inside a memory card."""
    name: str
    dir_name: str
    size_bytes: int
    files: List[str] = field(default_factory=list)
    icon_data: bytes = b""


@dataclass(frozen=True)
class MemoryCardDirectory:
    """A searched card directory and its discovery status."""
    path: str
    source: str
    status: str
    diagnostic: str = ""


@dataclass
class MemoryCardDiscovery:
    """Non-destructive memory-card image discovery results."""
    cards: List[str] = field(default_factory=list)
    directories: List[MemoryCardDirectory] = field(default_factory=list)


class MemoryCardError(Exception):
    pass


def discover_memcards(config, custom_directories=()) -> MemoryCardDiscovery:
    """Find card images in configured, standard, portable, and custom locations.

    Discovery is non-recursive and read-only. It reports missing or inaccessible
    search roots rather than treating them as empty, and includes recognized
    image extensions even when their card header is invalid so callers can show
    diagnostics for malformed files.
    """
    candidates = []

    def add(path, source):
        if not path:
            return
        try:
            directory = Path(path).expanduser()
            key = os.path.normcase(os.path.abspath(directory))
        except (OSError, TypeError, ValueError):
            return
        for existing, sources in candidates:
            if existing == key:
                sources.append(source)
                return
        candidates.append((key, [source]))

    def add_installation(root, source, *, report_missing):
        try:
            root = Path(root).expanduser()
            if root.is_file():
                root = root.parent
            standard = root / "memcards"
            alternate = root / "MemoryCards"
            if standard.is_dir():
                add(standard, source)
            elif alternate.is_dir():
                add(alternate, source)
            elif report_missing:
                add(standard, source)
        except (OSError, TypeError, ValueError):
            return

    add(getattr(config, "memcards_path", ""), "configured memory-card directory")

    pcsx2_path = getattr(config, "pcsx2_path", "")
    if pcsx2_path:
        try:
            root = Path(pcsx2_path).expanduser()
            if root.name.casefold() in {"memcards", "memorycards"}:
                add(root, "configured PCSX2 card directory")
            else:
                add_installation(
                    root, "configured/portable PCSX2 installation", report_missing=True,
                )
        except OSError:
            pass

    try:
        from src.core.pcsx2_layout import find_pcsx2_config_dirs
        for root in find_pcsx2_config_dirs():
            add_installation(root, "standard PCSX2 installation", report_missing=False)
    except (ImportError, OSError) as exc:
        logger.warning("Could not inspect standard PCSX2 memory-card locations: %s", exc)

    if isinstance(custom_directories, (str, os.PathLike)):
        custom_directories = [custom_directories]
    for directory in custom_directories or ():
        add(directory, "custom directory")

    result = MemoryCardDiscovery()
    seen_cards = set()
    extensions = {".ps2", ".mcd", ".mc2", ".bin"}
    for path, sources in candidates:
        source = ", ".join(dict.fromkeys(sources))
        try:
            with os.scandir(path) as entries:
                for entry in entries:
                    if Path(entry.name).suffix.casefold() not in extensions:
                        continue
                    try:
                        if not entry.is_file():
                            if entry.is_dir(follow_symlinks=False):
                                result.directories.append(MemoryCardDirectory(
                                    entry.path, source, "unsupported",
                                    "Folder-based memory-card candidates are not supported.",
                                ))
                            continue
                    except OSError as exc:
                        result.directories.append(MemoryCardDirectory(
                            path, source, "inaccessible",
                            f"Could not inspect {entry.path}: {exc}",
                        ))
                        continue
                    card = os.path.abspath(entry.path)
                    identity = os.path.normcase(card)
                    if identity not in seen_cards:
                        seen_cards.add(identity)
                        result.cards.append(card)
            result.directories.append(MemoryCardDirectory(path, source, "available"))
        except FileNotFoundError:
            result.directories.append(MemoryCardDirectory(
                path, source, "missing", "Directory does not exist.",
            ))
        except OSError as exc:
            result.directories.append(MemoryCardDirectory(
                path, source, "inaccessible", f"Could not read directory: {exc}",
            ))

    result.cards.sort(key=lambda card: (Path(card).name.casefold(), card.casefold()))
    return result


def _require_absent_path(path: Path) -> None:
    try:
        path.lstat()
    except FileNotFoundError:
        return
    raise FileExistsError(errno.EEXIST, "File already exists", str(path))


def _require_created_regular_path(path: Path, identity: tuple) -> None:
    current = path.lstat()
    if (
        not stat.S_ISREG(current.st_mode)
        or getattr(current, "st_file_attributes", 0)
        & getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x400)
        or (current.st_dev, current.st_ino) != identity
    ):
        raise OSError("Memory card path changed during exclusive creation")


def _sync_directory(path: Path) -> None:
    """Persist directory entries where POSIX directory fsync is supported."""
    if os.name != "posix":
        return
    try:
        fd = os.open(path, os.O_RDONLY | getattr(os, "O_DIRECTORY", 0))
        try:
            os.fsync(fd)
        finally:
            os.close(fd)
    except OSError as exc:
        unsupported = {
            errno.EINVAL,
            getattr(errno, "ENOTSUP", errno.EINVAL),
            getattr(errno, "ENOSYS", errno.EINVAL),
        }
        if exc.errno not in unsupported:
            raise
        logger.warning("Directory sync is not supported for %s: %s", path, exc)


def is_valid_memcard(path: str) -> bool:
    """Return True if the file looks like a PS2 memory card image."""
    try:
        p = Path(path)
        if not p.is_file():
            return False
        size = p.stat().st_size
        if size < MC_PAGE_SIZE:
            return False
        with open(path, "rb") as f:
            magic = f.read(len(MC_SUPERBLOCK_MAGIC))
        return magic == MC_SUPERBLOCK_MAGIC
    except OSError as exc:
        logger.warning("Could not inspect memory card %s: %s", path, exc)
        return False


def list_saves(memcard_path: str) -> List[SaveEntry]:
    """
    Return a list of saves found in a PS2 memory card image.

    This is a best-effort parser that reads the FAT-based directory
    structure.  Full format details: mymc project (GPL-2.0).
    """
    path = Path(memcard_path)
    if not path.is_file():
        logger.warning("Memory card file not found: %s", memcard_path)
        raise MemoryCardError(f"File not found: {memcard_path}")

    saves: List[SaveEntry] = []

    try:
        with open(memcard_path, "rb") as f:
            data = f.read()

        if not data.startswith(MC_SUPERBLOCK_MAGIC):
            logger.warning("Memory card %s has an invalid header", memcard_path)
            raise MemoryCardError("Not a valid PS2 memory card image")

        # Each directory entry starts at a cluster; do a simple scan for
        # directory entries that match the PS2 save dir pattern.
        # Directory entries are 512-byte pages; entry starts with mode flags.
        # Scan the full card (up to MC_CARD_SIZE) so no saves are missed
        # on larger or heavily-used cards.
        ENTRY_SIZE = 512
        for offset in range(0, min(len(data), MC_CARD_SIZE), ENTRY_SIZE):
            chunk = data[offset : offset + ENTRY_SIZE]
            if len(chunk) < 64:
                break
            mode = struct.unpack_from("<H", chunk, 0)[0]
            # 0x8427 = dir entry that is used
            if mode not in (0x8427, 0x8417):
                continue
            # length field
            length = struct.unpack_from("<I", chunk, 4)[0]
            if length == 0:
                continue
            # name at offset 0x40, null-terminated, up to 32 chars
            name_bytes = chunk[0x40:0x60]
            name = name_bytes.split(b"\x00")[0].decode("ascii", errors="replace")
            if not name or len(name) < 3:
                continue
            saves.append(
                SaveEntry(
                    name=name,
                    dir_name=name,
                    size_bytes=length * ENTRY_SIZE,
                )
            )
    except (struct.error, UnicodeDecodeError, OSError) as exc:
        logger.warning("Could not parse memory card %s: %s", memcard_path, exc)
        raise MemoryCardError(f"Failed to parse memory card: {exc}") from exc

    return saves


def export_save(
    memcard_path: str, save_name: str, dest_dir: str, *, overwrite: bool = True,
) -> str:
    """
    Export a save directory from a memory card to *dest_dir*.
    Returns the path of the exported file.

    This creates a raw binary dump of the relevant pages.
    For full compatibility, use mymc (GPL-2.0) as an external tool.
    Set *overwrite* to False to create a new dump without replacing existing files.
    """
    if (
        not isinstance(save_name, str) or not save_name
        or save_name.endswith((".", " "))
        or any(ord(char) < 32 or char in '<>:"/\\|?*' for char in save_name)
        or save_name.split(".")[0].upper() in (
            "CON", "PRN", "AUX", "NUL",
            *(f"COM{i}" for i in range(1, 10)), *(f"LPT{i}" for i in range(1, 10)),
        )
    ):
        raise MemoryCardError("Save directory ID is not a safe export filename")
    dest = Path(dest_dir)
    try:
        dest.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        logger.warning("Could not create export directory %s: %s", dest_dir, exc)
        raise MemoryCardError(f"Export failed: {exc}") from exc
    out_path = dest / f"{save_name}.bin"
    created = False
    created_identity = None

    try:
        if out_path.resolve().parent != dest.resolve():
            raise MemoryCardError("Export path escapes the destination folder")
        if (
            out_path.resolve() == Path(memcard_path).resolve()
            or (out_path.exists() and out_path.samefile(memcard_path))
        ):
            raise MemoryCardError("Cannot export over the source memory card")
        with open(memcard_path, "rb") as f:
            data = f.read()

        start = data.find(save_name.encode("ascii", errors="replace"))
        if start == -1:
            logger.warning("Save %r was not found in memory card %s", save_name, memcard_path)
            raise MemoryCardError(f"Save '{save_name}' not found in card")

        # Align to page boundary and copy 64 KB (rough heuristic)
        page_start = (start // MC_PAGE_SIZE) * MC_PAGE_SIZE
        chunk = data[page_start : page_start + 64 * 1024]

        if not overwrite:
            _require_absent_path(out_path)
        with open(out_path, "wb" if overwrite else "xb") as f:
            created = True
            if not overwrite:
                info = os.fstat(f.fileno())
                created_identity = (info.st_dev, info.st_ino)
                _require_created_regular_path(out_path, created_identity)
            f.write(chunk)

        return str(out_path)
    except (OSError, RuntimeError) as exc:
        logger.warning(
            "Failed to export save %r from memory card %s to %s: %s",
            save_name,
            memcard_path,
            dest_dir,
            exc,
        )
        if created:
            try:
                if overwrite:
                    out_path.unlink(missing_ok=True)
                elif created_identity is not None:
                    current = out_path.lstat()
                    if (
                        (current.st_dev, current.st_ino) == created_identity
                        and not out_path.is_symlink()
                    ):
                        out_path.unlink()
            except FileNotFoundError:
                pass
            except OSError as cleanup_exc:
                logger.warning("Could not remove partial export %s: %s", out_path, cleanup_exc)
        raise MemoryCardError(f"Export failed: {exc}") from exc


def backup_memcard(src_path: str, backup_dir: str) -> str:
    """
    Back up a memory card image by copying it to *backup_dir*.

    The backup filename is derived from the original filename with a
    timestamp suffix and a collision suffix when necessary. Existing files
    (including symlinks) are never replaced.

    Returns the full path to the backup file.
    """
    import shutil
    from datetime import datetime

    src = Path(src_path)
    dest = Path(backup_dir)
    stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    backup_path = None
    created = False
    created_identity = None
    try:
        if not src.is_file():
            raise MemoryCardError(f"Source card not found: {src_path}")
        source_identity = card_file_identity(str(src))
        missing_directories = []
        ancestor = dest
        while not ancestor.exists():
            missing_directories.append(ancestor)
            if ancestor.parent == ancestor:
                break
            ancestor = ancestor.parent
        dest.mkdir(parents=True, exist_ok=True)
        with src.open("rb") as source:
            for attempt in range(10000):
                suffix = f"_{attempt}" if attempt else ""
                backup_path = dest / f"{src.stem}_backup_{stamp}{suffix}{src.suffix}"
                try:
                    _require_absent_path(backup_path)
                    output = backup_path.open("xb")
                except FileExistsError:
                    continue
                created = True
                with output:
                    info = os.fstat(output.fileno())
                    created_identity = (info.st_dev, info.st_ino)
                    _require_created_regular_path(backup_path, created_identity)
                    shutil.copyfileobj(source, output)
                    output.flush()
                    os.fsync(output.fileno())
                shutil.copystat(src, backup_path)
                directories_to_sync = [dest]
                directories_to_sync.extend(directory.parent for directory in missing_directories)
                for directory in dict.fromkeys(directories_to_sync):
                    _sync_directory(directory)
                copies_match = (
                    card_file_identity(str(src)) == source_identity
                    and _card_copies_match(src, backup_path)
                )
                if not copies_match or card_file_identity(str(src)) != source_identity:
                    raise MemoryCardError(
                        "Backup verification failed; unverified backup, do not rely on it: "
                        f"{backup_path}"
                    )
                return str(backup_path)
        raise MemoryCardError("Too many backup filename collisions; choose another folder")
    except OSError as exc:
        logger.warning("Failed to back up memory card %s to %s: %s", src_path, backup_dir, exc)
        if created and created_identity is not None:
            try:
                current = backup_path.lstat()
                if (
                    (current.st_dev, current.st_ino) == created_identity
                    and not backup_path.is_symlink()
                ):
                    backup_path.unlink()
            except FileNotFoundError:
                pass
            except OSError as cleanup_exc:
                logger.warning("Could not remove partial backup %s: %s", backup_path, cleanup_exc)
        raise MemoryCardError(f"Backup failed: {exc}") from exc


def card_file_identity(path: str) -> tuple:
    """Return identity, modification metadata, and a complete content fingerprint."""
    card = Path(path)

    def metadata():
        info = card.stat()
        return (info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns)

    before = metadata()
    digest = hashlib.sha256()
    with card.open("rb") as source:
        for chunk in iter(lambda: source.read(1024 * 1024), b""):
            digest.update(chunk)
    if metadata() != before:
        raise OSError("Memory card changed while its identity was being captured")
    return (*before, digest.digest())


def validate_card_restore(backup_path: str, destination_path: str) -> int:
    """Validate a whole-card restore and return the image size in bytes."""
    try:
        source = Path(backup_path)
        destination = Path(destination_path)
        if not is_valid_memcard(str(source)):
            raise MemoryCardError("Backup is not a readable PS2 memory card image.")
        if not is_valid_memcard(str(destination)):
            raise MemoryCardError("Destination is not a readable PS2 memory card image.")
        if source.samefile(destination):
            raise MemoryCardError("Backup and destination refer to the same file.")
        size = source.stat().st_size
        if size != destination.stat().st_size:
            raise MemoryCardError("Backup and destination card sizes do not match.")
        return size
    except OSError as exc:
        raise MemoryCardError(f"Cannot inspect card images: {exc}") from exc


def _card_copies_match(first: Path, second: Path) -> bool:
    """Compare complete images without loading them into memory."""
    with first.open("rb") as left, second.open("rb") as right:
        while True:
            left_chunk = left.read(1024 * 1024)
            right_chunk = right.read(1024 * 1024)
            if left_chunk != right_chunk:
                return False
            if not left_chunk:
                return True


def restore_memcard(backup_path: str, destination_path: str) -> str:
    """Replace a whole card after backing it up; return the pre-restore backup."""
    recovery_path = ""
    recovery_verified = False
    replacement_complete = False
    temp_path = None
    try:
        destination = Path(destination_path).resolve(strict=True)
        source = Path(backup_path).resolve(strict=True)
        size = validate_card_restore(backup_path, destination_path)
        source_stat = card_file_identity(str(source))
        destination_stat = card_file_identity(str(destination))
        recovery_path = backup_memcard(str(destination), str(destination.parent / "backups"))
        if card_file_identity(str(destination)) != destination_stat:
            raise MemoryCardError("A card image changed during restore; no replacement was attempted.")
        if not _card_copies_match(destination, Path(recovery_path)):
            raise MemoryCardError("Pre-restore backup verification failed; do not rely on this copy.")
        if card_file_identity(str(destination)) != destination_stat:
            raise MemoryCardError("A card image changed during restore; no replacement was attempted.")
        recovery_verified = True
        with source.open("rb") as src:
            with tempfile.NamedTemporaryFile(mode="wb", dir=destination.parent, delete=False) as dst:
                temp_path = Path(dst.name)
                shutil.copyfileobj(src, dst)
                dst.flush()
                os.fsync(dst.fileno())
        if temp_path.stat().st_size != size or not is_valid_memcard(str(temp_path)):
            raise MemoryCardError("Staged backup image is incomplete or invalid.")
        if not _card_copies_match(source, temp_path):
            raise MemoryCardError("Staged card image verification failed; no replacement was attempted.")
        if (card_file_identity(str(source)) != source_stat
                or card_file_identity(str(destination)) != destination_stat):
            raise MemoryCardError("A card image changed during restore; no replacement was attempted.")
        shutil.copystat(destination, temp_path)
        os.replace(temp_path, destination)
        replacement_complete = True
        _sync_directory(destination.parent)
        return recovery_path
    except (OSError, MemoryCardError) as exc:
        if recovery_path:
            label = "Pre-restore backup" if recovery_verified else "Unverified pre-restore backup; do not rely on it"
            recovery = f"\n{label}: {recovery_path}"
        else:
            recovery = ""
        if replacement_complete:
            raise MemoryCardError(
                f"Card restore was applied, but its directory entry could not be confirmed durable: "
                f"{exc}{recovery}"
            ) from exc
        raise MemoryCardError(f"Card restore failed: {exc}{recovery}") from exc
    finally:
        if temp_path is not None:
            try:
                temp_path.unlink(missing_ok=True)
            except OSError as exc:
                logger.warning("Could not remove temporary card restore %s: %s", temp_path, exc)


def import_raw_save(
    src_path: str,
    memcard_path: str,
    save_name: str,
    *,
    expected_destination_identity: Optional[tuple] = None,
) -> bool:
    """
    Write a raw save dump (produced by :func:`export_save`) back into a
    memory card image, overwriting the region that contains *save_name*.

    Returns True if the data was written, False if the save directory
    entry was not found and the data was placed after the used area.

    .. note::
        Full, byte-perfect round-trip injection requires implementing the
        complete PS2 FAT format. This is a best-effort raw-page operation
        that may replace unrelated data, append data, or corrupt the card;
        it does not validate save compatibility. Always back up your memory
        card before using this function.

    If *expected_destination_identity* is provided, the import aborts if the
    destination has changed since that identity was captured.
    Empty dumps, invalid directory IDs, and matches in the first two reserved
    pages are rejected before staging; this is not filesystem validation.
    """
    if (
        not isinstance(save_name, str) or not save_name.strip()
        or len(save_name) > 32 or save_name in (".", "..")
        or any(not 32 <= ord(char) <= 126 or char in "/\\" for char in save_name)
    ):
        raise MemoryCardError("Save directory ID must be 1–32 printable ASCII characters without slashes")

    src = Path(src_path)
    if not src.is_file():
        logger.warning("Source save file not found: %s", src_path)
        raise MemoryCardError(f"Source save file not found: {src_path}")

    mc = Path(memcard_path)
    if not mc.is_file():
        logger.warning("Memory card not found: %s", memcard_path)
        raise MemoryCardError(f"Memory card not found: {memcard_path}")

    try:
        if src.samefile(mc):
            raise MemoryCardError(
                "Source and destination are the same file (or aliases of it)."
            )
    except OSError as exc:
        raise MemoryCardError(f"Could not verify source and destination files: {exc}") from exc

    try:
        destination_identity = card_file_identity(memcard_path)
    except OSError as exc:
        raise MemoryCardError(f"Could not inspect destination memory card: {exc}") from exc
    if (expected_destination_identity is not None
            and destination_identity != expected_destination_identity):
        raise MemoryCardError("Destination memory card changed before save import; no write was attempted.")

    if not is_valid_memcard(memcard_path):
        logger.warning("Destination is not a valid PS2 memory card image: %s", memcard_path)
        raise MemoryCardError("Destination is not a valid PS2 memory card image")

    try:
        if card_file_identity(memcard_path) != destination_identity:
            raise MemoryCardError(
                "Destination memory card changed before save import; no write was attempted."
            )
        with open(src_path, "rb") as f:
            save_data = f.read()

        if not save_data:
            raise MemoryCardError("Source save file is empty; no write was attempted.")

        if card_file_identity(memcard_path) != destination_identity:
            raise MemoryCardError(
                "Destination memory card changed before save import; no write was attempted."
            )
        with open(memcard_path, "r+b") as f:
            card_data = bytearray(f.read())

        # Try to find existing entry to overwrite
        needle = save_name.encode("ascii")
        pos = card_data.find(needle)

        if pos != -1:
            # Align to page boundary and overwrite that region
            page_start = (pos // MC_PAGE_SIZE) * MC_PAGE_SIZE
            if page_start < MC_PAGE_SIZE * MC_PAGES_PER_CLUSTER:
                raise MemoryCardError(
                    "Save directory ID matched the memory card superblock; no write was attempted."
                )
            end = page_start + len(save_data)
            if end > len(card_data):
                raise MemoryCardError(
                    "Not enough space in memory card for this save"
                )
            card_data[page_start:end] = save_data
            found = True
        else:
            # Append to the end of the used area.
            # Scan backward to find the last non-zero byte, but stop at the
            # beginning of the card to avoid missing superblock-only data.
            used_end = MC_PAGE_SIZE * 2   # default: just after superblock
            for i in range(len(card_data) - 1, 0, -1):
                if card_data[i] != 0:
                    used_end = ((i // MC_PAGE_SIZE) + 2) * MC_PAGE_SIZE
                    break
            if used_end + len(save_data) > len(card_data):
                raise MemoryCardError(
                    "Not enough space in memory card for this save"
                )
            card_data[used_end : used_end + len(save_data)] = save_data
            found = False

        fd, staged_path = tempfile.mkstemp(
            dir=str(Path(memcard_path).parent),
            prefix=f".{Path(memcard_path).name}.",
            suffix=".tmp",
        )
        try:
            with os.fdopen(fd, "wb") as f:
                f.write(card_data)
                f.flush()
                os.fsync(f.fileno())
            shutil.copystat(memcard_path, staged_path)
            if card_file_identity(memcard_path) != destination_identity:
                raise MemoryCardError(
                    "Destination memory card changed while save was being staged; "
                    "no write was attempted."
                )
            os.replace(staged_path, memcard_path)
        except BaseException:
            try:
                os.unlink(staged_path)
            except OSError as cleanup_exc:
                logger.warning("Could not remove staged memory card %s: %s", staged_path, cleanup_exc)
            raise

        return found
    except OSError as exc:
        logger.warning("Failed to import save %s into memory card %s: %s", src_path, memcard_path, exc)
        raise MemoryCardError(f"Import failed: {exc}") from exc


def copy_save_between_cards(
    src_card: str,
    save_name: str,
    dest_card: str,
    temp_dir: str,
    *,
    expected_destination_identity: Optional[tuple] = None,
) -> bool:
    """
    Copy a save from *src_card* to *dest_card*.

    Internally:
    1. Exports the save into a private temporary directory under *temp_dir*.
    2. Imports it into the destination card.

    If *expected_destination_identity* is provided, it is checked before
    exporting and passed through to the import.

    Returns True if the save was found and written to the destination.
    Raises :class:`MemoryCardError` on any failure.
    """
    source = Path(src_card)
    destination = Path(dest_card)
    if expected_destination_identity is not None:
        try:
            if card_file_identity(str(destination)) != expected_destination_identity:
                raise MemoryCardError(
                    "Destination memory card changed before save copy; no write was attempted."
                )
        except OSError as exc:
            raise MemoryCardError(f"Could not inspect destination memory card: {exc}") from exc
    if source.is_file() and destination.is_file():
        try:
            if source.samefile(destination):
                raise MemoryCardError(
                    "Source and destination cards are the same file (or aliases of it)."
                )
        except OSError as exc:
            raise MemoryCardError(
                f"Could not verify source and destination cards: {exc}"
            ) from exc

    tmp = Path(temp_dir)
    try:
        tmp.mkdir(parents=True, exist_ok=True)
        work_dir = Path(tempfile.mkdtemp(prefix=".memcard-copy-", dir=str(tmp)))
    except OSError as exc:
        logger.warning("Could not create temporary directory for save copy %s: %s", temp_dir, exc)
        raise MemoryCardError(f"Copy failed: {exc}") from exc

    try:
        export_path = export_save(src_card, save_name, str(work_dir), overwrite=False)
        return import_raw_save(
            export_path,
            dest_card,
            save_name,
            expected_destination_identity=expected_destination_identity,
        )
    finally:
        try:
            shutil.rmtree(work_dir)
        except OSError as exc:
            logger.warning("Could not remove temporary save copy directory %s: %s", work_dir, exc)


def list_memcard_files(memcards_dir: str) -> List[str]:
    """Return paths to all recognised PS2 memory card files in *memcards_dir*.

    Supported extensions: .ps2, .mcd, .mc2, .bin (PCSX2 also uses .bin).
    """
    result = []
    d = Path(memcards_dir)
    if not d.is_dir():
        return result
    try:
        for p in sorted(d.iterdir()):
            if p.suffix.lower() in (".ps2", ".mcd", ".mc2", ".bin"):
                result.append(str(p))
    except OSError as exc:
        logger.warning("Could not list memory card files under %s: %s", memcards_dir, exc)
    return result


def create_memcard(dest_path: str, size_mb: int = 8) -> str:
    """
    Exclusively create a blank image placeholder at *dest_path*.

    The file is zeroed-out except for the superblock magic at byte 0,
    and does not contain a validated PS2 filesystem. Format the image in
    PCSX2 before relying on it for saves.

    Existing links are rejected before opening, and the opened path is
    checked before writing. On systems whose exclusive open follows a
    concurrently substituted dangling link, an empty target can still be
    created before that substitution is detected.

    Args:
        dest_path: Full path including filename (e.g. ~/memcards/Slot1.ps2).
        size_mb:   Card size in megabytes.  8 MB is the standard PS2 card size.
                   Must be between 1 and 64 (inclusive).

    Returns:
        The absolute path of the created file.
    """
    if isinstance(size_mb, bool) or not isinstance(size_mb, int) or size_mb < 1 or size_mb > 64:
        logger.warning("Invalid memory card size requested for %s: %s MB", dest_path, size_mb)
        raise MemoryCardError(
            f"Invalid memory card size: {size_mb} MB. "
            "Valid range is 1–64 MB (standard PS2 card is 8 MB)."
        )

    dest = Path(dest_path).absolute()
    try:
        dest.parent.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        logger.warning("Could not create memory card directory %s: %s", dest.parent, exc)
        raise MemoryCardError(f"Failed to create memory card: {exc}") from exc

    total_bytes = size_mb * 1024 * 1024
    created_identity = None
    complete = False
    try:
        # Windows exclusive opens can follow an existing dangling symlink.
        _require_absent_path(dest)
        with open(dest, "xb") as f:
            info = os.fstat(f.fileno())
            created_identity = (info.st_dev, info.st_ino)
            _require_created_regular_path(dest, created_identity)
            # Write superblock magic followed by zeroes
            f.write(MC_SUPERBLOCK_MAGIC)
            remaining = total_bytes - len(MC_SUPERBLOCK_MAGIC)
            # Write in 64 KB chunks to avoid allocating the whole card at once
            chunk = b"\x00" * 65536
            while remaining > 0:
                to_write = min(remaining, 65536)
                f.write(chunk[:to_write])
                remaining -= to_write
            f.flush()
            os.fsync(f.fileno())
        complete = True
        _sync_directory(dest.parent)
    except BaseException as exc:
        if isinstance(exc, FileExistsError) and created_identity is None:
            raise MemoryCardError(f"File already exists: {dest_path}") from exc
        if complete and isinstance(exc, OSError):
            logger.warning("Failed to sync memory card directory for %s: %s", dest_path, exc)
            raise MemoryCardError(
                f"Memory card was created at {dest_path}, but its directory entry "
                f"could not be confirmed durable: {exc}. Inspect the file before retrying."
            ) from exc
        if created_identity is not None and not complete:
            try:
                current = dest.lstat()
                if (current.st_dev, current.st_ino) == created_identity and not dest.is_symlink():
                    dest.unlink()
            except FileNotFoundError:
                pass
            except OSError as cleanup_exc:
                logger.warning("Could not remove partially created memory card %s: %s", dest, cleanup_exc)
        if isinstance(exc, OSError):
            logger.warning("Failed to create memory card %s: %s", dest_path, exc)
            raise MemoryCardError(f"Failed to create memory card: {exc}") from exc
        raise

    return str(dest)
