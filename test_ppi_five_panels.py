"""One offline inflation tab with all five real readers and synthetic local issues."""
import base64
import csv
from datetime import datetime, timedelta, timezone
import io
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch
from zoneinfo import ZoneInfo

import ca_ippi
import eu_ppi
import fx_csv_transfer
import ppi_international as national
import ppi_us
from research_clock import stamp
from test_ca_ippi import synthetic
from test_ppi_exports import sample

UTC = timezone.utc
BERLIN = ZoneInfo("Europe/Berlin")
PANELS = {
    # Table key, outer panel, both index names, filter selecting only the second.
    "USD": ("fx_table_us_ppi", "USA · Headline PPI und Core PPI",
            "Headline PPI", "Core PPI", "Core PPI"),
    "GBP": ("fx_table_ppi_gbp", "Großbritannien · Erzeugerpreise und Kernrate",
            "Produzentenpreise gesamt", "Kernrate", "GBBV"),
    "CHF": ("fx_table_ppi_chf", "Schweiz · Erzeugerpreise und Kernrate",
            "Produzentenpreise gesamt", "Kernrate", "9301_2"),
    "CAD": ("fx_table_ppi_cad", "Kanada · Industriepreise (IPPI)",
            "Industriepreise insgesamt", "Ohne Energie und Mineralölprodukte", "Mineralölprodukte"),
    "EUR": ("fx_table_ppi_eur", "Euroraum · Industrielle Erzeugerpreise",
            "Gesamte Industrie", "Industrie ohne Energie", "ohne Energie"),
}
SOURCES = {
    "USD": ("U.S. Bureau of Labor Statistics", ("Hinweis",)),
    "GBP": ("Office for National Statistics", ("Reihe", "Publikation", "Lizenz", "Berechnung")),
    "CHF": ("Bundesamt für Statistik", ("Reihe", "Publikation", "Lizenz", "Berechnung")),
    "CAD": ("Statistics Canada", ("Publikation", "Lizenz", "Quellenhinweis", "Einordnung")),
    "EUR": ("Eurostat", ("Reihe", "Abgrenzung", "DOI", "Datensatz", "Meldung", "Nutzungsbedingungen",
                         "Quellenhinweis", "Einordnung")),
}
SCRIPT = """import streamlit as st
from live_data import now_utc
from ppi_us import render_us_ppi
from ppi_international import render_national_ppi
with st.tabs(["Inflation"])[0]:
    now = now_utc()
    render_us_ppi(st, now)
    render_national_ppi(st, now)
"""


def _fixtures(folder, now):
    def save(name, value):
        (folder / name).write_text(json.dumps(value), encoding="utf-8")

    for code, name in national.FILES.items():
        data, _ = sample(code)
        period, start, _ = national.window(code, now)
        data.update(period=period, retrieved_at=(start.astimezone(UTC) + timedelta(hours=1)).isoformat())
        if code == "CHF":
            data["package"] = national.CH_PACKAGES[start.date().isoformat()]
        save(name, data)

    canada, journal, _ = synthetic()
    save(ca_ippi.NAME, dict(projection=canada, sha256=ca_ippi.digest(canada)))
    save(ca_ippi.JOURNAL, journal)

    # Artificial follow-up and cut-off for this test session only.
    period, released = "2026-11", eu_ppi.NEXT
    start = released + timedelta(minutes=15)
    due = datetime(2027, 2, 4, 10, tzinfo=UTC)
    responses = [dict(source=name, at=(start + timedelta(seconds=i)).isoformat(),
                      sha256=eu_ppi.digest([name, period])) for i, name in enumerate(eu_ppi.FEEDS, 1)]
    measures = [["654.3", "-8.2", "7.4"], ["543.2", "0.0", "9.1"]]
    euro = eu_ppi.projection(period, released, due, start.isoformat(), responses, measures,
                             start + timedelta(seconds=3))
    save(eu_ppi.NAME, dict(projection=euro, sha256=eu_ppi.digest(euro)))
    save(eu_ppi.JOURNAL, dict(dataset=eu_ppi.PRODUCT, period=period, published_at=released.isoformat(),
                              started_at=start.isoformat()))


