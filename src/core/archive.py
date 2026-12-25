"""Archive extraction utilities for PS2 Mod Manager.

Supports:
  - .zip  (Python stdlib zipfile — always available)
  - .7z   (py7zr — optional, graceful fallback if not installed)
  - .rar  (rarfile + unrar — optional, helpful error if not installed)
  - Multi-part archives (common for large PS2 texture packs):
      * Named zip parts:   Pack_Part1.zip, Pack_Part2.zip, …  (extract each)
      * 7-zip volumes:     Pack.7z.001, Pack.7z.002, …        (py7zr handles)
      * Zip split volumes: Pack.z01, Pack.z02, …Pack.zip       (concatenation)

Usage:
    from src.core.archive import extract_archive, is_archive
    if is_archive(path):
        extract_archive(path, dest_dir)

    # Multi-part helpers:
    from src.core.archive import is_multipart_archive, find_multipart_parts, check_multipart_completeness
    if is_multipart_archive(path):
        ok, parts, missing = check_multipart_completeness(path)
"""

import logging
import errno
import os
import re as _re
import secrets
import shutil
import stat
import subprocess
import sys
import tempfile
import zipfile
from pathlib import Path, PurePosixPath, PureWindowsPath
from typing import List, Optional, Tuple

logger = logging.getLogger(__name__)


class ArchiveError(Exception):
    pass


# ---------------------------------------------------------------------------
# Extension sets
# ---------------------------------------------------------------------------

# Extensions recognised as archives
_ZIP_EXTS = {".zip"}
_7Z_EXTS = {".7z"}
_ARCHIVE_EXTS = _ZIP_EXTS | _7Z_EXTS | {".rar"}

# ---------------------------------------------------------------------------
# Multi-part archive pattern detection
# ---------------------------------------------------------------------------

# Named zip/7z parts: Pack_Part1.zip · Pack Part 2.7z · Pack-pt3.zip
_NAMED_PART_RE = _re.compile(
    r"^(?P<base>.+?)[\s_\-]+p(?:ar)?t[\s_\-]*(?P<num>\d+)\.(?P<ext>zip|7z)$",
    _re.IGNORECASE,
)

# 7-zip multi-volume: Pack.7z.001, Pack.7z.002 …
_7Z_MULTI_RE = _re.compile(r"^(?P<base>.+\.7z)\.(?P<num>\d{3,})$", _re.IGNORECASE)

# Multipart RAR: Pack.part1.rar, Pack.part01.rar, …
_RAR_MULTI_RE = _re.compile(
    r"^(?P<base>.+)\.part(?P<num>\d+)\.rar$", _re.IGNORECASE,
)

# Zip split volumes: Pack.z01, Pack.z02 …  (final piece is Pack.zip)
_ZIP_SPLIT_RE = _re.compile(r"^(?P<base>.+)\.z(?P<num>\d{2,})$", _re.IGNORECASE)
# Extraction remains useful for large texture packs while bounding pathological
# metadata and providing a common preflight path for every archive format.
_MAX_ARCHIVE_MEMBERS = 1_000_000
_MAX_UNCOMPRESSED_SIZE = 1 << 40
_WINDOWS_RESERVED_NAMES = frozenset({
    "CON", "PRN", "AUX", "NUL", "CONIN$", "CONOUT$",
    *(f"COM{number}" for number in range(1, 10)),
    *(f"LPT{number}" for number in range(1, 10)),
})


def is_multipart_archive(path: str) -> bool:
    """Return True if *path* matches a recognised multi-part archive naming convention.

    Recognised patterns
    -------------------
    * ``Pack_Part1.zip`` / ``Pack_Part2.7z`` — named parts (extract each independently)
    * ``Pack.7z.001`` / ``Pack.7z.002``      — 7-zip multi-volume (extract first part)
    * ``Pack.z01`` / ``Pack.z02``             — zip split volumes
    """
    name = Path(path).name
    return bool(
        _NAMED_PART_RE.match(name)
        or _7Z_MULTI_RE.match(name)
        or _RAR_MULTI_RE.match(name)
        or is_zip_split_archive(path)
    )


def is_zip_split_archive(path: str) -> bool:
    """Return True if *path* is a volume of a split ZIP archive."""
    parsed = _ZIP_SPLIT_RE.match(Path(path).name)
    if parsed:
        return True
    p = Path(path)
    if p.suffix.lower() != ".zip":
        return False
    return bool(_zip_split_candidates(p.parent, p.stem))


def _zip_split_candidates(parent: Path, base: str) -> List[Tuple[int, str]]:
    try:
        candidates = []
        for item in parent.iterdir():
            if not item.is_file():
                continue
            parsed = _ZIP_SPLIT_RE.match(item.name)
            if parsed and parsed.group("base").casefold() == base.casefold():
                candidates.append((int(parsed.group("num")), str(item)))
        return sorted(candidates)
    except OSError as exc:
        logger.warning("Could not inspect split ZIP volumes in %s: %s", parent, exc)
        return []


def _parse_multipart(path: str) -> Optional[Tuple]:
    """Return ``(parent, base, part_num, kind)`` or ``None`` if not multi-part.

    *kind* identifies named ZIP/7z/RAR pieces, 7z volumes, or split ZIP volumes.
    """
    p = Path(path)
    name = p.name
    parent = p.parent

    m = _NAMED_PART_RE.match(name)
    if m:
        kind = "named_7z" if m.group("ext").lower() == "7z" else "named_zip"
        return parent, m.group("base"), int(m.group("num")), kind

    m = _7Z_MULTI_RE.match(name)
    if m:
        return parent, m.group("base"), int(m.group("num")), "7z_multi"

    m = _RAR_MULTI_RE.match(name)
    if m:
        return parent, m.group("base"), int(m.group("num")), "rar_multi"

    m = _ZIP_SPLIT_RE.match(name)
    if m:
        return parent, m.group("base"), int(m.group("num")), "zip_split"

    return None


