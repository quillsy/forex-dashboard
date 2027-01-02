"""Only displays change. Fixture prices, release gates and stored returns stay intact."""
import ast
import copy
from pathlib import Path
import unittest
from unittest.mock import MagicMock, patch

import numpy as np
import pandas as pd

import dashboard_ui as dash
from test_signal_history import NOW, PAIR, factors, pair, public_history


class SmallObservations(unittest.TestCase):
    def setUp(self):
        def row(value):
            return {"score": value, "weight": 55, "yield_day": None,
                    "factors": {"Geldpolitik": value, "Inflation": value}}
        self.rows = {"USD": row(0), "GBP": row(.01), "EUR": row(-.03)}

    def test_signed_columns_ranks_and_export_preserve_zero_and_direction(self):
        ranks = dash.strength_ranks(self.rows)
        self.assertEqual(ranks, {"GBP": 1, "USD": 2, "EUR": 3})
        view = dash.strength_table(self.rows, ranks, NOW)
        for column in ("CORE Score", "Score (nur CORE)", "Geldpolitik (35%)", "Inflation (20%)"):
            self.assertEqual([r[column] for r in view], ["+0.01", "+0.0", "-0.03"])
        self.assertEqual(view[0]["PMI (20%)"], "—")
        self.assertEqual(dash.signed_score(12.345), "+12.3")
        self.assertEqual(dash.signed_score(None), "—")
        self.assertEqual(dash.signed_score(1e-7), "+0.0000001")
        self.assertEqual(dash.signed_score(-0.0), "+0.0")
        for invalid in (10 ** 400, True, float("nan"), float("inf")):
            self.assertEqual(dash.signed_score(invalid), "—")
        frame = pd.DataFrame({"Wert": [dash.signed_score(v) for v in (0, 1e-7, -.03, 1, None)]})
        ordered = dash.table_view(frame, sort_index=0)["Wert"].tolist()
        self.assertEqual(ordered, ["-0.03", "+0.0", "+0.0000001", "+1.0", "—"])
        exported = dash.table_csv(frame).decode("utf-8-sig")
        self.assertIn("\n+0.0000001\n", exported)
        self.assertNotIn("'+", exported)

    def test_strength_chart_labels_and_extremes_use_the_same_precision(self):
        ui = MagicMock()
        ui.columns.return_value = [MagicMock() for _ in range(4)]
        with patch("live_data.strength_snapshot", return_value=(NOW, self.rows)), \
                patch.object(dash, "render_chart") as chart, patch.object(dash, "render_table"):
            dash.render_strength(ui, MagicMock())
        first, second = ui.columns.return_value[:2]
        self.assertEqual(first.metric.call_args.args[1], "GBP (+0.01)")
        self.assertEqual(second.metric.call_args.args[1], "EUR (-0.03)")
        self.assertEqual(list(chart.call_args.args[1].data[0].text), ["-0.03", "+0.0", "+0.01"])

    def test_currency_archive_preserves_missing_and_unavailable_values(self):
        source = ast.parse(Path(__file__).with_name("app.py").read_text(encoding="utf-8"))
        names = {"finite_number", "format_score", "currency_snapshot_history_row"}
        nodes = [node for node in source.body if isinstance(node, ast.FunctionDef) and node.name in names]
        ns = {"np": np}
        exec(compile(ast.Module(body=nodes, type_ignores=[]), "<archive>", "exec"), ns)
        snapshot = {"core_score": -.01, "factor_scores": {"GDP": .004, "Inflation": 0, "PMI": False}}
        row = ns["currency_snapshot_history_row"]("sample", snapshot)
        self.assertEqual(row["BASE CORE"], "-0.01")
        self.assertEqual(row["GDP (5%)"], "+0.004")
        self.assertEqual(row["Inflation (20%)"], "+0.0")
        self.assertEqual(row["PMI (20%)"], "N/A")
        self.assertEqual(row["Arbeitsmarkt (20%)"], "N/A")

    @patch("signal_history.publication_hold", return_value=None)
    def test_only_verified_prices_can_disambiguate_a_rounded_trade(self, _synthetic):
        for direction, price, outcome, expected in (
                (1, 100.0001, "CORRECT", "+0.0001%"),
                (-1, 100.0001, "WRONG", "-0.0001%"),
                (1, 100, "NEUTRAL", "+0.000%")):
            record = pair(direction)
            step = record["outcomes"]["1"]
            step.update(exit_price=price, status=outcome, return_pct=0.0, directional_return_pct=0.0)
            original = copy.deepcopy(record)
            row, = public_history({PAIR: record}, NOW)[1]
            self.assertEqual(record, original)
            self.assertEqual(row["Rendite 1T"], expected)
            self.assertEqual(row["Rendite 3T"], f"{direction:+.3f}%")
            step["status"] = "WRONG" if outcome == "CORRECT" else "CORRECT"
            self.assertFalse(public_history({PAIR: record}, NOW)[1])
        self.assertEqual(public_history({PAIR: pair(completed=False)}, NOW)[1][0]["Rendite 1T"], "Offen")

    @patch("signal_history.publication_hold", return_value=None)
    def test_neutral_signal_preserves_small_divergence_and_no_trade_status(self, _synthetic):
        record = pair(0)
        record["base_currency_details"] = factors(.01)
        record["pair_signal"].update(divergence=.01, base_core=.01)
        row, = public_history({PAIR: record}, NOW)[1]
        self.assertEqual(row["Divergenz"], "+0.01")
        self.assertEqual(row["Signal"], "NEUTRAL")
        self.assertEqual(row["Rendite 1T"], "Kein Trade")
