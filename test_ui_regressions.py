"""Render the real Streamlit app offline, in a disposable copy of its data."""
import ast
import copy
import os
from pathlib import Path
import shutil
import tempfile
import unittest
from unittest.mock import patch

import requests
import numpy as np
from streamlit.testing.v1 import AppTest


def rendered_tables(app):
    """Read semantic HTML output, including the complete text inside fixed cells."""
    from html.parser import HTMLParser
    import pandas as pd
    class TableParser(HTMLParser):
        def __init__(self):
            super().__init__(); self.rows=[]; self.row=None; self.cell=None
        def handle_starttag(self, tag, attrs):
            if tag == 'tr': self.row=[]
            elif tag in ('td','th'): self.cell=''
            elif tag == 'br' and self.cell is not None: self.cell+=' '
        def handle_data(self, data):
            if self.cell is not None: self.cell+=data
        def handle_endtag(self, tag):
            if tag in ('td','th') and self.cell is not None:
                self.row.append(self.cell); self.cell=None
            elif tag == 'tr' and self.row is not None:
                self.rows.append(self.row); self.row=None
    result=[]
    for element in app.markdown:
        if 'class="fx-data-table' in element.value:
            parser=TableParser(); parser.feed(element.value)
            if parser.rows: result.append(pd.DataFrame(parser.rows[1:], columns=parser.rows[0]))
    return result

def rendered_records(app):
    from html.parser import HTMLParser
    import pandas as pd
    class RecordsParser(HTMLParser):
        def __init__(self):
            super().__init__()
            self.rows = []; self.row = None; self.field = None; self.depth = 0
        def handle_starttag(self, tag, attrs):
            attrs = dict(attrs)
            if tag == 'article':
                self.row = {}
            if 'data-field' in attrs:
                self.field = attrs['data-field']; self.depth = 1
                self.row[self.field] = ''
            elif self.field is not None and tag not in ('br', 'img', 'hr'):
                self.depth += 1
        def handle_data(self, data):
            if self.field is not None:
                self.row[self.field] += data
        def handle_endtag(self, tag):
            if self.field is not None:
                self.depth -= 1
                if self.depth == 0:
                    self.field = None
            if tag == 'article':
                self.rows.append(self.row); self.row = None
    result = []
    for element in app.markdown:
        if 'class="fx-record-list"' in element.value:
            parser = RecordsParser(); parser.feed(element.value)
            result.append(pd.DataFrame(parser.rows))
    return result


def table_markup(ui):
    return next(call.args[0] for call in reversed(ui.markdown.call_args_list)
                if 'class="fx-record-list"' in call.args[0])


