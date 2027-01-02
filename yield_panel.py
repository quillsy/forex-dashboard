"""Presentation of dated, verified curve points. Never collect data or score a curve."""
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
from functools import lru_cache
from pathlib import Path

LABELS = {"USD": "USA", "EUR": "Deutschland", "JPY": "Japan"}
DE = "Bundesbank (Germany 2Y benchmark; BBSSY.D.REN.EUR.A610.000000WT0202.A)"


# For display only. Bank of Japan 2026/27 holiday schedule and MOF timing.
# https://www.boj.or.jp/en/about/outline/holi.htm
# https://www.mof.go.jp/faq/jgbs/04hf.htm
# https://www.mof.go.jp/jgbs/reference/interest_rate/p230729.htm
_JP_CLOSURES = {
    2026: frozenset((101, 102, 103, 112, 211, 223, 320, 429, 503, 504, 505, 506,
                     720, 811, 921, 922, 923, 1012, 1103, 1123, 1231)),
    2027: frozenset((101, 102, 103, 111, 211, 223, 321, 322, 429, 503, 504, 505,
                     719, 811, 920, 923, 1011, 1103, 1123, 1231)),
}


def _japan_timing_note(observed, checked):
    """Only call for an eligible MOF reading. The 09:30 JST schedule is approximate."""
    from zoneinfo import ZoneInfo
    if type(observed) is not date or not isinstance(checked, datetime):
        return ""

    def open_day(d):
        return (d.year in _JP_CLOSURES and d.weekday() < 5
                and d.month * 100 + d.day not in _JP_CLOSURES[d.year])

    from live_data import _check_instant
    checked = _check_instant(checked)
    if checked is None:
        return ""
    try:
        if not open_day(observed):
            return ""
        local = checked.astimezone(ZoneInfo("Asia/Tokyo"))
    except (KeyError, OverflowError, TypeError, ValueError):
        return ""
    if local.year not in _JP_CLOSURES or local.date() <= observed:
        return ""
    # The latest planned release and the preceding trading day. No inferred
    # actual publication and no use of the rendering clock as a successful check.
    day = local.date() - timedelta(days=int((local.hour, local.minute) < (9, 30)))
    found = 0
    while day > observed and day.year in _JP_CLOSURES:
        if open_day(day):
            found += 1
            if found == 2:
                return (f"Japan · Stand {observed:%d.%m.%Y}. Nach dem üblichen Zeitplan wäre "
                        f"bei der letzten Prüfung der {day:%d.%m.%Y} zu erwarten gewesen. "
                        "Ein neuerer Stand ist hier nicht bestätigt.")
        day -= timedelta(days=1)
    return ""


def spread(longer, shorter):
    distance = (Decimal(str(longer)) - Decimal(str(shorter))) * 100
    return (format(distance.normalize(), "+f").replace(".", ",") if distance else "0") + " BP"


def _gap_reason(code, target, checked, points):
    if target.weekday() >= 5:
        return "Wochenende"
    from official_yields import possible_yield_day
    if not possible_yield_day(code, target):
        if code == "JPY":
            return "Japanischer Jahreswechsel · kein Handelstag"
        return "Neujahr in den USA · kein Handelstag" if code == "USD" else "kein Handelstag"
    if not isinstance(points, dict):
        return "Vergleichsarchiv nicht verfügbar"
    if checked is None:
        return "Prüfzeit nicht belegt"
    from live_data import _archive_rate
    first = None
    for key, point in points.items():
        if (type(key) is not tuple or len(key) != 2 or key[0] != code
                or type(key[1]) is not date or _archive_rate(code, key[1], point, checked) is None):
            continue
        if key[1] <= target:
            return "kein bestätigter Archivwert für diesen Tag"
        first = min(first, key[1]) if first else key[1]
    return (f"erster bestätigter Archivwert am {first:%d.%m.%Y}" if first else
            "für diesen Markt kein bestätigter Archivwert")


