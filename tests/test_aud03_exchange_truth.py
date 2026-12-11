"""AUD-03a (historical audit C03, success-path fill truth): what Binance REPORTS executed is booked, never the request.
Before: an entry answered EXPIRED with executedQty 0 became a full lot with a stop on a position that does not exist; a close
or add booked the requested quantity whatever executed, and close_lot forgot the lot (cancelling its stop) after a partial
close; a pending order was resolved only from the position size, never from the order's own record."""
import pytest
import test_safety as TS
from test_safety import mk_engine, opened, ambiguous_once, SL, SG

E, BC = TS.E, TS.BC


def answer(e, which, status, frac=1.0, cid='zbT'):
    """The next trade.<which> calls answer with `status` and execute frac of the request on the 'exchange'."""
    def f(s, ps, q):
        q = float(q); ex = round(int(q * frac / 0.001 + 1e-9) * 0.001, 3)
        e.trade.pos[(s, ps)] = e.trade.pos.get((s, ps), 0) + (ex if which == 'open' else -ex)
        e.trade.calls.append(which)
        return {'status': status, 'executedQty': str(ex), 'avgPrice': str(e.trade.mark[s]) if ex else '0', 'clientOrderId': cid}
    setattr(e.trade, which, f)


def stop_qty(e, lot):
    return e.trade.stops[lot['stop_id']][2]


# ---------------------------------------------------------------- entries
@pytest.mark.parametrize('status', ['EXPIRED', 'CANCELED'])
def test_entry_with_nothing_executed_opens_no_trade(status):
    e, _ = mk_engine(); answer(e, 'open', status, frac=0.0)
    assert not e.open_lot(SL, 'BTCUSDT', 'LONG', SG, None, e.equity())
    assert e.state['lots'] == {} and e.trade.stops == {} and e.last_skip == 'entry order not filled'
    assert e.trade.pos.get(('BTCUSDT', 'LONG'), 0) == 0


def test_entry_partly_executed_books_the_executed_size_and_protects_exactly_that():
    e, _ = mk_engine(); answer(e, 'open', 'EXPIRED', frac=0.5)
    assert e.open_lot(SL, 'BTCUSDT', 'LONG', SG, None, e.equity())
    lot = next(iter(e.state['lots'].values()))
    assert lot['qty'] == pytest.approx(e.trade.pos[('BTCUSDT', 'LONG')]) and stop_qty(e, lot) == pytest.approx(lot['qty'])


def test_entry_answered_not_final_is_unconfirmed_not_a_trade():
    e, _ = mk_engine(); answer(e, 'open', 'NEW', frac=0.0)
    assert not e.open_lot(SL, 'BTCUSDT', 'LONG', SG, None, e.equity())
    assert e.state['lots'] == {} and e.last_skip == 'entry order unconfirmed'


# ---------------------------------------------------------------- closes
def test_close_lot_with_nothing_executed_keeps_the_lot_and_its_stop():
    e, _ = mk_engine(); k = opened(e); lot = e.state['lots'][k]; q, sid = lot['qty'], lot['stop_id']
    answer(e, 'close', 'EXPIRED', frac=0.0)
    with pytest.raises(E.UnfilledOrder): e.close_lot(k, 'exit_signal', 100.0)
    assert e.state['lots'][k]['qty'] == q and lot['stop_id'] == sid and sid in e.trade.stops and e.history == []


def test_close_lot_partly_executed_keeps_the_rest_as_a_protected_lot():
    e, _ = mk_engine(); k = opened(e); lot = e.state['lots'][k]; q = lot['qty']
    answer(e, 'close', 'EXPIRED', frac=0.5)
    with pytest.raises(E.PartialClose): e.close_lot(k, 'exit_signal', 100.0)
    left = e.trade.pos[('BTCUSDT', 'LONG')]
    assert 0 < left < q and e.state['lots'][k]['qty'] == pytest.approx(left)
    assert stop_qty(e, lot) == pytest.approx(left), 'the stop was resized to what is left, not cancelled'
    assert e.history == [], 'nothing is recorded as closed'


