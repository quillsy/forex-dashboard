"""Offline publication evidence, pair filters and regional time boundaries."""
import copy
from datetime import datetime, timedelta, timezone
import unittest
from unittest.mock import MagicMock, patch

import live_data as live
import release_calendar as calendar
from test_shared_snapshot import fixture
from shared_snapshot import FILES

NOW = datetime(2026, 12, 12, tzinfo=timezone.utc)
CAD_URL = "https://www150.statcan.gc.ca/t1/tbl1/en/tv.action?pid="
NZ_URL = "https://www.stats.govt.nz/information-releases/"
ABS_URL = "https://data.api.abs.gov.au/rest/data/"


def batch(now=NOW):
    core = fixture(now)[FILES[0]]
    core.update(status="PARTIAL", eligible_factors=1)
    return core


def add(core, code, factor, day, due, link, **metadata):
    source, series, precision, _ = calendar.SERIES[code, factor]
    fields = dict(source=source, series_id=series, date=day, value=0, source_url=link,
                  next_due_at=due, next_due_precision=precision[0])
    if factor == "GDP" or (factor == "Arbeitsmarkt" and code != "USD") or (factor == "Inflation" and code in ("EUR", "JPY", "AUD", "CHF")):
        fields["checked_at"] = core["completed_at"]
    fields.update(metadata)
    record = live.build_record(factor, 0, fields, "FRESH", core["completed_at"])
    core["currencies"][code][factor] = record
    return record


def canada(core):
    return add(core, "CAD", "Inflation", "2026-10-01", "2026-12-14T13:30:00+00:00",
               CAD_URL + "1810000401", reference_period="2026-10", needs_hourly_check=True)


def nz(core):
    return add(core, "NZD", "GDP", "2026-06-30", "2026-12-16T11:00:00+00:00",
               NZ_URL + "gross-domestic-product-june-2026-quarter/", frequency="quarterly")


def events(core, now=NOW):
    return calendar.calendar_events(core, now)[1]


