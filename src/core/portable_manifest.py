"""Offline, read-only Portable Manifest v1 snapshots.

``PortableManifest.load(path)`` performs all file I/O. ``lookup(serial, id)``
only matches the complete explicit PCSX2 identifier in the specified game;
neither filenames nor image hashes are used to establish identity. Collections
and records are immutable snapshots and can be shared between threads.
"""

from __future__ import annotations

from dataclasses import dataclass
import json
import math
import os
from pathlib import Path
import re
import stat
from types import MappingProxyType
from typing import Any, Mapping


MAX_MANIFEST_BYTES = 16 * 1024 * 1024
MAX_JSON_DEPTH = 32
MAX_JSON_VALUES = 500_000
_SERIAL = re.compile(r"[A-Za-z]{2,5}-[0-9]{5}\Z", re.ASCII)
_COLLECTIONS = (
    "folders", "textures", "contributors", "revisions", "entity_types",
    "roles", "categories", "entity_relation_types", "entities",
    "entity_aliases", "entity_games", "entity_relationships",
    "entity_categories", "texture_categories", "texture_entity_associations",
    "entity_revisions", "atlas_regions", "atlas_region_entities",
    "atlas_region_categories", "atlas_region_revisions",
    "atlas_region_fingerprints",
)


class ManifestError(ValueError):
    """The input is not a supported, bounded Portable Manifest v1."""


