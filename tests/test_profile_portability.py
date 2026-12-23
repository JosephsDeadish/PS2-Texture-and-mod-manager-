"""Tests for safe single-profile JSON portability."""

import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from src.core.mod_profile import ModProfileManager, map_unmatched_profile_mods


class ProfilePortabilityTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.manager = ModProfileManager(str(self.root / "profiles.json"))

    def test_save_flushes_and_syncs_staged_file_before_replace(self):
        self.manager.create_profile("HD")
        destination = self.root / "profiles.json"
        events = []
        real_fsync, real_replace = os.fsync, os.replace

        def sync(fd):
            staged = list(self.root.glob(".profiles_tmp_*"))
            self.assertEqual(len(staged), 1)
            self.assertIn("HD", json.loads(staged[0].read_text(encoding="utf-8"))["profiles"])
            events.append("fsync")
            real_fsync(fd)

        def replace(source, target):
            self.assertEqual(events, ["fsync"])
            events.append("replace")
            real_replace(source, target)

        with mock.patch("src.core.mod_profile.os.fsync", side_effect=sync), \
             mock.patch("src.core.mod_profile.os.replace", side_effect=replace):
            self.manager.save()

        self.assertEqual(events, ["fsync", "replace"])
        self.assertIn("HD", json.loads(destination.read_text(encoding="utf-8"))["profiles"])
        self.assertEqual(list(self.root.glob(".profiles_tmp_*")), [])

    def test_save_failures_preserve_original_and_remove_staged_file(self):
        destination = self.root / "profiles.json"
        original = b'{"profiles": {"Original": {}}}'
        destination.write_bytes(original)
        self.manager.create_profile("HD")

        for operation in ("json.dumps", "os.fsync", "os.replace"):
            for error in (OSError("save failed"), KeyboardInterrupt()):
                with self.subTest(operation=operation, error=type(error).__name__):
                    with mock.patch(f"src.core.mod_profile.{operation}", side_effect=error):
                        with self.assertRaises(type(error)):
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
        self.manager.set_active(profile.name)
        export = self.root / "portable.ps2profile.json"
        self.manager.export_profile(profile.name, str(export))

        imported_manager = ModProfileManager(str(self.root / "other.json"))
        imported = imported_manager.import_profile(str(export))
        self.assertEqual(imported.name, profile.name)
        self.assertEqual(imported.description, "Portable setup")
        self.assertEqual(imported.enabled_mods, ["mod-a", "mod-b"])
        self.assertEqual(imported.get_load_order("SLUS-00001"), ["mod-a", "mod-b"])
        self.assertIsNone(imported_manager.get_active())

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
        self.assertEqual(profile.remap_mod_ids({"source-a": "local-a"}), 1)
        self.assertEqual(profile.enabled_mods, ["local-a", "missing", "source-b"])
        self.assertEqual(profile.get_load_order("SLUS-00001"), ["local-a", "source-b"])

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
