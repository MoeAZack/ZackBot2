"""Minimal Binance USD-M futures REST client (requests + HMAC), hedge-mode aware."""
import email.utils, hashlib, hmac, math, os, random, re, threading, time, urllib.parse, uuid
import requests

MAINNET = 'https://fapi.binance.com'
TESTNET = 'https://testnet.binancefuture.com'


class BinanceError(Exception):
    def __init__(self, code, msg):
        super().__init__(f'{code}: {msg}')
        self.code, self.msg = code, msg


class ClockRejected(BinanceError):
    """CLOCK-1021: Binance kept refusing a signed request's timestamp (-1021) after the client resynced its server-time
    offset and re-signed (and, for a request that does not add risk, widened recvWindow). The request was REJECTED, never
    executed: callers treat it as a definitive failure (it is a BinanceError with code -1021), and the engine raises a
    clock alert from it."""


def testnet_faults(base, kind):
    """T03c exceptional-path canary: symbols for which a controlled testnet failure of `kind` is injected, from the env
    flag ZB_TESTNET_FAULTS="lev_refuse:SOLUSDT,lev_refuse:ETHUSDT". Always empty unless `base` is exactly TESTNET, so the
    flag can never change a mainnet client. Malformed entries are ignored."""
    if base != TESTNET: return frozenset()
    out = set()
    for item in (os.environ.get('ZB_TESTNET_FAULTS') or '').split(','):
        k, _, sym = item.strip().partition(':')
        if k == kind and sym.isalnum() and sym.isupper(): out.add(sym)
    return frozenset(out)


READ_OUTAGE_MAX_S = 600
_READ_OUTAGE_PREFIX = re.compile(r'/fapi/[A-Za-z0-9/]+')


def testnet_read_outage(base):
    """T05b runtime canary: (seconds, path_prefix) of a controlled read outage from ZB_TESTNET_FAULTS="read_outage:<s>" or
    "read_outage:<s>:<path-prefix>" (e.g. read_outage:90:/fapi/v2/positionRisk), else None. Same gate as testnet_faults:
    None unless `base` is exactly TESTNET. <s> is a whole number 1..READ_OUTAGE_MAX_S; anything else is ignored (inert).
    Only non-critical GET status reads are affected (see Futures._injected_read_outage); orders never are."""
    if base != TESTNET: return None
    for item in (os.environ.get('ZB_TESTNET_FAULTS') or '').split(','):
        k, _, rest = item.strip().partition(':')
        if k != 'read_outage': continue
        sec, _, prefix = rest.partition(':')
        if not re.fullmatch(r'[1-9][0-9]{0,2}', sec) or int(sec) > READ_OUTAGE_MAX_S: continue
        if prefix and not _READ_OUTAGE_PREFIX.fullmatch(prefix): continue
        return int(sec), prefix or '/fapi/'
    return None


class _InjectedBusy:
    """What _req sees for an injected read: Binance answered HTTP 503 (code -1007). No network call is made."""
    status_code, headers = 503, {}


FINAL_STATUS = ('FILLED', 'EXPIRED', 'CANCELED', 'REJECTED', 'EXPIRED_IN_MATCH')   # AUD-03: executedQty is final


class AmbiguousOrder(Exception):
    """An order request may or may not have reached Binance and its status could not be confirmed.
    .tag is a cancel tag for it ('c:<clientOrderId>' or 'ac:<clientAlgoId>') when one is known."""
    def __init__(self, msg, tag=None):
        super().__init__(msg); self.tag = tag


class ExchangeUnavailable(BinanceError):
    """T05b: a READ was not sent because Binance is in a known outage (shared cooldown). No order is involved.
    The message is stable (no countdown) so repeated activity lines coalesce; the seconds are in .retry_in."""
    def __init__(self, msg, retry_in=None):
        super().__init__(-1007, msg); self.retry_in = retry_in; self.kind = 'read'


RETRY_AFTER_MAX = 60.0


def retry_after(headers, now=None):
    """Retry-After as finite seconds in [0, RETRY_AFTER_MAX]: numeric seconds or an HTTP-date; anything else -> 0.
    Never raises (it is parsed inside the order path, where an exception would skip the client-id lookup)."""
    try:
        v = (headers or {}).get('Retry-After')
        if v is None or str(v).strip() == '': return 0.0
        v = str(v).strip()
        try:
            sec = float(v)
        except ValueError:
            dt = email.utils.parsedate_to_datetime(v)
            sec = dt.timestamp() - (time.time() if now is None else now)
        if not math.isfinite(sec): return 0.0
        return min(RETRY_AFTER_MAX, max(0.0, sec))
    except Exception:
        return 0.0


_SIGNED_QS = re.compile(r'(/[A-Za-z0-9_./-]*)\?[^\s\'")]*')


def scrub(text):
    """Drop URL query strings (timestamp / signature / ids) from an error text: signatures are never shown, and a
    per-request timestamp would make every repeat of the same failure look like a new message."""
    return _SIGNED_QS.sub(r'\1', str(text))


def _scrubbed(ex):
    """The same requests exception type, with the query string removed and NO chained cause/context: requests chains the
    urllib3 error whose text holds the full signed URL, and a logged traceback (panel action / job) would print it."""
    msg = scrub(ex)
    try: clean = type(ex)(msg)
    except Exception: clean = requests.ConnectionError(msg)
    clean.__cause__, clean.__suppress_context__ = None, True
    return clean


