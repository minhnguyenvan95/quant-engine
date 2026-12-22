from functools import lru_cache

import numpy as np
import pandas as pd


DEMO_START_OFFSET = 1440 + 14 * 60


@lru_cache(maxsize=1)
def demo_bars() -> pd.DataFrame:
    index = pd.date_range("2026-12-13T00:00:00Z", periods=3 * 1440, freq="min")
    minute = np.arange(len(index))
    price = 20_000 + 160 * np.sin(minute / 84) + 55 * np.sin(minute / 14) + minute * 0.035
    close = price + 2 * np.sin(minute / 3)
    return pd.DataFrame({
        "open": price, "high": np.maximum(price, close) + 2, "low": np.minimum(price, close) - 2,
        "close": close, "tickvol": np.full(len(index), 12), "vol": np.zeros(len(index)),
        "spread": np.full(len(index), 14),
    }, index=index)


def advance_demo(engine, account_id, count):
    if type(count) is not int or not 1 <= count <= 60:
        raise ValueError("Simulation step count must be between 1 and 60")
    bars = demo_bars()
    last = engine.dashboard(account_id)["runtime"]["open_utc"]
    start = bars.index.searchsorted(pd.Timestamp(last), side="right") if last else DEMO_START_OFFSET
    if start >= len(bars):
        raise ValueError("Simulation dataset is exhausted")
    result = None
    for offset in range(start, min(start + count, len(bars))):
        result = engine.process_open(account_id, bars.iloc[:offset], bars.index[offset], float(bars.open.iloc[offset]))
    return result
