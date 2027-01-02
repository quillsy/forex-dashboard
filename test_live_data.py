import copy
import json
import os
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import Mock, MagicMock, patch

import requests
import live_data as live
from provider_transport import CollectorTransport

NOW = datetime(2026, 9, 7, 12, tzinfo=timezone.utc)

from test_table_support import render_status_for_test


def treasury_fixture(day, policy, bond):
    from official_yields import TREASURY_SOURCE, TREASURY_XML_URL
    return dict(policy_rate=policy, yield_2y=bond, date=day, value=None, frequency="daily",
                unit="percent per annum", source=TREASURY_SOURCE,
                series_id="BC_2YEAR (FRED equivalent DGS2)",
                source_url=TREASURY_XML_URL + "?data=daily_treasury_yield_curve")


def pmi_fixture(day='2026-08-01', **changes):
    """Isolated checks of the pair contract, without claiming release rights."""
    return dict({'date': day, 'm_ref': day, 's_ref': day, 'm_last': 54., 's_last': 51.,
                 'm_src': 'Fixture M', 's_src': 'Fixture S', 'value': 52.5,
                 'unit': 'index', 'frequency': 'monthly'}, **changes)


class PmiCacheTests(unittest.TestCase):
    @patch("live_data.publication_hold", return_value=None)
    def test_final_pair_waits_for_month_end_in_each_survey_market(self, _licensed):
        # Midnight at the start of September in each survey market, expressed in UTC.
        boundaries = dict(USD="09-01T04", EUR="08-31T22", GBP="08-31T23", CHF="08-31T22",
                          CAD="09-01T04", JPY="08-31T15", AUD="08-31T14", NZD="08-31T12")
        self.assertEqual(set(boundaries), set(live.CURRENCIES))
        for code, utc_time in boundaries.items():
            with self.subTest(code=code):
                end = datetime.fromisoformat("2026-" + utc_time + ":00:00+00:00")
                before = (end - timedelta(microseconds=1)).isoformat()
                def build(checked, published):
                    return live.build_record("PMI", 25, pmi_fixture(published_at=published), "FRESH",
                                             checked, currency=code)
                self.assertIsNone(build(before, None)["score"])
                self.assertIsNone(build(NOW.isoformat(), before)["score"])
                valid = build(end.isoformat(), end.isoformat())
                self.assertTrue(live.eligible(valid, end, "PMI", code)[0])

    @patch("live_data.publication_hold", return_value=None)
    def test_pmi_pair_cannot_move_the_publication_time_or_outlive_its_batch(self, _licensed):
        published = NOW - timedelta(hours=1)
        valid = live.build_record("PMI", 25, pmi_fixture(published_at=published.isoformat()),
                                  "FRESH", NOW.isoformat(), currency="USD")
        batch = {"completed_at": NOW.isoformat()}
        self.assertTrue(live.eligible(valid, NOW, "PMI", "USD", batch=batch)[0])
        for other in (None, (published - timedelta(seconds=1)).isoformat()):
            changed = copy.deepcopy(valid)
            changed["observation"]["published_at"] = other
            self.assertFalse(live.eligible(changed, NOW, "PMI", "USD", batch=batch)[0])
        for at in (None, (NOW-timedelta(seconds=1)).isoformat(), (NOW+timedelta(seconds=1)).isoformat()):
            self.assertFalse(live.eligible(valid, NOW, "PMI", "USD", batch={"completed_at": at})[0])

    @patch('live_data.publication_hold', return_value=None)
    def test_core_pair_round_trip_uses_normalized_month_and_both_labels(self, _licensed):
        from test_core_regressions import load_core
        core = load_core()
        source = core['get_all_pmi_data']()['USD']
        source.update(m_src='Fixture M', s_src='Fixture S')
        core['get_all_pmi_data'] = lambda *a, **k: {'USD': source}
        details = core['compute_currency_details']('USD', NOW.date().isoformat(), factors_to_refresh=['PMI'])
        row = live.build_record('PMI', details['PMI'], details['_observations']['PMI'],
                                details['_freshness']['PMI'], NOW.isoformat())
        self.assertTrue(live.eligible(row, NOW, 'PMI', 'USD')[0])
        for field in ('date', 'm_ref', 's_ref'):
            self.assertEqual(row['observation'][field], '2026-08-01')
        for field in ('m_src', 's_src'):
            self.assertEqual(row['observation'][field], source[field])

    def test_simulated_country_clearance_never_applies_to_the_other_currencies(self):
        def hold(currency, factor):
            return None if currency == 'NZD' and factor == 'PMI' else 'held'

        with patch.object(live, 'publication_hold', side_effect=hold):
            prior = live.build_record('PMI', 25, pmi_fixture(), 'FRESH', NOW.isoformat(), currency='NZD')
            self.assertTrue(live.eligible(prior, NOW, 'PMI', 'NZD')[0])
            for code in (*live.CURRENCIES, None):
                candidate = live.build_record('PMI', None, {}, 'UNAVAILABLE', NOW.isoformat(),
                                              prior, 'SOURCE_UNAVAILABLE', currency=code)
                self.assertEqual(candidate['score'] is not None, code == 'NZD')
                self.assertEqual(live.eligible(prior, NOW, 'PMI', code)[0], code == 'NZD')
                if code != 'NZD':
                    self.assertEqual(candidate['observation'], {})

    def test_hold_blocks_creation_and_reuse_even_with_a_mathematically_valid_pair(self):
        with patch.object(live, 'publication_hold', return_value=None):
            prior = live.build_record('PMI', 25, pmi_fixture(), 'FRESH', NOW.isoformat())
            self.assertTrue(live.eligible(prior, NOW, 'PMI', 'EUR')[0])
        for score, obs, validation in ((25, pmi_fixture(), 'VALID'), (None, {}, 'SOURCE_UNAVAILABLE')):
            row = live.build_record('PMI', score, obs, 'FRESH', NOW.isoformat(), prior, validation)
            self.assertIsNone(row['score'])
            self.assertEqual(row['observation'], {})
        for currency in live.CURRENCIES:
            self.assertFalse(live.eligible(prior, NOW, 'PMI', currency)[0])

    @patch('live_data.publication_hold', return_value=None)
    def test_pair_rechecked_on_write_read_and_reuse(self, _licensed):
        observation = pmi_fixture(next_due_at=(NOW + timedelta(days=2)).isoformat())
        valid = live.build_record('PMI', 25, observation, 'FRESH', NOW.isoformat())
        self.assertTrue(live.record_not_due(valid, 'EUR', 'PMI', NOW))
        bad = [{'date': '2026-08-31'}, {'value': 52}, {'frequency': 'quarterly'}, {'unit': 'percent'},
               {'freshness': 'STALE'}, {'source_url': 'unapproved'}, {'raw_response': {}},
               {'published_at': (NOW + timedelta(seconds=1)).isoformat()}]
        for component in ('m', 's'):
            bad.extend({component + '_last': value} for value in
                       (None, True, 0, -1, 101, float('nan'), float('inf'), '54'))
            bad.extend({component + '_ref': ref} for ref in (None, 'Aug/26', '2026-07-01', '2026-10-01'))
            bad.extend({component + '_src': src} for src in (None, ' ', 'N/A', 'https://example.invalid/'))
            bad.append({component + '_freshness': 'STALE'})
        for changes in bad:
            with self.subTest(changes=changes):
                row = live.build_record('PMI', 25, dict(observation, **changes), 'FRESH', NOW.isoformat())
                self.assertIsNone(row['score'])
                self.assertEqual(row['observation'], {})
                cached = copy.deepcopy(valid)
                cached['observation'].update(changes)
                self.assertFalse(live.record_not_due(cached, 'EUR', 'PMI', NOW))
                data = {'completed_at': NOW.isoformat(), 'currencies': {'EUR': {'PMI': cached}}}
                self.assertIsNone(live.details('EUR', NOW, data)['PMI'])
        for score in (True, '25', 20, float('nan')):
            self.assertIsNone(live.build_record('PMI', score, observation, 'FRESH', NOW.isoformat())['score'])
            self.assertFalse(live.eligible(dict(valid, score=score), NOW, 'PMI', 'EUR')[0])

    @patch('live_data.publication_hold', return_value=None)
    def test_outage_cannot_hide_components_or_renew_a_cached_pair(self, _licensed):
        due = NOW + timedelta(hours=2)
        observation = pmi_fixture(next_due_at=due.isoformat())
        prior = live.build_record('PMI', 25, observation, 'FRESH', NOW.isoformat())
        def outage(obs, old=prior, when=NOW + timedelta(minutes=5)):
            return live.build_record('PMI', None, obs, None, when.isoformat(), old, 'SOURCE_UNAVAILABLE')
        retained = outage({'frequency': 'monthly', 'published_at': None})
        self.assertEqual(retained['last_error'], 'SOURCE_UNAVAILABLE')
        for field in ('score', 'checked_at', 'next_due_at', 'expires_at', 'observation'):
            self.assertEqual(retained[field], prior[field])
        self.assertIsNone(outage({}, when=due)['score'])
        self.assertIsNone(outage({}, old=dict(prior, score=0))['score'])
        for component in ('m', 's'):
            for suffix, value in (('_last', 53), ('_ref', '2026-09-01'), ('_src', 'Fixture change')):
                self.assertIsNone(outage({component + suffix: value})['score'])
        self.assertIsNone(outage(pmi_fixture(m_last=53, s_last=52))['score'])
        incomplete = copy.deepcopy(prior)
        incomplete['observation'].pop('s_last')
        self.assertIsNone(outage({}, old=incomplete)['score'])

    @patch('live_data.publication_hold', return_value=None)
    def test_age_and_score_bounds_are_independent_of_cached_totals(self, _licensed):
        for index, expected in ((100, 100), (1, -100), (50, 0)):
            obs = pmi_fixture('2026-06-01', value=index, m_last=index, s_last=index)
            aged = live.build_record('PMI', expected, obs, 'AGING', NOW.isoformat())
            self.assertTrue(live.eligible(aged, NOW, 'PMI', 'EUR')[0])
            self.assertIsNone(live.build_record('PMI', expected, obs, 'FRESH', NOW.isoformat())['score'])
            # A stale pair cannot be revived by editing its outer deadlines.
            future = (NOW + timedelta(days=50)).isoformat()
            aged.update(expires_at=future, next_due_at=future)
            self.assertFalse(live.eligible(aged, NOW + timedelta(days=30), 'PMI', 'EUR')[0])
        self.assertIsNone(live.build_record('PMI', 25, pmi_fixture('2026-10-01'), 'FRESH', NOW.isoformat())['score'])


