"""Frozen Quant Research portfolio. Requires Python 3.10+, NumPy, pandas 2.1+, and IANA timezone data.

Use portfolio_entrypoint for an allocated equity budget and replay for historical account simulation.
See RESEARCH_RESULTS, VERIFICATION and PORTFOLIO_DIAGRAM_SVG for the export evidence.
"""

import ast
import json
from dataclasses import dataclass, replace
from datetime import timezone, timedelta

import numpy as np
import pandas as pd


FIELDS = ('open', 'high', 'low', 'close', 'tickvol', 'vol', 'spread')


OPERATORS = ('and', 'or', 'and_not', 'and3', 'k_of_n', 'majority', 'weighted_vote', 'confirm', 'entry_filter', 'veto', 'market_regime', 'trend', 'volatility', 'multi_timeframe', 'switch', 'signal_score', 'regime_switch')


ONE_MINUTE = pd.Timedelta(minutes=1)


INCEPTION = pd.Timestamp('2021-01-01 00:00:00+00:00')


FROZEN_PLAN = json.loads('{"id": "p_e8c496f237fcec520c91", "run_ids": ["20261212T224317_b4aead2704", "c_311ecb591814b2585b54", "c_830ed796cce0001c87c1", "c_b53d004c174deed9c58a", "c_bf1c6b6c937a97e8c51b"], "weights": [0.2, 0.2, 0.2, 0.2, 0.2], "target_exposure": 1.0, "method": "beam", "weighting": "equal", "rebalance": "every_open"}')


ACCOUNT_CONFIG = json.loads('{"initial_equity": 100000, "annualization_days": 252, "source_timezone": "Europe/Helsinki", "point_size": 0.01, "commission_bps_per_side": 0.0, "slippage_price_points": 0.1, "long_financing_bps_per_calendar_day": 3.7684, "short_financing_bps_per_calendar_day": 0.0, "_funding": {"mode": "rollover", "timezone": "America/New_York", "time": "17:00", "weekday_weights": [1, 1, 1, 1, 3, 0, 0], "long_bps": 3.7684, "short_bps": 0.0, "commission_bps_per_side": 0.0, "spread": "half prior M1 spread per side", "slippage_price_points": 0.1, "confirmed": false}}')


ACCOUNT_LIMITS = json.loads('{"max_exposure": 1.0, "initial_margin": 0.2, "maintenance_margin": 0.1, "margin_budget": 0.2, "max_drawdown": 0.25}')


RESEARCH_RESULTS = json.loads('{"study": "portfolio_v3_9b1e120100fb", "development": {"cagr_pct": 15.836772536405231, "calmar": 2.0110374081782556, "effective_sessions": 740.0, "entries": 1365, "financing": 5876.878306537926, "max_drawdown_pct": -7.874926877044686, "max_gross_exposure": 1.0, "max_initial_margin_pct": 20.0, "max_net_exposure": 1.0, "mean_gross_exposure": 0.34949340756371694, "mean_net_exposure": 0.24788119147747398, "opening_equity": 100000.0, "positive_blocks": 4, "return_pct": 69.90096307718514, "sessions": 740, "sharpe": 2.0939991383605125, "sortino": 3.6196706961654237, "stop_reason": null, "stop_utc": null, "terminal_equity": 169900.96307718515, "trading_cost": 7558.201752939506, "turnover_notional": 169531163.6227607, "unfunded_loss": 0.0}, "validation": {"adjusted_p": 1.0, "bootstrap": {"block_days": 5, "mean_ci95_bps": [-2.3710013891207415, 9.579773146256327], "p_one_sided": 0.20199501246882792, "sharpe_ci95": [-0.9636393180890827, 2.7326706117687567]}, "bootstrap_long_blocks": {"block_days": 10, "mean_ci95_bps": [-2.645162028215224, 10.030956008193286], "p_one_sided": 0.16458852867830423, "sharpe_ci95": [-1.033406966325725, 2.8561363358396243]}, "cagr_pct": 7.730150441752991, "calmar": 1.1062977731729, "effective_sessions": 204.483840759471, "entries": 587, "financing": 2501.6082786371076, "hac_mean_ci95_bps": [-3.282760711860371, 9.278500203692813], "hac_p_one_sided": 0.17475767388205082, "hac_t": 0.9355297717619585, "max_drawdown_pct": -6.987404864408841, "max_gross_exposure": 1.0, "max_initial_margin_pct": 20.0, "max_net_exposure": 1.0, "mean_gross_exposure": 0.35290073034435404, "mean_net_exposure": 0.24301921277235194, "opening_equity": 169900.96307718515, "parameter_stability_pct": 8.180967993961819, "positive_blocks": 3, "return_pct": 9.09505228823393, "sessions": 302, "sharpe": 0.9871518244066467, "slippage_return_pct": 8.842081194009687, "sortino": 1.855339934136316, "stop_reason": null, "stop_utc": null, "stress_return_pct": 5.6220384201514095, "terminal_equity": 185353.54450726815, "trading_cost": 3213.9732232110846, "turnover_notional": 87364547.1233011, "unfunded_loss": 0.0}}')


RESEARCH_ENVIRONMENT = json.loads('{"python": "3.14.3", "numpy": "2.5.5", "pandas": "3.1.2", "dataset": "97aab7e364638cadab7e687f109e25bdc5bfdd316d474d84c40560a854b9b0cc", "code_version": "2961f28c3dfc26bc9b44596edcafe089c42222ab96f7499da0fab7c3a310cc9b", "boundaries_utc": {"data_end": "2026-12-11 21:49:00+00:00", "data_start": "2021-01-21 20:00:00+00:00", "historical_start": "2025-10-12 22:05:00+00:00", "validation_start": "2024-08-11 22:05:00+00:00"}}')


PORTFOLIO_TREE = json.loads('{"id": "p_e8c496f237fcec520c91", "title": "Equal-weight allocation · 1× target exposure", "label": "Portfolio", "branch": "Equal-weight allocation", "children": [{"id": "20261212T224317_b4aead2704", "title": "Replay — Positive Monday effect after historical reversal", "label": "Replay — Positive Monday effect after historical reversal", "branch": "20% capital", "children": []}, {"id": "c_311ecb591814b2585b54", "title": "or (20261212T222804_e52602e6cf, 20261212T225232_efa75ba48a)", "label": "OR", "branch": "20% capital", "children": [{"id": "20261212T222804_e52602e6cf", "title": "Replay — NASDAQ-100 CFD opening-range retest with fixed UTC hours", "label": "Replay — NASDAQ-100 CFD opening-range retest with fixed UTC hours", "branch": "", "children": []}, {"id": "20261212T225232_efa75ba48a", "title": "Replay — Transformed OU medium-horizon price reversion", "label": "Replay — Transformed OU medium-horizon price reversion", "branch": "", "children": []}]}, {"id": "c_830ed796cce0001c87c1", "title": "or (20261212T223902_78d7218518, 20261212T224034_46f70f7b44)", "label": "OR", "branch": "20% capital", "children": [{"id": "20261212T223902_78d7218518", "title": "Replay — Islamic-index Monday premium — UTC proxy", "label": "Replay — Islamic-index Monday premium — UTC proxy", "branch": "", "children": []}, {"id": "20261212T224034_46f70f7b44", "title": "Replay — Bollinger bandwidth expansion with alternative averages", "label": "Replay — Bollinger bandwidth expansion with alternative averages", "branch": "", "children": []}]}, {"id": "c_b53d004c174deed9c58a", "title": "or (20261212T222114_af27cb6a2c, 20261212T222804_e52602e6cf)", "label": "OR", "branch": "20% capital", "children": [{"id": "20261212T222114_af27cb6a2c", "title": "Replay — MACD and stochastic confirmation for US100 swing trades", "label": "Replay — MACD and stochastic confirmation for US100 swing trades", "branch": "", "children": []}, {"id": "20261212T222804_e52602e6cf", "title": "Replay — NASDAQ-100 CFD opening-range retest with fixed UTC hours", "label": "Replay — NASDAQ-100 CFD opening-range retest with fixed UTC hours", "branch": "", "children": []}]}, {"id": "c_bf1c6b6c937a97e8c51b", "title": "or (20261212T222224_a2840e59dd, 20261213T130153_e3866e0e9d)", "label": "OR", "branch": "20% capital", "children": [{"id": "20261212T222224_a2840e59dd", "title": "Replay — Opening-range breakout continuation on US100.cash", "label": "Replay — Opening-range breakout continuation on US100.cash", "branch": "", "children": []}, {"id": "20261213T130153_e3866e0e9d", "title": "Mix vote (2) — Replay — Preceding return sequences and reversal + Replay — First-hour buying acceleration and subsequent US100.cash returns", "label": "Legacy Signal Voting", "branch": "", "children": [{"id": "20261212T224419_e16610edd3", "title": "Replay — Preceding return sequences and reversal", "label": "Replay — Preceding return sequences and reversal", "branch": "", "children": []}, {"id": "20261212T222243_d878f263b6", "title": "Replay — First-hour buying acceleration and subsequent US100.cash returns", "label": "Replay — First-hour buying acceleration and subsequent US100.cash returns", "branch": "", "children": []}]}]}]}')


