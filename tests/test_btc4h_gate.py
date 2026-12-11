"""BTC4H-GATE-01: per-side BTC 4h EMA200 slot gate (sleeve field side_gate='btc4h_ema200'), shared by engine + backtest.
Longs only when the last CLOSED BTC 4h close is above its 4h EMA200, shorts only below; fail closed when unknown.
Run:  python -m pytest -q tests/test_btc4h_gate.py"""
import os, sys
import numpy as np, pandas as pd, pytest
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from test_safety import mk_engine, SL                                    # noqa: E402  (no test_* names: not re-collected)
import backtest as B
import engine as E
import run_pack as RP
import strategies as S
import btc_gate as BG

GATE = 'btc4h_ema200'


def btc4h(n=900, seed=1, drift=None):
    t = pd.date_range('2025-01-01', periods=n, freq='4h')
    mu = drift if drift is not None else np.r_[np.full(n // 2, .002), np.full(n - n // 2, -.003)]
    c = 100 * np.exp(np.cumsum(mu + np.random.default_rng(seed).normal(0, .01, n)))
    return pd.DataFrame(dict(t=t, o=c, h=c * 1.01, l=c * .99, c=c, v=1.0))


# ------------------------------------------------------------------ 1) the shared gate function
def test_gate_matches_hand_computed_ema_and_uses_the_candle_that_just_closed():
    d = btc4h()
    g = BG.btc4h_side_gate(d)
    e = d.c.ewm(span=200, adjust=False).mean()
    ok = np.arange(len(d)) >= 199
    assert (g.long.values == ((d.c > e) & ok).values).all() and (g.short.values == ((d.c < e) & ok).values).all()
    assert not g.iloc[:199].any().any() and g.long.any() and g.short.any() and not (g.long & g.short).any()


def test_gate_has_no_lookahead():
    d = btc4h(seed=7)
    full = BG.btc4h_side_gate(d)
    for cut in (210, 450, 777):
        assert (BG.btc4h_side_gate(d.iloc[:cut]).values == full.iloc[:cut].values).all()


def test_gate_on_15m_reads_only_the_last_complete_4h_candle():
    d4 = btc4h(n=400, seed=3)
    rows = []
    for _, r in d4.iterrows():                                            # 16 x 15m candles per 4h candle, same 4h close
        for k in range(16):
            rows.append(dict(t=r.t + pd.Timedelta(minutes=15 * k), o=r.c, h=r.c, l=r.c, c=r.c if k == 15 else r.o, v=1.0))
    d15 = pd.DataFrame(rows)
    g4, g15 = BG.btc4h_side_gate(d4), BG.btc4h_side_gate(d15)
    for j in (220, 300, 399):                                             # last 15m bar of 4h candle j -> 4h row j
        assert tuple(g15.iloc[16 * j + 15]) == tuple(g4.iloc[j])
        assert tuple(g15.iloc[16 * j + 7]) == tuple(g4.iloc[j - 1])       # mid-candle: still the previous closed 4h
    short = d15.iloc[:-5]                                                 # the last 4h bucket is incomplete -> not used
    assert tuple(BG.btc4h_side_gate(short).iloc[-1]) == tuple(g4.iloc[-2])


def test_close_equal_to_ema_is_neither_side():
    d = btc4h(n=300, drift=np.zeros(300)); d[['o', 'h', 'l', 'c']] = 100.0     # flat: close == EMA exactly
    assert not BG.btc4h_side_gate(d).any().any()


def test_gapped_4h_bucket_is_not_counted_as_closed():
    d4 = btc4h(n=300, seed=4, drift=np.full(300, .002))                  # uptrend: long without bucket j
    d15 = pd.DataFrame([dict(t=r.t + pd.Timedelta(minutes=15 * k), o=r.c, h=r.c, l=r.c, c=r.c, v=1.0)
                        for _, r in d4.iterrows() for k in range(16)])
    j = 290
    gap = d15.drop(index=16 * j + 3).reset_index(drop=True)              # one 15m candle missing inside 4h bucket j
    gap.loc[16 * j + 14, 'c'] = 0.01                                     # its close would flip the gate if counted
    want = BG.btc4h_side_gate(d4.drop(index=j).reset_index(drop=True)).iloc[j - 1]   # bucket j skipped entirely
    got = BG.btc4h_side_gate(gap).iloc[16 * j + 14]                        # last 15m row of bucket j (one row shifted)
    assert tuple(got) == tuple(want) and want['long']
    full = BG.btc4h_side_gate(d15).iloc[16 * j + 15]
    assert tuple(full) == tuple(BG.btc4h_side_gate(d4).iloc[j])


def test_gate_edge_inputs():
    assert len(BG.btc4h_side_gate(btc4h().iloc[:0])) == 0
    assert not BG.btc4h_side_gate(btc4h(n=150)).any().any()               # < 200 closed 4h candles: both sides off
    d = btc4h(n=300); d['t'] = pd.date_range('2025-01-01', periods=300, freq='1D')
    with pytest.raises(ValueError, match='4h or finer'): BG.btc4h_side_gate(d)


# ------------------------------------------------------------------ 2) live engine entry gate
def test_engine_blocks_the_wrong_side_and_leaves_ungated_slots_alone():
    e, _ = mk_engine()
    calls = []
    e.btc4h_gate_now = lambda: calls.append(1) or dict(long=False, short=True)
    sl = dict(SL, side_gate=GATE)
    assert e.entry_block(sl, 'BTCUSDT', 'LONG').startswith('BTC 4h gate: longs off')
    assert e.entry_block(SL, 'BTCUSDT', 'LONG') is None and len(calls) == 1   # no side_gate -> never consulted
    e.btc4h_gate_now = lambda: dict(long=True, short=False)
    assert e.entry_block(sl, 'BTCUSDT', 'LONG') is None
    e.btc4h_gate_now = lambda: dict(long=False, short=False)
    assert 'not yet ranked' in e.entry_block(sl, 'BTCUSDT', 'LONG')


def test_engine_gate_fails_closed():
    e, _ = mk_engine()
    def boom(): raise RuntimeError('no candles')
    e.btc4h_gate_now = boom
    assert e.entry_block(dict(SL, side_gate=GATE), 'BTCUSDT', 'LONG') == 'BTC 4h gate unknown (no candles)'
    e.btc4h_gate_now = lambda: dict(long=True, short=True)
    assert 'unknown side gate' in e.entry_block(dict(SL, side_gate='daily_ema'), 'BTCUSDT', 'LONG')


def test_engine_short_side_uses_the_short_flag():
    e, _ = mk_engine()
    if e.entry_block(SL, 'BTCUSDT', 'SHORT') is not None: pytest.skip('fake account has no hedge mode')
    e.btc4h_gate_now = lambda: dict(long=True, short=False)
    assert e.entry_block(dict(SL, side_gate=GATE), 'BTCUSDT', 'SHORT').startswith('BTC 4h gate: shorts off')
    e.btc4h_gate_now = lambda: dict(long=False, short=True)
    assert e.entry_block(dict(SL, side_gate=GATE), 'BTCUSDT', 'SHORT') is None


def clock_after(monkeypatch, d, extra_s=1):
    """Engine wall clock: just after the close of d's last 4h candle (so it IS the last closed candle)."""
    now = (pd.Timestamp(d.t.iloc[-1]) + pd.Timedelta(hours=4)).timestamp() + extra_s
    monkeypatch.setattr(E.time, 'time', lambda: now)


def test_engine_gate_now_reads_last_closed_candle_and_caches(monkeypatch):
    e, _ = mk_engine()
    d = btc4h(n=600, drift=np.full(600, .002))                            # steady uptrend: long on ...
    d.loc[len(d) - 1, ['o', 'h', 'l', 'c']] = 1.0                         # ... until the LAST closed candle crashes
    n = []
    e.candles = lambda s, tf: (n.append((s, tf)), d)[1]
    clock_after(monkeypatch, d)
    assert e.btc4h_gate_now() == dict(long=False, short=True)              # reads the last closed candle, not the one before
    assert n == [('BTCUSDT', '4h')]
    assert e.btc4h_gate_now() is e.btc4h_gate_now()                       # same closed candle -> cached dict
    d2 = btc4h(n=601, drift=np.full(601, .002))                           # a new 4h candle closes (recovered) -> recomputed
    e.candles = lambda s, tf: d2
    clock_after(monkeypatch, d2)
    assert e.btc4h_gate_now() == dict(long=True, short=False)
    e.candles = lambda s, tf: d2.iloc[:0]
    e._g4 = None
    with pytest.raises(ValueError): e.btc4h_gate_now()


def test_engine_gate_refuses_stale_btc_candles_and_does_not_cache_them(monkeypatch):
    e, _ = mk_engine()
    d = btc4h(n=600, drift=np.full(600, .002))                            # uptrend: long would be open
    e.candles = lambda s, tf: d
    clock_after(monkeypatch, d, extra_s=3 * 14400 + 5)                    # wall clock 3 closed candles past the data
    with pytest.raises(ValueError, match='not current'): e.btc4h_gate_now()
    assert e._g4 is None                                                  # nothing cached from the stale frame
    assert e.entry_block(dict(SL, side_gate=GATE), 'BTCUSDT', 'LONG').startswith('BTC 4h gate unknown (BTC 4h candles not current')
    clock_after(monkeypatch, d.iloc[:-1])                                 # data AHEAD of the clock: refused as well
    with pytest.raises(ValueError, match='not current'): e.btc4h_gate_now()
    clock_after(monkeypatch, d)
    assert e.btc4h_gate_now() == dict(long=True, short=False)


# ------------------------------------------------------------------ 3) backtest parity with signal masking
def book_with_signals(seed=5, n=900):
    d = btc4h(n=n, seed=seed)
    x = d.copy(); x[['o', 'h', 'l', 'c']] *= 0.5
    bk = B.Book({'BTCUSDT': d, 'XUSDT': x})
    r = np.random.default_rng(seed)
    le = r.random(len(d)) < .03; se = ~le & (r.random(len(d)) < .03); z = np.zeros(len(d), bool)
    bk._sig[('ema_mom', 'XUSDT', 'None')] = dict(le=le, se=se, lx=z.copy(), sx=z.copy())
    g = BG.btc4h_side_gate(d)
    bk._sig[('ema_mom', 'XUSDT', str({'_tag': 'm'}))] = dict(le=le & g.long.values, se=se & g.short.values, lx=z.copy(), sx=z.copy())
    return bk


def run(bk, **extra):
    sl = [dict(key='ema_mom', share=1.0, risk=.01, max_pos=1, symbols=['XUSDT'], sides='both', mgmt={}, **extra)]
    return B.run(bk, sl, start=1000, warmup=30, fund_per_bar=0)


@pytest.mark.parametrize('seed', [5, 11])
def test_backtest_side_gate_equals_masking_the_signals(seed):
    bk = book_with_signals(seed)
    raw, _ = run(bk)
    gated, cg = run(bk, side_gate=GATE)
    masked, cm = run(bk, params={'_tag': 'm'})
    cols = ['sym', 'side', 'i_in', 'i_out', 'pnl']
    assert len(gated) and not gated[cols].reset_index(drop=True).equals(raw[cols].reset_index(drop=True))   # the gate bites
    assert gated[cols].reset_index(drop=True).equals(masked[cols].reset_index(drop=True)) and cg.equals(cm)
    g = BG.btc4h_side_gate(bk.d['BTCUSDT'])
    for _, t in gated.iterrows():                                         # every entry was on the allowed side
        sig_i = int(t.i_in) - 1 if int(t.i_in) > 0 else 0
        assert (g.long.values if t.side == 1 else g.short.values)[sig_i] or (g.long.values if t.side == 1 else g.short.values)[int(t.i_in)]


def test_backtest_trailing_entry_is_regated_when_it_fires(monkeypatch):
    bk = book_with_signals(5)
    sig = bk._sig[('ema_mom', 'XUSDT', 'None')]
    T = pd.to_datetime(pd.Series(bk.t)).reset_index(drop=True)
    on_l, on_s = set(T[sig['le']]), set(T[sig['se']])                     # gate open at the CLOSE of signal bars ...
    off = set(T[np.roll(sig['le'] | sig['se'], 1)])                       # ... and shut at the close of the bar after
    def flip(table, t, step):                                             # keyed by time: also right for the bar-open clock
        t = pd.to_datetime(pd.Series(t)).reset_index(drop=True)
        return pd.DataFrame({'long': [x in on_l and x not in off for x in t], 'short': [x in on_s and x not in off for x in t]})
    monkeypatch.setattr(BG, 'align', flip)
    g = flip(BG.gate_table(bk.btc_raw), bk.t, pd.Timedelta(hours=4))
    ok = lambda t: bool((g.long.values if t.side == 1 else g.short.values)[int(t.i_in) - 1])   # last closed candle at the fire
    te = {'trail_entry': {'dev_atr': 1.0, 'max_bars': 8}}
    ungated, _ = run(bk, **te)
    gated, _ = run(bk, side_gate=GATE, **te)
    assert any(not ok(t) for _, t in ungated.iterrows())                  # some fires land after the gate shut ...
    assert len(gated) and all(ok(t) for _, t in gated.iterrows())         # ... and the gated run never takes them


def test_invalid_closes_never_count_towards_warmup():
    d = btc4h(n=260, drift=np.full(260, .002))                            # uptrend: long from candle 199 when all valid
    assert BG.btc4h_side_gate(d).long.iloc[199]
    for bad in (np.nan, np.inf, 0.0, -5.0):
        x = d.copy(); x.loc[50, 'c'] = bad
        g = BG.btc4h_side_gate(x)
        assert not g.iloc[:200].any().any() and g.long.iloc[200]           # 200 VALID closes first needed at row 200
        assert not g.iloc[50:52].any().any()
    x = d.copy(); x['c'] = x['c'].astype(object); x.loc[60, 'c'] = 'oops'   # non-numeric -> invalid, never an error
    assert not BG.btc4h_side_gate(x).iloc[:200].any().any()


def test_backtest_requires_real_btc_for_a_gated_run():
    d = btc4h(n=400, seed=2)
    bk = B.Book({'ETHUSDT': d.copy(), 'XUSDT': d.copy()})                  # no BTC: the first coin must NOT stand in
    z = np.zeros(len(d), bool); le = z.copy(); le[300] = True
    bk._sig[('ema_mom', 'XUSDT', 'None')] = dict(le=le, se=z.copy(), lx=z.copy(), sx=z.copy())
    with pytest.raises(ValueError, match='BTCUSDT'): run(bk, side_gate=GATE)
    assert len(run(bk)[0]) == 1                                           # ungated runs keep working without BTC
    sl = [dict(key='ema_mom', share=1.0, risk=.01, max_pos=1, symbols=['XUSDT'], sides='both', mgmt={}, side_gate=GATE)]
    with pytest.raises(ValueError, match='BTCUSDT'):                      # an outside series cannot vouch for a BTC-less book
        B.run(bk, sl, start=1000, warmup=30, fund_per_bar=0, btc4h=d)
    bk2 = B.Book({'BTCUSDT': d.copy(), 'XUSDT': d.copy()})
    bk2._sig[('ema_mom', 'XUSDT', 'None')] = bk._sig[('ema_mom', 'XUSDT', 'None')]
    with pytest.raises(ValueError, match='BTCUSDT'):                      # an empty BTC history is no history
        B.run(bk2, sl, start=1000, warmup=30, fund_per_bar=0, btc4h=d.iloc[:0])


def test_altcoin_gap_never_changes_a_btc_decision():
    d = btc4h(n=700, seed=9)
    x = d.copy(); x[['o', 'h', 'l', 'c']] *= 0.5
    x = x.drop(index=[100, 101]).reset_index(drop=True)                   # XUSDT misses two candles (inside warmup)
    bk = B.Book({'BTCUSDT': d, 'XUSDT': x})
    assert len(bk.t) == len(d) - 2 and bk.gaps
    want = BG.btc4h_side_gate(d).set_index(d.t).loc[pd.to_datetime(bk.t).values]     # BTC-only history, then aligned
    got = BG.align(BG.gate_table(bk.btc_raw), bk.t, pd.Timedelta(hours=4))
    assert (got.values == want.values).all()
    naive = BG.btc4h_side_gate(bk.d['BTCUSDT'])                           # the old way: EMA over the intersected book
    assert not (naive.values == want.values).all()                       # differs -> the old way was wrong
    r = np.random.default_rng(9); n = len(bk.t)
    le = r.random(n) < .03; se = ~le & (r.random(n) < .03); z = np.zeros(n, bool)
    bk._sig[('ema_mom', 'XUSDT', 'None')] = dict(le=le, se=se, lx=z.copy(), sx=z.copy())
    bk._sig[('ema_mom', 'XUSDT', str({'_tag': 'm'}))] = dict(le=le & want.long.values, se=se & want.short.values, lx=z.copy(), sx=z.copy())
    a, ca = run(bk, side_gate=GATE); m, cm = run(bk, params={'_tag': 'm'})
    cols = ['sym', 'side', 'i_in', 'i_out', 'pnl']
    assert len(a) and a[cols].reset_index(drop=True).equals(m[cols].reset_index(drop=True)) and ca.equals(cm)


def test_longer_btc_history_warms_the_gate_from_the_first_bar():
    full = btc4h(n=900, drift=np.full(900, .002))
    bk = B.Book({'BTCUSDT': full.iloc[600:].reset_index(drop=True), 'XUSDT': full.iloc[600:].reset_index(drop=True)})
    z = np.zeros(300, bool); le = z.copy(); le[40] = True                 # signal at book bar 40 (< 200 bars of book history)
    bk._sig[('ema_mom', 'XUSDT', 'None')] = dict(le=le, se=z.copy(), lx=z.copy(), sx=z.copy())
    assert len(run(bk, side_gate=GATE)[0]) == 0                           # book-only history: gate still warming up
    sl = [dict(key='ema_mom', share=1.0, risk=.01, max_pos=1, symbols=['XUSDT'], sides='both', mgmt={}, side_gate=GATE)]
    tr, _ = B.run(bk, sl, start=1000, warmup=30, fund_per_bar=0, btc4h=full)
    assert len(tr) == 1                                                   # independent longer history: warm, long open


def test_btc_gate_source_is_part_of_the_cohort_code_identity(tmp_path):
    assert 'btc_gate.py' in E.Engine.COHORT_CODE
    here = os.path.dirname(os.path.abspath(E.__file__))
    for f in E.Engine.COHORT_CODE:
        with open(os.path.join(here, f), 'rb') as a, open(tmp_path / f, 'wb') as b: b.write(a.read())
    paths = [str(tmp_path / f) for f in E.Engine.COHORT_CODE]
    before = RP.code_sha(paths)
    with open(tmp_path / 'btc_gate.py', 'ab') as f: f.write(b'\n# changed\n')
    assert RP.code_sha(paths) != before


def test_backtest_rejects_unknown_side_gate():
    with pytest.raises(ValueError, match='side_gate'): run(book_with_signals(), side_gate='daily_ema')


# ------------------------------------------------------------------ 4) slot validation
def test_validate_sleeve_accepts_only_known_side_gates():
    app = pytest.importorskip('app')
    base = dict(key='ema_st', share=.2, risk=.004, max_pos=2, symbols='core8')
    assert app.validate_sleeve(dict(base, side_gate=GATE), 0)['side_gate'] == GATE
    assert 'side_gate' not in app.validate_sleeve(dict(base), 0)
    assert 'side_gate' not in app.validate_sleeve(dict(base, side_gate=''), 0)
    with pytest.raises(ValueError, match='side gate'): app.validate_sleeve(dict(base, side_gate='daily'), 0)


# ------------------------------------------------------------------ Codex r2 regressions
def test_engine_gate_refuses_an_invalid_newest_close_and_never_borrows_the_previous_one(monkeypatch):
    e, _ = mk_engine()
    d = btc4h(n=600, drift=np.full(600, .002))                            # uptrend: the previous candle says long
    for bad in (np.nan, np.inf, 0.0, -1.0):
        x = d.copy(); x.loc[len(x) - 1, 'c'] = bad                        # timestamp is current, close is not valid
        e.candles = lambda s, tf, x=x: x
        e._g4 = None
        clock_after(monkeypatch, x)
        with pytest.raises(ValueError, match='newest close invalid'): e.btc4h_gate_now()
        assert e._g4 is None                                              # nothing cached
        assert e.entry_block(dict(SL, side_gate=GATE), 'BTCUSDT', 'LONG').startswith('BTC 4h gate unknown (BTC 4h newest close invalid')
    x = d.copy(); x['c'] = np.nan                                         # no valid close at all -> same clear refusal
    e.candles = lambda s, tf: x
    with pytest.raises(ValueError, match='newest close invalid'): e.btc4h_gate_now()
    e.candles = lambda s, tf: d
    assert e.btc4h_gate_now() == dict(long=True, short=False)              # a valid newest close works again


def test_trailing_fire_after_an_altcoin_gap_reads_btc_at_the_fire_bar_open():
    n = 700
    d = btc4h(n=n, drift=np.full(n, .002))                                # uptrend: long ...
    d.loc[500, ['o', 'h', 'l', 'c']] = 1.0                                # ... BTC 4h candle 500 crashes -> short at its close
    g = BG.btc4h_side_gate(d)
    assert g.long.iloc[499] and g.short.iloc[500] and not g.long.iloc[500]
    x = pd.DataFrame(dict(t=d.t, o=50.0, h=50.5, l=49.5, c=50.0, v=1.0))
    x.loc[501, ['o', 'h', 'l', 'c']] = [50.0, 56.0, 50.0, 55.0]            # rebound in the candle AFTER the missing one
    x = x.drop(index=[500]).reset_index(drop=True)                        # XUSDT misses candle 500 (the BTC flip)
    bk = B.Book({'BTCUSDT': d, 'XUSDT': x})
    assert len(bk.t) == n - 1 and pd.Timestamp(bk.t[500]) == d.t[501]
    z = np.zeros(n - 1, bool); le = z.copy(); le[499] = True               # long signal at candle 499 close (gate long)
    lx = z.copy(); lx[520] = True                                          # exit later, so the trade closes and is listed
    bk._sig[('ema_mom', 'XUSDT', 'None')] = dict(le=le, se=z.copy(), lx=lx, sx=z.copy())
    te = {'trail_entry': {'dev_atr': 1.0, 'max_bars': 8}}
    ungated, _ = run(bk, **te)
    assert list(ungated.i_in) == [500]                                    # the trailing entry fires in book bar 500 ...
    gated, _ = run(bk, side_gate=GATE, **te)
    assert len(gated) == 0                                                # ... after BTC turned short: the gate blocks it


def test_btc4h_gate_refusals_get_their_own_audit_codes():
    """Merge-train full run (11 Dec): the three entry_block gate texts fell into trade_audit other/other."""
    import trade_audit as TA
    assert TA.reason_code('BTC 4h gate unknown (BTC 4h newest close invalid)') == ('regime', 'btc4h_gate_unknown')
    assert TA.reason_code('BTC 4h gate: longs off (BTC below 4h EMA200)') == ('regime', 'btc4h_gate')
    assert TA.reason_code('unknown side gate foo (fail closed)') == ('config', 'side_gate_unknown')
