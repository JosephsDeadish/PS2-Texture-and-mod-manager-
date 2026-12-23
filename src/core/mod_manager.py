"""Mod database and management logic for PS2 Mod Manager."""

import hashlib
import binascii
import json
import logging
import os
import re
import shutil
import stat
import struct
import tempfile
import uuid
import zlib
from copy import deepcopy
from pathlib import Path, PureWindowsPath
from typing import Dict, List, Optional, Tuple

import src.core.config_manager as _cfg
from src.core.archive import _safe_name, extract_archive, is_archive
from src.models.mod import ConflictInfo, ModInfo, ModStatus, ModType

logger = logging.getLogger(__name__)

def _preserve_corrupt_database(path: Path) -> Path:
    suffix = 0
    while True:
        extra = "" if suffix == 0 else f".{suffix}"
        backup = path.with_name(f"{path.name}.recovery{extra}")
        try:
            with path.open("rb") as source, backup.open("xb") as destination:
                shutil.copyfileobj(source, destination)
                destination.flush()
                os.fsync(destination.fileno())
            logger.warning("Preserved incomplete mod database as %s", backup)
            return backup
        except FileExistsError:
            suffix += 1
        except OSError:
            try:
                backup.unlink(missing_ok=True)
            except OSError:
                pass
            raise


# ---------------------------------------------------------------------------
# Texture pack folder-structure helpers
# ---------------------------------------------------------------------------

#: Matches a PS2 disc serial in any valid form, e.g. SLUS-20062, SLES-54053,
#: SCUS-97131 (2-4 uppercase letters, dash, 3-5 digits).
_PS2_SERIAL_RE = re.compile(r'^[A-Z]{2,4}-\d{3,5}$', re.IGNORECASE)


def _folder_has_serial_structure(folder: Path) -> bool:
    """Return whether a direct child has a serial name; log inspection errors."""
    try:
        return any(
            child.is_dir() and _PS2_SERIAL_RE.match(child.name) is not None
            for child in folder.iterdir()
        )
    except OSError as exc:
        logger.warning("Could not inspect folder structure for %s: %s", folder, exc)
        return False


def _is_junction(path: Path) -> bool:
    """Detect junctions across supported Python versions, including Python 3.10."""
    try:
        info = path.lstat()
    except FileNotFoundError:
        return False
    reparse_flag = getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x400)
    if getattr(info, "st_file_attributes", 0) & reparse_flag:
        return True
    is_junction = getattr(path, "is_junction", None)
    return bool(is_junction and is_junction())


def _validate_import_tree(folder: Path) -> None:
    """Reject links, special files, and Windows-equivalent sibling names."""
    if folder.is_symlink() or _is_junction(folder):
        raise ValueError(f"Folder imports cannot contain symlink or junction roots: {folder}")

    pending = [folder]
    while pending:
        parent = pending.pop()
        names = set()
        with os.scandir(parent) as entries:
            for entry in entries:
                path = parent / entry.name
                info = entry.stat(follow_symlinks=False)
                folded_name = entry.name.casefold()
                if not _safe_name(entry.name):
                    raise ValueError(f"Folder import contains an unsafe Windows path name: {path}")
                if folded_name in names:
                    raise ValueError(
                        f"Folder import contains Windows case-insensitive name collisions in {parent}"
                    )
                names.add(folded_name)
                reparse_flag = getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x400)
                if (
                    entry.is_symlink()
                    or stat.S_ISLNK(info.st_mode)
                    or getattr(info, "st_file_attributes", 0) & reparse_flag
                ):
                    raise ValueError(f"Folder imports cannot contain symlinks or junctions: {path}")
                if stat.S_ISDIR(info.st_mode):
                    pending.append(path)
                elif not stat.S_ISREG(info.st_mode):
                    raise ValueError(f"Folder imports cannot contain special files: {path}")


def _is_supplementary_texture_file(path: Path) -> bool:
    """Keep author documentation and previews alongside a normalized pack."""
    name = path.name.casefold()
    stem = path.stem.casefold()
    return (
        stem.startswith((
            "readme", "license", "licence", "changelog", "credits", "notice",
            "preview", "thumbnail", "cover", "screenshot", "sample",
        ))
        or name in {"authors", "authors.txt", "manifest.txt"}
        or path.suffix.casefold() in {
            ".txt", ".md", ".rst", ".rtf", ".pdf", ".nfo", ".url", ".html",
            ".htm", ".json", ".xml", ".ini", ".cfg",
        }
    )


def _texture_children(folder: Path) -> Optional[List[Path]]:
    try:
        return sorted(folder.iterdir(), key=lambda item: (item.name.casefold(), item.name))
    except OSError as exc:
        logger.warning("Could not inspect texture pack contents in %s: %s", folder, exc)
        return None


class _TextureNormalizationUncertainError(RuntimeError):
    """Signals a normalization failure whose rollback did not fully complete."""


def _apply_texture_move_plan(root: Path, moves: List[Tuple[Path, Path]]) -> None:
    """Apply a fully validated move plan, rolling it back on any interruption."""
    destinations = set()
    directories_to_create = set()
    child_indexes = {}

    def child_index(directory: Path):
        if directory not in child_indexes:
            child_indexes[directory] = {
                child.name.casefold(): child
                for child in directory.iterdir()
            }
        return child_indexes[directory]

    for source, destination in moves:
        source.relative_to(root)
        relative_destination = destination.relative_to(root)
        key = relative_destination.as_posix().casefold()
        if key in destinations:
            raise ValueError(f"Texture pack items have duplicate destinations: {destination}")
        destinations.add(key)
        if not (source.exists() or source.is_symlink()):
            raise FileNotFoundError(f"Texture normalization source disappeared: {source}")
        if destination.exists() or destination.is_symlink():
            raise FileExistsError(f"Texture normalization destination already exists: {destination}")

        parent = destination.parent
        while parent != root:
            if parent.exists() or parent.is_symlink():
                if parent.is_symlink() or _is_junction(parent) or not parent.is_dir():
                    raise ValueError(f"Unsafe texture normalization destination: {parent}")
                break
            directories_to_create.add(parent)
            parent = parent.parent
        if parent != root and not parent.resolve().is_relative_to(root.resolve()):
            raise ValueError(f"Texture normalization destination escapes staging: {destination}")

        # Compare every existing path component case-insensitively. This also
        # protects imports prepared on Linux for later use on Windows.
        current = root
        for component in relative_destination.parts:
            if not current.is_dir():
                break
            matching = child_index(current).get(component.casefold())
            if matching is not None:
                if matching.name != component:
                    raise ValueError(
                        f"Texture normalization destination collides on Windows: {matching}"
                    )
                current = matching
            else:
                break

    created = []
    try:
        for directory in sorted(directories_to_create, key=lambda path: len(path.parts)):
            directory.mkdir(exist_ok=False)
            created.append(directory)
        for source, destination in moves:
            if destination.exists() or destination.is_symlink() or _is_junction(destination):
                raise FileExistsError(
                    f"Texture normalization destination appeared during import: {destination}"
                )
            shutil.move(str(source), str(destination))
    except BaseException as exc:
        rollback_errors = []
        for source, destination in reversed(moves):
            try:
                source_exists = source.exists() or source.is_symlink()
                destination_exists = destination.exists() or destination.is_symlink()
                if destination_exists and not source_exists:
                    shutil.move(str(destination), str(source))
                elif destination_exists and source_exists:
                    raise OSError("both original and destination exist after a failed move")
            except BaseException as rollback_exc:
                rollback_errors.append(f"{destination} -> {source}: {rollback_exc}")
        for directory in reversed(created):
            try:
                directory.rmdir()
            except OSError:
                if directory.exists():
                    rollback_errors.append(f"could not remove {directory}")
        if rollback_errors:
            raise _TextureNormalizationUncertainError(
                f"Texture normalization failed ({exc}); rollback incomplete: "
                + "; ".join(rollback_errors)
            ) from exc
        raise