def comparison_note(bond, *, points=None, checked=None):
    if bond.get("2Y Rendite") == "N/A":
        return "Kein freigegebener Ausgangswert für die Kurve."
    d = date.fromisoformat(bond["Beobachtungstag"])
    end = d.replace(day=1) - timedelta(days=1)
    notes = []
    for period, day in (("1W", d - timedelta(days=7)), ("1M", end.replace(day=min(d.day,end.day)))):
        if bond.get(f"Veränderung {period} (2Y)") == "N/A":
            why = _gap_reason(bond["Währung"], day, checked, points)
            notes.append(f"{period} offen am {day:%d.%m.%Y} ({why})")
    return " · ".join(notes)


def _refresh_comparisons(bond, row, points, checked):
    """Rebuild both changes and the descriptive direction from the same evidence."""
    if not isinstance(points, dict) or checked is None:
        return
    from live_data import _archive_rate, _bond_changes
    two = row["Wert"]
    weekly, monthly, week, month = _bond_changes(row, two, points)
    bond.update({"Veränderung 1W (2Y)": weekly, "Vergleichstag 1W": week,
                 "Veränderung 1M (2Y)": monthly, "Vergleichstag 1M": month})
    if "—" in (week, month):
        return
    code = row["Währung"]
    dates = (date.fromisoformat(week), date.fromisoformat(month))
    prior = [_archive_rate(code, day, points.get((code, day)), checked) for day in dates]
    if None in prior:
        return
    if two > max(prior):
        trend = "Über beiden Vergleichswerten"
    elif two < min(prior):
        trend = "Unter beiden Vergleichswerten"
    elif two == prior[0] == prior[1]:
        trend = "Beide unverändert"
    else:
        trend = "Uneinheitlich"
    bond["Trend (2Y)"] = trend


_CURRENT = object()


class _Curves(dict):
    check_german_files = None


def _clear_long_end(bond):
    bond.update({"5Y Rendite": "N/A", "10Y Rendite": "N/A", "Status (5Y)": "Nicht verfügbar",
                 "Quelle 5Y": "N/A", "Quelle 10Y": "N/A", "10Y minus 2Y": "N/A",
                 "5Y minus 2Y": "N/A", "10Y minus 5Y": "N/A"})


def _clear_curve(bond):
    bond.update({"Trend (2Y)": "N/A", "Vergleichstag 1W": "—", "Vergleichstag 1M": "—",
                 "Veränderung 1W (2Y)": "N/A", "Veränderung 1M (2Y)": "N/A"})
    _clear_long_end(bond)
    bond.update({"Datenhinweis": "Keine bestätigte Zweijahresrendite.",
                 "Marktdatum": "—", "Alter der Rendite": "—", "Faktor geprüft (UTC)": "—"})


def _gap_note(code, row):
    # The five structural gaps are independent of an hourly check expiring.
    import live_data
    detail = live_data._overview_gap(row) if hasattr(live_data, "_overview_gap") else None
    if code not in LABELS and code in ("GBP", "CHF", "CAD", "AUD", "NZD"):
        note = "Keine bestätigte Zinskurve, da für diese Währung keine 2J-Reihe freigegeben ist."
    else:
        note = "Keine bestätigte Zweijahresrendite für die aktuelle Zinskurve."
    return " ".join(filter(None, (note, detail)))


def _withhold(bond, reason):
    """Also remove the base quote and historical changes from reused rows."""
    bond.update({"2Y Rendite": "N/A", "Status (2Y)": "Gesperrt",
                 "Beobachtungstag": "—", "Vergleichstag 1W": "—", "Vergleichstag 1M": "—",
                 "Veränderung 1W (2Y)": "N/A", "Veränderung 1M (2Y)": "N/A",
                 "Trend (2Y)": "N/A", "Datenhinweis": reason})


def _market_age(bond, market, ref):
    age = (market - ref).days
    bond["Marktdatum"] = market.isoformat()
    bond["Alter der Rendite"] = "1 Kalendertag" if age == 1 else f"{age} Kalendertage"


def _incomplete_reader(bonds):
    """A rolling update must not expose quotes the loaded reader cannot check."""
    for bond in bonds:
        _clear_curve(bond)
        _withhold(bond, "Renditeprüfung wird aktualisiert. Bitte Ansicht neu laden.")
    return {}


