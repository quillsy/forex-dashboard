"""Public release calendar derived from one local, completed collector batch."""
from datetime import date, datetime, time, timedelta
from html import escape
import re
from typing import NamedTuple
from zoneinfo import ZoneInfo

import live_data as live
from source_contracts import eurostat_period_floors, publication_hold, scheduled_releases

BERLIN = ZoneInfo("Europe/Berlin")
LABELS = {"Inflation": "Verbraucherpreise", "Arbeitsmarkt": "Arbeitsmarkt", "GDP": "Bruttoinlandsprodukt"}
# Only these producer/series contracts emit a publication date. Other
# next_due_at fields, particularly the policy cutoffs, are internal checks.
# None is intentional only for adapters with explicit evidence checked below.
SCHEDULED = "official_scheduled_time"
AU_DAY = "date_only_start_of_AU_day"
NZ_DAY = "date_only_start_of_NZ_day"
SERIES = {
    ("USD", "Inflation"): ("FRED / BLS", "CPIAUCNS", (None,), "BLS"),
    ("USD", "Arbeitsmarkt"): ("FRED", "UNRATE", (None,), "BLS"),
    ("USD", "GDP"): ("BEA", "BEA:T10106-Q:A191RX:YoY", (None,), "BEA"),
    ("GBP", "Inflation"): ("ONS", "D7G7", (SCHEDULED,), "ONS"),
    ("GBP", "Arbeitsmarkt"): ("ONS", "MGSX/LMS", (SCHEDULED,), "ONS"),
    ("GBP", "GDP"): ("ONS", ("IHYR/PN2", "IHYR/QNA"), (SCHEDULED,), "ONS"),
    ("JPY", "Inflation"): ("Statistics Japan e-Stat 2025-base headline CPI YoY", "0004052037",
                            (SCHEDULED,), "Statistics Japan"),
    ("JPY", "Arbeitsmarkt"): ("Statistics Bureau of Japan (Labour Force Survey)",
                              "Historical1-a-1:unemployment_rate:BothSexes:SA:M",
                              ("date_only_start_of_JP_day",), "Statistics Japan"),
    ("CAD", "Inflation"): ("Statistics Canada", "v41690973", ("timestamp",), "StatCan"),
    ("CAD", "Arbeitsmarkt"): ("Statistics Canada", "v2062815", ("official_0830_CA_Eastern",), "StatCan"),
    ("CAD", "GDP"): ("Statistics Canada", "v62305752", ("date_only_start_of_CA_Eastern_day",), "StatCan"),
    ("AUD", "Inflation"): ("Australian Bureau of Statistics headline CPI YoY",
                            "CPI/3.10001.10.50.M", (None,), "ABS"),
    ("AUD", "Arbeitsmarkt"): ("ABS", "LF:M13.3.1599.20.AUS.M", (SCHEDULED, AU_DAY), "ABS"),
    ("AUD", "GDP"): ("ABS", "ANA_AGG:M1.GPM.20.AUS.Q", (SCHEDULED, AU_DAY), "ABS"),
    ("NZD", "Inflation"): ("Stats NZ (PIT_LIMITED)", "CPIQ.SE9A", (NZ_DAY,), "Stats NZ"),
    ("NZD", "Arbeitsmarkt"): ("Stats NZ", "HLFS:unemployment_rate:Total:SA:Q", (NZ_DAY,), "Stats NZ"),
    ("NZD", "GDP"): ("Stats NZ GDP expenditure", "SNEQ.SG02RSC00B15", (NZ_DAY,), "Stats NZ"),
    ("EUR", "Inflation"): ("Eurostat", "prc_hicp_minr:M.RCH_A.TOTAL.EA21",
                            ("date_only_start_of_EU_day",), "Eurostat"),
    ("CHF", "Arbeitsmarkt"): ("BFS (Swiss Labour Force Survey, ILO)", "BFS:ts-x-03.03.01.03b:P:SA:Q",
                              ("publisher_correspondence_planned_time",), "BFS"),
}
DAY_ZONES = {
    AU_DAY: ("Australia/Sydney", "Sydney"),
    NZ_DAY: ("Pacific/Auckland", "Auckland"),
    "date_only_start_of_CA_Eastern_day": ("America/Toronto", "Toronto"),
    "date_only_start_of_JP_day": ("Asia/Tokyo", "Tokio"),
    "date_only_start_of_EU_day": ("Europe/Luxembourg", "Luxemburg"),
}


