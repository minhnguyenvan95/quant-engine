import ast
from dataclasses import replace
import hashlib
import json
from pathlib import Path
import unittest
from unittest.mock import patch

import numpy as np
import pandas as pd

import trading_portfolio as alpha
from quant_engine.frozen_signals import _template_digest, load_frozen_signals, supports_frozen_signals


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


def weekly_export(policy):
    module = ast.parse(Path(alpha.__file__).read_bytes())
    config = next(node for node in module.body if isinstance(node, ast.Assign)
                  and isinstance(node.targets[0], ast.Name) and node.targets[0].id == "ACCOUNT_CONFIG")
    config.value.args[0].value = json.dumps({**alpha.ACCOUNT_CONFIG, "weekly_close": policy})
    module.body.extend(ast.parse("WEEKLY_TEMPLATE_FIXTURE = True").body)
    return ast.unparse(module).encode(), _template_digest(module)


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
        adapter = load_frozen_signals(Path(alpha.__file__).read_bytes())
        for offset in (15, 60, 870, 1199, 1380):
            with self.subTest(offset=offset):
                stamp = bars.index[offset]
                history = bars.iloc[:offset]
                expected = targets.loc[stamp]
                first = alpha.portfolio_entrypoint(history, as_of_open=stamp, allocated_equity=10_000)
                second = alpha.portfolio_entrypoint(history, as_of_open=stamp, allocated_equity=12_000)
                self.assertEqual(first["net_target"], expected.net_target)
                self.assertEqual(first["gross_target"], expected.gross_target)
                self.assertEqual(adapter.target(history, as_of_open=stamp, allocated_equity=10_000), first)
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

    def test_weekly_export_closes_on_schedule_and_stays_flat_until_broker_monday(self):
        source, template = weekly_export({"time": "23:50", "overrides": ["2026-11-27 20:15"]})
        friday = pd.date_range("2026-11-27 17:40Z", "2026-11-27 18:14Z", freq="min")
        reopen = pd.date_range("2026-11-29 21:58Z", periods=5, freq="min")
        bars = sample_bars().iloc[:len(friday) + len(reopen)].set_axis(friday.append(reopen))
        with patch("quant_engine.frozen_signals._WEEKLY_TEMPLATE", template):
            adapter = load_frozen_signals(source)
            self.assertFalse(supports_frozen_signals(source + b"\nprint('unexpected code')\n"))
        strategy = replace(adapter, plan={**adapter.plan, "run_ids": [], "weights": []})
        cutoff = pd.Timestamp("2026-11-27 17:45Z")
        monday = pd.Timestamp("2026-11-29 22:00Z")
        curve = strategy.replay(bars, initial_equity=20_000, close_at_end=False)
        self.assertGreater(curve.loc[cutoff - pd.Timedelta(minutes=1), "exposure"], 0.)
        self.assertTrue(curve.loc[cutoff:monday - pd.Timedelta(minutes=1), "exposure"].eq(0.).all())
        self.assertGreater(curve.loc[monday, "exposure"], 0.)
        for stamp, target in ((cutoff, 0.), (monday - pd.Timedelta(minutes=1), 0.), (monday, 1.)):
            with self.subTest(stamp=stamp):
                signal = strategy.target(bars.loc[bars.index < stamp], as_of_open=stamp, allocated_equity=20_000)
                self.assertEqual((signal["net_target"], signal["gross_target"], signal["target_notional"]),
                                 (target, target, 20_000 * target))
        self.assertTrue(strategy.weekly_close.is_flat(pd.Timestamp("2026-07-17 20:20Z")))
        self.assertFalse(strategy.weekly_close.is_flat(pd.Timestamp("2026-07-17 20:19Z")))

    def test_weekly_export_rejects_ambiguous_close_schedule(self):
        source, template = weekly_export({"time": "23:50", "overrides": ["2026-11-26 20:15", "2026-11-27 20:15"]})
        with patch("quant_engine.frozen_signals._WEEKLY_TEMPLATE", template):
            with self.assertRaisesRegex(ValueError, "Invalid weekly_close"):
                load_frozen_signals(source)
