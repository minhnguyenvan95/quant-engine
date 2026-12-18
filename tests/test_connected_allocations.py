from datetime import datetime, timedelta, timezone
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from quant_engine.artifacts import BUNDLED_PATH, BUNDLED_SHA256
from quant_engine.configuration import Configuration
from quant_engine.connected_allocations import update_connected_allocation
from quant_engine.engine import RevisionConflict
from quant_engine.mt5_adapter import MT5Unavailable
from quant_engine.registry import PortfolioRegistry
from quant_engine.storage import Storage


class ConnectedAllocationTests(unittest.TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        root = Path(directory.name)
        self.storage = Storage(root / "allocations.sqlite3")
        self.configuration = Configuration(root / "config", self.storage)
        self.registry = PortfolioRegistry(self.storage)
        self.profile = self.configuration.write_profile({
            "name": "Broker account A", "login": 123, "server": "Example",
            "terminal_path": r"C:\Terminal-A\terminal64.exe", "currency": "USD",
        })

    def update(self, budget, *, enabled, sha256=BUNDLED_SHA256, balance=100_000, revision=None, **broker):
        account = {
            "login": self.profile["login"], "server": self.profile["server"],
            "currency": self.profile["currency"], "balance": balance,
            "observed_at": datetime.now(timezone.utc).isoformat(), **broker,
        }
        body = {
            "sha256": sha256, "initial_budget": budget, "enabled": enabled,
            "revision": self.profile["revision"] if revision is None else revision,
        }
        self.profile = update_connected_allocation(
            self.configuration, self.registry, self.profile["id"], body, account=account,
        )
        return self.profile

    def test_off_reserves_capital_and_keeps_allocation_id(self):
        first = self.update("99999.99", enabled=True)["allocations"][0]
        self.assertEqual(first["budget_minor"], 9_999_999)
        disabled = self.update("99999.99", enabled=False)["allocations"][0]
        self.assertEqual(disabled["allocation_id"], first["allocation_id"])
        self.assertFalse(disabled["enabled"])
        self.assertEqual(disabled["initial_budget"], "99999.99")
        alternate = self.registry.register(BUNDLED_PATH.read_bytes() + b"\n# budget example\n")
        with self.assertRaisesRegex(ValueError, "below"):
            self.update("0.01", enabled=False, sha256=alternate["sha256"])
        self.assertEqual(self.configuration.profile(self.profile["id"]), self.profile)

    def test_balance_must_be_fresh_and_belong_to_profile(self):
        old = (datetime.now(timezone.utc) - timedelta(minutes=1)).isoformat()
        for observation in (
            {"login": 124}, {"server": "Other"}, {"currency": "EUR"}, {"currency_digits": 3},
            {"observed_at": old}, {"observed_at": "2026-12-17T12:00:00"}, {"balance": float("nan")},
        ):
            with self.subTest(observation=observation), self.assertRaises(MT5Unavailable):
                self.update("123.45", enabled=True, **observation)
        self.assertEqual(self.profile["allocations"], [])

    def test_research_portfolio_allocation_can_be_enabled_without_execution_approval(self):
        alternate = self.registry.register(BUNDLED_PATH.read_bytes() + b"\n# unapproved revision\n")
        reservation = self.update("100.00", enabled=False, sha256=alternate["sha256"])["allocations"][0]
        self.assertFalse(reservation["enabled"])
        active = self.update("100.00", enabled=True, sha256=alternate["sha256"])["allocations"][0]
        self.assertTrue(active["enabled"])
        self.assertEqual(active["allocation_id"], reservation["allocation_id"])
        self.assertEqual(active["budget_minor"], 10_000)
        self.assertFalse(self.registry.get(alternate["sha256"])["executable"])

    def test_invalid_amount_and_stale_revision_leave_configuration_unchanged(self):
        for invalid in (True, "-1.00", "NaN", "1e+999", "1e-10000000", "0.001", "1.000000000000000000000000000001"):
            with self.subTest(invalid=invalid), self.assertRaises(ValueError):
                self.update(invalid, enabled=True)
        with self.assertRaisesRegex(ValueError, "below"):
            self.update("100000", enabled=True)
        with self.assertRaises(RevisionConflict):
            self.update("1.00", enabled=True, revision=0)
        self.assertEqual(self.configuration.profile(self.profile["id"])["allocations"], [])

    def test_stopping_remains_possible_after_a_balance_drop(self):
        active = self.update("100.00", enabled=True)["allocations"][0]
        disabled = self.update("100.00", enabled=False, balance=80)["allocations"][0]
        self.assertEqual(disabled["allocation_id"], active["allocation_id"])
        self.assertEqual(disabled["budget_minor"], 10_000)
        with self.assertRaisesRegex(ValueError, "below"):
            self.update("100.00", enabled=True, balance=80)
        reduced = self.update("79.99", enabled=False, balance=80)["allocations"][0]
        self.assertEqual(reduced["budget_minor"], 7999)

    def test_money_precision_and_persistence_are_per_profile(self):
        first = self.update("0.01", enabled=False)["allocations"][0]
        other = self.configuration.write_profile({
            "name": "Broker account B", "login": 124, "server": "Example",
            "terminal_path": r"C:\Terminal-B\terminal64.exe", "currency": "JPY", "currency_digits": 0,
        })
        self.assertEqual(other["allocations"], [])
        self.profile = other
        with self.assertRaises(ValueError):
            self.update("0.01", enabled=False)
        second = self.update("1", enabled=True)["allocations"][0]
        self.assertEqual(second["initial_budget"], "1")
        self.assertNotEqual(first["allocation_id"], second["allocation_id"])
        reread = Configuration(self.configuration.root, self.storage).profile(other["id"])
        self.assertEqual(reread["allocations"], [second])
