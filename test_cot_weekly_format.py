"""Synthetic selected-prefix CFTC weekly format, never a captured response.

Only positions 1/2/3/4/9/10 are source-bound in source-boundaries.md. Remaining
columns below are invented padding, not a claim about a fixed full file width.
Annual archives stay named; software tests do not establish live availability.
"""
import csv
from datetime import date, timedelta
import io
from pathlib import Path
import socket
import tempfile
import unittest
from unittest.mock import patch

import requests

import cot_context as cot
from test_cot_context import Client, NOW, archive, csv_body
from test_live_cot_validation import functions_namespace


MARKETS = {
    "EUR": ("099741", "EURO FX - CHICAGO MERCANTILE EXCHANGE"),
    "GBP": ("096742", "BRITISH POUND - CHICAGO MERCANTILE EXCHANGE"),
    "CHF": ("092741", "SWISS FRANC - CHICAGO MERCANTILE EXCHANGE"),
    "CAD": ("090741", "CANADIAN DOLLAR - CHICAGO MERCANTILE EXCHANGE"),
    "AUD": ("232741", "AUSTRALIAN DOLLAR - CHICAGO MERCANTILE EXCHANGE"),
    "NZD": ("112741", "NZ DOLLAR - CHICAGO MERCANTILE EXCHANGE"),
    "JPY": ("097741", "JAPANESE YEN - CHICAGO MERCANTILE EXCHANGE"),
}
ANNUAL_HEADER = [
    "Market and Exchange Names", "CFTC Contract Market Code",
    "As of Date in Form YYMMDD", "As of Date in Form YYYY-MM-DD",
    "Noncommercial Positions-Long (All)", "Noncommercial Positions-Short (All)",
]


def weekly_row(currency="EUR", *, as_of="2026-12-01", long=0, short=0, width=12):
    code, market = MARKETS[currency]
    day = date.fromisoformat(as_of)
    return [market, day.strftime("%y%m%d"), as_of, code,
            "0", "0", "0", "0", str(long), str(short)] + ["0"] * (width - 10)


def headerless(rows):
    stream = io.StringIO(newline="")
    csv.writer(stream).writerows(rows)
    return stream.getvalue().encode("utf-8")


def full_client():
    client = Client()
    client.responses[cot.WEEKLY_URL] = headerless([weekly_row(c) for c in MARKETS])
    for year in range(2026, 2022, -1):
        end = date(year, 10, 20)
        end -= timedelta(days=(end.weekday() - 1) % 7)
        rows = []
        for code, market in MARKETS.values():
            for weeks in range(5 if year == 2023 else 6):
                day = end - timedelta(weeks=weeks)
                # Existing weak-CDF percentile: 11 historical negatives plus
                # the current genuine zero among 24 reports produce exactly 50%.
                net = -1 if (2026 - year) * 6 + weeks < 11 else 1
                rows.append([market, code, day.strftime("%y%m%d"), day.isoformat(),
                             max(net, 0), max(-net, 0)])
        client.responses[cot.HISTORY_URL.format(year=year)] = archive(csv_body(rows, ANNUAL_HEADER))
    return client


class WeeklyFormatTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory(prefix="synthetic-cot-weekly-")
        self.addCleanup(self.directory.cleanup)
        self.path = Path(self.directory.name) / "cot_context.json"
        self.network_attempts = 0

        def blocked(*args, **kwargs):
            self.network_attempts += 1
            raise AssertionError("OFFLINE_NETWORK_ATTEMPT")

        for owner, name in ((requests.adapters.HTTPAdapter, "send"),
                            (socket, "create_connection"), (socket, "getaddrinfo"),
                            (socket.socket, "connect"), (socket.socket, "connect_ex")):
            guard = patch.object(owner, name, side_effect=blocked)
            guard.start()
            self.addCleanup(guard.stop)
        self.addCleanup(lambda: self.assertEqual(self.network_attempts, 0,
                                                "even caught network attempts fail"))

    def test_headerless_weekly_bootstraps_all_seven_and_reaches_actual_ui_reader(self):
        client = full_client()
        result = cot.collect_context(client, NOW, self.path)
        self.assertEqual(result["status"], "UPDATED", result)
        raw = self.path.read_bytes()
        snapshot = cot.decode_context(raw, NOW)
        self.assertIsNotNone(snapshot)
        self.assertEqual(snapshot["weekly_codes"], sorted(code for code, _ in MARKETS.values()))
        for code, _ in MARKETS.values():
            current = [r for r in snapshot["records"]
                       if r["code"] == code and r["as_of"] == "2026-12-01"]
            self.assertEqual(current, [{"code": code, "as_of": "2026-12-01", "long": 0, "short": 0}])
        self.assert_actual_ui(snapshot, NOW)
        self.assertEqual(client.calls, [cot.CALENDAR_URL, cot.WEEKLY_URL] +
                         [cot.HISTORY_URL.format(year=y) for y in range(2026, 2022, -1)])

    def assert_actual_ui(self, snapshot, now):
        ns = functions_namespace(real_publication=True)
        ns["load_live_cot_context"].return_value = snapshot
        rows = {r["Währung"]: r for r in ns["get_live_cot_rows"](now)}
        for currency in MARKETS:
            self.assertEqual(rows[currency]["status"], "VALID", rows[currency])
            self.assertEqual(rows[currency]["Perzentil"], "50.0%")
            self.assertEqual(int(rows[currency]["Stichprobe"]), 24)
            self.assertEqual(rows[currency]["Bericht (As-of)"], "2026-12-01")
        self.assertNotEqual(rows["USD"]["status"], "VALID")
        self.assertEqual(rows["USD"]["Perzentil"], "N/A")

    def parse(self, rows):
        return cot._csv_records(headerless(rows), NOW, weekly=True)

    def test_selected_prefix_accepts_consistent_width_without_losing_first_row(self):
        for width in (10, 12, 16):
            with self.subTest(width=width):
                records = self.parse([weekly_row(width=width),
                                      weekly_row("GBP", long=7, short=9, width=width)])
                self.assertEqual(len(records), 2)
                first = next(r for r in records if r["code"] == "099741")
                self.assertEqual(first, {"code": "099741", "as_of": "2026-12-01",
                                         "long": 0, "short": 0})
                gbp = next(r for r in records if r["code"] == "096742")
                self.assertEqual((gbp["long"], gbp["short"]), (7, 9))
        one_row = cot._csv_records(b"\xef\xbb\xbf" + headerless([weekly_row()]), NOW, weekly=True)
        self.assertEqual(one_row, [{"code": "099741", "as_of": "2026-12-01",
                                   "long": 0, "short": 0}])

    def test_other_market_name_with_comma_remains_one_csv_field(self):
        other = weekly_row()
        other[0], other[3] = "Synthetic, other market - EXCHANGE", "555555"
        body = headerless([other, weekly_row("JPY")])
        self.assertIn(b'"Synthetic, other market - EXCHANGE"', body)
        records = cot._csv_records(body, NOW, weekly=True)
        self.assertEqual([r["code"] for r in records], ["097741"])

    def test_rejects_truncated_and_variable_width_rows(self):
        cases = ([weekly_row()[:9]],
                 [weekly_row(), weekly_row("GBP")[:-1]],
                 [weekly_row(), weekly_row("GBP") + ["0"]])
        for rows in cases:
            with self.subTest(widths=[len(r) for r in rows]), self.assertRaises(ValueError):
                self.parse(rows)

    def test_strict_csv_rejects_unterminated_or_broken_quotes(self):
        for body in (b'"unclosed,261201,2026-12-01,099741,0,0,0,0,0,0\n',
                     b'"EURO FX"broken,261201,2026-12-01,099741,0,0,0,0,0,0\n'):
            with self.subTest(body=body), self.assertRaises(ValueError):
                cot._csv_records(body, NOW, weekly=True)

    def test_both_date_aliases_must_agree_and_future_reports_fail(self):
        mismatch = weekly_row()
        mismatch[1] = "261124"
        impossible = weekly_row()
        impossible[2] = "2026-02-31"
        for row in (mismatch, impossible, weekly_row(as_of="2026-12-08")):
            with self.subTest(dates=row[1:3]), self.assertRaises(ValueError):
                self.parse([row])

    def test_missing_negative_nonfinite_or_nonnumeric_positions_never_become_zero(self):
        for index in (8, 9):
            for value in ("", " ", "-1", "NaN", "inf", "1.5", "True", "bad"):
                row = weekly_row()
                row[index] = value
                with self.subTest(index=index, value=value), self.assertRaises(ValueError):
                    self.parse([row])

    def test_identical_duplicate_collapses_and_conflict_is_not_keep_last(self):
        row = weekly_row()
        self.assertEqual(len(self.parse([row, row.copy()])), 1)
        conflict = row.copy()
        conflict[8] = "1"
        for rows in ([row, conflict], [conflict, row]):
            with self.subTest(order=[r[8] for r in rows]), self.assertRaises(ValueError):
                self.parse(rows)

    def test_shifted_prefix_and_non_ascii_or_wrong_width_codes_are_rejected(self):
        original = weekly_row()
        cases = [["shift"] + original]
        for code in ("0997410", "99741", "０９９７４１", "09x741"):
            row = original.copy()
            row[3] = code
            cases.append(row)
        for row in cases:
            with self.subTest(prefix=row[:4]), self.assertRaises(ValueError):
                self.parse([row])

    def test_selected_market_names_must_match_all_seven_codes(self):
        for currency in MARKETS:
            row = weekly_row(currency)
            row[0] = "USD INDEX - ICE FUTURES U.S."
            with self.subTest(currency=currency), self.assertRaises(ValueError):
                self.parse([row])

    def test_named_weekly_and_annual_remain_supported_without_positional_opt_in(self):
        named = [[market, code, "261201", "2026-12-01", 0, 0]
                 for code, market in MARKETS.values()]
        body = csv_body(named, ANNUAL_HEADER)
        default = cot._csv_records(body, NOW)
        self.assertEqual(cot._csv_records(body, NOW, weekly=True), default)
        self.assertEqual(cot._annual(archive(body), NOW, 2026), default)
        self.assertEqual({r["code"] for r in default}, {v[0] for v in MARKETS.values()})

    def test_anonymous_annual_or_default_parser_never_uses_weekly_adapter(self):
        body = headerless([weekly_row()])
        with self.assertRaises(ValueError):
            cot._csv_records(body, NOW)
        with self.assertRaises(ValueError):
            cot._annual(archive(body), NOW, 2026)

    def test_mixed_header_and_data_schemas_are_rejected(self):
        named = csv_body([[MARKETS["EUR"][1], "099741", "261201", "2026-12-01", 0, 0]],
                         ANNUAL_HEADER)
        partial = weekly_row()
        partial[0], partial[3] = "Market and Exchange Names", "555555"
        cases = (named + headerless([weekly_row()]),
                 headerless([weekly_row(), ANNUAL_HEADER]),
                 headerless([partial, weekly_row()]))
        for body in cases:
            with self.subTest(body=body[:55]), self.assertRaises(ValueError):
                cot._csv_records(body, NOW, weekly=True)

    def test_error_state_recovers_after_full_hour_without_resetting_cooldown(self):
        broken = full_client()
        broken.responses[cot.WEEKLY_URL] = headerless([weekly_row()[:9]])
        self.assertEqual(cot.collect_context(broken, NOW, self.path),
                         {"status": "ERROR", "reason": "COT_WEEKLY_INVALID"})
        before = self.path.read_bytes()
        failed = cot.decode_context(before, NOW)
        self.assertEqual(failed["records"], [])
        self.assertIsNone(failed["fetched_at"])
        ns = functions_namespace(real_publication=True)
        ns["load_live_cot_context"].return_value = failed
        self.assertTrue(all(r["percentile"] is None
                            for r in ns["get_live_cot_rows"](NOW)))
        ready = full_client()
        self.assertEqual(cot.collect_context(ready, NOW + timedelta(minutes=59), self.path),
                         {"status": "COOLDOWN", "reason": "COT_WEEKLY_INVALID"})
        self.assertEqual(ready.calls, [])
        self.assertEqual(self.path.read_bytes(), before)
        recovered_at = NOW + timedelta(minutes=60)
        self.assertEqual(cot.collect_context(ready, recovered_at, self.path)["status"], "UPDATED")
        recovered = cot.decode_context(self.path.read_bytes(), recovered_at)
        self.assertIsNone(recovered["last_error"])
        self.assertEqual(recovered["last_attempt_at"], recovered_at.isoformat())
        self.assert_actual_ui(recovered, recovered_at)


if __name__ == "__main__":
    unittest.main()
