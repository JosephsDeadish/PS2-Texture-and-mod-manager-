"""Mod Profiles for PS2 Mod Manager.

Allows users to save named mod configurations (profiles) and switch
between them instantly.  A profile captures which mods are enabled and
their load order for each game.

Example profiles::

    "Vanilla+"   — only bug-fix patches, no visual changes
    "HD Graphics" — all texture packs + widescreen PNACH enabled
    "Hardcore"   — gameplay-altering cheats + new character models

Persistence
-----------
Profiles are stored as JSON::

    {
      "version": 1,
      "active_profile": "HD Graphics",
      "profiles": {
        "Vanilla+": {
          "description": "Bug-fix patches only",
          "enabled_mods": ["uuid-pnach-bugfix"],
          "load_order": { "SLUS-20062": ["uuid-pnach-bugfix"] }
        },
        "HD Graphics": {
          "description": "All HD texture packs enabled",
          "enabled_mods": ["uuid-pack-hd-env", "uuid-pack-char"],
          "load_order": {
            "SLUS-20062": ["uuid-pack-hd-env", "uuid-pack-char"]
          }
        }
      }
    }

Public API::

    from src.core.mod_profile import ModProfileManager, ModProfile

    pm = ModProfileManager("/path/to/profiles.json")
    pm.create_profile("HD Graphics", description="All HD packs")
    pm.add_mod_to_profile("HD Graphics", "uuid-pack-hd-env")
    pm.set_active("HD Graphics")
    active = pm.get_active()
    pm.save()
"""

from __future__ import annotations

import logging
import json
import os
import re
import tempfile
from dataclasses import dataclass, field
from pathlib import Path
from pathlib import PurePosixPath
from typing import Callable, Dict, List, Optional

logger = logging.getLogger(__name__)


def _profile_texture_winners(value) -> Optional[Dict[str, str]]:
    """Validate path-to-provider decisions while preserving unavailable provider IDs."""
    if value is None:
        return None
    if not isinstance(value, dict):
        raise ValueError("Texture winners must map relative texture paths to provider IDs")
    winners = {}
    for key, provider_id in value.items():
        if (
            not isinstance(key, str) or not key or "\\" in key or "\x00" in key
            or PurePosixPath(key).is_absolute()
            or any(part in ("", ".", "..") for part in key.split("/"))
        ):
            raise ValueError("Texture winner paths must be safe relative POSIX paths")
        if not isinstance(provider_id, str) or not provider_id:
            raise ValueError("Texture winner provider IDs must be non-empty strings")
        winners[PurePosixPath(key).as_posix()] = provider_id
    return winners


def validate_texture_rules(value) -> List[dict]:
    """Validate and copy ordered, explicitly identified dynamic texture rules."""
    if not isinstance(value, list) or len(value) > 100:
        raise ValueError("Texture rules must be a list of at most 100 rules")
    fields = {"id", "kind", "manifest_id", "game_serial", "release_crc",
              "release_region", "release_revision", "collection_id", "provider_id", "enabled"}
    required_fields = fields - {"release_crc", "release_region", "release_revision"}
    rules, ids = [], set()
    for rule in value:
        if (not isinstance(rule, dict) or not required_fields.issubset(rule)
                or set(rule).difference(fields)):
            raise ValueError("Invalid texture rule fields")
        rule = {"release_crc": "", "release_region": "", "release_revision": "", **rule}
        if rule["kind"] not in ("entity", "category", "lod_family"):
            raise ValueError("Invalid texture rule kind")
        for key in ("id", "manifest_id", "collection_id", "provider_id"):
            item = rule[key]
            if not isinstance(item, str) or not item.strip() or len(item) > 4096 or "\x00" in item:
                raise ValueError(f"Invalid texture rule {key}")
        if type(rule["enabled"]) is not bool:
            raise ValueError("Texture rule enabled must be a boolean")
        if not isinstance(rule["game_serial"], str) or not re.fullmatch(r"[A-Z]{4}-[0-9]{5}", rule["game_serial"]):
            raise ValueError("Texture rule game_serial must be a canonical PS2 serial")
        if not isinstance(rule["release_crc"], str) or not re.fullmatch(r"(?:[0-9A-Fa-f]{8})?", rule["release_crc"]):
            raise ValueError("Texture rule release_crc must be empty or eight hexadecimal digits")
        for key in ("release_region", "release_revision"):
            value = rule[key]
            if (not isinstance(value, str) or len(value) > 128
                    or any(ord(char) < 32 or ord(char) == 127 for char in value)):
                raise ValueError(f"Texture rule {key} must be a safe string of at most 128 characters")
        if rule["id"] in ids:
            raise ValueError("Texture rule IDs must be unique")
        ids.add(rule["id"])
        rules.append(dict(rule))
    return rules