def test_tp1_with_nothing_executed_stays_open():
    e, _ = mk_engine(); sl = dict(SL, mgmt={'stop_atr': 2.5, 'tp1_r': 0.5, 'tp1_frac': 0.5}); e.S['SLEEVES'] = [sl]
    assert e.open_lot(sl, 'BTCUSDT', 'LONG', SG, None, e.equity())
    lot = next(iter(e.state['lots'].values())); q = lot['qty']
    answer(e, 'close', 'EXPIRED', frac=0.0)
    e.trade.mark['BTCUSDT'] = 110.0; e.manage(e.trade.marks())
    assert lot['tp1'] is False and lot['qty'] == q
    assert any('nothing executed' in str(i) for i in e.health['incidents'].values())


def test_tp1_partly_executed_books_only_the_executed_part():
    e, _ = mk_engine(); sl = dict(SL, mgmt={'stop_atr': 2.5, 'tp1_r': 0.5, 'tp1_frac': 0.5}); e.S['SLEEVES'] = [sl]
    assert e.open_lot(sl, 'BTCUSDT', 'LONG', SG, None, e.equity())
    lot = next(iter(e.state['lots'].values()))
    answer(e, 'close', 'EXPIRED', frac=0.5)                              # half of the half
    e.trade.mark['BTCUSDT'] = 110.0; e.manage(e.trade.marks())
    assert lot['qty'] == pytest.approx(e.trade.pos[('BTCUSDT', 'LONG')]) and stop_qty(e, lot) == pytest.approx(lot['qty'])


# ---------------------------------------------------------------- adds
def _pyramid(e):
    sl = dict(SL, mgmt={'stop_atr': 2.5, 'pyramid': {'n': 1, 'step_r': 0.5, 'frac': 0.5}}); e.S['SLEEVES'] = [sl]
    assert e.open_lot(sl, 'BTCUSDT', 'LONG', SG, None, e.equity())
    return next(iter(e.state['lots'].values()))


def test_add_with_nothing_executed_changes_nothing_and_cools_down():
    e, _ = mk_engine(); lot = _pyramid(e); q = lot['qty']
    answer(e, 'open', 'EXPIRED', frac=0.0)
    e.trade.mark['BTCUSDT'] = 110.0; e.manage(e.trade.marks())
    assert lot['qty'] == q and lot['adds'] == 0 and lot.get('add_retry_at')


def test_add_partly_executed_books_the_executed_size():
    e, _ = mk_engine(); lot = _pyramid(e)
    answer(e, 'open', 'EXPIRED', frac=0.5)
    e.trade.mark['BTCUSDT'] = 110.0; e.manage(e.trade.marks())
    assert lot['adds'] == 1 and lot['qty'] == pytest.approx(e.trade.pos[('BTCUSDT', 'LONG')])
    assert stop_qty(e, lot) == pytest.approx(lot['qty'])


# ---------------------------------------------------------------- pending orders: the order's own record decides
def _record(e, status, executed):
    e.trade.get_order = lambda s, cid: {'status': status, 'executedQty': str(executed), 'clientOrderId': cid}


def test_close_answered_not_final_is_pending_and_resolved_from_its_order_record():
    e, _ = mk_engine(); k = opened(e); lot = e.state['lots'][k]; q = lot['qty']
    answer(e, 'close', 'NEW', frac=0.5)
    with pytest.raises(BC.AmbiguousOrder): e.close_lot(k, 'exit_signal', 100.0)
    assert lot['pending']['cid'] == 'zbT'
    _record(e, 'EXPIRED', round(q - e.trade.pos[('BTCUSDT', 'LONG')], 3))
    e.reconcile(500)
    assert 'pending' not in lot and lot['qty'] == pytest.approx(e.trade.pos[('BTCUSDT', 'LONG')]) and k in e.state['lots']


def test_pending_close_that_never_executed_books_nothing_even_if_the_position_moved():
    """ENG-B03: a 1-step lot's lost close; the position also changed for another reason. The order record (CANCELED, 0)
    decides: nothing is booked and the pending mark clears - the position size alone would have booked a close."""
    e, _ = mk_engine(); k = opened(e); lot = e.state['lots'][k]; q = lot['qty']
    ambiguous_once(e, 'close', fill=False)
    with pytest.raises(BC.AmbiguousOrder): e.close_lot(k, 'exit_signal', 100.0)
    assert lot['pending']['cid'] == 'zbtest'
    e.trade.pos[('BTCUSDT', 'LONG')] = 0.0                                  # e.g. its stop filled at the same moment
    _record(e, 'CANCELED', 0)
    e._resolve_pending(k, 0.0, q, 1e-9)
    assert 'pending' not in lot and lot['qty'] == q and e.history == [], 'the stop-out is booked by reconcile, not as this exit'


