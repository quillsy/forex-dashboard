"""Offline checks for historical comparisons and the two independent curve files."""
import os
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch

import euro_curve
import fx_csv_transfer as tx
import live_data as live
import signal_history as history
import yield_panel

UTC = timezone.utc
T = datetime(2026, 12, 16, 18, tzinfo=UTC)


class ClockTests(TestCase):
    def test_instant_and_curve_receipt(self):
        for suffix in ("T18:00:00-00:00", "?18:00:00+00:00", "T18:00:00.0000001+00:00",
                       "T18:00:00+00:60", "T18:00:00", "T18:00:00+14:01"):
            t = "2026-12-16" + suffix
            with self.subTest(suffix=suffix), self.assertRaises(ValueError):
                history._timestamp(t)
            with self.subTest(suffix=suffix), self.assertRaises(ValueError):
                euro_curve._stamp("2026-12-16", t, T)
        self.assertEqual(history._timestamp("2026-12-16T19:00:00+01:00"), T)
        self.assertEqual(euro_curve._stamp("2026-12-16", "2026-12-16T18:00:00Z", T), T)
        with self.assertRaises(ValueError):
            euro_curve._stamp("2026-12-15", "2026-12-16T00:01:00+00:00", T)

    def test_comparison_never_uses_an_invalid_receipt_or_future_market_day(self):
        day = date(2026, 12, 9)
        row = {"Währung":"USD", "Erfolgreich geprüft":T.isoformat(), "Referenzperiode":"2026-12-16"}
        def show(point, stamp=T.isoformat()):
            return live._bond_changes({**row, "Erfolgreich geprüft":stamp}, 3., {("USD",day):point})[0]
        prior = T - timedelta(days=7)
        self.assertEqual(show((3., prior)), "0 BP")
        for point in ((), (3.,), (True, prior), (float("nan"), prior), (3.125, prior),
                      (3., prior.replace(tzinfo=None)), (3., prior.replace(hour=1)),
                      (3., T + timedelta(microseconds=1)), (3., "bad")):
            with self.subTest(point_type=type(point).__name__):
                self.assertEqual(show(point), "N/A")
        for stamp in ("2026-12-16T18:00:00-00:00", "2026-12-16T01:00:00Z"):
            self.assertEqual(show((3., prior), stamp), "N/A")


class BondTransferTests(TestCase):
    def setUp(self):
        folder = TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.folder = Path(folder.name)
        (self.folder / "research_data").mkdir()
        self.paths = [self.folder / "live_signals.json"] + [
            self.folder / "research_data" / name for name in
            ("legacy_inflation_checks.json", "legacy_yield_checks.json", "de_curve.json")]
        for f in self.paths:
            f.write_bytes(b"old")
        token = tx._CORE.set(None)
        self.addCleanup(tx._CORE.reset, token)
        for obj, key, value in ((tx, "__file__", str(self.folder / "fx_csv_transfer.py")),
                                (tx, "receipt", lambda: "stable")):
            context = patch.object(obj, key, value)
            context.start()
            self.addCleanup(context.stop)
        self.rows = [{"Währung":c, "Faktor":f, "Status":"Gesperrt"} for c in live.CURRENCIES for f in live.FACTORS]
        self.data = {"completed_at": T.isoformat(), "currencies": {
            c:{f:{} for f in live.FACTORS} for c in live.CURRENCIES}}

    def bind(self, key):
        tx.bind_core(self.data, self.rows, T, "stable")
        return tx.Transfer(lambda: b"kind,value\ncurve,ok\n", lambda:T, tx.core_guard(key), key=key)

    @staticmethod
    def action(transfer, phase):
        return transfer.request(dict(id="a"*32, phase=phase))

    def test_bond_transfer_stops_at_market_midnight_even_when_eligible(self):
        midnight = T.replace(hour=15)
        before = midnight - timedelta(seconds=1)
        self.data["completed_at"] = before.isoformat()
        for row in self.rows:
            if row["Währung"] == "JPY" and row["Faktor"] == "Geldpolitik":
                row["Status"] = "Verfügbar"
        def eligible(record, now, factor, code, batch):
            return (code == "JPY" and factor == "Geldpolitik", "")
        with patch.object(live, "eligible", side_effect=eligible):
            tx.bind_core(self.data, self.rows, before, "stable")
            limits = []
            token = tx._WINDOW.set(limits)
            self.addCleanup(tx._WINDOW.reset, token)
            guard = tx.core_guard("fx_table_bonds")
            guard(before)
            self.assertIn(midnight, limits)
            with self.assertRaises(ValueError):
                guard(midnight)
            tx.core_guard("fx_table_inflation")(midnight)

    def test_unchanged_files_permit_both_phases(self):
        for key in ("fx_table_trends", "fx_table_bonds", "fx_table_inflation"):
            transfer = self.bind(key)
            for phase in ("begin","ack"):
                self.assertEqual(transfer.handoff(self.action(transfer,phase))["phase"], phase)

    def test_atomic_swap_before_each_handoff_and_request(self):
        for key in ("fx_table_trends","fx_table_bonds"):
            for f in self.paths:
                for pos in range(4):
                    with self.subTest(key=key, source=f.name, pos=pos):
                        transfer = self.bind(key)
                        def swap():
                            tmp = f.with_suffix(".tmp")
                            tmp.write_bytes(b"new")
                            os.replace(tmp,f)
                        for i,phase in enumerate(("begin","ack")):
                            if pos == 2*i:
                                swap()
                            reply = self.action(transfer,phase)
                            if pos == 2*i+1:
                                swap()
                            response = transfer.handoff(reply)
                            if i == pos//2:
                                self.assertEqual(response, {"phase":"blocked"})
                                self.assertEqual(self.action(transfer,"ack"), {"phase":"blocked"})
                                break
                            self.assertEqual(response["phase"],phase)

    def test_missing_and_new_source_and_unrelated_table(self):
        self.paths[0].unlink()
        bond = self.bind("fx_table_bonds")
        other = self.bind("fx_table_inflation")
        self.paths[0].write_bytes(b"new")
        self.assertEqual(self.action(bond, "begin"), {"phase":"blocked"})
        self.assertEqual(self.action(other, "begin")["phase"], "begin")