class UIRegressions(unittest.TestCase):
    def test_all_tabs_and_invalid_pair_render_without_sources_or_history_writes(self):
        root = Path(__file__).resolve().parent
        original_history = (root / 'live_signals.json').read_bytes()
        original_cwd = Path.cwd()
        with tempfile.TemporaryDirectory(prefix='fx-ui-test-') as temporary:
            for file in root.iterdir():
                # Keep local app imports available even in an isolated test run.
                if file.is_file() and file.suffix in {'.py', '.json'}:
                    shutil.copy2(file, Path(temporary, file.name))
            try:
                os.chdir(temporary)
                with patch.dict(os.environ, {'DASHBOARD_OPERATOR_PASSWORD': 'fixture-operator-password-2026',
                                             'FRED_API_KEY': 'fixture-provider-key-not-a-credential'}), \
                     patch('requests.sessions.Session.request', side_effect=requests.ConnectionError('Offline UI test')), \
                     patch('urllib.request.urlopen', side_effect=OSError('Offline UI test')):
                    app = AppTest.from_file(str(Path(temporary, 'app.py')), default_timeout=45).run()
                    self.assertEqual(len(app.exception), 0, [e.message for e in app.exception])
                    self.assertEqual(len(app.tabs), 22)  # 13 main tabs and 9 sub-tabs.
                    self.assertEqual(len(app.dataframe), 0)
                    import json
                    charts = app.get('plotly_chart')
                    self.assertIn(len(charts), (2, 3))
                    if len(charts) == 3:
                        curves = json.loads(charts[2].proto.spec)["data"]
                        self.assertTrue(curves)
                        for trace in curves:
                            self.assertIn(trace["name"], ("USD", "EUR", "JPY"))
                            self.assertEqual(trace["x"], [2, 5, 10])
                            self.assertEqual(len(trace["y"]), 3)
                    for chart in charts:
                        configuration = json.loads(chart.proto.config)
                        specification = json.loads(chart.proto.spec)
                        self.assertFalse(configuration['displayModeBar'])
                        self.assertFalse(configuration['scrollZoom'])
                        self.assertFalse(configuration['doubleClick'])
                        self.assertTrue(specification['layout']['xaxis']['fixedrange'])
                        self.assertTrue(specification['layout']['yaxis']['fixedrange'])
                        self.assertFalse(specification['layout']['dragmode'])
                    ranking = json.loads(charts[0].proto.spec)
                    rates = json.loads(charts[1].proto.spec)
                    self.assertEqual(ranking['layout']['yaxis']['tickangle'], 0)
                    self.assertEqual(rates['layout']['xaxis']['tickangle'], 0)
                    self.assertEqual(rates['data'][0]['x'], ['USD','EUR','GBP','CHF','CAD','AUD','NZD','JPY'])
                    sidebar_rates = next(frame for frame in rendered_records(app)
                                         if 'Aktueller Live-Zins' in frame.columns).set_index('Currency')
                    # Currency headings also include the country name in a small tag.
                    self.assertEqual(set(sidebar_rates.index.str[:3]), set(rates['data'][0]['x']))
                    self.assertTrue(sidebar_rates['Leitzinsstatus'].str.strip().ne('').all())
                    self.assertFalse(sidebar_rates['Leitzinsstatus'].str.contains('CanDeal|2J-Rendite').any())
                    self.assertGreater(len(rendered_records(app)), 10)
                    self.assertEqual(rendered_tables(app), [])
                    self.assertTrue(all("<table" not in element.value for element in app.markdown))
                    pair_metrics = [metric for metric in app.metric
                                    if metric.label in ('BASE CORE Score', 'QUOTE CORE Score')]
                    self.assertEqual([metric.label for metric in pair_metrics],
                                     ['BASE CORE Score', 'QUOTE CORE Score'])
                    self.assertTrue(all(metric.delta == '' for metric in pair_metrics))
                    core_only_labels = [element.value for element in app.markdown
                                        if element.value.startswith('- Score (nur CORE; Context nicht geprüft):')]
                    self.assertEqual(len(core_only_labels), 2)
                    history = next(frame for frame in rendered_records(app)
                                   if 'Einzelstatus (gespeichert)' in frame.columns)
                    self.assertIn('CORE-Abdeckung (gespeichert)', history.columns)
                    self.assertIn('Collectorabschluss (gespeichert)', history.columns)
                    self.assertIn('Freigabeprüfung (gespeichert)', history.columns)
                    self.assertIn('Modellversion', history.columns)
                    self.assertIn('Sperrhinweise (gespeichert)', history.columns)
                    bond_table = next(frame for frame in rendered_records(app) if '2Y Rendite' in frame.columns)
                    unavailable = bond_table[bond_table['2Y Rendite'] == 'N/A']
                    self.assertGreater(len(unavailable), 0)
                    for horizon in ('1W', '1M'):
                        for field in (f'Veränderung {horizon} (2Y)', f'Vergleichstag {horizon}'):
                            self.assertTrue(field not in unavailable or unavailable[field].isna().all())
                    self.assertTrue(unavailable["Datenhinweis"].str.contains("Keine bestätigte").all())
                    self.assertEqual(Path('live_signals.json').read_bytes(), original_history)
                    self.assertNotIn('API-Konfiguration', [e.label for e in app.sidebar.get('expander')])
                    self.assertNotIn('Zugangsdaten sicher hinterlegen', [e.label for e in app.sidebar.get('expander')])
                    self.assertFalse(any('API / Datenquelle' in frame.columns for frame in rendered_records(app)))
                    app.sidebar.text_input[0].set_value('incorrect-operator-password-2026')
                    app.button(key='operator_login_submit').click().run()
                    self.assertEqual(len(app.exception), 0, [e.message for e in app.exception])
                    self.assertNotIn('API-Konfiguration', [e.label for e in app.sidebar.get('expander')])
                    self.assertNotIn('Zugangsdaten sicher hinterlegen', [e.label for e in app.sidebar.get('expander')])
                    self.assertFalse(any('API / Datenquelle' in frame.columns for frame in rendered_records(app)))
                    app.sidebar.text_input[0].set_value('fixture-operator-password-2026')
                    app.button(key='operator_login_submit').click().run()
                    self.assertEqual(len(app.exception), 0, [e.message for e in app.exception])
                    self.assertIn('API-Konfiguration', [e.label for e in app.sidebar.get('expander')])
                    self.assertIn('Zugangsdaten sicher hinterlegen', [e.label for e in app.sidebar.get('expander')])
                    self.assertEqual(sum('API / Datenquelle' in frame.columns for frame in rendered_records(app)), 1)
                    configuration = '\n'.join(element.value for element in app.sidebar.markdown)
                    self.assertIn('FRED_API_KEY: Konfiguriert, Verbindung ungeprüft', configuration)
                    self.assertNotIn('fixture-provider-key-not-a-credential', configuration)
                    for inactive in ('NEWSAPI_KEY', 'NEWSDATA_API_KEY', 'APIFREAKS_API_KEY'):
                        self.assertNotIn(inactive, configuration)
                    self.assertEqual(Path('live_signals.json').read_bytes(), original_history)
                    self.assertFalse(any(t.key == 'operator_password' for t in app.sidebar.text_input))
                    self.assertNotIn('operator_password', app.session_state)
                    self.assertTrue(app.button(key='save_m_cot_btn_new').disabled)
                    for key in ('cot_m_curr_new', 'cot_m_pos_new'):
                        self.assertIsNone(app.selectbox(key=key).value)
                    for key in ('cot_m_net_new', 'cot_m_perc_new'):
                        self.assertIsNone(app.number_input(key=key).value)
                    self.assertIsNone(app.date_input(key='cot_m_date_new').value)
                    from datetime import datetime, timezone
                    app.selectbox(key='cot_m_curr_new').set_value('USD')
                    app.selectbox(key='cot_m_pos_new').set_value('Neutral')
                    app.date_input(key='cot_m_date_new').set_value(datetime.now(timezone.utc).date())
                    app.text_input(key='cot_m_source_new').set_value('https://example.org/cot')
                    app.number_input(key='cot_m_net_new').set_value(0).run()
                    self.assertTrue(app.button(key='save_m_cot_btn_new').disabled)
                    app.number_input(key='cot_m_perc_new').set_value(0.0).run()
                    self.assertFalse(app.exception)
                    self.assertFalse(app.button(key='save_m_cot_btn_new').disabled)
                    app.checkbox(key='emergency_manual_rates_override').check().run()
                    self.assertFalse(app.exception)
                    self.assertEqual(len(app.sidebar.number_input), 8)
                    self.assertTrue(all(field.value is None for field in app.sidebar.number_input))
                    app.number_input(key='manual_rate_USD').set_value(0.0).run()
                    self.assertFalse(app.exception)
                    manual_chart = json.loads(app.get('plotly_chart')[1].proto.spec)['data'][0]
                    self.assertEqual(manual_chart['customdata'].count('MANUAL OVERRIDE'), 1)
                    self.assertEqual(manual_chart['customdata'][0], 'MANUAL OVERRIDE')
                    self.assertEqual(manual_chart['text'][0], '0.00%')
                    app.button(key='operator_logout').click().run()
                    self.assertEqual(app.sidebar.text_input[0].value, '')
                    self.assertEqual(len(app.exception), 0, [e.message for e in app.exception])
                    self.assertNotIn('API-Konfiguration', [e.label for e in app.sidebar.get('expander')])
                    self.assertNotIn('Zugangsdaten sicher hinterlegen', [e.label for e in app.sidebar.get('expander')])
                    self.assertFalse(any('API / Datenquelle' in frame.columns for frame in rendered_records(app)))
                    Path('.policy_rates_cache.json').write_text('{}')
                    app.sidebar.selectbox[1].set_value('USD').run()
                    self.assertEqual(len(app.exception), 0, [e.message for e in app.exception])
                    self.assertEqual(Path('live_signals.json').read_bytes(), original_history)
            finally:
                os.chdir(original_cwd)
        self.assertEqual((root / 'live_signals.json').read_bytes(), original_history)


