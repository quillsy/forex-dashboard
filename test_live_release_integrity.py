"""Offline regression cases for monthly Eurostat releases and PMI publication holds."""
import copy
import json
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import MagicMock, Mock, patch

import live_data as live
import shared_snapshot as shared
from official_hicp import parse_hicp
from official_macro import parse_eurostat_observation
from test_official_hicp import fixture as hicp_fixture
from test_official_macro import fixture as macro_fixture
from test_shared_snapshot import fixture as snapshot_fixture, policy_fixture, eur_bond_fixture
from test_table_support import render_status_for_test


# Exercise learned floors before the December calendar floors can also
# block October. The synthetic November observations are already month-end.
NOW = datetime(2026, 11, 30, 20, tzinfo=timezone.utc)
MONTHLY = ("Inflation", "Arbeitsmarkt")


def observation(factor, month="2026-11", value=0.0, now=NOW):
    """Use the original parsers against synthetic monthly responses."""
    data = hicp_fixture() if factor == "Inflation" else macro_fixture(factor)
    data["size"][-1] = 1
    data["dimension"]["time"]["category"]["index"] = {month: 0}
    data["value"] = {"0": value}
    if factor == "Inflation":
        data["status"] = {"0": "e"}
        return parse_hicp(data, now=now)
    return parse_eurostat_observation(data, factor, now=now)


def record(factor, month="2026-11", prior=None, now=NOW, **changes):
    obs = dict(observation(factor, month, now=now), **changes)
    return live.build_record(factor, 0, obs, "FRESH", now.isoformat(), prior)


def pmi_record():
    return live.build_record("PMI", 0.0, {
        "value": 50.0, "date": "2026-11-30", "unit": "index",
        "next_due_at": (NOW + timedelta(days=10)).isoformat(),
    }, "FRESH", NOW.isoformat())


class MonthlyFloorTests(unittest.TestCase):
    def test_legacy_floor_survives_failure_disk_restart_and_lagging_response(self):
        for factor in MONTHLY:
            with self.subTest(factor=factor), tempfile.TemporaryDirectory() as folder:
                prior = record(factor)
                del prior["release_frontier"]
                failed = live.build_record(factor, None, {}, None, NOW.isoformat(),
                                           previous=prior, validation="UNVERIFIED")
                self.assertEqual(failed["release_frontier"]["latest_date"], "2026-11-30")
                path = Path(folder) / "batch.json"
                live.save({"model_version": live.MODEL, "currencies": {"EUR": {factor: failed}}}, path)
                old = live.load(path)["currencies"]["EUR"][factor]
                for _ in range(2):
                    old = record(factor, "2026-10", old)
                    allowed, why = live.eligible(old, NOW, factor, "EUR")
                    self.assertFalse(allowed)
                    self.assertIn("Ältere Referenzperiode", why)
                    self.assertEqual(old["release_frontier"]["latest_date"], "2026-11-30")
                    self.assertIsNone(old["release_frontier"]["next_due_at"])
                    old = json.loads(json.dumps(old))
                revised = record(factor, prior=old, value=1.5)
                self.assertTrue(live.eligible(revised, NOW, factor, "EUR")[0])
                self.assertEqual(revised["observation"]["value"], 1.5)
                self.assertFalse(live.eligible(revised, NOW + timedelta(hours=1), factor, "EUR")[0])

    def test_qualified_successor_only_advances_a_matching_monthly_series(self):
        for factor in MONTHLY:
            before = record(factor, "2026-10")
            for changes in ({"reference_period": "2026-09"}, {"date": "2026-11-29"},
                            {"unit": "other"}, {"series_id": "other"}, {"geography": "other"},
                            {"frequency": "Q"}, {"seasonal_adjustment": "other"},
                            {"source_url": None}, {"next_due_at": (NOW + timedelta(days=7)).isoformat()}):
                with self.subTest(factor=factor, changes=changes):
                    candidate = record(factor, prior=before, **changes)
                    self.assertFalse(live.eligible(candidate, NOW, factor, "EUR")[0])
                    self.assertEqual(candidate["release_frontier"]["latest_date"], "2026-10-31")
            newer = record(factor, prior=before)
            self.assertEqual(newer["release_frontier"]["latest_date"], "2026-11-30")
            self.assertTrue(live.eligible(newer, NOW, factor, "EUR")[0])
            self.assertFalse(live.eligible(newer, NOW, factor, "GBP")[0])

    def test_legacy_incomplete_or_unverified_data_cannot_establish_a_floor(self):
        for factor in MONTHLY:
            for field, value in (("unit", None), ("source_url", None), ("geography", "DE"),
                                 ("source", "other"), ("reference_period", "2026-10")):
                with self.subTest(factor=factor, field=field):
                    prior = record(factor)
                    del prior["release_frontier"]
                    prior["observation"][field] = value
                    current = record(factor, "2026-10", prior)
                    self.assertTrue(live.eligible(current, NOW, factor, "EUR")[0])
                    self.assertEqual(current["release_frontier"]["latest_date"], "2026-10-31")

    def test_existing_hicp_deadline_is_independent_from_learned_floor(self):
        before = datetime(2026, 11, 3, 22, 59, tzinfo=timezone.utc)
        due = before + timedelta(minutes=1)
        previous = record("Inflation", "2026-09", now=before)
        self.assertEqual(previous["next_due_at"], due.isoformat())
        self.assertIsNone(previous["release_frontier"]["next_due_at"])
        self.assertTrue(live.eligible(previous, before, "Inflation", "EUR")[0])
        self.assertFalse(live.eligible(previous, due, "Inflation", "EUR")[0])
        october = record("Inflation", "2026-10", previous, now=due)
        self.assertTrue(live.eligible(october, due, "Inflation", "EUR")[0])
        self.assertTrue(october["observation"]["is_estimate"])
        self.assertIsNone(october["next_due_at"])

    def test_ui_and_scores_hide_only_the_lagging_month(self):
        latest = {f: record(f) for f in MONTHLY}
        for factor, other in (MONTHLY, MONTHLY[::-1]):
            records = dict(latest)
            records[factor] = record(factor, "2026-10", latest[factor])
            data = {"completed_at": NOW.isoformat(), "currencies": {"EUR": records}}
            view = live.details("EUR", NOW, data)
            self.assertIsNone(view[factor])
            self.assertEqual(view[other], 0.0)
            self.assertEqual(view["_completeness"], live.FACTORS[other])
            ui = MagicMock()
            with patch.object(live, "load", return_value=data), patch.object(live, "now_utc", return_value=NOW):
                render_status_for_test(ui)
            rows = {r["Faktor"]: r for r in ui.table_inputs.call_args_list[1].args[0] if r["Währung"] == "EUR"}
            self.assertIsNone(rows[factor]["Wert"])
            self.assertIn("Ältere Referenzperiode", rows[factor]["Grund"])
            self.assertEqual(rows[other]["Wert"], 0.0)

    def test_public_snapshot_counts_only_qualified_months(self):
        docs = snapshot_fixture(NOW)
        core, status = (docs[name] for name in shared.FILES[:2])
        rows = core["currencies"]["EUR"]
        rows["Inflation"] = record("Inflation", value=2.0)  # Matches the fixture's neutral score.
        rows["Arbeitsmarkt"] = record("Arbeitsmarkt", "2026-10", record("Arbeitsmarkt"))
        core.update(status="PARTIAL", eligible_factors=1)
        status["last_run_status"] = "PARTIAL"
        status["components"]["live_core"].update(status="PARTIAL", eligible_factors=1)
        self.assertEqual(shared._validate(docs, NOW), NOW)
        core["eligible_factors"] = status["components"]["live_core"]["eligible_factors"] = 2
        with self.assertRaises(shared.Invalid):
            shared._validate(docs, NOW)


