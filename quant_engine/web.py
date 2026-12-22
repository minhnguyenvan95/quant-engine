import argparse
from contextlib import nullcontext
from datetime import datetime, time, timedelta, timezone
from decimal import Decimal
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import logging
import os
from pathlib import Path
import re
import sqlite3
import subprocess
import sys
from tempfile import TemporaryDirectory
from threading import Lock
from time import monotonic
from urllib.parse import parse_qs, unquote, urlsplit
from uuid import uuid4
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import numpy as np
import trading_portfolio as alpha

from .artifacts import BUNDLED_SHA256, MAX_SOURCE_BYTES
from .demo import advance_demo, demo_bars
from .configuration import Configuration, windows_identity
from .connected_allocations import update_connected_allocation
from .connected_portfolio import ConnectedPortfolio
from .connected_protection import ConnectedProtection
from .connected_risk import ConnectedDailyRisk, observed_opening_positions
from .engine import RevisionConflict, SimulationEngine, encode
from .error_logs import ErrorLogs
from .market import M1RangeError
from .mt5_adapter import MT5HistoryMissing, MT5HistoryUnavailable, MT5Profile, MT5Unavailable
from .mt5_clock import display_times
from .mt5_observations import MT5Observations
from .mt5_replay_history import MT5ReplayHistory
from .mt5_worker import MT5Busy, PersistentMT5Observer, ProcessMT5Reader as MT5Reader, _hold_lock, probe_terminal
from .mt5_usage import MT5Usage, account_key
from .live_readiness import assess_live_readiness, record_standard_2_step
from .live_feed import (MAX_ARCHIVE_BYTES, SYMBOL, archive_digest, contract_snapshot, dataset_fingerprint,
                        load_archive, match_broker_clock, publish_archive)
from .live_orders import LiveOrders, order_input
from .manual_portfolio import ManualPortfolioSample, ManualTarget, live_sample_target, sample_enabled, sample_order
from .mt5_execution import TradeBlocked, broker_permissions, portfolio_tag
from .monitor import ConnectedMonitor, MonitorSnapshots
from .portfolio_performance import performance, sample_binding
from .registry import PortfolioRegistry
from .risk import RiskPolicy
from .simulator import simulate_history
from .storage import Storage
from .trade_attribution import attribute_deals
from .trading_blackouts import TradingBlackouts


STATIC = Path(__file__).with_name("static")
ASSETS = {"/": ("index.html", "text/html"), "/app.js": ("app.js", "text/javascript"),
          "/style.css": ("style.css", "text/css")}
REPLAY_ARCHIVE = STATIC.parent.parent / "data" / "US100.cash_M1_202101212200_202612112349.csv"
REPLAY_ARCHIVE_TIMEZONE = "Europe/Helsinki"
DISPLAY_SNAPSHOT_MAX_AGE = 120
DASHBOARD_SNAPSHOT_MAX_AGE = 45
LOG = logging.getLogger(__name__)


