"""Offline checks for Japan MOF and US Treasury identity, date and failure handling."""

from datetime import datetime, timezone
import unittest
from unittest.mock import Mock

import requests

from official_yields import JAPAN_MOF_CURRENT_URL, fetch_japan_mof_2y, parse_japan_mof_2y


FIXTURE = """Interest Rate (September 2026),,,(Unit : %)
Date,1Y,2Y,3Y
2026/9/3,1.563,1.85,1.994
2026/9/4,1.546,1.83,1.955
,,,
"If you cannot download the latest csv data, clear the browser cache.",,,
"""
NOW = datetime(2026, 9, 7, 12, tzinfo=timezone.utc)


def official_response(url, text, month="202609", **changes):
    if url in (TREASURY_XML_URL, TREASURY_TEXTVIEW_URL):
        field = "data" if url == TREASURY_XML_URL else "type"
        url += f"?{field}=daily_treasury_yield_curve&field_tdr_date_value_month={month}"
    fields = dict(url=url, text=text, status_code=200, headers={}, history=[])
    fields.update(changes)
    return Mock(**fields)


class JapanMofYieldTests(unittest.TestCase):
    def parse(self, text=FIXTURE, target="2026-09-07", now=NOW):
        return parse_japan_mof_2y(text, target, now=now)

    def test_exact_series_value_and_provenance(self):
        result = self.parse()
        self.assertEqual(result["value"], 1.83)
        self.assertEqual(result["observation_date"], "2026-09-04")
        self.assertEqual(result["source"], "Japan MOF 2Y constant maturity")
        self.assertEqual(result["source_url"], JAPAN_MOF_CURRENT_URL)
        self.assertNotIn("publication_date", result)

    def test_target_and_now_both_bound_selection(self):
        self.assertEqual(self.parse(target="2026-09-03")["value"], 1.85)
        self.assertEqual(self.parse(target="2099-01-01", now="2026-09-03")["value"], 1.85)
        self.assertIsNone(self.parse(target="2026-08-31"))

    def test_units_and_identity_are_required(self):
        for text in (FIXTURE.replace("Unit : %", "Unit : basis points"),
                     FIXTURE.replace("Date,1Y,2Y,3Y", "Date,1Y,20Y,3Y"),
                     FIXTURE.replace("Date,1Y,2Y,3Y", "Date,2Y,2Y,3Y")):
            with self.subTest(text=text[:50]), self.assertRaises(ValueError):
                self.parse(text)

    def test_caption_binds_all_dates_even_beyond_requested_day(self):
        for caption in ("September 2025", "October 2026", "Sept 2026", "", "September 0000"):
            with self.subTest(caption=caption), self.assertRaisesRegex(ValueError, "MOF_MONTH_INVALID"):
                self.parse(FIXTURE.replace("September 2026", caption))
        with self.assertRaisesRegex(ValueError, "MOF_MONTH_INVALID"):
            self.parse(FIXTURE + "2026/10/1,1,2,3\n", target="2026-09-03")

    def test_ambiguous_metadata_is_not_verified(self):
        for other in ("(Unit : bp)", "(Unit : %)", "Interest Rate (October 2026)"):
            client = Mock()
            text = FIXTURE.replace(",,,(", f",{other},,(")
            client.get.return_value = official_response(JAPAN_MOF_CURRENT_URL, text)
            self.assertIsNone(fetch_japan_mof_2y(NOW, client=client, now=NOW))
            client.get.assert_called_once()

    def test_previous_month_can_survive_year_boundary(self):
        text = FIXTURE.replace("September", "December").replace("2026/9/", "2026/12/")
        text = text.replace("2026/12/4", "2026/12/30") + "2026/12/31,,-,\n"
        day = "2027-01-04"
        self.assertEqual(self.parse(text, day, day)["observation_date"], "2026-12-30")
        with self.assertRaisesRegex(ValueError, "MOF_NONTRADING_DAY"):
            self.parse(text.replace(",-,", ",2,"), day, day)

    def test_japan_closure_on_import_storage_and_frontier(self):
        import live_data as live
        now = datetime(2028, 1, 5, tzinfo=timezone.utc)
        record = dict(frequency="daily", unit="percent per annum", yield_2y=1.5,
                      source="Japan MOF 2Y constant maturity", source_url=JAPAN_MOF_CURRENT_URL)
        for day in ("2026-12-31", "2027-01-01", "2026-01-02", "2028-01-03", "2027-01-04"):
            allowed = day == "2027-01-04"
            month = "December" if day[5:7] == "12" else "January"
            text = (f"Interest Rate ({month} {day[:4]}),(Unit : %)\nDate,2Y\n"
                    f"{day.replace('-', '/')},1.5\n")
            client = Mock()
            client.get.return_value = official_response(JAPAN_MOF_CURRENT_URL, text)
            with self.subTest(day=day):
                self.assertEqual(bool(fetch_japan_mof_2y(day, client, now)), allowed)
                self.assertEqual(live._verified_2y("JPY", dict(record, date=day)), allowed)
                self.assertEqual(bool(live._yield_frontier("JPY", day, now)), allowed)
        self.assertTrue(live._yield_frontier("USD", "2026-12-31", now))

    def test_nonfinite_and_implausible_values_rejected(self):
        for value in ("NaN", "inf", "-inf", "30.01", "-5.01", "oops"):
            with self.subTest(value=value), self.assertRaises(ValueError):
                self.parse(FIXTURE.replace(",1.83,", f",{value},"))

    def test_zero_and_negative_yields_are_valid(self):
        for value in (0, -0.25, -5, 30):
            with self.subTest(value=value):
                self.assertEqual(self.parse(FIXTURE.replace(",1.83,", f",{value},"))["value"], value)

    def test_conflicts_rejected_identical_duplicates_allowed(self):
        self.assertEqual(self.parse(FIXTURE + "2026/9/4,1.546,1.83,1.955\n")["value"], 1.83)
        for value in ("1.84", "-"):
            with self.subTest(value=value), self.assertRaises(ValueError):
                self.parse(FIXTURE + f"2026/9/4,1.546,{value},1.955\n")

    def test_shifted_maturity_cannot_be_read_as_two_year_yield(self):
        for row in ("1.546,1.955", "1.546,1.62,1.83,1.955", "1.546,1.83"):
            with self.subTest(row=row), self.assertRaises(ValueError):
                self.parse(FIXTURE.replace("1.546,1.83,1.955", row))
        self.assertEqual(self.parse(FIXTURE.replace("1.546,1.83,1.955", ",1.83,"))["value"], 1.83)

    def test_missing_observation_is_not_zero(self):
        self.assertEqual(self.parse(FIXTURE.replace(",1.83,", ",-,"))["observation_date"], "2026-09-03")

    def test_damaged_date_cannot_revalidate_previous_day(self):
        for date in ("2026-9-4", "2026/9", "", "invalid"):
            with self.subTest(date=date), self.assertRaises(ValueError):
                self.parse(FIXTURE.replace("2026/9/4", date))

    def test_only_plain_decimal_yields(self):
        for value in ("1_2", "1e1", "1.83%", "１.８３"):
            with self.subTest(value=value), self.assertRaises(ValueError):
                self.parse(FIXTURE.replace(",1.83,", f",{value},"))

    def test_broken_csv_and_empty_metadata_are_handled(self):
        client = Mock()
        for text in ("\n" + FIXTURE, FIXTURE + '2026/9/7,1.3,"1.7'):
            client.get.return_value = official_response(JAPAN_MOF_CURRENT_URL, text)
            self.assertIsNone(fetch_japan_mof_2y("2026-09-07", client=client, now=NOW))

    def test_injected_transport_and_failure(self):
        client = Mock()
        client.get.return_value = official_response(JAPAN_MOF_CURRENT_URL, FIXTURE)
        self.assertEqual(fetch_japan_mof_2y("2026-09-07", client=client, now=NOW)["value"], 1.83)
        client.get.assert_called_once_with(JAPAN_MOF_CURRENT_URL, timeout=15, allow_redirects=False)
        client.get.return_value.raise_for_status.side_effect = requests.HTTPError("private details")
        self.assertIsNone(fetch_japan_mof_2y("2026-09-07", client=client, now=NOW))




