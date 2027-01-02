"""Public historical holds are descriptions of the original evidence only."""
from copy import deepcopy
import csv
import io
import json
from unittest import TestCase
from unittest.mock import patch

from dashboard_ui import table_csv
import history_analysis as analysis
import signal_history as history
import test_archived_pmi_status as display
from test_history_analysis import archived, screen
from test_signal_history import DAY, NOW, PRIVATE


POLICY = "Geldpolitik"
MISSING_BOND = "Keine aktuell geprüfte 2J-Rendite mit passender Definition verfügbar"
LEGACY_AUD = "F2 erscheint wöchentlich. Berechnung der Zweijahresreihe ungeklärt"
GB = "Auswahl und Wechsel der zweijährigen Referenzanleihe ungeklärt"
CA = "2J-Rendite: öffentliche Weiterverwendung der CanDeal/BoC-Reihe nicht geklärt"
NZ = "RBNZ: Freigabe für automatisierten Zugriff fehlt; 2J-Rendite ebenfalls ungeprüft"
CH = "Die SNB-Spotkurve belegt keine zweijährige Schlussrendite"
US = "Amtliche Treasury-Renditereihe widersprüchlich oder ungeprüft"
EXPIRED = "Aktuelle Leitzinsprüfung fehlt"


def held(code, reason, day=DAY):
    records = archived(code, day, missing=(POLICY, "PMI"))
    obs = next(iter(records.values()))["observations"]
    obs[POLICY]["_display_status"] = "Gesperrt: " + reason
    return records


class ArchivedGapLabels(TestCase):
    @classmethod
    def setUpClass(cls):
        display.ArchivedPmiStatusTests.setUpClass()
        cls.to_row = staticmethod(display.ArchivedPmiStatusTests.row)

    def exported(self, code, reason):
        source = held(code, reason)
        original = deepcopy(source)
        rows, pairs, excluded = history.public_history(source, NOW)
        self.assertEqual(source, original)
        self.assertEqual((len(rows), len(pairs), sum(excluded.values())), (1, 0, 0))
        data = self.to_row(*rows[0])
        csv_row = next(csv.DictReader(io.StringIO(table_csv([data]).decode("utf-8-sig"))))
        hints = "Sperrhinweise (gespeichert)"
        self.assertEqual(csv_row[hints], data[hints])
        self.assertEqual((data["Geldpolitik (35%)"], data["BASE CORE"]), ("N/A", "N/A"))
        self.assertIsNone(rows[0][1]["core_score"])
        self.assertNotIn(PRIVATE, json.dumps([rows, csv_row, data]))
        return data[hints]

    def test_exact_holds_keep_two_year_policy_and_contract_gaps_separate(self):
        for code, reason, expected in (
                ("GBP", GB, "Wechsel"), ("CAD", CA, "Öffentliche Nutzung"),
                ("AUD", LEGACY_AUD, "Wöchentliche"), ("CHF", CH, "Schlussrendite"),
                ("NZD", NZ, "Automatischer Zugriff"), ("USD", US, "widersprüchlich oder ungeprüft"),
                ("EUR", EXPIRED, "Leitzinsprüfung"), ("JPY", EXPIRED, "Leitzinsprüfung"),
                ("GBP", MISSING_BOND, "Passende Zweijahresrendite")):
            with self.subTest(code=code):
                self.assertIn(expected, self.exported(code, reason))
        with patch.object(history, "publication_hold", return_value=None):
            self.assertIn("Öffentliche Nutzung", self.exported("CAD", CA))

    def test_no_inference_from_currency_alone_or_free_form_text(self):
        for reason in (PRIVATE, GB + PRIVATE, GB + " ", GB.lower(), CA, LEGACY_AUD, EXPIRED, "2J"):
            self.assertEqual(self.exported("GBP", reason), "Geldpolitik: Gesperrt; PMI: Gesperrt")
        self.assertEqual(history._archived_hold("GBP", "Inflation", "Gesperrt: " + GB), "Gesperrt")
        self.assertEqual(history._archived_hold("CHF", POLICY, "Gesperrt: " + US), "Gesperrt")

    def test_hourly_confirmation_does_not_imply_a_period_mismatch(self):
        cases = (("CAD", "Inflation", "Aktualität seit über einer Stunde unbestätigt", "Stündliche"),
                 ("USD", "Inflation", "FRED-Periode entspricht nicht der neuesten amtlichen BLS-Ausgabe",
                  "unterschiedliche Zeiträume"),
                 ("CHF", "Inflation", "Amtlicher Inflations-Datenvertrag nicht bestätigt", "Inflationsreihe"),
                 ("JPY", "Inflation", "Neue nationale CPI-Veröffentlichung fällig; neue Referenzperiode noch unbestätigt",
                  "Berichtsmonat"),
                 ("JPY", "Arbeitsmarkt", "Amtlicher Datenvertrag oder Veröffentlichungsstand nicht bestätigt",
                  "Veröffentlichungsstand"),
                 ("AUD", "GDP", "Aktualität seit über einer Stunde unbestätigt", "Stündliche"))
        for code, factor, reason, approved in cases:
            with self.subTest(code=code, factor=factor):
                status = "Gesperrt: " + reason
                self.assertIn(approved, history._archived_hold(code, factor, status))
                self.assertEqual(history._archived_hold(code, factor, status + PRIVATE), "Gesperrt")

    def test_weekend_capture_is_not_a_new_market_price_or_entry(self):
        data = {**held("AUD", LEGACY_AUD, "2026-11-01"), **held("AUD", MISSING_BOND, "2026-10-30"),
                **archived("EUR", "2026-11-01")}
        projected = history.public_history(data, NOW)
        ui = screen()
        with patch.object(analysis, "load_public_history", return_value=projected):
            analysis.render_history_comparison(ui, "AUD", "EUR")
            analysis.render_forward_status(ui, "AUD", "EUR")
        self.assertEqual(ui.left.metric.call_args.args[1], "N/A")
        self.assertEqual(ui.right.metric.call_args.args[1], "+0,00")
        self.assertIn("Wochenendstand", str(ui.caption.mock_calls))
        self.assertIn("AUD am 01.11.2026 · Geldpolitik · Wöchentliche", str(ui.left.caption.mock_calls))
        self.assertIn("AUD am 30.10.2026 · Geldpolitik · Passende", str(ui.left.caption.mock_calls))
        self.assertNotIn("Wöchentliche", str(ui.right.caption.mock_calls))
        self.assertIn("Wöchentliche", str(ui.caption.mock_calls))
        self.assertIn("Keine auswertbare", str(ui.info.call_args))
        self.assertNotIn(PRIVATE, str(ui.mock_calls))

    def test_changed_projection_and_mixed_readers_never_echo_unknown_status(self):
        rows = history.public_history(held("GBP", GB), NOW)
        row = rows[0][0][1]
        self.assertTrue(history.archived_gap_labels(row))
        row["observations"][POLICY]["_display_status"] += PRIVATE
        self.assertFalse(history.archived_gap_labels(row))
        ui = screen()
        with patch.object(analysis, "load_public_history", return_value=rows), \
                patch.object(history, "archived_gap_labels", None):
            analysis.render_history_comparison(ui, "GBP", "EUR")
        self.assertEqual(ui.left.metric.call_args.args[1], "N/A")
        self.assertNotIn(PRIVATE, str(ui.mock_calls))
