"""PNACH file parser, validator and merger for PS2 Mod Manager.

PNACH (PS2 cheat/patch) file format::

    // Optional comment lines (start with //)
    gametitle=Game Title
    comment=Some description

    patch=ENABLED,EE,ADDRESS,SIZE,VALUE
    patch=ENABLED,IOP,ADDRESS,SIZE,VALUE

Where:
    ENABLED : 1 = enabled, 0 = disabled
    EE / IOP: processor
    ADDRESS : 8-hex-digit memory address
    SIZE    : word | short | byte | extended | double
    VALUE   : hex value

PNACH filenames may use an 8-digit CRC or an explicit ``SERIAL_CRC`` form.

This module provides:
- :func:`parse_pnach` — read a PNACH file into structured data
- :func:`write_pnach` — write structured data back to a file
- :func:`merge_pnach_files` — combine patch lines from multiple files for the
  same game, deduplicating and preserving enabled/disabled state
- :func:`extract_game_crc` — derive the game CRC from a PNACH filename
"""

from __future__ import annotations

import logging
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Dict, List, Optional, Tuple

logger = logging.getLogger(__name__)


# ---------------------------------------------------------------------------
# Data structures
# ---------------------------------------------------------------------------

@dataclass
class PatchLine:
    """One ``patch=...`` line from a PNACH file."""
    enabled: int        # 0 or 1
    processor: str      # "EE" or "IOP"
    address: str        # 8-char hex address string (upper-cased)
    size: str           # word | short | byte | extended | double
    value: str          # hex value string (upper-cased)
    comment: str = ""   # inline comment after the line (rarely used)

    # Canonical key used for deduplication: same address+processor == same patch
    @property
    def dedup_key(self) -> Tuple[str, str]:
        return (self.processor.upper(), self.address.upper())

    def to_line(self) -> str:
        base = f"patch={self.enabled},{self.processor},{self.address},{self.size},{self.value}"
        if self.comment:
            base += f"  //{self.comment}"
        return base


@dataclass
class PnachFile:
    """Parsed representation of a PNACH file."""
    game_crc: str                  # 8-char hex, upper-case
    game_title: str = ""
    comment: str = ""
    header_comments: List[str] = field(default_factory=list)  # // lines before patches
    patches: List[PatchLine] = field(default_factory=list)
    raw_lines: List[str] = field(default_factory=list, repr=False)
    patch_origins: List[Tuple[PatchLine, int]] = field(default_factory=list, repr=False)
    unsupported_lines: List[Tuple[int, str]] = field(default_factory=list)
    trailing_newline: bool = field(default=True, repr=False)

    def to_text(self) -> str:
        if self.raw_lines:
            lines: List[Optional[str]] = list(self.raw_lines)
            origins = {
                id(patch): (patch, line_number)
                for patch, line_number in self.patch_origins
            }
            current_ids = {id(patch) for patch in self.patches}
            for patch, line_number in self.patch_origins:
                if 1 <= line_number <= len(lines) and id(patch) not in current_ids:
                    lines[line_number - 1] = None
            for patch in self.patches:
                origin = origins.get(id(patch))
                line_number = origin[1] if origin else 0
                if 1 <= line_number <= len(lines):
                    original = lines[line_number - 1]
                    indentation = (
                        original[:len(original) - len(original.lstrip())]
                        if original is not None else ""
                    )
                    lines[line_number - 1] = indentation + patch.to_line()
                else:
                    lines.append(patch.to_line())
            text = "\n".join(line for line in lines if line is not None)
            return text + ("\n" if self.trailing_newline else "")
        lines: List[str] = []
        for c in self.header_comments:
            lines.append(c)
        if self.game_title:
            lines.append(f"gametitle={self.game_title}")
        if self.comment:
            lines.append(f"comment={self.comment}")
        if lines:
            lines.append("")
        for p in self.patches:
            lines.append(p.to_line())
        return "\n".join(lines) + "\n"


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

_PATCH_RE = re.compile(
    r"^\s*patch\s*=\s*"
    r"(\d+)\s*,\s*"              # enabled
    r"(\w+)\s*,\s*"              # processor
    r"([0-9A-Fa-f]{1,8})\s*,\s*" # address
    r"(\w+)\s*,\s*"              # size
    r"([0-9A-Fa-f]+)"            # value
    r"(?:\s*//\s*(.*))?$",       # optional inline comment
    re.IGNORECASE,
)


