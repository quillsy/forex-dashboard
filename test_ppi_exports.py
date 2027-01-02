"""Synthetic producer-price issues only. No provider or production inputs."""
from datetime import datetime, timedelta, timezone
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import MagicMock, patch
import base64
import csv
import io
import json

import dashboard_ui
from fx_csv_transfer import Transfer
from ppi_export import TABLES, View
import ppi_international as national
import ppi_us
import test_ppi_us as fixtures


def sample(currency):
    if currency != "USD":
        case = fixtures.NationalPpiTests()
        case.setUp()
        return case.snapshot(currency), case.now
    body = fixtures._payload()
    for series in body["Results"]["series"]:
        for row in series["data"]:
            row["year"] = str(int(row["year"]) + 1)
    now = datetime(2027, 2, 13, 14, tzinfo=timezone.utc)
    return ppi_us.research_snapshot(body, now), now


class PriceDownloads(TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.data = Path(tmp.name) / "research_data"
        self.data.mkdir()
        self.begin = dict(id="c" * 32, phase="begin")
        self.ack = dict(self.begin, phase="ack")
        clock = patch("live_data.now_utc", side_effect=lambda: self.now)
        clock.start()
        self.addCleanup(clock.stop)

    def issue(self, key, *, near_due=False):
        currency = TABLES[key]
        self.snapshot, self.now = sample(currency)
        self.path = self.data / national.FILES[currency]
        self.path.write_text(json.dumps(self.snapshot))
        if near_due:
            self.now = national.window(currency, self.now)[2].astimezone(timezone.utc) - timedelta(seconds=2)
        view = View(currency, self.path, self.now)
        self.assertTrue(view.matches(key, view.rows))
        self.tx = Transfer(view.build, lambda: self.now, view.guard, key=key)
        return view

    def offer(self):
        answer = self.tx.handoff(self.tx.request(self.begin))
        self.assertEqual(answer["phase"], "begin")
        self.assertNotIn("blob", answer)
        return answer

    def test_only_confirmed_file_contains_both_rows_and_current_check_time(self):
        for key in TABLES:
            view = self.issue(key)
            self.offer()
            self.now += timedelta(seconds=2)
            result = self.tx.handoff(self.tx.request(self.ack))
            body = base64.b64decode(result["blob"]).decode("utf-8-sig")
            rows = list(csv.DictReader(io.StringIO(body)))
            self.assertEqual(len(rows), 2)
            for original, row in zip(view.rows, rows):
                self.assertEqual(row["Index"], original["Index"])
                self.assertEqual(row["Monat"], original["Monat"])
                self.assertTrue(row["Quelle"])
                self.assertEqual(row["Erster Empfang (UTC)"], "")
                self.assertNotIn("Abruf (Berlin)", row)
                for label, expected in (("Stand geprüft", self.now), ("Gesperrt ab", view.due),
                                        ("Prüfzeit im Datensatz", view.retrieved), ("Auswertung", view.start)):
                    self.assertEqual(datetime.fromisoformat(row[label + " (UTC)"]), expected)
            self.assertEqual(self.tx.request(self.ack), {"phase": "blocked"})

    def test_before_and_during_ack(self):
        for key in TABLES:
            for queued in (False, True):
                view = self.issue(key, near_due=True)
                self.assertEqual(self.offer()["ms"], 2000)
                if queued:
                    response = self.tx.request(self.ack)
                self.now = view.due
                self.assertEqual(self.tx.handoff(response if queued else self.tx.request(self.ack)),
                                 {"phase": "blocked"})

    def test_same_minute_correction_and_identical_file_replacement(self):
        for key in TABLES:
            for update in ("same", "time", "rate", "delete"):
                self.issue(key)
                self.offer()
                self.now += timedelta(seconds=3)
                if update == "time":
                    self.snapshot["retrieved_at"] = self.now.isoformat()
                if update == "rate":
                    self.snapshot["core"]["mom_pct"] += 1
                if update == "delete":
                    self.path.unlink()
                else:
                    other = self.path.with_suffix(".new")
                    other.write_text(json.dumps(self.snapshot))
                    other.replace(self.path)
                self.assertEqual(self.tx.request(self.ack), {"phase": "blocked"})

    def test_invalid_file_or_stamp_never_offers_a_table(self):
        for key, currency in TABLES.items():
            self.issue(key)
            good = self.path.read_text()
            for payload in (good.replace('"period":', '"period":"bad","period":', 1),
                            good.replace('"retrieved_at":', '"retrieved_at":null,"retrieved_at":', 1),
                            good.replace(self.snapshot["retrieved_at"], ""),
                            good.replace(self.snapshot["retrieved_at"], "2026-01-01T10:00:00+02:60"),
                            good.replace(self.snapshot["retrieved_at"], (self.now + timedelta(seconds=1)).isoformat()),
                            good + " " * 8192, "{"):
                self.path.write_text(payload)
                self.assertEqual(View(currency, self.path, self.now).rows, [])

    def test_invalid_clock_or_expired_issue(self):
        for key, currency in TABLES.items():
            view = self.issue(key)
            for bad in (None, "", self.now.replace(tzinfo=None), view.due):
                self.assertEqual(View(currency, self.path, bad).rows, [])
                self.now = bad
                self.assertEqual(self.tx.request(self.begin), {"phase": "blocked"})

    def test_table_cannot_offer_a_static_or_different_issue(self):
        for key in TABLES:
            view = self.issue(key)
            for supplied, rows in ((None, view.rows), (view, view.rows[::-1]), (view, view.rows[:1])):
                ui = MagicMock()
                with patch("fx_csv_transfer.render") as render:
                    dashboard_ui.render_csv(ui, rows, key=key, ppi_view=supplied)
                render.assert_not_called()
                ui.download_button.assert_not_called()
                ui.warning.assert_called_once()

    def test_panels_use_bound_downloads(self):
        for key, currency in TABLES.items():
            self.issue(key)
            ui = MagicMock()
            ui.text_input.return_value = ""
            ui.selectbox.return_value = -1
            ui.checkbox.return_value = False
            with patch.object(national, "DATA", self.data), patch.object(
                    ppi_us, "__file__", str(self.data.parent / "ppi_us.py")), patch(
                    "fx_csv_transfer.render", return_value=True) as render:
                (ppi_us.render_us_ppi if currency == "USD" else national.render_national_ppi)(ui, self.now)
            ui.download_button.assert_not_called()
            render.assert_called_once()
            self.assertEqual(render.call_args.args[1], key)
            self.path.unlink()

    def with_receipt(self, key):
        from ppi_export import ATTEMPTS
        legacy = self.issue(key)
        self.assertIsNone(legacy.received)
        self.assertIn("nicht belegt", legacy.timing_note())
        currency = TABLES[key]
        start = legacy.interval[1].astimezone(timezone.utc) + timedelta(minutes=15)
        stamps = [(start + timedelta(seconds=i)).isoformat() for i in range(1, 4 if currency == "CHF" else 3)]
        self.now = start + timedelta(seconds=12)
        proof = dict(currency=currency, period=self.snapshot["period"], reserved_at=start.isoformat(),
                     responses_at=stamps, checked_at=self.now.isoformat())
        self.snapshot.update(retrieved_at=proof["checked_at"], receipt=proof)
        self.path.write_text(json.dumps(self.snapshot))
        ledger = self.data / ATTEMPTS
        ledger.write_text(json.dumps({currency: dict(period=proof["period"], started_at=proof["reserved_at"])}))
        return View(currency, self.path, self.now), proof, ledger

    def test_receipt_export_and_window_are_bound_to_this_issue(self):
        for key in TABLES:
            view, proof, ledger = self.with_receipt(key)
            self.assertTrue(view.visible())
            self.assertIn("Frühester Abruf", view.schedule_text())
            self.assertIn("15 Minuten", view.schedule_text())
            self.assertNotIn("nicht belegt", view.timing_note())
            self.tx = Transfer(view.build, lambda: self.now, view.guard, key=key)
            self.offer()
            result = self.tx.handoff(self.tx.request(self.ack))
            rows = list(csv.DictReader(io.StringIO(base64.b64decode(result["blob"]).decode("utf-8-sig"))))
            self.assertEqual(len(rows), 2)
            for row in rows:
                self.assertEqual(datetime.fromisoformat(row["Erster Empfang (UTC)"]),
                                 datetime.fromisoformat(proof["responses_at"][-1]))
                self.assertEqual(datetime.fromisoformat(row["Prüfzeit im Datensatz (UTC)"]), self.now)
            self.offer()
            wrong = json.loads(ledger.read_text())
            wrong[view.currency]["started_at"] = proof["responses_at"][0]
            ledger.write_text(json.dumps(wrong))
            self.assertFalse(view.visible())
            self.assertEqual(self.tx.request(self.ack), {"phase": "blocked"})
            self.assertFalse(View(view.currency, self.path, self.now).rows)
            ledger.unlink()
            self.assertFalse(View(view.currency, self.path, self.now).rows)

    def test_receipt_time_order_completeness_and_deadline(self):
        for key in TABLES:
            view, proof, _ = self.with_receipt(key)
            replies = proof["responses_at"]
            reserved = datetime.fromisoformat(proof["reserved_at"])
            expired = (reserved + timedelta(minutes=15)).isoformat()
            for fields in ({"currency": "other"}, {"period": "1999-01"}, {"extra": True},
                           {"reserved_at": (reserved - timedelta(microseconds=1)).isoformat()},
                           {"checked_at": replies[-1]}, {"responses_at": replies[1:]},
                           {"responses_at": replies + [replies[-1]]}, {"responses_at": replies[::-1]},
                           {"responses_at": replies[:-1] + [None]}, {"responses_at": replies[:-1] + [expired]},
                           {"responses_at": [""] + replies[1:]}):
                with self.subTest(currency=view.currency, field=next(iter(fields))):
                    item = dict(self.snapshot, receipt=dict(proof, **fields))
                    self.assertFalse(national.rows_for(view.currency, item, self.now))
                    self.path.write_text(json.dumps(item))
                    self.assertFalse(View(view.currency, self.path, self.now).rows)
            stale = dict(self.snapshot, retrieved_at=expired, receipt=dict(proof, checked_at=expired))
            self.assertFalse(national.rows_for(view.currency, stale, datetime.fromisoformat(expired)))
