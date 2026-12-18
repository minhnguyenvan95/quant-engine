from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack
from datetime import datetime, timezone
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
import unittest

from quant_engine.mt5_adapter import MT5Profile, MT5Unavailable
from quant_engine.mt5_usage import MT5Usage, account_key
from quant_engine.mt5_worker import PersistentMT5Observer


_FAKE_TERMINAL = r"""
import sys
from pathlib import PureWindowsPath
from types import SimpleNamespace
from quant_engine.mt5_worker import _serve_observer

class FakeMT5:
    def __init__(self):
        self.login = int(sys.argv[1])
        self.terminal_reads = 0
        self.fail_once = sys.argv[2] == "fail"

    def initialize(self, path, *, timeout):
        self.path = path
        return True

    def shutdown(self):
        pass

    def terminal_info(self):
        self.terminal_reads += 1
        return SimpleNamespace(
            path=str(PureWindowsPath(self.path).parent),
            data_path=rf"C:\MT5Data\{self.login}",
            connected=not (self.fail_once and self.terminal_reads == 3),
            trade_allowed=True, tradeapi_disabled=False,
        )

    def account_info(self):
        return SimpleNamespace(login=self.login, server="FTMO-Server", currency="USD", margin_mode=2,
                               balance=self.login * 1000, equity=self.login * 1000, margin=0, margin_free=100,
                               currency_digits=2, credit=0, profit=0)

    def positions_get(self): return ()
    def orders_get(self): return ()
    def history_deals_get(self, *args): return ()
    def history_deals_total(self, *args): return 0

_serve_observer(sys.stdin.buffer, sys.stdout.buffer, api=FakeMT5(), watch_parent=True)
"""


class MT5ObserverTests(unittest.TestCase):
    @staticmethod
    def observer(root, usage, login, *, fail=False):
        profile = MT5Profile(fr"C:\MT5\{login}\terminal64.exe", login, "FTMO-Server",
                             fr"C:\MT5Data\{login}", "USD", "hedging")
        command = [sys.executable, "-B", "-c", _FAKE_TERMINAL, str(login), "fail" if fail else ""]
        return PersistentMT5Observer(profile, root, usage, command=command)

    def test_concurrent_accounts_reuse_connections_and_reconcile_after_worker_restart(self):
        with TemporaryDirectory() as location, ExitStack() as stack, ThreadPoolExecutor(2) as pool:
            path = Path(location)
            usage = MT5Usage(path / "usage.sqlite3")
            first, second = (self.observer(path, usage, login) for login in (11, 12))
            stack.callback(first.close)
            stack.callback(second.close)
            for _ in range(3):
                results = list(pool.map(lambda worker: worker.dashboard(), [first, second]))
                self.assertEqual([row["account"]["login"] for row in results], [11, 12])
                self.assertTrue(all(result["history_complete"] for result in results))
            report = usage.summary("UTC")
            for observer in (first, second):
                calls = {row["method"]: row["today"] for row in report["methods"] if row["account"] == observer.scope}
                self.assertEqual(calls, {"initialize": 1, "terminal_info": 6, "account_info": 6, "orders_get": 3,
                                         "positions_get": 3, "history_deals_get": 3, "history_deals_total": 3})
            old_process = first._process
            old_process.kill()
            old_process.wait(timeout=3)
            self.assertTrue(first.dashboard()["history_complete"])
            self.assertNotEqual(first._process.pid, old_process.pid)
            self.assertEqual(second.dashboard()["account"]["login"], 12)
            first.close()
            self.assertIsNone(first._process)
            report = usage.summary("UTC")
            self.assertTrue(any(row["metric"] == "reconnect_attempt" and row["account"] == first.scope
                                for row in report["metrics"]))
            self.assertTrue(any(row["method"] == "shutdown" and row["account"] == first.scope
                                for row in report["methods"]))

    def test_terminal_failure_is_not_an_empty_snapshot_and_next_connection_resyncs(self):
        with TemporaryDirectory() as location, ExitStack() as stack:
            path = Path(location)
            usage = MT5Usage(path / "usage.sqlite3")
            worker = self.observer(path, usage, 21, fail=True)
            stack.callback(worker.close)
            self.assertEqual(worker.dashboard()["positions"], [])
            with self.assertRaises(MT5Unavailable):
                worker.dashboard()
            with self.assertRaisesRegex(MT5Unavailable, "backoff"):
                worker.dashboard()
            worker._retry_at = 0  # Simulate the scheduled reconnect interval elapsing.
            snapshot = worker.dashboard()
            self.assertEqual(snapshot["positions"], [])
            self.assertTrue(snapshot["history_complete"])
            report = usage.summary("UTC", now=datetime.now(timezone.utc))
            counters = {row["method"]: row["today"] for row in report["methods"]
                        if row["account"] == account_key("FTMO-Server", 21)}
            self.assertEqual(counters["initialize"], 2)
            self.assertEqual(counters["history_deals_get"], 2)
            self.assertEqual(counters["history_deals_total"], 2)
