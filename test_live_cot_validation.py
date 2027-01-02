"""Offline domain and actual-UI regressions for live COT, independent of app import.

Only selected original functions/AST branches are executed. Provider loaders,
manual storage and Streamlit are mocked; no numeric fixture is a live observation.
"""
import ast
import builtins
import copy
from datetime import datetime, timedelta, timezone
import hashlib
import json
import math
import os
from pathlib import Path
import re
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import MagicMock, Mock, patch
from urllib.parse import urlparse, urlsplit

import numpy as np
import pandas as pd


APP_PATH = Path(__file__).with_name("app.py")
TREE = ast.parse(APP_PATH.read_text(encoding="utf-8"))
NOW = datetime(2026, 10, 12, 12, 0, tzinfo=timezone.utc)
SOURCE_REFERENCE = "https://www.cftc.gov/dea/newcot/FinFutWk.txt"
REQUIRED_DETAILS = {"percentile", "status", "reason", "as_of", "sample_size",
                    "source", "input_mode", "checked_at"}
CURRENCIES = {currency: {"flag": currency} for currency in
              ("USD", "EUR", "GBP", "JPY", "CHF", "CAD", "AUD", "NZD")}
COT_SYMBOLS = ast.literal_eval(next(node.value for node in TREE.body
    if isinstance(node, ast.Assign) and any(isinstance(target, ast.Name)
        and target.id == "COT_SYMBOLS" for target in node.targets)))
CODE = COT_SYMBOLS["GBP"]
LONG = "Noncommercial Positions-Long (All)"
SHORT = "Noncommercial Positions-Short (All)"
DATE = "As of Date in Form YYYY-MM-DD"
CODE_COLUMN = "CFTC Contract Market Code"


def forbidden(*args, **kwargs):
    raise AssertionError("No provider, file, or network access is allowed")


def functions_namespace(*, real_manual_reader=False, real_publication=False):
    names = {"finite_number", "parse_live_cot_frames", "get_live_cot_details",
             "get_live_cot_rows", "save_manual_cot_entry", "load_live_manual_cot"}
    nodes = [copy.deepcopy(node) for node in TREE.body
             if isinstance(node, ast.FunctionDef)
             and (node.name in names or node.name.startswith("_live_cot_"))]
    for node in nodes:
        node.decorator_list = []
    ns = {"pd": pd, "np": np, "math": math, "re": re, "json": json,
          "datetime": datetime, "timedelta": timedelta, "timezone": timezone, "os": os,
          "urlparse": urlparse, "urlsplit": urlsplit, "CURRENCIES": CURRENCIES,
          "COT_SYMBOLS": COT_SYMBOLS, "load_cot_year_cached": Mock(side_effect=forbidden),
          "load_live_cot_context": Mock(return_value=None),
          "live_data": SimpleNamespace(selected_live_directory=lambda: Path("a" * 40)),
          "load_manual_cot": Mock(side_effect=forbidden), "operator_is_authorized": lambda: False,
          "open": Mock(side_effect=forbidden), "requests": SimpleNamespace(get=forbidden),
          "st": Mock(), "get_cot_signal": Mock(side_effect=forbidden),
          "get_latest_cot_percentile": Mock(side_effect=forbidden)}
    module = ast.Module(body=[ast.ImportFrom(module="__future__", names=[
        ast.alias(name="annotations")], level=0)] + [node for node in TREE.body
        if isinstance(node, ast.Assign) and any(isinstance(target, ast.Name)
            and target.id == "LIVE_COT_SYMBOLS" for target in node.targets)] + nodes,
        type_ignores=[])
    exec(compile(ast.fix_missing_locations(module), "<live-cot-functions>", "exec"), ns)
    if not real_publication:
        ns["_live_cot_publication"] = Mock(side_effect=lambda result, context, now: result)
    if not real_manual_reader:
        ns["load_live_manual_cot"] = Mock(return_value={})
    return ns


def frame(nets=(1, 2, 3, 4, 5, 2), *, code=CODE, age=0, end=None):
    latest = pd.Timestamp(end or NOW).normalize() - pd.Timedelta(days=age)
    dates = pd.date_range(end=latest, periods=len(nets), freq="7D")
    # Whole, nonnegative gross positions permit positive and negative net fixtures.
    return pd.DataFrame({CODE_COLUMN: [code] * len(nets),
                         DATE: [value.date().isoformat() for value in dates],
                         LONG: [1000 + max(net, 0) for net in nets],
                         SHORT: [1000 + max(-net, 0) for net in nets]})


def snapshot(values):
    """Synthetic central snapshot; parser tests mock the independent calendar check."""
    if values is None:
        return None
    rows = values.rename(columns={CODE_COLUMN: "code", DATE: "as_of", LONG: "long", SHORT: "short"}).to_dict("records")
    return {"records": rows, "weekly_codes": sorted(set(values[CODE_COLUMN])),
            "weekly_as_of": max(values[DATE]), "fetched_at": NOW.isoformat(),
            "last_error": None, "calendar_html": "synthetic calendar, validation mocked separately"}


def manual(percentile=50.0, *, age=0, **changes):
    entry = {"position": "Neutral", "net_position": 0, "percentile": percentile,
             "date": (NOW - timedelta(days=age)).date().isoformat(),
             "source_reference": SOURCE_REFERENCE}
    entry.update(changes)
    return entry


def canonical_ast_digest(node):
    """Keep syntax fields stable across Python 3.10/3.13, not dump formatting.

    Python 3.12 added type_params to functions/classes. Only its absent-versus-
    empty representation is normalized; actual type parameters remain protected.
    Locations are excluded because iter_fields contains syntax, not attributes.
    """
    def normalize(value):
        if isinstance(value, ast.AST):
            return {"node": type(value).__name__, "fields": {
                field: normalize(child) for field, child in ast.iter_fields(value)
                if not (field == "type_params" and child == [])}}
        if isinstance(value, list):
            return [normalize(child) for child in value]
        return value
    serialized = json.dumps(normalize(node), sort_keys=True, separators=(",", ":"),
                            ensure_ascii=True, allow_nan=False)
    return hashlib.sha256(serialized.encode("utf-8")).hexdigest()


