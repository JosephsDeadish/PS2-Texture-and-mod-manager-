import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from src.core.portable_manifest import ManifestError, PortableManifest


def manifest(*textures, **sections):
    return {
        "manifest_version": 1,
        "source_catalog_id": "synthetic-source",
        "folders": [],
        "textures": list(textures),
        **sections,
    }


def texture(id, serial="SLUS-00001", identifier="abcd", explicit=True, **extra):
    return {
        "id": id, "game_serial": serial, "pcsx2_identifier": identifier,
        "pcsx2_identifier_explicit": explicit, "file_name": "different.png",
        "description": "A texture", **extra,
    }


def parse(value):
    return PortableManifest.from_bytes(json.dumps(value).encode("utf-8"))


class PortableManifestTests(unittest.TestCase):
    def test_exact_game_and_explicit_identifier_only(self):
        index = parse(manifest(
            texture("first", file_sha256="a" * 64),
            texture("other-game", serial="SLES-00001", file_sha256="a" * 64),
            texture("inferred", identifier="guess", explicit=False),
            {"id": "missing-flag", "game_serial": "SLUS-00001",
             "pcsx2_identifier": "missing"},
            texture("unassigned", serial="", identifier="abcd"),
        ))
        result = index.lookup("slus-00001", "ABCD")
        self.assertEqual([m.texture["id"] for m in result.matches], ["first"])
        self.assertFalse(result.ambiguous)
        self.assertEqual(index.lookup("SLES-00001", "abcd").matches[0].texture["id"], "other-game")
        for serial, identifier in [
            ("SLUS-00002", "abcd"), ("SLUS-00001", "guess"),
            ("SLUS-00001", "missing"), ("SLUS-00001", "different.png"),
            ("SLUS-00001", "a" * 64), ("", "abcd"),
            ("SLUS00001", "abcd"), ("SLUS-00001", " abcd"),
        ]:
            self.assertEqual(index.lookup(serial, identifier).matches, ())

    def test_ambiguity_preserves_release_and_relationship_metadata(self):
        value = manifest(
            texture("t1", executable_crc="12345678", region="A", revision="1",
                    related=[{"id": "t2", "relation": "lod"}],
                    metadata={"lod": {"level": 1}}),
            texture("t2", executable_crc="ABCDEF12", region="B", revision="2"),
            entities=[{"id": "e1", "entity_type": "character", "metadata": {"a": 1}}],
            roles=[{"id": "r1", "name": "diffuse"}],
            categories=[{"id": "c1", "parent_id": None}],
            contributors=[{"id": "p1", "display_name": "Contributor"}],
            texture_entity_associations=[{"id": "a1", "texture_id": "t1",
                                          "entity_id": "e1", "role_id": "r1",
                                          "contributor_id": "p1",
                                          "metadata": {"lod": 2}}],
            texture_categories=[{"texture_id": "t1", "category_id": "c1",
                                 "contributor_id": "p1"}],
            atlas_regions=[{"id": "region", "texture_id": "t1", "metadata": {"lod": 3}}],
            entity_relationships=[{"source_entity_id": "e1", "target_entity_id": "e2",
                                   "relation_type": "related", "metadata": {"x": 1}}],
            revisions=[{"texture_id": "t1", "contributor_id": "p1",
                        "payload": {"lod": 4}}],
        )
        index = parse(value)
        result = index.lookup("SLUS-00001", "abcd")
        self.assertTrue(result.ambiguous)
        self.assertEqual([m.texture["executable_crc"] for m in result.matches],
                         ["12345678", "ABCDEF12"])
        self.assertEqual(result.matches[0].texture["related"][0]["relation"], "lod")
        self.assertEqual(index.collections["texture_entity_associations"][0]["metadata"]["lod"], 2)
        self.assertEqual(index.collections["entity_relationships"][0]["metadata"]["x"], 1)
        self.assertEqual(index.collections["revisions"][0]["payload"]["lod"], 4)
        with self.assertRaises(TypeError):
            result.matches[0].texture["metadata"]["lod"]["level"] = 99
        with self.assertRaises(TypeError):
            index.collections["entities"] = ()

    def test_file_load_is_read_only(self):
        with tempfile.TemporaryDirectory(dir=".") as directory:
            path = Path(directory) / "manifest.json"
            original = json.dumps(manifest(texture("t"))).encode()
            path.write_bytes(original)
            index = PortableManifest.load(path)
            self.assertEqual(index.source_catalog_id, "synthetic-source")
            self.assertEqual(path.read_bytes(), original)
            with self.assertRaises(ManifestError):
                PortableManifest.load(directory)
            with patch("src.core.portable_manifest.os.open", side_effect=PermissionError):
                with self.assertRaisesRegex(ManifestError, "regular file"):
                    PortableManifest.load(directory)
                with self.assertRaises(PermissionError):
                    PortableManifest.load(path)

    def test_optional_source_and_unassigned_textures_remain_unindexed(self):
        unassigned = texture("missing")
        del unassigned["game_serial"]
        value = manifest(texture("assigned"), unassigned,
                         texture("empty", serial=""), texture("null", serial=None))
        del value["source_catalog_id"]
        index = parse(value)
        self.assertEqual(index.source_catalog_id, "")
        self.assertNotIn("source_catalog_id", index.data)
        self.assertEqual(index.unindexed_texture_count, 3)
        self.assertEqual(len(index.collections["textures"]), 4)
        self.assertEqual([m.texture["id"] for m in index.lookup("SLUS-00001", "abcd").matches],
                         ["assigned"])
        self.assertEqual(index.lookup("", "abcd").matches, ())
        for source in (None, ""):
            value["source_catalog_id"] = source
            self.assertEqual(parse(value).source_catalog_id, "")

    def test_rejects_bad_schema_and_ambiguous_json(self):
        invalid = [
            b'{"manifest_version":1,"manifest_version":1}',
            b'{"manifest_version":NaN}',
            b"\xff",
            json.dumps(manifest(texture("t"), categories={})).encode(),
            json.dumps(manifest(texture("t"), texture("t"))).encode(),
            json.dumps(manifest(texture("t", explicit=1))).encode(),
            json.dumps(manifest(texture("t", serial="not-a-serial"))).encode(),
            json.dumps(manifest(texture("t", serial=1))).encode(),
            json.dumps(manifest(source_catalog_id=42)).encode(),
            json.dumps({**manifest(), "manifest_version": True}).encode(),
            json.dumps(manifest(texture("t", metadata={"invalid": float("inf")}))).encode(),
        ]
        for raw in invalid:
            with self.subTest(raw=raw):
                with self.assertRaises(ManifestError):
                    PortableManifest.from_bytes(raw)

    def test_limits_apply_to_input_and_nested_metadata(self):
        with patch("src.core.portable_manifest.MAX_MANIFEST_BYTES", 10):
            with self.assertRaises(ManifestError):
                PortableManifest.from_bytes(b" " * 11)
        nested = {}
        for _ in range(35):
            nested = {"next": nested}
        with self.assertRaises(ManifestError):
            parse(manifest(texture("t", metadata=nested)))
        with patch("src.core.portable_manifest.MAX_JSON_VALUES", 4):
            with self.assertRaises(ManifestError):
                parse(manifest(texture("t")))


if __name__ == "__main__":
    unittest.main()
