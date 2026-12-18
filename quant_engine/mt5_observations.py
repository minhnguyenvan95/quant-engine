"""Observed MT5 equity history stored separately from simulation."""

from contextlib import closing
from datetime import datetime, timezone
import json
from pathlib import Path
import sqlite3

from .ledger import minor_units


SCHEMA = """
CREATE TABLE IF NOT EXISTS equity_observations (
    profile_id TEXT NOT NULL,
    login INTEGER NOT NULL,
    server TEXT NOT NULL,
    currency TEXT NOT NULL,
    currency_digits INTEGER NOT NULL,
    observed_at TEXT NOT NULL,
    balance_minor INTEGER NOT NULL,
    equity_minor INTEGER NOT NULL,
    PRIMARY KEY (profile_id, login, server, currency, currency_digits, observed_at)
) WITHOUT ROWID;
CREATE TABLE IF NOT EXISTS account_deal_archives (
    profile_id TEXT NOT NULL,
    login INTEGER NOT NULL,
    server TEXT NOT NULL,
    currency TEXT NOT NULL,
    history_from_utc TEXT NOT NULL,
    history_to_utc TEXT NOT NULL,
    risk_history_to_utc TEXT NOT NULL,
    deals TEXT NOT NULL,
    PRIMARY KEY (profile_id, login, server, currency)
) WITHOUT ROWID;
"""


class MT5Observations:
    def __init__(self, path: Path):
        self.path = path
        with closing(sqlite3.connect(path, timeout=10)) as connection:
            connection.execute("PRAGMA journal_mode = WAL")
            connection.executescript(SCHEMA)

    def record(self, profile: dict, account: dict) -> list[dict]:
        if (account["login"], account["server"], account["currency"]) != (
            profile["login"], profile["server"], profile["currency"],
        ):
            raise ValueError("Observation does not match the configured MT5 account")
        stamp = datetime.fromisoformat(account["observed_at"])
        if stamp.tzinfo is None:
            raise ValueError("Observation timestamp must include its timezone")
        observed_at = stamp.astimezone(timezone.utc).isoformat(timespec="microseconds")
        digits = profile["currency_digits"]
        identity = (profile["id"], account["login"], account["server"], account["currency"], digits)
        balance = minor_units(account["balance"], digits)
        equity = minor_units(account["equity"], digits)
        with closing(sqlite3.connect(self.path, timeout=10)) as connection, connection:
            connection.execute(
                """INSERT INTO equity_observations VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                   ON CONFLICT DO NOTHING""", (*identity, observed_at, balance, equity),
            )
            rows = connection.execute(
                """SELECT observed_at, balance_minor, equity_minor FROM equity_observations
                   WHERE profile_id = ? AND login = ? AND server = ? AND currency = ? AND currency_digits = ?
                   ORDER BY observed_at DESC LIMIT 500""", identity,
            ).fetchall()
        divisor = 10 ** digits
        return [
            {"open_utc": stamp, "balance": balance / divisor, "equity": equity / divisor}
            for stamp, balance, equity in reversed(rows)
        ]

    @staticmethod
    def _archive_key(profile):
        return tuple(profile[key] for key in ("id", "login", "server", "currency"))

    def deal_archive(self, profile):
        with closing(sqlite3.connect(self.path, timeout=10)) as db:
            row = db.execute(
                "SELECT history_from_utc, history_to_utc, deals FROM account_deal_archives "
                "WHERE profile_id=? AND login=? AND server=? AND currency=?", self._archive_key(profile),
            ).fetchone()
        if row is None:
            return None
        deals = json.loads(row[2])
        oldest = deals[-1].get("time") if deals else None
        return {"history_from_utc": datetime.fromtimestamp(oldest, timezone.utc).isoformat() if oldest else row[0],
                "history_to_utc": row[1], "deals": deals}

    def update_deal_archive(self, profile, snapshot, *, full=False):
        account = snapshot["account"]
        key = self._archive_key(profile)
        if snapshot.get("history_complete") is not True or tuple(account.get(field) for field in
            ("login", "server", "currency")) != key[1:]:
            return
        since, through = (snapshot[name] for name in ("history_from_utc", "history_to_utc"))
        broker_end = snapshot.get("risk_history_to_utc", through)
        deals = [{name: value for name, value in row.items() if name != "comment"} for row in snapshot["deals"]]
        if any(not row.get("ticket") for row in deals) or len(deals) != len({row["ticket"] for row in deals}):
            return
        with closing(sqlite3.connect(self.path, timeout=10)) as db, db:
            old = db.execute(
                "SELECT history_from_utc, history_to_utc, risk_history_to_utc, deals FROM account_deal_archives "
                "WHERE profile_id=? AND login=? AND server=? AND currency=?", key,
            ).fetchone()
            if old and through < old[1]:
                return
            if not full:
                if old is None or since > old[2]:
                    return  # An unobserved gap requires another complete MT5 backfill.
                if (datetime.fromisoformat(through) - datetime.fromisoformat(old[1])).total_seconds() < 60:
                    return
                raw_from = int(datetime.fromisoformat(since).timestamp())
                current_tickets = {row["ticket"] for row in deals}
                deals.extend(row for row in json.loads(old[3]) if (row["time"] or 0) < raw_from
                             and row["ticket"] not in current_tickets)
                since = old[0]
            deals.sort(key=lambda row: (row["time_msc"] or (row["time"] or 0) * 1000, int(row["ticket"])), reverse=True)
            encoded = json.dumps(deals, separators=(",", ":"), allow_nan=False)
            db.execute(
                """INSERT INTO account_deal_archives VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                   ON CONFLICT(profile_id,login,server,currency) DO UPDATE SET
                   history_from_utc=excluded.history_from_utc,history_to_utc=excluded.history_to_utc,
                   risk_history_to_utc=excluded.risk_history_to_utc,deals=excluded.deals
                   WHERE excluded.history_to_utc >= account_deal_archives.history_to_utc""",
                (*key, since, through, broker_end, encoded),
            )
