"""One filtered schedule for the dashboard and offline calendar files."""
from datetime import datetime, timedelta, timezone
from html import escape
from typing import NamedTuple
from uuid import NAMESPACE_URL, uuid5
from zoneinfo import ZoneInfo

import live_data as live
from release_calendar import (
    BERLIN, LABELS, SERIES, _CA_GDP, _CA_SCHEDULE, _JP_LFS_SOURCE,
    _NZ_CALENDAR, _NZ_ICS, _QUARTERS, _show_decisions, _show_eurostat,
    calendar_events, gdp_agenda, japan_labour_notice, policy_agenda, quarter_notice,
)


class Appointment(NamedTuple):
    utc: datetime
    currency: str
    subject: str
    publisher: str
    detail: str = ""


def _timed_event(event):
    """Round-trip the Berlin label including its UTC offset across clock changes."""
    identity = (event.currency, event.factor)
    if not event.clock or identity not in SERIES or event.publisher != SERIES[identity][3]:
        return None
    local = datetime.strptime(event.date + " " + event.clock, "%Y-%m-%d %H:%M")
    for fold in (0, 1):
        instant = local.replace(tzinfo=BERLIN, fold=fold).astimezone(timezone.utc)
        check = instant.astimezone(BERLIN)
        if (check.replace(tzinfo=None) == local
                and event.zone == ("MESZ" if check.dst() else "MEZ")):
            return Appointment(instant, event.currency, LABELS[event.factor], event.publisher)
    return None


def _line(text):
    """Fold an RFC 5545 content line at 75 octets, preserving UTF-8 characters."""
    result = bytearray()
    width = 0
    for char in text:
        encoded = char.encode("utf-8")
        if width + len(encoded) > 75:
            result.extend(b"\r\n ")
            width = 1
        result.extend(encoded)
        width += len(encoded)
    return bytes(result) + b"\r\n"


def _text(value):
    return (value.replace("\\", "\\\\").replace("\r\n", "\n").replace("\r", "\n")
            .replace("\n", "\\n").replace(";", "\\;").replace(",", "\\,"))


