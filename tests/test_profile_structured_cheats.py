"""Profile dialog integration with individual managed cheat IDs."""

import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from PyQt6.QtCore import Qt
from PyQt6.QtWidgets import QApplication, QMessageBox

from src.core.deployment_transaction import DeploymentTransaction
from src.core.mod_manager import ModDatabase, ModManager
from src.core.mod_profile import ModProfileManager
from src.models.mod import AppConfig, ModInfo, ModType
from src.ui.cheats_panel import CheatsPanel
from src.ui.widgets import ModProfilesDialog


class ProfileStructuredCheatTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory(dir=".")
        self.addCleanup(self.temporary.cleanup)
        root = Path(self.temporary.name).resolve()
        data = root / "data"
        self.profile_path = data / "profiles.json"
        for attribute, value in (
            ("MODS_DB_FILE", data / "mods.json"),
            ("PROFILES_FILE", self.profile_path),
        ):
            context = patch(f"src.core.config_manager.{attribute}", value)
            context.start()
            self.addCleanup(context.stop)
        for context in (
            patch("src.core.config_manager.get_data_dir", return_value=data),
            patch("src.core.config_manager.ensure_dirs"),
            patch("src.ui.widgets.QMessageBox.question", return_value=QMessageBox.StandardButton.Yes),
            patch("src.ui.widgets.QMessageBox.critical"),
            patch("src.ui.widgets.QMessageBox.warning"),
        ):
            context.start()
            self.addCleanup(context.stop)

        self.db = ModDatabase()
        self.manager = ModManager(self.db)
        self.cheat_target = root / "cheats"
        texture_target = root / "textures"
        self.config = AppConfig(cheats_path=str(self.cheat_target), textures_path=str(texture_target))
        for mod_id, address, enabled in (
            ("health-id", "00123456", True),
            ("money-id", "00123460", False),
        ):
            source = root / mod_id
            source.mkdir()
            (source / "F0A235B4.pnach").write_text(
                f"patch=1,EE,{address},word,00000001\n", encoding="utf-8",
            )
            self.db.add(ModInfo(
                mod_id, mod_id, ModType.CHEAT, str(source), enabled=enabled,
                tags=["ps2mm-structured-cheat-v1"], priority=10,
                game_id="SLUS-20062", files=["F0A235B4.pnach"],
            ))
        for mod_id, contents in (("pack-a", b"a"), ("pack-b", b"b")):
            source = root / mod_id
            source.mkdir()
            (source / "shared.png").write_bytes(contents)
            self.db.add(ModInfo(mod_id, mod_id, ModType.TEXTURE_PACK, str(source), enabled=True))
        self.manager.set_enabled_many({mod.id: mod.enabled for mod in self.db.all()}, self.config)
        self.manager.set_texture_winner("shared.png", "pack-a", self.config)

        profiles = ModProfileManager(str(self.profile_path))
        profile_a = profiles.create_profile("Health", enabled_mods=["health-id", "pack-a", "pack-b"])
        profile_a.priorities = {"health-id": 10}
        profile_a.texture_winners = {"shared.png": "pack-a"}
        profile_b = profiles.create_profile("Money", enabled_mods=["money-id", "pack-a", "pack-b"])
        profile_b.priorities = {"health-id": 20}
        profile_b.texture_winners = {"shared.png": "pack-b"}
        profiles.set_active("Health")
        profiles.save()
        self.texture_file = texture_target / "shared.png"
        self.cheat_file = self.cheat_target / "F0A235B4.pnach"
        self.dialog = ModProfilesDialog(self.db, self.config)
        self.addCleanup(self.dialog.close)

    def apply(self, name):
        for row in range(self.dialog._profile_list.count()):
            if self.dialog._profile_list.item(row).data(Qt.ItemDataRole.UserRole) == name:
                self.dialog._profile_list.setCurrentRow(row)
                self.dialog._apply_btn.click()
                self.app.processEvents()
                return
        self.fail(f"Profile not found: {name}")

    def assert_health_state(self):
        self.assertTrue(self.db.get("health-id").enabled)
        self.assertFalse(self.db.get("money-id").enabled)
        self.assertEqual(self.db.get("health-id").priority, 10)
        self.assertEqual(self.db.get_texture_winners(), {"shared.png": "pack-a"})
        self.assertEqual(self.texture_file.read_bytes(), b"a")
        self.assertIn("00123456", self.cheat_file.read_text())
        self.assertNotIn("00123460", self.cheat_file.read_text())
        self.assertEqual(self.dialog._pm.get_active_name(), "Health")
        self.assertEqual(ModProfileManager(str(self.profile_path)).get_active_name(), "Health")

    def test_switch_and_restart_preserve_individual_ids_and_other_preferences(self):
        self.apply("Money")
        self.assertFalse(self.db.get("health-id").enabled)
        self.assertTrue(self.db.get("money-id").enabled)
        self.assertEqual(self.db.get("health-id").priority, 20)
        self.assertEqual(self.db.get_texture_winners(), {"shared.png": "pack-b"})
        self.assertEqual(self.texture_file.read_bytes(), b"b")
        self.assertNotIn("00123456", self.cheat_file.read_text())
        self.assertIn("00123460", self.cheat_file.read_text())

        reopened_db = ModDatabase()
        reopened_dialog = ModProfilesDialog(reopened_db, self.config)
        try:
            self.assertEqual(reopened_dialog._pm.get_active_name(), "Money")
            self.assertTrue(reopened_db.get("money-id").enabled)
            self.assertFalse(reopened_db.get("health-id").enabled)
            self.assertEqual(reopened_db.get("health-id").priority, 20)
            self.assertEqual(reopened_db.get_texture_winners(), {"shared.png": "pack-b"})
            self.assertEqual(reopened_dialog._pm.get_profile("Health").enabled_mods,
                             ["health-id", "pack-a", "pack-b"])
        finally:
            reopened_dialog.close()
        self.apply("Health")
        self.assert_health_state()

    def test_workspace_activation_profile_restart_external_edit_and_bad_import_acceptance(self):
        save_config = patch("src.ui.cheats_panel.save_config")
        save_config.start()
        self.addCleanup(save_config.stop)
        with patch("src.ui.cheats_panel.QTimer.singleShot"):
            panel = CheatsPanel(self.db, self.config)
        self.addCleanup(panel.close)
        panel.set_game(SimpleNamespace(
            serial="SLUS-20062", title="Acceptance fixture",
            crcs=["F0A235B4"],
        ))
        panel._revision_combo.setCurrentIndex(
            panel._revision_combo.findData("F0A235B4")
        )
        self.assertEqual(panel._revision_combo.currentData(), "F0A235B4")

        def set_checkbox(mod_id, checked):
            row = next(
                row for row in range(panel._table.rowCount())
                if panel._table.item(row, 0).data(Qt.ItemDataRole.UserRole) == mod_id
            )
            panel._table.item(row, 0).setCheckState(
                Qt.CheckState.Checked if checked else Qt.CheckState.Unchecked
            )

        set_checkbox("health-id", False)
        self.assertFalse(
            self.cheat_file.exists()
            and "00123456" in self.cheat_file.read_text(encoding="utf-8")
        )
        set_checkbox("health-id", True)
        self.assertIn("00123456", self.cheat_file.read_text())
        self.assertNotIn("00123460", self.cheat_file.read_text())

        self.apply("Money")
        self.assertNotIn("00123456", self.cheat_file.read_text())
        self.assertIn("00123460", self.cheat_file.read_text())
        self.assertEqual(self.dialog._pm.get_active_name(), "Money")

        reopened_db = ModDatabase()
        reopened_dialog = ModProfilesDialog(reopened_db, self.config)
        try:
            self.assertEqual(reopened_dialog._pm.get_active_name(), "Money")
            self.assertFalse(reopened_db.get("health-id").enabled)
            self.assertTrue(reopened_db.get("money-id").enabled)
            self.assertIn("00123460", self.cheat_file.read_text())
        finally:
            reopened_dialog.close()

        external = (
            "// user-owned content\ncustomdirective=keep\n"
            "patch=1,EE,00ABCDEF,word,00000001\n"
        )
        self.cheat_file.write_text(external, encoding="utf-8")
        self.apply("Health")
        self.assertEqual(self.cheat_file.read_text(encoding="utf-8"), external)
        self.assertFalse(self.db.get("health-id").enabled)
        self.assertTrue(self.db.get("money-id").enabled)
        self.assertEqual(self.dialog._pm.get_active_name(), "Money")

    def test_refused_deployment_rolls_back_without_overwriting_external_file(self):
        self.cheat_file.write_text("external edit\n", encoding="utf-8")
        self.apply("Money")
        self.assertEqual(self.cheat_file.read_text(), "external edit\n")
        self.assertTrue(self.db.get("health-id").enabled)
        self.assertFalse(self.db.get("money-id").enabled)
        self.assertEqual(self.db.get("health-id").priority, 10)
        self.assertEqual(self.texture_file.read_bytes(), b"a")
        self.assertEqual(self.dialog._pm.get_active_name(), "Health")
        self.assertEqual(ModProfileManager(str(self.profile_path)).get_active_name(), "Health")

    def test_missing_destination_refuses_to_change_cheat_states(self):
        self.dialog._config = None
        self.apply("Money")
        self.assert_health_state()

    def test_texture_snapshot_warning_rolls_back_partial_profile_deployment(self):
        profile = self.dialog._pm.get_profile("Money")
        profile.texture_winners["missing.png"] = "pack-b"
        self.dialog._pm.save()
        self.apply("Money")
        self.assert_health_state()
        reopened = ModProfileManager(str(self.profile_path))
        self.assertEqual(
            reopened.get_profile("Money").texture_winners,
            {"shared.png": "pack-b", "missing.png": "pack-b"},
        )

    def test_missing_id_is_not_guessed_from_a_similar_cheat(self):
        profile = self.dialog._pm.get_profile("Money")
        profile.enabled_mods = ["missing-money-id", "pack-a", "pack-b"]
        profile.priorities["missing-money-id"] = 30
        self.dialog._pm.save()
        self.apply("Money")
        self.assertFalse(self.db.get("health-id").enabled)
        self.assertFalse(self.db.get("money-id").enabled)
        self.assertNotIn("00123460", self.cheat_file.read_text() if self.cheat_file.exists() else "")
        reopened = ModProfileManager(str(self.profile_path))
        self.assertIn("missing-money-id", reopened.get_profile("Money").enabled_mods)
        self.assertEqual(reopened.get_profile("Money").priorities["missing-money-id"], 30)

    def test_save_current_profile_uses_stable_ids_and_keeps_preferences(self):
        with patch("PyQt6.QtWidgets.QInputDialog.getText", side_effect=[
            ("Snapshot", True), ("description", True),
        ]):
            self.dialog._save_btn.click()
        saved = ModProfileManager(str(self.profile_path)).get_profile("Snapshot")
        self.assertEqual(set(saved.enabled_mods), {"health-id", "pack-a", "pack-b"})
        self.assertEqual(saved.priorities["health-id"], 10)
        self.assertEqual(saved.texture_winners, {"shared.png": "pack-a"})

    def test_failure_after_profile_save_rolls_back_memory_disk_and_deployment(self):
        with patch.object(DeploymentTransaction, "finish", side_effect=OSError("finish failed")):
            self.apply("Money")
        self.assert_health_state()
        reopened = ModDatabase()
        self.assertTrue(reopened.get("health-id").enabled)
        self.assertFalse(reopened.get("money-id").enabled)
        self.assertEqual(reopened.get_texture_winners(), {"shared.png": "pack-a"})


if __name__ == "__main__":
    unittest.main()