from official_yields import (
    TREASURY_TEXTVIEW_URL, TREASURY_XML_URL, fetch_treasury_2y,
    parse_treasury_2y, parse_treasury_textview_2y,
)


class JapanMofCoverageTests(unittest.TestCase):
    def collect(self, text, *, target=NOW, now=NOW, durable=True, broken=False, **response):
        import os
        from pathlib import Path
        from tempfile import TemporaryDirectory
        from unittest.mock import patch
        from provider_transport import CollectorTransport

        http = Mock()
        http.get.return_value = official_response(JAPAN_MOF_CURRENT_URL, text, **response)
        with TemporaryDirectory() as tmp, patch.dict(os.environ, {"FX_COLLECTOR": "1"}), \
                patch("live_data.now_utc", return_value=now), \
                patch("builtins.print", side_effect=BrokenPipeError if broken else None) as log:
            transport = CollectorTransport(http, Path(tmp) / "status.json", clock=lambda: now, durable=durable)
            result = fetch_japan_mof_2y(target, client=transport, now=now)
            http.get.assert_called_once_with(JAPAN_MOF_CURRENT_URL, timeout=15, allow_redirects=False)
            self.assertNotIn("data_status", transport.usage["www.mof.go.jp"])
        return result, log

    def test_logging_is_by_date_and_not_by_physical_line_or_amount(self):
        for value in ("0", "-0.1", "1.20"):
            text = FIXTURE.replace(",1.83,", f",{value},") + "2026/9/3,1.546,1.85,1.955\n"
            quote, log = self.collect(text)
            log.assert_called_once_with("Japan MOF CSV LATEST_DATE_HAS_2Y")
            self.assertEqual(quote, parse_japan_mof_2y(text, NOW, now=NOW))

    def test_only_validated_missing_fields_support_the_other_message(self):
        for missing in ("", "-", "--"):
            text = FIXTURE.replace(",1.83,", f",{missing},") + '"ignored footer",,,\n'
            quote, log = self.collect(text)
            log.assert_called_once_with("Japan MOF CSV LATER_DATE_NO_2Y")
            self.assertEqual(quote, parse_japan_mof_2y(text, NOW, now=NOW))
            self.assertEqual(quote["observation_date"], "2026-09-03")

    def test_invalid_partial_and_unclassified_responses_are_silent(self):
        for text, options in ((FIXTURE.replace(",1.83,", ",broken,"), {}),
                              (FIXTURE + "2026/9/4,1.546,-,1.955\n", {}),
                              (FIXTURE.replace(",1.83,", ",-,").replace(",1.85,", ",-,"), {}),
                              (FIXTURE.replace("September", "August"), {}),
                              (FIXTURE, {"status_code":206}),
                              (FIXTURE, {"headers":{"Content-Range":"bytes 1-2/3"}})):
            quote, log = self.collect(text, **options)
            self.assertIsNone(quote)
            log.assert_not_called()
        for text, options in ((FIXTURE + "2026/9/8,1.546,-,1.955\n", {}),
                              (FIXTURE, {"target":"2026-09-03"}),
                              (FIXTURE, {"durable":False})):
            quote, log = self.collect(text, **options)
            self.assertEqual(quote, parse_japan_mof_2y(text, options.get("target", NOW), now=NOW))
            log.assert_not_called()

    def test_utc_request_after_tokyo_midnight_still_covers_the_entire_file(self):
        # The app can supply the preceding UTC date during the first hours in Tokyo.
        after_midnight = datetime(2026, 9, 7, 15, 5, tzinfo=timezone.utc)
        quote, log = self.collect(FIXTURE, target="2026-09-07", now=after_midnight)
        log.assert_called_once_with("Japan MOF CSV LATEST_DATE_HAS_2Y")
        self.assertEqual(quote, parse_japan_mof_2y(FIXTURE, NOW, now=NOW))

    def test_closed_log_stream_does_not_change_the_observation(self):
        quote, log = self.collect(FIXTURE, broken=True)
        log.assert_called_once_with("Japan MOF CSV LATEST_DATE_HAS_2Y")
        self.assertEqual(quote, parse_japan_mof_2y(FIXTURE, NOW, now=NOW))


