"""US100.cash | Portfolio D V7 | P_three_hybrid (research-only standalone reconstruction).

Dependencies: numpy, pandas, exchange_calendars (XNYS schedule; optional when
an explicit verified NY session-close mapping is passed). Python >= 3.10.
Source: supplied V7 rulebook, config, backtest_v7.py, v1_core.py, v7_account.py.
V2/V4/V5/V6 dependencies and original M1 data were unavailable: exact original
fill/profile parity NOT established. C and exit profiles reconstructed from rules.

Use replay()/backtest() for native SL/TP execution. portfolio_targets() is
diagnostic ONLY. No live entrypoint: session quality is checked retrospectively.
See RESEARCH_RESULTS, VERIFICATION and PORTFOLIO_DIAGRAM_SVG.
"""
from __future__ import annotations

import argparse
import json
import math
import re
import warnings
from collections import deque
from dataclasses import dataclass
from pathlib import Path
from typing import NamedTuple

import numpy as np
import pandas as pd


FIELDS = ('open', 'high', 'low', 'close', 'tickvol', 'vol', 'spread')


OHLC = FIELDS[:4]


TICK = .01


NY = 'America/New_York'


SOURCE_TZ = 'Etc/GMT-2'


ONE_MINUTE = pd.Timedelta(minutes=1)


INCEPTION = '2021-09-14'


RESEARCH_END = '2026-10-16'


FROZEN_PLAN = json.loads('{"id": "P_three_hybrid", "name": "US100 Portfolio D V7", "run_ids": ["exp_60_b1.2_hybrid", "mom_30_m0.15_fixed2R", "control_V5_hybrid50"], "weights": [0.3333333333333333, 0.3333333333333333, 0.3333333333333333], "method": "fixed_risk_sleeves", "weighting": "equal_initial_risk", "execution": "native_m1_sl_tp", "daily_risk_fraction": 0.004, "live_supported": false, "research_end": "2026-10-16"}')


MODELS = tuple(FROZEN_PLAN['run_ids'])


WEIGHTS = tuple(FROZEN_PLAN['weights'])


ACCOUNT_CONFIG = json.loads('{"initial_equity": 100000.0, "nominal_initial_balance": 100000.0, "allocated_equity": 100000.0, "daily_risk_usd": 400.0, "source_timezone": "Etc/GMT-2", "market_timezone": "America/New_York", "point_size": 0.01, "usd_per_point_per_lot": 1.0, "cost_points": 0.0, "max_lot": null, "min_lot": 0.0, "lot_step": null, "leverage": null, "margin_fraction": 0.8, "annualization_days": 252}')


ACCOUNT_LIMITS = json.loads('{"daily_loss": 0.05, "max_loss": 0.10, "guard_buffer_usd": 100.0, "drawdown_mode": "static", "risk_recycling": false}')


RESEARCH_RESULTS = json.loads('{"status": "not_recomputed"}')


RESEARCH_ENVIRONMENT = json.loads('{"data": "original M1 not supplied", "calendar": "XNYS", "missing_modules": ["backtest_v2", "backtest_v4", "backtest_v5", "backtest_v6"]}')


RULEBOOK_REPORTED_RESULTS = json.loads('{"source": "supplied rulebook, not independent verification", "research_seen": {"sessions": 651, "trades": 760, "edge_R": 0.193657, "daily_pf": 1.509, "theoretical_pnl_usd": 19623.92}, "walk_forward_seen": {"sessions": 336, "trades": 388, "edge_R": 0.242419, "daily_pf": 1.666}}')


VERIFICATION = json.loads('{"passed": false, "status": "original_fill_parity_not_verified", "synthetic_tests": "run --self-test", "ab_signal_comparison": "200 synthetic model/session cases matched supplied V7 signal() using reconstructed M5 aggregation"}')


PORTFOLIO_TREE = json.loads('{"id": "P_three_hybrid", "title": "Equal initial-risk allocation", "label": "Portfolio", "children": [{"id": "exp_60_b1.2_hybrid", "label": "exp_60_b1.2_hybrid", "weight": 0.3333333333333333, "children": []}, {"id": "mom_30_m0.15_fixed2R", "label": "mom_30_m0.15_fixed2R", "weight": 0.3333333333333333, "children": []}, {"id": "control_V5_hybrid50", "label": "control_V5_hybrid50", "weight": 0.3333333333333333, "children": []}]}')


PORTFOLIO_DIAGRAM_SVG = '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 780 200" role="img"><title>Portfolio composition</title><rect width="100%" height="100%" fill="#f6f9fd"/><path d="M390,70 V95 H130 V120 M390,95 V120 M390,95 H650 V120" fill="none" stroke="#8297ac"/><rect x="270" y="20" width="240" height="50" rx="8" fill="#eaf3ff" stroke="#8297ac"/><text x="390" y="50" text-anchor="middle" font-family="sans-serif" font-size="13">Equal initial-risk allocation</text><rect x="10" y="120" width="240" height="60" rx="8" fill="#ffffff" stroke="#8297ac"/><text x="130" y="145" text-anchor="middle" font-family="sans-serif" font-size="13">exp_60_b1.2_hybrid</text><text x="130" y="165" text-anchor="middle" font-family="sans-serif" font-size="12">1/3 daily risk</text><rect x="270" y="120" width="240" height="60" rx="8" fill="#ffffff" stroke="#8297ac"/><text x="390" y="145" text-anchor="middle" font-family="sans-serif" font-size="13">mom_30_m0.15_fixed2R</text><text x="390" y="165" text-anchor="middle" font-family="sans-serif" font-size="12">1/3 daily risk</text><rect x="530" y="120" width="240" height="60" rx="8" fill="#ffffff" stroke="#8297ac"/><text x="650" y="145" text-anchor="middle" font-family="sans-serif" font-size="13">control_V5_hybrid50</text><text x="650" y="165" text-anchor="middle" font-family="sans-serif" font-size="12">1/3 daily risk</text></svg>'


