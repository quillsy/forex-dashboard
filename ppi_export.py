"""Bind each producer-price table and its file to one scheduled release."""
import json
import math
from datetime import timedelta, timezone

from research_clock import instant, stamp

# Only these three panels share the headline/core receipt parser.
TABLES = {"fx_table_us_ppi": "USD", "fx_table_ppi_gbp": "GBP", "fx_table_ppi_chf": "CHF"}

EXPORT_TABLES = {**TABLES, "fx_table_ppi_cad": "CAD", "fx_table_ppi_eur": "EUR"}

ATTEMPTS = "ppi_attempts.json"
RELEASE_WAIT = timedelta(minutes=15)
ATTEMPT_LIMIT = timedelta(minutes=15)
REPLIES = {"USD": 2, "GBP": 2, "CHF": 3}


def receipt_time(currency, snapshot, interval, path=None):
    """First complete local receipt, never inferred from legacy check times."""
    if "receipt" not in snapshot:
        return None
    proof = snapshot["receipt"]
    if (not isinstance(proof, dict)
            or set(proof) != {"currency", "period", "reserved_at", "responses_at", "checked_at"}
            or proof["currency"] != currency or proof["period"] != interval[0]
            or proof["period"] != snapshot["period"] or proof["checked_at"] != snapshot["retrieved_at"]
            or not isinstance(proof["responses_at"], list)
            or len(proof["responses_at"]) != REPLIES[currency]):
        raise ValueError("PPI_RECEIPT_INVALID")
    reserved = stamp(proof["reserved_at"])
    checked = stamp(proof["checked_at"])
    replies = [stamp(value) for value in proof["responses_at"]]
    if (not instant(interval[1]) + RELEASE_WAIT <= reserved <= replies[0] <= replies[-1] <= checked
            or replies != sorted(replies) or checked >= min(reserved + ATTEMPT_LIMIT, instant(interval[2]))):
        raise ValueError("PPI_RECEIPT_INVALID")
    if path is not None:
        ledger, _ = _issue(path.with_name(ATTEMPTS))
        attempt = ledger.get(currency) if isinstance(ledger, dict) else None
        if (not isinstance(attempt, dict) or set(attempt) != {"period", "started_at"}
                or attempt["period"] != proof["period"] or stamp(attempt["started_at"]) != reserved):
            raise ValueError("PPI_RECEIPT_UNCONFIRMED")
    return replies[-1]


def parse_ppi_json(raw):
    """Reject conflicting fields before interpreting a response or snapshot."""
    def unique(items):
        fields = dict(items)
        if len(fields) != len(items):
            raise ValueError("PPI_DUPLICATE_FIELD")
        return fields

    def invalid_number(_):
        raise ValueError("PPI_INVALID_NUMBER")

    def finite_number(field):
        value = float(field)
        # A nonzero significand can silently underflow to a publishable 0.0.
        # Ignore exponent digits so a written zero such as 0.0e-500 stays valid.
        if not math.isfinite(value) or (value == 0 and field.lower().partition("e")[0].strip("-0.")):
            invalid_number(field)
        return value

    return json.loads(raw, object_pairs_hook=unique, parse_constant=invalid_number, parse_float=finite_number)


def _file_version(info, *, limit=8192):
    import stat
    if not stat.S_ISREG(info.st_mode) or not 0 < info.st_size <= limit:
        raise ValueError("PPI_FILE_INVALID")
    return (info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns)


def _issue(path):
    """Read one bounded, stable local generation. Keep its identity off the wire."""
    import hashlib
    import os

    try:
        initial = _file_version(path.lstat())
        flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
        with os.fdopen(os.open(path, flags), "rb") as stream:
            if _file_version(os.fstat(stream.fileno())) != initial:
                return None, None
            raw = stream.read(8193)
            if len(raw) != initial[2] or _file_version(os.fstat(stream.fileno())) != initial:
                return None, None
        snapshot = parse_ppi_json(raw.decode("utf-8"))
        if _file_version(path.lstat()) != initial:
            return None, None
        return snapshot, (initial, hashlib.sha256(raw).digest())
    except (OSError, ValueError, RecursionError, OverflowError):
        return None, None


def _utc(value):
    return value.astimezone(timezone.utc).isoformat(timespec="microseconds")