class LiveCOTParserTests(unittest.TestCase):
    def setUp(self):
        self.ns = functions_namespace()

    def parse(self, frames, code=CODE, now=NOW):
        result = self.ns["parse_live_cot_frames"](code, frames, now)
        self.assertTrue(REQUIRED_DETAILS <= result.keys())
        self.assertIn(result["status"], {"VALID", "UNAVAILABLE", "INVALID", "STALE"})
        self.assertIsInstance(result["sample_size"], int)
        self.assertIsInstance(result["reason"], str)
        self.assertEqual(result["input_mode"], "automatic")
        return result

    def assert_blocked(self, result, status=None):
        self.assertIsNone(result["percentile"])
        self.assertNotEqual(result["status"], "VALID")
        self.assertTrue(result["reason"])
        if status:
            self.assertEqual(result["status"], status)

    def test_missing_frames_do_not_become_neutral_fifty(self):
        for frames in ([], [None], [pd.DataFrame()], [None, pd.DataFrame()]):
            with self.subTest(frames=len(frames)):
                self.assert_blocked(self.parse(frames), "UNAVAILABLE")

    def test_missing_selected_contract_is_unavailable_even_when_other_data_exists(self):
        self.assert_blocked(self.parse([frame(code="092741")]), "UNAVAILABLE")

    def test_genuine_fifty_is_valid_and_visible(self):
        result = self.parse([frame()])
        self.assertEqual(result["status"], "VALID")
        self.assertEqual(result["percentile"], 50.0)
        self.assertEqual(result["as_of"], "2026-10-12")
        self.assertEqual(result["sample_size"], 6)
        self.assertTrue(result["source"])

    def test_five_observations_are_sufficient_but_four_are_not(self):
        self.assertEqual(self.parse([frame(nets=(1, 2, 3, 4, 2))])["status"], "VALID")
        self.assert_blocked(self.parse([frame(nets=(1, 2, 3, 2))]))

    def test_window_is_at_most_156_unique_observations(self):
        # An all-history rank would be 45/200; the tail rank is exactly 1/156.
        nets = [-10] * 44 + [10] * 155 + [0]
        result = self.parse([frame(nets=nets)])
        self.assertEqual(result["status"], "VALID")
        self.assertEqual(result["sample_size"], 156)
        self.assertAlmostEqual(result["percentile"], 100.0 / 156)

    def test_ten_day_report_is_valid_eleven_day_report_is_stale(self):
        self.assertEqual(self.parse([frame(age=10)])["status"], "VALID")
        old = self.parse([frame(age=11)])
        self.assert_blocked(old, "STALE")
        self.assertEqual(old["as_of"], "2026-10-01")

    def test_future_latest_report_does_not_fall_back_to_older_report(self):
        values = frame()
        values.loc[values.index[-1], DATE] = "2026-10-13"
        self.assert_blocked(self.parse([values]), "INVALID")

    def test_invalid_current_gross_positions_never_fall_back_to_older_data(self):
        for column in (LONG, SHORT):
            for value in (float("nan"), float("inf"), -1, 0.5, "bad", True):
                with self.subTest(column=column, value=repr(value)):
                    values = frame()
                    values[column] = values[column].astype(object)
                    values.loc[values.index[-1], column] = value
                    self.assert_blocked(self.parse([values]), "INVALID")

    def test_zero_gross_and_negative_net_positions_are_valid(self):
        values = frame(nets=(-3, -2, -1, 0, 1, -1))
        values.loc[values.index[-1], LONG] = 0
        values.loc[values.index[-1], SHORT] = 1
        self.assertEqual(self.parse([values])["status"], "VALID")

    def test_invalid_date_cannot_confirm_freshness(self):
        for value in ("bad", "", None, "2026-02-30"):
            with self.subTest(value=value):
                values = frame()
                values.loc[values.index[-1], DATE] = value
                self.assert_blocked(self.parse([values]), "INVALID")

    def test_iso_and_yymmdd_contract_date_formats_agree(self):
        original = frame()
        compact = original.rename(columns={DATE: "As of Date in Form YYMMDD"})
        compact["As of Date in Form YYMMDD"] = pd.to_datetime(
            compact["As of Date in Form YYMMDD"]).dt.strftime("%y%m%d")
        iso_result, compact_result = self.parse([original]), self.parse([compact])
        for key in ("status", "percentile", "as_of", "sample_size"):
            self.assertEqual(iso_result[key], compact_result[key])

    def test_contract_code_padding_and_supported_column_name(self):
        values = frame(code=96742).rename(columns={CODE_COLUMN: "CFTC_Contract_Market_Code"})
        self.assertEqual(self.parse([values])["status"], "VALID")

    def test_both_date_columns_must_agree_including_newest_report(self):
        values = frame()
        values["As of Date in Form YYMMDD"] = pd.to_datetime(values[DATE]).dt.strftime("%y%m%d")
        self.assertEqual(self.parse([values])["status"], "VALID")
        values.loc[values.index[-1], "As of Date in Form YYMMDD"] = "261013"
        self.assert_blocked(self.parse([values]), "INVALID")

    def test_both_contract_code_columns_must_agree(self):
        values = frame()
        values["CFTC_Contract_Market_Code"] = CODE
        self.assertEqual(self.parse([values])["status"], "VALID")
        values.loc[values.index[-1], "CFTC_Contract_Market_Code"] = "092741"
        self.assert_blocked(self.parse([values]), "INVALID")

    def test_duplicate_column_names_after_whitespace_normalization_are_invalid(self):
        values = frame()
        values[LONG + " "] = values[LONG]
        self.assert_blocked(self.parse([values]), "INVALID")

    def test_euro_fx_and_usd_index_market_names_agree_with_their_original_codes(self):
        for code, name in (("099741", "EURO FX - CHICAGO MERCANTILE EXCHANGE"),
                           ("098662", "USD INDEX - ICE FUTURES U.S.")):
            for column in ("Market and Exchange Names", "Market_and_Exchange_Names"):
                with self.subTest(code=code, column=column):
                    values = frame(code=code)
                    values[column] = name
                    self.assertEqual(self.parse([values], code=code)["status"], "VALID")

    def test_known_market_name_conflict_cannot_pass_a_numeric_contract_check(self):
        for code, wrong_name in (("099741", "USD INDEX - ICE FUTURES U.S."),
                                ("098662", "EURO FX - CHICAGO MERCANTILE EXCHANGE")):
            with self.subTest(code=code):
                values = frame(code=code)
                values["Market and Exchange Names"] = wrong_name
                self.assert_blocked(self.parse([values], code=code), "INVALID")

    def test_non_ascii_lookalikes_are_not_official_labels(self):
        for column in ("Market and Exchange Names", "Market_and_Exchange_Names"):
            values = frame(code="099741")
            values[column] = "EURO FX - CH\u0131CAGO MERCANTILE EXCHANGE"
            self.assert_blocked(self.parse([values], code="099741"), "INVALID")

    def test_exact_duplicate_reports_do_not_inflate_sample_or_change_rank(self):
        values = frame()
        result = self.parse([values, values.copy(deep=True)])
        self.assertEqual(result["status"], "VALID")
        self.assertEqual(result["sample_size"], 6)
        self.assertEqual(result["percentile"], 50.0)

    def test_conflicting_current_duplicate_is_invalid(self):
        values = frame()
        conflict = values.tail(1).copy()
        conflict[LONG] += 20
        self.assert_blocked(self.parse([values, conflict]), "INVALID")

    def test_input_frames_and_order_are_not_mutated(self):
        values = frame().iloc[::-1].copy()
        saved = values.copy(deep=True)
        self.assertEqual(self.parse([values])["percentile"], 50.0)
        pd.testing.assert_frame_equal(values, saved)

    def test_missing_required_schema_is_blocked(self):
        for column in (DATE, CODE_COLUMN, LONG, SHORT):
            with self.subTest(column=column):
                self.assert_blocked(self.parse([frame().drop(columns=[column])]))

    def test_utc_normalization_preserves_calendar_age_and_reports_check_time(self):
        local_now = datetime(2026, 10, 13, 1, 0, tzinfo=timezone(timedelta(hours=2)))
        result = self.parse([frame(age=10)], now=local_now)
        self.assertEqual(result["status"], "VALID")
        checked = pd.Timestamp(result["checked_at"])
        self.assertIsNotNone(checked.tzinfo)
        self.assertEqual(checked, pd.Timestamp("2026-10-12T23:00:00Z"))
        naive = self.parse([frame()], now=NOW.replace(tzinfo=None))
        self.assertEqual(pd.Timestamp(naive["checked_at"]), pd.Timestamp(NOW))