def find_multipart_parts(path: str) -> List[str]:
    """Return a sorted list of all sibling part-files for *path*'s archive set.

    Given e.g. ``/mods/Pack_Part1.zip`` this scans the same directory for
    ``Pack_Part2.zip``, ``Pack_Part3.zip`` etc. and returns them all sorted
    by part number.  Returns ``[]`` if *path* is not a multi-part archive.
    """
    parsed = _parse_multipart(path)
    if parsed is None:
        p = Path(path)
        if p.suffix.lower() != ".zip":
            return []
        candidates = _zip_split_candidates(p.parent, p.stem)
        if not candidates:
            return []
        parent, base, kind = p.parent, p.stem, "zip_split"
    else:
        parent, base, _num, kind = parsed

    found: List[Tuple[int, str]] = []
    final = None
    try:
        for f in parent.iterdir():
            if not f.is_file():
                continue
            if kind == "zip_split" and f.name.casefold() == (base + ".zip").casefold():
                final = str(f)
            fp = _parse_multipart(str(f))
            if fp is None:
                continue
            f_parent, f_base, f_num, f_kind = fp
            # Must be same kind and same base name (case-insensitive)
            if f_kind == kind and f_base.lower() == base.lower():
                found.append((f_num, str(f)))
    except OSError as exc:
        logger.warning("Could not inspect multipart archive parts for %s: %s", path, exc)

    found.sort(key=lambda x: x[0])
    return [p for _, p in found] + ([final] if final else [])


def check_multipart_completeness(path: str) -> Tuple[bool, List[str], int]:
    """Check whether all consecutive parts of a multi-part archive are present.

    Returns ``(is_complete, found_parts, missing_count)`` where:

    * ``is_complete``  – True when found parts form a gapless sequence starting at 1.
    * ``found_parts``  – sorted list of found part file paths (including *path* itself).
    * ``missing_count`` – estimated number of missing parts (0 when complete).
    """
    parts = find_multipart_parts(path)
    if not parts:
        if is_multipart_archive(path):
            return False, [], 1
        return True, [path], 0

    nums: List[int] = []
    for p in parts:
        parsed = _parse_multipart(p)
        if parsed:
            nums.append(parsed[2])

    if not nums:
        return False, parts, 1

    duplicates = _duplicate_part_numbers(parts)
    if duplicates:
        return False, parts, max(1, sum(len(names) - 1 for names in duplicates.values()))

    part_numbers = set(nums)
    valid_numbers = {num for num in part_numbers if num > 0}
    missing = max(valid_numbers, default=0) - len(valid_numbers)
    if not valid_numbers or 0 in part_numbers:
        missing += 1
    if len(nums) != len(part_numbers):
        missing += 1
    if is_zip_split_archive(path) and all(_parse_multipart(p) for p in parts):
        missing += 1
    return missing == 0, parts, missing


def _duplicate_part_numbers(parts: List[str]):
    """Return duplicated numbered siblings, keyed by their numeric part number."""
    numbers = {}
    for part in parts:
        parsed = _parse_multipart(part)
        if parsed is not None:
            numbers.setdefault(parsed[2], []).append(part)
    return {number: siblings for number, siblings in numbers.items() if len(siblings) > 1}


def _reject_duplicate_part_numbers(parts: List[str]) -> None:
    duplicates = _duplicate_part_numbers(parts)
    if not duplicates:
        return
    details = "; ".join(
        f"part {number}: {', '.join(Path(part).name for part in siblings)}"
        for number, siblings in sorted(duplicates.items())
    )
    raise ArchiveError(
        f"Duplicate multipart part number(s) detected ({details}). "
        "Keep exactly one sibling file for each part number."
    )


# ---------------------------------------------------------------------------
# Public API
# ---------------------------------------------------------------------------

def is_archive(path: str) -> bool:
    """Return True if *path* has a recognised archive extension (including multi-part)."""
    p = Path(path)
    if p.suffix.lower() in _ARCHIVE_EXTS:
        return True
    return is_multipart_archive(path)


