import importlib.util
import os
import shutil
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PyQt6.QtWidgets import QApplication, QDialog, QPushButton

from src.ui.widgets import ConflictDialog, TextureFilePickerDialog


class TextureExportTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(dir=".")
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name).absolute()
        self.mods = {}
        for name in ("a", "b", "c"):
            directory = self.root / name
            directory.mkdir()
            self.mods[name] = SimpleNamespace(id=name, name=name, path=str(directory),
                                              files=[], enabled=True)
        self.db = SimpleNamespace(get=self.mods.get)
        self.conflicts = [SimpleNamespace(mod_a_id="a", mod_b_id="b", conflicting_files=[])]
        self.choices = {}
        self.dest = self.root / "output"

    def put(self, mod, name, data=b"texture"):
        path = Path(self.mods[mod].path) / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data)
        self.mods[mod].files.append(name)
        return path

    def export(self):
        dialog = SimpleNamespace(conflicts=self.conflicts, db=self.db,
                                 _dest_dir=str(self.dest),
                                 get_file_choices=lambda: self.choices)
        return TextureFilePickerDialog.write_merged(dialog)

    def test_valid_export_and_existing_file(self):
        self.put("a", "shared.png", b"a")
        self.put("b", "shared.png", b"b")
        self.put("a", "nested/unique.png", b"unique")
        self.put("b", "exists.png", b"new")
        self.dest.mkdir()
        (self.dest / "exists.png").write_bytes(b"old")
        self.choices = {("a", "b", "shared.png"): "b"}
        result = self.export()
        self.assertEqual((result["copied"], result["skipped"]), (2, 1))
        self.assertEqual((self.dest / "shared.png").read_bytes(), b"b")
        self.assertEqual((self.dest / "nested/unique.png").read_bytes(), b"unique")
        self.assertEqual((self.dest / "exists.png").read_bytes(), b"old")
        self.assertTrue(result["errors"])

    def test_unsafe_and_missing_paths(self):
        self.mods["a"].files = ["../escape", "/absolute", "C:drive", "C:/drive",
                                r"folder\..\escape", r"\\server\share", "missing"]
        result = self.export()
        self.assertEqual((result["copied"], result["skipped"]), (0, 7))
        self.assertEqual(len(result["errors"]), 7)
        self.assertFalse(self.dest.exists())

    def test_many_errors_are_bounded(self):
        self.mods["a"].files = [f"missing{i}" for i in range(120)]
        result = self.export()
        self.assertEqual(result["skipped"], 120)
        self.assertEqual(len(result["errors"]), 50)
        self.assertEqual(result["errors_omitted"], 70)

    def test_case_and_unicode_destination_aliases_are_ambiguous(self):
        for first, second in (("Texture.png", "texture.png"),
                              ("caf\u00e9.png", "cafe\u0301.png"),
                              ("Stra\u00dfe.png", "STRASSE.png")):
            with self.subTest(first=first, second=second):
                self.mods["a"].files = []
                self.mods["b"].files = []
                self.put("a", first, b"a")
                self.put("b", second, b"b")
                self.choices = {("a", "b", first): "a"}
                result = self.export()
                self.assertEqual((result["copied"], result["skipped"]), (0, 1))
                self.assertIn("ambiguous", result["errors"][0])
                self.assertFalse(self.dest.exists())

    def test_case_and_unicode_choices_map_to_the_same_destination(self):
        self.put("a", "caf\u00e9.png", b"a")
        self.put("b", "caf\u00e9.png", b"b")
        self.choices = {("a", "b", "CAFE\u0301.PNG"): "b"}
        result = self.export()
        self.assertEqual((result["copied"], result["skipped"]), (1, 0))
        self.assertEqual((self.dest / "caf\u00e9.png").read_bytes(), b"b")

    def test_contradictory_alias_choices_are_not_silently_selected(self):
        self.put("a", "caf\u00e9.png", b"a")
        self.put("b", "caf\u00e9.png", b"b")
        self.choices = {("a", "b", "caf\u00e9.png"): "a",
                        ("a", "b", "CAFE\u0301.PNG"): "b"}
        result = self.export()
        self.assertEqual((result["copied"], result["skipped"]), (0, 1))
        self.assertIn("conflicting winners", result["errors"][0])
        self.assertFalse(self.dest.exists())

    def test_ambiguous_duplicates_and_three_way_cycles(self):
        for mod in "abc":
            self.put(mod, "shared.png", mod.encode())
        self.conflicts.extend([SimpleNamespace(mod_a_id="a", mod_b_id="c"),
                               SimpleNamespace(mod_a_id="b", mod_b_id="c")])
        self.choices = {("a", "b", "shared.png"): "a",
                        ("b", "c", "shared.png"): "b",
                        ("a", "c", "shared.png"): "c"}
        result = self.export()
        self.assertEqual((result["copied"], result["skipped"]), (0, 1))
        self.assertIn("ambiguous", result["errors"][0])
        self.choices[("a", "c", "shared.png")] = "a"
        result = self.export()
        self.assertEqual((result["copied"], result["skipped"]), (1, 0))
        self.assertEqual((self.dest / "shared.png").read_bytes(), b"a")

    def test_duplicate_without_choice_and_missing_winner(self):
        self.put("a", "same", b"a")
        self.put("b", "same", b"b")
        self.assertEqual(self.export()["skipped"], 1)
        self.mods["a"].files = []
        self.choices = {("a", "b", "same"): "a"}
        result = self.export()
        self.assertEqual(result["copied"], 0)
        self.assertIn("selected source is missing", result["errors"][0])
        self.mods["b"].files = ["same", "same"]
        self.assertIn("ambiguous", self.export()["errors"][0])

    def test_overlap_in_either_direction(self):
        self.put("a", "file")
        for dest in (Path(self.mods["a"].path), Path(self.mods["a"].path) / "nested",
                     self.root):
            self.dest = dest
            result = self.export()
            self.assertEqual(result["copied"], 0)
            self.assertTrue(any("overlap" in error for error in result["errors"]))

    def test_symlinks_in_source_and_destination(self):
        outside = self.root / "outside"
        outside.mkdir()
        (outside / "file").write_bytes(b"outside")
        try:
            (Path(self.mods["a"].path) / "linked").symlink_to(outside, target_is_directory=True)
        except (OSError, NotImplementedError):
            self.skipTest("symlinks unavailable")
        self.mods["a"].files = ["linked/file"]
        result = self.export()
        self.assertEqual(result["copied"], 0)
        self.assertIn("symlink", result["errors"][0])
        self.mods["a"].files = []
        self.put("b", "linked/file", b"safe")
        self.dest.mkdir()
        (self.dest / "linked").symlink_to(outside, target_is_directory=True)
        result = self.export()
        self.assertEqual(result["copied"], 0)
        self.assertIn("symlink", result["errors"][0])
        self.assertEqual((outside / "file").read_bytes(), b"outside")

    def test_copy_error_cleans_only_our_file(self):
        self.put("a", "file")

        def fail(source, target):
            target.write(b"partial")
            raise OSError("copy failed")

        with patch.object(shutil, "copyfileobj", side_effect=fail):
            result = self.export()
        self.assertEqual((result["copied"], result["skipped"]), (0, 1))
        self.assertFalse((self.dest / "file").exists())
        self.assertIn("copy failed", result["errors"][0])

    def test_destination_created_during_open_is_not_overwritten(self):
        self.put("a", "file")
        original_open = Path.open

        def race(path, mode="r", *args, **kwargs):
            if mode == "xb":
                path.write_bytes(b"other process")
            return original_open(path, mode, *args, **kwargs)

        with patch.object(Path, "open", race):
            result = self.export()
        self.assertEqual((result["copied"], result["skipped"]), (0, 1))
        self.assertEqual((self.dest / "file").read_bytes(), b"other process")

    def test_uncertain_identity_reports_possible_partial_file(self):
        self.put("a", "file")

        def fail(source, target):
            target.write(b"partial")
            raise OSError("copy failed")

        with patch("os.fstat", return_value=SimpleNamespace(st_ino=0, st_dev=0)), \
             patch.object(shutil, "copyfileobj", side_effect=fail):
            result = self.export()
        self.assertIn("partial file may remain", result["errors"][0])
        self.assertEqual((self.dest / "file").read_bytes(), b"partial")

    def test_failed_identity_check_reports_possible_partial_file(self):
        self.put("a", "file")
        with patch("os.fstat", side_effect=OSError("cannot identify")):
            result = self.export()
        self.assertIn("partial file may remain", result["errors"][0])
        self.assertTrue((self.dest / "file").exists())

    @unittest.skipIf(os.name == "nt", "Windows does not replace open files")
    def test_copy_failure_does_not_remove_replaced_destination(self):
        self.put("a", "file")

        def fail(source, target):
            replacement = self.dest / "replacement"
            replacement.write_bytes(b"other process")
            replacement.replace(self.dest / "file")
            raise OSError("copy failed")

        with patch.object(shutil, "copyfileobj", side_effect=fail):
            result = self.export()
        self.assertEqual((self.dest / "file").read_bytes(), b"other process")
        self.assertIn("cleanup not confirmed", result["errors"][0])

    def test_wins_all_updates_hidden_defaults(self):
        self.app = QApplication.instance() or QApplication([])
        names = [f"{i}.png" for i in range(51)]
        self.conflicts[0].conflicting_files = names
        dialog = TextureFilePickerDialog(self.conflicts, self.db)
        self.addCleanup(dialog.close)
        button = next(button for button in dialog.findChildren(QPushButton)
                      if button.text() == "✅ b wins all")
        button.click()
        choices = dialog.get_file_choices()
        self.assertEqual(choices[("a", "b", names[0])], "b")
        self.assertEqual(choices[("a", "b", names[-1])], "b")

    def test_ui_reports_partial_and_unexpected_failure(self):
        pair = self.conflicts[0]
        parent = SimpleNamespace(_texture_conflicts=[pair], db=self.db)
        message_box = ConflictDialog._open_texture_picker.__globals__["QMessageBox"]
        with patch.object(sys.modules["src.ui.widgets"], "TextureFilePickerDialog") as picker, \
             patch.object(message_box, "warning") as warning, \
             patch.object(message_box, "information") as information:
            dialog = picker.return_value
            dialog.exec.return_value = QDialog.DialogCode.Accepted
            dialog.write_merged.return_value = {
                "dest": str(self.dest), "copied": 1, "skipped": 1, "errors": ["file: exists"]}
            ConflictDialog._open_texture_picker(parent)
            self.assertIn("Files copied: 1", warning.call_args.args[2])
            self.assertIn("file: exists", warning.call_args.args[2])
            information.assert_not_called()
            dialog.write_merged.side_effect = OSError("failure")
            dialog.dest_dir.return_value = str(self.dest)
            ConflictDialog._open_texture_picker(parent)
            self.assertIn("Some files may already have been copied", warning.call_args.args[2])

    def test_ui_picker_uses_reimported_widgets_module(self):
        method = ConflictDialog._open_texture_picker
        spec = importlib.util.spec_from_file_location("src.ui.widgets", method.__globals__["__file__"])
        reimported = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(reimported)
        self.assertIsNot(method.__globals__, reimported.__dict__)
        parent = SimpleNamespace(_texture_conflicts=self.conflicts, db=self.db)
        original_picker = MagicMock()
        message_box = method.__globals__["QMessageBox"]
        with patch.dict(sys.modules, {"src.ui.widgets": reimported}), \
             patch.dict(method.__globals__, {"TextureFilePickerDialog": original_picker}), \
             patch.object(reimported, "TextureFilePickerDialog") as picker, \
             patch.object(message_box, "warning"):
            picker.return_value.exec.return_value = QDialog.DialogCode.Accepted
            picker.return_value.write_merged.return_value = {
                "dest": str(self.dest), "copied": 0, "skipped": 1, "errors": ["file: exists"]}
            method(parent)
        picker.assert_called_once_with(self.conflicts, self.db, parent)
        original_picker.assert_not_called()


if __name__ == "__main__":
    unittest.main()
