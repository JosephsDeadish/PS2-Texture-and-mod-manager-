"""Optional persistent, attributed Portable Manifest v1 texture metadata.

Each import is a complete PortableManifest with a nonempty ``source_catalog_id``;
importing the same id refreshes that source. The original structured manifest
is available through ``get_manifest(id)``. Only complete explicit PCSX2
identifiers with matching canonical filenames establish a match. Claims are
unverified and are never used to infer entity names, relationships, or LODs.
"""

import json
import os
import stat
import threading
import uuid
from collections.abc import Mapping
from contextlib import contextmanager
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Protocol, Sequence

from src.core import config_manager
from src.core.portable_manifest import PortableManifest


@dataclass(frozen=True)
class TextureMetadataQuery:
    game_serial: str
    texture_filename: str
    release_crc: str | None = ""
    release_region: str | None = ""
    release_revision: str | None = ""


@dataclass(frozen=True)
class TextureMetadataRecord:
    name: str
    description: str
    provenance: str
    source_reference: str
    entity_id: str = ""
    category: str = ""
    role: str = ""
    lod_family: str = ""
    relationships: tuple[str, ...] = ()
    game_serial: str = ""
    release_crc: str = ""
    ambiguous: bool = False
    manifest_id: str = ""
    texture_id: str = ""
    contributor_id: str = ""
    association_id: str = ""
    entity_name: str = ""
    role_name: str = ""
    category_name: str = ""
    category_parents: tuple[str, ...] = ()
    entity_relationships: tuple[str, ...] = ()
    release_region: str = ""
    release_revision: str = ""
    game_name: str = ""
    lod_family_name: str = ""


class TextureMetadataProvider(Protocol):
    def find(self, query: TextureMetadataQuery) -> Sequence[TextureMetadataRecord]:
        """Return attributed claims, or an empty sequence when unknown."""
        ...

    def close(self) -> None:
        """Release resources owned by the provider."""
        ...


