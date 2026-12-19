"""Historical simulation using a frozen portfolio revision."""

from dataclasses import dataclass
import math

import pandas as pd

import trading_portfolio as alpha

from .market import validate_m1


@dataclass(frozen=True)
class SimulationResult:
    equity_curve: pd.DataFrame
    summary: dict


def simulate_history(bars: pd.DataFrame, initial_equity: float, *, close_at_end: bool = True,
                     strategy=None) -> SimulationResult:
    if not math.isfinite(initial_equity) or initial_equity <= 0:
        raise ValueError("Initial equity must be positive and finite")
    replay = alpha.replay if strategy is None else strategy.replay
    curve = replay(validate_m1(bars), initial_equity=initial_equity, close_at_end=close_at_end)
    peak = curve.marked_equity.cummax().clip(lower=initial_equity)
    curve = curve.assign(drawdown=curve.equity / peak - 1)
    final_equity = float(curve.equity.iloc[-1])
    return SimulationResult(curve, {
        "start_utc": curve.index[0].isoformat(),
        "end_utc": curve.index[-1].isoformat(),
        "bars": len(curve),
        "initial_equity": initial_equity,
        "final_equity": final_equity,
        "return_pct": 100 * (final_equity / initial_equity - 1),
        "max_drawdown_pct": 100 * float(curve.drawdown.min()),
        "trading_cost": float(curve.trading_cost.sum()),
        "financing": float(curve.financing.sum()),
        "turnover": float(curve.turnover.sum()),
    })
