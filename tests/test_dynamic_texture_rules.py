import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from src.core.mod_manager import ModDatabase, ModManager
from src.core.mod_profile import ModProfile, ModProfileManager
from src.core.texture_metadata_provider import OfflineTextureMetadataLibrary
from src.models.mod import AppConfig, ModInfo, ModType


SERIAL = "SLUS-12345"
NAME = "12345678-1234567890abcdef-12345678.png"
KEY = f"{SERIAL}/replacements/{NAME}"


def rule(id="r", kind="entity", collection="entity", provider="a", enabled=True):
    return {"id": id, "kind": kind, "manifest_id": "catalog",
            "game_serial": SERIAL, "release_crc": "",
            "release_region": "", "release_revision": "",
            "collection_id": collection, "provider_id": provider, "enabled": enabled}


class DynamicRulesTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(dir=".")
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name).resolve()
        self.data = self.root / "data"
        self.target = self.root / "target"
        self.target.mkdir()
        for attr, value in (("MODS_DB_FILE", self.data / "mods.json"),
                            ("PROFILES_FILE", self.data / "profiles.json")):
            p = patch(f"src.core.config_manager.{attr}", value)
            p.start()
            self.addCleanup(p.stop)
        for name, value in (("get_data_dir", self.data),):
            p = patch(f"src.core.config_manager.{name}", return_value=value)
            p.start()
            self.addCleanup(p.stop)
        p = patch("src.core.config_manager.ensure_dirs")
        p.start()
        self.addCleanup(p.stop)
        self.db = ModDatabase()
        for id in ("a", "b"):
            source = self.root / id
            file = source / KEY
            file.parent.mkdir(parents=True)
            file.write_bytes(id.encode())
            self.db.add(ModInfo(id, id, ModType.TEXTURE_PACK, str(source), enabled=True))
        self.manager = ModManager(self.db)
        self.config = AppConfig(textures_path=str(self.target))
        self.profiles = ModProfileManager(str(self.data / "profiles.json"))
        self.profile = self.profiles.create_profile("test")
        self.profile.texture_winners = {}
        self.profiles.set_active("test")
        self.profiles.save()
        self.library = OfflineTextureMetadataLibrary(self.data / "texture_metadata")
        self.write_manifest()

    def write_manifest(self, *, ambiguous=False, crc=""):
        texture = {"id": "t", "game_serial": SERIAL,
                   "pcsx2_identifier": NAME[:-4], "pcsx2_identifier_explicit": True,
                   "file_name": NAME, "lod_family": "lod"}
        if crc:
            texture["release_crc"] = crc
        data = {"manifest_version": 1, "source_catalog_id": "catalog",
                "textures": [texture],
                "texture_entity_associations": [{"texture_id": "t", "entity_id": "entity"}],
                "texture_categories": [{"texture_id": "t", "category_id": "category"}]}
        if ambiguous:
            data["texture_entity_associations"].append({"texture_id": "t", "entity_id": "other"})
        path = self.root / "manifest.json"
        path.write_text(json.dumps(data), encoding="utf-8")
        self.library.import_manifest(path)

    def apply(self, profile=None, rules=None, profiles=None):
        profile = profile or self.profile
        profiles = profiles or self.profiles
        plan = self.manager.preview_dynamic_texture_rules(profile, rules, self.library, self.config)
        return self.manager.apply_dynamic_texture_rules(
            profile, rules, self.library, self.config, profiles=profiles, expected_plan=plan)

    def test_validate_roundtrip_copy_export_and_mapping(self):
        self.profile.texture_rules = [rule()]
        self.profile.texture_rule_snapshot = {KEY: {"provider_id": "a", "rule_id": "r"}}
        self.profiles.save()
        reopened = ModProfileManager(str(self.data / "profiles.json"))
        original = reopened.get_profile("test")
        self.assertEqual(original.texture_rules, [rule()])
        clone = reopened.duplicate_profile("test", "copy")
        clone.texture_rules[0]["provider_id"] = "b"
        self.assertEqual(original.texture_rules[0]["provider_id"], "a")
        self.assertTrue(original.compare_texture_rules(clone))
        original.remap_mod_ids({"a": "mapped"})
        self.assertEqual(original.texture_rules[0]["provider_id"], "mapped")
        self.assertEqual(original.texture_rule_snapshot[KEY]["provider_id"], "mapped")
        exported = self.root / "export.json"
        reopened.export_profile("test", str(exported))
        imported = ModProfileManager(str(self.root / "other.json")).import_profile(str(exported))
        self.assertEqual(imported.texture_rules, original.texture_rules)
        legacy = {key: value for key, value in rule().items()
                  if key not in ("release_region", "release_revision")}
        migrated = ModProfile.from_dict("legacy", {"texture_rules": [legacy]})
        self.assertEqual(migrated.texture_rules[0]["release_region"], "")
        self.assertEqual(migrated.texture_rules[0]["release_revision"], "")
        for invalid in ([rule(enabled=1)], [rule(), rule()], [dict(rule(), kind="unknown")],
                        [dict(rule(), provider_id="")], [dict(rule(), game_serial="slus-12345")],
                        [dict(rule(), release_crc="bad")],
                        [dict(rule(), release_region="x" * 129)], [rule()] * 101):
            with self.subTest(invalid=invalid):
                with self.assertRaises(ValueError):
                    ModProfile.from_dict("bad", {"texture_rules": invalid})

    def test_scopes_overlap_fixed_and_stale_preview(self):
        rules = [rule(), rule("second", "category", "category", "b"),
                 rule("third", "lod_family", "lod", "b")]
        plan = self.manager.preview_dynamic_texture_rules(self.profile, rules, self.library, self.config)
        self.assertEqual(plan["targets"][KEY]["provider_id"], "a")
        self.assertEqual(plan["targets"][KEY]["status"], "resolved")
        self.assertTrue(any("Overlapping" in w for w in plan["warnings"]))
        self.profile.texture_winners[KEY] = "b"
        self.profiles.save()
        fixed = self.manager.preview_dynamic_texture_rules(self.profile, rules, self.library, self.config)
        self.assertEqual(fixed["targets"][KEY]["status"], "fixed")
        with self.assertRaisesRegex(ValueError, "stale"):
            self.manager.apply_dynamic_texture_rules(self.profile, rules, self.library, self.config,
                                                     profiles=self.profiles, expected_plan=plan)
        self.manager.apply_dynamic_texture_rules(self.profile, rules, self.library, self.config,
                                                 profiles=self.profiles, expected_plan=fixed)
        self.assertEqual(self.manager.get_texture_winner(KEY), "b")

    def test_unavailable_ambiguous_and_refresh(self):
        self.apply(rules=[rule(provider="b")])
        self.assertEqual(self.manager.get_texture_winner(KEY), "b")
        unavailable = self.manager.preview_dynamic_texture_rules(
            self.profile, [rule(provider="missing")], self.library, self.config)
        self.assertEqual(unavailable["targets"][KEY]["status"], "unresolved")
        self.apply(rules=[rule(provider="missing")])
        self.assertEqual(self.manager.get_texture_winner(KEY), "b")
        self.write_manifest(ambiguous=True)
        plan = self.manager.preview_dynamic_texture_rules(self.profile, [rule()], self.library, self.config)
        self.assertEqual(plan["targets"][KEY]["status"], "unresolved")
        self.manager.refresh_dynamic_texture_rules(self.config, metadata=self.library, profiles=self.profiles)
        self.assertEqual(self.manager.get_texture_winner(KEY), "b")

    def test_individual_exception_and_profile_switch(self):
        self.apply(rules=[rule()])
        self.manager.set_texture_winner(KEY, "b", self.config)
        reloaded = ModProfileManager(str(self.data / "profiles.json"))
        self.assertEqual(reloaded.get_active().texture_winners, {KEY: "b"})
        other = reloaded.create_profile("other")
        other.texture_winners = {}
        reloaded.save()
        self.apply(profile=other, rules=[rule(provider="a")], profiles=reloaded)
        self.assertEqual(self.manager.get_texture_winner(KEY), "a")
        self.apply(profile=reloaded.get_profile("test"), profiles=reloaded)
        self.assertEqual(self.manager.get_texture_winner(KEY), "b")

    def test_persistence_failure_preserves_deployed_state(self):
        self.apply(rules=[rule()])
        before = (self.target / KEY).read_bytes()
        with patch.object(ModProfileManager, "save", side_effect=OSError("failure")):
            with self.assertRaises(OSError):
                self.apply(rules=[rule(provider="b")])
        self.assertEqual(self.manager.get_texture_winner(KEY), "a")
        self.assertEqual((self.target / KEY).read_bytes(), before)
        self.assertEqual(self.profile.texture_rules, [rule()])

    def test_deployment_failure_rolls_back_persisted_rules_and_outputs(self):
        self.apply(rules=[rule()])
        before_profiles = (self.data / "profiles.json").read_bytes()
        before_target = (self.target / KEY).read_bytes()
        plan = self.manager.preview_dynamic_texture_rules(
            self.profile, [rule(provider="b")], self.library, self.config)
        with patch.object(self.manager, "_reconcile_deployment", side_effect=OSError("deploy failed")):
            with self.assertRaises(RuntimeError):
                self.manager.apply_dynamic_texture_rules(
                    self.profile, [rule(provider="b")], self.library, self.config,
                    profiles=self.profiles, expected_plan=plan)
        self.assertEqual((self.data / "profiles.json").read_bytes(), before_profiles)
        self.assertEqual(self.manager.get_texture_winner(KEY), "a")
        self.assertEqual((self.target / KEY).read_bytes(), before_target)

    def test_release_scope_and_preview_only_refresh(self):
        self.write_manifest(crc="AABBCCDD")
        unknown = self.manager.preview_dynamic_texture_rules(self.profile, [rule()], self.library, self.config)
        self.assertEqual(unknown["targets"][KEY]["status"], "unresolved")
        scoped = dict(rule(), release_crc="AABBCCDD")
        self.apply(rules=[scoped])
        self.write_manifest(ambiguous=True, crc="AABBCCDD")
        before = self.manager.get_texture_winners()
        plan = self.manager.refresh_dynamic_texture_rules(self.config, metadata=self.library, profiles=self.profiles)
        self.assertTrue(plan["needs_review"])
        self.assertEqual(self.manager.get_texture_winners(), before)
        self.library.remove_manifest("catalog")
        plan = self.manager.refresh_dynamic_texture_rules(self.config, metadata=self.library, profiles=self.profiles)
        self.assertTrue(plan["needs_review"])
        self.apply()
        self.assertEqual(self.manager.get_texture_winner(KEY), "a")

    def test_companion_lod_family_export_drives_profile_rule(self):
        target_id = "F00D0001"
        relative = f"{SERIAL}/replacements/{target_id}.png"
        for provider in ("a", "b"):
            path = self.root / provider / relative
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(provider.encode())
        manifest = {
            "manifest_version": 1,
            "source_catalog_id": "catalog",
            "textures": [{
                "id": "exported-texture", "game": "Fable of the Amber Vale",
                "game_serial": SERIAL, "executable_crc": "F1C71001",
                "region": "NTSC-U", "revision": "1.00",
                "file_name": "lod-01.png", "pcsx2_identifier": target_id,
                "pcsx2_identifier_explicit": True,
            }],
            "roles": [{"id": "lod-member", "name": "LOD family member"}],
            "entities": [{
                "id": "family", "name": "Tor House wall LOD family",
                "metadata": {"lod_release_game_id": "serial:SLUS-12345|F1C71001|ntsc-u|1.00"},
            }],
            "texture_entity_associations": [{
                "id": "lod-link", "texture_id": "exported-texture",
                "entity_id": "family", "role_id": "lod-member",
                "metadata": {"lod_order": 0, "lod_member_role": "High-detail"},
            }],
        }
        source = self.root / "companion-export.json"
        source.write_text(json.dumps(manifest), encoding="utf-8")
        self.library.import_manifest(source)

        selected = dict(
            rule("companion-lod", "lod_family", "family", "b"),
            release_crc="F1C71001",
            release_region="NTSC-U",
            release_revision="1.00",
        )
        plan = self.manager.preview_dynamic_texture_rules(
            self.profile, [selected], self.library, self.config,
        )
        self.assertEqual(plan["targets"][relative]["status"], "resolved", plan)
        self.assertEqual(plan["targets"][relative]["provider_id"], "b")
        self.manager.apply_dynamic_texture_rules(
            self.profile, [selected], self.library, self.config,
            profiles=self.profiles, expected_plan=plan,
        )
        self.assertEqual((self.target / relative).read_bytes(), b"b")

    def test_preview_scopes_game_and_refuses_changed_metadata(self):
        other_key = f"SLES-12345/replacements/{NAME}"
        for id in ("a", "b"):
            file = self.root / id / other_key
            file.parent.mkdir(parents=True)
            file.write_bytes(id.encode())
        path = self.root / "manifest.json"
        data = json.loads(path.read_text(encoding="utf-8"))
        data["textures"].append(dict(data["textures"][0], id="other", game_serial="SLES-12345"))
        data["texture_entity_associations"].append({"texture_id": "other", "entity_id": "entity"})
        path.write_text(json.dumps(data), encoding="utf-8")
        self.library.import_manifest(path)
        plan = self.manager.preview_dynamic_texture_rules(self.profile, [rule()], self.library, self.config)
        self.assertIn(KEY, plan["targets"])
        self.assertNotIn(other_key, plan["targets"])
        self.write_manifest(ambiguous=True)
        with self.assertRaisesRegex(ValueError, "stale"):
            self.manager.apply_dynamic_texture_rules(self.profile, [rule()], self.library,
                                                     self.config, profiles=self.profiles, expected_plan=plan)

    def test_pack_change_only_warns_and_preserves_choice(self):
        self.apply(rules=[rule()])
        _count, warnings = self.manager.set_enabled("a", False, self.config)
        self.assertTrue(any("need review" in warning for warning in warnings))
        self.assertEqual(self.manager.get_texture_winner(KEY), "a")
        plan = self.manager.refresh_dynamic_texture_rules(self.config)
        self.assertTrue(plan["needs_review"])
        self.assertEqual(plan["targets"][KEY]["status"], "unresolved")


if __name__ == "__main__":
    unittest.main()