def _texture_rule_snapshot(value) -> dict:
    if not isinstance(value, dict) or len(value) > 100_000:
        raise ValueError("Invalid dynamic texture snapshot")
    result = {}
    for path, entry in value.items():
        if not isinstance(entry, dict) or set(entry) != {"provider_id", "rule_id"}:
            raise ValueError("Invalid dynamic texture snapshot entry")
        _profile_texture_winners({path: entry["provider_id"]})
        if not isinstance(entry["rule_id"], str) or not entry["rule_id"].strip():
            raise ValueError("Invalid dynamic texture snapshot rule ID")
        result[path] = dict(entry)
    return result


# ---------------------------------------------------------------------------
# Data classes
# ---------------------------------------------------------------------------

@dataclass
class ModProfile:
    """A named collection of enabled mods with an optional load order.

    Attributes
    ----------
    name:
        Human-readable profile name (e.g. ``"HD Graphics"``).
    description:
        Optional short description shown in the UI.
    enabled_mods:
        List of mod UUIDs/IDs that are enabled in this profile.
    load_order:
        Per-serial load order: ``{serial: [pack_id, …]}``.
        Items are ordered from lowest priority (index 0) to highest.
    priorities:
        Optional saved global deployment priorities: ``{mod_id: integer}``.
    texture_winners:
        Optional per-deployment-relative-path provider preferences. ``None``
        denotes a legacy profile that has not yet been migrated.
    """

    name: str
    description: str = ""
    enabled_mods: List[str] = field(default_factory=list)
    load_order: Dict[str, List[str]] = field(default_factory=dict)
    priorities: Dict[str, int] = field(default_factory=dict)
    texture_winners: Optional[Dict[str, str]] = None
    texture_rules: List[dict] = field(default_factory=list)
    texture_rule_snapshot: Dict[str, dict] = field(default_factory=dict)

    def to_dict(self) -> dict:
        data = {
            "description": self.description,
            "enabled_mods": list(self.enabled_mods),
            "load_order": {k: list(v) for k, v in self.load_order.items()},
            "priorities": dict(self.priorities),
            "texture_rules": validate_texture_rules(self.texture_rules),
            "texture_rule_snapshot": _texture_rule_snapshot(self.texture_rule_snapshot),
        }
        if self.texture_winners is not None:
            data["texture_winners"] = dict(self.texture_winners)
        return data

    @classmethod
    def from_dict(cls, name: str, data: dict) -> "ModProfile":
        enabled = data.get("enabled_mods", [])
        if not isinstance(enabled, list):
            enabled = []
        lo = data.get("load_order", {})
        if not isinstance(lo, dict):
            lo = {}
        priorities = data.get("priorities", {})
        if not isinstance(priorities, dict):
            priorities = {}
        texture_winners = data.get("texture_winners")
        return cls(
            name=name,
            description=str(data.get("description", "")),
            enabled_mods=list(dict.fromkeys(str(x) for x in enabled)),
            load_order={k: [str(x) for x in v] for k, v in lo.items()
                        if isinstance(v, list)},
            priorities={
                mod_id: priority for mod_id, priority in priorities.items()
                if isinstance(mod_id, str) and mod_id and type(priority) is int
            },
            texture_winners=_profile_texture_winners(texture_winners),
            texture_rules=validate_texture_rules(data.get("texture_rules", [])),
            texture_rule_snapshot=_texture_rule_snapshot(data.get("texture_rule_snapshot", {})),
        )

    def is_mod_enabled(self, mod_id: str) -> bool:
        """Return ``True`` if *mod_id* is part of this profile."""
        return mod_id in self.enabled_mods

    def add_mod(self, mod_id: str) -> bool:
        """Add *mod_id* to the profile's enabled list.

        Returns ``True`` if added, ``False`` if already present.
        """
        if mod_id not in self.enabled_mods:
            self.enabled_mods.append(mod_id)
            return True
        return False

    def remove_mod(self, mod_id: str) -> bool:
        """Remove *mod_id* from the profile.

        Returns ``True`` if removed.
        """
        removed = mod_id in self.enabled_mods or mod_id in self.priorities
        self.enabled_mods[:] = [item for item in self.enabled_mods if item != mod_id]
        for serial in list(self.load_order):
            order = self.load_order[serial]
            if mod_id in order:
                removed = True
                remaining = [item for item in order if item != mod_id]
                if remaining:
                    self.load_order[serial] = remaining
                else:
                    del self.load_order[serial]
        self.priorities.pop(mod_id, None)
        return removed

    def set_load_order(self, serial: str, order: List[str]) -> None:
        """Set the load order for *serial* within this profile."""
        seen: set = set()
        deduped: List[str] = []
        for item in order:
            if item not in seen:
                seen.add(item)
                deduped.append(item)
        self.load_order[serial] = deduped

    def remap_mod_ids(self, mapping: Dict[str, str]) -> int:
        """Replace explicitly mapped IDs throughout this profile.

        Targets must be unique so two unrelated source mods cannot silently
        collapse into one local mod. Unmapped IDs are retained for review.
        """
        if not isinstance(mapping, dict) or any(
            not isinstance(source, str) or not source
            or not isinstance(target, str) or not target
            for source, target in mapping.items()
        ):
            raise ValueError("Mod ID mappings must contain non-empty string IDs")
        if len(set(mapping.values())) != len(mapping):
            raise ValueError("Each source mod must map to a different installed mod")

        remapped_enabled = [mapping.get(mid, mid) for mid in self.enabled_mods]
        if len(set(remapped_enabled)) != len(remapped_enabled):
            raise ValueError("A mapping would collide with another mod already in the profile")
        remapped_priorities = {
            mapping.get(mod_id, mod_id): priority
            for mod_id, priority in self.priorities.items()
        }
        if len(remapped_priorities) != len(self.priorities):
            raise ValueError("A mapping would collide with another saved mod priority")
        remapped_texture_winners = (
            {
                path: mapping.get(provider_id, provider_id)
                for path, provider_id in self.texture_winners.items()
            }
            if self.texture_winners is not None else None
        )
        referenced_ids = set(self.enabled_mods).union(self.priorities)
        if self.texture_winners:
            referenced_ids.update(self.texture_winners.values())
        referenced_ids.update(rule["provider_id"] for rule in validate_texture_rules(self.texture_rules))
        referenced_ids.update(item["provider_id"] for item in self.texture_rule_snapshot.values())
        referenced_ids.update(
            mod_id for order in self.load_order.values() for mod_id in order
        )
        if len({mapping.get(mod_id, mod_id) for mod_id in referenced_ids}) != len(referenced_ids):
            raise ValueError("A mapping would collide with another referenced profile mod")
        changed = sum(
            1 for mod_id in referenced_ids
            if mod_id in mapping and mapping[mod_id] != mod_id
        )
        self.enabled_mods = remapped_enabled
        self.load_order = {
            serial: list(dict.fromkeys(mapping.get(mid, mid) for mid in order))
            for serial, order in self.load_order.items()
        }
        self.priorities = remapped_priorities
        self.texture_winners = remapped_texture_winners
        self.texture_rules = [
            {**rule, "provider_id": mapping.get(rule["provider_id"], rule["provider_id"])}
            for rule in self.texture_rules
        ]
        self.texture_rule_snapshot = {
            path: {**item, "provider_id": mapping.get(item["provider_id"], item["provider_id"])}
            for path, item in self.texture_rule_snapshot.items()
        }
        return changed

    def compare_texture_rules(self, other: "ModProfile") -> tuple:
        """Return ordered rule snapshots when they differ, otherwise an empty tuple."""
        left, right = validate_texture_rules(self.texture_rules), validate_texture_rules(other.texture_rules)
        return (left, right) if left != right else ()

    def compare_texture_winners(self, other: "ModProfile") -> Dict[str, tuple]:
        """Return changed texture paths mapped to (this provider, other provider)."""
        left = self.texture_winners or {}
        right = other.texture_winners or {}
        return {
            path: (left.get(path), right.get(path))
            for path in sorted(set(left) | set(right))
            if left.get(path) != right.get(path)
        }

    def get_load_order(self, serial: str) -> List[str]:
        """Return the load order for *serial* (copy, or ``[]`` if unset)."""
        return list(self.load_order.get(serial, []))

    def set_priority(self, mod_id: str, priority: int) -> None:
        """Save a deployment priority for one mod in this profile."""
        if not isinstance(mod_id, str) or not mod_id:
            raise ValueError("Mod ID must be a non-empty string")
        if type(priority) is not int:
            raise ValueError("Mod priority must be an integer")
        self.priorities[mod_id] = priority

    def get_priority(self, mod_id: str) -> Optional[int]:
        """Return the saved deployment priority, or ``None`` if not captured."""
        return self.priorities.get(mod_id)


