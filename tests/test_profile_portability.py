"""Tests for safe single-profile JSON portability."""

import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from src.core.mod_profile import ModProfileManager, map_unmatched_profile_mods


class ProfilePortabilityTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(dir=".")
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.manager = ModProfileManager(str(self.root / "profiles.json"))

    def test_save_flushes_and_syncs_complete_contents_before_replacement(self):
        profile = self.manager.create_profile("HD", enabled_mods=["base", "override"])
        profile.set_load_order("SLUS-00001", ["base", "override"])
        self.manager.set_active("HD")
        expected = {
            "version": 1,
            "active_profile": "HD",
            "profiles": {"HD": profile.to_dict()},
        }
        events = []
        real_fsync = os.fsync
        real_replace = os.replace

        def sync(fd):
            staged = list(self.root.glob(".profiles_tmp_*"))
            self.assertEqual(len(staged), 1)
            self.assertEqual(json.loads(staged[0].read_text(encoding="utf-8")), expected)
            self.assertFalse((self.root / "profiles.json").exists())
            real_fsync(fd)
            events.append("fsync")

        def replace(source, destination):
            self.assertEqual(events, ["fsync"])
            real_replace(source, destination)
            events.append("replace")

        with patch("src.core.mod_profile.os.fsync", side_effect=sync), patch(
            "src.core.mod_profile.os.replace", side_effect=replace
        ):
            self.manager.save()

        self.assertEqual(events, ["fsync", "replace"])
        reloaded = ModProfileManager(str(self.root / "profiles.json"))
        self.assertEqual(reloaded.get_active().to_dict(), profile.to_dict())
        self.assertEqual(reloaded.get_active().name, "HD")
        self.assertEqual(list(self.root.glob(".profiles_tmp_*")), [])

    def test_save_serialization_failure_preserves_original_without_tempfile(self):
        self.manager.create_profile("Original")
        self.manager.save()
        path = self.root / "profiles.json"
        original = path.read_bytes()
        self.manager.get_profile("Original").description = object()

        with patch("src.core.mod_profile.tempfile.mkstemp") as create_temp, patch(
            "src.core.mod_profile.os.replace"
        ) as replace:
            with self.assertRaises(TypeError):
                self.manager.save()

        create_temp.assert_not_called()
        replace.assert_not_called()
        self.assertEqual(path.read_bytes(), original)
        self.assertEqual(list(self.root.glob(".profiles_tmp_*")), [])

    def test_save_fsync_failure_preserves_original_and_removes_tempfile(self):
        self.manager.create_profile("Original")
        self.manager.save()
        path = self.root / "profiles.json"
        original = path.read_bytes()
        self.manager.create_profile("New")

        with patch(
            "src.core.mod_profile.os.fsync", side_effect=OSError("sync failed")
        ), patch("src.core.mod_profile.os.replace") as replace:
            with self.assertRaisesRegex(OSError, "sync failed"):
                self.manager.save()

        replace.assert_not_called()
        self.assertEqual(path.read_bytes(), original)
        self.assertEqual(list(self.root.glob(".profiles_tmp_*")), [])

    def test_save_replace_failure_preserves_original_and_removes_tempfile(self):
        self.manager.create_profile("Original")
        self.manager.save()
        path = self.root / "profiles.json"
        original = path.read_bytes()
        self.manager.create_profile("New")

        with patch(
            "src.core.mod_profile.os.replace", side_effect=OSError("replace failed")
        ):
            with self.assertRaisesRegex(OSError, "replace failed"):
                self.manager.save()

        self.assertEqual(path.read_bytes(), original)
        self.assertEqual(list(self.root.glob(".profiles_tmp_*")), [])

    def test_save_interruptions_preserve_original_and_remove_staged_file(self):
        destination = self.root / "profiles.json"
        original = b'{"profiles": {"Original": {}}}'
        destination.write_bytes(original)
        self.manager.create_profile("HD")

        for operation in ("json.dumps", "os.fsync", "os.replace"):
            with self.subTest(operation=operation):
                with patch(f"src.core.mod_profile.{operation}", side_effect=KeyboardInterrupt):
                    with self.assertRaises(KeyboardInterrupt):
                        self.manager.save()
                self.assertEqual(destination.read_bytes(), original)
                self.assertEqual(list(self.root.glob(".profiles_tmp_*")), [])

    def test_export_import_round_trip_preserves_profile_data_without_activating(self):
        profile = self.manager.create_profile(
            "HD & Widescreen",
            description="Portable setup",
            enabled_mods=["mod-a", "mod-b"],
        )
        profile.set_load_order("SLUS-00001", ["mod-a", "mod-b"])
        profile.set_priority("mod-a", 12)
        profile.texture_winners = {"SLUS-00001/replacements/eyes.png": "mod-b"}
        self.manager.set_active(profile.name)
        export = self.root / "portable.ps2profile.json"
        self.manager.export_profile(profile.name, str(export))

        imported_manager = ModProfileManager(str(self.root / "other.json"))
        imported = imported_manager.import_profile(str(export))
        self.assertEqual(imported.name, profile.name)
        self.assertEqual(imported.description, "Portable setup")
        self.assertEqual(imported.enabled_mods, ["mod-a", "mod-b"])
        self.assertEqual(imported.get_load_order("SLUS-00001"), ["mod-a", "mod-b"])
        self.assertEqual(imported.get_priority("mod-a"), 12)
        self.assertEqual(
            imported.texture_winners,
            {"SLUS-00001/replacements/eyes.png": "mod-b"},
        )
        self.assertIsNone(imported_manager.get_active())

    def test_priority_snapshots_round_trip_duplicate_and_remap(self):
        profile = self.manager.create_profile("HD", enabled_mods=["source", "other"])
        profile.set_priority("source", 25)
        profile.set_priority("other", -3)
        profile.texture_winners = {"SLUS-00001/replacements/body.png": "source"}
        clone = self.manager.duplicate_profile("HD", "Copy")
        self.assertEqual(clone.priorities, {"source": 25, "other": -3})
        self.assertEqual(
            clone.texture_winners,
            {"SLUS-00001/replacements/body.png": "source"},
        )

        self.assertEqual(clone.remap_mod_ids({"source": "local"}), 1)
        self.assertEqual(clone.priorities, {"local": 25, "other": -3})
        self.assertEqual(
            clone.texture_winners,
            {"SLUS-00001/replacements/body.png": "local"},
        )
        self.assertEqual(
            clone.compare_texture_winners(profile),
            {"SLUS-00001/replacements/body.png": ("local", "source")},
        )
        clone.remove_mod("local")
        self.assertEqual(clone.priorities, {"other": -3})
        self.assertEqual(
            clone.texture_winners,
            {"SLUS-00001/replacements/body.png": "local"},
        )

        self.manager.save()
        loaded = ModProfileManager(str(self.root / "profiles.json"))
        self.assertEqual(loaded.get_profile("HD").get_priority("source"), 25)
        self.assertEqual(
            loaded.get_profile("HD").texture_winners,
            {"SLUS-00001/replacements/body.png": "source"},
        )

    def test_invalid_priorities_are_rejected_without_overwriting_profiles(self):
        for priorities in ([], {"mod": True}, {"": 4}, {"mod": "high"}):
            with self.subTest(priorities=priorities):
                source = self.root / "invalid.json"
                source.write_text(json.dumps({
                    "format": "ps2-mod-manager-profile",
                    "version": 1,
                    "profile": {
                        "name": "Bad", "description": "",
                        "enabled_mods": [], "load_order": {},
                        "priorities": priorities,
                    },
                }), encoding="utf-8")
                with self.assertRaisesRegex(ValueError, "Priorities"):
                    self.manager.import_profile(str(source))
                self.assertEqual(self.manager.list_profiles(), [])

    def test_import_rejects_unsafe_texture_decisions(self):
        for choices in (
            {"../outside.png": "pack"},
            {"textures\\body.png": "pack"},
            {"textures/body.png": ""},
        ):
            with self.subTest(choices=choices):
                source = self.root / "invalid.json"
                source.write_text(json.dumps({
                    "format": "ps2-mod-manager-profile",
                    "version": 1,
                    "profile": {
                        "name": "Bad", "description": "",
                        "enabled_mods": [], "load_order": {},
                        "texture_winners": choices,
                    },
                }), encoding="utf-8")
                with self.assertRaisesRegex(ValueError, "Texture winner"):
                    self.manager.import_profile(str(source))
                self.assertEqual(self.manager.list_profiles(), [])

    def test_legacy_profile_omits_texture_snapshot_until_migrated(self):
        profile = self.manager.create_profile("Legacy")
        self.assertIsNone(profile.texture_winners)
        self.manager.save()
        stored = json.loads((self.root / "profiles.json").read_text())
        self.assertNotIn("texture_winners", stored["profiles"]["Legacy"])
        loaded = ModProfileManager(str(self.root / "profiles.json"))
        self.assertIsNone(loaded.get_profile("Legacy").texture_winners)

    def test_export_refuses_to_overwrite_existing_file(self):
        self.manager.create_profile("HD")
        export = self.root / "existing.json"
        export.write_text("keep me", encoding="utf-8")
        with self.assertRaises(FileExistsError):
            self.manager.export_profile("HD", str(export))
        self.assertEqual(export.read_text(encoding="utf-8"), "keep me")

    def test_import_rejects_malformed_data_without_mutating_profiles(self):
        invalid = self.root / "invalid.json"
        invalid.write_text(json.dumps({
            "format": "ps2-mod-manager-profile",
            "version": 1,
            "profile": {
                "name": "Bad", "description": "bad",
                "enabled_mods": ["valid", 3],
                "load_order": {},
            },
        }), encoding="utf-8")
        self.manager.create_profile("Existing")
        with self.assertRaisesRegex(ValueError, "Enabled mods"):
            self.manager.import_profile(str(invalid))
        self.assertEqual(self.manager.list_profiles(), ["Existing"])

    def test_import_rejects_duplicate_name_without_overwriting(self):
        existing = self.manager.create_profile("HD", description="original")
        export = self.root / "portable.json"
        source = ModProfileManager(str(self.root / "source.json"))
        source.create_profile("HD", description="replacement")
        source.export_profile("HD", str(export))
        with self.assertRaisesRegex(ValueError, "already exists"):
            self.manager.import_profile(str(export))
        self.assertEqual(self.manager.get_profile("HD").description, existing.description)

    def test_import_rejects_unknown_export_version(self):
        invalid = self.root / "future.json"
        invalid.write_text(json.dumps({
            "format": "ps2-mod-manager-profile",
            "version": 99,
            "profile": {"name": "Future"},
        }), encoding="utf-8")
        with self.assertRaisesRegex(ValueError, "Unsupported"):
            self.manager.import_profile(str(invalid))
        self.assertEqual(self.manager.list_profiles(), [])

    def test_explicit_id_mapping_updates_enabled_mods_and_load_order(self):
        profile = self.manager.create_profile(
            "Portable",
            enabled_mods=["source-a", "missing", "source-b"],
        )
        profile.set_load_order("SLUS-00001", ["source-a", "source-b", "source-a"])
        profile.set_priority("source-a", 5)
        self.assertEqual(profile.remap_mod_ids({"source-a": "local-a"}), 1)
        self.assertEqual(profile.enabled_mods, ["local-a", "missing", "source-b"])
        self.assertEqual(profile.get_load_order("SLUS-00001"), ["local-a", "source-b"])
        self.assertEqual(profile.get_priority("local-a"), 5)

    def test_user_choices_can_map_priority_only_ids(self):
        profile = self.manager.create_profile("Portable")
        profile.set_priority("source", 7)
        choices = []

        def choose(source, candidates):
            choices.append(source)
            return "local"

        self.assertEqual(map_unmatched_profile_mods(profile, ["local"], choose), 1)
        self.assertEqual(choices, ["source"])
        self.assertEqual(profile.priorities, {"local": 7})

    def test_user_choices_can_map_texture_provider_only_ids(self):
        profile = self.manager.create_profile("Portable")
        profile.texture_winners = {"shared.png": "source-provider"}
        choices = []

        def choose(source, candidates):
            choices.append((source, list(candidates)))
            return "local-provider"

        self.assertEqual(
            map_unmatched_profile_mods(profile, ["local-provider"], choose),
            1,
        )
        self.assertEqual(choices, [("source-provider", ["local-provider"])])
        self.assertEqual(profile.texture_winners, {"shared.png": "local-provider"})

    def test_remove_mod_clears_priority_even_when_not_enabled(self):
        profile = self.manager.create_profile("Portable")
        profile.set_priority("disabled-mod", 4)

        self.assertTrue(profile.remove_mod("disabled-mod"))
        self.assertEqual(profile.priorities, {})

    def test_id_mapping_rejects_colliding_targets_without_mutation(self):
        profile = self.manager.create_profile("Portable", enabled_mods=["source-a", "source-b"])
        with self.assertRaisesRegex(ValueError, "different installed mod"):
            profile.remap_mod_ids({"source-a": "local", "source-b": "local"})
        self.assertEqual(profile.enabled_mods, ["source-a", "source-b"])

    def test_id_mapping_rejects_target_already_enabled_in_profile(self):
        profile = self.manager.create_profile("Portable", enabled_mods=["source", "local"])
        with self.assertRaisesRegex(ValueError, "already in the profile"):
            profile.remap_mod_ids({"source": "local"})
        self.assertEqual(profile.enabled_mods, ["source", "local"])

    def test_user_choices_map_unique_ids_skip_or_preserve_unmatched_without_applying(self):
        profile = self.manager.create_profile(
            "Portable",
            enabled_mods=["source-a", "source-b", "source-c"],
        )
        profile.set_load_order("SLUS-00001", ["source-a", "source-b", "source-c"])
        choices = []

        def choose(source, candidates):
            choices.append((source, list(candidates)))
            if source == "source-a":
                return "local-a"
            if source == "source-b":
                return ""
            return None

        self.assertEqual(
            map_unmatched_profile_mods(profile, ["local-a", "local-b"], choose),
            1,
        )
        self.assertEqual(profile.enabled_mods, ["local-a", "source-b", "source-c"])
        self.assertEqual(profile.get_load_order("SLUS-00001"), ["local-a", "source-b", "source-c"])
        self.assertEqual(choices[0][1], ["local-a", "local-b"])
        self.assertEqual(choices[1][1], ["local-b"])
        self.assertEqual(choices[2][1], ["local-b"])
        self.assertEqual(len(choices), 3)


if __name__ == "__main__":
    unittest.main()
