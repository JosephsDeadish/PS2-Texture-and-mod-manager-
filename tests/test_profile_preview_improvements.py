"""Focused tests for safer profile data and actionable apply previews."""

import unittest
import tempfile
from types import SimpleNamespace
from unittest.mock import MagicMock, patch
from pathlib import Path

from PyQt6.QtWidgets import QApplication
from src.core import config_manager
from src.core.mod_profile import ModProfile
from src.ui.widgets import ModProfilesDialog


class TestProfileEnabledMods(unittest.TestCase):
    def test_duplicate_enabled_ids_are_normalized_and_removed_completely(self):
        profile = ModProfile.from_dict(
            "HD",
            {"enabled_mods": ["pack-a", "pack-a", "pack-b"]},
        )
        self.assertEqual(profile.enabled_mods, ["pack-a", "pack-b"])

        profile.enabled_mods.extend(["pack-a", "pack-a"])
        self.assertTrue(profile.remove_mod("pack-a"))
        self.assertFalse(profile.is_mod_enabled("pack-a"))
        self.assertEqual(profile.enabled_mods, ["pack-b"])


class TestProfileApplyPreview(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def test_profile_dialog_constructs_with_the_real_qt_layout(self):
        with tempfile.TemporaryDirectory() as temp:
            with patch.object(config_manager, "PROFILES_FILE", Path(temp) / "profiles.json"):
                dialog = ModProfilesDialog(SimpleNamespace(all=lambda: []))
                try:
                    self.assertEqual(dialog.windowTitle(), "Mod Profiles")
                finally:
                    dialog.close()

    def test_profile_dialog_size_is_clamped_to_available_geometry(self):
        dialog = ModProfilesDialog.__new__(ModProfilesDialog)
        screen = MagicMock()
        screen.availableGeometry.return_value.width.return_value = 480
        screen.availableGeometry.return_value.height.return_value = 360
        dialog.screen = MagicMock(return_value=screen)
        dialog.width = MagicMock(return_value=580)
        dialog.height = MagicMock(return_value=520)
        dialog.setMinimumSize = MagicMock()
        dialog.resize = MagicMock()

        ModProfilesDialog._fit_to_available_screen(dialog)

        dialog.setMinimumSize.assert_called_once_with(420, 300)
        dialog.resize.assert_called_once_with(480, 360)

    def test_details_name_mods_that_will_change(self):
        dialog = ModProfilesDialog.__new__(ModProfilesDialog)
        dialog._selected_profile = MagicMock(return_value="HD")
        dialog._pm = MagicMock()
        dialog._pm.get_profile.return_value = SimpleNamespace(
            name="HD", description="", enabled_mods=["new"],
        )
        dialog._profile_preview = MagicMock(return_value=(
            {
                "new": SimpleNamespace(id="new", name="New Pack"),
                "old": SimpleNamespace(id="old", name="Old Pack"),
            },
            {"new"},
            set(),
            [SimpleNamespace(id="new", name="New Pack")],
            [SimpleNamespace(id="old", name="Old Pack")],
        ))
        dialog._apply_btn = MagicMock()
        dialog._export_btn = MagicMock()
        dialog._rename_btn = MagicMock()
        dialog._dup_btn = MagicMock()
        dialog._del_btn = MagicMock()
        dialog._detail_text = MagicMock()
        dialog._config = object()

        ModProfilesDialog._on_selection_changed(dialog, 0)

        preview = dialog._detail_text.setPlainText.call_args.args[0]
        self.assertIn("Will enable 1: New Pack [new].", preview)
        self.assertIn("Will disable 1: Old Pack [old].", preview)

    def test_confirmation_lists_named_changes_and_escapes_markup(self):
        dialog = ModProfilesDialog.__new__(ModProfilesDialog)
        dialog._selected_profile = MagicMock(return_value="HD")
        dialog._pm = MagicMock()
        dialog._pm.get_profile.return_value = SimpleNamespace(enabled_mods=["new"])
        dialog._profile_preview = MagicMock(return_value=(
            {"new": object()},
            {"new"},
            set(),
            [SimpleNamespace(id="new", name="New <Pack>")],
            [SimpleNamespace(id="old", name="Old Pack")],
        ))
        dialog._config = object()

        message_box = ModProfilesDialog._on_apply.__globals__["QMessageBox"]
        with patch.object(message_box, "question", return_value=0) as question:
            dialog._on_apply()

        message = question.call_args.args[2]
        self.assertIn("New &lt;Pack&gt; [new]", message)
        self.assertIn("Old Pack [old]", message)
        self.assertIn("Enable 1:", message)
        self.assertIn("Disable 1:", message)

    def test_change_list_is_bounded_and_reports_remaining_count(self):
        mods = [SimpleNamespace(id=f"id-{i}", name=f"Mod {i}") for i in range(7)]
        summary = ModProfilesDialog._profile_mod_names(mods)
        self.assertEqual(
            summary,
            "Mod 0 [id-0], Mod 1 [id-1], Mod 2 [id-2], Mod 3 [id-3], "
            "Mod 4 [id-4], and 2 more",
        )
        self.assertEqual(ModProfilesDialog._profile_mod_names([]), "none")


if __name__ == "__main__":
    unittest.main()
