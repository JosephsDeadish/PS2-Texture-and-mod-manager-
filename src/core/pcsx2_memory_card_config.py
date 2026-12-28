"""Confirmed, backup-preserving PCSX2 memory-card assignment updates."""

from dataclasses import dataclass
import hashlib
import os
from pathlib import Path
import re
import stat
import tempfile
import time


class PCSX2CardConfigError(Exception):
    """A PCSX2 card-configuration update could not safely proceed."""


_ALLOWED_SETTINGS = {
    "MemoryCards": re.compile(
        r"(?:Slot[12]_(?:Enable|Filename)|Multitap[12]_Slot[1-3]_(?:Enable|Filename))\Z",
        re.IGNORECASE,
    ),
    "Pad": re.compile(r"MultitapPort[12]\Z", re.IGNORECASE),
}
_SECTION = re.compile(r"^\s*\[([^\]]+)\]\s*(?:[;#].*)?$")
_KEY = re.compile(r"^\s*([^=:#;\s][^=:]*?)\s*=\s*(.*)$")
_MAX_CONFIG_BYTES = 1024 * 1024


@dataclass(frozen=True)
class PCSX2CardConfigPreview:
    config_path: str
    scope: str
    game_settings_path: str
    confidence: str
    original_identity: tuple
    original_bytes: bytes
    updated_bytes: bytes
    changes: tuple


def _read_identity(path):
    path = Path(path)
    try:
        before = path.lstat()
        if not stat.S_ISREG(before.st_mode) or stat.S_ISLNK(before.st_mode):
            raise PCSX2CardConfigError("PCSX2 configuration must be a regular, non-linked file.")
        if before.st_size > _MAX_CONFIG_BYTES:
            raise PCSX2CardConfigError("PCSX2 configuration exceeds the 1 MiB edit limit.")
        flags = os.O_RDONLY | getattr(os, "O_BINARY", 0) | getattr(os, "O_NOFOLLOW", 0)
        fd = os.open(path, flags)
        try:
            opened = os.fstat(fd)
            identity = _stat_identity(opened)
            if identity != _stat_identity(before):
                raise PCSX2CardConfigError("PCSX2 configuration changed while opening.")
            chunks = []
            total = 0
            while True:
                chunk = os.read(fd, min(64 * 1024, _MAX_CONFIG_BYTES + 1 - total))
                if not chunk:
                    break
                chunks.append(chunk)
                total += len(chunk)
                if total > _MAX_CONFIG_BYTES:
                    raise PCSX2CardConfigError("PCSX2 configuration exceeds the 1 MiB edit limit.")
            after = os.fstat(fd)
        finally:
            os.close(fd)
        current = path.lstat()
        if (_stat_identity(after) != identity
                or _stat_identity(current) != identity):
            raise PCSX2CardConfigError("PCSX2 configuration changed while being read.")
        content = b"".join(chunks)
        return (*identity, hashlib.sha256(content).digest()), content
    except PCSX2CardConfigError:
        raise
    except OSError as exc:
        raise PCSX2CardConfigError(f"Could not read PCSX2 configuration: {exc}") from exc


def _stat_identity(info):
    return (
        info.st_dev, info.st_ino, info.st_mode, info.st_size,
        info.st_mtime_ns, info.st_ctime_ns,
    )


def _normalize_changes(changes):
    if not isinstance(changes, dict) or not changes:
        raise PCSX2CardConfigError("Specify at least one PCSX2 card setting to change.")
    normalized = {}
    for section, options in changes.items():
        if not isinstance(section, str) or section.casefold() not in {
            name.casefold() for name in _ALLOWED_SETTINGS
        } or not isinstance(options, dict) or not options:
            raise PCSX2CardConfigError("Only supported PCSX2 card and multitap settings can be edited.")
        canonical_section = next(
            name for name in _ALLOWED_SETTINGS if name.casefold() == section.casefold()
        )
        for key, value in options.items():
            if not isinstance(key, str) or not _ALLOWED_SETTINGS[canonical_section].fullmatch(key):
                raise PCSX2CardConfigError(f"Unsupported PCSX2 card setting: {key!r}.")
            if key.casefold().endswith("_enable") or canonical_section.casefold() == "pad":
                if type(value) is not bool:
                    raise PCSX2CardConfigError(f"{key} must be a Boolean value.")
                encoded = "true" if value else "false"
            else:
                if not isinstance(value, str) or len(value) > 4096:
                    raise PCSX2CardConfigError(f"{key} must be a path string of at most 4096 characters.")
                if any(ord(char) < 32 or ord(char) == 127 for char in value):
                    raise PCSX2CardConfigError(f"{key} contains a control character.")
                encoded = value
            normalized.setdefault(canonical_section, {})[key] = encoded
    return normalized


