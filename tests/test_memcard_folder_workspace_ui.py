"""Content-based folder discovery and read-only Qt workspace integration."""

import os
from copy import deepcopy
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PyQt6.QtCore import QThread, QTimer, Qt
from PyQt6.QtTest import QTest
from PyQt6.QtWidgets import QApplication, QFileDialog, QInputDialog, QListWidget, QMessageBox

from src.core.memory_card import create_formatted_memcard, discover_memcards
from src.core.memory_card_folder import export_folder_save_directory, inspect_folder_memory_card
from src.core.memory_card_folder_write import folder_save_recovery_preview
from src.models.mod import AppConfig
from src.ui import memcard_batch_existing as batch
from tests.test_memcard_psu_ui import _load_real_memcard_panel
from tests.test_memory_card_folder import _superblock


def _folder_card(root, name="folder-card", save_name="SAVE"):
    card = root / name
    save = card / save_name
    save.mkdir(parents=True)
    (card / "_pcsx2_superblock").write_bytes(_superblock())
    (save / "DATA").write_bytes(b"folder save data")
    return card


class FolderDiscoveryTests(unittest.TestCase):
    def setUp(self):
        work = tempfile.TemporaryDirectory(dir=os.getcwd())
        self.addCleanup(work.cleanup)
        self.root = Path(work.name)
        standard = patch("src.core.pcsx2_layout.find_pcsx2_config_dirs", return_value=[])
        standard.start()
        self.addCleanup(standard.stop)

    def test_discovery_uses_contents_and_preserves_image_candidates(self):
        folder = _folder_card(self.root, "no-image-extension")
        ordinary = self.root / "ordinary"
        ordinary.mkdir()
        fake = self.root / "fake.ps2"
        fake.mkdir()
        malformed = self.root / "broken"
        malformed.mkdir()
        (malformed / "_pcsx2_superblock").write_bytes(b"bad")
        image = self.root / "image.PS2"
        image.write_bytes(b"malformed image retained for diagnostics")
        result = discover_memcards(AppConfig(memcards_path=str(self.root)))
        self.assertEqual(set(result.cards), {str(folder), str(image)})
        unsupported = {entry.path: entry.diagnostic for entry in result.directories
                       if entry.status == "unsupported"}
        self.assertIn(str(fake), unsupported)
        self.assertIn(str(malformed), unsupported)
        self.assertNotIn(str(ordinary), unsupported)
        self.assertIn("8192", unsupported[str(malformed)])
        self.assertEqual((malformed / "_pcsx2_superblock").read_bytes(), b"bad")

    def test_direct_folder_root_and_overlapping_searches_are_deduplicated(self):
        card = _folder_card(self.root)
        result = discover_memcards(
            AppConfig(memcards_path=str(self.root)), [str(card), str(self.root)],
        )
        self.assertEqual(result.cards, [str(card)])

    def test_linked_or_malformed_save_tree_is_not_discovered(self):
        card = _folder_card(self.root)
        (card / "SAVE" / "LINK").symlink_to(card / "SAVE" / "DATA")
        result = discover_memcards(AppConfig(memcards_path=str(self.root)))
        self.assertEqual(result.cards, [])
        self.assertTrue(any(entry.path == str(card) and entry.status == "unsupported"
                            for entry in result.directories))