class LiveDataTests(unittest.TestCase):
    def eurostat_gdp_period(self, quarter='2026-Q3', value=1.3):
        # Pure future fixture: this is not a published Q3 value or release time.
        from test_official_macro import fixture
        from official_macro import parse_eurostat_observation
        data = fixture('GDP')
        if quarter == '2026-Q3':
            data['dimension']['time']['category']['index'][quarter] = 2
            data['size'][-1] = 3
            data['value']['2'] = value
        else:
            data['value']['1'] = value
        return parse_eurostat_observation(data, 'GDP', now=datetime(2026,11,1,12,tzinfo=timezone.utc))

    def test_eurostat_gdp_qualified_quarter_cannot_roll_back_after_restart(self):
        now = datetime(2026,11,1,12,tzinfo=timezone.utc)
        latest = self.eurostat_gdp_period()
        prior = live.build_record('GDP',25,latest,'FRESH',(now-timedelta(seconds=1)).isoformat())
        self.assertTrue(live.eligible(prior,now,'GDP','EUR')[0])
        for restart in range(2):
            with tempfile.TemporaryDirectory() as folder:
                path=Path(folder)/'live.json'
                live.save({'model_version':live.MODEL,'completed_at':now.isoformat(),'currencies':{'EUR':{'GDP':prior}}},path)
                prior=live.load(path)['currencies']['EUR']['GDP']
            earlier = self.eurostat_gdp_period('2026-Q2',1.2)
            prior = live.build_record('GDP',20,earlier,'FRESH',now.isoformat(),prior)
            allowed,reason=live.eligible(prior,now,'GDP','EUR')
            self.assertFalse(allowed); self.assertIn('Ältere Referenzperiode',reason)
            self.assertEqual(prior['release_frontier']['latest_date'],'2026-09-30')
            self.assertIsNone(prior['next_due_at'])
            self.assertIsNone(prior['published_at'])
            view=live.details('EUR',now,{'model_version':live.MODEL,'completed_at':now.isoformat(),'currencies':{'EUR':{'GDP':prior}}})
            self.assertIsNone(view['GDP']); self.assertIn('Ältere Referenzperiode',view['_blocking_reasons']['GDP'])

    def test_eurostat_gdp_rejects_invented_release_metadata_in_every_reader_path(self):
        now = datetime(2026,11,1,12,tzinfo=timezone.utc)
        prior = live.build_record('GDP',25,self.eurostat_gdp_period(),'FRESH',now.isoformat())
        due = (now + timedelta(days=10)).isoformat()
        changes = (('record',{'next_due_at':due}),
                   ('observation',{'next_due_at':due}),
                   ('observation',{'next_due_precision':'official_scheduled_time'}),
                   ('observation',{'next_due_at':due,'next_due_precision':'official_scheduled_time'}),
                   ('release_frontier',{'next_due_at':due}),
                   ('release_frontier',{'next_due_at':due,'next_due_precision':'official_scheduled_time'}))
        for layer,change in changes:
            with self.subTest(layer=layer,change=change):
                row = copy.deepcopy(prior)
                (row if layer == 'record' else row[layer]).update(change)
                row = json.loads(json.dumps(row))
                for minutes in (0,60,120):
                    at = now + timedelta(minutes=minutes)
                    self.assertFalse(live.eligible(row,at,'GDP','EUR')[0])
                    self.assertFalse(live.record_not_due(row,'EUR','GDP',at))
                    view = live.details('EUR',at,{'completed_at':now.isoformat(),
                        'currencies':{'EUR':{'GDP':row}}})
                    self.assertIsNone(view['GDP'])
                    self.assertIsNotNone(view['_blocking_reasons']['GDP'])
        for legacy in (False,True):
            row = copy.deepcopy(prior)
            if legacy:
                row.pop('release_frontier'); row.pop('next_due_at')
                row['observation'].pop('next_due_at',None)
                row['observation'].pop('next_due_precision',None)
            self.assertTrue(live.eligible(row,now+timedelta(minutes=59),'GDP','EUR')[0])
            self.assertFalse(live.eligible(row,now+timedelta(hours=1),'GDP','EUR')[0])

    def test_eurostat_gdp_invented_deadline_cannot_advance_a_qualified_floor(self):
        now = datetime(2027,1,15,12,tzinfo=timezone.utc)
        obs = self.eurostat_gdp_period()
        prior = live.build_record('GDP',25,obs,'FRESH',now.isoformat())
        successor = dict(obs,date='2026-12-31',reference_period='2026-Q4',value=1.4)
        due = (now + timedelta(days=10)).isoformat()
        for fields in ({'next_due_at':due},{'next_due_precision':'official_scheduled_time'},
                       {'next_due_at':due,'next_due_precision':'official_scheduled_time'}):
            with self.subTest(fields=fields):
                failed = live.build_record('GDP',30,dict(successor,**fields),'FRESH',now.isoformat(),prior)
                self.assertFalse(live.eligible(failed,now,'GDP','EUR')[0])
                self.assertEqual(failed['release_frontier'],prior['release_frontier'])
                failed = json.loads(json.dumps(failed))
                recovered = live.build_record('GDP',25,obs,'FRESH',now.isoformat(),failed)
                self.assertTrue(live.eligible(recovered,now,'GDP','EUR')[0])
                self.assertEqual(recovered['release_frontier'],prior['release_frontier'])
                outage = live.build_record('GDP',None,{},'UNAVAILABLE',
                    (now+timedelta(minutes=1)).isoformat(),recovered,'SOURCE_UNAVAILABLE')
                self.assertEqual(outage['checked_at'],recovered['checked_at'])
                self.assertFalse(live.eligible(outage,now+timedelta(hours=1),'GDP','EUR')[0])

    def test_eurostat_gdp_floor_survives_invalid_answers_and_recovers_same_quarter(self):
        now=datetime(2026,11,1,12,tzinfo=timezone.utc)
        obs=self.eurostat_gdp_period()
        prior=live.build_record('GDP',25,obs,'FRESH',(now-timedelta(seconds=1)).isoformat())
        for score,incoming,validation in ((None,{},'FAILED'),(None,{},'UNVERIFIED'),
                (25,dict(obs,date='invalid'),'VALID'),(25,dict(obs,next_due_at='invalid'),'VALID')):
            with self.subTest(validation=validation,incoming=incoming):
                failed=live.build_record('GDP',score,incoming,'UNAVAILABLE',now.isoformat(),prior,validation)
                self.assertFalse(live.eligible(failed,now,'GDP','EUR')[0])
                failed=json.loads(json.dumps(failed))
                rollback=live.build_record('GDP',20,self.eurostat_gdp_period('2026-Q2'),'FRESH',now.isoformat(),failed)
                self.assertFalse(live.eligible(rollback,now,'GDP','EUR')[0])
                revised=live.build_record('GDP',30,dict(obs,value=1.4),'FRESH',now.isoformat(),rollback)
                self.assertTrue(live.eligible(revised,now,'GDP','EUR')[0])
                self.assertEqual(revised['observation']['value'],1.4)
                self.assertIsNone(revised['next_due_at'])
                self.assertFalse(live.eligible(revised,now+timedelta(hours=1),'GDP','EUR')[0])

    def test_eurostat_gdp_legacy_floor_requires_a_qualified_previous_check(self):
        now=datetime(2026,11,1,12,tzinfo=timezone.utc)
        obs=self.eurostat_gdp_period()
        prior=live.build_record('GDP',25,obs,'FRESH',(now-timedelta(seconds=1)).isoformat())
        prior.pop('release_frontier')
        rollback=live.build_record('GDP',20,self.eurostat_gdp_period('2026-Q2'),'FRESH',now.isoformat(),prior)
        self.assertFalse(live.eligible(rollback,now,'GDP','EUR')[0])
        for changes in ({'validation':'UNVERIFIED'},{'score':None},{'freshness':'UNAVAILABLE'},
                {'checked_at':(now+timedelta(seconds=1)).isoformat()}, {'expires_at':prior['checked_at']},
                {'next_due_at':'invalid'}):
            bad=copy.deepcopy(prior); bad.update(changes)
            current=live.build_record('GDP',20,self.eurostat_gdp_period('2026-Q2'),'FRESH',now.isoformat(),bad)
            self.assertTrue(live.eligible(current,now,'GDP','EUR')[0])
            self.assertEqual(current['release_frontier']['latest_date'],'2026-06-30')
        for key,value in (('source_url','https://unverified.example/data'),('unit','GDP level'),
                ('frequency','M'),('seasonal_adjustment','NSA'),('geography','EU27_2020'),
                ('reference_period','2026-Q2'),('date','2026-09-29')):
            bad=copy.deepcopy(prior); bad['observation'][key]=value
            self.assertFalse(live.eligible(bad,now,'GDP','EUR')[0])
            current=live.build_record('GDP',20,self.eurostat_gdp_period('2026-Q2'),'FRESH',now.isoformat(),bad)
            self.assertTrue(live.eligible(current,now,'GDP','EUR')[0])
            self.assertEqual(current['release_frontier']['latest_date'],'2026-06-30')

    def test_eurostat_gdp_floor_does_not_accept_foreign_identity_or_future_quarter(self):
        now=datetime(2026,11,1,12,tzinfo=timezone.utc)
        obs=self.eurostat_gdp_period()
        prior=live.build_record('GDP',25,obs,'FRESH',now.isoformat())
        for changes in ({'source':'Other'},{'series_id':'namq_10_gdp:Q.CLV_PCH_SM.SCA.B1GQ.CH'},
                {'date':'2026-12-31'},{'next_due_at':'invalid'}):
            current=live.build_record('GDP',25,dict(obs,**changes),'FRESH',now.isoformat(),prior)
            self.assertFalse(live.eligible(current,now,'GDP','EUR')[0])
            self.assertEqual(current['release_frontier']['latest_date'],'2026-09-30')
        outage=live.build_record('GDP',None,{},'UNAVAILABLE',(now+timedelta(minutes=1)).isoformat(),prior,'SOURCE_UNAVAILABLE')
        self.assertEqual(outage['checked_at'],prior['checked_at'])
        self.assertTrue(live.eligible(outage,now+timedelta(minutes=1),'GDP','EUR')[0])
        self.assertFalse(live.eligible(outage,now+timedelta(hours=1),'GDP','EUR')[0])

    def test_eurostat_gdp_unqualified_successor_with_deadline_cannot_poison_floor(self):
        now=datetime(2027,1,15,12,tzinfo=timezone.utc)
        obs=self.eurostat_gdp_period()
        prior=live.build_record('GDP',25,obs,'FRESH',now.isoformat())
        self.assertTrue(live.eligible(prior,now,'GDP','EUR')[0])
        bad=dict(obs,date='2026-12-31',reference_period='2026-Q4',
                 source_url='https://unverified.example/data',next_due_at='2027-02-01T12:00:00+00:00')
        failed=live.build_record('GDP',30,bad,'FRESH',now.isoformat(),prior)
        self.assertFalse(live.eligible(failed,now,'GDP','EUR')[0])
        self.assertEqual(failed['release_frontier'],prior['release_frontier'])
        recovered=live.build_record('GDP',25,obs,'FRESH',now.isoformat(),json.loads(json.dumps(failed)))
        self.assertTrue(live.eligible(recovered,now,'GDP','EUR')[0])
        self.assertEqual(recovered['release_frontier']['latest_date'],'2026-09-30')
        self.assertIsNone(recovered['next_due_at'])

    def test_abs_statsnz_known_deadline_survives_missing_and_shifted_calendar(self):
        cases = (
            ('AUD', 'Arbeitsmarkt', 'ABS', 'LF:M13.3.1599.20.AUS.M', '2026-08-31', '2026-10-15T00:30:00+00:00'),
            ('AUD', 'GDP', 'ABS', 'ANA_AGG:M1.GPM.20.AUS.Q', '2026-06-30', '2026-12-02T00:30:00+00:00'),
            ('NZD', 'Arbeitsmarkt', 'Stats NZ', 'HLFS:unemployment_rate:Total:SA:Q', '2026-06-30', '2026-11-03T11:00:00+00:00'),
            ('NZD', 'GDP', 'Stats NZ GDP expenditure', 'SNEQ.SG02RSC00B15', '2026-06-30', '2026-12-16T11:00:00+00:00'),
        )
        for currency, factor, source, series, date, deadline in cases:
            due = datetime.fromisoformat(deadline)
            before, after = due - timedelta(minutes=1), due + timedelta(minutes=1)
            obs = {'value': 4.0, 'date': date, 'source': source, 'series_id': series,
                   'frequency': 'monthly' if currency == 'AUD' and factor == 'Arbeitsmarkt' else 'quarterly',
                   'next_due_at': deadline, 'next_due_precision': 'official_scheduled_time'}
            previous = live.build_record(factor, 25, obs, 'FRESH', before.isoformat())
            for proposed in (None, (due + timedelta(days=10)).isoformat()):
                with self.subTest(currency=currency, factor=factor, proposed=proposed):
                    incoming = dict(obs, next_due_at=proposed)
                    renewed = live.build_record(factor, 25, incoming, 'FRESH', before.isoformat(), previous)
                    self.assertEqual(incoming['next_due_at'], proposed)  # caller unchanged
                    self.assertEqual(renewed['next_due_at'], deadline)
                    self.assertEqual(renewed['observation']['next_due_at'], deadline)
                    self.assertTrue(live.eligible(renewed, before, factor=factor, currency=currency)[0])
                    self.assertFalse(live.eligible(renewed, due, factor=factor, currency=currency)[0])
                    self.assertFalse(live.record_not_due(renewed, currency, factor, due))
                    for restart in range(2):
                        renewed = json.loads(json.dumps(renewed))
                        renewed = live.build_record(factor, 25, incoming, 'FRESH', after.isoformat(), renewed)
                        self.assertEqual(renewed['next_due_at'], deadline)
                        self.assertFalse(live.eligible(renewed, after, factor=factor, currency=currency)[0])
                    outage = live.build_record(factor, None, {}, 'UNAVAILABLE', after.isoformat(),
                                              renewed, 'SOURCE_UNAVAILABLE')
                    self.assertEqual(outage['checked_at'], renewed['checked_at'])
                    self.assertFalse(live.eligible(outage, after, factor=factor, currency=currency)[0])

    def test_release_frontier_new_period_earlier_deadline_and_identity_boundaries(self):
        due = datetime(2026, 10, 15, 0, 30, tzinfo=timezone.utc)
        after = due + timedelta(minutes=1)
        obs = {'value': 4.0, 'date': '2026-08-31', 'source': 'ABS',
               'series_id': 'LF:M13.3.1599.20.AUS.M', 'frequency': 'monthly',
               'next_due_at': due.isoformat()}
        old = live.build_record('Arbeitsmarkt', 25, obs, 'FRESH', (due-timedelta(minutes=1)).isoformat())
        newer = live.build_record('Arbeitsmarkt', 25, dict(obs,date='2026-09-30', next_due_at=None),
                                 'FRESH', after.isoformat(), old)
        self.assertIsNone(newer['next_due_at'])
        self.assertTrue(live.eligible(newer, after, factor='Arbeitsmarkt', currency='AUD')[0])
        self.assertFalse(live.eligible(newer, after, factor='Arbeitsmarkt', currency='NZD')[0])
        self.assertFalse(live.eligible(newer, after+timedelta(hours=1), factor='Arbeitsmarkt', currency='AUD')[0])
        earlier = (due-timedelta(minutes=5)).isoformat()
        advanced = live.build_record('Arbeitsmarkt',25,dict(obs,next_due_at=earlier),'FRESH',after.isoformat(),old)
        self.assertEqual(advanced['next_due_at'], earlier)
        older = live.build_record('Arbeitsmarkt',25,dict(obs,date='2026-07-31',next_due_at=None),'FRESH',after.isoformat(),old)
        self.assertEqual(older['next_due_at'], due.isoformat())
        self.assertFalse(live.eligible(older, after, factor='Arbeitsmarkt', currency='AUD')[0])
        for changed in ({'series_id':'other'}, {'source':'other'}, {'date':'invalid'}):
            prior = copy.deepcopy(old); prior['observation'].update(changed)
            prior.pop('release_frontier', None)  # malformed legacy identity, no independent frontier
            separate = live.build_record('Arbeitsmarkt',25,dict(obs,next_due_at=None),'FRESH',after.isoformat(),prior)
            self.assertIsNone(separate['next_due_at'])
        malformed = live.build_record('Arbeitsmarkt',25,dict(obs,next_due_at='invalid'),'FRESH',after.isoformat(),old)
        self.assertFalse(live.eligible(malformed, after, factor='Arbeitsmarkt', currency='AUD')[0])

    def test_release_frontier_survives_invalidations_disk_restart_and_reader_metadata_loss(self):
        cases = (
            ('AUD','Arbeitsmarkt','ABS','LF:M13.3.1599.20.AUS.M','2026-08-31','2026-09-30','2026-10-15T00:30:00+00:00'),
            ('AUD','GDP','ABS','ANA_AGG:M1.GPM.20.AUS.Q','2026-06-30','2026-09-30','2026-12-02T00:30:00+00:00'),
            ('NZD','Arbeitsmarkt','Stats NZ','HLFS:unemployment_rate:Total:SA:Q','2026-06-30','2026-09-30','2026-11-03T11:00:00+00:00'),
            ('NZD','GDP','Stats NZ GDP expenditure','SNEQ.SG02RSC00B15','2026-06-30','2026-09-30','2026-12-16T11:00:00+00:00'),
        )
        for currency,factor,source,series,date,new_date,deadline in cases:
            due = datetime.fromisoformat(deadline); after = due+timedelta(minutes=1)
            obs = {'value':4.0,'date':date,'source':source,'series_id':series,'next_due_at':deadline,
                   'frequency':'monthly' if currency=='AUD' and factor=='Arbeitsmarkt' else 'quarterly'}
            prior = live.build_record(factor,25,obs,'FRESH',(due-timedelta(minutes=1)).isoformat())
            for invalid_obs,score,validation in (({},None,'UNVERIFIED'),({},None,'FAILED'),
                    (dict(obs,next_due_at='invalid'),25,'VALID')):
                with self.subTest(currency=currency,factor=factor,validation=validation):
                    invalid = live.build_record(factor,score,invalid_obs,'FRESH',after.isoformat(),prior,validation)
                    self.assertFalse(live.eligible(invalid,after,factor=factor,currency=currency)[0])
                    with tempfile.TemporaryDirectory() as folder:
                        path=Path(folder)/'live.json'
                        live.save({'model_version':live.MODEL,'completed_at':after.isoformat(),'currencies':{currency:{factor:invalid}}},path)
                        restarted=live.load(path)['currencies'][currency][factor]
                    recovered = live.build_record(factor,25,dict(obs,next_due_at=None),'FRESH',after.isoformat(),restarted)
                    self.assertEqual(recovered['next_due_at'],deadline)
                    self.assertFalse(live.eligible(recovered,after,factor=factor,currency=currency)[0])
                    # The reader independently protects partial legacy metadata.
                    recovered['next_due_at']=None; recovered['observation']['next_due_at']=None
                    self.assertFalse(live.eligible(recovered,after,factor=factor,currency=currency)[0])
                    successor=live.build_record(factor,25,dict(obs,date=new_date,next_due_at=None),'FRESH',after.isoformat(),recovered)
                    self.assertEqual(successor['release_frontier']['latest_date'],new_date)
                    self.assertTrue(live.eligible(successor,after,factor=factor,currency=currency)[0])
                    self.assertFalse(live.eligible(successor,after+timedelta(hours=1),factor=factor,currency=currency)[0])
                    successor=json.loads(json.dumps(successor))
                    rollback=live.build_record(factor,25,dict(obs,next_due_at=None),'FRESH',after.isoformat(),successor)
                    self.assertFalse(live.eligible(rollback,after,factor=factor,currency=currency)[0])
                    invalid_again=live.build_record(factor,None,{},'UNAVAILABLE',after.isoformat(),successor,'FAILED')
                    rollback=live.build_record(factor,25,dict(obs,next_due_at=None),'FRESH',after.isoformat(),json.loads(json.dumps(invalid_again)))
                    self.assertFalse(live.eligible(rollback,after,factor=factor,currency=currency)[0])

    def test_release_frontier_high_water_period_and_au_date_precision(self):
        due=datetime(2026,10,15,0,30,tzinfo=timezone.utc)
        obs={'value':4.0,'date':'2026-08-31','source':'ABS','series_id':'LF:M13.3.1599.20.AUS.M',
             'frequency':'monthly','next_due_at':due.isoformat(),'next_due_precision':'date_only_start_of_AU_day'}
        row=live.build_record('Arbeitsmarkt',25,obs,'FRESH',(due-timedelta(minutes=1)).isoformat())
        checked=datetime(2026,11,5,12,tzinfo=timezone.utc)
        for period in ('2026-09-30','2026-10-31'):
            row=live.build_record('Arbeitsmarkt',25,dict(obs,date=period,next_due_at=None),'FRESH',checked.isoformat(),row)
            self.assertTrue(live.eligible(row,checked,factor='Arbeitsmarkt',currency='AUD')[0])
            self.assertEqual(row['release_frontier']['next_due_precision'],'date_only_start_of_AU_day')
        for old_period in ('2026-08-31','2026-09-30'):
            rollback=live.build_record('Arbeitsmarkt',25,dict(obs,date=old_period,next_due_at=None),'FRESH',checked.isoformat(),json.loads(json.dumps(row)))
            self.assertFalse(live.eligible(rollback,checked,factor='Arbeitsmarkt',currency='AUD')[0])
            self.assertEqual(rollback['release_frontier']['latest_date'],'2026-10-31')
        recovered=live.build_record('Arbeitsmarkt',25,dict(obs,date='2026-10-31',next_due_at=None),'FRESH',checked.isoformat(),rollback)
        self.assertTrue(live.eligible(recovered,checked,factor='Arbeitsmarkt',currency='AUD')[0])
        self.assertIsNone(recovered['next_due_at'])


    def test_ea21_known_august_observation_blocks_successfully_rechecked_july(self):
        confirmed = datetime(2026,10,2,23,51,1,459554,tzinfo=timezone.utc)
        obs = {'value':6.4, 'date':'2026-07-31', 'reference_period':'2026-07',
               'source':'Eurostat','series_id':'une_rt_m:M.SA.TOTAL.PC_ACT.T.EA21',
               'frequency':'M','unit':'PC_ACT','seasonal_adjustment':'SA','geography':'EA21'}
        for at in (confirmed, datetime(2026,10,13,16,tzinfo=timezone.utc)):
            row = live.build_record('Arbeitsmarkt',10,obs,'FRESH',at.isoformat())
            for restart in (False, True):
                if restart: row = json.loads(json.dumps(row))
                allowed, reason = live.eligible(row, at, factor='Arbeitsmarkt', currency='EUR')
                self.assertFalse(allowed); self.assertIn('2026-08 (EA21)', reason)
                self.assertIsNone(live.details('EUR',now=at,data={'completed_at':at.isoformat(),'currencies':{'EUR':{'Arbeitsmarkt':row}}})['Arbeitsmarkt'])
            august = live.build_record('Arbeitsmarkt',10,dict(obs,date='2026-08-31',reference_period='2026-08'),'FRESH',at.isoformat())
            self.assertTrue(live.eligible(august,at,factor='Arbeitsmarkt',currency='EUR')[0])

    def test_bls_original_labour_pdf_requires_its_exact_release_contract(self):
        from official_bls import _bls_pdf_url

        checked = datetime(2026, 10, 2, 14, tzinfo=timezone.utc)
        row = live.build_record('Arbeitsmarkt', 20, {
            'value': 4.2, 'date': '2026-09-01', 'reference_period': '2026-09',
            'source': 'FRED', 'series_id': 'UNRATE', 'frequency': 'monthly',
            'bls_release_period': '2026-09', 'bls_proof_source': 'BLS_PDF',
            'bls_release_url': _bls_pdf_url('Arbeitsmarkt'),
            'bls_embargo_ends_at': '2026-10-02T12:30:00+00:00',
            'published_at': '2026-10-02T12:30:00+00:00',
            'next_due_at': '2026-11-06T13:30:00+00:00',
        }, 'FRESH', checked.isoformat())
        self.assertTrue(live.eligible(row, checked, factor='Arbeitsmarkt', currency='USD')[0])
        self.assertEqual(row['observation']['bls_release_url'], _bls_pdf_url('Arbeitsmarkt'))
        for changed in (
                {'bls_release_url': _bls_pdf_url('Arbeitsmarkt') + '?key=private'},
                {'bls_release_url': 'https://www.bls.gov/news.release/pdf/cpi.pdf'},
                {'bls_proof_source': 'UNKNOWN'},
                {'bls_release_period': '2026-08'},
                {'series_id': 'LNS14000000'},
                {'source': 'Unverified provider'}):
            with self.subTest(changed=changed):
                invalid = copy.deepcopy(row)
                invalid['observation'].update(changed)
                self.assertFalse(live.eligible(invalid, checked, factor='Arbeitsmarkt', currency='USD')[0])
        for field, value in (('published_at', '2026-10-02T12:31:00+00:00'),
                             ('next_due_at', '2026-12-06T13:30:00+00:00')):
            invalid = copy.deepcopy(row)
            invalid[field] = value
            self.assertFalse(live.eligible(invalid, checked, factor='Arbeitsmarkt', currency='USD')[0])
        due = datetime(2026, 11, 6, 13, 30, tzinfo=timezone.utc)
        self.assertFalse(live.eligible(row, due, factor='Arbeitsmarkt', currency='USD')[0])

    def test_public_bls_pdf_link_allows_only_verified_endpoint_without_credentials(self):
        url = 'https://www.bls.gov/news.release/pdf/empsit.pdf'
        self.assertEqual(live.public_observation({'bls_release_url': url})['bls_release_url'], url)
        for bad in (url + '?token=private', url + '#private', url.replace('https:', 'http:'),
                    url.replace('www.bls.gov', 'user:private@www.bls.gov'),
                    'https://www.bls.gov/news.release/pdf/cpi.pdf'):
            with self.subTest(url=bad):
                self.assertNotIn('bls_release_url', live.public_observation({'bls_release_url': bad}))

    def test_collector_preserves_bls_pdf_proof_through_publication_and_read_gate(self):
        from test_official_bls import BlsCollectorTests, states
        from official_bls import _bls_pdf_url

        checked = datetime(2026, 10, 2, 14, tzinfo=timezone.utc)
        state = {'period': '2026-09', 'embargo_ends_at': '2026-10-02T12:30:00+00:00',
                 'next_due_at': '2026-11-06T13:30:00+00:00', 'proof_source': 'BLS_PDF',
                 'release_url': _bls_pdf_url('Arbeitsmarkt')}
        fixture = BlsCollectorTests()
        rows = fixture.run_collector({**states(), 'Arbeitsmarkt': state}, {
            'Arbeitsmarkt': {'value': 4.2, 'date': '2026-09-01', 'series_id': 'UNRATE', 'source': 'FRED'},
        }, at=checked)
        row = rows['Arbeitsmarkt']
        self.assertEqual(row['validation'], 'VALID')
        self.assertEqual(row['observation']['bls_proof_source'], 'BLS_PDF')
        self.assertEqual(row['observation']['bls_release_url'], _bls_pdf_url('Arbeitsmarkt'))
        self.assertIn('BLS-PDF', row['observation']['provider_status'])
        self.assertTrue(live.eligible(row, checked, factor='Arbeitsmarkt', currency='USD')[0])
        self.assertEqual(fixture.last_dataset['bls_provider_status']['Arbeitsmarkt']['proof'], 'BLS_PDF')
        self.assertIn('bls_pdf', fixture.last_dataset['bls_provider_status']['Arbeitsmarkt'])
        self.assertNotIn('Arbeitsmarkt', fixture.last_dataset['bls_api_attempts'])

    def test_gbp_q2_gdp_revision_read_time_gate_survives_restart_and_outage(self):
        due = datetime(2026, 9, 30, 6, tzinfo=timezone.utc)
        before = due - timedelta(seconds=1)
        pn2 = live.build_record('GDP', -20, {
            'value': 1.2, 'date': '2026-06-30', 'reference_period': '2026-Q2',
            'source': 'ONS', 'source_url': 'https://www.ons.gov.uk/economy/grossdomesticproductgdp/timeseries/ihyr/pn2',
            'series_id': 'IHYR/PN2', 'release_date_known': '2026-08-13',
            'frequency': 'quarterly'}, 'FRESH', before.isoformat())
        self.assertTrue(live.eligible(pn2, before, factor='GDP', currency='GBP')[0])
        allowed, reason = live.eligible(pn2, due, factor='GDP', currency='GBP')
        self.assertFalse(allowed)
        self.assertIn('QNA', reason)
        pn2['checked_at'] = (due + timedelta(minutes=1)).isoformat()
        self.assertFalse(live.eligible(pn2, due + timedelta(minutes=1), factor='GDP', currency='GBP')[0])
        pn2['checked_at'] = before.isoformat()

        early_qna = copy.deepcopy(pn2)
        early_qna['observation'].update(
            source_url='https://www.ons.gov.uk/economy/grossdomesticproductgdp/timeseries/ihyr/qna',
            series_id='IHYR/QNA', release_date_known='2026-09-30')
        self.assertFalse(live.eligible(early_qna, before, factor='GDP', currency='GBP')[0])
        self.assertFalse(live.eligible(early_qna, due, factor='GDP', currency='GBP')[0])
        early_qna['checked_at'] = due.isoformat()
        self.assertTrue(live.eligible(early_qna, due, factor='GDP', currency='GBP')[0])

        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / 'live.json'
            data = {'model_version': live.MODEL, 'completed_at': before.isoformat(),
                    'currencies': {'GBP': {'GDP': pn2}}}
            live.save(data, path)
            restored = live.load(path)
        self.assertIsNone(live.details('GBP', due, restored)['GDP'])

        outage = live.build_record('GDP', None, {}, 'UNAVAILABLE', due.isoformat(),
            pn2, 'SOURCE_UNAVAILABLE', 'ONS vorübergehend nicht erreichbar')
        self.assertEqual(outage['last_error'], 'SOURCE_UNAVAILABLE')
        self.assertFalse(live.eligible(outage, due, factor='GDP', currency='GBP')[0])

    def test_aud_collector_reuses_one_official_cpi_check_and_blocks_release_lag(self):
        import ast
        import pandas as pd
        from test_core_regressions import load_core

        checked = datetime(2026, 9, 27, 12, tzinfo=timezone.utc)
        class Clock(datetime):
            @classmethod
            def now(cls, tz=None):
                return checked.astimezone(tz) if tz else checked.replace(tzinfo=None)

        core = load_core()
        tree = ast.parse(Path(__file__).with_name('app.py').read_text())
        route = next(node for node in tree.body if isinstance(node, ast.FunctionDef)
                     and node.name == 'get_cpi_yoy_details')
        exec(compile(ast.Module(body=[route], type_ignores=[]), '<aud-cpi-route>', 'exec'), core)
        core.update(datetime=Clock, pd=pd)
        official = {'value': 3.5, 'date': '2026-07-01', 'reference_period': '2026-07',
                    'source': 'Australian Bureau of Statistics headline CPI YoY',
                    'series_id': 'CPI/3.10001.10.50.M',
                    'next_due_at': '2026-09-30T01:30:00+00:00'}
        source = Mock(return_value=official)
        core['get_current_official_cpi'] = source
        result = core['compute_currency_details']('AUD', '2026-09-27',
            include_context=False, factors_to_refresh=('Inflation',))
        source.assert_called_once_with('AUD')
        self.assertEqual(result['_observations']['Inflation']['next_due_at'], official['next_due_at'])
        self.assertIsNotNone(result['Inflation'])

        source.reset_mock()
        source.return_value = {**official, '_validation': 'UNVERIFIED',
                               '_reason': 'ABS-CPI-API liefert eine ältere Referenzperiode'}
        blocked = core['compute_currency_details']('AUD', '2026-09-27',
            include_context=False, factors_to_refresh=('Inflation',))
        source.assert_called_once_with('AUD')
        self.assertIsNone(blocked['Inflation'])
        self.assertEqual(blocked['_observations']['Inflation']['value'], 3.5)
        self.assertEqual(blocked['_observations']['Inflation']['_validation'], 'UNVERIFIED')

    def test_cad_2y_rights_hold_revokes_cached_score_and_hides_public_yield(self):
        row = live.build_record('Geldpolitik', 20, {
            'policy_rate': 2.5, 'yield_2y': 3.1, 'date': '2026-09-04',
            'series_id': 'BD.CDN.2YR.DQ.YLD', 'source': 'Bank of Canada',
        }, 'FRESH', NOW.isoformat())
        data = {'completed_at': NOW.isoformat(), 'currencies': {'CAD': {'Geldpolitik': row}}}
        allowed, reason = live.eligible(row, NOW, factor='Geldpolitik', currency='CAD')
        self.assertFalse(allowed)
        self.assertIn('Weiterverwendung', reason)
        self.assertIsNone(live.details('CAD', NOW, data)['Geldpolitik'])
        st = MagicMock()
        with patch.object(live, 'load', return_value=data), patch.object(live, 'now_utc', return_value=NOW):
            render_status_for_test(st)
        rows = st.table_inputs.call_args_list[1].args[0]
        cad = next(row for row in rows if row['Währung'] == 'CAD' and row['Faktor'] == 'Geldpolitik')
        self.assertEqual(cad['Status'], 'Gesperrt')
        self.assertIsNone(cad['Wert'])

    def test_cad_2y_rights_hold_skips_provider_fetch_and_redacts_snapshot(self):
        app = Mock(FRED_KEY=None)
        app.compute_currency_details.return_value = {'_observations': {}, '_freshness': {}}
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / 'live.json'
            with patch.object(live, 'CURRENCIES', ('CAD',)), patch.object(live, 'now_utc', return_value=NOW):
                summary = live.collect(app, path)
                saved = live.load(path)
                self.assertEqual(summary['completed_at'], saved['completed_at'])
                cad = saved['currencies']['CAD']['Geldpolitik']
        requested = app.compute_currency_details.call_args.kwargs['factors_to_refresh']
        self.assertNotIn('Geldpolitik', requested)
        self.assertIsNone(cad['score'])
        self.assertEqual(cad['observation'], {})
        self.assertIn('Weiterverwendung', cad['reason'])

    def test_live_source_credits_include_terms_and_current_statcan_periods(self):
        inflation = live.build_record('Inflation', 20, {
            'value': 3.0, 'date': '2026-08-01', 'reference_period': '2026-08',
            'source': 'Statistics Canada',
        }, 'FRESH', NOW.isoformat())
        gdp = live.build_record('GDP', 5, {
            'value': 1.1, 'date': '2026-06-30', 'checked_at': NOW.isoformat(), 'reference_period': '2026-Q2',
            'source': 'Statistics Canada',
        }, 'FRESH', NOW.isoformat())
        data = {'completed_at': NOW.isoformat(), 'currencies': {
            'CAD': {'Inflation': inflation, 'GDP': gdp},
        }}
        st = MagicMock()
        with patch.object(live, 'load', return_value=data), patch.object(live, 'now_utc', return_value=NOW):
            render_status_for_test(st)
        captions = [call.args[0] for call in st.caption.call_args_list]
        self.assertIn('This product uses the FRED® API but is not endorsed or certified by the Federal Reserve Bank of St. Louis.', captions)
        self.assertTrue(any('FRED® API Terms of Use' in text and 'Mit der Nutzung' in text for text in captions))
        self.assertTrue(any('This service uses API functions from e-Stat, however its contents are not guaranteed by government.' in text for text in captions))
        self.assertTrue(any('Adapted from Statistics Canada, Consumer Price Index, monthly, not seasonally adjusted, 2026-08.' in text for text in captions))
        self.assertTrue(any('Adapted from Statistics Canada, Gross domestic product, expenditure-based, Canada, quarterly, 2026-Q2.' in text for text in captions))
        self.assertFalse(any('Adapted from Statistics Canada, Labour force' in text for text in captions))
        self.assertTrue(any('Australian Bureau of Statistics (ABS)' in text and 'CC BY 4.0' in text for text in captions))
        self.assertTrue(any('This work is based on/includes Stats NZ’s data' in text for text in captions))

    def test_ons_gdp_provenance_exact_allowlist(self):
        url = 'https://api.beta.ons.gov.uk/v1/data?uri=/economy/grossdomesticproductgdp/timeseries/ihyr/pn2'
        self.assertEqual(live.public_observation({'source_url': url})['source_url'], url)
        for bad in (url + '&api_key=private', url.replace('ihyr', 'ihyp'), url.replace('pn2', 'qna'), url.replace('https:', 'http:')):
            self.assertNotIn('source_url', live.public_observation({'source_url': bad}))

    def record(self):
        return live.build_record('GDP', 20, {'value': 1.8, 'date': '2026-06-30', 'source': 'Eurostat', 'frequency': 'quarterly'}, 'FRESH', NOW.isoformat())

    def usd_labour_fixture(self):
        from test_official_bls import states
        release = states()['Arbeitsmarkt']
        row = live.build_record('Arbeitsmarkt', 20, {
            'value': 4.1, 'date': '2026-08-01', 'source': 'FRED', 'series_id': 'UNRATE',
            'frequency': 'monthly', 'unit': 'percent of labour force', 'seasonal_adjustment': 'SA',
            'published_at': release['embargo_ends_at'], 'next_due_at': release['next_due_at'],
            'bls_release_period': release['period'], 'bls_release_url': release['release_url'],
            'bls_embargo_ends_at': release['embargo_ends_at'], 'needs_hourly_check': True,
        }, 'FRESH', NOW.isoformat())
        return row, release

    def test_known_release_blocks_successful_but_older_mirror_observation(self):
        release = datetime(2026, 9, 2, 1, 30, tzinfo=timezone.utc)
        old = live.build_record('GDP', 20, {'value': 2.5, 'date': '2026-03-31',
            'source': 'FRED', 'frequency': 'quarterly'}, 'AGING',
            (release - timedelta(minutes=1)).isoformat())
        self.assertTrue(live.eligible(old, release-timedelta(seconds=1), currency='AUD')[0])
        self.assertFalse(live.eligible(old, release, currency='AUD')[0])
        old['checked_at'] = (release+timedelta(minutes=1)).isoformat()
        allowed, reason = live.eligible(old, release+timedelta(minutes=2), currency='AUD')
        self.assertFalse(allowed)
        self.assertIn('2026-Q2', reason)
        # The same quarter may be dated at its start or end by a provider.
        for reference in ('2026-04-01', '2026-06-30'):
            current = live.build_record('GDP', 20, {'value': 2.1, 'date': reference,
                'source': 'FRED', 'frequency': 'quarterly'}, 'FRESH', release.isoformat())
            self.assertTrue(live.eligible(current, release, currency='AUD')[0])

    def test_all_known_release_floors_block_old_periods(self):
        from source_contracts import KNOWN_RELEASES
        baseline = datetime(2026, 9, 8, 10, 1, tzinfo=timezone.utc)
        for (currency, factor), release in KNOWN_RELEASES.items():
            now = max(baseline, live.timestamp(release.get('published_at') or release['confirmed_at']) + timedelta(seconds=1))
            with self.subTest(currency=currency, factor=factor):
                old_date = '2026-09-03' if factor == 'Geldpolitik' else '2026-03-31' if factor == 'GDP' else '2026-06-01'
                observation = (treasury_fixture(old_date, 3.6, 3.6) if factor == 'Geldpolitik'
                               else {'value': 2.5, 'date': old_date})
                row = live.build_record(factor, 20, observation, 'AGING', now.isoformat())
                self.assertFalse(live.eligible(row, now, currency=currency)[0])
                row = live.build_record(factor,20,dict(row['observation'],date=release['period_start']),
                                        'AGING',now.isoformat())
                self.assertTrue(live.eligible(row, now, currency=currency)[0])

    def test_known_release_is_enforced_on_persisted_data_and_status(self):
        row = live.build_record('Arbeitsmarkt', 20, {'value': 4.4, 'date': '2026-06-01', 'checked_at': NOW.isoformat(),
            'frequency': 'monthly', 'source': 'FRED'}, 'AGING', NOW.isoformat())
        data = {'model_version': live.MODEL, 'completed_at': NOW.isoformat(),
                'currencies': {'AUD': {'Arbeitsmarkt': row}}}
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp)/'live.json'
            live.save(data, path)
            restored = live.load(path)
        result = live.details('AUD', NOW, restored)
        self.assertIsNone(result['Arbeitsmarkt'])
        self.assertIn('2026-07', result['_blocking_reasons']['Arbeitsmarkt'])
        st = MagicMock()
        with patch.object(live, 'load', return_value=restored), patch.object(live, 'now_utc', return_value=NOW):
            render_status_for_test(st)
        rows = st.table_inputs.call_args_list[1].args[0]
        aud = next(r for r in rows if r['Währung']=='AUD' and r['Faktor']=='Arbeitsmarkt')
        self.assertEqual(aud['Status'], 'Gesperrt')
        self.assertIn('2026-07', aud['Grund'])

    def test_eurostat_september_flash_blocks_august_even_without_calendar_metadata(self):
        due = datetime(2026, 10, 1, 22, tzinfo=timezone.utc)
        checked = due - timedelta(minutes=1)
        # Existing snapshots have no next_due_at. A failed calendar check must
        # not let a successful but lagging API requalify the August reading.
        august = live.build_record('Inflation', 60, {
            'value': 3.2, 'date': '2026-08-31', 'reference_period': '2026-08',
            'source': 'Eurostat', 'series_id': 'prc_hicp_minr:M.RCH_A.TOTAL.EA21',
        }, 'FRESH', checked.isoformat())
        self.assertIsNone(august['next_due_at'])
        self.assertTrue(live.eligible(august, due - timedelta(seconds=1),
                                      factor='Inflation', currency='EUR')[0])
        self.assertFalse(live.eligible(august, due, factor='Inflation', currency='EUR')[0])
        august['checked_at'] = (due + timedelta(minutes=1)).isoformat()
        allowed, reason = live.eligible(august, due + timedelta(minutes=1),
                                        factor='Inflation', currency='EUR')
        self.assertFalse(allowed)
        self.assertIn('2026-09', reason)
        september = live.build_record('Inflation', 70, {
            'value': 3.4, 'date': '2026-09-30', 'reference_period': '2026-09',
            'source': 'Eurostat', 'series_id': 'prc_hicp_minr:M.RCH_A.TOTAL.EA21',
            'needs_hourly_check': True,
        }, 'FRESH', (due + timedelta(minutes=1)).isoformat())
        self.assertTrue(live.eligible(september, due + timedelta(minutes=1),
                                      factor='Inflation', currency='EUR')[0])
        self.assertFalse(live.eligible(september, due + timedelta(hours=1, minutes=1),
                                       factor='Inflation', currency='EUR')[0])

    def test_chf_planned_labour_release_blocks_rechecked_q2_and_legacy_cache(self):
        due = datetime(2026, 11, 12, 7, 30, tzinfo=timezone.utc)
        before = due - timedelta(seconds=1)
        row = live.build_record('Arbeitsmarkt', 20, {
            'value': 5.1, 'date': '2026-06-30', 'reference_period': '2026-Q2',
            'source': 'BFS (Swiss Labour Force Survey, ILO)',
            'series_id': 'BFS:ts-x-03.03.01.03b:P:SA:Q',
            'frequency': 'quarterly', 'needs_hourly_check': True,
        }, 'AGING', before.isoformat())
        self.assertIsNone(row['next_due_at'])
        self.assertTrue(live.eligible(row, before, currency='CHF')[0])
        self.assertFalse(live.eligible(row, due, currency='CHF')[0])
        row['checked_at'] = (due + timedelta(minutes=1)).isoformat()
        row['observation']['checked_at'] = row['checked_at']
        allowed, reason = live.eligible(row, due + timedelta(minutes=1), currency='CHF')
        self.assertFalse(allowed)
        self.assertIn('2026-Q3', reason)
        postponed = copy.deepcopy(row)
        postponed['next_due_at'] = (due + timedelta(days=7)).isoformat()
        self.assertFalse(live.eligible(postponed, due + timedelta(minutes=1), currency='CHF')[0])
        data = {'model_version': live.MODEL, 'completed_at': row['checked_at'],
                'currencies': {'CHF': {'Arbeitsmarkt': row}}}
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / 'live.json'
            live.save(data, path)
            restored = live.load(path)
        details = live.details('CHF', due + timedelta(minutes=1), restored)
        self.assertIsNone(details['Arbeitsmarkt'])
        self.assertIn('2026-Q3', details['_blocking_reasons']['Arbeitsmarkt'])
        st = MagicMock()
        with patch.object(live, 'load', return_value=restored), patch.object(live, 'now_utc', return_value=due + timedelta(minutes=1)):
            render_status_for_test(st)
        rows = st.table_inputs.call_args_list[1].args[0]
        chf = next(r for r in rows if r['Währung'] == 'CHF' and r['Faktor'] == 'Arbeitsmarkt')
        self.assertEqual(chf['Status'], 'Gesperrt')
        self.assertIn('2026-Q3', chf['Grund'])

    def test_chf_new_quarter_needs_post_release_check_then_hourly_freshness(self):
        due = datetime(2026, 11, 12, 7, 30, tzinfo=timezone.utc)
        before = due - timedelta(seconds=1)
        q3 = live.build_record('Arbeitsmarkt', 20, {
            'value': 5.2, 'date': '2026-09-30', 'reference_period': '2026-Q3',
            'source': 'BFS (Swiss Labour Force Survey, ILO)',
            'series_id': 'BFS:ts-x-03.03.01.03b:P:SA:Q',
            'frequency': 'quarterly', 'needs_hourly_check': True,
        }, 'FRESH', before.isoformat())
        self.assertFalse(live.eligible(q3, before, currency='CHF')[0])
        self.assertFalse(live.eligible(q3, due, currency='CHF')[0])
        data = {'model_version': live.MODEL, 'completed_at': before.isoformat(),
                'currencies': {'CHF': {'Arbeitsmarkt': q3}}}
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / 'live.json'
            live.save(data, path)
            restored = live.load(path)
        self.assertIsNone(live.details('CHF', due, restored)['Arbeitsmarkt'])
        q3['checked_at'] = due.isoformat()
        self.assertTrue(live.eligible(q3, due, currency='CHF')[0])
        self.assertFalse(live.eligible(q3, due + timedelta(hours=1), currency='CHF')[0])

    def test_official_same_period_conflict_blocks_either_selected_value(self):
        import source_contracts
        now = datetime(2026, 9, 8, 10, 1, tzinfo=timezone.utc)
        # Synthetic same-definition disagreement, not EA versus fixed EA21.
        conflict = {('EUR', 'Inflation', '2026-08'): {
            'confirmed_at': now.isoformat(), 'reason': 'Synthetischer Quellenkonflikt'}}
        with patch.dict(source_contracts.KNOWN_SOURCE_CONFLICTS, conflict):
            for value in (3.2, 3.3):
                row = live.build_record('Inflation', 60, {'value': value, 'date': '2026-08-31'}, 'FRESH', now.isoformat())
                allowed, reason = live.eligible(row, now, currency='EUR')
                self.assertFalse(allowed)
                self.assertIn('Quellenkonflikt', reason)
                self.assertTrue(live.eligible(row, now, currency='GBP')[0])

    def test_fixed_ea21_values_and_revisions_are_not_cross_geography_conflicts(self):
        from official_hicp import parse_hicp
        from test_official_hicp import fixture
        now = datetime(2026, 9, 19, 14, tzinfo=timezone.utc)
        # July's 3.0 is fixed EA21, not the changing EA release's 2.9.
        # The revised 3.1 case is synthetic: valid revisions must not be
        # constrained to the previously hardcoded August value of 3.2.
        for period, value, status in [('2026-07', 3.0, None),
                                      ('2026-08', 3.2, None),
                                      ('2026-08', 3.1, 'r'),
                                      ('2026-08', 3.2, 'e')]:
            with self.subTest(period=period, value=value, status=status):
                data = fixture()
                data['size'][-1] = 1
                data['dimension']['time']['category']['index'] = {period: 0}
                data['value'] = {'0': value}
                data['status'] = {} if status is None else {'0': status}
                observation = parse_hicp(data, now=now)
                row = live.build_record('Inflation', 60, observation, 'FRESH', now.isoformat())
                self.assertTrue(live.eligible(row, now, currency='EUR')[0])
                self.assertEqual(observation['is_estimate'], status == 'e')
                self.assertFalse(live.eligible(row, now + timedelta(hours=1), currency='EUR')[0])
                row['validation'] = 'UNVERIFIED'
                self.assertFalse(live.eligible(row, now, currency='EUR')[0])
        for key, wrong in [('geo', 'EA'), ('unit', 'I25')]:
            data = fixture()
            data['dimension'][key]['category']['index'] = {wrong: 0}
            with self.assertRaises(ValueError):
                parse_hicp(data, now=now)

    def test_release_calendar_does_not_override_required_hourly_check(self):
        row = self.record()
        row['next_due_at'] = (NOW + timedelta(days=30)).isoformat()
        row['observation']['needs_hourly_check'] = True
        self.assertTrue(live.eligible(row, NOW+timedelta(minutes=59))[0])
        self.assertFalse(live.eligible(row, NOW+timedelta(hours=1))[0])
        projected = live.public_observation(row['observation'])
        self.assertIs(projected['needs_hourly_check'], True)

    def test_hourly_check_expires_at_boundary(self):
        row = self.record()
        self.assertTrue(live.eligible(row, NOW)[0])
        self.assertFalse(live.eligible(row, NOW + timedelta(hours=1))[0])

    def test_calendar_deadline_and_age_both_enforced(self):
        row = self.record()
        row['next_due_at'] = (NOW + timedelta(days=1)).isoformat()
        self.assertTrue(live.eligible(row, NOW + timedelta(hours=2))[0])
        self.assertFalse(live.eligible(row, NOW + timedelta(days=1))[0])
        row['expires_at'] = NOW.isoformat()
        self.assertFalse(live.eligible(row, NOW)[0])

    def test_failed_fetch_keeps_original_check_and_value(self):
        row = self.record()
        updated = live.build_record('GDP', None, {}, 'UNAVAILABLE', (NOW + timedelta(minutes=30)).isoformat(),
                                    row, 'SOURCE_UNAVAILABLE', 'Transport unavailable')
        self.assertEqual(updated['checked_at'], row['checked_at'])
        self.assertEqual(updated['score'], 20)
        self.assertIn('last_error', updated)
        self.assertFalse(live.eligible(updated, NOW + timedelta(hours=1))[0])

    def test_cad_outage_cache_stops_at_hour_release_and_age_boundaries(self):
        observation = {'value': 1.2, 'date': '2026-06-30', 'source': 'Statistics Canada',
                       'frequency': 'quarterly', 'needs_hourly_check': True,
                       'next_due_at': (NOW + timedelta(minutes=40)).isoformat()}
        previous = live.build_record('GDP', 20, observation, 'FRESH', NOW.isoformat())
        failed = live.build_record('GDP', None, {'source': 'Statistics Canada'}, 'UNAVAILABLE',
                                   (NOW + timedelta(minutes=10)).isoformat(), previous,
                                   'SOURCE_UNAVAILABLE', 'Amtliche Quelle vorübergehend nicht erreichbar')
        self.assertEqual(failed['checked_at'], NOW.isoformat())
        self.assertEqual(failed['score'], previous['score'])
        self.assertTrue(live.eligible(failed, NOW + timedelta(minutes=39), factor='GDP', currency='CAD')[0])
        self.assertFalse(live.eligible(failed, NOW + timedelta(minutes=40), factor='GDP', currency='CAD')[0])
        failed['next_due_at'] = (NOW + timedelta(days=1)).isoformat()
        self.assertFalse(live.eligible(failed, NOW + timedelta(hours=1), factor='GDP', currency='CAD')[0])
        failed['checked_at'] = (NOW + timedelta(minutes=50)).isoformat()
        failed['expires_at'] = (NOW + timedelta(minutes=55)).isoformat()
        self.assertFalse(live.eligible(failed, NOW + timedelta(minutes=55), factor='GDP', currency='CAD')[0])

    def test_conflicting_or_unverified_source_never_reuses_old_value(self):
        row = live.build_record('GDP', 30, {'date': '2026-06-30'}, 'FRESH', NOW.isoformat(), self.record(), 'UNVERIFIED', 'Conflict')
        self.assertFalse(live.eligible(row, NOW)[0])

    def test_future_check_release_and_nonfinite_rejected(self):
        for changes in ({'checked_at': (NOW+timedelta(seconds=1)).isoformat()}, {'published_at': (NOW+timedelta(seconds=1)).isoformat()}, {'score': float('nan')}, {'score': True}):
            row = self.record(); row.update(changes)
            self.assertFalse(live.eligible(row,NOW)[0])

    def test_malformed_metadata_and_missing_observations_block(self):
        for changes in ({'published_at':'not-a-date'}, {'next_due_at':'tomorrow'}, {'observation':{}}, {'freshness':'STALE'}):
            row=self.record();row.update(changes)
            self.assertFalse(live.eligible(row,NOW)[0])

    def test_failed_fetch_projects_previous_public_record(self):
        row=self.record();row['api_key']='private';row['observation']['secret']='private'
        out=live.build_record('GDP',None,{},'UNAVAILABLE',NOW.isoformat(),row,
                              'SOURCE_UNAVAILABLE', 'Transport unavailable')
        self.assertNotIn('private',str(out))

    def test_missing_score_does_not_masquerade_as_transport_outage(self):
        previous = live.build_record('Geldpolitik', 20,
            {'policy_rate': 3.75, 'yield_2y': 3.8, 'date': '2026-09-05',
             'source': 'Previously verified benchmark'}, 'FRESH', NOW.isoformat())
        missing = live.build_record('Geldpolitik', None,
            {'policy_rate': 3.75, 'yield_2y': None, 'date': None}, 'UNAVAILABLE',
            (NOW + timedelta(minutes=20)).isoformat(), previous, 'VALID',
            'Keine aktuell geprüfte 2J-Rendite mit passender Definition verfügbar')
        self.assertEqual(missing['validation'], 'UNVERIFIED')
        self.assertIsNone(missing['score'])
        self.assertNotIn('last_error', missing)
        self.assertFalse(live.eligible(missing, NOW + timedelta(minutes=20),
                                       factor='Geldpolitik', currency='GBP')[0])

    def test_new_observation_during_outage_cannot_keep_old_score(self):
        previous = self.record()
        for incoming_score, observation in (
                (None, {'date': '2026-09-01', 'value': 2.1}),
                (None, {'date': previous['observation']['date'], 'value': 2.1}),
                (25, dict(previous['observation']))):
            with self.subTest(score=incoming_score, observation=observation):
                row = live.build_record('GDP', incoming_score, observation, 'UNAVAILABLE',
                                        (NOW + timedelta(minutes=10)).isoformat(), previous,
                                        'SOURCE_UNAVAILABLE', 'Metadatenquelle vorübergehend nicht erreichbar')
                self.assertEqual(row['validation'], 'UNVERIFIED')
                self.assertIsNone(row['score'])
                self.assertNotIn('last_error', row)
        same = live.build_record('GDP', previous['score'], dict(previous['observation']),
                                 'FRESH', (NOW + timedelta(minutes=10)).isoformat(),
                                 previous, 'SOURCE_UNAVAILABLE', 'Metadatenquelle vorübergehend nicht erreichbar')
        self.assertEqual(same['score'], previous['score'])
        self.assertEqual(same['checked_at'], previous['checked_at'])
        self.assertEqual(same['last_error'], 'SOURCE_UNAVAILABLE')

    def test_retained_monthly_labour_badge_ages_without_new_source_check(self):
        checked = datetime(2026, 9, 12, 12, tzinfo=timezone.utc)
        viewed = datetime(2026, 9, 24, 12, tzinfo=timezone.utc)
        row = live.build_record('Arbeitsmarkt', 20,
            {'value': 3.0, 'date': '2026-07-31', 'checked_at': checked.isoformat(), 'reference_period': '2026-07',
             'source': 'Statistics Bureau of Japan', 'frequency': 'monthly',
             'next_due_at': '2026-10-01T15:00:00+00:00'}, 'FRESH', checked.isoformat())
        data = {'model_version': live.MODEL, 'completed_at': checked.isoformat(),
                'currencies': {'JPY': {'Arbeitsmarkt': row}}}
        self.assertEqual(row['freshness'], 'FRESH')
        self.assertTrue(live.eligible(row, viewed, factor='Arbeitsmarkt', currency='JPY')[0])
        result = live.details('JPY', viewed, data)
        self.assertEqual(result['Arbeitsmarkt'], 20)
        self.assertEqual(result['_freshness']['Arbeitsmarkt'], 'AGING')
        st = MagicMock()
        with patch.object(live, 'load', return_value=data), patch.object(live, 'now_utc', return_value=viewed):
            render_status_for_test(st)
        rows = st.table_inputs.call_args_list[1].args[0]
        item = next(item for item in rows if item['Währung'] == 'JPY' and item['Faktor'] == 'Arbeitsmarkt')
        self.assertEqual(item['Aktualität'], 'AGING')

    def test_monthly_reference_uses_period_end_for_current_badge(self):
        viewed = datetime(2026, 9, 24, 12, tzinfo=timezone.utc)
        row = live.build_record('Inflation', 20,
            {'value': 2.0, 'date': '2026-08-01', 'frequency': 'monthly'},
            'FRESH', viewed.isoformat())
        self.assertEqual(live.current_freshness(row, viewed, 'Inflation'), 'FRESH')

    def test_collector_revokes_old_policy_score_when_2y_yield_disappears(self):
        checked = NOW + timedelta(minutes=20)
        previous = live.build_record('Geldpolitik', 20,
            {'policy_rate': 3.75, 'yield_2y': 3.8, 'date': '2026-09-05',
             'source': 'Previously verified benchmark'}, 'FRESH', NOW.isoformat())
        app = Mock()
        app.compute_currency_details.return_value = {
            'Geldpolitik': None,
            '_observations': {'Geldpolitik': {'policy_rate': 3.75, 'yield_2y': None,
                                              'date': None, 'source': ''}},
            '_freshness': {'Geldpolitik': 'UNAVAILABLE'}}
        app.get_verified_policy_rate.return_value = {'verification_timestamp': checked.isoformat()}
        app.policy_rate_is_usable.return_value = True
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / 'live.json'
            live.save({'model_version': live.MODEL,
                       'currencies': {'GBP': {'Geldpolitik': previous}}}, path)
            with patch.object(live, 'CURRENCIES', ('GBP',)), \
                 patch.object(live, 'FACTORS', {'Geldpolitik': 35}), \
                 patch.object(live, 'now_utc', return_value=checked):
                live.collect(app, path)
                result = live.load(path)['currencies']['GBP']['Geldpolitik']
        self.assertEqual(result['validation'], 'UNVERIFIED')
        self.assertIsNone(result['score'])
        self.assertNotIn('last_error', result)
        self.assertIn('2J-Rendite', result['reason'])
        self.assertFalse(live.eligible(result, checked, factor='Geldpolitik', currency='GBP')[0])

    def test_cache_restarts_do_not_renew_check(self):
        with tempfile.TemporaryDirectory() as tmp:
            path=Path(tmp)/'state.json'
            data={'model_version':live.MODEL,'currencies':{'EUR':{'GDP':self.record()}}}
            data['completed_at'] = NOW.isoformat()
            data['currencies']['EUR']['GDP']['observation']['checked_at'] = NOW.isoformat()
            live.save(data,path)
            loaded=live.load(path)
            self.assertEqual(loaded,data)
            result=live.details('EUR',NOW+timedelta(hours=2),loaded)
            self.assertEqual(result['_completeness'],0)
            self.assertIsNone(result['GDP'])

    def test_memory_batch_rejects_foreign_yields_and_changed_scores(self):
        from official_yields import JAPAN_MOF_CURRENT_URL, TREASURY_TEXTVIEW_URL, TREASURY_SOURCE
        for code, source, series, url in (
            ("USD", TREASURY_SOURCE + " (TextView)", "BC_2YEAR (FRED equivalent DGS2)",
             TREASURY_TEXTVIEW_URL + "?type=daily_treasury_yield_curve"),
            ("JPY", "Japan MOF 2Y constant maturity", "2Y", JAPAN_MOF_CURRENT_URL),
            ("EUR", "Bundesbank (Germany 2Y benchmark; BBSSY.D.REN.EUR.A610.000000WT0202.A)",
             "BBSSY.D.REN.EUR.A610.000000WT0202.A",
             "https://api.statistiken.bundesbank.de/rest/data/BBSSY/D.REN.EUR.A610.000000WT0202.A"),
        ):
            row = live.build_record("Geldpolitik", 20, dict(
                policy_rate=3.6, yield_2y=3.6, date="2026-09-04", frequency="daily",
                unit="percent per annum", source=source, source_url=url, series_id=series),
                "FRESH", NOW.isoformat())
            for target in ("USD","JPY","EUR","GBP","CHF","AUD","NZD","CAD"):
                data = {"completed_at": NOW.isoformat(), "currencies": {target: {"Geldpolitik": row}}}
                with self.subTest(code=code, target=target):
                    self.assertEqual(live.eligible(row, NOW, "Geldpolitik", target)[0], target == code)
                    self.assertEqual(live.details(target, NOW, data)["Geldpolitik"], 20 if target == code else None)
            self.assertFalse(live.eligible(dict(row, score=21), NOW, "Geldpolitik", code)[0])

    def test_unidentified_yield_cannot_bypass_currency_checks(self):
        for frequency in (None, 'monthly'):
            obs = treasury_fixture('2026-09-04', 3.6, 3.6)
            obs.update(frequency=frequency, series_id='unknown', source_url=None)
            row = live.build_record('Geldpolitik', 20, obs, 'FRESH', NOW.isoformat())
            for code in live.CURRENCIES:
                with self.subTest(currency=code, frequency=frequency):
                    data = {'completed_at': NOW.isoformat(), 'currencies': {code: {'Geldpolitik': row}}}
                    self.assertFalse(live.eligible(row, NOW, 'Geldpolitik', code)[0])
                    result = live.details(code, NOW, data)
                    self.assertIsNone(result['Geldpolitik'])
                    self.assertEqual(result['_completeness'], 0)

    def test_40_factor_gate_uses_values_not_reported_coverage(self):
        records={factor:live.build_record(factor,20,{'value':1.8,'policy_rate':3.6,'yield_2y':3.6,'date':'2026-09-04'},'FRESH',NOW.isoformat()) for factor in live.FACTORS}
        records["Geldpolitik"]["observation"].update(
            frequency="daily", unit="percent per annum",
            source="Bundesbank (Germany 2Y benchmark; BBSSY.D.REN.EUR.A610.000000WT0202.A)",
            source_url="https://api.statistiken.bundesbank.de/rest/data/BBSSY/D.REN.EUR.A610.000000WT0202.A")
        # September HICP is not published at this fixture's September 7 clock.
        records['Inflation'] = live.build_record('Inflation', 20,
            {'value': 1.8, 'date': '2026-08-31'}, 'FRESH', NOW.isoformat())
        for factor in ('GDP', 'Arbeitsmarkt', 'Inflation'):
            records[factor]['observation']['checked_at'] = NOW.isoformat()
        data={'completed_at':NOW.isoformat(),'currencies':{'EUR':records}}
        self.assertEqual(live.details('EUR',NOW,data)['_completeness'],80)
        with patch.object(live, 'publication_hold', return_value=None):  # Simulate licensed surveys.
            records['PMI'] = live.build_record('PMI', 25, pmi_fixture(), 'FRESH', NOW.isoformat())
            self.assertEqual(live.details('EUR',NOW,data)['_completeness'],100)
            records['PMI']['validation']='UNVERIFIED'
            self.assertEqual(live.details('EUR',NOW,data)['_completeness'],80)

    def test_public_projection_drops_credentials_raw_and_query_urls(self):
        out=live.public_observation({'value':2,'api_key':'private','raw_response':{'token':'private'},'source':'https://example.com/?token=private','date':'2026-08-01'})
        self.assertNotIn('private',str(out))
        self.assertEqual(out['value'],2)

    def test_bea_publication_evidence_url_is_retained_without_untrusted_urls(self):
        url='https://www.bea.gov/news/2026/gdp-second-estimate-and-corporate-profits-2nd-quarter-2026'
        self.assertEqual(live.public_observation({'publication_basis':url})['publication_basis'],url)
        for bad in (url+'?token=private',url.replace('www.bea.gov','evil.example')):
            self.assertNotIn('publication_basis',live.public_observation({'publication_basis':bad}))

    def test_official_attribution_links_exclude_queries_and_other_hosts(self):
        url='https://www.stats.govt.nz/information-releases/labour-market-statistics-june-2026-quarter/'
        self.assertEqual(live.public_observation({'source_url':url})['source_url'], url)
        for bad in (url+'?token=private',url+'#private',url.replace('www.stats.govt.nz','evil.example'),url.replace('https:','http:')):
            self.assertNotIn('source_url', live.public_observation({'source_url':bad}))
        cpi='https://www.stats.govt.nz/information-releases/consumers-price-index-june-2026-quarter/'
        self.assertEqual(live.public_observation({'source_url':cpi})['source_url'], cpi)
        self.assertNotIn('source_url', live.public_observation({'source_url':cpi+'?api_key=private'}))

    def test_new_official_source_links_allow_exact_keyless_endpoints_only(self):
        urls = (
            'https://ec.europa.eu/eurostat/api/dissemination/statistics/1.0/data/prc_hicp_minr',
            'https://ec.europa.eu/eurostat/api/dissemination/statistics/1.0/data/une_rt_m',
            'https://www.ons.gov.uk/employmentandlabourmarket/peoplenotinwork/unemployment/timeseries/mgsx/lms/data',
            'https://www.ons.gov.uk/economy/inflationandpriceindices/timeseries/d7g7/mm23/data',
            'https://data.api.abs.gov.au/rest/data/CPI/3.10001.10.50.M',
            'https://api.statistiken.bundesbank.de/rest/data/BBSSY/D.REN.EUR.A610.000000WT0202.A',
            'https://www.bankofcanada.ca/valet/observations/BD.CDN.2YR.DQ.YLD/json',
            'https://fred.stlouisfed.org/series/CPIAUCNS',
            'https://fred.stlouisfed.org/series/UNRATE',
            'https://www.mof.go.jp/english/policy/jgbs/reference/interest_rate/jgbcme.csv',
            'https://www.e-stat.go.jp/en/stat-search/database?layout=dataset&statdisp_id=0004052037',
            'https://www150.statcan.gc.ca/t1/tbl1/en/tv.action?pid=1810000401',
        )
        for url in urls:
            with self.subTest(url=url):
                self.assertEqual(live.public_observation({'source_url': url})['source_url'], url)
                for bad in (url + '?api_key=private', url + '#private', url.replace('https:', 'http:')):
                    self.assertNotIn('source_url', live.public_observation({'source_url': bad}))

    def test_esri_gdp_public_source_preserves_only_stage_bound_directory_variants(self):
        base = 'https://www.esri.cao.go.jp/jp/sna/data/data_list/sokuhou/files/2026/'
        series = 'ESRI:GDP:Expenditure:Real:SA:2020:YoY'
        for path, period, stage in (
                ('qe263/tables/gaku-jk2631.csv', '2026-Q3', '1st'),
                ('qe262_2/tables/gaku-jk2622.csv', '2026-Q2', '2nd'),
                ('qe261_1/tables/gaku-jk2611.csv', '2026-Q1', '1st')):
            url = base + path
            with self.subTest(path=path):
                self.assertEqual(live.public_observation({'source_url': url})['source_url'], url)
                self.assertEqual(live.public_observation({'source_url': url, 'series_id': series,
                    'reference_period': period, 'release_stage': stage})['source_url'], url)

    def test_esri_gdp_public_source_rejects_other_series_and_mismatched_release_identity(self):
        url = ('https://www.esri.cao.go.jp/jp/sna/data/data_list/sokuhou/files/2026/'
               'qe263/tables/gaku-jk2631.csv')
        for bad in (
                url.replace('https:', 'http:'), url.replace('www.esri.cao.go.jp', 'example.invalid'),
                url + '?token=private', url + '#private', url.replace('/2026/', '/2027/'),
                url.replace('qe263', 'qe269').replace('jk2631', 'jk2691'),
                url.replace('gaku-jk2631', 'gaku-jk2632'), url.replace('gaku-jk2631', 'gaku-jk2621'),
                url.replace('/qe263/', '/qe263_2/'), url.replace('gaku-jk2631', 'kgaku-jk2631')):
            with self.subTest(bad=bad):
                self.assertNotIn('source_url', live.public_observation({'source_url': bad}))
        obs = {'source_url': url, 'series_id': 'ESRI:GDP:Expenditure:Real:SA:2020:YoY',
               'reference_period': '2026-Q3', 'release_stage': '1st'}
        for key, bad in (('series_id', 'ESRI:GDP:Other'), ('reference_period', '2026-Q2'),
                         ('reference_period', '2027-Q3'), ('release_stage', '2nd')):
            with self.subTest(key=key, bad=bad):
                self.assertNotIn('source_url', live.public_observation({**obs, key: bad}))

    def test_source_table_shows_both_policy_and_yield_when_value_is_null(self):
        record = live.build_record('Geldpolitik', 2.59 / 3 * 50,
            treasury_fixture('2026-09-04', 4.25, 4.34), 'FRESH', NOW.isoformat())
        data={'completed_at':NOW.isoformat(),'currencies':{'USD':{'Geldpolitik':record},
            'GBP':{'Geldpolitik':{'score':None,'last_error':'SOURCE_UNAVAILABLE','observation':{}}}}}
        st=MagicMock()
        with patch.object(live,'load',return_value=data), patch.object(live,'now_utc',return_value=NOW):
            render_status_for_test(st)
        rows=st.table_inputs.call_args_list[1].args[0]
        usd=next(r for r in rows if r['Währung']=='USD' and r['Faktor']=='Geldpolitik')
        gbp=next(r for r in rows if r['Währung']=='GBP' and r['Faktor']=='Geldpolitik')
        self.assertEqual(usd['Wert'],4.34)
        self.assertEqual(usd['Leitzins (%)'],4.25)
        self.assertEqual(gbp['Letzter Abruf'],'Fehlgeschlagen; kein geprüfter Wert')

    def test_individual_observation_visible_below_score_threshold_but_expired_hidden(self):
        record=live.build_record('Arbeitsmarkt',20,{'value':5.6,'date':'2026-06-30', 'checked_at': NOW.isoformat(),
            'frequency':'quarterly','next_due_at':'2026-11-03T11:00:00+00:00'},'FRESH',NOW.isoformat())
        expired=self.record()
        data={'completed_at':NOW.isoformat(),'currencies':{'NZD':{'Arbeitsmarkt':record,'GDP':expired}}}
        st=MagicMock()
        with patch.object(live,'load',return_value=data), patch.object(live,'now_utc',return_value=NOW+timedelta(hours=2)):
            render_status_for_test(st)
        overview=st.table_inputs.call_args_list[0].args[0]
        nzd=next(row for row in overview if row['Währung']=='NZD')
        self.assertEqual(nzd['Arbeitslosenquote (%)'],'5.60 · 2026-06-30')
        self.assertEqual(nzd['Reales GDP (% zum Vorjahr)'],'—')
        source_rows=st.table_inputs.call_args_list[1].args[0]
        labour=next(r for r in source_rows if r['Währung']=='NZD' and r['Faktor']=='Arbeitsmarkt')
        gdp=next(r for r in source_rows if r['Währung']=='NZD' and r['Faktor']=='GDP')
        self.assertEqual(labour['Wert'],5.6)
        self.assertEqual(gdp['Status'],'Gesperrt')
        self.assertIsNone(gdp['Wert'])
        self.assertEqual(gdp['Referenzperiode'],expired['observation']['date'])
        self.assertEqual(gdp['Quelle'],'Eurostat')
        self.assertEqual(live.details('NZD',NOW+timedelta(hours=2),data)['_completeness'],20)

    def test_overview_preserves_official_provisional_flag(self):
        for flag in ('p', 'e'):
            record=live.build_record('Inflation',20,{'value':3.2,'date':'2026-08-01', 'checked_at': NOW.isoformat(),
                'reference_period':'2026-08','provider_status':flag},'FRESH',NOW.isoformat())
            data={'completed_at':NOW.isoformat(),'currencies':{'EUR':{'Inflation':record}}}
            st=MagicMock()
            with patch.object(live,'load',return_value=data), patch.object(live,'now_utc',return_value=NOW):
                render_status_for_test(st)
            overview=st.table_inputs.call_args_list[0].args[0]
            eur=next(row for row in overview if row['Währung']=='EUR')
            self.assertEqual(eur['Inflation (% zum Vorjahr)'],'3.20 · 2026-08 (vorläufig) · HICP · EA21 fix')

    def test_bfs_provisional_flag_and_dataset_attribution_are_visible(self):
        record=live.build_record('Inflation',20,{'value':0.9,'date':'2026-08-31', 'checked_at': NOW.isoformat(),
            'reference_period':'2026-08','is_estimate':True,'source':'BFS',
            'source_title':'HVPI Schweiz (2025=100): Detailresultate seit 2005',
            'source_url':'https://dam-api.bfs.admin.ch/hub/api/dam/assets/36835033/master'},
            'FRESH',NOW.isoformat())
        st=MagicMock()
        with patch.object(live,'load',return_value={'completed_at':NOW.isoformat(),'currencies':{'CHF':{'Inflation':record}}}), patch.object(live,'now_utc',return_value=NOW):
            render_status_for_test(st)
        overview=next(r for r in st.table_inputs.call_args_list[0].args[0] if r['Währung']=='CHF')
        self.assertEqual(overview['Faktoren'],'1/5')
        self.assertEqual(overview['Gewichtete CORE-Abdeckung'],'20%')
        row=next(r for r in st.table_inputs.call_args_list[1].args[0] if r['Währung']=='CHF' and r['Faktor']=='Inflation')
        self.assertEqual(row['Veröffentlichungsstatus'],'Amtlich vorläufig')
        self.assertEqual(row['Datensatz'],record['observation']['source_title'])
        self.assertIn('dam-api.bfs.admin.ch',row['Quellenlink'])

    def test_no_completed_live_run_hides_individually_valid_observations(self):
        record=live.build_record('Inflation',20,{'value':0.9,'date':'2026-08-31'},'FRESH',NOW.isoformat())
        for completed_at in (None,'invalid',(NOW+timedelta(minutes=1)).isoformat()):
            with self.subTest(completed_at=completed_at):
                data={'completed_at':completed_at,'currencies':{'CHF':{'Inflation':record}}}
                self.assertTrue(live.eligible(record,NOW,factor='Inflation',currency='CHF')[0])
                details=live.details('CHF',NOW,data)
                self.assertFalse(details['_live_checked'])
                self.assertIsNone(details['Inflation'])
                self.assertEqual(details['_completeness'],0)
                self.assertEqual(details['_freshness']['Inflation'],'UNAVAILABLE')
                self.assertEqual(details['_blocking_reasons']['Inflation'],'Kein abgeschlossener Live-Datensatz')
                self.assertEqual(details['_observations']['Inflation']['value'],0.9)
                st=MagicMock()
                with patch.object(live,'load',return_value=data),patch.object(live,'now_utc',return_value=NOW):
                    render_status_for_test(st)
                overview=next(r for r in st.table_inputs.call_args_list[0].args[0] if r['Währung']=='CHF')
                self.assertEqual(overview['Faktoren'],'0/5')
                self.assertEqual(overview['Gewichtete CORE-Abdeckung'],'0%')
                self.assertEqual(overview['Inflation (% zum Vorjahr)'],'—')
                row=next(r for r in st.table_inputs.call_args_list[1].args[0] if r['Währung']=='CHF' and r['Faktor']=='Inflation')
                self.assertEqual(row['Status'],'Gesperrt')
                self.assertEqual(row['Grund'],'Kein abgeschlossener Live-Datensatz')
                self.assertIsNone(row['Wert'])
                self.assertEqual(row['Referenzperiode'],'2026-08-31')

    def test_source_table_masks_blocked_yield_and_policy_without_mutating_observations(self):
        record = live.build_record('Geldpolitik', 2.59 / 3 * 50,
            treasury_fixture('2026-09-04', 4.25, 4.34), 'FRESH', NOW.isoformat())
        self.assertTrue(live.eligible(record,NOW,factor='Geldpolitik',currency='USD')[0])
        for completed_at,at in ((None,NOW),('invalid',NOW),
                                ((NOW+timedelta(minutes=1)).isoformat(),NOW),
                                (NOW.isoformat(),NOW+timedelta(hours=1))):
            with self.subTest(completed_at=completed_at,at=at):
                data={'completed_at':completed_at,'currencies':{'USD':{'Geldpolitik':copy.deepcopy(record)}}}
                original=copy.deepcopy(data)
                st=MagicMock()
                with patch.object(live,'load',return_value=data),patch.object(live,'now_utc',return_value=at):
                    render_status_for_test(st)
                row=next(r for r in st.table_inputs.call_args_list[1].args[0]
                         if r['Währung']=='USD' and r['Faktor']=='Geldpolitik')
                self.assertEqual(row['Status'],'Gesperrt')
                self.assertIsNone(row['Wert'])
                self.assertIsNone(row['Leitzins (%)'])
                self.assertEqual(row['Quelle'], record['observation']['source'])
                self.assertEqual(row['Referenzperiode'],'2026-09-04')
                self.assertEqual(data,original)

    def test_quarterly_labour_age_still_expires_and_release_deadline_wins(self):
        row=live.build_record('Arbeitsmarkt',20,{'value':5.6,'date':'2026-06-30','frequency':'quarterly',
            'next_due_at':'2026-11-03T11:00:00+00:00'},'FRESH',NOW.isoformat())
        self.assertEqual(row['expires_at'],'2026-12-27T00:00:00+00:00')
        self.assertTrue(live.eligible(row,datetime(2026,10,1,tzinfo=timezone.utc))[0])
        self.assertFalse(live.eligible(row,datetime(2026,11,3,11,tzinfo=timezone.utc))[0])

    def test_block_reason_survives_missing_score(self):
        row = {'score': None, 'validation': 'UNVERIFIED', 'reason': 'GDP licence unresolved'}
        result = live.details('EUR', NOW, {'currencies': {'EUR': {'GDP': row}}})
        self.assertEqual(result['_blocking_reasons']['GDP'], 'GDP licence unresolved')
        st = MagicMock()
        with patch.object(live, 'load', return_value={'currencies': {'EUR': {'GDP': row}}}):
            render_status_for_test(st)
        block_rows = st.table_inputs.call_args_list[2].args[0]
        eur = next(item for item in block_rows if item['Währung'] == 'EUR')
        self.assertIn('GDP: GDP licence unresolved', eur['Sperrgründe'])
        row['reason'] = 'GDP: Anbieterfreigabe fehlt'
        st = MagicMock()
        with patch.object(live, 'load', return_value={'currencies': {'EUR': {'GDP': row}}}):
            render_status_for_test(st)
        block_rows = st.table_inputs.call_args_list[2].args[0]
        eur = next(item for item in block_rows if item['Währung'] == 'EUR')
        self.assertIn('GDP: Anbieterfreigabe fehlt', eur['Sperrgründe'])
        self.assertNotIn('GDP: GDP:', eur['Sperrgründe'])

    def test_held_reasons_never_echo_arbitrary_text_from_unverified_rows(self):
        for currency, factor in [('CAD', 'Geldpolitik'), ('EUR', 'PMI'), ('NZD', 'PMI')]:
            with self.subTest(currency=currency, factor=factor), tempfile.TemporaryDirectory() as tmp:
                row = dict(validation='UNVERIFIED', reason='Untrusted survey 54.1', score=None,
                           last_attempt_at=NOW.isoformat(), observation={})
                data = dict(model_version=live.MODEL, completed_at=NOW.isoformat(),
                            currencies={currency: {factor: row}})
                fixed = live.publication_hold(currency, factor)
                self.assertEqual(live.eligible(row, NOW, factor, currency), (False, fixed))
                self.assertEqual(live.details(currency, NOW, data)['_blocking_reasons'][factor], fixed)
                with patch.object(live, 'load', return_value=data), patch.object(live, 'now_utc', return_value=NOW):
                    rows = live.render_status(MagicMock(), return_rows=True)
                    self.assertNotIn(row['reason'], str(rows))
                path = Path(tmp) / 'live.json'
                live.save(data, path)
                self.assertEqual(live.load(path)['currencies'][currency][factor]['reason'], fixed)

    def test_read_checks_expected_factor_and_completed_run(self):
        row = self.record()
        data = {'completed_at': NOW.isoformat(), 'currencies': {'EUR': {'Geldpolitik': row}}}
        result = live.details('EUR', NOW, data)
        self.assertIsNone(result['Geldpolitik'])
        self.assertIn('Zuordnung', result['_blocking_reasons']['Geldpolitik'])
        self.assertTrue(result['_live_checked'])
        for timestamp in (None, 'bad', (NOW + timedelta(seconds=1)).isoformat()):
            data['completed_at'] = timestamp
            self.assertFalse(live.details('EUR', NOW, data)['_live_checked'])

    @patch('official_bls.fetch_release_state')
    def test_collector_metadata_outage_cannot_hide_new_raw_score(self, bls):
        previous, release = self.usd_labour_fixture()
        bls.return_value = release
        app = Mock()
        app.FRED_KEY = 'test-only'
        app.compute_currency_details.return_value = {
            'Arbeitsmarkt': 99, '_observations': {'Arbeitsmarkt': dict(previous['observation'])},
            '_freshness': {'Arbeitsmarkt': 'FRESH'}}
        app.get_verified_policy_rate.return_value = {'verification_timestamp': NOW.isoformat()}
        for outage in (True, False, "invalid_json"):
            with tempfile.TemporaryDirectory() as tmp:
                path = Path(tmp) / 'live.json'
                live.save({'model_version': live.MODEL, 'currencies': {'USD': {'Arbeitsmarkt': previous}}}, path)
                app.requests.get.side_effect = requests.exceptions.Timeout('unavailable') if outage is True else None
                app.requests.get.return_value = Mock()
                if outage == "invalid_json":
                    app.requests.get.return_value.json.side_effect = requests.exceptions.JSONDecodeError("bad", "invalid", 0)
                with patch.object(live, 'now_utc', return_value=NOW + timedelta(minutes=30)), \
                     patch.object(live, 'CURRENCIES', ('USD',)), \
                     patch.object(live, 'FACTORS', {'Arbeitsmarkt': 20}), \
                     patch('source_contracts.validate_fred_metadata', return_value=False):
                    live.collect(app, path)
                result = live.load(path)['currencies']['USD']['Arbeitsmarkt']
                self.assertEqual(result['validation'], 'UNVERIFIED')
                self.assertIsNone(result['score'])
                self.assertFalse(live.eligible(result, NOW)[0])

        # A parser/schema failure must not be reclassified by a concurrent
        # failure of the separate metadata endpoint.
        app.compute_currency_details.return_value = {
            'Arbeitsmarkt': None,
            '_observations': {'Arbeitsmarkt': {**previous['observation'], '_validation': 'UNVERIFIED'}},
            '_freshness': {'Arbeitsmarkt': 'UNAVAILABLE'}}
        app.requests.get.side_effect = requests.exceptions.Timeout('metadata offline')
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / 'live.json'
            live.save({'model_version': live.MODEL, 'currencies': {'USD': {'Arbeitsmarkt': previous}}}, path)
            with patch.object(live, 'now_utc', return_value=NOW + timedelta(minutes=30)), \
                 patch.object(live, 'CURRENCIES', ('USD',)), \
                 patch.object(live, 'FACTORS', {'Arbeitsmarkt': 20}):
                live.collect(app, path)
            result = live.load(path)['currencies']['USD']['Arbeitsmarkt']
            self.assertEqual(result['validation'], 'UNVERIFIED')
            self.assertIsNone(result['score'])

    @patch('official_bls.fetch_release_state')
    def test_fred_missing_key_or_permanent_http_error_cannot_retain_old_score(self, bls):
        previous, release = self.usd_labour_fixture()
        bls.return_value = release
        app = Mock()
        app.compute_currency_details.return_value = {
            'Arbeitsmarkt': 99,
            '_observations': {'Arbeitsmarkt': dict(previous['observation'])},
            '_freshness': {'Arbeitsmarkt': 'FRESH'}}
        response = requests.Response()
        response.status_code = 401
        response.url = 'https://api.stlouisfed.org'
        with self.assertRaises(requests.exceptions.HTTPError) as caught:
            response.raise_for_status()
        for missing_key in (True, False):
            with self.subTest(missing_key=missing_key), tempfile.TemporaryDirectory() as tmp:
                path = Path(tmp) / 'live.json'
                live.save({'model_version': live.MODEL,
                           'currencies': {'USD': {'Arbeitsmarkt': previous}}}, path)
                app.FRED_KEY = None if missing_key else 'test-only'
                app.requests.get.side_effect = None if missing_key else caught.exception
                with patch.object(live, 'now_utc', return_value=NOW + timedelta(minutes=20)), \
                     patch.object(live, 'CURRENCIES', ('USD',)), \
                     patch.object(live, 'FACTORS', {'Arbeitsmarkt': 20}):
                    live.collect(app, path)
                    result = live.load(path)['currencies']['USD']['Arbeitsmarkt']
                self.assertEqual(result['validation'], 'UNVERIFIED')
                self.assertIsNone(result['score'])
                self.assertNotIn('last_error', result)

    def test_runtime_path_is_stable_per_checkout_and_does_not_create_directory(self):
        with tempfile.TemporaryDirectory() as tmp, patch.object(live.tempfile, 'gettempdir', return_value=tmp):
            with patch.object(live.Path, 'cwd', return_value=Path(tmp) / 'one'):
                first = live.runtime_directory()
                self.assertEqual(first, live.runtime_directory())
                self.assertFalse(first.exists())
            with patch.object(live.Path, 'cwd', return_value=Path(tmp) / 'two'):
                self.assertNotEqual(first, live.runtime_directory())
            self.assertEqual(list(Path(tmp).iterdir()), [])

    def test_ui_selects_newest_complete_model_without_merging(self):
        with tempfile.TemporaryDirectory() as tmp:
            base, runtime = Path(tmp) / 'base', Path(tmp) / 'runtime'
            base.mkdir(); runtime.mkdir()
            older = {'model_version': live.MODEL, 'completed_at': (NOW - timedelta(minutes=30)).isoformat(),
                     'currencies': {'EUR': {'GDP': self.record()}}}
            previous = older['currencies']['EUR']['GDP']
            previous['checked_at'] = previous['observation']['checked_at'] = older['completed_at']
            newer = {'model_version': live.MODEL, 'completed_at': NOW.isoformat(), 'currencies': {}}
            live.save(older, base / live.PATH); live.save(newer, runtime / live.PATH)
            with patch.object(live.Path, 'cwd', return_value=base), patch.object(live, 'runtime_directory', return_value=runtime), patch('shared_snapshot.bundled_snapshot_directory', return_value=base), patch('shared_snapshot.current_shared_directory', return_value=runtime), patch.object(live, 'now_utc', return_value=NOW), patch.dict(os.environ, {'FX_COLLECTOR': '0'}):
                self.assertEqual(live.selected_live_directory(), runtime)
                self.assertEqual(live.load(), newer)
                self.assertEqual(live.load(base / live.PATH), older)
                live.save(newer, base / live.PATH); live.save(older, runtime / live.PATH)
                self.assertEqual(live.selected_live_directory(), base)
                self.assertEqual(live.load(), newer)

    def test_runtime_invalid_future_or_other_model_is_never_selected(self):
        with tempfile.TemporaryDirectory() as tmp:
            base, runtime = Path(tmp) / 'base', Path(tmp) / 'runtime'
            base.mkdir(); runtime.mkdir()
            good = {'model_version': live.MODEL, 'completed_at': NOW.isoformat()}
            live.save(good, base / live.PATH)
            candidates = [None, [], {}, {'model_version': live.MODEL, 'completed_at': 'bad'},
                          dict(good, completed_at=(NOW + timedelta(seconds=1)).isoformat()),
                          dict(good, model_version='CORE_OTHER')]
            with patch.object(live.Path, 'cwd', return_value=base), patch.object(live, 'runtime_directory', return_value=runtime), patch('shared_snapshot.bundled_snapshot_directory', return_value=base), patch('shared_snapshot.current_shared_directory', return_value=runtime), patch.object(live, 'now_utc', return_value=NOW), patch.dict(os.environ, {'FX_COLLECTOR': '0'}):
                for bad in candidates:
                    import json
                    (runtime / live.PATH).write_text(json.dumps(bad))
                    self.assertEqual(live.selected_live_directory(), base)
                    self.assertEqual(live.load(), good)
                (runtime / live.PATH).write_text('{broken')
                self.assertEqual(live.load(), good)

    def test_collector_does_not_select_newer_ui_runtime(self):
        with tempfile.TemporaryDirectory() as tmp:
            base, runtime = Path(tmp) / 'base', Path(tmp) / 'runtime'
            base.mkdir(); runtime.mkdir()
            live.save({'model_version': live.MODEL, 'completed_at': NOW.isoformat()}, runtime / live.PATH)
            with patch.object(live.Path, 'cwd', return_value=base), patch.object(live, 'runtime_directory', return_value=runtime), patch.dict(os.environ, {'FX_COLLECTOR': '1'}):
                self.assertEqual(live.selected_live_directory(), base)
                # An explicit path also remains completely independent of selection.
                self.assertEqual(live.load(base / live.PATH), {})

    def test_operator_budget_comes_from_selected_dataset_directory(self):
        import json
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp)
            (path / 'data_collection_status.json').write_text(json.dumps({'providers': {'runtime.example': {'status': 'SUCCESS'}}}))
            st = MagicMock()
            with patch.object(live, 'selected_live_directory', return_value=path), patch.object(live, 'load', return_value={}):
                render_status_for_test(st, authorized=True)
            providers = st.table_inputs.call_args_list[-1].args[0]
            self.assertEqual(providers[0]['Anbieter'], 'runtime.example')

    def test_invalid_previous_record_does_not_hide_current_failure_reason(self):
        for previous in ({'score': None, 'validation': 'VALID', 'reason': 'Old generic reason'},
                         {'score': 20, 'validation': 'UNVERIFIED', 'reason': 'Old generic reason'}):
            row = live.build_record('Geldpolitik', None, {}, 'UNAVAILABLE', NOW.isoformat(),
                                    previous=previous, reason='No verified 2Y yield')
            self.assertEqual(row['reason'], 'No verified 2Y yield')
            self.assertNotIn('last_error', row)
            self.assertFalse(live.eligible(row, NOW)[0])