def _ical(entries, now):
    """Non-blocking point events. No alarm, participant, subscription or tracking URL."""
    stamp = now.astimezone(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    lines = ["BEGIN:VCALENDAR", "VERSION:2.0", "PRODID:-//FX Dashboard//Wirtschaftskalender//DE"]
    for entry in entries:
        start = entry.utc.strftime("%Y%m%dT%H%M%SZ")
        title = f"{entry.currency} · {entry.subject}"
        # The same release keeps its identity across filters and repeated downloads.
        uid = uuid5(NAMESPACE_URL, f"urn:fx-calendar:{title}:{start}")
        description = " · ".join(filter(None, (entry.publisher, entry.detail, "Geplanter Termin. Änderungen möglich.")))
        lines.extend(["BEGIN:VEVENT", f"UID:urn:uuid:{uid}", "DTSTAMP:" + stamp,
                      "DTSTART:" + start, "SUMMARY:" + _text(title),
                      "DESCRIPTION:" + _text(description),
                      "TRANSP:TRANSPARENT", "END:VEVENT"])
    lines.append("END:VCALENDAR")
    return b"".join(_line(line) for line in lines)


def _downloads(ui, entries, now, currencies):
    selected = set(live.CURRENCIES if currencies is None else currencies)
    upcoming = sorted({item for item in entries if item.currency in selected and item.utc > now})
    if not upcoming:
        ui.caption("Für diese Auswahl gibt es keine kommenden Termine mit belegter Uhrzeit zum Herunterladen.")
        return
    window = [item for item in upcoming if item.utc <= now + timedelta(days=14)]
    name = "G8" if currencies is None else "-".join(currencies)
    first = upcoming[0]
    berlin = first.utc.astimezone(BERLIN)
    ui.markdown(f"**Nächster Termin mit Uhrzeit** · {first.currency} · {first.subject}  \n"
                f"{berlin:%d.%m.%Y um %H:%M} Uhr in Berlin · {first.publisher}")
    ui.caption("Kalenderdatei für Apple Kalender, Outlook und Google Kalender. Nur Termine mit "
               "belegter Uhrzeit. Die Anzeige folgt der Zeitzone deines Kalenders. "
               "Einmaliger Import ohne automatische Aktualisierung.")
    for label, key, items in (("Nächste 14 Tage", "14T", window), ("Alle Termine mit Uhrzeit", "Alle", upcoming)):
        if not items:
            continue
        ui.download_button(f"{label} ({len(items)}) · ICS", data=_ical(items, now),
                           file_name=f"FX-{name}-{key}.ics", mime="text/calendar",
                           key="fx_calendar_" + key, on_click="ignore")


def render_release_calendar(ui, base, quote):
    """Read exactly one local snapshot. No provider requests or signal changes."""
    ui.subheader("Anstehende Veröffentlichungen")
    batch = live.load()
    now = live.now_utc()
    completed, events = calendar_events(batch, now)
    pair = [c for c in live.CURRENCIES if c in (base, quote)]
    pair_only = len(pair) == 2 and ui.checkbox(
        f"Nur {base}/{quote} anzeigen", key="fx_release_pair_only") is True
    if pair_only:
        events = [event for event in events if event.currency in pair]
    show_eur = not pair_only or "EUR" in pair
    currencies = (base, quote) if pair_only else None
    appointments = [item for event in events if (item := _timed_event(event))]
    export_area = ui.container()
    ui.markdown("**Konjunkturdaten**")
    if completed is None:
        ui.info("Für den Kalender fehlt ein abgeschlossener, geprüfter Datenlauf.")
    else:
        ui.caption(f"Datenstand {completed.astimezone(BERLIN):%d.%m.%Y um %H:%M} Uhr · Berlin. "
                   "Je Reihe ist nur der nächste belegte Termin enthalten. Termine können sich ändern.")
        if now - completed >= timedelta(hours=1):
            ui.warning("Der Datenlauf liegt mindestens eine Stunde zurück. Abgelaufene Freigaben sind ausgeblendet.")
        if not events:
            ui.info("Für diese Auswahl enthält der Datenlauf keine kommenden Veröffentlichungstermine.")
    # Keep date-only releases separate. Their conservative local midnight
    # cutoff must never imply an hour or an ordering relative to timed events.
    for timed, heading in ((True, "Mit Uhrzeit · Berlin"), (False, "Nur Datum · Ortszeit der Quelle")):
        rows = []
        for event in events:
            if bool(event.clock) != timed:
                continue
            currency, factor, publisher, date, clock, zone = event
            label = publisher + (" · Im Währungspaar" if currency in pair else "")
            when = ".".join(reversed(date.split("-")))
            detail = f"{clock} {zone}" if timed else f"{zone} · Uhrzeit offen"
            selected = " fx-selected" if currency in pair else ""
            rows.append(f'<article class="fx-record{selected}"><header>'
                        f'<h4>{currency} · {LABELS[factor]}<small>{escape(label)}</small></h4>'
                        f'<div class="fx-record-primary"><span>{when}</span>'
                        f'<strong>{escape(detail)}</strong></div></header></article>')
        if rows:
            ui.markdown(f"**{heading}**")
            ui.markdown('<section class="fx-record-list fx-releases" aria-label="' + heading + '">'
                        + ''.join(rows) + '</section>', unsafe_allow_html=True)
    # Keep the independent announcement visible between midnight in the
    # source country and the scheduled release, after the old figure expires.
    for code, factor in _QUARTERS:
        if pair_only and code not in pair:
            continue
        announcement = quarter_notice(code, factor, now)
        if not announcement:
            continue
        period, planned = announcement
        row = next((e for e in events if (e.currency, e.factor) == (code, factor)), None)
        if row and row.clock:
            continue
        if row is None and planned.replace(hour=0, minute=0) <= now:
            appointments.append(Appointment(planned.astimezone(timezone.utc), code,
                                            LABELS[factor], SERIES[code, factor][3], period))
            local = planned.astimezone(BERLIN)
            source = (f"[Stats NZ]({_NZ_CALENDAR})" if code == "NZD" else
                      f"[StatCan]({_CA_GDP}) · [Regelzeit von The Daily]({_CA_SCHEDULE})")
            ui.markdown(f"**{code} · {LABELS[factor]} · {period}** · geplant für "
                        f"{local:%d.%m.%Y um %H:%M} Uhr in Berlin · {source}")
    if any(e.currency == "NZD" and e.clock for e in events):
        ui.caption(f"NZD · Laut [Stats NZ]({_NZ_CALENDAR}) und [Kalenderdatei]({_NZ_ICS}) "
                   "um 10:45 Uhr in Auckland. Je nach Zeitumstellung kann der Berliner Termin "
                   "am Vorabend liegen. Die bisherige Freigabe endet spätestens zu Tagesbeginn in Auckland.")
    if any(e.currency == "CAD" and e.factor == "GDP" and e.clock for e in events):
        ui.caption(f"CAD · [Quartals-BIP]({_CA_GDP}) · [Regelzeit von The Daily]({_CA_SCHEDULE}) "
                   "um 08:30 Uhr in Toronto. Die bisherige Freigabe endet spätestens zu Tagesbeginn in Toronto.")
    notice = japan_labour_notice(now) if not pair_only or "JPY" in pair else None
    if notice:
        jp_row = next((e for e in events if (e.currency, e.factor) == ("JPY", "Arbeitsmarkt")), None)
        source = f"[Statistics Japan · Monatskalender]({_JP_LFS_SOURCE})"
        if jp_row is None:
            # The prior value expires at midnight Tokyo. Keep the separately
            # announced release visible for the remaining eight and a half hours.
            appointments.append(Appointment(notice[3].astimezone(timezone.utc), "JPY",
                                            LABELS["Arbeitsmarkt"], "Statistics Japan", notice[2]))
            local = notice[3].astimezone(BERLIN)
            ui.markdown(f"**JPY · Arbeitsmarkt · {notice[2]}** · geplant für "
                        f"{local:%d.%m.%Y um %H:%M} Uhr in Berlin · {source}")
        elif jp_row.clock:
            ui.caption(f"JPY · Arbeitsmarkt · {notice[2]} · geplante Uhrzeit laut {source}. "
                       "Die Freigabe des bisherigen Werts endet spätestens zu Tagesbeginn in Tokio.")
    if show_eur:
        _show_eurostat(ui, now)
    notices = gdp_agenda(now, events, currencies)
    if notices:
        ui.markdown("**Weitere BIP-Termine · Berlin**")
        ui.caption("Amtliche Ankündigungen vom Kalenderstand 12.12.2026. "
                   "Diese Termine bestätigen keinen Messwert. Änderungen sind möglich.")
        for code, due, stage, publisher, url in notices:
            appointments.append(Appointment(due.astimezone(timezone.utc), code, LABELS["GDP"], publisher, stage))
            ui.markdown(f"- **{code}** · {due:%d.%m.%Y um %H:%M} Uhr · {stage} · [{publisher}]({url})")
    _show_decisions(ui, now, currencies)
    for decision, _ in policy_agenda(now, currencies):
        if decision.clock and not decision.index_only:
            local = datetime.fromisoformat(decision.day + "T" + decision.clock)
            instant = local.replace(tzinfo=ZoneInfo(decision.zone)).astimezone(timezone.utc)
            appointments.append(Appointment(instant, decision.currency, "Zinsentscheidung", decision.bank))
    _downloads(export_area, appointments, now, currencies)
    if completed is not None and len(pair) == 2:
        missing = [c for c in pair if not any(event.currency == c for event in events)]
        if missing:
            ui.caption("Kein Konjunkturtermin im Datenlauf für " + " und ".join(missing) + ".")
    return (batch, now, tuple(appointments)) if completed is not None else None
