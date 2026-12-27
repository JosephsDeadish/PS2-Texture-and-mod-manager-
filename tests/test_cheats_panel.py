import os
import json
import shutil
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch
from zipfile import ZIP_DEFLATED, ZipFile

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PyQt6.QtCore import Qt
from PyQt6.QtWidgets import QApplication, QMessageBox

from src.core.installed_scanner import UnmanagedItem
from src.models.mod import AppConfig, ModInfo, ModType
from src.ui.cheats_panel import CheatsPanel, PnachCheatEditor


class _EmptyDB:
    def all(self):
        return []

    def by_type(self, _mod_type):
        return []


class _MemoryDB(_EmptyDB):
    def __init__(self):
        self.mods = {}

    def all(self):
        return list(self.mods.values())

    def by_type(self, mod_type):
        return [mod for mod in self.mods.values() if mod.mod_type == mod_type]

    def get(self, mod_id):
        return self.mods.get(mod_id)

    def update(self, mod):
        self.mods[mod.id] = mod

    def add(self, mod):
        self.mods[mod.id] = mod

    def save(self):
        pass


class TestCheatsPanel(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self):
        save_config = patch("src.ui.cheats_panel.save_config")
        save_config.start()
        self.addCleanup(save_config.stop)

    def test_external_pnach_is_inspectable_and_layout_compacts(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            path = Path(temp_dir) / "SLUS-20062_F0A235B4.pnach"
            path.write_text(
                "// preserved note\n"
                "customdirective=visible\n"
                "patch=1,EE,00123456,word,00000001\n",
                encoding="utf-8",
            )
            item = UnmanagedItem(
                item_type=ModType.PNACH,
                name=path.name,
                path=path,
                serial="SLUS-20062",
                crc="F0A235B4",
                diagnostic="1 unrecognized line preserved for review.",
            )
            with patch("src.ui.cheats_panel.QTimer.singleShot"):
                panel = CheatsPanel(_EmptyDB(), AppConfig())
            panel.set_game(SimpleNamespace(
                serial="SLUS-20062",
                title="Test Game",
                display_name="Test Game",
                crcs=["F0A235B4"],
            ))
            panel.show()
            panel._on_scan_results([item], "")
            self.assertEqual(panel._table.rowCount(), 1)
            self.assertEqual(panel._table.item(0, 3).text(), "Compatible CRC")
            panel._table.selectRow(0)
            self.app.processEvents()
            details = panel._details.toPlainText()
            self.assertIn("External file · not manager-controlled", details)
            self.assertIn("customdirective=visible", details)
            self.assertIn(item.diagnostic, details)
            panel._on_scan_results([item], "")
            self.assertTrue(panel._table.selectionModel().selectedRows())

            panel.setMinimumSize(0, 0)
            panel.resize(700, 540)
            self.app.processEvents()
            self.assertLess(panel.width(), 1000, panel.size())
            self.assertTrue(panel._table.isColumnHidden(2), panel.size())
            self.assertTrue(panel._table.isColumnHidden(5), panel.size())
            scroll = panel._controls_scroll.horizontalScrollBar()
            self.assertGreater(scroll.maximum(), 0)
            scroll.setValue(scroll.maximum())
            self.assertTrue(panel._profiles_button.isVisible())
            panel.resize(1800, 540)
            self.app.processEvents()
            self.assertFalse(panel._table.isColumnHidden(2))
            self.assertFalse(panel._table.isColumnHidden(5))
            panel.close()
            self.app.processEvents()

    def test_scanned_serials_populate_game_selector_without_cross_game_crc_matches(self):
        from src.core.installed_scanner import scan_pnach

        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            for name in (
                "SLUS-20062_F0A235B4.pnach",
                "SLUS-99999_F0A235B4.pnach",
                "F0A235B4.pnach",
                "unidentified.pnach",
            ):
                (root / name).write_text(
                    "patch=1,EE,00123456,word,00000001\n", encoding="utf-8"
                )
            with patch("src.ui.cheats_panel.QTimer.singleShot"):
                panel = CheatsPanel(_EmptyDB(), AppConfig())
            try:
                panel._on_scan_results(scan_pnach(str(root)), "")
                self.assertGreater(panel._game_combo.findData("SLUS-20062"), 0)
                self.assertGreater(panel._game_combo.findData("SLUS-99999"), 0)
                self.assertEqual(panel._table.rowCount(), 4)
                panel.set_game(SimpleNamespace(
                    serial="SLUS-20062", title="Example",
                    display_name="Example", crcs=["F0A235B4"],
                ))
                names = {
                    panel._table.item(row, 1).text()
                    for row in range(panel._table.rowCount())
                }
                self.assertEqual(names, {
                    "SLUS-20062_F0A235B4.pnach", "F0A235B4.pnach",
                })
                self.assertIn("2 external", panel._count_label.text())
            finally:
                panel.close()
                panel.deleteLater()
                self.app.processEvents()

    def test_structured_cheats_create_edit_activate_and_retain_raw_directives(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            storage = root / "storage"
            storage.mkdir()
            live = root / "live"
            live.mkdir()
            config = AppConfig(mods_storage_path=str(storage), cheats_path=str(live))
            database = _MemoryDB()
            with patch("src.ui.cheats_panel.QTimer.singleShot"):
                panel = CheatsPanel(database, config)
            try:
                def install(source_path, mod_type, dest_base, **metadata):
                    mod_id = f"cheat-{len(database.mods) + 1}"
                    destination = Path(dest_base) / mod_id
                    shutil.copytree(source_path, destination)
                    mod = ModInfo(
                        id=mod_id, name=metadata["name"], mod_type=mod_type,
                        path=str(destination), enabled=True, game_id=metadata["game_id"],
                        description=metadata["description"],
                        files=[path.name for path in destination.glob("*.pnach")],
                    )
                    database.add(mod)
                    return mod

                panel.manager.install_from_folder = Mock(side_effect=install)

                def set_enabled(states, _config):
                    for mod_id, enabled in states.items():
                        database.get(mod_id).enabled = enabled
                    return len(states), []

                panel.manager.set_enabled_many = Mock(side_effect=set_enabled)
                panel.manager.deploy_mod = Mock(return_value=(1, []))
                values = {
                    "name": "Infinite Health",
                    "category": "Gameplay",
                    "description": "Health and armor.",
                    "game_id": "SLUS-20062",
                    "crc": "F0A235B4",
                    "raw_text": (
                        "// keep author note\ncustomdirective=keep\n"
                        "patch=1,EE,00123456,word,00000001\n"
                        "patch=1,EE,00123460,word,00000002\n"
                    ),
                }
                panel._create_managed_cheat(values)
                self.assertEqual(len(database.mods), 1)
                cheat = next(iter(database.mods.values()))
                self.assertFalse(cheat.enabled)
                self.assertEqual(cheat.category, "Gameplay")
                self.assertEqual(cheat.tags, ["ps2mm-structured-cheat-v1"])
                source = next(Path(cheat.path).glob("*.pnach"))
                source_text = source.read_text(encoding="utf-8")
                self.assertIn("customdirective=keep", source_text)
                self.assertEqual(source_text.count("patch=1,"), 2)

                panel.refresh()
                self.assertEqual(panel._table.rowCount(), 1)
                panel._table.item(0, 0).setCheckState(Qt.CheckState.Checked)
                self.assertEqual(
                    panel.manager.set_enabled_many.call_args.args[0],
                    {cheat.id: True},
                )
                updated = dict(
                    values, name="Infinite Health Plus",
                    description="Updated description.",
                )
                panel._save_managed_cheat(cheat, source, updated)
                self.assertEqual(cheat.name, "Infinite Health Plus")
                self.assertEqual(cheat.description, "Updated description.")
                self.assertIn("customdirective=keep", source.read_text(encoding="utf-8"))
                panel.manager.deploy_mod.assert_called_once_with(cheat.id, config)

                previous_content = source.read_bytes()
                previous_name = cheat.name
                panel.manager.deploy_mod.side_effect = [
                    RuntimeError("injected deployment error"),
                    (1, []),
                ]
                with patch("src.ui.cheats_panel.QMessageBox.critical"):
                    panel._save_managed_cheat(
                        cheat, source, dict(updated, name="Uncommitted edit"),
                    )
                self.assertEqual(source.read_bytes(), previous_content)
                self.assertEqual(cheat.name, previous_name)

                panel.refresh()
                panel._table.selectRow(0)
                self.assertTrue(panel._edit_cheat_button.isEnabled())
                self.assertTrue(panel._duplicate_cheat_button.isEnabled())
            finally:
                panel.close()
                panel.deleteLater()
                self.app.processEvents()

    def test_individual_structured_cheats_deploy_and_profile_by_stable_id(self):
        from src.core.mod_profile import ModProfileManager

        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            storage = root / "storage"
            storage.mkdir()
            live = root / "live"
            config = AppConfig(mods_storage_path=str(storage), cheats_path=str(live))
            database = _MemoryDB()
            with patch("src.ui.cheats_panel.QTimer.singleShot"):
                panel = CheatsPanel(database, config)
            try:
                common = {
                    "category": "Gameplay",
                    "game_id": "SLUS-20062",
                    "crc": "F0A235B4",
                }
                health = panel._install_managed_cheat(dict(
                    common,
                    name="Infinite Health",
                    description="Health",
                    raw_text="patch=1,EE,00123456,word,00000001\n",
                ))
                money = panel._install_managed_cheat(dict(
                    common,
                    name="Infinite Money",
                    description="Money",
                    raw_text="patch=1,EE,00123460,word,00000002\n",
                ))
                for mod in (health, money):
                    mod.category = "Gameplay"
                    mod.tags.append("ps2mm-structured-cheat-v1")
                    database.update(mod)

                count, warnings = panel.manager.set_enabled_many(
                    {health.id: True}, config,
                )
                self.assertEqual(warnings, [])
                self.assertGreaterEqual(count, 1)
                deployed = (live / "F0A235B4.pnach").read_text(encoding="utf-8")
                self.assertIn("00123456", deployed)
                self.assertNotIn("00123460", deployed)

                count, warnings = panel.manager.set_enabled_many(
                    {money.id: True}, config,
                )
                self.assertEqual(warnings, [])
                self.assertGreaterEqual(count, 1)
                deployed = (live / "F0A235B4.pnach").read_text(encoding="utf-8")
                self.assertIn("00123456", deployed)
                self.assertIn("00123460", deployed)

                profiles_path = root / "profiles.json"
                profiles = ModProfileManager(str(profiles_path))
                profiles.create_profile("Health", enabled_mods=[health.id])
                profiles.create_profile("Money", enabled_mods=[money.id])
                profiles.save()
                loaded = ModProfileManager(str(profiles_path))
                self.assertEqual(
                    set(loaded.get_profile("Health").enabled_mods), {health.id},
                )
                self.assertEqual(
                    set(loaded.get_profile("Money").enabled_mods), {money.id},
                )

                count, warnings = panel.manager.set_enabled_many(
                    {health.id: False}, config,
                )
                self.assertEqual(warnings, [])
                self.assertGreaterEqual(count, 1)
                deployed = (live / "F0A235B4.pnach").read_text(encoding="utf-8")
                self.assertNotIn("00123456", deployed)
                self.assertIn("00123460", deployed)
            finally:
                panel.close()
                panel.deleteLater()
                self.app.processEvents()

    def test_structured_editor_keeps_unknown_syntax_and_crc_revisions_explicit(self):
        editor = PnachCheatEditor(
            name="Wide Screen",
            game_id="SLUS-20062",
            crc="F0A235B4",
            raw_text="// preserved\ncustom=not-lost\npatch=1,EE,00123456,word,00000001\n",
        )
        try:
            values = editor.values()
            from src.core.pnach import parse_pnach_text
            parsed = parse_pnach_text(values["raw_text"], game_crc=values["crc"])
            self.assertEqual(len(parsed.patches), 1)
            self.assertEqual(parsed.unsupported_lines, [(2, "custom=not-lost")])
            self.assertEqual(values["crc"], "F0A235B4")
            self.assertIn("one managed PNACH mod", editor.warning_label.text())
        finally:
            editor.close()

    def test_search_filters_explicit_alternatives_and_workspace_preferences(self):
        from PyQt6.QtCore import QItemSelectionModel

        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            mods = []
            for mod_id, name, installed, value, description, author, category in (
                ("health", "Health Variant", True, "00000001", "Restore health", "Source Alpha", "Gameplay"),
                ("money", "Money Variant", False, "00000002", "Add credits", "Source Beta", "Economy"),
            ):
                folder = root / mod_id
                folder.mkdir()
                (folder / "11111111.pnach").write_text(
                    f"patch=1,EE,00123456,byte,{value[-2:]}\n",
                    encoding="utf-8",
                )
                mods.append(ModInfo(
                    id=mod_id, name=name, mod_type=ModType.CHEAT, path=str(folder),
                    enabled=False, installed=installed, game_id="SLUS-20062",
                    author=author, description=description, category=category,
                    source_url=f"https://example.test/{mod_id}",
                    files=["11111111.pnach"],
                    tags=["ps2mm-structured-cheat-v1"],
                ))
            db = _MemoryDB()
            for mod in mods:
                db.add(mod)
            config = AppConfig()
            save_patcher = patch("src.ui.cheats_panel.save_config")
            save_patcher.start()
            try:
                with patch("src.ui.cheats_panel.QTimer.singleShot"):
                    panel = CheatsPanel(db, config)
                try:
                    panel.set_game(SimpleNamespace(
                        serial="SLUS-20062", title="Example",
                        crcs=["11111111"],
                    ))
                    for term in (
                        "Restore health", "Gameplay", "Source Alpha",
                        "https://example.test/health",
                    ):
                        panel._search.setText(term)
                        self.assertEqual(panel._table.rowCount(), 1, term)
                        self.assertEqual(panel._table.item(0, 0).data(Qt.ItemDataRole.UserRole), "health")
                    panel._search.setText("11111111")
                    self.assertEqual(panel._table.rowCount(), 2)
                    panel._search.setText("SLUS-20062")
                    self.assertEqual(panel._table.rowCount(), 2)
                    panel._search.clear()

                    panel._state_filter.setCurrentText("Available")
                    self.assertEqual(panel._table.rowCount(), 1)
                    self.assertEqual(panel._table.item(0, 0).data(Qt.ItemDataRole.UserRole), "money")
                    panel._state_filter.setCurrentText("Installed")
                    self.assertEqual(panel._table.rowCount(), 1)
                    self.assertEqual(panel._table.item(0, 0).data(Qt.ItemDataRole.UserRole), "health")
                    panel._state_filter.setCurrentText("Incompatible")
                    self.assertEqual(panel._table.rowCount(), 0)
                    panel._revision_combo.setCurrentIndex(
                        panel._revision_combo.findData("11111111")
                    )
                    panel._state_filter.setCurrentText("Compatible")
                    self.assertEqual(panel._table.rowCount(), 2)

                    panel._finding_filter.setCurrentText("Conflicts")
                    self.assertEqual(panel._table.rowCount(), 2)
                    external_path = root / "external.pnach"
                    external_path.write_text("invalid directive\n", encoding="utf-8")
                    panel._on_scan_results([UnmanagedItem(
                        item_type=ModType.PNACH, name="external.pnach",
                        path=external_path, serial="SLUS-20062", crc="11111111",
                        diagnostic="Unsupported external line.",
                    )], "")
                    panel._finding_filter.setCurrentText("Warnings")
                    self.assertEqual(panel._table.rowCount(), 1)
                    panel._finding_filter.setCurrentText("No conflicts or warnings")
                    self.assertEqual(panel._table.rowCount(), 0)
                    panel._finding_filter.setCurrentText("Any findings")

                    selection = panel._table.selectionModel()
                    for row in range(panel._table.rowCount()):
                        selection.select(
                            panel._table.model().index(row, 0),
                            QItemSelectionModel.SelectionFlag.Select
                            | QItemSelectionModel.SelectionFlag.Rows,
                        )
                    panel._mark_selected_exclusive()
                    self.assertEqual(mods[0].mutually_exclusive_with, ["money"])
                    self.assertEqual(mods[1].mutually_exclusive_with, ["health"])
                    self.assertEqual(
                        ModInfo.from_dict(mods[0].to_dict()).mutually_exclusive_with,
                        ["money"],
                    )
                    health_row = next(
                        row for row in range(panel._table.rowCount())
                        if panel._table.item(row, 0).data(Qt.ItemDataRole.UserRole) == "health"
                    )
                    panel._table.selectRow(health_row)
                    self.assertIn("Mutual-exclusion warning", panel._details.toPlainText())

                    mods[0].enabled = True
                    panel.manager.set_enabled_many = Mock(return_value=(2, []))
                    with patch(
                        "src.ui.cheats_panel.QMessageBox.question",
                        return_value=QMessageBox.StandardButton.No,
                    ):
                        panel._set_states({"money": True})
                    panel.manager.set_enabled_many.assert_not_called()
                    with patch(
                        "src.ui.cheats_panel.QMessageBox.question",
                        return_value=QMessageBox.StandardButton.Yes,
                    ):
                        panel._set_states({"money": True})
                    panel.manager.set_enabled_many.assert_called_once_with(
                        {"money": True, "health": False}, config,
                    )

                    panel._search.clear()
                    selection = panel._table.selectionModel()
                    selection.clearSelection()
                    for row in range(panel._table.rowCount()):
                        identity = panel._table.item(row, 0).data(Qt.ItemDataRole.UserRole)
                        if identity in {"health", "money"}:
                            selection.select(
                                panel._table.model().index(row, 0),
                                QItemSelectionModel.SelectionFlag.Select
                                | QItemSelectionModel.SelectionFlag.Rows,
                            )
                    panel._clear_selected_exclusive()
                    self.assertEqual(mods[0].mutually_exclusive_with, [])
                    self.assertEqual(mods[1].mutually_exclusive_with, [])

                    panel._state_filter.setCurrentText("Disabled")
                    panel._finding_filter.setCurrentText("Any findings")
                    panel._search.setText("persisted query")
                    panel._persist_workspace_preferences()
                    self.assertEqual(config.ui_state["cheats_panel"]["state_filter"], "Disabled")
                    self.assertEqual(config.ui_state["cheats_panel"]["search"], "persisted query")
                    panel.close()
                    panel.deleteLater()
                    self.app.processEvents()
                    with patch("src.ui.cheats_panel.QTimer.singleShot"):
                        restored = CheatsPanel(db, config)
                    restore_patcher = patch("src.ui.cheats_panel.save_config")
                    restore_patcher.start()
                    try:
                        self.assertEqual(restored._search.text(), "persisted query")
                        self.assertEqual(restored._state_filter.currentText(), "Disabled")
                        self.assertEqual(restored._game_combo.currentData(), "SLUS-20062")
                        self.assertEqual(restored._revision_combo.currentData(), "11111111")
                    finally:
                        restored.close()
                        restored.deleteLater()
                        self.app.processEvents()
                        restore_patcher.stop()
                finally:
                    panel.close()
                    panel.deleteLater()
                    self.app.processEvents()
            finally:
                save_patcher.stop()

    def test_structured_collection_import_preserves_metadata_and_rejects_traversal(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            collection = root / "collection.zip"
            record = {
                "name": "Widescreen",
                "category": "Display",
                "description": "Aspect ratio adjustment.",
                "game_id": "SLUS-20062",
                "crc": "F0A235B4",
                "code_file": "cheats/001_F0A235B4.pnach",
                "raw_text": (
                    "// source note\ncustomdirective=preserve\n"
                    "patch=1,EE,00123456,word,00000001\n"
                ),
            }
            with ZipFile(collection, "w", compression=ZIP_DEFLATED) as archive:
                archive.writestr(record["code_file"], record["raw_text"])
                archive.writestr(
                    "manifest.json",
                    json.dumps({
                        "format": "ps2mm-cheat-collection",
                        "version": 1,
                        "cheats": [record],
                    }),
                )
            config = AppConfig(mods_storage_path=str(root / "storage"))
            Path(config.mods_storage_path).mkdir()
            with patch("src.ui.cheats_panel.QTimer.singleShot"):
                panel = CheatsPanel(_EmptyDB(), config)
            try:
                imported = panel._read_portable_cheats(collection)
                self.assertEqual(len(imported), 1)
                self.assertEqual(imported[0]["name"], "Widescreen")
                self.assertEqual(imported[0]["category"], "Display")
                self.assertEqual(imported[0]["crc"], "F0A235B4")
                self.assertIn("customdirective=preserve", imported[0]["raw_text"])

                unsafe = root / "unsafe.zip"
                with ZipFile(unsafe, "w") as archive:
                    archive.writestr("../manifest.json", "{}")
                with self.assertRaisesRegex(ValueError, "unsafe archive path"):
                    panel._read_portable_cheats(unsafe)

                malformed = root / "malformed.ps2mm-cheats.zip"
                with ZipFile(malformed, "w", compression=ZIP_DEFLATED) as archive:
                    archive.writestr("first.pnach", record["raw_text"])
                    archive.writestr("second.pnach", record["raw_text"])
                    invalid_record = dict(record, code_file="second.pnach", crc="bad")
                    archive.writestr(
                        "manifest.json",
                        json.dumps({
                            "format": "ps2mm-cheat-collection",
                            "version": 1,
                            "cheats": [
                                dict(record, code_file="first.pnach"),
                                invalid_record,
                            ],
                        }),
                    )
                install = Mock()
                panel._install_managed_cheat = install
                with patch(
                    "src.ui.cheats_panel.QFileDialog.getOpenFileName",
                    return_value=(str(malformed), ""),
                ), patch("src.ui.cheats_panel.QMessageBox.warning"):
                    panel._import_structured_cheats()
                install.assert_not_called()
                self.assertEqual(panel.db.all(), [])
            finally:
                panel.close()
                panel.deleteLater()
                self.app.processEvents()


if __name__ == "__main__":
    unittest.main()
