"""Measure Python-to-MT5 calls without changing order decisions or retries."""

from collections import Counter
from contextlib import closing
from datetime import datetime, time, timedelta, timezone
import json
import logging
import sqlite3
import sys
from threading import Lock
from time import perf_counter_ns, time as epoch_time
from zoneinfo import ZoneInfo


LOG = logging.getLogger(__name__)
TRACE_PREFIX = b"QE_MT5_USAGE "
TRADE_METHOD = "order_send"
FTMO_REQUEST_REFERENCE = 2000
_ACCEPTED_TRADE_CODES = frozenset({10008, 10009, 10010})
_REJECTED_TRADE_CODES = frozenset({
    10004, 10006, 10013, 10014, 10015, 10016, 10017, 10018, 10019, 10020, 10021, 10022,
    10024, 10025, 10026, 10027, 10029, 10030, *range(10032, 10045), 10045, 10046,
})
GROUPS = {
    "initialize": "connection", "shutdown": "connection", "login": "connection",
    "terminal_info": "read", "account_info": "read", "positions_get": "read", "orders_get": "read",
    "history_deals_get": "read", "history_deals_total": "read", "history_orders_get": "read",
    "symbol_info": "read", "symbol_info_tick": "read", "copy_rates_from": "read",
    "copy_rates_from_pos": "read", "copy_rates_range": "read", "copy_ticks_from": "read", "copy_ticks_range": "read",
    "symbol_select": "market_watch", "order_check": "validation", "order_calc_margin": "validation",
    "order_calc_profit": "validation", TRADE_METHOD: "trade",
}


def account_key(server, login):
    return json.dumps([server.casefold(), login], separators=(",", ":"))


