"""Synthetic selected-prefix CFTC weekly format, never a captured response.

Only positions 1/2/3/4/9/10 are source-bound in source-boundaries.md. Remaining
columns below are invented padding, not a claim about a fixed full file width.
Annual archives stay named; software tests do not establish live availability.
"""
import csv
from datetime import date, timedelta
import io
import json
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

    def test_cboe_alphanumeric_identifier_does_not_invalidate_fx_week(self):
        other = weekly_row()
        other[0], other[3] = "VIX FUTURES - CBOE FUTURES EXCHANGE", "1170E1"
        client = full_client()
        client.responses[cot.WEEKLY_URL] = headerless([other] + [weekly_row(c) for c in MARKETS])
        self.assertEqual(cot.collect_context(client, NOW, self.path)["status"], "UPDATED")
        snapshot = cot.decode_context(self.path.read_bytes(), NOW)
        self.assertEqual(set(snapshot["weekly_codes"]), cot.LIVE_CODES)
        self.assertFalse(any(row["code"] == "1170E1" for row in snapshot["records"]))
        self.assert_actual_ui(snapshot, NOW)

    @staticmethod
    def other_contract(symbol="ANT0F1", name="ANTHROPIC", day="2026-12-28"):
        row = weekly_row(as_of=day, long=777, short=888)
        row[0] = f"{name} PERPETUAL - COINBASE DERIVATIVES, LLC"
        row[3] = symbol
        return row

    def test_confirmed_letter_prefixes_do_not_block_or_add_fx(self):
        names = [("ANT0F1", "ANTHROPIC"), ("NVDAF1", "NVIDIA"),
                 ("SPCXF1", "SPACEX"), ("MU00F1", "MICRON")]
        stamp = NOW.replace(year=2027, month=1, day=2)
        for day, size in (("2026-12-21", 3), ("2026-12-28", 4)):
            tracked = [weekly_row(code, as_of=day, long=i, short=7 - i)
                       for i, code in enumerate(MARKETS)]
            reference = cot._csv_records(headerless(tracked), stamp, weekly=True)
            extra = [self.other_contract(code, name, day) for code, name in names[:size]]
            for rows in (extra + tracked, tracked + extra, tracked[:2] + extra + tracked[2:]):
                with self.subTest(day=day, rows=len(rows)):
                    parsed = cot._csv_records(headerless(rows), stamp, weekly=True)
                    self.assertEqual(parsed, reference)
                    self.assertEqual({row["code"] for row in parsed}, cot.LIVE_CODES)
                    self.assertEqual(len(parsed), 7)
            with self.assertRaisesRegex(ValueError, "COT_NO_LIVE_CODES"):
                cot._csv_records(headerless(extra), stamp, weekly=True)

    def test_unrelated_prefix_exception_is_bound_to_code_name_width_and_date(self):
        stamp = NOW.replace(year=2027, month=1, day=2)
        tracked = weekly_row("JPY", as_of="2026-12-28")
        for field, value in ((0, MARKETS["EUR"][1]), (0, "OTHER MARKET"),
                             (3, "ANT0F2"), (3, "A12345"), (3, "ant0f1"), (3, "SPCXF1"),
                             (3, "099741"), (3, "ＡNT0F1"), (1, "261221"), (2, "2026-12-21")):
            row = self.other_contract()
            row[field] = value
            with self.subTest(field=field, value=value), self.assertRaises(ValueError):
                cot._csv_records(headerless([row, tracked]), stamp, weekly=True)
        for row in (self.other_contract(day="2026-12-21"), self.other_contract()[:-1],
                    self.other_contract("MU00F1", "MICRON", "2026-12-21")):
            with self.assertRaises(ValueError):
                cot._csv_records(headerless([tracked, row]), stamp, weekly=True)
        with self.assertRaises(ValueError):
            cot._csv_records(headerless([weekly_row("JPY", as_of="2026-12-21"),
                                         self.other_contract("MU00F1", "MICRON", "2026-12-21")]),
                               stamp, weekly=True)

    def test_verified_names_require_ascii_in_both_source_formats(self):
        for currency in MARKETS:
            row = weekly_row(currency)
            row[0] = row[0].replace("CHICAGO", "CH\u0131CAGO")
            named = [[row[i] for i in (0, 3, 1, 2, 8, 9)]]
            with self.subTest(currency=currency), self.assertRaisesRegex(ValueError, "COT_MARKET_CONFLICT"):
                self.parse([row])
            with self.subTest(currency=currency), self.assertRaisesRegex(ValueError, "COT_MARKET_CONFLICT"):
                cot._csv_records(csv_body(named, ANNUAL_HEADER), NOW)
            row[0] = "   " + MARKETS[currency][1].lower().replace(" ", "   ")
            self.assertEqual(self.parse([row]), self.parse([weekly_row(currency)]))

    def test_verified_non_fx_labels_cannot_migrate_to_an_unrelated_numeric_code(self):
        stamp = NOW.replace(year=2027, month=1, day=2)
        tracked = weekly_row("JPY", as_of="2026-12-28")
        for code, (name, _) in cot._OTHER_WEEKLY_MARKETS.items():
            for other_code, label in ((code, name.replace("COINBASE", "COINBA\u017fE")),
                                      ("555555", name), ("1170E1", name), ("13874+", name)):
                other = self.other_contract()
                other[0], other[3] = label, other_code
                with self.subTest(code=code, other=other_code), self.assertRaises(ValueError):
                    cot._csv_records(headerless([other, tracked]), stamp, weekly=True)

    def test_consolidated_index_codes_do_not_block_or_change_fx_records(self):
        # CFTC Historical Special Announcements, May 5, 2023. Synthetic positions.
        rows = [weekly_row(currency) for currency in MARKETS]
        indices = []
        for name, code in (("S&P 500", "13874+"), ("NASDAQ 100", "20974+"), ("DJIA", "12460+")):
            row = weekly_row(long=17, short=9)
            row[0], row[3] = name + " CONSOLIDATED", code
            indices.append(row)
        self.assertEqual(self.parse(indices + rows), self.parse(rows))
        client = full_client()
        client.responses[cot.WEEKLY_URL] = headerless(indices + rows)
        self.assertEqual(cot.collect_context(client, NOW, self.path)["status"], "UPDATED")
        snapshot = cot.decode_context(self.path.read_bytes(), NOW)
        self.assertEqual(set(snapshot["weekly_codes"]), cot.LIVE_CODES)
        self.assertTrue(all(r["code"] in cot.LIVE_CODES for r in snapshot["records"]))
        self.assert_actual_ui(snapshot, NOW)

    def test_plus_suffix_cannot_replace_fx_codes_or_mask_invalid_identifiers(self):
        for currency in MARKETS:
            row = weekly_row(currency)
            row[3] = "13874+"
            with self.subTest(currency=currency), self.assertRaisesRegex(ValueError, "COT_MARKET_CONFLICT"):
                self.parse([weekly_row("JPY"), row])
        for bad in ("1387++", "+38741", "138+41", "1387A+", "13874-", "13874＋", "13874+1"):
            row = weekly_row()
            row[0], row[3] = "OTHER MARKET", bad
            with self.subTest(bad=bad), self.assertRaisesRegex(ValueError, "COT_INVALID_CONTRACT"):
                self.parse([row, weekly_row("JPY")])

    def test_alphanumeric_identifier_cannot_override_tracked_currency(self):
        row = weekly_row()
        row[3] = "1170E1"
        with self.assertRaisesRegex(ValueError, "COT_MARKET_CONFLICT"):
            self.parse([weekly_row("JPY"), row])
        row[0] = "OTHER MARKET"
        for code in ("1170e1", "1170E", "1170E10", "1170É1", "117 E1", "ABCDEF"):
            row[3] = code
            with self.subTest(code=code), self.assertRaises(ValueError):
                self.parse([row, weekly_row("JPY")])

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

    def test_named_rows_cannot_shift_fields_into_an_implicit_index(self):
        row = [MARKETS["GBP"][1], MARKETS["GBP"][0], "261201", "2026-12-01", 3, 0]
        for cells in (["extra"] + row, row[:-1], row + ["extra"]):
            body = csv_body([cells], ANNUAL_HEADER)
            with self.subTest(width=len(cells)), self.assertRaisesRegex(ValueError, "COT_ROW_WIDTH"):
                cot._csv_records(body, NOW, weekly=True)
            with self.assertRaisesRegex(ValueError, "COT_ROW_WIDTH"):
                cot._annual(archive(body), NOW, 2026)

    def test_named_market_must_match_each_currency_in_weekly_and_history(self):
        for code, _ in MARKETS.values():
            cells = ["OTHER MARKET", code, "261201", "2026-12-01", 3, 0]
            body = csv_body([cells], ANNUAL_HEADER)
            with self.subTest(code=code), self.assertRaisesRegex(ValueError, "COT_MARKET_CONFLICT"):
                cot._csv_records(body, NOW, weekly=True)
            with self.assertRaisesRegex(ValueError, "COT_MARKET_CONFLICT"):
                cot._annual(archive(body), NOW, 2026)

    def test_named_weekly_and_annual_cannot_silently_drop_a_tracked_market(self):
        for code, name in MARKETS.values():
            other = "GBP" if code == MARKETS["EUR"][0] else "EUR"
            good = [MARKETS[other][1], MARKETS[other][0], "261201", "2026-12-01", 3, 0]
            for bad in ("1170E1", "", "invalid"):
                body = csv_body([good, [name, bad, "261201", "2026-12-01", 0, 0]], ANNUAL_HEADER)
                with self.subTest(code=code, bad=bad), self.assertRaisesRegex(ValueError, "COT_MARKET_CONFLICT"):
                    cot._csv_records(body, NOW, weekly=True)
                with self.assertRaisesRegex(ValueError, "COT_MARKET_CONFLICT"):
                    cot._annual(archive(body), NOW, 2026)

    def test_panel_rejects_both_name_conflicts_for_all_tracked_markets(self):
        from test_live_cot_validation import frame
        parse = functions_namespace()["parse_live_cot_frames"]
        columns = ("Market and Exchange Names", "Market_and_Exchange_Names")
        for code, name in MARKETS.values():
            data = frame(code=code, end="2026-12-01")
            for column in columns:
                data[column] = name
            self.assertEqual(parse(code, [data], NOW)["status"], "VALID")
            for column in columns:
                with self.subTest(code=code, column=column):
                    bad = data.copy()
                    bad.loc[bad.index[0], column] = "OTHER MARKET"
                    self.assertEqual(parse(code, [bad], NOW)["status"], "INVALID")

    def test_panel_checks_all_present_gross_position_columns(self):
        from test_live_cot_validation import frame, LONG, SHORT
        parse = functions_namespace()["parse_live_cot_frames"]
        for code, _ in MARKETS.values():
            for field, alias in ((LONG, "NonComm_Positions_Long_All"), (SHORT, "NonComm_Positions_Short_All")):
                data = frame(code=code, end="2026-12-01")
                data[alias] = data[field].astype(str)
                self.assertEqual(parse(code, [data], NOW)["status"], "VALID")
                for bad in ("", "NaN", str(data[field].iloc[0] + 1)):
                    with self.subTest(code=code, alias=alias, bad=bad):
                        data.loc[data.index[0], alias] = bad
                        self.assertEqual(parse(code, [data], NOW)["status"], "INVALID")

    def test_panel_preserves_ranks_and_rejects_older_conflicts_before_windowing(self):
        from test_live_cot_validation import frame, LONG
        parse = functions_namespace()["parse_live_cot_frames"]
        for code, _ in MARKETS.values():
            nets = [(i % 23) - 13 for i in range(160)]
            data = frame(nets, code=code, end="2026-12-01")
            copy = data.iloc[::-1].copy()
            result = parse(code, [copy, data], NOW)
            self.assertEqual(result["sample_size"], 156)
            self.assertAlmostEqual(result["percentile"], sum(v <= nets[-1] for v in nets[-156:]) * 100 / 156)
            copy.loc[0, LONG] += 1
            self.assertEqual(parse(code, [copy, data], NOW)["status"], "INVALID")
            copy.loc[0, LONG] = float("nan")
            self.assertEqual(parse(code, [copy, data], NOW)["status"], "INVALID")

    def test_only_checked_calendar_dates_can_reach_an_output(self):
        from publication_guard import validate_outputs
        from test_cot_freshness import page, annual_table
        client = full_client()
        html = page(annual_table(), annual_table(2027)) + '<script>private-marker</script>'
        client.responses[cot.CALENDAR_URL] = html.encode()
        self.assertEqual(cot.collect_context(client, NOW, self.path)["status"], "UPDATED")
        data = json.loads(self.path.read_bytes())
        self.assertNotIn("private-marker", self.path.read_text())
        self.assertEqual(cot.parse_cftc_release_calendar(html),
                         cot.parse_cftc_release_calendar(data["calendar_html"]))
        target = self.path.with_name("cot_context.json")
        target.write_text(json.dumps(data))
        original = cot.decode_context
        with patch("cot_context.decode_context", side_effect=lambda obj: original(obj, NOW)):
            validate_outputs([target])
            data["calendar_html"] = html
            target.write_text(json.dumps(data))
            with self.assertRaisesRegex(ValueError, "PUBLICATION_CHECK_FAILED"):
                validate_outputs([target])
        # A failed refresh of a legacy snapshot retains verified dates alone.
        client.responses[cot.WEEKLY_URL] = RuntimeError("offline")
        result = cot.collect_context(client, NOW + timedelta(hours=1), target)
        self.assertEqual(result["reason"], "COT_WEEKLY_UNAVAILABLE")
        self.assertNotIn("private-marker", target.read_text())
        self.assertEqual(json.loads(target.read_text())["fetched_at"], data["fetched_at"])

    def test_weekly_identity_diagnostics_never_echo_source_fields(self):
        from contextlib import redirect_stdout
        code, name = MARKETS["EUR"]
        other = "private-marker"
        named = [name, code, "261201", "2026-12-01", 0, 0]
        alias = "CFTC_Contract_Market_Code"
        cases = {
            "CODE_COLUMNS_DISAGREE": csv_body([named + [other]], ANNUAL_HEADER + [alias]),
            "FX_NAME_UNEXPECTED_CODE": csv_body([[name, "555555"] + named[2:]], ANNUAL_HEADER),
            "FX_CODE_UNEXPECTED_NAME": csv_body([[other] + named[1:]], ANNUAL_HEADER),
        }
        for market, identifier, label in (
            (name, other, "FX_CODE_FORMAT"),
            (other, "12345", "OTHER_CODE_WIDTH"),
            (other, "A12345", "OTHER_CODE_PREFIX"),
            (other, "1234!5", "OTHER_CODE_CHARACTERS"),
            (name, "555555", "FX_NAME_UNEXPECTED_CODE"),
            (other, code, "FX_CODE_UNEXPECTED_NAME"),
        ):
            row = weekly_row()
            row[0], row[3] = market, identifier
            cases["positional/" + label] = headerless([weekly_row("JPY"), row])
        for case, body in cases.items():
            with self.subTest(case=case):
                self.path.unlink(missing_ok=True)
                client = full_client()
                client.responses[cot.WEEKLY_URL] = body
                output = io.StringIO()
                with redirect_stdout(output):
                    result = cot.collect_context(client, NOW, self.path)
                self.assertEqual(result["reason"], "COT_WEEKLY_INVALID")
                self.assertEqual(output.getvalue().strip(),
                                 "COT weekly validation: " + case.split("/")[-1])
                self.assertNotIn(other, self.path.read_text())
                self.assertEqual(json.loads(self.path.read_text())["records"], [])
                self.assertEqual(cot.collect_context(client, NOW, self.path)["status"], "COOLDOWN")
                self.assertEqual(client.calls, [cot.CALENDAR_URL, cot.WEEKLY_URL])

    def test_parser_diagnostic_uses_closed_categories_and_keeps_cooldown(self):
        from contextlib import redirect_stdout
        for exc, category in ((ValueError("COT_WEEKLY_COLUMNS"), "LAYOUT"),
                              (ValueError("COT_INVALID_CONTRACT_FX private-marker"), "UNKNOWN"),
                              (ValueError("COT_DATE_CONFLICT"), "DATE"),
                              (ValueError("COT_INVALID_POSITION"), "POSITIONS"),
                              (ValueError("COT_NO_LIVE_CODES"), "COVERAGE"),
                              (ValueError("COT_INVALID_CSV private-marker"), "UNKNOWN"),
                              (RuntimeError("private-marker"), "UNKNOWN")):
            with self.subTest(category=category):
                client = full_client()
                self.path.unlink(missing_ok=True)
                output = io.StringIO()
                with redirect_stdout(output), patch.object(cot, "_csv_records", side_effect=exc):
                    result = cot.collect_context(client, NOW, self.path)
                self.assertEqual(output.getvalue().strip(), "COT weekly validation: " + category)
                self.assertEqual(result["reason"], "COT_WEEKLY_INVALID")
                self.assertNotIn("private-marker", self.path.read_text())
                self.assertEqual(cot.collect_context(client, NOW, self.path)["status"], "COOLDOWN")
                self.assertEqual(client.calls, [cot.CALENDAR_URL, cot.WEEKLY_URL])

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
