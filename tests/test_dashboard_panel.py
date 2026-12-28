import os
import unittest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PyQt6.QtWidgets import QApplication, QBoxLayout, QPushButton

from src.models.mod import AppConfig
from src.ui.dashboard import DashboardPanel, StatCard


class _EmptyDB:
    def all(self):
        return []

    def by_type(self, _mod_type):
        return []


class DashboardPanelTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def test_dashboard_actions_stats_responsive_summary_and_support_link(self):
        panel = DashboardPanel(_EmptyDB(), AppConfig())
        try:
            emitted = []
            panel.action_requested.connect(emitted.append)
            discover = next(
                button for button in panel.findChildren(QPushButton)
                if button.text() == "🌐 Discover Mods"
            )
            discover.click()
            self.assertEqual(emitted, ["discover"])
            self.assertTrue(discover.accessibleName())

            support = next(
                button for button in panel.findChildren(QPushButton)
                if "Support on Patreon" in button.text()
            )
            self.assertIsNotNone(support)

            panel.resize(1280, 760)
            panel.show()
            self.app.processEvents()
            self.assertEqual(
                panel._summary_row.direction(),
                QBoxLayout.Direction.LeftToRight,
            )
            panel.resize(840, 540)
            self.app.processEvents()
            self.assertEqual(
                panel._summary_row.direction(),
                QBoxLayout.Direction.TopToBottom,
            )

            card = StatCard("📦", "Installed Mods", "2")
            card.set_value("3")
            self.assertEqual(card._val_lbl.text(), "3")
        finally:
            panel.close()
            panel.deleteLater()
            self.app.processEvents()


if __name__ == "__main__":
    unittest.main()
