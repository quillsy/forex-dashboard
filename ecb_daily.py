"""Public ECB daily bulletin. Independent of pricing, signals and CORE."""
import hashlib
import json
import os
from datetime import datetime, timezone
from pathlib import Path
import re
import tempfile
from xml.etree import ElementTree as ET

from ecb_reference import CURRENCIES, SOURCE_PAGE, USAGE_POLICY, _reference_day, _reference_instant

PUBLICATION = 'https://www.ecb.europa.eu/stats/eurofxref/eurofxref-daily.xml'
PATH = Path(__file__).resolve().parent / 'research_data' / 'ecb_daily.json'
MAX_BYTES = 65536
GESMES = '{http://www.gesmes.org/xml/2002-08-01}'
CUBE = '{http://www.ecb.int/vocabulary/2002-08-01/eurofxref}Cube'


def _check(condition):
    if not condition:
        raise ValueError('Invalid or outdated ECB publication')


def _number(text):
    _check(isinstance(text, str) and re.fullmatch(r'(?:0|[1-9][0-9]{0,5})(?:\.[0-9]{1,8})?', text)
           and float(text) > 0)


def _checksum(data):
    payload = json.dumps(data, sort_keys=True, separators=(',', ':')).encode('utf-8')
    return hashlib.sha256(payload).hexdigest()


def parse_bulletin(raw, retrieved):
    """Validate the exact source layout and preserve published decimal strings."""
    retrieved = _reference_instant(retrieved)
    _check(isinstance(raw, bytes) and 0 < len(raw) <= MAX_BYTES and b'\x00' not in raw
           and b'<!' not in raw)
    root = ET.fromstring(raw.decode('utf-8-sig'))
    _check(root.tag == GESMES + 'Envelope' and
           [el.tag for el in root] == [GESMES + 'subject', GESMES + 'Sender', CUBE] and
           (root[0].text or '').strip() == 'Reference rates' and
           (root[1].findtext(GESMES + 'name') or '').strip() == 'European Central Bank')
    _check(not len(root[0]) and len(root[1]) == 1 and not len(root[1][0]) and
           not any(node.attrib for node in (root, root[0], root[1], root[1][0], root[2])))
    _check(len(root[2]) == 1 and root[2][0].tag == CUBE)
    # Only the subject and issuer contain text. Rates and dates must come
    # exclusively from attributes, with no competing inline or trailing value.
    for node in root.iter():
        _check(not (node.tail or '').strip())
        if node is not root[0] and node is not root[1][0]:
            _check(not (node.text or '').strip())
    day = root[2][0]
    _check(day.attrib == {'time': _reference_day(retrieved)})
    by_code = {}
    for entry in day:
        _check(entry.tag == CUBE and not len(entry) and set(entry.attrib) == {'currency', 'rate'})
        code, rate = entry.attrib['currency'], entry.attrib['rate']
        _check(re.fullmatch('[A-Z]{3}', code) and code != 'EUR' and code not in by_code)
        _number(rate)
        by_code[code] = rate
    _check(set(CURRENCIES).issubset(by_code))
    payload = {'period': day.attrib['time'], 'retrieved_at': retrieved.astimezone(timezone.utc).isoformat(),
            'source': PUBLICATION, 'source_sha256': hashlib.sha256(raw).hexdigest(),
            'rates': {c: by_code[c] for c in CURRENCIES}}
    return {**payload, 'checksum': _checksum(payload)}


def _unique(items):
    result = dict(items)
    _check(len(items) == len(result))
    return result


def read_current(path, now):
    """Fail closed on stale, incomplete, untrusted or future cache entries."""
    try:
        _check(not path.is_symlink() and path.is_file() and path.stat().st_size <= 4096)
        return decode_current(path.read_bytes(), now)
    except (OSError, ValueError):
        return None


def decode_current(raw, now):
    try:
        now = _reference_instant(now)
        _check(isinstance(raw, bytes) and len(raw) <= 4096)
        data = json.loads(raw.decode('utf-8'), object_pairs_hook=_unique)
        _check(isinstance(data, dict))
        checksum = data.pop('checksum', None)
        _check(checksum == _checksum(data))
        _check(isinstance(data, dict) and set(data) == {'period','retrieved_at','source','source_sha256','rates'})
        stamp = _reference_instant(datetime.fromisoformat(data['retrieved_at']))
        _check(stamp <= now and
               data['retrieved_at'] == stamp.astimezone(timezone.utc).isoformat() and
               _reference_day(stamp) == data['period'] == _reference_day(now))
        _check(data['source'] == PUBLICATION and re.fullmatch('[0-9a-f]{64}', data['source_sha256']))
        _check(isinstance(data['rates'], dict) and set(data['rates']) == set(CURRENCIES))
        for value in data['rates'].values():
            _number(value)
        return {**data, 'checksum': checksum}
    except (ValueError, TypeError, OSError, OverflowError, RecursionError):
        return None


