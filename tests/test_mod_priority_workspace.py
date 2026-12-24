"""Real-Qt interaction tests for mod priority workspace controls."""

import unittest
from types import SimpleNamespace
from unittest.mock import Mock, patch

from PyQt6.QtCore import QMimeData, QPointF, Qt
from PyQt6.QtGui import QDropEvent
from PyQt6.QtTest import QTest
from PyQt6.QtWidgets import QApplication, QPushButton, QTableWidgetItem

from src.models.mod import AppConfig, ModInfo, ModType
from src.core.mod_search import compile_mod_query


class _Database:
    def __init__(self):
        self.mods = [
            ModInfo("winner", "High Priority Pack", ModType.TEXTURE_PACK, "/tmp/winner",
                    priority=20, enabled=True, favorite=True, category="Graphics",
                    files=["SLUS-20062/replacements/shared.png"]),
            ModInfo("loser", "Base Texture Pack", ModType.TEXTURE_PACK, "/tmp/loser",
                    priority=10, enabled=True, category="Graphics",
                    files=["SLUS-20062/replacements/shared.png"]),
            ModInfo("other", "Unrelated Pack", ModType.TEXTURE_PACK, "/tmp/other",
                    priority=0, enabled=False, category="UI", files=["other.png"]),
        ]

    def all(self):
        return list(self.mods)

    def by_type(self, mod_type):
        return [mod for mod in self.mods if mod.mod_type == mod_type]

    def get(self, mod_id):
        return next((mod for mod in self.mods if mod.id == mod_id), None)

    def update(self, mod):
        return mod


class ModPriorityWorkspaceTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self):
        from src.ui.mod_panel import ModPanel
        self._save_patch = patch("src.ui.mod_panel.save_config")
        self._save_patch.start()
        self.db = _Database()
        self.panel = ModPanel(ModType.TEXTURE_PACK, self.db, AppConfig())
        self.panel.manager.set_priorities_many = Mock(
            side_effect=self._apply_priorities,
        )
        self.panel._sort_combo.setCurrentIndex(3)
        self.panel.show()
        self.app.processEvents()

    def tearDown(self):
        self.panel.close()
        self.panel.deleteLater()
        self.app.processEvents()
        self._save_patch.stop()

    def _row(self, mod_id):
        return self.panel._workspace_widgets[mod_id]

    def _apply_priorities(self, priorities, _config):
        for mod_id, priority in priorities.items():
            self.db.get(mod_id).priority = priority
        return len(priorities), []

    def test_priority_direction_filter_guard_and_multi_mod_move(self):
        table = self.panel._mod_table
        table.selectionModel().select(
            table.model().index(self._row("loser"), 0),
            table.selectionModel().SelectionFlag.Select
            | table.selectionModel().SelectionFlag.Rows,
        )
        self.assertTrue(self.panel._move_top_btn.isEnabled())
        table.selectionModel().select(
            table.model().index(self._row("other"), 0),
            table.selectionModel().SelectionFlag.Select
            | table.selectionModel().SelectionFlag.Rows,
        )
        self.assertEqual(self.panel._selected_mod_ids, {"loser", "other"})
        self.panel._move_selected_priority("top")
        priorities = self.panel.manager.set_priorities_many.call_args.args[0]
        self.assertGreater(priorities["loser"], priorities["winner"])
        self.assertGreater(priorities["other"], priorities["winner"])

        self.panel._sort_combo.setCurrentIndex(0)
        self.assertFalse(self.panel._move_top_btn.isEnabled())
        self.panel._on_priority_reorder("winner", "loser")
        self.panel.manager.set_priorities_many.assert_called_once()

    def test_selected_mods_move_to_specific_priority_position(self):
        self.panel._on_workspace_selection("loser", 0)
        self.panel._on_workspace_selection(
            "other", Qt.KeyboardModifier.ControlModifier.value,
        )
        self.panel._move_selected_to_position(1)
        priorities = self.panel.manager.set_priorities_many.call_args.args[0]
        self.assertGreater(priorities["loser"], priorities["other"])
        self.assertGreater(priorities["other"], priorities["winner"])

    def test_category_favorites_and_advanced_category_search(self):
        category_index = self.panel._category_filter.findData("Graphics")
        self.panel._category_filter.setCurrentIndex(category_index)
        self.assertEqual(set(self.panel._workspace_widgets), {"winner", "loser"})
        self.assertFalse(self.panel._move_top_btn.isEnabled())

        self.panel._category_filter.setCurrentIndex(0)
        self.panel._favorites_only.setChecked(True)
        self.assertEqual(set(self.panel._workspace_widgets), {"winner"})
        self.assertTrue(compile_mod_query("category:Graphics").matches(self.db.get("loser")))

        self.panel._favorites_only.setChecked(False)
        self.panel._set_favorite("loser", True)
        self.assertTrue(self.db.get("loser").favorite)

    def test_conflict_selection_highlights_winning_and_overridden_pack(self):
        self.panel._on_workspace_selection("winner", 0)
        self.app.processEvents()
        self.assertEqual(self.panel._mod_table.item(self._row("loser"), 4).text(), "overridden 1")
        self.assertIn("wins 1", self.panel._mod_table.item(self._row("winner"), 4).text().lower())
        self.assertIn(
            "wins against Base Texture Pack",
            self.panel._mod_table.item(self._row("winner"), 4).toolTip(),
        )
        self.assertEqual(self.panel._inspector_name.text(), "High Priority Pack")
        self.assertIn("highest wins", self.panel._priority_hint.text())
        self.assertIn("Profile:", self.panel._active_profile_lbl.text())

    def test_group_management_collapse_and_assignment_do_not_change_priority(self):
        original_priorities = {
            mod.id: mod.priority for mod in self.db.mods
        }
        self.assertTrue(self.panel._create_group("Character textures"))
        self.assertTrue(self.panel._create_group("Environment"))
        self.panel._group_target_combo.setCurrentIndex(
            self.panel._group_target_combo.findData("Environment")
        )
        self.panel._move_group(-1)
        state = self.panel.config.ui_state["mod_panels"][ModType.TEXTURE_PACK.value]
        self.assertEqual(state["mod_groups"], ["Environment", "Character textures"])
        self.panel._on_workspace_selection("winner", 0)
        self.panel._on_workspace_selection(
            "loser", Qt.KeyboardModifier.ControlModifier.value,
        )
        self.panel._group_target_combo.setCurrentIndex(
            self.panel._group_target_combo.findData("Character textures")
        )
        self.panel._assign_selected_group()

        self.assertEqual(
            state["mod_group_assignments"],
            {"winner": "Character textures", "loser": "Character textures"},
        )
        self.assertFalse(self.panel._move_top_btn.isEnabled())
        self.assertEqual(
            {mod.id: mod.priority for mod in self.db.mods},
            original_priorities,
        )
        self.assertEqual(
            self.db.get("winner").priority,
            original_priorities["winner"],
        )

        self.panel._toggle_group_collapsed("Character textures")
        self.assertNotIn("winner", self.panel._workspace_widgets)
        self.assertIn("Character textures", state["collapsed_mod_groups"])
        self.panel._toggle_group_collapsed("Character textures")
        self.assertIn("winner", self.panel._workspace_widgets)

        self.assertTrue(self.panel._rename_group("Character textures", "Spyro"))
        self.assertEqual(state["mod_group_assignments"]["winner"], "Spyro")
        self.panel._group_target_combo.setCurrentIndex(
            self.panel._group_target_combo.findData("Spyro")
        )
        self.panel._remove_selected_group()
        self.assertNotIn("winner", state["mod_group_assignments"])
        self.assertEqual(state["mod_groups"], ["Environment"])

    def test_drag_drop_reorders_by_ids_not_informational_sort(self):
        table = self.panel._mod_table
        table.selectionModel().select(
            table.model().index(self._row("loser"), 0),
            table.selectionModel().SelectionFlag.Select
            | table.selectionModel().SelectionFlag.Rows,
        )
        mime = table.mimeData(table.selectedItems())
        target_row = self._row("winner")
        rect = table.visualRect(table.model().index(target_row, 0))
        drop = QDropEvent(
            QPointF(rect.center()), Qt.DropAction.MoveAction, mime,
            Qt.MouseButton.LeftButton, Qt.KeyboardModifier.NoModifier,
        )
        table.dropEvent(drop)
        priorities = self.panel.manager.set_priorities_many.call_args.args[0]
        self.assertGreater(priorities["loser"], priorities["winner"])

    def test_table_columns_checks_and_large_row_count(self):
        from src.models.mod import ModInfo
        self.db.mods.extend(
            ModInfo(
                f"mod-{index}", f"Texture Pack {index:02d}", ModType.TEXTURE_PACK,
                f"/tmp/mod-{index}", priority=100 - index, enabled=index % 2 == 0,
                game_id="SLUS-20062", version="2.0", author="Creator",
                category="Graphics", files=[f"textures/{index}.dds"] * (index % 5 + 1),
            )
            for index in range(40)
        )
        self.panel.refresh()
        table = self.panel._mod_table
        self.assertEqual(len(self.panel._workspace_widgets), 43)
        self.assertEqual(table.columnCount(), 10)
        self.assertLessEqual(
            sum(table.columnWidth(index) for index in range(table.columnCount())),
            810,
        )
        self.assertEqual(table.horizontalHeaderItem(2).text(), "Game")
        self.assertEqual(table.item(self._row("mod-0"), 2).text(), "Grand Theft Auto III")
        self.assertEqual(table.item(self._row("mod-0"), 6).text(), "2.0")
        self.assertEqual(table.item(self._row("mod-0"), 7).text(), "Creator")
        self.assertEqual(table.item(self._row("mod-0"), 8).text(), "Graphics")
        self.assertEqual(table.item(self._row("mod-0"), 9).text(), "1")
        self.assertEqual(
            table.item(self._row("mod-0"), 0).checkState(),
            Qt.CheckState.Checked,
        )
        with patch.object(self.panel, "_on_toggle") as toggle:
            table.item(self._row("mod-0"), 0).setCheckState(Qt.CheckState.Unchecked)
        toggle.assert_called_once_with("mod-0", False)
        self.assertGreaterEqual(table.rowHeight(self._row("mod-0")), 25)

    def test_column_visibility_order_widths_and_inspector_state_persist(self):
        table = self.panel._mod_table
        self.panel._set_table_column_visible(7, "author", False)
        table.setColumnWidth(1, 245)
        table.horizontalHeader().moveSection(
            table.horizontalHeader().visualIndex(2), 1,
        )
        self.panel._save_table_layout()
        state = self.panel.config.ui_state["mod_panels"][ModType.TEXTURE_PACK.value]
        self.assertNotIn("author", state["table_visible_columns"])
        self.assertEqual(state["table_column_widths"]["name"], 245)
        self.assertEqual(state["table_column_order"][1], "game")
        self.panel._toggle_inspector(True)
        self.assertTrue(state["inspector_collapsed"])
        self.panel._toggle_inspector(False)
        self.assertFalse(state["inspector_collapsed"])
        self.assertTrue(all(size > 0 for size in state["workspace_splitter_sizes"]))


if __name__ == "__main__":
    unittest.main()
