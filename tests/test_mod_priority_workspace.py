"""Real-Qt interaction tests for mod priority workspace controls."""

import unittest
from types import SimpleNamespace
from unittest.mock import Mock

from PyQt6.QtCore import QMimeData, QPointF, Qt
from PyQt6.QtGui import QDropEvent
from PyQt6.QtTest import QTest
from PyQt6.QtWidgets import QApplication, QPushButton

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

    def _apply_priorities(self, priorities, _config):
        for mod_id, priority in priorities.items():
            self.db.get(mod_id).priority = priority
        return len(priorities), []

    def test_priority_direction_filter_guard_and_multi_mod_move(self):
        loser_handle = self.panel._workspace_widgets["loser"]._priority_handle
        QTest.mouseClick(loser_handle, Qt.MouseButton.LeftButton)
        self.assertTrue(self.panel._move_top_btn.isEnabled())
        other_handle = self.panel._workspace_widgets["other"]._priority_handle
        QTest.mouseClick(
            other_handle, Qt.MouseButton.LeftButton,
            Qt.KeyboardModifier.ControlModifier,
        )
        self.assertEqual(self.panel._selected_mod_ids, {"loser", "other"})
        self.panel._move_selected_priority("top")
        priorities = self.panel.manager.set_priorities_many.call_args.args[0]
        self.assertGreater(priorities["loser"], priorities["winner"])
        self.assertGreater(priorities["other"], priorities["winner"])

        self.panel._sort_combo.setCurrentIndex(0)
        self.assertFalse(self.panel._move_top_btn.isEnabled())
        self.assertFalse(
            self.panel._workspace_widgets["winner"]._priority_handle._drag_enabled
        )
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
        favorite_button = self.panel._workspace_widgets["loser"].findChild(
            QPushButton, "mod_favorite_button",
        )
        QTest.mouseClick(favorite_button, Qt.MouseButton.LeftButton)
        self.assertTrue(self.db.get("loser").favorite)

    def test_conflict_selection_highlights_winning_and_overridden_pack(self):
        self.panel._on_workspace_selection("winner", 0)
        self.app.processEvents()
        self.assertEqual(
            self.panel._workspace_widgets["loser"].conflict_role,
            "Overridden by selected",
        )
        self.assertTrue(self.panel._workspace_widgets["winner"].workspace_selected)
        self.assertEqual(self.panel._inspector_name.text(), "High Priority Pack")
        self.assertIn("highest wins", self.panel._priority_hint.text())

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
            self.panel._workspace_widgets["winner"].mod.priority,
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
        mime = QMimeData()
        mime.setData("application/x-ps2-mod-id", b"loser")
        drop = QDropEvent(
            QPointF(0, 0), Qt.DropAction.MoveAction, mime,
            Qt.MouseButton.LeftButton, Qt.KeyboardModifier.NoModifier,
        )
        target_handle = self.panel._workspace_widgets["winner"]._priority_handle
        target_handle.dropEvent(drop)
        priorities = self.panel.manager.set_priorities_many.call_args.args[0]
        self.assertGreater(priorities["loser"], priorities["winner"])


if __name__ == "__main__":
    unittest.main()