def test_pending_add_partly_executed_is_booked_from_its_record():
    e, _ = mk_engine(); k = opened(e); lot = e.state['lots'][k]; q0 = lot['qty']
    ambiguous_once(e, 'open', fill=False)
    with pytest.raises(BC.AmbiguousOrder): e._add_qty(lot, q0, 100.0, 'pyramid_add')
    e.trade.pos[('BTCUSDT', 'LONG')] = q0 + 0.05
    _record(e, 'EXPIRED', 0.05)
    e.reconcile(500)
    assert 'pending' not in lot and lot['qty'] == pytest.approx(q0 + 0.05)


def test_without_an_order_record_the_position_still_decides():
    e, _ = mk_engine(); k = opened(e); lot = e.state['lots'][k]
    ambiguous_once(e, 'close')                                             # filled, answer lost; fake has no get_order
    with pytest.raises(BC.AmbiguousOrder): e.close_lot(k, 'exit_signal', 100.0)
    e.reconcile(500)
    assert k not in e.state['lots'] and e.history[-1]['exit_reason'] == 'exit_signal'


# ---------------------------------------------------------------- the client returns a final record
def test_client_returns_a_final_non_filled_record_instead_of_ambiguous(monkeypatch):
    f = BC.Futures.__new__(BC.Futures)
    def req(m, path, params=None, signed=False, retry=None, critical=None):
        if m == 'POST': raise BC.AmbiguousOrder('timeout')
        return {'status': 'EXPIRED', 'executedQty': '0.004', 'clientOrderId': params['origClientOrderId']}
    f._req = req
    monkeypatch.setattr(BC.time, 'sleep', lambda s: None)
    o = f.close('BTCUSDT', 'LONG', '0.010')
    assert o['status'] == 'EXPIRED' and o['executedQty'] == '0.004'


def test_exec_of_rules():
    x = E.Engine._exec_of
    assert x({'status': 'FILLED', 'executedQty': '0.010'}, 0.010, 0.001) == pytest.approx(0.010)
    assert x({'status': 'FILLED'}, 0.010, 0.001) == pytest.approx(0.010)
    assert x({'status': 'EXPIRED', 'executedQty': '0'}, 0.010, 0.001) == 0
    assert x({'status': 'EXPIRED'}, 0.010, 0.001) is None
    assert x({'status': 'NEW', 'executedQty': '0'}, 0.010, 0.001) is None
    assert x({'status': 'PARTIALLY_FILLED', 'executedQty': '0.004'}, 0.010, 0.001) is None
    assert x({'status': 'FILLED', 'executedQty': '0.020'}, 0.010, 0.001) == pytest.approx(0.010), 'capped at the request'
    assert x({'avgPrice': '100'}, 0.010, 0.001) == pytest.approx(0.010), 'simulated answer without status: unchanged'


# ---------------------------------------------------------------- AUD-03b: unconfirmed entries are protected and settled
def _lost_entry(e, fill=True):
    ambiguous_once(e, 'open', fill=fill)
    assert not e.open_lot(SL, 'BTCUSDT', 'LONG', SG, None, e.equity()) and e.last_skip == 'entry order unconfirmed'
    (uk, u), = e.state['unconfirmed_entries'].items()
    assert u['cid'] == 'zbtest' and e.state['lots'] == {}
    return uk, u


def _later(monkeypatch, s):
    real = E.time.time
    monkeypatch.setattr(E.time, 'time', lambda: real() + s)