def extract_game_crc(pnach_path: str) -> str:
    """
    Derive the game CRC from a PNACH     filename, or empty string if the filename does not match a supported form.
    Returns the 8-character CRC in upper-case, or empty string if the
    filename does not match the expected pattern.
    """
    name = Path(pnach_path).stem
    if re.fullmatch(r"[0-9A-Fa-f]{8}", name):
        return name.upper()
    # Current PCSX2 patch collections use SERIAL_CRC.pnach; recognize the
    # trailing CRC without collapsing distinct executable revisions.
    match = re.fullmatch(
        r"(?:[A-Za-z]{2,4}-\d{3,5}[_-])?([0-9A-Fa-f]{8})",
        name,
    )
    if match:
        return match.group(1).upper()
    return ""


def extract_game_serial(pnach_path: str) -> str:
    """Return a serial explicitly embedded in a PCSX2 SERIAL_CRC filename."""
    match = re.fullmatch(
        r"([A-Za-z]{2,4}-\d{3,5})[_-][0-9A-Fa-f]{8}",
        Path(pnach_path).stem,
    )
    return match.group(1).upper() if match else ""


# ---------------------------------------------------------------------------
# Parse
# ---------------------------------------------------------------------------

def parse_pnach(path: str, *, strict: bool = False) -> PnachFile:
    """
    Parse a PNACH file.  Returns a :class:`PnachFile`.
    Raises :class:`ValueError` if the file cannot be read.
    """
    p = Path(path)
    if not p.is_file():
        raise ValueError(f"PNACH file not found: {path}")

    game_crc = extract_game_crc(str(p))
    try:
        raw_text = p.read_text(encoding="utf-8", errors="strict" if strict else "replace")
    except (OSError, UnicodeError) as exc:
        raise ValueError(f"Cannot read PNACH file: {exc}") from exc
    return parse_pnach_text(raw_text, game_crc=game_crc, source=str(path), strict=strict)


def parse_pnach_text(
    raw_text: str, *, game_crc: str = "", source: str = "<memory>", strict: bool = False,
) -> PnachFile:
    """Parse PNACH text without creating a temporary file.

    The parser keeps original lines and line origins so callers can edit known
    patch statements while preserving comments, unknown directives, spacing,
    section labels, and unrelated content.
    """
    if not isinstance(raw_text, str):
        raise ValueError("PNACH content must be text")
    if game_crc and not re.fullmatch(r"[0-9A-Fa-f]{8}", str(game_crc)):
        raise ValueError("Game CRC must contain exactly eight hexadecimal digits")
    game_crc = str(game_crc).upper()
    raw_lines = raw_text.splitlines()
    result = PnachFile(
        game_crc=game_crc,
        raw_lines=raw_lines,
        trailing_newline=raw_text.endswith(("\n", "\r")),
    )

    for line_number, raw_line in enumerate(raw_lines, 1):
        line = raw_line.strip()
        if not line:
            continue
        if line.startswith("//"):
            result.header_comments.append(line)
            continue
        low = line.lower()
        if low.startswith("gametitle="):
            result.game_title = line.split("=", 1)[1].strip()
            continue
        if low.startswith("comment="):
            result.comment = line.split("=", 1)[1].strip()
            continue
        m = _PATCH_RE.match(line)
        if m:
            patch = PatchLine(
                enabled=int(m.group(1)),
                processor=m.group(2).upper(),
                address=m.group(3).upper().zfill(8),
                size=m.group(4).lower(),
                value=m.group(5).upper(),
                comment=m.group(6) or "",
            )
            result.patches.append(patch)
            result.patch_origins.append((patch, line_number))
        elif strict:
            raise ValueError(f"Unsupported PNACH line {line_number} in {source}")
        else:
            result.unsupported_lines.append((line_number, raw_line))

    return result


# ---------------------------------------------------------------------------
# Write
# ---------------------------------------------------------------------------

def write_pnach(pnach: PnachFile, dest_path: str) -> str:
    """
    Write a :class:`PnachFile` to *dest_path*.
    Returns the absolute path of the written file.
    """
    dest = Path(dest_path)
    dest.parent.mkdir(parents=True, exist_ok=True)
    dest.write_text(pnach.to_text(), encoding="utf-8")
    return str(dest)