def _pairs(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result = {}
    for key, value in pairs:
        if key in result:
            raise ManifestError(f"Duplicate JSON key: {key!r}")
        result[key] = value
    return result


def _freeze(value: Any, depth: int, budget: list[int]) -> Any:
    budget[0] -= 1
    if budget[0] < 0 or depth > MAX_JSON_DEPTH:
        raise ManifestError("Manifest exceeds JSON complexity limits")
    if isinstance(value, dict):
        return MappingProxyType({
            key: _freeze(item, depth + 1, budget) for key, item in value.items()
        })
    if isinstance(value, list):
        return tuple(_freeze(item, depth + 1, budget) for item in value)
    if isinstance(value, float) and not math.isfinite(value):
        raise ManifestError("Non-finite JSON number")
    return value


def _key(serial: Any, identifier: Any) -> tuple[str, str] | None:
    if not isinstance(serial, str) or not _SERIAL.fullmatch(serial):
        return None
    if (not isinstance(identifier, str) or not identifier
            or len(identifier) > 1024 or not identifier.isascii()
            or any(ord(char) < 32 or ord(char) == 127 for char in identifier)):
        return None
    return serial.lower(), identifier.lower()


@dataclass(frozen=True)
class ManifestMatch:
    """An unmodified texture claim; relationships are in ``collections``."""

    texture: Mapping[str, Any]


@dataclass(frozen=True)
class LookupResult:
    matches: tuple[ManifestMatch, ...]

    @property
    def ambiguous(self) -> bool:
        return len(self.matches) > 1


@dataclass(frozen=True)
class PortableManifest:
    """Immutable manifest; unindexable textures remain in ``collections``.

    ``source_catalog_id`` is empty when the optional source is not provided.
    ``unindexed_texture_count`` includes records without a usable game serial
    or an explicit, usable identifier.
    """

    source_catalog_id: str
    collections: Mapping[str, tuple]
    data: Mapping[str, Any]
    _index: Mapping[tuple[str, str], tuple[ManifestMatch, ...]]

    @property
    def unindexed_texture_count(self) -> int:
        return len(self.collections["textures"]) - sum(
            len(matches) for matches in self._index.values()
        )

    @classmethod
    def load(cls, path: str | os.PathLike[str]) -> PortableManifest:
        """Read a regular UTF-8 JSON file, rejecting files over 16 MiB."""
        flags = os.O_RDONLY | getattr(os, "O_NONBLOCK", 0)
        try:
            fd = os.open(Path(path), flags)
        except PermissionError as exc:
            if Path(path).is_dir():
                raise ManifestError("Manifest must be a regular file") from exc
            raise
        try:
            if not stat.S_ISREG(os.fstat(fd).st_mode):
                raise ManifestError("Manifest must be a regular file")
            with os.fdopen(fd, "rb") as stream:
                fd = -1
                raw = stream.read(MAX_MANIFEST_BYTES + 1)
        finally:
            if fd != -1:
                os.close(fd)
        return cls.from_bytes(raw)

    @classmethod
    def from_bytes(cls, raw: bytes) -> PortableManifest:
        """Parse bounded UTF-8 JSON bytes without touching the filesystem."""
        if not isinstance(raw, bytes):
            raise TypeError("Manifest input must be bytes")
        if len(raw) > MAX_MANIFEST_BYTES:
            raise ManifestError("Manifest exceeds size limit")
        try:
            decoded = json.loads(raw.decode("utf-8"), object_pairs_hook=_pairs)
            if not isinstance(decoded, dict):
                raise ManifestError("Manifest root must be an object")
            if type(decoded.get("manifest_version")) is not int or decoded["manifest_version"] != 1:
                raise ManifestError("Unsupported manifest version")
            source = decoded.get("source_catalog_id")
            if source is not None and not isinstance(source, str):
                raise ManifestError("source_catalog_id must be a string or null")
            source = source or ""
            if "textures" not in decoded:
                raise ManifestError("Missing textures")
            for name in _COLLECTIONS:
                rows = decoded.get(name, [])
                if not isinstance(rows, list):
                    raise ManifestError(f"{name} must be an array")
                if name == "folders":
                    if any(not isinstance(row, str) for row in rows):
                        raise ManifestError("folders must contain strings")
                elif any(not isinstance(row, dict) for row in rows):
                    raise ManifestError(f"{name} must contain objects")

            ids = set()
            for texture in decoded["textures"]:
                texture_id = texture.get("id")
                if not isinstance(texture_id, str) or not texture_id or texture_id in ids:
                    raise ManifestError("Texture IDs must be unique nonempty strings")
                ids.add(texture_id)
                serial = texture.get("game_serial")
                if serial is not None and not isinstance(serial, str):
                    raise ManifestError("game_serial must be a string or null")
                if ("pcsx2_identifier" in texture
                        and not isinstance(texture["pcsx2_identifier"], str)):
                    raise ManifestError("pcsx2_identifier must be a string")
                if ("pcsx2_identifier_explicit" in texture
                        and type(texture["pcsx2_identifier_explicit"]) is not bool):
                    raise ManifestError("pcsx2_identifier_explicit must be a boolean")
                if serial and not _SERIAL.fullmatch(serial):
                    raise ManifestError("Invalid game serial")
            data = _freeze(decoded, 0, [MAX_JSON_VALUES])
        except ManifestError:
            raise
        except (UnicodeDecodeError, ValueError, RecursionError) as exc:
            raise ManifestError("Invalid or excessively nested UTF-8 JSON") from exc

        collections = MappingProxyType({
            name: data.get(name, ()) for name in _COLLECTIONS
        })
        index: dict[tuple[str, str], list[ManifestMatch]] = {}
        for texture in collections["textures"]:
            key = _key(texture.get("game_serial"), texture.get("pcsx2_identifier"))
            if key is not None and texture.get("pcsx2_identifier_explicit") is True:
                index.setdefault(key, []).append(ManifestMatch(texture))
        return cls(source, collections, data, MappingProxyType({
            key: tuple(matches) for key, matches in index.items()
        }))

    def lookup(self, game_serial: str, pcsx2_identifier: str) -> LookupResult:
        """Match complete values case-insensitively; return all claims if ambiguous."""
        key = _key(game_serial, pcsx2_identifier)
        return LookupResult(self._index.get(key, ())) if key is not None else LookupResult(())
