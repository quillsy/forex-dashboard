import ast
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from io import BytesIO
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch
import openpyxl
import requests
import live_data
from official_macro import *

NOW = '2026-09-12T12:00:00+00:00'
RELEASE = '''<p>EMBARGOED UNTIL RELEASE AT 8:30 a.m. EDT, Wednesday, August 26, 2026</p>
<p>Real gross domestic product (GDP) increased at an annual rate of 1.5 percent in the second quarter of 2026, according to the second estimate</p>
<p>Next release: September 30, 2026, at 8:30 a.m. EDT</p>'''

# Minimal tag boundary observed in the official 25 November release. No raw
# page, contact information or current original workbook is included here.
CURRENT_RELEASE_URL = 'https://www.bea.gov/news/2026/gdp-second-estimate-and-corporate-profits-3rd-quarter-2026'
CURRENT_RELEASE = '''<p>EMBARGOED UNTIL RELEASE AT 8:30 a.m. EST, Wednesday, November 25, 2026</p>
<p><strong>Real gross domestic product (GDP</strong>) increased at an annual rate of 4.3 percent in the third quarter of 2026, according to the second estimate</p>
<p>Next release: December 23, 2026, at 8:30 a.m. EST</p>'''
CURRENT_NOW = datetime(2026, 12, 6, 14, 35, 57, tzinfo=timezone.utc)


def workbook():
    w = openpyxl.Workbook()
    s = w.active
    s.title = 'T10106-Q'
    for row in [
        ['Table 1.1.6. Real Gross Domestic Product, Chained Dollars'],
        ['[Millions of chained (2017) dollars] Seasonally adjusted at annual rates'],
        ['Quarterly data from 2025Q1 to 2026Q2'], ['Bureau of Economic Analysis'],
        ['Data published August 26, 2026'], ['File created Aug 25 2026 11:05AM'], [],
        ['Line', None, None, '2025Q1', '2025Q2', '2025Q3', '2025Q4', '2026Q1', '2026Q2'],
        ['1', '    Gross domestic product', 'A191RX', 23548210, 23770976, 24026834, 24055749, 24180419, 24269613],
    ]:
        s.append(row)
    return w


def content(w):
    f = BytesIO(); w.save(f); return f.getvalue()


def synthetic_current_workbook():
    # Deliberately synthetic: same-vintage YoY is 2.5%, while annualized QoQ is
    # 4.3%. This tests software flow, not current BEA levels or a live GDP value.
    w = workbook()
    s = w.active
    s['A3'] = 'Quarterly data from 2025Q2 to 2026Q3'
    s['A5'] = 'Data published November 25, 2026'
    s['A6'] = 'Synthetic test fixture; not an original BEA workbook'
    for column, period, level in zip(range(4, 10),
            ('2025Q2', '2025Q3', '2025Q4', '2026Q1', '2026Q2', '2026Q3'),
            (99, 100, 100.3, 100.5, 102.5 / 1.043 ** .25, 102.5)):
        s.cell(8, column, period)
        s.cell(9, column, level)
    return w


class BEAOfflineSession:
    exceptions = requests.exceptions

    def __init__(self, release=CURRENT_RELEASE, workbook_bytes=None):
        landing = '<a href="' + CURRENT_RELEASE_URL + '">Current Release</a>'
        self.payloads = [(BEA_GDP_PAGE, landing.encode()),
                         (CURRENT_RELEASE_URL, release.encode()),
                         (BEA_GDP_WORKBOOK, workbook_bytes if workbook_bytes is not None
                          else content(synthetic_current_workbook()))]
        self.calls = []

    def get(self, url, **kwargs):
        expected_url, payload = self.payloads[len(self.calls)]
        if url != expected_url or kwargs != {'timeout': 30}:
            raise AssertionError('Unexpected BEA request')
        self.calls.append(url)
        response = requests.Response()
        response.status_code, response.url, response.encoding = 200, url, 'utf-8'
        response._content = payload
        return response


