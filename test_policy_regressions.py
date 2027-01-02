"""Offline policy verification: real functions, synthetic official response fixtures."""
import ast
from copy import deepcopy
from datetime import datetime, timedelta, timezone
import io
import json
import os
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import MagicMock, Mock, patch

import pandas as pd
import live_data
from bs4 import BeautifulSoup

NOW = datetime(2026, 9, 6, 12, tzinfo=timezone.utc)


def load_policy():
    tree = ast.parse(Path(__file__).with_name('app.py').read_text())
    names = {'operator_is_authorized', 'submit_operator_login', 'find_current_rate_episode_start', 'fetch_official_policy_rate_live', 'policy_rate_is_usable',
             'load_policy_rates_cache', 'save_policy_rates_cache', 'get_verified_policy_rate',
             'get_all_verified_policy_rates', 'refresh_all_verified_policy_rates', 'get_country_rate'}
    constants = {'POLICY_RATE_DEFINITIONS', 'POLICY_VERIFICATION_MAX_AGE_DAYS', 'POLICY_OFFICIAL_HOSTS', 'POLICY_RATES_CACHE_FILE'}
    nodes = [n for n in tree.body if (isinstance(n, ast.FunctionDef) and (n.name.startswith('_policy_') or n.name in names))
             or (isinstance(n, ast.Assign) and any(isinstance(t, ast.Name) and t.id in constants for t in n.targets))]
    scope = dict(datetime=datetime, timedelta=timedelta, io=io, json=json, os=os, pd=pd, live_data=live_data,
                 st=SimpleNamespace(session_state={}), requests=SimpleNamespace(get=Mock(side_effect=AssertionError('Network forbidden'))))
    exec(compile(ast.Module(body=nodes, type_ignores=[]), '<policy-functions>', 'exec'), scope)
    scope['load_api_key'] = lambda name: None
    scope['_policy_now'] = lambda: NOW
    return scope


