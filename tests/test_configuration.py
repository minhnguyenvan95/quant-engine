from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from quant_engine.configuration import Configuration
from quant_engine.engine import RevisionConflict
from quant_engine.storage import Storage


class ConfigurationTests(unittest.TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        root = Path(directory.name)
        self.config = Configuration(root / "config", Storage(root / "test.sqlite3"))
        self.first = {
            "name": "First", "terminal_path": r"C:\Term A\terminal64.exe", "data_path": r"D:\Data A",
            "login": 111, "server": "Example",
        }
        self.second = {
            "name": "Second", "terminal_path": r"C:\Term B\terminal64.exe", "data_path": r"D:\Data B",
            "login": 222, "server": "Example",
        }

    def test_exclusive_identity_and_atomic_revisions(self):
        first = self.config.write_profile(self.first)
        for change in (
            {"terminal_path": self.first["terminal_path"].lower()},
            {"data_path": self.first["data_path"].lower()},
            {"login": self.first["login"], "server": self.first["server"].lower()},
        ):
            with self.subTest(change=change), self.assertRaises(RevisionConflict):
                self.config.write_profile({**self.second, **change})
        self.config.write_profile(self.second)
        updated = self.config.write_profile({**self.first, "name": "New"}, profile_id=first["id"], expected_revision=1)
        self.assertEqual(updated["revision"], 2)
        self.assertEqual(len(self.config.profiles()), 2)
        with self.assertRaises(RevisionConflict):
            self.config.write_profile(self.first, profile_id=first["id"], expected_revision=1)
        self.assertEqual(self.config.profile(first["id"])["name"], "New")

    def test_unapproved_terminal_cannot_be_started_by_web(self):
        profile = self.config.write_profile(self.first)
        with self.assertRaises(ValueError):
            self.config.get_approved_profile(profile["id"])
        current = self.config.global_settings()
        self.config.write_global({**current, "approved_terminals": [profile["terminal_path"]]},
                                 expected_revision=current["revision"])
        self.assertEqual(self.config.get_approved_profile(profile["id"])["execution_mode"], "live")