class LiveCOTPublicationIntegrationTests(unittest.TestCase):
    """Use the real schedule checker with synthetic collector receipts, no I/O."""
    def setUp(self):
        from test_cot_freshness import page, utc
        self.ns = functions_namespace(real_publication=True)
        self.now = utc("2026-12-04T20:45:00Z")
        self.fetched = "2026-12-04T20:40:00Z"
        self.calendar = page()

    def read(self, as_of="2026-12-01", *, now=None, **changes):
        values = frame(end=as_of)
        context = snapshot(values)
        context.update(calendar_html=self.calendar, fetched_at=self.fetched,
                       calendar_checked_at=changes.get("fetched_at", self.fetched))
        context.update(changes)
        self.ns["load_live_cot_context"].return_value = context
        return self.ns["get_live_cot_details"]("GBP", now or self.now)

    def test_reject_ambiguous_receipt_before_displaying_time(self):
        for suffix in ("-00:00", ".0000001Z", "Z ", "+00:00:00"):
            result = self.read(fetched_at=self.fetched[:-1] + suffix)
            self.assertNotEqual(result["status"], "VALID")
            self.assertIsNone(result["fetched_at"])
            self.assertIsNone(result["percentile"])
            self.assertNotIn("net_contracts", result)

    def test_no_read_for_invalid_replay_clocks(self):
        for bad in (False, 0, "", "now", pd.NaT, self.now.replace(tzinfo=None),
                    pd.Timestamp(self.now) + pd.Timedelta(nanoseconds=1)):
            rows = self.ns["get_live_cot_rows"](bad)
            self.assertEqual(len(rows), 8)
            self.assertTrue(all(r["status"] == "INVALID" and r["checked_at"] is None for r in rows))
            self.assertEqual(self.ns["get_live_cot_details"]("GBP", bad)["status"], "INVALID")
        self.ns["load_live_cot_context"].assert_not_called()

    def test_read_finishing_just_after_expiry_clears_net_and_rank(self):
        self.assertEqual(self.read()["status"], "VALID")
        end = pd.Timestamp(self.fetched) + timedelta(hours=1)
        clock = self.ns["_live_cot_now"]
        for delta in (0, 1):
            last = end + timedelta(microseconds=delta)
            for view in ("rows", "details"):
                instants = iter((end, end, last))
                def read_clock(t=None):
                    return clock(t) if t is not None else next(instants)
                with patch.dict(self.ns, _live_cot_now=read_clock):
                    if view == "rows":
                        rows = self.ns["get_live_cot_rows"]()
                        self.assertEqual({r["checked_at"] for r in rows}, {last.isoformat()})
                        item = next(r for r in rows if r["currency"] == "GBP")
                    else:
                        item = self.ns["get_live_cot_details"]("GBP")
                    self.assertEqual(item["status"], "STALE" if delta else "VALID")
                    self.assertEqual(item.get("net_contracts") is None, bool(delta))
                    self.assertEqual(item["percentile"] is None, bool(delta))

    def test_backwards_or_lost_clock_after_input_read(self):
        stamp = pd.Timestamp(self.now)
        for ticks in ((stamp, stamp - timedelta(seconds=1)),
                      (stamp, stamp + timedelta(seconds=1), stamp),
                      (stamp, stamp, ValueError("unavailable"))):
            with patch.dict(self.ns, _live_cot_now=Mock(side_effect=ticks)):
                self.assertEqual(self.ns["get_live_cot_details"]("GBP")["status"], "INVALID")

    def test_same_central_data_preserves_real_fifty_and_fetch_provenance(self):
        result = self.read()
        self.assertEqual(result["status"], "VALID")
        self.assertEqual(result["percentile"], 50.0)
        self.assertEqual(result["fetched_at"], self.fetched)
        self.assertEqual(result["scheduled_release_at"], "2026-12-04T15:30:00-05:00")
        self.assertIn("unbekannt", result["reason"])
        self.ns["load_cot_year_cached"].assert_not_called()

    def test_unconfirmed_or_stale_receipt_withholds_net_and_change(self):
        for changes in ({"weekly_codes": []}, {"last_error": "COT_WEEKLY_INVALID"},
                        {"fetched_at": "2026-12-04T18:00:00Z"}):
            with self.subTest(changes=changes):
                details = self.read(**changes)
                self.assertNotEqual(details["status"], "VALID")
                for key in ("net_contracts", "weekly_change", "long_change", "short_change", "previous_as_of"):
                    self.assertIsNone(details.get(key))
                row = next(r for r in self.ns["get_live_cot_rows"](self.now) if r["currency"] == "GBP")
                for key in ("Netto (Kontrakte)", "Änderung zur Vorwoche", "Vorwoche (As-of)"):
                    self.assertEqual(row[key], "N/A")

    def test_ten_day_old_report_is_not_current_after_next_scheduled_release(self):
        result = self.read("2026-11-24")
        self.assertEqual(result["status"], "STALE")
        self.assertIsNone(result["percentile"])

    def test_previous_report_can_match_before_the_next_release(self):
        from test_cot_freshness import utc
        result = self.read("2026-11-24", now=utc("2026-12-04T20:29:00Z"),
                           fetched_at="2026-12-04T20:25:00Z")
        self.assertEqual(result["status"], "VALID")

    def test_old_check_cannot_be_renewed_by_render_time(self):
        for stamp in ("2026-12-04T20:29:00Z", "2026-12-04T19:40:00Z",
                      "2026-12-04T21:40:00Z", None):
            with self.subTest(fetched_at=stamp):
                result = self.read(fetched_at=stamp)
                self.assertIsNone(result["percentile"])
                self.assertNotEqual(result["status"], "VALID")

    def test_unknown_calendar_or_failed_attempt_cannot_confirm_freshness(self):
        for fields in ({"calendar_html": "<html>outage</html>"},
                       {"calendar_checked_at": "2026-11-04T20:40:00Z"},
                       {"last_error": "COT_WEEKLY_UNAVAILABLE"}):
            result = self.read(**fields)
            self.assertIsNone(result["percentile"])
            self.assertNotEqual(result["status"], "VALID")

    def test_history_only_contract_is_not_claimed_in_current_weekly_file(self):
        result = self.read(weekly_codes=[])
        self.assertIsNone(result["percentile"])
        self.assertNotEqual(result["status"], "VALID")

    def test_expired_calendar_and_long_outage_fail_closed(self):
        from test_cot_freshness import utc
        for checked in (utc("2026-12-04T21:41:00Z"), utc("2027-01-01T10:00:00Z")):
            result = self.read(now=checked)
            self.assertIsNone(result["percentile"])
            self.assertNotEqual(result["status"], "VALID")


