"""Two-phase CSV delivery. Only the confirmed response carries bytes. No static HTTP media object."""
import base64
import csv
import io
import re
import time
from contextvars import ContextVar
from datetime import datetime, timedelta

_COT_CHECK = 'Downloadprüfung (UTC)'
_PPI_CHECK = 'Stand geprüft (UTC)'
_CHECK_BY_TABLE = {
    'fx_table_cot_main': _COT_CHECK,
    'fx_table_cot_sidebar': _COT_CHECK,
    'fx_table_us_ppi': _PPI_CHECK,
    'fx_table_ppi_gbp': _PPI_CHECK,
    'fx_table_ppi_chf': _PPI_CHECK,
    'fx_table_ppi_cad': _PPI_CHECK,
    'fx_table_ppi_eur': _PPI_CHECK,
}

_WINDOW = ContextVar('fx_csv_deadlines', default=None)
_MAX_SECONDS = 30
_LIVE_END = ContextVar('fx_csv_live_end', default=None)
_START_MARGIN = 1.5


def start_live_view():
    """Conservative bound for this render. Never defer the independent refresh."""
    _LIVE_END.set(time.monotonic() + 30)


def _instant(value):
    # Compare in UTC, including across the repeated hour at the end of DST.
    from live_data import _check_instant
    instant = _check_instant(value)
    if instant is None:
        raise ValueError("INVALID_TRANSFER_CLOCK")
    return instant


def expires_at(end):
    limits = _WINDOW.get()
    if limits is not None:
        limits.append(_instant(end))


def _check_time(value):
    # Both producers emit UTC with microseconds. Python 3.10 needs +00:00 for Z.
    if not re.fullmatch(r'[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}'
                        r'\.[0-9]{6}(?:Z|\+00:00)', value):
        raise ValueError
    return datetime.fromisoformat(value.replace('Z', '+00:00'))


def _identity(blob, key):
    # Ignore per-request clocks in the comparison only after validating each one.
    if not isinstance(blob, bytes) or not 0 < len(blob) <= 2_000_000:
        raise ValueError
    stream = csv.reader(io.StringIO(blob.decode('utf-8-sig'), newline=''), strict=True)
    header = next(stream)
    if len(header) < 2 or len(set(header)) != len(header) or any(not h.strip() for h in header):
        raise ValueError
    clocks = [i for i, name in enumerate(header) if name in (_COT_CHECK, _PPI_CHECK)]
    if key is not None:
        expected = _CHECK_BY_TABLE.get(key)
        if [header[i] for i in clocks] != ([expected] if expected else []):
            raise ValueError
    keep = [i for i in range(len(header)) if i not in clocks]
    stamp_values = None
    rows = []
    for row in stream:
        if len(row) != len(header):
            raise ValueError
        if clocks:
            values = tuple(row[i] for i in clocks)
            if stamp_values is None:
                stamp_values = values
            elif values != stamp_values:
                raise ValueError
        fields = tuple(row[i] for i in keep)
        if not any(field.strip() for field in fields):
            raise ValueError
        rows.append(fields)
    if not rows:
        raise ValueError
    return (header, rows), tuple(_check_time(v) for v in stamp_values or ())


