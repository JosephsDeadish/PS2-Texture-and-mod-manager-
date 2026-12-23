"""Real-Qt interaction tests for mod priority workspace controls."""

import unittest
from types import SimpleNamespace
from unittest.mock import Mock

from PyQt6.QtCore import QMimeData, QPointF, Qt
from PyQt6.QtGui import QDropEvent
from PyQt6.QtTest import QTest
from PyQt6.QtWidgets import QApplication

from src.models.mod import AppConfig, ModInfo, ModType


class _Database:
    def __init__(self):
        self.mods = [
            ModInfo("winner", "High Priority Pack", ModType.TEXTURE_PACK, "/tmp/winner",
                    priority=20, enabled=True, files=["SLUS-20062/replacements/shared.png"]),
            ModInfo("loser", "Base Texture Pack", ModType.TEXTURE_PACK, "/tmp/loser",
                    priority=10, enabled=True, files=["SLUS-20062/replacements/shared.png"]),
            ModInfo("other", "Unrelated Pack", ModType.TEXTURE_PACK, "/tmp/other",
                    priority=0, enabled=False, files=["other.png"]),
        ]

    def all(self):
        return list(self.mods)

    def by_type(self, mod_type):
        return [mod for mod in self.mods if mod.mod_type == mod_type]

    def get(self, mod_id):
        return next((mod for mod in self.mods if mod.id == mod_id), None)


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
