"""Real Qt acceptance checks for the opt-in compact memory card workspace."""

import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PyQt6.QtCore import Qt
from PyQt6.QtTest import QTest
from PyQt6.QtWidgets import QApplication, QHBoxLayout, QPushButton, QWidget
from mymc_py.builder import build_card

from src.models.mod import AppConfig
from src.ui.memcard_workspace_layout import install_memcard_workspace_layout
from tests.test_memcard_psu_ui import _load_real_memcard_panel


class MemoryCardWorkspaceLayoutTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])
        cls.module = _load_real_memcard_panel(cls)

    def setUp(self):
        work = tempfile.TemporaryDirectory(dir=os.getcwd())
        self.addCleanup(work.cleanup)
        self.root = Path(work.name)
        for patcher in (
            patch.object(self.module, "save_config"),
            patch("src.core.pcsx2_layout.find_pcsx2_config_dirs", return_value=[]),
        ):
            patcher.start()
            self.addCleanup(patcher.stop)
        # Exercise installation explicitly even if the owning agent has already
        # enabled the constructor hook in the shared checkout.
        with patch("src.ui.memcard_workspace_layout.install_memcard_workspace_layout"):
            self.panel = self.module.MemoryCardPanel(
                AppConfig(memcards_path=str(self.root))
            )
        self.addCleanup(self.panel.deleteLater)
        self.addCleanup(self.panel.close)

    def populate(self):
        for name in ("SAVE-ONE", "SAVE-TWO"):
            save = self.root / "saves" / name
            save.mkdir(parents=True)
            (save / "DATA").write_bytes(b"actual save data")
        card = self.root / "test.ps2"
        build_card(str(self.root / "saves"), str(card), size_mb=8)
        self.panel._current_card = str(card)
        self.panel._load_saves()
        self.panel._saves_list.setCurrentRow(0)

    def show(self, width=900, height=640):
        self.panel.resize(width, height)
        self.panel.show()
        self.app.processEvents()

    def test_compact_and_large_sizes_keep_browser_and_actions_in_view(self):
        self.populate()
        self.show()
        original_scroll = self.panel._right_scroll.verticalScrollBar().maximum()
        self.panel.hide()
        workspace = install_memcard_workspace_layout(self.panel)
        self.assertGreater(original_scroll, 0)
        for width, height in ((900, 640), (1440, 900)):
            with self.subTest(size=(width, height)):
                self.show(width, height)
                self.assertEqual(self.panel.size().width(), width)
                self.assertEqual(self.panel.size().height(), height)
                self.assertEqual(self.panel._right_scroll.verticalScrollBar().maximum(), 0)
                self.assertGreater(self.panel._saves_list.height(), 100)
                self.assertTrue(self.panel._saves_list.isVisible())
                self.assertTrue(workspace.selector.isVisible())
                self.assertTrue(self.panel._export_folder_btn.isVisible())
                self.assertTrue(self.panel._backup_btn.isVisible())
                self.assertEqual(workspace.pages["Selected save"].verticalScrollBar().maximum(), 0)
                for name, page in workspace.pages.items():
                    workspace.selector.setCurrentText(name)
                    self.app.processEvents()
                    for button in page.widget().findChildren(QPushButton):
                        page.ensureWidgetVisible(button)
                        self.app.processEvents()
                        rect = button.rect()
                        rect.moveTopLeft(button.mapTo(page.viewport(), rect.topLeft()))
                        self.assertTrue(page.viewport().rect().intersects(rect), button.text())
                workspace.selector.setCurrentIndex(0)

    def test_optional_batch_actions_are_classified_without_required_attributes(self):
        expected = {}
        for operation, category in (
            ("import", "Import saves"),
            ("restore", "Selected save"),
            ("convert", "Packages / conversion"),
        ):
            button = QPushButton("Batch " + operation, self.panel)
            setattr(self.panel, "_batch_" + operation + "_layout_test_btn", button)
            self.panel._right_scroll.widget().layout().addWidget(button)
            expected[category] = button
        workspace = install_memcard_workspace_layout(self.panel)
        for category, button in expected.items():
            self.assertTrue(workspace.pages[category].widget().isAncestorOf(button))

    def test_original_widget_identity_theme_state_and_connected_operation_survive(self):
        self.populate()
        self.panel.setStyleSheet("QPushButton#primary_btn { color: #abcdef; }")
        original = {
            name: (widget, widget.text(), widget.objectName(),
                   widget.toolTip(), widget.isEnabled(), widget.styleSheet())
            for name, widget in vars(self.panel).items()
            if isinstance(widget, QPushButton)
        }
        selected = self.panel._selected_save().dir_name
        with patch.object(self.module, "save_config") as save_config:
            workspace = install_memcard_workspace_layout(self.panel)
        save_config.assert_not_called()
        self.show()
        for name, expected in original.items():
            widget = getattr(self.panel, name)
            self.assertIs(widget, expected[0])
            self.assertEqual(
                (widget.text(), widget.objectName(), widget.toolTip(),
                 widget.isEnabled(), widget.styleSheet()), expected[1:],
                name,
            )
        self.panel._copy_id_btn.click()
        self.assertEqual(self.app.clipboard().text(), selected)
        self.assertEqual(self.panel.styleSheet(),
                         "QPushButton#primary_btn { color: #abcdef; }")
        self.assertIs(install_memcard_workspace_layout(self.panel), workspace)

    def test_generic_extra_actions_remain_reachable_and_keep_signals(self):
        nested = QHBoxLayout()
        extras = []
        calls = []
        for name in ("_batch_import_btn", "_batch_restore_btn", "_batch_convert_btn",
                     "_future_operation_btn"):
            button = QPushButton(name, self.panel)
            button.setObjectName(name)
            button.setToolTip("Original contextual explanation")
            button.clicked.connect(lambda checked=False, name=name: calls.append(name))
            # Use a different attribute to avoid replacing real batch controls
            # while another agent is integrating them.
            setattr(self.panel, "_layout_test" + name, button)
            nested.addWidget(button)
            extras.append(button)
        extras[-1].setEnabled(False)
        self.panel._right_scroll.widget().layout().addLayout(nested)
        workspace = install_memcard_workspace_layout(self.panel)
        self.show()
        workspace.selector.setCurrentText("Notes / more")
        self.app.processEvents()
        page = workspace.pages["Notes / more"]
        for button in extras:
            self.assertTrue(page.widget().isAncestorOf(button))
            self.assertEqual(button.toolTip(), "Original contextual explanation")
            page.ensureWidgetVisible(button)
            self.app.processEvents()
            self.assertTrue(button.isVisible())
            button.click()
        self.assertEqual(calls, [button.objectName() for button in extras[:-1]])
        self.assertFalse(extras[-1].isEnabled())
        for attribute, category in (
            ("_batch_import_btn", "Import saves"),
            ("_batch_restore_btn", "Selected save"),
            ("_batch_convert_btn", "Packages / conversion"),
        ):
            button = getattr(self.panel, attribute, None)
            if button is not None:
                self.assertTrue(workspace.pages[category].widget().isAncestorOf(button))

    def test_category_keyboard_navigation_preserves_search_and_multiselection(self):
        self.populate()
        workspace = install_memcard_workspace_layout(self.panel)
        self.show()
        self.panel._saves_list.selectAll()
        selected = [item.text() for item in self.panel._saves_list.selectedItems()]
        self.assertEqual(len(selected), 2)
        self.assertFalse(self.panel._copy_id_btn.isEnabled())
        workspace.selector.setFocus()
        QTest.keyClick(workspace.selector, Qt.Key.Key_Down)
        self.assertEqual(workspace.selector.currentIndex(), 1)
        self.assertEqual([item.text() for item in self.panel._saves_list.selectedItems()],
                         selected)
        self.panel._search_edit.setText("no matching saves")
        self.panel._filter_timer.stop()
        self.panel._on_save_filter_changed()
        workspace.selector.setCurrentText("Import saves")
        self.assertEqual(self.panel._search_edit.text(), "no matching saves")
        self.assertTrue(self.panel._saves_empty_state.isVisible())
        self.assertFalse(self.panel._saves_list.isVisible())
        self.assertTrue(self.panel._import_folder_btn.isEnabled())

    def test_long_card_details_scroll_without_hiding_card_operations(self):
        workspace = install_memcard_workspace_layout(self.panel)
        self.panel._info_lbl.setText("Very long card diagnostic\n" * 200)
        self.show()
        self.assertGreater(workspace.details_scroll.verticalScrollBar().maximum(), 0)
        self.assertTrue(self.panel._backup_btn.isVisible())
        self.assertTrue(self.panel._restore_card_btn.isVisible())
        self.assertEqual(self.panel._right_scroll.verticalScrollBar().maximum(), 0)
        self.assertTrue(self.panel._saves_empty_state.isVisible())
        self.assertFalse(self.panel._export_folder_btn.isEnabled())

    def test_incompatible_panel_fails_without_changing_layout(self):
        invalid = QWidget()
        self.addCleanup(invalid.deleteLater)
        with self.assertRaises(ValueError):
            install_memcard_workspace_layout(invalid)
        original_count = self.panel._right_scroll.widget().layout().count()
        button = self.panel._export_folder_btn
        self.panel._export_folder_btn = None
        with self.assertRaises(ValueError):
            install_memcard_workspace_layout(self.panel)
        self.panel._export_folder_btn = button
        self.assertEqual(self.panel._right_scroll.widget().layout().count(), original_count)


if __name__ == "__main__":
    unittest.main()
