"""Offline publication evidence for German 5Y/10Y and missing-curve messages."""
from datetime import datetime, timedelta, timezone
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch

import euro_curve as de
import fx_csv_transfer as tx
import live_data as live
import yield_panel as panel

T = datetime(2026, 12, 16, 13, 30, tzinfo=timezone.utc)
DAY = T.date().isoformat()
STEP = timedelta(microseconds=1)


class GermanCurveEvidence(TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.folder = self.root / "research_data"
        self.folder.mkdir()
        data = patch.object(de, "DATA", self.folder)
        data.start()
        self.addCleanup(data.stop)
        self.journal = self.folder / de.ATTEMPT
        self.snapshot = self.folder / de.FILE
        self.write()

    def write(self, start=T, finish=T, day=DAY):
        de.save(self.journal, {"date": day, "started_at": start.isoformat()})
        de.save(self.snapshot, {"date": day, "retrieved_at": finish.isoformat(),
            **{str(n): {"series": de.SERIES[n][0], "rate": v} for n,v in ((5,0.0),(10,-0.01))}})

    def test_exact_limit_rollback_and_zero(self):
        deadline = T + timedelta(minutes=15)
        valid = {5: 0.0, 10: -0.01}
        for finish in (T, deadline-STEP, deadline, deadline+STEP, T-STEP):
            with self.subTest(finish=finish):
                self.write(finish=finish)
                self.assertEqual(de.rates_for(DAY, deadline+STEP, live=True),
                                 valid if T <= finish < deadline else {})
        self.write(finish=T+STEP)
        self.assertFalse(de.rates_for(DAY, T, live=True))

    def test_missing_conflicting_or_corrupt_reservation_is_not_a_curve(self):
        self.journal.unlink()
        self.assertFalse(de.rates_for(DAY, T))
        for bad in (b"", b"{}", b"[]", b'{"date":null,"started_at":null}',
                    b'{"date":"2026-12-16","started_at":"2026-12-16T13:30:00-00:00"}',
                    b'{"date":"2026-12-16","date":"2026-12-16","started_at":"2026-12-16T13:30:00Z"}'):
            self.journal.write_bytes(bad)
            self.assertFalse(de.rates_for(DAY,T))
        for delta in (-1, 1):
            t = T+timedelta(days=delta)
            de.save(self.journal, {"date":t.date().isoformat(), "started_at":t.isoformat()})
            self.assertFalse(de.rates_for(DAY,T+timedelta(days=1), live=True))
        self.assertEqual(de.rates_for(DAY,t), {5:0.0,10:-0.01})

    def test_only_the_original_exception_can_cross_midnight(self):
        self.write(de._SEED_START,de._SEED_FINISH,"2026-12-15")
        self.assertTrue(de.rates_for("2026-12-15", T, live=True))
        self.write(T-timedelta(days=1),de._SEED_FINISH,"2026-12-15")
        self.assertFalse(de.rates_for("2026-12-15", T, live=True))
        self.write(de._SEED_START,de._SEED_FINISH+STEP,"2026-12-15")
        self.assertFalse(de.rates_for("2026-12-15", T, live=True))

    def test_replacing_either_file_with_identical_bytes_withdraws_only_long_tenors(self):
        row = dict(Faktor="Geldpolitik", Währung="EUR", Status="Verfügbar", Quelle=panel.DE,
                   Veröffentlichungsstatus="Geprüft", Referenzperiode=DAY, Wert=-0.02,
                   **{"Erfolgreich geprüft":T.isoformat(),"Letzter Abruf":"Siehe Prüfzeit"})
        week = T-timedelta(days=7)
        points = {("EUR",week.date()):(0.0,week)}
        obj = {"date":DAY, "yield_2y":row["Wert"], "source":panel.DE}
        record = {"observation":obj,"checked_at":T.isoformat()}
        batch = {"currencies":{"EUR":{"Geldpolitik":record}}}
        self.addCleanup(live._RENDER_INPUT.reset,live._RENDER_INPUT.set(batch))
        with patch.object(live,"eligible",return_value=(True,"")), patch.object(live,"now_utc",return_value=T):
            for file in (self.journal,self.snapshot):
                bonds = live.bond_table([row])
                curves = panel.prepare_live(bonds,[row],points=points)
                self.assertIn("EUR",curves)
                bond = bonds[0]
                self.assertEqual(bond["5Y minus 2Y"],"+2 BP")
                self.assertEqual(bond["10Y minus 5Y"],"-1 BP")
                self.assertEqual(bond["10Y minus 2Y"],"+1 BP")
                tmp = file.with_suffix(".tmp")
                tmp.write_bytes(file.read_bytes())
                tmp.replace(file)
                panel.recheck_live(bonds,curves)
                self.assertNotIn("EUR",curves)
                self.assertEqual(bond["Veränderung 1W (2Y)"],"-2 BP")
                self.assertEqual(bond["2Y Rendite"],"-0,02 %")
                for k in ("5Y Rendite","10Y Rendite","Quelle 5Y","Quelle 10Y",
                          "5Y minus 2Y","10Y minus 5Y","10Y minus 2Y"):
                    self.assertEqual(bond[k],"N/A")
                self.assertIn("aktualisieren",bond["Datenhinweis"])

    def test_transfer_pins_reservation_through_both_handoffs(self):
        self.addCleanup(tx._CORE.reset,tx._CORE.set(None))
        rows = [{"Währung":c,"Faktor":f,"Status":"Gesperrt"} for c in live.CURRENCIES for f in live.FACTORS]
        data = {"completed_at":T.isoformat(),"currencies":{c:{f:{} for f in live.FACTORS} for c in live.CURRENCIES}}
        with patch.object(tx,"__file__",str(self.root/"fx_csv_transfer.py")), patch.object(tx,"receipt",return_value="stable"):
            for key in ("fx_table_bonds","fx_table_trends","fx_table_inflation"):
                for step in (0,1,2,3):
                    tx.bind_core(data,rows,T,"stable")
                    transfer = tx.Transfer(lambda:b"kind,tag\ntest,ok\n",lambda:T,tx.core_guard(key),key=key)
                    for i,phase in enumerate(("begin","ack")):
                        if step==2*i:
                            de.save(self.journal,de.read(self.journal))
                        result = transfer.request(dict(id="a"*32,phase=phase))
                        if step==2*i+1:
                            de.save(self.journal,de.read(self.journal))
                        response = transfer.handoff(result)
                        if i==step//2 and key!="fx_table_inflation":
                            self.assertEqual(response,{"phase":"blocked"})
                            break
                        self.assertEqual(response["phase"],phase)

    def test_structural_gap_is_distinct_from_a_missing_live_check(self):
        rows=[]
        for code in live.CURRENCIES:
            hold = live.publication_hold(code,"Geldpolitik")
            reason = hold or live._YIELD_GAPS.get(code,"Aktuelle Leitzinsprüfung fehlt")
            attempt = "Abruf gesperrt" if hold else "Keine geprüfte 2J-Reihe"
            rows.append(dict(Faktor="Geldpolitik",Währung=code,Wert=None,Quelle=None,
                             Grund=reason,Status="Gesperrt",**{"Letzter Abruf":attempt}))
        bonds = live.bond_table(rows)
        self.assertFalse(panel.prepare(bonds,rows,T))
        for bond in bonds:
            code = bond["Währung"]
            self.assertEqual(bond["2Y Rendite"],"N/A")
            note=bond["Datenhinweis"]
            if code in ("USD","JPY","EUR"):
                self.assertIn("aktuelle Zinskurve",note)
                self.assertIn("Leitzinsprüfung",note)
            else:
                self.assertIn("keine 2J-Reihe",note)
                self.assertNotIn("Leitzinsprüfung",note)
                self.assertIn({"GBP":"Referenzanleihe","AUD":"Tägliche","NZD":"Abruf",
                               "CAD":"Öffentliche Nutzung","CHF":"Schlussrendite"}[code],note)

    def test_expiry_check_follows_local_receipt_reads_and_rollback_revokes_long_tenors(self):
        row = dict(Faktor="Geldpolitik", Währung="EUR", Status="Verfügbar", Quelle=panel.DE,
                   Veröffentlichungsstatus="Geprüft", Referenzperiode=DAY, Wert=-0.02,
                   **{"Erfolgreich geprüft":T.isoformat(),"Letzter Abruf":"Siehe Prüfzeit"})
        record = {"observation":{"date":DAY, "yield_2y":row["Wert"], "source":panel.DE},
                  "checked_at":T.isoformat()}
        batch = {"currencies":{"EUR":{"Geldpolitik":record}}}
        self.addCleanup(live._RENDER_INPUT.reset,live._RENDER_INPUT.set(batch))
        bonds = live.bond_table([row])
        curves = panel.prepare(bonds,[row],T)
        sequence=[]
        check = curves.check_german_files
        def recheck():
            sequence.append("local")
            return check()
        curves.check_german_files = recheck
        def clock():
            sequence.append("now")
            return T-STEP
        with patch.object(live,"eligible",return_value=(True,"")), patch.object(live,"now_utc",side_effect=clock):
            panel.recheck_live(bonds,curves)
            self.assertEqual(sequence,["local","now"])
            self.assertNotIn("EUR",curves)
            self.assertEqual(bonds[0]["10Y Rendite"],"N/A")
            self.assertEqual(bonds[0]["10Y minus 5Y"],"N/A")
            record["last_error"]="SOURCE_UNAVAILABLE"
            with patch.object(de,"rates_for") as reader:
                self.assertFalse(panel.prepare(bonds,[row],T,batch=batch))
                reader.assert_not_called()
