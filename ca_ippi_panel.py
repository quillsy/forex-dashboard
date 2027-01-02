"""Display only the two verified IPPI changes. No collection or score logic."""
from decimal import Decimal, InvalidOperation
import re
from zoneinfo import ZoneInfo

from ppi_export import View, _utc, RELEASE_WAIT
from research_clock import instant

TITLE = "Kanada · Industriepreise (IPPI)"
DOI = "https://doi.org/10.25318/1810026501-eng"
LICENCE = "https://www.statcan.gc.ca/en/terms-conditions/open-licence"
NOTE = ("Der Ausschlussindex ist kein offizieller Core-PPI. "
        "Beide Reihen haben 0 % Gewicht im Score.")
MESSAGES = {
    "IPPI_MISSING": "Für Kanada liegt noch keine belegte IPPI-Ausgabe vor.",
    "IPPI_OUTDATED": "Die gespeicherte IPPI-Ausgabe ist überholt. Die neue Ausgabe ist noch nicht bestätigt.",
    "IPPI_UNSCHEDULED": "Für diesen Zeitpunkt fehlt ein bestätigter IPPI-Veröffentlichungskalender.",
    "IPPI_TIME": "Die IPPI-Prüfzeit ist ungültig. Es werden keine Werte angezeigt.",
    "IPPI_INVALID": "Die IPPI-Belege sind unvollständig oder widersprüchlich.",
}


def _change(value):
    if (not isinstance(value, Decimal) or not value.is_finite()
            or value != value.quantize(Decimal("0.1"))):
        raise ValueError("IPPI_INVALID")
    return f"{value:+.1f} %".replace(".", ",") if value else "0,0 %"


def _local(value):
    return value.astimezone(ZoneInfo("Europe/Berlin")).strftime("%d.%m.%Y um %H:%M:%S")


class IppiView(View):
    """Reuse the guarded table and transfer with a separate StatCan reader."""

    receipt_column = "Vollständige API-Antwort (UTC)"

    def __init__(self, path, now, read_view):
        self.currency, self.path, self._read = "CAD", path, read_view
        self.rows = []
        self.notice = "IPPI-Ausgabe nicht bestätigt. Bitte Ansicht aktualisieren."
        try:
            self.start = instant(now)
        except ValueError:
            self.notice = MESSAGES["IPPI_TIME"]
            return
        try:
            self._bound = self._issue(self.start)
        except ValueError as exc:
            if len(exc.args) == 1 and isinstance(exc.args[0], str):
                self.notice = MESSAGES.get(exc.args[0], self.notice)
            return
        period, published, self.received, self.retrieved, self.due, _, rates = self._bound
        self.interval = period, published, self.due
        self.credit = ("Adapted from Statistics Canada, Industrial product price index, by major "
                       f"product group, monthly, {period}. This does not constitute an endorsement "
                       "by Statistics Canada of this product.")
        titles = ("Industriepreise insgesamt", "Ohne Energie und Mineralölprodukte")
        status = "Revisionen möglich"
        if period == "2026-11":
            status = "Vorläufig · Vormonat revidiert · " + status
        self.rows = [
            {"Index": title, "Monat": period, "Zum Vormonat": mom, "Zum Vorjahr": yoy,
             "Stand": status, "Veröffentlichung (UTC)": _utc(published),
             "Quelle": "Statistics Canada · Tabelle 18-10-0265-01", "Publikation": DOI,
             "Lizenz": LICENCE, "Quellenhinweis": self.credit, "Einordnung": NOTE}
            for title, (mom, yoy) in zip(titles, rates)
        ]
        self._original = [row.copy() for row in self.rows]

    def _issue(self, now):
        try:
            data = self._read(self.path, now)
            period = data["period"]
            published, received, checked, due = (instant(data[name]) for name in
                ("published_at", "received_at", "checked_at", "next_due_at"))
            if (not re.fullmatch(r"[0-9]{4}-(0[1-9]|1[0-2])", period)
                    or not published <= received <= checked <= now < due
                    or data["generation"] is None or len(data["rates"]) != 2):
                raise ValueError("IPPI_INVALID")
            rates = tuple((_change(mom), _change(yoy)) for mom, yoy in data["rates"])
            return period, published, received, checked, due, data["generation"], rates
        except (KeyError, TypeError, OSError, AttributeError, OverflowError, InvalidOperation):
            raise ValueError("IPPI_INVALID") from None

    def _check(self, now):
        if (not self.rows or self.rows != self._original
                or not self.retrieved <= self.start <= now < self.due
                or self._issue(now) != self._bound):
            raise ValueError("IPPI_INVALID")

    def timing_note(self):
        return (f"Veröffentlicht am {_local(self.interval[1])} Uhr. "
                f"Vollständige API-Antwort am {_local(self.received)} Uhr. "
                f"Geprüft am {_local(self.retrieved)} Uhr. Alle Zeiten in Berlin.")

    def schedule_text(self):
        note = f"Dieser Stand ist ab {_local(self.due)} Uhr (Berlin) gesperrt."
        from ca_ippi import window
        if window(self.due) is None:
            return note + " Für den Folgeabruf fehlt noch ein bestätigter Kalender."
        return note + f" Frühester Abruf der Folgeausgabe am {_local(self.due + RELEASE_WAIT)} Uhr (Berlin)."


def render_ca_ippi(ui, directory, now):
    from dashboard_ui import render_table
    with ui.expander(TITLE, expanded=False):
        ui.caption("Gesamtindex und Index ohne Energie und Mineralölprodukte. " + NOTE)
        ui.markdown(f"[Statistics Canada · Tabelle 18-10-0265-01]({DOI}) · [Open Licence]({LICENCE})")
        try:
            from ca_ippi import NAME, read_view
        except ImportError:
            ui.caption("Die IPPI-Prüfung ist in dieser Version noch nicht verfügbar.")
            return
        view = IppiView(directory / NAME, now, read_view)
        if not view.rows:
            ui.caption(view.notice)
            return
        if not view.visible():
            ui.warning(view.notice)
            return
        if view.interval[0] == "2026-11":
            ui.markdown("Manuelle Erstprüfung · [Vorläufige Novemberwerte und revidierter Oktober]"
                        "(https://www150.statcan.gc.ca/n1/daily-quotidien/261217/t001b-eng.htm)")
        ui.caption(view.timing_note())
        ui.caption(view.schedule_text())
        ui.caption(view.credit)
        render_table(ui, view.rows, title=TITLE, key="fx_table_ppi_cad",
                     display_columns=range(5), ppi_view=view)