class Event(NamedTuple):
    currency: str
    factor: str
    publisher: str
    date: str
    clock: str
    zone: str


def _evidence(batch, code, factor, obs, due, checked):
    """Match the exact dated announcement where a second local proof exists."""
    url = live.public_observation(obs).get("source_url")
    if not url:
        return False
    if code == "USD" and factor != "GDP":
        from official_bls import REPORTS, _verified_previous
        state = batch.get("bls_release_states", {}).get(factor)
        return (_verified_previous(factor, state) == (obs.get("bls_release_period"),
                live.timestamp(obs.get("bls_embargo_ends_at")), due)
                and state.get("schedule_url") == REPORTS[factor]["schedule"]
                and state.get("release_url") == obs.get("bls_release_url")
                and url == "https://fred.stlouisfed.org/series/" + obs["series_id"])
    if code == "USD":
        # BEA parser binds Next release to the specific announcement.
        basis = live.public_observation(obs).get("publication_basis")
        return (url == "https://apps.bea.gov/national/Release/XLS/Survey/Section1All_xls.xlsx"
                and isinstance(basis, str) and re.fullmatch(
                    r"https://www\.bea\.gov/news/\d{4}/[a-z0-9-]*gdp[a-z0-9-]*", basis)
                and live.timestamp(obs.get("published_at")) is not None)
    if code == "GBP":
        return _ons_due(factor, obs, checked) == due
    if code in ("EUR", "CHF"):
        return any(live.timestamp(row["due_at"]) == due
                   and row["previous_period"] == obs.get("reference_period")
                   and row["next_due_precision"] == obs.get("next_due_precision")
                   for row in scheduled_releases(code, factor))
    if code == "CAD":
        _, product = live.STATCAN_PRODUCTS[factor]
        if url != "https://www150.statcan.gc.ca/t1/tbl1/en/tv.action?pid=" + product:
            return False
        if factor == "Inflation":
            from official_macro import statcan_cpi_next_due
            return statcan_cpi_next_due(obs.get("reference_period")) == due
        return factor == "GDP" or due.astimezone(ZoneInfo("America/Toronto")).time() == time(8, 30)
    if code == "AUD":
        # The CPI release index supplies an explicit timezone-aware timestamp.
        return url == "https://data.api.abs.gov.au/rest/data/" + obs["series_id"].replace(":", "/")
    if code == "JPY":
        if factor == "Inflation":
            return (url.endswith("statdisp_id=0004052037")
                    and due.astimezone(ZoneInfo("Asia/Tokyo")).time() == time(8, 30))
        return url.endswith("statInfId=000031831358")
    if code == "NZD":
        prefix = {"GDP": "gross-domestic-product", "Arbeitsmarkt": "labour-market-statistics",
                  "Inflation": "consumers-price-index"}[factor]
        return url.startswith("https://www.stats.govt.nz/information-releases/" + prefix + "-")
    return False


def _ons_due(factor, obs, checked):
    from official_ons import ons_live_release_metadata, ons_labour_december_due, LABOUR_URL
    if factor == "Arbeitsmarkt":
        if obs.get("source_url") != LABOUR_URL:
            return None
        return ons_labour_december_due(date.fromisoformat(obs["release_date_known"]), checked, checked)
    metadata = ons_live_release_metadata(factor, obs, now=checked, checked_at=checked)
    return live.timestamp(metadata["next_due_at"])