# ---------------------------------------------------------------------------
# Merge
# ---------------------------------------------------------------------------

def merge_pnach_files(
    pnach_paths: List[str],
    dest_dir: str,
    game_crc: str = "",
    game_title: str = "",
    *,
    strict: bool = False,
) -> str:
    """
    Combine patch lines from multiple PNACH files into a single output file.

    Rules:
    - All enabled ``patch=`` lines are collected from every input file.
    - Duplicate entries (same processor + address) are deduplicated: the first
      occurrence (in the order the files are given) wins.
    - Disabled ``patch=0,...`` lines are included only if the address is not
      already covered by an enabled entry.
    - A header comment block records the sources that were merged.

    Returns the path of the written merged PNACH file.
    Raises :class:`ValueError` if the input list is empty.
    """
    if not pnach_paths:
        raise ValueError("No PNACH files to merge")

    parsed: List[PnachFile] = []
    for path in pnach_paths:
        try:
            parsed.append(parse_pnach(path, strict=strict))
        except ValueError as exc:
            if strict:
                raise
            logger.warning("Skipping unreadable PNACH file during merge: %s (%s)", path, exc)

    if not parsed:
        raise ValueError("No valid PNACH files could be parsed")

    # Determine output CRC
    crc = game_crc or parsed[0].game_crc
    title = game_title or next((p.game_title for p in parsed if p.game_title), "")

    # Collect patches — enabled ones first, then disabled
    seen_keys: Dict[Tuple[str, str], PatchLine] = {}  # dedup_key → PatchLine
    disabled_patches: List[PatchLine] = []

    for pf in parsed:
        for patch in pf.patches:
            key = patch.dedup_key
            if patch.enabled:
                if key not in seen_keys:
                    seen_keys[key] = patch
            else:
                disabled_patches.append(patch)

    # Stable sort by address
    merged_patches = list(seen_keys.values())
    merged_patches.sort(key=lambda p: p.address)

    # Include disabled patches that don't clash with enabled ones
    for dp in disabled_patches:
        if dp.dedup_key not in seen_keys:
            merged_patches.append(dp)
            seen_keys[dp.dedup_key] = dp

    header_comments = [
        "// Merged by PS2 Mod Manager",
        "// Sources:",
    ]
    for i, path in enumerate(pnach_paths):
        header_comments.append(f"//   {i+1}. {Path(path).name}")

    merged = PnachFile(
        game_crc=crc,
        game_title=title,
        header_comments=header_comments,
        patches=merged_patches,
    )

    filename = f"{crc}.pnach" if crc else "merged.pnach"
    dest_path = str(Path(dest_dir) / filename)
    return write_pnach(merged, dest_path)


# ---------------------------------------------------------------------------
# Conflict detection
# ---------------------------------------------------------------------------

@dataclass
class PnachConflict:
    """Two PNACH files that both write to the same address."""
    address: str
    processor: str
    file_a: str          # path to first PNACH
    value_a: str
    file_b: str          # path to second PNACH
    value_b: str


@dataclass(frozen=True)
class PnachComparisonFinding:
    """A structural comparison, not a prediction of runtime behavior.

    ``certainty`` describes the evidence, not whether a game will malfunction.
    Line numbers are 1-based, or 0 when an origin is unavailable.  ``address``
    is the first overlapping byte for write findings.
    """
    kind: str
    certainty: str
    message: str
    line_a: int = 0
    line_b: int = 0
    processor: str = ""
    address: str = ""


def _comparison_key(patch: PatchLine) -> tuple:
    """Normalize parsed patch fields without interpreting extended codes."""
    return (
        patch.enabled, patch.processor.upper(), patch.address.upper().zfill(8),
        patch.size.lower(), patch.value.upper().lstrip("0") or "0",
    )


