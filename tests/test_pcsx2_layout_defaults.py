"""Compatibility-preserving modern PCSX2 folder defaults."""

import tempfile
import unittest
from pathlib import Path

from src.core.pcsx2_layout import PCSX2_HIERARCHY, create_pcsx2_directories


class Pcsx2LayoutDefaultsTests(unittest.TestCase):
    def test_scaffolds_modern_defaults_without_replacing_legacy_data_or_ini(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            legacy = root / "savestates"
            legacy.mkdir()
            state = legacy / "existing.p2s"
            state.write_bytes(b"existing state")
            ini = root / "inis" / "PCSX2.ini"
            ini.parent.mkdir()
            contents = "[Folders]\nSavestates=/custom/states\n"
            ini.write_text(contents, encoding="utf-8")

            create_pcsx2_directories(str(root))

            for name in ("sstates", "snaps", "gamesettings"):
                self.assertIn(name, PCSX2_HIERARCHY)
                self.assertTrue((root / name).is_dir())
            self.assertEqual(state.read_bytes(), b"existing state")
            self.assertEqual(ini.read_text(encoding="utf-8"), contents)
            self.assertEqual(create_pcsx2_directories(str(root)), [])