class Labels(TestCase):
    def setUp(self):
        self.r = dict(Faktor="Geldpolitik", Währung="USD", Status="Verfügbar", Quelle="US Treasury",
                      Veröffentlichungsstatus="Geprüft", Referenzperiode="2026-12-16", Wert=3.,
                      **{"Erfolgreich geprüft":T.isoformat(),"Letzter Abruf":"Siehe Prüfzeit",
                         "5Y (%)":3.15,"10Y (%)":3.26})

    def test_display_preserves_age_and_missing_comparison_after_recheck_failure(self):
        row = dict(self.r, Aktualität="AGING")
        bonds = live.bond_table([row])
        yield_panel.prepare(bonds, [row], T)
        for key in ("Status (2Y)", "Status (5Y)"):
            self.assertIn("Älterer Stand", bonds[0][key])
        row["Letzter Abruf"] = "Fehlgeschlagen; letzter geprüfter Wert"
        bonds = live.bond_table([row])
        yield_panel.prepare(bonds, [row], T)
        for hint in ("fehlgeschlagen", "1M offen", "1W offen"):
            self.assertIn(hint, bonds[0]["Datenhinweis"])
        self.assertEqual(bonds[0]["5Y Rendite"], "N/A")

    def test_closed_day_is_not_a_comparison_point(self):
        target = date(2026, 12, 31)
        at = datetime(2027, 1, 7, 10, tzinfo=UTC)
        row = dict(self.r, Währung="JPY", Referenzperiode="2027-01-07")
        row["Erfolgreich geprüft"] = at.isoformat()
        points = {("JPY", target): (2., at)}
        bonds = live.bond_table([row], points)
        yield_panel.prepare(bonds, [row], at, points=points)
        self.assertEqual(bonds[0]["Veränderung 1W (2Y)"], "N/A")
        self.assertIn("kein Handelstag", bonds[0]["Datenhinweis"])

    def test_utc_age_recheck_marks_visible_tenors_only_once(self):
        day = "2026-12-10"
        midnight = T.replace(hour=0)
        row = dict(self.r, Referenzperiode=day, Währung="JPY")
        row["Erfolgreich geprüft"] = (midnight - timedelta(seconds=1)).isoformat()
        bonds = live.bond_table([row])
        curves = yield_panel.prepare(bonds, [row], midnight - timedelta(seconds=1))
        rec = {"observation":{"date":day}, "freshness":"FRESH"}
        token = live._RENDER_INPUT.set({"currencies":{"JPY":{"Geldpolitik":rec}}})
        self.addCleanup(live._RENDER_INPUT.reset, token)
        with patch.object(live, "eligible", return_value=(True, "")), patch.object(live, "now_utc", return_value=midnight):
            for _ in range(2):
                yield_panel.recheck_live(bonds, curves)
        for key in ("Status (2Y)", "Status (5Y)"):
            self.assertEqual(bonds[0][key], "Geprüft · Älterer Stand")

    def test_japan_age_advances_at_local_midnight(self):
        midnight = T.replace(hour=15)
        before = midnight - timedelta(seconds=1)
        row = dict(self.r, Währung="JPY")
        row["Erfolgreich geprüft"] = before.isoformat()
        bonds = live.bond_table([row])
        curves = yield_panel.prepare(bonds, [row], before)
        self.assertEqual(bonds[0]["Alter der Rendite"], "0 Kalendertage")
        rec = {"observation":{"date":row["Referenzperiode"]}}
        token = live._RENDER_INPUT.set({"currencies":{"JPY":{"Geldpolitik":rec}}})
        self.addCleanup(live._RENDER_INPUT.reset, token)
        with patch.object(live, "eligible", return_value=(True, "")), patch.object(live, "now_utc", return_value=midnight):
            yield_panel.recheck_live(bonds, curves)
        self.assertEqual(bonds[0]["Marktdatum"], "2026-12-17")
        self.assertEqual(bonds[0]["Alter der Rendite"], "1 Kalendertag")
        self.assertIn("JPY", curves)

    def test_only_evidence_known_by_check_can_explain_archive_start(self):
        earlier = ("USD",date(2026,12,10))
        points = {earlier:(2., T), ("USD",date(2026,12,9)):(1., T+timedelta(seconds=1))}
        bonds = live.bond_table([self.r],points)
        yield_panel.prepare(bonds,[self.r], T,points=points)
        self.assertIn("erster bestätigter Archivwert am 10.12.2026",bonds[0]["Datenhinweis"])
        self.assertEqual(bonds[0]["Veränderung 1W (2Y)"],"N/A")
        yield_panel.prepare(bonds,[self.r], T,points=None)
        self.assertIn("Vergleichsarchiv nicht verfügbar",bonds[0]["Datenhinweis"])
        yield_panel.prepare(bonds,[self.r], T,points={})
        self.assertIn("kein bestätigter Archivwert",bonds[0]["Datenhinweis"])
        self.assertNotIn("10.12.2026",bonds[0]["Datenhinweis"])

    def test_market_day_and_factor_time_are_distinct(self):
        jp = dict(self.r,Währung="JPY",Quelle="Japan MOF 2Y constant maturity")
        rows = [self.r,jp]
        bonds = live.bond_table(rows)
        yield_panel.prepare(bonds,rows,T)
        self.assertEqual([x["Marktdatum"] for x in bonds],["2026-12-16","2026-12-17"])
        self.assertEqual([x["Alter der Rendite"] for x in bonds],["0 Kalendertage","1 Kalendertag"])
        self.r["Erfolgreich geprüft"] = T.isoformat().replace("+00:00","-00:00")
        self.assertNotIn("USD",yield_panel.prepare(bonds,rows,T))
        for key in ("Alter der Rendite","Marktdatum","Faktor geprüft (UTC)"):
            self.assertEqual(bonds[0][key],"—")

    def test_replaced_quote_does_not_supply_slopes_to_prior_table(self):
        bonds = live.bond_table([self.r])
        self.assertTrue(yield_panel.prepare(bonds,[self.r],T))
        self.r["Wert"] = 3.07
        self.assertFalse(yield_panel.prepare(bonds,[self.r],T))
        self.assertEqual(bonds[0]["10Y minus 2Y"],"N/A")