def _direct_write(patch: PatchLine) -> Optional[Tuple[str, int, bytes]]:
    """Return a supported direct write as little-endian bytes, or None."""
    widths = {"byte": 1, "short": 2, "word": 4, "double": 8}
    processor = patch.processor.upper()
    width = widths.get(patch.size.lower())
    if patch.enabled != 1 or processor not in ("EE", "IOP") or width is None:
        return None
    try:
        address = int(patch.address, 16)
        value = int(patch.value, 16)
    except ValueError:
        return None
    max_address = 0x1FFFFFFF if processor == "EE" else 0x001FFFFF
    if address < 0 or address + width - 1 > max_address or not 0 <= value < 1 << (width * 8):
        return None
    return processor, address, value.to_bytes(width, "little")


def compare_pnach_files(a: PnachFile, b: PnachFile) -> List[PnachComparisonFinding]:
    """Compare two parsed files using only conservative structural evidence.

    Duplicate lines and identical nonempty parsed code sets ignore comments and
    formatting; code sets ignore order and repeated occurrences. Identical sets
    are not reported if either file has unsupported lines. Different known CRCs
    indicate incompatible targets; a missing CRC is unknown. Enabled supported
    direct writes are compared byte by byte, within each processor's address
    space. As in the existing conflict detector, flag 0 is excluded from write
    comparisons. A differing byte is confirmed *structural* evidence; same-byte
    overlaps are potential conflicts. Extended codes, conditional execution,
    unknown directives, and actual runtime effects are not interpreted.
    """
    findings: List[PnachComparisonFinding] = []
    if a.game_crc and b.game_crc and a.game_crc.upper() != b.game_crc.upper():
        findings.append(PnachComparisonFinding(
            "crc_mismatch", "confirmed",
            f"Different target CRCs ({a.game_crc} and {b.game_crc}); "
            "these files target different executable revisions.",
        ))

    keys_a = {_comparison_key(patch) for patch in a.patches}
    keys_b = {_comparison_key(patch) for patch in b.patches}
    if keys_a and keys_a == keys_b and not a.unsupported_lines and not b.unsupported_lines:
        findings.append(PnachComparisonFinding(
            "identical_code_set", "confirmed",
            "The parsed patch code sets are identical, ignoring order, repetitions, "
            "and comments; this does not establish equivalent runtime behavior.",
        ))

    lines_a = {id(patch): line for patch, line in a.patch_origins}
    lines_b = {id(patch): line for patch, line in b.patch_origins}
    keys_b_by_index = [_comparison_key(patch) for patch in b.patches]
    writes_b = [_direct_write(patch) for patch in b.patches]
    duplicate_indices: Dict[tuple, List[int]] = {}
    write_indices: Dict[Tuple[str, int], List[int]] = {}
    for index, (key, write) in enumerate(zip(keys_b_by_index, writes_b)):
        duplicate_indices.setdefault(key, []).append(index)
        if write is not None:
            write_indices.setdefault((write[0], write[1]), []).append(index)

    for patch_a in a.patches:
        key_a = _comparison_key(patch_a)
        write_a = _direct_write(patch_a)
        candidates = set(duplicate_indices.get(key_a, ()))
        if write_a is not None:
            # A supported write is at most eight bytes wide.
            for start in range(max(0, write_a[1] - 7), write_a[1] + len(write_a[2])):
                candidates.update(write_indices.get((write_a[0], start), ()))
        for index in sorted(candidates):
            patch_b = b.patches[index]
            line_a = lines_a.get(id(patch_a), 0)
            line_b = lines_b.get(id(patch_b), 0)
            if key_a == keys_b_by_index[index]:
                findings.append(PnachComparisonFinding(
                    "duplicate_line", "confirmed",
                    "The parsed patch lines are identical, ignoring formatting and comments.",
                    line_a, line_b, patch_a.processor.upper(), patch_a.address.upper().zfill(8),
                ))
                continue
            write_b = writes_b[index]
            if write_a is None or write_b is None or write_a[0] != write_b[0]:
                continue
            start = max(write_a[1], write_b[1])
            end = min(write_a[1] + len(write_a[2]), write_b[1] + len(write_b[2]))
            if start >= end:
                continue
            bytes_a = write_a[2][start - write_a[1]:end - write_a[1]]
            bytes_b = write_b[2][start - write_b[1]:end - write_b[1]]
            different = bytes_a != bytes_b
            findings.append(PnachComparisonFinding(
                "write_conflict" if different else "write_overlap",
                "confirmed" if different else "potential",
                ("Supported direct writes have different bytes in the overlap; "
                 "a runtime conflict is possible, not established."
                 if different else
                 "Supported direct writes overlap with the same bytes; "
                 "runtime effects are not established."),
                line_a, line_b, write_a[0], f"{start:08X}",
            ))
    return findings