# Header and the two latest September rows follow Treasury's published nominal
# TextView table (checked 2026-09-23):
# https://home.treasury.gov/resource-center/data-chart-center/interest-rates/TextView?type=daily_treasury_yield_curve&field_tdr_date_value_month=202609
# The surrounding markup is kept small so
# tests exercise its column identity, not Drupal's unrelated navigation/CSS.
TREASURY_TEXTVIEW_HEADERS = (
    'Date', '20 YR', '30 YR', 'Extrapolation Factor',
    '6 WEEKS BANK DISCOUNT', 'COUPON EQUIVALENT',
    '8 WEEKS BANK DISCOUNT', 'COUPON EQUIVALENT',
    '17 WEEKS BANK DISCOUNT', 'COUPON EQUIVALENT',
    '52 WEEKS BANK DISCOUNT', 'COUPON EQUIVALENT',
    '1 Mo', '1.5 Mo', '2 Mo', '3 Mo', '4 Mo', '6 Mo',
    '1 Yr', '2 Yr', '3 Yr', '5 Yr', '7 Yr', '10 Yr', '20 Yr', '30 Yr',
)
TREASURY_TEXTVIEW_ROWS = (
    ('09/21/2026', *('N/A',) * 11, '3.96', '4.02', '4.10', '4.17', '4.26', '4.27',
     '4.45', '4.76', '4.82', '4.83', '4.89', '4.96', '5.33', '5.29'),
    ('09/22/2026', *('N/A',) * 11, '3.97', '4.04', '4.09', '4.16', '4.26', '4.26',
     '4.43', '4.71', '4.81', '4.83', '4.89', '4.96', '5.33', '5.29'),
)


def treasury_textview_fixture(headers=TREASURY_TEXTVIEW_HEADERS,
                              rows=TREASURY_TEXTVIEW_ROWS,
                              heading='Daily Treasury Par Yield Curve Rates'):
    from html import escape
    head = ''.join(f'<th scope="col">{escape(value)}</th>' for value in headers)
    body = ''.join('<tr>' + ''.join(f'<td>{escape(value)}</td>' for value in row) + '</tr>'
                   for row in rows)
    return (f'<html><main><h4>{heading}</h4><a>Download CSV</a>'
            f'<table class="views-table"><thead><tr>{head}</tr></thead>'
            f'<tbody>{body}</tbody></table></main></html>')


def treasury_fixture(rows=(('2026-09-03','4.34'),('2026-09-04','4.37'))):
    entries=''.join(f'''<entry><category term="TreasuryDataWarehouseModel.DailyTreasuryYieldCurveRateDatum"/><content><m:properties>
    <d:NEW_DATE m:type="Edm.DateTime">{day}T00:00:00</d:NEW_DATE><d:BC_2YEAR m:type="Edm.Double">{value}</d:BC_2YEAR>
    </m:properties></content></entry>''' for day,value in rows)
    return f'''<feed xmlns="http://www.w3.org/2005/Atom" xmlns:d="http://schemas.microsoft.com/ado/2007/08/dataservices" xmlns:m="http://schemas.microsoft.com/ado/2007/08/dataservices/metadata"><title>DailyTreasuryYieldCurveRateData</title>{entries}</feed>'''