PORTFOLIO_DIAGRAM_SVG = '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 2600 568" role="img">\n<title>Portfolio composition</title>\n<rect width="100%" height="100%" fill="#f6f9fd"/>\n<path d="M520,260 V284 H390 V308" fill="none" stroke="#8297ac"/>\n<path d="M520,260 V284 H650 V308" fill="none" stroke="#8297ac"/>\n<path d="M1040,260 V284 H910 V308" fill="none" stroke="#8297ac"/>\n<path d="M1040,260 V284 H1170 V308" fill="none" stroke="#8297ac"/>\n<path d="M1560,260 V284 H1430 V308" fill="none" stroke="#8297ac"/>\n<path d="M1560,260 V284 H1690 V308" fill="none" stroke="#8297ac"/>\n<path d="M2340,404 V428 H2210 V452" fill="none" stroke="#8297ac"/>\n<path d="M2340,404 V428 H2470 V452" fill="none" stroke="#8297ac"/>\n<path d="M2145,260 V284 H1950 V308" fill="none" stroke="#8297ac"/>\n<path d="M2145,260 V284 H2340 V308" fill="none" stroke="#8297ac"/>\n<path d="M1137,116 V140 H130 V164" fill="none" stroke="#8297ac"/>\n<path d="M1137,116 V140 H520 V164" fill="none" stroke="#8297ac"/>\n<path d="M1137,116 V140 H1040 V164" fill="none" stroke="#8297ac"/>\n<path d="M1137,116 V140 H1560 V164" fill="none" stroke="#8297ac"/>\n<path d="M1137,116 V140 H2145 V164" fill="none" stroke="#8297ac"/>\n<g><title>Equal-weight allocation · 1× target exposure (p_e8c496f237fcec520c91)</title><rect x="1019" y="20" width="236" height="96" rx="8" fill="#eaf3ff" stroke="#8297ac"/>\n<text x="1137" y="65" text-anchor="middle" fill="#173958" font-family="sans-serif" font-size="12">Portfolio</text>\n<text x="1137" y="80" text-anchor="middle" fill="#173958" font-family="sans-serif" font-size="12">Equal-weight allocation</text>\n</g>\n<g><title>or (20261212T222224_a2840e59dd, 20261213T130153_e3866e0e9d) (c_bf1c6b6c937a97e8c51b)</title><rect x="2027" y="164" width="236" height="96" rx="8" fill="#eaf3ff" stroke="#8297ac"/>\n<text x="2145" y="209" text-anchor="middle" fill="#173958" font-family="sans-serif" font-size="12">OR</text>\n<text x="2145" y="224" text-anchor="middle" fill="#173958" font-family="sans-serif" font-size="12">20% capital</text>\n</g>\n<g><title>Mix vote (2) — Replay — Preceding return sequences and reversal + Replay — First-hour buying acceleration and subsequent US100.cash returns (20261213T130153_e3866e0e9d)</title><rect x="2222" y="308" width="236" height="96" rx="8" fill="#eaf3ff" stroke="#8297ac"/>\n<text x="2340" y="360" text-anchor="middle" fill="#173958" font-family="sans-serif" font-size="12">Legacy Signal Voting</text>\n</g>\n<g><title>Replay — First-hour buying acceleration and subsequent US100.cash returns (20261212T222243_d878f263b6)</title><rect x="2352" y="452" width="236" height="96" rx="8" fill="#ffffff" stroke="#8297ac"/>\n<text x="2470" y="490" text-anchor="middle" fill="#173958" font-family="sans-serif" font-size="12">Replay — First-hour buying</text>\n<text x="2470" y="505" text-anchor="middle" fill="#173958" font-family="sans-serif" font-size="12">acceleration and subsequent</text>\n<text x="2470" y="520" text-anchor="middle" fill="#173958" font-family="sans-serif" font-size="12">US100.cash returns</text>\n</g>\n<g><title>Replay — Preceding return sequences and reversal (20261212T224419_e16610edd3)</title><rect x="2092" y="452" width="236" height="96" rx="8" fill="#ffffff" stroke="#8297ac"/>\n<text x="2210" y="497" text-anchor="middle" fill="#173958" font-family="sans-serif" font-size="12">Replay — Preceding return</text>\n<text x="2210" y="512" text-anchor="middle" fill="#173958" font-family="sans-serif" font-size="12">sequences and reversal</text>\n</g>\n<g><title>Replay — Opening-range breakout continuation on US100.cash (20261212T222224_a2840e59dd)</title><rect x="1832" y="308" width="236" height="96" rx="8" fill="#ffffff" stroke="#8297ac"/>\n<text x="1950" y="353" text-anchor="middle" fill="#173958" font-family="sans-serif" font-size="12">Replay — Opening-range breakout</text>\n<text x="1950" y="368" text-anchor="middle" fill="#173958" font-family="sans-serif" font-size="12">continuation on US100.cash</text>\n</g>\n<g><title>or (20261212T222114_af27cb6a2c, 20261212T222804_e52602e6cf) (c_b53d004c174deed9c58a)</title><rect x="1442" y="164" width="236" height="96" rx="8" fill="#eaf3ff" stroke="#8297ac"/>\n<text x="1560" y="209" text-anchor="middle" fill="#173958" font-family="sans-serif" font-size="12">OR</text>\n<text x="1560" y="224" text-anchor="middle" fill="#173958" font-family="sans-serif" font-size="12">20% capital</text>\n</g>\n<g><title>Replay — NASDAQ-100 CFD opening-range retest with fixed UTC hours (20261212T222804_e52602e6cf)</title><rect x="1572" y="308" width="236" height="96" rx="8" fill="#ffffff" stroke="#8297ac"/>\n<text x="1690" y="346" text-anchor="middle" fill="#173958" font-family="sans-serif" font-size="12">Replay — NASDAQ-100 CFD</text>\n<text x="1690" y="361" text-anchor="middle" fill="#173958" font-family="sans-serif" font-size="12">opening-range retest with fixed</text>\n<text x="1690" y="376" text-anchor="middle" fill="#173958" font-family="sans-serif" font-size="12">UTC hours</text>\n</g>\n<g><title>Replay — MACD and stochastic confirmation for US100 swing trades (20261212T222114_af27cb6a2c)</title><rect x="1312" y="308" width="236" height="96" rx="8" fill="#ffffff" stroke="#8297ac"/>\n<text x="1430" y="346" text-anchor="middle" fill="#173958" font-family="sans-serif" font-size="12">Replay — MACD and stochastic</text>\n<text x="1430" y="361" text-anchor="middle" fill="#173958" font-family="sans-serif" font-size="12">confirmation for US100 swing</text>\n<text x="1430" y="376" text-anchor="middle" fill="#173958" font-family="sans-serif" font-size="12">trades</text>\n</g>\n<g><title>or (20261212T223902_78d7218518, 20261212T224034_46f70f7b44) (c_830ed796cce0001c87c1)</title><rect x="922" y="164" width="236" height="96" rx="8" fill="#eaf3ff" stroke="#8297ac"/>\n<text x="1040" y="209" text-anchor="middle" fill="#173958" font-family="sans-serif" font-size="12">OR</text>\n<text x="1040" y="224" text-anchor="middle" fill="#173958" font-family="sans-serif" font-size="12">20% capital</text>\n</g>\n<g><title>Replay — Bollinger bandwidth expansion with alternative averages (20261212T224034_46f70f7b44)</title><rect x="1052" y="308" width="236" height="96" rx="8" fill="#ffffff" stroke="#8297ac"/>\n<text x="1170" y="346" text-anchor="middle" fill="#173958" font-family="sans-serif" font-size="12">Replay — Bollinger bandwidth</text>\n<text x="1170" y="361" text-anchor="middle" fill="#173958" font-family="sans-serif" font-size="12">expansion with alternative</text>\n<text x="1170" y="376" text-anchor="middle" fill="#173958" font-family="sans-serif" font-size="12">averages</text>\n</g>\n<g><title>Replay — Islamic-index Monday premium — UTC proxy (20261212T223902_78d7218518)</title><rect x="792" y="308" width="236" height="96" rx="8" fill="#ffffff" stroke="#8297ac"/>\n<text x="910" y="353" text-anchor="middle" fill="#173958" font-family="sans-serif" font-size="12">Replay — Islamic-index Monday</text>\n<text x="910" y="368" text-anchor="middle" fill="#173958" font-family="sans-serif" font-size="12">premium — UTC proxy</text>\n</g>\n<g><title>or (20261212T222804_e52602e6cf, 20261212T225232_efa75ba48a) (c_311ecb591814b2585b54)</title><rect x="402" y="164" width="236" height="96" rx="8" fill="#eaf3ff" stroke="#8297ac"/>\n<text x="520" y="209" text-anchor="middle" fill="#173958" font-family="sans-serif" font-size="12">OR</text>\n<text x="520" y="224" text-anchor="middle" fill="#173958" font-family="sans-serif" font-size="12">20% capital</text>\n</g>\n<g><title>Replay — Transformed OU medium-horizon price reversion (20261212T225232_efa75ba48a)</title><rect x="532" y="308" width="236" height="96" rx="8" fill="#ffffff" stroke="#8297ac"/>\n<text x="650" y="353" text-anchor="middle" fill="#173958" font-family="sans-serif" font-size="12">Replay — Transformed OU medium-</text>\n<text x="650" y="368" text-anchor="middle" fill="#173958" font-family="sans-serif" font-size="12">horizon price reversion</text>\n</g>\n<g><title>Replay — NASDAQ-100 CFD opening-range retest with fixed UTC hours (20261212T222804_e52602e6cf)</title><rect x="272" y="308" width="236" height="96" rx="8" fill="#ffffff" stroke="#8297ac"/>\n<text x="390" y="346" text-anchor="middle" fill="#173958" font-family="sans-serif" font-size="12">Replay — NASDAQ-100 CFD</text>\n<text x="390" y="361" text-anchor="middle" fill="#173958" font-family="sans-serif" font-size="12">opening-range retest with fixed</text>\n<text x="390" y="376" text-anchor="middle" fill="#173958" font-family="sans-serif" font-size="12">UTC hours</text>\n</g>\n<g><title>Replay — Positive Monday effect after historical reversal (20261212T224317_b4aead2704)</title><rect x="12" y="164" width="236" height="96" rx="8" fill="#ffffff" stroke="#8297ac"/>\n<text x="130" y="202" text-anchor="middle" fill="#173958" font-family="sans-serif" font-size="12">Replay — Positive Monday effect</text>\n<text x="130" y="217" text-anchor="middle" fill="#173958" font-family="sans-serif" font-size="12">after historical reversal</text>\n<text x="130" y="232" text-anchor="middle" fill="#173958" font-family="sans-serif" font-size="12">20% capital</text>\n</g>\n</svg>'


