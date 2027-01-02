"""Offline checks for AUD overview and CSV explanations. No live observations."""
import copy
import csv
import io
from datetime import datetime
from unittest import TestCase
from unittest.mock import MagicMock, patch

import live_data as live
from official_inflation import fetch_official_cpi
from test_official_inflation import NOW, abs_client, abs_release_index


class AudOverviewGaps(TestCase):
    @staticmethod
    def row(factor, reason, attempt="Keine bestätigte Prüfung"):
        return {"Faktor": factor, "Grund": reason, "Währung": "AUD", "Wert": None,
                "Status": "Gesperrt", "Letzter Abruf": attempt}

    def test_only_exact_blocked_reasons_are_described(self):
        cases = [
            ("Inflation", "ABS-CPI-Quelle vorübergehend nicht erreichbar", "Quelle vorübergehend"),
            ("Inflation", "Australien · Inflationsausgabe ungeprüft", "Ausgabe nicht bestätigt"),
            ("Inflation", "Australien · Inflationsmonat und gespeicherter Stand widersprechen sich",
             "Berichtsmonat weicht"),
            ("Inflation", "ABS-CPI-API und amtliche Veröffentlichungsseite widersprechen sich",
             "unterschiedliche Monate"),
            ("Arbeitsmarkt", "Amtlicher Datenvertrag oder Veröffentlichungsstand nicht bestätigt",
             "Arbeitsmarkt nicht bestätigt"),
        ]
        for factor in ("Arbeitsmarkt", "GDP"):
            cases.extend([(factor, "ABS-Prüfzeiten passen nicht zum Datenlauf", "Prüfzeiten"),
                          (factor, "Amtliche Quelle vorübergehend nicht erreichbar", "Quelle vorübergehend")])
        for factor, reason, message in cases:
            with self.subTest(factor=factor, reason=reason):
                row = self.row(factor, reason)
                note = live._overview_gap(row)
                self.assertIn(message, note)
                self.assertTrue(note.startswith("BIP" if factor == "GDP" else factor))
                self.assertNotIn("503", note)
                for changed in (dict(Währung="NZD"), dict(Wert=0), dict(Status="Verfügbar"),
                                dict(Grund=reason + " extra"), dict(Grund=[reason]),
                                dict(Faktor="GDP" if factor == "Inflation" else "Inflation")):
                    self.assertIsNone(live._overview_gap({**row, **changed}))

    def test_outage_and_expired_previous_observation_remain_distinct(self):
        for factor in ("Inflation", "Arbeitsmarkt", "GDP"):
            reason = ("ABS-CPI-Quelle" if factor == "Inflation" else "Amtliche Quelle")
            row = self.row(factor, reason + " vorübergehend nicht erreichbar",
                           "Fehlgeschlagen · Vorwert gesperrt")
            self.assertIsNone(live._overview_gap(row))
            if factor == "Inflation":
                continue
            row["Grund"] = "Aktualität seit über einer Stunde unbestätigt"
            self.assertIsNone(live._overview_gap(row))
            row["Aktualitätsprüfung fällig"] = "Fällig seit " + NOW
            self.assertIn("Prüffrist abgelaufen", live._overview_gap(row))

    def test_cpi_month_conflict_reaches_overview_and_csv_without_value_or_score(self):
        # Synthetic July API observation and June title on the release page.
        obs = fetch_official_cpi("AUD", client=abs_client(abs_release_index("June", "July")), now=NOW)
        cpi = live.build_record("Inflation", None, obs, "FRESH", NOW, currency="AUD",
                                validation=obs.pop("_validation"), reason=obs.pop("_reason"))
        self.assertIsNone(cpi["score"])
        data = {"completed_at": NOW, "currencies": {code: {} for code in live.CURRENCIES}}
        data["currencies"]["AUD"]["Inflation"] = cpi
        before, ui = copy.deepcopy(data), MagicMock()
        with patch.object(live, "load", return_value=data), \
                patch.object(live, "now_utc", return_value=datetime.fromisoformat(NOW)), \
                patch.object(live, "checkout_revision", return_value={"tracked_sources_match": None, "head": None}), \
                patch("fx_csv_transfer.receipt", return_value=None):
            rows = live.render_status(ui, return_rows=True)
        self.assertEqual(before, data)
        row, = [r for r in rows if (r["Währung"], r["Faktor"]) == ("AUD", "Inflation")]
        self.assertIsNone(row["Wert"])
        self.assertEqual(row["Status"], "Gesperrt")
        note = live._overview_gap(row)
        self.assertIn("unterschiedliche Monate", note)
        self.assertTrue(any(note in c.args[0] for c in ui.markdown.call_args_list))
        blob, = [c.kwargs["data"] for c in ui.download_button.call_args_list
                 if c.kwargs.get("key") == "fx_overview_export_csv"]
        exported, = [r for r in csv.DictReader(io.StringIO(blob.decode("utf-8-sig"))) if r["Währung"] == "AUD"]
        self.assertEqual(exported["Inflation (% zum Vorjahr)"], "—")
        self.assertIn(note, exported["Sperrhinweise (bei Auswertung)"])