class PolicyRegressions(unittest.TestCase):
    def setUp(self):
        collecting = patch.dict(os.environ, {'FX_COLLECTOR': '1'})
        collecting.start()
        self.addCleanup(collecting.stop)
        self.p = load_policy()
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.p['POLICY_RATES_CACHE_FILE'] = str(Path(self.tmp.name, 'policy.json'))

    def valid(self, currency='USD', rate=3.5):
        obj = self.p['_policy_empty'](currency)
        hosts = sorted(self.p['POLICY_OFFICIAL_HOSTS'][currency])
        obj.update(rate=rate, previous_rate=rate+.25, rate_effective_date='2025-12-11',
                   last_policy_decision_date='2026-07-29', verified_at=(NOW-timedelta(hours=2)).isoformat(),
                   verification_status='🟢 VERIFIED')
        obj['verification_evidence'] = [self.p['_policy_evidence'](currency, f'https://{hosts[0]}/{index}', rate,
            rate_effective_date=obj['rate_effective_date'], previous_rate=obj['previous_rate'],
            last_policy_decision_date=obj['last_policy_decision_date']) for index in (1, 2)]
        return obj

    def refresh(self, obj=None, result=None):
        self.p['POLICY_RATE_DEFINITIONS'] = {'USD': self.p['POLICY_RATE_DEFINITIONS']['USD']}
        self.p['save_policy_rates_cache']({'USD':obj} if obj else {})
        self.p['fetch_official_policy_rate_live'] = lambda *args: result or {'evidence': [], 'error': 'Timeout'}
        return self.p['refresh_all_verified_policy_rates']()['USD']

    def test_live_display_deadlines_preserve_raw_provenance_and_history(self):
        for seconds, due in ((3599, False), (3600, True), (3601, True)):
            obj = self.valid(); obj['verified_at'] = (NOW-timedelta(seconds=seconds)).isoformat()
            original = deepcopy(obj)
            display = self.p['_policy_live_display'](obj)
            self.assertEqual(obj, original)
            self.assertEqual(display['last_verified_rate'], 3.5)
            self.assertEqual(display['verification_evidence'], original['verification_evidence'])
            self.assertEqual(display['rate'], None if due else 3.5)
            if due: self.assertEqual(display['verification_status'], '🔴 LIVE CHECK DUE')
        self.p['get_verified_policy_rate'] = lambda currency: obj
        self.assertEqual(self.p['get_country_rate']('USA', None)[0], 3.5)
        self.assertIsNone(self.p['get_country_rate']('USA', None, live_display=True)[0])

    def test_live_policy_table_and_chart_reject_contradictory_evidence_without_rewriting(self):
        source = self.valid('EUR', 2.5)
        source['verified_at'] = NOW.isoformat()
        source['verification_timestamp'] = NOW.astimezone(timezone(timedelta(hours=2))).isoformat()
        wrong_instrument = deepcopy(source)
        wrong_instrument['instrument'] = self.p['POLICY_RATE_DEFINITIONS']['JPY']['instrument']
        repeated_source = deepcopy(source)
        first, second = repeated_source['verification_evidence']
        second['source_url'] = first['source_url'] + '#section'
        repeated_endpoint = deepcopy(source)
        first, second = repeated_endpoint['verification_evidence']
        second['source_url'] = first['source_url'].replace('/1', ':443/1')
        time_conflict = dict(source, verification_timestamp=(NOW - timedelta(seconds=1)).isoformat())
        for case, obj, valid in (('matching instant', source, True),
                                 ('instrument', wrong_instrument, False),
                                 ('fragment', repeated_source, False),
                                 ('duplicate endpoint', repeated_endpoint, False),
                                 ('time conflict', time_conflict, False)):
            with self.subTest(case=case):
                self.p['save_policy_rates_cache']({'EUR': obj})
                path = Path(self.p['POLICY_RATES_CACHE_FILE'])
                original = path.read_bytes()
                row = self.p['get_all_verified_policy_rates']()['EUR']
                shown = self.p['_policy_live_display'](row)
                self.assertEqual(shown['rate'], 2.5 if valid else None)
                self.assertEqual(shown['last_verified_rate'], 2.5 if valid else None)
                self.assertEqual(self.p['get_country_rate']('EMU', None, live_display=True)[0],
                                 2.5 if valid else None)
                if not valid:
                    self.assertIsNone(shown['previous_rate'])
                    self.assertEqual(shown['verification_status'], '🔴 OFFICIAL SOURCE UNAVAILABLE')
                self.assertEqual(path.read_bytes(), original)

    def test_live_display_preserves_authorized_manual_override(self):
        self.p['operator_is_authorized'] = lambda: True
        self.p['st'].session_state['emergency_manual_rates_override'] = True
        obj = {'rate': 1.0, 'previous_rate': 0.75, 'verification_status': '🔴 MANUAL OVERRIDE'}
        self.assertEqual(self.p['_policy_live_display'](obj), obj)
        self.p['get_verified_policy_rate'] = lambda currency: obj
        self.assertEqual(self.p['get_country_rate']('USA', None, live_display=True)[:2], (1.0, 25))

    def test_official_component_never_presents_manual_expired_or_contradictory_rates(self):
        project = self.p['_policy_official_display']
        self.p['operator_is_authorized'] = lambda: True
        self.p['st'].session_state['emergency_manual_rates_override'] = True
        current = dict(self.valid('CHF', 0.0), verified_at=NOW.isoformat())
        self.assertEqual(project('CHF', current)['rate'], 0.0)
        for obj in (dict(current, verification_status='🔴 MANUAL OVERRIDE'),
                    dict(current, currency='GBP'), dict(current, candidate_rate=0.5),
                    dict(current, verification_evidence=[])):
            self.assertIsNone(project('CHF', obj)['rate'])
        expired = project('CHF', dict(current, verified_at=(NOW-timedelta(hours=1)).isoformat()))
        self.assertIsNone(expired['rate'])
        self.assertEqual(expired['last_verified_rate'], 0.0)
        self.assertIn('fällig', expired['live_status'])
        self.assertNotIn('2J', expired['live_status'])
        missing = project('NZD', None, live_data._RBNZ_HOLD)
        self.assertIsNone(missing['rate'])
        self.assertIn('OCR', missing['live_status'])
        self.assertIn('fehlt', missing['live_status'])
        self.assertNotIn('fehlt', project('NZD', None)['live_status'])

    def test_separate_rates_survive_yield_blocks_without_scoring_or_extending_deadlines(self):
        cached = {c: dict(self.valid(c, 0.0), verified_at=NOW.isoformat())
                  for c in ('GBP', 'CHF', 'AUD', 'CAD')}
        self.p['save_policy_rates_cache'](cached)
        self.p['operator_is_authorized'] = lambda: True
        self.p['st'].session_state.update(emergency_manual_rates_override=True, manual_rate_CAD=5.0)
        rates = self.p['get_all_verified_policy_rates']()
        def project(code, reason):
            return self.p['_policy_official_display'](code, rates.get(code), reason)
        data = {'completed_at': NOW.isoformat(), 'currencies': {}}
        for code in (*cached, 'NZD'):
            reason = ('RBNZ: Freigabe für automatisierten Zugriff fehlt; 2J-Rendite ebenfalls ungeprüft'
                      if code == 'NZD' else 'Keine aktuell geprüfte 2J-Rendite mit passender Definition verfügbar')
            data['currencies'][code] = {'Geldpolitik': live_data._blocked_record('Geldpolitik', reason, None)}
        original = deepcopy(data)
        def render(when):
            self.p['_policy_now'] = lambda: when
            with patch.object(live_data, 'load', return_value=data), \
                 patch.object(live_data, 'now_utc', return_value=when), \
                 patch.object(live_data, 'checkout_revision', return_value={'head': None, 'tracked_sources_match': None}):
                rows = live_data.render_status(MagicMock(), return_rows=True, official_policy=project)
            return {row['Währung']: row for row in rows if row['Faktor'] == 'Geldpolitik'}
        rows = render(NOW)
        for code in cached:
            self.assertEqual(rows[code]['Leitzins (%)'], 0.0)
            self.assertEqual(rows[code]['Leitzins erfolgreich geprüft'], NOW.isoformat())
            self.assertIn('bestätigt', rows[code]['Leitzinsstatus'])
        self.assertIn('Weiterverwendung', rows['CAD']['Grund'])
        self.assertIsNone(rows['NZD']['Leitzins (%)'])
        self.assertIn('OCR', rows['NZD']['Leitzinsstatus'])
        self.assertTrue(all(r['Status'] == 'Gesperrt' and r['Wert'] is None for r in rows.values()))
        expired = render(NOW + timedelta(hours=1))
        for code in cached:
            self.assertIsNone(expired[code]['Leitzins (%)'])
            self.assertIn('fällig', expired[code]['Leitzinsstatus'])
        self.assertEqual(data, original)
        data['completed_at'] = (NOW-timedelta(seconds=1)).isoformat()
        self.assertIsNone(render(NOW)['CAD']['Leitzins (%)'])

    def test_official_table_is_independent_of_manual_chart_including_zero(self):
        official = self.valid()
        official['verified_at'] = NOW.isoformat()
        self.p['save_policy_rates_cache']({'USD': official})
        prior = Path(self.p['POLICY_RATES_CACHE_FILE']).read_bytes()
        expected = self.p['get_all_verified_policy_rates']()
        self.p['operator_is_authorized'] = lambda: True
        state = self.p['st'].session_state
        state.update(emergency_manual_rates_override=True, manual_rate_JPY=0.0)
        for manual in (None, 0.0, 3.15, None):
            state['manual_rate_USD'] = manual
            self.assertEqual(self.p['get_all_verified_policy_rates'](), expected)
            self.assertIsNone(expected['JPY']['rate'])
            self.assertEqual(expected['USD']['rate'], 3.5)
            val, _, source = self.p['get_country_rate']('USA', None, live_display=True)
            self.assertEqual(val, 3.5 if manual is None else manual)
            self.assertEqual(source == 'MANUAL OVERRIDE', manual is not None)
        self.assertEqual(self.p['get_country_rate']('JPN', None, live_display=True)[0], 0.0)
        state['emergency_manual_rates_override'] = False
        self.assertIsNone(self.p['get_country_rate']('JPN', None, live_display=True)[0])
        self.assertEqual(Path(self.p['POLICY_RATES_CACHE_FILE']).read_bytes(), prior)

    def test_live_display_early_deadline_failure_conflict_and_bad_times(self):
        obj = self.valid(); obj['verified_at'] = (NOW-timedelta(minutes=10)).isoformat()
        obj['verification_status'] = '🟡 LAST VERIFIED'
        obj['verification_evidence'][0]['valid_until'] = NOW.isoformat()
        self.assertEqual(self.p['_policy_live_display'](obj)['verification_status'], '🔴 LIVE CHECK DUE')
        obj['verification_status'] = '🔴 UNVERIFIED CHANGE'
        self.assertEqual(self.p['_policy_live_display'](obj)['verification_status'], '🔴 UNVERIFIED CHANGE')
        for field in ('verified_at', 'retrieved_at'):
            for value in ('bad', None, 'NaT', (NOW+timedelta(seconds=1)).isoformat()):
                bad = self.valid(); bad['verified_at'] = NOW.isoformat()
                target = bad if field == 'verified_at' else bad['verification_evidence'][0]
                target[field] = value
                display = self.p['_policy_live_display'](bad)
                self.assertIsNone(display['rate'])
                self.assertNotIn('🟢', display['verification_status'])
        bad = self.valid(); bad['verified_at'] = NOW.isoformat()
        bad['verification_evidence'].pop()
        self.assertIsNone(self.p['_policy_live_display'](bad)['rate'])

    def test_cache_miss_and_legacy_defaults_never_verify_or_write(self):
        for currency in self.p['POLICY_RATE_DEFINITIONS']:
            value=self.p['get_verified_policy_rate'](currency)
            self.assertIsNone(value['rate'])
            self.assertFalse(self.p['policy_rate_is_usable'](value))
        self.assertFalse(Path(self.p['POLICY_RATES_CACHE_FILE']).exists())
        legacy={'USD':{'rate':3.5, 'verification_status':'🟢 VERIFIED', 'verified_at':NOW.isoformat()}}
        self.p['save_policy_rates_cache'](legacy)
        value=self.p['get_verified_policy_rate']('USD')
        self.assertFalse(self.p['policy_rate_is_usable'](value))
        self.assertIsNone(value['rate'])
        self.assertIsNone(value['verified_at'])
        self.assertEqual(self.p['load_policy_rates_cache'](),legacy)

    def test_policy_proof_times_require_timezone_and_retain_instant(self):
        obj = self.valid()
        proof = obj['verification_evidence'][0]
        for invalid in ('2026-09-06', '2026-09-06T10:00:00', 'now', None, 123):
            proof['retrieved_at'] = invalid
            self.assertFalse(self.p['_policy_proofs_valid'](obj))
        for valid in ('2026-09-06T10:00:00Z', '2026-09-06T12:00:00+02:00'):
            proof['retrieved_at'] = valid
            self.assertTrue(self.p['_policy_proofs_valid'](obj))

    def test_two_actual_distinct_official_proofs_are_required(self):
        valid=self.valid()
        self.assertTrue(self.p['policy_rate_is_usable'](valid))
        for mutation in ('one','same','wrong_host','wrong_rate','wrong_currency','wrong_instrument','future','stale','nat'):
            obj=deepcopy(valid)
            if mutation=='one': obj['verification_evidence'].pop()
            if mutation=='same': obj['verification_evidence'][1]=deepcopy(obj['verification_evidence'][0])
            if mutation=='wrong_host': obj['verification_evidence'][1]['source_url']='https://example.com/rate'
            if mutation=='wrong_rate': obj['verification_evidence'][1]['rate']=4
            if mutation=='wrong_currency': obj['verification_evidence'][1]['currency']='CAD'
            if mutation=='wrong_instrument': obj['verification_evidence'][1]['instrument']='Effective federal funds rate'
            if mutation=='future': obj['verification_evidence'][1]['retrieved_at']=(NOW+timedelta(days=1)).isoformat()
            if mutation=='stale': obj['verification_evidence'][1]['retrieved_at']=(NOW-timedelta(days=8)).isoformat()
            if mutation=='nat': obj['verification_evidence'][1]['retrieved_at']='NaT'
            with self.subTest(mutation=mutation): self.assertFalse(self.p['policy_rate_is_usable'](obj))

    def test_future_partial_and_missing_effective_dates_rejected(self):
        for date in ('2026-10-01','2026-06','2026',None):
            obj=self.valid(); obj['rate_effective_date']=date
            self.assertFalse(self.p['policy_rate_is_usable'](obj))
        self.assertEqual(self.p['_policy_date']('03.06.2026'),'2026-06-03')

    def test_rate_episode_preserves_zero_and_requires_boundary(self):
        episode=self.p['find_current_rate_episode_start']
        self.assertEqual(episode([('2025-03-21',.25),('2025-06-20',0),('2026-06-18',0)],0),'2025-06-20')
        self.assertEqual(episode([('2024-01-01',4.35),('2025-01-01',4.1),('2026-05-06',4.35)],4.35),'2026-05-06')
        self.assertIsNone(episode([('2026-01-01',0),('2026-06-18',0)],0))
        self.assertIsNone(episode([('2026-01-01',1),('2026-01-01',0)],0))

    def test_failed_refresh_preserves_last_verified_time_and_rate(self):
        old=self.valid(); result=self.refresh(old)
        self.assertEqual(result['rate'],old['rate'])
        self.assertEqual(result['verified_at'],old['verified_at'])
        self.assertEqual(result['verification_evidence'],old['verification_evidence'])
        self.assertEqual(result['verification_status'],'🟡 LAST VERIFIED')

    def test_proactive_refresh_boundaries_and_proof_deadlines(self):
        self.p['POLICY_RATE_DEFINITIONS'] = {'USD': self.p['POLICY_RATE_DEFINITIONS']['USD']}
        for age, deadline, expected in ((1799, None, False), (1800, None, True),
                                       (60, 1801, False), (60, 1800, True), (60, 300, True)):
            with self.subTest(age=age, deadline=deadline):
                old = self.valid()
                old['verified_at'] = (NOW - timedelta(seconds=age)).isoformat()
                if deadline is not None:
                    old['verification_evidence'][1]['valid_until'] = (NOW + timedelta(seconds=deadline)).isoformat()
                self.p['save_policy_rates_cache']({'USD': old})
                fetch = Mock(return_value={'evidence': [], 'error': 'Timeout'})
                self.p['fetch_official_policy_rate_live'] = fetch
                result = self.p['refresh_all_verified_policy_rates']()['USD']
                self.assertEqual(fetch.call_count, int(expected))
                self.assertEqual(result['verified_at'], old['verified_at'])
                self.assertEqual(result['verification_evidence'], old['verification_evidence'])

    def test_malformed_or_future_proof_times_never_skip_refresh(self):
        self.p['POLICY_RATE_DEFINITIONS'] = {'USD': self.p['POLICY_RATE_DEFINITIONS']['USD']}
        for field in ('verified_at', 'retrieved_at', 'valid_until'):
            values = ('invalid', 'NaT', None, '2026-09-06T12:00:00')
            if field != 'valid_until':
                values += ((NOW + timedelta(seconds=1)).isoformat(),)
            for value in values:
                with self.subTest(field=field, value=value):
                    old = self.valid(); old['verified_at'] = NOW.isoformat()
                    target = old if field == 'verified_at' else old['verification_evidence'][0]
                    target[field] = value
                    self.p['save_policy_rates_cache']({'USD': old})
                    fetch = Mock(return_value={'evidence': [], 'error': 'Timeout'})
                    self.p['fetch_official_policy_rate_live'] = fetch
                    self.p['refresh_all_verified_policy_rates']()
                    fetch.assert_called_once()

    def test_proactive_success_requires_new_proofs_and_noncollector_does_no_io(self):
        self.p['POLICY_RATE_DEFINITIONS'] = {'USD': self.p['POLICY_RATE_DEFINITIONS']['USD']}
        old = self.valid(); old['verified_at'] = (NOW - timedelta(minutes=30)).isoformat()
        for proof in old['verification_evidence']:
            proof['retrieved_at'] = old['verified_at']
        new = self.valid()['verification_evidence']
        self.p['save_policy_rates_cache']({'USD': old})
        fetch = Mock(return_value={'evidence': new})
        self.p['fetch_official_policy_rate_live'] = fetch
        with patch.dict(os.environ, {'FX_COLLECTOR': '0'}):
            self.p['refresh_all_verified_policy_rates']()
        fetch.assert_not_called()
        result = self.p['refresh_all_verified_policy_rates']()['USD']
        fetch.assert_called_once()
        self.assertEqual(result['verified_at'], NOW.isoformat())
        self.assertEqual(result['verification_evidence'], new)
        self.assertEqual(result['rate'], old['rate'])
        self.assertEqual(result['verification_status'], '🟢 VERIFIED_UNCHANGED')

    def test_one_source_change_and_conflicting_sources_block_activation(self):
        old=self.valid(); changed=self.valid(rate=3.75)['verification_evidence']
        for proofs in ([changed[0]], [changed[0],old['verification_evidence'][1]]):
            result=self.refresh(old,{'evidence':proofs})
            self.assertEqual(result['rate'],3.5)
            self.assertEqual(result['verification_status'],'🔴 UNVERIFIED CHANGE')
            self.assertFalse(self.p['policy_rate_is_usable'](result))

    def test_change_stays_blocked_until_two_official_proofs_even_after_timeout(self):
        old = self.valid()
        old['verified_at'] = (NOW - timedelta(minutes=35)).isoformat()
        changed = self.valid(rate=3.75)['verification_evidence']
        partial = old['verification_evidence'][:1]
        conflict = self.refresh(old, {'evidence': partial + changed[1:]})
        timed_out = self.refresh(conflict)
        incomplete = self.refresh(timed_out, {'evidence': partial})
        for row in (conflict, timed_out, incomplete):
            self.assertEqual(row['candidate_rate'], 3.75)
            self.assertEqual(row['verified_at'], old['verified_at'])
            self.assertEqual(row['verification_status'], '🔴 UNVERIFIED CHANGE')
            self.assertFalse(self.p['policy_rate_is_usable'](row))
            self.assertIsNone(self.p['_policy_live_display'](row)['rate'])
        for proofs in (old['verification_evidence'], changed):
            restored = self.refresh(incomplete, {'evidence': proofs})
            self.assertTrue(self.p['policy_rate_is_usable'](restored))
            self.assertEqual(restored['rate'], proofs[0]['rate'])
            self.assertNotIn('candidate_rate', restored)

    def test_old_fallback_with_unresolved_candidate_is_not_usable(self):
        for rate in (0, 3.5, 3.75):
            prior = dict(self.valid(), candidate_rate=rate, verification_status='🟡 LAST VERIFIED')
            self.assertFalse(self.p['policy_rate_is_usable'](prior))
            self.p['save_policy_rates_cache']({'USD': prior})
            self.assertEqual(self.p['_policy_from_cache']('USD')['verification_status'], '🔴 UNVERIFIED CHANGE')
            self.assertFalse(self.p['policy_rate_is_usable'](self.refresh(prior)))

    def test_conflicting_daily_observations_cannot_inherit_a_hold_date(self):
        previous = self.valid()
        rows = [{'date':'2026-09-01', 'value':3.25}, {'date':'2026-09-01', 'value':3.5}]
        self.p['_policy_request'] = Mock()
        fetch = self.p['fetch_official_policy_rate_live']
        for data in (rows, list(reversed(rows))):
            self.p['_policy_request'].return_value.json.return_value = {'observations': data}
            result = fetch('USD', 'fixture')
            self.assertEqual(result, {'evidence': [], 'error': 'POLICY_HISTORY_CONFLICT'})
            stopped = self.refresh(previous, result)
            self.assertFalse(self.p['policy_rate_is_usable'](self.refresh(stopped)))
        source = previous['verification_evidence'][0]['source_url']
        proof = self.p['_policy_history_evidence']('USD', source, [
            ('2026-08-31', 3.25), ('2026-09-01', 3.5), ('2026-09-01', 3.5)])
        self.assertEqual(proof['rate_effective_date'], '2026-09-01')

    def test_hold_preserves_episode_and_two_proofs_activate_change(self):
        old=self.valid(); held=deepcopy(old['verification_evidence'])
        held[0]['rate_effective_date']=None
        held[1]['last_policy_decision_date']='2026-09-02'
        result=self.refresh(old,{'evidence':held})
        self.assertEqual(result['rate_effective_date'],old['rate_effective_date'])
        self.assertEqual(result['last_policy_decision_date'],'2026-09-02')
        self.assertEqual(result['verification_status'],'🟢 VERIFIED_UNCHANGED')
        new=self.valid(rate=3.75)['verification_evidence']
        new[0]['rate_effective_date']='2026-09-02'
        result=self.refresh(old,{'evidence':new})
        self.assertEqual(result['rate'],3.75)
        self.assertEqual(result['previous_rate'],3.5)
        self.assertEqual(result['verified_at'],NOW.isoformat())

    def test_refresh_error_never_verifies_even_with_partial_proofs(self):
        old=self.valid()
        result=self.refresh(old,{'evidence':old['verification_evidence'],'error':'HTTPError'})
        self.assertEqual(result['verified_at'],old['verified_at'])
        self.assertEqual(result['verification_status'],'🟡 LAST VERIFIED')

    def test_cached_wrong_currency_cannot_be_used_and_override_requires_activation(self):
        self.p['save_policy_rates_cache']({'CHF':self.valid()})
        self.assertFalse(self.p['policy_rate_is_usable'](self.p['get_verified_policy_rate']('CHF')))
        manual={'rate':1,'verification_status':'🔴 MANUAL OVERRIDE'}
        self.assertFalse(self.p['policy_rate_is_usable'](manual))
        self.p['st'].session_state.update(emergency_manual_rates_override=True,manual_rate_JPY=1.0)
        self.assertFalse(self.p['policy_rate_is_usable'](manual))
        self.p['load_api_key'] = lambda name: 'fixture-password-12345'
        self.p['st'].session_state['operator_password'] = 'fixture-password-12345'
        self.p['submit_operator_login']()
        self.p['st'].session_state.update(emergency_manual_rates_override=True,manual_rate_JPY=1.0)
        obj=self.p['get_verified_policy_rate']('JPY')
        self.assertTrue(self.p['policy_rate_is_usable'](obj))
        self.assertIsNone(obj['verified_at'])

    def ecb_pending_fixture(self):
        self.p['_policy_now'] = lambda: datetime(2026, 9, 12, 12, tzinfo=timezone.utc)
        table = ('<table><tr><td>2026</td><td>16 Sep.</td><td>2.50</td><td>2.65</td><td>-</td><td>2.90</td></tr>'
                 '<tr><td>17 Jun.</td><td>2.25</td><td>2.40</td><td>-</td><td>2.65</td></tr>'
                 '<tr><td>2025</td><td>11 Jun.</td><td>2.00</td><td>2.15</td><td>-</td><td>2.40</td></tr></table>')
        text = 'The deposit facility will be 2.50%, with effect from 16 September 2026.'
        payload = {'dataSets': [{'series': {'0': {'observations': {'0': [2.0], '1': [2.25], '2': [2.50]}}}}],
                   'structure': {'dimensions': {'observation': [{'values': [
                       {'id': '2025-06-11'}, {'id': '2026-06-17'}, {'id': '2026-09-16'}]}]}}}
        self.p['_policy_request'] = lambda *a, **k: SimpleNamespace(json=lambda: payload)
        def html(currency, url):
            return BeautifulSoup(table if 'key_ecb_interest_rates' in url else
                '<a href="/ecb.mp260910~a.en.html">Decision</a>' if url.endswith('index.en.html') else text, 'html.parser')
        self.p['_policy_html'] = html
        return text, BeautifulSoup(table, 'html.parser')

    def test_ecb_failure_keeps_only_the_step_and_http_code(self):
        import requests
        for step in ('API', 'TABLE', 'INDEX', 'YEAR', 'DECISION'):
            with self.subTest(step=step):
                self.ecb_pending_fixture()
                error = requests.HTTPError('not-for-export', response=SimpleNamespace(status_code=503))
                original = self.p['_policy_html']
                def html(currency, url):
                    phase = ('TABLE' if 'key_ecb_interest_rates' in url else
                             'INDEX' if url.endswith('index.en.html') else
                             'YEAR' if url.endswith('year.html') else 'DECISION')
                    if phase == step:
                        raise error
                    if phase == 'INDEX' and step == 'YEAR':
                        return BeautifulSoup('<div data-snippets="year.html"></div>', 'html.parser')
                    return original(currency, url)
                if step == 'API':
                    self.p['_policy_request'] = Mock(side_effect=error)
                self.p['_policy_html'] = Mock(side_effect=html)
                result = self.p['fetch_official_policy_rate_live']('EUR')
                self.assertEqual(result['error'], f'ECB_{step}_HTTP_503')
                self.assertNotIn('not-for-export', str(result))
                if step == 'API':
                    self.p['_policy_html'].assert_not_called()

    def test_ecb_invalid_api_data_does_not_make_another_request(self):
        import requests
        for error, suffix in ((requests.exceptions.JSONDecodeError('bad', 'x', 0), 'CONTENT'),
                              (ValueError('RATE_CLOCK_UNCONFIRMED'), 'CLOCK'),
                              (ValueError('unexpected-text'), 'CONTENT')):
            self.p['_policy_request'] = Mock(return_value=SimpleNamespace(json=Mock(side_effect=error)))
            self.p['_policy_html'] = Mock(side_effect=AssertionError())
            result = self.p['fetch_official_policy_rate_live']('EUR')
            self.assertEqual(result['error'], 'ECB_API_' + suffix)
            self.p['_policy_html'].assert_not_called()

    def test_ecb_pending_change_without_api_is_identified_and_stays_blocked(self):
        import requests
        self.ecb_pending_fixture()
        self.p['_policy_request'] = Mock(side_effect=requests.Timeout())
        result = self.p['fetch_official_policy_rate_live']('EUR')
        self.assertEqual(result, {'evidence': [], 'error': 'ECB_PENDING_CURRENT'})
        self.assertEqual(self.p['_policy_ecb_message'](result['error']),
                         'EZB · angekündigte Änderung · aktuell gültiger Satz ungeklärt')

    def test_ecb_message_does_not_echo_untrusted_input(self):
        decode = self.p['_policy_ecb_message']
        for invalid in (None, {}, True, 'HTTPError', 'ECB_API_HTTP_5000', 'ECB_API_HTTP_５００',
                        'ECB_OTHER_CLOCK', 'ECB_TABLE_HTTP_300', 'ECB_INDEX_FAILED trailing',
                        'ECB_PENDING_CURRENT\n', 'ECB_INDEX_CONTENT/anything'):
            self.assertIsNone(decode(invalid))
        self.assertEqual(decode('ECB_API_HTTP_503'), 'EZB · Einlagenzins-API · HTTP 503')
        unknown = type('NotForExport', (Exception,), {})('hidden-detail')
        self.assertEqual(self.p['_policy_ecb_error']('TABLE', unknown), 'ECB_TABLE_FAILED')

    def test_ecb_attempt_time_and_status_gate_the_diagnostic(self):
        display = self.p['_policy_official_display']
        obj = self.p['_policy_empty']('EUR')
        obj.update(last_attempt_error='ECB_TABLE_TIMEOUT', last_attempt_at=NOW.isoformat())
        self.assertIn('Zinstabelle · Zeitüberschreitung', display('EUR', obj)['live_status'])
        for stamp in ('', None, 'not-a-time', (NOW + timedelta(microseconds=1)).isoformat()):
            self.assertNotIn('Zeitüberschreitung', display('EUR', dict(obj, last_attempt_at=stamp))['live_status'])
        self.assertNotIn('Zeitüberschreitung', display('USD', obj)['live_status'])
        newer = dict(obj, verified_at=NOW.isoformat(), last_attempt_at=(NOW-timedelta(seconds=1)).isoformat())
        self.assertNotIn('Zeitüberschreitung', display('EUR', newer)['live_status'])

    def test_ecb_http_failure_and_recovery_preserve_the_clock(self):
        import requests
        self.ecb_pending_fixture()
        first = self.p['_policy_now']()
        self.p['POLICY_RATE_DEFINITIONS'] = {'EUR': self.p['POLICY_RATE_DEFINITIONS']['EUR']}
        refresh = self.p['refresh_all_verified_policy_rates']
        original = refresh()['EUR']
        self.assertIn('verified_at', original)
        self.assertEqual(original['verified_at'], first.isoformat())
        request = self.p['_policy_request']
        self.p['_policy_request'] = Mock(side_effect=requests.HTTPError('do-not-write',
            response=SimpleNamespace(status_code=503)))
        self.p['_policy_now'] = lambda: first + timedelta(minutes=35)
        failed = refresh()['EUR']
        self.assertEqual(failed['last_attempt_error'], 'ECB_API_HTTP_503')
        self.assertEqual(failed['verified_at'], original['verified_at'])
        self.assertEqual(failed['verification_evidence'], original['verification_evidence'])
        self.assertNotIn('do-not-write', Path(self.p['POLICY_RATES_CACHE_FILE']).read_text())
        view = self.p['_policy_official_display']
        self.assertIn('HTTP 503', view('EUR', failed)['live_status'])
        self.p['_policy_now'] = lambda: first + timedelta(hours=1)
        self.assertIsNone(view('EUR', failed)['rate'])
        self.p['_policy_request'] = request
        recovered = refresh()['EUR']
        self.assertNotIn('last_attempt_error', recovered)
        self.assertNotIn('HTTP 503', view('EUR', recovered)['live_status'])
        self.assertEqual(view('EUR', recovered)['rate'], original['rate'])

    def test_ecb_future_announcement_does_not_activate_early(self):
        self.ecb_pending_fixture()
        result = self.p['fetch_official_policy_rate_live']('EUR')
        self.assertNotIn('error', result)
        self.assertEqual([p['rate'] for p in result['evidence']], [2.25, 2.25])
        proof = result['evidence'][1]
        self.assertEqual(proof['rate_effective_date'], '2026-06-17')
        self.assertEqual(proof['announced_rate'], 2.50)
        self.assertEqual(proof['valid_until'], '2026-09-15T22:00:00+00:00')
        # Both API and table contain the future value, but it is not current.
        self.p['_policy_now'] = lambda: datetime(2026, 9, 16, tzinfo=timezone.utc)
        result = self.p['fetch_official_policy_rate_live']('EUR')
        self.assertNotIn('error', result)
        self.assertEqual([p['rate'] for p in result['evidence']], [2.50, 2.50])

    def test_ecb_pending_requires_exact_future_row_and_available_api(self):
        text, table = self.ecb_pending_fixture()
        for altered, decision, api in [(text, '2026-09-10', False),
                (text.replace('16 September', '17 September'), '2026-09-10', True),
                (text.replace('2.50%', '2.75%'), '2026-09-10', True),
                (text.replace('with effect from', 'around'), '2026-09-10', True),
                (text, '2026-09-17', True)]:
            with self.subTest(altered=altered, decision=decision, api=api):
                with self.assertRaises(ValueError):
                    self.p['_policy_ecb_pending'](altered, decision, table, 2.25, api)
        duplicate = BeautifulSoup(str(table).replace('</table>', str(table.tr) + '</table>'), 'html.parser')
        with self.assertRaises(ValueError):
            self.p['_policy_ecb_pending'](text, '2026-09-10', duplicate, 2.25, True)
        import requests
        self.p['_policy_request'] = Mock(side_effect=requests.RequestException('offline'))
        self.assertIn('error', self.p['fetch_official_policy_rate_live']('EUR'))

    def test_ecb_deadline_blocks_proofs_and_failure_fallback_at_boundary(self):
        self.ecb_pending_fixture()
        evidence = self.p['fetch_official_policy_rate_live']('EUR')['evidence']
        obj = self.valid('EUR', 2.25)
        obj.update(verification_evidence=evidence, rate_effective_date='2026-06-17',
                   last_policy_decision_date='2026-09-10', verified_at='2026-09-12T12:00:00+00:00')
        for stamp, expected in [('2026-09-15T21:59:59+00:00', True),
                                ('2026-09-15T22:00:00+00:00', False)]:
            self.p['_policy_now'] = lambda: datetime.fromisoformat(stamp)
            self.assertEqual(self.p['policy_rate_is_usable'](obj), expected)
            self.assertEqual(self.p['_policy_proofs_valid'](obj, check_age=False), expected)
        self.p['POLICY_RATE_DEFINITIONS'] = {'EUR': self.p['POLICY_RATE_DEFINITIONS']['EUR']}
        self.p['save_policy_rates_cache']({'EUR': obj})
        self.p['fetch_official_policy_rate_live'] = lambda *a: {'error': 'Timeout', 'evidence': []}
        refreshed = self.p['refresh_all_verified_policy_rates']()['EUR']
        self.assertFalse(self.p['policy_rate_is_usable'](refreshed))
        for invalid in (None, 'NaT', 'not a date'):
            broken = deepcopy(obj)
            broken['verification_evidence'][1]['valid_until'] = invalid
            self.assertFalse(self.p['_policy_proofs_valid'](broken, check_age=False))

    def test_ecb_transport_fallback_requires_distinct_matching_official_documents(self):
        import requests
        self.p['_policy_request'] = Mock(side_effect=requests.RequestException('PROVIDER_REQUEST_FAILED'))
        def html(currency, url):
            if 'key_ecb_interest_rates' in url:
                text = '<table><tr><td>2026</td><td>17 Jun.</td><td>2.25</td><td>2.40</td><td>-</td><td>2.65</td></tr><tr><td>2025</td><td>11 Jun.</td><td>2</td><td>2.15</td><td>-</td><td>2.40</td></tr></table>'
            elif url.endswith('index.en.html'):
                text = '<a href="/ecb.mp260723~a.en.html">Decision</a>'
            else:
                text = 'The deposit facility will remain unchanged at 2.25%'
            return BeautifulSoup(text, 'html.parser')
        self.p['_policy_html'] = html
        result = self.p['fetch_official_policy_rate_live']('EUR')
        self.assertNotIn('error', result)
        first, second = result['evidence']
        self.assertEqual(first['rate'], 2.25)
        self.assertEqual(second['rate'], 2.25)
        self.assertEqual(first['rate_effective_date'], '2026-06-17')
        self.assertEqual(second['last_policy_decision_date'], '2026-07-23')
        self.assertNotEqual(first['source_url'], second['source_url'])
        self.p['_policy_html'] = lambda currency, url: (BeautifulSoup('The deposit facility remains at 2.0%', 'html.parser')
            if url.endswith('~a.en.html') else html(currency, url))
        self.assertIn('error', self.p['fetch_official_policy_rate_live']('EUR'))

    def test_policy_document_requires_complete_response_at_requested_address(self):
        import requests
        for code, hosts in self.p['POLICY_OFFICIAL_HOSTS'].items():
            url = 'https://' + sorted(hosts)[0] + '/official'
            for fault in ('valid', 'partial', 'range', 'history', 'query', 'other', 'missing', 'status'):
                with self.subTest(currency=code, case=fault):
                    response = requests.Response()
                    response.status_code = 200
                    response.url = url + '?series=policy'
                    if fault == 'partial':
                        response.status_code = 206
                    elif fault == 'range':
                        response.headers['Content-Range'] = 'bytes 0-3/7'
                    elif fault == 'history':
                        response.history = [requests.Response()]
                    elif fault == 'query':
                        response.url = url + '?series=unconfirmed'
                    elif fault == 'other':
                        response.url += '/different'
                    elif fault == 'missing':
                        response.history = None
                    elif fault == 'status':
                        response.status_code = None
                    get = self.p['requests'].get = Mock(return_value=response)
                    args = code, url, {'series': 'policy'}
                    if fault == 'valid':
                        self.assertIs(self.p['_policy_request'](*args), response)
                    else:
                        with self.assertRaisesRegex(ValueError, '^INVALID_POLICY_RESPONSE$'):
                            self.p['_policy_request'](*args)
                    self.assertIs(get.call_args.kwargs['allow_redirects'], False)
                    get.assert_called_once()

    def test_policy_confirmation_requires_current_receipts_in_this_window(self):
        old = self.valid()
        for first, last in ((-1, 0), (0, 1), (-2, -1)):
            proofs = self.valid()['verification_evidence']
            for row, offset in zip(proofs, (first, last)):
                row['retrieved_at'] = (NOW + timedelta(microseconds=offset)).isoformat()
            result = self.refresh(old, {'evidence': proofs})
            self.assertEqual(result['verified_at'], old['verified_at'])
            self.assertEqual(result['last_attempt_error'], 'POLICY_CLOCK_UNCONFIRMED')

    def test_policy_attempt_does_not_refresh_on_clock_failure_or_expiry(self):
        proofs = self.valid()['verification_evidence']
        self.p['fetch_official_policy_rate_live'] = Mock(return_value={'evidence': proofs})
        for end in (None, '', NOW.replace(tzinfo=None), NOW-timedelta(seconds=1), NOW+timedelta(hours=1)):
            self.p['_policy_now'] = lambda: end
            result = self.p['_policy_fetch_window']('USD', None, NOW)
            self.assertEqual(result['error'], 'POLICY_CLOCK_UNCONFIRMED')
        self.p['_policy_now'] = lambda: NOW + timedelta(hours=1, microseconds=-1)
        self.assertNotIn('error', self.p['_policy_fetch_window']('USD', None, NOW))
        self.p['_policy_now'] = lambda: None
        self.p['fetch_official_policy_rate_live'].reset_mock()
        self.assertEqual(self.p['refresh_all_verified_policy_rates'](), {})
        self.p['fetch_official_policy_rate_live'].assert_not_called()

    def test_policy_receipt_order_with_later_replacement_of_boj_terms(self):
        start = NOW - timedelta(seconds=2)
        for currency in ('USD', 'JPY'):
            proofs = self.valid(currency)['verification_evidence']
            proofs[1]['retrieved_at'] = (NOW-timedelta(seconds=1)).isoformat()
            self.p['fetch_official_policy_rate_live'] = Mock(return_value={'evidence': proofs})
            self.assertIn('error', self.p['_policy_fetch_window'](currency, None, start))
            if currency == 'JPY':
                proofs[0].update(source_url='https://www.boj.or.jp/en/',
                                 superseded_terms_source='https://www.boj.or.jp/en/mopo/measures/term_cond/yoryo36.htm')
                self.assertNotIn('error', self.p['_policy_fetch_window'](currency, None, start))

    def test_rate_request_guard_covers_unusable_times_and_transport_failures(self):
        from official_yields import timed_rate_request
        import requests
        for begin, end in ((None,NOW), (NOW, None), (NOW, NOW.replace(tzinfo=None)),
                           (NOW, NOW-timedelta(microseconds=1)), (NOW, OSError())):
            for failure in (None, requests.Timeout()):
                client = Mock()
                client.get.side_effect = failure
                with self.assertRaisesRegex(ValueError, '^RATE_CLOCK_UNCONFIRMED$'):
                    timed_rate_request(client, 'offline', clock=Mock(side_effect=[begin,end]))
                self.assertEqual(client.get.call_count, int(begin is not None))
        client = Mock()
        client.get.side_effect = requests.Timeout()
        with self.assertRaises(requests.Timeout):
            timed_rate_request(client, 'offline', clock=lambda: NOW)

    def test_policy_dates_must_be_calendar_days_in_cache(self):
        for field in ('last_policy_decision_date', 'rate_effective_date'):
            for value in ('2026-7-02', 'July 2026', '2026-07-02T00:00:00Z', '2026-02-29'):
                record = self.valid()
                record[field] = value
                self.assertFalse(self.p['_policy_proofs_valid'](record))
                self.assertFalse(live_data._policy_evidence_matches('USD', record,
                    live_data._strict_stamp(record['verified_at']), NOW))

    def test_ecb_series_identity_and_unambiguous_time_index(self):
        key = '0:0:0:0:0:0:0'
        dims = {'series': [{'values': [{'id': code}]} for code in ('B','U2','EUR','4F','KR','DFR','LEV')],
                'observation': [{'id': 'TIME_PERIOD', 'values': [{'id': '2026-01-02'}, {'id': '2026-01-05'}]}]}
        source = {'structure': {'dimensions': dims},
                  'dataSets': [{'series': {key: {'observations': {'1': [0.0], '0': [0.25]}}}}]}
        parse = self.p['_policy_deposit_rows']
        self.assertEqual(parse(source), [('2026-01-02',0.25), ('2026-01-05',0.0)])
        for fault in ('instrument', 'dataset', 'series', 'duplicate', 'negative', 'gap', 'alias', 'date', 'null'):
            with self.subTest(fault=fault):
                payload = deepcopy(source)
                axes = payload['structure']['dimensions']
                series = payload['dataSets'][0]['series']
                values = series[key]['observations']
                if fault == 'instrument':
                    axes['series'][5]['values'][0]['id'] = 'other'
                elif fault == 'dataset':
                    payload['dataSets'].append(payload['dataSets'][0])
                elif fault == 'series':
                    series['1'] = series[key]
                elif fault == 'duplicate':
                    axes['observation'][0]['values'][1]['id'] = '2026-01-02'
                elif fault == 'negative':
                    values['-1'] = values.pop('1')
                elif fault == 'gap':
                    values.pop('1')
                elif fault == 'alias':
                    values['01'] = values.pop('1')
                elif fault == 'date':
                    axes['observation'][0]['values'][1]['id'] = '2026-02-30'
                elif fault == 'null':
                    values['1'] = [None]
                with self.assertRaisesRegex(ValueError, '^INVALID_POLICY_SERIES$'):
                    parse(payload)

    def test_collection_clock_cannot_predate_a_rate_transfer(self):
        from official_yields import timed_rate_request
        from provider_transport import CollectorTransport
        clock = Mock(return_value=NOW)
        client = Mock()
        client.get.return_value = Mock(status_code=200, headers={})
        session = CollectorTransport(client=client, clock=clock)
        url = 'https://www.federalreserve.gov/official'
        timed_rate_request(session, url, clock=clock)
        self.assertEqual(session.rate_clock_floor, NOW)
        earlier = NOW - timedelta(microseconds=1)
        with self.assertRaisesRegex(ValueError, 'RATE_CLOCK_UNCONFIRMED'):
            timed_rate_request(session, url, clock=lambda: earlier)
        client.get.assert_called_once()
        with patch.object(live_data, 'now_utc', return_value=earlier), patch.object(live_data, 'load', return_value={}), \
                patch.object(live_data, 'save') as save:
            with self.assertRaisesRegex(ValueError, 'INVALID_COLLECTION_CLOCK'):
                live_data.collect(SimpleNamespace(requests=session))
            save.assert_not_called()

    def test_rate_clock_includes_transport_receipt_and_does_not_change_limits(self):
        from official_yields import timed_rate_request
        from provider_transport import CollectorTransport
        for status in (200, 503):
            with self.subTest(status=status):
                client = Mock()
                client.get.return_value = Mock(status_code=status, headers={})
                after = NOW + timedelta(microseconds=1)
                session = CollectorTransport(client=client, clock=Mock(side_effect=[NOW,after,after]))
                with self.assertRaisesRegex(ValueError, 'RATE_CLOCK_UNCONFIRMED'):
                    timed_rate_request(session, 'https://www.federalreserve.gov/doc', clock=lambda: NOW)
                self.assertNotIn('rate_check', client.get.call_args.kwargs)
                self.assertEqual(session.rate_clock_floor, after)
                self.assertEqual('www.federalreserve.gov' in session.cooldown, status==503)

    def test_ecb_api_contract_rejects_partial_and_redirect_before_fallback(self):
        url = "https://data-api.ecb.europa.eu/service/data/FM/B.U2.EUR.4F.KR.DFR.LEV"
        self.p['_policy_html'] = Mock(side_effect=AssertionError('Unexpected fallback'))
        for code, end in [(n, url) for n in (201, 204, 206, 301, 302, 304, 307, 308)] + [(200, url + '/other')]:
            with self.subTest(status=code):
                response = Mock(status_code=code, url=end)
                get = self.p['requests'].get = Mock(return_value=response)
                self.assertIn('error', self.p['fetch_official_policy_rate_live']('EUR'))
                self.assertIs(get.call_args.kwargs['allow_redirects'], False)
                get.assert_called_once()
                response.json.assert_not_called()
                self.p['_policy_html'].assert_not_called()
        ok = Mock(status_code=200, url=url + '?format=jsondata', history=[], headers={})
        self.p['requests'].get = Mock(return_value=ok)
        self.assertIs(self.p['_policy_request']('EUR', url, {'format':'jsondata'}), ok)

    def test_ecb_api_invalid_json_schema_or_http_error_cannot_use_fallback(self):
        import requests
        for failure in (requests.exceptions.JSONDecodeError('bad JSON', 'x', 0), KeyError('dataSets')):
            self.p['_policy_request'] = Mock(return_value=SimpleNamespace(json=Mock(side_effect=failure)))
            self.p['_policy_html'] = Mock(side_effect=AssertionError('No fallback for invalid data'))
            self.assertIn('error', self.p['fetch_official_policy_rate_live']('EUR'))
            self.p['_policy_html'].assert_not_called()
        self.p['_policy_request'] = Mock(side_effect=requests.HTTPError('HTTP 403'))
        self.assertIn('error', self.p['fetch_official_policy_rate_live']('EUR'))
        self.p['_policy_html'].assert_not_called()

    def boj_pending_fixture(self, current=1.0):
        self.p['_policy_now'] = lambda: datetime(2026, 9, 19, 12, tzinfo=timezone.utc)
        def html(currency, url):
            text = (f'4. Interest Rate The interest rate shall be {current} percent'
                    if 'yoryo36' in url else
                    '<a href="/k260918a.pdf">Change in the Guideline for Money Market Operations</a>'
                    '<a href="/k260731a.pdf">Statement on Monetary Policy</a>'
                    '<a href="/k260616a.pdf">Change in the Guideline for Money Market Operations</a>')
            return BeautifulSoup(text, 'html.parser')
        self.p['_policy_html'] = html
        self.p['_policy_pdf_text'] = lambda currency, url: (
            'The uncollateralized overnight call rate will remain at around 1.25 percent. '
            'The new guideline for money market operations will be effective from September 24, 2026.'
            if '260918' in url else
            'The uncollateralized overnight call rate will remain at around 1.0 percent. '
            'The new guideline for money market operations will be effective from June 17, 2026.')

    def test_boj_future_announcement_preserves_current_proofs_and_cold_episode(self):
        self.boj_pending_fixture()
        result = self.p['fetch_official_policy_rate_live']('JPY')
        self.assertNotIn('error', result)
        first, second = result['evidence']
        self.assertEqual((first['rate'], second['rate']), (1.0, 1.0))
        self.assertEqual(first['rate_effective_date'], '2026-06-17')
        self.assertTrue(second['source_url'].endswith('/k260616a.pdf'))
        self.assertTrue(second['decision_source'].endswith('/k260918a.pdf'))
        self.assertEqual(second['last_policy_decision_date'], '2026-09-18')
        self.assertEqual(second['announced_rate'], 1.25)
        self.assertEqual(second['valid_until'], '2026-09-23T15:00:00+00:00')
        self.p['POLICY_RATE_DEFINITIONS'] = {'JPY': self.p['POLICY_RATE_DEFINITIONS']['JPY']}
        obj = self.p['refresh_all_verified_policy_rates']()['JPY']
        self.assertTrue(self.p['policy_rate_is_usable'](obj))
        for stamp, expected in [('2026-09-23T14:59:59+00:00', True),
                                ('2026-09-23T15:00:00+00:00', False)]:
            self.p['_policy_now'] = lambda: datetime.fromisoformat(stamp)
            self.assertEqual(self.p['_policy_proofs_valid'](obj, check_age=False), expected)
        self.assertIn('error', self.p['fetch_official_policy_rate_live']('JPY'))
        self.p['fetch_official_policy_rate_live'] = lambda *a: {'error': 'Timeout', 'evidence': []}
        self.assertFalse(self.p['policy_rate_is_usable'](self.p['refresh_all_verified_policy_rates']()['JPY']))

    def test_boj_new_rate_only_after_tokyo_cutoff_and_fresh_matching_terms(self):
        self.boj_pending_fixture(current=1.25)
        self.assertIn('error', self.p['fetch_official_policy_rate_live']('JPY'))
        self.p['_policy_now'] = lambda: datetime(2026, 9, 23, 15, tzinfo=timezone.utc)
        self.p['POLICY_RATE_DEFINITIONS'] = {'JPY': self.p['POLICY_RATE_DEFINITIONS']['JPY']}
        obj = self.p['refresh_all_verified_policy_rates']()['JPY']
        self.assertEqual(obj['rate'], 1.25)
        self.assertEqual(obj['rate_effective_date'], '2026-09-24')
        self.assertTrue(self.p['policy_rate_is_usable'](obj))
        self.assertNotIn('announced_rate', obj['verification_evidence'][1])

    def boj_lagging_terms_fixture(self, revision='June 16, 2026', guideline='1.25'):
        self.boj_pending_fixture(current=1.0)
        original = self.p['_policy_html']
        requested = []
        def html(currency, url):
            requested.append(url)
            if 'yoryo36' in url:
                return BeautifulSoup(f'Revision : {revision} 1. Purpose '
                                     '4. Interest Rate The interest rate shall be 1.0 percent', 'html.parser')
            if url == 'https://www.boj.or.jp/en/':
                return BeautifulSoup('The Bank\'s Market Operations '
                                     'Interest Rate Applied to the Complementary Deposit Facility '
                                     '1.25% since September 24, 2026 '
                                     'Guideline The Bank will encourage the uncollateralized '
                                     f'overnight call rate to remain at around {guideline} percent.', 'html.parser')
            return original(currency, url)
        self.p['_policy_html'] = html
        return requested

    def test_boj_lagging_terms_use_current_guideline_only_after_effective_date(self):
        requested = self.boj_lagging_terms_fixture()
        before = self.p['fetch_official_policy_rate_live']('JPY')
        self.assertNotIn('error', before)
        self.assertEqual([p['rate'] for p in before['evidence']], [1.0, 1.0])
        self.assertNotIn('https://www.boj.or.jp/en/', requested)
        self.p['_policy_now'] = lambda: datetime(2026, 9, 23, 15, tzinfo=timezone.utc)
        after = self.p['fetch_official_policy_rate_live']('JPY')
        self.assertNotIn('error', after)
        first, second = after['evidence']
        self.assertEqual((first['rate'], second['rate']), (1.25, 1.25))
        self.assertEqual(first['source_url'], 'https://www.boj.or.jp/en/')
        self.assertEqual(first['rate_effective_date'], '2026-09-24')
        self.assertEqual(first['superseded_terms_source'],
                         'https://www.boj.or.jp/en/mopo/measures/term_cond/yoryo36.htm')
        self.assertEqual(first['superseded_terms_rate'], 1.0)
        self.assertEqual(first['superseded_terms_revision_date'], '2026-06-16')
        self.assertTrue(second['source_url'].endswith('/k260918a.pdf'))
        self.p['POLICY_RATE_DEFINITIONS'] = {'JPY': self.p['POLICY_RATE_DEFINITIONS']['JPY']}
        obj = self.p['refresh_all_verified_policy_rates']()['JPY']
        self.assertTrue(self.p['policy_rate_is_usable'](obj))
        self.assertEqual(obj['rate_effective_date'], '2026-09-24')

    def test_boj_lagging_terms_need_older_revision_and_matching_guideline(self):
        self.p['_policy_now'] = lambda: datetime(2026, 9, 24, 0, tzinfo=timezone.utc)
        for revision, guideline in [('September 18, 2026', '1.25'),
                                    ('unknown', '1.25'),
                                    ('June 16, 2026', '1.0'),
                                    ('June 16, 2026', '1.25 Guideline The Bank will encourage '
                                     'the uncollateralized overnight call rate to remain at around 1.0')]:
            with self.subTest(revision=revision, guideline=guideline):
                self.boj_lagging_terms_fixture(revision, guideline)
                self.p['_policy_now'] = lambda: datetime(2026, 9, 24, 0, tzinfo=timezone.utc)
                self.assertIn('error', self.p['fetch_official_policy_rate_live']('JPY'))

    def test_boj_explicit_homepage_conflict_blocks_previously_verified_rate(self):
        self.boj_lagging_terms_fixture()
        self.p['_policy_now'] = lambda: datetime(2026, 9, 24, 0, tzinfo=timezone.utc)
        self.p['POLICY_RATE_DEFINITIONS'] = {'JPY': self.p['POLICY_RATE_DEFINITIONS']['JPY']}
        previous = self.p['refresh_all_verified_policy_rates']()['JPY']
        self.assertTrue(self.p['policy_rate_is_usable'](previous))
        self.boj_lagging_terms_fixture(guideline='1.0')
        self.p['_policy_now'] = lambda: datetime(2026, 9, 24, 2, tzinfo=timezone.utc)
        result = self.p['refresh_all_verified_policy_rates']()['JPY']
        self.assertEqual(result['rate'], 1.25)
        self.assertEqual(result['verification_status'], '🔴 UNVERIFIED CHANGE')
        self.assertFalse(self.p['policy_rate_is_usable'](result))

    def test_boj_homepage_cannot_activate_unconfirmed_or_future_change(self):
        self.boj_lagging_terms_fixture()
        self.p['_policy_now'] = lambda: datetime(2026, 9, 24, 0, tzinfo=timezone.utc)
        original = self.p['_policy_pdf_text']
        self.p['_policy_pdf_text'] = lambda c, u: original(c, u).replace(
            'September 24, 2026', 'September 25, 2026') if '260918' in u else original(c, u)
        result = self.p['fetch_official_policy_rate_live']('JPY')
        self.assertNotIn('error', result)
        self.assertEqual([proof['rate'] for proof in result['evidence']], [1.0, 1.0])
        self.assertEqual(result['evidence'][1]['announced_effective_date'], '2026-09-25')
        self.p['_policy_now'] = lambda: datetime(2026, 9, 24, 15, tzinfo=timezone.utc)
        result = self.p['fetch_official_policy_rate_live']('JPY')
        self.assertNotIn('error', result)
        self.assertEqual([proof['rate'] for proof in result['evidence']], [1.25, 1.25])

    def test_boj_missing_effective_or_conflicting_current_episode_fails(self):
        for replacement in ('September 24, 2026', 'June 17, 2026'):
            self.boj_pending_fixture()
            original = self.p['_policy_pdf_text']
            self.p['_policy_pdf_text'] = lambda c, u: original(c, u).replace(replacement, 'unknown')
            self.assertIn('error', self.p['fetch_official_policy_rate_live']('JPY'))
        self.boj_pending_fixture(current=0.75)
        self.assertIn('error', self.p['fetch_official_policy_rate_live']('JPY'))

    def test_boj_january_hold_recovers_previous_year_episode_without_old_decision(self):
        self.p['_policy_now'] = lambda: datetime(2027, 1, 25, 12, tzinfo=timezone.utc)
        requested = []
        def html(currency, url):
            requested.append(url)
            if 'yoryo36' in url:
                text = '4. Interest Rate The interest rate shall be 1.25 percent'
            elif 'mpr_2027' in url:
                text = '<a href="k270122a.pdf">Statement on Monetary Policy</a>'
            elif 'mpr_2026' in url:
                text = '<a href="k260918a.pdf">Change in the Guideline for Money Market Operations</a>'
            else:
                raise AssertionError('Unnecessary year fetch')
            return BeautifulSoup(text, 'html.parser')
        self.p['_policy_html'] = html
        self.p['_policy_pdf_text'] = lambda c, u: (
            'The uncollateralized overnight call rate will remain at around 1.25 percent.'
            + (' The new guideline will be effective from September 24, 2026.' if '260918' in u else ''))
        result = self.p['fetch_official_policy_rate_live']('JPY')
        self.assertNotIn('error', result)
        first, second = result['evidence']
        self.assertEqual(first['rate_effective_date'], '2026-09-24')
        self.assertTrue(first['effective_date_source'].endswith('/mpr_2026/k260918a.pdf'))
        self.assertEqual(second['last_policy_decision_date'], '2027-01-22')
        self.assertTrue(second['source_url'].endswith('/mpr_2027/k270122a.pdf'))
        self.assertEqual(len(requested), 3)

    def test_boj_episode_lookup_has_finite_year_bound(self):
        self.p['_policy_now'] = lambda: datetime(2027, 1, 25, 12, tzinfo=timezone.utc)
        requests = []
        self.p['_policy_html'] = lambda c, u: requests.append(u) or BeautifulSoup('', 'html.parser')
        self.assertEqual(list(self.p['_policy_boj_change_links'](
            'https://www.boj.or.jp/en/mopo/mpmdeci/mpr_2027/index.htm',
            BeautifulSoup('', 'html.parser'), '2027-01-22')), [])
        self.assertEqual(len(requests), 2)
        self.assertTrue(requests[-1].endswith('/mpr_2025/index.htm'))

    def _boj_transport(self, status=404, suffix='', history=False, headers=None, prior_status=200):
        import requests
        from provider_transport import CollectorTransport
        clock = lambda: datetime(2026, 12, 31, 16, tzinfo=timezone.utc)
        self.p['_policy_now'] = clock
        def get(url, **kwargs):
            result = requests.Response()
            result.status_code = status if 'mpr_2027' in url else prior_status
            result.url = url + suffix
            result.history = [requests.Response()] if history else []
            result.headers.update(headers or {})
            result._content = (b'ignored error body' if result.status_code != 200 else
                               b'<a href="k261218a.pdf">Statement on Monetary Policy</a>')
            return result
        client = Mock()
        client.get.side_effect = get
        session = CollectorTransport(client=client, clock=clock, status_path=Path(self.tmp.name) / "none")
        self.p['requests'] = session
        return session

    def test_boj_year_rollover_through_real_collector_keeps_errors_private(self):
        session = self._boj_transport()
        for attempt in range(2):
            index, _, day, _, indexes = self.p['_policy_boj_latest_decision']()
            self.assertTrue(index.endswith("/mpr_2026/index.htm"))
            self.assertEqual(day, '2026-12-18')
            self.assertEqual(len(indexes), 2)
        self.assertEqual(session.client.get.call_count, 2)
        failed, = [r for r in session.responses.values() if r.status_code == 404]
        self.assertEqual(failed.url, 'https://www.boj.or.jp')
        self.assertEqual(failed.content, b'')
        self.assertNotIn('mpr_', json.dumps(session.usage))
        self.assertNotIn('ignored error body', json.dumps(session.usage))

    def test_boj_unconfirmed_404_never_uses_prior_year(self):
        import requests
        for kwargs in (dict(status=403), dict(status=503), dict(history=True), dict(suffix='?other'),
                       dict(headers={'Retry-After': '60'}), dict(headers={'Location': '/other'}),
                       dict(headers={'Content-Range': 'bytes 1-3/10'})):
            with self.subTest(case=kwargs):
                session = self._boj_transport(**kwargs)
                with self.assertRaises(requests.HTTPError):
                    self.p['_policy_boj_latest_decision']()
                self.assertEqual(session.client.get.call_count, 1)
                self.assertFalse(any(hasattr(r, '_boj_missing_index_year') for r in session.responses.values()))

    def test_boj_missing_prior_year_stops_without_another_fallback(self):
        import requests
        session = self._boj_transport(prior_status=404)
        with self.assertRaises(requests.HTTPError):
            self.p['_policy_boj_latest_decision']()
        self.assertEqual(session.client.get.call_count, 2)

    def test_boj_year_opening_empty_or_404_index_uses_last_decision_once(self):
        import requests
        for missing in (False, True):
            with self.subTest(missing=missing):
                # Already January in Tokyo while still December in UTC.
                self.p['_policy_now'] = lambda: datetime(2026, 12, 31, 16, tzinfo=timezone.utc)
                requested = []
                def html(currency, url):
                    requested.append(url)
                    if 'yoryo36' in url:
                        body = '4. Interest Rate The interest rate shall be 1.25 percent'
                    elif 'mpr_2027' in url:
                        if missing:
                            response = requests.Response()
                            response.status_code, response.url = 404, url
                            raise requests.HTTPError(response=response)
                        body = '<h1>Monetary Policy Releases 2027</h1>'
                    elif 'mpr_2026' in url:
                        body = ('<a href="k261218a.pdf">Statement on Monetary Policy</a>'
                                '<a href="k260918a.pdf">Change in the Guideline for Money Market Operations</a>')
                    else:
                        raise AssertionError('Unexpected extra index')
                    return BeautifulSoup(body, 'html.parser')
                self.p['_policy_html'] = html
                self.p['_policy_pdf_text'] = lambda c, u: (
                    'The uncollateralized overnight call rate remains at around 1.25 percent.'
                    + (' The new guideline will be effective from September 24, 2026.' if '260918' in u else ''))
                result = self.p['fetch_official_policy_rate_live']('JPY')
                self.assertNotIn('error', result)
                first, second = result['evidence']
                self.assertEqual(first['rate_effective_date'], '2026-09-24')
                self.assertEqual(second['last_policy_decision_date'], '2026-12-18')
                self.assertTrue(second['source_url'].endswith('/k261218a.pdf'))
                self.assertEqual(len(requested), 3)
                self.assertEqual(len(set(requested)), 3)

    def test_boj_year_opening_transport_or_date_conflict_cannot_fallback(self):
        import requests
        self.p['_policy_now'] = lambda: datetime(2027, 1, 5, tzinfo=timezone.utc)
        for failure in ('timeout', '403', '500', 'foreign404', 'redirect404', 'wrongyear', 'invaliddate', 'garbage', 'login'):
            with self.subTest(failure=failure):
                requested = []
                def html(currency, url):
                    requested.append(url)
                    if 'yoryo36' in url:
                        return BeautifulSoup('4. Interest Rate The interest rate shall be 1.25 percent', 'html.parser')
                    self.assertIn('mpr_2027', url)
                    if failure == 'timeout':
                        raise requests.Timeout()
                    if failure in ('403', '500', 'foreign404', 'redirect404'):
                        response = requests.Response()
                        response.status_code = 404 if failure.endswith('404') else int(failure)
                        response.url = ('https://example.com/missing' if failure == 'foreign404' else
                                        'https://www.boj.or.jp/en/missing' if failure == 'redirect404' else url)
                        raise requests.HTTPError(response=response)
                    if failure in ('garbage', 'login'):
                        return BeautifulSoup('' if failure == 'garbage' else '<h1>Sign in</h1>', 'html.parser')
                    return BeautifulSoup('<a href="k' + ('261218' if failure == 'wrongyear' else '271332')
                                         + 'a.pdf">Statement</a>', 'html.parser')
                self.p['_policy_html'] = html
                result = self.p['fetch_official_policy_rate_live']('JPY')
                self.assertIn('error', result)
                self.assertEqual(len(requested), 2)

    def test_boj_latest_decision_discovery_stops_after_previous_year(self):
        self.p['_policy_now'] = lambda: datetime(2027, 1, 5, tzinfo=timezone.utc)
        self.p['_policy_html'] = Mock(side_effect=lambda c, u: BeautifulSoup(
            '<h1>Monetary Policy Releases ' + ('2027' if '2027' in u else '2026') + '</h1>', 'html.parser'))
        with self.assertRaisesRegex(ValueError, 'OFFICIAL_DECISION_NOT_FOUND'):
            self.p['_policy_boj_latest_decision']()
        self.assertEqual(self.p['_policy_html'].call_count, 2)

    def test_swiss_rate_uses_the_dated_page_directly_and_still_refuses_redirects(self):
        import requests

        host = "https://www.snb.ch"
        current = host + "/en/srv/current_interest_exchange_rates"
        decisions = host + "/en/the-snb/mandates-goals/monetary-policy/decisions"
        statement = host + "/en/pub/pre_20260618"
        documents = {
            current: "SNB policy rate 0.00% valid from 03.04.2026",
            decisions: '<a href="/en/pub/pre_20260618">Decision</a>',
            statement: "The SNB policy rate remains at 0.00%",
        }
        seen = []

        def respond(url, **options):
            self.assertIs(options["allow_redirects"], False)
            seen.append(url)
            response = requests.Response()
            response.url = url
            response.status_code = 301 if url == moved else 200
            response._content = documents[url].encode()
            if url == moved:
                response.headers["Location"] = host + "/en/"
            return response

        self.p["requests"].get.side_effect = respond
        for moved in (None, current, decisions, statement):
            with self.subTest(moved=moved):
                seen.clear()
                result = self.p["fetch_official_policy_rate_live"]("CHF")
                if moved is None:
                    self.assertEqual(seen, list(documents))
                    self.assertNotIn("error", result)
                    first, second = result["evidence"]
                    self.assertEqual((first["rate"], second["rate"]), (0, 0))
                    self.assertEqual(first["rate_effective_date"], "2026-04-03")
                    self.assertEqual(second["last_policy_decision_date"], "2026-06-18")
                else:
                    self.assertIn("error", result)
                    self.assertEqual(seen, list(documents)[:list(documents).index(moved) + 1])

    def test_all_eight_parsers_with_official_document_formats(self):
        # Synthetic fixtures deliberately include hold rows, competing instruments,
        # a non-English ECB link and BOJ PDF word splitting seen in real responses.
        tables={
          'GBP':'<tr><td>18 Dec 2025</td><td>3.75</td></tr><tr><td>7 Aug 2025</td><td>4</td></tr>',
          'AUD':'<tr><td>12 Aug 2026</td><td>0</td><td>4.35</td><td><a href="/decision">Statement</a></td></tr><tr><td>6 May 2026</td><td>.25</td><td>4.35</td></tr><tr><td>18 Mar 2026</td><td>0</td><td>4.1</td></tr>',
          'NZD':'<tr><td>2 September 2026</td><td>2.75</td><td><a href="/decision">Media release</a></td></tr><tr><td>8 July 2026</td><td>2.5</td></tr>',
          'EUR':'<tr><td>2026</td><td>17 Jun.</td><td>2.25</td><td>2.40</td><td>-</td><td>2.65</td></tr><tr><td>2025</td><td>11 Jun.</td><td>2</td><td>2.15</td><td>-</td><td>2.40</td></tr>'}
        def html(currency,url):
            if 'Bank-Rate.asp' in url or url.endswith('cash-rate/') or url.endswith('monetary-policy-decisions') or 'key_ecb_interest_rates' in url:
                text='<table>'+tables[currency]+'</table> following day'
            elif currency=='USD':
                text='<a href="/newsevents/pressreleases/monetary20260729a.htm">Statement</a>' if 'fomccalendars' in url else 'maintain the target range for the federal funds rate at 3-1/2 to 3-3/4 percent'
            elif currency=='EUR':
                text='<a href="/ecb.mp260723~a.sv.html">SV</a><a href="/ecb.mp260723~a.en.html">EN</a>' if url.endswith('index.en.html') else 'The deposit facility will remain unchanged at 2.25%'
                if url.endswith('.sv.html'): raise AssertionError('Parser selected non-English document')
            elif currency=='GBP': text='Current Bank Rate 3.75% Published on 30 July 2026'
            elif currency=='CAD': text='<a href="/2026/09/fad-press-release-2026-09-02/">Decision</a>' if 'key-interest-rate' in url else 'hold its target for the overnight rate at 2.25%'
            elif currency=='CHF': text='SNB policy rate 0.00% valid from 20.06.2025' if 'current_interest' in url else '<a href="/pre_20260618">Decision</a>' if url.endswith('/decisions') else 'leave the SNB policy rate unchanged at 0%'
            elif currency=='AUD': text='<time datetime="2026-08-11"></time> leave the cash rate target unchanged at 4.35 per cent'
            elif currency=='NZD': text='<time datetime="2026-09-02"></time> increase the Official Cash Rate (OCR) to 2.75%'
            else: text='4. Interest Rate The interest rate shall be 1.0 percent' if 'yoryo36' in url else '<a href="/k260731a.pdf">Statement</a><a href="/k260616a.pdf">Change in the Guideline for Money Market Operations</a>'
            return BeautifulSoup(text,'html.parser')
        def request(currency,url,params=None):
            payload={'observations':[{'date':'2025-12-10','value':'3.75'},{'date':'2025-12-11','value':'3.5'}]} if currency=='USD' else {'observations':[{'d':'2025-10-29','V39079':{'v':'2.5'}},{'d':'2025-10-30','V39079':{'v':'2.25'}}]} if currency=='CAD' else {'dataSets':[{'series':{'0':{'observations':{'0':[2.0],'1':[2.25]}}}}], 'structure':{'dimensions':{'observation':[{'values':[{'id':'2025-06-11'},{'id':'2026-06-17'}]}]}}}
            return SimpleNamespace(json=lambda:payload)
        self.p['_policy_html']=html; self.p['_policy_request']=request
        self.p['_policy_pdf_text']=lambda currency,url: ('The uncollateralized o vernight call rate will remain at around 1.0 percent.'
            + (' The new guideline will be effective from June 17, 2026.' if '260616' in url else ''))
        expected={'USD':(3.5,'2025-12-11'),'EUR':(2.25,'2026-06-17'),'GBP':(3.75,'2025-12-18'),'CAD':(2.25,'2025-10-30'),'CHF':(0,'2025-06-20'),'AUD':(4.35,'2026-05-06'),'NZD':(2.75,'2026-09-02'),'JPY':(1,'2026-06-17')}
        for currency,(rate,date) in expected.items():
            with self.subTest(currency=currency):
                result=self.p['fetch_official_policy_rate_live'](currency,fred_key='offline-fixture')
                self.assertNotIn('error',result)
                first,second=result['evidence']
                self.assertEqual(first['rate'],rate); self.assertEqual(second['rate'],rate)
                self.assertEqual(first['rate_effective_date'],date)
                self.assertTrue(second['last_policy_decision_date'])


if __name__ == '__main__':
    unittest.main()