class Setup(NamedTuple):
    model: str
    entry_i: int
    direction: int
    stop: float
    signal_i: int
    rr: float
    trail_weight: float


class Result(NamedTuple):
    equity: pd.DataFrame
    trades: pd.DataFrame
    daily: pd.DataFrame


# ---------------------------------------------------------------- data

def _ceil_tick(x):
    return math.ceil(x / TICK - 1e-9) * TICK


def _floor_tick(x):
    return math.floor(x / TICK + 1e-9) * TICK


def load_mt5(path, source_timezone=SOURCE_TZ):
    """Read CSV/TSV MT5 export. Times are bar opens; naive time = fixed UTC+2."""
    df = pd.read_csv(path, sep=None, engine='python', encoding='utf-8-sig')
    df.columns = [re.sub('[^a-z0-9]', '', str(x).lower()) for x in df]
    if 'date' in df and 'time' in df:
        raw = df.date.astype(str) + ' ' + df.time.astype(str)
    else:
        col = next((x for x in ('datetime', 'timestamp', 'time', 'date') if x in df), None)
        if col is None:
            raise ValueError('CSV needs Date+Time or timestamp')
        raw = df[col]
    ts = pd.DatetimeIndex(pd.to_datetime(raw, errors='raise'))
    if ts.tz is None:
        ts = ts.tz_localize(source_timezone, ambiguous='raise', nonexistent='raise')
    df.index = ts.tz_convert('UTC')
    return _m1_utc(df)


def _m1_utc(m1):
    if not isinstance(m1, pd.DataFrame) or not isinstance(m1.index, pd.DatetimeIndex):
        raise ValueError('Supply a DataFrame indexed by M1 open timestamps')
    if m1.index.tz is None or m1.index.hasnans:
        raise ValueError('Timezone-aware timestamps required; for CSV use load_mt5')
    if not set(OHLC).issubset(m1.columns):
        raise ValueError('Need OHLC columns')
    bars = m1.loc[:, list(OHLC)].apply(pd.to_numeric, errors='coerce').copy()
    bars.index = bars.index.tz_convert('UTC')
    return bars.sort_index(kind='stable')


def invalid_bar_mask(bars):
    """Nonfinite, nonpositive, inconsistent, duplicated, off-minute or off-tick rows."""
    values = bars.to_numpy()
    o, h, l, c = values.T
    utc = bars.index.tz_convert('UTC')
    invalid = (~np.isfinite(values).all(1) | (l <= 0) |
               (h < np.maximum.reduce([o, l, c])) |
               (l > np.minimum.reduce([o, h, c])) |
               bars.index.duplicated(keep=False) |
               (utc != utc.floor('min')))
    with np.errstate(invalid='ignore'):
        invalid |= (np.abs(values / TICK - np.round(values / TICK)) > 1e-5).any(1)
    return invalid


def session_schedule(start, end, session_closes=None):
    """Mapping YYYY-MM-DD -> NY HH:MM close."""
    if session_closes is not None:
        return {str(k): str(v) for k, v in session_closes.items() if start <= str(k) <= end}
    try:
        import exchange_calendars as xc
    except ImportError as e:
        raise ImportError('Install exchange_calendars for real XNYS backtests: '
                          'python -m pip install exchange_calendars') from e
    cal = xc.get_calendar('XNYS', start=start, end=end)
    return {str(d.date()): cal.session_close(d).tz_convert(NY).strftime('%H:%M')
            for d in cal.sessions_in_range(start, end)}


def add_adr_regime(q):
    """Prior 14-session ADR and its regime against the prior 60 ADR values."""
    q['adr'] = q['range'].shift(1).rolling(14, min_periods=14).mean()
    prior = q.adr.shift(1).rolling(60, min_periods=20)
    q['regime'] = np.where(q.adr < prior.quantile(1 / 3), 'low',
                           np.where(q.adr > prior.quantile(2 / 3), 'high', 'mid'))
    q.loc[(prior.count() < 20) | q.adr.isna(), 'regime'] = 'unknown'
    return q


