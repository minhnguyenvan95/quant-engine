from dataclasses import replace
from datetime import datetime, timedelta, timezone
from decimal import Decimal as D
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from quant_engine.broker import FakeBroker, Holding, Observation, WorkingOrder
from quant_engine.protection import Protection
from quant_engine.storage import Storage


class ProtectionTests(unittest.TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.path = Path(directory.name) / "broker.sqlite3"
        self.now = datetime(2026, 12, 14, 15, tzinfo=timezone.utc)
        self.broker = FakeBroker(Observation(
            "account-a", self.now, D("98200"), D("95500"), D("100000"), D(0),
            (Holding("11", "NAS100", D("0.6"), True), Holding("12", "SP500", D("-0.3"), True),
             Holding("13", "EURUSD", D("1"), False)),
            (WorkingOrder("21", "NAS100", True), WorkingOrder("22", "EURUSD", False)),
        ))
        self.guard = Protection(Storage(self.path), "account-a", self.broker)

    def poll(self, **updates):
        self.now += timedelta(seconds=1)
        self.broker.observation = replace(self.broker.observation, observed_at=self.now, **updates)
        return self.guard.run_once(self.now)

    def test_trigger_cancels_closes_verifies_and_preserves_foreign(self):
        self.assertEqual(self.poll(equity=D("95500.01"))["phase"], "ACTIVE")
        self.assertEqual(self.poll(equity=D("95500"))["phase"], "FLATTENING")
        self.assertEqual(self.broker.submissions[0].action, "cancel")
        self.poll()
        self.poll()
        state = self.poll(equity=D("101000"))
        self.assertEqual(state["phase"], "PAUSED_UNTIL_RESET")
        self.assertEqual(state["external_positions"], 1)
        self.assertEqual([intent.ticket for intent in self.broker.submissions], ["21", "11", "12"])
        self.assertEqual([row.ticket for row in self.broker.observation.working], ["22"])
        self.now += timedelta(days=1)
        self.assertEqual(self.poll()["phase"], "ACTIVE")

    def test_lost_ack_partial_close_and_restart(self):
        self.broker.faults = ["lost_ack", "partial", "crash_after_send"]
        self.poll()
        self.guard = Protection(Storage(self.path), "account-a", self.broker)
        self.poll()
        with self.assertRaises(SystemExit):
            self.poll()
        self.guard = Protection(Storage(self.path), "account-a", self.broker)
        self.poll()
        self.assertEqual(self.poll()["phase"], "PAUSED_UNTIL_RESET")
        self.assertEqual([intent.ticket for intent in self.broker.submissions], ["21", "11", "11", "12"])
        self.assertEqual([intent.volume for intent in self.broker.submissions[:3]], [0, D(".6"), D(".3")])

    def test_prepared_before_send_blocks_ticket_even_with_missing_history(self):
        with patch.object(self.broker, "submit", side_effect=SystemExit("crash before request")):
            with self.assertRaises(SystemExit):
                self.poll()
        self.broker.history_unavailable = True
        self.guard = Protection(Storage(self.path), "account-a", self.broker)
        self.now += timedelta(days=1)
        state = self.poll(equity=D("105000"))
        self.assertEqual(state["phase"], "FLATTENING")
        self.assertEqual(state["unresolved"], 1)
        self.assertEqual([intent.ticket for intent in self.broker.submissions], ["12"])
        self.broker.observation_unavailable = True
        self.assertEqual(self.poll()["phase"], "RECOVERY_REQUIRED")

    def test_market_reject_waits_then_reconciles_late_fill(self):
        self.broker.faults = ["closed_market"]
        self.poll()
        self.poll()
        self.assertEqual(len(self.broker.submissions), 1)
        self.poll()
        self.poll()
        self.poll()
        self.assertEqual(self.poll()["phase"], "PAUSED_UNTIL_RESET")
        late = Holding("23", "NAS100", D(".1"), True)
        state = self.poll(positions=self.broker.observation.positions + (late,), equity=D("105000"))
        self.assertEqual(state["phase"], "FLATTENING")
        self.assertEqual(self.broker.submissions[-1].ticket, "23")