def map_unmatched_profile_mods(
    profile: ModProfile,
    installed_ids: List[str],
    choose_target: Callable[[str, List[str]], Optional[str]],
) -> int:
    """Map missing profile IDs only through explicit, unique user choices.

    ``choose_target`` receives the missing ID and currently available local IDs,
    returning one choice or ``None`` to leave the remaining IDs unmatched.
    """
    available = list(dict.fromkeys(
        mod_id for mod_id in installed_ids if isinstance(mod_id, str) and mod_id
    ))
    referenced_ids = list(dict.fromkeys([
        *profile.enabled_mods,
        *(mod_id for order in profile.load_order.values() for mod_id in order),
        *profile.priorities,
        *(profile.texture_winners.values() if profile.texture_winners else ()),
        *(rule["provider_id"] for rule in validate_texture_rules(profile.texture_rules)),
        *(entry["provider_id"] for entry in _texture_rule_snapshot(profile.texture_rule_snapshot).values()),
    ]))
    missing = [mod_id for mod_id in referenced_ids if mod_id not in available]
    used = set(referenced_ids).intersection(available)
    mapping = {}
    for missing_id in missing:
        choices = [mod_id for mod_id in available if mod_id not in used]
        if not choices:
            break
        target = choose_target(missing_id, choices)
        if target is None:
            break
        if target == "":
            continue
        if target not in choices:
            raise ValueError("Selected profile mapping is not an available local mod")
        mapping[missing_id] = target
        used.add(target)
    return profile.remap_mod_ids(mapping)