def extract_archive(source_path: str, dest_dir: str) -> List[str]:
    """Extract *source_path* into *dest_dir*.

    Handles multi-part archives automatically:

    * **Named zip parts** (``Pack_Part1.zip``, ``Pack_Part2.zip`` …): every sibling
      part in the same folder is extracted in order into *dest_dir*.
    * **7-zip multi-volume** (``Pack.7z.001``): ``py7zr`` resolves sibling volumes
      automatically — only the first part needs to be passed.
    * **Zip split volumes** (``Pack.z01`` …): not natively supported; a helpful
      ``ArchiveError`` is raised explaining how to manually reassemble.

    Returns a combined list of relative paths of all extracted files.
    Raises :class:`ArchiveError` on failure.

    Notes
    -----
    - ZIP files are extracted using the Python stdlib ``zipfile`` module.
    - 7z files are extracted using ``py7zr`` if installed.
    - RAR files are not supported natively.
    - Archive members with absolute or path-traversal names are rejected.
    """
    src = Path(source_path)
    dest = Path(dest_dir)
    dest.mkdir(parents=True, exist_ok=True)

    # ── Multi-part archives ──────────────────────────────────────────────────
    if is_multipart_archive(source_path):
        if is_zip_split_archive(source_path):
            complete, parts, missing = check_multipart_completeness(source_path)
            _reject_duplicate_part_numbers(parts)
            final_zip = next(
                (Path(part) for part in parts if Path(part).suffix.lower() == ".zip"),
                None,
            )
            if not complete or final_zip is None:
                raise ArchiveError(
                    f"Split ZIP archive is incomplete ({missing} missing part(s) detected). "
                    "Ensure all .zNN volumes and the final .zip file are in the same folder."
                )
            return _extract_split_zip(final_zip, dest)

        parsed = _parse_multipart(source_path)
        kind = parsed[3] if parsed else ""

        if kind in ("7z_multi", "rar_multi"):
            complete, parts, missing = check_multipart_completeness(source_path)
            _reject_duplicate_part_numbers(parts)
            parsed_parts = [_parse_multipart(part) for part in parts]
            first_number = min(
                (item[2] for item in parsed_parts if item is not None),
                default=0,
            )
            if not complete or not parsed or parsed[2] != first_number:
                raise ArchiveError(
                    f"Multi-part archive is incomplete ({missing} missing part(s) detected). "
                    "Keep every numbered volume together and start with part 1."
                )
        if kind == "7z_multi":
            # py7zr finds sibling volumes automatically from the first-part path
            return _extract_7z(src, dest)

        if kind == "rar_multi":
            return _extract_rar(src, dest)

        if kind in ("named_zip", "named_7z"):
            complete, parts, missing = check_multipart_completeness(source_path)
            _reject_duplicate_part_numbers(parts)
            if not complete or src not in (Path(part) for part in parts):
                raise ArchiveError(
                    f"Multi-part archive is incomplete or unavailable ({missing} missing part(s) detected). "
                    "Ensure all parts are in the same folder before importing."
                )
            _preflight_named_parts(parts, dest)
            all_extracted: List[str] = []
            # Validate and extract every piece into a private staging tree first.
            # Publishing each archive as it is processed can leave an installed
            # texture pack partially overwritten if a later piece is corrupt.
            with tempfile.TemporaryDirectory(prefix="ps2mod_multipart_") as staging:
                staging_path = Path(staging)
                for part in parts:
                    part_path = Path(part)
                    if not part_path.exists():
                        raise ArchiveError(
                            f"Multi-part archive piece not found: {part_path.name}\n"
                            "Ensure all parts are in the same folder before importing."
                        )
                    if part_path.suffix.lower() == ".zip":
                        all_extracted.extend(_extract_zip(part_path, staging_path))
                    elif part_path.suffix.lower() == ".7z":
                        all_extracted.extend(_extract_7z(part_path, staging_path))
                _validate_member_collisions((name, False) for name in all_extracted)
                try:
                    _publish_regular_extraction(staging_path, dest)
                except OSError as exc:
                    raise ArchiveError(f"Could not publish multi-part archive contents: {exc}") from exc
            return all_extracted

    # ── Standard single-file archives ───────────────────────────────────────
    ext = src.suffix.lower()

    if ext == ".zip":
        return _extract_zip(src, dest)
    elif ext == ".7z":
        return _extract_7z(src, dest)
    elif ext == ".rar":
        return _extract_rar(src, dest)
    else:
        raise ArchiveError(f"Unsupported archive format: {ext!r}")


