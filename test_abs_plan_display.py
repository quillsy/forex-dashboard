"""Synthetic checks of historical ABS deadlines. Never supply an indicator."""
import copy
import unittest
from datetime import datetime, timedelta, timezone
from unittest.mock import MagicMock, patch

import live_data as live
import pair_comparison
import release_calendar
from shared_snapshot import FRONTIER_SERIES


START = datetime(2028, 4, 17, 8, tzinfo=timezone.utc)
DUE = datetime(2028, 6, 8, 1, 30, tzinfo=timezone.utc)


def batch(factor="GDP"):
    ref, frequency = ("2027-12-31", "quarterly") if factor == "GDP" else ("2028-03-31", "monthly")
    provider, series = FRONTIER_SERIES["AUD", factor]
    proof = dict(source=provider, series_id=series, date=ref, latest_date=ref,
                 next_due_at=DUE.isoformat(), next_due_precision=release_calendar.SCHEDULED)
    record = dict(validation="UNVERIFIED", score=None, last_attempt_at=START.isoformat(),
                  observation=dict(source=provider, frequency=frequency), release_frontier=proof,
                  reason="Amtlicher Datenvertrag oder Veröffentlichungsstand nicht bestätigt")
    return dict(model_version=live.MODEL, status="PARTIAL", last_attempt_at=START.isoformat(),
                completed_at=(START + timedelta(minutes=2)).isoformat(), currencies={"AUD": {factor: record}})


class AbsPlanDisplayTests(unittest.TestCase):
    def render(self, data, at, factor="GDP"):
        before, ui = copy.deepcopy(data), MagicMock()
        with patch.object(live, "load", return_value=data), patch.object(live, "now_utc", return_value=at), \
                patch.object(live, "checkout_revision", return_value={"head": None, "tracked_sources_match": None}), \
                patch("fx_csv_transfer.receipt", return_value=None):
            rows = live.render_status(ui, return_rows=True)
        self.assertEqual(before, data)
        row, = [r for r in rows if r["Währung"] == "AUD" and r["Faktor"] == factor]
        self.assertEqual(row["Status"], "Gesperrt")
        self.assertIsNone(row["Wert"])
        notes = [c.args[0] for c in ui.caption.call_args_list if "Früher bestätigter ABS-Plan" in c.args[0]]
        return row, notes

    def test_notice_is_not_a_release_and_disappears_at_the_boundary(self):
        data = batch()
        at = DUE - timedelta(microseconds=1)
        row, notes = self.render(data, at)
        self.assertEqual(row["Nächster Quellentermin"], "Unbekannt")
        self.assertEqual(row["Erfolgreich geprüft"], "Nicht bestätigt")
        self.assertEqual(len(notes), 1)
        self.assertIn("BIP", notes[0])
        self.assertIn("08.06.2028 um 03:30 Uhr", notes[0])
        self.assertNotIn("2027-12-31", notes[0])
        self.assertFalse(any(e.currency == "AUD" for e in release_calendar.calendar_events(data, at)[1]))
        self.assertFalse(self.render(data, DUE)[1])

    def test_strict_proof_and_consistent_clocks_required(self):
        data = batch()
        row = data["currencies"]["AUD"]["GDP"]
        proof = row["release_frontier"]
        at = START + timedelta(hours=1)
        self.assertTrue(live._abs_previous_plan(data, "GDP", at))
        for target, wrong in (
            (data, dict(model_version="other", status="FAILED", last_attempt_at="", completed_at=DUE.isoformat())),
            (row, dict(score=0, validation="VALID", factor="Arbeitsmarkt", last_attempt_at=None,
                       next_due_at="", checked_at="invalid", release_frontier={})),
            (row["observation"], dict(source="other", frequency="monthly", series_id="wrong",
                                      reference_period="2028-Q1", date="2028-03-31", next_due_at=DUE.isoformat(),
                                      value=0, checked_at="", next_due_precision="blocked")),
            (proof, dict(source="other", series_id=FRONTIER_SERIES["AUD", "Arbeitsmarkt"][1],
                         latest_date="2028-03-31", other="ignored", next_due_precision=None))):
            for key, value in wrong.items():
                with self.subTest(key=key), patch.dict(target, {key: value}):
                    self.assertIsNone(live._abs_previous_plan(data, "GDP", at))
        for day in ("2027-11-30", "2027-12-30", "2028-06-30"):
            with patch.dict(proof, date=day, latest_date=day):
                self.assertIsNone(live._abs_previous_plan(data, "GDP", at))
        for stamp in ("", None, "2028-06-08T01:30:01Z", "2028-06-08T01:30:00-00:00",
                      "2028-06-08T01:30:00", "2028-06-08T01:30:00+05:00"):
            with patch.dict(proof, next_due_at=stamp):
                self.assertIsNone(live._abs_previous_plan(data, "GDP", at))
        for clock in (None, START, at.replace(tzinfo=None)):
            self.assertIsNone(live._abs_previous_plan(data, "GDP", clock))

    def test_date_only_uses_sydney_without_promising_a_time(self):
        data = batch("Arbeitsmarkt")
        proof = data["currencies"]["AUD"]["Arbeitsmarkt"]["release_frontier"]
        proof.update(next_due_precision=release_calendar.AU_DAY, next_due_at="2028-05-17T14:00:00Z")
        at = START + timedelta(hours=1)
        hint = live._abs_previous_plan(data, "Arbeitsmarkt", at)
        self.assertIn("18.05.2028", hint)
        self.assertNotIn("00:00", hint)
        self.assertIn("ohne Uhrzeit", hint)
        proof["next_due_at"] = "2028-05-17T14:01:00Z"
        self.assertIsNone(live._abs_previous_plan(data, "Arbeitsmarkt", at))

    def test_expired_labour_check_changes_to_unconfirmed_successor(self):
        factor = "Arbeitsmarkt"
        data = batch(factor)
        checked = START - timedelta(days=1)
        due = datetime(2028, 5, 18, 1, 30, tzinfo=timezone.utc)
        record = data["currencies"]["AUD"][factor]
        record["release_frontier"]["next_due_at"] = due.isoformat()
        obs = dict(record["release_frontier"], value=4.5, unit="percent of labour force",
                   frequency="monthly", reference_period="2028-03", needs_hourly_check=True,
                   seasonal_adjustment="SA", checked_at=(checked + timedelta(seconds=1)).isoformat(),
                   source_url="https://data.api.abs.gov.au/rest/data/LF/M13.3.1599.20.AUS.M")
        record.update(live.build_record(factor, 0, obs, "FRESH", checked.isoformat(), currency="AUD"))
        record.update(last_attempt_at=START.isoformat(), last_error="SOURCE_UNAVAILABLE")
        before, notes = self.render(data, due - timedelta(microseconds=1), factor)
        self.assertFalse(notes)
        self.assertIn("Prüffrist abgelaufen", live._overview_gap(before))
        self.assertEqual(before["Nächster Quellentermin"], due.isoformat())
        after, notes = self.render(data, due, factor)
        self.assertFalse(notes)
        self.assertIn("Folgeausgabe fällig", live._overview_gap(after))
        self.assertNotIn(due.isoformat(), after["Nächster Quellentermin"])
        self.assertIn("Folgeausgabe fällig", pair_comparison._gap_note(data, "AUD", factor, due))
