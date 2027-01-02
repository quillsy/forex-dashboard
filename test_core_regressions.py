"""Offline regressions: compile only audited functions, never import the app.

No API requests, UI rendering, cache writes or snapshot mutation are performed.
"""
import ast
import copy
import os
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
import unittest
from unittest.mock import patch

import numpy as np
import pandas as pd
import live_data

FUNCTIONS = {
    'finite_number', 'normalized_freshness', 'observation_freshness',
    '_pmi_observation', 'get_composite_pmi_score',
    'get_macro_observation_details', 'get_unemployment_value', 'get_gdp_yoy_value',
    'compute_currency_details', 'compute_currency_professional_score_and_regime',
    'compute_currency_professional_score_and_regime_custom', 'get_pair_signal_and_badge',
    'get_surprise_points', 'format_score', 'pair_core_is_complete',
}
CONSTANTS = {'CORE_FACTOR_WEIGHTS', 'UNEMP_SERIES', 'GDP_SERIES', 'YIELD_2Y_SERIES', 'CPI_SERIES'}


def load_core():
    tree = ast.parse(Path(__file__).with_name('app.py').read_text())
    nodes = []
    for node in tree.body:
        if isinstance(node, ast.FunctionDef) and node.name in FUNCTIONS:
            node.decorator_list = []
            nodes.append(node)
        elif isinstance(node, ast.Assign) and any(isinstance(t, ast.Name) and t.id in CONSTANTS for t in node.targets):
            nodes.append(node)
    ns = {'np': np, 'pd': pd, 'datetime': datetime, 'FRED_KEY': None, 'EODHD_KEY': None,
          'live_data': live_data, 'os': os,
          'st': SimpleNamespace(session_state={}), 'df_cal': None}
    exec(compile(ast.Module(body=nodes, type_ignores=[]), '<isolated-core>', 'exec'), ns)
    ns.update({
        'policy_rate_is_usable': lambda policy: policy.get('verification_status') == 'VERIFIED',
        'get_verified_policy_rate': lambda curr: {'rate': 4.0, 'verification_status': 'VERIFIED'},
        'get_genuine_2y_yield_historical': lambda *args: (4.0, '2026-09-04', 'FRED'),
        'get_cpi_yoy_details': lambda *args: (3.0, '2026-08-01', 'CPI_YOY', 'Official', 'CPI', '🟢 FRESH (PIT_LIMITED)'),
        'get_macro_observation_details': lambda curr, factor, date: {'value': 4.0 if factor == 'Arbeitsmarkt' else 3.0,
            'date': '2026-08-01', 'source': 'FRED', 'freshness': 'FRESH', 'frequency': 'monthly' if factor == 'Arbeitsmarkt' else 'quarterly'},
        'get_all_pmi_data': lambda *args, **kwargs: {'USD': {'m_last': 55.0, 'm_ref': 'Aug/26', 's_last': 55.0, 's_ref': '2026-08-01',
                                                           'm_src': 'Fixture M', 's_src': 'Fixture S'}},
        'get_bci_value': lambda *args: None,
        'get_series_trend_points': lambda *args, **kwargs: 0.0,
        'compute_correction_score': lambda *args: 0.0,
        'detect_market_regime': lambda *args: 'Normal',
        'check_demo_active': lambda: False,
        'use_live_core_cache': lambda *args: False,
        'get_fred_data': lambda *args: (None, None, False),
        'get_worldbank_data_historical': lambda *args: (None, None, False),
        'CURRENCIES': {'USD': {'wb_code': 'USA'}},
    })
    return ns


def fail(*args, **kwargs):
    raise RuntimeError('offline source failed')


