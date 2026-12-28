"""Structural PNACH comparisons do not infer runtime behavior."""

import unittest

from src.core.pnach import compare_pnach_files, parse_pnach_text


class TestPnachComparison(unittest.TestCase):
    def compare(self, a, b, crc_a="", crc_b=""):
        return compare_pnach_files(
            parse_pnach_text(a, game_crc=crc_a),
            parse_pnach_text(b, game_crc=crc_b),
        )

    def test_duplicates_and_identical_sets_ignore_format_order_and_comments(self):
        a = ("// heading\npatch=1,ee,100,word,00000001 // first\n"
             "patch=0,IOP,2,byte,0f\npatch=1,EE,100,word,1\n")
        b = ("patch=0,iop,00000002,BYTE,F\n\n"
             "patch=1,EE,00000100,word,1 // second\n")
        findings = self.compare(a, b)
        self.assertEqual([f.kind for f in findings].count("identical_code_set"), 1)
        duplicates = [f for f in findings if f.kind == "duplicate_line"]
        self.assertEqual([(f.line_a, f.line_b) for f in duplicates], [(2, 3), (3, 1), (4, 3)])
        self.assertTrue(all(f.certainty == "confirmed" for f in duplicates))
        self.assertFalse(any(f.kind.startswith("write_") for f in findings))

    def test_empty_or_unsupported_content_does_not_establish_identical_sets(self):
        self.assertEqual(self.compare("// only comments\n", "// other\n"), [])
        a = "patch=1,EE,100,byte,1\nunknown=foo\n"
        b = "patch=1,EE,100,byte,1\nunknown=bar\n"
        findings = self.compare(a, b)
        self.assertEqual([f.kind for f in findings], ["duplicate_line"])

    def test_crc_mismatch_requires_two_known_different_crcs(self):
        for crcs, expected in [
            (("ABCD1234", "abcd1234"), False),
            (("", "ABCD1234"), False),
            (("ABCD1234", "12345678"), True),
        ]:
            with self.subTest(crcs=crcs):
                findings = self.compare("", "", *crcs)
                self.assertEqual(bool(findings), expected)
                if expected:
                    self.assertEqual((findings[0].kind, findings[0].certainty),
                                     ("crc_mismatch", "confirmed"))

    def test_direct_writes_compare_overlapping_little_endian_bytes(self):
        a = "patch=1,EE,100,word,11223344\n"
        b = ("patch=1,EE,101,short,2233\n"
             "patch=1,EE,102,short,FFFF\n"
             "patch=1,EE,104,byte,FF\n")
        findings = self.compare(a, b)
        self.assertEqual(
            [(f.kind, f.certainty, f.address, f.line_b) for f in findings],
            [("write_overlap", "potential", "00000101", 1),
             ("write_conflict", "confirmed", "00000102", 2)],
        )
        self.assertIn("runtime conflict is possible", findings[1].message)

    def test_same_address_different_width_or_value_and_double(self):
        a = "patch=1,EE,100,double,1122334455667788\n"
        b = ("patch=1,EE,100,byte,88\n"
             "patch=1,EE,107,byte,12\n")
        findings = self.compare(a, b)
        self.assertEqual([f.kind for f in findings], ["write_overlap", "write_conflict"])
        self.assertEqual(findings[1].address, "00000107")

    def test_unsupported_invalid_disabled_and_other_processor_are_not_writes(self):
        a = "patch=1,EE,100,word,12345678\n"
        for line in (
            "patch=0,EE,100,word,FFFFFFFF",
            "patch=1,IOP,100,word,FFFFFFFF",
            "patch=1,EE,100,extended,FFFFFFFF",
            "patch=1,EE,100,unknown,FFFFFFFF",
            "patch=1,VU,100,word,FFFFFFFF",
            "patch=2,EE,100,word,FFFFFFFF",
            "patch=1,EE,100,byte,100",
        ):
            with self.subTest(line=line):
                self.assertEqual(self.compare(a, line), [])
        self.assertEqual(self.compare(
            "patch=1,IOP,001FFFFF,short,FFFF",
            "patch=1,IOP,001FFFFF,byte,00",
        ), [])

    def test_comparison_does_not_mutate_parsed_files(self):
        a = parse_pnach_text("// comment\npatch=1,EE,100,byte,1\n")
        b = parse_pnach_text("patch=1,EE,100,byte,2\n")
        before = (a.to_text(), b.to_text())
        compare_pnach_files(a, b)
        self.assertEqual((a.to_text(), b.to_text()), before)


if __name__ == "__main__":
    unittest.main()
