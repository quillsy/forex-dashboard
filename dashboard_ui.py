"""Presentation for the existing verified collector data. No data acquisition."""
from html import escape
from math import isfinite
from numbers import Real
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit


CURRENCY_NAMES = {
    'USD': 'US-Dollar', 'EUR': 'Euro', 'GBP': 'Britisches Pfund',
    'JPY': 'Japanischer Yen', 'CHF': 'Schweizer Franken',
    'CAD': 'Kanadischer Dollar', 'AUD': 'Australischer Dollar',
    'NZD': 'Neuseeland-Dollar',
}


def format_policy_rate(rate):
    """Keep conventional hundredths and preserve any smaller published step."""
    if isinstance(rate, bool) or not isinstance(rate, Real):
        return "N/A"
    try:
        value = float(rate)
    except (OverflowError, ValueError, TypeError):
        return "N/A"
    if not isfinite(value):
        return "N/A"
    if value == 0:
        return "0.00%"
    text = f"{value:.2f}"
    return (text if float(text) == value else str(value)) + "%"


def policy_indicator(view, definition, combined_rate, combined_score):
    """Keep the central bank's effective date independent of the bond observation."""
    from datetime import date
    rate = view.get("rate")
    shown = format_policy_rate(rate)
    day = view.get("rate_effective_date")
    if shown != "N/A":
        try:
            if date.fromisoformat(day).isoformat() != day:
                raise ValueError
        except (ValueError, TypeError):
            shown = "N/A"
    result = {
        "Wert": shown,
        "Quelle": definition["central_bank"],
        "Bezugsdatum": f"Gültig ab {day}" if shown != "N/A" else "—",
        "Modell-Score": "Kein Einzel-Score",
        "Status": view["live_status"],
    }
    if shown == "N/A":
        if rate is not None:
            result["Status"] = "Gültigkeitsdatum des Leitzinses nicht bestätigt."
    elif (format_policy_rate(combined_rate) != shown or combined_score in (None, "N/A", "—")):
        result["Status"] += " Geldpolitik noch gesperrt."
    else:
        result["Modell-Score"] = f"{combined_score} (mit 2J-Rendite)"
    return result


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
        changes = [(r, c, clean) for r, row in enumerate(data.itertuples(index=False, name=None))
                   for c, value in enumerate(row)
                   if isinstance(value, str) and (clean := plain_text(value)) != value]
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
            or (bool(values) and all(re.fullmatch(r'[+-]?\d+(?:[.,]\d+)?\s*(?:%|pp|BP|pts|/\d+)?', value) for value in values)))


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


def _csv_text(value):
    """Quote formula-like labels for spreadsheet import. Keep literal signed rates."""
    import re
    if not isinstance(value, str):
        return value
    text = re.sub(r'^[\s\x00-\x1f\ufeff\u200b-\u200f\u2060]+', '', value)
    if text.startswith(('=', '@', '+', '-', '＝', '＠', '＋', '－')):
        if not re.fullmatch(r'[+-][0-9]+(?:[.,][0-9]+)?(?: ?(?:%|pp|BP|Pp\.|σ|pts))?', text):
            return "'" + value
    return value


def table_csv(data):
    """Complete export; view filters, paging and clipping never remove records."""
    import pandas as pd
    clean = _export_table_data(data)
    frame = clean if isinstance(clean, pd.DataFrame) else pd.DataFrame(clean)
    # Apply the text guard after decoration removal, including column names.
    changes = [(i, j, safe) for i, row in enumerate(frame.itertuples(index=False, name=None))
               for j, value in enumerate(row)
               if isinstance(value, str) and (safe := _csv_text(value)) != value]
    if changes:
        frame = frame.copy(deep=True)
        for i, j, safe in changes:
            if isinstance(frame.iloc[:, j].dtype, pd.CategoricalDtype):
                frame.isetitem(j, frame.iloc[:, j].astype(object))
            frame.iat[i, j] = safe
    headers = [_csv_text(plain_text(name)) for name in frame.columns]
    return frame.to_csv(index=False, header=headers).encode('utf-8-sig')


