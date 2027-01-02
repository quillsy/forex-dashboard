"""Offline cross-view checks, including old browser state and restricted data."""
import ast
import os
import shutil
import sys
import tempfile
from pathlib import Path
import unittest
from unittest.mock import Mock, patch

import requests
from streamlit.testing.v1 import AppTest
from dashboard_ui import render_header


ROOT = Path(__file__).resolve().parent


class DashboardIntegrity(unittest.TestCase):
    def test_only_documented_inflation_values_and_vintages(self):
        import live_data as live
        def row(code, value, **kw):
            return dict({"Faktor": "Inflation", "Währung": code, "Wert": value, "Status": "Verfügbar",
                "Quelle": "test", "Referenzperiode": "2026-10", "Veröffentlichungsstatus": "",
                "Letzter Abruf": "Siehe Prüfzeit", "Grund": "fällig"}, **kw)
        data = [row("CHF", 0), row("EUR", 1.5, Veröffentlichungsstatus="Amtlich vorläufig"),
                row("NZD", -1.3, Referenzperiode="2026-Q3"),
                row("USD", 99.87, Status="Gesperrt"),
                row("CAD", 2.4, **{"Letzter Abruf":"Fehlgeschlagen; letzter geprüfter Wert"}),
                row("AUD", None), row("JPY", False), row("GBP", float("nan")),
                row("CHF", 77, Faktor="GDP")]
        rows = live.inflation_table(data)
        self.assertEqual(len(rows),8)
        self.assertEqual([r["Index"] for r in rows],["HVPI","HVPI · EA21"]+["VPI"]*6)
        self.assertEqual(rows[0]["Zum Vorjahr"],"0,00 %")
        self.assertEqual(rows[1]["Status"], "Amtlich vorläufig")
        self.assertEqual(rows[2]["Bezugszeitraum"], "2026-Q3")
        self.assertEqual(rows[2]["Zum Vorjahr"], "-1,30 %")
        self.assertNotIn("99", str(rows[3]))
        self.assertIn("fehlgeschlagen",rows[4]["Status"])
        for i in [3,5,6,7]:
            self.assertEqual(rows[i]["Zum Vorjahr"],"—")
            self.assertEqual(rows[i]["Bezugszeitraum"],"—")
            self.assertIn("Gesperrt", rows[i]["Status"])

    def test_factor_tables_hide_expired_values_keep_zero_and_show_failed_checks(self):
        import live_data as live
        from copy import deepcopy
        source = {"Währung": "JPY", "Wert": 0.0, "Status": "Verfügbar",
                  "Quelle": "test", "Referenzperiode": "2026-10", "Messzeitraum": "monthly",
                  "Aktualität": "FRESH", "Veröffentlichungsstatus": "Amtlich vorläufig",
                  "Letzter Abruf": "Fehlgeschlagen; letzter geprüfter Wert"}
        for factor, value_field, date_field in (("Arbeitsmarkt", "Arbeitslosenquote", "Referenzperiode"),
                                                ("GDP", "Reales BIP-Wachstum (YoY)", "Referenzperiode"),
                                                ("Geldpolitik", "2Y Rendite", "Beobachtungstag")):
            rows = [dict(source, Faktor=factor), dict(source, Faktor=factor, Wert=99.878,
                    Status="Gesperrt", Grund="Neue Prüfung fällig", Referenzperiode="expired-period")]
            before = deepcopy(rows)
            out = live.bond_table(rows) if factor == "Geldpolitik" else live.macro_table(rows, factor)
            status = "Status (2Y)" if factor == "Geldpolitik" else "Status"
            self.assertEqual(len(out),2)
            self.assertEqual(out[0][value_field], "0,000 %" if factor == "Geldpolitik" else "0,00 %")
            self.assertIn("vorläufig",out[0][status])
            self.assertIn("fehlgeschlagen",out[0][status])
            self.assertIn("Gesperrt · Neue Prüfung fällig",out[1][status])
            self.assertIn(out[1][value_field], ("N/A", "—"))
            self.assertEqual(out[1][date_field],"—")
            self.assertNotIn("99",str(out))
            self.assertNotIn("expired-period",str(out))
            self.assertEqual(rows,before)

    def test_japan_yield_preserves_mof_precision_without_implying_a_trend(self):
        from live_data import bond_table
        row = {"Währung":"JPY","Faktor":"Geldpolitik","Wert":1.237,"Status":"Verfügbar",
               "Referenzperiode":"2026-09-10","Quelle":"test",
               "Veröffentlichungsstatus":"","Letzter Abruf":"Siehe Prüfzeit"}
        result,other = bond_table([row,dict(row,Währung="USD",Wert=4.5)])
        self.assertEqual(result["2Y Rendite"],"1,237 %")
        self.assertEqual(other["2Y Rendite"],"4,50 %")
        self.assertEqual(result["Beobachtungstag"],"2026-09-10")
        self.assertTrue(all(result[field]=="N/A" for field in ("Trend (2Y)","10Y minus 2Y","5Y Rendite")))

    def test_curve_spread_in_basis_points_and_blocked_rows(self):
        from live_data import bond_table
        row = {"Währung":"JPY","Faktor":"Geldpolitik","Wert":1.237,"Status":"Verfügbar",
               "Referenzperiode":"2026-09-10","Quelle":"test", "5Y (%)":0.0, "10Y (%)":1.102,
               "Veröffentlichungsstatus":"","Letzter Abruf":"Siehe Prüfzeit"}
        active, blocked, other = bond_table([row,dict(row,Status="Gesperrt"), dict(row,Währung="EUR")])
        self.assertEqual(active["5Y Rendite"], "0,000 %")
        self.assertEqual(active["10Y Rendite"], "1,102 %")
        self.assertEqual(active["10Y minus 2Y"], "-13,5 BP")
        for missing in (blocked, other):
            for col in ("5Y Rendite", "10Y Rendite", "10Y minus 2Y"):
                self.assertEqual(missing[col], "N/A")

    def test_no_unverified_legacy_surprise_events_or_benzinga_requests(self):
        source = (ROOT / "app.py").read_text()
        for symbol in ("REAL_HISTORICAL_SURPRISES", "compute_currency_surprise_score",
                       "INDICATOR_SDEVS", "api.benzinga.com", "BENZINGA_API_KEY"):
            self.assertNotIn(symbol, source)
        self.assertEqual(source.count("def parse_numeric_calendar_value("),1)

    def test_no_synthetic_generators_or_historical_fallbacks(self):
        tree = ast.parse((ROOT / "app.py").read_text())
        self.assertFalse(any(isinstance(n, (ast.Name, ast.FunctionDef)) and
                             getattr(n, "id", getattr(n, "name", "")).startswith("generate_mock")
                             for n in ast.walk(tree)))
        functions = {n.name:n for n in tree.body if isinstance(n, ast.FunctionDef)}
        nodes = [functions[name] for name in ("check_demo_active", "get_worldbank_data",
                                               "get_historical_correlation_matrix", "get_all_pmi_data")]
        for n in nodes:
            n.decorator_list = []
        from datetime import datetime
        ns = dict(datetime=datetime, fetch_worldbank_live=Mock(side_effect=RuntimeError()))
        exec(compile(ast.Module(body=nodes, type_ignores=[]), "<guards>", "exec"), ns)
        self.assertIs(ns["check_demo_active"](), False)
        self.assertIsNone(ns["get_worldbank_data"]("USA", "unavailable")[0])
        self.assertEqual(ns["get_all_pmi_data"](None, None), {})
        self.assertEqual(ast.unparse(nodes[2].body[-1]), "return (None, False)")

    def test_public_links_do_not_forward_ambient_arguments(self):
        ui = Mock()
        ui.context.url = "https://example.org/app/private-route/?user=sentinel&access_token=hidden#customer"
        render_header(ui, "GBP", "CHF")
        html = ui.markdown.call_args.args[0]
        self.assertNotIn("sentinel", html)
        self.assertNotIn("access_token", html)
        self.assertNotIn("customer", html)
        self.assertIn("fx_base=GBP", html)
        self.assertIn("fx_quote=CHF", html)

    def test_pair_controls_stay_aligned_in_both_directions(self):
        previous = Path.cwd()
        previous_modules = dict(sys.modules)
        previous_path = sys.path[:]
        with tempfile.TemporaryDirectory() as folder, \
                patch("requests.sessions.Session.request", side_effect=requests.ConnectionError()), \
                patch("urllib.request.urlopen", side_effect=OSError()), \
                patch.dict(os.environ, {"PYTHON_DOTENV_DISABLED":"1"}):
            try:
                for file in ROOT.iterdir():
                    if file.is_file() and file.suffix in {".json", ".py"}:
                        shutil.copyfile(file, Path(folder, file.name))
                os.chdir(folder)
                app = AppTest.from_file(str(Path(folder, "app.py")), default_timeout=45)
                app.query_params["fx_base"] = "CHF"
                app.query_params["fx_quote"] = "JPY"
                app.session_state["demo_mode_chk"] = True
                with patch("cot_context.read_context", return_value={"last_error": "COT_WEEKLY_INVALID"}) as cot:
                    app.run()
                cot.assert_called()
                self.assertTrue(any("CFTC-Datei hat die Datenprüfung nicht bestanden" in el.value
                                    for el in app.markdown))

                def verify(base, quote):
                    self.assertFalse(app.exception)
                    self.assertEqual(app.selectbox(key="sidebar_base").value, base)
                    self.assertEqual(app.selectbox(key="pair_div_base").value, base)
                    self.assertEqual(app.selectbox(key="sidebar_quote").value, quote)
                    self.assertEqual(app.selectbox(key="pair_div_quote").value, quote)
                    self.assertFalse(any("demo" in x.label.lower() for x in app.checkbox))
                    self.assertFalse(any("DEMO MODE" in x.value for x in app.warning))
                    overview = next(x.value for x in app.markdown if 'class="fx-summary"' in x.value)
                    self.assertIn(f"{base} <span>/</span> {quote}", overview)
                    self.assertEqual(overview.count('<article class="fx-record'), 8)
                    self.assertIn(f"<h4>{base}<small>", overview.split("<details")[0])
                    self.assertIn(f"<h4>{quote}<small>", overview.split("<details")[0])
                    self.assertFalse(any("EZB-Referenzkurse · CSV" in x.label for x in app.expander))
                verify("CHF", "JPY")
                app.selectbox(key="pair_div_base").set_value("NZD").run()
                verify("NZD", "JPY")
                app.selectbox(key="sidebar_quote").set_value("CAD").run()
                verify("NZD", "CAD")
                app.selectbox(key="pair_div_quote").set_value("NZD").run()
                verify("NZD", "NZD")
                self.assertTrue(any("Ungültiges Währungspaar" in m.value for m in app.error))
            finally:
                os.chdir(previous)
                sys.path[:] = previous_path
                # AppTest imports sibling modules next to its temporary app. Never
                # leave their file paths or data caches attached to the next test.
                for name, module in list(sys.modules.items()):
                    origin = getattr(module, "__file__", None)
                    if isinstance(origin, str) and Path(origin).is_relative_to(folder):
                        if name in previous_modules:
                            sys.modules[name] = previous_modules[name]
                        else:
                            sys.modules.pop(name, None)