class Transfer:
    """One per widget per render. An ack consumes its pending offer even on failure."""

    def __init__(self, build, clock, guard=None, *, key=None, live_end=None):
        from uuid import uuid4
        self.live_end = live_end
        self.view = uuid4().hex if live_end is not None else None
        self.key = key
        self.build, self.clock, self.guard = build, clock, guard
        self.pending = None
        self.delivery = None

    def _confirm(self, start, lower, end, stop):
        """Check the pinned package, including any earlier deadline it supplies."""
        limits = [end]
        token = _WINDOW.set(limits)
        try:
            self.guard(start)
        finally:
            _WINDOW.reset(token)
        checked, end = _instant(self.clock()), min(limits)
        if not lower <= checked < end or time.monotonic() >= stop:
            raise ValueError
        return checked, end

    def request(self, event):
        awaiting_handoff = self.delivery is not None
        self.delivery = None
        pending, self.pending = self.pending, None
        try:
            if self.view is not None:
                # A queued widget event may arrive at a new render of the same key.
                if not isinstance(event, dict) or event.get('view') != self.view:
                    raise ValueError
                event = event.copy()
                del event['view']
            if not isinstance(event, dict) or set(event) != {'id', 'phase'}:
                raise ValueError
            ident, phase = event['id'], event['phase']
            if not isinstance(ident, str) or not re.fullmatch('[a-f0-9]{32}', ident):
                raise ValueError
            start = _instant(self.clock())
            if phase == 'begin':
                tick = time.monotonic()
                end, stop = start + timedelta(seconds=_MAX_SECONDS), tick + _MAX_SECONDS
                if self.live_end is not None:
                    if tick >= self.live_end - _START_MARGIN:
                        return {'phase': 'blocked', 'refreshing': True}
                    stop = min(stop, self.live_end)
            elif phase == 'ack' and not awaiting_handoff and pending and ident == pending[0]:
                _, lower, end, stop, original = pending
                if not lower <= start < end or time.monotonic() >= stop:
                    raise ValueError
            else:
                raise ValueError
            limits = [end]
            token = _WINDOW.set(limits)
            try:
                raw = self.build()
                identity, stamps = _identity(raw, self.key)
            finally:
                _WINDOW.reset(token)
            end = min(limits)
            if phase == 'ack' and identity != original:
                raise ValueError
            response = {'id': ident, 'phase': phase}
            if phase == 'ack':
                response['blob'] = base64.b64encode(raw).decode('ascii')
            checked = _instant(self.clock())
            if not start <= checked < end or any(not start <= stamp <= checked for stamp in stamps):
                raise ValueError
            if self.guard is not None:
                # Encoding may have outlived the view used to build the CSV.
                checked, end = self._confirm(start, checked, end, stop)
            remaining = min((end-checked).total_seconds(), stop-time.monotonic())
            response['ms'] = int(remaining * 1000)
            if response['ms'] <= 0:
                raise ValueError
            if phase == 'begin':
                self.pending = ident, checked, end, stop, identity
            if self.guard is not None:
                self.delivery = response, response.copy(), checked, end, stop
            return response
        except Exception:
            return {'phase': 'blocked'}

    def handoff(self, response):
        """The callback and the fragment may run on opposite sides of a refresh."""
        queued, self.delivery = self.delivery, None
        if queued is None and (self.guard is None or response.get('phase') in ('idle', 'blocked')):
            return response
        try:
            original, frozen, checked, end, stop = queued
            if response is not original or response != frozen:
                raise ValueError
            now, end = self._confirm(checked, checked, end, stop)
            ms = int(1000 * min((end - now).total_seconds(), stop - time.monotonic()))
            if ms <= 0:
                raise ValueError
            if frozen['phase'] == 'begin':
                ident, _, _, _, identity = self.pending
                self.pending = ident, now, end, stop, identity
            return dict(frozen, ms=min(ms, frozen['ms']))
        except Exception:
            self.pending = None
            return {'phase': 'blocked'}


_JS = r"""
export default function(component) {
  const { parentElement: root, data, setTriggerValue } = component;
  let button = root.querySelector('button');
  if (!button) {
    button = document.createElement('button');
    button.type = 'button';
    button.style.cssText = 'background:transparent;color:inherit;border:1px solid currentColor;border-radius:.5rem;padding:.45rem .8rem;cursor:pointer;font:inherit';
    button.textContent = 'Alle Daten als CSV';
    const note = document.createElement('span');
    note.setAttribute('role','status');
    note.style.cssText = 'display:block;font-size:.85em;margin-top:.25rem';
    root.append(button,note);
  }
  const note = button.nextElementSibling;
  const stamp = () => [performance.now(),Date.now()];
  const fresh = (at,ms) => {
    const delta = stamp().map((v,i)=>v-at[i]);
    return Number.isSafeInteger(ms) && ms>0 && ms<=30000 &&
      delta.every(v=>Number.isFinite(v) && v>=0 && v+2<ms);
  };
  function reset(ok=false, refreshed=false) {
    clearTimeout(button.fx?.timer);
    button.fx?.events.abort();
    button.fx = null;
    button.disabled = false;
    note.textContent = ok ? 'Datei freigegeben.' : refreshed
      ? 'Ansicht wurde aktualisiert. Der Download wurde abgebrochen. Bitte die Daten prüfen und die Datei erneut anfordern.'
      : 'Frist oder Datenstand unklar. Ansicht aktualisieren und erneut versuchen.';
  }
  function waitForView() {
    button.disabled = true;
    note.textContent = 'Die Ansicht wird neu geprüft. Danach können Sie die CSV erneut anfordern.';
  }
  function send(offer,phase) {
    const request = {id:offer.id,phase};
    if (offer.view) request.view = offer.view;
    setTriggerValue('request',request);
  }
  if (data?.phase==='idle' && data.view && button.gate?.view!==data.view) {
    button.gate = {view:data.view,at:stamp(),ms:data.startMs};
    if (!button.fx && button.disabled) {
      button.disabled = false;
      note.textContent = 'Ansicht aktualisiert. Bitte die CSV erneut anfordern.';
    }
  }
  button.onclick = () => {
    if (button.disabled || document.hidden) return;
    if (button.gate && !fresh(button.gate.at,button.gate.ms)) { waitForView(); return; }
    const id = Array.from(crypto.getRandomValues(new Uint8Array(16)), x=>x.toString(16).padStart(2,'0')).join('');
    button.disabled = true;
    note.textContent = 'Datei wird geprüft …';
    const events = new AbortController();
    button.fx = { id, view:button.gate?.view, start:stamp(), events, timer:setTimeout(()=>reset(),30000) };
    const stop = () => reset();
    document.addEventListener('visibilitychange',stop,{signal:events.signal});
    window.addEventListener('pagehide',stop,{signal:events.signal});
    send(button.fx,'begin');
  };
  const offer = button.fx;
  if (!offer) return;
  // Streamlit may repaint the same data while a trigger is in flight.
  // Never renew the timer, resend an ack, or accept an idle from another view.
  if (data?.phase==='idle' && offer.view && data.view===offer.view &&
      button.isConnected && !document.hidden && fresh(offer.start,offer.end ?? 30000)) return;
  if (!data || data.phase==='idle') { reset(false, data?.phase==='idle'); return; }
  if (data.view!==offer.view || document.hidden) { reset(); return; }
  if (data.phase==='blocked' && data.refreshing) { reset(); waitForView(); return; }
  if (data.id!==offer.id || !button.isConnected) { reset(); return; }
  try {
    if (data.phase==='begin' && !('blob' in data) && fresh(offer.start,data.ms)) {
      if (offer.ack) {
        offer.end = Math.min(offer.end,data.ms);
        if (!offer.view || !fresh(offer.start,offer.end)) reset();
        return;
      }
      offer.end = data.ms;
      offer.ack = stamp();
      send(offer,'ack');
      return;
    }
    const valid = () => button.fx===offer && button.isConnected && !document.hidden &&
      fresh(offer.start,offer.end) && fresh(offer.ack,data.ms);
    if (data.phase!=='ack' || !offer.ack || !valid() ||
        typeof data.blob!=='string' || !data.blob || data.blob.length>2666668) { reset(); return; }
    const bytes = Uint8Array.from(atob(data.blob), c=>c.charCodeAt(0));
    if (!bytes.length || bytes.length>2000000 || !valid()) { reset(); return; }
    const link = document.createElement('a');
    link.download = data.file;
    link.href = URL.createObjectURL(new Blob([bytes],{type:'text/csv;charset=utf-8'}));
    try {
      if (!valid()) { reset(); return; }
      link.click();
      reset(true);
    } finally { URL.revokeObjectURL(link.href); }
  } catch { reset(); }
}
"""