def render_csv(ui, data, *, key, defer_download=False, cot_rows=None, ppi_view=None, policy_currency=None):
    from fx_csv_transfer import CORE_TABLES, core_guard, render
    from ppi_export import EXPORT_TABLES as PPI_TABLES, View as PriceView
    if key in PPI_TABLES or ppi_view is not None:
        if not isinstance(ppi_view, PriceView) or not ppi_view.matches(key, data):
            ui.warning("PPI-Export nicht bestätigt. Bitte Ansicht aktualisieren.")
        elif not render(ui, key, ppi_view.build, ppi_view.guard):
            ui.warning("Für den PPI-Export ist eine geschützte Sitzung erforderlich.")
        return
    from cot_export import TABLES, prepare
    if key in TABLES:
        try:
            build, guard = prepare(data, cot_rows, defer_download)
        except (ValueError, TypeError, KeyError, OverflowError, AttributeError):
            ui.warning("COT-Export nicht bestätigt. Bitte Ansicht aktualisieren.")
            return
        if not render(ui, key, build, guard):
            ui.warning("Für den COT-Export ist eine geschützte Sitzung erforderlich.")
        return
    if key in ('fx_table_policy', 'fx_table_source_details', 'fx_table_raw_core'):
        import fx_csv_transfer
        if not hasattr(fx_csv_transfer, "bind_policy") or not render(
                ui, key, lambda: table_csv(data), core_guard(key, policy_currency=policy_currency)):
            ui.warning("Für den Leitzinsexport ist eine geschützte Sitzung erforderlich.")
        return
    if key in CORE_TABLES and render(ui, key, lambda: table_csv(data), core_guard(key)):
        return
    payload = (lambda: table_csv(data)) if defer_download else table_csv(data)
    ui.download_button('Alle Daten als CSV', data=payload, file_name=key + '.csv',
                       mime='text/csv', key=key + '_csv', on_click='ignore')


def _record_markup(shown, columns, displayed, aliases, title):
    """Readable records: the key value stays beside its label, with wrapping facts."""
    records = []
    def field(index, value, tag):
        return ('<' + tag + ' data-field="' + escape(str(columns[index]), quote=True) + '">'
                + _table_cell(value, columns[index]) + '</' + tag + '>')
    # Optional attributes have no meaning for many of the 40 factor rows.
    # Keep every original field in the row detail and CSV, including real zeroes.
    def show_fact(index, row):
        if title == 'Renditen & Laufzeiten':
            return _table_text(row[index]) not in ('N/A', '—')
        if title == 'Datenstatus und Quellen' and columns[index] in (
                '5Y (%)', '10Y (%)', 'Leitzins (%)', 'Leitzins erfolgreich geprüft', 'Leitzinsstatus',
                'Amtlicher Veröffentlichungsbeleg', 'Prüfbasis', 'Datensatz', 'Quellenlink'):
            return _table_text(row[index]) not in ('N/A', '—')
        return True
    for row in shown.itertuples(index=False, name=None):
        heading = field(displayed[0], row[displayed[0]], 'h4') if displayed else ''
        primary = ''
        if len(displayed) > 1:
            index = displayed[1]
            primary = ('<div class="fx-record-primary"><span>' + escape(aliases.get(str(columns[index]), str(columns[index])))
                       + '</span>' + field(index, row[index], 'strong') + '</div>')
        facts = ''.join('<div><dt>' + escape(aliases.get(str(columns[index]), str(columns[index]))) + '</dt>'
                        + field(index, row[index], 'dd') + '</div>' for index in displayed[2:]
                        if show_fact(index, row))
        records.append('<article class="fx-record"><header>' + heading + primary + '</header>'
                       + ('<dl class="fx-record-facts">' + facts + '</dl>' if facts else '') + '</article>')
    return ('<section class="fx-record-list" aria-label="' + escape(title, quote=True) + '">'
            + (''.join(records) or '<p>Keine Einträge vorhanden.</p>') + '</section>')


