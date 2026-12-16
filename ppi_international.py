"""Public, read-only national producer price panels. No market or CORE calls."""
from datetime import datetime
import json
from pathlib import Path
from zoneinfo import ZoneInfo

from ppi_us import release_window

DATA = Path(__file__).with_name("research_data")
ONS = "https://www.ons.gov.uk/economy/inflationandpriceindices/datasets/producerpriceinflationstatistics"
OGL = "https://www.nationalarchives.gov.uk/doc/open-government-licence/version/3/"
BFS = "https://dam-api.bfs.admin.ch/hub/api/dam/"
OPEN_BY = "https://opendata.swiss/de/terms-of-use#terms_by"
# Each list includes a final boundary, never an open-ended last observation.
# ONS release calendar, producer price inflation. BFS agenda, German packages.
UK_DATES = (
    "2026-11-18", "2026-12-16", "2027-01-20", "2027-02-17", "2027-03-24",
    "2027-04-21", "2027-05-19", "2027-06-16", "2027-07-21", "2027-08-18",
    "2027-09-15", "2027-10-20", "2027-11-17", "2027-12-15", "2028-01-19",
)
CH_PACKAGES = {
    "2026-10-15": "2026-0256", "2026-11-13": "2026-0257", "2026-12-15": "2026-0258",
    "2027-01-19": "2027-0008", "2027-02-15": "2027-501", "2027-03-15": "2027-507",
    "2027-04-15": "2027-504", "2027-05-14": "2027-508", "2027-06-14": "2027-510",
    "2027-07-13": "2027-512", "2027-08-13": "2027-513", "2027-09-14": "2027-514",
    "2027-10-14": "2027-515", "2027-11-12": "2027-517", "2027-12-14": "2027-518",
}
SERIES = {"GBP": ("GB7S", "GBBV"), "CHF": ("PPI_TOT", "9301_2")}
FILES = {"USD": "us_ppi.json", "GBP": "uk_ppi.json", "CHF": "ch_ppi.json"}


def render_contact(ui):
    """Provide an account-independent contact route without exposing visitor inputs."""
    from shared_snapshot import PROJECT_API
    ui.title("FX Dashboard · FXMacroResearch/1.0")
    ui.markdown(
        "The **FX Dashboard project** operates this collector. It checks UK producer "
        "output prices and the national core measure for a free macroeconomic dashboard. "
        "It checks the ONS bulletin and downloads one workbook per monthly release. "
        "The dashboard serves stored rates. Viewing it never triggers a PPI download."
    )
    ui.subheader("Contact the project")
    ui.markdown(
        f"Open the [public GitHub project record]({PROJECT_API}). "
        "Find the **html_url** ending in **/forex-dashboard** and open that address. "
        "Choose **Issues** and then **New issue**. Use **FXMacroResearch** in the title "
        "for requests about access, attribution or rate limits."
    )
    ui.caption("GitHub sign-in is required to post. Issues are public. "
               "Please omit personal information, credentials and request logs.")


def window(currency, now):
    if currency == "USD":
        return release_window(now)
    if not isinstance(now, datetime) or now.utcoffset() is None or currency not in SERIES:
        return None
    if currency == "CHF":
        days, hour, zone = CH_PACKAGES, "08:30", "Europe/Zurich"
    else:
        days, hour, zone = UK_DATES, "07:00", "Europe/London"
    schedule = [datetime.fromisoformat(d + "T" + hour).replace(tzinfo=ZoneInfo(zone)) for d in days]
    for start, due in zip(schedule, schedule[1:]):
        if start <= now < due:
            from datetime import timedelta
            period = (start.date().replace(day=1) - timedelta(days=1)).isoformat()[:7]
            return period, start, due
    return None


def read(path):
    def unique(items):
        if len(dict(items)) != len(items):
            raise ValueError("duplicate field")
        return dict(items)
    try:
        if path.is_symlink() or path.stat().st_size > 8192:
            return None
        return json.loads(path.read_text(encoding="utf-8"), object_pairs_hook=unique)
    except (OSError, ValueError, RecursionError):
        return None


