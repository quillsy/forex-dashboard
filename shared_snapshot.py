"""Keyless, commit-pinned public snapshots; never collects provider data."""
import fcntl
import hashlib
import json
import math
import os
import re
import shutil
import tempfile
import threading
import time
from datetime import datetime, timedelta, timezone
from email.utils import parsedate_to_datetime
from pathlib import Path

import certifi
import requests

PROJECT_API = 'https://api.github.com/repositories/1277233514'
REF_URL = PROJECT_API + '/git/ref/heads/main'
# Set only from the canonical response to the fixed numeric project lookup.
# The owner is never persisted in a local pointer, error message or manifest.
_public_raw_base = None
FILES = ('live_core_data.json', 'data_collection_status.json', '.policy_rates_cache.json')
MAX_BYTES = 2 * 1024 * 1024
POLL_SECONDS = 300
SHA = re.compile(r'[0-9a-f]{40}')
RECORD = set('factor score validation reason freshness checked_at last_attempt_at published_at next_due_at expires_at observation last_error release_frontier pending_hicp_asset excluded_hicp_asset unresolved_hicp treasury_conflict treasury_comparison'.split())
FRONTIER = set('source series_id date latest_date next_due_at next_due_precision'.split())
FRONTIER_SERIES = {
    ('AUD', 'Inflation'): ('Australian Bureau of Statistics headline CPI YoY', 'CPI/3.10001.10.50.M'),
    ('CHF', 'Inflation'): ('BFS', 'BFS:HICP:CH:_T:M:RCH_A'),
    ('AUD', 'Arbeitsmarkt'): ('ABS', 'LF:M13.3.1599.20.AUS.M'),
    ('AUD', 'GDP'): ('ABS', 'ANA_AGG:M1.GPM.20.AUS.Q'),
    ('NZD', 'Arbeitsmarkt'): ('Stats NZ', 'HLFS:unemployment_rate:Total:SA:Q'),
    ('NZD', 'GDP'): ('Stats NZ GDP expenditure', 'SNEQ.SG02RSC00B15'),
    ('EUR', 'GDP'): ('Eurostat', 'namq_10_gdp:Q.CLV_PCH_SM.SCA.B1GQ.EA21'),
    ('EUR', 'Arbeitsmarkt'): ('Eurostat', 'une_rt_m:M.SA.TOTAL.PC_ACT.T.EA21'),
    ('EUR', 'Inflation'): ('Eurostat', 'prc_hicp_minr:M.RCH_A.TOTAL.EA21'),
}
FRONTIER_PRECISIONS = {None, 'official_scheduled_time', 'date_only_start_of_NZ_day', 'date_only_start_of_AU_day'}
POLICY = set('currency rate previous_rate upper_bound instrument central_bank rate_effective_date last_policy_decision_date verified_at verification_timestamp last_verified_at primary_source secondary_source verification_evidence verification_status last_attempt_at last_attempt_error candidate_rate'.split())
EVIDENCE = set('currency instrument source_url rate retrieved_at rate_effective_date previous_rate observation_date upper_bound last_policy_decision_date decision_source effective_date_source valid_until announced_rate announced_effective_date deadline_basis superseded_terms_source superseded_terms_rate superseded_terms_revision_date'.split())
PROVIDER = set('requests_this_run status remaining limit reset_at budget_evidence outcomes_this_run last_attempt_at last_checked_at requests_observed_utc_day counted_day_utc requests_reserved_utc_day requests_uncertain_utc_day prior_usage_uncertain usage_complete last_failure_at data_status data_status_at provider_response_status retry_after_at'.split())
STATES = {'PARTIAL', 'SUCCESS', 'FAILED'}


class Invalid(ValueError):
    pass


def _time(value):
    # Snapshot clocks are UTC. Reject alternate separators and offsets before
    # fromisoformat can normalize malformed instants or truncate fractions.
    if not isinstance(value, str) or not re.fullmatch(
            r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}(?::[0-9]{2}(?:[.][0-9]{1,6})?)?"
            r"(?:Z|[+]00:00)", value):
        raise Invalid()
    # Only after UTC and precision have been checked. Keep the wire
    # representation intact for the document and its original receipt.
    if '.' in value:
        value = re.sub(r'[.]([0-9]+)', lambda m: '.' + m[1].ljust(6, '0'), value)
    dt = datetime.fromisoformat(value.replace('Z', '+00:00'))
    if dt.tzinfo is None or dt.utcoffset() != timedelta(0):
        raise Invalid()
    return dt.astimezone(timezone.utc)


def _now(value):
    if value is None:
        return datetime.now(timezone.utc)
    return _time(value.isoformat() if isinstance(value, datetime) else value)


