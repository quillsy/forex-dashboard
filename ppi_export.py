"""Bind each producer-price table and its file to one scheduled release."""
import json
import math
from datetime import timezone

from research_clock import instant, stamp

TABLES = {"fx_table_us_ppi": "USD", "fx_table_ppi_gbp": "GBP", "fx_table_ppi_chf": "CHF"}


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


def _file_version(info):
    import stat
    if not stat.S_ISREG(info.st_mode) or not 0 < info.st_size <= 8192:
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
        self.rows = rows_for(currency, snapshot, self.start)
        if not self.rows:
            self.notice = f"Gesamt- und Kernrate für {period} sind nicht gemeinsam bestätigt."
            return
        self._original = [row.copy() for row in self.rows]
        self.notice = "PPI-Stand oder Prüfzeit hat sich geändert. Bitte Ansicht aktualisieren."

    def _check(self, now):
        from ppi_international import rows_for, window
        if (not self.rows or self.rows != self._original
                or not self.retrieved <= self.start <= now < self.due):
            raise ValueError
        snapshot, version = _issue(self.path)
        if (version is None or version != self.generation or window(self.currency, now) != self.interval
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
                  "Erster Empfang (UTC)": "", "Auswertung (UTC)": _utc(self.start),
                  "Stand geprüft (UTC)": _utc(now), "Gesperrt ab (UTC)": _utc(self.due)}
        if self.currency == "USD":
            fields.update({"Quelle": "U.S. Bureau of Labor Statistics · Eigene Berechnung aus Indexständen",
                           "Hinweis": "BLS.gov cannot vouch for the data or analyses derived from these "
                                      "data after the data have been retrieved from BLS.gov."})
        return table_csv([dict(row, **fields) for row in self._original])

    def matches(self, key, data):
        import pandas as pd
        if TABLES.get(key) != self.currency or len(self.rows) != 2:
            return False
        frame = data if isinstance(data, pd.DataFrame) else pd.DataFrame(data)
        return frame.equals(pd.DataFrame(self._original))
