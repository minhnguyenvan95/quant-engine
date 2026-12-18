from datetime import datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import Mock, patch

import pandas as pd

from quant_engine.artifacts import BUNDLED_SHA256
from quant_engine.connected_portfolio import ConnectedPortfolio, order_for_target
from quant_engine.execution import Instrument
from quant_engine.live_feed import BAR_FIELDS, LiveFeed
from quant_engine.live_orders import LiveOrders
from quant_engine.live_readiness import POLICY_VERSION
from quant_engine.mt5_execution import TradeBlocked
from quant_engine.registry import PortfolioRegistry
from quant_engine.storage import Storage


class ConnectedPortfolioTests(unittest.TestCase):
    def setUp(self):
        folder = TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        path = Path(folder.name)
        storage = Storage(path / "engine.sqlite3")
        self.runner = ConnectedPortfolio(storage, PortfolioRegistry(storage), path, LiveOrders(storage))
        self.addCleanup(self.runner.close)
        self.now = datetime(2026, 12, 18, 18, 4, 10, tzinfo=timezone.utc)
        self.profile = {
            "id": "a", "revision": 1, "program": "FTMO", "stage": "verification",
            "program_terms": {
                "policy_id": "ftmo_2_step", "version": POLICY_VERSION, "evidence_reference": "Account terms",
                "calendar_stage": "verification", "calendar_symbol": "US100.cash", "calendar_source": "Calendar",
                "restrictions_verified": True,
                "execution_windows_utc": [[(self.now - timedelta(hours=1)).isoformat(), (self.now + timedelta(hours=1)).isoformat()]],
            },
            "allocations": [{"enabled": True, "sha256": BUNDLED_SHA256, "allocation_id": "allocation",
                             "initial_budget": "5000"}],
            "mappings": {"US100": {"portfolio_sha": BUNDLED_SHA256, "contract": {
                "trade_contract_size": 1, "volume_min": 0.01, "volume_step": 0.01, "volume_max": 100,
            }}},
        }
        self.snapshot = {
            "account": {"observed_at": self.now.isoformat(), "account_mode": "hedging", "broker_trade_mode": "real",
                        "trade_allowed": True, "trade_expert": True, "terminal_trade_allowed": True,
                        "balance": 100_000, "equity": 100_000},
            "positions": [], "orders": [], "deals": [],
            "history_from_utc": (self.now - timedelta(days=7)).isoformat(),
        }
        self.risk = {"phase": "active", "reset_at_utc": (self.now + timedelta(hours=6)).isoformat(),
                     "equity_floor": 99_000}
        self.reader = Mock()
        self.reader.trade.return_value = {"status": "DONE", "order": "801"}

    def cycle(self):
        return self.runner.cycle(self.profile, self.snapshot, self.risk, self.reader, now=self.now)

    def test_enabled_portfolio_dispatches_at_most_one_trade_per_minute_across_restart(self):
        with patch.object(self.runner, "_calculate", return_value=(0.5, Instrument(), {"bid": 20_000, "ask": 20_001})):
            self.assertEqual(self.cycle()["status"], "calculating")
            self.runner.pending["a"][1].result(timeout=2)
            self.assertEqual(self.cycle()["order_status"], "DONE")
        sent = self.reader.trade.call_args.args[0]
        self.assertEqual((sent["symbol"], sent["action"], Decimal(sent["volume"])),
                         ("US100.cash", "buy", Decimal("0.12")))
        self.assertEqual(sent["equity_floor"], self.risk["equity_floor"])
        self.reader.trade.assert_called_once()
        restarted = ConnectedPortfolio(self.runner.storage, self.runner.registry, self.runner.feed_directory, self.runner.live_orders)
        self.addCleanup(restarted.close)
        self.assertNotIn("order_status", restarted.cycle(self.profile, self.snapshot, self.risk, self.reader, now=self.now))
        self.reader.trade.assert_called_once()

    def test_missing_window_or_external_us100_position_blocks_execution(self):
        self.snapshot["positions"] = [{"symbol": "US100.cash", "identifier": "foreign", "magic": 0}]
        self.assertEqual(self.cycle()["status"], "blocked")
        self.assertFalse(self.runner.pending)
        self.snapshot["positions"] = []
        self.profile["program_terms"]["execution_windows_utc"] = []
        self.assertEqual(self.cycle()["status"], "blocked")
        self.reader.trade.assert_not_called()

    def test_target_reduces_the_existing_ticket_before_reversing(self):
        position = {"ticket": "12", "volume": 0.25, "type": 0}
        full = order_for_target([position], Decimal("-0.10"), Instrument())
        partial = order_for_target([position], Decimal("0.13"), Instrument())
        self.assertEqual(full, ("close", Decimal("0.25"), position))
        self.assertEqual(partial, ("close", Decimal("0.12"), position))

    def test_live_feed_rejects_broker_corrections_and_missing_completed_minutes(self):
        stamp = pd.Timestamp("2026-12-18T18:04Z")
        bars = pd.DataFrame([[10, 10, 10, 10, 1, 0, 1]] * 60,
                            index=pd.date_range(end=stamp - pd.Timedelta(minutes=1), periods=60, freq="min"),
                            columns=BAR_FIELDS, dtype=float)
        reader = Mock()
        reader.history_m1.return_value = bars.iloc[-40:]
        feed = LiveFeed(bars.iloc[:-10])
        self.assertTrue(feed.completed(reader, stamp, bars.index[0]).equals(bars))
        reader.history_m1.return_value = bars.iloc[-30:].copy()
        reader.history_m1.return_value.iloc[1, 4] = 2
        with self.assertRaisesRegex(TradeBlocked, "overlap"):
            feed.completed(reader, stamp, bars.index[0])
        reader.history_m1.return_value = bars.iloc[-40:-1]
        with self.assertRaisesRegex(TradeBlocked, "latest completed"):
            LiveFeed(bars.iloc[:-10]).completed(reader, stamp, bars.index[0])
