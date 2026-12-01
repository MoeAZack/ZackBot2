"""BTC4H-GATE-01: per-side BTC 4h EMA200 slot gate, shared by the live engine (Engine.entry_block via
Engine.btc4h_gate_now) and the backtester (backtest.run). Kept out of strategies.py so the frozen strategy-logic bytes
(research identities, causal pins) stay unchanged.

The gate is computed from BTC's OWN candle history (gate_table) and only then aligned to a decision clock (align), so a
gap in another coin can never change a BTC decision. Invalid closes (NaN, inf, <= 0) are dropped and never count
towards the warmup; on a timeframe finer than 4h a 4h bucket counts only when every candle in it is valid."""
import numpy as np
import pandas as pd

from strategies import ema

SIDE_GATES = ('btc4h_ema200',)
H4 = pd.Timedelta(hours=4)
EMPTY = pd.DataFrame(dict(avail=pd.Series([], dtype='datetime64[ns]'), long=pd.Series([], dtype=bool),
                          short=pd.Series([], dtype=bool)))


def _step(t):
    s = t.diff().median() if len(t) > 1 else H4
    return s if pd.notna(s) and s > pd.Timedelta(0) else H4


def gate_table(d, n=200):
    """Per closed BTC 4h candle: DataFrame(avail, long, short). avail = the 4h candle's close time (the first moment its
    decision may be used). long = its close > 4h EMA(n) of closes, short = below; both False until n VALID closed 4h
    candles exist. d: BTC candles t,c (4h or finer), BTC only - never an aligned multi-coin book."""
    if len(d) == 0: return EMPTY.copy()
    x = pd.DataFrame({'t': pd.to_datetime(d['t']), 'c': pd.to_numeric(pd.Series(np.asarray(d['c'])), errors='coerce').values})
    x = x.drop_duplicates('t').sort_values('t').reset_index(drop=True)
    step = _step(x.t)
    if step > H4: raise ValueError('btc4h_side_gate needs 4h or finer BTC candles')
    x.loc[~(np.isfinite(x.c) & (x.c > 0)), 'c'] = np.nan        # invalid close: not a candle
    c = pd.Series(x.c.values, index=x.t)
    if step < H4:
        need = int(round(H4 / step))
        c4 = c.resample('4h').last()[c.resample('4h').count() == need]     # complete AND all-valid buckets only
    else:
        c4 = c
    c4 = c4.dropna()
    if not len(c4): return EMPTY.copy()
    e = ema(c4, n)
    ok = np.arange(len(c4)) >= n - 1
    return pd.DataFrame({'avail': (pd.to_datetime(c4.index) + H4).astype('datetime64[ns]'),
                         'long': (c4.values > e.values) & ok, 'short': (c4.values < e.values) & ok}).reset_index(drop=True)


def align(table, t, step):
    """Decision at each clock row (t = candle open times, step = the clock's candle length): the newest gate row whose
    4h candle had closed by that row's close. Rows before any decision are False on both sides."""
    t = pd.to_datetime(pd.Series(t)).reset_index(drop=True)
    if not len(t): return pd.DataFrame(dict(long=[], short=[]), dtype=bool)
    left = pd.DataFrame({'ct': (t + step).astype('datetime64[ns]'), 'row': np.arange(len(t))})
    r = table.sort_values('avail').astype({'avail': 'datetime64[ns]'})
    out = pd.merge_asof(left, r, left_on='ct', right_on='avail', direction='backward').sort_values('row')
    return pd.DataFrame({x: out[x].fillna(False).astype(bool).values for x in ('long', 'short')})


def btc4h_side_gate(d, n=200):
    """BTC4H-GATE-01: per-side BTC trend gate for every candle of d (BTC t,o,h,l,c,v; 4h or finer). At each candle's close
    it reads the last CLOSED valid 4h candle only (no lookahead):
      long  = that 4h close is above the 4h EMA(n) of closes
      short = that 4h close is below it
    Returns DataFrame(long, short) aligned to d's rows."""
    t = pd.to_datetime(d['t']).reset_index(drop=True)
    if not len(t): return pd.DataFrame(dict(long=[], short=[]), dtype=bool)
    return align(gate_table(d, n), t, _step(t))