class LiveCOTRowsAndManualTests(unittest.TestCase):
    def setUp(self):
        self.ns = functions_namespace()
        self.ns["operator_is_authorized"] = lambda: True

    def details(self, entry=None, automatic=None):
        self.ns["load_live_manual_cot"].return_value = {} if entry is None else {"GBP": entry}
        self.ns["load_live_cot_context"].return_value = snapshot(automatic)
        result = self.ns["get_live_cot_details"]("GBP", NOW)
        self.assertTrue(REQUIRED_DETAILS <= result.keys())
        return result

    def weekly_row(self, values, now=NOW):
        self.ns["load_live_cot_context"].return_value = snapshot(values)
        row = next(r for r in self.ns["get_live_cot_rows"](now) if r["currency"] == "GBP")
        # This fixture mocks the publication hook, including both release times.
        row.update(scheduled_release_at=now.isoformat(), _cot_next=(now + timedelta(days=7)).isoformat())
        return row

    def test_long_and_short_changes_do_not_conflate_covering_and_buying(self):
        values = frame()
        values.loc[4, [LONG, SHORT]] = [20, 40]
        values.loc[5, [LONG, SHORT]] = [18, 30]
        row = self.weekly_row(values.iloc[::-1])
        row["fetched_at"] = NOW.isoformat()  # Publication hook is mocked in this fixture.
        self.assertEqual((row["long_change"], row["short_change"], row["weekly_change"]), (-2, -10, 8))
        from swing_review import _positioning
        self.assertIn("Long -2 · Short -10 · Netto +8", _positioning([row], "GBP", "USD", NOW)[0])
        self.assertFalse(_positioning([row], "GBP", "USD", NOW + timedelta(hours=1)))

    def test_swing_notes_recheck_cot_deadline_at_pair_snapshot(self):
        from swing_review import _positioning
        row = self.weekly_row(frame())
        due = NOW + timedelta(seconds=5)
        row.update(fetched_at=NOW.isoformat(), _cot_next=due.isoformat())
        before = due - timedelta(microseconds=1)
        self.assertTrue(_positioning([row], "GBP", "USD", before))
        self.assertFalse(_positioning([row], "GBP", "USD", due))
        self.assertFalse(_positioning([row], "GBP", "USD", due + timedelta(microseconds=1)))
        self.assertFalse(_positioning([row], "GBP", "USD", before.replace(tzinfo=None)))
        for key in ("scheduled_release_at", "fetched_at", "checked_at", "_cot_next"):
            for bad in (None, "", NOW.replace(tzinfo=None).isoformat(), "2026-10-12T12:00:00-00:00"):
                self.assertFalse(_positioning([{**row, key: bad}], "GBP", "USD", before))
        for change in (dict(checked_at=due.isoformat()), dict(scheduled_release_at=before.isoformat()),
                       dict(fetched_at=before.isoformat()),
                       dict(as_of="2026-10-01", previous_as_of="2026-09-24")):
            self.assertFalse(_positioning([{**row, **change}], "GBP", "USD", before))

    def test_positioning_omits_manual_missing_and_inconsistent_rows(self):
        from swing_review import _positioning
        row = self.weekly_row(frame())
        row["fetched_at"] = NOW.isoformat()  # Publication hook is mocked in this fixture.
        for change in (dict(status="STALE"), dict(input_mode="manual"), dict(previous_as_of=None),
                       dict(long_change=True), dict(weekly_change=99), dict(short_change=None),
                       dict(fetched_at=None), dict(previous_as_of=row["as_of"])):
            self.assertFalse(_positioning([{**row, **change}], "GBP", "EUR", NOW))
        self.assertFalse(_positioning([row], "USD", "EUR", NOW))
        self.assertFalse(_positioning([row, row], "GBP", "EUR", NOW))

    def test_cot_change_does_not_skip_week(self):
        row = self.weekly_row(frame().drop(4))
        for key in ("long_change", "short_change", "weekly_change"):
            self.assertIsNone(row.get(key))

    def test_high_rank_can_be_net_short_and_falling(self):
        row = self.weekly_row(frame((-9, -8, -7, -6, -1, -3)).iloc[::-1])
        self.assertEqual(row["Perzentil"], "83.3%")
        self.assertEqual(row["Netto (Kontrakte)"], "-3")
        self.assertEqual(row["Änderung zur Vorwoche"], "-2")
        self.assertEqual(row["Vorwoche (As-of)"], "2026-10-05")
        self.assertNotRegex(row["Status / Warnung"].lower(), "bullish|bearish")

    def test_weekly_zero_and_positive_crossing_are_distinct_from_missing(self):
        row = self.weekly_row(frame((1, 2, 3, 0, 0)))
        self.assertEqual(row["Netto (Kontrakte)"], "0")
        self.assertEqual(row["Änderung zur Vorwoche"], "0")
        row = self.weekly_row(frame((1, 2, 3, -4, 5)))
        self.assertEqual(row["Änderung zur Vorwoche"], "+9")

    def test_shifted_report_at_year_boundary_and_exact_duplicate(self):
        now = datetime(2026, 1, 6, tzinfo=timezone.utc)
        values = frame(end=now)
        values.loc[4, DATE] = "2025-12-29"
        row = self.weekly_row(pd.concat([values, values.tail(1)]), now)
        self.assertEqual(row["Stichprobe"], "6")
        self.assertEqual(row["Vorwoche (As-of)"], "2025-12-29")
        self.assertEqual(row["Änderung zur Vorwoche"], "-3")
        self.assertEqual(row["missing_weeks"], 0)

    def test_missing_or_unusable_week_does_not_turn_into_two_week_change(self):
        values = frame()
        values.loc[4, LONG] = -1
        for data in (values, values.drop(4)):
            row = self.weekly_row(data)
            self.assertEqual(row["Netto (Kontrakte)"], "2")
            self.assertEqual(row["Änderung zur Vorwoche"], "N/A")
            self.assertEqual(row["Vorwoche (As-of)"], "N/A")
            self.assertIn("Kein gültiger Bericht für die Vorwoche", row["Status / Warnung"])
        row = self.weekly_row(frame().drop(1))
        self.assertIn("Fehlende Wochen in der Stichprobe: 1", row["Status / Warnung"])
        self.assertEqual(row["Änderung zur Vorwoche"], "-3")

    def test_different_dates_in_one_week_are_not_two_weekly_reports(self):
        values = frame()
        values.loc[3, DATE] = "2026-10-06"
        row = self.weekly_row(values)
        self.assertEqual(row["status"], "INVALID")
        self.assertEqual(row["Netto (Kontrakte)"], "N/A")
        self.assertEqual(row["Änderung zur Vorwoche"], "N/A")
        self.assertEqual(row["Perzentil"], "N/A")

    def test_manual_rank_does_not_acquire_an_automatic_weekly_change(self):
        self.ns["load_live_manual_cot"].return_value = {"GBP": manual(0.0)}
        row = self.weekly_row(frame())
        self.assertEqual(row["Perzentil"], "0.0%")
        self.assertEqual(row["Netto (Kontrakte)"], "N/A")
        self.assertEqual(row["Änderung zur Vorwoche"], "N/A")

    def test_position_outside_exact_float_integer_range_is_not_rounded(self):
        values = frame()
        values.loc[5, LONG] = 2**53 + 1
        self.assertEqual(self.weekly_row(values)["status"], "INVALID")

    def test_public_views_never_load_or_export_operator_entries(self):
        from dashboard_ui import table_csv
        self.ns["operator_is_authorized"] = lambda: False
        entry = dict(manual(19.0), source_reference="https://example.org/cot/private-csv-canary")
        self.ns["load_live_manual_cot"].return_value = {"GBP": entry}
        self.ns["load_live_cot_context"].return_value = snapshot(frame())
        self.assertEqual(self.ns["get_live_cot_details"]("GBP", NOW)["input_mode"], "automatic")
        rows = self.ns["get_live_cot_rows"](NOW)
        self.ns["load_live_manual_cot"].assert_not_called()
        self.assertTrue(all(r["input_mode"] == "automatic" for r in rows))
        self.assertNotIn(b"private-csv-canary", table_csv(rows))
        self.ns["operator_is_authorized"] = lambda: True
        self.assertEqual(self.ns["get_live_cot_details"]("GBP", NOW)["percentile"], 19.0)

    def test_all_eight_rows_exist_without_any_valid_data(self):
        rows = self.ns["get_live_cot_rows"](NOW)
        self.assertEqual(len(rows), 8)
        self.assertEqual({row["currency"] for row in rows}, set(CURRENCIES))
        for row in rows:
            self.assertIsNone(row["percentile"])
            self.assertEqual(row["Perzentil"], "N/A")
            self.assertNotEqual(row["status"], "VALID")
            self.assertTrue(REQUIRED_DETAILS <= row.keys())

    def test_one_central_snapshot_and_manual_are_called_once_per_shared_batch(self):
        self.ns["load_live_cot_context"].return_value = snapshot(frame())
        rows = self.ns["get_live_cot_rows"](NOW)
        self.ns["load_live_cot_context"].assert_called_once_with("a" * 40)
        self.ns["load_cot_year_cached"].assert_not_called()
        self.ns["load_live_manual_cot"].assert_called_once_with()
        self.ns["load_manual_cot"].assert_not_called()
        gbp = next(row for row in rows if row["currency"] == "GBP")
        self.assertEqual(gbp["Perzentil"], "50.0%")
        self.assertEqual(gbp["percentile"], 50.0)
        self.assertTrue(all(row["Perzentil"] == "N/A" for row in rows if row["currency"] != "GBP"))

    def test_currency_without_original_contract_mapping_stays_unavailable(self):
        self.assertNotIn("USD", COT_SYMBOLS)
        result = self.ns["get_live_cot_details"]("USD", NOW)
        self.assertIsNone(result["percentile"])
        self.assertNotEqual(result["status"], "VALID")

    def test_live_euro_uses_original_euro_fx_code_without_rewriting_historical_map(self):
        self.assertEqual(COT_SYMBOLS["EUR"], "098662")
        self.assertEqual(self.ns["LIVE_COT_SYMBOLS"]["EUR"], "099741")
        self.ns["load_live_cot_context"].return_value = snapshot(frame(code="099741"))
        result = self.ns["get_live_cot_details"]("EUR", NOW)
        self.assertEqual(result["status"], "VALID")
        self.assertEqual(result["contract_code"], "099741")
        self.assertEqual(result["percentile"], 50.0)

    def test_usd_index_and_euro_cross_contracts_cannot_be_relabelled_as_euro_fx(self):
        for code in ("098662", "299741", "399741"):
            with self.subTest(code=code):
                self.ns["load_live_cot_context"].return_value = snapshot(frame(code=code))
                result = self.ns["get_live_cot_details"]("EUR", NOW)
                self.assertIsNone(result["percentile"])
                self.assertNotEqual(result["status"], "VALID")

    def test_loader_exception_is_contained_and_no_rows_disappear(self):
        self.ns["load_live_cot_context"].side_effect = RuntimeError("synthetic loader outage")
        rows = self.ns["get_live_cot_rows"](NOW)
        self.assertEqual(len(rows), 8)
        self.assertTrue(all(row["percentile"] is None for row in rows))

    def test_manual_usd_is_explicit_external_context_without_invented_contract(self):
        self.ns["load_live_manual_cot"].return_value = {"USD": manual(0.0)}
        rows = self.ns["get_live_cot_rows"](NOW)
        usd = next(row for row in rows if row["currency"] == "USD")
        self.assertEqual(usd["percentile"], 0.0)
        self.assertEqual(usd["Perzentil"], "0.0%")
        self.assertEqual(usd["input_mode"], "manual")
        self.assertEqual(usd["sample_size"], 0)
        self.assertIn("nicht automatisch verifiziert", usd["source"])
        self.assertNotIn("USD", COT_SYMBOLS)

    def test_manual_percentile_does_not_round_to_false_extremes_on_screen_or_export(self):
        import cot_export
        for rank, text in ((0, "0.0%"), (0.01, "0.01%"), (50.0, "50.0%"), (99.99, "99.99%"), (100, "100.0%")):
            self.ns["load_live_manual_cot"].return_value = {"USD": manual(rank)}
            row = self.ns["get_live_cot_rows"](NOW)[0]
            self.assertEqual(row["Perzentil"], text)
            self.assertIn("keine amtlichen Kontraktzahlen", row["Status / Warnung"])
            cot_export._check_display(row, NOW.date())
            if rank in (0.01, 99.99):
                copy_row = {**row, "Perzentil": f"{rank:.1f}%"}
                with self.assertRaises(ValueError):
                    cot_export._check_display(copy_row, NOW.date())

    def test_valid_manual_is_identified_when_it_overrides_automatic_context(self):
        result = self.details(manual(0.0), frame())
        self.assertEqual(result["percentile"], 0.0)
        self.assertEqual(result["input_mode"], "manual")
        self.assertEqual(result["sample_size"], 0)

    def test_malformed_manual_record_cannot_drop_a_currency_row(self):
        for entry in ([], "not-a-record", 50):
            with self.subTest(entry=entry):
                self.ns["load_live_manual_cot"].return_value = {"GBP": entry}
                rows = self.ns["get_live_cot_rows"](NOW)
                self.assertEqual(len(rows), 8)
                gbp = next(row for row in rows if row["currency"] == "GBP")
                self.assertIsNone(gbp["percentile"])
                self.assertEqual(gbp["Perzentil"], "N/A")

    def test_uncertified_manual_optional_gross_context_is_rejected(self):
        for changes in ({"net_position": float("nan")}, {"net_position": 0.5},
                        {"position": "made-up-position"}):
            with self.subTest(changes=changes):
                result = self.details(manual(**changes))
                self.assertIsNone(result["percentile"])
                self.assertNotEqual(result["status"], "VALID")

    def test_manual_zero_fifty_and_hundred_are_preserved_and_explicitly_manual(self):
        for value in (0.0, 50.0, 100.0):
            with self.subTest(value=value):
                result = self.details(manual(value))
                self.assertEqual(result["status"], "VALID")
                self.assertEqual(result["percentile"], value)
                self.assertEqual(result["input_mode"], "manual")
                self.assertEqual(result["sample_size"], 0)
                self.assertIn("nicht automatisch verifiziert", result["source"])
                self.assertIn(SOURCE_REFERENCE, result["source"])

    def test_invalid_manual_percentiles_are_not_a_fifty_default(self):
        for value in (None, True, -0.1, 100.1, float("nan"), float("inf"), "bad"):
            with self.subTest(value=repr(value)):
                result = self.details(manual(value))
                self.assertIsNone(result["percentile"])
                self.assertNotEqual(result["status"], "VALID")
        missing = manual()
        missing.pop("percentile")
        self.assertIsNone(self.details(missing)["percentile"])

    def test_missing_invalid_and_future_manual_dates_are_blocked(self):
        for value in (None, "", "bad", "2026-02-30", "2026-10-13"):
            with self.subTest(value=value):
                result = self.details(manual(date=value))
                self.assertIsNone(result["percentile"])
                self.assertNotEqual(result["status"], "VALID")

    def test_manual_age_boundary_is_ten_days(self):
        self.assertEqual(self.details(manual(age=10))["status"], "VALID")
        result = self.details(manual(age=11))
        self.assertEqual(result["status"], "STALE")
        self.assertIsNone(result["percentile"])

    def test_manual_reference_requires_safe_https_source_and_redacts_rejected_value(self):
        references = (None, "", "http://example.org/report", "https://u:password@example.org/r",
                      "https://example.org/r?private=secret", "https://example.org/r#private",
                      "https://example.org/<script>", "https://example.org/with space", "not-a-url")
        for value in references:
            with self.subTest(value=value):
                result = self.details(manual(source_reference=value))
                self.assertIsNone(result["percentile"])
                self.assertNotEqual(result["status"], "VALID")
                if value:
                    self.assertNotIn(value, result["reason"])

    def test_private_or_encoded_manual_source_never_reaches_display_or_export(self):
        for reference in ("https://localhost/report", "https://a.internal/report", "https://127.0.0.1/report",
                          "https://example.org/report/qa%2540example.invalid", "https://example.org/api_key/sample",
                          "https://example.org/access%255ftoken/example", "https://example.org/r%3Fkey%3Ddemo",
                          "https://example.org/r%2523example", "https://example.org/" + "sk-" + "a" * 34):
            with self.subTest(reference=reference):
                result = self.details(manual(source_reference=reference))
                self.assertIsNone(result["percentile"])
                self.assertNotIn(reference, str(result))
        valid = "https://example.org/reports/Release%20Notes-2026.pdf"
        self.assertIn(valid, self.details(manual(source_reference=valid))["source"])

    def test_invalid_legacy_manual_can_use_valid_automatic_with_visible_warning(self):
        legacy = {"position": "Neutral", "net_position": 0, "percentile": 99,
                  "date": "2024-01-01"}
        result = self.details(legacy, frame())
        self.assertEqual(result["status"], "VALID")
        self.assertEqual(result["percentile"], 50.0)
        self.assertEqual(result["input_mode"], "automatic")
        self.assertTrue(result["reason"])
        self.assertTrue(any(word in result["reason"].lower() for word in ("manuell", "manual")))

    def test_invalid_manual_entries_and_original_store_are_not_mutated(self):
        store = {"EUR": manual(float("nan")), "USD": {"old": "preserve"}}
        saved = copy.deepcopy(store)
        self.ns["load_live_manual_cot"].return_value = store
        self.ns["get_live_cot_rows"](NOW)
        self.assertEqual(store["USD"], saved["USD"])
        self.assertEqual(store["EUR"].keys(), saved["EUR"].keys())
        self.assertTrue(math.isnan(store["EUR"]["percentile"]))
        self.ns["open"].assert_not_called()


