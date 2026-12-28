"""Persistent metadata consumption in the existing conflict workspace."""

import unittest
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from src.models.mod import ModInfo, ModType
from src.ui.widgets import ConflictDialog, _ConflictMetadataWorker


class ConflictMetadataLibraryTests(unittest.TestCase):
    def test_shared_library_claims_are_attributed_cached_and_game_scoped(self):
        first = "SLUS-20062/replacements/12345678-1234567812345678-12345678.png"
        second = "SLES-50000/replacements/12345678-1234567812345678-12345678.png"
        worker = _ConflictMetadataWorker(None, {
            ("a", "b"): (first, second, "unknown.png"),
            ("b", "c"): (first,),
        })
        claim = SimpleNamespace(
            name="Hero armor", description="Diffuse", entity_id="hero",
            category="Characters", role="Diffuse", lod_family="hero-all-levels",
            relationships=("helmet",), provenance="Contributor",
            source_reference="offline:catalog", ambiguous=True,
        )
        library = MagicMock()
        library.find.return_value = (claim,)
        results = []
        worker.result.connect(results.append)
        with patch(
            "src.core.texture_metadata_provider.OfflineTextureMetadataLibrary",
            return_value=library,
        ):
            worker.run()

        self.assertEqual(len(results), 1)
        self.assertEqual(library.find.call_count, 2)
        self.assertEqual(
            {call.args[0].game_serial for call in library.find.call_args_list},
            {"SLUS-20062", "SLES-50000"},
        )
        source, pairs = results[0]
        self.assertIn("Persistent", source)
        display, search, unknown = pairs[("a", "b")]
        self.assertIn("Contributor", display)
        self.assertIn("Ambiguous", display)
        self.assertIn("hero-all-levels", search)
        self.assertEqual(unknown, 1)
        library.close.assert_called_once()

    def test_library_failure_reports_error_without_mutating_packs(self):
        worker = _ConflictMetadataWorker(None, {("a", "b"): ("unknown.png",)})
        errors = []
        worker.failed.connect(errors.append)
        with patch(
            "src.core.texture_metadata_provider.OfflineTextureMetadataLibrary",
            side_effect=ValueError("corrupt library"),
        ):
            worker.run()
        self.assertEqual(errors, ["corrupt library"])

    def test_conflict_navigation_reuses_shared_multi_provider_browser(self):
        mod = ModInfo("a", "Pack A", ModType.TEXTURE_PACK, "/pack-a")
        db = MagicMock()
        db.get.return_value = mod
        panel = SimpleNamespace(
            _current_pair=lambda: ("a", "b"), _busy=False, db=db,
            manager=object(), config=object(), _feedback=MagicMock(),
        )
        providers = {"target.png": [("a", "Pack A", 0, "/pack-a/target.png")]}
        with patch(
            "src.ui.texture_browser.texture_provider_map", return_value=providers,
        ) as build, patch(
            "src.ui.texture_browser.TexturePackBrowserDialog",
        ) as browser:
            ConflictDialog._browse_texture_providers(panel)

        build.assert_called_once_with(db, panel.manager, "a")
        browser.assert_called_once_with(
            mod, panel.config, providers, panel, manager=panel.manager,
        )
        browser.return_value.exec.assert_called_once()