class WebApplication:
    def __init__(self, database, config_root=None):
        self.storage = Storage(database)
        self.error_logs = ErrorLogs(self.storage)
        self.registry = PortfolioRegistry(self.storage)
        self.manual_portfolio = ManualPortfolioSample(self.storage)
        self.engine = SimulationEngine(self.registry)
        self.configuration = Configuration(config_root or self.storage.path.parent / "config", self.storage)
        self.mt5_replay_history = MT5ReplayHistory(self.configuration.root / "replay-m1.sqlite3")
        self.advance_lock = Lock()
        self._replay_lock = Lock()
        self._last_archive_replay = None
        self.observations = MT5Observations(self.storage.path.with_name(f"{self.storage.path.stem}-mt5.sqlite3"))
        self.mt5_usage = MT5Usage(self.storage.path.with_name(f"{self.storage.path.stem}-mt5-usage.sqlite3"))
        self.connected_risk = ConnectedDailyRisk(self.observations.path)
        self.live_orders = LiveOrders(self.storage)
        self.trading_blackouts = TradingBlackouts(self.storage)
        self.connected_protection = ConnectedProtection(self.storage, self.live_orders)
        self.feed_directory = self.configuration.root / "live-feed"
        self.connected_portfolio = ConnectedPortfolio(self.storage, self.registry, self.feed_directory, self.live_orders)
        self._mt5_latest: dict[str, tuple[int, int, float, dict]] = {}
        self._display_latest: dict[str, tuple[str, int, int, dict]] = {}
        self._post_trade_refresh: dict[str, int] = {}
        self.monitor: ConnectedMonitor | MonitorSnapshots | None = None
        self.monitor_snapshots: MonitorSnapshots | None = None
        self.allow_automation = True
        if self.simulation_enabled() and not self.engine.accounts():
            demo = self.engine.create_account("Simulation Account", 100_000)
            if any(portfolio["sha256"] == BUNDLED_SHA256 for portfolio in self.registry.list()):
                self.engine.set_allocation(demo, BUNDLED_SHA256, 20_000, True)

    def simulation_enabled(self):
        return self.configuration.global_settings()["mode"] == "simulation"

    def replay_strategy(self, sha256=None, *, profile_id=None, sample_data=False):
        compatibility = "signal_compatible" if sample_data else "replay_compatible"
        if sha256 is None:
            profiles = [self.configuration.profile(profile_id)] if profile_id else self.configuration.profiles()
            allocated = {row["sha256"] for profile in profiles for row in profile["allocations"] if row["enabled"]}
            candidates = allocated or {item["sha256"] for item in self.registry.list() if item[compatibility]}
            if not allocated and BUNDLED_SHA256 in candidates:
                candidates = {BUNDLED_SHA256}
            if len(candidates) != 1:
                raise TradeBlocked("Select a compatible portfolio revision to replay.")
            sha256 = candidates.pop()
        if not isinstance(sha256, str) or not re.fullmatch(r"[a-f0-9]{64}", sha256):
            raise TradeBlocked("Select a valid portfolio revision to replay.")
        item = self.registry.get(sha256)
        if not item["replay_compatible"]:
            raise TradeBlocked("This portfolio revision has no compatible replay.")
        if not item[compatibility]:
            raise TradeBlocked("Choose a historical data source for this portfolio revision.")
        portfolio = {"portfolio_id": item["portfolio_id"], "sha256": sha256}
        if item["metadata"]["FROZEN_PLAN"].get("live_supported") is False:
            portfolio["research_only"] = True
        return portfolio, self.registry.replay_adapter(sha256)

    def replay_archive(self, initial_equity, portfolio, strategy, *, path=None, source_timezone=REPLAY_ARCHIVE_TIMEZONE):
        # Serialize archive runs and retain only the last chart and summary.
        path = REPLAY_ARCHIVE if path is None else path
        with self._replay_lock:
            revision = path.stat()
            key = (path, revision.st_size, revision.st_mtime_ns, source_timezone, initial_equity, portfolio["sha256"])
            if self._last_archive_replay and self._last_archive_replay[0] == key:
                return self._last_archive_replay[1]
            bars = alpha.load_mt5(path, source_timezone=source_timezone)
            result = replay_response(bars, initial_equity, portfolio, strategy)
            result["archive"] = {
                "filename": path.name,
                "source_timezone": source_timezone,
                "start_utc": bars.index[0].isoformat(),
                "end_utc": bars.index[-1].isoformat(),
            }
            self._last_archive_replay = (key, result)
            return result

    def replay_saved_archive(self, initial_equity, profile_id, sha256):
        profile = self.configuration.profile(profile_id)
        saved = profile["mappings"].get("US100", {})
        path, digest = self.saved_archive(saved)
        portfolio, strategy = self.replay_strategy(sha256, profile_id=profile_id)
        try:
            if archive_digest(path) != digest:
                raise TradeBlocked("The saved M1 archive has changed. Choose another data source.")
            zone = self.registry.archive_source_timezone(saved.get("portfolio_sha"))
            result = self.replay_archive(initial_equity, portfolio, strategy, path=path, source_timezone=zone)
        except FileNotFoundError as exc:
            raise TradeBlocked("The saved M1 archive is missing. Choose another data source.") from exc
        return {**result, "archive": {**result["archive"], "profile_name": profile["name"]}}

    def global_risk(self):
        settings = self.configuration.global_settings()
        risk = settings["risk"]
        return {"revision": settings["revision"], "mode": settings["mode"],
                "daily_loss_pct": risk["daily_loss_pct"], "day_timezone": risk["day_timezone"]}

    def update_global_risk(self, body):
        settings = self.configuration.global_settings()
        requested_zone = body.get("day_timezone", settings["risk"]["day_timezone"])
        if requested_zone != settings["risk"]["day_timezone"]:
            raise ValueError("Risk timezone cannot be changed through the dashboard")
        rate = body["daily_loss_pct"]
        if type(rate) not in (int, float) or not 0 < rate < 100:
            raise ValueError("Invalid daily loss threshold")
        policy = {**settings["risk"], "daily_loss_pct": rate}
        with self._dispatch_lock():
            self.configuration.write_global({**settings, "risk": policy}, expected_revision=body["revision"])
        return self.global_risk()

    def profiles(self):
        profiles = self.configuration.profiles()
        approved = self.configuration.approved_terminal_paths()
        with self.storage.connect() as connection:
            checks = {row["profile_id"]: dict(row) for row in connection.execute("SELECT * FROM profile_health")}
            for profile in profiles:
                for allocation in profile["allocations"]:
                    if allocation.get("allocation_id"):
                        allocation["performance"] = performance(connection, profile["id"], allocation["allocation_id"],
                                                                sample_binding(profile))
        for profile in profiles:
            current = checks.get(profile["id"])
            profile["last_check"] = current if current and current["profile_revision"] == profile["revision"] else None
            profile["connection_configured"] = bool(
                profile["data_path"] and self.configuration.terminal_is_approved(profile["terminal_path"], approved)
            )
            heartbeat = self.monitor.heartbeat(profile) if self.monitor else {
                "status": "stopped" if profile["connection_configured"] else "not_configured", "checked_at": None,
            }
            blockers = heartbeat.pop("execution_blockers", [])
            runtime = heartbeat.pop("portfolio_runtime", None)
            if runtime is None:
                blockers = [{"code": "execution_worker_unavailable", "message": "The portfolio execution worker is unavailable."}]
                runtime = {"status": "unavailable", "last_cycle_at": None}
            profile["monitor_heartbeat"] = heartbeat
            profile["portfolio_runtime"] = {**runtime, "blockers": blockers}
            profile["live_feed_upload"] = True
            for allocation in profile["allocations"]:
                if allocation.get("allocation_id"):
                    allocation["mt5_tag"] = portfolio_tag(allocation["allocation_id"])
        return profiles

    def portfolio_performance(self, sha256):
        self.registry.get(sha256)
        accounts = []
        with self.storage.connect() as db:
            for profile in self.configuration.profiles():
                for allocation in profile["allocations"]:
                    if allocation["sha256"] == sha256:
                        stats = performance(db, profile["id"], allocation.get("allocation_id"),
                                            sample_binding(profile), history=True)
                        accounts.append({"id": profile["id"], "name": profile["name"], "currency": profile["currency"],
                                         "symbol": SYMBOL, "enabled": allocation["enabled"], **stats})
        if self.simulation_enabled():
            accounts.extend(self.engine.portfolio_performance(sha256))
        return {"accounts": accounts}

    def create_profile(self, body):
        return self.configuration.write_profile(body)

    def update_profile(self, profile_id, body):
        with self._profile_lock(profile_id):
            profile = self.configuration.profile(profile_id)
            binding_fields = ("login", "server", "terminal_path", "data_path", "currency", "account_mode")
            same_binding = all(body.get(name) == profile.get(name) for name in binding_fields)
            protected = ("program", "stage", "original_capital", "program_terms", "mappings")
            values = {key: value for key, value in body.items() if key not in protected}
            if same_binding:
                values.update({key: profile.get(key) for key in protected})
            return self.configuration.write_profile(values, profile_id=profile_id, expected_revision=body["revision"])

    def probe_profile(self, terminal_path):
        settings = self.configuration.global_settings()
        approved = {windows_identity(path): path for path in settings["approved_terminals"]}
        canonical = approved.get(windows_identity(terminal_path))
        if canonical is None:
            raise ValueError("Terminal path must be approved on the Windows host")
        return probe_terminal(canonical, self.configuration.root / "locks", usage=self.mt5_usage)

    @staticmethod
    def _mt5_binding(row, *, raw_market_clock=False):
        mapping = (row.get("mappings") or {}).get("US100") or {}
        market_clock = mapping.get("market_clock") if not raw_market_clock and mapping.get("feed_verified") else None
        return MT5Profile(row["terminal_path"], row["login"], row["server"], row["data_path"],
                          row["currency"], row["account_mode"], market_clock)

    def mt5_reader(self, profile_id):
        row = self.configuration.get_approved_profile(profile_id)
        return MT5Reader(
            self._mt5_binding(row), self.configuration.root / "locks", usage=self.mt5_usage,
        )

    def start_mt5_observer(self, profile):
        return PersistentMT5Observer(self._mt5_binding(profile), self.configuration.root / "locks", self.mt5_usage)

    def check_profile(self, profile_id):
        configuration = self.configuration.profile(profile_id)
        try:
            result = self.mt5_reader(profile_id).account()
        except MT5Busy:
            raise
        except (MT5Unavailable, ValueError):
            self._save_profile_check(configuration, "unavailable", datetime.now(timezone.utc).isoformat())
            raise
        if self.configuration.profile(profile_id)["revision"] != configuration["revision"]:
            raise RevisionConflict("Profile changed while verifying identity")
        self._save_profile_check(configuration, "verified", result["observed_at"])
        return result

    def mt5_dashboard(self, profile_id):
        profile = self.configuration.get_approved_profile(profile_id)
        with self._profile_lock(profile_id):
            return display_times(profile, self._dashboard(profile_id))

    def dashboard_for_display(self, profile_id):
        if self.monitor is None:
            return self.mt5_dashboard(profile_id)
        profile = self.configuration.get_approved_profile(profile_id)
        if self._post_trade_refresh.get(profile_id) == profile["revision"]:
            with self._profile_lock(profile_id):
                if self._post_trade_refresh.pop(profile_id, None) == profile["revision"]:
                    return display_times(profile, self._dashboard(profile_id, fresh=True))
        settings = self.configuration.global_settings()
        snapshot = self._display_snapshot(
            profile, datetime.now(timezone.utc), max_age=DASHBOARD_SNAPSHOT_MAX_AGE,
            settings_revision=settings["revision"],
        )
        if snapshot is None or self.monitor.heartbeat({**profile, "connection_configured": True})["status"] != "ok":
            self.mt5_usage.event(account_key(profile["server"], profile["login"]), "dashboard", "cache_miss")
            raise MT5Unavailable("Waiting for a fresh MT5 dashboard snapshot")
        self.mt5_usage.event(account_key(profile["server"], profile["login"]), "dashboard", "cache_hit")
        return {**display_times(profile, snapshot), "snapshot_source": "monitor_cache"}

    def _display_snapshot(self, profile, now, *, max_age=DISPLAY_SNAPSHOT_MAX_AGE, settings_revision=None):
        cached = self._display_latest.get(profile["id"])
        identity = account_key(profile["server"], profile["login"])
        snapshot = None
        if cached and cached[:2] == (identity, profile["revision"]) and (
            settings_revision is None or cached[2] == settings_revision
        ):
            snapshot = cached[3]
        if isinstance(self.monitor, MonitorSnapshots):
            current = self.configuration.global_settings()["revision"] if settings_revision is None else settings_revision
            shared = self.monitor.snapshot(profile, current)
            if shared and (snapshot is None or shared["account"]["observed_at"] >= snapshot["account"]["observed_at"]):
                snapshot = shared
        if snapshot is None:
            return None
        observed = datetime.fromisoformat(snapshot["account"]["observed_at"])
        return snapshot if 0 <= (now - observed).total_seconds() < max_age else None

    def mt5_display(self, profile_id):
        profile = self.configuration.get_approved_profile(profile_id)
        now = datetime.now(timezone.utc)
        snapshot = self._display_snapshot(profile, now)
        health = self.monitor.heartbeat({**profile, "connection_configured": True})["status"] if self.monitor else "on_demand"
        self.mt5_usage.event(account_key(profile["server"], profile["login"]), "display",
                             "cache_hit" if snapshot is not None else "cache_miss")
        return {"snapshot": display_times(profile, snapshot), "max_age_seconds": DISPLAY_SNAPSHOT_MAX_AGE, "connection_status": health,
                "as_of": now.isoformat()}

    def mt5_usage_summary(self):
        now = datetime.now(timezone.utc)
        zone = self.configuration.global_settings()["risk"]["day_timezone"]
        local = now.astimezone(ZoneInfo(zone))
        opened = datetime.combine(local.date(), time.min, local.tzinfo).astimezone(timezone.utc)
        summary = self.mt5_usage.summary(zone, now=now)
        accounts = []
        approved = self.configuration.approved_terminal_paths()
        for profile in self.configuration.profiles():
            snapshot = self._display_snapshot(profile, now)
            observed = snapshot["account"]["observed_at"] if snapshot else None
            configured = bool(profile["data_path"] and
                              self.configuration.terminal_is_approved(profile["terminal_path"], approved))
            heartbeat = (
                self.monitor.heartbeat({**profile, "connection_configured": configured}) if self.monitor
                else {"status": "on_demand" if configured else "not_configured", "checked_at": None}
            )
            accounts.append({
                "key": account_key(profile["server"], profile["login"]),
                "name": profile["name"], "login": profile["login"], "server": profile["server"],
                "pending_orders": len(snapshot["orders"]) if snapshot else None,
                "opening_position_ids": observed_opening_positions(snapshot, opened, profile=profile) if snapshot else None,
                "observed_at": observed,
                "snapshot_age_seconds": round((now - datetime.fromisoformat(observed)).total_seconds(), 1) if observed else None,
                "worker_status": heartbeat["status"],
                "worker_checked_at": heartbeat["checked_at"],
                "connection_mode": "persistent" if self.monitor and self.monitor.persistent else "per_operation",
            })
        return {**summary, "accounts": accounts}

    def monitor_profile(self, profile_id, *, observer=None):
        with self._profile_lock(profile_id):
            return self._dashboard(profile_id, fresh=True, observer=observer, protect=True)

    def _profile_lock(self, profile_id):
        if not re.fullmatch(r"[a-f0-9]{32}", profile_id):
            raise KeyError("Unknown profile")
        return _hold_lock(self.configuration.root / f"profile-{profile_id}.lock", monotonic() + 4)

    def _dispatch_lock(self):
        return _hold_lock(self.configuration.root / "live-dispatch.lock", monotonic() + 4)

    def _verify_dispatch_revision(self, profile, settings):
        if (self.configuration.global_settings()["revision"] != settings["revision"]
                or self.configuration.profile(profile["id"])["revision"] != profile["revision"]):
            raise RevisionConflict("Trading configuration changed during the MT5 observation")

    def _dashboard(self, profile_id, *, fresh=False, observer=None, protect=False):
        profile = self.configuration.get_approved_profile(profile_id)
        if observer is not None and observer.profile != self._mt5_binding(profile):
            raise RevisionConflict("Profile changed before observing MT5")
        settings = self.configuration.global_settings()
        cached = self._mt5_latest.get(profile_id)
        if not fresh and cached and cached[:2] == (profile["revision"], settings["revision"]) and monotonic() - cached[2] < 3:
            return cached[3]
        try:
            snapshot = (observer if observer is not None else self.mt5_reader(profile_id)).dashboard()
        except MT5Busy:
            raise
        except MT5Unavailable:
            self._mt5_latest.pop(profile_id, None)
            self._save_profile_check(profile, "unavailable", datetime.now(timezone.utc).isoformat())
            raise
        current = self.configuration.get_approved_profile(profile_id)
        if current["revision"] != profile["revision"]:
            raise RevisionConflict("Profile changed while reading MT5")
        settings = self.configuration.global_settings()
        account = snapshot["account"]
        history = self.observations.record(profile, account)
        if protect:
            self.observations.update_deal_archive(profile, snapshot)
        risk = self.connected_risk.evaluate(profile, snapshot, daily_loss_pct=settings["risk"]["daily_loss_pct"])
        reconciliation = self.live_orders.reconcile(profile_id, snapshot)
        protection = self.connected_protection.state(profile_id)
        if protect and self.allow_automation and settings["mode"] == "live" and profile["execution_mode"] == "live":
            with self._dispatch_lock():
                self._verify_dispatch_revision(profile, settings)
                protection = self.connected_protection.observe(
                    profile, snapshot, risk, reconciliation, self.mt5_reader(profile_id),
                )
            if protection.get("last_outcome"):
                reconciliation = {**reconciliation, "current": False,
                                  "reason": "A fresh broker snapshot is required after the protection request."}
        if protection.get("phase") == "flattening" and risk["phase"] == "active":
            risk = {**risk, "phase": "blocked_unverified", "reason_code": "protection_reconciliation_pending",
                    "reason": "New exposure is locked until the previous protective liquidation is reconciled."}
        live_worker = self.allow_automation and self.monitor is not None and settings["mode"] == "live"
        if live_worker and isinstance(self.monitor, MonitorSnapshots):
            live_worker = self.monitor.heartbeat({**profile, "connection_configured": True})["status"] == "ok"
        now = datetime.now(timezone.utc)
        blackout = self.trading_blackouts.status(now)
        readiness = assess_live_readiness(profile, snapshot, now=now, blackout=blackout, runtime={
            "broker_permissions_verified": broker_permissions(account),
            "reconciliation_current": reconciliation["current"],
            "risk_guard_ready": protection.get("ready") is True,
            "execution_worker_ready": live_worker,
        })
        if protect and self.allow_automation:
            self._log_execution_gates(profile, settings, risk, reconciliation, protection, readiness)
        runtime = {"status": "blocked", "last_cycle_at": None}
        if live_worker and readiness["execution_calendar"]["status"] in {"waiting", "blackout"}:
            runtime["status"] = "paused" if readiness["execution_calendar"]["status"] == "blackout" else "waiting"
        if protect and live_worker and readiness["ready_for_arming"] and risk["phase"] == "active":
            with self._dispatch_lock():
                self._verify_dispatch_revision(profile, settings)
                now = datetime.now(timezone.utc)
                blackout = self.trading_blackouts.status(now)
                runtime = self.connected_portfolio.cycle(profile, snapshot, risk, self.mt5_reader(profile_id),
                                                         now=now, blackout=blackout)
            if runtime.get("reason") and runtime["status"] == "blocked":
                readiness["status"], readiness["ready_for_arming"] = "blocked", False
                readiness["blockers"].append({"code": "live_cycle_blocked", "message": runtime["reason"]})
            if runtime.get("order_status") in {"DONE", "PARTIAL", "UNKNOWN"}:
                reconciliation = {**reconciliation, "current": False,
                                  "reason": "A fresh broker snapshot is required after the portfolio request."}
                readiness["status"], readiness["ready_for_arming"] = "blocked", False
                readiness["blockers"].append({"code": "broker_state_unreconciled", "message": reconciliation["reason"]})
        elif live_worker and risk["phase"] != "active":
            runtime["reason"] = risk.get("reason")
        if protect and reconciliation["current"]:
            self.connected_portfolio.observe_performance(profile, snapshot, lambda: self.mt5_reader(profile_id))
        deals = [{key: value for key, value in row.items() if key != "comment"} for row in snapshot["deals"]]
        attribute_deals(self.storage, profile, deals)
        manual = settings["mode"] == "live" and profile["execution_mode"] == "live" and broker_permissions(account)
        result = {**snapshot, "source": "metatrader5", "execution_mode": profile["execution_mode"],
                  "deals": deals, "equity_history": history, "daily_risk": risk,
                  "reconciliation": reconciliation, "protection": protection, "portfolio_runtime": runtime,
                  "manual_trading": {"can_close": manual, "can_open": manual and risk["phase"] == "active"},
                  "execution_readiness": readiness}
        self._save_profile_check(profile, "verified", account["observed_at"])
        self._mt5_latest[profile_id] = (profile["revision"], settings["revision"], monotonic(), result)
        self._display_latest[profile_id] = (account_key(profile["server"], profile["login"]),
                                             profile["revision"], settings["revision"], result)
        self._post_trade_refresh.pop(profile_id, None)
        if protect and self.monitor_snapshots is not None:
            self.monitor_snapshots.record(profile, "ok", settings_revision=settings["revision"], snapshot=result)
        return result

    def _log_execution_gates(self, profile, settings, risk, reconciliation, protection, readiness):
        identity = profile["id"]
        portfolio = {}
        if any(row["enabled"] for row in profile["allocations"]):
            if settings["mode"] != "live":
                portfolio["workspace_live_disabled"] = "Live portfolio execution is disabled for this workspace."
            else:
                if risk["phase"] != "active":
                    code = risk.get("reason_code", risk["phase"])
                    portfolio[code] = f"{code} · {risk.get('reason') or risk['phase']}"
                for blocker in readiness["blockers"]:
                    code = blocker["code"]
                    if code == "risk_guard_unavailable" and risk["phase"] != "active":
                        continue
                    message = reconciliation.get("reason") if code == "broker_state_unreconciled" else blocker["message"]
                    portfolio[code] = f"{code} · {message or blocker['message']}"
        elif profile["allocations"] and settings["mode"] == "live":
            portfolio["allocations_disabled"] = "Opening orders are blocked because all portfolio allocations are disabled."
        self.error_logs.blockers("Portfolio execution gate", identity, SYMBOL, portfolio)
        protective = {}
        if (risk["phase"] in {"paused_daily_loss", "paused_maximum_loss"}
                or protection.get("phase") == "flattening"):
            if protection.get("reason"):
                order = protection.get("blocked_order")
                context = (f"{order['symbol']} {order['action'].upper()} {order['volume']} lot · ticket {order['ticket']} · "
                           if order else "")
                protective["blocked"] = f"{context}Protective reduction blocked · {protection['reason']}"
            if protection.get("unattributed"):
                protective["ownership"] = "Protective reduction cannot verify ownership of all open positions or orders."
        self.error_logs.blockers("Protective MT5 order", identity, SYMBOL, protective)

    def trade_mt5(self, profile_id, body):
        intent = None
        try:
            intent = order_input(body)
            self.configuration.get_approved_profile(profile_id)
            with self._profile_lock(profile_id), self._dispatch_lock():
                snapshot = self._dashboard(profile_id, fresh=True)
                profile = self.configuration.get_approved_profile(profile_id)
                if profile["revision"] != intent["revision"]:
                    raise RevisionConflict("Profile changed before sending the order")
                if self.simulation_enabled() or profile["execution_mode"] != "live":
                    raise TradeBlocked("Live trading is unavailable for this workspace or profile.")
                reader = self.mt5_reader(profile_id)
                return self._dispatch_live_order(profile, intent, reader, snapshot)
        except (ValueError, MT5Unavailable, KeyError) as exc:
            message = str(exc) or "The order could not be prepared."
            symbol = body.get("symbol")
            if not isinstance(symbol, str) or not re.fullmatch(r"[\x21-\x7E]{1,32}", symbol):
                symbol = None
            if intent:
                ticket = f" · ticket {intent['ticket']}" if intent["ticket"] else ""
                message = (
                    f"{intent['action'].upper()} {intent['volume']} lot{ticket} · Blocked · {message} · request {intent['id']}"
                )
            elif body.get("action") in ("buy", "sell", "close"):
                message = f"{body['action'].upper()} · Blocked · {message}"
            self.error_logs.record("Manual MT5 order", message, profile_id=profile_id,
                                   symbol=symbol)
            raise

    def _dispatch_live_order(self, profile, intent, reader, snapshot, *, sample=False):
        profile_id = profile["id"]
        try:
            result = self.live_orders.submit(profile, intent, reader, snapshot, snapshot["daily_risk"], sample=sample)
            if result["status"] in {"DONE", "PARTIAL", "UNKNOWN"}:
                self._display_latest.pop(profile_id, None)
                if isinstance(self.monitor, MonitorSnapshots):
                    self.monitor.clear(profile_id)
                self._post_trade_refresh[profile_id] = profile["revision"]
            return result
        finally:
            self._mt5_latest.pop(profile_id, None)

    def submit_manual_sample(self, body):
        portfolio = ManualTarget(body.get("net_target"))
        submission_id = body.get("id", uuid4().hex)
        if not isinstance(submission_id, str) or not re.fullmatch(r"[a-f0-9]{32}", submission_id):
            raise TradeBlocked("Provide a valid sample submission ID.")
        with _hold_lock(self.configuration.root / "manual-sample.lock", monotonic() + 4):
            settings = self.configuration.global_settings()
            profiles = [row for row in self.configuration.profiles() if sample_enabled(row)] if settings["mode"] == "live" else []
            sample, started = self.manual_portfolio.start(submission_id, portfolio, profiles, settings["mode"])
            if not started:
                return sample
            notional = Decimal(str(portfolio.net_target)) * sample["allocated_equity"]
            for profile, outcome in zip(profiles, sample["accounts"]):
                try:
                    self._submit_manual_sample_account(profile, settings, notional, outcome)
                except MT5Busy:
                    outcome.update(status="BLOCKED", message="The MT5 terminal is busy. Check the results and try again.")
                except MT5Unavailable:
                    outcome.update(status="BLOCKED", message="Could not connect to the configured MT5 account.")
                except ValueError as exc:
                    outcome.update(status="BLOCKED", message=str(exc))
                except Exception:
                    LOG.exception("Manual sample failed for MT5 profile %s", profile["id"])
                    outcome.update(status="ERROR", message="Could not verify the submission. Check MT5 before retrying.")
                self.manual_portfolio.save(sample)
            return sample

    def _submit_manual_sample_account(self, profile, settings, notional, outcome):
        profile_id = profile["id"]
        target = None
        while True:
            with self._profile_lock(profile_id):
                self._verify_dispatch_revision(profile, settings)
                self.configuration.get_approved_profile(profile_id)
                if profile["execution_mode"] != "live" or profile["currency"] != "USD" or profile["account_mode"] != "hedging":
                    raise TradeBlocked("The sample requires a live USD hedging account.")
                reader = self.mt5_reader(profile_id)
                if target is None:
                    target = live_sample_target(reader, notional)
                    outcome["target_lots"] = str(target[1])
                instrument, desired = target
                snapshot = self._dashboard(profile_id, fresh=True)
                account = snapshot["account"]
                if account["currency"] != "USD" or account["account_mode"] != "hedging":
                    raise TradeBlocked("The verified MT5 account must use USD and hedging.")
                if not snapshot["reconciliation"]["current"]:
                    status = "AWAITING_RECONCILIATION" if outcome["orders"] else "BLOCKED"
                    outcome.update(status=status, message=snapshot["reconciliation"]["reason"])
                    return
                book = [position for position in snapshot["positions"] if position["symbol"] == SYMBOL]
                owned = self.live_orders.manual_sample_positions(profile_id, book)
                intent = sample_order(profile, snapshot, book, owned, instrument, desired, notional, uuid4().hex)
                if intent is None:
                    if notional and not desired:
                        outcome.update(status="BELOW_MINIMUM", message="The target is smaller than the MT5 minimum lot.")
                    else:
                        outcome.update(status="FILLED" if outcome["orders"] else "AT_TARGET")
                    return
                with self._dispatch_lock():
                    self._verify_dispatch_revision(profile, settings)
                    order = self._dispatch_live_order(profile, intent, reader, snapshot, sample=True)
                outcome["orders"].append(order)
                if order["status"] != "DONE":
                    outcome["status"] = order["status"]
                    return

    def set_mt5_allocation(self, profile_id, body):
        with self._profile_lock(profile_id):
            account = self._dashboard(profile_id)["account"]
            return update_connected_allocation(self.configuration, self.registry, profile_id, body, account=account)

    def saved_archive(self, mapping):
        digest = mapping.get("archive_digest")
        if (mapping.get("feed_verified") is not True or not isinstance(digest, str)
                or not re.fullmatch(r"[a-f0-9]{64}", digest)):
            raise TradeBlocked("Verify an M1 archive for this account before reusing it.")
        return self.feed_directory / (digest + ".tsv"), digest

    def attach_live_feed(self, profile_id, revision, portfolio, reference=None, path=None):
        profile = self.configuration.get_approved_profile(profile_id)
        if type(revision) is not int or profile["revision"] != revision:
            raise RevisionConflict("Profile changed before the archive was verified")
        if profile["currency"] != "USD" or profile["account_mode"] != "hedging":
            raise TradeBlocked("The current live US100 adapter supports USD hedging accounts.")
        if not isinstance(portfolio, str) or not re.fullmatch(r"[a-f0-9]{64}", portfolio):
            raise TradeBlocked("Choose a portfolio revision for the M1 archive.")
        item = self.registry.get(portfolio)
        if item["metadata"]["FROZEN_PLAN"].get("live_supported") is False:
            raise TradeBlocked("This research-only export is available through Historical Replay.")
        if not item["signal_compatible"] or (item["metadata"].get("VERIFICATION") or {}).get("passed") is not True:
            raise TradeBlocked("This export needs a compatible and verified frozen signal graph.")
        existing_digest = None
        if path is None:
            saved = profile["mappings"].get("US100", {})
            path, existing_digest = self.saved_archive(saved)
            reference = saved.get("evidence_reference")
        if not isinstance(reference, str) or not reference.strip() or len(reference) > 250:
            raise TradeBlocked("Provide a portfolio and the reference for its complete M1 archive.")
        try:
            digest = archive_digest(path)
        except OSError as exc:
            raise TradeBlocked("The M1 archive could not be read. Upload a complete archive for this account.") from exc
        if existing_digest and digest != existing_digest:
            raise TradeBlocked("The saved M1 archive has changed. Upload a complete archive for this account.")
        archive = load_archive(path, item["metadata"])
        try:
            verified_signals = self.registry.signal_adapter(portfolio).verify_development(archive, item["metadata"])
        except (ValueError, KeyError) as exc:
            raise TradeBlocked(str(exc)) from exc
        canonical_dataset = dataset_fingerprint(digest, item["metadata"]["ACCOUNT_CONFIG"]["source_timezone"])
        probe_cutoff = datetime.now(timezone.utc) - timedelta(hours=3, minutes=1)
        overlap = archive.loc[:probe_cutoff].iloc[-30:]
        if len(overlap) != 30:
            raise TradeBlocked("The archive needs completed bars old enough to verify the broker clock.")
        with self._profile_lock(profile_id):
            profile = self.configuration.get_approved_profile(profile_id)
            if profile["revision"] != revision:
                raise RevisionConflict("Profile changed during archive verification")
            binding = self._mt5_binding(profile, raw_market_clock=True)
            reader = MT5Reader(binding, self.configuration.root / "locks", usage=self.mt5_usage)
            contract = contract_snapshot(reader.instrument(SYMBOL))
            if contract["point"] != item["metadata"].get("ACCOUNT_CONFIG", {}).get("point_size"):
                raise TradeBlocked("The MT5 point size does not match the portfolio's historical spread units.")
            market_clock = match_broker_clock(
                overlap, reader, ftmo=re.fullmatch(r"FTMO-Server[0-9]*", profile["server"], re.IGNORECASE) is not None,
            )
            if existing_digest is None:
                publish_archive(path, self.feed_directory, digest)
            mapping = {"broker_symbol": SYMBOL, "instrument_verified": True, "economics_verified": True,
                       "feed_verified": True, "evidence_reference": reference.strip(), "contract": contract,
                       "archive_digest": digest, "portfolio_sha": portfolio, "market_clock": market_clock,
                       "verified_development_signals": verified_signals,
                       "matches_export_dataset": canonical_dataset == item["metadata"]["RESEARCH_ENVIRONMENT"].get("dataset")}
            previous = profile["mappings"].get("US100", {})
            checks = dict(previous.get("portfolio_feeds", {}))
            if previous.get("portfolio_sha") and previous.get("feed_verified"):
                checks[previous["portfolio_sha"]] = {key: value for key, value in previous.items()
                                                     if key != "portfolio_feeds"}
            checks[portfolio] = mapping.copy()
            mapping["portfolio_feeds"] = checks
            return self.configuration.write_profile(
                {**profile, "mappings": {**(profile.get("mappings") or {}), "US100": mapping}},
                profile_id=profile_id, expected_revision=revision,
            )

    def check_mt5_instrument(self, profile_id):
        with self._profile_lock(profile_id):
            profile = self.configuration.get_approved_profile(profile_id)
            mapping = (profile.get("mappings") or {}).get("US100") or {}
            symbol = mapping.get("broker_symbol") or "US100.cash"
            instrument = self.mt5_reader(profile_id).instrument(symbol)
            if self.configuration.profile(profile_id)["revision"] != profile["revision"]:
                raise RevisionConflict("Profile changed while checking the instrument")
            return instrument

    def mt5_trade_history(self, profile_id, *, backfill=False):
        profile = self.configuration.get_approved_profile(profile_id)
        def archived(profile, archive):
            if archive:
                attribute_deals(self.storage, profile, archive["deals"])
            return {"archive": display_times(profile, archive)}

        if not backfill:
            return archived(profile, self.observations.deal_archive(profile))
        with self._profile_lock(profile_id):
            profile = self.configuration.get_approved_profile(profile_id)
            archive = self.observations.deal_archive(profile)
            if archive and 0 <= (
                datetime.now(timezone.utc) - datetime.fromisoformat(archive["history_to_utc"])
            ).total_seconds() < DISPLAY_SNAPSHOT_MAX_AGE:
                return archived(profile, archive)
            history = self.mt5_reader(profile_id).account_history()
            if self.configuration.profile(profile_id)["revision"] != profile["revision"]:
                raise RevisionConflict("Profile changed while checking MT5 deal history")
            self.observations.update_deal_archive(profile, history, full=True)
            return archived(profile, self.observations.deal_archive(profile))

    def save_ftmo_account(self, profile_id, body):
        with self._profile_lock(profile_id):
            profile = self.configuration.get_approved_profile(profile_id)
            revision = body.get("revision")
            if type(revision) is not int or revision != profile["revision"]:
                raise RevisionConflict("Profile changed before saving FTMO account terms")
            try:
                updated = record_standard_2_step(profile, body)
            except ValueError as exc:
                raise TradeBlocked(str(exc)) from exc
            return self.configuration.write_profile(updated, profile_id=profile_id, expected_revision=revision)

    def delete_portfolio(self, sha256):
        with self._dispatch_lock(), self.storage.connect(write=True) as connection:
            self.registry.delete(sha256, connection=connection)
            self.configuration.remove_portfolio_allocations(connection, sha256)

    def _save_profile_check(self, profile, status, timestamp):
        with self.storage.connect(write=True) as connection:
            connection.execute(
                """INSERT INTO profile_health VALUES (?, ?, ?, ?)
                   ON CONFLICT (profile_id) DO UPDATE SET profile_revision=excluded.profile_revision,
                   status=excluded.status, checked_at=excluded.checked_at
                   WHERE excluded.profile_revision >= profile_health.profile_revision
                     AND excluded.checked_at >= profile_health.checked_at""",
                (profile["id"], profile["revision"], status, timestamp),
            )


