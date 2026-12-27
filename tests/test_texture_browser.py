"""Real-Qt interaction tests for installed texture-pack browsing."""

import tempfile
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from PyQt6.QtCore import QPoint, QPointF, Qt
from PyQt6.QtGui import QColor, QImage, QWheelEvent
from PyQt6.QtTest import QSignalSpy, QTest
from PyQt6.QtWidgets import QApplication, QMessageBox, QPushButton

from src.models.mod import ModType
from src.ui.texture_browser import TexturePackBrowserDialog
from src.ui.widgets import ModDetailsDialog


class TextureBrowserQtTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    @staticmethod
    def _write_png(path, color, width=32, height=20):
        image = QImage(width, height, QImage.Format.Format_ARGB32)
        image.fill(QColor(color))
        if not image.save(str(path), "PNG"):
            raise AssertionError(f"Could not write test image {path}")

    def _wait_until(self, predicate, timeout=3.0):
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            self.app.processEvents()
            if predicate():
                return True
            QTest.qWait(15)
        return bool(predicate())

    def test_browser_search_views_metadata_original_and_conflict_status(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            pack = root / "pack"
            pack.mkdir()
            self._write_png(pack / "texture-a.png", "red")
            self._write_png(pack / "texture-b.png", "blue", width=16, height=16)
            alternate = root / "alternate.png"
            self._write_png(alternate, "yellow")
            (pack / "readme.txt").write_text("not a texture", encoding="utf-8")
            dumps = root / "pcsx2" / "SLUS-20062" / "dumps"
            dumps.mkdir(parents=True)
            self._write_png(dumps / "texture-a.png", "green")
            mod = SimpleNamespace(
                id="pack-a", name="HD Pack", path=str(pack),
                game_id="SLUS-20062", mod_type=ModType.TEXTURE_PACK,
            )
            config = SimpleNamespace(textures_path=str(root / "pcsx2"))
            conflicts = {
                "texture-a.png": [
                    ("pack-a", "HD Pack", 10, str(pack / "texture-a.png")),
                    ("pack-b", "Alternate Pack", 1, str(alternate)),
                ],
            }
            dialog = TexturePackBrowserDialog(mod, config, conflicts)
            dialog.show()
            try:
                self.assertTrue(self._wait_until(lambda: len(dialog._records) == 2))
                self.assertEqual(dialog._gallery.count(), 2)

                dialog._gallery.setCurrentRow(0)
                self.assertTrue(self._wait_until(
                    lambda: (str(pack / "texture-a.png") in dialog._cache)
                    and (str(dumps / "texture-a.png") in dialog._cache)
                ))
                self.assertIn("32 × 20", dialog._metadata.text())
                self.assertIn("PNG", dialog._metadata.text())
                self.assertIn("Priority leader", dialog._conflict_label.text())
                self.assertTrue(dialog._original.pixmap())
                dialog._comparison.setCurrentIndex(1)
                self.assertTrue(self._wait_until(lambda: str(alternate) in dialog._cache))
                self.assertEqual(dialog._comparison.currentData(), str(alternate))

                preview = dialog._replacement
                wheel = QWheelEvent(
                    QPointF(20, 20), QPointF(20, 20), QPoint(), QPoint(0, 120),
                    Qt.MouseButton.NoButton, Qt.KeyboardModifier.NoModifier,
                    Qt.ScrollPhase.NoScrollPhase, False,
                )
                QApplication.sendEvent(preview, wheel)
                self.assertGreater(preview._zoom, 1)
                QTest.mouseDClick(preview, Qt.MouseButton.LeftButton)
                self.assertEqual(preview._zoom, 1)

                dialog._view.setCurrentIndex(1)
                self.assertEqual(dialog._stack.currentIndex(), 1)
                self.assertEqual(dialog._table.item(0, 5).text(), "Priority leader")
                dialog._page_size = 1
                dialog._apply_filter()
                self.assertEqual(dialog._table.rowCount(), 1)
                dialog._next_page.click()
                self.assertEqual(dialog._page, 1)
                self.assertEqual(dialog._page_status.text(), "Page 2 of 2")
                dialog._previous_page.click()
                self.assertEqual(dialog._page, 0)
                dialog._search.setText("texture-b")
                self.assertTrue(self._wait_until(
                    lambda: dialog._table.rowCount() == 1
                    and dialog._table.item(0, 0).text() == "texture-b.png"
                ))
                self.assertEqual(dialog._table.rowCount(), 1)
                self.assertEqual(dialog._table.item(0, 0).text(), "texture-b.png")
                dialog._size.setValue(192)
                self.assertEqual(dialog._gallery.iconSize().width(), 192)
            finally:
                dialog.close()

    def test_mod_details_opens_browser_through_existing_action(self):
        mod = SimpleNamespace(
            id="pack-a", name="Pack", author="Creator", version="1",
            game_id="", description="", files=[], source_url="", path="/tmp/pack",
            mod_type=ModType.TEXTURE_PACK,
        )
        dialog = ModDetailsDialog(mod)
        spy = QSignalSpy(dialog.browse_textures_requested)
        button = next(
            button for button in dialog.findChildren(QPushButton)
            if button.text() == "Browse Textures"
        )
        button.click()
        self.assertEqual(len(spy), 1)
        self.assertEqual(spy[0], ["pack-a"])
        self.assertEqual(dialog.result(), dialog.DialogCode.Accepted)

    def test_unreadable_images_are_marked_instead_of_staying_in_loading_state(self):
        with tempfile.TemporaryDirectory() as temp:
            pack = Path(temp)
            (pack / "broken.png").write_bytes(b"not an image")
            mod = SimpleNamespace(
                id="pack-a", name="Pack", path=str(pack),
                game_id="", mod_type=ModType.TEXTURE_PACK,
            )
            dialog = TexturePackBrowserDialog(mod)
            try:
                dialog.show()
                self.assertTrue(self._wait_until(lambda: dialog._gallery.count() == 1))
                dialog._gallery.setCurrentRow(0)
                self.assertTrue(self._wait_until(
                    lambda: str(pack / "broken.png") in dialog._failed_paths
                ))
                self.assertEqual(dialog._replacement.text(), "Preview unavailable")
                self.assertEqual(dialog._table.item(0, 2).text(), "Unreadable")
            finally:
                dialog.close()

    def test_texture_panel_passes_prioritized_conflicts_to_browser(self):
        from src.ui.mod_panel import ModPanel

        primary = SimpleNamespace(
            id="pack-a", name="Pack A", path="/tmp/a", priority=2,
            mod_type=ModType.TEXTURE_PACK,
        )
        secondary = SimpleNamespace(
            id="pack-b", name="Pack B", path="/tmp/b", priority=1,
            mod_type=ModType.TEXTURE_PACK,
        )

        class Database:
            def get(self, mod_id):
                return {"pack-a": primary, "pack-b": secondary}.get(mod_id)

            def by_type(self, _mod_type):
                return [primary, secondary]

        class Manager:
            def detect_conflicts(self, _mod_type):
                return [SimpleNamespace(
                    mod_a_id="pack-a", mod_b_id="pack-b",
                    conflicting_files=["SLUS-20062/replacements/texture-a.png"],
                )]

        panel = SimpleNamespace(
            db=Database(), manager=Manager(), config=object(),
        )
        with patch("src.ui.texture_browser.TexturePackBrowserDialog") as browser:
            ModPanel._browse_textures(panel, "pack-a")
        browser.assert_called_once_with(
            primary,
            panel.config,
            {"SLUS-20062/replacements/texture-a.png": [
                ("pack-a", "Pack A", 2, str(Path("/tmp/a") / "SLUS-20062/replacements/texture-a.png")),
                ("pack-b", "Pack B", 1, str(Path("/tmp/b") / "SLUS-20062/replacements/texture-a.png")),
            ]},
            panel,
            manager=panel.manager,
        )
        browser.return_value.exec.assert_called_once()

    def test_conflict_keys_distinguish_relative_paths_and_multiple_providers(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            (root / "game-a").mkdir()
            (root / "game-b").mkdir()
            self._write_png(root / "game-a" / "same.png", "red")
            self._write_png(root / "game-b" / "same.png", "blue")
            mod = SimpleNamespace(id="b", name="B", path=str(root), game_id="")
            conflicts = {"game-a/same.png": [
                ("a", "Pack A", 5, "/tmp/a.png"),
                ("b", "Pack B", 2, str(root / "game-a" / "same.png")),
                ("c", "Pack C", 1, "/tmp/c.png"),
            ]}
            dialog = TexturePackBrowserDialog(mod, conflicts=conflicts)
            dialog.show()
            try:
                self.assertTrue(self._wait_until(lambda: len(dialog._records) == 2))
                first, second = dialog._records
                self.assertEqual(dialog._conflict_table_label(first), "Lower priority")
                self.assertIn("3 enabled providers", dialog._conflict_status(first))
                self.assertEqual(dialog._conflict_table_label(second), "—")
                dialog._gallery.setCurrentRow(0)
                self.assertEqual(dialog._comparison.count(), 3)
                dialog.manager = SimpleNamespace(
                    get_texture_winner=lambda key: (
                        "removed-provider" if key.startswith("game-a") else "pack-b"
                    ),
                    db=SimpleNamespace(get=lambda provider_id: (
                        SimpleNamespace(
                            id="pack-b", name="Pack B", path=str(root), enabled=True,
                            discovered=False, author="Creator",
                        ) if provider_id == "pack-b" else None
                    )),
                    _texture_source=lambda provider, key: (
                        Path(provider.path) / key
                        if (Path(provider.path) / key).is_file() else None
                    ),
                )
                self.assertIn("Unresolved manual preference", dialog._conflict_status(first))
                self.assertIn("Manual preference: Pack B", dialog._conflict_status(second))
                self.assertEqual(dialog._conflict_table_label(second), "Manual preference")
            finally:
                dialog.close()

    def test_comparison_action_applies_selected_provider_through_manager(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            current_root = root / "current"
            alternate_root = root / "alternate"
            current_root.mkdir()
            alternate_root.mkdir()
            self._write_png(current_root / "shared.png", "red")
            self._write_png(alternate_root / "shared.png", "blue")
            self._write_png(current_root / "shared-too.png", "red")
            self._write_png(alternate_root / "shared-too.png", "blue")
            current = SimpleNamespace(
                id="current", name="Current", path=str(current_root),
                game_id="", mod_type=ModType.TEXTURE_PACK,
            )
            alternate = SimpleNamespace(
                id="alternate", name="Alternate", path=str(alternate_root),
                enabled=True, mod_type=ModType.TEXTURE_PACK,
            )

            class Database:
                def get(self, mod_id):
                    return {"current": current, "alternate": alternate}.get(mod_id)

            class Manager:
                db = Database()
                choices = {}

                def get_texture_winner(self, key):
                    return self.choices.get(key)

                def _texture_source(self, provider, key):
                    path = Path(provider.path) / key
                    return path if path.is_file() else None

                def set_texture_winners(self, choices, _config):
                    self.choices.update(choices)
                    return 1, []

            manager = Manager()
            dialog = TexturePackBrowserDialog(
                current, conflicts={
                    key: [
                        ("current", "Current", 1, str(current_root / key)),
                        ("alternate", "Alternate", 0, str(alternate_root / key)),
                    ]
                    for key in ("shared.png", "shared-too.png")
                }, manager=manager,
            )
            dialog.show()
            try:
                self.assertTrue(self._wait_until(lambda: len(dialog._records) == 2))
                dialog._gallery.setCurrentRow(0)
                dialog._gallery.item(1).setSelected(True)
                dialog._comparison.setCurrentIndex(1)
                with patch("PyQt6.QtWidgets.QMessageBox.question", return_value=
                           QMessageBox.StandardButton.Yes), \
                     patch("PyQt6.QtWidgets.QMessageBox.information"):
                    dialog._choose_winner.click()
                self.assertEqual(
                    manager.choices,
                    {"shared.png": "alternate", "shared-too.png": "alternate"},
                )
                self.assertIn("Manual preference: Alternate", dialog._conflict_label.text())
            finally:
                dialog.close()


if __name__ == "__main__":
    unittest.main()
