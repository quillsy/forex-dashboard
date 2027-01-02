"""Offline transport/atomicity tests; synthetic completed batches, no provider calls."""
import copy
import json
import socket
import tempfile
import threading
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch

import live_data
from official_yields import TREASURY_XML_URL
import shared_snapshot as shared

NOW = datetime(2026, 1, 10, 12, tzinfo=timezone.utc)
COMMIT = 'a' * 40


def fixture(completed=NOW - timedelta(minutes=1)):
    at = completed.isoformat()
    policies = {c: {'currency': c, 'rate': None, 'verification_status': 'UNAVAILABLE', 'verification_evidence': []} for c in live_data.CURRENCIES}
    core = {'model_version': live_data.MODEL, 'last_attempt_at': at, 'completed_at': at, 'status': 'FAILED', 'eligible_factors': 0,
            'currencies': {c: {f: {'score': None, 'validation': 'UNVERIFIED', 'last_attempt_at': at, 'observation': {}} for f in live_data.FACTORS} for c in live_data.CURRENCIES}}
    status = {'last_run_timestamp': at, 'last_run_status': 'FAILED', 'mode': 'live', 'components': {
        'live_core': {'status': 'FAILED', 'eligible_factors': 0, 'total_factors': 40, 'completed_at': at},
        'policy_rates': {'status': 'FAILED', 'currencies': {c: 'UNAVAILABLE' for c in live_data.CURRENCIES}}}}
    return dict(zip(shared.FILES, [core, status, policies]))


def eur_bond_fixture(checked):
    return dict(policy_rate=2., yield_2y=2.2, date=checked.date().isoformat(),
                source="Bundesbank (Germany 2Y benchmark; BBSSY.D.REN.EUR.A610.000000WT0202.A)",
                source_url="https://api.statistiken.bundesbank.de/rest/data/BBSSY/D.REN.EUR.A610.000000WT0202.A",
                frequency="daily", unit="percent per annum")


def policy_fixture(verified):
    instrument = "ECB Deposit Facility Rate"
    row = dict(currency="EUR", rate=2., instrument=instrument)
    proofs = [dict(**row, source_url="https://" + host + "/fixture", retrieved_at=verified.isoformat())
              for host in ("www.ecb.europa.eu", "data-api.ecb.europa.eu")]
    day = verified.date().isoformat()
    return dict(**row, verification_evidence=proofs, rate_effective_date=day, last_policy_decision_date=day,
                verified_at=verified.isoformat(), verification_status="🟢 VERIFIED")


def frontier(currency='AUD', factor='Arbeitsmarkt'):
    source, series_id = shared.FRONTIER_SERIES[(currency, factor)]
    if (currency, factor) == ('AUD', 'Inflation'):
        return {'source': source, 'series_id': series_id, 'date': '2025-11-01',
                'latest_date': '2025-11-01', 'next_due_at': None, 'next_due_precision': None}
    if (currency, factor) == ('CHF', 'Inflation'):
        return {'source': source, 'series_id': series_id, 'date': '2025-11-30',
                'latest_date': '2025-11-30', 'published_at': '2025-12-03T07:30:00+00:00',
                'next_due_at': None, 'next_due_precision': None}
    if currency == 'EUR' and factor in ('GDP', 'Inflation', 'Arbeitsmarkt'):
        return {'source': source, 'series_id': series_id, 'date': '2025-12-31',
                'latest_date': '2025-12-31', 'next_due_at': None, 'next_due_precision': None}
    return {'source': source, 'series_id': series_id, 'date': '2026-01-01',
            'latest_date': '2026-01-01', 'next_due_at': '2026-01-09T00:00:00+00:00',
            'next_due_precision': 'official_scheduled_time'}


class Response:
    def __init__(self, payload=b'', status=200, headers=None):
        self.raw = payload if isinstance(payload, bytes) else json.dumps(payload).encode()
        self.status_code = status
        self.headers = headers or {}
        self.closed = False
    def iter_content(self, chunk_size):
        for index in range(0, len(self.raw), chunk_size):
            yield self.raw[index:index + chunk_size]
    def close(self):
        self.closed = True


class Client:
    def __init__(self, docs=None, commit=COMMIT):
        self.responses = [Response({'ref': 'refs/heads/main',
                                    'url': 'https://api.github.com/repos/fixture/forex-dashboard/git/refs/heads/main',
                                    'object': {'type': 'commit', 'sha': commit}})]
        self.responses += [Response((docs or fixture())[name]) for name in shared.FILES]
        self.calls = []
    def get(self, url, **kwargs):
        self.calls.append((url, kwargs))
        response = self.responses.pop(0)
        if isinstance(response, Exception):
            raise response
        return response


class SnapshotStreamTests(unittest.TestCase):
    def response(self, data, compressed=False):
        import gzip
        import io
        import requests
        from urllib3.response import HTTPResponse
        payload = gzip.compress(data) if compressed else data
        response = requests.Response()
        response.status_code = 200
        response.headers["Content-Length"] = str(len(payload))
        if compressed:
            response.headers["Content-Encoding"] = "gzip"
        response.raw = HTTPResponse(body=io.BytesIO(payload), headers=response.headers,
                                    preload_content=False, decode_content=False)
        return response

    def read(self, response):
        client = Client()
        client.responses[0] = response
        return shared._get(client, shared.REF_URL, NOW, shared.time.monotonic() + 30)

    def test_partial_reader_preserves_compressed_and_plain_bytes(self):
        data = bytes(range(256)) * 290
        for compressed in (True, False):
            response = self.response(data, compressed)
            self.assertEqual(self.read(response), data)
            self.assertTrue(response.raw.closed)

    def test_decoded_size_limit_still_applies_at_the_last_byte(self):
        for size in (shared.MAX_BYTES, shared.MAX_BYTES + 1):
            data = b"x" * size
            response = self.response(data, True)
            if size > shared.MAX_BYTES:
                with self.assertRaises(shared.Invalid):
                    self.read(response)
            else:
                self.assertEqual(self.read(response), data)
            self.assertTrue(response.raw.closed)

    def test_incomplete_stream_is_not_a_valid_document(self):
        partial = Response(b"{}", headers={"Content-Length": "3"})
        with self.assertRaises(shared.Invalid):
            self.read(partial)
        self.assertTrue(partial.closed)
        from urllib3.exceptions import ProtocolError
        response = self.response(b"{}")
        if hasattr(response.raw, "read1"):
            with patch.object(response.raw, "read1", side_effect=[b"{", ProtocolError("private diagnostic")]):
                with self.assertRaises(shared.Invalid) as err:
                    self.read(response)
            self.assertNotIn("private diagnostic", str(err.exception))
            self.assertTrue(response.raw.closed)

    def test_slow_eof_on_http_stream_closes_without_returning_a_partial_document(self):
        clock = [0.]
        response = self.response(b"{}")
        if not hasattr(response.raw, "read1"):
            self.skipTest("Partial reads unavailable on this urllib3 version")
        def read(size, decode_content):
            self.assertTrue(decode_content)
            self.assertGreater(size, 1)
            if clock[0] == 0:
                clock[0] = 1.
                return b"{}"
            clock[0] = 16.
            return b""
        with patch.object(response.raw, "read1", side_effect=read), \
                patch.object(shared.time, "monotonic", side_effect=lambda: clock[0]):
            with self.assertRaises(shared.Invalid):
                self.read(response)
        self.assertTrue(response.raw.closed)

    def test_deadlines_cover_final_eof_and_slow_partial_reads(self):
        for final_chunk in (b"", b"}"):
            clock = [0.]
            response = Response(b"{}")
            def partial(chunk_size):
                yield b"{"
                clock[0] = 15.1
                if final_chunk:
                    yield final_chunk
            response.iter_content = partial
            with patch.object(shared.time, "monotonic", side_effect=lambda: clock[0]):
                with self.assertRaises(shared.Invalid):
                    self.read(response)
            self.assertTrue(response.closed)


class SharedSnapshotTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.guard = patch.object(socket.socket, 'connect', side_effect=AssertionError('NETWORK_FORBIDDEN'))
        self.guard.start()
    def tearDown(self):
        self.guard.stop(); self.temp.cleanup()
    def refresh(self, client=None, now=NOW):
        return shared.refresh_shared_snapshot(now=now, root=self.root, client=client or Client())

    def test_held_placeholders_keep_legacy_monthly_rows_and_separate_policy(self):
        docs = fixture(NOW)
        core, status, policies = (docs[name] for name in shared.FILES)
        for currency, records in core['currencies'].items():
            for factor in ('PMI', 'Geldpolitik'):
                reason = live_data.publication_hold(currency, factor)
                if reason:
                    records[factor] = live_data._blocked_record(factor, reason, NOW.isoformat())
        policies['CAD'].update(rate=2.5, verification_status='🟢 VERIFIED')
        status['components']['policy_rates']['currencies']['CAD'] = '🟢 VERIFIED'
        core['currencies']['CAD']['Inflation']['reason'] = 'Prüfung ausstehend'
        self.assertEqual(shared._validate(docs, NOW), NOW)
        legacy = core['currencies']['CHF']['PMI']
        legacy.pop('factor')
        legacy.update(reason='PMI: Survey-Identität und öffentliche Nutzungsrechte noch nicht bestätigt',
                      last_attempt_at='2026-01-10T11:59:59.123Z',
                      observation={'frequency': 'monthly', 'value': None, 'm_last': None})
        original = copy.deepcopy(docs)
        self.assertEqual(shared._validate(docs, NOW), NOW)
        self.assertEqual(docs, original)

    def test_held_placeholders_reject_values_or_untrusted_status_text(self):
        pairs = [(currency, 'PMI') for currency in live_data.CURRENCIES] + [('CAD', 'Geldpolitik')]
        for currency, factor in pairs:
            numeric = 'yield_2y' if factor == 'Geldpolitik' else 'value'
            changes = ({'reason': 'Freigabe erteilt 55.5'}, {'last_error': 'Freigabe erteilt'},
                       {'freshness': 'Freigabe erteilt'}, {'factor': 'GDP'}, {'score': 0},
                       {'last_attempt_at': 'invalid'}, {'last_attempt_at': '2026-01-10X11:59:59Z'},
                       {'last_attempt_at': '2026-02-31T12:00:00Z'}, {'last_attempt_at': '2026-01-10T11:59:59'},
                       {'observation': {numeric: 0}}, {'observation': {'source': 'fixture'}},
                       {'observation': {'frequency': 'weekly'}})
            for change in changes:
                with self.subTest(currency=currency, factor=factor, field=next(iter(change))):
                    docs = fixture(NOW)
                    docs[shared.FILES[0]]['currencies'][currency][factor].update(change)
                    with self.assertRaises(shared.Invalid):
                        shared._validate(docs, NOW)

    def test_held_payload_does_not_replace_previous_valid_generation(self):
        self.assertEqual(self.refresh()['outcome'], 'UPDATED')
        previous = shared.current_shared_directory(self.root)
        self.assertIsNotNone(previous)
        docs = fixture(NOW + timedelta(minutes=4))
        docs[shared.FILES[0]]['currencies']['CAD']['Geldpolitik']['observation'] = {'yield_2y': 2.5}
        result = self.refresh(Client(docs, 'b' * 40), NOW + timedelta(minutes=5))
        self.assertEqual(result, {'outcome': 'UNAVAILABLE'})
        self.assertEqual(shared.current_shared_directory(self.root), previous)

    def test_expired_inflation_must_still_prove_its_score_when_coverage_is_zero(self):
        docs = fixture(NOW)
        observation = dict(source="Statistics Canada", series_id="v41690973",
                           source_url="https://www150.statcan.gc.ca/t1/tbl1/en/tv.action?pid=1810000401",
                           value=2., unit="annual percent change", seasonal_adjustment="NSA",
                           reference_period="2025-12", date="2025-12-31", frequency="monthly")
        row = live_data.build_record("Inflation", 0., observation, "FRESH", (NOW - timedelta(hours=2)).isoformat())
        docs[shared.FILES[0]]["currencies"]["CAD"]["Inflation"] = row
        # A previously valid observation may remain in an archive after the
        # hourly check expires. It contributes nothing to the declared count.
        self.assertFalse(live_data.eligible(row, NOW, "Inflation", "CAD")[0])
        self.assertEqual(shared._validate(docs, NOW), NOW)
        row["score"] = 1.
        with self.assertRaises(shared.Invalid):
            shared._validate(docs, NOW)

    def test_display_reuses_in_progress_reader_across_sessions(self):
        poll = shared._DisplayPoll()
        gate = threading.Event()
        def delayed(*, root):
            gate.wait(5)
            return {"outcome": "UNAVAILABLE"}
        with patch.object(shared, "refresh_shared_snapshot", side_effect=delayed) as read:
            try:
                self.assertEqual(poll.poll(wait=0), {"outcome": "PENDING"})
                self.assertTrue(poll.pending())
                self.assertEqual(poll.poll(), {"outcome": "PENDING"})
            finally:
                gate.set()
                self.assertTrue(poll.task[0].wait(3))
            self.assertFalse(poll.pending())
            read.assert_called_once_with(root=live_data.runtime_directory())

    def test_display_failure_stays_visible_until_confirmed_refresh(self):
        poll = shared._DisplayPoll()
        for failure in ("UNAVAILABLE", "INVALID_STATE", "RATE_LIMITED", "TLS_ERROR", "TIMEOUT", "CONNECTION_ERROR"):
            with patch.object(shared, "refresh_shared_snapshot", side_effect=[
                    {"outcome": outcome} for outcome in (failure,"THROTTLED","UNCHANGED","THROTTLED")]):
                self.assertEqual([poll.poll(wait=2)["outcome"] for _ in range(4)],
                                 [failure, failure, "UNCHANGED", "THROTTLED"])

    def test_display_failure_does_not_cross_runtime_roots_or_echo_exceptions(self):
        poll = shared._DisplayPoll()
        with patch.object(shared, "refresh_shared_snapshot", side_effect=[
                RuntimeError("private-test-marker"), {"outcome": "THROTTLED"}]):
            self.assertEqual(poll.poll(wait=2), {"outcome": "UNAVAILABLE"})
            with patch.object(live_data, "runtime_directory", return_value=self.root):
                self.assertEqual(poll.poll(wait=2), {"outcome": "THROTTLED"})

    def test_optional_context_waits_once_per_revision_and_returns_detached_results(self):
        gate = threading.Event()
        calls = []
        @shared.display_context
        def sample_reader(revision):
            calls.append(revision)
            gate.wait(3)
            return {"codes": [revision]}
        try:
            self.assertIsNone(sample_reader("../private"))
            self.assertIsNone(sample_reader("b" * 40))
            self.assertIsNone(sample_reader("b" * 40))
        finally:
            gate.set()
        first = sample_reader("b" * 40)
        first["codes"].clear()
        self.assertEqual(sample_reader("b" * 40), {"codes": ["b" * 40]})
        self.assertEqual(sample_reader("c" * 40), {"codes": ["c" * 40]})
        self.assertEqual(calls, ["b" * 40, "c" * 40])

    def test_eurostat_period_only_frontier_is_strictly_bound_and_has_no_invented_due(self):
        docs=fixture()
        row=docs[shared.FILES[0]]['currencies']['EUR']['GDP']
        row['release_frontier']=frontier('EUR','GDP')
        self.assertEqual(shared._validate(docs,NOW),shared._time(docs[shared.FILES[0]]['completed_at']))
        changes=({'date':'2025-12-30'}, {'latest_date':'2026-01-01'},
                 {'next_due_precision':'official_scheduled_time'}, {'series_id':'other'},
                 {'next_due_at':'2026-02-01T00:00:00+00:00'},
                 {'next_due_at':'2026-02-01T00:00:00+00:00','next_due_precision':'official_scheduled_time'},
                 {'next_due_at':'invalid'}, {'private_key':'secret'})
        for change in changes:
            with self.subTest(change=change):
                bad=copy.deepcopy(docs)
                bad[shared.FILES[0]]['currencies']['EUR']['GDP']['release_frontier'].update(change)
                with self.assertRaises((shared.Invalid,ValueError)): shared._validate(bad,NOW)
        for currency,factor in (('AUD','GDP'),('NZD','GDP')):
            bad=fixture(); f=frontier(currency,factor); f.update(next_due_at=None,next_due_precision=None)
            bad[shared.FILES[0]]['currencies'][currency][factor]['release_frontier']=f
            with self.assertRaises((shared.Invalid,ValueError)): shared._validate(bad,NOW)

    def test_eurostat_record_and_observation_reject_invented_calendar_in_both_transports(self):
        for layer,fields in (('record',{'next_due_at':'2026-02-01T00:00:00+00:00'}),
                ('observation',{'next_due_at':'2026-02-01T00:00:00+00:00'}),
                ('observation',{'next_due_precision':'official_scheduled_time'}),
                ('observation',{'next_due_at':'2026-02-01T00:00:00+00:00',
                                'next_due_precision':'official_scheduled_time'})):
            with self.subTest(layer=layer,fields=fields):
                docs=fixture(); row=docs[shared.FILES[0]]['currencies']['EUR']['GDP']
                (row if layer=='record' else row['observation']).update(fields)
                # No valid observation is needed to reject invented public metadata.
                with self.assertRaises(shared.Invalid): shared._validate(docs,NOW)
                with tempfile.TemporaryDirectory() as tmp:
                    root=Path(tmp)
                    for name,document in docs.items():
                        (root/name).write_text(json.dumps(document))
                    self.assertIsNone(shared.bundled_snapshot_directory(root,root/'runtime'))
                with tempfile.TemporaryDirectory() as tmp:
                    result=shared.refresh_shared_snapshot(now=NOW,root=Path(tmp),client=Client(docs))
                    self.assertNotEqual(result['outcome'],'UPDATED')

    def test_ea21_monthly_floor_requires_exact_identity_month_ends_and_no_deadline(self):
        for factor in ('Inflation', 'Arbeitsmarkt'):
            docs = fixture()
            row = docs[shared.FILES[0]]['currencies']['EUR'][factor]
            row['release_frontier'] = dict(frontier('EUR', factor), date='2025-11-30')
            self.assertEqual(shared._validate(docs, NOW), shared._time(docs[shared.FILES[0]]['completed_at']))
            for change in ({'date': '2025-11-29'}, {'latest_date': '2026-01-01'},
                           {'source': 'other'}, {'series_id': 'other'},
                           {'next_due_at': '2026-02-01T00:00:00+00:00'},
                           {'next_due_precision': 'official_scheduled_time'}):
                with self.subTest(factor=factor, change=change):
                    bad = copy.deepcopy(docs)
                    bad[shared.FILES[0]]['currencies']['EUR'][factor]['release_frontier'].update(change)
                    with self.assertRaises(shared.Invalid):
                        shared._validate(bad, NOW)

    def test_release_frontiers_survive_public_and_bundled_invalid_records(self):
        docs = fixture()
        for currency, factor in shared.FRONTIER_SERIES:
            docs[shared.FILES[0]]['currencies'][currency][factor]['release_frontier'] = frontier(currency, factor)
        self.assertEqual(self.refresh(Client(docs))['outcome'], 'UPDATED')
        public = shared.current_shared_directory(self.root)
        self.assertEqual(json.loads((public / shared.FILES[0]).read_text()), docs[shared.FILES[0]])
        source = self.root / 'source'; source.mkdir()
        for name, value in docs.items(): (source / name).write_text(json.dumps(value))
        with patch.object(shared.requests, 'Session', side_effect=AssertionError('NO_HTTP')):
            bundled = shared.bundled_snapshot_directory(source, self.root)
        self.assertIsNotNone(bundled)
        self.assertEqual(json.loads((bundled / shared.FILES[0]).read_text()), docs[shared.FILES[0]])

    def test_release_frontier_blocks_old_observation_even_without_other_due(self):
        docs = fixture()
        core, status = docs[shared.FILES[0]], docs[shared.FILES[1]]
        at = core['completed_at']
        row = {'factor': 'Arbeitsmarkt', 'score': 100 / 3, 'validation': 'VALID',
               'freshness': 'FRESH', 'checked_at': at, 'last_attempt_at': at,
               'published_at': None, 'next_due_at': None,
               'expires_at': '2026-04-01T00:00:00+00:00',
               'observation': {'date': '2025-11-30', 'value': 4.0, 'checked_at': at,
                               'frequency': 'monthly', 'reference_period': '2025-11',
                               'seasonal_adjustment': 'SA',
                               'source_url': 'https://data.api.abs.gov.au/rest/data/LF/M13.3.1599.20.AUS.M',
                               'unit': 'percent of labour force', 'source': 'ABS',
                               'series_id': 'LF:M13.3.1599.20.AUS.M'},
               'release_frontier': dict(frontier(), date='2025-11-30', latest_date='2025-11-30')}
        core['currencies']['AUD']['Arbeitsmarkt'] = row
        self.assertFalse(live_data.eligible(row, shared._time(at), 'Arbeitsmarkt', 'AUD')[0])
        self.assertEqual(shared._validate(docs, NOW), shared._time(at))
        row['observation'].update(date='2025-12-31', reference_period='2025-12')
        row['release_frontier']['latest_date'] = '2025-12-31'
        self.assertTrue(live_data.eligible(row, shared._time(at), 'Arbeitsmarkt', 'AUD')[0])
        core.update(status='PARTIAL', eligible_factors=1)
        status['last_run_status'] = 'PARTIAL'
        status['components']['live_core'].update(status='PARTIAL', eligible_factors=1)
        self.assertEqual(shared._validate(docs, NOW), shared._time(at))
        for invalid in (None, '', NOW.isoformat(), '2026-01-10T11:59:00'):
            bad = copy.deepcopy(docs)
            bad[shared.FILES[0]]['currencies']['AUD']['Arbeitsmarkt']['observation']['checked_at'] = invalid
            with self.assertRaises(shared.Invalid):
                shared._validate(bad, NOW)


    def test_abs_outage_expiry_is_immutable_in_bundled_and_shared_updates(self):
        def batch(at, row):
            docs = fixture(at)
            core, status = (docs[name] for name in shared.FILES[:2])
            core['currencies']['AUD']['Arbeitsmarkt'] = row
            core.update(status='PARTIAL', eligible_factors=1)
            status['last_run_status'] = 'PARTIAL'
            status['components']['live_core'].update(status='PARTIAL', eligible_factors=1)
            # Both versions are valid in isolation. Only the prior receipt can reveal the change.
            self.assertEqual(shared._validate(docs, at), at)
            for name, value in docs.items():
                (checkout / name).write_text(json.dumps(value))
            return docs

        checkout = self.root / 'checkout'
        checkout.mkdir()
        obs = dict(date='2025-12-31', reference_period='2025-12', value=4.0, checked_at=NOW.isoformat(),
                   frequency='monthly', seasonal_adjustment='SA', unit='percent of labour force',
                   source='ABS', series_id='LF:M13.3.1599.20.AUS.M',
                   source_url='https://data.api.abs.gov.au/rest/data/LF/M13.3.1599.20.AUS.M')
        prior = live_data.build_record('Arbeitsmarkt', 100 / 3, obs, 'FRESH', NOW.isoformat(), currency='AUD')
        self.assertEqual(self.refresh(Client(batch(NOW, prior)))['outcome'], 'UPDATED')
        later = NOW + timedelta(minutes=6)
        carried = dict(prior, last_attempt_at=later.isoformat(), last_error='SOURCE_UNAVAILABLE')
        unchanged = batch(later, carried)
        self.assertIsNotNone(shared.bundled_snapshot_directory(checkout, self.root))
        expiry = shared._time(prior['expires_at'])
        changed = batch(later, dict(carried, expires_at=(expiry - timedelta(minutes=1)).isoformat()))
        self.assertIsNone(shared.bundled_snapshot_directory(checkout, self.root))
        self.assertEqual(self.refresh(Client(changed, 'b' * 40), later)['outcome'], 'UNAVAILABLE')
        self.assertEqual(shared.current_shared_directory(self.root).name, COMMIT)
        self.assertEqual(self.refresh(Client(unchanged, 'c' * 40), later + timedelta(minutes=6))['outcome'], 'UPDATED')

    def test_release_frontier_exact_public_schema_and_identity(self):
        docs = fixture()
        core = docs[shared.FILES[0]]
        core['currencies']['AUD']['Arbeitsmarkt']['release_frontier'] = frontier()
        self.assertEqual(shared._validate(docs, NOW), shared._time(core['completed_at']))
        changes = {
            'private field': lambda d: d['release_frontier'].update(private_key='secret'),
            'nested field': lambda d: d['release_frontier'].update(source={'private': 'secret'}),
            'wrong source': lambda d: d['release_frontier'].update(source='Other'),
            'wrong series': lambda d: d['release_frontier'].update(series_id='OTHER'),
            'missing latest': lambda d: d['release_frontier'].pop('latest_date'),
            'malformed reference': lambda d: d['release_frontier'].update(date='2026-01-99'),
            'non-ISO reference': lambda d: d['release_frontier'].update(date='2026-1-1'),
            'future reference': lambda d: d['release_frontier'].update(date='2026-01-11', latest_date='2026-01-11'),
            'future latest': lambda d: d['release_frontier'].update(latest_date='2026-01-11'),
            'latest before reference': lambda d: d['release_frontier'].update(date='2026-01-02'),
            'naive due': lambda d: d['release_frontier'].update(next_due_at='2026-01-09T00:00:00'),
            'non-UTC due': lambda d: d['release_frontier'].update(next_due_at='2026-01-09T01:00:00+01:00'),
            'unknown precision': lambda d: d['release_frontier'].update(next_due_precision='secret'),
            'wrong currency': lambda d: d['currencies']['NZD'].__setitem__('Arbeitsmarkt', d['currencies']['AUD']['Arbeitsmarkt']),
            'wrong factor': lambda d: d['currencies']['AUD'].__setitem__('GDP', d['currencies']['AUD']['Arbeitsmarkt']),
        }
        for label, mutation in changes.items():
            with self.subTest(label=label):
                bad = copy.deepcopy(docs)
                mutation(bad[shared.FILES[0]] if label in {'wrong currency', 'wrong factor'} else bad[shared.FILES[0]]['currencies']['AUD']['Arbeitsmarkt'])
                with self.assertRaises((shared.Invalid, ValueError)):
                    shared._validate(bad, NOW)
        bad = copy.deepcopy(docs)
        bad[shared.FILES[0]]['currencies']['AUD']['Arbeitsmarkt']['release_frontier']['private_key'] = 'secret'
        with tempfile.TemporaryDirectory() as root:
            self.assertEqual(shared.refresh_shared_snapshot(NOW, root, Client(bad)), {'outcome': 'UNAVAILABLE'})
            self.assertIsNone(shared.current_shared_directory(root))
    def test_canonical_owner_is_taken_only_from_the_fixed_project_response(self):
        for value in (None, '', 'https://example.invalid/repos/a/forex-dashboard/git/refs/heads/main',
                      'https://api.github.com/repos/../forex-dashboard/git/refs/heads/main',
                      'https://api.github.com/repos/a/forex-dashboard/git/refs/heads/main?extra=1',
                      'https://api.github.com/repos/a/another/git/refs/heads/main'):
            with self.subTest(value=value), tempfile.TemporaryDirectory() as root:
                client = Client()
                ref = json.loads(client.responses[0].raw)
                ref['url'] = value
                client.responses[0] = Response(ref)
                self.assertEqual(shared.refresh_shared_snapshot(NOW, root, client)['outcome'], 'UNAVAILABLE')
                self.assertEqual(len(client.calls), 1)
                self.assertRegex(client.calls[0][0], r'^https://api[.]github[.]com/repositories/[0-9]+/git/ref/heads/main$')

    def test_context_is_pinned_before_and_after_first_poll(self):
        client = shared.requests.Session()
        self.addCleanup(client.close)
        for file in ('cot_context.json', 'research_data/ecb_daily.json'):
            with patch.object(shared, '_public_raw_base', None):
                self.assertEqual(shared.context_url(client, COMMIT, file),
                                 shared.PROJECT_API + '/contents/' + file + '?ref=' + COMMIT)
                self.assertEqual(client.headers['Accept'], 'application/vnd.github.raw+json')
            base = 'https://raw.githubusercontent.com/fixture/forex-dashboard/'
            with patch.object(shared, '_public_raw_base', base):
                self.assertEqual(shared.context_url(client, COMMIT, file), base + COMMIT + '/' + file)
                for revision, name in [(COMMIT, '../other'), ('main', file), (COMMIT, file + '?extra')]:
                    with self.assertRaises(shared.Invalid):
                        shared.context_url(client, revision, name)

    def test_exact_pinned_urls_transport_and_unchanged_bytes(self):
        docs = fixture(); client = Client(docs)
        self.assertEqual(self.refresh(client)['outcome'], 'UPDATED')
        path = shared.current_shared_directory(self.root)
        self.assertEqual(path.name, COMMIT)
        for name in shared.FILES:
            self.assertEqual(json.loads((path / name).read_text()), docs[name])
        self.assertEqual([u for u, _ in client.calls], [shared.REF_URL] + ['https://raw.githubusercontent.com/fixture/forex-dashboard/' + COMMIT + '/' + n for n in shared.FILES])
        for _, kw in client.calls:
            self.assertFalse(kw['allow_redirects']); self.assertTrue(kw['stream']); self.assertTrue(kw['verify'])
    def test_new_completion_cannot_forget_a_previous_treasury_conflict(self):
        from test_live_data import treasury_fixture
        before = fixture(NOW)
        initial = before[shared.FILES[0]]['currencies']['USD']['Geldpolitik']
        initial.update(treasury_conflict={'date': '2026-01-08', 'tenors': [2]},
                       release_frontier=live_data._yield_frontier('USD', '2026-01-08', NOW))
        self.assertEqual(self.refresh(Client(before))['outcome'], 'UPDATED')
        for index, day in enumerate(('2026-01-08', '2026-01-07', '2026-01-09'), 1):
            at = NOW + timedelta(minutes=6 * index)
            docs = fixture(at)
            core, status, policies = (docs[name] for name in shared.FILES)
            core['currencies']['USD']['Geldpolitik'] = live_data.build_record(
                'Geldpolitik', 100 / 3, treasury_fixture(day, 4., 4.), 'FRESH', at.isoformat())
            core.update(status='PARTIAL', eligible_factors=1)
            policies['USD']['rate'] = 4.
            status['last_run_status'] = 'PARTIAL'
            status['components']['live_core'].update(status='PARTIAL', eligible_factors=1)
            shared._validate(docs, at)
            checkout = self.root / 'checkout'
            checkout.mkdir(exist_ok=True)
            for name, value in docs.items():
                (checkout / name).write_text(json.dumps(value))
            self.assertEqual(shared.bundled_snapshot_directory(checkout, self.root) is not None, index == 3)
            result = self.refresh(Client(docs, str(index) * 40), at)
            self.assertEqual(result['outcome'], 'UPDATED' if index == 3 else 'UNAVAILABLE')

    def _inflation_row(self, currency, when, asset='123'):
        from official_hicp import BFS_ASSET_BASE, BFS_HICP_TITLE
        from official_inflation import ABS_URL
        floor = frontier(currency, 'Inflation')
        obs = dict(source=floor['source'], series_id=floor['series_id'], date=floor['date'],
                   reference_period=floor['date'][:7], checked_at=when.isoformat(), frequency='monthly', value=2.)
        if currency == 'CHF':
            obs.update(source_url=BFS_ASSET_BASE + asset + '/master', source_title=BFS_HICP_TITLE,
                       license='OPEN-BY', redistribution_status='permitted_with_attribution', is_estimate=False,
                       seasonal_adjustment='NSA', unit='annual percent change', published_at=floor['published_at'])
        else:
            obs.update(source_url=ABS_URL, unit='percent_yoy', seasonal_adjustment='unadjusted',
                       next_due_at='2026-01-21T00:30:00+00:00')
        row = live_data.build_record('Inflation', 0., obs, 'FRESH', when.isoformat(), currency=currency)
        # During this deployment the writer must still use the old schema.
        self.assertNotIn('release_frontier', row)
        row['release_frontier'] = dict(floor, next_due_at=obs.get('next_due_at'))
        return row

    def test_inflation_readers_check_both_clocks_with_and_without_saved_frontier(self):
        for saved in (False, True):
            original = self._inflation_row('AUD', NOW)
            if not saved:
                original.pop('release_frontier')
            self.assertTrue(live_data.eligible(original, NOW, 'Inflation', 'AUD')[0])
            for bad in ('2026-01-08 02:00:00+00:00', '2026-01-08T02:00:00-00:00',
                        '2026-01-08T02:00:00.0000000+00:00'):
                with self.subTest(saved=saved, bad=bad):
                    later = bad.replace('2026-01-08', '2026-01-21')
                    self.assertFalse(live_data.eligible(dict(original, next_due_at=later), NOW, 'Inflation', 'AUD')[0])
                    docs = fixture(NOW)
                    row = copy.deepcopy(original)
                    row['observation']['published_at'] = bad
                    docs[shared.FILES[0]]['currencies']['AUD']['Inflation'] = row
                    # A zero reported count cannot hide the malformed original.
                    with self.assertRaises(shared.Invalid):
                        shared._validate(docs, NOW)

    def test_inflation_months_need_both_clocks_and_the_current_reader(self):
        for saved in (True, False):
            currencies = {code: {'Inflation': self._inflation_row(code, NOW)} for code in ('AUD', 'CHF')}
            if not saved:
                for rows in currencies.values():
                    rows['Inflation'].pop('release_frontier', None)
            data = {'currencies': currencies, 'completed_at': NOW.isoformat()}
            original = copy.deepcopy(data)
            expected = tuple(datetime.strptime(row['Inflation']['observation']['date'], '%Y-%m-%d').strftime('%m.%Y')
                             for row in currencies.values())
            self.assertEqual(shared.confirmed_inflation_months(data, NOW), expected)
            with patch.object(shared, '_check_inflation_transition', side_effect=shared.Invalid):
                self.assertIsNone(shared.confirmed_inflation_months(data, NOW))
            for invalid in (None, '', NOW.replace(tzinfo=None), NOW - timedelta(seconds=1), NOW + timedelta(hours=1)):
                self.assertIsNone(shared.confirmed_inflation_months(data, invalid))
            self.assertEqual(data, original)
            for code in ('AUD', 'CHF'):
                for key in ('date', 'checked_at', 'reference_period', 'series_id'):
                    broken = copy.deepcopy(data)
                    broken['currencies'][code]['Inflation']['observation'][key] = 'unverified'
                    self.assertIsNone(shared.confirmed_inflation_months(broken, NOW))

    def _assert_inflation_transition(self, currency, first, second, allowed):
        def batch(when, row):
            docs = fixture(when)
            core, status = (docs[name] for name in shared.FILES[:2])
            core['currencies'][currency]['Inflation'] = row
            if row['validation'] == 'VALID':
                core.update(status='PARTIAL', eligible_factors=1)
                status['last_run_status'] = 'PARTIAL'
                status['components']['live_core'].update(status='PARTIAL', eligible_factors=1)
            # Only the transition should be able to fail, not either snapshot by itself.
            self.assertEqual(shared._validate(docs, when), when)
            return docs

        later = NOW + timedelta(minutes=6)
        previous, candidate = batch(NOW, first), batch(later, second)
        with tempfile.TemporaryDirectory() as work:
            root = Path(work)
            self.assertEqual(shared.refresh_shared_snapshot(NOW, root, Client(previous))['outcome'], 'UPDATED')
            checkout = root / 'checkout'
            checkout.mkdir()
            for name, value in candidate.items():
                (checkout / name).write_text(json.dumps(value))
            self.assertEqual(shared.bundled_snapshot_directory(checkout, root) is not None, allowed)
            result = shared.refresh_shared_snapshot(later, root, Client(candidate, 'b' * 40))
            self.assertEqual(result['outcome'], 'UPDATED' if allowed else 'UNAVAILABLE')
            active = shared.current_shared_directory(root)
            self.assertEqual(active.name, 'b' * 40 if allowed else COMMIT)

    def test_inflation_upgrade_is_optional_until_a_floor_is_known(self):
        for currency in ('AUD', 'CHF'):
            first = self._inflation_row(currency, NOW)
            second = self._inflation_row(currency, NOW + timedelta(minutes=6))
            for before, after in ((False, False), (False, True), (True, False), (True, True)):
                with self.subTest(currency=currency, before=before, after=after):
                    left, right = copy.deepcopy(first), copy.deepcopy(second)
                    if not before:
                        left.pop('release_frontier')
                    if not after:
                        right.pop('release_frontier')
                    self._assert_inflation_transition(currency, left, right, not before or after)

    def test_inflation_floor_cannot_retreat_even_during_an_outage(self):
        for currency in ('AUD', 'CHF'):
            first = self._inflation_row(currency, NOW)
            blocked = fixture(NOW + timedelta(minutes=6))[shared.FILES[0]]['currencies'][currency]['Inflation']
            floor = first['release_frontier']
            if currency == 'AUD':
                invalid = (dict(date='2025-10-01', latest_date='2025-10-01'),
                           dict(next_due_at=None), dict(next_due_at='2026-01-22T00:30:00+00:00'))
                valid = dict(next_due_at='2026-01-20T00:30:00+00:00')
            else:
                invalid = (dict(date='2025-10-31', latest_date='2025-10-31'),
                           dict(published_at='2025-12-03T07:29:00+00:00'))
                valid = dict(published_at='2025-12-03T07:31:00+00:00')
            self._assert_inflation_transition(currency, first, blocked, False)
            legacy = copy.deepcopy(first)
            legacy.pop('release_frontier')
            for change in (*invalid, valid):
                with self.subTest(currency=currency, change=change):
                    row = dict(blocked, release_frontier=dict(floor, **change))
                    self._assert_inflation_transition(currency, first, row, change == valid)
                    self._assert_inflation_transition(currency, legacy, row, change == valid)
            later = '2025-12-01' if currency == 'AUD' else '2025-12-31'
            successor = dict(floor, date=later, latest_date=later, next_due_at=None)
            if currency == 'CHF':
                successor['published_at'] = '2026-01-08T07:30:00+00:00'
            self._assert_inflation_transition(currency, first, dict(blocked, release_frontier=successor), True)

    def test_swiss_hold_needs_a_new_verified_read_of_the_permitted_file(self):
        at = NOW.isoformat()
        later = NOW + timedelta(minutes=6)
        original = self._inflation_row('CHF', NOW)
        pending = dict(score=None, observation={}, validation='UNVERIFIED',
                       last_attempt_at=at, reason=live_data._SWISS_PENDING, pending_hicp_asset='124',
                       release_frontier=original['release_frontier'])
        excluded = dict(score=None, observation={}, validation='UNVERIFIED',
                        last_attempt_at=at, reason=live_data._SWISS_INTERRUPTED, excluded_hicp_asset='123',
                        release_frontier=original['release_frontier'])
        unresolved = dict(score=None, observation={}, validation='UNVERIFIED',
                          last_attempt_at=at, reason=live_data._SWISS_UNKNOWN, unresolved_hicp=True)
        legacy = copy.deepcopy(original)
        legacy.pop('release_frontier')
        self._assert_inflation_transition('CHF', legacy, pending, True)
        no_history = dict(pending)
        no_history.pop('release_frontier')
        self._assert_inflation_transition('CHF', legacy, no_history, False)
        for first in (pending, excluded, unresolved):
            for asset in ('123', '124', '125'):
                for evidence in (True, False):
                    with self.subTest(hold=first['reason'], asset=asset, evidence=evidence):
                        row = self._inflation_row('CHF', later, asset)
                        if not evidence:
                            row.pop('release_frontier')
                        allowed = evidence and (first is pending and asset == '124'
                                                or first is excluded and asset != '123')
                        self._assert_inflation_transition('CHF', first, row, allowed)
            self._assert_inflation_transition('CHF', first, first, True)
        self._assert_inflation_transition('CHF', pending, self._inflation_row('CHF', NOW, '124'), False)
        self._assert_inflation_transition('CHF', pending, dict(self._inflation_row('CHF', later, '124'),
                                                               last_error='SOURCE_UNAVAILABLE'), False)
        self._assert_inflation_transition('CHF', pending, dict(pending, pending_hicp_asset='125'), False)
        self._assert_inflation_transition('CHF', excluded, pending, True)
        self._assert_inflation_transition('CHF', excluded, dict(pending, pending_hicp_asset='123'), False)

    def test_bridge_never_emits_the_new_inflation_fields_or_rewrites_a_successor_cache(self):
        path = self.root / 'offline.json'
        for cc in ('CHF', 'AUD'):
            row = self._inflation_row(cc, NOW)
            prior = copy.deepcopy(row)
            prior.pop('release_frontier')
            for status, value in (('VALID', 0.), ('SOURCE_UNAVAILABLE', None), ('UNVERIFIED', None)):
                built = live_data.build_record('Inflation', value, prior['observation'] if value == 0. else {},
                                               'FRESH', NOW.isoformat(), previous=prior, validation=status, currency=cc)
                self.assertNotIn('release_frontier', built)
            core = fixture(NOW)[shared.FILES[0]]
            core['currencies'][cc]['Inflation'] = row
            path.write_text(json.dumps(core))
            original = path.read_bytes()
            with self.assertRaisesRegex(RuntimeError, '^NEW_RELEASE_STATE_REQUIRES_UPDATED_COLLECTOR$'):
                live_data.collect(None, path)
            self.assertEqual(path.read_bytes(), original)
        for marker in ('pending_hicp_asset', 'excluded_hicp_asset', 'unresolved_hicp',
                       'hicp_reservation', 'hicp_discovery', 'hicp_initializing'):
            core = fixture(NOW)[shared.FILES[0]]
            target = core if marker.startswith('hicp_') else core['currencies']['CHF']['Inflation']
            target[marker] = True if marker in ('unresolved_hicp', 'hicp_initializing') else '123'
            path.write_text(json.dumps(core))
            original = path.read_bytes()
            with self.assertRaisesRegex(RuntimeError, '^NEW_RELEASE_STATE_REQUIRES_UPDATED_COLLECTOR$'):
                live_data.collect(None, path)
            self.assertEqual(path.read_bytes(), original)


    def test_persistent_poll_and_sha_change_rollback(self):
        self.assertEqual(self.refresh()['outcome'], 'UPDATED')
        client = Client(); self.assertEqual(self.refresh(client, NOW + timedelta(seconds=299))['outcome'], 'THROTTLED'); self.assertEqual(client.calls, [])
        client = Client(); self.assertEqual(self.refresh(client, NOW + timedelta(minutes=5))['outcome'], 'UNCHANGED'); self.assertEqual(len(client.calls), 1)
        client = Client(commit='b' * 40); self.assertEqual(self.refresh(client, NOW + timedelta(minutes=10))['outcome'], 'OLDER')
        newer = fixture(NOW + timedelta(minutes=14)); self.assertEqual(self.refresh(Client(newer, 'c' * 40), NOW + timedelta(minutes=15))['outcome'], 'UPDATED')
        self.assertEqual(shared.current_shared_directory(self.root).name, 'c' * 40)
    def test_schema_mutations_fail_closed(self):
        mutations = [lambda d: d[shared.FILES[0]].update(model_version='OTHER'),
                     lambda d: d[shared.FILES[0]].update(completed_at=(NOW + timedelta(days=1)).isoformat()),
                     lambda d: d[shared.FILES[0]]['currencies']['JPY'].pop('PMI'),
                     lambda d: d[shared.FILES[0]].update(private_key='secret'),
                     lambda d: d[shared.FILES[1]]['components']['live_core'].update(eligible_factors=1),
                     lambda d: d[shared.FILES[2]]['JPY'].update(private_key='secret')]
        for mutation in mutations:
            with self.subTest(mutation=mutation):
                docs = fixture(); mutation(docs)
                with tempfile.TemporaryDirectory() as root:
                    result = shared.refresh_shared_snapshot(NOW, root, Client(docs))
                    self.assertEqual(result, {'outcome': 'UNAVAILABLE'})
                    self.assertIsNone(shared.current_shared_directory(root))
    def test_duplicate_json_nan_oversize_redirect_auth(self):
        for response in [Response(b'{"x":1,"x":2}'), Response(b'{"x":NaN}'), Response(b'x' * (shared.MAX_BYTES + 1)), Response(status=302), Response(status=401)]:
            with tempfile.TemporaryDirectory() as root:
                client = Client(); client.responses[0] = response
                self.assertEqual(shared.refresh_shared_snapshot(NOW, root, client)['outcome'], 'UNAVAILABLE')
                self.assertEqual(len(client.calls), 1)
                self.assertTrue(response.closed)
    def test_rate_limits_persist_header_deadline(self):
        for status in (403, 429):
            with tempfile.TemporaryDirectory() as root:
                client = Client(); client.responses[0] = Response(status=status, headers={'Retry-After': '900', 'X-RateLimit-Reset': str(int(NOW.timestamp()) + 1200)})
                self.assertEqual(shared.refresh_shared_snapshot(NOW, root, client)['outcome'], 'RATE_LIMITED')
                other = Client(); self.assertEqual(shared.refresh_shared_snapshot(NOW + timedelta(minutes=19), root, other)['outcome'], 'THROTTLED'); self.assertFalse(other.calls)
                state = json.loads((Path(root) / '.shared-poll.json').read_text()); self.assertEqual(state['next_poll_at'], (NOW + timedelta(minutes=20)).isoformat())
    def test_corrupt_and_future_markers_never_call(self):
        for raw in ('bad', json.dumps({'attempted_at': (NOW + timedelta(minutes=1)).isoformat(), 'next_poll_at': (NOW + timedelta(minutes=6)).isoformat()})):
            (self.root / '.shared-poll.json').write_text(raw)
            client = Client(); self.assertEqual(self.refresh(client)['outcome'], 'INVALID_STATE'); self.assertFalse(client.calls)
    def test_failed_download_preserves_old_generation(self):
        self.refresh(); original = (self.root / '.shared-current.json').read_bytes()
        for index in range(4):
            client = Client(fixture(NOW + timedelta(minutes=4)), 'b' * 40); client.responses[index] = Response(status=500)
            self.refresh(client, NOW + timedelta(minutes=5 * (index + 1)))
            self.assertEqual((self.root / '.shared-current.json').read_bytes(), original)
    def test_bad_payload_can_be_superseded_only_by_a_strictly_newer_complete_bundle(self):
        for name in shared.FILES:
            for missing in (False, True):
                with self.subTest(name=name, missing=missing), tempfile.TemporaryDirectory() as work:
                    root = Path(work)
                    def poll(index, docs, commit):
                        return shared.refresh_shared_snapshot(NOW + timedelta(minutes=index * 5), root,
                                                              Client(docs, commit))["outcome"]
                    self.assertEqual(poll(0, fixture(), COMMIT), "UPDATED")
                    path = shared.current_shared_directory(root)
                    if missing:
                        (path/name).unlink()
                    else:
                        (path/name).write_text("{}")
                    self.assertIsNone(shared.current_shared_directory(root))
                    pointer = (root/".shared-current.json").read_bytes()
                    self.assertEqual(poll(1, fixture(), COMMIT), "INVALID_STATE")
                    self.assertEqual(poll(2, fixture(), "b"*40), "INVALID_STATE")
                    self.assertEqual(poll(3, fixture(NOW - timedelta(hours=1)), "c"*40), "INVALID_STATE")
                    invalid = fixture(NOW + timedelta(minutes=19))
                    invalid[shared.FILES[0]]["model_version"] = "invalid"
                    self.assertEqual(poll(4, invalid, "d"*40), "UNAVAILABLE")
                    self.assertEqual((root/".shared-current.json").read_bytes(), pointer)
                    self.assertIsNone(shared.current_shared_directory(root))
                    self.assertEqual(poll(5, fixture(NOW + timedelta(minutes=24)), "e"*40), "UPDATED")
                    self.assertEqual(shared.current_shared_directory(root).name, "e"*40)
                    if missing:
                        self.assertFalse((path/name).exists())
                    else:
                        self.assertEqual((path/name).read_text(), "{}")

    def test_recovery_refuses_ambiguous_time_hash_path_or_symlink(self):
        for change in ("time", "hash", "alias", "link", "future"):
            with self.subTest(change=change), tempfile.TemporaryDirectory() as work:
                root = Path(work)
                shared.refresh_shared_snapshot(NOW, root, Client())
                path = shared.current_shared_directory(root)
                manifest = json.loads((path/"manifest.json").read_text())
                pointer = root/".shared-current.json"
                if change == "time":
                    manifest["completed_at"] = NOW.isoformat()
                elif change == "hash":
                    manifest["hashes"][shared.FILES[0]] = "invalid"
                elif change == "alias":
                    pointer.write_text(json.dumps({"commit": "../other", "completed_at": NOW.isoformat()}))
                elif change == "future":
                    manifest["completed_at"] = (NOW + timedelta(days=1)).isoformat()
                    pointer.write_text(json.dumps({"commit": COMMIT, "completed_at": manifest["completed_at"]}))
                else:
                    file = path/shared.FILES[0]
                    file.unlink()
                    file.symlink_to(root/"absent")
                (path/"manifest.json").write_text(json.dumps(manifest))
                before = pointer.read_bytes()
                other = Client(fixture(NOW + timedelta(minutes=4)), "b"*40)
                self.assertEqual(shared.refresh_shared_snapshot(NOW + timedelta(minutes=5), root, other)["outcome"],
                                 "INVALID_STATE")
                self.assertEqual(pointer.read_bytes(), before)
                self.assertEqual(len(other.calls), 1)

    def test_poll_warning_survives_restart_and_cross_process_recovery_clears_it(self):
        for response, code in ((Response(status=429, headers={"Retry-After": "600"}), "RATE_LIMITED"),
                               (Response(b"not-json"), "UNAVAILABLE"),
                               (shared.requests.exceptions.SSLError("private-marker"), "TLS_ERROR"),
                               (shared.requests.exceptions.ConnectTimeout("private-marker"), "TIMEOUT"),
                               (shared.requests.exceptions.ReadTimeout("private-marker"), "TIMEOUT"),
                               (shared.requests.exceptions.ConnectionError("private-marker"), "CONNECTION_ERROR"),
                               (OSError("private-marker"), "UNAVAILABLE")):
            with self.subTest(code=code), tempfile.TemporaryDirectory() as work:
                root = Path(work)
                client = Client()
                client.responses[0] = response
                outcome = shared.refresh_shared_snapshot(NOW, root, client)
                self.assertEqual(outcome["outcome"], code)
                self.assertNotIn("private-marker", (root/".shared-health.json").read_text())
                blocked = Client()
                with patch.object(live_data, "runtime_directory", return_value=root):
                    reader = shared._DisplayPoll()
                    original = shared.refresh_shared_snapshot
                    with patch.object(shared, "refresh_shared_snapshot",
                                      side_effect=lambda root: original(NOW + timedelta(minutes=1), root, blocked)):
                        self.assertEqual(reader.poll(wait=2), {"outcome": code})
                    self.assertFalse(blocked.calls)
                    self.assertEqual(original(NOW + timedelta(minutes=11), root, Client())["outcome"], "UPDATED")
                    with patch.object(shared, "refresh_shared_snapshot",
                                      side_effect=lambda root: original(NOW + timedelta(minutes=12), root, blocked)):
                        self.assertEqual(reader.poll(wait=2), {"outcome": "THROTTLED"})
                    self.assertFalse(blocked.calls)

    def test_failed_transport_never_replaces_verified_generation_or_retries_early(self):
        for exc, category in ((shared.requests.exceptions.SSLError, "TLS_ERROR"),
                              (shared.requests.exceptions.ConnectTimeout, "TIMEOUT"),
                              (shared.requests.exceptions.ConnectionError, "CONNECTION_ERROR")):
            for index in range(4):
                with self.subTest(category=category, index=index), tempfile.TemporaryDirectory() as work:
                    root = Path(work)
                    original = shared.refresh_shared_snapshot(NOW, root, Client())
                    self.assertEqual(original["outcome"], "UPDATED")
                    previous = shared.current_shared_directory(root)
                    client = Client(commit="e" * 40)
                    client.responses[index] = exc("private-marker")
                    at = NOW + timedelta(minutes=5)
                    result = shared.refresh_shared_snapshot(at, root, client)
                    self.assertEqual(result, {"outcome": category})
                    self.assertEqual(len(client.calls), index + 1)
                    self.assertEqual(shared.current_shared_directory(root), previous)
                    stopped = shared.refresh_shared_snapshot(at + timedelta(seconds=299), root, client)
                    self.assertEqual(stopped, {"outcome": "THROTTLED", "last_check": category})
                    self.assertEqual(len(client.calls), index + 1)
                    for file in root.glob("*.json"):
                        self.assertNotIn(b"private-marker", file.read_bytes())

    def test_health_metadata_cannot_change_schedule_or_expose_raw_details(self):
        self.refresh()
        file = self.root/".shared-health.json"
        marker = self.root/".shared-poll.json"
        original = marker.read_bytes()
        for state in ({"attempted_at": NOW.isoformat(), "state": "private-marker"},
                      {"attempted_at": (NOW-timedelta(seconds=1)).isoformat(), "state": "UNAVAILABLE"},
                      {"attempted_at": NOW.isoformat(), "state": "UNAVAILABLE", "note": "private-marker"}):
            file.write_text(json.dumps(state))
            other = Client()
            self.assertEqual(self.refresh(other, NOW + timedelta(seconds=299)), {"outcome": "THROTTLED"})
            self.assertEqual(marker.read_bytes(), original)
            self.assertFalse(other.calls)
        file.unlink()
        file.symlink_to(marker)
        self.assertEqual(self.refresh(now=NOW + timedelta(seconds=299)), {"outcome": "THROTTLED"})
        self.assertEqual(self.refresh(now=NOW + timedelta(seconds=300))["outcome"], "UNCHANGED")
        self.assertFalse(file.is_symlink())

    def test_symlinked_reservation_cannot_trigger_requests(self):
        (self.root/".shared-poll.json").symlink_to(self.root/"missing")
        client = Client()
        self.assertEqual(self.refresh(client), {"outcome": "INVALID_STATE"})
        self.assertFalse(client.calls)

    def test_hash_tampering_and_path_traversal_fail(self):
        self.refresh(); path = shared.current_shared_directory(self.root)
        (path / shared.FILES[0]).write_text('{}'); self.assertIsNone(shared.current_shared_directory(self.root))
        (self.root / '.shared-current.json').write_text(json.dumps({'commit': '../outside', 'completed_at': NOW.isoformat()}))
        self.assertIsNone(shared.current_shared_directory(self.root))
    def test_poll_reservation_precedes_get_and_concurrent_call(self):
        entered = threading.Event(); proceed = threading.Event(); client = Client(); original = client.get
        def get(url, **kw):
            self.assertTrue((self.root / '.shared-poll.json').exists())
            entered.set(); proceed.wait(3)
            return original(url, **kw)
        client.get = get
        result = []; thread = threading.Thread(target=lambda: result.append(self.refresh(client))); thread.start()
        self.assertTrue(entered.wait(3)); second = Client(); self.assertEqual(self.refresh(second)['outcome'], 'BUSY'); self.assertFalse(second.calls)
        proceed.set(); thread.join(3); self.assertEqual(result[0]['outcome'], 'UPDATED')
    def test_crash_before_pointer_recovers_same_immutable_generation(self):
        real = shared._atomic
        def crash(path, value):
            if path.name == '.shared-current.json':
                raise OSError('simulated')
            real(path, value)
        with patch.object(shared, '_atomic', side_effect=crash):
            self.assertEqual(self.refresh()['outcome'], 'UNAVAILABLE')
        self.assertIsNone(shared.current_shared_directory(self.root))
        self.assertEqual(self.refresh(now=NOW + timedelta(minutes=5))['outcome'], 'UPDATED')
    def test_bound_daily_summaries_and_unknown_nested_fields(self):
        docs = fixture(); status = docs[shared.FILES[1]]
        status['mode'] = 'daily'
        status['last_run_status'] = 'PARTIAL'
        status['components']['snapshots'] = {'status': 'SUCCESS', 'attempted': 0, 'written': 0, 'updated': 0, 'skipped': 0, 'errors': 0, 'issues': [], 'currencies': {'status': 'SUCCESS'}, 'pairs': {'status': 'SUCCESS'}}
        status['components']['outcomes'] = {'status': 'SUCCESS', 'issues': []}
        status['providers'] = {'api.bls.gov': {'outcomes_this_run': {'TLS_ERROR': 1, 'HTTP_418': 1}, 'retry_after_at': (NOW + timedelta(hours=1)).isoformat()}}
        self.assertEqual(self.refresh(Client(docs))['outcome'], 'UPDATED')
        for mutate in [lambda d: d[shared.FILES[1]]['components']['live_core'].pop('completed_at'),
                       lambda d: d[shared.FILES[1]]['components']['live_core'].update(completed_at=NOW.isoformat()),
                       lambda d: d[shared.FILES[2]]['JPY'].update(instrument={'secret': 'x'}),
                       lambda d: d[shared.FILES[0]].update(bls_provider_status={'Inflation': {'proof': {'private': 'x'}}})]:
            bad = copy.deepcopy(docs); mutate(bad)
            with self.assertRaises((shared.Invalid, ValueError)):
                shared._validate(bad, NOW)

    def test_yield_metadata_rejects_unknown_text_but_keeps_legacy_placeholders(self):
        for code in ('GBP', 'CHF', 'AUD', 'NZD'):
            docs = fixture(NOW)
            row = docs[shared.FILES[0]]['currencies'][code]['Geldpolitik']
            row.update(reason=live_data._YIELD_REASONS[0],
                       observation=dict(frequency='daily', source='', date=None,
                                        policy_rate=2., yield_2y=None, unit='percent per annum',
                                        policy_verified_at=NOW.isoformat(), needs_hourly_check=True))
            shared._validate(docs, NOW)
            for target, key in ((row, 'reason'), (row, 'last_error'), (row['observation'], 'source'),
                                (row['observation'], 'reference_period'), (row['observation'], 'period_label')):
                with self.subTest(code=code, key=key), patch.dict(target, {key: 'UntrustedQuoteLabel'}):
                    with self.assertRaises(shared.Invalid):
                        shared._validate(docs, NOW)

    def test_valid_policy_rate_and_unit_consistency(self):
        docs = fixture(); core, status, policies = [docs[n] for n in shared.FILES]
        at = core['completed_at']
        row = {'factor': 'Geldpolitik', 'score': 0.0, 'validation': 'VALID', 'freshness': 'FRESH', 'checked_at': at,
               'last_attempt_at': at, 'published_at': None, 'next_due_at': None, 'expires_at': '2026-01-20T00:00:00+00:00',
               'observation': {'date': '2026-01-09', 'policy_rate': 3.0, 'yield_2y': 3.0,
                               'unit': 'percent per annum', 'frequency': 'daily',
                               'source': 'US Treasury nominal 2Y constant maturity',
                               'series_id': 'BC_2YEAR (FRED equivalent DGS2)',
                               'source_url': TREASURY_XML_URL + '?data=daily_treasury_yield_curve'}}
        core['currencies']['USD']['Geldpolitik'] = row
        core.update(status='PARTIAL', eligible_factors=1)
        status['last_run_status'] = 'PARTIAL'
        status['components']['live_core'].update(status='PARTIAL', eligible_factors=1)
        policies['USD'].update(rate=3.0, verified_at='2026-01-09T00:00:00+00:00')
        policies['USD']['verification_evidence'] = [{'retrieved_at': '2026-01-09T00:00:00+00:00', 'valid_until': '2026-01-20T00:00:00+00:00', 'announced_rate': 4.0, 'announced_effective_date': '2026-01-20', 'deadline_basis': 'date-only effective day'}]
        self.assertEqual(shared._validate(docs, NOW), shared._time(at))
        # The reader can run after the batch. A later observation timestamp
        # or publisher-local day must never become eligible by waiting.
        for change in ({'checked_at': NOW.isoformat()}, {'published_at': NOW.isoformat()},
                       {'release_date_known': '2026-01-11'}, {'source_title': 'UntrustedQuoteLabel'},
                       {'period_label': 'UntrustedQuoteLabel'}, {'provider_status': 'UntrustedQuoteLabel'}):
            with self.subTest(field=next(iter(change))), patch.dict(row['observation'], change):
                with self.assertRaises(shared.Invalid):
                    shared._validate(docs, NOW)
        row['observation']['unit'] = 'Thousands'
        with self.assertRaises(shared.Invalid): shared._validate(docs, NOW)
        row['observation']['unit'] = 'percent per annum'; policies['USD']['rate'] = 4.0
        with self.assertRaises(shared.Invalid): shared._validate(docs, NOW)

    def test_failed_manifest_or_rename_keeps_previous_pointer(self):
        self.refresh(); original = (self.root / '.shared-current.json').read_bytes()
        docs = fixture(NOW + timedelta(minutes=4))
        real = shared._atomic
        def failure(path, value):
            if path.name == 'manifest.json': raise OSError('simulated')
            return real(path, value)
        with patch.object(shared, '_atomic', side_effect=failure):
            self.assertEqual(self.refresh(Client(docs, 'b' * 40), NOW + timedelta(minutes=5))['outcome'], 'UNAVAILABLE')
        self.assertEqual((self.root / '.shared-current.json').read_bytes(), original)
        with patch.object(shared.os, 'rename', side_effect=OSError('simulated')):
            self.assertEqual(self.refresh(Client(docs, 'b' * 40), NOW + timedelta(minutes=10))['outcome'], 'UNAVAILABLE')
        self.assertEqual((self.root / '.shared-current.json').read_bytes(), original)
        self.assertEqual(shared.current_shared_directory(self.root).name, COMMIT)

    def test_session_is_isolated_and_retry_free(self):
        session = Client(); session.headers = {'Authorization': 'not-retained'}
        session.mount = lambda scheme, adapter: self.assertEqual(adapter.max_retries.total, 0)
        session.close = lambda: None
        with patch.object(shared.requests, 'Session', return_value=session):
            self.assertEqual(shared.refresh_shared_snapshot(NOW, self.root)['outcome'], 'UPDATED')
        self.assertFalse(session.trust_env); self.assertIsNone(session.auth)
        self.assertNotIn('Authorization', session.headers)

    def test_bundled_freeze_reuse_and_input_mutation_isolation(self):
        source = self.root / 'source'; source.mkdir()
        docs = fixture()
        for name, value in docs.items(): (source / name).write_text(json.dumps(value))
        with patch.object(shared.requests, 'Session', side_effect=AssertionError('NO_HTTP')):
            frozen = shared.bundled_snapshot_directory(source, self.root)
            self.assertIsNotNone(frozen)
            self.assertEqual(frozen, shared.bundled_snapshot_directory(source, self.root))
            before = {name: (frozen / name).read_bytes() for name in shared.FILES}
            (source / shared.FILES[0]).write_text('{}')
            self.assertIsNone(shared.bundled_snapshot_directory(source, self.root))
            self.assertEqual(before, {name: (frozen / name).read_bytes() for name in shared.FILES})
            manifest = json.loads((frozen / 'manifest.json').read_text())
            self.assertEqual(manifest['identity_algorithm'], 'sha256')
            self.assertNotIn('commit', manifest)
            self.assertEqual(len(frozen.name), 64)

    def test_bundled_rejects_mixed_status_policy_and_tampered_generation(self):
        source = self.root / 'source'; source.mkdir()
        for mutation in ('binding', 'policy', 'complete'):
            docs = fixture()
            if mutation == 'binding': docs[shared.FILES[1]]['components']['live_core']['completed_at'] = NOW.isoformat()
            if mutation == 'policy': docs[shared.FILES[2]]['USD']['verification_status'] = 'OTHER'
            for name, value in docs.items(): (source / name).write_text(json.dumps(value))
            result = shared.bundled_snapshot_directory(source, self.root)
            if mutation != 'complete': self.assertIsNone(result)
            else:
                self.assertIsNotNone(result)
                (result / shared.FILES[1]).write_text('{}')
                self.assertIsNone(shared.bundled_snapshot_directory(source, self.root))

    def test_official_outage_timestamp_survives_public_and_bundled_snapshots(self):
        docs = fixture()
        at = docs[shared.FILES[0]]['completed_at']
        provider = {'status': 'SOURCE_UNAVAILABLE', 'data_status': 'OFFICIAL_OUTAGE_PAGE',
                    'data_status_at': at, 'last_failure_at': at,
                    'outcomes_this_run': {'SUCCESS': 1}}
        docs[shared.FILES[1]]['providers'] = {'www150.statcan.gc.ca': provider}
        self.assertEqual(shared._validate(docs, NOW), shared._time(at))
        self.assertEqual(self.refresh(Client(docs))['outcome'], 'UPDATED')
        public = shared.current_shared_directory(self.root)
        published = json.loads((public / shared.FILES[1]).read_text())
        self.assertEqual(published['providers']['www150.statcan.gc.ca'], provider)
        self.assertEqual(published['components']['live_core']['eligible_factors'], 0)
        source = self.root / 'source'; source.mkdir()
        for name, value in docs.items():
            (source / name).write_text(json.dumps(value))
        with patch.object(shared.requests, 'Session', side_effect=AssertionError('NO_HTTP')):
            bundled = shared.bundled_snapshot_directory(source, self.root)
        self.assertIsNotNone(bundled)
        self.assertEqual(json.loads((bundled / shared.FILES[1]).read_text()), published)

    def test_outage_timestamp_is_strict_and_unknown_provider_fields_stay_blocked(self):
        docs = fixture()
        at = docs[shared.FILES[0]]['completed_at']
        docs[shared.FILES[1]]['providers'] = {'www150.statcan.gc.ca': {
            'data_status': 'OFFICIAL_OUTAGE_PAGE', 'data_status_at': at}}
        invalid = (None, True, {}, [], 'not-a-time', '2026-01-10T11:59:00',
                   '2026-01-10T12:59:00+01:00', NOW.isoformat())
        for value in invalid:
            with self.subTest(value=value):
                bad = copy.deepcopy(docs)
                bad[shared.FILES[1]]['providers']['www150.statcan.gc.ca']['data_status_at'] = value
                with self.assertRaises((shared.Invalid, ValueError)):
                    shared._validate(bad, NOW)
        bad = copy.deepcopy(docs)
        bad[shared.FILES[1]]['providers']['www150.statcan.gc.ca']['private_key'] = 'synthetic'
        with self.assertRaises(shared.Invalid):
            shared._validate(bad, NOW)

    def test_local_public_fixture_matches_contract(self):
        docs = {name: shared._decode(Path(name).read_bytes()) for name in shared.FILES}
        completed = shared._time(docs[shared.FILES[0]]['completed_at'])
        # Establish the new binding independently of the current checked-in vintage.
        docs[shared.FILES[1]]['components']['live_core']['completed_at'] = docs[shared.FILES[0]]['completed_at']
        self.assertEqual(shared._validate(docs, completed), completed)
        legacy = copy.deepcopy(docs)
        legacy[shared.FILES[1]]['components']['live_core'].pop('completed_at')
        with self.assertRaises(shared.Invalid):
            shared._validate(legacy, completed)


if __name__ == '__main__':
    unittest.main()
