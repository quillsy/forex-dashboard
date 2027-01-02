"""Offline CFTC checks at input, report-date and CSV boundaries."""

import csv
from datetime import datetime, timezone
import io
from pathlib import Path
import unittest
from unittest.mock import patch

import pandas as pd

import cot_context as cot
import cot_export as export
import cot_freshness as freshness
from test_cot_context import Client, CODE, NOW, Response, csv_body
from test_cot_weekly_format import headerless, weekly_row
from test_live_cot_validation import frame, functions_namespace, snapshot


class COTInputTests(unittest.TestCase):
    def test_partial_or_redirected_complete_looking_rows_are_not_current(self):
        body = csv_body([[CODE, "2026-12-01", 0, 0]])
        for attrs in (
            {"history": [object()]}, {"url": None}, {"status_code": 206},
            {"headers": {"cOnTeNt-RaNgE": f"bytes 0-{len(body)-1}/{len(body)+40}"}},
            {"headers": {"Content-Length": str(len(body)+40)}},
            {"headers": {"Content-Length": "missing"}},
        ):
            with self.subTest(fields=tuple(attrs)):
                client = Client()
                response = Response(body, cot.WEEKLY_URL)
                response.__dict__.update(attrs)
                client.responses[cot.WEEKLY_URL] = response
                with patch.object(response, "close") as close:
                    with self.assertRaises(ValueError):
                        cot._get(client, cot.WEEKLY_URL, cot.MAX_FILE_BYTES)
                    close.assert_called_once()

    def test_compressed_wire_length_is_not_the_decoded_length(self):
        client = Client()
        body = client.responses[cot.WEEKLY_URL]
        for headers in ({"Content-Length": str(len(body))},
                        {"Content-Encoding": "gzip", "content-length": "80"}):
            response = Response(body, cot.WEEKLY_URL)
            response.headers = headers
            client.responses[cot.WEEKLY_URL] = response
            self.assertEqual(cot._get(client, cot.WEEKLY_URL, cot.MAX_FILE_BYTES), body)

    def test_only_exact_positions_enter_either_layout_or_storage(self):
        for value in ("٠", "０", "1０", "0.0", " ", 2**53, 2**53+1):
            for body in (csv_body([[CODE, "2026-12-01", value, 0]]),
                         headerless([weekly_row("GBP", short=value)])):
                with self.assertRaisesRegex(ValueError, "COT_INVALID_POSITION"):
                    cot._csv_records(body, NOW, weekly=True)
        with self.assertRaisesRegex(ValueError, "COT_INVALID_POSITION"):
            cot._merge([dict(code=CODE, as_of="2026-12-01", long=0, short=2**53)], NOW)
        rows = cot._csv_records(csv_body([[CODE, "2026-12-01", " 000 ", 2**53-1]]), NOW)
        self.assertEqual((rows[0]["long"], rows[0]["short"]), (0, 2**53-1))

    def test_no_missing_or_impossible_report_day_uses_a_previous_row(self):
        for day in ("", "2026-02-31"):
            with self.assertRaises(ValueError) as error:
                cot._csv_records(csv_body([[CODE, "2026-11-24", 1, 0], [CODE, day, 2, 1]]),
                                 NOW, weekly=True)
            self.assertEqual(cot._weekly_diagnostic(error.exception), "DATE")

    def test_aware_time_is_required_even_for_the_reviewed_schedule(self):
        calendar = freshness.ReleaseCalendar((2026, 2027), freshness._DUAL_DATES, True)
        self.assertTrue(calendar.covers_cadence(NOW))
        for invalid in (None, "", NOW.replace(tzinfo=None)):
            self.assertFalse(calendar.covers_cadence(invalid))

    def test_retained_report_cannot_postdate_its_original_fetch(self):
        state = cot._initial(NOW)
        state.update(fetched_at=NOW.isoformat(), calendar_checked_at=NOW.isoformat(),
                     last_error="COT_WEEKLY_INVALID", weekly_as_of="2026-12-01",
                     weekly_codes=[CODE], weekly_sha256="a"*64,
                     calendar_html=Client().responses[cot.CALENDAR_URL].decode(),
                     records=[dict(code=CODE, as_of="2026-12-01", long=0, short=0)])
        self.assertIsNotNone(cot.decode_context(state, NOW))
        state.update(fetched_at="2026-11-30T21:40:00Z", calendar_checked_at="2026-11-30T21:40:00Z")
        self.assertIsNone(cot.decode_context(state, NOW))