def prepare(bonds, factors, now=_CURRENT, reader=None, *, points=None, batch=None):
    """Expand only the displayed table. Preserve all CORE observations and statuses."""
    try:
        from live_data import _bond_rate, _check_instant, _strict_stamp, _curve_projection, eligible, _tenor_status
        from official_yields import possible_yield_day
    except ImportError:
        return _incomplete_reader(bonds)
    now = _check_instant(datetime.now(timezone.utc) if now is _CURRENT else now)
    rows = {r["Währung"]: r for r in factors if r.get("Faktor") == "Geldpolitik"}
    curves = _Curves()
    for bond in bonds:
        code = bond["Währung"]
        row = rows.get(code, {})
        day = bond.get("Beobachtungstag")
        two = row.get("Wert")
        # Rebuild optional columns even on an early exit. The same table may
        # be projected again after its source, deadline or latest check changes.
        _clear_curve(bond)
        if now is None:
            _withhold(bond, "Ungültige Prüfzeit. Renditen und Vergleiche gesperrt.")
            continue
        if batch is not None and row.get("Status") == "Verfügbar":
            record = batch.get("currencies", {}).get(code, {}).get("Geldpolitik", {})
            checked = _strict_stamp(row.get("Erfolgreich geprüft"))
            if (checked is None or checked != _strict_stamp(record.get("checked_at"))
                    or not eligible(record, now, "Geldpolitik", code, batch=batch)[0]
                    or record["observation"].get("date") != day
                    or record["observation"].get("yield_2y") != two
                    or record["observation"].get("source") != row.get("Quelle")):
                _withhold(bond, "Zweijahresrendite nicht mehr bestätigt. Bitte Ansicht aktualisieren.")
                continue
        if (code not in LABELS or row.get("Status") != "Verfügbar" or day != row.get("Referenzperiode")
                or not day or not _bond_rate(code, two)
                or bond.get("2Y Rendite") == "N/A"):
            if bond.get("2Y Rendite") != "N/A":
                _withhold(bond, "Keine bestätigte Zweijahresrendite.")
            elif row.get("Status") == "Gesperrt":
                bond["Datenhinweis"] = _gap_note(code, row)
            continue
        precision = 3 if code == "JPY" else 2
        if bond.get("2Y Rendite") != f"{two:.{precision}f} %".replace(".", ","):
            _withhold(bond, "Zweijahresrendite widerspricht der Tabelle. Kurve gesperrt.")
            continue
        try:
            from pair_comparison import release_day
            ref = date.fromisoformat(day)
            market = release_day(code, now)
            if (ref.isoformat() != day or ref > market or not possible_yield_day(code, ref)
                    or now.utcoffset() is None):
                _withhold(bond, "Beobachtungstag nicht bestätigt.")
                continue
            checked = _strict_stamp(row.get("Erfolgreich geprüft"))
            if "Erfolgreich geprüft" in row:
                if checked is None or checked > now or ref > release_day(code, checked):
                    _withhold(bond, "Prüfzeit für den Laufzeitvergleich nicht bestätigt.")
                    continue
                _market_age(bond, market, ref)
                bond["Faktor geprüft (UTC)"] = checked.isoformat().replace("+00:00", "Z")
            _refresh_comparisons(bond, row, points, checked)
            note = comparison_note(bond, points=points, checked=checked)
        except (ValueError, TypeError, OverflowError):
            _withhold(bond, "Beobachtungstag nicht bestätigt.")
            continue
        if row.get("Letzter Abruf") != "Siehe Prüfzeit" or (batch is not None and record.get("last_error")):
            message = "Die letzte Prüfung ist fehlgeschlagen. Zusatzlaufzeiten bleiben gesperrt."
            bond["Datenhinweis"] = " · ".join(filter(None, (message, note)))
            continue
        rates = {y: row.get(f"{y}Y (%)") for y in (5,10)}
        if batch is not None:
            curve = {} if record.get("last_error") else _curve_projection(code, record["observation"])
            if (code == "JPY" and row.get("Quelle") == "Japan MOF 2Y constant maturity"
                    and not record.get("last_error")):
                timing = _japan_timing_note(ref, checked)
                note = " · ".join(filter(None, (timing, note)))
            rates = {y: rate for y, rate in rates.items() if rate == curve.get(f"yield_{y}y")}
        if code == "EUR":
            rates = {}
            if row.get("Quelle") == DE:
                if reader is None:
                    try:
                        from euro_curve import rates_for
                        rates = rates_for(day, now, live=True)
                        curves.check_german_files = getattr(rates, "confirmed_at", None)
                    except (ImportError, TypeError):
                        # Older readers cannot verify the reservation.
                        rates = {}
                else:
                    rates = reader(day, now)
        valid = {y: rate for y, rate in rates.items() if y in (5,10) and _bond_rate(code, rate)}
        issuer = {"USD": "US Treasury", "JPY": "Japan MOF", "EUR": "Source: Deutsche Bundesbank"}[code]
        for y, rate in valid.items():
            bond[f"{y}Y Rendite"] = f"{rate:.{precision}f} %".replace(".", ",")
            bond[f"Quelle {y}Y"] = issuer
        if 10 in valid:
            bond["10Y minus 2Y"] = spread(valid[10], two)
        if 5 in valid:
            bond["Status (5Y)"] = _tenor_status(row)
            bond["5Y minus 2Y"] = spread(valid[5], two)
        if len(valid) == 2:
            bond["10Y minus 5Y"] = spread(valid[10], valid[5])
            curves[code] = (day, (two, valid[5], valid[10]))
        else:
            missing = " und ".join(f"{years}Y" for years in (5, 10) if years not in valid)
            note = " · ".join(filter(None, (note, f"{missing} für diesen Handelstag nicht bestätigt.")))
        bond["Datenhinweis"] = note or "Beide Vergleichstage bestätigt."
    return curves