class FreshnessDeadlineDisplayTests(unittest.TestCase):
    CHECKED = datetime(2026, 10, 2, 15, 9, 1, 294035, tzinfo=timezone.utc)
    COMPLETED = datetime(2026, 10, 2, 15, 9, 50, 172030, tzinfo=timezone.utc)

    def record(self, currency='AUD', factor='GDP', hourly=True):
        # Representative records from the completed public 02.10.2026 batch.
        value, published, due = {
            ('USD', 'GDP'): (2.1915745328897174, '2026-09-30T12:30:00+00:00', '2026-10-29T12:30:00+00:00'),
            ('AUD', 'Arbeitsmarkt'): (4.64629609, '2026-09-24T01:30:00+00:00', '2026-10-15T00:30:00+00:00'),
            ('AUD', 'GDP'): (2.137635765206136, '2026-09-02T01:30:00+00:00', '2026-12-02T00:30:00+00:00'),
            ('NZD', 'GDP'): (3.0053354082143047, '2026-09-16T22:45:00+00:00', '2026-12-16T11:00:00+00:00'),
        }[(currency, factor)]
        monthly = factor == 'Arbeitsmarkt'
        return live.build_record(factor, 20, {
            'value': value, 'date': '2026-08-31' if monthly else '2026-06-30',
            'reference_period': '2026-08' if monthly else '2026-Q2',
            'source': {'USD': 'BEA', 'AUD': 'ABS', 'NZD': 'Stats NZ GDP expenditure'}[currency],
            'unit': 'percent of labour force' if monthly else 'percent YoY',
            'frequency': 'monthly' if monthly else 'quarterly', 'seasonal_adjustment': 'SA',
            'published_at': published, 'next_due_at': due, 'needs_hourly_check': hourly,
            'checked_at': (self.CHECKED + timedelta(seconds=1)).isoformat(),
        }, 'FRESH', self.CHECKED.isoformat())

    def render(self, record, now=None, currency='AUD', factor='GDP'):
        data = {'model_version': live.MODEL, 'status': 'PARTIAL',
                'last_attempt_at': self.CHECKED.isoformat(), 'completed_at': self.COMPLETED.isoformat(),
                'currencies': {currency: {factor: record}}}
        original = copy.deepcopy(data)
        st = MagicMock()
        with patch.object(live, 'load', return_value=data), \
             patch.object(live, 'now_utc', return_value=now or self.COMPLETED):
            render_status_for_test(st)
        self.assertEqual(data, original)
        rows = st.table_inputs.call_args_list[1].args[0]
        return next(row for row in rows if row['Währung'] == currency and row['Faktor'] == factor)

    def test_known_release_and_earlier_hourly_check_are_shown_separately(self):
        check_due = self.CHECKED + timedelta(hours=1)
        for currency, factor in (('USD', 'GDP'), ('AUD', 'Arbeitsmarkt'), ('AUD', 'GDP')):
            with self.subTest(currency=currency, factor=factor):
                record = self.record(currency, factor)
                row = self.render(record, currency=currency, factor=factor)
                self.assertEqual(row['Nächster Quellentermin'], record['next_due_at'])
                self.assertEqual(row['Aktualitätsprüfung fällig'],
                                 'Ab ' + check_due.isoformat() + ' (stündliche Prüfung)')
                self.assertEqual(row['Veröffentlicht'], record['published_at'])
                self.assertEqual(row['Status'], 'Verfügbar')
                self.assertNotIn('Nächste Fälligkeit', row)
                self.assertTrue(live.eligible(record, check_due - timedelta(microseconds=1),
                                              factor=factor, currency=currency)[0])
                at_due = self.render(record, check_due, currency, factor)
                self.assertEqual(at_due['Status'], 'Gesperrt')
                self.assertEqual(at_due['Aktualitätsprüfung fällig'],
                                 'Fällig seit ' + check_due.isoformat() + ' (stündliche Prüfung)')

    def test_unknown_calendar_keeps_release_unknown_and_shows_hourly_check(self):
        record = self.record(hourly=None)
        record['next_due_at'] = record['observation']['next_due_at'] = None
        row = self.render(record)
        self.assertEqual(row['Nächster Quellentermin'], 'Unbekannt')
        self.assertEqual(row['Aktualitätsprüfung fällig'],
                         'Ab ' + (self.CHECKED + timedelta(hours=1)).isoformat() + ' (stündliche Prüfung)')

    def test_known_release_without_hourly_check_uses_calendar_deadline(self):
        record = self.record('NZD', hourly=False)
        row = self.render(record, self.CHECKED + timedelta(hours=2), 'NZD')
        self.assertEqual(row['Status'], 'Verfügbar')
        self.assertEqual(row['Aktualitätsprüfung fällig'],
                         'Ab ' + record['next_due_at'] + ' (Quellenfrist)')

    def test_missing_invalid_or_future_check_metadata_has_no_invented_deadline(self):
        for changes in ({'checked_at': None}, {'checked_at': 'unknown'},
                        {'checked_at': (self.COMPLETED + timedelta(minutes=1)).isoformat()},
                        {'expires_at': None}, {'expires_at': 'unknown'}, {'next_due_at': 'unknown'}):
            with self.subTest(changes=changes):
                record = self.record()
                record.update(changes)
                row = self.render(record)
                self.assertEqual(row['Status'], 'Gesperrt')
                self.assertEqual(row['Aktualitätsprüfung fällig'], 'Nicht bestätigt')
                if changes.get('next_due_at') == 'unknown':
                    self.assertEqual(row['Nächster Quellentermin'], 'Unbekannt')

    def test_reached_publication_deadline_is_explicitly_due_and_blocked(self):
        record = self.record('NZD', hourly=False)
        due = live.timestamp(record['next_due_at'])
        before = self.render(record, due - timedelta(microseconds=1), 'NZD')
        self.assertEqual(before['Status'], 'Verfügbar')
        row = self.render(record, due, 'NZD')
        self.assertEqual(row['Status'], 'Gesperrt')
        self.assertEqual(row['Aktualitätsprüfung fällig'],
                         'Fällig seit ' + due.isoformat() + ' (Quellenfrist)')

    def test_earliest_calendar_or_age_boundary_takes_precedence_over_hourly_check(self):
        for field, reason in (('next_due_at', 'Quellenfrist'),
                              ('expires_at', 'Altersgrenze; neuerer Wert erforderlich')):
            with self.subTest(field=field):
                record = self.record()
                due = self.CHECKED + timedelta(minutes=30)
                record[field] = due.isoformat()
                row = self.render(record)
                self.assertEqual(row['Aktualitätsprüfung fällig'],
                                 'Ab ' + due.isoformat() + ' (' + reason + ')')
                self.assertTrue(live.eligible(record, due - timedelta(microseconds=1),
                                              factor='GDP', currency='AUD')[0])
                row = self.render(record, due)
                self.assertEqual(row['Status'], 'Gesperrt')
                self.assertEqual(row['Aktualitätsprüfung fällig'],
                                 'Fällig seit ' + due.isoformat() + ' (' + reason + ')')

    def test_date_only_release_keeps_conservative_timezone_annotation(self):
        record = self.record('NZD', hourly=False)
        record['observation']['next_due_precision'] = 'date_only_start_of_NZ_day'
        row = self.render(record, currency='NZD')
        self.assertEqual(row['Nächster Quellentermin'], record['next_due_at'] +
                         ' (Prüffrist ab Tagesbeginn in Neuseeland, keine Uhrzeit im Datensatz)')
        self.assertEqual(row['Aktualitätsprüfung fällig'],
                         'Ab ' + record['next_due_at'] + ' (Quellenfrist)')


