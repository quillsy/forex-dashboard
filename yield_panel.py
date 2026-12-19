"""Presentation of dated, verified curve points. Never collect data or score a curve."""
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal

LABELS = {"USD": "USA", "EUR": "Deutschland", "JPY": "Japan"}
DE = "Bundesbank (Germany 2Y benchmark; BBSSY.D.REN.EUR.A610.000000WT0202.A)"


def spread(longer, shorter):
    distance = (Decimal(str(longer)) - Decimal(str(shorter))) * 100
    return (format(distance.normalize(), "+f").replace(".", ",") if distance else "0") + " BP"


def comparison_note(bond):
    if bond.get("2Y Rendite") == "N/A":
        return "Kein freigegebener Ausgangswert für die Kurve."
    d = date.fromisoformat(bond["Beobachtungstag"])
    end = d.replace(day=1) - timedelta(days=1)
    notes = []
    for period, day in (("1W", d - timedelta(days=7)), ("1M", end.replace(day=min(d.day,end.day)))):
        if bond.get(f"Veränderung {period} (2Y)") == "N/A":
            why = "Wochenende" if day.weekday() >= 5 else "kein bestätigter Archivwert"
            notes.append(f"{period} offen am {day:%d.%m.%Y} ({why})")
    return " · ".join(notes)


def prepare(bonds, factors, now=None, reader=None):
    """Expand only the displayed table. Preserve all CORE observations and statuses."""
    now = now or datetime.now(timezone.utc)
    rows = {r["Währung"]: r for r in factors if r.get("Faktor") == "Geldpolitik"}
    curves = {}
    for bond in bonds:
        code = bond["Währung"]
        row = rows.get(code, {})
        day = bond.get("Beobachtungstag")
        two = row.get("Wert")
        # Rebuild optional columns even on an early exit. The same table may
        # be projected again after its source, deadline or latest check changes.
        bond.update({"5Y Rendite": "N/A", "10Y Rendite": "N/A", "Status (5Y)": "Nicht verfügbar",
                     "Quelle 5Y": "N/A", "Quelle 10Y": "N/A", "10Y minus 2Y": "N/A",
                     "5Y minus 2Y": "N/A", "10Y minus 5Y": "N/A",
                     "Datenhinweis": "Keine bestätigte Zweijahresrendite."})
        if (code not in LABELS or row.get("Status") != "Verfügbar" or day != row.get("Referenzperiode")
                or not day or type(two) not in (float, int) or not (0 if code=="USD" else -5) <= two <= 30
                or bond.get("2Y Rendite") == "N/A"):
            continue
        try:
            if date.fromisoformat(day) > now.date() or date.fromisoformat(day).weekday() > 4:
                continue
            note = comparison_note(bond)
        except (ValueError, TypeError, OverflowError):
            continue
        if row.get("Letzter Abruf") != "Siehe Prüfzeit":
            bond["Datenhinweis"] = "Die letzte Prüfung ist fehlgeschlagen. Zusatzlaufzeiten bleiben gesperrt."
            continue
        rates = {y: row.get(f"{y}Y (%)") for y in (5,10)}
        if code == "EUR":
            rates = {}
            if row.get("Quelle") == DE:
                if reader is None:
                    from euro_curve import rates_for
                    reader = rates_for
                rates = reader(day, now)
        valid = {y: rate for y, rate in rates.items() if y in (5,10) and type(rate) in (float,int)
                 and (0 if code=="USD" else -5) <= rate <= 30}
        issuer = {"USD": "US Treasury", "JPY": "Japan MOF", "EUR": "Source: Deutsche Bundesbank"}[code]
        precision = 3 if code == "JPY" else 2
        for y, rate in valid.items():
            bond[f"{y}Y Rendite"] = f"{rate:.{precision}f} %".replace(".", ",")
            bond[f"Quelle {y}Y"] = issuer
        if 10 in valid:
            bond["10Y minus 2Y"] = spread(valid[10], two)
        if 5 in valid:
            bond["Status (5Y)"] = "Geprüft"
            bond["5Y minus 2Y"] = spread(valid[5], two)
        if len(valid) == 2:
            bond["10Y minus 5Y"] = spread(valid[10], valid[5])
            curves[code] = (day, (two, valid[5], valid[10]))
        else:
            note = " · ".join(filter(None, [note, "Zusatzlaufzeiten für diesen Tag unvollständig"]))
        bond["Datenhinweis"] = note or "Beide Vergleichstage bestätigt."
    return curves


def figure(curves, light):
    import plotly.graph_objects as go
    fig = go.Figure()
    colors = ("#236a58","#885818","#365fa5") if light else ("#81d6b7","#f5bc73","#98bafa")
    for (code, label), color, shape in zip(LABELS.items(),colors,("circle","square","diamond")):
        if code not in curves:
            continue
        day, rates = curves[code]
        fig.add_scatter(x=[2,5,10], y=list(rates), name=code, mode="lines+markers",
                        line=dict(color=color, width=2), marker=dict(size=8, symbol=shape),
                        text=[f"{v:.{3 if code=='JPY' else 2}f} %".replace(".",",") for v in rates],
                        hovertemplate=label+" · "+day+"<br>%{x} Jahre · %{text}<extra></extra>")
    fig.update_layout(height=315, margin=dict(t=10,b=10,l=10,r=12),
                      xaxis=dict(tickvals=[2,5,10], ticktext=["2 Jahre","5 Jahre","10 Jahre"],range=[1.4,10.6]),
                      yaxis=dict(ticksuffix=" %",automargin=True), legend=dict(orientation="h"),
                      paper_bgcolor="rgba(0,0,0,0)",plot_bgcolor="rgba(0,0,0,0)", hovermode="x unified")
    return fig


def render(ui, curves):
    from dashboard_ui import render_chart
    ui.markdown("#### Zinskurven · 2, 5 und 10 Jahre")
    if not curves:
        ui.caption("Zurzeit liegen für keinen Markt alle drei Laufzeiten vom selben Handelstag vor.")
        return
    ui.caption(" · ".join(f"{LABELS[c]} ({c}) {date.fromisoformat(curves[c][0]):%d.%m.%Y}"
                         for c in LABELS if c in curves))
    render_chart(ui, figure(curves, ui.context.theme.type == "light"), use_container_width=True)
    ui.caption("Die Linien verbinden drei gemessene Laufzeiten. Die Stichtage können je Markt abweichen. "
               "Ein negativer Abstand bedeutet, dass die kürzere Anleihe höher rentiert.")
    if "EUR" in curves:
        ui.caption("Source: Deutsche Bundesbank. EUR zeigt die jeweils aktuellen deutschen Bundeswertpapiere. "
                   "Die Restlaufzeiten variieren und die Referenzpapiere wechseln. "
                   "Alle Laufzeitabstände sind eigene Berechnungen ohne Einfluss auf CORE.")
