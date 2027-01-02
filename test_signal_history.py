"""Public history projection. All artificial examples stay in the test process."""
import ast
import copy
from contextlib import contextmanager
from datetime import datetime, timezone
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import mock_open, patch

from signal_history import FACTORS, MODEL, load_public_history, public_history

NOW = datetime(2026, 12, 12, tzinfo=timezone.utc)
DAY = "2026-11-02"
TIMES = {"collector_completed_at": DAY + "T18:00:00+00:00",
         "eligibility_checked_at": DAY + "T18:00:01+00:00"}
CURR = f"CURR_USD_{DAY}_{MODEL}"
PAIR = f"PAIR_EURUSD_{DAY}_{MODEL}"
PRIVATE = "INTERNAL_FREE_TEXT"


def factors(score, missing=()):
    return {"factor_scores": {k: None if k in missing else score for k in FACTORS},
            "total_core_score": score, "original_weights": dict(FACTORS),
            "missing_factors": list(missing),
            "data_quality": sum(v for k, v in FACTORS.items() if k not in missing)}


def currency(missing=("PMI",)):
    result = factors(0, missing)
    enough = result["data_quality"] >= 50
    result.update(TIMES, date=DAY, type="CURRENCY", currency="USD", model_version=MODEL,
                  core_status="VALID" if enough else "INSUFFICIENT DATA",
                  core_score=0 if enough else None, raw_values={"private": PRIVATE},
                  observations={k: {"_display_status": "Gesperrt: " + PRIVATE if k in missing else "Geprüft",
                                    "date": "2026-10-01", "url": PRIVATE} for k in FACTORS})
    # At the start of November only the September US annual rate was known.
    result["observations"]["Inflation"]["date"] = "2026-09-01"
    return result


def pair(direction=1, completed=True):
    label = {1: "MID BUY", 0: "NEUTRAL", -1: "MID SELL"}[direction]
    outcomes = {}
    for horizon, day in ((1, 3), (3, 5), (5, 9), (10, 16), (15, 23), (20, 30)):
        outcomes[str(horizon)] = {
            "exit_price": 101 if completed else None,
            "exit_date": f"2026-11-{day:02d}" if completed else None,
            "return_pct": 1 if completed else None,
            "directional_return_pct": direction if completed and direction else None,
            "status": {1: "CORRECT", 0: "NO_TRADE", -1: "WRONG"}[direction] if completed else None}
    return {"metadata": {**TIMES, "base_currency": "EUR", "quote_currency": "USD",
                         "date": DAY, "entry_price_date": DAY, "model_version": MODEL,
                         "pair": "EUR/USD", "snapshot_id": PAIR},
            "entry_price": 100, "pair_signal": {"signal": label, "divergence": 25 * direction,
                "base_core": 25 * direction, "quote_core": 0, "data_quality": 100, "confidence": PRIVATE},
            "base_currency_details": factors(25 * direction), "quote_currency_details": factors(0),
            "outcomes": outcomes, "outcome_status": "COMPLETED" if completed else "OPEN"}


@contextmanager
def memory_archive(records):
    """One unchanged synthetic revision for both public readers."""
    reader = mock_open(read_data=json.dumps(records))
    with (patch.object(Path, "is_symlink", return_value=False),
          patch.object(Path, "open", reader),
          patch("signal_history._revision", return_value=object()),
          patch("signal_history._legacy_checks", return_value={}),
          patch("signal_history.datetime", wraps=datetime) as clock):
        clock.now.return_value = NOW
        yield Path("synthetic.json"), reader


