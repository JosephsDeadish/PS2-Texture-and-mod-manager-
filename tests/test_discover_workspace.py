"""Focused Qt coverage for Discover views and catalogue provenance."""

import os
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from PyQt6.QtCore import Qt
from PyQt6.QtTest import QSignalSpy, QTest
from PyQt6.QtWidgets import QApplication

from src.core.mod_manager import ModDatabase
from src.models.mod import AppConfig, ModInfo, ModType
from src.ui.browse_panel import (
    BrowsePanel,
    CatalogueCard,
    _CatalogueTabContent,
    _catalogue_identity,
)


_FIXTURES = [
    {
        "id": "fixture-pack-a", "name": "Alpha Pack", "description": "First fixture.",
        "author": "Creator A", "url": "https://example.test/alpha",
        "source": "Fixture Source", "game": "Dark Cloud 2",
        "game_serial": "SLUS-20287", "type": ModType.TEXTURE_PACK,
        "tags": ["texture", "HD"], "thumbnail_url": "", "version": "2.0",
    },
    {
        "id": "fixture-pack-b", "name": "Beta Pack", "description": "Second fixture.",
        "author": "Creator B", "url": "https://example.test/beta",
        "source": "Fixture Source", "game": "Dark Cloud 2",
        "game_serial": "SLUS-20287", "type": ModType.TEXTURE_PACK,
        "tags": ["texture"], "thumbnail_url": "", "version": "",
    },
]


class DiscoverWorkspaceTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def _wait(self, predicate, timeout=3.0):
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            self.app.processEvents()
            if predicate():
                return True
            QTest.qWait(15)
        return bool(predicate())

    def test_gallery_and_sortable_table_select_stable_catalogue_entry(self):
        config = AppConfig()
        with patch.object(CatalogueCard, "_load_cover_with_fallback", return_value=False):
            tab = _CatalogueTabContent(_FIXTURES, config)
            spy = QSignalSpy(tab.selected_entry)
            tab.apply_filters()
            self.assertEqual(tab._view_stack.currentIndex(), 0)
            self.assertGreaterEqual(len(tab._cards), 2)

            tab.set_view_mode("table")
            table = tab._table
            model = table.model()
            self.assertEqual(model.rowCount(), 2)
            table.sortByColumn(0, Qt.SortOrder.DescendingOrder)
            self.assertEqual(
                model.data(model.index(0, 0), Qt.ItemDataRole.DisplayRole), "Beta Pack",
            )
            table.selectRow(0)
            self.assertGreater(len(spy), 0)
            self.assertEqual(spy[-1][0]["id"], "fixture-pack-b")

            tab.set_table_columns(["game", "name", "status"])
            self.assertEqual(model.columnCount(), 3)
            self.assertEqual(
                model.headerData(
                    0, Qt.Orientation.Horizontal, Qt.ItemDataRole.DisplayRole,
                ),
                "Game",
            )
            tab.set_card_size(360)
            self.assertEqual(tab._card_size, 360)
            tab.close()

    def test_inspector_preferences_favorites_and_provenance_are_persisted(self):
        config = AppConfig()
        with patch("src.ui.browse_panel.save_config"), patch.object(
            CatalogueCard, "_load_cover_with_fallback", return_value=False,
        ), patch("src.ui.browse_panel.CATALOGUE", list(_FIXTURES)), patch(
            "src.ui.browse_panel.ALL_SOURCES", ["Fixture Source"],
        ):
            panel = BrowsePanel(config)
            panel.set_db(type("DB", (), {"all": lambda _self: []})())
            panel._show_entry_details(_FIXTURES[0])
            self.assertIn("Dark Cloud 2", panel._details_game.text())
            self.assertIn("SLUS-20287", panel._details_game.text())
            self.assertIn("Creator A", panel._details_creator.text())
            self.assertEqual(panel._details_status.text(), "Status: Unknown status")

            panel._toggle_catalogue_favorite()
            self.assertIn(
                _catalogue_identity(_FIXTURES[0]),
                config.ui_state["browse_panel"]["catalogue_favorites"],
            )
            panel._view_mode_combo.setCurrentIndex(1)
            panel._card_size_slider.setValue(350)
            panel._inspector_toggle.setChecked(False)
            self.assertEqual(config.ui_state["browse_panel"]["view_mode"], "table")
            self.assertEqual(config.ui_state["browse_panel"]["card_size"], 350)
            self.assertTrue(panel._details_inspector.isHidden())

            installed = ModInfo(
                id="installed-fixture", name="A similarly named manual import",
                mod_type=ModType.TEXTURE_PACK, path="/tmp/manual",
                game_id="SLUS-20287", enabled=False, version="1.0",
            )
            db = type("DB", (), {"all": lambda _self: [installed]})()
            panel.set_db(db)
            self.assertEqual(
                panel._entry_state(_FIXTURES[0])[0], "Unknown status",
                "Name/game overlap must not infer catalogue provenance.",
            )
            installed.catalogue_id = _catalogue_identity(_FIXTURES[0])
            self.assertEqual(panel._entry_state(_FIXTURES[0])[0], "Update available")
            installed.version = "2.0"
            self.assertEqual(panel._entry_state(_FIXTURES[0])[0], "Installed · disabled")
            installed.enabled = True
            self.assertEqual(panel._entry_state(_FIXTURES[0])[0], "Enabled")
            panel.close()

    def test_database_change_subscription_notifies_cross_workspace_observer(self):
        with tempfile.TemporaryDirectory() as temp:
            with patch("src.core.mod_manager._cfg.MODS_DB_FILE", Path(temp) / "mods.json"):
                database = ModDatabase()
                notifications = []
                database.subscribe_changed(lambda: notifications.append("changed"))
                database.add(ModInfo(
                    id="stateful", name="Stateful", mod_type=ModType.TEXTURE_PACK,
                    path=str(Path(temp) / "stateful"),
                ))
                mod = database.get("stateful")
                mod.enabled = False
                database.update(mod)
                database.remove("stateful")
            self.assertEqual(notifications, ["changed", "changed", "changed"])

    def test_populated_catalogue_screenshots(self):
        output = os.environ.get("DISCOVER_SCREENSHOT_DIR")
        if not output:
            self.skipTest("Set DISCOVER_SCREENSHOT_DIR to capture acceptance screenshots.")
        output_path = Path(output)
        output_path.mkdir(parents=True, exist_ok=True)
        with patch("src.ui.browse_panel.save_config"), patch.object(
            CatalogueCard, "_load_cover_with_fallback", return_value=False,
        ):
            panel = BrowsePanel(AppConfig())
            panel.resize(1500, 980)
            panel.show()
            QTest.qWait(100)
            self.assertTrue(panel.grab().save(str(output_path / "discover-large-gallery.png")))
            panel._view_mode_combo.setCurrentIndex(1)
            if panel._tab_contents[0]._all_filtered:
                panel._show_entry_details(panel._tab_contents[0]._all_filtered[0])
            QTest.qWait(50)
            self.assertTrue(panel.grab().save(str(output_path / "discover-large-table.png")))
            panel.resize(800, 640)
            panel._view_mode_combo.setCurrentIndex(0)
            QTest.qWait(100)
            self.assertTrue(panel.grab().save(str(output_path / "discover-compact-gallery.png")))
            panel.close()


if __name__ == "__main__":
    unittest.main()
