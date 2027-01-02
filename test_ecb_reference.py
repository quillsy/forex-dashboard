"""Synthetic ECB EXR fixtures, never used by the dashboard as observations."""
import hashlib
import unittest
from unittest.mock import MagicMock, patch
from datetime import datetime

from ecb_reference import ECB_URL, parse_reference_csv, render_reference


FRIDAY = '2026-12-11'
NOW = datetime.fromisoformat('2026-12-11T15:15:00+00:00')
CODES = ('AUD', 'GBP', 'USD', 'CAD', 'JPY', 'CHF', 'NZD')


def fixture(day=FRIDAY, codes=CODES):
    head = ('KEY,FREQ,CURRENCY,CURRENCY_DENOM,EXR_TYPE,EXR_SUFFIX,TIME_PERIOD,'
            'OBS_VALUE,OBS_STATUS,OBS_CONF,UNIT,UNIT_MULT,DECIMALS,TITLE\r\n')
    return (head + ''.join(
        f'EXR.D.{c}.EUR.SP00.A,D,{c},EUR,SP00,A,{day},1.2300,A,F,{c},0,4,"Synthetic, test"\r\n'
        for c in codes)).encode()


def parse(raw, retrieved=NOW, now=NOW):
    return parse_reference_csv(raw, retrieved_at=retrieved, now=now)


class ECBReferenceTests(unittest.TestCase):
    def test_nonexistent_wall_time_and_invalid_offsets(self):
        from datetime import timedelta, timezone
        from zoneinfo import ZoneInfo
        for bad in (datetime(2026, 3, 29, 2, 30, tzinfo=ZoneInfo('Europe/Berlin')),
                    NOW.replace(tzinfo=timezone(timedelta(seconds=30))),
                    NOW.replace(tzinfo=timezone(timedelta(hours=15)))):
            for retrieved, now in ((bad, bad), (NOW, bad), (bad, NOW)):
                with self.subTest(retrieved=retrieved, now=now), self.assertRaises(ValueError):
                    parse(fixture('2026-03-27' if bad.month == 3 else FRIDAY), retrieved, now)

    def test_exact_value_order_provenance_and_isolation(self):
        raw = b'\xef\xbb\xbf' + fixture().replace(b'1.2300,A,F,JPY,0,4', b'123.45,A,F,JPY,0,2')
        result = parse(raw)
        self.assertEqual(list(result['rates']), ['USD', 'GBP', 'JPY', 'CHF', 'CAD', 'AUD', 'NZD'])
        self.assertEqual(result['rates']['JPY'], '123.45')
        self.assertEqual(result['rates']['GBP'], '1.2300')
        self.assertEqual(result['period'], FRIDAY)
        self.assertEqual(result['retrieved_at'], NOW.isoformat())
        self.assertEqual(result['source_sha256'], hashlib.sha256(raw).hexdigest())
        self.assertEqual(result['source_url'], ECB_URL)
        self.assertIs(result['core_eligible'], False)
        self.assertIsNone(result['signal'])
        self.assertNotIn('Synthetic', str(result))

    def test_reject_omitted_duplicate_or_unrequested_series(self):
        for codes in (CODES[:-1], CODES + ('USD',), CODES[:-1] + ('GBP',), CODES + ('EUR',), ()):
            with self.subTest(codes=codes), self.assertRaises(ValueError):
                parse(fixture(codes=codes))

    def test_reject_altered_key_dimensions_units_precision_or_status(self):
        for before, after in ((b'EXR.D.AUD', b'EXR.D.USD'), (b',D,AUD,', b',M,AUD,'),
                              (b',AUD,EUR,', b',AUD,USD,'), (b',SP00,A,', b',SP01,A,'),
                              (b',SP00,A,', b',SP00,E,'), (b',A,F,AUD,', b',E,F,AUD,'),
                              (b',A,F,AUD,', b',A,C,AUD,'), (b',AUD,0,4,', b',USD,0,4,'),
                              (b',AUD,0,4,', b',AUD,6,4,'), (b',AUD,0,4,', b',AUD,0,3,')):
            with self.subTest(after=after), self.assertRaises(ValueError):
                parse(fixture().replace(before, after, 1))

    def test_reject_invalid_values(self):
        for value in ('0', '0.0000', 'NaN', 'Inf', '1e9', ' 1', '-1', '+1', '', '١', '=2', '1.00001'):
            with self.subTest(value=value), self.assertRaises(ValueError):
                parse(fixture().replace(b'1.2300', value.encode(), 1))

    def test_reject_invalid_csv_and_avoid_echoing_untrusted_content(self):
        raw = fixture()
        for bad in (b'', None, 100, b'x' * 65537, b'\xff', raw + b'\x00', b'KEY,' + raw,
                    raw.replace(b'KEY,', b'_', 1), raw.replace(b',D,AUD,', b',AUD,', 1),
                    raw.replace(b',D,AUD,', b',D,D,AUD,', 1), raw[:-3],
                    raw.replace(b'1.2300', b'PRIVATE_INPUT', 1)):
            with self.assertRaises(ValueError) as err:
                parse(bad)
            self.assertNotIn('PRIVATE_INPUT', str(err.exception))

    def test_reject_mixed_future_stale_and_noncanonical_days(self):
        for day in ('2026-12-10', '2026-12-12', '20261211', '2026-12-11T12:00:00'):
            with self.subTest(day=day), self.assertRaises(ValueError):
                parse(fixture().replace(FRIDAY.encode(), day.encode(), 1))
        with self.assertRaises(ValueError):
            parse(fixture('2026-12-10'))

    def test_calendar_weekends_holidays_and_summer_time(self):
        for clock, expected in (('2026-12-14T14:59:59+00:00', FRIDAY),
                                ('2026-12-14T15:00:00+00:00', '2026-12-14'),
                                ('2026-04-06T16:30:00+02:00', '2026-04-02'),
                                ('2026-05-01T23:59:59+02:00', '2026-04-30'),
                                ('2026-05-14T14:00:00+00:00', '2026-05-14'),
                                ('2026-12-27T18:00:00+01:00', '2026-12-24'),
                                ('2027-01-03T17:00:00+01:00', '2026-12-31')):
            t = datetime.fromisoformat(clock)
            with self.subTest(clock=clock):
                self.assertEqual(parse(fixture(expected), t, t)['period'], expected)

    def test_cache_expiry_and_timestamp_validation(self):
        monday = datetime.fromisoformat('2026-12-14T16:00:00+01:00')
        self.assertEqual(parse(fixture(), NOW, datetime.fromisoformat('2026-12-12T05:30:00+00:00'))['period'], FRIDAY)
        for retrieved, now in ((NOW, monday), (monday, NOW), (NOW, NOW.replace(tzinfo=None)),
                               (NOW.replace(tzinfo=None), NOW), (None, NOW), (NOW, '')):
            with self.assertRaises(ValueError):
                parse(fixture(), retrieved, now)
        with self.assertRaises(ValueError):
            parse(fixture('2026-12-14'), NOW, monday)