class DirectMacroFailureClassificationTests(unittest.TestCase):
    def test_ons_and_quarterly_labour_only_classify_transport_as_outage(self):
        import ast
        from test_core_regressions import load_core
        core = load_core()
        tree = ast.parse(Path(__file__).with_name('app.py').read_text())
        route = next(n for n in tree.body if isinstance(n, ast.FunctionDef)
                     and n.name == 'get_macro_observation_details')
        exec(compile(ast.Module(body=[route], type_ignores=[]), '<macro-route>', 'exec'), core)

        class Clock(datetime):
            @classmethod
            def now(cls, tz=None):
                return NOW.astimezone(tz) if tz else NOW.replace(tzinfo=None)

        core.update(datetime=Clock, requests=requests)
        cases = (('GBP', 'GDP', 'official_ons.fetch_ons_gdp'),
                 ('GBP', 'Arbeitsmarkt', 'official_ons.fetch_ons_labour'),
                 ('CHF', 'Arbeitsmarkt', 'official_quarterly_labour.fetch_quarterly_labour'),
                 ('NZD', 'Arbeitsmarkt', 'official_quarterly_labour.fetch_quarterly_labour'))
        for currency, factor, target in cases:
            for failure, expected in ((requests.exceptions.Timeout('offline'), 'SOURCE_UNAVAILABLE'),
                                      (requests.RequestException('unspecified'), 'UNVERIFIED'),
                                      (requests.exceptions.JSONDecodeError('bad', '{', 0), 'UNVERIFIED'),
                                      (ValueError('schema conflict'), 'UNVERIFIED')):
                with self.subTest(currency=currency, factor=factor, expected=expected), \
                     patch(target, side_effect=failure):
                    result = core['get_macro_observation_details'](currency, factor, NOW.date().isoformat())
                    self.assertIsNone(result['value'])
                    self.assertEqual(result['_validation'], expected)


