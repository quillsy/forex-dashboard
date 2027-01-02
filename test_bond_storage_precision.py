"""Synthetic source and storage checks for the nominal quotes shown on the dashboard."""
from datetime import datetime, timezone
import unittest

import pair_comparison

import live_data as live
import shared_snapshot as shared
from official_yields import JAPAN_MOF_CURRENT_URL, TREASURY_SOURCE, TREASURY_TEXTVIEW_URL, TREASURY_XML_URL
from test_shared_snapshot import NOW, fixture, eur_bond_fixture


def _usd():
    docs = fixture()
    core, status, policies = (docs[name] for name in shared.FILES)
    at = core["completed_at"]
    obs = dict(policy_rate=3., yield_2y=3., date="2026-01-09", unit="percent per annum",
               frequency="daily", source=TREASURY_SOURCE, series_id="BC_2YEAR (FRED equivalent DGS2)",
               source_url=TREASURY_XML_URL + "?data=daily_treasury_yield_curve",
               curve_date="2026-01-09", yield_5y=3.5, yield_10y=3.9,
               yield_5y_id="BC_5YEAR", yield_10y_id="BC_10YEAR")
    row = dict(factor="Geldpolitik", score=0., observation=obs, validation="VALID", freshness="FRESH",
               checked_at=at, last_attempt_at=at, expires_at="2026-01-20T00:00:00+00:00")
    core["currencies"]["USD"]["Geldpolitik"] = row
    core.update(status="PARTIAL", eligible_factors=1)
    status["last_run_status"] = "PARTIAL"
    status["components"]["live_core"].update(status="PARTIAL", eligible_factors=1)
    verified = "2026-01-09T00:00:00+00:00"
    policies["USD"].update(rate=3., verified_at=verified, verification_evidence=[
        dict(retrieved_at=verified, valid_until=row["expires_at"], announced_rate=4.,
             announced_effective_date="2026-01-20", deadline_basis="date-only effective day")])
    return docs, row


