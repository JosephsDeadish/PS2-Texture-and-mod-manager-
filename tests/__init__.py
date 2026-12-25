"""Shared test setup."""

import tempfile
from pathlib import Path

from src.core import config_manager


_CONFIG_DIRECTORY = tempfile.TemporaryDirectory(prefix="ps2mm-tests-")
ISOLATED_CONFIG_FILE = Path(_CONFIG_DIRECTORY.name) / "config.json"
config_manager.CONFIG_FILE = ISOLATED_CONFIG_FILE