class PinnedCurveTests(TestCase):
    def test_invalid_table_clock_removes_base_quote_curve_and_prior_changes(self):
        from unittest.mock import Mock
        row = dict(Faktor="Geldpolitik", Währung="USD", Status="Verfügbar", Quelle="US Treasury",
                   Veröffentlichungsstatus="Geprüft", Referenzperiode="2026-12-16", Wert=3.,
                   **{"Erfolgreich geprüft": T.isoformat(), "Letzter Abruf": "Siehe Prüfzeit",
                      "5Y (%)": 3.15, "10Y (%)": 3.26})
        points = {("USD", date(2026,12,9)): (2., T-timedelta(days=7))}
        for bad in (None, "", 0, False, T.replace(tzinfo=None), T.isoformat()):
            reader = Mock()
            bonds = live.bond_table([row], points)
            self.assertIn("USD", yield_panel.prepare(bonds, [row], T, points=points))
            self.assertNotEqual(bonds[0]["Veränderung 1W (2Y)"], "N/A")
            self.assertFalse(yield_panel.prepare(bonds, [row], bad, reader))
            self.assertEqual(bonds[0]["Status (2Y)"], "Gesperrt")
            for key in ("2Y Rendite", "5Y Rendite", "10Y Rendite", "Veränderung 1W (2Y)", "10Y minus 2Y"):
                self.assertEqual(bonds[0][key], "N/A")
            reader.assert_not_called()

    def test_expiry_between_overview_and_curve(self):
        from test_shared_snapshot import eur_bond_fixture
        cutoff = T
        checked = T - timedelta(minutes=5)
        obs = dict(eur_bond_fixture(checked), series_id="BBSSY.D.REN.EUR.A610.000000WT0202.A",
                   policy_verified_at=(cutoff - timedelta(hours=1)).isoformat())
        rec = dict(factor="Geldpolitik", score=-30., validation="VALID", checked_at=checked.isoformat(),
                   freshness="FRESH", expires_at=(checked + timedelta(days=1)).isoformat(), observation=obs)
        batch = {"completed_at":checked.isoformat(), "currencies":{"EUR":{"Geldpolitik":rec}}}
        row = dict(Faktor="Geldpolitik", Währung="EUR", Status="Verfügbar", Quelle=obs["source"],
                   Veröffentlichungsstatus="Geprüft", Referenzperiode=obs["date"], Wert=obs["yield_2y"],
                   **{"Erfolgreich geprüft": checked.isoformat(), "Letzter Abruf": "Siehe Prüfzeit"})
        bonds = live.bond_table([row])
        tok = live._RENDER_INPUT.set(batch)
        self.addCleanup(live._RENDER_INPUT.reset, tok)
        with patch.object(euro_curve, "rates_for", return_value={5:2.3,10:2.5}) as reader, \
                patch.object(live, "now_utc", side_effect=[cutoff-timedelta(microseconds=1)]*2+[cutoff]*2):
            self.assertIn("EUR", yield_panel.prepare_live(bonds, [row]))
            self.assertFalse(yield_panel.prepare_live(bonds, [row]))
            reader.assert_called_once()
        self.assertEqual(bonds[0]["2Y Rendite"], "N/A")
        self.assertEqual(bonds[0]["10Y minus 2Y"], "N/A")
        self.assertIn("aktualisieren", bonds[0]["Datenhinweis"])

    def test_expiry_during_supplemental_read(self):
        from test_shared_snapshot import eur_bond_fixture
        cutoff = T
        checked = T - timedelta(minutes=5)
        obs = dict(eur_bond_fixture(checked), series_id="BBSSY.D.REN.EUR.A610.000000WT0202.A",
                   policy_verified_at=(cutoff - timedelta(hours=1)).isoformat())
        rec = dict(factor="Geldpolitik", score=-30., validation="VALID", checked_at=checked.isoformat(),
                   freshness="FRESH", expires_at=(checked + timedelta(days=1)).isoformat(), observation=obs)
        batch = {"completed_at":checked.isoformat(), "currencies":{"EUR":{"Geldpolitik":rec}}}
        row = dict(Faktor="Geldpolitik", Währung="EUR", Status="Verfügbar", Quelle=obs["source"],
                   Veröffentlichungsstatus="Geprüft", Referenzperiode=obs["date"], Wert=obs["yield_2y"],
                   **{"Erfolgreich geprüft": checked.isoformat(), "Letzter Abruf": "Siehe Prüfzeit"})
        bonds = live.bond_table([row])
        tok = live._RENDER_INPUT.set(batch)
        self.addCleanup(live._RENDER_INPUT.reset, tok)
        with patch.object(euro_curve, "rates_for", return_value={5:2.3,10:2.5}) as reader, \
                patch.object(live, "now_utc", side_effect=[cutoff-timedelta(microseconds=1),cutoff]):
            self.assertFalse(yield_panel.prepare_live(bonds, [row]))
            reader.assert_called_once()
        self.assertEqual(bonds[0]["2Y Rendite"], "N/A")
        self.assertEqual(bonds[0]["10Y minus 2Y"], "N/A")
        self.assertIn("aktualisieren", bonds[0]["Datenhinweis"])

    def test_pinned_directory_cannot_use_unbound_rows(self):
        import textwrap
        from pathlib import Path
        from unittest.mock import patch
        source = Path(__file__).with_name("app.py").read_text(encoding="utf-8")
        start = source.index("    bond_rows = live_data.bond_table(factor_rows)")
        end = source.index("    with tab2,", start)
        render = compile(textwrap.dedent(source[start:end]), "<bond-view>", "exec")
        tok = live._RENDER_DIRECTORY.set(Path("."))
        self.addCleanup(live._RENDER_DIRECTORY.reset, tok)
        tok = live._RENDER_INPUT.set(None)
        self.addCleanup(live._RENDER_INPUT.reset, tok)
        row = dict(Faktor="Geldpolitik", Währung="USD", Status="Verfügbar", Quelle="US Treasury",
                   Veröffentlichungsstatus="Geprüft", Referenzperiode="2026-12-16", Wert=3.,
                   **{"Erfolgreich geprüft": T.isoformat(), "Letzter Abruf": "Siehe Prüfzeit"})
        ns = dict(factor_rows=[row], live_data=live, Path=Path, __file__=__file__)
        with patch.object(live, "now_utc", return_value=T), patch("signal_history.load_yield_points", return_value={}):
            exec(render, ns)
        self.assertTrue(ns["pinned_bonds"])
        self.assertEqual(ns["bond_rows"][0]["2Y Rendite"], "N/A")
        self.assertFalse(ns["active_curves"])