class CpiTransportClassificationTests(unittest.TestCase):
    def test_only_temporary_http_and_network_failures_allow_cache_reuse(self):
        for status, expected in ((503, True), (429, True), (409, False), (404, False), (401, False)):
            response = requests.Response()
            response.status_code = status
            response.url = 'https://official.example'
            with self.subTest(status=status):
                with self.assertRaises(requests.exceptions.HTTPError) as caught:
                    response.raise_for_status()
                self.assertEqual(live.temporary_source_outage(caught.exception), expected)
        self.assertTrue(live.temporary_source_outage(requests.exceptions.Timeout('offline')))
        self.assertFalse(live.temporary_source_outage(requests.exceptions.SSLError('certificate')))
        self.assertFalse(live.temporary_source_outage(requests.RequestException('unknown')))
        self.assertFalse(live.temporary_source_outage(
            requests.exceptions.JSONDecodeError('bad', '{', 0)))

    def test_cpi_loaders_propagate_only_confirmed_transport_failures(self):
        import ast
        import pandas as pd
        tree = ast.parse(Path(__file__).with_name('app.py').read_text())
        names = {'get_ons_cpi_data', 'get_statcan_cpi_data', 'get_statsnz_cpi_data', 'get_fred_data'}
        nodes = [node for node in tree.body if isinstance(node, ast.FunctionDef) and node.name in names]
        for node in nodes:
            node.decorator_list = []
        transport = Mock(exceptions=requests.exceptions, RequestException=requests.RequestException)
        ns = {'requests': transport, 'live_data': live, 'pd': pd, 'datetime': datetime,
              'check_demo_active': lambda: False,
              'fetch_fred_live': Mock(side_effect=requests.exceptions.Timeout('offline')),
              'parse_statsnz_cpi_release': Mock(return_value=None)}
        exec(compile(ast.Module(body=nodes, type_ignores=[]), '<cpi-loaders>', 'exec'), ns)
        transport.get.side_effect = requests.exceptions.Timeout('offline')
        transport.post.side_effect = requests.exceptions.Timeout('offline')
        for name, args in (('get_ons_cpi_data', ()), ('get_statcan_cpi_data', ()),
                           ('get_statsnz_cpi_data', ()), ('get_fred_data', ('CPIAUCNS', 'test-only'))):
            with self.subTest(loader=name):
                with self.assertRaises(requests.exceptions.Timeout):
                    ns[name](*args, propagate_transport=True)
                self.assertFalse(ns[name](*args, propagate_transport=False)[-1])
        transport.get.side_effect = None
        for status in (401, 503):
            response = requests.Response()
            response.status_code = status
            response.url = 'https://www.ons.gov.uk'
            transport.get.return_value = response
            with self.subTest(ons_status=status):
                if status == 503:
                    with self.assertRaises(requests.exceptions.HTTPError):
                        ns['get_ons_cpi_data'](propagate_transport=True)
                else:
                    self.assertFalse(ns['get_ons_cpi_data'](propagate_transport=True)[-1])
        malformed = requests.Response()
        malformed.status_code = 200
        malformed._content = b'{invalid-json'
        transport.get.return_value = malformed
        self.assertFalse(ns['get_ons_cpi_data'](propagate_transport=True)[-1])

        outage = requests.Response()
        outage.status_code = 200
        outage.headers['Content-Type'] = 'text/html'
        outage._content = b"<html><title>Statistics Canada - We're sorry! The website is currently unavailable</title></html>"
        transport.post.side_effect = None
        transport.post.return_value = outage
        with self.assertRaisesRegex(requests.RequestException, 'STATCAN_OFFICIAL_OUTAGE'):
            ns['get_statcan_cpi_data'](propagate_transport=True)

        unknown_html = requests.Response()
        unknown_html.status_code = 200
        unknown_html.headers['Content-Type'] = 'text/html'
        unknown_html._content = b'<html><title>Unexpected response</title></html>'
        transport.post.return_value = unknown_html
        self.assertFalse(ns['get_statcan_cpi_data'](propagate_transport=True)[-1])

    def test_stats_nz_older_quarter_cannot_override_unchecked_newer_quarter(self):
        import ast
        import pandas as pd
        tree = ast.parse(Path(__file__).with_name('app.py').read_text())
        loader = next(node for node in tree.body if isinstance(node, ast.FunctionDef)
                      and node.name == 'get_statsnz_cpi_data')
        loader.decorator_list = []
        transport = Mock(exceptions=requests.exceptions, RequestException=requests.RequestException)
        responses = []
        for status in (503, 200, 404):
            response = requests.Response()
            response.status_code = status
            response.url = 'https://www.stats.govt.nz'
            response._content = b'official CPI page' if status == 200 else b''
            responses.append(response)
        transport.get.side_effect = responses
        future_due = (pd.Timestamp.now(tz='UTC') + pd.Timedelta(days=1)).isoformat()
        parser = Mock(return_value={'date': pd.Timestamp('2026-03-31'), 'value': 2.8,
                                    'next_due_at': future_due})
        ns = {'requests': transport, 'live_data': live, 'pd': pd, 'datetime': datetime,
              'parse_statsnz_cpi_release': parser}
        exec(compile(ast.Module(body=[loader], type_ignores=[]), '<stats-nz-cpi>', 'exec'), ns)
        with self.assertRaises(requests.exceptions.Timeout):
            ns['get_statsnz_cpi_data'](propagate_transport=True)
        self.assertEqual(parser.call_count, 1)

        denied = requests.Response()
        denied.status_code = 403
        denied.url = 'https://www.stats.govt.nz'
        denied._content = b'access denied'
        transport.get.side_effect = [denied, responses[1], responses[2]]
        result = ns['get_statsnz_cpi_data'](propagate_transport=True)
        self.assertIsNone(result[0])
        self.assertFalse(result[-1])
        transport.get.side_effect = [responses[2], responses[1]]
        result = ns['get_statsnz_cpi_data'](propagate_transport=True)
        self.assertTrue(result[-1])
        parser.return_value = {'date': pd.Timestamp('2026-03-31'), 'value': 2.8,
                               'next_due_at': (pd.Timestamp.now(tz='UTC') - pd.Timedelta(days=1)).isoformat()}
        transport.get.side_effect = [responses[2], responses[1], responses[2]]
        result = ns['get_statsnz_cpi_data'](propagate_transport=True)
        self.assertFalse(result[-1])
        parser.return_value = {'date': pd.Timestamp('2026-03-31'), 'value': 2.8}
        transport.get.side_effect = [responses[2], responses[1], responses[2]]
        result = ns['get_statsnz_cpi_data'](propagate_transport=True)
        self.assertFalse(result[-1])
        transport.get.side_effect = [responses[1]]
        result = ns['get_statsnz_cpi_data'](propagate_transport=True)
        self.assertTrue(result[-1])

    def test_current_cpi_transport_status_reaches_collector_validation(self):
        import ast
        import pandas as pd
        from test_core_regressions import load_core
        checked = datetime(2026, 9, 8, 12, tzinfo=timezone.utc)

        class Clock(datetime):
            @classmethod
            def now(cls, tz=None):
                return checked.astimezone(tz) if tz else checked.replace(tzinfo=None)

        core = load_core()
        tree = ast.parse(Path(__file__).with_name('app.py').read_text())
        route = next(node for node in tree.body if isinstance(node, ast.FunctionDef)
                     and node.name == 'get_cpi_yoy_details')
        exec(compile(ast.Module(body=[route], type_ignores=[]), '<cpi-route>', 'exec'), core)
        core.update(datetime=Clock, pd=pd, requests=requests, FRED_KEY='test-only',
                    get_ons_cpi_data=Mock(side_effect=requests.exceptions.Timeout('offline')),
                    get_statcan_cpi_data=Mock(side_effect=requests.exceptions.Timeout('offline')),
                    get_statsnz_cpi_data=Mock(side_effect=requests.exceptions.Timeout('offline')),
                    get_fred_data=Mock(side_effect=requests.exceptions.Timeout('offline')))
        with patch.dict(os.environ, {'FX_COLLECTOR': '1'}):
            for currency in ('GBP', 'CAD', 'NZD', 'USD'):
                with self.subTest(currency=currency):
                    result = core['get_cpi_yoy_details'](currency, checked.date().isoformat())
                    self.assertIsNone(result[0])
                    self.assertEqual(result[5], 'SOURCE_UNAVAILABLE')
                    detail = core['compute_currency_details'](
                        currency, checked.date().isoformat(), include_context=False,
                        factors_to_refresh=('Inflation',))
                    self.assertEqual(detail['_observations']['Inflation']['_validation'], 'SOURCE_UNAVAILABLE')

            core['get_statcan_cpi_data'].side_effect = live.StatCanCpiTableLocked()
            detail = core['compute_currency_details'](
                'CAD', checked.date().isoformat(), include_context=False,
                factors_to_refresh=('Inflation',))
            row = detail['_observations']['Inflation']
            self.assertEqual(row['_validation'], 'SOURCE_UNAVAILABLE')
            self.assertEqual(live._public_reason(row['_reason']), row['_reason'])
            self.assertIn('Status 409', row['_reason'])
            self.assertIsNone(row['value'])
            self.assertIsNone(detail['Inflation'])
            record = dict(validation=row['_validation'], reason=row['_reason'], score=None, observation={})
            data = dict(completed_at=checked.isoformat(), currencies={'CAD': {'Inflation': record}})
            with patch.object(live, 'load', return_value=data), patch.object(live, 'now_utc', return_value=checked):
                rendered = live.render_status(MagicMock())
            cad = next(item for item in rendered if item['Währung'] == 'CAD')
            self.assertEqual(cad['Zum Vorjahr'], '—')
            self.assertIn('Status 409', cad['Status'])
            self.assertIn('Status 409', live.details('CAD', checked, data)['_blocking_reasons']['Inflation'])

    def test_statcan_lock_message_never_relaxes_private_metadata_filter(self):
        label = 'Statistics Canada meldet die Inflationstabelle als vorübergehend gesperrt (HTTP 409)'
        self.assertIsNone(live._public_reason(label))
        old = dict(validation='SOURCE_UNAVAILABLE', reason=label, score=None, observation={})
        valid, reason = live.eligible(old, NOW, 'Inflation', 'CAD')
        self.assertFalse(valid)
        self.assertIn('Status 409', reason)
        self.assertEqual(live._public_reason(reason), reason)
        for currency, factor, state, reason in (
                ('CAD', 'Inflation', 'SOURCE_UNAVAILABLE', label + ' private detail'),
                ('CAD', 'Inflation', 'FAILED', label),
                ('CAD', 'GDP', 'SOURCE_UNAVAILABLE', label),
                ('USD', 'Inflation', 'SOURCE_UNAVAILABLE', label)):
            with self.subTest(currency=currency, factor=factor, state=state):
                record = dict(validation=state, reason=reason, score=None, observation={})
                self.assertEqual(live.eligible(record, NOW, factor, currency),
                                 (False, 'Daten fehlen oder Quellenprüfung offen'))

    def test_nz_release_date_and_source_reach_collector_observation(self):
        import pandas as pd
        from test_core_regressions import load_core
        checked = datetime(2026, 9, 24, 22, tzinfo=timezone.utc)

        class Clock(datetime):
            @classmethod
            def now(cls, tz=None):
                return checked.astimezone(tz) if tz else checked.replace(tzinfo=None)

        source_url = 'https://www.stats.govt.nz/information-releases/consumers-price-index-june-2026-quarter/'
        frame = pd.DataFrame([{
            'date': pd.Timestamp('2026-06-30'), 'value': 4.1,
            'next_due_at': '2026-10-21T11:00:00+00:00',
            'next_due_precision': 'date_only_start_of_NZ_day',
            'source_url': source_url,
            'source_title': 'Consumers price index: June 2026 quarter',
            'is_pit_limited': True,
        }])
        core = load_core()
        core.update(datetime=Clock,
                    get_cpi_yoy_details=lambda *args: (4.1, '2026-06-30', 'CPI_YOY', 'Stats NZ', 'CPIQ.SE9A', '🟡 AGING'),
                    get_statsnz_cpi_data=Mock(return_value=(frame, checked, True)),
                    get_ons_cpi_data=Mock(), get_statcan_cpi_data=Mock())
        with patch.dict(os.environ, {'FX_COLLECTOR': '1'}):
            result = core['compute_currency_details']('NZD', checked.date().isoformat(),
                                                      include_context=False, factors_to_refresh=('Inflation',))
        observation = result['_observations']['Inflation']
        self.assertEqual(observation['next_due_at'], '2026-10-21T11:00:00+00:00')
        self.assertEqual(observation['next_due_precision'], 'date_only_start_of_NZ_day')
        self.assertEqual(observation['source_url'], source_url)
        self.assertEqual(observation['source_title'], 'Consumers price index: June 2026 quarter')

    def test_ons_update_date_is_not_reported_as_gbp_cpi_publication_time(self):
        import pandas as pd
        from test_core_regressions import load_core

        frame = pd.DataFrame([{
            'date': pd.Timestamp('2026-08-01'), 'value': 3.1,
            # ONS updateDate can precede the official 07:00 local bulletin.
            'release_date': pd.Timestamp('2026-09-15 23:00:00'),
            'is_pit_limited': False,
        }])
        core = load_core()
        core.update(get_cpi_yoy_details=lambda *args: (
            3.1, '2026-08-01', 'CPI_YOY', 'ONS', 'D7G7', 'FRESH'),
            get_ons_cpi_data=Mock(return_value=(frame, datetime(2026, 9, 16), True)),
            get_statsnz_cpi_data=Mock(), get_statcan_cpi_data=Mock())
        with patch.dict(os.environ, {'FX_COLLECTOR': '1'}):
            result = core['compute_currency_details']('GBP', '2026-09-27',
                include_context=False, factors_to_refresh=('Inflation',))
        observation = result['_observations']['Inflation']
        self.assertEqual(observation['value'], 3.1)
        self.assertNotIn('published_at', observation)
        self.assertIn('updateDate', observation['publication_basis'])