class COTDisplayTests(unittest.TestCase):
    def setUp(self):
        self.ns = functions_namespace(real_publication=True)
        self.plan = freshness.ReleaseCalendar((2026, 2027), freshness._DUAL_DATES, True)
        self.now = datetime(2027, 1, 2, 13, tzinfo=timezone.utc)
        generation = ((Path("a"*40), (1,)), "revision")
        for binding, fn in (("live_data.now_utc", lambda: self.now),
                            ("cot_export._generation", lambda: generation)):
            mock = patch(binding, side_effect=fn)
            mock.start()
            self.addCleanup(mock.stop)

    def rows(self, observations, end="2026-12-28"):
        ctx = snapshot(frame(nets=observations, end=end))
        ctx.update(calendar_html=self.plan.public_html(), fetched_at=self.now.isoformat(),
                   calendar_checked_at=self.now.isoformat())
        self.ns["load_live_cot_context"].return_value = ctx
        return self.ns["get_live_cot_rows"](self.now)

    def exported(self, rows):
        build, _ = export.prepare(pd.DataFrame(rows)[list(export.COLUMNS)], rows, False)
        text = build().decode("utf-8-sig")
        return next(r for r in csv.DictReader(io.StringIO(text)) if r["Währung"] == "GBP")

    def test_actual_zero_and_insufficient_history_have_distinct_csv_fields(self):
        row = self.exported(self.rows((0,)))
        self.assertEqual(row["Netto (Kontrakte)"], "0")
        self.assertIn("1 von 5", row["Status / Warnung"])
        for field in ("Perzentil", "Änderung zur Vorwoche", "Vorwoche (As-of)"):
            self.assertEqual(row[field], "N/A")
        row = self.exported(self.rows((0, 0)))
        self.assertEqual(row["Änderung zur Vorwoche"], "0")
        self.assertEqual(row["Vorwoche (As-of)"], "2026-12-21")
        self.assertEqual(row["Perzentil"], "N/A")
        self.now = datetime(2027, 1, 13, 21, tzinfo=timezone.utc)
        row = self.exported(self.rows((0, 4, -1, 1, 0), end="2027-01-11"))
        self.assertEqual(row["Perzentil"], "60.0%")
        self.assertEqual(row["Änderung zur Vorwoche"], "-1")

    def test_matching_table_and_csv_text_cannot_override_a_missing_value(self):
        for field, text in (("Perzentil", "0.0%"), ("Änderung zur Vorwoche", "0"),
                            ("Vorwoche (As-of)", "2026-12-21"), ("Bericht (As-of)", "N/A"),
                            ("Netto (Kontrakte)", "9"), ("Stichprobe", "5"),
                            ("Planmäßiger Termin", "N/A"), ("Amtlicher Abruf", "N/A")):
            with self.subTest(field=field):
                rows = self.rows((0,))
                next(r for r in rows if r["currency"] == "GBP")[field] = text
                with self.assertRaises(ValueError):
                    self.exported(rows)

    def test_failed_weekly_check_does_not_report_a_zero_sample(self):
        self.rows((0,), end="2026-12-16")
        self.ns["load_live_cot_context"].return_value.update(
            last_error="COT_WEEKLY_INVALID", fetched_at="2026-12-23T20:12:18Z",
            calendar_checked_at="2026-12-23T20:12:18Z")
        rows = self.ns["get_live_cot_rows"](self.now)
        self.assertTrue(all(r["Stichprobe"] == "N/A" for r in rows))
        # Also exercise a table generated by an older UI with a zero default.
        next(r for r in rows if r["currency"] == "GBP")["Stichprobe"] = "0"
        row = self.exported(rows)
        self.assertEqual(row["Bericht (As-of)"], "2026-12-16")
        for field in ("Stichprobe", "Perzentil", "Netto (Kontrakte)",
                      "Änderung zur Vorwoche", "Vorwoche (As-of)"):
            self.assertEqual(row[field], "N/A")

    def test_weekly_change_never_bridges_an_absent_or_different_weekday(self):
        for day in ("2026-12-14", "2026-12-23"):
            rows = self.rows((1, 0))
            next(r for r in rows if r["currency"] == "GBP").update({
                "previous_as_of": day, "Vorwoche (As-of)": day})
            with self.assertRaises(ValueError):
                self.exported(rows)
