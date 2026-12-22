"""Identify pre-weekend exits from historical M1 trading sessions."""

from collections import Counter

import numpy as np
import pandas as pd


MARKET_TIMEZONE = "America/New_York"
MINUTE = pd.Timedelta(minutes=1)
EXIT_BUFFER = pd.Timedelta(minutes=30)
DAY = pd.Timedelta(days=1)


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