# Japan LFS basic tabulation only. Footnote 1 sets 08:30 Tokyo for these
# dates. The separate detailed tabulation runs at 14:00. Display only:
# neither the observed vintage nor the midnight eligibility cutoff changes.
_JP_LFS_SOURCE = "https://www.stat.go.jp/data/roudou/pdf/kohyo26.pdf"
_JP_LFS_DAYS = (
    ("2026-10", "2026-12-01", "2026-11", "2026-12-25"),
    ("2026-11", "2026-12-25", "2026-12", "2027-01-29"),
    ("2026-12", "2027-01-29", "2027-01", "2027-03-02"),
    ("2027-01", "2027-03-02", "2027-02", "2027-03-30"),
)


def japan_labour_notice(now):
    if now.utcoffset() is None or now.astimezone(BERLIN).date() < date(2026, 12, 12):
        return None
    for previous, released, period, day in _JP_LFS_DAYS:
        planned = datetime.combine(date.fromisoformat(day), time(8, 30), ZoneInfo("Asia/Tokyo"))
        if planned > now:
            return previous, released, period, planned
    return None


# Calendar evidence checked 2026-12-12. These clocks only describe planned
# publications. They never extend the midnight cutoffs for the prior vintage.
_NZ_CALENDAR = "https://www.stats.govt.nz/release-calendar/"
_NZ_ICS = _NZ_CALENDAR + "calendar-export"
_CA_GDP = "https://www150.statcan.gc.ca/n1/daily-quotidien/261130/dq261130a-eng.htm"
_CA_SCHEDULE = "https://www150.statcan.gc.ca/n1/dai-quo/cal2-eng.htm"
# Each NZ quarterly VEVENT has an explicit 10:45 start in Pacific/Auckland.
# The separate monthly CPI release for April 2027 is outside this contract.
_QUARTERS = {
    ("NZD", "GDP"): (("2026-Q3", "2026-12-17"), ("2026-Q4", "2027-03-18"),
                     ("2027-Q1", "2027-06-17")),
    ("NZD", "Inflation"): (("2026-Q4", "2027-01-27"), ("2027-Q1", "2027-04-23")),
    ("NZD", "Arbeitsmarkt"): (("2026-Q4", "2027-02-03"), ("2027-Q1", "2027-05-05")),
    ("CAD", "GDP"): (("2026-Q4", "2027-03-01"),),
}


def quarter_notice(code, factor, now):
    if now.utcoffset() is None or now.astimezone(BERLIN).date() < date(2026, 12, 12):
        return None
    for period, day in _QUARTERS.get((code, factor), ()):
        zone, clock = (("Pacific/Auckland", time(10, 45)) if code == "NZD" else
                       ("America/Toronto", time(8, 30)))
        planned = datetime.combine(date.fromisoformat(day), clock, ZoneInfo(zone))
        if now < planned:
            return period, planned
    return None


def _quarter_clock(code, factor, obs, local, now):
    notice = quarter_notice(code, factor, now)
    if not notice or notice[1].date() != local.date() or obs.get("frequency") != "quarterly":
        return None
    period, planned = notice
    first = date(int(period[:4]), int(period[-1]) * 3 - 2, 1)
    prior = first - timedelta(days=1)
    if (obs.get("date") != prior.isoformat()
            or obs.get("reference_period") != f"{prior.year}-Q{prior.month // 3}"):
        return None
    if code == "CAD":
        if obs.get("release_date_known") != "2026-11-30":
            return None
    else:
        prefix = {"GDP": "gross-domestic-product", "Inflation": "consumers-price-index",
                  "Arbeitsmarkt": "labour-market-statistics"}[factor]
        month = {3: "march", 6: "june", 9: "september", 12: "december"}[prior.month]
        if obs.get("source_url") != (f"https://www.stats.govt.nz/information-releases/"
                                    f"{prefix}-{month}-{prior.year}-quarter/"):
            return None
    return planned