class LiveCOTWriterTests(unittest.TestCase):
    def setUp(self):
        self.ns = functions_namespace()
        self.old = {"USD": {"legacy": True, "percentile": 50, "date": "2022-01-01"}}
        self.ns["load_live_manual_cot"].return_value = copy.deepcopy(self.old)
        self.file = MagicMock()
        self.ns["open"] = MagicMock(return_value=self.file)
        self.dump = Mock()
        self.ns["json"] = SimpleNamespace(dump=self.dump)
        self.current_date = datetime.now(timezone.utc).date().isoformat()

    def write(self, **changes):
        arguments = {"curr": "EUR", "position": "Neutral", "net_pos": 0,
                     "percentile": 50.0, "date_str": self.current_date,
                     "source_reference": SOURCE_REFERENCE}
        arguments.update(changes)
        return self.ns["save_manual_cot_entry"](**arguments)

    def test_authorization_is_required_before_read_or_write_even_for_invalid_input(self):
        with self.assertRaises(PermissionError):
            self.write(percentile=float("nan"))
        self.ns["load_live_manual_cot"].assert_not_called()
        self.ns["open"].assert_not_called()
        self.dump.assert_not_called()

    def test_authorized_write_preserves_other_legacy_entries_and_valid_zero(self):
        self.ns["operator_is_authorized"] = lambda: True
        self.ns.update(open=builtins.open, json=json)
        original_cwd = os.getcwd()
        with tempfile.TemporaryDirectory(prefix="fx-cot-offline-test-") as directory:
            try:
                os.chdir(directory)
                path = Path("manual_cot.json")
                path.write_text(json.dumps(self.old), encoding="utf-8")
                self.write(percentile=0.0, net_pos=-7)
                self.assertEqual(json.loads(path.read_text(encoding="utf-8")), self.old)
                result = json.loads(Path(".manual_cot.private.json").read_text(encoding="utf-8"))
                self.assertEqual(result["USD"], self.old["USD"])
                self.assertEqual(result["EUR"]["percentile"], 0.0)
                self.assertEqual(result["EUR"]["net_position"], -7)
                self.assertEqual(result["EUR"]["source_reference"], SOURCE_REFERENCE)
            finally:
                os.chdir(original_cwd)

    def test_invalid_authorized_inputs_never_reach_the_file_writer(self):
        self.ns["operator_is_authorized"] = lambda: True
        for changes in ({"percentile": float("nan")}, {"percentile": 101},
                        {"percentile": True}, {"net_pos": float("inf")}, {"net_pos": 0.5},
                        {"net_pos": True}, {"position": "unknown"}, {"curr": "XXX"},
                        {"date_str": "not-a-date"}, {"date_str": "2099-01-01"},
                        {"source_reference": None}, {"source_reference": "http://example.org/r"}):
            with self.subTest(changes=changes):
                self.ns["open"].reset_mock()
                self.dump.reset_mock()
                with self.assertRaises(ValueError):
                    self.write(**changes)
                self.ns["open"].assert_not_called()
                self.dump.assert_not_called()

    def test_rejected_private_reference_never_appears_in_writer_exception(self):
        self.ns["operator_is_authorized"] = lambda: True
        reference = "https://example.org/r?api_key=synthetic-private"
        with self.assertRaises(ValueError) as caught:
            self.write(source_reference=reference)
        self.assertNotIn(reference, str(caught.exception))
        self.assertNotIn("synthetic-private", str(caught.exception))
        self.ns["open"].assert_not_called()

    def test_nested_contact_or_credentials_are_rejected_before_write(self):
        self.ns["operator_is_authorized"] = lambda: True
        for path in ("qa%2540example.invalid", "token/demo", "r%3Fkey%3Ddemo", "r%2523private"):
            with self.assertRaises(ValueError) as caught:
                self.write(source_reference="https://example.org/" + path)
            self.assertNotIn(path, str(caught.exception))
        self.ns["open"].assert_not_called()


