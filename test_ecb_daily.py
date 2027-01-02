"""Offline collector and display checks. No external documents or credentials."""
from datetime import datetime, timedelta, timezone
from pathlib import Path
import tempfile
import json
import unittest
from unittest.mock import MagicMock, patch
from xml.etree import ElementTree
import ecb_daily as ecb

NOW = datetime(2026, 12, 11, 16, 5, tzinfo=timezone.utc)


def bulletin():
    rows = ''.join(f'<Cube currency="{code}" rate="1.2300"/>' for code in ecb.CURRENCIES)
    return (f'<g:Envelope xmlns:g="{ecb.GESMES[1:-1]}" xmlns="{ecb.CUBE[1:-5]}">'
            '<g:subject>Reference rates</g:subject><g:Sender><g:name>European Central Bank</g:name>'
            '</g:Sender><Cube><Cube time="2026-12-11">' + rows +
            '</Cube></Cube></g:Envelope>').encode()


class ECBTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = Path(tmp.name) / "daily.json"
        self.client = MagicMock()
        self.response = self.client.get.return_value.__enter__.return_value
        self.response.status_code = 200
        self.response.url = ecb.PUBLICATION
        self.response.iter_content.return_value = [bulletin()]

    def test_bad_clock_stops_before_request_with_or_without_cache(self):
        from zoneinfo import ZoneInfo
        clocks = [None, "", False, NOW.replace(tzinfo=None),
                  NOW.replace(tzinfo=timezone(timedelta(hours=15))),
                  NOW.replace(tzinfo=timezone(timedelta(seconds=1))),
                  datetime(2026, 3, 29, 2, 30, tzinfo=ZoneInfo('Europe/Berlin')),
                  datetime.max.replace(tzinfo=timezone.utc)]
        raw = json.dumps(ecb.parse_bulletin(bulletin(), NOW)).encode()
        with patch("shared_snapshot._get") as get:
            for cached in (False, True):
                if cached:
                    self.path.write_bytes(raw)
                for bad in clocks:
                    with self.subTest(clock=bad, cached=cached):
                        with self.assertRaises(ValueError):
                            ecb.collect(self.client, self.path, lambda: bad)
                        with self.assertRaises(ValueError):
                            ecb.parse_bulletin(bulletin(), bad)
                        self.assertIsNone(ecb.decode_current(raw, bad))
                        self.assertIsNone(ecb.pinned_bulletin('3' * 40, self.path.parent, bad))
            get.assert_not_called()
        self.client.get.assert_not_called()
        self.assertEqual(self.path.read_bytes(), raw)

    def test_publication_rechecks_after_disk_flush(self):
        cutoff = datetime(2026, 12, 14, 15, tzinfo=timezone.utc)
        before = cutoff - timedelta(microseconds=1)
        prior = json.dumps(ecb.parse_bulletin(
            bulletin().replace(b"2026-12-11", b"2026-12-10"), NOW - timedelta(days=1))).encode()
        self.path.write_bytes(prior)
        for last in (None, '', before - timedelta(microseconds=1), cutoff, cutoff + timedelta(seconds=1)):
            with self.subTest(last=last), self.assertRaises(ValueError):
                ecb.collect(self.client, self.path, iter([NOW, before, last]).__next__)
            self.assertEqual(self.path.read_bytes(), prior)
            self.assertEqual(list(self.path.parent.glob('.ecb-daily-*')), [])
        self.assertEqual(ecb.collect(self.client, self.path, iter([NOW, NOW, before]).__next__), 'UPDATED')
        self.assertEqual(ecb.read_current(self.path, before)['retrieved_at'], NOW.isoformat())
        self.assertIsNone(ecb.read_current(self.path, cutoff))

    def test_read_crossing_cutoff_cannot_report_current_or_render(self):
        cutoff = datetime(2026, 12, 14, 15, tzinfo=timezone.utc)
        before = cutoff - timedelta(microseconds=1)
        raw = json.dumps(ecb.parse_bulletin(bulletin(), NOW)).encode()
        self.path.write_bytes(raw)
        for last in (cutoff, None, before - timedelta(seconds=1)):
            with self.assertRaises(ValueError):
                ecb.collect(self.client, self.path, iter([before, last]).__next__)
            with patch.object(ecb, "PATH", self.path), patch.object(ecb, "datetime", wraps=datetime) as clock:
                clock.now.side_effect = [before, last]
                ui = MagicMock()
                ecb.render_daily(ui)
                ui.columns.assert_not_called()
                ui.info.assert_called_once()
        self.client.get.assert_not_called()

    def test_real_elapsed_time_across_autumn_fold(self):
        from zoneinfo import ZoneInfo
        early = datetime(2026, 10, 25, 2, 55, tzinfo=ZoneInfo("Europe/Berlin"))
        late = early.replace(minute=5, fold=1)
        self.response.iter_content.return_value = [bulletin().replace(b"2026-12-11", b"2026-10-23")]
        with self.assertRaises(ValueError):
            ecb.collect(self.client, self.path, iter([late, early, early]).__next__)
        self.assertFalse(self.path.exists())
        self.assertEqual(ecb.collect(self.client, self.path, iter([early, late, late]).__next__), 'UPDATED')
        self.assertEqual(ecb.read_current(self.path, late)['retrieved_at'], late.astimezone(timezone.utc).isoformat())

    def test_fallback_rejects_rewound_clock(self):
        raw = json.dumps(ecb.parse_bulletin(bulletin(), NOW)).encode()
        for delay, expected in ((-1, 0), (0, 1), (1, 1)):
            ui = MagicMock()
            with patch.object(ecb, 'PATH', self.path), patch.object(ecb, 'datetime', wraps=datetime) as clock:
                clock.now.side_effect = [NOW + timedelta(seconds=1), NOW + timedelta(seconds=1 + delay)]
                ecb.render_daily(ui, lambda: raw)
            self.assertEqual(ui.columns.call_count, expected)

    def test_routine_refresh_respects_provider_reservation_and_disable_switch(self):
        workflow = (Path(__file__).parent / '.github/workflows/live_data_collection.yml').read_text()
        self.assertEqual(workflow.count('run: python ecb_daily.py'), 1)
        block = workflow.split('      - name: Refresh public ECB reference bulletin when due', 1)[1]
        block = block.split('      - name:', 1)[0]
        self.assertIn("steps.provider_reservation.outcome == 'success' && "
                      "(vars.FX_ECB_DAILY == '' || vars.FX_ECB_DAILY == 'enabled')", block)
        self.assertIn('run: python ecb_daily.py', block)
        self.assertNotIn('secrets.', block)

    def test_collect_once_preserve_precision_and_suppress_duplicates(self):
        self.assertEqual(ecb.collect(self.client, self.path, lambda: NOW), "UPDATED")
        self.assertEqual(ecb.collect(self.client, self.path, lambda: NOW + timedelta(days=2)), "CURRENT")
        self.client.get.assert_called_once_with(ecb.PUBLICATION, timeout=(4, 8), stream=True, allow_redirects=False)
        self.assertEqual(ecb.read_current(self.path, NOW)["rates"]["USD"],"1.2300")
        self.assertIsNone(ecb.read_current(self.path, NOW - timedelta(seconds=1)))
        self.assertIsNone(ecb.read_current(self.path, NOW + timedelta(days=3)))

    def test_malformed_wrong_source_or_incomplete_never_published(self):
        for old, new in ((b'European Central Bank', b'other'),(b'USD', b'JPY'),(b'USD', b'XYZ'),
                         (b'1.2300', b'0.0'), (b'1.2300', b'NaN'), (b'2026-12-11', b'2026-12-10'),
                         (b'2026-12-11', b'2026-12-14'), (b'<g:Envelope', b'<!DOCTYPE wrong><g:Envelope')):
            with self.subTest(old=old, new=new), self.assertRaises((ValueError, ElementTree.ParseError)):
                ecb.parse_bulletin(bulletin().replace(old,new), NOW)

    def test_failures_preserve_previous_bytes(self):
        self.path.write_bytes(b'old')
        for status, raw in ((301, bulletin()), (429, bulletin()), (200,b'x'*65537), (200,b'bad')):
            self.response.status_code = status
            self.response.iter_content.return_value = [raw]
            with self.assertRaises((ValueError, ElementTree.ParseError)):
                ecb.collect(self.client,self.path,lambda:NOW)
            self.assertEqual(self.path.read_bytes(),b'old')

    def test_reader_rejects_bad_schema_and_untrusted_fields(self):
        for change in (dict(source="untrusted"), dict(extra="private"), dict(rates={}),
                       dict(source_sha256="bad"), dict(period="2026-12-10"), dict(retrieved_at=None)):
            data=ecb.parse_bulletin(bulletin(), NOW)
            self.path.write_text(json.dumps({**data,**change}))
            self.assertIsNone(ecb.read_current(self.path, NOW))

    def test_unavailable_means_no_metrics(self):
        ui=MagicMock()
        with patch.object(ecb,"PATH",self.path):
            ecb.render_daily(ui)
        ui.columns.assert_not_called()
        ui.info.assert_called_once()

    def test_check_modified_price_and_source_digest(self):
        for key in ('rates','source_sha256'):
            data=ecb.parse_bulletin(bulletin(), NOW)
            if key=='rates':
                data[key]['USD']='1.2301'
            else:
                data[key]='a'*64
            self.assertIsNone(ecb.decode_current(json.dumps(data).encode(),NOW))

    def test_reject_ambiguous_headers(self):
        for old,new in ((b'</g:Sender>',b'<g:name>Conflicting</g:name></g:Sender>'),
                        (b'<g:subject>',b'<g:subject attr="other">')):
            with self.assertRaises(ValueError):
                ecb.parse_bulletin(bulletin().replace(old,new),NOW)

    def test_conflicting_xml_text_never_replaces_previous_bulletin(self):
        previous = json.dumps(ecb.parse_bulletin(bulletin(), NOW)).encode()
        self.path.write_bytes(previous)
        later = NOW + timedelta(days=3)
        fresh = bulletin().replace(b'2026-12-11', b'2026-12-14')
        for original, conflict in (
            (b'<g:Sender>', b'<g:Sender>Different issuer'),
            (b'</g:name>', b'</g:name>Different issuer'),
            (b'<Cube>', b'<Cube>2026-12-11'),
            (b'1.2300"/>', b'1.2300">2.0000</Cube>'),
            (b'1.2300"/>', b'1.2300"/> 2.0000 '),
        ):
            with self.subTest(conflict=conflict):
                self.response.iter_content.return_value = [fresh.replace(original, conflict, 1)]
                with self.assertRaises(ValueError):
                    ecb.collect(self.client, self.path, lambda: later)
                self.assertEqual(self.path.read_bytes(), previous)
                self.assertIsNone(ecb.read_current(self.path, later))

    def test_xml_indentation_preserves_published_rates(self):
        indented = bulletin().replace(b'><', b'>\r\n  <')
        self.assertEqual(ecb.parse_bulletin(indented, NOW)['rates'],
                         {code: '1.2300' for code in ecb.CURRENCIES})

    def test_pinned_only_cooldown_and_cache_expiry(self):
        from shared_snapshot import PROJECT_API, Limited
        revision='3'*40
        raw=json.dumps(ecb.parse_bulletin(bulletin(), NOW)).encode()
        with patch('shared_snapshot._public_raw_base', None), patch('shared_snapshot._get', return_value=raw) as get:
            check=lambda r:ecb.pinned_bulletin(r,self.path.parent,NOW)
            for bad in (None, 'main', 'a'*41, '../etc'):
                self.assertIsNone(check(bad))
            get.assert_not_called()
            self.assertEqual(check(revision),raw)
            self.assertEqual(get.call_args.args[1],PROJECT_API+'/contents/research_data/ecb_daily.json?ref='+revision)
            self.assertIsNone(ecb.decode_current(raw,NOW+timedelta(days=3)))
            get.side_effect=Limited(NOW+timedelta(hours=1))
            self.assertIsNone(check(revision))
            self.assertIsNone(check(revision))
            self.assertEqual(get.call_count,2)


def load_tests(loader, tests, pattern):
    'Include the analysis when loading the ECB suite by name, but only once in discovery.'
    if pattern is None:
        tests.addTests(loader.loadTestsFromNames((
            "test_fx_risk_input", "test_fx_risk_math", "test_fx_risk_review", "test_fx_risk_view",
        )))
    return tests