def _pairs(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise Invalid()
        result[key] = value
    return result


def _decode(raw):
    if len(raw) > MAX_BYTES:
        raise Invalid()
    def reject(value):
        raise Invalid()
    result = json.loads(raw, object_pairs_hook=_pairs, parse_constant=reject)
    if not isinstance(result, dict):
        raise Invalid()
    _bounded(result)
    return result


def _bounded(value, depth=0):
    if depth > 14:
        raise Invalid()
    if isinstance(value, dict):
        if len(value) > 200:
            raise Invalid()
        for key, item in value.items():
            if not isinstance(key, str) or len(key) > 200:
                raise Invalid()
            _bounded(item, depth + 1)
    elif isinstance(value, list):
        if len(value) > 200:
            raise Invalid()
        for item in value:
            _bounded(item, depth + 1)
    elif isinstance(value, str):
        if len(value) > 8192:
            raise Invalid()
    elif isinstance(value, (int, float)) and not isinstance(value, bool):
        if not math.isfinite(value):
            raise Invalid()
    elif value is not None and not isinstance(value, bool):
        raise Invalid()


def _keys(value, allowed, required=()):
    if not isinstance(value, dict) or set(value) - set(allowed) or not set(required) <= set(value):
        raise Invalid()


def _scalars(value, except_fields=()):
    if any(isinstance(v, (list, dict)) for k, v in value.items() if k not in except_fields):
        raise Invalid()


def _summary(value, nested=False):
    fields = {'status', 'attempted', 'written', 'updated', 'skipped', 'errors', 'issues'}
    _keys(value, fields | ({'currencies', 'pairs'} if not nested else set()), {'status'})
    _scalars(value, {'issues', 'currencies', 'pairs'})
    if value['status'] not in STATES:
        raise Invalid()
    for issue in value.get('issues', []):
        _keys(issue, {'item', 'reason', 'severity', 'horizon'})
        _scalars(issue)
    for key in ('currencies', 'pairs'):
        if key in value:
            _summary(value[key], True)


def _number(value):
    if type(value) not in (int, float) or not math.isfinite(value):
        raise Invalid()
    return value


def _frontier_day(value, completed):
    if type(value) is not str or re.fullmatch(r'\d{4}-\d{2}-\d{2}', value) is None:
        raise Invalid()
    try:
        day = datetime.strptime(value, '%Y-%m-%d').date()
    except ValueError:
        raise Invalid() from None
    if day > completed.date():
        raise Invalid()
    return day


def _validate_frontier(frontier, currency, factor, completed):
    fields = FRONTIER | {'published_at'} if (currency, factor) == ('CHF', 'Inflation') else FRONTIER
    _keys(frontier, fields, fields)
    _scalars(frontier)
    if factor == 'Geldpolitik':
        import live_data
        make_floor = getattr(live_data, '_yield_frontier', None)
        if make_floor is None or frontier != make_floor(currency, frontier['date'], completed):
            raise Invalid()
        return
    if (frontier['source'], frontier['series_id']) != FRONTIER_SERIES.get((currency, factor)):
        raise Invalid()
    reference = _frontier_day(frontier['date'], completed)
    latest = _frontier_day(frontier['latest_date'], completed)
    if latest < reference or frontier['next_due_precision'] not in FRONTIER_PRECISIONS:
        raise Invalid()
    if (currency, factor) == ('AUD', 'Inflation'):
        import live_data
        if frontier != live_data._read_frontier(factor, frontier):
            raise Invalid()
        return
    swiss = (currency, factor) == ('CHF', 'Inflation')
    if swiss:
        import live_data
        published = _time(frontier['published_at'])
        if reference != latest or published > completed or not live_data._swiss_publication(reference, published):
            raise Invalid()
    if swiss or (currency == 'EUR' and factor in ('GDP', 'Inflation', 'Arbeitsmarkt')):
        import calendar
        if (frontier['next_due_at'] is not None or frontier['next_due_precision'] is not None
                or any((factor == 'GDP' and day.month not in (3, 6, 9, 12))
                       or day.day != calendar.monthrange(day.year, day.month)[1]
                       for day in (reference, latest))):
            raise Invalid()
    elif frontier['next_due_at'] is None:
        raise Invalid()
    else:
        _time(frontier['next_due_at'])


def _validate(documents, now):
    import live_data
    from source_contracts import held_factor_payload
    core, status, policies = [documents[name] for name in FILES]
    _keys(core, {'model_version', 'last_attempt_at', 'currencies', 'eligible_factors', 'status', 'completed_at',
                 'bls_pdf_attempts', 'bls_pdf_reservations', 'bls_api_attempts', 'bls_api_reservations',
                 'bls_provider_status', 'bls_release_states'},
          {'model_version', 'last_attempt_at', 'currencies', 'eligible_factors', 'status', 'completed_at'})
    _scalars(core, {'currencies', 'bls_pdf_attempts', 'bls_pdf_reservations', 'bls_api_attempts', 'bls_api_reservations', 'bls_provider_status', 'bls_release_states'})
    completed = _time(core['completed_at'])
    start = _time(core['last_attempt_at'])
    if core['model_version'] != live_data.MODEL or not now - timedelta(days=3650) <= start <= completed <= now or completed - start > timedelta(hours=24):
        raise Invalid()
    if core['status'] not in STATES:
        raise Invalid()
    _keys(core['currencies'], live_data.CURRENCIES, live_data.CURRENCIES)
    units = {'Geldpolitik': {'percent per annum'}, 'Inflation': {'annual percent change', 'percent_yoy', 'percent YoY'},
             'Arbeitsmarkt': {'PC_ACT', 'percent labour force age 16+', 'percent of labour force', 'percent of labour force age 15+'},
             'GDP': {'CLV_PCH_SM', 'percent YoY', 'percent year-on-year', 'real GDP YoY percent'}, 'PMI': {'index'}}
    for currency, records in core['currencies'].items():
        _keys(records, live_data.FACTORS, live_data.FACTORS)
        for factor, record in records.items():
            _keys(record, RECORD, {'score', 'validation', 'observation', 'last_attempt_at'})
            if record['validation'] not in {'VALID', 'UNVERIFIED', 'SOURCE_UNAVAILABLE', 'FAILED'}:
                raise Invalid()
            _scalars(record, {'observation', 'release_frontier', 'treasury_conflict', 'treasury_comparison'})
            for marker, reason in (('pending_hicp_asset', live_data._SWISS_PENDING),
                                   ('excluded_hicp_asset', live_data._SWISS_INTERRUPTED),
                                   ('unresolved_hicp', live_data._SWISS_UNKNOWN)):
                if marker in record and (
                        (currency, factor) != ('CHF', 'Inflation')
                        or (record[marker] is not True if marker == 'unresolved_hicp'
                            else not live_data._swiss_asset_id(record[marker]))
                        or live_data._strict_stamp(record.get('last_attempt_at')) is None
                        or record['validation'] != 'UNVERIFIED' or record['score'] is not None
                        or record['observation'] != {} or record.get('reason') != reason
                        or set(record) - {'score', 'validation', 'observation', 'last_attempt_at',
                                          'reason', marker, 'release_frontier'}):
                    raise Invalid()
            if 'treasury_comparison' in record and (
                    (currency, factor) != ('USD', 'Geldpolitik')
                    or not live_data._valid_treasury_comparison(record, completed)):
                raise Invalid()
            if 'treasury_conflict' in record and (
                    (currency, factor) != ('USD', 'Geldpolitik')
                    or not live_data._treasury_dispute(record, completed)):
                raise Invalid()
            if held_factor_payload(currency, factor, record):
                raise Invalid()
            if (factor == 'Geldpolitik' and not live_data.publication_hold(currency, factor)
                    and not live_data._yield_metadata(currency, record, completed)):
                raise Invalid()
            if 'release_frontier' in record:
                if factor == 'Geldpolitik' and (record['validation'] == 'VALID' or record['score'] is not None):
                    raise Invalid()
                _validate_frontier(record['release_frontier'], currency, factor, completed)
            observation = record['observation']
            _keys(observation, live_data.OBS_FIELDS)
            if ((currency, factor) == ('AUD', 'Inflation') and 'release_frontier' in record
                    and record['validation'] == 'VALID'):
                floor = record['release_frontier']
                if (floor['date'] != observation.get('date')
                        or any(item.get('next_due_at') not in (None, floor['next_due_at'])
                               for item in (record, observation))):
                    raise Invalid()
            if any(isinstance(v, (dict, list)) for v in observation.values()):
                raise Invalid()
            # Do not admit a bundle containing metadata the collector would
            # have stripped. Sparse observations may omit optional fields.
            public = live_data.public_observation(observation)
            if any(value is not None and public.get(key) != value
                   for key, value in observation.items()):
                raise Invalid()
            if ((currency, factor) == ('EUR', 'GDP')
                    and (record.get('next_due_at') is not None
                         or observation.get('next_due_at') is not None
                         or observation.get('next_due_precision') is not None)):
                raise Invalid()
            for field in ('checked_at', 'last_attempt_at', 'published_at'):
                if record.get(field) is not None and _time(record[field]) > completed:
                    raise Invalid()
            if record['score'] is not None and not -100 <= _number(record['score']) <= 100:
                raise Invalid()
            if record['validation'] == 'VALID':
                if record.get('factor') != factor or record['score'] is None or observation.get('unit') not in units[factor]:
                    raise Invalid()
                for field in ('checked_at', 'expires_at'):
                    _time(record.get(field))
                date = datetime.strptime(observation.get('date', ''), '%Y-%m-%d').replace(tzinfo=timezone.utc)
                if date > completed:
                    raise Invalid()
                for field in (('policy_rate', 'yield_2y') if factor == 'Geldpolitik' else ('value',)):
                    _number(observation.get(field))
                # Check the claim itself. A wrong score or series must not enter
                # storage even if the incoming coverage count excludes this row.
                if not live_data._source_check_matches(record, completed, currency, factor):
                    raise Invalid()
                if currency == 'AUD' and factor in ('Arbeitsmarkt', 'GDP'):
                    if (not live_data._abs_window_matches(record, core)
                            or live_data._macro_validation_error(currency, factor, record, completed)):
                        raise Invalid()
                if factor == 'Inflation' and live_data._macro_validation_error(currency, factor, record, completed):
                    raise Invalid()
    for field in live_data.BLS_ATTEMPT_FIELDS:
        values = core.get(field, {})
        _keys(values, {'Inflation', 'Arbeitsmarkt'})
        for value in values.values():
            if _time(value) > completed:
                raise Invalid()
    for value in core.get('bls_provider_status', {}).values():
        _keys(value, {'dol', 'bls_pdf', 'api_v1', 'proof'})
        _scalars(value)
    _keys(core.get('bls_provider_status', {}), {'Inflation', 'Arbeitsmarkt'})
    _keys(core.get('bls_release_states', {}), {'Inflation', 'Arbeitsmarkt'})
    for value in core.get('bls_release_states', {}).values():
        _keys(value, set('period embargo_ends_at next_due_at release_url schedule_url first_observed_at raw_value proof_source fred_raw_value'.split()))
    for value in core.get('bls_release_states', {}).values():
        _scalars(value)
    count = sum(live_data.eligible(record, completed, factor, currency)[0]
                for currency, records in core['currencies'].items() for factor, record in records.items())
    expected = 'SUCCESS' if count == 40 else 'PARTIAL' if count else 'FAILED'
    if type(core['eligible_factors']) is not int or core['eligible_factors'] != count or core['status'] != expected:
        raise Invalid()
    _keys(status, set('last_run_timestamp last_run_status last_run_error total_successful_runs total_partial_runs total_failed_runs history components mode providers'.split()),
          {'last_run_timestamp', 'last_run_status', 'components', 'mode'})
    _scalars(status, {'components', 'history', 'providers'})
    began = _time(status['last_run_timestamp'])
    if not start - timedelta(hours=24) <= began <= start or status['last_run_status'] not in STATES or status['mode'] not in ('live', 'daily'):
        raise Invalid()
    _keys(status['components'], {'policy_rates', 'live_core', 'snapshots', 'outcomes'}, {'live_core', 'policy_rates'})
    for name in ('snapshots', 'outcomes'):
        if name in status['components']:
            _summary(status['components'][name])
    summary = status['components']['live_core']
    _keys(summary, {'status', 'eligible_factors', 'total_factors', 'completed_at'}, {'status', 'eligible_factors', 'total_factors', 'completed_at'})
    if type(summary['eligible_factors']) is not int or type(summary['total_factors']) is not int:
        raise Invalid()
    if summary != {'status': core['status'], 'eligible_factors': count, 'total_factors': 40, 'completed_at': core['completed_at']}:
        raise Invalid()
    policy_status = status['components']['policy_rates']
    _keys(policy_status, {'status', 'currencies'}, {'status', 'currencies'})
    _keys(policy_status['currencies'], live_data.CURRENCIES, live_data.CURRENCIES)
    _scalars(policy_status['currencies'])
    if policy_status['status'] not in STATES:
        raise Invalid()
    states = [component['status'] for component in status['components'].values()]
    overall = 'SUCCESS' if all(state == 'SUCCESS' for state in states) else 'FAILED' if all(state == 'FAILED' for state in states) else 'PARTIAL'
    if status['last_run_status'] != overall:
        raise Invalid()
    for row in status.get('history', []):
        _keys(row, {'timestamp', 'status', 'error'}, {'timestamp', 'status'})
        _scalars(row)
        if _time(row['timestamp']) > completed or row['status'] not in STATES:
            raise Invalid()
    for field in ('total_successful_runs', 'total_partial_runs', 'total_failed_runs'):
        if field in status and (type(status[field]) is not int or status[field] < 0):
            raise Invalid()
    for host, row in status.get('providers', {}).items():
        if not re.fullmatch(r'[a-z0-9.-]+', host):
            raise Invalid()
        _keys(row, PROVIDER)
        outcomes = row.get('outcomes_this_run', {})
        _scalars(row, {'outcomes_this_run'})
        # Existing collector telemetry, not a publication or freshness proof.
        if 'data_status_at' in row and _time(row['data_status_at']) > completed:
            raise Invalid()
        if not isinstance(outcomes, dict) or any(key not in {'SUCCESS', 'TIMEOUT', 'TLS_ERROR', 'CONNECTION_ERROR', 'NETWORK_ERROR'} and not re.fullmatch(r'HTTP_[1-5][0-9]{2}', key) for key in outcomes):
            raise Invalid()
        if any(type(v) is not int or v < 0 for v in outcomes.values()):
            raise Invalid()
    _keys(policies, live_data.CURRENCIES, live_data.CURRENCIES)
    for currency, policy in policies.items():
        _keys(policy, POLICY, {'currency', 'rate', 'verification_status', 'verification_evidence'})
        _scalars(policy, {'verification_evidence'})
        if policy['currency'] != currency or policy_status['currencies'][currency] != policy['verification_status']:
            raise Invalid()
        for field in ('verified_at', 'verification_timestamp', 'last_verified_at', 'last_attempt_at'):
            if policy.get(field) is not None and _time(policy[field]) > completed:
                raise Invalid()
        if not isinstance(policy['verification_evidence'], list):
            raise Invalid()
        for evidence in policy['verification_evidence']:
            _keys(evidence, EVIDENCE)
            _scalars(evidence)
            if evidence.get('valid_until') is not None:
                _time(evidence['valid_until'])  # A known future expiry is legal metadata.
            if evidence.get('retrieved_at') is not None and _time(evidence['retrieved_at']) > completed:
                raise Invalid()
        record = core['currencies'][currency]['Geldpolitik']
        if record['validation'] == 'VALID' and _number(policy['rate']) != record['observation']['policy_rate']:
            raise Invalid()
    return completed


def _atomic(path, value):
    raw = json.dumps(value, ensure_ascii=False, allow_nan=False).encode()
    fd, name = tempfile.mkstemp(prefix='.shared-write-', dir=path.parent)
    try:
        with os.fdopen(fd, 'wb') as file:
            file.write(raw); file.flush(); os.fsync(file.fileno())
        os.replace(name, path)
        descriptor = os.open(path.parent, os.O_RDONLY)
        try:
            os.fsync(descriptor)
        finally:
            os.close(descriptor)
    finally:
        if os.path.exists(name):
            os.unlink(name)


def _generation(root, commit):
    if not isinstance(commit, str) or not SHA.fullmatch(commit):
        raise Invalid()
    base = root / 'shared-snapshots'
    path = base / commit
    if base.is_symlink() or path.is_symlink() or path.resolve().parent != base.resolve():
        raise Invalid()
    return path


def _shared_manifest(root):
    """Read only the trusted local generation boundary, never any observations."""
    pointer_file = root / '.shared-current.json'
    if pointer_file.is_symlink() or not pointer_file.is_file() or pointer_file.stat().st_size > 1024:
        raise Invalid()
    pointer = _decode(pointer_file.read_bytes())
    _keys(pointer, {'commit', 'completed_at'}, {'commit', 'completed_at'})
    path = _generation(root, pointer['commit'])
    meta = path / 'manifest.json'
    if meta.is_symlink() or not meta.is_file() or meta.stat().st_size > 4096:
        raise Invalid()
    manifest = _decode(meta.read_bytes())
    _keys(manifest, {'commit', 'completed_at', 'hashes'}, {'commit', 'completed_at', 'hashes'})
    if manifest['commit'] != pointer['commit'] or manifest['completed_at'] != pointer['completed_at']:
        raise Invalid()
    _keys(manifest['hashes'], FILES, FILES)
    _time(manifest['completed_at'])
    for name in FILES:
        digest = manifest['hashes'][name]
        file = path / name
        if (not isinstance(digest, str) or not re.fullmatch(r'[0-9a-f]{64}', digest)
                or file.is_symlink() or (file.exists() and not file.is_file())):
            raise Invalid()
    return path, manifest


def _verified_shared_generation(runtime_root):
    """Keep the original core and its immutable directory from the same validation."""
    try:
        path, manifest = _shared_manifest(Path(runtime_root))
        docs = {}
        for name in FILES:
            file = path / name
            if file.is_symlink():
                raise Invalid()
            if file.stat().st_size > MAX_BYTES:
                raise Invalid()
            raw = file.read_bytes()
            if hashlib.sha256(raw).hexdigest() != manifest['hashes'][name]:
                raise Invalid()
            docs[name] = _decode(raw)
        completed = _validate(docs, datetime.now(timezone.utc))
        if completed != _time(manifest['completed_at']):
            raise Invalid()
        return path, docs[FILES[0]]
    except (OSError, ValueError, TypeError, KeyError, OverflowError, RecursionError, AttributeError):
        return None, None


def current_shared_directory(runtime_root):
    """Return a verified existing generation; remote fields never select a path."""
    return _verified_shared_generation(runtime_root)[0]


class Limited(Exception):
    def __init__(self, until):
        self.until = until


def _raw_base(ref):
    match = re.fullmatch(
        r'https://api[.]github[.]com/repos/([A-Za-z0-9][A-Za-z0-9-]{0,38})/forex-dashboard/git/refs/heads/main',
        ref.get('url') or '')
    if not match:
        raise Invalid()
    return 'https://raw.githubusercontent.com/' + match[1] + '/forex-dashboard/'


def context_url(client, revision, filename):
    """Fixed optional paths, pinned even on a restart before the next ref poll."""
    if (filename not in ('cot_context.json', 'research_data/ecb_daily.json')
            or not isinstance(revision, str) or not SHA.fullmatch(revision)):
        raise Invalid()
    base = _public_raw_base
    if base:
        return base + revision + '/' + filename
    client.headers['Accept'] = 'application/vnd.github.raw+json'
    return PROJECT_API + '/contents/' + filename + '?ref=' + revision


def _response_chunks(response):
    """Use bounded, partial reads so a slow stream need not fill a whole block."""
    from urllib3.exceptions import HTTPError
    from urllib3.response import HTTPResponse

    raw = getattr(response, "raw", None)
    if not isinstance(raw, HTTPResponse) or not callable(getattr(raw, "read1", None)):
        # Older transports and test clients lack a partial-read interface.
        yield from response.iter_content(chunk_size=1)
        return
    try:
        while True:
            chunk = raw.read1(16384, decode_content=True)
            if not isinstance(chunk, bytes):
                raise Invalid()
            if not chunk:
                return
            yield chunk
    except HTTPError:
        # The lower-level reader bypasses requests' exception translation.
        raise Invalid() from None


def _get(client, url, now, deadline):
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        raise Invalid()
    response = client.get(url, timeout=(min(3, remaining), min(8, remaining)), allow_redirects=False, stream=True, verify=certifi.where())
    try:
        if response.status_code in (403, 429):
            until = now + timedelta(seconds=POLL_SECONDS)
            retry = response.headers.get('Retry-After')
            reset = response.headers.get('X-RateLimit-Reset')
            try:
                if retry:
                    due = now + timedelta(seconds=int(retry)) if str(retry).isdigit() else parsedate_to_datetime(retry)
                    until = max(until, due.astimezone(timezone.utc))
                if reset and str(reset).isdigit():
                    until = max(until, datetime.fromtimestamp(int(reset), timezone.utc))
            except (ValueError, TypeError, OverflowError):
                until = max(until, now + timedelta(hours=1))
            raise Limited(until)
        if response.status_code != 200:
            raise Invalid()
        length = response.headers.get('Content-Length')
        if length is not None and (not str(length).isdigit() or int(length) > MAX_BYTES):
            raise Invalid()
        data = bytearray()
        stop = min(deadline, time.monotonic() + 15)
        if time.monotonic() >= stop:
            raise Invalid()
        for chunk in _response_chunks(response):
            if time.monotonic() >= stop or len(data) + len(chunk) > MAX_BYTES:
                raise Invalid()
            data.extend(chunk)
        if time.monotonic() >= stop:
            raise Invalid()
        if length is not None and not response.headers.get("Content-Encoding") and len(data) != int(length):
            raise Invalid()
        return bytes(data)
    finally:
        response.close()


_POLL_FAILURES = ('UNAVAILABLE', 'INVALID_STATE', 'RATE_LIMITED', 'TLS_ERROR', 'TIMEOUT', 'CONNECTION_ERROR')


def _poll_result(root, checked, outcome, **fields):
    # Keep the existing reservation format compatible with older readers.
    # This file is diagnostic only and never authorizes or schedules an HTTP call.
    state = outcome if outcome in _POLL_FAILURES else 'CONFIRMED'
    try:
        _atomic(root / '.shared-health.json', {'attempted_at': checked.isoformat(), 'state': state})
    except OSError:
        pass
    return {'outcome': outcome, **fields}


def _throttled(root, attempted):
    result = {'outcome': 'THROTTLED'}
    try:
        path = root / '.shared-health.json'
        if path.is_symlink() or not path.is_file() or path.stat().st_size > 512:
            return result
        data = _decode(path.read_bytes())
        _keys(data, {'state', 'attempted_at'}, {'state', 'attempted_at'})
        if (_time(data['attempted_at']) == attempted
                and data['state'] in (*_POLL_FAILURES, 'CONFIRMED')):
            result['last_check'] = data['state']
    except (OSError, ValueError, RecursionError, OverflowError, TypeError):
        pass
    return result


def _check_abs_transition(old, incoming):
    """An intervening unobserved refresh is possible only after the old batch."""
    import live_data
    for factor in ('Arbeitsmarkt', 'GDP'):
        row = incoming['currencies']['AUD'][factor]
        if (row.get('validation') == 'VALID' and row.get('last_error') == 'SOURCE_UNAVAILABLE'
                and _time(row['checked_at']) <= _time(old['completed_at'])
                and not live_data._abs_reuse_matches(old['currencies']['AUD'][factor], row)):
            raise Invalid()


def confirmed_inflation_months(data, now):
    """Project the two confirmed source months using the active transition checks."""
    import live_data
    try:
        now = live_data._check_instant(now)
        if now is None or _time(data['completed_at']) > now:
            return None
        shown, projected = [], {}
        for code in ('AUD', 'CHF'):
            record = data['currencies'][code]['Inflation']
            if not live_data.eligible(record, now, 'Inflation', code, batch=data)[0]:
                return None
            observation = record['observation']
            proof = live_data._read_frontier('Inflation', observation)
            if (not proof or proof['date'] != observation['date']
                    or proof['date'][:7] != observation['reference_period']):
                return None
            shown.append(datetime.strptime(proof['date'], '%Y-%m-%d').strftime('%m.%Y'))
            projected[code] = {'Inflation': dict(record, release_frontier=proof)}
        # Validate against the stored deadlines in memory. Never save a
        # projection as a replacement for the collector's original proof.
        _check_inflation_transition(data, {'currencies': projected})
        return tuple(shown)
    except (AttributeError, KeyError, TypeError, ValueError, OverflowError):
        return None


def _check_inflation_transition(old, incoming):
    """Do not lose a known release or reopen an interrupted Swiss file switch."""
    import live_data
    for currency in ('AUD', 'CHF'):
        prior = old['currencies'][currency]['Inflation']
        row = incoming['currencies'][currency]['Inflation']
        before, after = prior.get('release_frontier'), row.get('release_frontier')
        # Older collectors did not emit these two floors. The first upgraded
        # record must still respect a validated original in the old batch.
        new_format = after is not None or any(key in row for key in (
            'pending_hicp_asset', 'excluded_hicp_asset', 'unresolved_hicp'))
        if before is None and new_format and prior['validation'] == 'VALID':
            before = live_data._read_frontier('Inflation', prior['observation'])
        if before is None:
            continue
        if after is None or after['date'] < before['date']:
            raise Invalid()
        if after['date'] == before['date']:
            if currency == 'CHF':
                if _time(after['published_at']) < _time(before['published_at']):
                    raise Invalid()
            elif before['next_due_at'] is not None and (
                    after['next_due_at'] is None or _time(after['next_due_at']) > _time(before['next_due_at'])):
                raise Invalid()

    _check_swiss_hold(old, incoming)


def _check_swiss_hold(old, incoming):
    """Only the confirmed selection, checked after the hold, can unlock a file."""
    prior = old['currencies']['CHF']['Inflation']
    row = incoming['currencies']['CHF']['Inflation']
    pending = prior.get('pending_hicp_asset')
    excluded = prior.get('excluded_hicp_asset')
    if not (pending or excluded or prior.get('unresolved_hicp')):
        return
    if row['validation'] != 'VALID':
        # Continuing a hold cannot establish a newer period or revision.
        if row.get('release_frontier') != prior.get('release_frontier'):
            raise Invalid()
        if prior.get('unresolved_hicp') and row.get('unresolved_hicp'):
            return
        if pending and row.get('pending_hicp_asset') == pending:
            return
        if excluded and (row.get('excluded_hicp_asset') == excluded
                         or row.get('pending_hicp_asset') not in (None, excluded)):
            return
        raise Invalid()
    import live_data
    from official_hicp import BFS_ASSET_BASE
    url = row['observation']['source_url']
    if (prior.get('unresolved_hicp') or 'release_frontier' not in row or row.get('last_error')
            or _time(row['checked_at']) <= _time(old['completed_at'])
            or (pending and url != BFS_ASSET_BASE + pending + '/master')
            or (excluded and url == BFS_ASSET_BASE + excluded + '/master')
            or not live_data.eligible(row, _time(incoming['completed_at']), 'Inflation', 'CHF', batch=incoming)[0]):
        raise Invalid()


def _check_treasury_transition(old, incoming, completed):
    """A newer collector timestamp alone cannot resolve a known disagreement."""
    import live_data
    before = old['currencies']['USD']['Geldpolitik'].get('treasury_conflict')
    if not before:
        return
    row = incoming['currencies']['USD']['Geldpolitik']
    obs = row['observation']
    if (row['validation'] == 'VALID' and live_data._verified_2y('USD', obs)
            and obs['date'] > before['date'] and live_data._monetary_score_matches(row)):
        return
    marker = live_data._treasury_dispute(row, completed)
    if (not marker or marker['date'] < before['date']
            or (marker['date'] == before['date'] and not set(before['tenors']) <= set(marker['tenors']))):
        raise Invalid()


def refresh_shared_snapshot(now=None, root=None, client=None):
    """Poll at most once per five minutes, including failures and process restarts."""
    global _public_raw_base
    from live_data import runtime_directory
    try:
        checked = _now(now)
        root = Path(root) if root is not None else runtime_directory()
        root.mkdir(parents=True, exist_ok=True)
        with (root / '.shared-poll.lock').open('a') as lock:
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                return {'outcome': 'BUSY'}
            marker = root / '.shared-poll.json'
            if marker.is_symlink() or (marker.exists() and (not marker.is_file() or marker.stat().st_size > 1024)):
                return {'outcome': 'INVALID_STATE'}
            if marker.exists():
                state = _decode(marker.read_bytes())
                _keys(state, {'attempted_at', 'next_poll_at'}, {'attempted_at', 'next_poll_at'})
                attempted, following = _time(state['attempted_at']), _time(state['next_poll_at'])
                if attempted > checked or following < attempted + timedelta(seconds=POLL_SECONDS):
                    return {'outcome': 'INVALID_STATE'}
                if checked < following:
                    return _throttled(root, attempted)
            _atomic(marker, {'attempted_at': checked.isoformat(), 'next_poll_at': (checked + timedelta(seconds=POLL_SECONDS)).isoformat()})
            own = client is None
            if own:
                client = requests.Session()
                client.trust_env = False
                client.auth = None
                client.headers.clear()
                client.headers.update({'Accept': 'application/json', 'User-Agent': 'fx-public-snapshot'})
                client.mount('https://', requests.adapters.HTTPAdapter(max_retries=0))
            staging = None
            try:
                deadline = time.monotonic() + 50
                ref = _decode(_get(client, REF_URL, checked, deadline))
                _keys(ref, {'ref', 'node_id', 'url', 'object'}, {'ref', 'object'})
                _keys(ref['object'], {'type', 'sha', 'url'}, {'type', 'sha'})
                obj = ref.get('object', {})
                commit = obj.get('sha')
                if ref.get('ref') != 'refs/heads/main' or obj.get('type') != 'commit' or not isinstance(commit, str) or not SHA.fullmatch(commit):
                    raise Invalid()
                base = _raw_base(ref)
                _public_raw_base = base
                old = current_shared_directory(root)
                boundary = None
                pointer = root / '.shared-current.json'
                if pointer.exists() or pointer.is_symlink():
                    # A lost or damaged data file must not pin a dead generation
                    # forever. Preserve its timestamp as a strict rollback fence.
                    try:
                        path, prior = _shared_manifest(root)
                        boundary = _time(prior['completed_at'])
                    except (OSError, ValueError, RecursionError, TypeError, OverflowError):
                        return _poll_result(root, checked, 'INVALID_STATE')
                    if boundary > checked or (old is None and path.name == commit):
                        return _poll_result(root, checked, 'INVALID_STATE')
                    if old is not None and path == old and old.name == commit:
                        return _poll_result(root, checked, 'UNCHANGED', commit=commit)
                raw = {name: _get(client, base + commit + '/' + name, checked, deadline) for name in FILES}
                docs = {name: _decode(value) for name, value in raw.items()}
                completed = _validate(docs, checked)
                if boundary is not None and completed <= boundary:
                    return _poll_result(root, checked, 'OLDER' if old is not None else 'INVALID_STATE')
                if old is not None:
                    # Reuse the already verified manifest for this generation.
                    previous = (old / FILES[0]).read_bytes()
                    if hashlib.sha256(previous).hexdigest() != prior['hashes'][FILES[0]]:
                        raise Invalid()
                    previous_core = _decode(previous)
                    _check_abs_transition(previous_core, docs[FILES[0]])
                    _check_inflation_transition(previous_core, docs[FILES[0]])
                    _check_treasury_transition(previous_core, docs[FILES[0]], completed)
                target = _generation(root, commit)
                target.parent.mkdir(exist_ok=True)
                if target.exists():
                    # A crash may have published an immutable generation but not its pointer.
                    manifest = _decode((target / 'manifest.json').read_bytes())
                    expected_manifest = {'commit': commit, 'completed_at': docs[FILES[0]]['completed_at'],
                                         'hashes': {name: hashlib.sha256(value).hexdigest() for name, value in raw.items()}}
                    if manifest != expected_manifest or any((target / name).is_symlink() or (target / name).read_bytes() != raw[name] for name in FILES):
                        raise Invalid()
                    _atomic(root / '.shared-current.json', {'commit': commit, 'completed_at': docs[FILES[0]]['completed_at']})
                    return _poll_result(root, checked, 'UPDATED', commit=commit)
                staging = Path(tempfile.mkdtemp(prefix='.incoming-', dir=target.parent))
                for name, value in raw.items():
                    with (staging / name).open('wb') as file:
                        file.write(value); file.flush(); os.fsync(file.fileno())
                _atomic(staging / 'manifest.json', {'commit': commit, 'completed_at': docs[FILES[0]]['completed_at'],
                                                   'hashes': {name: hashlib.sha256(value).hexdigest() for name, value in raw.items()}})
                os.rename(staging, target)
                staging = None
                directory_fd = os.open(target.parent, os.O_RDONLY)
                try:
                    os.fsync(directory_fd)
                finally:
                    os.close(directory_fd)
                _atomic(root / '.shared-current.json', {'commit': commit, 'completed_at': docs[FILES[0]]['completed_at']})
                return _poll_result(root, checked, 'UPDATED', commit=commit)
            except Limited as error:
                _atomic(marker, {'attempted_at': checked.isoformat(), 'next_poll_at': error.until.isoformat()})
                return _poll_result(root, checked, 'RATE_LIMITED')
            # These subclasses overlap. Classify them without retaining the
            # request, URL, response body or exception text.
            except requests.exceptions.SSLError:
                return _poll_result(root, checked, 'TLS_ERROR')
            except requests.exceptions.Timeout:
                return _poll_result(root, checked, 'TIMEOUT')
            except requests.exceptions.ConnectionError:
                return _poll_result(root, checked, 'CONNECTION_ERROR')
            except (requests.RequestException, OSError, ValueError, TypeError, KeyError, OverflowError, RecursionError, AttributeError):
                return _poll_result(root, checked, 'UNAVAILABLE')
            finally:
                if staging is not None:
                    shutil.rmtree(staging, ignore_errors=True)
                if own:
                    client.close()
    except (OSError, ValueError, TypeError, KeyError, OverflowError, RecursionError, AttributeError):
        return {'outcome': 'INVALID_STATE'}


class _DisplayPoll:
    """Share one in-flight public snapshot read across Streamlit sessions.

    The existing reader owns throttling, validation and atomic publication.
    No session, provider credentials or UI callbacks are passed to the worker.
    """
    def __init__(self):
        self.lock = threading.Lock()
        self.task = None
        self.failure = None

    def _read(self, root, finished, output):
        try:
            result = refresh_shared_snapshot(root=root)
            outcome = result['outcome']
            with self.lock:
                if outcome == 'THROTTLED':
                    last = result.pop('last_check', None)
                    if last in _POLL_FAILURES:
                        self.failure = (root, last)
                    elif last == 'CONFIRMED':
                        self.failure = None
                if outcome in _POLL_FAILURES:
                    self.failure = (root, outcome)
                elif outcome in ('UPDATED', 'UNCHANGED', 'OLDER'):
                    self.failure = None
                elif outcome == 'THROTTLED' and self.failure and self.failure[0] == root:
                    result = {'outcome': self.failure[1]}
                output.update(result)
        except Exception:
            # Never surface transport details, even via a thread traceback.
            with self.lock:
                self.failure = (root, 'UNAVAILABLE')
                output['outcome'] = 'UNAVAILABLE'
        finally:
            finished.set()

    def pending(self):
        with self.lock:
            return self.task is not None and not self.task[0].is_set()

    def poll(self, wait=0.075):
        from live_data import runtime_directory
        root = runtime_directory()
        with self.lock:
            if self.task and not self.task[0].is_set():
                return {'outcome': 'PENDING'}
            finished, output = threading.Event(), {}
            self.task = finished, output
            try:
                threading.Thread(target=self._read, args=(root, finished, output),
                                 name='public-snapshot', daemon=True).start()
            except RuntimeError:
                finished.set()
                return {'outcome': 'UNAVAILABLE'}
        if finished.wait(wait):
            return dict(output)
        return {'outcome': 'PENDING'}


display_poll = _DisplayPoll()


def display_context(reader):
    """Keep optional public files off the render path during a slow download.

    Only immutable commit IDs can start a remote read. Cache the pending job
    rather than caching a temporary absence for the whole polling interval.
    """
    from copy import deepcopy
    from functools import wraps
    import streamlit as st

    @st.cache_resource(ttl=POLL_SECONDS, max_entries=4, show_spinner=False)
    @wraps(reader)
    def start(revision):
        finished = threading.Event()
        result = [None]

        def run():
            try:
                result[0] = reader(revision)
            except Exception:
                # Optional context never invalidates the central snapshot.
                result[0] = None
            finally:
                finished.set()

        threading.Thread(target=run, name='public-context', daemon=True).start()
        return finished, result

    @wraps(reader)
    def read(revision):
        if not isinstance(revision, str) or not SHA.fullmatch(revision):
            return reader(revision) if revision == "bundled" else None
        finished, result = start(revision)
        if finished.wait(0.075):
            return deepcopy(result[0])
        return None

    return read


def bundled_snapshot_directory(source, runtime_root):
    """Freeze a validated checkout bundle before rendering; no Git identity or HTTP."""
    staging = None
    try:
        source, root = Path(source), Path(runtime_root)
        raw = {}
        for name in FILES:
            path = source / name
            if path.is_symlink() or path.stat().st_size > MAX_BYTES:
                raise Invalid()
            with path.open('rb') as file:
                value = file.read(MAX_BYTES + 1)
            if len(value) > MAX_BYTES:
                raise Invalid()
            raw[name] = value
        documents = {name: _decode(value) for name, value in raw.items()}
        completed = _validate(documents, datetime.now(timezone.utc))
        # On a tie the UI can select the bundled copy. It must not bypass
        # a known hold just because the transport changed.
        _, previous = _verified_shared_generation(root)
        if previous is not None and completed >= _time(previous['completed_at']):
            _check_abs_transition(previous, documents[FILES[0]])
            _check_inflation_transition(previous, documents[FILES[0]])
            _check_treasury_transition(previous, documents[FILES[0]], completed)
        hashes = {name: hashlib.sha256(value).hexdigest() for name, value in raw.items()}
        identity = hashlib.sha256(json.dumps(hashes, sort_keys=True, separators=(',', ':')).encode()).hexdigest()
        base = root / 'bundled-snapshots'
        target = base / identity
        if base.is_symlink() or target.is_symlink():
            raise Invalid()
        manifest = {'identity_algorithm': 'sha256', 'identity': identity,
                    'completed_at': documents[FILES[0]]['completed_at'], 'hashes': hashes}
        base.mkdir(parents=True, exist_ok=True)
        with (base / '.freeze.lock').open('a') as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            if target.exists():
                if (target / 'manifest.json').is_symlink() or _decode((target / 'manifest.json').read_bytes()) != manifest:
                    raise Invalid()
                for name in FILES:
                    path = target / name
                    if path.is_symlink() or path.stat().st_size > MAX_BYTES or path.read_bytes() != raw[name]:
                        raise Invalid()
                return target
            staging = Path(tempfile.mkdtemp(prefix='.incoming-', dir=base))
            for name, value in raw.items():
                with (staging / name).open('wb') as file:
                    file.write(value); file.flush(); os.fsync(file.fileno())
            _atomic(staging / 'manifest.json', manifest)
            os.rename(staging, target)
            staging = None
            descriptor = os.open(base, os.O_RDONLY)
            try:
                os.fsync(descriptor)
            finally:
                os.close(descriptor)
            return target
    except (OSError, ValueError, TypeError, KeyError, OverflowError, RecursionError, AttributeError):
        return None
    finally:
        if staging is not None:
            shutil.rmtree(staging, ignore_errors=True)
