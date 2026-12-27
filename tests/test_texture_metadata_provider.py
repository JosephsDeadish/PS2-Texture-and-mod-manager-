import json
import shutil
import threading
import unittest
import uuid
from pathlib import Path
from unittest.mock import patch

from src.core.texture_metadata_provider import (
    OfflineTextureMetadataLibrary, TextureMetadataQuery, TextureMetadataRecord,
)


IDENTIFIER = "12345678-1234567890abcdef-12345678"
FILENAME = IDENTIFIER + ".png"
SERIAL = "SLUS-12345"


def texture(id="one", **changes):
    return {"id": id, "game_serial": SERIAL, "pcsx2_identifier": IDENTIFIER,
            "pcsx2_identifier_explicit": True, "file_name": FILENAME,
            "name": "Door", "description": "Entrance", **changes}


def manifest(source="catalog", textures=None, **extra):
    return {"manifest_version": 1, "source_catalog_id": source,
            "textures": [texture()] if textures is None else textures, **extra}


class LibraryTests(unittest.TestCase):
    def setUp(self):
        self.directory = Path.cwd() / (".metadata-test-" + uuid.uuid4().hex)
        self.directory.mkdir()
        self.source = self.directory / "source.json"
        self.store = self.directory / "store"
        self.query = TextureMetadataQuery(SERIAL, FILENAME)

    def tearDown(self):
        shutil.rmtree(self.directory)

    def write(self, data):
        self.source.write_text(json.dumps(data), encoding="utf-8")
        return self.source

    def test_roundtrip_refresh_remove_and_default_constructor(self):
        library = OfflineTextureMetadataLibrary(self.store)
        self.assertEqual(TextureMetadataRecord("n", "d", "p", "s").entity_id, "")
        self.assertEqual(library.find(self.query), [])
        document = manifest(entities=[{"id": "e", "name": "Gate", "metadata": {"x": 1}}],
                            texture_entity_associations=[{"texture_id": "one", "entity_id": "e", "role_id": "diffuse"}])
        self.assertEqual(library.import_manifest(self.write(document)), "catalog")
        result = library.find(self.query)
        self.assertEqual((result[0].entity_id, result[0].role, result[0].provenance), ("e", "diffuse", "catalog"))
        self.assertEqual(library.list_manifest_ids(), ("catalog",))
        persisted = OfflineTextureMetadataLibrary(self.store)
        self.assertEqual(persisted.find(self.query), result)
        self.assertEqual(persisted.get_manifest("catalog").collections["entities"][0]["metadata"]["x"], 1)
        with self.assertRaises(TypeError):
            persisted.get_manifest("catalog").data["source_catalog_id"] = "changed"
        library.import_manifest(self.write(manifest(textures=[texture(description="Refresh")])))
        self.assertEqual(library.find(self.query)[0].description, "Refresh")
        self.assertTrue(persisted.remove_manifest("catalog"))
        self.assertFalse(persisted.remove_manifest("catalog"))
        self.assertEqual(OfflineTextureMetadataLibrary(self.store).find(self.query), [])
        with patch("src.core.texture_metadata_provider.config_manager.get_data_dir", return_value=self.directory):
            self.assertEqual(OfflineTextureMetadataLibrary().path, self.directory / "texture_metadata")

    def test_explicit_identifier_filename_and_scope(self):
        rows = [texture("good", executable_crc="aabbccdd"),
                texture("other", executable_crc="11223344", description="Another release"),
                texture("generic", description="Generic"),
                texture("inferred", pcsx2_identifier_explicit=False, description="secret"),
                texture("different", file_name=IDENTIFIER + ".dds", description="dds"),
                texture("unrelated", pcsx2_identifier="other", description="not the identifier"),
                texture("another-game", game_serial="SLES-12345", description="another game")]
        lib = OfflineTextureMetadataLibrary(self.store)
        lib.import_manifest(self.write(manifest(textures=rows)))
        matches = lib.find(TextureMetadataQuery(SERIAL.lower(), FILENAME.upper()))
        self.assertEqual(
            {m.description for m in matches},
            {"Entrance", "Another release", "Generic", "dds"},
        )
        self.assertTrue(all(m.ambiguous for m in matches))
        exact = lib.find(TextureMetadataQuery(SERIAL, FILENAME, "AABBCCDD"))
        self.assertEqual({m.description for m in exact}, {"Entrance", "Generic", "dds"})
        self.assertEqual(lib.find(TextureMetadataQuery(SERIAL, "guess.png")), [])
        self.assertEqual(lib.find(TextureMetadataQuery("SLUS-99999", FILENAME)), [])
        lib.import_manifest(self.write(manifest(textures=[rows[0]])))
        self.assertTrue(lib.find(self.query)[0].ambiguous)
        self.assertTrue(lib.find(TextureMetadataQuery(SERIAL, FILENAME, None))[0].ambiguous)
        self.assertFalse(lib.find(TextureMetadataQuery(SERIAL, FILENAME, "AABBCCDD"))[0].ambiguous)
        self.assertEqual(lib.find(TextureMetadataQuery(SERIAL, FILENAME, "11223344")), [])

    def test_companion_export_identity_release_and_lod_association(self):
        target_id = "F00D0001"
        source = manifest(
            textures=[texture(
                "exported-texture", file_name="lod-01.png",
                pcsx2_identifier=target_id, game="Fable of the Amber Vale",
                executable_crc="F1C71001", region="NTSC-U", revision="1.00",
            )],
            contributors=[{"id": "curator", "display_name": "Fixture Curator"}],
            roles=[
                {"id": "lod-member", "name": "LOD family member"},
                {"id": "diffuse", "name": "Diffuse"},
            ],
            entities=[
                {"id": "wall", "name": "Exterior wall"},
                {"id": "family", "name": "Tor House wall LOD family",
                 "metadata": {"lod_release_game_id": "serial:SLUS-12345|F1C71001|ntsc-u|1.00"}},
            ],
            categories=[
                {"id": "architecture", "name": "Architecture"},
                {"id": "building", "name": "Buildings", "parent_id": "architecture"},
            ],
            texture_entity_associations=[
                {"id": "wall-link", "texture_id": "exported-texture",
                 "entity_id": "wall", "role_id": "diffuse",
                 "contributor_id": "curator"},
                {"id": "lod-link", "texture_id": "exported-texture",
                 "entity_id": "family", "role_id": "lod-member",
                 "metadata": {"lod_order": 0, "lod_member_role": "High-detail"}},
            ],
            texture_categories=[
                {"texture_id": "exported-texture", "category_id": "building"},
            ],
            entity_relationships=[
                {"source_entity_id": "wall", "target_entity_id": "building",
                 "relation_type": "part of"},
            ],
        )
        library = OfflineTextureMetadataLibrary(self.store)
        library.import_manifest(self.write(source))

        claims = library.find(TextureMetadataQuery(
            SERIAL, "F00D0001.png", "F1C71001", "NTSC-U", "1.00",
        ))
        self.assertEqual(len(claims), 3)
        lod = next(claim for claim in claims if claim.lod_family)
        self.assertEqual(lod.lod_family, "family")
        self.assertEqual(lod.lod_family_name, "Tor House wall LOD family")
        self.assertEqual(lod.role_name, "LOD family member")
        self.assertEqual(lod.release_region, "NTSC-U")
        self.assertEqual(lod.release_revision, "1.00")
        self.assertEqual(lod.game_name, "Fable of the Amber Vale")
        self.assertEqual(lod.release_crc, "F1C71001")
        self.assertEqual(lod.provenance, "catalog")
        self.assertTrue(all(not claim.ambiguous for claim in claims))
        wall = next(claim for claim in claims if claim.entity_id == "wall")
        self.assertEqual(wall.provenance, "catalog / Fixture Curator")
        self.assertIn('"relation_type": "part of"', wall.entity_relationships[0])
        category = next(claim for claim in claims if claim.category)
        self.assertEqual((category.category_name, category.category_parents), ("Buildings", ("architecture",)))
        self.assertEqual(
            library.find(TextureMetadataQuery(SERIAL, "F00D0001.png", "F1C71001", "PAL", "1.00")),
            [],
        )
        self.assertTrue(all(claim.ambiguous for claim in library.find(
            TextureMetadataQuery(SERIAL, "F00D0001.png")
        )))

        source["textures"][0]["description"] = "Refreshed from companion export"
        library.import_manifest(self.write(source))
        self.assertEqual(
            {claim.description for claim in library.find(
                TextureMetadataQuery(SERIAL, "F00D0001.png", "F1C71001")
            )},
            {"Refreshed from companion export"},
        )

    def test_independent_sources_and_contributor_disagreement(self):
        data = manifest(contributors=[{"id": "a", "display_name": "Alice"}, {"id": "b", "display_name": "Bob"}],
                        texture_entity_associations=[{"texture_id": "one", "entity_id": "e1", "contributor_id": "a"},
                                                     {"texture_id": "one", "entity_id": "e2", "contributor_id": "b"}])
        lib = OfflineTextureMetadataLibrary(self.store)
        lib.import_manifest(self.write(data))
        lib.import_manifest(self.write(manifest("second", source_reference="source-url")))
        found = lib.find(self.query)
        self.assertEqual(len(found), 3)
        self.assertTrue(all(record.ambiguous for record in found))
        self.assertEqual({r.provenance for r in found}, {"catalog / Alice", "catalog / Bob", "second"})
        self.assertEqual(next(r for r in found if r.manifest_id == "second").source_reference, "source-url")
        self.assertTrue(lib.remove_manifest("second"))
        self.assertEqual(len(lib.find(self.query)), 2)

    def test_complementary_annotations_and_explicit_names(self):
        data = manifest(
            entities=[{"id": "e", "name": "Gate"}],
            roles=[{"id": "r", "name": "Diffuse"}],
            categories=[{"id": "c", "name": "Stone", "parent_id": "p"},
                        {"id": "p", "name": "Materials"}],
            entity_relationships=[{"source_entity_id": "e", "target_entity_id": "other",
                                   "relation_type": "related"}],
            texture_entity_associations=[{"texture_id": "one", "entity_id": "e", "role_id": "r"}],
            texture_categories=[{"texture_id": "one", "category_id": "c"}])
        lib = OfflineTextureMetadataLibrary(self.store)
        lib.import_manifest(self.write(data))
        entity, category = lib.find(self.query)
        self.assertFalse(entity.ambiguous)
        self.assertFalse(category.ambiguous)
        self.assertEqual((entity.entity_name, entity.role_name), ("Gate", "Diffuse"))
        self.assertIn('"target_entity_id": "other"', entity.entity_relationships[0])
        self.assertEqual((category.category_name, category.category_parents), ("Stone", ("p",)))
        data["texture_entity_associations"].append({"texture_id": "one", "entity_id": "different"})
        lib.import_manifest(self.write(data))
        self.assertTrue(all(item.ambiguous for item in lib.find(self.query)))

    def test_atomic_failure_and_corruption_fail_closed(self):
        lib = OfflineTextureMetadataLibrary(self.store)
        lib.import_manifest(self.write(manifest()))
        old = (self.store / "library.json").read_bytes()
        self.write(manifest(textures=[texture(description="new")]))
        with patch("src.core.texture_metadata_provider.os.replace", side_effect=OSError("failed")):
            with self.assertRaises(OSError):
                lib.import_manifest(self.source)
            with self.assertRaises(OSError):
                lib.remove_manifest("catalog")
        self.assertEqual((self.store / "library.json").read_bytes(), old)
        self.assertEqual(lib.find(self.query)[0].description, "Entrance")
        self.assertEqual(list(self.store.glob(".library-*.tmp")), [])
        self.source.write_text('{"manifest_version":1,"manifest_version":1}', encoding="utf-8")
        with self.assertRaises(ValueError):
            lib.import_manifest(self.source)
        (self.store / "library.json").write_text('{"version":1,"manifests":[{}]}', encoding="utf-8")
        with self.assertRaises(ValueError):
            OfflineTextureMetadataLibrary(self.store)
        with self.assertRaises(ValueError):
            lib.remove_manifest("catalog")
        self.assertEqual(lib.find(self.query)[0].description, "Entrance")

    def test_thousands_and_bounds(self):
        rows = [texture(str(i), game_serial="SLUS-12345", pcsx2_identifier=f"{i:08x}-1234567890abcdef-12345678",
                        file_name=f"{i:08x}-1234567890abcdef-12345678.png") for i in range(5000)]
        lib = OfflineTextureMetadataLibrary(self.store)
        lib.import_manifest(self.write(manifest(textures=rows)))
        q = TextureMetadataQuery(SERIAL, rows[-1]["file_name"])
        self.assertEqual(lib.find(q)[0].texture_id, "4999")
        self.assertEqual(OfflineTextureMetadataLibrary(self.store).find(q)[0].texture_id, "4999")
        with patch("src.core.texture_metadata_provider.MAX_RECORDS", 10):
            with self.assertRaises(ValueError):
                lib.import_manifest(self.source)
        with patch("src.core.texture_metadata_provider.MAX_STORE_BYTES", 20):
            with self.assertRaises(ValueError):
                OfflineTextureMetadataLibrary(self.store)

    def test_instances_merge_writes_under_lock(self):
        first = OfflineTextureMetadataLibrary(self.store)
        second = OfflineTextureMetadataLibrary(self.store)
        first.import_manifest(self.write(manifest("first")))
        second.import_manifest(self.write(manifest("second")))
        self.assertEqual(set(OfflineTextureMetadataLibrary(self.store).list_manifest_ids()), {"first", "second"})
        first.remove_manifest("first")
        self.assertEqual(OfflineTextureMetadataLibrary(self.store).list_manifest_ids(), ("second",))

    def test_concurrent_instances_and_symlink_store_lock(self):
        first = OfflineTextureMetadataLibrary(self.store)
        second = OfflineTextureMetadataLibrary(self.store)
        path_a = self.directory / "a.json"
        path_b = self.directory / "b.json"
        path_a.write_text(json.dumps(manifest("a")), encoding="utf-8")
        path_b.write_text(json.dumps(manifest("b")), encoding="utf-8")
        barrier, errors = threading.Barrier(2), []

        def run(lib, path):
            try:
                barrier.wait()
                lib.import_manifest(path)
            except Exception as exc:
                errors.append(exc)

        threads = [threading.Thread(target=run, args=pair)
                   for pair in ((first, path_a), (second, path_b))]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
        self.assertEqual(errors, [])
        self.assertEqual(set(OfflineTextureMetadataLibrary(self.store).list_manifest_ids()), {"a", "b"})

        target = self.directory / "untouched"
        target.write_text("unchanged", encoding="utf-8")
        lock = self.store / ".library.lock"
        lock.unlink()
        try:
            lock.symlink_to(target)
        except OSError:
            self.skipTest("symlinks unavailable")
        with self.assertRaises((ValueError, OSError)):
            first.remove_manifest("a")
        self.assertEqual(target.read_text(encoding="utf-8"), "unchanged")
        lock.unlink()
        store_file = self.store / "library.json"
        store_file.unlink()
        store_file.symlink_to(target)
        with self.assertRaises((ValueError, OSError)):
            OfflineTextureMetadataLibrary(self.store)


if __name__ == "__main__":
    unittest.main()