class CalendarTests(unittest.TestCase):
    def test_ons_rolling_window_recovers_the_verified_january_deadline_only(self):
        from official_ons import LABOUR_URL
        due = datetime(2027, 1, 19, 7, tzinfo=timezone.utc)
        before = due - timedelta(microseconds=1)
        data = batch(before)
        record = add(data, "GBP", "Arbeitsmarkt", "2026-10-31", None, LABOUR_URL,
                     release_date_known="2026-12-15", next_due_precision=None,
                     reference_period="2026-08-01/2026-10-31",
                     frequency="rolling_three_month_monthly_release", seasonal_adjustment="SA",
                     unit="percent labour force age 16+", needs_hourly_check=True)
        original = copy.deepcopy(data)
        self.assertEqual(live._source_due(record, record["observation"]), due)
        for change in ({"next_due_precision": "unknown"}, {"checked_at": None},
                       {"next_due_at": "bad"}, {"release_date_known": "2026-12-30T00:00:00Z"}):
            self.assertIsNone(live._source_due(record, dict(record["observation"], **change)))
        self.assertIsNone(live._source_due(dict(record, last_error="interrupted"), record["observation"]))
        self.assertEqual([(e.date, e.clock) for e in events(data, before)], [("2027-01-19", "08:00")])
        self.assertEqual(data, original)
        self.assertEqual(events(data, due), [])
        self.assertFalse(live.eligible(record, due, "Arbeitsmarkt", "GBP")[0])
        for field, value in (("date", "2026-09-30"), ("reference_period", "2026-07-01/2026-10-31"),
                             ("reference_period", None), ("source_url", "https://example.invalid/"),
                             ("checked_at", ""), ("next_due_at", "2027-01-20T07:00:00Z")):
            changed = copy.deepcopy(data)
            row = changed["currencies"]["GBP"]["Arbeitsmarkt"]
            row["observation"][field] = value
            with self.subTest(field=field):
                self.assertEqual(events(changed, before), [])

    def test_eurostat_days_separate_from_verified_batch(self):
        agenda = calendar.eurostat_agenda
        self.assertEqual([x[0] for x in agenda(NOW)], ["2026-12-17","2027-01-06","2027-01-07"])
        self.assertEqual(len(agenda(live.timestamp("2026-12-17T22:59:59Z"))), 3)
        self.assertEqual(len(agenda(live.timestamp("2026-12-17T23:00:00Z"))), 2)
        self.assertEqual(agenda(live.timestamp("2027-01-07T23:00:00Z")), [])
        self.assertEqual(events(batch()), [])

    def test_ons_december_without_legacy_deadline_does_not_override_conflicts(self):
        from official_ons import CPI_URL, LABOUR_URL
        data = batch()
        labour = add(data, "GBP", "Arbeitsmarkt", "2026-09-30", None, LABOUR_URL,
                     release_date_known="2026-11-17", next_due_precision=None)
        cpi = add(data, "GBP", "Inflation", "2026-10-01", None, CPI_URL,
                  release_date_known="2026-11-18", next_due_precision=None)
        data["eligible_factors"] = 2
        before = copy.deepcopy(data)
        self.assertEqual([(e.date, e.clock) for e in events(data)],
                         [("2026-12-15", "08:00"), ("2026-12-16", "08:00")])
        self.assertEqual(data, before)
        labour["next_due_at"] = "2026-12-22T07:00:00+00:00"
        cpi["observation"]["next_due_at"] = "invalid"
        self.assertEqual(events(data), [])

    def test_partial_run_calendar_is_read_only_and_local(self):
        data = batch()
        nz(data)
        canada(data)
        data["eligible_factors"] = 2
        before = copy.deepcopy(data)
        with patch("requests.sessions.Session.request", side_effect=AssertionError):
            self.assertEqual(events(data), [
                calendar.Event("CAD", "Inflation", "StatCan", "2026-12-14", "14:30", "MEZ"),
                calendar.Event("NZD", "GDP", "Stats NZ", "2026-12-17", "", "Auckland")])
        self.assertEqual(before, data)

    def test_invalid_or_incomplete_charge_has_no_calendar(self):
        data = batch()
        canada(data)
        for changes in ({"completed_at": None}, {"model_version": "other"}, {"status": "FAILED"},
                        {"eligible_factors": 0}, {"eligible_factors": True}, {"status": "SUCCESS"},
                        {"completed_at": (NOW + timedelta(seconds=1)).isoformat()},
                        {"last_attempt_at": "bad"}, {"currencies": {"CAD": data["currencies"]["CAD"]}}):
            self.assertEqual(calendar.calendar_events(dict(data, **changes), NOW), (None, []))
        del data["currencies"]["CHF"]["GDP"]
        self.assertEqual(events(data), [])

    def test_internal_policy_checks_never_become_releases(self):
        data = batch()
        data["currencies"]["USD"]["Geldpolitik"] = live.build_record(
            "Geldpolitik", 0, dict(policy_rate=1, yield_2y=2, date="2026-12-11",
                                   next_due_at="2026-12-12T01:00:00+00:00",
                                   next_due_precision="official_scheduled_time"), "FRESH", NOW.isoformat())
        self.assertEqual(events(data), [])

    def test_stale_and_conflicting_rows_do_not_hide_other_events(self):
        data = batch()
        nz(data)
        record = canada(data)
        data["eligible_factors"] = 2
        for changes in ({"validation": "UNVERIFIED"}, {"freshness": "STALE"},
                        {"checked_at": (NOW + timedelta(seconds=1)).isoformat()},
                        {"expires_at": NOW.isoformat()}, {"last_error": "SOURCE_UNAVAILABLE"},
                        {"next_due_at": "2026-12-14T12:30:00+00:00"}):
            with self.subTest(changes=changes):
                data["currencies"]["CAD"]["Inflation"] = dict(record, **changes)
                self.assertEqual([e.currency for e in events(data)], ["NZD"])
        data["currencies"]["CAD"]["Inflation"] = record
        self.assertEqual(len(events(data, NOW + timedelta(minutes=59))), 2)
        self.assertEqual([e.currency for e in events(data, NOW + timedelta(hours=1))], ["NZD"])

    def test_missing_proof_or_wrong_clock_fails_closed(self):
        for changes in ({"source_url": None}, {"series_id": "wrong"}, {"source": "other"},
                        {"next_due_precision": None}, {"next_due_at": None},
                        {"next_due_precision": "date_only_start_of_NZ_day"},
                        {"reference_period": "2026-09"}, {"checked_at": "invalid"},
                        {"source_url": CAD_URL + "1410028701"}):
            data = batch()
            record = canada(data)
            record["observation"].update(changes)
            self.assertEqual(events(data), [])
        data = batch()
        record = canada(data)
        record["next_due_at"] = record["observation"]["next_due_at"] = "2026-12-14T13:00:00+00:00"
        self.assertEqual(events(data), [])

    def test_exact_timestamp_expires_at_deadline(self):
        now = live.timestamp("2026-12-14T13:29:59+00:00")
        data = batch(now)
        canada(data)
        self.assertEqual(len(events(data, now)), 1)
        self.assertEqual(events(data, now + timedelta(seconds=1)), [])

    def test_nz_cutoff_is_local_day_not_berlin_or_utc(self):
        data = batch()
        nz(data)
        due = live.timestamp("2026-12-16T11:00:00+00:00")
        self.assertEqual(events(data, due - timedelta(seconds=1))[0].date, "2026-12-17")
        self.assertEqual(events(data, due), [])

    def test_quarterly_schedule_matches_previous_period_and_keeps_cutoff(self):
        for code, factor, day, period, release, cutoff, link, expected in (
                ("NZD", "GDP", "2026-06-30", "2026-Q2", None, "2026-12-16T11:00:00Z",
                 NZ_URL + "gross-domestic-product-june-2026-quarter/", ("2026-12-16", "22:45")),
                ("NZD", "Inflation", "2026-09-30", "2026-Q3", None, "2027-01-26T11:00:00Z",
                 NZ_URL + "consumers-price-index-september-2026-quarter/", ("2027-01-26", "22:45")),
                ("NZD", "Arbeitsmarkt", "2026-09-30", "2026-Q3", None, "2027-02-02T11:00:00Z",
                 NZ_URL + "labour-market-statistics-september-2026-quarter/", ("2027-02-02", "22:45")),
                ("CAD", "GDP", "2026-09-30", "2026-Q3", "2026-11-30", "2027-03-01T05:00:00Z",
                 CAD_URL + "3610010401", ("2027-03-01", "14:30"))):
            with self.subTest(factor=factor, code=code):
                data = batch()
                record = add(data, code, factor, day, cutoff, link, frequency="quarterly",
                             reference_period=period, release_date_known=release)
                original = copy.deepcopy(data)
                event, = events(data)
                self.assertEqual((event.date, event.clock), expected)
                self.assertEqual(event.zone, "MEZ")
                self.assertEqual(data, original)
                self.assertFalse(events(data, live.timestamp(cutoff)))
                record["observation"]["reference_period"] = "2026-Q1"
                self.assertFalse(events(data)[0].clock)
                record["observation"]["reference_period"] = period
                if code == "CAD":
                    record["observation"]["release_date_known"] = "2026-12-01"
                else:
                    record["observation"]["source_url"] = link.replace("2026", "2025")
                self.assertFalse(events(data)[0].clock)

    def test_auckland_calendar_converts_across_both_dst_changes(self):
        for factor, period, utc, berlin in (
                ("GDP", "2026-Q3", "2026-12-16T21:45:00Z", "2026-12-16 22:45"),
                ("GDP", "2026-Q4", "2027-03-17T21:45:00Z", "2027-03-17 22:45"),
                ("GDP", "2027-Q1", "2027-06-16T22:45:00Z", "2027-06-17 00:45"),
                ("Inflation", "2026-Q4", "2027-01-26T21:45:00Z", "2027-01-26 22:45"),
                ("Inflation", "2027-Q1", "2027-04-22T22:45:00Z", "2027-04-23 00:45"),
                ("Arbeitsmarkt", "2026-Q4", "2027-02-02T21:45:00Z", "2027-02-02 22:45"),
                ("Arbeitsmarkt", "2027-Q1", "2027-05-04T22:45:00Z", "2027-05-05 00:45")):
            due = live.timestamp(utc)
            notice = calendar.quarter_notice("NZD", factor, due - timedelta(seconds=1))
            self.assertEqual(notice, (period, due))
            self.assertEqual(notice[1].astimezone(calendar.BERLIN).strftime("%Y-%m-%d %H:%M"), berlin)
            self.assertNotEqual(calendar.quarter_notice("NZD", factor, due), notice)
        self.assertIsNone(calendar.quarter_notice("NZD", "Inflation", live.timestamp("2027-05-01T00:00:00Z")))
        self.assertIsNone(calendar.quarter_notice("NZD", "GDP", NOW - timedelta(days=1)))
        self.assertIsNone(calendar.quarter_notice("NZD", "GDP", NOW.replace(tzinfo=None)))

    def test_quarter_notice_covers_cutoff_window_only_and_filters_currency(self):
        for code, start, end, text in (
                ("NZD", "2026-12-16T11:00:00Z", "2026-12-16T21:45:00Z", "16.12.2026 um 22:45"),
                ("CAD", "2027-03-01T05:00:00Z", "2027-03-01T13:30:00Z", "01.03.2027 um 14:30")):
            for quote, at, expected in (
                    (code, live.timestamp(start)-timedelta(seconds=1), 0),
                    (code, live.timestamp(start), 1),
                    (code, live.timestamp(end)-timedelta(seconds=1), 1),
                    (code, live.timestamp(end), 0),
                    ("USD", live.timestamp(start), 0)):
                ui = MagicMock()
                ui.checkbox.return_value = True
                with patch.object(live, "load", return_value={}), patch.object(live, "now_utc", return_value=at):
                    calendar.render_release_calendar(ui, "EUR", quote)
                self.assertEqual(sum(text in c.args[0] for c in ui.markdown.call_args_list), expected)

    def test_japan_basic_tabulation_requires_same_month_and_both_calendar_dates(self):
        data = batch()
        cutoff = "2026-12-24T15:00:00+00:00"
        record = add(data, "JPY", "Arbeitsmarkt", "2026-10-31", cutoff,
                     "https://www.e-stat.go.jp/en/stat-search/file-download?fileKind=0&statInfId=000031831358",
                     reference_period="2026-10", release_date_known="2026-12-01")
        original = copy.deepcopy(data)
        event, = events(data)
        self.assertEqual((event.date, event.clock, event.zone), ("2026-12-25", "00:30", "MEZ"))
        self.assertEqual(data, original)
        self.assertFalse(events(data, live.timestamp(cutoff)))
        self.assertFalse(live.eligible(record, live.timestamp(cutoff), "Arbeitsmarkt", "JPY")[0])
        for key, value in (("reference_period", "2026-09"), ("release_date_known", "2026-12-02")):
            with patch.dict(record["observation"], {key:value}):
                self.assertEqual(events(data)[0].clock, "")

    def test_japan_notice_rollover_and_berlin_summer_time(self):
        for day, period, clock in (("2026-12-25","2026-11","00:30"),
                                   ("2027-01-29","2026-12","00:30"),
                                   ("2027-03-02","2027-01","00:30"),
                                   ("2027-03-30","2027-02","01:30")):
            planned = datetime.fromisoformat(day + "T08:30:00+09:00")
            notice = calendar.japan_labour_notice(planned - timedelta(seconds=1))
            self.assertEqual(notice[2:], (period, planned))
            self.assertEqual(notice[3].astimezone(calendar.BERLIN).strftime("%H:%M"), clock)
            self.assertNotEqual(calendar.japan_labour_notice(planned), notice)
        self.assertIsNone(calendar.japan_labour_notice(planned))
        self.assertIsNone(calendar.japan_labour_notice(NOW.replace(tzinfo=None)))
        self.assertIsNone(calendar.japan_labour_notice(NOW-timedelta(days=1)))

    def test_japan_monthly_notice_survives_expired_observation_and_respects_pair(self):
        for quote in ("JPY", "CAD"):
            ui = MagicMock()
            ui.checkbox.return_value = True
            at = live.timestamp("2026-12-24T15:00:00Z")
            with patch.object(live, "load", return_value={}), patch.object(live, "now_utc", return_value=at):
                calendar.render_release_calendar(ui, "EUR", quote)
            text = " ".join(call.args[0] for call in ui.markdown.call_args_list)
            self.assertEqual(text.count("25.12.2026 um 00:30"), int(quote == "JPY"))
            self.assertEqual(text.count("kohyo26.pdf"), int(quote == "JPY"))

    def test_tokyo_and_toronto_dates_are_not_artificial_times(self):
        for code, factor, day, due, link, expected in (
                ("JPY", "Arbeitsmarkt", "2026-10-31", "2026-12-24T15:00:00+00:00",
                 "https://www.e-stat.go.jp/en/stat-search/file-download?fileKind=0&statInfId=000031831358",
                 "2026-12-25"),
                ("CAD", "GDP", "2026-09-30", "2027-03-01T05:00:00+00:00", CAD_URL + "3610010401",
                 "2027-03-01")):
            data = batch()
            record = add(data, code, factor, day, due, link)
            event, = events(data)
            self.assertEqual((event.date, event.clock), (expected, ""))
            record["next_due_at"] = record["observation"]["next_due_at"] = (
                live.timestamp(due) + timedelta(hours=1)).isoformat()
            self.assertEqual(events(data), [])

    def test_berlin_dst_and_shorter_north_american_transition(self):
        # During March, Toronto has already changed clocks and Berlin has not.
        now = live.timestamp("2027-03-14T10:00:00+00:00")
        data = batch(now)
        add(data, "CAD", "Inflation", "2027-01-01", "2027-03-15T12:30:00+00:00",
            CAD_URL + "1810000401", reference_period="2027-01")
        add(data, "AUD", "Inflation", "2027-02-01", "2027-03-30T00:30:00+00:00",
            ABS_URL + "CPI/3.10001.10.50.M")
        data["eligible_factors"] = 2
        self.assertEqual([(e.clock, e.zone) for e in events(data, now)], [("13:30", "MEZ"), ("02:30", "MESZ")])

    def test_bls_requires_release_state_and_matching_successor(self):
        data = batch()
        link = "https://www.dol.gov/newsroom/economicdata/cpi_12102026.pdf"
        due = "2027-01-13T13:30:00+00:00"
        embargo = "2026-12-10T13:30:00+00:00"
        add(data, "USD", "Inflation", "2026-11-01", due, "https://fred.stlouisfed.org/series/CPIAUCNS",
            bls_release_period="2026-11", bls_release_url=link, bls_proof_source="DOL_PDF",
            published_at=embargo, bls_embargo_ends_at=embargo)
        self.assertEqual(events(data), [])
        state = dict(period="2026-11", embargo_ends_at=embargo, next_due_at=due,
                     release_url=link, schedule_url="https://www.bls.gov/schedule/news_release/cpi.htm")
        data["bls_release_states"] = {"Inflation": state}
        self.assertEqual(events(data)[0].publisher, "BLS")
        state["next_due_at"] = "2027-01-14T13:30:00+00:00"
        self.assertEqual(events(data), [])

    def test_real_panel_and_pair_toggle_use_one_read_per_render(self):
        from streamlit.testing.v1 import AppTest
        data = batch()
        nz(data)
        canada(data)["observation"]["source_title"] = "DO_NOT_DISPLAY"
        data["eligible_factors"] = 2
        code = ("import streamlit as st\nfrom release_calendar import render_release_calendar\n"
                "render_release_calendar(st, 'CAD', 'USD')")
        with patch.object(live, "load", return_value=data) as load, patch.object(live, "now_utc", return_value=NOW):
            app = AppTest.from_string(code).run()
            self.assertFalse(app.exception)
            markup = " ".join(item.value for item in app.markdown)
            self.assertIn("Auckland · Uhrzeit offen", markup)
            self.assertNotIn("DO_NOT_DISPLAY", markup)
            self.assertNotIn("00:00", markup)
            self.assertIn("14:30 MEZ", markup)
            self.assertIn("Eurostat-Wochenkalender", markup)
            app.checkbox[0].check().run()
            self.assertNotIn("Eurostat-Wochenkalender", " ".join(item.value for item in app.markdown))
            self.assertFalse(app.exception)
            self.assertNotIn("Auckland", " ".join(item.value for item in app.markdown))
            self.assertIn("USD", app.caption[-1].value)
            self.assertEqual(load.call_count, 2)

    def test_no_private_status_or_untrusted_label_in_empty_panel(self):
        ui = MagicMock()
        data = batch()
        canada(data)["observation"]["source"] = "DO_NOT_DISPLAY"
        with patch.object(live, "load", return_value=data), patch.object(live, "now_utc", return_value=NOW):
            calendar.render_release_calendar(ui, "DO_NOT_DISPLAY", "USD")
        self.assertNotIn("DO_NOT_DISPLAY", str(ui.mock_calls))
        ui.info.assert_called_once()
        ui.checkbox.assert_not_called()