def render_table(ui, data, *, title='Datentabelle', key, page_size=12, display_columns=None, layout="records", primary_columns=None, defer_download=False, **options):
    """Responsive read-only records, with complete original details and exports."""
    import pandas as pd
    frame = data if isinstance(data, pd.DataFrame) else pd.DataFrame(data)
    from cot_export import TABLES, View
    from ppi_export import EXPORT_TABLES as PPI_TABLES, View as PriceView
    prices = None
    if key in TABLES:
        rows = options.get("cot_rows")
        if not isinstance(rows, View) or not rows.visible(defer_download):
            ui.warning("COT-Sitzung geändert. Bitte Ansicht aktualisieren.")
            return
    if layout != "records":
        raise ValueError("Invalid presentation layout")
    columns = list(frame.columns)
    displayed = list(range(len(columns))) if display_columns is None else list(display_columns)
    if primary_columns is not None:
        primary = [columns.index(name) for name in primary_columns]
        displayed = primary + [index for index in displayed if index not in primary]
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
        if key in TABLES:
            render_csv(ui, frame, key=key, defer_download=defer_download, cot_rows=rows)
            if not rows.visible(defer_download):
                ui.warning("COT-Sitzung geändert. Bitte Ansicht aktualisieren.")
                return
        elif key in PPI_TABLES or "ppi_view" in options:
            prices = options.get("ppi_view")
            if not isinstance(prices, PriceView) or not prices.matches(key, frame) or not prices.visible():
                ui.warning("PPI-Ausgabe nicht bestätigt. Bitte Ansicht aktualisieren.")
                return
            render_csv(ui, frame, key=key, ppi_view=prices)
            if not prices.visible() or not prices.matches(key, frame):
                ui.warning(prices.notice)
                return
        else:
            render_csv(ui, data, key=key, defer_download=defer_download,
                       policy_currency=options.get("policy_currency"))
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

    def publish(markup):
        # Filtering, formatting or selecting a row can outlive the export check.
        if prices is not None and (not prices.matches(key, frame) or not prices.visible()):
            ui.warning(prices.notice)
            return False
        ui.markdown(markup, unsafe_allow_html=True)
        return True

    if not publish(_record_markup(shown, columns, displayed, aliases, title)):
        return
    if len(view) > page_size or query.strip():
        ui.caption(f'Zeilen {start + 1 if len(view) else 0}–{min(start + page_size, len(view))} von {len(view)} · {len(frame)} insgesamt. CSV enthält alle Daten.')
    if display_columns is not None:
        ui.caption('Weitere Angaben stehen vollständig in den Zeilendetails und im CSV-Export.')
    if len(shown):
        with ui.expander(title + ' · Vollständige Zeilendetails', expanded=False):
            ui.caption('Die Liste bleibt unverändert. Hier sind auch längere Texte vollständig lesbar.')
            labels = [f'Zeile {start + i + 1} · ' + ' · '.join(_table_text(value) for value in row[:2])
                      for i, row in enumerate(shown.itertuples(index=False, name=None))]
            selected = ui.selectbox('Zeile · ' + title, range(len(shown)),
                                    format_func=labels.__getitem__,
                                    key=key + '_details_' + str(page))
            if type(selected) is not int or not 0 <= selected < len(shown):
                selected = 0
            details = ''.join('<dt>' + escape(aliases.get(str(column), str(column))) + '</dt><dd>'
                              + escape(_table_text(value)).replace('\n', '<br>') + '</dd>'
                              for column, value in zip(columns, shown.iloc[selected]))
            publish('<dl class="fx-row-details">' + details + '</dl>')


def render_chart(ui, figure, **options):
    """Keep chart values/hover provenance, locking zoom, pan and legend changes."""
    import plotly.graph_objects as go
    display = go.Figure(figure)
    display.update_layout(dragmode=False, legend=dict(itemclick=False, itemdoubleclick=False))
    display.update_xaxes(fixedrange=True)
    display.update_yaxes(fixedrange=True)
    display.update_traces(cliponaxis=False, selector={'type': 'bar'})
    config = dict(options.pop('config', {}) or {})
    config.update(displayModeBar=False, scrollZoom=False, doubleClick=False,
                  editable=False, displaylogo=False, showTips=False, responsive=True)
    if "use_container_width" in options:
        stretch = options.pop("use_container_width")
        options.setdefault("width", "stretch" if stretch else "content")
    return ui.plotly_chart(display, config=config, **options)


def theme_url(url, mode):
    """Use Streamlit's supported embedded theme preference on the same origin."""
    parts = urlsplit(url if isinstance(url, str) else "/")
    params = [(key, value) for key, value in parse_qsl(parts.query, keep_blank_values=True)
              if key not in ('embed', 'embed_options')]
    params.extend([('embed', 'true'), ('embed_options', 'show_toolbar'),
                   ('embed_options', 'show_padding'), ('embed_options', mode + '_theme')])
    return urlunsplit((parts.scheme, parts.netloc, parts.path, urlencode(params), parts.fragment))


def render_header(ui, base="USD", quote="EUR"):
    # A query-only link keeps the current route without echoing any URL input.
    base = base if base in CURRENCY_NAMES else "USD"
    quote = quote if quote in CURRENCY_NAMES else "EUR"
    url = "?" + urlencode([("fx_base", base), ("fx_quote", quote)])
    moon = '<svg viewBox="0 0 24 24"><path d="M20.2 14.2A8.5 8.5 0 0 1 9.8 3.8 8.5 8.5 0 1 0 20.2 14.2Z"/></svg>'
    sun = '<svg viewBox="0 0 24 24"><circle cx="12" cy="12" r="3.5"/><path d="M12 2v2m0 16v2M2 12h2m16 0h2M4.93 4.93l1.42 1.42m11.3 11.3 1.42 1.42M4.93 19.07l1.42-1.42m11.3-11.3 1.42-1.42"/></svg>'
    palette = ("--fx-muted:#60646a;--fx-good:#306e59;--fx-amber:#7c5c24;--fx-red:#9e423d;--fx-table-bg:#ffffff;--fx-table-line:#e0e2e5;"
               if ui.context.theme.type == "light" else
               "--fx-muted:#a2a6ac;--fx-good:#81b8a4;--fx-amber:#d2b37d;--fx-red:#d18c89;--fx-table-bg:#101214;--fx-table-line:#272a2e;")
    ui.markdown('<style>:root{' + palette + '}</style><div class="fx-topbar"><div class="fx-brand">FX <span>/</span> Fundamentals</div>'
                '<div class="fx-theme" aria-label="Darstellung">'
                f'<a href="{escape(theme_url(url, "dark"), quote=True)}" target="_blank" rel="noopener noreferrer" aria-label="Dunkle Darstellung (neuer Tab)" title="Dunkle Darstellung (neuer Tab)">{moon}</a>'
                f'<a href="{escape(theme_url(url, "light"), quote=True)}" target="_blank" rel="noopener noreferrer" aria-label="Helle Darstellung (neuer Tab)" title="Helle Darstellung (neuer Tab)">{sun}</a>'
                '</div></div>', unsafe_allow_html=True)


