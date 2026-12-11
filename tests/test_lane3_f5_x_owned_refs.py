"""F5 x CAPS-01/F1 integration (adversarial review 11 Dec): a closed trade id still referenced by trim_owned / tp_quarantine is not
_lot_ids_referenced, so _new_lot_key can re-issue it (legacy state without a lot_key_seq mark, history row evicted).
A new lot with that id makes trim_orphan_block / tp_quarantine_block see the closed trade as 'live' (fence released)
and _trim_owned_sweep DROPS the closed trade's trim ownership record."""
import os, sys, socket, tempfile
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
os.environ.setdefault('LOCALAPPDATA', tempfile.mkdtemp())
import pytest, requests
import engine as E

T = 1_799_000_000
K = f'MAN|BTCUSDT|LONG|{T}'
TCID = 'trimcid0001'
QCID = 'tpcid000001'


@pytest.fixture(autouse=True)
def no_network(monkeypatch):
    def refuse(*a, **k): raise AssertionError('network forbidden')
    monkeypatch.setattr(socket.socket, 'connect', refuse)
    monkeypatch.setattr(requests.sessions.Session, 'request', refuse)


def bare(monkeypatch):
    e = object.__new__(E.Engine)
    e.rules = {'BTCUSDT': {'tick': .01, 'step': .001}}
    e.S, e.history, e.cohort_rows = {}, [], []
    e.state = {'lots': {},
               'trim_owned': {TCID: dict(cid=TCID, symbol='BTCUSDT', side='LONG', lot=K, send_qty=1.0, sent_t=T - 5)},
               'tp_quarantine': {QCID: dict(symbol='BTCUSDT', side='LONG', tag='c:123', cid=QCID, acid=None, lot=K,
                                            t=T - 5, qty=1.0)}}
    e.save_state = lambda: True
    e._ml_link = lambda *a: None
    e._replace_stop = lambda lot: True
    e._tp_wanted = lambda lot: False
    e.log_trade = lambda **kw: None
    e.notify = lambda text: None
    e.health = {'incidents': {}}
    def lookup_down(*a, **k): raise RuntimeError('order lookup down')
    e.trade, e.dry = type('T', (), {'get_order': staticmethod(lookup_down)})(), False   # records unreadable: stays owned
    e.err = lambda *a, **k: None
    monkeypatch.setattr(E.time, 'time', lambda: T + .25)
    return e


def test_closed_id_owned_by_trim_or_tp_is_referenced(monkeypatch):
    e = bare(monkeypatch)
    assert K in e._lot_ids_referenced(), 'trim_owned / tp_quarantine lot ids are not in the referenced set'


def test_new_lot_never_reuses_a_closed_id_still_fenced(monkeypatch):
    e = bare(monkeypatch)
    assert e.trim_orphan_block('BTCUSDT') and e.tp_quarantine_block('BTCUSDT')
    plan = dict(sym='BTCUSDT', side='LONG', sl=None, manual=True, g={}, atr=2., eq=1e4, risk_usd=10., reason='x', px=100.,
                stop_dist=5.)
    e._create_lot(plan, 1., 100.)
    assert e._last_lot_key != K, 'new lot re-issued the closed trade id that trim_owned/tp_quarantine still own'
    assert e.trim_orphan_block('BTCUSDT'), 'trim fence released by the id collision'
    assert e.tp_quarantine_block('BTCUSDT'), 'TP quarantine fence released by the id collision'
    e._trim_owned_sweep()
    assert TCID in e.state['trim_owned'], 'closed trade trim ownership record dropped by the sweep'


def test_consequence_once_the_id_is_reused(monkeypatch):
    """Shows the impact of the reuse above (fails on bae1b71b at the first fence assertion)."""
    e = bare(monkeypatch)
    plan = dict(sym='BTCUSDT', side='LONG', sl=None, manual=True, g={}, atr=2., eq=1e4, risk_usd=10., reason='x', px=100.,
                stop_dist=5.)
    e._create_lot(plan, 1., 100.)
    if e._last_lot_key != K: return                       # fixed: no reuse, nothing to show
    res = dict(trim=e.trim_orphan_block('BTCUSDT'), tpq=e.tp_quarantine_block('BTCUSDT'))
    e._trim_owned_sweep()
    res['trim_record_kept'] = TCID in e.state['trim_owned']
    assert all(res.values()), res