def _evidence(folder, code, now):
    """Read the recorded clocks independently of the presentation and export code."""
    if code in national.FILES:
        item = json.loads((folder / national.FILES[code]).read_bytes())
        period, published, due = national.window(code, now)
        receipt = item.get("receipt")
        received = stamp(receipt["responses_at"][-1]) if receipt else None
        return period, published, received, stamp(item["retrieved_at"]), due
    name = ca_ippi.NAME if code == "CAD" else eu_ppi.NAME
    item = json.loads((folder / name).read_bytes())["projection"]
    if code == "CAD":
        period, published, due = ca_ippi.WINDOWS[item["period"]]
    else:
        period, published, due = item["period"], stamp(item["published_at"]), stamp(item["next_due_at"])
    return period, published, stamp(item["receipts"][1]["at"]), stamp(item["checked_at"]), due


class FiveProducerPricePanels(TestCase):
    def setUp(self):
        area = TemporaryDirectory()
        self.addCleanup(area.cleanup)
        self.data = Path(area.name) / "research_data"
        self.data.mkdir()
        self.now = datetime(2027, 1, 25, 16, tzinfo=UTC)
        _fixtures(self.data, self.now)

    def session(self):
        from streamlit.testing.v1 import AppTest
        for stub in (patch.object(national, "DATA", self.data),
                     patch.object(ppi_us, "__file__", str(self.data.parent / "ppi_us.py")),
                     patch("live_data.now_utc", side_effect=lambda: self.now),
                     patch("requests.sessions.Session.request", side_effect=AssertionError)):
            stub.start()
            self.addCleanup(stub.stop)
        wrapped = patch("fx_csv_transfer.render", wraps=fx_csv_transfer.render)
        self.transfers = wrapped.start()
        self.addCleanup(wrapped.stop)
        return AppTest.from_string(SCRIPT, default_timeout=20)

    def render(self, app, codes):
        self.transfers.reset_mock()
        app.run()
        self.assertFalse(app.exception)
        self.assertFalse(app.warning)
        self.assertFalse(app.get("download_button"))
        keys = [PANELS[c][0] for c in codes]
        self.assertEqual([x.key for x in app.text_input], [k + "_search" for k in keys])
        self.assertEqual([call.args[1] for call in self.transfers.call_args_list], keys)
        self.assertEqual(len(app.get("bidi_component")), len(keys))
        return {x.label: x for x in app.tabs[0].expander}

    def download(self, code, key):
        # Use the exact builder and guard attached to this Streamlit control.
        call, = [c for c in self.transfers.call_args_list if c.args[1] == key]
        _, _, build, guard = call.args
        self.assertEqual(build.__self__.currency, code)
        self.assertIs(build.__self__, guard.__self__)
        tx = fx_csv_transfer.Transfer(build, lambda: self.now, guard, key=key)
        begin = dict(id="c" * 32, phase="begin")
        offer = tx.handoff(tx.request(begin))
        self.assertEqual(offer["phase"], "begin")
        self.assertNotIn("blob", offer)
        result = tx.handoff(tx.request(dict(begin, phase="ack")))
        self.assertEqual(result["phase"], "ack")
        text = base64.b64decode(result["blob"], validate=True).decode("utf-8-sig")
        return list(csv.DictReader(io.StringIO(text)))

    def check_rows(self, section, code, *, filtered):
        key, _, headline, second, _ = PANELS[code]
        markup, = [x.value for x in section.markdown if 'class="fx-record-list"' in x.value]
        self.assertEqual(markup.count('<article class="fx-record">'), 1 if filtered else 2, code)
        self.assertEqual(headline in markup, not filtered, code)
        self.assertTrue(second in markup, code)
        notes = " ".join(x.value for x in section.caption)
        rows = self.download(code, key)
        self.assertEqual([row["Index"] for row in rows], [headline, second])
        period, published, received, checked, due = _evidence(self.data, code, self.now)
        traditional = code in national.FILES
        self.assertTrue(period in markup, code)
        if traditional:
            self.assertTrue(checked.astimezone(BERLIN).strftime("%d.%m.%Y %H:%M") in markup, code)
            self.assertTrue(due.astimezone(BERLIN).strftime("%d.%m.%Y um %H:%M") in notes, code)
            if not received:
                self.assertTrue("erste Empfang ist nicht belegt" in notes, code)
        else:
            for dt in (published, received, checked, due):
                self.assertTrue(dt.astimezone(BERLIN).strftime("%d.%m.%Y um %H:%M:%S") in notes, code)
            self.assertTrue("kein offizieller Core-PPI" in notes, code)
            self.assertTrue("0 % Gewicht" in notes, code)
        agency, fields = SOURCES[code]
        for row in rows:
            self.assertTrue(agency in row["Quelle"] and row["Monat"] == period, code)
            self.assertTrue(all(row[field] for field in fields), code)
            mom = "Zum Vormonat (saisonbereinigt)" if code == "USD" else "Zum Vormonat"
            yoy = "Zum Vorjahr (unbereinigt)" if code == "USD" else "Zum Vorjahr"
            if not filtered or row["Index"] == second:
                for column in (mom, yoy):
                    self.assertTrue(row[column] and row[column] in markup, code)
                if code == "EUR":
                    self.assertTrue(row["Indexstand"] and row["Indexstand"] in markup, code)
            self.assertEqual("Indexstand" in row, code == "EUR")
            self.assertEqual("Erster Empfang (UTC)" in row, traditional)
            self.assertEqual("Vollständige API-Antwort (UTC)" in row, not traditional)
            column = "Erster Empfang (UTC)" if traditional else "Vollständige API-Antwort (UTC)"
            self.assertTrue((stamp(row[column]) if row[column] else None) == received, code)
            for name, reference in (("Prüfzeit im Datensatz", checked), ("Auswertung", self.now),
                                    ("Stand geprüft", self.now), ("Gesperrt ab", due)):
                self.assertTrue(stamp(row[name + " (UTC)"]) == reference, code)
            if not traditional:
                self.assertTrue(stamp(row["Veröffentlichung (UTC)"]) == published, code)
            if code == "EUR":
                self.assertTrue(row["DOI"] == eu_ppi.DOI and row["Datensatz"] == eu_ppi.TABLE)
                self.assertTrue(row["Abrufdatum (UTC)"] == received.date().isoformat())
                self.assertTrue(row["Meldung"] == eu_ppi.release_url(published))

    def test_isolated_search_and_full_guarded_files(self):
        app = self.session()
        panels = self.render(app, PANELS)
        for code, (key, title, _, _, query) in PANELS.items():
            with self.subTest(code=code, filtered=False):
                self.check_rows(panels[title], code, filtered=False)
            app.text_input(key=key + "_search").set_value(query)
        panels = self.render(app, PANELS)
        for code, (_, title, _, _, _) in PANELS.items():
            with self.subTest(code=code, filtered=True):
                self.check_rows(panels[title], code, filtered=True)

        # An empty EUR search result must not remove widgets or narrow the export.
        key, title, first, second, _ = PANELS["EUR"]
        app.text_input(key=key + "_search").set_value("kein-treffer-fuer-diesen-test")
        panels = self.render(app, PANELS)
        self.assertTrue(any("Keine Einträge vorhanden." in line.value for line in panels[title].markdown))
        self.assertEqual([row["Index"] for row in self.download("EUR", key)], [first, second])
        self.check_rows(panels[PANELS["GBP"][1]], "GBP", filtered=True)

    def test_euro_expiry_with_another_search_active(self):
        app = self.session()
        self.render(app, PANELS)
        key, title, _, _, query = PANELS["CAD"]
        app.text_input(key=key + "_search").set_value(query)
        self.now = _evidence(self.data, "EUR", self.now)[-1]
        panels = self.render(app, [c for c in PANELS if c != "EUR"])
        self.assertEqual(app.text_input(key=key + "_search").value, query)
        self.check_rows(panels[title], "CAD", filtered=True)
        euro = panels[PANELS["EUR"][1]]
        self.assertTrue(any("überholt" in line.value for line in euro.caption))
        self.assertFalse(any("fx-record-list" in x.value for x in euro.markdown))
