"""Synthetic fixtures only. No HTTP, real observations or archived release bodies."""
import copy
from datetime import datetime, timedelta, timezone
import json
import unittest
from urllib.parse import parse_qs, urlsplit

from eu_ppi_source import api_url, news_url, normalize, parse_news

UTC = timezone.utc
PERIOD = "2031-02"
PUBLISHED = datetime(2031, 3, 19, 10, tzinfo=UTC)
RECEIVED = PUBLISHED + timedelta(minutes=11)
DUE = datetime(2031, 4, 17, 9, tzinfo=UTC)
STAMP = "2031-03-19T11:10:00+0100"
MONTHS = ["2030-09", "2030-10", "2030-11", "2030-12", "2031-01", "2031-02"]
SECTORS = ["B-E36", "B_C_X_MIG_NRG"]
UNITS = ["I21", "PCH_PRE", "PCH_SM"]
VALUES = [
    [[100.0 + i for i in range(6)], [(i - 5) / 10 for i in range(6)], [i + 2.5 for i in range(6)]],
    [[80.5 + i for i in range(6)], [(i - 8) / 10 for i in range(6)], [i - 1.5 for i in range(6)]],
]
EXPECTED = {"next_due_at": DUE.isoformat(),
            "measures": [["105.0", "0.0", "7.5"], ["85.5", "-0.3", "3.5"]]}


def _row(name, values=None):
    columns = [""] * 6 if values is None else [f"{n:.1f}" for n in values]
    return "<tr><th>" + name + "</th>" + "".join(f"<td>{x}</td>" for x in columns) + "</tr>"


def _table(title, rows):
    months = ("", "Sep-30", "Oct-30", "Nov-30", "Dec-30", "Jan-31", "Feb-31")
    header = "".join(f"<th>{m}</th>" for m in months)
    return (f'<table><tbody><tr><th colspan="7">{title}</th></tr><tr>{header}</tr>'
            + "".join(rows) + "</tbody></table>")


def _article():
    tables = []
    sectors = ("Total industry", "Total industry excluding energy")
    for unit, period in enumerate(("previous month", "same month of previous year"), start=1):
        title = "Industrial producer prices on the domestic market % change compared with " + period
        rows = [_row("Euro area")] + [_row(name, VALUES[j][unit]) for j, name in enumerate(sectors)]
        rows += [_row("EU")] + [_row(name, [91.0] * 6) for name in sectors]
        tables.append(_table(title, rows))
        tables.append(_table(title, [_row("Euro area", VALUES[0][unit]), _row("EU", [92.0] * 6)]))
    for j, name in enumerate(sectors):
        title = "Industrial producer prices indices on the domestic market for "
        tables.append(_table(title + name.lower() + " (base year 2021)",
                             [_row("Euro area", VALUES[j][0]), _row("EU", [93.0] * 6)]))
    return ("""<html lang="en-GB"><head><link rel="canonical"
        href="https://ec.europa.eu/eurostat/web/products-euro-indicators/w/4-19032031-ap"></head>
        <body><div class="estat-page-header">
        <h1 class="ecl-page-header__title">Industrial producer prices in the euro area and EU</h1>
        <span class="ecl-label">February 2031 compared with January 2031</span>
        <ul class="ecl-page-header__meta">
        <li class="ecl-page-header__meta-item">Euro indicators</li>
        <li class="ecl-page-header__meta-item">19 March 2031</li>
        <li class="ecl-page-header__meta-item">Next release: 17 April 2031</li></ul></div>
        <div class="component-euind-content"><section class="highlighted">
        Euro area (EA21) includes test countries.
        Total industry covers NACE rev.2 sections B to D + E36.
        Items sold on the domestic market, excluding imports.
        The figures are not calendar day or seasonally adjusted.</section>"""
            + "".join(tables) + "</div></body></html>").encode()


def _axis(labels):
    return {"category": {"index": {key: i for i, key in enumerate(labels)}, "label": labels}}