def test_a_lost_entry_that_filled_is_protected_at_once_and_never_untracked():
    """ENG-B04: the position of a lost entry answer used to sit with no stop until the next candle (~8 h on 4h) and was
    alerted as UNTRACKED. Now the next pass places a provisional stop at the planned stop for exactly what shows."""
    e, _ = mk_engine(); uk, u = _lost_entry(e)
    held = e.trade.pos[('BTCUSDT', 'LONG')]
    for _ in range(3): e.manage(e.trade.marks())
    assert u['prov'] in e.trade.stops and e.trade.stops[u['prov']][2] == pytest.approx(held)
    assert e.trade.stops[u['prov']][3] == pytest.approx(u['plan']['px'] - u['plan']['stop_dist'], abs=0.01)
    assert e.untracked == {} and not any('UNTRACKED' in str(i) for i in e.health['incidents'].values())
    assert e.entry_block(SL, 'BTCUSDT', 'LONG') == 'an earlier entry on this coin/side is not confirmed yet'
    assert u['prov'] in e._owned_stop_tags('BTCUSDT')


def test_the_order_record_books_the_lot_which_inherits_the_provisional_stop():
    e, _ = mk_engine(); uk, u = _lost_entry(e)
    held = e.trade.pos[('BTCUSDT', 'LONG')]
    e.manage(e.trade.marks()); prov = u['prov']
    e.trade.get_order = lambda s, cid: {'status': 'FILLED', 'executedQty': str(held), 'avgPrice': '100.5', 'clientOrderId': cid}
    e.manage(e.trade.marks())
    (k, lot), = e.state['lots'].items()
    assert lot['qty'] == pytest.approx(held) and lot['avg'] == 100.5 and e.state['unconfirmed_entries'] == {}
    assert prov not in e.trade.stops and list(e.trade.stops) == [lot['stop_id']], 'exactly one stop: the lot\'s own'


def test_a_lost_entry_not_found_on_binance_is_held_never_forgotten(monkeypatch):
    """LANE3-F1-entry (Codex #360 ruling 1, 6925134894): 'not found' + no position are two negatives, not proof the entry
    never executed. It stays owned (no second entry on the coin/side), alerted once after 5 min, and a late record decides."""
    e, _ = mk_engine(); uk, u = _lost_entry(e, fill=False)
    e.trade.get_order = lambda s, cid: None                                    # Binance: no such order
    pushed = []; e.notify = lambda m: pushed.append(m)
    e.manage(e.trade.marks())
    assert uk in e.state['unconfirmed_entries']
    _later(monkeypatch, E.UNCONF_DROP_S + 1); e.manage(e.trade.marks())
    assert uk in e.state['unconfirmed_entries'] and e.state['lots'] == {} and not pushed
    assert 'not confirmed' in (e.entry_block(SL, 'BTCUSDT', 'LONG') or '')
    _later(monkeypatch, E.UNCONF_ADOPT_S + 1); e.manage(e.trade.marks()); e.manage(e.trade.marks())
    assert uk in e.state['unconfirmed_entries'] and len(pushed) == 1 and 'not found on Binance' in pushed[0]
    assert (e.health['incidents'].get(f'entry-unknown|{uk}') or {}).get('open')
    e.trade.get_order = lambda s, cid: {'status': 'EXPIRED', 'executedQty': '0', 'avgPrice': '0', 'clientOrderId': cid}
    e.manage(e.trade.marks())                                                  # the record finally decides: nothing executed
    assert e.state['unconfirmed_entries'] == {} and e.state['lots'] == {} and e.trade.stops == {}
    assert not e.health['incidents'][f'entry-unknown|{uk}']['open']


def test_a_record_with_nothing_executed_cancels_the_provisional_stop():
    e, _ = mk_engine(); uk, u = _lost_entry(e)
    e.manage(e.trade.marks()); prov = u['prov']
    e.trade.pos[('BTCUSDT', 'LONG')] = 0.0                                    # (e.g. something else closed it)
    e.trade.get_order = lambda s, cid: {'status': 'EXPIRED', 'executedQty': '0', 'clientOrderId': cid}
    e.manage(e.trade.marks())
    assert e.state['unconfirmed_entries'] == {} and e.state['lots'] == {} and prov not in e.trade.stops


