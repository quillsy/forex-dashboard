"""Panel read-time boundaries. Synthetic fixtures, no provider calls."""
import json
import tempfile
import unittest
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import Mock, patch

import ec_industry_research as ec
import research_panel as bis
import research_vintages
from test_ec_industry_research import NOW, fixture, saved_artifact, saved_month_artifact
from test_research_panel import artifact as bis_artifact

TICK = timedelta(microseconds=1)


@contextmanager
def archive_read(module, start, end):
    """Advance the clock only after the actual receipt check has finished."""
    class Clock(datetime):
        current = start

        @classmethod
        def now(cls, tz=None):
            return cls.current.astimezone(tz)

    check = research_vintages.check_display_receipt

    def complete(*args, **kwargs):
        check(*args, **kwargs)
        Clock.current = end

    with patch.object(module, 'datetime', Clock), patch.object(
            research_vintages, 'check_display_receipt', side_effect=complete):
        yield


class ContextBoundaries(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.bis_path = self.root / 'bis_nz_policy.json'
        self.bis_path.write_text(json.dumps(bis_artifact()), encoding='utf-8')

    def render(self, data, start, end):
        path = self.root / 'ec_industry.json'
        path.write_text(json.dumps(data), encoding='utf-8')
        ui = Mock()
        with archive_read(ec, start, end):
            ec.render_ec_industry(ui, path)
        warnings = [call.args[0] for call in ui.warning.call_args_list]
        return ui, ' '.join(warnings)

    def test_bis_age_and_historical_warning_change_at_midnight(self):
        midnight = datetime(2026, 9, 19, tzinfo=timezone.utc)
        with archive_read(bis, midnight - TICK, midnight):
            data = bis.load_research_artifact(self.bis_path)
        self.assertEqual(data['observation_age_days'], 15)
        self.assertTrue(data['stale'])
        with archive_read(bis, midnight - TICK, midnight):
            fixed = bis.load_research_artifact(self.bis_path, now=midnight - TICK)
        self.assertEqual(fixed['observation_age_days'], 14)
        self.assertFalse(fixed['stale'])

    def test_bis_retrieval_age_crosses_24_hours(self):
        due = datetime(2026, 9, 13, 11, tzinfo=timezone.utc)
        with archive_read(bis, due, due + TICK):
            data = bis.load_research_artifact(self.bis_path)
        self.assertGreater(data['retrieval_age_hours'], 24)

    def test_industry_hourly_warning_strictly_after_one_hour(self):
        due = NOW + timedelta(hours=1)
        for end, warning in ((due, False), (due + TICK, True)):
            with self.subTest(warning=warning):
                ui, warnings = self.render(saved_artifact(), due - TICK, end)
                self.assertEqual(ui.metric.call_count, 1)
                self.assertEqual('Stündlicher' in warnings, warning)

    def test_industry_next_release_and_age_at_midnight(self):
        captured = datetime(2026, 12, 1, 12, tzinfo=timezone.utc)
        due = datetime(2027, 1, 7, tzinfo=timezone.utc)
        data = saved_month_artifact('2026-11', captured)
        ui, warnings = self.render(data, due - TICK, due)
        self.assertEqual(ui.metric.call_count, 1)
        self.assertIn('Neue vollständige Veröffentlichung am 07.01.2027', warnings)
        self.assertIn('38 Tage seit Monatsende', ui.write.call_args_list[0].args[0])
        self.assertNotIn('Stündlicher', warnings)

    def test_backwards_clock_hides_both_panels(self):
        with archive_read(bis, NOW, NOW - TICK), self.assertRaises(ValueError):
            bis.load_research_artifact(self.bis_path)
        ui, warnings = self.render(saved_artifact(), NOW + TICK, NOW)
        ui.metric.assert_not_called()
        self.assertIn('kein Zahlenwert', warnings)

    def test_small_valid_balance_never_becomes_zero(self):
        for value, expected in ((0.03, '0.03'), (-0.03, '-0.03'), (0, '0.0'), (-2, '-2.0')):
            with self.subTest(expected=expected):
                source = fixture()
                source['value']['1'] = value
                ui, _ = self.render(saved_artifact(source), NOW, NOW)
                self.assertEqual(ui.metric.call_args.args[1], expected)

    def test_missing_balance_never_becomes_zero(self):
        source = fixture()
        source['value'] = {}
        ui, warnings = self.render(saved_artifact(source), NOW, NOW)
        ui.metric.assert_not_called()
        self.assertIn('keine verfügbare Beobachtung', warnings)


if __name__ == '__main__':
    unittest.main()
