import os
from pathlib import Path
import subprocess
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from quant_engine.artifacts import BUNDLED_PATH, BUNDLED_SHA256
from quant_engine.registry import PortfolioRegistry
from quant_engine.storage import Storage


class RegistryTests(unittest.TestCase):
    def test_revisions_persist_and_import_is_idempotent(self):
        with TemporaryDirectory() as directory:
            database = Path(directory) / "test.sqlite3"
            registry = PortfolioRegistry(Storage(database))
            source = BUNDLED_PATH.read_bytes() + b"\n# alternate revision\n"
            with patch("quant_engine.registry.subprocess.run", wraps=subprocess.run) as run:
                revision = registry.register(source)
            self.assertEqual(run.call_args.kwargs["creationflags"],
                             subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0)
            self.assertFalse(revision["executable"])
            self.assertEqual(registry.register(source), revision)
            reopened = PortfolioRegistry(Storage(database))
            self.assertEqual(len(reopened.list()), 2)
            self.assertEqual(reopened.get(revision["sha256"]), revision)
            self.assertTrue(reopened.get(BUNDLED_SHA256)["executable"])
