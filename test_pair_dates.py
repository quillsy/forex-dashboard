"""Offline cross-checks for two-year date, basis, provenance and policy times."""
from datetime import datetime, timezone
from decimal import Decimal
from unittest import TestCase
from unittest.mock import patch

import live_data as live
import pair_comparison as pc
from test_shared_snapshot import policy_fixture, eur_bond_fixture


class DateBasisTests(TestCase):
    def test_gap_is_symmetric_and_never_treated_as_business_days(self):
        day = "2026-12-30"
        old = "2026-12-25"
        us = pc.Reading(Decimal("2"), day, "Treasury", False)
        eu = us._replace(measure="Bundesschatzanweisung")
        jp = us._replace(measure="JGB", period=old)
        self.assertEqual(pc._yield_block("USD", "JPY", us, jp), "JPY liegt 5 Kalendertage zurück")
        self.assertEqual(pc._yield_block("JPY", "USD", jp, us), "JPY liegt 5 Kalendertage zurück")
        for a,b,x,y in (("EUR","JPY",eu,jp), ("JPY","EUR",jp,eu)):
            self.assertEqual(pc._yield_block(a,b,x,y), "JPY liegt 5 Kalendertage zurück · Andere Renditebasis")
        self.assertEqual(pc._yield_block("USD","EUR",us,eu), "Andere Renditebasis")
        self.assertFalse(pc._yield_block("USD","JPY",us,jp._replace(period=day)))
        self.assertIn("1 Kalendertag zurück",pc._yield_block("JPY","USD",jp._replace(period="2026-12-29"),us))
        self.assertIn("ungeklärt",pc._yield_block("USD","JPY",us,us))
        self.assertIn("ungeklärt",pc._yield_block("USD","GBP",us,us))
        self.assertIn("CAD",pc._yield_block("JPY","CAD",jp,None))

    def test_only_approved_same_day_basis_can_generate_a_difference(self):
        now=datetime(2026,12,30,18,tzinfo=timezone.utc)
        d={"model_version":live.MODEL, "status":"PARTIAL", "eligible_factors":3,
           "last_attempt_at":now.isoformat(), "completed_at":now.isoformat(),
           "currencies":{c:{} for c in live.CURRENCIES}}
        a=pc.Reading(Decimal("3.02"), "2026-12-29","Treasury",False)
        b=pc.Reading(Decimal("1.219"), "2026-12-29","JGB",False)
        for other, expected in ((b, Decimal("1.801")), (None,None),
                                (b._replace(period="2026-12-28"),None),
                                (b._replace(measure="unknown"),None)):
            with patch.object(pc,"_reading",side_effect=lambda c,*_: a if c=="USD" else other):
                self.assertEqual(pc.comparison(d,"USD","JPY",now)[1][-1][3],expected)
                self.assertEqual(pc.comparison(d,"JPY","USD",now)[1][-1][3],-expected if expected else None)
        for key in ("completed_at","last_attempt_at"):
            self.assertEqual(pc.comparison({**d,key:d[key].replace("T","?")},"USD","JPY",now),(None,[]))

    def test_nested_instants_and_policy_proofs_must_be_unambiguous(self):
        now=datetime(2026,12,30,18,tzinfo=timezone.utc)
        self.assertTrue(live._policy_evidence_matches("EUR",policy_fixture(now),now,now))
        for bad in ("2026-12-30?18:00:00Z", "2026-12-30T18:00:00-00:00",
                    "2026-12-30T18:00:00+00:60", "2026-12-30T18:00:00.0000001Z"):
            for key in ("published_at","checked_at","policy_verified_at"):
                obs={**eur_bond_fixture(now),key:bad}
                self.assertFalse(live._yield_times("EUR",obs,now))
            for key in ("verified_at","verification_timestamp","last_verified_at","last_attempt_at"):
                p={**policy_fixture(now),key:bad}
                self.assertFalse(live._policy_evidence_matches("EUR",p,now,now))
            for i in range(2):
                p=policy_fixture(now)
                p["verification_evidence"][i]["retrieved_at"]=bad
                self.assertFalse(live._policy_evidence_matches("EUR",p,now,now))

    def test_policy_hour_cannot_be_extended_by_reload_or_missing_due(self):
        from datetime import timedelta
        cutoff = datetime(2026, 12, 30, 18, tzinfo=timezone.utc)
        checked = cutoff - timedelta(minutes=5)
        verified = cutoff - timedelta(hours=1)
        obs = dict(eur_bond_fixture(checked), series_id="BBSSY.D.REN.EUR.A610.000000WT0202.A",
                   policy_verified_at=verified.isoformat())
        rec = dict(factor="Geldpolitik", score=-30., validation="VALID", checked_at=checked.isoformat(),
                   freshness="FRESH", expires_at=(checked + timedelta(days=1)).isoformat(), observation=obs)
        batch = {"completed_at": checked.isoformat(), "currencies": {"EUR": {"Geldpolitik": rec}}}
        before = cutoff - timedelta(microseconds=1)
        for due in (None, (cutoff + timedelta(hours=1)).isoformat()):
            rec["next_due_at"] = due
            self.assertEqual(live._source_due(rec, obs), cutoff)
            self.assertIsNotNone(pc._reading("EUR", "Geldpolitik", batch, checked, before))
            self.assertIsNone(pc._reading("EUR", "Geldpolitik", batch, checked, cutoff))
            self.assertFalse(live.eligible(rec, cutoff, "Geldpolitik", "EUR", batch=batch)[0])
        rec["published_at"] = (checked + timedelta(minutes=1)).isoformat()
        self.assertIsNone(pc._reading("EUR", "Geldpolitik", batch, checked, before))
        self.assertFalse(live.eligible(rec, before, "Geldpolitik", "EUR", batch=batch)[0])

    def test_invalid_proof_expiry_is_never_an_official_confirmation(self):
        now = datetime(2026, 12, 30, 18, tzinfo=timezone.utc)
        for suffix in ("-00:00", "+00:60", "+14:01", ""):
            proof = policy_fixture(now)
            proof["verification_evidence"][0]["valid_until"] = "2026-12-31T12:00:00" + suffix
            self.assertFalse(live._policy_evidence_matches("EUR", proof, now, now))

    def test_collector_does_not_normalise_policy_proof_times(self):
        from datetime import timedelta
        from test_policy_regressions import PolicyRegressions, NOW, load_policy
        fixture = PolicyRegressions()
        fixture.p = load_policy()
        usable = fixture.p["policy_rate_is_usable"]
        self.assertTrue(usable(fixture.valid()))
        for value in (NOW.isoformat().replace("+00:00", "-00:00"),
                      NOW.isoformat().replace("+00:00", "+00:60"),
                      (NOW + timedelta(microseconds=1)).isoformat()):
            item = fixture.valid()
            item["verification_evidence"][0]["retrieved_at"] = value
            self.assertFalse(usable(item))
            self.assertFalse(usable(dict(fixture.valid(), verified_at=value)))

    def test_pinned_reader_respects_attached_evidence_before_rebinding(self):
        import json
        from datetime import timedelta
        from pathlib import Path
        now = datetime(2026, 12, 30, 18, tzinfo=timezone.utc)

        def loaded(original):
            obs = dict(eur_bond_fixture(now), policy_verified_at=original)
            rec = dict(factor="Geldpolitik", score=-30., validation="VALID", checked_at=now.isoformat(),
                       freshness="FRESH", expires_at=(now + timedelta(days=1)).isoformat(), observation=obs)
            obj = {"completed_at": now.isoformat(), "currencies": {"EUR": {"Geldpolitik": rec}}}
            with patch.object(Path, "read_text", return_value=json.dumps({"EUR": policy_fixture(now)})):
                live._bound_policy_deadlines(obj, Path("."))
            return live.eligible(rec, now, "Geldpolitik", "EUR", batch=obj)[0]

        self.assertTrue(loaded(now.isoformat()))
        self.assertTrue(loaded(None))  # Earlier schemas rely on both pinned policy proofs.
        for value in ("", " ", "2026-12-30T18:00:00-00:00",
                      (now + timedelta(microseconds=1)).isoformat(),
                      (now - timedelta(hours=1)).isoformat()):
            self.assertFalse(loaded(value))
