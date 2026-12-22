from contextlib import ExitStack
from dataclasses import replace
from datetime import datetime, timedelta
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

import pandas as pd

import trading_portfolio as alpha
from quant_engine.artifacts import BUNDLED_PATH
from quant_engine.frozen_signals import load_frozen_signals
from quant_engine.market import validate_m1
from quant_engine.mt5_adapter import MT5HistoryMissing, MT5HistoryUnavailable, MT5Profile, MT5Reader, MT5Unavailable
from quant_engine.mt5_worker import ProcessMT5Reader, _handle, _lease
from quant_engine.simulator import simulate_history
from test_frozen_portfolio import sample_bars


class MarketTests(unittest.TestCase):
    def setUp(self):
        self.bars = sample_bars()
        self.account = SimpleNamespace(login=42, server="Test", currency="USD",
                                       balance=10000, equity=10100, margin=100, margin_free=10000)
        self.api = Mock(TIMEFRAME_M1=1)
        self.api.account_info.return_value = self.account
        self.reader = MT5Reader(MT5Profile(r"C:\MT5\terminal64.exe", 42, "Test"), self.api)

    def test_mt5_fetches_only_completed_minutes(self):
        frame = self.bars.iloc[:3].rename(columns={"tickvol": "tick_volume", "vol": "real_volume"})
        self.api.copy_rates_from.return_value = frame.assign(
            time=frame.index.as_unit("s").asi8
        ).to_records(index=False)
        actual = self.reader.completed_m1("US100.cash", self.bars.index[3], 3)
        pd.testing.assert_frame_equal(actual, validate_m1(self.bars.iloc[:3]), check_freq=False)
        self.api.copy_rates_from.assert_called_once_with(
            "US100.cash", 1, self.bars.index[2].to_pydatetime(), 3,
        )
        self.api.shutdown.assert_called_once()
        self.api.order_send.assert_not_called()

    def test_mt5_mismatch_disconnects_before_fetching(self):
        self.account.login = 99
        with self.assertRaises(MT5Unavailable):
            self.reader.completed_m1("US100.cash", self.bars.index[3], 3)
        self.api.copy_rates_from.assert_not_called()
        self.api.shutdown.assert_called_once()

    def test_wrong_terminal_data_directory_fails_before_account_read(self):
        self.api.terminal_info.return_value = SimpleNamespace(
            path=r"C:\MT5", data_path=r"C:\Wrong Data", connected=True,
        )
        reader = MT5Reader(MT5Profile(r"C:\MT5\terminal64.exe", 42, "Test", r"C:\Expected Data"), self.api)
        with self.assertRaises(MT5Unavailable):
            reader.account()
        self.api.account_info.assert_not_called()
        self.api.shutdown.assert_called_once()

    def test_dashboard_reads_broker_account_positions_orders_and_deals(self):
        self.account.profit = 100.0
        self.account.margin_level = 10_100.0
        self.account.margin_mode = 2
        self.account.trade_mode = 2
        ticket = 9_007_199_254_740_993
        self.api.positions_get.return_value = (SimpleNamespace(
            ticket=ticket, symbol="US100.cash", type=0, volume=0.25, price_open=22000.0, profit=100.0,
        ),)
        self.api.orders_get.return_value = (SimpleNamespace(
            ticket=ticket + 1, symbol="US100.cash", type=2, time_setup_msc=1000, volume_current=0.1,
        ),)
        self.api.history_deals_get.return_value = (
            SimpleNamespace(ticket=ticket + 2, time_msc=2400, profit=20.0),
            SimpleNamespace(ticket=ticket + 3, time_msc=2500, profit=30.0, commission=-1.15, fee=-0.1, swap=-0.25),
        )
        result = self.reader.dashboard()
        self.assertEqual(result["account"]["broker_trade_mode"], "real")
        self.assertEqual(result["account"]["account_mode"], "hedging")
        self.assertEqual(result["account"]["margin_level"], 10_100)
        self.assertEqual(result["account"]["profit"], 100)
        self.assertEqual(result["positions"][0]["ticket"], str(ticket))
        self.assertEqual(result["orders"][0]["volume_current"], 0.1)
        self.assertEqual(result["deals"][0]["ticket"], str(ticket + 3))
        self.assertEqual(result["deals"][0]["commission"], -1.15)
        self.assertEqual(result["deals"][0]["fee"], -0.1)
        self.assertEqual(result["deals"][0]["swap"], -0.25)
        start, end = self.api.history_deals_get.call_args.args
        self.assertEqual(end - start, timedelta(days=7))
        self.assertEqual(start.utcoffset(), timedelta(0))
        self.assertEqual(datetime.fromisoformat(result["history_from_utc"]), start)
        self.assertEqual(datetime.fromisoformat(result["history_to_utc"]), end)
        self.assertEqual(self.api.account_info.call_count, 2)
        self.assertFalse(result["history_complete"])
        self.api.shutdown.assert_called_once()
        self.api.order_send.assert_not_called()

    def test_ftmo_dashboard_counts_full_history_with_server_clock_padding(self):
        self.account.server = "FTMO-Server3"
        self.account.credit = 0.0
        self.account.currency_digits = 2
        self.api.positions_get.return_value = ()
        self.api.orders_get.return_value = ()
        self.api.history_deals_get.return_value = (SimpleNamespace(ticket=10, comment="Deposit"),)
        self.api.history_deals_total.return_value = 1
        reader = MT5Reader(MT5Profile(r"C:\MT5\terminal64.exe", 42, "FTMO-Server3"), self.api)
        result = reader.dashboard()
        start, end = self.api.history_deals_get.call_args.args
        self.api.history_deals_total.assert_called_once_with(start, end)
        self.assertEqual(end - datetime.fromisoformat(result["history_to_utc"]), timedelta(hours=3))
        self.assertEqual(datetime.fromisoformat(result["risk_history_to_utc"]), end)
        self.assertTrue(result["history_complete"])
        self.assertEqual(result["deal_time_basis"], "utc_or_ftmo_server")
        self.assertEqual(result["deals"][0]["comment"], "Deposit")
        self.api.history_deals_total.return_value = 2
        self.assertFalse(reader.dashboard()["history_complete"])

    def test_dashboard_leaves_risk_history_unverified_if_balance_changes(self):
        self.api.positions_get.return_value = ()
        self.api.orders_get.return_value = ()
        self.api.history_deals_get.return_value = ()
        self.api.history_deals_total.return_value = 0
        later = SimpleNamespace(**{**vars(self.account), "balance": 10_001})
        self.api.account_info.side_effect = (self.account, later, later)
        self.assertFalse(self.reader.dashboard()["history_complete"])

    def test_dashboard_distinguishes_no_broker_rows_from_read_failure(self):
        operations = ("positions_get", "orders_get", "history_deals_get")
        for name in operations:
            getattr(self.api, name).return_value = ()
        result = self.reader.dashboard()
        for key in ("positions", "orders", "deals"):
            self.assertEqual(result[key], [])
        for name in operations:
            with self.subTest(name=name):
                getattr(self.api, name).return_value = None
                with self.assertRaises(MT5Unavailable):
                    self.reader.dashboard()
                getattr(self.api, name).return_value = ()
        self.api.order_send.assert_not_called()

    def test_dashboard_rejects_account_switch_after_read(self):
        self.api.positions_get.return_value = ()
        self.api.orders_get.return_value = ()
        self.api.history_deals_get.return_value = ()
        self.api.account_info.side_effect = (self.account, SimpleNamespace(login=99, server="Test"))
        with self.assertRaises(MT5Unavailable):
            self.reader.dashboard()
        self.api.shutdown.assert_called_once()

    def test_dashboard_terminal_binding_is_checked_before_and_after_all_broker_reads(self):
        profile = MT5Profile(r"C:\MT5\terminal64.exe", 42, "Test", r"C:\MT5\Data")
        terminal = SimpleNamespace(path=r"C:\MT5", data_path=profile.data_path, connected=True,
                                   trade_allowed=True, tradeapi_disabled=False)
        self.api.terminal_info.side_effect = (terminal, terminal)
        self.api.positions_get.return_value = self.api.orders_get.return_value = self.api.history_deals_get.return_value = ()
        self.api.history_deals_total.return_value = 0
        reader = MT5Reader(profile, self.api)
        snapshot = reader.dashboard()
        self.assertTrue(snapshot["account"]["terminal_trade_allowed"])
        self.assertTrue(snapshot["history_complete"])
        self.assertEqual([call[0] for call in self.api.mock_calls], [
            "initialize", "terminal_info", "account_info", "positions_get", "orders_get",
            "history_deals_get", "history_deals_total", "account_info", "terminal_info", "shutdown",
        ])
        self.api.terminal_info.side_effect = (terminal, SimpleNamespace(**{**vars(terminal), "connected": False}))
        with self.assertRaises(MT5Unavailable):
            reader.dashboard()

    def test_mt5_historical_range_excludes_end_open(self):
        index = pd.date_range("2021-01-02T00:00:00Z", periods=11, freq="min")
        frame = self.bars.iloc[:10].set_axis(index[:-1]).rename(
            columns={"tickvol": "tick_volume", "vol": "real_volume"}
        )
        self.api.copy_rates_range.return_value = frame.assign(
            time=frame.index.as_unit("s").asi8
        ).to_records(index=False)
        start = index[0]
        end = index[10]
        actual = self.reader.history_m1("US100.cash", start, end)
        self.assertEqual(len(actual), 10)
        self.api.copy_rates_range.assert_called_once_with(
            "US100.cash", 1, start.to_pydatetime(), index[9].to_pydatetime(),
        )
        self.api.order_send.assert_not_called()

    def test_mt5_historical_range_distinguishes_no_bars_from_read_failure(self):
        for rates, code, error in (
            ([], None, MT5HistoryMissing),
            (None, -4, MT5HistoryMissing),
            (None, -10005, MT5HistoryUnavailable),
        ):
            with self.subTest(rates=rates, code=code):
                self.api.copy_rates_range.return_value = rates
                self.api.last_error.return_value = (code, "")
                self.api.last_error.reset_mock()
                with self.assertRaises(error):
                    self.reader.history_m1("US100.cash", self.bars.index[0], self.bars.index[-1])
                self.assertEqual(self.api.last_error.call_count, int(rates is None))
        self.api.order_send.assert_not_called()

    def test_mt5_candle_after_requested_range_reports_available_history(self):
        start = pd.Timestamp("2026-09-01T16:42:00Z")
        first_available = pd.Timestamp("2026-09-08T01:43:00Z")
        frame = self.bars.iloc[:1].rename(columns={"tickvol": "tick_volume", "vol": "real_volume"})
        self.api.copy_rates_range.return_value = frame.assign(
            time=int(first_available.timestamp())
        ).to_records(index=False)
        with self.assertRaises(MT5HistoryMissing) as error:
            self.reader.history_m1("US100.cash", start, first_available)
        self.assertEqual(error.exception.first_available_utc, first_available.isoformat())

    def test_rejects_bad_market_rows(self):
        by_case = [
            self.bars.iloc[::-1],
            self.bars.tz_localize(None),
            self.bars.assign(low=self.bars.high + 1),
            self.bars.assign(vol=float("nan")),
        ]
        for bars in by_case:
            with self.assertRaises(ValueError):
                validate_m1(bars)

    def test_historical_simulator_matches_frozen_replay(self):
        actual = simulate_history(self.bars, 20_000)
        expected = alpha.replay(self.bars, initial_equity=20_000, close_at_end=True)
        pd.testing.assert_frame_equal(actual.equity_curve.drop(columns="drawdown"), expected)
        self.assertEqual(actual.summary["final_equity"], expected.equity.iloc[-1])

    def test_historical_simulator_exits_before_the_friday_close(self):
        friday = pd.date_range("2026-11-27 16:00Z", "2026-11-27 17:59Z", freq="min")
        cutoff = pd.Timestamp("2026-11-27 17:30Z")
        reopen = pd.date_range("2026-11-29 23:00Z", periods=5, freq="min")
        index = friday.drop(cutoff).append(reopen)
        bars = pd.DataFrame(1., index=index, columns=alpha.FIELDS)
        bars.loc[:, ["open", "high", "low", "close"]] = 100.
        bars.loc[reopen, ["open", "high", "low", "close"]] = 150.
        bundled = load_frozen_signals(BUNDLED_PATH.read_bytes())
        strategy = replace(bundled, plan={**bundled.plan, "run_ids": [], "weights": []})

        result = simulate_history(bars, 20_000, strategy=strategy, close_at_end=False)
        curve = result.equity_curve
        exit_open = pd.Timestamp("2026-11-27 17:29Z")
        self.assertGreater(curve.at[pd.Timestamp("2026-11-27 17:28Z"), "exposure"], 0.)
        self.assertGreater(curve.at[exit_open, "trading_cost"], 0.)
        self.assertTrue(curve.loc[exit_open:friday[-1], ["net_target", "gross_target", "exposure"]].eq(0.).all().all())
        self.assertEqual(curve.at[reopen[0], "marked_equity"], curve.at[friday[-1], "equity"])
        self.assertEqual(curve.at[reopen[0], "financing"], 0.)
        self.assertGreater(curve.at[reopen[0], "exposure"], 0.)

        # A Friday-only export includes the exact cutoff and still must exit.
        friday_bars = bars.reindex(friday).ffill()
        tail = simulate_history(friday_bars, 20_000, strategy=strategy, close_at_end=False).equity_curve
        self.assertGreater(tail.loc[exit_open, "exposure"], 0.)
        self.assertTrue(tail.loc[cutoff:, "exposure"].eq(0.).all())