class ReleaseAwareCollectionTests(unittest.TestCase):
    def setUp(self):
        from test_core_regressions import load_core
        from types import SimpleNamespace
        self.now = datetime(2026, 9, 8, 12, tzinfo=timezone.utc)
        now = self.now
        class Clock(datetime):
            @classmethod
            def now(cls, tz=None):
                return now.astimezone(tz) if tz else now.replace(tzinfo=None)
        self.core = load_core()
        self.core['datetime'] = Clock
        self.macro = Mock(return_value={'value': 3.0, 'date': '2026-06-30',
            'source': 'Cabinet Office ESRI', 'frequency': 'quarterly', 'freshness': 'FRESH'})
        self.core['get_macro_observation_details'] = self.macro
        self.other = {}
        for name in ('get_verified_policy_rate', 'get_genuine_2y_yield_historical',
                     'get_cpi_yoy_details', 'get_all_pmi_data', 'get_bci_value'):
            self.other[name] = Mock(side_effect=AssertionError('Unselected provider called: ' + name))
            self.core[name] = self.other[name]
        self.compute = Mock(wraps=self.core['compute_currency_details'])
        self.app = SimpleNamespace(compute_currency_details=self.compute, FRED_KEY=None,
                                   requests=Mock())

    def record(self, factor='GDP'):
        return live.build_record(factor, 20,
            {'value': 3.0, 'date': '2026-06-30' if factor == 'GDP' else '2026-07-31',
             'source': 'Cabinet Office ESRI', 'frequency': 'quarterly' if factor == 'GDP' else 'monthly',
             'next_due_at': (self.now + timedelta(days=1)).isoformat()}, 'FRESH',
            (self.now - timedelta(minutes=30)).isoformat())

    def collect_records(self, records, now=None):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / 'live.json'
            live.save({'model_version': live.MODEL, 'currencies': {'JPY': records}}, path)
            with patch.object(live, 'CURRENCIES', ('JPY',)), \
                 patch.object(live, 'FACTORS', {factor: live.FACTORS[factor] for factor in records}), \
                 patch.object(live, 'now_utc', return_value=now or self.now):
                live.collect(self.app, path)
            result = live.load(path)['currencies']['JPY']
        self.app.requests.get.assert_not_called()
        return result

    def test_known_future_release_reuses_complete_record_without_calling_app(self):
        previous = self.record()
        previous['last_attempt_at'] = (self.now - timedelta(minutes=15)).isoformat()
        previous['last_error'] = 'SOURCE_UNAVAILABLE'
        result = self.collect_records({'GDP': previous})
        self.assertEqual(result['GDP'], previous)
        self.compute.assert_not_called()
        self.macro.assert_not_called()

    def test_mixed_plan_calls_only_due_factor_and_preserves_other_record(self):
        gdp, labour = self.record(), self.record('Arbeitsmarkt')
        labour['observation']['needs_hourly_check'] = True
        result = self.collect_records({'GDP': gdp, 'Arbeitsmarkt': labour})
        self.compute.assert_called_once_with('JPY', include_context=False, factors_to_refresh=('Arbeitsmarkt',))
        self.macro.assert_called_once_with('JPY', 'Arbeitsmarkt', '2026-09-08')
        self.assertEqual(result['GDP'], gdp)
        for provider in self.other.values():
            provider.assert_not_called()

    def test_at_release_deadline_or_hourly_check_required_the_factor_is_requested(self):
        for kind in ('due', 'hourly', 'unknown', 'expired'):
            with self.subTest(kind=kind):
                self.compute.reset_mock(); self.macro.reset_mock()
                previous = self.record()
                if kind == 'due': previous['next_due_at'] = self.now.isoformat()
                elif kind == 'hourly': previous['observation']['needs_hourly_check'] = True
                elif kind == 'unknown': previous['next_due_at'] = None
                else: previous['expires_at'] = self.now.isoformat()
                self.collect_records({'GDP': previous})
                self.compute.assert_called_once_with('JPY', include_context=False, factors_to_refresh=('GDP',))
                self.macro.assert_called_once_with('JPY', 'GDP', '2026-09-08')

    def test_known_source_conflict_or_new_release_never_skips_refresh(self):
        import source_contracts
        previous = self.record()
        conflict = {('JPY', 'GDP', '2026-06'): {'confirmed_at': self.now.isoformat(), 'reason': 'Conflicting official value'}}
        with patch.dict(source_contracts.KNOWN_SOURCE_CONFLICTS, conflict):
            row = self.collect_records({'GDP': previous})['GDP']
            self.assertFalse(live.eligible(row, self.now, factor='GDP', currency='JPY')[0])
        self.compute.assert_called_once()
        self.compute.reset_mock(); self.macro.reset_mock()
        release = {('JPY', 'GDP'): {'confirmed_at': self.now.isoformat(), 'period_start': '2026-07-01', 'label': '2026-Q3'}}
        with patch.dict(source_contracts.KNOWN_RELEASES, release):
            self.collect_records({'GDP': previous})
        self.compute.assert_called_once()

    def test_empty_selection_performs_no_core_or_context_provider_calls(self):
        self.core['compute_currency_details']('JPY', include_context=False, factors_to_refresh=())
        self.macro.assert_not_called()
        for provider in self.other.values():
            provider.assert_not_called()


class DirectMacroCollectorIntegrationTests(unittest.TestCase):
    """Actual app routing/scoring -> collector -> persisted read, offline adapters."""
    def setUp(self):
        import ast
        from test_core_regressions import load_core
        from types import SimpleNamespace
        self.now = datetime(2026, 9, 8, 12, tzinfo=timezone.utc)
        now = self.now
        class Clock(datetime):
            @classmethod
            def now(cls, tz=None):
                return now.astimezone(tz) if tz else now.replace(tzinfo=None)
        self.core = load_core()
        # load_core stubs this function for score unit tests; restore the real
        # route so these tests exercise error metadata passing end to end.
        tree = ast.parse(Path(__file__).with_name('app.py').read_text())
        route = next(n for n in tree.body if isinstance(n, ast.FunctionDef)
                     and n.name == 'get_macro_observation_details')
        exec(compile(ast.Module(body=[route], type_ignores=[]), '<macro-route>', 'exec'), self.core)
        self.macro_route = self.core['get_macro_observation_details']
        self.transport = Mock(exceptions=requests.exceptions)
        self.transport.get.side_effect = AssertionError('Direct macro route must not request FRED metadata')
        self.core.update(datetime=Clock, requests=self.transport)
        self.app = SimpleNamespace(FRED_KEY='test-only', requests=self.transport,
            compute_currency_details=self.core['compute_currency_details'])

    def collect_case(self, currency, factor, failure=None):
        # Exercise only the requested macro factor; compute_currency_details
        # also visits other factors, whose independent adapters are out of scope.
        self.core['get_macro_observation_details'] = lambda curr, category, target_date=None: (
            self.macro_route(curr, category, target_date) if category == factor
            else {'value': None, 'date': None, 'source': 'UNAVAILABLE', 'freshness': 'UNAVAILABLE'})
        fred = Mock(side_effect=AssertionError('Direct route must not fall back to FRED'))
        self.core['get_fred_data'] = fred
        previous_observation = {'value': 3.0, 'date': '2026-06-30' if factor == 'GDP' else '2026-08-31' if currency == 'CAD' else '2026-07-31',
            'frequency': 'quarterly' if factor == 'GDP' else 'monthly',
            'source': {'AUD': 'ABS', 'JPY': 'Cabinet Office ESRI' if factor == 'GDP' else 'Statistics Bureau of Japan',
                       'NZD': 'Stats NZ GDP expenditure', 'CAD': 'Statistics Canada', 'CHF': 'Eurostat', 'USD': 'BEA'}[currency],
            'series_id': 'official-direct', 'next_due_at': (self.now + timedelta(days=1)).isoformat(),
            # This test exercises an attempted refresh, independently of scheduling.
            'needs_hourly_check': True}
        previous = live.build_record(factor, 10, previous_observation, 'FRESH',
                                     (self.now - timedelta(minutes=30)).isoformat())
        def response(*args, **kwargs):
            if failure:
                raise failure
            observation = dict(previous_observation)
            observation['checked_at'] = self.now.isoformat()
            return observation
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / 'live.json'
            live.save({'model_version': live.MODEL, 'currencies': {currency: {factor: previous}}}, path)
            with patch('official_macro.fetch_abs_observation', side_effect=response), \
                 patch('official_quarterly_labour.fetch_japan_labour', side_effect=response) as japan_labour, \
                 patch('official_macro.fetch_japan_gdp', side_effect=response) as japan_gdp, \
                 patch('official_macro.fetch_statcan_labour', side_effect=response) as statcan, \
                 patch('official_macro.fetch_statcan_gdp', side_effect=response) as statcan_gdp, \
                 patch('official_macro.fetch_bea_gdp', side_effect=response) as bea, \
                 patch('official_macro.fetch_nz_gdp', side_effect=response) as nz_gdp, \
                 patch('official_macro.fetch_eurostat_observation', side_effect=response) as eurostat, \
                 patch.object(live, 'now_utc', return_value=self.now), \
                 patch.object(live, 'CURRENCIES', (currency,)), \
                 patch.object(live, 'FACTORS', {factor: live.FACTORS[factor]}):
                live.collect(self.app, path)
                if currency == 'JPY':
                    if factor == 'GDP':
                        japan_gdp.assert_called_once_with(session=self.transport)
                        japan_labour.assert_not_called()
                    else:
                        japan_labour.assert_called_once_with(session=self.transport)
                        japan_gdp.assert_not_called()
                elif currency == 'CAD':
                    (statcan_gdp if factor == 'GDP' else statcan).assert_called_once_with(session=self.transport)
                    (statcan if factor == 'GDP' else statcan_gdp).assert_not_called()
                    eurostat.assert_not_called()
                elif currency == 'NZD':
                    nz_gdp.assert_called_once_with(session=self.transport)
                    eurostat.assert_not_called()
                elif currency == 'USD':
                    bea.assert_called_once_with(session=self.transport)
                    eurostat.assert_not_called()
                elif currency == 'CHF':
                    eurostat.assert_called_once_with('GDP', geo='CH', session=self.transport)
                    statcan.assert_not_called()
            result = live.load(path)['currencies'][currency][factor]
        self.transport.get.assert_not_called()
        fred.assert_not_called()
        return previous, result

    def test_parser_conflict_revokes_previous_valid_direct_observation(self):
        for currency, factor in (('AUD', 'GDP'), ('AUD', 'Arbeitsmarkt'), ('JPY', 'Arbeitsmarkt'),
                                 ('NZD', 'GDP'), ('CAD', 'Arbeitsmarkt'), ('CAD', 'GDP'), ('USD', 'GDP'), ('CHF', 'GDP'), ('JPY', 'GDP')):
            with self.subTest(currency=currency, factor=factor):
                previous, row = self.collect_case(currency, factor, ValueError('source contract conflict'))
                self.assertEqual(row['validation'], 'UNVERIFIED')
                self.assertIsNone(row['score'])
                self.assertNotIn('last_error', row)
                self.assertFalse(live.eligible(row, self.now, factor=factor, currency=currency)[0])
                self.assertNotIn('_validation', row['observation'])

    def test_transport_outage_preserves_only_original_release_and_age_limits(self):
        for currency, factor in (('AUD', 'GDP'), ('AUD', 'Arbeitsmarkt'), ('JPY', 'Arbeitsmarkt'),
                                 ('NZD', 'GDP'), ('CAD', 'Arbeitsmarkt'), ('CAD', 'GDP'), ('USD', 'GDP'), ('CHF', 'GDP'), ('JPY', 'GDP')):
            with self.subTest(currency=currency, factor=factor):
                previous, row = self.collect_case(currency, factor, requests.exceptions.Timeout('offline'))
                for field in ('score', 'checked_at', 'expires_at', 'next_due_at'):
                    self.assertEqual(row[field], previous[field])
                self.assertEqual(row['last_error'], 'SOURCE_UNAVAILABLE')
                self.assertTrue(live.eligible(row, self.now, factor=factor, currency=currency)[0])
                expiry = self.now + timedelta(minutes=30)
                self.assertFalse(live.eligible(row, expiry, factor=factor, currency=currency)[0])

    def test_successful_direct_observation_is_validated_without_fred_metadata(self):
        for currency, factor in (('AUD', 'GDP'), ('AUD', 'Arbeitsmarkt'), ('JPY', 'Arbeitsmarkt'),
                                 ('NZD', 'GDP'), ('CAD', 'Arbeitsmarkt'), ('CAD', 'GDP'), ('USD', 'GDP'), ('CHF', 'GDP'), ('JPY', 'GDP')):
            with self.subTest(currency=currency, factor=factor):
                previous, row = self.collect_case(currency, factor)
                self.assertEqual(row['validation'], 'VALID')
                self.assertEqual(row['checked_at'], self.now.isoformat())
                self.assertNotEqual(row['score'], previous['score'])
                self.assertTrue(live.eligible(row, self.now, factor=factor, currency=currency)[0])
                self.assertNotIn('last_error', row)


class EurostatStatusCollectorIntegrationTests(unittest.TestCase):
    """Real Eurostat HTTP/parser -> app/score -> persisted record and reader."""
    def collect_case(self, currency, factor, status=None, outage=False):
        import ast
        from types import SimpleNamespace
        from test_core_regressions import load_core
        from test_official_macro import fixture
        from official_macro import parse_eurostat_observation
        now = datetime(2026, 9, 8, 12, tzinfo=timezone.utc)
        class Clock(datetime):
            @classmethod
            def now(cls, tz=None):
                return now.astimezone(tz) if tz else now.replace(tzinfo=None)
        data = fixture(factor)
        geo = 'CH' if currency == 'CHF' else 'EA21'
        if geo == 'CH':
            data['dimension']['geo']['category']['index'] = {'CH': 0}
            data['extension']['annotation'] = [{'type': 'SOURCE_INSTITUTIONS', 'text': 'Eurostat'}]
        previous_observation = parse_eurostat_observation(data, factor, now=now, geo=geo)
        previous_observation['needs_hourly_check'] = True
        previous = live.build_record(factor, 10.0, previous_observation, 'FRESH',
                                     (now - timedelta(minutes=30)).isoformat())
        self.assertTrue(live.eligible(previous, now, factor=factor, currency=currency)[0])
        if status is not None: data['status'] = status
        core = load_core()
        tree = ast.parse(Path(__file__).with_name('app.py').read_text())
        route = next(n for n in tree.body if isinstance(n, ast.FunctionDef)
                     and n.name == 'get_macro_observation_details')
        route.decorator_list = []
        exec(compile(ast.Module(body=[route], type_ignores=[]), '<eurostat-route>', 'exec'), core)
        transport = Mock(exceptions=requests.exceptions)
        transport.get.return_value.json.return_value = data
        if outage: transport.get.side_effect = requests.exceptions.Timeout('offline')
        fred = Mock(side_effect=AssertionError('Eurostat must not fall back to FRED'))
        core.update(datetime=Clock, requests=transport, get_fred_data=fred)
        app = SimpleNamespace(FRED_KEY=None, requests=transport,
                              compute_currency_details=core['compute_currency_details'])
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / 'live.json'
            live.save({'model_version': live.MODEL,
                       'currencies': {currency: {factor: previous}}}, path)
            with patch('official_macro.datetime', Clock), \
                 patch.object(live, 'now_utc', return_value=now), \
                 patch.object(live, 'CURRENCIES', (currency,)), \
                 patch.object(live, 'FACTORS', {factor: live.FACTORS[factor]}):
                live.collect(app, path)
                batch = live.load(path)
        transport.get.assert_called_once()
        self.assertEqual(transport.get.call_args.kwargs['params']['geo'], geo)
        fred.assert_not_called()
        self.assertTrue(batch['completed_at'])
        return previous, batch['currencies'][currency][factor], now

    def test_valid_official_flags_remain_eligible_and_persist_exactly(self):
        for currency, factor in (('EUR', 'Arbeitsmarkt'), ('EUR', 'GDP'), ('CHF', 'GDP')):
            for status in ('ep', ['bp'], {'1': 'ip'}):
                with self.subTest(currency=currency, factor=factor, status=status):
                    previous, row, now = self.collect_case(currency, factor, status)
                    expected = status if isinstance(status, str) else status[0] if isinstance(status, list) else status['1']
                    self.assertEqual(row['validation'], 'VALID')
                    self.assertIsNotNone(row['score'])
                    self.assertEqual(row['observation']['provider_status'], expected)
                    self.assertIsNone(row['published_at'])
                    self.assertTrue(live.eligible(row, now, factor=factor, currency=currency)[0])

    def test_invalid_status_contract_revokes_previous_valid_record(self):
        for currency, factor in (('EUR', 'Arbeitsmarkt'), ('EUR', 'GDP'), ('CHF', 'GDP')):
            for status in ({'0': 'unknown'}, {'1': 42}, {'1': {'flag': 'p'}},
                           {'1': 'f'}, {'1': 'm'}, {'1': 'C'}, {'999': 'p'}, ['p'] * 4):
                with self.subTest(currency=currency, factor=factor, status=status):
                    previous, row, now = self.collect_case(currency, factor, status)
                    self.assertEqual(row['validation'], 'UNVERIFIED')
                    self.assertIsNone(row['score'])
                    self.assertIsNone(row['observation']['value'])
                    self.assertNotIn('last_error', row)
                    self.assertFalse(live.eligible(row, now, factor=factor, currency=currency)[0])

    def test_transport_outage_retains_only_prior_hourly_window(self):
        for currency, factor in (('EUR', 'Arbeitsmarkt'), ('EUR', 'GDP'), ('CHF', 'GDP')):
            previous, row, now = self.collect_case(currency, factor, outage=True)
            for field in ('score', 'observation', 'checked_at', 'expires_at', 'next_due_at'):
                self.assertEqual(row[field], previous[field])
            self.assertEqual(row['last_error'], 'SOURCE_UNAVAILABLE')
            self.assertTrue(live.eligible(row, now, factor=factor, currency=currency)[0])
            self.assertFalse(live.eligible(row, now + timedelta(minutes=30), factor=factor, currency=currency)[0])


class AbsCpiUnitCollectorIntegrationTests(unittest.TestCase):
    """Actual ABS parser, app routes and writer; no prevalidated source mock."""
    def collect_case(self, invalid=False):
        import ast
        from types import SimpleNamespace
        from test_core_regressions import load_core
        from test_official_inflation import abs_data, abs_release_index
        now = datetime(2026, 9, 27, 12, tzinfo=timezone.utc)
        class Clock(datetime):
            @classmethod
            def now(cls, tz=None):
                return now.astimezone(tz) if tz else now.replace(tzinfo=None)
        core = load_core()
        tree = ast.parse(Path(__file__).with_name('app.py').read_text())
        routes = [node for node in tree.body if isinstance(node, ast.FunctionDef)
                  and node.name in {'get_current_official_cpi', 'get_cpi_yoy_details'}]
        for route in routes: route.decorator_list = []
        exec(compile(ast.Module(body=routes, type_ignores=[]), '<abs-cpi-routes>', 'exec'), core)
        data = abs_data()
        if invalid:
            data['structure']['attributes']['observation'] = [
                {'id': 'UNIT_MULT', 'values': [{'id': '3'}]}]
            data['dataSets'][0]['series']['0:0:0:0:0']['observations']['0'] = [3.5, 0]
        api = Mock(); api.json.return_value = data
        calendar = Mock(); calendar.text = abs_release_index()
        transport = Mock(exceptions=requests.exceptions)
        transport.get.side_effect = [api, calendar]
        core.update(datetime=Clock, requests=transport, ESTAT_APP_ID=None)
        app = SimpleNamespace(FRED_KEY=None, requests=transport,
                              compute_currency_details=core['compute_currency_details'])
        previous = live.build_record('Inflation', 10.0, {
            'value': 2.2, 'date': '2026-07-31', 'reference_period': '2026-07',
            'source': 'Australian Bureau of Statistics', 'series_id': 'CPI/3.10001.10.50.M',
            'frequency': 'monthly', 'unit': 'annual percent change',
            'seasonal_adjustment': 'NSA', 'needs_hourly_check': True,
        }, 'FRESH', (now - timedelta(minutes=30)).isoformat())
        self.assertTrue(live.eligible(previous, now, factor='Inflation', currency='AUD')[0])
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / 'live.json'
            live.save({'model_version': live.MODEL,
                       'currencies': {'AUD': {'Inflation': previous}}}, path)
            with patch('official_inflation.datetime', Clock), \
                 patch.object(live, 'now_utc', return_value=now), \
                 patch.object(live, 'CURRENCIES', ('AUD',)), \
                 patch.object(live, 'FACTORS', {'Inflation': live.FACTORS['Inflation']}):
                live.collect(app, path)
                batch = live.load(path)
        self.assertEqual(transport.get.call_count, 1 if invalid else 2)
        self.assertTrue(batch['completed_at'])
        return batch['currencies']['AUD']['Inflation'], now

    def test_unscaled_abs_answer_remains_eligible_through_real_collector(self):
        row, now = self.collect_case()
        self.assertEqual(row['validation'], 'VALID')
        self.assertEqual(row['observation']['value'], 3.5)
        self.assertEqual(row['score'], 75.0)
        self.assertEqual(row['next_due_at'], '2026-09-30T01:30:00+00:00')
        self.assertTrue(live.eligible(row, now, factor='Inflation', currency='AUD')[0])

    def test_abs_multiplier_answer_revokes_previous_valid_collector_record(self):
        row, now = self.collect_case(invalid=True)
        self.assertEqual(row['validation'], 'UNVERIFIED')
        self.assertIsNone(row['score'])
        self.assertIsNone(row['observation']['value'])
        self.assertNotIn('last_error', row)
        self.assertFalse(live.eligible(row, now, factor='Inflation', currency='AUD')[0])


class JapanCpiReleaseCollectorIntegrationTests(unittest.TestCase):
    """Synthetic API fixtures through real parsers, app and persisted gate."""
    def collect_case(self, case='valid', now=None):
        import ast
        from types import SimpleNamespace
        from test_core_regressions import load_core
        from test_official_inflation import estat, japan_release, japan_calendar
        now = now or datetime(2026, 9, 7, 12, tzinfo=timezone.utc)
        class Clock(datetime):
            @classmethod
            def now(cls, tz=None):
                return now.astimezone(tz) if tz else now.replace(tzinfo=None)
        core = load_core()
        tree = ast.parse(Path(__file__).with_name('app.py').read_text())
        routes = [node for node in tree.body if isinstance(node, ast.FunctionDef)
                  and node.name in {'get_current_official_cpi', 'get_cpi_yoy_details'}]
        for route in routes: route.decorator_list = []
        exec(compile(ast.Module(body=routes, type_ignores=[]), '<japan-cpi-routes>', 'exec'), core)
        payload = estat()
        data = payload['GET_STATS_DATA']['STATISTICAL_DATA']
        if case == 'duplicate':
            data['DATA_INF']['VALUE'].append(copy.deepcopy(data['DATA_INF']['VALUE'][0]))
        if case == 'missing':
            data['DATA_INF']['VALUE'][0]['$'] = '***'
        if case == 'unpublished_placeholder':
            data['CLASS_INF']['CLASS_OBJ'][-1]['CLASS'] = [
                {'@code': '2026000707'}, {'@code': '2026000808'}]
            data['DATA_INF']['VALUE'].append({**data['DATA_INF']['VALUE'][0],
                                             '@time': '2026000808', '$': '***'})
        if case == 'lag':
            data['DATA_INF']['VALUE'][0]['@time'] = '2026000606'
            data['CLASS_INF']['CLASS_OBJ'][-1]['CLASS']['@code'] = '2026000606'
        if case == 'zero': data['DATA_INF']['VALUE'][0]['$'] = '0.0'
        if case == 'negative': data['DATA_INF']['VALUE'][0]['$'] = '-0.4'
        api = Mock(); api.json.return_value = payload
        release = Mock(); release.text = japan_release()
        if case == 'conflict': release.text = japan_release(value='9.9')
        if case == 'future': release.text = japan_release(date='2026年9月18日')
        if case == 'zero': release.text = japan_release(value='0.0', direction='横ばい')
        if case == 'negative': release.text = japan_release(value='0.4', direction='下落')
        release.content = release.text.encode('utf-8')
        calendar = Mock(); calendar.text = japan_calendar(future=case != 'unknown_next')
        if case == 'bad_calendar': calendar.text = '<html>changed</html>'
        responses = [api, release, calendar]
        phase = {'api_timeout': 0, 'release_timeout': 1, 'calendar_timeout': 2,
                 'release_forbidden': 1}.get(case)
        if phase is not None:
            if case == 'release_forbidden':
                response = requests.Response(); response.status_code = 403
                error = requests.HTTPError('must-not-export-private-body', response=response)
            else: error = requests.Timeout('must-not-export-private-body')
            responses[phase].raise_for_status.side_effect = error
        transport = Mock(exceptions=requests.exceptions)
        transport.get.side_effect = responses
        core.update(datetime=Clock, requests=transport, ESTAT_APP_ID='fixture-only')
        app = SimpleNamespace(FRED_KEY=None, requests=transport,
                              compute_currency_details=core['compute_currency_details'])
        previous = live.build_record('Inflation', -10.0, {
            'value': 1.8, 'date': '2026-07-01', 'reference_period': '2026-07',
            'source': 'Statistics Japan e-Stat', 'series_id': '0004052037',
            'frequency': 'monthly', 'unit': 'annual percent change',
            'seasonal_adjustment': 'NSA', 'needs_hourly_check': True,
        }, 'FRESH', (now - timedelta(minutes=30)).isoformat())
        self.assertTrue(live.eligible(previous, now, factor='Inflation', currency='JPY')[0])
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / 'live.json'
            live.save({'model_version': live.MODEL,
                       'currencies': {'JPY': {'Inflation': previous}}}, path)
            with patch('official_inflation.datetime', Clock), \
                 patch.object(live, 'now_utc', return_value=now), \
                 patch.object(live, 'CURRENCIES', ('JPY',)), \
                 patch.object(live, 'FACTORS', {'Inflation': live.FACTORS['Inflation']}):
                live.collect(app, path)
                batch = live.load(path)
        self.assertTrue(batch['completed_at'])
        expected_calls = 1 if case in ('duplicate', 'missing', 'api_timeout') else 2 if case in ('future', 'release_timeout', 'release_forbidden') else 3
        self.assertEqual(transport.get.call_count, expected_calls)
        self.assertEqual(transport.get.call_args_list[0].kwargs['params']['statsDataId'], '0004052037')
        return previous, batch['currencies']['JPY']['Inflation'], now

    def test_verified_national_rate_reuses_one_api_check_and_has_scheduled_deadline(self):
        _, row, now = self.collect_case()
        self.assertEqual(row['validation'], 'VALID')
        self.assertAlmostEqual(row['score'], -5.0)
        self.assertEqual(row['observation']['value'], 1.9)
        self.assertEqual(row['observation']['release_date_known'], '2026-08-21')
        self.assertIsNone(row['published_at'])
        self.assertEqual(row['next_due_at'], '2026-09-17T23:30:00+00:00')
        self.assertEqual(row['observation']['next_due_precision'], 'official_scheduled_time')
        self.assertTrue(live.eligible(row, now, factor='Inflation', currency='JPY')[0])
        self.assertFalse(live.eligible(row, datetime(2026, 9, 17, 23, 30, tzinfo=timezone.utc),
                                       factor='Inflation', currency='JPY')[0])

    def test_invalid_or_conflicting_source_revokes_prior_valid_score(self):
        for case in ('duplicate', 'missing', 'lag', 'conflict', 'future', 'bad_calendar', 'release_forbidden'):
            with self.subTest(case=case):
                _, row, now = self.collect_case(case)
                self.assertEqual(row['validation'], 'UNVERIFIED')
                self.assertIsNone(row['score'])
                self.assertNotIn('last_error', row)
                self.assertFalse(live.eligible(row, now, factor='Inflation', currency='JPY')[0])
                self.assertNotIn('must-not-export-private-body', str(row))

    def test_due_new_release_revokes_prior_score(self):
        _, row, now = self.collect_case(now=datetime(2026, 9, 18, 0, tzinfo=timezone.utc))
        self.assertEqual(row['validation'], 'UNVERIFIED')
        self.assertIsNone(row['score'])
        self.assertFalse(live.eligible(row, now, factor='Inflation', currency='JPY')[0])

    def test_temporary_outages_keep_original_hourly_window_without_refreshing(self):
        for case in ('api_timeout', 'release_timeout', 'calendar_timeout'):
            with self.subTest(case=case):
                previous, row, now = self.collect_case(case)
                for field in ('score', 'observation', 'checked_at', 'expires_at', 'next_due_at'):
                    self.assertEqual(row[field], previous[field])
                self.assertEqual(row['last_error'], 'SOURCE_UNAVAILABLE')
                self.assertTrue(live.eligible(row, now, factor='Inflation', currency='JPY')[0])
                self.assertFalse(live.eligible(row, now + timedelta(minutes=30),
                                               factor='Inflation', currency='JPY')[0])

    def test_unknown_future_calendar_requires_hourly_check(self):
        _, row, now = self.collect_case('unknown_next')
        self.assertTrue(row['observation']['needs_hourly_check'])
        self.assertTrue(live.eligible(row, now, factor='Inflation', currency='JPY')[0])
        self.assertFalse(live.eligible(row, now + timedelta(hours=1),
                                       factor='Inflation', currency='JPY')[0])

    def test_unpublished_api_placeholder_keeps_only_confirmed_national_period(self):
        _, row, now = self.collect_case('unpublished_placeholder')
        self.assertEqual(row['validation'], 'VALID')
        self.assertEqual(row['observation']['reference_period'], '2026-07')
        self.assertEqual(row['observation']['value'], 1.9)
        self.assertTrue(live.eligible(row, now, factor='Inflation', currency='JPY')[0])
        self.assertFalse(live.eligible(row, datetime(2026, 9, 17, 23, 30, tzinfo=timezone.utc),
                                       factor='Inflation', currency='JPY')[0])

    def test_zero_and_negative_headline_rates_are_real_observations(self):
        for case, value in (('zero', 0.0), ('negative', -0.4)):
            with self.subTest(case=case):
                _, row, now = self.collect_case(case)
                self.assertEqual(row['observation']['value'], value)
                self.assertEqual(row['validation'], 'VALID')
                self.assertTrue(live.eligible(row, now, factor='Inflation', currency='JPY')[0])