def _data(extra=False, reversed_axes=False):
    sector_names = {
        "B-E36": "Industry (except construction, sewerage, waste management and remediation activities)",
        "B_C_X_MIG_NRG": "Mining and quarrying; manufacturing (except MIG energy)"}
    unit_names = {"I21": "Index, 2021=100", "PCH_PRE": "Percentage change on previous period",
                  "PCH_SM": "Percentage change compared to same period in previous year"}
    if reversed_axes:
        sector_names = dict(reversed(sector_names.items()))
        unit_names = dict(reversed(unit_names.items()))
    if extra:
        sector_names["B_C_X_FD_MIG_NRG"] = "Excluded test series"
    dim = {
        "freq": _axis({"M": "Monthly"}),
        "indic_bt": _axis({"PRC_PRR_DOM": "Domestic producer prices"}),
        "nace_r2": _axis(sector_names),
        "s_adj": _axis({"NSA": "Unadjusted data (i.e. neither seasonally adjusted nor calendar adjusted data)"}),
        "unit": _axis(unit_names),
        "geo": _axis({"EA21": "Euro area – 21 countries (from 2026)"}),
        "time": _axis({m: m for m in MONTHS + ["2031-03"]}),
    }
    values, status = {}, {}
    for j, sector in enumerate(sector_names):
        for u, unit in enumerate(unit_names):
            for m in range(6):
                key = str((j * 3 + u) * 7 + m)
                if sector in SECTORS:
                    values[key] = VALUES[SECTORS.index(sector)][UNITS.index(unit)][m]
                else:
                    values[key], status[key] = 90.5, "i"
    return {
        "class": "dataset", "version": "2.0", "source": "ESTAT", "updated": STAMP,
        "label": "Producer prices in industry, domestic market - monthly data",
        "id": list(dim), "size": [1, 1, len(sector_names), 1, 3, 1, 7],
        "dimension": dim, "value": values, "status": status,
        "extension": {
            "id": "STS_INPPD_M", "agencyId": "ESTAT", "lang": "EN",
            "datastructure": {"id": "STS_INPPD_M", "agencyId": "ESTAT"},
            "annotation": [{"type": "SOURCE_INSTITUTIONS", "text": "Eurostat"},
                           {"type": "UPDATE_DATA", "date": STAMP},
                           {"type": "DISSEMINATION_TIMESTAMP_DATA", "date": STAMP}],
            "positions-with-no-data": {"time": [6]},
        },
    }


def _bytes(data):
    return json.dumps(data).encode()


