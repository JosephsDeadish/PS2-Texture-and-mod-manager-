"""Initialize shared test configuration first, including with discover -s tests.

unittest discovery sorts module paths before importing them. Keep this module
before the other test modules so top-level discovery also imports the package.
"""

import unittest
from pathlib import Path

import tests
from src.core import config_manager


class TestDiscoveryConfigIsolation(unittest.TestCase):
    def test_bootstrap_precedes_other_discovery_modules(self):
        test_directory = Path(__file__).parent
        self.assertEqual(
            min(path.name for path in test_directory.glob("test*.py")),
            Path(__file__).name,
        )

    def test_discovery_uses_isolated_config(self):
        self.assertEqual(config_manager.CONFIG_FILE, tests.ISOLATED_CONFIG_FILE)
        self.assertNotEqual(
            config_manager.CONFIG_FILE, config_manager.get_config_dir() / "config.json"
        )