class JapanLabourContractCollectorIntegrationTests(unittest.TestCase):
    """Real workbook/metadata parsers and persisted gate, synthetic adapters."""
    def collect_case(self, case='valid'):
        import ast
        from types import SimpleNamespace
        from test_core_regressions import load_core
        from test_official_quarterly_labour import JapanLabourTests
        fixture = JapanLabourTests()
        now = fixture.CURRENT_NOW
        class Clock(datetime):
            @classmethod
            def now(cls, tz=None):
                return now.astimezone(tz) if tz else now.replace(tzinfo=None)
        def mutate(sheet):
            sheet.cell(18, 20, 2.5)
            if case == 'sa_conflict': sheet.cell(5, 5).value = 'Not Seasonally adjusted series: Original series'
            if case == 'second_header': sheet.cell(5, 14).value = 'Original series'
            if case == 'wrong_table': sheet.cell(2, 5).value = sheet.cell(2, 5).value.replace('1 a-1 ', '1 a-10 ')
            if case in ('unknown_duplicate', 'unknown_future', 'malformed_numeric'):
                sheet.cell(24, 1, 2027 if case == 'unknown_future' else 2026)
                sheet.cell(24, 2, '1月*' if case == 'unknown_future' else '8月*')
                sheet.cell(24, 20, '9.9*' if case == 'malformed_numeric' else 9.9)
        metadata = Mock(); metadata.text = fixture.metadata()
        calendar = Mock(); calendar.text = fixture.current_calendar()
        if case == 'calendar_conflict':
            calendar.text = calendar.text.replace('October 30</td>', 'November 5</td>').replace('December 1</td>', 'November 1</td>')
        workbook = Mock(); workbook.content = fixture.book(mutate)
        responses = [metadata, calendar, workbook]
        phase = {'metadata_timeout': 0, 'calendar_timeout': 1, 'workbook_timeout': 2,
                 'workbook_forbidden': 2}.get(case)
        if phase is not None:
            if case == 'workbook_forbidden':
                response = requests.Response(); response.status_code = 403
                error = requests.HTTPError('private-response', response=response)
            else: error = requests.Timeout('private-response')
            responses[phase].raise_for_status.side_effect = error
        transport = Mock(exceptions=requests.exceptions); transport.get.side_effect = responses
        core = load_core()
        tree = ast.parse(Path(__file__).with_name('app.py').read_text())
        route = next(node for node in tree.body if isinstance(node, ast.FunctionDef)
                     and node.name == 'get_macro_observation_details')
        route.decorator_list = []
        exec(compile(ast.Module(body=[route], type_ignores=[]), '<jpy-labour-route>', 'exec'), core)
        core.update(datetime=Clock, requests=transport)
        app = SimpleNamespace(FRED_KEY=None, requests=transport,
                              compute_currency_details=core['compute_currency_details'])
        previous = live.build_record('Arbeitsmarkt', 80.0, {
            'value': 2.6, 'date': '2026-08-31', 'reference_period': '2026-08',
            'source': 'Statistics Bureau of Japan', 'series_id': 'official-direct',
            'frequency': 'monthly', 'seasonal_adjustment': 'SA',
            'needs_hourly_check': True,
        }, 'FRESH', (now - timedelta(minutes=30)).isoformat())
        self.assertTrue(live.eligible(previous, now, factor='Arbeitsmarkt', currency='JPY')[0])
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / 'live.json'
            live.save({'model_version': live.MODEL,
                       'currencies': {'JPY': {'Arbeitsmarkt': previous}}}, path)
            with patch('official_quarterly_labour.datetime', Clock), \
                 patch.object(live, 'now_utc', return_value=now), \
                 patch.object(live, 'CURRENCIES', ('JPY',)), \
                 patch.object(live, 'FACTORS', {'Arbeitsmarkt': live.FACTORS['Arbeitsmarkt']}):
                live.collect(app, path)
                batch = live.load(path)
        self.assertTrue(batch['completed_at'])
        self.assertEqual(transport.get.call_count, 1 if case == 'metadata_timeout' else 2 if case in ('calendar_timeout', 'calendar_conflict') else 3)
        return previous, batch['currencies']['JPY']['Arbeitsmarkt'], now

    def test_valid_national_workbook_remains_eligible_with_same_score_definition(self):
        _, row, now = self.collect_case()
        self.assertEqual(row['validation'], 'VALID')
        self.assertEqual(row['observation']['value'], 2.5)
        self.assertAlmostEqual(row['score'], (5.0 - 2.5) / 3.0 * 100.0)
        self.assertEqual(row['observation']['seasonal_adjustment'], 'SA')
        self.assertEqual(row['next_due_at'], '2026-10-29T15:00:00+00:00')
        self.assertTrue(live.eligible(row, now, factor='Arbeitsmarkt', currency='JPY')[0])

    def test_contract_errors_revoke_the_previous_eligible_record(self):
        for case in ('sa_conflict', 'second_header', 'wrong_table', 'unknown_duplicate',
                     'unknown_future', 'malformed_numeric', 'calendar_conflict', 'workbook_forbidden'):
            with self.subTest(case=case):
                _, row, now = self.collect_case(case)
                self.assertEqual(row['validation'], 'UNVERIFIED')
                self.assertIsNone(row['score'])
                self.assertNotIn('last_error', row)
                self.assertFalse(live.eligible(row, now, factor='Arbeitsmarkt', currency='JPY')[0])
                self.assertNotIn('private-response', str(row))

    def test_temporary_failures_preserve_only_original_freshness_window(self):
        for case in ('metadata_timeout', 'calendar_timeout', 'workbook_timeout'):
            with self.subTest(case=case):
                previous, row, now = self.collect_case(case)
                for field in ('score', 'observation', 'checked_at', 'expires_at', 'next_due_at'):
                    self.assertEqual(row[field], previous[field])
                self.assertEqual(row['last_error'], 'SOURCE_UNAVAILABLE')
                self.assertTrue(live.eligible(row, now, factor='Arbeitsmarkt', currency='JPY')[0])
                self.assertFalse(live.eligible(row, now + timedelta(minutes=30),
                                               factor='Arbeitsmarkt', currency='JPY')[0])


class SwissHicpCollectorIntegrationTests(unittest.TestCase):
    """Real CHF inflation route and record persistence, with isolated adapters."""
    def setUp(self):
        import ast
        from types import SimpleNamespace
        from test_core_regressions import load_core
        self.now = datetime(2026, 9, 8, 12, tzinfo=timezone.utc)
        now = self.now
        class Clock(datetime):
            @classmethod
            def now(cls, tz=None):
                return now.astimezone(tz) if tz else now.replace(tzinfo=None)
        self.core = load_core()
        tree = ast.parse(Path(__file__).with_name('app.py').read_text())
        routes = [node for node in tree.body if isinstance(node, ast.FunctionDef)
                  and node.name in {'get_current_official_cpi', 'get_cpi_yoy_details'}]
        for route in routes:
            route.decorator_list = []
        exec(compile(ast.Module(body=routes, type_ignores=[]), '<swiss-hicp-route>', 'exec'), self.core)
        self.transport = Mock(exceptions=requests.exceptions)
        self.transport.get.side_effect = AssertionError('Direct HICP must not request fallback metadata')
        self.core.update(datetime=Clock, requests=self.transport)
        self.app = SimpleNamespace(FRED_KEY='test-only', requests=self.transport,
            compute_currency_details=self.core['compute_currency_details'])

    def collect_case(self, failure=None):
        observation = {'value': 0.9, 'date': '2026-08-31', 'source': 'BFS',
            'series_id': 'HICP CP00', 'frequency': 'monthly', 'unit': 'annual percent change',
            'seasonal_adjustment': 'NSA', 'reference_period': '2026-08',
            'needs_hourly_check': True}
        previous = live.build_record('Inflation', -55.0, observation, 'FRESH',
            (self.now - timedelta(minutes=30)).isoformat())
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / 'live.json'
            live.save({'model_version': live.MODEL,
                       'currencies': {'CHF': {'Inflation': previous}}}, path)
            with patch('official_hicp.fetch_swiss_hicp', return_value=observation,
                       side_effect=failure) as swiss, \
                 patch('official_hicp.fetch_hicp', side_effect=AssertionError('No Eurostat fallback')) as eurostat, \
                 patch.object(live, 'now_utc', return_value=self.now), \
                 patch.object(live, 'CURRENCIES', ('CHF',)), \
                 patch.object(live, 'FACTORS', {'Inflation': live.FACTORS['Inflation']}):
                live.collect(self.app, path)
                row = live.load(path)['currencies']['CHF']['Inflation']
                self.assertTrue(swiss.called)
                for call in swiss.call_args_list:
                    self.assertEqual(call.kwargs, {'session': self.transport})
                eurostat.assert_not_called()
        self.transport.get.assert_not_called()
        return previous, row

    def test_current_swiss_hicp_routes_to_bfs_without_eurostat_fallback(self):
        previous, row = self.collect_case()
        self.assertEqual(row['validation'], 'VALID')
        self.assertEqual(row['observation']['value'], 0.9)
        self.assertEqual(row['observation']['reference_period'], '2026-08')
        self.assertAlmostEqual(row['score'], -55.0)
        self.assertEqual(row['checked_at'], self.now.isoformat())
        self.assertTrue(live.eligible(row, self.now, factor='Inflation', currency='CHF')[0])

    def test_swiss_hicp_parser_conflict_revokes_previous_valid_record(self):
        previous, row = self.collect_case(ValueError('HICP_SCHEMA_CONFLICT'))
        self.assertEqual(row['validation'], 'UNVERIFIED')
        self.assertIsNone(row['score'])
        self.assertNotIn('last_error', row)
        self.assertFalse(live.eligible(row, self.now, factor='Inflation', currency='CHF')[0])

    def test_swiss_hicp_transport_failure_keeps_original_freshness_deadlines(self):
        previous, row = self.collect_case(requests.exceptions.Timeout('offline'))
        for field in ('score', 'observation', 'checked_at', 'next_due_at', 'expires_at'):
            self.assertEqual(row[field], previous[field])
        self.assertEqual(row['last_error'], 'SOURCE_UNAVAILABLE')
        self.assertTrue(live.eligible(row, self.now, factor='Inflation', currency='CHF')[0])
        self.assertFalse(live.eligible(row, self.now + timedelta(minutes=30),
                                     factor='Inflation', currency='CHF')[0])


class TreasuryCollectorIntegrationTests(unittest.TestCase):
    """Real current-date routing and scoring through the persisted live gate."""
    def setUp(self):
        import ast
        from types import SimpleNamespace
        from test_core_regressions import load_core
        self.now = datetime(2026, 9, 8, 12, tzinfo=timezone.utc)
        now = self.now
        class Clock(datetime):
            @classmethod
            def now(cls, tz=None):
                return now.astimezone(tz) if tz else now.replace(tzinfo=None)
        self.core = load_core()
        tree = ast.parse(Path(__file__).with_name('app.py').read_text())
        route = next(node for node in tree.body if isinstance(node, ast.FunctionDef)
                     and node.name == 'get_genuine_2y_yield_historical')
        exec(compile(ast.Module(body=[route], type_ignores=[]), '<treasury-route>', 'exec'), self.core)
        self.transport = Mock(exceptions=requests.exceptions)
        self.transport.get.side_effect = AssertionError('Treasury must not need FRED metadata')
        self.fred = Mock(side_effect=AssertionError('Current Treasury must not fall back to FRED'))
        policy = lambda curr: {'rate': 4.0, 'verification_status': 'VERIFIED',
                               'verification_timestamp': now.isoformat()}
        self.core.update(datetime=Clock, requests=self.transport,
                         get_verified_policy_rate=policy, get_fred_data_historical=self.fred)
        self.app = SimpleNamespace(FRED_KEY='test-only', requests=self.transport,
            get_verified_policy_rate=policy, policy_rate_is_usable=self.core['policy_rate_is_usable'], compute_currency_details=self.core['compute_currency_details'])

    def collect_case(self, failure=None, previous=None, observation=None):
        previous = previous or live.build_record('Geldpolitik', 100 / 3,
            treasury_fixture('2026-09-04', 4.0, 4.0), 'FRESH',
            (self.now - timedelta(minutes=30)).isoformat())
        observation = observation or {'value': 4.37, 'observation_date': '2026-09-04',
                                      'source': 'US Treasury nominal 2Y constant maturity'}
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / 'live.json'
            live.save({'model_version': live.MODEL,
                       'currencies': {'USD': {'Geldpolitik': previous}}}, path)
            with patch('official_yields.fetch_treasury_2y', return_value=observation,
                       side_effect=failure) as treasury, \
                 patch.object(live, 'now_utc', return_value=self.now), \
                 patch.object(live, 'CURRENCIES', ('USD',)), \
                 patch.object(live, 'FACTORS', {'Geldpolitik': live.FACTORS['Geldpolitik']}):
                live.collect(self.app, path)
                row = live.load(path)['currencies']['USD']['Geldpolitik']
                treasury.assert_called_once_with('2026-09-08', client=self.transport)
        self.fred.assert_not_called()
        self.transport.get.assert_not_called()
        return previous, row

    def test_current_treasury_value_routes_scores_and_validates_without_fred(self):
        previous, row = self.collect_case()
        self.assertEqual(row['validation'], 'VALID')
        self.assertEqual(row['observation']['yield_2y'], 4.37)
        self.assertAlmostEqual(row['score'], ((4.0 - 3) / 3 * 100 + (4.37 - 3) / 3 * 100) / 2)
        self.assertEqual(row['observation']['series_id'], 'BC_2YEAR (FRED equivalent DGS2)')
        self.assertIn('home.treasury.gov', row['observation']['source_url'])
        self.assertEqual(row['checked_at'], self.now.isoformat())
        self.assertTrue(live.eligible(row, self.now, factor='Geldpolitik', currency='USD')[0])

    def test_curve_context_survives_projection_without_affecting_score(self):
        quote = {'value': 4.37, 'observation_date': '2026-09-04',
                 'source': 'US Treasury nominal 2Y constant maturity',
                 'yield_5y': 4.11, 'yield_10y': 4.07}
        _, row = self.collect_case(observation=quote)
        obs = row['observation']
        self.assertTrue(live.eligible(row, self.now, 'Geldpolitik', 'USD')[0])
        self.assertEqual(obs['yield_5y_id'], 'BC_5YEAR')
        self.assertEqual(obs['yield_10y_id'], 'BC_10YEAR')
        self.assertEqual(obs['curve_date'], obs['date'])
        self.assertEqual(obs['yield_10y'], 4.07)
        self.assertEqual(obs['yield_5y'], 4.11)
        self.assertAlmostEqual(row['score'], ((4.0 - 3) + (4.37 - 3)) / 3 * 50)
        for changes in (dict(yield_10y=True), dict(yield_10y=-1), dict(yield_10y=31),
                        dict(yield_10y=float('nan')), dict(yield_10y_id='BC_5YEAR'),
                        dict(yield_10y='private'), dict(yield_10y_id='private')):
            projection = live.public_observation(dict(obs, **changes))
            self.assertNotIn('yield_10y', projection)
            self.assertNotIn('yield_10y_id', projection)
            self.assertEqual(projection['yield_5y'], 4.11)
        for changes in (dict(curve_date='2026-09-03'), dict(source='wrong'), dict(unit='bp')):
            self.assertNotIn('curve_date', live.public_observation(dict(obs, **changes)))

    def test_cross_format_curve_conflict_blocks_only_conflicting_tenor(self):
        quote = {'value': 4.37, 'observation_date': '2026-09-04',
                 'source': 'US Treasury nominal 2Y constant maturity',
                 'yield_5y': 4.11, 'yield_10y': 4.07}
        _, previous = self.collect_case(observation=quote)
        quote.update(source=quote['source'] + ' (TextView)', yield_10y=4.21)
        _, row = self.collect_case(observation=quote, previous=previous)
        self.assertEqual(row['score'], previous['score'])
        self.assertEqual(row['observation']['yield_5y'], 4.11)
        self.assertNotIn('yield_10y', row['observation'])

    def test_treasury_conflicts_survive_repeat_restart_and_missing_quote(self):
        for years in ((2,), (5,), (10,), (5, 10), (2, 5, 10)):
            with self.subTest(years=years):
                quote = dict(value=4.37, observation_date='2026-09-04',
                             source='US Treasury nominal 2Y constant maturity',
                             yield_5y=4.11, yield_10y=4.07)
                _, original = self.collect_case(observation=quote)
                quote['source'] += ' (TextView)'
                for year in years:
                    quote['value' if year == 2 else f'yield_{year}y'] += .01
                row = original
                for attempt in range(4):
                    # collect_case writes and reloads a separate file each time.
                    failure = requests.exceptions.Timeout('offline') if attempt == 2 else None
                    _, row = self.collect_case(observation=quote, previous=row, failure=failure)
                    self.assertEqual(row['treasury_conflict'], dict(date='2026-09-04', tenors=list(years)))
                    self.assertIsNotNone(live._treasury_dispute(row, self.now))
                    self.assertEqual(live.eligible(row, self.now, 'Geldpolitik', 'USD')[0], 2 not in years)
                    if 2 in years:
                        self.assertIsNone(row['score'])
                        self.assertEqual(row['observation'], {})
                    else:
                        self.assertEqual(row['score'], original['score'])
                        for year in (5, 10):
                            self.assertEqual(f'yield_{year}y' in row['observation'], year not in years)
                quote['observation_date'] = '2026-09-08'
                _, fresh = self.collect_case(observation=quote, previous=row)
                self.assertNotIn('treasury_conflict', fresh)
                self.assertTrue(live.eligible(fresh, self.now, 'Geldpolitik', 'USD')[0])
                self.assertIn('yield_10y', fresh['observation'])

    def test_treasury_conflict_metadata_is_checked_at_snapshot_import(self):
        import shared_snapshot as shared
        from test_shared_snapshot import fixture
        quote = dict(value=4.37, observation_date='2026-09-04',
                     source='US Treasury nominal 2Y constant maturity',
                     yield_5y=4.11, yield_10y=4.07)
        _, original = self.collect_case(observation=quote)
        quote.update(source=quote['source'] + ' (TextView)', yield_5y=4.21)
        _, row = self.collect_case(previous=original, observation=quote)
        docs = fixture(self.now)
        core = docs['live_core_data.json']
        core['currencies']['USD']['Geldpolitik'] = row
        docs['.policy_rates_cache.json']['USD']['rate'] = row['observation']['policy_rate']
        core.update(status='PARTIAL', eligible_factors=1)
        status = docs['data_collection_status.json']
        status['last_run_status'] = 'PARTIAL'
        status['components']['live_core'].update(status='PARTIAL', eligible_factors=1)
        shared._validate(docs, self.now)
        good = row['treasury_conflict']
        for defect in ({'date': '2026-09-03'}, {'date': '2026-09-09'}, {'tenors': []},
                       {'tenors': [2]}, {'tenors': [5.0]}, {'tenors': [True]},
                       {'tenors': [5, 5]}, {'tenors': [10]}, {'other': 'extra'}):
            row['treasury_conflict'] = dict(good, **defect)
            with self.subTest(defect=defect), self.assertRaises(shared.Invalid):
                shared._validate(docs, self.now)
            self.assertFalse(live.eligible(row, self.now, 'Geldpolitik', 'USD')[0])
        quote.update(value=4.01)
        _, blocked = self.collect_case(previous=original, observation=quote)
        docs = fixture(self.now)
        docs['live_core_data.json']['currencies']['USD']['Geldpolitik'] = blocked
        shared._validate(docs, self.now)

    def test_treasury_format_disagreement_is_independent_of_policy_and_parser_failures(self):
        import shared_snapshot as shared
        from test_shared_snapshot import fixture
        for failure in ('policy', 'parser'):
            for key, year in (('value', 2), ('yield_5y', 5), ('yield_10y', 10)):
                with self.subTest(failure=failure, year=year):
                    quote = dict(value=4.37, observation_date='2026-09-04',
                                 source='US Treasury nominal 2Y constant maturity',
                                 yield_5y=4.11, yield_10y=4.07)
                    _, previous = self.collect_case(observation=quote)
                    quote['source'] += ' (TextView)'
                    quote[key] += .01
                    if failure == 'policy':
                        with patch.object(self.app, 'policy_rate_is_usable', return_value=False):
                            _, previous = self.collect_case(observation=quote, previous=previous)
                        self.assertEqual(previous['treasury_conflict']['tenors'], [year])
                    else:
                        for _ in range(2):
                            _, previous = self.collect_case(ValueError('TREASURY_SERIES_INVALID'), previous)
                            self.assertIsNone(previous['score'])
                            self.assertTrue(live._valid_treasury_comparison(previous, self.now))
                        docs = fixture(self.now)
                        docs['live_core_data.json']['currencies']['USD']['Geldpolitik'] = copy.deepcopy(previous)
                        shared._validate(docs, self.now)
                        bad = docs['live_core_data.json']['currencies']['USD']['Geldpolitik']
                        bad['treasury_comparison']['yield_2y'] = 'unexpected'
                        with self.assertRaises(shared.Invalid):
                            shared._validate(docs, self.now)
                    _, row = self.collect_case(previous=previous, observation=quote)
                    self.assertEqual(row['treasury_conflict']['tenors'], [year])
                    self.assertNotIn(f'yield_{year}y', row['observation'])
                    self.assertEqual(row['score'] is None, year == 2)

    def test_treasury_transport_failure_preserves_only_original_deadlines(self):
        previous, row = self.collect_case(requests.exceptions.Timeout('offline'))
        for field in ('score', 'checked_at', 'expires_at', 'next_due_at', 'observation'):
            self.assertEqual(row[field], previous[field])
        self.assertEqual(row['last_error'], 'SOURCE_UNAVAILABLE')
        self.assertTrue(live.eligible(row, self.now, factor='Geldpolitik', currency='USD')[0])
        self.assertFalse(live.eligible(row, self.now + timedelta(minutes=30),
                                     factor='Geldpolitik', currency='USD')[0])

    def test_treasury_parser_conflict_revokes_previous_valid_value(self):
        previous, row = self.collect_case(ValueError('TREASURY_SERIES_INVALID'))
        self.assertEqual(row['validation'], 'UNVERIFIED')
        self.assertIsNone(row['score'])
        self.assertNotIn('last_error', row)
        self.assertFalse(live.eligible(row, self.now, factor='Geldpolitik', currency='USD')[0])

    def test_same_day_xml_textview_mismatch_blocks_factor(self):
        xml_url = ('https://home.treasury.gov/resource-center/data-chart-center/'
                   'interest-rates/pages/xml?data=daily_treasury_yield_curve')
        previous = live.build_record('Geldpolitik', 10,
            {'policy_rate': 4.0, 'yield_2y': 4.0, 'date': '2026-09-04',
             'source': 'US Treasury nominal 2Y constant maturity', 'source_url': xml_url},
            'FRESH', (self.now - timedelta(minutes=30)).isoformat())
        html = {'value': 4.37, 'observation_date': '2026-09-04',
                'source': 'US Treasury nominal 2Y constant maturity (TextView)'}
        _, row = self.collect_case(previous=previous, observation=html)
        self.assertEqual(row['validation'], 'UNVERIFIED')
        self.assertIsNone(row['score'])
        self.assertIn('widersprechen', row['reason'])
        self.assertFalse(live.eligible(row, self.now, factor='Geldpolitik', currency='USD')[0])

    def test_same_day_matching_textview_refreshes_with_true_provenance(self):
        xml_url = ('https://home.treasury.gov/resource-center/data-chart-center/'
                   'interest-rates/pages/xml?data=daily_treasury_yield_curve')
        previous = live.build_record('Geldpolitik', 10,
            {'policy_rate': 4.0, 'yield_2y': 4.37, 'date': '2026-09-04',
             'source': 'US Treasury nominal 2Y constant maturity', 'source_url': xml_url},
            'FRESH', (self.now - timedelta(minutes=30)).isoformat())
        html = {'value': 4.37, 'observation_date': '2026-09-04',
                'source': 'US Treasury nominal 2Y constant maturity (TextView)'}
        _, row = self.collect_case(previous=previous, observation=html)
        self.assertEqual(row['validation'], 'VALID')
        self.assertIn('TextView?', row['observation']['source_url'])
        self.assertEqual(row['observation']['series_id'], 'BC_2YEAR (FRED equivalent DGS2)')
        self.assertTrue(live.eligible(row, self.now, factor='Geldpolitik', currency='USD')[0])

    def test_historical_usd_keeps_existing_fred_route(self):
        self.fred.side_effect = None
        self.fred.return_value = (3.5, '2026-08-31', False)
        with patch('official_yields.fetch_treasury_2y') as treasury:
            result = self.core['get_genuine_2y_yield_historical']('USD', '2026-08-31', 'test-only')
        self.assertEqual(result, (3.5, '2026-08-31', 'FRED'))
        self.fred.assert_called_once_with('DGS2', '2026-08-31', 'test-only')
        treasury.assert_not_called()


