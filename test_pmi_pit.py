"""Offline publication-time checks without importing app or reading keys."""
import ast
from datetime import datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
import unittest
from unittest.mock import Mock

import numpy as np
import pandas as pd


def isolated_readers():
    tree = ast.parse(Path(__file__).with_name("app.py").read_text(encoding="utf-8"))
    functions = {"get_all_pmi_data", "get_all_pmi_data_historical",
                 "get_bci_value", "get_fred_data_historical", "get_cpi_yoy_details",
                 "compute_currency_details", "use_live_core_cache", "finite_number",
                 "normalized_freshness", "observation_freshness"}
    nodes = [n for n in tree.body if isinstance(n, ast.FunctionDef) and n.name in functions]
    for node in nodes:
        node.decorator_list = []
    nodes.extend(n for n in tree.body if isinstance(n, ast.Assign) and
                 any(isinstance(t, ast.Name) and t.id in {"CPI_SERIES", "CORE_FACTOR_WEIGHTS"} for t in n.targets))
    ns = dict(pd=pd, np=np, os=SimpleNamespace(environ={}), datetime=datetime, FRED_KEY="offline")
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


class HistoricalInflationTests(unittest.TestCase):
    def setUp(self):
        self.ns = isolated_readers()
        self.ns.update(get_fred_data=Mock(), get_worldbank_data_historical=Mock(),
                       get_current_official_cpi=Mock(), live_data=Mock(),
                       get_abs_cpi_data=Mock(return_value=None), get_statsnz_cpi_data=Mock(return_value=None),
                       CURRENCIES={c: {"wb_code": c} for c in ("USD", "EUR", "CHF", "AUD", "NZD")})
        self.read = self.ns["get_cpi_yoy_details"]

    def test_unproven_us_and_euro_history_never_reaches_sources_or_core(self):
        for currency in ("USD", "EUR"):
            for target in ("2022-01-02", (datetime.now().date() - timedelta(days=1)).isoformat()):
                with self.subTest(currency=currency, target=target):
                    details = self.ns["compute_currency_details"](
                        currency, target, include_context=False, factors_to_refresh=("Inflation",))
                    self.assertIsNone(details["Inflation"])
                    self.assertIsNone(details["_observations"]["Inflation"]["value"])
                    self.assertEqual(details["_freshness"]["Inflation"], "PIT_UNAVAILABLE")
        for name in ("get_fred_data", "get_worldbank_data_historical", "get_current_official_cpi"):
            self.ns[name].assert_not_called()
        self.ns["live_data"].details.assert_not_called()

    def test_current_cache_and_collector_remain_available(self):
        today = datetime.now().date()
        reference = (today.replace(day=1) - timedelta(days=1)).replace(day=1)
        observation = dict(value=1.5, date=reference.isoformat(), source="Eurostat", series_id="EA21")
        self.ns["live_data"].details.return_value = dict(
            Inflation=0, _observations={"Inflation": observation}, _freshness={"Inflation": "FRESH"})
        self.assertEqual(self.read("EUR")[0], 1.5)
        self.ns["os"].environ["FX_COLLECTOR"] = "1"
        self.assertEqual(self.read("EUR", today, official_observation=observation)[0], 1.5)
        frame = pd.DataFrame({"date": [pd.Timestamp(reference)], "value": [2.4]})
        self.ns["get_fred_data"].return_value = (frame, None, True)
        self.assertEqual(self.read("USD", today)[0], 2.4)
        self.ns["get_fred_data"].assert_called_once_with(
            self.ns["CPI_SERIES"]["USD"], "offline", units="pc1", propagate_transport=True)

    def test_compounded_changes_require_twelve_consecutive_unique_months(self):
        self.ns["get_statcan_cpi_data"] = Mock(return_value=None)
        dates = pd.date_range("2020-12-01", "2022-01-01", freq="MS")
        frame = pd.DataFrame({"date": dates, "value": 0.1})
        frame.loc[1, "value"] = 2.0  # just outside the window
        self.ns["get_fred_data"].return_value = (frame.iloc[::-1], None, True)
        self.assertAlmostEqual(self.read("CAD", "2022-02-01")[0], (1.001**12 - 1) * 100)
        for bad in (frame.drop(5), pd.concat([frame, frame.loc[[2]]]),
                    pd.concat([frame.drop(5), frame.loc[[4]]]),
                    frame.replace(0.1, np.nan), frame.replace(0.1, -100.0)):
            self.ns["get_fred_data"].return_value = (bad, None, True)
            self.assertEqual(self.read("CAD", "2022-02-01")[5], "UNAVAILABLE")
        self.ns["get_worldbank_data_historical"].assert_not_called()

    def test_index_comparison_requires_unique_calendar_endpoints(self):
        for currency, frequency in (("CHF", "MS"), ("AUD", "QS"), ("NZD", "MS")):
            dates = pd.date_range("2020-10-01", "2022-01-01", freq=frequency)
            frame = pd.DataFrame({"date": dates, "value": 99.0})
            previous = frame.index[frame.date == "2021-01-01"][0]
            frame.loc[previous, "value"] = 100.0
            frame.loc[frame.index[-1], "value"] = 103.0
            with self.subTest(currency=currency):
                # Missing intermediate periods may not move the prior-year comparison.
                self.ns["get_fred_data"].return_value = (frame.drop(previous + 1).iloc[::-1], None, True)
                self.assertAlmostEqual(self.read(currency, "2022-02-01")[0], 3.0)
                for bad in (frame.drop(previous), pd.concat([frame, frame.loc[[previous]]]),
                            pd.concat([frame, frame.tail(1)]), frame.replace(100.0, np.nan)):
                    self.ns["get_fred_data"].return_value = (bad, None, True)
                    self.assertIsNone(self.read(currency, "2022-02-01")[0])
        self.ns["get_worldbank_data_historical"].assert_not_called()


if __name__ == "__main__":
    unittest.main()
