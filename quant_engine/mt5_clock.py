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
