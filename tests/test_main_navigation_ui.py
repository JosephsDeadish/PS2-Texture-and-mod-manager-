"""Responsive and accessible main-window navigation tests."""

import sys
import unittest
from unittest.mock import MagicMock

from tests import test_core as _fixtures


class TestMainNavigationUI(unittest.TestCase):
    def setUp(self):
        sys.modules.pop("src.ui.main_window", None)
        self.module = _fixtures.TestMainWindowNavigationState()._import_main_window()
        sys.modules.pop("src.ui.main_window", None)

    def test_nav_button_keeps_accessible_label_when_collapsed(self):
        module = self.module
        base_button = module.QPushButton
        base_button.__init__ = lambda button, text, parent=None: setattr(button, "text", text)
        base_button.setObjectName = lambda button, value: None
        base_button.setCheckable = lambda button, value: None
        base_button.setFixedHeight = lambda button, value: None
        base_button.setCursor = lambda button, value: None
        base_button.setAccessibleName = lambda button, value: setattr(button, "accessible_name", value)
        base_button.setAccessibleDescription = lambda button, value: setattr(
            button, "accessible_description", value,
        )
        base_button.setToolTip = lambda button, value: setattr(button, "tooltip", value)
        base_button.setStatusTip = lambda button, value: setattr(button, "status_tip", value)
        base_button.setText = lambda button, value: setattr(button, "text", value)
        base_button.setStyleSheet = lambda button, value: setattr(button, "stylesheet", value)

        button = module.NavButton("🏠", "Dashboard", position=1, total=8)
        self.assertEqual(button.accessible_name, "Dashboard")
        self.assertEqual(
            button.accessible_description,
            "Navigation item 1 of 8. Show the Dashboard panel",
        )
        self.assertEqual(button.tooltip, "Dashboard")
        self.assertEqual(button.status_tip, "Open the Dashboard panel")
        button.set_compact(True)
        self.assertEqual(button.text, "🏠")
        self.assertIn("padding: 0px", button.stylesheet)
        self.assertIn("margin: 2px 4px", button.stylesheet)
        self.assertEqual(button.accessible_name, "Dashboard")
        self.assertEqual(
            button.accessible_description,
            "Navigation item 1 of 8. Show the Dashboard panel",
        )
        button.set_compact(False)
        self.assertEqual(button.text, "  🏠  Dashboard")
        self.assertEqual(button.stylesheet, "")

    def test_narrow_or_short_window_collapses_sidebar_and_restores_it(self):
        window = self.module.MainWindow.__new__(self.module.MainWindow)
        window._compact_navigation = False
        window._sidebar = MagicMock()
        window._nav_buttons = [MagicMock(), MagicMock()]
        window._sidebar_logo = MagicMock()
        window._sidebar_subtitle = MagicMock()
        window._sidebar_separator = MagicMock()
        window._sidebar_footer_separator = MagicMock()
        window._patreon_button = MagicMock()

        self.module.MainWindow._update_navigation_layout(window, 800, 700)
        window._sidebar.setFixedWidth.assert_called_once_with(64)
        self.assertIn("min-width: 64px", window._sidebar.setStyleSheet.call_args.args[0])
        for button in window._nav_buttons:
            button.set_compact.assert_called_once_with(True)
        for widget in (
            window._sidebar_logo,
            window._sidebar_subtitle,
            window._sidebar_separator,
            window._sidebar_footer_separator,
            window._patreon_button,
        ):
            widget.setVisible.assert_called_once_with(False)

        self.module.MainWindow._update_navigation_layout(window, 1200, 800)
        window._sidebar.setFixedWidth.assert_called_with(220)
        self.assertIn("min-width: 220px", window._sidebar.setStyleSheet.call_args.args[0])
        for button in window._nav_buttons:
            button.set_compact.assert_called_with(False)
        for widget in (
            window._sidebar_logo,
            window._sidebar_subtitle,
            window._sidebar_separator,
            window._sidebar_footer_separator,
            window._patreon_button,
        ):
            widget.setVisible.assert_called_with(True)

    def test_short_window_uses_compact_navigation_even_when_wide(self):
        window = self.module.MainWindow.__new__(self.module.MainWindow)
        window._compact_navigation = False
        window._sidebar = MagicMock()
        window._nav_buttons = []
        for name in (
            "_sidebar_logo",
            "_sidebar_subtitle",
            "_sidebar_separator",
            "_sidebar_footer_separator",
            "_patreon_button",
        ):
            setattr(window, name, MagicMock())

        self.module.MainWindow._update_navigation_layout(window, 1200, 500)
        window._sidebar.setFixedWidth.assert_called_once_with(64)

    def test_main_window_minimum_and_size_fit_small_available_screen(self):
        screen = MagicMock()
        screen.availableGeometry.return_value.width.return_value = 480
        screen.availableGeometry.return_value.height.return_value = 360
        window = self.module.MainWindow.__new__(self.module.MainWindow)
        window.screen = lambda: screen
        window.width = lambda: 640
        window.height = lambda: 480
        window.setMinimumSize = MagicMock()
        window.resize = MagicMock()

        self.module.MainWindow._fit_to_available_screen(window)

        window.setMinimumSize.assert_called_once_with(480, 360)
        window.resize.assert_called_once_with(480, 360)

    def test_main_window_keeps_current_size_when_screen_is_large_enough(self):
        screen = MagicMock()
        screen.availableGeometry.return_value.width.return_value = 1280
        screen.availableGeometry.return_value.height.return_value = 800
        window = self.module.MainWindow.__new__(self.module.MainWindow)
        window.screen = lambda: screen
        window.width = lambda: 1000
        window.height = lambda: 700
        window.setMinimumSize = MagicMock()
        window.resize = MagicMock()

        self.module.MainWindow._fit_to_available_screen(window)

        window.setMinimumSize.assert_called_once_with(640, 480)
        window.resize.assert_called_once_with(1000, 700)


if __name__ == "__main__":
    unittest.main()