def signed_score(value, digits=1, missing="—"):
    """Keep normal precision unless it would turn an observed change into zero."""
    if isinstance(value, bool) or not isinstance(value, Real):
        return missing
    try:
        if not isfinite(value):
            return missing
    except (OverflowError, ValueError, TypeError):
        return missing
    if value == 0:
        value = 0.0
    text = f"{value:+.{digits}f}"
    if value != 0 and float(text) == 0:
        from decimal import Decimal
        # Plain decimal notation keeps the existing CSV and numeric sort rules.
        return format(Decimal(f"{value:.2g}"), "+f")
    return text


def format_macro_rate(value, *, compact=False):
    """Preserve small nonzero changes in German tables and compact indicators."""
    number = signed_score(value, digits=2, missing=None)
    if number is None:
        return "N/A" if compact else "—"
    text = number.removeprefix("+")
    return text + "%" if compact else text.replace(".", ",") + " %"


def strength_ranks(rows):
    """Only compare like factor sets. Keep individual partial scores visible."""
    ready = [c for c, row in rows.items() if signed_score(row["score"], missing=None) is not None]
    if len({frozenset(rows[c]["factors"]) for c in ready}) > 1:
        ready = [c for c in ready if rows[c]["weight"] == 100]
    if len(ready) < 2:
        return {}
    visible = {c: float(signed_score(rows[c]["score"])) for c in ready}
    ready.sort(key=visible.get, reverse=True)
    return {c: 1 + sum(visible[k] > visible[c] for k in ready) for c in ready}


def strength_table(rows, ranks, at):
    """Allowlisted display fields shared by the cards and the protected CSV."""
    from live_data import FACTORS
    result = []
    label = signed_score
    for code in [*ranks, *(c for c in rows if c not in ranks)]:
        row = rows[code]
        score, factors = row["score"], row["factors"]
        missing = ["BIP" if f == "GDP" else f for f in FACTORS if f not in factors]
        state = ("Unter 50 % Abdeckung" if score is None else
                 "Vollständig" if not missing else "Teilwert")
        if "Geldpolitik" in factors:
            if row.get("policy_retry_failed") is True:
                state += " · Leitzinsprüfung fehlgeschlagen, Vorwert noch gültig"
            elif row.get("yield_retry_failed") is True:
                state += " · Renditeabruf fehlgeschlagen, Vorwert noch gültig"
        trend = ("—" if score is None else "Stark positiv" if score >= 50 else
                 "Positiv" if score >= 20 else "Neutral" if score > -20 else
                 "Negativ" if score > -50 else "Stark negativ")
        result.append({
            "Rang": f"#{ranks[code]}" if code in ranks else "—",
            "Währung": code, "CORE Score": label(score), "CORE-Abdeckung": f'{row["weight"]}%',
            "Score (nur CORE)": label(score), "Signal / Tendenz": trend,
            **{f"{f} ({weight}%)": label(factors.get(f)) for f, weight in FACTORS.items()},
            "Korrektur": "—", "Regime": "Context nicht geprüft", "Datenqualität": state,
            "Fehlende Faktoren": ", ".join(missing) or "Keine",
            "2J-Beobachtungstag": row["yield_day"] or "—", "Auswertung (UTC)": at.isoformat(),
        })
    return result