class FrozenHistoricalAndCoreTests(unittest.TestCase):
    def test_original_historical_getters_and_core_functions_are_ast_unchanged(self):
        # Canonical hashes independently derived from git-show baseline 2e56e927:
        # app.py SHA 8942c925ee05619cdccbdfec32994052af518d08534eeadbb484e0921734a707.
        # No Git history or network is needed when these tests run in shallow CI.
        expected = {
            "load_manual_cot": "c2e84b1dd5e2bd0405a3ec7adb15ff77376632152cce170b807af385a5b60591",
            "get_cot_signal": "8c6a45f4dcefa2dd0588f23e52f30d5969cfd73e31c6a625eb85c83eaab4effb",
            "get_latest_cot_percentile": "4e0a50f4dc6a3ff688a7b5d9f3b04c7213bb23144651fe1153edc3ca28db9f28",
            "compute_correction_score": "bf37b513840bef75391819a6b4bdd2aec8183c6b41d4ba918e3913483e6f1100",
        }
        functions = {node.name: node for node in TREE.body if isinstance(node, ast.FunctionDef)}
        for name, digest in expected.items():
            with self.subTest(function=name):
                self.assertEqual(canonical_ast_digest(functions[name]), digest)

    def test_canonical_hash_normalizes_only_absent_or_empty_type_parameters(self):
        original = next(node for node in TREE.body if isinstance(node, ast.FunctionDef)
                        and node.name == "get_cot_signal")
        absent, empty = copy.deepcopy(original), copy.deepcopy(original)
        fields = tuple(field for field in original._fields if field != "type_params")
        absent._fields = fields
        if hasattr(absent, "type_params"):
            del absent.type_params
        empty._fields = fields + ("type_params",)
        empty.type_params = []
        self.assertEqual(canonical_ast_digest(absent), canonical_ast_digest(empty))
        # A real newly populated syntax field must not disappear during normalization.
        empty.type_params = [ast.Name(id="SyntheticTypeParameter", ctx=ast.Load())]
        self.assertNotEqual(canonical_ast_digest(absent), canonical_ast_digest(empty))

    def test_canonical_guard_rejects_a_representative_actual_body_mutation(self):
        original = next(node for node in TREE.body if isinstance(node, ast.FunctionDef)
                        and node.name == "get_cot_signal")
        changed = copy.deepcopy(original)
        sentinel = next(node for node in ast.walk(changed) if isinstance(node, ast.Constant)
                        and isinstance(node.value, float) and node.value == 50.0)
        sentinel.value = 51.0
        with self.assertRaises(AssertionError):
            self.assertEqual(canonical_ast_digest(changed),
                "8c6a45f4dcefa2dd0588f23e52f30d5969cfd73e31c6a625eb85c83eaab4effb")


class TemporaryStorePreservationTests(unittest.TestCase):
    """Real file behavior is restricted to a fresh temporary directory per test."""
    def setUp(self):
        self.ns = functions_namespace()
        self.ns.update(open=builtins.open, os=os, tempfile=tempfile, json=json,
                       operator_is_authorized=lambda: True)
        self.original_cwd = os.getcwd()
        self.directory = tempfile.TemporaryDirectory(prefix="fx-cot-offline-test-")
        os.chdir(self.directory.name)
        self.path = Path(".manual_cot.private.json")
        self.original = {"USD": {"legacy": True, "percentile": 50,
                                 "date": "2022-01-01", "unknown_field": "retain"}}
        self.path.write_text(json.dumps(self.original), encoding="utf-8")

    def tearDown(self):
        os.chdir(self.original_cwd)
        self.directory.cleanup()

    def write(self):
        return self.ns["save_manual_cot_entry"]("GBP", "Neutral", -7, 0.0,
            datetime.now(timezone.utc).date().isoformat(), source_reference=SOURCE_REFERENCE)

    def test_corrupt_or_nonobject_json_is_never_overwritten(self):
        for original in (b"{broken", b"\xffbad-encoding", b"[]", b"null", b"42",
                         b'{"USD":{"percentile":NaN}}', b'{"USD":{"percentile":Infinity}}',
                         b'{"EUR":{},"EUR":{"percentile":50}}',
                         b'{"USD":{"date":"2026-10-12","date":"2024-01-01"}}'):
            with self.subTest(original=original):
                self.path.write_bytes(original)
                # Simulate the old forgiving reader, proving the writer must read strictly.
                self.ns["load_live_manual_cot"].return_value = {}
                with self.assertRaises(ValueError):
                    self.write()
                self.assertEqual(self.path.read_bytes(), original)

    def test_successful_atomic_write_retains_old_currency_records(self):
        self.ns["load_live_manual_cot"].return_value = copy.deepcopy(self.original)
        self.write()
        saved = json.loads(self.path.read_text(encoding="utf-8"))
        self.assertEqual(saved["USD"], self.original["USD"])
        self.assertEqual(saved["GBP"]["percentile"], 0.0)
        self.assertEqual(saved["GBP"]["net_position"], -7)
        self.assertEqual(saved["GBP"]["source_reference"], SOURCE_REFERENCE)
        self.assertEqual({path.name for path in Path(".").iterdir()}, {".manual_cot.private.json"})

    def test_failed_atomic_replace_keeps_original_bytes_and_cleans_temporary_file(self):
        before = self.path.read_bytes()
        self.ns["load_live_manual_cot"].return_value = copy.deepcopy(self.original)
        with patch("os.replace", side_effect=OSError("synthetic replace failure")):
            with self.assertRaises(ValueError):
                self.write()
        self.assertEqual(self.path.read_bytes(), before)
        self.assertEqual({path.name for path in Path(".").iterdir()}, {".manual_cot.private.json"})

    def test_failed_serialization_keeps_original_bytes_and_cleans_temporary_file(self):
        before = self.path.read_bytes()
        self.ns["load_live_manual_cot"].return_value = copy.deepcopy(self.original)
        with patch("json.dumps", side_effect=ValueError("synthetic serialization failure")):
            with self.assertRaises(ValueError):
                self.write()
        self.assertEqual(self.path.read_bytes(), before)
        self.assertEqual({path.name for path in Path(".").iterdir()}, {".manual_cot.private.json"})