def prepare_live(bonds, factors, *, points=None):
    """Check deadlines after loading optional history, keeping the pinned generation."""
    from live_data import _RENDER_INPUT, now_utc
    batch = _RENDER_INPUT.get()
    curves = prepare(bonds, factors, now_utc(), points=points, batch=batch if batch is not None else {})
    recheck_live(bonds, curves)
    return curves


def recheck_live(bonds, curves):
    """Prune expired quotes in place after I/O and before each dependent view."""
    try:
        from live_data import _RENDER_INPUT, _check_instant, current_freshness, eligible, now_utc
    except ImportError:
        curves.clear()
        _incomplete_reader(bonds)
        return
    # Sample the expiry clock only after any local receipt reads.
    check = getattr(curves, "check_german_files", None) if "EUR" in curves else None
    german_at = check() if check else None
    now = _check_instant(now_utc())
    batch = _RENDER_INPUT.get()
    for bond in bonds:
        code = bond["Währung"]
        if bond.get("2Y Rendite") == "N/A":
            curves.pop(code, None)
            continue
        record = (batch or {}).get("currencies", {}).get(code, {}).get("Geldpolitik", {})
        if (now is not None and eligible(record, now, "Geldpolitik", code, batch=batch)[0]
                and record.get("observation", {}).get("date") == bond.get("Beobachtungstag")):
            from pair_comparison import release_day
            _market_age(bond, release_day(code, now), date.fromisoformat(bond["Beobachtungstag"]))
            if code == "EUR" and check and (german_at is None or german_at > now):
                curves.pop(code, None)
                _clear_long_end(bond)
                bond["Datenhinweis"] = ("Die Nachweise für 5Y und 10Y haben sich geändert. "
                                        "Bitte Ansicht aktualisieren. " + bond["Datenhinweis"])
            # UTC freshness and market-local calendar age change independently.
            if current_freshness(record, now, "Geldpolitik") == "AGING":
                for years in (2, 5):
                    key = f"Status ({years}Y)"
                    if bond.get(f"{years}Y Rendite") != "N/A" and "Älterer Stand" not in bond[key]:
                        bond[key] += " · Älterer Stand"
        else:
            curves.pop(code, None)
            _clear_curve(bond)
            _withhold(bond, "Zweijahresrendite nicht mehr bestätigt. Bitte Ansicht aktualisieren.")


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


