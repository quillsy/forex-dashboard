"""Offline PMI and business confidence checks without importing app or reading keys."""
import ast
from datetime import datetime, timedelta
from pathlib import Path
import unittest
from unittest.mock import Mock

import pandas as pd


def isolated_readers():
    tree = ast.parse(Path(__file__).with_name("app.py").read_text(encoding="utf-8"))
    functions = {"get_all_pmi_data", "get_all_pmi_data_historical",
                 "get_bci_value", "get_fred_data_historical"}
    nodes = [n for n in tree.body if isinstance(n, ast.FunctionDef) and n.name in functions]
    for node in nodes:
        node.decorator_list = []
    ns = dict(pd=pd, datetime=datetime, FRED_KEY="offline")
    exec(compile(ast.Module(body=nodes, type_ignores=[]), "<offline-readers>", "exec"), ns)
    return ns


class PublicationTimeTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.readers = isolated_readers()

    def test_pmi_hold_blocks_current_country_list_for_nearby_dates(self):
        today = datetime.now().date()
        browser = Mock(return_value={"USA": dict(last=51, previous=52, reference=today.isoformat())})
        self.readers["parse_tradingeconomics_pmi"] = browser
        for offset in (None, 0, -1, -2, 1, 2):
            day = None if offset is None else (today + timedelta(days=offset)).isoformat()
            with self.subTest(day=day):
                self.assertEqual(self.readers["get_all_pmi_data"](None, None, day), {})
        browser.assert_not_called()

    def test_pmi_hold_blocks_historical_aliases_and_event_caches(self):
        reader = Mock(side_effect=AssertionError("Unqualified historical source"))
        ns = self.readers
        ns.update(get_fred_data=reader, load_eodhd_events_cache=reader, get_eodhd_pmi_historical=reader)
        for day in ("2022-06-15", "2023-01-01", "2024-03-20"):
            for name in ("get_all_pmi_data", "get_all_pmi_data_historical"):
                with self.subTest(day=day, reader=name):
                    result = ns[name]("offline", "offline", day)
                    for code in ("USD", "EUR", "GBP", "JPY", "CHF", "AUD", "CAD", "NZD"):
                        for component in ("m_last", "s_last"):
                            self.assertIsNone(result.get(code, {}).get(component))
        reader.assert_not_called()

    def test_bci_is_separate_and_ignores_later_observations(self):
        ns = self.readers
        for day in ("2022-06-15", "2023-01-01", "2024-03-20"):
            before, after = (pd.Timestamp(day) + timedelta(days=n) for n in (-1, 1))
            df = pd.DataFrame({"date": [after, before], "value": [9, 0]})
            ns["get_fred_data"] = Mock(return_value=(df, None, True))
            for currency in ("EUR", "USD"):
                with self.subTest(day=day, currency=currency):
                    record = ns["get_bci_value"](currency, day)
                    self.assertEqual(record["date"], before.date().isoformat())
                    self.assertEqual(record["value"], 50)
                    self.assertEqual(ns["get_all_pmi_data"]("offline", None, day), {})
            self.assertEqual(ns["get_fred_data"].call_count, 2)


if __name__ == "__main__":
    unittest.main()
