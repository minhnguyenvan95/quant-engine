from base64 import b64encode
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from http.client import HTTPConnection
from http.server import ThreadingHTTPServer
from datetime import datetime, timedelta, timezone
from io import StringIO
import json
from pathlib import Path
from subprocess import CompletedProcess
from tempfile import TemporaryDirectory
from threading import Thread
from types import SimpleNamespace
import unittest
from unittest.mock import patch
from uuid import uuid4

from quant_engine.artifacts import BUNDLED_PATH, BUNDLED_SHA256
from quant_engine.demo import demo_bars
from quant_engine.mt5_adapter import MT5Unavailable
from quant_engine.mt5_usage import account_key
from quant_engine.mt5_worker import MT5Busy
from quant_engine.remote import main as remote_main, remote_handler
from quant_engine.web import REPLAY_ARCHIVE, WebApplication, handler_for


REMOTE_USERNAME = "test-user"
REMOTE_PASSWORD = "test-only-password"
REMOTE_AUTHORIZATION = "Basic " + b64encode(f"{REMOTE_USERNAME}:{REMOTE_PASSWORD}".encode()).decode()


class WebTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        directory = TemporaryDirectory()
        cls.addClassCleanup(directory.cleanup)
        app = WebApplication(Path(directory.name) / "web.sqlite3")
        cls.application = app
        cls.server = ThreadingHTTPServer(("127.0.0.1", 0), handler_for(app))
        cls.addClassCleanup(cls.server.server_close)
        cls.thread = Thread(target=cls.server.serve_forever, daemon=True)
        cls.thread.start()
        cls.addClassCleanup(cls.server.shutdown)

    def request(self, method, path, body=None, *, protected=True):
        connection = HTTPConnection("127.0.0.1", self.server.server_port, timeout=8)
        headers = {"X-Quant-Engine": "1"} if protected else {}
        try:
            connection.request(method, path, None if body is None else json.dumps(body), headers)
            response = connection.getresponse()
            return response.status, json.loads(response.read())
        finally:
            connection.close()

    def test_account_open_flows_through_api(self):
        status, accounts = self.request("GET", "/api/accounts")
        self.assertEqual(status, 200)
        path = f"/api/accounts/{accounts[0]['id']}"
        status, snapshot = self.request("POST", path + "/advance", {"count": 1})
        self.assertEqual(status, 200)
        self.assertTrue(snapshot["contributions"])
        self.assertEqual(snapshot["strategy_portfolios"][0]["sha256"], BUNDLED_SHA256)
        self.assertEqual(snapshot["strategy_portfolios"][0]["portfolio_id"], "p_e8c496f237fcec520c91")
        status, dashboard = self.request("GET", path)
        self.assertEqual(status, 200)
        self.assertEqual(dashboard["runtime"], snapshot)
        self.assertEqual(len(dashboard["history"]), 1)

    def test_backend_replay_and_write_protection(self):
        path = "/api/replay/demo"
        status, _ = self.request("POST", path, {"initial_equity": 100_000}, protected=False)
        self.assertEqual(status, 403)
        status, replay = self.request("POST", path, {"initial_equity": 100_000})
        self.assertEqual(status, 200)
        self.assertGreater(replay["summary"]["trading_cost"], 0)
        self.assertEqual(len(replay["history"]), 500)
        self.assertEqual(replay["strategy_portfolio"]["sha256"], BUNDLED_SHA256)
        self.assertEqual(replay["strategy_portfolio"]["portfolio_id"], "p_e8c496f237fcec520c91")

    def test_remote_startup_writes_a_shortcut_without_credentials(self):
        with TemporaryDirectory() as directory:
            root = Path(directory)
            password_file = root / "password.txt"
            password_file.write_text(REMOTE_PASSWORD + "\n", encoding="utf-8-sig")
            shortcut = root / "Quant Engine.url"
            origin = "https://example.trycloudflare.com"
            args = ["quant_engine.remote", "--port", "0", "--origin", origin, "--username", REMOTE_USERNAME,
                    "--password-file", str(password_file), "--shortcut", str(shortcut)]
            with (
                patch("sys.argv", args),
                patch("sys.stdout", StringIO()) as output,
                patch.object(ThreadingHTTPServer, "serve_forever"),
            ):
                remote_main()
            self.assertEqual(output.getvalue(), f"Quant Engine remote access | {origin}\n")
            self.assertEqual(shortcut.read_text(encoding="ascii"), f"[InternetShortcut]\nURL={origin}/\n")

    def start_remote_server(self, origin):
        handler = remote_handler(origin, REMOTE_USERNAME, REMOTE_PASSWORD, self.server.server_port)
        server = ThreadingHTTPServer(("127.0.0.1", 0), handler)
        self.addCleanup(server.server_close)
        thread = Thread(target=server.serve_forever, daemon=True)
        thread.start()
        self.addCleanup(server.shutdown)
        return server.server_port

    def test_remote_tunnel_accepts_credentials_when_hostname_changes(self):
        port = self.start_remote_server(None)
        for host in ("first.trycloudflare.com", "new-tunnel.example.com:443"):
            with self.subTest(host=host), closing(HTTPConnection("127.0.0.1", port, timeout=8)) as connection:
                connection.request("GET", "/api/config/risk", headers={"Host": host})
                response = connection.getresponse()
                self.assertEqual(response.status, 401)
                response.read()
                connection.request("GET", "/api/config/risk", headers={"Host": host, "Authorization": REMOTE_AUTHORIZATION})
                response = connection.getresponse()
                self.assertEqual(response.status, 200)
                response.read()

    def test_remote_tunnel_authenticates_and_forwards_same_origin_requests(self):
        host = "example.trycloudflare.com"
        origin = f"https://{host}"
        port = self.start_remote_server(origin)

        def remote_request(method, path, body=None, **headers):
            with closing(HTTPConnection("127.0.0.1", port, timeout=8)) as connection:
                connection.request(method, path, body, {"Host": host, **headers})
                response = connection.getresponse()
                return response.status, response.getheaders(), response.read()

        for path in ("/", "/open", "/app.js", "/api/config/risk"):
            status, headers, _ = remote_request("GET", path)
            self.assertEqual(status, 401)
            self.assertEqual(dict(headers)["WWW-Authenticate"], 'Basic realm="Quant Engine", charset="UTF-8"')
        wrong_password = "Basic " + b64encode(f"{REMOTE_USERNAME}:wrong".encode()).decode()
        self.assertEqual(remote_request("GET", "/", Authorization=wrong_password)[0], 401)
        self.assertEqual(remote_request("GET", "/", Cookie="__Host-quant-engine=old-session")[0], 401)

        auth = {"Authorization": REMOTE_AUTHORIZATION}
        status, headers, _ = remote_request("GET", "/open", **auth)
        self.assertEqual(status, 302)
        self.assertEqual(dict(headers)["Location"], "/#")
        status, headers, dashboard = remote_request("GET", "/", **auth)
        self.assertEqual(status, 200)
        self.assertIn(b'lang="en"', dashboard)
        self.assertNotIn("Set-Cookie", dict(headers))
        self.assertEqual(remote_request("GET", "/_access.js", **auth)[0], 404)
        self.assertEqual(remote_request("POST", "/_access", "{}", Origin=origin, **auth, **{"X-Quant-Engine": "1"})[0], 404)
        self.assertEqual(remote_request("GET", "/api/config/risk", Host="other.example", **auth)[0], 403)
        path = "/api/replay/demo"
        body = json.dumps({"initial_equity": 100_000})
        self.assertEqual(remote_request("POST", path, body, Origin=origin, **auth)[0], 403)
        headers = {**auth, "Content-Type": "application/json", "X-Quant-Engine": "1"}
        self.assertEqual(remote_request("POST", path, body, Origin="https://other.example", **headers)[0], 403)
        code, _, response = remote_request("POST", path, body, Origin=origin, **headers)
        self.assertEqual(code, 200)
        self.assertEqual(json.loads(response)["summary"]["initial_equity"], 100_000)

    def test_local_archive_replays_in_live_mode_and_refreshes_after_file_change(self):
        path = "/api/replay/archive"
        body = {"initial_equity": 100_000}
        with TemporaryDirectory() as directory:
            archive = Path(directory) / REPLAY_ARCHIVE.name
            with (
                patch("quant_engine.web.REPLAY_ARCHIVE", archive),
                patch.object(self.application, "simulation_enabled", return_value=False),
            ):
                code, missing = self.request("POST", path, body)
                self.assertEqual(code, 404)
                self.assertIn(archive.name, missing["error"])

                bars = demo_bars()
                export = bars.copy()
                timestamps = export.index.tz_convert("Europe/Helsinki")
                export.columns = [f"<{column.upper()}>" for column in export.columns]
                export.insert(0, "<TIME>", timestamps.strftime("%H:%M:%S"))
                export.insert(0, "<DATE>", timestamps.strftime("%Y.%m.%d"))
                export.to_csv(archive, sep="\t", index=False)

                code, replay = self.request("POST", path, body)
                self.assertEqual(code, 200)
                self.assertEqual(replay["archive"]["filename"], archive.name)
                self.assertEqual(replay["archive"]["start_utc"], bars.index[0].isoformat())
                self.assertEqual(replay["summary"]["bars"], len(bars))
                with patch("quant_engine.web.alpha.load_mt5") as load:
                    self.assertEqual(self.request("POST", path, body), (200, replay))
                    load.assert_not_called()

                source = BUNDLED_PATH.read_bytes().replace(b'"target_exposure": 1.0', b'"target_exposure": 0.5', 1)
                alternate = self.application.registry.register(source)
                try:
                    code, selected = self.request("POST", path, {**body, "portfolio_sha256": alternate["sha256"]})
                    self.assertEqual(code, 200)
                    self.assertEqual(selected["strategy_portfolio"]["sha256"], alternate["sha256"])
                    self.assertNotEqual(selected["summary"]["turnover"], replay["summary"]["turnover"])
                    self.assertEqual(self.request("POST", path, body), (200, replay))
                finally:
                    self.application.registry.delete(alternate["sha256"])

                export.iloc[:-1].to_csv(archive, sep="\t", index=False)
                code, updated = self.request("POST", path, body)
                self.assertEqual(code, 200)
                self.assertEqual(updated["summary"]["bars"], len(bars) - 1)

    def test_serves_english_ui_and_assets(self):
        connection = HTTPConnection("127.0.0.1", self.server.server_port, timeout=8)
        try:
            for path, expected in [
                ("/", 'lang="en"'),
                ("/app.js", "Portfolio"),
                ("/style.css", ".sidebar"),
            ]:
                connection.request("GET", path)
                response = connection.getresponse()
                self.assertEqual(response.status, 200)
                self.assertIn(expected, response.read().decode("utf-8"))
        finally:
            connection.close()

    def test_historical_replay_uses_configured_terminal_reader(self):
        status, profile = self.request("POST", "/api/mt5/profiles", {
            "name": "Test terminal", "terminal_path": r"C:\Test\terminal64.exe",
            "data_path": r"C:\Test Data",
            "login": 123, "server": "Test broker",
        })
        self.assertEqual(status, 201)
        config = self.application.configuration
        global_policy = config.global_settings()
        config.write_global({**global_policy,
                             "approved_terminals": [*global_policy["approved_terminals"], profile["terminal_path"]]},
                            expected_revision=global_policy["revision"])
        bars = demo_bars()
        start = bars.index[0].isoformat()
        end = "2026-12-16T00:00:00+00:00"
        future = (datetime.now(timezone.utc) + timedelta(hours=7)).replace(second=0, microsecond=0)
        with patch("quant_engine.mt5_worker._run_worker") as worker:
            code, error = self.request("POST", "/api/replay/profile", {
                "initial_equity": 10_000, "profile_id": profile["id"], "symbol": "US100.cash",
                "start_utc": (future - timedelta(days=1)).isoformat(), "end_utc": future.isoformat(),
            })
            self.assertEqual(code, 400)
            self.assertIn("end time is in the future", error["error"])
            worker.assert_not_called()
        with patch("quant_engine.web.MT5Reader", autospec=True) as reader:
            reader.return_value.history_m1.return_value = bars
            reader.return_value.profile = self.application._mt5_binding(config.profile(profile["id"]))
            reader.return_value.account.return_value = {"login": 123, "observed_at": "2026-12-17T00:00:00+00:00"}
            check, identity = self.request("POST", f"/api/mt5/profiles/{profile['id']}/check", {})
            self.assertEqual(check, 200)
            self.assertEqual(identity["login"], 123)
            _, profiles = self.request("GET", "/api/mt5/profiles")
            saved = next(item for item in profiles if item["id"] == profile["id"])
            self.assertEqual(saved["last_check"]["status"], "verified")
            code, replay = self.request("POST", "/api/replay/profile", {
                "initial_equity": 10_000, "profile_id": profile["id"], "symbol": "US100.cash",
                "start_utc": start, "end_utc": end,
            })
            self.assertEqual(code, 200)
            self.assertEqual(replay["summary"]["initial_equity"], 10_000)
            self.assertEqual(replay["mt5_history"]["downloaded_bars"], len(bars))
            self.assertEqual(replay["mt5_history"]["cached_bars"], 0)
            self.assertEqual(reader.call_args.args[0].login, 123)
            reader.return_value.history_m1.assert_called_once_with("US100.cash", start, end)

        for exit_code, expected_status, message, stdout in (
            (1, 503, "Could not connect", b""),
            (3, 400, "No completed M1 bars", b""),
            (3, 400, "first candle returned by this terminal is 2026-11-11 00:00 UTC",
             b'"2026-11-11T00:00:00+00:00"'),
            (4, 503, "Terminal error -2", b'"Terminal error -2 while reading M1 bars."'),
        ):
            with self.subTest(exit_code=exit_code), patch("quant_engine.mt5_worker.subprocess.run") as run:
                run.return_value = CompletedProcess([], exit_code, stdout=stdout, stderr=b"")
                code, error = self.request("POST", "/api/replay/profile", {
                    "initial_equity": 10_000, "profile_id": profile["id"], "symbol": "US100.cash",
                    "start_utc": "2026-11-01T00:00:00+00:00", "end_utc": "2026-11-11T00:00:00+00:00",
                })
                self.assertEqual(code, expected_status)
                self.assertIn(message, error["error"])

    def test_mt5_dashboard_uses_broker_observations_and_keeps_profile_history_separate(self):
        config = self.application.configuration
        profiles = [
            config.write_profile({
                "name": f"MT5 {login}", "login": login, "server": "Test broker",
                "terminal_path": rf"C:\MT5-{login}\terminal64.exe", "data_path": rf"C:\MT5-Data-{login}",
            }) for login in [560, 561]
        ]
        global_policy = config.global_settings()
        config.write_global({
            **global_policy, "approved_terminals": [
                *global_policy["approved_terminals"], *(profile["terminal_path"] for profile in profiles),
            ],
        }, expected_revision=global_policy["revision"])
        _, listed = self.request("GET", "/api/mt5/profiles")
        states = {profile["id"]: profile["connection_configured"] for profile in listed}
        self.assertTrue(all(states[profile["id"]] for profile in profiles))

        snapshots = [{
            "account": {"login": profile["login"], "server": profile["server"], "currency": "USD",
                        "balance": 123.45 + offset, "equity": 120.99 + offset,
                        "observed_at": f"2026-12-17T10:00:0{offset}+00:00"},
            "positions": [{"ticket": "12345678901234567890", "profit": -2.46}] if not offset else [],
            "orders": [], "deals": [{"ticket": "100", "profit": 1.50}] if offset else [],
            "history_from_utc": "2026-12-10T10:00:00+00:00",
            "history_to_utc": "2026-12-17T10:00:00+00:00",
        } for offset, profile in enumerate(profiles)]
        with patch("quant_engine.web.MT5Reader", autospec=True) as reader:
            reader.return_value.dashboard.side_effect = snapshots
            paths = [f"/api/mt5/profiles/{profile['id']}/dashboard" for profile in profiles]
            self.assertEqual(self.request("POST", paths[0], {}, protected=False)[0], 403)
            for offset, path in enumerate(paths):
                code, result = self.request("POST", path, {})
                self.assertEqual(code, 200)
                self.assertEqual(result["source"], "metatrader5")
                self.assertEqual(result["account"], snapshots[offset]["account"])
                self.assertEqual(result["positions"], snapshots[offset]["positions"])
                self.assertEqual(result["deals"], snapshots[offset]["deals"])
                self.assertEqual(len(result["equity_history"]), 1)
                self.assertAlmostEqual(result["equity_history"][0]["equity"], snapshots[offset]["account"]["equity"])
                self.assertEqual(self.request("POST", path, {})[1], result)
            self.assertEqual(reader.return_value.dashboard.call_count, 2)

            reader.return_value.dashboard.side_effect = MT5Busy("Concurrent read")
            reader.return_value.account.side_effect = MT5Busy("Concurrent read")
            check_path = f"/api/mt5/profiles/{profiles[0]['id']}/check"
            with patch("quant_engine.web.monotonic", return_value=1e20):
                for path in (paths[0], check_path):
                    code, error = self.request("POST", path, {})
                    self.assertEqual(code, 503)
                    self.assertIn("busy with another operation", error["error"])
            _, listed = self.request("GET", "/api/mt5/profiles")
            saved = next(profile for profile in listed if profile["id"] == profiles[0]["id"])
            self.assertEqual(saved["last_check"]["status"], "verified")

            reader.return_value.dashboard.side_effect = MT5Unavailable("Terminal unavailable")
            with patch("quant_engine.web.monotonic", return_value=1e20):
                code, error = self.request("POST", paths[0], {})
            self.assertEqual(code, 503)
            self.assertNotIn("positions", error)
            self.assertNotIn("equity_history", error)

        self.assertNotEqual(self.application.storage.path, self.application.observations.path)

    def test_live_order_is_confirmed_journaled_and_not_resent_after_unknown_outcome(self):
        config = self.application.configuration
        profile = config.write_profile({
            "name": "Trading terminal", "login": 567, "server": "Test broker",
            "terminal_path": r"C:\MT5-567\terminal64.exe", "data_path": r"C:\MT5-Data-567",
            "account_mode": "hedging",
        })
        policy = config.global_settings()
        config.write_global({**policy, "mode": "live",
                             "approved_terminals": [*policy["approved_terminals"], profile["terminal_path"]]},
                            expected_revision=policy["revision"])
        self.addCleanup(lambda: config.write_global(policy, expected_revision=config.global_settings()["revision"]))
        path = f"/api/mt5/profiles/{profile['id']}/market-orders"
        intent = {"id": uuid4().hex, "symbol": "US100.cash", "action": "buy", "volume": "0.01",
                  "revision": profile["revision"], "confirmed": True}
        now = datetime.now(timezone.utc)
        account = {"login": 567, "server": "Test broker", "currency": "USD", "currency_digits": 2,
                   "observed_at": now.isoformat(), "account_mode": "hedging", "broker_trade_mode": "real",
                   "trade_allowed": True, "trade_expert": True, "terminal_trade_allowed": True,
                   "balance": 1000, "equity": 1000, "profit": 0, "credit": 0}
        snapshot = {"account": account, "positions": [], "orders": [], "deals": [],
                    "history_complete": True, "deal_time_basis": "utc", "history_to_utc": now.isoformat(),
                    "history_from_utc": (now - timedelta(days=7)).isoformat()}
        with patch("quant_engine.web.MT5Reader", autospec=True) as mocked_reader:
            reader = mocked_reader.return_value
            reader.dashboard.return_value = snapshot
            reader.trade.side_effect = MT5Unavailable("Lost acknowledgement")
            self.assertEqual(self.request("POST", path, intent, protected=False)[0], 403)
            self.assertEqual(self.request("POST", path, {**intent, "confirmed": False})[0], 400)
            reader.trade.assert_not_called()
            code, result = self.request("POST", path, intent)
            self.assertEqual((code, result["status"]), (200, "UNKNOWN"))
            self.assertEqual(self.request("POST", path, intent), (code, result))
            self.assertEqual(self.request("POST", path, {**intent, "id": uuid4().hex})[0], 400)
            reader.trade.assert_called_once()

    def test_web_connected_allocations_use_actual_reader_balance(self):
        config = self.application.configuration
        profile = config.write_profile({
            "name": "Allocation terminal", "login": 564, "server": "Test broker",
            "terminal_path": r"C:\MT5-564\terminal64.exe", "data_path": r"C:\MT5-Data-564",
        })
        policy = config.global_settings()
        config.write_global({
            **policy, "approved_terminals": [*policy["approved_terminals"], profile["terminal_path"]],
        }, expected_revision=policy["revision"])
        path = f"/api/mt5/profiles/{profile['id']}/allocations"
        research = self.application.registry.register(BUNDLED_PATH.read_bytes() + b"\n# connected research revision\n")
        self.assertFalse(research["executable"])
        request = {"sha256": research["sha256"], "initial_budget": "99.99", "enabled": True,
                   "revision": profile["revision"]}
        snapshot = {"account": {"login": 564, "server": "Test broker", "currency": "USD",
                                "currency_digits": 2, "balance": 100, "equity": 110,
                                "observed_at": datetime.now(timezone.utc).isoformat()},
                    "positions": [], "orders": [], "deals": []}
        with patch("quant_engine.web.MT5Reader", autospec=True) as reader:
            reader.return_value.dashboard.return_value = snapshot
            self.assertEqual(self.request("POST", path, {**request, "initial_budget": "100"})[0], 400)
            code, updated = self.request("POST", path, request)
            self.assertEqual(code, 200)
            self.assertEqual(updated["allocations"][0]["initial_budget"], "99.99")
            self.assertTrue(updated["allocations"][0]["enabled"])
            self.assertEqual(self.request("POST", path, request)[0], 409)
            self.assertEqual(config.profile(profile["id"])["allocations"], updated["allocations"])

    def test_delete_detaches_allocations_from_every_mt5_profile(self):
        with TemporaryDirectory() as directory:
            app = WebApplication(Path(directory) / "delete.sqlite3")
            profiles = [app.configuration.write_profile({
                "name": f"MT5 {login}", "login": login, "server": "Test broker",
                "terminal_path": rf"C:\MT5-{login}\terminal64.exe", "data_path": rf"C:\Data-{login}",
                "allocations": [{"sha256": BUNDLED_SHA256, "initial_budget": "100.00", "enabled": True}],
            }) for login in (570, 571)]
            app.delete_portfolio(BUNDLED_SHA256)
            self.assertEqual(app.registry.list(), [])
            for profile in profiles:
                saved = app.configuration.profile(profile["id"])
                self.assertEqual(saved["allocations"], [])
                self.assertEqual(saved["revision"], profile["revision"] + 1)

    def test_global_rule_revision_and_connected_only_mode(self):
        _, original = self.request("GET", "/api/config/risk")
        body = {**original, "daily_loss_pct": 5.5}
        code, rule = self.request("POST", "/api/config/risk", body)
        self.assertEqual(code, 200)
        self.assertEqual(rule["daily_loss_pct"], 5.5)
        self.assertEqual(self.request("POST", "/api/config/risk", body)[0], 409)
        config = self.application.configuration
        policy = config.global_settings()
        try:
            config.write_global({**policy, "mode": "live"}, expected_revision=policy["revision"])
            self.assertEqual(self.request("GET", "/api/accounts"), (200, []))
            self.assertEqual(self.request("POST", "/api/replay/demo", {"initial_equity": 100_000})[0], 403)
        finally:
            config.write_global(policy, expected_revision=config.global_settings()["revision"])

    def test_probe_only_accepts_approved_executable(self):
        path = r"C:\Approved Test\terminal64.exe"
        config = self.application.configuration
        policy = config.global_settings()
        config.write_global({**policy, "approved_terminals": [*policy["approved_terminals"], path]},
                            expected_revision=policy["revision"])
        with patch("quant_engine.web.probe_terminal", return_value={"login": 563}) as probe:
            self.assertEqual(self.request("POST", "/api/mt5/probe", {"terminal_path": r"C:\Denied\terminal64.exe"})[0], 400)
            probe.assert_not_called()
            self.assertEqual(self.request("POST", "/api/mt5/probe", {"terminal_path": path.lower()}), (200, {"login": 563}))
            probe.assert_called_once_with(path, config.root / "locks", usage=self.application.mt5_usage)

    def test_display_snapshot_is_cache_only_and_expires_after_two_minutes(self):
        app = self.application
        config = app.configuration
        path = r"C:\MT5-Display\terminal64.exe"
        profile = config.write_profile({"name": "Display terminal", "login": 589, "server": "Broker",
                                        "terminal_path": path, "data_path": r"C:\MT5-Display-Data"})
        settings = config.global_settings()
        config.write_global({**settings, "approved_terminals": [*settings["approved_terminals"], path]},
                            expected_revision=settings["revision"])
        endpoint = f"/api/mt5/profiles/{profile['id']}/display"
        with patch.object(app, "mt5_reader") as reader:
            self.assertIsNone(self.request("GET", endpoint)[1]["snapshot"])
            for age in (119, 121):
                snapshot = {"account": {"observed_at": (datetime.now(timezone.utc) - timedelta(seconds=age)).isoformat()}}
                app._display_latest[profile["id"]] = (
                    account_key(profile["server"], profile["login"]), profile["revision"],
                    config.global_settings()["revision"], snapshot,
                )
                code, response = self.request("GET", endpoint)
                self.assertEqual(code, 200)
                self.assertEqual(response["snapshot"], snapshot if age < 120 else None)
            app._display_latest.pop(profile["id"])
            self.assertEqual(self.request("GET", "/api/mt5/usage")[0], 200)
            reader.assert_not_called()

    def test_dashboard_tabs_share_monitor_snapshot_and_report_monitor_failure(self):
        app = self.application
        config = app.configuration
        terminal = r"C:\MT5-Tabs\terminal64.exe"
        profile = config.write_profile({"name": "Shared snapshot", "login": 5891, "server": "Broker",
                                        "terminal_path": terminal, "data_path": r"C:\MT5-Tabs-Data"})
        settings = config.global_settings()
        config.write_global({**settings, "approved_terminals": [*settings["approved_terminals"], terminal]},
                            expected_revision=settings["revision"])
        identity = profile["id"]
        revision = config.global_settings()["revision"]
        snapshot = {"account": {"observed_at": datetime.now(timezone.utc).isoformat()}}
        self.addCleanup(app._display_latest.pop, identity, None)
        endpoint = f"/api/mt5/profiles/{identity}"
        monitor = SimpleNamespace(heartbeat=lambda _profile: {"status": "ok"})
        binding = account_key(profile["server"], profile["login"])
        with patch.object(app, "monitor", monitor), patch.object(app, "mt5_reader") as reader:
            self.assertEqual(self.request("POST", endpoint + "/dashboard", {})[0], 503)
            app._display_latest[identity] = (binding, profile["revision"], revision, snapshot)
            with ThreadPoolExecutor(max_workers=4) as pool:
                for response in pool.map(lambda _: self.request("POST", endpoint + "/dashboard", {}), range(12)):
                    self.assertEqual(response, (200, {**snapshot, "snapshot_source": "monitor_cache"}))
            old_snapshot = {"account": {"observed_at": (datetime.now(timezone.utc) - timedelta(seconds=46)).isoformat()}}
            app._display_latest[identity] = (binding, profile["revision"], revision, old_snapshot)
            self.assertEqual(self.request("POST", endpoint + "/dashboard", {})[0], 503)
            self.assertEqual(self.request("GET", endpoint + "/display")[1]["snapshot"], old_snapshot)
            app._display_latest[identity] = (binding, profile["revision"], revision - 1, snapshot)
            self.assertEqual(self.request("POST", endpoint + "/dashboard", {})[0], 503)
            app._display_latest[identity] = (account_key("Other", 5891), profile["revision"], revision, snapshot)
            self.assertEqual(self.request("POST", endpoint + "/dashboard", {})[0], 503)
            app._display_latest[identity] = (binding, profile["revision"], revision, snapshot)
            monitor.heartbeat = lambda _: {"status": "error"}
            self.assertEqual(self.request("POST", endpoint + "/dashboard", {})[0], 503)
            response = self.request("GET", endpoint + "/display")[1]
            self.assertEqual(response["connection_status"], "error")
            self.assertEqual(response["snapshot"], snapshot)
            reader.assert_not_called()

    def test_dashboard_post_trade_refresh_is_claimed_once(self):
        app = self.application
        config = app.configuration
        terminal = r"C:\MT5-Post-Trade\terminal64.exe"
        profile = config.write_profile({"name": "Post trade", "login": 5892, "server": "Broker",
                                        "terminal_path": terminal, "data_path": r"C:\MT5-Post-Trade-Data"})
        settings = config.global_settings()
        config.write_global({**settings, "approved_terminals": [*settings["approved_terminals"], terminal]},
                            expected_revision=settings["revision"])
        profile_id = profile["id"]
        app._post_trade_refresh[profile_id] = profile["revision"]
        monitor = SimpleNamespace(heartbeat=lambda _: {"status": "ok"})
        with patch.object(app, "monitor", monitor), patch.object(app, "_dashboard", return_value={"fresh": True}) as fresh:
            endpoint = f"/api/mt5/profiles/{profile_id}/dashboard"
            self.assertEqual(self.request("POST", endpoint, {}), (200, {"fresh": True}))
            self.assertEqual(self.request("POST", endpoint, {})[0], 503)
            fresh.assert_called_once_with(profile_id, fresh=True)