def render(ui, key, build, guard=None):
    """Use a fragment so the approval checks the exact same pinned view."""
    import streamlit as st
    from live_data import now_utc
    if ui is not st:
        return False
    if not hasattr(getattr(st, 'components', None), 'v2'):
        st.warning('CSV benötigt eine aktuelle Streamlit-Version.')
        return True
    widget = 'fx_guard_' + key
    transfer = Transfer(build, now_utc, guard, key=key, live_end=_LIVE_END.get())
    replies = []

    def dispatch():
        state = st.session_state.get(widget) or {}
        replies[:] = [transfer.request(state.get('request'))]

    @st.fragment
    def control():
        response = replies.pop() if replies else {'phase': 'idle'}
        component = st.components.v2.component('fx_csv_transfer', js=_JS)
        response = transfer.handoff(response)
        if transfer.view is not None:
            response['view'] = transfer.view
            if response['phase'] == 'idle':
                left = transfer.live_end - _START_MARGIN - time.monotonic()
                response['startMs'] = max(0, int(1000 * left))
        response['file'] = key + '.csv'
        component(key=widget, data=response, on_request_change=dispatch)
    control()
    return True


# Older project exports have no per-column masking callback. The full file
# must be withdrawn on a change to the set of usable factors.
_CORE = ContextVar('fx_csv_core_view', default=None)
CORE_TABLES = frozenset({
    'fx_overview_export', 'fx_table_source_details', 'fx_table_inflation',
    'fx_table_ranking', 'fx_table_raw_core', 'fx_table_currency_blocks',
    'fx_table_pair_blocks', 'fx_table_labour', 'fx_table_bonds',
    'fx_table_gdp', 'fx_table_pmi_status', 'fx_table_trends',
    # Older UI workers route these keys through core_guard instead of static downloads.
    'fx_table_policy',
})


def receipt():
    import live_data as live
    from pathlib import Path
    from shared_snapshot import FILES
    try:
        folder = live.selected_live_directory()
        pointer = live.runtime_directory() / '.shared-current.json'
        files = [folder / f for f in FILES]
        paths = files + [pointer] + [Path.cwd() / f for f in FILES]
        def stamp(p):
            if p.is_symlink():
                raise ValueError
            try:
                info = p.stat()
            except FileNotFoundError:
                if p in files:
                    raise
                return None
            return info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns
        return folder, tuple(stamp(p) for p in paths)
    except (OSError, ValueError):
        return None