class GDPNoticeTests(unittest.TestCase):
    def test_next_notice_per_market_even_without_batch(self):
        notice = calendar.gdp_agenda(NOW, [])
        self.assertEqual([(c, ts.isoformat(), source) for c,ts,_,source,_ in notice], [
            ("USD","2026-12-23T14:30:00+01:00","BEA"),
            ("JPY","2027-02-15T00:50:00+01:00","ESRI")])
        self.assertEqual(calendar.gdp_agenda(NOW, [], ["CHF","EUR"]), [])
        self.assertFalse(calendar.gdp_agenda(NOW.replace(tzinfo=None), []))
        self.assertFalse(calendar.gdp_agenda(NOW - timedelta(days=1), []))

    def test_no_duplicate_or_override_of_batch(self):
        row = calendar.Event("USD","GDP","BEA","2026-12-23","14:30","MEZ")
        for day in ("2026-12-23", "2026-12-29"):
            self.assertFalse(calendar.gdp_agenda(NOW, [row._replace(date=day)], ["USD"]))
        self.assertEqual(len(calendar.gdp_agenda(NOW,[row._replace(factor="Inflation")],["USD"])),1)

    def test_expiry_and_second_estimate_start_at_first_publication(self):
        at = datetime(2026,12,23,13,30,tzinfo=timezone.utc)
        self.assertEqual(calendar.gdp_agenda(at, [], ["USD"]), [])
        first = datetime(2027,2,14,23,50,tzinfo=timezone.utc)
        self.assertIn("erste Schätzung", calendar.gdp_agenda(first-timedelta(seconds=1),[])[0][2])
        (code, second, stage, _, _), = calendar.gdp_agenda(first, [])
        self.assertEqual(code,"JPY")
        self.assertIn("zweite Schätzung",stage)
        self.assertEqual(second.isoformat(),"2027-03-09T00:50:00+01:00")
        self.assertFalse(calendar.gdp_agenda(second, []))