def session_data(m1, session_closes=None):
    """Reject an entire NY date for duplicate/bad/off-grid rows, as in v1_core.
    Extra bars within RTH invalidate it; ordinary non-RTH data is ignored.
    session_closes should be a complete verified calendar INCLUDING scheduled
    sessions missing from the input.
    """
    b = _m1_utc(m1).tz_convert(NY)
    if b.empty:
        raise ValueError('Empty M1 data')
    bad_dates = set(b.index[invalid_bar_mask(b)].strftime('%Y-%m-%d'))
    start = max(INCEPTION, b.index[0].strftime('%Y-%m-%d'))
    end = b.index[-1].strftime('%Y-%m-%d')
    days, rows = {}, []
    for date, close in sorted(session_schedule(start, end, session_closes).items()):
        if close.lower() == 'closed':
            continue
        op = pd.Timestamp(date + ' 09:30', tz=NY)
        end_at = min(pd.Timestamp(date + ' ' + close, tz=NY), pd.Timestamp(date + ' 16:00', tz=NY))
        expected = pd.date_range(op, end_at - ONE_MINUTE, freq='min')
        part = b.iloc[b.index.searchsorted(op):b.index.searchsorted(end_at)]
        valid = date not in bad_dates and len(expected) > 60 and part.index.equals(expected)
        rows.append({'date': date, 'valid': valid, 'expected_bars': len(expected), 'actual_bars': len(part),
                     'range': float(part.high.max() - part.low.min()) if valid else np.nan})
        if valid:
            days[date] = part
    q = pd.DataFrame(rows)
    if q.empty:
        raise ValueError('No XNYS sessions in input')
    return b, days, add_adr_regime(q)


# ---------------------------------------------------------------- indicators

def signal_bars(day):
    """M5 bars indexed by confirmation time (close), with session-local ATR6."""
    n = len(day) // 5
    a = day.iloc[:n * 5].to_numpy().reshape(n, 5, 4)
    o, h, l, c = a[:, 0, 0], a[:, :, 1].max(1), a[:, :, 2].min(1), a[:, -1, 3]
    prev = np.r_[o[0], c[:-1]]
    tr = np.maximum.reduce([h - l, abs(h - prev), abs(l - prev)])
    tr[0] = h[0] - l[0]
    z = pd.DataFrame(dict(open=o, high=h, low=l, close=c), index=day.index[4:n * 5:5] + ONE_MINUTE)
    z['atr'] = pd.Series(tr, index=z.index).rolling(6, min_periods=6).mean()
    return z


def rolling_range(day, adr):
    """Rolling 90-minute high/low and its width as a fraction of ADR (padded to 390)."""
    h = day.high.rolling(90, min_periods=90).max().to_numpy()
    l = day.low.rolling(90, min_periods=90).min().to_numpy()
    pad = np.full(390, np.nan)
    pad[:len(day)] = (h - l) / adr
    return h, l, pad


def prior_percentile(history):
    """Per-minute 30th percentile over prior sessions (needs >= 20 observations)."""
    if len(history) < 20:
        return np.full(390, np.nan)
    a = np.asarray(history)
    with warnings.catch_warnings():
        warnings.simplefilter('ignore', RuntimeWarning)
        p = np.nanpercentile(a, 30, axis=0)
    p[np.isfinite(a).sum(0) < 20] = np.nan
    return p


# ---------------------------------------------------------------- signals

def market_setup(day, bar, atr, direction, model, rr, trail_weight):
    """Enter at the M1 open after M5 bar `bar`; no entry from 15:30 NY."""
    i = (bar + 1) * 5
    if i >= len(day) or day.index[i].strftime('%H:%M') >= '15:30':
        return None
    stop = direction * _floor_tick(direction * day.open.iloc[i] - max(5., 1.5 * atr))
    return Setup(model, i, direction, stop, i - 1, rr, trail_weight)


def first_retest(h, l, H, L, direction, start):
    """One side: break -> 20% extension -> retest. Returns (bar, direction, peak)."""
    eps = 1e-8
    b = H if direction == 1 else -L
    fav, adv = (h, l) if direction == 1 else (-l, -h)
    ext = _ceil_tick(b + .20 * (H - L))
    br = np.flatnonzero(fav[start:] >= b + TICK - eps)
    if not len(br):
        return None
    br = start + int(br[0])
    ex = np.flatnonzero(fav[br:] >= ext - eps)
    if not len(ex):
        return None
    ex = br + int(ex[0])
    touches = np.flatnonzero(adv[ex + 1:] <= b + eps)
    if not len(touches):
        return None
    r = ex + 1 + int(touches[0])
    return r, direction, float(fav[br:r + 1].max())


def find_retest_setup(day, H, L, start):
    """Locked range -> first side to retest -> M5 reclaim -> next open.
    Reconstructed from Rulebook §4 and v1_core.detect (not the missing V5)."""
    o, h, l, c = day.to_numpy().T
    if start >= len(day) or H <= L:
        return None
    eps = 1e-8
    both = (h[start:] >= H + TICK - eps) & (l[start:] <= L - TICK + eps)
    breaks = (h[start:] >= H + TICK - eps) | (l[start:] <= L - TICK + eps)
    if not np.any(breaks) or both[np.flatnonzero(breaks)[0]]:
        return None
    retests = sorted(x for x in (first_retest(h, l, H, L, d, start) for d in (1, -1)) if x)
    if not retests or (len(retests) > 1 and retests[0][0] == retests[1][0]):
        return None
    r, d, peak = retests[0]
    b = H if d == 1 else -L
    fav, adv = (h, l) if d == 1 else (-l, -h)
    for j in range(r, min(r + 30, len(day))):
        if j > r and fav[j] >= peak + TICK - eps:
            return None
        if (j + 1) % 5 == 0 and d * c[j] >= b + TICK - eps:
            i = j + 1
            if i >= len(day) or d * o[i] >= peak + TICK - eps:
                return None
            stop = d * _floor_tick(float(adv[r:j + 1].min()) - TICK)
            if d * (o[i] - stop) <= eps:
                return None
            return Setup(MODELS[2], i, d, stop, j, 2.5, .5)
    return None


