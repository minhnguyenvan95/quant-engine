"""Persistent portfolio signal and equity samples for the web UI."""

from datetime import datetime, timezone
import json


def sample_binding(profile):
    return json.dumps([profile.get(key) for key in ("login", "server", "currency")])


def record_signals(db, account_id, binding, stamp, targets, price):
    db.executemany(
        """INSERT INTO portfolio_samples (account_id, allocation_id, binding, open_utc, net_target, price)
           VALUES (?, ?, ?, ?, ?, ?) ON CONFLICT DO UPDATE SET net_target=excluded.net_target, price=excluded.price
           WHERE portfolio_samples.net_target IS NULL""",
        [(account_id, key, binding, stamp, float(target), float(price)) for key, target in targets.items()],
    )


def record_equity(db, account_id, binding, observed_at, values):
    stamp = datetime.fromisoformat(observed_at).astimezone(timezone.utc)
    minute = stamp.replace(second=0, microsecond=0).isoformat()
    db.executemany(
        """INSERT INTO portfolio_samples (account_id, allocation_id, binding, open_utc, profit_at, net_profit, equity)
           VALUES (?, ?, ?, ?, ?, ?, ?) ON CONFLICT DO UPDATE SET
           profit_at=excluded.profit_at, net_profit=excluded.net_profit, equity=excluded.equity
           WHERE portfolio_samples.profit_at IS NULL OR excluded.profit_at >= portfolio_samples.profit_at""",
        [(account_id, key, binding, minute, stamp.isoformat(timespec="microseconds"), float(profit), float(equity))
         for key, (profit, equity) in values.items()],
    )


def _samples(db, key, columns, predicate, *, history):
    query = f"SELECT open_utc, {columns} FROM portfolio_samples WHERE account_id=? AND allocation_id=? AND binding=? AND {predicate}"
    if not history:
        return [dict(row) for row in db.execute(query + " ORDER BY open_utc DESC LIMIT 1", key)]
    # Bound the chart payload while retaining the beginning and end of each series.
    rows = db.execute(f"""SELECT * FROM (
        SELECT samples.*, row_number() OVER (ORDER BY open_utc) AS ordinal, count(*) OVER () AS total
        FROM ({query}) AS samples
    ) WHERE ordinal=total OR (ordinal-1) % max(1, (total+997)/998)=0 ORDER BY open_utc""", key)
    return [{key: value for key, value in dict(row).items() if key not in {"ordinal", "total"}} for row in rows]


def performance(db, account_id, allocation_id, binding, *, history=False):
    key = account_id, allocation_id, binding
    signals = _samples(db, key, "net_target, price", "net_target IS NOT NULL", history=history)
    equity = _samples(db, key, "net_profit, equity, profit_at", "equity IS NOT NULL", history=history)
    result = {"net_target": None, "signal_at": None, "net_profit": None, "profit_at": None, "equity": None}
    if signals:
        result.update(net_target=signals[-1]["net_target"], signal_at=signals[-1]["open_utc"])
    if equity:
        result.update({key: equity[-1][key] for key in ("net_profit", "profit_at", "equity")})
    if history:
        result.update(signals=signals, equity_history=equity)
    return result