def _archived_point(code, day, records, accepted, points):
    """All captures of the latest day must support the same complete quote."""
    import live_data as live
    from pair_comparison import release_day
    from signal_history import _yield_points

    agreed = latest = None
    prefix, target = f"CURR_{code}_", day.isoformat()
    for key, raw in records.items():
        if not key.startswith(prefix) or not key.endswith("_" + live.MODEL):
            continue
        observations = raw.get("observations") if isinstance(raw, dict) else None
        obs = observations.get("Geldpolitik") if isinstance(observations, dict) else None
        if not isinstance(obs, dict):
            if key >= prefix + target:
                return None
            continue
        observed, curve_day = obs.get("date"), obs.get("curve_date")
        if target not in (observed, curve_day):
            if key >= prefix + target:
                # Only a genuinely empty blocked row or an earlier market
                # date may be ignored. Never fall back past a newer claim.
                if observed is None and curve_day is None:
                    if any(obs.get(f"yield_{y}y") is not None for y in (2, 5, 10)):
                        return None
                elif not isinstance(observed, str) or observed >= target or curve_day not in (None, observed):
                    return None
            continue
        # A bad repeat must suppress the day, even if another capture passed.
        row = accepted.get(key)
        if (row is None or row["currency"] != code or obs.get("_display_status") != "Geprüft"
                or "treasury_conflict" in raw
                or "Geldpolitik" in row["missing_factors"] or obs.get("needs_hourly_check") is not True
                or "factor_checked_at" not in raw or (code, day) not in _yield_points([(key, row)], records, {})):
            return None
        captured = live._strict_stamp(row["eligibility_checked_at"])
        checked = live._strict_stamp(raw["factor_checked_at"]["Geldpolitik"])
        policy = live._strict_stamp(obs.get("policy_verified_at"))
        due = live._strict_stamp(obs.get("next_due_at"))
        curve = live._curve_projection(code, obs)
        rates = (obs["yield_2y"], curve.get("yield_5y"), curve.get("yield_10y"))
        quote = {k: v for k, v in obs.items() if k != "_display_status"}
        if (None in (captured, checked, policy, due) or day > release_day(code, checked)
                or not live._yield_metadata(code, {"observation": quote, "validation": "VALID"}, checked)
                or not policy <= captured < min(due, policy + timedelta(hours=1))
                or not all(live._bond_rate(code, rate) for rate in rates)
                or live._archive_rate(code, day, points.get((code, day)), captured) != rates[0]):
            return None
        comparison = live._treasury_comparison(obs) if code == "USD" else None
        if agreed is not None and agreed != (rates, comparison):
            return None
        agreed = rates, comparison
        latest = max(latest, captured) if latest else captured
    return (day, latest, *agreed) if agreed else None


@lru_cache(maxsize=2)
def _archive_projection(path, revision, holds):
    """Keep only two small projections. Never cache or display the original records."""
    import json
    import signal_history as history

    view, points = history._load(path, revision, holds)
    accepted = dict(view[0])
    with path.open(encoding="utf-8") as file:
        records = json.load(file, object_pairs_hook=history._unique)
    result = {}
    for code in ("USD", "JPY"):
        day = max((d for c, d in points if c == code), default=None)
        if day is not None and (code, "Geldpolitik") not in holds:
            result[code] = _archived_point(code, day, records, accepted, points)
    if path.is_symlink() or history._revision(path) != revision or history._publication_holds() != holds:
        raise ValueError("ARCHIVE_CHANGED")
    return result


def _archive_matches(code, point, record, completed):
    """Require the current protected reference day. Never search farther back."""
    import live_data as live
    from official_yields import JAPAN_MOF_CURRENT_URL
    day, captured, rates, comparison = point
    floor = live._yield_frontier(code, day.isoformat(), completed)
    if (captured > completed or not floor or record.get("release_frontier") != floor
            or not live._yield_metadata(code, record, completed)):
        return False
    obs = record["observation"]
    if any(obs.get(k) is not None for k in ("curve_date", "yield_5y", "yield_10y", "yield_5y_id", "yield_10y_id")):
        return False
    if code == "USD":
        return (obs.get("source") == "US Treasury: SOURCE_CONFLICT"
                and live._valid_treasury_comparison(record, completed)
                and comparison == record["treasury_comparison"])
    return ("treasury_comparison" not in record and obs.get("date") == day.isoformat()
            and obs.get("source_url") == JAPAN_MOF_CURRENT_URL
            and obs.get("source") == "Japan MOF 2Y constant maturity" and obs.get("frequency") == "daily"
            and live._bond_rate(code, obs.get("yield_2y")) and obs["yield_2y"] == rates[0])


