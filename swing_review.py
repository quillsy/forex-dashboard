"""Public, point-in-time pair notes. User additions stay outside the app."""
from datetime import date, timedelta, timezone

import live_data as live
from pair_comparison import BERLIN, LABELS, _decimal, comparison


def _stamp(instant):
    return instant.astimezone(BERLIN).strftime("%d.%m.%Y %H:%M %Z")


def _appointment(item):
    detail = " · " + item.detail if item.detail else ""
    return f"{_stamp(item.utc)} · {item.currency} · {item.subject}{detail} · {item.publisher}"


def _positioning(rows, base, quote, now):
    """Only automatic CFTC rows that already passed the dashboard publication checks."""
    now = live._check_instant(now)
    if now is None:
        return []
    result = []
    for code in (base, quote):
        matches = [r for r in rows or () if r.get("currency") == code]
        if len(matches) != 1 or code == "USD":
            continue
        row = matches[0]
        if row.get("status") != "VALID" or row.get("input_mode") != "automatic":
            continue
        changes = [row.get(k) for k in ("long_change", "short_change", "weekly_change")]
        if not all(type(v) is int for v in changes) or changes[0] - changes[1] != changes[2]:
            continue
        try:
            current, previous = (date.fromisoformat(row[k]) for k in ("as_of", "previous_as_of"))
            # The sidebar can have passed its publication check just before
            # the next release, while this pair snapshot was taken after it.
            planned, fetched, checked, upcoming = (live._strict_stamp(row[k]) for k in
                ("scheduled_release_at", "fetched_at", "checked_at", "_cot_next"))
            if (not all((planned, fetched, checked, upcoming))
                    or not planned <= fetched <= checked <= now < upcoming
                    or now - fetched >= timedelta(hours=1)
                    or current > fetched.date() or (now.date() - current).days > 10
                    or current - timedelta(days=current.weekday())
                    != previous - timedelta(days=previous.weekday()) + timedelta(weeks=1)):
                continue
        except (ValueError, KeyError, TypeError, OverflowError):
            continue
        longs, shorts, net = (format(v, "+,d").replace(",", ".") if v else "0" for v in changes)
        result.append(f"{code} · {previous:%d.%m.%Y} bis {current:%d.%m.%Y} · "
                      f"Long {longs} · Short {shorts} · Netto {net}")
    return result


