"""Conservative inspection and MCS export for raw PlayStation memory cards.

Directory layout: https://psx-spx.consoledev.net/controllersandmemorycards/#memory-card-data-format
MCS consists of the first directory frame followed by the save's data blocks.
Cards with remapped sectors are rejected rather than exporting incorrect data.
"""

import hashlib
import os
import stat
from dataclasses import dataclass
from pathlib import Path


class PS1CardError(Exception):
    """The card or export could not be safely processed."""


@dataclass(frozen=True)
class PS1Save:
    dir_name: str
    name: str
    size_bytes: int
    blocks: tuple[int, ...]


@dataclass(frozen=True)
class PS1Inspection:
    saves: tuple[PS1Save, ...]
    free_blocks: int


def _read_card(path, expected_identity=None):
    try:
        with open(path, "rb") as stream:
            before = os.fstat(stream.fileno())
            if not stat.S_ISREG(before.st_mode) or before.st_size != 131072:
                raise PS1CardError("Expected a raw 128 KiB PS1 card image.")
            data = stream.read(131073)
            after = os.fstat(stream.fileno())
            identity = lambda info: (info.st_dev, info.st_ino, info.st_size,
                                     info.st_mtime_ns, info.st_ctime_ns)
            if identity(before) != identity(after) or len(data) != 131072:
                raise PS1CardError("Card changed while it was read.")
            current = os.stat(path)
            if identity(current) != identity(after):
                raise PS1CardError("Card path changed while it was read.")
            if expected_identity is not None and (
                *identity(after), hashlib.sha256(data).digest()
            ) != expected_identity:
                raise PS1CardError("Card changed after the export was selected.")
            return data
    except OSError as exc:
        raise PS1CardError(f"Could not read card: {exc}") from exc


def _inspect(data):
    if data[:2] != b"MC":
        raise PS1CardError("PS1 card header is missing.")
    frames = [data[i * 128:(i + 1) * 128] for i in range(36)]
    for frame in frames:
        checksum = 0
        for value in frame:
            checksum ^= value
        if checksum:
            raise PS1CardError("PS1 card directory checksum is invalid.")
    if any(frame[:4] != b"\xff" * 4 for frame in frames[16:36]):
        raise PS1CardError("Cards with remapped sectors are not supported.")
    entries = frames[1:16]
    states = [int.from_bytes(frame[:4], "little") for frame in entries]
    if any(state not in (0x51, 0x52, 0x53, 0xA0, 0xA1, 0xA2, 0xA3)
           for state in states):
        raise PS1CardError("Unsupported PS1 allocation state.")
    used = set()
    names = set()
    saves = []
    for index, frame in enumerate(entries):
        if states[index] != 0x51:
            continue
        size = int.from_bytes(frame[4:8], "little")
        if not size or size > 15 * 8192 or size % 8192:
            raise PS1CardError("Invalid PS1 save size.")
        raw_name = frame[10:31].split(b"\0", 1)[0]
        try:
            name = raw_name.decode("ascii")
        except UnicodeDecodeError as exc:
            raise PS1CardError("Unsupported PS1 save ID.") from exc
        if not name or any(ord(char) < 32 or ord(char) > 126 for char in name):
            raise PS1CardError("Invalid PS1 save ID.")
        if name.casefold() in names:
            raise PS1CardError("Duplicate PS1 save IDs are ambiguous.")
        names.add(name.casefold())
        blocks = []
        current = index
        for part in range(size // 8192):
            if current >= 15 or current in used:
                raise PS1CardError("Invalid or overlapping PS1 block chain.")
            expected = 0x51 if part == 0 else (0x53 if part == size // 8192 - 1 else 0x52)
            if states[current] != expected:
                raise PS1CardError("PS1 block chain does not match allocation states.")
            used.add(current)
            blocks.append(current + 1)
            next_block = int.from_bytes(entries[current][8:10], "little")
            if part == size // 8192 - 1:
                if next_block != 0xFFFF:
                    raise PS1CardError("PS1 block chain does not terminate.")
            else:
                current = next_block
        title_frame = data[blocks[0] * 8192:(blocks[0] * 8192) + 128]
        title = ""
        if title_frame[:2] == b"SC":
            title = title_frame[4:68].split(b"\0", 1)[0].decode("shift_jis", errors="replace").strip()
        saves.append(PS1Save(name, title or name, size, tuple(blocks)))
    if used != {i for i, state in enumerate(states) if state in (0x51, 0x52, 0x53)}:
        raise PS1CardError("Orphaned PS1 allocation blocks detected.")
    return PS1Inspection(tuple(saves), sum(state >= 0xA0 for state in states))


def inspect_ps1_card(path):
    """Inspect one raw PS1 card without modifying it."""
    return _inspect(_read_card(path))


def export_ps1_mcs(path, save_id, destination, *, expected_identity=None):
    """Export a complete save exclusively; never modify the source card."""
    data = _read_card(path, expected_identity)
    inspection = _inspect(data)
    save = next((item for item in inspection.saves if item.dir_name == save_id), None)
    if save is None:
        raise PS1CardError("Selected save no longer exists on this card.")
    frame = bytearray(data[save.blocks[0] * 128:(save.blocks[0] + 1) * 128])
    frame[8:10] = b"\xff\xff"
    checksum = 0
    for value in frame[:127]:
        checksum ^= value
    frame[127] = checksum
    payload = bytes(frame) + b"".join(
        data[block * 8192:(block + 1) * 8192] for block in save.blocks
    )
    try:
        with Path(destination).open("xb") as output:
            output.write(payload)
    except OSError as exc:
        raise PS1CardError(f"Could not export MCS (existing files are never replaced): {exc}") from exc
