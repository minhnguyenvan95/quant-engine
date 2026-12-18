from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from quant_engine.artifacts import BUNDLED_PATH, BUNDLED_SHA256
from quant_engine.registry import PortfolioRegistry
from quant_engine.storage import Storage


class RegistryTests(unittest.TestCase):
    def test_revisions_persist_and_import_is_idempotent(self):
        with TemporaryDirectory() as directory:
            database = Path(directory) / "test.sqlite3"
            registry = PortfolioRegistry(Storage(database))
            source = BUNDLED_PATH.read_bytes() + b"\n# alternate revision\n"
            revision = registry.register(source)
            self.assertFalse(revision["executable"])
            self.assertEqual(registry.register(source), revision)
            reopened = PortfolioRegistry(Storage(database))
            self.assertEqual(len(reopened.list()), 2)
            self.assertEqual(reopened.get(revision["sha256"]), revision)
            self.assertTrue(reopened.get(BUNDLED_SHA256)["executable"])