class EurostatPeriodFloorTests(unittest.TestCase):
    transitions = (
        ("Inflation", "2026-10", "2026-11", datetime(2026, 11, 30, 23, tzinfo=timezone.utc)),
        ("Arbeitsmarkt", "2026-09", "2026-10", datetime(2026, 12, 1, 23, tzinfo=timezone.utc)),
        ("Inflation", "2026-11", "2026-12", datetime(2027, 1, 5, 23, tzinfo=timezone.utc)),
        ("Arbeitsmarkt", "2026-10", "2026-11", datetime(2027, 1, 6, 23, tzinfo=timezone.utc)),
    )

    def test_calendar_expires_previous_month_even_after_a_fresh_api_check(self):
        for factor, previous, minimum, due in self.transitions:
            with self.subTest(factor=factor, previous=previous):
                before = due - timedelta(microseconds=1)
                legacy = record(factor, previous, now=before)
                legacy.pop("release_frontier", None)
                self.assertTrue(live.eligible(legacy, before, factor, "EUR")[0])
                self.assertFalse(live.eligible(legacy, due, factor, "EUR")[0])
                after = due + timedelta(minutes=5)
                lag = record(factor, previous, now=after)
                allowed, why = live.eligible(lag, after, factor, "EUR")
                self.assertFalse(allowed)
                self.assertIn(minimum, why)
                self.assertNotIn("release_frontier", lag)
                self.assertFalse(live.record_not_due(lag, "EUR", factor, after))
                batch = {"completed_at": after.isoformat(), "currencies": {"EUR": {factor: lag}}}
                self.assertIsNone(live.details("EUR", after, batch)[factor])

    def test_earlier_fixed_composition_observation_keeps_its_hourly_check(self):
        for factor, previous, minimum, due in self.transitions:
            with self.subTest(factor=factor, previous=previous):
                before = due - timedelta(minutes=5)
                newer = record(factor, minimum, now=before)
                for at in (before, due, due + timedelta(minutes=1)):
                    self.assertTrue(live.eligible(newer, at, factor, "EUR")[0])
                self.assertFalse(live.eligible(newer, before + timedelta(hours=1), factor, "EUR")[0])
                self.assertIsNone(newer["published_at"])
                self.assertIsNone(newer["next_due_at"])
                self.assertIsNone(newer["release_frontier"]["next_due_at"])
                newer["observation"]["unit"] = "wrong"
                self.assertFalse(live.eligible(newer, due, factor, "EUR")[0])

    def test_no_month_change_at_full_hicp_release_or_spillover_into_other_series(self):
        from source_contracts import eurostat_period_floors
        at = datetime(2026, 12, 17, 15, tzinfo=timezone.utc)
        estimate = record("Inflation", "2026-11", now=at)
        self.assertTrue(live.eligible(estimate, at, "Inflation", "EUR")[0])
        self.assertTrue(estimate["observation"]["is_estimate"])
        self.assertEqual(eurostat_period_floors("EUR", "GDP"), ())
        self.assertEqual(eurostat_period_floors("CHF", "Inflation"), ())
        after = datetime(2027, 1, 6, 12, tzinfo=timezone.utc)
        labour = record("Arbeitsmarkt", "2026-10", now=after)
        self.assertTrue(live.eligible(labour, after, "Arbeitsmarkt", "EUR")[0])
        swiss = swiss_record(after)
        self.assertTrue(live.eligible(swiss, after, "Inflation", "CHF")[0])