def _extract_split_zip(src: Path, dest: Path) -> List[str]:
    """Extract a complete split ZIP through an installed 7-Zip executable."""
    executable = next(
        (candidate for name in ("7z", "7zz", "7za", "7z.exe")
         if (candidate := shutil.which(name))),
        None,
    )
    if not executable:
        raise ArchiveError(
            "Extracting split ZIP volumes requires 7-Zip (7z/7zz/7za) on PATH. "
            "Install 7-Zip or reassemble the archive manually."
        )

    extracted: List[str] = []
    with tempfile.TemporaryDirectory(prefix="ps2mod_split_zip_") as staging:
        try:
            with tempfile.TemporaryFile(mode="w+t", encoding="utf-8") as log_file:
                result = subprocess.run(
                    [executable, "x", "-y", "-snl-", "-snh-", f"-o{staging}", str(src)],
                    stdout=log_file,
                    stderr=subprocess.STDOUT,
                    timeout=_split_zip_timeout(src),
                    check=False,
                )
                log_file.seek(0, os.SEEK_END)
                log_file.seek(max(0, log_file.tell() - 4000))
                output = log_file.read().strip()
        except (OSError, subprocess.TimeoutExpired) as exc:
            raise ArchiveError(f"7-Zip could not extract split ZIP: {exc}") from exc
        if result.returncode:
            detail = output or "unknown extraction error"
            raise ArchiveError(f"7-Zip could not extract split ZIP: {detail}")

        staging_root = Path(staging).resolve()
        destination_root = dest.resolve()
        staged_files = []
        staged_entries = []
        staged_members = []
        for item in Path(staging).rglob("*"):
            relative = item.relative_to(staging).as_posix()
            if not _safe_name(relative):
                raise ArchiveError(f"Split ZIP contains an unsafe path: {relative!r}")
            if item.is_symlink():
                raise ArchiveError(f"Split ZIP contains a symbolic link: {relative}")
            try:
                item.resolve().relative_to(staging_root)
            except ValueError as exc:
                raise ArchiveError(f"Split ZIP contains an unsafe path: {item}") from exc
            if item.is_dir():
                staged_entries.append((relative, True))
                staged_members.append((relative, True, None))
            elif item.is_file():
                staged_files.append(item)
                staged_entries.append((relative, False))
                staged_members.append((relative, False, item.stat().st_size))
        _validate_member_collisions(staged_entries)
        _preflight_member_entries(
            staged_members, dest, src.name, check_staging_space=False
        )

        planned_outputs = []
        for item in staged_files:
            relative = item.relative_to(staging)
            destination = dest / relative
            try:
                destination.parent.mkdir(parents=True, exist_ok=True)
                destination.resolve().relative_to(destination_root)
            except ValueError as exc:
                raise ArchiveError(f"Destination path escapes target folder: {relative}") from exc
            except OSError as exc:
                raise ArchiveError(f"Could not prepare destination for {relative}: {exc}") from exc
            if destination.exists() and destination.is_dir() and not destination.is_symlink():
                raise ArchiveError(f"Cannot replace destination directory with file: {relative}")
            planned_outputs.append((relative, destination, item))

        staged_outputs = []
        try:
            for relative, destination, item in planned_outputs:
                fd, temporary = tempfile.mkstemp(dir=destination.parent, suffix=".tmp")
                os.close(fd)
                try:
                    shutil.copy2(item, temporary)
                except OSError as exc:
                    Path(temporary).unlink(missing_ok=True)
                    raise ArchiveError(f"Could not prepare extracted file {relative}: {exc}") from exc
                staged_outputs.append((relative, destination, Path(temporary)))
        except Exception:
            for _relative, _destination, prepared in staged_outputs:
                try:
                    prepared.unlink(missing_ok=True)
                except OSError as cleanup_exc:
                    logger.warning("Could not remove staged output %s: %s", prepared, cleanup_exc)
            raise

        published = []
        try:
            for relative, destination, temporary in staged_outputs:
                backup = None
                if destination.exists() or destination.is_symlink():
                    fd, backup_name = tempfile.mkstemp(dir=destination.parent, suffix=".backup")
                    os.close(fd)
                    backup = Path(backup_name)
                    backup.unlink()
                    os.replace(destination, backup)
                try:
                    os.replace(temporary, destination)
                except OSError:
                    if backup is not None and backup.exists():
                        try:
                            os.replace(backup, destination)
                        except OSError:
                            published.append((destination, backup))
                    raise
                published.append((destination, backup))
                extracted.append(relative.as_posix())
        except OSError as exc:
            for destination, backup in reversed(published):
                try:
                    if destination.exists() or destination.is_symlink():
                        destination.unlink()
                    if backup is not None and backup.exists():
                        os.replace(backup, destination)
                except OSError as rollback_exc:
                    logger.error("Could not roll back split ZIP output %s: %s", destination, rollback_exc)
            for _relative, _destination, temporary in staged_outputs:
                try:
                    temporary.unlink(missing_ok=True)
                except OSError as cleanup_exc:
                    logger.warning("Could not remove staged output %s: %s", temporary, cleanup_exc)
            raise ArchiveError(f"Could not publish split ZIP contents: {exc}") from exc

        for _destination, backup in published:
            if backup is not None:
                try:
                    backup.unlink(missing_ok=True)
                except OSError as exc:
                    logger.warning("Could not remove replaced split ZIP backup %s: %s", backup, exc)
    return extracted


def _split_zip_timeout(src: Path) -> float:
    """Scale extraction allowance with archive size while retaining a hard cap."""
    volumes = find_multipart_parts(str(src))
    total_bytes = 0
    for volume in volumes:
        try:
            total_bytes += Path(volume).stat().st_size
        except OSError:
            continue
    estimated = 300 + 2 * total_bytes / (1024 * 1024)
    return min(24 * 60 * 60, max(300, estimated))


# ---------------------------------------------------------------------------
# Internal helpers
# ---------------------------------------------------------------------------

def _validate_member_collisions(members) -> None:
    """Reject duplicate or case-insensitively conflicting archive paths."""
    root = {"spelling": "", "entry": None, "children": {}}
    for member_path, is_directory in members:
        parts = [
            part for part in member_path.replace("\\", "/").split("/")
            if part not in ("", ".")
        ]
        if not parts:
            continue
        node = root
        for index, part in enumerate(parts):
            if node["entry"] is False:
                raise ArchiveError(f"Archive file conflicts with a nested path: {member_path!r}")
            folded = part.casefold()
            child = node["children"].get(folded)
            if child is None:
                child = {"spelling": part, "entry": None, "children": {}}
                node["children"][folded] = child
            elif child["spelling"] != part:
                raise ArchiveError(
                    f"Archive contains case-insensitive directory ambiguity: {member_path!r}"
                )
            node = child

        if node["entry"] is not None:
            raise ArchiveError(
                f"Archive contains duplicate or case-insensitive paths: {member_path!r}"
            )
        if not is_directory and node["children"]:
            raise ArchiveError(f"Archive file conflicts with a nested path: {member_path!r}")
        node["entry"] = is_directory