def _atomic_json_write(path: Path, data) -> None:
    """Write *data* as JSON to *path* atomically.

    Writes to a sibling temporary file first, then replaces the target using
    :func:`os.replace` which is atomic on POSIX and best-effort on Windows.
    If writing fails the temporary file is removed and the exception is
    re-raised, leaving the original file intact.
    """
    fd, tmp_path = tempfile.mkstemp(dir=path.parent, suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(data, fh, indent=2)
        os.replace(tmp_path, str(path))
    except BaseException:
        try:
            os.unlink(tmp_path)
        except OSError as exc:
            logger.warning("Could not remove temporary mod database file %s: %s", tmp_path, exc)
        raise


def _atomic_copy_file(source: Path, destination: Path, *, validate_png: bool = False) -> None:
    source_size = Path(source).stat().st_size
    available = shutil.disk_usage(destination.parent).free
    if available < source_size + 1024 * 1024:
        raise OSError(
            "Insufficient disk space to stage deployment file: "
            f"approximately {source_size + 1024 * 1024} bytes required, "
            f"{available} bytes available."
        )
    fd, temporary = tempfile.mkstemp(dir=destination.parent, suffix=".tmp")
    os.close(fd)
    try:
        shutil.copy2(source, temporary)
        if validate_png:
            invalid_png = _validate_png(Path(temporary))
            if invalid_png:
                raise ValueError(invalid_png)
        os.replace(temporary, destination)
    finally:
        try:
            Path(temporary).unlink(missing_ok=True)
        except OSError as exc:
            logger.warning("Could not remove temporary deployment file %s: %s", temporary, exc)


def _validate_png(source: Path) -> Optional[str]:
    """Return a reason when *source* is not a structurally valid PNG."""
    try:
        with source.open("rb") as image_file:
            if image_file.read(8) != b"\x89PNG\r\n\x1a\n":
                return "invalid PNG signature"
            saw_ihdr = saw_idat = saw_iend = idat_ended = False
            decompressor = None
            decoded_size = 0
            expected_decoded_size = 0
            max_decoded_size = 512 * 1024 * 1024
            while not saw_iend:
                header = image_file.read(8)
                if len(header) != 8:
                    return "truncated PNG chunk header"
                length, chunk_type = struct.unpack(">I4s", header)
                if (
                    not all(65 <= byte <= 90 or 97 <= byte <= 122 for byte in chunk_type)
                    or (chunk_type[2] & 0x20)
                ):
                    return "invalid PNG chunk type"
                if not saw_ihdr and (chunk_type != b"IHDR" or length != 13):
                    return "missing or invalid PNG header"
                if chunk_type[0] & 0x20 == 0 and chunk_type not in (
                    b"IHDR", b"PLTE", b"IDAT", b"IEND",
                ):
                    return "unknown critical PNG chunk"
                if chunk_type == b"IHDR":
                    if saw_ihdr or length != 13:
                        return "invalid PNG header"
                elif not saw_ihdr:
                    return "PNG header must be the first chunk"
                if chunk_type == b"IDAT":
                    if idat_ended:
                        return "PNG image data chunks are not consecutive"
                    saw_idat = True
                    if decompressor is None:
                        decompressor = zlib.decompressobj()
                elif saw_idat and chunk_type != b"IEND":
                    idat_ended = True
                if chunk_type == b"IEND" and (length != 0 or not saw_idat):
                    return "invalid PNG end chunk"

                crc = binascii.crc32(chunk_type)
                chunk_data = bytearray() if chunk_type == b"IHDR" else None
                remaining = length
                while remaining:
                    block = image_file.read(min(remaining, 64 * 1024))
                    if not block:
                        return "truncated PNG chunk data"
                    crc = binascii.crc32(block, crc)
                    if chunk_data is not None:
                        chunk_data.extend(block)
                    if chunk_type == b"IDAT":
                        pending = block
                        while True:
                            decoded = decompressor.decompress(pending, 1024 * 1024)
                            decoded_size += len(decoded)
                            if decoded_size > max_decoded_size:
                                return "PNG image exceeds the safe decode size limit"
                            if decompressor.unused_data:
                                return "unexpected data after PNG image stream"
                            pending = decompressor.unconsumed_tail
                            if pending:
                                if not decoded:
                                    return "invalid PNG compressed image data"
                                continue
                            if len(decoded) == 1024 * 1024:
                                pending = b""
                                continue
                            break
                    remaining -= len(block)
                stored_crc = image_file.read(4)
                if len(stored_crc) != 4 or struct.unpack(">I", stored_crc)[0] != crc & 0xFFFFFFFF:
                    return "invalid PNG chunk checksum"
                if chunk_type == b"IHDR":
                    width, height, bit_depth, color_type, compression, filtering, interlace = struct.unpack(
                        ">IIBBBBB", chunk_data,
                    )
                    if (
                        not width or not height or width > 0x7FFFFFFF or height > 0x7FFFFFFF
                        or bit_depth not in (1, 2, 4, 8, 16)
                        or color_type not in (0, 2, 3, 4, 6)
                        or compression != 0 or filtering != 0 or interlace not in (0, 1)
                        or (color_type == 0 and bit_depth not in (1, 2, 4, 8, 16))
                        or (color_type == 2 and bit_depth not in (8, 16))
                        or (color_type == 3 and bit_depth not in (1, 2, 4, 8))
                        or (color_type == 4 and bit_depth not in (8, 16))
                        or (color_type == 6 and bit_depth not in (8, 16))
                    ):
                        return "invalid PNG image header values"
                    channels = {0: 1, 2: 3, 3: 1, 4: 2, 6: 4}[color_type]
                    passes = (
                        ((0, 0, 1, 1),)
                        if interlace == 0 else
                        ((0, 0, 8, 8), (4, 0, 8, 8), (0, 4, 4, 8),
                         (2, 0, 4, 4), (0, 2, 2, 4), (1, 0, 2, 2), (0, 1, 1, 2))
                    )
                    expected_decoded_size = 0
                    for start_x, start_y, step_x, step_y in passes:
                        pass_width = max(0, (width - start_x + step_x - 1) // step_x)
                        pass_height = max(0, (height - start_y + step_y - 1) // step_y)
                        if pass_width and pass_height:
                            row_bytes = (pass_width * channels * bit_depth + 7) // 8
                            expected_decoded_size += (row_bytes + 1) * pass_height
                    if expected_decoded_size > max_decoded_size:
                        return "PNG image exceeds the safe decode size limit"
                    saw_ihdr = True
                if chunk_type == b"IDAT":
                    saw_idat = True
                elif chunk_type == b"IEND":
                    saw_iend = True
                    if (
                        decompressor is None
                        or not decompressor.eof
                        or decoded_size != expected_decoded_size
                    ):
                        return "invalid or incomplete PNG image data"
                if chunk_type == b"PLTE" and (
                    not length or length > 768 or length % 3
                ):
                    return "invalid PNG palette"
            if image_file.read(1):
                return "unexpected data after PNG end chunk"
    except OSError as exc:
        return str(exc)
    except (struct.error, OverflowError, zlib.error) as exc:
        return f"invalid PNG structure: {exc}"

    try:
        from PIL import Image
    except ImportError:
        return None
    try:
        with Image.open(str(source)) as image:
            image.verify()
    except Exception as exc:
        return f"image decoder rejected PNG: {exc}"
    return None


class ModDatabase:
    """Persistent mod database backed by JSON."""

    def __init__(self):
        import threading
        _cfg.ensure_dirs()
        self._mods: Dict[str, ModInfo] = {}
        self._lock = threading.RLock()
        self._recovery_required = False
        self._recovery_backup = None
        self._load()

    # ------------------------------------------------------------------
    # Persistence
    # ------------------------------------------------------------------

    def _load(self):
        db_file = _cfg.MODS_DB_FILE
        if db_file.exists():
            try:
                with open(db_file, "r", encoding="utf-8") as f:
                    raw = json.load(f)
                if not isinstance(raw, dict):
                    logger.warning(
                        "Failed to load mod database %s: expected a JSON object at the top level",
                        db_file,
                    )
                    self._recovery_required = True
                    self._mods = {}
                    return
                # Load entries individually so a single corrupt record does not
                # wipe the entire mod database.
                mods: Dict[str, ModInfo] = {}
                for k, v in raw.items():
                    try:
                        mods[k] = ModInfo.from_dict(v)
                    except (KeyError, TypeError, ValueError) as exc:
                        logger.warning("Skipping corrupt mod entry %s: %s", k, exc)
                        self._recovery_required = True
                self._mods = mods
            except (OSError, json.JSONDecodeError, TypeError) as exc:
                logger.warning("Failed to load mod database %s: %s", db_file, exc)
                self._recovery_required = True
                self._mods = {}

    def save(self):
        with self._lock:
            db_file = _cfg.MODS_DB_FILE
            db_file.parent.mkdir(parents=True, exist_ok=True)
            if self._recovery_required and self._recovery_backup is None and db_file.exists():
                self._recovery_backup = _preserve_corrupt_database(db_file)
            data = {k: v.to_dict() for k, v in self._mods.items()}
            _atomic_json_write(db_file, data)
            self._recovery_required = False
            self._recovery_backup = None

    # ------------------------------------------------------------------
    # CRUD
    # ------------------------------------------------------------------

    def add(self, mod: ModInfo):
        with self._lock:
            previous = self._mods.get(mod.id)
            self._mods[mod.id] = mod
            try:
                self.save()
            except Exception:
                if previous is None:
                    self._mods.pop(mod.id, None)
                else:
                    self._mods[mod.id] = previous
                raise

    def add_many(self, mods: List[ModInfo], enable_existing=()):
        """Persist a discovery batch atomically, restoring memory on failure."""
        with self._lock:
            previous = self._mods.copy()
            enabled = [(mod, mod.enabled) for mod in enable_existing]
            try:
                for mod in enable_existing:
                    mod.enabled = True
                for mod in mods:
                    self._mods[mod.id] = mod
                if mods or enabled:
                    self.save()
            except Exception:
                self._mods = previous
                for mod, state in enabled:
                    mod.enabled = state
                raise

    def remove(self, mod_id: str):
        with self._lock:
            previous = self._mods.pop(mod_id, None)
            try:
                self.save()
            except Exception:
                if previous is not None:
                    self._mods[mod_id] = previous
                raise

    def get(self, mod_id: str) -> Optional[ModInfo]:
        with self._lock:
            return self._mods.get(mod_id)

    def all(self) -> List[ModInfo]:
        with self._lock:
            return list(self._mods.values())

    def by_type(self, mod_type: ModType) -> List[ModInfo]:
        with self._lock:
            return [m for m in self._mods.values() if m.mod_type == mod_type]

    def update(self, mod: ModInfo):
        with self._lock:
            self._mods[mod.id] = mod
            self.save()

    def apply_update_status(self, mod_id: str, source: str, version: str, has_update: bool) -> bool:
        """Persist a check only if the mod and checked metadata are still current."""
        with self._lock:
            mod = self._mods.get(mod_id)
            if mod is None or (mod.source_url, mod.version) != (source, version):
                return False
            if mod.has_update == has_update:
                return True
            previous = mod.has_update
            mod.has_update = has_update
            try:
                self.save()
            except Exception:
                mod.has_update = previous
                raise
            return True


class ModManager:
    """High-level mod management operations."""

    def __init__(self, db: ModDatabase):
        self.db = db
        self._deployment_depth = 0
        self._affected_paths = None
        self._affected_texture_paths = None
        self._live_roots = ()

    def _begin_deployment(self):
        if self._deployment_depth == 0:
            mods = self.db.all()
            self._source_roots = {Path(m.path).resolve() for m in mods}
            self._deployment_owners = {key: m for m in mods for key in m.deployed_files}
            self._pending_deployments = 0
        self._deployment_depth += 1

    def _end_deployment(self):
        self._deployment_depth -= 1
        if self._deployment_depth == 0 and self._pending_deployments:
            self.db.save()
            self._pending_deployments = 0

    # ------------------------------------------------------------------
    # Installed-content sync
    # ------------------------------------------------------------------

    def auto_import_unmanaged_content(self, config) -> int:
        """Import unmanaged installed PCSX2 content into the mod database.

        Returns the number of new items imported.
        """
        snapshot = self.scan_installed_content(config, self.db.all())
        return self.apply_installed_content(snapshot, config)

    @staticmethod
    def scan_installed_content(config, mods):
        """Scan detached mod records without accessing the database."""
        from src.core.installed_scanner import scan_all
        tracked = {str(Path(m.path).resolve()) for m in mods if m.discovered}
        # A recorded deployment is not evidence that its entire texture
        # directory belongs to us, so only exclude individual output files.
        tracked.update(path for m in mods for path in m.deployed_files)
        return scan_all(config, tracked, lightweight=True), tracked

    def apply_installed_content(self, snapshot, config) -> int:
        """Register a scan against current records without rescanning the disk."""
        from src.core.pcsx2_layout import get_deploy_path
        unmanaged, scanned_tracked = snapshot
        mods = self.db.all()
        tracked = {str(Path(m.path).resolve()) for m in mods if m.discovered}
        tracked.update(path for m in mods for path in m.deployed_files)
        changed_paths = [Path(path).resolve() for path in tracked.symmetric_difference(scanned_tracked)]
        imported = []
        for item in unmanaged:
            path = str(item.path.resolve())
            if path in tracked:
                continue
            configured = get_deploy_path(config, item.item_type)
            if not configured or not Path(path).is_relative_to(Path(configured).resolve()):
                continue
            if item.item_type == ModType.TEXTURE_PACK:
                if not item.path.is_dir():
                    continue
                witness = getattr(item, "unmanaged_file", None)
                if (
                    witness is None or not witness.is_file()
                    or not witness.resolve().is_relative_to(Path(path))
                    or str(witness.resolve()) in tracked
                ):
                    continue
            elif not item.path.is_file():
                continue
            if item.item_type == ModType.TEXTURE_PACK and any(
                changed.is_relative_to(Path(path)) for changed in changed_paths
            ):
                continue
            try:
                imported.append(ModInfo(
                    id=str(uuid.uuid4()),
                    path=path,
                    mod_type=item.item_type,
                    name=f"{item.name} (Detected)",
                    author="Existing Installation",
                    description="Auto-detected from existing PCSX2 content.",
                    game_id=(item.serial or "").upper(),
                    discovered=True,
                ))
                tracked.add(path)
            except Exception as exc:
                logger.warning("Auto-import failed for %s: %s", item.path, exc)
                continue

        live_roots = self._configured_live_roots(config)
        to_enable = [mod for mod in mods if not mod.enabled and self._existing(mod, roots=live_roots)]
        try:
            self.db.add_many(imported, to_enable)
        except Exception as exc:
            logger.warning("Auto-import failed while saving detected content: %s", exc)
            raise
        return len(imported)

    @staticmethod
    def _configured_live_roots(config):
        if config is None:
            return ()
        from src.core.pcsx2_layout import get_deploy_path
        roots = []
        for kind in ModType:
            path = get_deploy_path(config, kind)
            if path:
                root = Path(os.path.abspath(path))
                roots.extend((root, root.resolve()))
        return tuple(roots)

    def _existing(self, mod: ModInfo, config=None, target=None, *, roots=None) -> bool:
        if mod.discovered or mod.author == "Existing Installation":
            return True
        roots = (self._configured_live_roots(config) if roots is None else roots) + self._live_roots
        if target is not None:
            root = Path(os.path.abspath(target))
            roots += (root, root.resolve())
        source = Path(os.path.abspath(mod.path))
        return any(candidate == root or candidate.is_relative_to(root)
                   for candidate in (source, source.resolve()) for root in roots)

    @staticmethod
    def _signature(path: Path):
        stat = path.stat()
        return [stat.st_dev, stat.st_ino, stat.st_size, stat.st_mtime_ns, stat.st_ctime_ns]

    def _owner(self, dest: Path):
        key = str(dest.resolve())
        candidates = ([self._deployment_owners[key]] if key in self._deployment_owners else []) if self._deployment_depth else self.db.all()
        for mod in candidates:
            record = mod.deployed_files.get(key)
            if isinstance(record, dict) and dest.is_file():
                try:
                    if record.get("stat") == self._signature(dest):
                        return mod, record
                except OSError:
                    pass
        return None, None

    def _can_write(self, dest: Path, sources: List[Path], warnings: List[str]) -> bool:
        resolved = dest.resolve()
        if dest.is_symlink():
            warnings.append(f"Skipped symlink destination: {dest}")
            return False
        if any(resolved == src.resolve() for src in sources):
            warnings.append(f"Skipped self-copy: {dest}")
            return False
        roots = self._source_roots if self._deployment_depth else {Path(mod.path).resolve() for mod in self.db.all()}
        if resolved in roots or any(parent in roots for parent in resolved.parents):
            warnings.append(f"Skipped destination overlapping a mod source: {dest}")
            return False
        if dest.exists() or dest.is_symlink():
            owner, _ = self._owner(dest)
            if not owner:
                warnings.append(f"Skipped unowned or modified destination: {dest}")
                return False
        return True

    def _source_signatures(self, sources: List[Path]):
        # Snapshot before staging so a concurrent edit cannot make stale output
        # appear current, or prevent ownership being recorded after replacement.
        return [[str(src.resolve()), self._signature(src)] for src in sources]

    def _record_write(self, mod: ModInfo, dest: Path, source_signatures):
        key = str(dest.resolve())
        previous = self._deployment_owners.get(key)
        record = {
            "stat": self._signature(dest),
            "sources": source_signatures,
        }
        if previous is not None:
            previous.deployed_files.pop(key, None)
        mod.deployed_files[key] = record
        self._deployment_owners[key] = mod
        self._pending_deployments += 1

    def _unchanged(self, dest: Path, sources: List[Path]) -> bool:
        _, record = self._owner(dest)
        if not record:
            return False
        try:
            return record.get("sources") == [
                [str(src.resolve()), self._signature(src)] for src in sources
            ]
        except OSError:
            return False

    def _disable_warning(self, mod: ModInfo, config) -> str:
        self._begin_deployment()
        try:
            return self._disable_warning_impl(mod, config)
        finally:
            self._end_deployment()

    def _disable_warning_impl(self, mod: ModInfo, config) -> str:
        if self._existing(mod, config):
            return f"Existing content '{mod.name}' cannot be disabled safely."
        if mod.mod_type == ModType.SAVE_FILE:
            return ""
        if config is None:
            return f"Cannot disable '{mod.name}' without a configured PCSX2 destination."
        from src.core.pcsx2_layout import get_deploy_path
        path = get_deploy_path(config, mod.mod_type)
        if not path:
            return f"No target path configured for {mod.mod_type.value}."
        target, src = Path(path), Path(mod.path)
        root, source = target.resolve(), src.resolve()
        if source == root or source.is_relative_to(root) or root.is_relative_to(source):
            return f"Source for '{mod.name}' overlaps its PCSX2 folder."
        if not src.exists():
            return f"Missing source for '{mod.name}'; cannot safely disable it."
        if mod.mod_type == ModType.COVER_ART:
            from src.core.game_registry import detect_game_serial, detect_serial_from_path, normalise_serial
            serial = normalise_serial(mod.game_id) if mod.game_id else ""
            serial = serial or detect_game_serial(str(src)) or detect_serial_from_path(str(src))
            destinations = [target / (f"{serial}.png" if serial else src.name)]
        elif mod.mod_type in (ModType.PNACH, ModType.CHEAT):
            from src.core.pnach import extract_game_crc
            files = src.rglob("*.pnach") if src.is_dir() else [src]
            destinations = [target / (f"{extract_game_crc(str(f))}.pnach" if extract_game_crc(str(f)) else f.name) for f in files]
        else:
            files = (f for f in src.rglob("*") if f.is_file()) if src.is_dir() else [src]
            destinations = [target / (f.relative_to(src) if src.is_dir() else f.name) for f in files]
        for name in mod.files:
            relative = Path(name.replace("\\", "/"))
            if relative.is_absolute() or PureWindowsPath(name).drive or ".." in relative.parts or relative == Path("."):
                return f"Cannot disable '{mod.name}': unsafe inventory path {name}"
            if mod.mod_type in (ModType.PNACH, ModType.CHEAT) and relative.suffix.lower() == ".pnach":
                from src.core.pnach import extract_game_crc
                crc = extract_game_crc(str(relative))
                destinations.append(target / (f"{crc}.pnach" if crc else relative.name))
            elif mod.mod_type == ModType.TEXTURE_PACK:
                destinations.append(target / relative)
        for dest in destinations:
            if not dest.resolve().is_relative_to(root):
                return f"Cannot disable '{mod.name}': destination outside target: {dest}"
            if (dest.exists() or dest.is_symlink()) and self._owner(dest)[0] is None:
                return f"Cannot disable '{mod.name}': destination is unowned or modified: {dest}"
        return ""

    # ------------------------------------------------------------------
    # Install / Remove
    # ------------------------------------------------------------------

    def install_from_folder(
        self,
        source_path: str,
        mod_type: ModType,
        dest_base: str,
        name: str = "",
        author: str = "",
        version: str = "",
        description: str = "",
        game_id: str = "",
        source_url: str = "",
    ) -> ModInfo:
        """Prepare files in managed storage, then persist their library record."""
        mod = self.prepare_install(
            source_path, mod_type, dest_base, name, author, version,
            description, game_id, source_url,
        )
        self.db.add(mod)
        return mod

    @classmethod
    def prepare_install(
        cls,
        source_path: str,
        mod_type: ModType,
        dest_base: str,
        name: str = "",
        author: str = "",
        version: str = "",
        description: str = "",
        game_id: str = "",
        source_url: str = "",
    ) -> ModInfo:
        """
        Prepare a mod in a fresh managed folder without accessing a database.

        Archive contents are extracted automatically. Failed preparation removes
        the new folder. Successful files remain available if later registration
        fails, so callers can retry persistence without copying/downloading again.
        """
        source = Path(source_path)
        if not source.exists():
            raise FileNotFoundError(f"Source path not found: {source_path}")

        source_is_dir = source.is_dir()
        if source_is_dir:
            if source.is_symlink() or _is_junction(source):
                raise ValueError(f"Folder imports cannot use a symlink or junction: {source}")
            resolved_source = source.resolve()
            candidate_dest = (Path(dest_base) / "pending-import").resolve()
            if candidate_dest.is_relative_to(resolved_source):
                raise ValueError("Mod storage overlaps the source folder; refusing recursive self-copy.")
            _validate_import_tree(source)
        else:
            info = source.lstat()
            if not stat.S_ISREG(info.st_mode):
                raise ValueError(f"Imports must be regular files or folders: {source}")

        mod_id = str(uuid.uuid4())
        dest_dir = Path(dest_base) / mod_id
        dest_dir.mkdir(parents=True, exist_ok=False)

        try:
            if source_is_dir:
                shutil.copytree(str(source), str(dest_dir), dirs_exist_ok=True, symlinks=True)
                _validate_import_tree(dest_dir)
            elif is_archive(str(source)):
                extract_archive(str(source), str(dest_dir))
            else:
                shutil.copy2(str(source), str(dest_dir / source.name))

            # Many packs use "replacement(s)" rather than the PS2 disc serial.
            if mod_type == ModType.TEXTURE_PACK and game_id:
                normalized = cls._normalize_texture_structure(dest_dir, game_id)
                if normalized is False:
                    raise OSError("Could not inspect texture pack structure; import was not completed.")

            files = cls._list_files(dest_dir)
            size = sum(f.stat().st_size for f in dest_dir.rglob("*") if f.is_file())

            thumbnail_path = (cls._fetch_thumbnail(game_id) or "") if game_id else ""

            return ModInfo(
                id=mod_id,
                name=name or source.name,
                mod_type=mod_type,
                path=str(dest_dir),
                enabled=True,
                author=author,
                version=version or "1.0.0",
                description=description,
                game_id=game_id,
                source_url=source_url,
                thumbnail_path=thumbnail_path,
                files=files,
                size_bytes=size,
            )
        except _TextureNormalizationUncertainError:
            logger.error(
                "Texture import staging folder retained after uncertain normalization failure: %s",
                dest_dir,
            )
            raise
        except Exception:
            shutil.rmtree(str(dest_dir), ignore_errors=True)
            raise

    def remove_mod(self, mod_id: str, delete_files: bool = True, config=None, *, confirm_existing: bool = False):
        """Remove a mod, cleaning its deployment before deleting its source.

        When a deployment configuration is supplied, non-save mods are
        undeployed and the remaining enabled mods are reconciled first. If
        cleanup or redeployment reports warnings, keep the mod and its source
        available so the user can resolve the problem and retry.
        """
        mod = self.db.get(mod_id)
        if mod is None:
            return

        if self._existing(mod, config):
            source = Path(mod.path)
            if not mod.discovered and mod.author != "Existing Installation":
                raise RuntimeError(
                    "The mod source overlaps a configured PCSX2 folder. No files were removed; "
                    "move the source to a separate mod-storage folder first."
                )
            if config is None or not mod.discovered or not confirm_existing or source.is_symlink():
                raise RuntimeError("Existing installation content is protected; confirmation and configuration are required.")
            resolved = source.resolve()
            from src.core.pcsx2_layout import get_deploy_path
            configured = get_deploy_path(config, mod.mod_type)
            root = Path(configured).resolve() if configured else None
            if not root or not resolved.is_relative_to(root) or resolved == root:
                raise RuntimeError("Detected content is outside its configured PCSX2 folder.")
            if not source.absolute().is_relative_to(root):
                raise RuntimeError("Detected path no longer matches its configured PCSX2 folder.")
            for parent in (source, *source.parents):
                if parent == root:
                    break
                if parent.is_symlink():
                    raise RuntimeError("Detected path contains a symlink; nothing was removed.")
            is_folder = source.is_dir()
            if is_folder:
                if (mod.mod_type != ModType.TEXTURE_PACK or source.name != "replacements"
                        or source.parent.parent.resolve() != root):
                    raise RuntimeError("Only a detected replacements folder can be removed.")
                for walk_root, dirs, files in os.walk(source, followlinks=False):
                    if any((Path(walk_root) / name).is_symlink() for name in dirs + files):
                        raise RuntimeError("Detected folder contains symlinks; nothing was removed.")
            elif not source.is_file():
                raise RuntimeError("Detected file no longer exists.")
            for other in self.db.all():
                if other.id == mod.id:
                    continue
                other_path = Path(other.path).resolve()
                if resolved == other_path or resolved.is_relative_to(other_path) or other_path.is_relative_to(resolved):
                    raise RuntimeError("Another mod source overlaps this file; nothing was removed.")
                if any(
                    Path(key).resolve() == resolved
                    or (is_folder and Path(key).resolve().is_relative_to(resolved))
                    for key in other.deployed_files
                ):
                    raise RuntimeError("Managed deployments overlap this folder; nothing was removed.")
            self.db.remove(mod_id)
            try:
                if delete_files:
                    if is_folder:
                        shutil.rmtree(source)
                    else:
                        source.unlink()
            except Exception as exc:
                try:
                    self.db.add(mod)
                except Exception as restore_exc:
                    raise RuntimeError(
                        f"Could not remove detected content: {exc}. Could not restore its "
                        f"library entry: {restore_exc}. Check {source}; files may be partially removed."
                    ) from restore_exc
                if is_folder:
                    raise RuntimeError(
                        f"Could not finish removing detected folder {source}: {exc}. "
                        "The library entry was restored, but some files may already have been removed."
                    ) from exc
                raise
            return

        if delete_files:
            source = Path(mod.path).resolve()
            for other in self.db.all():
                if other.id == mod.id:
                    continue
                other_path = Path(other.path).resolve()
                if source == other_path or source.is_relative_to(other_path) or other_path.is_relative_to(source):
                    raise RuntimeError("Mod sources overlap; no files were removed.")

        if config is not None:
            from src.core.pcsx2_layout import get_deploy_path
            source = Path(mod.path).resolve()
            for kind in (ModType.TEXTURE_PACK, ModType.PNACH, ModType.CHEAT,
                         ModType.COVER_ART, ModType.SAVE_FILE):
                configured_path = get_deploy_path(config, kind)
                if not configured_path:
                    continue
                target = Path(configured_path).resolve()
                if source == target or source.is_relative_to(target) or target.is_relative_to(source):
                    raise RuntimeError(
                        "The mod source overlaps a configured PCSX2 folder. No files were removed; "
                        "move the source to a separate mod-storage folder first."
                    )

        if config is not None and mod.mod_type != ModType.SAVE_FILE:
            warning = self._disable_warning(mod, config)
            if warning:
                raise RuntimeError(warning)
            target_path = get_deploy_path(config, mod.mod_type)
            if not target_path:
                raise RuntimeError(
                    f"No target path configured for {mod.mod_type.value}. "
                    "Configure its PCSX2 folder before removing this mod."
                )
            previous_enabled = mod.enabled
            if previous_enabled:
                mod.enabled = False
                mod.pending_disable = True
                try:
                    self.db.update(mod)
                except Exception:
                    mod.enabled = previous_enabled
                    mod.pending_disable = False
                    raise
            try:
                _count, warnings = self._reconcile_deployment([mod], config)
            except Exception:
                mod.enabled = previous_enabled
                mod.pending_disable = False
                raise
            if warnings:
                mod.enabled = previous_enabled
                mod.pending_disable = False
                self.db.update(mod)
                raise RuntimeError("\n".join(warnings))

        self.db.remove(mod_id)
        try:
            if delete_files:
                p = Path(mod.path)
                if p.is_dir():
                    shutil.rmtree(str(p))
                elif p.is_file():
                    p.unlink(missing_ok=True)
        except Exception as exc:
            try:
                mod.enabled = previous_enabled if config is not None and mod.mod_type != ModType.SAVE_FILE else mod.enabled
                mod.pending_disable = False
                self.db.add(mod)
            except Exception as restore_exc:
                raise RuntimeError(
                    f"Could not remove mod files: {exc}. Could not restore the library entry: "
                    f"{restore_exc}. Check the mod storage at {mod.path}."
                ) from restore_exc
            raise

    # ------------------------------------------------------------------
    # Enable / Disable  (always triggers deploy / undeploy immediately)
    # ------------------------------------------------------------------

    def set_enabled(
        self,
        mod_id: str,
        enabled: bool,
        config=None,
    ) -> Tuple[int, List[str]]:
        """
        Toggle a mod on or off and immediately deploy/undeploy it.

        When *enabled* is ``True`` the mod's type is re-deployed to the
        appropriate PCSX2 folder (all currently-enabled mods of that type are
        written, which correctly handles priority ordering and PNACH merging).

        When *enabled* is ``False`` the mod is removed from the PCSX2 target
        folder and the remaining enabled mods are re-deployed so nothing is lost.

        Disabling deployed content requires a configuration so its live
        destination can be checked. Save-file flags are database-only.

        Returns ``(deployed_count, warnings)`` — same as :meth:`deploy`.
        """
        if self.db.get(mod_id) is None:
            return 0, []
        return self.set_enabled_many({mod_id: enabled}, config)

    def set_enabled_many(
        self, states: Dict[str, bool], config=None,
    ) -> Tuple[int, List[str]]:
        """Reconcile requested states, deploying each affected type only once.

        Unchanged flags are also reconciled so retrying after a deployment
        failure does not mistake persisted flags for successfully copied files.
        Save-file flags are updated without touching live memory cards.
        """
        requested = [mod for mod in self.db.all() if mod.id in states]
        blocked = {mod.id: self._disable_warning(mod, config) for mod in requested if not states[mod.id]}
        warnings = [warning for warning in blocked.values() if warning]
        existing = [mod for mod in requested if self._existing(mod, config)]
        existing_ids = {mod.id for mod in existing}
        mods = [mod for mod in requested if mod.id not in existing_ids and not blocked.get(mod.id)]
        previous = {mod.id: mod.enabled for mod in mods + existing}
        for mod in existing:
            mod.enabled = True
        for mod in mods:
            mod.enabled = states[mod.id]
            mod.pending_disable = bool(config is not None and not mod.enabled and previous[mod.id])
        try:
            self.db.save()
        except Exception:
            for mod in mods + existing:
                mod.enabled = previous[mod.id]
                mod.pending_disable = False
            raise
        try:
            count, notices = self._reconcile_deployment(mods, config)
        except Exception:
            for mod in mods:
                if not states[mod.id] and previous[mod.id]:
                    mod.enabled = True
                mod.pending_disable = False
            self.db.save()
            raise
        pending = [mod for mod in mods if mod.pending_disable]
        if pending:
            for mod in pending:
                mod.pending_disable = False
            try:
                self.db.save()
            except Exception:
                for mod in pending:
                    mod.enabled = True
                raise
        return count, list(dict.fromkeys(warnings + notices))

    def deploy_mod(self, mod_id: str, config) -> Tuple[int, List[str]]:
        """Reconcile only outputs affected by a single installed mod."""
        mod = self.db.get(mod_id)
        if mod is None:
            return 0, [f"Mod not found: {mod_id}"]
        return self._reconcile_deployment([mod], config)

    def _reconcile_deployment(self, mods: List[ModInfo], config=None) -> Tuple[int, List[str]]:
        if config is None:
            return 0, []
        from src.core.pcsx2_layout import get_deploy_path
        from src.core.pnach import extract_game_crc
        from src.core.game_registry import detect_game_serial, detect_serial_from_path, normalise_serial

        live_roots = self._configured_live_roots(config)
        warnings = []
        safe_mods = []
        for mod in mods:
            if self._existing(mod, roots=live_roots):
                continue
            source = Path(mod.path).resolve()
            if any(root.is_relative_to(source) for root in live_roots):
                warnings.append(f"Source for '{mod.name}' overlaps a configured PCSX2 folder.")
            else:
                safe_mods.append(mod)
        mods = safe_mods
        if not mods:
            return 0, warnings
        affected = set()
        texture_paths = set()
        desired = {}
        roots = {Path(mod.path).resolve() for mod in mods}
        requested_ids = {mod.id for mod in mods}
        for owner in self.db.all():
            for path, record in owner.deployed_files.items():
                if not isinstance(record, dict):
                    continue
                recorded = record.get("sources", [])
                if isinstance(recorded, dict):
                    source_paths = recorded
                elif isinstance(recorded, list):
                    source_paths = [entry[0] for entry in recorded
                                    if isinstance(entry, list) and entry and isinstance(entry[0], str)]
                else:
                    source_paths = []
                if owner.id in requested_ids or any(
                    Path(source) in roots or any(parent in roots for parent in Path(source).parents)
                    for source in source_paths
                ):
                    affected.add(path)
                    if owner.mod_type == ModType.TEXTURE_PACK:
                        target = get_deploy_path(config, owner.mod_type)
                        if target:
                            source_root = Path(owner.path).resolve()
                            for recorded_source in source_paths:
                                source_path = Path(recorded_source)
                                if source_path.is_relative_to(source_root):
                                    texture_paths.add(str(
                                        (Path(target) / source_path.relative_to(source_root)).absolute()
                                    ))
                            if not source_paths:
                                texture_paths.add(path)
        for mod in mods:
            configured = get_deploy_path(config, mod.mod_type)
            if not configured:
                continue
            target, source = Path(configured), Path(mod.path)
            desired[mod.id] = set()
            if mod.mod_type == ModType.COVER_ART:
                serial = normalise_serial(mod.game_id) if mod.game_id else ""
                serial = serial or detect_game_serial(str(source)) or detect_serial_from_path(str(source))
                desired[mod.id].add(str((target / (f"{serial}.png" if serial else source.name)).resolve()))
            elif mod.mod_type in (ModType.PNACH, ModType.CHEAT):
                files = source.rglob("*.pnach") if source.is_dir() else [source]
                for file in files:
                    crc = extract_game_crc(str(file))
                    desired[mod.id].add(str((target / (f"{crc}.pnach" if crc else file.name)).resolve()))
            else:
                files = (f for f in source.rglob("*") if f.is_file()) if source.is_dir() else [source]
                for file in files:
                    dest = target / (file.relative_to(source) if source.is_dir() else file.name)
                    desired[mod.id].add(str(dest.resolve()))
                    if mod.mod_type == ModType.TEXTURE_PACK:
                        texture_paths.add(str(dest.absolute()))
            affected.update(desired[mod.id])
        previous = self._affected_paths
        previous_roots = self._live_roots
        previous_texture_paths = self._affected_texture_paths
        self._affected_paths = affected
        self._affected_texture_paths = texture_paths
        self._live_roots = live_roots
        try:
            count, notices = self._reconcile_deployment_impl(mods, config)
            warnings.extend(notices)
            for mod in mods:
                if mod.enabled and mod.id in desired:
                    for path in mod.deployed_files:
                        if path not in desired[mod.id] and Path(path).exists():
                            warnings.append(f"Previous deployment left in place for review: {path}")
            return count, warnings
        finally:
            self._affected_paths = previous
            self._live_roots = previous_roots
            self._affected_texture_paths = previous_texture_paths

    def _reconcile_deployment_impl(self, mods: List[ModInfo], config=None) -> Tuple[int, List[str]]:
        if config is None:
            return 0, []

        from src.core.pcsx2_layout import get_deploy_path
        deployed = 0
        warnings: List[str] = []
        targets = {}
        for mod_type in dict.fromkeys(mod.mod_type for mod in mods):
            if mod_type == ModType.SAVE_FILE:
                continue
            target_path = get_deploy_path(config, mod_type)
            if not target_path:
                warnings.append(
                    f"No target path configured for {mod_type.value}. "
                    "Check Settings → PCSX2 Paths."
                )
                continue
            targets[mod_type] = target_path
        # Finish cleanup before deploying: different types can share a target.
        for mod in mods:
            if mod.mod_type in targets and not mod.enabled:
                try:
                    _count, notices = self.undeploy_mod(mod.id, config, redeploy=False)
                except Exception:
                    mod.enabled = True
                    self.db.update(mod)
                    raise
                warnings.extend(notices)
                if notices:
                    mod.enabled = True
                    self.db.update(mod)
        if warnings:
            return 0, warnings
        code_targets = set()
        for mod_type, target_path in targets.items():
            if mod_type in (ModType.PNACH, ModType.CHEAT):
                target = Path(target_path).resolve()
                if target in code_targets:
                    continue
                code_targets.add(target)
                shared_types = {
                    kind for kind in (ModType.PNACH, ModType.CHEAT)
                    if get_deploy_path(config, kind)
                    and Path(get_deploy_path(config, kind)).resolve() == target
                }
                code_mods = sorted(
                    [mod for mod in self.db.all() if mod.enabled and mod.mod_type in shared_types],
                    key=lambda mod: mod.priority, reverse=True,
                )
                target.mkdir(parents=True, exist_ok=True)
                notices = []
                count, notices = self._deploy_pnach(code_mods, target, notices)
            else:
                count, notices = self.deploy(mod_type, target_path)
            deployed += count
            warnings.extend(notices)
        return deployed, warnings

    def undeploy_mod(self, mod_id: str, config, *, redeploy: bool = True) -> Tuple[int, List[str]]:
        """
        Remove a single mod's deployed files from the PCSX2 target folder then
        re-deploy all remaining *enabled* mods so nothing is accidentally lost.

        Returns ``(deployed_count, warnings)`` from the re-deploy step.
        Batch updates can defer that step with ``redeploy=False``.
        """
        mod = self.db.get(mod_id)
        if not mod:
            return 0, []
        if self._existing(mod, config):
            return 0, [f"Existing content '{mod.name}' is protected."]
        if redeploy:
            if mod.enabled:
                return 0, [f"Disable '{mod.name}' before undeploying it."]
            return self._reconcile_deployment([mod], config)

        return self._undeploy_owned(mod, config)

    def _undeploy_owned(self, mod: ModInfo, config):
        self._begin_deployment()
        try:
            return self._undeploy_owned_impl(mod, config)
        finally:
            self._end_deployment()

    def _undeploy_owned_impl(self, mod: ModInfo, config):
        warnings = []
        from src.core.pcsx2_layout import get_deploy_path
        configured = get_deploy_path(config, mod.mod_type)
        if not configured:
            return 0, [f"No target path configured for {mod.mod_type.value}."]
        root = Path(configured).resolve()
        source_roots = {Path(other.path).resolve() for other in self.db.all()}
        for key in list(mod.deployed_files):
            dest = Path(key)
            try:
                resolved = dest.resolve()
                if not dest.is_absolute() or dest.is_symlink() or not resolved.is_relative_to(root) or resolved == root:
                    warnings.append(f"Skipped deployed-file cleanup outside target: {dest}")
                    continue
            except (OSError, RuntimeError):
                warnings.append(f"Skipped unsafe deployed-file cleanup: {dest}")
                continue
            owner, _ = self._owner(dest)
            if not dest.exists():
                mod.deployed_files.pop(key, None)
                continue
            if owner is not mod:
                warnings.append(f"Skipped unowned or modified destination: {dest}")
                continue
            if resolved in source_roots or any(parent in source_roots for parent in resolved.parents):
                warnings.append(f"Skipped destination overlapping a mod source: {dest}")
                continue
            try:
                dest.unlink()
                mod.deployed_files.pop(key, None)
            except OSError as exc:
                message = f"Could not remove deployed file {dest}: {exc}"
                logger.warning(message)
                warnings.append(message)
        self.db.save()
        return 0, warnings

    def set_priority(self, mod_id: str, priority: int, config=None) -> Tuple[int, List[str]]:
        """Persist priority with rollback, then reconcile files when configured.

        Reapplying the same priority retries deployment after a partial failure.
        """
        mod = self.db.get(mod_id)
        if not mod:
            return 0, [f"Mod not found: {mod_id}"]
        previous = mod.priority
        try:
            mod.priority = priority
            self.db.update(mod)
        except Exception:
            mod.priority = previous
            raise
        return self._reconcile_deployment([mod], config)

    # ------------------------------------------------------------------
    # Metadata update
    # ------------------------------------------------------------------

    def update_metadata(
        self,
        mod_id: str,
        name: Optional[str] = None,
        author: Optional[str] = None,
        description: Optional[str] = None,
        game_id: Optional[str] = None,
        version: Optional[str] = None,
        source_url: Optional[str] = None,
        tags: Optional[List[str]] = None,
        *,
        thumbnail_path: Optional[str] = None,
        fetch_thumbnail: bool = True,
    ):
        """Update editable metadata fields on an existing mod."""
        mod = self.db.get(mod_id)
        if not mod:
            return
        original = deepcopy(vars(mod))
        try:
            if name:
                mod.name = name
            for field, value in (
                ("author", author), ("description", description), ("version", version),
                ("source_url", source_url), ("tags", tags), ("thumbnail_path", thumbnail_path),
            ):
                if value is not None:
                    setattr(mod, field, value)

            # UI editors fetch explicitly in the background instead of on Save.
            if game_id is not None:
                changed = game_id != mod.game_id
                mod.game_id = game_id
                if changed and game_id and not mod.thumbnail_path and fetch_thumbnail:
                    mod.thumbnail_path = self._fetch_thumbnail(game_id) or ""
            self.db.update(mod)
        except Exception:
            vars(mod).update(original)
            raise

    # ------------------------------------------------------------------
    # Thumbnail helpers
    # ------------------------------------------------------------------

    @staticmethod
    def _fetch_thumbnail(game_id: str, region: str = "EN") -> Optional[str]:
        """
        Try to download a cover art thumbnail from GameTDB.
        Returns local file path on success, None on failure.
        Runs synchronously; callers that want non-blocking behaviour should
        call this in a background thread.
        """
        try:
            from src.core.downloader import fetch_gametdb_art
            thumb_dir = str(_cfg.THUMBNAILS_DIR)
            return fetch_gametdb_art(game_id, thumb_dir, region)
        except Exception as exc:
            logger.warning("Thumbnail fetch failed for %s: %s", game_id, exc)
            return None

    @staticmethod
    def _normalize_texture_structure(dest_dir: Path, game_id: str) -> Optional[bool]:
        """Normalize an unambiguous texture pack without discarding pack files."""
        from src.core.game_registry import normalise_serial

        raw_serial = str(game_id or "").strip()
        if not raw_serial:
            return
        if not _PS2_SERIAL_RE.fullmatch(raw_serial):
            raise ValueError(f"Cannot normalize texture pack with invalid game serial: {game_id}")
        serial = normalise_serial(raw_serial)
        if not _PS2_SERIAL_RE.fullmatch(serial):
            raise ValueError(f"Cannot normalize texture pack with invalid game serial: {game_id}")

        _validate_import_tree(dest_dir)

        serial_dirs = [
            path for path in dest_dir.rglob("*")
            if path.is_dir() and _PS2_SERIAL_RE.fullmatch(path.name)
        ]
        if serial_dirs:
            if serial.casefold() not in {path.name.casefold() for path in serial_dirs}:
                raise ValueError(
                    f"Texture pack serial folders do not include selected game serial {serial}"
                )
            if any(
                left in right.parents or right in left.parents
                for index, left in enumerate(serial_dirs)
                for right in serial_dirs[index + 1:]
            ):
                raise ValueError(
                    "Texture pack contains nested serial folders; refusing to guess a layout."
                )
            moves = []
            prune_after = set()
            serial_names = {}
            for serial_dir in serial_dirs:
                serial_key = serial_dir.name.casefold()
                if serial_key in serial_names:
                    raise ValueError(
                        f"Texture pack has duplicate explicit serial folders: "
                        f"{serial_names[serial_key]} and {serial_dir}"
                    )
                serial_names[serial_key] = serial_dir

                children = _texture_children(serial_dir)
                if children is None:
                    return False
                singular = [item for item in children if item.is_dir() and item.name.casefold() == "replacement"]
                plural = [item for item in children if item.is_dir() and item.name.casefold() == "replacements"]
                if singular and plural:
                    raise ValueError(
                        f"Serial folder has both replacement and replacements directories: {serial_dir}"
                    )
                replacement_dir = (singular or plural or [None])[0]
                target_serial = dest_dir / serial_dir.name

                if serial_dir.parent == dest_dir:
                    if not singular:
                        continue
                    contents = _texture_children(replacement_dir)
                    if contents is None:
                        return False
                    moves.extend(
                        (item, target_serial / "replacements" / item.name)
                        for item in contents
                    )
                    if contents:
                        prune_after.add(replacement_dir)
                    continue

                # A nested serial is explicit, so promote its contents to the
                # root serial folder. Keep wrappers and docs that sit beside
                # the serial directory; only empty directories are pruned.
                for child in children:
                    if child == replacement_dir:
                        contents = _texture_children(child)
                        if contents is None:
                            return False
                        moves.extend(
                            (item, target_serial / "replacements" / item.name)
                            for item in contents
                        )
                        prune_after.add(child)
                    else:
                        moves.append((child, target_serial / child.name))
                if children:
                    prune_after.add(serial_dir)

            if moves:
                _apply_texture_move_plan(dest_dir, moves)
            for path in sorted(prune_after, key=lambda item: len(item.parts), reverse=True):
                current = path
                while current != dest_dir:
                    try:
                        current.rmdir()
                    except OSError:
                        break
                    current = current.parent
            return

        try:
            replacement_candidates = [
                path for path in dest_dir.rglob("*")
                if path.is_dir() and path.name.casefold() in {"replacement", "replacements"}
            ]
        except OSError as exc:
            logger.warning("Could not inspect texture pack contents in %s: %s", dest_dir, exc)
            return False
        outermost_candidates = [
            path for path in replacement_candidates
            if not any(parent in replacement_candidates for parent in path.parents)
        ]
        if len(outermost_candidates) > 1:
            raise ValueError("Texture pack has multiple replacement folders; refusing to choose one.")

        replacements_src = outermost_candidates[0] if outermost_candidates else None
        if replacements_src is not None:
            payload_root = replacements_src
            items = _texture_children(payload_root)
            if items is None:
                return False
        else:
            # Unwrap only an unambiguous single-directory chain. Author
            # documentation remains beside the normalized texture files.
            payload_root = dest_dir
            while True:
                children = _texture_children(payload_root)
                if children is None:
                    return False
                directories = [item for item in children if item.is_dir()]
                files = [item for item in children if item.is_file()]
                if len(directories) != 1 or any(
                    not _is_supplementary_texture_file(item) for item in files
                ):
                    items = children
                    break
                payload_root = directories[0]

        if replacements_src is None and payload_root == dest_dir:
            items = [item for item in items if not _is_supplementary_texture_file(item)]
        if not items:
            return

        target = dest_dir / serial / "replacements"
        moves = [(item, target / item.name) for item in items]
        _apply_texture_move_plan(dest_dir, moves)

        # Never recursively delete an outer wrapper that may hold supplementary
        # files. Prune only empty directories.
        prune_from = replacements_src or (payload_root if payload_root != dest_dir else None)
        current = prune_from
        while current is not None and current != dest_dir:
            try:
                current.rmdir()
            except OSError:
                break
            current = current.parent

    def refresh_thumbnail(self, mod_id: str, region: str = "EN") -> bool:
        """Re-fetch the thumbnail for *mod_id* from GameTDB. Returns True on success."""
        mod = self.db.get(mod_id)
        if not mod or not mod.game_id:
            return False
        path = self._fetch_thumbnail(mod.game_id, region)
        if path:
            mod.thumbnail_path = path
            self.db.update(mod)
            return True
        return False

    # ------------------------------------------------------------------
    # Apply mods (deploy to PCSX2 folders)
    # ------------------------------------------------------------------

    def deploy(self, mod_type: ModType, target_path: str) -> Tuple[int, List[str]]:
        self._begin_deployment()
        try:
            return self._deploy(mod_type, target_path)
        finally:
            self._end_deployment()

    def _deploy(self, mod_type: ModType, target_path: str) -> Tuple[int, List[str]]:
        """
        Copy enabled mods of *mod_type* into *target_path* in priority order.

        For ``ModType.PNACH`` and ``ModType.CHEAT``: PNACH files for the *same
        game CRC* are automatically **merged** into a single output file so that
        patch lines from multiple enabled mods are all applied.  Files that have
        no CRC in their filename (non-standard names) are copied as-is.

        For ``ModType.COVER_ART``: files are renamed to ``{SERIAL}.png``
        (e.g. ``SLUS-20062.png``) so PCSX2 can find them automatically.
        Only the highest-priority cover art for each game serial is deployed.

        Returns (count_deployed, warnings).
        """
        target = Path(target_path)
        target.mkdir(parents=True, exist_ok=True)

        mods = sorted(
            [m for m in self.db.by_type(mod_type) if m.enabled and not self._existing(m, target=target)],
            key=lambda m: m.priority,
            reverse=True,
        )

        deployed = 0
        warnings: List[str] = []

        # ── PNACH / Cheat: merge by game CRC ─────────────────────────────
        if mod_type in (ModType.PNACH, ModType.CHEAT):
            return self._deploy_pnach(mods, target, warnings)

        # ── Cover Art: rename to {SERIAL}.png, one per game serial ────────
        if mod_type == ModType.COVER_ART:
            return self._deploy_cover_art(mods, target, warnings)

        # Select winners first: reconciliation must not repeatedly copy lower
        # priority files only to overwrite them again.
        outputs = {}
        for mod in mods:
            src = Path(mod.path)
            if target.resolve().is_relative_to(src.resolve()):
                warnings.append(f"Source for '{mod.name}' overlaps its PCSX2 folder.")
                continue
            if not src.exists():
                warnings.append(f"Missing path for mod '{mod.name}': {mod.path}")
                continue
            if self._affected_paths is not None and src.is_dir():
                files = []
                for path in self._affected_texture_paths or self._affected_paths:
                    dest = Path(path)
                    if dest.is_relative_to(target.absolute()):
                        candidate = src / dest.relative_to(target.absolute())
                        if candidate.is_file():
                            files.append(candidate)
            else:
                files = (f for f in src.rglob("*") if f.is_file()) if src.is_dir() else [src]
            for file in files:
                dest = target / (file.relative_to(src) if src.is_dir() else file.name)
                outputs.setdefault(dest, (mod, file))
        deployed_mods = set()
        for dest, (mod, file) in outputs.items():
            if self._affected_paths is not None and str(dest.resolve()) not in self._affected_paths:
                continue
            if not dest.resolve().is_relative_to(target.resolve()):
                warnings.append(f"Skipped destination outside target: {dest}")
                continue
            if self._unchanged(dest, [file]):
                continue
            if not self._can_write(dest, [file], warnings):
                continue
            dest.parent.mkdir(parents=True, exist_ok=True)
            source_signatures = self._source_signatures([file])
            _atomic_copy_file(file, dest)
            self._record_write(mod, dest, source_signatures)
            deployed_mods.add(mod.id)

        return len(deployed_mods), warnings

    def _deploy_cover_art(
        self,
        mods: List,
        target: Path,
        warnings: List[str],
    ) -> Tuple[int, List[str]]:
        """
        Deploy cover art mods to *target*, renaming each file to the PCSX2
        format: ``{SERIAL}.png``  (e.g. ``SLUS-20062.png``).

        PCSX2 loads cover art from its covers directory by looking for a file
        named exactly after the game's disc serial.  Only the highest-priority
        cover art for each serial is copied; lower-priority duplicates are
        skipped with a warning.
        """
        from src.core.game_registry import (
            detect_game_serial,
            detect_serial_from_path,
            normalise_serial,
        )

        deployed = 0
        # Track which serials have already been deployed (highest priority first)
        deployed_serials: set = set()

        for mod in mods:
            src = Path(mod.path)
            if target.resolve().is_relative_to(src.resolve()):
                warnings.append(f"Source for '{mod.name}' overlaps its PCSX2 folder.")
                continue
            if not src.exists():
                warnings.append(f"Missing path for mod '{mod.name}': {mod.path}")
                continue

            # Determine the serial: prefer stored game_id, then filename, then path
            serial = ""
            if mod.game_id:
                serial = normalise_serial(mod.game_id)
            if not serial:
                serial = detect_game_serial(str(src))
            if not serial:
                serial = detect_serial_from_path(str(src))

            if not serial:
                if not src.is_file():
                    warnings.append(
                        f"Cover art '{mod.name}' has no game serial set; "
                        "cannot deploy a folder without a game serial."
                    )
                    continue
                dest = target / src.name
                if self._affected_paths is not None and str(dest.resolve()) not in self._affected_paths:
                    continue
                if self._unchanged(dest, [src]):
                    continue
                if not self._can_write(dest, [src], warnings):
                    continue
                try:
                    source_signatures = self._source_signatures([src])
                    _atomic_copy_file(
                        src, target / src.name, validate_png=src.suffix.lower() == ".png",
                    )
                except ValueError as exc:
                    logger.warning("Skipping invalid PNG cover %s: %s", src, exc)
                    warnings.append(f"Cover art '{mod.name}' is not a valid PNG: {exc}")
                    continue
                except OSError as exc:
                    logger.warning("Could not deploy cover art %s: %s", src, exc)
                    warnings.append(f"Cover art '{mod.name}' could not be copied: {exc}")
                    continue
                warnings.append(
                    f"Cover art '{mod.name}' has no game serial set; "
                    "copied with original filename. PCSX2 may not find it."
                )
                self._record_write(mod, dest, source_signatures)
                deployed += 1
                continue

            if serial in deployed_serials:
                warnings.append(
                    f"Cover art '{mod.name}' skipped — a higher-priority cover "
                    f"for {serial} was already deployed."
                )
                continue

            # Determine source image (use src directly if it's a file)
            img_src: Optional[Path] = None
            if src.is_file():
                img_src = src
            elif src.is_dir():
                # Look for an image in the folder
                for img in src.iterdir():
                    if img.is_file() and img.suffix.lower() in (".png", ".jpg", ".jpeg", ".webp"):
                        img_src = img
                        break

            if img_src is None:
                warnings.append(f"Cover art '{mod.name}' has no image file.")
                continue

            # Always save as PNG to match PCSX2 expectations
            dest = target / f"{serial}.png"
            if self._affected_paths is not None and str(dest.resolve()) not in self._affected_paths:
                continue
            if self._unchanged(dest, [img_src]):
                deployed_serials.add(serial)
                continue
            if not self._can_write(dest, [img_src], warnings):
                deployed_serials.add(serial)
                continue
            try:
                source_signatures = self._source_signatures([img_src])
            except OSError as exc:
                logger.warning("Could not deploy cover art %s: %s", img_src, exc)
                warnings.append(f"Cover art '{mod.name}' could not be copied: {exc}")
                continue
            if img_src.suffix.lower() == ".png":
                try:
                    _atomic_copy_file(img_src, dest, validate_png=True)
                except ValueError as exc:
                    logger.warning("Skipping invalid PNG cover %s: %s", img_src, exc)
                    warnings.append(f"Cover art '{mod.name}' is not a valid PNG: {exc}")
                    continue
                except OSError as exc:
                    logger.warning("Could not deploy cover art %s: %s", img_src, exc)
                    warnings.append(f"Cover art '{mod.name}' could not be copied: {exc}")
                    continue
            else:
                try:
                    from PIL import Image
                except ImportError:
                    warnings.append(
                        f"Pillow not installed; '{mod.name}' could not be converted to PNG."
                    )
                    continue
                tmp_path = None
                try:
                    with tempfile.NamedTemporaryFile(dir=target, suffix=".tmp", delete=False) as tmp:
                        tmp_path = Path(tmp.name)
                    with Image.open(str(img_src)) as im:
                        im.save(str(tmp_path), "PNG")
                    os.replace(tmp_path, dest)
                except (OSError, ValueError) as exc:
                    logger.warning("Could not deploy cover art %s: %s", img_src, exc)
                    warnings.append(f"Cover art '{mod.name}' could not be converted: {exc}")
                    continue
                finally:
                    if tmp_path is not None:
                        try:
                            tmp_path.unlink(missing_ok=True)
                        except OSError as exc:
                            logger.warning("Could not remove temporary cover %s: %s", tmp_path, exc)

            deployed_serials.add(serial)
            self._record_write(mod, dest, source_signatures)
            deployed += 1

        return deployed, warnings

    def detect_cover_art_conflicts(self) -> List[Tuple[str, List]]:
        """
        Return a list of ``(serial, [mod_list])`` tuples where more than one
        *enabled* cover art mod targets the same game serial.
        """
        from src.core.game_registry import normalise_serial, detect_game_serial

        by_serial: Dict[str, List] = {}
        for mod in self.db.by_type(ModType.COVER_ART):
            if not mod.enabled:
                continue
            serial = normalise_serial(mod.game_id) if mod.game_id else detect_game_serial(mod.path)
            if serial:
                by_serial.setdefault(serial, []).append(mod)

        return [(s, mods) for s, mods in by_serial.items() if len(mods) > 1]

    def _deploy_pnach(self, mods: List, target: Path, warnings: List[str]) -> Tuple[int, List[str]]:
        self._begin_deployment()
        try:
            return self._deploy_pnach_impl(mods, target, warnings)
        finally:
            self._end_deployment()

    def _deploy_pnach_impl(
        self,
        mods: List,
        target: Path,
        warnings: List[str],
    ) -> Tuple[int, List[str]]:
        """
        Deploy PNACH/Cheat mods, merging multiple files for the same game CRC.

        Strategy:
        1. Collect all .pnach files from enabled mods, grouped by CRC.
        2. For each CRC group with >1 file: merge into a combined .pnach.
        3. For each CRC group with 1 file: copy directly.
        4. Files without a recognisable CRC filename are copied as-is.
        """
        from src.core.pnach import extract_game_crc, merge_pnach_files
        import tempfile

        # Map CRC → [(priority, pnach_file_path), …]
        crc_files = {}
        no_crc_files = []
        deployed = 0

        for mod in mods:
            if self._existing(mod, target=target):
                continue
            src = Path(mod.path)
            if target.resolve().is_relative_to(src.resolve()):
                warnings.append(f"Source for '{mod.name}' overlaps its PCSX2 folder.")
                continue
            if not src.exists():
                warnings.append(f"Missing path for mod '{mod.name}': {mod.path}")
                continue

            # Collect all .pnach files from mod
            if src.is_dir():
                pnach_files = list(src.rglob("*.pnach"))
            elif src.suffix.lower() == ".pnach":
                pnach_files = [src]
            else:
                pnach_files = []

            for pf in pnach_files:
                crc = extract_game_crc(str(pf))
                if crc:
                    crc_files.setdefault(crc, []).append((mod.priority, str(pf), mod))
                else:
                    no_crc_files.append((mod.priority, str(pf), mod))

        # Sort each CRC group by priority (highest first)
        for crc, entries in crc_files.items():
            entries.sort(key=lambda e: e[0], reverse=True)
            paths = [e[1] for e in entries]
            sources = [Path(p) for p in paths]
            dest = target / f"{crc}.pnach"
            if self._affected_paths is not None and str(dest.resolve()) not in self._affected_paths:
                continue
            if self._unchanged(dest, sources):
                continue
            if not self._can_write(dest, sources, warnings):
                continue

            source_signatures = self._source_signatures(sources)
            if len(paths) == 1:
                _atomic_copy_file(sources[0], dest)
            else:
                with tempfile.TemporaryDirectory(dir=target) as tmp:
                    try:
                        merged = merge_pnach_files(paths, tmp, game_crc=crc, strict=True)
                    except Exception as exc:
                        logger.warning(
                            "Failed to merge PNACH for CRC %s: %s. Using highest-priority file instead.",
                            crc,
                            exc,
                        )
                        warnings.append(
                            f"Failed to merge PNACH for CRC {crc}: {exc}. "
                            "Using highest-priority file instead."
                        )
                        merged = sources[0]
                        source_signatures = source_signatures[:1]
                    _atomic_copy_file(Path(merged), dest)
            deployed += 1
            self._record_write(entries[0][2], dest, source_signatures)

        # Copy no-CRC files directly
        unique_no_crc = {}
        for entry in sorted(no_crc_files, key=lambda item: item[0], reverse=True):
            unique_no_crc.setdefault(Path(entry[1]).name, entry)
        for _prio, path, mod in unique_no_crc.values():
            dest = target / Path(path).name
            if self._affected_paths is not None and str(dest.resolve()) not in self._affected_paths:
                continue
            if self._unchanged(dest, [Path(path)]) or not self._can_write(dest, [Path(path)], warnings):
                continue
            source_signatures = self._source_signatures([Path(path)])
            _atomic_copy_file(Path(path), dest)
            self._record_write(mod, dest, source_signatures)
            deployed += 1

        return deployed, warnings

    # ------------------------------------------------------------------
    # Conflict detection
    # ------------------------------------------------------------------

    def detect_conflicts(self, mod_type: Optional[ModType] = None) -> List[ConflictInfo]:
        """Detect file-level conflicts between enabled mods."""
        mods = self.db.by_type(mod_type) if mod_type else self.db.all()
        enabled = [m for m in mods if m.enabled]

        file_owners: Dict[str, List[str]] = {}
        for mod in enabled:
            for rel_path in mod.files:
                file_owners.setdefault(rel_path, []).append(mod.id)

        conflicts: List[ConflictInfo] = []
        seen = set()

        for rel_path, owners in file_owners.items():
            if len(owners) > 1:
                for i in range(len(owners)):
                    for j in range(i + 1, len(owners)):
                        pair = tuple(sorted([owners[i], owners[j]]))
                        if pair not in seen:
                            seen.add(pair)
                            conflicts.append(
                                ConflictInfo(
                                    mod_a_id=pair[0],
                                    mod_b_id=pair[1],
                                    conflicting_files=[rel_path],
                                )
                            )
                        else:
                            for c in conflicts:
                                if c.mod_a_id == pair[0] and c.mod_b_id == pair[1]:
                                    c.conflicting_files.append(rel_path)

        return conflicts

    def detect_shadowed_mods(self, mod_type: Optional[ModType] = None) -> Dict[str, List[str]]:
        """
        Return mods whose every file is overridden by a higher-priority enabled mod.

        A mod is *completely shadowed* when every path in ``mod.files`` is also
        claimed by at least one enabled mod with a **higher** priority.  Disabled
        mods and mods with an empty file list are never considered shadowed.

        Returns a ``{mod_id: [shadowing_mod_id, ...]}`` dict for each shadowed mod.
        """
        mods = self.db.by_type(mod_type) if mod_type else self.db.all()
        enabled = [m for m in mods if m.enabled and m.files]

        # Build a map: relative_path → list of (priority, mod_id) sorted high→low
        file_owners: Dict[str, List[tuple]] = {}
        for mod in enabled:
            for rel_path in mod.files:
                file_owners.setdefault(rel_path, []).append((mod.priority, mod.id))

        for owners in file_owners.values():
            owners.sort(key=lambda x: x[0], reverse=True)

        shadowed: Dict[str, List[str]] = {}
        for mod in enabled:
            if not mod.files:
                continue
            shadowers: set = set()
            fully_shadowed = True
            for rel_path in mod.files:
                owners = file_owners.get(rel_path, [])
                higher = [mid for prio, mid in owners if prio > mod.priority and mid != mod.id]
                if not higher:
                    fully_shadowed = False
                    break
                shadowers.update(higher)
            if fully_shadowed:
                shadowed[mod.id] = list(shadowers)

        return shadowed

    def detect_pnach_conflicts(
        self, mod_type: Optional[ModType] = None
    ) -> List[dict]:
        """
        Detect address-level conflicts in PNACH/Cheat mods.

        Returns a list of dicts with keys:
        ``address``, ``processor``, ``mod_a_id``, ``value_a``,
        ``mod_b_id``, ``value_b``.
        """
        from src.core.pnach import find_pnach_conflicts, extract_game_crc
        from pathlib import Path as _Path

        pnach_types = (ModType.PNACH, ModType.CHEAT)
        types_to_check = [mod_type] if mod_type and mod_type in pnach_types else pnach_types

        result = []
        for mt in types_to_check:
            enabled = [m for m in self.db.by_type(mt) if m.enabled]
            for mod in enabled:
                src = _Path(mod.path)
                pnach_files = (
                    list(src.rglob("*.pnach")) if src.is_dir()
                    else [src] if src.suffix.lower() == ".pnach" else []
                )
                for pf in pnach_files:
                    crc = extract_game_crc(str(pf))
                    if not crc:
                        continue
                    # Find other mods that also have a file for this CRC
                    siblings = []
                    for other in enabled:
                        if other.id == mod.id:
                            continue
                        other_src = _Path(other.path)
                        ofiles = (
                            list(other_src.rglob("*.pnach")) if other_src.is_dir()
                            else [other_src] if other_src.suffix.lower() == ".pnach" else []
                        )
                        for opf in ofiles:
                            if extract_game_crc(str(opf)) == crc:
                                siblings.append((other.id, str(opf)))

                    if siblings:
                        for sibling_id, sibling_path in siblings:
                            conflicts = find_pnach_conflicts([str(pf), sibling_path])
                            for c in conflicts:
                                result.append({
                                    "address": c.address,
                                    "processor": c.processor,
                                    "mod_a_id": mod.id,
                                    "value_a": c.value_a,
                                    "mod_b_id": sibling_id,
                                    "value_b": c.value_b,
                                    "game_crc": crc,
                                })
        # Deduplicate
        seen_keys = set()
        deduped = []
        for r in result:
            key = (r["address"], r["processor"], r["game_crc"],
                   tuple(sorted([r["mod_a_id"], r["mod_b_id"]])))
            if key not in seen_keys:
                seen_keys.add(key)
                deduped.append(r)
        return deduped

    def validate_all_pnach(self) -> Dict[str, list]:
        """
        Run :func:`src.core.pnach.validate_pnach_file` on all enabled
        PNACH and CHEAT mods.

        Returns a dict mapping ``mod_id`` → list of
        :class:`~src.core.pnach.ValidationIssue`.  Only mods with at least
        one issue are included; mods that pass cleanly are omitted.
        """
        from src.core.pnach import validate_pnach_file
        from pathlib import Path as _Path

        results: Dict[str, list] = {}
        for mt in (ModType.PNACH, ModType.CHEAT):
            for mod in self.db.by_type(mt):
                if not mod.enabled:
                    continue
                src = _Path(mod.path)
                pnach_files = (
                    list(src.rglob("*.pnach")) if src.is_dir()
                    else [src] if src.suffix.lower() == ".pnach" else []
                )
                all_issues = []
                for pf in pnach_files:
                    try:
                        issues = validate_pnach_file(str(pf))
                        all_issues.extend(issues)
                    except Exception as exc:
                        logger.warning("Could not validate PNACH file %s: %s", pf, exc)
                if all_issues:
                    results[mod.id] = all_issues
        return results

    def resolve_conflict(
        self,
        conflict: ConflictInfo,
        winner_id: str,
    ) -> bool:
        """
        Resolve a conflict by giving *winner_id* a higher priority than the
        other mod in the conflict pair.

        Returns ``True`` if the resolution was applied, ``False`` if either
        mod is not found in the database.
        """
        if winner_id not in (conflict.mod_a_id, conflict.mod_b_id):
            logger.warning(
                "Could not resolve conflict between %s and %s: winner %s is not part of the conflict",
                conflict.mod_a_id,
                conflict.mod_b_id,
                winner_id,
            )
            return False
        loser_id = (
            conflict.mod_b_id if winner_id == conflict.mod_a_id else conflict.mod_a_id
        )
        winner = self.db.get(winner_id)
        loser = self.db.get(loser_id)
        if not winner or not loser:
            missing = []
            if not winner:
                missing.append(winner_id)
            if not loser:
                missing.append(loser_id)
            logger.warning(
                "Could not resolve conflict between %s and %s: missing mod(s) %s",
                conflict.mod_a_id,
                conflict.mod_b_id,
                ", ".join(missing),
            )
            return False
        winner.priority = max(winner.priority, loser.priority) + 1
        self.db.update(winner)
        return True

    def resolve_conflict_disable_loser(
        self,
        conflict: ConflictInfo,
        winner_id: str,
    ) -> bool:
        """
        Resolve a conflict by **disabling** the losing mod entirely.

        Returns ``True`` if the resolution was applied, ``False`` if either
        mod is not found.
        """
        if winner_id not in (conflict.mod_a_id, conflict.mod_b_id):
            logger.warning(
                "Could not disable conflict loser between %s and %s: winner %s is not part of the conflict",
                conflict.mod_a_id,
                conflict.mod_b_id,
                winner_id,
            )
            return False
        loser_id = (
            conflict.mod_b_id if winner_id == conflict.mod_a_id else conflict.mod_a_id
        )
        loser = self.db.get(loser_id)
        if not loser:
            logger.warning(
                "Could not disable conflict loser between %s and %s: missing mod %s",
                conflict.mod_a_id,
                conflict.mod_b_id,
                loser_id,
            )
            return False
        loser.enabled = False
        self.db.update(loser)
        return True

    def summary_for_game(self, serial: str) -> dict:
        """
        Return a summary dict for the given PS2 game serial containing:
        ``total``, ``enabled``, ``disabled``, ``conflicts`` counts,
        and ``mods`` (list of ModInfo).

        Useful for the Library panel and dashboard game-specific views.
        """
        serial = (serial or "").upper()
        mods = [m for m in self.db.all() if (m.game_id or "").upper() == serial]
        enabled = [m for m in mods if m.enabled]
        disabled = [m for m in mods if not m.enabled]
        conflicts = self.detect_conflicts()
        mod_ids = {m.id for m in mods}
        game_conflicts = [
            c for c in conflicts
            if c.mod_a_id in mod_ids or c.mod_b_id in mod_ids
        ]
        return {
            "total": len(mods),
            "enabled": len(enabled),
            "disabled": len(disabled),
            "conflicts": len(game_conflicts),
            "mods": mods,
        }

    # ------------------------------------------------------------------
    # Helpers
    # ------------------------------------------------------------------

    @staticmethod
    def _list_files(directory: Path) -> List[str]:
        """Return relative file paths inside *directory*."""
        result = []
        if directory.is_dir():
            for f in directory.rglob("*"):
                if f.is_file():
                    result.append(str(f.relative_to(directory)))
        return result

    @staticmethod
    def file_hash(path: str) -> str:
        """SHA-256 hash of a file (first 64KB for performance)."""
        h = hashlib.sha256()
        try:
            with open(path, "rb") as f:
                h.update(f.read(65536))
        except OSError as exc:
            logger.warning("Could not hash file %s: %s", path, exc)
            return ""
        return h.hexdigest()
