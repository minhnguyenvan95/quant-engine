import hashlib
from pathlib import Path
import unittest

import numpy as np
import pandas as pd

import trading_portfolio as alpha
from quant_engine.frozen_signals import load_frozen_signals, supports_frozen_signals


def sample_bars():
    index = pd.date_range("2026-12-14", periods=24 * 60, freq="min", tz="UTC")
    price = 20_000 + np.arange(len(index)) * 0.04
    return pd.DataFrame(
        {
            "open": price,
            "high": price + 0.5,
            "low": price - 0.5,
            "close": price + 0.2,
            "tickvol": 10.0,
            "vol": 0.0,
            "spread": 12.0,
        },
        index=index,
    )


class FrozenPortfolioTests(unittest.TestCase):
    def test_research_export_is_byte_identical(self):
        source = Path(alpha.__file__).read_bytes()
        self.assertEqual(
            hashlib.sha256(source).hexdigest(),
            "d10da9143e72c869abee819dec8d31d4e214191bdba0ad947b53c5d501dca0ba",
        )

    def test_entrypoint_matches_replay_and_scales_only_notional(self):
        bars = sample_bars()
        targets = alpha.portfolio_targets(bars)
        for offset in (15, 60, 870, 1199, 1380):
            with self.subTest(offset=offset):
                stamp = bars.index[offset]
                history = bars.iloc[:offset]
                expected = targets.loc[stamp]
                first = alpha.portfolio_entrypoint(history, as_of_open=stamp, allocated_equity=10_000)
                second = alpha.portfolio_entrypoint(history, as_of_open=stamp, allocated_equity=12_000)
                self.assertEqual(first["net_target"], expected.net_target)
                self.assertEqual(first["gross_target"], expected.gross_target)
                self.assertEqual(second["net_target"], first["net_target"])
                self.assertAlmostEqual(second["target_notional"], first["target_notional"] * 1.2)
        self.assertGreater(targets.net_target.abs().max(), 0)

    def test_entrypoint_rejects_current_bar(self):
        bars = sample_bars()
        with self.assertRaises(ValueError):
            alpha.portfolio_entrypoint(bars, as_of_open=bars.index[-1], allocated_equity=10_000)

    def test_declarative_import_preserves_target_and_rejects_added_python(self):
        source = Path(alpha.__file__).read_bytes()
        bars = sample_bars()
        args = {"as_of_open": bars.index[-1], "allocated_equity": 10_000}
        expected = alpha.portfolio_entrypoint(bars.iloc[:-1], **args)
        self.assertEqual(load_frozen_signals(source).target(bars.iloc[:-1], **args), expected)
        changed = source.replace(b'"target_exposure": 1.0', b'"target_exposure": 0.5', 1)
        self.assertEqual(load_frozen_signals(changed).target(bars.iloc[:-1], **args)["net_target"], expected["net_target"] / 2)
        self.assertFalse(supports_frozen_signals(source + b"\nprint('do not execute imports')\n"))

    def test_replay_tracks_cost_and_compounded_equity(self):
        replay = alpha.replay(sample_bars(), initial_equity=10_000, close_at_end=True)
        self.assertEqual(replay.equity.iloc[0], 10_000)
        self.assertEqual(replay.exposure.iloc[-1], 0)
        self.assertGreater(replay.trading_cost.sum(), 0)
        self.assertTrue(np.isfinite(replay.equity).all())
        self.assertNotEqual(replay.equity.iloc[-1], 10_000)