def review(snapshot, base, quote, cot_rows=None):
    """Reuse the exact calendar batch, cutoff and approved appointments."""
    if not snapshot:
        return None
    batch, now, appointments = snapshot
    completed, rows = comparison(batch, base, quote, now)
    if not rows or not any(a or b for _, a, b, _, _ in rows):
        return None
    upcoming = sorted({item for item in appointments if item.currency in (base, quote)
                       and now < item.utc <= now + timedelta(days=14)})
    markers = []
    recheck = []
    sections = []
    for factor, (label, left, right, delta, reason) in zip(LABELS, rows):
        sections.append(label)
        for code, reading in ((base, left), (quote, right)):
            if reading is None:
                sections.append(f"  {code} · kein bestätigter Wert")
                continue
            flags = ["vorläufig"] if reading.provisional else []
            record = batch["currencies"][code][factor]
            if not live.eligible(record, now + timedelta(minutes=15), factor, code)[0]:
                recheck.append(f"{code} {label}")
            if live.current_freshness(record, now, factor) == "AGING":
                flags.append("älterer Stand")
            note = " · " + ", ".join(flags) if flags else ""
            if flags:
                markers.append(f"{code} {label}{note}")
            sections.append(f"  {code} · {_decimal(reading.value)} % · {reading.period} · {reading.measure}{note}")
        sections.append("  Differenz · " + (_decimal(delta, True) + " Prozentpunkte"
                        if delta is not None else "entfällt (" + reason + ")"))
        sections.append("")
    pair = base + "/" + quote
    timing = f"Datenlauf {_stamp(completed)} · Sicht {_stamp(now)}"
    warning = "Älterer Datenlauf. Vor einer Auswertung aktualisieren." if now - completed >= timedelta(hours=1) else ""
    if recheck:
        warning = " ".join(filter(None, (warning, "Ohne neuen Nachweis innerhalb der nächsten "
                 "15 Minuten fällig · " + ", ".join(recheck))))
    schedule = [_appointment(item) for item in upcoming]
    no_event = "Kein Termin mit bestätigter Uhrzeit im erfassten Zeitraum."
    caveat = "Nur bekannte Termine mit Uhrzeit. Änderungen und weitere Meldungen sind möglich."
    positioning = _positioning(cot_rows, base, quote, now)
    context = ["CFTC · VERÄNDERUNG ZUR VORWOCHE", *positioning,
               "Nichtkommerzielle Futures-Kontrakte. Netto = Long-Änderung minus Short-Änderung.",
               "Stichtage der Positionen, keine Echtzeitdaten. Kein Einfluss auf CORE.", ""] if positioning else []
    lines = [
        f"FX   /   {pair}    ·    SWING-BEOBACHTUNG", timing,
        "Zeitangaben für Berlin. Momentaufnahme ohne automatische Aktualisierung.",
        "Kein Handelssignal. Fehlende Faktoren bleiben offen. PMI ist nicht Teil dieses Vergleichs.",
        *([warning] if warning else []), "",
        "01   EIGENE THESE   /   VOR DER BEOBACHTUNG AUSFÜLLEN",
        f"Erwartung für {base} gegenüber {quote} (stärker oder schwächer)  __________",
        "Wichtigster Treiber und erwartete Wirkung  ______________________________",
        "Welcher Befund spricht dagegen?  ________________________________________",
        "Wann verwerfe ich die These?  ___________________________________________",
        "Erfasst am (Datum, Uhrzeit und Zeitzone)  _______________________________", "",
        "02   NÄCHSTE 14 KALENDERTAGE", *(schedule or [no_event]), caveat, "",
        f"03   AUSGANGSLAGE   /   {base} MINUS {quote}",
        "Differenzen nur bei vergleichbarer Messbasis und Periode, vor Rundung berechnet.",
        *sections, *context,
        "04   NACHPRÜFUNG   /   NUR TATSÄCHLICH BEOBACHTETE KURSE",
        f"Durchgehend {pair} verwenden. Gleiche Quelle, Kursart und Uhrzeit beibehalten.",
        "Kursquelle, Kursart und Zeitzone  _______________________________________",
        "Start       Datum und Uhrzeit  __________________    Kurs  _____________",
        "5 Handelstage danach           __________________    Kurs  _____________",
        "10 Handelstage danach          __________________    Kurs  _____________",
        "Was hat sich verändert? Welche Annahme hat sich bestätigt?  ____________",
        "Nicht beobachtete Kurse offen lassen. Keine fehlenden Werte ergänzen.",
    ]
    name = f"FX-{base}-{quote}-{now.astimezone(timezone.utc):%Y%m%d-%H%M}-UTC.txt"
    return timing, warning, schedule, markers, positioning, caveat, no_event, name, "\n".join(lines) + "\n"


def render_swing(ui, snapshot, base, quote, cot_rows=None):
    result = review(snapshot, base, quote, cot_rows)
    if result is None:
        return
    timing, warning, schedule, markers, positioning, caveat, no_event, name, text = result
    with ui.container(border=True):
        ui.subheader(f"Swing-Beobachtung · {base}/{quote}")
        ui.caption(timing + " · Berlin · Kein Handelssignal")
        if warning:
            ui.warning(warning)
        ui.markdown("**Nächste 14 Kalendertage**")
        if schedule:
            for line in schedule:
                ui.write(line)
        else:
            ui.write(no_event)
        ui.caption(caveat)
        if markers:
            ui.markdown("**Bei der Auswertung beachten**")
            for line in markers:
                ui.write(line)
        if positioning:
            ui.markdown("**COT · Veränderung zur Vorwoche**")
            for line in positioning:
                ui.write(line)
            ui.caption("Nichtkommerzielle Futures-Kontrakte laut CFTC. Stichtage der Positionen. "
                       "Netto kann auch steigen, wenn Shorts abgebaut werden. Kein Einfluss auf CORE.")
        ui.download_button("Thesenblatt speichern · TXT", data=text.encode("utf-8"),
                           file_name=name, mime="text/plain", key="fx_swing_notes", on_click="ignore")
        ui.caption("Die Datei enthält die Makrowerte und Termine dieses Paars. Ergänze deine These "
                   "und die Kurse nach 5 und 10 Handelstagen lokal. Die Website erhält keine Eingaben.")