def sortable_treasury_table():
    # Minimal synthetic example of the December 2026 sortable TextView format.
    keys = ('Date', '1.5 Month', '1 Yr', '2 Yr', '20 Yr')
    header = ''.join(
        f'<th><button data-dfu-sort-key="{key}"><span>{key.replace("Month", "Mo")}</span>'
        '<span class="dfu-textview__table-sort-indicator" aria-hidden="true">↕</span>'
        '</button></th>' for key in keys)
    return ('<table data-dfu-textview-table="">'
            '<caption>Daily Treasury Par Yield Curve Rates - September 2026</caption>'
            f'<thead><tr>{header}</tr></thead><tbody>'
            '<tr><th>09/04/2026</th><td>4.04</td><td>4.20</td><td>4.37</td><td>5.11</td></tr>'
            '<tr><th>09/03/2026</th><td>4.05</td><td>4.21</td><td>4.34</td><td>5.13</td></tr>'
            '</tbody></table>')


class YieldResponseTests(unittest.TestCase):
    def test_invalid_success_does_not_refresh_or_retry(self):
        for endpoint, body in ((JAPAN_MOF_CURRENT_URL, FIXTURE),
                               (TREASURY_XML_URL, treasury_fixture()),
                               (TREASURY_TEXTVIEW_URL, sortable_treasury_table())):
            for status in (201, 203, 204, 206, 301, 302, 304, 307, 308, 'history', 'range', 'endpoint', 'extra', 'month'):
                with self.subTest(endpoint=endpoint, status=status):
                    response = official_response(endpoint, body)
                    if status == 'history':
                        response.history = [Mock()]
                    elif status == 'range':
                        response.headers = {'Content-Range': 'bytes 0-20/5000'}
                    elif status == 'endpoint':
                        response.url = response.url.replace(endpoint, endpoint + '/different')
                    elif status == 'extra':
                        response.url += '&other=1'
                    elif status == 'month':
                        response.url = (response.url.replace('202609', '202608') if '?' in response.url
                                        else response.url + '?month=202608')
                    else:
                        response.status_code = status
                    client = Mock()
                    backup = endpoint == TREASURY_TEXTVIEW_URL
                    client.get.side_effect = [requests.Timeout(), response] if backup else [response]
                    if endpoint == JAPAN_MOF_CURRENT_URL:
                        self.assertIsNone(fetch_japan_mof_2y(NOW, client, NOW))
                    else:
                        with self.assertRaisesRegex(ValueError, 'YIELD_RESPONSE_UNCONFIRMED'):
                            fetch_treasury_2y(NOW, client, NOW)
                    self.assertEqual(client.get.call_count, 2 if backup else 1)
                    for call in client.get.call_args_list:
                        self.assertIs(call.kwargs['allow_redirects'], False)

    def test_xml_mixed_request_month_rejected_even_if_latest_date_matches(self):
        mixed = treasury_fixture((('2026-08-31', '4.34'), ('2026-09-04', '4.37')))
        client = Mock()
        client.get.return_value = official_response(TREASURY_XML_URL, mixed)
        with self.assertRaisesRegex(ValueError, 'WRONG_REQUESTED_MONTH'):
            fetch_treasury_2y(NOW, client=client, now=NOW)
        client.get.assert_called_once()

    def test_numeric_weekend_is_never_a_new_two_year_close(self):
        with self.assertRaisesRegex(ValueError, 'NONTRADING_DAY'):
            parse_japan_mof_2y(FIXTURE.replace('2026/9/4', '2026/9/5'), NOW, NOW)
        with self.assertRaisesRegex(ValueError, 'NONTRADING_DAY'):
            parse_treasury_2y(treasury_fixture((('2026-09-05', '3.11'),)), NOW, NOW)
        with self.assertRaisesRegex(ValueError, 'NONTRADING_DAY'):
            parse_treasury_textview_2y(sortable_treasury_table().replace('09/04/2026', '09/05/2026'),
                                        NOW, '202609', NOW)