def load_mt5(path, source_timezone='Europe/Helsinki'):
    with open(path,'rb') as f: head=f.read(4)
    encoding='utf-16' if head.startswith((b'\xff\xfe',b'\xfe\xff')) else 'utf-8-sig'
    df=pd.read_csv(path,sep='\t',encoding=encoding,dtype={'<DATE>':str,'<TIME>':str})
    df.columns=[str(c).strip().strip('<>').lower() for c in df.columns]
    if set(('date','time',*FIELDS))-set(df): raise ValueError('Expected MT5 TSV with DATE TIME OPEN HIGH LOW CLOSE TICKVOL VOL SPREAD')
    idx=pd.DatetimeIndex(pd.to_datetime(df.date+' '+df.time,format='%Y.%m.%d %H:%M:%S',errors='raise'))
    if isinstance(source_timezone,(int,float)) and type(source_timezone) is int:
        source_timezone=timezone(timedelta(hours=source_timezone))
    try:
        idx=idx.tz_localize(source_timezone,ambiguous='infer',nonexistent='raise').tz_convert('UTC').as_unit('ns')
    except Exception as exc:
        raise ValueError(f'Could not resolve source timestamps in timezone {source_timezone}; check DST transition rows and source timezone') from exc
    df=df[list(FIELDS)].apply(pd.to_numeric,errors='raise').astype(float)
    df.index=idx; df.index.name='timestamp_utc'; df=df.sort_index()
    if df.index.has_duplicates or not np.isfinite(df.to_numpy()).all(): raise ValueError('Duplicate timestamps or nonfinite values')
    if (df[['open','high','low','close']]<=0).any().any() or (df[['spread','vol','tickvol']]<0).any().any(): raise ValueError('Negative volume/spread or nonpositive price')
    if ((df.high<df[['open','close','low']].max(axis=1))|(df.low>df[['open','close','high']].min(axis=1))).any(): raise ValueError('Invalid OHLC')
    if (df.index.second!=0).any() or len(df)<1000: raise ValueError('Expected minute-aligned timestamps and >=1000 rows')
    return df


def signal(code,df):
    """Interpret a deliberately small Python subset. No eval, exec, imports, attrs or I/O."""
    if not isinstance(code,str) or len(code)>6000: raise ValueError('Code too long')
    tree=ast.parse(code,mode='exec')
    if len(list(ast.walk(tree)))>500 or not 1<=len(tree.body)<=50: raise ValueError('Code complexity limit')
    env={k:df[k] for k in FIELDS}
    env.update(hour=pd.Series(df.index.hour,index=df.index),minute=pd.Series(df.index.minute,index=df.index),weekday=pd.Series(df.index.day_of_week,index=df.index))
    def s(x): return x if isinstance(x,pd.Series) else pd.Series(x,index=df.index)
    def w(n):
        if type(n) is not int or not 1<=n<=20000: raise ValueError('Lookback must be integer 1..20000')
        return n
    def rolling(x,n,op): return getattr(s(x).rolling(w(n),min_periods=n),op)()
    def where(c,a,b): return pd.Series(np.where(c,a,b),index=df.index)
    def rsi(x,n):
        d=s(x).diff(); up=d.clip(lower=0).ewm(alpha=1/w(n),adjust=False,min_periods=n).mean(); dn=(-d.clip(upper=0)).ewm(alpha=1/w(n),adjust=False,min_periods=n).mean()
        return (100-100/(1+up/dn)).where((up+dn)!=0,50)
    def tr(): return pd.concat([df.high-df.low,(df.high-df.close.shift()).abs(),(df.low-df.close.shift()).abs()],axis=1).max(axis=1)
    funcs={'sma':lambda x,n:rolling(x,n,'mean'),'std':lambda x,n:rolling(x,n,'std'),'highest':lambda x,n:rolling(x,n,'max'),'lowest':lambda x,n:rolling(x,n,'min'),'sum_':lambda x,n:rolling(x,n,'sum'),'ema':lambda x,n:s(x).ewm(span=w(n),adjust=False,min_periods=n).mean(),'lag':lambda x,n:s(x).shift(w(n)),'roc':lambda x,n:s(x)/s(x).shift(w(n))-1,'rsi':rsi,'atr':lambda n:tr().ewm(alpha=1/w(n),adjust=False,min_periods=n).mean(),'abs':np.abs,'sign':np.sign,'sqrt':np.sqrt,'log':np.log,'where':where,'and_':np.logical_and,'or_':np.logical_or,'not_':np.logical_not,'min_':np.minimum,'max_':np.maximum}
    binary={ast.Add:lambda a,b:a+b,ast.Sub:lambda a,b:a-b,ast.Mult:lambda a,b:a*b,ast.Div:lambda a,b:a/b,ast.Mod:lambda a,b:a%b}
    cmp={ast.Gt:lambda a,b:a>b,ast.Lt:lambda a,b:a<b,ast.GtE:lambda a,b:a>=b,ast.LtE:lambda a,b:a<=b,ast.Eq:lambda a,b:a==b,ast.NotEq:lambda a,b:a!=b}
    def visit(node):
        if isinstance(node,ast.Constant) and type(node.value) in (int,float) and abs(node.value)<=1e6: return node.value
        if isinstance(node,ast.Name) and node.id in env:return env[node.id]
        if isinstance(node,ast.UnaryOp) and isinstance(node.op,(ast.UAdd,ast.USub)):
            v=visit(node.operand);return -v if isinstance(node.op,ast.USub) else v
        if isinstance(node,ast.BinOp) and type(node.op) in binary:return binary[type(node.op)](visit(node.left),visit(node.right))
        if isinstance(node,ast.Compare) and len(node.ops)==1 and type(node.ops[0]) in cmp:return cmp[type(node.ops[0])](visit(node.left),visit(node.comparators[0]))
        if isinstance(node,ast.Call) and isinstance(node.func,ast.Name) and node.func.id in funcs and not node.keywords:return funcs[node.func.id](*[visit(a) for a in node.args])
        raise ValueError(f'Unsupported syntax: {type(node).__name__}')
    for stmt in tree.body:
        if not isinstance(stmt,ast.Assign) or len(stmt.targets)!=1 or not isinstance(stmt.targets[0],ast.Name):raise ValueError('Only simple variable assignments allowed')
        name=stmt.targets[0].id
        if name in env or name in funcs or name.startswith('_'):raise ValueError('Cannot overwrite or use reserved names')
        env[name]=visit(stmt.value)
    if 'target' not in env:raise ValueError('Missing target assignment')
    out=env['target']
    if not isinstance(out,pd.Series):raise ValueError('target must be vector')
    out=out.astype(float).replace([np.inf,-np.inf],np.nan).fillna(0)
    if not out.isin([-1,0,1]).all():raise ValueError('target must be -1,0,1')
    return out