def _safe_name(member_path: str) -> bool:
    """Return True if *member_path* is safe to extract (no absolute paths or
    path traversal sequences).

    Checks are performed on the raw string as well as on the parsed ``Path``
    object so that backslash-based traversal sequences (e.g. ``..\\evil.txt``)
    are rejected on POSIX systems where ``pathlib`` treats ``\\`` as a literal
    character rather than a path separator.
    """
    # Reject any path that contains a backslash-encoded traversal sequence.
    # On Linux, Path('..\\foo').parts == ('..\\foo',), which does NOT expose
    # the '..' component, so we must check the raw string first.
    if "\\" in member_path:
        # Normalise backslashes to forward slashes and re-check.
        member_path = member_path.replace("\\", "/")
    p = Path(member_path)
    if PurePosixPath(member_path).is_absolute() or PureWindowsPath(member_path).root or PureWindowsPath(member_path).drive:
        return False
    for part in p.parts:
        if part in ("..", "."):
            if part == "..":
                return False
            continue
        if part.endswith((".", " ")) or any(char in part for char in '<>:"|?*'):
            return False
        device_name = part.split(".", 1)[0].rstrip(" .").upper()
        if device_name in _WINDOWS_RESERVED_NAMES:
            return False
    return True


def _normalise_macos_system_alias(path: Path, aliases=None) -> Path:
    """Translate only known macOS root aliases to their canonical directories."""
    if aliases is None:
        aliases = (
            (Path("/var"), Path("/private/var")),
            (Path("/tmp"), Path("/private/tmp")),
            (Path("/etc"), Path("/private/etc")),
        )
    path = Path(path)
    for alias, target in aliases:
        alias = Path(alias)
        target = Path(target)
        try:
            relative = path.relative_to(alias)
        except ValueError:
            continue
        try:
            if alias.is_symlink() and alias.resolve(strict=True) == target.resolve(strict=True):
                return target / relative
        except OSError:
            continue
    return path


def _open_publish_parent(path: Path):
    """Open or create a publication parent without following POSIX links."""
    path = Path(os.path.abspath(path))
    if sys.platform == "darwin":
        # macOS exposes trusted system directories through root-level symlinks
        # (notably /var -> /private/var); traverse their canonical targets while
        # retaining no-follow checks for every user-controlled path component.
        path = _normalise_macos_system_alias(path)
    if (os.name != "posix" or not hasattr(os, "O_NOFOLLOW")
            or os.open not in os.supports_dir_fd or os.mkdir not in os.supports_dir_fd):
        current = Path(path.anchor)
        for component in path.parts[1:]:
            current /= component
            if current.is_symlink() or getattr(current, "is_junction", lambda: False)():
                raise ArchiveError(f"Destination contains a link: {current}")
            try:
                current.mkdir()
            except FileExistsError:
                pass
            if not current.is_dir():
                raise ArchiveError(f"Destination is not a directory: {current}")
        return None

    flags = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | os.O_NOFOLLOW
    descriptor = os.open(path.anchor, flags)
    try:
        for component in path.parts[1:]:
            try:
                next_descriptor = os.open(component, flags, dir_fd=descriptor)
            except FileNotFoundError:
                os.mkdir(component, dir_fd=descriptor)
                next_descriptor = os.open(component, flags, dir_fd=descriptor)
            except OSError as exc:
                if exc.errno in (errno.ELOOP, errno.ENOTDIR):
                    raise ArchiveError(f"Destination contains a link or non-directory: {component}") from exc
                raise
            os.close(descriptor)
            descriptor = next_descriptor
        return descriptor
    except Exception:
        os.close(descriptor)
        raise


def _publish_parent_matches(path: Path, parent_fd) -> bool:
    check_fd = None
    try:
        check_fd = _open_publish_parent(path)
        if parent_fd is None:
            return True
        expected, actual = os.fstat(parent_fd), os.fstat(check_fd)
        return (expected.st_dev, expected.st_ino) == (actual.st_dev, actual.st_ino)
    except (OSError, ArchiveError):
        return False
    finally:
        if check_fd is not None:
            os.close(check_fd)


def _publish_file(staged: Path, target: Path) -> None:
    parent_fd = _open_publish_parent(target.parent)
    temp_name = None
    temp_path = None
    try:
        if parent_fd is not None:
            try:
                before = os.stat(target.name, dir_fd=parent_fd, follow_symlinks=False)
            except FileNotFoundError:
                before = None
        else:
            try:
                before = target.lstat()
            except FileNotFoundError:
                before = None
        if before is not None and not stat.S_ISREG(before.st_mode):
            raise ArchiveError(f"Destination type conflicts with archive entry: {target}")

        if parent_fd is not None:
            flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW
            for _attempt in range(10):
                temp_name = f".{target.name}.{secrets.token_hex(8)}.tmp"
                try:
                    fd = os.open(temp_name, flags, 0o600, dir_fd=parent_fd)
                    break
                except FileExistsError:
                    continue
            else:
                raise ArchiveError("Could not allocate a temporary extraction file")
            output = os.fdopen(fd, "wb")
        else:
            fd, temp_path = tempfile.mkstemp(dir=target.parent, suffix=".tmp")
            temp_name = Path(temp_path).name
            output = os.fdopen(fd, "wb")
        with output, staged.open("rb") as source:
            shutil.copyfileobj(source, output)
            output.flush()
            source_stat = staged.stat()
            if hasattr(os, "fchmod"):
                os.fchmod(output.fileno(), source_stat.st_mode & 0o7777)
            if os.utime in os.supports_fd:
                os.utime(output.fileno(), ns=(source_stat.st_atime_ns, source_stat.st_mtime_ns))
            elif temp_path:
                os.utime(temp_path, ns=(source_stat.st_atime_ns, source_stat.st_mtime_ns))
            os.fsync(output.fileno())

        if not _publish_parent_matches(target.parent, parent_fd):
            raise ArchiveError(f"Destination parent changed during extraction: {target.parent}")
        if parent_fd is not None:
            try:
                current = os.stat(target.name, dir_fd=parent_fd, follow_symlinks=False)
                current_identity = (current.st_dev, current.st_ino, current.st_mode,
                                   current.st_size, current.st_mtime_ns, current.st_ctime_ns)
            except FileNotFoundError:
                current_identity = None
            before_identity = None if before is None else (
                before.st_dev, before.st_ino, before.st_mode,
                before.st_size, before.st_mtime_ns, before.st_ctime_ns,
            )
        else:
            try:
                current = target.lstat()
                current_identity = (current.st_dev, current.st_ino, current.st_mode,
                                    current.st_size, current.st_mtime_ns, current.st_ctime_ns)
            except FileNotFoundError:
                current_identity = None
            before_identity = None if before is None else (
                before.st_dev, before.st_ino, before.st_mode,
                before.st_size, before.st_mtime_ns, before.st_ctime_ns,
            )
        if current_identity != before_identity:
            raise ArchiveError(f"Destination changed during extraction: {target}")
        if parent_fd is not None:
            os.replace(temp_name, target.name, src_dir_fd=parent_fd, dst_dir_fd=parent_fd)
            try:
                os.fsync(parent_fd)
            except OSError:
                pass
        else:
            os.replace(temp_path, target)
    finally:
        if temp_name is not None:
            try:
                if parent_fd is not None:
                    os.unlink(temp_name, dir_fd=parent_fd)
                elif temp_path:
                    Path(temp_path).unlink(missing_ok=True)
            except FileNotFoundError:
                pass
        if parent_fd is not None:
            os.close(parent_fd)


