"""Display Eurostat's two checked EA21 producer price series, without collection or scoring."""
from decimal import Decimal
import re
from zoneinfo import ZoneInfo

from ppi_export import View, _utc
from research_clock import instant

TITLE = "Euroraum · Industrielle Erzeugerpreise"
DATASET = "https://ec.europa.eu/eurostat/databrowser/view/sts_inppd_m/default/table?lang=en"
DOI = "https://doi.org/10.2908/STS_INPPD_M"
RIGHTS = "https://ec.europa.eu/eurostat/help/copyright-notice"
NEWS = "https://ec.europa.eu/eurostat/en/web/products-euro-indicators/w/4-%d%m%Y-ap"
SCOPE = "Euroraum (EA21) · Inlandsmarkt · Basis 2021 = 100 · weder saison- noch kalenderbereinigt."
NOTE = ("Der separate Ausschlussindex ist kein offizieller Core-PPI. "
        "Beide Reihen haben 0 % Gewicht im Score.")
CREDIT = ("Originalraten von Eurostat. Auswahl und deutsche Beschriftung durch das Dashboard. "
          "Eurostat ist für diese Darstellung nicht verantwortlich.")
SERIES = (("Gesamte Industrie", "B-E36"), ("Industrie ohne Energie", "B_C_X_MIG_NRG"))
MESSAGES = {
    "EU_PPI_MISSING": "Für den Euroraum liegt noch keine belegte PPI-Ausgabe vor.",
    "EU_PPI_OUTDATED": "Die gespeicherte PPI-Ausgabe ist überholt. Die neue Ausgabe ist noch nicht bestätigt.",
    "EU_PPI_UNSCHEDULED": "Für diesen Zeitpunkt fehlt ein bestätigter PPI-Veröffentlichungskalender.",
    "EU_PPI_TIME": "Die PPI-Prüfzeit ist ungültig. Es werden keine Werte angezeigt.",
    "EU_PPI_INVALID": "Die Eurostat-Belege sind unvollständig oder widersprüchlich.",
}


def _local(value):
    return value.astimezone(ZoneInfo("Europe/Berlin")).strftime("%d.%m.%Y um %H:%M:%S")


def _number(value, *, level=False):
    if (type(value) is not Decimal or not value.is_finite()
            or value.as_tuple().exponent != -1 or len(value.as_tuple().digits) > 10
            or value <= (0 if level else -100) or (value.is_zero() and value.is_signed())):
        raise ValueError("EU_PPI_INVALID")
    if level:
        return f"{value:.1f}".replace(".", ",")
    return f"{value:+.1f} %".replace(".", ",") if value else "0,0 %"