def rows_for(currency, snapshot, now):
    if currency == "USD":
        from ppi_us import display_rows
        return display_rows(snapshot, now)
    schedule = window(currency, now)
    if not schedule or not isinstance(snapshot, dict):
        return []
    period, start, _ = schedule
    swiss = currency == "CHF"
    source = ("Bundesamt für Statistik (BFS), Produzenten- und Importpreisindex, "
              "Produzentenpreisindex (PPI), Detailergebnisse" if swiss else
              "Office for National Statistics, Producer price inflation statistics")
    license_text = ("Open use – Must provide the source. " + OPEN_BY if swiss else
                    "Contains public sector information licensed under the Open Government Licence v3.0. " + OGL)
    try:
        stamp = datetime.fromisoformat(snapshot["retrieved_at"].replace("Z", "+00:00"))
        if snapshot["period"] != period or not start <= stamp <= now:
            return []
        if swiss:
            package = CH_PACKAGES[start.date().isoformat()]
            if snapshot["package"] != package or snapshot["license"] != "OPEN-BY":
                return []
            url = "https://statistik.admin.ch/de/news/" + package
        else:
            if snapshot["license"] != "OGL-3.0":
                return []
            url = ONS
        rows = []
        for name, sid, title in zip(("headline", "core"), SERIES[currency],
                                    ("Produzentenpreise gesamt", "Kernrate")):
            item = snapshot[name]
            rates = (item["mom_pct"], item["yoy_pct"])
            if (item["series"] != sid or item["preliminary"] is not (currency == "GBP")
                    or any(type(v) not in (int, float) or not -100 < v < 100
                           or round(v, 1) != v for v in rates)):
                return []
            rows.append({"Index": title, "Monat": period,
                         "Zum Vormonat": f"{rates[0]:+.1f} %".replace(".", ","),
                         "Zum Vorjahr": f"{rates[1]:+.1f} %".replace(".", ","),
                         "Stand": "Vorläufig" if item["preliminary"] else "Revisionen möglich",
                         "Abruf (Berlin)": stamp.astimezone(ZoneInfo("Europe/Berlin")).strftime("%d.%m.%Y %H:%M"),
                         "Reihe": sid, "Quelle": source, "Publikation": url, "Lizenz": license_text,
                         "Berechnung": "Eigene Berechnung aus BFS-Indizes" if swiss else "Amtliche ONS-Raten"})
        return rows
    except (TypeError, KeyError, ValueError, AttributeError, OverflowError):
        return []


def render_national_ppi(ui, now):
    from dashboard_ui import render_table
    for currency, country, note in (
        ("GBP", "Großbritannien", "Abgabepreise im verarbeitenden Gewerbe für den Inlandsmarkt. "
         "Die britische Kernrate schließt Lebensmittel, Getränke, Tabak und Mineralölprodukte aus."),
        ("CHF", "Schweiz", "Produzentenpreise einschließlich Exporten, ohne Importpreisindex. "
         "Die Schweizer Kernrate schließt Rohstoffe und weitere stark schwankende Gruppen aus, "
         "darunter Fleisch, Mineralölprodukte, Metalle und Gas. Teile von Nahrung und Energie bleiben enthalten."),
    ):
        with ui.expander(country + " · Erzeugerpreise und Kernrate", expanded=False):
            ui.caption(note + " Zusatzinformation ohne CORE-Gewicht.")
            interval = window(currency, now)
            if interval:
                deadline = interval[2].astimezone(ZoneInfo("Europe/Berlin"))
                ui.caption(f"Nächste geplante Veröffentlichung am {deadline:%d.%m.%Y um %H:%M} Uhr (Berlin).")
            rows = rows_for(currency, read(DATA / FILES[currency]), now)
            if not rows:
                ui.caption("Für den aktuell fälligen Berichtsmonat fehlt eine verifizierte Ausgabe."
                           if interval else "Der Veröffentlichungskalender muss aktualisiert werden.")
                continue
            render_table(ui, rows, title=country + " · Erzeugerpreise", key="fx_table_ppi_" + currency.lower(),
                         display_columns=range(7))
            first = rows[0]
            label, link = ("OPEN-BY", OPEN_BY) if currency == "CHF" else ("Open Government Licence v3.0", OGL)
            ui.markdown(f"[{first['Quelle']}]({first['Publikation']}) · [{label}]({link})")
            ui.caption(first["Berechnung"] if currency == "CHF" else
                       "Contains public sector information licensed under the Open Government Licence v3.0.")
