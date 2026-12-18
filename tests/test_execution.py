import unittest

from quant_engine.execution import Instrument, Position, planned_legs, simulate_fill
from quant_engine.risk import RiskPolicy, RiskState, allowed_notional, check_risk


class ExecutionTests(unittest.TestCase):
    def test_lot_conversion_rounds_toward_flat(self):
        instrument = Instrument(contract_size=2, volume_min=0.10, volume_step=0.01)
        self.assertEqual(instrument.lots_for_notional(-211.99, 100), -1.05)
        self.assertEqual(instrument.lots_for_notional(19.99, 100), 0)

    def test_reversal_closes_before_opening(self):
        instrument = Instrument()
        position = Position(0.7, 100)
        self.assertEqual(planned_legs(position, -0.3, instrument), (-0.7, -0.3))
        close = simulate_fill(position, -0.7, 110, 2, 0, 0, instrument)
        self.assertAlmostEqual(close.realized, 6.3)
        self.assertEqual(close.position, Position())
        opened = simulate_fill(close.position, -0.3, 110, 2, 0, 0, instrument)
        self.assertEqual(opened.position, Position(-0.3, 109))

    def test_daily_lock_persists_and_drawdown_lock_survives_rollover(self):
        policy = RiskPolicy()
        first = RiskState("2026-12-14", 10_000, 10_000, False, False)
        locked = check_risk(policy, first, first.session, 10_000, 9_550)
        self.assertTrue(locked.daily_locked)
        self.assertEqual(allowed_notional(2_000, 1_000, 9_550, locked, policy), 0)
        self.assertEqual(allowed_notional(-2_000, 1_000, 9_550, locked, policy), 0)
        recovered = check_risk(policy, locked, first.session, 10_000, 10_100)
        self.assertTrue(recovered.daily_locked)
        from dataclasses import replace
        self.assertTrue(check_risk(policy, recovered, "2026-12-15", 10_000, 10_100).daily_locked)
        rollover = check_risk(policy, replace(recovered, phase="PAUSED_UNTIL_RESET"),
                              "2026-12-15", 10_000, 10_100)
        self.assertFalse(rollover.daily_locked)
        stopped = check_risk(policy, rollover, rollover.session, 9_000, 7_500)
        self.assertTrue(stopped.drawdown_locked)
        self.assertTrue(check_risk(policy, stopped, "2026-12-16", 9_000, 10_100).drawdown_locked)

    def test_daily_boundary_and_program_floor(self):
        policy = RiskPolicy()
        initial = RiskState("2026-12-14", 100_000, 100_000, False, False)
        self.assertFalse(check_risk(policy, initial, initial.session, 98_200, 95_500.01).daily_locked)
        self.assertTrue(check_risk(policy, initial, initial.session, 98_200, 95_500).daily_locked)
        state = check_risk(policy, initial, initial.session, 100_000, 97_000, program_floor=97_000)
        self.assertEqual(state.reason, "program_floor")
        self.assertFalse(check_risk(policy, initial, initial.session, 95_000, 95_000, cash_flows=-5_000).daily_locked)