class RunLogTests(unittest.TestCase):
    def setUp(self):
        from datetime import datetime, timezone
        from live_data import MODEL
        self.now = datetime(2026, 12, 12, 7, tzinfo=timezone.utc)
        self.batch = dict(completed_at=self.now.isoformat(), status='PARTIAL', eligible_factors=27, model_version=MODEL)
        self.status = dict(components={'live_core':dict(self.batch,total_factors=40)},
                           history=[dict(timestamp="2026-12-12T06:00:00Z",status='SUCCESS'),
                                    dict(timestamp="2026-12-12T06:59:00Z",status='PARTIAL',error='sentinel')],
                           last_run_timestamp="2026-12-12T06:59:00Z",last_run_status='PARTIAL')

    def test_only_times_and_known_labels_are_exposed(self):
        from collection_log import public_runs
        rows = public_runs(self.status, self.batch, self.now)
        self.assertEqual([x[1] for x in rows], ['Teilweise', 'Vollständig'])
        self.assertNotIn('sentinel', str(rows))

    def test_mismatch_unrecognized_or_incomplete_rows_are_rejected(self):
        from collection_log import public_runs
        for changes in (dict(history=self.status['history'][::-1]),dict(last_run_status='SUCCESS'),
                        dict(last_run_timestamp=None),dict(history=[]),dict(history=[{'status':'invalid'}]),
                        dict(components=None)):
            self.assertEqual(public_runs(dict(self.status,**changes),self.batch,self.now),[])
        for changes in (dict(eligible_factors=28), dict(completed_at=None), dict(status='SUCCESS')):
            self.assertEqual(public_runs(self.status,dict(self.batch,**changes),self.now),[])