class View:
    """Snapshot checks are local and never trigger a provider request."""

    receipt_column = "Erster Empfang (UTC)"

    def __init__(self, currency, path, now):
        from ppi_international import rows_for, window
        self.currency, self.path = currency, path
        self.interval = None
        self.rows = []
        try:
            self.start = instant(now)
        except ValueError:
            self.notice = "Prüfzeit ungültig. Erzeugerpreise sind gesperrt."
            return
        self.interval = window(currency, self.start)
        if not self.interval:
            self.notice = "Für diesen Zeitpunkt fehlt ein bestätigter Veröffentlichungskalender."
            return
        self.due = instant(self.interval[2])
        snapshot, self.generation = _issue(path)
        period = self.interval[0]
        if not isinstance(snapshot, dict):
            self.notice = f"Für {period} fehlt eine lesbare, eindeutige PPI-Datei."
            return
        if snapshot.get("period") != period:
            self.notice = f"Der gespeicherte Berichtsmonat passt nicht zur fälligen Ausgabe für {period}."
            return
        try:
            self.retrieved = stamp(snapshot.get("retrieved_at"))
            if not self.interval[1] <= self.retrieved <= self.start:
                raise ValueError
        except ValueError:
            self.notice = f"Die Prüfzeit der PPI-Ausgabe für {period} ist nicht bestätigt."
            return
        try:
            self.received = receipt_time(currency, snapshot, self.interval, path)
        except (ValueError, KeyError, TypeError, OverflowError):
            self.notice = f"Der Empfang der PPI-Ausgabe für {period} passt nicht zur monatlichen Reservierung."
            return
        self.rows = rows_for(currency, snapshot, self.start)
        if not self.rows:
            self.notice = f"Gesamt- und Kernrate für {period} sind nicht gemeinsam bestätigt."
            return
        self._original = [row.copy() for row in self.rows]
        self.notice = "PPI-Stand oder Prüfzeit hat sich geändert. Bitte Ansicht aktualisieren."

    def schedule_text(self):
        from zoneinfo import ZoneInfo
        zone = ZoneInfo("Europe/Berlin")
        period, start, _ = self.interval
        planned = self.due if self.rows else instant(start)
        date = planned.astimezone(zone)
        earliest = (planned + RELEASE_WAIT).astimezone(zone)
        label = "Nächste geplante Veröffentlichung" if self.rows else f"Geplante Veröffentlichung für {period}"
        return (f"{label} am {date:%d.%m.%Y um %H:%M} Uhr (Berlin). "
                f"Frühester Abruf am {earliest:%d.%m.%Y um %H:%M} Uhr (Berlin), 15 Minuten nach dem Termin. "
                "Der Sammler kann später starten. Ab der einmaligen Reservierung bleiben 15 Minuten "
                "für Abruf und Prüfung beider Reihen.")

    def timing_note(self):
        if self.received is None:
            return ("Die gespeicherte Prüfzeit kann den Beginn der Abfrage bezeichnen. "
                    "Der erste Empfang ist nicht belegt.")
        from zoneinfo import ZoneInfo
        local = self.received.astimezone(ZoneInfo("Europe/Berlin"))
        return (f"Alle benötigten Antworten lagen dem Sammler erstmals am {local:%d.%m.%Y um %H:%M:%S} Uhr "
                "(Berlin) vor. Die Prüfzeit bezeichnet den Abschluss der Datenprüfung.")

    def _check(self, now):
        from ppi_international import rows_for, window
        if (not self.rows or self.rows != self._original
                or not self.retrieved <= self.start <= now < self.due):
            raise ValueError
        snapshot, version = _issue(self.path)
        if (version is None or version != self.generation or window(self.currency, now) != self.interval
                or stamp(snapshot["retrieved_at"]) != self.retrieved
                or receipt_time(self.currency, snapshot, self.interval, self.path) != self.received
                or rows_for(self.currency, snapshot, now) != self._original):
            raise ValueError

    def visible(self):
        """A release can expire or be replaced while the page is being built."""
        from live_data import now_utc
        try:
            before = instant(now_utc())
            self._check(before)
            return before <= instant(now_utc()) < self.due
        except (ValueError, TypeError, AttributeError, OverflowError, OSError):
            return False

    def guard(self, now):
        from fx_csv_transfer import expires_at
        self._check(instant(now))
        expires_at(self.due)

    def build(self):
        from dashboard_ui import table_csv
        from live_data import now_utc
        now = instant(now_utc())
        self.guard(now)
        fields = {"Prüfzeit im Datensatz (UTC)": _utc(self.retrieved),
                  self.receipt_column: _utc(self.received) if self.received is not None else "",
                  "Auswertung (UTC)": _utc(self.start),
                  "Stand geprüft (UTC)": _utc(now), "Gesperrt ab (UTC)": _utc(self.due)}
        if self.currency == "USD":
            fields.update({"Quelle": "U.S. Bureau of Labor Statistics · Eigene Berechnung aus Indexständen",
                           "Hinweis": "BLS.gov cannot vouch for the data or analyses derived from these "
                                      "data after the data have been retrieved from BLS.gov."})
        return table_csv([dict(row, **fields) for row in self._original])

    def matches(self, key, data):
        import pandas as pd
        if EXPORT_TABLES.get(key) != self.currency or len(self.rows) != 2:
            return False
        frame = data if isinstance(data, pd.DataFrame) else pd.DataFrame(data)
        return frame.equals(pd.DataFrame(self._original))