class ReferencePanelTests(unittest.TestCase):
    def test_operator_access_requires_literal_true_before_any_ui(self):
        for flag in (1, 'true', [], None, False):
            ui = MagicMock()
            render_reference(ui, flag)
            self.assertEqual(ui.mock_calls, [])

    def test_unconfirmed_or_missing_input_never_parsed(self):
        for confirmed, raw, stamp in ((1, 'csv', 'time'), (False, 'csv', 'time'),
                                      (True, '', 'time'), (True, 'csv', '')):
            ui = MagicMock()
            ui.session_state = dict(ecb_reference_submit=True, ecb_reference_confirm=confirmed,
                                    ecb_reference_csv=raw, ecb_reference_time=stamp)
            with patch('ecb_reference.parse_reference_csv') as parser:
                render_reference(ui, True)
                parser.assert_not_called()
            ui.warning.assert_called_once()
            self.assertEqual(ui.session_state, {'ecb_reference_submit': True})
            ui.form.assert_called_once_with('ecb_reference_check', clear_on_submit=True)
            ui.file_uploader.assert_not_called()
            ui.download_button.assert_not_called()

    def test_bad_stamp_stale_csv_and_bad_input_never_echoed(self):
        for stamp, raw in (('2026-12-11T15:15:00', fixture()),
                           ('2026-12-11T15:15:00-00:00', fixture()),
                           ('2026-12-11T15:15:00+00:60', fixture()),
                           ('2026-12-11T15:16:00Z', fixture()),
                           ('2026-12-11T15:14:00Z', fixture('2026-12-10')),
                           ('2026-12-11T15:14:00Z', b'PRIVATE_INPUT')):
            ui = MagicMock()
            ui.session_state = dict(ecb_reference_submit=True, ecb_reference_confirm=True,
                                    ecb_reference_csv=raw.decode(), ecb_reference_time=stamp)
            with patch('ecb_reference._utcnow', return_value=NOW):
                render_reference(ui, True)
            ui.warning.assert_called_once()
            self.assertEqual(ui.session_state, {'ecb_reference_submit': True})
            self.assertNotIn('PRIVATE_INPUT', str(ui.mock_calls))
            self.assertNotIn('1.2300', str(ui.mock_calls))

    def test_real_streamlit_form_shows_transient_information_only(self):
        from streamlit.testing.v1 import AppTest
        code = ('import streamlit as st\nfrom ecb_reference import render_reference\n'
                'render_reference(st, True)')
        app = AppTest.from_string(code).run()
        self.assertFalse(app.exception)
        self.assertFalse(app.get('file_uploader'))
        self.assertFalse(app.get('download_button'))
        app.text_area(key='ecb_reference_csv').set_value(fixture().decode())
        app.text_input(key='ecb_reference_time').set_value('2026-12-11T16:14:00+01:00')
        app.checkbox(key='ecb_reference_confirm').check()
        with patch('ecb_reference._utcnow', return_value=NOW):
            app.button[0].click().run()
        self.assertFalse(app.exception)
        self.assertFalse(app.warning)
        self.assertIn('15:14:00 UTC', app.caption[-1].value)
        self.assertIn('EZB-Statistik', app.markdown[0].value)
        self.assertEqual(app.markdown[-1].value.count('1.2300'), 7)
        self.assertNotIn('Synthetic', app.markdown[-1].value)
        self.assertEqual(app.text_area[0].value, '')
        self.assertEqual(app.text_input[0].value, '')
        self.assertIs(app.checkbox[0].value, False)
        app.run()
        self.assertNotIn('1.2300', str([item.value for item in app.markdown]))
        app.text_area[0].set_value('PRIVATE_INPUT')
        app.text_input[0].set_value('2026-12-11T15:15:00Z')
        app.checkbox[0].check()
        with patch('ecb_reference._utcnow', return_value=NOW):
            app.button[0].click().run()
        self.assertFalse(app.exception)
        self.assertTrue(app.warning)
        self.assertEqual(app.session_state['ecb_reference_csv'], '')
        self.assertNotIn('PRIVATE_INPUT', app.warning[0].value)
        self.assertEqual(app.text_area[0].value, '')
        self.assertEqual(app.text_input[0].value, '')
        self.assertIs(app.checkbox[0].value, False)


if __name__ == '__main__':
    unittest.main()
