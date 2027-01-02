"""Operator-only economic surprise research; never calls a data provider."""
import json
from datetime import datetime, timezone
from pathlib import Path

from economic_surprise import (CURRENCIES, HALFLIFE_DAYS, INDICATORS, MIN_BASELINE,
                               MIN_GROUPS, WINDOW_DAYS, analyse, append_event, read_ledger)


def _display_time(value):
    return datetime.fromisoformat(value).astimezone(timezone.utc).strftime("%d.%m.%Y %H:%M UTC")


def _coverage_note(summary):
    recorded, complete = summary["recorded_groups"], summary["standardized_groups"]
    if not recorded:
        return f"Kein Erstwert in den letzten {WINDOW_DAYS} Tagen dokumentiert."
    notes = [f"{complete} von {recorded} Veröffentlichungsgruppen standardisierbar."]
    if recorded < MIN_GROUPS:
        notes.append(f"Mindestens {MIN_GROUPS} Gruppen erforderlich.")
    if complete < recorded:
        notes.append("Für jede Gruppe braucht es genügend frühere Prognosefehler mit Streuung.")
    return " ".join(notes)


def _display_number(value, digits, *, signed=False):
    """Keep a genuine zero distinct from a small nonzero error or index."""
    sign = "+" if signed else ""
    if value == 0:
        value = abs(value)
    if value and abs(value) < 0.5 * 10 ** -digits:
        return format(value, sign + ".3g")
    return format(value, f"{sign}.{digits}f")


def _standardized(row):
    if row["z"] is not None:
        return _display_number(row["z"], 2, signed=True) + " σ"
    if row["baseline_count"] < MIN_BASELINE:
        return f"{row['baseline_count']} von {MIN_BASELINE} nötigen Vorwerten"
    return "Keine Streuung der früheren Prognosefehler"


def _show_error(st):
    st.error("Eintrag nicht übernommen. Prüfen Sie vollständige Werte, Bezugsperiode, Zeitzone, "
             "Quellen und die Reihenfolge der Erfassung. Bestehende Einträge bleiben unverändert.")


def _capture_consensus(st, path):
    with st.expander("Erwartung vor der Veröffentlichung erfassen"):
        st.caption("Die Erfassungszeit setzt der Server. Nach dem Termin ist eine neue Erwartung "
                   "nicht mehr zulässig. Keine Schlüssel oder privaten Links eingeben.")
        with st.form("surprise_consensus_form", clear_on_submit=False):
            currency = st.selectbox("Währung", CURRENCIES, key="surprise_ccy")
            indicator = st.selectbox("Kennzahl", tuple(INDICATORS),
                                     format_func=lambda k: INDICATORS[k][0], key="surprise_indicator")
            definition = st.text_input("Originalreihenkennung / genaue Definition", max_chars=80, key="surprise_definition")
            st.caption("Einheit: Prozentwerte in Prozentpunkten eingeben (3,1 % als 3,1); "
                       "Beschäftigungsänderung in Tausend Personen. YoY, MoM und annualisiertes QoQ nicht mischen.")
            adjustment = st.selectbox("Saisonbereinigung", ("SA", "NSA"), key="surprise_adjustment")
            frequency = st.selectbox("Bezugsfrequenz", ("monthly", "quarterly", "rolling_3_months"), key="surprise_frequency")
            period_start = st.text_input("Beginn der Bezugsperiode (YYYY-MM-DD)", key="surprise_period_start")
            period_end = st.text_input("Ende der Bezugsperiode (YYYY-MM-DD)", key="surprise_period_end")
            scheduled = st.text_input("Geplanter Termin mit Zeitzone", placeholder="YYYY-MM-DDTHH:MM:SS+00:00", key="surprise_scheduled")
            poll = st.text_input("Konsensanbieter / Umfragekennung", max_chars=80, key="surprise_poll")
            consensus = st.number_input("Konsens", value=None, format="%.4f", key="surprise_consensus_value")
            source = st.text_input("Konsensquelle (öffentlicher HTTPS-Link ohne Query)", key="surprise_consensus_source")
            confirmed = st.checkbox("Ich habe Kennzahl, Einheit, Bezugsperiode und Saisonbereinigung abgeglichen; "
                                    "dies ist der vor dem Termin vorliegende Konsens.", key="surprise_consensus_confirm")
            save = st.form_submit_button("Erwartung einfrieren")
        if save:
            if not confirmed:
                st.error("Bitte den fachlichen Abgleich bestätigen.")
                return
            data = dict(currency=currency, indicator=indicator, series_definition=definition, adjustment=adjustment, frequency=frequency,
                        period_start=period_start, period_end=period_end, scheduled_at=scheduled,
                        poll=poll, consensus=consensus, consensus_url=source)
            try:
                append_event(path, "consensus", data, authorized=True)
            except (OSError, ValueError, TypeError, KeyError, OverflowError):
                _show_error(st)
            else:
                st.success("Erwartung mit Serverzeit eingefroren. Noch kein Istwert und kein Signal.")
                st.rerun()