def _archive_requests(curves, batch):
    """A missing file or policy verification may explain a gap. A conflict never qualifies."""
    import live_data as live
    if not hasattr(live, "_check_instant"):
        return {}
    if not batch or batch.get("model_version") != live.MODEL or batch.get("status") != "PARTIAL":
        return {}
    now = live._check_instant(live.now_utc())
    completed = live._strict_stamp(batch.get("completed_at"))
    started = live._strict_stamp(batch.get("last_attempt_at"))
    if None in (now, started, completed) or not started <= completed <= now:
        return {}
    missing = {}
    for code in ("USD", "JPY"):
        if code in curves or live.publication_hold(code, "Geldpolitik"):
            continue
        row = batch["currencies"][code]["Geldpolitik"]
        if (row.get("validation") != "UNVERIFIED" or "score" not in row or row["score"] is not None
                or "treasury_conflict" in row or row.get("last_error")
                or live._strict_stamp(row.get("last_attempt_at")) != started):
            continue
        if ((code == "USD" and batch.get("_treasury_not_found") is True
             and row.get("reason") == live._TREASURY_UNVERIFIED)
                or (code == "JPY" and row.get("reason") == "Aktuelle Leitzinsprüfung fehlt")):
            missing[code] = row
    return missing


def _archive_context(curves, path):
    import live_data as live
    import signal_history as history

    batch = live._RENDER_INPUT.get()
    missing = _archive_requests(curves, batch)
    if not missing or path.is_symlink():
        return {}
    completed = live._strict_stamp(batch["completed_at"])
    revision, holds = history._revision(path), history._publication_holds()
    available = _archive_projection(path, revision, holds)
    result = {code: (point[0], point[2]) for code, row in missing.items()
              if (point := available.get(code)) and _archive_matches(code, point, row, completed)}
    if (path.is_symlink() or history._revision(path) != revision or history._publication_holds() != holds
            or live._RENDER_INPUT.get() is not batch or _archive_requests(curves, batch) != missing):
        return {}
    return result


def _render_archive(ui, curves):
    try:
        from live_data import _RENDER_INPUT
        if not _archive_requests(curves, _RENDER_INPUT.get()):
            return
        box = ui.expander("Archiv · zuletzt bestätigte Zinskurven", expanded=False,
                          key="fx_verified_curve_archive", on_change="rerun")
        if box.open is not True:
            return
    except (AttributeError, ImportError, KeyError, OverflowError, TypeError, ValueError):
        # Older readers without a pinned batch keep their original live view.
        return
    with box:
        try:
            archived = _archive_context(curves, Path(__file__).with_name("live_signals.json"))
        except (AttributeError, ImportError, KeyError, OSError, OverflowError, RecursionError, TypeError, ValueError):
            archived = {}
        if not archived:
            ui.caption("Eine vollständige Archivkurve ist für den letzten bestätigten Stichtag nicht belegt.")
            return
        ui.caption("Historische Tageswerte für Märkte ohne vollständige Live-Kurve. "
                   "Ohne Einfluss auf CORE, Signale oder Live-CSV.")
        for code, (day, rates) in archived.items():
            source = "US Treasury" if code == "USD" else "Japan MOF"
            precision = 2 if code == "USD" else 3
            labels = [f"{years}J {rate:.{precision}f} %".replace(".", ",")
                      for years, rate in zip((2, 5, 10), rates)]
            ui.markdown(f"**{code} · {day:%d.%m.%Y}** · {source}  \n" + " · ".join(labels))


def render(ui, curves):
    from dashboard_ui import render_chart
    ui.markdown("#### Zinskurven · 2, 5 und 10 Jahre")
    if not curves:
        ui.caption("Zurzeit ist für keinen Markt eine vollständige Live-Kurve bestätigt.")
        _render_archive(ui, curves)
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
    _render_archive(ui, curves)
