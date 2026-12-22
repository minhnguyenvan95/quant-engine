"""Identify pre-weekend exits from historical M1 trading sessions."""

from collections import Counter
from dataclasses import dataclass
from datetime import date, time, timedelta
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import numpy as np
import pandas as pd


MARKET_TIMEZONE = "America/New_York"
MINUTE = pd.Timedelta(minutes=1)
EXIT_BUFFER = pd.Timedelta(minutes=30)
DAY = pd.Timedelta(days=1)


@dataclass(frozen=True)
class WeeklyClose:
    """The broker-local close schedule declared by a frozen portfolio export."""

    zone: ZoneInfo
    regular: time
    historical: tuple[tuple[date, time], ...]
    overrides: dict[date, pd.Timestamp]

    @classmethod
    def from_config(cls, config):
        try:
            policy = config["weekly_close"]
            zone = ZoneInfo(config["source_timezone"])
            regular = time.fromisoformat(policy["time"])
            historical = tuple(sorted((date.fromisoformat(day), time.fromisoformat(value))
                                      for day, value in policy.get("historical_through", {}).items()))
            overrides = {}
            for value in policy.get("overrides", []):
                close = pd.Timestamp(value)
                if (pd.isna(close) or close.tzinfo is not None or close.day_of_week > 4
                        or close != close.floor("min")):
                    raise ValueError("Expected a broker-local weekday and minute")
                friday = close.date() + timedelta(days=4 - close.day_of_week)
                if friday in overrides:
                    raise ValueError("Multiple weekly closes for the same week")
                overrides[friday] = close
            if any(clock.tzinfo is not None or clock.second or clock.microsecond
                   for clock in (regular, *(clock for _, clock in historical))):
                raise ValueError("Expected a broker-local hour and minute")
        except (AttributeError, KeyError, TypeError, ValueError, ZoneInfoNotFoundError) as exc:
            raise ValueError("Invalid weekly_close in the portfolio export.") from exc
        return cls(zone, regular, historical, overrides)

    def _local_close(self, friday):
        if friday in self.overrides:
            return self.overrides[friday]
        clock = next((value for through, value in self.historical if friday <= through), self.regular)
        return pd.Timestamp.combine(friday, clock)

    def is_flat(self, stamp):
        local = stamp.tz_convert(self.zone)
        friday = local.date() + timedelta(days=4 - local.day_of_week)
        return local >= self._local_close(friday).tz_localize(self.zone) - EXIT_BUFFER

    def flat_mask(self, index):
        flat = np.zeros(len(index), dtype=bool)
        if not len(index):
            return flat
        first, last = index[[0, -1]].tz_convert(self.zone).tz_localize(None).normalize()
        fridays = pd.date_range(first - 7 * DAY, last + 4 * DAY, freq="W-FRI")
        closes = pd.DatetimeIndex([self._local_close(friday.date()) for friday in fridays]).tz_localize(self.zone)
        cutoffs = closes - EXIT_BUFFER
        starts = index.searchsorted(cutoffs)
        stops = index.searchsorted((fridays + 3 * DAY).tz_localize(self.zone))
        week_starts = (fridays - 4 * DAY).tz_localize(self.zone)
        for start, stop, cutoff, week_start in zip(starts, stops, cutoffs, week_starts):
            if 0 < start < len(index) and index[start - 1] >= week_start:
                if start == stop:
                    # The archive has an earlier close and no opens before the next week.
                    cutoff = min(cutoff, index[start - 1] + MINUTE - EXIT_BUFFER)
                    start = max(index.searchsorted(cutoff, side="right") - 1, index.searchsorted(week_start))
                elif index[start] != cutoff:
                    start -= 1
            flat[start:stop] = True
        return flat


def weekend_flat_mask(index: pd.DatetimeIndex, *, history_end=None) -> np.ndarray:
    """Block trading from the last available open at or before the exit cutoff."""
    flat = np.zeros(len(index), dtype=bool)
    gaps = np.flatnonzero(np.diff(index.as_unit("ns").asi8) >= DAY.value)
    before = index[gaps].tz_convert(MARKET_TIMEZONE).tz_localize(None)
    after = index[gaps + 1].tz_convert(MARKET_TIMEZONE).tz_localize(None)
    saturday = before.normalize() + pd.to_timedelta(5 - before.day_of_week, unit="D")
    weekly = (before.day_of_week >= 3) & (before.day_of_week <= 4) & (after >= saturday)

    session_start = 0
    for last in gaps[weekly]:
        close = index[last] + MINUTE
        exit_open = index.searchsorted(close - EXIT_BUFFER, side="right") - 1
        flat[max(session_start, exit_open):last + 1] = True
        session_start = last + 1

    # An export or a requested range may stop during Friday's session. Use the
    # recent Friday schedule unless the requested coverage shows a weekend gap.
    last = index[-1].tz_convert(MARKET_TIMEZONE)
    last_day = last.tz_localize(None).normalize()
    saturday = last_day + pd.Timedelta(days=5 - last.day_of_week)
    end = pd.Timestamp(history_end).tz_convert(MARKET_TIMEZONE) if history_end is not None else last
    observed_close = last + MINUTE
    close = None
    if last.day_of_week in (3, 4) and end - last >= DAY and end.tz_localize(None) >= saturday:
        close = observed_close
    elif last.day_of_week == 4:
        fridays = before[weekly & (before.day_of_week == 4)][-8:]
        if len(fridays):
            closing_times = fridays + MINUTE - fridays.normalize()
            usual_close, _ = Counter(reversed(closing_times)).most_common(1)[0]
            scheduled_close = (last_day + usual_close).tz_localize(MARKET_TIMEZONE)
            close = max(observed_close, scheduled_close)
        else:
            close = observed_close

    if close is not None and close - EXIT_BUFFER <= last:
        exit_open = index.searchsorted(close - EXIT_BUFFER, side="right") - 1
        flat[max(session_start, exit_open):] = True
    return flat
