"""Persistent errors shown in the workspace dashboard."""

import json
import logging
import sqlite3


LOG = logging.getLogger(__name__)
PAGE_SIZE = 100

SCHEMA = """
CREATE TABLE IF NOT EXISTS application_errors (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    occurred_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now')),
    source TEXT NOT NULL,
    profile_id TEXT,
    symbol TEXT,
    message TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS order_log_blockers (
    source TEXT NOT NULL,
    profile_id TEXT NOT NULL,
    symbol TEXT NOT NULL,
    reasons TEXT NOT NULL,
    PRIMARY KEY (source, profile_id, symbol)
);
"""

_ORDER_ERRORS = """
SELECT {timestamp},
       CASE json_extract(evidence, '$.source')
           WHEN 'portfolio_market' THEN 'Portfolio MT5 order'
           WHEN 'risk_protection' THEN 'Protective MT5 order'
           WHEN 'live_market' THEN 'Manual MT5 order'
           WHEN 'manual_sample' THEN 'Manual portfolio sample'
           ELSE 'MT5 order'
       END,
       account_id,
       symbol,
       upper(action) || ' ' || volume || ' lot' ||
       CASE WHEN ticket <> '' THEN ' · ticket ' || ticket ELSE '' END || ' · ' ||
       state || coalesce(' · ' || json_extract(evidence, '$.result.stage'), '') || ' · ' ||
       coalesce(nullif(json_extract(evidence, '$.result.message'), ''),
           CASE state
               WHEN 'REJECTED' THEN 'MT5 rejected the order.'
               WHEN 'PARTIAL' THEN 'MT5 partially filled the order.'
               ELSE 'The order outcome is unknown. Check MT5 before sending another order.'
           END) ||
       coalesce(' (MT5 code ' || json_extract(evidence, '$.result.retcode') || ')', '') ||
       CASE WHEN json_extract(evidence, '$.result.order') NOT IN ('', '0')
           THEN ' · broker order ' || json_extract(evidence, '$.result.order') ELSE '' END ||
       CASE WHEN state = 'PARTIAL' AND json_extract(evidence, '$.result.volume') IS NOT NULL
           THEN ' · filled ' || json_extract(evidence, '$.result.volume') || ' lot' ELSE '' END ||
       ' · request ' || intent_id
FROM broker_intents
WHERE state IN ('REJECTED', 'PARTIAL', 'UNKNOWN')
"""
_INSERT_ORDER_ERROR = "INSERT INTO application_errors (occurred_at, source, profile_id, symbol, message) "
_MANUAL_SAMPLE_ERRORS = """
INSERT INTO application_errors (source, profile_id, symbol, message)
SELECT 'Manual portfolio sample', json_extract(account.value, '$.id'), 'US100.cash',
       CASE json_extract(account.value, '$.status')
           WHEN 'BELOW_MINIMUM' THEN 'Below minimum lot'
           WHEN 'AWAITING_RECONCILIATION' THEN 'Awaiting reconciliation'
           ELSE json_extract(account.value, '$.status')
       END || ' · ' || json_extract(account.value, '$.message'){message_suffix}
FROM {submissions}json_each({result}, '$.accounts') AS account
WHERE json_extract(account.value, '$.status') IN ('BELOW_MINIMUM', 'BLOCKED', 'ERROR', 'AWAITING_RECONCILIATION')
AND json_extract(account.value, '$.message') IS NOT NULL
"""


def install_error_capture(db, *, recover=False):
    live_errors = _ORDER_ERRORS.format(timestamp="strftime('%Y-%m-%dT%H:%M:%fZ', 'now')")
    db.execute("DROP TRIGGER IF EXISTS capture_mt5_order_error")
    db.execute(f"""
        CREATE TRIGGER capture_mt5_order_error
        AFTER UPDATE OF state ON broker_intents
        WHEN OLD.state = 'PREPARED' AND NEW.state IN ('REJECTED', 'PARTIAL', 'UNKNOWN')
        BEGIN
            {_INSERT_ORDER_ERROR}{live_errors} AND intent_id = NEW.intent_id;
        END
    """)
    if recover:
        historical_errors = _ORDER_ERRORS.format(timestamp="prepared_at")
        db.execute(f"{_INSERT_ORDER_ERROR}{historical_errors} ORDER BY prepared_at, intent_id")
    db.execute("DROP TRIGGER IF EXISTS capture_initial_mt5_monitor_error")
    db.execute("DROP TRIGGER IF EXISTS capture_mt5_monitor_error")
    # An older worker may still publish status rows after the web process upgrades the database.
    for name, event, transition in (
        ("capture_initial_mt5_monitor_error", "INSERT", ""),
        ("capture_mt5_monitor_error", "UPDATE OF status",
         "AND (OLD.status <> NEW.status OR OLD.profile_revision <> NEW.profile_revision)"),
    ):
        db.execute(f"""
            CREATE TRIGGER {name} AFTER {event} ON mt5_monitor_snapshots
            WHEN NEW.status IN ('error', 'busy') {transition}
              AND NOT EXISTS (
                 SELECT 1 FROM order_log_blockers WHERE source='MT5 monitor' AND profile_id=NEW.profile_id
                 AND symbol='' AND json_type(reasons, '$.' || NEW.status) IS NOT NULL
              )
            BEGIN
                INSERT INTO application_errors (occurred_at, source, profile_id, message)
                VALUES (NEW.checked_at, 'MT5 monitor', NEW.profile_id, CASE NEW.status
                    WHEN 'busy' THEN 'MT5 was busy. The account could not be refreshed.'
                    ELSE 'Could not refresh the MT5 account.' END);
            END
        """)
    db.execute("""
        CREATE TRIGGER IF NOT EXISTS clear_mt5_monitor_error AFTER UPDATE OF status ON mt5_monitor_snapshots
        WHEN NEW.status = 'ok'
        BEGIN
            DELETE FROM order_log_blockers WHERE source='MT5 monitor' AND profile_id=NEW.profile_id AND symbol='';
        END
    """)


