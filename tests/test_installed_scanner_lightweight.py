"""Offscreen checks for on-demand unmanaged-content discovery."""

import os
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PyQt6.QtWidgets import QApplication, QWidget

from src.core import installed_scanner
from src.models.mod import AppConfig, ModType
from src.ui import widgets


class InstalledScannerLightweightTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.root = Path(self.directory.name).resolve()
        self.textures = self.root / "textures"
        self.pnach = self.root / "cheats"
        self.pnach.mkdir()

    def _pack(self, serial, names):
        pack = self.textures / serial / "replacements"
        pack.mkdir(parents=True)
        for name in names:
            (pack / name).write_bytes(b"texture data")
        return pack

    def test_lightweight_discovery_preserves_exclusions_matches_and_sizes(self):
        pack = self._pack("SLUS-00001", ("owned.png", "new.png", "extra.png"))
        tracked_pack = self._pack("SLUS-00002", ("tracked.png",))
        fully_deployed = self._pack("SLUS-00003", ("owned.png",))
        patch_file = self.pnach / "1234ABCD.pnach"
        patch_file.write_bytes(b"1234567")
        tracked_patch = self.pnach / "ABCDEF12.pnach"
        tracked_patch.write_bytes(b"tracked")
        parent = QWidget()
        parent.db = SimpleNamespace(all=lambda: [
            SimpleNamespace(discovered=True, path=str(tracked_pack), deployed_files={}),
            SimpleNamespace(discovered=False, path="unused", deployed_files={
                str(pack / "owned.png"): {},
                str(fully_deployed / "owned.png"): {},
                str(tracked_patch): {},
            }),
        ])
        self.addCleanup(parent.close)
        config = AppConfig(textures_path=str(self.textures), pnach_path=str(self.pnach))
        catalogue = [{
            "id": "match", "name": "Matching pack", "game": "Example",
            "game_serial": "SLUS-00001", "author": "Author",
            "type": ModType.TEXTURE_PACK,
        }]
        with patch.object(installed_scanner, "scan_all", wraps=installed_scanner.scan_all) as scan, \
             patch("src.core.texture_scanner._dir_size_and_count", side_effect=AssertionError("full walk")), \
             patch("src.core.catalogue_loader.CATALOGUE", catalogue):
            dialog = widgets.InstalledScannerDialog(config, parent)
            self.addCleanup(dialog.close)
            self.assertTrue(scan.call_args.kwargs["lightweight"])
            self.assertEqual(len(dialog._items), 2)
            texture_row = next(i for i, item in enumerate(dialog._items)
                               if item.item_type == ModType.TEXTURE_PACK)
            patch_row = next(i for i, item in enumerate(dialog._items)
                             if item.item_type == ModType.PNACH)
            self.assertEqual(dialog._items[texture_row].path, pack)
            self.assertNotEqual(dialog._items[texture_row].unmanaged_file, pack / "owned.png")
            dialog._list_widget.setCurrentRow(texture_row)
            self.assertIn("Size: Not calculated  |  Files: Not calculated",
                          dialog._detail_label.text())
            self.assertIn("Matching pack", dialog._match_list.item(0).text())
            with patch.object(widgets, "CustomCardDialog") as card:
                dialog._on_create_card()
                self.assertEqual(card.call_args.kwargs["prefill"]["size_label"], "")
            dialog._list_widget.setCurrentRow(patch_row)
            self.assertIn("Size: 7 B  |  Files: 1", dialog._detail_label.text())
            with patch.object(widgets, "CustomCardDialog") as card:
                dialog._on_create_card()
                self.assertEqual(card.call_args.kwargs["prefill"]["size_label"], "7 B")

            # A rescan still excludes tracked files, clears the selection and
            # does not leave an old card action enabled for an empty result.
            parent.db.all = lambda: [
                SimpleNamespace(discovered=True, path=str(pack), deployed_files={
                    str(patch_file): {},
                    str(fully_deployed / "owned.png"): {},
                    str(tracked_patch): {},
                }),
                SimpleNamespace(discovered=True, path=str(tracked_pack), deployed_files={}),
            ]
            dialog._run_scan()
            self.assertEqual(dialog._items, [])
            self.assertFalse(dialog._create_btn.isEnabled())
            self.assertIn("No unmanaged content", dialog._detail_label.text())

    def test_zero_byte_single_file_is_still_a_known_size(self):
        (self.pnach / "1234ABCD.pnach").write_bytes(b"")
        dialog = widgets.InstalledScannerDialog(AppConfig(pnach_path=str(self.pnach)))
        self.addCleanup(dialog.close)
        dialog._list_widget.setCurrentRow(0)
        self.assertIn("Size: 0 B  |  Files: 1", dialog._detail_label.text())
        with patch.object(widgets, "CustomCardDialog") as card:
            dialog._on_create_card()
            self.assertEqual(card.call_args.kwargs["prefill"]["size_label"], "0 B")

    def test_partial_warning_survives_selection_and_clears_after_rescan(self):
        (self.pnach / "1234ABCD.pnach").write_bytes(b"patch")
        missing = self.root / "missing-textures"
        dialog = widgets.InstalledScannerDialog(
            AppConfig(textures_path=str(missing), pnach_path=str(self.pnach))
        )
        self.addCleanup(dialog.close)
        self.assertEqual(len(dialog._items), 1)
        self.assertFalse(dialog._scan_warning.isHidden())
        self.assertIn("Scan incomplete", dialog._scan_warning.text())
        self.assertIn("texture packs", dialog._scan_warning.text())
        self.assertIn("does not exist", dialog._scan_warning.text())
        dialog._list_widget.setCurrentRow(0)
        self.assertIn("1234ABCD.pnach", dialog._detail_label.text())
        self.assertFalse(dialog._scan_warning.isHidden())
        self.assertIn("Scan incomplete", dialog._scan_warning.text())
        missing.mkdir()
        dialog._run_scan()
        self.assertTrue(dialog._scan_warning.isHidden())
        self.assertEqual(len(dialog._items), 1)

    def test_empty_partial_scan_never_claims_success(self):
        dialog = widgets.InstalledScannerDialog(
            AppConfig(pnach_path=str(self.root / "missing"))
        )
        self.addCleanup(dialog.close)
        self.assertIn("Scan incomplete", dialog._scan_warning.text())
        self.assertNotIn("✅", dialog._detail_label.text())
        self.assertIn("accessible locations", dialog._detail_label.text())

    def test_empty_success_has_no_warning(self):
        dialog = widgets.InstalledScannerDialog(AppConfig(pnach_path=str(self.pnach)))
        self.addCleanup(dialog.close)
        self.assertTrue(dialog._scan_warning.isHidden())
        self.assertIn("✅ No unmanaged content", dialog._detail_label.text())


if __name__ == "__main__":
    unittest.main()