def test_without_any_order_record_the_position_is_adopted_after_five_minutes(monkeypatch):
    e, _ = mk_engine(); uk, u = _lost_entry(e)                                 # the fake cannot read order records
    held = e.trade.pos[('BTCUSDT', 'LONG')]
    e.manage(e.trade.marks()); prov = u['prov']
    _later(monkeypatch, E.UNCONF_ADOPT_S + 1); e.manage(e.trade.marks())
    (k, lot), = e.state['lots'].items()
    assert lot['qty'] == pytest.approx(held) and e.state['unconfirmed_entries'] == {}
    assert prov not in e.trade.stops and list(e.trade.stops) == [lot['stop_id']]


def test_flatten_reports_an_unconfirmed_entry_and_closing_a_sibling_never_takes_its_size():
    e, _ = mk_engine(); k = opened(e); q = e.state['lots'][k]['qty']
    sl2 = dict(SL, id='T2'); e.S['SLEEVES'] = [SL, sl2]
    ambiguous_once(e, 'open')
    assert not e.open_lot(sl2, 'BTCUSDT', 'LONG', SG, None, e.equity())
    extra = e.trade.pos[('BTCUSDT', 'LONG')] - q
    res = e.flatten()
    assert res.get('unconfirmed') == ['BTCUSDT|LONG']
    assert e.trade.pos[('BTCUSDT', 'LONG')] == pytest.approx(extra), 'the sibling close sent its own size only'


def test_the_app_keeps_managing_while_an_entry_is_unconfirmed():
    import os
    src = open(os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), 'app.py'), encoding='utf-8').read()
    gate = src[src.index("if (e.state['lots'] or e.state.get('grids')"):][:260]
    assert "unconfirmed_entries" in gate and 'e.manage(marks)' in gate


def test_partial_zero_check_never_raises_for_a_coin_without_rules():
    """Cowork note on PR #27: a symbol missing from engine.rules made _partial_zero (outside a stage) raise KeyError."""
    e, _ = mk_engine(); k = opened(e); lot = e.state['lots'][k]
    e.rules.pop('BTCUSDT')
    assert e._partial_zero(lot, 'take_profit_1', 0.0001) is False


# ---------------------------------------------------------------- Codex r1 on a31d4eb
def _sibling_and_lost_second(e):
    k = opened(e); q = e.state['lots'][k]['qty']
    sl2 = dict(SL, id='T2'); e.S['SLEEVES'] = [SL, sl2]
    ambiguous_once(e, 'open')
    assert not e.open_lot(sl2, 'BTCUSDT', 'LONG', SG, None, e.equity())
    (uk, u), = e.state['unconfirmed_entries'].items()
    def unreadable(s, cid): raise TimeoutError('order lookup timed out')
    e.trade.get_order = unreadable
    return k, q, uk, u


def test_provisional_stop_follows_the_unresolved_size_down_and_is_cancelled_at_zero():
    """Codex r1 P1: the provisional stop was only ever enlarged. When the unresolved size shrinks (or is gone) while the
    record stays unreadable, a larger stop stayed live and could later close the sibling lot's size."""
    e, _ = mk_engine(); k, q, uk, u = _sibling_and_lost_second(e)
    second = e.trade.pos[('BTCUSDT', 'LONG')] - q
    e.manage(e.trade.marks()); p1 = u['prov']
    assert e.trade.stops[p1][2] == pytest.approx(second)
    half = round(int(second / 2 / 0.001) * 0.001, 3)
    e.trade.pos[('BTCUSDT', 'LONG')] = q + half
    e.manage(e.trade.marks()); p2 = u['prov']
    assert p2 != p1 and p1 not in e.trade.stops and e.trade.stops[p2][2] == pytest.approx(half), 'resized replace-first'
    e.trade.pos[('BTCUSDT', 'LONG')] = q                                  # venue back to the sibling's size only
    e.manage(e.trade.marks())
    assert u['prov'] is None and p2 not in e.trade.stops
    assert [t for t, v in e.trade.stops.items() if v[0] == 'BTCUSDT'] == [e.state['lots'][k]['stop_id']]


