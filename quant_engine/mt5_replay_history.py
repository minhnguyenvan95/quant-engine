"""Store completed MT5 M1 replay history in independently committed monthly slices."""

from contextlib import closing
from hashlib import sha256
from io import BytesIO
import json
import sqlite3
from threading import Lock

import numpy as np
import pandas as pd

from .market import BAR_FIELDS, completed_m1_range, validate_m1
from .mt5_adapter import MT5HistoryMissing, MT5HistoryUnavailable


_SCHEMA = """
CREATE TABLE IF NOT EXISTS m1_slices (
    feed TEXT NOT NULL,
    start_ns INTEGER NOT NULL,
    end_ns INTEGER NOT NULL,
    bars BLOB NOT NULL,
    PRIMARY KEY (feed, start_ns, end_ns)
)
"""
_MINUTE = pd.Timedelta(minutes=1)
# An empty short range can be a weekend or holiday. Longer gaps need broker history.
_SESSION_GAP = pd.Timedelta(days=4)


def _months(start, end):
    while start < end:
        boundary = start.normalize() + pd.offsets.MonthBegin()
        stop = min(boundary, end)
        yield start, stop, None
        start = stop


def _windows(start, end, saved):
    cursor = start
    for start_ns, end_ns, payload in saved:
        left = max(cursor, pd.Timestamp(start_ns, unit="ns", tz="UTC"))
        right = min(end, pd.Timestamp(end_ns, unit="ns", tz="UTC"))
        if left < right:
            yield from _months(cursor, left)
            yield left, right, payload
            cursor = right
    yield from _months(cursor, end)


def _pack(bars):
    stream = BytesIO()
    np.savez_compressed(stream, opens=bars.index.asi8, values=bars.to_numpy())
    return stream.getvalue()


def _unpack(payload, start, end):
    with np.load(BytesIO(payload), allow_pickle=False) as saved:
        index = pd.to_datetime(saved["opens"], unit="ns", utc=True).as_unit("ns")
        first, last = index.searchsorted([start, end])
        return pd.DataFrame(saved["values"][first:last], index=index[first:last], columns=BAR_FIELDS)


def _range_label(start, end):
    return f"{start:%Y-%m-%d %H:%M} to {end:%Y-%m-%d %H:%M} UTC"


class MT5ReplayHistory:
    def __init__(self, path):
        self.path = path
        self._lock = Lock()

    def load(self, reader, profile_id, symbol, start_open, end_open):
        start, end = completed_m1_range(start_open, end_open)
        profile = reader.profile
        identity = (profile_id, profile.terminal_path.casefold(), (profile.data_path or "").casefold(),
                    profile.login, profile.server.casefold(), profile.market_clock, symbol)
        feed = sha256(json.dumps(identity).encode()).hexdigest()
        frames = []
        stats = {"cached_bars": 0, "downloaded_bars": 0, "empty_ranges": 0}
        with self._lock, closing(sqlite3.connect(self.path)) as database:
            database.execute(_SCHEMA)
            saved = database.execute(
                """SELECT start_ns, end_ns, bars FROM m1_slices
                   WHERE feed = ? AND end_ns > ? AND start_ns < ?
                   ORDER BY start_ns, end_ns DESC""",
                (feed, start.value, end.value),
            )
            # Start with recent slices so they remain available if older chart history is missing.
            for left, right, payload in reversed(list(_windows(start, end, saved))):
                if payload is not None:
                    bars = _unpack(payload, left, right)
                    stats["cached_bars"] += len(bars)
                else:
                    try:
                        bars = self._download(database, reader, feed, symbol, left, right)
                    except MT5HistoryMissing as exc:
                        if exc.first_available_utc:
                            first = pd.Timestamp(exc.first_available_utc)
                            raise MT5HistoryMissing(
                                f"For {symbol}, the first candle returned by this terminal is "
                                f"{first:%Y-%m-%d %H:%M} UTC. Start there or select a profile with older M1 history.",
                                first_available_utc=exc.first_available_utc,
                            ) from exc
                        if right - left > _SESSION_GAP:
                            raise MT5HistoryMissing(
                                f"Missing {symbol} history for {_range_label(left, right)}. "
                                "Check the MT5 M1 chart history and Max. bars in chart."
                            ) from None
                        stats["empty_ranges"] += 1
                        continue
                    stats["downloaded_bars"] += len(bars)
                frames.append(bars)
        if not frames or all(frame.empty for frame in frames):
            raise MT5HistoryMissing()
        return pd.concat(frames[::-1]), stats

    @staticmethod
    def _download(database, reader, feed, symbol, start, end):
        label = _range_label(start, end)
        hint = "Check the MT5 M1 chart history and Max. bars in chart."
        try:
            bars = reader.history_m1(symbol, start.isoformat(), end.isoformat())
            bars = validate_m1(bars)
            first, last = bars.index[0], bars.index[-1] + _MINUTE
            if first < start or last > end:
                raise ValueError("The terminal returned bars outside the requested range.")
        except MT5HistoryUnavailable as exc:
            raise MT5HistoryUnavailable(f"{symbol}, {label}. {exc.detail} {hint}") from exc
        except ValueError as exc:
            raise MT5HistoryUnavailable(f"{symbol}, {label}. {exc} {hint}") from exc

        covered_start = first if first - start > _SESSION_GAP else start
        covered_end = last if end - last > _SESSION_GAP else end
        with database:
            database.execute(
                "INSERT OR REPLACE INTO m1_slices VALUES (?, ?, ?, ?)",
                (feed, covered_start.value, covered_end.value, _pack(bars)),
            )
        if covered_start != start or covered_end != end:
            raise MT5HistoryUnavailable(
                f"{symbol}, {label}. The terminal provided partial history for {_range_label(first, last)}. {hint}"
            )
        return bars
