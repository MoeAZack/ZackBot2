"""BTC4H-GATE-01: per-side BTC 4h EMA200 slot gate, shared by the live engine (Engine.entry_block via
Engine.btc4h_gate_now) and the backtester (backtest.run). Kept out of strategies.py so the frozen strategy-logic bytes
(research identities, causal pins) stay unchanged."""
import numpy as np
import pandas as pd

from strategies import ema

SIDE_GATES = ('btc4h_ema200',)


def btc4h_side_gate(d, n=200):
    """BTC4H-GATE-01: per-side BTC trend gate for every candle of d (BTC t,o,h,l,c,v; 4h or finer), shared by the live
    engine and the backtester. At each candle's close it reads the last CLOSED 4h candle only (no lookahead):
      long  = that 4h close is above the 4h EMA(n) of closes
      short = that 4h close is below it
    Both are False until n closed 4h candles exist, and on a finer timeframe a 4h bucket counts only when complete.
    Returns DataFrame(long, short) aligned to d's rows."""
    t = pd.to_datetime(d['t']).reset_index(drop=True)
    k = len(t)
    if k == 0: return pd.DataFrame(dict(long=[], short=[]), dtype=bool)
    step = t.diff().median() if k > 1 else pd.Timedelta(hours=4)
    step = step if pd.notna(step) and step > pd.Timedelta(0) else pd.Timedelta(hours=4)
    if step > pd.Timedelta(hours=4): raise ValueError('btc4h_side_gate needs 4h or finer BTC candles')
    c = pd.Series(np.asarray(d['c'], float), index=t)
    if step < pd.Timedelta(hours=4):
        need = int(round(pd.Timedelta(hours=4) / step))
        cnt = c.resample('4h').count()
        c4 = c.resample('4h').last()[cnt == need].dropna()
    else:
        c4 = c
    e = ema(c4, n)
    ok = np.arange(len(c4)) >= n - 1
    r = pd.DataFrame({'avail': (pd.to_datetime(c4.index) + pd.Timedelta(hours=4)).astype('datetime64[ns]'),
                      'long': (c4.values > e.values) & ok, 'short': (c4.values < e.values) & ok})
    left = pd.DataFrame({'ct': (t + step).astype('datetime64[ns]'), 'row': np.arange(k)})
    out = pd.merge_asof(left, r.sort_values('avail'), left_on='ct', right_on='avail', direction='backward').sort_values('row')
    return pd.DataFrame({x: out[x].fillna(False).astype(bool).values for x in ('long', 'short')})