class ExchangeHealth:
    """T05b (local draft): one shared, bounded circuit for transient Binance failures, per client.
    ok -> degraded (a transient failure) -> outage (OUTAGE_FAILS in a row, or no success for OUTAGE_S) -> ok (any success).
    While in outage a read inside the cooldown fails fast without touching the network; one probe per window is let
    through (half-open). Orders are never refused here: they always go through _order() (idempotent by client id)."""
    OUTAGE_FAILS, OUTAGE_S, COOL_MIN, COOL_MAX = 3, 30.0, 2.0, 60.0

    def __init__(self, clock=time.monotonic):
        self.clock, self.lock = clock, threading.Lock()
        self.state, self.since, self.fails, self.first_fail = 'ok', None, 0, None
        self.cool, self.next_probe, self.last_ok, self.last_fail = 0.0, 0.0, None, None
        self.fail_fast = self.probes = self.recoveries = 0
        self.other_fails = 0                        # telemetry only: order / cancel / confirmation failures
        self.recovered = False                      # set on outage -> ok; the engine clears it after its reconcile

    def admit_read(self):
        """None = send the read; otherwise the seconds until the next probe (the read must fail fast)."""
        with self.lock:
            if self.state != 'outage': return None
            now = self.clock()
            if now >= self.next_probe:
                self.next_probe = now + self.cool; self.probes += 1
                return None
            self.fail_fast += 1
            return round(self.next_probe - now, 1)

    def ok(self):
        with self.lock:
            now = self.clock()
            if self.state == 'outage': self.recovered = True; self.recoveries += 1
            self.state, self.since, self.fails, self.first_fail, self.cool, self.last_ok = 'ok', None, 0, None, 0.0, now

    def fail(self, what, retry_after=0.0, read=True):
        """A transient failure. Only status checks (read=True: non-critical GETs) drive the circuit: an order, a cancel
        or an order's own confirmation lookup failing is counted for telemetry but never opens it or moves next_probe
        (otherwise one orphan cancel failing every pass would keep positions from ever being re-read)."""
        with self.lock:
            now = self.clock()
            try: retry_after = float(retry_after or 0)
            except (TypeError, ValueError): retry_after = 0.0
            if not math.isfinite(retry_after): retry_after = 0.0
            retry_after = min(RETRY_AFTER_MAX, max(0.0, retry_after))
            if not read:
                self.other_fails += 1; self.last_fail = dict(t=now, what=str(what)[:120], read=False)
                return
            self.fails += 1; self.last_fail = dict(t=now, what=str(what)[:120], read=True)
            if self.first_fail is None: self.first_fail = now
            if self.state == 'ok': self.state, self.since = 'degraded', now
            if self.state == 'degraded' and (self.fails >= self.OUTAGE_FAILS or now - self.first_fail >= self.OUTAGE_S):
                self.state, self.since, self.cool = 'outage', now, self.COOL_MIN
                self.next_probe = now + max(self.cool, retry_after)
            elif self.state == 'outage':
                self.cool = min(self.COOL_MAX, max(self.COOL_MIN, self.cool * 2))
                self.next_probe = now + max(self.cool * (0.8 + 0.4 * random.random()), retry_after)

    def snapshot(self):
        with self.lock:
            return dict(state=self.state, since=self.since, consecutive_fail=self.fails, last_ok=self.last_ok,
                        last_fail=self.last_fail, cooldown_s=self.cool, fail_fast=self.fail_fast, probes=self.probes,
                        recoveries=self.recoveries, other_fails=self.other_fails)


ALGO_UNSUPPORTED = (-5000, -1404, -404)    # endpoint unknown here: -5000 "Path ..., Method GET is invalid" / plain 404
TRANSIENT = (-1001, -1003, -1006, -1007, -1008, -1015)      # disconnected / rate limit / timeout / server busy
SAFE_METHODS = ('GET', 'DELETE')
# CLOCK-1021 (13 Nov 2026 account-4 ADA incident: -1021 refused the stop AND the safety close, one resync each was not
# enough). A -1021 answer means Binance refused the request on its timestamp BEFORE acting on it, so re-signing and sending
# again is safe for every method (POST included). Clock retries have their own budget (they never use up the network /
# busy retries). A request that adds risk (an entry) gets ONE resync retry at the normal recvWindow; every other signed
# request (stops, closes, cancels, reads) gets up to CLOCK_RETRIES, each after a resync, with recvWindow widened step by step
# (a late but valid protective order beats none) and the timestamp moved back 1 s per "ahead of the server" answer.
CLOCK_RETRIES = 3
CLOCK_RW_STEPS = (10000, 20000, 30000)         # recvWindow for clock retry 1, 2, 3 (never below the client's own)
CLOCK_AHEAD_BACK_MS = 1000                     # Binance refuses a timestamp more than 1000 ms ahead of its clock
SYNC_EVERY_S, SYNC_RETRY_S = 300, 30           # periodic offset refresh before a signed request; retry gap after a failed one
CLOCK_DEADLINE_S = 20                          # no clock retry is SENT once this long has passed since the first -1021
#   (checked before and after each resync; a retry started in time still has its normal HTTP timeout, 15 s, so the worst
#   case for one call is about CLOCK_DEADLINE_S + 15 s plus the first send)
CLOCK_SYNC_TIMEOUT_S = 3                       # per /time sample during a clock retry (a slow network must not stall a stop)


def is_transient(e):
    """T05b: the request failed because Binance was unreachable/busy - its answer is UNKNOWN, not a business refusal.
    _req raises BinanceError(-status) for a busy HTTP answer and -1000-status when the body was not JSON."""
    if isinstance(e, ExchangeUnavailable): return True
    if not isinstance(e, BinanceError): return False
    c = e.code if isinstance(e.code, int) else None
    return c is not None and (c in TRANSIENT or c in (-418, -429) or -599 <= c <= -500 or -1599 <= c <= -1500)


AUDIT_TIMEOUT_S = 3.0         # EXEC-CAL-00 audit read: per-request timeout, well below the 10 s enrichment cap
AUDIT_COOL_S = 60.0           # EXEC-CAL-00: shared audit-read pause after a 418 / 429 (or longer, per Retry-After)
AUDIT_RATE_CODES = (-1003, -1015)                           # too many requests / orders


class AuditSkipped(BinanceError):
    """EXEC-CAL-00: an audit read was not sent (T05b outage or the audit cooldown). Nothing went to the network."""
    audit_stop, reason = True, 'cooldown'
    def __init__(self, msg): super().__init__(-1007, msg)


class AuditRateLimited(BinanceError):
    """EXEC-CAL-00: an audit read was answered 418 / 429: that job stops and every audit read pauses (shared cooldown)."""
    audit_stop, reason = True, 'rate_limit'


def new_cid(prefix='zb'):
    return f'{prefix}{uuid.uuid4().hex[:22]}'


def _finite_number(value, *, positive=False, nonnegative=False):
    """Strict exchange number: bool, missing and NaN/Inf are never data."""
    if isinstance(value, bool) or value in (None, ''): raise ValueError('missing or boolean number')
    number = float(value)
    if not math.isfinite(number): raise ValueError('non-finite number')
    if positive and number <= 0: raise ValueError('number is not positive')
    if nonnegative and number < 0: raise ValueError('number is negative')
    return number


class BracketSchedule(list):
    """T03c r2 follow-up. A leverage-bracket schedule (a plain list of tier dicts) that also carries, for telemetry, the raw
    notionalCoef Binance returned and the factor applied (always 1: any other coef is rejected)."""
    def __init__(self, rows=(), notional_coef=1.0, coef_applied=1.0):
        super().__init__(rows); self.notional_coef, self.coef_applied = notional_coef, coef_applied


def _positive_int(value):
    number = _finite_number(value, positive=True)
    if not number.is_integer(): raise ValueError('number is not an integer')
    return int(number)


_MISSING = object()


def _bool_field(row, key, default=_MISSING):
    value = row.get(key, default)
    if value is _MISSING: raise ValueError(f'{key}: missing boolean')
    if not isinstance(value, bool): raise ValueError(f'{key}: expected boolean')
    return value


