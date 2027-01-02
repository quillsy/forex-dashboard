"""Synthetic tests for a policy check incorrectly displayed as a source event."""
import copy
import csv
import io
import unittest
from datetime import datetime, timedelta, timezone
from unittest.mock import MagicMock, patch

import live_data as live
from dashboard_ui import table_csv
from test_live_data import treasury_fixture
from test_table_support import render_status_for_test


class PolicyClockDisplayTests(unittest.TestCase):
    checked = datetime(2025, 2, 21, 17, tzinfo=timezone.utc)

    def render(self, at, proof, due):
        obs = dict(treasury_fixture("2025-02-20", 3.0, 3.0), needs_hourly_check=True,
                   policy_verified_at=proof.isoformat(), next_due_at=due.isoformat())
        record = live.build_record("Geldpolitik", 0, obs, "FRESH", self.checked.isoformat(), currency="USD")
        batch = {"model_version": live.MODEL, "status": "PARTIAL", "completed_at": self.checked.isoformat(),
                 "last_attempt_at": self.checked.isoformat(), "currencies": {"USD": {"Geldpolitik": record}}}
        before = copy.deepcopy(batch)
        ui = MagicMock()
        with patch.object(live, "load", return_value=batch), patch.object(live, "now_utc", return_value=at):
            render_status_for_test(ui)
        self.assertEqual(batch, before)
        rows = ui.table_inputs.call_args_list[1].args[0]
        row = next(r for r in rows if r["Faktor"] == "Geldpolitik" and r["Währung"] == "USD")
        export = next(csv.DictReader(io.StringIO(table_csv([row]).decode("utf-8-sig"))))
        for field in ("Nächster Quellentermin", "Aktualitätsprüfung fällig", "Status"):
            self.assertEqual(row[field], export[field])
        return row

    def test_policy_limit_is_a_check_even_after_expiry(self):
        for lag in (timedelta(minutes=5), timedelta(0)):
            proof = self.checked - lag
            due = proof + timedelta(hours=1)
            for at, status, prefix in ((due - timedelta(microseconds=1), "Verfügbar", "Ab "),
                                       (due, "Gesperrt", "Fällig seit ")):
                with self.subTest(lag=lag, status=status):
                    row = self.render(at, proof, due)
                    self.assertEqual(row["Status"], status)
                    self.assertEqual(row["Nächster Quellentermin"], "Kein separater Quellentermin belegt")
                    self.assertEqual(row["Aktualitätsprüfung fällig"],
                                     prefix + due.isoformat() + " (stündliche Leitzinsprüfung)")

    def test_distinct_earlier_deadline_is_preserved(self):
        proof = self.checked - timedelta(minutes=5)
        due = proof + timedelta(hours=1) - timedelta(microseconds=1)
        row = self.render(self.checked, proof, due)
        self.assertEqual(row["Nächster Quellentermin"], due.isoformat())
        self.assertEqual(row["Aktualitätsprüfung fällig"], "Ab " + due.isoformat() + " (Quellenfrist)")
