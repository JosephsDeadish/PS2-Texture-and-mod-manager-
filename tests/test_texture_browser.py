"""Real-Qt interaction tests for installed texture-pack browsing."""

import tempfile
import time
import unittest
from pathlib import Path
from types import SimpleNamespace

from PyQt6.QtGui import QColor, QImage
from PyQt6.QtTest import QSignalSpy, QTest
from PyQt6.QtWidgets import QApplication, QPushButton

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
                "texture-a.png": [("pack-a", "HD Pack", "pack-b", "Alternate Pack")],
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
                self.assertIn("wins over Alternate Pack", dialog._conflict_label.text())
                self.assertTrue(dialog._original.pixmap())

                dialog._view.setCurrentIndex(1)
                self.assertEqual(dialog._stack.currentIndex(), 1)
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


if __name__ == "__main__":
    unittest.main()
