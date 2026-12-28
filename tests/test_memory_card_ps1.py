"""PS1 checks against a synthetic card made by an independent implementation."""

import base64
import hashlib
import tempfile
import unittest
import zlib
from pathlib import Path

from src.core.memory_card import card_file_identity
from src.core.memory_card_ps1 import PS1CardError, export_ps1_mcs, inspect_ps1_card


# Created with ps1_memcard_lib mc_blank/mc_import at e392139154a0e066ea5a1a3ece4f3f9a1cadca14.
# It is a synthetic two-block fixture, not evidence of real-game interoperability.
_REFERENCE = (
    "eNrt2bENwjAQQFHDAJEoGYICAj3GtCmQwwhMAANlUyMEM+Sk8F5xcvd9kjsPJUXq"
    "bp95TmmVLrmWe93tD/3xNFt/W3+H1kL2r1Nsf9LX19fX/89+a99yUD/p6+vr6+vr"
    "6+sDAACwREPw/3stm/X4eL6iLnDNY/YKAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA"
    "AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA"
    "AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAGAZ"
    "3hIYrIo="
)
_REFERENCE_MCS_SHA256 = "e8aa786ede858c8d34a1d4ebe55156f796ae277529e9f9bb983587b8e472bfaf"


def reference_card():
    return zlib.decompress(base64.b64decode(_REFERENCE))


def fix_checksum(data, frame):
    offset = frame * 128
    value = 0
    for byte in data[offset:offset + 127]:
        value ^= byte
    data[offset + 127] = value


class PS1CardTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.card = self.root / "card.mcr"
        self.card.write_bytes(reference_card())

    def test_reference_card_and_independent_mcs_export(self):
        original = self.card.read_bytes()
        inspection = inspect_ps1_card(self.card)
        self.assertEqual(inspection.free_blocks, 13)
        save, = inspection.saves
        self.assertEqual((save.dir_name, save.name, save.blocks, save.size_bytes),
                         ("BASCUS-12345", "Test", (1, 2), 16384))
        target = self.root / "save.mcs"
        export_ps1_mcs(self.card, save.dir_name, target)
        self.assertEqual(hashlib.sha256(target.read_bytes()).hexdigest(), _REFERENCE_MCS_SHA256)
        with self.assertRaises(PS1CardError):
            export_ps1_mcs(self.card, save.dir_name, target)
        self.assertEqual(self.card.read_bytes(), original)
        self.assertEqual(hashlib.sha256(target.read_bytes()).hexdigest(), _REFERENCE_MCS_SHA256)

    def test_corruption_and_remapped_sectors_fail_closed(self):
        for mutation in ("checksum", "loop", "orphan", "remapped", "length"):
            data = bytearray(reference_card())
            if mutation == "checksum":
                data[128 + 10] ^= 1
            elif mutation == "loop":
                data[128 + 8:128 + 10] = b"\x00\x00"
                fix_checksum(data, 1)
            elif mutation == "orphan":
                data[3 * 128] = 0x52
                fix_checksum(data, 3)
            elif mutation == "remapped":
                data[16 * 128:16 * 128 + 4] = b"\x40\0\0\0"
                fix_checksum(data, 16)
            else:
                data.pop()
            self.card.write_bytes(data)
            with self.subTest(mutation=mutation), self.assertRaises(PS1CardError):
                export_ps1_mcs(self.card, "BASCUS-12345", self.root / "out.mcs")
            self.assertFalse((self.root / "out.mcs").exists())

    def test_selected_id_must_still_exist(self):
        with self.assertRaises(PS1CardError):
            export_ps1_mcs(self.card, "MISSING", self.root / "out.mcs")
        self.assertFalse((self.root / "out.mcs").exists())

    def test_fragmented_chain_and_stale_identity(self):
        data = bytearray(reference_card())
        data[4 * 8192:5 * 8192] = data[2 * 8192:3 * 8192]
        data[4 * 128:5 * 128] = data[2 * 128:3 * 128]
        data[2 * 128:3 * 128] = data[3 * 128:4 * 128]
        data[128 + 8:128 + 10] = b"\x03\0"
        fix_checksum(data, 1)
        self.card.write_bytes(data)
        self.assertEqual(inspect_ps1_card(self.card).saves[0].blocks, (1, 4))
        target = self.root / "fragmented.mcs"
        identity = card_file_identity(str(self.card))
        export_ps1_mcs(self.card, "BASCUS-12345", target, expected_identity=identity)
        self.assertEqual(hashlib.sha256(target.read_bytes()).hexdigest(), _REFERENCE_MCS_SHA256)
        data[-1] ^= 1
        self.card.write_bytes(data)
        with self.assertRaises(PS1CardError):
            export_ps1_mcs(self.card, "BASCUS-12345", self.root / "stale.mcs",
                           expected_identity=identity)
        self.assertFalse((self.root / "stale.mcs").exists())


if __name__ == "__main__":
    unittest.main()