class TreasuryYieldTests(unittest.TestCase):
    def test_sortable_table_after_xml_timeout_preserves_series_and_observation_date(self):
        client = Mock()
        client.get.side_effect = [requests.Timeout(), official_response(TREASURY_TEXTVIEW_URL, sortable_treasury_table())]
        result = fetch_treasury_2y('2026-09-07', client=client, now=NOW)
        self.assertEqual((result['observation_date'], result['value']), ('2026-09-04', 4.37))
        self.assertEqual(result['series_id'], 'BC_2YEAR')
        self.assertTrue(result['source'].endswith('(TextView)'))
        self.assertIsNone(result['published_at'])
        self.assertEqual(client.get.call_count, 2)

    def test_sortable_table_rejects_wrong_caption_and_ambiguous_columns(self):
        html = sortable_treasury_table()
        for case in (html.replace('Par Yield', 'Par Real Yield'),
                     html.replace('September', 'August'), html + html,
                     html.replace('>2 Yr<', '>20 Yr<'), html.replace('key="2 Yr"', 'key="5 Yr"'),
                     html.replace('20 Yr', '2 Yr'), html.replace('↕', '5 Yr'),
                     html.replace('<td>4.37</td>', '')):
            with self.subTest(case=case[:70]), self.assertRaises(ValueError):
                parse_treasury_textview_2y(case, NOW, '202609', now=NOW)

    def test_malformed_number_rejected_in_both_treasury_formats(self):
        for number in ('4.3_7', '４.３７', '4.37%'):
            with self.subTest(number=number), self.assertRaises(ValueError):
                parse_treasury_textview_2y(sortable_treasury_table().replace('4.37', number),
                                           NOW, '202609', now=NOW)
            with self.subTest(number=number), self.assertRaises(ValueError):
                parse_treasury_2y(treasury_fixture().replace('4.37', number), NOW, now=NOW)

    def test_textview_exact_nominal_table_and_observation_date(self):
        now = datetime(2026, 9, 23, 9, tzinfo=timezone.utc)
        result = parse_treasury_textview_2y(
            treasury_textview_fixture(), '2026-09-23', '202609', now=now)
        self.assertEqual((result['value'], result['observation_date']), (4.71, '2026-09-22'))
        self.assertEqual(result['source'], 'US Treasury nominal 2Y constant maturity (TextView)')
        self.assertEqual(result['series_id'], 'BC_2YEAR')
        self.assertEqual(result['unit'], 'percent_per_annum')
        self.assertIsNone(result['published_at'])
        earlier = parse_treasury_textview_2y(
            treasury_textview_fixture(), '2026-09-21', '202609', now=now)
        self.assertEqual((earlier['value'], earlier['observation_date']), (4.76, '2026-09-21'))

    def test_textview_rejects_wrong_or_ambiguous_table_identity(self):
        now = datetime(2026, 9, 23, 9, tzinfo=timezone.utc)
        fixture = treasury_textview_fixture()
        cases = (
            fixture.replace('Daily Treasury Par Yield Curve Rates', 'Daily Treasury Par Real Yield Curve Rates'),
            fixture.replace('<th scope="col">2 Yr</th>', '<th scope="col">20 Yr</th>'),
            fixture.replace('<th scope="col">1 Yr</th>', '<th scope="col">2 Yr</th>'),
            fixture + fixture,
        )
        for case in cases:
            with self.subTest(case=case[:70]), self.assertRaises(ValueError):
                parse_treasury_textview_2y(case, '2026-09-23', '202609', now=now)

    def test_textview_rejects_bad_dates_values_and_wrong_month(self):
        now = datetime(2026, 9, 23, 9, tzinfo=timezone.utc)
        for rows in (
            TREASURY_TEXTVIEW_ROWS + (TREASURY_TEXTVIEW_ROWS[-1],),
            TREASURY_TEXTVIEW_ROWS[:-1] + (('09/24/2026', *TREASURY_TEXTVIEW_ROWS[-1][1:]),),
            TREASURY_TEXTVIEW_ROWS[:-1] + (('08/31/2026', *TREASURY_TEXTVIEW_ROWS[-1][1:]),),
            TREASURY_TEXTVIEW_ROWS[:-1] + (('09/22/2026', *TREASURY_TEXTVIEW_ROWS[-1][1:19], 'NaN', *TREASURY_TEXTVIEW_ROWS[-1][20:]),),
            TREASURY_TEXTVIEW_ROWS[:-1] + (('09/22/2026', *TREASURY_TEXTVIEW_ROWS[-1][1:19], 'N/A', *TREASURY_TEXTVIEW_ROWS[-1][20:]),),
        ):
            with self.subTest(rows=rows[-1][:2]), self.assertRaises(ValueError):
                parse_treasury_textview_2y(treasury_textview_fixture(rows=rows),
                                           '2026-09-23', '202609', now=now)

    def test_textview_only_after_xml_transport_failure(self):
        now = datetime(2026, 9, 23, 9, tzinfo=timezone.utc)
        client = Mock()
        client.get.side_effect = [requests.Timeout('xml timeout'),
                                  official_response(TREASURY_TEXTVIEW_URL, treasury_textview_fixture())]
        result = fetch_treasury_2y('2026-09-23', client=client, now=now)
        self.assertEqual((result['value'], result['observation_date']), (4.71, '2026-09-22'))
        self.assertEqual([call.args[0] for call in client.get.call_args_list],
                         [TREASURY_XML_URL, TREASURY_TEXTVIEW_URL])
        self.assertEqual(client.get.call_args_list[1].kwargs['params'],
                         {'type': 'daily_treasury_yield_curve', 'field_tdr_date_value_month': '202609'})

    def test_retryable_http_error_uses_textview_but_bad_request_does_not(self):
        now = datetime(2026, 9, 23, 9, tzinfo=timezone.utc)
        for status, fallback in ((503, True), (429, True), (400, False)):
            client = Mock()
            response = requests.Response()
            response.status_code = status
            error = requests.HTTPError('xml response failed', response=response)
            client.get.side_effect = [error, official_response(TREASURY_TEXTVIEW_URL, treasury_textview_fixture())]
            with self.subTest(status=status):
                if fallback:
                    self.assertEqual(fetch_treasury_2y('2026-09-23', client=client, now=now)['value'], 4.71)
                    self.assertEqual(client.get.call_count, 2)
                else:
                    with self.assertRaises(requests.HTTPError):
                        fetch_treasury_2y('2026-09-23', client=client, now=now)
                    client.get.assert_called_once()

    def test_xml_date_and_rate_must_be_non_null_scalars(self):
        feed = treasury_fixture()
        for field in ("NEW_DATE", "BC_2YEAR"):
            for flag in ("true", "1", "unknown", ""):
                invalid = feed.replace(f"<d:{field} ", f'<d:{field} m:null="{flag}" ')
                with self.subTest(field=field, flag=flag), self.assertRaises(ValueError):
                    parse_treasury_2y(invalid, "2026-09-07", now=NOW)
            for flag in ("false", "0"):
                valid = feed.replace(f"<d:{field} ", f'<d:{field} m:null="{flag}" ')
                self.assertEqual(parse_treasury_2y(valid, "2026-09-07", now=NOW)["value"], 4.37)
        for malformed in (feed.replace("4.37", "4<d:part/>.37"),
                          feed.replace("</d:NEW_DATE>", "<d:part/></d:NEW_DATE>")):
            with self.assertRaises(ValueError):
                parse_treasury_2y(malformed, "2026-09-07", now=NOW)

    def test_xml_semantic_failure_never_tries_textview(self):
        client = Mock()
        client.get.return_value = official_response(TREASURY_XML_URL, treasury_fixture((('2026-09-22', 'NaN'),)))
        with self.assertRaises(ValueError):
            fetch_treasury_2y('2026-09-23', client=client,
                              now=datetime(2026, 9, 23, 9, tzinfo=timezone.utc))
        client.get.assert_called_once()

    def test_empty_current_month_does_not_refresh_old_month_late(self):
        client = Mock()
        client.get.side_effect = [requests.Timeout('xml timeout'),
                                  official_response(TREASURY_TEXTVIEW_URL, treasury_textview_fixture(rows=()))]
        result = fetch_treasury_2y('2026-09-23', client=client,
                                   now=datetime(2026, 9, 23, 9, tzinfo=timezone.utc))
        self.assertIsNone(result)
        self.assertEqual(client.get.call_count, 2)

    def test_current_nominal_cmt_identity(self):
        result=parse_treasury_2y(treasury_fixture(),'2026-09-07',now=NOW)
        self.assertEqual((result['value'],result['observation_date']), (4.37,'2026-09-04'))
        self.assertEqual(result['equivalent_series_id'],'DGS2')
        self.assertEqual(result['unit'],'percent_per_annum')
        self.assertIsNone(result['published_at'])

    def test_wrong_real_feed_or_wrong_maturity_rejected(self):
        for old,new in [('DailyTreasuryYieldCurveRateData','DailyTreasuryRealYieldCurveRateData'),('BC_2YEAR','BC_20YEAR'),('Edm.Double','Edm.String')]:
            with self.assertRaises(ValueError):parse_treasury_2y(treasury_fixture().replace(old,new),'2026-09-07',now=NOW)

    def test_latest_bad_value_and_null_never_fall_back(self):
        for value in ('','NaN','Infinity','oops','-0.1','31'):
            with self.assertRaises(ValueError):parse_treasury_2y(treasury_fixture((('2026-09-03','4.34'),('2026-09-04',value))),'2026-09-07',now=NOW)
        text=treasury_fixture().replace('<d:BC_2YEAR m:type="Edm.Double">4.37','<d:BC_2YEAR m:type="Edm.Double" m:null="true">4.37')
        with self.assertRaises(ValueError):parse_treasury_2y(text,'2026-09-07',now=NOW)

    def test_duplicates_future_and_entity_rejected(self):
        for text in [treasury_fixture((('2026-09-04','4.37'),('2026-09-04','4.37'))),treasury_fixture((('2026-09-08','4.37'),)), '<!DOCTYPE feed>'+treasury_fixture()]:
            with self.assertRaises(ValueError):parse_treasury_2y(text,'2026-09-07',now=NOW)

    def test_month_boundary_previous_month_only_when_empty(self):
        client=Mock();client.get.side_effect=[official_response(TREASURY_XML_URL, treasury_fixture(())),official_response(TREASURY_XML_URL, treasury_fixture((('2026-08-31','4.34'),)), month='202608')]
        result=fetch_treasury_2y('2026-09-01',client=client,now=NOW)
        self.assertEqual(result['observation_date'],'2026-08-31')
        self.assertEqual([c.kwargs['params']['field_tdr_date_value_month'] for c in client.get.call_args_list],['202609','202608'])
        for call in client.get.call_args_list:self.assertEqual(call.kwargs['timeout'],20)

    def test_invalid_feed_no_backup_and_transport_error(self):
        client=Mock();client.get.return_value=official_response(TREASURY_XML_URL, treasury_fixture((('2026-09-04','NaN'),)))
        with self.assertRaises(ValueError):fetch_treasury_2y('2026-09-07',client=client,now=NOW)
        client.get.assert_called_once()
        client=Mock();client.get.return_value.raise_for_status.side_effect=requests.HTTPError('error')
        with self.assertRaises(requests.HTTPError):fetch_treasury_2y('2026-09-07',client=client,now=NOW)