def find_pnach_conflicts(pnach_paths: List[str]) -> List[PnachConflict]:
    """
    Find address-level conflicts between PNACH files.

    Returns a list of :class:`PnachConflict` for every (address, processor)
    pair that is written by more than one file with *different* values.
    """
    # Maps dedup_key → (file_path, value, size)
    seen: Dict[Tuple[str, str], Tuple[str, str, str]] = {}
    conflicts: List[PnachConflict] = []

    for path in pnach_paths:
        try:
            pf = parse_pnach(path)
        except ValueError as exc:
            logger.warning("Skipping unreadable PNACH file during conflict scan: %s (%s)", path, exc)
            continue
        for patch in pf.patches:
            if not patch.enabled:
                continue
            key = patch.dedup_key
            if key in seen:
                prev_path, prev_val, _ = seen[key]
                if prev_val.upper() != patch.value.upper():
                    conflicts.append(PnachConflict(
                        address=patch.address,
                        processor=patch.processor,
                        file_a=prev_path,
                        value_a=prev_val,
                        file_b=path,
                        value_b=patch.value,
                    ))
            else:
                seen[key] = (path, patch.value, patch.size)

    return conflicts


# ---------------------------------------------------------------------------
# Validation
# ---------------------------------------------------------------------------

# Valid size identifiers accepted by PCSX2
_VALID_SIZES = {"byte", "short", "word", "double", "extended"}

# Maximum value widths (in hex nibbles) per size type
_SIZE_MAX_NIBBLES = {
    "byte":     2,   # 1 byte  = 0xFF
    "short":    4,   # 2 bytes = 0xFFFF
    "word":     8,   # 4 bytes = 0xFFFFFFFF
    "double":   16,  # 8 bytes
    "extended": 16,  # extended is used for multi-line / special codes
}

# PCSX2 EE RAM is 32 MB: 0x00000000–0x01FFFFFF (mirrored at 0x20000000)
# IOP RAM is 2 MB: 0x00000000–0x001FFFFF
_EE_MAX_ADDR  = 0x1FFFFFFF
_IOP_MAX_ADDR = 0x001FFFFF

_VALID_PROCESSORS = {"EE", "IOP"}


@dataclass
class ValidationIssue:
    """A single problem found in a PNACH file."""
    line_number: int        # 1-based, 0 if not applicable
    severity: str           # "error" | "warning"
    code: str               # short machine-readable code, e.g. "invalid_size"
    message: str            # human-readable description
    patch: Optional["PatchLine"] = None