def _event(batch, completed, now, code, factor):
    record = batch["currencies"][code][factor]
    if (publication_hold(code, factor) or record.get("last_error")
            or not live.eligible(record, now, factor, code)[0]
            or live.current_freshness(record, now, factor) not in ("FRESH", "AGING")):
        return None
    checked = live.timestamp(record["checked_at"])
    due = live.timestamp(record.get("next_due_at"))
    obs = record["observation"]
    precision = obs.get("next_due_precision")
    # Older snapshots lack the two December deadlines. Use the verified ONS
    # calendar only if every deadline field is absent. Never repair a conflict.
    if (code == "GBP" and factor in ("Inflation", "Arbeitsmarkt") and
            record.get("next_due_at") is None and obs.get("next_due_at") is None and precision is None):
        due = _ons_due(factor, obs, checked)
        if due is not None:
            precision = SCHEDULED
            obs = {**obs, "next_due_at": due.isoformat(), "next_due_precision": precision}
    source, series, precisions, publisher = SERIES[code, factor]
    if (checked > completed or due is None or due <= now or due.second or due.microsecond
            or live.timestamp(obs.get("next_due_at")) != due
            or obs.get("source") != source or precision not in precisions
            or obs.get("series_id") not in (series if isinstance(series, tuple) else (series,))
            or obs["date"] > checked.date().isoformat()
            or any(obs.get(field) is not None and not live.timestamp(obs[field]) <= completed
                   for field in ("published_at", "checked_at"))
            or not _evidence(batch, code, factor, obs, due, checked)):
        return None
    frontier = record.get("release_frontier")
    if frontier and frontier.get("date") == obs["date"] and frontier.get("next_due_at") is not None:
        if live.timestamp(frontier["next_due_at"]) != due or frontier.get("next_due_precision") != precision:
            return None
    if precision in DAY_ZONES:
        zone, label = DAY_ZONES[precision]
        local = due.astimezone(ZoneInfo(zone))
        if local.time() != time.min:
            return None
        planned = _quarter_clock(code, factor, obs, local, now)
        if (code, factor) == ("JPY", "Arbeitsmarkt"):
            notice = japan_labour_notice(now)
            if (notice and obs.get("reference_period") == obs["date"][:7] == notice[0]
                    and obs.get("release_date_known") == notice[1] and local.date() == notice[3].date()):
                planned = notice[3]
        if not planned:
            return Event(code, factor, publisher, local.date().isoformat(), "", label)
        due = planned
    local = due.astimezone(BERLIN)
    zone = "MESZ" if local.dst() else "MEZ"
    return Event(code, factor, publisher, local.date().isoformat(), local.strftime("%H:%M"), zone)


def calendar_events(batch, now):
    """Keep approved events in a PARTIAL run. Never blend batches."""
    try:
        completed = live.timestamp(batch.get("completed_at"))
        started = live.timestamp(batch.get("last_attempt_at"))
        currencies = batch["currencies"]
        if (batch.get("model_version") != live.MODEL or batch.get("status") not in ("SUCCESS", "PARTIAL")
                or not started <= completed <= now or completed - started > timedelta(days=1)
                or type(batch.get("eligible_factors")) is not int or not 1 <= batch["eligible_factors"] <= 40
                or (batch["status"] == "SUCCESS") != (batch["eligible_factors"] == 40)
                or set(currencies) != set(live.CURRENCIES)
                or any(set(row) != set(live.FACTORS) for row in currencies.values())):
            return None, []
    except (AttributeError, KeyError, TypeError, ValueError, OverflowError):
        return None, []
    result = []
    for code, factor in SERIES:
        try:
            event = _event(batch, completed, now, code, factor)
        except (AttributeError, KeyError, TypeError, ValueError, OverflowError):
            continue
        if event:
            result.append(event)
    return completed, sorted(result, key=lambda e: (e.date, e.clock, e.currency, e.factor))


# Dates refer to decisions, never to the first meeting day or the start of
# a press conference. They cannot change any score or policy validity limit.
class Decision(NamedTuple):
    currency: str
    bank: str
    day: str
    zone: str
    clock: str
    link: str
    time_source: str = ""
    index_only: bool = False
    local_notice: str = ""