class SameRowCurveTests(unittest.TestCase):
    """Optional columns must never change the selected two-year observation."""

    # Synthetic rows exercise reordered columns and wider maturity ranges.
    MOF = """Interest Rate (September 2026),,,,(Unit : %)
Date,10Y,2Y,20Y,5Y
2026/9/3,1.3,1.2,2.2,0.3
2026/9/4,1.5,1.1,2.4,-0.2
2026/9/7,1.7,-,2.5,0.2
"""

    def test_japan_uses_one_response_and_the_eligible_two_year_date(self):
        client = Mock()
        client.get.return_value = official_response(JAPAN_MOF_CURRENT_URL, self.MOF)
        result = fetch_japan_mof_2y(NOW, client=client, now=NOW)
        client.get.assert_called_once()
        self.assertEqual(result["observation_date"], "2026-09-04")
        self.assertEqual((result["value"], result["yield_5y"], result["yield_10y"]),
                         (1.1, -0.2, 1.5))
        earlier = parse_japan_mof_2y(self.MOF, "2026-09-03", now=NOW)
        self.assertEqual((earlier["yield_5y"], earlier["yield_10y"]), (0.3, 1.3))

    def test_japan_missing_or_conflicting_tenor_cannot_borrow_older_value(self):
        for raw in ("", "-", "--", "-5.01", "30.1", "inf", "1_2", "1e2", "２"):
            result = parse_japan_mof_2y(self.MOF.replace("-0.2", raw), NOW, now=NOW)
            self.assertNotIn("yield_5y", result)
            self.assertEqual((result["value"], result["yield_10y"]), (1.1, 1.5))
        for text in (self.MOF.replace("20Y", "10Y"),
                     self.MOF + "2026/9/4,1.6,1.1,2.4,-0.2\n",
                     self.MOF + "2026/9/4,-,1.1,2.4,-0.2\n"):
            result = parse_japan_mof_2y(text, NOW, now=NOW)
            self.assertNotIn("yield_10y", result)
            self.assertEqual((result["value"], result["yield_5y"]), (1.1, -0.2))

    def test_xml_reads_only_typed_nominal_fields_in_selected_entry(self):
        client = Mock()
        xml = treasury_fixture().replace(
            "4.37</d:BC_2YEAR>", '4.37</d:BC_2YEAR><d:BC_5YEAR m:type="Edm.Double">0</d:BC_5YEAR>'
            '<d:BC_10YEAR m:type="Edm.Double">4.67</d:BC_10YEAR>')
        client.get.return_value = official_response(TREASURY_XML_URL, xml)
        result = fetch_treasury_2y(NOW, client=client, now=NOW)
        client.get.assert_called_once()
        self.assertEqual((result["value"], result["yield_5y"], result["yield_10y"]),
                         (4.37, 0.0, 4.67))
        earlier = parse_treasury_2y(xml, "2026-09-03", now=NOW)
        self.assertNotIn("yield_5y", earlier)
        self.assertNotIn("yield_10y", earlier)

    def test_bad_optional_xml_cannot_affect_two_year_or_other_tenor(self):
        good = '<d:BC_5YEAR m:type="Edm.Double">4.76</d:BC_5YEAR>'
        xml = treasury_fixture().replace(
            "</m:properties>", good + '<d:BC_10YEAR m:type="Edm.Double">4.97</d:BC_10YEAR></m:properties>')
        for bad in (good * 2, good.replace('5YEAR', '15YEAR'), good.replace('Double', 'String'),
                    good.replace("m:type", 'm:null="true" m:type'),
                    *(good.replace("4.76", v) for v in ("-1", "31", "NaN", "4<d:part/>.76"))):
            prefix, match, suffix = xml.rpartition(good)
            self.assertTrue(match)
            payload = prefix + bad + suffix
            result = parse_treasury_2y(payload, NOW, now=NOW)
            self.assertEqual((result["value"], result["yield_10y"]), (4.37, 4.97))
            self.assertNotIn("yield_5y", result)

    def test_treasury_textview_uses_exact_legacy_columns_and_one_fallback(self):
        client = Mock()
        client.get.side_effect = [requests.Timeout(), official_response(TREASURY_TEXTVIEW_URL, treasury_textview_fixture())]
        result = fetch_treasury_2y("2026-09-23", client=client, now="2026-09-23")
        self.assertEqual(client.get.call_count, 2)
        self.assertEqual((result["value"], result["yield_5y"], result["yield_10y"]),
                         (4.71, 4.83, 4.96))
        for text in (treasury_textview_fixture().replace(">1 Yr<", ">10 Yr<"),
                     treasury_textview_fixture().replace(">4.96<", ">N/A<")):
            result = parse_treasury_textview_2y(text, "2026-09-23", "202609", now="2026-09-23")
            self.assertNotIn("yield_10y", result)
            self.assertEqual((result["value"], result["yield_5y"]), (4.71, 4.83))

    def test_sortable_textview_requires_unambiguous_table_positions(self):
        html = sortable_treasury_table().replace("1 Yr", "5 Yr").replace("20 Yr", "10 Yr")
        result = parse_treasury_textview_2y(html, NOW, "202609", now=NOW)
        self.assertEqual((result["value"], result["yield_5y"], result["yield_10y"]),
                         (4.37, 4.20, 5.11))
        # A horizontal merge can leave the raw count intact while moving
        # the 10Y value into the 2Y slot. Never fall back to the older row.
        shifted = html.replace('<td>4.20</td><td>4.37</td><td>5.11</td>',
                               '<td colspan="2">4.20</td><td>5.11</td><td>5.60</td>')
        client = Mock()
        client.get.side_effect = [requests.Timeout(), official_response(TREASURY_TEXTVIEW_URL, shifted)]
        with self.assertRaises(ValueError):
            fetch_treasury_2y(NOW, client=client, now=NOW)
        self.assertEqual(client.get.call_count, 2)

    def test_textview_rejects_spans_through_two_year_in_both_formats(self):
        sortable = sortable_treasury_table()
        legacy = treasury_textview_fixture(('Date', '1 Yr', '2 Yr', '5 Yr', '10 Yr'),
            [('09/04/2026', '4.20', '4.37', '4.83', '5.11'),
             ('09/03/2026', '4.21', '4.34', '4.81', '5.13')])
        for html, header in ((sortable, '<th><button data-dfu-sort-key="2 Yr"'),
                             (legacy, '<th scope="col">2 Yr')):
            for kind in ('colspan', 'rowspan'):
                for cell in (header, '<td>4.20', '<td>4.37', '<td>4.21'):
                    merged = html.replace(cell, cell.replace('>', f' {kind}="2">', 1))
                    with self.subTest(kind=kind, cell=cell), self.assertRaises(ValueError):
                        parse_treasury_textview_2y(merged, NOW, '202609', now=NOW)
        prior = legacy.replace('<thead>', '<thead><tr><th rowspan="3">Group</th></tr>')
        with self.assertRaises(ValueError):
            parse_treasury_textview_2y(prior, NOW, '202609', now=NOW)

    def test_textview_preserves_two_year_when_only_later_cells_merge(self):
        html = treasury_textview_fixture(('Date', '2 Yr', '5 Yr', '10 Yr'),
            [('09/04/2026', '4.37', '4.83', '5.11'),
             ('09/03/2026', '4.34', '4.81', '5.13')])
        for merged in (html.replace('<td>4.83</td><td>5.11</td>', '<td colspan="2">N/A</td>'),
                       html.replace('<td>4.83', '<td rowspan="2">4.83').replace('<td>4.81</td>', ''),
                       html.replace('<td>5.11', '<td colspan="2">5.11')):
            for day, expected in (('2026-09-04', 4.37), ('2026-09-03', 4.34)):
                result = parse_treasury_textview_2y(merged, day, "202609", now=NOW)
                self.assertEqual(result["value"], expected)
                self.assertNotIn("yield_5y", result)
                self.assertNotIn("yield_10y", result)


