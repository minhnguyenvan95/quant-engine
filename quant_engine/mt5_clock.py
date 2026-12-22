"""Normalize broker wall-clock labels where the connected feed proves that encoding."""

from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo


FTMO_MARKET_CLOCK = "ftmo_us_dst"
_NEW_YORK = ZoneInfo("America/New_York")


def _offset(stamp):
    return timedelta(hours=3 if stamp.astimezone(_NEW_YORK).dst() else 2)


def broker_label(stamp, clock):
    return stamp + _offset(stamp) if clock == FTMO_MARKET_CLOCK else stamp


def utc_from_label(stamp, clock):
    if clock != FTMO_MARKET_CLOCK:
        return stamp
    possible = [stamp - timedelta(hours=hours) for hours in (2, 3)]
    matches = [instant for instant in possible if broker_label(instant, clock) == stamp]
    if len(matches) != 1:
        raise ValueError("The FTMO platform clock label falls within an ambiguous DST transition.")
    return matches[0]


def quote_epoch(seconds, clock):
    stamp = datetime.fromtimestamp(seconds, timezone.utc)
    return utc_from_label(stamp, clock).timestamp()


def display_times(profile, snapshot):
    """Add verified UTC instants for the dashboard while preserving the raw MT5 times."""
    if snapshot is None:
        return None
    basis = snapshot.get("deal_time_basis")
    if basis not in ("utc", FTMO_MARKET_CLOCK):
        mapping = profile.get("mappings", {}).get("US100", {})
        if mapping.get("feed_verified") is not True or "market_clock" not in mapping:
            return snapshot
        basis = mapping["market_clock"] or "utc"
        if basis not in ("utc", FTMO_MARKET_CLOCK):
            return snapshot

    display = snapshot.copy()
    for collection, field in (("deals", "time"), ("orders", "time_setup")):
        if not snapshot.get(collection):
            continue
        rows = []
        for row in snapshot[collection]:
            millis = row.get(f"{field}_msc")
            if type(millis) is not int or millis <= 0:
                seconds = row.get(field)
                millis = seconds * 1000 if type(seconds) is int else 0
            if millis <= 0:
                rows.append(row)
                continue
            try:
                label = datetime.fromtimestamp(millis // 1000, timezone.utc) + timedelta(milliseconds=millis % 1000)
                stamp = utc_from_label(label, basis)
            except (OSError, OverflowError, ValueError):
                rows.append(row)
            else:
                rows.append({**row, f"{field}_utc": stamp.isoformat()})
        display[collection] = rows
    return display
