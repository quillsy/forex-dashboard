"""Offline successor boundaries for the CPI and Labour Force Survey.

2027–28 calendar pp. 1–2 and 4–6, by *published* reference month.
https://www150.statcan.gc.ca/n1/release-diffusion/2027-eng.pdf
Regular 08:30 Toronto release, including DST. UTC instants below.
https://www.statcan.gc.ca/en/developers/df/user-guide#a09-2
"""
from datetime import date, datetime, timedelta, timezone
import unittest
from unittest.mock import patch

import live_data
import official_macro as macro
import test_official_macro
from test_release_calendar import add, batch, CAD_URL, events

SCHEDULE = (
    ("2026-12", "2027-01-18T13:30", "2027-01-08T13:30"),
    ("2027-01", "2027-02-16T13:30", "2027-02-05T13:30"),
    ("2027-02", "2027-03-15T12:30", "2027-03-12T13:30"),
    ("2027-03", "2027-04-19T12:30", "2027-04-09T12:30"),
    ("2027-04", "2027-05-17T12:30", "2027-05-07T12:30"),
    ("2027-05", "2027-06-21T12:30", "2027-06-04T12:30"),
    ("2027-06", "2027-07-19T12:30", "2027-07-09T12:30"),
    ("2027-07", "2027-08-16T12:30", "2027-08-06T12:30"),
    ("2027-08", "2027-09-20T12:30", "2027-09-10T12:30"),
    ("2027-09", "2027-10-18T12:30", "2027-10-08T12:30"),
    ("2027-10", "2027-11-15T13:30", "2027-11-05T12:30"),
    ("2027-11", "2027-12-20T13:30", "2027-12-03T13:30"),
    ("2027-12", "2028-01-17T13:30", "2028-01-07T13:30"),
    ("2028-01", "2028-02-14T13:30", "2028-02-04T13:30"),
    ("2028-02", "2028-03-20T12:30", "2028-03-10T13:30"),
)
TICK = timedelta(microseconds=1)


def previous(period):
    return (date.fromisoformat(period + "-01") - timedelta(days=1)).isoformat()[:7]


def sample(period, released, inflation):
    payload = (test_official_macro.StatCanCpiContractTests.fixture() if inflation
               else test_official_macro.statcan_fixture())
    points = payload[1][0]["object"]["vectorDataPoint"]
    payload[2][0]["object"].update(cubeEndDate=period + "-01", releaseTime=released)
    for row in reversed(points) if inflation else points:
        row.update(refPer=period + "-01", refPerRaw=period + "-01", releaseTime=released)
        period = previous(period)
    return payload


def parse(payload, now, inflation):
    if inflation:
        return macro.validate_statcan_cpi(*payload, now=now)[-1]
    return macro.parse_statcan_labour(*payload, now=now)


class StatCanCalendarTests(unittest.TestCase):
    def test_exact_month_successors_and_release_boundary(self):
        for published, cpi, labour in SCHEDULE:
            for inflation, utc in ((True, cpi), (False, labour)):
                with self.subTest(published=published, inflation=inflation):
                    due = datetime.fromisoformat(utc).replace(tzinfo=timezone.utc)
                    prior = previous(published)
                    resolve = macro.statcan_cpi_next_due if inflation else macro.statcan_labour_next_due
                    self.assertEqual(resolve(prior), due)
                    released = resolve(previous(prior)).date().isoformat()
                    old = sample(prior, released + "T08:30", inflation)
                    result = parse(old, due - TICK, inflation)
                    self.assertEqual(result["next_due_at"], due.isoformat())
                    self.assertIs(result["needs_hourly_check"], inflation)
                    expected = "timestamp" if inflation else "official_0830_CA_Eastern"
                    self.assertEqual(result["next_due_precision"], expected)
                    for now in (due, due + TICK):
                        with self.assertRaisesRegex(ValueError, "RELEASE_OVERDUE|Scheduled StatCan"):
                            parse(old, now, inflation)
                    stamp = utc[:10] + "T08:30"
                    # A changed vintage of the prior month cannot advance that month.
                    with self.assertRaisesRegex(ValueError, "RELEASE_OVERDUE|Scheduled StatCan"):
                        parse(sample(prior, stamp, inflation), due, inflation)
                    new = sample(published, stamp, inflation)
                    with self.assertRaisesRegex(ValueError, "FUTURE_RELEASE|Future StatCan"):
                        parse(new, due - TICK, inflation)
                    result = parse(new, due, inflation)
                    following = resolve(published)
                    self.assertEqual(result["next_due_at"], following.isoformat() if following else None)
                    self.assertIs(result["needs_hourly_check"], inflation or following is None)
                    if following is None:
                        self.assertEqual(published, "2028-02")
                        self.assertIsNone(result["next_due_precision"])

    def test_calendar_evidence_and_unconfirmed_days(self):
        for published, cpi, labour in SCHEDULE:
            for factor, utc in (("Inflation", cpi), ("Arbeitsmarkt", labour)):
                with self.subTest(published=published, factor=factor):
                    due = datetime.fromisoformat(utc).replace(tzinfo=timezone.utc)
                    before = due - TICK
                    data = batch(before)
                    end = date.fromisoformat(published + "-01") - timedelta(days=1)
                    record = add(data, "CAD", factor, end.isoformat(), due.isoformat(),
                                 CAD_URL + live_data.STATCAN_PRODUCTS[factor][1],
                                 reference_period=previous(published), needs_hourly_check=factor == "Inflation")
                    event, = events(data, before)
                    # Toronto changes clocks earlier in March and later in autumn.
                    short_gap = event.date in ("2027-03-15", "2027-11-05", "2028-03-20")
                    self.assertEqual((event.date, event.clock), (utc[:10], "13:30" if short_gap else "14:30"))
                    self.assertEqual(events(data, due), [])
                    self.assertFalse(live_data.eligible(record, due, factor, "CAD")[0])
                    self.assertFalse(live_data.record_not_due(record, "CAD", factor, due))
                    # Both copies agree but name the wrong date at the correct local hour.
                    wrong = (due + timedelta(days=1)).isoformat()
                    record["next_due_at"] = record["observation"]["next_due_at"] = wrong
                    self.assertEqual(events(data, before), [])

    def test_legacy_or_mixed_modules_never_invent_an_lfs_announcement(self):
        now = datetime(2027, 4, 8, 12, 30, tzinfo=timezone.utc)
        data = batch(now)
        record = add(data, "CAD", "Arbeitsmarkt", "2027-02-28", "2027-04-09T12:30:00Z",
                     CAD_URL + "1410028701", reference_period="2027-02")
        with patch.object(macro, "statcan_labour_next_due", None):
            self.assertEqual(events(data, now), [])
        record["observation"]["date"] = "2027-01-31"
        self.assertEqual(events(data, now), [])
        record["observation"].update(date="2027-02-28", next_due_at=None,
                                     next_due_precision=None, needs_hourly_check=True)
        record["next_due_at"] = None
        self.assertEqual(events(data, now), [])
        self.assertTrue(live_data.eligible(record, now, "Arbeitsmarkt", "CAD")[0])
        self.assertFalse(live_data.eligible(record, now + timedelta(hours=1), "Arbeitsmarkt", "CAD")[0])


