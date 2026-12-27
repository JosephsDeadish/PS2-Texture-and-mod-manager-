"""Real-Qt interaction tests for installed texture-pack browsing."""

import json
import tempfile
import threading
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
from src.ui.texture_browser import (
    TexturePackBrowserDialog, _TextureTask, texture_provider_map,
    texture_provider_map_for_mods,
)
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

    def test_texture_provider_map_filters_and_orders_conflicts(self):
        mods = [
            SimpleNamespace(id="a", name="A", path="a", priority=2),
            SimpleNamespace(id="b", name="B", path="b", priority=2),
            SimpleNamespace(id="c", name="C", path="c", priority=5),
            SimpleNamespace(id="d", name="D", path="d", priority=9, discovered=True),
            SimpleNamespace(id="e", name="E", path="e", priority=9, author="Existing Installation"),
        ]
        db = SimpleNamespace(by_type=lambda _type: mods)
        manager = SimpleNamespace(detect_conflicts=lambda _type: [
            SimpleNamespace(mod_a_id="a", mod_b_id=other,
                            conflicting_files=["folder/shared.png", "../bad.png", "/bad.png"])
            for other in ("b", "c", "d", "e")
        ] + [SimpleNamespace(mod_a_id="b", mod_b_id="c", conflicting_files=["ignored.png"])])
        self.assertEqual(texture_provider_map(db, manager, "a"), {
            "folder/shared.png": [
                ("c", "C", 5, "c/folder/shared.png"),
                ("a", "A", 2, "a/folder/shared.png"),
                ("b", "B", 2, "b/folder/shared.png"),
            ],
        })

    def test_game_provider_map_includes_transitive_competitors_for_relevant_targets(self):
        mods = [
            SimpleNamespace(id=mid, name=mid.upper(), path=f"/{mid}", priority=priority)
            for mid, priority in (("a", 2), ("b", 4), ("c", 1), ("x", 10), ("y", 9))
        ]
        db = SimpleNamespace(by_type=lambda _type: mods)
        manager = SimpleNamespace(detect_conflicts=lambda _type: [
            SimpleNamespace(mod_a_id="a", mod_b_id="b", conflicting_files=["shared.png"]),
            SimpleNamespace(mod_a_id="b", mod_b_id="c", conflicting_files=["shared.png"]),
            SimpleNamespace(mod_a_id="x", mod_b_id="y", conflicting_files=["unrelated.png"]),
        ])
        self.assertEqual(
            texture_provider_map_for_mods(db, manager, {"a"}),
            {"shared.png": [
                ("b", "B", 4, "/b/shared.png"),
                ("a", "A", 2, "/a/shared.png"),
                ("c", "C", 1, "/c/shared.png"),
            ]},
        )

    def test_multi_pack_scan_keeps_source_and_deployment_target_identity(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            packs = []
            for mod_id, color in (("a", "red"), ("b", "blue")):
                pack = root / mod_id
                pack.mkdir()
                self._write_png(pack / "shared.png", color)
                packs.append((mod_id, str(pack)))
            records, truncated = _TextureTask._scan(
                (
                    ("a", packs[0][1], "1234ABCD", "USA", "Rev 1"),
                    ("b", packs[1][1], "ABCD1234", "Japan", "Rev 2"),
                ),
                threading.Event(),
            )
            self.assertFalse(truncated)
            self.assertEqual(
                {(record.source_mod_id, record.conflict_key) for record in records},
                {("a", "shared.png"), ("b", "shared.png")},
            )
            self.assertEqual(
                {record.release_crc for record in records},
                {"1234ABCD", "ABCD1234"},
            )

    def test_game_browser_filters_metadata_by_each_pack_release_identity(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            packs = []
            for mod_id, crc in (("a", "1234ABCD"), ("b", "ABCD1234")):
                pack = root / mod_id
                pack.mkdir()
                self._write_png(pack / "shared.png", "red")
                packs.append(SimpleNamespace(
                    id=mod_id, name=mod_id, path=str(pack), game_id="SLUS-20062",
                    release_crc=crc, release_region="", release_revision="",
                ))
            dialog = TexturePackBrowserDialog(
                packs[0], source_mods=packs,
                metadata_provider=SimpleNamespace(find=lambda _query: ()),
            )
            self.addCleanup(dialog.close)
            from src.ui.texture_browser import _Texture
            record = _Texture(
                str(root / "a" / "shared.png"), "shared.png", 1,
                "shared.png", "a", "1234ABCD",
            )
            correct = SimpleNamespace(
                game_serial="SLUS-20062", release_crc="1234ABCD",
                release_region="", release_revision="", ambiguous=False,
            )
            other_release = SimpleNamespace(
                game_serial="SLUS-20062", release_crc="ABCD1234",
                release_region="", release_revision="", ambiguous=False,
            )
            self.assertEqual(dialog._release_crc, "")
            self.assertEqual(dialog._validated_claims([correct], record), (correct,))
            self.assertEqual(dialog._validated_claims([other_release], record), ())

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

    def test_offline_metadata_scopes_search_ambiguity_and_collection_decision(self):
        with tempfile.TemporaryDirectory(dir=".") as temp:
            root = Path(temp)
            current_root = root / "current"
            alternate_root = root / "alternate"
            current_root.mkdir()
            alternate_root.mkdir()
            for name in ("a.png", "b.png", "c.png", "d.png"):
                self._write_png(current_root / name, "red")
                self._write_png(alternate_root / name, "blue")
            current = SimpleNamespace(id="current", name="Current", path=str(current_root),
                                      game_id="SLUS-20062", release_crc="12345678", enabled=True)
            alternate = SimpleNamespace(id="alternate", name="Alternate", path=str(alternate_root),
                                        enabled=True)
            main_thread = threading.get_ident()

            def claim(**kwargs):
                values = dict(name="Hero", description="Attributed description", provenance="Curator",
                              source_reference="local:source", entity_id="hero", category="body",
                              role="diffuse", lod_family="high", relationships=("armor",),
                              game_serial="SLUS-20062", release_crc="12345678", ambiguous=False)
                values.update(kwargs)
                return SimpleNamespace(**values)

            class Provider:
                calls = []

                def find(self, query):
                    self.calls.append((query, threading.get_ident()))
                    return {
                        "a.png": [claim()],
                        "b.png": [claim(role="normal")],
                        "c.png": [claim(ambiguous=True)],
                        "d.png": [claim(game_serial="OTHER-GAME")],
                    }[query.texture_filename]

            class Manager:
                db = SimpleNamespace(get=lambda provider_id: (
                    alternate if provider_id == "alternate" else current
                ))
                choices = {"b.png": "individual"}
                calls = []
                error = False
                warnings = []

                def get_texture_winner(self, key):
                    return self.choices.get(key)

                def get_texture_winners(self):
                    return dict(self.choices)

                def _texture_source(self, provider, key):
                    path = Path(provider.path) / key
                    return path if path.is_file() else None

                def set_texture_collection_winner(self, keys, provider_id, config,
                                                  *, preserve_exceptions):
                    if self.error:
                        raise RuntimeError("Deployment failed")
                    self.calls.append((keys, provider_id, config, preserve_exceptions))
                    if all(self.choices.get(key) not in (None, provider_id) for key in keys):
                        return 0, self.warnings
                    for key in keys:
                        if key not in self.choices:
                            self.choices[key] = provider_id
                    return 1, self.warnings

            manager = Manager()
            provider = Provider()
            conflicts = {
                name: [("current", "Current", 1, str(current_root / name)),
                       ("alternate", "Alternate", 0, str(alternate_root / name))]
                for name in ("a.png", "b.png", "c.png", "d.png")
            }
            dialog = TexturePackBrowserDialog(current, conflicts=conflicts, manager=manager,
                                              metadata_provider=provider)
            dialog.show()
            try:
                self.assertTrue(self._wait_until(lambda: dialog._metadata_done))
                self.assertEqual(len(provider.calls), 4)
                self.assertTrue(all(thread != main_thread for _, thread in provider.calls))
                self.assertTrue(all(query.game_serial == "SLUS-20062" and
                                    query.release_crc == "12345678"
                                    for query, _ in provider.calls))
                dialog._search.setText("diffuse")
                self.assertTrue(self._wait_until(lambda: len(dialog._filtered_records) == 2))
                dialog._search.clear()
                dialog._search_timer.stop()
                dialog._apply_filter()
                dialog._gallery.setCurrentRow(2)
                self.assertIn("Ambiguous", dialog._claims.text())
                self.assertIn("local:source", dialog._claims.text())
                dialog._entity_scope.setCurrentIndex(1)
                self.assertEqual([r.name for r in dialog._filtered_records], ["a.png", "b.png"])
                dialog._category_scope.setCurrentIndex(1)
                dialog._lod_scope.setCurrentIndex(1)
                dialog._page_size = 1
                dialog._apply_filter()
                dialog._gallery.setCurrentRow(0)
                dialog._comparison.setCurrentIndex(1)
                with patch("PyQt6.QtWidgets.QMessageBox.question",
                           return_value=QMessageBox.StandardButton.No) as question:
                    dialog._choose_collection.click()
                    self.assertTrue(self._wait_until(lambda: dialog._decision_token == -1))
                self.assertFalse(manager.calls)
                self.assertEqual(question.call_args.args[-1], QMessageBox.StandardButton.No)
                with patch("PyQt6.QtWidgets.QMessageBox.question",
                           return_value=QMessageBox.StandardButton.Yes), \
                     patch("PyQt6.QtWidgets.QMessageBox.information") as info:
                    dialog._choose_collection.click()
                    self.assertTrue(self._wait_until(lambda: dialog._decision_token == -1))
                self.assertEqual(manager.calls, [(["a.png", "b.png"], "alternate", None, True)])
                self.assertEqual(manager.choices["b.png"], "individual")
                summary = info.call_args.args[-1]
                self.assertIn("Applicable texture keys requested: 2", summary)
                self.assertIn("Exception-skipped keys (current saved choices snapshot): 1", summary)
                self.assertIn("Reconciled providers: 1", summary)
                self.assertNotIn("texture(s) updated", summary)
                self.assertEqual(dialog._page_status.text(), "Page 1 of 2")
                manager.warnings = ["Deployment warning"]
                with patch("PyQt6.QtWidgets.QMessageBox.question",
                           return_value=QMessageBox.StandardButton.Yes), \
                     patch("PyQt6.QtWidgets.QMessageBox.warning") as warning:
                    dialog._choose_collection.click()
                    self.assertTrue(self._wait_until(lambda: dialog._decision_token == -1))
                summary = warning.call_args.args[-1]
                self.assertIn("Applicable texture keys requested: 2", summary)
                self.assertIn("Exception-skipped keys (current saved choices snapshot): 1", summary)
                self.assertIn("Reconciled providers: 1", summary)
                self.assertIn("Deployment warning", summary)
                manager.warnings = []
                manager.choices["a.png"] = "individual"
                with patch("PyQt6.QtWidgets.QMessageBox.question",
                           return_value=QMessageBox.StandardButton.Yes), \
                     patch("PyQt6.QtWidgets.QMessageBox.information") as info:
                    dialog._choose_collection.click()
                    self.assertTrue(self._wait_until(lambda: dialog._decision_token == -1))
                summary = info.call_args.args[-1]
                self.assertIn("Exception-skipped keys (current saved choices snapshot): 2", summary)
                self.assertIn("Reconciled providers: 0", summary)
                manager.error = True
                with patch("PyQt6.QtWidgets.QMessageBox.question",
                           return_value=QMessageBox.StandardButton.Yes), \
                     patch("PyQt6.QtWidgets.QMessageBox.warning") as warning:
                    dialog._choose_collection.click()
                    self.assertTrue(self._wait_until(lambda: dialog._decision_token == -1))
                self.assertIn("Deployment failed", warning.call_args.args[-1])
                self.assertTrue(dialog._choose_collection.isEnabled())
                self.assertTrue(dialog._refresh_manifest.isEnabled())
            finally:
                dialog.close()

    def test_manifest_controls_run_off_thread_refresh_and_remove(self):
        with tempfile.TemporaryDirectory(dir=".") as temp:
            root = Path(temp)
            self._write_png(root / "a.png", "red")
            mod = SimpleNamespace(id="p", name="Pack", path=str(root), game_id="SLUS-20062")
            main_thread = threading.get_ident()

            class Provider:
                imported = False
                calls = []

                def find(self, _query):
                    if not self.imported:
                        return []
                    return [SimpleNamespace(
                        name="Imported", description="", provenance="source", source_reference="ref",
                        entity_id="hero", category="", role="", lod_family="", relationships=(),
                        game_serial="SLUS-20062", release_crc="", ambiguous=False, manifest_id="catalog",
                    )]

                def import_manifest(self, path):
                    self.calls.append(("import", path, threading.get_ident()))
                    self.imported = True
                    return "catalog"

                def list_manifest_ids(self):
                    self.calls.append(("list", "", threading.get_ident()))
                    return ("catalog",) if self.imported else ()

                def remove_manifest(self, manifest_id):
                    self.calls.append(("remove", manifest_id, threading.get_ident()))
                    self.imported = False
                    return True

            provider = Provider()
            dialog = TexturePackBrowserDialog(mod, metadata_provider=provider)
            dialog.show()
            try:
                self.assertTrue(self._wait_until(lambda: dialog._metadata_done))
                with patch("PyQt6.QtWidgets.QFileDialog.getOpenFileName",
                           return_value=("portable.json", "")), \
                     patch("PyQt6.QtWidgets.QMessageBox.information"):
                    dialog._import_manifest.click()
                    self.assertTrue(self._wait_until(
                        lambda: dialog._manifest_token == -1 and dialog._metadata_done
                        and dialog._entity_scope.count() == 2
                    ))
                self.assertEqual(dialog._entity_scope.itemData(1), ("catalog", "hero"))
                dialog._refresh_manifest.click()
                self.assertTrue(self._wait_until(
                    lambda: dialog._manifest_token == -1 and dialog._metadata_done
                ))
                with patch("PyQt6.QtWidgets.QInputDialog.getItem", return_value=("catalog", True)), \
                     patch("PyQt6.QtWidgets.QMessageBox.question",
                           return_value=QMessageBox.StandardButton.Yes):
                    dialog._remove_manifest.click()
                    self.assertTrue(self._wait_until(
                        lambda: dialog._manifest_token == -1 and dialog._metadata_done
                        and dialog._entity_scope.count() == 1
                    ))
                self.assertEqual([call[0] for call in provider.calls], ["import", "list", "remove"])
                self.assertTrue(all(call[2] != main_thread for call in provider.calls))
            finally:
                dialog.close()

    def test_metadata_without_game_or_release_never_infers_collection(self):
        with tempfile.TemporaryDirectory(dir=".") as temp:
            root = Path(temp)
            self._write_png(root / "a.png", "red")
            claim = SimpleNamespace(
                name="Release-specific", description="", provenance="Archive",
                source_reference="ref", entity_id="hero", category="body", role="",
                lod_family="lod0", relationships=(), game_serial="SLUS-20062",
                release_crc="ABCD1234", ambiguous=False,
            )
            provider = SimpleNamespace(find=lambda _query: [claim])
            mod = SimpleNamespace(id="p", name="Pack", path=str(root), game_id="SLUS-20062")
            dialog = TexturePackBrowserDialog(mod, metadata_provider=provider)
            dialog.show()
            try:
                self.assertTrue(self._wait_until(lambda: dialog._metadata_done))
                dialog._gallery.setCurrentRow(0)
                self.assertIn("Ambiguous", dialog._claims.text())
                self.assertEqual(dialog._entity_scope.count(), 1)
            finally:
                dialog.close()
            mod.game_id = ""
            provider = SimpleNamespace(find=lambda _query: self.fail("Lookup without a game"))
            dialog = TexturePackBrowserDialog(mod, metadata_provider=provider)
            try:
                self.assertTrue(self._wait_until(lambda: dialog._metadata_done))
                self.assertEqual(dialog._entity_scope.count(), 1)
            finally:
                dialog.close()

    def test_imported_portable_manifest_is_persistent_and_refreshable(self):
        from src.core.texture_metadata_provider import OfflineTextureMetadataLibrary

        with tempfile.TemporaryDirectory(dir=".") as temp:
            root = Path(temp)
            pack = root / "pack"
            pack.mkdir()
            identifier = "12345678-1234567890abcdef-12345678"
            filename = identifier + ".png"
            self._write_png(pack / filename, "red")
            source = root / "manifest.json"
            source.write_text(json.dumps({
                "manifest_version": 1, "source_catalog_id": "archive",
                "textures": [{"id": "t", "game_serial": "SLUS-12345",
                              "pcsx2_identifier": identifier, "pcsx2_identifier_explicit": True,
                              "file_name": filename, "name": "Door", "lod_family": "lod0"}],
                "entities": [{"id": "door", "name": "Gate"}],
                "texture_entity_associations": [{"texture_id": "t", "entity_id": "door",
                                                  "role_id": "diffuse"}],
                "texture_categories": [{"texture_id": "t", "category_id": "architecture"}],
            }), encoding="utf-8")
            mod = SimpleNamespace(id="p", name="Pack", path=str(pack), game_id="SLUS-12345")
            with patch("src.core.texture_metadata_provider.config_manager.get_data_dir", return_value=root):
                dialog = TexturePackBrowserDialog(mod)
                dialog.show()
                try:
                    self.assertTrue(self._wait_until(lambda: dialog._metadata_done))
                    with patch("PyQt6.QtWidgets.QFileDialog.getOpenFileName",
                               return_value=(str(source), "")), \
                         patch("PyQt6.QtWidgets.QMessageBox.information"):
                        dialog._import_manifest.click()
                        self.assertTrue(self._wait_until(
                            lambda: dialog._metadata_done and dialog._entity_scope.count() == 2
                        ))
                    self.assertEqual(OfflineTextureMetadataLibrary().list_manifest_ids(), ("archive",))
                    dialog._entity_scope.setCurrentIndex(1)
                    self.assertEqual(dialog._category_scope.count(), 2)
                    dialog._category_scope.setCurrentIndex(1)
                    self.assertEqual(dialog._lod_scope.count(), 2)
                    self.assertEqual(len(dialog._filtered_records), 1)
                    dialog._gallery.setCurrentRow(0)
                    self.assertIn("Gate", dialog._claims.text())
                    OfflineTextureMetadataLibrary().remove_manifest("archive")
                    dialog._refresh_manifest.click()
                    self.assertTrue(self._wait_until(
                        lambda: dialog._manifest_token == -1 and dialog._metadata_done
                        and dialog._entity_scope.count() == 1
                    ))
                finally:
                    dialog.close()

    def test_collection_ids_are_scoped_to_their_manifest(self):
        with tempfile.TemporaryDirectory(dir=".") as temp:
            root = Path(temp)
            for name in ("a.png", "b.png"):
                self._write_png(root / name, "red")
            mod = SimpleNamespace(id="p", name="Pack", path=str(root), game_id="SLUS-12345")

            def find(query):
                return [SimpleNamespace(
                    name="Hero", description="", provenance="source", source_reference="ref",
                    entity_id="hero", category="", role="", lod_family="", relationships=(),
                    game_serial="SLUS-12345", release_crc="", ambiguous=False,
                    manifest_id="first" if query.texture_filename == "a.png" else "second",
                )]

            dialog = TexturePackBrowserDialog(mod, metadata_provider=SimpleNamespace(find=find))
            dialog.show()
            try:
                self.assertTrue(self._wait_until(lambda: dialog._metadata_done))
                self.assertEqual(dialog._entity_scope.count(), 3)
                dialog._entity_scope.setCurrentIndex(1)
                self.assertEqual([r.name for r in dialog._filtered_records], ["a.png"])
                dialog._entity_scope.setCurrentIndex(2)
                self.assertEqual([r.name for r in dialog._filtered_records], ["b.png"])
            finally:
                dialog.close()

    def test_collection_category_parent_scopes_are_source_local(self):
        with tempfile.TemporaryDirectory(dir=".") as temp:
            root = Path(temp)
            for name in ("a.png", "b.png", "c.png"):
                self._write_png(root / name, "red")
            mod = SimpleNamespace(id="p", name="Pack", path=str(root), game_id="SLUS-12345")

            def find(query):
                name = query.texture_filename
                return [SimpleNamespace(
                    name=name, description="", provenance="source", source_reference="ref",
                    entity_id="", category="child" if name == "a.png" else "parent",
                    category_parents=("parent",) if name == "a.png" else (),
                    role="", lod_family="", relationships=(), game_serial="SLUS-12345",
                    release_crc="", ambiguous=False,
                    manifest_id="other" if name == "c.png" else "catalog",
                )]

            dialog = TexturePackBrowserDialog(mod, metadata_provider=SimpleNamespace(find=find))
            dialog.show()
            try:
                self.assertTrue(self._wait_until(lambda: dialog._metadata_done))
                choices = {dialog._category_scope.itemData(i): i
                           for i in range(1, dialog._category_scope.count())}
                dialog._category_scope.setCurrentIndex(choices[("catalog", "parent")])
                self.assertEqual([r.name for r in dialog._filtered_records], ["a.png", "b.png"])
                dialog._category_scope.setCurrentIndex(choices[("catalog", "child")])
                self.assertEqual([r.name for r in dialog._filtered_records], ["a.png"])
                self.assertIn("parent / child", dialog._category_scope.currentText())
                dialog._search.setText("parent")
                self.assertTrue(self._wait_until(lambda: len(dialog._filtered_records) == 1))
            finally:
                dialog.close()

    def test_exported_lod_family_uses_human_readable_scope_label(self):
        with tempfile.TemporaryDirectory(dir=".") as temp:
            root = Path(temp)
            self._write_png(root / "lod.png", "red")
            mod = SimpleNamespace(
                id="p", name="Pack", path=str(root), game_id="SLUS-12345",
                release_crc="F1C71001", release_region="NTSC-U",
                release_revision="1.00",
            )
            claim = SimpleNamespace(
                name="", description="", provenance="catalog / Curator",
                source_reference="companion", entity_id="family", entity_name="",
                category="", category_name="", category_parents=(),
                role="lod-member", role_name="LOD family member",
                lod_family="family-id", lod_family_name="Tor House wall LOD family",
                relationships=(), entity_relationships=(), game_serial="SLUS-12345",
                release_crc="F1C71001", release_region="NTSC-U",
                release_revision="1.00", game_name="Fable of the Amber Vale",
                ambiguous=False, manifest_id="catalog",
            )
            dialog = TexturePackBrowserDialog(
                mod, metadata_provider=SimpleNamespace(find=lambda _query: [claim]),
            )
            dialog.show()
            try:
                self.assertTrue(self._wait_until(lambda: dialog._metadata_done))
                self.assertEqual(dialog._lod_scope.count(), 2)
                self.assertEqual(
                    dialog._lod_scope.itemData(1), ("catalog", "family-id"),
                )
                dialog._lod_scope.setCurrentIndex(1)
                self.assertIn("Tor House wall LOD family", dialog._lod_scope.currentText())
                self.assertEqual([item.name for item in dialog._filtered_records], ["lod.png"])
                dialog._gallery.setCurrentRow(0)
                self.assertIn("Release region: NTSC-U", dialog._claims.text())
                self.assertIn("LOD family name: Tor House wall LOD family", dialog._claims.text())
            finally:
                dialog.close()

    def test_user_supplied_release_requeries_and_discards_stale_results(self):
        with tempfile.TemporaryDirectory(dir=".") as temp:
            root = Path(temp)
            self._write_png(root / "a.png", "red")
            mod = SimpleNamespace(id="p", name="Pack", path=str(root), game_id="SLUS-12345")
            started, release = threading.Event(), threading.Event()
            queries = []

            def find(query):
                queries.append((
                    query.release_crc, query.release_region, query.release_revision,
                ))
                if len(queries) == 1:
                    started.set()
                    release.wait(5)
                return [SimpleNamespace(
                    name="Known release" if query.release_crc else "Unknown release",
                    description="", provenance="source", source_reference="ref",
                    entity_id="hero", category="", role="", lod_family="", relationships=(),
                    game_serial="SLUS-12345", release_crc="AABBCCDD",
                    release_region="NTSC-U", release_revision="1.00",
                    ambiguous=not bool(query.release_crc), manifest_id="catalog",
                )]

            dialog = TexturePackBrowserDialog(mod, metadata_provider=SimpleNamespace(find=find))
            dialog.show()
            try:
                self.assertTrue(self._wait_until(started.is_set))
                dialog._release_edit.setText("aabbccdd")
                dialog._region_edit.setText("NTSC-U")
                dialog._revision_edit.setText("1.00")
                dialog._release_edit.editingFinished.emit()
                release.set()
                self.assertTrue(self._wait_until(lambda: dialog._metadata_done))
                self.assertEqual(
                    queries,
                    [("", "", ""), ("AABBCCDD", "NTSC-U", "1.00")],
                )
                self.assertEqual(dialog._entity_scope.count(), 2)
                dialog._gallery.setCurrentRow(0)
                self.assertIn("Known release", dialog._claims.text())
                self.assertNotIn("Unknown release", dialog._claims.text())
                self.assertIn("not emulator-confirmed", dialog._release_status.text())
                dialog._release_edit.setText("invalid")
                dialog._release_edit.editingFinished.emit()
                self.assertEqual(dialog._release_crc, "AABBCCDD")
                self.assertEqual(dialog._release_region, "NTSC-U")
                self.assertEqual(dialog._release_revision, "1.00")
                self.assertIn("previous context", dialog._release_status.text())
                dialog._release_edit.clear()
                dialog._release_edit.editingFinished.emit()
                self.assertTrue(self._wait_until(lambda: dialog._metadata_done))
                self.assertEqual(
                    queries,
                    [
                        ("", "", ""),
                        ("AABBCCDD", "NTSC-U", "1.00"),
                        ("", "NTSC-U", "1.00"),
                    ],
                )
                self.assertEqual(dialog._entity_scope.count(), 1)
            finally:
                release.set()
                dialog.close()

    def test_collection_deployment_is_async_guarded_and_survives_close(self):
        with tempfile.TemporaryDirectory(dir=".") as temp:
            root = Path(temp)
            current_root, alternate_root = root / "current", root / "alternate"
            current_root.mkdir()
            alternate_root.mkdir()
            for folder in (current_root, alternate_root):
                self._write_png(folder / "a.png", "red")
            current = SimpleNamespace(id="current", name="Current", path=str(current_root),
                                      game_id="SLUS-12345", enabled=True)
            alternate = SimpleNamespace(id="alternate", name="Alternate", path=str(alternate_root),
                                        enabled=True)
            started, release, finished = threading.Event(), threading.Event(), threading.Event()
            threads = []

            class Manager:
                db = SimpleNamespace(get=lambda provider_id: (
                    alternate if provider_id == "alternate" else current
                ))

                def get_texture_winner(self, _key):
                    return None

                def get_texture_winners(self):
                    return {}

                def _texture_source(self, provider, key):
                    path = Path(provider.path) / key
                    return path if path.is_file() else None

                def set_texture_collection_winner(self, *_args, **_kwargs):
                    threads.append(threading.get_ident())
                    started.set()
                    release.wait(5)
                    finished.set()
                    return 1, []

            claim = SimpleNamespace(
                name="Hero", description="", provenance="source", source_reference="ref",
                entity_id="hero", category="", role="", lod_family="", relationships=(),
                game_serial="SLUS-12345", release_crc="", ambiguous=False, manifest_id="catalog",
            )
            dialog = TexturePackBrowserDialog(
                current, conflicts={"a.png": [
                    ("current", "Current", 1, str(current_root / "a.png")),
                    ("alternate", "Alternate", 0, str(alternate_root / "a.png")),
                ]}, manager=Manager(), metadata_provider=SimpleNamespace(find=lambda _query: [claim]),
            )
            dialog.show()
            try:
                self.assertTrue(self._wait_until(lambda: dialog._metadata_done))
                dialog._entity_scope.setCurrentIndex(1)
                dialog._gallery.setCurrentRow(0)
                dialog._comparison.setCurrentIndex(1)
                with patch("PyQt6.QtWidgets.QMessageBox.question",
                           return_value=QMessageBox.StandardButton.Yes), \
                     patch("PyQt6.QtWidgets.QMessageBox.information") as info, \
                     patch("PyQt6.QtWidgets.QMessageBox.warning") as warning:
                    dialog._choose_collection.click()
                    self.assertTrue(self._wait_until(started.is_set))
                    self.assertNotEqual(threads[0], threading.get_ident())
                    self.assertFalse(dialog._choose_winner.isEnabled())
                    self.assertFalse(dialog._choose_collection.isEnabled())
                    self.assertFalse(dialog._refresh_manifest.isEnabled())
                    dialog._apply_collection_winner()
                    dialog._manifest_action("refresh")
                    self.assertEqual(len(threads), 1)
                    dialog.close()
                    release.set()
                    self.assertTrue(self._wait_until(finished.is_set))
                    self.app.processEvents()
                    info.assert_not_called()
                    warning.assert_not_called()
            finally:
                release.set()
                dialog.close()

    def test_dynamic_rules_stage_preview_cancel_apply_and_refresh(self):
        from src.core.mod_profile import ModProfileManager

        with tempfile.TemporaryDirectory(dir=".") as temp:
            root = Path(temp)
            self._write_png(root / "a.png", "red")
            profiles_path = root / "profiles.json"
            profiles = ModProfileManager(str(profiles_path))
            profiles.create_profile("Active")
            profiles.create_profile("Other")
            profiles.set_active("Active")
            profiles.save()
            mod = SimpleNamespace(id="current", name="Current", path=str(root),
                                  game_id="SLUS-12345", enabled=True)
            other = SimpleNamespace(id="other", name="Other", enabled=True)
            calls = []

            class Manager:
                db = SimpleNamespace(get=lambda key: other if key == "other" else mod)
                stale = False

                def get_texture_winner(self, _key):
                    return None

                def preview_dynamic_texture_rules(self, profile, rules, metadata, config):
                    calls.append(("preview", threading.get_ident()))
                    return {"targets": {"a.png": {
                        "provider_id": "other", "status": "unresolved",
                        "reason": "Ambiguous metadata", "rule_id": rules[0]["id"] if rules else "",
                    }}, "warnings": ["Overlapping rules; first wins"]}

                def apply_dynamic_texture_rules(self, profile, rules, metadata, config,
                                                *, profiles, expected_plan, expected_active):
                    calls.append(("apply", threading.get_ident()))
                    assert expected_plan["warnings"]
                    assert expected_active == "Active"
                    if self.stale:
                        raise ValueError("Dynamic texture preview is stale; preview again")
                    profile.texture_rules = rules
                    profiles.save()
                    return 1, []

            claim = SimpleNamespace(
                name="Hero", description="", provenance="source", source_reference="ref",
                entity_id="hero", category="body", role="", lod_family="", relationships=(),
                game_serial="SLUS-12345", release_crc="", ambiguous=False, manifest_id="catalog",
            )
            with patch("src.core.config_manager.PROFILES_FILE", profiles_path):
                manager = Manager()
                dialog = TexturePackBrowserDialog(
                    mod, config=object(), conflicts={"a.png": [
                        ("current", "Current", 1, str(root / "a.png")),
                        ("other", "Other", 0, str(root / "a.png")),
                    ]}, manager=manager, metadata_provider=SimpleNamespace(find=lambda _query: [claim]),
                )
                dialog.show()
                try:
                    self.assertTrue(self._wait_until(
                        lambda: dialog._metadata_done and dialog._decision_token == -1
                    ))
                    dialog._gallery.setCurrentRow(0)
                    dialog._comparison.setCurrentIndex(1)
                    dialog._entity_scope.setCurrentIndex(1)
                    dialog._category_scope.setCurrentIndex(1)
                    with patch("PyQt6.QtWidgets.QInputDialog.getItem",
                               return_value=("category: body (catalog)", True)):
                        dialog._add_dynamic_rule.click()
                    rules = dialog._rules_dialog
                    self.assertTrue(self._wait_until(lambda: dialog._decision_token == -1))
                    self.assertEqual(len(rules.rules), 1)
                    self.assertEqual(rules.rules[0]["kind"], "category")
                    self.assertEqual(rules.rules[0]["game_serial"], "SLUS-12345")
                    self.assertEqual(rules.rules[0]["release_crc"], "")
                    self.assertEqual(rules.rules[0]["release_region"], "")
                    self.assertEqual(rules.rules[0]["release_revision"], "")
                    self.assertIn("Ambiguous", rules.results.toPlainText())
                    self.assertIn("Overlapping", rules.results.toPlainText())
                    self.assertEqual(ModProfileManager(str(profiles_path)).get_active().texture_rules, [])
                    rules.rule_list.item(0).setCheckState(Qt.CheckState.Unchecked)
                    self.assertFalse(rules.rules[0]["enabled"])
                    rules.rule_list.item(0).setCheckState(Qt.CheckState.Checked)
                    with patch("PyQt6.QtWidgets.QMessageBox.question",
                               return_value=QMessageBox.StandardButton.No) as confirm:
                        rules.apply_button.click()
                        self.assertTrue(self._wait_until(lambda: dialog._decision_token == -1))
                        self.assertEqual(confirm.call_args.args[-1], QMessageBox.StandardButton.No)
                    self.assertNotIn("apply", [call[0] for call in calls])
                    with patch("PyQt6.QtWidgets.QMessageBox.question",
                               return_value=QMessageBox.StandardButton.Yes):
                        rules.apply_button.click()
                        self.assertTrue(self._wait_until(lambda: dialog._decision_token == -1))
                    self.assertEqual(ModProfileManager(str(profiles_path)).get_active().texture_rules,
                                     rules.rules)
                    self.assertEqual(ModProfileManager(str(profiles_path)).get_profile("Other").texture_rules, [])
                    self.assertTrue(all(thread != threading.get_ident() for _, thread in calls))
                    rules.rule_list.setCurrentRow(0)
                    rules.remove_button.click()
                    self.assertEqual(rules.rules, [])
                    with patch("PyQt6.QtWidgets.QMessageBox.question",
                               return_value=QMessageBox.StandardButton.No):
                        rules.refresh_button.click()
                    self.assertEqual(rules.rules, [])
                    with patch("PyQt6.QtWidgets.QMessageBox.question",
                               return_value=QMessageBox.StandardButton.Yes):
                        rules.refresh_button.click()
                    self.assertTrue(self._wait_until(lambda: dialog._decision_token == -1))
                    self.assertEqual(len(rules.rules), 1)
                    self.assertEqual([call[0] for call in calls].count("apply"), 1)
                    rules.rule_list.item(0).setCheckState(Qt.CheckState.Unchecked)
                    manager.stale = True
                    with patch("PyQt6.QtWidgets.QMessageBox.question",
                               return_value=QMessageBox.StandardButton.Yes):
                        rules.apply_button.click()
                        self.assertTrue(self._wait_until(lambda: dialog._decision_token == -1))
                    self.assertIn("preview is stale", rules.results.toPlainText())
                    self.assertTrue(ModProfileManager(str(profiles_path)).get_active().texture_rules[0]["enabled"])
                    profiles = ModProfileManager(str(profiles_path))
                    profiles.set_active("Other")
                    profiles.save()
                    rules.preview()
                    self.assertTrue(self._wait_until(lambda: dialog._decision_token == -1))
                    self.assertIn("Active profile changed", rules.results.toPlainText())
                finally:
                    dialog.close()


if __name__ == "__main__":
    unittest.main()