def edge_exp_60_b1_2_hybrid(runtime):
    """A: expansion bar out of a tight 60-minute box. 50% fixed 2.5R + 50% runner."""
    day, z = runtime.day, runtime.frame()
    if len(z) < 6:
        return None
    o, h, l, c, a = z[['open', 'high', 'low', 'close', 'atr']].to_numpy().T
    prior_h = z.high.shift().rolling(12).max().to_numpy()
    prior_l = z.low.shift().rolling(12).min().to_numpy()
    pa = np.r_[np.nan, a[:-1]]
    good = ((prior_h - prior_l) / runtime.adr <= .25) & (abs(c - o) >= 1.2 * pa) & (pa > 0) & (a > 0)
    good &= ((c > prior_h) | (c < prior_l)) & (z.index.strftime('%H:%M') < '15:30')
    hits = np.flatnonzero(good)
    if not len(hits):
        return None
    j = int(hits[0])
    return market_setup(day, j, a[j], 1 if c[j] > prior_h[j] else -1, MODELS[0], 2.5, .5)


def edge_mom_30_m0_15_fixed2R(runtime):
    """B: first 30-minute momentum >= 0.15 ADR. 100% fixed 2R."""
    day, z = runtime.day, runtime.frame()
    if len(z) < 6:
        return None
    a = z.atr.to_numpy()
    d = z.close.to_numpy()[5] - z.open.to_numpy()[0]
    if not (d != 0 and abs(d) >= .15 * runtime.adr and a[5] > 0):
        return None
    return market_setup(day, 5, a[5], 1 if d > 0 else -1, MODELS[1], 2., 0.)


def edge_control_V5_hybrid50(runtime):
    """C: compressed 90-minute range, breakout, retest, reclaim. mid/high regime only."""
    if runtime.regime not in ('mid', 'high'):
        return None
    day = runtime.day
    h, l, ratio = runtime.rolling
    p = prior_percentile(runtime.history)
    hits = np.flatnonzero((h > l) & (ratio[:len(day)] <= p[:len(day)]))
    if not len(hits):
        return None
    k = hits[0]
    return find_retest_setup(day, float(h[k]), float(l[k]), int(k + 1))


V7_SETUP_FUNCTIONS = {
    'exp_60_b1.2_hybrid': edge_exp_60_b1_2_hybrid,
    'mom_30_m0.15_fixed2R': edge_mom_30_m0_15_fixed2R,
    'control_V5_hybrid50': edge_control_V5_hybrid50,
}


class _SignalRuntime:
    """Inputs of one session. history holds prior sessions only."""

    def __init__(self, day, adr, regime='unknown', history=(), rolling=None):
        self.day = day
        self.adr = adr
        self.regime = regime
        self.history = history
        self.rolling = rolling
        self._frame = None

    def frame(self):
        if self._frame is None:
            self._frame = signal_bars(self.day)
        return self._frame

    def evaluate(self, edge):
        return edge(self)

    def get(self, rid):
        return self.evaluate(V7_SETUP_FUNCTIONS[rid])


def plan_setups(plan, runtime):
    setups = {rid: runtime.get(rid) for rid in plan['run_ids']}
    return {rid: s for rid, s in setups.items() if s is not None}


# ---------------------------------------------------------------- execution

def build_legs(setup, entry, sl, risk):
    """Prices are oriented (multiplied by direction)."""
    legs = []
    if setup.trail_weight < 1:
        legs.append({'name': 'fixed', 'w': 1 - setup.trail_weight, 'sl': sl,
                     'tp': entry + _ceil_tick(risk * setup.rr), 'alive': True})
    if setup.trail_weight:
        legs.append({'name': 'runner', 'w': setup.trail_weight, 'sl': sl, 'tp': math.inf, 'alive': True})
    return legs


def leg_bar(leg, op, favorable, adverse, close, is_last):
    """One leg on one bar, SL first. Returns (exit_price, reason, low, high)."""
    stop, tp = leg['sl'], leg['tp']
    if adverse <= stop + 1e-8:
        y = min(stop, op)
        return y, 'SL', min(op, y), max(op, min(favorable, tp))
    if favorable >= tp - 1e-8:
        return tp, 'TP', min(op, adverse, tp), tp
    if is_last:
        return close, 'EOD', adverse, favorable
    return None, None, adverse, favorable


def trail_runner(legs, adv, j):
    """A confirmed 1-bar pivot tightens the runner stop from the next bar."""
    if adv[j - 1] < adv[j - 2] and adv[j - 1] < adv[j]:
        for g in legs:
            if g['alive'] and g['name'] == 'runner':
                g['sl'] = max(g['sl'], _floor_tick(float(adv[j - 1]) - TICK))