def replay_equity(value):
    amount = float(value)
    if not np.isfinite(amount) or amount <= 0:
        raise TradeBlocked("Enter a positive, finite starting equity.")
    return amount


def replay_response(bars, initial_equity, portfolio, strategy, *, history_end=None):
    replay = simulate_history(bars, initial_equity, strategy=strategy, history_end=history_end)
    curve = replay.equity_curve
    positions = np.unique(np.linspace(0, len(curve) - 1, min(len(curve), 500), dtype=int))
    return {
        "summary": replay.summary,
        "strategy_portfolio": portfolio,
        "history": [
            {"open_utc": stamp.isoformat(), "equity": row.equity, "drawdown": row.drawdown}
            for stamp, row in curve.iloc[positions].iterrows()
        ],
    }


def handler_for(app):
    class Handler(BaseHTTPRequestHandler):
        def respond(self, status, body, content_type="application/json"):
            if status >= 500 and isinstance(body, dict) and "error" in body:
                path = urlsplit(self.path).path
                order_unavailable = status == HTTPStatus.SERVICE_UNAVAILABLE and path.endswith("/market-orders")
                if not path.startswith("/api/error-logs") and not order_unavailable:
                    app.error_logs.record(f"{self.command} {path}", body["error"])
            if not isinstance(body, bytes):
                body = encode(body).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", f"{content_type}; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("Content-Security-Policy",
                             "default-src 'self'; object-src 'none'; frame-ancestors 'none'; base-uri 'none'")
            self.end_headers()
            self.wfile.write(body)

        def read_body(self, maximum):
            length = int(self.headers.get("Content-Length", "0"))
            if not 0 < length <= maximum:
                raise ValueError("Invalid request size")
            body = self.rfile.read(length)
            if len(body) != length:
                raise ValueError("Incomplete request body")
            return body

        def json_body(self):
            value = json.loads(self.read_body(64 * 1024))
            if not isinstance(value, dict):
                raise ValueError("Expected JSON object")
            return value

        def save_archive(self, path):
            remaining = int(self.headers.get("Content-Length", "0"))
            if not 0 < remaining <= MAX_ARCHIVE_BYTES:
                raise TradeBlocked("The M1 archive must be smaller than 256 MiB.")
            self.connection.settimeout(30)
            with path.open("wb") as stream:
                while remaining:
                    data = self.rfile.read(min(1024 * 1024, remaining))
                    if not data:
                        raise TradeBlocked("The M1 archive upload was incomplete.")
                    stream.write(data)
                    remaining -= len(data)

        def handle_request(self):
            port = self.server.server_port
            allowed_hosts = {f"127.0.0.1:{port}", f"localhost:{port}"}
            host = self.headers.get("Host")
            if host not in allowed_hosts:
                return self.respond(403, {"error": "Use the authenticated Quant Engine tunnel for remote access."})
            if self.command == "POST" and (
                self.headers.get("X-Quant-Engine") != "1"
                or self.headers.get("Origin") not in (None, f"http://{host}")
            ):
                return self.respond(403, {"error": "Submit this request from the Quant Engine dashboard."})
            try:
                self.dispatch(urlsplit(self.path).path)
            except BrokenPipeError:
                return
            except MT5Busy:
                self.respond(HTTPStatus.SERVICE_UNAVAILABLE, {
                    "error": "The MT5 terminal is busy with another operation. Try again in a few seconds.",
                })
            except MT5Unavailable:
                self.respond(HTTPStatus.SERVICE_UNAVAILABLE, {"error": "Could not connect to the configured MT5 account."})
            except KeyError:
                self.respond(HTTPStatus.NOT_FOUND, {"error": "The requested record was not found."})
            except sqlite3.IntegrityError:
                self.respond(HTTPStatus.CONFLICT, {"error": "The record already exists or is in use."})
            except RevisionConflict:
                self.respond(HTTPStatus.CONFLICT, {"error": "The configuration changed or the profile already exists. Reload and try again."})
            except (M1RangeError, TradeBlocked) as exc:
                self.respond(HTTPStatus.BAD_REQUEST, {"error": str(exc)})
            except (ValueError, TypeError, AttributeError, OverflowError, ZoneInfoNotFoundError):
                self.respond(HTTPStatus.BAD_REQUEST, {"error": "Invalid input. Check the form or uploaded file."})
            except Exception:
                LOG.exception("Request failed")
                self.respond(HTTPStatus.INTERNAL_SERVER_ERROR, {"error": "An unexpected error occurred."})

        do_GET = handle_request
        do_POST = handle_request

        def dispatch(self, path):
            if path == "/api/portfolios/manual-sample":
                if self.command == "GET":
                    return self.respond(200, app.manual_portfolio.get())
                try:
                    return self.respond(200, app.submit_manual_sample(self.json_body()))
                except (ValueError, MT5Unavailable) as exc:
                    app.error_logs.record("Manual portfolio sample", f"Submission blocked · {exc}", symbol=SYMBOL)
                    raise
            if self.command == "GET" and path == "/api/error-logs":
                cursor = parse_qs(urlsplit(self.path).query).get("before", [None])[0]
                before = int(cursor) if cursor is not None else None
                if before is not None and not 0 < before < 2**63:
                    raise ValueError("Invalid error log cursor")
                return self.respond(200, app.error_logs.page(before))
            if self.command == "POST" and path == "/api/error-logs/clear":
                self.json_body()
                return self.respond(200, app.error_logs.clear())
            if path == "/api/trading-blackouts":
                if self.command == "GET":
                    return self.respond(200, app.trading_blackouts.dashboard())
                with app._dispatch_lock():
                    return self.respond(200, app.trading_blackouts.update(self.json_body()))
            if path == "/api/config/risk" and self.command == "POST":
                return self.respond(200, app.update_global_risk(self.json_body()))
            if self.command == "GET":
                if path in ASSETS:
                    filename, content_type = ASSETS[path]
                    return self.respond(200, (STATIC / filename).read_bytes(), content_type)
                if path == "/api/accounts":
                    return self.respond(200, app.engine.accounts() if app.simulation_enabled() else [])
                if path == "/api/config/risk":
                    return self.respond(200, app.global_risk())
                if path == "/api/portfolios":
                    return self.respond(200, app.registry.list())
                performance = re.fullmatch(r"/api/portfolios/([a-f0-9]{64})/performance", path)
                if performance:
                    return self.respond(200, app.portfolio_performance(performance[1]))
                if path == "/api/mt5/profiles":
                    return self.respond(200, app.profiles())
                archive = re.fullmatch(r"/api/mt5/profiles/([a-f0-9]{32})/trade-history", path)
                if archive:
                    return self.respond(200, app.mt5_trade_history(archive[1]))
                if path == "/api/mt5/usage":
                    return self.respond(200, app.mt5_usage_summary())
                display = re.fullmatch(r"/api/mt5/profiles/([a-f0-9]{32})/display", path)
                if display:
                    return self.respond(200, app.mt5_display(display[1]))
            else:
                if path == "/api/mt5/probe":
                    return self.respond(200, app.probe_profile(self.json_body()["terminal_path"]))
                if path == "/api/accounts":
                    if not app.simulation_enabled():
                        return self.respond(403, {"error": "This workspace is using MT5 accounts."})
                    body = self.json_body()
                    account_id = app.engine.create_account(body["name"], float(body["initial_equity"]), body["symbol"])
                    return self.respond(201, {"id": account_id})
                if path == "/api/portfolios":
                    result = app.registry.register(self.read_body(MAX_SOURCE_BYTES))
                    return self.respond(201, result)
                portfolio_delete = re.fullmatch(r"/api/portfolios/([a-f0-9]{64})", path)
                if portfolio_delete:
                    app.delete_portfolio(portfolio_delete[1])
                    return self.respond(200, {"deleted": portfolio_delete[1]})
                if path == "/api/mt5/profiles":
                    return self.respond(201, app.create_profile(self.json_body()))
                if path == "/api/replay/archive":
                    body = self.json_body()
                    amount = replay_equity(body["initial_equity"])
                    try:
                        return self.respond(200, app.replay_archive(amount, *app.replay_strategy(body.get("portfolio_sha256"))))
                    except FileNotFoundError:
                        return self.respond(404, {
                            "error": f"Local history is missing. Place {REPLAY_ARCHIVE.name} in the data folder "
                                     "or select another data source.",
                        })
                if path == "/api/replay/saved-archive":
                    body = self.json_body()
                    return self.respond(200, app.replay_saved_archive(
                        replay_equity(body["initial_equity"]), body["profile_id"], body.get("portfolio_sha256"),
                    ))
                if path == "/api/replay/demo":
                    if not app.simulation_enabled():
                        return self.respond(403, {"error": "Select local history, MT5 history, or an export file."})
                    body = self.json_body()
                    amount = replay_equity(body["initial_equity"])
                    portfolio, strategy = app.replay_strategy(body.get("portfolio_sha256"), sample_data=True)
                    return self.respond(200, replay_response(demo_bars(), amount, portfolio, strategy))
                if path == "/api/replay/mt5":
                    amount = replay_equity(self.headers.get("X-Initial-Equity", "100000"))
                    portfolio, strategy = app.replay_strategy(self.headers.get("X-Portfolio-Revision"))
                    with TemporaryDirectory(dir=app.storage.path.parent) as directory:
                        upload = Path(directory) / "bars.tsv"
                        self.save_archive(upload)
                        zone = self.headers.get("X-Source-Timezone", strategy.account_config["source_timezone"])
                        bars = alpha.load_mt5(upload, source_timezone=zone)
                    return self.respond(200, replay_response(bars, amount, portfolio, strategy))
                if path == "/api/replay/profile":
                    body = self.json_body()
                    amount = replay_equity(body["initial_equity"])
                    symbol = body["symbol"].strip()
                    if not symbol:
                        return self.respond(400, {"error": "Enter the MT5 symbol."})
                    reader = app.mt5_reader(body["profile_id"])
                    portfolio, strategy = app.replay_strategy(body.get("portfolio_sha256"), profile_id=body["profile_id"])
                    try:
                        bars, stats = app.mt5_replay_history.load(
                            reader, body["profile_id"], symbol, body["start_utc"], body["end_utc"],
                        )
                    except MT5HistoryMissing as exc:
                        return self.respond(HTTPStatus.BAD_REQUEST, {
                            "error": str(exc), "first_available_utc": exc.first_available_utc,
                        })
                    except MT5HistoryUnavailable as exc:
                        return self.respond(HTTPStatus.SERVICE_UNAVAILABLE, {"error": str(exc)})
                    result = replay_response(bars, amount, portfolio, strategy, history_end=body["end_utc"])
                    result["mt5_history"] = {"symbol": symbol, **stats}
                    return self.respond(200, result)
            account = re.fullmatch(r"/api/accounts/([a-f0-9]{32})(?:/(advance|allocations|risk))?", path)
            if account:
                if not app.simulation_enabled():
                    return self.respond(403, {"error": "This workspace is using MT5 accounts."})
                account_id, action = account.groups()
                if self.command == "GET" and action is None:
                    return self.respond(200, app.engine.dashboard(account_id))
                if self.command == "POST" and action:
                    body = self.json_body()
                    if action == "advance":
                        with app.advance_lock:
                            snapshot = advance_demo(app.engine, account_id, body["count"])
                        return self.respond(200, snapshot)
                    if action == "allocations":
                        app.engine.set_allocation(account_id, body["sha256"], float(body["seed_budget"]), body["enabled"],
                                                  revision=body["revision"])
                    if action == "risk":
                        revision = body.pop("revision")
                        app.engine.set_risk_policy(account_id, RiskPolicy(**body), revision=revision)
                    return self.respond(200, app.engine.dashboard(account_id))
            profile = re.fullmatch(
                r"/api/mt5/profiles/([a-f0-9]{32})(?:/(check|dashboard|allocations|market-orders|instrument-check|ftmo-account|live-feed|reuse-live-feed|trade-history))?",
                path,
            )
            if profile and self.command == "POST":
                if profile[2] == "check":
                    return self.respond(200, app.check_profile(profile[1]))
                if profile[2] == "dashboard":
                    return self.respond(200, app.dashboard_for_display(profile[1]))
                if profile[2] == "allocations":
                    return self.respond(200, app.set_mt5_allocation(profile[1], self.json_body()))
                if profile[2] == "market-orders":
                    try:
                        body = self.json_body()
                    except ValueError:
                        app.error_logs.record("Manual MT5 order", "Order blocked · Invalid order request body.",
                                               profile_id=profile[1])
                        raise
                    return self.respond(200, app.trade_mt5(profile[1], body))
                if profile[2] == "instrument-check":
                    return self.respond(200, app.check_mt5_instrument(profile[1]))
                if profile[2] == "ftmo-account":
                    return self.respond(200, app.save_ftmo_account(profile[1], self.json_body()))
                if profile[2] == "trade-history":
                    return self.respond(200, app.mt5_trade_history(profile[1], backfill=True))
                if profile[2] == "reuse-live-feed":
                    body = self.json_body()
                    return self.respond(200, app.attach_live_feed(profile[1], body.get("revision"), body.get("sha256")))
                if profile[2] == "live-feed":
                    app.configuration.get_approved_profile(profile[1])
                    app.feed_directory.mkdir(parents=True, exist_ok=True)
                    with TemporaryDirectory(dir=app.feed_directory) as directory:
                        source = Path(directory) / "upload.tsv"
                        self.save_archive(source)
                        updated = app.attach_live_feed(
                            profile[1], int(self.headers.get("X-Profile-Revision", "")),
                            self.headers.get("X-Portfolio-Revision", ""), unquote(self.headers.get("X-Feed-Reference", "")), source,
                        )
                    return self.respond(200, updated)
                body = self.json_body()
                return self.respond(200, app.update_profile(profile[1], body))
            # Consume a small POST before closing the connection so the proxy can receive the 404.
            length = self.headers.get("Content-Length", "0")
            if self.command == "POST" and re.fullmatch(r"[0-9]{1,5}", length) and 0 < int(length) <= 64 * 1024:
                self.connection.settimeout(30)
                self.read_body(64 * 1024)
            self.respond(HTTPStatus.NOT_FOUND, {"error": "Page not found."})

    return Handler