def _publish_directory(target: Path) -> None:
    parent_fd = _open_publish_parent(target.parent)
    try:
        if parent_fd is not None:
            try:
                os.mkdir(target.name, dir_fd=parent_fd)
            except FileExistsError:
                pass
            try:
                directory_fd = os.open(
                    target.name,
                    os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | os.O_NOFOLLOW,
                    dir_fd=parent_fd,
                )
            except OSError as exc:
                if exc.errno in (errno.ELOOP, errno.ENOTDIR):
                    raise ArchiveError(f"Destination contains a link or non-directory: {target}") from exc
                raise
            os.close(directory_fd)
            if not _publish_parent_matches(target.parent, parent_fd):
                raise ArchiveError(f"Destination parent changed during extraction: {target.parent}")
        else:
            if target.is_symlink() or getattr(target, "is_junction", lambda: False)():
                raise ArchiveError(f"Destination contains a link: {target}")
            target.mkdir(exist_ok=True)
            if not target.is_dir():
                raise ArchiveError(f"Destination type conflicts with archive entry: {target}")
    finally:
        if parent_fd is not None:
            os.close(parent_fd)


def _publish_regular_extraction(staging: Path, dest: Path) -> None:
    """Publish a validated staging tree without following existing destination links."""
    dest = Path(os.path.abspath(dest))
    items = sorted(staging.rglob("*"), key=lambda item: len(item.parts))
    for item in items:
        relative = item.relative_to(staging).as_posix()
        if not _safe_name(relative):
            raise ArchiveError(f"Archive contains unsafe path: {relative!r}")
    _validate_member_collisions(
        (item.relative_to(staging).as_posix(), stat.S_ISDIR(item.lstat().st_mode))
        for item in items
    )
    for item in items:
        mode = item.lstat().st_mode
        if not (stat.S_ISDIR(mode) or stat.S_ISREG(mode)):
            raise ArchiveError(f"Archive contains a non-regular entry: {item.relative_to(staging)}")
        target = dest / item.relative_to(staging)
        if target.exists() and stat.S_ISDIR(mode) != target.is_dir():
            raise ArchiveError(f"Destination type conflicts with archive entry: {target}")
    for item in items:
        target = dest / item.relative_to(staging)
        if stat.S_ISDIR(item.lstat().st_mode):
            _publish_directory(target)
            continue
        _publish_file(item, target)


def _reliable_size(value) -> Optional[int]:
    return value if isinstance(value, int) and not isinstance(value, bool) and value >= 0 else None


def _validate_archive_component(component: str, member_name: str) -> None:
    """Reject names that alias or are invalid on Windows filesystems."""
    device_stem = component.split(".", 1)[0].rstrip(" .").upper()
    if (
        not component
        or component in (".", "..")
        or component[-1:] in (" ", ".")
        or any(ord(char) < 32 or char in '<>:"/\\|?*' for char in component)
        or device_stem in _WINDOWS_RESERVED_NAMES
    ):
        raise ArchiveError(
            f"Archive contains an unsafe Windows path component in {member_name!r}: "
            f"{component!r}"
        )