def execute_setup(day, setup):
    """Per-unit (one full model lot) exact rulebook path in oriented price.
    Intrabar OHLC bounds conservative across legs; no tick-level ordering claim."""
    o, h, l, c = day.to_numpy().T
    i, d = setup.entry_i, setup.direction
    sl = d * setup.stop
    x = d * o[i]
    risk = x - sl
    if risk <= 1e-8:
        return None
    fav, adv = (h, l) if d == 1 else (-l, -h)
    n = len(day)
    active, realized, marked, lows, highs = (np.zeros(n) for _ in range(5))
    events = []
    legs = build_legs(setup, x, sl, risk)
    total = 0.
    for j in range(i, n):
        active[j] = sum(g['w'] for g in legs if g['alive'])
        lo = hi = val = 0.
        for g in legs:
            if not g['alive']:
                continue
            w = g['w']
            y, why, lower, upper = leg_bar(g, d * o[j], fav[j], adv[j], d * c[j], j == n - 1)
            if y is not None:
                g['alive'] = False
                events.append({'leg': g['name'], 'weight': w, 'exit_i': j, 'exit_price': d * y,
                               'reason': why, 'points': w * (y - x), 'stop': d * g['sl']})
            lo += w * (lower - x)
            hi += w * (max(upper, lower) - x)
            if y is None:
                val += w * (d * c[j] - x)
        lows[j] = total + lo
        highs[j] = total + hi
        total += sum(e['points'] for e in events if e['exit_i'] == j)
        realized[j] = total
        marked[j] = total + val
        lows[j] = min(lows[j], marked[j])
        highs[j] = max(highs[j], marked[j])
        if j >= i + 2:
            trail_runner(legs, adv, j)
        if not any(g['alive'] for g in legs):
            realized[j + 1:] = marked[j + 1:] = lows[j + 1:] = highs[j + 1:] = total
            break
    return {'active': active, 'realized': realized, 'marked': marked, 'low': lows, 'high': highs,
            'gross': total, 'lo': float(min(0, lows.min())), 'hi': float(max(0, highs.max())),
            'risk': risk, 'events': events, 'entry': float(o[i])}


# ---------------------------------------------------------------- account

@dataclass(frozen=True)
class Broker:
    nominal: float
    budget: float
    dollar: float
    cost: float
    max_lot: float | None
    min_lot: float
    lot_step: float | None
    leverage: float | None
    margin_fraction: float


@dataclass
class AccountState:
    balance: float
    alive: bool
    peak: float
    maxdd: float = 0.


def size_lots(broker, weight, risk, entry, before, guard):
    """Fixed sleeve risk, capped by the guard buffer and optional broker limits."""
    lots = min(broker.budget * weight / (risk * broker.dollar),
               guard * weight / ((risk + broker.cost) * broker.dollar))
    if broker.max_lot is not None:
        lots = min(lots, broker.max_lot * weight)
    if broker.leverage is not None:
        lots = min(lots, before * broker.margin_fraction * broker.leverage * weight / (entry * broker.dollar))
    if broker.lot_step is not None:
        lots = math.floor(lots / broker.lot_step + 1e-10) * broker.lot_step
    if lots <= 0 or lots + 1e-8 < broker.min_lot:
        return 0.
    return lots


def trade_rows(date, day, setup, ex, lots, scale, debit):
    return [{'date': date, 'model': setup.model, 'direction': 'LONG' if setup.direction == 1 else 'SHORT',
             'signal_confirmed': day.index[setup.signal_i] + ONE_MINUTE,
             'entry_time': day.index[setup.entry_i], 'entry': ex['entry'], 'initial_sl': setup.stop,
             'risk_points': ex['risk'], 'sleeve_lots': lots, 'leg': ev['leg'],
             'leg_lots': lots * ev['weight'], 'initial_risk_usd': ex['risk'] * scale * ev['weight'],
             'exit_bar': day.index[ev['exit_i']], 'exit_price': ev['exit_price'], 'reason': ev['reason'],
             'net_pnl_usd': ev['points'] * scale - debit * ev['weight']}
            for ev in ex['events']]


def skipped_row(row, day, state):
    balance = state.balance
    return {'date': row.date, 'valid': row.valid, 'adr': row.adr, 'regime': row.regime,
            'opening_balance': balance, 'closing_balance': balance, 'executed_trades': 0,
            'actual_initial_risk': 0., 'equity_low_bound': balance, 'equity_high_bound': balance,
            'max_equity_dd_bound': state.maxdd, 'daily_breach': False, 'max_breach': False,
            'alive': state.alive, 'status': 'invalid_session' if day is None else 'adr_warmup'}