class EuroPpiView(View):
    """Keep the original rates, levels, source links and publication bound to one local issue."""

    receipt_column = "Vollständige API-Antwort (UTC)"

    def __init__(self, path, now, read_view):
        self.currency, self.path, self._read = "EUR", path, read_view
        self.rows = []
        self.notice = "PPI-Ausgabe nicht bestätigt. Bitte Ansicht aktualisieren."
        try:
            self.start = instant(now)
        except ValueError:
            self.notice = MESSAGES["EU_PPI_TIME"]
            return
        try:
            self._bound = self._issue(self.start)
        except ValueError as exc:
            if len(exc.args) == 1 and isinstance(exc.args[0], str):
                self.notice = MESSAGES.get(exc.args[0], self.notice)
            return
        (period, published, self.received, self.retrieved, self.due, _,
         rates, levels, self.news, first) = self._bound
        self.interval = period, published, self.due
        self.access = self.received.date().isoformat()
        self.status = "Erstwerte sind vorläufig. Revisionen möglich."
        if first:
            self.status = "Manuell geprüfte Erstausgabe. " + self.status
        self.rows = [
            {"Index": label, "Monat": period, "Indexstand": level,
             "Zum Vormonat": mom, "Zum Vorjahr": yoy, "Reihe": code,
             "Abgrenzung": SCOPE, "Stand": self.status, "Einordnung": NOTE,
             "Veröffentlichung (UTC)": _utc(published), "Quelle": "Eurostat · sts_inppd_m",
             "Datensatz": DATASET, "Abrufdatum (UTC)": self.access, "DOI": DOI, "Meldung": self.news,
             "Nutzungsbedingungen": RIGHTS, "Quellenhinweis": CREDIT}
            for (label, code), level, (mom, yoy) in zip(SERIES, levels, rates)
        ]
        self._original = [row.copy() for row in self.rows]

    def _issue(self, now):
        try:
            data = self._read(self.path, now)
            period, generation = data["period"], data["generation"]
            news, first = data["news_url"], data["first"]
            rates, levels = data["rates"], data["levels"]
            try:
                published, received, checked, due = (instant(data[key]) for key in
                    ("published_at", "received_at", "checked_at", "next_due_at"))
                if not published <= received <= checked <= now or checked >= due:
                    raise ValueError
            except ValueError:
                raise ValueError("EU_PPI_TIME") from None
            if now >= due:
                raise ValueError("EU_PPI_OUTDATED")
            local = published.astimezone(ZoneInfo("Europe/Luxembourg"))
            if (not re.fullmatch(r"[0-9]{4}-(0[1-9]|1[0-2])", period)
                    or period.startswith("0000") or period >= local.strftime("%Y-%m")
                    or type(news) is not str or news != local.strftime(NEWS) or type(first) is not bool
                    or type(generation) is not tuple or len(generation) != 2 or not all(generation)
                    or type(levels) is not tuple or len(levels) != 2
                    or type(rates) is not tuple or len(rates) != 2
                    or any(type(pair) is not tuple or len(pair) != 2 for pair in rates)):
                raise ValueError("EU_PPI_INVALID")
            levels = tuple(_number(value, level=True) for value in levels)
            rates = tuple((_number(mom), _number(yoy)) for mom, yoy in rates)
            return period, published, received, checked, due, generation, rates, levels, news, first
        except (KeyError, TypeError, OSError, AttributeError, OverflowError):
            raise ValueError("EU_PPI_INVALID") from None

    def _check(self, now):
        if (not self.rows or self.rows != self._original
                or not self.retrieved <= self.start <= now < self.due
                or (self.received, self.retrieved, self.due) != self._bound[2:5]
                or self._issue(now) != self._bound):
            raise ValueError("EU_PPI_INVALID")

    def timing_note(self):
        return (f"Veröffentlicht am {_local(self.interval[1])} Uhr. "
                f"Vollständige API-Antwort am {_local(self.received)} Uhr. Geprüft am {_local(self.retrieved)} Uhr. "
                f"Gesperrt ab {_local(self.due)} Uhr. Alle Zeiten in Berlin.")


def render_eu_ppi(ui, directory, now):
    from dashboard_ui import render_table
    with ui.expander(TITLE, expanded=False):
        ui.caption(SCOPE + " Gesamte Industrie und Industrie ohne Energie. " + NOTE)
        try:
            from eu_ppi import NAME, read_view
        except ImportError:
            ui.caption("Die Eurostat-Prüfung ist in dieser Version noch nicht verfügbar.")
            return
        view = EuroPpiView(directory / NAME, now, read_view)
        if not view.rows:
            ui.caption(view.notice)
            return
        if not view.visible():
            ui.warning(view.notice)
            return
        ui.markdown(f"[Eurostat · sts_inppd_m]({DATASET}) · Datenabruf am {view.access} (UTC)")
        ui.markdown(f"[DOI]({DOI}) · [Eurostat-Meldung (Englisch)]({view.news}) · [Nutzung]({RIGHTS})")
        ui.caption(view.timing_note())
        ui.caption(view.status + " " + CREDIT)
        render_table(ui, view.rows, title=TITLE, key="fx_table_ppi_eur",
                     display_columns=range(5), ppi_view=view)