DECISIONS = (
    Decision("GBP", "Bank of England", "2026-12-17", "Europe/London", "",
             "https://www.bankofengland.co.uk/monetary-policy-summary-and-minutes/2026/december-2026",
             local_notice="12 Uhr laut Ankündigung · Zeitzone offen"),
    Decision("EUR", "EZB", "2026-12-17", "Europe/Berlin", "14:15",
             "https://www.ecb.europa.eu/press/calendars/mgcgc/html/index.en.html",
             "https://www.ecb.europa.eu/press/govcdec/mopo/html/index.en.html"),
    Decision("JPY", "Bank of Japan", "2026-12-18", "Asia/Tokyo", "",
             "https://www.boj.or.jp/en/about/calendar/index.htm"),
    Decision("USD", "Federal Reserve", "2027-01-27", "America/New_York", "",
             "https://www.federalreserve.gov/monetarypolicy/fomccalendars.htm"),
    Decision("CAD", "Bank of Canada", "2027-01-27", "America/Toronto", "09:45",
             "https://www.bankofcanada.ca/2026/07/bank-canada-publishes-2027-schedule-policy-interest-rate-announcements-other-major-publications/"),
    Decision("AUD", "Reserve Bank of Australia", "2027-02-09", "Australia/Sydney", "14:30",
             "https://www.rba.gov.au/coming-up/"),
    Decision("NZD", "Reserve Bank of New Zealand", "2027-02-10", "Pacific/Auckland", "",
             "https://www.rbnz.govt.nz/news-and-events/how-we-release-information/ocr-decision-dates-and-financial-stability-report-dates-to-feb-2028",
             index_only=True),
    Decision("CHF", "SNB", "2027-03-18", "Europe/Zurich", "09:30",
             "https://www.snb.ch/en/services-events/digital-services/event-schedule",
             "https://www.snb.ch/public/ical/event/en/32dfec99-61dd-4271-a0c7-b122b74ce4d7.ics"),
)


def policy_agenda(now, currencies=None):
    """List upcoming official decisions, with day-only announcements clearly separate."""
    if now.utcoffset() is None or now.astimezone(BERLIN).date() < date(2026, 12, 12):
        return []
    result = []
    for item in DECISIONS:
        if currencies is not None and item.currency not in currencies:
            continue
        zone = ZoneInfo(item.zone)
        if item.clock:
            release = datetime.fromisoformat(item.day + "T" + item.clock).replace(tzinfo=zone)
            if release <= now:
                continue
            berlin = release.astimezone(BERLIN)
            label = berlin.strftime("%d.%m.%Y · %H:%M ") + ("MESZ" if berlin.dst() else "MEZ")
        else:
            local_day = now.astimezone(zone).date()
            day = date.fromisoformat(item.day)
            if local_day > day:
                continue
            place = {"GBP": "London", "JPY": "Tokio", "USD": "Washington", "NZD": "Wellington"}[item.currency]
            label = day.strftime("%d.%m.%Y") + " · " + place + " · " + (item.local_notice or "Uhrzeit offen")
            if local_day == day:
                label += " · möglicherweise bereits veröffentlicht"
        result.append((item, label))
    return result


def _show_decisions(ui, now, currencies):
    ui.markdown("**Zinsentscheidungen**")
    agenda = policy_agenda(now, currencies)
    if not agenda:
        ui.caption("Für diese Auswahl ist kein weiterer Zinstermin hinterlegt.")
        return
    ui.caption("Kalenderstand 12.12.2026 · Zeiten mit MEZ oder MESZ gelten für Berlin. Sonst gilt das Ortsdatum der Bank. "
               "Termine können sich ändern. Die Links führen zu den Bekanntmachungen der Zentralbanken.")
    lines = []
    for decision, label in agenda:
        evidence = f"[{decision.bank}]({decision.link})"
        if decision.time_source:
            evidence += f" · [Uhrzeit]({decision.time_source})"
        if decision.index_only:
            evidence += " · nur über den Suchindex belegt"
        lines.append(f"- **{decision.currency}** · {label}  \n  {evidence}")
    ui.markdown("\n".join(lines))