def swiss_record(at, day="2026-11-30", value=2., prior=None):
    from official_hicp import BFS_HICP_TITLE, BFS_ASSET_BASE
    publication = "2026-12-03" if day == "2026-11-30" else "2026-11-03"
    obs = dict(source="BFS", series_id="BFS:HICP:CH:_T:M:RCH_A", source_title=BFS_HICP_TITLE,
               source_url=BFS_ASSET_BASE + "123/master", license="OPEN-BY",
               redistribution_status="permitted_with_attribution", is_estimate=False,
               unit="annual percent change", seasonal_adjustment="NSA", frequency="monthly",
               published_at=publication + "T07:30:00Z", checked_at=at.isoformat(),
               value=value, date=day, reference_period=day[:7])
    return live.build_record("Inflation", (value - 2.) * 50., obs, "FRESH", at.isoformat(), previous=prior)


class HeldPmiTests(unittest.TestCase):
    def test_in_memory_pmi_cannot_contribute_to_coverage_or_expose_survey_fields(self):
        row = pmi_record()
        row["observation"].update(source="survey-fixture", m_last=50.0, s_last=50.0)
        data = {"completed_at": NOW.isoformat(),
                "currencies": {c: {"PMI": row} for c in live.CURRENCIES}}
        self.assertFalse(live.eligible(row, NOW)[0])
        for currency in live.CURRENCIES:
            with self.subTest(currency=currency):
                self.assertEqual(live.eligible(row, NOW, "PMI", currency),
                                 (False, live.publication_hold(currency, "PMI")))
                details = live.details(currency, NOW, data)
                self.assertIsNone(details["PMI"])
                self.assertEqual(details["_completeness"], 0)
                self.assertEqual(details["_observations"]["PMI"], {})
        with patch.object(live, "load", return_value=data), patch.object(live, "now_utc", return_value=NOW):
            rows = live.render_status(MagicMock(), return_rows=True)
        surveys = [r for r in rows if r["Faktor"] == "PMI"]
        self.assertEqual(len(surveys), 8)
        for survey in surveys:
            self.assertEqual(survey["Status"], "Gesperrt")
            self.assertEqual(survey["Letzter Abruf"], "Abruf gesperrt")
            self.assertIsNone(survey["Wert"])
            self.assertIsNone(survey["Quelle"])
            self.assertIsNone(survey["Referenzperiode"])
            self.assertEqual(survey["Erfolgreich geprüft"], "Nicht bestätigt")
        self.assertEqual(row["observation"]["source"], "survey-fixture")

    def test_non_due_cached_pmi_is_neither_requested_retained_nor_republished(self):
        previous = pmi_record()
        self.assertFalse(live.record_not_due(previous, "EUR", "PMI", NOW))
        app = Mock(FRED_KEY=None)
        app.compute_currency_details.return_value = {"PMI": 1.0, "_observations": {"PMI": {"value": 50.0}}}
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "batch.json"
            live.save({"model_version": live.MODEL, "completed_at": NOW.isoformat(),
                       "currencies": {"EUR": {"PMI": previous}}}, path)
            self.assertIsNone(live.details("EUR", NOW, live.load(path))["PMI"])
            with patch.object(live, "CURRENCIES", ("EUR",)), patch.object(live, "now_utc", return_value=NOW):
                live.collect(app, path)
            self.assertNotIn("PMI", app.compute_currency_details.call_args.kwargs["factors_to_refresh"])
            row = json.loads(path.read_text())["currencies"]["EUR"]["PMI"]
            self.assertEqual(row["validation"], "UNVERIFIED")
            self.assertEqual(row["observation"], {})
            self.assertIsNone(row["score"])
            self.assertIn("Anbieterfreigabe", row["reason"])

    def test_unlicensed_single_value_cannot_enter_any_public_currency(self):
        for currency in live.CURRENCIES:
            with self.subTest(currency=currency):
                docs = snapshot_fixture(NOW)
                core, status = (docs[name] for name in shared.FILES[:2])
                core["currencies"][currency]["PMI"] = pmi_record()
                core.update(status="PARTIAL", eligible_factors=1)
                status["last_run_status"] = "PARTIAL"
                status["components"]["live_core"].update(status="PARTIAL", eligible_factors=1)
                with self.assertRaises(shared.Invalid):
                    shared._validate(docs, NOW)

    def test_placeholder_is_safe_only_without_survey_values(self):
        docs = snapshot_fixture(NOW)
        row = docs[shared.FILES[0]]["currencies"]["USD"]["PMI"]
        row["observation"] = {"frequency": "monthly", "value": None}
        self.assertEqual(shared._validate(docs, NOW), NOW)
        for key in ("value", "m_last", "s_last"):
            with self.subTest(key=key):
                altered = copy.deepcopy(docs)
                altered[shared.FILES[0]]["currencies"]["USD"]["PMI"]["observation"][key] = 0.0
                with self.assertRaises(shared.Invalid):
                    shared._validate(altered, NOW)