class BEATests(unittest.TestCase):
    def test_tag_split_headline_preserves_release_contract_checks(self):
        release = parse_bea_gdp_release(CURRENT_RELEASE, now=CURRENT_NOW)
        self.assertEqual(release, {'release_stage': 'second', 'period': '2026Q3',
            'published_at': '2026-11-25T13:30:00+00:00',
            'next_due_at': '2026-12-23T13:30:00+00:00', 'annualized_qoq': 4.3})
        for html, now, error in (
                (CURRENT_RELEASE.replace('(GDP</strong>)', '(GDPX</strong>)'), CURRENT_NOW, 'SCHEMA_INVALID'),
                (CURRENT_RELEASE + CURRENT_RELEASE.splitlines()[1].replace('4.3 percent', '4.2 percent'), CURRENT_NOW, 'SCHEMA_INVALID'),
                (CURRENT_RELEASE + '<p>according to the third estimate</p>', CURRENT_NOW, 'STAGE_CONFLICT'),
                (CURRENT_RELEASE, '2026-11-25T13:29:59Z', 'NOT_CURRENT'),
                (CURRENT_RELEASE, release['next_due_at'], 'NOT_CURRENT'),
                (CURRENT_RELEASE.replace('third quarter', 'fourth quarter'), CURRENT_NOW, 'FUTURE_QUARTER')):
            with self.subTest(error=error, now=now), self.assertRaisesRegex(ValueError, error):
                parse_bea_gdp_release(html, now=now)

    def test_tag_split_release_flows_through_app_collector_and_invalidates_old_data(self):
        from test_core_regressions import load_core
        for failure in ('release', 'workbook'):
            with self.subTest(failure=failure), tempfile.TemporaryDirectory() as folder:
                clock = [CURRENT_NOW]
                class Clock(datetime):
                    @classmethod
                    def now(cls, tz=None):
                        return clock[0].astimezone(tz) if tz else clock[0].replace(tzinfo=None)
                core = load_core()
                # Restore the real route: load_core normally stubs observations.
                tree = ast.parse(Path(__file__).with_name('app.py').read_text())
                route = next(n for n in tree.body if isinstance(n, ast.FunctionDef)
                             and n.name == 'get_macro_observation_details')
                route.decorator_list = []
                exec(compile(ast.Module(body=[route], type_ignores=[]), '<bea-route>', 'exec'), core)
                transport = BEAOfflineSession()
                core.update(datetime=Clock, requests=transport)
                app = SimpleNamespace(FRED_KEY=None, requests=transport,
                                      compute_currency_details=core['compute_currency_details'])
                path = Path(folder) / 'live.json'
                with patch('official_macro.datetime', Clock), \
                     patch.object(live_data, 'now_utc', side_effect=lambda: clock[0]), \
                     patch.object(live_data, 'CURRENCIES', ('USD',)), \
                     patch.object(live_data, 'FACTORS', {'GDP': live_data.FACTORS['GDP']}):
                    live_data.collect(app, path)
                    batch = live_data.load(path)
                    row = batch['currencies']['USD']['GDP']
                    self.assertEqual(transport.calls, [BEA_GDP_PAGE, CURRENT_RELEASE_URL, BEA_GDP_WORKBOOK])
                    self.assertEqual(row['validation'], 'VALID')
                    self.assertAlmostEqual(row['observation']['value'], 2.5)
                    self.assertNotAlmostEqual(row['observation']['value'], 4.3)
                    self.assertAlmostEqual(row['score'], 100.0 / 1.5)
                    expected = {'date': '2026-09-30', 'reference_period': '2026-Q3',
                        'series_id': 'BEA:T10106-Q:A191RX:YoY', 'frequency': 'quarterly',
                        'unit': 'percent YoY', 'seasonal_adjustment': 'SAAR',
                        'source': 'BEA', 'source_url': BEA_GDP_WORKBOOK,
                        'publication_basis': CURRENT_RELEASE_URL, 'release_stage': 'second',
                        'is_estimate': True, 'needs_hourly_check': True,
                        'checked_at': CURRENT_NOW.isoformat(),
                        'license': 'Public domain; source attribution requested',
                        'transformation': 'Same-vintage real SAAR level / same quarter previous year - 1',
                        'published_at': '2026-11-25T13:30:00+00:00',
                        'next_due_at': '2026-12-23T13:30:00+00:00'}
                    for key, value in expected.items():
                        self.assertEqual(row['observation'][key], value, key)
                    self.assertEqual(row['published_at'], expected['published_at'])
                    self.assertEqual(row['next_due_at'], expected['next_due_at'])
                    self.assertTrue(live_data.eligible(row, clock[0], 'GDP', 'USD')[0])
                    details = live_data.details('USD', now=clock[0], data=batch)
                    self.assertFalse(core['pair_core_is_complete'](details))
                    self.assertFalse(live_data.eligible(row, clock[0] + timedelta(hours=1), 'GDP', 'USD')[0])
                    self.assertFalse(live_data.eligible(row, datetime.fromisoformat(expected['next_due_at']), 'GDP', 'USD')[0])
                    # A newly invalid release or workbook must revoke the old
                    # score rather than be treated as a temporary HTTP outage.
                    clock[0] += timedelta(hours=1)
                    bad_book = synthetic_current_workbook()
                    bad_book.active['A5'] = 'Data published November 24, 2026'
                    transport = BEAOfflineSession(
                        CURRENT_RELEASE.replace('(GDP</strong>)', '(GDPX</strong>)')
                        if failure == 'release' else CURRENT_RELEASE,
                        content(bad_book))
                    core['requests'] = app.requests = transport
                    live_data.collect(app, path)
                    invalid = live_data.load(path)['currencies']['USD']['GDP']
                    self.assertEqual(len(transport.calls), 2 if failure == 'release' else 3)
                    self.assertEqual(invalid['validation'], 'UNVERIFIED')
                    self.assertIsNone(invalid['score'])
                    self.assertIsNone(invalid['observation']['value'])
                    self.assertNotIn('last_error', invalid)
                    self.assertFalse(live_data.eligible(invalid, clock[0], 'GDP', 'USD')[0])

    def test_actual_levels_yoy_and_release(self):
        r = parse_bea_gdp(content(workbook()), parse_bea_gdp_release(RELEASE, now=NOW), now=NOW)
        self.assertAlmostEqual(r['value'], 2.097671547016011)
        self.assertEqual(r['next_due_at'], '2026-09-30T12:30:00+00:00')
        self.assertEqual(r['published_at'], '2026-08-26T12:30:00+00:00')
        self.assertTrue(r['needs_hourly_check'])
        self.assertEqual(r['release_stage'], 'second')
        self.assertTrue(r['is_estimate'])

    def test_unit_vintage_missing_quarter_boolean_and_wrong_series(self):
        for cell, val in [('A2', 'Current dollars'), ('A5', 'Data published July 30, 2026'),
                          ('F8', '2025Q2'), ('I8', '2026Q3'), ('E9', None), ('I9', True), ('C9', 'OTHER')]:
            with self.subTest(cell=cell, val=val):
                w = workbook(); w.active[cell] = val
                with self.assertRaises(ValueError):
                    parse_bea_gdp(content(w), parse_bea_gdp_release(RELEASE, now=NOW), now=NOW)

    def test_headline_conflict_same_period_blocks(self):
        release = parse_bea_gdp_release(RELEASE.replace('1.5 percent', '2.0 percent'), now=NOW)
        with self.assertRaisesRegex(ValueError, 'HEADLINE_CONFLICT'):
            parse_bea_gdp(content(workbook()), release, now=NOW)

    def test_future_overdue_ambiguous_or_timezone_bad(self):
        for html, now in [(RELEASE, '2026-08-25T12:00:00Z'), (RELEASE, '2026-09-30T12:30:00Z'),
                          (RELEASE.replace('EDT', 'EST'), NOW), (RELEASE + RELEASE, NOW),
                          (RELEASE.replace('second quarter', 'fourth quarter'), NOW)]:
            with self.assertRaises(ValueError):
                parse_bea_gdp_release(html, now=now)

    def test_release_boundary_exact_and_revised_vintage(self):
        release = parse_bea_gdp_release(RELEASE, now=NOW)
        self.assertEqual(parse_bea_gdp(content(workbook()), release, now=release['published_at'])['date'], '2026-06-30')
        with self.assertRaisesRegex(ValueError, 'NOT_CURRENT'):
            parse_bea_gdp(content(workbook()), release, now=release['next_due_at'])
        w = workbook(); w.active['A5'] = 'Data published August 27, 2026'
        with self.assertRaisesRegex(ValueError, 'VINTAGE_CONFLICT'):
            parse_bea_gdp(content(w), release, now=NOW)

    def test_duplicate_series_missing_prior_year_and_wrong_frequency(self):
        release = parse_bea_gdp_release(RELEASE, now=NOW)
        w = workbook(); w.active.append([1, 'Gross domestic product', 'A191RX', 1])
        with self.assertRaisesRegex(ValueError, 'SERIES_INVALID'):
            parse_bea_gdp(content(w), release, now=NOW)
        w = workbook(); w.active.delete_cols(4, 2)
        with self.assertRaisesRegex(ValueError, 'LEVEL_INVALID'):
            parse_bea_gdp(content(w), release, now=NOW)
        w = workbook(); w.active.title = 'T10106-A'
        with self.assertRaisesRegex(ValueError, 'SCHEMA_INVALID'):
            parse_bea_gdp(content(w), release, now=NOW)

    def test_release_stage_conflict(self):
        with self.assertRaisesRegex(ValueError, 'STAGE_CONFLICT'):
            parse_bea_gdp_release(RELEASE + '<p>according to the third estimate</p>', now=NOW)

    def test_discovery_and_transport(self):
        url = 'https://www.bea.gov/news/2026/gdp-second-estimate-and-corporate-profits-2nd-quarter-2026'
        landing = '<a href="'+url+'">Current Release</a><a href="#collapseCurrent">Current Release</a>'
        self.assertEqual(discover_bea_gdp_release(landing), url)
        with self.assertRaises(ValueError):
            discover_bea_gdp_release(landing.replace('www.bea.gov', 'evil.test'))
        session = Mock()
        responses = [Mock(text=landing), Mock(text=RELEASE), Mock(content=content(workbook()))]
        session.get.side_effect = responses
        self.assertEqual(fetch_bea_gdp(now=NOW, session=session)['date'], '2026-06-30')
        self.assertEqual(session.get.call_count, 3)
        session.get.side_effect = requests.Timeout('offline')
        with self.assertRaises(requests.Timeout):
            fetch_bea_gdp(now=NOW, session=session)

if __name__ == '__main__':
    unittest.main()