class MeasuredMT5:
    def __init__(self, api, trace=None):
        self.api = api
        self.trace = trace

    @staticmethod
    def _trace(*values):
        try:
            sys.stderr.buffer.write(TRACE_PREFIX + json.dumps(values).encode("ascii") + b"\n")
            sys.stderr.buffer.flush()
        except (OSError, AttributeError, ValueError):
            pass  # Measurement must never block a terminal operation.

    def __getattr__(self, name):
        value = getattr(self.api, name)
        if name not in GROUPS:
            return value

        def invoke(*args, **kwargs):
            second = int(epoch_time())
            trace = self.trace or self._trace
            trace("call", second, name)
            request = args[0] if name == TRADE_METHOD and args and isinstance(args[0], dict) else {}
            if name == TRADE_METHOD:
                action = request.get("action")
                for constant, metric in (("TRADE_ACTION_MODIFY", "order_modification"),
                                         ("TRADE_ACTION_SLTP", "order_modification"),
                                         ("TRADE_ACTION_REMOVE", "order_cancellation")):
                    if action is not None and action == getattr(self.api, constant, None):
                        trace("event", second, metric)
                        break
            started = perf_counter_ns()
            try:
                # The native MT5 trade methods distinguish an empty keyword dict from no keywords.
                result = value(*args, **kwargs) if kwargs else value(*args)
            except Exception:
                if name == TRADE_METHOD:
                    trace("event", second, "trade_failed")
                raise
            finally:
                trace("latency", second, [name, (perf_counter_ns() - started) // 1000])
            if name == TRADE_METHOD:
                code = getattr(result, "retcode", None)
                if type(code) is int:
                    trace("retcode", second, code)
                    if code in _REJECTED_TRADE_CODES:
                        trace("event", second, "trade_rejected")
                    elif code not in _ACCEPTED_TRADE_CODES:
                        trace("event", second, "trade_failed")
                else:
                    trace("event", second, "trade_failed")
            return result

        return invoke


_SCHEMA = """
CREATE TABLE IF NOT EXISTS usage_meta (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS usage_counts (
    minute INTEGER NOT NULL,
    account TEXT NOT NULL,
    operation TEXT NOT NULL,
    method TEXT NOT NULL,
    calls INTEGER NOT NULL,
    PRIMARY KEY (minute, account, operation, method)
) WITHOUT ROWID;
CREATE TABLE IF NOT EXISTS trade_retcodes (
    minute INTEGER NOT NULL,
    account TEXT NOT NULL,
    code INTEGER NOT NULL,
    calls INTEGER NOT NULL,
    PRIMARY KEY (minute, account, code)
) WITHOUT ROWID;
CREATE TABLE IF NOT EXISTS usage_metrics (
    minute INTEGER NOT NULL,
    account TEXT NOT NULL,
    operation TEXT NOT NULL,
    metric TEXT NOT NULL,
    samples INTEGER NOT NULL,
    total INTEGER NOT NULL,
    peak INTEGER NOT NULL,
    PRIMARY KEY (minute, account, operation, metric)
) WITHOUT ROWID;
"""


class MT5Usage:
    def __init__(self, path):
        self.path = path
        self.incomplete = False
        self._events = Counter()
        self._events_lock = Lock()
        with closing(sqlite3.connect(path, timeout=2)) as db, db:
            db.execute("PRAGMA journal_mode = WAL")
            db.executescript(_SCHEMA)
            db.execute("INSERT OR IGNORE INTO usage_meta VALUES ('started_at', ?)",
                       (datetime.now(timezone.utc).isoformat(),))

    def event(self, account, operation, metric):
        minute = int(epoch_time()) // 60 * 60
        with self._events_lock:
            self._events[minute, account, operation, metric] += 1

    def collect(self, account, operation, stderr):
        counts, outcomes, metrics = Counter(), Counter(), {}

        def measure(key, samples, total, peak):
            old_count, old_total, old_peak = metrics.get(key, (0, 0, 0))
            metrics[key] = old_count + samples, old_total + total, max(old_peak, peak)

        for line in (stderr or b"").splitlines():
            if not line.startswith(TRACE_PREFIX):
                continue
            try:
                kind, second, value = json.loads(line[len(TRACE_PREFIX):])
                minute = second // 60 * 60
                if kind == "call" and value in GROUPS:
                    counts[minute, account, operation, value] += 1
                elif kind == "retcode" and type(value) is int:
                    outcomes[minute, account, value] += 1
                elif kind == "latency" and value[0] in GROUPS and type(value[1]) is int and value[1] >= 0:
                    measure((minute, account, operation, "latency:" + value[0]), 1, value[1], value[1])
                elif kind == "event" and value in {"order_modification", "order_cancellation", "trade_failed", "trade_rejected"}:
                    measure((minute, account, operation, value), 1, 1, 1)
            except (ValueError, TypeError, IndexError, KeyError):
                continue
        with self._events_lock:
            events, self._events = self._events, Counter()
        for key, count in events.items():
            measure(key, count, count, 1)
        if not counts and not outcomes and not metrics:
            return
        try:
            with closing(sqlite3.connect(self.path, timeout=0.2)) as db, db:
                db.executemany(
                    "INSERT INTO usage_counts VALUES (?, ?, ?, ?, ?) ON CONFLICT DO UPDATE SET calls=calls+excluded.calls",
                    ((*key, count) for key, count in counts.items()),
                )
                db.executemany(
                    "INSERT INTO trade_retcodes VALUES (?, ?, ?, ?) ON CONFLICT DO UPDATE SET calls=calls+excluded.calls",
                    ((*key, count) for key, count in outcomes.items()),
                )
                db.executemany(
                    """INSERT INTO usage_metrics VALUES (?, ?, ?, ?, ?, ?, ?) ON CONFLICT DO UPDATE SET
                       samples=samples+excluded.samples, total=total+excluded.total, peak=max(peak,excluded.peak)""",
                    ((*key, *value) for key, value in metrics.items()),
                )
        except sqlite3.Error:
            self.incomplete = True
            with self._events_lock:
                self._events.update(events)
            LOG.warning("An MT5 usage sample was not recorded", exc_info=True)

    def summary(self, zone, *, now=None):
        self.collect("", "", None)
        now = now or datetime.now(timezone.utc)
        local = now.astimezone(ZoneInfo(zone))
        day_start = int(datetime.combine(local.date(), time.min, local.tzinfo).timestamp())
        rolling_start = int((now - timedelta(hours=24)).timestamp()) // 60 * 60
        end = int(now.timestamp()) // 60 * 60 + 60
        floor = min(day_start, rolling_start)
        with closing(sqlite3.connect(self.path, timeout=2)) as db:
            db.execute("BEGIN")
            started_at = db.execute("SELECT value FROM usage_meta WHERE key='started_at'").fetchone()[0]
            rows = db.execute(
                """SELECT account, operation, method, SUM(CASE WHEN minute>=? THEN calls ELSE 0 END),
                          SUM(CASE WHEN minute>=? THEN calls ELSE 0 END)
                   FROM usage_counts WHERE minute>=? AND minute<? GROUP BY account, operation, method""",
                (day_start, rolling_start, floor, end),
            ).fetchall()
            hourly = db.execute(
                """SELECT minute/3600*3600 AS hour, account, SUM(calls),
                          SUM(CASE WHEN method='order_send' THEN calls ELSE 0 END)
                   FROM usage_counts WHERE minute>=? AND minute<? GROUP BY hour, account ORDER BY hour""",
                (rolling_start, end),
            ).fetchall()
            retcodes = db.execute(
                "SELECT account, code, SUM(calls) FROM trade_retcodes WHERE minute>=? AND minute<? GROUP BY account, code",
                (day_start, end),
            ).fetchall()
            rolling_retcodes = db.execute(
                "SELECT account, code, SUM(calls) FROM trade_retcodes WHERE minute>=? AND minute<? GROUP BY account, code",
                (rolling_start, end),
            ).fetchall()
            metrics = db.execute(
                """SELECT account, operation, metric,
                          SUM(CASE WHEN minute>=? THEN samples ELSE 0 END),
                          SUM(CASE WHEN minute>=? THEN total ELSE 0 END),
                          MAX(CASE WHEN minute>=? THEN peak ELSE 0 END),
                          SUM(CASE WHEN minute>=? THEN samples ELSE 0 END),
                          SUM(CASE WHEN minute>=? THEN total ELSE 0 END),
                          MAX(CASE WHEN minute>=? THEN peak ELSE 0 END)
                   FROM usage_metrics WHERE minute>=? AND minute<? GROUP BY account, operation, metric""",
                (day_start, day_start, day_start, rolling_start, rolling_start, rolling_start, floor, end),
            ).fetchall()
        return {
            "as_of": now.isoformat(), "started_at": started_at, "incomplete": self.incomplete,
            "date": local.date().isoformat(), "day_timezone": zone, "trade_request_reference": FTMO_REQUEST_REFERENCE,
            "methods": [{"account": account, "operation": operation, "method": method, "group": GROUPS[method],
                         "today": today, "rolling_24h": rolling} for account, operation, method, today, rolling in rows],
            "hourly": [{"hour": hour, "account": account, "total": total, "trade": trade}
                       for hour, account, total, trade in hourly],
            "retcodes": [{"account": account, "code": code, "today": count} for account, code, count in retcodes],
            "retcodes_rolling_24h": [{"account": account, "code": code, "rolling_24h": count}
                                     for account, code, count in rolling_retcodes],
            "metrics": [{"account": account, "operation": op, "metric": metric,
                         "today": {"samples": today, "total": total, "peak": peak},
                         "rolling_24h": {"samples": rolling, "total": r_total, "peak": r_peak}}
                        for account, op, metric, today, total, peak, rolling, r_total, r_peak in metrics],
        }