def render_strength(ui, render_market):
    from live_data import strength_snapshot
    import plotly.graph_objects as go
    import pandas as pd
    at, rows = strength_snapshot()
    if not rows:
        ui.warning("Ungültige Prüfzeit. Die Währungsübersicht und ihr Export sind gesperrt.")
        return
    ranks = strength_ranks(rows)
    full = sum(r["weight"] == 100 for r in rows.values())
    ready = sum(r["score"] is not None for r in rows.values())
    ui.caption(f'Gemeinsame Prüfung um {at:%H:%M:%S} UTC am {at:%d.%m.%Y}. '
               'Ein Einzelwert benötigt mindestens 50 % des CORE-Gewichts. '
               'Bei unterschiedlichen Faktoren erhalten nur vollständige Werte einen Rang. '
               'Für Paarsignale müssen beide Währungen vollständig geprüft sein.')
    retained = [code for code, row in rows.items() if "Geldpolitik" in row["factors"]
                and (row.get("policy_retry_failed") is True or row.get("yield_retry_failed") is True)]
    if retained:
        ui.warning("Erneute Prüfung fehlgeschlagen. Die Einzelwertung verwendet noch gültige "
                   "Vorwerte für die Geldpolitik von " + ", ".join(retained) + ".")
    first, second, phase, baseline = ui.columns(4)
    if ranks:
        def extreme(largest):
            position = (min if largest else max)(ranks.values())
            codes = [c for c in ranks if ranks[c] == position]
            return f"{codes[0]} ({signed_score(rows[codes[0]]['score'])})" if len(codes) == 1 else "Gleichstand"
        suffix = "CORE" if full else "Teilwert"
        first.metric(f"Höchster {suffix}", extreme(True))
        second.metric(f"Niedrigster {suffix}", extreme(False))
    else:
        first.metric("Mit Einzelwert", f"{ready} / {len(rows)}")
        second.metric("Vollständig geprüft", f"{full} / {len(rows)}")
    with phase:
        render_market()
    baseline.metric("CORE-Gewichte", "35 / 20 / 20 / 20 / 5")
    if ranks:
        days = {c: rows[c]["yield_day"] for c in ranks if "Geldpolitik" in rows[c]["factors"]}
        if len(set(days.values())) > 1:
            ui.warning("Die Zweijahresrenditen stammen von verschiedenen Tagen. "
                       + " · ".join(f"{c} {day or 'unbekannt'}" for c, day in days.items()))
        keys = list(reversed(ranks))
        values = [rows[c]["score"] for c in keys]
        title = "CORE-Rangfolge" if full else "Teilwerte mit gleichen Faktoren"
        texts = [signed_score(v) for v in values]
        colors = ["#397863" if v >= 20 else "#ab4f4a" if v <= -20 else "#8b6a2f" for v in values]
        ui.caption("Gleiche Anzeigewerte teilen sich einen Rang. Abdeckung · " + " · ".join(f'{c} {rows[c]["weight"]} %' for c in ranks))
    else:
        ui.caption("Die verfügbaren Einzelwerte reichen für eine gemeinsame Rangfolge nicht aus. "
                   "Die Balken zeigen das geprüfte Gewicht der verfügbaren Faktoren.")
        keys = list(reversed(rows))
        values = [rows[c]["weight"] for c in keys]
        title = "CORE-Abdeckung"
        texts = [f"{v} %" for v in values]
        colors = ["#527897"] * len(keys)
    chart = go.Figure(go.Bar(x=values, y=keys, orientation="h", marker=dict(color=colors),
                             text=texts, textposition="outside", hovertemplate="%{y} · %{text}<extra></extra>"))
    chart.update_layout(title=title, paper_bgcolor="rgba(0,0,0,0)", plot_bgcolor="rgba(0,0,0,0)",
                        yaxis=dict(tickangle=0), xaxis=dict(range=[-110, 110] if ranks else [0, 100]),
                        height=340, margin=dict(l=46, r=56, t=48, b=35))
    render_chart(ui, chart, use_container_width=True)
    ui.subheader("Kennzahlen im Vergleich")
    ui.caption("Ein Strich kennzeichnet einen fehlenden oder gesperrten Wert. "
               "Ein fehlender Rang bedeutet, dass die Vergleichsbasis fehlt. "
               "Beim PMI bleiben die Originalreihen bis zur Freigabe gesperrt. "
               "Der 2J-Beobachtungstag kann je nach Markt abweichen.")
    frame = pd.DataFrame(strength_table(rows, ranks, at))
    render_table(ui, frame, title="Währungsrangliste", key="fx_table_ranking",
                 layout="records", display_columns=(1, 2, 0, 3, 13, 14, 5, 6, 15, 7, 8, 9, 10))


