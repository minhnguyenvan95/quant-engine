from datetime import datetime, timedelta, timezone
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import Mock

from quant_engine.live_orders import LiveOrders
from quant_engine.mt5_execution import TradeBlocked
from quant_engine.storage import Storage
from quant_engine.trading_blackouts import TradingBlackouts


class TradingBlackoutTests(unittest.TestCase):
    def setUp(self):
        folder = TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.store = TradingBlackouts(Storage(Path(folder.name) / "test.sqlite3"))
        self.event = datetime(2026, 12, 18, 14, 30, tzinfo=timezone.utc)

    def test_saved_events_use_utc_and_cover_the_requested_interval(self):
        self.store.update({"action": "mode", "enabled": True})
        entry, = self.store.update({
            "action": "add", "event_utc": "2026-12-18T21:30:00+07:00",
            "before_minutes": 2, "after_minutes": 3, "label": "Release",
        })["events"]
        self.assertEqual(entry["event_utc"], self.event.isoformat())
        self.assertEqual(self.store.status(self.event - timedelta(minutes=3))["next_start"],
                         self.event - timedelta(minutes=2))
        self.assertEqual(self.store.status(self.event - timedelta(minutes=2))["active_until"],
                         self.event + timedelta(minutes=3))
        self.assertIsNone(self.store.status(self.event + timedelta(minutes=3))["active_until"])
        self.assertTrue(self.store.status(self.event)["enabled"])

    def test_events_are_editable_and_naive_timestamps_are_rejected(self):
        body = {"action": "add", "event_utc": self.event.isoformat(), "before_minutes": 2, "after_minutes": 2}
        first, = self.store.update(body)["events"]
        self.store.update({**body, "action": "edit", "id": first["id"], "after_minutes": 6})
        self.assertEqual(self.store.status(self.event)["active_until"], self.event + timedelta(minutes=6))
        self.store.update({"action": "delete", "id": first["id"]})
        self.assertIsNone(self.store.status(self.event)["active_until"])
        with self.assertRaises(ValueError):
            self.store.update({**body, "event_utc": "2026-12-18T14:30:00"})

    def test_order_journal_enforces_current_blackout_before_calling_mt5(self):
        now = datetime.now(timezone.utc)
        self.store.update({"action": "mode", "enabled": True})
        self.store.update({"action": "add", "event_utc": now.isoformat(), "before_minutes": 2, "after_minutes": 2})
        account = {"broker_trade_mode": "real", "account_mode": "hedging", "trade_allowed": True,
                   "trade_expert": True, "terminal_trade_allowed": True}
        intent = {"id": "203", "symbol": "US100.cash", "action": "close", "ticket": "403", "revision": 1,
                  "volume": "0.1", "allocation_id": "allocated", "manual_blackout_schedule": True,
                  "execution_until": (now + timedelta(seconds=10)).isoformat()}
        reader = Mock()
        with self.assertRaisesRegex(TradeBlocked, "blackout"):
            LiveOrders(self.store.storage).submit({"id": "profile"}, intent, reader, {"account": account},
                                                  {"phase": "active"}, portfolio=True)
        reader.trade.assert_not_called()
