"""Offscreen keyboard focus checks for sidebar navigation."""

import importlib.util
import os
import sys
import unittest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")


@unittest.skipUnless(importlib.util.find_spec("PyQt6"), "PyQt6 is not installed")
class NavigationFocusUiTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        from PyQt6.QtWidgets import QApplication

        cls.app = QApplication.instance() or QApplication([])
        cls.original_module = sys.modules.pop("src.ui.main_window", None)
        from src.ui.main_window import NavButton
        cls.NavButton = NavButton

    @classmethod
    def tearDownClass(cls):
        sys.modules.pop("src.ui.main_window", None)
        if cls.original_module is not None:
            sys.modules["src.ui.main_window"] = cls.original_module

    def test_keyboard_focus_is_visible_in_each_theme_and_sidebar_mode(self):
        from PyQt6.QtCore import Qt
        from PyQt6.QtWidgets import QPushButton, QVBoxLayout, QWidget
        from src.ui.theme import THEMES

        old_stylesheet = self.app.styleSheet()
        self.addCleanup(self.app.setStyleSheet, old_stylesheet)
        for theme_name, stylesheet in THEMES.items():
            self.app.setStyleSheet(stylesheet)
            container = QWidget()
            layout = QVBoxLayout(container)
            button = self.NavButton("X", "Dashboard")
            other = QPushButton("Other")
            layout.addWidget(button)
            layout.addWidget(other)
            container.show()
            container.activateWindow()
            try:
                for compact in (False, True):
                    button.set_compact(compact)
                    button.setFixedWidth(64 if compact else 220)
                    for checked in (False, True):
                        with self.subTest(theme=theme_name, compact=compact, checked=checked):
                            button.setChecked(checked)
                            other.setFocus(Qt.FocusReason.TabFocusReason)
                            self.app.processEvents()
                            before = button.grab().toImage()
                            button.setFocus(Qt.FocusReason.TabFocusReason)
                            self.app.processEvents()
                            self.assertTrue(button.hasFocus())
                            after = button.grab().toImage()
                            x = after.width() // 2
                            self.assertTrue(any(
                                before.pixel(x, y) != after.pixel(x, y)
                                for y in range(after.height() // 6)
                            ), "Focus must change the button's top border")
            finally:
                container.close()


if __name__ == "__main__":
    unittest.main()