def render_overview(ui, overview, rows, base, quote):
    """Format the caller's already-qualified rows, retaining missing values."""
    available = sum(row['Status'] == 'Verfügbar' for row in rows)
    columns = [('Geldpolitik', '2J-Rendite (%)'), ('Inflation', 'Inflation (% zum Vorjahr)'),
               ('Arbeitsmarkt', 'Arbeitslosenquote (%)'), ('PMI', 'PMI (Index)'),
               ('GDP', 'Reales GDP (% zum Vorjahr)')]
    body = {}
    coverage = {}
    labels = {'Geldpolitik': '2J-Rendite (%)', 'Inflation': 'Inflation YoY (%)',
              'Arbeitsmarkt': 'Arbeitslosenquote (%)', 'PMI': 'PMI (Index)', 'GDP': 'BIP YoY (%)'}
    for item in overview:
        currency = item['Währung']
        coverage[currency] = item['Gewichtete CORE-Abdeckung']
        facts = []
        for factor, label in columns:
            value = item[label]
            row = next(r for r in rows if r['Währung'] == currency and r['Faktor'] == factor)
            if value == '—' or row.get('Status') != 'Verfügbar':
                from live_data import _overview_gap
                note = _overview_gap(row) or 'Gesperrt'
                content = '<span class="fx-unavailable">—</span><small>' + escape(note) + '</small>'
            else:
                number, _, period = value.partition(' · ')
                provisional = row['Veröffentlichungsstatus'] == 'Amtlich vorläufig'
                aging = factor == "Geldpolitik" and row.get("Aktualität") == "AGING"
                state = 'fx-provisional' if provisional or aging else 'fx-verified'
                status = 'Amtlich vorläufig' if provisional else 'Geprüft'
                marker = '<span class="fx-provisional"> vorl.</span>' if provisional else ''
                if row.get('Letzter Abruf') == 'Fehlgeschlagen; letzter geprüfter Wert':
                    note = ("Leitzinsprüfung fehlgeschlagen" if factor == "Geldpolitik"
                            and str(row.get("Grund", "")).startswith("Leitzinsprüfung fehlgeschlagen.")
                            else "Abruf fehlgeschlagen")
                    marker += f'<span class="fx-provisional"> · {note}</span>'
                    status = 'Letzter geprüfter Wert'
                    state = 'fx-provisional'
                content = (escape(number) + marker + '<small class="' + state + '">'
                           + escape(period) + '<span class="fx-sr-only"> · ' + status + '</span></small>')
            facts.append('<div><dt>' + escape(labels[factor]) + '</dt><dd>' + content + '</dd></div>')
        selected = ' fx-selected' if currency in (base, quote) else ''
        heading = ('<h4>' + escape(currency) + '<small>' + escape(CURRENCY_NAMES.get(currency, currency))
                   + ' · ' + escape(item['Faktoren']) + ' Faktoren</small></h4>')
        primary = ('<div class="fx-record-primary"><span>CORE-Abdeckung</span><strong>'
                   + escape(item['Gewichtete CORE-Abdeckung']) + '</strong></div>')
        body[currency] = ('<article class="fx-record' + selected + '"><header>' + heading + primary
                    + '</header><dl class="fx-record-facts">' + ''.join(facts) + '</dl></article>')
    reasons = []
    pair = list(dict.fromkeys((base, quote)))
    for currency in pair:
        missing = [row['Faktor'] for row in rows if row['Währung'] == currency and row['Status'] != 'Verfügbar']
        reasons.append(f'<p><strong>{escape(currency)}</strong> {escape(", ".join(missing) or "Vollständig geprüft")}</p>')
    complete = base != quote and coverage.get(base) == coverage.get(quote) == '100%'
    pair_label = ('Zwei Währungen wählen' if base == quote else
                  'Daten vollständig' if complete else 'Signal gesperrt')
    remaining = [markup for code, markup in body.items() if code not in pair]
    records = ('<section class="fx-record-list fx-overview" aria-label="Fundamentaldaten">'
               + ''.join(body.get(code, '') for code in pair)
               + (f'<details class="fx-remaining"><summary>Weitere Währungen ({len(remaining)})</summary>'
                  + ''.join(remaining) + '</details>' if remaining else '') + '</section>')
    ui.markdown('<div class="fx-summary"><div><label>Geprüfte Faktoren</label>'
                f'<strong class="fx-good">{available}<small> / 40</small></strong></div>'
                f'<div><label>Gesperrte Faktoren</label><strong class="fx-amber">{40 - available}</strong></div>'
                '<div><label>Universum</label><strong>8<small> Währungen</small></strong></div>'
                '<div><label>Paarfreigabe</label><p>100 % je Währung erforderlich</p></div></div>'
                '<div class="fx-workspace"><section><div class="fx-section-title">Fundamentaldaten</div>' + records
                + '<p class="fx-note">Wert · Referenzperiode. Abdeckung ist keine Trefferwahrscheinlichkeit.</p></section>'
                '<aside class="fx-pair"><div class="fx-eyebrow">Paaranalyse</div>'
                f'<div class="fx-pair-title">{escape(base)} <span>/</span> {escape(quote)}</div>'
                f'<div class="fx-pair-state {"fx-complete" if complete else ""}">{pair_label}</div>'
                + ''.join(f'<p>{escape(code)} · {escape(coverage.get(code, "—"))} Abdeckung</p>'
                          for code in pair)
                + '<hr><div class="fx-eyebrow">Fehlende Faktoren</div>' + ''.join(reasons)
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
[data-testid="stExpander"] > details {
    border:0!important;
    border-bottom:1px solid var(--fx-line)!important;
    border-radius:0!important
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
    border:0; border-bottom:1px solid var(--fx-line); border-radius:0;
    background:transparent; padding:14px 0; height:100%;
}
[data-testid="stMetricLabel"] { font-size:.71rem; }
[data-testid="stMetricValue"] { letter-spacing:-.5px; }
[role="tabpanel"] [data-testid="stMetricValue"] p { font-size:1.45rem!important; font-weight:400; }
[role="tabpanel"] [data-testid="stMetricLabel"] p { font-size:.71rem!important; }
[data-testid="stMetricValue"] > div, [data-testid="stMetricValue"] p { display:block!important; min-width:0!important; max-width:100%!important; white-space:normal!important; overflow-wrap:anywhere!important; overflow:visible!important; text-overflow:clip!important; -webkit-line-clamp:unset!important; }
[data-testid="stDataFrame"], [data-testid="stTable"] {
    border:1px solid var(--fx-line); border-radius:4px;
}
[data-testid="stPlotlyChart"] [data-testid="stElementToolbar"],
[data-testid="stPlotlyChart"] .modebar { display:none!important; }
/* Center multi-line hover text inside either left- or right-facing labels. */
[data-testid="stPlotlyChart"] .hovertext .nums[text-anchor="start"] {
    text-anchor:middle!important; transform-box:fill-box; transform:translateX(50%);
}
[data-testid="stPlotlyChart"] .hovertext .nums[text-anchor="end"] {
    text-anchor:middle!important; transform-box:fill-box; transform:translateX(-50%);
}
[data-testid="stPlotlyChart"] {
    border:0; border-radius:0; padding:0; background:transparent;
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
/* During the Streamlit expander animation, scrolling can move a CSV
   button between pointerdown and pointerup. Keep its layout space until
   the container stops clipping its contents. */
[data-testid="stExpander"] > details[style*="overflow: hidden"] [data-testid="stDownloadButton"] button,
[data-testid="stExpander"] > details[style*="overflow:hidden"] [data-testid="stDownloadButton"] button {
    visibility:hidden;
}
/* During a rerun Streamlit can retire a media file while its old button
   is still on screen. Preserve its space, but remove it from focus and clicks. */
[data-stale="true"] [data-testid="stDownloadButton"] {
    position:relative; cursor:progress;
}
[data-stale="true"] [data-testid="stDownloadButton"] button {
    visibility:hidden;
}
[data-stale="true"] [data-testid="stDownloadButton"]::after {
    content:"Export wird aktualisiert"; position:absolute; inset:0;
    display:flex; align-items:center; justify-content:center;
    font-size:.78rem; line-height:1.25; text-align:center; color:var(--fx-text);
}
[data-testid="stExpander"] summary { padding:.7rem 0; }
[data-testid="stExpander"] summary p { font-size:.77rem; }
[data-testid="stAlert"] { border:0; border-left:2px solid currentColor; border-radius:0; }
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
.fx-bias { margin:.6rem 0 1rem!important; border:0!important; border-bottom:1px solid var(--fx-line)!important; border-radius:0!important; background:transparent!important; padding:18px 0!important; }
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
    [data-testid="stMetric"] { padding:12px 0; }
    [role="tabpanel"] h2 { font-size:1.2rem!important; }
    .fx-bias { padding:15px 0!important; }
}

/* Read-only data records: wrap facts and retain complete text at every width. */
.fx-currency-code { font-size:.77rem; letter-spacing:.5px; font-weight:600; }
.fx-table-status { display:inline-block; padding:1px 7px; border-radius:3px; font-size:.65rem; line-height:20px; color:var(--fx-muted); background:var(--fx-surface); }
.fx-table-status-good { color:var(--fx-good); background:color-mix(in srgb,var(--fx-good) 8%,transparent); }
.fx-table-status-warning { color:var(--fx-amber); background:color-mix(in srgb,var(--fx-amber) 8%,transparent); }
.fx-table-status-error { color:var(--fx-red); background:color-mix(in srgb,var(--fx-red) 8%,transparent); }
.fx-sr-only { position:absolute; width:1px; height:1px; padding:0; margin:-1px; overflow:hidden; clip:rect(0,0,0,0); white-space:nowrap; border:0; }
.fx-record-list { width:100%; min-width:0; display:grid; gap:0; margin:12px 0; }
.fx-record { min-width:0; border:0; border-bottom:1px solid var(--fx-line); border-radius:0; padding:20px 0; background:transparent; }
.fx-record.fx-selected { background:transparent; }
.fx-record.fx-selected h4 { font-weight:600; }
.fx-record header { display:flex; flex-wrap:wrap; align-items:center; justify-content:space-between; gap:12px 24px; min-height:42px; }
.fx-record h4 { flex:1 1 200px; min-width:0; margin:0; padding:0; font-size:.86rem; font-weight:500; overflow-wrap:anywhere; }
.fx-record h4 small { display:block; font-size:.7rem; font-weight:400; color:var(--fx-muted); margin-top:3px; }
.fx-record-primary { flex:0 1 auto; min-width:0; text-align:right; }
.fx-record-primary > span { display:block; color:var(--fx-muted); font-size:.63rem; margin-bottom:4px; }
.fx-record-primary strong { display:block; font-size:1.2rem; font-weight:500; font-variant-numeric:tabular-nums; overflow-wrap:anywhere; }
.fx-record-facts { display:grid; grid-template-columns:repeat(auto-fit,minmax(min(100%,180px),1fr)); gap:14px 24px; margin:12px 0 0; padding-top:0; border-top:0; }
.fx-record-facts > div { min-width:0; }
.fx-record-facts dt { color:var(--fx-muted); font-size:.63rem; font-weight:400; margin:0 0 5px; }
.fx-record-facts dd { font-size:.78rem; line-height:1.65; margin:0; overflow-wrap:anywhere; }
.fx-record .fx-table-status { white-space:normal; }
@media(max-width:640px) { .fx-record { padding:18px 0; } .fx-record-facts { gap:12px; } }
.fx-macro-pair header, .fx-releases header {
    display:grid; grid-template-columns:minmax(0,1.15fr) minmax(0,1fr); gap:12px;
}
.fx-releases .fx-record-primary strong { font-size:1rem; }
.fx-macro-pair .fx-record-facts { grid-template-columns:repeat(2,minmax(0,1fr)); gap:14px; }
.fx-macro-pair .fx-record-primary strong { font-size:.88rem; }
.fx-macro-pair dd small { display:block; font-size:.72rem; color:var(--fx-muted); }
.fx-macro-pair .fx-record-facts dd { font-size:1.04rem; font-variant-numeric:tabular-nums; }
.fx-overview .fx-record-facts { grid-template-columns:repeat(auto-fit,minmax(min(100%,110px),1fr)); gap:16px; }
.fx-overview dd { font-size:1rem; font-variant-numeric:tabular-nums; }
.fx-overview dd small { display:block; font-size:.65rem; line-height:1.6; color:var(--fx-muted); }
[data-testid="stSidebar"] .fx-record { padding:10px 0; }
[data-testid="stSidebar"] .fx-record header { display:grid; grid-template-columns:minmax(0,1fr) minmax(0,1fr); gap:6px; }
[data-testid="stSidebar"] .fx-record h4 { font-size:.73rem; }
[data-testid="stSidebar"] .fx-record h4 small { display:none; }
[data-testid="stSidebar"] .fx-record-primary strong { font-size:.9rem; }
[data-testid="stSidebar"] .fx-record-primary > span { font-size:.6rem; overflow-wrap:anywhere; }
[data-testid="stMetricValue"], [data-testid="stMetricLabel"] p { white-space:normal!important; overflow-wrap:anywhere; overflow:visible; text-overflow:clip; }
[data-testid="stMarkdownContainer"] code, [data-testid="stMarkdownContainer"] pre { white-space:pre-wrap; overflow-wrap:anywhere; }
.fx-row-details { min-width:0; width:100%; display:grid; grid-template-columns:180px minmax(0,1fr); gap:0 24px; font-size:.78rem; }
.fx-row-details dt,.fx-row-details dd { margin:0; padding:12px 0; border-bottom:1px solid var(--fx-line); line-height:1.7; overflow-wrap:anywhere; white-space:pre-wrap; }
.fx-row-details dt { color:var(--fx-muted); font-weight:400; }
.fx-workspace > section { min-width:0; }
.fx-remaining summary { cursor:pointer; padding:15px 0; font-size:.85rem; font-weight:500; }
.fx-remaining summary:hover { text-decoration:underline; }
.fx-overview .fx-record h4 { flex:0 1 auto; padding:0!important; }
.fx-overview .fx-record header { gap:8px 12px; }
.fx-overview .fx-record-facts dt { font-size:.72rem; }
.fx-overview .fx-record-facts dd small { font-size:.72rem; }
.fx-record h4 > div { margin-right:0!important; }
@media(max-width:640px) {
    .fx-workspace { gap:12px; }
    .fx-overview .fx-record-facts { gap:10px 14px; }
}
.fx-pair-title { margin:12px 0; }
[data-testid="stSidebar"] .fx-row-details { grid-template-columns:minmax(0,1fr); }
@media(max-width:640px) {
    .fx-row-details { grid-template-columns:minmax(0,1fr); }
    .fx-row-details dt { border:0; padding-bottom:0; }
    .fx-row-details dd { padding-top:4px; }
}
</style>
"""