def simulate_session(row, day, setups, state, broker):
    """Run all sleeves of one session, update state; return (frame, daily_row, trades)."""
    before = state.balance
    n = len(day)
    nominal = broker.nominal
    floor = max(nominal * .9, before - nominal * .05)
    guard = max(0., before - floor - 100.)
    real, mark, net, gross, fee, turn = (np.zeros(n) for _ in range(6))
    low = high = before
    intra = used = lots_total = 0.
    count = 0
    trades = []
    for model, w in zip(MODELS, WEIGHTS):
        if not state.alive or model not in setups:
            continue
        s = setups[model]
        ex = execute_setup(day, s)
        if ex is None:
            continue
        risk, entry = ex['risk'], ex['entry']
        lots = size_lots(broker, w, risk, entry, before, guard)
        if not lots:
            continue
        scale = lots * broker.dollar
        debit = broker.cost * scale
        i = s.entry_i
        real += ex['realized'] * scale
        mark += ex['marked'] * scale
        real[i:] -= debit
        mark[i:] -= debit
        fee[i] += debit
        notional = ex['active'] * scale * day.open.to_numpy()
        net += s.direction * notional
        gross += notional
        turn[i] += entry * scale
        low += (ex['lo'] - broker.cost) * scale
        high += max(0., ex['hi'] - broker.cost) * scale
        intra += (ex['hi'] - ex['lo'] + broker.cost) * scale
        used += risk * scale
        lots_total += lots
        count += 1
        for ev in ex['events']:
            turn[ev['exit_i']] += ev['exit_price'] * scale * ev['weight']
        trades += trade_rows(row.date, day, s, ex, lots, scale, debit)
    daily_breach = bool(count and low <= before - nominal * .05 + 1e-8)
    max_breach = bool(count and low <= nominal * .9 + 1e-8)
    breach = daily_breach or max_breach
    if state.alive:
        state.maxdd = max(state.maxdd, state.peak - low, before - low, intra, 0.)
        state.peak = max(state.peak, high)
        state.balance = low if breach else before + real[-1]
        state.alive = not breach
    eq, marked = before + real, before + mark
    if breach:
        eq[-1] = marked[-1] = state.balance
    # Gross/signed notional divided by prior marked equity: diagnostic only.
    denom = np.maximum(np.r_[before, marked[:-1]], 1e-8)
    frame = pd.DataFrame({'net_target': net / denom, 'gross_target': gross / denom, 'exposure': net / denom,
                          'equity': eq, 'marked_equity': marked, 'trading_cost': fee, 'financing': 0.,
                          'turnover': turn / denom}, index=day.index.tz_convert('UTC'))
    daily_row = {'date': row.date, 'valid': True, 'adr': row.adr, 'regime': row.regime,
                 'opening_balance': before, 'closing_balance': state.balance, 'equity_low_bound': low,
                 'equity_high_bound': high, 'max_equity_dd_bound': state.maxdd,
                 'actual_initial_risk': used, 'lots_reserved': lots_total, 'executed_trades': count,
                 'daily_breach': daily_breach, 'max_breach': max_breach, 'alive': state.alive,
                 'status': 'breached_bound' if breach else 'ok' if state.alive else 'stopped'}
    return frame, daily_row, trades


def _replay_frame(bar_index, frames, initial_balance, after, end):
    """One row per unique input bar, including flat off-session rows and ineligible
    sessions. Dates excluded by after/end are warmup only."""
    use = np.ones(len(bar_index), bool)
    ds = bar_index.strftime('%Y-%m-%d')
    if after is not None:
        use &= ds > str(after)
    if end is not None:
        use &= ds <= str(end)
    idx = bar_index[use].tz_convert('UTC').unique()
    cols = ['net_target', 'gross_target', 'exposure', 'equity', 'marked_equity',
            'trading_cost', 'financing', 'turnover']
    out = (pd.concat(frames) if frames
           else pd.DataFrame(columns=cols, index=pd.DatetimeIndex([], tz='UTC'))).reindex(idx)
    for col in ('equity', 'marked_equity'):
        out[col] = pd.to_numeric(out[col], errors='coerce').ffill().fillna(initial_balance)
    for col in set(cols) - {'equity', 'marked_equity'}:
        out[col] = pd.to_numeric(out[col], errors='coerce').fillna(0.)
    return out


def simulate_account(days, q, broker, initial_balance, *, after=None, end=None):
    """Walk sessions in order: signals, fills, account state."""
    state = AccountState(initial_balance, initial_balance > broker.nominal * .9, initial_balance)
    history = deque(maxlen=60)
    daily, trades, frames = [], [], []
    for row in q.itertuples(index=False):
        day = days.get(row.date)
        if end is not None and row.date > str(end):
            break
        in_window = after is None or row.date > str(after)
        if day is None or not np.isfinite(row.adr) or row.adr <= 0:
            if in_window:
                daily.append(skipped_row(row, day, state))
            continue
        rolling = rolling_range(day, row.adr)
        if not in_window:
            history.append(rolling[2])
            continue
        runtime = _SignalRuntime(day, row.adr, row.regime, history, rolling)
        setups = plan_setups(FROZEN_PLAN, runtime)
        history.append(rolling[2])  # after signals, all prior valid ADR sessions
        frame, daily_row, rows = simulate_session(row, day, setups, state, broker)
        frames.append(frame)
        daily.append(daily_row)
        trades += rows
    return frames, daily, trades, state


def make_broker(nominal, balance, allocated_equity, daily_risk_usd, cost_points, usd_per_point_per_lot,
                max_lot, min_lot, lot_step, leverage, margin_fraction):
    sizing = float(nominal if allocated_equity is None else allocated_equity)
    budget = float(FROZEN_PLAN['daily_risk_fraction'] * sizing if daily_risk_usd is None else daily_risk_usd)
    dollar, cost = float(usd_per_point_per_lot), float(cost_points)
    vals = [nominal, balance, sizing, budget, dollar, cost, min_lot, margin_fraction]
    if (not all(np.isfinite(vals)) or min(nominal, balance, dollar) <= 0
            or min(sizing, budget, cost, min_lot, margin_fraction) < 0):
        raise ValueError('Invalid account or risk parameters')
    if any(v is not None and (not np.isfinite(v) or v <= 0) for v in (max_lot, lot_step, leverage)):
        raise ValueError('Optional broker caps must be positive')
    if margin_fraction > 1:
        raise ValueError('margin_fraction must be 0..1')
    return Broker(nominal, budget, dollar, cost, max_lot, min_lot, lot_step, leverage, margin_fraction)