class MT5WorkerTests(unittest.TestCase):
    def test_read_waits_for_another_operation_to_release_the_terminal(self):
        profile = {"terminal_path": r"C:\MT5\terminal64.exe", "login": 42, "server": "Test"}
        with TemporaryDirectory() as directory, ExitStack() as first_read:
            locks = Path(directory)
            _lease(locks, ["terminal:" + profile["terminal_path"].casefold()], first_read)
            with (patch("quant_engine.mt5_worker.sleep", side_effect=lambda _: first_read.close()) as wait,
                  patch("quant_engine.mt5_worker.MT5Reader") as reader):
                reader.return_value.account.return_value = {"login": 42}
                self.assertEqual(_handle({"operation": "account", "profile": profile, "locks": directory}), {"login": 42})
                wait.assert_called_once()
                reader.return_value.account.assert_called_once_with()

    def test_dashboard_dispatch_only_uses_read_adapter(self):
        profile = {
            "terminal_path": r"C:\MT5\terminal64.exe", "login": 42,
            "server": "Test", "data_path": r"C:\MT5Data",
        }
        snapshot = {"account": {"login": 42}, "positions": [], "orders": [], "deals": []}
        with TemporaryDirectory() as directory, patch("quant_engine.mt5_worker.MT5Reader") as reader:
            reader.return_value.dashboard.return_value = snapshot
            self.assertEqual(_handle({
                "operation": "dashboard", "profile": profile, "locks": str(Path(directory) / "locks"),
            }), snapshot)
            reader.return_value.dashboard.assert_called_once_with()
            reader.return_value.account.assert_not_called()

    def test_dashboard_process_client_uses_bounded_worker(self):
        reader = ProcessMT5Reader(MT5Profile(r"C:\MT5\terminal64.exe", 42, "Test"), Path("locks"))
        with patch.object(reader, "_run", return_value={"positions": []}) as request:
            self.assertEqual(reader.dashboard(), {"positions": []})
            request.assert_called_once_with("dashboard", timeout=15)