class CoreRegressionTests(unittest.TestCase):
    def setUp(self):
        self.core = load_core()

    def score(self, weights=None):
        # Exercise the collector on the fixture's actual decision day.
        class Clock(datetime):
            @classmethod
            def now(cls, tz=None):
                return cls(2026, 9, 6, 12, tzinfo=tz)
        with patch.dict(self.core, datetime=Clock):
            return self.core['compute_currency_professional_score_and_regime_custom']('USD', weights, '2026-09-06')

    def test_frozen_formulas_and_weights_ignore_custom_context(self):
        final, _, base, _, details = self.score({'PMI': 1000, 'EconomicSurprises': 1000, 'Correction': 500})
        self.assertAlmostEqual(base, 130 / 3)
        self.assertEqual(details['_completeness'], 100)
        self.assertEqual(final, base)

    def test_failure_isolated_and_completeness_derived_from_available_values(self):
        self.core['get_cpi_yoy_details'] = fail
        _, _, base, _, details = self.score()
        self.assertEqual(details['_missing'], ['Inflation'])
        self.assertEqual(details['_completeness'], 80)
        self.assertIsNone(details['Inflation'])
        self.assertAlmostEqual(base, (130 / 3 - 10) / .8)

    def test_all_source_errors_block_core_instead_of_valid_zero(self):
        for name in ('get_verified_policy_rate', 'get_cpi_yoy_details', 'get_macro_observation_details', 'get_all_pmi_data', 'get_bci_value'):
            self.core[name] = fail
        final, _, base, _, details = self.score()
        self.assertIsNone(final)
        self.assertIsNone(base)
        self.assertEqual(details['_completeness'], 0)
        self.assertEqual(details['_core_status'], 'INSUFFICIENT DATA')
        self.assertEqual(len(details['_missing']), 5)

    def test_missing_yield_excludes_entire_monetary_and_preserves_none(self):
        self.core['get_genuine_2y_yield_historical'] = lambda *args: (None, None, '')
        _, _, base, _, details = self.score()
        self.assertIsNone(details['Geldpolitik'])
        self.assertEqual(details['_completeness'], 65)
        self.assertAlmostEqual(base, (130 / 3 - 35 / 3) / .65)
        self.assertEqual(self.core['format_score'](details['Geldpolitik']), 'N/A')
        self.assertEqual(self.core['format_score'](0.0), '+0.0')

    def test_unverified_policy_is_excluded_despite_numeric_rate(self):
        self.core['get_verified_policy_rate'] = lambda *args: {'rate': 4, 'verification_status': 'UNVERIFIED_CHANGE', 'status': '🟢 FRESH'}
        self.assertIsNone(self.score()[4]['Geldpolitik'])

    def test_nan_and_infinity_do_not_contribute_coverage(self):
        self.core['get_genuine_2y_yield_historical'] = lambda *args: (np.nan, '2026-09-04', 'FRED')
        self.core['get_cpi_yoy_details'] = lambda *args: (np.inf, '2026-08-01', 'CPI_YOY', 'FRED', 'CPI', 'FRESH')
        final, _, base, _, details = self.score()
        self.assertEqual(details['_completeness'], 45)
        self.assertIsNone(base)
        self.assertIsNone(final)

    def test_coverage_45_blocked_and_55_allowed(self):
        self.core['get_genuine_2y_yield_historical'] = lambda *args: (None, None, '')
        self.core['get_all_pmi_data'] = lambda *args, **kwargs: {}
        self.assertEqual(self.score()[4]['_completeness'], 45)
        self.assertIsNone(self.score()[2])
        self.core = load_core()
        self.core['get_macro_observation_details'] = fail
        self.core['get_all_pmi_data'] = lambda *args, **kwargs: {}
        self.assertEqual(self.score()[4]['_completeness'], 55)
        self.assertIsNotNone(self.score()[2])

    def assert_pmi_rejected(self, row):
        self.core['get_all_pmi_data'] = lambda *args, **kwargs: {'USD': row}
        details = self.score()[4]
        self.assertIsNone(details['PMI'])
        self.assertIsNone(details['_observations']['PMI']['value'])
        self.assertEqual(details['_missing'], ['PMI'])
        self.assertEqual(details['_completeness'], 80)
        self.assertEqual(self.core['get_composite_pmi_score']('USD', '2026-09-06'),
                         (None, None, None, 'N/A'))

    def test_pmi_requires_both_projectable_sector_labels(self):
        pair = self.core['get_all_pmi_data']()['USD']
        for field in ('m_src', 's_src'):
            self.assert_pmi_rejected({k: v for k, v in pair.items() if k != field})
            for label in ('', ' ', 'n/a', ' NaN ', 'Unknown', '—', None, False, [], 'x' * 181):
                with self.subTest(field=field, label=label):
                    self.assert_pmi_rejected({**pair, field: label})

    def test_pmi_rejection_retains_no_partial_values(self):
        pair = self.core['get_all_pmi_data']()['USD']
        for changes in ({'m_last': None}, {'s_ref': 'Jul/26'}, {'m_src': None},
                        {'s_freshness': 'FAILED'}, {'m_ref': 'Apr/26', 's_ref': 'Apr/26'}):
            row = {**pair, **changes}
            self.core['get_all_pmi_data'] = lambda *a, **k: {'USD': row}
            obs = self.core['_pmi_observation']('USD', '2026-09-06')
            self.assertEqual(set(obs), {'value', 'freshness'})
            self.assertIsNone(obs['value'])
            self.assertIn(obs['freshness'], ('STALE', 'UNAVAILABLE'))

    def test_pmi_cutoff_matches_cache_for_all_markets(self):
        pair = dict(self.core['get_all_pmi_data']()['USD'], m_ref='Jun/26', s_ref='2026-06-30')
        self.core['get_all_pmi_data'] = lambda *a, **k: dict.fromkeys(live_data.CURRENCIES, pair)
        boundary = datetime(2026, 9, 28)
        for code in live_data.CURRENCIES:
            for delta in (-1, 0, 1):
                at = boundary + timedelta(microseconds=delta)
                obs = self.core['_pmi_observation'](code, at)
                self.assertEqual(obs['freshness'], 'AGING' if delta < 0 else 'STALE')
                self.assertEqual(obs['value'] is not None, delta < 0)
                self.assertTrue(live_data.publication_hold(code, 'PMI'))

    def test_pmi_requires_closed_month_in_release_zone_and_utc(self):
        pair = self.core['get_all_pmi_data']()['USD']
        self.core['get_all_pmi_data'] = lambda *a, **k: dict.fromkeys(live_data.CURRENCIES, pair)
        read = self.core['_pmi_observation']
        for code in live_data.CURRENCIES:
            hour = 4 if code in ('USD', 'CAD') else 0
            boundary = datetime(2026, 9, 1, hour, tzinfo=timezone.utc)
            for shift in (-1, 0, 1):
                at = boundary + timedelta(microseconds=shift)
                for zone in (timezone.utc, timezone(timedelta(hours=9)), timezone(timedelta(hours=-4))):
                    obs = read(code, at.astimezone(zone))
                    self.assertEqual(obs['value'] is not None, shift >= 0)
            with patch.object(live_data, 'now_utc', return_value=boundary):
                self.assertEqual(read(code)['value'], 55.)
            for invalid in ('', 'invalid', pd.NaT, False, 0):
                self.assertIsNone(read(code, invalid)['value'])

    def test_pmi_requires_two_valid_indices(self):
        pair = self.core['get_all_pmi_data']()['USD']
        for field in ('m_last', 's_last'):
            self.assert_pmi_rejected({k: v for k, v in pair.items() if k != field})
            for value in (None, True, np.bool_(True), np.array(True), np.complex128(53 + 1j),
                          np.nan, np.inf, -np.inf, -1, 0, 100.01, 'N/A'):
                with self.subTest(field=field, value=value):
                    self.assert_pmi_rejected({**pair, field: value})

    def test_pmi_requires_consistent_evidenced_month_and_status(self):
        pair = self.core['get_all_pmi_data']()['USD']
        for field in ('m_ref', 's_ref'):
            for ref in ('2020-01-01', None, '2026-10-01', 'Jul/26', '2026', 'today', '2026-08-32', pd.NaT):
                with self.subTest(field=field, ref=ref):
                    self.assert_pmi_rejected({**pair, field: ref})
        for changes in ({'m_ref': 'Sep/26', 's_ref': '2026-09-07'},
                        {'m_ref': 'May/26', 's_ref': '2026-05-01'},
                        {'date': '2026-07-01'}, {'value': 48}, {'m_freshness': 'STALE'},
                        {'s_freshness': 'UNAVAILABLE'}, {'freshness': 'FAILED'}):
            with self.subTest(changes=changes):
                self.assert_pmi_rejected({**pair, **changes})

    def test_pmi_cannot_silently_strip_unverified_release_metadata(self):
        pair = self.core['get_all_pmi_data']()['USD']
        for change in ({'stage': 'Flash'}, {'m_stage': 'Flash'}, {'s_stage': 'Composite'},
                       {'published_at': '2026-09-07T08:00:00Z'},
                       {'m_published_at': '2026-09-06T20:00:00Z'},
                       {'s_published_at': '2026-09-07T08:00:00Z'},
                       {'m_ref': '2026-09', 's_ref': '2026-09'},
                       {'frequency': 'weekly'}, {'unit': 'percent'}):
            with self.subTest(fields=list(change)):
                self.assert_pmi_rejected({**pair, **change})

    def test_legacy_surprises_ignore_unverified_calendar_even_when_populated(self):
        self.core['parse_numeric_calendar_value'] = float
        for curr, country in [('USD', 'USA'), ('EUR', 'EMU'), ('GBP', 'GBR'), ('CHF', 'CHE'),
                              ('CAD', 'CAN'), ('JPY', 'JPN'), ('AUD', 'AUS'), ('NZD', 'NZL')]:
            for event, category in [('Services PMI Flash', 'Wachstum'), ('CPI', 'Inflation'),
                                    ('Interest rate', 'Geldpolitik'), ('Unemployment', 'Arbeitsmarkt')]:
                with self.subTest(currency=curr, event=event):
                    self.core['df_cal'] = pd.DataFrame([dict(country=country, event=event, actual=2,
                                                             consensus=1, time='2026-09-07T08:00:00Z')])
                    self.assertEqual(self.core['get_surprise_points'](curr, category, '2026-09-06'), 0)

    def test_pmi_preserves_month_formats_equal_weight_and_age_limits(self):
        pair = self.core['get_all_pmi_data']()['USD']
        for ref in ('Aug/26', 'Aug/2026', 'Aug 2026', '2026-08', '08/2026', '2026-08-31',
                    pd.Timestamp('2026-08-01')):
            with self.subTest(ref=ref):
                row = {**pair, 'm_ref': ref, 'm_last': 48, 's_last': 56}
                self.core['get_all_pmi_data'] = lambda *args, **kwargs: {'USD': row}
                details = self.score()[4]
                self.assertEqual(details['PMI'], 20)
                self.assertEqual(details['_completeness'], 100)
                self.assertEqual(details['_freshness']['PMI'], 'FRESH')
                self.assertEqual(self.core['get_composite_pmi_score']('USD', '2026-09-06'),
                                 (52, 48, 56, 'Fixture M'))
        row = {**pair, 'm_ref': 'Jun/26', 's_ref': '2026-06-30', 'm_last': 100}
        self.core['get_all_pmi_data'] = lambda *args, **kwargs: {'USD': row}
        self.assertEqual(self.score()[4]['_freshness']['PMI'], 'AGING')
        self.assertEqual(self.score()[4]['PMI'], 100)
        self.assertEqual(self.core['get_composite_pmi_score']('USD', '2026-09-27')[0], 77.5)
        self.assertIsNone(self.core['get_composite_pmi_score']('USD', '2026-09-28')[0])
        self.assertIsNone(self.core['get_composite_pmi_score']('USD', '2026-09-29')[0])

    def test_pmi_context_uses_only_valid_pairs_and_no_unrelated_proxies(self):
        from unittest.mock import Mock
        names = {'detect_market_regime', 'compute_macro_momentum', 'compute_correction_score',
                 'get_china_pmi_fred', 'get_oil_price', 'get_milk_price'}
        tree = ast.parse(Path(__file__).with_name('app.py').read_text())
        nodes = [n for n in tree.body if isinstance(n, ast.FunctionDef) and n.name in names]
        ns = self.core
        exec(compile(ast.Module(body=nodes, type_ignores=[]), '<context>', 'exec'), ns)
        ns.update(get_vix_value=lambda *_: 18., get_latest_cot_percentile=lambda *_: 50.,
                  get_cpi_yoy_value=lambda *_: 2., get_gdp_yoy_value=lambda *_: .2,
                  get_unemployment_value=lambda *_: 6., YIELD_SERIES={'USD': 'DGS2'},
                  get_fred_data_historical=Mock(return_value=(None, None, False)))
        row = dict(m_last=44., m_prev=45., m_ref='Aug/26', s_last=46., s_ref='Jul/26',
                   m_src='Fixture M', s_src='Fixture S')
        ns['get_all_pmi_data'] = lambda *a, **k: {'USD': row}
        self.assertEqual(ns['detect_market_regime']('USD', '2026-09-06'), 'Unbekannt (Kontext unvollständig)')
        ns['get_fred_data_historical'].assert_not_called()
        self.assertEqual(ns['compute_macro_momentum']('USD', '2026-09-06'), 0)
        row['s_ref'] = '2026-08-31'
        self.assertEqual(ns['detect_market_regime']('USD', '2026-09-06'), 'Growth')
        obs = ns['_pmi_observation']('USD', '2026-09-06')
        self.assertEqual((obs['date'], obs['m_ref'], obs['s_ref']), ('2026-08-01',) * 3)
        self.assertEqual((obs['unit'], obs['frequency']), ('index', 'monthly'))
        self.assertNotIn('m_prev', obs)
        ns['get_fred_data_historical'].reset_mock()
        for code in ('AUD', 'CAD', 'NZD'):
            self.assertEqual(ns['compute_correction_score'](code, '2026-09-06'), 0)
        ns['get_fred_data_historical'].assert_not_called()
        trends = ns['get_series_trend_points'] = Mock(return_value=10.)
        surprises = ns['get_surprise_points'] = Mock(return_value=5.)
        details = self.score()[4]
        self.assertEqual(details['_trend_details']['pmi_trend'], 0)
        self.assertNotIn('MANEMP', [call.args[0] for call in trends.call_args_list])
        self.assertNotIn('Wachstum', [call.args[1] for call in surprises.call_args_list])

    def test_monthly_age_boundaries_and_badges(self):
        freshness = self.core['observation_freshness']
        self.assertEqual(freshness('Jun/26', '2026-08-14', 45, 90, True), 'FRESH')
        self.assertEqual(freshness('Jun/26', '2026-08-15', 45, 90, True), 'AGING')
        self.assertEqual(freshness('Jun/26', '2026-09-28', 45, 90, True), 'AGING')
        self.assertEqual(freshness('Jun/26', '2026-09-29', 45, 90, True), 'STALE')
        self.assertEqual(self.core['normalized_freshness']('🟢 FRESH (PIT_LIMITED)'), 'FRESH')
        self.assertEqual(self.core['normalized_freshness']('🟡 AGING'), 'AGING')

    def test_context_cannot_change_base(self):
        baseline = self.score()[2]
        self.core['get_series_trend_points'] = lambda *args, **kwargs: 15
        self.core['get_surprise_points'] = lambda *args, **kwargs: 20
        self.core['compute_correction_score'] = lambda *args: 10
        final, _, base, _, details = self.score()
        self.assertEqual(base, baseline)
        self.assertGreater(final, base)
        self.assertGreater(details['_trend_score'], 0)

    def test_live_surprise_without_release_is_zero(self):
        for curr in ('USD', 'EUR', 'GBP', 'JPY', 'CHF', 'CAD', 'AUD', 'NZD'):
            for factor in ('Geldpolitik', 'Inflation', 'Arbeitsmarkt', 'Wachstum'):
                self.assertEqual(self.core['get_surprise_points'](curr, factor, '2026-09-06'), 0)

    def test_pair_thresholds_and_reverse_symmetry(self):
        for divergence, signal in ((50, 'SB'), (49.99, 'MB'), (20, 'MB'), (19.99, 'NT'), (-19.99, 'NT'), (-20, 'MS'), (-49.99, 'MS'), (-50, 'SS')):
            def scores(curr, *args):
                return 0, 'Normal', divergence if curr == 'USD' else 0, 0, {**dict.fromkeys(('Geldpolitik','Inflation','Arbeitsmarkt','PMI','GDP'), 0.0), '_live_checked': True, '_completeness': 100}
            self.core['compute_currency_professional_score_and_regime'] = scores
            self.assertEqual(self.core['get_pair_signal_and_badge']('USD', 'EUR')[3], signal)
            self.assertEqual(self.core['get_pair_signal_and_badge']('EUR', 'USD')[2], -divergence)
        self.core['compute_currency_professional_score_and_regime'] = lambda *args: (None, 'Normal', None, 0, {'_completeness': 45})
        self.assertIsNone(self.core['get_pair_signal_and_badge']('USD', 'EUR')[2])

    def test_pair_requires_complete_both_sides_but_currency_keeps_original_gate(self):
        complete={**dict.fromkeys(('Geldpolitik','Inflation','Arbeitsmarkt','PMI','GDP'), 0.0), '_live_checked': True, '_completeness':100}
        for missing_side in ('USD','EUR'):
            for coverage in (0, 50, 65, 75, 95, 99.99):
                def score(curr, *args):
                    details=dict(complete)
                    if curr==missing_side: details['_completeness']=coverage
                    return 30,'Normal',30 if curr=='USD' else 0,0,details
                self.core['compute_currency_professional_score_and_regime']=score
                self.assertIsNone(self.core['get_pair_signal_and_badge']('USD','EUR')[2])
        broken=dict(complete, PMI=None)
        self.assertFalse(self.core['pair_core_is_complete'](broken))
        self.assertFalse(self.core['pair_core_is_complete']({}))
        self.assertTrue(self.core['pair_core_is_complete'](complete))

    def live_pair_fixture(self):
        import live_data as live
        now = datetime(2026, 9, 12, 12, tzinfo=timezone.utc)
        dataset = {'model_version': live.MODEL, 'completed_at': now.isoformat(), 'currencies': {}}
        for curr in ('EUR', 'USD'):
            dataset['currencies'][curr] = {
                factor: {'factor': factor, 'score': 40.0 if curr == 'EUR' and factor == 'Geldpolitik' else 0.0,
                         'validation': 'VALID', 'freshness': 'FRESH', 'checked_at': now.isoformat(),
                         'expires_at': (now + timedelta(minutes=30)).isoformat(),
                         'observation': {'date': '2026-09-12', 'value': 2.0,
                                         'policy_rate': 2.0, 'yield_2y': 2.0}}
                for factor in live.FACTORS}
            for name in ('GDP', 'Inflation', 'Arbeitsmarkt'):
                if curr == 'EUR' or name == 'GDP':
                    dataset['currencies'][curr][name]['observation']['checked_at'] = now.isoformat()
            dataset['currencies'][curr]['PMI']['observation'] = dict(
                m_ref='2026-08-01', s_ref='2026-08-01', date='2026-08-01',
                m_last=48., s_last=52., value=50., frequency='monthly', unit='index',
                m_src='Manufacturing fixture', s_src='Services fixture')
        # Match the monetary scores to same-day nominal two-year contracts.
        from official_yields import TREASURY_SOURCE, TREASURY_XML_URL
        dataset['currencies']['USD']['Geldpolitik']['observation'].update(
            date='2026-09-11', policy_rate=3.0, yield_2y=3.0, frequency='daily', unit='percent per annum',
            source=TREASURY_SOURCE, series_id='BC_2YEAR (FRED equivalent DGS2)',
            source_url=TREASURY_XML_URL + '?data=daily_treasury_yield_curve')
        dataset['currencies']['EUR']['Geldpolitik']['observation'].update(
            date='2026-09-11', policy_rate=4.2, yield_2y=4.2, frequency='daily', unit='percent per annum',
            source='Bundesbank (Germany 2Y benchmark; BBSSY.D.REN.EUR.A610.000000WT0202.A)',
            series_id='BBSSY.D.REN.EUR.A610.000000WT0202.A',
            source_url='https://api.statistiken.bundesbank.de/rest/data/BBSSY/D.REN.EUR.A610.000000WT0202.A')
        # September HICP was not published at this fixture's September 12
        # clock. Use the preceding reference month; pair arithmetic is unchanged.
        dataset['currencies']['EUR']['Inflation']['observation']['date'] = '2026-08-01'
        # USD CPI and labor need actual release-period proof, even in the
        # synthetic pair arithmetic fixture. Their factor scores stay frozen.
        for factor, series, published, due, url in (
            ('Inflation', 'CPIAUCNS', '2026-09-11T12:30:00+00:00',
             '2026-10-14T12:30:00+00:00', 'cpi_09112026.pdf'),
            ('Arbeitsmarkt', 'UNRATE', '2026-09-04T12:30:00+00:00',
             '2026-10-02T12:30:00+00:00', 'empsit_09042026.pdf'),
        ):
            record = dataset['currencies']['USD'][factor]
            record.update(published_at=published, next_due_at=due)
            record['observation'].update(date='2026-08-01', series_id=series,
                bls_release_period='2026-08',
                bls_release_url='https://www.dol.gov/newsroom/economicdata/' + url)
        self.core.update(live_data=live, use_live_core_cache=lambda *args: True)
        return live, now, dataset

    def test_in_memory_survey_hold_blocks_otherwise_complete_pair(self):
        live, now, dataset = self.live_pair_fixture()
        with patch.object(live, 'load', return_value=dataset), patch.object(live, 'now_utc', return_value=now):
            for curr in ('EUR', 'USD'):
                details = live.details(curr)
                self.assertEqual(details['_missing'], ['PMI'])
                self.assertEqual(details['_completeness'], 80)
            self.assertIsNone(self.core['get_pair_signal_and_badge']('EUR', 'USD')[2])

    @patch("live_data.publication_hold", return_value=None)  # Simulate licensed surveys.
    def test_live_pair_cannot_combine_opposite_incomplete_collector_runs(self, _licensed):
        live, now, first = self.live_pair_fixture()
        second = copy.deepcopy(first)
        first['currencies']['USD']['PMI']['validation'] = 'UNAVAILABLE'
        second['currencies']['EUR']['PMI']['validation'] = 'UNAVAILABLE'
        for dataset in (first, second):
            self.assertFalse(all(self.core['pair_core_is_complete'](live.details(curr, now=now, data=dataset))
                                 for curr in ('EUR', 'USD')))
        with patch.object(live, 'load', side_effect=[first, second]) as loader, \
                patch.object(live, 'now_utc', return_value=now):
            self.assertIsNone(self.core['get_pair_signal_and_badge']('EUR', 'USD')[2])
        loader.assert_called_once_with()

    @patch("live_data.publication_hold", return_value=None)  # Simulate licensed surveys.
    def test_live_pair_frozen_weights_and_one_expiry_clock(self, _licensed):
        live, now, dataset = self.live_pair_fixture()
        expires = now + timedelta(minutes=30)
        before = expires - timedelta(microseconds=1)
        for weights in (None, {'Geldpolitik': 0, 'PMI': 1000, 'Correction': 1000}):
            with patch.object(live, 'load', return_value=dataset) as loader, \
                    patch.object(live, 'now_utc', side_effect=[before, expires]) as clock, \
                    patch.object(live, 'details', wraps=live.details) as reader:
                result = self.core['get_pair_signal_and_badge']('EUR', 'USD', weights)
            self.assertEqual(result[2:], (14.0, 'NT'))
            loader.assert_called_once_with()
            clock.assert_called_once_with()
            self.assertEqual(len(reader.call_args_list), 2)
            for call in reader.call_args_list:
                self.assertIs(call.kwargs['data'], dataset)
                self.assertEqual(call.kwargs['now'], before)
        with patch.object(live, 'load', return_value=dataset), \
                patch.object(live, 'now_utc', return_value=expires):
            self.assertIsNone(self.core['get_pair_signal_and_badge']('EUR', 'USD')[2])

    @patch("live_data.publication_hold", return_value=None)
    def test_missing_shared_clock_never_samples_each_currency_again(self, _licensed):
        live, now, dataset = self.live_pair_fixture()
        with patch.object(live, 'load', return_value=dataset), \
                patch.object(live, 'now_utc', side_effect=[None, now, now]) as clock:
            self.assertIsNone(self.core['get_pair_signal_and_badge']('EUR', 'USD')[2])
            clock.assert_called_once_with()

    def actual_macro_loader(self):
        # Restore just this production function after fixture stubbing.
        tree = ast.parse(Path(__file__).with_name('app.py').read_text())
        node = next(n for n in tree.body if isinstance(n, ast.FunctionDef) and n.name == 'get_macro_observation_details')
        exec(compile(ast.Module(body=[node], type_ignores=[]), '<macro-loader>', 'exec'), self.core)
        return self.core['get_macro_observation_details']

    def test_no_current_annual_fallback_when_fred_unavailable(self):
        loader = self.actual_macro_loader()
        self.core['get_worldbank_data_historical'] = fail
        result = loader('USD', 'Arbeitsmarkt')
        self.assertIsNone(result['value'])
        self.assertEqual(result['source'], 'UNAVAILABLE')
        self.assertEqual(result['freshness'], 'UNAVAILABLE')

    def test_historical_period_is_not_a_release_or_a_policy_decision(self):
        from unittest.mock import Mock
        self.actual_macro_loader()
        names = ('get_fred_data', 'get_worldbank_data_historical', 'get_verified_policy_rate',
                 'get_genuine_2y_yield_historical')
        for name in names:
            self.core[name] = Mock(side_effect=AssertionError('No current input for a historical date'))
        factors = ('Arbeitsmarkt', 'GDP', 'Geldpolitik')
        for curr in self.core['GDP_SERIES']:
            for day in ('2020-07-02', '2020-07-31', '2020-10-01', '2099-01-01'):
                with self.subTest(currency=curr, target=day):
                    row = self.core['compute_currency_details'](
                        curr, day, include_context=False, factors_to_refresh=factors)
                    self.assertEqual(row['_completeness'], 0)
                    for factor in factors:
                        self.assertIsNone(row[factor])
                        self.assertEqual(row['_freshness'][factor], 'PIT_UNAVAILABLE')
        for name in names:
            self.core[name].assert_not_called()

    def test_historical_trends_and_scalars_cannot_restore_the_revision(self):
        from unittest.mock import Mock
        tree = ast.parse(Path(__file__).with_name('app.py').read_text())
        names = {'get_series_trend_points', 'get_fred_data_historical', 'compute_macro_momentum'}
        nodes = [n for n in tree.body if isinstance(n, ast.FunctionDef) and n.name in names]
        for node in nodes:
            node.decorator_list = []
        exec(compile(ast.Module(body=nodes, type_ignores=[]), '<macro-trends>', 'exec'), self.core)
        self.core['get_fred_data'] = Mock()
        for series in ('UNRATE', 'GDPC1'):
            for day in ('2020-07-02', datetime.now().date().isoformat()):
                self.assertEqual(self.core['get_fred_data_historical'](series, day, 'offline'),
                                 (None, None, False))
        for curr in self.core['GDP_SERIES']:
            for key in ('GDP_SERIES', 'UNEMP_SERIES'):
                self.assertIsNone(self.core['get_series_trend_points'](self.core[key][curr], '2020-07-02'))
            self.assertEqual(self.core['compute_macro_momentum'](curr, '2020-07-02'), 0.0)
        self.core['get_fred_data'].assert_not_called()

    def test_forward_requires_matched_discount_factors_and_no_policy_proxy(self):
        tree = ast.parse(Path(__file__).with_name('app.py').read_text())
        names = {'get_forward_rates_data', 'get_forward_rate_signal', 'get_historical_forward_rates'}
        nodes = [n for n in tree.body if isinstance(n, ast.FunctionDef) and n.name in names]
        scope = dict(pd=pd)
        exec(compile(ast.Module(body=nodes, type_ignores=[]), '<forward>', 'exec'), scope)
        for day in (None, '2020-07-02', 'invalid'):
            row = scope['get_forward_rates_data']('USD', day)
            for field in ('policy_rate', 'y2_yield', 'ois_rate', 'implied_forward', 'expected_change'):
                self.assertIsNone(row[field])
            self.assertEqual(scope['get_forward_rate_signal']('EUR', 'USD', day)[:2], ('N/A', None))
        self.assertTrue(scope['get_historical_forward_rates']('USD').empty)

    def test_retrospective_age_cannot_supply_a_live_value(self):
        loader = self.actual_macro_loader()
        data = pd.DataFrame({'date': pd.to_datetime(['2020-01-01']), 'value': [4.0]})
        result = loader('USD', 'Arbeitsmarkt', '2026-09-06', research_frame=data)
        self.assertIsNone(result['value'])
        self.assertIsNone(result['retrospective_value'])
        self.assertEqual(result['date'], '2020-01-01')
        self.assertEqual(result['source'], 'Offline')
        self.assertEqual(result['reference_freshness'], 'STALE')
        with self.assertRaises(ValueError):
            loader('USD', 'Arbeitsmarkt', research_frame=data)

    def test_gdp_yoy_uses_matching_year_not_four_unordered_rows(self):
        loader = self.actual_macro_loader()
        data = pd.DataFrame({'date': pd.to_datetime(['2026-04-01', '2025-07-01', '2025-04-01', '2026-01-01', '2025-10-01']), 'value': [103, 100, 100, 102, 101]})
        result = loader('USD', 'GDP', '2026-09-06', research_frame=data)
        self.assertAlmostEqual(result['retrospective_value'], 3)
        self.assertIsNone(result['value'])
        self.assertEqual(result['date'], '2026-04-01')
        self.assertEqual(result['reference_freshness'], 'AGING')
        self.assertEqual(result['freshness'], 'PIT_UNAVAILABLE')
        data.drop(data[data['date'] == pd.Timestamp('2025-04-01')].index, inplace=True)
        self.assertIsNone(loader('USD', 'GDP', '2026-09-06', research_frame=data)['retrospective_value'])

    def test_nzd_historical_gdp_keeps_yoy_arithmetic_offline_only(self):
        loader = self.actual_macro_loader()
        data = pd.DataFrame({'date': pd.to_datetime(['2026-04-01']), 'value': [2.1]})
        result = loader('NZD', 'GDP', '2026-09-06', research_frame=data)
        self.assertEqual(result['source'], 'Offline')
        self.assertIsNone(result['value'])
        self.assertAlmostEqual(result['retrospective_value'], 2.1)
        self.assertEqual(result['date'], '2026-04-01')

    def test_no_fabricated_backtest_or_stale_version_ui(self):
        text = Path(__file__).with_name('app.py').read_text()
        ui = text[text.index('    # ----------------- TAB 13:'):]
        for fabricated in ('64.3%', '1.42', '1.85', 'erfolgreich ausgeführt', '100% auf Point-in-Time'):
            self.assertNotIn(fabricated, ui)
        # No simulated backtest, including an apparently actionable placeholder.
        self.assertNotIn('btn_run_bt_lab', ui)
        self.assertNotIn('Backtest starten', ui)
        self.assertIn('render_history_comparison(st, base_curr, quote_curr)', ui)
        self.assertIn('keine Handelssimulation', ui)
        self.assertNotIn('CORE_V2_2_2026_08', text)


if __name__ == '__main__':
    unittest.main()
