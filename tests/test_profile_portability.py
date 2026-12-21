"""Tests for safe single-profile JSON portability."""

import json
import tempfile
import unittest
from pathlib import Path

from src.core.mod_profile import ModProfileManager


class ProfilePortabilityTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.manager = ModProfileManager(str(self.root / "profiles.json"))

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


if __name__ == "__main__":
    unittest.main()