def _edit_ini(content, changes):
    if content.startswith(b"\xef\xbb\xbf"):
        bom, body = b"\xef\xbb\xbf", content[3:]
    else:
        bom, body = b"", content
    try:
        text = body.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise PCSX2CardConfigError("PCSX2 configuration is not valid UTF-8.") from exc
    newline = "\r\n" if "\r\n" in text else "\n"
    lines = text.splitlines()
    if text and (text.endswith("\n") or text.endswith("\r")):
        pass
    sections = {}
    current = None
    for index, line in enumerate(lines):
        if line.lstrip().startswith(("#", ";")) or not line.strip():
            continue
        match = _SECTION.fullmatch(line)
        if match:
            current = match.group(1).strip().casefold()
            sections.setdefault(current, []).append(index)
        elif line.lstrip().startswith("["):
            raise PCSX2CardConfigError("Malformed INI section; no configuration changes were made.")

    insertions = []
    for section, options in changes.items():
        section_key = section.casefold()
        indexes = sections.get(section_key, [])
        if len(indexes) > 1:
            raise PCSX2CardConfigError(
                f"PCSX2 configuration contains duplicate [{section}] sections."
            )
        if not indexes:
            insertions.append((section, options))
            continue
        section_index = indexes[0]
        end = next(
            (i for i in range(section_index + 1, len(lines))
             if _SECTION.fullmatch(lines[i])),
            len(lines),
        )
        existing = {}
        for i in range(section_index + 1, end):
            line = lines[i]
            if line.lstrip().startswith(("#", ";")) or not line.strip():
                continue
            match = _KEY.fullmatch(line)
            if not match:
                raise PCSX2CardConfigError(
                    f"Cannot safely edit malformed content in [{section}]."
                )
            key = match.group(1).strip().casefold()
            if key in existing:
                raise PCSX2CardConfigError(
                    f"PCSX2 configuration contains duplicate [{section}] keys."
                )
            existing[key] = i
        missing = []
        for key, value in options.items():
            index = existing.get(key.casefold())
            if index is None:
                missing.append(f"{key} = {value}")
                continue
            line = lines[index]
            match = _KEY.fullmatch(line)
            equals = line.index("=")
            lines[index] = line[:equals + 1] + " " + value
        if missing:
            lines[end:end] = missing

    for section, options in insertions:
        if lines and lines[-1].strip():
            lines.append("")
        lines.append(f"[{section}]")
        lines.extend(f"{key} = {value}" for key, value in options.items())
    output = newline.join(lines)
    if text.endswith(("\n", "\r")):
        output += newline
    return bom + output.encode("utf-8")


def preview_pcsx2_card_config_edit(discovery, changes, *, scope="shared", game=None):
    """Prepare a narrow shared or unambiguous detected-CRC per-game update."""
    if not isinstance(discovery, dict):
        raise PCSX2CardConfigError("Refresh PCSX2 configuration discovery before editing.")
    scope = str(scope).casefold()
    if scope == "shared":
        path = str(discovery.get("config_path", "") or "")
        game_path = ""
        confidence = ""
    elif scope == "per_game":
        if game is None:
            raise PCSX2CardConfigError("Select a game before editing per-game settings.")
        from .pcsx2_layout import match_pcsx2_game_settings
        matches = match_pcsx2_game_settings(game, discovery.get("game_settings", []))
        if len(matches) != 1 or matches[0].get("match_confidence") != "detected_crc":
            raise PCSX2CardConfigError(
                "Per-game editing requires exactly one setting matched to the detected game CRC."
            )
        path = str(matches[0].get("path", "") or "")
        game_path = path
        confidence = str(matches[0]["match_confidence"])
    else:
        raise PCSX2CardConfigError("Configuration scope must be shared or per-game.")
    if not path:
        raise PCSX2CardConfigError("No matching PCSX2 configuration file was discovered.")
    normalized = _normalize_changes(changes)
    identity, original = _read_identity(path)
    updated = _edit_ini(original, normalized)
    if updated == original:
        raise PCSX2CardConfigError("The selected configuration already contains these values.")
    flattened = tuple(
        (section, key, value)
        for section, options in normalized.items()
        for key, value in options.items()
    )
    return PCSX2CardConfigPreview(
        str(Path(path).resolve(strict=True)), scope, game_path, confidence,
        identity, original, updated, flattened,
    )