def _capture_actual(st, path, document):
    from economic_surprise import _validate
    rows = _validate(document, datetime.now(timezone.utc))
    if not rows:
        return
    with st.expander("Erstveröffentlichung oder Revision dokumentieren"):
        by_id = {r["id"]: r for r in rows}
        frequencies = {"monthly": "monatlich", "quarterly": "vierteljährlich",
                       "rolling_3_months": "gleitende drei Monate"}

        def label(key):
            r = by_id[key]
            return (f"{r['currency']} · {INDICATORS[r['indicator']][0]} · {r['adjustment']} · "
                    f"{frequencies[r['frequency']]} · {r['period_start']} – {r['period_end']} · "
                    f"{r['series_definition']} · {r['poll']}")

        with st.form("surprise_actual_form"):
            key = st.selectbox("Eingefrorene Erwartung", tuple(by_id), format_func=label, key="surprise_release_id")
            kind = st.selectbox("Fassung", ("first_release", "revision"),
                               format_func=lambda k: "Erstveröffentlichung" if k == "first_release" else "Revision", key="surprise_release_kind")
            value = st.number_input("Amtlich veröffentlichter Wert", value=None, format="%.4f", key="surprise_actual_value")
            published = st.text_input("Tatsächliche Veröffentlichungszeit mit Zeitzone", key="surprise_published")
            source = st.text_input("Amtlicher Veröffentlichungsbeleg (HTTPS ohne Query)", key="surprise_actual_source")
            confirmed = st.checkbox("Fassung, Quelle und Definition sind geprüft; ein revidierter Wert wird nicht "
                                    "als Erstveröffentlichung eingetragen.", key="surprise_actual_confirm")
            save = st.form_submit_button("Veröffentlichung dokumentieren")
        if save:
            if not confirmed:
                st.error("Bitte Fassung und Quellenabgleich bestätigen.")
                return
            try:
                append_event(path, kind, dict(id=key, actual=value, published_at=published, actual_url=source), authorized=True)
            except (OSError, ValueError, TypeError, KeyError, OverflowError):
                _show_error(st)
            else:
                st.success("Veröffentlichung dokumentiert. Revisionen ändern den ursprünglichen Surprise-Wert nicht.")
                st.rerun()


def _options_research(st):
    st.markdown("**Optionskontext · Quellenprüfung**")
    st.caption("Noch kein Optionsfeed abgenommen. Es werden keine Put-/Call-, Volatilitäts- oder Open-Interest-Werte erfunden.")
    for label, url in (
        ("CME: FX-Volumen und Open Interest", "https://www.cmegroup.com/market-data/browse-data/fx-volume.html"),
        ("CME: FX-Optionen und Laufzeiten", "https://www.cmegroup.com/markets/fx/fx-options-on-futures"),
        ("CME: Volatilität und Konventionen", "https://www.cmegroup.com/articles/2026/the-fx-options-vol-converter.html"),
    ):
        st.markdown(f"[{label}]({url})")
    st.caption("Zu prüfen: Put/Call getrennt nach Volumen und offenen Positionen; 25-Delta-Skew und "
               "Volatilität bei gleicher Laufzeit. CME JPY/USD ist nicht USD/JPY. "
               "COT-Kombinationsdaten ersetzen keine Optionskette. Links erteilen keine Datenrechte; keine automatischen Abrufe.")