def check_causality(code,df,target,cuts):
    for n in cuts:
        if n>0 and n<len(df) and not np.array_equal(signal(code,df.iloc[:n]).to_numpy(),target.iloc[:n].to_numpy()):raise ValueError('Prefix causality failed')


def signal_bars(df, minutes):
    """Aggregate observed M1 bars into UTC buckets and drop the still-open tail."""
    if minutes == 1:
        return df
    interval = pd.Timedelta(minutes=minutes)
    bars = df.resample(interval, closed='left', label='left').agg({
        'open': 'first', 'high': 'max', 'low': 'min', 'close': 'last',
        'tickvol': 'sum', 'vol': 'sum', 'spread': 'last',
    }).dropna(subset=['open'])
    return bars.loc[bars.index + interval <= df.index[-1] + ONE_MINUTE]


def execution_target(code, bars, minute_index, minutes, cuts):
    """Project completed signal candles onto the M1 opens where they can be traded."""
    target = signal(code, bars)
    interval = pd.Timedelta(minutes=minutes)
    bar_cuts = [bars.index.searchsorted(minute_index[n - 1] + ONE_MINUTE - interval, side='right')
                for n in cuts if 0 < n <= len(minute_index)]
    check_causality(code, bars, target, bar_cuts)
    available = target.set_axis(target.index + interval)
    return available.reindex(minute_index, method='ffill', fill_value=0.)


def combine_positions(positions, rule):
    positions = np.asarray(positions, dtype=np.int8)
    if rule == 'consensus':
        return np.where(np.all(positions == positions[0], axis=0), positions[0], 0)
    if rule == 'vote':
        return np.sign(positions.sum(axis=0, dtype=np.int16))
    raise ValueError(f'Unknown mix rule {rule!r}')


def age_mask(states, index, minutes):
    if not minutes:
        return states
    times = index.as_unit('ns').asi8
    changed = np.r_[True, states[1:] != states[:-1]]
    last = np.maximum.accumulate(np.where(changed, np.arange(len(states)), 0))
    return np.where(times - times[last] <= pd.Timedelta(minutes=minutes).value, states, 0)


def compose(definition, states, index, regimes=None):
    """Neutral is zero; conflicting votes are flat unless one side wins the vote.

    Continuous filters may enter when conditions later align and exit as soon as
    a condition fails. An entry filter gates only the primary's direction-change
    events and then holds until the primary changes. No intrabar SL/TP is owned.
    """
    operator = definition['operator']
    states = np.asarray(states)
    count = len(definition['parents'])
    if (operator not in OPERATORS or states.shape != (count, len(index)) or
        count < 1 or not len(index) or not np.isin(states, [-1, 0, 1]).all()):
        raise ValueError('Invalid composite operator or parent signals')
    minimum = 3 if operator == 'and3' else 1 if operator in ('market_regime', 'trend', 'volatility') else 2
    if count < minimum or (operator == 'switch' and count != 2) or (operator == 'regime_switch' and count != 3):
        raise ValueError('Incorrect number of composite parents')
    window = definition.get('confirmation_minutes', 0)
    expiry = definition.get('signal_expiry_minutes', 0)
    if min(window, expiry) < 0 or type(window) is not int or type(expiry) is not int:
        raise ValueError('Signal windows must be nonnegative integer minutes')
    states = np.stack([age_mask(row, index, expiry) for row in states]) if expiry else states
    primary = states[0]
    others = np.stack([age_mask(row, index, window) for row in states[1:]]) if window and count > 1 else states[1:]
    available = np.concatenate((states[:1], others)) if window else states
    if operator in ('and', 'and3', 'confirm', 'multi_timeframe', 'entry_filter'):
        agrees = np.all(others == primary, axis=0)
        if operator == 'entry_filter':
            changed = primary != np.r_[0, primary[:-1]]
            last = np.maximum.accumulate(np.where(changed, np.arange(len(primary)), 0))
            return np.where(changed[last] & agrees[last], primary, 0).astype(np.int8)
        return np.where(agrees, primary, 0).astype(np.int8)
    if operator in ('and_not', 'veto'):
        blocked = np.any(others == primary if operator == 'and_not' else others == -primary, axis=0)
        return np.where(blocked, 0, primary).astype(np.int8)
    if operator in ('or', 'k_of_n', 'majority'):
        k = 1 if operator == 'or' else count // 2 + 1 if operator == 'majority' else definition['k']
        if type(k) is not int or not 1 <= k <= count:
            raise ValueError('Invalid vote threshold')
        return (((available > 0).sum(axis=0) >= k).astype(np.int8) -
                ((available < 0).sum(axis=0) >= k).astype(np.int8))
    if operator == 'weighted_vote':
        weights = np.asarray(definition['weights'], dtype=float)
        threshold = definition.get('vote_threshold', 0.)
        if (weights.shape != (count,) or not np.isfinite(weights).all() or (weights < 0).any()
                or not np.isclose(weights.sum(), 1.) or not 0 <= threshold < 1):
            raise ValueError('Invalid signal voting weights or threshold')
        vote = np.einsum('i,ij->j', weights, available)
        return np.where(abs(vote) > max(threshold, 1e-12), np.sign(vote), 0).astype(np.int8)
    if operator == 'signal_score':
        threshold = definition.get('score_threshold', 1)
        if type(threshold) is not int or not 1 <= threshold <= count:
            raise ValueError('Invalid composite score threshold')
        score = available.sum(axis=0, dtype=np.int16)
        return np.where(abs(score) >= threshold, np.sign(score), 0).astype(np.int8)
    if regimes is None:
        raise ValueError('Missing market regime observations')
    if operator == 'trend':
        return np.where(primary == regimes['trend'], primary, 0).astype(np.int8)
    volatility = regimes['volatility']
    known = np.isfinite(volatility)
    high = volatility > definition['volatility_threshold']
    if operator == 'regime_switch':
        strength = regimes['trend_strength']
        trend = strength > definition['trend_threshold']
        return np.where(known & np.isfinite(strength),
                        np.where(high, others[1], np.where(trend, primary, others[0])), 0).astype(np.int8)
    if operator == 'switch':
        return np.where(known, np.where(high, others[0], primary), 0).astype(np.int8)
    allowed = known & (high == definition.get('high_volatility', False))
    if operator == 'market_regime':
        allowed &= primary == regimes['trend']
    return np.where(allowed, primary, 0).astype(np.int8)


