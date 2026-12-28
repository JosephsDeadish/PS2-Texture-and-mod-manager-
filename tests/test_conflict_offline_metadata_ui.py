"""Interaction tests for scoped offline conflict metadata."""

import json
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from PyQt6.QtCore import Qt
from PyQt6.QtTest import QTest
from PyQt6.QtWidgets import QApplication

from src.core.portable_manifest import PortableManifest
from src.models.mod import ConflictInfo, ModInfo, ModType
from src.ui.widgets import ConflictDialog, _metadata_path_identity


IDENTIFIER = "12345678-1234567890abcdef-12345678"
FILENAME = f"{IDENTIFIER}.png"
PATH = f"SLUS-12345/replacements/objects/{FILENAME}"


class _DB:
    def __init__(self):
        self.mods = {
            key: ModInfo(key, key, ModType.TEXTURE_PACK, f"/packs/{key}",
                         enabled=True, priority=priority)
            for key, priority in (("a", 3), ("b", 1), ("c", 2))
        }

    def get(self, key):
        return self.mods.get(key)


def _texture(id_, serial, identifier=IDENTIFIER, **extra):
    return {"id": id_, "game_serial": serial, "pcsx2_identifier": identifier,
            "pcsx2_identifier_explicit": True, "file_name": FILENAME, **extra}


class ConflictOfflineMetadataTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.path = Path(self.directory.name) / "manifest.json"
        self.manifest = {
            "manifest_version": 1,
            "source_catalog_id": "Local catalogue",
            "textures": [
                _texture("first", "SLUS-12345", description="Granite doorway",
                         executable_crc="11111111", related=[{"id": "other", "relation": "detail"}]),
                _texture("second", "SLUS-12345", description="Alternate revision",
                         executable_crc="22222222"),
                _texture("other", "SLUS-54321", description="Different game secret"),
                _texture("inferred", "SLUS-12345", identifier="not-a-pcsx2-id.png",
                         pcsx2_identifier_explicit=False, description="Inferred secret"),
            ],
            "entities": [{"id": "entity", "name": "Ancient gate"}],
            "roles": [{"id": "role", "name": "Architecture"}],
            "texture_entity_associations": [
                {"texture_id": "first", "entity_id": "entity", "role_id": "role"}
            ],
        }
        self.path.write_text(json.dumps(self.manifest), encoding="utf-8")
        self.db = _DB()
        conflicts = [
            ConflictInfo("a", "b", [PATH, "SLUS-12345/replacements/not-a-pcsx2-id.png"]),
            ConflictInfo("a", "c", [f"SLUS-99999/replacements/{FILENAME}"]),
        ]
        self.dialog = ConflictDialog(conflicts, self.db, manager=object())
        self.dialog.show()
        self.app.processEvents()

    def tearDown(self):
        self.dialog.close()
        self.wait_until(lambda: self.dialog._metadata_worker is None)
        self.dialog.deleteLater()
        self.app.processEvents()
        self.directory.cleanup()

    def wait_until(self, predicate):
        deadline = time.monotonic() + 5
        while not predicate() and time.monotonic() < deadline:
            QTest.qWait(10)
        self.assertTrue(predicate())

    def load_through_button(self):
        with patch("src.ui.widgets.QFileDialog.getOpenFileName", return_value=(str(self.path), "")):
            QTest.mouseClick(self.dialog._metadata_load, Qt.MouseButton.LeftButton)
        self.wait_until(lambda: self.dialog._metadata_worker is None)

    def test_import_search_provenance_ambiguity_and_unknowns(self):
        self.load_through_button()
        self.assertIn("Local catalogue", self.dialog._metadata_status.text())
        details = self.dialog._details.toPlainText()
        for expected in ("AMBIGUOUS", "Granite doorway", "Alternate revision", "11111111",
                         "Ancient gate", "Architecture", "Local catalogue",
                         "Unknown or unsupported paths: 1", "not verified"):
            self.assertIn(expected, details)
        self.assertNotIn("Inferred secret", details)
        self.assertNotIn("Different game secret", details)
        self.assertEqual(self.db.get("a").priority, 3)
        QTest.keyClicks(self.dialog._search, "Ancient gate")
        self.wait_until(lambda: self.dialog._pair_list.count() == 1)
        self.assertIn("a ↔ b", self.dialog._pair_list.item(0).text())
        self.dialog._search.clear()
        self.dialog._apply_filters()
        self.dialog._pair_list.setCurrentRow(1)
        self.assertIn("Unknown or unsupported paths: 1", self.dialog._details.toPlainText())
        self.assertNotIn("Different game secret", self.dialog._details.toPlainText())
        self.assertEqual(self.db.get("a").priority, 3)

    def test_only_canonical_path_and_complete_identifier_are_used(self):
        self.assertEqual(_metadata_path_identity(PATH), ("SLUS-12345", FILENAME, IDENTIFIER))
        for path in (
            FILENAME, f"SLUS-12345/{FILENAME}",
            f"prefix/SLUS-12345/replacements/{FILENAME}",
            f"SLUS-12345/replacements/../{FILENAME}",
            f"SLUS-12345/replacements/{IDENTIFIER}",
        ):
            with self.subTest(path=path):
                self.assertIsNone(_metadata_path_identity(path))

    def test_different_extension_is_not_attributed_and_ambiguity_is_retained(self):
        self.manifest["textures"][1]["file_name"] = IDENTIFIER + ".dds"
        self.path.write_text(json.dumps(self.manifest), encoding="utf-8")
        self.load_through_button()
        details = self.dialog._details.toPlainText()
        self.assertIn("AMBIGUOUS", details)
        self.assertIn("different or missing filenames", details)
        self.assertIn("Granite doorway", details)
        self.assertNotIn("Alternate revision", details)

    def test_failed_import_retains_prior_metadata(self):
        self.load_through_button()
        self.path.write_text("invalid json", encoding="utf-8")
        self.load_through_button()
        self.assertIn("failed", self.dialog._metadata_status.text())
        self.assertIn("Previous source remains active", self.dialog._metadata_status.text())
        self.assertIn("Granite doorway", self.dialog._details.toPlainText())

    def test_loading_does_not_block_qt_and_closed_dialog_is_safe(self):
        entered, release = threading.Event(), threading.Event()
        original = PortableManifest.load

        def delayed(path):
            entered.set()
            release.wait(5)
            return original(path)

        with patch.object(PortableManifest, "load", side_effect=delayed):
            self.dialog._load_metadata_manifest(str(self.path))
            self.wait_until(entered.is_set)
            self.assertFalse(self.dialog._metadata_load.isEnabled())
            self.dialog._search.setText("still responsive")
            self.app.processEvents()
            self.assertEqual(self.dialog._search.text(), "still responsive")
            self.dialog.close()
            release.set()
            self.wait_until(lambda: self.dialog._metadata_worker is None)


if __name__ == "__main__":
    unittest.main()