class TransportTests(unittest.TestCase):
    def response(self,status=200):
        response=requests.Response();response.status_code=status;response._content=b'{"value":2}'
        return response

    def test_ui_never_sends_requests(self):
        client=Mock(); transport=CollectorTransport(client)
        with patch.dict(os.environ,{'FX_COLLECTOR':'0'}), self.assertRaises(requests.RequestException):
            transport.get('https://example.com',params={'api_key':'private'})
        client.get.assert_not_called()

    def test_duplicate_request_only_spends_once(self):
        client=Mock();client.get.return_value=self.response();transport=CollectorTransport(client)
        with patch.dict(os.environ,{'FX_COLLECTOR':'1'}):
            transport.get('https://example.com',params={'api_key':'private'})
            transport.get('https://example.com',params={'api_key':'private'})
        self.assertEqual(client.get.call_count,1)
        self.assertNotIn('private',str(transport.usage))

    def test_exhaustion_does_not_retry_or_echo_error(self):
        client=Mock();response=self.response(429);response._content=b'api_key=private';client.get.return_value=response
        transport=CollectorTransport(client)
        with patch.dict(os.environ,{'FX_COLLECTOR':'1'}):
            result=transport.get('https://example.com')
            self.assertNotIn('private',result.text)
            with self.assertRaises(requests.RequestException): transport.get('https://example.com/other')
        self.assertEqual(client.get.call_count,1)

    def test_compromised_provider_requires_explicit_rotation(self):
        client=Mock();transport=CollectorTransport(client)
        with patch.dict(os.environ,{'FX_COLLECTOR':'1','FX_ROTATED_PROVIDER_HOSTS':''}), self.assertRaises(requests.RequestException):
            transport.get('https://api-v4.fcsapi.com/forex/history')
        client.get.assert_not_called()

    def test_transport_rotation_ack_matches_ui_policy(self):
        for ack in (' FCSAPI.COM ', ' API-V4.FCSAPI.COM '):
            client = Mock(); client.get.return_value = self.response()
            transport = CollectorTransport(client)
            with patch.dict(os.environ, {'FX_COLLECTOR': '1', 'FX_ROTATED_PROVIDER_HOSTS': ack}):
                transport.get('https://api-v4.fcsapi.com/forex/history')
                with self.assertRaises(requests.RequestException):
                    transport.get('https://api.benzinga.com/api/v2/news')
            self.assertEqual(client.get.call_count, 1)
        for ack in ('https://fcsapi.com', 'fcsapi.com.evil.test', '*.fcsapi.com'):
            client = Mock(); transport = CollectorTransport(client)
            with patch.dict(os.environ, {'FX_COLLECTOR': '1', 'FX_ROTATED_PROVIDER_HOSTS': ack}), self.assertRaises(requests.RequestException):
                transport.get('https://api-v4.fcsapi.com/forex/history')
            client.get.assert_not_called()

if __name__ == '__main__': unittest.main()


class PolicyDeadlineCollectorTests(unittest.TestCase):
    """Full collector persistence with real proof validation and read-time gate."""
    def setUp(self):
        from test_policy_regressions import PolicyRegressions
        self.fixture = PolicyRegressions()
        self.fixture.setUp()
        self.addCleanup(self.fixture.doCleanups)
        self.fixture.ecb_pending_fixture()
        self.p = self.fixture.p
        self.now = datetime(2026, 9, 15, 21, 59, tzinfo=timezone.utc)
        self.p['_policy_now'] = lambda: self.now
        self.policy = self.fixture.valid('EUR', 2.25)
        self.policy.update(verification_evidence=self.p['fetch_official_policy_rate_live']('EUR')['evidence'],
            rate_effective_date='2026-06-17', last_policy_decision_date='2026-09-10', verified_at=self.now.isoformat())

    def collect_policy(self, existing_due=None):
        from types import SimpleNamespace
        observation = {'policy_rate': 2.25, 'yield_2y': 2.0, 'date': '2026-09-15',
            'source': 'Bundesbank (Germany 2Y benchmark; BBSSY.D.REN.EUR.A610.000000WT0202.A)',
            'source_url': 'https://api.statistiken.bundesbank.de/rest/data/BBSSY/D.REN.EUR.A610.000000WT0202.A'}
        if existing_due:
            observation['next_due_at'] = existing_due
        app = SimpleNamespace(get_verified_policy_rate=lambda c: self.policy,
            policy_rate_is_usable=self.p['policy_rate_is_usable'], FRED_KEY=None,
            compute_currency_details=lambda *a, **k: {'Geldpolitik': -1.75 / 3 * 50,
                '_observations': {'Geldpolitik': observation}, '_freshness': {'Geldpolitik': 'FRESH'}})
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / 'live.json'
            with patch.object(live, 'CURRENCIES', ('EUR',)), \
                 patch.object(live, 'FACTORS', {'Geldpolitik': live.FACTORS['Geldpolitik']}), \
                 patch.object(live, 'now_utc', return_value=self.now):
                live.collect(app, path)
            return live.load(path)['currencies']['EUR']['Geldpolitik']

    def test_projects_earliest_deadline_and_blocks_on_read_without_new_collector(self):
        row = self.collect_policy('2026-09-16T12:00:00+00:00')
        self.assertEqual(row['next_due_at'], '2026-09-15T22:00:00+00:00')
        self.assertTrue(row['observation']['needs_hourly_check'])
        self.assertTrue(live.eligible(row, self.now, factor='Geldpolitik', currency='EUR')[0])
        self.assertFalse(live.eligible(row, datetime(2026, 9, 15, 22, tzinfo=timezone.utc), factor='Geldpolitik', currency='EUR')[0])
        earlier = self.collect_policy('2026-09-15T21:59:30+00:00')
        self.assertEqual(earlier['next_due_at'], '2026-09-15T21:59:30+00:00')

    def test_pending_effective_change_is_shown_as_source_deadline_not_publication(self):
        record = self.collect_policy()
        due = min(live.timestamp(proof['valid_until']) for proof in self.policy['verification_evidence']
                  if 'valid_until' in proof)
        self.assertEqual(record['next_due_at'], due.isoformat())
        data = {'model_version': live.MODEL, 'completed_at': self.now.isoformat(),
                'currencies': {'EUR': {'Geldpolitik': record}}}

        def render_at(now):
            st = MagicMock()
            with patch.object(live, 'load', return_value=data), patch.object(live, 'now_utc', return_value=now):
                render_status_for_test(st)
            rows = st.table_inputs.call_args_list[1].args[0]
            return st, next(row for row in rows if row['Währung'] == 'EUR' and row['Faktor'] == 'Geldpolitik')

        st, before = render_at(self.now)
        self.assertEqual(before['Status'], 'Verfügbar')
        self.assertEqual(before['Nächster Quellentermin'], due.isoformat())
        self.assertNotIn('Nächste Veröffentlichung', before)
        self.assertEqual(before['Veröffentlicht'], 'Unbekannt')
        self.assertEqual(before['Aktualitätsprüfung fällig'], 'Ab ' + due.isoformat() + ' (Quellenfrist)')
        captions = ' '.join(call.args[0] for call in st.caption.call_args_list)
        self.assertIn('bereits angekündigte wirksame Änderungen', captions)
        self.assertIn('Die Aktualitätsprüfung kann früher fällig sein.', captions)
        _, at_due = render_at(due)
        self.assertEqual(at_due['Status'], 'Gesperrt')
        self.assertEqual(at_due['Aktualitätsprüfung fällig'],
                         'Fällig seit ' + due.isoformat() + ' (Quellenfrist)')

    def test_invalid_missing_or_expired_proofs_cannot_publish_valid_factor(self):
        from copy import deepcopy
        original = deepcopy(self.policy)
        for mutation in ('invalid_deadline', 'one_proof', 'expired', 'future_rate', 'null_proofs', 'bad_proof'):
            self.policy = deepcopy(original)
            if mutation == 'invalid_deadline':
                self.policy['verification_evidence'][1]['valid_until'] = 'bad'
            elif mutation == 'one_proof':
                self.policy['verification_evidence'].pop()
            elif mutation == 'expired':
                self.policy['verification_evidence'][1]['valid_until'] = self.now.isoformat()
            elif mutation == 'null_proofs':
                self.policy['verification_evidence'] = None
            elif mutation == 'bad_proof':
                self.policy['verification_evidence'][1] = 'malformed'
            else:
                self.policy['verification_evidence'][1]['rate'] = 2.5
            with self.subTest(mutation=mutation):
                row = self.collect_policy()
                self.assertEqual(row['validation'], 'UNVERIFIED')
                self.assertFalse(live.eligible(row, self.now, factor='Geldpolitik', currency='EUR')[0])


class PolicyProofAgeCollectorTests(unittest.TestCase):
    collect_policy = PolicyDeadlineCollectorTests.collect_policy

    def setUp(self):
        PolicyDeadlineCollectorTests.setUp(self)
        self.now = datetime(2026, 9, 15, 21, 0, tzinfo=timezone.utc)
        self.verified = self.now - timedelta(minutes=50)
        self.policy['verified_at'] = self.verified.isoformat()
        for proof in self.policy['verification_evidence']:
            proof['retrieved_at'] = self.verified.isoformat()

    def test_old_proof_caps_actual_collector_record_at_sixty_minutes(self):
        record = self.collect_policy()
        due = self.verified + timedelta(hours=1)
        self.assertEqual(record['validation'], 'VALID')
        self.assertEqual(record['next_due_at'], due.isoformat())
        self.assertEqual(record['observation']['policy_verified_at'], self.verified.isoformat())
        self.assertEqual(record['score'], -1.75 / 3 * 50)
        self.assertEqual(record['observation']['yield_2y'], 2.0)
        self.assertTrue(record['observation']['needs_hourly_check'])
        for minutes, expected in [(59, True), (60, False), (61, False)]:
            self.assertEqual(live.eligible(record, self.verified + timedelta(minutes=minutes), 'Geldpolitik', 'EUR')[0], expected)
        self.now += timedelta(minutes=5)
        refreshed = self.collect_policy()
        self.assertEqual(refreshed['next_due_at'], due.isoformat())
        self.assertNotEqual(refreshed['checked_at'], record['checked_at'])
        self.assertEqual(refreshed['expires_at'], record['expires_at'])

    def test_earlier_deadlines_still_win(self):
        earlier = self.now + timedelta(minutes=2)
        record = self.collect_policy(earlier.isoformat())
        self.assertEqual(record['next_due_at'], earlier.isoformat())
        self.policy['verification_evidence'][1]['valid_until'] = earlier.isoformat()
        self.assertEqual(self.collect_policy()['next_due_at'], earlier.isoformat())

    def test_missing_bad_future_policy_time_fails_closed(self):
        for value in (None, 'bad', (self.now + timedelta(seconds=1)).isoformat()):
            self.policy['verified_at'] = value
            record = self.collect_policy()
            self.assertEqual(record['validation'], 'UNVERIFIED')
            self.assertFalse(live.eligible(record, self.now, 'Geldpolitik', 'EUR')[0])

    def test_outage_hold_does_not_extend_policy_deadline(self):
        record = self.collect_policy()
        held = live.build_record('Geldpolitik', None, {}, 'UNAVAILABLE',
            (self.now + timedelta(minutes=5)).isoformat(), previous=record, validation='SOURCE_UNAVAILABLE')
        self.assertEqual(held['next_due_at'], record['next_due_at'])
        self.assertEqual(held['checked_at'], record['checked_at'])
        self.assertFalse(live.eligible(held, self.verified + timedelta(hours=1), 'Geldpolitik', 'EUR')[0])


class ONSFollowingReleaseGateTests(unittest.TestCase):
    """Synthetic boundary cases; future values are not provider observations."""
    cpi_due = datetime(2026, 10, 21, 6, tzinfo=timezone.utc)
    gdp_due = datetime(2026, 11, 12, 7, tzinfo=timezone.utc)
    revision_due = datetime(2026, 12, 22, 7, tzinfo=timezone.utc)
    cpi_url = 'https://www.ons.gov.uk/economy/inflationandpriceindices/timeseries/d7g7/mm23/data'
    gdp_base = 'https://www.ons.gov.uk/economy/grossdomesticproductgdp/timeseries/ihyr/'

    def observation(self, factor, *, successor=False, revised=False):
        if factor == 'Inflation':
            return {'value': 3.1, 'date': '2026-09-01' if successor else '2026-08-01',
                    'source': 'ONS', 'series_id': 'D7G7', 'source_url': self.cpi_url,
                    'frequency': 'monthly', 'unit': 'annual percent change',
                    'release_date_known': '2026-10-21' if successor else '2026-09-16'}
        family = 'QNA' if revised or not successor else 'PN2'
        return {'value': 1.4, 'date': '2026-09-30' if successor else '2026-06-30',
                'source': 'ONS', 'series_id': 'IHYR/' + family,
                'source_url': self.gdp_base + family.lower(),
                'frequency': 'quarterly', 'unit': 'real GDP YoY percent',
                'seasonal_adjustment': 'SA',
                'release_date_known': ('2026-12-22' if revised else '2026-11-12')
                                      if successor else '2026-09-30'}

    def record(self, factor, at, **options):
        return live.build_record(factor, 25, self.observation(factor, **options),
                                 'FRESH', at.isoformat())

    def test_old_period_fails_at_due_despite_fresh_check_or_erased_deadline(self):
        for factor, due in (('Inflation', self.cpi_due), ('GDP', self.gdp_due)):
            before = due - timedelta(seconds=1)
            self.assertTrue(live.eligible(self.record(factor, before), before, factor, 'GBP')[0])
            for offset in (0, 1):
                after = due + timedelta(seconds=offset)
                row = self.record(factor, after)
                row['next_due_at'] = None
                row['observation'].pop('next_due_at', None)
                with self.subTest(factor=factor, offset=offset):
                    self.assertFalse(live.eligible(row, after, factor, 'GBP')[0])
                    self.assertFalse(live.record_not_due(row, 'GBP', factor, after))

    def test_new_period_and_same_day_vintage_cannot_pass_before_scheduled_hour(self):
        for factor, due in (('Inflation', self.cpi_due), ('GDP', self.gdp_due)):
            before = due - timedelta(seconds=1)
            row = self.record(factor, before, successor=True)
            self.assertFalse(live.eligible(row, before, factor, 'GBP')[0])
            # Even a missing cached vintage cannot turn an early period valid.
            row['observation'].pop('release_date_known')
            self.assertFalse(live.eligible(row, before, factor, 'GBP')[0])

    def test_successor_requires_true_vintage_identity_and_post_release_check(self):
        for factor, due in (('Inflation', self.cpi_due), ('GDP', self.gdp_due)):
            after = due + timedelta(seconds=1)
            good = self.record(factor, after, successor=True)
            self.assertTrue(live.eligible(good, after, factor, 'GBP')[0])
            changes = ({'release_date_known': None}, {'release_date_known': 'invalid'},
                       {'release_date_known': '2026-09-16'}, {'source': 'unverified'},
                       {'series_id': 'other'}, {'source_url': 'https://example.invalid/series'})
            for change in changes:
                bad = copy.deepcopy(good); bad['observation'].update(change)
                with self.subTest(factor=factor, change=change):
                    self.assertFalse(live.eligible(bad, after, factor, 'GBP')[0])
            bad = copy.deepcopy(good); bad['checked_at'] = (due-timedelta(seconds=1)).isoformat()
            self.assertFalse(live.eligible(bad, after, factor, 'GBP')[0])

    def test_q3_first_release_and_qna_revision_have_separate_deadlines(self):
        before = self.revision_due - timedelta(seconds=1)
        first = self.record('GDP', before, successor=True)
        self.assertTrue(live.eligible(first, before, 'GDP', 'GBP')[0])
        self.assertFalse(live.eligible(first, self.revision_due, 'GDP', 'GBP')[0])
        early_revision = self.record('GDP', before, successor=True, revised=True)
        self.assertFalse(live.eligible(early_revision, before, 'GDP', 'GBP')[0])
        revised = self.record('GDP', self.revision_due, successor=True, revised=True)
        # An unchanged numeric value may still be an evidenced new QNA vintage.
        self.assertEqual(first['observation']['value'], revised['observation']['value'])
        self.assertTrue(live.eligible(revised, self.revision_due, 'GDP', 'GBP')[0])
        disguised = copy.deepcopy(revised)
        disguised['observation'].update(series_id='IHYR/PN2', source_url=self.gdp_base+'pn2')
        self.assertFalse(live.eligible(disguised, self.revision_due, 'GDP', 'GBP')[0])
        old_q2 = self.record('GDP', self.gdp_due)
        self.assertFalse(live.eligible(old_q2, self.gdp_due, 'GDP', 'GBP')[0])

    def test_later_quarter_not_held_to_earlier_q3_revision_family(self):
        now = datetime(2027, 2, 15, 9, tzinfo=timezone.utc)
        observation = self.observation('GDP', successor=True)
        observation.update(date='2026-12-31', release_date_known='2027-02-15')
        row = live.build_record('GDP', 25, observation, 'FRESH', now.isoformat())
        self.assertTrue(live.eligible(row, now, 'GDP', 'GBP')[0])

    def test_restart_outage_and_renewed_old_answer_cannot_erase_due(self):
        for factor, due in (('Inflation', self.cpi_due), ('GDP', self.gdp_due)):
            before, after = due-timedelta(seconds=1), due+timedelta(seconds=1)
            old = self.record(factor, before)
            outage = live.build_record(factor, None, {}, 'UNAVAILABLE', after.isoformat(),
                previous=old, validation='SOURCE_UNAVAILABLE')
            self.assertEqual(outage['checked_at'], old['checked_at'])
            with tempfile.TemporaryDirectory() as tmp:
                path = Path(tmp)/'live.json'
                live.save({'model_version': live.MODEL, 'completed_at': after.isoformat(),
                           'currencies': {'GBP': {factor: outage}}}, path)
                restored = live.load(path)
            self.assertIsNone(live.details('GBP', after, restored)[factor])
            renewed = live.build_record(factor, 25, self.observation(factor), 'FRESH',
                                        after.isoformat(), previous=restored['currencies']['GBP'][factor])
            self.assertFalse(live.eligible(renewed, after, factor, 'GBP')[0])

    def test_unknown_next_calendar_keeps_hourly_successful_check_requirement(self):
        for factor, at, options in (
            ('Inflation', self.cpi_due, {'successor': True}),
            ('GDP', self.revision_due, {'successor': True, 'revised': True}),
        ):
            row = self.record(factor, at, **options)
            self.assertIsNone(row['next_due_at'])
            self.assertTrue(live.eligible(row, at+timedelta(minutes=59), factor, 'GBP')[0])
            self.assertFalse(live.eligible(row, at+timedelta(hours=1), factor, 'GBP')[0])

    def test_cpi_live_loader_carries_actual_vintage_without_rewriting_history(self):
        import ast
        import pandas as pd
        from test_official_ons import ONSCpiContractTests
        from test_core_regressions import load_core
        checked = datetime(2026, 10, 13, 12, tzinfo=timezone.utc)
        payload = ONSCpiContractTests.fixture()
        node = next(n for n in ast.parse(Path(__file__).with_name('app.py').read_text()).body
                    if isinstance(n, ast.FunctionDef) and n.name == 'get_ons_cpi_data')
        node.decorator_list = []
        response = Mock(status_code=200); response.json.return_value = payload
        namespace = {'requests': Mock(), 'pd': pd, 'datetime': datetime,
                     'live_data': live, 'check_demo_active': lambda: False}
        namespace['requests'].get.return_value = response
        exec(compile(ast.Module(body=[node], type_ignores=[]), '<ons-live-loader>', 'exec'), namespace)
        with patch('official_ons._now', return_value=checked):
            frame, _, is_live = namespace['get_ons_cpi_data']()
        self.assertTrue(is_live)
        self.assertEqual(frame.iloc[0]['value'], 3.1)
        self.assertEqual(frame.iloc[0]['release_date'], pd.Timestamp('2026-09-15T23:00:00'))
        metadata = frame.attrs['ons_live_release']
        self.assertEqual(metadata['release_date_known'], '2026-09-16')
        self.assertEqual(metadata['next_due_at'], '2026-10-21T06:00:00+00:00')
        self.assertTrue(metadata['needs_hourly_check'])
        self.assertNotIn('published_at', metadata)

        class Clock(datetime):
            @classmethod
            def now(cls, tz=None):
                return checked.astimezone(tz) if tz else checked.replace(tzinfo=None)
        core = load_core()
        core.update(datetime=Clock, get_cpi_yoy_details=lambda *args: (
            3.1, '2026-08-01', 'CPI_YOY', 'ONS', 'D7G7', 'FRESH'),
            get_ons_cpi_data=Mock(return_value=(frame, checked, True)),
            get_statsnz_cpi_data=Mock(), get_statcan_cpi_data=Mock())
        with patch.dict(os.environ, {'FX_COLLECTOR': '1'}):
            details = core['compute_currency_details']('GBP', '2026-10-13',
                include_context=False, factors_to_refresh=('Inflation',))
        observation = details['_observations']['Inflation']
        self.assertEqual(observation['release_date_known'], '2026-09-16')
        self.assertEqual(observation['next_due_at'], metadata['next_due_at'])
        self.assertEqual(observation['value'], 3.1)
        self.assertAlmostEqual(details['Inflation'], 55.0)
        self.assertNotIn('published_at', observation)
        row = live.build_record('Inflation', details['Inflation'], observation, 'FRESH', checked.isoformat())
        restored = json.loads(json.dumps(row))
        self.assertEqual(restored['next_due_at'], metadata['next_due_at'])
        self.assertEqual(restored['observation']['release_date_known'], '2026-09-16')
        self.assertFalse(live.eligible(restored, self.cpi_due, 'Inflation', 'GBP')[0])

    # Simulate a licensed survey and an approved gilt only for this CPI gate test.
    @patch("live_data._verified_2y", new=lambda c, o: c == 'GBP' and o.get('series_id') == 'fixture-gilt')
    @patch("live_data.publication_hold", return_value=None)
    def test_read_floor_propagates_to_complete_currency_and_pair_gate(self, _licensed):
        from test_core_regressions import load_core
        from official_ons import LABOUR_URL
        before = self.cpi_due-timedelta(seconds=1)
        rows = {
            'Inflation': self.record('Inflation', before),
            'GDP': self.record('GDP', before),
            'Arbeitsmarkt': live.build_record('Arbeitsmarkt', 25, {
                'value': 4.0, 'date': '2026-08-31', 'source': 'ONS', 'series_id': 'MGSX/LMS',
                'source_url': LABOUR_URL, 'release_date_known': '2026-10-20'}, 'FRESH', before.isoformat()),
            'PMI': live.build_record('PMI', 25, pmi_fixture('2026-09-01'), 'FRESH', before.isoformat()),
            'Geldpolitik': live.build_record('Geldpolitik', 25, {
                'policy_rate': 3.75, 'yield_2y': 3.75, 'date': '2026-10-21',
                'series_id': 'fixture-gilt', 'frequency': 'daily'}, 'FRESH', before.isoformat()),
        }
        data = {'model_version': live.MODEL, 'completed_at': before.isoformat(), 'currencies': {'GBP': rows}}
        core = load_core()
        for name in ('GDP', 'Arbeitsmarkt'):
            rows[name]['observation']['checked_at'] = before.isoformat()
        self.assertTrue(core['pair_core_is_complete'](live.details('GBP', before, data)))
        blocked = live.details('GBP', self.cpi_due, data)
        self.assertIsNone(blocked['Inflation'])
        self.assertIsNotNone(blocked['GDP'])
        self.assertFalse(core['pair_core_is_complete'](blocked))