def previous_volatility(bars):
    # The aggregate for date D becomes available at the first open of D+1.
    dates = bars.index.normalize()
    total = np.log(bars.close).diff().pow(2).groupby(dates).sum(min_count=1).pow(.5).shift(1)
    return total.reindex(dates).to_numpy()


def completed_hour_trend_strength(hourly, minute_index):
    close = hourly['close']
    slow = close.rolling(48).mean()
    strength = (close.rolling(12).mean() / slow - 1).abs()
    ready = strength.set_axis(hourly.index + pd.Timedelta(hours=1))
    return ready.reindex(minute_index, method='ffill').to_numpy()


def plan_weights(plan):
    ids = plan['run_ids']
    weights = plan.get('weights')
    if weights is None:
        weights = [plan['weight_per_alpha']] * len(ids)
    weights = np.asarray(weights, dtype=float)
    exposure = float(plan.get('target_exposure', 1.))
    if (len(set(ids)) != len(ids) or weights.shape != (len(ids),)
            or not np.isfinite(weights).all() or np.any(weights < 0)
            or (ids and not np.isclose(weights.sum(), 1., rtol=0, atol=1e-12))
            or not 0 < exposure <= 1):
        raise ValueError(f"Invalid weights or exposure for {plan['id']}")
    return weights, exposure


def plan_target(plan, positions, size):
    """Keep each frozen weight even when its constituent is flat."""
    weights, exposure = plan_weights(plan)
    ids = plan['run_ids']
    if not ids:
        return np.full(size, exposure)
    if np.all(weights == 1 / len(ids)):
        total = np.zeros(size, dtype=np.int32)
        for rid in ids:
            total += positions[rid]
        return total / len(ids) * exposure
    target = np.zeros(size)
    for rid, weight in zip(ids, weights):
        target += weight * positions[rid]
    return target * exposure


def plan_exposures(plan, cache, bars):
    parts = {rid: cache.get(rid) for rid in plan['run_ids']}
    target = plan_target(plan, parts, len(bars))
    gross = np.zeros(len(bars))
    for rid, weight in zip(plan['run_ids'], plan['weights']):
        gross += weight * np.abs(parts[rid]) * plan['target_exposure']
    return target, gross if parts else abs(target)


def finite(x):return float(x) if np.isfinite(x) else None


def sharpe(x,annual=252):
    x=np.asarray(x,float); sd=x.std(ddof=1) if len(x)>1 else 0.
    return finite(x.mean()/sd*np.sqrt(annual)) if sd>0 else None


@dataclass(frozen=True)
class Limits:
    max_exposure: float = 1.0
    initial_margin: float = 0.20
    maintenance_margin: float = 0.10
    margin_budget: float = 0.20
    max_drawdown: float = 0.25

    def __post_init__(self):
        if not (0 < self.max_exposure < np.inf
                and 0 < self.maintenance_margin <= self.initial_margin <= 1
                and 0 < self.margin_budget <= 1 and 0 < self.max_drawdown < 1):
            raise ValueError('Invalid account limits')

    @property
    def exposure_limit(self):
        return min(self.max_exposure, self.margin_budget / self.initial_margin)


@dataclass(frozen=True)
class Market:
    index: pd.DatetimeIndex
    session_dates: np.ndarray
    price_ratio: np.ndarray
    elapsed_days: np.ndarray
    fee_rate: np.ndarray


@dataclass(frozen=True)
class Account:
    initial_equity: float
    equity: np.ndarray
    marked_equity: np.ndarray
    exposure: np.ndarray
    trading_cost: np.ndarray
    financing: np.ndarray
    turnover: np.ndarray
    stop_index: int | None
    stop_reason: str | None
    unfunded_loss: float


def tradable_bars(df):
    """Start on the first M1 pair with a known positive prior spread."""
    elapsed = np.diff(df.index.as_unit('ns').asi8)
    adjacent = elapsed == ONE_MINUTE.value
    eligible = np.flatnonzero(adjacent & (df.spread.to_numpy()[:-1] > 0))
    if not len(eligible):
        raise ValueError('No adjacent M1 bars with a positive prior spread')
    start = int(eligible[0])
    usable = df.iloc[start:].copy()
    usable['spread'] = usable.spread.where(usable.spread > 0).ffill()
    return usable, {
        'first_adjacent_minute_utc': str(df.index[np.argmax(adjacent)]),
        'first_signal_bar_utc': str(usable.index[0]),
        'first_eligible_open_utc': str(usable.index[1]),
        'excluded_bars_before_signal_start': start,
        'zero_spread_bars_forward_filled': int(df.spread.iloc[start:].eq(0).sum()),
    }


def market_inputs(bars, cfg):
    price = bars.open.to_numpy(float)
    spread = bars.spread.shift(1, fill_value=bars.spread.iloc[0]).to_numpy() * cfg['point_size']
    # Midnight in the configured broker timezone defines a daily observation.
    dates = bars.index.tz_convert(cfg['source_timezone']).tz_localize(None)
    return Market(
        bars.index,
        dates.to_numpy(dtype='datetime64[D]'),
        np.r_[1., price[1:] / price[:-1]],
        np.r_[0., np.diff(bars.index.as_unit('ns').asi8) / 86400e9],
        (spread / 2 + cfg['slippage_price_points']) / price + cfg['commission_bps_per_side'] / 1e4,
    )


account_market_inputs = market_inputs


def rollover_units(index, timezone, local_time, weekday_weights):
    """For each open, count weighted rollovers after the prior open up to this open."""
    if index.tz is None or not index.is_monotonic_increasing:
        raise ValueError('Rollover calculation requires sorted timezone-aware bar opens')
    local = index.tz_convert(timezone).tz_localize(None)
    days = pd.date_range(local[0].normalize(), local[-1].normalize(), freq='D')
    hour, minute = map(int, local_time.split(':'))
    times = (days + pd.Timedelta(hours=hour, minutes=minute)).tz_localize(timezone, ambiguous=False, nonexistent='shift_forward')
    weights = np.asarray(weekday_weights, dtype=float)[days.dayofweek]
    cumulative = np.r_[0., np.cumsum(weights)]
    ordinal = times.searchsorted(index, side='right')
    return np.r_[0., np.diff(cumulative[ordinal])]


def market_inputs(bars, cfg):
    market = account_market_inputs(bars, cfg)
    funding = cfg.get('_funding')
    if funding and funding['mode'] == 'rollover':
        units = rollover_units(market.index, funding['timezone'], funding['time'], funding['weekday_weights'])
        return replace(market, elapsed_days=units)
    return market


