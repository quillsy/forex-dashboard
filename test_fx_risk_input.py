"""Offline regression tests."""

from datetime import date, datetime, timedelta
import io
import stat
import unittest
from zipfile import ZipFile, ZipInfo, ZIP_DEFLATED, ZIP_STORED

from fx_risk.ecb_input import CCY, MAX_ARCHIVE_BYTES, is_publication_day, parse_ecb


_HEADER = "Date,JPY,USD,GBP,CHF,SEK,AUD,CAD,NZD,"
_VALUES = "100,1.08,0.83541,0.99,N/A,1.5,1.42,1.7,"
_EXPECTED = (1.0, 0.83541, 1.5, 1.7, 1.08, 1.42, 0.99, 100.0)
_EARLY_CLOSURES = {
    "1999-12-31", "2000-04-21", "2000-04-24", "2000-05-01", "2000-12-25",
    "2000-12-26", "2001-01-01", "2001-04-13", "2001-04-16", "2001-05-01",
    "2001-12-25", "2001-12-26", "2001-12-31", "2002-01-01", "2002-03-29",
    "2002-04-01", "2002-05-01", "2002-12-25", "2002-12-26",
}
_CUTOFF = date(2026, 12, 31)
_HIST = "eurofxref-hist.csv"
_SHORT = "eurofxref-hist-90d.csv"


def _sample(first, last, closed=()):
    result = [_HEADER]
    while first <= last:
        if first.weekday() < 5 and first.isoformat() not in closed:
            result.append(f"{first},{_VALUES}")
        first += timedelta(days=1)
    return result


def _zip(lines, name=_SHORT, *, stored=False, extra=False, bom=False):
    buf = io.BytesIO()
    with ZipFile(buf, "w", compression=ZIP_STORED if stored else ZIP_DEFLATED) as z:
        if name is not None:
            b = ("\r\n".join(lines) + "\r\n").encode("utf-8-sig" if bom else "utf-8")
            z.writestr(name, b)
        if extra:
            z.writestr("not-needed.csv", b"")
    return buf.getvalue()


def _short(blob):
    return parse_ecb(blob, kind="90d", as_of=_CUTOFF)


class ECBInputTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.early = _sample(date(1999, 1, 4), date(2002, 12, 31), _EARLY_CLOSURES)
        cls.latest = _sample(date(2026, 10, 5), _CUTOFF, {"2026-12-25"})

    def test_calendar(self):
        for day in ("1999-04-02", "1999-04-05", "2002-12-31", "2024-12-31",
                    "2026-12-24", "2026-12-28", "2027-01-04", "2027-03-30"):
            self.assertTrue(is_publication_day(date.fromisoformat(day)), day)
        for day in ("1998-12-31", "1999-01-01", "1999-12-31", "2001-12-31",
                    "2026-04-03", "2026-04-06", "2026-05-01", "2026-12-25",
                    "2026-12-26", "2027-01-01", "2027-01-03", "2027-03-26",
                    "2027-03-29", "2038-04-23", "2038-04-26"):
            self.assertFalse(is_publication_day(date.fromisoformat(day)), day)
        with self.assertRaises(ValueError):
            is_publication_day(datetime(2026, 12, 31))

    def test_historical_and_order(self):
        self.assertEqual(CCY, ("EUR", "GBP", "AUD", "NZD", "USD", "CAD", "CHF", "JPY"))
        rev = [self.early[0], *self.early[:0:-1]]
        rev[1] = rev[1].replace("1.08", "1.09")
        dates, rows = parse_ecb(_zip(rev, _HIST, bom=True), as_of=_CUTOFF)
        self.assertEqual((dates[0], dates[-1]), (date(1999, 1, 4), date(2002, 12, 31)))
        self.assertEqual(tuple(sorted(set(dates))), dates)
        self.assertEqual(rows[0], _EXPECTED)
        self.assertEqual(rows[-1][4], 1.09)
        self.assertEqual(len(dates), len(rows))
        self.assertEqual(len(rows), len(self.early) - 1)

    def test_short_and_csv_dialects(self):
        dates, rows = _short(_zip(self.latest))
        self.assertEqual(dates[-1], _CUTOFF)
        self.assertEqual(rows, (_EXPECTED,) * len(dates))
        both = [line.rstrip(",") for line in self.latest]
        self.assertEqual(_short(_zip(both, _HIST, stored=True)), (dates, rows))
        self.assertEqual(_short(_zip([both[0], *both[:0:-1]], bom=True)), (dates, rows))

    def test_reject_calendar_changes(self):
        prefix, suffix = self.latest[:5], self.latest[7:]
        x, y = self.latest[5:7]
        for pair in ((x,), (x, x), (y, x), (x, y.replace(y[:10], "2026-10-10")),
                     (x, y.replace(y[:10], "2026-12-25")), (x, y.replace(y[:10], "2026-15-05")),
                     (x, y.replace(y[:10], "20261012"))):
            with self.subTest(pair=pair), self.assertRaises(ValueError):
                _short(_zip([*prefix, *pair, *suffix]))
        with self.assertRaises(ValueError):
            parse_ecb(_zip(self.latest), kind="90d", as_of=date(2026, 12, 30))
        with self.assertRaises(ValueError):
            parse_ecb(_zip(self.latest), kind="90d", as_of="2026-12-31")
        with self.assertRaises(ValueError):
            parse_ecb(_zip(self.early[:1] + self.early[2:], _HIST))

    def test_reject_wrong_period(self):
        for rows, name, kind in ((self.latest, _HIST, "hist"), (self.latest, _SHORT, "hist"),
                                 (self.latest, _SHORT, "daily"), (self.early, _HIST, "90d"),
                                 (self.latest[:30], _SHORT, "90d"), ([], _HIST, "hist"),
                                 (self.latest[:1], _SHORT, "90d")):
            with self.subTest(kind=kind, n=len(rows)), self.assertRaises(ValueError):
                parse_ecb(_zip(rows, name), kind=kind)

    def test_reject_bad_headers(self):
        for head in (_HEADER.replace("Date", "date"), _HEADER.replace("NZD", "ZAR"),
                     _HEADER.replace("SEK", "EUR"), _HEADER.replace("SEK", "USD"),
                     _HEADER.replace("SEK", ""), _HEADER.replace("USD", '"USD"'),
                     _HEADER.replace("SEK", "SEK\x00"), _HEADER + "CAD,"):
            with self.subTest(head=head), self.assertRaises(ValueError):
                _short(_zip([head, *self.latest[1:]]))

    def test_reject_invalid_values_and_widths(self):
        for value in ("N/A", "NaN", "inf", "0", "0.00", "-1", "2e3", "7,3", "", " 1",
                      "=1", "1..2", "1.123456789", "1234567", "١", "0." + "1" * 5000):
            with self.subTest(value=value[:15]), self.assertRaises(ValueError):
                _short(_zip([_HEADER, self.latest[1].replace("1.08", value), *self.latest[2:]]))
        for bad in (self.latest[1][:-1], self.latest[1] + "1", self.latest[1] + ",", ""):
            with self.assertRaises(ValueError):
                _short(_zip([_HEADER, bad, *self.latest[2:]]))

    def test_reject_wrong_archive(self):
        sym = ZipInfo(_SHORT)
        sym.external_attr = (stat.S_IFLNK | 0o777) << 16
        b = _zip(self.latest, stored=True)
        for bad in (b"", b"PK\x03\x04" + bytes(33), b[:-5], b"A" + b, b + bytes(MAX_ARCHIVE_BYTES),
                    _zip(self.latest, name="../" + _SHORT), _zip(self.latest, name=sym),
                    _zip(self.latest, name=None), _zip(self.latest, extra=True),
                    _zip(["1" * 6_000_001]), b.replace(b"1.08", b"1.07", 1)):
            with self.subTest(length=len(bad)), self.assertRaises(ValueError):
                _short(bad)
