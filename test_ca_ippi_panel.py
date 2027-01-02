"""Only synthetic local issues, without StatCan requests or live measurements."""
import base64
import csv
from datetime import datetime, timedelta, timezone
from decimal import Decimal
import io
import json
from pathlib import Path
import sys
import tempfile
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import MagicMock, patch

import ca_ippi_panel as panel
import dashboard_ui
import fx_csv_transfer
from fx_csv_transfer import Transfer
import ppi_international as national
import ppi_us

KEY = "fx_table_ppi_cad"
TICK = timedelta(microseconds=1)
DOI = "https://doi.org/10.25318/1810026501-eng"
CREDIT = ("Adapted from Statistics Canada, Industrial product price index, by major product "
          "group, monthly, 2026-12. This does not constitute an endorsement by Statistics Canada of this product.")


class CanadaPrices(TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.data = Path(tmp.name) / "research_data"
        self.data.mkdir()
        self.now = datetime(2027, 2, 13, 14, tzinfo=timezone.utc)
        self.due = datetime(2027, 2, 18, 13, 30, tzinfo=timezone.utc)
        self.saved = dict(period="2026-12", generation=("internal-marker", 1),
                          published_at=datetime(2027, 1, 21, 13, 30, tzinfo=timezone.utc),
                          received_at=self.now - timedelta(seconds=4),
                          checked_at=self.now - timedelta(seconds=1), next_due_at=self.due,
                          rates=((Decimal("1.2"), Decimal("-0.4")), (Decimal("-0.0"), Decimal("2.7"))))
        from ca_ippi import window
        self.module = SimpleNamespace(NAME="ca_ippi.json", read_view=self.read, window=window)
        clock = patch("live_data.now_utc", side_effect=lambda: self.now)
        clock.start()
        self.addCleanup(clock.stop)
        self.begin = dict(id="d" * 32, phase="begin")
        self.ack = dict(self.begin, phase="ack")

    def read(self, path, now):
        self.assertEqual(path, self.data / self.module.NAME)
        return dict(self.saved)

    def view(self):
        return panel.IppiView(self.data / self.module.NAME, self.now, self.read)

    def offer(self):
        view = self.view()
        tx = Transfer(view.build, lambda: self.now, view.guard, key=KEY)
        offered = tx.handoff(tx.request(self.begin))
        self.assertEqual(offered["phase"], "begin")
        self.assertNotIn("blob", offered)
        return tx, offered["ms"]

    def test_csv_uses_exact_licence_and_proven_times_only(self):
        tx, _ = self.offer()
        self.now += timedelta(seconds=1)
        result = tx.handoff(tx.request(self.ack))
        body = base64.b64decode(result["blob"]).decode("utf-8-sig")
        for text in ("internal-marker", "generation", "Erster Empfang", "Source: Statistics Canada"):
            self.assertNotIn(text, body)
        rows = list(csv.DictReader(io.StringIO(body)))
        self.assertEqual([r["Index"] for r in rows], ["Industriepreise insgesamt", "Ohne Energie und Mineralölprodukte"])
        self.assertEqual([r["Zum Vormonat"] for r in rows], ["+1,2 %", "0,0 %"])
        self.assertEqual([r["Zum Vorjahr"] for r in rows], ["-0,4 %", "+2,7 %"])
        for row in rows:
            self.assertEqual(row["Quellenhinweis"], CREDIT)
            self.assertEqual(row["Publikation"], DOI)
            self.assertIn("kein offizieller Core-PPI", row["Einordnung"])
            self.assertIn("0 % Gewicht", row["Einordnung"])
            for name, when in (("Veröffentlichung", self.saved["published_at"]),
                               ("Vollständige API-Antwort", self.saved["received_at"]),
                               ("Prüfzeit im Datensatz", self.saved["checked_at"]),
                               ("Stand geprüft", self.now), ("Gesperrt ab", self.due)):
                self.assertEqual(datetime.fromisoformat(row[name + " (UTC)"]), when)
        self.assertEqual(tx.request(self.ack), {"phase": "blocked"})

    def test_deadline_before_confirmation_and_while_queued(self):
        for queued in (False, True):
            self.now = self.due - timedelta(seconds=2)
            tx, ms = self.offer()
            self.assertEqual(ms, 2000)
            if queued:
                response = tx.request(self.ack)
            self.now = self.due
            self.assertEqual(tx.handoff(response if queued else tx.request(self.ack)), {"phase": "blocked"})
            self.assertFalse(self.view().rows)

    def test_correction_including_identical_replacement_cancels_both_steps(self):
        for name, replacement in (("generation", ("internal-marker", 2)),
                                  ("published_at", self.saved["published_at"] + TICK),
                                  ("received_at", self.saved["received_at"] + TICK),
                                  ("checked_at", self.saved["checked_at"] + TICK),
                                  ("next_due_at", self.due + TICK), ("rates", self.saved["rates"][::-1])):
            for queued in (False, True):
                with self.subTest(field=name, queued=queued):
                    tx, _ = self.offer()
                    if queued:
                        response = tx.request(self.ack)
                    with patch.dict(self.saved, {name: replacement}):
                        self.assertEqual(tx.handoff(response if queued else tx.request(self.ack)),
                                         {"phase": "blocked"})

    def test_missing_or_unproven_data_do_not_turn_into_prices(self):
        for values in (dict(period="invalid"), dict(rates=()), dict(rates=self.saved["rates"][:1]),
                       dict(rates=((0.0, Decimal("1.2")), self.saved["rates"][1])),
                       dict(rates=((Decimal("0.03"), Decimal("1.2")), self.saved["rates"][1])),
                       dict(checked_at=self.now + TICK), dict(received_at=self.now),
                       dict(received_at=None), dict(generation=None)):
            with patch.dict(self.saved, values):
                self.assertFalse(self.view().rows)
        with patch.object(self, "now", None):
            self.assertFalse(self.view().rows)

    def test_no_static_fallback_or_relabelled_table(self):
        view = self.view()
        ui = MagicMock()
        with patch("fx_csv_transfer.render", return_value=False) as render:
            for key, bound, rows in ((KEY, None, view.rows), ("unknown", view, view.rows),
                                     ("fx_table_ppi_gbp", view, view.rows), (KEY, view, view.rows[::-1])):
                dashboard_ui.render_csv(ui, rows, key=key, ppi_view=bound)
            render.assert_not_called()
            dashboard_ui.render_csv(ui, view.rows, key=KEY, ppi_view=view)
            render.assert_called_once_with(ui, KEY, view.build, view.guard)
        ui.download_button.assert_not_called()

    def test_invalid_module_or_snapshot_displays_only_fixed_messages(self):
        for code, expected in (("IPPI_MISSING", "keine belegte"), ("IPPI_INVALID", "widersprüchlich"),
                               ("IPPI_OUTDATED", "überholt"), ("IPPI_UNSCHEDULED", "Kalender"),
                               ("IPPI_TIME", "Prüfzeit"), ("internal-marker", "nicht bestätigt"),
                               (None, "noch nicht verfügbar")):
            ui = MagicMock()
            module = SimpleNamespace(NAME=self.module.NAME, read_view=MagicMock(side_effect=ValueError(code)))
            with patch.dict(sys.modules, ca_ippi=module if code else None), patch("dashboard_ui.render_table") as table:
                panel.render_ca_ippi(ui, self.data, self.now)
            table.assert_not_called()
            ui.download_button.assert_not_called()
            self.assertIn(expected.lower(), ui.caption.call_args.args[0].lower())
            self.assertNotIn("internal-marker", str(ui.mock_calls))

    def test_expiry_during_csv_control_suppresses_price_rows(self):
        view = self.view()
        ui = MagicMock()
        with patch("dashboard_ui.render_csv", side_effect=lambda *a, **k: setattr(self, "now", self.due)):
            dashboard_ui.render_table(ui, view.rows, key=KEY, ppi_view=view)
        ui.warning.assert_called_once()
        ui.markdown.assert_not_called()

    def test_expiry_or_clock_rollback_while_rechecking_the_issue(self):
        view = self.view()
        for end in (None, self.now - TICK, self.due, self.due - TICK):
            with self.subTest(end=end), patch("live_data.now_utc", side_effect=[self.now, end]):
                self.assertEqual(view.visible(), end == self.due - TICK)

    def test_navigation_and_four_distinct_panels_in_streamlit(self):
        from streamlit.testing.v1 import AppTest
        from test_ppi_exports import sample
        for code, file in national.FILES.items():
            body, _ = sample(code)
            period, start, _ = national.window(code, self.now)
            body.update(period=period, retrieved_at=self.now.isoformat())
            if code == "CHF":
                body["package"] = national.CH_PACKAGES[start.date().isoformat()]
            (self.data / file).write_text(json.dumps(body), encoding="utf-8")
        script = """import streamlit as st
from live_data import now_utc
from ppi_us import render_us_ppi
from ppi_international import render_national_ppi
with st.tabs(["Inflation"])[0]:
    now = now_utc()
    render_us_ppi(st, now)
    render_national_ppi(st, now)
"""
        with patch.dict(sys.modules, ca_ippi=self.module), patch.object(national, "DATA", self.data), \
                patch.object(ppi_us, "__file__", str(self.data.parent / "ppi_us.py")), \
                patch("fx_csv_transfer.render", wraps=fx_csv_transfer.render) as render, \
                patch("requests.sessions.Session.request", side_effect=AssertionError) as request:
            app = AppTest.from_string(script, default_timeout=15).run()
            self.assertEqual(len(app.exception), 0)
            self.assertEqual([call.args[1] for call in render.call_args_list],
                             ["fx_table_us_ppi", "fx_table_ppi_gbp", "fx_table_ppi_chf", KEY])
            self.assertEqual([x.label for x in app.tabs[0].expander if " · " in x.label
                              and x.label.split(" · ")[0] in ("USA", "Großbritannien", "Schweiz", "Kanada")
                              and x.label.count(" · ") == 1],
                             ["USA · Headline PPI und Core PPI", "Großbritannien · Erzeugerpreise und Kernrate",
                              "Schweiz · Erzeugerpreise und Kernrate", "Kanada · Industriepreise (IPPI)"])
            self.assertFalse(app.get("download_button"))
            self.assertEqual(len(app.get("bidi_component")), 4)
            app.text_input(key=KEY + "_search").set_value("Mineralölprodukte").run()
            self.assertEqual(len(app.exception), 0)
            text = " ".join(x.value for x in app.markdown)
            notes = " ".join(x.value for x in app.caption)
            self.assertIn("Ohne Energie und Mineralölprodukte", text)
            self.assertNotIn("Industriepreise insgesamt", text)
            self.assertIn(DOI, text)
            for label in (CREDIT, "kein offizieller Core-PPI", "0 % Gewicht", "Revisionen möglich",
                          "21.01.2027 um 14:30:00", "13.02.2027 um 14:59:56", "13.02.2027 um 14:59:59",
                          "18.02.2027 um 14:30:00"):
                self.assertIn(label, text + notes)
            self.assertNotIn("internal-marker", text + notes)
            self.now = self.due
            render.reset_mock()
            app.run()
            self.assertEqual(len(app.exception), 0)
            self.assertNotIn(KEY, [call.args[1] for call in render.call_args_list])
            self.assertFalse(app.get("download_button"))
            self.assertNotIn("Ohne Energie und Mineralölprodukte", " ".join(x.value for x in app.markdown))
            request.assert_not_called()
