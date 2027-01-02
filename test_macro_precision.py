"""Synthetic display checks for small observations and unavailable signals."""
import ast
import csv
import io
import unittest
from pathlib import Path
from unittest.mock import Mock

import pandas as pd

import dashboard_ui as ui
import live_data


def exported(rows):
    return list(csv.DictReader(io.StringIO(ui.table_csv(rows).decode("utf-8-sig"))))


class MacroPrecisionTests(unittest.TestCase):
    def test_tables_csv_and_sort_distinguish_zero_small_changes_and_missing(self):
        for factor, column in (("GDP", "Reales BIP-Wachstum (YoY)"),
                               ("Inflation", "Zum Vorjahr"),
                               ("Arbeitsmarkt", "Arbeitslosenquote")):
            with self.subTest(factor=factor):
                small = 0.0000001 if factor == "Arbeitsmarkt" else -0.004
                entries = [("USD", 0.002), ("EUR", 0.0), ("GBP", small), ("AUD", 1.2),
                           ("CAD", -0.0), ("CHF", 12), ("JPY", None), ("NZD", float("nan"))]
                rows = [{"Faktor": factor, "Währung": code, "Wert": value, "Quelle": "Test",
                         "Referenzperiode": "2025-Q4" if factor == "GDP" else "2025-12",
                         "Messzeitraum": "M", "Aktualität": "FRESH", "Grund": "Frist abgelaufen",
                         "Status": "Gesperrt" if code == "CHF" else "Verfügbar",
                         "Veröffentlichungsstatus": "Amtlich vorläufig",
                         "Letzter Abruf": "Fehlgeschlagen; letzter geprüfter Wert"}
                        for code, value in entries]
                table = (live_data.inflation_table(rows) if factor == "Inflation"
                         else live_data.macro_table(rows, factor))
                shown = "0,0000001 %" if small > 0 else "-0,004 %"
                for view in (table, exported(table)):
                    self.assertEqual([row[column] for row in view],
                                     ["0,002 %", "0,00 %", shown, "1,20 %", "0,00 %", "—", "—", "—"])
                    self.assertIn("Amtlich vorläufig · letzter Abruf fehlgeschlagen", view[0]["Status"])
                    self.assertIn("Frist abgelaufen", view[5]["Status"])
                ordered = ui.table_view(pd.DataFrame(table), sort_index=1)
                first = ["EUR", "CAD", "GBP"] if small > 0 else ["GBP", "EUR", "CAD"]
                self.assertEqual(ordered["Währung"].tolist(), first + ["USD", "AUD", "CHF", "JPY", "NZD"])
                self.assertEqual(rows[2]["Wert"], small)

    @classmethod
    def setUpClass(cls):
        tree = ast.parse(Path(__file__).with_name("app.py").read_text())
        cls.banner = next(node for node in tree.body if isinstance(node, ast.FunctionDef)
                          and node.name == "render_bias_box")
        cls.metrics = next(node for node in ast.walk(tree) if isinstance(node, ast.Assign)
                           and any(isinstance(t, ast.Name) and t.id == "raw_metrics" for t in node.targets))

    def test_indicator_table_and_csv_keep_rate_direction(self):
        scope = dict(vars(ui), live_data=live_data, sel_curr_fund="EUR", cats_d={}, rate_val=None,
                     y2_val=None, pmi_val=None, format_score=ui.signed_score, cpi_val=-0.004,
                     unemp_val=0.0000001, gdp_val=100 * (100001 / 100000 - 1))
        script = compile(ast.Module([self.metrics], []), "<indicators>", "exec")
        exec(script, scope)
        for table in (scope["raw_metrics"], exported(scope["raw_metrics"])):
            self.assertEqual([table[i]["Wert"] for i in (2, 3, 5)], ["-0.004%", "0.0000001%", "0.001%"])
        scope.update(cpi_val=None, unemp_val=-0.0, gdp_val=float("inf"))
        exec(script, scope)
        self.assertEqual([scope["raw_metrics"][i]["Wert"] for i in (2, 3, 5)], ["N/A", "0.00%", "N/A"])

    def test_pair_banner_does_not_round_to_zero_or_expose_blocked_values(self):
        scope = {"st": Mock()}
        exec(compile(ast.Module([self.banner], []), "<banner>", "exec"), scope)
        for value, signal, expected in ((-0.004, "NT", "-0.004"), (0.03, "NT", "+0.03"),
                                        (0.0, "NT", "+0.0"), (12.3, "INSUFFICIENT DATA", None),
                                        (float("nan"), "NT", None), (True, "NT", None)):
            with self.subTest(value=value, signal=signal):
                scope["render_bias_box"](value, "EUR", "USD", None, None, signal)
                html = scope["st"].markdown.call_args.args[0]
                if expected is not None:
                    self.assertEqual(html.count(expected), 2)
                else:
                    self.assertIn("Fundamental-Signal: N/A", html)
                    self.assertNotIn("NEUTRAL", html)
                    self.assertNotIn("+12.3", html)
