"""Offline synthetic COT calendar checks; no app imports or provider access.

The 2026 date layout follows the documented annual table. Fixtures are parser
inputs, not captured position data or proof that a release actually occurred.
"""
from datetime import date, datetime, timedelta, timezone
import importlib
import socket
import unittest
from unittest.mock import patch

import cot_freshness as cot


DATES_2026 = (
    (5, 9, 16, 23, 30), (6, 13, 20, 27), (6, 13, 20, 27), (3, 10, 17, 24),
    (1, 8, 15, 22, 29), (5, 12, 22, 26), (6, 10, 17, 24, 31), (7, 14, 21, 28),
    (4, 11, 18, 25), (2, 9, 16, 23, 30), (6, 16, 20, 30), (4, 11, 18, 28))
MONTHS = ("January February March April May June July August September October November December").split()


def utc(text):
    return datetime.fromisoformat(text.replace("Z", "+00:00"))


def annual_table(year=2026, dates=None):
    if dates is None:
        if year == 2026:
            dates = DATES_2026
        else:
            values = [date(year, month, day) for month in range(1, 13)
                      for day in range(1, 32)
                      if _valid_day(year, month, day) and date(year, month, day).weekday() == 4]
            # Synthetic next-year holiday, not a claim about a published 2027 calendar.
            if year == 2027:
                values[0] = date(2027, 1, 4)
            dates = tuple(tuple(d.day for d in values if d.month == m) for m in range(1, 13))
    rows = []
    for month, days in enumerate(dates, 1):
        cells = [f'<th scope="row">{MONTHS[month-1]}</th>']
        for day in days:
            marker = '<sup>*</sup>' if date(year, month, day).weekday() != 4 else ''
            cells.append(f'<td><span>{day:02d}</span>{marker}</td>')
        rows.append('<tr>' + ''.join(cells) + '</tr>')
    return (f'<h3>{year} Release Schedule</h3><table><thead><tr><th>Month</th>'
            '<th colspan="5">Dates</th></tr></thead><tbody>' + ''.join(rows) + '</tbody></table>')


def _valid_day(year, month, day):
    try:
        date(year, month, day)
        return True
    except ValueError:
        return False


def page(*tables):
    return ('<html><h1>Release Schedule</h1><p>The Commitments of Traders reports '
            'are released at 3:30 p.m. Eastern time. Tentative schedule.</p>'
            + ''.join(tables or [annual_table()]) + '</html>')