class OfficialDenialTests(unittest.TestCase):
    def setUp(self):
        import json
        self.json = json
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.path = self.root / 'data_collection_status.json'
        self.attempt = '2026-12-12T00:31:10+00:00'
        meta = dict(completed_at='2026-12-12T00:31:25+00:00', status='PARTIAL', eligible_factors=26)
        self.reason = 'Amtlicher Datenvertrag oder Veröffentlichungsstand nicht bestätigt'
        self.gdp = dict(score=None, validation='UNVERIFIED', reason=self.reason,
                        last_attempt_at=self.attempt, observation={'source':'BEA'})
        self.batch = dict(meta, last_attempt_at=self.attempt, currencies={'USD': {'GDP': self.gdp}})
        self.page = dict(status='HTTP_403', requests_this_run=1, outcomes_this_run={'HTTP_403':1},
                         last_checked_at=self.attempt, error_detail='private-sentinel')
        self.status = dict(components={'live_core':meta},providers={
            'www.bea.gov': self.page, 'apps.bea.gov': dict(status='NOT_REQUESTED',requests_this_run=0)})

    def _treasury_fixture(self):
        import live_data as live
        row = dict(score=None, validation='UNVERIFIED', reason=live._TREASURY_UNVERIFIED,
                   last_attempt_at=self.attempt, observation={'source':'US Treasury: SOURCE_CONFLICT'})
        self.batch['currencies']['USD'] = {'Geldpolitik': row}
        provider = dict(status='HTTP_404', requests_this_run=1, outcomes_this_run={'HTTP_404': 1},
                        last_attempt_at=self.attempt, last_checked_at=self.attempt, error_detail='private-sentinel')
        self.status['providers'] = {'home.treasury.gov': provider}
        return row, provider

    def test_treasury_not_found_explains_only_the_matching_missing_record(self):
        import live_data as live
        row, provider = self._treasury_fixture()
        self.path.write_text(self.json.dumps(self.status))
        before = self.json.dumps(self.batch)
        view = live._validated_view(self.batch, self.root)
        self.assertEqual(self.json.dumps(self.batch), before)
        self.assertEqual(live.eligible(row, factor='Geldpolitik', currency='USD', batch=view),
                         (False, live._TREASURY_NOT_FOUND))
        shown = live.details('USD', now=live.timestamp(view['completed_at']), data=view)
        self.assertIsNone(shown['Geldpolitik'])
        self.assertIn('404', shown['_blocking_reasons']['Geldpolitik'])
        self.assertNotIn('private-sentinel', str(shown))
        self.assertEqual(shown['_observations']['Geldpolitik'], {})
        self.path.unlink()
        self.assertNotIn('_treasury_not_found', live._validated_view(view, self.root))

    def test_treasury_not_found_requires_one_same_run_failure_and_no_reading(self):
        import live_data as live
        row, provider = self._treasury_fixture()
        for change in (dict(status='HTTP_403'), dict(requests_this_run=True), dict(requests_this_run=2),
                       dict(outcomes_this_run={'HTTP_404': True}), dict(outcomes_this_run={'HTTP_404':1,'SUCCESS':1}),
                       dict(last_attempt_at='2026-12-11T23:59:59Z'), dict(last_checked_at='2026-12-12T00:31:26Z'),
                       dict(last_checked_at=None)):
            self.status['providers']['home.treasury.gov'] = dict(provider, **change)
            self.path.write_text(self.json.dumps(self.status))
            self.assertFalse(live._treasury_not_found(self.batch, self.root))
        self.status['providers']['home.treasury.gov'] = provider
        self.path.write_text(self.json.dumps(self.status))
        for change in (dict(score=0), dict(reason='other'), dict(last_attempt_at=None), dict(last_error='TIMEOUT'),
                       dict(validation='VALID'), dict(observation=dict(row['observation'], yield_2y=0))):
            self.batch['currencies']['USD']['Geldpolitik'] = dict(row, **change)
            self.assertFalse(live._treasury_not_found(self.batch, self.root))
        self.batch['currencies']['USD']['Geldpolitik'] = row
        self.assertFalse(live._treasury_not_found(dict(self.batch, eligible_factors=25), self.root))
        self.path.write_text('{"providers":{},"providers":{}}')
        self.assertFalse(live._treasury_not_found(self.batch, self.root))

    def test_denial_changes_explanation_only(self):
        import live_data as live
        self.path.write_text(self.json.dumps(self.status))
        batch = live._explain_bea_denial(self.batch,self.root)
        valid, reason = live.eligible(batch['currencies']['USD']['GDP'])
        self.assertFalse(valid)
        self.assertIn('Status 403',reason)
        self.assertNotIn('private-sentinel',reason)
        self.assertIsNone(self.gdp['score'])
        self.assertEqual(self.gdp['observation'], {'source':'BEA'})

    def test_no_diagnosis_without_same_run_evidence(self):
        import live_data as live
        from copy import deepcopy
        for changes in (dict(last_checked_at='2026-12-11T00:31:10Z'),dict(status='HTTP_503'),
                        dict(requests_this_run=2),dict(outcomes_this_run={})):
            doc = deepcopy(self.status)
            doc['providers']['www.bea.gov'].update(changes)
            self.path.write_text(self.json.dumps(doc))
            live._explain_bea_denial(self.batch,self.root)
            self.assertEqual(self.gdp['reason'],self.reason)
        self.status['components']['live_core']['completed_at'] = self.attempt
        for raw in (self.json.dumps(self.status), '{broken', '{}'):
            self.path.write_text(raw)
            live._explain_bea_denial(self.batch,self.root)
            self.assertEqual(self.gdp['reason'], self.reason)

    def _redirect_fixture(self):
        self.row = dict(score=None, validation="UNVERIFIED", reason=self.reason,
                        last_attempt_at=self.attempt, observation=dict(source="UNAVAILABLE", value=None,
                            frequency="quarterly", freshness="UNAVAILABLE"))
        self.batch["currencies"]["CHF"] = {"Arbeitsmarkt": self.row}
        self.redirect = dict(requests_this_run=1, status="HTTP_302", outcomes_this_run={"HTTP_302": 1},
                             last_attempt_at=self.attempt, last_checked_at=self.attempt,
                             last_failure_at=self.batch["completed_at"], error="private-sentinel")
        self.status["providers"]["opendata.swiss"] = self.redirect
        self.path.write_text(self.json.dumps(self.status))

    def test_denial_describes_unconfirmed_swiss_redirect_without_values(self):
        import live_data as live
        from copy import deepcopy
        from unittest.mock import MagicMock
        from dashboard_ui import table_csv
        self._redirect_fixture()
        prior = deepcopy(self.batch)
        now = live.timestamp("2026-12-12T00:31:30Z")
        with patch.object(live, "load", return_value=self.batch), patch.object(live, "now_utc", return_value=now), \
                patch.object(live, "selected_live_directory", return_value=self.root):
            rows = live.render_status(MagicMock(), return_rows=True)
        row, = [r for r in rows if r["Währung"] == "CHF" and r["Faktor"] == "Arbeitsmarkt"]
        card, = live.macro_table([row], "Arbeitsmarkt")
        detail = live.details("CHF", now=now, data=self.batch)
        labels = live.factor_gap_labels(rows, "CHF", detail)
        self.assertIsNone(row["Wert"])
        self.assertIsNone(detail["Arbeitsmarkt"])
        self.assertEqual(card["Arbeitslosenquote"], "—")
        self.assertEqual(row["Status"], "Gesperrt")
        for text in (row["Grund"], card["Status"], labels["Arbeitsmarkt"],
                     table_csv([row]).decode("utf-8-sig"), table_csv([card]).decode("utf-8-sig")):
            self.assertIn("weitergeleitet", text)
            self.assertNotIn("private-sentinel", text)
        self.assertIn("BFS-Katalog",live._gap_requirement(row))
        self.assertEqual(self.batch,prior)

    def test_swiss_redirect_diagnostics_require_matching_metadata(self):
        import live_data as live
        self._redirect_fixture()
        for code in (301,302,303,307,308):
            label = "HTTP_" + str(code)
            with patch.dict(self.redirect, status=label, outcomes_this_run={label:1}):
                self.path.write_text(self.json.dumps(self.status))
                self.assertTrue(live._ch_labour_redirect(self.batch,self.root))
        for change in (dict(status="HTTP_304",outcomes_this_run={"HTTP_304":1}),
                       dict(requests_this_run=True), dict(requests_this_run=2),
                       dict(outcomes_this_run={"HTTP_302":True}), dict(last_attempt_at=""),
                       dict(last_checked_at=None), dict(last_checked_at="2026-12-12T00:31:09Z"),
                       dict(last_failure_at="2026-12-12T00:31:26Z")):
            with patch.dict(self.redirect, change):
                self.path.write_text(self.json.dumps(self.status))
                self.assertFalse(live._ch_labour_redirect(self.batch,self.root))
        self.path.write_text(self.json.dumps(self.status))
        for change in (dict(validation="VALID"),dict(score=0.0),dict(last_error="SOURCE_UNAVAILABLE"),
                       dict(observation={}),dict(last_attempt_at=None),dict(reason="private-sentinel")):
            with patch.dict(self.row, change):
                self.assertFalse(live._ch_labour_redirect(self.batch,self.root))
        for change in (dict(status="SUCCESS"),dict(eligible_factors=25),dict(completed_at=self.attempt)):
            with patch.dict(self.batch, change):
                self.assertFalse(live._ch_labour_redirect(self.batch,self.root))
        self.path.unlink()
        self.assertFalse(live._ch_labour_redirect(self.batch,self.root))

    def _swiss_fixture(self):
        import live_data as live
        self.row = live.build_record("Arbeitsmarkt", 0.0, dict(value=4.0, date="2026-09-30",
            source="BFS (Swiss Labour Force Survey, ILO)", series_id="BFS:ts-x-03.03.01.03b:P:SA:Q",
            frequency="quarterly", checked_at="2026-12-12T00:01:00Z"), "FRESH", "2026-12-12T00:01:00+00:00")
        self.row.update(last_attempt_at=self.attempt, last_error="SOURCE_UNAVAILABLE")
        self.batch["currencies"]["CHF"] = {"Arbeitsmarkt":self.row}
        self.status["providers"]["opendata.swiss"] = dict(requests_this_run=1, status="NETWORK_ERROR",
            outcomes_this_run={"TIMEOUT":1}, last_attempt_at=self.attempt,
            last_failure_at=self.batch["completed_at"], error="private-sentinel")
        self.path.write_text(self.json.dumps(self.status))

    def test_swiss_timeout_preserves_hourly_cutoff_in_both_views(self):
        import live_data as live
        from unittest.mock import MagicMock
        from copy import deepcopy
        self._swiss_fixture()
        prior = deepcopy(self.batch)
        for when, valid in (("01:00:59", True), ("01:01:00", False)):
            now = live.timestamp("2026-12-12T"+when+"Z")
            with patch.object(live, "load", return_value=self.batch), patch.object(live, "now_utc", return_value=now), \
                    patch.object(live, "selected_live_directory", return_value=self.root):
                rows = live.render_status(MagicMock(), return_rows=True)
            row, = [r for r in rows if r["Währung"] == "CHF" and r["Faktor"] == "Arbeitsmarkt"]
            card, = live.macro_table([row], "Arbeitsmarkt")
            for text in (row["Grund"],card["Status"]):
                self.assertIn("BFS-Katalog",text)
                self.assertNotIn("private-sentinel",text)
                self.assertEqual("02:01:00" in text, valid)
            self.assertEqual(row["Wert"] is not None,valid)
            self.assertEqual(card["Arbeitslosenquote"] != "—",valid)
            details = live.details("CHF", now=now, data=self.batch)
            labels = live.factor_gap_labels(rows, "CHF", details)
            if valid:
                self.assertNotIn("Arbeitsmarkt", labels)
                self.assertIsNone(live._overview_gap(row))
            else:
                self.assertIn("BFS-Katalog", labels["Arbeitsmarkt"])
                self.assertIn("Prüffrist abgelaufen", live._overview_gap(row))
                self.assertIn("Quartalsdatei", live._gap_requirement(row))
                for change in ({"Faktor": "GDP"}, {"Währung": "EUR"}, {"Quelle": "other"},
                               {"Grund": row["Grund"] + " extra"}, {"Wert": 0.},
                               {"Letzter Abruf": "Siehe Prüfzeit"}, {"Erfolgreich geprüft": None},
                               {"Aktualitätsprüfung fällig": "Fällig seit gestern"}):
                    self.assertIsNone(live._overview_gap({**row, **change}))
                    blocked = live.factor_gap_labels([{**row, **change}], "CHF", details)
                    self.assertNotIn("BFS-Katalog", str(blocked))
        self.assertEqual(prior,self.batch)

    def test_swiss_timeout_requires_a_single_failure_from_the_matching_run(self):
        import live_data as live
        self._swiss_fixture()
        self.assertTrue(live._ch_labour_timeout(self.batch,self.root))
        for changes in (dict(last_attempt_at="2026-12-11T00:00:00Z"),
                        dict(last_failure_at="2026-12-13T00:00:00Z"),
                        dict(requests_this_run=2),dict(outcomes_this_run={"TIMEOUT":True}),
                        dict(outcomes_this_run={"HTTP_403":1}),dict(status="SUCCESS")):
            with patch.dict(self.status["providers"]["opendata.swiss"], changes):
                self.path.write_text(self.json.dumps(self.status))
                self.assertFalse(live._ch_labour_timeout(self.batch,self.root))
        self.path.write_text(self.json.dumps(self.status))
        self.batch["eligible_factors"] += 1
        self.assertFalse(live._ch_labour_timeout(self.batch,self.root))
        self.path.write_text("{")
        self.assertFalse(live._ch_labour_timeout(self.batch,self.root))

    def test_never_echo_sensitive_failure_messages(self):
        import live_data as live
        for text in ('key=private-sentinel','/home/private-sentinel','https://example.invalid/private-sentinel',
                     'user@private-sentinel','Bearer private-sentinel'):
            valid, reason = live.eligible(dict(self.gdp,reason=text))
            self.assertFalse(valid)
            self.assertNotIn('private-sentinel',reason)


