from decimal import Decimal as D
import unittest

from quant_engine.ledger import Investment, effective_budgets, external_fill, internal_cross


class LedgerTests(unittest.TestCase):
    def test_allocation_keeps_its_own_gains_and_losses(self):
        a = Investment(2_000_000).fill(D("2.0"), D("10000"), D(1))
        b = Investment(2_000_000)
        self.assertEqual(a.nav(D("11000"), D(1)), 2_200_000)
        a = a.fill(D("-2.0"), D("11000"), D(1))
        self.assertEqual(a.nav(D("11000"), D(1)), 2_200_000)
        self.assertEqual(b.nav(D("11000"), D(1)), 2_000_000)
        a = a.fill(D(1), D("11000"), D(1)).fill(D(-1), D("10000"), D(1))
        self.assertEqual(a.nav(D("10000"), D(1)), 2_100_000)

    def test_cap_records_unfunded_capacity_without_changing_nav(self):
        nav = {"a": 7_000_000, "b": 5_000_000}
        budgets = effective_budgets(nav, 10_000_000)
        self.assertLess(sum(budgets.values()), 10_000_000)
        self.assertEqual(sum(nav.values()), 12_000_000)
        self.assertEqual(effective_budgets(nav, 13_000_000), nav)

    def test_internal_offset_and_partial_fill_conserve_quantities(self):
        remainder, crosses = internal_cross({"a": D(".60"), "b": D("-.20")})
        self.assertEqual(crosses, [{"buyer": "a", "seller": "b", "lots": D(".20")}])
        self.assertEqual(remainder, {"a": D(".40"), "b": D("0")})
        attributed, residual = external_fill(remainder, D(".25"))
        self.assertEqual(attributed, {"a": D(".25")})
        self.assertEqual(residual, 0)
        attributed, residual = external_fill({"a": D(".20"), "b": D(".40")}, D(".15"))
        self.assertEqual(attributed, {"a": D(".05"), "b": D(".10")})
        self.assertEqual(residual, 0)