def simulate_account(market, target, cfg, limits, *, cost_multiple=1., close_at_end=False,
                     rebalance='every_open', drawdown_stop=True):
    """Rebalance net units to the target fraction, after fees, at each observed open.

    A drawdown or maintenance breach liquidates at the observed open and stops
    trading for the rest of this path. All arrays refer to the same open index.
    """
    target = np.asarray(target, dtype=float)
    cap = limits.exposure_limit
    fees = cost_multiple * market.fee_rate
    initial = float(cfg['initial_equity'])
    if (target.shape != market.price_ratio.shape or len(target) < 2
            or not np.isfinite(target).all() or not np.isfinite(initial) or initial <= 0
            or not np.isfinite(fees).all() or np.any(fees < 0) or np.any(cap * fees >= 1)):
        raise ValueError('Invalid continuous account input or cost rate')

    exposure = np.clip(target, -cap, cap)
    exposure[0] = 0.
    if close_at_end:
        exposure[-1] = 0.
    if rebalance != 'every_open':
        if rebalance not in ('target_change', 'threshold'):
            raise ValueError('Unknown rebalance policy')
        return simulate_selective(market, exposure, cfg, limits, fees, cost_multiple, rebalance, drawdown_stop)
    previous = np.r_[0., exposure[:-1]]
    funding_rate = np.where(previous >= 0, cfg['long_financing_bps_per_calendar_day'],
                            cfg['short_financing_bps_per_calendar_day'])
    funding_fraction = abs(previous) * market.elapsed_days * funding_rate * cost_multiple / 1e4
    mark_factor = 1 + previous * (market.price_ratio - 1) - funding_fraction
    marked_notional = previous * market.price_ratio

    # Fractions below are relative to the prior post-trade equity. Solve for
    # turnover delta with target_notional = exposure * (marked_equity - fees).
    change = exposure * mark_factor - marked_notional
    traded_fraction = abs(change / (1 + exposure * fees * np.sign(change)))
    cost_fraction = fees * traded_fraction
    factor = mark_factor - cost_fraction
    equity = initial * np.cumprod(np.maximum(factor, 0.))
    opening = np.r_[initial, equity[:-1]]
    marked = opening * mark_factor
    peak = np.maximum.accumulate(np.maximum(marked, initial))
    margin_breach = (previous != 0) & (mark_factor < abs(marked_notional) * limits.maintenance_margin)
    breach = margin_breach | (equity <= 0)
    if drawdown_stop:
        breach |= equity <= peak * (1 - limits.max_drawdown)
    stop = int(np.argmax(breach)) if breach.any() else None
    reason, unfunded = None, 0.
    if stop is not None:
        reason = 'maintenance_margin' if margin_breach[stop] else 'drawdown_limit'
        traded_fraction[stop] = abs(marked_notional[stop])
        cost_fraction[stop] = fees[stop] * traded_fraction[stop]
        liquidation = marked[stop] - opening[stop] * cost_fraction[stop]
        unfunded = float(max(0., -liquidation))
        equity[stop:] = max(0., liquidation)
        marked[stop] = max(0., marked[stop])
        marked[stop + 1:] = equity[stop]
        exposure[stop:] = 0.
        funding_fraction[stop + 1:] = 0.
        cost_fraction[stop + 1:] = 0.
        traded_fraction[stop + 1:] = 0.
    if not np.isfinite(equity).all():
        raise ValueError('Nonfinite account equity')
    return Account(initial, equity, marked, exposure, opening * cost_fraction,
                   opening * funding_fraction, opening * traded_fraction, stop, reason, unfunded)


def simulate_selective(market, target, cfg, limits, fees, cost_multiple, rebalance, drawdown_stop):
    """Carry units between fills. Mandate flat, reversals and corrections to the cap."""
    initial = float(cfg['initial_equity'])
    balance, peak, notional, previous_target = initial, initial, 0., 0.
    long_rate = cost_multiple * cfg['long_financing_bps_per_calendar_day'] / 1e4
    short_rate = cost_multiple * cfg['short_financing_bps_per_calendar_day'] / 1e4
    cap, maintenance = limits.exposure_limit, limits.maintenance_margin
    equity = np.empty(len(target))
    marked = np.empty_like(equity)
    exposure, trade_cost, funding, turnover = (np.zeros_like(equity) for _ in range(4))
    stop, reason, unfunded = None, None, 0.
    rows = zip(target.tolist(), market.price_ratio.tolist(), market.elapsed_days.tolist(), fees.tolist())
    for i, (desired, ratio, elapsed, fee) in enumerate(rows):
        carry = abs(notional) * elapsed * (long_rate if notional >= 0 else short_rate)
        mark = balance + notional * (ratio - 1) - carry
        held = notional * ratio
        peak = max(peak, mark)
        actual = held / mark if mark > 0 else 0.
        must_reduce = abs(actual) > cap + 1e-12
        if rebalance == 'target_change':
            fill = desired != previous_target
        else:
            fill = abs(desired - actual) >= 0.05
        delta = 0.
        if fill or must_reduce or (held != 0 and held * desired <= 0):
            delta = desired * mark - held
            delta /= 1 + desired * fee * (1 if delta >= 0 else -1)
        cost = fee * abs(delta)
        post = mark - cost
        margin_breach = held != 0 and mark < abs(held) * maintenance
        if margin_breach or post <= 0 or (drawdown_stop and post <= peak * (1 - limits.max_drawdown)):
            stop = i
            reason = 'maintenance_margin' if margin_breach else 'drawdown_limit'
            cost = fee * abs(held)
            liquidation = mark - cost
            unfunded = max(0., -liquidation)
            equity[i:] = max(0., liquidation)
            marked[i:] = equity[i]
            marked[i] = max(0., mark)
            trade_cost[i], funding[i], turnover[i] = cost, carry, abs(held)
            break
        notional = held + delta
        balance, previous_target = post, desired
        equity[i], marked[i], exposure[i] = post, mark, notional / post
        trade_cost[i], funding[i], turnover[i] = cost, carry, abs(delta)
    if not np.isfinite(equity).all():
        raise ValueError('Nonfinite account equity')
    return Account(initial, equity, marked, exposure, trade_cost, funding, turnover, stop, reason, unfunded)


def account_period(account, market, cfg, limits, start, end, *, cagr_start=None):
    """Summarize a slice of one account path using its actual opening capital."""
    if not 0 <= start < end <= len(market.index):
        raise ValueError('Empty or invalid account period')
    opening = account.equity[start - 1] if start else account.initial_equity
    equity = account.equity[start:end]
    peak = np.maximum.accumulate(np.maximum(account.marked_equity[start:end], opening))
    drawdown = np.divide(equity, peak, out=np.ones_like(equity), where=peak > 0) - 1
    dates = market.session_dates[start:end]
    is_close = np.r_[dates[:-1] != dates[1:], True]
    closing = equity[is_close]
    daily_opening = np.r_[opening, closing[:-1]]
    returns = np.divide(closing, daily_opening, out=np.ones_like(closing), where=daily_opening > 0) - 1
    daily = pd.DataFrame({'return': returns, 'pnl': closing - daily_opening, 'equity': closing},
                         index=pd.DatetimeIndex(dates[is_close], name='session_date'))
    if not np.isclose(opening * np.prod(1 + returns), closing[-1], rtol=1e-9, atol=1e-7):
        raise RuntimeError('Daily compounding does not reconcile to the account')

    start_time = cagr_start or market.index[max(start - 1, 0)]
    years = (market.index[end - 1] - start_time) / pd.Timedelta(days=365.2425)
    ratio = float(equity[-1] / opening) if opening > 0 else None
    cagr = None
    if years > 0 and ratio is not None:
        with np.errstate(over='ignore', divide='ignore'):
            cagr = finite(100 * np.expm1(np.log(ratio) / years))
    side = np.sign(account.exposure[start:end])
    previous_side = np.r_[np.sign(account.exposure[start - 1]) if start else 0., side[:-1]]
    max_exposure = float(abs(account.exposure[start:end]).max())
    return {
        'opening_equity': float(opening),
        'terminal_equity': float(equity[-1]),
        'return_pct': None if ratio is None else 100 * (ratio - 1),
        'cagr_pct': cagr,
        'max_drawdown_pct': float(100 * drawdown.min()),
        'sharpe': sharpe(returns, cfg['annualization_days']),
        'sessions': len(returns),
        'entries': int(np.count_nonzero((side != 0) & (side != previous_side))),
        'turnover_notional': float(account.turnover[start:end].sum()),
        'trading_cost': float(account.trading_cost[start:end].sum()),
        'financing': float(account.financing[start:end].sum()),
        'max_net_exposure': max_exposure,
        'max_initial_margin_pct': 100 * limits.initial_margin * max_exposure,
        'stop_utc': str(market.index[account.stop_index]) if account.stop_index is not None and account.stop_index < end else None,
        'stop_reason': account.stop_reason if account.stop_index is not None and account.stop_index < end else None,
        'unfunded_loss': account.unfunded_loss if account.stop_index is not None and account.stop_index < end else 0.,
    }, daily