class FolderWorkspaceUiTests(unittest.TestCase):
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
        self.panel = self.module.MemoryCardPanel(AppConfig(memcards_path=str(self.root)))
        self.addCleanup(self.panel.deleteLater)
        self.addCleanup(self.panel.close)
        self.card = _folder_card(self.root)
        self.destination = self.root / "exports"
        self.destination.mkdir()
        self.results = []
        self.panel._show_batch_export_result = lambda card, dest, items: self.results.extend(items)
        self.select(self.card)

    def select(self, card):
        self.panel._current_card = str(card)
        self.panel._load_saves()
        if self.panel._saves_list.count():
            self.panel._saves_list.setCurrentRow(0)

    def test_browsing_disables_image_operations_with_explanations(self):
        writes_supported, write_reason = self.module.folder_card_write_support(self.card)
        self.assertTrue(self.panel._card_valid)
        self.assertTrue(self.panel._folder_card)
        self.assertEqual(self.panel._selected_save().dir_name, "SAVE")
        self.assertEqual(self.panel._export_folder_btn.isEnabled(), writes_supported)
        self.assertTrue(self.panel._label_btn.isEnabled())
        self.assertIn("Experimental", self.panel._info_lbl.text())
        self.assertIn("No independent guest filesystem validation", self.panel._info_lbl.text())
        if writes_supported:
            self.assertIn("Selected-save deletion", self.panel._info_lbl.text())
        else:
            self.assertIn("Folder-card transactions are unavailable", self.panel._info_lbl.text())
        self.assertEqual(self.panel._import_folder_btn.isEnabled(), writes_supported)
        self.assertEqual(self.panel._import_xps_btn.isEnabled(), writes_supported)
        self.assertEqual(self.panel._copy_filesystem_btn.isEnabled(), writes_supported)
        for name in ("_import_btn", "_backup_btn", "_restore_card_btn",
                     "_export_psu_btn", "_export_btn"):
            button = getattr(self.panel, name)
            self.assertFalse(button.isEnabled(), name)
            self.assertIn("Unsupported for experimental folder cards", button.toolTip())
        self.assertEqual(self.panel._move_filesystem_btn.isEnabled(), writes_supported)
        if not writes_supported:
            self.assertIn(write_reason, self.panel._info_lbl.text())
            self.assertIn(write_reason, self.panel._import_folder_btn.toolTip())
        with patch.object(self.module, "folder_card_write_support", return_value=(False, "unsupported")):
            self.panel._update_save_actions()
            labels = [label for label, _callback in self.panel._batch_save_menu_actions(2)]
            self.assertTrue(any(label.startswith("Copy Selected Saves to Image Card") for label in labels))
            self.assertFalse(any(label.startswith("Delete Selected Folder-Card Saves") for label in labels))
        self.assertFalse(self.panel._import_folder_btn.isEnabled())
        self.assertFalse(self.panel._import_xps_btn.isEnabled())
        self.panel._update_save_actions()
        self.assertEqual(self.panel._delete_save_btn.isEnabled(), writes_supported)
        self.assertEqual(self.panel._restore_save_btn.isEnabled(), writes_supported)
        with patch.object(QFileDialog, "getExistingDirectory") as chooser, \
                patch.object(QFileDialog, "getOpenFileName") as file_chooser:
            self.panel._backup_card()
            self.panel._export_psu()
        chooser.assert_not_called()
        file_chooser.assert_not_called()

    def test_folder_source_exposes_batch_migration_without_folder_write_support(self):
        self.assertEqual(self.panel._selected_save().dir_name, "SAVE")
        with patch.object(self.panel, "_copy_selected_saves") as copy:
            actions = self.panel._batch_save_menu_actions(1)
            labels = [label for label, _callback in actions]
            self.assertIn("Copy Selected Saves to Image Card… (1, Experimental)", labels)
            copy_action = next(
                callback for label, callback in actions if label.startswith("Copy Selected")
            )
            copy_action()
            copy.assert_called_once_with()

    def test_folder_source_picker_supports_multiple_validated_cards(self):
        first = _folder_card(self.root, "first-source", "FIRST")
        second = _folder_card(self.root, "second-source", "SECOND")

        def choose():
            dialog = self.app.activeModalWidget()
            listing = dialog.findChild(QListWidget)
            self.assertEqual(listing.count(), 2)
            listing.item(0).setSelected(True)
            listing.item(1).setSelected(True)
            dialog.accept()

        QTimer.singleShot(0, choose)
        selected = self.panel._select_folder_card_sources(exclude=(self.card,))
        self.assertEqual(set(selected), {str(first.resolve()), str(second.resolve())})

    def test_folder_source_picker_requires_an_explicit_selection(self):
        QTimer.singleShot(0, lambda: self.app.activeModalWidget().accept())
        self.assertIsNone(self.panel._select_folder_card_sources(exclude=(self.card,)))

    def test_copy_all_card_uses_full_source_inventory_not_filtered_selection(self):
        self.assertTrue(self.panel._copy_all_card_btn.isEnabled())
        self.panel._search_edit.setText("no match")
        self.panel._on_save_filter_changed()
        self.assertEqual(self.panel._selected_save_directories(), ())
        self.assertTrue(self.panel._existing_matches(
            SimpleNamespace(closed=False), str(self.card), ("SAVE",), folder=True,
        ))
        with patch.object(self.panel, "_existing_batch") as existing_batch:
            self.panel._copy_all_card_btn.click()
            existing_batch.assert_called_once_with(
                True, self.panel._existing_copy, allow_folder_source=True,
                save_names=("SAVE",),
            )

    @unittest.skipIf(
        sys.platform == "darwin",
        "Folder-card import requires a verified folder-card transaction backend.",
    )
    def test_extracted_folder_import_runs_through_worker_and_real_workspace(self):
        source_card = _folder_card(self.root, "source-card", save_name="NEWSAVE")
        export_root = self.root / "source-export"
        export_root.mkdir()
        source = export_folder_save_directory(source_card, "NEWSAVE", export_root)
        results = []
        self.panel._show_card_result = lambda title, text, **kwargs: results.append(
            (title, text, kwargs)
        )
        with patch.object(QFileDialog, "getExistingDirectory", return_value=source), \
                patch.object(
                    QMessageBox, "exec",
                    return_value=QMessageBox.StandardButton.Yes,
                ):
            self.panel._import_save_folder()
        self.assertEqual(
            [save.name for save in inspect_folder_memory_card(self.card).saves],
            ["NEWSAVE", "SAVE"],
        )
        self.assertEqual(len(results), 1)
        self.assertIn("Verified pre-import full-card backup", results[0][1])
        self.assertIn("Recovery journal", results[0][1])

    @unittest.skipIf(
        sys.platform == "darwin",
        "Folder-card import requires a verified folder-card transaction backend.",
    )
    def test_package_import_runs_through_worker_and_native_folder_path(self):
        from tests.test_memory_card_psu import _package

        package = self.root / "save.psu"
        package.write_bytes(_package([(b"DATA.BIN", b"package save")]))
        results = []
        self.panel._show_card_result = lambda title, text, **kwargs: results.append(
            (title, text, kwargs)
        )
        with patch.object(QFileDialog, "getOpenFileName", return_value=(str(package), "")), \
                patch.object(
                    QMessageBox, "exec",
                    return_value=QMessageBox.StandardButton.Yes,
                ):
            self.panel._import_xps()
        imported = next(
            save for save in inspect_folder_memory_card(self.card).saves
            if save.name == "BESLES-TEST"
        )
        self.assertEqual(
            (self.card / imported.source_relative_path / "DATA.BIN").read_bytes(),
            b"package save",
        )
        self.assertEqual(len(results), 1)

    @unittest.skipIf(
        sys.platform == "darwin",
        "Folder-card deletion requires a verified folder-card transaction backend.",
    )
    def test_folder_card_delete_and_individual_recovery_restore_use_worker(self):
        outcomes = []
        with patch.object(self.panel, "_confirm_batch_write", return_value=True), \
                patch.object(self.panel, "_show_card_result", side_effect=lambda *args, **kwargs:
                             outcomes.append((args[0], args[1], kwargs))):
            self.panel._delete_save_btn.click()
            recovery = next(self.root.glob(".folder-card-folder-card-recovery-*"))
            deadline = time.monotonic() + 10
            while not outcomes and time.monotonic() < deadline:
                QTest.qWait(10)
            self.assertTrue(outcomes, "Folder-card deletion did not finish.")
            self.assertFalse(outcomes[0][2].get("failed", False), outcomes[0][1])
            self.assertFalse((self.card / "SAVE").exists())
            self.assertTrue((recovery / "shared-save" / "SAVE").is_dir())
            self.assertEqual(
                [title for title, _text, _kwargs in outcomes],
                ["Folder-Card Save Deleted — Experimental"],
            )
            with patch.object(
                QFileDialog, "getExistingDirectory", return_value=str(recovery),
            ):
                self.panel._restore_save_btn.click()
            deadline = time.monotonic() + 10
            while len(outcomes) < 2 and time.monotonic() < deadline:
                QTest.qWait(10)
            self.assertEqual(len(outcomes), 2, "Folder-card restore did not finish.")
        self.assertTrue((self.card / "SAVE").is_dir())
        self.assertEqual([save.dir_name for save in self.panel._all_saves], ["SAVE"])
        self.assertEqual(
            [title for title, _text, _kwargs in outcomes],
            [
                "Folder-Card Save Deleted — Experimental",
                "Folder-Card Save Restored — Experimental",
            ],
        )
        self.assertTrue((recovery / "shared-save" / "SAVE").is_dir())

    @unittest.skipIf(
        sys.platform == "darwin",
        "Folder-card deletion requires a verified folder-card transaction backend.",
    )
    def test_selected_folder_card_batch_delete_keeps_verified_recovery_for_each_save(self):
        for name, payload in (("SECOND", b"second save"), ("THIRD", b"third save")):
            save = self.card / name
            save.mkdir()
            (save / "DATA").write_bytes(payload)
        (self.card / "_pcsx2_index").write_text(
            "$ROOT:\n  timeCreated: 1\n"
            "SAVE:\n  timeCreated: 2\n"
            "SECOND:\n  timeCreated: 3\n"
            "THIRD:\n  timeCreated: 4\n",
            encoding="ascii",
        )
        self.select(self.card)
        for index in range(self.panel._saves_list.count()):
            self.panel._saves_list.item(index).setSelected(True)
        selected_names = self.panel._selected_save_directories()
        self.assertEqual(
            [label for label, _callback in self.panel._batch_save_menu_actions(3)],
            [
                "Back Up Selected Save Folders… (3)",
                "Delete Selected Folder-Card Saves… (3, Experimental)",
            ],
        )
        results = []
        self.panel._show_folder_batch_delete_result = lambda card, items: results.extend(items)
        with patch.object(self.panel, "_confirm_batch_write", return_value=True):
            self.panel._delete_selected_folder_saves()
        self.assertEqual(
            [(name, status) for name, status, _detail in results],
            [(name, "Deleted") for name in selected_names],
        )
        self.assertEqual(
            set(path.name for path in self.card.iterdir()),
            {"_pcsx2_superblock", "_pcsx2_index"},
        )
        remaining_index = (self.card / "_pcsx2_index").read_text(encoding="ascii")
        self.assertNotIn("SAVE:", remaining_index)
        self.assertNotIn("SECOND:", remaining_index)
        self.assertNotIn("THIRD:", remaining_index)
        recoveries = sorted(self.root.glob(".folder-card-folder-card-recovery-*"))
        self.assertEqual(len(recoveries), 3)
        for name, status, detail in results:
            self.assertEqual(status, "Deleted")
            self.assertIn("Verified tree SHA-256:", detail)
            recovery = next(
                path for path in recoveries
                if folder_save_recovery_preview(path)["save_name"] == name
            )
            self.assertTrue((recovery / "save" / "DATA").is_file())
            self.assertTrue((recovery / "shared-save" / name).is_dir())
        self.assertFalse(self.panel._write_busy)

    @unittest.skipIf(
        sys.platform == "darwin",
        "Folder-card deletion requires a verified folder-card write backend.",
    )
    def test_folder_card_batch_delete_revalidates_selection_after_confirmation(self):
        second = self.card / "SECOND"
        second.mkdir()
        (second / "DATA").write_bytes(b"second save")
        self.select(self.card)
        for index in range(self.panel._saves_list.count()):
            self.panel._saves_list.item(index).setSelected(True)
        errors = []
        self.panel._show_card_result = lambda title, message, **kwargs: errors.append(message)
        def modify_after_confirmation(*_args, **_kwargs):
            (self.card / "SAVE" / "DATA").write_bytes(b"externally changed")
            return True

        with patch.object(
            self.panel, "_confirm_batch_write", side_effect=modify_after_confirmation,
        ), patch.object(
            self.panel, "_show_folder_batch_delete_result",
            side_effect=lambda *_args, **_kwargs: self.fail(
                "Changed card must not reach the success result."
            ),
        ):
            self.panel._delete_selected_folder_saves()
        self.assertTrue(errors)
        self.assertIn("changed after confirmation", errors[0])
        self.assertEqual((self.card / "SAVE" / "DATA").read_bytes(), b"externally changed")
        self.assertTrue((self.card / "SECOND" / "DATA").is_file())
        self.assertEqual(list(self.root.glob(".folder-card-folder-card-recovery-*")), [])
        self.assertFalse(self.panel._write_busy)

    @unittest.skipIf(
        sys.platform == "darwin",
        "Folder-card deletion requires a verified folder-card write backend.",
    )
    def test_folder_card_batch_delete_stops_after_uncertain_item_and_keeps_prior_backup(self):
        for name in ("SECOND", "THIRD"):
            save = self.card / name
            save.mkdir()
            (save / "DATA").write_bytes(name.encode("ascii"))
        self.select(self.card)
        for index in range(self.panel._saves_list.count()):
            self.panel._saves_list.item(index).setSelected(True)
        selected_names = self.panel._selected_save_directories()
        self.assertGreaterEqual(len(selected_names), 3)
        outcomes = []
        self.panel._show_folder_batch_delete_result = lambda card, items: outcomes.extend(items)
        original = batch.delete_folder_save
        calls = []

        def interrupt_after_first(card, name, *, expected_identity):
            calls.append(name)
            if len(calls) == 2:
                raise RuntimeError("simulated interrupted transaction")
            return original(card, name, expected_identity=expected_identity)

        with patch.object(self.panel, "_confirm_batch_write", return_value=True), \
                patch.object(
                    batch, "delete_folder_save",
                    side_effect=interrupt_after_first,
                ):
            self.panel._delete_selected_folder_saves()
        self.assertEqual(calls, list(selected_names[:2]))
        self.assertEqual(
            [(name, status) for name, status, _detail in outcomes],
            [
                (selected_names[0], "Deleted"),
                (selected_names[1], "Outcome uncertain"),
                *[(name, "Stopped") for name in selected_names[2:]],
            ],
        )
        recoveries = list(self.root.glob(".folder-card-folder-card-recovery-*"))
        self.assertEqual(len(recoveries), 1)
        self.assertEqual(
            folder_save_recovery_preview(recoveries[0])["save_name"],
            selected_names[0],
        )
        self.assertFalse((self.card / selected_names[0]).exists())
        self.assertTrue((self.card / selected_names[1]).is_dir())
        self.assertTrue((self.card / selected_names[2]).is_dir())
        self.assertFalse(self.panel._write_busy)

    @unittest.skipIf(
        sys.platform == "darwin",
        "Folder-card export requires a verified folder-card transaction backend.",
    )
    def test_real_single_and_batch_folder_exports_no_overwrite(self):
        original = (self.card / "SAVE" / "DATA").read_bytes()
        with patch.object(QFileDialog, "getExistingDirectory", return_value=str(self.destination)):
            self.panel._export_save_folder()
        self.assertEqual(self.results[-1][1], "Exported")
        output = self.destination / "SAVE"
        self.assertEqual((output / "DATA").read_bytes(), original)
        self.assertTrue((output / ".ps2mm-save-metadata.json").is_file())
        second_save = self.card / "SECOND"
        second_save.mkdir()
        (second_save / "DATA").write_bytes(b"second")
        self.select(self.card)
        for index in range(self.panel._saves_list.count()):
            self.panel._saves_list.item(index).setSelected(True)
        results = []
        self.panel._show_batch_export_result = lambda card, dest, items: results.extend(items)
        with patch.object(QFileDialog, "getExistingDirectory", return_value=str(self.destination)):
            self.panel._export_selected_save_folders()
        self.assertEqual([status for _, status, _ in results], ["Failed", "Exported"])
        self.assertEqual((output / "DATA").read_bytes(), original)
        self.assertEqual((self.destination / "SECOND" / "DATA").read_bytes(), b"second")
        self.assertEqual((self.card / "SAVE" / "DATA").read_bytes(), original)
        self.assertFalse(self.panel._export_busy)

    def test_changed_file_in_chooser_is_rejected_even_with_same_size(self):
        def choose(*args):
            (self.card / "SAVE" / "DATA").write_bytes(b"changed contents")
            return str(self.destination)

        with patch.object(QFileDialog, "getExistingDirectory", side_effect=choose), \
                patch.object(batch, "export_folder_save_directory") as exporter:
            self.panel._export_save_folder()
        exporter.assert_not_called()
        self.assertEqual(self.results[-1][1], "Stopped")
        self.assertEqual(list(self.destination.iterdir()), [])

    def test_destination_inside_source_card_is_rejected(self):
        with patch.object(QFileDialog, "getExistingDirectory", return_value=str(self.card)):
            self.panel._export_save_folder()
        self.assertEqual(self.results[-1][1], "Failed")
        self.assertIn("inside the source", self.results[-1][2])
        self.assertFalse((self.card / "SAVE" / "SAVE").exists())

    @unittest.skipIf(
        sys.platform == "darwin",
        "Folder-card export requires a verified folder-card transaction backend.",
    )
    def test_single_export_button_runs_off_gui_thread_and_exports_only_selected_save(self):
        second = self.card / "SECOND"
        second.mkdir()
        (second / "DATA").write_bytes(b"second")
        self.select(self.card)
        current = self.panel._selected_save().dir_name
        entered, release = threading.Event(), threading.Event()
        threads = []
        original = batch.export_folder_save_directory

        def export(*args):
            threads.append(QThread.currentThread() == self.app.thread())
            entered.set()
            if not release.wait(5):
                raise RuntimeError("GUI did not respond during export")
            return original(*args)

        timer = QTimer()
        timer.setInterval(1)

        def tick():
            if entered.is_set():
                timer.stop()
                release.set()

        timer.timeout.connect(tick)
        timer.start()
        try:
            with patch.object(QFileDialog, "getExistingDirectory", return_value=str(self.destination)), \
                    patch.object(batch, "export_folder_save_directory", side_effect=export):
                self.panel._export_folder_btn.click()
        finally:
            timer.stop()
            release.set()
        self.assertEqual(threads, [False])
        self.assertEqual([(name, status) for name, status, _ in self.results],
                         [(current, "Exported")])
        self.assertEqual({path.name for path in self.destination.iterdir()}, {current})
        self.assertFalse(self.panel._export_busy)

    def test_single_export_selection_change_in_chooser_stops_export(self):
        support = patch.object(self.module, "folder_card_write_support",
                               return_value=(True, "test export cancellation"))
        support.start()
        self.addCleanup(support.stop)
        second = self.card / "SECOND"
        second.mkdir()
        (second / "DATA").write_bytes(b"second")
        self.select(self.card)

        def choose(*args):
            self.panel._saves_list.setCurrentRow(1)
            return str(self.destination)

        with patch.object(QFileDialog, "getExistingDirectory", side_effect=choose), \
                patch.object(batch, "export_folder_save_directory") as exporter:
            self.panel._export_folder_btn.click()
        exporter.assert_not_called()
        self.assertEqual(self.results[-1][1], "Stopped")
        self.assertEqual(list(self.destination.iterdir()), [])
        self.assertFalse(self.panel._export_busy)

    def test_cancel_single_export_during_source_check_never_opens_chooser(self):
        support = patch.object(self.module, "folder_card_write_support",
                               return_value=(True, "test export cancellation"))
        support.start()
        self.addCleanup(support.stop)
        self.panel._update_save_actions()
        entered, release = threading.Event(), threading.Event()
        original = batch._export_identity

        def identity(*args):
            entered.set()
            if not release.wait(5):
                raise RuntimeError("GUI did not respond during inspection")
            return original(*args)

        timer = QTimer()
        timer.setInterval(1)

        def cancel():
            if entered.is_set():
                timer.stop()
                self.app._memcard_existing_batches[id(self.panel)].cancel()
                release.set()

        timer.timeout.connect(cancel)
        timer.start()
        try:
            with patch.object(batch, "_export_identity", side_effect=identity), \
                    patch.object(QFileDialog, "getExistingDirectory") as chooser, \
                    patch.object(batch, "export_folder_save_directory") as exporter:
                self.panel._export_folder_btn.click()
        finally:
            timer.stop()
            release.set()
        chooser.assert_not_called()
        exporter.assert_not_called()
        self.assertEqual(self.results, [])
        self.assertFalse(self.panel._export_busy)
        self.assertEqual(self.app._memcard_existing_batches, {})
        self.assertEqual((self.card / "SAVE" / "DATA").read_bytes(), b"folder save data")

    @unittest.skipIf(
        sys.platform == "darwin",
        "Folder-card export requires a verified folder-card transaction backend.",
    )
    def test_single_export_marks_output_if_source_changes_during_export(self):
        original = batch.export_folder_save_directory

        def export(*args):
            result = original(*args)
            (self.card / "SAVE" / "DATA").write_bytes(b"changed")
            return result

        with patch.object(QFileDialog, "getExistingDirectory", return_value=str(self.destination)), \
                patch.object(batch, "export_folder_save_directory", side_effect=export):
            self.panel._export_folder_btn.click()
        self.assertEqual(self.results[-1][1], "Needs verification")
        self.assertEqual((self.destination / "SAVE" / "DATA").read_bytes(), b"folder save data")

    def test_malformed_and_empty_folder_cards_are_safe(self):
        (self.card / "_pcsx2_superblock").write_bytes(b"bad")
        self.select(self.card)
        self.assertFalse(self.panel._card_valid)
        self.assertEqual(self.panel._saves_list.count(), 0)
        self.assertFalse(self.panel._backup_btn.isEnabled())
        self.assertIn("Inspection failed", self.panel._info_lbl.text())
        (self.card / "_pcsx2_superblock").write_bytes(_superblock())
        (self.card / "SAVE" / "DATA").unlink()
        (self.card / "SAVE").rmdir()
        self.select(self.card)
        self.assertTrue(self.panel._card_valid)
        self.assertEqual(self.panel._empty_action, "refresh")
        self.assertFalse(self.panel._import_btn.isEnabled())

    def test_long_names_and_labels_remain_card_scoped(self):
        name = "S" * 31
        long_card = _folder_card(self.root, "C" * 180, name)
        self.select(long_card)
        with patch.object(QInputDialog, "getText", return_value=("<My local label>", True)):
            self.panel._edit_save_label()
        self.assertEqual(self.panel._save_labels(), {name: "<My local label>"})
        self.assertIn(name, self.panel._saves_list.item(0).text())
        self.assertEqual(self.panel._selected_save_info.textFormat(), Qt.TextFormat.PlainText)
        other = _folder_card(self.root, "other-card", name)
        self.select(other)
        self.assertEqual(self.panel._save_labels(), {})
        self.select(long_card)
        self.assertEqual(self.panel._save_labels(), {name: "<My local label>"})
        self.panel.refresh()
        index = self.panel._card_combo.findData(str(long_card))
        self.assertGreaterEqual(index, 0)
        self.assertIn("read-only experimental", self.panel._card_combo.itemText(index))
        self.assertEqual(self.panel._card_combo.itemData(index, Qt.ItemDataRole.ToolTipRole),
                         str(long_card))

    def test_switch_back_to_image_restores_operations_and_tooltips(self):
        card = self.root / "image.ps2"
        create_formatted_memcard(str(card), 8)
        self.select(card)
        self.assertFalse(self.panel._folder_card)
        self.assertTrue(self.panel._import_folder_btn.isEnabled())
        self.assertTrue(self.panel._backup_btn.isEnabled())
        self.assertNotIn("read-only folder cards", self.panel._import_folder_btn.toolTip())

    def test_browse_folder_card_selects_and_inspects(self):
        with patch.object(QFileDialog, "getExistingDirectory", return_value=str(self.card)):
            self.panel._browse_folder_card()
        self.assertEqual(self.panel._current_card, str(self.card))
        self.assertTrue(self.panel._folder_card)
        self.assertTrue(self.panel._card_valid)

    def test_browsed_external_folder_survives_refresh_and_restart(self):
        outside_search = self.root / "external"
        outside_search.mkdir()
        card = _folder_card(outside_search, "external-card")
        with patch.object(QFileDialog, "getExistingDirectory", return_value=str(card)):
            self.panel._browse_folder_card()
        self.assertIn(str(card), self.panel._panel_state_bucket()["discovery_directories"])
        self.panel.refresh()
        self.assertEqual(self.panel._current_card, str(card))
        self.assertTrue(self.panel._card_valid)
        self.assertTrue(self.panel._folder_card)
        restarted = self.module.MemoryCardPanel(deepcopy(self.panel.config))
        self.addCleanup(restarted.deleteLater)
        self.addCleanup(restarted.close)
        restarted.refresh()
        self.assertEqual(restarted._current_card, str(card))
        self.assertTrue(restarted._card_valid)
        self.assertTrue(restarted._folder_card)
        supported, reason = self.module.folder_card_write_support(card)
        self.assertEqual(restarted._import_folder_btn.isEnabled(), supported)
        if not supported:
            self.assertIn(reason, restarted._import_folder_btn.toolTip())
        self.assertEqual(restarted._saves_list.count(), 1)
        with patch.object(QFileDialog, "getExistingDirectory", return_value=str(card)):
            self.panel._browse_folder_card()
        self.assertEqual(self.panel._panel_state_bucket()["discovery_directories"].count(str(card)), 1)

    @unittest.skipUnless(
        sys.platform == "darwin",
        "This refusal check applies where folder-card transactions are unsupported.",
    )
    def test_unsupported_folder_transactions_are_disabled_with_guidance(self):
        before = {
            path.relative_to(self.card).as_posix(): path.read_bytes()
            for path in self.card.rglob("*") if path.is_file()
        }
        for name in (
            "_export_folder_btn", "_copy_filesystem_btn", "_move_filesystem_btn",
            "_delete_save_btn", "_restore_save_btn", "_folder_backup_btn",
            "_folder_restore_btn", "_import_folder_btn", "_import_xps_btn",
        ):
            self.assertFalse(getattr(self.panel, name).isEnabled(), name)
        self.assertIn("Folder-card transactions are unavailable", self.panel._info_lbl.text())
        self.assertIn("memory-card image", self.panel._info_lbl.text())
        self.assertIn("memory-card image", self.panel._import_folder_btn.toolTip())
        self.panel._delete_save_btn.click()
        self.panel._import_folder_btn.click()
        after = {
            path.relative_to(self.card).as_posix(): path.read_bytes()
            for path in self.card.rglob("*") if path.is_file()
        }
        self.assertEqual(after, before)

    def test_saved_unregistered_folder_is_validated_on_restore(self):
        outside_search = self.root / "external"
        outside_search.mkdir()
        card = _folder_card(outside_search)
        self.panel._panel_state_bucket()["selected_card"] = str(card)
        self.panel._current_card = ""
        self.panel.refresh()
        self.assertEqual(self.panel._current_card, str(card))
        self.assertTrue(self.panel._card_valid)
        self.assertIn("read-only experimental", self.panel._card_combo.currentText())
        (card / "_pcsx2_superblock").write_bytes(b"malformed")
        self.panel._current_card = ""
        self.panel.refresh()
        self.assertEqual(self.panel._current_card, "")
        self.assertEqual(self.panel._saves_list.count(), 0)
        self.assertFalse(self.panel._card_valid)
        self.assertEqual((card / "_pcsx2_superblock").read_bytes(), b"malformed")

    def test_invalid_browsed_folder_does_not_persist_or_change_selection(self):
        invalid = self.root / "invalid"
        invalid.mkdir()
        (invalid / "_pcsx2_superblock").write_bytes(b"malformed")
        original = self.panel._current_card
        directories = list(self.panel._panel_state_bucket().get("discovery_directories", []))
        with patch.object(QFileDialog, "getExistingDirectory", return_value=str(invalid)), \
                patch.object(QMessageBox, "warning") as warning:
            self.panel._browse_folder_card()
        warning.assert_called_once()
        self.assertEqual(self.panel._current_card, original)
        self.assertEqual(self.panel._panel_state_bucket().get("discovery_directories", []), directories)
        self.assertNotEqual(self.panel._panel_state_bucket().get("selected_card"), str(invalid))


if __name__ == "__main__":
    unittest.main()