def render_surprise_research(st, directory, operator_authorized=False, private_options_reader=None):
    st.subheader("Economic Surprise & Optionskontext")
    st.caption("Getrennte Forschung. Kein Einfluss auf CORE, Gewichte, Paarfreigabe oder historische Scores.")
    if operator_authorized is not True:
        st.info("Die manuelle Surprise-Erfassung und ihre Daten sind im geschützten Betreiberzugang verfügbar. "
                "Ein automatischer Konsens- oder Optionsfeed ist noch nicht freigegeben.")
        return
    from options_context import render_private_options_status
    _options_research(st)
    render_private_options_status(st, private_options_reader, operator_authorized=True)
    st.caption("Keine Kontraktgröße, Prämienwährung oder IV-Jahresbasis angenommen. "
               "Put/Call- und Skew-Kennzahlen bleiben ohne passende Daten gesperrt.")
    st.markdown("**Economic Surprise · privates Journal**")
    from dashboard_ui import render_chart, render_table
    import pandas as pd
    path = Path(directory) / ".economic_surprise_ledger.json"
    st.caption("Manuell dokumentierte Quellenbelege, keine automatische Quellenverifikation. "
               "Erfasst seit Beginn dieses Journals; keine rekonstruierte Historie und keine Erfolgswahrscheinlichkeit.")
    try:
        document = read_ledger(path)
        result = analyse(document)
    except (OSError, ValueError, TypeError, KeyError, OverflowError):
        st.error("Surprise-Journal ist nicht verlässlich lesbar. Keine Werte oder Änderungen freigegeben.")
        return
    currency = st.selectbox("Surprise-Währung", CURRENCIES, key="surprise_view_ccy")
    for column, summary in zip(st.columns(3), [s for s in result["summaries"] if s["currency"] == currency]):
        value = summary["value"]
        column.metric(summary["category"], "N/A" if value is None else _display_number(value, 2, signed=True) + " σ")
        column.caption(_coverage_note(summary))
        if summary["last_published_at"]:
            column.caption("Letzter dokumentierter Erstwert am " + _display_time(summary["last_published_at"]))
    st.caption("Berechnet am " + _display_time(result["as_of"]))
    st.caption("Die Abdeckung bezieht sich nur auf dieses Journal, nicht auf alle Marktveröffentlichungen. "
               "Positive Inflation heißt höher als erwartet; das ist keine bullische Währungsbewertung.")
    rows = [r for r in result["records"] if r["currency"] == currency]
    if rows:
        table = [{"Kennzahl": INDICATORS[r["indicator"]][0], "Reihe": r["series_definition"], "Periode": f"{r['period_start']} – {r['period_end']}",
                  "Einheit": INDICATORS[r["indicator"]][2], "Bereinigung": r["adjustment"],
                  "Konsens": _display_number(r["consensus"], 4), "Erstwert": _display_number(r["actual"], 4),
                  "Abweichung": _display_number(r["raw"], 4, signed=True),
                  "Standardisiert": _standardized(r),
                  "Frühere Fehler": r["baseline_count"], "Revisionen": r["revision_count"],
                  "Konsens erfasst": r["captured_at"], "Veröffentlicht": r["published_at"],
                  "Istwert erfasst": r["recorded_at"], "Konsensquelle": r["consensus_url"],
                  "Istwertquelle": r["first_release"]["actual_url"]} for r in reversed(rows)]
        render_table(st, pd.DataFrame(table), title="Dokumentierte Überraschungen", key="surprise_records", defer_download=True,
                     page_size=6,
                     display_columns=(0, 2, 5, 6, 7, 8),
                     primary_columns=("Kennzahl", "Periode", "Abweichung", "Standardisiert"))
        scored = [r for r in rows if r["z"] is not None]
        if scored:
            import plotly.graph_objects as go
            figure = go.Figure(go.Bar(x=[r["published_at"] for r in scored], y=[r["z"] for r in scored],
                                     text=[INDICATORS[r["indicator"]][0] for r in scored], marker_color="#a4a8ae",
                                     customdata=[_standardized(r) for r in scored],
                                     hovertemplate="%{text}<br>%{customdata}<extra></extra>"))
            figure.update_layout(title="Standardisierte Einzelveröffentlichungen", xaxis_title="Veröffentlichung",
                                 yaxis_title="Überraschung (σ)", height=320, dragmode=False)
            figure.update_xaxes(type="date", tickangle=0, tickformat="%d.%m.%Y")
            render_chart(st, figure, use_container_width=True)
    else:
        st.info("Noch keine dokumentierte Erstveröffentlichung für diese Währung. Fehlend ist nicht neutral oder null.")
    pending = [r for r in result["pending"] if r["currency"] == currency]
    if pending:
        st.caption(f"{len(pending)} eingefrorene Erwartungen ohne dokumentierten Erstwert. "
                   "Auch nach dem Termin wird kein Wert automatisch angenommen.")
    with st.expander("Berechnung und Datenstatus"):
        st.write(f"Standardisierung erst ab {MIN_BASELINE} früher erfassten Fehlern derselben Kennzahl, Einheit, "
                 "Bereinigung, Frequenz und Konsensumfrage. Stichprobenstreuung aus höchstens 36 früheren Fehlern; "
                 "kein aktueller oder späterer Wert in der Baseline. Nullstreuung ergibt N/A. Einzelwerte werden bei ±3 σ begrenzt.")
        st.write(f"Gemeinsam veröffentlichte Kennzahlen derselben Kategorie erhalten zusammen eine Stimme. "
                 f"Index: Mittelwert der zeitlich abgeschwächten Releasegruppen im {WINDOW_DAYS}-Kalendertage-Fenster; "
                 f"Halbwertszeit {HALFLIFE_DAYS} Kalendertage. Mindestens {MIN_GROUPS} Gruppen, "
                 "und jede im Journal erfasste Gruppe des Fensters muss standardisierbar sein. "
                 "Arbeitslosenquote wird für die Arbeitsmarkteinordnung invertiert; Inflation bleibt separat.")
        st.caption("Research-Einstellungen, kein optimiertes oder validiertes Handelsmodell. "
                   "Fehlende vollständige Releasekalender und Konsensfeeds verhindern eine marktweite Vollständigkeitsbehauptung.")
    st.warning("Das Journal liegt nur auf diesem App-Server. Streamlit-Neustarts oder Neuinstallationen können lokale "
               "Daten verlieren. Den privaten JSON-Nachweis regelmäßig herunterladen; er wird nicht nach GitHub geschrieben.")
    st.download_button("Privaten Journal-Nachweis herunterladen", lambda: json.dumps(document, indent=2, ensure_ascii=False),
                       file_name="economic-surprise-private-journal.json", mime="application/json", key="surprise_export")
    _capture_consensus(st, path)
    _capture_actual(st, path, document)