def start_monitor_process(database, config_root, *, persistent):
    try:
        with _hold_lock(config_root / "mt5-monitor.lock", monotonic()):
            pass
    except MT5Busy:
        return
    args = [sys.executable, "-m", "quant_engine", "--mt5-worker", "--database", str(Path(database).resolve()),
            "--config", str(config_root)]
    if persistent:
        args.append("--persistent-mt5-monitor")
    detached = ({"creationflags": subprocess.DETACHED_PROCESS | subprocess.CREATE_NEW_PROCESS_GROUP}
                if os.name == "nt" else {"start_new_session": True})
    with (config_root / "mt5-monitor.log").open("ab") as log:
        subprocess.Popen(args, cwd=STATIC.parent.parent, stdin=subprocess.DEVNULL,
                         stdout=log, stderr=subprocess.STDOUT, **detached)


def run_monitor(database, config_root, *, persistent):
    with _hold_lock(config_root / "mt5-monitor.lock", monotonic()):
        app = WebApplication(database, config_root)
        snapshots = MonitorSnapshots(app.storage, persistent=persistent)
        app.monitor_snapshots = snapshots
        app.monitor = ConnectedMonitor(app, persistent=persistent, snapshots=snapshots)
        snapshots.clear()
        try:
            with app.monitor:
                print("Quant Engine MT5 monitor active", flush=True)
                while app.monitor.thread.is_alive():
                    app.monitor.thread.join(1)
                raise RuntimeError("The MT5 monitor stopped unexpectedly")
        except KeyboardInterrupt:
            pass
        except Exception as exc:
            app.error_logs.record("MT5 worker", f"Background execution stopped ({type(exc).__name__}): {exc}")
            raise
        finally:
            if app.monitor.thread.ident is not None:
                app.monitor.thread.join()
            app.connected_portfolio.close()
            snapshots.clear()
            app.mt5_usage.collect("", "", None)