class Futures:
    def __init__(self, key='', secret='', base=TESTNET, recv_window=6000):
        self.key, self.secret, self.base, self.rw = key, (secret or '').encode(), base, recv_window
        self.s = self._new_session()
        self.offset = 0
        self.last_ok = 0.0
        self.__dict__['_synced_at'] = 0.0              # CLOCK-1021: no good sync yet -> refreshed before the first signed call
        try: self.sync_time()
        except Exception: pass

    def _new_session(self):
        """The one constructor + auth path of every HTTP session of this client (trading and EXEC-CAL-00 audit reads)."""
        s = requests.Session()
        if self.key: s.headers['X-MBX-APIKEY'] = self.key
        return s

    @property
    def health(self):
        """The shared outage circuit (created on first use, so clients built without __init__ get one too)."""
        h = self.__dict__.get('_health')
        if h is None: h = self.__dict__['_health'] = ExchangeHealth()
        return h

    def sync_time(self, samples=1, timeout=10):
        """Server-time offset (ms) = Binance time minus the local clock. CLOCK-1021: the local time is taken at the MIDDLE
        of the round trip (not after it, which put the offset a whole response delay too low), and with samples > 1 the
        sample with the shortest round trip wins (the least delay-distorted one). Raises if no sample is usable; the
        previous offset is then kept."""
        best = None
        for _ in range(max(1, int(samples))):
            t0 = time.time()
            st = self.s.get(self.base + '/fapi/v1/time', timeout=timeout).json()['serverTime']
            t1 = time.time()
            if t1 < t0: continue                      # the local clock stepped back mid-sample: its offset is wrong
            if isinstance(st, bool) or not isinstance(st, (int, float)) or not math.isfinite(st) or st <= 0:
                raise ValueError(f'serverTime: unusable value {st!r}')
            rtt = max(0.0, (t1 - t0) * 1000)
            if best is None or rtt < best[0]: best = (rtt, int(st) - int(round((t0 + t1) * 500)))
        if best is None: raise ValueError('server time: no usable sample (local clock moved backwards)')
        self.offset = best[1]
        self.__dict__['_synced_at'] = time.time()
        self.__dict__['_sync_rtt_ms'] = round(best[0])

    def _resync(self, samples, timeout):
        """Best-effort resync: True on success; a failure is recorded and never raised (the caller still retries)."""
        try:
            self.sync_time(samples=samples, timeout=timeout); return True
        except Exception as ex:
            self.__dict__['_sync_fail'] = f'{type(ex).__name__}: {scrub(str(ex))[:120]}'
            if '_synced_at' in self.__dict__:          # periodic refresh: try again after SYNC_RETRY_S, not on every call
                self.__dict__['_synced_at'] = time.time() - SYNC_EVERY_S + SYNC_RETRY_S
            return False

    def clock_status(self):
        """CLOCK-1021: what the engine shows in a clock alert (no secrets): offset, last round trip, sync age, -1021 counts."""
        d = self.__dict__
        at = d.get('_synced_at')
        return dict(offset_ms=getattr(self, 'offset', None), rtt_ms=d.get('_sync_rtt_ms'),
                    sync_age_s=(round(time.time() - at) if at else None), recv_window_ms=getattr(self, 'rw', None),
                    rejects_1021=d.get('_n1021', 0), recovered_1021=d.get('_n1021_ok', 0),
                    exhausted_1021=d.get('_n1021_fail', 0), last_sync_error=d.get('_sync_fail'))

    def _once(self, method, url, params, signed, sess=None, timeout=15, rw=None, back_ms=0):
        p = dict(params)
        if signed:                                   # re-signed on every attempt (fresh timestamp)
            p['timestamp'] = int(time.time() * 1000) + self.offset - int(back_ms)
            p['recvWindow'] = int(rw or self.rw)
            q = urllib.parse.urlencode(p)
            p['signature'] = hmac.new(self.secret, q.encode(), hashlib.sha256).hexdigest()
        r = (sess or self.s).request(method, url, params=p, timeout=timeout)
        try:
            data = r.json() if r.content else {}
        except ValueError:
            data = {'code': -1000 - r.status_code, 'msg': f'HTTP {r.status_code} (not JSON)'}
        return r, data

    def _injected_read_outage(self, path):
        """T05b canary: True while the testnet read-outage window is open for this path. The window starts at the first
        eligible read and ends for good after its seconds (one-shot per process); the circuit's own clock is used."""
        cfg = testnet_read_outage(self.base)
        if cfg is None or not path.startswith(cfg[1]): return False
        w = self.__dict__.setdefault('_read_outage_window', {})
        now = self.health.clock()
        if 'until' not in w: w['until'] = now + cfg[0]
        return now < w['until']

    def _req(self, method, path, params=None, signed=False, retry=None, critical=False, adds_risk=False):
        """GET/DELETE are retried on network errors, rate limits and server errors (with backoff and Retry-After).
        POST is never blindly retried: order placement goes through _order(), which confirms by client order id.
        CLOCK-1021: a -1021 (timestamp / recvWindow) refusal is resynced and re-signed on its own budget (see CLOCK_RETRIES;
        adds_risk=True, an entry, gets one plain retry); a refusal left after that raises ClockRejected."""
        params = {k: v for k, v in (params or {}).items() if v is not None}
        retry = (method in SAFE_METHODS) if retry is None else retry
        url = self.base + path
        read = method == 'GET' and not critical          # T05b: only status checks drive / obey the outage circuit
        if read:                                         # reads share one cooldown during a known outage
            wait = self.health.admit_read()
            if wait is not None:
                raise ExchangeUnavailable(f'Binance outage: status check {path} not sent (waiting for the next probe)', wait)
        at = self.__dict__.get('_synced_at')
        if signed and at is not None and time.time() - at > SYNC_EVERY_S:
            self._resync(1, 3)                           # CLOCK-1021: keep the offset fresh (best effort, short timeout)
        n_try = 4 if retry else 2
        attempt, clock_try, rw, back_ms = 0, 0, None, 0
        clock_max = 1 if adds_risk else CLOCK_RETRIES
        while True:
            last = attempt == n_try - 1
            try:
                if read and self._injected_read_outage(path):     # T05b canary: inert unless TESTNET + the env flag
                    r, data = _InjectedBusy(), {'code': -1007, 'msg': 'injected testnet read outage (ZB_TESTNET_FAULTS)'}
                else:
                    widen = dict(rw=rw, back_ms=back_ms) if (rw or back_ms) else {}   # only on a clock retry
                    r, data = self._once(method, url, params, signed, **widen)
            except requests.RequestException as ex:
                self.health.fail(f'{method} {path}: {type(ex).__name__}', read=read)
                if not retry or last or (read and self.health.state == 'outage'): raise _scrubbed(ex) from None
                time.sleep(min(8, 0.5 * 2 ** attempt + random.random())); attempt += 1; continue
            code = data.get('code') if isinstance(data, dict) else None
            if isinstance(code, str):                   # algo endpoints answer {"code":"200","msg":"success"}
                try: code = int(code)
                except ValueError: pass
            if isinstance(data, dict) and str(data.get('msg', '')).lower() == 'success' and code in (200, '200'):
                code = 200
            if code == -1021 and signed:                # CLOCK-1021: refused on its timestamp, never executed -> safe to re-sign
                d = self.__dict__
                d['_n1021'] = d.get('_n1021', 0) + 1
                if not clock_try: clock_t0 = time.monotonic()
                if clock_try >= clock_max or time.monotonic() - clock_t0 > CLOCK_DEADLINE_S:
                    d['_n1021_fail'] = d.get('_n1021_fail', 0) + 1
                    self.health.ok()                    # Binance answered: not an outage
                    msg = data.get('msg') if isinstance(data, dict) else ''
                    raise ClockRejected(-1021, f'{msg} (after {clock_try} resync retr{"y" if clock_try == 1 else "ies"}, '
                                               f'offset {self.offset} ms, recvWindow {rw or self.rw} ms)')
                clock_try += 1
                self._resync(2, CLOCK_SYNC_TIMEOUT_S)
                if time.monotonic() - clock_t0 > CLOCK_DEADLINE_S:   # Codex r1 F4: re-checked AFTER the resync, before
                    d['_n1021_fail'] = d.get('_n1021_fail', 0) + 1   # the send - no retry STARTS later than the deadline
                    self.health.ok()
                    raise ClockRejected(-1021, f'clock retry deadline {CLOCK_DEADLINE_S} s passed while resyncing '
                                               f'(offset {self.offset} ms)')
                if not adds_risk:
                    rw = max(int(self.rw), CLOCK_RW_STEPS[min(clock_try, len(CLOCK_RW_STEPS)) - 1])
                    if 'ahead' in str((data or {}).get('msg', '')).lower(): back_ms += CLOCK_AHEAD_BACK_MS
                continue
            busy = r.status_code in (418, 429) or r.status_code >= 500 or code in TRANSIENT
            if busy:
                ra = retry_after(r.headers)
                self.health.fail(f'{method} {path}: HTTP {r.status_code} code {code}', ra, read=read)
                if retry and not last and read and self.health.state == 'outage':
                    raise ExchangeUnavailable(f'Binance outage: status check {path} failed (HTTP {r.status_code}, code {code})',
                                              self.health.cool)
                if not retry or last:
                    if method not in SAFE_METHODS and (r.status_code >= 500 or code in (-1001, -1006, -1007)):
                        raise AmbiguousOrder(f'HTTP {r.status_code} on {path}')
                    raise BinanceError(code or -r.status_code, data.get('msg') if isinstance(data, dict) else f'HTTP {r.status_code}')
                wait = ra or min(8, 0.5 * 2 ** attempt + random.random())
                time.sleep(min(wait, 30)); attempt += 1; continue
            self.health.ok()                             # Binance answered (even a business error proves it is up)
            if isinstance(data, dict) and code not in (None, 0, 200):
                raise BinanceError(code, data.get('msg'))
            self.last_ok = time.time()
            if clock_try:
                self.__dict__['_n1021_ok'] = self.__dict__.get('_n1021_ok', 0) + 1
            return data

    def get_order(self, symbol, cid):
        try:
            return self._req('GET', '/fapi/v1/order', dict(symbol=symbol, origClientOrderId=cid), signed=True,
                             critical=True)      # T05b: an order's own confirmation is never skipped by the circuit
        except BinanceError as e:
            if e.code == -2013: return None             # order does not exist
            raise

    # ---- EXEC-CAL-00 audit reads (observe only) -----------------------------------------------------------------------
    # A path of their own, separate from _req: own requests.Session (same constructor / auth as trading, built lazily on
    # the enrichment worker), one attempt, a short timeout, and they NEVER call health.ok() / fail() or touch any circuit
    # telemetry (state, counters, last_ok). They obey the T05b outage (no read while it is open) and a shared audit
    # cooldown that a 418 / 429 / Retry-After sets, so one rate limit pauses every pending enrichment.
    def _audit_state(self):
        st = self.__dict__.get('_audit')
        if st is None: st = self.__dict__.setdefault('_audit', dict(lock=threading.Lock(), s=None, until=0.0))
        return st

    def _audit_session(self):
        st = self._audit_state()
        with st['lock']:
            if st['s'] is None: st['s'] = self._new_session()
            return st['s']

    def audit_blocked(self):
        """None when an audit read may be sent; else why not ('cooldown': a T05b outage or the audit cooldown is active).
        A peek only: it never counts a fail-fast or moves the outage probe."""
        if self.health.state == 'outage': return 'cooldown'
        st = self._audit_state()
        with st['lock']:
            return 'cooldown' if time.monotonic() < st['until'] else None

    def _audit_cool(self, seconds):
        st = self._audit_state()
        with st['lock']: st['until'] = max(st['until'], time.monotonic() + max(0.0, float(seconds or 0)))

    def _audit_req(self, path, params, signed=True):
        if self.audit_blocked():
            raise AuditSkipped(f'audit read {path} not sent (cooldown)')
        try:
            r, data = self._once('GET', self.base + path, params, signed, sess=self._audit_session(), timeout=AUDIT_TIMEOUT_S)
        except requests.RequestException as ex:
            raise _scrubbed(ex) from None
        code = data.get('code') if isinstance(data, dict) else None
        ra = retry_after(getattr(r, 'headers', None))
        if r.status_code in (418, 429) or code in AUDIT_RATE_CODES:
            self._audit_cool(max(AUDIT_COOL_S, ra))
            raise AuditRateLimited(-r.status_code if r.status_code in (418, 429) else code,
                                   data.get('msg') if isinstance(data, dict) else f'HTTP {r.status_code}')
        if ra: self._audit_cool(ra)                     # any other Retry-After is honoured too
        if r.status_code >= 500 or code in TRANSIENT:
            raise BinanceError(code if isinstance(code, int) and code in TRANSIENT else -r.status_code, f'HTTP {r.status_code}')
        if isinstance(data, dict) and code not in (None, 0, 200):
            raise BinanceError(code, data.get('msg'))
        return data

    def book_ticker(self, symbol):
        """TP-SLIP-01 (read-only audit path, public, unsigned): best bid / ask price and quantity of one symbol and the
        exchange's own time. One attempt; never drives the T05b circuit."""
        return self._audit_req('/fapi/v1/ticker/bookTicker', dict(symbol=symbol), signed=False)

    def user_trades(self, symbol, order_id):
        """EXEC-CAL-00 (read-only audit path): this account's executions of ONE order (price, qty, commission,
        commissionAsset rows). One attempt; the caller bounds its own retries. Never drives the T05b circuit."""
        return self._audit_req('/fapi/v1/userTrades', dict(symbol=symbol, orderId=order_id))

    def user_trades_window(self, symbol, start_ms, end_ms, limit=1000):
        """FEE-RECOVER-01 (read-only audit path): this account's executions of one symbol inside [start_ms, end_ms]
        (Binance caps the span at 7 days). One attempt; never drives the T05b circuit."""
        return self._audit_req('/fapi/v1/userTrades', dict(symbol=symbol, startTime=int(start_ms), endTime=int(end_ms),
                                                           limit=int(limit)))

    def income(self, income_type='FUNDING_FEE', start_ms=None, limit=1000):
        """FEE-ASSET-01 (read-only audit path): this account's income rows of one type since start_ms (oldest first).
        One attempt; never drives the T05b circuit."""
        p = dict(incomeType=income_type, limit=int(limit))
        if start_ms is not None: p['startTime'] = int(start_ms)
        return self._audit_req('/fapi/v1/income', p)

    def audit_order(self, symbol, cid):
        """EXEC-CAL-00: an order's own record by client id on the audit path (None = not found)."""
        try: return self._audit_req('/fapi/v1/order', dict(symbol=symbol, origClientOrderId=cid))
        except BinanceError as e:
            if e.code == -2013: return None
            raise

    def _order(self, params, adds_risk=False):
        """Idempotent order placement: a client order id is attached; on a timeout / 5xx the order is looked up
        by that id instead of being re-sent, so a lost response can never create a second position.
        A MARKET order that cannot be confirmed as filled raises AmbiguousOrder (tag = its client id).
        LANE3-F1: an ambiguous POST is NEVER sent again. "Order does not exist" right after a lost answer does not prove
        the first request was refused (the lookup can trail the matching engine, and Binance only rejects a duplicate
        client id while the first order is still open - a filled MARKET order's id is free again). Every lookup that
        finds nothing keeps the order unconfirmed; after the bounded lookups it raises AmbiguousOrder, and the caller's
        durable record (write-ahead entry, lot['pending'], owned stop / take-profit id) is settled by reconcile from
        the order record and the position over its own evidence window - only then is a new order (new id) sent."""
        params = dict(params); params.setdefault('newClientOrderId', new_cid())
        cid, tag = params['newClientOrderId'], f"c:{params['newClientOrderId']}"
        risk = dict(adds_risk=True) if adds_risk else {}       # CLOCK-1021: an entry gets one plain -1021 retry only
        try:
            return self._req('POST', '/fapi/v1/order', params, signed=True, retry=False, **risk)
        except (requests.RequestException, AmbiguousOrder) as first:
            notfound = 0
            for i in range(4):
                time.sleep(1 + i)
                try:
                    o = self.get_order(params['symbol'], cid)
                except (requests.RequestException, BinanceError, AmbiguousOrder):
                    continue
                if o is None:                                   # not visible YET: never proof it was refused - look again
                    notfound += 1
                    continue
                if params.get('type') == 'MARKET' and o.get('status') not in FINAL_STATUS:
                    time.sleep(1)
                    try: o = self.get_order(params['symbol'], cid) or o
                    except (requests.RequestException, BinanceError, AmbiguousOrder): pass
                    if o.get('status') not in FINAL_STATUS:
                        raise AmbiguousOrder(f"market order {cid} status {o.get('status')}", tag)
                return o                        # AUD-03: a FINAL record (also EXPIRED / CANCELED) carries the executed qty
            raise AmbiguousOrder(f'order {cid} unconfirmed after {first}'
                                 + (f' (not found in {notfound} lookups - not re-sent)' if notfound else ''), tag)

    # ---------- public ----------
    def exchange_info(self):
        return self._req('GET', '/fapi/v1/exchangeInfo')

    def klines(self, symbol, interval='4h', limit=1500, end_time=None, start_time=None):
        return self._req('GET', '/fapi/v1/klines', dict(symbol=symbol, interval=interval, limit=limit,
                                                          endTime=end_time, startTime=start_time))

    def marks(self, critical=False):
        """critical=True (a protective action such as a manual stop move) is never skipped by the outage circuit."""
        return {x['symbol']: float(x['markPrice']) for x in self._req('GET', '/fapi/v1/premiumIndex', critical=critical)}

    def premium(self, symbol):
        return self._req('GET', '/fapi/v1/premiumIndex', dict(symbol=symbol))

    def tickers_24h(self):
        return self._req('GET', '/fapi/v1/ticker/24hr')

    # ---------- account ----------
    def account(self):
        return self._req('GET', '/fapi/v2/account', signed=True)

    def positions(self, critical=False, retry=None):
        """{(symbol, 'LONG'|'SHORT'): abs qty}. critical=True (sizing an order) is never skipped by the outage circuit.
        retry=False (AUD-04 verifier, under the engine lock): one attempt, no backoff sleep."""
        out = {}
        for p in self._req('GET', '/fapi/v2/positionRisk', signed=True, critical=critical, retry=retry):
            amt = float(p['positionAmt'])
            if amt == 0: continue
            side = p.get('positionSide', 'BOTH')
            if side == 'BOTH': side = 'LONG' if amt > 0 else 'SHORT'
            out[(p['symbol'], side)] = out.get((p['symbol'], side), 0) + abs(amt)
        return out

    def hedge_mode(self):
        return bool(self._req('GET', '/fapi/v1/positionSide/dual', signed=True).get('dualSidePosition'))

    def set_hedge_mode(self, on=True):
        try:
            return self._req('POST', '/fapi/v1/positionSide/dual', dict(dualSidePosition='true' if on else 'false'), signed=True)
        except BinanceError as e:
            if e.code == -4059: return None       # already set
            raise

    def set_leverage(self, symbol, lev):
        if symbol in testnet_faults(self.base, 'lev_refuse'):     # T03c canary only: inert unless TESTNET + the env flag
            raise BinanceError(-1000, 'injected testnet refusal (ZB_TESTNET_FAULTS)')
        return self._req('POST', '/fapi/v1/leverage', dict(symbol=symbol, leverage=int(lev)), signed=True)

    def current_leverage(self, symbol):
        """The coin's leverage as Binance has it now (read-only). None if Binance reports no row for the coin."""
        rows = self._req('GET', '/fapi/v2/positionRisk', dict(symbol=symbol), signed=True)
        try:
            levs = [_positive_int(r['leverage']) for r in (rows if isinstance(rows, list) else [rows])
                    if isinstance(r, dict) and r.get('symbol') == symbol and r.get('leverage') not in (None, '')]
            return max(levs) if levs else None
        except (TypeError, ValueError, OverflowError):
            return None

    def margin_state(self, symbol):
        """T03c. The coin's leverage and margin type as Binance has them now (read-only), from positionRisk:
        dict(leverage=int|None, margin_type='CROSSED'|'ISOLATED'|None). Unknown or mixed answers give None."""
        rows = self._req('GET', '/fapi/v2/positionRisk', dict(symbol=symbol), signed=True)
        rows = [r for r in (rows if isinstance(rows, list) else [rows]) if isinstance(r, dict) and r.get('symbol') == symbol]
        try: levs = [_positive_int(r['leverage']) for r in rows if r.get('leverage') not in (None, '')]
        except (TypeError, ValueError, OverflowError): levs = []
        kinds = {str(r.get('marginType', '')).lower() for r in rows}
        mtype = {'cross': 'CROSSED', 'crossed': 'CROSSED', 'isolated': 'ISOLATED'}.get(kinds.pop()) if len(kinds) == 1 else None
        return dict(leverage=max(levs) if levs else None, margin_type=mtype)

    def position_risk(self):
        """T03c round 1. Every symbol's open positions as Binance has them now (read-only, one positionRisk read):
        a list of dict(symbol, side 'LONG'|'SHORT', qty >= 0, mark, notional >= 0). Values are passed through as floats
        (the engine validates them: NaN / negative / missing must never be treated as safe). An answer that is not a list raises."""
        rows = self._req('GET', '/fapi/v2/positionRisk', signed=True)
        if not isinstance(rows, list): raise ValueError(f'positionRisk: unexpected answer shape ({type(rows).__name__})')
        out = []
        for p in rows:
            if not isinstance(p, dict): raise ValueError('positionRisk: malformed position row')
            amt = _finite_number(p.get('positionAmt'))
            if amt == 0: continue
            side = p.get('positionSide', 'BOTH')
            if side == 'BOTH': side = 'LONG' if amt > 0 else 'SHORT'
            out.append(dict(symbol=p['symbol'], side=side, qty=abs(amt), mark=_finite_number(p.get('markPrice'), positive=True),
                            notional=abs(_finite_number(p['notional'])) if p.get('notional') not in (None, '') else float('nan')))
        return out

    def open_orders_all(self):
        """T03c round 1. Every open order on the account (classic + algo/conditional), read-only. A list of
        dict(tag 'o:<orderId>'|'a:<algoId>', symbol, side, position_side, qty (unfilled), price, stop_price, reduce_only,
        client_id). Unlike open_stop_tags, a failed algo read RAISES: callers use this as proof, so unknown != empty.
        Only the exact shapes count: a list for openOrders; a list, or a dict whose 'orders' is a list, for openAlgoOrders."""
        rows = self._req('GET', '/fapi/v1/openOrders', signed=True)
        if not isinstance(rows, list): raise ValueError(f'openOrders: unexpected answer shape ({type(rows).__name__})')
        out = []
        for o in rows:
            if not isinstance(o, dict) or 'orderId' not in o: raise ValueError('openOrders: malformed order row')
            out.append(dict(tag=f"o:{o['orderId']}", symbol=o.get('symbol'), side=o.get('side'), position_side=o.get('positionSide', 'BOTH'),
                            qty=_finite_number(o.get('origQty') or 0, nonnegative=True) - _finite_number(o.get('executedQty') or 0, nonnegative=True),
                            price=_finite_number(o.get('price') or 0, nonnegative=True), stop_price=_finite_number(o.get('stopPrice') or 0, nonnegative=True),
                            client_id=o.get('clientOrderId'), reduce_only=_bool_field(o, 'reduceOnly') or _bool_field(o, 'closePosition'),
                            close_position=_bool_field(o, 'closePosition'), order_type=o.get('type'), working_type=o.get('workingType'),
                            status=o.get('status')))
        r = self._req('GET', '/fapi/v1/openAlgoOrders', signed=True)
        algo = r if isinstance(r, list) else r.get('orders') if isinstance(r, dict) else None
        if not isinstance(algo, list): raise ValueError(f'openAlgoOrders: unexpected answer shape ({type(r).__name__})')
        for o in algo:
            if not isinstance(o, dict) or 'algoId' not in o: raise ValueError('openAlgoOrders: malformed order row')
            out.append(dict(tag=f"a:{o['algoId']}", symbol=o.get('symbol'), side=o.get('side'), position_side=o.get('positionSide', 'BOTH'),
                            qty=_finite_number(o.get('quantity') or 0, nonnegative=True) - _finite_number(o.get('executedQty') or 0, nonnegative=True),
                            price=_finite_number(o.get('price') or 0, nonnegative=True), stop_price=_finite_number(o.get('triggerPrice') or 0, nonnegative=True),
                            client_id=o.get('clientAlgoId'), reduce_only=_bool_field(o, 'reduceOnly') or _bool_field(o, 'closePosition'),
                            close_position=_bool_field(o, 'closePosition'), order_type=o.get('orderType'), working_type=o.get('workingType'),
                            status=o.get('algoStatus')))
        return out

    def leverage_brackets(self, symbol):
        """T03c round 1. The coin's full leverage/maintenance bracket schedule (read-only), sorted by notional floor:
        a list of dict(floor, cap, mmr, cum, lev). Raises on a missing or malformed answer (never a partial schedule)."""
        r = self._req('GET', '/fapi/v1/leverageBracket', dict(symbol=symbol), signed=True)
        rows = [x for x in (r if isinstance(r, list) else [r]) if isinstance(x, dict) and x.get('symbol', symbol) == symbol]
        if len(rows) != 1 or not rows[0].get('brackets'): raise ValueError(f'no leverage brackets for {symbol}')
        # T03c r2 follow-up (Codex disposition): Binance does not say whether the returned brackets already include
        # notionalCoef, so the scaling direction is not guessed. A present coef must be exactly 1; anything else (any other
        # value, non-finite, non-positive, junk) rejects the schedule (fail closed) until a real adjusted-account payload
        # proves the semantics. An omitted coef is the normal, unadjusted case.
        raw_coef = _finite_number(rows[0]['notionalCoef'], positive=True) if 'notionalCoef' in rows[0] else 1.0
        if raw_coef != 1.0: raise ValueError(f'{symbol} notionalCoef {raw_coef} != 1: bracket scaling unknown (fail closed)')
        coef = 1.0
        out = [dict(floor=_finite_number(b['notionalFloor'], nonnegative=True) * coef,
                    cap=_finite_number(b['notionalCap'], positive=True) * coef,
                    mmr=_finite_number(b['maintMarginRatio'], positive=True),
                    cum=_finite_number(b['cum'], nonnegative=True) * coef,
                    lev=_positive_int(b['initialLeverage'])) for b in rows[0]['brackets']]
        return BracketSchedule(sorted(out, key=lambda b: b['floor']), notional_coef=raw_coef, coef_applied=coef)

    def set_margin_type(self, symbol, mtype='CROSSED'):
        try:
            return self._req('POST', '/fapi/v1/marginType', dict(symbol=symbol, marginType=mtype), signed=True)
        except BinanceError as e:
            if e.code == -4046: return None
            raise

    # ---------- orders (hedge mode: positionSide LONG/SHORT) ----------
    @staticmethod
    def _cid(params, cid):
        """AUD-05 (write-ahead): an explicit client order id chosen (and recorded) by the caller BEFORE the send."""
        if cid: params['newClientOrderId'] = cid
        return params

    def open(self, symbol, pos_side, qty, cid=None):
        side = 'BUY' if pos_side == 'LONG' else 'SELL'
        return self._order(self._cid(dict(symbol=symbol, side=side, positionSide=pos_side, type='MARKET', quantity=qty,
                                          newOrderRespType='RESULT'), cid), adds_risk=True)

    def close(self, symbol, pos_side, qty, cid=None):
        side = 'SELL' if pos_side == 'LONG' else 'BUY'
        return self._order(self._cid(dict(symbol=symbol, side=side, positionSide=pos_side, type='MARKET', quantity=qty,
                                          newOrderRespType='RESULT'), cid))

    def stop(self, symbol, pos_side, qty, stop_price, cid=None, acid=None):
        """Exchange-side stop for qty of the given position side. Returns 'o:<id>' or 'a:<algoId>'. cid / acid: client ids
        (classic / algo fallback) chosen and recorded by the caller before the send (AUD-05 write-ahead)."""
        side = 'SELL' if pos_side == 'LONG' else 'BUY'
        try:
            r = self._order(self._cid(dict(symbol=symbol, side=side, positionSide=pos_side, type='STOP_MARKET',
                                           quantity=qty, stopPrice=stop_price, workingType='MARK_PRICE'), cid))
            return f"o:{r['orderId']}"
        except BinanceError as e:
            if e.code not in (-4120, -1116, -1102, -4136):
                raise
            acid = acid or new_cid('za')
            try:
                r = self._req('POST', '/fapi/v1/algoOrder', dict(algoType='CONDITIONAL', symbol=symbol, side=side, clientAlgoId=acid,
                              positionSide=pos_side, type='STOP_MARKET', quantity=qty, triggerPrice=stop_price,
                              workingType='MARK_PRICE'), signed=True, retry=False)
            except (requests.RequestException, AmbiguousOrder) as ex:
                raise AmbiguousOrder(f'algo stop unconfirmed: {ex}', f'ac:{acid}')
            return f"a:{r['algoId']}"

    def take_profit(self, symbol, pos_side, qty, price, reduce_only=True, cid=None, acid=None):
        """Resting exchange take-profit (TAKE_PROFIT_MARKET, mark-price trigger) for qty of the given position side, sent
        through the same idempotent client-id path and algo fallback as stop(). Returns 'o:<id>' or 'a:<algoId>'.
        Reduce-only: in hedge mode (positionSide LONG/SHORT) the close side of that position side IS reduce-only and Binance
        refuses an explicit reduceOnly there (-1106), so the flag is only sent for a one-way (BOTH) position."""
        if not reduce_only: raise ValueError('a resting take-profit is always reduce-only')
        side = 'SELL' if pos_side == 'LONG' else 'BUY'
        extra = {} if pos_side in ('LONG', 'SHORT') else dict(reduceOnly='true')
        try:
            r = self._order(self._cid(dict(symbol=symbol, side=side, positionSide=pos_side, type='TAKE_PROFIT_MARKET',
                                           quantity=qty, stopPrice=price, workingType='MARK_PRICE', **extra), cid))
            return f"o:{r['orderId']}"
        except BinanceError as e:
            if e.code not in (-4120, -1116, -1102, -4136):
                raise
            acid = acid or new_cid('zq')
            try:
                r = self._req('POST', '/fapi/v1/algoOrder', dict(algoType='CONDITIONAL', symbol=symbol, side=side, clientAlgoId=acid,
                              positionSide=pos_side, type='TAKE_PROFIT_MARKET', quantity=qty, triggerPrice=price,
                              workingType='MARK_PRICE', **extra), signed=True, retry=False)
            except (requests.RequestException, AmbiguousOrder) as ex:
                raise AmbiguousOrder(f'algo take-profit unconfirmed: {ex}', f'ac:{acid}')
            return f"a:{r['algoId']}"

    def cancel(self, symbol, tag):
        """Cancel one stop. Returns True if cancelled or already gone; raises on other errors (rate limit, network)."""
        if not tag: return True
        kind, oid = tag.split(':', 1)
        try:
            if kind == 'o':
                self._req('DELETE', '/fapi/v1/order', dict(symbol=symbol, orderId=oid), signed=True)
            elif kind == 'c':
                self._req('DELETE', '/fapi/v1/order', dict(symbol=symbol, origClientOrderId=oid), signed=True)
            elif kind == 'ac':
                self._req('DELETE', '/fapi/v1/algoOrder', dict(clientAlgoId=oid), signed=True)
            else:
                self._req('DELETE', '/fapi/v1/algoOrder', dict(algoId=oid), signed=True)
        except BinanceError as e:
            if e.code in (-2011, -2013, -4120) or 'not exist' in str(e.msg).lower() or 'unknown order' in str(e.msg).lower():
                return True                                   # already filled / cancelled
            raise
        return True

    def leverage_max(self, symbol):
        try:
            r = self._req('GET', '/fapi/v1/leverageBracket', dict(symbol=symbol), signed=True)
            row = r[0] if isinstance(r, list) else r
            return int(row['brackets'][0]['initialLeverage'])
        except Exception:
            return None

    def api_restrictions(self):
        """Key permissions (mainnet only; lives on the spot API host)."""
        if self.base != MAINNET: return None
        url = 'https://api.binance.com/sapi/v1/account/apiRestrictions'
        p = dict(timestamp=int(time.time() * 1000) + self.offset, recvWindow=self.rw)
        p['signature'] = hmac.new(self.secret, urllib.parse.urlencode(p).encode(), hashlib.sha256).hexdigest()
        return self.s.get(url, params=p, timeout=10).json()

    def open_stop_tags(self, symbol, retry=None):
        """Tags of stop orders still open on the exchange for this symbol (classic + algo)."""
        return {o['tag'] for o in self.open_stop_orders(symbol, retry=retry)}

    def open_stop_orders(self, symbol, strict_algo=False, retry=None):
        """AUD-04. Open orders of ONE symbol (classic + algo), two weight-1 reads, with the details the stop verifier
        needs: dict(tag 'o:<orderId>'|'a:<algoId>', type, position_side, side, qty, stop_price, client_id, status,
        close_position, reduce_only).
        Same failure contract as before: a failed or busy algo read RAISES (unknown is never 'no algo stops'); only an
        explicit "no such endpoint" (ALGO_UNSUPPORTED) means there are none. Missing detail fields are None (a
        detail-less row still confirms a stop id, it is never treated as a bot duplicate or a foreign stop).
        strict_algo=True (the caller holds an algo stop on this symbol): an ALGO_UNSUPPORTED answer raises too -
        "endpoint unknown" cannot prove that a known live algo stop is gone.
        retry=False (the verifier runs under the engine lock): one attempt, never a backoff / Retry-After sleep."""
        def num(v):
            try: return _finite_number(v, nonnegative=True)
            except (TypeError, ValueError): return None
        out = []
        for o in self._req('GET', '/fapi/v1/openOrders', dict(symbol=symbol), signed=True, retry=retry) or []:
            out.append(dict(tag=f"o:{o['orderId']}", type=o.get('type'), position_side=o.get('positionSide'), side=o.get('side'),
                            qty=num(o.get('origQty')), stop_price=num(o.get('stopPrice')), client_id=o.get('clientOrderId'),
                            status=o.get('status'), close_position=str(o.get('closePosition')).lower() == 'true',
                            reduce_only=str(o.get('reduceOnly')).lower() == 'true'))
        try:
            r = self._req('GET', '/fapi/v1/openAlgoOrders', dict(symbol=symbol), signed=True, retry=retry)
            for o in (r.get('orders', r) if isinstance(r, dict) else r) or []:
                if isinstance(o, dict) and 'algoId' in o:
                    out.append(dict(tag=f"a:{o['algoId']}", type=o.get('orderType'), position_side=o.get('positionSide'),
                                    side=o.get('side'), qty=num(o.get('quantity')), stop_price=num(o.get('triggerPrice')),
                                    client_id=o.get('clientAlgoId'), status=o.get('algoStatus'),
                                    close_position=str(o.get('closePosition')).lower() == 'true',
                                    reduce_only=str(o.get('reduceOnly')).lower() == 'true'))
        except BinanceError as e:                        # unknown algo-stop state is NOT "no algo stops" (T05b review):
            if strict_algo or isinstance(e, ExchangeUnavailable) or e.code not in ALGO_UNSUPPORTED: raise
        return out                                       # only an explicit "no such endpoint" means no algo stops

    def stop_status(self, symbol, tag, retry=None):
        """AUD-04. Direct status lookup of ONE stop by its tag (weight 1), for the stop verifier when a recorded stop is
        missing from the open-order list: 'o:<orderId>' / 'c:<clientOrderId>' -> GET /fapi/v1/order (status NEW, FILLED,
        CANCELED, EXPIRED, ...); 'a:<algoId>' / 'ac:<clientAlgoId>' -> GET /fapi/v1/algoOrder (algoStatus NEW, TRIGGERING,
        TRIGGERED, FINISHED, CANCELED, EXPIRED, ...). Returns the upper-case status, or None when Binance says the order
        does not exist / the algo endpoint is unsupported / the answer has no status (= unknown, never 'gone').
        Transient failures raise (the caller treats them as unknown)."""
        kind, _, oid = (tag or '').partition(':')
        if not oid: return None
        try:
            if kind in ('o', 'c'):
                q = dict(symbol=symbol, orderId=oid) if kind == 'o' else dict(symbol=symbol, origClientOrderId=oid)
                r = self._req('GET', '/fapi/v1/order', q, signed=True, retry=retry); st = r.get('status') if isinstance(r, dict) else None
            elif kind in ('a', 'ac'):
                q = dict(algoId=oid) if kind == 'a' else dict(clientAlgoId=oid)
                r = self._req('GET', '/fapi/v1/algoOrder', q, signed=True, retry=retry)
                st = r.get('algoStatus') if isinstance(r, dict) else None
            else:
                return None
        except BinanceError as e:
            if isinstance(e, ExchangeUnavailable) or is_transient(e): raise
            if e.code in (-2013,) + ALGO_UNSUPPORTED or 'not exist' in str(e.msg).lower(): return None
            raise
        return str(st).upper() if st else None

    STOP_ABSENT_CODES = (-2013,)                   # Binance's explicit "Order does not exist" (documented, both endpoints)

    def stop_state(self, symbol, tag):
        """CAPS-01 r10 (Codex #365 ruling a): TYPED lookup of ONE stop by its tag, for deterministic emergency-stop ids.
        -> (kind, status): kind 'live' (NEW), 'gone' (CANCELED/EXPIRED/REJECTED...), 'fired' (FILLED/TRIGGERED/...),
        'absent' (ONLY Binance's explicit no-such-order code - and that is no lifetime proof: history retention) or
        'unknown' (a failed / transient read, an unsupported endpoint, a missing or unrecognized status, a malformed answer).
        One attempt, never raises. Unlike stop_status, None never stands for several different things."""
        kind, _, oid = (tag or '').partition(':')
        if kind not in ('o', 'c', 'a', 'ac') or not oid: return 'unknown', None
        try:
            if kind in ('o', 'c'):
                q = dict(symbol=symbol, orderId=oid) if kind == 'o' else dict(symbol=symbol, origClientOrderId=oid)
                r = self._req('GET', '/fapi/v1/order', q, signed=True, retry=False); key = 'status'
            else:
                r = self._req('GET', '/fapi/v1/algoOrder', dict(algoId=oid) if kind == 'a' else dict(clientAlgoId=oid),
                              signed=True, retry=False); key = 'algoStatus'
        except BinanceError as e:
            if not isinstance(e, ExchangeUnavailable) and not is_transient(e) and e.code in self.STOP_ABSENT_CODES:
                return 'absent', None
            return 'unknown', None
        except Exception:
            return 'unknown', None
        st = str(r.get(key) or '').upper() if isinstance(r, dict) else ''
        if st == 'NEW': return 'live', st
        if st in ('CANCELED', 'EXPIRED', 'REJECTED', 'EXPIRED_IN_MATCH'): return 'gone', st
        if st in ('FILLED', 'PARTIALLY_FILLED', 'TRIGGERING', 'TRIGGERED', 'FINISHED'): return 'fired', st
        return 'unknown', st or None

    def stop_fill(self, symbol, tag):
        """Read-only. The executed order behind ONE stop tag, so a vanished exchange stop is booked at its actual fill:
        'o:' / 'c:' -> GET /fapi/v1/order; 'a:' / 'ac:' -> GET /fapi/v1/algoOrder, then the order it triggered
        (actualOrderId). Returns that order's record (orderId, status, executedQty, avgPrice, ...), or None when there is
        none (not triggered, unknown id, endpoint unsupported). Failures raise: the caller treats them as unknown."""
        kind, _, oid = (tag or '').partition(':')
        if not oid: return None
        try:
            if kind in ('a', 'ac'):
                r = self._req('GET', '/fapi/v1/algoOrder', dict(algoId=oid) if kind == 'a' else dict(clientAlgoId=oid),
                              signed=True, retry=False)
                aid = r.get('actualOrderId') if isinstance(r, dict) else None
                if aid in (None, '', 0, '0', -1, '-1'): return None
                kind, oid = 'o', aid
            if kind not in ('o', 'c'): return None
            q = dict(symbol=symbol, orderId=oid) if kind == 'o' else dict(symbol=symbol, origClientOrderId=oid)
            r = self._req('GET', '/fapi/v1/order', q, signed=True, retry=False)
            return r if isinstance(r, dict) else None
        except BinanceError as e:
            if isinstance(e, ExchangeUnavailable) or is_transient(e): raise
            if e.code in (-2013,) + ALGO_UNSUPPORTED or 'not exist' in str(e.msg).lower(): return None
            raise

    def cancel_all(self, symbol):
        for path in ('/fapi/v1/allOpenOrders', '/fapi/v1/algoOpenOrders'):
            try: self._req('DELETE', path, dict(symbol=symbol), signed=True)
            except BinanceError: pass