class SourceTests(unittest.TestCase):
    def setUp(self):
        self.news = _article()
        self.api = _data()

    def run_case(self, data=None, *, received=RECEIVED):
        return normalize(self.news, _bytes(self.api if data is None else data),
                         PERIOD, PUBLISHED, received)

    def test_fixed_queries_and_publication_clock(self):
        self.assertEqual(news_url(PUBLISHED),
                         "https://ec.europa.eu/eurostat/en/web/products-euro-indicators/w/4-19032031-ap")
        self.assertTrue(news_url(DUE).endswith("/4-17042031-ap"))
        url = urlsplit(api_url(PERIOD))
        self.assertEqual((url.scheme, url.netloc, url.path),
                         ("https", "ec.europa.eu", "/eurostat/api/dissemination/statistics/1.0/data/sts_inppd_m"))
        self.assertEqual(parse_qs(url.query), dict(lang=["en"], freq=["M"], s_adj=["NSA"], geo=["EA21"],
                         indic_bt=["PRC_PRR_DOM"], nace_r2=SECTORS, unit=UNITS, sinceTimePeriod=["2030-02"]))
        for bad in (None, "2031-2", "2031-13", "2031-02&geo=EU", "2031-02\n"):
            with self.assertRaises(ValueError):
                api_url(bad)
        for bad in (None, PUBLISHED.replace(tzinfo=None), PUBLISHED + timedelta(microseconds=1),
                    DUE + timedelta(hours=1)):
            with self.assertRaises(ValueError):
                news_url(bad)

    def test_distinct_series_real_zero_dst_and_empty_future_period(self):
        news = parse_news(self.news, PERIOD, PUBLISHED)
        self.assertEqual((news.next_due_at, len(news.cells)), (DUE, 36))
        self.assertEqual(self.run_case(), EXPECTED)
        self.assertEqual(self.run_case(_data(reversed_axes=True)), EXPECTED)
        self.assertEqual(self.run_case(received=DUE - timedelta(microseconds=1)), EXPECTED)
        self.assertEqual(self.run_case(received=RECEIVED.astimezone(timezone(timedelta(hours=2)))), EXPECTED)
        del self.api["status"]
        self.assertEqual(self.run_case(), EXPECTED)
        self.api["value"] = [self.api["value"].get(str(k)) for k in range(42)]
        self.assertEqual(self.run_case(), EXPECTED)

    def test_all_36_cells_required_exact_unflagged_even_with_excluded_series(self):
        d = _data(extra=True)
        self.assertEqual(self.run_case(d), EXPECTED)
        keys = [k for k in d["value"] if k not in d["status"]]
        self.assertEqual(len(keys), 36)
        for key in keys:
            with self.subTest(key=key):
                original = d["value"].pop(key)
                with self.assertRaisesRegex(ValueError, "^EU_PPI_API$"):
                    self.run_case(d)
                d["value"][key] = original + 0.001
                with self.assertRaisesRegex(ValueError, "^EU_PPI_MISMATCH$"):
                    self.run_case(d)
                d["value"][key] = original
                d["status"][key] = "i"
                with self.assertRaisesRegex(ValueError, "^EU_PPI_API$"):
                    self.run_case(d)
                del d["status"][key]

    def test_publication_not_guessed_or_repaired_by_other_region(self):
        for old, new in (("4-19032031-ap", "4-19032031-bp"), ("en-GB", "de-DE"),
                         ("Industrial producer prices in the", "Industrial production in the"),
                         ("19 March 2031", "18 March 2031"), ("Next release:", "Update:"),
                         ("17 April 2031", "32 April 2031"), ("17 April 2031", "19 March 2031"),
                         ("17 April 2031", "17 April 2031 and later"),
                         ("February 2031", "March 2031"), ("Jan-31", "Feb-31"),
                         ("EA21", "EA20"), ("B to D + E36", "B to E"),
                         ("are not calendar day", "are calendar day"), ("Euro area", "EU"),
                         ("excluding energy", "excluding energy and food"), ("year 2021", "year 2015"),
                         ("previous month", "previous year"), ("-0.5</td>", ":</td>"),
                         ("-0.5</td>", "-0.4</td>"), ("-0.5</td>", "-0.5i</td>"),
                         ('<td>100.0', '<td colspan="2">100.0')):
            with self.subTest(field=old), self.assertRaisesRegex(ValueError, "^EU_PPI_NEWS$"):
                parse_news(self.news.replace(old.encode(), new.encode(), 1), PERIOD, PUBLISHED)
        for news in (b"", b"\xff", self.news + self.news):
            with self.assertRaisesRegex(ValueError, "^EU_PPI_NEWS$"):
                parse_news(news, PERIOD, PUBLISHED)
        with self.assertRaises(ValueError):
            parse_news(self.news, "2031-03", PUBLISHED)

    def test_clocks_and_revision_timestamp(self):
        for received in (PUBLISHED - timedelta(microseconds=1), PUBLISHED,
                         DUE, DUE + timedelta(seconds=1), RECEIVED.replace(tzinfo=None), None):
            with self.assertRaises(ValueError):
                self.run_case(received=received)
        for timestamp in ("2031-03-19T09:59:59Z", "2031-03-19T10:11:01Z", "",
                          "2031-03-19T10:10:00", "2031-03-19T11:10:00+0060", "2031-03-19T10:10:00-0000"):
            with self.assertRaisesRegex(ValueError, "^EU_PPI_API$"):
                normalize(self.news, _bytes(self.api).replace(STAMP.encode(), timestamp.encode()),
                          PERIOD, PUBLISHED, RECEIVED)
        self.api["updated"] = "2031-03-19T10:10:00Z"
        self.assertEqual(self.run_case(), EXPECTED)
        self.api["updated"] = "2031-03-19T10:09:00Z"
        with self.assertRaises(ValueError):
            self.run_case()

    def test_identity_category_position_and_status(self):
        for path, invalid in (
                (("version",), "1.0"), (("source",), "OTHER"), (("class",), "collection"),
                (("extension", "id"), "STS_INPP_M"), (("extension", "datastructure", "id"), "OTHER"),
                (("extension", "annotation", 0, "text"), "Other"),
                (("extension", "positions-with-no-data", "time"), [0, 6]),
                (("dimension", "geo"), _axis({"EU27_2020": "EU"})),
                (("dimension", "geo", "category", "label", "EA21"), "Euro area – 20 countries"),
                (("dimension", "s_adj"), _axis({"SA": "Seasonally adjusted"})),
                (("dimension", "indic_bt"), _axis({"PRC_PRR": "All markets"})),
                (("dimension", "unit", "category", "label", "I21"), "Index, 2015=100"),
                (("dimension", "nace_r2", "category", "index", "B-E36"), 1),
                (("dimension", "time", "category", "index", PERIOD), 6),
                (("dimension", "time", "category", "index", MONTHS[0]), False),
                (("id", 1), "time"), (("size", 0), True), (("size", -1), 8),
                (("value", "6"), 0), (("value", "41"), 0.1), (("value", "42"), 1),
                (("value", "00"), 0), (("value", "12"), False), (("value", "12"), "0.0"),
                (("value", "12"), None), (("value", "12"), float("nan")),
                (("status", "1"), "p"), (("status", "12"), False), (("status",), [])):
            with self.subTest(field=path), self.assertRaisesRegex(ValueError, "^EU_PPI_API$"):
                d = copy.deepcopy(self.api)
                inside = d
                for item in path[:-1]:
                    inside = inside[item]
                inside[path[-1]] = invalid
                self.run_case(d)

    def test_clashing_release_scope_deadline_and_duplicate_table(self):
        duplicate = b"<table>" + self.news.split(b"<table>", 1)[1].split(b"</table>", 1)[0] + b"</table>"
        for marker, extra in (
                (b"</ul>", b"<li>Next release: 1 April 2031</li>"),
                (b"</section>", b"Euro area (EA20) includes other test countries."),
                (b"</section>", b"Total industry covers NACE rev.2 sections B to E."),
                (b"</section>", b"The figures are seasonally adjusted."),
                (b"<tr><th>Total industry</th>", _row("Other region").encode()),
                (b"<tr><th>Total industry</th>", _row("Total industry").encode()),
                (b"</body>", duplicate)):
            with self.subTest(field=extra[:25]), self.assertRaisesRegex(ValueError, "^EU_PPI_NEWS$"):
                parse_news(self.news.replace(marker, extra + marker, 1), PERIOD, PUBLISHED)

    def test_completed_metadata_not_future_planned_and_overall_range_not_observations(self):
        annotations = self.api["extension"]["annotation"]
        later = "2031-04-21T11:00:00+0200"
        annotations += [{"type": "DISSEMINATION_TIMESTAMP_PLANNED", "date": later},
                        {"type": "OBS_PERIOD_OVERALL_LATEST", "title": "2031-03"},
                        {"type": "OBS_PERIOD_OVERALL_OLDEST", "title": "2021-01"}]
        self.assertEqual(self.run_case(), EXPECTED)
        for key in ("CREATED", "DISSEMINATION_TIMESTAMP_GLOBAL", "UPDATE_STRUCTURE"):
            with self.subTest(field=key), self.assertRaisesRegex(ValueError, "^EU_PPI_API$"):
                annotations.append({"type": key, "date": later})
                self.run_case()
            annotations.pop()
        annotations.append({"type": "OBS_PERIOD_OVERALL_LATEST", "title": PERIOD})
        with self.assertRaises(ValueError):
            self.run_case()
        annotations.pop()
        for i, bad in ((-2, "2031-01"), (-1, "2030-10"), (-2, "2031-13")):
            before = annotations[i]["title"]
            annotations[i]["title"] = bad
            with self.assertRaises(ValueError):
                self.run_case()
            annotations[i]["title"] = before

    def test_preserve_negative_rates_and_allow_only_genuine_zero(self):
        self.api["value"]["12"] = -0.0
        self.assertEqual(self.run_case(), EXPECTED)
        for value in (0.00001, -0.00001):
            self.api["value"]["12"] = value
            with self.assertRaisesRegex(ValueError, "^EU_PPI_MISMATCH$"):
                self.run_case()
        self.api["value"]["12"] = 0
        self.assertEqual(self.run_case(), EXPECTED)
        self.news = self.news.replace(b"-0.3</td>", "−0.3</td>".encode())
        self.assertEqual(self.run_case(), EXPECTED)
        self.api["value"]["33"] = 0.3
        with self.assertRaisesRegex(ValueError, "^EU_PPI_MISMATCH$"):
            self.run_case()
        self.api["value"]["33"] = -0.3
        for bad in (b"0.3i", b"-0,3", b"(-0.3)", b"-0.30", b"&mdash;", b""):
            with self.subTest(field=bad), self.assertRaisesRegex(ValueError, "^EU_PPI_NEWS$"):
                parse_news(self.news.replace("−0.3</td>".encode(), bad + b"</td>", 1), PERIOD, PUBLISHED)

    def test_invalid_or_duplicate_json_never_leaks_contents(self):
        encoded = _bytes(self.api)
        duplicate = encoded.replace(b'"value": {', b'"value": {"0": 100.0, ', 1)
        for raw in (b"", b"\xff", b"untrusted test input", b"[]" * 450_000, duplicate):
            with self.assertRaisesRegex(ValueError, "^EU_PPI_API$"):
                normalize(self.news, raw, PERIOD, PUBLISHED, RECEIVED)


if __name__ == "__main__":
    unittest.main()