def test_a_known_order_whose_record_is_unreadable_is_never_guessed_from_the_position(monkeypatch):
    """Codex r1 P1: pending close executed NOTHING, the lot's own stop then closed the position, and the order lookup
    times out. Before: the empty position 'confirmed' the close -> booked as exit_signal. Now it waits for the record;
    after the evidence window the timed resync attributes the exit to the stop."""
    e, _ = mk_engine(); k = opened(e); lot = e.state['lots'][k]
    ambiguous_once(e, 'close', fill=False)
    with pytest.raises(BC.AmbiguousOrder): e.close_lot(k, 'exit_signal', 100.0)
    def unreadable(s, cid): raise TimeoutError('order lookup timed out')
    e.trade.get_order = unreadable
    e.trade.pos[('BTCUSDT', 'LONG')] = 0.0; e.trade.stops.pop(lot['stop_id'])   # the stop filled on Binance
    for _ in range(3): e.reconcile(500)
    assert k in e.state['lots'] and 'pending' in lot and e.history == [], 'no outcome guessed for a known order'
    real = E.time.time
    monkeypatch.setattr(E.time, 'time', lambda: real() + 301)
    e.reconcile(500); e.reconcile(500)
    # LANE3-F1 r2 (Codex #360 6925134894): a timer may alert, never release - still owned, the owner alerted
    assert k in e.state['lots'] and 'pending' in lot and e.history == []
    assert (e.health['incidents'].get(f'pending-unknown|{k}') or {}).get('open')
    e.trade.get_order = lambda s, cid: dict(status='EXPIRED', executedQty='0', avgPrice='0', clientOrderId=cid)   # readable: it decides
    e.reconcile(500); e.reconcile(500)
    assert k not in e.state['lots'] and e.history[-1]['exit_reason'] == 'stop'


def test_a_known_add_whose_record_is_unreadable_is_not_booked_from_a_matching_position():
    e, _ = mk_engine(); k = opened(e); lot = e.state['lots'][k]; q0 = lot['qty']
    ambiguous_once(e, 'open', fill=False)
    with pytest.raises(BC.AmbiguousOrder): e._add_qty(lot, q0, 100.0, 'pyramid_add')
    def unreadable(s, cid): raise TimeoutError('order lookup timed out')
    e.trade.get_order = unreadable
    e.trade.pos[('BTCUSDT', 'LONG')] = 2 * q0                               # same size appeared from somewhere else
    e.reconcile(500); e.reconcile(500)
    assert 'pending' in lot and lot['qty'] == q0


def test_a_pending_order_is_booked_at_binances_average_price():
    """Codex r1 P2: requested at 100, final record EXPIRED 0.05 @ avgPrice 80 -> the lot average uses 80, not 100."""
    e, _ = mk_engine(); k = opened(e); lot = e.state['lots'][k]; q0, a0 = lot['qty'], lot['avg']
    ambiguous_once(e, 'open', fill=False)
    with pytest.raises(BC.AmbiguousOrder): e._add_qty(lot, q0, 100.0, 'pyramid_add')
    e.trade.pos[('BTCUSDT', 'LONG')] = q0 + 0.05
    e.trade.get_order = lambda s, cid: {'status': 'EXPIRED', 'executedQty': '0.05', 'avgPrice': '80', 'clientOrderId': cid}
    e.reconcile(500)
    assert lot['avg'] == pytest.approx((a0 * q0 + 80 * 0.05) / (q0 + 0.05)) and lot['fills'][-1][3] == 80.0


def test_fill_price_falls_back_to_cum_quote():
    assert E.Engine._fill_px({'avgPrice': '0', 'executedQty': '2', 'cumQuote': '160'}) == 80.0
    assert E.Engine._fill_px({'avgPrice': '0', 'executedQty': '0'}) is None


# ---------------------------------------------------------------- Codex r2 on 31cdbde: failure directions of the resize
def _fail_next_stop(e):
    real = e.trade.stop
    def f(*a, **k):
        e.trade.stop = real; raise BC.BinanceError(-1001, 'Internal error; unable to process your request.')
    e.trade.stop = f


def test_a_failed_shrink_removes_the_oversized_provisional_stop_and_retries():
    e, _ = mk_engine(); k, q, uk, u = _sibling_and_lost_second(e)
    second = e.trade.pos[('BTCUSDT', 'LONG')] - q
    e.manage(e.trade.marks()); p1 = u['prov']
    half = round(int(second / 2 / 0.001) * 0.001, 3)
    e.trade.pos[('BTCUSDT', 'LONG')] = q + half
    _fail_next_stop(e); e.manage(e.trade.marks())
    assert p1 not in e.trade.stops and u['prov'] is None and u['prov_qty'] == 0.0, 'never an oversized live stop'
    assert any('UNPROTECTED' in str(i) for i in e.health['incidents'].values())
    e.manage(e.trade.marks())                                             # retry: protected again at the right size
    assert u['prov'] in e.trade.stops and e.trade.stops[u['prov']][2] == pytest.approx(half)