class _SignalRuntime:
    def __init__(self, bars, cuts):
        self.bars = bars
        self.cuts = cuts
        self.frames = {}
        self.states = {}
        self.regimes = {}

    def get(self, rid):
        return self.evaluate(EDGE_FUNCTIONS[rid])

    def evaluate(self, edge):
        if edge not in self.states:
            self.states[edge] = edge(self)
        return self.states[edge]

    def frame(self, minutes):
        if minutes not in self.frames:
            self.frames[minutes] = signal_bars(self.bars, minutes)
        return self.frames[minutes]

    def signal_state(self, code, minutes):
        return execution_target(code, self.frame(minutes), self.bars.index, minutes, self.cuts).to_numpy(dtype=np.int8)

    def composite_state(self, definition, parents):
        operator = definition['operator']
        if operator in ('trend', 'market_regime') and 'trend' not in self.regimes:
            self.regimes['trend'] = self.signal_state('target = sign(sma(close, 12) - sma(close, 48))', 60)
        if operator == 'regime_switch' and 'trend_strength' not in self.regimes:
            self.regimes['trend_strength'] = completed_hour_trend_strength(self.frame(60), self.bars.index)
        if operator in ('volatility', 'switch', 'market_regime', 'regime_switch') and 'volatility' not in self.regimes:
            self.regimes['volatility'] = previous_volatility(self.bars)
        return compose(definition, parents, self.bars.index, self.regimes)


def _m1_utc(m1):
    index = m1.index
    if (not isinstance(index, pd.DatetimeIndex) or index.tz is None or index.hasnans
            or not index.is_monotonic_increasing or index.has_duplicates):
        raise ValueError('Use unique, sorted, timezone-aware M1 bar open timestamps')
    if not set(FIELDS).issubset(m1.columns) or m1.columns.has_duplicates:
        raise ValueError(f'Expected M1 columns {FIELDS}')
    utc = index.tz_convert('UTC').as_unit('ns')
    if not utc.equals(utc.floor('min')):
        raise ValueError('Use minute-aligned M1 bar open timestamps')
    return m1.loc[:, list(FIELDS)].set_axis(utc)


def _signals(m1, split_times=()):
    raw = _m1_utc(m1)
    bars, _ = tradable_bars(raw.loc[raw.index >= INCEPTION])
    cuts = [int(bars.index.searchsorted(pd.Timestamp(stamp))) for stamp in split_times]
    runtime = _SignalRuntime(bars, cuts)
    target, gross = plan_exposures(FROZEN_PLAN, runtime, bars)
    return bars, target, gross, runtime


def portfolio_targets(m1, *, split_times=()):
    """Compute signed net and gross fractions of portfolio equity at each M1 open."""
    bars, target, gross, _ = _signals(m1, split_times)
    return pd.DataFrame({'net_target': target, 'gross_target': gross}, index=bars.index)


def portfolio_entrypoint(completed_m1, *, as_of_open, allocated_equity):
    """Return the frozen signal for a new open and scale it to the caller's equity budget.

    Supply completed M1 bars strictly before as_of_open and the same warm-up
    history used by research for exact parity. The new bar has no market data
    yet; an open marker lets the engine apply its completed-candle timing.
    The caller owns live account state, rebalance decisions, and order execution.
    """
    equity = float(allocated_equity)
    if not np.isfinite(equity) or equity < 0:
        raise ValueError('allocated_equity must be finite and nonnegative')
    raw = _m1_utc(completed_m1)
    stamp = pd.Timestamp(as_of_open)
    if stamp.tzinfo is None or pd.isna(stamp):
        raise ValueError('as_of_open must be a timezone-aware M1 timestamp')
    stamp = stamp.tz_convert('UTC')
    if raw.empty or stamp != stamp.floor('min') or stamp < raw.index[-1] + ONE_MINUTE:
        raise ValueError('as_of_open must follow the last completed M1 bar')
    close = raw['close'].iloc[-1]
    marker = pd.DataFrame([[close, close, close, close, 0., 0., 0.]], index=[stamp], columns=list(FIELDS))
    target = portfolio_targets(pd.concat([raw, marker])).iloc[-1]
    return {'open_utc': stamp, 'net_target': float(target.net_target), 'gross_target': float(target.gross_target),
            'allocated_equity': equity, 'target_notional': float(target.net_target * equity)}


def _account_replay(bars, target, initial_equity, close_at_end):
    cfg = dict(ACCOUNT_CONFIG)
    if initial_equity is not None:
        cfg['initial_equity'] = float(initial_equity)
    limits = Limits(**ACCOUNT_LIMITS)
    market = market_inputs(bars, cfg)
    account = simulate_account(market, target, cfg, limits, close_at_end=close_at_end,
                               rebalance=FROZEN_PLAN['rebalance'])
    return account, market, cfg, limits


def replay(m1, *, split_times=(), initial_equity=None, close_at_end=False):
    """Replay the frozen research account; returns M1 targets, exposure, equity and costs."""
    bars, target, gross, _ = _signals(m1, split_times)
    account, _, _, _ = _account_replay(bars, target, initial_equity, close_at_end)
    return _replay_frame(bars.index, target, gross, account)


def _replay_frame(index, target, gross, account):
    return pd.DataFrame({'net_target': target, 'gross_target': gross, 'exposure': account.exposure,
                         'equity': account.equity, 'marked_equity': account.marked_equity,
                         'trading_cost': account.trading_cost, 'financing': account.financing,
                         'turnover': account.turnover}, index=index)


def edge_20261212T224317_b4aead2704(runtime):
    return runtime.signal_state('# Restricted Python strategy; interpreted by engine.signal.\nis_monday = weekday == 0\nin_day = hour <= 22\ntarget = where(and_(is_monday, in_day), 1, 0)', 60)


def edge_20261212T222804_e52602e6cf(runtime):
    return runtime.signal_state('# Restricted Python strategy; interpreted by engine.signal.\nclock = 60 * hour + minute\nconsecutive = and_(clock - lag(clock, 1) == 1, weekday == lag(weekday, 1))\ncontinuous = sum_(where(consecutive, 1, 0), 330) == 330\nrange_bar = and_(clock == 869, continuous)\nrange_high = sum_(where(range_bar, highest(high, 30), 0), 301)\nrange_low = sum_(where(range_bar, lowest(low, 30), 0), 301)\nrange_ready = sum_(where(range_bar, 1, 0), 301) == 1\nentry_window = and_(range_ready, and_(clock >= 870, clock < 1170))\noutside = where(entry_window, where(close > range_high, 1, where(close < range_low, -1, 0)), 0)\nfirst_break = where(sum_(abs(outside), 300) == 1, outside, 0)\nside = sum_(lag(first_break, 1), 300)\ntouch = where(entry_window, where(and_(side == 1, low <= range_high), 1, where(and_(side == -1, high >= range_low), -1, 0)), 0)\nvalid_touch = or_(and_(touch == 1, close >= range_low), and_(touch == -1, close <= range_high))\nentry = where(and_(continuous, and_(valid_touch, sum_(abs(touch), 300) == 1)), touch, 0)\nhold_window = and_(continuous, and_(clock >= 870, clock < 1199))\ntarget = where(hold_window, sign(sum_(entry, 330)), 0)', 1)


def edge_20261212T225232_efa75ba48a(runtime):
    return runtime.signal_state('# Restricted Python strategy; interpreted by engine.signal.\np = log(close)\nm = lag(sma(p, 1200), 1)\ns = lag(std(p, 1200), 1)\ntarget = where(p < m - 2 * s, 1, where(p > m + 2 * s, -1, 0))', 60)


def edge_c_311ecb591814b2585b54(runtime):
    return runtime.composite_state(json.loads('{"confirmation_minutes": 0, "operator": "or", "parent_families": ["20261212T222804_e52602e6cf", "20261212T225232_efa75ba48a"], "parents": ["20261212T222804_e52602e6cf", "20261212T225232_efa75ba48a"], "roles": ["primary", "secondary"], "semantics_version": 1, "signal_expiry_minutes": 0}'), [runtime.evaluate(edge_20261212T222804_e52602e6cf), runtime.evaluate(edge_20261212T225232_efa75ba48a)])


def edge_20261212T223902_78d7218518(runtime):
    return runtime.signal_state('# Restricted Python strategy; interpreted by engine.signal.\ntarget = where(weekday == 0, 1, where(weekday == 4, -1, 0))', 15)


