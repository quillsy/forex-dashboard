"""Read a US BLS v1 PPI response for research, without fetching or scoring.

The caller supplies the latest released month from independent release evidence.
A matching month alone does not establish a publication time or vintage. Changes
are computed from published indexes, which can differ slightly from releases
computed with greater precision. A missing preliminary flag never proves finality.
"""

from datetime import date, timedelta
from decimal import Decimal, ROUND_HALF_UP
import re


# Final demand, and final demand excluding food and energy. The core
# definition retains trade services. WPS is adjusted, WPU is unadjusted.
_SERIES = {
    "headline": ("WPSFD4", "WPUFD4"),
    "core": ("WPSFD49104", "WPUFD49104"),
}
BLS_SERIES_IDS = _SERIES["headline"] + _SERIES["core"]
_MONTH_NAMES = (
    "January", "February", "March", "April", "May", "June", "July", "August",
    "September", "October", "November", "December",
)


def _series_data(payload):
    if (not isinstance(payload, dict) or payload.get("status") != "REQUEST_SUCCEEDED"
            or payload.get("message") != []):
        raise ValueError("PPI_BLS_STATUS")
    results = payload.get("Results")
    # Published v1 examples wrap the series object in a one-element array.
    if isinstance(results, list) and len(results) == 1:
        results = results[0]
    if not isinstance(results, dict) or not isinstance(results.get("series"), list):
        raise ValueError("PPI_BLS_RESULTS")
    by_id = {}
    for entry in results["series"]:
        sid = entry.get("seriesID") if isinstance(entry, dict) else None
        if sid not in BLS_SERIES_IDS or sid in by_id:
            raise ValueError("PPI_BLS_SERIES")
        by_id[sid] = entry.get("data")
    return by_id


def _index(row):
    raw = row.get("value")
    if not isinstance(raw, str) or not re.fullmatch(r"[0-9]{1,4}(?:\.[0-9]{1,6})?", raw):
        raise ValueError("PPI_BLS_INDEX")
    value = Decimal(raw)
    if value <= 0:
        raise ValueError("PPI_BLS_INDEX")
    notes = row.get("footnotes")
    if not isinstance(notes, list):
        raise ValueError("PPI_BLS_FOOTNOTES")
    preliminary = False
    for note in notes:
        if note == {}:
            continue
        if not isinstance(note, dict) or note.get("code") not in ("P", "R"):
            raise ValueError("PPI_BLS_FOOTNOTES")
        preliminary |= note["code"] == "P"
    return value, preliminary


def _change(rows, required, baseline):
    if not isinstance(rows, list) or not rows:
        raise ValueError("PPI_BLS_DATA")
    months = {}
    tagged = any(isinstance(row, dict) and "latest" in row for row in rows)
    for row in rows:
        if not isinstance(row, dict):
            raise ValueError("PPI_BLS_ROW")
        code, year = row.get("period"), row.get("year")
        if code == "M13":  # Annual averages cannot supply either index.
            continue
        if (not isinstance(code, str) or not re.fullmatch(r"M(0[1-9]|1[0-2])", code)
                or not isinstance(year, str) or not re.fullmatch(r"[1-9][0-9]{3}", year)):
            raise ValueError("PPI_BLS_PERIOD")
        month = date(int(year), int(code[1:]), 1)
        if month in months or row.get("periodName") != _MONTH_NAMES[month.month - 1]:
            raise ValueError("PPI_BLS_PERIOD")
        latest = row.get("latest")
        if month == required and tagged:
            if latest is not True and latest != "true":
                raise ValueError("PPI_BLS_LATEST")
        elif latest is not None and latest is not False and latest != "false":
            raise ValueError("PPI_BLS_LATEST")
        months[month] = row
    if max(months, default=None) != required or baseline not in months:
        raise ValueError("PPI_BLS_COMPARISON")
    current, current_prelim = _index(months[required])
    previous, previous_prelim = _index(months[baseline])
    change = (current - previous) * 100 / previous
    return float(change.quantize(Decimal("0.1"), rounding=ROUND_HALF_UP)), current_prelim or previous_prelim


def _parse(payload, required_month, variants):
    if not isinstance(required_month, str) or not re.fullmatch(r"[1-9][0-9]{3}-(0[1-9]|1[0-2])", required_month):
        raise ValueError("PPI_BLS_REQUIRED_MONTH")
    required = date.fromisoformat(required_month + "-01")
    previous_month = (required - timedelta(days=1)).replace(day=1)
    previous_year = required.replace(year=required.year - 1)
    data = _series_data(payload)
    output = {"period": required_month}
    for variant in variants:
        adjusted, unadjusted = _SERIES[variant]
        monthly, mom_prelim = _change(data.get(adjusted), required, previous_month)
        annual, yoy_prelim = _change(data.get(unadjusted), required, previous_year)
        output[variant] = {
            "mom_pct": monthly, "yoy_pct": annual,
            "mom_series_id": adjusted, "yoy_series_id": unadjusted,
            "preliminary": mom_prelim or yoy_prelim,
        }
    return output


def parse_us_ppi(payload, required_month):
    """Return both PPI variants for one verified month or fail atomically."""
    return _parse(payload, required_month, ("headline", "core"))


def parse_us_ppi_variant(payload, required_month, variant):
    """Read one complete pair without borrowing a missing leg from another."""
    if variant not in ("headline", "core"):
        raise ValueError("PPI_BLS_VARIANT")
    return _parse(payload, required_month, (variant,))


