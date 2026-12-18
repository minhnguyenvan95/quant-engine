"""Operator-managed pauses for automated portfolio orders."""

from datetime import datetime, timedelta, timezone


def blackout_status(db, now):
    mode = db.execute("SELECT enabled FROM trading_blackout_mode WHERE singleton=1").fetchone()
    active_until, next_start = None, None
    for row in db.execute("SELECT event_utc,before_minutes,after_minutes FROM trading_blackouts"):
        event = datetime.fromisoformat(row["event_utc"])
        start = event - timedelta(minutes=row["before_minutes"])
        end = event + timedelta(minutes=row["after_minutes"])
        if start <= now < end:
            active_until = max(active_until or end, end)
        elif now < start:
            next_start = min(next_start or start, start)
    return {"enabled": bool(mode and mode[0]), "active_until": active_until, "next_start": next_start}


def _entry(body):
    try:
        event = datetime.fromisoformat(body.get("event_utc", ""))
    except (TypeError, ValueError, OverflowError) as exc:
        raise ValueError("Enter a valid event date and time.") from exc
    if event.utcoffset() is None or not 2000 <= event.year <= 2100:
        raise ValueError("Enter a valid event time with its timezone.")
    before, after = (body.get(key) for key in ("before_minutes", "after_minutes"))
    if any(type(value) is not int or not 0 <= value <= 10080 for value in (before, after)) or before + after == 0:
        raise ValueError("Enter whole minutes from 0 to 10080 with a positive total duration.")
    label = body.get("label", "")
    if not isinstance(label, str) or len(label.strip()) > 120:
        raise ValueError("Event names can contain up to 120 characters.")
    return event.astimezone(timezone.utc).isoformat(), before, after, label.strip()


class TradingBlackouts:
    def __init__(self, storage):
        self.storage = storage

    def status(self, now):
        with self.storage.connect() as db:
            return blackout_status(db, now)

    def dashboard(self, *, now=None):
        now = now or datetime.now(timezone.utc)
        with self.storage.connect() as db:
            state = blackout_status(db, now)
            events = [dict(row) for row in db.execute("SELECT * FROM trading_blackouts ORDER BY event_utc DESC,id DESC")]
        return {**{key: value.isoformat() if isinstance(value, datetime) else value for key, value in state.items()},
                "observed_at": now.isoformat(), "events": events}

    def update(self, body):
        action = body.get("action")
        with self.storage.connect(write=True) as db:
            if action == "mode" and type(body.get("enabled")) is bool:
                db.execute("INSERT INTO trading_blackout_mode VALUES (1,?) ON CONFLICT(singleton) DO UPDATE SET enabled=excluded.enabled",
                           (int(body["enabled"]),))
            elif action == "add":
                db.execute("INSERT INTO trading_blackouts(event_utc,before_minutes,after_minutes,label) VALUES (?,?,?,?)", _entry(body))
            elif action == "edit" and type(body.get("id")) is int:
                updated = db.execute("UPDATE trading_blackouts SET event_utc=?,before_minutes=?,after_minutes=?,label=? WHERE id=?",
                                     (*_entry(body), body["id"]))
                if updated.rowcount != 1:
                    raise KeyError("Unknown blackout event")
            elif action == "delete" and type(body.get("id")) is int:
                if db.execute("DELETE FROM trading_blackouts WHERE id=?", (body["id"],)).rowcount != 1:
                    raise KeyError("Unknown blackout event")
            else:
                raise ValueError("Invalid blackout change.")
        return self.dashboard()