class PolicyScheduleTests(unittest.TestCase):
    def test_calendar_covers_g8_with_official_links(self):
        from urllib.parse import urlsplit
        agenda = calendar.policy_agenda(NOW)
        self.assertEqual(len(agenda),8)
        self.assertEqual({row.currency for row,_ in agenda},set(live.CURRENCIES))
        self.assertEqual([row.currency for row,_ in agenda if row.index_only],["NZD"])
        self.assertEqual([row.currency for row,_ in agenda if row.clock],["EUR","CAD","AUD","CHF"])
        for row, _ in agenda:
            for url in (row.link, row.time_source):
                if not url:
                    continue
                parsed = urlsplit(url)
                self.assertEqual(parsed.scheme,"https")
                self.assertIsNone(parsed.username)
                self.assertFalse(parsed.query)
                self.assertIn(parsed.hostname, {"www.snb.ch","www.boj.or.jp","www.rba.gov.au",
                    "www.rbnz.govt.nz","www.bankofcanada.ca","www.federalreserve.gov",
                    "www.ecb.europa.eu","www.bankofengland.co.uk"})

    def test_berlin_clock_removes_announcement_at_exact_instant(self):
        for code, deadline, display in (
            ("EUR","2026-12-17T13:15:00Z","14:15"),
            ("AUD","2027-02-09T03:30:00Z","04:30"),
            ("CAD","2027-01-27T14:45:00Z","15:45"),
            ("CHF","2027-03-18T08:30:00Z","09:30")):
            with self.subTest(currency=code):
                at = live.timestamp(deadline)
                (_,label), = calendar.policy_agenda(at-timedelta(seconds=1),[code])
                self.assertIn(display+" MEZ",label)
                self.assertEqual(calendar.policy_agenda(at,[code]),[])

    def test_unknown_time_visible_through_whole_local_day_without_invented_clock(self):
        for code,end in (("GBP","2026-12-18T00:00:00Z"),("JPY","2026-12-18T15:00:00Z"),
                         ("USD","2027-01-28T05:00:00Z"),("NZD","2027-02-10T11:00:00Z")):
            at = live.timestamp(end)
            (_,label), = calendar.policy_agenda(at-timedelta(seconds=1),[code])
            self.assertIn("möglicherweise",label)
            self.assertNotIn("MEZ",label)
            self.assertNotIn("00:00",label)
            self.assertIn("Zeitzone offen" if code=="GBP" else "Uhrzeit offen",label)
            self.assertEqual(calendar.policy_agenda(at,[code]),[])
        self.assertFalse(calendar.policy_agenda(NOW.replace(tzinfo=None)))
        self.assertFalse(calendar.policy_agenda(NOW-timedelta(days=1)))
        self.assertFalse(calendar.policy_agenda(NOW+timedelta(days=120)))

    def test_pair_filter_applies_to_independent_calendars_during_outage(self):
        ui = MagicMock()
        ui.checkbox.return_value = True
        with patch.object(live,"load",return_value={}),patch.object(live,"now_utc",return_value=NOW), \
                patch("requests.sessions.Session.request",side_effect=AssertionError):
            calendar.render_release_calendar(ui,"NZD","JPY")
        markup = " ".join(call.args[0] for call in ui.markdown.call_args_list)
        self.assertIn("Bank of Japan",markup)
        self.assertIn("15.02.2027 um 00:50 Uhr",markup)
        self.assertNotIn("BEA",markup)
        self.assertIn("nur über den Suchindex belegt",markup)
        self.assertNotIn("Eurostat",markup)
        self.assertNotIn("Federal Reserve",markup)
        self.assertNotIn("fx-releases",markup)
        self.assertEqual(ui.checkbox.call_count,1)