class YieldTimeTests(unittest.TestCase):
    def invalid(self):
        from datetime import timedelta
        from zoneinfo import ZoneInfo
        return (None, "", " ", 0, False, [], {}, "2026-09-07junk", "2026-09-07T04:30:00",
                "2026-09-07T04:30:00-00:00", "2026-09-07T04:30:00+00:60",
                "2026-09-07T04:30:00.1234567Z", NOW.replace(tzinfo=None),
                NOW.replace(tzinfo=timezone(timedelta(hours=15))),
                datetime(2026, 3, 8, 2, 15, tzinfo=ZoneInfo("America/New_York")))

    def test_bad_checks_and_targets_stop_before_transport(self):
        for bad in self.invalid():
            for day, now in [(NOW, bad), (bad, NOW)]:
                client = Mock()
                self.assertIsNone(fetch_japan_mof_2y(day, client=client, now=now))
                with self.assertRaises(ValueError):
                    fetch_treasury_2y(day, client=client, now=now)
                client.get.assert_not_called()

    def test_invalid_instants_cannot_read_offline_representations(self):
        for bad in self.invalid():
            for fn, args in [(parse_japan_mof_2y, (FIXTURE, NOW)),
                             (parse_treasury_2y, (treasury_fixture(), NOW)),
                             (parse_treasury_textview_2y, (sortable_treasury_table(), NOW, "202609"))]:
                with self.assertRaises(ValueError):
                    fn(*args, now=bad)

    def test_new_york_calendar_limits_all_forms_of_same_instant(self):
        feed = treasury_fixture()
        for stamp in ("2026-09-04T03:59:59.999999Z", "2026-09-04T05:59:59.999999+02:00",
                      "2026-09-03T23:59:59.999999-04:00"):
            with self.assertRaisesRegex(ValueError, "FUTURE"):
                parse_treasury_2y(feed, NOW, now=stamp)
            self.assertEqual(parse_treasury_2y(feed, stamp, now=NOW)["observation_date"], "2026-09-03")
        for stamp in ("2026-09-04T04:00:00Z", "2026-09-04", NOW):
            self.assertEqual(parse_treasury_2y(feed, NOW, now=stamp)["observation_date"], "2026-09-04")

    def test_tokyo_clock_and_explicit_calendar_bounds(self):
        target = "2026-09-04"
        before = "2026-09-03T14:59:59.999999Z"
        self.assertEqual(parse_japan_mof_2y(FIXTURE, target, now=before)["observation_date"], "2026-09-03")
        for stamp in ("2026-09-04T00:00:00+09:00", "2026-09-03T15:00:00Z", target):
            self.assertEqual(parse_japan_mof_2y(FIXTURE, target, now=stamp)["observation_date"], target)

    def test_network_time_is_frozen_across_month_change_and_fallback(self):
        from unittest.mock import patch
        import official_yields as module
        client = Mock()
        client.get.side_effect = [requests.Timeout(), official_response(
            TREASURY_TEXTVIEW_URL, sortable_treasury_table())]
        with patch.object(module, "datetime", wraps=datetime) as clock:
            clock.now.side_effect = [datetime(2026, 10, 1, 3, 59, tzinfo=timezone.utc)]
            result = fetch_treasury_2y("2026-10-01", client=client)
            clock.now.assert_called_once()
        self.assertEqual(client.get.call_count, 2)
        self.assertTrue(result["observation_date"].startswith("2026-09-"))
        for call in client.get.call_args_list:
            self.assertEqual(call.kwargs["params"]["field_tdr_date_value_month"], "202609")


if __name__ == '__main__':unittest.main()