class StrictLiveManualReaderTests(unittest.TestCase):
    """Read actual temporary JSON without ever accepting forgiving last-wins data."""
    def setUp(self):
        self.ns = functions_namespace(real_manual_reader=True)
        self.ns["operator_is_authorized"] = lambda: True
        self.ns.update(open=builtins.open, os=os, json=json)
        self.original_cwd = os.getcwd()
        self.directory = tempfile.TemporaryDirectory(prefix="fx-cot-live-reader-test-")
        os.chdir(self.directory.name)
        self.path = Path("manual_cot.json")

    def tearDown(self):
        os.chdir(self.original_cwd)
        self.directory.cleanup()

    def corrupt_payloads(self):
        first = json.dumps(manual(0.0)).encode()
        last = json.dumps(manual(100.0)).encode()
        return (b"{broken PRIVATE_CONTENT_MUST_NOT_LEAK", b"\xffbad-encoding",
                b"[]", b"null", b"42", b'{"GBP":{"percentile":NaN}}',
                b'{"GBP":{"percentile":Infinity}}',
                b'{"GBP":' + first + b',"GBP":' + last + b'}',
                b'{"GBP":{"date":"2024-01-01","date":"2026-10-12"}}')

    def assert_safe_rows(self, rows, *, automatic=False):
        self.assertEqual(len(rows), 8)
        for row in rows:
            self.assertNotEqual(row["input_mode"], "manual")
            self.assertIn("manuell", row["reason"].lower())
            self.assertNotIn("PRIVATE_CONTENT_MUST_NOT_LEAK", row["reason"])
            self.assertNotIn("PRIVATE_PATH_MUST_NOT_LEAK", row["reason"])
            if automatic and row["currency"] == "GBP":
                self.assertEqual(row["percentile"], 50.0)
                self.assertEqual(row["status"], "VALID")
                self.assertEqual(row["input_mode"], "automatic")
            else:
                self.assertIsNone(row["percentile"])
                self.assertEqual(row["Perzentil"], "N/A")
        self.ns["load_manual_cot"].assert_not_called()

    def test_public_reader_does_not_open_any_store(self):
        self.ns["operator_is_authorized"] = lambda: False
        self.ns["open"] = Mock(side_effect=forbidden)
        self.path.write_bytes(b"not-json")
        self.assertEqual(self.ns["load_live_manual_cot"](), {})
        self.ns["open"].assert_not_called()

    def test_private_store_takes_precedence_and_symlinks_are_rejected(self):
        self.path.write_text(json.dumps({"GBP": manual(1.0)}))
        private = Path(".manual_cot.private.json")
        private.write_text(json.dumps({"GBP": manual(2.0)}))
        self.assertEqual(self.ns["load_live_manual_cot"]()["GBP"]["percentile"],2.0)
        private.unlink()
        private.symlink_to(self.path)
        with self.assertRaises(ValueError):
            self.ns["load_live_manual_cot"]()
        with self.assertRaises(ValueError):
            self.ns["save_manual_cot_entry"]("GBP", "Neutral", 0, 3.0,
                datetime.now(timezone.utc).date().isoformat(), source_reference=SOURCE_REFERENCE)
        self.assertTrue(private.is_symlink())
        self.assertEqual(json.loads(self.path.read_text())["GBP"]["percentile"],1.0)

    def test_missing_manual_file_is_empty_and_is_not_created_by_reader(self):
        self.assertEqual(self.ns["load_live_manual_cot"](), {})
        self.assertFalse(self.path.exists())
        self.ns["load_manual_cot"].assert_not_called()

    def test_valid_manual_file_is_read_once_per_eight_rows_without_mutation(self):
        self.path.write_text(json.dumps({"GBP": manual(0.0)}), encoding="utf-8")
        original = self.path.read_bytes()
        reader = self.ns["load_live_manual_cot"]
        self.ns["load_live_manual_cot"] = Mock(wraps=reader)
        rows = self.ns["get_live_cot_rows"](NOW)
        self.ns["load_live_manual_cot"].assert_called_once_with()
        self.assertEqual(len(rows), 8)
        gbp = next(row for row in rows if row["currency"] == "GBP")
        self.assertEqual(gbp["percentile"], 0.0)
        self.assertEqual(gbp["input_mode"], "manual")
        self.assertEqual(self.path.read_bytes(), original)
        self.ns["load_manual_cot"].assert_not_called()

    def test_corrupt_constants_duplicates_and_nonobjects_raise_without_mutation(self):
        for original in self.corrupt_payloads():
            with self.subTest(original=original):
                self.path.write_bytes(original)
                with self.assertRaises(ValueError) as caught:
                    self.ns["load_live_manual_cot"]()
                self.assertNotIn("PRIVATE_CONTENT_MUST_NOT_LEAK", str(caught.exception))
                self.assertEqual(self.path.read_bytes(), original)
        self.ns["load_manual_cot"].assert_not_called()

    def test_rejected_store_cannot_supply_any_manual_row_and_every_row_warns(self):
        for original in self.corrupt_payloads():
            with self.subTest(original=original):
                self.path.write_bytes(original)
                self.assert_safe_rows(self.ns["get_live_cot_rows"](NOW))
                self.assertEqual(self.path.read_bytes(), original)

    def test_valid_automatic_fallback_keeps_warning_for_each_rejected_store(self):
        self.ns["load_live_cot_context"].return_value = snapshot(frame())
        reader = self.ns["load_live_manual_cot"]
        self.ns["load_live_manual_cot"] = Mock(wraps=reader)
        for original in self.corrupt_payloads():
            with self.subTest(original=original):
                self.path.write_bytes(original)
                self.ns["load_live_manual_cot"].reset_mock()
                self.assert_safe_rows(self.ns["get_live_cot_rows"](NOW), automatic=True)
                self.ns["load_live_manual_cot"].assert_called_once_with()
                self.assertEqual(self.path.read_bytes(), original)

    def test_read_error_is_redacted_and_fallback_never_accepts_manual_data(self):
        self.path.write_text(json.dumps({"GBP": manual(100.0)}), encoding="utf-8")
        original = self.path.read_bytes()
        self.ns["open"] = Mock(side_effect=PermissionError("PRIVATE_PATH_MUST_NOT_LEAK"))
        with self.assertRaises(ValueError) as caught:
            self.ns["load_live_manual_cot"]()
        self.assertNotIn("PRIVATE_PATH_MUST_NOT_LEAK", str(caught.exception))
        self.ns["load_live_cot_context"].return_value = snapshot(frame())
        self.assert_safe_rows(self.ns["get_live_cot_rows"](NOW), automatic=True)
        self.assertEqual(self.path.read_bytes(), original)