def test_a_failed_grow_keeps_the_smaller_provisional_stop():
    e, _ = mk_engine(); k, q, uk, u = _sibling_and_lost_second(e)
    second = e.trade.pos[('BTCUSDT', 'LONG')] - q
    half = round(int(second / 2 / 0.001) * 0.001, 3)
    e.trade.pos[('BTCUSDT', 'LONG')] = q + half
    e.manage(e.trade.marks()); p1 = u['prov']
    e.trade.pos[('BTCUSDT', 'LONG')] = q + second
    _fail_next_stop(e); e.manage(e.trade.marks())
    assert u['prov'] == p1 and e.trade.stops[p1][2] == pytest.approx(half), 'the smaller stop stays (conservative)'
    e.manage(e.trade.marks())
    assert e.trade.stops[u['prov']][2] == pytest.approx(second) and p1 not in e.trade.stops


def test_a_failed_cancel_at_zero_clears_ownership_and_parks_the_stop_for_retry():
    e, _ = mk_engine(); k, q, uk, u = _sibling_and_lost_second(e)
    e.manage(e.trade.marks()); p1 = u['prov']
    e.trade.pos[('BTCUSDT', 'LONG')] = q
    real = e.trade.cancel
    def fail_cancel(s, tag): raise BC.BinanceError(-1001, 'Internal error')
    e.trade.cancel = fail_cancel
    e.manage(e.trade.marks())
    assert u['prov'] is None and ['BTCUSDT', p1] in e.state['orphans']
    e.trade.cancel = real; e.manage(e.trade.marks())
    assert p1 not in e.trade.stops and ['BTCUSDT', p1] not in e.state['orphans']


# ---------------------------------------------------------------- Cowork result on c2bccf6
def test_a_siblings_unconfirmed_add_is_not_taken_as_the_lost_entrys_size():
    """Cowork #28 F1: lot A has an unconfirmed +add already on Binance; a second entry's answer is lost and never executed.
    The add's size must not get the entry's provisional stop (nor be adopted as a duplicate lot after 5 min)."""
    e, _ = mk_engine(); k = opened(e); lot = e.state['lots'][k]; q0 = lot['qty']
    ambiguous_once(e, 'open')                                               # the add executed, its answer was lost
    with pytest.raises(BC.AmbiguousOrder): e._add_qty(lot, 0.5, 100.0, 'pyramid_add')
    sl2 = dict(SL, id='T2'); e.S['SLEEVES'] = [SL, sl2]
    ambiguous_once(e, 'open', fill=False)                                   # second entry: lost, never executed
    assert not e.open_lot(sl2, 'BTCUSDT', 'LONG', SG, None, e.equity())
    def unreadable(s, cid): raise TimeoutError('order lookup timed out')
    e.trade.get_order = unreadable
    (uk, u), = e.state['unconfirmed_entries'].items()
    e._settle_unconfirmed(e.trade.positions())
    assert u['prov'] is None and u.get('prov_qty', 0.0) == 0.0


def test_the_failed_shrink_gap_is_pushed_to_the_owner():
    e, _ = mk_engine(); k, q, uk, u = _sibling_and_lost_second(e)
    second = e.trade.pos[('BTCUSDT', 'LONG')] - q
    e.manage(e.trade.marks())
    sent = []; e.notify = lambda m: sent.append(m)
    e.trade.pos[('BTCUSDT', 'LONG')] = q + round(int(second / 2 / 0.001) * 0.001, 3)
    _fail_next_stop(e); e.manage(e.trade.marks())
    assert any('NO stop for a moment' in m for m in sent)


def test_sub_step_execution_is_booked_as_nothing_and_said_so(caplog):
    assert E.Engine._exec_of({'status': 'EXPIRED', 'executedQty': '0.0004'}, 0.010, 0.001) == 0
    assert 'below the minimum' in caplog.text