class PairComparisonTests(unittest.TestCase):
    def setUp(self):
        from datetime import datetime, timezone
        from test_shared_snapshot import fixture
        from shared_snapshot import FILES
        import live_data as live
        self.now = datetime(2026,12,12,0,31,tzinfo=timezone.utc)
        self.batch = fixture(self.now)[FILES[0]]
        self.batch.update(status="PARTIAL", eligible_factors=2)
        for code, source, series, url, value in (
            ("CAD", "Statistics Canada", "v41690973",
             "https://www150.statcan.gc.ca/t1/tbl1/en/tv.action?pid=1810000401",0.0),
            ("GBP", "ONS","D7G7",
             "https://www.ons.gov.uk/economy/inflationandpriceindices/timeseries/d7g7/mm23/data",1.3)):
            obs = dict(source=source, series_id=series, source_url=url, value=value,
                       reference_period="2026-10", date="2026-10-01", unit="annual percent change",
                       release_date_known="2026-11-18", frequency="monthly",seasonal_adjustment="NSA")
            self.batch["currencies"][code]["Inflation"] = live.build_record(
                "Inflation",0,obs,"FRESH",self.now.isoformat())
        self.first = self.batch["currencies"]["CAD"]["Inflation"]

    def compare(self, base="CAD", quote="GBP", now=None):
        from pair_comparison import comparison
        return comparison(self.batch,base,quote,now or self.now)[1]

    def test_pair_snapshot_does_not_depend_on_legacy_calendar_return_value(self):
        from unittest.mock import MagicMock
        import calendar_view
        from calendar_panel import render_release_calendar
        import live_data as live
        ui = MagicMock()
        ui.checkbox.return_value = True
        with patch.object(calendar_view, "render_release_calendar", return_value=None) as legacy, \
                patch.object(live, "load", return_value=self.batch) as load, \
                patch.object(live, "now_utc", return_value=self.now):
            batch, now, events = render_release_calendar(ui, "CAD", "GBP")
        load.assert_called_once_with()
        legacy.assert_not_called()
        self.assertIs(batch, self.batch)
        self.assertEqual(now, self.now)
        self.assertTrue(events)
        self.assertTrue(all(entry.currency in {"CAD", "GBP"} for entry in events))
        self.assertIn("from calendar_panel import render_release_calendar", (ROOT / "app.py").read_text())

    def test_swing_notes_use_only_matched_values_and_selected_events(self):
        from datetime import timedelta
        from calendar_view import Appointment
        from swing_review import review
        def at(days, code="CAD"):
            return Appointment(self.now + timedelta(days=days), code, "BIP", "StatCan")
        snapshot = self.batch, self.now, [at(0), at(1), at(1), at(14), at(15), at(3, "EUR")]
        result = review(snapshot, "CAD", "GBP")
        self.assertEqual(len(result[2]), 2)
        text = result[-1]
        self.assertIn("-1,30 Prozentpunkte", text)
        self.assertIn("0,00 %", text)
        self.assertNotIn("EUR", text)
        self.assertIn("+1,30 Prozentpunkte", review(snapshot, "GBP", "CAD")[-1])
        self.assertIn("5 Handelstage", text)
        self.assertIn("10 Handelstage", text)

    def test_swing_notes_reject_failed_snapshot_or_unavailable_values(self):
        from swing_review import review
        self.assertIsNone(review(None, "CAD", "GBP"))
        self.assertIsNone(review((self.batch, self.now, []), "CAD", "CAD"))
        self.assertIsNone(review((self.batch, self.now, []), "CAD", "ZZZ"))
        self.first.update(validation="UNVERIFIED", reason="private-sentinel")
        self.first["observation"]["value"] = 99.123
        self.batch["currencies"]["GBP"]["Inflation"]["observation"]["is_estimate"] = True
        text = review((self.batch, self.now, []), "CAD", "GBP")[-1]
        for forbidden in ("private-sentinel", "99,123", "99.123", "http", "Prozentpunkte"):
            self.assertNotIn(forbidden, text)
        self.assertIn("vorläufig", text)
        self.batch["status"] = "FAILED"
        self.assertIsNone(review((self.batch, self.now, []), "CAD", "GBP"))

    def test_swing_notes_warn_before_expiry_without_extending_it(self):
        from datetime import timedelta
        from swing_review import review
        self.first["observation"]["needs_hourly_check"] = True
        def after(minutes):
            return review((self.batch, self.now + timedelta(minutes=minutes), []), "CAD", "GBP")
        self.assertNotIn("CAD Inflation", after(44)[1])
        self.assertIn("CAD Inflation", after(45)[1])
        late = after(60)
        if late is not None:
            self.assertNotIn("CAD · 0,00 %", late[-1])

    def test_swing_notes_download_has_no_backend_input(self):
        from swing_review import render_swing
        from unittest.mock import MagicMock
        ui = MagicMock()
        render_swing(ui, (self.batch, self.now, []), "CAD", "GBP")
        button = ui.download_button.call_args.kwargs
        self.assertEqual(button["file_name"], "FX-CAD-GBP-20261212-0031-UTC.txt")
        self.assertEqual(button["mime"], "text/plain")
        self.assertEqual(button["on_click"], "ignore")
        self.assertIn("Kein Handelssignal", button["data"].decode())
        ui.text_input.assert_not_called()
        ui.text_area.assert_not_called()

    def test_symmetric_differences_including_true_zero_and_provisional_status(self):
        from decimal import Decimal
        from copy import deepcopy
        self.first["observation"]["is_estimate"] = True
        before = deepcopy(self.batch)
        row = self.compare()[0]
        self.assertEqual(row[3],Decimal("-1.3"))
        self.assertEqual(self.compare("GBP","CAD")[0][3],-row[3])
        self.assertTrue(row[1].provisional)
        self.assertEqual(row[1].value, 0)
        self.assertEqual(self.batch,before)
        self.assertFalse(self.compare("GBP","GBP"))
        self.assertFalse(self.compare("GBP","ZZZ"))

    def test_wrong_contract_missing_period_or_unsupported_measure_is_unavailable(self):
        from copy import deepcopy
        old = deepcopy(self.first["observation"])
        for change in (dict(source_url="https://example.invalid"),
                       dict(source_url="https://www150.statcan.gc.ca/t1/tbl1/en/tv.action?pid=1410028701"),
                       dict(unit="percent per month"),
                       dict(frequency="quarterly"),dict(reference_period="2026-11"),
                       dict(series_id="alternative"),dict(source="untrusted"),
                       dict(seasonal_adjustment="SA"),dict(value=True)):
            self.first["observation"] = dict(old,**change)
            with self.subTest(change=change):
                row = self.compare()[0]
                self.assertIsNone(row[1])
                self.assertIsNotNone(row[2])
                self.assertIsNone(row[3])

    def test_calendar_does_not_override_hourly_source_requirement(self):
        from datetime import timedelta
        import live_data as live
        deadline = self.now + timedelta(hours=1)
        later = (self.now + timedelta(days=1)).isoformat()
        self.first["next_due_at"] = later
        obs = self.first["observation"]
        obs["next_due_at"] = later
        for flag in (None, False, 0, "false", True):
            with self.subTest(flag=flag):
                if flag is None:
                    obs.pop("needs_hourly_check", None)
                else:
                    obs["needs_hourly_check"] = flag
                self.assertFalse(live.record_not_due(self.first, "CAD", "Inflation", self.now))
                self.assertIn(deadline.isoformat(), live._freshness_check_label(self.first, obs, self.now))
                self.assertIsNotNone(self.compare(now=deadline - timedelta(microseconds=1))[0][1])
                self.assertIsNone(self.compare(now=deadline)[0][1])
                self.assertIsNone(live.details("CAD", deadline, self.batch)["Inflation"])

    def test_hours_follow_specific_series_and_not_the_publisher(self):
        import live_data as live
        for category, source, series in [
            ("GDP", "Statistics Canada", "v62305752"), ("GDP", "BEA", "BEA:T10106-Q:A191RX:YoY"),
            ("GDP", "ONS", "IHYR/PN2"), ("Arbeitsmarkt", "ABS", "LF:M13.3.1599.20.AUS.M"),
            ("GDP", "ABS", "ANA_AGG:M1.GPM.20.AUS.Q")
        ]:
            obs = dict(source=source, series_id=series, needs_hourly_check=False)
            self.assertTrue(live.requires_hourly_check(category, obs))
        labour = dict(source="Statistics Canada", series_id="v2062815", needs_hourly_check=False)
        self.assertFalse(live.requires_hourly_check("Arbeitsmarkt", labour))
        self.assertTrue(live.requires_hourly_check("Arbeitsmarkt", dict(labour, needs_hourly_check=True)))

    def test_source_deadline_cannot_be_extended_by_cache_or_display(self):
        import live_data as live
        from datetime import timedelta
        due = self.now + timedelta(minutes=10)
        later = due + timedelta(days=1)
        for outer, inner in ((later, due), (due, later), (None, due)):
            with self.subTest(outer=outer):
                self.first["next_due_at"] = outer.isoformat() if outer else None
                obs = self.first["observation"]
                obs["next_due_at"] = inner.isoformat()
                self.assertIn(due.isoformat(), live._freshness_check_label(self.first, obs, self.now))
                self.assertIsNotNone(self.compare(now=due - timedelta(seconds=1))[0][1])
                self.assertIsNone(self.compare(now=due)[0][1])
                self.assertFalse(live.record_not_due(self.first, "CAD", "Inflation", due))
                self.assertIsNone(live.details("CAD", due, self.batch)["Inflation"])

    def test_nested_dates_must_not_bypass_a_missing_deadline_or_publish_early(self):
        from datetime import timedelta
        obs = self.first["observation"]
        obs["next_due_at"] = (self.now + timedelta(days=2)).isoformat()
        self.assertIsNotNone(self.compare()[0][1])
        self.assertIsNone(self.compare(now=self.now + timedelta(hours=1))[0][1])
        for key in ("next_due_at", "published_at"):
            obs[key] = "unknown"
            self.assertIsNone(self.compare()[0][1])
            del obs[key]
        obs["published_at"] = (self.now + timedelta(minutes=1)).isoformat()
        self.assertIsNone(self.compare()[0][1])

    def test_release_day_uses_the_publishers_local_date(self):
        # The Canadian release date is still Friday at 00:31 UTC on Saturday.
        for day, expected in (("2026-12-11", True), ("2026-12-12", False), ("20261211", False),
                              ("2026-12-32", False), ("2099-12-31", False)):
            self.first["observation"]["release_date_known"] = day
            with self.subTest(day=day):
                self.assertEqual(self.compare()[0][1] is not None, expected)

    def test_gdp_and_labour_definitions_are_not_interchangeable(self):
        from pair_comparison import _measure
        cad = dict(unit="percent YoY", seasonal_adjustment="SA",
                   transformation="100 * (current / matching prior-year quarter - 1); same-vintage real SAAR levels")
        self.assertTrue(_measure("CAD", "GDP", cad))
        for change in (dict(seasonal_adjustment="SCA"), dict(transformation="QoQ"),
                       dict(transformation=None), dict(unit="real GDP YoY percent")):
            self.assertIsNone(_measure("CAD", "GDP", dict(cad, **change)))
        swiss = dict(unit="CLV_PCH_SM", seasonal_adjustment="SCA")
        self.assertTrue(_measure("CHF", "GDP", swiss))
        self.assertIsNone(_measure("CHF", "GDP", dict(swiss, seasonal_adjustment="SA")))
        labour = dict(unit="percent labour force age 16+", seasonal_adjustment="SA")
        self.assertTrue(_measure("GBP", "Arbeitsmarkt", labour))
        self.assertIsNone(_measure("JPY", "Arbeitsmarkt", labour))

    def test_cached_two_year_yield_must_pass_daily_source_limits(self):
        import live_data as live
        from official_yields import TREASURY_SOURCE, TREASURY_XML_URL
        usd = dict(source=TREASURY_SOURCE, series_id="BC_2YEAR (FRED equivalent DGS2)",
                   source_url=TREASURY_XML_URL + "?data=daily_treasury_yield_curve",
                   date="2026-12-11", frequency="daily", unit="percent per annum", yield_2y=0)
        self.assertTrue(live._verified_2y("USD", usd))
        for change in (dict(yield_2y=-0.01), dict(yield_2y=31), dict(yield_2y=True),
                       dict(date="2026-12-12"), dict(date="2026-12-13"), dict(date="2026-2-2")):
            self.assertFalse(live._verified_2y("USD", dict(usd, **change)))
        eur = dict(usd, source="Bundesbank (Germany 2Y benchmark; BBSSY.D.REN.EUR.A610.000000WT0202.A)",
                   series_id=None, source_url="https://api.statistiken.bundesbank.de/rest/data/BBSSY/D.REN.EUR.A610.000000WT0202.A")
        for value, expected in ((-5, True), (30, True), (-5.01, False), (30.01, False)):
            self.assertEqual(live._verified_2y("EUR", dict(eur, yield_2y=value)), expected)

    def test_treasury_comparison_binds_approved_representation_to_its_url(self):
        from official_yields import TREASURY_TEXTVIEW_URL, TREASURY_XML_URL, TREASURY_SOURCE
        from datetime import timedelta
        from decimal import Decimal
        import live_data as live
        xml = TREASURY_XML_URL + "?data=daily_treasury_yield_curve"
        html = TREASURY_TEXTVIEW_URL + "?type=daily_treasury_yield_curve"
        text = TREASURY_SOURCE + " (TextView)"
        self.batch["eligible_factors"] += 1
        for source,url,valid in [(text,html,True), (TREASURY_SOURCE,xml,True), (text,xml,False),
                                 (TREASURY_SOURCE,html,False), ("unconfirmed",html,False)]:
            obs = dict(source=source, series_id="BC_2YEAR (FRED equivalent DGS2)",
                       source_url=url, policy_rate=1.5, yield_2y=1.75, frequency="daily",
                       date="2026-12-11",unit="percent per annum")
            row = live.build_record("Geldpolitik",-2.75 / 3 * 50,obs,"FRESH",self.now.isoformat())
            self.batch["currencies"]["USD"]["Geldpolitik"] = row
            reading = self.compare("USD","CAD")[3][1]
            self.assertEqual(reading is not None,valid)
            if valid:
                self.assertEqual(reading.value, Decimal("1.75"))
                self.assertIsNone(self.compare("USD","CAD",self.now+timedelta(hours=1))[3][1])
                row["observation"]["series_id"]="DGS10"
                self.assertIsNone(self.compare("USD","CAD")[3][1])

    def test_bea_gdp_returns_only_as_yoy_after_verified_collection(self):
        import live_data as live
        from decimal import Decimal
        from official_macro import BEA_GDP_WORKBOOK
        obs = dict(source="BEA", series_id="BEA:T10106-Q:A191RX:YoY", checked_at=self.now.isoformat(),
                   source_url=BEA_GDP_WORKBOOK, reference_period="2026-Q3",
                   date="2026-09-30", value=2.1, unit="percent YoY", frequency="quarterly",
                   seasonal_adjustment="SAAR", is_estimate=True,
                   transformation="Same-vintage real SAAR level / same quarter previous year - 1")
        record = live.build_record("GDP",0,obs,"FRESH",self.now.isoformat())
        self.batch["currencies"]["USD"]["GDP"] = record
        self.batch["eligible_factors"] += 1
        row = self.compare("USD","CAD")[2]
        self.assertEqual(row[1].value, Decimal("2.1"))
        self.assertTrue(row[1].provisional)
        self.assertIn("SAAR",row[1].measure)
        self.assertIsNone(row[3])
        for change in (dict(unit="percent QoQ"), dict(transformation="annualized QoQ"),
                       dict(seasonal_adjustment="SA"), dict(transformation=None)):
            record["observation"] = dict(obs, **change)
            self.assertIsNone(self.compare("USD","CAD")[2][1])
        record.update(observation=obs,validation="UNVERIFIED")
        self.assertIsNone(self.compare("USD","CAD")[2][1])

    def test_no_calculation_for_different_periods_or_on_failed_recheck(self):
        self.first["observation"].update(date="2026-11-01",reference_period="2026-11")
        row = self.compare()[0]
        self.assertTrue(row[1] and row[2])
        self.assertIsNone(row[3])
        self.assertEqual(row[4],"Andere Zeiträume")
        self.first["last_error"] = "private-sentinel"
        self.assertIsNone(self.compare()[0][1])

    def test_no_reuse_across_expiry_or_incomplete_runs(self):
        from datetime import timedelta
        self.assertIsNone(self.compare(now=self.now+timedelta(hours=1))[0][3])
        self.assertFalse(self.compare(now=self.now-timedelta(seconds=1)))
        self.batch["status"] = "FAILED"
        self.assertFalse(self.compare())
        self.batch.update(status="PARTIAL",model_version="obsolete")
        self.assertFalse(self.compare())

    def test_no_hidden_values_in_markup(self):
        import live_data as live
        from pair_comparison import render_pair_comparison
        self.first.update(validation="UNVERIFIED",reason="private-sentinel")
        self.first["observation"]["value"]=99.123
        ui=Mock()
        with patch.object(live,"load",return_value=self.batch) as load,patch.object(live,"now_utc",return_value=self.now):
            render_pair_comparison(ui,"CAD","GBP")
        load.assert_called_once()
        markup=ui.markdown.call_args.args[0]
        self.assertIn("1,30 %",markup)
        self.assertNotIn("99,123",markup)
        self.assertNotIn("private-sentinel",markup)
        self.assertNotIn("PMI",markup)

    def test_historical_correlation_cannot_substitute_an_earlier_year(self):
        import pandas as pd
        from datetime import timedelta
        tree = ast.parse((ROOT/"app.py").read_text())
        node = next(n for n in tree.body if isinstance(n,ast.FunctionDef)
                    and n.name == "get_historical_correlation_matrix")
        node.decorator_list=[]
        client=Mock()
        ns=dict(requests=client,pd=pd,timedelta=timedelta)
        exec(compile(ast.Module(body=[node],type_ignores=[]),"<correlation>","exec"),ns)
        read=ns["get_historical_correlation_matrix"]
        for invalid in ("invalid",None,"2026-03-01T04:05Z"):
            self.assertEqual(read(invalid),(None,False))
        client.get.assert_not_called()
        client.get.return_value.status_code=200
        client.get.return_value.json.return_value={"success":True,"data":{"rates":{"2025-12-31":{}}}}
        self.assertEqual(read("2026-03-02"),(None,False))
        self.assertEqual(client.get.call_args.kwargs["params"]["end_date"],"2026-03-02")

    def test_release_workflow_guards_status_before_final_staging(self):
        text = (ROOT/".github/workflows/live_data_collection.yml").read_text()
        final = text.split("- name: Commit and push changes",1)[1]
        self.assertLess(final.index("validate_public_status_files()"),final.index("git add --"))
        self.assertNotIn("secrets.",final)