def edge_20261212T224034_46f70f7b44(runtime):
    return runtime.signal_state('# Restricted Python strategy; interpreted by engine.signal.\ne1 = ema(close, 130)\ne2 = ema(e1, 130)\ne3 = ema(e2, 130)\nbase = 3 * e1 - 3 * e2 + e3\nf1 = ema(close, 65)\nf2 = ema(f1, 65)\nf3 = ema(f2, 65)\nfast = 3 * f1 - 3 * f2 + f3\nbw = 400 * std(close, 130) / max_(base, 0.000001)\ntarget = where(and_(close > fast, bw > lag(bw, 7)), 1, 0)', 60)


def edge_c_830ed796cce0001c87c1(runtime):
    return runtime.composite_state(json.loads('{"confirmation_minutes": 0, "operator": "or", "parent_families": ["20261212T223902_78d7218518", "20261212T224034_46f70f7b44"], "parents": ["20261212T223902_78d7218518", "20261212T224034_46f70f7b44"], "roles": ["primary", "secondary"], "semantics_version": 1, "signal_expiry_minutes": 0}'), [runtime.evaluate(edge_20261212T223902_78d7218518), runtime.evaluate(edge_20261212T224034_46f70f7b44)])


def edge_20261212T222114_af27cb6a2c(runtime):
    return runtime.signal_state('# Restricted Python strategy; interpreted by engine.signal.\nmacd = ema(close, 12) - ema(close, 26)\nhist = macd - ema(macd, 9)\nprev_hist = lag(hist, 1)\nrange_low = lowest(low, 14)\nprice_range = highest(high, 14) - range_low\nsafe_range = where(price_range > 0, price_range, 1)\nraw_k = where(price_range > 0, 100 * (close - range_low) / safe_range, 50)\nk = sma(raw_k, 3)\nprev_k = lag(k, 1)\nstoch_up = and_(k > 20, prev_k <= 20)\nstoch_down = and_(k < 80, prev_k >= 80)\nrecent_up = sum_(where(stoch_up, 1, 0), 4) > 0\nrecent_down = sum_(where(stoch_down, 1, 0), 4) > 0\nmidrange = and_(k > 20, k < 80)\nbuy = and_(and_(hist > 0, prev_hist <= 0), and_(midrange, recent_up))\nsell = and_(and_(hist < 0, prev_hist >= 0), and_(midrange, recent_down))\nentry = where(buy, 1, where(sell, -1, 0))\ntarget = sign(sum_(entry, 24))', 60)


def edge_c_b53d004c174deed9c58a(runtime):
    return runtime.composite_state(json.loads('{"confirmation_minutes": 0, "operator": "or", "parent_families": ["20261212T222114_af27cb6a2c", "20261212T222804_e52602e6cf"], "parents": ["20261212T222114_af27cb6a2c", "20261212T222804_e52602e6cf"], "roles": ["primary", "secondary"], "semantics_version": 1, "signal_expiry_minutes": 0}'), [runtime.evaluate(edge_20261212T222114_af27cb6a2c), runtime.evaluate(edge_20261212T222804_e52602e6cf)])


def edge_20261212T222224_a2840e59dd(runtime):
    return runtime.signal_state('# Restricted Python strategy; interpreted by engine.signal.\nclock = 60 * hour + minute\nprobe = and_(clock == 814, lag(clock, 4) == 810)\nday_change = or_(weekday != lag(weekday, 1), clock <= lag(clock, 1))\nsame_day = sum_(where(day_change, 1, 0), 389) == 0\nhas_range = sum_(where(probe, 1, 0), 390) == 1\nupper = sum_(where(probe, highest(high, 5), 0), 390)\nlower = sum_(where(probe, lowest(low, 5), 0), 390)\nactive = and_(clock > 814, clock < 1199)\neligible = and_(active, and_(same_day, has_range))\npriority = 2 * (1200 - clock)\nbreakout = where(eligible, where(close > upper, priority + 1, where(close < lower, priority, 0)), 0)\nfirst_break = highest(breakout, 390)\ntarget = where(and_(eligible, first_break > 0), 2 * (first_break % 2) - 1, 0)', 1)


def edge_20261212T224419_e16610edd3(runtime):
    return runtime.signal_state('# Restricted Python strategy; interpreted by engine.signal.\nret = close / lag(close, 24) - 1\nstreak = sign(ret) + sign(lag(ret, 24)) + sign(lag(ret, 48)) + sign(lag(ret, 72)) + sign(lag(ret, 96)) + sign(lag(ret, 120)) + sign(lag(ret, 144))\ntarget = where(streak == 7, -1, where(streak == -7, 1, 0))', 60)


def edge_20261212T222243_d878f263b6(runtime):
    return runtime.signal_state('# Restricted Python strategy; interpreted by engine.signal.\nclock_minute = hour * 60 + minute\nbar_end = clock_minute + 5\nbar_move = close - open\nlate_move = sum_(bar_move, 6)\nearly_move = lag(late_move, 6)\nfull_hour = and_(lag(clock_minute, 11) == 810, lag(weekday, 11) == weekday)\nentry = and_(bar_end == 870, full_hour)\ntrigger = and_(early_move + late_move > 0, late_move > early_move)\nsession_key = weekday + 1\nentry_signal = where(and_(entry, trigger), session_key, 0)\nactive = highest(entry_signal, 66) == session_key\nin_window = and_(bar_end > 869, bar_end < 1200)\ntarget = where(and_(in_window, active), 1, 0)', 5)


def edge_20261213T130153_e3866e0e9d(runtime):
    return combine_positions([runtime.evaluate(edge_20261212T224419_e16610edd3), runtime.evaluate(edge_20261212T222243_d878f263b6)], 'vote')


def edge_c_bf1c6b6c937a97e8c51b(runtime):
    return runtime.composite_state(json.loads('{"confirmation_minutes": 0, "operator": "or", "parent_families": ["20261212T222224_a2840e59dd", "20261213T130153_e3866e0e9d"], "parents": ["20261212T222224_a2840e59dd", "20261213T130153_e3866e0e9d"], "roles": ["primary", "secondary"], "semantics_version": 1, "signal_expiry_minutes": 0}'), [runtime.evaluate(edge_20261212T222224_a2840e59dd), runtime.evaluate(edge_20261213T130153_e3866e0e9d)])


EDGE_FUNCTIONS = {
    '20261212T224317_b4aead2704': edge_20261212T224317_b4aead2704,
    '20261212T222804_e52602e6cf': edge_20261212T222804_e52602e6cf,
    '20261212T225232_efa75ba48a': edge_20261212T225232_efa75ba48a,
    'c_311ecb591814b2585b54': edge_c_311ecb591814b2585b54,
    '20261212T223902_78d7218518': edge_20261212T223902_78d7218518,
    '20261212T224034_46f70f7b44': edge_20261212T224034_46f70f7b44,
    'c_830ed796cce0001c87c1': edge_c_830ed796cce0001c87c1,
    '20261212T222114_af27cb6a2c': edge_20261212T222114_af27cb6a2c,
    'c_b53d004c174deed9c58a': edge_c_b53d004c174deed9c58a,
    '20261212T222224_a2840e59dd': edge_20261212T222224_a2840e59dd,
    '20261213T130153_e3866e0e9d': edge_20261213T130153_e3866e0e9d,
    'c_bf1c6b6c937a97e8c51b': edge_c_bf1c6b6c937a97e8c51b
}


VERIFICATION = json.loads('{"passed": true, "periods": [{"period": "Development", "bars": 1002285, "bars_matched": 1002285, "match_pct": 100.0, "archived_sessions": 0, "archived_sessions_matched": 0, "archived_differences": [], "net_return_pct": 69.90096307718514, "max_drawdown_pct": -7.874926877044686}, {"period": "Validation", "bars": 409259, "bars_matched": 409259, "match_pct": 100.0, "archived_sessions": 0, "archived_sessions_matched": 0, "archived_differences": [], "net_return_pct": 9.09505228823393, "max_drawdown_pct": -6.987404864408841}, {"period": "Continuous through Validation", "bars": 1411544, "bars_matched": 1411544, "match_pct": 100.0, "archived_sessions": 1042, "archived_sessions_matched": 1042, "archived_differences": [], "net_return_pct": 85.35354450726815, "max_drawdown_pct": -7.874926877044686}], "archived_rtol": 1e-10, "archived_atol": 1e-07, "development_target_sha256": "a3ec5ec32c78ca62861f1e34dc3d75dfde3f7908d6d6a8b437d3017567f35c63"}')