def collect(session, path, clock):
    """One bounded public document per due run. Never replace good data on failure."""
    started = _reference_instant(clock())
    cached = read_current(path, started)
    if cached:
        checked = _reference_instant(clock())
        _check(started <= checked and _reference_day(checked) == cached['period'])
        return 'CURRENT'
    with session.get(PUBLICATION, timeout=(4, 8), stream=True, allow_redirects=False) as response:
        _check(response.status_code == 200 and response.url == PUBLICATION)
        raw = bytearray()
        for block in response.iter_content(8192):
            _check(len(block) + len(raw) <= MAX_BYTES)
            raw.extend(block)
    finished = _reference_instant(clock())
    _check(started <= finished and _reference_day(started) == _reference_day(finished))
    data = parse_bulletin(bytes(raw), finished)
    path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False, mode='w',
                                     encoding='utf-8', prefix='.ecb-daily-') as tmp:
        try:
            json.dump(data, tmp, indent=2)
            tmp.write('\n')
            tmp.flush()
            os.fsync(tmp.fileno())
            tmp.close()
            # A slow filesystem may cross the next TARGET cutoff after parsing.
            publish = _reference_instant(clock())
            _check(finished <= publish and _reference_day(publish) == data['period'])
            os.replace(tmp.name, path)
        finally:
            Path(tmp.name).unlink(missing_ok=True)
    return 'UPDATED'


def pinned_bulletin(revision, runtime, now):
    """Use only the already pinned public Git revision. No ECB calls in the UI."""
    import time
    import requests
    from shared_snapshot import _atomic, _decode, _get, _time, Limited, context_url

    if not isinstance(revision, str) or re.fullmatch('[a-f0-9]{40}', revision) is None:
        return None
    cooldown = runtime / "ecb-reader-cooldown.json"
    try:
        now = _reference_instant(now)
        if cooldown.exists():
            state = _decode(cooldown.read_bytes())
            if set(state) != {"retry_after_at"} or _time(state["retry_after_at"]) > now:
                return None
        with requests.Session() as client:
            client.trust_env = False
            client.headers.clear()
            client.headers.update({"Accept": "application/json", "User-Agent": "fx-reference-reader"})
            url = context_url(client, revision, "research_data/ecb_daily.json")
            raw = _get(client, url, now, time.monotonic() + 3)
            return raw if decode_current(raw, now) else None
    except Limited as error:
        try:
            runtime.mkdir(parents=True, exist_ok=True)
            _atomic(cooldown, {"retry_after_at": error.until.isoformat()})
        except OSError:
            pass
    except Exception:
        return None
    return None


def render_daily(ui, fallback=None):
    ui.subheader('Euro-Referenzkurse')
    try:
        started = _reference_instant(datetime.now(timezone.utc))
        data = read_current(PATH, started)
        if not data and fallback is not None:
            raw = fallback()
            checked = _reference_instant(datetime.now(timezone.utc))
            _check(started <= checked)
            data = decode_current(raw, checked)
        elif data:
            # The disk read itself may have crossed the Frankfurt cutoff.
            checked = _reference_instant(datetime.now(timezone.utc))
            _check(started <= checked and _reference_day(checked) == data['period'])
    except Exception:
        data = None
    if data:
        ui.caption(f"Einheiten je 1 EUR · Referenztag {data['period']} · "
                   f"Momentaufnahme vom {datetime.fromisoformat(data['retrieved_at']):%d.%m.%Y %H:%M UTC}")
        columns = ui.columns(4)
        for i, code in enumerate(CURRENCIES):
            columns[i % 4].metric(code, data['rates'][code])
    else:
        ui.info('Für den aktuellen EZB-Referenztag liegt kein vollständig geprüfter Datensatz vor.')
    ui.caption(f'[Quelle · EZB-Statistik]({SOURCE_PAGE}) · [Nutzungsbedingungen]({USAGE_POLICY}). '
               'Tägliche Referenzwerte zur Information. Keine Echtzeit- oder Transaktionskurse. '
               'Sie fließen weder in CORE noch in Signale ein.')
    # Optional analysis runs only when opened, independently of the daily collector.
    try:
        from fx_risk.panel import show_panel
        show_panel(ui, data, fallback)
    except Exception:
        ui.warning('Risikoanalyse vorübergehend nicht verfügbar.')


if __name__ == '__main__':
    import requests
    try:
        with requests.Session() as client:
            client.trust_env = False
            client.headers.update({'Accept': 'application/xml,text/xml'})
            print('ECB daily:', collect(client, PATH, lambda: datetime.now(timezone.utc)))
    except Exception:
        raise SystemExit('ECB daily unavailable. Previous publication retained.') from None
