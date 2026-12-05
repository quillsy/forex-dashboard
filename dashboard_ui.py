"""Presentation for the existing verified collector data. No data acquisition."""
from html import escape
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit


CURRENCY_NAMES = {
    'USD': 'US-Dollar', 'EUR': 'Euro', 'GBP': 'Britisches Pfund',
    'JPY': 'Japanischer Yen', 'CHF': 'Schweizer Franken',
    'CAD': 'Kanadischer Dollar', 'AUD': 'Australischer Dollar',
    'NZD': 'Neuseeland-Dollar',
}


def plain_text(value):
    """Remove decorative Unicode pictograms only at the presentation boundary."""
    import re
    if not isinstance(value, str):
        return value
    clean = re.sub(r'[\U0001F1E6-\U0001F1FF\U0001F300-\U0001FAFF\u2600-\u27BF\uFE0E\uFE0F\u200D\u20E3]', '', value)
    return clean.strip() if clean != value else value


def _export_table_data(data):
    """Keep values/types, removing pictograms in a separate display copy only."""
    import pandas as pd
    if isinstance(data, pd.DataFrame):
        changes = [(r, c, plain_text(value)) for r in range(len(data)) for c in range(len(data.columns))
                   if isinstance(value := data.iat[r, c], str) and plain_text(value) != value]
        if not changes:
            return data
        result = data.copy(deep=True)
        for r, c, value in changes:
            if isinstance(result.iloc[:, c].dtype, pd.CategoricalDtype):
                result.isetitem(c, result.iloc[:, c].astype(object))
            result.iat[r, c] = value
        return result
    if isinstance(data, list):
        clean = [_export_table_data(value) for value in data]
        return data if all(a is b for a, b in zip(data, clean)) else clean
    if isinstance(data, dict):
        clean = {key: _export_table_data(value) for key, value in data.items()}
        return data if all(clean[key] is value for key, value in data.items()) else clean
    return plain_text(data)


def _table_text(value):
    """Plain display text only. Never change the supplied observations."""
    import re
    import pandas as pd
    if value is None or (pd.api.types.is_scalar(value) and pd.isna(value)):
        return '—'
    text = plain_text(str(value))
    return text.strip() or '—'


def _table_cell(value, column):
    import re
    text = _table_text(value)
    safe = escape(text).replace('\r\n', '\n').replace('\r', '\n').replace('\n', '<br>')
    if str(column) in ('Währung', 'Currency') and text in CURRENCY_NAMES:
        return '<b class="fx-currency-code">' + safe + '</b><small>' + CURRENCY_NAMES[text] + '</small>'
    if text in ('—', 'N/A'):
        return '<span class="fx-unavailable">' + safe + '</span>'
    if re.search(r'status|freshness|aktualität|tendenz|klassifikation', str(column), re.I):
        canonical = text.upper()
        state = ('good' if canonical in ('VALID', 'FRESH', 'GEPRÜFT', 'VERFÜGBAR', 'NORMAL', 'BULLISH', 'STARKES WACHSTUM')
                 else 'warning' if canonical.startswith(('GESPERRT', 'UNAVAILABLE', 'INSUFFICIENT',
                                                        'NICHT ', 'AGING', 'RECHTE ', 'UNVOLLSTÄNDIG', 'ERHÖHT', 'MODERAT'))
                 else 'error' if canonical.startswith(('FAILED', 'STALE', 'FEHLER', 'BEARISH', 'SCHWÄCHE'))
                 else 'neutral')
        return '<span class="fx-table-status fx-table-status-' + state + '">' + safe + '</span>'
    return safe


def _numeric_table_column(frame, index):
    import re
    import pandas as pd
    values = [_table_text(value) for value in frame.iloc[:, index]]
    values = [value for value in values if value not in ('—', 'N/A', 'Unbekannt', 'Pending')]
    return (pd.api.types.is_numeric_dtype(frame.iloc[:, index])
            or (bool(values) and all(re.fullmatch(r'[+-]?\d+(?:[.,]\d+)?\s*(?:%|pp|pts|/\d+)?', value) for value in values)))


def table_view(frame, query='', sort_index=-1, descending=False):
    """Filter and order a display copy, preserving original cells and row identity."""
    import re
    from decimal import Decimal, InvalidOperation
    positions = list(range(len(frame)))
    if isinstance(query, str) and query.strip():
        needle = query.strip().casefold()
        positions = [position for position in positions if needle in ' '.join(
            _table_text(value) + ' ' + CURRENCY_NAMES.get(_table_text(value), '')
            for value in frame.iloc[position]).casefold()]
    if type(sort_index) is int and 0 <= sort_index < len(frame.columns):
        numeric = _numeric_table_column(frame, sort_index)
        keys = {}
        for position in positions:
            text = _table_text(frame.iloc[position, sort_index])
            if text in ('—', 'N/A', 'Unbekannt', 'Pending'):
                keys[position] = None
            elif numeric:
                match = re.match(r'^([+\-−]?\d+(?:[.,]\d+)?)', text)
                try:
                    keys[position] = Decimal(match.group(1).replace('−', '-').replace(',', '.')) if match else None
                except InvalidOperation:
                    keys[position] = None
            else:
                keys[position] = text.casefold()
        positions = (sorted((position for position in positions if keys[position] is not None),
                            key=lambda position: keys[position], reverse=descending is True)
                     + [position for position in positions if keys[position] is None])
    return frame.iloc[positions]