class QuarterTimetable(unittest.TestCase):
    # Current quarter, public issue date, next period, midnight cutoff UTC and
    # separately announced Toronto morning in UTC. All data levels are fixtures.
    cases = (
        ('2026-Q3', '2026-11-30', '2026-Q4', '2027-03-01T05:00', '13:30'),
        ('2026-Q4', '2027-03-01', '2027-Q1', '2027-05-28T04:00', '12:30'),
        ('2027-Q1', '2027-05-28', '2027-Q2', '2027-08-31T04:00', '12:30'),
        ('2027-Q2', '2027-08-31', '2027-Q3', '2027-11-30T05:00', '13:30'),
        ('2027-Q3', '2027-11-30', '2027-Q4', '2028-02-29T05:00', '13:30'),
    )

    @staticmethod
    def issue(period, released):
        payloads = test_official_macro.statcan_gdp_fixture()
        points = payloads[1][0]['object']['vectorDataPoint']
        cube = payloads[2][0]['object']
        # Re-date all five quarterly levels in a single release.
        serial = int(period[:4]) * 4 + int(period[-1]) - 1
        for offset, row in enumerate(points):
            year, index = divmod(serial - 4 + offset, 4)
            row.update(refPer=f'{year}-{3*index+1:02}-01',
                       refPerRaw=f'{year}-{3*index+3:02}-01', releaseTime=released + 'T08:30')
        cube.update(cubeEndDate=points[-1]['refPer'], releaseTime=released + 'T08:30')
        return payloads

    def test_deadlines_are_midnight_and_do_not_extend_to_release_time(self):
        for period, released, _, cutoff, _ in self.cases:
            with self.subTest(period=period):
                payloads = self.issue(period, released)
                midnight = datetime.fromisoformat(cutoff + '+00:00')
                result = macro.parse_statcan_gdp(*payloads, now=midnight-timedelta(microseconds=1))
                self.assertEqual(result['reference_period'], period)
                self.assertEqual(result['release_date_known'], released)
                self.assertEqual(result['next_due_at'], midnight.isoformat())
                self.assertEqual(result['next_due_precision'], 'date_only_start_of_CA_Eastern_day')
                for instant in (midnight, midnight+timedelta(hours=8, minutes=30)):
                    with self.assertRaisesRegex(ValueError, 'Scheduled StatCan GDP'):
                        macro.parse_statcan_gdp(*payloads, now=instant)

    def test_calendar_requires_the_correct_prior_quarter_and_announcement(self):
        import release_calendar as calendar
        for period, released, following, cutoff, hour in self.cases:
            midnight = datetime.fromisoformat(cutoff + '+00:00')
            planned = datetime.fromisoformat(cutoff[:11] + hour + '+00:00')
            previous = midnight - timedelta(microseconds=1)
            result = macro.parse_statcan_gdp(*self.issue(period, released), now=previous)
            local = midnight.astimezone(calendar.ZoneInfo('America/Toronto'))
            with self.subTest(period=period):
                self.assertEqual(calendar.quarter_notice("CAD", "GDP", previous), (following, planned))
                self.assertEqual(calendar._quarter_clock("CAD", "GDP", result, local, previous), planned)
                self.assertIsNone(calendar._quarter_clock("CAD", "GDP", result, local, planned))
                for change in (dict(release_date_known=None), dict(release_date_known='2026-01-29'),
                               dict(frequency='monthly'), dict(reference_period=following),
                               dict(date='2026-11-30')):
                    self.assertIsNone(calendar._quarter_clock("CAD", "GDP", dict(result, **change),
                                                             local, previous))
        self.assertIsNone(calendar.quarter_notice("CAD", "GDP", planned))

    def test_unknown_period_has_no_inferred_day(self):
        payloads = self.issue("2027-Q4", "2028-02-29")
        result = macro.parse_statcan_gdp(*payloads, now=datetime(2028, 3, 1, tzinfo=timezone.utc))
        self.assertIsNone(result['next_due_at'])
        self.assertTrue(result['needs_hourly_check'])
