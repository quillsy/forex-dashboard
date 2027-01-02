"""Render the calendar and capture the same approved items for the pair panel."""
from datetime import datetime, timedelta, timezone
from html import escape
from zoneinfo import ZoneInfo

import live_data as live
from calendar_view import Appointment, _downloads, _timed_event
from release_calendar import (
    BERLIN, LABELS, SERIES, _CA_GDP, _CA_SCHEDULE, _JP_LFS_SOURCE,
    _NZ_CALENDAR, _NZ_ICS, _QUARTERS, _show_decisions, _show_eurostat,
    calendar_events, gdp_agenda, japan_labour_notice, policy_agenda, quarter_notice,
)


def _missing_dates(ui, batch, pair, events):
    """Separate an absent follow-up date from an unverified calendar entry."""
    absent, unconfirmed = [], []
    for code in pair:
        if any(event.currency == code for event in events):
            continue
        market = batch["currencies"][code]
        rows = [market[factor] for factor in LABELS]
        if all(isinstance(row, dict) and row.get("next_due_at") is None
               and isinstance(row.get("observation"), dict)
               and row["observation"].get("next_due_at") is None for row in rows):
            absent.append(code)
        else:
            unconfirmed.append(code)
    if absent:
        ui.caption("Für " + " und ".join(absent) + " enthalten die Konjunkturreihen keinen nächsten "
                   "Veröffentlichungstermin. Separate Ankündigungen werden unabhängig davon angezeigt.")
    if unconfirmed:
        ui.caption("Für " + " und ".join(unconfirmed) + " ist im Datenlauf kein kommender "
                   "Konjunkturtermin bestätigt. Interne Prüffristen sind keine Veröffentlichungstermine.")


def render_release_calendar(ui, base, quote):
    """Read exactly one local snapshot. No provider requests or signal changes."""
    ui.subheader("Anstehende Veröffentlichungen")
    started = live._check_instant(live.now_utc())
    if started is None:
        ui.warning("Prüfzeit ungültig. Die Termine und der Kalenderexport sind gesperrt.")
        return None
    batch = live.load()
    # The source day or an exact publication deadline can roll over during I/O.
    # Use one post-read instant for the cards, ICS files and the pair handoff.
    now = live._check_instant(live.now_utc())
    if now is None or now < started:
        ui.warning("Prüfzeit nach dem Laden ungültig. Die Termine und der Kalenderexport sind gesperrt.")
        return None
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
        _missing_dates(ui, batch, pair, events)
    return (batch, now, tuple(appointments)) if completed is not None else None
