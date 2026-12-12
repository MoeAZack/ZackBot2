"""ZackBot live engine — runs any mix of strategies ("sleeves") from strategies.py on Binance USD-M futures.

Hard stops live on Binance (STOP_MARKET per lot). Softer management (partial take-profit, breakeven,
trailing, pyramiding adds, DCA safety orders, basket take-profit) is checked every few seconds on the mark price.
Signals (entries/exits) are evaluated right after each candle close of the sleeve's timeframe.
Hedge mode is used so longs and shorts on the same coin can coexist.
"""
import atexit, contextlib, csv, functools, hashlib, inspect, json, math, os, queue, re, time, zlib, logging, threading, copy, collections
from datetime import datetime, timezone, timedelta
import numpy as np
import pandas as pd

import strategies as S
import btc_gate as BG                                       # BTC4H-GATE-01
import prot as PROT
import trade_audit as TA
import paper_books as PB
import candidates as CD
import actual_costs as AC
import risk_fill as RF
import true_books as TB
import book_ledger as BL
import run_pack as RP
import feasibility as F
import f01_canary as FC
import candidate_activation as CA
import cand_evict_ack as CEA
from binance_client import Futures, MAINNET, TESTNET, BinanceError, AmbiguousOrder, ExchangeUnavailable, is_transient, new_cid, scrub, testnet_faults, testnet_read_outage
from binance_client import AuditSkipped
from ai_filter import review
import grid as GRID
import tradfi_universe as TU, tradfi_session as TS
from shadow_analyst import DEFAULT_MODEL as _SHADOW_MODEL   # constant only; the analyst never runs in the engine

log = logging.getLogger('zackbot')
from time import monotonic as _mono, sleep as _sleep   # T05 writer: real clock even when replay swaps E.time
FILL_QUEUE_MAX = 1000             # T05: telemetry records waiting for the writer; beyond this they are dropped (counted)
FILL_WINDOW = 5000                # T05: the summary covers the last 5000 records written (rebuilt from disk at start)
FILL_ROTATE_BYTES = 5_000_000     # T05: fills.jsonl -> fills.jsonl.1 above 5 MB (~16k records, so .1 always holds the window)
AUDIT_ROTATE_LINES = 20_000       # T05a: trade_audit.jsonl -> .1 every 20k event lines (bounded files; restart reads .1 + current)
AUDIT_ROTATE_BYTES = 16_000_000   # T05a: ... or at 16 MB, whichever comes first (checkpoint lines can be several KB each)


_NUM_FIELDS = ('expected', 'actual', 'slip_bps', 'qty_req', 'qty_fill', 'wait_s')


def _fill_normalize(x):
    """T05: a record read back from fills.jsonl, made safe for the summary - or None if it is not a usable record.
    Older or hand-edited lines never break /api/status: non-dicts are rejected, wrong field types become null."""
    if not isinstance(x, dict) or not isinstance(x.get('kind'), str) or not x['kind']: return None
    r = dict(x)
    for k in _NUM_FIELDS:
        v = r.get(k)
        if v is not None and (isinstance(v, bool) or not isinstance(v, (int, float)) or v != v or v in (float('inf'), float('-inf'))):
            r[k] = None
    if not isinstance(r.get('outcome'), str): r['outcome'] = 'unknown'
    return r


class FillWriter:
    """T05: the ONE writer of a telemetry file in this process (Codex T05 round 2). Engines replaced by a settings
    restart share it, so two writers can never touch the same file. Lazy: no thread until the first record. close()
    stops accepting, flushes (bounded), signals and joins; a writer that cannot be proven stopped stays registered
    (state 'closing', records dropped and counted) so a second writer is never started next to it."""

    def __init__(self, path, rotate_lines=None, slim=None, rotate_bytes=None):
        self.path = path
        self.rotate_lines = rotate_lines          # T05a: rotate by record count (the window always fits in .1 + current)
        self.rotate_bytes = rotate_bytes          # T05a: ... and by size, whichever comes first (with rotate_lines only)
        self.nbytes = 0                           # bytes in the current file (size at load, then per write)
        self.slim = slim                          # T05a: keep only what the summary reads in the in-memory window
        self.lines = 0                            # lines in the current file (counted at load, then per write)
        self.q = queue.Queue(maxsize=FILL_QUEUE_MAX)
        self.lock = threading.Lock()
        self.win = collections.deque(maxlen=FILL_WINDOW)
        self.ctr = dict(accepted=0, persisted=0, dropped=0, write_errors=0, invalid_records=0)
        self.closing, self.stop_ev, self.thread = False, threading.Event(), None
        self._load()

    def _load(self):
        """The window from fills.jsonl.1 + fills.jsonl (the last FILL_WINDOW valid records on disk). Never raises."""
        for f in (self.path + '.1', self.path):
            try:
                if not os.path.exists(f): continue
                if f == self.path: self.nbytes = os.path.getsize(f)
                with open(f, encoding='utf-8', errors='replace') as fh:
                    for ln in fh:
                        if f == self.path: self.lines += 1
                        try: r = _fill_normalize(json.loads(ln))
                        except Exception: r = None
                        if r is None: self.ctr['invalid_records'] += 1
                        else:
                            w = self._slim(r)
                            if w is not None: self.win.append(w)   # T05a: slim None = not part of the summary window
            except Exception as e:
                log.warning(f'fill telemetry history not loaded from {f} ({e})')

    def emit(self, rec):
        """Admission is ONE atomic step under the lock (Codex T05 round 3): the closing check, the non-blocking put and the
        accepted/dropped count. close() cannot slip in between, so a record is either queued before close() flushes it,
        or rejected and counted - never accepted into a stopped writer's queue."""
        with self.lock:
            if self.closing:
                self.ctr['dropped'] += 1; return False
            if self.thread is None:
                self.thread = threading.Thread(target=self._run, name='fill-telemetry', daemon=True)
                self.thread.start()
            try:
                self.q.put_nowait(rec)                                   # never blocks (a full queue raises at once)
            except Exception:
                self.ctr['dropped'] += 1; return False
            self.ctr['accepted'] += 1
            return True

    def _slim(self, rec):
        if self.slim is None: return rec
        try: return self.slim(rec)
        except Exception: return rec

    def write(self, rec):
        ln = json.dumps(rec) + '\n'
        if self.rotate_lines:
            full = self.lines >= self.rotate_lines or (self.rotate_bytes and self.lines and self.nbytes + len(ln) > self.rotate_bytes)
            if full and os.path.exists(self.path): os.replace(self.path, self.path + '.1'); self.lines = self.nbytes = 0
        elif os.path.exists(self.path) and os.path.getsize(self.path) > FILL_ROTATE_BYTES: os.replace(self.path, self.path + '.1')
        with open(self.path, 'a') as f: f.write(ln)
        self.lines += 1; self.nbytes += len(ln)                       # json.dumps is ASCII-only: chars == bytes

    def _run(self):
        while True:
            try: rec = self.q.get(timeout=0.2)
            except queue.Empty:
                if self.stop_ev.is_set(): return
                continue
            try:
                self.write(rec)
                w = self._slim(rec)
                with self.lock:
                    if w is not None: self.win.append(w)
                    self.ctr['persisted'] += 1
            except Exception as e:
                with self.lock: self.ctr['write_errors'] += 1
                log.warning(f'fill telemetry not written ({e})')
            finally:
                self.q.task_done()

    def flush(self, timeout=2.0):
        end = _mono() + timeout
        while self.q.unfinished_tasks and _mono() < end: _sleep(0.01)
        return not self.q.unfinished_tasks

    def alive(self):
        return self.thread is not None and self.thread.is_alive()

    def close(self, timeout=2.0):
        """Stop accepting, flush what is queued (bounded), stop and join. True only if no writer thread remains."""
        end = _mono() + timeout
        with self.lock: self.closing = True
        self.flush(max(0.0, end - _mono()))
        self.stop_ev.set()
        if self.thread is not None: self.thread.join(max(0.0, end - _mono()) + 0.3)
        return not self.alive()

    def summary(self):
        with self.lock: win, ctr = list(self.win), dict(self.ctr)
        out = {}
        for rec in win:
            try:
                s = out.setdefault(str(rec.get('kind', '?')), dict(n=0, partial=0, unfilled=0, unknown=0, fallback=0, _s=[], _w=[]))
                s['n'] += 1; o = rec.get('outcome')
                s['partial'] += o == 'partial'; s['unfilled'] += o == 'unfilled'; s['unknown'] += o == 'unknown'
                s['fallback'] += rec.get('fallback_confirmed') is True
                if isinstance(rec.get('slip_bps'), (int, float)): s['_s'].append(rec['slip_bps'])
                if isinstance(rec.get('wait_s'), (int, float)): s['_w'].append(rec['wait_s'])
            except Exception:
                ctr['invalid_records'] += 1
        for s in out.values():
            sl, w = s.pop('_s'), s.pop('_w')
            s.update(slip_avg_bps=round(sum(sl) / len(sl), 2) if sl else None, slip_worst_bps=max(sl) if sl else None,
                     wait_avg_s=round(sum(w) / len(w), 2) if w else None)
        ctr.update(queued=self.q.qsize(), window=FILL_WINDOW, in_window=len(win),
                   state='closing' if self.closing else ('running' if self.alive() else 'idle'))
        return dict(by_kind=out, recent=[dict(r) for r in win[-10:]], telemetry=ctr)


_FILL_WRITERS, _FILL_WRITERS_LOCK = {}, threading.Lock()


def fill_writer(path, rotate_lines=None, slim=None, rotate_bytes=None):
    """The process-wide writer for this telemetry file. A new one is made only when none exists or the old one has
    provably stopped - never next to a writer that is still alive. rotate_lines (set on creation): rotate by record
    count instead of FILL_ROTATE_BYTES; slim (set on creation): applied to records kept in the in-memory window."""
    path = os.path.abspath(path)
    with _FILL_WRITERS_LOCK:
        w = _FILL_WRITERS.get(path)
        if w is None or (w.closing and not w.alive()):
            w = _FILL_WRITERS[path] = FillWriter(path, rotate_lines, slim, rotate_bytes)
        return w


def close_fill_writer(path, timeout=2.0):
    """Close one file's writer (replay/test cleanup). Returns True when no writer thread remains for it."""
    path = os.path.abspath(path)
    with _FILL_WRITERS_LOCK: w = _FILL_WRITERS.get(path)
    if w is None: return True
    ok = w.close(timeout)
    if ok:
        with _FILL_WRITERS_LOCK:
            if _FILL_WRITERS.get(path) is w: del _FILL_WRITERS[path]
    return ok


def close_fill_writers(timeout=2.0):
    """Close every writer (process exit, tests). Returns the paths whose writer could not be proven stopped."""
    with _FILL_WRITERS_LOCK: paths = list(_FILL_WRITERS)
    return [p for p in paths if not close_fill_writer(p, timeout)]


atexit.register(close_fill_writers, 2.0)


# ---- EXEC-CAL-00: fill-audit enrichment (observe only, PAPER/testnet) ---------------------------------------------------
# A fill record whose order answer has no average price (or, always, no commission) is handed to ONE process-wide worker
# with the order's ids held in memory only. The worker reads the order's own record / its userTrades (bounded retries,
# wall-clock cap), folds price + commission into the record and writes it once through the fill writer. The order path
# only does a non-blocking hand-off: enrichment never sends, retries, cancels or resizes an order, never touches a lot,
# and what it cannot resolve stays explicitly missing (enrich_status), never a synthetic price or an assumed fee.
ENRICH_ATTEMPTS = 3               # read rounds per fill, at most
ENRICH_BACKOFF_S = (0.5, 1.5)     # wait before round 2 / 3 (trades not visible yet, 429 / 5xx / timeout)
ENRICH_CAP_S = 10.0               # from hand-off: no round starts after it (an in-flight read keeps its client timeout)
ENRICH_QUEUE_MAX = 200            # pending fills; beyond this the record is written at once, missingness explicit
ENRICH_SEEN_MAX = 2000            # order keys remembered (memory only) so a duplicate hand-off is never recorded twice
ENRICH_STATUSES = ('resolved', 'partial', 'missing', 'timeout')
_MAKER_FILL_KINDS = ('entry_maker',)


def _fnum(v):
    if isinstance(v, bool): return None
    try: x = float(v)
    except (TypeError, ValueError): return None
    return x if math.isfinite(x) else None


def _funding_once(target, key):
    """FEE-ASSET-01 / TRUE-BOOK-01: True the first time this funding payment key reaches this lot / row (then recorded)."""
    keys = target.setdefault('funding_keys', [])
    if key in keys: return False
    keys.append(key)
    return True


def _quote_asset(sym):
    """The quote currency a commission must be charged in to be normalised to a rate (None = unknown -> stays missing)."""
    for q in ('USDT', 'USDC'):
        if isinstance(sym, str) and sym.endswith(q) and len(sym) > len(q): return q
    return None


def _bps(act, ref, sign):
    """(act - ref) / ref in bps times sign; None unless both prices are real (> 0) - missing is never 0."""
    act, ref = _fnum(act), _fnum(ref)
    if not act or not ref or act <= 0 or ref <= 0: return None
    return round((act - ref) / ref * 1e4 * sign, 2) + 0.0


def fill_px_fields(rec, lim=None):
    """Pure: the derived price fields of a fill record from its `actual` (in place). decision_slippage_bps = actual vs the
    decision price (signal_px, else expected), adverse = positive. limit_improvement_bps (maker kinds only, diagnostic,
    never netted against cost) = actual vs the limit it rested at, better than the limit = positive."""
    sgn = 1 if rec.get('buy') else -1
    act = rec.get('actual')
    rec['slip_bps'] = _bps(act, rec.get('expected'), sgn)
    ref = rec.get('signal_px') if (_fnum(rec.get('signal_px')) or 0) > 0 else rec.get('expected')
    for k, v in (('decision_slippage_bps', _bps(act, ref, sgn)),
                 ('limit_improvement_bps', _bps(act, lim, -sgn) if rec.get('kind') in _MAKER_FILL_KINDS else None)):
        if v is None: rec.pop(k, None)
        else: rec[k] = v
    return rec


def fill_px_unknown(rec):
    """EXEC-CAL-00: the record's price is not an exchange-reported execution price (e.g. a maker fill answered without
    avgPrice, booked at its limit): `actual` and every bps field derived from it are cleared (in place) until the
    audit reads resolve them. Booking is untouched - this only changes what the audit record claims."""
    rec['actual'] = None
    return fill_px_fields(rec)


def _px_known(refs):
    return all((_fnum(r.get('opx')) or 0) > 0 for r in refs)


def _ref_limit(refs):
    if not refs or not all(_fnum(r.get('lpx')) for r in refs): return None
    q = sum(r['exec'] for r in refs)
    return sum(r['lpx'] * r['exec'] for r in refs) / q if q > 0 else None


def _covered(r):
    tq, ex = r.get('tq'), r.get('exec') or 0
    return tq is not None and tq + 1e-12 >= ex * (1 - 1e-6)


def enrich_attempt(rec, refs, client):
    """One read round for every order of the fill not complete yet (memory-only refs: oid / cid / exec / opx / lpx).
    Read-only: the order's own record (only when its exchange id is not known) and its userTrades. Returns True when
    another round may help (a transient failure, or trades not visible / not complete yet), False when done. Each round
    re-reads the full trade list of an order (deduplicated by trade id), so a repeated row is never counted twice."""
    sym, again = rec.get('symbol'), False
    blocked = getattr(client, 'audit_blocked', None)
    for r in refs:
        if r.get('done'): continue
        try:
            why = blocked() if blocked else None
            if why: raise AuditSkipped(f'audit read not sent ({why})')
            if r.get('oid') is None:
                g = getattr(client, 'audit_order', None) or getattr(client, 'get_order', None)
                if not (g and r.get('cid')): r['done'] = True; continue                  # nothing to correlate with
                o = g(sym, r['cid'])
                if not o: again = True; continue                                         # not visible yet
                r['oid'] = o.get('orderId')
                if not r.get('opx'): r['opx'] = Engine._fill_px(o)
                if r['oid'] is None: r['done'] = True; continue
            rows = client.user_trades(sym, r['oid'])
        except Exception as e:
            if getattr(e, 'audit_stop', False):                                          # cooldown / 418 / 429: stop the job
                for x in refs: x['done'] = True
                rec['enrich_reason'] = getattr(e, 'reason', 'cooldown')
                return False
            if isinstance(e, BinanceError) and not is_transient(e): r['done'] = True      # a definitive refusal: no retry
            else: again = True                                                           # 429 / 5xx / timeout / outage
            continue
        got = {}
        for t in rows if isinstance(rows, list) else ():
            if not isinstance(t, dict) or str(t.get('orderId')) != str(r['oid']) or t.get('symbol', sym) != sym: continue
            q, p = _fnum(t.get('qty')), _fnum(t.get('price'))
            if not q or q <= 0 or not p or p <= 0 or t.get('id') is None: continue        # an id-less row is never counted
            got[str(t['id'])] = (q, p, _fnum(t.get('commission')), t.get('commissionAsset'), t.get('maker'))
        if not got: again = True; continue                                                # not visible yet
        r['tq'] = sum(v[0] for v in got.values()); r['tn'] = sum(v[0] * v[1] for v in got.values())
        r['comm'] = sum(v[2] for v in got.values()) if all(v[2] is not None for v in got.values()) else None
        r['rebate'] = any(v[2] is not None and v[2] < 0 for v in got.values())           # a maker rebate (negative fee)
        r['assets'] = {v[3] if isinstance(v[3], str) else None for v in got.values()}
        r['raw'] = [(v[2], v[3], v[4]) for v in got.values()]                          # FEE-ASSET-01 (ids dropped)
        if _covered(r): r['done'] = True
        else: again = True                                                                # more executions to show
    return again


def enrich_finish(rec, refs, cut=False):
    """Pure: fold what the reads found into the record (in place) and set enrich_status. The price comes only from
    complete evidence: every order's trades cover its executed quantity (qty-weighted over all of them), else every order's
    own reported average; otherwise the record keeps the price it was built with (or none). The commission becomes a rate
    only when every trade is charged in the symbol's quote asset; otherwise commission_rate / commission_asset stay absent.
    A rebate (any negative commission) is flagged commission_rebate and leaves commission_rate / fee_rate absent.
    cut: the cap (or a shutdown) ended the reads - 'timeout' instead of 'missing' when nothing was found."""
    refs = refs or []
    full = bool(refs) and all(_covered(r) for r in refs)
    px = None
    if full:
        tq, tn = sum(r['tq'] for r in refs), sum(r['tn'] for r in refs)
        px = tn / tq if tq > 0 else None
    elif refs and all(_fnum(r.get('opx')) for r in refs):
        q = sum(r['exec'] for r in refs)
        px = sum(r['opx'] * r['exec'] for r in refs) / q if q > 0 else None
    if px: rec['actual'] = round(px, 10) + 0.0
    fill_px_fields(rec, _ref_limit(refs))
    rate, quote = None, _quote_asset(rec.get('symbol'))
    if full and quote and all(r.get('comm') is not None and r.get('assets') == {quote} for r in refs):
        tn = sum(r['tn'] for r in refs)
        if tn > 0: rate = sum(r['comm'] for r in refs) / tn
    for k in ('commission_rate', 'fee_rate', 'commission_asset', 'commission_rebate'): rec.pop(k, None)
    if rate is not None and (rate < 0 or any(r.get('rebate') for r in refs)):
        rec['commission_rebate'], rec['commission_asset'], rate = True, quote, None   # never a negative fee_rate
    if rate is not None:
        rec['commission_rate'] = rec['fee_rate'] = round(rate, 8) + 0.0     # fee_rate: the field EXEC-CAL-01 reads
        rec['commission_asset'] = quote
    raws = [x for r in refs for x in (r.get('raw') or [])]            # FEE-ASSET-01: raw commission, missingness explicit
    raw, readable = AC.raw_from_trades(raws)
    for k in ('commission_raw', 'commission_missing'): rec.pop(k, None)
    if raw: rec['commission_raw'] = raw
    miss = ('no_order_ref' if not refs else ('trades_incomplete' if raws else 'timeout' if cut else 'no_trades') if not full
            else None if readable else 'amount_unreadable')
    if miss: rec['commission_missing'] = miss
    has_px = bool(_fnum(rec.get('actual')))
    rec['enrich_status'] = ('resolved' if has_px and rate is not None else 'partial' if has_px or rate is not None
                            else 'timeout' if cut else 'missing')
    return rec


class FillEnricher:
    """EXEC-CAL-00: the ONE enrichment worker of this process (lazy thread, like FillWriter). submit() is the only call an
    order path makes: a non-blocking hand-off under a lock (no I/O). Each job is in exactly one place - the queue or the
    worker's hands - and is written exactly once (by the worker, or by close() for what is still queued), so a duplicate
    hand-off, an engine replaced by a settings restart or a shutdown mid-enrichment never records a fill twice.
    Shutdown writes EVERY pending job at once (queued and in flight, as cut short) before the fill writers close; a read
    still in flight then finishes into nothing (its job is already claimed). Ids are marked seen and a job is queued only
    once the worker thread is confirmed running; if it cannot start, the caller writes the record now, once.
    Limitation: the seen-set is memory only (ids are never persisted), so a replay of the same fill after a process
    restart can write a second record for that order."""

    def __init__(self):
        self.cv = threading.Condition()
        self.jobs, self.busy, self.closing, self.thread = [], 0, False, None
        self.inflight = []                                  # the job the worker is reading right now (at most one)
        self.seen = collections.OrderedDict()              # memory only: (symbol, 'o'|'c', id) of orders handed off
        self.ctr = dict(submitted=0, duplicates=0, refused=0, start_failed=0, dropped_late=0,
                        **{s: 0 for s in ENRICH_STATUSES})

    @staticmethod
    def _keys(rec, refs):
        sym = rec.get('symbol')                             # both ids when known: a re-hand-off by either one is a duplicate
        return [k for r in refs for k in ((sym, 'o', str(r['oid'])) if r.get('oid') is not None else None,
                                          (sym, 'c', str(r['cid'])) if r.get('cid') else None) if k]

    def submit(self, rec, refs, client, writer, sink=None):
        """'queued' | 'duplicate' (this order was already handed off: dropped) | 'refused' (closing / full: the caller
        writes the record now)."""
        keys = self._keys(rec, refs)
        with self.cv:
            if self.closing: self.ctr['refused'] += 1; return 'refused'
            if any(k in self.seen for k in keys): self.ctr['duplicates'] += 1; return 'duplicate'
            if len(self.jobs) + self.busy >= ENRICH_QUEUE_MAX: self.ctr['refused'] += 1; return 'refused'
            if self.thread is None or not self.thread.is_alive():
                try:
                    t = threading.Thread(target=self._run, name='fill-enrich', daemon=True); t.start()
                except Exception:                           # no worker: nothing queued, nothing seen - the caller writes now
                    self.ctr['start_failed'] += 1; self.ctr['refused'] += 1; return 'refused'
                self.thread = t
            for k in keys: self.seen[k] = True
            while len(self.seen) > ENRICH_SEEN_MAX: self.seen.popitem(last=False)
            now = _mono()
            self.jobs.append(dict(rec=copy.deepcopy(rec), refs=[dict(r) for r in refs], client=client, writer=writer, sink=sink,
                                  rec0=copy.deepcopy(rec), refs0=[dict(r) for r in refs],
                                  deadline=now + ENRICH_CAP_S, next_at=now, n=0, written=False))
            self.ctr['submitted'] += 1
            self.cv.notify_all()
        return 'queued'

    def _run(self):
        while True:
            with self.cv:
                while True:
                    if self.closing: return
                    if self.jobs:
                        j = min(self.jobs, key=lambda x: x['next_at'])
                        wait = j['next_at'] - _mono()
                        if wait <= 0: break
                    else:
                        wait = 0.5
                    self.cv.wait(min(0.5, wait))
                self.jobs.remove(j); self.busy += 1; self.inflight.append(j)
            try:
                self._step(j)
            except Exception as e:
                log.debug(f'fill enrichment step failed ({type(e).__name__})')
            finally:
                with self.cv:
                    self.busy -= 1
                    if j in self.inflight: self.inflight.remove(j)
                    self.cv.notify_all()

    def _step(self, j):
        if _mono() >= j['deadline']: return self._finish(j, cut=True)
        j['n'] += 1
        try: again = enrich_attempt(j['rec'], j['refs'], j['client'])
        except Exception: again = True
        if not again or j['n'] >= ENRICH_ATTEMPTS: return self._finish(j, cut=False)
        nxt = _mono() + ENRICH_BACKOFF_S[min(j['n'] - 1, len(ENRICH_BACKOFF_S) - 1)]
        if nxt >= j['deadline']: return self._finish(j, cut=True)
        with self.cv:
            if not self.closing:
                j['next_at'] = nxt; self.jobs.append(j); self.cv.notify_all(); return
        self._finish(j, cut=True)

    def _finish(self, j, cut, snapshot=False):
        """Write the job's record exactly once: the first caller claims it (under the lock); a later one is dropped.
        snapshot (shutdown with a read in flight): the worker may still be mutating rec/refs, so the pristine copies taken
        at hand-off are written instead, as cut short."""
        with self.cv:
            if j.get('written'): self.ctr['dropped_late'] += 1; return
            j['written'] = True
            rec, refs = (copy.deepcopy(j['rec0']), [dict(r) for r in j['refs0']]) if snapshot else (j['rec'], j['refs'])
        n = j['n']
        try: enrich_finish(rec, refs, cut)
        except Exception: rec['enrich_status'] = 'timeout' if cut else 'missing'
        rec['enrich_attempts'] = n
        with self.cv: self.ctr[rec['enrich_status']] = self.ctr.get(rec['enrich_status'], 0) + 1
        try: j['writer'].emit(rec)
        except Exception: pass
        if j.get('sink'):                                   # FEE-ASSET-01: a queue append only - never a lot or state
            try: j['sink'](rec)
            except Exception: pass

    def flush(self, timeout=2.0):
        """Wait (bounded) until every handed-off fill is written to its writer's queue. Never call from an order path."""
        end = _mono() + timeout
        with self.cv:
            while (self.jobs or self.busy) and _mono() < end: self.cv.wait(min(0.05, max(0.0, end - _mono())))
            return not (self.jobs or self.busy)

    def close(self, timeout=2.0):
        """Stop accepting and write EVERY pending record now, once, as cut short: the queued ones and the one whose read
        is still in flight (from its hand-off snapshot) - all before close_fill_writers runs. The in-flight read's later
        result is dropped. Then the worker is waited for (bounded). True when no worker thread remains."""
        end = _mono() + timeout
        with self.cv:
            self.closing = True; left, self.jobs = self.jobs, []; busy = list(self.inflight); self.cv.notify_all()
        for j in left: self._finish(j, cut=True)
        for j in busy: self._finish(j, cut=True, snapshot=True)
        with self.cv:
            while self.busy and _mono() < end: self.cv.wait(min(0.05, max(0.0, end - _mono())))
        if self.thread is not None: self.thread.join(max(0.0, end - _mono()) + 0.3)
        return not (self.thread is not None and self.thread.is_alive())

    def summary(self):
        with self.cv: return dict(self.ctr, queued=len(self.jobs), busy=self.busy, closing=self.closing)


_ENRICHER, _ENRICHER_LOCK = None, threading.Lock()


def fill_enricher():
    """The process-wide enrichment worker (a new one only when none exists or the old one was closed)."""
    global _ENRICHER
    with _ENRICHER_LOCK:
        if _ENRICHER is None or _ENRICHER.closing: _ENRICHER = FillEnricher()
        return _ENRICHER


def close_fill_enricher(timeout=2.0):
    with _ENRICHER_LOCK: en = _ENRICHER
    return True if en is None else en.close(timeout)


atexit.register(close_fill_enricher, 1.0)      # registered after close_fill_writers: runs FIRST at exit (LIFO), so cut-
#                                                short records still reach the fill writer before it closes

LEV_REFUSAL_COOLDOWN_S = 1800     # T03c: after Binance refuses a leverage change, no new change request for this coin for 30 min
LEV_MARGIN_RATIO_MAX = 0.5        # T03c: worst-case account margin ratio (every stop filled) allowed for an above-cap entry
LEV_STOP_SLIP = 1.5               # T03c: every stop loss in that worst case (open lots, reserved orders, the new entry) is 1.5x worse
LEGACY_LEV_EXC_MAKER = ('maker entry saved by older code through the above-cap leverage exception: not re-priced '
                       'on that old approval (no market fallback)')                    # T03c r2 follow-up
LEV_BRACKET_TTL_S = 3600          # T03c r1: a coin's leverage/maintenance bracket schedule is static venue data: cached 1 h
LEV_EXC_RECHECK_S = 60            # T03c r1: while adds are paused by the above-cap exception, re-read the coin's leverage at most once a minute


class LevReject(Exception):
    """T03c r1. The above-cap exception cannot be proven. .check names the failed check (shown in the panel)."""
    def __init__(self, check, why, numbers=None):
        super().__init__(why); self.check, self.numbers = check, numbers or {}


def lev_num(x, name, pos=False, lo=0.0):
    """A finite number >= lo (> 0 with pos). Anything else (None, text, bool, NaN, inf, out of range) raises LevReject."""
    if isinstance(x, bool): raise LevReject('numeric', f'{name} is not a number ({x!r})')
    try: v = float(x)
    except (TypeError, ValueError): raise LevReject('numeric', f'{name} is not a number ({x!r})')
    if not math.isfinite(v) or v < lo or (pos and v <= 0): raise LevReject('numeric', f'{name} is invalid ({x!r})')
    return v


def check_brackets(b):
    """T03c r1. Validate a leverage-bracket schedule (Binance /fapi/v1/leverageBracket, as Futures.leverage_brackets returns
    it): contiguous [floor, cap) tiers from 0, maintenance rate in (0, 1) and non-decreasing, initial leverage >= 1 and
    non-increasing, cum >= 0 and continuous (cum_i = cum_i-1 + floor_i * (mmr_i - mmr_i-1)). Raises ValueError if not."""
    if not isinstance(b, (list, tuple)) or not b: raise ValueError('empty bracket schedule')
    prev = None
    for i, x in enumerate(b):
        try: f, c, m, cum, lv = (float(x[k]) for k in ('floor', 'cap', 'mmr', 'cum', 'lev'))
        except (KeyError, TypeError, ValueError): raise ValueError(f'bracket {i} malformed')
        if not all(math.isfinite(v) for v in (f, c, m, cum, lv)): raise ValueError(f'bracket {i} not finite')
        if not (0 < m < 1 and cum >= 0 and lv >= 1 and c > f >= 0): raise ValueError(f'bracket {i} out of range')
        if prev is None:
            if f != 0: raise ValueError('first bracket does not start at 0')
        else:
            pf, pc, pm, pcum, plv = prev
            if abs(f - pc) > 1e-9 * max(1.0, pc): raise ValueError(f'bracket {i} not contiguous')
            if m < pm or lv > plv: raise ValueError(f'bracket {i} not monotonic')
            if abs(cum - (pcum + f * (m - pm))) > max(1.0, 1e-6 * f): raise ValueError(f'bracket {i} cum not continuous')
        prev = (f, c, m, cum, lv)
    return b


def bracket_maint(b, notional):
    """T03c r1. Maintenance margin of an aggregate symbol notional: notional * mmr - cum of the bracket whose [floor, cap)
    holds it (tier crossing included). Raises ValueError for a malformed schedule or a notional beyond the last tier."""
    check_brackets(b)
    n = float(notional)
    if not math.isfinite(n) or n < 0: raise ValueError(f'invalid notional {notional!r}')
    for x in b:
        if float(x['floor']) <= n < float(x['cap']):
            return max(0.0, n * float(x['mmr']) - float(x['cum']))
    raise ValueError(f'notional {n:.0f} is beyond the last leverage bracket')


def _fin(v, d=4):
    """Rounded finite number or None (status JSON must never carry NaN/inf)."""
    try: v = float(v)
    except (TypeError, ValueError): return None
    return round(v, d) if math.isfinite(v) else None
TF_SEC = {'15m': 900, '1h': 3600, '4h': 14400, '1d': 86400}   # 1d: UTC-midnight daily candles (DAILY-TF-01)
FEE_EST = 0.0005        # taker fee estimate per fill, used for net PnL in the trade history
BE_BUF = 0.0015         # breakeven stops sit just past the average entry so fees are covered
MANUAL_MAX_RISK = 0.05  # manual trades: at most 5% of bot capital at risk
SYM_RE = re.compile(r'^[A-Z0-9]{2,20}USDT$')
CORE8 = ['BTCUSDT', 'ETHUSDT', 'SOLUSDT', 'BNBUSDT', 'XRPUSDT', 'DOGEUSDT', 'LINKUSDT', 'AVAXUSDT']
TOP40 = ['BTCUSDT', 'ETHUSDT', 'SOLUSDT', 'BNBUSDT', 'XRPUSDT', 'DOGEUSDT', 'LINKUSDT', 'AVAXUSDT', 'SANDUSDT', 'ZECUSDT',
         'QNTUSDT', 'WLDUSDT', 'NEARUSDT', 'SUIUSDT', 'UNIUSDT', 'ONEUSDT', 'MOVRUSDT', 'STRKUSDT', 'ZROUSDT', 'ENAUSDT',
         'TAOUSDT', 'AAVEUSDT', 'LTCUSDT', '1000PEPEUSDT', 'MANAUSDT', 'ADAUSDT', 'ONDOUSDT', 'FILUSDT', 'ARBUSDT', 'SUPERUSDT',
         'BCHUSDT', 'DOTUSDT', 'ENJUSDT', 'INJUSDT', 'GALAUSDT', 'ARKUSDT', 'FETUSDT', 'XLMUSDT', 'ETCUSDT', 'APTUSDT']
PY = dict(pyramid=dict(n=1, step_r=1.5, frac=0.5))


def sleeve(id, key, share, risk, max_pos, symbols='all', sides=None, mgmt=None, tf='4h', enabled=True):
    st = S.STRATEGIES[key]
    return dict(id=id, key=key, name=st['name'], enabled=enabled, share=share, risk=risk, max_pos=max_pos,
                symbols=symbols, sides=sides or st['sides'], mgmt=mgmt or {}, tf=tf)


# Ready-made profiles (backtested Sep 2024 -> Oct 2026, $500 start, 10x cap; see Research tab)
PRESETS = {
    'original': dict(name='Original A/B (core 8)', note='What ran first: EMAx|Supertrend + EMAx|Momentum on 8 coins, 3%. Backtest 2024-10-20 to 2026-10-04: $500 -> $3,223, max DD -39%, worst month -7.8%, ~2 trades/week.', bt={'end': 3223, 'dd': -39, 'wm': -7.8, 'wk': 2, 'start': '2024-10-20', 'stop': '2026-10-04', 'engine': 'v3', 'insample': True},
                     sleeves=[sleeve('A', 'ema_st', .5, .03, 4, 'core8'), sleeve('B', 'ema_mom', .5, .03, 4, 'core8')]),
    'calm': dict(name='Calm', note='Lowest risk: 1% per trade, three strategies. Both years positive. Backtest 2024-10-20 to 2026-10-04: $500 -> $1,545, max DD -13%, worst month -3.3%, ~7 trades/week.', bt={'end': 1545, 'dd': -13, 'wm': -3.3, 'wk': 7, 'start': '2024-10-20', 'stop': '2026-10-04', 'engine': 'v3', 'insample': True},
                 sleeves=[sleeve('MOM', 'ema_mom', 1 / 3, .01, 8), sleeve('ST', 'ema_st', 1 / 3, .01, 4, 'core8'),
                          sleeve('DCA', 'dca_dip', 1 / 3, .01, 6)]),
    'balanced': dict(name='Balanced', note='2% per trade with pyramiding on the trend slots. Backtest 2024-10-20 to 2026-10-04: $500 -> $5,925, max DD -29%, worst month -7.3%, ~10 trades/week.', bt={'end': 5925, 'dd': -29, 'wm': -7.3, 'wk': 10, 'start': '2024-10-20', 'stop': '2026-10-04', 'engine': 'v3', 'insample': True},
                     sleeves=[sleeve('MOM', 'ema_mom', 1 / 3, .02, 8, mgmt=PY), sleeve('ST', 'ema_st', 1 / 3, .02, 4, 'core8', mgmt=PY),
                              sleeve('DCA', 'dca_dip', 1 / 3, .02, 6)]),
    'aggressive': dict(name='Aggressive', note='3% per trade, same mix as Balanced. Backtest 2024-10-20 to 2026-10-04: $500 -> $11,917, max DD -39%, worst month -10.8%, ~10 trades/week.', bt={'end': 11917, 'dd': -39, 'wm': -10.8, 'wk': 10, 'start': '2024-10-20', 'stop': '2026-10-04', 'engine': 'v3', 'insample': True},
                       sleeves=[sleeve('MOM', 'ema_mom', 1 / 3, .03, 8, mgmt=PY), sleeve('ST', 'ema_st', 1 / 3, .03, 4, 'core8', mgmt=PY),
                                sleeve('DCA', 'dca_dip', 1 / 3, .03, 6)]),
    'active': dict(name='Active (1h, more trades)', note='1h DCA dip + 1h Breakout/pyramiding on core 8 - many more trades. 6-month test: $500 -> $935, max DD -26%. WARNING: over 4 years of 1h data (2022-08 to 2026-10) it ended $3,947 but with a -50% max drawdown (Monte Carlo: 18% chance of falling below half the start), driven by the 1h breakout slot - prefer Active DCA (1h) or Steady mix.', bt={'end': 935, 'dd': -26, 'wm': -3.4, 'wk': 21, 'start': '2026-04-08', 'stop': '2026-10-04', 'engine': 'v3.1', 'insample': True},
                   sleeves=[sleeve('DCA1H', 'dca_dip', .5, .02, 4, 'core8', tf='1h'), sleeve('BRK1H', 'breakout_pyramid', .5, .02, 4, 'core8', tf='1h')]),
    'boost_active': dict(name='Boost + Active (4h + 1h mix)', note='Boost on 4h with half the capital, Active 1h with the other half (tested side by side). 6-month test 2026-04-08 to 2026-10-04: $500 -> $1,575, max DD -38%, worst month -11%, ~30 trades/week. 4-year test on core 8 (from 2022-09): $500 -> $8,112, max DD -33%; the 1h breakout slot is the weak part - see Steady mix.', bt={'end': 1575, 'dd': -38, 'wm': -11.4, 'wk': 30, 'start': '2026-04-08', 'stop': '2026-10-04', 'engine': 'v3.1', 'insample': True},
                         sleeves=[sleeve('MOM', 'ema_mom', .25, .05, 8, mgmt=PY), sleeve('DCA', 'dca_dip', .25, .05, 6),
                                  sleeve('DCA1H', 'dca_dip', .25, .02, 4, 'core8', tf='1h'), sleeve('BRK1H', 'breakout_pyramid', .25, .02, 4, 'core8', tf='1h')]),
    'steady_mix': dict(name='Steady mix (4h trend, bull-filtered + 1h DCA)', note='Half the capital: Balanced with the trend slots only trading while BTC is above its 200-day average; other half: 1h DCA dip on core 8 at 2%. Long test on core 8 coins 2022-09-04 to 2026-10-04 (incl. the FTX crash): $500 -> $4,015, max DD -15%, worst month -7.3%. Not yet tested on 40 coins for the 1h half.', bt={'end': 4015, 'dd': -15, 'wm': -7.3, 'wk': 15, 'start': '2022-09-04', 'stop': '2026-10-04', 'engine': 'v3.1', 'insample': True},
                       sleeves=[dict(sleeve('MOM', 'ema_mom', 1 / 6, .02, 8, mgmt=PY), when='bull'), dict(sleeve('ST', 'ema_st', 1 / 6, .02, 4, 'core8', mgmt=PY), when='bull'),
                                sleeve('DCA', 'dca_dip', 1 / 6, .02, 6), sleeve('DCA1H', 'dca_dip', .5, .02, 4, 'core8', tf='1h')]),
    'active_dca': dict(name='Active DCA (1h)', note='Only the 1h DCA dip slot of Active (the 1h breakout slot caused most of Active\'s losses over 4 years). Core 8, 2%. Long test 2022-09-03 to 2026-10-04: $500 -> $4,637, max DD -26%, worst month -13.6%, ~12 trades/week; positive every year incl. late 2022.', bt={'end': 4637, 'dd': -26, 'wm': -13.6, 'wk': 12, 'start': '2022-09-03', 'stop': '2026-10-04', 'engine': 'v3.1', 'insample': True},
                       sleeves=[sleeve('DCA1H', 'dca_dip', 1.0, .02, 4, 'core8', tf='1h')]),
    'boost': dict(name='Boost (short-term, high risk)', note='5% per trade. For short sprints only - deep drawdowns. Backtest 2024-10-20 to 2026-10-04: $500 -> $23,598, max DD -54%, worst month -27.8%, ~9 trades/week.', bt={'end': 23598, 'dd': -54, 'wm': -27.8, 'wk': 9, 'start': '2024-10-20', 'stop': '2026-10-04', 'engine': 'v3', 'insample': True},
                  sleeves=[sleeve('MOM', 'ema_mom', .5, .05, 8, mgmt=PY), sleeve('DCA', 'dca_dip', .5, .05, 6)]),
}

# FBL-BT01 / audit AUD-06a (owner decision 2026-10-07: relabel, do not hide): every profile with a DCA slot was
# backtested before the intrabar path fix (basket TP after a safety order was tested against the same candle's earlier
# extreme). Its quoted numbers are kept but marked UNVERIFIED everywhere they are shown, until they are re-validated with
# the fixed backtester (and BT02 exchange filters). No default, slot or number is changed here.
UNVERIFIED_BT01 = ('UNVERIFIED - these numbers come from the old backtester (before the FBL-BT01 fix). A corrected re-run '
                   'of the 1h DCA slot was far worse (profit factor about 0.8). Do not rely on them until re-validated.')
UNVERIFIED_NOTE = 'UNVERIFIED (old backtest, see the warning): '
for _p in PRESETS.values():
    if any(_s['key'] == 'dca_dip' for _s in _p['sleeves']):
        _p['bt']['unverified'] = UNVERIFIED_BT01; _p['bt']['verified'] = False
        if not _p['note'].startswith(UNVERIFIED_NOTE): _p['note'] = UNVERIFIED_NOTE + _p['note']
del _p

# BREADTH-01 B2 (Codex rulings): an AUTOMATIC PAPER rotation so every accepted family gets entry opportunities, six slots at
# a time. SETTINGS['SLEEVES'] holds one slot per registry strategy (all of them, always), so every open lot keeps its own
# slot - stop, exits, adds and management run exactly as for any slot. The rotation only decides which slots are ELIGIBLE
# FOR NEW ENTRIES: the active group is a pure function of UTC time (no stored counter, restart-safe). Not in PRESETS (no
# backtest/UI/governor loop over it); PAPER/testnet only - in live mode every entry of this profile is refused (fail closed).
ROTATION_PRESET = 'breadth_rotation'
ROTATION_NAME = 'Breadth rotation (PAPER, 6 slots at a time)'
ROTATION_PERIOD_S = 8 * 3600           # active group advances every 8 h (00/08/16 UTC): 3 groups -> each gets an entry window daily (Cowork 6187025398)
ROTATION_MAX_ACTIVE = 6                # Codex ruling 2: at most 6 active slots, equal shares
BREADTH_RISK, BREADTH_MAX_POS = 0.02, 4
BREADTH_FAMILIES = ('Trend', 'Momentum', 'Range', 'Breakout', 'Scalp', 'Rotation', 'Dip-DCA')
BREADTH_FAMILY = {'ema_st': 'Trend', 'ema_mom': 'Trend', 'donchian_ens': 'Trend', 'exp_trend': 'Trend',
                  'pullback_rsi': 'Momentum', 'hot_coin': 'Momentum',
                  'exp_range': 'Range', 'exp_vwaprev': 'Range',
                  'breakout_pyramid': 'Breakout', 'squeeze_tp': 'Breakout', 'bear_breakdown': 'Breakout',
                  'exp_breakout': 'Breakout', 'exp_structure': 'Breakout',
                  'exp_scalp': 'Scalp', 'rotation': 'Rotation', 'dca_dip': 'Dip-DCA',
                  'exp_mom_short': 'Momentum', 'exp_rip_sell_dca': 'Dip-DCA'}   # unknown keys -> 'Other' (still rotated)
# Codex ruling 3: long-default strategies whose signal function already emits both sides run 'both' in PAPER; every other
# strategy keeps its registry sides (dca_dip / hot_coin long, bear_breakdown short; rotation shorts need params.shorts).
BREADTH_BOTH = frozenset({'ema_st', 'ema_mom', 'donchian_ens', 'breakout_pyramid', 'squeeze_tp', 'pullback_rsi'})
BREADTH_ALL_SYMBOLS = frozenset({'rotation', 'hot_coin'})          # cross-sectional ranks: whole universe, others core 8
RESEARCH_ONLY_KEYS = frozenset(k for k, st in S.STRATEGIES.items() if st.get('research_only'))
# SCALP-4 (PAPER): four 15m scalp strategies run as INDEPENDENT slots of the breadth rotation profile. They are NOT part of
# the 6-slot rotation: breadth_groups() leaves their keys out (so the existing groups / schedule stay byte-identical) and a
# scalp slot is eligible for new entries whenever its own `enabled` flag is on. PAPER/testnet only: every new entry of a
# scalp strategy is refused in live mode, whatever the profile (scalp_block). Default enabled: False (Codex ruling
# 6212617801: negative dev evidence) - the owner switches each slot on in PAPER; sized small (1 % risk on a 1/6 share, max 2 open).
SCALP_SLOTS = {'SC-RANGE': 'range_scalp', 'SC-FAILBRK': 'failed_breakout_scalp', 'SC-MBURST': 'momentum_burst_scalp',
               'SC-QBANK': 'quick_bank_runner'}                    # slot id (<= 12 chars) -> strategy key
SCALP_KEYS = frozenset(SCALP_SLOTS.values())
SCALP_SHARE, SCALP_RISK, SCALP_MAX_POS, SCALP_DEFAULT_ENABLED = 1 / 6, 0.01, 2, False


def scalp_sleeves():
    """The four PAPER scalp slots (core 8, both sides, the strategy's own timeframe), in SCALP_SLOTS order."""
    return [sleeve(i, k, SCALP_SHARE, SCALP_RISK, SCALP_MAX_POS, 'core8', sides='both', tf=S.STRATEGIES[k].get('tf', '15m'),
                   enabled=SCALP_DEFAULT_ENABLED) for i, k in SCALP_SLOTS.items()]


def with_scalp_slots(sleeves):
    """(sleeves + the missing scalp slots, ids added). Existing entries are returned as the SAME objects, untouched; a slot
    is missing when no slot carries its id. Idempotent."""
    have = {x.get('id') for x in sleeves or []}
    add = [x for x in scalp_sleeves() if x['id'] not in have]
    return list(sleeves or []) + add, [x['id'] for x in add]


# FACTORY-CAND-01 (Codex 96-h factory, #13 6442094571): isolated PAPER candidate slots. Each is the exact sleeve its factory
# packet ran (strategy key, side, 1 % risk, max 4 open, frozen default mgmt, the fixed-18 universe, 4h). Like SCALP-4 they
# are independent of the rotation and default OFF (Integration switches one on after its parity gate); PAPER/testnet only.
# A candidate never shares a coin with another slot's open lot (isolated attribution and protection), and candidate_guard
# switches it off - its open lots stay protected and managed - when one of them loses exchange protection or a closed
# trade's costs stay unmeasured past CANDIDATE_COST_PENDING_S.
CAND_FIXED18 = ('BTCUSDT', 'ETHUSDT', 'ZECUSDT', 'SOLUSDT', 'XRPUSDT', 'NEARUSDT', 'DOGEUSDT', 'UNIUSDT', 'SUIUSDT', 'QNTUSDT',
                'BNBUSDT', 'LSKUSDT', 'ENAUSDT', '1000PEPEUSDT', 'WLDUSDT', 'ADAUSDT', 'AVAXUSDT', 'LINKUSDT')
PRESET_FROZEN = ('profile changes are refused while the F01 canary is staged - the C-F01 card is frozen '
                 '(roll back C-F01 through /api/sleeves; Integration recovers the canary)')   # FACTORY-F01-ACT-01
CANDIDATE_SLOTS = {'C-F01': ('ema_mom', 'long'), 'C-F02': ('exp_trend', 'long')}     # slot id -> (strategy key, side)
# Correlated candidates share ONE position cap (Codex 6443422894: F01/F02 share 131 fills, Jaccard 0.655 - one family, never
# two full independent risk budgets)
CANDIDATE_FAMILY = {'C-F01': 'trend_long', 'C-F02': 'trend_long'}
# FACTORY-CAND-02 (Codex ruling 6507748888): the family fails closed as ONE unit (any member's drift / protection / accounting
# disable switches every enabled member off), its enabled members keep CANDIDATE_SLOTS priority order (C-F01 before C-F02) in
# SLEEVES, and the symbol list is pinned in order. OQ4: C-F01-only policy - every slot stays default OFF.
CANDIDATE_CARD = ('key', 'sides', 'risk', 'max_pos', 'symbols', 'mgmt', 'tf')      # fields a slot may not drift from
CANDIDATE_SHARE, CANDIDATE_RISK, CANDIDATE_MAX_POS, CANDIDATE_DEFAULT_ENABLED = 1 / 6, 0.01, 4, False
CANDIDATE_COST_PENDING_S = 6 * 3600
# FACTORY-CAND-02 (Codex 6508164005): state[CANDIDATE_PENDING_KEY] = {row id: {sleeve, symbol, closed}} - a durable index of
# candidate closes whose costs were still pending when they closed. History keeps only the newest 3000 rows, so the index is
# what holds an unresolved close past its eviction (and across restarts). Set in _finish, cleared once the row settles
# (measured, or the operator's FILL-PNL-02 acknowledgement); an evicted entry fails closed on its stored close time.
CANDIDATE_PENDING_KEY = 'candidate_cost_pending'
CANDIDATE_STOP_FAIL = ('restoring', 'owner_check')     # a stop Binance does not hold (re-checks alone do not disable)


def candidate_sleeves():
    """The PAPER factory candidate slots, in CANDIDATE_SLOTS order."""
    return [sleeve(i, k, CANDIDATE_SHARE, CANDIDATE_RISK, CANDIDATE_MAX_POS, list(CAND_FIXED18), sides=sd,
                   enabled=CANDIDATE_DEFAULT_ENABLED) for i, (k, sd) in CANDIDATE_SLOTS.items()]


def with_candidate_slots(sleeves):
    """(sleeves + the missing candidate slots, ids added); existing entries untouched, idempotent (as with_scalp_slots)."""
    have = {x.get('id') for x in sleeves or []}
    add = [x for x in candidate_sleeves() if x['id'] not in have]
    return list(sleeves or []) + add, [x['id'] for x in add]


def candidate_owner(x, key=None):
    """The slot that owns a lot / row / working entry (its sleeve, an unconfirmed entry's plan slot, else its 'UE|<slot>|..'
    key). Candidate-owned activity is sized and attributed outside the PAPER / TRUE books (Codex 6444251851)."""
    sid = (x or {}).get('sleeve') or (((x or {}).get('plan') or {}).get('sl') or {}).get('id')
    if not sid and key and str(key).startswith('UE|') and str(key).count('|') >= 2: sid = str(key).split('|')[1]
    return sid


def candidate_owned(x, key=None):
    return candidate_owner(x, key) in CANDIDATE_SLOTS


# TRADFI-01 T4 (Codex ruling c + 6186554256 mapping): with S['TRADFI_ENABLED'] (PAPER only) the SAME rotation gains these
# slots - one rotation, max six active. Symbol tiers resolve to [] whenever TRADFI is off, so a stale slot never trades.
TRADFI_RANGE_STOCKS = ('SPYUSDT', 'QQQUSDT', 'AMZNUSDT', 'METAUSDT', 'GOOGLUSDT', 'MUUSDT')     # mega caps (no high beta)
TRADFI_TIERS = ('gold', 'stocks12', 'tradfi', 'tradfi_mom', 'tradfi_range')
TRADFI_SLOTS = {'TF-TREND': dict(key='ema_st', symbols='tradfi'),              # gold + 12 stocks
                'TF-BRK': dict(key='breakout_pyramid', symbols='tradfi'),      # gold + 12 stocks
                'TF-MOM': dict(key='ema_mom', symbols='tradfi_mom'),            # 12 stocks (gold: trend/breakout/range only)
                'TF-RANGE': dict(key='exp_vwaprev', symbols='tradfi_range')}   # gold + mega caps; range gate (RG) in the signal
# strategy keys a NEW automatic entry may use per TradFi class (any slot, incl. hand-made symbol lists). No DCA anywhere.
TRADFI_KEYS_GOLD = frozenset({'ema_st', 'breakout_pyramid', 'exp_vwaprev', 'exp_range'})
TRADFI_KEYS_MEGA = frozenset({'ema_st', 'breakout_pyramid', 'ema_mom', 'exp_vwaprev', 'exp_range'})
TRADFI_KEYS_HIGH_BETA = frozenset({'ema_st', 'breakout_pyramid', 'ema_mom'})
# Codex ruling d: XAUUSDT + PAXGUSDT share ONE budget (risk / notional / positions), checked before every gold entry.
GOLD_FAMILY_MAX_POS = 2                 # at most one long + one (hedge) short across the pair
GOLD_FAMILY_RISK_EQ = 0.01              # open gold risk_usd + new risk <= 1 % of equity
GOLD_FAMILY_NOTIONAL_SLOTS = 1          # open gold notional + new <= MAX_LEVERAGE x equity x this / ROTATION_MAX_ACTIVE


def tradfi_tier_symbols(tier):
    gold, stocks = list(TU.TRADFI_GOLD), list(TU.TRADFI_STOCKS)
    return dict(gold=gold, stocks12=stocks, tradfi=gold + stocks, tradfi_mom=stocks,
                tradfi_range=gold + list(TRADFI_RANGE_STOCKS))[tier]


def _bfam(k):
    return BREADTH_FAMILY.get(TRADFI_SLOTS[k]['key'] if k in TRADFI_SLOTS else k, 'Other')


def breadth_groups(keys=None, tradfi=False):
    """Deterministic groups of <= ROTATION_MAX_ACTIVE strategy keys. Keys are ordered by family, then dealt round-robin
    into ceil(n / 6) groups, so each family is spread across the groups and group sizes differ by at most one.
    tradfi=True (TRADFI-01 T4) adds the TRADFI_SLOTS ids to the same pool."""
    keys = (sorted(k for k in S.STRATEGIES if k not in SCALP_KEYS and k not in RESEARCH_ONLY_KEYS) +
            (sorted(TRADFI_SLOTS) if tradfi else [])) \
        if keys is None else list(keys)                  # SCALP-4: scalp slots are independent, never in a rotation group
    fo = {f: i for i, f in enumerate(BREADTH_FAMILIES)}
    order = sorted(keys, key=lambda k: (fo.get(_bfam(k), len(fo)), k))
    n = max(1, -(-len(order) // ROTATION_MAX_ACTIVE))
    return [order[i::n] for i in range(n)]


def breadth_id(key):
    return key[:12]                                     # app.validate_sleeve: [A-Za-z0-9_-]{1,12}


# Rotation management overlay (PAPER): per strategy key, the profit-capture overrides a breadth slot keeps as its sleeve
# `mgmt`. Setting ROTATION_MGMT_OVERLAY = {strategy_key: {be_r, tp1_r, tp1_frac, max_bars}}. Only these four keys; the
# bounds and the 0 = off rule are app.MG_NUM / app.clean_mgmt's (tests/test_rotation_mgmt_overlay pins them equal).
ROTATION_MGMT_KEYS = dict(be_r=(0.1, 50), tp1_r=(0.1, 50), tp1_frac=(0.05, 1), max_bars=(1, 5000))
# Strategy keys whose NEW automatic entries the PAPER breadth rotation refuses (Codex 6207997736, 2026-10-16: exp_structure
# has no pre-cost edge on the dev window and loses in every quarter/regime/side). Open lots keep full management (stops,
# exits, adds); the strategy stays registered and research-visible.
ROTATION_ENTRY_DISABLED = frozenset({'exp_structure'})
ROTATION_OVERLAY_STRATS = frozenset({'exp_trend', 'exp_range', 'exp_breakout', 'exp_scalp', 'exp_structure', 'exp_vwaprev'})


def clean_rotation_overlay(ov):
    """Validated copy of a ROTATION_MGMT_OVERLAY ({strategy_key: mgmt}); raises ValueError on anything else."""
    if not isinstance(ov, dict): raise ValueError('rotation management overlay must be an object')
    out = {}
    for key, m in ov.items():
        if not isinstance(key, str) or key not in S.STRATEGIES: raise ValueError(f'rotation overlay: unknown strategy {str(key)[:30]!r}')
        if key not in ROTATION_OVERLAY_STRATS:
            raise ValueError(f'rotation overlay: {key} is not one of the experimental keys ({", ".join(sorted(ROTATION_OVERLAY_STRATS))})')
        if not isinstance(m, dict): raise ValueError(f'rotation overlay {key}: management must be an object')
        g = {}
        for k, v in m.items():
            if k not in ROTATION_MGMT_KEYS:
                raise ValueError(f'rotation overlay {key}: {str(k)[:20]!r} is not allowed (only {", ".join(ROTATION_MGMT_KEYS)})')
            if v is None: continue
            if isinstance(v, bool): raise ValueError(f'rotation overlay {key}.{k} must be a number')
            if k in ('be_r', 'tp1_r', 'max_bars') and v in (0, '0', 0.0): g[k] = 0; continue      # 0 = off (clean_mgmt)
            try: x = float(v)
            except (TypeError, ValueError): raise ValueError(f'rotation overlay {key}.{k} must be a number')
            lo, hi = ROTATION_MGMT_KEYS[k]
            if not (lo <= x <= hi) or x != x: raise ValueError(f'rotation overlay {key}.{k} must be between {lo} and {hi}')
            g[k] = x
        if g: out[key] = g
    return out


def rotation_overlay_from(sleeves):
    """The per-key overlay held by a sleeve list (the owner's custom sleeves, or a rotation already carrying one):
    every non-empty `mgmt` of the six experimental keys (ROTATION_OVERLAY_STRATS), by strategy key; a mgmt on any other
    key is ignored with a warning. Refused (ValueError) on a disallowed key/value or on two slots of the same key with
    different management."""
    ov = {}
    for sl in sleeves or []:
        m = sl.get('mgmt') or {}
        if not m: continue
        if sl.get('key') not in ROTATION_OVERLAY_STRATS:
            log.warning(f"rotation overlay: management of slot {str(sl.get('id'))[:12]} ({str(sl.get('key'))[:30]}) not carried "
                        '- only the six experimental keys keep overrides in the rotation')
            continue
        c = clean_rotation_overlay({sl.get('key'): m}).get(sl.get('key'), {})
        if sl['key'] in ov and ov[sl['key']] != c:
            raise ValueError(f"rotation overlay: slots of {sl['key']} carry different management - make them equal first")
        if c: ov[sl['key']] = c
    return ov


def breadth_sleeves(tradfi=False, overlay=None):
    """One slot per registry strategy; share = 1 / size of its group (equal shares within the active group).
    tradfi=True also builds the TRADFI_SLOTS (TRADFI-01 T4). overlay = a validated ROTATION_MGMT_OVERLAY: a slot whose
    strategy key is in it gets that management as its `mgmt`; every other slot stays defaults-only."""
    out = []
    for g in breadth_groups(tradfi=tradfi):
        for k in g:
            if k in TRADFI_SLOTS:
                key = TRADFI_SLOTS[k]['key']; st = S.STRATEGIES[key]
                out.append(sleeve(k, key, 1 / len(g), BREADTH_RISK, BREADTH_MAX_POS, TRADFI_SLOTS[k]['symbols'],
                                  sides='both' if key in BREADTH_BOTH else st['sides'], tf=st.get('tf', '4h')))
                continue
            st = S.STRATEGIES[k]
            out.append(sleeve(breadth_id(k), k, 1 / len(g), BREADTH_RISK, BREADTH_MAX_POS,
                              'all' if k in BREADTH_ALL_SYMBOLS else 'core8',
                              sides='both' if k in BREADTH_BOTH else st['sides'], tf=st.get('tf', '4h')))
    for x in out:
        if x['key'] in (overlay or {}): x['mgmt'] = copy.deepcopy(overlay[x['key']])
    out = with_scalp_slots(out)[0]                      # SCALP-4: independent PAPER scalp slots after the rotation slots
    ids = [x['id'] for x in out]
    assert len(set(ids)) == len(ids), 'breadth slot ids collide'
    return out


def rotation_at(ts=None, tradfi=False):
    """The rotation at unix time ts (default now): active group index, its slot ids/keys/families, window start / next switch."""
    groups = breadth_groups(tradfi=tradfi)
    t = int(time.time() if ts is None else ts)
    epoch = t // ROTATION_PERIOD_S
    idx = epoch % len(groups)
    iso = lambda s: datetime.fromtimestamp(s, timezone.utc).isoformat(timespec='seconds')
    return dict(index=idx, groups=len(groups), keys=list(groups[idx]), active=[breadth_id(k) for k in groups[idx]],
                families=sorted({_bfam(k) for k in groups[idx]}), share=round(1 / len(groups[idx]), 6),
                since=iso(epoch * ROTATION_PERIOD_S), next_switch=iso((epoch + 1) * ROTATION_PERIOD_S),
                period_h=ROTATION_PERIOD_S // 3600)

GLOBAL_DEFAULTS = dict(COMPOUND=False, CAP_SINCE='', CAP_ADJ=[], CAP_CYCLES=[], TELEGRAM_ON=False, TELEGRAM_CHAT='', MAX_LEVERAGE=10, DAILY_LOSS_HALT=0.03, PEAK_DD_FLATTEN=0.10, CAPITAL_CAP=500.0,   # CAPS-01: policy defaults
                       ENTRIES_PAUSED=False, AI_FILTER=False, PRESET='original', ROTATION_MGMT_OVERLAY={},
                       UNIVERSE=list(TOP40), SYMBOLS_ON={}, RUN_IN_BACKGROUND=True,
                       MARKET_COLLECTOR=True,         # observe-only public market-data collector (market_collector.py); owner: collect now
                       # v3.1 - all off by default (risk rules only WARN: they log, never block, until set to 'enforce')
                       ENTRY_ORDER='market', MAKER_FALLBACK=True, MAKER_REPRICE=3, MAKER_WAIT_S=40, FEE_MAKER=0.0002,
                       # PAPER fee-economics gate. Off by default for backward compatibility; the five-book experiment
                       # enables it explicitly. One stop-risk dollar must cover at least FEE_EDGE_MULT x conservative
                       # round-trip fees + slippage, otherwise turnover has no room to pay for itself.
                       FEE_EDGE_GATE=False, FEE_EDGE_MULT=3.0,
                       PAPER_BOOKS=False, PAPER_BOOK_CAP=2000.0, TRUE_BOOKS=False,
                       STRATEGY_SHADOW=False,        # TRUE-BOOK-02 observer (PAPER only, observe only)
                       PUMP_GUARD={}, RISK_RULES={}, GOVERNOR=dict(mode='off', rules=[]),
                       CTRL_BIAS='neutral', CTRL_RISK='max_test',   # CTRL-01-LITE (default = today's behaviour)
                       # ML-SHADOW-01: observation-only decision/label ledger (engine) + the report-only Claude analyst (app).
                       # Both OFF by default; independent of AI_FILTER; nothing in trading code ever reads their output.
                       ML_SHADOW=False, CLAUDE_SHADOW_ANALYST=False, CLAUDE_SHADOW_MODEL=_SHADOW_MODEL,
                       CLAUDE_DAILY_BUDGET_USD=18.0, CLAUDE_MONTHLY_BUDGET_USD=198.0,   # USD ceilings, not expected spend
                       AI_SCAN=False)    # AI-SCAN-01: read-only /api/ai_scan report (PAPER only); OFF = {on:false, rows:[]}

# Portfolio risk rules: mode 'off' | 'warn' (log + 'WARNING:' entry on the missed list, still trades) | 'enforce' (entry refused)
RISK_RULE_DEFAULTS = dict(
    coin_cap=dict(mode='warn', x=3.0),                 # total notional on one coin (all slots) <= x * bot capital
    open_risk_cap=dict(mode='enforce', pct=2.5),       # open risk to stops incl. the new trade <= pct % of bot capital (CAPS-01)
    correlated_cap=dict(mode='warn', n=3, rho=0.8),    # < n open same-direction trades on coins correlated > rho with the new coin
    btc_breaker=dict(mode='warn', pct=5.0, hours=4.0, tighten=False, dca='pause'),   # BTC moved > pct % in the last hour -> pause `hours`;
    #   while it is active (enforce): no pyramid adds; DCA safety orders follow the lot's policy pause / half_size / continue_plan
    funding_filter=dict(mode='warn', rate=0.001))      # no longs when funding > rate, no shorts when < -rate
# CAPS-01 (owner policy, moe 16 Nov 2026): the loosest risk caps any trading account may run with. A setting that is
# missing takes the defaults above (which equal this policy); a setting that is LOOSER - or an open-risk cap that only
# warns - refuses every new entry and add with a named reason (Engine.risk_caps_block). Exits, stops and the management
# of open positions are never blocked by it.
RISK_CAP_POLICY = dict(open_risk_pct=2.5, daily_loss_halt=0.03, peak_dd_flatten=0.10)


def _finite_num(v):
    """CAPS-01 r5: a finite float (bool / non-number / NaN / inf -> None)."""
    if isinstance(v, bool): return None
    try: f = float(v)
    except (TypeError, ValueError): return None
    return f if math.isfinite(f) else None

OPEN_RISK_UNKNOWN = ('open risk of a pending entry / add cannot be computed (missing stop distance, price or size) - '
                     'no new risk until it is resolved')
_REAL_FUTURES = Futures                                 # CAPS-01: the real Binance client, captured before any test/replay swap
GOV_COOLDOWN_S = 24 * 3600                             # minimum time between two automatic profile switches
GOV_MULT_MAX = 2.0                                     # martingale-style recovery (risk_mult > 1) is capped here

# CTRL-01-LITE: two GLOBAL controls for NEW automatic entries only (after a genuine strategy signal). Both can only
# shrink or disable an entry the strategy already signalled - every multiplier is <= 1, nothing is added or flipped.
# Direction Bias: (long x, short x). Risk: per-trade % at a sleeve risk of CTRL_RISK_BASE_PCT (today's 2 % PAPER
# setting). Applied as a RATIO to each sleeve's own `risk` (factor = level % / 2 %), so Maximum Test is exactly x1.0 for
# every sleeve value and Neutral + Maximum Test reproduces the pre-CTRL-01 sizing bit for bit. Every existing ceiling
# (leverage cap, exchange minimum, risk rules, exposure proof, prop/FUNDED-style rules) applies after the scaling.
CTRL_BIAS = {'strong_bearish': ('Strong Bearish', 0.0, 1.0), 'bearish': ('Bearish', 0.5, 1.0),
             'neutral': ('Neutral', 1.0, 1.0), 'bullish': ('Bullish', 1.0, 0.5), 'strong_bullish': ('Strong Bullish', 1.0, 0.0)}
CTRL_RISK = {'low': ('Low', 0.5), 'medium': ('Medium', 1.0), 'high': ('High', 1.5), 'max_test': ('Maximum Test', 2.0)}
CTRL_RISK_BASE_PCT = 2.0
CTRL_DEFAULT = dict(CTRL_BIAS='neutral', CTRL_RISK='max_test')
_CTRL_MISSING = object()


def ctrl_validate(bias, risk):
    """Strict check for the panel API: raises ValueError on an unknown level."""
    if bias not in CTRL_BIAS: raise ValueError('direction bias must be one of: ' + ', '.join(CTRL_BIAS))
    if risk not in CTRL_RISK: raise ValueError('risk must be one of: ' + ', '.join(CTRL_RISK))
    return bias, risk


def ctrl_norm(bias=_CTRL_MISSING, risk=_CTRL_MISSING):
    """Lenient disk migration. A pre-feature missing risk preserves today's behaviour; corrupt risk fails down to Low."""
    b = bias if isinstance(bias, str) and bias in CTRL_BIAS else CTRL_DEFAULT['CTRL_BIAS']
    r = CTRL_DEFAULT['CTRL_RISK'] if risk is _CTRL_MISSING else (risk if isinstance(risk, str) and risk in CTRL_RISK else 'low')
    return b, r


def ctrl_effect(bias, risk, sleeves=None):
    """THE one function for both the panel preview and the engine: what the controls do to a new automatic entry.
    -> dict(bias, risk, labels, long_mult, short_mult, risk_pct, risk_factor, long_factor, short_factor, sleeves=[...])
    long_factor / short_factor multiply the sleeve's risk fraction (and so the risk-sized quantity); 0 = skip."""
    bias, risk = ctrl_validate(bias, risk)
    bl, lm, sm = CTRL_BIAS[bias]; rl, rp = CTRL_RISK[risk]
    rf = rp / CTRL_RISK_BASE_PCT
    out = dict(bias=bias, risk=risk, bias_label=bl, risk_label=rl, long_mult=lm, short_mult=sm, risk_pct=rp,
               risk_factor=rf, long_factor=rf * lm, short_factor=rf * sm, sleeves=[])
    for sl in sleeves or []:
        base = float(sl.get('risk') or 0.0) * 100
        out['sleeves'].append(dict(id=sl.get('id'), base_risk_pct=round(base, 6), long_risk_pct=round(base * rf * lm, 6),
                                   short_risk_pct=round(base * rf * sm, 6)))
    return out


def ctrl_table(sleeves=None):
    """Every bias x risk combination, from ctrl_effect (the panel previews the chosen one before save)."""
    return {f'{b}|{r}': ctrl_effect(b, r, sleeves) for b in CTRL_BIAS for r in CTRL_RISK}


def now_utc():
    return datetime.now(timezone.utc)


def _egypt_offset(t):
    """Fallback when no tz database is available: Egypt is UTC+2, UTC+3 from the last Friday of April to the last Thursday of October."""
    def last_wd(y, m, wd):
        d = datetime(y, m + 1, 1) - timedelta(days=1) if m < 12 else datetime(y, 12, 31)
        return d - timedelta(days=(d.weekday() - wd) % 7)
    # DST starts at local midnight in winter time (UTC+2) and ends at local midnight in summer time (UTC+3)
    y = t.year
    start, end = last_wd(y, 4, 4), last_wd(y, 10, 3) + timedelta(days=1)
    return timedelta(hours=3) if start.date() <= (t + timedelta(hours=2)).date() and (t + timedelta(hours=3)).date() < end.date() else timedelta(hours=2)


try:
    from zoneinfo import ZoneInfo
    CAIRO = ZoneInfo('Africa/Cairo')
except Exception:          # no tzdata on this machine
    CAIRO = None


def cairo_now():
    t = now_utc()
    if CAIRO is not None: return t.astimezone(CAIRO)
    return (t + _egypt_offset(t)).replace(tzinfo=None)


def trading_day():
    """The bot's trading day (daily loss halt, daily summary) runs midnight-to-midnight Cairo time, DST-aware."""
    return cairo_now().date().isoformat()


def cairo_day_start_utc(day=None):
    """UTC instant at midnight starting a Cairo calendar day.

    Do not derive this as ``next_reset - 24h``: the Cairo day where DST ends is 25 hours long.
    """
    d = datetime.fromisoformat(day).date() if isinstance(day, str) else (day or cairo_now().date())
    local = datetime.combine(d, datetime.min.time())
    if CAIRO is not None:
        return local.replace(tzinfo=CAIRO).astimezone(timezone.utc)
    for hours in (2, 3):
        candidate = (local - timedelta(hours=hours)).replace(tzinfo=timezone.utc)
        if _egypt_offset(candidate) == timedelta(hours=hours):
            return candidate
    # Egypt advances at local midnight: on the spring transition date 00:00 is
    # nonexistent.  ZoneInfo(fold=0) maps that boundary to 22:00Z, the first
    # real instant of the Cairo day.  Preserve the same result without tzdata.
    return (local - timedelta(hours=2)).replace(tzinfo=timezone.utc)


def next_reset_utc():
    c = cairo_now()
    return cairo_day_start_utc(c.date() + timedelta(days=1)).isoformat(timespec='seconds')


SAVE_RETRY_S = (0.05, 0.1, 0.25, 0.5)   # AUD-05: os.replace on Windows fails with PermissionError while another process
#                                         (antivirus, indexer, a viewer) holds the target - retried this long, then raised


class CorruptFile(ValueError):
    """AUD-05: a JSON file is present but empty, truncated, not JSON or of the wrong top-level type."""


def _replace_retry(src, dst):
    for d in SAVE_RETRY_S + (None,):
        try:
            os.replace(src, dst); return
        except PermissionError:
            if d is None: raise
            _sleep(d)


def _fsync_dir(d):
    if os.name == 'nt': return                   # Windows cannot open a directory for fsync; NTFS journals the rename
    try:
        fd = os.open(d or '.', os.O_RDONLY)
        try: os.fsync(fd)
        finally: os.close(fd)
    except OSError:
        pass


def _dump(obj, f, strict):
    """strict (safety files): canonical - sorted keys, no NaN/Infinity, no silent coercion of unsupported values (a set,
    a datetime, a numpy integer ... raises TypeError and nothing is written). Non-strict (aux / backtest files): as before."""
    if strict: json.dump(obj, f, indent=2, sort_keys=True, allow_nan=False)
    else: json.dump(obj, f, indent=2, default=str)


def _write_durable(path, obj, strict=False):
    """AUD-05: serialise `obj` into a temp file in the same folder, flush + fsync, then atomically replace `path`. A failure at
    any point (unsupported value, disk full, a held file) leaves the previous `path` exactly as it was (never a partially
    written target) and removes the temp file."""
    tmp = f'{path}.{os.getpid()}-{threading.get_ident()}.tmp'
    try:
        with open(tmp, 'w', encoding='utf-8', newline='') as f:
            _dump(obj, f, strict); f.flush(); os.fsync(f.fileno())
        _replace_retry(tmp, path)
    except BaseException:
        try: os.remove(tmp)
        except OSError: pass
        raise
    _fsync_dir(os.path.dirname(path))


def read_json(path, kind=None):
    """AUD-05: strict read. Raises CorruptFile for an empty / truncated / non-JSON / wrong-type file, OSError if unreadable."""
    with open(path, 'rb') as f: raw = f.read()
    try: txt = raw.decode('utf-8-sig')             # a BOM (Notepad) is not damage
    except UnicodeDecodeError: raise CorruptFile('not UTF-8 text') from None
    if not txt.strip(): raise CorruptFile('empty file')
    try: obj = json.loads(txt)
    except ValueError as ex: raise CorruptFile(f'not valid JSON ({str(ex)[:80]})') from None
    if kind is not None and not isinstance(obj, kind):
        raise CorruptFile(f'top level is {type(obj).__name__}, expected {kind.__name__}')
    return obj


def read_json_retry(path, kind=None):
    """AUD-05 r1: read_json, with an OSError (sharing violation from antivirus / an indexer) retried on the same backoff
    as a replace. CorruptFile and a missing file are never retried; a persistent OSError is raised."""
    for d in SAVE_RETRY_S + (None,):
        try:
            return read_json(path, kind)
        except (CorruptFile, FileNotFoundError):
            raise
        except OSError:
            if d is None: raise
            _sleep(d)


SECRET_SETTING_KEYS = ('TELEGRAM_TOKEN',)        # AUD-05 r2: secrets live only in the encrypted config, never in settings


def scrub_secrets(doc):
    """A copy of a settings-like dict without secret keys (anything else is returned unchanged)."""
    return {k: v for k, v in doc.items() if k not in SECRET_SETTING_KEYS} if isinstance(doc, dict) else doc


def save_json(path, obj, backup=False, strict=False):
    """Durable JSON write (AUD-05): temp file + fsync + atomic replace (a bad object or a failed write never touches the
    target). strict=True: canonical serialisation (sorted keys, no NaN, no coercion). backup=True first keeps the previous
    file as `<path>.bak` (also durable, secrets scrubbed) - only when that previous file is itself good JSON of the same
    top-level type, so a damaged file never replaces a good backup. A previous file that is damaged at save time is moved
    aside as evidence first (never silently overwritten); its evidence path is returned (else None). If it cannot be moved
    aside nothing is written and OSError is raised."""
    evidence = None
    if backup and os.path.exists(path):
        try: prev = read_json(path, type(obj))
        except CorruptFile:
            prev, evidence = None, quarantine(path)
            if not evidence: raise OSError(f'{os.path.basename(path)} is damaged and could not be moved aside - not saved over')
        except OSError: prev = None
        if prev is not None:
            try: _write_durable(path + '.bak', scrub_secrets(prev), strict)
            except (OSError, TypeError, ValueError) as ex:
                log.warning(f'{os.path.basename(path)}.bak not written ({type(ex).__name__}: {ex}) - main file still saved')
    _write_durable(path, obj, strict)
    return evidence


# ------------------------------------------------------------------ AUD-05 r2: versioned schemas (validated before use)
STATE_SCHEMA = 1           # state.json: v0 = unversioned (before AUD-05 r2) -> migrated by adding the version
SETTINGS_SCHEMA = 1        # settings.json: same; v0 legacy secrets are dropped by the migration
INSTALL_SCHEMA = 1
SIDES = ('LONG', 'SHORT')
_SYM_RE = re.compile(r'[A-Z0-9]{2,30}')
_TAG_RE = re.compile(r'(o|a|c|ac):[A-Za-z0-9_.\-]{1,80}')
_CID_RE = re.compile(r'[A-Za-z0-9_.\-]{1,36}')
PENDING_KINDS = ('add', 'close')
RESTING_STATUS = ('between', 'open', 'cancelling')


class SchemaError(CorruptFile):
    """AUD-05 r2: syntactically valid JSON that breaks the schema (types, finite numbers, enums, ids, ownership records).
    Handled exactly like a damaged file: moved aside, older backup or fail closed."""


def _bad(where, what):
    raise SchemaError(f'{where}: {what}')


def _num(v, where, lo=None, hi=None, opt=False, gt=None):
    if v is None and opt: return
    if isinstance(v, bool) or not isinstance(v, (int, float)): _bad(where, f'not a number ({type(v).__name__})')
    if not math.isfinite(v): _bad(where, 'not finite')
    if lo is not None and v < lo: _bad(where, f'below {lo}')
    if hi is not None and v > hi: _bad(where, f'above {hi}')
    if gt is not None and not v > gt: _bad(where, f'must be > {gt}')


def _int(v, where, lo=0, opt=False):
    if v is None and opt: return
    if isinstance(v, bool) or not isinstance(v, int) or v < lo: _bad(where, f'not an integer >= {lo}')


def _str(v, where, rx=None, opt=False, choices=None):
    if v is None and opt: return
    if not isinstance(v, str): _bad(where, f'not a string ({type(v).__name__})')
    if choices is not None and v not in choices: _bad(where, f'{v[:20]!r} not one of {choices}')
    if rx is not None and not rx.fullmatch(v): _bad(where, f'{v[:30]!r} has the wrong format')


def _dict(v, where, opt=False):
    if v is None and opt: return {}
    if not isinstance(v, dict): _bad(where, f'not an object ({type(v).__name__})')
    return v


def _bool(v, where, opt=False):
    if v is None and opt: return
    if not isinstance(v, bool): _bad(where, 'not true/false')


def _version(doc, cur, name):
    v = doc.get('schema_version', 0)
    if isinstance(v, bool) or not isinstance(v, int) or v < 0: _bad(f'{name}.schema_version', 'not a version number')
    if v > cur: _bad(f'{name}.schema_version', f'{v} is newer than this build understands ({cur})')
    return v


def migrate_state(doc):
    """Explicit migrations of state.json (in place). v0 -> v1: the version field is added; the content is unchanged."""
    if _version(doc, STATE_SCHEMA, 'state') < 1: doc['schema_version'] = 1
    return doc


def migrate_settings(doc):
    """Explicit migrations of settings.json (in place). v0 -> v1: the version is added and a legacy plain-text Telegram
    token is dropped (app.migrate_legacy_secrets moved it into the encrypted config before the engine starts)."""
    if _version(doc, SETTINGS_SCHEMA, 'settings') < 1: doc['schema_version'] = 1
    for k in SECRET_SETTING_KEYS: doc.pop(k, None)
    return doc


def _validate_lot(k, l):
    w = f'lots[{k[:40]}]'
    _dict(l, w)
    _str(l.get('symbol'), w + '.symbol', _SYM_RE); _str(l.get('side'), w + '.side', choices=SIDES)
    _str(l.get('sleeve'), w + '.sleeve')
    _num(l.get('qty'), w + '.qty', lo=0); _num(l.get('avg'), w + '.avg', gt=0); _num(l.get('stop'), w + '.stop', gt=0)
    _str(l.get('stop_id'), w + '.stop_id', _TAG_RE, opt=True)
    _bool(l.get('stop_dirty'), w + '.stop_dirty', opt=True)
    _int(l.get('stop_miss'), w + '.stop_miss', opt=True)
    _num(l.get('stop_miss_t'), w + '.stop_miss_t', opt=True)
    _str(l.get('stop_miss_why'), w + '.stop_miss_why', opt=True, choices=STOP_MISS_ORDER)
    _str(l.get('stop_foreign'), w + '.stop_foreign', _TAG_RE, opt=True)
    _num(l.get('stop_confirmed_t'), w + '.stop_confirmed_t', opt=True)
    _str(l.get('stop_short'), w + '.stop_short', opt=True)              # LANE3-F2: listed stop does not cover the lot
    _bool(l.get('restored_from_bak'), w + '.restored_from_bak', opt=True)
    _str(l.get('tp_id'), w + '.tp_id', _TAG_RE, opt=True)                 # resting take-profit (mgmt.resting_tp)
    _str(l.get('tp_cid'), w + '.tp_cid', _CID_RE, opt=True); _str(l.get('tp_acid'), w + '.tp_acid', _CID_RE, opt=True)
    _num(l.get('tp_px'), w + '.tp_px', gt=0, opt=True); _num(l.get('tp_qty'), w + '.tp_qty', lo=0, opt=True)
    _num(l.get('tp_done'), w + '.tp_done', lo=0, opt=True); _num(l.get('tp_placed_t'), w + '.tp_placed_t', opt=True)
    _str(l.get('tp_failed'), w + '.tp_failed', opt=True)
    pd_ = l.get('pending')
    if pd_ is not None:
        _dict(pd_, w + '.pending')
        _str(pd_.get('kind'), w + '.pending.kind', choices=PENDING_KINDS)
        _num(pd_.get('qty'), w + '.pending.qty', lo=0); _num(pd_.get('t'), w + '.pending.t', lo=0)
        _num(pd_.get('px'), w + '.pending.px', opt=True)
        _str(pd_.get('cid'), w + '.pending.cid', _CID_RE, opt=True)
        _dict(pd_.get('post'), w + '.pending.post', opt=True)
    _dict(l.get('mgmt'), w + '.mgmt', opt=True)


def _validate_ue(k, u):
    w = f'unconfirmed_entries[{k[:40]}]'
    _dict(u, w)
    _str(u.get('symbol'), w + '.symbol', _SYM_RE); _str(u.get('side'), w + '.side', choices=SIDES)
    _str(u.get('cid'), w + '.cid', _CID_RE, opt=True)
    _num(u.get('qty'), w + '.qty', gt=0); _num(u.get('t'), w + '.t', lo=0)
    _str(u.get('prov'), w + '.prov', _TAG_RE, opt=True); _num(u.get('prov_qty'), w + '.prov_qty', lo=0, opt=True)
    _num(u.get('prov_stop'), w + '.prov_stop', gt=0, opt=True); _num(u.get('seen_qty'), w + '.seen_qty', lo=0, opt=True)
    pp = u.get('prov_pending')
    if pp is not None:
        _dict(pp, w + '.prov_pending')
        _str(pp.get('tag'), w + '.prov_pending.tag', _TAG_RE); _str(pp.get('alt'), w + '.prov_pending.alt', _TAG_RE, opt=True)
        _num(pp.get('qty'), w + '.prov_pending.qty', gt=0); _num(pp.get('stop'), w + '.prov_pending.stop', gt=0)
        _num(pp.get('t'), w + '.prov_pending.t', lo=0)
    plan = _dict(u.get('plan'), w + '.plan')
    _num(plan.get('px'), w + '.plan.px', gt=0); _num(plan.get('stop_dist'), w + '.plan.stop_dist', gt=0)


def _validate_resting(k, r_):
    w = f'resting_entries[{k[:40]}]'
    _dict(r_, w)
    _str(r_.get('symbol'), w + '.symbol', _SYM_RE); _str(r_.get('side'), w + '.side', choices=SIDES)
    _num(r_.get('qty'), w + '.qty', gt=0); _num(r_.get('filled'), w + '.filled', lo=0); _num(r_.get('cost'), w + '.cost', lo=0)
    _int(r_.get('n'), w + '.n'); _str(r_.get('status'), w + '.status', choices=RESTING_STATUS)
    _str(r_.get('cid'), w + '.cid', _CID_RE, opt=True)
    if r_.get('status') in ('open', 'cancelling') and not r_.get('cid'): _bad(w + '.cid', 'a working order needs its client id')
    _dict(r_.get('plan'), w + '.plan')


def _validate_tpq(k, q):
    """LANE3-F1-TP r3: a held resting take-profit whose ownership outlives its lot (state['tp_quarantine'])."""
    w = f'tp_quarantine[{k[:40]}]'
    _dict(q, w)
    _str(q.get('symbol'), w + '.symbol', _SYM_RE); _str(q.get('side'), w + '.side', choices=SIDES)
    _str(q.get('tag'), w + '.tag', _TAG_RE)
    _str(q.get('cid'), w + '.cid', _CID_RE, opt=True); _str(q.get('acid'), w + '.acid', _CID_RE, opt=True)
    if not (q.get('cid') or q.get('acid')): _bad(w, 'a held take-profit needs its client id')
    own = q.get('acid') if str(q.get('tag') or '').startswith(('a:', 'ac:')) else q.get('cid')
    if k != own: _bad(w, 'the key is not the held order\'s own client id')
    _str(q.get('lot'), w + '.lot'); _num(q.get('t'), w + '.t', lo=0); _num(q.get('qty'), w + '.qty', gt=0)


def _validate_trail(k, p):
    w = f'pending_entries[{k[:40]}]'
    _dict(p, w)
    _str(p.get('symbol'), w + '.symbol', _SYM_RE); _str(p.get('side'), w + '.side', choices=SIDES)
    _str(p.get('sleeve'), w + '.sleeve')
    for f in ('ext', 'atr', 'dev', 'until'): _num(p.get(f), f'{w}.{f}')


OWNERSHIP_FAMILIES = ('lots', 'unconfirmed_entries', 'resting_entries', 'pending_entries', 'grids', 'orphans',
                      'emg_cleanup',     # CAPS-01 r11: leftover emergency stops are exchange ownership too
                      'tp_quarantine',   # LANE3-F1-TP r3: a held TP of a closed trade
                      'trim_owned')      # integration: a post-fill risk trim's own client id (it outlives its lot)


def ownership_present(state):
    """AUD-05 r3: THE predicate for 'this state owns something on (or intends something for) the exchange account':
    lots (incl. their pending orders), unconfirmed / resting / trailing entry intents, grids (incl. their pending ops) and
    stops queued for cancellation. Returns the sorted list of non-empty families ([] = owns nothing)."""
    return [f for f in OWNERSHIP_FAMILIES if (state or {}).get(f)]


GRID_STATUS = ('active', 'stopping')
GRID_MODES = ('long', 'short', 'neutral')
GRID_OP_KINDS = ('open', 'add', 'red')
_OP_ID_RE = re.compile(r'[0-9a-f]{6,32}')


GRID_SAFETY_METRICS = ('worst_loss_usd', 'max_notional')   # read by the leverage/risk aggregation and the grid lot
GRID_MAX_SPAN = 20.0          # hi / lo of any grid the bot builds stays far below this (pct <= 50 %: 3x)


def _validate_grid(k, g, lots):
    """AUD-05 r3: the persisted grid contract. Quantities must be what build_grid could have produced for the grid's own
    capital (q * lo <= capital * capital_frac / max cells per side), so a tampered cell can never become an order."""
    w = f'grids[{k[:40]}]'
    _dict(g, w)
    _str(g.get('slot'), w + '.slot'); _str(g.get('sym'), w + '.sym', _SYM_RE)
    if g.get('key') != k or k != f"{g.get('slot')}|{g.get('sym')}": _bad(w + '.key', 'does not match slot|symbol')
    _str(g.get('status'), w + '.status', choices=GRID_STATUS); _str(g.get('mode'), w + '.mode', choices=GRID_MODES)
    _str(g.get('tf'), w + '.tf')
    for f in ('p0', 'lo', 'hi', 'stop_lo', 'stop_hi'): _num(g.get(f), f'{w}.{f}', gt=0)
    if not g['lo'] < g['hi']: _bad(w, 'lo must be below hi')
    _num(g.get('capital'), w + '.capital', gt=0, hi=1e9)
    cfg = _dict(g.get('cfg'), w + '.cfg')
    _num(cfg.get('capital_frac', 1.0), w + '.cfg.capital_frac', 0.1, 10)
    _str(cfg.get('mode', g['mode']), w + '.cfg.mode', choices=GRID_MODES)
    cells = g.get('cells')
    if not isinstance(cells, list) or not 1 <= len(cells) <= 40: _bad(w + '.cells', 'not a list of 1-40 cells')
    lines = g.get('lines')
    if not isinstance(lines, list) or len(lines) != len(cells) + 1: _bad(w + '.lines', 'must have one more line than cells')
    for i, x in enumerate(lines): _num(x, f'{w}.lines[{i}]', gt=0)
    if any(lines[i] >= lines[i + 1] for i in range(len(lines) - 1)): _bad(w + '.lines', 'not strictly increasing')
    if g['hi'] / g['lo'] > GRID_MAX_SPAN: _bad(w, f'range {g["lo"]:g}-{g["hi"]:g} wider than {GRID_MAX_SPAN:g}x')
    if not g['lo'] < g['p0'] < g['hi']: _bad(w + '.p0', 'start price outside the range')
    # AUD-05 r4: the executable topology is REBUILT from the grid's own parameters and compared - lines span lo..hi with
    # the configured count and spacing, every cell sits between adjacent lines with its side, and no quantity exceeds what
    # build_grid sizes for that cell (budget / entry reference); persisted metrics are never trusted for the budget.
    try:
        ref = GRID.build_grid(g['p0'], 1.0, dict(cfg, range_kind='lookback', range_value=10, mode=g['mode']), g['capital'],
                              lo_hi=(g['lo'], g['hi']))
    except Exception as ex:
        _bad(w + '.cfg', f'cannot rebuild the grid ({str(ex)[:80]})')
    if len(ref['cells']) != len(cells): _bad(w + '.cells', f"{len(cells)} cells, the configuration builds {len(ref['cells'])}")
    tol = lambda x, y: abs(x - y) <= 1e-9 * max(abs(x), abs(y), 1e-12)
    if not all(tol(x, y) for x, y in zip(lines, ref['lines'])): _bad(w + '.lines', 'do not match lo..hi with the configured spacing')
    # AUD-05 r4 (Cowork): the protective stop-out prices are rebuilt too - below lo / above hi at the configured stop_out_pct.
    # They are stored rounded to the exchange tick, and a working grid's tick is finer than half its line spacing.
    slack = max(min(lines[i + 1] - lines[i] for i in range(len(lines) - 1)) / 2, 1e-9 * g['lo'])
    if not g['stop_lo'] < g['lo'] or abs(g['stop_lo'] - ref['stop_lo']) > slack:
        _bad(w + '.stop_lo', f"{g['stop_lo']:g} is not the configured stop-out below the range ({ref['stop_lo']:g})")
    if not g['stop_hi'] > g['hi'] or abs(g['stop_hi'] - ref['stop_hi']) > slack:
        _bad(w + '.stop_hi', f"{g['stop_hi']:g} is not the configured stop-out above the range ({ref['stop_hi']:g})")
    n_l = sum(1 for c in cells if isinstance(c, dict) and c.get('k') == 'L')
    n_s = sum(1 for c in cells if isinstance(c, dict) and c.get('k') == 'S')
    per = g['capital'] * float(cfg.get('capital_frac', 1.0)) / max(n_l, n_s, 1)
    for i, c in enumerate(cells):
        wc = f'{w}.cells[{i}]'; _dict(c, wc)
        _num(c.get('a'), wc + '.a', gt=0); _num(c.get('b'), wc + '.b', gt=0)
        if not c['a'] < c['b']: _bad(wc, 'a must be below b')
        _str(c.get('k'), wc + '.k', choices=('L', 'S')); _bool(c.get('f'), wc + '.f'); _bool(c.get('init'), wc + '.init', opt=True)
        _num(c.get('q'), wc + '.q', lo=0)
        rc = ref['cells'][i]
        if not (tol(c['a'], lines[i]) and tol(c['b'], lines[i + 1])): _bad(wc, 'not between its adjacent lines')
        if c.get('k') != rc['k']: _bad(wc + '.k', 'side differs from the one the configuration builds')
        if c['q'] > rc['q'] * (1 + 1e-6) + 1e-12 or c['q'] * g['lo'] > per * (1 + 1e-6) + 1e-12:
            _bad(wc + '.q', f"{c['q']:g} exceeds the grid's own budget for this cell")
        _num(c.get('e'), wc + '.e', gt=0, opt=True)
    for side, lk in _dict(g.get('lots'), w + '.lots').items():
        _str(side, w + '.lots.side', choices=SIDES); _str(lk, f'{w}.lots[{side}]')
        l = lots.get(lk)
        if l is not None and (l.get('symbol') != g['sym'] or l.get('side') != side):
            _bad(f'{w}.lots[{side}]', 'refers to a lot of another coin / side')
    op = g.get('op')
    if op is not None:
        wo = w + '.op'; _dict(op, wo)
        _str(op.get('id'), wo + '.id', _OP_ID_RE); _str(op.get('side'), wo + '.side', choices=SIDES)
        _str(op.get('kind'), wo + '.kind', choices=GRID_OP_KINDS); _str(op.get('cid'), wo + '.cid', _CID_RE, opt=True)
        idx = op.get('cells')
        if not isinstance(idx, list) or not idx: _bad(wo + '.cells', 'not a list of cell indexes')
        for j in idx:
            if isinstance(j, bool) or not isinstance(j, int) or not 0 <= j < len(cells): _bad(wo + '.cells', f'{j!r} is not a cell')
        _num(op.get('qty'), wo + '.qty', gt=0); _num(op.get('px'), wo + '.px', gt=0); _num(op.get('t'), wo + '.t', lo=0)
        _bool(op.get('full'), wo + '.full', opt=True)
        if op['qty'] > sum(cells[j]['q'] for j in idx) * (1 + 1e-6) + 1e-12: _bad(wo + '.qty', 'larger than its cells')
    _int(g.get('cycles', 0), w + '.cycles'); _num(g.get('cycle_pnl', 0.0), w + '.cycle_pnl')
    _int(g.get('trend_bars', 0), w + '.trend_bars')
    met = _dict(g.get('metrics'), w + '.metrics')                 # AUD-05 r4/r5: every metric safety code USES must be there
    for f in GRID_SAFETY_METRICS: _num(met.get(f), f'{w}.metrics.{f}', lo=0, hi=g['capital'] * 1e3)


def validate_install(doc):
    """AUD-05 r3: install.json - exact version, created time, and the account fingerprint structure."""
    v = doc.get('schema_version')
    if isinstance(v, bool) or v != INSTALL_SCHEMA: _bad('install.schema_version', f'{v!r} is not the supported {INSTALL_SCHEMA}')
    _str(doc.get('created'), 'install.created')
    if not doc['created']: _bad('install.created', 'empty')
    acct = _dict(doc.get('account'), 'install.account')
    _str(acct.get('mode'), 'install.account.mode', choices=('paper', 'live'))
    _str(acct.get('base'), 'install.account.base')
    _str(acct.get('key'), 'install.account.key')
    if acct['key'] and not re.fullmatch(r'[0-9a-f]{16}', acct['key']): _bad('install.account.key', 'not a 16-hex digest')
    return doc


def _validate_trim_owned(k, o):
    """LANE3-F1-trim r5 (Codex #367 c6929101714 point 2): an owned trim id needs its cid, coin, side, a finite positive
    quantity and a numeric send time - anything less cannot be reconciled and is refused at load."""
    w = f'trim_owned[{str(k)[:40]}]'
    _dict(o, w)
    _str(o.get('cid'), f'{w}.cid')
    if o.get('cid') != k: _bad(f'{w}.cid', 'does not match its key')
    _str(o.get('symbol'), f'{w}.symbol'); _str(o.get('side'), f'{w}.side', choices=('LONG', 'SHORT'))
    _str(o.get('lot'), f'{w}.lot')                       # integration (Codex #367 nonblocking note): the owning lot's key
    _num(o.get('send_qty'), f'{w}.send_qty', gt=0); _num(o.get('sent_t'), f'{w}.sent_t')


def validate_state(doc):
    """AUD-05 r2: every AUD-00..04 ownership record of state.json, before it is used. Raises SchemaError."""
    if _version(doc, STATE_SCHEMA, 'state') != STATE_SCHEMA: _bad('state.schema_version', 'not migrated')
    for k, l in _dict(doc.get('lots'), 'lots', opt=True).items(): _validate_lot(k, l)
    for k, u in _dict(doc.get('unconfirmed_entries'), 'unconfirmed_entries', opt=True).items(): _validate_ue(k, u)
    for k, r_ in _dict(doc.get('resting_entries'), 'resting_entries', opt=True).items(): _validate_resting(k, r_)
    for k, p_ in _dict(doc.get('pending_entries'), 'pending_entries', opt=True).items(): _validate_trail(k, p_)
    for k, o_ in _dict(doc.get('trim_owned'), 'trim_owned', opt=True).items(): _validate_trim_owned(k, o_)   # LANE3-F1-trim
    for k, q_ in _dict(doc.get('tp_quarantine'), 'tp_quarantine', opt=True).items(): _validate_tpq(k, q_)
    orph = doc.get('orphans') or []
    if not isinstance(orph, list): _bad('orphans', 'not a list')
    for i, o in enumerate(orph):
        if not (isinstance(o, list) and len(o) == 2): _bad(f'orphans[{i}]', 'not a [symbol, tag] pair')
        _str(o[0], f'orphans[{i}].symbol', _SYM_RE); _str(o[1], f'orphans[{i}].tag', _TAG_RE)
    for k, c in _dict(doc.get('emg_cleanup'), 'emg_cleanup', opt=True).items():       # CAPS-01 r10
        _str(k, f'emg_cleanup[{k[:40]}]', _CID_RE); _dict(c, f'emg_cleanup[{k[:40]}]')
        _str(c.get('symbol'), f'emg_cleanup[{k[:40]}].symbol', _SYM_RE); _str(c.get('side'), f'emg_cleanup[{k[:40]}].side', choices=SIDES)
        _num(c.get('t'), f'emg_cleanup[{k[:40]}].t', lo=0)
    for f in ('short_seen', 'over_seen'):
        for k, n in _dict(doc.get(f), f, opt=True).items(): _int(n, f'{f}[{k[:40]}]')
    _bool(doc.get('halted'), 'halted', opt=True)
    for f in ('day_start_equity', 'peak_equity'): _num(doc.get(f), f, opt=True)
    _str(doc.get('day'), 'day', opt=True)
    lots = _dict(doc.get('lots'), 'lots', opt=True)
    for k, g in _dict(doc.get('grids'), 'grids', opt=True).items(): _validate_grid(k, g, lots)
    if not isinstance(doc.get('grid_history', []), list): _bad('grid_history', 'not a list')
    return doc


_SETTING_NUM = dict(MAX_LEVERAGE=(1, 125), DAILY_LOSS_HALT=(0.0, 1.0), PEAK_DD_FLATTEN=(0.0, 1.0), CAPITAL_CAP=(0.0, 1e12),
                    MAKER_REPRICE=(0, 10), MAKER_WAIT_S=(0, 3600), FEE_MAKER=(-0.01, 0.01),
                    FEE_EDGE_MULT=(1.0, 20.0), PAPER_BOOK_CAP=(100.0, 1e7))
_SETTING_BOOL = ('ENTRIES_PAUSED', 'COMPOUND', 'TELEGRAM_ON', 'AI_FILTER', 'MAKER_FALLBACK', 'RUN_IN_BACKGROUND', 'TRADFI_ENABLED',
                 'ML_SHADOW', 'CLAUDE_SHADOW_ANALYST', 'FEE_EDGE_GATE', 'PAPER_BOOKS', 'TRUE_BOOKS', 'STRATEGY_SHADOW',
                 'AI_SCAN')


def validate_settings(doc):
    """AUD-05 r2: the safety-relevant settings, before use (cosmetic / optional switches keep their lenient fallbacks in
    load_settings). Raises SchemaError."""
    if _version(doc, SETTINGS_SCHEMA, 'settings') != SETTINGS_SCHEMA: _bad('settings.schema_version', 'not migrated')
    for k in SECRET_SETTING_KEYS:
        if k in doc: _bad(k, 'a secret must not be stored in settings')
    for k, (lo, hi) in _SETTING_NUM.items():
        if k in doc: _num(doc[k], k, lo, hi)
    for k in _SETTING_BOOL:
        if k in doc: _bool(doc[k], k)
    if 'TRADFI_OIL_ENABLED' in doc:                                   # TRADFI-01: oil stays hard OFF
        try: TU.check_oil_flag(doc['TRADFI_OIL_ENABLED'])
        except ValueError as ex: _bad('TRADFI_OIL_ENABLED', str(ex))
    if 'ENTRY_ORDER' in doc: _str(doc['ENTRY_ORDER'], 'ENTRY_ORDER', choices=('market', 'maker'))
    if 'UNIVERSE' in doc:
        if not isinstance(doc['UNIVERSE'], list): _bad('UNIVERSE', 'not a list')
        for i, x in enumerate(doc['UNIVERSE']): _str(x, f'UNIVERSE[{i}]', _SYM_RE)
    for k, v in _dict(doc.get('SYMBOLS_ON'), 'SYMBOLS_ON', opt=True).items(): _bool(v, f'SYMBOLS_ON[{k[:30]}]')
    if 'SLEEVES' in doc:
        if not isinstance(doc['SLEEVES'], list): _bad('SLEEVES', 'not a list')
        for i, sl in enumerate(doc['SLEEVES']):
            w = f'SLEEVES[{i}]'; _dict(sl, w)
            _str(sl.get('id'), w + '.id'); _str(sl.get('key'), w + '.key')
            _num(sl.get('share'), w + '.share', 0.0, 1.0); _num(sl.get('risk'), w + '.risk', 0.0, 1.0)
    if 'GRID_SLOTS' in doc and not isinstance(doc['GRID_SLOTS'], list): _bad('GRID_SLOTS', 'not a list')
    return doc


@functools.lru_cache(maxsize=8)
def _key_digest(key):
    """Slow salted KDF (PBKDF2-HMAC-SHA256), not a fast hash: the marker must not make an API key cheap to brute-force
    (CodeQL py/weak-sensitive-data-hashing). Cached: computed once per key per process."""
    import hashlib
    return hashlib.pbkdf2_hmac('sha256', key.encode(), b'zackbot-install-marker-v1', 200_000).hex()[:16]


def account_fingerprint(cfg, base):
    """Non-secret account identity for install.json: mode, exchange URL and a short one-way KDF digest of the API key."""
    key = str((cfg or {}).get('API_KEY') or '')
    return dict(mode='live' if (cfg or {}).get('MODE') == 'live' else 'paper', base=str(base or ''),
                key=_key_digest(key) if key else '')


# AUD-05 r3: raw-byte redaction of legacy secret material, for files that cannot be parsed (damaged settings evidence):
# a secret key name with whatever value follows it (also an unterminated / truncated one), and bot-token-shaped values
_SECRET_KEY_RX = re.compile(rb'"?(?:' + b'|'.join(re.escape(k.encode()) for k in SECRET_SETTING_KEYS) +
                            rb')"?[ \t]*:?[ \t]*(?:"[^"\r\n]*"?|[^,}\r\n]*)')
_BOT_TOKEN_RX = re.compile(rb'\d{5,}:[A-Za-z0-9_\-]{8,}')
_TOKEN_VALUE_RX = re.compile(rb'"(?:' + b'|'.join(re.escape(k.encode()) for k in SECRET_SETTING_KEYS) +
                             rb')"[ \t]*:[ \t]*"(\d{5,15}:[A-Za-z0-9_\-]{20,80})"')
REDACTED = b'"[redacted]": "[redacted]"'


def redact_secrets(raw):
    """Bytes with every recognizable legacy secret (key name + value, bot-token-shaped values) replaced."""
    return _BOT_TOKEN_RX.sub(b'[redacted]', _SECRET_KEY_RX.sub(REDACTED, raw))


def _secret_bearing(path):
    return os.path.basename(path).startswith('settings.json')


def _write_bytes_durable(path, data):
    tmp = f'{path}.{os.getpid()}-{threading.get_ident()}.tmp'
    try:
        with open(tmp, 'wb') as f: f.write(data); f.flush(); os.fsync(f.fileno())
        _replace_retry(tmp, path)
    except BaseException:
        try: os.remove(tmp)
        except OSError: pass
        raise
    _fsync_dir(os.path.dirname(path))


def migrate_legacy_secrets(data_dir):
    """AUD-05 r2/r3: a v2 settings.json (and its .bak) may hold the Telegram token in plain text. Returns that token (or '')
    - also from a file that no longer parses, when the token is still recognizable in it. Never raises."""
    found = ''
    for p in (os.path.join(data_dir, 'settings.json'), os.path.join(data_dir, 'settings.json.bak')):
        if not os.path.exists(p): continue
        try:
            doc = read_json(p, dict)
            tok = next((doc.get(k) for k in SECRET_SETTING_KEYS if doc.get(k)), '')
            found = found or str(tok or '')
        except (CorruptFile, OSError):
            try:
                with open(p, 'rb') as f: m = _TOKEN_VALUE_RX.search(f.read())
                if m: found = found or m.group(1).decode('ascii')
            except OSError: pass
    return found


SETTINGS_FILES = ('settings.json', 'settings.json.bak')     # main + its backup (save_json backup=True: '<path>.bak')


def _is_settings_sibling(n):
    """AUD-05 r4/r5: names derived from how the code writes them, for BOTH settings files: the file itself, quarantine()
    evidence '<file>.corrupt-<UTC>[-n]' and _write_durable / _write_bytes_durable temp files '<file>.<pid>-<tid>.tmp'."""
    for b in SETTINGS_FILES:
        if n == b or n.startswith(b + '.corrupt-') or (n.startswith(b + '.') and n.endswith('.tmp')): return True
    return False


def settings_siblings(data_dir):
    """AUD-05 r4/r5: every file that may hold settings bytes (see _is_settings_sibling)."""
    try: names = os.listdir(data_dir)
    except OSError: return []
    return [os.path.join(data_dir, n) for n in sorted(names)
            if _is_settings_sibling(n) and os.path.isfile(os.path.join(data_dir, n))]


def redact_settings_files(data_dir):
    """Remove legacy secret material from every settings sibling (after migrate_legacy_secrets' token reached the encrypted
    config): a parseable file loses its secret keys; anything else is redacted byte-wise (the rest of the evidence stays).
    Each rewrite is atomic. Returns the names that could NOT be cleaned (the caller raises an unresolved-secret incident)."""
    failed = []
    for p in settings_siblings(data_dir):
        try:
            with open(p, 'rb') as f: raw = f.read()
            try:
                doc = json.loads(raw.decode('utf-8-sig'))
            except ValueError:
                doc = None
            if isinstance(doc, dict) and any(k in doc for k in SECRET_SETTING_KEYS):
                _write_durable(p, scrub_secrets(doc))
                with open(p, 'rb') as f: raw = f.read()
            red = redact_secrets(raw)
            if red != raw: _write_bytes_durable(p, red)
        except Exception as ex:
            failed.append(f'{os.path.basename(p)} ({type(ex).__name__})')
    return failed


def corrupt_siblings(path):
    """AUD-05 r1: evidence files `<path>.corrupt-*` left by an earlier start-up."""
    d, fn = os.path.split(path)
    try: return sorted(f for f in os.listdir(d or '.') if f.startswith(os.path.basename(fn) + '.corrupt-'))
    except OSError: return []


def quarantine(path):
    """AUD-05: move a damaged file aside as `<path>.corrupt-<UTC time>` (never overwritten, never deleted). Falls back to a
    byte copy if the rename is refused. Returns the evidence path, or None if it could not be preserved."""
    base = f"{path}.corrupt-{datetime.now(timezone.utc).strftime('%Y%m%dT%H%M%SZ')}"
    dst, n = base, 1
    while os.path.exists(dst): n += 1; dst = f'{base}-{n}'
    if _secret_bearing(path):                        # AUD-05 r3: settings evidence never keeps a legacy secret
        try:
            with open(path, 'rb') as f: raw = f.read()
            red = redact_secrets(raw)
        except OSError:
            return None
        if red != raw:
            try:
                with open(dst, 'xb') as f: f.write(red); f.flush(); os.fsync(f.fileno())
                os.remove(path)
                return dst
            except OSError:
                return None
    try:
        os.rename(path, dst); return dst
    except OSError:
        pass
    try:
        with open(path, 'rb') as f: raw = f.read()
        with open(dst, 'xb') as f: f.write(raw); f.flush(); os.fsync(f.fileno())
        return dst
    except OSError:
        return None


ORDER_FINAL = ('FILLED', 'EXPIRED', 'CANCELED', 'REJECTED', 'EXPIRED_IN_MATCH')   # AUD-03: executedQty is final in these


class UnfilledOrder(RuntimeError):
    """AUD-03: Binance answered with a FINAL status and nothing executed (e.g. a market order EXPIRED): nothing is booked,
    the lot, its quantity and its stop are exactly as before. The management stage reports it (an add is cooled down)."""


class PartialClose(RuntimeError):
    """AUD-03: a full close executed only partly - the executed part is booked, the lot keeps the rest with its stop."""


def _cid_of(tag):
    return tag[2:] if isinstance(tag, str) and tag.startswith('c:') else None


ADD_RETRY_S, ADD_RETRY_TRANSIENT_S = 300, 60
UNCONF_DROP_S, UNCONF_ADOPT_S = 20, 300        # AUD-03b: an unconfirmed entry is dropped / adopted from the position after   # AUD-02: a failed add is retried after this (not every pass)
JOURNAL_BACKLOG_MAX = 5000            # AUD-01: trades.csv rows kept in memory while the file cannot be written
INCIDENT_IDLE_S = 900                 # T05b: a repeat after 15 quiet minutes starts a new entry
INCIDENT_MAX = 200                    # T05b: incidents kept (oldest dropped first, closed before open)
INCIDENT_LOCK = threading.RLock()     # T05b final: err()/resolve()/sweep run on the loop thread AND the HTTP thread
MANAGE_ALERT_REARM_S = 900            # T05b final: the same management-failure alert is not re-sent within 15 min (flapping)
OUTAGE_ADD = 'Binance outage - no adds until it answers again'
MARK_FRESH_S = 120                    # T05b: a cached mark this recent may validate a manual stop move when Binance is down
# AUD-04 (audit C04): routine exchange verification + repair of each lot's protective stop (budget: see verify_stops)
STOP_VERIFY_S = 60.0                  # each held symbol's open orders are re-read at most about once a minute (+-20% jitter)
STOP_VERIFY_JITTER = 0.2              # fixed per-coin phase: held coins drift apart instead of bursting in one pass
STOP_SETTLE_S = 3.0                   # a stop order action is re-verified this soon after (next manage pass) ...
STOP_ACTION_MIN_S = 30.0              # ... but never sooner than 30 s after that coin's last read (a stop trailing every pass)
STOP_RECHECK_S = 10.0                 # after a miss or an unknown read the symbol is re-checked this soon
STOP_LIST_GRACE_S = 10.0              # a stop placed this recently that is not listed yet is not a miss (delayed visibility)
STOP_FRESH_S = 300.0                  # the panel shows 'protected' only with a confirmation newer than this
STOP_ALGO_UNKNOWN_MISSES = 3          # an algo stop whose status cannot be read is restored only at this many misses AND only
#                                       when that pass's open-order read was strict (classic + algo listing both read)
STOP_GONE = ('CANCELED', 'EXPIRED', 'REJECTED', 'EXPIRED_IN_MATCH')         # the stop no longer exists and never closed
STOP_FIRED = ('FILLED', 'PARTIALLY_FILLED', 'TRIGGERING', 'TRIGGERED', 'FINISHED')   # the stop fired: reconcile books it
STOP_LIVE = ('NEW',)
PROV_PENDING_S = 60          # AUD-04 r2: a provisional stop whose answer was lost: its status decides; unknown this long -> parked
EMG_GENS = 4                 # CAPS-01 r9: deterministic emergency-stop generations per held order (classic + algo id each)
EMG_CLEANUP_BLOCK = ('an emergency stop on this coin is still being cleaned up on Binance - no new entries or adds '
                     'until Binance confirms it gone (exits and protection keep working)')
STOP_TYPES = ('STOP_MARKET', 'STOP')
BOT_STOP_CID_RE = re.compile(r'z[ab][0-9a-f]{22}')   # exact new_cid('zb'|'za') shape of the bot's own stop client ids
#   (classic / algo); any other client id (manual, web, other bots, malformed) is never adopted or cancelled
TP_CID_RE = re.compile(r'z[tq][0-9a-f]{22}')        # resting take-profit client ids: new_cid('zt') classic / ('zq') algo
TP_EXIT = 'take_profit_resting'                       # exit reason of a lot closed by its resting exchange take-profit
TP_EXCLUDE = ('runner', 'ttp', 'tp1_r', 'tps', 'dca', 'grid')   # any of these makes the exit more than a plain fixed tp_r


def resting_tp_eligible(g):
    """mgmt.resting_tp (default OFF) applies only to a plain fixed tp_r exit: no runner, trailing take-profit, partial tp1,
    ladder, DCA basket, grid or pyramid add (each of those changes the exit or the size the target must close)."""
    g = g if isinstance(g, dict) else {}
    if g.get('resting_tp') is not True or not g.get('tp_r'): return False
    if any(g.get(k) for k in TP_EXCLUDE): return False
    py = g.get('pyramid')
    return not (isinstance(py, dict) and (py.get('n') or 0) > 0)
STOP_MISS_ORDER = ('owner_check', 'restoring', 'checking')       # lot['stop_miss_why'] values, most severe first
STOP_MISSING_BLOCKS = dict(
    checking='protective stop not found on Binance for this coin - re-checking it; no new entries or adds until it is confirmed',
    restoring='protective stop missing on Binance for this coin - restoring it; no new entries or adds until it is confirmed',
    owner_check='the bot cannot confirm its own stop for this coin on Binance (another stop is there, or its stop cannot be '
                'read) - remove the extra stop on Binance (the bot then restores its own) or use Move stop in the panel (the '
                'bot places its stop and cancels the other one); no new entries or adds until then')
STOP_MISSING_NOTES = dict(checking='stop not found on Binance - re-checking it before any restore',
                          restoring='stop missing on Binance - restoring it',
                          owner_check='bot stop not confirmed (another stop on Binance or unreadable) - remove the extra '
                                      'stop on Binance or use Move stop')
EXCHANGE_DOWN = ('Binance is not answering status checks (no order was sent) - positions and stops are left as they '
                 'are and re-checked when it answers')


def _utc_ms(x):
    """ms since the epoch of a timestamp text / value; naive values are UTC (never the PC's local zone)."""
    ts = pd.Timestamp(x)
    ts = ts.tz_localize('UTC') if ts.tzinfo is None else ts.tz_convert('UTC')
    return int(ts.value // 1_000_000)


def _sig_atr(raw, d):
    """Stop ATR of a signal: the strategy's own ATR when it defines one (VWAPREV: TR-SMA14 of the decision candle) and it is
    finite and positive, else the engine ATR - so a protective stop distance is always defined."""
    a = raw.get('atr')
    if a is not None and len(a) and np.isfinite(a[-1]) and a[-1] > 0: return float(a[-1])
    return float(d.atr)


class NewRiskFenced(RuntimeError):
    """CAPS-01 r11: a risk-increasing send refused at its final dispatch by a same-coin fence (nothing was sent)."""


class Engine:
    def __init__(self, cfg, data_dir, dry=False):
        self.cfg, self.dir, self.dry = cfg, data_dir, dry
        self.F = {k: os.path.join(data_dir, f) for k, f in dict(state='state.json', trades='trades.csv', settings='settings.json', history='history.json', missed='missed.json',
                                                                equity='equity.json', fills='fills.jsonl', audit='trade_audit.jsonl',
                                                                book_ledger='book_ledger.jsonl', cohort='cohort.json',
                                                                cohort_rows='cohort_rows.jsonl').items()}
        self.live = cfg.get('MODE') == 'live'
        self.lock = threading.RLock()
        self.trade = Futures(cfg.get('API_KEY', ''), cfg.get('API_SECRET', ''), MAINNET if self.live else TESTNET)
        self.data = Futures('', '', MAINNET)
        _faults = testnet_faults(getattr(self.trade, 'base', None), 'lev_refuse')
        if _faults: log.warning(f'TESTNET FAULT INJECTION active: leverage changes refused for {sorted(_faults)} (ZB_TESTNET_FAULTS)')
        _ro = testnet_read_outage(getattr(self.trade, 'base', None))
        if _ro: log.warning(f'TESTNET FAULT INJECTION active: non-critical status reads under {_ro[1]} answer HTTP 503 for {_ro[0]} s '
                            f'from the first one (orders and critical reads unaffected) (ZB_TESTNET_FAULTS)')
        self._boot_incidents = []                 # AUD-05: load problems found before self.health exists (reported after)
        self.state_untrusted = {}                 # AUD-05 r2: name -> why a safety file could not be saved (blocks new risk)
        self.install_mismatch = None              # AUD-05 r3: dict(recorded, current, owned) until the owner confirms
        self._install_bad = None
        self._save_hold = {}                      # AUD-05: name -> why its file is never saved over ('unmovable' / 'unreadable')
        self.integrity = {}                       # AUD-05: name -> what happened to a damaged safety file at start-up
        self.F['install'] = os.path.join(data_dir, 'install.json')
        self._installed = self._install_read()    # AUD-05 r3: read BEFORE both safety files (initialized install evidence)
        self.load_settings()
        if (self.integrity.get('settings') or {}).get('status'):
            self._persist_pause()                 # AUD-05: restored or failed: the pause is durable (damaged file already aside)
        # migrate v1 files (single-strategy bot) so logs stay readable
        if os.path.exists(self.F['trades']):
            with open(self.F['trades']) as f: head = f.readline()
            if 'side' not in head: os.replace(self.F['trades'], self.F['trades'].replace('.csv', '_v1.csv'))
        self.state = dict(lots={}, day=None, day_start_equity=None, halted=False, peak_equity=None, last_cycle={})
        # AUD-05: corrupt -> .bak (an OLDER copy); no good copy -> empty. Either way entries are paused, and the pause is
        # made durable BEFORE the damaged file is moved aside (a crash in between can never come back unpaused)
        installed = self._installed               # AUD-05 r2: an initialized install with no state is NOT a first run
        st, status = self._load_safe('state', dict, before_aside=self._pause_or_raise, initialized=installed)
        if st: self.state.update(st)
        if status == 'restored':
            for l in (self.state.get('lots') or {}).values():
                l['restored_from_bak'] = True     # reconcile books nothing for it while entries stay paused (owner review)
        if status != 'ok': self._persist_pause()
        self._install_write(installed)
        self.state.setdefault('orphans', []); self.state.setdefault('last_cycle', {})
        self.state.setdefault('pending_entries', {}); self.state.setdefault('resting_entries', {})
        self.state.setdefault('unconfirmed_entries', {})           # AUD-03b: entries whose order answer was lost
        for l in self.state['lots'].values():           # lots saved by older versions may hold half-filled dca/pyramid blocks
            l['stop_confirmed_t'] = None                 # AUD-04: a confirmation from before this start is not fresh evidence
            l.setdefault('stop_miss', 0)                 #   (unconfirmed until the start-up pass re-verifies it)
            if l.get('key_strategy') in S.STRATEGIES and isinstance(l.get('mgmt'), dict):
                l['mgmt'] = S.merge_mgmt(l['key_strategy'], {k: v for k, v in l['mgmt'].items()})
        if not self.S.get('CAP_SINCE'):                  # first v3 start: bot capital counts closed P&L from now on
            self.S['CAP_SINCE'] = now_utc().isoformat(timespec='seconds'); self.save_settings()
        self.equity_hist = self._load_list('equity')
        self.rules, self._cache, self._kc, self.signals, self.signals_time = {}, {}, {}, {}, None
        self.last_eq = self.last_balance = None
        self.hedge = False
        self.run_now = threading.Event()
        self.history = self._load_list('history'); self.missed = self._load_list('missed')
        self.cohort_drift = []                   # RUN-PACK-01: identity parts changed since the cohort started (warning only)
        self._cohort_init()
        self.last_account, self.last_skip, self.corr = {}, '', None
        self.error = None
        self.connected = False
        self.connect_retry = None                 # T05b: {'n', 'next_t', 'since'} while start-up connect waits for Binance
        self.marks, self.marks_t = {}, 0.0
        self.guard_eq = None                      # bot capital used by the safety limits and shown in the app
        self.untracked = {}                       # exchange positions the engine has no record of
        self._journal_backlog = []                # AUD-01: trades.csv rows not written yet (file locked / disk full)
        self._lev = {}                            # leverage already set per symbol
        self.lev_refusals = {}                    # T03a: Binance leverage refusals per symbol (count, outcome, last error)
        self._fillw = fill_writer(self.F['fills'])   # T05: process-wide telemetry writer for this file (lazy thread)
        self._enr = fill_enricher()               # EXEC-CAL-00: process-wide fill-audit enrichment worker (lazy thread)
        self._mk_refs = {}                        # EXEC-CAL-00: resting maker entry -> its filled orders (memory only, ids never saved)
        self._lev_cool = {}                       # T03c: symbol -> time before which a refused leverage change is not re-sent
        self._brk = {}                            # T03c r1: symbol -> (fetched time, leverage bracket schedule), TTL LEV_BRACKET_TTL_S
        self._lev_cur = {}                        # #183: symbol -> the leverage Binance last reported / accepted for the coin
        self._lev_exc_chk = {}                    # T03c r1: symbol -> last read-only leverage check while adds are paused
        self._auditw = fill_writer(self.F['audit'], rotate_lines=AUDIT_ROTATE_LINES, slim=TA.slim_record, rotate_bytes=AUDIT_ROTATE_BYTES)   # T05a: audit events (same
        #   non-blocking writer contract as T05 fills; the in-memory window keeps only slimmed final trade records)
        self._audit_restored = set()                     # T05a: lots restored without tracking data (flagged late on first observe)
        self._audit_start()
        self._btc1h = None; self._fund = {}; self._regime = None; self._g4 = None; self._rule_warns = []
        self._sig_raw = {}                        # T05a: '<sleeve>|<symbol>' -> raw long/short flags before side masking
        self._audit_rg = {}                       # T05a owner scope: (symbol, tf) -> trend snapshot of the last CLOSED candle (cycle)
        self._audit_mso = {}                      # T05a owner scope: missed short opportunities since start (bounded, memory)
        self.health = dict(errors=collections.deque(maxlen=30), last_manage_ok=None, last_cycle_ok={}, manage_fail_streak=0,
                           last_sync=None, alerted=False, incidents={}, confirmed={})
        for key, msg in self._boot_incidents: self._integrity_alert(key, msg)   # AUD-05: loud, after health exists
        self._boot_incidents = []
        self.grids = GRID.GridManager(self)
        self.clock = time.time                    # AUD-04: stop-verifier clock (replaceable in tests)
        self._stopv = {}                          # AUD-04: symbol -> time its stops are next due for verification
        self._stopv_last = {}                     # AUD-04: symbol -> time of the last successful open-order read
        self.stopv_stats = dict(reads=0, lookups=0, unknown=0, misses=0, restored=0, adopted=0, extras_cancelled=0, deferred=0,
                                owner_checks=0)

    def _load_list(self, k):
        """Aux lists (history / missed / equity): never raise into start-up or trading (AUD-01). AUD-05: a damaged file is
        moved aside as evidence and reported, then the list starts empty."""
        p = self.F[k]
        if not os.path.exists(p): return []
        try: return read_json(p, list)
        except Exception as ex:
            aside = quarantine(p)
            self._integrity_alert(f'integrity|{k}', f'{os.path.basename(p)} unreadable ({str(ex)[:100]}) - started empty; damaged '
                                  f'copy kept as {os.path.basename(aside) if aside else "(could not be moved aside)"}; trading unaffected')
            return []

    # ------------------------------------------------------------ AUD-05: fail-closed safety files
    def _integrity_alert(self, key, msg):
        """Incident + Telegram for a damaged data file. Before self.health exists (start-up) it is queued and reported
        right after. Never raises."""
        if not hasattr(self, 'health'):
            self._boot_incidents.append((key, msg)); return
        try: self.err(msg, key=key)
        except Exception: log.error(msg)
        try: self.notify('DATA FILE PROBLEM: ' + msg)
        except Exception: pass

    def _pause_or_raise(self):
        """Make ENTRIES_PAUSED durable now; raise if settings.json could not be written (the caller then keeps the
        damaged file in place instead of moving it aside)."""
        self.S['ENTRIES_PAUSED'] = True
        if self.save_settings() is False: raise OSError('settings.json is held - the pause could not be saved')

    def _persist_pause(self):
        """Pause entries and try to persist it; never raises (a failure is one loud incident)."""
        self.S['ENTRIES_PAUSED'] = True
        try: self._pause_or_raise()
        except Exception as ex:
            self._integrity_alert('integrity|pause', f'entries paused in memory but the pause could not be saved '
                                                     f'({type(ex).__name__}: {str(ex)[:100]}) - check the data folder')

    def _install_read(self):
        """AUD-05 r2/r3: install.json marks a data folder that has already been initialized (written once, at the first
        start). Returns the validated marker dict; True when it is damaged / of an unknown version, or missing while its
        damaged copy exists (treated as initialized and failed closed: never silently rewritten); None = never initialized."""
        p = self.F['install']
        if not os.path.exists(p):
            try:                                  # AUD-05 r4: the marker's own backup restores it (same content)
                doc = validate_install(read_json_retry(p + '.bak', dict))
                save_json(p, doc, strict=True)
                self._integrity_alert('integrity|install-restored', 'install.json was missing - restored from install.json.bak')
                return doc
            except Exception:
                pass
            ev = corrupt_siblings(p)
            why = (f'missing while its damaged copy {ev[-1]} exists' if ev else
                   'missing while this data folder holds versioned (AUD-05) settings / state - it was deleted'
                   if self._versioned_data() else None)
            if why:
                self._install_bad = why
                self._integrity_alert('integrity|install', f'install.json {why} - ENTRIES PAUSED until the owner confirms the '
                                                           'account (type THIS_ACCOUNT in Settings)')
                return True
            return None
        try:
            return validate_install(read_json_retry(p, dict))
        except Exception as ex:
            aside = quarantine(p)
            self._install_bad = f'invalid ({str(ex)[:80]})'
            self._integrity_alert('integrity|install', f'install.json {self._install_bad} - treated as an initialized '
                                  f'installation, ENTRIES PAUSED until the owner confirms the account; kept as '
                                  f'{os.path.basename(aside) if aside else "(not movable, left in place)"}')
            return True

    def _versioned_data(self):
        """AUD-05 r4: evidence that this folder was initialized by a marker-writing build: a settings / state file (or its
        backup) carrying schema_version >= 1, or AUD-05 damaged-file evidence. Unversioned files = a legacy install."""
        for name in ('settings', 'state'):
            path = self.F[name]
            if corrupt_siblings(path): return True
            for p in (path, path + '.bak'):
                if not os.path.exists(p): continue
                try:
                    v = read_json(p, dict).get('schema_version', 0)
                except Exception:
                    return True                   # a damaged file next to a missing marker: not a clean legacy install
                if not isinstance(v, bool) and isinstance(v, int) and v >= 1: return True
        return False

    def _install_write(self, installed):
        """First start: write install.json (after the empty state and the settings are durable). Damaged / unknown marker:
        paused, nothing rewritten. Another account than recorded while the state owns anything (ownership_present): the
        original marker is PRESERVED and entries pause until the owner confirms (confirm_install); with no ownership at all
        the new account is recorded."""
        fp = account_fingerprint(self.cfg, getattr(self.trade, 'base', None))
        if installed is True:
            self._persist_pause(); return
        if isinstance(installed, dict):
            if installed.get('account') == fp: return
            # AUD-05 r4: a different account than recorded - NEVER rebound without the owner's confirmation. What this
            # state owned may be unknown (state restored from an older copy, or lost): that is listed too.
            owned = ownership_present(self.state) + (['state ' + self.integrity['state']['status']]
                                                     if (self.integrity.get('state') or {}).get('status') else [])
            self.install_mismatch = dict(recorded=installed.get('account'), current=fp, owned=owned)
            self._integrity_alert('integrity|install-account', 'this data folder was initialized for a different account / mode'
                                  + (f" and holds {', '.join(owned)}" if owned else '') + ' - ENTRIES PAUSED; install.json kept '
                                  'unchanged until the owner confirms the account (type THIS_ACCOUNT in Settings)')
            self._persist_pause(); return
        owned = ownership_present(self.state)
        if installed is None and owned:           # AUD-05 r4: legacy (pre-marker) state that owns something: the account it
            self.install_mismatch = dict(recorded=None, current=fp, owned=owned)   # belongs to is unknown - confirm first
            self._integrity_alert('integrity|install-account', 'this data folder predates the account marker and holds '
                                  f"{', '.join(owned)} - ENTRIES PAUSED until the owner confirms it belongs to this account "
                                  '(type THIS_ACCOUNT in Settings)')
            self._persist_pause(); return
        if installed is None:                     # first run: state and settings must be on disk before the marker is
            if not os.path.exists(self.F['state']) and not self.save_state(): return
            if not os.path.exists(self.F['settings']) and not self.save_settings(): return
        self._install_save(installed.get('created') if isinstance(installed, dict) else None)

    def _install_save(self, created=None):
        doc = dict(schema_version=INSTALL_SCHEMA, created=created or now_utc().isoformat(timespec='seconds'),
                   account=account_fingerprint(self.cfg, getattr(self.trade, 'base', None)))
        try:
            save_json(self.F['install'], doc, strict=True)
            save_json(self.F['install'] + '.bak', doc, strict=True)   # AUD-05 r4: the marker's own durable backup
            return True
        except Exception as ex:
            self._integrity_alert('integrity|install', f'install.json not written ({type(ex).__name__})'); return False

    def confirm_install(self):
        """AUD-05 r3: the owner's explicit resolution of a damaged / unknown / other-account install.json: the CURRENT
        account is recorded (the old marker was already kept aside or is replaced here on purpose). Entries stay paused
        until the owner resumes them."""
        with self.lock:
            cur = self.F['install']
            if os.path.exists(cur) and isinstance(self._installed, dict):
                quarantine(cur)                   # the other account's marker is kept as evidence, not overwritten
            if not self._install_save(): raise OSError('install.json could not be written')
            self._installed = read_json(cur, dict); self.install_mismatch = None; self._install_bad = None
            self.resolve('integrity|install-account', 'account confirmed by the owner')
            self.resolve('integrity|install', 'install.json confirmed by the owner')
            return 'account confirmed - resume entries when ready'

    @staticmethod
    def _prepare(name, doc):
        """Migrate then validate a loaded settings / state document (SchemaError = handled like a damaged file)."""
        if name == 'state': return validate_state(migrate_state(doc))
        if name == 'settings': return validate_settings(migrate_settings(doc))
        return doc

    @staticmethod
    def _read_valid(path, name, kind):
        doc = read_json_retry(path, kind)
        return Engine._prepare(name, doc) if name in ('state', 'settings') else doc

    def _load_safe(self, name, kind, before_aside=None, initialized=None):
        """AUD-05: load a safety-relevant file (settings / state). Returns (obj | None, status):
        - 'ok': good file, or a true first run (no file, no backup, no earlier evidence)
        - 'restored': the file was damaged (or missing while a backup exists) -> the OLDER <name>.bak is returned; the
          caller pauses entries for owner review
        - 'failed': no usable copy (or the file stays unreadable after retries, or it is missing while an earlier
          <name>.corrupt-* exists, i.e. an earlier recovery never finished) -> the caller fails closed (paused)
        A damaged (unparseable / wrong type / empty / truncated) file is moved aside as <name>.corrupt-<UTC>, after
        before_aside() has run (it persists the pause); if that fails, or the move is refused, the damaged file stays in
        place and every later save of it is refused. A persistently UNREADABLE file (OSError) is never moved or saved over."""
        path = self.F[name]; bak = path + '.bak'; fn = os.path.basename(path)
        hold = vars(self).setdefault('_save_hold', {})
        if not os.path.exists(path):
            ev = corrupt_siblings(path)
            if not os.path.exists(bak):
                if ev:
                    return self._load_failed(name, f'missing while the damaged copy {ev[-1]} exists (an earlier recovery did '
                                                   'not finish)', 'no backup', f'damaged copy kept as {ev[-1]}', None)
                if initialized:                       # AUD-05 r2: deleted / lost on an initialized install: NOT a first run
                    return self._load_failed(name, 'missing on an already initialized installation (install.json)', 'no backup',
                                             'resume entries once the account on Binance has been checked', None)
                return None, 'ok'
            why = 'missing while its backup exists'
        else:
            try: return Engine._read_valid(path, name, kind), 'ok'
            except SchemaError as ex: why = f'invalid: {str(ex)[:120]}'
            except CorruptFile as ex: why = f'damaged: {str(ex)[:100]}'
            except OSError as ex:
                hold[name] = 'unreadable'
                if before_aside:
                    try: before_aside()
                    except Exception: pass
                return self._load_failed(name, f'cannot be read ({type(ex).__name__}: {str(ex)[:80]})', 'not touched',
                                         'the file is left exactly as it is and never saved over until a restart', None)
        aside = None
        if os.path.exists(path):
            moved = True
            if before_aside:
                try: before_aside()
                except Exception as ex:
                    moved = False; log.warning(f'{fn}: pause not persisted ({ex}) - damaged file left in place')
            aside = quarantine(path) if moved else None
            if not aside: hold[name] = 'unmovable'
        kept = (f'damaged copy kept as {os.path.basename(aside)}' if aside else
                'damaged file could NOT be moved aside - it is left in place and never saved over' if hold.get(name)
                else 'no damaged file to keep')
        try:
            obj, bwhy = Engine._read_valid(bak, name, kind), ''
        except Exception as ex:
            obj, bwhy = None, ('no backup' if not os.path.exists(bak) else f'backup unreadable too ({str(ex)[:60]})')
        if obj is not None:
            vars(self).setdefault('integrity', {})[name] = dict(status='restored_from_backup', why=why, evidence=aside)
            self._integrity_alert(f'integrity|{name}', f'{fn} {why} - restored from {fn}.bak, an OLDER copy (the save before the '
                                                         f'last) - ENTRIES PAUSED; {kept}. Check open trades and settings against '
                                                         'Binance, then resume entries.')
            return obj, 'restored'
        if os.path.exists(bak):
            baside = quarantine(bak)
            if baside: kept += f'; damaged backup kept as {os.path.basename(baside)}'
        return self._load_failed(name, why, bwhy, kept, aside)

    def _load_failed(self, name, why, bwhy, kept, aside):
        vars(self).setdefault('integrity', {})[name] = dict(status='failed_closed', why=why, evidence=aside)
        fn = os.path.basename(self.F[name])
        what = ('the bot does not know its own open trades: positions on Binance are reported UNTRACKED (their Binance stops '
                'are left alone)' if name == 'state' else 'defaults loaded')
        self._integrity_alert(f'integrity|{name}', f'{fn} {why} and {bwhy} - ENTRIES PAUSED; {what}; {kept}. '
                                                     'Check the account on Binance before resuming entries.')
        return None, 'failed'

    def _save_safe(self, name, obj, strict=False):
        """AUD-05: durable save of a safety file with a .bak. Refused while its file is held (damaged original that could
        not be moved aside, or unreadable at start-up): reported ONCE as a keyed incident, returns False (strict=True:
        raises, e.g. for /api/settings so memory is not changed). A file found damaged at save time is kept as evidence."""
        path = self.F[name]; fn = os.path.basename(path)
        why = self._save_hold.get(name)
        if why == 'unmovable' and (not os.path.exists(path) or quarantine(path)):
            self._save_hold.pop(name, None); why = None
            self.resolve(f'save-held|{name}', f'{fn}: damaged original moved aside - saving again')
        if why:
            msg = (f'{fn} NOT saved: ' + ('its damaged original could not be moved aside (evidence kept)' if why == 'unmovable'
                                          else 'it could not be read at start-up and is never saved over until a restart')
                   + ' - entries stay paused; changes are kept in memory only')
            new_inc = not (self.health.get('incidents', {}).get(f'save-held|{name}') or {}).get('open') if hasattr(self, 'health') else False
            if hasattr(self, 'health'): self.err(msg, key=f'save-held|{name}')
            else: log.warning(msg)
            if new_inc:
                try: self.notify('DATA FILE PROBLEM: ' + msg)
                except Exception: pass
            if strict: raise OSError(msg)
            return False
        if name in ('state', 'settings'):
            obj = dict(obj, schema_version=STATE_SCHEMA if name == 'state' else SETTINGS_SCHEMA)
            if name == 'settings': obj = scrub_secrets(obj)
        try:
            ev = save_json(path, obj, backup=True, strict=True)
        except Exception as ex:                 # AUD-05 r2: disk full, a held/locked file, an unsupported value ...
            self._persist_fault(name, ex)
            if strict: raise
            return False
        if ev:
            self._integrity_alert(f'integrity|{name}|save', f'{fn} was found damaged on disk at save time - kept as '
                                                             f'{os.path.basename(ev)} and replaced by the current in-memory copy')
        unt = vars(self).setdefault('state_untrusted', {})
        if name in unt:                           # cleared only by a successful save of the WHOLE document
            unt.pop(name, None)
            if hasattr(self, 'health'):
                self.resolve(f'persist|{name}', f'{fn} saved again - new risk allowed once entries are resumed')
        return True

    def _persist_fault(self, name, ex):
        """AUD-05 r2: a safety file could not be written. Latch `state_untrusted` (blocks every risk-adding path: entries,
        adds, grid starts/adds, maker placements), pause entries (persisted when settings.json can still be written), alert
        once. Stops, closes, reconcile and the verifier keep running."""
        unt = vars(self).setdefault('state_untrusted', {})
        first = name not in unt
        why = f'{type(ex).__name__}: {str(ex)[:120]}'
        unt[name] = dict(why=why, t=time.time())
        S_ = getattr(self, 'S', None)
        if isinstance(S_, dict) and not S_.get('ENTRIES_PAUSED'):
            S_['ENTRIES_PAUSED'] = True
            if name != 'settings':
                try: self._save_safe('settings', self._settings_on_disk(S_))
                except Exception: pass
        msg = (f'{os.path.basename(self.F[name])} could not be saved ({why}) - NO new risk (entries, adds, grids, maker orders) '
               'until it saves again; stops, closes and reconcile keep running; entries paused')
        if first: self._integrity_alert(f'persist|{name}', msg)
        elif hasattr(self, 'health'): self.err(msg, key=f'persist|{name}')

    def persist_block(self):
        """AUD-05 r2/r5: THE central no-new-risk gate (entries, adds, grid starts/adds, maker placements): a safety file that
        cannot be saved, or an unresolved install / account binding (only confirm_install clears that - resuming entries
        does not). None = fine."""
        unt = getattr(self, 'state_untrusted', None)
        if unt: return f"data file not saved ({', '.join(sorted(unt))}.json) - no new risk until it saves again"
        if (getattr(self, 'state', None) or {}).get('cohort_closing'):         # RUN-PACK-01: nothing may open between cohorts
            return 'PAPER cohort boundary pending - no new risk until it completes or is aborted'
        return self.install_block()

    def install_block(self):
        """AUD-05 r5: reason while the account this data folder belongs to is unresolved (None = confirmed)."""
        if getattr(self, '_install_bad', None) or getattr(self, 'install_mismatch', None):
            return 'account not confirmed for this data folder - type THIS_ACCOUNT in Settings first'
        return None

    def _send(self, fn, *a, **cids):
        """Call an exchange order function with explicit client ids when it DECLARES them (binance_client.Futures does; an
        offline harness / test fake may not - checked by signature, never by class, since harnesses replace the class)."""
        try:
            prm = inspect.signature(fn).parameters
            cids = {k: v for k, v in cids.items() if k in prm and prm[k].kind != prm[k].VAR_KEYWORD}
        except (TypeError, ValueError):
            cids = {}
        return fn(*a, **cids)

    # ------------------------------------------------------------ notifications (Telegram, optional)
    def notify(self, text):
        S_ = self.S
        tok = self.cfg.get('TELEGRAM_TOKEN') or S_.get('TELEGRAM_TOKEN')
        if not (S_.get('TELEGRAM_ON') and tok and S_.get('TELEGRAM_CHAT')): return
        def _send():
            try:
                import requests
                requests.post(f"https://api.telegram.org/bot{tok}/sendMessage", timeout=10,
                              data=dict(chat_id=S_['TELEGRAM_CHAT'], text=f"[ZackBot {'LIVE' if self.live else 'paper'}] {text}"))
            except Exception as ex: log.warning('telegram send failed: ' + type(ex).__name__)
        try:                                     # CLOCK-1021 (Codex r1 F1): an alert that cannot start its thread is logged,
            threading.Thread(target=_send, daemon=True).start()   # never raised into the trading path that sent it
        except Exception as ex: log.warning('telegram send not started: ' + type(ex).__name__)

    # ------------------------------------------------------------ settings
    def load_settings(self):
        s = copy.deepcopy(GLOBAL_DEFAULTS)
        try: unredacted = redact_settings_files(os.path.dirname(self.F['settings']))   # AUD-05 r3/r4: no legacy secret survives a load
        except Exception as ex: unredacted = [f'scan failed ({type(ex).__name__})']
        if unredacted and hasattr(self, '_integrity_alert'):
            self._integrity_alert('secret-unresolved', 'a legacy Telegram token may still be stored in clear text in: '
                                  + ', '.join(unredacted)[:150] + ' - it could not be redacted; remove these files by hand')
        got, status = Engine._load_safe(self, 'settings', dict, initialized=vars(self).get('_installed'))
        #   AUD-05: corrupt -> older .bak; none -> defaults; either way ENTRIES PAUSED; missing on an initialized install ->
        #   fail closed (called unbound: the offline UI harness loads settings on a bare namespace)
        if got: s.update(got)
        if status != 'ok': s['ENTRIES_PAUSED'] = True
        s.pop('schema_version', None)
        for k in SECRET_SETTING_KEYS: s.pop(k, None)              # AUD-05 r2: never in S (the app migrated it to the config)
        try: s['ROTATION_MGMT_OVERLAY'] = clean_rotation_overlay(s.get('ROTATION_MGMT_OVERLAY') or {})
        except ValueError as ex:                                  # invalid on disk -> defaults-only (today's behaviour)
            log.warning(f'rotation management overlay ignored: {ex}')
            if hasattr(self, '_integrity_alert'):
                self._integrity_alert('integrity|rotation-overlay', f'settings ROTATION_MGMT_OVERLAY invalid ({str(ex)[:120]}) '
                                      '- ignored, rotation slots use strategy defaults')
            s['ROTATION_MGMT_OVERLAY'] = {}
        if 'SLEEVES' not in s:
            s['SLEEVES'] = (breadth_sleeves(tradfi=s.get('TRADFI_ENABLED') is True and getattr(self, 'live', True) is False,
                                            overlay=s['ROTATION_MGMT_OVERLAY'])
                            if s.get('PRESET') == ROTATION_PRESET
                            else copy.deepcopy(PRESETS[s.get('PRESET', 'original')]['sleeves']))
        if isinstance(s.get('SLEEVES'), list):
            research = [x for x in s['SLEEVES'] if isinstance(x, dict) and x.get('key') in RESEARCH_ONLY_KEYS]
            if research:
                s['SLEEVES'] = [x for x in s['SLEEVES'] if not (isinstance(x, dict) and x.get('key') in RESEARCH_ONLY_KEYS)]
                keys = ', '.join(sorted({str(x.get('key'))[:30] for x in research}))
                log.warning(f'research-only runtime sleeves dropped on load: {keys}')
                if hasattr(self, '_integrity_alert'):
                    self._integrity_alert('integrity|research-only-sleeve',
                                          f'research-only runtime sleeves were refused and dropped: {keys}')
        for k in ('RISK_PER_TRADE', 'MAX_POSITIONS_PER_SLEEVE', 'STOP_ATR', 'SPLIT_ST', 'SLEEVE_ST', 'SLEEVE_TSM'):
            s.pop(k, None)                                       # v1 keys
        s['SYMBOLS_ON'] = {sym: s.get('SYMBOLS_ON', {}).get(sym, True) for sym in s['UNIVERSE']}
        if not isinstance(s.get('RISK_RULES'), dict): s['RISK_RULES'] = {}
        if not isinstance(s.get('GOVERNOR'), dict): s['GOVERNOR'] = dict(mode='off', rules=[])
        s.setdefault('GRID_SLOTS', [])
        if not isinstance(s.get('MARKET_COLLECTOR'), bool): s['MARKET_COLLECTOR'] = True
        raw_ctrl = (s.get('CTRL_BIAS', _CTRL_MISSING), s.get('CTRL_RISK', _CTRL_MISSING))
        cb = ctrl_norm(*raw_ctrl)                    # missing old risk -> today's behaviour; corrupt risk -> Low
        if cb != raw_ctrl:
            log.warning(f"CTRL-01: direction/risk control {str(s.get('CTRL_BIAS'))[:30]!r}/{str(s.get('CTRL_RISK'))[:30]!r} "
                        f'invalid - using {cb[0]}/{cb[1]} (current behaviour)')
        s['CTRL_BIAS'], s['CTRL_RISK'] = cb
        self.S = s

    def risk_rules_cfg(self):
        """RISK_RULES merged over the defaults (a partial setting only overrides what it names)."""
        out = {}
        for k, d in RISK_RULE_DEFAULTS.items():
            v = (self.S.get('RISK_RULES') or {}).get(k) or {}
            out[k] = dict(d, **(v if isinstance(v, dict) else {}))
            if out[k]['mode'] not in ('off', 'warn', 'enforce'): out[k]['mode'] = 'warn'
        return out

    SETTINGS_SECRET_KEYS = SECRET_SETTING_KEYS            # live only in the encrypted config (app.write_cfg), never settings.json

    @classmethod
    def _settings_on_disk(cls, s):
        """What settings.json may hold: everything except secrets (the Telegram token belongs to the encrypted config; the
        Telegram PIN is stored only as its pbkdf2 hash). Defense in depth for CodeQL py/clear-text-storage on PR #30."""
        return {k: v for k, v in s.items() if k not in cls.SETTINGS_SECRET_KEYS}

    def save_settings(self):
        return self._save_safe('settings', self._settings_on_disk(self.S))

    def commit_settings(self, ns):
        """AUD-05: apply a fully validated settings dict atomically: written to disk first (durable, with .bak) - a failed
        save raises and leaves memory untouched - then every changed top-level key is applied in one step under the lock
        (unchanged keys keep their objects)."""
        with self.lock:
            self._save_safe('settings', self._settings_on_disk(ns), strict=True)
            for k in [k for k in self.S if k not in ns]: self.S.pop(k)
            for k, v in ns.items():
                if k not in self.S or self.S[k] != v: self.S[k] = v

    def apply_preset(self, name, overlay=None):
        """overlay (rotation only): explicit ROTATION_MGMT_OVERLAY; None = taken from the current sleeves when they are
        the owner's custom sleeves or an earlier rotation and carry one (a named profile's built-in management is not
        carried); otherwise the stored ROTATION_MGMT_OVERLAY is kept - a stored overlay is never silently wiped."""
        ov = None
        if name == ROTATION_PRESET:
            if getattr(self, 'live', True) is not False:      # BREADTH-01 B2: PAPER/testnet only, fail closed
                raise ValueError('the breadth rotation is PAPER/testnet only - refused in live mode')
            if overlay is not None: ov = clean_rotation_overlay(overlay)
            else:
                ov = (rotation_overlay_from(self.S.get('SLEEVES'))
                      if self.S.get('PRESET') in ('custom', ROTATION_PRESET) else {})
                if not ov: ov = clean_rotation_overlay(self.S.get('ROTATION_MGMT_OVERLAY') or {})
            sleeves, label = breadth_sleeves(tradfi=self.tradfi_on(), overlay=ov), ROTATION_NAME
        else:
            sleeves, label = copy.deepcopy(PRESETS[name]['sleeves']), PRESETS[name]['name']
        with self.lock:
            if FC.CANARY_KEY in (self.S or {}):            # FACTORY-F01-ACT-01: staged canary -> the C-F01 card is frozen
                raise ValueError(PRESET_FROZEN)
            self.S['SLEEVES'] = sleeves
            self.S['PRESET'] = name
            if ov is not None: self.S['ROTATION_MGMT_OVERLAY'] = ov
            self.save_settings()
        if ov: log.info(f'rotation management overlay: {ov}')
        log.info(f'preset applied: {label} (open trades keep their own management)')

    def rotation_block(self, sl, ts=None):
        """BREADTH-01 B2: why a NEW automatic entry of this slot is refused by the breadth rotation, or None. Only new
        entries consult it - stops, exits, adds and management of open lots never do. Live mode refuses every entry."""
        if self.S.get('PRESET') != ROTATION_PRESET: return None
        if getattr(self, 'live', True) is not False: return 'breadth rotation is PAPER/testnet only - no entries in live mode'
        if (sl or {}).get('key') in ROTATION_ENTRY_DISABLED:
            return f"rotation: {sl['key']} disabled for new entries (no dev-window edge) - open lots stay managed"
        r = rotation_at(ts, **self._rot_kw())
        if (sl or {}).get('id') not in r['active']:
            return f"rotation: slot not in the active group {r['index'] + 1}/{r['groups']} (next switch {r['next_switch']})"
        return None

    def rotation_status(self, ts=None):
        """Current breadth rotation (for the status snapshot). on=False when another profile is active."""
        return dict(rotation_at(ts, **self._rot_kw()), on=self.S.get('PRESET') == ROTATION_PRESET, paper_only=True,
                    live_refused=getattr(self, 'live', True) is not False, tradfi=self.tradfi_on())

    # ------------------------------------------------------------ TRADFI-01 T3/T4
    def tradfi_on(self):
        """TradFi (gold + 12 US stock perps) is opt-in AND PAPER/testnet only: S['TRADFI_ENABLED'] is True and not live.
        In live mode the flag is ignored (refused, fail closed)."""
        return self.S.get('TRADFI_ENABLED') is True and getattr(self, 'live', True) is False

    def _rot_kw(self):
        return dict(tradfi=True) if self.tradfi_on() else {}          # off: the exact B2 call

    def sync_tradfi_slots(self):
        """Rotation profile + TRADFI on: add the missing TRADFI_SLOTS and refresh every rotation slot's share to the new
        group sizes. Never removes a slot (open lots keep their owner); with TRADFI off their tiers resolve to [] and they are
        in no active group, so they never open anything. Returns the ids added."""
        if self.S.get('PRESET') != ROTATION_PRESET or not self.tradfi_on(): return []
        want = {x['id']: x for x in breadth_sleeves(tradfi=True, overlay=self.S.get('ROTATION_MGMT_OVERLAY') or {})}
        with self.lock:
            have = {x['id'] for x in self.S['SLEEVES']}
            add = [want[i] for i in want if i not in have]
            if not add: return []
            for x in self.S['SLEEVES']:
                if x['id'] in want: x['share'] = want[x['id']]['share']
            self.S['SLEEVES'].extend(add)
            self.save_settings()
        log.info(f"TRADFI: rotation slots added {[x['id'] for x in add]}")
        return [x['id'] for x in add]

    # ------------------------------------------------------------ SCALP-4 (PAPER)
    def scalp_block(self, sl, ts=None):
        """Rotation gate for a NEW automatic entry, with the SCALP-4 slots folded in. A scalp-strategy slot: refused in live
        mode (any profile, fail closed); in PAPER always eligible (it is not part of the rotation - its own `enabled` flag,
        checked before this, switches it). Every other slot: exactly rotation_block. Open lots never consult it.
        FACTORY-CAND-01: a candidate slot is gated like a scalp slot (PAPER only, outside the rotation)."""
        if (sl or {}).get('id') in CANDIDATE_SLOTS:
            if getattr(self, 'live', True) is not False: return 'factory candidate slots are PAPER/testnet only - no entries in live mode'
            return None
        if (sl or {}).get('key') in SCALP_KEYS:
            if getattr(self, 'live', True) is not False: return 'scalp slots are PAPER/testnet only - no entries in live mode'
            return None
        return self.rotation_block(sl, ts)

    def sync_scalp_slots(self):
        """Rotation profile in PAPER: add the scalp slots an installed bot's saved SLEEVES lack (saved before SCALP-4).
        Only appends - existing slot entries (ids, shares, enabled flags, mgmt) are never touched; idempotent. Returns the
        ids added."""
        if self.S.get('PRESET') != ROTATION_PRESET or getattr(self, 'live', True) is not False: return []
        with self.lock:
            new, added = with_scalp_slots(self.S.get('SLEEVES'))
            if not added: return []
            self.S['SLEEVES'][len(self.S['SLEEVES']):] = new[len(self.S['SLEEVES']):]
            self.save_settings()
        log.info(f'SCALP-4: PAPER scalp slots added {added}')
        return added

    def sync_candidate_slots(self):
        """FACTORY-CAND-01, as sync_scalp_slots: rotation profile in PAPER only, appends the missing candidate slots (default
        OFF); existing slot entries are never touched; idempotent. Returns the ids added."""
        if self.S.get('PRESET') != ROTATION_PRESET or getattr(self, 'live', True) is not False: return []
        with self.lock:
            new, added = with_candidate_slots(self.S.get('SLEEVES'))
            if not added: return []
            self.S['SLEEVES'][len(self.S['SLEEVES']):] = new[len(self.S['SLEEVES']):]
            self.save_settings()
        log.info(f'FACTORY-CAND-01: PAPER candidate slots added {added} (off)')
        return added

    def _claims(self, skip_pending=None):
        """FACTORY-CAND-01: (slot id, symbol) of every open lot AND every working entry (pending / resting / unconfirmed - a
        coin is reserved before it becomes a lot). An unconfirmed entry's slot comes from its plan, else its key."""
        st = self.state
        out = [(l['sleeve'], l['symbol']) for l in st['lots'].values()]
        out += [(p.get('sleeve'), p.get('symbol')) for k, p in (st.get('pending_entries') or {}).items() if k != skip_pending]
        out += [(r.get('sleeve'), r.get('symbol')) for r in (st.get('resting_entries') or {}).values()]
        out += [(candidate_owner(u, k), u.get('symbol')) for k, u in (st.get('unconfirmed_entries') or {}).items()]
        cur = getattr(self, '_defer_cur', None)          # FACTORY-CAND-02 (OQ5): a deferred entry reserves its coin too
        out += [(r['sl'].get('id'), r['sym']) for r in (getattr(self, '_deferred', None) or ()) if r is not cur]
        return out

    def candidate_block(self, sl, sym, skip_pending=None):
        """FACTORY-CAND-01: a NEW entry of a candidate slot on a coin another slot holds or has an entry working on, or of any
        slot on a coin a candidate holds / is entering, is refused - each candidate's lots, fills and stops stay its own; the
        correlated family's ONE cap counts its lots and working entries. None = not blocked."""
        sid = (sl or {}).get('id')
        claims = self._claims(skip_pending)
        for owner, s in claims:
            if s == sym and owner != sid and (sid in CANDIDATE_SLOTS or owner in CANDIDATE_SLOTS):
                return f'candidate isolation: slot {owner} holds this coin'
        fam = CANDIDATE_FAMILY.get(sid)
        if fam is not None:
            n = sum(1 for owner, _s in claims if CANDIDATE_FAMILY.get(owner) == fam)
            if n >= CANDIDATE_MAX_POS: return f'candidate family {fam}: {n} open (one shared cap of {CANDIDATE_MAX_POS})'
        return None

    @staticmethod
    def candidate_drift(sl):
        """FACTORY-CAND-01: the card fields where a candidate slot differs from its frozen card (empty = none)."""
        card = next((c for c in candidate_sleeves() if c['id'] == (sl or {}).get('id')), None)
        if card is None: return []
        def norm(f, v):                                  # FACTORY-CAND-02 (OQ3): symbols compare as the exact ordered list
            if f == 'symbols' and isinstance(v, (list, tuple)): return list(v)
            return (v or {}) if f == 'mgmt' else v
        return [f for f in CANDIDATE_CARD if norm(f, sl.get(f)) != norm(f, card[f])]

    def candidate_guard(self, now=None):
        """FACTORY-CAND-01 automatic disable (under the lock, every cycle): an enabled candidate slot is switched off when a
        lot of it has lost its exchange stop (restoring / owner_check), a closed trade of it still has unmeasured costs
        CANDIDATE_COST_PENDING_S after closing, or its slot drifted from the frozen card (candidate_drift). Only new entries stop: open lots keep their stop and management. The reason
        stays in state['candidate_disabled'] for the panel; switching the slot back on is Integration's call. Returns the
        ids switched off; never raises. The guard fails CLOSED: an error of its own switches every enabled candidate off.
        FACTORY-CAND-02 (6507748888): a member's disable, or family members out of CANDIDATE_SLOTS order, switches every
        enabled member of its CANDIDATE_FAMILY off in the same pass; each reason names the triggering member and cause."""
        with self.lock:
            off = []
            try:
                now = time.time() if now is None else now
                on, trig = [sl for sl in self.S.get('SLEEVES') or [] if sl.get('id') in CANDIDATE_SLOTS and sl.get('enabled')], {}
                for sl in on:
                    drift = self.candidate_drift(sl)
                    why = f"drift: {', '.join(drift)} differ from the frozen card" if drift else None
                    why = why or next((f"protection: {l['symbol']} stop {l.get('stop_miss_why')}" for l in self.state['lots'].values()
                                       if l['sleeve'] == sl['id'] and l.get('stop_miss') and l.get('stop_miss_why') in CANDIDATE_STOP_FAIL), None)
                    for h in self.history if why is None else ():      # FACTORY-CAND-02 (OQ6): every row, not the last 3000
                        if h.get('sleeve') != sl['id'] or AC.row_view(h)['status'] != 'pending': continue
                        try: age = now - pd.Timestamp(h['closed']).timestamp()
                        except (KeyError, TypeError, ValueError): age = float('inf')
                        if age >= CANDIDATE_COST_PENDING_S:
                            why = f"accounting: {h.get('symbol')} trade costs unmeasured {age / 3600:.1f} h after close"; break
                    if why is None: why = self._candidate_pending_why(sl['id'], now)    # OQ6: the durable index
                    if why: trig.setdefault(sl['id'], why)
                for fam in set(CANDIDATE_FAMILY.values()):           # OQ2: enabled members in CANDIDATE_SLOTS priority order
                    got = [sl['id'] for sl in on if CANDIDATE_FAMILY.get(sl['id']) == fam]
                    want = [i for i in CANDIDATE_SLOTS if i in got]
                    if len(got) > 1 and got != want:
                        for i in got: trig.setdefault(i, f"drift: family {fam} order {got} differs from the pinned priority {want}")
                for sl in on:                                        # OQ1: one member off -> every enabled member of its family off
                    why, fam = trig.get(sl['id']), CANDIDATE_FAMILY.get(sl['id'])
                    src = next((i for i in trig if fam is not None and CANDIDATE_FAMILY.get(i) == fam), None) if why is None else None
                    if src: why = f"family {fam} fail-closed by {src}: {trig[src]}"
                    if why:
                        sl['enabled'] = False
                        self.state.setdefault('candidate_disabled', {})[sl['id']] = dict(why=why, t=now_utc().isoformat(timespec='seconds'))
                        self.err(f"FACTORY candidate {sl['id']} switched off: {why} - open lots stay protected and managed")
                        off.append(sl['id'])
                if off: self.save_settings(); self.save_state()
            except Exception as e:
                log.warning(f'candidate guard failed ({type(e).__name__}: {e}) - every enabled candidate is switched off')
                try:
                    for sl in self.S.get('SLEEVES') or []:
                        if sl.get('id') not in CANDIDATE_SLOTS or not sl.get('enabled'): continue
                        sl['enabled'] = False
                        self.state.setdefault('candidate_disabled', {})[sl['id']] = dict(
                            why=f'guard_error: {type(e).__name__}', t=now_utc().isoformat(timespec='seconds'))
                        if sl['id'] not in off: off.append(sl['id'])
                    self.err(f'FACTORY candidate guard failed ({type(e).__name__}) - candidates {off} switched off; open lots stay protected')
                except Exception: pass
                for save in (self.save_settings, self.save_state):           # durable where possible; never raises
                    try: save()
                    except Exception: pass
            return off

    # ------------------------------------------------------------ FACTORY-F01-IMPL-01: bounded C-F01 PAPER canary
    def f01_canary_block(self, sl):
        """Refusal text for a NEW automatic C-F01 entry, else None. Other slots -> None (unchanged). C-F01 trades only inside
        the bounded canary (Codex 6514109966 #2): the flag (settings F01_CANARY) missing, malformed or OFF, ON outside
        PAPER / testnet, a malformed config, before the frozen start, at a bound (30 days / 8 closed trades / 4.0 R measured
        drawdown), a pending-cost or uncountable C-F01 close -> refused (fail closed, logged once per reason). Never closes
        or touches an open lot (OQ8)."""
        if (sl or {}).get('id') != FC.SLOT: return None
        try:
            cfg = FC.config(self.S)
            if cfg is None:
                why = 'F01 canary flag missing, malformed or OFF - C-F01 trades only inside the bounded canary (fail closed)'
            else:
                why = FC.env_refusal(getattr(self, 'live', True), getattr(getattr(self, 'trade', None), 'base', None), TESTNET)
            if why is None:
                why = FC.bound_status(cfg, self.history, self.state.get(CANDIDATE_PENDING_KEY), now_utc(),
                                      extra=getattr(self, 'cohort_rows', None) or (),
                                      acked=self.state.get(CEA.ACK_KEY))['block']     # CAND-EVICT-ACK-01 A7
        except Exception as e:
            why = f'F01 canary: bound check failed ({type(e).__name__}) - no new C-F01 entry (fail closed)'
        if why and why != getattr(self, '_f01_last', None):
            self._f01_last = why
            log.warning(f'FACTORY-F01 canary: {why}')
        return why

    def f01_canary_preflight(self, pins_expected=None, write=False):
        """The contract's C1-C10 start record (nothing is switched, saved or sent). pins_expected: the contract's
        pinned_function_sha256 map, re-hashed against this build's source; C9 also compares the installed-build provenance
        (build_info.BUILD_ID + matching build.json source_commit) and the running source manifest with the source_commit /
        source_manifest frozen in F01_CANARY. Two-stage start: run with C-F01 disabled and a future start_utc. The record's
        sha256 is returned in 'record_sha256'; write=True also stores it as an immutable 'preflight' extract."""
        sl = next((x for x in self.S.get('SLEEVES') or [] if x.get('id') == FC.SLOT), None)
        try: ctrl = (self.ctrl_now() or {}).get('long_factor')
        except Exception: ctrl = None
        pf = FC.preflight(self.S, self.state, live=getattr(self, 'live', True), base=getattr(getattr(self, 'trade', None), 'base', None),
                            testnet=TESTNET, deferred=getattr(self, '_deferred', None) or (),
                            drift=self.candidate_drift(sl) if sl else None, governor_mult=self.governor_mult(),
                            kelly_mult=self.kelly_mult(sl) if sl else None, ctrl_long_factor=ctrl, now=now_utc(),
                            identity=FC.running_identity(os.path.dirname(self.F['install'])),
                            pins_expected=pins_expected, pins_actual=FC.function_pins(pins_expected or {}))
        pf['record_sha256'] = FC.sha256(FC.canonical(pf))
        if write:
            rec = dict(pf, kind='preflight'); rec.pop('record_sha256')
            pf['extract_sha256'] = self._f01_extract('preflight', lambda: rec)
        return pf

    def _f01_frame(self, sym, tf, df):
        """The closed 4h frame engine.candles hands to compute_signals, hashed (FC.frame_record) and kept per symbol for the
        decision extracts; written as a 'frame' extract only while the canary is ON in PAPER/testnet with a cohort_dir.
        Observe only: nothing reads it back into signals, and it never raises into trading."""
        try:
            if FC.config(getattr(self, 'S', None)) is None: return
            rec = FC.frame_record(sym, tf, df)
            self.__dict__.setdefault('_f01_fh', {})[sym] = rec
            self._f01_extract('frame', lambda: rec)
        except Exception as e:
            log.warning(f'FACTORY-F01 frame record {sym} not written: {type(e).__name__}')

    def _f01_extract(self, kind, make):
        """Write one immutable C-F01 extract when the canary is ON in PAPER/testnet and settings name a cohort_dir.
        Observe only: never raises into a trading path."""
        try:
            cfg = FC.config(self.S)
            if cfg is None or not cfg['cohort_dir']: return None
            if FC.env_refusal(getattr(self, 'live', True), getattr(getattr(self, 'trade', None), 'base', None), TESTNET): return None
            return FC.ExtractWriter(cfg['cohort_dir']).write(kind, make())
        except Exception as e:
            log.warning(f'FACTORY-F01 extract ({kind}) not written: {type(e).__name__}: {e}')
            return None

    def _f01_decision(self, sym, sg, outcome, reason, logged_at):
        def make():
            claims = self._claims()
            fam = sum(1 for o, _s in claims if CANDIDATE_FAMILY.get(o) == CANDIDATE_FAMILY[FC.SLOT])
            held = sum(1 for l in self.state['lots'].values() if l['sleeve'] == FC.SLOT)
            fr = (getattr(self, '_f01_fh', None) or {}).get(sym)
            if fr and FC._ts(FC._iso(sg.get('time'))) != FC._ts(fr.get('last_bar_open')): fr = None   # another bar's frame
            return FC.decision_record(sym, sg, outcome, reason, logged_at, self._sig_raw.get(f'{FC.SLOT}|{sym}'), fam, held,
                                      FC.config(self.S), fr)
        return self._f01_extract('decision', make)

    def is_tradfi(self, sym):
        return sym in TU.GOLD_FAMILY or sym in TU.STOCK_SET or sym in TU.OIL_SET or \
            (getattr(self, 'rules', None) or {}).get(sym, {}).get('kind') == 'tradfi'

    def tradfi_block(self, sl, sym, side, size=None, ts=None, manual=False):
        """TRADFI-01 admission for a NEW entry (stops / exits / adds / management never consult it). Reason or None.
        Non-TradFi symbols -> None. PAXGUSDT is an ordinary perp: with TRADFI off it is untouched (B2 behaviour)."""
        if sym in TU.OIL_SET: return 'TRADFI oil is disabled'
        if not self.is_tradfi(sym): return None
        if sym == 'PAXGUSDT' and not self.tradfi_on(): return None
        if getattr(self, 'live', True) is not False: return 'TRADFI is PAPER/testnet only - refused in live mode'
        if not self.tradfi_on(): return 'TRADFI disabled - no new entries on this symbol (open trades stay managed)'
        if not manual:
            key = (sl or {}).get('key')
            fam = BREADTH_FAMILY.get(key, 'Other')   # real B2 labels; tradfi_session normalises case, unknown -> session-only
            t = time.time() if ts is None else ts
            if not TS.entry_allowed(sym, fam, t):
                return f'tradfi_session: US cash session {TS.us_cash_session(t)} - no new {fam} entry on {sym}'
            allowed = (TRADFI_KEYS_GOLD if sym in TU.GOLD_FAMILY else TRADFI_KEYS_HIGH_BETA if sym in TU.HIGH_BETA
                       else TRADFI_KEYS_MEGA)
            if key not in allowed or 'dca' in self.mgmt(sl):
                return f'tradfi_policy: {key} is not an approved strategy for {sym}'
        if sym in TU.GOLD_FAMILY: return self._gold_family_block(side, size)
        return None

    def _gold_family_block(self, side, size=None):
        """Codex ruling d: XAUUSDT + PAXGUSDT = ONE family. A second same-direction gold position is refused; the opposite
        direction needs hedge mode and must fit the shared position / risk / notional budget."""
        st = self.state
        lots = [l for l in st['lots'].values() if l['symbol'] in TU.GOLD_FAMILY]
        work = [p for p in list(st.get('pending_entries', {}).values()) + list(st.get('resting_entries', {}).values())
                if p.get('symbol') in TU.GOLD_FAMILY]
        if any(x.get('side') == side for x in lots + work):
            return f'gold_family_cap: a {side} gold position (XAUUSDT/PAXGUSDT) is already open or working'
        if (lots or work) and not self.hedge: return 'gold_family_cap: opposite gold position needs hedge mode'
        if len(lots) + len(work) >= GOLD_FAMILY_MAX_POS: return f'gold_family_cap: family max positions ({GOLD_FAMILY_MAX_POS})'
        if size: return self._gold_family_budget(lots, float(size.get('risk') or 0.0), float(size.get('notional') or 0.0))
        return None

    def _gold_family_budget(self, lots, add_risk, add_notional):
        """Shared XAU+PAXG risk / notional budget (ruling d) for new entries AND adds (pyramid / DCA) on gold lots."""
        eq = self.guard_eq or self.last_eq or 0.0
        if eq <= 0: return 'gold_family_cap: equity unknown'
        risk = sum(float(l.get('risk_usd') or 0.0) for l in lots) + add_risk
        notional = sum(l['qty'] * l['avg'] for l in lots) + add_notional
        if risk > GOLD_FAMILY_RISK_EQ * eq + 1e-9:
            return f'gold_family_cap: family risk {risk:.2f} > {GOLD_FAMILY_RISK_EQ:.0%} of equity'
        cap = self.S['MAX_LEVERAGE'] * eq * GOLD_FAMILY_NOTIONAL_SLOTS / ROTATION_MAX_ACTIVE
        if notional > cap + 1e-9: return f'gold_family_cap: family notional {notional:.2f} > {cap:.2f}'
        return None

    def sleeve_symbols(self, sl, include_off=False):
        u = [s for s in self.S['UNIVERSE'] if s in self.rules]
        if sl['symbols'] == 'core8': base = [s for s in CORE8 if s in u]
        elif sl['symbols'] == 'all': base = [s for s in u if self.rules[s].get('kind') != 'tradfi']   # TRADFI-01: crypto only
        elif isinstance(sl['symbols'], str) and sl['symbols'] in TRADFI_TIERS:
            base = [s for s in tradfi_tier_symbols(sl['symbols']) if s in self.rules] if self.tradfi_on() else []
        else: base = [s for s in sl['symbols'] if s in self.rules]
        return [s for s in base if include_off or self.S['SYMBOLS_ON'].get(s, True)]

    def mgmt(self, sl):
        return S.merge_mgmt(sl['key'], sl.get('mgmt'))

    # ------------------------------------------------------------ exchange setup
    def connect(self):
        info = self.trade.exchange_info()
        on = self.tradfi_on()                                  # TRADFI-01: opt-in, PAPER only (ignored in live)
        if self.S.get('TRADFI_ENABLED') and not on: log.warning('TRADFI_ENABLED ignored: TradFi is PAPER/testnet only')
        held = set() if self.live else ({l['symbol'] for l in (getattr(self, 'state', None) or {}).get('lots', {}).values()}
                                        & set(TU.TRADFI_ALLOW_LIST))          # restart with TRADFI off: still manage these
        if on or held:
            self.rules = F.rules_from_exchange_info(info, allow_tradfi=True)
            if not on: self.rules = {k: v for k, v in self.rules.items() if v.get('kind') != 'tradfi' or k in held}
        else:
            self.rules = F.rules_from_exchange_info(info)      # BT02: the one shared parser (same filters / defaults as before)
        self.tradfi_universe = [s for s in TU.TRADFI_ALLOW_LIST if s in self.rules] if on else []
        self.rules_meta = dict(source='exchangeInfo (live connection)', environment='mainnet' if self.live else 'testnet',
                               fetched_at=now_utc().isoformat(timespec='seconds'), verified=True)
        missing = [s for s in self.S['UNIVERSE'] if s not in self.rules]
        if missing: log.warning(f'not tradable on this exchange, skipped: {missing}')
        if self.cfg.get('API_KEY'):
            try:
                self.hedge = self.trade.hedge_mode()
                if not self.hedge:
                    if not self.trade.positions():
                        self.trade.set_hedge_mode(True); self.hedge = True
                        log.info('Hedge mode switched ON (longs and shorts can run together)')
                    else:
                        log.warning('Account has open positions in one-way mode: shorts disabled until flat')
            except Exception as e:
                if self._exchange_down(e): raise          # T05b: Binance unreachable -> the whole connect is retried later
                log.warning(f'hedge mode check failed: {e}')
            self.equity()
        self.connected = True
        caps = self.risk_caps_block()                   # CAPS-01: say it at start, not first at the next signal
        if caps:
            log.error(caps); self.notify(f'⛔ {caps}. Open trades, stops and exits keep running.')
        if on: self.sync_tradfi_slots()
        self.sync_scalp_slots()                         # SCALP-4: PAPER rotation only; appends missing slots, idempotent
        self.sync_candidate_slots()                     # FACTORY-CAND-01: the same, for the factory candidate slots (off)

    # ------------------------------------------------------------ helpers
    @staticmethod
    def _rd(x, step):
        return F.round_step(x, step)                     # BT02: moved verbatim to feasibility.round_step

    @staticmethod
    def _qty_tol(step):
        """Engine lots and Binance positions are both whole multiples of the step, so any difference of one step or more
        is real (a stop fill, a partial fill, a manual close). Only float noise below one step is tolerated - never a whole
        step per lot: with a coarse step (DOGE/1000PEPE step 1, or a 0.002 BTC lot at step 0.001) that hid full stop-outs."""
        return 0.99 * step

    def _dust_cap(self, sym, px=None):
        """A position strictly below this size is dust: under Binance's minimum quantity or minimum notional, so it cannot be
        traded or closed normally (0 = no rule known)."""
        r = self.rules.get(sym)
        if r is None: return 0.0
        return max(r['min_qty'], r['min_notional'] / px if px else 0.0)

    @staticmethod
    def _fmt(x, step):
        return f'{x:.{F.step_decimals(step)}f}'          # LANE3-F6: 0.75 on a 0.25 grid is sent as '0.75', never '0.8'

    def bot_unrealized(self):
        """Open P&L of the engine's own lots on the latest mark prices (falls back to the account figure)."""
        lots = list(self.state['lots'].values())
        if not lots: return 0.0
        if self.marks and all(l['symbol'] in self.marks for l in lots):
            # FILL-PNL-02 (Codex P1-2): measured entry basis; a lot whose entry price is not measured yet counts 0 (unknown) -
            # never its booked basis as actual; min(exchange balance, capital) still carries any real loss into the guards
            return sum((1 if l['side'] == 'LONG' else -1) * (self.marks[l['symbol']] - b) * l['qty']
                       for l in lots for b in (AC.measured_avg(l),) if b is not None)
        return float(self.last_account.get('totalUnrealizedProfit', 0) or 0)

    def equity(self):
        """Returns the SIZING equity (what new trades are sized on) and refreshes guard_eq (bot capital incl. open P&L,
        what the daily-loss halt, drawdown flatten and the dashboard use).
          fixed mode:    sizing = start amount
          compound mode: sizing = start amount + closed P&L since start - withdrawals + deposits
          guard (both):  start + closed P&L + open P&L - withdrawals + deposits   (all capped by the real account)
        With start amount 0 the whole account balance is used for everything."""
        acc = self.trade.account()
        self.last_account = {k: float(acc.get(k, 0) or 0) for k in ('totalMarginBalance', 'totalInitialMargin', 'totalMaintMargin',
                                                                     'availableBalance', 'totalUnrealizedProfit', 'totalWalletBalance')}
        bal = float(acc['totalMarginBalance'])
        self.last_balance = bal
        self.health['last_sync'] = now_utc().isoformat(timespec='seconds')
        info = self.capital_info()
        base = info['base']
        if base <= 0:
            self.guard_eq = self.last_eq = bal
        else:
            self.guard_eq = max(0.0, min(bal, info['capital']))
            sizing = info['base'] + info['realized'] + info['adj_total'] if self.S.get('COMPOUND') else base
            self.last_eq = max(0.0, min(bal, sizing))
        return self.last_eq

    # ------------------------------------------------------------ capital: fixed / compounding, withdrawals, fresh starts
    def capital_info(self, acc=None):
        S = self.S
        since = S.get('CAP_SINCE') or ''
        rows = [h for h in self.history if h.get('closed', '') >= since]
        # FILL-PNL-02 (ruling 6329976227): a closed row not measured yet is never compounded as actual - capital holds at
        # the last fully reconciled checkpoint (base if none) and is revised once when every row is measured
        ck = self.state.get('cap_ckpt')
        ck = {k: v for k, v in ck.items() if k != 'since'} if isinstance(ck, dict) and ck.get('since') == since else None
        held = AC.capital_hold(rows, ck)
        if held['checkpoint'] is not None and held['checkpoint'] != ck: self.state['cap_ckpt'] = dict(held['checkpoint'], since=since)
        realized = held['realized']
        adjs = S.get('CAP_ADJ', [])
        adj = sum(a['amount'] for a in adjs)
        upnl = self.bot_unrealized()
        base = float(S.get('CAPITAL_CAP') or 0)
        cap = base + realized + adj + upnl
        self.cap = dict(mode='compound' if S.get('COMPOUND') else 'fixed', base=base, since=since, realized=round(realized, 2),
                        withdrawn=round(-sum(a['amount'] for a in adjs if a['amount'] < 0), 2),
                        deposited=round(sum(a['amount'] for a in adjs if a['amount'] > 0), 2), adj_total=round(adj, 2),
                        unrealized=round(upnl, 2), capital=round(cap, 2), growth=round((cap - adj) / base * 100 - 100, 2) if base else None,
                        sizing=round(self.last_eq or 0, 2), adj=adjs[-50:], cycles=S.get('CAP_CYCLES', [])[-50:],
                        realized_booked=round(sum(h.get('pnl') or 0 for h in rows), 2), hold=held['hold'],
                        hold_why=held['why'], realized_unmeasured_n=held['realized_unmeasured_n'],
                        unrealized_unmeasured_n=sum(1 for l in self.state['lots'].values() if AC.measured_avg(l) is None),
                        unrealized_why=sorted({str(x) for l in self.state['lots'].values() if AC.measured_avg(l) is None
                                               for x in (l.get('fill_px_partial') or ['avg_fill_adj_missing'])}),
                        pending_ack=self.pending_ack())
        return self.cap

    def shift_guards(self, delta):
        """Bot capital moved for a non-trading reason (withdrawal, deposit, new start amount): move the safety baselines with it."""
        st = self.state
        for k in ('peak_equity', 'day_start_equity'):
            if st.get(k) is not None: st[k] = max(0.01, st[k] + delta)

    def set_capital_base(self, new):
        with self.lock:
            new = float(new); old = float(self.S.get('CAPITAL_CAP') or 0)
            if new < 0: raise ValueError('start amount cannot be negative')
            if old > 0 and new > 0: self.shift_guards(new - old)
            else: self.state['peak_equity'] = None; self.state['day_start_equity'] = None
            self.S['CAPITAL_CAP'] = new; self.save_settings(); self.save_state()
            try: self.equity()
            except Exception as ex: log.warning(f'equity refresh: {ex}')
            if self.state.get('day_start_equity') is None and self.guard_eq: self.state['day_start_equity'] = self.state['peak_equity'] = self.guard_eq

    def capital_action(self, kind, amount=None, note=''):
        with self.lock:
            S, st, now = self.S, self.state, now_utc().isoformat(timespec='seconds')
            if not S.get('CAP_SINCE'): S['CAP_SINCE'] = now
            info = self.capital_info()
            if kind == 'compound':
                S['COMPOUND'] = bool(amount)
                if S['COMPOUND'] and not S.get('CAP_ADJ') and not S.get('CAP_CYCLES'): S['CAP_SINCE'] = now   # first time: count from today
                msg = 'compounding on - profits stay in and trade sizes grow' if S['COMPOUND'] else 'compounding off - trades sized on the fixed capital'
            elif kind in ('withdraw', 'deposit'):
                amt = abs(float(amount or 0))
                if amt <= 0: raise ValueError('enter an amount')
                if kind == 'withdraw' and amt > info['capital']: raise ValueError(f'more than the bot capital ({info["capital"]:.2f})')
                sgn = -1 if kind == 'withdraw' else 1
                S.setdefault('CAP_ADJ', []).append(dict(time=now, amount=sgn * amt, note=note or kind))
                self.shift_guards(sgn * amt)                       # a withdrawal is not a trading loss for the safety limits
                msg = f'{kind} of {amt:.2f} recorded'
            elif kind == 'reset':
                new = float(amount) if amount not in (None, '') else info['capital']
                if new <= 0: raise ValueError('start amount must be above 0')
                S.setdefault('CAP_CYCLES', []).append(dict(start=info['since'], end=now, start_cap=info['base'], end_cap=info['capital'],
                                                           pnl=info['realized'], withdrawn=info['withdrawn'], deposited=info['deposited'], note=note))
                S['CAPITAL_CAP'] = new; S['CAP_SINCE'] = now; S['CAP_ADJ'] = []
                st['peak_equity'] = None; st['day_start_equity'] = None; st['halted'] = False
                msg = f'fresh start with {new:.2f}'
            else:
                raise ValueError('unknown capital action')
            self.save_settings(); self.save_state()
            try: self.equity()
            except Exception as ex: log.warning(f'equity refresh: {ex}')
            if st.get('day_start_equity') is None and self.guard_eq: st['day_start_equity'] = st['peak_equity'] = self.guard_eq
            log.info('CAPITAL ' + msg); self.notify('💰 ' + msg)
            return msg

    def candles(self, sym, tf):
        """Closed candles with indicators. Cached until the next candle closes (no refetch on every click)."""
        step = TF_SEC[tf]
        last_closed_open = (math.floor(time.time() / step) - 1) * step * 1000
        hit = self._kc.get((sym, tf))
        if hit is not None and hit[1] >= last_closed_open:
            return hit[0]
        raw = self.data.klines(sym, tf, 1500)
        now_ms = time.time() * 1000
        # VWAPREV: keep the kline's quote volume (field 7); a source without it (replay) leaves NaN -> VWAPREV fails closed
        rows = [list(r[:7]) + [r[7] if len(r) > 7 else 'nan'] for r in raw if r[6] < now_ms]
        df = pd.DataFrame(rows, columns=['t', 'o', 'h', 'l', 'c', 'v', 'ct', 'qv']).astype(float)
        last_open = float(df.t.iloc[-1]) if len(df) else 0
        df['t'] = pd.to_datetime(df.t, unit='ms')
        df = S.indicators(df[['t', 'o', 'h', 'l', 'c', 'v', 'qv']])
        self._kc[(sym, tf)] = (df, last_open)
        if tf == '4h' and sym in CAND_FIXED18: Engine._f01_frame(self, sym, tf, df)     # FACTORY-F01-IMPL-01 (observe only)
        return df

    def _orphan_sleeves(self, tf):
        """Open lots whose strategy slot was renamed/removed still get their own strategy's exit signals."""
        ids = {x['id'] for x in self.S['SLEEVES']}; out = {}
        for l in self.state['lots'].values():
            if l.get('manual') or l.get('tf', '4h') != tf or l['sleeve'] in ids or not l.get('key_strategy'): continue
            if l['key_strategy'] not in S.STRATEGIES: continue
            out[l['sleeve']] = dict(id=l['sleeve'], key=l['key_strategy'], tf=tf, sides='both', symbols=[], params=None)
        return list(out.values())

    def compute_signals(self, tf, syms, extra=()):
        """Signals for every enabled sleeve of this timeframe, on all its symbols."""
        need_ctx = any(sl['key'] in ('rotation', 'hot_coin', 'bear_breakdown') for sl in self.S['SLEEVES'] if sl['tf'] == tf)
        universe = sorted(set(syms) | ({'BTCUSDT'} if 'BTCUSDT' in self.rules else set()))
        dfs = {}
        for s in (universe if need_ctx else syms + (['BTCUSDT'] if 'BTCUSDT' in self.rules else [])):
            try: dfs[s] = self.candles(s, tf)
            except Exception as e: log.warning(f'candles {s} {tf}: {e}')
        al = {s: d for s, d in dfs.items() if len(d) >= 250}
        if not al:                                     # not enough history on any coin yet (new listings / short cache)
            log.info(f'{tf}: fewer than 250 closed candles on every coin - no signals this cycle'); return {}, dfs
        ctx = S.build_context(al, 'BTCUSDT' if 'BTCUSDT' in al else next(iter(al)))
        out = {}
        for sl in list(self.S['SLEEVES']) + list(extra):
            if sl['tf'] != tf: continue
            for s in syms:
                if s not in al: continue
                raw = S.signals(sl['key'], al[s], ctx[s], sl.get('params'), mask_sides=False)
                d = al[s].iloc[-1]
                try:                                           # T05a: RAW signals before side masking (observe only, kept apart)
                    self._sig_raw[f"{sl['id']}|{s}"] = dict(le=bool(raw['le'][-1]), se=bool(raw['se'][-1]), sides=sl['sides'],
                                                            le_m=bool(raw['le'][-1]) and sl['sides'] in ('long', 'both'),
                                                            se_m=bool(raw['se'][-1]) and sl['sides'] in ('short', 'both'), time=str(d.t))
                except Exception: pass
                out[f"{sl['id']}|{s}"] = dict(le=bool(raw['le'][-1]) and sl['sides'] in ('long', 'both'),
                                              se=bool(raw['se'][-1]) and sl['sides'] in ('short', 'both'),
                                              lx=bool(raw['lx'][-1]), sx=bool(raw['sx'][-1]), close=float(d.c),
                                              vol_rank=float((al[s].atr / al[s].c).rolling(180, min_periods=60).rank(pct=True).iloc[-1]),
                                              atr=_sig_atr(raw, d), time=str(d.t),
                                              rng_atr=float((d.h - d.l) / d.atr) if d.atr > 0 else 0.0)
        return out, al

    def record_equity(self, eq):
        self.equity_hist.append([int(time.time()), round(eq, 2)])
        self.equity_hist = self.equity_hist[-8000:]
        self._save_aux('equity', self.equity_hist)       # AUD-05 r1: the AUD-01 never-raise contract

    JOURNAL_FIELDS = ['time', 'event', 'sleeve', 'symbol', 'side', 'qty', 'price', 'stop', 'pnl', 'equity', 'note']

    def log_trade(self, **row):
        """Append a row to trades.csv. AUD-01: NEVER raises - it is called inside order paths, after Binance has already
        executed the order. If the file cannot be written (opened in Excel, antivirus, full disk) the row is kept in memory
        (bounded), one incident is raised, and the backlog is written first on the next successful call."""
        bl = self.__dict__.setdefault('_journal_backlog', [])
        rows, done = bl + [row], 0
        try:
            new = not os.path.exists(self.F['trades'])
            with open(self.F['trades'], 'a', newline='') as f:
                w = csv.DictWriter(f, fieldnames=self.JOURNAL_FIELDS)
                if new: w.writeheader()
                for r in rows:
                    w.writerow({k: r.get(k, '') for k in w.fieldnames}); done += 1
        except Exception as ex:
            left = rows[done:]                                           # rows already written are not repeated
            over = max(0, len(left) - JOURNAL_BACKLOG_MAX)
            if over: self.health['journal_dropped'] = self.health.get('journal_dropped', 0) + over
            bl[:] = left[:JOURNAL_BACKLOG_MAX]
            try:
                self.err(f'trade journal (trades.csv) cannot be written ({type(ex).__name__}) - {len(bl)} row(s) kept in memory '
                         'and written when the file is free again; trading and stops are not affected', key='journal')
            except Exception:
                pass
            return
        if len(rows) > 1:
            try: self.resolve('journal', 'trade journal (trades.csv) writable again - kept rows written')
            except Exception: pass
        bl.clear()

    def _save_aux(self, name, obj):
        """AUD-01: history / missed-signal files are written from order and management paths. A failed write must never
        raise there: the in-memory list stays complete and the whole list is written again on the next save."""
        if name == 'missed': obj = [m for m in obj if m.get('kind') != 'deferred']   # ORDER-SYM-01: display rows never persist
        try:
            save_json(self.F[name], obj)
            return True
        except Exception as ex:
            try: self.err(f'{name}.json cannot be written ({type(ex).__name__}) - kept in memory, saved again next time', key=f'save|{name}')
            except Exception: pass
            return False

    @contextlib.contextmanager
    def _stage(self, key, lot, name, failed, add=False):
        """AUD-02: one management stage of one lot. An unanswered order (AmbiguousOrder) still aborts the lot's management for
        this pass (the lot is now `pending`); any other failure is reported and the NEXT stages still run, so a rejected add
        or exit can never starve the trailing stop, breakeven or the other exits. A failed add is cooled down."""
        try:
            yield
        except AmbiguousOrder:
            raise
        except Exception as ex:
            failed.append(name)
            if add:
                lot['add_retry_at'] = time.time() + (ADD_RETRY_TRANSIENT_S if is_transient(ex) else ADD_RETRY_S)
                self.err(f"{lot['symbol']} [{lot['sleeve']}] {name} failed ({str(ex)[:160]}) - exits and the stop keep being managed; "
                         f"next try in {int(lot['add_retry_at'] - time.time())} s", key=f'add|{key}')
            else:
                self.err(f'manage {key} {name}: {ex}', key=f'manage|{key}|{name}')

    @staticmethod
    def _add_cooling(lot):
        return time.time() < (lot.get('add_retry_at') or 0)

    @staticmethod
    def _exec_of(o, requested, step):
        """AUD-03: how much of an order Binance REPORTS executed (exchange truth), capped at what was requested.
        A final status (FILLED / EXPIRED / CANCELED ...) with executedQty -> that quantity (0 = nothing executed).
        A non-final status (NEW / PARTIALLY_FILLED) -> None: unknown, handled exactly like a lost answer (pending).
        No status at all (simulated / replay answers): a reported quantity > 0 is used, otherwise the request (a real
        Binance RESULT answer always carries both, so this keeps only the simulated paths unchanged)."""
        st = str((o or {}).get('status') or '').upper()
        raw = (o or {}).get('executedQty')
        try: eq = float(raw) if raw not in (None, '') else None
        except (TypeError, ValueError): eq = None
        if st in ORDER_FINAL:
            if eq is None: return requested if st == 'FILLED' else None
            q = min(F.round_step(eq, step), requested)
            if q <= 0 < eq:                       # Cowork #28 F2: below one step - not tradable, booked as nothing (said so)
                log.warning(f'order executed only {eq} (< one step {step}): booked as nothing executed - that dust stays on '
                            'Binance below the minimum, without a bot stop')
            return q
        if st: return None
        if eq: return min(F.round_step(eq, step), requested)
        return requested

    def _unknown_answer(self, lot, kind, qty, px, why, post, o):
        """AUD-03: Binance answered but the order is not final yet: identical to a lost answer - the lot is `pending` with
        the order's client id (reconcile reads that order's final record first) and AmbiguousOrder aborts this pass."""
        cid = (o or {}).get('clientOrderId')
        lot['pending'] = dict(kind=kind, qty=qty, px=px, why=why, post=post or {}, t=time.time(), cid=cid)
        self.save_state()
        self.err(f"{lot['symbol']} {why} answered {(o or {}).get('status')} (not final) - waiting for Binance to confirm")
        raise AmbiguousOrder(f"{lot['symbol']} {kind} status {(o or {}).get('status')}", f'c:{cid}' if cid else None)

    def _after_fill_failed(self, lot, post, why, ex):
        """AUD-01 second layer: something failed AFTER Binance executed a close / add. Mark the event done exactly like
        _resolve_pending does: its own `post` bookkeeping (the same dict an unconfirmed order uses) is applied, and a
        requested `finish` (a full close) or a lot left at zero is finished once - so the event can never fire twice, no
        zero-quantity ghost lot is left, and a remaining lot's stop is re-placed next pass. The recovered state is saved at
        once (best effort, a save failure is reported but never masks the original error). The exception still propagates."""
        try:
            post = dict(post or {})
            fin = post.pop('finish', None)                          # same semantics as _resolve_pending
            lot.update(post)
            lot['stop_dirty'] = True
            self.err(f"{lot['symbol']} [{lot['sleeve']}] {why} done on Binance but local bookkeeping failed "
                     f"({type(ex).__name__}: {str(ex)[:120]}) - marked done, stop re-placed next pass")
        except Exception:
            fin = None
        key = next((k for k, l in self.state['lots'].items() if l is lot), None)
        if key is not None and (fin or (lot.get('qty') or 0) <= 0):
            try:
                self._finish(key, fin or why)             # pops the lot first: terminal bookkeeping cannot repeat
            except Exception as ex2:
                log.warning(f"{lot['symbol']} [{lot['sleeve']}] finish after a post-fill failure incomplete: {type(ex2).__name__}: {ex2}")
        try:                                              # durable at once: a restart must not resurrect a closed lot or
            self.save_state()                             # replay the event (the caller's own save is skipped by the raise)
        except Exception as ex3:                          # reported, never replaces the original post-fill exception
            try: self.err(f"state not saved after post-fill recovery ({type(ex3).__name__}: {str(ex3)[:120]}) - saved again next pass",
                          key='save|state')
            except Exception: pass

    def _candidate_pending_why(self, sid, now):
        """FACTORY-CAND-02 (6508164005): the accounting reason from the durable pending index for candidate slot sid, or
        None. An entry whose row is still in history and settled is cleared here (reconcile); an evicted or still-pending row
        counts from its stored close time. A malformed entry (or index) fails closed: pending for every slot, age unknown."""
        idx = self.state.get(CANDIDATE_PENDING_KEY)
        if idx is None: return None
        if not isinstance(idx, dict): return f"accounting: pending-cost index unreadable ({type(idx).__name__}) - fail closed"
        rows = {h.get('id'): h for h in self.history if h.get('id') in idx}
        for rid in list(idx):
            ent = idx[rid]
            if rid in rows and AC.row_view(rows[rid])['status'] in ('measured', 'acknowledged'):
                self._candidate_pending_clear(rows[rid]); continue
            ok = isinstance(ent, dict) and ent.get('sleeve') in CANDIDATE_SLOTS
            if ok and ent['sleeve'] != sid: continue
            try: age = now - pd.Timestamp(ent['closed']).timestamp()
            except Exception: age = float('inf')
            if age != age: age = float('inf')                         # NaT / NaN: unknown age fails closed
            if age >= CANDIDATE_COST_PENDING_S:
                sym = ent.get('symbol') if isinstance(ent, dict) and ent.get('symbol') else rid
                return f"accounting: {sym} trade costs unmeasured {age / 3600:.1f} h after close"
        return None

    def _candidate_pending_note(self, rec):
        """FACTORY-CAND-02: a candidate close whose costs are still pending enters the durable index (by its lot key)."""
        if rec.get('sleeve') in CANDIDATE_SLOTS and AC.row_view(rec)['status'] == 'pending':
            self.state.setdefault(CANDIDATE_PENDING_KEY, {})[rec['id']] = dict(
                sleeve=rec['sleeve'], symbol=rec.get('symbol'), closed=rec.get('closed'))

    def _candidate_pending_clear(self, row):
        """FACTORY-CAND-02: the row's costs settled (measured, or operator-acknowledged) - its index entry goes, once.
        Idempotent: a second settlement or guard pass finds nothing to remove. Nothing else ever clears an entry."""
        idx = self.state.get(CANDIDATE_PENDING_KEY)
        if not isinstance(idx, dict) or row.get('id') not in idx: return False
        if AC.row_view(row)['status'] not in ('measured', 'acknowledged'): return False
        idx.pop(row['id'], None)
        self.save_state()        # durable at once (blocker 6508164005-2): a failed save leaves the entry on disk = fail closed
        return True

    def ack_evicted_pending(self, b):
        """CAND-EVICT-ACK-01 (signed 6517958103): Integration's acknowledgement of ONE pending-cost index entry whose row
        was evicted from history - the only clear of such an entry (never by time). Under self.lock; durable record
        state['candidate_cost_pending_ack']; never re-enables a slot or touches P&L. -> (ok, message, record)."""
        return CEA.ack(self, b, slots=CANDIDATE_SLOTS, sym_re=SYM_RE, index_key=CANDIDATE_PENDING_KEY)

    def save_state(self):
        return self._save_safe('state', self.state)

    def _save_wal(self):
        """AUD-05 r2 write-ahead save (before a risk-adding order is sent): raises when the state is not durable - the caller
        must not send."""
        return self._save_safe('state', self.state, strict=True)

    # ------------------------------------------------------------ T05: fill telemetry (observe only)
    # One record per fill the bot itself sends: expected vs actual price, slippage in bps (+ = worse for us), requested
    # vs filled qty, wait, maker tries, fallback state. Order paths only BUILD a record (no I/O) and hand it to the
    # process-wide FillWriter for this file with a non-blocking put; that writer is the only thing that ever touches
    # fills.jsonl. Telemetry never raises into an order path, never waits on the disk there, never changes what is traded.
    FILL_KINDS = ('entry_market', 'entry_maker', 'entry_fallback', 'pyramid_add', 'safety_order', 'exit')

    def _fill_rec(self, kind, sym, side, buy, expected, actual, q_req, q_fill, t0=None, outcome=None, **extra):
        """Build one record (pure: no I/O). q_fill None/0 from the exchange = unknown, never invented as a full fill."""
        try:
            exp = float(expected) if expected else None
            act = float(actual) if actual else None
            slip = round((act - exp) / exp * 1e4 * (1 if buy else -1), 2) + 0.0 if exp and act else None
            q_req = float(q_req or 0)
            try: qf = float(q_fill) if q_fill not in (None, '') else None
            except (TypeError, ValueError): qf = None
            if outcome is None:
                if not qf or qf <= 0: qf, outcome = None, 'unknown'
                else: outcome = 'partial' if q_req and qf + 1e-12 < q_req else 'filled'
            rec = dict(time=now_utc().isoformat(timespec='seconds'), kind=kind, symbol=sym, side=side, buy=bool(buy),
                       expected=exp, actual=act, slip_bps=slip, qty_req=q_req, qty_fill=qf, outcome=outcome,
                       wait_s=round(max(0.0, time.time() - t0), 2) if t0 else None)
            rec.update({k: v for k, v in extra.items() if v is not None})
            return fill_px_fields(rec)                                  # EXEC-CAL-00: + decision_slippage_bps
        except Exception as e:
            log.warning(f'fill telemetry record not built ({e})'); return None

    def _enrich_on(self):
        """EXEC-CAL-00: enrichment reads run only for the PAPER/testnet client, and only when it declares user_trades."""
        return not self.live and not self.dry and callable(getattr(self.trade, 'user_trades', None))

    @staticmethod
    def _order_ref(o, exec_qty=None, limit=None, cid=None):
        """EXEC-CAL-00: memory-only correlation of one executed order (its ids are NEVER written to any file), its
        executed quantity, its own reported average (opx) and, for a resting maker order, its limit (lpx)."""
        o = o if isinstance(o, dict) else {}
        ex = _fnum(o.get('executedQty') if exec_qty is None else exec_qty)
        if not ex or ex <= 0: return None
        return dict(oid=o.get('orderId'), cid=o.get('clientOrderId') or cid, exec=ex, opx=Engine._fill_px(o), lpx=_fnum(limit))

    def _fill_emit(self, rec, refs=None):
        """Hand a finished record to the writer without ever waiting (a full queue or a closing writer drops it, counted).
        EXEC-CAL-00: with refs (the executed orders behind it) on the PAPER/testnet client, a filled record goes to the
        enrichment worker instead (non-blocking; it writes the record once, enriched or explicitly missing). A record
        that cannot be handed off is written now with its missingness explicit. The caller's dict is never changed."""
        if not rec: return
        try:
            if refs is not None and rec.get('outcome') in ('filled', 'partial'):
                refs = [r for r in refs if r]
                if rec.get('actual') is not None and not (refs and _px_known(refs)):
                    rec = fill_px_unknown(dict(rec))                    # no exchange price: never the limit as `actual`
                lim = _ref_limit(refs)
                if self._enrich_on():
                    if refs and all(r.get('oid') is not None or r.get('cid') for r in refs):
                        got = self._enr.submit(rec, refs, self.trade, self._fillw, sink=self._cost_sink)
                        if got == 'queued': return
                        if got == 'duplicate':                    # not written again; its lot still learns it has no cost
                            self._cost_sink(dict(rec, commission_missing='duplicate')); return
                    rec = enrich_finish(copy.deepcopy(rec), refs); rec['enrich_attempts'] = 0
                    if rec.get('commission_missing') and refs: rec['commission_missing'] = 'not_read'   # FEE-ASSET-01
                elif lim:
                    rec = fill_px_fields(dict(rec), lim)                # maker limit improvement, no reads
        except Exception as e:
            log.debug(f'fill enrichment hand-off failed ({type(e).__name__})')
        if rec.get('cost_ref') and rec.get('outcome') in ('filled', 'partial') and not ('commission_raw' in rec or 'commission_missing' in rec):
            rec = dict(rec, commission_missing='not_enriched')        # FEE-ASSET-01: written without reads
        try: self._fillw.emit(rec)
        except Exception: pass
        self._cost_sink(rec)

    def _fill(self, kind, sym, side, buy, expected, actual, q_req, q_fill, t0=None, order=None, cost_lot=None, **extra):
        rec = self._fill_rec(kind, sym, side, buy, expected, actual, q_req, q_fill, t0, **extra)
        self._cost_link(rec, cost_lot)
        self._fill_emit(rec, None if order is None else [self._order_ref(order, (rec or {}).get('qty_fill'))])
        return rec

    # ------------------------------------------------------------ FEE-ASSET-01: actual commission / funding (observe only)
    # Every executed fill record gets a cost_ref (not an exchange id) that its lot lists in cost_refs. The finished record
    # (enriched by the worker, or written at once) is appended to a queue; apply_costs() folds it into the lot - or into the
    # trade's history row when it arrives after the close - on the engine's own thread. Estimates (`fees`) never change.
    SLIP_ALERT_BPS = 25.0                 # TP-SLIP-01: a measured fill this many bps adverse to its booked price alerts
    COST_WAIT_S = 600                     # an unlinked cost record waits this long for its lot, then counts as orphan

    def _cost_link(self, rec, lot=None):
        if not rec or rec.get('outcome') not in ('filled', 'partial'): return None
        self._cost_n = getattr(self, '_cost_n', 0) + 1
        rec['cost_ref'] = f"c{int(time.time() * 1000)}-{os.getpid() % 10000}-{self._cost_n}"
        if lot is not None: lot.setdefault('cost_refs', []).append(rec['cost_ref'])
        return rec['cost_ref']

    def _cost_sink(self, rec):
        """Thread-safe hand-off of a finished fill record (deque append, no lot, no state, no I/O)."""
        try:
            if rec and rec.get('cost_ref'):
                vars(self).setdefault('_cost_q', collections.deque(maxlen=5000)).append(
                    {k: copy.deepcopy(rec.get(k)) for k in ('cost_ref', 'symbol', 'commission_raw', 'commission_missing', 'actual') if k in rec})
        except Exception: pass

    def _cost_target(self, ref):
        for key, l in self.state.get('lots', {}).items():
            if ref in (l.get('cost_refs') or ()): return 'lot', l
        for h in reversed(self.history):
            if ref in (h.get('cost_refs') or ()): return 'row', h
        for h in reversed(getattr(self, 'cohort_rows', None) or ()):
            if ref in (h.get('cost_refs') or ()): return 'row', h
        return None, None

    def _cost_final(self, kind, t):
        quote = _quote_asset(t.get('symbol'))
        booked = len(t.get('fills') or []) if kind == 'lot' else t.get('fills_booked')
        AC.finalize(t, quote, booked, now_ms=time.time() * 1000, wait_ms=self.COST_WAIT_S * 1000)
        AC.finalize_px(t, 1 if t.get('side') == 'LONG' else -1, TA.ENTRY_KINDS, now_ms=time.time() * 1000,
                       wait_ms=self.COST_WAIT_S * 1000)             # FILL-PNL-01: measured-price P&L correction
        if kind == 'row':                                           # FACTORY-CAND-02: settled -> leaves the pending index
            try: self._candidate_pending_clear(t)
            except Exception as e: log.warning(f'candidate pending index not cleared ({e}) - stays pending (fail closed)')

    def _px_unmeasured(self, lot, measured=False):
        """FILL-PNL-01: a fill of this lot was booked without a cost record - at a price that is not exchange truth
        (unmeasured: INCOMPLETE for good), or at the exchange's own reported price (measured: only counted for coverage)."""
        if lot is None: return
        try: (AC.px_unlinked_ok if measured else AC.px_unmeasured)(lot); self._cost_final('lot', lot)
        except Exception as e: log.warning(f'unmeasured fill price not recorded ({e})')

    PX_RECOVER_AGE_S = 120                # a fill record this old cannot still be in enrichment (ENRICH_CAP_S)

    def _px_recover(self, now):
        """FILL-PNL-01 restart path: a linked fill whose record never reached apply_costs (a restart dropped the in-memory
        queue) takes its exchange price from its own fills.jsonl record, found by cost_ref - read once per ref per process,
        local file only, never an exchange read. Returns (rows changed, lots changed)."""
        tried = vars(self).setdefault('_px_tried', set())
        want = {}
        for kind, ts in (('lot', self.state.get('lots', {}).values()), ('row', self.history[-3000:])):
            for t in ts:
                p = t.get('fill_px_partial') or ()
                if 'fill_px_pending' not in p and 'fill_px_lost' not in p: continue
                done = set(t.get('px_actual') or ()) | set(t.get('px_missing') or ())
                for _i, r in t.get('fill_refs') or ():
                    if r in done or r in tried or (AC.ref_ms(r) or now * 1000) > (now - self.PX_RECOVER_AGE_S) * 1000: continue
                    want[r] = (kind, t)
        if not want: return False, False
        tried.update(want)
        rows = lots = False
        for r, rec in self._cost_recover_scan(set(want)).items():
            kind, t = want[r]
            if AC.apply_px(t, rec):
                self._px_log(t, rec); self._cost_final(kind, t)
                if kind == 'row': self._row_changed(t); rows = True
                else: self._risk_fill_mark(t, rec); lots = True
        return rows, lots

    def _px_log(self, t, rec):
        """FILL-PNL-01: say when a fill's exchange price differs from the price it was booked at; TP-SLIP-01 (#189): fold
        its measured slippage into the per-symbol telemetry and alert at SLIP_ALERT_BPS adverse (never raises; the
        booked and measured numbers are only read - nothing about the order or the lot changes)."""
        try:
            i = next(i for i, r in t.get('fill_refs') or () if r == rec.get('cost_ref'))
            f, px = t['fills'][i], (t.get('px_actual') or {}).get(rec['cost_ref'])
            if px is None:
                log.warning(f"{t.get('symbol')} {f[1]} fill has no exchange price - its P&L stays INCOMPLETE (fill_px_missing)")
                return
            if px != f[3]:
                log.info(f"FILL-PNL {t.get('symbol')} {t.get('side')} {f[1]} {f[2]} booked @ {f[3]}, measured @ {px}")
            bps = AC.slip_bps(t.get('side'), f[1], f[3], px, AC.OPENING_FILLS)
            leg = 'entry' if f[1] in AC.OPENING_FILLS else 'exit'
            stats = self.state.setdefault('slip_stats', {})
            if AC.slip_note(stats, t.get('symbol'), leg, bps, self.SLIP_ALERT_BPS, t=now_utc().isoformat(timespec='seconds'),
                            kind=f[1]):
                msg = (f"SLIPPAGE {t.get('symbol')} {t.get('side')} {f[1]}: booked {f[3]}, measured {px} "
                       f"({bps:.1f} bps adverse, measured is the authority)")
                log.warning(msg); self.notify(f"⚠️ {msg}")
        except Exception: pass

    def slippage_status(self):
        """TP-SLIP-01: per-symbol measured slippage (entry / exit legs) and the recent alerts, for the dashboard."""
        st = self.state.get('slip_stats') or {}
        out = {}
        for sym, legs in (st.get('symbols') or {}).items():
            out[sym] = {leg: dict(n=x['n'], mean_bps=round(x['sum_bps'] / x['n'], 2) if x['n'] else None,
                                  worst_bps=x['worst_bps'], alerts=x['alerts']) for leg, x in legs.items()}
        return dict(alert_bps=self.SLIP_ALERT_BPS, basis='measured exchange fill vs booked price, + = adverse',
                    symbols=out, recent=list(st.get('_recent') or ()))

    def _cost_sweep(self):
        """Re-finalize lots / rows whose cost record never came (restart / crash cut the enrichment, or the queue
        dropped it): 'fill_records_pending' becomes 'fill_records_lost' once COST_WAIT_S has passed. Returns rows changed."""
        rows = lots = False
        for kind, ts in (('lot', self.state.get('lots', {}).values()), ('row', self.history[-3000:])):
            for t in ts:
                if ('fill_records_pending' not in (t.get('fees_actual_partial') or ())
                        and 'fill_px_pending' not in (t.get('fill_px_partial') or ())): continue
                before = (t.get('fees_actual_partial'), t.get('fill_px_partial')); self._cost_final(kind, t)
                if (t.get('fees_actual_partial'), t.get('fill_px_partial')) != before:
                    rows, lots = rows or kind == 'row', lots or kind == 'lot'
                    if kind == 'row': self._row_changed(t)
        r2, l2 = self._px_recover(time.time())                    # FILL-PNL-01: records a restart dropped
        return rows or r2, lots or l2

    def apply_costs(self, reconsider=True):
        """Fold queued cost records into their lots / history rows (engine thread, under the lock). Never raises."""
        try:
            with self.lock:
                q = vars(self).setdefault('_cost_q', collections.deque(maxlen=5000))
                wait = vars(self).setdefault('_cost_wait', [])
                todo, now, rows, lots = wait + [(time.time(), q.popleft()) for _ in range(len(q))], time.time(), False, False
                wait.clear(); revised = {}
                for t0, rec in todo:
                    kind, t = self._cost_target(rec['cost_ref'])
                    if t is None:
                        if now - t0 < self.COST_WAIT_S: wait.append((t0, rec))
                        else: self.state['cost_orphans'] = int(self.state.get('cost_orphans') or 0) + 1
                        continue
                    AC.apply_fill(t, rec)
                    if AC.apply_px(t, rec): self._px_log(t, rec)             # FILL-PNL-01: the measured price
                    self._cost_final(kind, t)
                    if kind == 'lot': self._risk_fill_mark(t, rec)          # RISK-FILL-01: post-fill risk budget
                    rows, lots = rows or kind == 'row', lots or kind == 'lot'
                    if kind == 'row': revised[id(t)] = t
                if now - getattr(self, '_cost_swept', 0) > 60:
                    self._cost_swept = now; r2, l2 = self._cost_sweep(); rows, lots = rows or r2, lots or l2
                for t in revised.values(): self._row_changed(t)     # evidence revision first, then the history file
                if rows: self._save_aux('history', self.history)
                if lots: self.save_state()
                n = len(todo) - len(wait)
        except Exception as ex:
            log.warning(f'actual cost records not applied ({type(ex).__name__}: {ex})')
            n = 0
        if reconsider: self._reconsider()             # ORDER-SYM-01: a measured book lets its deferred candidates retry
        return n

    # ------------------------------------------------------------ FEE-RECOVER-01: commissions whose reads timed out (#172)
    # A fill whose enrichment ended commission_missing (timeout / outage) left its lot / row fees_actual_partial for good,
    # and TRUE-BOOK admission refused its whole book. PAPER/testnet only: the missing fill's own evidence (symbol, side,
    # quantity, time, from its fills.jsonl record found by cost_ref) is matched against ONE bounded userTrades time-window
    # read per tick, outside the lock (as funding_tick). Only a unique, complete, quote-asset match is applied - as a
    # revision (cost_rev + cohort evidence), idempotent per cost_ref (cost_refs_recovered). Anything else fails closed and the
    # row stays INCOMPLETE. Progress lives in state['cost_recover'] (a restart neither repeats nor double-counts).
    # FILL-PX-RECOVER-01 (#189): the same unique match also proves the fill's exchange price (qty-weighted over that one
    # order's executions). A fee recovery applies it to a px_missing fill in the same revision; a fill whose price alone is
    # missing (its fee was read, or recovered before this) gets its own 'px|<cost_ref>' job, same read, same rules.
    COST_RECOVER_POLL_S, COST_RECOVER_PRE_S, COST_RECOVER_POST_S, COST_RECOVER_PAD_S = 120, 120, 10, 600
    COST_RECOVER_TRIES, COST_RECOVER_LIMIT, COST_RECOVER_KEEP = 8, 1000, 500
    COST_RECOVER_RETRY = ('read_failed', 'no_match', 'no_evidence')      # may clear later; every other status is final
    PX_AFTER_FEE_FAIL = ('amount_unreadable', 'non_quote_asset')   # the fee was unprovable, the order and price were not

    def _cost_recover_scan(self, want):
        """{cost_ref: fill record} for the wanted refs, from fills.jsonl.1 then fills.jsonl (raw lines; never raises)."""
        out = {}
        for p in (self.F['fills'] + '.1', self.F['fills']):
            try:
                with open(p, encoding='utf-8') as f:
                    for ln in f:
                        if '"cost_ref"' not in ln: continue
                        try: r = json.loads(ln)
                        except ValueError: continue
                        if isinstance(r, dict) and r.get('cost_ref') in want: out[r['cost_ref']] = r
            except OSError: continue
        return out

    @classmethod
    def _cost_recover_window(cls, rec):
        """[lo_ms, hi_ms] in which the fill's executions must lie: from its record time (seconds, written after the fill)
        back over its own wait plus COST_RECOVER_PRE_S, forward to the end of that second plus COST_RECOVER_POST_S."""
        t_ms = int(datetime.fromisoformat(rec['time']).timestamp() * 1000)
        wait = max(0.0, float(rec.get('wait_s') or 0))
        return int(t_ms - (wait + cls.COST_RECOVER_PRE_S) * 1000), int(t_ms + (cls.COST_RECOVER_POST_S + 1) * 1000)

    def _cost_order_consumer(self, key, ref):
        """The OTHER ref that already consumed exchange order `key` (state progress, or any lot / row's cost_order_keys,
        which travel with the fee revision), else None."""
        if not key: return None
        for r, c in (self.state.get('cost_recover') or {}).items():
            if r.split('|')[-1] != ref and c.get('order_key') == key and c.get('status') in ('recovered', 'apply_pending'): return r
        ids = {h.get('id') for h in self.history}
        for t in (list(self.state.get('lots', {}).values()) + list(self.history)
                  + [r for r in (getattr(self, 'cohort_rows', None) or ()) if r.get('id') not in ids]):
            o = AC.order_owner(t, key)
            if o is not None and o != ref: return o
        return None

    def _cost_order_of(self, ref):
        """FILL-PX-RECOVER-01: the exchange order already recorded for this fill (its fee recovery), else None."""
        _kind, t = self._cost_target(ref)
        return next((c for r, c in (t or {}).get('cost_order_keys') or () if r == ref), None)

    def _cost_recover_commit(self, ref, cur, raw, now, px=None):
        """Under the lock: apply a PROVEN commission (raw) to its lot / row and make it durable. Durable -> 'recovered';
        a failed history / cohort write -> 'apply_pending' with raw kept in state, retried every tick and after a restart
        (memory still holding it: save only; a restart that lost it: the stored raw is applied to the disk row) - never a
        new read, never applied twice (cost_refs_recovered). Returns the resulting status.
        FILL-PX-RECOVER-01: px (the same order's proven price) is applied once (px_refs_recovered) when that fill is
        px_missing; a 'px' job (cur['mode']) applies only the price and needs no commission."""
        px_only = cur.get('mode') == 'px'
        kind, t = self._cost_target(ref)
        if t is None:                                        # a few ticks for a restart to load it, then final
            cur['commit_tries'] = int(cur.get('commit_tries') or 0) + 1
            if cur['commit_tries'] >= self.COST_RECOVER_TRIES:
                cur.update(status='failed', why='target_gone'); cur.pop('raw', None); return 'failed'
            cur.update(status='apply_pending', raw=raw, why='target_not_loaded', **({'px': px} if px is not None else {})); return 'apply_pending'
        fresh = ref not in (t.get('px_refs_recovered' if px_only else 'cost_refs_recovered') or ())
        if fresh and self._cost_order_consumer(cur.get('order_key'), ref) is not None:   # consumed meanwhile (restart)
            cur.update(status='failed', why='order_already_consumed'); cur.pop('raw', None); return 'failed'
        if px_only:
            if fresh and not AC.recover_px(t, ref, px, cur.get('order_key')):
                cur.update(status='failed', why='not_applicable'); cur.pop('raw', None); return 'failed'
            px_new = fresh
        else:
            if fresh and not AC.recover_fill(t, ref, raw, cur.get('order_key')):
                cur.update(status='failed', why='not_applicable'); cur.pop('raw', None); return 'failed'
            px_new = px is not None and AC.recover_px(t, ref, px, cur.get('order_key'))
        if fresh or px_new: self._cost_final(kind, t)
        if kind == 'lot' and (fresh or px_new):              # RISK-FILL-RECOVER-01: an unmeasured entry is decided on the
            frec = self._cost_recover_scan({ref}).get(ref) or {}     # proven price (once; a measured record never changes)
            self._risk_fill_mark(t, dict(cost_ref=ref, expected=frec.get('expected'),
                                         commission_raw=frec.get('commission_raw') if px_only else raw,
                                         commission_missing=frec.get('commission_missing') if px_only else None))
        ok = True
        if kind == 'row':
            ok = self._row_changed(t)
            ok = self._save_aux('history', self.history) and ok
        if not ok:
            cur.update(status='apply_pending', raw=raw, why='persist_failed', **({'px': px} if px is not None else {}),
                       **({'px_unlogged': True} if px_new else {}))   # its telemetry goes with the durable commit
            log.warning('recovered commission / fill price not durable yet; retried next tick')
            return 'apply_pending'
        mpx = (t.get('px_actual') or {}).get(ref) if ref in (t.get('px_refs_recovered') or ()) else None
        cur.update(status='recovered', **({} if px_only else dict(amount={x['asset']: x['amount'] for x in raw},
                                                                     fees_actual=t.get('fees_actual'))),
                   **({} if fresh else {'why': 'already_applied'}))
        cur.pop('raw', None); cur.pop('px', None)
        if mpx is not None: cur['px'] = mpx
        try:
            with open(os.path.join(self.dir, 'cost_recover.jsonl'), 'a', encoding='utf-8') as f:
                f.write(json.dumps(dict(kind='px_recover' if px_only else 'cost_recover', cost_ref=ref, target=kind,
                                        id=t.get('id') if kind == 'row' else t.get('symbol'), symbol=cur.get('symbol'),
                                        raw=raw, order_key=cur.get('order_key'), fees_actual=t.get('fees_actual'),
                                        px_actual=mpx, pnl_fill_adj=t.get('pnl_fill_adj'), cost_rev=t.get('cost_rev'),
                                        time_ms=int(now * 1000)), separators=(',', ':')) + '\n')
        except OSError as ex: log.warning(f'cost_recover.jsonl not written ({ex})')
        if cur.pop('px_unlogged', False) or px_new:
            self._px_log(t, {'cost_ref': ref})               # TP-SLIP-01 telemetry for the late-measured fill, once
        return 'recovered'

    def _cost_recover_discover(self):
        """Under the lock: add every applied-as-missing fill of a lot / row (fill_commission_missing) to state['cost_recover']
        with its window, from its own fill record. True when the state changed."""
        st = self.state.setdefault('cost_recover', {})
        want, ids = set(), {h.get('id') for h in self.history[-3000:]}
        rows = self.history[-3000:] + [r for r in (getattr(self, 'cohort_rows', None) or ()) if r.get('id') not in ids]
        for t in list(self.state.get('lots', {}).values()) + rows:
            if 'fill_commission_missing' not in (t.get('fees_actual_partial') or ()): continue
            done, rec = set(t.get('cost_refs_done') or ()), set(t.get('cost_refs_recovered') or ())
            for r in t.get('cost_refs') or ():
                e = st.get(r)
                if r in done and r not in rec and (e is None or (e.get('status') == 'no_evidence' and
                                                                  int(e.get('tries') or 0) < self.COST_RECOVER_TRIES)):
                    want.add(r)
        want_px = set()                                      # FILL-PX-RECOVER-01: a missing price the fee job will not carry
        for t in list(self.state.get('lots', {}).values()) + rows:
            pm = set(t.get('px_missing') or ()) - set(t.get('px_refs_recovered') or ())
            for _i, r in t.get('fill_refs') or ():
                if r not in pm or r in want: continue
                f, e = st.get(r), st.get('px|' + r)
                if f is not None and f.get('status') in ('pending', 'no_evidence', 'apply_pending'): continue
                if f is not None and f.get('status') == 'failed' and f.get('why') not in self.PX_AFTER_FEE_FAIL: continue
                if e is None or (e.get('status') == 'no_evidence' and int(e.get('tries') or 0) < self.COST_RECOVER_TRIES):
                    want_px.add(r)
        if not want and not want_px: return False
        recs = self._cost_recover_scan(want | want_px)
        for r in want_px:
            rec, k = recs.get(r), 'px|' + r
            if rec is None:
                e = st.setdefault(k, dict(status='no_evidence', tries=0, mode='px'))
                e['tries'] = int(e.get('tries') or 0) + 1
                if e['tries'] >= self.COST_RECOVER_TRIES: e.update(status='failed', why='no_evidence')
                continue
            if _fnum(rec.get('actual')):                     # the record has its price: _px_recover applies it
                st[k] = dict(status='not_missing', mode='px'); continue
            try:
                lo_ms, hi_ms = self._cost_recover_window(rec)
                qty = float(rec['qty_fill'])
            except (KeyError, TypeError, ValueError):
                st[k] = dict(status='failed', why='bad_evidence', mode='px'); continue
            st[k] = dict(status='pending', mode='px', symbol=rec.get('symbol'), buy=rec.get('buy'), qty=qty, tries=0,
                         next_s=0, lo_ms=lo_ms, hi_ms=hi_ms)
        for r in want:
            rec = recs.get(r)
            if rec is None:                                  # not on disk (yet): a few scans, then final
                e = st.setdefault(r, dict(status='no_evidence', tries=0))
                e['tries'] = int(e.get('tries') or 0) + 1
                if e['tries'] >= self.COST_RECOVER_TRIES: e.update(status='failed', why='no_evidence')
                continue
            if not rec.get('commission_missing'):
                st[r] = dict(status='not_missing'); continue
            if rec.get('commission_raw'):                    # part of it was folded already: a total would double-count
                st[r] = dict(status='failed', why='partial_raw_recorded'); continue
            try:
                lo_ms, hi_ms = self._cost_recover_window(rec)
                qty = float(rec['qty_fill'])
            except (KeyError, TypeError, ValueError):
                st[r] = dict(status='failed', why='bad_evidence'); continue
            st[r] = dict(status='pending', symbol=rec.get('symbol'), buy=rec.get('buy'), qty=qty, tries=0, next_s=0,
                         lo_ms=lo_ms, hi_ms=hi_ms, missing=rec.get('commission_missing'))
        while len(st) > self.COST_RECOVER_KEEP:              # oldest settled entries go first; pending ones stay
            old = next((k for k, v in st.items() if v.get('status') not in ('pending', 'no_evidence')), None)
            if old is None: break
            del st[old]
        return True

    def cost_recover_tick(self, force=False):
        """FEE-RECOVER-01: one missing commission per tick (PAPER/testnet only). Never raises into the loop's caller beyond
        what funding_tick does; never sizes, orders or touches a position."""
        if getattr(self, 'live', True) is not False: return 'live'
        if getattr(self.trade, 'base', TESTNET) != TESTNET: return 'not_testnet'
        rd = getattr(self.trade, 'user_trades_window', None)
        if not rd: return 'no_reader'
        now = time.time()
        if not force and now - float(self.state.get('cost_recover_polled') or 0) < self.COST_RECOVER_POLL_S: return 'not_due'
        with self.lock:
            self.state['cost_recover_polled'] = now
            changed = False
            for r, c in list((self.state.get('cost_recover') or {}).items()):   # proven but not durable yet: first
                if c.get('status') == 'apply_pending' and (isinstance(c.get('raw'), list) or
                                                           c.get('mode') == 'px' and _fnum(c.get('px'))):
                    self._cost_recover_commit(r.split('|')[-1], c, c.get('raw'), now, px=c.get('px')); changed = True
            changed = self._cost_recover_discover() or changed
            job = next(((r, dict(e)) for r, e in (self.state.get('cost_recover') or {}).items()
                        if e.get('status') == 'pending' and float(e.get('next_s') or 0) <= now), None)
            if job is None:
                if changed: self.save_state()
                return 'idle'
        sk, e = job
        ref, px_only = sk.split('|')[-1], e.get('mode') == 'px'
        pad = self.COST_RECOVER_PAD_S * 1000
        try:
            got = rd(e['symbol'], e['lo_ms'] - pad, e['hi_ms'] + pad, self.COST_RECOVER_LIMIT)
            status, raw, key, px = AC.match_order(got, e['symbol'], e['buy'], e['qty'], _quote_asset(e['symbol']),
                                                  e['lo_ms'], e['hi_ms'], limit=self.COST_RECOVER_LIMIT)
        except Exception as ex:                              # outage / cooldown / 429: retried with backoff, never guessed
            status, raw, key, px = 'read_failed', None, None, None
            log.debug(f'commission recovery read failed ({type(ex).__name__})')
        if px_only and key is not None and status in ('ok', 'amount_unreadable', 'non_quote_asset'):
            status = 'ok' if px is not None else 'px_unreadable'   # a price job needs the unique order and its price only
        with self.lock:
            cur = (self.state.get('cost_recover') or {}).get(sk)
            if cur is None or cur.get('status') != 'pending': return 'stale'
            cur['tries'] = int(cur.get('tries') or 0) + 1
            if status == 'ok' and px_only and self._cost_order_of(ref) not in (None, key):
                cur.update(status='failed', why='order_mismatch')   # never a second order for one fill
                status = 'order_mismatch'
            elif status == 'ok':
                other = self._cost_order_consumer(key, ref)
                if other is not None:                        # Cowork F1: one exchange order is never two fills' fee
                    cur.update(status='failed', why='order_already_consumed')
                    status = 'order_already_consumed'
                else:
                    cur['order_key'] = key
                    self._cost_recover_commit(ref, cur, raw, now, px=px)
            elif status in self.COST_RECOVER_RETRY and cur['tries'] < self.COST_RECOVER_TRIES:
                cur.update(why=status, next_s=now + min(3600, 300 * 2 ** (cur['tries'] - 1)))
            else:
                cur.update(status='failed', why=status)
            self.save_state()
        return status

    # ------------------------------------------------------------ TRUE-BOOK-01: five isolated $2,000 PAPER books
    # Opt-in (TRUE_BOOKS + PAPER_BOOKS) and PAPER/testnet only. Each book is valued from its own lots / rows of the current
    # cohort (true_books.compute); sizing, the 4-lot cap, leverage and stop-risk use that book's NAV. HALT is sticky for the
    # cohort (state['true_books']['halted']); other books keep trading. Strategy logic and risk % are unchanged.
    TB_HALT_CONFIRM_S = 30           # an unrealized-only NAV <= 0 must persist this long before the halt is made sticky
    TB_INCOMPLETE_NOTIFY_S = 6 * 3600   # a book that stays INCOMPLETE (refusing new risk) is reported again every 6 h

    def _tb_on(self):
        return bool(getattr(self, 'live', True) is False and self.S.get('TRUE_BOOKS') is True and self.S.get('PAPER_BOOKS') is True)

    def _tb_state(self):
        cid = (self.state.get('cohort') or {}).get('id')
        st = self.state.get('true_books')
        if not isinstance(st, dict):
            st = self.state['true_books'] = dict(cohort_id=cid, halted={}, peak={}, halt_pend={}, inc_note={})
        elif cid and st.get('cohort_id') != cid:                       # a NEW cohort: every book starts fresh
            st.clear(); st.update(cohort_id=cid, halted={}, peak={}, halt_pend={}, inc_note={})
        for k in ('halted', 'peak', 'halt_pend', 'inc_note'):
            if not isinstance(st.get(k), dict): st[k] = {}
        return st

    def _tb_working(self):
        """Entries placed but not yet a lot (resting maker, unconfirmed): (book, notional, worst loss to stop) reserved.
        A manual or unmapped working entry (any of resting / unconfirmed / armed) is (None, ...): owned by no book, so
        every book is INCOMPLETE until it is gone (Codex 6240139762 #7) - never skipped."""
        out = []
        work = list((self.state.get('resting_entries') or {}).items()) + list((self.state.get('unconfirmed_entries') or {}).items())
        for k, x in work:
            if candidate_owned(x, k): continue                          # FACTORY-CAND-01: owned by its candidate slot
            p = x.get('plan') or {}
            b = None if x.get('manual') or p.get('manual') else self._book_of_working(x)
            if b not in PB.IDS: out.append((None, None, None)); continue
            try: qty, px, sd = float(p.get('qty') or x.get('qty')), float(p['px']), float(p['stop_dist'])
            except (TypeError, ValueError, KeyError): out.append((b, None, None)); continue
            out.append((b, qty * px, qty * sd))
        for p in (self.state.get('pending_entries') or {}).values():     # armed trailing entries: ownership only here
            if candidate_owned(p): continue
            if p.get('manual') or self._book_of_working(p) not in PB.IDS: out.append((None, None, None))
        return out

    def _tb_funding(self):
        """Funding coverage (Codex 6240139762 #3): ok only with a reader, the last read successful and recent."""
        if not getattr(self.trade, 'income', None): return dict(ok=False, why='no_reader', through_ms=None)
        t, err = self.state.get('funding_read_ms'), self.state.get('funding_err')
        if err: return dict(ok=False, why=err, through_ms=t)
        if not t: return dict(ok=False, why='never_read', through_ms=None)
        if time.time() * 1000 - float(t) > (self.FUNDING_POLL_S + self.FUNDING_RETRY_S + 600) * 1000:
            return dict(ok=False, why='stale', through_ms=t)
        return dict(ok=True, why=None, through_ms=t)

    def _row_by_id(self, rid):
        """A closed row by id: the trading history first (live copy), then the cohort evidence store (past the trim)."""
        for h in reversed(self.history):
            if h.get('id') == rid: return h
        for h in reversed(getattr(self, 'cohort_rows', None) or ()):
            if h.get('id') == rid: return h
        return None

    def _cohort_rev_retry(self):
        """Write again every revision the disk refused. True when every one that still exists is durable (a row lost for
        good stays pending - its book INCOMPLETE - but never stalls the funding cursor)."""
        ok = True
        for rid in list(self.state.get('cohort_rev_pending') or ()):
            row = self._row_by_id(rid)
            if row is not None: ok = self._cohort_rev(row) and ok
        return ok

    def _row_changed(self, row):
        """A closed row was restated (late fee / funding): bump its cost_rev and append the revision to the evidence store."""
        ev = next((r for r in reversed(getattr(self, 'cohort_rows', None) or ()) if r.get('id') == row.get('id')), None)
        row['cost_rev'] = max(int(row.get('cost_rev') or 0), int((ev or {}).get('cost_rev') or 0)) + 1   # past every copy
        self._measured_followup(row)                                # FILL-PNL-02: a close waiting for its measured result
        self._audit_revise(row)                                     # #178: an earlier close audit line on another net
        return self._cohort_rev(row)

    def true_books(self, marks=None, persist=True):
        """{book: doc} for the current cohort (pure compute over state). Durable before it returns (Codex 6240139762 #4/#6):
        every new mark-to-market peak, an unrealized-only halt's confirmation start and a sticky HALT are saved to state
        first - a restart can neither lower DD nor restart the 30 s confirmation. persist=False (status) saves peaks only:
        it never starts a confirmation or halts. A save that fails makes every book INCOMPLETE (no new risk)."""
        with self.lock:
            st = self._tb_state()
            on = self._tb_on() and bool(st['cohort_id'])
            if on: self._cohort_rev_retry()
            if marks is None:                                        # never value a book on a stalled mark feed
                marks = (self.marks or {}) if time.time() - (getattr(self, 'marks_t', 0) or 0) <= MARK_FRESH_S else {}
            books = TB.compute(st['cohort_id'], self._tb_rows(st['cohort_id']),
                               [l for l in self.state.get('lots', {}).values() if not candidate_owned(l)],
                               marks, self._tb_working(), st['halted'], peaks=st['peak'], funding=self._tb_funding(),
                               unsaved=self.state.get('cohort_rev_pending') or (),
                               unowned_funding=[u for u in self.state.get('funding_unowned') or () if u.get('cohort_id') == st['cohort_id']])
            dirty, now, pend, new = False, time.time(), st['halt_pend'], {}
            if on:
                for k, b in books.items():
                    if any(x['reason'] in ('peak_unreadable', 'mark_missing') for x in b['incomplete']): continue   # evidence
                    # stays; a lot without a valid mark leaves its loss out of NAV - never a peak to keep
                    old = TB.D(st['peak'].get(k))
                    if old is None or b['peak'] > old: st['peak'][k] = str(b['peak']); dirty = True   # exact, never rounded down
            for k, b in books.items():
                if b['state'] != 'HALTED' or k in st['halted']:
                    if persist and on and pend.pop(k, None) is not None: dirty = True
                    continue
                if b['nav_worse'] - b['unreal'] <= 0: new[k] = b['halt']; continue        # realized alone: at once
                if not (persist and on): continue
                if TB.D(pend.get(k)) is None: pend[k] = now; dirty = True    # mark-to-market only: confirm on a later tick
                t0 = float(TB.D(pend[k]))
                if now - t0 >= self.TB_HALT_CONFIRM_S: new[k] = dict(b['halt'] or {}, confirmed_s=round(now - t0))
            notes = []
            if persist and on:                                       # the owner hears when a book goes quiet (Codex S1 #2)
                for k, b in books.items():
                    if not b['incomplete'] or TB.cost_pending_only(b):  # complete, or only a commission in flight
                        if st['inc_note'].pop(k, None) is not None: dirty = True
                        continue
                    if now - float(TB.D(st['inc_note'].get(k)) or 0) >= self.TB_INCOMPLETE_NOTIFY_S:
                        st['inc_note'][k] = now; dirty = True
                        notes.append((k, sorted({x['reason'] for x in b['incomplete']})))
            if new and persist and on:
                for k, h in new.items():
                    pend.pop(k, None)
                    st['halted'][k] = dict(h or {}, at=now_utc().isoformat(timespec='seconds'), scope='book')
                dirty = True
            else: new = {}
            if dirty and not self.save_state():
                for b in books.values():
                    b['incomplete'].append(dict(reason='true_book_state_not_durable')); b['complete'] = b['rankable'] = False
            for k in new: self.notify(f'TRUE-BOOK: book {k} HALTED (NAV <= 0) - no new risk in this book; other books continue')
            for k, why in notes:
                self.notify(f'TRUE-BOOK: book {k} INCOMPLETE ({", ".join(why)}) - no new risk in this book until it is '
                            'measured; its open lots stay managed; other books continue')
            return books

    def _tb_add_block(self, lot, q, px):
        """An add / fallback remainder is not a new lot, but it is notional and stop-risk inside the book's own NAV."""
        if not self._tb_on() or lot.get('manual') or lot.get('book') not in PB.IDS: return None
        if not self._cohort_ok(): return 'true books: no open cohort - no new risk until one is open'
        b = self.true_books().get(lot['book'])
        stop = lot.get('stop')
        return TB.admit(b, q * px, q * abs(px - float(stop)) if stop is not None else None, add=True,
                        max_leverage=self.S['MAX_LEVERAGE'])

    def _tb_rows(self, cohort_id):
        """Closed rows of the cohort: the evidence store (never trimmed; late restatements appended as revisions) then the
        trading history copies (live). TB.merge_rows folds them by the revision rule, so NAV never moves when history passes
        its 3000-row window and a stale first copy never wins."""
        if not cohort_id: return []
        rows = [r for r in (getattr(self, 'cohort_rows', None) or ()) if r.get('cohort_id') == cohort_id]
        start = (self.state.get('cohort') or {}).get('started_utc') or ''
        rows = [r for r in rows if not candidate_owned(r)]           # FACTORY-CAND-01: candidate rows: own attribution
        for h in self.history:
            if candidate_owned(h): continue
            if h.get('cohort_id') == cohort_id: rows.append(h)
            elif not h.get('cohort_id') and h.get('book') not in PB.IDS and str(h.get('closed') or '') >= start:
                rows.append(h)                                        # unowned activity on the shared account
        return rows

    def _book_of_working(self, x):
        if candidate_owned(x): return None                            # FACTORY-CAND-01: a candidate entry has no book
        b = x.get('book') or (x.get('plan') or {}).get('book')
        if b: return b
        sl = next((s for s in self.S.get('SLEEVES', []) if s['id'] == x.get('sleeve')), None)
        return TB.book_of(sl.get('key')) if sl else None

    def _tb_opposite(self, sym, side, skip_pending=None):
        """TRUE-BOOK-03 (#147): True when the symbol already carries exposure on the OTHER side - an open lot (any book,
        manual included), an armed trailing entry (except the one now triggering), a resting maker, an unconfirmed entry or an
        untracked exchange position. Funding paid on a symbol held both ways cannot be assigned to either lot, so a new
        opposite entry is never opened."""
        opp = 'SHORT' if side == 'LONG' else 'LONG'
        st = self.state
        recs = list(st['lots'].values()) + [p for k, p in (st.get('pending_entries') or {}).items() if k != skip_pending] \
            + list((st.get('resting_entries') or {}).values()) + list((st.get('unconfirmed_entries') or {}).values())
        k = f'{sym}|{opp}'                               # untracked: alerted after 2 passes; over_seen from the first (Cowork)
        if k in (getattr(self, 'untracked', None) or {}) or k in (st.get('over_seen') or {}): return True
        return any(x.get('symbol') == sym and x.get('side') == opp for x in recs)

    def true_book_block(self, sl, size=None, skip_pending=None, sym=None, side=None):
        """Book-wide gate for a new lot (automatic entries only). None or a reason."""
        if not self._tb_on() or not sl or sl.get('id') in CANDIDATE_SLOTS: return None   # FACTORY-CAND-01: no book
        if not self._cohort_ok(): return 'true books: no open cohort - no new risk until one is open'
        # A fill's commission is enriched off-thread.  Fold anything that has already arrived before judging the next
        # candidate in this cycle; this is non-blocking and still fails closed while the record is genuinely pending.
        self.apply_costs(reconsider=False)              # ORDER-SYM-01: inside entry_block - never a nested open_lot
        if sym and side and self._tb_opposite(sym, side, skip_pending): return 'true_book/opposite_side_funding_ambiguity'
        book = TB.book_of(sl.get('key'))
        if book is None: return f"true books: strategy {sl.get('key')} has no book (refused, never booked to Discovery)"
        b = self.true_books().get(book)
        trailing = sum(1 for k, p in (self.state.get('pending_entries') or {}).items()   # armed trailing entries hold a slot;
                       if k != skip_pending and self._book_of_working(p) == book)        # their size is gated when they trigger
        size = size or {}
        return TB.admit(b, size.get('notional'), size.get('risk'), max_leverage=self.S['MAX_LEVERAGE'],
                        working=b['working'] + trailing)

    def _tb_excursions(self):
        """{trade id: {mfe_r, mae_r, giveback_r}} from the T05a close records in trade_audit.jsonl (+ its rotated .1). Read
        incrementally from a saved offset per file (only new lines); a rotation (the file got shorter) re-reads both. Never
        raises; hindsight only - never a trading input."""
        with vars(self).setdefault('_tb_exc_lock', threading.Lock()):     # one reader at a time (HTTP threads)
            return self._tb_excursions_read()

    def _tb_excursions_read(self):
        c = vars(self).setdefault('_tb_exc', dict(off={}, ids={}, at={}, fid=None))
        cur = self.F['audit']
        try: stt = os.stat(cur); size, fid = stt.st_size, (stt.st_ino, stt.st_ctime_ns)
        except OSError: size, fid = 0, None
        if fid != c.get('fid') or size < c['off'].get(cur, 0):           # rotated / replaced (not only shorter): re-read both
            c['off'].clear(); c['ids'].clear(); c.setdefault('at', {}).clear(); c['fid'] = fid
        for path in (cur + '.1', cur):
            try:
                with open(path, 'rb') as f:
                    f.seek(c['off'].get(path, 0))
                    for ln in f:
                        if not ln.endswith(b'\n'): break                   # a line still being written: next time
                        at = c['off'].get(path, 0)
                        c['off'][path] = at + len(ln)
                        if b'"trade_audit"' not in ln: continue
                        try: r = json.loads(ln)
                        except ValueError: continue
                        if not isinstance(r, dict) or r.get('kind') != 'trade_audit' or not r.get('id'): continue
                        m = r.get('metrics') if isinstance(r.get('metrics'), dict) else {}
                        c['ids'][r['id']] = dict(mfe_r=(m.get('mfe') or {}).get('r'), mae_r=(m.get('mae') or {}).get('r'),
                                                 giveback_r=r.get('giveback_r'))          # the LATEST line (revision) wins
                        c.setdefault('at', {})[r['id']] = (path, at, r.get('net_pnl'))
            except OSError: continue
        return c['ids']

    def true_books_compare(self):
        """Strategies-tab comparison (read-only, PAPER): families = the five books, strategies = every mapped strategy, from
        the same TRUE-BOOK valuation as the status. Incomplete rows are shown with their reasons and never ranked."""
        try:
            with self.lock:
                on, books = self._tb_on(), self.true_books(persist=False)
                st, coh = self._tb_state(), self.state.get('cohort') or {}
                cid, t0 = st['cohort_id'], TB._ms(coh.get('started_utc'))
                rows = [r for r in self._tb_rows(cid) if r.get('cohort_id') == cid] if cid else []
                keys = {s['id']: s.get('key') for s in self.S.get('SLEEVES', [])}
                rej, missed = [], list(self.missed)
                for m in missed:
                    t = TB._ms(m.get('logged'))
                    if m.get('kind') or t is None or t0 is None or t < t0: continue
                    k = keys.get(m.get('sleeve')); b = TB.book_of(k)
                    if b: rej.append((b, k, m.get('code') or TA.reason_code(m.get('reason'))[1]))
                partial = len(missed) >= 600 and t0 is not None and (TB._ms(missed[0].get('logged')) or 0) > t0
                unowned = len({x.get('key') or x.get('id') or x.get('symbol') for b in books.values() for x in b['incomplete']
                               if x['reason'] == 'unowned_account_activity'})
            out = TB.compare(books, rows, self._tb_excursions(), rej)
            return dict(on=on, cohort=dict(id=cid, started_utc=coh.get('started_utc'), unowned_activity=unowned,
                                           evidence_gaps=int(self.state.get('cohort_rows_gap') or 0)),
                        rejections_window_partial=partial, **out)
        except Exception as ex:
            return dict(on=False, error=f'{type(ex).__name__}: {ex}')

    def true_books_status(self):
        try:
            on = self._tb_on()
            books = self.true_books(persist=False)
            st = self._tb_state()
            return dict(on=on, cohort_id=st['cohort_id'], start=float(TB.START), max_lots=TB.MAX_LOTS,
                        stop_risk_max=float(TB.STOP_RISK_MAX), shared_account=True, books=TB.public(books))
        except Exception as ex:
            return dict(on=False, error=f'{type(ex).__name__}: {ex}')

    FUNDING_POLL_S, FUNDING_RETRY_S, FUNDING_SEEN_MAX, FUNDING_LOOKBACK_S = 3600, 300, 2000, 7 * 86400

    def _funding_holders(self, sym, t_ms):
        """Lots / history rows that held sym at t_ms: [(('lot'|'row', key), side, qty held then)]. The quantity is replayed
        from the booked fills (TP1 / adds after the payment do not move the split); the recorded qty only when a fill time
        is unreadable. Times are stored to the second, so a lot opened within the payment's second counts as holding."""
        def ms(iso):
            try: return datetime.fromisoformat(iso).timestamp() * 1000
            except (TypeError, ValueError): return None
        out = []
        for key, l in self.state.get('lots', {}).items():
            o = ms(l.get('opened'))
            if l.get('symbol') == sym and o is not None and o <= t_ms:
                q = AC.held_at(l.get('fills'), t_ms)
                out.append((('lot', key), l.get('side'), l.get('qty') if q is None else q))
        ids = {h.get('id') for h in self.history[-3000:]}
        for h in self.history[-3000:] + [r for r in (getattr(self, 'cohort_rows', None) or ()) if r.get('id') not in ids]:
            o, c = ms(h.get('opened')), ms(h.get('closed'))
            if h.get('symbol') == sym and o is not None and c is not None and o <= t_ms <= c:
                q = AC.held_at(h.get('fills'), t_ms)
                out.append((('row', h.get('id')), h.get('side'), h.get('qty_max') if q is None else q))
        return out

    def funding_tick(self, force=False):
        """FEE-ASSET-01 (observe only, PAPER/testnet): poll FUNDING_FEE income on the audit path, dedupe by a hash of the
        transaction id, attribute each payment to the lots / history rows holding the symbol then (pro-rata by qty; opposite
        sides = ambiguous, nothing attributed), append it to funding.jsonl and fold it into funding_actual. Never raises,
        never sizes or gates anything."""
        if getattr(self, 'live', True) is not False: return 'live'
        inc = getattr(self.trade, 'income', None)
        if not inc: return 'no_reader'
        now = time.time()
        if not force and now - float(self.state.get('funding_polled') or 0) < self.FUNDING_POLL_S: return 'not_due'
        try:
            cur = self.state.get('funding_cursor_ms') or int((now - self.FUNDING_LOOKBACK_S) * 1000)
            rows = inc('FUNDING_FEE', cur)
            if not isinstance(rows, list) or not all(isinstance(r, dict) for r in rows):   # malformed = not read (Cowork F1)
                raise ValueError('malformed income reply')
        except Exception as ex:                                 # retry in FUNDING_RETRY_S, never on every loop pass
            self.state['funding_polled'] = now - self.FUNDING_POLL_S + self.FUNDING_RETRY_S
            self.state['funding_err'] = 'read_failed'           # TRUE-BOOK: every holder INCOMPLETE until a read succeeds
            log.debug(f'funding income not read ({type(ex).__name__})'); return 'read_failed'
        with self.lock:
            self.state['funding_polled'] = now
            seen = self.state.setdefault('funding_seen', []); seen_set = set(seen)
            new, hi, keys, rows_changed = [], int(cur), [], {}
            tgt_of = lambda kind, key: self.state['lots'].get(key) if kind == 'lot' else self._row_by_id(key)
            for r in sorted(rows, key=lambda r: int(_fnum(r.get('time')) or 0)):
                t = int(_fnum(r.get('time')) or 0); hi = max(hi, t)
                k = AC.tran_key(r.get('tranId') if r.get('tranId') is not None else (r.get('symbol'), t, r.get('income')))
                if k in seen_set: continue
                keys.append(k); seen_set.add(k)
                amt, asset, sym = _fnum(r.get('income')), r.get('asset'), r.get('symbol')
                hs = self._funding_holders(sym, t)
                st, shares = AC.attribute_funding(amt, [(key, s, q) for key, s, q in hs])
                if st in ('ambiguous', 'unreadable'):           # never estimated, never netted: every holder is incomplete
                    why = 'ambiguous_opposite_side_funding' if st == 'ambiguous' else 'unreadable_funding'
                    for (kind, key), _s, _q in hs:
                        tgt = tgt_of(kind, key)
                        if tgt is not None and _funding_once(tgt, k):
                            AC.mark_funding_gap(tgt, why)
                            if kind == 'row': rows_changed[id(tgt)] = tgt
                for (kind, key), a in shares.items():
                    tgt = tgt_of(kind, key)
                    if tgt is not None and _funding_once(tgt, k):
                        AC.apply_funding(tgt, a, asset)
                        if kind == 'row': rows_changed[id(tgt)] = tgt
                if st in ('unattributed', 'unreadable'):        # a payment no lot / row can own or account (ruling (c),
                    # Codex 6240869316): an unreadable amount or time contaminates every book, holders or not
                    coh = self.state.get('cohort') or {}
                    t0 = TB._ms(coh.get('started_utc'))
                    un = self.state.setdefault('funding_unowned', [])
                    if coh.get('id') and (t0 is None or t <= 0 or t >= t0) and all(u.get('key') != k for u in un):
                        un.append(dict(cohort_id=coh['id'], key=k, symbol=sym, asset=asset, amount=amt, time_ms=t))
                        del un[:-200]                           # saved with the cursor (one state save)
                new.append(dict(kind='funding', key=k, symbol=sym, asset=asset, amount=amt, time_ms=t, status=st,
                                shares=[dict(kind=kk, id=kid, amount=a) for (kk, kid), a in shares.items()],
                                **({'holders': [dict(kind=kk, id=kid, side=s) for (kk, kid), s, _q in hs]} if not shares else {})))
            # Crash order (Codex 6240139762 #3): each payment is applied at most once per lot / row (its funding_keys), and the
            # rows are made durable (evidence revision + history file) BEFORE the seen keys / cursor that stop a replay are
            # saved with the lots. A crash anywhere replays from the old cursor: a target that kept the key skips it, one
            # that lost it (not yet saved) gets it once. A failed row save keeps the cursor and the error (open holders INCOMPLETE).
            if new:
                try:
                    with open(os.path.join(self.dir, 'funding.jsonl'), 'a', encoding='utf-8') as f:
                        for x in new: f.write(json.dumps(x, separators=(',', ':')) + '\n')
                except OSError as ex: log.warning(f'funding.jsonl not written ({ex})')
            again = self.state.get('funding_err') == 'persist_failed'   # rows of a failed tick are in memory only
            ok = all([self._row_changed(t) for t in rows_changed.values()])
            if again: ok = self._cohort_rev_retry() and ok
            if rows_changed or again: ok = self._save_aux('history', self.history) and ok
            if not ok:
                self.state['funding_err'] = 'persist_failed'
                self.state['funding_polled'] = now - self.FUNDING_POLL_S + self.FUNDING_RETRY_S
                self.save_state()
                return 'persist_failed'
            seen.extend(keys); del seen[:-self.FUNDING_SEEN_MAX]
            self.state['funding_cursor_ms'] = hi                 # same-ms rows are re-read next time and deduped by key
            self.state['funding_read_ms'] = int(now * 1000); self.state.pop('funding_err', None)
            self.save_state()
        return f'{len(new)} new'

    def _fill_flush(self, timeout=2.0):
        """Wait (bounded) until the enrichment worker and then the writer have handled every queued record. Never call
        from an order path."""
        end = _mono() + timeout
        try: self._enr.flush(timeout)
        except Exception: pass
        return self._fillw.flush(max(0.0, end - _mono()))

    def fill_summary(self):
        """Per-kind counts, average/worst slippage (bps) and average wait over the last FILL_WINDOW written records, the
        10 most recent, and the telemetry's own health."""
        return self._fillw.summary()

    # ------------------------------------------------------------ T05a: causal trade audit (observe only)
    # Every audit step builds an event in memory and hands it to the non-blocking writer (put_nowait): no disk or network
    # I/O in the mark loop or in an order path, no extra save_state(), and an audit failure is swallowed (and counted by the
    # writer) - it can never delay or alter fills, stops, closes, reconciliation or the normal history persistence.
    def _audit_emit(self, ev):
        try:
            if ev: self._auditw.emit(TA.clean(ev))
        except Exception as e: log.debug(f'audit event not queued ({e})')

    def _audit_start(self):
        """Engine start (not the mark loop): continue each open lot's tracking from the newest excursion checkpoint when it
        is ahead of state.json, open a restart tracking gap from the last known observation, and declare policies late
        (coverage 'partial') for lots opened before T05a. Bounded: one pass over the two audit files. Also records, once,
        when the audit first ran (trade_audit.jsonl.since): closed trades before it are 'legacy' in the coverage summary."""
        try:
            sp = self.F['audit'] + '.since'
            if os.path.exists(sp): self._audit_since = open(sp, encoding='utf-8').read().strip()[:40] or None
            else:
                self._audit_since = now_utc().isoformat(timespec='seconds')
                with open(sp, 'w', encoding='utf-8') as fh: fh.write(self._audit_since)
        except Exception as e: log.debug(f'audit start time not recorded ({e})')
        self._audit_reconcile()
        try:
            lots = self.state.get('lots') or {}
            if not lots: return
            try: self._auditw.flush(1.0)                 # a settings restart shares the writer: let queued checkpoints land first
            except Exception: pass
            cks = TA.load_checkpoints((self.F['audit'] + '.1', self.F['audit']), lots.keys())
            t = now_utc().isoformat(timespec='seconds')
            for k, l in lots.items():
                try:
                    if k in cks and TA.restore_checkpoint(l, cks[k]): log.info(f'{k}: audit tracking continued from checkpoint {cks[k].get("t")}')
                    elif k not in cks: TA.checkpoint_lost(l)     # its newest checkpoint rotated away: state.json tracking, flagged
                    if TA.mark_restart(l) is False: self._audit_restored.add(k)
                    if not isinstance(l.get('ap'), dict):
                        ex = l.get('ex') if isinstance(l.get('ex'), dict) else {}
                        d = TA.declare(l, t, late=True, why='lot open before T05a: policies declared at this restart', seq=(ex.get('n') or 0) - 0.5)
                        if d is not None:
                            l['ap'] = d
                            self._audit_emit(TA.coverage_event(t, k, l, 'open lot upgraded to T05a: partial coverage'))
                except Exception: pass
        except Exception as e:
            log.warning(f'audit start-up skipped ({e})')

    def _audit_reconcile(self):
        """#178 (Codex 6343115717): at start, every settled history row whose latest close audit line still carries another
        net gets one appended revision (restart-safe: the revision is the latest line next time, so nothing repeats)."""
        try:
            try: self._auditw.flush(1.0)
            except Exception: pass
            n = sum(bool(self._audit_revise(h)) for h in list(self.history))
            if n: log.warning(f'trade audit: {n} close record(s) revised onto the measured net (append-only)')
        except Exception as e: log.warning(f'trade audit reconcile skipped ({e})')

    def _audit_revise(self, row):
        """Append a revision of the row's latest close audit line when its net differs from the row's settled (measured /
        acknowledged) net. The original line is never edited. -> True when a revision was queued. Never raises."""
        try:
            rid = row.get('id')
            v = AC.row_view(row)
            if not rid or v['status'] not in ('measured', 'acknowledged'): return False
            net = AC.measured(row)['net']
            done = vars(self).setdefault('_audit_rev', {})
            if rid in done and abs(done[rid] - net) <= 1e-6: return False
            self._tb_excursions()                                   # the latest line of each id (incremental read)
            at = (vars(self).get('_tb_exc') or {}).get('at', {}).get(rid)
            if not at: return False                                 # no close audit line (legacy / rotated away)
            path, off, cur = at
            if isinstance(cur, (int, float)) and abs(cur - net) <= 1e-6: done[rid] = net; return False
            with open(path, 'rb') as f:
                f.seek(off); orig = json.loads(f.readline())
            if orig.get('id') != rid: return False
            rv = TA.revise_close(orig, net, v['status'], row.get('risk_usd'), now_utc().isoformat(timespec='seconds'))
            if not rv: return False
            if row.get('pnl_fill_adj') is not None: rv['pnl_fill_adj'] = row['pnl_fill_adj']
            rv['pnl_booked'] = row.get('pnl')
            self._audit_emit(rv); done[rid] = net
            return True
        except Exception as e:
            log.warning(f'trade audit revision not recorded ({e})'); return False

    def _audit_ctx(self):
        """(missing, down_last) from T05b: samples are missing while the exchange-down incident is open or the trading
        client's outage circuit is in 'outage'; down_last = that incident's last failed check (open or closed)."""
        try:
            inc = (self.health.get('incidents') or {}).get('exchange-down') or {}
            missing = bool(inc.get('open')) or self.exchange_state().get('state') == 'outage'
            return missing, inc.get('last')
        except Exception:
            return False, None

    def _audit_fill(self, lot):
        try:
            key = next((k for k, v in self.state['lots'].items() if v is lot), None)
            for ev in TA.fill_events(lot, key, FEE_EST): self._audit_emit(ev)
        except Exception: pass
        try:                                                       # owner scope: regime known at an add (a dict read, not per mark)
            f = (lot.get('fills') or [None])[-1]
            if f and f[1] in TA.ENTRY_KINDS and f[1] != 'entry':
                TA.note_add(lot, f, TA.regime_at(self._audit_rg.get((lot['symbol'], lot.get('tf'))), f[0]))
        except Exception: pass

    def _audit_cand(self, sl, sym, side, sg, decision, reason=None):
        """A candidate funnel event for a signal that was taken / armed / placed as a maker order, a deferred terminal
        outcome (maker finalize, slot removed), or a RAW signal hidden by the slot's sides (side_masked; emitted only
        when the raw signal of this candle fired). Not-taken candidates otherwise come from miss()."""
        try:
            sid = sl['id'] if isinstance(sl, dict) else sl
            raw = self._sig_raw.get(f"{sid}|{sym}")
            if decision == 'side_masked':
                if not (raw and raw.get('time') == sg.get('time') and (raw.get('le') or raw.get('se'))): return
                side = 'LONG' if raw.get('le') else 'SHORT'
            elif raw and raw.get('time') != sg.get('time'): raw = None    # a later candle's raw signal is not this candidate's
            self._audit_emit(TA.funnel_event(now_utc().isoformat(timespec='seconds'), sid, sym, side, sg.get('time'), decision, reason, raw))
            self._audit_missed_short(sid, sym, side, sg.get('time'), decision, raw, reason)
        except Exception: pass

    def _audit_opened(self, sl, sym, side, sg):
        """After open_lot() returned True: 'taken' only if a lot exists now; a post-only maker order that is resting is
        'order_placed' (its terminal 'taken' / 'not_taken' comes from _maker_finalize)."""
        try:
            placed = f"ME|{sl['id']}|{sym}|{side}" in (self.state.get('resting_entries') or {})
            self._audit_cand(sl, sym, side, sg, 'order_placed' if placed else 'taken')
        except Exception: pass
        if (sl or {}).get('id') == FC.SLOT:                          # FACTORY-F01-IMPL-01 (never raises)
            lot = (self.state.get('lots') or {}).get(getattr(self, '_last_lot_key', None)) or {}
            taken = lot.get('sleeve') == FC.SLOT and lot.get('symbol') == sym
            self._f01_decision(sym, sg, 'taken' if taken else 'order_placed', None, now_utc().isoformat(timespec='seconds'))
            if taken: self._f01_extract('trade', lambda: FC.entry_record(lot, (getattr(self, 'rules', None) or {}).get(sym), sg))

    def _audit_hold(self, k, l, d, closing, ex, ex0):
        try:
            if d is None or not len(d): return
            row = d.iloc[-1]
            candle = dict(t=pd.Timestamp(row.t).isoformat(), h=float(row.h), l=float(row.l), c=float(row.c), tf_s=TF_SEC.get(l.get('tf')))
            act = ('close_exit_signal' if ex else 'close_time_exit') if closing else 'hold'
            now = now_utc().isoformat(timespec='seconds')
            rg = TA.regime_snapshot(l['symbol'], l.get('tf'), candle['t'], candle['tf_s'], row.get('c'), row.get('e20'), row.get('e50'), row.get('e200'))
            missing = self._audit_ctx()[0]
            self._audit_emit(TA.hold_eval(l, k, candle, now, act, exit_signal=ex0, runner_override=bool(ex0) != bool(ex),
                                          missing=missing, fee_rate=FEE_EST, regime=rg))
            if not missing and not closing: TA.regime_trigger(l, rg, now)    # predeclared regime exit: decision at this close
        except Exception: pass

    def _audit_regime_cache(self, tf, frames):
        """T05a owner scope (cycle path, never per mark): the trend state of the last CLOSED candle of every frame this
        cycle already holds in memory, plus BTCUSDT 4h from the candle cache when present (no fetch). Looked up - a dict
        read - when a lot is created or an add fills, so the snapshot is causal (its candle closed before that moment)."""
        try:
            bar = TF_SEC.get(tf)
            src = [((s, tf), d) for s, d in (frames or {}).items()]
            hit = self._kc.get(('BTCUSDT', '4h'))
            if hit is not None and not (tf == '4h' and 'BTCUSDT' in (frames or {})): src.append((('BTCUSDT', '4h'), hit[0]))
            for (s, tf_), d in src:
                try:
                    if d is None or not len(d): continue
                    row = d.iloc[-1]
                    snap = TA.regime_snapshot(s, tf_, pd.Timestamp(row['t']).isoformat(), TF_SEC.get(tf_) or bar, row.get('c'),
                                              row.get('e20'), row.get('e50'), row.get('e200'))
                    if snap: self._audit_rg[(s, tf_)] = snap
                except Exception: pass
        except Exception: pass

    def _audit_entry_ctx(self, sym, tf, t):
        try:
            b = self._audit_rg.get(('BTCUSDT', '4h')); basis = 'BTCUSDT 4h'
            if b is None: b = self._audit_rg.get(('BTCUSDT', tf)); basis = f'BTCUSDT {tf} (4h not cached)'
            return TA.entry_context(TA.regime_at(self._audit_rg.get((sym, tf)), t), TA.regime_at(b, t), basis)
        except Exception:
            return None

    def _audit_missed_short(self, sid, sym, side, candle, decision, raw, reason=None):
        """Count a missed short opportunity once per (slot, coin, candle) - memory only, bounded."""
        try:
            if raw and raw.get('time') is not None and str(raw.get('time')) != str(candle): raw = None   # another candle's raw signal
            why = TA.missed_short(decision, side, raw)
            if not why: return
            k = (sid, sym, str(candle))
            if k in self._audit_mso: return
            i = TA.reason_info(reason) if reason else {}
            self._audit_mso[k] = dict(sleeve=sid, symbol=sym, candle=str(candle), why=why,
                                      code=f"{i['stage']}/{i['code']}" if i.get('stage') else None)
            while len(self._audit_mso) > 600: self._audit_mso.pop(next(iter(self._audit_mso)))
        except Exception: pass

    def audit_summary(self):
        """T05a: attribution over the trade-audit window (the audit writer's last FILL_WINDOW valid records, rebuilt from
        trade_audit.jsonl(.1) at start; malformed lines are skipped and counted) plus the funnel histogram of the bounded
        missed list. The window holds slimmed records (TA.slim_record) and the attribution is cached until the window or
        the missed list changes, so /api/status polls stay cheap. Read-only and bounded; never raises."""
        try:
            w, hs = self._auditw, self.history
            ms = [m for m in self.missed if m.get('kind') != 'deferred']   # ORDER-SYM-01: a deferral is not a final decision
            last = ms[-1] if ms else None
            with w.lock: ctr, n, wl = dict(w.ctr), len(w.win), (w.win[-1] if w.win else None)
            key = (ctr['invalid_records'], n, id(wl), len(ms), id(last), last.get('logged') if isinstance(last, dict) else None,
                   len(hs), id(hs[-1]) if hs else None)
            c = getattr(self, '_audit_cache', None)
            if c is None or c[0] != key:                 # recomputed only when the window, missed or history changed
                with w.lock: win = list(w.win)
                a = TA.attribution(win + list(ms[-600:]))
                a['coverage'] = TA.coverage(hs, win, getattr(self, '_audit_since', None))   # legacy / rotated / missing
                a['segments'] = TA.segments(win)                                       # owner scope: segments, flags, samples
                c = self._audit_cache = (key, a)
            out = dict(c[1])
            out['missed_short'] = TA.missed_short_summary(list(getattr(self, '_audit_mso', {}).values()), ms)
            out['telemetry'] = dict(ctr, window=FILL_WINDOW, in_window=n, queued=w.q.qsize())
            return out
        except Exception as e:
            return dict(error=f'audit summary unavailable ({type(e).__name__})')

    @staticmethod
    def _fb_confirmed(lo):
        """The fallback order's own fill record proves an executed quantity (filled or partial)."""
        rec = (lo or {}).get('rec') or {}
        return rec.get('outcome') in ('filled', 'partial') and bool(rec.get('qty_fill'))

    # ------------------------------------------------------------ order helpers
    CLOCK_NOTIFY_S = 600             # CLOCK-1021: at most one phone alert per 10 min (the Recent Activity incident counts all)

    def _clock_alert(self, where, e):
        """CLOCK-1021: Binance refused a request's timestamp (-1021) even after the client's resync retries. Raised as ONE
        keyed incident ('clock-1021') with the client's clock facts (offset, round trip, sync age - no secrets), plus a phone
        alert at most every CLOCK_NOTIFY_S, so a PC clock / network-delay problem is named as such, not as a random stop
        failure. Returns True when `e` was such a refusal. BEST EFFORT: it never raises (Codex r1 F1) - callers set their
        safety state first, and an alert failure must never change a protective path or mask the original error."""
        if getattr(e, 'code', None) != -1021: return False
        try:
            try: cs = self.trade.clock_status()
            except Exception: cs = {}
            facts = ', '.join(f'{k} {cs[k]}' for k in ('offset_ms', 'rtt_ms', 'sync_age_s', 'recv_window_ms') if cs.get(k) is not None)
            self.err(f"Binance refused the request time (-1021) at {where} even after resyncing the clock"
                     f"{' (' + facts + ')' if facts else ''} - check the PC clock (Windows time sync) and network delay",
                     key='clock-1021')
        except Exception as ex:
            log.warning(f'clock alert could not be recorded ({type(ex).__name__})')
        try:
            now = time.time()
            if now - getattr(self, '_clock_notified', 0.0) >= self.CLOCK_NOTIFY_S:
                self._clock_notified = now
                self.notify(f"⏱ Binance is refusing the bot's request time (-1021) at {where}. Check the PC clock / network delay.")
        except Exception as ex:
            log.warning(f'clock phone alert could not be sent ({type(ex).__name__})')
        return True

    def _clock_ok(self, what):
        """CLOCK-1021: a protective order Binance accepted again closes the open clock incident (best effort, never raises)."""
        try:
            if (self.health.get('incidents', {}).get('clock-1021') or {}).get('open'):
                self.resolve('clock-1021', f'Binance accepts the request time again ({what})')
        except Exception as ex:
            log.warning(f'clock incident could not be resolved ({type(ex).__name__})')

    def err(self, msg, key=None):
        """Recent Activity entry. T05b: a repeat of an OPEN incident (same key; default = the exact message) updates that
        one entry in place (latest text, count, first time) instead of adding a new line. Known floods pass a key."""
        with INCIDENT_LOCK: self._err(scrub(msg), key)

    def _err(self, msg, key):
        keyed = key is not None; key = key or msg[:200]; now = now_utc().isoformat(timespec='seconds')
        incs = self.health.setdefault('incidents', {})
        self._sweep_incidents()
        inc = incs.get(key)
        if inc and inc['open'] and (now_utc() - datetime.fromisoformat(inc['last'])).total_seconds() > INCIDENT_IDLE_S:
            inc['open'] = False                                       # a repeat after a long quiet gap is a new incident
        if inc and inc['open']:
            if not any(x is inc['entry'] for x in self.health['errors']):
                self.health['errors'].append(inc['entry'])           # its line scrolled out: show it again (once)
            inc['count'] += 1; inc['last'] = now; inc['msg'] = msg[:200]
            inc['entry'][0] = now; inc['entry'][1] = f"{msg[:150]} (x{inc['count']} since {inc['first'][11:19]} UTC)"
            if inc['count'] % 20 == 0 or msg != inc.get('logged'):
                log.warning(f"{msg} (x{inc['count']})"); inc['logged'] = msg
            return
        entry = [now, msg[:200]]
        self.health['errors'].append(entry)
        log.warning(msg)
        if len(incs) >= INCIDENT_MAX:                                 # bounded: oldest first, closed before open
            for k in sorted(incs, key=lambda k: (incs[k]['open'], incs[k]['last']))[:len(incs) - INCIDENT_MAX + 1]:
                incs.pop(k, None)
        incs[key] = dict(key=key, msg=msg[:200], first=now, last=now, count=1, open=True, entry=entry, logged=msg, keyed=keyed)

    def _sweep_incidents(self):
        """T05b: a generic (unkeyed) incident with no repeat for INCIDENT_IDLE_S is over: close it, so a one-off error
        is not reported as open for days. Keyed incidents (exchange-down, open-orders|SYM) stay open until resolve()."""
        cut = now_utc().timestamp() - INCIDENT_IDLE_S
        with INCIDENT_LOCK:
            for inc in list((self.health.get('incidents') or {}).values()):
                try:
                    if inc.get('open') and not inc.get('keyed') and datetime.fromisoformat(inc['last']).timestamp() < cut:
                        inc['open'] = False
                except Exception:
                    pass

    def exchange_down_incident(self, where):
        """A step failed only because Binance is unreachable: one shared exchange-down incident (closed by the recovery
        reconcile), no guessing."""
        self.err(f'{where}: {EXCHANGE_DOWN}', key='exchange-down')

    def resolve(self, key, note):
        """Close an open incident with ONE recovery entry (count, first, duration)."""
        with INCIDENT_LOCK:
            inc = self.health.get('incidents', {}).get(key)
            if not inc or not inc['open']: return False
            inc['open'] = False
            t0 = datetime.fromisoformat(inc['first']); dur = int((now_utc() - t0).total_seconds())
            line = f"{note} after {dur // 60}m{dur % 60:02d}s ({inc['count']} failed checks since {inc['first'][11:19]} UTC)"
            self.health['errors'].append([now_utc().isoformat(timespec='seconds'), line[:200]])
        log.info(line)
        return True

    def _positions_critical(self):
        """Positions for sizing an order: never skipped by the outage circuit (a real attempt, like before T05b)."""
        try: return self.trade.positions(critical=True)
        except TypeError: return self.trade.positions()

    def exchange_state(self):
        """T05b: the trading client's shared outage circuit ('ok' when the client has none, e.g. a test fake)."""
        h = getattr(self.trade, '__dict__', {}).get('_health') if self.trade is not None else None
        return h.snapshot() if h is not None else dict(state='ok')

    def _exchange_down(self, e):
        """A read failed because Binance is unreachable (transient), not because of a bad request."""
        return is_transient(e) or type(e).__module__.startswith('requests')

    def _cancel_or_park(self, sym, tag):
        """Cancel a stop; if Binance cannot be reached, remember it and retry later (never leave a stale stop behind).
        Returns True when Binance confirmed the cancel (or that it was already gone), False when it was only parked -
        parking is bookkeeping, not proof that the stop is gone (AUD-04 r3). Existing callers may ignore the result."""
        if self.dry or not tag: return True
        holder = next((k for k, l in self.state['lots'].items() if l['symbol'] == sym and l.get('stop_id') == tag), None)   # r2: per coin
        if holder is not None:                                  # LANE3-F2 r1 (Codex #361): a stop that a LIVE lot still records
            log.warning(f'{sym} stop {tag} not cancelled: lot {holder} still records it as its protection')   # is that lot's
            return False                                        # protection (a shared carrier) - never cancelled from here
        try:
            self.trade.cancel(sym, tag); return True
        except Exception as e:
            orph = self.state.setdefault('orphans', [])
            if [sym, tag] not in orph: orph.append([sym, tag])
            self.err(f'cancel stop {sym} {tag} failed ({e}) - will retry')
            return False

    def _replace_stop(self, lot, stop=None, owner=False):
        """Place the stop at `stop` (or the current lot stop, e.g. after a size change) FIRST, then cancel the old one.
        The lot's recorded stop only changes once Binance has accepted the new order. Returns True on success.
        AUD-04: while the lot is in owner_check (a stop placed outside the bot holds the position, or the bot's own stop
        cannot be read) NO bot stop is placed: the update is owed (stop_dirty) and done once the verifier has proven the
        state (the other stop gone -> restore), or when the owner uses Move stop (owner=True): the bot's stop is placed
        first, then the other stop is cancelled - never two stops."""
        if self.dry:
            if stop is not None: lot['stop'] = stop
            return True
        if lot.get('stop_miss_why') == 'owner_check' and not owner:
            lot['stop_dirty'] = True
            key = next((k for k, l in self.state['lots'].items() if l is lot), lot['symbol'])
            if not (self.health.get('incidents', {}).get(f'stop-missing|{key}') or {}).get('open'):
                self.err(f"{lot['symbol']} {lot['side']} [{lot['sleeve']}]: stop update held - {STOP_MISSING_NOTES['owner_check']}",
                         key=f'stop-missing|{key}')
            log.info(f"{lot['symbol']} [{lot['sleeve']}] stop update deferred: owner check pending (no second stop placed)")
            return False
        r = self.rules[lot['symbol']]
        new_stop = self._rd(stop, r['tick']) if stop is not None else lot['stop']
        sd = 1 if lot['side'] == 'LONG' else -1
        try:
            new = self.trade.stop(lot['symbol'], lot['side'], self._fmt(lot['qty'], r['step']), self._fmt(new_stop, r['tick']))
        except AmbiguousOrder as e:
            if e.tag: self.state.setdefault('orphans', []).append([lot['symbol'], e.tag])   # cancel it if it exists; a fresh stop follows
            lot['stop_dirty'] = True; lot['last_order_t'] = time.time()
            self.err(f"stop update {lot['symbol']} [{lot['sleeve']}] unconfirmed: {e} - previous stop kept, retrying")
            return False
        except BinanceError as e:
            if e.code == -2021:          # stop would trigger immediately: price is already through it -> close now
                log.warning(f"{lot['symbol']} [{lot['sleeve']}] stop {new_stop} already crossed - closing at market")
                lot['force_close'] = True
            lot['stop_dirty'] = True     # safety state FIRST (Codex r1 F1); the alert below is best effort
            self._clock_alert(f"stop {lot['symbol']} [{lot['sleeve']}]", e)
            self.err(f"stop update {lot['symbol']} [{lot['sleeve']}] failed: {e} - previous stop kept")
            return False
        except Exception as e:
            lot['stop_dirty'] = True
            self.err(f"stop update {lot['symbol']} [{lot['sleeve']}] failed: {e} - previous stop kept")
            return False
        old = lot.get('stop_id')
        lot['stop_id'], lot['stop'], lot['stop_dirty'], lot['last_order_t'] = new, new_stop, False, time.time()
        lot.pop('stop_short', None)                        # LANE3-F2: a new full-size stop - judged again by the verifier
        lot['stop_confirmed_t'] = lot['stop_placed_t'] = self.clock()      # AUD-04: Binance accepted it (id known) - re-verified
        self._clock_ok('a stop was placed')                # CLOCK-1021: a stop got through again
        lot['stop_miss'] = 0; lot.pop('stop_miss_t', None); lot.pop('stop_miss_why', None)   # on the open-order list shortly,
        self._stopv_due(lot['symbol'], max(lot['stop_placed_t'] + STOP_SETTLE_S,               # floored so a stop trailing
                                           self._stopv_last.get(lot['symbol'], -1e18) + STOP_ACTION_MIN_S))  # every pass is
        #   not re-read on every pass
        if old and old != new: self._cancel_or_park(lot['symbol'], old)
        fx = lot.pop('stop_foreign', None)                 # AUD-04: Move stop took over from a stop placed outside the bot
        if fx and fx not in (old, new): self._cancel_or_park(lot['symbol'], fx)
        if lot.get('tp_id'):                               # resting TP (mgmt.resting_tp): AFTER the stop is done, kept at
            try: self._tp_sync(lot)                        # the lot's size - it never changes what the stop did
            except Exception as ex: log.warning(f"{lot['symbol']} resting take-profit resize failed ({ex}) - retried by the verifier")
        return True

    # ------------------------------------------------------------ resting exchange take-profit (mgmt.resting_tp, default OFF)
    # A plain fixed tp_r target can rest on Binance as a reduce-only TAKE_PROFIT_MARKET (mark-price trigger) instead of being
    # checked on the manage poll and closed at market. The protective stop is never touched, widened or delayed for it: the TP
    # is placed only AFTER the stop is confirmed, and a TP that cannot be placed falls back to the poll path for good.
    _TP_FIELDS = ('tp_id', 'tp_cid', 'tp_acid', 'tp_px', 'tp_qty', 'tp_done', 'tp_placed_t', 'tp_held')

    def _tp_wanted(self, lot):
        return not self.dry and not lot.get('manual') and not lot.get('tp_failed') and resting_tp_eligible(lot.get('mgmt'))

    def _tp_price(self, lot):
        """e0 + tp_r * R on the tick grid, rounded TOWARD the entry (a long's sell target down, a short's buy target up):
        the resting order triggers no later than the poll path would."""
        tick, sd = self.rules[lot['symbol']]['tick'], (1 if lot['side'] == 'LONG' else -1)
        lvl = lot['e0'] + sd * lot['mgmt']['tp_r'] * lot['R']
        q = self._rd(lvl, tick)
        if sd == -1 and q < lvl - tick * 1e-6: q = self._rd(q + tick, tick)
        return q

    def _tp_clear(self, lot):
        for f in ('tp_cid', 'tp_acid'):                    # LANE3-F1-TP r3: only called once the TP's fate is proven
            if lot.get(f): (self.state.get('tp_quarantine') or {}).pop(lot[f], None)
        k = next((k for k, l in self.state['lots'].items() if l is lot), None)
        if k: self.resolve(f'tp-unknown|{k}', f"{lot['symbol']}: take-profit settled")
        for f in self._TP_FIELDS: lot.pop(f, None)

    def _tp_fail(self, lot, why):
        """Placement failed: logged, and this lot keeps the poll-based market close (today's path). The stop is untouched."""
        self._tp_clear(lot); lot['tp_failed'] = str(why)[:160]
        self.err(f"{lot['symbol']} {lot['side']} [{lot['sleeve']}]: resting take-profit not placed ({str(why)[:120]}) - the bot "
                 "watches the target and closes at market instead; the stop is unchanged")

    def _place_tp(self, lot):
        """Place the lot's resting take-profit for its whole quantity (same order client and write-ahead client-id scheme
        as the stop: zt<hex> classic / zq<hex> algo fallback, recorded durably BEFORE the send). Only once the stop is
        confirmed placed. Returns True when a TP is placed (or owned after a lost answer)."""
        if not self._tp_wanted(lot) or lot.get('tp_id') or lot.get('pending'): return False
        if lot.get('stop_dirty') or not lot.get('stop_id') or lot.get('stop_miss_why') == 'owner_check': return False
        sym = lot['symbol']; r = self.rules.get(sym)
        fn = getattr(self.trade, 'take_profit', None)
        if r is None or not callable(fn):
            self._tp_fail(lot, 'no take-profit order on this exchange client'); return False
        px, qty = self._tp_price(lot), self._rd(lot['qty'], r['step'])
        if qty <= 0 or px <= 0:
            self._tp_fail(lot, f'target {px} / quantity {qty} not placeable'); return False
        cid, acid = new_cid('zt'), new_cid('zq')
        lot['tp_cid'], lot['tp_acid'] = cid, acid
        try:
            self._save_wal()
        except Exception as ex:
            lot.pop('tp_cid', None); lot.pop('tp_acid', None)
            self.err(f"{sym} [{lot['sleeve']}] resting take-profit NOT sent - its write-ahead record could not be saved "
                     f"({type(ex).__name__}); retried later", key=f'tp-wal|{sym}')
            return False
        try:
            tag = self._send(fn, sym, lot['side'], self._fmt(qty, r['step']), self._fmt(px, r['tick']), reduce_only=True,
                             cid=cid, acid=acid)
        except AmbiguousOrder as ex:                      # it may be live: owned by its client id, the verifier decides
            tag = ex.tag or f'c:{cid}'
            self.err(f"{sym} [{lot['sleeve']}] resting take-profit answer lost ({tag}) - owned, its status is checked")
        except BinanceError as ex:
            self._tp_fail(lot, 'target already reached' if ex.code == -2021 else ex); return False
        except Exception as ex:
            self._tp_fail(lot, ex); return False
        lot.update(tp_id=tag, tp_px=px, tp_qty=qty, tp_done=0.0, tp_placed_t=self.clock())
        self.save_state()
        log.info(f"{sym} {lot['side']} [{lot['sleeve']}] resting take-profit {tag}: {qty} @ {px}")
        return True

    def _tp_sync(self, lot):
        """A live resting TP is never larger than its lot (after a partial close / resync the stop was resized): a TP for
        the lot's quantity is placed first, then the old one is cancelled (parked + retried if the cancel fails)."""
        tag = lot.get('tp_id')
        if not tag or self.dry or lot.get('pending') or lot['symbol'] not in self.rules: return False
        if self._tp_is_held(lot): return False            # LANE3-F1-TP: an unproven TP is never replaced (it could still fill)
        left = (lot.get('tp_qty') or 0.0) - (lot.get('tp_done') or 0.0)
        if abs(left - lot['qty']) <= self._qty_tol(self.rules[lot['symbol']]['step']): return False
        old = {f: lot[f] for f in self._TP_FIELDS if f in lot}
        self._tp_clear(lot)
        if self._place_tp(lot) or lot.get('tp_failed'):
            self._cancel_or_park(lot['symbol'], tag)      # replaced, or fell back to the poll path: the old one must go
        else:
            lot.update(old)                               # not placeable right now: kept, retried by the verifier
        return True

    STOP_FILL_WAIT_S = 60            # a vanished stop without a readable execution record waits this long, then is booked unconfirmed
    STOP_FILL_TRIES = 3              # ... and only after this many reads by this process (a restart never skips the wait)

    def _stop_fill(self, l):
        """A vanished exchange stop's own execution (Codex 6243423221) -> ('ok', avg price, order record) when Binance reports
        it FILLED for the lot's quantity; ('wait', None, None) while it is unreadable / ambiguous for less than
        STOP_FILL_WAIT_S; then ('none', None, None): booked at the stop price as exit_px_unconfirmed (the row stays
        INCOMPLETE - never a zero fee, never the configured stop price as exchange truth). A client without stop_fill
        (no record source) is 'none' at once. The order record stays in memory only (ids are never written). While it
        waits, lot['stop_gone'] = [stop tag, t0] holds the lot out of manage() (no add, stop move or close on a position
        Binance already closed); a different stop tag (restored / replaced stop) is a new wait, never an old timer."""
        fn = getattr(self.trade, 'stop_fill', None)
        if not callable(fn): return 'none', None, None
        o = None
        tries = vars(self).setdefault('_sf_tries', {})                 # memory only: reads per stop tag in this process
        tries[l['stop_id']] = tries.get(l['stop_id'], 0) + 1
        try: o = fn(l['symbol'], l['stop_id'])
        except Exception as ex: log.info(f"{l['symbol']} {l['side']} stop execution unreadable ({type(ex).__name__}) - re-checked next pass")
        try: q = float((o or {}).get('executedQty') or 0)
        except (TypeError, ValueError): q = 0.0
        px = self._fill_px(o) if o else None
        tol = self._qty_tol(self.rules[l['symbol']]['step']) if l['symbol'] in self.rules else 1e-9
        if o and str(o.get('status') or '').upper() == 'FILLED' and px and abs(q - l['qty']) <= tol:
            tries.pop(l['stop_id'], None); return 'ok', px, o
        sg = l.get('stop_gone')
        if not (isinstance(sg, list) and len(sg) == 2 and sg[0] == l['stop_id']): sg = l['stop_gone'] = [l['stop_id'], time.time()]
        if time.time() - sg[1] < self.STOP_FILL_WAIT_S or tries[l['stop_id']] < self.STOP_FILL_TRIES: return 'wait', None, None
        tries.pop(l['stop_id'], None); return 'none', None, None

    TP_LIVE = ('NEW', 'PARTIALLY_FILLED')

    @staticmethod
    def _tp_parse(o, cid, placed, tol=1e-9):
        """LANE3-F1-TP r4 (Codex #368 r5): THE parser of a take-profit's order record, for the live-lot and the closed-lot
        path alike -> dict(state 'ok'|'notfound'|'unknown', exec, final, status). 'ok' needs ALL of: the echoed client id
        (when echoed) equals ours, a known status (final or live), and an execution that is a real finite number (not a
        bool) with 0 <= x <= the placed quantity. Anything else is 'unknown' - never a settlement."""
        if o is None or o == {}: return dict(state='notfound')
        if not isinstance(o, dict): return dict(state='unknown')
        echo = o.get('clientOrderId')
        if cid is not None and echo not in (None, '') and str(echo) != str(cid): return dict(state='unknown')
        st = str(o.get('status') or '').upper()
        if st not in ORDER_FINAL and st not in Engine.TP_LIVE: return dict(state='unknown')
        x = o.get('executedQty')
        if x is None or isinstance(x, bool) or x == '': return dict(state='unknown')
        try: ex = float(x)
        except (TypeError, ValueError): return dict(state='unknown')
        try: cap = float(placed)
        except (TypeError, ValueError): return dict(state='unknown')
        if not (math.isfinite(ex) and math.isfinite(cap)) or ex < 0 or ex > cap + tol: return dict(state='unknown')
        return dict(state='ok', exec=ex, final=st in ORDER_FINAL, status=st)

    def _tp_record(self, lot):
        """Order record of a classic resting TP by its client id -> dict(state 'ok'|'notfound'|'unknown', exec, px, final).
        'unknown': no record source (algo TP, a client without get_order) or a failed read - never read as 'gone'."""
        tag, cid = str(lot.get('tp_id') or ''), lot.get('tp_cid')
        fn = getattr(self.trade, 'get_order', None)
        if not cid or not callable(fn) or not tag.startswith(('o:', 'c:')): return dict(state='unknown')
        try:
            o = fn(lot['symbol'], cid)
        except Exception:
            return dict(state='unknown')
        step = self.rules[lot['symbol']]['step']
        pr = self._tp_parse(o, cid, lot.get('tp_qty') or lot['qty'], self._qty_tol(step))
        if pr['state'] != 'ok': return pr
        ex = min(self._rd(pr['exec'], step), lot.get('tp_qty') or lot['qty'])
        return dict(state='ok', exec=ex, px=self._fill_px(o) or lot.get('tp_px'), oid=o.get('orderId'), final=pr['final'])

    def _tp_settle(self, k, tags, short=None, replace=True):
        """Settle a lot's resting TP: its order record decides (classic); without one, a position SHORTFALL (`short`, from
        reconcile) is the TP's fill only while the lot's stop is still listed. A fill is booked as 'take_profit_resting';
        a full fill finishes the lot (its stop is cancelled), a partial one keeps the rest with its stop resized exactly
        like a partial stop fill. A TP that ended without a fill is placed again (replace=False, from reconcile: left to the
        verifier, which places it once the stop is confirmed). -> 'filled'|'partial'|'gone'|'none'|'unknown'."""
        l = self.state['lots'][k]; tag = l.get('tp_id')
        if not tag: return 'none'
        sym, step, listed = l['symbol'], self.rules[l['symbol']]['step'], tag in tags
        rec = self._tp_record(l)
        if rec['state'] == 'ok':
            self.resolve(f'tp-unknown|{k}', f'{sym}: take-profit order record found')      # LANE3-F1-TP
            was_held = self._tp_is_held(l)          # LANE3-F1-TP r5 (Codex #368 r6): released only AFTER the booking below
            new, px, final = self._rd(max(0.0, rec['exec'] - (l.get('tp_done') or 0.0)), step), rec['px'], rec['final']
            if tag.startswith('c:') and rec.get('oid') and not final: l['tp_id'] = f"o:{rec['oid']}"   # lost answer: it exists
        elif short is not None and not listed and l.get('stop_id') in tags and not self._tp_owned_id(l):
            # only a TP whose identity cannot be asked about: a KNOWN client id is never credited with an aggregate
            # shortfall (an unrelated reduction can match) - its own record decides (LANE3-F1-TP r3, Codex #368 case 1)
            new, px, final = min(self._rd(short, step), l['qty']), l.get('tp_px'), True
        elif short is not None and not listed and self._tp_owned_id(l):
            self._tp_hold(k, l, 'not listed; a position shortfall is not attributed to it')
            return 'held'
        elif rec['state'] == 'notfound' and not listed:
            # LANE3-F1-TP (Codex #360 ruling 3): 'not found' and not listed is not proof that this known client id never
            # existed or cannot still execute - clearing it and placing a new TP could close the lot twice. Ownership is
            # kept (nothing placed again; the stop stays), the owner is alerted after 5 min; the record or a listing decides
            self._tp_hold(k, l, 'not found on Binance and not listed')
            return 'held'
        else:
            return 'unknown'
        if rec['state'] != 'ok': was_held = False
        if new > 0:
            self._apply_close(l, new, px or l.get('tp_px') or l['avg'], TP_EXIT)
            self._px_unmeasured(l, measured=bool(px))                     # FILL-PNL-01: no px = booked at the TP limit
            l['tp_done'] = (l.get('tp_done') or 0.0) + new
            if l['qty'] > 0: l['stop_dirty'] = True     # LANE3-F1-TP r6 (Codex #368 r7): the resize is owed in the SAME
        if was_held:                                    # durable write as the booking (old stop kept until replaced);
            l.pop('tp_held', None); self._tpq_release(l)   # one write: booking + resize owed + end of the hold (r5/r6)
        if new > 0:
            self.notify(f"🎯 TAKE PROFIT {l['side']} {sym} [{l['sleeve']}] {new:g} @ {px or l.get('tp_px')} (resting exchange target)")
        if l['qty'] <= 0:
            self._tp_clear(l)                                       # filled: nothing left to cancel
            self._finish(k, TP_EXIT); self.save_state()             # the stop is cancelled there (never a stale stop)
            return 'filled'
        if final: self._tp_clear(l)                                  # that order is over: a new one covers what is left
        if new > 0:
            l['stop_dirty'] = True                                   # stop resized to what is left (new first, then old cancelled)
            try: self._replace_stop(l)
            except Exception as ex: log.warning(f"{sym} stop resize after a partial take-profit failed ({ex}) - retried next pass")
            if final and replace: self._place_tp(l)
            self.save_state(); return 'partial'
        if final:
            log.info(f"{sym} {l['side']} [{l['sleeve']}] resting take-profit {tag} ended without a fill - placing it again")
            if replace: self._place_tp(l)
            self.save_state(); return 'gone'
        return 'none'

    def _tp_is_held(self, l):
        """LANE3-F1-TP r4: held when flagged OR when its id still has a quarantine claim (a state that lost tp_held while
        the claim survived is treated as held, never as free to replace)."""
        q = self.state.get('tp_quarantine') or {}
        return bool(l.get('tp_held')) or any(l.get(f) and l[f] in q for f in ('tp_cid', 'tp_acid'))

    def _tp_owned_id(self, l):
        """LANE3-F1-TP r3: a resting TP the bot can name on Binance - a classic client id it can look up, or an algo TP
        (a:/ac:) with its clientAlgoId. Such a TP is never cleared, replaced or credited on indirect evidence."""
        return self._tp_known_cid(l) or (bool(l.get('tp_acid')) and str(l.get('tp_id') or '').startswith(('a:', 'ac:')))

    def _tp_known_cid(self, l):
        """A classic resting TP whose client id Binance can be asked about (an algo TP / a client without get_order: no)."""
        return bool(l.get('tp_cid')) and callable(getattr(self.trade, 'get_order', None)) and str(l.get('tp_id') or '').startswith(('o:', 'c:'))

    def _tp_hold(self, k, l, what):
        """LANE3-F1-TP: keep an unproven TP owned; one keyed alert (and one push) once it has been placed 5 min."""
        key = f'tp-unknown|{k}'
        q = self.state.setdefault('tp_quarantine', {})
        algo = str(l.get('tp_id') or '').startswith(('a:', 'ac:'))
        qk = (l.get('tp_acid') or l.get('tp_cid')) if algo else (l.get('tp_cid') or l.get('tp_acid'))
        if not l.get('tp_held') or qk not in q:            # LANE3-F1-TP r3: the hold outlives the lot (durable, saved now)
            l['tp_held'] = True                            # _tp_sync / a stop resize never replaces it while held
            if qk: q[qk] = dict(symbol=l['symbol'], side=l['side'], tag=str(l.get('tp_id')), cid=l.get('tp_cid'),
                                acid=l.get('tp_acid'), lot=k, t=time.time(), qty=float(l.get('tp_qty') or l['qty']))
            self.save_state()
        if self.clock() - (l.get('tp_placed_t') or self.clock()) <= 300: return
        if (self.health.get('incidents', {}).get(key) or {}).get('open'):
            self.err(f"{l['symbol']} {l['side']} [{l['sleeve']}] take-profit {l.get('tp_cid')}: still {what}", key=key); return
        msg = (f"{l['symbol']} {l['side']} [{l['sleeve']}]: resting take-profit (client id {l.get('tp_cid')}) {what} - held as "
               'unresolved: no new take-profit is placed while it could still execute; the stop stays. Check the open '
               'orders and order history on Binance')
        self.err(msg, key=key)
        self.notify(f'⚠️ {msg}.')

    def _tp_by_position(self, k, tags):
        """No order record for a missing TP: one critical positions read decides - the position intact -> the TP is gone
        (placed again); smaller -> settled as its fill while the stop is listed, else left to reconcile."""
        l = self.state['lots'][k]; sym, side = l['symbol'], l['side']
        try: live = self._positions_critical()
        except Exception: return 'unknown'
        have = live.get((sym, side), 0.0)
        expected = sum(x['qty'] for x in self.state['lots'].values() if x['symbol'] == sym and x['side'] == side)
        if have >= expected - self._qty_tol(self.rules[sym]['step']):
            if self._tp_owned_id(l):                        # LANE3-F1-TP: an intact position does not prove a KNOWN TP id
                self._tp_hold(k, l, 'order record unreadable and not listed')   # can no longer execute - kept, never replaced
                return 'unknown'
            self._tp_clear(l); self._place_tp(l); self.save_state(); return 'gone'
        return self._tp_settle(k, tags, short=expected - have)

    def _verify_tps(self, sym, rows, tags):
        """Resting take-profits of one symbol, from the verifier's open-order read: a bot TP (zt/zq client id) that no lot
        owns is cancelled; an eligible lot with a confirmed stop and no TP gets one; a listed TP of the wrong size is
        resized; a missing one is settled from its order record (filled / partial / gone -> placed again). Returns changed."""
        changed, now = False, self.clock()
        lots = [(k, l) for k, l in self.state['lots'].items() if l['symbol'] == sym]
        owned = {v for _, l in lots for v in (l.get('tp_id'), l.get('tp_cid'), l.get('tp_acid')) if v}
        orph = {t for s_, t in self.state.get('orphans') or [] if s_ == sym}
        by_cid = {}
        for r in rows:
            cid = str(r.get('client_id') or '')
            if not TP_CID_RE.fullmatch(cid): continue
            by_cid[cid] = r
            if r['tag'] in owned or cid in owned or r['tag'] in orph: continue
            ik = f"tp-orphan|{sym}|{r['tag']}"
            self.err(f"{sym}: resting take-profit {r['tag']} is not owned by any trade - cancelled", key=ik)
            if self._cancel_or_park(sym, r['tag']): self.resolve(ik, f"{sym}: orphaned take-profit {r['tag']} cancelled")
            changed = True
        for k, l in lots:
            if k not in self.state['lots'] or l.get('pending'): continue
            tag = l.get('tp_id')
            if not tag:
                if self._tp_wanted(l) and l.get('stop_id') in tags and not l.get('stop_dirty'): changed = self._place_tp(l) or changed
                continue
            if tag not in tags:
                row = by_cid.get(l.get('tp_cid') or '') or by_cid.get(l.get('tp_acid') or '')
                if row: l['tp_id'] = tag = row['tag']; changed = True       # a lost answer: listed under its client id
            if tag in tags:
                if self._tp_is_held(l):
                    # LANE3-F1-TP r4 (Codex #368 r5): being listed again is not fill accounting - the TP's own record
                    # decides first and any execution beyond tp_done is booked; unreadable / not found: still held
                    res = self._tp_settle(k, tags)
                    changed = changed or res not in ('none', 'unknown', 'held')
                    if k not in self.state['lots'] or self._tp_is_held(l): continue
                    changed = True
                self.resolve(f'tp-unknown|{k}', f'{sym}: take-profit listed again')        # LANE3-F1-TP
                changed = self._tp_sync(l) or changed
                continue
            if now - (l.get('tp_placed_t') or -1e18) < STOP_LIST_GRACE_S:
                self._stopv_due(sym, now + STOP_RECHECK_S); continue        # just placed: not listed yet is not a miss
            was_held = bool(l.get('tp_held'))
            res = self._tp_settle(k, tags)
            if res == 'unknown': res = self._tp_by_position(k, tags)
            if res in ('unknown', 'held'): self._stopv_due(sym, now + STOP_RECHECK_S)
            changed = changed or res not in ('none', 'unknown', 'held') or (bool(l.get('tp_held')) and not was_held)
        return changed

    @staticmethod
    def _stop_fired_guard(lot):
        """Codex 6243761037 F1: a lot whose stop fired and whose fill is not booked yet (stop_gone on its current stop)
        sends no close - Binance already closed it, so the order would take a sibling lot's size or overshoot. Same
        deferred contract as `pending`: the caller keeps the lot, reconcile books the stop fill, nothing is sent."""
        sg = lot.get('stop_gone')
        if sg and sg[0] == lot.get('stop_id'):
            raise RuntimeError(f"{lot['symbol']} [{lot['sleeve']}] close deferred: its stop fired on Binance and the fill is being "
                               "booked - nothing is sent")

    BOOK_PROBE_WAIT_S = 1.0               # TP-SLIP-01: after a market close is answered, wait at most this for its book read
    BOOK_PROBE_URGENT = ('flatten', 'risk_trim', 'risk_unwind', 'stop_crossed', 'stop_failed')   # protective closes never wait on evidence (the next order goes first)

    def _book_probe(self, sym):
        """TP-SLIP-01 (#189) evidence: the testnet best bid / ask, read CONCURRENTLY with a market close - started just
        before the order is sent, so the order is never delayed. PAPER/testnet only (the enrichment gate), on the audit
        read path (never the outage circuit). -> (thread, box) or None."""
        if not self._enrich_on() or not callable(getattr(self.trade, 'book_ticker', None)): return None
        box = {}

        def run():
            t = time.time()
            try: box['b'] = self.trade.book_ticker(sym)
            except Exception as ex: box['err'] = type(ex).__name__
            box['dt'] = time.time() - t
        th = threading.Thread(target=run, daemon=True, name='book-probe')
        th.start()
        return th, box

    def _book_snapshot(self, probe, mark, buy, qty, urgent=False):
        """The probe's result for the fill record: touch price / quantity on the side the close takes, its distance from
        the decision mark in bps (+ = the book was worse than the mark) and how much of the order the touch covered.
        Evidence only - never used by any decision. None without a probe; {'missing': why} when it did not answer."""
        if probe is None: return None
        th, box = probe
        th.join(0 if urgent else self.BOOK_PROBE_WAIT_S)
        b = box.get('b')
        if urgent and th.is_alive(): return dict(missing='safety_deferred')
        if th.is_alive() or not isinstance(b, dict): return dict(missing=box.get('err') or ('timeout' if th.is_alive() else 'bad_answer'))
        bid, ask, bq, aq = (_fnum(b.get(k)) for k in ('bidPrice', 'askPrice', 'bidQty', 'askQty'))
        touch, tq = (ask, aq) if buy else (bid, bq)
        out = dict(bid=bid, ask=ask, bid_qty=bq, ask_qty=aq, ex_ms=b.get('time'), fetch_s=round(box.get('dt') or 0.0, 3))
        m = _fnum(mark)
        if m and touch: out['touch_vs_mark_bps'] = round((touch - m) / m * 1e4 * (1 if buy else -1), 2) + 0.0
        if tq is not None and qty: out['touch_cover'] = round(tq / float(qty), 4)
        return out

    def _market_close(self, lot, qty, why, mark=None, post=None, cid=None):
        """Close qty at market. If Binance's answer is lost (AmbiguousOrder) the lot is marked 'pending' and reconcile()
        decides from the real position whether it filled - so a partial take-profit can never fire twice."""
        self._stop_fired_guard(lot)                                 # every close path, partial ones included
        sym, r = lot['symbol'], self.rules[lot['symbol']]
        qty = self._rd(qty, r['step'])
        if qty <= 0: return 0.0
        px = mark or lot['avg']
        if not self.dry:
            lot['last_order_t'] = t0 = time.time()
            probe = self._book_probe(sym)                                  # TP-SLIP-01: evidence read, in parallel
            try:
                o = (self.trade.close(sym, lot['side'], self._fmt(qty, r['step'])) if cid is None   # RISK-FILL-01: a trim is
                     else self.trade.close(sym, lot['side'], self._fmt(qty, r['step']), cid=cid))     # sent under its write-ahead id
            except AmbiguousOrder as e:
                lot['pending'] = dict(kind='close', qty=qty, px=px, why=why, post=post or {}, t=time.time(), cid=_cid_of(e.tag) or cid)
                self.save_state(); self.err(f'{sym} close unconfirmed ({e}) - waiting for Binance position to confirm'); raise
            except BinanceError as e:                   # CLOCK-1021: a close refused on its timestamp is named as such
                self._clock_alert(f"{why} close {sym}", e); raise
            self._clock_ok('a close was accepted')        # CLOCK-1021 (Codex r1 F2): a close got through again
            got = self._exec_of(o, qty, r['step'])                        # AUD-03: book what Binance executed
            act = self._fill_px(o)                                        # avgPrice, else cumQuote / executedQty
            book = self._book_snapshot(probe, px, lot['side'] == 'SHORT', qty, urgent=why in self.BOOK_PROBE_URGENT)
            ref = (self._fill('exit', sym, lot['side'], lot['side'] == 'SHORT', mark, act, qty, o.get('executedQty'), t0, order=o, cost_lot=lot, reason=why,
                       book=book, **({'outcome': 'unfilled'} if got == 0 else {})) or {}).get('cost_ref')
            if got is None: self._unknown_answer(lot, 'close', qty, px, why, post, o)
            if got <= 0:
                raise UnfilledOrder(f"{sym} {why}: Binance {o.get('status')} - nothing executed, the position is unchanged")
            if got < qty and (post or {}).get('finish'):
                post = {k: v for k, v in post.items() if k != 'finish'}       # a partial full-close finishes nothing
                short = qty - got
            else:
                short = 0.0
            qty, px = got, act or px
        else:
            short, ref = 0.0, None
        try:
            pnl = self._apply_close(lot, qty, px, why, ref=ref)
        except Exception as ex:
            self._after_fill_failed(lot, post, why, ex); raise
        if short > 0 and lot['qty'] > 0:
            raise PartialClose(f"{sym} [{lot['sleeve']}] {why} executed {qty} of {qty + short} - {lot['qty']} kept with its stop, "
                               "the rest is closed on a later pass")
        return pnl

    def _apply_close(self, lot, qty, px, why, ref=None):
        sym, r = lot['symbol'], self.rules[lot['symbol']]
        sd = 1 if lot['side'] == 'LONG' else -1
        pnl = sd * (px - lot['avg']) * qty
        lot['realized'] = lot.get('realized', 0.0) + pnl
        lot.setdefault('fills', []).append([now_utc().isoformat(timespec='seconds'), why, qty, px])
        AC.link_px(lot, ref)                                       # FILL-PNL-01: its exchange price arrives with ref
        lot['fees'] = lot.get('fees', 0.0) + qty * px * FEE_EST
        lot['qty'] = max(0.0, self._rd(lot['qty'] - qty, r['step']))
        self.log_trade(time=now_utc().isoformat(timespec='seconds'), event=why, sleeve=lot['sleeve'], symbol=sym,
                       side=lot['side'], qty=qty, price=px, pnl=round(pnl, 4), equity=round(self.last_eq or 0, 2))
        self._audit_fill(lot)                                      # T05a: cohort / runner events (memory + queue only)
        log.info(f"{why.upper()} {sym} {lot['side']} [{lot['sleeve']}] {qty} @ {px} pnl {pnl:+.2f}")
        return pnl

    def _resolve_pending(self, key, have, expected, tol, dust=0.0):
        """A close/add whose answer was lost: decide from the exchange position whether it filled. Returns True if resolved.
        The position may also carry dust the lots do not own (reconcile tolerates it): a match within that dust counts only
        when the other outcome does not match too - otherwise it keeps waiting and the 5-minute resync decides."""
        l = self.state['lots'][key]; pd_ = l['pending']; age = time.time() - pd_.get('t', 0)
        fr = self._order_result(l['symbol'], pd_.get('cid'), pd_['qty'])
        if fr['state'] == 'final':                                       # AUD-03: Binance's own final answer decides
            got, px = fr['qty'], fr['px'] or pd_['px']
            del l['pending']; self.resolve(f'pending-unknown|{key}', f"{l['symbol']} {pd_['kind']}: order record found")
            if got <= 0:
                log.info(f"{l['symbol']} [{l['sleeve']}] unconfirmed {pd_['kind']} did not execute (order record) - will retry")
                return True
            post = dict(pd_.get('post') or {})
            fin = post.pop('finish', None)
            if got < pd_['qty']: fin = None                              # a partial full-close finishes nothing
            if pd_['kind'] == 'close': self._apply_close(l, got, px, pd_['why'])
            else: self._apply_add(l, got, px, pd_['why'])
            self._px_unmeasured(l, measured=bool(fr['px']))              # FILL-PNL-01: no px = the planned price
            l.update(post)
            if 'dca' in l.get('mgmt', {}) and pd_['kind'] == 'add' and l.get('tp') is not None:
                sd = 1 if l['side'] == 'LONG' else -1
                l['tp'] = l['avg'] + sd * l['mgmt']['dca']['tp_atr'] * l['atr0']
            log.info(f"{l['symbol']} [{l['sleeve']}] unconfirmed {pd_['kind']} confirmed from its order record: {got} of {pd_['qty']} @ {px}")
            if fin or l['qty'] <= 0: self._finish(key, fin or pd_['why'])
            else: self._replace_stop(l)
            return True
        if fr['state'] not in ('nosource', 'notfound'):                  # AUD-03 r1: a KNOWN order is decided only by its record
            # LANE3-F1 r2 (Codex #360): a record that is not final yet ('pending') or cannot be read is not proof that the
            # order did not execute - it stays owned and quarantined; after 5 min the owner is alerted, it is never released
            if age > 300:
                self._quarantine_alert(f'pending-unknown|{key}', l['symbol'], l['side'], l['sleeve'], pd_['kind'], pd_.get('cid'),
                                       age, what=f"order record {fr['state']} on Binance")
            return None                                                  # wait: the position alone could pick the wrong cause
        # LANE3-F1: 'not found' is NOT proof that it never executed (a lookup can trail the matching engine, and Binance
        # documents no time after which an accepted request can no longer execute). A position that shows the fill books
        # it; otherwise the intent stays QUARANTINED (owned, no retry, the lot keeps its stop) until Binance shows the
        # order or the position moves - after 5 min the owner is alerted, it is never released on two negatives alone
        quarantine = fr['state'] == 'notfound'
        # a close of the whole position includes that dust (close_lot), and a position never goes below zero
        target = max(0.0, expected - pd_['qty']) if pd_['kind'] == 'close' else expected + pd_['qty']
        near = lambda d: -tol <= d <= tol                                # whole step multiples: only float noise is tolerated
        near_dust = lambda d: near(d) or 0 < d < dust                   # ... plus dust left on the exchange
        filled = near(have - target) or (near_dust(have - target) and not near_dust(have - expected))
        never = not filled and (near(have - expected) or (near_dust(have - expected) and not near_dust(have - target)))
        if filled:                                                       # it filled
            del l['pending']; self.resolve(f'pending-unknown|{key}', f"{l['symbol']} {pd_['kind']}: filled (position)")
            if pd_['kind'] == 'close':
                self._apply_close(l, pd_['qty'], pd_['px'], pd_['why'])
            else:
                self._apply_add(l, pd_['qty'], pd_['px'], pd_['why'])
            self._px_unmeasured(l)                                       # FILL-PNL-01: the position has no price
            post = dict(pd_.get('post') or {})
            fin = post.pop('finish', None)
            l.update(post)
            if 'dca' in l.get('mgmt', {}) and pd_['kind'] == 'add' and l.get('tp') is not None:
                sd = 1 if l['side'] == 'LONG' else -1
                l['tp'] = l['avg'] + sd * l['mgmt']['dca']['tp_atr'] * l['atr0']
            log.info(f"{l['symbol']} [{l['sleeve']}] unconfirmed {pd_['kind']} confirmed from the position")
            if fin or l['qty'] <= 0: self._finish(key, fin or pd_['why'])
            else: self._replace_stop(l)
            return True
        if quarantine:
            if age > 300: self._quarantine_alert(f'pending-unknown|{key}', l['symbol'], l['side'], l['sleeve'], pd_['kind'], pd_.get('cid'), age)
            return None
        if never and age > 20:                                           # it never filled
            del l['pending']; log.info(f"{l['symbol']} [{l['sleeve']}] unconfirmed {pd_['kind']} did not fill - will retry"); return True
        if age > 300:
            del l['pending']; self.err(f"{l['symbol']} [{l['sleeve']}] could not confirm {pd_['kind']} after 5 min - resyncing to the exchange"); return False
        return None

    @staticmethod
    def _fill_px(o):
        """The average price Binance reports for an order (avgPrice, else cumQuote / executedQty), or None."""
        try:
            px = float((o or {}).get('avgPrice') or 0)
            if px > 0: return px
            q, cq = float((o or {}).get('executedQty') or 0), float((o or {}).get('cumQuote') or 0)
            return cq / q if q > 0 and cq > 0 else None
        except (TypeError, ValueError):
            return None

    def _order_result(self, sym, cid, requested):
        """AUD-03 (Codex r1): THE fill-result boundary for an order known by its client id. Returns
        dict(state, qty, px, status, cid) with state:
          'final'      - Binance's final record: qty = executed (capped at the request; 0 = nothing), px = its average
          'pending'    - the order exists but is not final yet (NEW / PARTIALLY_FILLED)
          'notfound'   - Binance has no such order (never reached it)
          'unreadable' - the lookup failed (timeout, outage, error)
          'nosource'   - no client id, or this exchange adapter cannot read order records (simulations)
        Only 'final' is order truth; callers must not infer an outcome for a known id from anything else."""
        res = dict(state='nosource', qty=None, px=None, status=None, cid=cid)
        getter = getattr(self.trade, 'get_order', None)
        if not cid or self.dry or getter is None: return res
        try:
            o = getter(sym, cid)
        except Exception:
            res['state'] = 'unreadable'; return res
        if not o:
            res['state'] = 'notfound'; return res
        st = str(o.get('status') or '').upper(); res['status'] = st
        if st not in ORDER_FINAL:
            res['state'] = 'pending'; return res
        q = self._exec_of(o, requested, self.rules[sym]['step'])
        if q is None:
            res['state'] = 'pending'; return res
        res.update(state='final', qty=q, px=self._fill_px(o) if q > 0 else None)
        return res

    # ------------------------------------------------------------ RISK-FILL-01 (#179): post-fill risk budget
    RISK_FILL_RETRIES = 1                 # one bounded reconciliation / retry, then residual risk + alert (never a loop)

    def risk_fill_view(self, lot):
        """Audit / UI: the per-fill post-fill checks, 'pending' while a tracked entry is not measured yet, 'unavailable'
        for a lot booked before FILL-PNL-01 (never zero)."""
        if lot.get('risk_fill'): return copy.deepcopy(lot['risk_fill'])
        return 'pending' if AC.tracked(lot) else 'unavailable'

    def _risk_fill_mark(self, lot, rec):
        """An entry / add fill's measured price arrived: decide its post-fill action once (per fill index - each add is
        checked on its own, no once-per-lot latch). Never sends anything; manage() runs a due action. Never raises;
        a failure after the fill is identified fails CLOSED (an 'unmeasured' record, which blocks adds). An 'unmeasured'
        record made for want of a price is decided once more when a recovered price arrives (RISK-FILL-RECOVER-01)."""
        i = None
        try:
            ref = rec.get('cost_ref')
            i = next((i for i, r in lot.get('fill_refs') or () if r == ref), None)
            fills = lot.get('fills') or []
            if not isinstance(i, int) or not 0 <= i < len(fills) or fills[i][1] not in TA.ENTRY_KINDS: return
            rf = lot.setdefault('risk_fill', {})
            meas = (lot.get('px_actual') or {}).get(ref)
            old = rf.get(str(i))
            if old is not None and not (meas is not None and old.get('why') == 'risk_unmeasured' and
                                        old.get('measured_px') is None and not old.get('attempts')): return
            f, sym = fills[i], lot['symbol']
            r = self.rules.get(sym) or {}
            quote, raw = _quote_asset(sym), rec.get('commission_raw')
            fees = None
            if isinstance(raw, list) and raw and not rec.get('commission_missing') and all(x.get('asset') == quote for x in raw):
                fees = sum(float(x.get('amount') or 0) for x in raw)
            # the stop is anchored at the first fill's BOOKED price - its plan is that distance; an add's plan is its
            # decision price (expected), because the stop is not re-anchored for it
            planned_px = f[3] if i == 0 else (_fnum(rec.get('expected')) or f[3])
            # RISK-FILL-RECOVER-01: a late decision is judged against the stop the fill was planned on (the unmeasured
            # record's), never one moved since (breakeven / runner); a lot whose stop moved or that has exited part
            # since keeps the decision as evidence only - a stale trim / unwind is never queued (Cowork 6400354056)
            stop = old['stop'] if old is not None and old.get('stop') is not None else lot.get('stop')
            stale = old is not None and (lot.get('stop') != stop or float(lot.get('qty') or 0) < float(f[2]) - self._qty_tol(r.get('step', 0.0)) or
                                         any(x[1] not in TA.ENTRY_KINDS for x in fills[i + 1:]))
            d = RF.decide(lot['side'], float(f[2]), meas, stop, planned_px, fees, r.get('step', 0.0),
                          r.get('min_qty', 0.0), r.get('min_notional', 0.0), FEE_EST)
            d.update(fill=i, kind=f[1], t=now_utc().isoformat(timespec='seconds'), planned_px=planned_px, measured_px=meas,
                     stop=stop, attempts=0, trimmed=0.0,
                     state={'trim': 'due', 'unwind': 'due', 'unmeasured': 'unmeasured'}.get(d['action'], 'done'))
            if old is not None: d['remeasured'] = old['why']   # decided late, on a recovered price
            if stale:
                d['late_stale'] = True
                if d['state'] == 'due': d['state'] = 'done'
            rf[str(i)] = d
            if d['action'] != 'ok':
                log.warning(f"RISK-FILL {sym} {lot['side']} [{lot['sleeve']}] fill {i}: planned {d['planned']} measured "
                            f"{d['measured']} USDT ({d['ratio']}x) -> {d['action']} ({d['why']})")
        except Exception as e:
            log.warning(f'post-fill risk check failed ({e}) - recorded as unmeasured')
            try:
                if isinstance(i, int): lot.setdefault('risk_fill', {}).setdefault(str(i), dict(
                    fill=i, action='unmeasured', why='risk_check_error', state='unmeasured', attempts=0, trimmed=0.0,
                    t=now_utc().isoformat(timespec='seconds')))
            except Exception: pass

    def _risk_fill_block(self, lot):
        """Reason an add is refused while a tracked entry fill is unmeasured, being trimmed or left over budget."""
        if not AC.tracked(lot): return None
        rf, linked = lot.get('risk_fill') or {}, {i: r for i, r in lot.get('fill_refs') or () if isinstance(i, int)}
        um = set(AC._idx(lot.get('px_unmeasured')))
        miss, have = set(lot.get('px_missing') or ()), set(lot.get('px_actual') or ())
        lost = 'fill_px_lost' in (lot.get('fill_px_partial') or ())
        for i, f in enumerate(lot.get('fills') or ()):
            if f[1] not in TA.ENTRY_KINDS: continue
            if i in um: return 'risk_unmeasured: an entry price was never measured'
            if i not in linked: continue
            st = (rf.get(str(i)) or {}).get('state')
            if st is None:                                   # ruling 5: a MISSING measured fill blocks; one still arriving
                if linked[i] in miss or (lost and linked[i] not in have):    # (seconds) does not - its add is checked alone
                    return 'risk_unmeasured: an entry price was never measured'
                continue
            if st == 'unmeasured': return 'risk_unmeasured: an entry price was never measured'
            if st in ('due', 'sent'): return 'risk_trim in progress'
            if st == 'residual': return 'risk_residual: the post-fill trim is incomplete'
        return None

    def _risk_fill_run(self, key, lot, m):
        """Run the first due post-fill action of this lot. A trim is written ahead (state 'sent', deterministic client
        id, quantity before) and saved BEFORE the order is sent; after a restart or an unanswered send it is settled from
        the lot's own booking or the exchange's order record - never sent blind twice. One bounded retry, then the
        residual risk is recorded and alerted. The stop is resized after the trim fill (stop_dirty), never moved."""
        i, d = next((k, v) for k, v in sorted(lot['risk_fill'].items(), key=lambda kv: int(kv[0]))
                    if (v or {}).get('state') in ('due', 'sent'))
        sym, r = lot['symbol'], self.rules[lot['symbol']]
        if d['attempts'] >= 1 + self.RISK_FILL_RETRIES and d['state'] == 'due':
            d.update(state='residual', residual=RF.residual(lot['side'], lot['qty'], d['measured_px'], lot['stop'], d.get('fee_unit')))
            self.err(f"{sym} [{lot['sleeve']}] post-fill risk {d['action']} incomplete after {d['attempts']} tries - residual "
                     f"risk {d['residual']} USDT kept with its stop; adds blocked", key=f'risk-fill|{key}')
            self.save_state(); return True
        if d['action'] == 'unwind':
            d['attempts'] += 1; d.update(state='done', trimmed=lot['qty']); self.save_state()
            try: self.close_lot(key, 'risk_unwind', m)       # its own unconfirmed-order safety (AUD-02 / AUD-03)
            except Exception:
                if key in self.state['lots']: d['state'] = 'due'; self.save_state()
                raise
            return True
        if d['state'] == 'sent':                             # write-ahead found: settle it, never send blind
            qb = d.get('qty_before')
            shrunk = qb is not None and lot['qty'] < qb - 1e-12
            if shrunk and (not d.get('cid') or self._trim_booked(lot, d)):   # already booked (order record / resync / pending
                return self._risk_fill_done(lot, d, qb)                       # resolve) - tagged as THIS trim when its id is known
            res = self._order_result(sym, d.get('cid'), d.get('send_qty'))
            if shrunk and res['state'] == 'final':
                # LANE3-F1-trim r2: the lot shrank, but not by a booking tagged as this trim (another exit / a resync): only the
                # trim's own final record decides. Executed -> settled (the shrink is never booked a second time here;
                # reconcile owns any remaining position difference); nothing executed -> the shrink was something else
                if res['qty'] > 0: return self._risk_fill_done(lot, d, qb)
                self.resolve(f'risk-trim-unknown|{key}', 'risk trim: order record shows nothing executed')
                d['state'] = 'due'; self.save_state(); return True
            if d.get('cid') and res['state'] in ('pending', 'unreadable', 'notfound'):
                # LANE3-F1-trim (Codex #360 ruling 2): a known trim id that is not final, unreadable or NOT FOUND is not proof
                # that it never executed (a crash can fall between the durable 'sent' write and lot['pending']) - it stays
                # owned: never re-sent under a new id, adds stay blocked, the stop and every exit keep running; the owner is
                # alerted once after 5 min. Only Binance's final record (or the lot's own booking) settles it
                t0 = d.setdefault('sent_t', time.time())     # records written before this field: the first pass that sees them
                self._trim_own(key, lot, d)                  # LANE3-F1-trim r3: owned beyond the lot's lifetime
                if time.time() - t0 > 300: self._trim_quarantine_alert(key, lot, d, res['state'], time.time() - t0)
                return False
            if res['state'] == 'final' and res['qty'] > 0:
                self._apply_close(lot, res['qty'], res['px'] or m, 'risk_trim')
                return self._risk_fill_done(lot, d, qb)
            self.resolve(f'risk-trim-unknown|{key}', 'risk trim: order record shows nothing executed')
            d['state'] = 'due'                               # nothing executed (final record) / no source (simulation): one more send
            if d['attempts'] >= 1 + self.RISK_FILL_RETRIES: return self._risk_fill_run(key, lot, m)
        qty = self._rd(min(d['trim_qty'] - d.get('trimmed', 0.0), lot['qty']), r['step'])
        if qty <= 0: d['state'] = 'done'; self.save_state(); return True
        prev = copy.deepcopy(d)
        d['attempts'] += 1
        cid = f"zbrf{zlib.crc32(f'{key}|{i}|{d['attempts']}'.encode()):08x}"
        d.update(state='sent', cid=cid, send_qty=qty, qty_before=lot['qty'], sent_t=time.time(),
                 fills_n=len(lot.get('fills') or []))
        had = cid in (self.state.get(self.TRIM_OWNED_KEY) or {})
        self._trim_own(key, lot, d)                      # LANE3-F1-trim r3: + lot-independent ownership
        try:
            self._save_wal()                             # LANE3-F1-trim r5 (Codex #367 c6929101714 point 1): DURABLE write-ahead
        except Exception as ex:                          # or no send - rolled back in memory, the trim stays due
            d.clear(); d.update(prev)
            if not had: (self.state.get(self.TRIM_OWNED_KEY) or {}).pop(cid, None)
            self.err(f"{sym} [{lot['sleeve']}] post-fill risk trim not sent - its write-ahead record could not be saved "
                     f"({type(ex).__name__}); retried next pass, the stop stays", key=f'risk-trim-wal|{key}')
            return False
        self.resolve(f'risk-trim-wal|{key}', f'{sym}: risk trim write-ahead saved')
        try:
            self._market_close(lot, qty, 'risk_trim', m, cid=cid)
        except AmbiguousOrder:
            return True                                      # lot['pending']: reconcile decides, 'sent' settles after
        except PartialClose:
            d['trimmed'] = d.get('trimmed', 0.0) + d['qty_before'] - lot['qty']
            d['state'] = 'due'; lot['stop_dirty'] = True; self.save_state(); return True
        except UnfilledOrder:
            d['state'] = 'due'; self.save_state(); return True
        return self._risk_fill_done(lot, d, d['qty_before'])

    @staticmethod
    def _trim_booked(lot, d):
        """LANE3-F1-trim r2: a 'risk_trim' booking on the lot after this trim's write-ahead (records older than fills_n: no)."""
        n = d.get('fills_n')
        return isinstance(n, int) and any(f[1] == 'risk_trim' for f in (lot.get('fills') or [])[n:])

    def _trim_quarantine_alert(self, key, lot, d, state, age):
        """LANE3-F1-trim: one keyed alert (and one push) for a post-fill trim held as unresolved."""
        k = f'risk-trim-unknown|{key}'
        what = 'not found on Binance' if state == 'notfound' else f'order record {state} on Binance'
        if (self.health.get('incidents', {}).get(k) or {}).get('open'):
            self.err(f"{lot['symbol']} [{lot['sleeve']}] risk trim {d.get('cid')}: still {what}", key=k); return
        msg = (f"{lot['symbol']} {lot['side']} [{lot['sleeve']}]: post-fill risk trim (client id {d.get('cid')}, "
               f"{d.get('send_qty')}) {what} for {int(age // 60)} min - held as unresolved: never re-sent while it could still "
               'execute; the stop stays, adds are blocked. Check the order history on Binance')
        self.err(msg, key=k)
        self.notify(f'⚠️ {msg}.')

    def _risk_fill_done(self, lot, d, qty_before):
        self.resolve(f"risk-trim-unknown|{next((k for k, l in self.state['lots'].items() if l is lot), '')}", 'risk trim settled')
        d['trimmed'] = round(d.get('trimmed', 0.0) + max(0.0, (qty_before or lot['qty']) - lot['qty']), 12)
        d['residual'] = RF.residual(lot['side'], lot['qty'], d['measured_px'], lot['stop'], d.get('fee_unit'))
        d['state'] = 'done'
        lot['stop_dirty'] = True                             # protection resized to what is left, after the fill
        log.warning(f"RISK-FILL {lot['symbol']} [{lot['sleeve']}] trimmed {d['trimmed']} -> {lot['qty']} kept, "
                    f"risk {d['residual']} USDT (planned {d['planned']})")
        self.save_state(); return True

    def _record_r(self, lot, net):
        """Kelly R history: one closed trade's net / risk - the measured net (FILL-PNL-02), or a legacy lot's booked one."""
        if lot.get('manual') or not lot.get('risk_usd') or net is None: return
        h = self.state.setdefault('hist', {}).setdefault(lot['sleeve'], [])
        h.append(round(net / lot['risk_usd'], 3)); del h[:-200]

    def kelly_mult(self, sl):
        k = sl.get('kelly')
        h = self.state.get('hist', {}).get(sl['id'], [])
        if not k or len(h) < k.get('min_trades', 20): return 1.0
        h = np.array(h[-k.get('n', 40):]); w, l = h[h > 0], h[h <= 0]
        if not len(w) or not len(l): return k.get('max', 2.0) if len(w) else k.get('min', 0.25)
        p, b = len(w) / len(h), w.mean() / abs(l.mean())
        f = (p * b - (1 - p)) / b
        return float(np.clip(k.get('frac', 0.5) * f / k.get('ref', 0.1) * 2, k.get('min', 0.25), k.get('max', 2.0)))

    def close_lot(self, key, why, mark=None):
        """Market-close first; the protective stop is only cancelled after the close succeeded (a failed close keeps it).
        AUD-02: refused while an earlier order of this lot is unconfirmed (`pending`): if that order filled, closing the
        recorded quantity would take size from a sibling lot or a resting maker fill. The size sent is this lot's own
        quantity; what the exchange holds beyond it is swept along ONLY when it is dust (not tradable on its own) - never
        another slot's resting-maker fill or an untracked position."""
        lot = self.state['lots'][key]
        if lot.get('pending'):
            raise RuntimeError(f"{lot['symbol']} [{lot['sleeve']}] close deferred: an earlier order on this lot is not confirmed yet "
                               "- it is resolved on the next management pass, then the close can be retried")
        qty = lot['qty']
        others = [k for k, l in self.state['lots'].items() if k != key and l['symbol'] == lot['symbol'] and l['side'] == lot['side']]
        if not others and not self.dry:            # last lot on this side: no dust may be left behind
            try: held = self._positions_critical().get((lot['symbol'], lot['side']))
            except Exception: held = None          # unreadable: send this lot's own quantity (only the READ is guarded)
            if held:
                extra = held - qty
                if extra <= 0 or (not self._entry_claims(lot['symbol'], lot['side'])
                                  and F.leaves_dust(extra, mark or lot['avg'], self.rules.get(lot['symbol']))): qty = held
        try:
            self._market_close(lot, qty, why, mark, post={'finish': why})    # raises on failure -> lot and its stop stay as they were
        except PartialClose:
            lot['stop_dirty'] = True                       # AUD-03: the rest stays a lot; its stop is resized to what is left
            try: self._replace_stop(lot)
            except Exception as ex: log.warning(f"{lot['symbol']} stop resize after a partial close failed ({ex}) - retried next pass")
            self.save_state(); raise
        self._finish(key, why)
        self.save_state()

    def _entry_claims(self, sym, side):
        """AUD-02 (Codex r1): a local entry on this coin/side may own exchange size that no lot records yet - a resting maker
        entry (its partial fills become its own lot) or a pending/trailing entry. While one exists, size beyond a closing
        lot is never swept, not even when it is dust."""
        recs = (list((self.state.get('resting_entries') or {}).values()) + list((self.state.get('pending_entries') or {}).values())
                + list((self.state.get('unconfirmed_entries') or {}).values()))
        return any(r.get('symbol') == sym and r.get('side') == side for r in recs if isinstance(r, dict))

    def _partial_zero(self, lot, name, q):
        """AUD-02 / C25 (Codex: option b). True when a PARTIAL take-profit floors to zero tradable quantity (a lot too small
        to split): no order is sent and NOTHING is marked done - tp1 / basket part / ladder level stay open and are
        evaluated again on later passes (e.g. after an add made the lot splittable), so no breakeven move, runner promotion
        or DCA completion is ever triggered by a take-profit that never happened. Reported once per lot and stage.
        The backtester applies the same rule (backtest.run: part_zero)."""
        r = self.rules.get(lot['symbol'])
        if not r or self._rd(q, r['step']) > 0: return False     # no rules (Cowork #27 note): the order path decides, never a KeyError
        seen = lot.setdefault('zero_partials', [])
        if name not in seen:
            seen.append(name)
            log.info(f"{lot['symbol']} [{lot['sleeve']}] {name} reached but {lot['qty']} cannot be split (part floors to 0) - "
                     "nothing sent, nothing marked done; checked again on later passes")
        return True

    def _finish(self, key, why):
        """Lot fully closed: write a trade-history record and forget the lot."""
        lot = self.state['lots'].pop(key, None)
        if not lot: return
        self.resolve(f'stop-missing|{key}', f"{lot['symbol']} {lot['side']} [{lot['sleeve']}]: trade closed ({why}) - stop check ended")
        if why != 'stop': self._cancel_or_park(lot['symbol'], lot.get('stop_id'))   # no stale stop may survive its lot
        if lot.get('tp_id') and why != TP_EXIT:            # resting TP: cancelled on every other close (a failed cancel is
            self._cancel_or_park(lot['symbol'], lot['tp_id'])   # parked and retried - it never blocks the close)
        sd = 1 if lot['side'] == 'LONG' else -1
        closes = [f for f in lot.get('fills', []) if f[1] not in TA.ENTRY_KINDS]      # entry_fallback is an entry
        cq = sum(f[2] for f in closes) or 1e-12
        exit_avg = sum(f[2] * f[3] for f in closes) / cq if closes else lot['avg']
        gross = lot.get('realized', 0.0); fees = lot.get('fees', 0.0); net = gross - fees
        opened = datetime.fromisoformat(lot['opened']); closed = now_utc()
        rec = dict(id=key, sleeve=lot['sleeve'], book=lot.get('book'),
                   strategy_key=lot.get('key_strategy'), strategy=(next((x['name'] for x in self.S['SLEEVES'] if x['id'] == lot['sleeve']), None)
                   or ('Manual' if lot.get('manual') else lot.get('key_strategy'))), symbol=lot['symbol'], side=lot['side'], tf=lot.get('tf'),
                   opened=lot['opened'], closed=closed.isoformat(timespec='seconds'), hours=round((closed - opened).total_seconds() / 3600, 1),
                   entry=lot.get('entry0', lot['e0']), avg_entry=lot['avg'], exit=exit_avg, qty_max=lot.get('qty_max', lot['q0']),
                   notional=round(lot.get('qty_max', lot['q0']) * lot['e0'], 2), risk_usd=lot.get('risk_usd'),
                   pnl_gross=round(gross, 4), fees=round(fees, 4), pnl=round(net, 4),
                   r=round(net / lot['risk_usd'], 2) if lot.get('risk_usd') else None,
                   roi_capital=round(net / lot['eq_at_entry'] * 100, 3) if lot.get('eq_at_entry') else None,
                   move_pct=round(sd * (exit_avg - lot.get('entry0', lot['e0'])) / lot.get('entry0', lot['e0']) * 100, 2), exit_reason=why,
                   adds=lot.get('adds', 0), dca=lot.get('dca', 0), tp1=lot.get('tp1', False), manual=lot.get('manual', False),
                   fills=lot.get('fills', []))
        try:                                             # FEE-ASSET-01: actual costs beside the estimate (never replace it)
            for k in AC.COST_FIELDS:                     # records still queued find this row through cost_refs
                if k in lot: rec[k] = copy.deepcopy(lot[k])
            if rec.get('cost_refs') or lot.get('fills'):
                rec['fills_booked'] = len(lot.get('fills') or []); self._cost_final('row', rec)
        except Exception as e: log.warning(f'actual costs not carried to history ({e})')
        if lot.get('cohort_id'): rec['cohort_id'] = lot['cohort_id']     # RUN-PACK-01: carried, never re-derived
        rec['risk_fill'] = self.risk_fill_view(lot)                      # RISK-FILL-01: planned vs measured, action
        try: self._candidate_pending_note(rec)                           # FACTORY-CAND-02: survives history eviction
        except Exception as e:                                           # cannot tell: indexed anyway (fail closed)
            log.warning(f'candidate pending status unreadable ({e}) - indexed as pending')
            if rec.get('sleeve') in CANDIDATE_SLOTS and isinstance(self.state.get(CANDIDATE_PENDING_KEY, {}), dict):
                self.state.setdefault(CANDIDATE_PENDING_KEY, {})[rec['id']] = dict(
                    sleeve=rec['sleeve'], symbol=rec.get('symbol'), closed=rec.get('closed'))
        self.history.append(rec); self.history = self.history[-3000:]
        if rec.get('cohort_id') and self._cohort_ok() and rec['cohort_id'] == self.state['cohort']['id']:
            self._cohort_row(rec)                                  # RUN-PACK-01 evidence copy (never read by trading)
        self._save_aux('history', self.history)
        self._measured_close(key, rec, lot, why)          # FILL-PNL-02: audit / R / ML label / notice on the measured net

    MEASURED_WAIT_MAX = 500

    ML_AUDIT_KEYS = ('metrics', 'coverage', 'target_touch_t', 'target', 'observations')

    def _measured_close(self, key, rec, lot, why):
        """FILL-PNL-02: the trade audit, R history, ML label and close notice carry the MEASURED result. A row whose fill
        prices / fees are not measured yet waits (state['measured_wait'] with a copy of the closed lot, survives restarts)
        and is completed by _measured_followup when the row is revised; it is announced as pending - never with its booked
        figure presented as actual."""
        if rec.get('sleeve') == FC.SLOT: self._f01_extract('trade', lambda: FC.trade_record(rec))   # FACTORY-F01-IMPL-01
        w = dict(key=key, sleeve=lot['sleeve'], manual=bool(lot.get('manual')), risk_usd=lot.get('risk_usd'), why=why,
                 hours=rec.get('hours'))
        if isinstance(lot.get('ml_decision_id'), str):             # ML-SHADOW-01: the only key the hook adds (ON only)
            w['ml'] = dict(ml_decision_id=lot['ml_decision_id'])
            try:                                                    # ML-PAIR-01: the management the lot closed under
                import ml_shadow.pairs as MLP
                w['ml']['mgmt_close_hash'] = MLP.chash(lot.get('mgmt') or {})
            except Exception: pass                                  # noqa: BLE001 - missing = excluded, never inherited
        v = AC.row_view(rec)
        if v['status'] == 'pending':
            w['audit_lot'] = {k: copy.deepcopy(v_) for k, v_ in lot.items() if k != 'ml_decision_id'}   # #178 canary:
                                                                    # the audit is written once, when measured (ML id: w['ml'])
            mw = self.state.setdefault('measured_wait', {})
            mw[rec['id']] = w
            for k in list(mw)[:-self.MEASURED_WAIT_MAX]:
                mw.pop(k, None); log.warning(f'measured close {k}: waited too long among {self.MEASURED_WAIT_MAX} - its R / ML label are dropped')
            self.notify(f"⏳ CLOSED {lot['side']} {lot['symbol']} [{lot['sleeve']}] {why} · PnL pending exchange fill prices · {rec['hours']}h")
            return
        w['audit_lot'] = lot
        self._measured_done(rec, w, v, 'CLOSED')

    def _close_audit(self, rec, lot, v):
        """T05a close record from the row's ONE settled net (#178 canary, Codex 6342665810): net_pnl, R, giveback, metrics,
        flags and every counterfactual vs_actual use the measured / acknowledged net (a legacy row: its booked net). The
        lot is fully closed here, so its quantity is 0 for the cohort ledger. Observe only; None when not recorded."""
        try:
            if v['status'] in ('measured', 'acknowledged'): net = AC.measured(rec)['net']
            else: net = float(lot.get('realized') or 0.0) - float(lot.get('fees') or 0.0)    # legacy: its booked net
            au = TA.close_record(dict(lot, qty=0.0), net, fee_rate=FEE_EST, path=TA.recorded_path(lot))
            if not au: return None
            au.update(kind='trade_audit', id=rec['id'], exit_reason=rec.get('exit_reason'), closed=rec['closed'], t=rec['closed'],
                      net_basis=v['status'], pnl_booked=rec.get('pnl'))
            if lot.get('fill_refs'):                     # FILL-PNL-01: the correction already inside net_pnl
                au.update(pnl_fill_adj=rec.get('pnl_fill_adj', lot.get('pnl_fill_adj')), fill_px_partial=False)
            self._audit_emit(au)
            if au.get('net_basis') in ('measured', 'acknowledged'):
                vars(self).setdefault('_audit_rev', {})[rec['id']] = net
            return au
        except Exception as e:
            log.warning(f'trade audit not recorded ({e})'); return None

    def _measured_done(self, rec, w, v, word):
        lot = w.pop('audit_lot', None)
        au = self._close_audit(rec, lot, v) if lot else None       # a wait from an older build: its audit was written then
        self._record_r(w, v['pnl'])
        if w.get('ml'):                                             # observe only, never raises
            aud = {k: (au or {}).get(k) for k in self.ML_AUDIT_KEYS} if au else w['ml'].get('audit') or {}
            self._ml_label(w['key'], dict(rec, pnl=v['pnl'], r=v['r']), w['ml'], aud)
        tag = {'measured': '', 'acknowledged': ' (operator-acknowledged)'}.get(v['status'], ' (booked)')
        self.notify(f"{'✅' if (v['pnl'] or 0) > 0 else '❌'} {word} {rec['side']} {rec['symbol']} [{w['sleeve']}] {w['why']} · "
                    f"PnL {v['pnl']:+.2f} USDT{tag}" + (f" ({v['r']}R)" if v['r'] is not None else '') + f" · {w['hours']}h")

    def pending_ack(self):
        """Read-only: closes holding capital because a fill price can never be measured (no P&L figure is listed)."""
        out = []
        for h in self.history:
            v = AC.row_view(h)
            if v['status'] == 'pending' and AC.tracked(h):
                out.append(dict(id=h.get('id'), symbol=h.get('symbol'), side=h.get('side'), closed=h.get('closed'),
                                book=h.get('book'), why=v['why'], acknowledgeable=not (set(v['why']) - AC.ACK_REASONS)))
        return out[-100:]

    def ack_unmeasured(self, row_id, net, note=''):
        """FILL-PNL-02 (Codex 6332263574): the ONLY release of a capital hold on a close that can never be measured. The
        operator states the close's actual net (from the exchange's own records) and an evidence note; the settlement is
        written INTO the row (AC.acknowledge), revised in the evidence store and saved - every consumer reads that one row.
        PAPER only; the booked figure is never used. -> (ok, message, status)."""
        if self.live: return False, 'refused: acknowledgements are PAPER-only', None
        with self.lock:
            row = next((h for h in reversed(self.history) if h.get('id') == row_id), None)
            if row is None: return False, f'no closed trade {row_id}', None
            ok, msg = AC.acknowledge(row, net, note, now_utc().isoformat(timespec='seconds'))
            if not ok: return False, f'{row_id}: {msg}', AC.row_view(row)['status']
            log.warning(f"capital hold: {row.get('symbol')} close {row_id} {msg} by the operator "
                        f"(unmeasured: {', '.join(row['px_ack']['why'])}; note: {row['px_ack']['note']})")
            self._row_changed(row)                       # cost_rev + evidence revision + the waiting R / label / notice
            self._save_aux('history', self.history)
            self.save_state()
            return True, f'{row_id} {msg}', AC.row_view(row)['status']

    def _measured_followup(self, row):
        """A revised row whose close was waiting for its measured result: finish the R / ML label / notice once."""
        try:
            w = (self.state.get('measured_wait') or {}).get(row.get('id'))
            if not w: return
            v = AC.row_view(row)
            if v['status'] == 'pending': return
            self.state['measured_wait'].pop(row['id'], None)
            if row.get('sleeve') == FC.SLOT: self._f01_extract('trade', lambda: FC.trade_record(row))   # FACTORY-F01-IMPL-01
            self._measured_done(row, w, v, 'MEASURED')
        except Exception as e: log.warning(f'measured close follow-up failed ({e})')

    # ------------------------------------------------------------ ML-SHADOW-01 hooks (observation only)
    # The lot -> decision link lives in the lot record itself (lot['ml_decision_id'], survives restarts with state.json).
    # Lots opened while ML_SHADOW was off carry no id and never get a label. Pending decisions (resting maker / armed
    # trailing entry) are linked when they fill; if they are cancelled or expire nothing more is written (stay unlabeled).
    ML_DIR, ML_MAX_BYTES, ML_MAX_FILES = 'ml_shadow', 2_000_000, 5

    def ml_paths(self):
        d = os.path.join(self.dir, self.ML_DIR)
        return dict(dir=d, decisions=os.path.join(d, 'decisions.jsonl'), labels=os.path.join(d, 'labels.jsonl'))

    def _ml_health(self):
        return self.health.setdefault('ml_shadow', dict(decisions=0, labels=0, errors=0, dropped=0, missing_decision=0,
                                                        refused_skipped=0, write_errors=0, lost=0,
                                                        blocked_prior_writer=0, reconciled=0))

    def _ml_ledgers(self):
        with self.__dict__.setdefault('_ml_led_lock', threading.Lock()):     # the writer thread and readers share them
            led = self.__dict__.get('_ml_led')
            if led is None:
                import ml_shadow as MLS
                p = self.ml_paths()
                led = self._ml_led = (MLS.JsonlLedger(p['decisions'], self.ML_MAX_BYTES, self.ML_MAX_FILES),
                                      MLS.JsonlLedger(p['labels'], self.ML_MAX_BYTES, self.ML_MAX_FILES))
            return led

    def _ml_pairs(self):
        """ML-PAIR-01: the durable labelable-decision store + append-only pairs ledger (opened on the writer thread)."""
        import ml_shadow.pairs as MLP
        return MLP.PairStore(self.dir, self._ml_health())

    def _ml_writer(self):
        """#104: the one background writer of this engine's ML ledgers (created on first use; no file I/O here)."""
        w = self.__dict__.get('_ml_w')
        if w is None:
            from ml_shadow import writer as MLW
            w = self._ml_w = MLW.register(MLW.LedgerWriter(self._ml_ledgers, self._ml_health(),
                                                           key=os.path.normcase(os.path.realpath(self.ml_paths()['dir'])),
                                                           open_pairs=self._ml_pairs))
        return w

    def ml_close(self, timeout=2.0):
        """Flush (bounded) and stop this engine's ML writer before another engine takes over the same data folder.
        Rows that could not be written are counted as lost. True when no writer thread remains."""
        w = self.__dict__.get('_ml_w')
        if w is None: return True
        from ml_shadow import writer as MLW
        return MLW.unregister(w) and w.close(timeout)

    def ml_flush(self, timeout=2.0):
        """Wait (bounded) for queued ML rows to reach disk. True when nothing is left queued."""
        w = self.__dict__.get('_ml_w')
        return True if w is None else w.flush(timeout)

    def _ml_link(self, lot, plan):
        """#104: set lot['ml_decision_id'] BEFORE the open path's own save_state(), so the lot and its link land in the
        same atomic state write (a crash after that save can no longer leave the trade unlabelled). A direct entry
        (opened inside the cycle that is about to record it as 'taken') is always linked; a filled pending entry is
        linked unless its decision is known to be absent. The id stays on the lot even if its row is later dropped
        (Codex 6254070622); such a close is refused at the label stage and counted as missing_decision - never
        reconstructed or relinked."""
        try:
            if self.S.get('ML_SHADOW') is not True or plan.get('manual') or not plan.get('sl'): return
            import ml_shadow as MLS
            sl, t = plan['sl'], (plan.get('sg') or {}).get('time')
            if not t: return
            did = MLS.decision_id(sl['id'], sl.get('key'), plan['sym'], plan['side'], sl.get('tf'), t)
            direct = self.__dict__.get('_ml_direct') == (sl['id'], plan['sym'], plan['side'], str(t))
            if direct or self._ml_writer().known(did) is not False:
                lot['ml_decision_id'] = did
                self._ml_mgmt(did, lot, sl)
        except Exception:                                   # noqa: BLE001
            try: self._ml_health()['errors'] += 1
            except Exception: pass

    def _ml_mgmt(self, did, lot, sl):
        """ML-PAIR-01 (contract section 1.7): the lot's effective management as the engine will apply it, recorded once
        beside the durable decision when the lot opens. Observation only: reads the lot / registry / settings, writes
        nothing to them, never raises."""
        try:
            import ml_shadow.pairs as MLP
            key = sl.get('key')
            ov = (self.S.get('ROTATION_MGMT_OVERLAY') or {}).get(key)
            applied = isinstance(ov, dict) and bool(ov) and (sl.get('mgmt') or None) == ov
            snap = MLP.mgmt_snapshot(did, copy.deepcopy(lot.get('mgmt') or {}), (S.STRATEGIES.get(key) or {}).get('mgmt'),
                                     overlay_id=key if applied else None, overlay=ov if applied else None, tf=lot.get('tf'))
            self._ml_writer().submit('mgmt', snap)
        except Exception:                                   # noqa: BLE001
            try: self._ml_health()['errors'] += 1
            except Exception: pass

    def _ml_context(self, sl, sym, sg, frames):
        """MLDATA-01: the cross-sectional decision context (ml_shadow.context) for this candidate - funding settled at or
        before the decision candle close, the 42-bar return rank and the EMA50 breadth across this cycle's frames, and the
        open lots of other coins whose 30-bar return correlation is >= 0.7. Each piece None when unavailable. Never raises."""
        try:
            from ml_shadow import context as MLC
            rows = None
            try:
                import shadow_funding as SF
                rows = SF.read_funding(self.dir, sym)
            except Exception:                               # noqa: BLE001 - no series: funding stays None
                rows = None
            others = [l['symbol'] for l in self.state['lots'].values()]
            return MLC.decision_context(sym, sg['time'], TF_SEC.get(sl.get('tf')), frames, rows, others)   # unknown tf: funding None
        except Exception:                                   # noqa: BLE001
            return {}

    def _ml_coverage(self, row):
        """MLDATA-01: per-feature coverage counters [present, total] in health['ml_shadow']['coverage']."""
        try:
            cov = self._ml_health().setdefault('coverage', {})
            for k, v in (row.get('features') or {}).items():
                c = cov.setdefault(k, [0, 0]); c[1] += 1
                if v is not None: c[0] += 1
        except Exception:                                   # noqa: BLE001
            pass

    def _ml_decision(self, sl, sym, side, sg, frames, status, reason, exposure=None, lot_key=None):
        """ML-SHADOW-01 decision hook: ONE ledger row per candidate signal (status taken | skipped | pending + the existing
        reason), after the engine has decided. Writes only under <data>/ml_shadow (plus the decision id on a lot it just
        opened), returns nothing, swallows every exception (counted in health['ml_shadow']). Off unless S['ML_SHADOW'] is
        True. Nothing in the trading code reads what it writes."""
        try:
            if self.S.get('ML_SHADOW') is not True: return
            import ml_shadow as MLS
            df = (frames or {}).get(sym)
            ctx = {'exposure_count': exposure}
            btc = (frames or {}).get('BTCUSDT')
            if btc is not None and sym != 'BTCUSDT': ctx['btc_df'] = btc
            ctx.update(self._ml_context(sl, sym, sg, frames))     # MLDATA-01: funding / rank / breadth / corr_count, causal
            kw = dict(df=df, i=len(df) - 1, ctx=ctx) if df is not None and len(df) else dict(features={'features': {}})
            rg = None
            try:
                r = self.rotation_status()
                if r.get('on'): rg = f"{r['index'] + 1}/{r['groups']}"
            except Exception: pass
            row = MLS.build_decision_record(sleeve=sl['id'], strategy=sl.get('key'), family=_bfam(sl.get('key')), symbol=sym,
                                            side=side, tf=sl.get('tf'), candle_time=sg['time'], taken=status == 'taken',
                                            status=status, reason=scrub(str(reason or '')), rotation_group=rg,
                                            trade_id=lot_key, **kw)
            self._ml_coverage(row)
            self._ml_writer().submit('decision', row)        # #104: O(1) hand-off; the disk write is off the cycle lock
        except Exception:                                   # noqa: BLE001 - an observer never alters trading
            try: self._ml_health()['errors'] += 1
            except Exception: pass

    def _ml_label(self, key, rec, lot, audit=None):
        """ML-SHADOW-01 close hook: one label (realized R / pnl / exit reason) for a lot carrying an ml_decision_id.
        Never raises, never changes the trade record."""
        try:
            if self.S.get('ML_SHADOW') is not True: return
            did = (lot or {}).get('ml_decision_id')
            if not isinstance(did, str): return
            import ml_shadow as MLS
            m = (audit or {}).get('metrics') or {}
            mfe, mae = m.get('mfe') or {}, m.get('mae') or {}
            full = (audit or {}).get('coverage') == 'full'
            touched = (audit or {}).get('target_touch_t')
            target_known = full and (audit or {}).get('target') is not None and int((audit or {}).get('observations') or 0) > 0
            row = MLS.build_label_record(decision_id=did, net_r=rec.get('r'), net_pnl=rec.get('pnl'),
                                         exit_reason=rec.get('exit_reason'), mfe_r=mfe.get('r') if full else None,
                                         mae_r=mae.get('r') if full else None,
                                         target_before_stop=(bool(touched) if target_known else None), trade_id=key,
                                         closed_at=rec.get('closed'))
            close = None
            try:                                             # ML-PAIR-01: what pairing needs from the measured close
                import ml_shadow.pairs as MLP
                close = dict(cost=MLP.cost_inputs(rec, AC.row_view(rec), AC.measured(rec)),
                             mgmt_close_hash=(lot or {}).get('mgmt_close_hash'))
            except Exception:                                # noqa: BLE001 - no inputs: no pair, the label still goes
                self._ml_health()['errors'] += 1
            self._ml_writer().submit('label', row, close)    # #104: the writer checks the decision ledger, then appends
        except Exception:                                   # noqa: BLE001
            try: self._ml_health()['errors'] += 1
            except Exception: pass

    # ------------------------------------------------------------ TRUE-BOOK-02: strategy shadow observer (observe only)
    STRAT_SHADOW_DIR = 'strategy_shadow'
    SHADOW_Q_MAX = 5000

    def _shadow_health(self):
        h = self.health.setdefault('strategy_shadow', dict(signals=0, bars=0, cycles=0, errors=0, dropped=0))
        h.setdefault('pre_cohort', 0)
        return h

    def _shadow_in_cohort(self, decision_time):
        """Only admit evidence whose decision close belongs to the active cohort.

        A restart commonly evaluates the last already-closed candle before the first fresh candle arrives.  That candle
        predates a newly-created cohort and therefore is neither a missed observation nor usable evidence for it.
        Missing/late observations *after* the boundary still flow through the normal fail-closed path.
        """
        start = (self.state.get('cohort') or {}).get('started_utc')
        if not start: return True                           # compatibility with old/source-created cohort records
        try:
            t0 = pd.Timestamp(start)
            t0 = t0.tz_localize('UTC') if t0.tzinfo is None else t0.tz_convert('UTC')
            return pd.Timestamp(decision_time) >= t0
        except Exception:                                  # a damaged boundary must not silently discard evidence
            self._shadow_err()
            return True

    def _shadow_err(self):
        """Count an observer failure and withhold this cycle's watermark (the next one then shows a missed-cycle gap)."""
        try:
            self._shadow_health()['errors'] += 1
            self._shadow_failed = True
        except Exception: pass

    def _shadow_book(self):
        """The cohort's strategy_shadow.ShadowBook under <data>/strategy_shadow, or None. PAPER only and off unless
        S['STRATEGY_SHADOW'] is True. It receives plain values; nothing in the trading code reads what it returns or
        writes. May raise - every caller is exception-contained."""
        if getattr(self, 'live', True) is not False or self.S.get('STRATEGY_SHADOW') is not True: return None
        cid = (self.state.get('cohort') or {}).get('id')
        if not cid: return None
        sb = getattr(self, '_sshadow', None)
        if sb is None or sb.cohort_id != str(cid):
            import strategy_shadow as SSH
            name = re.sub(r'[^A-Za-z0-9_.-]', '_', str(cid)) + '.jsonl'
            sb = self._sshadow = SSH.ShadowBook(os.path.join(self.dir, self.STRAT_SHADOW_DIR, name), str(cid),
                                                dict(SSH.MODEL_V1, fee_rate=FEE_EST, adverse_slippage_bps=TA.EXEC_SLIP_BPS))
        return sb

    @staticmethod
    def _shadow_close_t(t, tf):
        x = pd.Timestamp(t)
        x = x.tz_localize('UTC') if x.tzinfo is None else x.tz_convert('UTC')
        return x + pd.Timedelta(seconds=TF_SEC.get(tf, 14400))

    def _shadow_funding_feed(self, shadow):
        """New rows of the collected TESTNET funding timeline (shadow_funding.py, its own thread and folder) for every symbol
        the shadow has held, handed to the observer here on the engine thread - the ledger keeps one writer. Never account
        income, never mainnet. A row without a usable rate / mark makes the exposed episodes INCOMPLETE in the ledger."""
        import shadow_funding as SF
        cur = self.__dict__.setdefault('_shadow_fcur', {})
        seen = self.__dict__.setdefault('_shadow_fmtime', {})
        syms = sorted({x['symbol'] for x in shadow.snapshot()['episodes'].values() if x.get('qty_hist')})
        for sym in syms:
            cad = SF.cadence_s(self.dir, sym)
            if cad is not None:
                try: shadow.on_cadence(symbol=sym, interval_s=cad, source='testnet fundingInfo')
                except Exception: self._shadow_err()        # noqa: BLE001 - schedule unknown -> funding_cadence_unknown
            try: mt = os.path.getmtime(SF.series_file(self.dir, sym))
            except OSError: continue                        # nothing collected yet: exposure stays funding_unread
            if seen.get(sym) == mt: continue                # unchanged since the last complete feed
            ok = True
            for t, rate, mk in SF.read_funding(self.dir, sym, cur.get(sym)):
                try:
                    shadow.on_funding(symbol=sym, at=datetime.fromtimestamp(t / 1000, timezone.utc).isoformat(), rate=rate, mark=mk)
                except Exception:                           # noqa: BLE001 - not advanced: retried on the next bar
                    self._shadow_err(); ok = False; break
                cur[sym] = t
            if ok: seen[sym] = mt                           # Cowork F2: only a COMPLETE feed marks the file as read

    def _shadow_bar(self, tf, frames, sigs):
        """Feed the just-closed candle of every symbol of this timeframe (+ the exit signals per instance) to the observer."""
        try:
            shadow = self._shadow_book()
            if shadow is None: return
            try: self._shadow_funding_feed(shadow)
            except Exception: self._shadow_err()           # noqa: BLE001 - funding feed failure: the bar still goes in
            import strategy_shadow as SSH
            bars = {}
            for s, d in (frames or {}).items():
                if d is None or not len(d): continue
                r = d.iloc[-1]
                tc = self._shadow_close_t(r.t, tf)
                if not self._shadow_in_cohort(tc): continue
                bars[s] = dict(time=tc.isoformat(), o=float(r.o), h=float(r.h), l=float(r.l),
                               c=float(r.c), atr=float(r.atr) if 'atr' in d else None, source='closed_kline')
            if not bars:
                self._shadow_health()['pre_cohort'] += 1
                return
            exits = {}
            for sl in self.S['SLEEVES']:
                if sl.get('tf') != tf or sl.get('key') not in S.STRATEGIES: continue
                iid = SSH.identity(sl)[0]
                for s in bars:
                    x = (sigs or {}).get(f"{sl['id']}|{s}")
                    if x and (x.get('lx') or x.get('sx')): exits.setdefault(iid, {})[s] = dict(lx=bool(x['lx']), sx=bool(x['sx']))
            shadow.on_bar(tf=tf, bars=bars, signals=exits)
            self._shadow_health()['bars'] += 1
        except Exception:                                   # noqa: BLE001 - an observer never alters trading
            self._shadow_err()

    def _shadow_signal(self, sl, sym, side, sg, status, reason):
        """Write the candidate ahead (every status, after the engine decided), then queue it: it is handed over with the
        first mark observed at or after the decision close (_shadow_flush) - never an earlier price, never a later candle
        open. A candidate lost from the queue (restart, overflow) stays visible as unresolved in the ledger."""
        try:
            shadow = self._shadow_book()
            if shadow is None: return
            q = self.__dict__.setdefault('_shadow_q', [])
            tc = self._shadow_close_t(sg['time'], sl['tf'])
            if not self._shadow_in_cohort(tc):
                self._shadow_health()['pre_cohort'] += 1
                return
            it = dict(slot=copy.deepcopy(sl), symbol=sym, side=side, t_close=tc.timestamp(), tf=sl['tf'], fails=0,
                      signal=dict(time=tc.isoformat(), close=float(sg['close']), atr=float(sg['atr']), le=bool(sg.get('le')),
                                  se=bool(sg.get('se')), lx=bool(sg.get('lx')), sx=bool(sg.get('sx'))),
                      live_decision=dict(status=status, reason=scrub(str(reason or ''))),
                      rule=dict((self.rules.get(sym) or {}).items()) or None)
            shadow.on_candidate(slot=it['slot'], symbol=sym, side=side, signal=it['signal'], live_decision=it['live_decision'],
                                rule=it['rule'])
            if len(q) >= self.SHADOW_Q_MAX:
                self._shadow_health()['dropped'] += 1; return
            q.append(it)
            self._shadow_flush()
        except Exception:                                   # noqa: BLE001
            self._shadow_err()

    def _shadow_flush(self):
        """Hand queued candidates to the observer with the first mark observed at/after their decision close; one with no
        such mark within strategy_shadow.MAX_REF_LAG_S goes over with mark=None (an explicit INCOMPLETE episode)."""
        try:
            q = self.__dict__.get('_shadow_q')
            if not q: return
            shadow = self._shadow_book()
            if shadow is None: q.clear(); return
            import strategy_shadow as SSH
            mt = self.marks_t or 0.0
            for it in list(q):
                px = (self.marks or {}).get(it['symbol'])
                if px and mt >= it['t_close']:
                    mark = dict(time=datetime.fromtimestamp(mt, timezone.utc).isoformat(), price=float(px), source='premiumIndex')
                elif time.time() - it['t_close'] > SSH.ref_lag_s(it['tf']):
                    mark = None
                else:
                    continue
                try:
                    shadow.on_signal(slot=it['slot'], symbol=it['symbol'], side=it['side'], signal=it['signal'], mark=mark,
                                     live_decision=it['live_decision'], rule=it['rule'])
                except Exception:                           # noqa: BLE001 - one bad item never blocks the queue
                    self._shadow_err()
                    it['fails'] += 1
                    if it['fails'] >= 3:
                        q.remove(it); self._shadow_health()['dropped'] += 1        # stays unresolved in the ledger
                    continue
                q.remove(it)
                self._shadow_health()['signals'] += 1
        except Exception:                                   # noqa: BLE001
            self._shadow_err()

    def _shadow_cycle(self, tf, frames):
        """Cycle watermark: every instance of this timeframe was evaluated on this decision close."""
        try:
            shadow = self._shadow_book()
            if shadow is None or not frames: return
            import strategy_shadow as SSH
            tc = max(self._shadow_close_t(d.t.iloc[-1], tf) for d in frames.values() if d is not None and len(d))
            if not self._shadow_in_cohort(tc):
                self._shadow_health()['pre_cohort'] += 1
                return
            ids = sorted({SSH.identity(sl)[0] for sl in self.S['SLEEVES'] if sl.get('tf') == tf and sl.get('key') in S.STRATEGIES})
            if self.__dict__.pop('_shadow_failed', False): return     # an observer failure this cycle: no watermark
            shadow.complete_cycle(cycle_id=f'{tf}|{tc.isoformat()}', tf=tf, decision_time=tc.isoformat(), instance_ids=ids)
            self._shadow_health()['cycles'] += 1
        except Exception:                                   # noqa: BLE001
            self._shadow_err()

    def miss(self, sl, sym, side, sg, reason, kind=None):
        """Record a signal that was not taken (kind None) or a risk-rule warning on a trade that WAS taken (kind 'warning')."""
        k = (sl['id'], sym, sg['time'], kind)
        if any((m['sleeve'], m['symbol'], m['candle'], m.get('kind')) == k for m in self.missed[-200:]): return
        reason = scrub(str(reason))                               # AUD-05 r2: exchange error texts can carry signed URLs
        rec = dict(candle=sg['time'], logged=now_utc().isoformat(timespec='seconds'), sleeve=sl['id'], strategy=sl.get('name', sl['id']),
                   symbol=sym, side=side, price=sg['close'], reason=reason)
        if kind: rec['kind'] = kind
        try: rec.update(TA.reason_info(reason))                   # T05a funnel: stage/code(/detail), the text is unchanged
        except Exception: pass                                   # audit never raises into a trading path
        try: self._audit_emit(TA.funnel_event(rec['logged'], sl['id'], sym, side, sg['time'], 'warning' if kind == 'warning' else
                                              (kind or 'not_taken'), reason, self._sig_raw.get(f"{sl['id']}|{sym}")))
        except Exception: pass
        if not kind: self._audit_missed_short(sl['id'], sym, side, sg['time'], 'not_taken', self._sig_raw.get(f"{sl['id']}|{sym}"), reason)
        if not kind and sl.get('id') == FC.SLOT: self._f01_decision(sym, sg, 'not_taken', reason, rec['logged'])   # FACTORY-F01-IMPL-01
        self.missed.append(rec)
        self.missed = self.missed[-600:]
        self._save_aux('missed', self.missed)

    def _add_qty(self, lot, q, px, why, post=None, cid=None):
        r = self.rules[lot['symbol']]
        d = F.size_check(q, q, px, r)                    # BT02: the shared check (floor to the step, minQty, minNotional)
        if not d['ok']: return False
        q, ref = d['qty'], None
        if not self.dry:
            if self._tier_block(lot['symbol'], q * px, px): return False     # MAXQTY-01: Binance -2027, nothing sent
            pb = self.persist_block()
            if pb: raise RuntimeError(f"{lot['symbol']} {why} not sent: {pb}")
            sb = self.new_risk_fence(lot['symbol'])              # CAPS-01 r11 / LANE3-F1: final-dispatch recheck (adds
            if sb: raise RuntimeError(f"{lot['symbol']} {why} not sent: {sb}")   # only - exits never pass here)
            # AUD-05 r2 write-ahead: the add is recorded durably as this lot's pending order (with its client id) BEFORE it
            # is sent; a crash / lost answer after the send is settled from its order record (_resolve_pending)
            cid = cid or new_cid()
            lot['pending'] = dict(kind='add', qty=q, px=px, why=why, post=post or {}, t=time.time(), cid=cid)
            try:
                self._save_wal()
            except Exception as ex:
                lot.pop('pending', None)
                raise RuntimeError(f"{lot['symbol']} {why} not sent - its write-ahead record could not be saved "
                                   f"({type(ex).__name__})") from None
            lot['last_order_t'] = t0 = time.time()
            try:
                o = self._send(self.trade.open, lot['symbol'], lot['side'], self._fmt(q, r['step']), cid=cid)
            except AmbiguousOrder as e:
                lot['pending'] = dict(kind='add', qty=q, px=px, why=why, post=post or {}, t=time.time(), cid=_cid_of(e.tag) or cid)
                self.save_state(); self.err(f"{lot['symbol']} {why} unconfirmed ({e}) - waiting for Binance position to confirm"); raise
            except Exception:
                lot.pop('pending', None); self.save_state(); raise          # refused by Binance: nothing executed
            lot.pop('pending', None)
            got = self._exec_of(o, q, r['step'])                          # AUD-03: book what Binance executed
            if got is None: self._unknown_answer(lot, 'add', q, px, why, post, o)
            if got <= 0:
                self._fill(why if why in self.FILL_KINDS else 'pyramid_add', lot['symbol'], lot['side'], lot['side'] == 'LONG',
                           px, None, q, o.get('executedQty'), t0, reason=why, outcome='unfilled')
                raise UnfilledOrder(f"{lot['symbol']} {why}: Binance {o.get('status')} - nothing executed, the lot is unchanged")
            q = got
            act = self._fill_px(o)                                        # avgPrice, else cumQuote / executedQty
            self._last_order = dict(rec=self._fill(why if why in self.FILL_KINDS else 'pyramid_add', lot['symbol'], lot['side'], lot['side'] == 'LONG',
                                    px, act, q, o.get('executedQty'), t0, order=o, cost_lot=lot, reason=why,
                                    fallback_order=(why == 'entry_fallback') or None))
            px, ref = act or px, (self._last_order.get('rec') or {}).get('cost_ref')
        try:
            self._apply_add(lot, q, px, why, ref=ref)
        except Exception as ex:
            self._after_fill_failed(lot, post, why, ex); raise
        return True

    def _apply_add(self, lot, q, px, why, fee=None, ref=None):
        r = self.rules[lot['symbol']]
        lot['avg'] = (lot['avg'] * lot['qty'] + px * q) / (lot['qty'] + q)
        lot['qty'] = self._rd(lot['qty'] + q, r['step'])
        lot['qty_max'] = max(lot.get('qty_max', 0), lot['qty'])
        lot.setdefault('fills', []).append([now_utc().isoformat(timespec='seconds'), why, q, px])
        AC.link_px(lot, ref)                                       # FILL-PNL-01
        lot['fees'] = lot.get('fees', 0.0) + q * px * (FEE_EST if fee is None else fee)
        self.log_trade(time=now_utc().isoformat(timespec='seconds'), event=why, sleeve=lot['sleeve'], symbol=lot['symbol'],
                       side=lot['side'], qty=q, price=px, stop=lot['stop'], equity=round(self.last_eq or 0, 2))
        self._audit_fill(lot)                                      # T05a: cohort event (memory + queue only)
        log.info(f"{why.upper()} {lot['symbol']} {lot['side']} [{lot['sleeve']}] +{q} @ {px} (avg {lot['avg']:.6g})")

    # ------------------------------------------------------------ fast loop: soft management on mark price
    TRIM_OWNED_KEY = 'trim_owned'

    def _trim_own(self, key, lot, d):
        """LANE3-F1-trim r3 (Codex #367 c6927872389): account-level, lot-independent ownership of a sent trim's client id,
        written with its write-ahead. It outlives the lot: a trim whose lot closed while its record was still unknown stays
        owned (alerted, reconciled by its id, new risk on that coin refused) until its final record."""
        cid = d.get('cid')
        if not cid: return
        self.state.setdefault(self.TRIM_OWNED_KEY, {}).setdefault(cid, dict(
            cid=cid, symbol=lot['symbol'], side=lot['side'], lot=key, sleeve=lot.get('sleeve'), send_qty=d.get('send_qty'),
            sent_t=d.get('sent_t') or time.time()))

    @staticmethod
    def _trim_owner_ok(cid, o):
        """LANE3-F1-trim r5: a complete ownership record (the same rule validate_state applies at load)."""
        try: _validate_trim_owned(cid, o); return True
        except SchemaError: return False

    def _trim_owned_sweep(self):
        """LANE3-F1-trim r3: every manage pass. A trim still 'sent' on a live lot is registered (older records included); one
        its lot settled is dropped; one whose lot is GONE is reconciled by its own id - only its final record ends it (an
        execution after the lot closed is alerted for owner review, never booked into a lot that no longer exists)."""
        own = self.state.get(self.TRIM_OWNED_KEY)
        lots = self.state.get('lots') or {}
        for k, l in lots.items():
            for d in (l.get('risk_fill') or {}).values():
                if (d or {}).get('state') == 'sent' and d.get('cid') and d['cid'] not in (own or {}):
                    self._trim_own(k, l, d); own = self.state[self.TRIM_OWNED_KEY]
        if not own: return
        changed = False
        for cid, o in list(own.items()):
            if not self._trim_owner_ok(cid, o):
                # LANE3-F1-trim r5 (point 2): an incomplete owner (e.g. no quantity) is unknown, never settled and never
                # allowed to crash management - it stays a fence (trim_orphan_block) and is alerted once
                bk = f'risk-trim-bad|{cid}'
                if not (self.health.get('incidents', {}).get(bk) or {}).get('open'):
                    msg = (f'risk trim ownership record {str(cid)[:40]} is incomplete - kept as unresolved (no new entry or add '
                           'on its coin, or on any coin if the coin is unreadable); check the order history on Binance')
                    self.err(msg, key=bk); self.notify(f'⚠️ {msg}.')
                continue
            lot = lots.get(o.get('lot'))
            if lot is not None:
                if not any((d or {}).get('state') == 'sent' and d.get('cid') == cid for d in (lot.get('risk_fill') or {}).values()):
                    own.pop(cid, None); changed = True               # settled on its lot (booked / final record / re-sent)
                continue
            sym, ak = o['symbol'], f"risk-trim-unknown|{o.get('lot')}"
            # integration (adversarial ADV-1): a coin whose exchange rules are not loaded (e.g. a TradFi coin after a restart
            # with TradFi off) cannot be read safely - kept owned and alerted as unreadable, never a crash of manage()
            res = (self._order_result(sym, cid, o.get('send_qty')) if sym in self.rules
                   else dict(state='unreadable', qty=0.0, px=None))
            if res['state'] in ('final', 'nosource'):
                own.pop(cid, None); changed = True
                if res['state'] == 'final' and (res['qty'] or 0) > 0:
                    msg = (f"{sym} {o['side']}: post-fill risk trim {cid} of a CLOSED trade executed {res['qty']:g} after its "
                           'trade closed - not booked (no trade left to book it to); check the position on Binance (a '
                           'difference is reported as untracked)')
                    self.err(msg, key=f'risk-trim-late|{cid}'); self.notify(f'⚠️ {msg}.')
                if not any(x.get('lot') == o.get('lot') for x in own.values()):
                    self.resolve(ak, f"{sym}: risk trim {cid} of a closed trade settled by its order record")
                continue
            what = 'not found on Binance' if res['state'] == 'notfound' else f"order record {res['state']} on Binance"
            if (self.health.get('incidents', {}).get(ak) or {}).get('open'):
                self.err(f"{sym} {o['side']} risk trim {cid} (trade closed): still {what}", key=ak)
            else:
                msg = (f"{sym} {o['side']} [{o.get('sleeve')}]: its trade closed while post-fill risk trim {cid} "
                       f"({o.get('send_qty')}) was {what} - still owned: never re-sent, no new entry or add on {sym} until "
                       'its order record is final; exits and stops keep running. Check the order history on Binance')
                self.err(msg, key=ak); self.notify(f'⚠️ {msg}.')
        if changed: self.save_state()

    def trim_orphan_block(self, sym):
        """LANE3-F1-trim r3: entry / add / grid block while a trim of a CLOSED trade on this coin is still unresolved (a
        reduce order that may still execute could act on a new position). Routed through stop_missing_block (entries, adds,
        grid; exits never consult it); per coin like the stop gate, so both sides wait."""
        lots = self.state.get('lots') or {}
        for cid, o in (self.state.get(self.TRIM_OWNED_KEY) or {}).items():
            if not self._trim_owner_ok(cid, o):                     # LANE3-F1-trim r5: incomplete -> fence (its coin, or
                o_sym = o.get('symbol') if isinstance(o, dict) else None    # every coin when the coin is unreadable)
                if not isinstance(o_sym, str) or o_sym == sym:
                    return f'a risk trim ownership record ({str(cid)[:40]}) is incomplete - not resolved'
                continue
            if o.get('symbol') == sym and o.get('lot') not in lots:
                return f'a risk trim ({cid}) of a closed {sym} trade is not resolved on Binance yet'
        return None

    def _tpq_release(self, l):
        for f in ('tp_cid', 'tp_acid'):
            if l.get(f): (self.state.get('tp_quarantine') or {}).pop(l[f], None)
        self.save_state()

    TPQ_ALGO_NONE = ('CANCELED', 'CANCELLED', 'EXPIRED', 'REJECTED')       # algo TP ended without triggering
    TPQ_ALGO_RAN = ('TRIGGERED', 'FINISHED')                              # algo TP triggered: its order ran

    def _tpq_tol(self, sym):
        r_ = self.rules.get(sym)
        return self._qty_tol(r_['step']) if r_ else 1e-9

    def tp_quarantine_block(self, sym):
        """LANE3-F1-TP r3: entry / add block while a held take-profit of a CLOSED trade on this coin may still be live on
        Binance (a reduce-only order that could act on a new position). None = not blocked."""
        lots = self.state.get('lots') or {}
        for q in (self.state.get('tp_quarantine') or {}).values():
            if q.get('symbol') == sym and q.get('lot') not in lots:
                return (f"a take-profit ({q.get('cid') or q.get('acid')}) of a closed {q.get('side')} trade on {sym} is not "
                        'proven gone on Binance - no new risk on this coin until its order record settles it')
        return None

    def _tp_quarantine_pass(self):
        """LANE3-F1-TP r3 (Codex #368 case 2): a held TP whose lot closed stays owned until Binance's record of THAT order
        is terminal - a cancel answer or a negative lookup is never proof. A live one is cancelled (and re-read); an
        executed one is reported (reconcile owns the position); an unreadable / not-found one is kept and alerted."""
        q = self.state.get('tp_quarantine') or {}
        if not q or self.dry: return
        lots = self.state.get('lots') or {}
        for qk, rec in list(q.items()):
            lot = lots.get(rec.get('lot'))
            if lot is not None and qk in (lot.get('tp_cid'), lot.get('tp_acid')):          # its lot still decides
                if not lot.get('tp_held'): lot['tp_held'] = True; self.save_state()      # r4: contradiction -> held
                continue
            sym, tag, ik = rec['symbol'], rec['tag'], f"tp-unknown|{rec.get('lot')}"
            done, ran, live = False, False, False
            try:
                if tag.startswith(('o:', 'c:')) and rec.get('cid') and callable(getattr(self.trade, 'get_order', None)):
                    pr = self._tp_parse(self.trade.get_order(sym, rec['cid']), rec['cid'], rec.get('qty'), self._tpq_tol(sym))
                    if pr['state'] == 'ok' and pr['final']: done, ran = True, pr['exec'] > 0
                    elif pr['state'] == 'ok': live = True
                elif tag.startswith(('a:', 'ac:')) and rec.get('acid') and callable(getattr(self.trade, 'stop_status', None)):
                    st_ = self.trade.stop_status(sym, f"ac:{rec['acid']}")
                    if st_ in self.TPQ_ALGO_NONE: done = True
                    elif st_ in self.TPQ_ALGO_RAN:
                        # LANE3-F1-TP r4: a triggered algo parent is not a terminal child - follow actualOrderId (stop_fill)
                        # and require the CHILD's final, valid record; otherwise the claim stays
                        fn = getattr(self.trade, 'stop_fill', None)
                        child = fn(sym, f"ac:{rec['acid']}") if callable(fn) else None
                        pr = self._tp_parse(child, None, rec.get('qty'), self._tpq_tol(sym)) if child else dict(state='unknown')
                        if pr['state'] == 'ok' and pr['final']: done, ran = True, pr['exec'] > 0
                    elif st_: live = True
            except Exception as ex:
                log.info(f'{sym} held take-profit {qk}: record unreadable ({type(ex).__name__}) - kept')
            if done:
                q.pop(qk, None); self.save_state()
                if ran:
                    self.err(f"{sym} {rec['side']}: take-profit {qk} of a closed trade EXECUTED on Binance - reconcile checks "
                             'the position', key=f'tp-ran|{qk}')
                    self.notify(f"⚠️ {sym} {rec['side']}: a take-profit of a closed trade executed on Binance - check the position.")
                self.resolve(ik, f'{sym}: take-profit of the closed trade settled by its order record')
                continue
            if live:
                try: self.trade.cancel(sym, tag)              # its fate is read again next pass (never assumed)
                except Exception as ex: log.info(f'{sym} held take-profit {qk}: cancel failed ({type(ex).__name__}) - retried')
            self.err(f"{sym} {rec['side']}: take-profit {qk} of a closed trade not proven gone on Binance - kept owned, "
                     'no new risk on this coin until its order record settles it', key=ik)

    def manage(self, marks):
        with self.lock:
            self.marks, self.marks_t = dict(marks), time.time()
            self._shadow_flush()                               # TRUE-BOOK-02: queued candidates take this post-close mark
            self._trim_owned_sweep()                           # LANE3-F1-trim r3: trim ownership outlives its lot
            self._tp_quarantine_pass()                     # LANE3-F1-TP r3: a held TP stays owned beyond its lot
            changed = False
            if self.state.get('orphans') and not self.dry:          # stale stops whose cancel failed earlier
                keep = []
                for sym, tag in self.state['orphans']:
                    try: self.trade.cancel(sym, tag)
                    except Exception: keep.append([sym, tag])
                changed = len(keep) != len(self.state['orphans']); self.state['orphans'] = keep
            if self.state.get('resting_entries'):                  # maker entry orders working on the book
                for rk in list(self.state['resting_entries']):
                    try: changed = self._maker_poll(rk, marks) or changed
                    except Exception as e: self.err(f'maker entry {rk}: {e}')
            try:                                   # drop lots whose exchange stop already filled before touching anything
                n0 = len(self.state['lots'])
                self.reconcile(self.last_eq or 0)
                changed = changed or len(self.state['lots']) != n0
            except Exception as e:
                if self._exchange_down(e):                         # T05b: one incident, plain words; nothing guessed
                    self._manage_failed(EXCHANGE_DOWN, key='exchange-down')
                else:
                    self._manage_failed(f'reconcile: {e}')
                return
            self._after_confirmed()
            changed = self._verify_stage() or changed               # AUD-04: its own stage, budgeted; never blocks the rest
            ok = True
            if self.state.get('pending_entries'):
                try: changed = self._trail_entries(marks) or changed
                except Exception as e: ok = False; self.err(f'trailing entries: {e}')
            if self.risk_rules_cfg()['btc_breaker']['mode'] == 'enforce':
                try: self._breaker()                              # trips the pause (and the optional tighten) without waiting for a signal
                except Exception as e: log.debug(f'breaker: {e}')
            aud = self._audit_ctx()                                # T05a: T05b outage state -> missing samples
            for key in list(self.state['lots']):
                lot = self.state['lots'].get(key)
                if not lot: continue
                m = marks.get(lot['symbol'])
                if not m: continue
                sd = 1 if lot['side'] == 'LONG' else -1
                g = lot['mgmt']
                tick = self.rules[lot['symbol']]['tick'] if lot['symbol'] in self.rules else 1e-8
                ge = lambda lvl: sd * (m - lvl) >= 0           # price at/through a favourable level
                if lot.get('pending'): continue                # waiting for the exchange to confirm an unanswered order
                if lot.get('stop_gone') and lot['stop_gone'][0] == lot.get('stop_id'): continue   # its stop fired: reconcile books it
                if lot.get('restored_from_bak') and lot.get('restored_mismatch'): continue   # AUD-05 r1: stale copy - owner review
                try:                                           # T05a: excursions, path, state, online policies (observe only)
                    t_ = now_utc().isoformat(timespec='seconds')   # memory only: NO save_state / disk / network here; the
                    rs = getattr(self, '_audit_restored', set())    # tracking state rides on the normal save cadence and a
                    TA.observe(lot, m, t_, FEE_EST, restored=key in rs, missing=aud[0], down_last=aud[1])
                    if isinstance(lot.get('ex'), dict): rs.discard(key)   # only once observe() really started tracking
                    self._audit_emit(TA.checkpoint(lot, key, t_))  # bounded checkpoint event goes to the writer queue
                except Exception: pass                         # audit never raises into a trading path
                if any((v or {}).get('state') in ('due', 'sent') for v in (lot.get('risk_fill') or {}).values()):
                    try: changed = self._risk_fill_run(key, lot, m) or changed     # RISK-FILL-01: post-fill risk action
                    except Exception as e:
                        self.err(f"{lot['symbol']} [{lot['sleeve']}] post-fill risk action failed ({type(e).__name__}: "
                                 f"{str(e)[:120]}) - retried next pass, its stop stays", key=f'risk-fill|{key}')
                    if key not in self.state['lots']: continue
                failed = []                                    # AUD-02: stages of this lot that failed this pass
                try:
                    if lot.get('force_close'):                 # a stop update found price already through the stop
                        self.close_lot(key, 'stop_crossed', m); changed = True; continue
                    if lot.get('restored_from_bak') and not lot.get('stop_id') and lot['symbol'] not in self._stopv_last:
                        pass                                   # AUD-05 r1: Binance may hold its stop - the verifier reads (and
                    elif lot.get('stop_dirty') or not lot.get('stop_id'):   # adopts) first; protection missing -> retry
                        if self._replace_stop(lot): changed = True; log.info(f"{lot['symbol']} [{lot['sleeve']}] stop restored")
                    if 'dca' in g and lot.get('levels'):
                        with self._stage(key, lot, 'safety_order', failed, add=True):
                            while (lot['dca'] < len(lot['levels']) and sd * (lot['levels'][lot['dca']] - m) >= 0
                                   and not self._add_cooling(lot)):
                                q = lot['q0'] * lot['w'][lot['dca']] * (self._breaker_add_mult(lot) or 1.0)   # 0 -> the gate blocks it
                                if self._add_gate(lot, q, m, 'safety_order') or not self._add_qty(lot, q, m, 'safety_order', post={'dca': lot['dca'] + 1}): break
                                lot['dca'] += 1
                                lot['tp'] = lot['avg'] + sd * g['dca']['tp_atr'] * lot['atr0']
                                self._replace_stop(lot); changed = True
                    if 'dca' in g and lot.get('levels'):
                      with self._stage(key, lot, 'basket_tp', failed):
                        if lot.get('tp') is not None and ge(lot['tp']):
                              run = g.get('runner')
                              if run and run.get('dca_frac', 1) < 1:      # runner: bank part, keep the rest at breakeven
                                if not self._partial_zero(lot, 'basket_tp_part', lot['qty'] * run['dca_frac']):   # C25
                                    self._market_close(lot, lot['qty'] * run['dca_frac'], 'basket_tp_part', m,
                                                       post={'tp': None, 'tp1': True, 'dca': len(lot['levels']), 'e0': lot['avg']})
                                    if lot['qty'] <= 0: self._finish(key, 'basket_tp'); changed = True; continue
                                    lot['tp'] = None; lot['tp1'] = True; lot['dca'] = len(lot['levels'])
                                    lot['e0'] = lot['avg']; changed = True
                                    be = lot['avg'] * (1 + sd * BE_BUF)
                                    if sd * (be - lot['stop']) > 0 and sd * (m - be) > 0: self._replace_stop(lot, be)
                                    else: self._replace_stop(lot)
                                    lot['R'] = max(lot['R'], abs(lot['avg'] - lot['stop']))
                              else:
                                  self.close_lot(key, 'basket_tp', m); changed = True; continue
                    if key not in self.state['lots']: continue   # AUD-02: finished by a stage (or its recovery)
                    if 'pyramid' in g and lot['adds'] < g['pyramid']['n'] and ge(lot['next_add']) and not self._add_cooling(lot):
                      with self._stage(key, lot, 'pyramid_add', failed, add=True):
                        if not self._add_gate(lot, lot['q0'] * g['pyramid']['frac'], m, 'pyramid_add'):
                            if self._add_qty(lot, lot['q0'] * g['pyramid']['frac'], m, 'pyramid_add',
                                             post={'adds': lot['adds'] + 1, 'next_add': lot['next_add'] + sd * g['pyramid']['step_r'] * lot['R']}):
                                lot['adds'] += 1; lot['next_add'] += sd * g['pyramid']['step_r'] * lot['R']
                                self._replace_stop(lot); changed = True
                    if key not in self.state['lots']: continue   # AUD-02: finished by a stage (or its recovery)
                    if (g.get('tp1_r') and not lot['tp1'] and ge(lot['e0'] + sd * g['tp1_r'] * lot['R'])
                            and not self._partial_zero(lot, 'take_profit_1', lot['qty'] * g.get('tp1_frac', 0.5))):   # C25
                      with self._stage(key, lot, 'take_profit_1', failed):
                        self._market_close(lot, lot['qty'] * g.get('tp1_frac', 0.5), 'take_profit_1', m, post={'tp1': True})
                        lot['tp1'] = True; changed = True
                        if lot['qty'] <= 0: self._finish(key, 'take_profit_1'); continue
                        self._replace_stop(lot)
                    if key not in self.state['lots']: continue   # AUD-02: finished by a stage (or its recovery)
                    tps = S.norm_tps(g.get('tps'))
                    if tps:                                    # take-profit ladder: each level fires once (fraction of the full size)
                      with self._stage(key, lot, 'take_profit_ladder', failed):
                          done, fired = list(lot.get('tps_done', [])), False
                          rr = self.rules.get(lot['symbol'], dict(min_qty=0, min_notional=0))
                          for k_, (r_, f_) in enumerate(tps):
                              if k_ in done: continue
                              if not ge(lot['e0'] + sd * r_ * lot['R']): break
                              q = min(lot['qty'], lot.get('qty_max', lot['q0']) * f_)
                              rest = lot['qty'] - q
                              if F.leaves_dust(rest, m, rr): q = lot['qty']   # never leave dust (shared with the backtest)
                              if self._partial_zero(lot, 'take_profit_ladder', q): break   # C25: the level stays open
                              done.append(k_)
                              self._market_close(lot, q, 'take_profit_ladder', m, post={'tps_done': list(done)})
                              lot['tps_done'] = list(done); fired = changed = True
                              if lot['qty'] <= 0: break
                          if lot['qty'] <= 0: self._finish(key, 'take_profit_ladder'); continue
                          if fired: self._replace_stop(lot)
                    if (g.get('tp_r') and not g.get('runner') and not g.get('ttp') and ge(lot['e0'] + sd * g['tp_r'] * lot['R'])
                            and not lot.get('tp_id')):         # a resting exchange TP owns this exit while it is placed
                      with self._stage(key, lot, 'take_profit', failed):
                          self.close_lot(key, 'take_profit', m); changed = True; continue
                    if key not in self.state['lots']: continue   # AUD-02: finished by a stage (or its recovery)
                    lot['best'] = max(lot['best'], m) if sd == 1 else min(lot['best'], m)
                    # every stop tightening goes through one place: the best candidate that is still on the losing side of price
                    cands = []
                    if g.get('be_r') and sd * (lot['best'] - (lot['e0'] + sd * g['be_r'] * lot['R'])) >= 0:
                        cands.append(lot['avg'])
                    if g.get('trail_atr'):
                        cands.append(lot['best'] - sd * g['trail_atr'] * lot['atr_now'])
                    pg = None if PROT.prot_conflicts(g) else g.get('prot')   # refused by settings; never half-apply it
                    lvl = PROT.prot_level(pg, sd, lot['e0'], lot['avg'], lot['R'], lot['best'], lot.get('atr_now'),
                                       FEE_EST, PROT.PROT_SLIP)
                    if lvl is not None: cands.append(PROT.prot_round(lvl, sd, tick))   # C-BRKPROT-v1 (default OFF): = backtest.run
                    ttp = g.get('ttp')
                    if ttp and lot['R'] > 0 and sd * (lot['best'] - lot['e0']) / lot['R'] >= ttp.get('at_r', 2.0):
                        cands.append(lot['best'] * (1 - sd * ttp.get('dev_pct', 3.0) / 100))   # trailing take-profit
                    run = g.get('runner')
                    if run and lot['R'] > 0:                       # ratchet: breakeven, then lock profit behind the best R reached
                        bestR = sd * (lot['best'] - lot['e0']) / lot['R']
                        if bestR >= run.get('be_r', 2.0): cands.append(lot['avg'] * (1 + sd * BE_BUF))
                        lock = math.floor(bestR / run.get('step_r', 99)) * run.get('step_r', 99) - run.get('gap_r', 99)
                        if run.get('giveback') and bestR >= run.get('gb_from', 4.0): lock = max(lock, bestR * (1 - run['giveback']))
                        if lock > 0: cands.append(lot['e0'] + sd * lock * lot['R'])
                    if cands:
                        tgt = max(cands) if sd == 1 else min(cands)
                        trails = g.get('trail_atr') or (pg or {}).get('trail_atr')
                        min_step = (0.1 if trails and not run else 0.05) * lot.get('atr_now', lot['R'])
                        if sd * (tgt - lot['stop']) > max(min_step, tick):
                            if sd * (m - tgt) <= 0:                # price already back through the level the stop should be at
                                log.info(f"{lot['symbol']} [{lot['sleeve']}] price {m} already through protective level {tgt:.6g} - closing")
                                self.close_lot(key, 'stop_crossed', m); changed = True; continue
                            if lot.get('stop_miss_why') == 'owner_check':   # AUD-04: the owner must check this coin's
                                pass                                        # stop on Binance - no automatic second stop
                            elif self._replace_stop(lot, tgt):
                                changed = True
                                if run: log.info(f"RUNNER {lot['symbol']} [{lot['sleeve']}] stop raised to {lot['stop']}")
                except Exception as e:
                    ok = False; self.err(f'manage {key}: {e}')
                if failed: ok = False                          # AUD-02: a failed stage is still a failed pass (alerting)
            try: changed = self.grids.on_marks(marks) or changed
            except Exception as e: ok = False; self.err(f'grid: {e}')
            if ok:
                self.health['last_manage_ok'] = now_utc().isoformat(timespec='seconds'); self.health['manage_fail_streak'] = 0
                self.health['alerted'] = False
            else:
                self._manage_failed('see errors')
            if changed: self.save_state()

    def _after_confirmed(self):
        """T05b: positions were just re-read and reconciled. On the first success after an outage, close the incident with
        one recovery entry (the reconcile that just ran IS the recovery reconcile; nothing older is acted on)."""
        h = getattr(self.trade, '__dict__', {}).get('_health')
        if h is not None and h.state == 'outage': return    # T05b final: a later read in this pass re-opened it - not recovered
        if self.health.get('incidents', {}).get('exchange-down', {}).get('open') or (h is not None and h.recovered):
            waiting = self._stops_reconfirmed()
            if waiting is None: return                           # protective orders not readable yet: stays open, next pass
            note = 'Binance answering again - positions re-read and reconciled, stops re-confirmed'
            if waiting: note += f' ({waiting} lot(s) still waiting for a stop - being placed)'
            self.resolve('exchange-down', note)
            if h is not None: h.recovered = False

    def _stops_reconfirmed(self):
        """T05b (canary finding): recovery is only declared once the protective orders were re-read too, not just the
        positions. Reads open orders once per held symbol. Any read failure -> None (nothing changed, retried next pass;
        a non-transient failure gets its own open-orders|SYM incident). A recorded stop id that is not among the open
        orders is reported (keyed stop-unseen, closed when seen again); nothing is changed and no order is sent here: the
        normal reconcile decides fills vs resize from the position size. Returns the number of lots that have no
        confirmed stop yet (being placed by manage), so the recovery line never over-claims."""
        held = [l for l in self.state['lots'].values() if not l.get('pending')]
        waiting = sum(1 for l in held if not l.get('stop_id') or l.get('stop_dirty'))
        if self.dry: return waiting
        lots = [l for l in held if l.get('stop_id')]
        for sym in sorted({l['symbol'] for l in lots}):
            try: tags = self.trade.open_stop_tags(sym)
            except Exception as ex:
                if not self._exchange_down(ex):
                    self.err(f'open orders {sym}: {ex} - nothing changed, re-checked next pass', key=f'open-orders|{sym}')
                return None
            self.health.setdefault('confirmed', {}).setdefault('stops', {})[sym] = now_utc().isoformat(timespec='seconds')
            self.resolve(f'open-orders|{sym}', f'open orders {sym} readable again')
            self._stops_seen(sym, tags, push=True)                      # AUD-04: confirmed now; no second read this pass
            for l in lots:
                if l['symbol'] != sym: continue
                key = f"stop-unseen|{sym}|{l['side']}"
                if l['stop_id'] not in tags:
                    self._stopv_due(sym, 0.0)                           # AUD-04: the verifier checks (and repairs) it now
                    self.err(f"{sym} {l['side']}: stop {l['stop_id']} not seen among Binance open orders after the outage - "
                             'check this position\'s protection (nothing was changed)', key=key)
                else:
                    self.resolve(key, f"{sym} {l['side']}: stop seen among open orders again")
        return waiting

    # ------------------------------------------------------------ AUD-04: routine verification + repair of protective stops
    @staticmethod
    def _fast(fn, *a, **k):
        """Call an exchange read with retry=False when it takes that parameter: the verifier holds the engine lock, so one
        attempt and never a backoff / Retry-After sleep; a failure is 'unknown'. Keyword arguments the callable does not
        take (a test fake, an older client) are dropped."""
        try: ps = inspect.signature(fn).parameters
        except (TypeError, ValueError): ps = {}
        var = any(x.kind == x.VAR_KEYWORD for x in ps.values())
        kw = {n: v for n, v in k.items() if var or n in ps}
        if var or 'retry' in ps: kw['retry'] = False
        return fn(*a, **kw)

    def _stops_seen(self, sym, tags, push=False, short=None):
        """Positive evidence from ANY successful open-order read of `sym` (verifier, reconcile, T05b recovery): every lot
        whose recorded stop is listed is confirmed now (miss state cleared, its stop-missing incident closed).
        push=True (the T05b recovery read): when every lot's stop there is listed, the routine verification of the coin
        moves a full period on - the same symbol is not read twice in one pass.
        short (LANE3-F2): lot keys whose recorded stop IS listed but whose detailed row does not protect the lot (wrong
        side / type / trigger, or not enough quantity) - listed is not confirmed: those lots are never refreshed here.
        short=None (a tag-only read: reconcile, T05b recovery) cannot judge coverage, so it never overrides the detailed
        verifier's last verdict: a lot flagged stop_short stays unconfirmed until a detailed read or a new stop clears it."""
        now = self.clock(); self._stopv_last[sym] = now
        for k, l in self.state['lots'].items():
            if l['symbol'] != sym or not l.get('stop_id') or l['stop_id'] not in tags: continue
            if (k in short) if short is not None else l.get('stop_short'): continue
            l.pop('stop_short', None)
            l['stop_confirmed_t'] = now
            self.resolve(f'stop-short|{k}', f"{sym} {l['side']} [{l['sleeve']}]: protective stop {l['stop_id']} covers the lot")
            if l.get('stop_miss') or l.get('stop_miss_why'):
                l['stop_miss'] = 0; l.pop('stop_miss_t', None); l.pop('stop_miss_why', None); l.pop('stop_foreign', None)
            self.resolve(f'stop-missing|{k}', f"{sym} {l['side']} [{l['sleeve']}]: protective stop {l['stop_id']} seen on Binance")
        grp_all = [l for l in self.state['lots'].values() if l['symbol'] == sym and not l.get('pending')]
        for side in {l['side'] for l in grp_all}:                  # T05b's post-outage report too, once every stop is listed
            grp = [l for l in grp_all if l['side'] == side]
            if grp and all(l.get('stop_id') in tags for l in grp):
                self.resolve(f'stop-unseen|{sym}|{side}', f'{sym} {side}: stop seen among open orders again')
        if push and grp_all and all(l.get('stop_id') in tags and not l.get('stop_dirty') for l in grp_all):
            self._stopv[sym] = max(self._stopv.get(sym, -1e18), now + self._stopv_period(sym))

    def _stop_rows(self, sym):
        """Open orders of one symbol for the verifier -> (rows, strict). Detailed rows when the client offers them, else
        tag-only rows. While a lot on the coin holds an ALGO stop, an 'algo endpoint unsupported' answer raises (unknown),
        never 'no algo stops'. strict=True: the classic AND the algo listing were both read, so a recorded stop that is
        absent is really not open; the tag-only fallback cannot prove that for algo stops (strict=False)."""
        fn = getattr(self.trade, 'open_stop_orders', None)
        algo = any(l['symbol'] == sym and str(l.get('stop_id') or '').startswith(('a:', 'ac:')) for l in self.state['lots'].values())
        if callable(fn): return list(self._fast(fn, sym, strict_algo=algo)), True
        return [dict(tag=t) for t in self._fast(self.trade.open_stop_tags, sym)], False

    def _stop_lookup(self, sym, tag):
        """Direct status of one stop by id ('o:'/'a:'), or None = unknown (no lookup available, not found, read failed)."""
        fn = getattr(self.trade, 'stop_status', None)
        if not callable(fn): return None
        self.stopv_stats['lookups'] += 1
        try: return self._fast(fn, sym, tag)
        except Exception as ex:
            log.info(f'stop status {sym} {tag} unknown ({ex})'); return None

    def _positions_fast(self):
        """Positions right before a stop restore: critical (never skipped by the circuit), one attempt (no sleep)."""
        return self._fast(self.trade.positions, critical=True)

    def stop_missing_block(self, sym):
        """Entry / add block text while a lot on this coin has a recorded stop the verifier did not find on Binance; the
        text follows the most severe lot state: owner_check > restoring > checking. None = not blocked.
        CAPS-01 + LANE3-F1 integration: the gates that reach it (entry_block / add_block are pinned) get EVERY same-coin
        new-risk fence through it - it is the shared _new_risk_block."""
        return self._new_risk_block(sym)

    def _new_risk_block(self, sym):
        """CAPS-01 + LANE3-F1 integration (Codex #365 / #367 / #368): THE same-coin new-risk fence - the first reason, in
        this order, why no risk may be added on `sym` (entries, adds, grid orders, maker placement; both sides):
          1. a recorded stop not found on Binance (owner_check > restoring > checking)        AUD-04
          1b. a listed stop not proven to cover the lot (stop_unconfirmed_block)              LANE3-F2
          2. emergency stops of this coin not confirmed gone (_emg_fence)                      CAPS-01 r10-r12
          3. a post-fill risk trim of a CLOSED trade not resolved (trim_orphan_block)          LANE3-F1-trim r3/r5
          4. a held take-profit of a CLOSED trade not proven gone (tp_quarantine_block)        LANE3-F1-TP r3
        None = not fenced. Reducing orders, exits and stop placement / moves never consult it."""
        whys = {l.get('stop_miss_why') or 'checking' for l in self.state['lots'].values() if l['symbol'] == sym and l.get('stop_miss')}
        return (next((STOP_MISSING_BLOCKS[w] for w in STOP_MISS_ORDER if w in whys), None)
                or self.stop_unconfirmed_block(sym) or self._emg_fence(sym)
                or self.trim_orphan_block(sym) or self.tp_quarantine_block(sym))

    def _emg_fence(self, sym):
        """CAPS-01 r10/r11: new-risk fence while emergency stops of this coin are not confirmed gone (stop_missing_block, and
        re-checked at every final risk-increasing send: market entry write-ahead, maker placement, adds, grid orders)."""
        st = getattr(self, 'state', None) or {}
        if any(c.get('symbol') == sym for c in (st.get('emg_cleanup') or {}).values()):
            return EMG_CLEANUP_BLOCK
        # CAPS-01 r12 (Codex #365): rebuilt from SURVIVING durable ownership too - right after a reload and while every scan
        # is unknown - never from a successful adoption: an entry that was held (emg_check) or still is (a resting record
        # owns its client id) may own emergency stops nothing on disk names yet. Released only by a confirmed scan
        # (emg_check cleared in _emg_adopt) or a confirmed cleanup (the emg_cleanup record dropped in _emg_cleanup).
        rest = {r_.get('cid') for r_ in (st.get('resting_entries') or {}).values() if r_.get('cid')}
        for u in (st.get('unconfirmed_entries') or {}).values():
            if u.get('symbol') == sym and (u.get('emg_check') or (u.get('cid') and u['cid'] in rest)):
                return EMG_CLEANUP_BLOCK
        return None

    def new_risk_fence(self, sym):
        """LANE3-F1 (Codex #368 r5) + CAPS-01 r11, unified: THE recheck at the FINAL dispatch of every risk-adding order on
        `sym` - the market entry's write-ahead (_remember_unconfirmed strict), an add (_add_qty), a maker placement or
        re-price (_maker_place / _maker_poll) and a grid order, staged or not (GridManager._order_ok). The account risk
        caps (CAPS-01) first, then every same-coin fence (_new_risk_block). Reducing orders and protective exits never
        call it. None = the send may go."""
        return self.risk_caps_block() or self._new_risk_block(sym)

    def stop_unconfirmed_block(self, sym):
        """LANE3-F2 r2 (Codex #361): entry / add block while a lot on this coin has a stop that Binance lists but does not
        prove covers it (stop_short: short or unknown coverage). Repair, reconciliation and exits never consult it."""
        held = sorted(k for k, l in self.state['lots'].items() if l['symbol'] == sym and l.get('stop_short'))
        return f'stop coverage on {sym} not confirmed ({held[0]}) - no new risk until it is' if held else None

    def stop_missing_on(self, sym):
        return self.stop_missing_block(sym) is not None

    def stop_view(self, l, now=None):
        """Panel / Telegram view of one lot's protection. 'protected' needs a recorded, clean stop AND a confirmation on
        Binance within STOP_FRESH_S; an older (or no) confirmation is shown as not confirmed, never as protected. A missing
        stop's note says what the bot is doing about it (lot['stop_miss_why'])."""
        now = self.clock() if now is None else now
        t = l.get('stop_confirmed_t'); age = (now - t) if t else None
        if l.get('stop_miss'): st = 'missing'
        elif not l.get('stop_id') or l.get('stop_dirty'): st = 'placing'
        elif age is None: st = 'unverified'
        elif age > STOP_FRESH_S: st = 'stale'
        else: st = 'confirmed'
        note = dict(placing='stop being placed', missing=STOP_MISSING_NOTES.get(l.get('stop_miss_why') or 'checking'),
                    unverified='stop not verified on Binance yet', confirmed=None,
                    stale=f'stop last confirmed {int(age // 60) if age else 0} min ago').get(st)
        return dict(protected=st == 'confirmed', stop_state=st, stop_age_s=None if age is None else round(age, 1), stop_note=note)

    @staticmethod
    def _stopv_period(sym):
        """Per-symbol verification period in STOP_VERIFY_S * [0.8, 1.2]: a fixed per-coin phase (crc32 of the symbol), so
        held coins drift apart instead of bursting together, and runs stay deterministic (replays / tests)."""
        frac = (zlib.crc32(sym.encode()) % 1000) / 999.0
        return STOP_VERIFY_S * (1 - STOP_VERIFY_JITTER + 2 * STOP_VERIFY_JITTER * frac)

    def _stopv_due(self, sym, when):
        """Bring a symbol's next verification forward to `when` (never pushes an earlier one back)."""
        self._stopv[sym] = min(self._stopv.get(sym, when), when)

    def verify_stops(self, reason='routine', cycle=False):
        """AUD-04: confirm that every held lot's recorded stop is still open on Binance, and repair it when it is not.
        Budget: ONE symbol-scoped openOrders + openAlgoOrders read (weight 1 + 1) per held symbol, at most about once per
        STOP_VERIFY_S (fixed per-coin jitter +-20%) from manage; a candle close (cycle=True) re-reads only symbols whose
        last read is older than their routine period (never a burst of every held symbol); a stop order action brings its symbol forward to STOP_SETTLE_S, but never sooner than
        STOP_ACTION_MIN_S after its last read; the first pass after a start reads every held symbol. A missing stop costs
        one order-status lookup (weight 1) and, before any restore, one critical positions read (weight 5). Every read is
        one attempt with no sleep (it runs under the engine lock). Never runs in dry mode or while the T05b circuit is in
        outage; a read that fails leaves everything unknown (no miss is counted, nothing is changed).
        Returns True when lot state changed (the caller saves)."""
        if self.dry or self.trade is None or not self.connected: return False
        if self.exchange_state().get('state') == 'outage': return False
        now = self.clock(); changed = False
        held = sorted({l['symbol'] for l in self.state['lots'].values() if not l.get('pending')})
        for sym in list(self._stopv):
            if sym not in held: self._stopv.pop(sym, None)
        for sym in held:
            due = self._stopv.get(sym, 0.0) <= now
            if cycle and now - self._stopv_last.get(sym, -1e18) >= self._stopv_period(sym): due = True
            if not due: continue
            self._stopv[sym] = now + self._stopv_period(sym)       # routine next read; a miss / order action pulls it forward
            res = self._verify_symbol(sym, reason)
            if res is None:                                       # unknown: no conclusion, re-checked soon
                self.stopv_stats['unknown'] += 1; self._stopv_due(sym, now + STOP_RECHECK_S)
                if self.exchange_state().get('state') == 'outage': break      # the circuit just opened: stop reading
                continue
            changed = changed or res
        return changed

    def _verify_stage(self, reason='routine', cycle=False):
        """verify_stops as an isolated stage: a crash never blocks the rest of manage / the cycle; it is one keyed,
        deduplicated incident (closed by the next pass that completes)."""
        try:
            res = self.verify_stops(reason, cycle=cycle)
        except Exception as e:
            self.err(f'stop verification failed ({type(e).__name__}: {str(e)[:120]}) - stops not checked this pass, retried next pass',
                     key='stop-verify')
            return False
        self.resolve('stop-verify', 'stop verification running again')
        return res

    def _owner_alert(self, k, l, msg, push):
        """One keyed stop-missing incident per lot; the Telegram push only when the incident is new."""
        key = f'stop-missing|{k}'
        new_inc = not (self.health.get('incidents', {}).get(key) or {}).get('open')
        self.err(msg, key=key)
        if new_inc and push: self.notify(push)

    def _verify_symbol(self, sym, reason):
        """One verification of `sym`. None = unknown (read failed); else True/False = lot state changed."""
        try:
            rows, strict = self._stop_rows(sym)
        except Exception as ex:
            if not self._exchange_down(ex):
                self.err(f'open orders {sym}: {ex} - nothing changed, re-checked next pass', key=f'open-orders|{sym}')
            return None
        self.stopv_stats['reads'] += 1
        self.health.setdefault('confirmed', {}).setdefault('stops', {})[sym] = now_utc().isoformat(timespec='seconds')
        self.resolve(f'open-orders|{sym}', f'open orders {sym} readable again')
        tags = {r['tag'] for r in rows}
        short, unknown = self._stops_short(sym, rows, strict)   # LANE3-F2: listed but not proven -> never confirmed
        # r2 (Codex #361): a tag-only listing proves nothing about coverage - pass None so the persisted stop_short latch
        # decides; only a detailed (strict) read or a confirmed replacement may clear it
        self._stops_seen(sym, tags, short={**short, **unknown} if strict else None)
        now, changed, recheck = self.clock(), False, False
        owned = self._owned_stop_tags(sym)        # lot stops AND AUD-03b provisional stops: never an extra, never adopted
        orph = {t for s_, t in self.state.get('orphans') or [] if s_ == sym}   # queued for cancellation: never adopted (the
        def queued(r):                                                          # sweep would cancel the lot's only stop)
            cid = str(r.get('client_id') or '')                                 # nor double-cancelled here
            return r['tag'] in orph or (cid and (f'c:{cid}' in orph or f'ac:{cid}' in orph))
        free = [r for r in rows if not self._row_owned(r, owned) and not queued(r) and str(r.get('type') or '').upper() in STOP_TYPES]
        extras = [r for r in free if BOT_STOP_CID_RE.fullmatch(str(r.get('client_id') or ''))]
        foreign = [r for r in free if not BOT_STOP_CID_RE.fullmatch(str(r.get('client_id') or ''))]
        for r in foreign:                       # AUD-04 r2 (Codex): coverage ledger for this pass - a fixed-quantity stop covers
            r['left'] = float('inf') if r.get('close_position') is True else float(r.get('qty') or 0.0)   # at most its quantity
        for k, l in list(self.state['lots'].items()):
            if l['symbol'] != sym or l.get('pending') or k not in self.state['lots']: continue
            if not l.get('stop_id'):                              # no recorded stop: adopt a matching bot stop if one exists
                if self._adopt_stop(k, l, extras): changed = True
                continue
            if k in short:                                        # LANE3-F2: listed, but it does not protect this lot
                if self._stop_short_found(k, l, short[k]): changed = True
                continue
            if k in unknown:                                      # LANE3-F2 r1: listed, protection not provable
                if self._stop_unknown_found(k, l, unknown[k]): changed = True
                continue
            if l['stop_id'] in tags: continue                     # confirmed above
            if l.get('stop_dirty') and l.get('stop_miss_why') != 'owner_check': continue   # being replaced by manage already
            if now - (l.get('stop_placed_t') or -1e18) < STOP_LIST_GRACE_S:
                recheck = True; continue                          # just placed: not listed yet is not a miss
            l['stop_miss'] = l.get('stop_miss', 0) + 1; l.setdefault('stop_miss_t', now); changed = recheck = True
            self.stopv_stats['misses'] += 1
            st = self._stop_lookup(sym, l['stop_id'])
            if st in STOP_LIVE:                                   # listed late, but Binance says it is working: confirmed
                l['stop_miss'] = 0; l.pop('stop_miss_t', None); l.pop('stop_miss_why', None); l.pop('stop_foreign', None)
                l['stop_confirmed_t'] = now
                self.resolve(f'stop-missing|{k}', f"{sym} {l['side']} [{l['sleeve']}]: stop {l['stop_id']} confirmed working")
                continue
            why = 'checking'
            if st in STOP_GONE: gone = True
            elif st in STOP_FIRED: gone = l['stop_miss'] >= 3      # 'fired' but the position may be intact: re-check first
            elif st is None and str(l['stop_id']).startswith(('a:', 'ac:')):
                gone = strict and l['stop_miss'] >= STOP_ALGO_UNKNOWN_MISSES   # never on one guess, never unprotected forever
                if not gone and l['stop_miss'] >= 2:
                    why = 'owner_check'; self.stopv_stats['owner_checks'] += 1
                    self._owner_alert(k, l, f"{sym} {l['side']} [{l['sleeve']}]: algo stop {l['stop_id']} not listed and its status "
                                      'cannot be read - not replaced yet (could create a second stop); check it on Binance',
                                      f"🆘 {l['side']} {sym} [{l['sleeve']}]: algo stop {l['stop_id']} cannot be confirmed on Binance - check it.")
            else: gone = l['stop_miss'] >= 2
            if not gone:
                if l.get('stop_miss_why') == 'owner_check' and self._take_cover(l, foreign, l.get('stop_foreign')):
                    why = 'owner_check'                               # still there AND still covering this lot (ledger)
                l['stop_miss_why'] = why
                log.info(f"{sym} {l['side']} [{l['sleeve']}] stop {l['stop_id']} not listed (status {st or 'unknown'}, "
                         f"miss {l['stop_miss']}) - re-checking before any restore"); continue
            self._restore_missing_stop(k, l, st, extras, foreign)
        if (any(l['symbol'] == sym and (l.get('tp_id') or self._tp_wanted(l)) for l in self.state['lots'].values())
                or any(TP_CID_RE.fullmatch(str(r.get('client_id') or '')) for r in rows)):
            changed = self._verify_tps(sym, rows, tags) or changed    # resting take-profits (mgmt.resting_tp)
        clean = all(l.get('stop_id') in tags and not l.get('stop_dirty') for l in self.state['lots'].values()
                    if l['symbol'] == sym and not l.get('pending'))
        claims = self._side_entries(sym)
        if extras and clean:                                     # never two live stops: cancel bot stops nothing owns -
            for r in extras:                                     # only once every lot's own stop is listed (never 0 stops)
                if self._row_owned(r, self._owned_stop_tags(sym)): continue
                gk = f"{sym}|{r.get('position_side')}"             # Binance holds more than the lots there (untracked, seen
                if (gk in self.untracked or gk in self.state.get('over_seen', {})   # once, or an entry not booked yet): that
                        or r.get('position_side') in claims):      # stop may be protecting it - kept
                    continue
                self.err(f"{sym}: extra bot stop {r['tag']} ({r.get('position_side') or '?'} @ {r.get('stop_price')}) not owned by "
                         'any trade - cancelled so the position never carries two stops', key=f'stop-extra|{sym}|{r["tag"]}')
                self._cancel_or_park(sym, r['tag']); self.stopv_stats['extras_cancelled'] += 1; changed = True
                if [sym, r['tag']] not in (self.state.get('orphans') or []):      # cancelled -> incident over
                    self.resolve(f'stop-extra|{sym}|{r["tag"]}', f"{sym}: extra bot stop {r['tag']} cancelled")
        if recheck: self._stopv_due(sym, now + STOP_RECHECK_S)
        return changed

    def _side_claims(self, sym):
        """side -> quantity that local entries not booked as lots yet DO hold on Binance: an AUD-03b unconfirmed entry
        owns the size that showed up for it (prov_qty / seen_qty), a resting maker entry its recorded fills. Such size
        never makes a lot's stop look intact; an entry that never executed claims nothing (a sibling lot's missing stop
        is restored at once)."""
        out = {}
        for u in (self.state.get('unconfirmed_entries') or {}).values():
            if u.get('symbol') == sym:
                q = max(float(u.get('prov_qty') or 0), float(u.get('seen_qty') or 0))
                if q > 0: out[u['side']] = out.get(u['side'], 0.0) + q
        for r_ in (self.state.get('resting_entries') or {}).values():
            if r_.get('symbol') == sym and float(r_.get('filled') or 0) > 0:
                out[r_['side']] = out.get(r_['side'], 0.0) + float(r_['filled'])
        return out

    def _side_entries(self, sym):
        """Sides of `sym` with any local entry not booked as a lot yet (unconfirmed or resting): a bot stop nothing owns
        there may be protecting it (e.g. an earlier provisional stop whose answer was lost) - never cancelled as an extra."""
        return ({u['side'] for u in (self.state.get('unconfirmed_entries') or {}).values() if u.get('symbol') == sym}
                | {r_['side'] for r_ in (self.state.get('resting_entries') or {}).values() if r_.get('symbol') == sym})

    @staticmethod
    def _protects(row, side):
        """AUD-04 r1 (Codex): True only for a stop that CLOSES a `side` position - LONG closes with SELL, SHORT with BUY. In
        hedge mode its positionSide must be that side; a one-way (BOTH) row must also be reduceOnly or closePosition.
        A same-positionSide stop that BUYS a LONG (or SELLS a SHORT) is an entry/add order: never protection. Unknown
        direction -> not protection (fail closed: the bot restores its own stop)."""
        close = 'SELL' if side == 'LONG' else 'BUY'
        if str(row.get('side') or '').upper() != close: return False
        ps = str(row.get('position_side') or '').upper()
        if ps == side: return True
        return ps == 'BOTH' and bool(row.get('reduce_only') or row.get('close_position'))

    def _stops_short(self, sym, rows, strict=True):
        """LANE3-F2: ({lot key: reason} short, {lot key: reason} unknown) for every lot on `sym` whose recorded stop id IS
        listed in `rows` but whose row does not PROVE that it protects that lot. An id alone is not protection: the row
        must be a stop order (STOP_TYPES) that CLOSES the lot's side (_protects; a supplied positionSide is checked on its
        own too), trigger at the lot's recorded stop (within half a tick), and hold enough quantity for the lot - a
        closePosition row covers the whole side; one row recorded by several lots is a shared ledger (its quantity is
        counted once, never per lot).
        short   = a supplied detail is wrong (the stop is re-placed, stop-first).
        unknown = a detailed row (strict read) lacks a detail the proof needs (type, side, trigger, quantity - the REST
                  parser maps a malformed number to None): never confirmed, alerted, nothing re-placed on it alone.
        strict=False (the tag-only listing of an older client): ids only, judged as before. Pending lots are skipped."""
        by_tag = {r['tag']: r for r in rows}
        r_ = self.rules.get(sym) or dict(step=1e-9, tick=1e-9)
        left, out, unknown = {}, {}, {}
        if not strict: return out, unknown
        lots = sorted(((k, l) for k, l in self.state['lots'].items()
                       if l['symbol'] == sym and not l.get('pending') and l.get('stop_id') in by_tag), key=lambda kl: kl[0])
        for k, l in lots:
            row = by_tag[l['stop_id']]
            typ, ps = row.get('type'), str(row.get('position_side') or '').upper()
            if typ is not None and str(typ).upper() not in STOP_TYPES:
                out[k] = f'is a {typ} order, not a stop'; continue
            if ps and ps not in (l['side'], 'BOTH'):            # a supplied positionSide is judged on its own
                out[k] = f"belongs to the {ps} side, not {l['side']}"; continue
            if row.get('side') is not None:
                close = 'SELL' if l['side'] == 'LONG' else 'BUY'
                if str(row['side']).upper() != close or (ps and not self._protects(row, l['side'])):
                    out[k] = f"does not close the {l['side']} side ({row.get('side')} / {row.get('position_side')})"; continue
                # r3 (Codex #361 P2): the right closing direction with NO positionSide is unknown hedge identity, not a
                # contradiction - judged 'unknown' below (latch + new-risk block), never a dirty repair that churns stops
            sp = row.get('stop_price')
            if sp is not None and l.get('stop') is not None and abs(float(sp) - float(l['stop'])) > r_['tick'] / 2 + 1e-12:
                out[k] = f"triggers at {sp}, the lot's stop is {l['stop']}"; continue
            cp, q = row.get('close_position') is True, row.get('qty')
            missing = [n for n, v in (('type', typ), ('side', row.get('side')), ('trigger', sp)) if v is None]
            if not ps: missing.append('positionSide')
            if q is None and not cp: missing.append('quantity')
            if missing:
                unknown[k] = 'its listing lacks ' + ', '.join(missing); continue
            if cp: continue
            have = left.get(row['tag'], float(q))
            if have < l['qty'] - r_['step'] / 2:
                out[k] = f"covers {have:g} of the lot's {l['qty']:g}"; continue
            left[row['tag']] = have - l['qty']
        return out, unknown

    def _stop_unknown_found(self, k, l, why):
        """LANE3-F2 (Codex #361 r1): the recorded stop is listed but its row lacks a detail needed to prove protection.
        Unknown stays unknown: never confirmed (tag-only reads cannot confirm it either), one keyed alert; nothing is
        re-placed on missing data alone (a persistently malformed listing would otherwise churn stops every pass)."""
        first = l.get('stop_short') != why
        l['stop_confirmed_t'] = None; l['stop_short'] = why
        self.err(f"{l['symbol']} {l['side']} [{l['sleeve']}]: protective stop {l['stop_id']} is listed but {why} - not "
                 'counted as protection until a complete listing proves it', key=f'stop-short|{k}')
        return first

    def _stop_short_found(self, k, l, why):
        """LANE3-F2: the lot's recorded stop is listed but does not protect it. Fail closed: never 'protected'; the lot is
        marked stop_dirty, so manage re-places its stop the normal way (new full stop FIRST, then the old one cancelled -
        never zero stops), and entries / adds on the coin wait (stop_dirty blocks them). Returns True when state changed."""
        first = not l.get('stop_dirty') or l.get('stop_short') != why
        l['stop_dirty'] = True; l['stop_confirmed_t'] = None; l['stop_short'] = why
        self.stopv_stats['short'] = self.stopv_stats.get('short', 0) + 1
        self.err(f"{l['symbol']} {l['side']} [{l['sleeve']}]: protective stop {l['stop_id']} is on Binance but {why} - "
                 'not counted as protection; a correct stop is placed first, then the old one is cancelled',
                 key=f'stop-short|{k}')
        return first

    def _adopt_stop(self, k, l, extras):
        """A bot stop nothing owns, on this lot's side, with this lot's quantity and stop price, IS this lot's stop (e.g.
        a placement whose answer was lost): record it instead of placing a second one."""
        r = self.rules.get(l['symbol']) or dict(step=1e-9, tick=1e-9)
        for x in extras:
            if not self._protects(x, l['side']) or x.get('qty') is None or x.get('stop_price') is None: continue
            if abs(x['qty'] - l['qty']) <= r['step'] / 2 and abs(x['stop_price'] - l['stop']) <= r['tick'] / 2:
                extras.remove(x)
                l['stop_id'], l['stop_dirty'], l['stop_miss'], l['stop_confirmed_t'] = x['tag'], False, 0, self.clock()
                l.pop('stop_short', None)
                l.pop('stop_miss_t', None); l.pop('stop_miss_why', None); l.pop('stop_foreign', None)
                self.stopv_stats['adopted'] += 1
                log.warning(f"{l['symbol']} {l['side']} [{l['sleeve']}] adopted the matching bot stop {x['tag']} found on Binance")
                self.resolve(f'stop-missing|{k}', f"{l['symbol']} {l['side']} [{l['sleeve']}]: matching stop {x['tag']} found and adopted")
                return True
        return False

    def _take_cover(self, l, foreign, tag=None):
        """AUD-04 r2 (Codex): take this lot's size out of the pass's external-stop coverage ledger. A row covers the lot only
        if it CLOSES the lot's side (_protects) and has enough quantity left (an explicit closePosition row covers the whole
        side: unlimited); unknown / zero quantity without closePosition is not coverage (fail closed). `tag` restricts the
        choice to that row. Returns the row used, or None."""
        step = (self.rules.get(l['symbol']) or dict(step=1e-9))['step']
        for x in foreign:
            if tag is not None and x['tag'] != tag: continue
            if not self._protects(x, l['side']): continue
            if x.get('left', 0.0) >= l['qty'] - step / 2:
                x['left'] = x.get('left', 0.0) - l['qty']
                return x
        return None

    def _restore_missing_stop(self, k, l, status, extras, foreign):
        """Fail closed for a recorded stop that is gone while the position may still be open: adopt a matching bot stop;
        else a stop placed OUTSIDE the bot on this side covering at least this lot's size, or the whole position (the owner
        edited it in the Binance app) -> owner_check alert, nothing placed (never a second stop); else re-read the position (critical, one attempt) RIGHT before acting -
        smaller than the lots (size of entries not booked yet is NOT counted) means the stop or something else closed it
        and reconcile books it, nothing is placed; intact -> keyed alert, lot marked stop_dirty and the stop restored
        through the normal stop-first _replace_stop (a failure stays dirty and is retried every pass)."""
        sym, side = l['symbol'], l['side']
        if self._adopt_stop(k, l, extras): return True
        r = self.rules.get(sym) or dict(step=1e-9)
        grp = [x for x in self.state['lots'].values() if x['symbol'] == sym and x['side'] == side and not x.get('pending')]
        expected = sum(x['qty'] for x in grp)
        fx = self._take_cover(l, foreign)            # r2: a closing stop with quantity LEFT for this lot (ledger), or closePosition
        if fx is not None:
            l['stop_miss_why'] = 'owner_check'; l['stop_foreign'] = fx['tag']; self.stopv_stats['owner_checks'] += 1
            self._owner_alert(k, l, f"{sym} {side} [{l['sleeve']}]: stop {l['stop_id']} is gone and Binance holds a stop for the same "
                              f"size placed outside the bot ({fx['tag']} @ {fx.get('stop_price')}) - not replaced (it would be a "
                              'second stop); check it on Binance',
                              f"🆘 {side} {sym} [{l['sleeve']}]: its bot stop was replaced by another stop on Binance "
                              f"(@ {fx.get('stop_price')}). The bot does not add a second one - check it.")
            return True
        try:
            live = self._positions_fast()
        except Exception as ex:
            l['stop_miss_why'] = 'checking'
            log.info(f'{sym} {side}: position re-check before restoring the stop failed ({ex}) - re-checked next pass'); return True
        claim = self._side_claims(sym).get(side, 0.0)
        have = max(0.0, live.get((sym, side), 0.0) - claim)
        tol = r['step'] * (len(grp) + 1) if sym in self.rules else 1e-9
        if have < expected - tol:
            self.stopv_stats['deferred'] += 1; l['stop_miss_why'] = 'checking'
            log.info(f"{sym} {side} [{l['sleeve']}] stop {l['stop_id']} gone (status {status or 'unknown'}) and the position is "
                     f'smaller ({have} vs {expected:.6g}, {claim} held for unbooked entries) - left to reconcile, no stop placed')
            return True
        old = l['stop_id']; l['stop_miss_why'] = 'restoring'; l.pop('stop_foreign', None)   # verified: no other stop there
        self._owner_alert(k, l, f"{sym} {side} [{l['sleeve']}]: protective stop {old} is no longer open on Binance (status "
                          f"{status or 'not listed'}) while the position is still open - restoring it",
                          f'🆘 {side} {sym} [{l["sleeve"]}]: its stop on Binance disappeared ({status or "not listed"}). Restoring it now.')
        l['stop_dirty'] = True
        if self._replace_stop(l):                                  # clears the miss state on success
            self.stopv_stats['restored'] += 1
            log.warning(f'{sym} {side} [{l["sleeve"]}] stop restored: {old} -> {l["stop_id"]}')
        return True

    def _manage_failed(self, why, key=None):
        h = self.health; h['manage_fail_streak'] += 1
        if why != 'see errors': self.err(f'manage: {why}', key=key)
        cause, t = key or why, time.time()
        if h['manage_fail_streak'] >= 6 and not h['alerted']:
            h['alerted'] = True                                     # re-armed by a good pass; T05b final: the SAME cause is
            last = h.get('alert_last') or (None, 0.0)               # not re-sent within MANAGE_ALERT_REARM_S (flapping outage)
            if last[0] == cause and t - last[1] < MANAGE_ALERT_REARM_S: return
            h['alert_last'] = (cause, t)
            self.notify(f'🆘 Trade management is failing ({why}). Exchange stops are still in place - check the app.')

    def exit_plan(self, l):
        """Plain-language exit plan of an open lot, for the panel and Telegram: dict(title, steps[], next).
        Many trend slots deliberately have NO fixed target - this says so instead of leaving a blank."""
        g, sd = l.get('mgmt') or {}, (1 if l['side'] == 'LONG' else -1)
        R, e0 = l.get('R') or 0.0, l.get('e0', l['avg'])
        p = lambda v: f'{v:.6g}'
        steps, nxt, title = [], None, None
        if l.get('manual') and l.get('tp'):
            title = f"Fixed target {p(l['tp'])}"
        if l.get('levels'):
            n, k = len(l['levels']), l.get('dca', 0)
            if l.get('tp') is not None:
                title = f"Basket target {p(l['tp'])}"; steps.append(f'DCA basket: target moves closer after each safety order ({k} of {n} filled)')
            else:
                title = 'Basket target banked - the rest runs'; steps.append('rest rides with the stop at breakeven or better')
            if k < n and l.get('tp') is not None:
                nxt = f"safety order {k + 1} at {p(l['levels'][k])}"
                steps.append('if the BTC circuit breaker trips: safety orders ' + {'pause': 'pause', 'half_size': 'continue at half size',
                             'continue_plan': 'continue as planned'}.get(l.get('breaker_dca', 'pause'), 'pause'))
        tps = [x for i, x in enumerate(S.norm_tps(g.get('tps'))) if i not in (l.get('tps_done') or [])]
        if tps and R:
            steps.append('take-profit ladder: ' + ', '.join(f'{f * 100:.0f}% at {p(e0 + sd * r * R)} (+{r:g}R)' for r, f in tps))
            nxt = nxt or f'ladder level at {p(e0 + sd * tps[0][0] * R)}'
        if g.get('tp1_r') and not l.get('tp1') and R:
            lvl = e0 + sd * g['tp1_r'] * R
            steps.append(f"take {g.get('tp1_frac', 0.5) * 100:.0f}% profit at {p(lvl)} (+{g['tp1_r']:g}R)"); nxt = nxt or f'partial take-profit at {p(lvl)}'
        if g.get('tp_r') and not g.get('runner') and not g.get('ttp') and R:
            lvl = e0 + sd * g['tp_r'] * R
            title = title or f'Fixed target {p(lvl)}'
            if resting_tp_eligible(g) and not l.get('tp_failed') and not l.get('manual'):
                steps.append(f"close everything at {p(l.get('tp_px') or lvl)} (+{g['tp_r']:g}R) - resting exchange target on Binance")
            else:
                steps.append(f"close everything at {p(lvl)} (+{g['tp_r']:g}R)")
        if g.get('be_r') and R and sd * (l['stop'] - l['avg']) < 0:
            lvl = e0 + sd * g['be_r'] * R; steps.append(f"stop moves to breakeven once price reaches {p(lvl)} (+{g['be_r']:g}R)")
            nxt = nxt or f'breakeven trigger at {p(lvl)}'
        if g.get('trail_atr'): steps.append(f"trailing stop {g['trail_atr']:g} ATR behind the best price")
        pr = g.get('prot')
        if pr: steps.append(f"at +{pr.get('at_r', 1.0):g}R the stop moves to breakeven after fees"
                            + (f", then trails {pr['trail_atr']:g} ATR behind the best price" if pr.get('trail_atr') else ''))
        if g.get('ttp'): steps.append(f"trailing take-profit from +{g['ttp'].get('at_r', 2):g}R, closes on a {g['ttp'].get('dev_pct', 3):g}% pull-back")
        run = g.get('runner')
        if run: steps.append(f"runner: breakeven at +{run.get('be_r', 2):g}R, then the stop locks {run.get('gap_r', 1):g}R behind every new {run.get('step_r', 1):g}R")
        if 'pyramid' in g and l.get('adds', 0) < g['pyramid'].get('n', 0) and l.get('next_add') is not None:
            steps.append(f"pyramid add {l.get('adds', 0) + 1} of {g['pyramid']['n']} at {p(l['next_add'])}"); nxt = nxt or f"pyramid add at {p(l['next_add'])}"
        if g.get('max_bars'): steps.append(f"time exit after {g['max_bars']} candles")
        if not l.get('manual') and l.get('key_strategy'):
            steps.append(f"or the strategy's own exit signal at a candle close")
        if title is None and l.get('manual'):
            title = 'Manual trade: stop only'
        if title is None:
            title = 'No fixed target - lets the winner run'
            if not steps or steps == ["or the strategy's own exit signal at a candle close"]:
                steps.insert(0, "exits only on the strategy's reversal signal or the stop")
        steps.append(f"stop {p(l['stop'])} on Binance protects the position")
        if l.get('add_blocked'): steps.append(f"adds blocked: {l['add_blocked']}")
        return dict(title=title, steps=steps, next=nxt)

    def _add_block(self, lot, q, px):
        """One gate for every quantity ADDED to an open lot (DCA safety order, pyramid add). Returns a reason or None.
        An add is new exposure, so it passes the same checks as an entry: daily halt, paused entries, a confirmed stop,
        the slot's leverage cap (on the share recorded when the lot opened - a removed/replaced slot gets no more adds;
        its stop and exits keep running) and the portfolio risk rules (coin cap, open risk, funding)."""
        st, Sg = self.state, self.S
        pb = self.persist_block()                                 # AUD-05 r2
        if pb: return pb
        rb = self._risk_fill_block(lot)                           # RISK-FILL-01: no new risk on an unmeasured / over-budget lot
        if rb: return rb
        caps = self.risk_caps_block()                             # CAPS-01: an add is new exposure
        if caps: return caps
        if st.get('halted'): return 'daily loss halt is active'
        if Sg.get('ENTRIES_PAUSED'): return 'entries paused'
        if self.exchange_state().get('state') == 'outage': return OUTAGE_ADD     # T05b final: an add is new exposure
        if lot.get('stop_dirty'): return 'stop not confirmed yet'
        if (lot['symbol'], lot['side']) in self._unconfirmed_claims():   # LANE3-F1-entry: an entry there may still execute
            return 'an unconfirmed entry on this coin/side is not resolved yet'
        blk = self.stop_missing_block(lot['symbol'])               # AUD-04: a stop on this coin is missing on Binance
        if blk: return blk
        if lot.get('manual'): return 'manual trade (no adds)'
        if lot['symbol'] in TU.GOLD_FAMILY and (lot['symbol'] != 'PAXGUSDT' or self.tradfi_on()):   # TRADFI-01 ruling d
            gl = [l for l in st['lots'].values() if l['symbol'] in TU.GOLD_FAMILY]
            stop = lot.get('stop')
            gb = self._gold_family_budget(gl, q * abs(px - float(stop)) if stop is not None else 0.0, q * px)
            if gb: return gb
        lx = self._lev_exception_block(lot['symbol'])             # T03c r1: the above-cap exception admitted the entry only
        if lx: return lx
        if self._breaker_add_mult(lot) == 0.0:
            return 'BTC circuit breaker active - ' + ('DCA safety orders paused' if lot.get('levels') else 'pyramid adds paused')
        sl = next((x for x in Sg['SLEEVES'] if x['id'] == lot['sleeve']), None)
        if not sl or (lot.get('key_strategy') and sl['key'] != lot['key_strategy']):
            return 'strategy slot removed or replaced - no more adds (stop and exits still run)'
        book = lot.get('book') if not self.live and Sg.get('PAPER_BOOKS') is True else None
        tba = self._tb_add_block(lot, q, px)                      # TRUE-BOOK-01: notional + stop-risk inside the book's NAV
        if tba: return tba
        if book in PB.IDS:
            cap = Sg['MAX_LEVERAGE'] * PB.allocation(self.last_eq or 0, Sg.get('PAPER_BOOK_CAP') or 2000.0)
            used = sum(l['qty'] * l['avg'] for l in st['lots'].values() if l.get('book') == book)
            cap_name = 'book'
        else:
            share = min(float(sl['share']), float(lot.get('share', sl['share'])))
            cap = Sg['MAX_LEVERAGE'] * (self.last_eq or 0) * share
            used = sum(l['qty'] * l['avg'] for l in st['lots'].values() if l['sleeve'] == lot['sleeve'])
            cap_name = 'slot'
        if cap_name == 'book':
            if used + q * px > cap: return f'book leverage cap ({used + q * px:.0f} > {cap:.0f} USDT)'
        else:
            if used + q * px > cap: return f'slot leverage cap ({used + q * px:.0f} > {cap:.0f} USDT)'
        sd = 1 if lot['side'] == 'LONG' else -1
        add_risk = 0.0 if lot.get('levels') else q * max(0.0, sd * (px - lot['stop']))   # DCA levels are already in open risk
        hits = self._rules_eval(sl, lot['symbol'], lot['side'], dict(notional=q * px, risk=add_risk), add=True)
        warn = [m for _, mode, m in hits if mode == 'warn']
        if warn and lot.get('add_warned') != warn[0]:
            lot['add_warned'] = warn[0]; log.warning(f"{lot['symbol']} [{lot['sleeve']}] add allowed but: {warn[0]}")
        enf = [f'risk rule {n}: {m}' for n, mode, m in hits if mode == 'enforce']
        return enf[0] if enf else None

    def _breaker_add_mult(self, lot):
        """Size multiplier for an add while the BTC circuit breaker (enforce) is active: pyramid adds 0; DCA safety orders
        follow the policy recorded on the lot when it opened (pause 0 / half_size 0.5 / continue_plan 1). 1 otherwise."""
        rb = self.risk_rules_cfg()['btc_breaker']
        if rb['mode'] != 'enforce' or (self.state.get('breaker_until') or 0) <= time.time(): return 1.0
        if not lot.get('levels'): return 0.0
        return {'pause': 0.0, 'half_size': 0.5, 'continue_plan': 1.0}.get(lot.get('breaker_dca', 'pause'), 0.0)

    def _add_gate(self, lot, q, px, why):
        """True = the add is BLOCKED (logged once per reason, kept on the lot and in the missed list for the UI)."""
        reason = self._add_block(lot, q, px)
        if not reason:
            lot.pop('add_blocked', None); return False
        if lot.get('add_blocked') != reason:
            lot['add_blocked'] = reason
            self.health['adds_blocked'] = self.health.get('adds_blocked', 0) + 1
            log.warning(f"{lot['symbol']} [{lot['sleeve']}] {why} blocked: {reason}")
            rec = dict(candle=now_utc().isoformat(timespec='seconds'), logged=now_utc().isoformat(timespec='seconds'), sleeve=lot['sleeve'],
                       strategy=lot.get('key_strategy') or lot['sleeve'], symbol=lot['symbol'], side=lot['side'], price=px,
                       reason=f'{why} blocked: {reason}', kind='add_blocked')
            self.missed.append(rec); self.missed = self.missed[-600:]; self._save_aux('missed', self.missed)
        return True

    # ------------------------------------------------------------ reconcile with exchange
    def reconcile(self, eq, live=None):
        """Match engine lots to what Binance actually holds.
        - less on the exchange: the lots whose stop order is no longer open were stopped out (identified by stop-order id);
          if that cannot be determined this round, nothing is guessed - it is retried on the next pass;
          if every stop is still open, the lots are resized to what the exchange holds.
        - more on the exchange (or a position with no lot at all): reported as UNTRACKED and alerted, never ignored."""
        fetched = live is None
        live = self.trade.positions() if live is None else live
        if fetched: self.health.setdefault('confirmed', {})['positions'] = now_utc().isoformat(timespec='seconds')
        if self.state.get('unconfirmed_entries'): self._settle_unconfirmed(live)   # AUD-03b
        if self.state.get('emg_cleanup'): self._emg_cleanup()               # CAPS-01 r10: leftover emergency stops
        st = self.state
        groups = {}
        for k, l in st['lots'].items(): groups.setdefault((l['symbol'], l['side']), []).append(k)
        untracked = {}
        def dust(sym, q):        # below Binance's minimum order: cannot be traded or closed normally, not worth an alarm
            r = self.rules.get(sym); px = (self.marks or {}).get(sym)
            return r is not None and (q < r['min_qty'] or (px and q * px < r['min_notional']))
        resting = {}                       # maker entry orders still working: their fills are not in a lot yet
        for r_ in st.get('resting_entries', {}).values():
            resting[(r_['symbol'], r_['side'])] = resting.get((r_['symbol'], r_['side']), 0.0) + r_['qty']
        for u_ in (st.get('unconfirmed_entries') or {}).values():     # AUD-03b: not untracked - except (LANE3-F1-entry r2)
            if u_.get('unknown_origin'): continue                         # a quarantined id with a position it cannot claim
            k_ = (u_['symbol'], u_['side']); resting[k_] = resting.get(k_, 0.0) + u_['qty']
        for (sym, side), have in live.items():
            if (sym, side) not in groups and have > 0:
                # one whole step of a position with no lot is real (e.g. 0.001 BTC = a tradable ~$120 orphan): the same sub-step
                # tolerance as the tracked-lot path, not a whole step; dust and filled resting entries stay excluded
                tol = self._qty_tol(self.rules[sym]['step']) if sym in self.rules else 1e-9
                if have > tol + resting.get((sym, side), 0.0) and not dust(sym, have): untracked[(sym, side)] = have
        short_seen = st.setdefault('short_seen', {}); seen_now = set()
        for (sym, side), keys in groups.items():
            expected = sum(st['lots'][k]['qty'] for k in keys)
            have = live.get((sym, side), 0.0)
            tol = self._qty_tol(self.rules[sym]['step']) if sym in self.rules else 1e-9
            rest = [k for k in keys if st['lots'][k].get('restored_from_bak')]
            if rest:                       # AUD-05 r1: lots restored from an OLDER state copy (.bak) - owner review first
                rk = f'restored|{sym}|{side}'
                if not self.S.get('ENTRIES_PAUSED'):                    # the owner checked Binance and resumed entries:
                    for k in rest:                                      # normal bookkeeping from here on
                        st['lots'][k].pop('restored_from_bak', None); st['lots'][k].pop('restored_mismatch', None)
                    self.resolve(rk, f'{sym} {side}: entries resumed - restored trade managed normally again')
                elif abs(have - expected) <= tol:                       # Binance holds exactly the restored size
                    for k in rest: st['lots'][k].pop('restored_mismatch', None)
                    self.resolve(rk, f'{sym} {side}: restored trade matches Binance')
                    continue
                else:                                                   # stale copy: nothing booked (no exit, no P&L)
                    for k in rest: st['lots'][k]['restored_mismatch'] = True
                    new_inc = not (self.health.get('incidents', {}).get(rk) or {}).get('open')
                    msg = (f'{sym} {side}: trade(s) restored from an older state copy hold {expected:g} but Binance holds '
                           f'{have:g} - nothing booked (no exit, no P&L, no orders for it) while entries are paused; check '
                           'Binance, then resume entries and the bot books the difference')
                    self.err(msg, key=rk)
                    if new_inc: self.notify(msg)
                    continue
            pend = [k for k in keys if st['lots'][k].get('pending')]
            if pend:                                                    # an unanswered order on this coin/side: settle it first
                res = self._resolve_pending(pend[0], have, expected, tol, self._dust_cap(sym, (self.marks or {}).get(sym)))
                if res is not False: continue                           # resolved (re-checked next pass) or still waiting
                keys = [k for k in keys if k in st['lots']]; expected = sum(st['lots'][k]['qty'] for k in keys)
            gk = f'{sym}|{side}'
            if have > expected + tol:
                if have > expected + tol + resting.get((sym, side), 0.0) and not dust(sym, have - expected):
                    untracked[(sym, side)] = have - expected
                continue
            if have >= expected - tol: continue
            sd = 1 if side == 'LONG' else -1
            try:
                open_tags = self.trade.open_stop_tags(sym)
            except Exception as ex:
                self.err(f'open orders {sym}: {ex} - nothing changed, re-checked next pass', key=f'open-orders|{sym}'); continue
            self.health.setdefault('confirmed', {}).setdefault('stops', {})[sym] = now_utc().isoformat(timespec='seconds')
            self.resolve(f'open-orders|{sym}', f'open orders {sym} readable again')
            self._stops_seen(sym, open_tags)                            # AUD-04: listed stops are confirmed now
            if any(st['lots'][k].get('tp_id') for k in keys):           # a resting TP fill shrinks the position too: its
                acted = False                                           # record (or, without one, the listed stop) decides
                for k in [k for k in keys if st['lots'][k].get('tp_id')]:
                    if k in st['lots'] and have < expected - tol:
                        acted = self._tp_settle(k, open_tags, short=expected - have, replace=False) in ('filled', 'partial') or acted
                        keys = [k for k in keys if k in st['lots']]; expected = sum(st['lots'][k]['qty'] for k in keys)
                if acted or have >= expected - tol: continue            # booked: the rest is re-read next pass (fresh tags)
            gone = [k for k in keys if st['lots'][k].get('stop_id') and st['lots'][k]['stop_id'] not in open_tags]
            gone.sort(key=lambda k: -sd * st['lots'][k]['stop'])       # highest long stop triggers first
            waiting = False
            for k in gone:
                l = st['lots'][k]
                how, px, o = self._stop_fill(l)                         # the stop's own execution decides the exit price
                if how == 'wait': waiting = True; continue
                px = px if how == 'ok' else l['stop']
                pnl = sd * (px - l['avg']) * l['qty']
                log.info(f"STOPPED {sym} {side} [{l['sleeve']}] stop {l['stop']} fill {px if how == 'ok' else 'unconfirmed'} pnl {pnl:+.2f}")
                self.log_trade(time=now_utc().isoformat(timespec='seconds'), event='stop', sleeve=l['sleeve'], symbol=sym,
                               side=side, qty=l['qty'], price=px, pnl=round(pnl, 4), equity=round(eq, 2))
                l['realized'] = l.get('realized', 0.0) + pnl
                l.setdefault('fills', []).append([now_utc().isoformat(timespec='seconds'), 'stop', l['qty'], px])
                l['fees'] = l.get('fees', 0.0) + l['qty'] * px * FEE_EST
                if how == 'ok':                                         # cost record + userTrades commission (FEE-ASSET-01)
                    AC.link_px(l, (self._fill('stop', sym, side, side == 'SHORT', l['stop'], px, l['qty'],
                                              _fnum(o.get('executedQty')) or l['qty'], order=o, cost_lot=l) or {}).get('cost_ref'))
                else:                                                   # no exchange record: the row stays INCOMPLETE
                    l['exit_px_unconfirmed'] = int(l.get('exit_px_unconfirmed') or 0) + 1
                    self._px_unmeasured(l)                                  # FILL-PNL-01
                l.pop('stop_gone', None)
                expected -= l['qty']; self._finish(k, 'stop')
                self.notify(f"🛑 STOP {side} {sym} [{l['sleeve']}] at {px}")
                if have >= expected - tol: break
            if waiting: continue                                        # never resize lots around an unbooked stop fill
            rest = [k for k in keys if k in st['lots']]
            if rest and have < expected - tol:
                # every stop is still open but the position is smaller: only act after it is seen twice in a row and no order
                # was sent on this coin in the last 30 s (Binance's position report can lag right after an order)
                recent = any(time.time() - st['lots'][k].get('last_order_t', 0) < 30 for k in rest)
                short_seen[gk] = short_seen.get(gk, 0) + 1; seen_now.add(gk)
                if recent or short_seen[gk] < 2: continue
                scale = have / expected if expected > 0 else 0
                mk = (self.marks or {}).get(sym)
                step = self.rules[sym]['step']
                # each lot floored to the step, then the leftover whole steps go to the largest remainders: the resized lots
                # add up to what the exchange holds (flooring each lot alone left up to n-1 steps that no lot owned)
                raw = {k: st['lots'][k]['qty'] * scale for k in rest}
                newqs = {k: self._rd(raw[k], step) for k in rest}
                spare = int(round((self._rd(have, step) - sum(newqs.values())) / step))
                for k in sorted(rest, key=lambda k: newqs[k] - raw[k])[:max(0, spare)]:
                    newqs[k] = self._rd(newqs[k] + step, step)
                for k in rest:
                    l = st['lots'][k]
                    newq = newqs[k]
                    gone_q = l['qty'] - newq
                    if gone_q > 0:
                        self._apply_close(l, gone_q, mk or l['stop'], 'resync')    # book what left at the market price
                        self._px_unmeasured(l)                                   # FILL-PNL-01: not an exchange price
                    if l['qty'] <= 0: self._finish(k, 'resync')
                    else: self._replace_stop(l)
                self.err(f'{sym} {side}: exchange holds less than expected ({have} vs {expected:.6g}) - lots resized to match')
        for k in list(short_seen):
            if k not in seen_now: short_seen.pop(k, None)
        over = st.setdefault('over_seen', {})
        cand = {f'{s_}|{d}': q for (s_, d), q in untracked.items()}
        for k in list(over):
            if k not in cand: over.pop(k, None)
        for k in cand: over[k] = over.get(k, 0) + 1
        new = {k: q for k, q in cand.items() if over[k] >= 2 or k in self.untracked}     # seen twice before alerting
        for k, q in new.items():
            if k not in self.untracked:
                self.err(f'UNTRACKED position {k} qty {q} on Binance - not managed by the bot and has no bot stop')
                self.notify(f'⚠️ Untracked position on Binance: {k} qty {q}. It has no bot stop - check it.')
        self.untracked = new

    # ------------------------------------------------------------ safety limits (run every cycle and every few minutes)
    def check_guards(self):
        """Daily loss halt (resets at midnight Cairo) and peak-drawdown flatten, both on bot capital incl. open P&L."""
        st, Sg, g = self.state, self.S, self.guard_eq
        if not g: return
        today = trading_day()
        if st.get('day') != today:
            if st.get('day') and st.get('day_start_equity'): self.daily_summary(st['day'], st['day_start_equity'], g)
            st.update(day=today, day_start_equity=g, halted=False)
        if not st.get('day_start_equity'): st['day_start_equity'] = g
        st['peak_equity'] = max(st.get('peak_equity') or g, g)
        if g / st['day_start_equity'] - 1 <= -Sg['DAILY_LOSS_HALT'] and not st['halted']:
            st['halted'] = True; log.warning(f'DAILY LOSS HALT at bot capital {g:.2f}')
            self.notify(f'⚠️ Daily loss halt: bot capital {g:.2f} (day start {st["day_start_equity"]:.2f}). No new trades until midnight Cairo.')
        if Sg['PEAK_DD_FLATTEN'] > 0 and g <= st['peak_equity'] * (1 - Sg['PEAK_DD_FLATTEN']):
            log.warning('PEAK DRAWDOWN LIMIT - closing all bot trades and pausing')
            res = self.flatten(manual_too=False)
            st['peak_equity'] = g                    # new baseline: entries stay paused until you resume them
            self.notify(f"🧯 Drawdown limit hit - bot trades closed ({len(res['closed'])} ok, {len(res['failed'])} failed) and entries paused.")
        try: self.governor_tick()
        except Exception as ex: self.err(f'governor: {ex}')
        self.save_state()

    def daily_summary(self, day, start, end):
        cut = cairo_day_start_utc(day)
        d = datetime.fromisoformat(day).date() if isinstance(day, str) else day
        cut_end = cairo_day_start_utc(d + timedelta(days=1))
        H = []
        for h in self.history:
            try:
                closed = datetime.fromisoformat(str(h.get('closed', '')).replace('Z', '+00:00'))
                if closed.tzinfo is None:
                    closed = closed.replace(tzinfo=timezone.utc)
                if cut <= closed < cut_end:
                    H.append(h)
            except (TypeError, ValueError):
                continue
        try:
            V = [AC.row_view(h) for h in H]                         # FILL-PNL-02: wins on the measured net only
            n = len(H); w = sum(1 for v in V if (v['pnl'] or 0) > 0); p = sum(1 for v in V if v['status'] == 'pending')
            self.notify(f"📊 Day {day}: bot capital {start:.2f} -> {end:.2f} ({(end / start - 1) * 100:+.2f}%) · {n} closed trades, {w} won"
                        + (f" ({p} pending measurement)" if p else '') + f" · {len(self.state['lots'])} open")
        except Exception: pass

    # ------------------------------------------------------------ candle-close cycle
    def cycle(self, tf, reason='candle close'):
        with self.lock:
            st, Sg = self.state, self.S
            eq = self.equity()                       # sizing equity
            self.check_guards()
            self.reconcile(eq)
            self._verify_stage('candle close', cycle=True)          # AUD-04: before any entry decision
            sleeves = [sl for sl in Sg['SLEEVES'] if sl['tf'] == tf]
            syms = sorted({s for sl in sleeves for s in self.sleeve_symbols(sl, include_off=True)} | {l['symbol'] for l in st['lots'].values() if l.get('tf') == tf})
            if not syms: return
            log.info(f'--- {tf} cycle ({reason}) | equity {eq:.2f} ---')
            sigs, frames = self.compute_signals(tf, syms, extra=self._orphan_sleeves(tf))
            self.signals.update(sigs); self.signals_time = now_utc().isoformat(timespec='seconds')
            self._audit_regime_cache(tf, frames)               # T05a: closed-candle trend snapshots (memory only, observe only)
            self._shadow_bar(tf, frames, sigs)                 # TRUE-BOOK-02 (observe only)
            # refresh ATR for trailing + signal/time exits
            for k, l in list(st['lots'].items()):
                if l.get('tf') != tf or l.get('manual'): continue
                d = frames.get(l['symbol'])
                if d is not None: l['atr_now'] = float(d.atr.iloc[-1])
                sg = sigs.get(f"{l['sleeve']}|{l['symbol']}")
                sl = next((x for x in Sg['SLEEVES'] if x['id'] == l['sleeve']), None)
                bars = (now_utc() - datetime.fromisoformat(l['opened'])).total_seconds() / TF_SEC[tf]
                ex = sg and (sg['lx'] if l['side'] == 'LONG' else sg['sx'])
                ex0 = bool(ex)                                         # T05a: the exit signal before the runner override
                run = l['mgmt'].get('runner')
                if run and d is not None and len(d):
                    sd_ = 1 if l['side'] == 'LONG' else -1; c_ = float(d.c.iloc[-1])
                    trend_ok = (c_ > d.e50.iloc[-1] and d.st.iloc[-1] > 0) if sd_ == 1 else (c_ < d.e50.iloc[-1] and d.st.iloc[-1] < 0)
                    winning = sd_ * (c_ - l['avg']) > 0
                    if winning and trend_ok:
                        if ex: log.info(f"RUNNER {l['symbol']} [{l['sleeve']}] exit signal ignored - winning and trend still up")
                        ex = False
                    elif winning and run.get('trend_exit') and not trend_ok: ex = True
                closing = ex or (l['mgmt'].get('max_bars') and not run and bars >= l['mgmt']['max_bars']) or (sl is None and False)
                self._audit_hold(k, l, d, closing, ex, ex0)            # T05a: candle-close hold/close evaluation (observe only)
                if closing:
                    try: self.close_lot(k, 'exit_signal' if ex else 'time_exit', sg['close'] if sg else None)
                    except Exception as e: self.err(f'exit {l["symbol"]} [{l["sleeve"]}] failed: {e} - stop stays in place, retried next cycle')
            self.candidate_guard()                           # FACTORY-CAND-01: before any entry decision
            # entries (every signal that is not taken is logged with the reason)
            if Sg['ENTRIES_PAUSED'] or st['halted']:
                log.info('entries paused' + (' (daily halt)' if st['halted'] else ''))
            for sl in sleeves:
                held = [l['symbol'] for l in st['lots'].values() if l['sleeve'] == sl['id']]
                for s in self.sleeve_symbols(sl, include_off=True):
                    sg = sigs.get(f"{sl['id']}|{s}")
                    if not sg or not (sg['le'] or sg['se']):
                        if sg: self._audit_cand(sl, s, None, sg, 'side_masked')   # T05a: a raw signal the slot's sides hide
                        continue
                    side = 'LONG' if sg['le'] else 'SHORT'
                    why = None
                    if not Sg['SYMBOLS_ON'].get(s, True): why = 'coin switched off'
                    elif not sl['enabled']: why = 'strategy slot switched off'
                    elif self.scalp_block(sl): why = self.scalp_block(sl)              # BREADTH-01 B2 + SCALP-4: new entries only
                    elif self.candidate_block(sl, s): why = self.candidate_block(sl, s)   # FACTORY-CAND-01: isolation
                    elif Sg['ENTRIES_PAUSED']: why = 'entries paused'
                    elif st['halted']: why = 'daily loss halt'
                    elif s in held: why = 'already in a trade on this coin'
                    elif len(held) >= sl['max_pos']: why = f"max positions reached ({sl['max_pos']})"
                    elif sl.get('hours') and pd.Timestamp(sg['time']).hour not in sl['hours']: why = 'outside entry hours'
                    elif sl.get('vol_max_pct') and sg.get('vol_rank', 0.5) > sl['vol_max_pct']: why = 'volatility filter'
                    elif side == 'SHORT' and not self.hedge: why = 'hedge mode off (shorts unavailable)'
                    te = sl.get('trail_entry') or {}
                    if why is None and te.get('dev_atr'):          # trailing entry: wait for a rebound off the extreme
                        why = self.entry_block(sl, s, side, sg=sg)
                        if why is None:
                            self.state['pending_entries'][f"{sl['id']}|{s}"] = dict(
                                sleeve=sl['id'], symbol=s, side=side, ext=sg['close'], atr=sg['atr'], dev=float(te['dev_atr']),
                                sg=dict(sg), tf=sl['tf'], created=time.time(),
                                until=time.time() + int(te.get('max_bars', 3)) * TF_SEC.get(sl['tf'], 14400))
                            log.info(f"TRAIL ENTRY armed {s} {side} [{sl['id']}] rebound {te['dev_atr']} ATR from the extreme")
                            self._audit_cand(sl, s, side, sg, 'armed_trailing')
                            self._ml_decision(sl, s, side, sg, frames, 'pending', 'trailing entry armed', len(held))   # ML-SHADOW-01 (observe only)
                            self._shadow_signal(sl, s, side, sg, 'pending', 'trailing entry armed')                    # TRUE-BOOK-02
                            held.append(s); continue
                    if why is None:
                        if getattr(self, '_deferred', None): self.apply_costs()   # ORDER-SYM-01: earlier deferred ones go first
                        self.last_skip = ''
                        lk0 = getattr(self, '_last_lot_key', None)
                        try:
                            self._ml_direct = (sl['id'], s, side, str(sg.get('time')))   # #104: this decision's own lot
                            try: opened = self.open_lot(sl, s, side, sg, frames.get(s), eq)
                            finally: self._ml_direct = None
                            if opened:
                                self._audit_opened(sl, s, side, sg)     # T05a: 'taken', or 'order_placed' (maker)
                                lk = getattr(self, '_last_lot_key', None)
                                mst = 'taken' if lk != lk0 or self.last_skip != 'maker entry working' else 'pending'   # maker rests
                                self._ml_decision(sl, s, side, sg, frames, mst, self.last_skip if mst == 'pending' else '', len(held),
                                                  lk if lk != lk0 else None)                    # ML-SHADOW-01 (observe only)
                                self._shadow_signal(sl, s, side, sg, mst, self.last_skip if mst == 'pending' else '')   # TRUE-BOOK-02
                                held.append(s); continue
                        except Exception as e:                     # one failed order never stops the other entries
                            self.err(f'entry {s} [{sl["id"]}] failed: {e}'); self.last_skip = f'order failed: {e}'
                        why = self.last_skip or 'order failed'
                        if 'cost_pending' in why:                # ORDER-SYM-01: commission in flight - deferred, not missed
                            self._defer(sl, s, side, sg, frames, len(held), why); continue
                    self.miss(sl, s, side, sg, why)
                    self._ml_decision(sl, s, side, sg, frames, 'pending' if why == 'maker entry working' else 'skipped',
                                      why, len(held))                                       # ML-SHADOW-01 (observe only)
                    self._shadow_signal(sl, s, side, sg, 'pending' if why == 'maker entry working' else 'skipped', why)   # TRUE-BOOK-02
            self._shadow_cycle(tf, frames)                     # TRUE-BOOK-02 (observe only)
            try: self.grids.on_cycle(tf)
            except Exception as e: self.err(f'grid cycle {tf}: {e}')
            st['last_cycle'][tf] = now_utc().isoformat(timespec='minutes')
            self.health['last_cycle_ok'][tf] = now_utc().isoformat(timespec='seconds')
            self.save_state()
            self.record_equity(self.guard_eq or eq)

    # ORDER-SYM-01 (Codex 6290806436 / 6291113027 / 6291322988): a candidate refused only because its book's fill commission
    # is in flight is deferred (memory only, never persisted) and retried through open_lot, in the original order, once the
    # book is measured - within its own candle. Ledger: one 'pending', then one 'taken' or ONE terminal miss + 'skipped'.
    def _defer(self, sl, s, side, sg, frames, n, why):
        dq = vars(self).setdefault('_deferred', [])      # a stale same-coin record is dropped by its candle expiry first
        row = dict(candle=sg['time'], logged=now_utc().isoformat(timespec='seconds'), sleeve=sl['id'], symbol=s, side=side,
                   strategy=sl.get('name', sl['id']), price=sg['close'], reason=scrub(str(why)), kind='deferred')
        self.missed.append(row); self.missed = self.missed[-600:]   # visible while deferred; replaced at its outcome, never miss()
        dq.append(dict(sl=sl, sym=s, side=side, sg=sg, frames=frames, n=n, row=row))
        self._ml_decision(sl, s, side, sg, frames, 'pending', why, n)               # ML-SHADOW-01 (observe only)
        self._shadow_signal(sl, s, side, sg, 'pending', why)                        # TRUE-BOOK-02

    def _defer_unrow(self, r):
        self._deferred.remove(r); self.missed = [m for m in self.missed if m is not r['row']]

    def _defer_drop(self, r, why):
        self._defer_unrow(r)
        sl, s, side, sg = r['sl'], r['sym'], r['side'], r['sg']
        self.miss(sl, s, side, sg, why)
        self._ml_decision(sl, s, side, sg, r['frames'], 'skipped', why, r['n'])
        self._shadow_signal(sl, s, side, sg, 'skipped', why)

    def _reconsider(self):
        """Retry deferred candidates (original order, each at most once per call) whose book is no longer cost_pending."""
        if not getattr(self, '_deferred', None) or getattr(self, '_defer_busy', False): return
        try:
            self._reconsider_all()
        except Exception as ex:                        # never into the candle cycle / apply_costs' callers
            log.warning(f'deferred entries not reconsidered ({type(ex).__name__}: {ex})')

    def _reconsider_all(self):
        with self.lock:
            self._defer_busy = True                    # open_lot below never re-enters this
            try:
                for r in list(self._deferred):
                    if r not in self._deferred: continue
                    try: self._reconsider_one(r)
                    except Exception as ex:                # one bad record never blocks the others or retries forever
                        log.warning(f'deferred entry dropped ({type(ex).__name__}: {ex})')
                        try: self._defer_drop(r, f'deferred entry failed: {type(ex).__name__}')
                        except Exception:
                            if r in self._deferred: self._deferred.remove(r)
                            self.missed = [m for m in self.missed if m is not r.get('row')]
            finally:
                self._defer_busy = False

    def _reconsider_one(self, r):
        sl = next((x for x in self.S['SLEEVES'] if x['id'] == r['sl']['id']), None)
        t = pd.Timestamp(r['sg']['time']); t = t.tz_localize('UTC') if t.tzinfo is None else t
        if time.time() >= t.timestamp() + 2 * TF_SEC.get(r['sl']['tf'], 14400):   # its decision candle is gone
            self._defer_drop(r, 'signal candle closed while the book commission was pending'); return
        if sl is None: self._defer_drop(r, 'strategy slot removed'); return
        b = self.true_books(persist=False).get(TB.book_of(sl.get('key')))
        if b is not None and TB.cost_pending_only(b): return
        s, side, sg, fr = r['sym'], r['side'], r['sg'], r['frames']
        self.last_skip = ''; lk0 = getattr(self, '_last_lot_key', None)
        try:
            self._ml_direct, self._defer_cur = (sl['id'], s, side, str(sg.get('time'))), r   # OQ5: never counts against itself
            try: opened = self.open_lot(sl, s, side, sg, (fr or {}).get(s), self.equity())
            finally: self._ml_direct = self._defer_cur = None
        except Exception as e:
            self.err(f'entry {s} [{sl["id"]}] failed: {e}'); opened, self.last_skip = False, f'order failed: {e}'
        why = '' if opened else self.last_skip or 'order failed'
        if 'cost_pending' in why: return        # another fill's commission in flight: still deferred
        if not opened: self._defer_drop(r, why); return
        self._defer_unrow(r); self._save_aux('missed', self.missed)
        lk = getattr(self, '_last_lot_key', None)
        mst = 'taken' if lk != lk0 or self.last_skip != 'maker entry working' else 'pending'
        for hook in (lambda: self._audit_opened(sl, s, side, sg),          # observe-only: one failing never undoes the open
                     lambda: self._ml_decision(sl, s, side, sg, fr, mst, self.last_skip if mst == 'pending' else '', r['n'],
                                               lk if lk != lk0 else None),
                     lambda: self._shadow_signal(sl, s, side, sg, mst, self.last_skip if mst == 'pending' else '')):
            try: hook()
            except Exception as ex: log.warning(f'deferred entry opened; a decision record failed ({type(ex).__name__})')

    def reentry_lock(self, sl, sym, side, sg):
        """VWAPREV re-entry lock (Codex 6172827142 / 6173810806), ONLY for strategies registered with reentry_lock=True: an
        exit is associated with one candle-open t and only an entry decision for that same candle t is blocked; the next
        candle (open > t) is eligible. A cycle exit (exit_signal / time_exit) is decided on the closed decision candle and
        fills just after its close, so t = fill candle - TF; an intrabar exit (stop, take-profit, anything else or unknown)
        is associated with the candle it filled in. Per-side book: the opposite side is never locked. Source: the persisted
        trade history (closed time, exit_reason), so the lock survives restarts. Returns a reason or None."""
        if not (S.STRATEGIES.get(sl.get('key')) or {}).get('reentry_lock') or not sg or not sg.get('time'): return None
        tf_ms = TF_SEC.get(sl.get('tf'), 14400) * 1000
        try: dec_open = _utc_ms(sg['time'])                       # the decision candle's open (str(d.t), UTC)
        except Exception: return 'decision candle time unknown - re-entry lock cannot be checked'
        for h in reversed(self.history):
            if h.get('sleeve') == sl['id'] and h.get('symbol') == sym and h.get('side') == side and h.get('closed'):
                try: ex = _utc_ms(h['closed'])
                except Exception: return 'last exit time unknown - re-entry lock cannot be checked'
                ex_bar = ex // tf_ms * tf_ms
                t = ex_bar - tf_ms if h.get('exit_reason') in ('exit_signal', 'time_exit') else ex_bar
                if dec_open <= t:
                    return 're-entry lock: this coin/side already exited on this decision candle (contract: next candle only)'
                return None
        return None

    def entry_block(self, sl, sym, side, manual=False, size=None, sg=None, skip_pending=None):
        """One gate for every way a trade can be opened (automatic, 'Take now', trailing entry, manual). Returns a reason or None.
        size: dict(notional, risk) of the trade being opened (for the size-based risk rules); sg: the signal (pump guard).
        Risk-rule warnings of this call are left in self._rule_warns."""
        self._rule_warns = []
        st, Sg = self.state, self.S
        pb = self.persist_block()                                 # AUD-05 r2: a safety file cannot be saved -> no new risk
        if pb: return pb
        if not self.connected or self.error: return 'not connected to Binance'
        if self.exchange_state().get('state') == 'outage': return 'Binance outage - no new entries until it answers again'
        if not SYM_RE.match(sym or '') or sym not in self.rules: return f'{sym} is not tradable'
        if side not in ('LONG', 'SHORT'): return 'bad direction'
        if side == 'SHORT' and not self.hedge: return 'hedge mode off (shorts unavailable)'
        if st.get('halted'): return 'daily loss halt is active'
        if any(l['symbol'] == sym and l['side'] == side and l.get('stop_dirty') for l in st['lots'].values()):
            return 'an open trade on this coin is waiting for its stop to be confirmed'
        blk = self.stop_missing_block(sym)                         # AUD-04 (entries only, both sides: exits never consult it)
        if blk: return blk
        if f'{sym}|{side}' in self.untracked: return 'Binance holds an untracked position on this coin/side - resolve it first'
        if (sym, side) in self._unconfirmed_claims(): return 'an earlier entry on this coin/side is not confirmed yet'
        if manual:
            tb = self.tradfi_block(sl, sym, side, size, manual=True)    # TRADFI-01: oil / live / off / gold-family cap
            if tb: return tb
            return self._rules_block(sl, sym, side, size, manual=True)
        if Sg.get('ENTRIES_PAUSED'): return 'entries paused'
        if not Sg['SYMBOLS_ON'].get(sym, True): return 'coin switched off'
        if not sl.get('enabled', True): return 'strategy slot switched off'
        rb = self.scalp_block(sl) or self.candidate_block(sl, sym, skip_pending)   # BREADTH-01 B2 + SCALP-4 + FACTORY-CAND-01
        if rb: return rb
        tb = self.tradfi_block(sl, sym, side, size)                 # TRADFI-01 T3/T4: session, mapping, gold-family cap
        if tb: return tb
        held = [l for l in st['lots'].values() if l['sleeve'] == sl['id']]
        if any(l['symbol'] == sym for l in held): return 'already in a trade on this coin'
        if sg is not None:
            rl = self.reentry_lock(sl, sym, side, sg)
            if rl: return rl
        working = [p for k, p in st.get('pending_entries', {}).items() if p['sleeve'] == sl['id'] and k != skip_pending] + \
                  [r for r in st.get('resting_entries', {}).values() if r['sleeve'] == sl['id']]
        if any(p['symbol'] == sym for p in working): return 'an entry is already working on this coin'
        if len(held) + len(working) >= sl['max_pos']: return f"max positions reached ({sl['max_pos']})"
        tbb = self.true_book_block(sl, size, skip_pending, sym, side)   # TRUE-BOOK-01/03: book-wide + opposite-side funding
        if tbb: return tbb
        when = sl.get('when') or 'any'
        if when != 'any':
            try:
                rg = self.regime_now()
                if not rg.get(when): return f'regime: {S.regime_label(rg)} market'
            except Exception as e:
                return f'regime unknown ({e})'                 # a slot restricted to a regime does not trade blind
        sgk = sl.get('side_gate')
        if sgk:                                            # BTC4H-GATE-01: longs only above / shorts only below BTC 4h EMA200
            if sgk not in BG.SIDE_GATES: return f'unknown side gate {str(sgk)[:20]} (fail closed)'
            try:
                g = self.btc4h_gate_now()
            except Exception as e:
                return f'BTC 4h gate unknown ({e})'            # fail closed: a gated slot does not trade blind
            if not g['long' if side == 'LONG' else 'short']:
                return f"BTC 4h gate: {side.lower()}s off (BTC {'above' if g['long'] else 'below' if g['short'] else 'not yet ranked vs'} 4h EMA200)"
        pg = sl.get('pump_guard') or Sg.get('PUMP_GUARD') or {}
        if pg.get('max_candle_atr') and sg and sg.get('rng_atr', 0) > pg['max_candle_atr']:
            return f"pump guard: signal candle {sg['rng_atr']:.1f} ATR > {pg['max_candle_atr']}"
        if pg.get('btc_1h_pct'):
            try:
                mv = self.btc_move_1h()
                if mv > pg['btc_1h_pct']: return f"pump guard: BTC moved {mv:.1f}% in the last hour (> {pg['btc_1h_pct']}%)"
            except Exception as e: log.info(f'pump guard: BTC 1h data unavailable ({e})')
        return self._rules_block(sl, sym, side, size)

    def _ensure_leverage(self, sym, notional=None, risk=None):
        """Exchange leverage = the configured cap (bounded by what Binance allows for the coin). Failure blocks the entry,
        unless the read-only fallback below proves the entry is safe anyway (T03a: already within the cap; T03c: cross
        margin and the account-wide exposure proof of _exposure_check). Returns how the entry may go ahead:
        'set' (leverage set or already cached), 'within_cap' or 'exposure' (the above-cap exception); raises otherwise."""
        want = max(1, int(self.S['MAX_LEVERAGE']))
        if self._lev.get(sym) == want:
            try: current, _ = self._margin_state(sym); current = lev_num(current, 'current leverage', pos=True)
            except Exception: current = None
            if current is not None: self._lev_cur[sym] = current
            if current is not None and current <= want: return 'set'
            self._lev.pop(sym, None)                              # external/unknown change: prove or set it again
        cool = self._lev_cool.get(sym, 0)
        if cool > time.time():                                  # T03c: decided BEFORE any venue write or bracket fetch (r1 P3)
            mx = self._lev_max(sym, fetch=False)                # cached schedule only; cur <= coin max anyway
            return self._leverage_fallback(sym, min(want, mx) if mx else want, None, notional, risk, via='cooldown',
                                           wait=int(cool - time.time()))
        try: self.trade.set_margin_type(sym, 'CROSSED')        # cross is Binance's default; a refusal here is not a safety issue
        except Exception as e: log.info(f'{sym}: margin type not changed ({e})')
        mx = self._lev_max(sym)
        lev = min(want, mx) if mx else want
        try: self.trade.set_leverage(sym, lev)
        except Exception as e:                                  # transient testnet/API errors: one retry, then the fallback below
            self._lev_api_refused(sym, e)                       # every failed leverage request counts (runtime finding)
            log.info(f'{sym}: leverage retry after {e}'); time.sleep(1)
            try: self.trade.set_leverage(sym, lev)
            except Exception as e2:
                self._lev_api_refused(sym, e2)
                self._lev_cool[sym] = time.time() + LEV_REFUSAL_COOLDOWN_S
                return self._leverage_fallback(sym, lev, e2, notional, risk)   # proceeds only if proven safe (read-only)
        self._lev_cool.pop(sym, None)
        self._lev[sym] = want; self._lev_cur[sym] = lev
        return 'set'

    def _brackets(self, sym, fetch=True):
        """T03c r1. The coin's validated bracket schedule, cached LEV_BRACKET_TTL_S (static venue data). A failed, missing
        or malformed answer raises LevReject (never cached, never a stale schedule past its TTL). fetch=False: cache only."""
        c = self._brk.get(sym)
        if c and time.time() - c[0] < LEV_BRACKET_TTL_S: return c[1]
        if not fetch: return None
        if not hasattr(self.trade, 'leverage_brackets'): raise LevReject('brackets', 'leverage brackets unavailable')
        try: b = check_brackets(self.trade.leverage_brackets(sym))
        except Exception as e: raise LevReject('brackets', f'{sym} leverage brackets unavailable or malformed ({e})')
        self._brk[sym] = (time.time(), b)
        return b

    def _tier_block(self, sym, notional, px):
        """MAXQTY-01: reason text when the coin's position notional after this order would exceed what Binance allows at the
        leverage in use (feasibility.tier_notional_cap; Binance answers -2027), else None. Counted conservatively: every open
        lot of the coin (both sides) and every resting entry order of the coin (its full quantity, filled part included), each
        valued at the HIGHER of the current order price px and its own entry/limit price - never at a stale lower average
        (a price rise must not hide notional). Reduce-only exits never pass through here.
        #183 (Binance -2027 at 20:30 Cairo, 22 Oct): the schedule is FETCHED when the 1 h cache expired (cache-only made the
        gate silently disappear an hour into a run), an unavailable / unusable schedule REFUSES the entry (fail closed) and
        the cap is taken at the HIGHER of the configured leverage and the one Binance last reported for the coin."""
        try:                                                     # cached for LEV_BRACKET_TTL_S, re-fetched after it
            b = self._brackets(sym, fetch=hasattr(self.trade, 'leverage_brackets'))
        except LevReject as e:
            return f'leverage tier: {sym} bracket schedule unavailable - entry refused ({str(e)[:120]})'
        if not b: return None                                    # a client with no schedule source (older / offline fakes)
        try:
            lev = min(max(1, int(self.S['MAX_LEVERAGE'])), float(b[0]['lev']))
            cur = self._lev_cur.get(sym)
            if isinstance(cur, (int, float)) and math.isfinite(cur) and cur > lev: lev = float(cur)
            cap = F.tier_notional_cap(b, lev)
            if cap is None: return f'leverage tier: {sym} no bracket allows {lev:g}x - entry refused'
            px = float(px)
            held = sum(float(l['qty']) * max(px, float(l['avg'])) for l in self.state['lots'].values() if l['symbol'] == sym)
            held += sum(float(r['qty']) * max(px, float((r.get('plan') or {}).get('px') or 0.0))
                        for r in (self.state.get('resting_entries') or {}).values() if r.get('symbol') == sym)
            if held + notional <= cap: return None
            return (f'leverage tier: {sym} position {held + notional:,.0f} USDT would exceed the Binance maximum '
                    f'{cap:,.0f} USDT at {lev:g}x')
        except Exception as e:                              # noqa: BLE001  never raises into trading; never a silent pass
            return f'leverage tier: {sym} check failed - entry refused ({type(e).__name__})'

    def _lev_max(self, sym, fetch=True):
        """The coin's maximum initial leverage (first bracket), or None if unknown/invalid."""
        try:
            if hasattr(self.trade, 'leverage_brackets'):
                b = self._brackets(sym, fetch); mx = b[0]['lev'] if b else None
            else:
                mx = self.trade.leverage_max(sym) if fetch else None     # older client
            mx = float(mx) if mx is not None else None
            return int(mx) if mx is not None and math.isfinite(mx) and mx >= 1 else None
        except Exception:
            return None

    def _margin_state(self, sym):
        """(leverage, margin type 'CROSSED'/'ISOLATED'/None) as Binance reports the coin now. Read-only; None = unknown."""
        if hasattr(self.trade, 'margin_state'):
            ms = self.trade.margin_state(sym) or {}
            return ms.get('leverage'), ms.get('margin_type')
        return self.trade.current_leverage(sym), None          # older client: leverage only, margin type unknown

    def _exposure_check(self, sym, notional, risk):
        """T03c. Whether an entry is safe although the coin's exchange leverage stays above the cap. Returns (ok, why, numbers);
        numbers['check'] names the failed check. Any unknown, unconfirmed or invalid fact rejects (see _exposure_proof)."""
        try: return self._exposure_proof(sym, notional, risk)
        except LevReject as e: return False, str(e), dict(e.numbers, check=e.check)

    def _exposure_proof(self, sym, notional, risk):
        """T03c (round 1). Under CROSS margin the coin's leverage setting only changes the margin Binance reserves; the size
        is capped by the bot and liquidation is account-wide. The entry is proven safe only from a FRESH exchange snapshot
        (account, every position on every symbol and side, every open order), and only if ALL hold:
          reconcile    - no untracked position, no unconfirmed order, every exchange position matches the bot's lots
                         (a bot maker entry still working may explain extra quantity);
          stops        - every lot has a confirmed exchange stop: stop_id set, not dirty, open on Binance on the right
                         symbol/side and covering the lot's quantity;
          working      - no exposure-increasing order is working on Binance other than the bot's own maker entries;
          effective    - (gross current notional of all positions + reserved exposure + this entry) / totalMarginBalance
                         <= MAX_LEVERAGE. Reserved: bot maker entries working, DCA safety orders not filled yet, pyramid
                         adds left, and active grids (full-fill notional);
          worst case   - every position moves from its CURRENT mark to its stop (loss x LEV_STOP_SLIP), every reserved
                         order fills and stops out, and this entry stops out (x LEV_STOP_SLIP). totalMarginBalance already
                         holds the unrealized P&L, so the projected balance is margin balance minus those mark-to-stop
                         losses. Maintenance = totalMaintMargin + the bracket increase (notional * mmr - cum of the tier,
                         aggregate both sides) from each symbol's current to its worst-case notional. Ratio <= 50%.
        Every input and derived value must be finite and in range. Raises LevReject; returns (True, why, numbers)."""
        cap = lev_num(self.S['MAX_LEVERAGE'], 'leverage cap', pos=True)
        if notional is None or risk is None: raise LevReject('entry_size', 'entry size unknown')
        notional = lev_num(notional, 'entry notional', pos=True); risk = lev_num(risk, 'entry risk')
        st, slip = self.state, LEV_STOP_SLIP
        lots = list(st['lots'].values())
        rest = list((st.get('resting_entries') or {}).values())
        grids = [g for g in (st.get('grids') or {}).values() if isinstance(g, dict)]
        if self.untracked: raise LevReject('reconcile', f'Binance holds an untracked position ({next(iter(self.untracked))})')
        for l in lots:
            if l.get('pending') or l.get('force_close'):
                raise LevReject('reconcile', f"an order on {l.get('symbol')} {l.get('side')} is still unconfirmed")
        if any(g.get('op') for g in grids): raise LevReject('reconcile', 'a grid order is still unconfirmed')
        # ---- the lots themselves: numeric fields and a known stop
        for l in lots:
            s_ = l.get('stop')
            if isinstance(s_, bool) or not isinstance(s_, (int, float)) or not math.isfinite(s_) or s_ <= 0:
                raise LevReject('stops', 'an open lot has no known stop')
            if l.get('side') not in ('LONG', 'SHORT') or not l.get('symbol'): raise LevReject('numeric', 'an open lot is malformed')
            lev_num(l.get('qty'), f"{l['symbol']} lot quantity", pos=True); lev_num(l.get('avg'), f"{l['symbol']} lot entry", pos=True)
        # ---- fresh exchange snapshot (read-only)
        acc = self.trade.account() or {}
        if not isinstance(acc, dict) or 'totalMarginBalance' not in acc or 'totalMaintMargin' not in acc:
            raise LevReject('account', 'account margin data unavailable')
        bal = lev_num(acc['totalMarginBalance'], 'account margin balance', pos=True)
        mm = lev_num(acc['totalMaintMargin'], 'account maintenance margin')
        try: rows, orders, marks = self.trade.position_risk(), self.trade.open_orders_all(), self.trade.marks()
        except Exception as e: raise LevReject('snapshot', f'exchange positions/orders unavailable ({e})')
        pos = {}                                                 # (sym, side) -> [qty, notional, mark]
        for r in rows or []:
            if not isinstance(r, dict) or r.get('side') not in ('LONG', 'SHORT') or not r.get('symbol'):
                raise LevReject('snapshot', 'malformed position row')
            q = lev_num(r.get('qty'), f"{r['symbol']} position quantity")
            if q == 0: continue
            mk = lev_num(r.get('mark'), f"{r['symbol']} mark price", pos=True)
            nt = max(lev_num(r.get('notional'), f"{r['symbol']} position notional"), q * mk)
            p_ = pos.setdefault((r['symbol'], r['side']), [0.0, 0.0, mk]); p_[0] += q; p_[1] += nt; p_[2] = mk
        def mark_of(s):
            for sd_ in ('LONG', 'SHORT'):
                if (s, sd_) in pos: return pos[(s, sd_)][2]
            return lev_num((marks or {}).get(s), f'{s} mark price', pos=True)
        # ---- reconcile engine lots with the exchange
        groups, resting = {}, {}
        for l in lots: groups.setdefault((l['symbol'], l['side']), []).append(l)
        for rec in rest:                                         # only the FILLED part of a maker entry may exist on Binance
            k_ = (rec.get('symbol'), rec.get('side'))
            q_ = lev_num(rec.get('qty'), f'{k_[0]} maker entry quantity', pos=True)
            f_ = lev_num(rec.get('filled', 0.0), f'{k_[0]} maker entry filled quantity')
            if f_ > q_ + 1e-12: raise LevReject('numeric', f'{k_[0]} maker entry filled more than its quantity')
            resting[k_] = resting.get(k_, 0.0) + f_
        for k_ in set(pos) | set(groups):
            have = pos.get(k_, [0.0])[0]; exp = sum(l['qty'] for l in groups.get(k_, []))
            tol = self._qty_tol(float((self.rules.get(k_[0]) or {}).get('step', 1e-9)))
            extra = have - exp - resting.get(k_, 0.0)                  # dust above the lots is tolerated, as reconcile() does
            if have < exp - tol or (extra > tol and not extra < self._dust_cap(k_[0], mark_of(k_[0]))):
                raise LevReject('reconcile', f'{k_[0]} {k_[1]}: Binance holds {have:g}, the bot expects {exp:g}')
        # ---- every lot has a confirmed exchange stop
        by_tag = {o.get('tag'): o for o in (orders or []) if isinstance(o, dict) and o.get('tag')}
        per_order = {}                                           # stop order tag -> [lot qty it must cover, lots, step]
        for l in lots:
            nm = f"{l['symbol']} {l['side']}"
            if l.get('stop_dirty') or not l.get('stop_id'): raise LevReject('stops', f'{nm}: stop not confirmed yet')
            o = by_tag.get(l['stop_id'])
            if o is None: raise LevReject('stops', f"{nm}: stop {l['stop_id']} is not open on Binance")
            closing = 'SELL' if l['side'] == 'LONG' else 'BUY'
            if o.get('symbol') != l['symbol'] or o.get('side') != closing or o.get('position_side') not in (l['side'], 'BOTH'):
                raise LevReject('stops', f"{nm}: stop {l['stop_id']} does not protect this position")
            if (o.get('order_type') != 'STOP_MARKET' or o.get('working_type') != 'MARK_PRICE'
                    or o.get('status') not in ('NEW', 'ACCEPTED') or o.get('close_position') is not False):
                raise LevReject('stops', f"{nm}: stop {l['stop_id']} has the wrong type or trigger basis")
            step = float((self.rules.get(l['symbol']) or {}).get('step', 1e-9))
            if lev_num(o.get('qty'), f'{nm} stop quantity') < l['qty'] - self._qty_tol(step):
                raise LevReject('stops', f'{nm}: stop covers less than the position')
            tick = float((self.rules.get(l['symbol']) or {}).get('tick', 1e-8))
            if abs(lev_num(o.get('stop_price'), f'{nm} stop price', pos=True) - l['stop']) > tick * 1.001 + 1e-12:
                raise LevReject('stops', f"{nm}: stop on Binance is at {o.get('stop_price')}, the bot expects {l['stop']}")
            c_ = per_order.setdefault(l['stop_id'], [0.0, 0, step]); c_[0] += l['qty']; c_[1] += 1
        for tag, (need, n_lots, step) in per_order.items():     # one stop ORDER can protect only up to its own size
            if need > lev_num(by_tag[tag].get('qty'), 'stop quantity') + self._qty_tol(step):
                raise LevReject('stops', f'stop {tag} is shared by {n_lots} lots ({need:g}) but covers only {by_tag[tag].get("qty")}')
        # ---- working orders that could add exposure: only the bot's own maker entries (reserved below)
        bot_cids = {rec.get('cid') for rec in rest if rec.get('cid')}
        stop_tags = {l['stop_id'] for l in lots}
        for o in by_tag.values():
            if o['tag'] in stop_tags or o.get('reduce_only'): continue
            ps, sd_ = o.get('position_side'), o.get('side')
            if not (ps == 'BOTH' or (ps == 'LONG' and sd_ == 'BUY') or (ps == 'SHORT' and sd_ == 'SELL')): continue
            if o.get('client_id') and o.get('client_id') in bot_cids: continue
            raise LevReject('working_orders', f"an order on {o.get('symbol')} that can add exposure is working on Binance (not a bot entry)")
        def move(sd, mk, stop):
            """Worst loss per unit from the current mark to the stop, slippage included. A stop already through the mark
            gives no gain: it is charged its distance from the mark as slippage instead (0 when exactly at the mark)."""
            d = sd * (mk - stop)
            return d * slip if d > 0 else abs(d)
        # ---- reserved exposure: (symbol, side, notional, worst loss incl. slippage); side None = may be either (grids)
        res, filled_parts, unprotected = [], [], []
        for rec in rest:
            q = lev_num(rec['qty'], 'maker entry quantity', pos=True); plan = rec.get('plan') or {}
            f_ = lev_num(rec.get('filled', 0.0), 'maker entry filled quantity')
            dist = lev_num(plan.get('stop_dist'), 'maker entry stop distance', pos=True)
            px0 = lev_num(rec.get('price') or plan.get('px'), 'maker entry price', pos=True)
            sd = 1 if rec['side'] == 'LONG' else -1
            if f_ > 0:                                           # already filled: a position with NO stop yet (it gets one as a lot)
                fill = lev_num(rec.get('cost'), 'maker entry cost') / f_ if rec.get('cost') else px0
                filled_parts.append((rec['symbol'], sd, f_, fill - sd * dist))
                unprotected.append(f"{rec['symbol']} {rec['side']} {f_:g}")
            if q - f_ > 0:
                px = max(px0, mark_of(rec['symbol']))
                res.append((rec['symbol'], rec['side'], (q - f_) * px, (q - f_) * dist * slip))
        for l in lots:
            if l.get('manual'): continue                         # manual trades get no adds
            sd = 1 if l['side'] == 'LONG' else -1; s = l['symbol']
            if l.get('levels'):
                for k in range(int(lev_num(l.get('dca', 0), 'DCA step')), len(l['levels'])):
                    q = lev_num(l.get('q0'), 'DCA base quantity', pos=True) * lev_num(l['w'][k], 'DCA weight', pos=True)
                    lv = lev_num(l['levels'][k], 'DCA level', pos=True)
                    res.append((s, l['side'], q * max(lv, mark_of(s)), q * abs(lv - l['stop']) * slip))
            py = (l.get('mgmt') or {}).get('pyramid')
            if py:
                left = int(lev_num(py.get('n'), 'pyramid adds')) - int(lev_num(l.get('adds', 0), 'pyramid adds done'))
                q = lev_num(l.get('q0'), 'pyramid base quantity', pos=True) * lev_num(py.get('frac'), 'pyramid fraction')
                for j in range(max(0, left)):
                    pj = lev_num(l.get('next_add'), 'pyramid level', pos=True) + sd * j * lev_num(py.get('step_r'), 'pyramid step') * lev_num(l.get('R'), 'lot R')
                    res.append((s, l['side'], q * max(pj, mark_of(s)), q * max(0.0, sd * (pj - l['stop'])) * slip))
        for g in grids:
            m, k = g.get('metrics') or {}, 2 if g.get('mode') == 'neutral' else 1
            try: rm = GRID.risk_metrics(g)                   # AUD-05 r5: recomputed from the cells - a persisted metric can
            except Exception: rm = {}                        # only raise the reservation, never lower it
            nt = max(lev_num(m.get('max_notional'), 'grid notional'), float(rm.get('max_notional') or 0.0))
            wl = max(lev_num(m.get('worst_loss_usd'), 'grid worst loss'), float(rm.get('worst_loss_usd') or 0.0))
            res.append((g.get('sym'), None, k * nt, k * wl * slip))
        # ---- current notional, mark-to-stop losses, worst-case notional per symbol
        ncur, nws, loss_lots = {}, {}, 0.0
        for (s, _), (q, nt, mk) in pos.items(): ncur[s] = ncur.get(s, 0.0) + nt
        nws.update(ncur)
        held = [(l['symbol'], 1 if l['side'] == 'LONG' else -1, l['qty'], l['stop']) for l in lots] + filled_parts
        for s, sd, q, stop in held:                              # lots and filled maker parts: current mark -> stop
            mv = move(sd, mark_of(s), stop)
            loss_lots += q * mv
            if sd == -1: nws[s] = nws.get(s, 0.0) + q * mv     # a short's notional grows to its stop
        for s, side, nt, ls in res:                              # reserved orders: notional, and a short grows to its stop
            nws[s] = nws.get(s, 0.0) + nt + (ls if side != 'LONG' else 0.0)
        nws[sym] = nws.get(sym, 0.0) + notional + risk * slip
        maint_add = 0.0
        for s, n_ in nws.items():
            if n_ <= ncur.get(s, 0.0) + 1e-9: continue
            b = self._brackets(s)
            try: maint_add += bracket_maint(b, n_) - bracket_maint(b, ncur.get(s, 0.0))
            except ValueError as e: raise LevReject('brackets', f'{s}: {e}')
        loss_res = sum(x[3] for x in res)
        gross = sum(p_[1] for p_ in pos.values()) + sum(x[2] for x in res) + notional
        eff = gross / bal
        left = bal - loss_lots - loss_res - risk * slip
        maint = mm + maint_add
        open_risk = sum(lev_num(self._lot_risk(l), 'lot risk') for l in lots)    # entry-to-stop risk: reported, not the margin basis
        for v, nm in ((gross, 'gross notional'), (eff, 'effective leverage'), (maint, 'maintenance margin'),
                      (loss_lots, 'loss to stops'), (loss_res, 'reserved loss'), (maint_add, 'bracket maintenance')):
            lev_num(v, nm)
        lev_num(left, 'balance after stops', lo=-math.inf)
        worst = maint / left if left > 0 else None
        n = dict(effective_leverage=_fin(eff, 2), worst_margin_ratio=_fin(worst), margin_balance=_fin(bal, 2),
                 balance_after_stops=_fin(left, 2), maint_after_stops=_fin(maint, 2), gross_notional=_fin(gross, 2),
                 reserved_notional=_fin(sum(x[2] for x in res), 2), loss_to_stops=_fin(loss_lots + loss_res + risk * slip, 2),
                 open_risk=_fin(open_risk, 2), positions=len(pos))
        if unprotected:
            raise LevReject('unprotected', f'a maker entry has a filled part without a stop yet ({unprotected[0]})', n)
        if eff > cap: raise LevReject('effective_leverage', f'account effective leverage {eff:.1f}x would exceed the {cap:g}x cap', n)
        if worst is None or worst > LEV_MARGIN_RATIO_MAX:
            raise LevReject('worst_margin_ratio', f"worst-case margin ratio {'over 100%' if worst is None else f'{worst:.0%}'} "
                            f'if every stop fills is above {LEV_MARGIN_RATIO_MAX:.0%}', n)
        return True, 'cross margin, within the leverage cap and the worst-case margin limit', dict(n, check=None)

    def _lev_api_refused(self, sym, err):
        """Count ONE failed leverage request (POST refused or unanswered) in lev_refusals[sym].api_refusals and keep its error:
        last_api_error/_time (+ the last_error alias) and last_api_errors (the most recent two, so a try + retry keeps both)."""
        r = self.lev_refusals.setdefault(sym, dict(count=0, proceeded=0, skipped=0))
        for k in ('by_exposure', 'cooldown_checks', 'api_refusals'): r.setdefault(k, 0)
        now = now_utc().isoformat(timespec='seconds'); msg = str(err)[:160]
        r['api_refusals'] += 1
        r['last_api_error'] = r['last_error'] = msg; r['last_api_time'] = now
        r['last_api_errors'] = (list(r.get('last_api_errors') or []) + [dict(time=now, error=msg)])[-2:]

    def _leverage_fallback(self, sym, lev, err, notional=None, risk=None, via='refused', wait=None):
        """T03a/T03c. Binance refused the leverage change (testnet answers -1000 on some coins; mainnet can refuse too, e.g.
        with open orders or venue rules), or refused it recently (via='cooldown': no POST was sent). Read-only checks decide:
        proceed if the coin is already at or below the cap (T03a), or if the exposure proof accepts the entry under cross
        margin (T03c); otherwise raise, so the entry is skipped exactly as before. Returns 'within_cap' or 'exposure'.
        lev_refusals[sym]: count = decisions (proceeded + skipped), api_refusals = EVERY failed leverage request, counted by
        _lev_api_refused at each attempt (a try + retry = 2; last_api_error/_time, last_error alias, last_api_errors = last
        two), cooldown_checks = decisions without a POST, and the last decision: outcome ('went_ahead'|'skipped'), reason (code), detail (text), via, exposure numbers."""
        r = self.lev_refusals.setdefault(sym, dict(count=0, proceeded=0, skipped=0))
        for k in ('by_exposure', 'cooldown_checks', 'api_refusals'): r.setdefault(k, 0)
        now = now_utc().isoformat(timespec='seconds')
        r['count'] += 1                                         # every decision (= proceeded + skipped), as in T03a
        if via == 'cooldown':
            r['cooldown_checks'] += 1
            head = f'leverage {lev}x refused recently (no new request during the cooldown)'   # stable; seconds: cooldown_left
        else:                                                   # the failed requests were already counted at each attempt
            head = f'leverage {lev}x refused ({err})'
        r.update(last_time=now, via=via, cooldown_left=wait if via == 'cooldown' else None, cap=lev, current=None,
                 margin_type=None, accepted=None, exposure=None)
        cur = mtype = None; read_err = None
        try: cur, mtype = self._margin_state(sym)
        except Exception as e3: read_err = str(e3)[:120]; log.info(f'{sym}: current leverage unavailable ({e3})')
        if cur is not None:
            try: cur = lev_num(cur, 'current leverage', pos=True)
            except LevReject: read_err, cur = f'invalid current leverage {cur!r}', None
            else: cur = int(cur) if cur == int(cur) else cur
        r.update(current=cur, margin_type=mtype if mtype in ('CROSSED', 'ISOLATED') else None)
        if cur is not None: self._lev_cur[sym] = cur          # #183: the tier cap follows the leverage really in use

        def done(ok, reason, detail):
            r.update(outcome='went_ahead' if ok else 'skipped', reason=reason, detail=str(detail)[:200])
            r['proceeded' if ok else 'skipped'] += 1
            if ok: return
            raise RuntimeError(f'{head}; {detail}')

        if cur is not None and cur >= 1 and cur <= lev:
            r['accepted'] = 'within_cap'
            log.warning(f'{sym}: {head}; the coin is already at {cur}x <= cap - entry proceeds')
            done(True, 'within_cap', f'the coin is already at {cur}x, within the {lev}x cap')
            return 'within_cap'
        if cur is None:
            done(False, 'leverage_unknown', 'current leverage unknown' + (f' ({read_err})' if read_err else ''))
        if mtype != 'CROSSED':
            done(False, 'margin_isolated' if mtype == 'ISOLATED' else 'margin_unknown',
                 f'current leverage {cur}x is above the {lev}x cap and the margin type is {mtype or "unknown"} (not cross)')
        try: ok, why, n = self._exposure_check(sym, notional, risk)
        except Exception as e4: ok, why, n = False, f'exposure check failed ({e4})', dict(check='error')
        r['exposure'] = dict({k: (_fin(v) if isinstance(v, float) else v) for k, v in n.items()}, ok=ok, why=str(why)[:200])
        if ok:
            r['by_exposure'] += 1; r['accepted'] = 'exposure'
            log.warning(f'{sym}: {head}; the coin stays at {cur}x but the entry is safe: {why} {n}')
            done(True, 'exposure_ok', why)
            return 'exposure'
        done(False, 'exposure_rejected', f'current leverage {cur}x is above the {lev}x cap and {why}')

    def _lev_exception_block(self, sym, flagged=False):
        """T03c r1. While a coin trades through the above-cap exception (its Binance leverage stayed above the cap), every
        exposure-increasing follow-up order on it - DCA/pyramid adds, grid adds, the maker entry's market fallback/remainder -
        is paused: the exception proof covered only the entry it admitted. The pause ends once the bot set the leverage
        since, or a read-only check (at most once per LEV_EXC_RECHECK_S) shows the coin at or below the cap.
        flagged: the caller's own order came through the exception (e.g. a maker plan). Returns a reason or None."""
        lots = [l for l in self.state['lots'].values() if l.get('symbol') == sym and l.get('lev_exception')]
        if not (flagged or lots): return None
        want = max(1, int(self.S['MAX_LEVERAGE']))
        back = self._lev.get(sym) == want
        if not back and not self.dry and time.time() - self._lev_exc_chk.get(sym, 0) >= LEV_EXC_RECHECK_S:
            self._lev_exc_chk[sym] = time.time()
            try:
                cur, _ = self._margin_state(sym)
                back = cur is not None and 1 <= lev_num(cur, 'current leverage', pos=True) <= want
            except Exception as e: log.info(f'{sym}: leverage re-check unavailable ({e})')
        if back:
            for l in lots: l.pop('lev_exception', None)
            return None
        return (f'{sym} leverage on Binance is still above your {want}x cap (entered through the cross-margin exception) '
                f'- orders that add exposure are paused until it is back within the cap')

    def open_lot(self, sl, sym, side, sg, df, eq, risk=None, manual=False, stop_atr=None, tp_r=None, ctrl=True):
        block = self.entry_block(sl, sym, side, manual, sg=sg)
        if block:
            self.last_skip = block
            if manual: raise ValueError(block)
            return False
        r = self.rules[sym]
        g = dict(self.mgmt(sl)) if sl else {}
        if manual:
            g = dict(stop_atr=stop_atr or 2.5)
            if tp_r: g['tp_r'] = tp_r
        sd = 1 if side == 'LONG' else -1
        book_mode = bool(not manual and not self.live and self.S.get('PAPER_BOOKS') is True)
        if sl and sl.get('id') in CANDIDATE_SLOTS: book_mode = False   # FACTORY-CAND-01: its own share basis, no book
        book = PB.book_for(sl.get('key')) if book_mode else None
        sleeve_eq = PB.allocation(eq, self.S.get('PAPER_BOOK_CAP') or 2000.0) if book_mode else (eq if manual else eq * sl['share'])
        if book_mode and self._tb_on():                 # TRUE-BOOK-01: the book's own NAV, never account equity / 5
            book = TB.book_of(sl.get('key'))
            b = self.true_books().get(book) if book else None
            if b is None:
                self.last_skip = f"true books: strategy {sl.get('key')} has no book"; return False
            sleeve_eq = float(max(b['nav_worse'], 0))
        risk = risk if risk is not None else sl['risk'] * self.kelly_mult(sl) * self.governor_mult()
        risk_usd = sleeve_eq * risk
        if 'dca' in g:                                  # martingale DCA: a hard basket stop is mandatory, depth/scale bounded
            dc = g['dca']
            if not dc.get('stop_atr') or dc['stop_atr'] <= 0:
                self.last_skip = 'DCA basket without a hard stop (stop_atr) is not allowed'; return False
            if not (1 <= int(dc.get('n', 0)) <= 8 and 1.0 <= float(dc.get('scale', 1)) <= 3.0):
                self.last_skip = 'DCA settings out of range (n 1-8, scale 1-3)'; return False
        # CTRL-01-LITE: automatic entries only (ctrl=False for 'Take now'; manual trades never). factor <= 1 always.
        ce = self.ctrl_now() if ctrl and not manual and sl else None
        factor = 1.0 if ce is None else ce['long_factor' if side == 'LONG' else 'short_factor']
        if factor <= 0:
            self.last_skip = (f"control: direction bias {ce['bias_label']} disables {side.lower()} entries "
                              f"(long x{ce['long_mult']:g} / short x{ce['short_mult']:g})")
            self._ctrl_log('reject', sl, sym, side, ce, factor, self.last_skip)
            return False
        base_risk_usd = risk_usd
        risk_usd = base_risk_usd * factor                # the risk-sized position scales; the stop below does not
        px = self.trade.marks().get(sym) if not self.dry else sg['close']
        atr = sg['atr']
        open_notional = sum(l['qty'] * l['avg'] for l in self.state['lots'].values()
                            if (l.get('book') == book if book_mode
                                else l['sleeve'] == ('MAN' if manual else sl['id'])))
        if book_mode and self._tb_on():                 # TRUE-BOOK-01: lots + working entries of the book (as the gate counts)
            open_notional = float(self.true_books()[book]['notional'])
        lev_room = max(0.0, self.S['MAX_LEVERAGE'] * sleeve_eq - open_notional) / px

        def _size(ru):
            z_ = F.risk_qty(g, ru, px, atr, sd)          # BT02: shared sizing (DCA basket or stop_atr), same formula as before
            return z_, F.size_check(z_['qty'], min(z_['qty'], lev_room), px, r)   # leverage cap applies to manual trades too
        z, d = _size(risk_usd)                           # BT02: THE shared exchange-filter check - floors to the step, never rounds up
        qty, stop, R = d['qty'], z['stop'], z['R']
        qty_raw = z['qty']
        if factor != 1.0:                                # what the same entry would have been without the control
            zb, db = _size(base_risk_usd)
            if not d['ok'] and db['ok'] is not False:
                self.last_skip = (f"control: scaled size {qty:g} below Binance minimum - skipped, never rounded up "
                                  f"(would have been {db['qty']:g})")
                self._ctrl_log('reject', sl, sym, side, ce, factor, self.last_skip, base_qty=db['qty'], qty=qty)
                return False
            if d['ok'] is not False and db['ok'] is not False:
                blk0 = self.entry_block(sl, sym, side, manual, sg=sg, size=dict(notional=db['qty'] * px,
                                        risk=base_risk_usd * db['qty'] / zb['qty'] if zb['qty'] else 0))
                if blk0:                                 # the control never lets through what the baseline would refuse
                    self.last_skip = blk0
                    return False
                if qty != db['qty']:
                    self._ctrl_log('scale', sl, sym, side, ce, factor, f'size {db["qty"]:g} -> {qty:g}', base_qty=db['qty'], qty=qty)
        if not d['ok']:
            log.info(f"SKIP {sym} [{sl['id'] if sl else 'MAN'}] size {qty} {'above Binance maximum' if d['code'] == 'above_max_qty' else 'below Binance minimum'}")
            # same texts as feasibility.REASON_* (kept literal here: the trade-audit reason scan reads them from this file)
            self.last_skip = ('leverage cap reached for this slot' if d['code'] == 'leverage_cap'
                              else 'size above Binance maximum order quantity (lower capital or risk)' if d['code'] == 'above_max_qty'
                              else 'size below Binance minimum (raise capital or risk)')
            return False
        block = self.entry_block(sl, sym, side, manual, size=dict(notional=qty * px, risk=risk_usd * qty / qty_raw if qty_raw else 0), sg=sg)
        if block:
            self.last_skip = block
            if manual: raise ValueError(block)
            return False
        if not manual and self.S.get('FEE_EDGE_GATE') is True:
            actual_risk = risk_usd * qty / qty_raw if qty_raw else 0.0
            # Conservative and deterministic: assume both fills are taker plus the audit's adverse slippage on each side.
            # A maker fill can only improve this estimate; a maker->market fallback therefore cannot invalidate the gate.
            round_trip = qty * px * (2 * FEE_EST + 2 * TA.EXEC_SLIP_BPS / 1e4)
            mult = float(self.S.get('FEE_EDGE_MULT') or 3.0)
            if actual_risk <= mult * round_trip:
                self.last_skip = (f'fee_edge: stop risk ${actual_risk:.2f} does not cover {mult:g}x conservative '
                                  f'round-trip cost ${round_trip:.2f}')
                return False
        warns = list(self._rule_warns)
        reason = 'manual' if manual else 'signal'
        if not manual and self.S.get('AI_FILTER'):
            if df is None: df = self.candles(sym, sl['tf'])
            last = df.tail(12)[['o', 'h', 'l', 'c']].round(6).values.tolist() if df is not None else []
            try: funding = self.data.premium(sym)['lastFundingRate']
            except Exception: funding = 'n/a'
            dec, why, meta = review(dict(self.cfg, AI_FILTER='on'), sym, f"{sl['name']} {side}", dict(sg, e20=float(df.e20.iloc[-1]), e50=float(df.e50.iloc[-1]),
                                    e200=float(df.e200.iloc[-1]), st_dir=int(df.st.iloc[-1]), ret42=float(df.ret42.iloc[-1]), ret180=float(df.ret180.iloc[-1])),
                                    last, funding, tf=sl.get('tf', '4h'), side=side)
            log.info(f'AI review {sym} {side} [{sl["id"]} {sl.get("tf", "4h")}]: {dec} - {why} | {meta}')
            if dec == 'skip' and meta.get('failed'):     # AIREL-01: fail-closed policy - an unusable review, not a veto
                self.last_skip = why
                return False
            if dec == 'skip':
                self.log_trade(time=sg['time'], event='ai_veto', sleeve=sl['id'], symbol=sym, side=side, qty=qty, price=px, note=why)
                self.last_skip = f'Claude review vetoed: {why}'
                return False
            reason = why
        if self.dry:
            log.info(f'[dry] would open {side} {qty} {sym} stop {stop:.6g}'); return True
        try:
            how = self._ensure_leverage(sym, notional=qty * px, risk=risk_usd * qty / qty_raw if qty_raw else None)
        except Exception as e:
            self.last_skip = f'could not set leverage/margin on Binance: {e}'
            log.warning(f'{sym}: {self.last_skip}')
            if manual: raise ValueError(self.last_skip)
            return False
        tb = self._tier_block(sym, qty * px, px)              # MAXQTY-01: Binance -2027 refused locally, nothing sent
        if tb:
            self.last_skip = tb
            if manual: raise ValueError(tb)
            return False
        for w_ in warns:                                 # risk rules in 'warn' mode: logged, the trade still goes ahead
            log.warning(f'RISK WARNING {sym} {side}: {w_}')
            if sl and not manual: self.miss(sl, sym, side, sg, 'WARNING: ' + w_, kind='warning')
        plan = dict(sl=None if manual else {k: sl[k] for k in ('id', 'key', 'tf', 'name', 'share') if k in sl}, sym=sym, side=side, qty=qty,
                    qty_raw=qty_raw, stop_dist=abs(px - stop), atr=atr, g=g, risk_usd=risk_usd, eq=eq, manual=manual, reason=reason, px=px,
                    sg=dict(time=sg.get('time'), close=sg.get('close')), book=book,
                    book_eq=sleeve_eq if book_mode else None)
        if how == 'exposure': plan['lev_exception'] = True     # T03c r1: no adds / market remainder until leverage is within the cap
        if not manual and self.S.get('ENTRY_ORDER') == 'maker' and how != 'exposure':
            return self._maker_start(plan)
        return self._market_entry(plan)

    def ctrl_now(self):
        """CTRL-01-LITE: the effect of the saved controls (ctrl_effect - the same function the panel previews)."""
        b, k = ctrl_norm(self.S.get('CTRL_BIAS'), self.S.get('CTRL_RISK'))
        return ctrl_effect(b, k)

    def ctrl_status(self):
        b, k = ctrl_norm(self.S.get('CTRL_BIAS'), self.S.get('CTRL_RISK'))
        sls = self.S.get('SLEEVES') or []
        return dict(bias=b, risk=k, current=ctrl_effect(b, k, sls), table=ctrl_table(sls),
                    bias_levels=[[x, v[0]] for x, v in CTRL_BIAS.items()], risk_levels=[[x, v[0]] for x, v in CTRL_RISK.items()])

    def paper_books_status(self):
        eq = self.last_eq or 0.0
        cap = self.S.get('PAPER_BOOK_CAP') or 2000.0
        view = []
        for lot in self.state.get('lots', {}).values():
            row = dict(lot)
            mark, stop = (self.marks or {}).get(lot.get('symbol')), lot.get('stop')
            if mark is not None and stop is not None:
                sd = 1 if lot.get('side') == 'LONG' else -1
                row['risk_current'] = max(0.0, sd * (float(mark) - float(stop)) * float(lot.get('qty') or 0))
            view.append(row)
        return dict(enabled=self.S.get('PAPER_BOOKS') is True and not self.live, shared_account=True,
                    note='books share Binance margin; attribution is separate, liquidation is account-wide',
                    target_total=round(5 * float(cap), 2), effective_total=round(5 * PB.allocation(eq, cap), 2),
                    books=PB.summary(eq, cap, view, self.history),
                    candidates=CD.summary(self.S.get('SLEEVES'), view, self.history, self.state.get('candidate_disabled')))

    # ------------------------------------------------------------ RUN-PACK-01 / BOOK-LEDGER-01 (PAPER books, observe only)
    # Evidence never feeds trading: self.history keeps its 3000-row trading window untouched; the open cohort's closed rows
    # live in their own append-only cohort_rows.jsonl (self.cohort_rows), which only the ledger and the pack read.
    COHORT_CODE = ('engine.py', 'strategies.py', 'paper_books.py', 'book_ledger.py', 'backtest.py',
                   'candidate_activation.py', 'btc_gate.py')        # BTC4H-GATE-01: the gate decides entry eligibility
    COHORT_VOLATILE = ('CAP_ADJ', 'CAP_CYCLES', 'CAP_SINCE')
    BOUNDARY_BUSY = ('lots', 'pending_entries', 'resting_entries', 'unconfirmed_entries', 'grids')

    def _books_on(self):
        return self.S.get('PAPER_BOOKS') is True and not self.live

    def _settings_allow(self):
        return sorted(k for k in set(GLOBAL_DEFAULTS) | {'SLEEVES', 'schema_version'} if not k.startswith('TELEGRAM'))

    def _settings_snapshot(self):
        """The causal settings a cohort is judged under (allow-listed, non-secret, without capital bookkeeping)."""
        out = RP.sanitize_settings(self.S, [k for k in self._settings_allow() if k not in self.COHORT_VOLATILE])
        if any(k in self.S for k in CA.OWNED_KEYS):
            out['CANDIDATE_ACTIVATION_EVIDENCE'] = CA.cohort_snapshot(self.S)
        return out

    def _cohort_identity(self):
        here = os.path.dirname(os.path.abspath(__file__))
        try: code = RP.code_sha([os.path.join(here, f) for f in self.COHORT_CODE])
        except OSError: code = None
        return dict(code_sha=code, settings_sha=RP.sha256_doc(self._settings_snapshot())[:16],
                    book_version=BL.book_version(), fee_model_sha=RP.sha256_doc(dict(FEE_EST=FEE_EST))[:16],
                    book_cap=float(self.S.get('PAPER_BOOK_CAP') or 2000.0))

    def _cohort_drift_now(self, rec):
        now_id = dict(self._cohort_identity())
        if not rec.get('seq'): now_id['started_utc'] = self.S.get('CAP_SINCE')     # cohort 0 began at CAP_SINCE
        out = RP.drift(rec, **now_id)
        if 'code_sha' in out and None in (now_id.get('code_sha'), rec.get('code_sha')):   # COHORT-SHA-01: one side could
            out[out.index('code_sha')] = 'code_sha_unavailable'   # not read its sources - not a proven code change; say which
        snap = self.state.get('cohort_settings')
        if not isinstance(snap, dict) or RP.sha256_doc(snap)[:16] != rec.get('settings_sha'): out.append('settings_snapshot')
        return sorted(set(out))

    def _cohort_sidecar(self, any_state=False):
        try:
            with open(self.F['cohort'], encoding='utf-8') as f: side = json.load(f)
        except FileNotFoundError: return None
        except (OSError, ValueError):                  # locked / damaged: evidence of a dispute, never overwritten
            return {} if any_state else None
        if any_state: return side if isinstance(side, dict) else {}
        return side if not RP.validate_cohort(side) and not side.get('ended_utc') else None

    def _cohort_ok(self):
        return (self._books_on() and not RP.validate_cohort(self.state.get('cohort')) and not self.state['cohort'].get('ended_utc')
                and not self.state.get('cohort_closing') and not getattr(self, '_cohort_conflict', False))

    def _start_cohort(self, start, seq):
        for r in list(getattr(self, '_deferred', None) or ()): self._defer_drop(r, 'cohort boundary')   # ORDER-SYM-01
        self.state['cohort'] = RP.new_cohort(start, seq=seq, **self._cohort_identity())
        self.state['cohort_settings'] = self._settings_snapshot()
        self.state['book_ledger'] = None
        self.cohort_rows = []

    def _load_cohort_rows(self, cid=None):
        """A cohort's closed rows from cohort_rows.jsonl (deduped by trade id), healed from stamped history rows a failed
        append missed. Default: the open cohort."""
        cid, rows = cid or self.state['cohort']['id'], []
        try:
            with open(self.F['cohort_rows'], encoding='utf-8') as f:
                for ln in f:
                    try: r = json.loads(ln)
                    except ValueError: continue
                    if isinstance(r, dict) and r.get('cohort_id') == cid: rows.append(r)
        except FileNotFoundError: pass
        self.cohort_rows = TB.merge_rows(rows)                  # every copy of an id folded by the revision rule
        at = {r.get('id'): i for i, r in enumerate(self.cohort_rows)}
        for r in self.history:
            if r.get('cohort_id') != cid: continue
            i = at.get(r.get('id'))
            if i is None: self._cohort_row(r); at[r.get('id')] = len(self.cohort_rows) - 1; continue
            m = self.cohort_rows[i]
            c = TB.merge_rows([m, r])[0].get('_conflict')
            if c:                                               # the dispute stays on record - once, not once per start
                if not set(c) <= set(m.get('_conflict') or ()): self._cohort_rev(r, cid)
                continue
            if (TB.D(m.get('cost_rev')) or 0) > (TB.D(r.get('cost_rev')) or 0):
                for k in TB.REVISABLE:                          # the history file missed a saved restatement: catch it up,
                    if k in m: r[k] = copy.deepcopy(m[k])       # so a later update never lands on (or wins with) a stale copy
                    else: r.pop(k, None)
            elif TB.merge_rows([m, r])[0] != m: self._cohort_rev(r, cid)   # history holds a newer restatement
            self.cohort_rows[i] = r                             # one live object per trade from here on

    def _cohort_row(self, rec):
        """Evidence copy of one closed trade of the open cohort (append-only; a failed write is counted, never raised)."""
        self.cohort_rows.append(rec)
        try:
            with open(self.F['cohort_rows'], 'a', encoding='utf-8') as f:
                f.write(json.dumps(rec, sort_keys=True, separators=(',', ':'), default=str) + '\n')
        except Exception as ex:
            self.state['cohort_rows_gap'] = int(self.state.get('cohort_rows_gap') or 0) + 1
            pend = self.state.setdefault('cohort_rev_pending', [])
            if rec.get('id') not in pend: pend.append(rec.get('id'))
            log.warning(f'cohort evidence row not written ({type(ex).__name__}) - healed from history at the next start')

    def _cohort_rev(self, row, cid=None):
        """TRUE-BOOK-01: append a revision of a closed row (late fee / funding) to the evidence store and fold it into the
        in-memory copy. Only the open cohort's rows (or cid's, while it is being loaded). A failed write keeps the id in
        cohort_rev_pending: that book is INCOMPLETE and the write is retried. True when durable (or not a cohort row)."""
        cid = cid or (self.state.get('cohort') or {}).get('id')
        if not cid or row.get('cohort_id') != cid:
            if row.get('id') in (self.state.get('cohort_rev_pending') or ()): self.state['cohort_rev_pending'].remove(row.get('id'))
            return True
        rows = vars(self).setdefault('cohort_rows', [])
        i = next((j for j in range(len(rows) - 1, -1, -1) if rows[j].get('id') == row.get('id')), None)
        if i is None: rows.append(row)
        elif rows[i] is not row: rows[i] = TB.merge_rows([rows[i], row])[0]
        pend = self.state.setdefault('cohort_rev_pending', [])
        try:
            with open(self.F['cohort_rows'], 'a', encoding='utf-8') as f:
                f.write(json.dumps({k: v for k, v in row.items() if k != '_conflict'}, sort_keys=True, separators=(',', ':'),
                                   default=str) + '\n')
        except Exception as ex:
            if row.get('id') not in pend: pend.append(row.get('id'))
            log.warning(f'cohort evidence revision not written ({type(ex).__name__}) - book INCOMPLETE, retried')
            return False
        if row.get('id') in pend: pend.remove(row.get('id'))
        return True

    def _ledger_rows(self, coh):
        """Stamped rows from the evidence store + (cohort 0 only) unstamped legacy rows from the trading history."""
        legacy = [r for r in list(self.history) if BL.membership(r, coh, 'closed') == 'legacy']   # unstamped only
        return [r for r in list(getattr(self, 'cohort_rows', None) or ()) if r.get('cohort_id') == coh['id']] + legacy

    def _cohort_init(self):
        """Create the cohort record once (start = the capital fresh-start time, so a lost record is re-created identically);
        an existing record is never rewritten - a changed identity is only reported (cohort_drift). A boundary that was
        interrupted is completed first (same pack, same transition)."""
        self.cohort_rows = getattr(self, 'cohort_rows', None) or []
        try:
            if not self._books_on(): return
            pend = self.state.get('cohort_closing')
            if pend:
                try:
                    out = self._complete_boundary(pend)
                    log.warning(f"RUN-PACK-01 interrupted boundary completed: {out['closed']} -> {out['new']}")
                except Exception as ex:
                    self._integrity_alert('integrity|cohort', f'PAPER cohort boundary interrupted and not completable ({ex}) - '
                                                              'book lots are not stamped until it is resolved')
                    return
            rec = self.state.get('cohort')
            if rec is None:
                side = self._cohort_sidecar()
                if side:
                    self.state['cohort'] = rec = side             # state lost: the sidecar keeps the same immutable id
                    log.warning(f"RUN-PACK-01 cohort {rec['id']} restored from cohort.json")
            if rec is None:
                start = self.S.get('CAP_SINCE') or now_utc().isoformat(timespec='seconds')
                self._start_cohort(start, len(self.state.get('cohort_archive') or []))
                self._save_aux('cohort', self.state['cohort'])
                log.info(f"RUN-PACK-01 cohort {self.state['cohort']['id']} (started {start})")
                return
            bad = RP.validate_cohort(rec)
            if not bad:
                side = self._cohort_sidecar(any_state=True)
                archived = {a.get('id') for a in self.state.get('cohort_archive') or []}
                if side is None or (side.get('id') in archived and side.get('id') != rec['id']):
                    self._save_aux('cohort', rec)    # missing, or left behind by a boundary that already archived it
                elif side.get('id') != rec['id']:
                    self._integrity_alert('integrity|cohort', f"cohort.json holds {side.get('id') or 'nothing readable'} but state holds {rec['id']} - "
                                                              'unreadable, or state may be an older backup; book lots are not stamped until the '
                                                              'files agree and the bot restarts')
                    bad = ['state and cohort.json disagree']; self._cohort_conflict = True
            if bad:
                self._integrity_alert('integrity|cohort', f"PAPER cohort record damaged ({'; '.join(bad)}) - book lots are not "
                                                          'stamped and the ledger is not written until a cohort boundary')
                return
            self._load_cohort_rows()
            self.cohort_drift = self._cohort_drift_now(rec)
            if self.cohort_drift:
                log.warning(f"RUN-PACK-01 cohort {rec['id']}: {', '.join(self.cohort_drift)} changed since it started - "
                            'a boundary must record it (accept_drift) before this evidence is sealed')
        except Exception as ex:
            log.warning(f'cohort init skipped ({type(ex).__name__}: {ex})')

    def book_ledger_status(self, persist=False):
        """Observe-only per-book NAV for the open cohort (None when books are off). Never changes sizing."""
        if not self._cohort_ok(): return None
        coh = dict(self.state['cohort'])
        lots = [dict(l) for l in list(self.state.get('lots', {}).values())]   # copies: the status thread runs unlocked
        rows, marks = self._ledger_rows(coh), dict(self.marks or {})
        doc = BL.compute(coh, rows, lots, marks, coh['book_cap'], prev=self.state.get('book_ledger'),
                         t=now_utc().isoformat(timespec='seconds'))
        doc['parity'] = BL.parity(doc, coh, rows, lots)
        doc['drift'] = list(self.cohort_drift)
        doc['evidence_gaps'] = int(self.state.get('cohort_rows_gap') or 0)
        if persist:
            self.state['book_ledger'] = dict(cohort_id=doc['cohort_id'], t=doc['t'], last_bucket=(self.state.get('book_ledger') or {}).get('last_bucket'),
                                             books={k: {x: b[x] for x in ('peak', 'state', 'would_freeze_at') if x in b}
                                                    for k, b in doc['books'].items()})
        return doc

    def book_ledger_tick(self, bucket_s=900):
        """At most one ledger snapshot line per 15-minute wall-clock bucket (stamped with the current bucket; the bucket is
        persisted before the line, so a restart never writes it twice). Never raises into the loop."""
        try:
            with self.lock:
                if self._books_on() and self.state.get('cohort') is None: self._cohort_init()   # books switched on later
                if not self._cohort_ok(): return False
                b = int(time.time() // bucket_s) * bucket_s
                last = (self.state.get('book_ledger') or {}).get('last_bucket')
                if (self.state.get('book_ledger') or {}).get('cohort_id') == self.state['cohort']['id'] and last == b: return False
                doc = self.book_ledger_status(persist=True)
                doc['bucket'] = b
                self.state['book_ledger']['last_bucket'] = b
                self.save_state()                        # bucket first: a crash can drop one observe-only line, never repeat it
                with open(self.F['book_ledger'], 'a', encoding='utf-8') as f:
                    f.write(json.dumps(doc, sort_keys=True, separators=(',', ':'), default=str) + '\n')
                return True
        except Exception as ex:
            log.warning(f'book ledger snapshot skipped ({type(ex).__name__}: {ex})')
            return False

    def cohort_boundary(self, dest_root, note='', accept_drift=False):
        """RUN-PACK-01 reset rule: close the open cohort, write its evidence pack outside the runtime, start a new cohort.
        PAPER only and only flat (no lots, pending / resting / unconfirmed entries or grids), so two cohorts never share a
        position. Refused while the identity drifted unless accept_drift (the drift is then sealed into the pack).
        Crash-safe: the closing intent is made durable before anything is written; a retry or restart verifies an existing
        pack and completes the same transition."""
        with self.lock:
            if self.live: raise RuntimeError('cohort boundary is PAPER only')
            if not self._books_on(): raise RuntimeError('five-book tracking is off')
            norm = lambda p: os.path.normcase(os.path.realpath(os.path.abspath(p)))
            here, dest = norm(self.dir), norm(dest_root)
            if os.path.splitdrive(here)[0] == os.path.splitdrive(dest)[0] and os.path.commonpath([here, dest]) == here:
                raise RuntimeError('the evidence pack must be written outside the runtime folder')
            pend = self.state.get('cohort_closing')
            if pend:
                if norm(pend['dest']) != dest: raise RuntimeError(f"an interrupted boundary is pending for {pend['dest']} - complete it there")
                return self._complete_boundary(pend)
            busy = [k for k in self.BOUNDARY_BUSY if self.state.get(k)]
            if busy: raise RuntimeError(f"cohort boundary refused: not flat ({', '.join(busy)})")
            if RP.validate_cohort(self.state.get('cohort')) or getattr(self, '_cohort_conflict', False):
                raise RuntimeError('cohort record damaged or disputed - inspect before a boundary')
            drift = self._cohort_drift_now(self.state['cohort'])
            if drift and not accept_drift:
                raise RuntimeError(f"cohort boundary refused: {', '.join(drift)} changed since the cohort started - "
                                   'pass accept_drift to seal it into the pack as drifted evidence')
            self.state['cohort_closing'] = dict(old=dict(self.state['cohort'], ended_utc=now_utc().isoformat(timespec='seconds')),
                                                dest=dest_root, note=note, drift=drift,
                                                accept_drift=bool(accept_drift), settings_end=self._settings_snapshot())
            try: self._save_wal()                                  # raises when not durable: nothing is written then
            except BaseException:
                self.state.pop('cohort_closing', None); raise          # memory never holds an intent the disk does not
            return self._complete_boundary(self.state['cohort_closing'])

    def cohort_boundary_abort(self):
        """Drop a pending (interrupted) boundary while no pack for it exists; the open cohort simply continues. A published
        pack can only be completed, never orphaned."""
        with self.lock:
            pend = self.state.get('cohort_closing')
            if not pend: return False
            if os.path.lexists(os.path.join(pend['dest'], pend['old']['id'])):
                raise RuntimeError('its pack is already published - complete the boundary instead of aborting it')
            self.state.pop('cohort_closing')
            try: self._save_wal()
            except BaseException:
                self.state['cohort_closing'] = pend; raise         # memory never drops an intent the disk still holds
            self._load_cohort_rows(); self.cohort_drift = self._cohort_drift_now(self.state['cohort'])
            log.warning(f"RUN-PACK-01 pending boundary of {pend['old']['id']} aborted; the cohort continues")
            return True

    def _complete_boundary(self, pend):
        coh = pend['old']
        busy = [k for k in self.BOUNDARY_BUSY if self.state.get(k)]
        if busy: raise RuntimeError(f"cohort boundary pending but not flat ({', '.join(busy)}) - flatten, then retry the boundary "
                                    "(or abort it while no pack is published)")
        final = os.path.join(pend['dest'], coh['id'])
        if os.path.lexists(final):                                 # written before an interruption: it must verify
            v = RP.verify_pack(final)
            if not v['ok'] or v['cohort_id'] != coh['id']:
                raise RuntimeError(f"existing pack {final} does not verify ({'; '.join(v['problems'])}) - inspect it")
            path, sha = final, v['pack_sha']
        else:
            path, sha = self._write_cohort_pack(pend)
        keys = ('cohort', 'cohort_settings', 'book_ledger', 'cohort_archive', 'cohort_closing', 'cohort_rows_gap')
        undo = ({k: copy.deepcopy(self.state[k]) for k in keys if k in self.state}, self.cohort_rows, self.cohort_drift)
        try:                                                       # memory moves only together with the durable state
            arch = self.state.setdefault('cohort_archive', [])
            if not any(a.get('id') == coh['id'] for a in arch):
                arch.append(dict(id=coh['id'], started_utc=coh['started_utc'], ended_utc=coh['ended_utc'], pack_sha=sha, pack=path,
                                 drift=pend.get('drift') or [], accept_drift=pend.get('accept_drift') is True))
            self._start_cohort(coh['ended_utc'], len(arch))
            self.state.pop('cohort_closing', None); self.state.pop('cohort_rows_gap', None)
            self.cohort_drift = []
            self._save_wal()
        except BaseException:
            for k in keys: self.state.pop(k, None)
            self.state.update(undo[0]); self.cohort_rows, self.cohort_drift = undo[1], undo[2]
            raise
        try: self._save_aux('cohort', self.state['cohort'])          # committed above: a sidecar failure is recoverable (a
        except Exception as ex:                                       # stale archived id is rewritten at the next start)
            log.warning(f'cohort.json not written after the boundary ({type(ex).__name__}) - rewritten at the next start')
        log.info(f"RUN-PACK-01 cohort {coh['id']} closed, pack {path} sha256 {sha}; new cohort {self.state['cohort']['id']}")
        return dict(closed=coh['id'], pack=path, pack_sha=sha, new=self.state['cohort']['id'])

    def _write_cohort_pack(self, pend):
        coh, now = pend['old'], pend['old']['ended_utc']
        self._load_cohort_rows(coh['id'])               # from the store, never from memory (a restart resumes with none)
        rows = self._ledger_rows(coh)
        led = BL.compute(coh, rows, (), {}, coh['book_cap'], prev=self.state.get('book_ledger'), t=now)
        led['drift'] = list(pend.get('drift') or [])
        docs = {'cohort.json': coh, 'history.json': rows, 'book_ledger_final.json': led,
                'note.json': dict(note=pend.get('note') or '', accept_drift=pend.get('accept_drift') is True),
                'book_summary.json': PB.summary(0, coh['book_cap'], (), [r for r in rows if r.get('book')]),
                'settings_at_end.json': pend.get('settings_end') if isinstance(pend.get('settings_end'), dict) else self._settings_snapshot()}
        if isinstance(self.state.get('cohort_settings'), dict): docs['settings_at_start.json'] = self.state['cohort_settings']
        undrained = []                       # the last close's telemetry must be on disk first: the enricher hands its
        for name, attr in (('enricher', '_enr'), ('fills', '_fillw'), ('audit', '_auditw')):   # jobs to the fills writer,
            w = getattr(self, attr, None)                                                        # so it goes first
            if w is None: continue
            try: ok = w.flush()
            except Exception as ex: ok = False; log.warning(f'pack: {name} flush failed ({ex})')
            if ok is False: undrained.append(name)
        srcs = {}
        for name, p in (('book_ledger.jsonl', self.F['book_ledger']), ('fills.jsonl', self.F['fills']),
                        ('trade_audit.jsonl', self.F['audit']), ('cohort_rows.jsonl', self.F['cohort_rows'])):
            srcs[name], srcs[name.replace('.jsonl', '.1.jsonl')] = p, p + '.1'
        srcs['equity.json'] = self.F['equity']
        docs['scope.json'] = dict(cohort_filtered=['history.json', 'book_ledger_final.json', 'book_summary.json'],
                                  runtime_wide=sorted(srcs), undrained_writers=undrained,
                                  note='runtime-wide files are raw copies; filter by cohort_id / time')
        forbid = [str(self.cfg.get(k) or '') for k in ('API_KEY', 'API_SECRET', 'TELEGRAM_TOKEN', 'ANTHROPIC_API_KEY', 'ANTHROPIC_WORKSPACE_ID')]
        return RP.write_pack(pend['dest'], coh, docs, srcs, forbid=forbid,
                             meta=dict(drift=list(pend.get('drift') or []),
                                       accept_drift=pend.get('accept_drift') is True))

    def _ctrl_log(self, what, sl, sym, side, ce, factor, why, **kw):
        """CTRL-01-LITE: one line for every control-caused scale / reject decision (never when the control had no effect)."""
        rec = dict(event='ctrl_' + what, sleeve=sl['id'], symbol=sym, side=side, bias=ce['bias'], risk=ce['risk'],
                   long_mult=ce['long_mult'], short_mult=ce['short_mult'], risk_pct=ce['risk_pct'],
                   risk_factor=ce['risk_factor'], factor=factor, reason=why, **kw)
        self.ctrl_events = (getattr(self, 'ctrl_events', None) or [])[-199:] + [rec]
        log.info(f"CTRL-01 {what.upper()} {sym} {side} [{sl['id']}]: {why} | bias {ce['bias_label']} "
                 f"(long x{ce['long_mult']:g} / short x{ce['short_mult']:g}) risk {ce['risk_label']} {ce['risk_pct']:g}% "
                 f"(x{ce['risk_factor']:g}) -> x{factor:g}")

    def _market_entry(self, plan):
        sym, side, r = plan['sym'], plan['side'], self.rules[plan['sym']]
        pb = self.persist_block()
        if pb: self.last_skip = pb; return False
        # AUD-05 r2 write-ahead: the entry is recorded DURABLY (as an unconfirmed entry with its client id) BEFORE it is sent.
        # A crash or a lost answer after the send is then settled from Binance's order record; a failed record = no send.
        cid = new_cid()
        try:
            uk = self._remember_unconfirmed(plan, cid, strict=True)
        except Exception as ex:
            self.last_skip = f'entry not sent: its write-ahead record could not be saved ({type(ex).__name__})'
            self.err(f'ENTRY {sym} {side} NOT sent - the write-ahead record could not be saved ({str(ex)[:120]})', key='wal|entry')
            return False
        t0 = time.time()
        try:
            o = self._send(self.trade.open, sym, side, self._fmt(plan['qty'], r['step']), cid=cid)
        except AmbiguousOrder as e:
            self._last_order = dict(pending=str(e)[:160])                # T05: answer lost - reconcile decides, not "failed"
            ue = self.state['unconfirmed_entries'].get(uk)
            if ue is not None and _cid_of(e.tag): ue['cid'] = _cid_of(e.tag)
            self.save_state()
            self.err(f'ENTRY {sym} {side} unconfirmed ({e}) - protected and settled from Binance as soon as it shows')
            self.last_skip = 'entry order unconfirmed'
            return False
        except Exception:
            self.state['unconfirmed_entries'].pop(uk, None)          # Binance refused it: nothing was opened
            self.save_state()
            raise
        act = float(o.get('avgPrice') or 0) or None
        fill = act or plan['px']
        got = self._exec_of(o, plan['qty'], r['step'])                    # AUD-03: exchange truth, never the request
        self._last_order = dict(rec=self._fill('entry_fallback' if plan.get('fallback') else 'entry_market', sym, side, side == 'LONG',
                                               plan['px'], act, plan['qty'], o.get('executedQty'), t0, order=o, signal_px=plan.get('signal_px'),
                                               maker_tries=plan.get('maker_tries'), fallback_order=plan.get('fallback') or None,
                                               manual=plan.get('manual') or None, **({'outcome': 'unfilled'} if got == 0 else {})))
        if got is None:                                                   # answered, not final: like a lost answer
            ue = self.state['unconfirmed_entries'].get(uk)
            if ue is not None and o.get('clientOrderId'): ue['cid'] = o.get('clientOrderId')
            self.save_state()
            self.err(f"ENTRY {sym} {side} answered {o.get('status')} (not final) - settled from Binance as soon as it shows")
            self.last_skip = 'entry order unconfirmed'
            return False
        self.state['unconfirmed_entries'].pop(uk, None)                  # answered and final: the intent becomes the lot
        if got <= 0:                                                      # EXPIRED / CANCELED with nothing executed
            log.info(f"ENTRY {sym} {side}: Binance {o.get('status')} - nothing executed, no trade opened")
            self.last_skip = 'entry order not filled'
            self.save_state()
            return False
        return self._create_lot(plan, got, fill, cost_ref=((self._last_order or {}).get('rec') or {}).get('cost_ref'))

    # ------------------------------------------------------------ AUD-03b: entries whose answer was lost
    # An entry whose order answer is lost (or not final) is remembered with its client order id. Every reconcile pass:
    #   1. its FINAL order record decides: executed > 0 -> booked as a lot (exact qty and price), 0 -> forgotten;
    #   2. until then, size on the exchange beyond the lots is protected AT ONCE by a provisional stop at the planned stop
    #      price (no position waits hours for the next candle), and is never reported as untracked;
    #   3. no record and no position after {UNCONF_DROP_S} s -> it never executed; a position but no record after
    #      {UNCONF_ADOPT_S} s -> adopted from the position at the mark price.
    # The lot inherits the provisional stop (_replace_stop places the real one first, then cancels it). New entries on that
    # coin/side wait until it is settled. Engine._owned_stop_tags lists every stop the bot owns (for AUD-04's verifier).
    def _remember_unconfirmed(self, plan, cid, strict=False, save=True):
        """Record an entry by its client id. strict=True (AUD-05 r2 write-ahead): raises if the record is not durable - the
        record is then removed from memory too and the caller must not send."""
        if strict:                                                 # CAPS-01 r11 / LANE3-F1: the market entry's final-
            sb = self.new_risk_fence(plan['sym'])                  # dispatch recheck (raised before anything is recorded
            if sb: raise NewRiskFenced(sb)                         # or sent)
        sl = plan.get('sl') or {}
        ue = self.state.setdefault('unconfirmed_entries', {})
        k = f"UE|{'MAN' if plan.get('manual') else sl.get('id')}|{plan['sym']}|{plan['side']}|{int(time.time() * 1000)}"
        while k in ue: k += '+'
        ue[k] = dict(symbol=plan['sym'], side=plan['side'], cid=cid, qty=plan['qty'], t=time.time(), prov=None, prov_qty=0.0,
                     plan=plan)
        if not save: return k                                 # CAPS-01 r5: the caller saves it in ONE write with its own change
        try:
            self._save_wal() if strict else self.save_state()
        except Exception:
            ue.pop(k, None); raise
        return k

    def _owned_stop_tags(self, sym=None):
        """Every exchange stop the bot owns: lot stops and AUD-03b provisional stops (a verifier must never cancel these)."""
        tags = {l.get('stop_id') for l in self.state['lots'].values() if sym in (None, l['symbol'])}
        for u in (self.state.get('unconfirmed_entries') or {}).values():
            if sym in (None, u['symbol']):
                tags.add(u.get('prov')); tags.add((u.get('prov_pending') or {}).get('tag'))   # AUD-04 r2: lost answer = still ours
                if u.get('cid'): tags |= self._emg_tags(u['cid'])             # CAPS-01 r9: its emergency stops (fenced)
        for cid, c in (self.state.get('emg_cleanup') or {}).items():         # r10: ... and leftovers being cleaned up
            if sym in (None, c.get('symbol')): tags |= self._emg_tags(cid)
        return {t for t in tags if t}

    @staticmethod
    def _row_owned(r, owned):
        """A listed stop row is owned when its tag OR its client id (c:/ac: tags of a lost answer) is in `owned`."""
        cid = str(r.get('client_id') or '')
        return r['tag'] in owned or bool(cid and (f'c:{cid}' in owned or f'ac:{cid}' in owned))

    def _entry_quarantine_alert(self, uk, u, state, age, extra=0.0):
        """LANE3-F1-entry: one keyed alert (and one push) for an unconfirmed entry held as unresolved."""
        key = f'entry-unknown|{uk}'
        what = 'not found on Binance' if state == 'notfound' else f'order record {state} on Binance'
        if (self.health.get('incidents', {}).get(key) or {}).get('open'):
            more = f' - a position of {extra:g} of unknown origin is NOT adopted (reported as untracked)' if extra > 0 else ''
            self.err(f"ENTRY {u['symbol']} {u['side']} {u.get('cid')}: still {what}{more}", key=key); return
        pos = (f'a position of {extra:g} of unknown origin is on Binance (NOT adopted as this entry; reported as untracked, '
               'its provisional stop kept)') if extra > 0 else 'no position has appeared'
        msg = (f"ENTRY {u['symbol']} {u['side']}: unconfirmed entry (client id {u.get('cid')}) {what} for {int(age // 60)} min "
               f'and {pos} - held as unresolved: no second entry on this coin/side while it could still '
               'execute. Check the order history on Binance')
        self.err(msg, key=key)
        self.notify(f'⚠️ {msg}.')

    def _unconfirmed_claims(self):
        out = {}
        for u in (self.state.get('unconfirmed_entries') or {}).values():
            out[(u['symbol'], u['side'])] = out.get((u['symbol'], u['side']), 0.0) + u['qty']
        return out

    def _prov_set(self, uk, u, qty):
        """AUD-03 r1: keep an unconfirmed entry's provisional stop EXACTLY at the unresolved size on Binance: placed or resized
        replace-first (new stop, then cancel the old), cancelled when nothing unresolved remains. If a SHRINK cannot be placed,
        the oversized old stop is removed at once (cancelled, or parked for retry with its ownership cleared) and the gap is
        alerted and retried - so a live provisional stop is never larger than what it protects and can never close a sibling
        lot's size. A failed first placement / grow keeps the smaller old stop (conservative) and retries."""
        sym, side, r, plan = u['symbol'], u['side'], self.rules[u['symbol']], u['plan']
        if u.get('prov_pending') and not self._prov_pending_settled(sym, u): return   # r2: nothing new while it is unknown
        old = u.get('prov')
        if qty <= 0:
            if old:
                u['prov'], u['prov_qty'] = None, 0.0; self.save_state()
                self._cancel_or_park(sym, old)
                log.info(f"ENTRY {sym} {side} unconfirmed: nothing unresolved on Binance any more - provisional stop cancelled")
            return
        if old and abs(qty - u.get('prov_qty', 0.0)) < 1e-12: return
        sd = 1 if side == 'LONG' else -1
        stop = self._rd(plan['px'] - sd * plan['stop_dist'], r['tick'])
        # AUD-05 r2 write-ahead: both client ids (classic + algo fallback) are owned durably BEFORE the stop is sent; a crash
        # after the send is settled by _prov_pending_settled from the order's status. A failed record = no send.
        cid, acid = new_cid('zb'), new_cid('za')
        u['prov_pending'] = dict(tag=f'c:{cid}', alt=f'ac:{acid}', qty=qty, stop=stop, t=time.time())
        try:
            self._save_wal()
        except Exception as ex:
            u.pop('prov_pending', None)
            self.err(f"{sym} {side} unconfirmed entry: provisional stop NOT sent - its write-ahead record could not be saved "
                     f"({type(ex).__name__}); retried next pass", key=f'prov|{uk}')
            return
        try:
            tag = self._send(self.trade.stop, sym, side, self._fmt(qty, r['step']), self._fmt(stop, r['tick']), cid=cid, acid=acid)
        except AmbiguousOrder as ex:                          # AUD-04 r2 (Codex): it may be LIVE on Binance - keep owning it
            if not ex.tag: raise
            u['prov_pending'] = dict(tag=ex.tag, qty=qty, stop=stop, t=time.time())
            if old and qty < u.get('prov_qty', 0.0):          # a shrink: the old one is oversized - removed as before
                u['prov'], u['prov_qty'] = None, 0.0
                self.save_state(); self._cancel_or_park(sym, old)
            else:
                self.save_state()
            self.err(f"{sym} {side} unconfirmed entry: provisional stop answer lost ({ex.tag}) - owned as pending, no second stop "
                     "until Binance shows its status", key=f'prov|{uk}')
            return
        except Exception as ex:
            u.pop('prov_pending', None)                       # refused by Binance: nothing was placed
            self._clock_alert(f'provisional stop {sym}', ex)   # CLOCK-1021 (Codex r1 F3): named clock alert, best effort
            if old and qty < u.get('prov_qty', 0.0):          # Codex r2: a SHRINK failed - the old stop is now oversized and could
                u['prov'], u['prov_qty'] = None, 0.0          # close a sibling's size: drop it at once (cancel, or park + retry),
                self.save_state()                             # ownership cleared durably; the unresolved part is re-protected
                self._cancel_or_park(sym, old)                # next pass
                self.err(f"{sym} {side} unconfirmed entry: resizing its provisional stop to {qty} failed ({str(ex)[:120]}) - the "
                         f"oversized stop was removed, {qty} is UNPROTECTED until the retry next pass", key=f'prov|{uk}')
                self.notify(f'⚠️ {sym} {side}: {qty} of an unconfirmed entry has NO stop for a moment (the provisional stop could '
                            'not be resized; the oversized one was removed so it cannot close another trade). Retrying now.')
            else:                                             # first placement / a grow failed: the smaller old stop (if any) stays
                self.err(f"{sym} {side} unconfirmed entry: provisional stop for {qty} failed ({str(ex)[:120]}) - retried next pass",
                         key=f'prov|{uk}')
            return
        u['prov'], u['prov_qty'], u['prov_stop'] = tag, qty, stop
        u.pop('prov_pending', None)
        self._clock_ok('a provisional stop was placed')
        self.save_state()
        if old and old != tag: self._cancel_or_park(sym, old)
        log.info(f"ENTRY {sym} {side} unconfirmed: {qty} on Binance protected by a provisional stop at {stop}")

    def _emg_mem(self, k):
        """CAPS-01 r9/r10: memory only - 'pend': cid -> (generation, time) of a send whose answer was lost or refused as a
        duplicate id; 'fired': emergency tags already seen fired once (the next pass decides on a fresh position read)."""
        return vars(self).setdefault(f'_emg_{k}', set() if k == 'fired' else {})

    @staticmethod
    def _emg_ids(cid, g):
        """CAPS-01 r9 (Codex #365): the DETERMINISTIC client ids (classic, algo fallback) of generation g of the emergency stop
        that protects a held order's observed exposure - derived only from that order's durable client id, so a new process
        finds the same ids without any write. Same shape as new_cid('zb'/'za') (BOT_STOP_CID_RE: the bot's own, 24 chars)."""
        h = hashlib.sha256(f'caps01-emg|{cid}|{g}'.encode('utf-8')).hexdigest()
        return f'zb{h[:22]}', f'za{h[22:44]}'

    def _emg_tags(self, cid):
        return {t for g in range(EMG_GENS) for c, a in [self._emg_ids(cid, g)] for t in (f'c:{c}', f'ac:{a}')}

    def _emg_state(self, sym, tag):
        """CAPS-01 r10 (ruling a): typed status of one deterministic id: live / gone / fired / absent (ONLY Binance's explicit
        no-such-order) / unknown (anything else: no typed lookup, a failed read, unsupported, missing or unrecognized)."""
        fn = getattr(self.trade, 'stop_state', None)
        if not callable(fn): return 'unknown'
        try: k = fn(sym, tag)[0]
        except Exception: return 'unknown'
        return k if k in ('live', 'gone', 'fired', 'absent') else 'unknown'

    def _emg_scan(self, sym, cid):
        """CAPS-01 r10: every claim of one held order's emergency stops -> dict(ok, why, live [dict(g, tag, qty|None)],
        fired [tag], nxt). The detailed open-order listing (classic + algo, strict) is read first and an EXACT id there is
        live whatever a lookup says; then typed lookups per generation, classic AND algo, until a generation is explicitly
        absent on both (nxt). Any unknown answer -> ok False (no new generation is ever unlocked by it)."""
        out = dict(ok=False, why='', live=[], fired=[], nxt=None)
        try: rows = list(self.trade.open_stop_orders(sym, strict_algo=True, retry=False))
        except Exception as ex:
            out['why'] = f'open-order listing unreadable ({type(ex).__name__})'; return out
        by_id = {str(x.get('client_id')): x for x in rows if isinstance(x, dict) and x.get('client_id')}
        for g in range(EMG_GENS):                                   # listed = live, every generation (a lookup gap or an
            for kind, id_ in zip(('c', 'ac'), self._emg_ids(cid, g)):   # absent older one never hides a live newer one)
                if id_ in by_id: out['live'].append(dict(g=g, tag=f'{kind}:{id_}', qty=by_id[id_].get('qty')))
        listed = {x['tag'] for x in out['live']}
        for g in range(EMG_GENS):
            ks = []
            for kind, id_ in zip(('c', 'ac'), self._emg_ids(cid, g)):
                tag = f'{kind}:{id_}'
                k = 'live' if tag in listed else self._emg_state(sym, tag)
                if k == 'unknown':
                    out['why'] = f'status of {tag} unknown'; return out
                if k == 'live' and tag not in listed: out['live'].append(dict(g=g, tag=tag, qty=None))   # size not listed yet
                if k == 'fired': out['fired'].append(tag)
                ks.append(k)
            if ks == ['absent', 'absent']: out['nxt'] = g; break
        out['ok'] = True
        return out

    def _emg_own(self, u):
        """CAPS-01 r10 (P2): durable cleanup ownership of one held order's emergency ids - kept past settlement until a scan
        confirms none of them is live (and the coin is fenced against new risk until then: stop_missing_block)."""
        cl = self.state.setdefault('emg_cleanup', {})
        if u['cid'] not in cl: cl[u['cid']] = dict(symbol=u['symbol'], side=u['side'], t=round(time.time(), 3))

    def _emg_unprotected(self, uk, u, qty, why):
        """An explicit incident (never 'safe') while observed exposure of a held order has no confirmed stop."""
        msg = (f"{u['symbol']} {u['side']}: {qty} of a held entry has NO confirmed stop ({why}) - nothing new is sent while "
               'that is unknown; retried every pass')
        first = not (self.health.get('incidents', {}).get(f'emg-unprotected|{uk}') or {}).get('open')
        self.err(msg, key=f'emg-unprotected|{uk}')
        if first: self.notify(f"🆘 {u['side']} {u['symbol']}: {qty} has NO confirmed stop ({why}). The bot keeps checking - look at it.")

    def _emg_adopt(self, sym, uk, u):
        """CAPS-01 r9/r10: once, before an entry that WAS held (emg_check: set in memory by the dual-owner handover and made
        durable by that handover's own strict write) is settled or protected the normal way, an emergency stop sent while
        storage was down (possibly by an earlier process, so nothing on disk names it) is adopted as its provisional stop -
        the newest live generation; older live ones are cancelled (or parked) and stay owned by emg_cleanup until a scan
        confirms them gone. Returns False while that is unknown (the entry then waits: no second stop, no settlement)."""
        if u['cid'] not in (self.state.get('emg_cleanup') or {}):     # r12: cleanup ownership BEFORE the scan (whatever it
            self._emg_own(u); self.save_state()                       # answers), durable as soon as a write succeeds
        sc = self._emg_scan(sym, u['cid'])                            # r11: a client without typed lookups = UNKNOWN
        if not sc['ok']:
            self.err(f"{sym} {u['side']} unconfirmed entry: emergency-stop lookup failed ({sc['why']}) - not settled this pass, "
                     'no new stop sent; its claim is kept', key=f'emg-unknown|{uk}')
            return False
        self._emg_own(u)
        u.pop('emg_check', None)
        keep = max(sc['live'], key=lambda x: x['g']) if sc['live'] else None
        if keep:
            if u.get('prov') and u['prov'] not in self._emg_tags(u['cid']): self._cancel_or_park(sym, u['prov'])
            u['prov'], u['prov_qty'] = keep['tag'], keep['qty'] if keep['qty'] is not None else u.get('prov_qty', 0.0)
        self.save_state()
        for x in sc['live']:
            if x is not keep: self._cancel_or_park(sym, x['tag'])
        if keep: log.warning(f"{sym} {u['side']} unconfirmed entry: emergency stop {keep['tag']} found on Binance - adopted")
        return True

    def _emg_cleanup(self):
        """CAPS-01 r10 (P2): emergency ids whose entry is gone (settled, adopted, forgotten) are cancelled until a scan of
        Binance confirms none is live; only then is the record (and with it the coin's new-risk fence) dropped. A lot's own
        recorded stop is never touched. Unknown -> kept, re-checked next pass."""
        cl = self.state.get('emg_cleanup') or {}
        held = {u.get('cid') for u in (self.state.get('unconfirmed_entries') or {}).values()}
        lot_tags = {l.get('stop_id') for l in self.state['lots'].values()}
        changed = False
        for cid, c in list(cl.items()):
            if cid in held: continue                                  # its entry still owns and protects it
            sc = self._emg_scan(c['symbol'], cid)
            left = [x for x in sc['live'] if x['tag'] not in lot_tags]
            if sc['ok'] and not left:
                cl.pop(cid, None); changed = True
                self.resolve(f"emg-cleanup|{cid}", f"{c['symbol']}: leftover emergency stops confirmed gone - new risk allowed again")
                continue
            for x in left: self._cancel_or_park(c['symbol'], x['tag'])
            self.err(f"{c['symbol']} {c['side']}: leftover emergency stop(s) "
                     f"{', '.join(x['tag'] for x in left) or '(status unknown: ' + sc['why'] + ')'} being cancelled - no new "
                     'risk on this coin until Binance confirms them gone', key=f'emg-cleanup|{cid}')
        if not cl: self.state.pop('emg_cleanup', None)
        if changed: self.save_state()

    def _prov_held(self, uk, u, qty):
        """CAPS-01 r9/r10 (Codex #365): protection of a HELD order's observed exposure (its dual-owner handover not durable -
        e.g. storage down). The one exception to the provisional stop's write-ahead rule, and only for exposure already seen
        on Binance: the stop's identity is deterministic (_emg_ids) instead of durable, and every pass re-derives the truth
        from Binance by those ids (_emg_scan) - so a restart or a lost answer finds the same stop and never sends a second.
        - unknown (a lookup, the listing), a size not listed yet, a send not answered or refused as a duplicate id -> nothing
          new is sent, and uncovered exposure is an explicit incident;
        - a claim that FIRED -> nothing is decided on this pass's (possibly stale) position: the next pass's fresh read does;
        - a live stop at the size -> kept (extra generations cancelled or parked, owned by emg_cleanup until gone);
        - none, or a wrong size -> the next explicitly absent generation is sent FIRST; only once Binance accepted it are
          older ones cancelled - the only confirmed stop is never dropped before its replacement is confirmed."""
        sym, side, r, plan = u['symbol'], u['side'], self.rules[u['symbol']], u['plan']
        if u.get('prov_pending') and not self._prov_pending_settled(sym, u): return   # a normal pending stop decides first
        if u['cid'] not in (self.state.get('emg_cleanup') or {}):
            self._emg_own(u); self.save_state()                        # r12: durable as soon as a write succeeds
        sc = self._emg_scan(sym, u['cid'])
        claims = list(sc['live'])
        if u.get('prov') and u['prov'] not in self._emg_tags(u['cid']):
            claims.append(dict(g=-1, tag=u['prov'], qty=u.get('prov_qty')))          # an earlier normal provisional stop
        covered = any(x['qty'] is not None and x['qty'] >= qty - 1e-12 for x in claims)
        def hold_off(why):
            if qty > 0 and not covered: self._emg_unprotected(uk, u, qty, why)
            else: self.err(f"{sym} {side} held entry: {why} - nothing new sent", key=f'prov|{uk}')
        if not sc['ok']: return hold_off(sc['why'])
        seen = self._emg_mem('fired')
        new_fired = [t for t in sc['fired'] if t not in seen]
        if new_fired:
            seen.update(new_fired)
            return hold_off(f"emergency stop {', '.join(new_fired)} fired - decided on the next fresh position read")
        def drop(xs):
            for x in xs: self._cancel_or_park(sym, x['tag'])
        if qty <= 0:
            if claims:
                u['prov'], u['prov_qty'] = None, 0.0; self.save_state(); drop(claims)
            return
        good = [x for x in claims if x['qty'] is not None and abs(x['qty'] - qty) < 1e-12]
        if good:
            keep = max(good, key=lambda x: x['g'])
            u['prov'], u['prov_qty'] = keep['tag'], qty; self.save_state()
            drop([x for x in claims if x is not keep])
            self.resolve(f'emg-unprotected|{uk}', f'{sym} {side}: held entry protected by {keep["tag"]}')
            return
        if any(x['qty'] is None for x in claims): return hold_off("a live stop's size is not listed yet")
        pend = self._emg_mem('pend').get(u['cid'])
        if pend and pend[0] == sc['nxt'] and time.time() - pend[1] < PROV_PENDING_S:
            return hold_off('the answer of its last send is not known yet')
        if sc['nxt'] is None: return hold_off('no explicitly unused emergency-stop id left')
        sd = 1 if side == 'LONG' else -1
        stop = self._rd(plan['px'] - sd * plan['stop_dist'], r['tick'])
        g = sc['nxt']; c, a = self._emg_ids(u['cid'], g)
        try:
            tag = self._send(self.trade.stop, sym, side, self._fmt(qty, r['step']), self._fmt(stop, r['tick']), cid=c, acid=a)
        except AmbiguousOrder:
            self._emg_mem('pend')[u['cid']] = (g, time.time())
            return hold_off(f'emergency stop answer lost - recovered by its id {c} / {a}, never sent under another id')
        except BinanceError as ex:
            if ex.code == -4116:                                       # ruling b: that id already exists - recover it,
                self._emg_mem('pend')[u['cid']] = (g, time.time())     # never advance to another generation
                return hold_off(f'id {c} / {a} already exists on Binance - recovered by its status, never re-sent')
            self._clock_alert(f'emergency stop {sym}', ex)
            return hold_off(f'emergency stop for {qty} refused ({str(ex)[:120]})')
        except Exception as ex:
            return hold_off(f'emergency stop for {qty} failed ({type(ex).__name__})')
        self._emg_mem('pend').pop(u['cid'], None)
        u['prov'], u['prov_qty'], u['prov_stop'] = (f'ac:{a}' if str(tag).startswith('a') else f'c:{c}'), qty, stop
        self.save_state()                                              # best effort: nothing depends on it
        drop(claims)
        self.resolve(f'emg-unprotected|{uk}', f'{sym} {side}: held entry protected by {u["prov"]}')
        self.err(f"{sym} {side} held entry: {qty} on Binance protected by emergency stop {u['prov']} at {stop} (its order's "
                 'handover is not durable yet)', key=f'prov|{uk}')

    def _prov_pending_settled(self, sym, u):
        """AUD-04 r2: a provisional stop whose placement answer was lost (c:/ac: client-id tag). Its exchange status decides:
        working -> it becomes the provisional stop (the old one, if any, is cancelled); gone / never reached Binance ->
        forgotten; unknown -> nothing is placed, and after PROV_PENDING_S it is cancelled or parked (orphans: retried,
        never adopted) before a replacement is allowed. Returns True when settled (the caller may act)."""
        pend = u['prov_pending']; tag = pend['tag']
        try:
            st = self.trade.stop_status(sym, tag, retry=False) if hasattr(self.trade, 'stop_status') else 'UNKNOWN'
            known = st in STOP_LIVE or st in STOP_GONE or st in STOP_FIRED or (st is None and tag.startswith('c:'))
            if st is None and tag.startswith('c:') and pend.get('alt'):   # AUD-05 r2: the classic id never reached Binance -
                st2 = self.trade.stop_status(sym, pend['alt'], retry=False)   # the algo fallback id may have
                if st2 in STOP_LIVE: tag, st = pend['alt'], st2
                elif st2 is None: known = False if pend['alt'].startswith('a:') else known
                else: st = st2
        except Exception:
            st, known = None, False
        if known and st in STOP_LIVE:
            old = u.get('prov')
            u['prov'], u['prov_qty'], u['prov_stop'] = tag, pend['qty'], pend['stop']; u.pop('prov_pending', None)
            self.save_state()
            if old and old != tag: self._cancel_or_park(sym, old)
            log.info(f"{sym} {u['side']} unconfirmed entry: the provisional stop {tag} whose answer was lost is working - owned")
            return True
        if known:
            u.pop('prov_pending', None); self.save_state()
            log.info(f"{sym} {u['side']} unconfirmed entry: lost provisional stop {tag} is not working ({st}) - placing anew")
            return True
        if time.time() - pend.get('t', 0) > PROV_PENDING_S:
            if self._cancel_or_park(sym, tag):                # r3 (Codex): ONLY a confirmed cancel unlocks a replacement
                u.pop('prov_pending', None); self.save_state()
                self.err(f"{sym} {u['side']} unconfirmed entry: status of provisional stop {tag} unknown for {PROV_PENDING_S} s - "
                         "cancelled on Binance, a new one is placed", key=f"prov|{sym}|{u['side']}")
                return True
            self.save_state()                                 # parked in orphans too, but still pending: it may be LIVE, so
            self.err(f"{sym} {u['side']} unconfirmed entry: provisional stop {tag} - status unknown and its cancel failed; no "
                     "replacement until Binance confirms it gone or cancelled", key=f"prov|{sym}|{u['side']}")   # no second stop
        return False

    def _settle_unconfirmed(self, live):
        self._normalize_order_owners()                           # CAPS-01 r5: one owner per order before fills / protection
        ue = self.state.get('unconfirmed_entries') or {}
        # CAPS-01 r7 (Codex #365): an order still owned by a resting maker record (its handover not finished - e.g. the
        # transfer's write failed) is settled by NOTHING here: that record stays its single owner (reserved, never polled by
        # its old record) until the transfer is durable - so no client id can ever be booked twice
        held = {r_.get('cid') for r_ in (self.state.get('resting_entries') or {}).values() if r_.get('cid')}
        for uk, u in list(ue.items()):
            # CAPS-01 r8/r9 (Codex #365): a held order is still PROTECTED here (step 2: this entry is the one owner of its
            # stop - the resting record never places one) but never booked, adopted or forgotten until its handover is
            # durable; its exposure is not netted against its own resting record (the same order). Its stop has a
            # deterministic identity (_prov_held), so protection never waits for storage and a restart never doubles it.
            # An entry that was held first adopts any emergency stop left for it (_emg_adopt), once (emg_check).
            hold = bool(u.get('cid')) and u['cid'] in held
            sym, side = u['symbol'], u['side']
            r = self.rules.get(sym)
            if r is None: continue
            if not hold and u.get('emg_check') and not self._emg_adopt(sym, uk, u): continue
            age = time.time() - u.get('t', 0)
            plan = u['plan']
            fr = None if hold else self._order_result(sym, u.get('cid'), u['qty'])
            if fr and fr['state'] == 'final':                              # 1. the order's final record decides
                got = fr['qty']
                ue.pop(uk, None); self.resolve(f'entry-unknown|{uk}', f'ENTRY {sym} {side}: order record found')
                if got > 0:
                    px = fr['px'] or plan['px']
                    log.info(f"ENTRY {sym} {side} unconfirmed -> confirmed from its order record: {got} @ {px}")
                    self._create_lot(plan, got, px, adopt_stop=u.get('prov'))
                    self._px_unmeasured(self.state['lots'].get(self._last_lot_key), measured=bool(fr['px']))   # FILL-PNL-01
                else:
                    log.info(f"ENTRY {sym} {side} unconfirmed -> its order record shows nothing executed")
                    if u.get('prov'): self._cancel_or_park(sym, u['prov'])
                self.save_state(); continue
            lots_q = sum(l['qty'] for l in self.state['lots'].values() if l['symbol'] == sym and l['side'] == side)
            rest_q = sum(x['qty'] for x in (self.state.get('resting_entries') or {}).values()
                         if x['symbol'] == sym and x['side'] == side and not (hold and x.get('cid') == u['cid']))
            cap = max([u['qty']] + [x['qty'] for x in (self.state.get('resting_entries') or {}).values()
                                    if hold and x.get('cid') == u['cid']])   # r8: all a held order can have produced
            # Cowork #28 F1: a sibling lot's own unconfirmed ADD may already be on Binance before its lot grows - that size is
            # the add's, never this entry's (else it would get this entry's stop and, after 5 min, be adopted twice)
            add_q = sum((l.get('pending') or {}).get('qty', 0.0) for l in self.state['lots'].values()
                        if l['symbol'] == sym and l['side'] == side and (l.get('pending') or {}).get('kind') == 'add')
            extra = self._rd(min(cap, max(0.0, live.get((sym, side), 0.0) - lots_q - rest_q - add_q)), r['step'])
            u['seen_qty'] = extra                                          # AUD-04: size this entry owns NOW (stop verifier)
            if hold: self._prov_held(uk, u, extra)                         # 2. protect exactly what is unresolved
            else: self._prov_set(uk, u, extra)
            if hold: continue                                              # r7: settled only after a durable handover
            known = bool(u.get('cid')) and fr['state'] != 'nosource'
            if extra > 0 and known:                                        # 3b'. LANE3-F1-entry r2 (Codex #366 ruling)
                # a KNOWN client id whose record is not final: a position on this coin/side is NOT proof that it is this
                # order's fill (a manual / foreign position can match by coin, side and time) - never adopted on a timer or an
                # aggregate match. The entry stays quarantined until its final record; after 5 min the unidentified size is
                # reported UNTRACKED (reconcile: alert + no new risk on that coin/side) while its provisional stop stays
                if age > UNCONF_ADOPT_S:
                    if not u.get('unknown_origin'): u['unknown_origin'] = True; self.save_state()
                    self._entry_quarantine_alert(uk, u, fr['state'], age, extra=extra)
            elif extra > 0:
                if age > UNCONF_ADOPT_S:                                   # 3b. no record in 5 min: adopt the position
                    ue.pop(uk, None); self.resolve(f'entry-unknown|{uk}', f'ENTRY {sym} {side}: adopted from the position')
                    px = (self.marks or {}).get(sym) or plan['px']
                    self.err(f"ENTRY {sym} {side} could not be confirmed from its order record ({fr['state']}) - adopted from "
                             f"the position ({extra} @ mark {px})")
                    self._create_lot(plan, extra, px, adopt_stop=u.get('prov'))
                    self._px_unmeasured(self.state['lots'].get(self._last_lot_key))   # FILL-PNL-01: adopted at the mark
                    self.save_state()
            elif known:                                                    # 3a'. LANE3-F1-entry (Codex #360 ruling 1)
                if u.pop('unknown_origin', None): self.save_state()        # the unidentified size is gone again
                # a KNOWN client id that Binance does not show (not found, a record that is not final, or unreadable) and no
                # position yet is NOT proof that it never executed: the intent stays owned (it keeps blocking a second entry
                # on this coin/side and its provisional protection follows any late fill), and after 5 min the owner is
                # alerted - never forgotten on a timer or on two negatives. A crash before the send stays here too (fail closed)
                if age > UNCONF_ADOPT_S:
                    self._entry_quarantine_alert(uk, u, fr['state'], age)
            elif age > (UNCONF_DROP_S if fr['state'] in ('notfound', 'nosource') else UNCONF_ADOPT_S):   # 3a. never executed
                ue.pop(uk, None)
                if u.get('prov'): self._cancel_or_park(sym, u['prov'])
                log.info(f"ENTRY {sym} {side} unconfirmed -> nothing on Binance after {int(age)} s ({fr['state']}), forgotten")
                self.save_state()

    def _quarantine_alert(self, key, sym, side, sleeve, kind, cid, age, what='not found on Binance'):
        """LANE3-F1: an order whose answer was lost and whose outcome Binance does not prove (not found, a record that is not
        final or cannot be read, no position change) is kept as unresolved - never released for a retry on a timer or on
        absence alone. One keyed alert (and one push) for the owner."""
        if (self.health.get('incidents', {}).get(key) or {}).get('open'):
            self.err(f'{sym} {side} [{sleeve}] {kind} {cid}: still {what}', key=key); return
        msg = (f'{sym} {side} [{sleeve}]: unconfirmed {kind} (client id {cid}) {what} for {int(age // 60)} min and '
               'its outcome is not proven - held as unresolved: nothing is re-sent while it could still execute. Check '
               'the order history on Binance')
        self.err(msg, key=key)
        self.notify(f'⚠️ {msg}.')

    def _new_lot_key(self, base):
        """LANE3-F5: a trade identity that was never issued before and is not referenced anywhere. The key is
        sleeve|symbol|side|whole seconds, so two fills of one sleeve/coin/side in the same second (manual entries skip the
        one-lot-per-coin check) or after a clock step back produced the SAME id: the second lot replaced the first, or
        (Codex #363) reused the id of a CLOSED trade whose history row / measured-cost wait still answers to it.
        Rule (durable, saved with the lot in the same state write): a persisted high-water mark per sleeve|symbol|side,
        state['lot_key_seq'][prefix] = {t: latest second issued, n: suffix counter that never goes back}. A second later
        than t gets the plain key;
        any second <= t (same second, clock rollback) gets base-<n+1>. On top, any id still referenced (_lot_ids_referenced:
        the audited list of persistent consumers) is skipped, and a prefix without a mark (legacy / restored state) seeds
        it from those ids (r4: both the second and the suffix, and only ever upward) - covering a state restored from an
        older copy.
        The symbol stays field [1], the format other code splits on."""
        st = self.state
        prefix, ts = base.rsplit('|', 1); ts = int(ts)
        allseq = st['lot_key_seq'] = st.get('lot_key_seq') if isinstance(st.get('lot_key_seq'), dict) else {}
        seq = allseq.get(prefix) if isinstance(allseq.get(prefix), dict) else {}
        taken = self._lot_ids_referenced()
        last_t, n = int(seq.get('t', -1)), int(seq.get('n', 0))
        # r2/r4 migration (Codex #363 6927870662): BOTH parts of the mark are raised (never lowered) from every referenced id of
        # this prefix - the latest second AND the highest suffix - so an id seen once (legacy / restored state, or a mark
        # older than its references) is never issued again after those references are evicted
        for t_ in taken:
            p_, _, rest = t_.rpartition('|')
            if p_ != prefix: continue
            sec, _, suf = rest.partition('-')
            try: last_t = max(last_t, int(sec))
            except ValueError: continue
            if suf:
                try: n = max(n, int(suf))
                except ValueError: pass
        key = base
        if ts <= last_t or key in taken:
            n += 1; key = f'{base}-{n}'
            while key in taken: n += 1; key = f'{base}-{n}'
        allseq[prefix] = dict(t=max(ts, last_t), n=n)
        return key

    def _lot_ids_referenced(self):
        """LANE3-F5 r2 (Codex #363 6925177679): every persistent consumer of a trade id, audited - an id any of them still
        answers to is never issued again (the high-water mark covers new ids; this covers legacy / restored state):
          lots, measured_wait (outstanding cost evidence), the closed-trade history and cohort rows, the FACTORY-CAND-02
          durable pending-cost index (kept after history eviction) and its Integration acknowledgements, and the
          trade-audit excursion cache when it is loaded (display only, read from trade_audit.jsonl).
        Keys of other stores (pending/resting entries, grids, orphans, unconfirmed entries) are not trade ids.
        F5 x CAPS/F1 integration: an ownership record that outlives its lot and names it in its 'lot' field (trim_owned,
        tp_quarantine - and any other OWNERSHIP_FAMILIES record that carries one) still answers to that CLOSED id: its fence
        (trim_orphan_block / tp_quarantine_block) and the trim sweep key on 'lot not in lots', so a reissued id would release
        the fence and drop the record."""
        st = self.state
        out = set()
        for name in ('lots', 'measured_wait', CANDIDATE_PENDING_KEY, CEA.ACK_KEY):
            v = st.get(name)
            if isinstance(v, dict): out |= {k for k in v if isinstance(k, str)}
        for name in OWNERSHIP_FAMILIES:
            v = st.get(name)
            if isinstance(v, dict):
                out |= {o.get('lot') for o in v.values() if isinstance(o, dict) and isinstance(o.get('lot'), str)}
        out |= {h.get('id') for h in list(getattr(self, 'history', None) or []) + list(getattr(self, 'cohort_rows', None) or ())
                if isinstance(h, dict)}
        exc = vars(self).get('_tb_exc')
        if isinstance(exc, dict) and isinstance(exc.get('ids'), dict): out |= set(exc['ids'])
        out.discard(None)
        return out

    def _create_lot(self, plan, qty, fill, maker_qty=0.0, adopt_stop=None, cost_ref=None):
        """Record a filled entry as a lot and protect it with its exchange stop (recorded BEFORE the stop is sent)."""
        sym, side, sl, manual, g, atr = plan['sym'], plan['side'], plan['sl'], plan['manual'], plan['g'], plan['atr']
        r, sd, eq, risk_usd, reason, px = self.rules[sym], (1 if side == 'LONG' else -1), plan['eq'], plan['risk_usd'], plan['reason'], plan['px']
        stop = self._rd(fill - sd * plan['stop_dist'], r['tick'])
        key = self._new_lot_key(f"{'MAN' if manual else sl['id']}|{sym}|{side}|{int(time.time())}")
        fee = maker_qty * fill * float(self.S.get('FEE_MAKER', 0.0002)) + (qty - maker_qty) * fill * FEE_EST
        lot = dict(symbol=sym, side=side, sleeve='MAN' if manual else sl['id'], key_strategy=None if manual else sl['key'],
                   book=plan.get('book'),
                   qty=qty, q0=qty, avg=fill, e0=fill, entry0=fill, R=abs(fill - stop), stop=stop, stop_id=None, stop_dirty=True, tp1=False, adds=0, dca=0,
                   best=fill, atr0=atr, atr_now=atr, mgmt=g, tf=(sl['tf'] if sl else '4h'), manual=manual,
                   opened=now_utc().isoformat(timespec='seconds'), risk_usd=round(risk_usd, 2),
                   eq_at_entry=round(plan.get('book_eq') or eq, 2), account_eq_at_entry=round(eq, 2),
                   qty_max=qty, fills=[[now_utc().isoformat(timespec='seconds'), 'entry', qty, fill]], fees=fee)
        if cost_ref:
            lot['cost_refs'] = [cost_ref]                              # FEE-ASSET-01: the entry fill's cost record
            lot['fill_refs'] = [[0, cost_ref]]                         # FILL-PNL-01: ... and its exchange price
            self._cost_final('lot', lot)                               # explicit latency, never a false INCOMPLETE hole
        if plan.get('book') and self._cohort_ok(): lot['cohort_id'] = self.state['cohort']['id']   # RUN-PACK-01 stamp (once)
        if sl and not manual and sl.get('share') is not None: lot['share'] = float(sl['share'])            # cap basis for later adds (survives slot edits)
        if maker_qty > 0: lot['maker_qty'] = maker_qty
        if (plan.get('sl') or {}).get('id') in CANDIDATE_SLOTS:   # FACTORY-F01-IMPL-01: observe-only evidence, never read by trading
            lot['sizing_raw'] = dict(qty_raw=plan.get('qty_raw'), stop_raw=fill - sd * plan['stop_dist'], stop_dist=plan['stop_dist'])
        if plan.get('lev_exception'): lot['lev_exception'] = True    # T03c r1: entered while Binance leverage stayed above the cap
        if 'pyramid' in g: lot['next_add'] = fill + sd * g['pyramid']['step_r'] * lot['R']
        if 'dca' in g:
            lot['levels'] = [fill - sd * k * g['dca']['step_atr'] * atr for k in range(1, g['dca']['n'] + 1)]
            lot['w'] = [g['dca']['scale'] ** k for k in range(1, g['dca']['n'] + 1)]
            lot['tp'] = fill + sd * g['dca']['tp_atr'] * atr
            lot['breaker_dca'] = self.risk_rules_cfg()['btc_breaker'].get('dca', 'pause')   # fixed for the life of this basket
        try:                                                      # T05a: causal policies PREDECLARED at entry (observe only)
            ap = TA.declare(lot, lot['opened'])
            if ap is not None:
                ap['ctx'] = dict(entry=self._audit_entry_ctx(sym, lot['tf'], lot['opened']))   # regime known at entry
                lot['ap'] = ap
        except Exception: pass
        if adopt_stop: lot['stop_id'] = adopt_stop               # AUD-03b: the provisional stop is replaced (new first, then cancelled)
        self._ml_link(lot, plan)                                  # ML-SHADOW-01 / #104: decision link persisted by the save below
        self.state['lots'][key] = lot; self.save_state()          # recorded BEFORE the stop: a crash here can never orphan the position
        self._last_lot_key = key
        if not self._replace_stop(lot):
            log.error(f'STOP FAILED {sym} - closing for safety')
            try:
                self.close_lot(key, 'stop_failed', px)
                self.last_skip = 'stop order failed - trade closed again'; return False
            except Exception as e:
                self.err(f'{sym}: stop AND safety close failed ({e}) - kept as unprotected, retrying every few seconds')
                self.notify(f'🆘 {side} {sym} has NO stop on Binance (stop and close both failed). The bot keeps retrying - check it.')
                return True
        if self._tp_wanted(lot):                                  # mgmt.resting_tp: only after the stop is placed
            try: self._place_tp(lot)
            except Exception as e: self._tp_fail(lot, e)
        self.log_trade(time=now_utc().isoformat(timespec='seconds'), event='entry', sleeve=lot['sleeve'], symbol=sym, side=side,
                       qty=qty, price=fill, stop=stop, equity=round(eq, 2), note=reason)
        log.info(f"ENTRY {sym} {side} [{lot['sleeve']}] {qty} @ {fill} stop {stop}")
        self.notify(f"🚀 OPEN {side} {sym} [{lot['sleeve']}] {qty} @ {fill} · stop {stop} · risk {risk_usd:.2f} USDT")
        self.save_state()
        return True

    # ------------------------------------------------------------ v3.1: market data for the entry rules (cached)
    def regime_now(self):
        """BTC market regime of the last closed 4h candle: dict(bull, bear, range) - strategies.regime (shared with the backtest)."""
        df = self.candles('BTCUSDT', '4h')
        last = str(df.t.iloc[-1])
        if self._regime is None or self._regime[0] != last:
            r = S.regime(df).iloc[-1]
            self._regime = (last, dict(bull=bool(r['bull']), bear=bool(r['bear']), range=bool(r['range'])))
        return self._regime[1]

    def btc4h_gate_now(self):
        """BTC4H-GATE-01: per-side gate of the last closed BTC 4h candle: dict(long, short) - strategies.btc4h_side_gate
        (shared with the backtest). Cached per closed candle."""
        df = self.candles('BTCUSDT', '4h')
        if not len(df): raise ValueError('no closed BTC 4h candles')
        want = pd.Timestamp((math.floor(time.time() / 14400) - 1) * 14400, unit='s')   # open of the last CLOSED 4h candle
        if pd.Timestamp(df.t.iloc[-1]) != want:                # stale or ahead: never decide (or cache) on the wrong candle
            raise ValueError(f'BTC 4h candles not current (last {df.t.iloc[-1]}, expected {want})')
        last = str(df.t.iloc[-1])
        if getattr(self, '_g4', None) is None or self._g4[0] != last:
            tb = BG.gate_table(df)                             # the decision must come FROM that candle: an invalid newest
            if not len(tb) or pd.Timestamp(tb.avail.iloc[-1]) != want + BG.H4:     # close never borrows the previous one
                raise ValueError(f'BTC 4h newest close invalid ({df.t.iloc[-1]})')
            self._g4 = (last, dict(long=bool(tb.long.iloc[-1]), short=bool(tb.short.iloc[-1])))
        return self._g4[1]

    def btc_move_1h(self):
        """|%| close-to-close move of BTC over the last closed 1h candle (refreshed at most once a minute)."""
        now = time.time()
        if self._btc1h and now - self._btc1h[0] < 60: return self._btc1h[1]
        raw = self.data.klines('BTCUSDT', '1h', 3)
        closed = [x for x in raw if float(x[6]) < now * 1000]
        mv = abs(float(closed[-1][4]) / float(closed[-2][4]) - 1) * 100 if len(closed) >= 2 else 0.0
        self._btc1h = (now, mv)
        return mv

    def funding_rate(self, sym):
        hit = self._fund.get(sym)
        if hit and time.time() - hit[0] < 300: return hit[1]
        f = float(self.data.premium(sym)['lastFundingRate'])
        self._fund[sym] = (time.time(), f)
        return f

    def _lot_risk(self, l):
        """Open risk of a lot to its stop (0 once the stop is past breakeven), incl. DCA safety orders not filled yet."""
        sd = 1 if l['side'] == 'LONG' else -1
        r = max(0.0, sd * (l['avg'] - l['stop'])) * l['qty']
        if l.get('levels'):
            for k in range(l.get('dca', 0), len(l['levels'])):
                r += l['q0'] * l['w'][k] * abs(l['levels'][k] - l['stop'])
        return r

    @staticmethod
    def _plan_risk(plan, qty):
        """Risk to the stop of `qty` of an entry plan (its stop distance; an older plan without one: its full planned risk).
        None = NOT computable (CAPS-01 r4/r5: unknown or invalid risk is never counted as zero - the caller fails closed)."""
        plan = plan if isinstance(plan, dict) else {}
        d, q = _finite_num(plan.get('stop_dist')), _finite_num(qty)
        if d is not None and q is not None and d >= 0 and q >= 0:
            v = d * q
            if math.isfinite(v): return v
        v = _finite_num(plan.get('risk_usd'))
        return v if v is not None and v >= 0 else None

    def _reserved_risk(self, skip_op=None):
        """CAPS-01 r2 (Codex #365): open risk of entry intents that are not lots yet, so the open-risk cap counts them -
        a resting maker entry (its full planned quantity: its fills only become a lot when the record is finalized and
        removed), an unconfirmed entry (removed when it becomes a lot) and a lot's pending add (not in lot qty until
        confirmed). Each intent is counted once: none of them is also in state['lots'] at the same time.
        CAPS-01 r4: + a grid's in-flight risk-adding order (op) not yet in a lot's qty or pending add. Returns None when ANY
        intent's risk cannot be computed (missing stop distance and planned risk, missing price/stop/qty): never zero."""
        out = 0.0
        for rec in (self.state.get('resting_entries') or {}).values():
            v = self._plan_risk(rec.get('plan'), rec.get('qty'))
            if v is None: return None
            out += v
        for u in (self.state.get('unconfirmed_entries') or {}).values():
            v = self._plan_risk(u.get('plan'), u.get('qty'))
            if v is None: return None
            out += v
        for l in self.state['lots'].values():
            p = l.get('pending')
            if isinstance(p, dict) and p.get('kind') == 'add':
                v = self._side_risk(l.get('side'), p.get('px'), l.get('stop'), p.get('qty'))
                if v is None: return None
                out += v
        for g in (self.state.get('grids') or {}).values():
            op = g.get('op') if isinstance(g, dict) else None
            if not isinstance(op, dict) or op.get('kind') not in ('open', 'add') or op.get('id') == skip_op: continue
            lk = (g.get('lots') or {}).get(op.get('side'))
            lot = self.state['lots'].get(lk) if lk else None
            if op['kind'] == 'add' and lot and (lot.get('pending') or {}).get('kind') == 'add': continue   # counted above
            if op['kind'] == 'open' and lot: continue                                                       # in its lot now
            v = self._side_risk(op.get('side'), op.get('px'), g.get('stop_lo') if op.get('side') == 'LONG' else g.get('stop_hi'),
                                op.get('qty'))
            if v is None: return None
            out += v
        return out

    @staticmethod
    def _side_risk(side, px, stop, qty):
        """max(0, signed px - stop) * qty, or None when any operand is missing or invalid (CAPS-01 r4/r5): each of price,
        stop and quantity is validated (finite, price > 0, stop > 0, qty >= 0) BEFORE a profitable stop is clamped to 0."""
        sd = {'LONG': 1, 'SHORT': -1}.get(side) if isinstance(side, str) else None
        px, stop, qty = _finite_num(px), _finite_num(stop), _finite_num(qty)
        if sd is None or px is None or stop is None or qty is None or px <= 0 or stop <= 0 or qty < 0: return None
        v = max(0.0, sd * (px - stop)) * qty
        return v if math.isfinite(v) else None

    def open_risk_room(self, add_risk, skip_op=None):
        """CAPS-01 r4: None when `add_risk` more stop risk fits under the open-risk cap (lots + every reserved intent);
        else the refusal reason. Unknown capital, unknown reserved risk or unknown add_risk refuse (fail closed)."""
        cap = self.guard_eq or self.last_eq or 0.0
        pct = RISK_CAP_POLICY['open_risk_pct']
        try: pct = min(pct, float(self.risk_rules_cfg()['open_risk_cap']['pct']))
        except (KeyError, TypeError, ValueError): pass
        if not (isinstance(cap, (int, float)) and math.isfinite(cap) and cap > 0): return 'bot capital unknown - no new risk'
        res = self._reserved_risk(skip_op=skip_op)
        if res is None: return OPEN_RISK_UNKNOWN
        add = _finite_num(add_risk)
        if add is None or add < 0: return 'risk of this order cannot be computed - not sent'
        tot = sum(self._lot_risk(l) for l in self.state['lots'].values()) + res + add
        if tot > pct / 100 * cap + 1e-9:
            return f'risk rule open_risk_cap: open risk to stops {tot / cap * 100:.2f}% > {pct:g}% of bot capital'
        return None

    def _corr(self, a, b):
        c = self.corr
        if not c or a not in c.get('symbols', []) or b not in c.get('symbols', []): return None
        return c['m'][c['symbols'].index(a)][c['symbols'].index(b)]

    # ------------------------------------------------------------ v3.1: portfolio risk rules
    def _rules_eval(self, sl, sym, side, size=None, manual=False, add=False):
        """[(rule, mode, message)] for every rule (not 'off') the entry would break. Data problems never block (logged)."""
        R, out = self.risk_rules_cfg(), []
        cap = self.guard_eq or self.last_eq or 0.0
        lots = list(self.state['lots'].values())
        mk = self.marks or {}
        size = size or {}
        r = R['coin_cap']
        if r['mode'] != 'off' and cap > 0:
            tot = sum(l['qty'] * mk.get(l['symbol'], l['avg']) for l in lots if l['symbol'] == sym) + size.get('notional', 0.0)
            if tot > r['x'] * cap: out.append(('coin_cap', r['mode'], f"{sym} exposure {tot:.0f} USDT > {r['x']:g}x bot capital ({r['x'] * cap:.0f})"))
        r = R['open_risk_cap']
        if r['mode'] != 'off' and cap > 0:
            res = self._reserved_risk()                                  # CAPS-01 r2: + intents; r4: unknown -> refused
            if res is None:
                out.append(('open_risk_cap', 'enforce', OPEN_RISK_UNKNOWN))
            else:
                tot = sum(self._lot_risk(l) for l in lots) + res + size.get('risk', 0.0)
                if tot > r['pct'] / 100 * cap: out.append(('open_risk_cap', r['mode'], f"open risk to stops {tot / cap * 100:.1f}% > {r['pct']:g}% of bot capital"))
        if manual: return out
        r = R['correlated_cap']
        if r['mode'] != 'off' and self.corr and not add:     # an add does not open a new correlated position
            same = {l['symbol'] for l in lots if l['side'] == side and l['symbol'] != sym}
            n = sum(1 for s2 in same if (self._corr(sym, s2) or 0) > r['rho'])
            if n >= r['n']: out.append(('correlated_cap', r['mode'], f"{n} open {side.lower()}s on coins correlated > {r['rho']:g} with {sym} (max {r['n']})"))
        r = R['btc_breaker']
        if r['mode'] != 'off' and not add:                   # the breaker pauses NEW trades; adds follow their plan
            try:
                b = self._breaker()
                if b and b['active']:
                    out.append(('btc_breaker', r['mode'], f"BTC moved {b['move']:.1f}% in an hour - entries paused until "
                                                          f"{datetime.fromtimestamp(b['until'], timezone.utc).isoformat(timespec='minutes')}"))
            except Exception as e: log.info(f'btc breaker: data unavailable ({e})')
        r = R['funding_filter']
        if r['mode'] != 'off':
            try:
                f = self.funding_rate(sym)
                if (side == 'LONG' and f > r['rate']) or (side == 'SHORT' and f < -r['rate']):
                    out.append(('funding_filter', r['mode'], f"funding {f * 100:.3f}% against a {side.lower()} (limit {r['rate'] * 100:.3f}%)"))
            except Exception as e: log.info(f'funding filter: data unavailable ({e})')
        return out

    def risk_caps_problems(self):
        """CAPS-01: every way the effective risk caps are looser than RISK_CAP_POLICY (empty list = compliant).
        One exemption: replay.run_replay - the offline engine-vs-backtest parity harness - sets offline_replay in code on an
        engine whose exchange is its own in-memory fake. Both must hold; an engine holding the real Binance client is always
        checked, and no setting, file or app path can set the flag."""
        if getattr(self, 'offline_replay', False) is True and not isinstance(self.trade, _REAL_FUTURES):
            return []
        P, S, out = RISK_CAP_POLICY, self.S, []
        def num(k):
            v = S.get(k, GLOBAL_DEFAULTS.get(k))
            try: v = float(v)
            except (TypeError, ValueError): return None
            return v if math.isfinite(v) else None
        dh, dd = num('DAILY_LOSS_HALT'), num('PEAK_DD_FLATTEN')
        if dh is None or not 0 < dh <= P['daily_loss_halt']:
            out.append(f"daily loss halt {S.get('DAILY_LOSS_HALT')!r} (policy: on, at most {P['daily_loss_halt'] * 100:g}%)")
        if dd is None or not 0 < dd <= P['peak_dd_flatten']:
            out.append(f"drawdown stop {S.get('PEAK_DD_FLATTEN')!r} (policy: on, at most {P['peak_dd_flatten'] * 100:g}%)")
        r = self.risk_rules_cfg()['open_risk_cap']
        try: pct = float(r.get('pct'))
        except (TypeError, ValueError): pct = None
        if r.get('mode') != 'enforce' or pct is None or not math.isfinite(pct) or not 0 < pct <= P['open_risk_pct']:
            out.append(f"open-risk cap {r.get('mode')} {r.get('pct')!r}% (policy: enforce, at most {P['open_risk_pct']:g}%)")
        return out

    def risk_caps_block(self):
        """CAPS-01: the entry refusal while the caps are looser than policy (None = compliant). Alerted once per change."""
        bad = self.risk_caps_problems()
        if not bad:
            self.resolve('risk-caps', 'risk caps meet the policy again'); return None
        msg = 'risk caps looser than policy - no new entries: ' + '; '.join(bad)
        self.err(msg, key='risk-caps')
        return msg

    def _rules_block(self, sl, sym, side, size=None, manual=False):
        caps = self.risk_caps_block()                   # CAPS-01: first, for every entry and add (manual too)
        if caps:
            self._rule_warns = []
            return caps
        cb = None if manual else CA.runtime_block(self, sl, testnet=TESTNET)
        cb = cb or (None if manual else self.f01_canary_block(sl))  # legacy C-F01 bound during migration
        if cb:
            self._rule_warns = []
            return cb
        hits = self._rules_eval(sl, sym, side, size, manual)
        self._rule_warns = [m for _, mode, m in hits if mode == 'warn']
        enf = [f'risk rule {n}: {m}' for n, mode, m in hits if mode == 'enforce']
        return enf[0] if enf else None

    def _breaker(self):
        """BTC circuit breaker: a > pct % move in the last hour pauses entries for `hours` (enforce) or warns (warn).
        In enforce mode with tighten, every winning lot's stop moves to breakeven when it trips."""
        r = self.risk_rules_cfg()['btc_breaker']
        if r['mode'] == 'off': return None
        k = 'breaker_until' if r['mode'] == 'enforce' else 'breaker_warn_until'
        now, mv = time.time(), self.btc_move_1h()
        if mv > r['pct']:
            was = (self.state.get(k) or 0) > now
            self.state[k] = max(self.state.get(k) or 0, now + r['hours'] * 3600)
            if not was:
                log.warning(f"BTC CIRCUIT BREAKER ({r['mode']}): BTC moved {mv:.1f}% in the last hour")
                self.notify(f"⚡ BTC moved {mv:.1f}% in an hour - " + (f"entries paused for {r['hours']:g}h" if r['mode'] == 'enforce' else 'warning only'))
                if r['mode'] == 'enforce' and r.get('tighten'): self._tighten_all()
                self.save_state()
        return dict(active=(self.state.get(k) or 0) > now, move=mv, until=self.state.get(k) or 0)

    def _tighten_all(self):
        for l in list(self.state['lots'].values()):
            m = (self.marks or {}).get(l['symbol'])
            if not m or l.get('pending') or l.get('manual'): continue
            sd = 1 if l['side'] == 'LONG' else -1
            be = l['avg'] * (1 + sd * BE_BUF)
            if sd * (m - be) > 0 and sd * (be - l['stop']) > 0 and self._replace_stop(l, be):
                log.info(f"BREAKER {l['symbol']} [{l['sleeve']}] stop moved to breakeven {l['stop']}")

    def risk_rules_status(self):
        """Current values vs limits of every portfolio risk rule, for the UI."""
        R, out = self.risk_rules_cfg(), {}
        cap = self.guard_eq or self.last_eq or 0.0
        lots = list(self.state['lots'].values()); mk = self.marks or {}
        per = {}
        for l in lots: per[l['symbol']] = per.get(l['symbol'], 0.0) + l['qty'] * mk.get(l['symbol'], l['avg'])
        top = max(per.items(), key=lambda x: x[1]) if per else (None, 0.0)
        v = top[1] / cap if cap else 0.0
        out['coin_cap'] = dict(mode=R['coin_cap']['mode'], value=round(v, 2), limit=R['coin_cap']['x'], ok=v <= R['coin_cap']['x'], detail=top[0])
        v = sum(self._lot_risk(l) for l in lots) / cap * 100 if cap else 0.0
        out['open_risk_cap'] = dict(mode=R['open_risk_cap']['mode'], value=round(v, 2), limit=R['open_risk_cap']['pct'], ok=v <= R['open_risk_cap']['pct'])
        rc = R['correlated_cap']; worst, detail = 0, None
        if self.corr:
            for side in ('LONG', 'SHORT'):
                ss = sorted({l['symbol'] for l in lots if l['side'] == side})
                for a in ss:
                    n = 1 + sum(1 for b in ss if b != a and (self._corr(a, b) or 0) > rc['rho'])
                    if n > worst: worst, detail = n, f'{a} {side.lower()}'
        out['correlated_cap'] = dict(mode=rc['mode'], value=worst, limit=rc['n'], ok=worst <= rc['n'], detail=detail if self.corr else 'correlation not computed yet')
        rb = R['btc_breaker']
        try: mv = self.btc_move_1h() if rb['mode'] != 'off' else None
        except Exception: mv = None
        until = self.state.get('breaker_until' if rb['mode'] == 'enforce' else 'breaker_warn_until') or 0
        out['btc_breaker'] = dict(mode=rb['mode'], value=None if mv is None else round(mv, 2), limit=rb['pct'], ok=until <= time.time(),
                                  paused_until=datetime.fromtimestamp(until, timezone.utc).isoformat(timespec='minutes') if until > time.time() else None)
        rf = R['funding_filter']; fr = {s: v_[1] for s, v_ in self._fund.items() if time.time() - v_[0] < 3600}
        worst = max(fr.items(), key=lambda x: abs(x[1])) if fr else (None, 0.0)
        out['funding_filter'] = dict(mode=rf['mode'], value=round(worst[1], 6), limit=rf['rate'], ok=abs(worst[1]) <= rf['rate'], detail=worst[0])
        return out

    # ------------------------------------------------------------ v3.1: risk governor (equity rules)
    def _gov_rules(self):
        G = self.S.get('GOVERNOR') or {}
        out = []
        for r in G.get('rules', []) or []:
            if not isinstance(r, dict) or r.get('if') not in ('growth_gte', 'dd_gte') or not isinstance(r.get('then'), dict): continue
            out.append(r)
        return G.get('mode', 'off'), out

    def governor_tick(self):
        """Evaluate the equity rules (called from check_guards). 'suggest': notify once per trigger; 'auto': apply."""
        mode, rules = self._gov_rules()
        gs = self.state.setdefault('governor', dict(rules={}, last_switch=0, since=self.S.get('CAP_SINCE')))
        if mode not in ('suggest', 'auto') or not rules:
            gs['rules'] = {}; return
        if gs.get('since') != self.S.get('CAP_SINCE'):               # fresh capital cycle: every rule starts over
            gs['rules'] = {}; gs['since'] = self.S.get('CAP_SINCE')
        g = self.guard_eq
        if not g: return
        info = self.capital_info()
        growth = info.get('growth') or 0.0
        peak = self.state.get('peak_equity') or g
        dd = max(0.0, (1 - g / peak) * 100) if peak else 0.0
        now = time.time()
        for i, r in enumerate(rules):
            sig = json.dumps(r, sort_keys=True)
            rs = gs['rules'].get(str(i))
            if not rs or rs.get('sig') != sig: rs = gs['rules'][str(i)] = dict(sig=sig, on=False)
            cond = (growth >= r['value']) if r['if'] == 'growth_gte' else (dd >= r['value'])
            if not rs['on']:
                if not cond: continue
                rs.update(on=True, t=now, peak=peak, done=False)
                what = f"risk x{r['then']['risk_mult']}" if 'risk_mult' in r['then'] else f"profile '{r['then'].get('profile')}'"
                trig = f"{'growth' if r['if'] == 'growth_gte' else 'drawdown'} {growth if r['if'] == 'growth_gte' else dd:.1f}% >= {r['value']}%"
                if mode == 'suggest':
                    self.notify(f'🧭 Risk governor suggests {what} ({trig})'); log.info(f'GOVERNOR suggests {what} ({trig})')
                else:
                    log.warning(f'GOVERNOR {what} ({trig})'); self.notify(f'🧭 Risk governor: {what} ({trig})')
            elif r.get('until') == 'new_high':
                if g > (rs.get('peak') or peak): rs['on'] = False; log.info(f'GOVERNOR rule {i + 1} released at a new equity high')
            elif r.get('until') == 'reset':
                pass
            elif not cond:
                rs['on'] = False
            if rs['on'] and mode == 'auto' and 'profile' in r['then'] and not rs.get('done'):
                key = r['then']['profile']
                if key not in PRESETS: rs['done'] = True; self.err(f'governor: unknown profile {key}')
                elif FC.CANARY_KEY in self.S:                # FACTORY-F01-ACT-01: no automatic profile switch while staged
                    rs['done'] = True; self.err(f'governor: profile switch to {key} refused - {PRESET_FROZEN}')
                elif now - (gs.get('last_switch') or 0) >= GOV_COOLDOWN_S:
                    self.apply_preset(key); gs['last_switch'] = now; rs['done'] = True
                    self.notify(f"🧭 Risk governor switched the profile to {PRESETS[key]['name']} (open trades keep their own management)")

    def governor_mult(self):
        """Risk multiplier for NEW entries from active 'auto' rules: product, clipped to 0.05-2 (martingale capped at 2x)."""
        mode, rules = self._gov_rules()
        if mode != 'auto': return 1.0
        rs = (self.state.get('governor') or {}).get('rules', {})
        m = 1.0
        for i, r in enumerate(rules):
            if 'risk_mult' in r['then'] and rs.get(str(i), {}).get('on'): m *= float(r['then']['risk_mult'])
        return float(min(GOV_MULT_MAX, max(0.05, m)))

    def governor_status(self):
        mode, rules = self._gov_rules()
        gs = self.state.get('governor') or {}
        g = self.guard_eq or 0; peak = self.state.get('peak_equity') or g
        out = dict(mode=mode, growth=(self.capital_info().get('growth') if g else None), dd=round(max(0.0, (1 - g / peak) * 100), 2) if peak else 0.0,
                   risk_mult=self.governor_mult(), last_switch=gs.get('last_switch') or None,
                   cooldown_h=round(max(0.0, GOV_COOLDOWN_S - (time.time() - (gs.get('last_switch') or 0))) / 3600, 1), rules=[], high_risk=False)
        for i, r in enumerate(rules):
            st_ = (gs.get('rules') or {}).get(str(i), {})
            m = r['then'].get('risk_mult')
            hr = m is not None and float(m) > 1 and r['if'] == 'dd_gte'          # martingale-style: more risk after losing
            out['high_risk'] = out['high_risk'] or hr
            out['rules'].append(dict(rule=r, active=bool(st_.get('on')), since=st_.get('t'), high_risk=hr,
                                     capped=m is not None and float(m) > GOV_MULT_MAX,
                                     suggestion=(mode == 'suggest' and bool(st_.get('on')))))
        return out

    # ------------------------------------------------------------ v3.1: trailing entries (checked on marks)
    def _trail_entries(self, marks):
        changed = False
        pe = self.state['pending_entries']
        for k, p in list(pe.items()):
            sl = next((x for x in self.S['SLEEVES'] if x['id'] == p['sleeve']), None)
            sg = p['sg']; sym, side = p['symbol'], p['side']
            def cancel(why):
                pe.pop(k, None); log.info(f'TRAIL ENTRY {sym} {side} [{p["sleeve"]}] cancelled: {why}')
                if sl: self.miss(sl, sym, side, sg, why)
            if sl is None:
                pe.pop(k, None); changed = True
                self._audit_cand(p['sleeve'], sym, side, sg, 'not_taken', 'trailing entry cancelled: strategy slot removed')   # T05a
                continue
            if time.time() > p['until']: cancel('trailing entry expired (no rebound in time)'); changed = True; continue
            blk = self.entry_block(sl, sym, side, sg=sg, skip_pending=k)
            if blk: cancel(f'trailing entry cancelled: {blk}'); changed = True; continue
            m = marks.get(sym)
            if not m: continue
            sd = 1 if side == 'LONG' else -1
            ext = min(p['ext'], m) if sd == 1 else max(p['ext'], m)
            if ext != p['ext']: p['ext'] = ext; changed = True
            if sd * (m - (ext + sd * p['dev'] * p['atr'])) < 0: continue
            pe.pop(k, None); changed = True
            log.info(f'TRAIL ENTRY {sym} {side} [{sl["id"]}] triggered at {m} (extreme {ext:.6g})')
            self.last_skip = ''
            try:
                ok = self.open_lot(sl, sym, side, dict(sg, close=m), None, self.last_eq or self.equity())
            except Exception as e:
                ok = False; self.err(f'trailing entry {sym} [{sl["id"]}] failed: {e}'); self.last_skip = f'order failed: {e}'
            if not ok: self.miss(sl, sym, side, sg, self.last_skip or 'order failed')
            else: self._audit_opened(sl, sym, side, sg)          # T05a: terminal 'taken' (or 'order_placed' for a maker order)
        return changed

    # ------------------------------------------------------------ v3.1: maker (post-only) entries
    # A resting entry lives in state['resting_entries'] from BEFORE its order is sent until its fills became a lot:
    # polled by client order id every manage pass, cancelled on timeout, re-priced up to MAKER_REPRICE times within
    # MAKER_WAIT_S seconds, then (MAKER_FALLBACK) the rest goes at market. Partial fills always become a lot.
    def _maker_start(self, plan):
        k = f"ME|{plan['sl']['id']}|{plan['sym']}|{plan['side']}"
        if k in self.state['resting_entries']: self.last_skip = 'an entry is already working on this coin'; return False
        rec = dict(key=k, sleeve=plan['sl']['id'], symbol=plan['sym'], side=plan['side'], qty=plan['qty'], filled=0.0, cost=0.0,
                   n=0, t0=time.time(), status='between', cid=None, plan=plan)
        self.state['resting_entries'][k] = rec
        try:
            self._maker_place(rec)
        except Exception:
            if rec['status'] != 'open': self.state['resting_entries'].pop(k, None)   # nothing was sent: forget it
            self.save_state(); raise
        self.save_state()
        self.last_skip = 'maker entry working'
        return True

    def _maker_place(self, rec):
        sym, r = rec['symbol'], self.rules[rec['symbol']]
        pb = self.persist_block()                                    # AUD-05 r2: no new resting order while state is untrusted
        if pb: raise RuntimeError(f'maker entry {sym} not sent: {pb}')
        sb = self.new_risk_fence(sym)                                # CAPS-01 r2/r11 + LANE3-F1: no new or re-priced resting
        if sb: raise RuntimeError(f'maker entry {sym} not sent: {sb}')   # entry while capped or fenced (final dispatch)
        rem = self._rd(rec['qty'] - rec['filled'], r['step'])
        bt = self.trade._req('GET', '/fapi/v1/ticker/bookTicker', dict(symbol=sym))
        px = float(bt['bidPrice'] if rec['side'] == 'LONG' else bt['askPrice'])
        cid = new_cid('zm')
        rec.setdefault('px0', px)                                    # T05: first posted price = the maker expectation
        prev = {k_: rec.get(k_) for k_ in ('cid', 'price', 'placed_t', 'status', 'n')}
        rec.update(cid=cid, price=px, placed_t=time.time(), status='open', n=rec['n'] + 1)
        try:
            self._save_wal()                             # recorded BEFORE it is sent: never unaccounted
        except Exception:
            rec.update(prev); raise                                  # AUD-05 r2: not durable -> not sent
        try:
            o = self.trade._order(dict(symbol=sym, side='BUY' if rec['side'] == 'LONG' else 'SELL', positionSide=rec['side'], type='LIMIT',
                                       timeInForce='GTX', quantity=self._fmt(rem, r['step']), price=self._fmt(self._rd(px, r['tick']), r['tick']),
                                       newClientOrderId=cid, newOrderRespType='RESULT'), adds_risk=True)   # CLOCK-1021
            log.info(f"MAKER entry {sym} {rec['side']} {rem} @ {px} (try {rec['n']})")
            if o and o.get('status') in ('EXPIRED', 'REJECTED', 'CANCELED', 'FILLED'): self._maker_done_order(rec, o)
        except AmbiguousOrder as e:
            self.err(f'maker entry {sym} unconfirmed ({e}) - polled by its id')     # status stays 'open': resolved by get_order
        except BinanceError as e:                                                   # e.g. -5022 post-only would take: re-price
            log.info(f'maker entry {sym} rejected: {e}'); rec['status'] = 'between'

    @staticmethod
    def _mk_key(rec):
        return (rec.get('symbol'), rec.get('side'), rec.get('t0'))

    def _maker_done_order(self, rec, o):
        ex = float(o.get('executedQty') or 0)
        if ex > 0:
            px = float(o.get('avgPrice') or 0) or rec['price']
            rec['filled'] += ex; rec['cost'] += ex * px
            if not float(o.get('avgPrice') or 0): rec['px_unknown'] = True    # EXEC-CAL-00: booked at the limit (audit only)
            try:                                                     # EXEC-CAL-00: memory only (ids are never saved)
                self._mk_refs.setdefault(self._mk_key(rec), []).append(self._order_ref(o, ex, rec['price'], rec.get('cid')))
            except Exception: pass
        rec['status'] = 'between'

    def _maker_poll(self, k, marks):
        rec = self.state['resting_entries'][k]
        sym, r = rec['symbol'], self.rules[rec['symbol']]
        K, T = int(self.S.get('MAKER_REPRICE', 3)), float(self.S.get('MAKER_WAIT_S', 40))
        slice_s = T / (K + 1)
        # T03c r2 follow-up: a record whose plan came through the above-cap exception (only older code let one rest) is never
        # re-priced on that old approval: its resting order is cancelled now and the record finalized without a market
        # fallback - whatever filled becomes a lot through the normal finalize path.
        legacy = LEGACY_LEV_EXC_MAKER if (rec.get('plan') or {}).get('lev_exception') else None
        if not legacy:                                               # CAPS-01 r2: caps looser than policy -> the resting
            cb = self.new_risk_fence(sym)                                 # order is cancelled, never re-priced, no market fallback
            if cb: legacy = f'{cb} - maker entry not re-priced, no market fallback'   # (r11: also a coin fenced for new risk)
        if self._ue_by_cid(rec.get('cid')):                       # CAPS-01 r5: finish an interrupted handover
            self._normalize_order_owners(); return True
        if rec['status'] in ('open', 'cancelling'):
            o = self.trade.get_order(sym, rec['cid'])
            age = time.time() - rec['placed_t']
            if o is None:
                if age < 20: return False                            # may not be visible yet
                return self._maker_unknown(k, rec)                   # CAPS-01 r4: NOT proof it never reached Binance
            elif o.get('status') in ('FILLED', 'CANCELED', 'EXPIRED', 'REJECTED', 'EXPIRED_IN_MATCH'):
                self._maker_done_order(rec, o)
            elif rec['status'] == 'open' and (age >= slice_s or legacy):
                if legacy: log.warning(f"{sym}: {legacy} - cancelling its resting order")
                self.trade.cancel(sym, f"c:{rec['cid']}"); rec['status'] = 'cancelling'; rec['cancel_t'] = time.time()
                return True                                          # final fill read on the next pass
            elif rec['status'] == 'cancelling' and time.time() - rec.get('cancel_t', 0) > 30:
                self.trade.cancel(sym, f"c:{rec['cid']}"); rec['cancel_t'] = time.time(); return True
            else:
                return False
        rem = self._rd(rec['qty'] - rec['filled'], r['step'])
        px_ = (marks or {}).get(sym) or rec.get('price') or rec['plan']['px']
        small = rem < r['min_qty'] or rem * px_ < r['min_notional']
        if not legacy and not small and rec['n'] <= K and time.time() - rec['t0'] < T:
            self._maker_place(rec); return True
        self._maker_finalize(k, rem, small, px_, no_fallback=legacy)
        return True

    def _maker_unknown(self, k, rec):
        """CAPS-01 r4 (Codex #365): a sent maker order whose lookup says 'not found' is not proof that it never reached
        Binance or did not (partly) fill. Its ownership is never dropped: a best-effort cancel by its client id, then the
        unknown order (its client id, the quantity it was placed for) is written as an unconfirmed entry BEFORE the resting
        record goes - the AUD-03b path keeps it reserved, blocks a second entry on the coin/side, protects any position it
        produced with a provisional stop and settles it from its order record. Fills already known from earlier final
        records still become a lot through the normal finalize path (no market fallback)."""
        sym, r = rec['symbol'], self.rules[rec['symbol']]
        try: self.trade.cancel(sym, f"c:{rec['cid']}")
        except Exception as ex: log.info(f"maker entry {sym}: cancel of unknown order {rec['cid']} failed ({type(ex).__name__})")
        unk = self._rd(rec['qty'] - rec['filled'], r['step'])
        # CAPS-01 r5/r6 (Codex): no transitional record. The unconfirmed entry is inserted in memory only, then the resting
        # record leaves memory in the SAME step that books its known fills: the FIRST durable write after this point
        # (the lot's own write-ahead in _create_lot, or the strict save below when nothing was filled) already holds the
        # finished handover - a state with the resting record gone, its known fills as a lot and the unconfirmed entry
        # owning the order. Every snapshot is a state the loader accepts (no new status); idempotent by client id.
        uk = None
        if unk > 0 and not self._ue_by_cid(rec['cid']):
            uk = self._remember_unconfirmed(dict(rec['plan'], qty=unk), rec['cid'], save=False)
        if rec['filled'] <= 0:
            self.state['resting_entries'].pop(k, None)
            try:
                self._save_wal()
            except Exception:
                self.state['resting_entries'][k] = rec                 # not durable: nothing handed over (polled again)
                if uk: self.state['unconfirmed_entries'].pop(uk, None)
                raise
            self._mk_refs.pop(self._mk_key(rec), None)
        else:
            self._maker_finalize(k, 0.0, True, (self.marks or {}).get(sym) or rec.get('price') or rec['plan']['px'],
                                 no_fallback='maker order record not found - its remainder is settled as an unconfirmed entry')
            self._save_wal()                                           # strict: the finished handover is durable
        self.err(f"maker entry {sym} {rec['side']}: maker order record not found on Binance - handed to unconfirmed-entry "
                 f"reconciliation, no market fallback (client id {rec['cid']}, {unk:g})")
        return True

    def _ue_by_cid(self, cid):
        return [uk for uk, u in (self.state.get('unconfirmed_entries') or {}).items() if cid and u.get('cid') == cid]

    def _normalize_order_owners(self):
        """CAPS-01 r5 (Codex #365): one exchange order has ONE owner before fills or protection are reconciled. A resting
        maker record whose client id an unconfirmed entry already owns (a state saved mid-handover by older code) finishes
        the handover - its known fills become a lot (no market fallback), the unconfirmed entry owns the order; until that
        succeeds the record is left exactly as it is (valid, over-reserved, never polled again); two unconfirmed entries
        with one client id merge into the oldest (its provisional stop kept; a second provisional stop is cancelled)."""
        changed = False
        ue = self.state.get('unconfirmed_entries') or {}
        for k, rec in list((self.state.get('resting_entries') or {}).items()):
            if self._ue_by_cid(rec.get('cid')):
                for uk_ in self._ue_by_cid(rec.get('cid')): ue[uk_]['emg_check'] = True   # r9: carried by the transfer's own
                try: self._maker_unknown(k, rec)                                       # write: may own an emergency stop
                except Exception as e: self.err(f'maker entry {k}: handover not finished ({e}) - retried next pass')
                changed = True
        seen = {}
        for uk in sorted(ue, key=lambda x: (ue[x].get('t') or 0, x)):
            cid = ue[uk].get('cid')
            if not cid: continue
            if cid not in seen: seen[cid] = uk; continue
            keep, dup = ue[seen[cid]], ue.pop(uk)
            if dup.get('prov') and not keep.get('prov'):
                keep['prov'], keep['prov_qty'] = dup['prov'], dup.get('prov_qty', 0.0)
            elif dup.get('prov') and dup['prov'] != keep.get('prov'):
                self._cancel_or_park(dup['symbol'], dup['prov'])
            self.err(f"ENTRY {dup['symbol']} {dup['side']}: duplicate owner of order {cid} merged (one order, one owner)")
            changed = True
        if changed: self.save_state()
        return changed

    def _maker_finalize(self, k, rem, small, px, no_fallback=None):
        rec = self.state['resting_entries'].pop(k)
        plan, r = rec['plan'], self.rules[rec['symbol']]
        mrefs = self._mk_refs.pop(self._mk_key(rec), None)               # EXEC-CAL-00: None after a restart (not known)
        if mrefs is not None and (not all(mrefs) or abs(sum(x['exec'] for x in mrefs) - rec['filled']) > 1e-9 * max(1.0, rec['filled'])):
            mrefs = None                                                 # incomplete correlation: no enrichment, no limit diagnostic
        sl = next((x for x in self.S['SLEEVES'] if x['id'] == rec['sleeve']), None) or dict(plan['sl'], enabled=False, max_pos=0)
        sg = dict(plan['sg'], close=px)
        fallback = bool(self.S.get('MAKER_FALLBACK', True)) and not small and not no_fallback
        buy = rec['side'] == 'LONG'
        if rec['filled'] > 0:
            q = self._rd(rec['filled'], r['step']); avg = rec['cost'] / rec['filled']
            mrec = self._fill_rec('entry_maker', rec['symbol'], rec['side'], buy, rec.get('px0') or rec.get('price'), avg, plan['qty'], q,
                                  rec.get('t0'), signal_px=plan['px'], maker_tries=rec['n'])
            st = dict(fallback_skipped=no_fallback) if no_fallback and rem > 0 else {}   # fallback state, only from what actually happened
            ok = self._create_lot(plan, q, avg, maker_qty=q, cost_ref=self._cost_link(mrec))
            lot = self.state['lots'].get(getattr(self, '_last_lot_key', None))
            self._audit_cand(sl, rec['symbol'], rec['side'], plan['sg'], 'taken' if ok and lot else 'not_taken',   # T05a terminal
                             None if ok and lot else (self.last_skip or 'maker lot not created'))
            if fallback and rem > 0:
                blk = (self.entry_block(sl, rec['symbol'], rec['side'], manual=True)
                       or self._lev_exception_block(rec['symbol'], bool(plan.get('lev_exception')))
                       or (self._tb_on() and self._tb_opposite(rec['symbol'], rec['side'])     # TRUE-BOOK-03: no remainder into
                           and 'true_book/opposite_side_funding_ambiguity')                     # an opposite-side symbol
                       or self._tb_add_block(lot, rem, px)) if ok and lot else None      # TRUE-BOOK-01: the book's limits too
                if not (ok and lot): st['fallback_skipped'] = 'maker lot not created'
                elif blk: st['fallback_blocked'] = blk
                else:
                    st['fallback_attempted'] = True; self._last_order = None
                    try: ran = self._add_qty(lot, rem, px, 'entry_fallback')
                    except AmbiguousOrder as e: st['fallback_pending'] = str(e)[:160]; self.err(f"maker fallback {rec['symbol']}: {e}")
                    except Exception as e: st['fallback_failed'] = str(e)[:160]; self.err(f"maker fallback {rec['symbol']}: {e}")
                    else:
                        if not ran: st = dict(fallback_skipped='remainder below the Binance minimum')
                        elif self._fb_confirmed(self._last_order): st['fallback_confirmed'] = True
                        else: st['fallback_unconfirmed'] = 'Binance answered without an executed quantity'
                        self._replace_stop(lot)
            if mrec: mrec.update(st)
            if mrec and rec.get('px_unknown'): fill_px_unknown(mrec)     # EXEC-CAL-00: the limit is not an executed price
            self._fill_emit(mrec, mrefs)
            return
        blk = (self.entry_block(sl, rec['symbol'], rec['side'], sg=sg)
               or self._lev_exception_block(rec['symbol'], bool(plan.get('lev_exception')))) if fallback else None
        mrec = self._fill_rec('entry_maker', rec['symbol'], rec['side'], buy, rec.get('px0') or rec.get('price'), None, plan['qty'], 0,
                              rec.get('t0'), outcome='unfilled', signal_px=plan['px'], maker_tries=rec['n'], fallback_blocked=blk or None)
        if mrec and no_fallback: mrec['fallback_skipped'] = no_fallback
        try:
            if fallback:
                if blk: self.miss(sl, rec['symbol'], rec['side'], sg, f'maker entry not filled; market fallback blocked: {blk}'); return
                log.info(f"MAKER entry {rec['symbol']} not filled - market fallback")
                st = dict(fallback_attempted=True); self._last_order = None
                try: ok = self._market_entry(dict(plan, px=px, fallback=True, signal_px=plan['px'], maker_tries=rec['n']))
                except Exception as e:
                    st['fallback_failed'] = str(e)[:160]
                    if mrec: mrec.update(st)
                    self._audit_cand(sl, rec['symbol'], rec['side'], plan['sg'], 'not_taken', f'order failed: {e}')   # T05a terminal
                    raise                                                # unchanged: the error propagates as before
                lo = self._last_order or {}
                if lo.get('pending'): st['fallback_pending'] = lo['pending']
                elif self._fb_confirmed(lo): st['fallback_confirmed'] = True
                elif lo.get('rec'): st['fallback_unconfirmed'] = 'Binance answered without an executed quantity'
                else: st['fallback_failed'] = (self.last_skip or 'order failed')[:160]
                if not ok and lo.get('rec'): st['fallback_note'] = (self.last_skip or 'lot not created')[:160]
                if mrec: mrec.update(st)
                if not ok: self.miss(sl, rec['symbol'], rec['side'], sg, self.last_skip or 'order failed')
                else: self._audit_cand(sl, rec['symbol'], rec['side'], plan['sg'], 'taken')   # T05a terminal: fallback lot
            else:
                self.miss(sl, rec['symbol'], rec['side'], sg, f'maker entry not filled; {no_fallback}' if no_fallback
                          else 'maker entry not filled (no market fallback)')
        finally:
            self._fill_emit(mrec)

    # ------------------------------------------------------------ panel actions
    def manual_trade(self, sym, side, risk_pct, stop_atr, tp_r=None):
        risk_pct, stop_atr = float(risk_pct), float(stop_atr)
        if not 0 < risk_pct <= MANUAL_MAX_RISK: raise ValueError(f'manual risk must be between 0 and {MANUAL_MAX_RISK * 100:.0f}% of bot capital')
        if not 0.5 <= stop_atr <= 10: raise ValueError('stop distance must be 0.5-10 ATR')
        if tp_r is not None and not 0.5 <= float(tp_r) <= 50: raise ValueError('take profit must be 0.5-50 R')
        if not SYM_RE.match(sym or ''): raise ValueError('bad symbol')
        with self.lock:
            eq = self.equity()
            df = self.candles(sym, '4h')
            sg = dict(close=float(df.c.iloc[-1]), atr=float(df.atr.iloc[-1]), time=now_utc().isoformat(timespec='minutes'))
            return self.open_lot(None, sym, side, sg, df, eq, risk=risk_pct, manual=True, stop_atr=stop_atr, tp_r=tp_r)

    def take_signal(self, sleeve_id, sym):
        """Open a trade now from a signal shown on the Signals tab (uses that slot's risk and management)."""
        with self.lock:
            sl = next((x for x in self.S['SLEEVES'] if x['id'] == sleeve_id), None)
            if not sl: raise ValueError('unknown strategy slot')
            sg = self.signals.get(f'{sleeve_id}|{sym}')
            if not sg or not (sg['le'] or sg['se']): raise ValueError('no active signal for this coin/slot')
            side = 'LONG' if sg['le'] else 'SHORT'
            block = self.entry_block(sl, sym, side)
            if block: raise ValueError(block)
            eq = self.equity()
            if not self.open_lot(sl, sym, side, sg, self.candles(sym, sl['tf']), eq, ctrl=False):   # hand action: no CTRL-01
                raise ValueError(self.last_skip or 'not opened')
            return True

    def move_stop(self, key, price):
        with self.lock:
            lot = self.state['lots'][key]
            sd = 1 if lot['side'] == 'LONG' else -1
            mark = self._protective_mark(lot['symbol'])
            if sd * (price - mark) >= 0: raise ValueError(f'stop must be on the losing side of the current price {mark}')
            if not self._replace_stop(lot, price, owner=True):     # AUD-04: also takes over from a stop placed outside the bot
                raise ValueError('Binance did not accept the new stop - the previous stop is still active')
            self.save_state()
            log.info(f"STOP MOVED {lot['symbol']} [{lot['sleeve']}] -> {lot['stop']}")

    def _protective_mark(self, sym):
        """T05b: the price a manual stop move is validated against. A critical read (never refused by the outage
        circuit), else the mark cache if fresh. Unknown -> refuse: a stop already through the price makes
        _replace_stop close at market, so the side check is never skipped (the previous stop stays active)."""
        why = None
        try:
            try: mk = self.trade.marks(critical=True)
            except TypeError: mk = self.trade.marks()
            if mk.get(sym): return mk[sym]
        except Exception as ex:
            why = ex
        if (self.marks or {}).get(sym) and time.time() - (self.marks_t or 0) <= MARK_FRESH_S:
            return self.marks[sym]
        raise ValueError(f'current price of {sym} unavailable ({why or "no mark"}) - stop not moved, the previous stop is still active')

    def flatten(self, manual_too=True):
        """Close every (bot) position. Returns {'closed': [...], 'failed': [[key, error]], 'still_open': {...}}.
        Failed closes keep their exchange stop. Entries are paused either way."""
        with self.lock:
            res = dict(closed=[], failed=[], still_open={})
            for k in list(self.state['lots']):
                if manual_too or not self.state['lots'][k].get('manual'):
                    try: self.close_lot(k, 'flatten'); res['closed'].append(k)
                    except Exception as e: res['failed'].append([k, str(e)[:160]]); self.err(f'flatten {k}: {e}')
            self.S['ENTRIES_PAUSED'] = True; self.save_settings()
            if self.state.get('unconfirmed_entries'):                 # AUD-03b: not a lot yet - settled + protected by reconcile
                res['unconfirmed'] = sorted(f"{u['symbol']}|{u['side']}" for u in self.state['unconfirmed_entries'].values())
            if not self.dry:
                try:
                    live = self.trade.positions()
                    syms = {k.split('|')[1] for k in res['closed'] + [f[0] for f in res['failed']]}
                    res['still_open'] = {f'{a}|{b}': q for (a, b), q in live.items() if a in syms}
                except Exception as e:
                    res['still_open'] = {'?': f'could not verify: {e}'}
            return res
