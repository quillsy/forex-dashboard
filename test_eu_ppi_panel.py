"""Synthetic issues only. No live measurements, network or system publication calendar."""
import base64
import csv
from datetime import datetime, timedelta, timezone
from decimal import Decimal
import io
from pathlib import Path
import sys
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import MagicMock, patch

import dashboard_ui
import eu_ppi_panel as panel
import fx_csv_transfer
import ppi_export

KEY = "fx_table_ppi_eur"
DATA = Path("research_data")
TABLE = "https://ec.europa.eu/eurostat/databrowser/view/sts_inppd_m/default/table?lang=en"
DOI = "https://doi.org/10.2908/STS_INPPD_M"
NEWS = "https://ec.europa.eu/eurostat/en/web/products-euro-indicators/w/4-04032031-ap"
RIGHTS = "https://ec.europa.eu/eurostat/help/copyright-notice"
TICK = timedelta(microseconds=1)


class EuroPrices(TestCase):
    def setUp(self):
        self.now = datetime(2031, 3, 5, 0, 0, 1, tzinfo=timezone.utc)
        self.due = datetime(2031, 4, 4, 9, tzinfo=timezone.utc)
        self.saved = dict(period="2031-01", first=True, generation=(("internal-marker", 1), ("journal", 1)),
                          published_at=datetime(2031, 3, 4, 10, tzinfo=timezone.utc),
                          received_at=self.now - timedelta(seconds=2), checked_at=self.now - TICK,
                          next_due_at=self.due, news_url=NEWS, levels=(Decimal("543.2"), Decimal("654.3")),
                          rates=((Decimal("7.6"), Decimal("-8.3")), (Decimal("0.0"), Decimal("9.1"))))
        self.module = SimpleNamespace(NAME="eu_ppi.json", read_view=self.read)
        clock = patch("live_data.now_utc", side_effect=lambda: self.now)
        clock.start()
        self.addCleanup(clock.stop)
        self.begin = dict(id="c" * 32, phase="begin")
        self.ack = dict(self.begin, phase="ack")

    def read(self, path, now):
        self.assertEqual(path, DATA / self.module.NAME)
        return dict(self.saved)

    def view(self):
        return panel.EuroPpiView(DATA / self.module.NAME, self.now, self.read)

    def offer(self):
        view = self.view()
        tx = fx_csv_transfer.Transfer(view.build, lambda: self.now, view.guard, key=KEY)
        offered = tx.handoff(tx.request(self.begin))
        self.assertEqual(offered["phase"], "begin")
        self.assertNotIn("blob", offered)
        return tx, offered["ms"]

    def test_exact_rates_source_and_timestamps_in_both_csv_rows(self):
        self.assertEqual(ppi_export.EXPORT_TABLES.get(KEY), "EUR")
        self.assertNotIn(KEY, ppi_export.TABLES)
        tx, _ = self.offer()
        evaluation = self.now
        self.now += timedelta(seconds=1)
        result = tx.handoff(tx.request(self.ack))
        body = base64.b64decode(result["blob"]).decode("utf-8-sig")
        for text in ("internal-marker", "journal", "generation", "Erster Empfang", "revidiert"):
            self.assertNotIn(text, body)
        rows = list(csv.DictReader(io.StringIO(body)))
        self.assertEqual([r["Index"] for r in rows], ["Gesamte Industrie", "Industrie ohne Energie"])
        self.assertEqual([r["Reihe"] for r in rows], ["B-E36", "B_C_X_MIG_NRG"])
        self.assertEqual([r["Indexstand"] for r in rows], ["543,2", "654,3"])
        self.assertEqual([r["Zum Vormonat"] for r in rows], ["+7,6 %", "0,0 %"])
        self.assertEqual([r["Zum Vorjahr"] for r in rows], ["-8,3 %", "+9,1 %"])
        for row in rows:
            self.assertEqual(row["Monat"], "2031-01")
            self.assertEqual(row["Quelle"], "Eurostat · sts_inppd_m")
            self.assertEqual(row["Datensatz"], TABLE)
            self.assertEqual(row["DOI"], DOI)
            self.assertEqual(row["Meldung"], NEWS)
            self.assertEqual(row["Nutzungsbedingungen"], RIGHTS)
            self.assertEqual(row["Abrufdatum (UTC)"], "2031-03-04")
            for label in ("Originalraten", "Auswahl", "deutsche Beschriftung", "nicht verantwortlich"):
                self.assertIn(label, row["Quellenhinweis"])
            for label in ("EA21", "Inlandsmarkt", "2021 = 100", "weder saison- noch kalenderbereinigt"):
                self.assertIn(label, row["Abgrenzung"])
            self.assertIn("kein offizieller Core-PPI", row["Einordnung"])
            self.assertIn("0 % Gewicht", row["Einordnung"])
            self.assertIn("vorläufig", row["Stand"])
            self.assertIn("Revisionen möglich", row["Stand"])
            self.assertIn("Manuell", row["Stand"])
            for name, when in (("Veröffentlichung", self.saved["published_at"]),
                               ("Vollständige API-Antwort", self.saved["received_at"]),
                               ("Prüfzeit im Datensatz", self.saved["checked_at"]),
                               ("Auswertung", evaluation), ("Stand geprüft", self.now), ("Gesperrt ab", self.due)):
                self.assertEqual(datetime.fromisoformat(row[name + " (UTC)"]), when)
        self.assertEqual(tx.request(self.ack), {"phase": "blocked"})

    def test_next_issue_does_not_inherit_manual_or_revision_claims(self):
        self.saved["first"] = False
        view = self.view()
        self.assertTrue(view.visible())
        self.assertNotIn("Manuell", view.status)
        self.assertNotIn("revidiert", view.status)
        self.assertTrue(all(row["Stand"] == view.status for row in view.rows))

    def test_source_file_replacement_or_modified_projection_cancels_both_phases(self):
        for name, replacement in (("generation", (("internal-marker", 2), ("journal", 1))),
                                  ("generation", (("internal-marker", 1), ("journal", 2))),
                                  ("published_at", self.saved["published_at"] + TICK),
                                  ("received_at", self.saved["received_at"] + TICK),
                                  ("checked_at", self.saved["checked_at"] + TICK),
                                  ("next_due_at", self.due + TICK), ("first", False),
                                  ("period", "2030-12"), ("news_url", NEWS + "?extra"),
                                  ("levels", self.saved["levels"][::-1]), ("rates", self.saved["rates"][::-1])):
            for queued in (False, True):
                with self.subTest(field=name, queued=queued):
                    tx, _ = self.offer()
                    if queued:
                        response = tx.request(self.ack)
                    with patch.dict(self.saved, {name: replacement}):
                        self.assertEqual(tx.handoff(response if queued else tx.request(self.ack)),
                                         {"phase": "blocked"})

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
            self.assertIn("überholt", self.view().notice)

    def test_reject_incomplete_or_invalid_measures_without_rounding_or_reordering(self):
        rates, levels = self.saved["rates"], self.saved["levels"]
        for invalid in (None, True, 0.1, "1.0", Decimal("sNaN"), Decimal("NaN"), Decimal("Infinity"),
                        Decimal("-0.0"), Decimal("0.01"), Decimal("10.00"), Decimal("-100.0"),
                        Decimal("1000000000.0")):
            with patch.dict(self.saved, rates=(rates[0], (invalid, rates[1][1]))):
                self.assertFalse(self.view().rows)
            with patch.dict(self.saved, levels=(invalid, levels[1])):
                self.assertFalse(self.view().rows)
        for values in (dict(rates=()), dict(rates=rates[:1]), dict(rates=rates * 2), dict(rates=list(rates)),
                       dict(rates=(rates[0], rates[1][:1])), dict(levels=levels[:1]), dict(levels=levels * 2),
                       dict(levels=(levels[0], Decimal("0.0"))), dict(levels=(levels[0], Decimal("-0.1")))):
            with patch.dict(self.saved, values):
                self.assertFalse(self.view().rows)

    def test_reject_unbound_versions_ambiguous_dates_and_unapproved_links(self):
        for values in (dict(period=None), dict(period="2031-00"), dict(period="2031-03"), dict(first=1),
                       dict(generation=None), dict(generation=()), dict(generation=(None, 1)),
                       dict(news_url=NEWS.replace("04032031", "03032031")), dict(news_url=NEWS + "#extra"),
                       dict(news_url=NEWS.replace("https:", "http:")), dict(news_url=NEWS + "\n"),
                       dict(news_url=NEWS.replace("ec.europa.eu", "example.invalid"))):
            with patch.dict(self.saved, values):
                self.assertFalse(self.view().rows)
        for name in tuple(self.saved):
            with patch.dict(self.saved, {}):
                del self.saved[name]
                self.assertFalse(self.view().rows)

    def test_no_display_on_invalid_times_or_clock_rollback(self):
        for name in ("published_at", "received_at", "checked_at", "next_due_at"):
            for value in (None, "", self.now.replace(tzinfo=None)):
                with patch.dict(self.saved, {name: value}):
                    self.assertFalse(self.view().rows)
        for values in (dict(checked_at=self.now + TICK), dict(received_at=self.now),
                       dict(received_at=self.saved["published_at"] - TICK), dict(next_due_at=self.now - TICK)):
            with patch.dict(self.saved, values):
                self.assertFalse(self.view().rows)
        with patch.object(self, "now", None):
            self.assertFalse(self.view().rows)
        view = self.view()
        for end in (None, self.now - TICK, self.due, self.due - TICK):
            with patch("live_data.now_utc", side_effect=[self.now, end]):
                self.assertEqual(view.visible(), end == self.due - TICK)

    def test_fixed_messages_no_values_no_raw_errors_no_fallback(self):
        for code, expected in (("EU_PPI_MISSING", "keine belegte"), ("EU_PPI_INVALID", "widersprüchlich"),
                               ("EU_PPI_OUTDATED", "überholt"), ("EU_PPI_UNSCHEDULED", "Veröffentlichungskalender"),
                               ("EU_PPI_TIME", "Prüfzeit"), ("internal-marker", "nicht bestätigt"),
                               (None, "noch nicht verfügbar")):
            ui = MagicMock()
            module = SimpleNamespace(NAME=self.module.NAME, read_view=MagicMock(side_effect=ValueError(code)))
            with patch.dict(sys.modules, eu_ppi=module if code else None), patch("dashboard_ui.render_table") as table:
                panel.render_eu_ppi(ui, DATA, self.now)
            table.assert_not_called()
            ui.download_button.assert_not_called()
            self.assertIn(expected, ui.caption.call_args.args[0])
            self.assertNotIn("internal-marker", str(ui.mock_calls))

    def test_no_unbound_export_or_relabelled_table(self):
        view, ui = self.view(), MagicMock()
        with patch("fx_csv_transfer.render", return_value=False) as render:
            for key, bound, rows in ((KEY, None, view.rows), ("unknown", view, view.rows),
                                     ("fx_table_ppi_cad", view, view.rows), (KEY, view, view.rows[::-1])):
                dashboard_ui.render_csv(ui, rows, key=key, ppi_view=bound)
            render.assert_not_called()
            dashboard_ui.render_csv(ui, view.rows, key=KEY, ppi_view=view)
            render.assert_called_once_with(ui, KEY, view.build, view.guard)
        ui.download_button.assert_not_called()
        view.rows[0]["Indexstand"] = "0,0"
        self.assertFalse(view.visible())
        with self.assertRaises(ValueError):
            view.build()

    def test_expiry_during_csv_control_suppresses_price_rows(self):
        view, ui = self.view(), MagicMock()
        with patch("dashboard_ui.render_csv", side_effect=lambda *a, **k: setattr(self, "now", self.due)):
            dashboard_ui.render_table(ui, view.rows, key=KEY, ppi_view=view)
        ui.warning.assert_called_once()
        ui.markdown.assert_not_called()

    def test_streamlit_access_date_in_utc_and_local_day_with_search_and_expiry(self):
        from streamlit.testing.v1 import AppTest
        script = """import streamlit as st
from live_data import now_utc
from pathlib import Path
from eu_ppi_panel import render_eu_ppi
render_eu_ppi(st, Path("research_data"), now_utc())
"""
        with patch.dict(sys.modules, eu_ppi=self.module), \
                patch("fx_csv_transfer.render", wraps=fx_csv_transfer.render) as render, \
                patch("requests.sessions.Session.request", side_effect=AssertionError) as request:
            app = AppTest.from_string(script, default_timeout=15).run()
            self.assertEqual(len(app.exception), 0)
            self.assertEqual([call.args[1] for call in render.call_args_list], [KEY])
            self.assertFalse(app.get("download_button"))
            self.assertEqual(len(app.get("bidi_component")), 1)
            app.text_input(key=KEY + "_search").set_value("ohne Energie").run()
            self.assertEqual(len(app.exception), 0)
            text = " ".join(x.value for x in app.markdown)
            notes = " ".join(x.value for x in app.caption)
            self.assertIn("Industrie ohne Energie", text)
            self.assertNotIn("Gesamte Industrie", text)
            for label in (NEWS, DOI, TABLE, RIGHTS, "Datenabruf am 2031-03-04 (UTC)"):
                self.assertIn(label, text)
            for label in ("EA21", "0 % Gewicht", "kein offizieller Core-PPI", "Manuell", "Revisionen möglich",
                          "04.03.2031 um 11:00:00", "05.03.2031 um 00:59:59", "05.03.2031 um 01:00:00",
                          "04.04.2031 um 11:00:00", "Auswahl", "Beschriftung", "nicht verantwortlich"):
                self.assertIn(label, notes)
            self.assertNotIn("internal-marker", text + notes)
            self.now = self.due
            render.reset_mock()
            app.run()
            self.assertEqual(len(app.exception), 0)
            render.assert_not_called()
            self.assertFalse(app.get("download_button"))
            self.assertNotIn("Industrie ohne Energie", " ".join(x.value for x in app.markdown))
            request.assert_not_called()