def _bond_inputs():
    """Pin files used outside the live snapshot by weekly and monthly comparisons."""
    from pathlib import Path
    from stat import S_ISREG
    base = Path(__file__).parent
    aux = base / "research_data"
    paths = (base / "live_signals.json", aux / "legacy_inflation_checks.json",
             aux / "legacy_yield_checks.json", aux / "de_curve.json", aux / "de_curve_attempt.json")
    try:
        if aux.is_symlink():
            return None
        result = []
        for path in paths:
            try:
                info = path.lstat()
            except FileNotFoundError:
                result.append(None)
                continue
            if not S_ISREG(info.st_mode):
                return None
            result.append((info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns))
        return tuple(result)
    except OSError:
        return None


def bind_core(data, rows, at, before):
    import live_data as live
    active = {(r['Währung'], r['Faktor']) for r in rows if r['Status'] == 'Verfügbar'}
    def same(instant, factor):
        from pair_comparison import release_day
        for c in live.CURRENCIES:
            for f in live.FACTORS:
                if factor and f != factor:
                    continue
                record = data['currencies'][c][f]
                if live.eligible(record, instant, f, c, batch=data)[0] != ((c, f) in active):
                    return False
                if f == "Geldpolitik" and (c, f) in active:
                    # An eligible yield may change age while the file is in flight.
                    if live.current_freshness(record, instant, f) != live.current_freshness(record, at, f):
                        return False
                    if factor == f and release_day(c, instant) != release_day(c, at):
                        return False
        return True

    inputs = _bond_inputs()

    def guard(now, factor, bonds):
        if (not before or now < at or len(rows) != 40 or
                live._strict_stamp(data['completed_at']) > at or not same(now, factor)):
            raise ValueError
        # Find the first change in this short handoff window with the same
        # eligibility rules used to render the page. No provider requests.
        end = now + timedelta(seconds=_MAX_SECONDS)
        if not same(end, factor):
            lo = now
            while end - lo > timedelta(microseconds=1):
                mid = lo + (end - lo) // 2
                if same(mid, factor):
                    lo = mid
                else:
                    end = mid
        expires_at(end)
        if bonds and (inputs is None or inputs != _bond_inputs()):
            raise ValueError
        if before != receipt():
            raise ValueError
    _CORE.set(guard)


_POLICY = ContextVar('fx_csv_policy_view', default=None)


def bind_policy(views, at, before):
    """Pin only the deadlines of live official rates. A missing 2Y need not expire with them."""
    import live_data as live
    _POLICY.set(None)
    try:
        at = _instant(at)
        if not before or set(views) != set(live.CURRENCIES):
            return
        limits = {}
        for code, view in views.items():
            if view.get('rate') is None:
                continue
            verified = live._strict_stamp(view.get('verified_at'))
            if (view.get('candidate_rate') is not None
                    or view.get('verification_status') not in ('🟢 VERIFIED', '🟢 VERIFIED_UNCHANGED', '🟡 LAST VERIFIED')
                    or not live._policy_evidence_matches(code, view, verified, at)):
                return
            limit = verified + timedelta(hours=1)
            for proof in view['verification_evidence']:
                age = live._strict_stamp(proof['retrieved_at']) + timedelta(days=live.POLICY_VERIFICATION_MAX_AGE_DAYS)
                limit = min(limit, age)
                if 'valid_until' in proof:
                    limit = min(limit, live._strict_stamp(proof['valid_until']))
            limits[code] = limit
    except (AttributeError, KeyError, TypeError, ValueError, OverflowError):
        return

    def guard(now, code):
        now = _instant(now)
        if now < at or before != receipt():
            raise ValueError
        end = min(limits.values(), default=None) if code is None else limits.get(code)
        if end is not None:
            if now >= end:
                raise ValueError
            expires_at(end)
    _POLICY.set(guard)


def core_guard(key, *, policy_currency=None):
    check = _CORE.get()
    policy = _POLICY.get()
    factor = {'fx_table_inflation': 'Inflation', 'fx_table_labour': 'Arbeitsmarkt',
              'fx_table_gdp': 'GDP', 'fx_table_pmi_status': 'PMI',
              'fx_table_bonds': 'Geldpolitik'}.get(key)
    def validate(at):
        if key in ('fx_table_policy', 'fx_table_source_details', 'fx_table_raw_core'):
            import live_data as live
            raw = key == 'fx_table_raw_core'
            if policy is None or (raw and policy_currency not in live.CURRENCIES):
                raise ValueError
            policy(at, policy_currency if raw else None)
            if key == 'fx_table_policy':
                return
        if check is None:
            raise ValueError
        check(at, factor, key in ("fx_table_bonds", "fx_table_trends"))
    return validate