class ActualLiveCOTUITests(unittest.TestCase):
    def render_actual_cot_branches(self, manual_zero=False, store_error=False):
        """Run the original shared assignment, sidebar and Tab 11 table ASTs."""
        ns = functions_namespace()
        ns["load_live_cot_context"].return_value = snapshot(frame())
        ns["operator_is_authorized"] = lambda: True
        if manual_zero:
            ns["load_live_manual_cot"].return_value = {"USD": manual(0.0)}
        if store_error:
            ns["load_live_manual_cot"].side_effect = ValueError("PRIVATE_PATH_MUST_NOT_LEAK")
        rows = ns["get_live_cot_rows"](NOW)
        ui = MagicMock()
        from dashboard_ui import render_table as real_render_table
        def render_table(target, data, **options):
            target.table_inputs(data)
            return real_render_table(target, data, **options)
        ns.update(st=ui, cot_live_rows=None, get_live_cot_rows=Mock(return_value=rows), render_table=render_table, render_cme_context_links=Mock())
        assignments = [node for node in ast.walk(TREE) if isinstance(node, ast.Assign)
                       and any(isinstance(target, ast.Name) and target.id == "cot_live_rows"
                               for target in node.targets)
                       and isinstance(node.value, ast.Constant) and node.value.value is None]
        self.assertEqual(len(assignments), 1, "A shared batch must start uninitialized")
        exec(compile(ast.Module(body=assignments, type_ignores=[]), "<cot-shared-batch>", "exec"), ns)
        sidebars = [node for node in ast.walk(TREE) if isinstance(node, ast.With)
                    and any(isinstance(item.context_expr, ast.Call)
                            and item.context_expr.args
                            and isinstance(item.context_expr.args[0], ast.Constant)
                            and item.context_expr.args[0].value == "COT-Status"
                            for item in node.items)]
        self.assertEqual(len(sidebars), 1)
        exec(compile(ast.Module(body=sidebars, type_ignores=[]), "<cot-sidebar-ui>", "exec"), ns)
        tab = next(node for node in ast.walk(TREE) if isinstance(node, ast.With)
                   and any(isinstance(item.context_expr, ast.Name) and item.context_expr.id == "tab11"
                           for item in node.items))
        start = next(index for index, node in enumerate(tab.body) if isinstance(node, ast.Expr)
                     and isinstance(node.value, ast.Call) and node.value.args
                     and isinstance(node.value.args[0], ast.Constant)
                     and isinstance(node.value.func, ast.Attribute)
                     and node.value.func.attr == "subheader"
                     and "COT" in node.value.args[0].value)
        exec(compile(ast.Module(body=tab.body[start:], type_ignores=[]), "<cot-tab11-table-ui>", "exec"), ns)
        ns["get_live_cot_rows"].assert_called_once_with()
        ns["get_cot_signal"].assert_not_called()
        ns["get_latest_cot_percentile"].assert_not_called()
        self.assertEqual(ui.table_inputs.call_count, 2)
        displayed = [call.args[0] for call in ui.table_inputs.call_args_list]
        for table in displayed:
            self.assertIsInstance(table, pd.DataFrame)
            self.assertEqual(len(table), 8)
            self.assertEqual(set(table.columns), {"Währung", "Perzentil", "Bericht (As-of)",
                                                 "Stichprobe", "Planmäßiger Termin", "Amtlicher Abruf", "Quelle", "Status / Warnung",
                                                 "Netto (Kontrakte)", "Änderung zur Vorwoche", "Vorwoche (As-of)"})
        pd.testing.assert_frame_equal(*displayed)
        return displayed[0], ui

    def test_actual_sidebar_and_tab11_share_eight_rows_and_preserve_genuine_fifty(self):
        table, _ = self.render_actual_cot_branches()
        self.assertEqual(table.loc[table["Währung"] == "GBP", "Perzentil"].iloc[0], "50.0%")
        self.assertTrue((table.loc[table["Währung"] != "GBP", "Perzentil"] == "N/A").all())
        self.assertFalse(table["Status / Warnung"].str.contains("Gesund").any())

    def test_actual_sidebar_and_tab11_preserve_manual_zero_with_source_and_asof(self):
        table, _ = self.render_actual_cot_branches(manual_zero=True)
        usd = table.loc[table["Währung"] == "USD"].iloc[0]
        self.assertEqual(usd["Perzentil"], "0.0%")
        self.assertEqual(usd["Bericht (As-of)"], "2026-10-12")
        self.assertEqual(usd["Stichprobe"], "Manuell")
        self.assertIn("nicht automatisch verifiziert", usd["Quelle"])

    def test_actual_sidebar_and_tab11_show_reader_failure_with_automatic_fallback(self):
        table, _ = self.render_actual_cot_branches(store_error=True)
        self.assertEqual(table.loc[table["Währung"] == "GBP", "Perzentil"].iloc[0], "50.0%")
        self.assertTrue((table.loc[table["Währung"] != "GBP", "Perzentil"] == "N/A").all())
        self.assertTrue(table["Status / Warnung"].str.lower().str.contains("manuell").all())
        self.assertFalse(table["Status / Warnung"].str.contains("PRIVATE_PATH_MUST_NOT_LEAK").any())

    def test_actual_manual_ui_passes_source_to_protected_writer(self):
        calls = [node for node in ast.walk(TREE) if isinstance(node, ast.Call)
                 and isinstance(node.func, ast.Name) and node.func.id == "save_manual_cot_entry"]
        self.assertEqual(len(calls), 1)
        self.assertTrue(len(calls[0].args) >= 6 or any(
            item.arg == "source_reference" for item in calls[0].keywords))
        branches = [node for node in ast.walk(TREE) if isinstance(node, ast.If)
                    and any(call is calls[0] for call in ast.walk(node))]
        self.assertTrue(any(any(isinstance(call, ast.Call) and isinstance(call.func, ast.Name)
                              and call.func.id == "operator_is_authorized"
                              for call in ast.walk(branch.test)) for branch in branches))


class TwiceWeeklyPositionTests(unittest.TestCase):
    """Use the real UI selection with isolated calendar and receipt checks."""

    def read(self, points, *, cadence=True, status="MATCHES_SCHEDULE"):
        ns = functions_namespace(real_publication=True)
        end = max(day for day, net in points)
        values = frame([net for day, net in points], end=end)
        values[DATE] = [day for day, net in points]
        context = snapshot(values)
        now = pd.Timestamp(end, tz="UTC") + timedelta(days=2, hours=21)
        context.update(calendar_html="fixture", fetched_at=now.isoformat(),
                       calendar_checked_at=now.isoformat())
        ns["load_live_cot_context"].return_value = context
        calendar = Mock()
        calendar.covers_cadence.return_value = cadence
        with patch("cot_freshness.parse_cftc_release_calendar", return_value=calendar), \
                patch("cot_freshness.check_cot_freshness", return_value={"status": status}) as verify:
            row = next(r for r in ns["get_live_cot_rows"](now) if r["currency"] == "GBP")
            if not cadence:
                verify.assert_not_called()
        return row

    def test_transition_has_net_but_no_mixed_rank_or_prior_week(self):
        points = [(d, 40) for d in frame(end="2026-12-08")[DATE]]
        for day in ("2026-12-14", "2026-12-16"):
            points.append((day, 0))
            row = self.read(points)
            self.assertEqual((row["status"], row["sample_size"], row["net_contracts"]), ("VALID", 1, 0))
            self.assertIsNone(row["percentile"])
            self.assertIn("Perzentil", row["Status / Warnung"])
            self.assertIsNone(row["previous_as_of"])
            self.assertIsNone(row["weekly_change"])

    def test_exact_weekday_net_and_gross_change_and_no_gap_bridging(self):
        points = [("2026-12-14", 8), ("2026-12-16", -40), ("2026-12-21", -2)]
        row = self.read(points[::-1])
        self.assertEqual((row["previous_as_of"], row["weekly_change"]), ("2026-12-14", -10))
        self.assertEqual((row["long_change"], row["short_change"]), (-8, 2))
        self.assertIsNone(row["percentile"])
        row = self.read(points + [("2026-12-30", 5)])
        self.assertEqual(row["sample_size"], 2)
        self.assertIsNone(row["weekly_change"])
        self.assertIsNone(row["previous_as_of"])

    def test_rank_only_after_five_matching_observations(self):
        days = pd.date_range("2026-12-14", periods=5, freq="7D")
        points = [(d.date().isoformat(), n) for d, n in zip(days, (8, 3, 10, 5, 6))]
        mixed = [("2026-12-16", -1), ("2026-12-30", -8)]
        self.assertIsNone(self.read(points[:4] + mixed)["percentile"])
        row = self.read(points + mixed)
        self.assertEqual((row["sample_size"], row["percentile"]), (5, 60.0))

    def test_unknown_stale_or_old_calendar_withholds_all_counts(self):
        for day, kwargs in (("2026-12-15", {}), ("2026-12-14", {"cadence": False}),
                            ("2026-12-16", {"status": "STALE"})):
            row = self.read([(day, 4)], **kwargs)
            self.assertNotEqual(row["status"], "VALID")
            for key in ("net_contracts", "weekly_change", "percentile", "previous_as_of"):
                self.assertIsNone(row.get(key))


if __name__ == "__main__":
    unittest.main()
