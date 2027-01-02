"""Only sampled quotes with defined coefficients may form a correlation matrix."""
import ast
from datetime import datetime, timedelta
from pathlib import Path
import unittest
from unittest.mock import Mock

import numpy as np
import pandas as pd


class CorrelationEvidence(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        source = ast.parse(Path(__file__).with_name("app.py").read_text(encoding="utf-8"))
        names = {"get_fcs_correlation_data", "get_historical_correlation_matrix"}
        nodes = [node for node in source.body if isinstance(node, ast.FunctionDef) and node.name in names]
        assert {node.name for node in nodes} == names
        for node in nodes:
            node.decorator_list = []
        cls.code = compile(ast.Module(body=nodes, type_ignores=[]), "<correlation>", "exec")

    def setUp(self):
        self.client = Mock()
        self.quotes = Mock()
        ns = dict(pd=pd, np=np, datetime=datetime, timedelta=timedelta, requests=self.client,
                  fetch_fcs_history_live=self.quotes)
        exec(self.code, ns)
        self.live = ns["get_fcs_correlation_data"]
        self.history = ns["get_historical_correlation_matrix"]

    def live_sample(self, offset=0, flat=False):
        def candles(pair, _):
            later = pair == "EUR/GBP"
            dates = pd.bdate_range("2026-03-02", periods=12)
            dates = dates[offset:offset+6] if later else dates[:6]
            prices = [1] * 6 if flat and later else ([3, 5, 1, 7, 4, 9] if later else [1, 2, 3, 4, 5, 6])
            return pd.DataFrame({"date": dates, "close": prices})
        self.quotes.side_effect = candles
        matrix, _, ok = self.live(object())
        return matrix, ok

    def test_disjoint_or_four_common_days_do_not_produce_prices(self):
        for offset in (6, 2):
            self.assertEqual(self.live_sample(offset=offset), (None, False))

    def test_uses_only_the_five_matching_days(self):
        matrix, ok = self.live_sample(offset=1)
        self.assertTrue(ok)
        self.assertTrue(np.isfinite(matrix.to_numpy()).all())
        expected = np.corrcoef([2, 3, 4, 5, 6], [3, 5, 1, 7, 4])[0, 1]
        self.assertAlmostEqual(matrix.at["EUR/USD", "EUR/GBP"], expected)
        self.assertEqual(self.quotes.call_count, 8)
        self.client.get.assert_not_called()

    def test_constant_live_series_is_not_a_success(self):
        self.assertEqual(self.live_sample(flat=True), (None, False))

    def historical_sample(self, flat=False):
        rates = {day.strftime("%Y-%m-%d"): {
            code: 1 if flat and code == "EUR" else a + i
            for a, code in enumerate(("EUR", "GBP", "JPY", "CHF", "CAD", "AUD", "NZD"))}
            for i, day in enumerate(pd.bdate_range("2026-03-02", periods=5), 1)}
        self.client.get.return_value.status_code = 200
        self.client.get.return_value.json.return_value = {"success": True, "data": {"rates": rates}}
        return self.history("2026-03-11")

    def test_constant_historical_series_is_not_a_success(self):
        self.assertEqual(self.historical_sample(flat=True), (None, False))

    def test_historical_sample_remains_available(self):
        matrix, ok = self.historical_sample()
        self.assertTrue(ok)
        self.assertEqual(matrix.shape, (8, 8))
        self.assertTrue(np.isfinite(matrix.to_numpy()).all())
        self.client.get.assert_called_once()
        self.quotes.assert_not_called()