# ---------------------------------------------------------------- public API

def backtest(m1, *, initial_equity=None, nominal_initial_balance=None, allocated_equity=None,
             daily_risk_usd=None, cost_points=0., usd_per_point_per_lot=1.,
             max_lot=None, min_lot=0., lot_step=None, leverage=None, margin_fraction=.8,
             after=None, end=None, session_closes=None, split_times=(), close_at_end=True):
    """Native M1 replay + trade and daily ledgers, preserving fixed sleeve risk.
    initial_equity: starting actual balance; nominal_initial_balance: static
    FTMO reference (defaults 100k, independent of actual balance).
    allocated_equity: sizing base only (defaults nominal), risk = 0.004 * it.
    daily_risk_usd overrides sizing base when explicitly provided.
    after: exclusive NY date; earlier data used solely for historical warm-up.
    end: inclusive NY date. Defaults to all supplied sessions.
    split_times is accepted for import compatibility; history is never reset.
    close_at_end is accepted; rule always liquidates at the final RTH close.
    End-of-day pessimistic account floor uses sum of sleeve extrema exactly as
    V7 account policy structurally does; on breach, freeze at low bound; that
    day's fills are hypothetical full-day paths for the bound, not a tick replay.
    """
    nominal = float(100000. if nominal_initial_balance is None else nominal_initial_balance)
    balance = float(nominal if initial_equity is None else initial_equity)
    broker = make_broker(nominal, balance, allocated_equity, daily_risk_usd, cost_points,
                         usd_per_point_per_lot, max_lot, min_lot, lot_step, leverage, margin_fraction)
    b, days, q = session_data(m1, session_closes)
    frames, daily, trades, state = simulate_account(days, q, broker, balance, after=after, end=end)
    ledger = pd.DataFrame(daily)
    if ledger.empty:
        raise ValueError('No sessions in requested backtest window')
    out = _replay_frame(b.index, frames, balance, after, end)
    out.attrs.update({'portfolio_id': FROZEN_PLAN['id'], 'execution': 'native_m1_sl_tp',
                      'daily_risk_usd': broker.budget, 'nominal_initial_balance': nominal,
                      'breached': not state.alive, 'max_equity_dd_bound_usd': state.maxdd,
                      'original_fill_parity_verified': False})
    trade_df = pd.DataFrame(trades, columns=['date', 'model', 'direction', 'signal_confirmed', 'entry_time',
                                             'entry', 'initial_sl', 'risk_points', 'sleeve_lots', 'leg',
                                             'leg_lots', 'initial_risk_usd', 'exit_bar', 'exit_price',
                                             'reason', 'net_pnl_usd'])
    return Result(out, trade_df, ledger)


def replay(m1, *, split_times=(), initial_equity=None, close_at_end=False, **kwargs):
    """Returns the M1 account DataFrame, including actual intrabar fills."""
    return backtest(m1, split_times=split_times, initial_equity=initial_equity,
                    close_at_end=close_at_end, **kwargs).equity


def portfolio_targets(m1, *, split_times=(), **kwargs):
    warnings.warn('Diagnostic targets only: use replay() for intrabar SL/TP and V7 risk-account semantics.',
                  RuntimeWarning, stacklevel=2)
    return replay(m1, split_times=split_times, **kwargs)[['net_target', 'gross_target']]


def portfolio_entrypoint(completed_m1, *, as_of_open, allocated_equity):
    raise NotImplementedError('Research-only V7 reconstruction. Live order-level state and completed-session '
                              'validation are not available. Use replay() for backtests.')


# ---------------------------------------------------------------- self-test and CLI