class GermanCurveTests(unittest.TestCase):
    def setUp(self):
        import euro_curve
        import tempfile
        from datetime import datetime
        from pathlib import Path
        from unittest.mock import patch
        self.c = euro_curve
        self.now = datetime.fromisoformat("2026-12-16T13:15:00+00:00")
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        data = patch.object(euro_curve, "DATA", Path(temp.name))
        data.start()
        self.addCleanup(data.stop)
        self.day = "2026-12-16"
        self.old = {"date":"2026-12-15", "retrieved_at":"2026-12-15T13:30:00+00:00",
                    **{str(y):{"series":v[0], "rate":0.0} for y,v in self.c.SERIES.items()}}
        self.c.save(self.c.DATA / self.c.FILE, self.old)
        self.c.save(self.c.DATA / self.c.ATTEMPT, {"date":self.old["date"], "started_at":self.old["retrieved_at"]})

    def sample(self, y):
        code, name = self.c.SERIES[y]
        return (f",{code},{code}_FLAGS\n,{name},\nComment (in english),,\nDecimals,2,\nTime format code,P1D,\n"
                "category,ZRWR,\nunit,PROZENT,\nunit multiplier,One,\nlast update,2026-12-16 13:15:00,\n"
                "2026-12-16,-0.01,\n").encode()

    def isolated_reservation(self):
        from pathlib import Path
        from tempfile import TemporaryDirectory
        case = TemporaryDirectory()
        self.addCleanup(case.cleanup)
        folder = Path(case.name)
        with patch.object(self.c, "DATA", folder):
            self.c.save(folder / self.c.FILE, self.old)
            self.c.save(folder / self.c.ATTEMPT, {"date": self.old["date"], "started_at": self.old["retrieved_at"]})
            with patch.object(self.c, "_eligible_day", return_value=self.day):
                self.assertTrue(self.c.reserve(self.now))
        return patch.object(self.c, "DATA", folder)

    def test_copied_curve_reservation_cannot_start_a_request(self):
        from pathlib import Path
        from shutil import copyfile
        from tempfile import TemporaryDirectory
        c = self.c
        with patch.object(c, "_eligible_day", return_value=self.day), TemporaryDirectory() as d:
            self.assertTrue(c.reserve(self.now))
            for name in (c.ATTEMPT, c.FILE):
                copyfile(c.DATA / name, Path(d) / name)
            with patch.object(c, "DATA", Path(d)):
                self.assertFalse(c.reserve(self.now))
                fetch = Mock()
                with self.assertRaises(ValueError):
                    c.refresh(self.now, fetch, clock=lambda: self.now)
                fetch.assert_not_called()

    def test_attempt_cannot_restart_after_interrupted_second_leg(self):
        c = self.c
        with patch.object(c, "_eligible_day", return_value=self.day):
            self.assertTrue(c.reserve(self.now))
            fetch = Mock(side_effect=[self.sample(5), TimeoutError()])
            with self.assertRaises(TimeoutError):
                c.refresh(self.now, fetch, clock=lambda: self.now)
            self.assertEqual(fetch.call_count, 2)
            retry = Mock()
            with self.assertRaises(ValueError):
                c.refresh(self.now, retry, clock=lambda: self.now)
            retry.assert_not_called()
            self.assertEqual(c.read(c.DATA / c.FILE), self.old)

    def test_calendar_and_verified_anchor(self):
        from datetime import timedelta
        from unittest.mock import patch
        self.assertIsNone(self.c._eligible_day(self.now - timedelta(seconds=1)))
        self.assertIsNone(self.c._eligible_day(self.now + timedelta(days=3)))
        with patch("live_data.load", return_value={"status":"FAILED"}):
            self.assertFalse(self.c.reserve(self.now))
        with patch("live_data.load", return_value={"status":"PARTIAL", "completed_at":self.now.isoformat(),
                   "currencies":{"EUR":{"Geldpolitik":{"observation":{"date":self.day}}}}}):
            self.assertFalse(self.c.reserve(self.now))

    def test_rejects_bad_metadata_and_flags(self):
        blob = self.sample(5)
        for before, after in ((b"PROZENT",b"EUR"),(b"P1D",b"P1M"),(b"One",b"Ten"),
                              (b"-0.01,",b"-0.01,N/A"),(b"-0.01",b"NaN"),(b"-0.01",b"31.01"),
                              (b"2026-12-16",b"2026-12-15"),(b"A620",b"A630"),(b"Decimals,2",b"Decimals,3")):
            with self.assertRaises(ValueError):
                self.c._parse(blob.replace(before,after),5,self.day)
        with self.assertRaises(ValueError):
            self.c._parse(blob + blob,5,self.day)

    def test_one_reservation_and_two_requests(self):
        from datetime import timedelta
        from unittest.mock import patch, Mock
        c = self.c
        fetch = Mock(side_effect=[self.sample(5), self.sample(10)])
        with patch.object(c, "_eligible_day", return_value=self.day):
            self.assertTrue(c.reserve(self.now))
            self.assertFalse(c.reserve(self.now))
            with self.assertRaises(ValueError):
                c.refresh(self.now + timedelta(minutes=15), fetch)
            fetch.assert_not_called()
            c.refresh(self.now, fetch, clock=lambda: self.now)
            self.assertEqual(fetch.call_count, 2)
            for call in fetch.call_args_list:
                self.assertTrue(call.args[0].endswith("startPeriod=2026-12-16&endPeriod=2026-12-16"))
            self.assertEqual(c.rates_for(self.day,self.now), {5:-0.01,10:-0.01})
            self.assertEqual(c.rates_for(self.old["date"],self.now), {})
            self.assertEqual(c.rates_for(self.day,self.now-timedelta(seconds=1)), {})
            with self.assertRaises(ValueError):
                c.refresh(self.now, fetch)

    def test_both_curve_legs_must_be_finished_before_the_curve_is_available(self):
        from datetime import timedelta
        c = self.c
        fetch = Mock(side_effect=[self.sample(5), self.sample(10)])
        finish = self.now + timedelta(seconds=40)
        with patch.object(c, "_eligible_day", return_value=self.day):
            self.assertTrue(c.reserve(self.now))
            clock = Mock(side_effect=[self.now, self.now + timedelta(seconds=20), finish, finish])
            c.refresh(self.now, fetch, clock=clock)
            self.assertFalse(c.rates_for(self.day, finish - timedelta(microseconds=1)))
            self.assertEqual(c.rates_for(self.day, finish), {5: -0.01, 10: -0.01})
            self.assertFalse(c.reserve(finish))
        self.assertEqual(fetch.call_count, 2)

    def test_late_or_reversed_clock_never_replaces_the_existing_curve(self):
        from datetime import timedelta
        c = self.c
        with patch.object(c, "_eligible_day", return_value=self.day):
            self.assertTrue(c.reserve(self.now))
            for elapsed in ((900,), (-1,), (0, 900), (0, -1), (0, 2, 1), (0, 3, 900), (0, 2, 2, 1), (0, 3, 3, 900)):
                with self.subTest(elapsed=elapsed), self.isolated_reservation():
                    fetch = Mock(side_effect=[self.sample(5), self.sample(10)])
                    clock = Mock(side_effect=[self.now + timedelta(seconds=x) for x in elapsed])
                    with self.assertRaises(ValueError):
                        c.refresh(self.now, fetch, clock=clock)
                    self.assertEqual(fetch.call_count, len(elapsed) // 2)
                    self.assertEqual(c.read(c.DATA / c.FILE), self.old)
                    self.assertFalse(c.reserve(self.now))

    def test_lost_anchor_or_changed_reservation_stops_followup_request(self):
        c = self.c
        with patch.object(c, "_eligible_day", return_value=self.day):
            self.assertTrue(c.reserve(self.now))
        with self.isolated_reservation(), patch.object(c, "_eligible_day", side_effect=[self.day, self.day, None]):
            fetch = Mock(return_value=self.sample(5))
            with self.assertRaises(ValueError):
                c.refresh(self.now, fetch, clock=lambda: self.now)
            fetch.assert_called_once()
        def changed(url, **kw):
            c.save(c.DATA / c.ATTEMPT, {"date": self.old["date"], "started_at": self.old["retrieved_at"]})
            return self.sample(5)
        with patch.object(c, "_eligible_day", return_value=self.day):
            fetch = Mock(side_effect=changed)
            with self.assertRaises(ValueError):
                c.refresh(self.now, fetch, clock=lambda: self.now)
            fetch.assert_called_once()
        self.assertEqual(c.read(c.DATA / c.FILE), self.old)

    def test_invalid_second_response_and_bad_snapshot(self):
        from unittest.mock import patch, Mock
        c = self.c
        with patch.object(c, "_eligible_day", return_value=self.day):
            self.assertTrue(c.reserve(self.now))
            with self.assertRaises(ValueError):
                c.refresh(self.now, Mock(side_effect=[self.sample(5), self.sample(5)]), clock=lambda: self.now)
            self.assertFalse(c.reserve(self.now))
        self.assertEqual(c.read(c.DATA / c.FILE), self.old)
        self.assertEqual(c.rates_for(self.day,self.now), {})
        self.assertEqual(c.rates_for(self.old["date"],self.now), {5:0.0,10:0.0})
        self.assertEqual(c.rates_for(self.old["date"],self.now.replace(tzinfo=None)), {})
        self.old["5"]["rate"]=True
        c.save(c.DATA / c.FILE,self.old)
        self.assertEqual(c.rates_for(self.old["date"],self.now), {})
        (c.DATA / c.FILE).unlink()
        self.assertEqual(c.rates_for(self.old["date"],self.now), {})


class CurveDisplayTests(unittest.TestCase):
    def setUp(self):
        from datetime import datetime
        self.now = datetime.fromisoformat("2026-12-16T13:15:00+00:00")
        self.base = {"Faktor":"Geldpolitik", "Währung":"USD", "Status":"Verfügbar",
                     "Letzter Abruf":"Siehe Prüfzeit", "Veröffentlichungsstatus":"Geprüft",
                     "Quelle":"US Treasury", "Wert":3.0, "5Y (%)":2.99, "10Y (%)":3.12,
                     "Referenzperiode":"2026-12-15"}

    def test_partial_inversion_and_missing_weekend_are_visible(self):
        from yield_panel import prepare, figure
        from live_data import bond_table
        rows = [self.base]
        bonds = bond_table(rows)
        curves = prepare(bonds,rows,self.now)
        self.assertEqual(curves,{"USD": ("2026-12-15",(3.,2.99,3.12))})
        self.assertEqual(bonds[0]["5Y minus 2Y"], "-1 BP")
        self.assertEqual(bonds[0]["10Y minus 5Y"], "+13 BP")
        self.assertEqual(bonds[0]["10Y minus 2Y"], "+12 BP")
        self.assertIn("15.11.2026 (Wochenende)", bonds[0]["Datenhinweis"])
        for light in (True,False):
            plot = figure(curves,light)
            self.assertEqual(list(plot.data[0].x),[2,5,10])
            self.assertEqual(list(plot.data[0].y),[3,2.99,3.12])

    def test_curves_absent_on_missing_invalid_or_expired_inputs(self):
        from yield_panel import prepare
        from live_data import bond_table
        for key,bad in (("5Y (%)",None), ("10Y (%)",False), ("5Y (%)",float("nan")),
                        ("Währung","GBP"), ("Referenzperiode","2026-12-17"), ("Status","Gesperrt"),
                        ("Letzter Abruf","Fehlgeschlagen; letzter geprüfter Wert")):
            rows = [{**self.base, key:bad}]
            self.assertFalse(prepare(bond_table(rows),rows,self.now))

    def test_german_curve_requires_source_and_matching_date(self):
        from yield_panel import prepare, DE
        from live_data import bond_table
        rows = [dict(self.base, Währung="EUR", Quelle=DE)]
        reader = Mock(return_value={5:3.0,10:3.2})
        bonds = bond_table(rows)
        self.assertIn("EUR",prepare(bonds,rows,self.now,reader))
        reader.assert_called_once_with("2026-12-15",self.now)
        self.assertEqual(bonds[0]["5Y minus 2Y"], "0 BP")
        self.assertEqual(bonds[0]["10Y minus 2Y"], "+20 BP")
        self.assertEqual(bonds[0]["Quelle 5Y"], "Source: Deutsche Bundesbank")
        for field,value in (("Quelle","other"), ("Status","Gesperrt"), ("Wert",None)):
            invalid = [{**rows[0],field:value}]
            self.assertFalse(prepare(bond_table(invalid), invalid,self.now,reader))
        self.assertEqual(reader.call_count,1)
        self.assertFalse(prepare(bond_table(rows),rows,self.now,lambda day,now:{}))

    def test_repeated_projection_clears_withdrawn_tenors_and_slopes(self):
        from live_data import bond_table
        from yield_panel import prepare, DE
        for code in ("EUR", "USD", "JPY"):
            rows = [dict(self.base, Währung=code, Quelle=DE if code == "EUR" else "official")]
            bonds = bond_table(rows)
            self.assertIn(code, prepare(bonds, rows, self.now, lambda day, now: {5: 2.99, 10: 3.12}))
            rows[0]["Letzter Abruf"] = "Fehlgeschlagen; letzter geprüfter Wert"
            self.assertFalse(prepare(bonds, rows, self.now))
            for col in ("5Y Rendite", "10Y Rendite", "Quelle 5Y", "Quelle 10Y",
                        "5Y minus 2Y", "10Y minus 2Y", "10Y minus 5Y"):
                self.assertEqual(bonds[0][col], "N/A")
            self.assertEqual(bonds[0]["Status (5Y)"], "Nicht verfügbar")
            self.assertNotEqual(bonds[0]["2Y Rendite"], "N/A")
        rows = [dict(self.base, Währung="EUR", Quelle=DE)]
        bonds = bond_table(rows)
        prepare(bonds, rows, self.now, lambda day, now: {5: 2.99, 10: 3.12})
        self.assertFalse(prepare(bonds, rows, self.now, lambda day, now: {}))
        self.assertEqual(bonds[0]["10Y minus 2Y"], "N/A")
        self.assertEqual(bonds[0]["Quelle 5Y"], "N/A")

    def test_eur_and_jpy_allow_only_matching_optional_identifiers(self):
        from pair_comparison import observation_reading
        from official_yields import JAPAN_MOF_CURRENT_URL
        from yield_panel import DE
        for code,source,series,url in (
            ("JPY","Japan MOF 2Y constant maturity","2Y",JAPAN_MOF_CURRENT_URL),
            ("EUR",DE,"BBSSY.D.REN.EUR.A610.000000WT0202.A",
             "https://api.statistiken.bundesbank.de/rest/data/BBSSY/D.REN.EUR.A610.000000WT0202.A")):
            for sid in (None,series,"5Y"):
                obs = dict(source=source, source_url=url, series_id=sid, frequency="daily",
                           date="2026-12-15", yield_2y=3., unit="percent per annum")
                reading = observation_reading(code,"Geldpolitik",obs,self.now)
                self.assertEqual(reading is not None, sid!="5Y")
