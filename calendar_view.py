"""Calendar event conversion and offline iCalendar files."""
from datetime import datetime, timedelta, timezone
from typing import NamedTuple
from uuid import NAMESPACE_URL, uuid5

import live_data as live
from release_calendar import BERLIN, LABELS, SERIES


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
    """Support callers that imported the original calendar entry point."""
    from calendar_panel import render_release_calendar as render
    return render(ui, base, quote)