def main():
    parser = argparse.ArgumentParser(description="Quant Engine MT5 worker and web server")
    parser.add_argument("--port", default=8765, type=int)
    parser.add_argument("--database", default="quant-engine.sqlite3")
    parser.add_argument("--config", help="Directory containing global.json and profile JSON files")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--no-monitor", action="store_true", help="Use on-demand MT5 reads in this web server")
    mode.add_argument("--mt5-worker", action="store_true", help="Run MT5 monitoring, protection and execution only")
    mode.add_argument("--external-monitor", action="store_true", help="Read snapshots from an independently started MT5 worker")
    parser.add_argument("--persistent-mt5-monitor", action="store_true",
                        help="Reuse an isolated Python MT5 connection per monitored account")
    args = parser.parse_args()
    config_root = Path(args.config).resolve() if args.config else Path(args.database).resolve().parent / "config"
    config_root.mkdir(parents=True, exist_ok=True)
    try:
        if args.mt5_worker:
            run_monitor(args.database, config_root, persistent=args.persistent_mt5_monitor)
            return
        with _hold_lock(config_root / "web.lock", monotonic()):
            app = WebApplication(args.database, config_root)
            monitoring = nullcontext()
            if not args.no_monitor:
                if not app.simulation_enabled() or args.external_monitor:
                    app.monitor = MonitorSnapshots(app.storage, persistent=args.persistent_mt5_monitor)
                    if not args.external_monitor:
                        start_monitor_process(args.database, config_root, persistent=args.persistent_mt5_monitor)
                else:
                    app.allow_automation = False
                    app.monitor = monitoring = ConnectedMonitor(app, persistent=args.persistent_mt5_monitor)
            try:
                with ThreadingHTTPServer(("127.0.0.1", args.port), handler_for(app)) as server, monitoring:
                    print(f"Quant Engine | http://127.0.0.1:{server.server_port}", flush=True)
                    try:
                        server.serve_forever()
                    except KeyboardInterrupt:
                        pass
            finally:
                app.connected_portfolio.close()
            app.mt5_usage.collect("", "", None)
    except MT5Busy:
        parser.exit(2, "Quant Engine is already running for this configuration.\n")
