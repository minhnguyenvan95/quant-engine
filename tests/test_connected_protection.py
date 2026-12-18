from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import Mock

from quant_engine.connected_protection import ConnectedProtection
from quant_engine.live_orders import LiveOrders
from quant_engine.live_readiness import POLICY_VERSION
from quant_engine.mt5_execution import MAGIC
from quant_engine.storage import Storage


class ConnectedProtectionTests(unittest.TestCase):
    def setUp(self):
        folder = TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.storage = Storage(Path(folder.name) / "engine.sqlite3")
        self.live = LiveOrders(self.storage)
        self.guard = ConnectedProtection(self.storage, self.live)
        self.now = datetime.now(timezone.utc)
        self.profile = {"id": "profile", "revision": 4, "program": "FTMO", "stage": "verification",
                        "program_terms": {"policy_id": "ftmo_2_step", "version": POLICY_VERSION,
                                          "evidence_reference": "FTMO Client Area"}}
        self.risk = {"phase": "paused_daily_loss", "data_verified": True, "ftmo_equity_floors": {"floor": 95_000}}
        self.snapshot = {
            "account": {"observed_at": self.now.isoformat(), "account_mode": "hedging", "broker_trade_mode": "real",
                        "trade_allowed": True, "trade_expert": True, "terminal_trade_allowed": True},
            "history_complete": True, "positions": [], "orders": [], "deals": [],
        }
        self.reader = Mock()
        self.reader.trade.return_value = {"status": "DONE", "order": "301", "volume": 0.2}

    def opening(self, order, *, position=None):
        identity = str(order).zfill(32)
        with self.storage.connect(write=True) as db:
            db.execute("INSERT INTO broker_intents VALUES (?, ?, 'US100.cash','buy','','0.2','DONE',?,4,?)",
                       (identity, self.profile["id"], self.now.isoformat(),
                        json.dumps({"source": "live_market", "result": {"order": str(order)}})))
        if position:
            self.snapshot["positions"].append({"ticket": str(position), "identifier": str(order),
                                               "symbol": "US100.cash", "magic": MAGIC, "volume": 0.2, "type": 0})
            self.snapshot["deals"].append({"ticket": str(position + 1), "position_id": str(order), "order": str(order),
                                           "symbol": "US100.cash", "type": 0, "entry": 0, "volume": 0.2,
                                           "magic": MAGIC, "comment": "QE-" + identity[:24]})

    def cycle(self):
        return self.guard.observe(self.profile, self.snapshot, self.risk,
                                  self.live.reconcile(self.profile["id"], self.snapshot), self.reader, now=self.now)

    def test_cancels_owned_pending_order_before_closing_owned_position(self):
        self.opening(100, position=200)
        self.opening(110)
        self.snapshot["orders"].append({"ticket": "110", "symbol": "US100.cash", "magic": MAGIC})
        self.snapshot["positions"].append({"ticket": "700", "symbol": "US100.cash", "magic": 0})
        self.assertEqual(self.cycle()["last_outcome"], "DONE")
        sent = self.reader.trade.call_args.args[0]
        self.assertEqual((sent["action"], sent["ticket"]), ("cancel", "110"))
        self.snapshot["orders"].clear()
        self.assertEqual(self.cycle()["last_outcome"], "DONE")
        sent = self.reader.trade.call_args.args[0]
        self.assertEqual((sent["action"], sent["ticket"], sent["position_id"]), ("close", "200", "100"))
        self.snapshot["positions"].pop(0)
        self.assertEqual(self.cycle()["phase"], "verified_flattened")
        self.assertEqual(self.reader.trade.call_count, 2)

    def test_unknown_close_and_unverified_ownership_never_resend(self):
        self.opening(100, position=200)
        self.snapshot["positions"].append({"ticket": "701", "identifier": "702", "symbol": "US100.cash", "magic": MAGIC})
        self.reader.trade.return_value = {"status": "UNKNOWN"}
        result = self.cycle()
        self.assertEqual(result["unattributed"], 1)
        self.assertEqual(result["last_outcome"], "UNKNOWN")
        self.assertEqual(self.cycle()["phase"], "flattening")
        self.reader.trade.assert_called_once()

    def test_requires_funded_calendar_and_fresh_complete_broker_data(self):
        self.opening(100, position=200)
        self.profile["stage"] = "ftmo_account"
        self.assertFalse(self.cycle()["ready"])
        self.profile["program_terms"].update(
            restrictions_verified=True, calendar_stage="ftmo_account", calendar_symbol="US100.cash",
            calendar_source="Broker sessions and FTMO calendar",
            execution_windows_utc=[[(self.now - timedelta(hours=1)).isoformat(), (self.now + timedelta(hours=1)).isoformat()]],
        )
        self.snapshot["history_complete"] = False
        self.assertFalse(self.cycle()["ready"])
        self.snapshot["history_complete"] = True
        self.assertEqual(self.cycle()["last_outcome"], "DONE")