def validate_pnach_file(path: str) -> List[ValidationIssue]:
    """
    Validate a PNACH file and return a list of :class:`ValidationIssue`.

    Checks performed:
    - File must have a valid 8-hex-digit CRC as its name (error).
    - ``gametitle`` should be non-empty (warning).
    - Each ``patch=`` line is checked for:
        * Unknown processor (error)
        * Invalid size keyword (error)
        * Value too wide for the declared size (error)
        * EE address out of expected RAM range (warning)
        * IOP address out of expected RAM range (warning)
    - Duplicate address entries (same processor+address) with different values are
      flagged as conflicts (warning) — same as ``find_pnach_conflicts`` but inline.
    - Duplicate address entries with identical values are flagged as redundant (warning).

    Returns an empty list if the file is clean.
    Raises :class:`ValueError` if the file cannot be read.
    """
    p = Path(path)
    issues: List[ValidationIssue] = []

    # --- CRC in filename ---
    crc = extract_game_crc(str(p))
    if not crc:
        issues.append(ValidationIssue(
            line_number=0,
            severity="error",
            code="invalid_filename",
            message=(
                f"Filename '{p.name}' is not a valid PNACH filename. "
                "PCSX2 requires the filename to be exactly the 8-digit game CRC, "
                f"e.g. 'ABCD1234.pnach'."
            ),
        ))

    pf = parse_pnach(path)  # raises ValueError if unreadable
    for line_number, raw_line in pf.unsupported_lines:
        if raw_line.strip() and not raw_line.lstrip().startswith("//"):
            issues.append(ValidationIssue(
                line_number=line_number,
                severity="warning",
                code="unsupported_syntax",
                message=(
                    f"Line {line_number} uses syntax this editor does not understand; "
                    "it will be preserved unchanged."
                ),
            ))

    if not pf.game_title:
        issues.append(ValidationIssue(
            line_number=0,
            severity="warning",
            code="missing_gametitle",
            message="No 'gametitle=' line found. Adding one helps identify the file.",
        ))

    # Track addresses for duplicate detection
    seen_addr: Dict[Tuple[str, str], Tuple[str, int]] = {}  # key → (value, line_num)
    line_num = 0

    for patch in pf.patches:
        line_num += 1
        proc = patch.processor.upper()
        size = patch.size.lower()

        if patch.enabled not in (0, 1):
            issues.append(ValidationIssue(
                line_number=line_num,
                severity="error",
                code="invalid_enabled_flag",
                message=(
                    f"Invalid enabled flag '{patch.enabled}' at address "
                    f"{patch.address}. Valid values are 0 or 1."
                ),
                patch=patch,
            ))

        if proc not in _VALID_PROCESSORS:
            issues.append(ValidationIssue(
                line_number=line_num,
                severity="error",
                code="invalid_processor",
                message=(
                    f"Unknown processor '{patch.processor}' at address {patch.address}. "
                    f"Valid values are: {', '.join(sorted(_VALID_PROCESSORS))}."
                ),
                patch=patch,
            ))

        if size not in _VALID_SIZES:
            issues.append(ValidationIssue(
                line_number=line_num,
                severity="error",
                code="invalid_size",
                message=(
                    f"Unknown size '{patch.size}' at address {patch.address}. "
                    f"Valid values are: {', '.join(sorted(_VALID_SIZES))}."
                ),
                patch=patch,
            ))
        else:
            max_nibbles = _SIZE_MAX_NIBBLES[size]
            val_stripped = patch.value.lstrip("0") or "0"
            if len(val_stripped) > max_nibbles:
                issues.append(ValidationIssue(
                    line_number=line_num,
                    severity="error",
                    code="value_overflow",
                    message=(
                        f"Value '{patch.value}' is too large for size '{size}' "
                        f"(max {max_nibbles} hex digits) at address {patch.address}."
                    ),
                    patch=patch,
                ))

        # Address range check
        try:
            addr_int = int(patch.address, 16)
            if proc == "EE" and addr_int > _EE_MAX_ADDR:
                issues.append(ValidationIssue(
                    line_number=line_num,
                    severity="warning",
                    code="address_out_of_range",
                    message=(
                        f"EE address {patch.address} exceeds expected PS2 RAM range "
                        f"(max 0x{_EE_MAX_ADDR:08X}). Check the code is correct."
                    ),
                    patch=patch,
                ))
            elif proc == "IOP" and addr_int > _IOP_MAX_ADDR:
                issues.append(ValidationIssue(
                    line_number=line_num,
                    severity="warning",
                    code="address_out_of_range",
                    message=(
                        f"IOP address {patch.address} exceeds expected IOP RAM range "
                        f"(max 0x{_IOP_MAX_ADDR:08X}). Check the code is correct."
                    ),
                    patch=patch,
                ))
        except ValueError:
            pass  # already caught by regex in parse_pnach

        # Duplicate detection
        key = patch.dedup_key
        if key in seen_addr:
            prev_val, prev_line = seen_addr[key]
            if prev_val.upper() == patch.value.upper():
                issues.append(ValidationIssue(
                    line_number=line_num,
                    severity="warning",
                    code="redundant_duplicate",
                    message=(
                        f"Address {patch.address} ({proc}) appears more than once "
                        f"with the same value '{patch.value}' (first at line {prev_line}). "
                        "The duplicate entry is redundant and can be removed."
                    ),
                    patch=patch,
                ))
            else:
                issues.append(ValidationIssue(
                    line_number=line_num,
                    severity="warning",
                    code="address_conflict",
                    message=(
                        f"Address {patch.address} ({proc}) is set to '{patch.value}' here "
                        f"but was already set to '{prev_val}' at line {prev_line}. "
                        "Only the last value will take effect."
                    ),
                    patch=patch,
                ))
        else:
            seen_addr[key] = (patch.value, line_num)

    return issues