def table_csv(data):
    """Complete export; view filters, paging and clipping never remove records."""
    import pandas as pd
    clean = _export_table_data(data)
    frame = clean if isinstance(clean, pd.DataFrame) else pd.DataFrame(clean)
    return frame.to_csv(index=False).encode('utf-8-sig')


def render_csv(ui, data, *, key):
    ui.download_button('Alle Daten als CSV', data=table_csv(data), file_name=key + '.csv',
                       mime='text/csv', key=key + '_csv', on_click='ignore')


def _column_width(column, numeric):
    import re
    name = str(column)
    if name in ('Währung', 'Currency'):
        return 160
    if numeric:
        return 140
    if re.search(r'grund|hinweis|warnung|beleg|datensatz|herkunft|nachweis', name, re.I):
        return 380
    if re.search(r'quelle|source|instrument|messzeitraum', name, re.I):
        return 280
    if re.search(r'datum|date|periode|geprüft|abruf|veröffentlicht|wirksam|entscheidung', name, re.I):
        return 220
    return 200


def _fixed_cell(inner, full_text):
    return '<div class="fx-fixed-cell" title="' + escape(full_text, quote=True) + '">' + inner + '</div>'


def _record_markup(shown, columns, displayed, aliases, title):
    """Readable records: the key value stays beside its label, with wrapping facts."""
    records = []
    def field(index, value, tag):
        return ('<' + tag + ' data-field="' + escape(str(columns[index]), quote=True) + '">'
                + _table_cell(value, columns[index]) + '</' + tag + '>')
    for row in shown.itertuples(index=False, name=None):
        heading = field(displayed[0], row[displayed[0]], 'h4') if displayed else ''
        primary = ''
        if len(displayed) > 1:
            index = displayed[1]
            primary = ('<div class="fx-record-primary"><span>' + escape(aliases.get(str(columns[index]), str(columns[index])))
                       + '</span>' + field(index, row[index], 'strong') + '</div>')
        facts = ''.join('<div><dt>' + escape(aliases.get(str(columns[index]), str(columns[index]))) + '</dt>'
                        + field(index, row[index], 'dd') + '</div>' for index in displayed[2:])
        records.append('<article class="fx-record"><header>' + heading + primary + '</header>'
                       + ('<dl class="fx-record-facts">' + facts + '</dl>' if facts else '') + '</article>')
    return ('<section class="fx-record-list" aria-label="' + escape(title, quote=True) + '">'
            + (''.join(records) or '<p>Keine Einträge vorhanden.</p>') + '</section>')


