"""Only exact, currency-matched PMI notices may survive the public projection."""
import ast
import copy
import csv
import io
import json
import unittest
from pathlib import Path
from unittest.mock import patch

import numpy as np

from dashboard_ui import table_csv
import signal_history as history
from source_contracts import publication_hold
from test_signal_history import DAY, MODEL, NOW, PRIVATE, currency


class ArchivedPmiStatusTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        tree = ast.parse(Path(__file__).with_name("app.py").read_text())
        nodes = [node for node in tree.body if isinstance(node, ast.FunctionDef)
                 and node.name in {"finite_number", "currency_snapshot_history_row"}]
        scope = {"np": np}
        exec(compile(ast.Module(nodes, []), "<history-display>", "exec"), scope)
        cls.row = staticmethod(scope["currency_snapshot_history_row"])

    def render(self, code, status):
        key = f"CURR_{code}_{DAY}_{MODEL}"
        record = currency(("Geldpolitik", "PMI"))
        record["currency"] = code
        record["observations"]["PMI"]["_display_status"] = status
        record["observations"]["Geldpolitik"]["_display_status"] = "Gesperrt: " + PRIVATE
        original = copy.deepcopy(record)
        records, pairs, excluded = history.public_history({key: record}, NOW)
        self.assertEqual((len(records), pairs, sum(excluded.values())), (1, [], 0))
        self.assertEqual(record, original)
        result = self.row(*records[0])
        csv_row = next(csv.DictReader(io.StringIO(table_csv([result]).decode("utf-8-sig"))))
        self.assertEqual(result["Sperrhinweise (gespeichert)"], csv_row["Sperrhinweise (gespeichert)"])
        self.assertNotIn(PRIVATE, json.dumps([records, result, csv_row]))
        self.assertEqual(result["PMI (20%)"], "N/A")
        return result["Sperrhinweise (gespeichert)"]

    def test_exact_pmi_notices_only_change_display_text(self):
        for code in history.CURRENCIES:
            with self.subTest(code=code):
                hold = publication_hold(code, "PMI")
                self.assertEqual(self.render(code, "Gesperrt: " + hold),
                                 "Geldpolitik: Gesperrt; PMI: Gesperrt · " + hold.removeprefix("PMI: "))

    def test_remains_historical_if_live_rules_change(self):
        notice = publication_hold("NZD", "PMI")
        with patch.object(history, "publication_hold", return_value=None):
            self.assertIn(notice.removeprefix("PMI: "), self.render("NZD", "Gesperrt: " + notice))

    def test_do_not_guess_or_copy_unrecognized_text(self):
        hold = publication_hold("CHF", "PMI")
        for reason in (PRIVATE, publication_hold("JPY", "PMI"), hold + " " + PRIVATE, hold + " ",
                       hold.lower(), "PMI: Freigabe offen", "PMI: Schlüssel fehlt"):
            with self.subTest():
                self.assertEqual(self.render("CHF", "Gesperrt: " + reason),
                                 "Geldpolitik: Gesperrt; PMI: Gesperrt")