def _preflight_member_entries(
    entries, dest: Path, label: str, *, check_staging_space: bool = True
) -> None:
    """Validate all archive destinations and declared resource requirements."""
    if len(entries) > _MAX_ARCHIVE_MEMBERS:
        raise ArchiveError(
            f"Archive contains too many members ({len(entries)}; "
            f"limit is {_MAX_ARCHIVE_MEMBERS}): {label}"
        )

    destinations = {}
    spellings = {}
    descendant_counts = {}
    total_size = 0
    for member_name, is_dir, declared_size in entries:
        if not _safe_name(member_name):
            raise ArchiveError(
                "Archive contains an unsafe path (unsafe Windows path component "
                f"or traversal): {member_name!r}"
            )
        if _is_root_directory_entry(member_name, is_dir):
            continue

        normalized = member_name.replace("\\", "/")
        if is_dir and normalized.endswith("/"):
            normalized = normalized[:-1]
        components = tuple(normalized.split("/"))
        if not components:
            raise ArchiveError(f"Archive contains an empty member path: {member_name!r}")
        for component in components:
            _validate_archive_component(component, member_name)
        key = tuple(component.casefold() for component in components)

        for index in range(1, len(components) + 1):
            prefix_key = key[:index]
            spelling = components[:index]
            prior_spelling = spellings.get(prefix_key)
            if prior_spelling is not None and prior_spelling != spelling:
                raise ArchiveError(
                    "Archive contains a Windows-case-insensitive path collision: "
                    f"{'/'.join(prior_spelling)!r} and {'/'.join(spelling)!r}"
                )
            spellings[prefix_key] = spelling

        existing = destinations.get(key)
        if existing is not None:
            if (
                is_dir
                and existing[1]
                and spellings.get(key) == components
            ):
                continue
            raise ArchiveError(
                f"Archive contains duplicate member destination: {member_name!r} "
                f"(also {existing[0]!r})"
            )
        for index in range(1, len(key)):
            parent_key = key[:index]
            if destinations.get(parent_key, (None, True))[1] is False:
                raise ArchiveError(
                    f"Archive file/directory path conflict: {destinations[parent_key][0]!r} "
                    f"is a file, but {member_name!r} is below it"
                )
        if not is_dir and descendant_counts.get(key, 0):
            raise ArchiveError(
                f"Archive file/directory path conflict: {member_name!r} is a file "
                "and another member is below it"
            )

        destinations[key] = (member_name, bool(is_dir))
        for index in range(1, len(key)):
            parent_key = key[:index]
            descendant_counts[parent_key] = descendant_counts.get(parent_key, 0) + 1
        if not is_dir:
            size = _reliable_size(declared_size)
            if size is not None:
                total_size += size

    if total_size > _MAX_UNCOMPRESSED_SIZE:
        raise ArchiveError(
            f"Archive declares too much extracted data ({total_size} bytes; "
            f"limit is {_MAX_UNCOMPRESSED_SIZE}): {label}"
        )
    _check_archive_disk_space(total_size, dest, label, check_staging_space)


def _nearest_existing_path(path: Path) -> Path:
    candidate = Path(os.path.abspath(path))
    while not candidate.exists():
        parent = candidate.parent
        if parent == candidate:
            return candidate
        candidate = parent
    return candidate.parent if candidate.is_file() else candidate


def _check_archive_disk_space(
    required: int, dest: Path, label: str, check_staging_space: bool
) -> None:
    """Best-effort check for enough space on staging and publication filesystems."""
    if required <= 0:
        return
    locations = (Path(tempfile.gettempdir()), Path(dest)) if check_staging_space else (Path(dest),)
    device_requirements = {}
    device_paths = {}
    for location in locations:
        try:
            existing = _nearest_existing_path(location)
            device = existing.stat().st_dev
        except (OSError, AttributeError, TypeError):
            continue
        device_requirements[device] = device_requirements.get(device, 0) + required
        device_paths.setdefault(device, existing)

    for device, device_required in device_requirements.items():
        existing = device_paths[device]
        try:
            available = shutil.disk_usage(existing).free
        except (OSError, AttributeError, TypeError):
            continue
        if available < device_required:
            raise ArchiveError(
                f"Insufficient disk space for {label}: archive declares up to "
                f"{device_required} bytes for staging and publication, but only "
                f"{available} bytes are available at {existing}"
            )


def _zip_member_entries(members):
    entries = []
    for member in members:
        mode = member.external_attr >> 16
        unix_type = stat.S_IFMT(mode) if member.create_system == 3 else 0
        if unix_type not in (0, stat.S_IFREG, stat.S_IFDIR):
            raise ArchiveError(f"Archive contains a link or special file: {member.filename!r}")
        is_dir = member.is_dir() or (
            member.filename == "." and unix_type == stat.S_IFDIR
        )
        if unix_type and is_dir != (unix_type == stat.S_IFDIR):
            raise ArchiveError(f"Archive entry type is inconsistent: {member.filename!r}")
        entries.append((member.filename, is_dir, getattr(member, "file_size", None)))
    return entries


def _is_root_directory_entry(member_name: str, is_dir: bool) -> bool:
    return bool(is_dir and member_name in (".", "./"))


def _seven_zip_member_entries(members):
    entries = []
    for member in members:
        if (member.is_symlink or member.is_junction or member.is_socket
                or member.st_fmt not in (None, 0, stat.S_IFREG, stat.S_IFDIR)):
            raise ArchiveError(f"Archive contains a link or special file: {member.filename!r}")
        entries.append((
            member.filename,
            member.is_directory,
            getattr(member, "uncompressed", None),
        ))
    return entries


def _rar_member_entries(members, rarfile):
    entries = []
    for member in members:
        mode = getattr(member, "mode", None)
        unix_type = (
            stat.S_IFMT(mode) if isinstance(mode, int)
            and getattr(member, "host_os", None) == getattr(rarfile, "RAR_OS_UNIX", 3)
            else 0
        )
        if (member.is_symlink() or member.file_redir is not None
                or unix_type not in (0, stat.S_IFREG, stat.S_IFDIR)
                or not (member.is_file() or member.is_dir())):
            raise ArchiveError(f"Archive contains a link or special file: {member.filename!r}")
        entries.append((member.filename, member.is_dir(), getattr(member, "file_size", None)))
    return entries