def eurostat_agenda(now):
    """General releases for the euro area, separate from fixed EA21 data delivery."""
    today = now.astimezone(ZoneInfo("Europe/Luxembourg")).date().isoformat()
    entries = [("2026-12-17", "Inflation · November 2026 · Folgeveröffentlichung",
                "https://ec.europa.eu/eurostat/news/release-calendar?start=1797202800000&type=listWeek")]
    for factor, title in (("Inflation", "Inflation · Schnellschätzung"),
                          ("Arbeitsmarkt", "Arbeitslosenquote")):
        for floor in eurostat_period_floors("EUR", factor):
            month = floor["minimum_period_start"][:7]
            entries.append((floor["release_date_known"], f"{title} · {month}", floor["source"]))
    return sorted(entry for entry in entries if entry[0] >= today)


_ESRI_NOTICE = "https://www.esri.cao.go.jp/en/sna/data/sokuhou/files/2026/qe263_2/pdf/gaiyou2632_e.pdf"
_GDP_NOTICES = (
    ("USD", "2026-12-23T08:30", "America/New_York", "3. Quartal 2026 · dritte Schätzung",
     "BEA", "https://www.bea.gov/news/2026/gdp-second-estimate-and-corporate-profits-3rd-quarter-2026"),
    ("JPY", "2027-02-15T08:50", "Asia/Tokyo", "4. Quartal 2026 · erste Schätzung", "ESRI", _ESRI_NOTICE),
    ("JPY", "2027-03-09T08:50", "Asia/Tokyo", "4. Quartal 2026 · zweite Schätzung", "ESRI", _ESRI_NOTICE),
)


def gdp_agenda(now, events, currencies=None):
    """Only supplement absent calendar rows. Never supply or renew an observation."""
    if now.utcoffset() is None or now.astimezone(BERLIN).date() < date(2026, 12, 12):
        return []
    covered = {event.currency for event in events if event.factor == "GDP"}
    entries = []
    for code, local, zone, stage, publisher, url in _GDP_NOTICES:
        if code in covered or (currencies is not None and code not in currencies):
            continue
        due = datetime.fromisoformat(local).replace(tzinfo=ZoneInfo(zone))
        if due > now:
            entries.append((code, due.astimezone(BERLIN), stage, publisher, url))
            covered.add(code)
    return entries


def _show_eurostat(ui, now):
    entries = eurostat_agenda(now)
    if entries:
        ui.markdown("**EUR · Eurostat-Wochenkalender**")
        ui.caption("Ortsdatum in Luxemburg. Der Kalender nennt keine Uhrzeit und garantiert "
                   "keinen Lieferzeitpunkt für die EA21-Reihen. Termine können sich ändern.")
        for day, title, source in entries:
            ui.markdown(f"- [{'.'.join(reversed(day.split('-')))}]({source}) · {title}")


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
            local = notice[3].astimezone(BERLIN)
            ui.markdown(f"**JPY · Arbeitsmarkt · {notice[2]}** · geplant für "
                        f"{local:%d.%m.%Y um %H:%M} Uhr in Berlin · {source}")
        elif jp_row.clock:
            ui.caption(f"JPY · Arbeitsmarkt · {notice[2]} · geplante Uhrzeit laut {source}. "
                       "Die Freigabe des bisherigen Werts endet spätestens zu Tagesbeginn in Tokio.")
    if show_eur:
        _show_eurostat(ui, now)
    notices = gdp_agenda(now, events, pair if pair_only else None)
    if notices:
        ui.markdown("**Weitere BIP-Termine · Berlin**")
        ui.caption("Amtliche Ankündigungen vom Kalenderstand 12.12.2026. "
                   "Diese Termine bestätigen keinen Messwert. Änderungen sind möglich.")
        for code, due, stage, publisher, url in notices:
            ui.markdown(f"- **{code}** · {due:%d.%m.%Y um %H:%M} Uhr · {stage} · [{publisher}]({url})")
    _show_decisions(ui, now, pair if pair_only else None)
    if completed is not None and len(pair) == 2:
        missing = [c for c in pair if not any(event.currency == c for event in events)]
        if missing:
            ui.caption("Kein Konjunkturtermin im Datenlauf für " + " und ".join(missing) + ".")