class OfflineTests(unittest.TestCase):
    def setUp(self):
        self.network = patch.object(socket.socket, 'connect', side_effect=AssertionError('network forbidden'))
        self.network.start()
        self.addCleanup(self.network.stop)
        self.connections = patch('socket.create_connection', side_effect=AssertionError('network forbidden'))
        self.connections.start()
        self.addCleanup(self.connections.stop)
        self.calendar = cot.parse_cftc_release_calendar(page())

    def check(self, as_of='2026-12-01', now='2026-12-04T20:45:00Z', fetched='2026-12-04T20:40:00Z', **kw):
        return cot.check_cot_freshness(as_of, self.calendar, now=utc(now),
                                       fetched_at=utc(fetched) if fetched else None, **kw)

    def test_import_has_no_network_or_file_access(self):
        # ZoneInfo is initialized on first import; reload uses its existing cache.
        with patch('builtins.open', side_effect=AssertionError('no file I/O')):
            importlib.reload(cot)

    def test_complete_realistic_table_preserves_holiday_dates(self):
        self.assertEqual(self.calendar.years, (2026,))
        days = [d.date() for d in self.calendar.releases]
        self.assertEqual(len(days), 52)
        for day in (date(2026, 1, 5), date(2026, 6, 22), date(2026, 7, 6),
                    date(2026, 11, 16), date(2026, 11, 30), date(2026, 12, 28)):
            self.assertIn(day, days)
        self.assertNotIn(date(2026, 6, 19), days)
        self.assertTrue(all(d.hour == 15 and d.minute == 30 for d in self.calendar.releases))

    def test_whitespace_entities_inline_tags_and_single_cell_dates(self):
        html = page().replace('June</th>', 'June&nbsp;</th>').replace('</td><td>', ' <br>')
        self.assertEqual(cot.parse_cftc_release_calendar(html), self.calendar)

    def test_script_calendar_text_does_not_count_as_visible_contract(self):
        html = '<script>' + page() + '</script>'
        with self.assertRaises(ValueError):
            cot.parse_cftc_release_calendar(html)

    def test_unknown_changed_partial_or_ambiguous_html_fails_closed(self):
        cases = [None, '', '<h3>2026 Release Schedule</h3>', page().replace('3:30', '4:30'),
                 page().replace('Eastern', 'UTC'), page().replace('Commitments of Traders', 'Other reports'),
                 page().replace('2026 Release Schedule', 'Release Schedule'),
                 page().replace('<tr><th scope="row">December', '<tr><th scope="row">Unknown'),
                 page().replace('<td><span>09</span></td>', '<td>unknown</td>', 1),
                 page().replace('<span>05</span><sup>*</sup>', '<span>32</span><sup>*</sup>', 1),
                 page().replace('<span>05</span><sup>*</sup>', '<span>05</span>', 1),
                 page().replace('<span>09</span>', '<span>05</span>', 1),
                 page(annual_table(), annual_table()), page().replace('</table>', ''),
                 page().replace('<table>', '<table><table>'), 'x' * 2_000_001]
        for html in cases:
            with self.subTest(case=str(html)[:90]), self.assertRaises(ValueError):
                cot.parse_cftc_release_calendar(html)

    def test_missing_week_month_or_whole_year_does_not_infer_friday(self):
        for html in (page().replace('<td><span>09</span></td>', '', 1),
                     page().replace('<th scope="row">June</th>', '<th scope="row">May</th>'),
                     page(annual_table(2025), annual_table(2027))):
            with self.assertRaises(ValueError):
                cot.parse_cftc_release_calendar(html)

    def test_before_and_exactly_at_winter_release(self):
        before = cot.expected_cot_report(self.calendar, now=utc('2026-12-04T20:29:59Z'))
        due = cot.expected_cot_report(self.calendar, now=utc('2026-12-04T20:30:00Z'))
        self.assertEqual(before.expected_as_of, date(2026, 11, 24))
        self.assertEqual(due.expected_as_of, date(2026, 12, 1))
        self.assertEqual(due.scheduled_release_at.utcoffset(), timedelta(hours=-5))
        self.assertEqual(before.next_scheduled_release_at, due.scheduled_release_at)

    def test_dst_spring_and_fall_boundaries(self):
        cases = [('2026-03-06T20:30:00Z', date(2026, 3, 3), -5),
                 ('2026-03-13T19:29:59Z', date(2026, 3, 3), -5),
                 ('2026-03-13T19:30:00Z', date(2026, 3, 10), -4),
                 ('2026-10-30T19:30:00Z', date(2026, 10, 27), -4),
                 ('2026-11-06T20:29:59Z', date(2026, 10, 27), -4),
                 ('2026-11-06T20:30:00Z', date(2026, 11, 3), -5)]
        for now, expected, offset in cases:
            with self.subTest(now=now):
                value = cot.expected_cot_report(self.calendar, now=utc(now))
                self.assertEqual(value.expected_as_of, expected)
                self.assertEqual(value.scheduled_release_at.utcoffset(), timedelta(hours=offset))

    def test_holiday_monday_does_not_invent_friday_publication(self):
        for now in ('2026-06-19T20:00:00Z', '2026-06-22T19:29:59Z'):
            value = cot.expected_cot_report(self.calendar, now=utc(now))
            self.assertEqual(value.expected_as_of, date(2026, 6, 9))
        due = cot.expected_cot_report(self.calendar, now=utc('2026-06-22T19:30:00Z'))
        self.assertEqual(due.expected_as_of, date(2026, 6, 16))

    def test_tuesday_shift_requires_strictly_previous_tuesday(self):
        dates = list(DATES_2026)
        dates[5] = (5, 12, 23, 26)  # synthetic two-business-day shift
        calendar = cot.parse_cftc_release_calendar(page(annual_table(dates=dates)))
        due = cot.expected_cot_report(calendar, now=utc('2026-06-23T19:30:00Z'))
        self.assertEqual(due.expected_as_of, date(2026, 6, 16))
        self.assertLess(due.expected_as_of, due.scheduled_release_at.date())

    def test_year_end_coverage_does_not_roll_calendar_forward(self):
        final = cot.expected_cot_report(self.calendar, now=utc('2027-01-01T04:59:59Z'))
        expired = cot.expected_cot_report(self.calendar, now=utc('2027-01-01T05:00:00Z'))
        self.assertEqual(final.status, 'UNVERIFIED')
        self.assertIsNone(final.expected_as_of)
        self.assertEqual(expired.status, 'UNVERIFIED')
        self.assertIsNone(expired.expected_as_of)

    def test_last_listed_release_needs_following_anchor_at_exact_boundary(self):
        before = cot.expected_cot_report(self.calendar, now=utc('2026-12-28T20:29:59Z'))
        self.assertEqual(before.status, 'EXPECTED')
        self.assertEqual(before.expected_as_of, date(2026, 12, 15))
        self.assertEqual(before.next_scheduled_release_at.date(), date(2026, 12, 28))
        at = cot.expected_cot_report(self.calendar, now=utc('2026-12-28T20:30:00Z'))
        self.assertEqual(at.status, 'UNVERIFIED')
        self.assertIsNone(at.expected_as_of)

    def test_truncated_2027_final_week_cannot_match_from_annual_heuristics(self):
        # A synthetic complete 2027 fixture has 53 releases. Removing Dec31
        # still passes coarse annual row/count checks, but cannot prove that
        # Dec21 remains the latest scheduled as-of on Dec31.
        # Target the final row, leaving January's legitimate dates untouched.
        complete = page(annual_table(2027))
        december = complete.rfind('<tr><th scope="row">December')
        html = complete[:december] + complete[december:].replace('<td><span>31</span></td>', '', 1)
        calendar = cot.parse_cftc_release_calendar(html)
        self.assertEqual(len(calendar.releases), 52)
        self.assertEqual(calendar.releases[-1].date(), date(2027, 12, 24))
        now = utc('2027-12-31T21:00:00Z')
        self.assertEqual(cot.expected_cot_report(calendar, now=now).status, 'UNVERIFIED')
        result = cot.check_cot_freshness('2027-12-21', calendar, now=now, fetched_at=now)
        self.assertEqual(result['status'], 'UNVERIFIED')
        self.assertIsNone(result['expected_as_of'])
        # A following year exposes the omitted week as an interior gap; an
        # explicit anchor cannot repair an inconsistent sequence.
        with self.assertRaises(ValueError):
            cot.parse_cftc_release_calendar(html.replace('</html>', annual_table(2028) + '</html>'))

    def test_explicit_following_year_brackets_last_release_without_inference(self):
        calendar = cot.parse_cftc_release_calendar(page(annual_table(), annual_table(2027)))
        now = utc('2026-12-28T20:40:00Z')
        value = cot.expected_cot_report(calendar, now=now)
        self.assertEqual(value.status, 'EXPECTED')
        self.assertEqual(value.expected_as_of, date(2026, 12, 22))
        self.assertEqual(value.next_scheduled_release_at.date(), date(2027, 1, 4))
        result = cot.check_cot_freshness('2026-12-22', calendar, now=now, fetched_at=now)
        self.assertEqual(result['status'], 'MATCHES_SCHEDULE')
        self.assertIsNone(result['actual_published_at'])
        # The next-year first release still needs an explicit following entry.
        value = cot.expected_cot_report(calendar, now=utc('2027-01-04T20:30:00Z'))
        self.assertEqual(value.expected_as_of, date(2026, 12, 29))
        self.assertEqual(value.next_scheduled_release_at.date(), date(2027, 1, 8))

    def test_january_needs_previous_year_anchor_until_first_release(self):
        unknown = cot.expected_cot_report(self.calendar, now=utc('2026-01-05T20:29:59Z'))
        self.assertEqual(unknown.status, 'UNVERIFIED')
        joined = cot.parse_cftc_release_calendar(page(annual_table(2025), annual_table()))
        before = cot.expected_cot_report(joined, now=utc('2026-01-05T20:29:59Z'))
        at = cot.expected_cot_report(joined, now=utc('2026-01-05T20:30:00Z'))
        self.assertEqual(before.expected_as_of, date(2025, 12, 23))
        self.assertEqual(at.expected_as_of, date(2025, 12, 30))
        future = cot.parse_cftc_release_calendar(page(annual_table(), annual_table(2027)))
        value = cot.expected_cot_report(future, now=utc('2027-01-04T20:30:00Z'))
        self.assertEqual(value.expected_as_of, date(2026, 12, 29))

    def test_unaware_invalid_now_or_unknown_calendar_never_verifies(self):
        for now in (None, '2026-12-04', datetime(2026, 12, 4), date(2026, 12, 4)):
            self.assertEqual(cot.expected_cot_report(self.calendar, now=now).status, 'UNVERIFIED')
        self.assertEqual(cot.expected_cot_report(None, now=utc('2026-12-04T21:00Z')).status, 'UNVERIFIED')

    def test_recent_matching_current_file_is_only_schedule_match(self):
        result = self.check()
        self.assertEqual(result['status'], 'MATCHES_SCHEDULE')
        self.assertEqual(result['expected_as_of'], '2026-12-01')
        self.assertIsNone(result['actual_published_at'])
        self.assertFalse(result['publication_time_verified'])
        self.assertEqual(result['scheduled_release_at'], '2026-12-04T15:30:00-05:00')

    def test_old_asof_within_ten_days_is_stale_after_release(self):
        self.assertEqual(self.check('2026-11-24')['status'], 'STALE')

    def test_date_match_without_fresh_fetch_or_before_release_is_not_confirmation(self):
        self.assertEqual(self.check(fetched=None)['status'], 'UNVERIFIED')
        self.assertEqual(self.check(fetched='2026-12-04T20:29:59Z')['status'], 'STALE')
        self.assertEqual(self.check(now='2026-12-05T20:40:00Z')['status'], 'STALE')
        self.assertEqual(self.check(fetched='2026-12-04T21:00:00Z')['status'], 'INVALID')

    def test_maximum_snapshot_age_boundary_and_policy_validation(self):
        self.assertEqual(self.check(now='2026-12-04T21:40:00Z')['status'], 'MATCHES_SCHEDULE')
        self.assertEqual(self.check(now='2026-12-04T21:40:01Z')['status'], 'STALE')
        for value in (None, 24, timedelta(0), timedelta(hours=24)):
            with self.subTest(value=value):
                self.assertEqual(self.check(max_fetch_age=value)['status'], 'INVALID')

    def test_invalid_non_tuesday_future_or_unexpected_report_date(self):
        for value in ('2026-12-02', '2026-12-08', '2026-12-01T00:00:00Z',
                      '2026-02-31', True, None, 20261201, datetime(2026, 12, 1)):
            with self.subTest(value=value):
                self.assertEqual(self.check(value)['status'], 'INVALID')

    def test_invalid_fetch_time_and_date_object_supported(self):
        result = self.check(date(2026, 12, 1))
        self.assertEqual(result['status'], 'MATCHES_SCHEDULE')
        for fetched in (datetime(2026, 12, 4, 20, 40), 'not-a-datetime', date(2026, 12, 4)):
            result = cot.check_cot_freshness('2026-12-01', self.calendar,
                                           now=utc('2026-12-04T20:45Z'), fetched_at=fetched)
            self.assertEqual(result['status'], 'INVALID')