class PolicyProofTests(unittest.TestCase):
    def test_missing_yield_notes_are_fixed_in_details_cards_and_exports(self):
        from dashboard_ui import table_csv
        data = snapshot_fixture(NOW)[shared.FILES[0]]
        marker = "UntrustedQuoteLabel"
        for code in ("GBP", "CHF", "AUD", "NZD"):
            row = data["currencies"][code]["Geldpolitik"]
            row.update(reason=marker, checked_at=marker, published_at=marker,
                       observation=dict(source=marker, period_label=marker,
                       source_title=marker, provider_status=marker, reference_period=marker))
        original = copy.deepcopy(data)
        ui = MagicMock()
        with patch.object(live, "load", return_value=data), patch.object(live, "now_utc", return_value=NOW):
            rows = live.render_status(ui, return_rows=True)
        bonds = live.bond_table(rows)
        for code in ("GBP", "CHF", "AUD", "NZD"):
            detail = live.details(code, NOW, data)
            expected = detail["_blocking_reasons"]["Geldpolitik"]
            self.assertEqual(expected, live._YIELD_GAPS[code])
            self.assertNotIn(marker, str(detail))
            bond = next(b for b in bonds if b["Währung"] == code)
            self.assertEqual(bond["2Y Rendite"], "N/A")
            self.assertIn(expected, bond["Status (2Y)"])
        self.assertNotIn(marker, str(ui.mock_calls))
        self.assertNotIn(marker.encode(), table_csv(rows) + table_csv(bonds))
        self.assertEqual(data, original)
        data["currencies"]["NZD"]["Geldpolitik"]["reason"] = live._RBNZ_HOLD
        self.assertEqual(live.details("NZD", NOW, data)["_blocking_reasons"]["Geldpolitik"], live._RBNZ_HOLD)

    def test_yield_view_and_pair_keep_the_original_publication_cutoff(self):
        from pair_comparison import comparison
        from yield_panel import prepare
        late = NOW + timedelta(minutes=1)
        for bad in ({"checked_at": late.isoformat()}, {"published_at": late.isoformat()},
                    {"release_date_known": "2026-12-01"}, {"release_date_known": "2026-11-31"}):
            data = self.batch(bond=bad)
            with self.subTest(field=next(iter(bad))):
                self.assertIsNone(live.details("EUR", late, data)["Geldpolitik"])
                self.assertIsNone(comparison(data, "EUR", "JPY", late)[1][-1][1])
                with patch.object(live, "load", return_value=data), patch.object(live, "now_utc", return_value=late):
                    rows = live.render_status(MagicMock(), return_rows=True)
                reader = Mock()
                bonds = live.bond_table(rows)
                self.assertNotIn("EUR", prepare(bonds, rows, late, reader))
                reader.assert_not_called()
                self.assertEqual(next(b["2Y Rendite"] for b in bonds if b["Währung"] == "EUR"), "N/A")
        data = self.batch(bond={"release_date_known": "2026-11-30", "checked_at": NOW.isoformat()})
        self.assertIsNotNone(live.details("EUR", late, data)["Geldpolitik"])
        # At the same instant Tokyo is already on the following calendar day.
        from official_yields import JAPAN_MOF_CURRENT_URL
        jp = copy.deepcopy(data["currencies"]["EUR"]["Geldpolitik"])
        jp["observation"].update(source="Japan MOF 2Y constant maturity", source_url=JAPAN_MOF_CURRENT_URL,
                                 release_date_known="2026-12-01")
        self.assertTrue(live.eligible(jp, NOW, "Geldpolitik", "JPY")[0])
        jp["observation"]["release_date_known"] = "2026-12-02"
        self.assertFalse(live.eligible(jp, NOW, "Geldpolitik", "JPY")[0])

    def batch(self, *, bond=None, score=-30., **proof):
        docs = snapshot_fixture(NOW)
        policy = docs[".policy_rates_cache.json"]["EUR"]
        policy.update(policy_fixture(NOW - timedelta(minutes=35)), last_attempt_at=NOW.isoformat())
        policy.update(proof)
        core = docs["live_core_data.json"]
        core.update(status="PARTIAL", eligible_factors=1)
        core["currencies"]["EUR"]["Geldpolitik"] = live.build_record(
            "Geldpolitik", score, {**eur_bond_fixture(NOW), **(bond or {})}, "FRESH", NOW.isoformat())
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / ".policy_rates_cache.json"
            raw = json.dumps(docs[path.name])
            path.write_text(raw)
            live._bound_policy_deadlines(core, Path(tmp))
            self.assertEqual(raw, path.read_text())
        return core

    def test_pending_policy_conflict_blocks_core_even_with_legacy_fallback_label(self):
        for rate in (0, 2.5):
            data = self.batch(verification_status="🟡 LAST VERIFIED", candidate_rate=rate)
            row = data["currencies"]["EUR"]["Geldpolitik"]
            self.assertEqual(row["validation"], "UNVERIFIED")
            self.assertFalse(live.eligible(row, NOW, "Geldpolitik", "EUR")[0])

    def test_failed_policy_recheck_does_not_inherit_the_new_yield_clock(self):
        data = self.batch(verification_status="🟡 LAST VERIFIED", last_attempt_error="private-diagnostic")
        row = data["currencies"]["EUR"]["Geldpolitik"]
        cutoff = NOW + timedelta(minutes=25)
        self.assertEqual(row["checked_at"], NOW.isoformat())
        self.assertEqual(row["observation"]["policy_verified_at"], (NOW - timedelta(minutes=35)).isoformat())
        self.assertEqual(row["last_error"], "POLICY_RECHECK_FAILED")
        for t, valid in ((cutoff - timedelta(microseconds=1), True), (cutoff, False)):
            ui = MagicMock()
            with patch.object(live, "load", return_value=data), patch.object(live, "now_utc", return_value=t), \
                    patch.object(live, "checkout_revision", return_value={"head": None, "tracked_sources_match": None}), \
                    patch("dashboard_ui.render_csv") as export:
                rows = live.render_status(ui, return_rows=True)
            self.assertNotIn("private-diagnostic", str(rows) + str(ui.mock_calls))
            bond = next(r for r in live.bond_table(rows) if r["Währung"] == "EUR")
            self.assertIn("Leitzinsprüfung fehlgeschlagen", bond["Status (2Y)"])
            self.assertEqual(bond["2Y Rendite"], "2,20 %" if valid else "N/A")
            overview = next(c.args[1] for c in export.call_args_list if c.kwargs.get("key") == "fx_overview_export")
            value = next(r["2J-Rendite (%)"] for r in overview if r["Währung"] == "EUR")
            if valid:
                self.assertIn("30.11.2026 um 21:25:00 Uhr (Berlin)", bond["Status (2Y)"])
                self.assertIn("Leitzinsprüfung fehlgeschlagen", value)
            else:
                self.assertEqual(value, "—")

    def test_status_and_attempt_are_independent_and_earliest_deadline_wins(self):
        cutoff = NOW + timedelta(minutes=3)
        for proof in ({}, {"verification_status": "🟡 LAST VERIFIED"}, {"last_attempt_error": "private-diagnostic"}):
            evidence = policy_fixture(NOW)["verification_evidence"]
            evidence[0]["valid_until"] = cutoff.isoformat()
            data = self.batch(verification_evidence=evidence, **proof)
            row = data["currencies"]["EUR"]["Geldpolitik"]
            self.assertEqual(bool(row.get("last_error")), bool(proof))
            self.assertTrue(live.eligible(row, NOW, "Geldpolitik", "EUR")[0])
            self.assertFalse(live.eligible(row, cutoff, "Geldpolitik", "EUR")[0])

    def test_policy_requires_two_distinct_matching_official_records(self):
        a, b = policy_fixture(NOW)["verification_evidence"]
        cases = [[], [a], [a, a], [a, None]]
        for field, value in (("currency", "JPY"), ("rate", 3.), ("instrument", "wrong"),
                             ("retrieved_at", (NOW + timedelta(seconds=1)).isoformat()),
                             ("retrieved_at", (NOW - timedelta(days=8)).isoformat()),
                             ("source_url", "https://invalid.example.invalid/"),
                             ("source_url", "http://www.ecb.europa.eu/fiction"),
                             ("source_url", a["source_url"] + "#copy")):
            cases.append([a, dict(b, **{field: value})])
        for pair in cases:
            with self.subTest(evidence=pair):
                data = self.batch(verification_evidence=pair)
                self.assertIsNone(live.details("EUR", NOW, data)["Geldpolitik"])

    def test_policy_uses_effective_date_and_unambiguous_confirmation_time(self):
        for proof in ({"rate_effective_date": "2026-12-01"}, {"last_policy_decision_date": "2026-12-01"},
                      {"instrument": "wrong"}, {"verification_timestamp": NOW.isoformat()}):
            data = self.batch(**proof)
            self.assertIsNone(live.details("EUR", NOW, data)["Geldpolitik"])

    def test_policy_evidence_age_can_end_before_hourly_deadline(self):
        evidence = policy_fixture(NOW)["verification_evidence"]
        cutoff = NOW + timedelta(minutes=2)
        evidence[0]["retrieved_at"] = (cutoff - timedelta(days=7)).isoformat()
        data = self.batch(verification_evidence=evidence)
        self.assertIsNotNone(live.details("EUR", NOW, data)["Geldpolitik"])
        self.assertIsNone(live.details("EUR", cutoff, data)["Geldpolitik"])

    def test_detail_table_marks_failed_recheck_without_disclosing_internal_errors(self):
        from test_live_context_cache_boundary import load_functions
        display = load_functions()["live_core_observation_for_display"]
        batch = self.batch(last_attempt_error="private-diagnostic")
        row = display(live.details("EUR", NOW, batch), "Geldpolitik")
        self.assertIn("Leitzinsprüfung fehlgeschlagen", row["_display_status"])
        self.assertNotIn("private-diagnostic", str(row))
        expired = display(live.details("EUR", NOW + timedelta(minutes=25), batch), "Geldpolitik")
        self.assertIsNone(expired["policy_rate"])
        self.assertIsNone(expired["yield_2y"])

    def test_only_exact_daily_benchmark_links_and_periods_are_accepted(self):
        for change in ({"source_url": None}, {"source_url": "https://www.mof.go.jp/english/policy/jgbs/reference/interest_rate/jgbcme.csv"},
                       {"source": "Japan MOF 2Y constant maturity"}, {"frequency": "monthly"},
                       {"series_id": "10Y"}, {"reference_period": "2026-10-01"}):
            with self.subTest(change=change):
                data = self.batch(bond=change)
                self.assertIsNone(live.details("EUR", NOW, data)["Geldpolitik"])
        data = self.batch(bond={"reference_period": NOW.date().isoformat()})
        self.assertEqual(live.details("EUR", NOW, data)["Geldpolitik"], -30.)

    def test_monetary_score_must_match_both_inputs_and_clipping(self):
        for data in (self.batch(score=0.), self.batch(bond={"yield_2y": 2.21})):
            self.assertIsNone(live.details("EUR", NOW, data)["Geldpolitik"])
        for value, score in ((0., -100. / 1.5), (-3., -100.), (11., 100.), (4., 0.)):
            data = self.batch(bond={"yield_2y": value}, score=score)
            self.assertEqual(live.details("EUR", NOW, data)["Geldpolitik"], score)

    def test_live_yield_contracts_do_not_accept_other_countries_or_maturities(self):
        from official_yields import TREASURY_TEXTVIEW_URL, TREASURY_SOURCE, JAPAN_MOF_CURRENT_URL
        for code, source, series, url in (
                ("USD", TREASURY_SOURCE + " (TextView)", "BC_2YEAR (FRED equivalent DGS2)",
                 TREASURY_TEXTVIEW_URL + "?type=daily_treasury_yield_curve"),
                ("JPY", "Japan MOF 2Y constant maturity", None, JAPAN_MOF_CURRENT_URL)):
            observation = dict(eur_bond_fixture(NOW), source=source, series_id=series, source_url=url)
            for currency in live.CURRENCIES:
                self.assertEqual(live._verified_2y(currency, observation), currency == code)
            self.assertFalse(live._verified_2y(code, dict(observation, series_id="5Y")))

    def test_matching_rate_is_insufficient_without_verified_status(self):
        for status in ("UNAVAILABLE", "UNVERIFIED CHANGE", None, "unknown"):
            data = self.batch(verification_status=status)
            row = data["currencies"]["EUR"]["Geldpolitik"]
            self.assertFalse(live.eligible(row, NOW, "Geldpolitik", "EUR")[0])


