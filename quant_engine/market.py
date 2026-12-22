from datetime import datetime

import numpy as np
import pandas as pd


BAR_FIELDS = ("open", "high", "low", "close", "tickvol", "vol", "spread")


class M1RangeError(ValueError):
    pass


def utc_minute(value: datetime | str) -> pd.Timestamp:
    stamp = pd.Timestamp(value)
    if pd.isna(stamp) or stamp.tzinfo is None:
        raise ValueError("Expected a timezone-aware minute open")
    stamp = stamp.tz_convert("UTC")
    if stamp != stamp.floor("min"):
        raise ValueError("Expected a timezone-aware minute open")
    return stamp


def completed_m1_range(start_open, end_open) -> tuple[pd.Timestamp, pd.Timestamp]:
    try:
        start, end = utc_minute(start_open), utc_minute(end_open)
    except (ValueError, TypeError, OverflowError) as exc:
        raise M1RangeError("Enter start and end times with a time zone, rounded to the minute.") from exc
    if end > pd.Timestamp.now(tz="UTC").floor("min"):
        raise M1RangeError("The end time is in the future. Choose the current time or earlier.")
    if start >= end:
        raise M1RangeError("The start time must be before the end time.")
    if end - start > pd.Timedelta(days=365):
        raise M1RangeError("The maximum replay range is 365 days.")
    return start, end


def validate_m1(bars: pd.DataFrame) -> pd.DataFrame:
    index = bars.index
    if (
        bars.empty or not isinstance(index, pd.DatetimeIndex) or index.tz is None
        or index.hasnans or index.has_duplicates or not index.is_monotonic_increasing
        or bars.columns.has_duplicates or not set(BAR_FIELDS).issubset(bars.columns)
    ):
        raise ValueError("Expected sorted, unique, timezone-aware M1 bars")
    index = index.tz_convert("UTC").as_unit("ns")
    if not index.equals(index.floor("min")):
        raise ValueError("Expected minute-aligned bar opens")
    ordered = bars if tuple(bars.columns) == BAR_FIELDS else bars.loc[:, list(BAR_FIELDS)]
    bars = ordered.astype("float64")
    bars.index = index
    columns = [bars[name].to_numpy() for name in BAR_FIELDS]
    opens, highs, lows, closes = columns[:4]
    if (
        any(not np.isfinite(column).all() for column in columns)
        or any((price <= 0).any() for price in columns[:4])
        or any((value < 0).any() for value in columns[4:])
        or (highs < lows).any()
        or any((price < lows).any() or (price > highs).any() for price in (opens, closes))
    ):
        raise ValueError("Invalid M1 prices, volumes or spreads")
    return bars


def mt5_rates_frame(rates) -> pd.DataFrame:
    if rates is None or not len(rates):
        raise ValueError("MT5 returned no M1 bars")
    frame = pd.DataFrame(rates).rename(columns={"tick_volume": "tickvol", "real_volume": "vol"})
    frame.index = pd.DatetimeIndex(pd.to_datetime(frame.pop("time"), unit="s", utc=True)).rename(None)
    return validate_m1(frame.sort_index())
