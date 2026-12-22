from datetime import datetime, timedelta, timezone
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from quant_engine.connected_risk import ConnectedDailyRisk, observed_opening_positions
from quant_engine.live_readiness import POLICY_VERSION
from quant_engine.mt5_clock import FTMO_MARKET_CLOCK


class ConnectedDailyRiskTests(unittest.TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.path = Path(directory.name) / "connected.sqlite3"
        self.risk = ConnectedDailyRisk(self.path)
        self.profile = {"login": 101, "server": "FTMO-Example", "currency": "USD", "currency_digits": 2}
        self.now = datetime(2026, 12, 17, 18, tzinfo=timezone.utc)

    def deal(self, ticket, profit, *, deal_type=0, swap=0, commission=0, fee=0, comment=None, at=None):
        return {
            "ticket": str(ticket), "type": deal_type, "profit": profit, "swap": swap, "commission": commission,
            "fee": fee, "comment": comment, "time_msc": int((at or self.now).timestamp() * 1000),
        }

    def snapshot(self, balance, profit, deals=(), *, now=None, **kwargs):
        now = now or self.now
        return {
            "account": {**self.profile, "balance": balance, "equity": balance + profit,
                        "profit": profit, "credit": 0, "observed_at": now.isoformat()},
            "deals": list(deals), "history_complete": True, "deal_time_basis": "utc",
            "history_from_utc": (now - timedelta(days=7)).isoformat(), "history_to_utc": now.isoformat(),
            **kwargs,
        }

    def test_realized_floating_deposit_and_exact_daily_trigger(self):
        postings = [
            self.deal(1, -1900.01, commission=-25, swap=-54.99, fee=-20),
            self.deal(2, 5000, deal_type=2, comment="Deposit"),
            self.deal(3, -800, at=self.now - timedelta(days=1)),
        ]
        active = self.risk.evaluate(self.profile, self.snapshot(103000, -2499.99, postings), now=self.now)
        self.assertEqual(active["phase"], "active")
        self.assertEqual(active["net_realized"], -2000)
        self.assertEqual(active["external_cash_flow"], 5000)
        self.assertEqual(active["opening_balance"], 100000)
        self.assertEqual(active["loss"], 4499.99)
        self.assertEqual(active["remaining"], 0.01)
        locked = self.risk.evaluate(self.profile, self.snapshot(103000, -2500, postings), now=self.now)
        self.assertEqual(locked["phase"], "paused_daily_loss")
        self.assertEqual(locked["trigger_limit"], 4500)

    def test_lock_survives_restart_recovery_and_across_prague_midnight(self):
        self.risk.evaluate(self.profile, self.snapshot(100000, -4500), now=self.now)
        restarted = ConnectedDailyRisk(self.path)
        recovered = restarted.evaluate(self.profile, self.snapshot(100000, 1000),
                                       daily_loss_pct=9, now=self.now)
        self.assertEqual(recovered["phase"], "paused_daily_loss")
        self.assertEqual(recovered["trigger_limit"], 4500)
        self.assertEqual(recovered["remaining"], 0)
        midnight = datetime(2026, 12, 17, 23, tzinfo=timezone.utc)
        result = restarted.evaluate(self.profile, self.snapshot(100000, 0, now=midnight, history_complete=False),
                                    now=midnight)
        self.assertEqual(result["risk_day"], "2026-12-18")
        self.assertEqual(result["phase"], "blocked_unverified")
        reset = restarted.evaluate(self.profile, self.snapshot(100000, 0, now=midnight), now=midnight)
        self.assertEqual(reset["phase"], "active")

    def test_inconsistent_history_currency_and_unknown_postings_block(self):
        valid = self.snapshot(100000, 0)
        cases = (
            ({**valid, "history_complete": False}, "incomplete_history"),
            ({**valid, "deals": [self.deal(1, 1000, deal_type=2)]}, "ambiguous_balance_adjustment"),
            ({**valid, "deals": [self.deal(1, 1000, deal_type=3)]}, "unknown_deal_type"),
            ({**valid, "account": {**valid["account"], "currency_digits": 3}}, "identity_mismatch"),
            ({**valid, "account": {**valid["account"], "credit": 10}}, "account_credit"),
            ({**valid, "account": {**valid["account"], "equity": 99999}}, "inconsistent_equity"),
        )
        for snapshot, expected in cases:
            with self.subTest(expected=expected):
                result = self.risk.evaluate(self.profile, snapshot, now=self.now)
                self.assertEqual(result["phase"], "blocked_unverified")
                self.assertEqual(result["reason_code"], expected)

    def test_ftmo_clock_ambiguity_near_prague_day_start_blocks(self):
        near_midnight = datetime(2026, 12, 16, 23, 37, tzinfo=timezone.utc)
        horizon = self.now + timedelta(hours=4)
        uncertain = self.snapshot(99900, 0, [self.deal(1, -100, at=near_midnight)],
                                  deal_time_basis="utc_or_ftmo_server", risk_history_to_utc=horizon.isoformat())
        result = self.risk.evaluate(self.profile, uncertain, now=self.now)
        self.assertEqual(result["reason_code"], "ambiguous_deal_time")
        midday = self.snapshot(99900, 0, [self.deal(1, -100)],
                               deal_time_basis="utc_or_ftmo_server", risk_history_to_utc=horizon.isoformat())
        verified = self.risk.evaluate(self.profile, midday, now=self.now)
        self.assertEqual(verified["net_realized"], -100)

    def test_verified_ftmo_clock_classifies_deals_on_each_side_of_prague_reset(self):
        self.profile["mappings"] = {"US100": {"feed_verified": True, "market_clock": FTMO_MARKET_CLOCK}}
        for month, reset_hour, platform_offset in ((7, 22, 3), (12, 23, 2)):
            with self.subTest(month=month):
                opened = datetime(2026, month, 17, reset_hour, tzinfo=timezone.utc)
                observed = opened + timedelta(minutes=46)
                platform_reset = opened + timedelta(hours=platform_offset)
                deals = [
                    {**self.deal(1, -30, at=platform_reset - timedelta(minutes=1)), "entry": 0, "position_id": "1"},
                    {**self.deal(2, -100, at=platform_reset), "entry": 0, "position_id": "2"},
                    {**self.deal(3, -20, at=platform_reset + timedelta(minutes=45)), "entry": 1, "position_id": "2"},
                ]
                snapshot = self.snapshot(
                    99880, 0, deals, now=observed, deal_time_basis="utc_or_ftmo_server",
                    risk_history_to_utc=(observed + timedelta(hours=3)).isoformat(),
                )
                result = self.risk.evaluate(self.profile, snapshot, now=observed)
                self.assertEqual(result["phase"], "active")
                self.assertEqual(result["opening_balance"], 100000)
                self.assertEqual(result["net_realized"], -120)
                self.assertEqual(observed_opening_positions(snapshot, opened, profile=self.profile), 1)

    def test_verified_ftmo_clock_accepts_a_repeated_label_within_one_risk_day(self):
        self.profile["mappings"] = {"US100": {"feed_verified": True, "market_clock": FTMO_MARKET_CLOCK}}
        observed = datetime(2026, 11, 1, 12, tzinfo=timezone.utc)
        repeated_label = datetime(2026, 11, 1, 8, 30, tzinfo=timezone.utc)
        snapshot = self.snapshot(
            99900, 0, [self.deal(1, -100, at=repeated_label)], now=observed,
            deal_time_basis="utc_or_ftmo_server", risk_history_to_utc=(observed + timedelta(hours=3)).isoformat(),
        )
        result = self.risk.evaluate(self.profile, snapshot, now=observed)
        self.assertEqual(result["phase"], "active")
        self.assertEqual(result["net_realized"], -100)

    def test_prague_midnight_uses_summer_and_winter_offsets(self):
        for month, hour in ((2, 23), (7, 22)):
            with self.subTest(month=month):
                observed = datetime(2026, month, 20, 12, tzinfo=timezone.utc)
                expected = datetime(2026, month, 19, hour, tzinfo=timezone.utc)
                result = self.risk.evaluate(self.profile, self.snapshot(100_000, -500, now=observed), now=observed)
                self.assertEqual(result["day_start_utc"], expected.isoformat())
                self.assertEqual(result["phase"], "active")
                self.assertEqual(result["daily_net_pnl"], -500)

    def test_verified_ftmo_standard_maximum_floor_persists_after_restart(self):
        self.profile.update(program="FTMO", stage="verification", original_capital="100000", program_terms={
            "policy_id": "ftmo_2_step", "version": POLICY_VERSION, "evidence_reference": "Account MetriX",
        })
        active = self.risk.evaluate(self.profile, self.snapshot(90_100, 0), now=self.now)
        self.assertEqual(active["equity_floor"], 90_000)
        result = self.risk.evaluate(self.profile, self.snapshot(90_100, -100), now=self.now)
        self.assertEqual(result["phase"], "paused_maximum_loss")
        tomorrow = self.now + timedelta(days=1)
        recovered = ConnectedDailyRisk(self.path).evaluate(
            self.profile, self.snapshot(91_000, 0, now=tomorrow), now=tomorrow,
        )
        self.assertEqual(recovered["phase"], "paused_maximum_loss")

    def test_latch_cannot_be_lifted_by_failed_observation_and_is_account_scoped(self):
        self.risk.evaluate(self.profile, self.snapshot(100000, -4500), now=self.now)
        failed = self.risk.evaluate(self.profile, self.snapshot(100000, 0, history_complete=False), now=self.now)
        self.assertEqual(failed["phase"], "paused_daily_loss")
        self.assertFalse(failed["data_verified"])
        other = {**self.profile, "login": 102}
        clean = self.snapshot(100000, 0)
        clean["account"]["login"] = other["login"]
        self.assertEqual(self.risk.evaluate(other, clean, now=self.now)["phase"], "active")
