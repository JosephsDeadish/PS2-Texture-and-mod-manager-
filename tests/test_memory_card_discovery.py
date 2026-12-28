import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from src.core.memory_card import discover_memcards


class MemoryCardDiscoveryTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)

    def card(self, directory, filename, content=b""):
        directory.mkdir(parents=True, exist_ok=True)
        path = directory / filename
        path.write_bytes(content)
        return str(path.resolve())

    def test_finds_configured_portable_and_custom_images_once(self):
        configured = self.root / "configured"
        portable_root = self.root / "portable"
        portable = portable_root / "memcards"
        custom = self.root / "custom"
        configured_card = self.card(configured, "configured.ps2")
        portable_card = self.card(portable, "portable.mcd")
        custom_card = self.card(custom, "custom.bin")
        config = SimpleNamespace(
            memcards_path=str(configured),
            pcsx2_path=str(portable_root),
        )

        with patch(
            "src.core.pcsx2_layout.find_pcsx2_config_dirs", return_value=[]
        ):
            result = discover_memcards(config, [str(custom), str(configured)])

        self.assertEqual(
            {str(Path(path).resolve()) for path in result.cards},
            {configured_card, portable_card, custom_card},
        )
        self.assertEqual(len(result.cards), 3)
        self.assertTrue(all(item.status == "available" for item in result.directories))

    def test_finds_standard_installation_images(self):
        standard_root = self.root / "pcsx2"
        standard_card = self.card(standard_root / "memcards", "Mcd001.ps2")

        with patch(
            "src.core.pcsx2_layout.find_pcsx2_config_dirs",
            return_value=[str(standard_root)],
        ):
            result = discover_memcards(SimpleNamespace(), [])

        self.assertEqual(
            [str(Path(path).resolve()) for path in result.cards], [standard_card],
        )
        self.assertEqual(result.directories[0].source, "standard PCSX2 installation")

    def test_finds_memory_cards_in_ini_configured_external_directory(self):
        config_root = self.root / "PCSX2 Config"
        external = self.root / "external" / "PS2 Memory Cards"
        external_card = self.card(external, "Mcd001.ps2")
        ini = config_root / "inis" / "PCSX2.ini"
        ini.parent.mkdir(parents=True)
        ini.write_text(
            "[Folders]\nMemoryCards = ../external/PS2 Memory Cards\n",
            encoding="utf-8",
        )

        with patch(
            "src.core.pcsx2_layout.find_pcsx2_config_dirs",
            return_value=[str(config_root)],
        ):
            result = discover_memcards(
                SimpleNamespace(pcsx2_path=str(config_root), memcards_path=""),
            )

        self.assertIn(str(Path(external_card).resolve()), {
            str(Path(path).resolve()) for path in result.cards
        })
        self.assertIn(
            "PCSX2-configured memory-card directory",
            {entry.source for entry in result.directories},
        )
        self.assertEqual(ini.read_text(encoding="utf-8"),
                         "[Folders]\nMemoryCards = ../external/PS2 Memory Cards\n")

    def test_inis_selected_root_resolves_custom_cards_from_data_root(self):
        config_root = self.root / "PCSX2"
        inis_root = config_root / "inis"
        inis_root.mkdir(parents=True)
        external = self.root / "shared cards"
        external_card = self.card(external, "card.ps2")
        (inis_root / "PCSX2.ini").write_text(
            "[Folders]\nMemoryCards = ../shared cards\n",
            encoding="utf-8",
        )

        with patch(
            "src.core.pcsx2_layout.find_pcsx2_config_dirs", return_value=[]
        ):
            result = discover_memcards(
                SimpleNamespace(pcsx2_path=str(inis_root), memcards_path=""),
            )

        self.assertIn(str(Path(external_card).resolve()), {
            str(Path(path).resolve()) for path in result.cards
        })
        self.assertNotIn(
            str((inis_root / "memcards").resolve()),
            {entry.path for entry in result.directories},
        )

    def test_reports_missing_and_inaccessible_directories(self):
        missing = self.root / "missing"
        inaccessible = self.root / "inaccessible"
        inaccessible.mkdir()
        config = SimpleNamespace(memcards_path=str(missing), pcsx2_path="")
        original_scandir = __import__("os").scandir

        def scan(path):
            if path == str(inaccessible):
                raise PermissionError("permission denied")
            return original_scandir(path)

        with patch(
            "src.core.pcsx2_layout.find_pcsx2_config_dirs", return_value=[]
        ), patch("src.core.memory_card.os.scandir", side_effect=scan):
            result = discover_memcards(config, [str(inaccessible)])

        by_path = {Path(item.path): item for item in result.directories}
        self.assertEqual(by_path[missing].status, "missing")
        self.assertEqual(by_path[inaccessible].status, "inaccessible")
        self.assertIn("permission denied", by_path[inaccessible].diagnostic)

    def test_includes_malformed_known_extension_for_visible_diagnostics(self):
        directory = self.root / "cards"
        malformed = self.card(directory, "broken.ps2", b"not a card")
        config = SimpleNamespace(memcards_path=str(directory), pcsx2_path="")

        with patch(
            "src.core.pcsx2_layout.find_pcsx2_config_dirs", return_value=[]
        ):
            result = discover_memcards(config)

        self.assertEqual(
            [str(Path(path).resolve()) for path in result.cards], [malformed],
        )

    def test_reports_folder_based_card_candidates_as_unsupported(self):
        directory = self.root / "cards"
        (directory / "folder-card.ps2").mkdir(parents=True)
        config = SimpleNamespace(memcards_path=str(directory), pcsx2_path="")

        with patch(
            "src.core.pcsx2_layout.find_pcsx2_config_dirs", return_value=[]
        ):
            result = discover_memcards(config)

        self.assertEqual(result.cards, [])
        unsupported, = [
            item for item in result.directories if item.status == "unsupported"
        ]
        self.assertIn("Folder-based", unsupported.diagnostic)


if __name__ == "__main__":
    unittest.main()