MAX_STORE_BYTES = 16 * 1024 * 1024
MAX_RECORDS = 100_000
MAX_MANIFESTS = 1_000
def _pairs(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError(f"Duplicate JSON key: {key}")
        result[key] = value
    return result


def _thaw(value):
    from collections.abc import Mapping
    if isinstance(value, Mapping):
        return {key: _thaw(item) for key, item in value.items()}
    if isinstance(value, tuple):
        return [_thaw(item) for item in value]
    return value


def _decode_store(path):
    if path.is_symlink():
        raise ValueError("Metadata store cannot be a symlink")
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
    fd = os.open(path, flags)
    with os.fdopen(fd, "rb") as stream:
        if not stat.S_ISREG(os.fstat(stream.fileno()).st_mode):
            raise ValueError("Metadata store must be a regular file")
        raw = stream.read(MAX_STORE_BYTES + 1)
    if len(raw) > MAX_STORE_BYTES:
        raise ValueError("Metadata store exceeds size limit")
    try:
        store = json.loads(raw.decode("utf-8"), object_pairs_hook=_pairs,
                           parse_constant=lambda value: (_ for _ in ()).throw(ValueError(value)))
    except (UnicodeError, json.JSONDecodeError, RecursionError) as exc:
        raise ValueError("Invalid metadata store JSON") from exc
    if not isinstance(store, dict) or set(store) != {"version", "manifests"}:
        raise ValueError("Invalid metadata store")
    if type(store["version"]) is not int or store["version"] != 1:
        raise ValueError("Unsupported metadata store version")
    if not isinstance(store["manifests"], list) or len(store["manifests"]) > MAX_MANIFESTS:
        raise ValueError("Invalid metadata store manifests")
    manifests = {}
    count = 0
    for data in store["manifests"]:
        try:
            raw_manifest = json.dumps(data, ensure_ascii=True, allow_nan=False).encode("utf-8")
            manifest = PortableManifest.from_bytes(raw_manifest)
        except (TypeError, RecursionError) as exc:
            raise ValueError("Invalid stored manifest") from exc
        _validate_manifest(manifest)
        if manifest.source_catalog_id in manifests:
            raise ValueError("Duplicate source_catalog_id")
        manifests[manifest.source_catalog_id] = manifest
        count += _entry_count(manifest)
        if count > MAX_RECORDS:
            raise ValueError("Too many metadata records")
    return manifests


def _entry_count(manifest):
    return sum(len(rows) for rows in manifest.collections.values())


def _validate_manifest(manifest):
    if not manifest.source_catalog_id.strip() or len(manifest.source_catalog_id) > 4096:
        raise ValueError("A nonempty source_catalog_id is required")
    reference = manifest.data.get("source_reference")
    if reference is not None and (not isinstance(reference, str) or len(reference) > 4096):
        raise ValueError("Invalid source_reference")
    if _entry_count(manifest) > MAX_RECORDS:
        raise ValueError("Too many metadata records")
    # Reject invalid values used for matching rather than treating them as generic.
    for texture in manifest.collections["textures"]:
        for field in ("file_name", "executable_crc", "release_crc", "name", "description", "lod_family"):
            value = texture.get(field)
            if value is not None and (not isinstance(value, str) or len(value) > 4096):
                raise ValueError(f"Invalid texture {field}")
        if (texture.get("release_crc") and texture.get("executable_crc")
                and texture["release_crc"].casefold() != texture["executable_crc"].casefold()):
            raise ValueError("Conflicting release CRC fields")
    for collection, fields in (
        ("texture_entity_associations", ("texture_id", "entity_id", "role_id", "contributor_id")),
        ("texture_categories", ("texture_id", "category_id", "contributor_id")),
    ):
        for link in manifest.collections[collection]:
            for field in fields:
                value = link.get(field)
                if value is not None and (not isinstance(value, str) or len(value) > 4096):
                    raise ValueError(f"Invalid {collection} {field}")


def _text(value):
    return value if isinstance(value, str) else ""


def _build_index(manifests):
    index = {}
    for source, manifest in manifests.items():
        sections = manifest.collections
        associations, categories = {}, {}
        for link in sections["texture_entity_associations"]:
            associations.setdefault(link.get("texture_id"), []).append(link)
        for link in sections["texture_categories"]:
            categories.setdefault(link.get("texture_id"), []).append(link)
        entities = {item.get("id"): item for item in sections["entities"] if isinstance(item.get("id"), str)}
        roles = {item.get("id"): item for item in sections["roles"] if isinstance(item.get("id"), str)}
        category_index = {item.get("id"): item for item in sections["categories"] if isinstance(item.get("id"), str)}
        contributors = {item.get("id"): item for item in sections["contributors"] if isinstance(item.get("id"), str)}
        entity_links = {}
        for link in sections["entity_relationships"]:
            for field in ("source_entity_id", "target_entity_id"):
                entity_id = link.get(field)
                if isinstance(entity_id, str):
                    entity_links.setdefault(entity_id, []).append(
                        json.dumps(_thaw(link), ensure_ascii=True, sort_keys=True))
        entity_links = {key: tuple(value) for key, value in entity_links.items()}
        parent_cache = {}
        seen_keys = set()
        for texture in sections["textures"]:
            serial = texture.get("game_serial")
            identifier = texture.get("pcsx2_identifier")
            if not isinstance(serial, str) or not isinstance(identifier, str):
                continue
            key = (serial.lower(), identifier.lower())
            if key in seen_keys:
                continue
            seen_keys.add(key)
            for match in manifest.lookup(serial, identifier).matches:
                item = match.texture
                related = item.get("related", ())
                relationships = tuple(json.dumps(_thaw(x), ensure_ascii=True, sort_keys=True)
                                      for x in related) if isinstance(related, tuple) else ()
                common = dict(description=_text(item.get("description")),
                              source_reference=_text(manifest.data.get("source_reference")) or source,
                              lod_family=_text(item.get("lod_family")), relationships=relationships,
                              game_serial=_text(item.get("game_serial")),
                              release_crc=_text(item.get("release_crc")) or _text(item.get("executable_crc")),
                              release_region=_text(item.get("region")),
                              release_revision=_text(item.get("revision")),
                              game_name=_text(item.get("game")),
                              manifest_id=source)
                # Association and category rows are distinct claims; never manufacture
                # cross-products between independent annotations.
                links = [(link, False) for link in associations.get(item["id"], ())]
                links += [(link, True) for link in categories.get(item["id"], ())]
                if not links:
                    links = [({}, False)]
                for link, is_category in links:
                    entity_id = _text(link.get("entity_id")) if not is_category else ""
                    entity = entities.get(entity_id, {})
                    contributor_id = _text(link.get("contributor_id")) or _text(item.get("contributor_id"))
                    contributor_id = contributor_id or _text(entity.get("contributor_id"))
                    contributor = contributors.get(contributor_id, {})
                    label = _text(contributor.get("display_name")) or contributor_id
                    provenance = source + (" / " + label if label else "")
                    role_id = _text(link.get("role_id")) if not is_category else ""
                    role_name = _text(roles.get(role_id, {}).get("name"))
                    category_id = _text(link.get("category_id")) if is_category else ""
                    category = category_index.get(category_id, {})
                    entity_metadata = entity.get("metadata", {})
                    lod_marker = (
                        role_name.casefold() == "lod family member"
                        or (
                            isinstance(entity_metadata, Mapping)
                            and bool(entity_metadata.get("lod_release_game_id"))
                        )
                    )
                    lod_family = common["lod_family"] or (entity_id if lod_marker else "")
                    record_common = {**common, "lod_family": lod_family}
                    if category_id not in parent_cache:
                        parents, visited = [], {category_id}
                        parent = _text(category.get("parent_id"))
                        while parent and parent not in visited and len(parents) < 128:
                            parents.append(parent)
                            visited.add(parent)
                            parent = _text(category_index.get(parent, {}).get("parent_id"))
                        parent_cache[category_id] = tuple(parents)
                    association_id = _text(link.get("id"))
                    record = TextureMetadataRecord(
                        name=_text(item.get("name")),
                        provenance=provenance, entity_id=entity_id,
                        category=category_id, role=role_id,
                        texture_id=item["id"], contributor_id=contributor_id,
                        association_id=association_id,
                        entity_name=_text(entity.get("name")),
                        role_name=role_name,
                        category_name=_text(category.get("name")),
                        category_parents=parent_cache[category_id],
                        lod_family_name=_text(entity.get("name")) if lod_marker else "",
                        entity_relationships=entity_links.get(entity_id, ()), **record_common)
                    identity = (source, item["id"], entity_id, role_id, category_id,
                                contributor_id, association_id)
                    index.setdefault((serial.lower(), identifier.lower()), {}).setdefault(identity, record)
    return index


class OfflineTextureMetadataLibrary:
    """Versioned snapshot in a directory; writers coordinate through a lock file.

    ``import_manifest(path)`` returns the source id and replaces its prior copy;
    ``remove_manifest(id)`` returns whether it existed. Malformed stores raise
    ValueError and are never silently replaced. ``get_manifest`` returns the
    immutable original PortableManifest or None. No image files are modified.
    File data is synced before replacement; directory entries are not synced,
    so a sudden power loss can still lose the latest replacement.
    """

    def __init__(self, path=None):
        self.path = Path(path) if path is not None else config_manager.get_data_dir() / "texture_metadata"
        if self.path.is_symlink():
            raise ValueError("Metadata directory cannot be a symlink")
        self._store_path = self.path / "library.json"
        self._mutex = threading.RLock()
        self._manifests = self._load()
        self._index = _build_index(self._manifests)

    def _load(self):
        try:
            return _decode_store(self._store_path)
        except FileNotFoundError:
            if self._store_path.is_symlink():
                raise ValueError("Invalid metadata store")
            return {}

    @contextmanager
    def _writer_lock(self):
        if self.path.is_symlink():
            raise ValueError("Metadata directory cannot be a symlink")
        self.path.mkdir(parents=True, exist_ok=True)
        lock_path = self.path / ".library.lock"
        if lock_path.is_symlink():
            raise ValueError("Metadata lock cannot be a symlink")
        flags = os.O_RDWR | os.O_CREAT | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
        fd = os.open(lock_path, flags, 0o600)
        with os.fdopen(fd, "r+b") as stream:
            if not stat.S_ISREG(os.fstat(stream.fileno()).st_mode):
                raise ValueError("Metadata lock must be a regular file")
            if os.name == "nt":
                import msvcrt
                stream.seek(0, os.SEEK_END)
                if stream.tell() == 0:
                    stream.write(b"\0")
                    stream.flush()
                stream.seek(0)
                msvcrt.locking(stream.fileno(), msvcrt.LK_LOCK, 1)
            else:
                import fcntl
                fcntl.flock(stream.fileno(), fcntl.LOCK_EX)
            try:
                yield
            finally:
                if os.name == "nt":
                    stream.seek(0)
                    msvcrt.locking(stream.fileno(), msvcrt.LK_UNLCK, 1)
                else:
                    fcntl.flock(stream.fileno(), fcntl.LOCK_UN)

    def _commit(self, manifests):
        if len(manifests) > MAX_MANIFESTS or sum(_entry_count(m) for m in manifests.values()) > MAX_RECORDS:
            raise ValueError("Metadata store exceeds entry limit")
        store = {"version": 1, "manifests": [_thaw(m.data) for m in manifests.values()]}
        data = json.dumps(store, ensure_ascii=True, separators=(",", ":"), allow_nan=False).encode("utf-8")
        if len(data) > MAX_STORE_BYTES:
            raise ValueError("Metadata store exceeds size limit")
        index = _build_index(manifests)
        self.path.mkdir(parents=True, exist_ok=True)
        temporary = self.path / (".library-" + uuid.uuid4().hex + ".tmp")
        try:
            with temporary.open("xb") as stream:
                stream.write(data)
                stream.flush()
                os.fsync(stream.fileno())
            os.replace(temporary, self._store_path)
        finally:
            try:
                temporary.unlink()
            except FileNotFoundError:
                pass
        self._manifests, self._index = manifests, index

    def import_manifest(self, path):
        manifest = PortableManifest.load(path)
        _validate_manifest(manifest)
        with self._mutex, self._writer_lock():
            manifests = self._load()
            manifests[manifest.source_catalog_id] = manifest
            self._commit(manifests)
        return manifest.source_catalog_id

    def remove_manifest(self, id):
        with self._mutex, self._writer_lock():
            manifests = self._load()
            if id not in manifests:
                self._manifests, self._index = manifests, _build_index(manifests)
                return False
            del manifests[id]
            self._commit(manifests)
            return True

    def get_manifest(self, id):
        return self._manifests.get(id)

    def list_manifest_ids(self):
        return tuple(self._manifests)

    def find(self, query):
        if not isinstance(query.game_serial, str) or not isinstance(query.texture_filename, str):
            return []
        if query.release_crc is not None and not isinstance(query.release_crc, str):
            return []
        if query.release_region is not None and not isinstance(query.release_region, str):
            return []
        if query.release_revision is not None and not isinstance(query.release_revision, str):
            return []
        basename = query.texture_filename.replace("\\", "/").rsplit("/", 1)[-1]
        suffix = basename.rsplit(".", 1)[-1].casefold() if "." in basename else ""
        target_id = (
            basename[:-(len(suffix) + 1)]
            if suffix in {"png", "dds", "bmp", "tga", "jpg", "jpeg"}
            else basename
        )
        candidates = self._index.get((query.game_serial.lower(), target_id.lower()), {})
        crc = (query.release_crc or "").lower()
        region = (query.release_region or "").strip().casefold()
        revision = (query.release_revision or "").strip().casefold()
        claims = [
            record for record in candidates.values()
            if (not crc or not record.release_crc or record.release_crc.lower() == crc)
            and (not region or not record.release_region or record.release_region.casefold() == region)
            and (not revision or not record.release_revision or record.release_revision.casefold() == revision)
        ]
        # Texture-level claims are compared once per source texture. Multiple
        # differently scoped entity roles on one texture are valid associations.
        unique_textures = {(r.manifest_id, r.texture_id): r for r in claims}
        entity_roles = {}
        for record in claims:
            if not record.entity_id:
                continue
            namespace = record.manifest_id
            role_key = (record.role_name or record.role).strip().casefold()
            entity_roles.setdefault((namespace, role_key), set()).add(
                (record.entity_id, record.entity_name.strip().casefold())
            )
        entity_conflict = any(len(values) > 1 for values in entity_roles.values())
        for namespace in {record.manifest_id for record in claims}:
            untyped = entity_roles.get((namespace, ""), set())
            if untyped:
                all_entities = {
                    identity for (source, _role), values in entity_roles.items()
                    if source == namespace for identity in values
                }
                entity_conflict = entity_conflict or len(all_entities) > 1
        dimensions = (
            {r.name for r in unique_textures.values() if r.name},
            {r.description for r in unique_textures.values() if r.description},
            {r.lod_family for r in claims if r.lod_family},
            {r.relationships for r in unique_textures.values() if r.relationships},
            {r.release_region.casefold() for r in claims if r.release_region},
            {r.release_revision.casefold() for r in claims if r.release_revision},
        )
        conflicting = entity_conflict or any(len(values) > 1 for values in dimensions)
        return [
            replace(
                record,
                ambiguous=(
                    conflicting
                    or (not crc and bool(record.release_crc))
                    or (not region and bool(record.release_region))
                    or (not revision and bool(record.release_revision))
                ),
            )
            for record in claims
        ]

    def close(self):
        """No resources are held open between operations."""