class PublicHistoryTests(unittest.TestCase):
    def test_partial_and_zero_are_distinct_and_projection_does_not_modify_source(self):
        for missing in (("PMI",), ("Geldpolitik", "PMI")):
            snapshot = currency(missing)
            original = copy.deepcopy(snapshot)
            rows, _, _ = public_history({CURR: snapshot}, NOW)
            self.assertEqual(len(rows), 1)
            self.assertEqual(rows[0][1]["core_score"], 0 if len(missing) == 1 else None)
            self.assertIsNone(rows[0][1]["factor_scores"]["PMI"])
            self.assertNotIn(PRIVATE, json.dumps(rows))
            self.assertEqual(original, snapshot)

    def test_collector_checks_cover_exactly_available_factors_and_keep_legacy_gaps_visible(self):
        record = currency()
        obs = record["observations"]["Inflation"]
        obs.update(needs_hourly_check=True, next_due_at="2026-12-01T10:00:00Z")
        def read():
            return public_history({CURR: record}, NOW)[0]
        self.assertEqual(read()[0][1]["hourly_without_timestamp"], ["Inflation"])
        checks = {f: TIMES["collector_completed_at"] for f in FACTORS if f != "PMI"}
        for invalid in (None, {}, {**checks, "PMI": PRIVATE}, {**checks, "GDP": PRIVATE}):
            record["factor_checked_at"] = invalid
            self.assertEqual(read(), [])
        record["factor_checked_at"] = checks
        projected = read()[0][1]
        self.assertEqual(projected["hourly_without_timestamp"], [])
        self.assertNotIn("factor_checked_at", projected)
        for field in ("Inflation", "GDP"):
            for bad in (DAY+"T18:00:00.001Z", DAY+"T17:00:01Z", DAY+"T18:00:00"):
                checks[field] = bad
                self.assertEqual(read(), [])
            checks[field] = DAY+"T17:00:01.001Z"
            self.assertEqual(len(read()), 1)
        obs["needs_hourly_check"] = False
        checks["Inflation"] = "2026-10-28T15:00:00Z"
        self.assertEqual(len(read()), 1)

    def test_legacy_inflation_proof_requires_an_exact_record_and_valid_interval(self):
        import hashlib
        from signal_history import _annotate_checks
        key = CURR.replace("USD", "GBP")
        record = currency(("Geldpolitik", "PMI"))
        record["currency"] = "GBP"
        record["observations"]["Inflation"].update(needs_hourly_check=True, value=2.1)
        fingerprint = hashlib.sha256(json.dumps(record, sort_keys=True, separators=(",", ":")).encode()).hexdigest()
        def checked(stamp):
            records = {key: record}
            rows = public_history(records, NOW)[0]
            _annotate_checks(rows, records, {fingerprint: stamp})
            return rows[0][1]
        stamp = TIMES["collector_completed_at"]
        matched = checked(stamp)
        self.assertEqual(matched["archived_inflation_check"], stamp)
        self.assertFalse(matched["hourly_without_timestamp"])
        for bad in (DAY+"T18:00:00.001Z", DAY+"T17:00:01Z", PRIVATE):
            self.assertEqual(checked(bad)["hourly_without_timestamp"], ["Inflation"])
        record["observations"]["Inflation"]["value"] = 2.2
        self.assertNotIn("archived_inflation_check", checked(stamp))
        self.assertNotIn(PRIVATE, json.dumps(checked(stamp)))

    def test_pinned_time_file_has_no_effect_when_corrupted_or_replaced(self):
        from signal_history import _legacy_checks, _CHECKS_FILE
        with tempfile.TemporaryDirectory() as folder:
            candidate = Path(folder) / "checks.json"
            self.assertEqual(_legacy_checks(candidate), {})
            candidate.write_bytes(_CHECKS_FILE.read_bytes())
            self.assertEqual(len(_legacy_checks(candidate)), 129)
            candidate.write_bytes(candidate.read_bytes().replace(b"2026-", b"2027-", 1))
            self.assertEqual(_legacy_checks(candidate), {})
            link = candidate.with_suffix(".link")
            link.symlink_to(_CHECKS_FILE)
            self.assertEqual(_legacy_checks(link), {})

    def test_available_factor_cannot_predate_its_observation_or_publication(self):
        for field, value in (("date", None), ("date", "2026-11-03"), ("date", "2026-09-31"),
                             ("date", "20261102"), ("published_at", DAY+"T18:00:00.001Z"),
                             ("checked_at", DAY+"T19:00:00+00:00"),
                             ("bls_first_observed_at", DAY+"T18:00:02Z"),
                             ("bls_embargo_ends_at", DAY+"T19:00:02+01:00"),
                             ("published_at", DAY+"T15:00:00"), ("next_due_at", TIMES["eligibility_checked_at"])):
            with self.subTest(field=field, value=value):
                record = currency()
                record["observations"]["GDP"][field] = value
                result = public_history({CURR:record}, NOW)
                self.assertEqual(result[0], [])
                self.assertEqual(result[2]["currency"], 1)

    def test_available_observation_uses_original_check_instant_and_time_zone(self):
        record = currency()
        observation = record["observations"]["GDP"]
        observation.update(checked_at=DAY+"T18:00:00Z", published_at=DAY+"T13:00:00-05:00",
                           next_due_at=DAY+"T18:00:01.000001Z")
        self.assertEqual(len(public_history({CURR:record}, NOW)[0]), 1)
        observation["checked_at"] = DAY+"T17:59:59Z"
        self.assertFalse(public_history({CURR:record}, NOW)[0])
        observation["published_at"] = None
        observation["needs_hourly_check"] = True
        for field in ("policy_verified_at", "checked_at"):
            observation[field] = DAY+"T17:00:01.000001Z"
            self.assertEqual(len(public_history({CURR:record}, NOW)[0]), 1)
            observation[field] = DAY+"T17:00:01Z"
            self.assertFalse(public_history({CURR:record}, NOW)[0])
            observation[field] = None

    def test_hourly_contract_also_checks_original_verification_without_flag(self):
        for nested in (True, False):
            record = currency()
            obs = record["observations"]["GDP"]
            obs.update(source="BEA", series_id="BEA:T10106-Q:A191RX:YoY",
                       next_due_at="2026-12-01T18:00:00Z", needs_hourly_check=False)
            checks = {f: TIMES["collector_completed_at"] for f in FACTORS if f != "PMI"}
            record["factor_checked_at"] = checks
            for t, valid in (("17:00:01.000001Z", True), ("17:00:01Z", False)):
                if nested:
                    obs["checked_at"] = DAY + "T" + t
                else:
                    checks["GDP"] = DAY + "T" + t
                self.assertEqual(bool(public_history({CURR:record}, NOW)[0]), valid)

    def test_missing_factor_keeps_no_private_date_or_expired_metadata(self):
        record = currency()
        record["observations"]["PMI"].update(date=PRIVATE, next_due_at=PRIVATE)
        rows = public_history({CURR:record}, NOW)[0]
        self.assertEqual(len(rows), 1)
        self.assertNotIn(PRIVATE, json.dumps(rows))

    @patch("signal_history.publication_hold", return_value=None)
    def test_business_days_are_a_lower_bound_between_observed_exits(self, _synthetic_clearance):
        # Nine weekdays after entry cannot represent a 10-bar outcome.
        # Moving the 5-bar observation later also moves the earliest 10-bar day.
        for horizon, day in (("10","2026-11-13"), ("5","2026-11-10"), ("15","2026-11-20")):
            record = pair()
            record["outcomes"][horizon]["exit_date"] = day
            with self.subTest(horizon=horizon):
                self.assertFalse(public_history({PAIR:record}, NOW)[1])
        # A missing bar can extend the observed interval.
        record = pair()
        record["outcomes"]["20"]["exit_date"] = "2026-12-01"
        self.assertEqual(len(public_history({PAIR:record}, NOW)[1]), 1)

    def test_bad_values_and_missing_evidence_are_isolated(self):
        for k, v in (("core_score", 23), ("core_score", False), ("core_score", float("nan")),
                     ("core_score", 10 ** 400), ("core_status", PRIVATE),
                     ("data_quality", 100), ("model_version", PRIVATE), ("missing_factors", [PRIVATE]),
                     ("eligibility_checked_at", "2026-12-13T04:30:00+00:00"),
                     ("collector_completed_at", DAY+"T18:02:00+00:00"),
                     ("collector_completed_at", DAY+"T18:00:00"), ("observations", [])):
            with self.subTest(field=k):
                rows, _, ex = public_history({CURR: {**currency(), k: v}, PRIVATE: {}}, NOW)
                self.assertFalse(rows)
                self.assertEqual((ex["unknown"], ex["currency"]), (1, 1))

    def test_malformed_and_legacy_pairs_excluded_with_reason_and_no_text_echo(self):
        invalid = {**pair(), "outcome_status": "INVALID", "outcome_error": "INVALID_ENTRY_PRICE"}
        records = {CURR: currency(), PAIR: invalid, "old": invalid, "PAIR_" + PRIVATE: None}
        result = public_history(records, NOW)
        self.assertEqual(len(result[0]), 1)
        self.assertEqual(result[1], [])
        self.assertEqual((result[2]["pair"], result[2]["invalid_entry"]), (3, 2))
        self.assertNotIn(PRIVATE, json.dumps(result))

    def test_rights_hold_blocks_even_complete_snapshot(self):
        currencies, pairs, _ = public_history({CURR: currency(missing=()), PAIR: pair()}, NOW)
        self.assertFalse(currencies or pairs)
        with patch.dict("source_contracts.PUBLIC_RIGHTS_HOLDS", {("USD", "Inflation"): "hold"}):
            currencies, pairs, _ = public_history({CURR: currency()}, NOW)
        self.assertFalse(currencies or pairs)

    @patch("signal_history.publication_hold", return_value=None)
    def test_direction_neutral_and_open_are_not_interchangeable(self, _synthetic_clearance):
        for direction, text in ((1, "+1.000%"), (-1, "-1.000%"), (0, "Kein Trade")):
            for completed in (False, True):
                snapshot = pair(direction, completed)
                _, rows, _ = public_history({PAIR: snapshot}, NOW)
                self.assertEqual(rows[0]["Rendite 5T"], text if completed or not direction else "Offen")
                self.assertNotIn(PRIVATE, json.dumps(rows))
                self.assertNotIn("entry_price", json.dumps(rows))

    @patch("signal_history.publication_hold", return_value=None)
    def test_pair_consistency_and_outcome_chronology(self, _synthetic_clearance):
        for path, replacement in ((("entry_price",), 0), (("outcome_status",), "OPEN"),
                                (("metadata", "collector_completed_at"), None),
                                (("metadata", "eligibility_checked_at"), "2026-10-02T18:00:00+00:00"),
                                (("metadata", "pair"), PRIVATE), (("pair_signal", "signal"), "STRONG BUY"),
                                (("quote_currency_details", "data_quality"), 80),
                                (("base_currency_details", "factor_scores", "GDP"), None),
                                (("outcomes", "5", "directional_return_pct"), -1),
                                (("outcomes", "10", "exit_date"), DAY),
                                (("outcomes", "20", "exit_date"), "2026-12-31")):
            with self.subTest(path=path):
                snapshot = pair()
                target = snapshot
                for field in path[:-1]:
                    target = target[field]
                target[path[-1]] = replacement
                self.assertEqual(public_history({PAIR: snapshot}, NOW)[1], [])

    def test_writer_records_shared_check_and_never_uses_unverified_context(self):
        from unittest.mock import Mock
        from test_snapshot_regressions import harness
        ns = harness()
        stored = {}
        ns.update(CURRENT_MODEL_VERSION=MODEL, load_live_signals=lambda: {},
                  save_live_signals=stored.update, get_vix_value=Mock(),
                  get_milk_price=Mock(), get_oil_price=Mock())
        ns["live_data"].load = lambda: {"completed_at": TIMES["collector_completed_at"]}
        ns["live_data"].now_utc = lambda: datetime.fromisoformat(TIMES["eligibility_checked_at"])
        self.assertTrue(ns["save_live_signal_snapshot"]("EUR/USD", "EUR", "USD", 20, -5, 25,
                                                       "MID BUY", 1.15, DAY, DAY))
        for field in TIMES:
            self.assertEqual(stored[PAIR]["metadata"][field], TIMES[field])
        self.assertEqual(stored[PAIR]["pair_signal"]["regime"], "Context nicht geprüft")
        self.assertTrue(all(v is None for v in stored[PAIR]["market_context"].values()))
        for name in ("get_oil_price", "get_milk_price", "get_vix_value"):
            ns[name].assert_not_called()
        with patch("signal_history.publication_hold", return_value=None):
            self.assertEqual(public_history(stored, NOW)[1][0]["Status"], "OPEN")

    def test_caller_mutations_do_not_modify_cached_public_history(self):
        with memory_archive({CURR: currency()}) as (path, reader):
            rows, pairs, excluded = load_public_history(path)
            rows[0][1]["factor_scores"]["PMI"] = 25
            rows[0][1]["missing_factors"].clear()
            pairs.append(pair())
            excluded["pair"] = 1
            rows, pairs, excluded = load_public_history(path)
            self.assertIsNone(rows[0][1]["factor_scores"]["PMI"])
            self.assertEqual(rows[0][1]["missing_factors"], ["PMI"])
            self.assertEqual(pairs, [])
            self.assertEqual(excluded["pair"], 0)
            self.assertEqual(reader.call_count, 1)

    def test_pair_view_filters_after_validation_and_keeps_global_exclusions(self):
        source = {CURR: currency(), PAIR: pair(), PRIVATE: {}}
        with patch("signal_history.publication_hold", return_value=None), memory_archive(source) as (path, reader):
            full = load_public_history(path)
            self.assertTrue(full[0] and full[1])
            self.assertEqual(full, load_public_history(path, pair=("EUR", "USD")))
            reverse = load_public_history(path, pair=("USD", "EUR"))
            self.assertEqual(reverse, (full[0], [], full[2]))
            self.assertEqual(load_public_history(path, pair=("GBP", "JPY")), ([], [], full[2]))
            reverse[0][0][1]["missing_factors"].clear()
            reverse[2]["pair"] = 999
            self.assertEqual(load_public_history(path), full)
            self.assertEqual(reader.call_count, 1)

    def test_pair_view_does_not_read_an_invalid_selection_or_reuse_newly_held_results(self):
        with memory_archive({PAIR: pair()}) as (path, reader):
            for codes in ("EUR/USD", ("EUR",), ("USD", "USD"), ("EUR", []),
                          ("XXX", "USD"), ("EUR", "USD", "JPY")):
                with self.assertRaises(ValueError):
                    load_public_history(path, pair=codes)
            reader.assert_not_called()
            with patch("signal_history.publication_hold", return_value=None):
                self.assertTrue(load_public_history(path, pair=("EUR", "USD"))[1])
            with patch("signal_history.publication_hold", return_value="Blocked"):
                self.assertEqual(load_public_history(path, pair=("EUR", "USD"))[1], [])
            self.assertEqual(reader.call_count, 2)

    def test_corruption_and_replacement_never_reuse_cached_rows(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            path = root / "history.json"
            original = json.dumps({CURR: currency()})
            path.write_text(original)
            self.assertTrue(load_public_history(path)[0])
            updated = root / "new.json"
            updated.write_text(original.replace("VALID", "WRONG"))
            updated.replace(path)
            self.assertFalse(load_public_history(path)[0])
            for bad in ('{"x": {}, "x": {}}', '[]', '{broken'):
                path.write_text(bad)
                with self.assertRaises(ValueError):
                    load_public_history(path)
                self.assertEqual(path.read_text(), bad)
            link = root / "link"
            link.symlink_to(path)
            with self.assertRaises(ValueError):
                load_public_history(link)

    def test_actual_download_in_tab_uses_filtered_records_and_fails_closed(self):
        from unittest.mock import MagicMock
        from test_core_regressions import load_core
        source = Path(__file__).with_name("app.py")
        tree = ast.parse(source.read_text())
        block = next(n for n in ast.walk(tree) if isinstance(n, ast.With)
                     and getattr(n.items[0].context_expr, "id", None) == "tab12")
        formatter = next(n for n in tree.body if getattr(n, "name", "") == "currency_snapshot_history_row")
        script = compile(ast.Module(body=[formatter, block], type_ignores=[]), "<tab12>", "exec")
        for broken in (True, False):
            ui = MagicMock()
            ui.tabs.return_value = [MagicMock() for _ in range(3)]
            ui.columns.return_value = [MagicMock() for _ in range(3)]
            render_table = MagicMock()
            with patch("signal_history.publication_hold", return_value=None):
                fixture = public_history({CURR: currency(), PAIR: pair(), PRIVATE: {}}, NOW)
            ns = {**load_core(), "st": ui, "tab12": MagicMock(), "json": json, "Path": Path,
                  "__file__": str(source), "render_table": render_table}
            with patch("signal_history.load_public_history", return_value=fixture,
                       side_effect=ValueError(PRIVATE) if broken else None):
                exec(script, ns)
            self.assertNotIn(PRIVATE, str(ui.mock_calls) + str(render_table.mock_calls))
            if broken:
                ui.download_button.assert_not_called()
                render_table.assert_not_called()
                ui.warning.assert_called_once()
            else:
                payload = json.loads(ui.download_button.call_args.kwargs["data"])
                self.assertEqual(payload["currencies"], render_table.call_args_list[0].args[1])
                self.assertEqual(payload["pairs"], render_table.call_args_list[1].args[1])
                self.assertEqual(payload["currencies"][0]["Amtlich vorläufig"], "Keine Kennzeichnung")
                row = fixture[0][0][1]
                row["provisional_factors"] = ["GDP", PRIVATE]
                shown = ns["currency_snapshot_history_row"](CURR, row)
                self.assertEqual(shown["Amtlich vorläufig"], "GDP")
                self.assertNotIn(PRIVATE, json.dumps(shown))


class YieldComparisonTests(unittest.TestCase):
    """Synthetic records exercise the same projection as the public reader."""

    def history(self, value=3.0):
        from official_yields import TREASURY_SOURCE, TREASURY_XML_URL
        item = currency()
        item["factor_checked_at"] = {f: TIMES["collector_completed_at"] for f in FACTORS if f != "PMI"}
        item["observations"]["Geldpolitik"].update(
            source=TREASURY_SOURCE, series_id="BC_2YEAR (FRED equivalent DGS2)",
            source_url=TREASURY_XML_URL + "?data=daily_treasury_yield_curve",
            date=DAY, policy_rate=6-value, yield_2y=value, needs_hourly_check=True,
            frequency="daily", unit="percent per annum")
        return item

    def points(self, records, clocks=None):
        from signal_history import _yield_points
        return _yield_points(public_history(records, NOW)[0], records, clocks or {})

    def shown(self, points, day="2026-11-09", value=3.01, code="USD", status="Verfügbar"):
        from live_data import bond_table
        row = {"Währung": code, "Faktor": "Geldpolitik", "Wert": value, "Status": status,
               "Referenzperiode": day, "Quelle": "test", "Veröffentlichungsstatus": "",
               "Erfolgreich geprüft": day + "T23:00:00Z", "Letzter Abruf": "Siehe Prüfzeit"}
        return bond_table([row], points)[0]

    def test_release_day_uses_market_date_and_cannot_be_earlier_than_the_observation(self):
        from official_yields import JAPAN_MOF_CURRENT_URL
        for code, release, expected in (
                ("USD", "2026-11-01", False), ("USD", DAY, True),
                ("USD", "2026-11-03", False), ("USD", "2026-11-31", False),
                ("JPY", "2026-11-03", True), ("JPY", "2026-11-04", False)):
            item = self.history()
            item["currency"] = code
            obs = item["observations"]["Geldpolitik"]
            obs["release_date_known"] = release
            if code == "JPY":
                obs.update(source="Japan MOF 2Y constant maturity", source_url=JAPAN_MOF_CURRENT_URL,
                           series_id="2Y")
            records = {CURR.replace("USD", code): item}
            with self.subTest(code=code, release=release):
                self.assertEqual(bool(self.points(records)), expected)
                self.assertEqual(bool(public_history(records, NOW)[0]), expected)

    def test_release_day_not_yet_reached_at_check_cannot_use_later_batch_time(self):
        from official_yields import JAPAN_MOF_CURRENT_URL
        item = self.history()
        item.update(currency="JPY", collector_completed_at=DAY+"T15:01:00Z",
                    eligibility_checked_at=DAY+"T15:01:02Z")
        item["factor_checked_at"] = {f: DAY+"T14:59:00Z" for f in FACTORS if f != "PMI"}
        obs = item["observations"]["Geldpolitik"]
        obs.update(source="Japan MOF 2Y constant maturity", source_url=JAPAN_MOF_CURRENT_URL,
                   series_id="2Y", release_date_known="2026-11-03")
        data = {CURR.replace("USD", "JPY"): item}
        self.assertFalse(self.points(data))
        item["factor_checked_at"]["Geldpolitik"] = DAY+"T15:00:00Z"
        self.assertTrue(self.points(data))

    def test_exact_week_and_real_zero_without_exposing_other_record_fields(self):
        points = self.points({CURR: self.history()})
        shown = self.shown(points)
        self.assertEqual(shown["Veränderung 1W (2Y)"], "+1 BP")
        self.assertEqual(shown["Vergleichstag 1W"], DAY)
        self.assertEqual(shown["Veränderung 1M (2Y)"], "N/A")
        self.assertEqual(self.shown(points, value=3)["Veränderung 1W (2Y)"], "0 BP")
        self.assertNotIn(PRIVATE, repr((points, shown)))
        self.assertNotIn("yield_2y", json.dumps(public_history({CURR: self.history()}, NOW)))

    def estimate(self, code):
        from official_macro import BEA_GDP_WORKBOOK, EUROSTAT_BASE
        from pair_comparison import CONTRACTS, _GDP_BASIS
        item = self.history()
        item["currency"] = code
        factor = "Inflation" if code == "EUR" else "GDP"
        stamp = TIMES["collector_completed_at"]
        obs = item["observations"][factor]
        source, series = CONTRACTS[code, factor]
        obs.update(source=source, series_id=series, checked_at=stamp, needs_hourly_check=True,
                   is_estimate=True, _display_status="Amtlich vorläufig")
        if code == "EUR":
            obs.update(date="2026-10-31", reference_period="2026-10", value=2., frequency="monthly",
                       unit="annual percent change", seasonal_adjustment="NSA", provider_status="e",
                       source_url=EUROSTAT_BASE + "prc_hicp_minr")
        else:
            unit, adjustment, transform = _GDP_BASIS[code]
            obs.update(date="2026-09-30", reference_period="2026-Q3", value=1.5, frequency="quarterly",
                       unit=unit, seasonal_adjustment=adjustment, transformation=transform)
            if code == "USD":
                obs.update(source_url=BEA_GDP_WORKBOOK, published_at=DAY + "T14:00:00Z",
                           publication_basis="https://www.bea.gov/news/2026/gdp-advance-estimate")
            else:
                obs.update(source_url="https://www.esri.cao.go.jp/jp/sna/data/data_list/sokuhou/"
                           "files/2026/qe263_1/tables/gaku-jk2631.csv",
                           provider_status="p", release_date_known=DAY, release_stage="1st")
        return CURR.replace("USD", code), item, factor

    def test_signed_off_estimates_preserve_only_a_label_and_separately_checked_yield(self):
        for code in ("USD", "JPY", "EUR"):
            key, item, factor = self.estimate(code)
            original = copy.deepcopy(item)
            rows, _, excluded = public_history({key: item}, NOW)
            self.assertEqual(excluded["currency"], 0, code)
            self.assertEqual(rows[0][1]["provisional_factors"], [factor])
            self.assertNotIn(PRIVATE, json.dumps(rows))
            self.assertNotIn("source_url", json.dumps(rows))
            self.assertEqual(item, original)
            if code == "USD":
                self.assertEqual(self.shown(self.points({key: item}))["Veränderung 1W (2Y)"], "+1 BP")
                item["observations"]["Geldpolitik"]["yield_2y"] = 4.
                self.assertEqual(self.points({key: item}), {})
            else:
                # The USD Treasury fixture may not become a JPY or EUR yield.
                self.assertEqual(self.points({key: item}), {})

    def test_estimate_marker_needs_independent_instrument_score_and_clock_evidence(self):
        for code, specific in (("USD", [("published_at", None), ("publication_basis", PRIVATE)]),
                               ("EUR", [("provider_status", "r"), ("provider_status", "unknown")]),
                               ("JPY", [("provider_status", "r"), ("release_date_known", "2026-12-01")])):
            key, item, factor = self.estimate(code)
            for field, value in specific + [("source", PRIVATE), ("source_url", PRIVATE),
                    ("series_id", PRIVATE), ("value", 5.), ("reference_period", "2026-Q2"),
                    ("_display_status", "Geprüft"), ("_display_status", "Amtlich vorläufig " + PRIVATE),
                    ("_display_status", "Amtlich vorläufig · letzter Abruf fehlgeschlagen"),
                    ("checked_at", None), ("checked_at", DAY + "T17:59:01Z"),
                    ("checked_at", DAY + "T18:01:00Z")]:
                with self.subTest(code=code, field=field):
                    broken = copy.deepcopy(item)
                    broken["observations"][factor][field] = value
                    self.assertEqual(public_history({key: broken}, NOW)[0], [])
                    self.assertFalse(self.points({key: broken}))
            del item["factor_checked_at"]
            self.assertEqual(public_history({key: item}, NOW)[0], [])
            item["observations"][factor]["_display_status"] = "Geprüft"
            legacy = public_history({key: item}, NOW)[0]
            self.assertEqual(legacy[0][1]["provisional_factors"], [factor])
            self.assertFalse(self.points({key: item}))

    def test_archived_yield_age_is_checked_at_capture_not_today(self):
        row = self.history()
        obs = row["observations"]["Geldpolitik"]
        obs["date"] = "2026-10-19"
        self.assertTrue(self.points({CURR: row}))
        obs["date"] = "2026-10-16"
        self.assertFalse(self.points({CURR: row}))

    def test_no_nearby_date_other_currency_or_expired_live_value(self):
        points = self.points({CURR: self.history()})
        for row in (self.shown(points, day="2026-11-10"), self.shown(points, code="EUR"),
                    self.shown(points, status="Gesperrt"), self.shown(points, value=None)):
            self.assertEqual(row["Veränderung 1W (2Y)"], "N/A")
            self.assertEqual(row["Vergleichstag 1W"], "—")

    def test_calendar_month_short_february_and_fractional_basis_points(self):
        from datetime import date
        stamp = datetime(2024, 2, 29, 23, tzinfo=timezone.utc)
        points = {("JPY", date(2024, 2, 29)): (1.202, stamp)}
        row = self.shown(points, "2024-03-29", 1.163, "JPY")
        self.assertEqual(row["Veränderung 1M (2Y)"], "-3,9 BP")
        row = self.shown({("USD", date(2023, 2, 28)): (3., stamp.replace(year=2023, day=28))},
                         "2023-03-31")
        self.assertEqual(row["Vergleichstag 1M"], "2023-02-28")
        self.assertEqual(row["Veränderung 1M (2Y)"], "+1 BP")

    def test_later_archive_capture_cannot_fill_an_earlier_comparison(self):
        from datetime import date
        points = {("USD", date.fromisoformat(DAY)): (3., NOW)}
        self.assertEqual(self.shown(points)["Veränderung 1W (2Y)"], "N/A")

    def test_unverified_instrument_estimate_score_or_clock_cannot_supply_yield(self):
        for field, value in (("unit", "points"), ("source_url", PRIVATE), ("series_id", "10Y"),
                             ("frequency", "weekly"), ("is_estimate", True),
                             ("yield_2y", True), ("yield_2y", 4), ("date", "2026-11-01")):
            item = self.history()
            item["observations"]["Geldpolitik"][field] = value
            self.assertEqual(self.points({CURR: item}), {}, field)
        item = self.history()
        item["factor_checked_at"]["Geldpolitik"] = DAY + "T17:00:01Z"
        self.assertFalse(self.points({CURR: item}))

    def test_legacy_proof_is_bound_to_entire_record_and_hourly_cutoff(self):
        import hashlib
        item = self.history()
        del item["factor_checked_at"]
        self.assertFalse(self.points({CURR: item}))
        fingerprint = hashlib.sha256(json.dumps(item, sort_keys=True, separators=(",", ":")).encode()).hexdigest()
        valid = {fingerprint: TIMES["collector_completed_at"]}
        self.assertTrue(self.points({CURR: item}, valid))
        self.assertFalse(self.points({CURR: item}, {fingerprint: DAY+"T17:00:01Z"}))
        item["observations"]["Geldpolitik"].update(policy_rate=4., yield_2y=2.)
        self.assertFalse(self.points({CURR: item}, valid))

    def test_duplicate_observation_conflict_survives_repetition(self):
        records = {CURR: self.history()}
        for when, rate in (("2026-11-03", 2.), ("2026-11-04", 3.)):
            item = self.history(rate)
            stamp = when + "T18:00:00Z"
            item.update(date=when, collector_completed_at=stamp, eligibility_checked_at=stamp)
            item["factor_checked_at"] = dict.fromkeys(item["factor_checked_at"], stamp)
            records[CURR.replace(DAY, when)] = item
        self.assertEqual(self.points(records), {})

    def test_same_archive_revision_rechecks_rights_for_both_sides_and_yields(self):
        from signal_history import load_yield_points
        item = self.history()
        item.update(missing_factors=[], data_quality=100, core_score=5)
        item["factor_scores"]["PMI"] = 25
        item["observations"]["PMI"] = {"date": "2026-10-01", "_display_status": "Geprüft"}
        item["factor_checked_at"]["PMI"] = TIMES["collector_completed_at"]
        with memory_archive({CURR: item, PAIR: pair()}) as (path, reader):
            with patch("signal_history.publication_hold", return_value=None):
                rows, pairs, _ = load_public_history(path)
                self.assertEqual((len(rows), len(pairs)), (1, 1))
                self.assertTrue(load_yield_points(path))
                self.assertEqual(reader.call_count, 1)
            # The only currency row is USD. A new EUR hold must still revoke the pair.
            with patch("signal_history.publication_hold",
                       side_effect=lambda code, factor: (code, factor) == ("EUR", "PMI")):
                rows, pairs, _ = load_public_history(path)
                self.assertEqual((len(rows), len(pairs)), (1, 0))
                self.assertTrue(load_yield_points(path))
                self.assertEqual(reader.call_count, 2)
            self.assertFalse(load_yield_points(path))
            self.assertEqual(load_public_history(path)[:2], ([], []))
            self.assertEqual(reader.call_count, 3)

    def test_reader_keeps_yields_out_of_public_export_and_invalidates_changed_archive(self):
        from signal_history import load_yield_points
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "data.json"
            path.write_text(json.dumps({CURR: self.history()}))
            data = load_yield_points(path)
            self.assertTrue(data)
            data.clear()
            self.assertTrue(load_yield_points(path))
            self.assertNotIn("yield_2y", json.dumps(load_public_history(path)))
            path.write_text("{}")
            self.assertFalse(load_yield_points(path))
            path.write_text('{"same": {}, "same": {}}')
            with self.assertRaises(ValueError):
                load_yield_points(path)

    def test_signed_changes_sort_numerically_and_csv_only_accepts_literal_units(self):
        import pandas as pd
        from dashboard_ui import table_view, table_csv
        frame = pd.DataFrame({"Wert": ["+3,9 BP", "-9 BP", "N/A", "-12 BP"]})
        self.assertEqual(table_view(frame, sort_index=0)["Wert"].tolist(),
                         ["-12 BP", "-9 BP", "+3,9 BP", "N/A"])
        text = table_csv(frame).decode("utf-8-sig")
        self.assertIn('"+3,9 BP"', text)
        self.assertNotIn("'-9 BP", text)
        self.assertIn("'+1 BP+2", table_csv([{"Wert": "+1 BP+2"}]).decode("utf-8-sig"))

    def test_partial_module_update_keeps_base_quotes_and_stable_columns(self):
        import sys
        import textwrap
        from types import SimpleNamespace
        import live_data
        source = Path(__file__).with_name("app.py").read_text(encoding="utf-8")
        start = source.index("    bond_rows = live_data.bond_table(factor_rows)")
        end = source.index("    with tab2,", start)
        render = compile(textwrap.dedent(source[start:end]), "<bond-view>", "exec")
        rows = [{"Währung": "USD", "Faktor": "Geldpolitik", "Wert": 3.01,
                 "Status": "Verfügbar", "Referenzperiode": "2026-11-09",
                 "Quelle": "test", "Veröffentlichungsstatus": "",
                 "Erfolgreich geprüft": "2026-11-09T23:00:00Z", "Letzter Abruf": "Siehe Prüfzeit"}]

        def previous_table(rows):
            output = live_data.bond_table(rows)
            for item in output:
                item.pop("Vergleichstag 1W")
                item.pop("Vergleichstag 1M")
            return output

        points = self.points({CURR: self.history()})
        for live in (SimpleNamespace(bond_table=previous_table), live_data):
            for reader in (SimpleNamespace(), SimpleNamespace(load_yield_points=lambda path: points)):
                ns = dict(factor_rows=rows, live_data=live, Path=Path, __file__=__file__)
                with patch.dict(sys.modules, {"signal_history": reader}):
                    exec(render, ns)
                shown = ns["bond_rows"][0]
                ready = live is live_data and hasattr(reader, "load_yield_points")
                self.assertEqual(shown["2Y Rendite"], "3,01 %")
                self.assertEqual(shown["Veränderung 1W (2Y)"], "+1 BP" if ready else "N/A")
                self.assertEqual(shown["Vergleichstag 1W"], DAY if ready else "—")
                self.assertEqual(shown["Vergleichstag 1M"], "—")