class NominalStorageTests(unittest.TestCase):
    def test_snapshot_and_pair_must_not_qualify_a_hidden_2y_even_with_matching_score(self):
        docs, row = _usd()
        core = docs[shared.FILES[0]]
        obs = row["observation"]
        shared._validate(docs, NOW)
        self.assertTrue(live.eligible(row, NOW, "Geldpolitik", "USD", batch=core)[0])
        self.assertIsNotNone(pair_comparison._reading("USD", "Geldpolitik", core, live.timestamp(core["completed_at"]), NOW))
        for value in (3.001, 3.00000000001):
            obs["yield_2y"] = value
            row["score"] = (value - 3.) / 3. * 50.
            self.assertTrue(live._monetary_score_matches(row))
            self.assertFalse(live.eligible(row, NOW, "Geldpolitik", "USD", batch=core)[0])
            self.assertIsNone(pair_comparison._reading("USD", "Geldpolitik", core, live.timestamp(core["completed_at"]), NOW))
            with self.assertRaises(shared.Invalid):
                shared._validate(docs, NOW)

    def test_negative_yields_true_zero_and_legacy_series_id(self):
        obs = eur_bond_fixture(datetime(2026, 1, 9, 17, tzinfo=timezone.utc))
        japan = dict(obs, source="Japan MOF 2Y constant maturity", source_url=JAPAN_MOF_CURRENT_URL)
        for code, sample, minimum in (("EUR", obs, -.01), ("JPY", japan, -.001)):
            for rate in (0., minimum, -5., 30.):
                self.assertTrue(live._supported_2y(code, dict(sample, yield_2y=rate)))
            for rate in (minimum / 10, True, "0.00", float("nan")):
                self.assertFalse(live._supported_2y(code, dict(sample, yield_2y=rate)))
        jgb = dict(japan, series_id="2Y", yield_2y=-.001, curve_date=obs["date"],
                   yield_5y=.004, yield_10y=.0001, yield_5y_id="5Y", yield_10y_id="10Y")
        self.assertEqual(live._curve_projection("JPY", jgb),
                         dict(curve_date=obs["date"], yield_5y=.004, yield_5y_id="5Y"))

    def test_bad_optional_tenor_is_removed_before_export_not_silently_rounded_on_import(self):
        for key, keep in (("yield_5y", "yield_10y"), ("yield_10y", "yield_5y")):
            docs, row = _usd()
            obs = row["observation"]
            obs[key] = .001
            with self.assertRaises(shared.Invalid):
                shared._validate(docs, NOW)
            row["observation"] = public = live.public_observation(obs)
            self.assertNotIn(key, public)
            self.assertNotIn(key + "_id", public)
            self.assertEqual(public[keep], obs[keep])
            self.assertEqual(public["yield_2y"], obs["yield_2y"])
            shared._validate(docs, NOW)

    def test_invalid_fresh_2y_blocks_only_this_factor_and_preserves_known_disputes(self):
        _, old = _usd()
        obs = old["observation"]
        old["treasury_conflict"] = dict(date=obs["date"], tenors=[5])
        del obs["yield_5y"], obs["yield_5y_id"]
        incoming = dict(obs, yield_2y=3.001)
        at = NOW.isoformat()
        new = live.build_record("Geldpolitik", .001 / 3 * 50, incoming, "FRESH", at, old, currency="USD")
        self.assertEqual(new["validation"], "UNVERIFIED")
        self.assertIsNone(new["score"])
        self.assertEqual(new["observation"], {})
        new = live._protect_yield_day("USD", new, old, at)
        self.assertEqual(new["release_frontier"]["date"], obs["date"])
        new = live._protect_treasury_quotes(new, old, at, incoming)
        self.assertEqual(live._treasury_dispute(new, NOW), old["treasury_conflict"])

    def test_table_cannot_round_a_bad_tenor_or_calculate_a_spread_from_it(self):
        row = dict(Faktor="Geldpolitik", Währung="USD", Status="Verfügbar", Quelle="US Treasury",
                   Veröffentlichungsstatus="Geprüft", Referenzperiode="2026-01-09", Wert=.001,
                   **{"Letzter Abruf": "Siehe Prüfzeit", "5Y (%)": .21, "10Y (%)": .25})
        bond = live.bond_table([row])[0]
        for field in ("2Y Rendite", "5Y Rendite", "10Y Rendite", "10Y minus 2Y"):
            self.assertEqual(bond[field], "N/A")
        row.update(Wert=0., **{"10Y (%)": .001})
        bond = live.bond_table([row])[0]
        self.assertEqual(bond["2Y Rendite"], "0,00 %")
        self.assertEqual(bond["5Y Rendite"], "0,21 %")
        self.assertEqual(bond["10Y Rendite"], "N/A")
        self.assertEqual(bond["10Y minus 2Y"], "N/A")

    def test_pre_upgrade_precision_cannot_erase_an_existing_veto(self):
        _, old = _usd()
        obs = old["observation"]
        old["treasury_conflict"] = dict(date=obs["date"], tenors=[5])
        del obs["yield_5y"], obs["yield_5y_id"]
        old["score"] = .001 / 3 * 50.
        obs["yield_2y"] += .001
        self.assertFalse(live.eligible(old, NOW, "Geldpolitik", "USD")[0])
        _, new = _usd()
        updated = live._protect_treasury_quotes(new, old, NOW.isoformat(), new["observation"])
        self.assertEqual(live._treasury_dispute(updated, NOW), old["treasury_conflict"])
        self.assertNotIn("yield_5y", updated["observation"])
        _, previous_day = _usd()
        previous_day["observation"].update(date="2026-01-08", curve_date="2026-01-08")
        blocked = live._protect_yield_day("USD", previous_day, old, NOW.isoformat())
        self.assertEqual(blocked["release_frontier"]["date"], obs["date"])
        self.assertEqual(blocked["observation"], {})
        self.assertIsNone(blocked["score"])

    def test_pre_upgrade_curve_still_participates_in_cross_format_disagreement_check(self):
        _, old = _usd()
        old["observation"]["yield_5y"] += .001
        self.assertNotIn("yield_5y", live.public_observation(old["observation"]))
        _, new = _usd()
        obs = new["observation"]
        obs.update(source=TREASURY_SOURCE + " (TextView)",
                   source_url=TREASURY_TEXTVIEW_URL + "?type=daily_treasury_yield_curve")
        updated = live._protect_treasury_quotes(new, old, NOW.isoformat(), obs)
        self.assertEqual(live._treasury_dispute(updated, NOW)["tenors"], [5])
        self.assertNotIn("yield_5y", updated["observation"])
        self.assertIn("yield_10y", updated["observation"])

    def test_bad_legacy_expiry_cannot_create_a_new_date_veto(self):
        _, old = _usd()
        old["observation"]["yield_2y"] += .001
        old["score"] = .001 / 3 * 50.
        old["expires_at"] = old["checked_at"]
        _, valid = _usd()
        valid["observation"].update(date="2026-01-08", curve_date="2026-01-08")
        self.assertIs(live._protect_yield_day("USD", valid, old, NOW.isoformat()), valid)

    def test_old_off_grid_observation_still_vetoes_a_contradictory_archive_point(self):
        from test_signal_history import CURR, DAY, YieldComparisonTests

        history = YieldComparisonTests()
        for explicit_release in (False, True):
            records = {CURR: history.history()}
            self.assertTrue(history.points(records))
            for day, rate in (("2026-11-03", 3.001), ("2026-11-04", 3.)):
                item = history.history(rate)
                stamp = day + "T18:00:00Z"
                item.update(date=day, collector_completed_at=stamp, eligibility_checked_at=stamp)
                item["factor_checked_at"] = dict.fromkeys(item["factor_checked_at"], stamp)
                if explicit_release:
                    item["observations"]["Geldpolitik"]["release_date_known"] = DAY
                records[CURR.replace(DAY, day)] = item
            self.assertEqual(history.points(records), {})
