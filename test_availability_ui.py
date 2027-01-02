"""Offline checks for unavailable fields and genuine zeros in the displayed dashboard."""
import ast
import copy
import csv
import io
from pathlib import Path
import unittest
from unittest.mock import MagicMock, Mock, patch

import numpy as np
import pandas as pd

import dashboard_ui as ui
import live_data as live


class AvailabilityTests(unittest.TestCase):
    def test_only_confirmed_missing_inputs_can_produce_zero_or_partial_coverage(self):
        complete = {**dict.fromkeys(live.FACTORS, 0), "_completeness": 100, "_missing": []}
        self.assertEqual(live.checked_coverage(complete), 100)
        empty = {**dict.fromkeys(live.FACTORS), "_completeness": 0, "_missing": list(live.FACTORS)}
        self.assertEqual(live.checked_coverage(empty), 0)
        partial = {**complete, "PMI": None, "_missing": ["PMI"], "_completeness": 80}
        self.assertEqual(live.checked_coverage(partial), 80)
        for item in (None, {}, {"_completeness": 100}, dict(complete, PMI=None),
                     dict(partial, _missing=[]), dict(partial, _missing=["PMI", "PMI"]),
                     dict(partial, _completeness=100), dict(complete, _missing=""),
                     dict(empty, _completeness=False), dict(complete, _completeness="100")):
            with self.subTest(case=item):
                self.assertIsNone(live.checked_coverage(item))
        for invalid in (False, np.bool_(False), float("inf"), float("nan"), "", "0", 10 ** 400):
            self.assertIsNone(live.checked_coverage(dict(complete, GDP=invalid)))

    def test_policy_source_date_and_combination_are_independent_of_the_bond(self):
        state = dict(rate=0, rate_effective_date="2026-04-15", live_status="Amtlich bestätigt.",
                     central_bank="UNTRUSTED_LABEL")
        definition = live.POLICY_RATE_DEFINITIONS["CHF"]
        row = ui.policy_indicator(state, definition, None, "N/A")
        self.assertEqual(row["Bezugsdatum"], "Gültig ab 2026-04-15")
        self.assertEqual(row["Quelle"], definition["central_bank"])
        self.assertEqual(row["Wert"], "0.00%")
        self.assertIn("gesperrt", row["Status"])
        self.assertNotIn("UNTRUSTED_LABEL", str(row))
        combined = ui.policy_indicator(state, definition, 0, "+0.0")
        self.assertIn("mit 2J-Rendite", combined["Modell-Score"])
        for rate, score in [(0.01, "+1.0"), (0, "N/A"), (None, "+1.0")]:
            self.assertEqual(ui.policy_indicator(state, definition, rate, score)["Modell-Score"],
                             "Kein Einzel-Score")
        for invalid in [dict(rate=None), dict(rate_effective_date=None),
                        dict(rate_effective_date="2026-02-31"), dict(rate_effective_date="20260415")]:
            view = ui.policy_indicator({**state, **invalid}, definition, 0, "+1.0")
            self.assertEqual((view["Wert"], view["Bezugsdatum"]), ("N/A", "—"))

    @classmethod
    def setUpClass(cls):
        cls.tree = ast.parse(Path(__file__).with_name("app.py").read_text(encoding="utf-8"))
        functions = [node for node in cls.tree.body if isinstance(node, ast.FunctionDef)
                     and node.name in ("finite_number", "format_score", "get_inflation_expectation_signal",
                                       "currency_coverage_caption")]
        cls.app = {"np": np}
        exec(compile(ast.Module(functions, []), "<scores>", "exec"), cls.app)

    def test_score_coverage_distinguishes_unverified_and_partial_from_complete(self):
        caption = self.app["currency_coverage_caption"]
        for invalid in (None, -1, 101, False, float("nan")):
            self.assertIn("ungeprüft", caption({"_completeness": invalid}))
        for rate in (0, 20, 45, 50, 80, 100):
            label = caption({"_completeness": rate})
            self.assertIn(f"{rate} % des CORE-Gewichts", label)
            self.assertIn("50 %" if rate < 100 else "100 %", label)
            self.assertEqual("mindestens" in label, rate < 50)
        for invalid in (None, False, "3", float("inf"), np.bool_(True), float("nan")):
            self.assertEqual(ui.format_policy_rate(invalid), "N/A")

    def test_partial_detail_dict_does_not_invent_zero(self):
        calls = [node for node in ast.walk(self.tree) if isinstance(node, ast.Call)
                 and isinstance(node.func, ast.Name) and node.func.id == "format_score"
                 and isinstance(node.args[0], ast.Call)
                 and isinstance(node.args[0].func, ast.Attribute)
                 and node.args[0].func.attr == "get"
                 and isinstance(node.args[0].func.value, ast.Name)
                 and node.args[0].func.value.id in ("cats_d", "b_details", "q_details")]
        self.assertGreaterEqual(len(calls), 15)
        for node in calls:
            expression = compile(ast.Expression(node), "<score-field>", "eval")
            field = node.args[0].args[0].value
            for source, expected in (({}, "N/A"), ({field: None}, "N/A"),
                                     ({field: 0.0}, "+0.0"), ({field: float('nan')}, "N/A")):
                self.assertEqual(eval(expression, self.app, {node.args[0].func.value.id: source}), expected)

    def test_unavailable_expectation_never_becomes_neutral(self):
        signal = self.app["get_inflation_expectation_signal"]
        for invalid in (None, {}, {"oecd_expectation": np.inf}, {"oecd_expectation": False}):
            for pair in ((invalid, {"oecd_expectation": 0.0}), ({"oecd_expectation": 0.0}, invalid)):
                self.app["get_inflation_expectations_data"] = Mock(side_effect=pair)
                label, value, reason = signal("GBP", "USD")
                self.assertEqual(label, "N/A")
                self.assertIsNone(value)
                self.assertIn("fehlen", reason)
        self.app["get_inflation_expectations_data"] = Mock(return_value={"oecd_expectation": 0})
        label, value, _ = signal("GBP", "USD")
        self.assertIn("Neutral", label)
        self.assertEqual(value, 0.0)

    def test_treasury_message_requires_the_exact_source_failure(self):
        row = dict(Währung="USD", Faktor="Geldpolitik", Status="Gesperrt", Wert=None,
                   Grund=live._TREASURY_NOT_FOUND)
        row["Letzter Abruf"] = "Keine bestätigte Prüfung"
        self.assertIn("404", live._overview_gap(row))
        self.assertIn("Treasury", live._gap_requirement(row))
        for change in (dict(Währung="AUD"), dict(Faktor="GDP"), dict(Wert=0), dict(Status="Verfügbar"),
                       dict(Grund=live._TREASURY_NOT_FOUND + " extra"), {"Letzter Abruf": "Siehe Prüfzeit"}):
            self.assertNotIn("404", live._overview_gap(dict(row, **change)) or "")
            self.assertNotIn("extra", live._gap_requirement(dict(row, **change)) or "")
        row["Grund"] = live._TREASURY_UNVERIFIED
        self.assertNotIn("404", live._overview_gap(row))

    def test_requirements_are_specific_and_do_not_repeat_untrusted_text(self):
        for code in live.CURRENCIES:
            row = dict(Währung=code, Faktor="PMI", Status="Gesperrt", Wert=None,
                       Grund=live.publication_hold(code, "PMI"))
            row["Letzter Abruf"] = "Abruf gesperrt"
            self.assertIn("Nutzungsrechte", live._gap_requirement(row))
            self.assertIsNone(live._gap_requirement(dict(row, Wert=0)))
            self.assertIsNone(live._gap_requirement(dict(row, Status="Verfügbar")))
            self.assertNotIn("marker", live._gap_requirement(dict(row, Grund="private-marker")))
        policy = dict(Währung="JPY", Faktor="Geldpolitik", Status="Gesperrt", Wert=None,
                      Grund="Aktuelle Leitzinsprüfung fehlt")
        self.assertIn("Leitzins", live._gap_requirement(policy))

    def test_malformed_gap_rows_do_not_produce_release_advice(self):
        row = dict(Währung="AUD", Faktor="Geldpolitik", Status="Gesperrt", Wert=None,
                   Grund=live._YIELD_GAPS["AUD"])
        row["Letzter Abruf"] = "Keine geprüfte 2J-Reihe"
        self.assertIn("interpoliert", row["Grund"])
        self.assertIn("Anleihezuordnung", live._gap_requirement(row))
        for invalid in (None, [], {}, dict(row, Faktor=[]), dict(row, Währung={})):
            self.assertIsNone(live._overview_gap(invalid))
            self.assertIsNone(live._gap_requirement(invalid))

    def test_empty_optional_metadata_does_not_hide_primary_gaps_or_numeric_zero(self):
        data = pd.DataFrame([{"Faktor":"Inflation", "Wert":None, "5Y (%)":None, "Grund":"Gesperrt",
                              "Leitzins (%)":None, "Datensatz":None},
                             {"Faktor":"Geldpolitik", "Wert":0.0, "5Y (%)":0.0, "Grund":"Geprüft",
                              "Leitzins (%)":0.0, "Datensatz":"A"}])
        before = copy.deepcopy(data)
        markup = ui._record_markup(data, list(data.columns), list(range(len(data.columns))), {},
                                   "Datenstatus und Quellen")
        self.assertEqual(markup.count('data-field="Wert"'), 2)
        for field in ("5Y (%)", "Leitzins (%)", "Datensatz"):
            self.assertEqual(markup.count(f'data-field="{field}"'), 1)
        self.assertIn("Gesperrt", markup)
        self.assertIn("fx-unavailable", markup)
        exported = list(csv.DictReader(io.StringIO(ui.table_csv(data).decode("utf-8-sig"))))
        self.assertEqual(exported[0]["5Y (%)"], "")
        self.assertEqual(exported[1]["5Y (%)"], "0.0")
        pd.testing.assert_frame_equal(data, before)

    def test_blocked_export_names_the_missing_proof_but_empty_batch_is_distinct(self):
        from datetime import datetime, timezone
        now = datetime(2026, 12, 31, 12, tzinfo=timezone.utc)
        for done in (True, False):
            screen = MagicMock()
            batch = {"completed_at": now.isoformat(), "currencies": {}} if done else {}
            with patch.object(live, "load", return_value=batch), patch.object(live, "now_utc", return_value=now), \
                    patch.object(live, "checkout_revision", return_value={"tracked_sources_match":None, "head":None}):
                live.render_status(screen, return_rows=True)
            blob, = [c.kwargs["data"] for c in screen.download_button.call_args_list
                     if c.kwargs.get("key")=="fx_table_currency_blocks_csv"]
            rows=list(csv.DictReader(io.StringIO(blob.decode("utf-8-sig"))))
            self.assertEqual(len(rows),8)
            for row in rows:
                step=row["Was zur Freigabe fehlt"]
                self.assertIn("Branchenwerte" if done else "abgeschlossener",step)