def _inspect_archive_entries(src: Path):
    """Read member metadata without extracting any files."""
    ext = src.suffix.lower()
    if ext == ".zip":
        with zipfile.ZipFile(str(src), "r") as archive:
            return _zip_member_entries(archive.infolist())
    if ext == ".7z":
        try:
            import py7zr  # type: ignore[import]
        except ImportError:
            raise ArchiveError(
                "py7zr is required for .7z extraction.\n"
                "Install it with:  pip install py7zr"
            )
        with py7zr.SevenZipFile(str(src), mode="r") as archive:
            return _seven_zip_member_entries(list(archive.files))
    if ext == ".rar":
        try:
            import rarfile  # type: ignore[import]
        except ImportError:
            raise ArchiveError(
                "RAR extraction requires the 'rarfile' Python package.\n"
                "Install it with:  pip install rarfile"
            )
        with rarfile.RarFile(str(src)) as archive:
            return _rar_member_entries(archive.infolist(), rarfile)
    raise ArchiveError(f"Unsupported archive format for multipart preflight: {ext!r}")


def _preflight_named_parts(parts: List[str], dest: Path) -> None:
    entries = []
    for part in parts:
        try:
            entries.extend(_inspect_archive_entries(Path(part)))
        except ArchiveError:
            raise
        except Exception as exc:
            raise ArchiveError(
                f"Could not preflight multipart archive {Path(part).name}: {exc}"
            ) from exc
    _preflight_member_entries(entries, dest, "multipart archive")


def _extract_zip(src: Path, dest: Path) -> List[str]:
    """Extract a ZIP archive, rejecting unsafe member paths."""
    if not zipfile.is_zipfile(str(src)):
        raise ArchiveError(f"File does not appear to be a valid ZIP: {src.name}")

    extracted: List[str] = []
    try:
        with zipfile.ZipFile(str(src), "r") as zf:
            members = zf.infolist()
            member_entries = _zip_member_entries(members)
            _preflight_member_entries(member_entries, dest, src.name)
            with tempfile.TemporaryDirectory(prefix="ps2mod_zip_") as staging:
                for member, (member_name, is_dir, _size) in zip(members, member_entries):
                    if _is_root_directory_entry(member_name, is_dir):
                        continue
                    zf.extract(member, staging)
                    if not is_dir:
                        extracted.append(member_name)
                _publish_regular_extraction(Path(staging), dest)
    except zipfile.BadZipFile as exc:
        raise ArchiveError(f"Corrupt ZIP file: {exc}") from exc
    except OSError as exc:
        raise ArchiveError(f"Extraction failed: {exc}") from exc

    return extracted


def _extract_7z(src: Path, dest: Path) -> List[str]:
    """Extract a 7z archive (or first part of a 7z volume) using py7zr."""
    try:
        import py7zr  # type: ignore[import]
    except ImportError:
        raise ArchiveError(
            "py7zr is required for .7z extraction.\n"
            "Install it with:  pip install py7zr"
        )

    extracted: List[str] = []
    try:
        with py7zr.SevenZipFile(str(src), mode="r") as archive:
            members = list(archive.files)
            _preflight_member_entries(_seven_zip_member_entries(members), dest, src.name)
            with tempfile.TemporaryDirectory(prefix="ps2mod_7z_") as staging:
                archive.extractall(path=staging)
                _publish_regular_extraction(Path(staging), dest)
            extracted = [m.filename for m in members if not m.is_directory]
    except Exception as exc:
        if isinstance(exc, ArchiveError):
            raise
        logger.warning("7z extraction failed for %s: %s", src, exc)
        raise ArchiveError(f"7z extraction failed: {exc}") from exc

    return extracted


def _extract_rar(src: Path, dest: Path) -> List[str]:
    """Extract a RAR archive using the ``rarfile`` package (optional dependency).

    ``rarfile`` requires the ``unrar`` or ``bsdtar`` command-line tool to be
    installed on the system.  If neither the Python package nor the system tool
    is available, a helpful :class:`ArchiveError` is raised.

    Returns a list of relative paths of all extracted files.
    """
    try:
        import rarfile  # type: ignore[import]
    except ImportError:
        raise ArchiveError(
            "RAR extraction requires the 'rarfile' Python package.\n"
            "Install it with:  pip install rarfile\n"
            "You also need the 'unrar' command-line tool:\n"
            "  • Windows: download from https://www.rarlab.com/rar_add.htm\n"
            "  • Linux:   sudo apt install unrar\n"
            "  • macOS:   brew install rar\n\n"
            "Alternatively, extract the RAR manually and import the resulting folder."
        )

    extracted: List[str] = []
    try:
        with rarfile.RarFile(str(src)) as rf:
            members = rf.infolist()
            _preflight_member_entries(
                _rar_member_entries(members, rarfile), dest, src.name
            )
            with tempfile.TemporaryDirectory(prefix="ps2mod_rar_") as staging:
                rf.extractall(staging)
                _publish_regular_extraction(Path(staging), dest)
            extracted = [m.filename for m in members if not m.is_dir()]
    except rarfile.BadRarFile as exc:
        raise ArchiveError(f"Corrupt RAR file: {exc}") from exc
    except rarfile.RarCannotExec as exc:
        raise ArchiveError(
            f"RAR extraction tool not found: {exc}\n"
            "Install 'unrar' and ensure it is on your PATH."
        ) from exc
    except Exception as exc:
        if isinstance(exc, ArchiveError):
            raise
        logger.warning("RAR extraction failed for %s: %s", src, exc)
        raise ArchiveError(f"RAR extraction failed: {exc}") from exc

    return extracted
