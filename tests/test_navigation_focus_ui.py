"""Offscreen keyboard focus checks for sidebar navigation."""

import importlib.util
import importlib
import os
import sys
import unittest
from unittest.mock import patch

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

    def test_combo_box_keyboard_focus_is_visible_in_each_theme(self):
        from PyQt6.QtCore import Qt
        from PyQt6.QtWidgets import QComboBox, QVBoxLayout, QWidget
        from src.ui.theme import THEMES

        old_stylesheet = self.app.styleSheet()
        self.addCleanup(self.app.setStyleSheet, old_stylesheet)
        for theme_name, stylesheet in THEMES.items():
            self.app.setStyleSheet(stylesheet)
            container = QWidget()
            layout = QVBoxLayout(container)
            combo = QComboBox()
            combo.addItems(["First option", "Second option"])
            other = QComboBox()
            other.addItems(["Other option"])
            layout.addWidget(combo)
            layout.addWidget(other)
            container.show()
            container.activateWindow()
            try:
                other.setFocus(Qt.FocusReason.TabFocusReason)
                self.app.processEvents()
                before = combo.grab().toImage()
                combo.setFocus(Qt.FocusReason.TabFocusReason)
                self.app.processEvents()
                after = combo.grab().toImage()
                with self.subTest(theme=theme_name):
                    self.assertTrue(combo.hasFocus())
                    self.assertTrue(any(
                        before.pixel(x, y) != after.pixel(x, y)
                        for x in range(after.width())
                        for y in range(after.height())
                    ), "Keyboard focus must visibly change the combo box")
            finally:
                container.close()

    def test_buttons_and_checkboxes_have_visible_focus_in_each_theme(self):
        from PyQt6.QtCore import Qt
        from PyQt6.QtWidgets import QCheckBox, QPushButton, QVBoxLayout, QWidget
        from src.ui.theme import THEMES

        old_stylesheet = self.app.styleSheet()
        self.addCleanup(self.app.setStyleSheet, old_stylesheet)
        for theme_name, stylesheet in THEMES.items():
            self.app.setStyleSheet(stylesheet)
            container = QWidget()
            layout = QVBoxLayout(container)
            button = QPushButton("Apply")
            other_button = QPushButton("Cancel")
            checkbox = QCheckBox("Enable mod")
            other_checkbox = QCheckBox("Keep disabled")
            for widget in (button, other_button, checkbox, other_checkbox):
                layout.addWidget(widget)
            container.show()
            container.activateWindow()
            self.app.processEvents()
            try:
                for widget, other in (
                    (button, other_button),
                    (checkbox, other_checkbox),
                ):
                    other.setFocus(Qt.FocusReason.TabFocusReason)
                    self.app.processEvents()
                    before = widget.grab().toImage()
                    widget.setFocus(Qt.FocusReason.TabFocusReason)
                    self.app.processEvents()
                    after = widget.grab().toImage()
                    with self.subTest(theme=theme_name, control=type(widget).__name__):
                        self.assertTrue(widget.hasFocus())
                        self.assertTrue(any(
                            before.pixel(x, y) != after.pixel(x, y)
                            for x in range(after.width())
                            for y in range(after.height())
                        ), "Keyboard focus must visibly change the control")
            finally:
                container.close()

    def test_compact_mod_buttons_have_room_for_labels_in_each_theme(self):
        from PyQt6.QtWidgets import QStyle, QStyleOptionButton
        from src.models.mod import ModInfo, ModType
        from src.ui.theme import THEMES
        from src.ui.widgets import ModItemWidget

        old_stylesheet = self.app.styleSheet()
        self.addCleanup(self.app.setStyleSheet, old_stylesheet)
        for theme_name, stylesheet in THEMES.items():
            self.app.setStyleSheet(stylesheet)
            row = ModItemWidget(ModInfo("test", "Example", ModType.TEXTURE_PACK, "/tmp/example"))
            row.resize(700, 160)
            row.show()
            self.app.processEvents()
            try:
                button = row._priority_handle
                option = QStyleOptionButton()
                option.initFrom(button)
                option.text = button.text()
                rect = button.style().subElementRect(
                    QStyle.SubElement.SE_PushButtonContents, option, button,
                )
                with self.subTest(theme=theme_name):
                    self.assertGreaterEqual(
                        rect.width(), button.fontMetrics().horizontalAdvance(button.text())
                    )
            finally:
                row.close()

    def test_short_main_window_can_scroll_and_focus_every_navigation_button(self):
        from PyQt6.QtCore import QPoint, Qt, pyqtSignal
        from PyQt6.QtTest import QTest
        from PyQt6.QtWidgets import QWidget
        from src.models.mod import AppConfig
        from src.ui.theme import DARK_THEME

        main_window = importlib.import_module("src.ui.main_window")

        class Panel(QWidget):
            action_requested = pyqtSignal(str)
            mod_installed = pyqtSignal()
            browse_game = pyqtSignal(str)
            manage_game_patches = pyqtSignal(object)
            navigate_to_author_type = pyqtSignal(str, object)
            settings_saved = pyqtSignal()
            rerun_wizard = pyqtSignal()
            status_message = pyqtSignal(str)

            def __init__(self, *args, **kwargs):
                super().__init__()

            def set_db(self, db):
                pass

        names = (
            "DashboardPanel", "BrowsePanel", "LibraryPanel", "DownloadsPanel",
            "ModPanel", "MemoryCardPanel", "SettingsPanel",
        )
        old_stylesheet = self.app.styleSheet()
        self.addCleanup(self.app.setStyleSheet, old_stylesheet)
        self.app.setStyleSheet(DARK_THEME)
        with patch.multiple(main_window, **{name: Panel for name in names}), \
             patch.object(main_window, "ModDatabase"), \
             patch.object(main_window.MainWindow, "_check_first_run"), \
             patch.object(main_window.MainWindow, "_maybe_start_update_checker"), \
             patch.object(main_window.MainWindow, "_activate_nav") as activate, \
             patch(
                 "src.core.deployment_transaction.list_deployment_transactions",
                 return_value=([{"status": "in_progress"}], ""),
             ):
            window = main_window.MainWindow(AppConfig())
            self.addCleanup(window.close)
            self.assertIn("1 deployment transaction", window._status_bar.currentMessage())
            window.setMinimumSize(400, 200)
            window.resize(400, 240)
            window.show()
            window.activateWindow()
            self.app.processEvents()

            scroll = window._sidebar_scroll
            self.assertTrue(window._compact_navigation)
            self.assertGreater(scroll.verticalScrollBar().maximum(), 0)
            self.assertEqual(scroll.horizontalScrollBar().maximum(), 0)
            for index, button in enumerate(window._nav_buttons):
                with self.subTest(button=button.accessibleName()):
                    self.assertIn(
                        f"Navigation item {index + 1} of {len(window._nav_buttons)}",
                        button.accessibleDescription(),
                    )
                    if index == 0:
                        button.setFocus(Qt.FocusReason.TabFocusReason)
                    else:
                        QTest.keyClick(self.app.focusWidget(), Qt.Key.Key_Tab)
                    self.app.processEvents()
                    self.assertTrue(button.hasFocus())
                    position = button.mapTo(scroll.viewport(), QPoint(0, 0))
                    self.assertGreaterEqual(position.y(), 0)
                    self.assertLessEqual(position.y() + button.height(), scroll.viewport().height())
                    QTest.mouseClick(button, Qt.MouseButton.LeftButton)
                    activate.assert_called_with(index)

            window.resize(1100, 800)
            self.app.processEvents()
            self.assertFalse(window._compact_navigation)
            self.assertEqual(scroll.verticalScrollBar().maximum(), 0)


if __name__ == "__main__":
    unittest.main()