def _backup_original(path, expected_identity, content):
    stamp = time.strftime("%Y%m%d-%H%M%S")
    for suffix in range(1000):
        extra = "" if suffix == 0 else f"-{suffix}"
        backup = Path(f"{path}.ps2mm-backup-{stamp}{extra}")
        flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_BINARY", 0)
        try:
            fd = os.open(backup, flags, 0o600)
        except FileExistsError:
            continue
        try:
            opened = os.fstat(fd)
            backup_file_identity = (opened.st_dev, opened.st_ino)
            verified = False
            stream = os.fdopen(fd, "wb")
            fd = -1
            with stream:
                stream.write(content)
                stream.flush()
                os.fsync(stream.fileno())
            backup_identity, backup_bytes = _read_identity(backup)
            if backup_bytes != content or backup_identity[-1] != hashlib.sha256(content).digest():
                raise PCSX2CardConfigError("Configuration backup verification failed.")
            verified = True
            live_identity, live_bytes = _read_identity(path)
            if live_identity != expected_identity or live_bytes != content:
                raise PCSX2CardConfigError("PCSX2 configuration changed while backup was created.")
            return str(backup)
        except BaseException:
            if fd >= 0:
                try:
                    os.close(fd)
                except OSError:
                    pass
            if not verified:
                try:
                    current = backup.lstat()
                    if ((current.st_dev, current.st_ino) == backup_file_identity
                            and stat.S_ISREG(current.st_mode)):
                        backup.unlink()
                except (OSError, UnboundLocalError):
                    pass
            raise
    raise PCSX2CardConfigError("Could not allocate a unique configuration backup name.")


def apply_pcsx2_card_config_edit(preview, *, confirm=False):
    """Back up and atomically apply a previewed update after explicit confirmation."""
    if not isinstance(preview, PCSX2CardConfigPreview):
        raise TypeError("preview must be a PCSX2CardConfigPreview.")
    if confirm is not True:
        raise PCSX2CardConfigError("PCSX2 configuration changes require explicit confirmation.")
    path = Path(preview.config_path)
    identity, current = _read_identity(path)
    if identity != preview.original_identity or current != preview.original_bytes:
        raise PCSX2CardConfigError("PCSX2 configuration changed after preview; refresh and retry.")
    backup = _backup_original(path, preview.original_identity, preview.original_bytes)
    identity, current = _read_identity(path)
    if identity != preview.original_identity or current != preview.original_bytes:
        raise PCSX2CardConfigError(
            f"Configuration changed after backup; no update was applied. Backup retained at {backup}"
        )
    fd, temporary = tempfile.mkstemp(prefix=f".{path.name}.ps2mm-", dir=str(path.parent))
    try:
        if hasattr(os, "fchmod"):
            os.fchmod(fd, stat.S_IMODE(path.stat().st_mode))
        stream = os.fdopen(fd, "wb")
        fd = -1
        with stream:
            stream.write(preview.updated_bytes)
            stream.flush()
            os.fsync(stream.fileno())
        identity, current = _read_identity(path)
        if identity != preview.original_identity or current != preview.original_bytes:
            raise PCSX2CardConfigError(
                f"Configuration changed before replacement; backup retained at {backup}"
            )
        os.replace(temporary, path)
        if os.name != "nt":
            descriptor = os.open(path.parent, os.O_RDONLY | getattr(os, "O_DIRECTORY", 0))
            try:
                os.fsync(descriptor)
            finally:
                os.close(descriptor)
        _identity, installed = _read_identity(path)
        if installed != preview.updated_bytes:
            raise PCSX2CardConfigError(
                f"Updated configuration did not verify; preserve backup at {backup}"
            )
        return backup
    except PCSX2CardConfigError:
        raise
    except OSError as exc:
        raise PCSX2CardConfigError(
            f"Could not apply configuration update: {exc}. Preserve backup at {backup}"
        ) from exc
    finally:
        if fd >= 0:
            try:
                os.close(fd)
            except OSError:
                pass
        try:
            os.unlink(temporary)
        except FileNotFoundError:
            pass
        except OSError:
            pass
