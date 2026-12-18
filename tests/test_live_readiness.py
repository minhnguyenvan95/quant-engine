from copy import deepcopy
from datetime import datetime, timedelta, timezone
from decimal import Decimal
import unittest

from quant_engine.live_readiness import POLICY_VERSION, assess_live_readiness, execution_calendar_status, ftmo_equity_floors


class LiveReadinessTests(unittest.TestCase):
    def setUp(self):
        self.now = datetime(2026, 12, 18, 18, tzinfo=timezone.utc)
        self.profile = {
            "login": 101, "server": "FTMO-Server3", "currency": "USD", "account_mode": "hedging",
            "program": "FTMO", "execution_mode": "live", "stage": "verification", "original_capital": "100000",
            "program_terms": {
                "policy_id": "ftmo_2_step", "version": POLICY_VERSION, "evidence_reference": "verified_terms",
                "restrictions_verified": True, "calendar_stage": "verification",
                "calendar_symbol": "US100.cash", "calendar_source": "Reviewed FTMO and MT5 sessions",
                "execution_windows_utc": [["2026-12-18T17:00:00+00:00", "2026-12-18T20:00:00+00:00"]],
            },
            "mappings": {"US100": {
                "broker_symbol": "US100.cash", "instrument_verified": True, "economics_verified": True,
                "feed_verified": True, "evidence_reference": "verified_economics",
            }},
        }
        self.snapshot = {"account": {
            "login": 101, "server": "FTMO-Server3", "currency": "USD", "account_mode": "hedging",
            "broker_trade_mode": "real",
        }}
        self.runtime = {
            "broker_permissions_verified": True, "execution_worker_ready": True,
            "reconciliation_current": True, "risk_guard_ready": True,
        }

    def test_real_binding_does_not_infer_ftmo_product_or_allow_trading(self):
        profile = deepcopy(self.profile)
        profile.update(execution_mode="disabled", stage="unverified", original_capital=None)
        profile["program_terms"] = {}
        profile["mappings"] = {}
        result = assess_live_readiness(profile, self.snapshot, now=self.now)
        self.assertEqual(result["status"], "blocked")
        self.assertIsNone(result["policy"])
        codes = {item["code"] for item in result["blockers"]}
        self.assertIn("ftmo_terms_unverified", codes)
        self.assertIn("profile_live_disabled", codes)
        self.assertIn("risk_guard_unavailable", codes)
        self.assertNotIn("account_identity_unverified", codes)

    def test_explicit_evidence_and_active_runtime_are_all_required(self):
        result = assess_live_readiness(self.profile, self.snapshot, runtime=self.runtime, now=self.now)
        self.assertTrue(result["ready_for_arming"])
        self.assertEqual(result["policy"]["maximum_loss_type"], "static")
        profile = deepcopy(self.profile)
        profile["mappings"]["US100"]["economics_verified"] = "true"
        result = assess_live_readiness(profile, self.snapshot, runtime=self.runtime, now=self.now)
        self.assertEqual([item["code"] for item in result["blockers"]], ["instrument_mapping_unverified"])

    def test_readiness_distinguishes_future_open_and_expired_reviewed_windows(self):
        for offset, expected, code in (
            (-2, "waiting", "trading_window_closed"),
            (0, "active", None),
            (2, "expired", "trading_calendar_expired"),
        ):
            with self.subTest(expected=expected):
                result = assess_live_readiness(
                    self.profile, self.snapshot, runtime=self.runtime, now=self.now + timedelta(hours=offset),
                )
                self.assertEqual(result["execution_calendar"]["status"], expected)
                self.assertEqual(result["ready_for_arming"], code is None)
                self.assertEqual([row["code"] for row in result["blockers"]], [code] if code else [])

    def test_calendar_bound_to_stage_and_symbol_and_rejects_overlapping_windows(self):
        self.assertEqual(execution_calendar_status(self.profile, "XAUUSD", self.now)["status"], "unverified")
        other = {**self.profile, "stage": "challenge"}
        self.assertEqual(execution_calendar_status(other, "US100.cash", self.now)["status"], "unverified")
        self.profile["program_terms"]["execution_windows_utc"].append(
            ["2026-12-18T19:00:00+00:00", "2026-12-18T21:00:00+00:00"],
        )
        self.assertEqual(execution_calendar_status(self.profile, "US100.cash", self.now)["status"], "unverified")

    def test_manual_schedule_enables_challenge_and_honors_active_blackouts(self):
        self.profile["program_terms"] = {**self.profile["program_terms"], "restrictions_verified": False}
        ready = assess_live_readiness(self.profile, self.snapshot, runtime=self.runtime, now=self.now,
                                      blackout={"enabled": True})
        self.assertTrue(ready["ready_for_arming"])
        blocked = assess_live_readiness(self.profile, self.snapshot, runtime=self.runtime, now=self.now,
                                        blackout={"enabled": True, "active_until": self.now + timedelta(minutes=2)})
        self.assertEqual([row["code"] for row in blocked["blockers"]], ["trading_blackout"])
        self.profile["stage"] = "ftmo_account"
        funded = assess_live_readiness(self.profile, self.snapshot, runtime=self.runtime, now=self.now,
                                       blackout={"enabled": True})
        self.assertEqual([row["code"] for row in funded["blockers"]], ["trading_restrictions_unverified"])

    def test_floors_for_ftmo_products_and_strictest_internal_limit(self):
        cases = (
            ("ftmo_1_step", {"highest_midnight_balance": 112_000}, 99_000, 102_000, 102_100),
            ("ftmo_2_step", {}, 97_000, 90_000, 97_510),
            ("ftmo_2_step_swing_3pct", {}, 99_000, 90_000, 99_100),
        )
        for policy, extra, daily, maximum, effective in cases:
            with self.subTest(policy=policy):
                value = ftmo_equity_floors(
                    policy, original_capital=100_000, midnight_balance=102_000, safety_buffer=100, **extra,
                )
                self.assertEqual(value["ftmo_daily_floor"], Decimal(daily))
                self.assertEqual(value["ftmo_maximum_floor"], Decimal(maximum))
                self.assertEqual(value["effective_equity_floor"], Decimal(effective))

    def test_trailing_policy_requires_verified_midnight_high(self):
        for highest_midnight_balance in (None, "NaN", 95_000):
            with self.subTest(highest_midnight_balance=highest_midnight_balance), self.assertRaises(ValueError):
                ftmo_equity_floors(
                    "ftmo_1_step", original_capital=100_000, midnight_balance=101_000,
                    highest_midnight_balance=highest_midnight_balance,
                )