def install_manual_sample_error_capture(db, *, recover=False):
    live_errors = _MANUAL_SAMPLE_ERRORS.format(submissions="", result="NEW.result", message_suffix="")
    db.execute("DROP TRIGGER IF EXISTS capture_manual_sample_error")
    # Account indices are fixed when a submission starts. Each save includes earlier outcomes.
    db.execute(f"""
        CREATE TRIGGER capture_manual_sample_error
        AFTER UPDATE OF result ON manual_sample_submissions
        BEGIN
            {live_errors}
            AND (
                json_extract(OLD.result, '$.accounts[' || account.key || '].status')
                    IS NOT json_extract(account.value, '$.status')
                OR json_extract(OLD.result, '$.accounts[' || account.key || '].message')
                    IS NOT json_extract(account.value, '$.message')
            );
        END
    """)
    if recover:
        historical_errors = _MANUAL_SAMPLE_ERRORS.format(
            submissions="manual_sample_submissions AS submission, ", result="submission.result",
            message_suffix=" || ' (Recovered from a previous submission.)'",
        )
        db.execute(f"{historical_errors} ORDER BY submission.rowid, account.key")


class ErrorLogs:
    def __init__(self, storage):
        self.storage = storage

    @staticmethod
    def insert(db, source, message, *, profile_id=None, symbol=None):
        db.execute("INSERT INTO application_errors (source, profile_id, symbol, message) VALUES (?, ?, ?, ?)",
                   (source, profile_id, symbol, message))

    def record(self, source, message, *, profile_id=None, symbol=None):
        try:
            with self.storage.connect(write=True) as db:
                self.insert(db, source, message, profile_id=profile_id, symbol=symbol)
        except sqlite3.Error:
            LOG.exception("Could not record a dashboard error")

    @staticmethod
    def _current_blockers(db, key):
        row = db.execute(
            "SELECT reasons FROM order_log_blockers WHERE source=? AND profile_id=? AND symbol=?", key,
        ).fetchone()
        return json.loads(row[0]) if row else {}

    @staticmethod
    def update_blockers(db, source, profile_id, symbol, reasons):
        key = (source, profile_id, symbol or "")
        previous = ErrorLogs._current_blockers(db, key)
        if reasons == previous:
            return
        for code, message in reasons.items():
            if previous.get(code) != message:
                ErrorLogs.insert(db, source, message, profile_id=profile_id, symbol=symbol)
        if reasons:
            db.execute(
                """INSERT INTO order_log_blockers VALUES (?,?,?,?) ON CONFLICT(source,profile_id,symbol)
                   DO UPDATE SET reasons=excluded.reasons""", (*key, json.dumps(reasons)),
            )
        else:
            db.execute("DELETE FROM order_log_blockers WHERE source=? AND profile_id=? AND symbol=?", key)

    def blockers(self, source, profile_id, symbol, reasons):
        try:
            with self.storage.connect() as db:
                if self._current_blockers(db, (source, profile_id, symbol or "")) == reasons:
                    return
            with self.storage.connect(write=True) as db:
                self.update_blockers(db, source, profile_id, symbol, reasons)
        except sqlite3.Error:
            LOG.exception("Could not record an order blocker")

    def page(self, before=None):
        with self.storage.connect() as db:
            rows = db.execute(
                "SELECT * FROM application_errors WHERE id < coalesce(?, 9223372036854775807) "
                "ORDER BY id DESC LIMIT ?", (before, PAGE_SIZE + 1),
            ).fetchall()
        return {"entries": [dict(row) for row in rows[:PAGE_SIZE]],
                "next_before": rows[PAGE_SIZE - 1]["id"] if len(rows) > PAGE_SIZE else None}

    def clear(self):
        with self.storage.connect(write=True) as db:
            deleted = db.execute("DELETE FROM application_errors").rowcount
        return {"deleted": deleted}