if __name__ == "__main__":
    unittest.main()


class CalendarExportTests(unittest.TestCase):
    def downloads(self, data, pair=None, now=NOW):
        ui = MagicMock()
        ui.checkbox.return_value = bool(pair)
        before = copy.deepcopy(data)
        with patch.object(live, "load", return_value=data) as load, patch.object(live, "now_utc", return_value=now), \
                patch("requests.sessions.Session.request", side_effect=AssertionError):
            calendar.render_release_calendar(ui, *(pair or ("USD", "EUR")))
        load.assert_called_once_with()
        self.assertEqual(data, before)
        files = {}
        for call in ui.container.return_value.download_button.call_args_list:
            self.assertEqual(call.kwargs["mime"], "text/calendar")
            self.assertEqual(call.kwargs["on_click"], "ignore")
            raw = call.kwargs["data"]
            self.assertTrue(raw.endswith(b"END:VCALENDAR\r\n"))
            self.assertNotIn(b"\n", raw.replace(b"\r\n", b""))
            for line in raw.split(b"\r\n"):
                self.assertLessEqual(len(line), 75)
                line.decode("utf-8")
            files[call.kwargs["file_name"]] = raw.replace(b"\r\n ", b"").decode("utf-8")
        return files

    def test_pair_only_includes_verified_times_within_the_window(self):
        data = batch()
        canada(data)["observation"]["source_title"] = "PRIVATE_MARKER"
        nz(data)
        data["eligible_factors"] = 2
        files = self.downloads(data, ("CAD", "EUR"))
        short = files["FX-CAD-EUR-14T.ics"]
        self.assertEqual(short.count("BEGIN:VEVENT"), 2)
        self.assertIn("DTSTART:20261214T133000Z", short)
        self.assertIn("DTSTART:20261217T131500Z", short)
        self.assertIn("SUMMARY:CAD · Verbraucherpreise", short)
        self.assertIn("SUMMARY:EUR · Zinsentscheidung", short)
        self.assertNotIn("NZD", short)
        self.assertNotIn("PRIVATE_MARKER", str(files))
        full = files["FX-CAD-EUR-Alle.ics"]
        self.assertEqual(full.count("BEGIN:VEVENT"), 3)
        self.assertIn("DTSTART:20270127T144500Z", full)
        for field in ("URL:", "ATTENDEE:", "VALARM", "ORGANIZER:", "METHOD:", "DTEND:", "DURATION:"):
            self.assertNotIn(field, full)

    def test_unconfirmed_clocks_cannot_turn_into_midnight_appointments(self):
        data = batch()
        nz(data)
        self.assertEqual(self.downloads(data, ("NZD", "GBP")), {})
        full = self.downloads(data)["FX-G8-Alle.ics"]
        self.assertNotIn("DTSTART:20261216T110000Z", full)
        self.assertNotIn("Bank of Japan", full)
        self.assertNotIn("Federal Reserve", full)
        self.assertNotIn("Bank of England", full)
        self.assertNotIn("Eurostat", full)

    def test_standalone_announcements_survive_absent_batch_and_expire_on_time(self):
        now = live.timestamp("2026-12-16T21:44:59Z")
        data = self.downloads({}, ("JPY", "NZD"), now)
        full = data["FX-JPY-NZD-Alle.ics"]
        self.assertIn("DTSTART:20261216T214500Z", full)
        self.assertIn("DTSTART:20270214T235000Z", full)
        self.assertIn("4. Quartal 2026 · erste Schätzung", full)
        self.assertIn("2026-Q3", full)
        self.assertNotIn("BEA", full)
        next_files = self.downloads({}, ("JPY", "NZD"), now + timedelta(seconds=1))
        self.assertNotIn("DTSTART:20261216T214500Z", str(next_files))

    def test_nonexistent_and_ambiguous_berlin_clocks(self):
        from calendar_view import _timed_event
        row = calendar.Event("CAD", "Inflation", "StatCan", "2027-03-28", "02:30", "MEZ")
        self.assertIsNone(_timed_event(row))
        self.assertIsNone(_timed_event(row._replace(zone="MESZ")))
        row = row._replace(date="2027-10-31")
        self.assertEqual(_timed_event(row).utc.isoformat(), "2027-10-31T01:30:00+00:00")
        self.assertEqual(_timed_event(row._replace(zone="MESZ")).utc.isoformat(), "2027-10-31T00:30:00+00:00")
        self.assertIsNone(_timed_event(row._replace(publisher="UNVERIFIED")))

    def test_same_event_has_same_uid_across_downloads_and_filters(self):
        def ids(data):
            return {line for line in data.splitlines() if line.startswith("UID:")}
        short = self.downloads({}, ("USD", "EUR"))["FX-USD-EUR-14T.ics"]
        full = self.downloads({}, now=NOW + timedelta(minutes=5))["FX-G8-Alle.ics"]
        self.assertEqual(len(ids(short)), 2)
        self.assertTrue(ids(short) < ids(full))
        self.assertEqual(len(ids(full)), full.count("BEGIN:VEVENT"))
        starts = [line for line in full.splitlines() if line.startswith("DTSTART:")]
        self.assertEqual(starts, sorted(starts))

    def test_window_is_inclusive_with_no_past_or_duplicate_releases(self):
        from calendar_view import Appointment, _downloads
        item = Appointment(NOW + timedelta(days=14), "USD", "Arbeitsmarkt", "BLS")
        ui = MagicMock()
        _downloads(ui, [item, item, item._replace(utc=NOW), item._replace(utc=item.utc+timedelta(minutes=1)),
                        item._replace(currency="CAD")], NOW, ("USD", "JPY"))
        short, full = ui.download_button.call_args_list
        self.assertEqual(short.kwargs["data"].count(b"BEGIN:VEVENT"), 1)
        self.assertEqual(full.kwargs["data"].count(b"BEGIN:VEVENT"), 2)

    def test_line_folding_and_escaping_cannot_inject_active_properties(self):
        from calendar_view import Appointment, _ical
        title = "ä" * 85 + ",;\\\r\nBEGIN:VALARM"
        raw = _ical([Appointment(NOW+timedelta(hours=1), "USD", title, "BLS")], NOW)
        for line in raw.split(b"\r\n"):
            line.decode("utf-8")
            self.assertLessEqual(len(line), 75)
        self.assertNotIn(b"\r\nBEGIN:VALARM", raw)
        self.assertIn(r"\,\;\\\nBEGIN:VALARM", raw.replace(b"\r\n ", b"").decode("utf-8"))
