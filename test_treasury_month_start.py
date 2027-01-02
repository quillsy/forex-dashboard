"""Offline Treasury boundary checks. All quoted rates here are test fixtures."""

from datetime import datetime, timedelta, timezone
import unittest
from unittest.mock import Mock

import requests

import live_data as live
from official_yields import (
    TREASURY_TEXTVIEW_URL, TREASURY_XML_URL, fetch_treasury_2y,
    parse_treasury_2y, parse_treasury_textview_2y,
)
from test_official_yields import official_response, treasury_fixture, treasury_textview_fixture


def xml(rows, month="202612", **changes):
    return official_response(TREASURY_XML_URL, treasury_fixture(rows), month=month, **changes)


def table(day):
    return treasury_textview_fixture(headers=("Date", "2 Yr", "5 Yr", "10 Yr"),
                                     rows=((day, "3.60", "3.75", "4.00"),))


class TreasuryMonthStartTests(unittest.TestCase):
    def test_only_the_last_possible_close_before_the_opening_session(self):
        for target, close in (
            ("2027-01-01", "2026-12-31"), ("2027-01-02", "2026-12-31"),
            ("2027-01-03", "2026-12-31"), ("2029-01-01", "2028-12-29"),
            ("2026-08-01", "2026-07-31"), ("2026-08-02", "2026-07-31"),
        ):
            with self.subTest(target=target):
                client = Mock()
                month = close[:7].replace("-", "")
                client.get.return_value = xml(((close, "3.60"),), month)
                result = fetch_treasury_2y(target, client=client, now=target)
                client.get.assert_called_once_with(TREASURY_XML_URL, params={
                    "data": "daily_treasury_yield_curve", "field_tdr_date_value_month": month,
                }, timeout=20, allow_redirects=False)
                self.assertEqual(result["observation_date"], close)
                self.assertEqual(result["series_id"], "BC_2YEAR")
                self.assertEqual(result["value"], 3.6)
                self.assertIsNone(result["published_at"])

    def test_empty_or_incomplete_december_cannot_reach_an_older_close(self):
        for rows in ((), (("2026-12-30", "3.60"),)):
            client = Mock()
            client.get.return_value = xml(rows)
            self.assertIsNone(fetch_treasury_2y("2027-01-02", client=client, now="2027-01-02"))
            client.get.assert_called_once()

    def test_bad_december_response_is_never_an_alternate_source_trigger(self):
        for response in (
            xml((("2026-11-30", "3.60"),)), xml((("2026-12-31", "NaN"),)),
            xml((("2026-12-31", "3.60"),), status_code=206),
            xml((("2026-12-31", "3.60"),), month="202701"),
        ):
            client = Mock()
            client.get.return_value = response
            with self.assertRaises(ValueError):
                fetch_treasury_2y("2027-01-03", client=client, now="2027-01-03")
            client.get.assert_called_once()

    def test_404_is_terminal_including_the_first_possible_new_york_session(self):
        for instant, month in (
            ("2027-01-04T04:59:59.999999Z", "202612"),
            ("2027-01-04T05:00:00Z", "202701"),
            ("2026-08-03T04:00:00Z", "202608"),
        ):
            with self.subTest(instant=instant):
                client = Mock()
                response = requests.Response()
                response.status_code = 404
                client.get.return_value = response
                with self.assertRaises(requests.HTTPError):
                    fetch_treasury_2y("2028-01-01", client=client, now=instant)
                client.get.assert_called_once()
                self.assertEqual(client.get.call_args.kwargs["params"]["field_tdr_date_value_month"], month)

    def test_only_a_transport_failure_can_use_same_month_textview(self):
        for day in ("12/30/2026", "12/31/2026"):
            client = Mock()
            client.get.side_effect = [requests.Timeout(), official_response(
                TREASURY_TEXTVIEW_URL, table(day), month="202612")]
            result = fetch_treasury_2y("2027-01-03", client=client, now="2027-01-03")
            self.assertEqual([x.kwargs["params"]["field_tdr_date_value_month"]
                              for x in client.get.call_args_list], ["202612", "202612"])
            if day == "12/30/2026":
                self.assertIsNone(result)
            else:
                self.assertEqual(result["observation_date"], "2026-12-31")
                self.assertEqual((result["value"], result["yield_5y"], result["yield_10y"]),
                                 (3.6, 3.75, 4.0))

    def test_neither_representation_nor_storage_accepts_a_new_year_quote(self):
        now = datetime(2027, 1, 4, 17, tzinfo=timezone.utc)
        with self.assertRaisesRegex(ValueError, "TREASURY_NONTRADING_DAY"):
            parse_treasury_2y(treasury_fixture((("2027-01-01", "3.60"),)), now, now=now)
        with self.assertRaisesRegex(ValueError, "TREASURY_NONTRADING_DAY"):
            parse_treasury_textview_2y(table("01/01/2027"), now, "202701", now=now)
        self.assertIsNone(live._yield_frontier("USD", "2027-01-01", now))

    def test_prior_close_does_not_extend_rate_or_policy_deadlines(self):
        now = datetime(2027, 1, 2, 17, tzinfo=timezone.utc)
        client = Mock()
        client.get.return_value = xml((("2026-12-31", "3.60"),))
        quote = fetch_treasury_2y(now, client=client, now=now)
        obs = dict(policy_rate=3.6, yield_2y=quote["value"], date=quote["observation_date"],
                   frequency="daily", unit="percent per annum", source=quote["source"],
                   source_url=quote["source_url"], series_id="BC_2YEAR (FRED equivalent DGS2)",
                   policy_verified_at=now.isoformat())
        record = live.build_record("Geldpolitik", 20, obs, "FRESH", now.isoformat())
        self.assertEqual(record["expires_at"], "2027-01-15T00:00:00+00:00")
        due = now + timedelta(hours=1)
        self.assertTrue(live.eligible(record, due - timedelta(microseconds=1), "Geldpolitik", "USD")[0])
        self.assertFalse(live.eligible(record, due, "Geldpolitik", "USD")[0])
        self.assertFalse(live._verified_2y("USD", dict(obs, date="2027-01-01")))
