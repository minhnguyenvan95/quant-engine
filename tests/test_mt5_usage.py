from datetime import datetime, timezone
from importlib.util import find_spec
import json
import os
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from quant_engine.mt5_adapter import MT5Unavailable
from quant_engine.mt5_usage import MT5Usage, MeasuredMT5, TRACE_PREFIX, account_key
from quant_engine.mt5_worker import _run_worker


class MT5UsageTests(unittest.TestCase):
    @unittest.skipUnless(find_spec("MetaTrader5"), "MetaTrader5 native package is unavailable")
    def test_native_order_check_preserves_positional_request(self):
        script = """
import MetaTrader5 as api
from quant_engine.mt5_execution import portfolio_order_comment
from quant_engine.mt5_usage import MeasuredMT5

# The fresh process never initializes a terminal or sends an order.
request = {"action": api.TRADE_ACTION_DEAL, "symbol": "US100.cash", "volume": 0.01, "type": api.ORDER_TYPE_BUY}
direct_result = api.order_check(request)
direct_error = api.last_error()
measured = MeasuredMT5(api, trace=lambda *values: None)
comment = portfolio_order_comment("a" * 32, ["test-allocation"])
measured_result = measured.order_check({**request, "comment": comment})
measured_error = api.last_error()
assert direct_result is None and measured_result is None
assert measured_error == direct_error, (measured_error, direct_error)
"""
        run = subprocess.run([sys.executable, "-c", script], capture_output=True, text=True, timeout=10)
        self.assertEqual(run.returncode, 0, run.stderr)

    def test_real_call_wrappers_group_attempts_and_trade_results_by_account(self):
        now = datetime(2026, 12, 18, 2, 0, tzinfo=timezone.utc)
        with TemporaryDirectory() as directory:
            usage = MT5Usage(Path(directory) / "usage.sqlite3")
            account = account_key("Test-Broker", 10)
            api = Mock()
            api.order_send.return_value = SimpleNamespace(retcode=10024)
            recorded = []
            mt5 = MeasuredMT5(api)
            with patch.object(mt5, "_trace", side_effect=lambda *line: recorded.append(line)), patch(
                "quant_engine.mt5_usage.epoch_time", return_value=now.timestamp(),
            ):
                mt5.account_info()
                mt5.order_send({})
            trace = b"\n".join(TRACE_PREFIX + json.dumps(row).encode() for row in recorded)
            usage.collect(account, "trade", trace)
            report = MT5Usage(usage.path).summary("Europe/Prague", now=now)
            counts = {row["method"]: row["today"] for row in report["methods"]}
            self.assertEqual(counts, {"account_info": 1, "order_send": 1})
            self.assertEqual(report["retcodes"], [{"account": account, "code": 10024, "today": 1}])
            metrics = {row["metric"]: row["today"]["samples"] for row in report["metrics"]}
            self.assertEqual(metrics, {"latency:account_info": 1, "latency:order_send": 1, "trade_rejected": 1})
            api.order_send.assert_called_once_with({})

    def test_worker_timeout_records_attempt_and_does_not_retry(self):
        stderr = TRACE_PREFIX + b'["call", 123, "order_send"]\n'
        usage = Mock()
        with patch("quant_engine.mt5_worker.subprocess.run",
                   side_effect=subprocess.TimeoutExpired("worker", 25, stderr=stderr)) as run:
            with self.assertRaises(MT5Unavailable):
                _run_worker({"operation": "trade"}, 25, usage=usage, scope="account")
            run.assert_called_once()
            self.assertEqual(run.call_args.kwargs["creationflags"],
                             subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0)
        usage.collect.assert_called_once_with("account", "trade", stderr)

    def test_action_failed_and_cache_metrics_keep_daily_and_rolling_counts_separate(self):
        now = datetime(2026, 12, 18, 2, 0, tzinfo=timezone.utc)
        yesterday = now.replace(hour=0).timestamp() - 7200  # 23:00 Prague on the previous day.
        with TemporaryDirectory() as directory:
            usage = MT5Usage(Path(directory) / "usage.sqlite3")
            scope = account_key("Test-Broker", 10)
            api = Mock(TRADE_ACTION_REMOVE=8, TRADE_ACTION_MODIFY=7, TRADE_ACTION_SLTP=6)
            api.order_send.side_effect = (None, SimpleNamespace(retcode=10009))
            captured = []
            measured = MeasuredMT5(api, trace=lambda *values: captured.append(values))
            with patch("quant_engine.mt5_usage.epoch_time", return_value=yesterday):
                measured.order_send({"action": api.TRADE_ACTION_REMOVE})
            with patch("quant_engine.mt5_usage.epoch_time", return_value=now.timestamp()):
                measured.order_send({"action": api.TRADE_ACTION_SLTP})
                usage.event(scope, "display", "cache_hit")
            trace = b"\n".join(TRACE_PREFIX + json.dumps(row).encode() for row in captured)
            usage.collect(scope, "trade", trace)
            report = MT5Usage(usage.path).summary("Europe/Prague", now=now)
            metrics = {row["metric"]: (row["today"]["samples"], row["rolling_24h"]["samples"])
                       for row in report["metrics"]}
            self.assertEqual(metrics, {"order_cancellation": (0, 1), "trade_failed": (0, 1),
                                       "order_modification": (1, 1), "latency:order_send": (1, 2), "cache_hit": (1, 1)})