class DualScheduleTests(unittest.TestCase):
    def setUp(self):
        self.html = cot.ReleaseCalendar((2026, 2027), cot._DUAL_DATES, dual=True).public_html()
        self.plan = cot.parse_cftc_release_calendar(self.html)

    def test_explicit_transition_and_both_reports(self):
        self.assertTrue(self.plan.dual)
        self.assertEqual(len(self.plan.releases), 110)
        self.assertEqual(cot.parse_cftc_release_calendar(self.plan.public_html()), self.plan)
        old = cot.parse_cftc_release_calendar(page())
        self.assertTrue(old.covers_cadence(utc("2026-12-16T20:29:59Z")))
        self.assertFalse(old.covers_cadence(utc("2026-12-16T20:30:00Z")))
        for stamp, day in (("2026-12-16T20:29:59Z", "2026-12-08"),
                           ("2026-12-16T20:30:00Z", "2026-12-14"),
                           ("2026-12-18T20:30:00Z", "2026-12-16"),
                           ("2027-03-17T19:30:00Z", "2027-03-15")):
            now = utc(stamp)
            result = cot.check_cot_freshness(day, self.plan, now=now, fetched_at=now)
            self.assertEqual(result["status"], "MATCHES_SCHEDULE")
            self.assertFalse(result["publication_time_verified"])
        now = utc("2026-12-16T20:31:00Z")
        for day in ("2026-12-08", "2026-12-15", "2026-12-16"):
            self.assertNotEqual(cot.check_cot_freshness(day, self.plan, now=now, fetched_at=now)["status"],
                                "MATCHES_SCHEDULE")

    def test_no_invented_holiday_date_or_missing_anchor(self):
        for day in ("2027-01-04", "2027-06-21", "2027-11-15"):
            self.assertIsNone(self.plan.report_day(date.fromisoformat(day)))
            self.assertEqual(cot.expected_cot_report(self.plan, now=utc(day+"T21:00:00Z")).status,
                             "UNVERIFIED")
        for day in ("2026-12-23", "2026-12-30", "2027-01-20"):
            release = date.fromisoformat(day)
            self.assertEqual(self.plan.report_day(release), release - timedelta(days=2))
        self.assertEqual(cot.expected_cot_report(self.plan, now=utc("2027-12-29T21:00:00Z")).status,
                         "UNVERIFIED")
        self.assertIsNone(self.plan.report_day(date(2026, 12, 17)))

    def test_dual_schedule_rejects_drift_and_strips_unrelated_text(self):
        for source, replacement in (("previous Monday", "previous Tuesday"),
                                    ("previous Wednesday", "previous Thursday"),
                                    ("04 11 16 18", "04 11 18"), ("04*", "04"),
                                    ("03 05 10 12", "03 05 10 13"), ("3:30", "4:30"),
                                    ("2027 Release", "2028 Release"), ("November", "December"),
                                    ("*Delayed release", "Delayed release")):
            changed = self.html.replace(source, replacement, 1)
            self.assertNotEqual(changed, self.html)
            with self.assertRaises(ValueError):
                cot.parse_cftc_release_calendar(changed)
        extra = cot.parse_cftc_release_calendar("<div>unrelated</div>" + self.html)
        self.assertNotIn("unrelated", extra.public_html())


if __name__ == '__main__':
    unittest.main()