# ---------------------------------------------------------------------------
# Profile manager
# ---------------------------------------------------------------------------

class ModProfileManager:
    """Manages named mod profiles and the currently active one.

    Parameters
    ----------
    profiles_file:
        Path to the JSON persistence file.
    """

    _VERSION = 1
    _EXPORT_FORMAT = "ps2-mod-manager-profile"
    _EXPORT_VERSION = 1

    def __init__(self, profiles_file: str) -> None:
        self._path = Path(profiles_file)
        self._profiles: Dict[str, ModProfile] = {}
        self._active: Optional[str] = None
        self._load_error = ""
        self._load()

    # ------------------------------------------------------------------
    # Persistence
    # ------------------------------------------------------------------

    @property
    def load_error(self) -> str:
        """Return the load error, if the existing profile store could not be read."""
        return self._load_error

    def _load(self) -> None:
        if not self._path.exists():
            return
        try:
            raw = json.loads(self._path.read_text(encoding="utf-8"))
            if not isinstance(raw, dict):
                raise ValueError(f"expected JSON object, got {type(raw).__name__}")
            profiles = raw.get("profiles", {})
            if not isinstance(profiles, dict):
                raise ValueError("profiles must be a JSON object")
            loaded = {}
            for pname, pdata in profiles.items():
                if not isinstance(pdata, dict):
                    raise ValueError(f"profile {pname!r} must be a JSON object")
                if not isinstance(pdata.get("enabled_mods", []), list):
                    raise ValueError(f"profile {pname!r} has an invalid enabled-mod list")
                order = pdata.get("load_order", {})
                if not isinstance(order, dict) or any(
                    not isinstance(value, list) for value in order.values()
                ):
                    raise ValueError(f"profile {pname!r} has an invalid load order")
                priorities = pdata.get("priorities", {})
                if not isinstance(priorities, dict) or any(
                    not isinstance(mod_id, str) or not mod_id
                    or type(priority) is not int
                    for mod_id, priority in priorities.items()
                ):
                    raise ValueError(f"profile {pname!r} has invalid mod priorities")
                if "texture_winners" in pdata:
                    _profile_texture_winners(pdata["texture_winners"])
                loaded[pname] = ModProfile.from_dict(pname, pdata)
            active = raw.get("active_profile")
            if active is not None and not isinstance(active, str):
                raise ValueError("active_profile must be a string")
            self._profiles = loaded
            if active and active in loaded:
                self._active = active
        except (OSError, UnicodeError, ValueError, TypeError) as exc:
            self._load_error = str(exc)
            logger.warning("Failed to load mod profiles file %s: %s", self._path, exc)

    def save(self) -> None:
        """Sync profile contents before atomic replacement, without directory fsync."""
        if self._load_error:
            raise ValueError(
                f"Profiles could not be loaded from {self._path}: {self._load_error}. "
                "The original file has not been changed. Repair or restore it, then reopen Profiles."
            )
        payload = json.dumps({
            "version": self._VERSION,
            "active_profile": self._active or "",
            "profiles": {
                name: prof.to_dict()
                for name, prof in self._profiles.items()
            },
        }, indent=2)
        from src.core.deployment_transaction import active_transaction, _sync_directory
        transaction = active_transaction()
        if transaction is not None:
            transaction.before_metadata_write(self._path, payload.encode("utf-8"))
        self._path.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp = tempfile.mkstemp(
            dir=str(self._path.parent),
            prefix=".profiles_tmp_",
        )
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                fh.write(payload)
                fh.flush()
                os.fsync(fh.fileno())
            os.replace(tmp, str(self._path))
            _sync_directory(self._path.parent)
            if transaction is not None:
                transaction.after_metadata_write(self._path)
        except BaseException as exc:
            logger.warning("Failed to save mod profiles file %s: %s", self._path, exc)
            try:
                os.unlink(tmp)
            except OSError as cleanup_exc:
                logger.warning(
                    "Could not remove temporary profiles file %s after save failure: %s",
                    tmp,
                    cleanup_exc,
                )
            raise

    def export_profile(self, name: str, destination: str) -> None:
        """Export one profile to a portable JSON file without replacing files."""
        profile = self._profiles.get(name)
        if profile is None:
            raise ValueError(f"Profile does not exist: {name!r}")
        payload = json.dumps({
            "format": self._EXPORT_FORMAT,
            "version": self._EXPORT_VERSION,
            "profile": {"name": name, **profile.to_dict()},
        }, ensure_ascii=False, indent=2)
        path = Path(destination)
        path.parent.mkdir(parents=True, exist_ok=True)
        created = False
        try:
            with path.open("x", encoding="utf-8", newline="\n") as stream:
                created = True
                stream.write(payload)
                stream.write("\n")
        except Exception:
            if created:
                try:
                    path.unlink()
                except OSError as cleanup_exc:
                    logger.warning("Could not remove partial profile export %s: %s", path, cleanup_exc)
            raise

    def import_profile(self, source: str) -> ModProfile:
        """Import one validated profile; duplicate names are never overwritten."""
        try:
            payload = json.loads(Path(source).read_text(encoding="utf-8"))
        except (OSError, UnicodeError, json.JSONDecodeError) as exc:
            raise ValueError(f"Could not read profile export: {exc}") from exc
        if not isinstance(payload, dict):
            raise ValueError("Profile export must be a JSON object")
        if payload.get("format") != self._EXPORT_FORMAT or payload.get("version") != self._EXPORT_VERSION:
            raise ValueError("Unsupported profile export format or version")
        data = payload.get("profile")
        if not isinstance(data, dict):
            raise ValueError("Profile export is missing its profile object")
        name = data.get("name")
        description = data.get("description", "")
        enabled = data.get("enabled_mods", [])
        load_order = data.get("load_order", {})
        priorities = data.get("priorities", {})
        texture_winners = data.get("texture_winners")
        texture_rules = validate_texture_rules(data.get("texture_rules", []))
        texture_rule_snapshot = _texture_rule_snapshot(data.get("texture_rule_snapshot", {}))
        if not isinstance(name, str) or not name.strip():
            raise ValueError("Profile name must be a non-empty string")
        if not isinstance(description, str):
            raise ValueError("Profile description must be a string")
        if not isinstance(enabled, list) or any(not isinstance(item, str) or not item for item in enabled):
            raise ValueError("Enabled mods must be a list of non-empty string IDs")
        if not isinstance(load_order, dict) or any(
            not isinstance(serial, str) or not isinstance(order, list)
            or any(not isinstance(item, str) or not item for item in order)
            for serial, order in load_order.items()
        ):
            raise ValueError("Load order must map serials to lists of non-empty string IDs")
        if not isinstance(priorities, dict) or any(
            not isinstance(mod_id, str) or not mod_id
            or type(priority) is not int
            for mod_id, priority in priorities.items()
        ):
            raise ValueError("Priorities must map non-empty mod IDs to integer priorities")
        try:
            _profile_texture_winners(texture_winners)
        except ValueError as exc:
            raise ValueError(str(exc)) from exc
        name = name.strip()
        if name in self._profiles:
            raise ValueError(f"Profile already exists: {name!r}")
        profile = ModProfile.from_dict(name, {
            "description": description,
            "enabled_mods": enabled,
            "load_order": load_order,
            "priorities": priorities,
            "texture_winners": texture_winners,
            "texture_rules": texture_rules,
            "texture_rule_snapshot": texture_rule_snapshot,
        })
        self._profiles[name] = profile
        return profile

    # ------------------------------------------------------------------
    # Profile CRUD
    # ------------------------------------------------------------------

    def create_profile(
        self,
        name: str,
        description: str = "",
        enabled_mods: Optional[List[str]] = None,
    ) -> ModProfile:
        """Create a new empty profile.

        Parameters
        ----------
        name:
            Profile name.  Must be unique; raises ``ValueError`` if a
            profile with this name already exists.
        description:
            Short optional description.
        enabled_mods:
            Optional initial list of enabled mod IDs.

        Returns
        -------
        ModProfile
            The newly created profile.

        Raises
        ------
        ValueError
            If a profile named *name* already exists.
        """
        if name in self._profiles:
            raise ValueError(f"Profile already exists: {name!r}")
        profile = ModProfile(
            name=name,
            description=description,
            enabled_mods=list(enabled_mods or []),
        )
        self._profiles[name] = profile
        return profile

    def get_profile(self, name: str) -> Optional[ModProfile]:
        """Return the profile named *name*, or ``None``."""
        return self._profiles.get(name)

    def delete_profile(self, name: str) -> bool:
        """Delete the profile named *name*.

        Returns ``True`` if it existed and was removed.  If the deleted
        profile was active, the active profile is cleared.
        """
        if name not in self._profiles:
            return False
        del self._profiles[name]
        if self._active == name:
            self._active = None
        return True

    def rename_profile(self, old_name: str, new_name: str) -> bool:
        """Rename a profile.

        Returns ``False`` if *old_name* does not exist or *new_name*
        already exists.
        """
        if old_name not in self._profiles:
            return False
        if new_name in self._profiles and new_name != old_name:
            return False
        profile = self._profiles.pop(old_name)
        profile.name = new_name
        self._profiles[new_name] = profile
        if self._active == old_name:
            self._active = new_name
        return True

    def list_profiles(self) -> List[str]:
        """Return a sorted list of all profile names."""
        return sorted(self._profiles.keys())

    def profile_count(self) -> int:
        """Return the total number of saved profiles."""
        return len(self._profiles)

    # ------------------------------------------------------------------
    # Active profile
    # ------------------------------------------------------------------

    def set_active(self, name: str) -> bool:
        """Set the active profile to *name*.

        Returns ``False`` if *name* does not exist.
        """
        if name not in self._profiles:
            return False
        self._active = name
        return True

    def get_active_name(self) -> Optional[str]:
        """Return the name of the currently active profile, or ``None``."""
        return self._active

    def get_active(self) -> Optional[ModProfile]:
        """Return the currently active :class:`ModProfile`, or ``None``."""
        if self._active:
            return self._profiles.get(self._active)
        return None

    def clear_active(self) -> None:
        """Deactivate the current profile (set active to ``None``)."""
        self._active = None

    # ------------------------------------------------------------------
    # Convenience helpers
    # ------------------------------------------------------------------

    def add_mod_to_profile(self, profile_name: str, mod_id: str) -> bool:
        """Add *mod_id* to the named profile.

        Returns ``False`` if the profile does not exist.
        """
        profile = self._profiles.get(profile_name)
        if profile is None:
            return False
        profile.add_mod(mod_id)
        return True

    def remove_mod_from_profile(self, profile_name: str, mod_id: str) -> bool:
        """Remove *mod_id* from the named profile.

        Returns ``False`` if the profile does not exist.
        """
        profile = self._profiles.get(profile_name)
        if profile is None:
            return False
        return profile.remove_mod(mod_id)

    def is_mod_in_active_profile(self, mod_id: str) -> bool:
        """Return ``True`` if *mod_id* is enabled in the active profile."""
        active = self.get_active()
        if active is None:
            return False
        return active.is_mod_enabled(mod_id)

    def duplicate_profile(self, source_name: str, new_name: str) -> Optional[ModProfile]:
        """Create a copy of *source_name* under *new_name*.

        Returns the new profile, or ``None`` if *source_name* does not
        exist or *new_name* already exists.
        """
        source = self._profiles.get(source_name)
        if source is None:
            return None
        if new_name in self._profiles:
            return None
        clone = ModProfile(
            name=new_name,
            description=source.description,
            enabled_mods=list(source.enabled_mods),
            load_order={k: list(v) for k, v in source.load_order.items()},
            priorities=dict(source.priorities),
            texture_winners=(
                dict(source.texture_winners)
                if source.texture_winners is not None else None
            ),
            texture_rules=validate_texture_rules(source.texture_rules),
            texture_rule_snapshot=_texture_rule_snapshot(source.texture_rule_snapshot),
        )
        self._profiles[new_name] = clone
        return clone
