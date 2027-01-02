"""Clock rollover, missing release evidence and comparison formatting."""
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from unittest import TestCase
from unittest.mock import MagicMock, patch
from zoneinfo import ZoneInfo

import calendar_panel as panel
import live_data as live
import pair_comparison as pair
import release_calendar as calendar
from test_release_calendar import CAD_URL, NOW, add, batch, canada


class CalendarBoundaryTests(TestCase):
    def render(self, data, before, after):
        ui = MagicMock()
        ui.checkbox.return_value = True
        with patch.object(live, "now_utc", side_effect=[before, after]), \
                patch.object(live, "load", return_value=data) as load:
            snapshot = panel.render_release_calendar(ui, "CAD", "USD")
        load.assert_called_once_with()
        return ui, snapshot

    def test_expiry_during_read_applies_to_display_calendar_file_and_swing_notes(self):
        due = live.timestamp("2026-12-14T13:30:00Z")
        before = due - timedelta(microseconds=1)
        data = batch(before)
        canada(data)
        for checked in (before, due):
            ui, (_, when, appointments) = self.render(data, before, checked)
            self.assertEqual(when, checked)
            self.assertEqual(any(item.utc == due for item in appointments), checked < due)
            files = [call.kwargs["data"] for call in ui.container.return_value.download_button.call_args_list]
            self.assertEqual(any(b"DTSTART:20261214T133000Z" in file for file in files), checked < due)
            self.assertEqual("14.12.2026" in str(ui.markdown.call_args_list), checked < due)

    def test_crossing_local_midnight_keeps_separately_announced_quarterly_time(self):
        midnight = live.timestamp("2027-03-01T05:00:00Z")
        planned = live.timestamp("2027-03-01T13:30:00Z")
        before = midnight - timedelta(microseconds=1)
        data = batch(before)
        add(data, "CAD", "GDP", "2026-09-30", midnight.isoformat(), CAD_URL + "3610010401",
            frequency="quarterly", reference_period="2026-Q3", release_date_known="2026-11-30")
        ui, (_, checked, appointments) = self.render(data, before, midnight)
        self.assertEqual(checked, midnight)
        self.assertEqual(sum(item.utc == planned for item in appointments), 1)
        self.assertFalse(any(item.utc == midnight for item in appointments))
        self.assertIn("2026-Q4", str(ui.markdown.call_args_list))
        _, (_, _, appointments) = self.render(data, midnight, planned)
        self.assertNotIn(planned, [item.utc for item in appointments])

    def test_newly_completed_valid_release_is_not_lost_during_read(self):
        data = batch()
        canada(data)
        _, (selected, checked, entries) = self.render(data, NOW - timedelta(seconds=1), NOW)
        self.assertIs(selected, data)
        self.assertEqual(checked, NOW)
        self.assertTrue(any(item.currency == "CAD" for item in entries))

    def test_invalid_or_reversed_read_clock_withholds_export(self):
        for when in (None, "", NOW.replace(tzinfo=None), NOW - timedelta(microseconds=1)):
            ui, snapshot = self.render(batch(), NOW, when)
            self.assertIsNone(snapshot)
            ui.warning.assert_called_once()
            ui.container.return_value.download_button.assert_not_called()

    def test_calendar_helpers_deny_empty_impossible_or_ambiguous_offsets(self):
        for bad in (None, False, "", NOW.replace(tzinfo=None),
                    NOW.replace(tzinfo=timezone(timedelta(hours=15))),
                    datetime(2027, 3, 28, 2, 15, tzinfo=ZoneInfo("Europe/Berlin"))):
            with self.subTest(clock=bad):
                self.assertIsNone(calendar.japan_labour_notice(bad))
                self.assertIsNone(calendar.quarter_notice("NZD", "GDP", bad))
                self.assertEqual(calendar.eurostat_agenda(bad), [])
                self.assertEqual(calendar.policy_agenda(bad), [])
                self.assertEqual(calendar.gdp_agenda(bad, []), [])

    def test_absent_schedule_and_unconfirmed_deadline_have_distinct_public_labels(self):
        data = batch()
        for factor in calendar.LABELS:
            data["currencies"]["USD"][factor] = {"observation": {}}
        record = canada(data)
        record.update(last_error="PRIVATE_ERROR", reason="DO_NOT_DISPLAY")
        ui, _ = self.render(data, NOW, NOW)
        messages = " ".join(call.args[0] for call in ui.caption.call_args_list)
        self.assertIn("USD enthalten die Konjunkturreihen keinen nächsten", messages)
        self.assertIn("CAD ist im Datenlauf kein kommender", messages)
        self.assertNotIn("PRIVATE_ERROR", str(ui.mock_calls))
        self.assertNotIn("DO_NOT_DISPLAY", str(ui.mock_calls))


class PairAvailabilityTests(TestCase):
    def test_true_zero_and_small_signed_spreads_are_distinct(self):
        self.assertEqual(pair._decimal(Decimal("-0.0000")), "0,00")
        self.assertEqual(pair._decimal(Decimal("0"), True), "+0,00")
        self.assertEqual(pair._decimal(Decimal("1.234")), "1,234")
        self.assertEqual(pair._decimal(Decimal("0.0004"), True), "+0,0004")
        self.assertEqual(pair._decimal(Decimal("-0.0004"), True), "-0,0004")

    def test_all_unverified_rows_still_explain_comparison_without_exposing_values(self):
        data = batch()
        for currency in ("USD", "JPY"):
            for factor in pair.LABELS:
                data["currencies"][currency][factor] = dict(
                    validation="UNVERIFIED", score=None, reason="PRIVATE_LABEL",
                    observation=dict(value=98.765, yield_2y=98.765))
        data["currencies"]["USD"]["Geldpolitik"]["reason"] = live._TREASURY_UNVERIFIED
        data["currencies"]["JPY"]["Geldpolitik"]["reason"] = "Aktuelle Leitzinsprüfung fehlt"
        ui = MagicMock()
        with patch.object(live, "load", return_value=data), patch.object(live, "now_utc", return_value=NOW):
            pair.render_pair_comparison(ui, "USD", "JPY")
        text = ui.markdown.call_args.args[0]
        self.assertIn("Treasury", text)
        self.assertIn("Aktuelle Leitzinsprüfung fehlt", text)
        for forbidden in ("PRIVATE_LABEL", "98,765", "98.765", "+0,00"):
            self.assertNotIn(forbidden, text)

    def test_no_batch_displays_safe_notice_without_an_invalid_pair_label(self):
        ui = MagicMock()
        with patch.object(live, "load", return_value={}), patch.object(live, "now_utc", return_value=NOW):
            pair.render_pair_comparison(ui, "USD", "JPY")
            pair.render_pair_comparison(ui, "USD", "PRIVATE_CURRENCY")
        ui.caption.assert_called_once()
        self.assertIn("Prüfzeit", ui.caption.call_args.args[0])
        self.assertNotIn("PRIVATE_CURRENCY", str(ui.mock_calls))
        ui.markdown.assert_not_called()
