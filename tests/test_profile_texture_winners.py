"""Profile-scoped per-texture decisions deploy independently for the same packs."""

import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from src.core.mod_manager import ModDatabase, ModManager
from src.core.mod_profile import ModProfileManager
from src.models.mod import AppConfig, ModInfo, ModType
from PyQt6.QtWidgets import QApplication, QMessageBox
from src.ui.widgets import ModProfilesDialog


class ProfileTextureWinnerTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def test_profile_switch_changes_deployed_provider_for_same_installed_packs(self):
        with tempfile.TemporaryDirectory(dir=".") as temporary:
            root = Path(temporary)
            data = root / "data"
            target = root / "pcsx2-textures"
            target.mkdir()
            source_a = root / "pack-a"
            source_b = root / "pack-b"
            source_a.mkdir()
            source_b.mkdir()
            (source_a / "shared.png").write_bytes(b"pack-a")
            (source_b / "shared.png").write_bytes(b"pack-b")

            with patch("src.core.config_manager.MODS_DB_FILE", data / "mods.json"), patch(
                "src.core.config_manager.get_data_dir", return_value=data,
            ), patch("src.core.config_manager.ensure_dirs"):
                db = ModDatabase()
                db.add(ModInfo(
                    "pack-a", "Pack A", ModType.TEXTURE_PACK, str(source_a),
                    enabled=True, priority=10,
                ))
                db.add(ModInfo(
                    "pack-b", "Pack B", ModType.TEXTURE_PACK, str(source_b),
                    enabled=True, priority=20,
                ))
                manager = ModManager(db)
                config = AppConfig(textures_path=str(target))
                manager.deploy(ModType.TEXTURE_PACK, str(target))
                self.assertEqual((target / "shared.png").read_bytes(), b"pack-b")

                profiles_path = root / "profiles.json"
                profiles = ModProfileManager(str(profiles_path))
                pack_a = profiles.create_profile(
                    "A", enabled_mods=["pack-a", "pack-b"],
                )
                pack_a.texture_winners = {"shared.png": "pack-a"}
                pack_b = profiles.create_profile(
                    "B", enabled_mods=["pack-a", "pack-b"],
                )
                pack_b.texture_winners = {"shared.png": "pack-b"}

                for name, expected in (("A", b"pack-a"), ("B", b"pack-b")):
                    profile = profiles.get_profile(name)
                    _count, warnings = manager.apply_texture_winner_snapshot(
                        profile.texture_winners, config,
                    )
                    self.assertEqual(warnings, [])
                    self.assertEqual((target / "shared.png").read_bytes(), expected)
                    profiles.set_active(name)
                    profiles.save()

                reopened = ModProfileManager(str(profiles_path))
                self.assertEqual(reopened.get_active_name(), "B")
                self.assertEqual(
                    reopened.get_profile("A").texture_winners,
                    {"shared.png": "pack-a"},
                )
                self.assertEqual(
                    reopened.get_profile("B").texture_winners,
                    {"shared.png": "pack-b"},
                )

    def test_texture_browser_decision_updates_active_profile_snapshot(self):
        with tempfile.TemporaryDirectory(dir=".") as temporary:
            root = Path(temporary)
            data = root / "data"
            target = root / "target"
            target.mkdir()
            source_a = root / "pack-a"
            source_b = root / "pack-b"
            source_a.mkdir()
            source_b.mkdir()
            (source_a / "shared.png").write_bytes(b"pack-a")
            (source_b / "shared.png").write_bytes(b"pack-b")
            profiles_path = data / "profiles.json"

            with patch("src.core.config_manager.MODS_DB_FILE", data / "mods.json"), patch(
                "src.core.config_manager.get_data_dir", return_value=data,
            ), patch("src.core.config_manager.ensure_dirs"), patch(
                "src.core.config_manager.PROFILES_FILE", profiles_path,
            ):
                db = ModDatabase()
                for mod_id, folder, priority in (
                    ("pack-a", source_a, 10), ("pack-b", source_b, 20),
                ):
                    db.add(ModInfo(
                        mod_id, mod_id, ModType.TEXTURE_PACK, str(folder),
                        enabled=True, priority=priority,
                    ))
                profiles = ModProfileManager(str(profiles_path))
                profile = profiles.create_profile("Active", enabled_mods=["pack-a", "pack-b"])
                profiles.set_active("Active")
                profiles.save()

                manager = ModManager(db)
                config = AppConfig(textures_path=str(target))
                manager.deploy(ModType.TEXTURE_PACK, str(target))
                manager.set_texture_winner("shared.png", "pack-a", config)

                restored = ModProfileManager(str(profiles_path)).get_profile("Active")
                self.assertEqual(restored.texture_winners, {"shared.png": "pack-a"})
                self.assertEqual((target / "shared.png").read_bytes(), b"pack-a")
                manager.reset_texture_winner("shared.png", config)
                restored = ModProfileManager(str(profiles_path)).get_profile("Active")
                self.assertEqual(restored.texture_winners, {})
                self.assertEqual((target / "shared.png").read_bytes(), b"pack-b")

    def test_profile_dialog_switches_individual_deployed_winner(self):
        with tempfile.TemporaryDirectory(dir=".") as temporary:
            root = Path(temporary)
            data = root / "data"
            target = root / "pcsx2-textures"
            target.mkdir()
            source_a = root / "pack-a"
            source_b = root / "pack-b"
            source_a.mkdir()
            source_b.mkdir()
            (source_a / "shared.png").write_bytes(b"pack-a")
            (source_b / "shared.png").write_bytes(b"pack-b")
            profiles_path = data / "profiles.json"

            with patch("src.core.config_manager.MODS_DB_FILE", data / "mods.json"), patch(
                "src.core.config_manager.get_data_dir", return_value=data,
            ), patch("src.core.config_manager.ensure_dirs"), patch(
                "src.core.config_manager.PROFILES_FILE", profiles_path,
            ):
                db = ModDatabase()
                db.add(ModInfo(
                    "pack-a", "Pack A", ModType.TEXTURE_PACK, str(source_a),
                    enabled=True, priority=10,
                ))
                db.add(ModInfo(
                    "pack-b", "Pack B", ModType.TEXTURE_PACK, str(source_b),
                    enabled=True, priority=20,
                ))
                manager = ModManager(db)
                config = AppConfig(textures_path=str(target))
                manager.deploy(ModType.TEXTURE_PACK, str(target))
                manager.set_texture_winner("shared.png", "pack-a", config)

                profiles = ModProfileManager(str(profiles_path))
                profile_a = profiles.create_profile("A", enabled_mods=["pack-a"])
                profile_a.priorities = {"pack-a": 15}
                profile_b = profiles.create_profile("B", enabled_mods=["pack-b"])
                profile_b.priorities = {"pack-a": 10}
                profile_b.texture_winners = {"shared.png": "pack-b"}
                profiles.set_active("A")
                profiles.save()

                dialog = ModProfilesDialog(db, config)
                dialog.resize(640, 480)
                self.app.processEvents()
                with patch(
                    "src.ui.widgets.QMessageBox.question",
                    return_value=QMessageBox.StandardButton.Yes,
                ):
                    dialog._profile_list.setCurrentRow(
                        next(
                            row for row in range(dialog._profile_list.count())
                            if dialog._profile_list.item(row).data(256) == "A"
                        )
                    )
                    dialog._on_apply()
                    self.assertEqual((target / "shared.png").read_bytes(), b"pack-a")

                    dialog._profile_list.setCurrentRow(
                        next(
                            row for row in range(dialog._profile_list.count())
                            if dialog._profile_list.item(row).data(256) == "B"
                        )
                    )
                    dialog._on_apply()
                    self.assertEqual((target / "shared.png").read_bytes(), b"pack-b")

                    dialog._profile_list.setCurrentRow(
                        next(
                            row for row in range(dialog._profile_list.count())
                            if dialog._profile_list.item(row).data(256) == "A"
                        )
                    )
                    reconcile = ModManager._reconcile_deployment
                    fail_once = [True]

                    def fail_target_texture_choice(
                        active_manager, mods, supplied_config=None, *, only_texture_paths=None,
                    ):
                        if (
                            fail_once[0]
                            and active_manager.get_texture_winner("shared.png") == "pack-a"
                        ):
                            fail_once[0] = False
                            raise OSError("injected texture reconciliation failure")
                        return reconcile(
                            active_manager, mods, supplied_config,
                            only_texture_paths=only_texture_paths,
                        )

                    with patch.object(
                        ModManager, "_reconcile_deployment",
                        new=fail_target_texture_choice,
                    ), patch("src.ui.widgets.QMessageBox.critical"):
                        dialog._on_apply()
                    self.assertFalse(db.get("pack-a").enabled)
                    self.assertTrue(db.get("pack-b").enabled)
                    self.assertEqual(db.get("pack-a").priority, 10)
                    self.assertEqual(manager.get_texture_winner("shared.png"), "pack-b")
                    self.assertEqual((target / "shared.png").read_bytes(), b"pack-b")
                    self.assertEqual(
                        ModProfileManager(str(profiles_path)).get_active_name(),
                        "B",
                    )

                    dialog._profile_list.setCurrentRow(
                        next(
                            row for row in range(dialog._profile_list.count())
                            if dialog._profile_list.item(row).data(256) == "A"
                        )
                    )
                    with patch(
                        "src.ui.widgets.QMessageBox.question",
                        return_value=QMessageBox.StandardButton.Yes,
                    ), patch(
                        "src.core.mod_profile.ModProfileManager.save",
                        side_effect=OSError("profile save failed"),
                    ), patch("src.ui.widgets.QMessageBox.critical"):
                        dialog._on_apply()
                    self.assertEqual((target / "shared.png").read_bytes(), b"pack-b")
                    self.assertEqual(manager.get_texture_winner("shared.png"), "pack-b")
                    self.assertEqual(
                        ModProfileManager(str(profiles_path)).get_active_name(),
                        "B",
                    )
                    self.assertFalse(db.get("pack-a").enabled)
                    self.assertTrue(db.get("pack-b").enabled)
                    self.assertEqual(db.get("pack-a").priority, 10)
                dialog.close()
                self.app.processEvents()

    def test_profile_dialog_switches_dynamic_collection_winners_without_freezing_paths(self):
        with tempfile.TemporaryDirectory(dir=".") as temporary:
            root = Path(temporary)
            data = root / "data"
            target = root / "pcsx2-textures"
            target.mkdir()
            serial = "SLUS-12345"
            identifier = "12345678-1234567890abcdef-12345678"
            relative = f"{serial}/replacements/{identifier}.png"
            sources = {}
            for provider in ("pack-a", "pack-b"):
                sources[provider] = root / provider
                texture = sources[provider] / relative
                texture.parent.mkdir(parents=True)
                texture.write_bytes(provider.encode())
            manifest_file = root / "metadata.json"
            manifest_file.write_text(json.dumps({
                "manifest_version": 1,
                "source_catalog_id": "offline-catalog",
                "textures": [{
                    "id": "texture", "game_serial": serial,
                    "pcsx2_identifier": identifier,
                    "pcsx2_identifier_explicit": True,
                    "file_name": f"{identifier}.png",
                }],
                "entities": [{"id": "hero", "name": "Hero"}],
                "texture_entity_associations": [{
                    "id": "association", "texture_id": "texture",
                    "entity_id": "hero",
                }],
            }), encoding="utf-8")
            profiles_path = data / "profiles.json"
            with patch("src.core.config_manager.MODS_DB_FILE", data / "mods.json"), patch(
                "src.core.config_manager.get_data_dir", return_value=data,
            ), patch("src.core.config_manager.ensure_dirs"), patch(
                "src.core.config_manager.PROFILES_FILE", profiles_path,
            ):
                db = ModDatabase()
                for provider in ("pack-a", "pack-b"):
                    db.add(ModInfo(
                        provider, provider, ModType.TEXTURE_PACK, str(sources[provider]),
                        enabled=True, game_id=serial,
                    ))
                config = AppConfig(textures_path=str(target))
                manager = ModManager(db)
                manager.deploy(ModType.TEXTURE_PACK, str(target))
                from src.core.texture_metadata_provider import OfflineTextureMetadataLibrary
                metadata = OfflineTextureMetadataLibrary()
                metadata.import_manifest(manifest_file)
                profiles = ModProfileManager(str(profiles_path))
                for name, provider in (("A", "pack-a"), ("B", "pack-b")):
                    profile = profiles.create_profile(
                        name, enabled_mods=["pack-a", "pack-b"],
                    )
                    profile.texture_rules = [{
                        "id": f"rule-{name}", "kind": "entity",
                        "manifest_id": "offline-catalog", "game_serial": serial,
                        "release_crc": "", "collection_id": "hero",
                        "provider_id": provider, "enabled": True,
                    }]
                profiles.set_active("A")
                profiles.save()
                dialog = ModProfilesDialog(db, config)
                self.addCleanup(dialog.close)

                def select_and_apply(name):
                    row = next(
                        row for row in range(dialog._profile_list.count())
                        if dialog._profile_list.item(row).data(256) == name
                    )
                    dialog._profile_list.setCurrentRow(row)
                    with patch("src.ui.widgets.QMessageBox.warning") as warning, patch(
                        "src.ui.widgets.QMessageBox.question",
                        return_value=QMessageBox.StandardButton.Yes,
                    ):
                        dialog._on_apply()
                    self.assertFalse(warning.called, warning.call_args)

                with patch.object(dialog, "_persist_profiles", return_value=False), patch(
                    "src.ui.widgets.QMessageBox.critical",
                ):
                    select_and_apply("A")
                after_rollback = ModProfileManager(str(profiles_path))
                self.assertEqual(after_rollback.get_active_name(), "A")
                self.assertEqual(
                    after_rollback.get_profile("A").texture_rule_snapshot, {},
                )
                self.assertEqual(manager.get_texture_winners(), {})

                select_and_apply("A")
                self.assertEqual((target / relative).read_bytes(), b"pack-a")
                select_and_apply("B")
                self.assertEqual((target / relative).read_bytes(), b"pack-b")
                select_and_apply("A")
                self.assertEqual((target / relative).read_bytes(), b"pack-a")

                reopened = ModProfileManager(str(profiles_path))
                self.assertEqual(reopened.get_active_name(), "A")
                self.assertEqual(reopened.get_profile("A").texture_winners, {})
                self.assertEqual(
                    reopened.get_profile("A").texture_rule_snapshot[relative]["provider_id"],
                    "pack-a",
                )
                self.assertEqual(
                    reopened.get_profile("B").texture_rule_snapshot[relative]["provider_id"],
                    "pack-b",
                )

    def test_unavailable_profile_provider_is_preserved_and_falls_back_to_priority(self):
        with tempfile.TemporaryDirectory(dir=".") as temporary:
            root = Path(temporary)
            data = root / "data"
            target = root / "target"
            target.mkdir()
            source = root / "installed"
            source.mkdir()
            (source / "shared.png").write_bytes(b"available")

            with patch("src.core.config_manager.MODS_DB_FILE", data / "mods.json"), patch(
                "src.core.config_manager.get_data_dir", return_value=data,
            ), patch("src.core.config_manager.ensure_dirs"):
                db = ModDatabase()
                db.add(ModInfo(
                    "installed", "Installed", ModType.TEXTURE_PACK, str(source),
                    enabled=True, priority=1,
                ))
                manager = ModManager(db)
                manager.deploy(ModType.TEXTURE_PACK, str(target))
                count, warnings = manager.apply_texture_winner_snapshot(
                    {"shared.png": "provider-not-installed"},
                    AppConfig(textures_path=str(target)),
                )
                self.assertEqual((target / "shared.png").read_bytes(), b"available")
                self.assertEqual(manager.get_texture_winner("shared.png"), "provider-not-installed")
                self.assertEqual(warnings, [])

    def test_failed_texture_reconciliation_restores_previous_preferences(self):
        with tempfile.TemporaryDirectory(dir=".") as temporary:
            root = Path(temporary)
            data = root / "data"
            target = root / "target"
            target.mkdir()
            source_a = root / "pack-a"
            source_b = root / "pack-b"
            source_a.mkdir()
            source_b.mkdir()
            (source_a / "shared.png").write_bytes(b"pack-a")
            (source_b / "shared.png").write_bytes(b"pack-b")

            with patch("src.core.config_manager.MODS_DB_FILE", data / "mods.json"), patch(
                "src.core.config_manager.get_data_dir", return_value=data,
            ), patch("src.core.config_manager.ensure_dirs"):
                db = ModDatabase()
                for mod_id, folder, priority in (
                    ("pack-a", source_a, 10), ("pack-b", source_b, 20),
                ):
                    db.add(ModInfo(
                        mod_id, mod_id, ModType.TEXTURE_PACK, str(folder),
                        enabled=True, priority=priority,
                    ))
                manager = ModManager(db)
                config = AppConfig(textures_path=str(target))
                manager.deploy(ModType.TEXTURE_PACK, str(target))
                manager.set_texture_winner("shared.png", "pack-a", config)

                reconcile = manager._reconcile_deployment
                calls = []

                def fail_after_partial_write(mods, supplied_config, **kwargs):
                    calls.append(True)
                    if len(calls) == 1:
                        (target / "shared.png").write_bytes(b"partial")
                        raise OSError("deployment failed")
                    return reconcile(mods, supplied_config, **kwargs)

                with patch.object(
                    manager, "_reconcile_deployment", side_effect=fail_after_partial_write,
                ):
                    with self.assertRaisesRegex(RuntimeError, "previous preference snapshot"):
                        manager.apply_texture_winner_snapshot(
                            {"shared.png": "pack-b"}, config,
                        )
                self.assertEqual(manager.get_texture_winner("shared.png"), "pack-a")
                self.assertEqual((target / "shared.png").read_bytes(), b"partial")


if __name__ == "__main__":
    unittest.main()