def _self_test():
    def day(o, h, l, c, date='2025-01-02'):
        ix = pd.date_range(date + ' 09:30', periods=len(o), freq='min', tz=NY)
        return pd.DataFrame(dict(open=o, high=h, low=l, close=c), index=ix)

    # SL precedes TP and stop gap uses adverse opening price.
    s = Setup(MODELS[0], 0, 1, 95., -1, 2.5, .5)
    x = execute_setup(day([100], [115], [94], [101]), s)
    assert x['gross'] == -5 and all(e['reason'] == 'SL' for e in x['events'])
    x = execute_setup(day([100, 90], [101, 95], [99, 89], [100, 94]), s)
    assert x['gross'] == -10
    # Runner pivot only tightens after right bar close; fixed independent.
    x = execute_setup(day([100, 101, 102, 100], [102, 102, 103, 101], [99, 98, 100, 97], [101, 101, 102, 100]), s)
    ev = {e['leg']: e for e in x['events']}
    assert ev['runner']['exit_i'] == 3 and abs(ev['runner']['exit_price'] - 97.99) < 1e-8
    assert ev['fixed']['reason'] == 'EOD'
    # C locked range, extension, retest, completed M5 reclaim and no early entry.
    o = np.full(10, 105.)
    h, l, c = o + 1, o - 1, o.copy()
    o[0:5] = [110, 112, 111, 110, 110]
    h[:5] = [112, 113, 112, 111, 112]
    l[:5] = [110, 111, 110, 109, 109]
    c[:5] = [111, 112, 111, 110, 111]
    o[5], h[5], l[5], c[5] = 111, 112, 110, 111
    z = day(o, h, l, c)
    setup = find_retest_setup(z, 110, 100, 0)
    assert setup is not None and setup.entry_i == 5 and setup.direction == 1 and abs(setup.stop - 108.99) < 1e-8
    z2 = z.copy()
    z2.iloc[0, z2.columns.get_loc('low')] = 99.
    assert find_retest_setup(z2, 110, 100, 0) is None
    assert np.isnan(prior_percentile([np.full(390, 1.)] * 19)).all()
    assert np.allclose(prior_percentile([np.full(390, float(i)) for i in range(20)]), 5.7)
    # Complete synthetic calendar (not an exchange calendar or historical data).
    dates = pd.bdate_range('2025-01-02', periods=40).strftime('%Y-%m-%d')
    parts = []
    for date in dates:
        o = np.round(100 + np.arange(390) * .3, 2)
        parts.append(day(o, o + .5, o - .5, o + .3, date))
    m1 = pd.concat(parts)
    cal = {d: '16:00' for d in dates}
    r = backtest(m1, session_closes=cal, initial_equity=90800., daily_risk_usd=400.)
    assert r.daily.iloc[:14].adr.isna().all()
    assert r.daily.actual_initial_risk.max() <= 400. + 1e-7
    assert len(r.equity) == len(m1) and np.isfinite(r.equity.to_numpy()).all()
    assert np.isclose(r.equity.equity.iloc[-1], r.daily.closing_balance.iloc[-1])
    # Invalid day contaminates all 14 immediately following ADR records.
    _, _, q = session_data(m1.drop(parts[15].index[0]), cal)
    assert not q.valid.iloc[15] and q.adr.iloc[16:30].isna().all() and np.isfinite(q.adr.iloc[30])
    # Tight buffer reduces risk; an already breached account cannot trade.
    r = backtest(m1, session_closes=cal, initial_equity=90050.)
    assert r.daily.executed_trades.sum() == 0
    r = backtest(m1, session_closes=cal, initial_equity=89999.)
    assert r.daily.executed_trades.sum() == 0 and r.equity.attrs['breached']
    # Force a B signal and check no overnight, no recycling, cost bookkeeping.
    o = np.full(390, 100.)
    o[:30] = 100 + np.arange(30) * .5
    o[30:] = 115.
    z = day(o, o + 1, o - 1, o + .5)
    hit = _SignalRuntime(z, 50.).get(MODELS[1])
    assert hit.entry_i == 30 and hit.direction == 1 and hit.trail_weight == 0
    assert execute_setup(z, hit)['events'][0]['exit_i'] < 390
    # Repeat a synthetic B session to verify actual fills and ledger risk/cost.
    parts = [day(o, o + 1, o - 1, o + .5, date) for date in dates]
    rr = backtest(pd.concat(parts), session_closes=cal, initial_equity=90800., cost_points=1.)
    assert rr.daily.executed_trades.sum() > 0
    assert (rr.trades.groupby(['date', 'model']).initial_risk_usd.sum() <= 400 / 3 + 1e-7).all()
    assert np.isclose(rr.trades.net_pnl_usd.sum(), rr.daily.closing_balance.iloc[-1] - 90800.)
    print('PASS: synthetic self-test.')


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument('csv', nargs='?')
    p.add_argument('--self-test', action='store_true')
    p.add_argument('--out', default='results_portfolio_v7')
    p.add_argument('--initial-equity', type=float)
    p.add_argument('--nominal-initial-balance', type=float, default=100000.)
    p.add_argument('--allocated-equity', type=float)
    p.add_argument('--daily-risk', type=float)
    p.add_argument('--cost-points', type=float, default=0.)
    p.add_argument('--usd-per-point-per-lot', type=float, default=1.)
    p.add_argument('--max-lot', type=float)
    p.add_argument('--min-lot', type=float, default=0.)
    p.add_argument('--lot-step', type=float)
    p.add_argument('--leverage', type=float)
    p.add_argument('--after')
    p.add_argument('--end')
    p.add_argument('--source-timezone', default=SOURCE_TZ)
    a = p.parse_args()
    if a.self_test:
        _self_test()
        return
    if not a.csv:
        p.error('Specify M1 CSV or --self-test')
    r = backtest(load_mt5(a.csv, a.source_timezone), initial_equity=a.initial_equity,
                 nominal_initial_balance=a.nominal_initial_balance, allocated_equity=a.allocated_equity,
                 daily_risk_usd=a.daily_risk, cost_points=a.cost_points,
                 usd_per_point_per_lot=a.usd_per_point_per_lot, max_lot=a.max_lot, min_lot=a.min_lot,
                 lot_step=a.lot_step, leverage=a.leverage, after=a.after, end=a.end)
    out = Path(a.out)
    out.mkdir(parents=True, exist_ok=True)
    r.equity.to_csv(out / 'equity.csv')
    r.trades.to_csv(out / 'trades.csv', index=False)
    r.daily.to_csv(out / 'daily.csv', index=False)
    print(r.equity.attrs)
    print('Executed model trades:', int(r.daily.executed_trades.sum()),
          '| end balance:', float(r.daily.closing_balance.iloc[-1]), '| outputs:', out)


if __name__ == '__main__':
    main()