def render_table(ui, data, *, title='Datentabelle', key, page_size=12, display_columns=None, layout="table", **options):
    """Fixed read-only layout; no spreadsheet grid or size settings are exposed."""
    import pandas as pd
    frame = data if isinstance(data, pd.DataFrame) else pd.DataFrame(data)
    if layout not in ("table", "records"):
        raise ValueError("Invalid presentation layout")
    columns = list(frame.columns)
    displayed = list(range(len(columns))) if display_columns is None else list(display_columns)
    if any(type(index) is not int or not 0 <= index < len(columns) for index in displayed):
        raise ValueError('Invalid presentation column index')
    aliases = {'Aktueller Live-Zins': 'Live-Zins', 'Currency': 'Währung', 'Central Bank': 'Zentralbank', 'Policy Instrument': 'Zinsinstrument',
               'Previous Rate': 'Vorheriger Zins', 'Rate Effective': 'Wirksam ab',
               'Last Decision': 'Letzte Entscheidung', 'Verification Status': 'Verifikationsstatus',
               'Last Verified': 'Zuletzt geprüft', 'Source': 'Quelle', 'Freshness': 'Aktualität',
               'Change': 'Veränderung', 'OECD Expectations': 'OECD-Erwartungen'}
    with ui.expander(title + ' · Suchen und Exportieren', expanded=False):
        query = ui.text_input('In ' + title + ' suchen', key=key + '_search')
        order = ui.selectbox('Sortierung · ' + title, [-1] + list(range(len(columns))),
                             format_func=lambda i: 'Originale Reihenfolge' if i == -1 else aliases.get(str(columns[i]), str(columns[i])) + f' · Spalte {i + 1}',
                             key=key + '_sort')
        descending = ui.checkbox('Absteigend · ' + title, value=False, key=key + '_descending')
        render_csv(ui, data, key=key)
    query = query if isinstance(query, str) else ''
    order = order if type(order) is int else -1
    view = table_view(frame, query, order, descending is True)
    page = 0
    if len(view) > page_size:
        page = ui.selectbox(title + ' · Seite', range((len(view) + page_size - 1) // page_size),
                            format_func=lambda i: f'{i * page_size + 1}–{min((i + 1) * page_size, len(view))} von {len(view)}',
                            key=key + '_page')
        if type(page) is not int or page < 0 or page * page_size >= len(view):
            page = 0
    start = page * page_size
    shown = view.iloc[start:start + page_size]
    if layout == "records":
        ui.markdown(_record_markup(shown, columns, displayed, aliases, title), unsafe_allow_html=True)
    else:
        numeric = [_numeric_table_column(frame, i) for i in range(len(columns))]
        widths = [_column_width(columns[i], numeric[i]) for i in displayed]
        colgroup = '<colgroup>' + ''.join('<col style="width:' + str(width) + 'px">' for width in widths) + '</colgroup>'
        headings = ''.join('<th scope="col"' + (' class="fx-number"' if numeric[i] else '') + ' title="' + escape(str(columns[i]), quote=True) + '">'
                           + escape(aliases.get(str(columns[i]), str(columns[i]))) + '</th>' for i in displayed)
        body = []
        for row in shown.itertuples(index=False, name=None):
            cells = []
            for position, index in enumerate(displayed):
                column, value = columns[index], row[index]
                tag = 'th' if position == 0 else 'td'
                attrs = ' scope="row"' if position == 0 else ''
                if numeric[index]:
                    attrs += ' class="fx-number"'
                cells.append('<' + tag + attrs + '>' + _fixed_cell(_table_cell(value, column), _table_text(value)) + '</' + tag + '>')
            body.append('<tr>' + ''.join(cells) + '</tr>')
        if not body:
            body.append('<tr><td colspan="' + str(max(1, len(displayed))) + '"><div class="fx-fixed-cell">Keine Einträge vorhanden.</div></td></tr>')
        ui.markdown('<div class="fx-data-table-wrap" role="region" tabindex="0" aria-label="' + escape(title, quote=True)
                    + '"><table class="fx-data-table' + (' fx-compact-table' if display_columns is not None else '') + '" style="width:' + str(sum(widths) or 400) + 'px"><caption class="fx-sr-only">' + escape(title)
                    + '</caption>' + colgroup + '<thead><tr>' + headings + '</tr></thead><tbody>' + ''.join(body) + '</tbody></table></div>',
                    unsafe_allow_html=True)
    if len(view) > page_size or query.strip():
        ui.caption(f'Zeilen {start + 1 if len(view) else 0}–{min(start + page_size, len(view))} von {len(view)} · {len(frame)} insgesamt. CSV enthält alle Daten.')
    if display_columns is not None:
        ui.caption('Weitere Angaben stehen vollständig in den Zeilendetails und im CSV-Export.')
    if len(shown):
        with ui.expander(title + ' · Vollständige Zeilendetails', expanded=False):
            ui.caption('Die Liste bleibt unverändert. Hier sind auch längere Texte vollständig lesbar.')
            selected = ui.selectbox('Zeile · ' + title, range(len(shown)),
                                    format_func=lambda i: f'Zeile {start + i + 1} · ' + ' · '.join(_table_text(value) for value in shown.iloc[i, :2]),
                                    key=key + '_details_' + str(page))
            if type(selected) is not int or not 0 <= selected < len(shown):
                selected = 0
            details = ''.join('<dt>' + escape(aliases.get(str(column), str(column))) + '</dt><dd>'
                              + escape(_table_text(value)).replace('\n', '<br>') + '</dd>'
                              for column, value in zip(columns, shown.iloc[selected]))
            ui.markdown('<dl class="fx-row-details">' + details + '</dl>', unsafe_allow_html=True)


def theme_url(url, mode):
    """Use Streamlit's supported embedded theme preference on the same origin."""
    parts = urlsplit(url if isinstance(url, str) else "/")
    params = [(key, value) for key, value in parse_qsl(parts.query, keep_blank_values=True)
              if key not in ('embed', 'embed_options')]
    params.extend([('embed', 'true'), ('embed_options', 'show_toolbar'),
                   ('embed_options', 'show_padding'), ('embed_options', mode + '_theme')])
    return urlunsplit((parts.scheme, parts.netloc, parts.path, urlencode(params), parts.fragment))


def render_header(ui, base="USD", quote="EUR"):
    url = ui.context.url
    parts = urlsplit(url if isinstance(url, str) else "/")
    params = [(key, value) for key, value in parse_qsl(parts.query, keep_blank_values=True)
              if key not in ("fx_base", "fx_quote")]
    params.extend([("fx_base", base), ("fx_quote", quote)])
    url = urlunsplit((parts.scheme, parts.netloc, parts.path, urlencode(params), parts.fragment))
    moon = '<svg viewBox="0 0 24 24"><path d="M20.2 14.2A8.5 8.5 0 0 1 9.8 3.8 8.5 8.5 0 1 0 20.2 14.2Z"/></svg>'
    sun = '<svg viewBox="0 0 24 24"><circle cx="12" cy="12" r="3.5"/><path d="M12 2v2m0 16v2M2 12h2m16 0h2M4.93 4.93l1.42 1.42m11.3 11.3 1.42 1.42M4.93 19.07l1.42-1.42m11.3-11.3 1.42-1.42"/></svg>'
    palette = ("--fx-good:#397863;--fx-amber:#8b6a2f;--fx-red:#ab4f4a;--fx-table-bg:#ffffff;--fx-table-line:#e0e2e5;"
               if ui.context.theme.type == "light" else
               "--fx-good:#81b8a4;--fx-amber:#d2b37d;--fx-red:#d18c89;--fx-table-bg:#101214;--fx-table-line:#272a2e;")
    ui.markdown('<style>:root{' + palette + '}</style><div class="fx-topbar"><div class="fx-brand">FX <span>/</span> Fundamentals</div>'
                '<div class="fx-theme" aria-label="Darstellung">'
                f'<a href="{escape(theme_url(url, "dark"), quote=True)}" target="_blank" rel="noopener noreferrer" aria-label="Dunkle Darstellung (neuer Tab)" title="Dunkle Darstellung (neuer Tab)">{moon}</a>'
                f'<a href="{escape(theme_url(url, "light"), quote=True)}" target="_blank" rel="noopener noreferrer" aria-label="Helle Darstellung (neuer Tab)" title="Helle Darstellung (neuer Tab)">{sun}</a>'
                '</div></div>', unsafe_allow_html=True)


def render_overview(ui, overview, rows, base, quote):
    """Format the caller's already-qualified rows, retaining missing values."""
    available = sum(row['Status'] == 'Verfügbar' for row in rows)
    columns = [('Geldpolitik', '2J-Rendite (%)'), ('Inflation', 'Inflation (% zum Vorjahr)'),
               ('Arbeitsmarkt', 'Arbeitslosenquote (%)'), ('PMI', 'PMI (Index)'),
               ('GDP', 'Reales GDP (% zum Vorjahr)')]
    headings = ['Währung', '2J (%)', 'Inflation YoY (%)', 'Arbeitsmarkt (%)', 'PMI', 'BIP YoY (%)', 'Faktoren', 'CORE-Abdeckung']
    heading_labels = {'Arbeitsmarkt (%)': 'Arbeitslos (%)', 'CORE-Abdeckung': 'CORE (%)'}
    body = []
    coverage = {}
    for item in overview:
        currency = item['Währung']
        coverage[currency] = item['Gewichtete CORE-Abdeckung']
        cells = ['<th scope="row">' + _fixed_cell(_table_cell(currency, 'Währung'), currency) + '</th>']
        for factor, label in columns:
            value = item[label]
            row = next(r for r in rows if r['Währung'] == currency and r['Faktor'] == factor)
            if value == '—':
                cells.append('<td class="fx-unavailable">' + _fixed_cell('—<small>Gesperrt</small>', 'Gesperrt') + '</td>')
            else:
                number, _, period = value.partition(' · ')
                provisional = row['Veröffentlichungsstatus'] == 'Amtlich vorläufig'
                state = 'fx-provisional' if provisional else 'fx-verified'
                status = 'Amtlich vorläufig' if provisional else 'Geprüft'
                marker = '<span class="fx-provisional"> vorl.</span>' if provisional else ''
                cells.append('<td>' + _fixed_cell(f'{escape(number)}{marker}<small class="{state}">'
                             f'{escape(period)}<span class="fx-sr-only"> · {status}</span></small>', value + ' · ' + status) + '</td>')
        cells.append('<td class="fx-count">' + _fixed_cell(escape(item['Faktoren']), item['Faktoren']) + '</td>')
        cells.append('<td class="fx-coverage">' + _fixed_cell(escape(item['Gewichtete CORE-Abdeckung']), item['Gewichtete CORE-Abdeckung']) + '</td>')
        selected = ' class="fx-selected"' if currency in (base, quote) else ''
        body.append('<tr' + selected + '>' + ''.join(cells) + '</tr>')
    reasons = []
    for currency in (base, quote):
        missing = [row['Faktor'] for row in rows if row['Währung'] == currency and row['Status'] != 'Verfügbar']
        reasons.append(f'<p><strong>{escape(currency)}</strong> {escape(", ".join(missing) or "Vollständig geprüft")}</p>')
    complete = base != quote and coverage.get(base) == coverage.get(quote) == '100%'
    pair_label = 'Daten vollständig' if complete else 'Signal gesperrt'
    table = ('<div class="fx-table-wrap" role="region" aria-label="Fundamentaldaten" tabindex="0"><table class="fx-table"><colgroup><col style="width:120px"><col style="width:75px"><col style="width:105px"><col style="width:100px"><col style="width:60px"><col style="width:95px"><col style="width:65px"><col style="width:100px"></colgroup><thead><tr>'
             + ''.join(f'<th scope="col" title="{escape(label, quote=True)}">{escape(heading_labels.get(label, label))}</th>' for label in headings)
             + '</tr></thead><tbody>' + ''.join(body) + '</tbody></table></div>')
    ui.markdown('<div class="fx-summary"><div><label>Geprüfte Faktoren</label>'
                f'<strong class="fx-good">{available}<small> / 40</small></strong></div>'
                f'<div><label>Gesperrte Faktoren</label><strong class="fx-amber">{40 - available}</strong></div>'
                '<div><label>Universum</label><strong>8<small> Währungen</small></strong></div>'
                '<div><label>Paarfreigabe</label><p>100 % je Währung erforderlich</p></div></div>'
                '<div class="fx-workspace"><section><div class="fx-section-title">Fundamentaldaten</div>' + table
                + '<p class="fx-note">Wert · Referenzperiode. Abdeckung ist keine Trefferwahrscheinlichkeit.</p></section>'
                '<aside class="fx-pair"><div class="fx-eyebrow">Paaranalyse</div>'
                f'<div class="fx-pair-title">{escape(base)} <span>/</span> {escape(quote)}</div>'
                f'<div class="fx-pair-state {"fx-complete" if complete else ""}">{pair_label}</div>'
                f'<p>{escape(base)} · {escape(coverage.get(base, "—"))} Abdeckung</p>'
                f'<p>{escape(quote)} · {escape(coverage.get(quote, "—"))} Abdeckung</p>'
                '<hr><div class="fx-eyebrow">Faktorenstatus</div>' + ''.join(reasons)
                + '<p class="fx-note">Währungen in der Seitenleiste wählen. Signal und Divergenz stehen in der Paaranalyse.</p></aside></div>',
                unsafe_allow_html=True)



CSS = """
<style>
:root  {
    --fx-text:currentColor;
    --fx-bg:transparent;
    --fx-surface:rgba(128,128,128,.07);
    --fx-muted:color-mix(in srgb,var(--fx-text) 64%,var(--fx-bg));
    --fx-line:color-mix(in srgb,var(--fx-text) 17%,var(--fx-bg));
    --fx-good:#619c85;
    --fx-amber:#ad8e58;
    --fx-red:#bd7471
}

html,body,button,input,textarea,select,[data-testid="stMarkdownContainer"],h1,h2,h3,h4  {
    font-family:Arial,Helvetica,sans-serif!important
}

h1  {
    font-weight:600!important;
    font-size:2rem!important;
    letter-spacing:-1px!important;
    padding-top:.3rem!important
}
h2  {
    font-size:1.28rem!important;
    font-weight:600!important
}
h3 {
    font-size:1rem!important;
    font-weight:500!important
}

.stMainBlockContainer  {
    max-width:1580px;
    padding-top:4.5rem;
    padding-bottom:2rem
}
[data-testid="stVerticalBlock"] {
    gap:.7rem
}
[data-testid="stSidebar"] {
    border-right:1px solid var(--fx-line)
}

[data-testid="stCaptionContainer"] {
    color:var(--fx-muted);
    opacity:1;
    font-size:.73rem
}
[data-testid="stMetricValue"] {
    font-size:1.5rem!important;
    font-weight:400!important;
    font-variant-numeric:tabular-nums
}
[data-testid="stMetricLabel"] {
    color:var(--fx-muted);
    font-size:.72rem
}

[role="tablist"] {
    gap:1.4rem;
    border-bottom:1px solid var(--fx-line)
}
[role="tab"] p { font-size:.76rem!important; line-height:1.3; }
[role="tab"] {
    font-size:.76rem;
    padding-left:0;
    padding-right:0
}
[data-baseweb="tab-highlight"] {
    background:var(--fx-text);
    height:2px
}

[data-testid="stAlert"] {
    border-radius:3px;
    font-size:.8rem
}
[data-testid="stAlert"] p {
    font-size:.8rem
}
button {
    border-radius:4px!important
}
[data-testid="stExpander"] {
    border-color:var(--fx-line)!important;
    border-radius:3px!important
}

.fx-topbar {
    display:flex;
    align-items:center;
    justify-content:space-between;
    border-bottom:1px solid var(--fx-line);
    padding:0 0 18px;
    margin:0 0 22px
}
.fx-brand {
    font-size:1.16rem;
    font-weight:600;
    letter-spacing:-.6px
}
.fx-brand span {
    color:var(--fx-muted)
}
.fx-theme {
    display:flex;
    border:1px solid var(--fx-line);
    padding:3px;
    border-radius:4px;
    gap:3px
}
.fx-theme a {
    width:30px;
    height:28px;
    display:grid;
    place-items:center;
    color:var(--fx-text);
    border-radius:2px
}
.fx-theme a:hover {
    background:var(--fx-surface)
}
.fx-theme svg {
    width:16px;
    height:16px;
    fill:none;
    stroke:currentColor;
    stroke-width:1.6;
    stroke-linecap:round;
    stroke-linejoin:round
}
.fx-theme a:focus-visible {
    outline:2px solid currentColor;
    outline-offset:3px
}

.fx-summary {
    display:grid;
    grid-template-columns:repeat(4,1fr);
    gap:22px;
    border-top:1px solid var(--fx-line);
    border-bottom:1px solid var(--fx-line);
    padding:19px 0;
    margin:16px 0 22px
}
.fx-summary label,.fx-eyebrow {
    display:block;
    color:var(--fx-muted);
    text-transform:uppercase;
    font-size:.61rem;
    letter-spacing:1px
}
.fx-summary strong {
    display:block;
    font-size:1.7rem;
    font-weight:400;
    margin-top:8px;
    font-variant-numeric:tabular-nums
}
.fx-summary small {
    font-size:.85rem;
    color:var(--fx-muted)
}
.fx-summary p {
    font-size:.74rem;
    margin-top:15px
}
.fx-good,.fx-verified {
    color:var(--fx-good)
}
.fx-amber,.fx-provisional,.fx-unavailable {
    color:var(--fx-amber)
}

.fx-workspace {
    display:grid;
    grid-template-columns:minmax(0,1fr) 230px;
    gap:30px
}
.fx-section-title {
    font-size:.79rem;
    margin:5px 0 19px
}
.fx-table-wrap {
    overflow-x:auto
}
.fx-table {
    width:100%;
    border:0!important;
    border-collapse:collapse;
    font-size:.77rem;
    font-variant-numeric:tabular-nums
}
.fx-table th {
    border:0;
    border-bottom:1px solid var(--fx-line);
    text-align:right;
    font-size:.62rem;
    letter-spacing:.3px;
    font-weight:400;
    color:var(--fx-muted);
    padding:10px 9px;
    white-space:nowrap
}
.fx-table th:first-child {
    text-align:left;
    padding-left:0
}
.fx-table td {
    border:0;
    border-bottom:1px solid var(--fx-line);
    text-align:right;
    padding:12px 9px;
    min-width:96px
}
.fx-table tbody th {
    font-size:.76rem;
    font-weight:600;
    color:var(--fx-text)
}
.fx-table small {
    display:block;
    font-size:.65rem;
    line-height:1.5;
    margin-top:5px;
    max-width:150px
}
.fx-table .fx-count {
    color:var(--fx-muted);
    font-size:.66rem
}
.fx-coverage {
    color:var(--fx-text)
}
.fx-selected {
    background:var(--fx-surface)
}
.fx-pair {
    border-left:1px solid var(--fx-line);
    padding-left:24px;
    padding-top:5px
}
.fx-pair-title {
    font-size:1.55rem;
    font-weight:400;
    margin:23px 0
}
.fx-pair-title span {
    color:var(--fx-muted)
}
.fx-pair-state {
    color:var(--fx-red);
    border-left:2px solid var(--fx-red);
    background:color-mix(in srgb,var(--fx-red) 10%,var(--fx-bg));
    padding:10px;
    font-size:.73rem;
    margin-bottom:20px
}
.fx-pair-state.fx-complete {
    color:var(--fx-good);
    border-color:var(--fx-good)
}
.fx-pair p {
    font-size:.7rem;
    color:var(--fx-muted);
    line-height:1.7
}
.fx-pair hr {
    border:0;
    border-top:1px solid var(--fx-line);
    margin:22px 0
}
.fx-note {
    font-size:.62rem!important;
    color:var(--fx-muted);
    line-height:1.7;
    margin-top:15px
}
.fx-pair strong {
    font-weight:500;
    color:var(--fx-text)
}

.metric-card-custom,.news-card-custom,.news-card {
    background:var(--fx-surface);
    border:1px solid var(--fx-line);
    border-radius:4px;
    padding:14px;
    margin-bottom:12px
}
.metric-label,.news-meta-custom,.news-meta {
    color:var(--fx-muted);
    font-size:.7rem
}
.metric-value {
    font-size:1.5rem;
    color:var(--fx-text);
    font-variant-numeric:tabular-nums
}
.source-tag {
    font-size:.6rem;
    color:var(--fx-muted)
}
.source-tag-live {
    color:var(--fx-good)
}
.news-title,.news-title-custom {
    color:var(--fx-text)!important;
    font-size:.9rem
}
.news-desc {
    color:var(--fx-muted);
    font-size:.8rem
}

@media(max-width:1100px) {
    .fx-workspace {
    grid-template-columns:1fr
}
.fx-pair {
    border-left:0;
    border-top:1px solid var(--fx-line);
    padding:18px 0
}
.fx-pair-title {
    margin:12px 0
}
.fx-pair p {
    display:inline-block;
    margin-right:18px
}
.fx-pair hr {
    margin:14px 0
}

}

@media(max-width:640px) {
    .stMainBlockContainer {
    padding-left:1rem;
    padding-right:1rem
}
h1 {
    font-size:1.6rem!important
}
.fx-summary {
    grid-template-columns:repeat(2,1fr);
    gap:16px
}
.fx-table td {
    padding:10px 6px
}
.fx-brand {
    font-size:1rem
}

}

[data-testid="stSidebar"] h1 { font-size:1.1rem!important; letter-spacing:-.3px!important; }
[data-testid="stSidebar"] h3 { font-size:.85rem!important; }
@media(max-width:900px) { .fx-summary { grid-template-columns:repeat(2,1fr); } }

[role="tabpanel"] :not(pre) > code { color:var(--fx-text); background:var(--fx-surface); }
/* Shared workspace styling: main views, nested tabs and operator controls. */
[data-testid="stTabs"] { margin-top:1.2rem; }
[data-testid="stTabs"] [role="tablist"] {
    gap:1.1rem; padding:0 0 .45rem; background:transparent;
}
[data-testid="stTabs"] [role="tab"] {
    color:var(--fx-muted); height:2.4rem; font-weight:400;
}
[data-testid="stTabs"] [role="tab"][aria-selected="true"] {
    color:var(--fx-text); font-weight:600;
}
[role="tabpanel"] { padding-top:1.3rem; }
[role="tabpanel"] h2 {
    font-size:1.4rem!important; font-weight:500!important;
    letter-spacing:-.4px!important; padding:0 0 .5rem!important;
}
[role="tabpanel"] h3 {
    font-size:.95rem!important; letter-spacing:-.1px!important;
    font-weight:500!important; padding-top:.75rem!important;
}
[role="tabpanel"] [data-testid="stMarkdownContainer"] p,
[role="tabpanel"] [data-testid="stMarkdownContainer"] li {
    font-size:.84rem; line-height:1.65;
}
[role="tabpanel"] [data-testid="stCaptionContainer"] p {
    font-size:.74rem; line-height:1.65;
}
[data-testid="stMetric"] {
    border:1px solid var(--fx-line); border-radius:4px;
    background:var(--fx-surface); padding:14px 16px; height:100%;
}
[data-testid="stMetricLabel"] { font-size:.71rem; }
[data-testid="stMetricValue"] { letter-spacing:-.5px; }
[role="tabpanel"] [data-testid="stMetricValue"] p { font-size:1.45rem!important; font-weight:400; }
[role="tabpanel"] [data-testid="stMetricLabel"] p { font-size:.71rem!important; }
[data-testid="stMetricValue"] > div { white-space:normal; overflow-wrap:anywhere; }
[data-testid="stDataFrame"], [data-testid="stTable"] {
    border:1px solid var(--fx-line); border-radius:4px;
}
[data-testid="stPlotlyChart"] {
    border:1px solid var(--fx-line); border-radius:4px;
    padding:.3rem; background:var(--fx-surface);
}
[data-testid="stSelectbox"] label, [data-testid="stMultiSelect"] label,
[data-testid="stTextInput"] label, [data-testid="stNumberInput"] label {
    font-size:.73rem; color:var(--fx-muted);
}
[data-testid="stTextInput"] input, [data-testid="stNumberInput"] input {
    font-variant-numeric:tabular-nums;
}
[data-testid="stButton"] button, [data-testid="stDownloadButton"] button {
    border:1px solid var(--fx-line); min-height:2.3rem;
    font-weight:400; font-size:.78rem;
}
[data-testid="stButton"] button:hover:enabled,
[data-testid="stDownloadButton"] button:hover:enabled {
    color:var(--fx-text); border-color:currentColor;
}
[data-testid="stExpander"] summary { padding:.7rem .85rem; }
[data-testid="stExpander"] summary p { font-size:.77rem; }
[data-testid="stAlert"] { border:1px solid var(--fx-line); }
[data-testid="stSidebar"] [data-testid="stMarkdownContainer"] p,
[data-testid="stSidebar"] label { font-size:.75rem; }
[data-testid="stSidebar"] [data-testid="stCaptionContainer"] p {
    font-size:.67rem; line-height:1.6;
}
[data-testid="stSidebar"] h3 {
    text-transform:uppercase; letter-spacing:.6px!important;
    font-size:.7rem!important; color:var(--fx-muted);
    margin-top:.8rem;
}
.fx-bias { margin:.6rem 0 1rem!important; }
.fx-bias h2 { font-size:1.2rem!important; }
@media(max-width:900px) {
    [role="tabpanel"] [data-testid="stHorizontalBlock"] {
        flex-wrap:wrap; gap:.8rem;
    }
    [role="tabpanel"] [data-testid="stHorizontalBlock"] > [data-testid="stColumn"] {
        min-width:min(100%,240px); flex:1 1 240px;
    }
}
@media(max-width:640px) {
    [data-testid="stMetric"] { padding:12px; }
    [role="tabpanel"] h2 { font-size:1.2rem!important; }
    .fx-bias { padding:15px!important; }
}

/* Fixed editorial tables: no spreadsheet grid or resize controls. */
.fx-data-table-wrap,.fx-table-wrap {
    width:100%; overflow-x:auto; overflow-y:hidden;
    border:0; border-radius:0; padding:0; margin:.2rem 0 .4rem;
}
.fx-data-table,.fx-table {
    table-layout:fixed; min-width:100%; border:0!important;
    border-collapse:separate; border-spacing:0;
    font-size:.78rem; font-variant-numeric:tabular-nums;
}
.fx-table { width:720px; }
.fx-data-table thead th,.fx-table thead th {
    height:48px; box-sizing:border-box; text-align:left; font-size:.65rem;
    font-weight:400; letter-spacing:.2px; color:var(--fx-muted);
    border:0; border-bottom:1px solid var(--fx-table-line,var(--fx-line));
    padding:10px 12px; white-space:nowrap; overflow:hidden; text-overflow:ellipsis;
}
.fx-data-table tbody td,.fx-data-table tbody th,.fx-table tbody td,.fx-table tbody th {
    height:72px; box-sizing:border-box; text-align:left; vertical-align:middle;
    font-weight:400; padding:12px; border:0;
    border-bottom:1px solid var(--fx-table-line,var(--fx-line));
    min-width:0; max-width:none; color:var(--fx-text);
}
.fx-table thead th { padding-left:6px; padding-right:6px; font-size:.61rem; }
.fx-table tbody td,.fx-table tbody th { padding-left:6px; padding-right:6px; }
.fx-fixed-cell { height:44px; max-height:44px; overflow:hidden; line-height:22px; overflow-wrap:anywhere; }
.fx-data-table tbody tr:hover { background:var(--fx-surface); }
.fx-data-table .fx-number,.fx-table thead th:not(:first-child),.fx-table tbody td { text-align:right; }
.fx-data-table small,.fx-table small { display:block; font-size:.65rem; line-height:20px; color:var(--fx-muted); margin:0; font-weight:400; max-width:none; }
.fx-currency-code { font-size:.77rem; letter-spacing:.5px; font-weight:600; }
.fx-table-status { display:inline-block; padding:1px 7px; border-radius:3px; font-size:.65rem; line-height:20px; color:var(--fx-muted); background:var(--fx-surface); }
.fx-table-status-good { color:var(--fx-good); background:color-mix(in srgb,var(--fx-good) 8%,transparent); }
.fx-table-status-warning { color:var(--fx-amber); background:color-mix(in srgb,var(--fx-amber) 8%,transparent); }
.fx-table-status-error { color:var(--fx-red); background:color-mix(in srgb,var(--fx-red) 8%,transparent); }
.fx-sr-only { position:absolute; width:1px; height:1px; padding:0; margin:-1px; overflow:hidden; clip:rect(0,0,0,0); white-space:nowrap; border:0; }
.fx-record-list { width:100%; min-width:0; display:grid; gap:12px; margin:12px 0; }
.fx-record { min-width:0; border:1px solid var(--fx-line); border-radius:4px; padding:18px 20px; }
.fx-record header { display:flex; flex-wrap:wrap; align-items:center; justify-content:space-between; gap:12px 24px; min-height:42px; }
.fx-record h4 { flex:1 1 200px; min-width:0; margin:0; padding:0; font-size:.86rem; font-weight:500; overflow-wrap:anywhere; }
.fx-record h4 small { display:block; font-size:.7rem; font-weight:400; color:var(--fx-muted); margin-top:3px; }
.fx-record-primary { flex:0 1 auto; min-width:0; text-align:right; }
.fx-record-primary > span { display:block; color:var(--fx-muted); font-size:.63rem; margin-bottom:4px; }
.fx-record-primary strong { display:block; font-size:1.2rem; font-weight:500; font-variant-numeric:tabular-nums; overflow-wrap:anywhere; }
.fx-record-facts { display:grid; grid-template-columns:repeat(auto-fit,minmax(min(100%,180px),1fr)); gap:16px 24px; margin:16px 0 0; padding-top:14px; border-top:1px solid var(--fx-line); }
.fx-record-facts > div { min-width:0; }
.fx-record-facts dt { color:var(--fx-muted); font-size:.63rem; font-weight:400; margin:0 0 5px; }
.fx-record-facts dd { font-size:.78rem; line-height:1.65; margin:0; overflow-wrap:anywhere; }
.fx-record .fx-table-status { white-space:normal; }
@media(max-width:640px) { .fx-record { padding:14px; } .fx-record-facts { gap:12px; } }
.fx-compact-table { width:100%!important; }
.fx-compact-table col { width:50%!important; }
.fx-compact-table tbody td,.fx-compact-table tbody th,.fx-compact-table thead th { padding-left:6px; padding-right:6px; }
.fx-compact-table .fx-currency-code + small { display:none; }
.fx-row-details { display:grid; grid-template-columns:180px minmax(0,1fr); gap:0 24px; font-size:.78rem; }
.fx-row-details dt,.fx-row-details dd { margin:0; padding:12px 0; border-bottom:1px solid var(--fx-line); line-height:1.7; overflow-wrap:anywhere; white-space:pre-wrap; }
.fx-row-details dt { color:var(--fx-muted); font-weight:400; }
.fx-workspace { grid-template-columns:minmax(0,1fr); }
.fx-pair { border-left:0; border-top:1px solid var(--fx-line); padding:20px 0 0; }
.fx-pair-title { margin:12px 0; }
@media(max-width:640px) {
    .fx-row-details { grid-template-columns:minmax(0,1fr); }
    .fx-row-details dt { border:0; padding-bottom:0; }
    .fx-row-details dd { padding-top:4px; }
}
</style>
"""