# BLS schedule checked 2026-12-15. Times are planned, never release evidence.
# https://www.bls.gov/schedule/news_release/ppi.htm
_RELEASES = (
    ("2026-10", "2026-11-13"), ("2026-11", "2026-12-15"),
    ("2026-12", "2027-01-14"), ("2027-01", "2027-02-12"),
    ("2027-02", "2027-03-12"), ("2027-03", "2027-04-14"),
    ("2027-04", "2027-05-13"), ("2027-05", "2027-06-11"),
    ("2027-06", "2027-07-15"), ("2027-07", "2027-08-10"),
    ("2027-08", "2027-09-10"), ("2027-09", "2027-10-15"),
    ("2027-10", "2027-11-12"), ("2027-11", "2027-12-15"),
)
BLS_API = "https://api.bls.gov/publicAPI/v1/timeseries/data/"


def release_window(now):
    """Require known deadlines on both sides, including US/EU DST gaps."""
    from datetime import datetime
    from zoneinfo import ZoneInfo
    from live_data import _check_instant
    now = _check_instant(now)
    if now is None:
        return None
    eastern = ZoneInfo("America/New_York")
    schedule = [(period, datetime.fromisoformat(day + "T08:30").replace(tzinfo=eastern))
                for period, day in _RELEASES]
    for (period, start), (_, due) in zip(schedule, schedule[1:]):
        if start <= now < due:
            return period, start, due
    return None


def research_snapshot(payload, retrieved_at):
    """Project a verified BLS response into two derived series, never raw data."""
    window = release_window(retrieved_at)
    if not window:
        raise ValueError("PPI_SCHEDULE_UNKNOWN")
    return dict(parse_us_ppi(payload, window[0]), source=BLS_API, retrieved_at=retrieved_at.isoformat())


def display_rows(snapshot, now):
    """Only show a bounded snapshot for the current scheduled month."""
    from research_clock import stamp as read_stamp
    from zoneinfo import ZoneInfo
    window = release_window(now)
    if not window or not isinstance(snapshot, dict) or snapshot.get("source") != BLS_API:
        return []
    try:
        checked = read_stamp(snapshot["retrieved_at"])
        if snapshot.get("period") != window[0] or not window[1] <= checked <= now:
            return []
        rows = []
        for variant, label in (("headline", "Headline PPI"), ("core", "Core PPI")):
            item = snapshot[variant]
            if ((item["mom_series_id"], item["yoy_series_id"]) != _SERIES[variant]
                    or type(item["preliminary"]) is not bool):
                return []
            rates = item["mom_pct"], item["yoy_pct"]
            if any(type(x) not in (int, float) or not -100 < x < 100
                   or round(x, 1) != x for x in rates):
                return []
            rows.append({"Index": label, "Monat": window[0],
                         "Zum Vormonat (saisonbereinigt)": f"{rates[0]:+.1f} %".replace(".", ","),
                         "Zum Vorjahr (unbereinigt)": f"{rates[1]:+.1f} %".replace(".", ","),
                         "Stand": "Vorläufig" if item["preliminary"] else "Revisionen möglich",
                         "Prüfzeit im Datensatz (Berlin)": checked.astimezone(ZoneInfo("Europe/Berlin")).strftime("%d.%m.%Y %H:%M")})
        return rows
    except (ValueError, KeyError, TypeError, AttributeError, OverflowError):
        return []


def render_us_ppi(ui, now):
    """Read-only research panel. No browser or server-side provider query."""
    from ppi_export import View
    from pathlib import Path
    from zoneinfo import ZoneInfo
    from dashboard_ui import render_table
    with ui.expander("USA · Headline PPI und Core PPI", expanded=False):
        ui.caption("Erzeugerpreise für die Endnachfrage. Core PPI schließt Lebensmittel und Energie aus. "
                   "Handelsdienstleistungen bleiben enthalten. Beide Reihen sind Zusatzinformationen ohne CORE-Gewicht.")
        path = Path(__file__).with_name("research_data") / "us_ppi.json"
        view = View("USD", path, now)
        if view.rows and not view.visible():
            ui.warning(view.notice)
            return
        if view.interval:
            deadline = view.due.astimezone(ZoneInfo("Europe/Berlin"))
            ui.caption(f"Nächste geplante Veröffentlichung am {deadline:%d.%m.%Y um %H:%M} Uhr (Berlin). "
                       "[BLS-Termine](https://www.bls.gov/schedule/news_release/ppi.htm)")
        if view.rows:
            render_table(ui, view.rows, title="US-Erzeugerpreise", key="fx_table_us_ppi", ppi_view=view)
            ui.caption("Die gespeicherte Prüfzeit kann den Beginn der Abfrage bezeichnen. "
                       "Der erste Empfang ist nicht belegt.")
            ui.caption("Eigene Berechnung aus veröffentlichten Indexständen der U.S. Bureau of Labor Statistics. "
                       "Rundungsabweichungen sind möglich. BLS.gov cannot vouch for the data or analyses derived "
                       "from these data after the data have been retrieved from BLS.gov.")
        else:
            ui.caption(view.notice)
        ui.markdown("[Amtlicher PPI-Bericht](https://www.bls.gov/news.release/ppi.htm) · "
                    "[BLS-Serienverzeichnis](https://download.bls.gov/pub/time.series/wp/wp.series)")
