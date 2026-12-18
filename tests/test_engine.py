from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from quant_engine.artifacts import BUNDLED_PATH, BUNDLED_SHA256
from quant_engine.engine import SimulationEngine
from quant_engine.registry import PortfolioRegistry
from quant_engine.storage import Storage
from test_frozen_portfolio import sample_bars


class EngineTests(unittest.TestCase):
    def setUp(self):
        self.temp = TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.path = Path(self.temp.name) / "engine.sqlite3"
        self.engine = SimulationEngine(PortfolioRegistry(Storage(self.path)))
        self.account = self.engine.create_account("Test", 100_000)
        self.engine.set_allocation(self.account, BUNDLED_SHA256, 50_000, True)
        self.bars = sample_bars()

    def step(self, offset, mark=None, engine=None):
        engine = engine or self.engine
        return engine.process_open(
            self.account, self.bars.iloc[:offset], self.bars.index[offset],
            float(self.bars.open.iloc[offset]) if mark is None else mark,
        )

    def test_open_is_atomic_idempotent_and_recovers_after_restart(self):
        with ThreadPoolExecutor(max_workers=2) as pool:
            first, second = pool.map(self.step, [60, 60])
        self.assertEqual(first, second)
        self.assertGreater(first["position"]["lots"], 0)
        self.assertEqual(len(self.engine.dashboard(self.account)["fills"]), 1)
        reopened = SimulationEngine(PortfolioRegistry(Storage(self.path)))
        self.assertEqual(self.step(60, engine=reopened), first)
        next_open = self.step(61, mark=22_000, engine=reopened)
        self.assertGreater(next_open["contributions"][0]["budget"], first["contributions"][0]["budget"])
        with self.assertRaises(ValueError):
            self.step(59, engine=reopened)

    def test_fill_failure_leaves_no_partial_state(self):
        with patch("quant_engine.engine.simulate_fill", side_effect=RuntimeError("interruption")):
            with self.assertRaises(RuntimeError):
                self.step(60)
        status = self.engine.dashboard(self.account)
        self.assertEqual(status["fills"], [])
        self.assertEqual(status["history"], [])
        self.assertIsNone(status["runtime"]["open_utc"])
        self.assertGreater(self.step(60)["position"]["lots"], 0)

    def test_disabled_allocation_flattens_position(self):
        self.step(60)
        self.engine.set_allocation(self.account, BUNDLED_SHA256, 50_000, False)
        self.assertEqual(self.step(61)["position"]["lots"], 0)
        self.assertEqual(len(self.engine.dashboard(self.account)["fills"]), 2)

    def test_deleting_bundled_portfolio_survives_restart_and_preserves_fills(self):
        self.step(60)
        before = self.engine.dashboard(self.account)
        self.engine.registry.delete(BUNDLED_SHA256)
        reopened = SimulationEngine(PortfolioRegistry(Storage(self.path)))
        self.assertEqual(reopened.registry.list(), [])
        dashboard = reopened.dashboard(self.account)
        self.assertEqual(dashboard["allocations"], [])
        self.assertEqual(dashboard["fills"], before["fills"])
        self.assertGreater(dashboard["revision"], before["revision"])
        self.assertEqual(self.step(61, engine=reopened)["position"]["lots"], 0)
        reopened.registry.register(BUNDLED_PATH.read_bytes(), trusted_seed=True)
        self.assertEqual(reopened.dashboard(self.account)["allocations"], [])

    def test_budget_capacity_is_enforced(self):
        with self.assertRaises(ValueError):
            self.engine.set_allocation(self.account, BUNDLED_SHA256, 100_000, True)
        self.assertEqual(self.engine.dashboard(self.account)["allocations"][0]["seed_budget"], 50_000)

    def test_minor_unit_boundary_and_disabled_reservation(self):
        self.engine.set_allocation(self.account, BUNDLED_SHA256, 99_999.99, False)
        account = self.engine.dashboard(self.account)
        self.assertEqual(account["allocations"][0]["effective_minor"], 9_999_999)
        with self.assertRaises(ValueError):
            self.engine.set_allocation(self.account, BUNDLED_SHA256, 100_000, False)

    def test_daily_loss_flattens_and_stays_locked_after_restart(self):
        opened = self.step(60)
        self.assertGreater(opened["position"]["lots"], 0)
        other = self.engine.create_account("Independent", 100_000)
        stop = self.step(61, mark=9_000)
        self.assertTrue(stop["risk"]["daily_locked"])
        self.assertEqual(stop["risk"]["phase"], "PAUSED_UNTIL_RESET")
        self.assertEqual(stop["position"]["lots"], 0)
        self.assertFalse(self.engine.dashboard(other)["runtime"]["risk"]["daily_locked"])
        reopened = SimulationEngine(PortfolioRegistry(Storage(self.path)))
        resumed = self.step(62, mark=22_000, engine=reopened)
        self.assertEqual(resumed["position"]["lots"], 0)
        self.assertTrue(resumed["risk"]["daily_locked"])
        allocation = reopened.dashboard(self.account)["allocations"][0]
        self.assertEqual(allocation["nav_minor"], allocation["funded_minor"] + allocation["realized_minor"])
        self.assertTrue(allocation["enabled"])