class CurrencyHistoryDisplay(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        source = Path(__file__).with_name('app.py')
        names = {'finite_number', 'format_score', 'currency_snapshot_history_row'}
        functions = [node for node in ast.parse(source.read_text()).body
                     if isinstance(node, ast.FunctionDef) and node.name in names]
        assert {node.name for node in functions} == names
        namespace = {'np': np}
        exec(compile(ast.Module(body=functions, type_ignores=[]), str(source), 'exec'), namespace)
        cls.render = staticmethod(namespace['currency_snapshot_history_row'])

    def test_partial_snapshot_shows_saved_quality_and_provenance_without_mutation(self):
        snapshot = {'currency': 'USD', 'date': '2026-10-12', 'core_score': 0,
                    'core_status': 'VALID', 'data_quality': 80, 'missing_factors': ['PMI'],
                    'model_version': 'CORE_V2_8_2026_09',
                    'collector_completed_at': '2026-10-12T22:37:32+00:00',
                    'eligibility_checked_at': '2026-10-12T22:37:34+00:00',
                    'factor_scores': {'Inflation': 0, 'PMI': None},
                    'observations': {'PMI': {'_display_status': 'Gesperrt: Freigabe fehlt'}}}
        original = copy.deepcopy(snapshot)
        row = self.render('CURR_USD', snapshot)
        self.assertEqual(row['BASE CORE'], '+0.0')
        self.assertEqual(row['CORE-Abdeckung (gespeichert)'], '80%')
        self.assertEqual(row['Einzelstatus (gespeichert)'], 'VALID')
        self.assertEqual(row['Fehlende Faktoren'], 'PMI')
        self.assertIn('Gesperrt: Freigabe fehlt', row['Sperrhinweise (gespeichert)'])
        self.assertEqual(row['Inflation (20%)'], '+0.0')
        self.assertEqual(row['PMI (20%)'], 'N/A')
        self.assertEqual(row['Collectorabschluss (gespeichert)'], snapshot['collector_completed_at'])
        self.assertEqual(row['Freigabeprüfung (gespeichert)'], snapshot['eligibility_checked_at'])
        self.assertEqual(snapshot, original)

    def test_legacy_unknown_metadata_is_not_complete_or_valid(self):
        row = self.render('old', {'metadata': {'date': '2020-01-01', 'currency': 'EUR'},
                                  'score': 12.5, 'factors': {'GDP': -2}})
        self.assertEqual(row['Währung'], 'EUR')
        self.assertEqual(row['BASE CORE'], '+12.5')
        self.assertEqual(row['GDP (5%)'], '-2.0')
        self.assertEqual(row['Geldpolitik (35%)'], 'N/A')
        for field in ('CORE-Abdeckung (gespeichert)', 'Einzelstatus (gespeichert)',
                      'Fehlende Faktoren', 'Sperrhinweise (gespeichert)', 'Modellversion',
                      'Collectorabschluss (gespeichert)', 'Freigabeprüfung (gespeichert)'):
            self.assertEqual(row[field], 'Unbekannt', field)

    def test_only_confirmed_context_and_legacy_inflation_time_reach_csv(self):
        import csv
        import hashlib
        import io
        import json
        from dashboard_ui import table_csv
        from signal_history import public_history, _annotate_checks
        from test_signal_history import CURR, DAY, NOW, PRIVATE, currency

        label = "Inflationsprüfung aus Altbestand (UTC)"
        for code in ("GBP", "CAD"):
            key = CURR.replace("USD", code)
            record = currency(("Geldpolitik", "PMI"))
            record.update(currency=code, regime="Context nicht geprüft")
            record["observations"]["Inflation"].update(needs_hourly_check=True, value=2.1)
            raw = json.dumps(record, sort_keys=True, separators=(",", ":")).encode()
            fingerprint = hashlib.sha256(raw).hexdigest()
            stamp = DAY + "T17:59:59.123456+00:00"

            def projected(source):
                records = {key:source}
                rows = public_history(records, NOW)[0]
                _annotate_checks(rows, records, {fingerprint:stamp})
                return rows[0][1]

            view = projected(record)
            row = self.render(key, view)
            self.assertEqual(row["Regime"], "Context nicht geprüft")
            self.assertEqual(row[label], stamp)
            encoded = table_csv([row]).decode("utf-8-sig")
            self.assertNotIn(PRIVATE, encoded)
            exported = next(csv.DictReader(io.StringIO(encoded)))
            self.assertEqual(exported[label], stamp)
            self.assertEqual(exported["Regime"], "Context nicht geprüft")
            # A field in the source is not independent proof, even if it is valid ISO.
            self.assertEqual(self.render(key, projected(dict(record, archived_inflation_check=stamp)))[label], "—")
            for changes in (dict(regime=PRIVATE), dict(regime="Normal"), dict(regime=None),
                            dict(regime="Context nicht geprüft " + PRIVATE), dict(correction_score=0)):
                reduced = projected(dict(record, **changes))
                self.assertNotIn(PRIVATE, json.dumps(reduced))
                self.assertEqual(self.render(key, reduced)["Regime"], "Unbekannt")
                self.assertEqual(self.render(key, reduced)[label], "—")
            for changes in (dict(archived_inflation_check=PRIVATE),
                            dict(archived_inflation_check=DAY+"T18:00:00.001Z"),
                            dict(archived_inflation_check=DAY+"T17:00:01Z"),
                            dict(currency="USD"), dict(hourly_without_timestamp=["Inflation"]),
                            dict(missing_factors=["Inflation"])):
                self.assertEqual(self.render(key, dict(view, **changes))[label], "—")

    def test_explicit_missing_core_never_uses_other_score(self):
        row = self.render('partial', {'core_score': None, 'score': 99, 'total_score': 100,
                                      'data_quality': 0, 'missing_factors': []})
        self.assertEqual(row['BASE CORE'], 'N/A')
        self.assertEqual(row['CORE-Abdeckung (gespeichert)'], '0%')
        self.assertEqual(row['Fehlende Faktoren'], 'Keine laut Aufzeichnung')
        unknown = self.render('legacy', {'missing_factors': []})
        self.assertEqual(unknown['Fehlende Faktoren'], 'Keine laut Aufzeichnung')
        self.assertEqual(unknown['CORE-Abdeckung (gespeichert)'], 'Unbekannt')
        self.assertEqual(unknown['Einzelstatus (gespeichert)'], 'Unbekannt')

    def test_invalid_quality_and_factor_values_stay_unknown_or_missing(self):
        for invalid in (True, False, float('nan'), float('inf'), -1, 101, 'bad', {}, []):
            with self.subTest(value=invalid):
                row = self.render('bad', {'data_quality': invalid,
                                         'factor_scores': {'PMI': invalid}})
                self.assertEqual(row['CORE-Abdeckung (gespeichert)'], 'Unbekannt')
                if not isinstance(invalid, (int, float)) or isinstance(invalid, bool) or not np.isfinite(invalid):
                    self.assertEqual(row['PMI (20%)'], 'N/A')

    def test_malformed_nested_metadata_does_not_claim_no_missing_factors(self):
        for invalid in (None, 'PMI', {}, ['PMI', None], ['']):
            with self.subTest(value=invalid):
                row = self.render('bad', {'metadata': [], 'factors': [], 'factor_scores': 'bad',
                                         'missing_factors': invalid, 'observations': []})
                self.assertEqual(row['Fehlende Faktoren'], 'Unbekannt')
                self.assertEqual(row['Sperrhinweise (gespeichert)'], 'Unbekannt')
                self.assertEqual(row['PMI (20%)'], 'N/A')




class DashboardAppearanceTests(unittest.TestCase):
    def test_theme_links_preserve_origin_path_and_pair_without_old_theme_options(self):
        from dashboard_ui import theme_url
        from urllib.parse import urlsplit, parse_qs
        url = theme_url('https://example.streamlit.app/~/+/?fx_base=JPY&fx_quote=CHF&embed_options=dark_theme#source', 'light')
        parts = urlsplit(url)
        self.assertEqual(parts.netloc, 'example.streamlit.app')
        self.assertEqual(parts.path, '/~/+/')
        self.assertEqual(parts.fragment, 'source')
        params = parse_qs(parts.query)
        self.assertEqual(params['fx_base'], ['JPY'])
        self.assertEqual(params['fx_quote'], ['CHF'])
        self.assertEqual(params['embed_options'], ['show_toolbar', 'show_padding', 'light_theme'])

    def test_header_uses_accessible_theme_links_and_current_pair(self):
        from dashboard_ui import render_header
        from unittest.mock import Mock
        ui = Mock()
        ui.context.url = 'https://example.streamlit.app/?fx_base=USD'
        render_header(ui, 'CAD', 'JPY')
        markup = ui.markdown.call_args.args[0]
        self.assertEqual(markup.count('target="_blank"'), 2)
        self.assertNotIn('target="_self"', markup)
        self.assertNotIn('target="_top"', markup)
        self.assertEqual(markup.count('rel="noopener noreferrer"'), 2)
        self.assertIn('fx_base=CAD', markup)
        self.assertIn('fx_quote=JPY', markup)
        self.assertIn('aria-label="Helle Darstellung (neuer Tab)"', markup)
        self.assertIn('aria-label="Dunkle Darstellung (neuer Tab)"', markup)
        self.assertNotIn('fx_base=USD', markup)

    def test_status_colors_remain_legible_on_main_and_sidebar_surfaces(self):
        import re
        from unittest.mock import Mock
        from dashboard_ui import render_header

        def channels(value):
            return [int(value[i:i + 2], 16) / 255 for i in (0, 2, 4)]

        def luminance(rgb):
            linear = [v / 12.92 if v <= .04045 else ((v + .055) / 1.055) ** 2.4 for v in rgb]
            return sum(c * weight for c, weight in zip(linear, (.2126, .7152, .0722)))

        ui = Mock()
        for theme, surfaces in [('light', ('fafafa', 'edeef0')), ('dark', ('0b0c0d', '181a1d'))]:
            ui.context.theme.type = theme
            render_header(ui)
            palette = dict(re.findall(r'--fx-(\w+):#([0-9a-f]{6});', ui.markdown.call_args.args[0]))
            for role in ('muted', 'good', 'amber', 'red'):
                ink = channels(palette[role])
                for surface in surfaces:
                    for opacity in (0, .08, .10):
                        with self.subTest(theme=theme, role=role, surface=surface, opacity=opacity):
                            background = [v * (1 - opacity) + c * opacity
                                          for v, c in zip(channels(surface), ink)]
                            a, b = sorted((luminance(ink), luminance(background)))
                            self.assertGreaterEqual((b + .05) / (a + .05), 4.5)

    def test_bias_card_remains_a_single_html_block_with_missing_or_valid_signal(self):
        from unittest.mock import Mock
        tree = ast.parse(Path(__file__).with_name('app.py').read_text())
        function = next(node for node in tree.body if isinstance(node, ast.FunctionDef)
                        and node.name == 'render_bias_box')
        ui = Mock()
        namespace = {'st': ui}
        exec(compile(ast.Module(body=[function], type_ignores=[]), '<bias-card>', 'exec'), namespace)
        for value, signal, expected in ((None, 'INSUFFICIENT DATA', 'INSUFFICIENT DATA'),
                                        (42.5, 'SB', 'STRONG BUY')):
            with self.subTest(signal=signal):
                namespace['render_bias_box'](value, 'USD', 'EUR', None, None, signal)
                markup = ui.markdown.call_args.args[0]
                # Blank lines inside multiline style attributes terminate Markdown's
                # HTML block and expose CSS as code instead of drawing the card.
                self.assertNotIn('\n', markup)
                self.assertTrue(markup.startswith('<div class="fx-bias"'))
                self.assertIn(expected, markup)
                self.assertIn('N/A' if value is None else '+42.5', markup)
                self.assertNotIn('#0c0c0e', markup)

    def test_new_overview_hides_unqualified_values_and_escapes_periods(self):
        from dashboard_ui import render_overview
        from unittest.mock import Mock
        overview = []
        rows = []
        for currency in ('USD', 'EUR'):
            item = {'Währung': currency, 'Faktoren': '4/5', 'Gewichtete CORE-Abdeckung': '80%'}
            for factor, label in [('Geldpolitik','2J-Rendite (%)'), ('Inflation','Inflation (% zum Vorjahr)'),
                                  ('Arbeitsmarkt','Arbeitslosenquote (%)'), ('PMI','PMI (Index)'),
                                  ('GDP','Reales GDP (% zum Vorjahr)')]:
                item[label] = '—' if factor == 'PMI' else '3.50 · <img src=x onerror=alert(1)>'
                rows.append({'Währung':currency,'Faktor':factor,'Status':'Gesperrt' if factor=='PMI' else 'Verfügbar',
                             'Veröffentlichungsstatus':'Amtlich vorläufig' if factor=='Inflation' else 'Keine Vorläufigkeitskennzeichnung gemeldet'})
            overview.append(item)
        original = copy.deepcopy((overview, rows))
        ui = Mock()
        render_overview(ui, overview, rows, 'USD', 'EUR')
        markup = ui.markdown.call_args.args[0]
        self.assertIn('Signal gesperrt', markup)
        self.assertIn('fx-provisional', markup)
        self.assertIn(' vorl.</span>', markup)
        self.assertIn('&lt;img', markup)
        self.assertNotIn('<img', markup)
        self.assertEqual((overview, rows), original)
        ui.dataframe.assert_not_called()


    def test_locked_chart_preserves_values_zero_missing_source_and_original_figure(self):
        import plotly.graph_objects as go
        from unittest.mock import Mock
        from dashboard_ui import render_chart
        figure = go.Figure(go.Bar(x=['USD','CHF','NZD'], y=[4.5, 0.0, None],
                                 customdata=['official','official zero','missing'],
                                 hovertemplate='Quelle: %{customdata}<extra></extra>'))
        original = figure.to_json()
        ui = Mock()
        render_chart(ui, figure, config={'displayModeBar':True, 'scrollZoom':True})
        rendered = ui.plotly_chart.call_args.args[0]
        self.assertEqual(tuple(rendered.data[0].y), (4.5, 0.0, None))
        self.assertEqual(tuple(rendered.data[0].customdata), ('official','official zero','missing'))
        self.assertEqual(rendered.data[0].hovertemplate, figure.data[0].hovertemplate)
        self.assertEqual(figure.to_json(), original)
        self.assertTrue(rendered.layout.xaxis.fixedrange)
        self.assertTrue(rendered.layout.yaxis.fixedrange)
        self.assertFalse(rendered.layout.dragmode)
        self.assertFalse(rendered.layout.legend.itemclick)
        self.assertFalse(rendered.layout.legend.itemdoubleclick)
        config = ui.plotly_chart.call_args.kwargs['config']
        self.assertFalse(config['displayModeBar'])
        self.assertFalse(config['scrollZoom'])
        self.assertFalse(config['doubleClick'])
        self.assertFalse(config['editable'])


class ApprovedTableTests(unittest.TestCase):
    def test_csv_quotes_formula_text_including_headers_after_cleaning(self):
        import csv
        import pandas as pd
        from io import StringIO
        from dashboard_ui import table_csv
        markers = ["=1+2", " +1+2", "-1+2", "@label", "\t=1", "\ufeff=1", "＝1+1",
                   "🟢 =1", "＋1+2", "\u200b=1", "－1+2", "＠name"]
        literals = ["-1", "+0.0", "-1,23 %", "+2.3%", "-0.80 σ", "A\nB", "a,b"]
        frame = pd.DataFrame({"=head": pd.Categorical(markers + literals)})
        before = frame.copy(deep=True)
        result = list(csv.reader(StringIO(table_csv(frame).decode("utf-8-sig"))))
        self.assertEqual(result[0],["'=head"])
        self.assertTrue(all(r[0].startswith("'") for r in result[1:1+len(markers)]))
        self.assertEqual([r[0] for r in result[-len(literals):]],literals)
        pd.testing.assert_frame_equal(frame,before)

    def test_operator_csv_is_only_prepared_on_click(self):
        from unittest.mock import MagicMock, patch
        from dashboard_ui import render_table
        ui = MagicMock()
        with patch("dashboard_ui.table_csv", return_value=b"synthetic") as export:
            render_table(ui, [{"Wert": 0}], key="private", defer_download=True)
            export.assert_not_called()
            self.assertEqual(ui.download_button.call_args.kwargs["data"](), b"synthetic")
            export.assert_called_once()

    def test_table_escapes_cells_headers_and_preserves_complete_input(self):
        import pandas as pd
        from unittest.mock import MagicMock
        from dashboard_ui import render_table
        frame = pd.DataFrame({'Währung':['USD'], '<img src=x>':['<script>bad()</script>'],
                              'Quelle':['https://example.test/?x=<unsafe>'], 'Wert':[0.0]})
        original=frame.copy(deep=True); ui=MagicMock()
        render_table(ui,frame,title='Quellen <test>',key='escape')
        markup=table_markup(ui)
        self.assertNotIn('<script>',markup); self.assertNotIn('<img',markup)
        self.assertIn('&lt;script&gt;',markup); self.assertIn('&lt;img',markup)
        self.assertIn('0.0',markup); self.assertIn('US-Dollar',markup)
        self.assertIn('Quellen &lt;test&gt;',markup)
        ui.dataframe.assert_not_called()
        pd.testing.assert_frame_equal(frame,original)
        self.assertEqual(ui.download_button.call_args.kwargs['data'].decode('utf-8-sig'), frame.to_csv(index=False))

    def test_zero_missing_and_decorations_do_not_change_status_words(self):
        from unittest.mock import MagicMock
        from dashboard_ui import render_table
        ui=MagicMock(); rows=[{'Währung':'🇺🇸 USD','Wert':0,'Status':'🟢 FRESH'},
                             {'Währung':'EUR','Wert':None,'Status':'🔴 UNAVAILABLE'}]
        original=copy.deepcopy(rows); render_table(ui,rows,key='missing'); markup=table_markup(ui)
        for word in ('FRESH','UNAVAILABLE','fx-unavailable','fx-table-status-warning','0.0</strong>'):
            self.assertIn(word,markup)
        self.assertNotIn('🇺🇸',markup); self.assertNotIn('🟢',markup)
        self.assertEqual(rows,original); ui.dataframe.assert_not_called()
        csv=ui.download_button.call_args.kwargs['data'].decode('utf-8-sig')
        self.assertIn('USD,0.0,FRESH',csv); self.assertIn('EUR,,UNAVAILABLE',csv)

    def test_pagination_retains_all_rows_for_export(self):
        from unittest.mock import MagicMock
        from dashboard_ui import render_table
        ui=MagicMock(); ui.selectbox.return_value=2
        rows=[{'Datensatz':i,'Quelle':'Originalquelle '+str(i)} for i in range(120)]
        render_table(ui,rows,title='Historie',key='pagination',page_size=50)
        markup=table_markup(ui)
        self.assertIn('Originalquelle 100',markup); self.assertIn('Originalquelle 119',markup)
        self.assertNotIn('Originalquelle 99<',markup)
        self.assertTrue(any('Zeilen 101–120 von 120' in call.args[0] for call in ui.caption.call_args_list))
        csv=ui.download_button.call_args.kwargs['data'].decode('utf-8-sig')
        self.assertEqual(len(csv.splitlines()),121)
        ui.dataframe.assert_not_called()

    def test_all_columns_and_long_metadata_remain_accessible(self):
        from unittest.mock import MagicMock
        from dashboard_ui import render_table
        ui=MagicMock(); rows=[{f'Feld {i}':'Wert '+str(i) for i in range(30)}]
        rows[0]['Veröffentlichungsbeleg']='Zeile eins\nZeile zwei'
        render_table(ui,rows,key='wide'); markup=table_markup(ui)
        for word in ('Feld 29','Wert 29','Zeile eins<br>Zeile zwei','aria-label=','data-field=','fx-record-facts'):
            self.assertIn(word,markup)
        details=ui.markdown.call_args.args[0]
        self.assertIn('class="fx-row-details"',details)
        self.assertIn('Zeile eins<br>Zeile zwei',details)
        self.assertIn('Feld 29',details); ui.dataframe.assert_not_called()

    def test_plain_text_preserves_numbers_and_status_words(self):
        from dashboard_ui import plain_text
        self.assertEqual(plain_text('🟢 VERIFIED'),'VERIFIED')
        self.assertEqual(plain_text('🇯🇵 JPY'),'JPY')
        self.assertEqual(plain_text('Risk-Off 🛡️'),'Risk-Off')
        self.assertEqual(plain_text('0️⃣'),'0')
        self.assertEqual(plain_text('−1.25 % → +0.00 %'),'−1.25 % → +0.00 %')
        self.assertIsNone(plain_text(None)); self.assertEqual(plain_text(0),0)

    def test_export_copy_preserves_categories_and_numbers(self):
        import pandas as pd
        from dashboard_ui import _export_table_data
        original=pd.DataFrame({'Status':pd.Categorical(['🟢 FRESH','🔴 UNAVAILABLE']),'Wert':[0.0,-1.25]})
        before=original.copy(deep=True); displayed=_export_table_data(original)
        self.assertEqual(displayed['Status'].tolist(),['FRESH','UNAVAILABLE'])
        self.assertEqual(displayed['Wert'].tolist(),[0.0,-1.25])
        pd.testing.assert_frame_equal(original,before)

    def test_real_streamlit_filter_pagination_details_without_native_grid(self):
        code=("import streamlit as st\nfrom dashboard_ui import render_table\n"
              "rows=[{'Datensatz':i,'Quelle':'Originalquelle '+str(i)} for i in range(120)]\n"
              "render_table(st,rows,title='Historie',key='actual',page_size=50)\n")
        app=AppTest.from_string(code).run()
        self.assertEqual(len(app.exception),0); self.assertEqual(len(app.dataframe),0)
        next(widget for widget in app.selectbox if widget.key=='actual_page').set_value(2).run()
        self.assertEqual(len(app.exception),0)
        markup=next(item.value for item in app.markdown if 'class="fx-record-list"' in item.value)
        self.assertIn('Originalquelle 100',markup); self.assertIn('Originalquelle 119',markup)
        next(widget for widget in app.selectbox if widget.key=='actual_details_2').set_value(19).run()
        self.assertIn('Originalquelle 119',app.markdown[-1].value)
        next(widget for widget in app.text_input if widget.key=='actual_search').set_value('Originalquelle 119').run()
        frame=rendered_records(app)[0]
        self.assertEqual(len(frame),1); self.assertEqual(frame.iloc[0]['Datensatz'],'119')
        self.assertEqual(len(app.dataframe),0); self.assertEqual(len(app.exception),0)

    def test_empty_and_duplicate_column_names_do_not_fail(self):
        import pandas as pd
        from unittest.mock import MagicMock
        from dashboard_ui import render_table
        ui=MagicMock(); render_table(ui,[],key='empty')
        self.assertIn('Keine Einträge',table_markup(ui))
        render_table(ui,pd.DataFrame([[0,1]],columns=['Wert','Wert']),key='duplicates')
        markup=table_markup(ui)
        self.assertIn('>0</h4>',markup); self.assertIn('>1</strong>',markup)

    def test_literal_search_and_stable_numeric_sort_preserve_input(self):
        import pandas as pd
        from dashboard_ui import table_view
        frame=pd.DataFrame({'Wert':['10%','2%','N/A','2%'],'Quelle':['a[1]','b','c','d']},index=[3,3,1,7])
        original=frame.copy(deep=True)
        self.assertEqual(table_view(frame,query='[1]').index.tolist(),[3])
        self.assertEqual(table_view(frame,sort_index=0)['Quelle'].tolist(),['b','d','a[1]','c'])
        self.assertEqual(table_view(frame,sort_index=0,descending=True)['Quelle'].tolist(),['a[1]','b','d','c'])
        pd.testing.assert_frame_equal(frame,original)

    def test_search_finds_full_metadata_and_export_remains_complete(self):
        import pandas as pd
        from io import StringIO
        from dashboard_ui import table_view, table_csv
        frame = pd.DataFrame({'Währung': ['USD', 'EUR'], 'Wert': [0.0, None],
                              'Quelle': ['Langer Nachweis ' * 60 + 'Originalbeleg', 'Andere Quelle']})
        original = frame.copy(deep=True)
        self.assertEqual(table_view(frame, query='Originalbeleg')['Währung'].tolist(), ['USD'])
        self.assertEqual(table_view(frame, query='us-dollar')['Währung'].tolist(), ['USD'])
        exported = pd.read_csv(StringIO(table_csv(frame).decode('utf-8-sig')))
        pd.testing.assert_frame_equal(exported, original)
        pd.testing.assert_frame_equal(frame, original)

    def test_compact_sidebar_keeps_key_value_and_complete_details_export(self):
        import pandas as pd
        from io import StringIO
        from unittest.mock import MagicMock
        from dashboard_ui import render_table
        frame = pd.DataFrame({'Currency': ['CHF'], 'Central Bank': ['SNB'],
                              'Policy Instrument': ['SNB Policy Rate'], 'Aktueller Live-Zins': ['0.00%'],
                              'Verification Status': ['VERIFIED'], 'Source': ['Amtlicher vollständiger Nachweis']})
        before = frame.copy(deep=True)
        ui = MagicMock()
        render_table(ui, frame, key='compact', display_columns=(0, 3))
        markup = table_markup(ui)
        self.assertIn('fx-record-list', markup)
        self.assertNotIn('<table', markup)
        self.assertIn('Live-Zins', markup)
        self.assertIn('0.00%', markup)
        self.assertNotIn('Amtlicher vollständiger Nachweis', markup)
        self.assertIn('Amtlicher vollständiger Nachweis', ui.markdown.call_args.args[0])
        self.assertIn('VERIFIED', ui.markdown.call_args.args[0])
        exported = pd.read_csv(StringIO(ui.download_button.call_args.kwargs['data'].decode('utf-8-sig')))
        pd.testing.assert_frame_equal(exported, before)
        pd.testing.assert_frame_equal(frame, before)
        ui.dataframe.assert_not_called()

    def test_real_compact_sidebar_renders_currency_and_value_without_grid(self):
        code = ("import streamlit as st\nfrom dashboard_ui import CSS, render_table\n"
                "st.markdown(CSS, unsafe_allow_html=True)\n"
                "with st.sidebar:\n"
                "    render_table(st, [{'Währung':'EUR','Perzentil':'5.8%','Quelle':'Vollständiger Beleg'}], key='compact', display_columns=(0,1))\n")
        app = AppTest.from_string(code).run()
        self.assertEqual(len(app.exception), 0)
        self.assertEqual(len(app.dataframe), 0)
        frame = rendered_records(app)[0]
        self.assertEqual(frame.columns.tolist(), ['Währung', 'Perzentil'])
        self.assertEqual(frame.iloc[0]['Perzentil'], '5.8%')
        self.assertIn('Vollständiger Beleg', app.sidebar.markdown[-1].value)

    def test_records_preserve_zero_missing_status_and_complete_metadata_export(self):
        from unittest.mock import MagicMock
        from io import StringIO
        import pandas as pd
        from dashboard_ui import render_table
        original = pd.DataFrame({'Währung': ['CHF', 'NZD'], '2Y Rendite': ['0.00%', 'N/A'],
                                 'Status': ['VERIFIED', 'UNAVAILABLE'],
                                 'Quelle': ['Amtlicher vollständiger Nachweis', '<script>not executable</script>']})
        before = original.copy(deep=True)
        ui = MagicMock()
        render_table(ui, original, key='records', layout='records', display_columns=(0, 1, 2))
        markup = next(c.args[0] for c in ui.markdown.call_args_list if 'class="fx-record-list"' in c.args[0])
        self.assertNotIn('<table', markup)
        self.assertNotIn('fx-fixed-cell', markup)
        for value in ('0.00%', 'N/A', 'UNAVAILABLE', 'CHF', 'NZD'):
            self.assertIn(value, markup)
        self.assertIn('Amtlicher vollständiger Nachweis', ui.markdown.call_args.args[0])
        self.assertNotIn('<script>', ui.markdown.call_args.args[0])
        exported = pd.read_csv(StringIO(ui.download_button.call_args.kwargs['data'].decode('utf-8-sig')), keep_default_na=False)
        pd.testing.assert_frame_equal(exported, before)
        pd.testing.assert_frame_equal(original, before)
        ui.dataframe.assert_not_called()

    def test_real_records_search_shows_matching_values_without_a_table(self):
        code = ("import streamlit as st\nfrom dashboard_ui import render_table\n"
                "render_table(st,[{'Kategorie':'Leitzins','Wert':'0.00%','Quelle':'SNB'},"
                "{'Kategorie':'2Y Yield','Wert':'N/A','Quelle':'Unbekannt'}],key='records',layout='records')\n")
        app = AppTest.from_string(code).run()
        self.assertEqual(len(app.exception), 0)
        self.assertEqual(len(app.dataframe), 0)
        self.assertEqual(rendered_tables(app), [])
        records = rendered_records(app)[0]
        self.assertEqual(records['Wert'].tolist(), ['0.00%', 'N/A'])
        next(w for w in app.text_input if w.key == 'records_search').set_value('SNB').run()
        self.assertEqual(len(app.exception), 0)
        self.assertEqual(rendered_records(app)[0]['Wert'].tolist(), ['0.00%'])

    def test_primary_fields_reorder_view_without_dropping_history_metadata(self):
        from unittest.mock import MagicMock
        from io import StringIO
        import pandas as pd
        from dashboard_ui import render_table
        frame = pd.DataFrame({'Snapshot ID': ['record-' + 'x' * 700], 'Datum': ['2026-12-05'],
                              'Währung': ['USD'], 'BASE CORE': ['+0.0'],
                              'Freigabeprüfung': ['Unbekannt'], 'Quelle': ['Amtlicher vollständiger Beleg']})
        original = frame.copy(deep=True)
        ui = MagicMock()
        render_table(ui, frame, key='history', primary_columns=('Währung', 'BASE CORE'))
        markup = table_markup(ui)
        self.assertLess(markup.index('data-field="Währung"'), markup.index('data-field="BASE CORE"'))
        self.assertIn('record-' + 'x' * 700, markup)
        self.assertIn('Amtlicher vollständiger Beleg', markup)
        self.assertIn('Unbekannt', markup)
        exported = pd.read_csv(StringIO(ui.download_button.call_args.kwargs['data'].decode('utf-8-sig')), keep_default_na=False, dtype=str)
        pd.testing.assert_frame_equal(exported, original, check_dtype=False)
        pd.testing.assert_frame_equal(frame, original)

    def test_overview_retains_complete_periods_and_provisional_labels_without_table(self):
        from dashboard_ui import render_overview
        from unittest.mock import Mock
        labels = [('Geldpolitik','2J-Rendite (%)'), ('Inflation','Inflation (% zum Vorjahr)'),
                  ('Arbeitsmarkt','Arbeitslosenquote (%)'), ('PMI','PMI (Index)'), ('GDP','Reales GDP (% zum Vorjahr)')]
        item = {'Währung':'GBP', 'Faktoren':'4/5', 'Gewichtete CORE-Abdeckung':'80%'}
        rows = []
        for factor, label in labels:
            item[label] = '—' if factor == 'PMI' else '3.50 · 2026-07-01/2026-09-30 · amtlicher Messzeitraum vollständig'
            rows.append({'Währung':'GBP','Faktor':factor,'Status':'Gesperrt' if factor=='PMI' else 'Verfügbar',
                         'Veröffentlichungsstatus':'Amtlich vorläufig' if factor=='Inflation' else 'Keine Kennzeichnung'})
        ui = Mock(); render_overview(ui, [item], rows, 'GBP', 'EUR')
        markup = ui.markdown.call_args.args[0]
        self.assertNotIn('<table', markup)
        self.assertNotIn('fx-fixed-cell', markup)
        self.assertIn('2026-07-01/2026-09-30 · amtlicher Messzeitraum vollständig', markup)
        self.assertIn('Amtlich vorläufig', markup)
        self.assertIn('Signal gesperrt', markup)
        self.assertIn('4/5 Faktoren', markup)


class StrengthProjectionTests(unittest.TestCase):
    def setUp(self):
        import live_data as live
        import dashboard_ui as dash
        from datetime import datetime, timezone
        self.live, self.dash = live, dash
        self.at = datetime(2026, 12, 2, 12, tzinfo=timezone.utc)
        tok = live._RENDER_DIRECTORY.set(None)
        self.addCleanup(live._RENDER_DIRECTORY.reset, tok)

    def test_one_generation_and_one_time_all_factor_sets(self):
        live = self.live
        weights = {"Geldpolitik": 35, "Inflation": 20, "Arbeitsmarkt": 20, "PMI": 20, "GDP": 5}
        for mask in range(32):
            values = {f: (i - 1) * 25 for i, f in enumerate(weights) if mask & (1 << i)}
            total = sum(weights[f] for f in values)
            batch = {}
            def read(code, now, data):
                self.assertIs(data, batch)
                self.assertEqual(now, self.at)
                return dict(values, _observations={"Geldpolitik": {"date": "2026-12-01"}})
            with patch.object(live, "load", return_value=batch) as load, \
                    patch.object(live, "now_utc", side_effect=[self.at]) as clock, \
                    patch.object(live, "details", side_effect=read) as checked:
                at, rows = live.strength_snapshot()
            clock.assert_called_once()
            load.assert_called_once()
            self.assertEqual(checked.call_count, 8)
            self.assertEqual(at, self.at)
            self.assertEqual(list(rows), list(live.CURRENCIES))
            for row in rows.values():
                self.assertEqual(row["weight"], total)
                self.assertEqual(row["factors"], values)
                self.assertEqual(row["yield_day"], "2026-12-01" if "Geldpolitik" in values else None)
                if total < 50:
                    self.assertIsNone(row["score"])
                else:
                    self.assertAlmostEqual(row["score"], sum(weights[k]*v for k, v in values.items()) / total)

    def test_invalid_clock_omits_ranks_and_download(self):
        from unittest.mock import MagicMock
        for bad in (None, "", " ", self.at.replace(tzinfo=None)):
            ui = MagicMock()
            with patch.object(self.live, "load", return_value={}), patch.object(self.live, "now_utc", return_value=bad):
                self.dash.render_strength(ui, MagicMock())
            ui.warning.assert_called_once()
            ui.download_button.assert_not_called()
            ui.columns.assert_not_called()

    def row(self, score, *factors):
        return {"score": score, "weight": sum(self.live.FACTORS[f] for f in factors),
                "factors": dict.fromkeys(factors, score), "yield_day": None}

    def test_equal_weight_different_components_no_ranking(self):
        a = self.row(0, "Geldpolitik", "Inflation")
        b = self.row(10, "Geldpolitik", "Arbeitsmarkt")
        self.assertEqual(self.dash.strength_ranks({"USD": a, "EUR": b}), {})
        self.assertEqual(self.dash.strength_ranks({"USD": a}), {})

    def test_comparable_display_tie_and_gap(self):
        a = self.row(10, "Geldpolitik", "Inflation")
        b = self.row(10.03, "Inflation", "Geldpolitik")
        c = self.row(-1, "Geldpolitik", "Inflation")
        self.assertEqual(self.dash.strength_ranks({"JPY": c, "USD": a, "EUR": b}),
                         {"USD": 1, "EUR": 1, "JPY": 3})

    def test_mixed_coverage_only_complete_comparable(self):
        rows = {"JPY": self.row(60, "Geldpolitik", "Inflation"), "EUR": self.row(23, *self.live.FACTORS),
                "CHF": self.row(None), "USD": self.row(0, *self.live.FACTORS)}
        ranks = self.dash.strength_ranks(rows)
        self.assertEqual(ranks, {"EUR": 1, "USD": 2})
        data = self.dash.strength_table(rows, ranks, self.at)
        self.assertEqual([x["Währung"] for x in data], ["EUR", "USD", "JPY", "CHF"])
        self.assertEqual(data[1]["CORE Score"], "+0.0")
        self.assertEqual(data[2]["Rang"], "—")
        self.assertIn("PMI", data[2]["Fehlende Faktoren"])
        self.assertEqual(data[3]["CORE Score"], "—")
        self.assertEqual({x["Auswertung (UTC)"] for x in data}, {self.at.isoformat()})

    def test_pinned_input_rechecked_at_new_time(self):
        live = self.live
        token = live._RENDER_DIRECTORY.set(Path("."))
        self.addCleanup(live._RENDER_DIRECTORY.reset, token)
        token = live._RENDER_INPUT.set({})
        self.addCleanup(live._RENDER_INPUT.reset, token)
        with patch.object(live, "load", side_effect=AssertionError), patch.object(live, "now_utc", return_value=self.at):
            at, rows = live.strength_snapshot()
        self.assertEqual(at, self.at)
        self.assertEqual(len(rows), 8)
        self.assertFalse(self.dash.strength_ranks(rows))


    def test_bad_status_time_disables_previous_export_before_stop(self):
        from unittest.mock import MagicMock
        import fx_csv_transfer as csv
        token = csv._CORE.set(lambda *args: None)
        self.addCleanup(csv._CORE.reset, token)
        token = self.live._RENDER_INPUT.set(None)
        self.addCleanup(self.live._RENDER_INPUT.reset, token)
        for invalid in (None, "", self.at.replace(tzinfo=None)):
            ui = MagicMock()
            with patch.object(self.live, "load", return_value={"completed_at": self.at.isoformat()}), \
                    patch.object(self.live, "now_utc", return_value=invalid), \
                    patch.object(csv, "receipt", return_value=(1,)):
                self.assertEqual(self.live.render_status(ui, return_rows=True), [])
            ui.error.assert_called_once()
            ui.stop.assert_called_once()
            ui.download_button.assert_not_called()
            self.assertEqual(self.live._RENDER_INPUT.get(), {})
            with self.assertRaises(ValueError):
                csv.core_guard("fx_table_ranking")(self.at)

    def test_distinct_yield_days_visible_above_chart(self):
        from unittest.mock import MagicMock
        ui = MagicMock()
        ui.columns.return_value = [MagicMock() for _ in range(4)]
        rows = {"JPY": self.row(0, "Geldpolitik", "Inflation"), "EUR": self.row(0, "Geldpolitik", "Inflation")}
        rows["JPY"]["yield_day"] = "2026-11-30"
        rows["EUR"]["yield_day"] = "2026-12-01"
        with patch.object(self.live, "strength_snapshot", return_value=(self.at, rows)), \
                patch.object(self.dash, "render_chart"), patch.object(self.dash, "render_table"):
            self.dash.render_strength(ui, MagicMock())
        msg = ui.warning.call_args.args[0]
        self.assertIn("JPY 2026-11-30", msg)
        self.assertIn("EUR 2026-12-01", msg)
        for column in ui.columns.return_value[:2]:
            self.assertEqual(column.metric.call_args.args[1], "Gleichstand")


if __name__ == '__main__':
    unittest.main()