class YieldDateTests(unittest.TestCase):
    def collect(self, path, day, currency='EUR', text=False):
        from official_yields import JAPAN_MOF_CURRENT_URL, TREASURY_SOURCE, TREASURY_TEXTVIEW_URL, TREASURY_XML_URL
        obs = dict(eur_bond_fixture(NOW), date=day)
        if currency == "USD":
            obs.update(source=TREASURY_SOURCE + (" (TextView)" if text else ""),
                       series_id="BC_2YEAR (FRED equivalent DGS2)",
                       source_url=(TREASURY_TEXTVIEW_URL + "?type=daily_treasury_yield_curve" if text else
                                   TREASURY_XML_URL + "?data=daily_treasury_yield_curve"))
        if currency == "JPY":
            obs.update(source="Japan MOF 2Y constant maturity", source_url=JAPAN_MOF_CURRENT_URL)
        app = Mock()
        app.compute_currency_details.return_value = {
            "Geldpolitik": -30. if day else None,
            "_observations": {"Geldpolitik": obs if day else {}},
            "_freshness": {"Geldpolitik": "FRESH" if day else "UNAVAILABLE"}}
        app.get_verified_policy_rate.return_value = {"verification_timestamp": NOW.isoformat()}
        with patch.object(live, "CURRENCIES", (currency,)), patch.object(live, "FACTORS", {"Geldpolitik": 35}), \
                patch.object(live, "now_utc", return_value=NOW):
            live.collect(app, path)
        return live.load(path)["currencies"][currency]["Geldpolitik"]

    def test_stored_expiry_cannot_outlive_the_observed_yield_day(self):
        for currency in ("EUR", "USD", "JPY"):
            with self.subTest(currency=currency), tempfile.TemporaryDirectory() as tmp:
                row = self.collect(Path(tmp) / "live.json", "2026-11-27", currency)
                self.assertTrue(live.eligible(row, NOW, "Geldpolitik", currency)[0])
                for day in ("2026-10-16", "2026-11-13", "2026-12-01"):
                    stale = copy.deepcopy(row)
                    stale["observation"]["date"] = day
                    self.assertFalse(live.eligible(stale, NOW, "Geldpolitik", currency)[0])
                    data = {"completed_at": NOW.isoformat(), "currencies": {currency: {"Geldpolitik": stale}}}
                    self.assertIsNone(live.details(currency, NOW, data)["Geldpolitik"])
                # Same trading day as the proof, but the cached check predates it.
                row["checked_at"] = "2026-11-26T23:59:59+00:00"
                row["observation"]["needs_hourly_check"] = False
                self.assertFalse(live.eligible(row, NOW, "Geldpolitik", currency)[0])

    def test_older_yield_cannot_replace_known_day_even_after_failed_run(self):
        for currency in ("EUR", "USD", "JPY"):
            with self.subTest(currency=currency), tempfile.TemporaryDirectory() as tmp:
                path = Path(tmp) / "live.json"
                first = self.collect(path, "2026-11-27", currency)
                self.assertEqual(first["validation"], "VALID")
                for day in ("2026-11-26", None, "2026-11-25"):
                    row = self.collect(path, day, currency, text=True)
                    self.assertIsNone(row["score"])
                    self.assertNotEqual(row["validation"], "VALID")
                    self.assertNotIn("checked_at", row)
                    self.assertEqual(row["release_frontier"]["date"], "2026-11-27")
                    self.assertFalse(live.eligible(row, NOW, "Geldpolitik", currency)[0])
                    docs = snapshot_fixture(NOW)
                    docs["live_core_data.json"]["currencies"][currency]["Geldpolitik"] = row
                    shared._validate(docs, NOW)
                for day in ("2026-11-27", "2026-11-30"):
                    row = self.collect(path, day, currency, text=True)
                    self.assertEqual(row["score"], -30.)
                    self.assertNotIn("release_frontier", row)
                self.assertIsNone(self.collect(path, "2026-11-27", currency)["score"])

    def test_failed_checks_preserve_only_validated_series_dates(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "live.json"
            self.collect(path, "2026-11-27")
            row = self.collect(path, None)
            self.assertEqual(row["release_frontier"]["latest_date"], "2026-11-27")
            for bad in (dict(source="different"), dict(series_id="5Y"), dict(next_due_at=NOW.isoformat()),
                        dict(date="2026-11-26"), dict(next_due_precision="unknown"),
                        dict(date="2026-11-28", latest_date="2026-11-28"),
                        dict(date="2026-12-01", latest_date="2026-12-01")):
                docs = snapshot_fixture(NOW)
                broken = copy.deepcopy(row)
                broken["release_frontier"].update(bad)
                docs["live_core_data.json"]["currencies"]["EUR"]["Geldpolitik"] = broken
                with self.subTest(change=bad), self.assertRaises(shared.Invalid):
                    shared._validate(docs, NOW)
            self.assertIsNone(self.collect(path, "2026-11-26")["score"])


class MacroReadingTests(unittest.TestCase):
    def records(self):
        rows = {
            "Inflation": ("v41690973", "1810000401", "annual percent change", "NSA", 0., -100.),
            "Arbeitsmarkt": ("v2062815", "1410028701", "percent of labour force", "SA", 5., 0.),
            "GDP": ("v62305752", "3610010401", "percent YoY", "SA", 3.75, 100.),
        }
        core = snapshot_fixture(NOW)["live_core_data.json"]
        for factor, (series, table, unit, adjustment, value, score) in rows.items():
            obs = dict(source="Statistics Canada", series_id=series, value=value,
                       source_url="https://www150.statcan.gc.ca/t1/tbl1/en/tv.action?pid=" + table,
                       reference_period="2026-Q3" if factor == "GDP" else "2026-09",
                       date="2026-09-30", unit=unit, frequency="quarterly" if factor == "GDP" else "monthly",
                       seasonal_adjustment=adjustment)
            if factor == "GDP":
                obs["transformation"] = "100 * (current / matching prior-year quarter - 1); same-vintage real SAAR levels"
            if factor != "Inflation":
                obs["checked_at"] = NOW.isoformat()
            core["currencies"]["CAD"][factor] = live.build_record(factor, score, obs, "FRESH", NOW.isoformat())
        return core

    def test_pinned_view_rechecks_individual_series_and_scores(self):
        with tempfile.TemporaryDirectory() as work:
            for factor in ("Inflation", "Arbeitsmarkt", "GDP"):
                for field, value in (("series_id", "unmatched"), ("source_url", None),
                                     ("reference_period", "2025-01"), ("frequency", "annual"),
                                     ("score", 22.), ("value", 1.25)):
                    data = self.records()
                    row = data["currencies"]["CAD"][factor]
                    (row if field == "score" else row["observation"])[field] = value
                    batch = live._validated_view(data, Path(work))
                    statuses = batch["currencies"]["CAD"]
                    self.assertEqual({k for k, r in statuses.items() if r["validation"] == "VALID"},
                                     {"Inflation", "Arbeitsmarkt", "GDP"} - {factor})

    def test_temporary_failure_and_zero_values_preserve_valid_individual_checks(self):
        data = self.records()
        data["currencies"]["CAD"]["Inflation"]["last_error"] = "TIMEOUT"
        with tempfile.TemporaryDirectory() as work:
            batch = live._validated_view(data, Path(work))
        for factor, expected in (("Inflation", -100.), ("Arbeitsmarkt", 0.), ("GDP", 100.)):
            record = batch["currencies"]["CAD"][factor]
            self.assertEqual(record["validation"], "VALID")
            self.assertEqual(record["score"], expected)


class InflationBatchTests(unittest.TestCase):
    # Select a common cut-off before the unavailable US October YoY.
    at = datetime(2026, 11, 9, 20, tzinfo=timezone.utc)

    def setUp(self):
        from official_bls import PINNED_DUES, _pdf_url
        from pair_comparison import CONTRACTS

        # Synthetic observations at a common cut-off, with real series metadata.
        self.docs = snapshot_fixture(self.at)
        self.core, status = (self.docs[name] for name in shared.FILES[:2])
        self.core.update(status="PARTIAL", eligible_factors=8)
        status["last_run_status"] = "PARTIAL"
        status["components"]["live_core"].update(status="PARTIAL", eligible_factors=8)
        rows = self.core["currencies"]
        rows["EUR"]["Inflation"] = record("Inflation", "2026-10", value=2.0, now=self.at)
        urls = {
            "USD": "https://fred.stlouisfed.org/series/CPIAUCNS",
            "GBP": "https://www.ons.gov.uk/economy/inflationandpriceindices/timeseries/d7g7/mm23/data",
            "JPY": "https://www.e-stat.go.jp/en/stat-search/database?layout=dataset&statdisp_id=0004052037",
            "CHF": "https://dam-api.bfs.admin.ch/hub/api/dam/assets/36835032/master",
            "CAD": "https://www150.statcan.gc.ca/t1/tbl1/en/tv.action?pid=1810000401",
            "AUD": "https://data.api.abs.gov.au/rest/data/CPI/3.10001.10.50.M",
            "NZD": "https://www.stats.govt.nz/information-releases/consumers-price-index-september-2026-quarter/",
        }
        for code, url in urls.items():
            source, series = CONTRACTS[code, "Inflation"]
            obs = dict(source=source, series_id=series, source_url=url, value=2., unit="annual percent change",
                       seasonal_adjustment="NSA", date="2026-10-31", reference_period="2026-10", frequency="monthly")
            if code == "AUD":
                obs.update(date="2026-10-01", unit="percent_yoy", seasonal_adjustment="unadjusted")
            if code == "CHF":
                obs = swiss_record(self.at, "2026-10-31")["observation"]
            if code == "NZD":
                obs.update(date="2026-09-30", reference_period="2026-Q3", frequency="quarterly")
            if code == "GBP":
                obs.update(date="2026-09-30", reference_period="2026-09", release_date_known="2026-10-21")
            if code == "USD":
                due = PINNED_DUES["Inflation"]
                obs.update(date="2026-09-01", reference_period="2026-09", published_at=due["2026-09"],
                           next_due_at=due["2026-10"], bls_release_period="2026-09",
                           bls_release_url=_pdf_url("Inflation", live.timestamp(due["2026-09"])))
            if code in ("AUD", "CHF", "JPY"):
                obs["checked_at"] = self.at.isoformat()
            rows[code]["Inflation"] = live.build_record("Inflation", 0., obs, "FRESH", self.at.isoformat())

    def test_completed_batches_require_original_series_and_recomputed_score(self):
        self.assertEqual(shared._validate(self.docs, self.at), self.at)
        for code in live.CURRENCIES:
            self.assertEqual(live.details(code, self.at, self.core)["Inflation"], 0.)
            for field, value in (("score", 101), ("score", -1), ("unit", "index"), ("source", "different"),
                                 ("series_id", "wrong"), ("source_url", None), ("value", 1.5)):
                with self.subTest(code=code, field=field, mutation=value):
                    docs = copy.deepcopy(self.docs)
                    batch = docs[shared.FILES[0]]
                    row = batch["currencies"][code]["Inflation"]
                    (row if field == "score" else row["observation"])[field] = value
                    self.assertFalse(live.eligible(row, self.at, "Inflation", code, batch=batch)[0])
                    result = live.details(code, self.at, batch)
                    self.assertIsNone(result["Inflation"])
                    self.assertEqual(result["_completeness"], 0)
                    with self.assertRaises(shared.Invalid):
                        shared._validate(docs, self.at)
                    self.assertEqual(row["validation"], "VALID")  # Read-only checks.

    def test_missing_header_cannot_bypass_direct_batch_check(self):
        row = self.core["currencies"]["USD"]["Inflation"]
        row["score"] = -1
        batch = {key: self.core[key] for key in ("currencies", "completed_at")}
        self.assertIsNone(live.details("USD", self.at, batch)["Inflation"])
        self.assertEqual(live.details("EUR", self.at, batch)["Inflation"], 0.)
        with patch.object(live, "load", return_value=batch), patch.object(live, "now_utc", return_value=self.at):
            rows = live.render_status(MagicMock(), return_rows=True)
        inflation = {r["Währung"]: r["Wert"] for r in rows if r["Faktor"] == "Inflation"}
        self.assertIsNone(inflation["USD"])
        self.assertEqual(inflation["EUR"], 2.)


class CompletedReleaseTests(unittest.TestCase):
    def test_deadline_crossing_during_count_cannot_invalidate_snapshot(self):
        due = NOW + timedelta(seconds=1)
        clock = Mock(return_value=NOW)

        def response(*args, **kwargs):
            # The next clock tick reaches the boundary after counting begins.
            clock.side_effect = iter((NOW, due))
            return {"GDP": 0.0, "_freshness": {"GDP": "FRESH"},
                    "_observations": {"GDP": {"value": 0.0, "date": "2026-09-30",
                                              "next_due_at": due.isoformat()}}}

        app = Mock(FRED_KEY=None)
        app.compute_currency_details.side_effect = response
        with tempfile.TemporaryDirectory() as folder, patch.object(live, "CURRENCIES", ("CHF",)), \
             patch.object(live, "FACTORS", {"GDP": 5}), patch.object(live, "now_utc", clock):
            path = Path(folder) / "batch.json"
            summary = live.collect(app, path)
            row = live.load(path)["currencies"]["CHF"]["GDP"]
        completed = live.timestamp(summary["completed_at"])
        self.assertEqual(summary["eligible_factors"], 1)
        self.assertTrue(live.eligible(row, completed, "GDP", "CHF")[0])
        self.assertFalse(live.eligible(row, due, "GDP", "CHF")[0])

    def test_compound_eurostat_flags_remain_visible_in_source_and_overview(self):
        data = macro_fixture("Arbeitsmarkt")
        data["dimension"]["time"]["category"]["index"] = {"2026-09": 0, "2026-10": 1, "2026-11": 2}
        data["status"] = {"1": "ep"}
        obs = parse_eurostat_observation(data, "Arbeitsmarkt", now=NOW)
        row = live.build_record("Arbeitsmarkt", 0.0, obs, "FRESH", NOW.isoformat())
        batch = {"completed_at": NOW.isoformat(), "currencies": {"EUR": {"Arbeitsmarkt": row}}}
        ui = MagicMock()
        with patch.object(live, "load", return_value=batch), patch.object(live, "now_utc", return_value=NOW):
            render_status_for_test(ui)
        overview = next(r for r in ui.table_inputs.call_args_list[0].args[0] if r["Währung"] == "EUR")
        detail = next(r for r in ui.table_inputs.call_args_list[1].args[0]
                      if r["Währung"] == "EUR" and r["Faktor"] == "Arbeitsmarkt")
        self.assertIn("(vorläufig)", overview["Arbeitslosenquote (%)"])
        self.assertEqual(detail["Veröffentlichungsstatus"], "Amtlich vorläufig")
        self.assertEqual(row["observation"]["provider_status"], "ep")
        self.assertFalse(live._provisional(dict(obs, provider_status="bd")))
        self.assertFalse(live._provisional(dict(obs, provider_status="ep", source="other")))
