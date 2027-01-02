"""Parse ECB eurofxref-hist ZIP bytes in memory, without fetching or writing data.

Rows returned are units per EUR, in CCY order, on common ECB reference dates.
A valid history can still be stale. Compare dates[-1] with the expected release
in the caller. Never splice a short update into a history without checking
the overlap and all intervening reference dates.
"""

from datetime import date, datetime, timedelta, timezone
from functools import lru_cache
import io
import re
import stat
from zipfile import BadZipFile, ZIP_DEFLATED, ZIP_STORED, ZipFile
from zlib import error as ZlibError


CCY = ("EUR", "GBP", "AUD", "NZD", "USD", "CAD", "CHF", "JPY")
MAX_ARCHIVE_BYTES = 2_000_000
_MAX_CSV_BYTES = 6_000_000
_FIRST = date(1999, 1, 4)
_DAY = timedelta(days=1)
_CURRENCY = re.compile(r"[A-Z]{3}")
_QUOTE = re.compile(r"[0-9]{1,6}(?:\.[0-9]{1,8})?")


@lru_cache(maxsize=128)
def _closures(year: int) -> frozenset[date]:
    # The first euro year predates the subsequent common TARGET holidays.
    if year == 1999:
        return frozenset((date(1999, 1, 1), date(1999, 12, 31)))
    # Gregorian computus (Meeus/Jones/Butcher).
    a = year % 19
    b, c = divmod(year, 100)
    d, e = divmod(b, 4)
    f = (b + 8) // 25
    g = (b - f + 1) // 3
    h = (19 * a + b - d - g + 15) % 30
    i, k = divmod(c, 4)
    ell = (32 + 2 * e + 2 * i - h - k) % 7
    m = (a + 11 * h + 22 * ell) // 451
    month, offset = divmod(h + ell - 7 * m + 114, 31)
    easter = date(year, month, offset + 1)
    days = {date(year, 1, 1), easter - 2 * _DAY, easter + _DAY,
            date(year, 5, 1), date(year, 12, 25), date(year, 12, 26)}
    if year == 2001:
        days.add(date(2001, 12, 31))
    return frozenset(days)


def is_publication_day(day: date) -> bool:
    """Expected euro reference day. Does not assert publication or its time."""
    if type(day) is not date:
        raise ValueError("Referenztag ohne Uhrzeit erforderlich")
    return day >= _FIRST and day.weekday() < 5 and day not in _closures(day.year)


def _csv(blob: bytes, kind: str) -> str:
    if (type(blob) is not bytes or not 22 <= len(blob) <= MAX_ARCHIVE_BYTES
            or not blob.startswith(b"PK\x03\x04")):
        raise ValueError("Ungültiges EZB-Archiv")
    if kind == "hist":
        names = ("eurofxref-hist.csv",)
    elif kind == "90d":
        names = ("eurofxref-hist-90d.csv", "eurofxref-hist.csv")
    else:
        raise ValueError("Unbekannter EZB-Archivtyp")
    try:
        with ZipFile(io.BytesIO(blob)) as archive:
            members = archive.infolist()
            if len(members) != 1:
                raise ValueError("Genau eine EZB-Datei erwartet")
            item = members[0]
            if (item.orig_filename not in names or item.header_offset != 0
                    or item.compress_type not in (ZIP_STORED, ZIP_DEFLATED)
                    or item.flag_bits & 1 or not 0 < item.file_size <= _MAX_CSV_BYTES
                    or stat.S_IFMT(item.external_attr >> 16) not in (0, stat.S_IFREG)):
                raise ValueError("Unerwarteter EZB-Archiveintrag")
            # Reading through EOF validates the ZIP CRC. Never extract paths.
            with archive.open(item) as source:
                raw = source.read(_MAX_CSV_BYTES + 1)
            if len(raw) != item.file_size:
                raise ValueError("Unvollständige EZB-Datei")
            return raw.decode("utf-8-sig")
    except (BadZipFile, EOFError, OSError, RuntimeError, ZlibError, UnicodeError) as exc:
        raise ValueError("EZB-Archiv nicht lesbar") from exc


def parse_ecb(blob: bytes, *, kind: str = "hist", as_of: date | None = None
              ) -> tuple[tuple[date, ...], tuple[tuple[float, ...], ...]]:
    """Accept a full history or a separate short window, never fill missing days."""
    if as_of is None:
        as_of = datetime.now(timezone.utc).date()
    if type(as_of) is not date:
        raise ValueError("Stichtag ohne Uhrzeit erforderlich")
    text = _csv(blob, kind)
    # This particular CSV dialect is unquoted and often ends with a comma.
    if not text.isascii() or any(ch in text for ch in ('"', "\x00", "\v", "\f")):
        raise ValueError("Unerwartetes EZB-Tabellenformat")
    stream = io.StringIO(text, newline=None)
    header = stream.readline(4097).rstrip("\n").split(",")
    currencies = header[1:-1] if header[-1] == "" else header[1:]
    if (header[0] != "Date" or len(header) > 128 or len(set(header)) != len(header)
            or not all(_CURRENCY.fullmatch(c) for c in currencies)
            or "EUR" in currencies or not set(CCY[1:]).issubset(currencies)):
        raise ValueError("EZB-Spalten fehlen oder sind mehrdeutig")
    indexes = tuple(header.index(ccy) for ccy in CCY[1:])
    dates, rows = [], []
    for line in stream:
        if len(line) > 4096 or len(rows) >= 20_000:
            raise ValueError("Unerwartete Größe der EZB-Tabelle")
        fields = line.rstrip("\n").split(",")
        if len(fields) != len(header) or (not header[-1] and fields[-1]):
            raise ValueError("Unvollständige EZB-Zeile")
        try:
            day = date.fromisoformat(fields[0])
        except ValueError:
            raise ValueError("Ungültiges EZB-Datum") from None
        if fields[0] != day.isoformat() or day > as_of or not is_publication_day(day):
            raise ValueError("Unerwarteter EZB-Referenztag")
        values = [fields[i] for i in indexes]
        if not all(_QUOTE.fullmatch(v) for v in values):
            raise ValueError("Gemeinsamer EZB-Kurs fehlt oder ist ungültig")
        row = (1.0, *map(float, values))
        if min(row) <= 0:
            raise ValueError("Nicht positiver EZB-Kurs")
        dates.append(day)
        rows.append(row)
    if len(dates) < 2:
        raise ValueError("EZB-Tabelle zu kurz")
    if dates[0] > dates[-1]:
        dates.reverse()
        rows.reverse()
    if kind == "hist" and (dates[0] != _FIRST or len(dates) < 1001):
        raise ValueError("Keine vollständige EZB-Historie")
    if kind == "90d" and not 54 <= len(dates) <= 91:
        raise ValueError("Unerwartetes EZB-Kurzfenster")
    for prev, day in zip(dates, dates[1:]):
        if day <= prev:
            raise ValueError("Doppelte oder unsortierte EZB-Tage")
        expected = prev + _DAY
        while expected < day and not is_publication_day(expected):
            expected += _DAY
        if day != expected:
            raise ValueError("Lücke im EZB-Referenzkalender")
    return tuple(dates), tuple(rows)
