"""Offline reconciliation of Eurostat domestic industrial producer prices.

The caller supplies bytes from the two fixed Eurostat endpoints and a proven
publication clock. No API value, sector, month or release date is inferred.
"""
from __future__ import annotations

import json
import re
from datetime import datetime, timezone
from decimal import Decimal
from math import prod
from typing import NamedTuple
from urllib.parse import urlencode
from zoneinfo import ZoneInfo

from bs4 import BeautifulSoup


_LOCAL = ZoneInfo("Europe/Luxembourg")
_UTC = timezone.utc
_HOST = "https://ec.europa.eu/eurostat"
_API = _HOST + "/api/dissemination/statistics/1.0/data/sts_inppd_m"
_MONTHS = ("January", "February", "March", "April", "May", "June", "July",
           "August", "September", "October", "November", "December")
_SECTORS = ("B-E36", "B_C_X_MIG_NRG")
_IGNORED = "B_C_X_FD_MIG_NRG"
_UNITS = ("I21", "PCH_PRE", "PCH_SM")
_FIXED = {"freq": "M", "indic_bt": "PRC_PRR_DOM", "s_adj": "NSA", "geo": "EA21"}
_AXES = ("freq", "indic_bt", "nace_r2", "s_adj", "unit", "geo", "time")
_LABELS = {
    "M": "Monthly",
    "PRC_PRR_DOM": "Domestic producer prices",
    "B-E36": "Industry (except construction, sewerage, waste management and remediation activities)",
    "B_C_X_MIG_NRG": "Mining and quarrying; manufacturing (except MIG energy)",
    "NSA": "Unadjusted data (i.e. neither seasonally adjusted nor calendar adjusted data)",
    "I21": "Index, 2021=100",
    "PCH_PRE": "Percentage change on previous period",
    "PCH_SM": "Percentage change compared to same period in previous year",
    "EA21": "Euro area – 21 countries (from 2026)",
}
_RATE_TITLE = "Industrial producer prices on the domestic market % change compared with "
_INDEX_TITLE = "Industrial producer prices indices on the domestic market for "
_SECTOR_ROWS = ("Total industry", "Total industry excluding energy")


class News(NamedTuple):
    next_due_at: datetime
    # In order of NACE, unit, then ascending month, independent of JSON-stat offsets.
    cells: tuple[Decimal, ...]


def _require(ok):
    if not ok:
        raise ValueError("EU_PPI_INVALID")


def _moment(value):
    _require(isinstance(value, datetime) and value.utcoffset() is not None)
    return value.astimezone(_UTC)


def _publication(value):
    local = _moment(value).astimezone(_LOCAL)
    _require((local.hour, local.minute, local.second, local.microsecond) == (11, 0, 0, 0))
    return local


def _shift(period, delta):
    _require(isinstance(period, str) and re.fullmatch(r"[0-9]{4}-(0[1-9]|1[0-2])", period))
    year, month = divmod(int(period[:4]) * 12 + int(period[5:]) - 1 + delta, 12)
    _require(1 <= year <= 9999)
    return f"{year:04d}-{month + 1:02d}"


def _months(period):
    return tuple(_shift(period, i) for i in range(-5, 1))


def api_url(period: str) -> str:
    query = dict(lang="en", **_FIXED, nace_r2=_SECTORS, unit=_UNITS,
                 sinceTimePeriod=_shift(period, -12))
    return _API + "?" + urlencode(query, doseq=True)


def news_url(published: datetime) -> str:
    day = _publication(published)
    return _HOST + f"/en/web/products-euro-indicators/w/4-{day:%d%m%Y}-ap"


def _one(items):
    item, = items
    return item


def _text(node):
    return " ".join(node.get_text(" ", strip=True).split())


def _release_date(text):
    day, month, year = text.split(" ")
    _require(re.fullmatch(r"[1-9][0-9]?", day) and re.fullmatch(r"[0-9]{4}", year))
    # Eurostat issues euro indicators at 11:00 CET/CEST.
    return datetime(int(year), _MONTHS.index(month) + 1, int(day), 11,
                    tzinfo=_LOCAL).astimezone(_UTC)


def _header(page, months, published):
    canonical = news_url(published).replace("/en/web/", "/web/")
    _require(_one(page.find_all("html")).get("lang") == "en-GB")
    _require(_one(page.select('link[rel="canonical"]')).get("href") == canonical)
    header = _one(page.select("div.estat-page-header"))
    title = _text(_one(header.select("h1.ecl-page-header__title")))
    _require(title.startswith("Industrial producer prices ") and "euro area" in title)
    label = _text(_one(header.select("span.ecl-label")))
    pair = [f"{_MONTHS[int(p[5:]) - 1]} {p[:4]}" for p in months[-2:][::-1]]
    _require(label == " compared with ".join(pair))
    meta = _one(header.select("ul.ecl-page-header__meta"))
    _require(_text(header).count("Next release:") == 1 and len(meta.find_all("li")) == 3)
    kind, issued, due = [_text(x) for x in meta.select("li.ecl-page-header__meta-item")]
    _require(kind == "Euro indicators" and _release_date(issued) == _moment(published))
    _require(months[-1] < _publication(published).strftime("%Y-%m"))
    _require(due.startswith("Next release: "))
    next_due = _release_date(due.removeprefix("Next release: "))
    _require(next_due > _moment(published))
    return next_due


def _cells(row, shape):
    cells = row.find_all(["th", "td"], recursive=False)
    _require([c.name for c in cells] == list(shape))
    for c in cells:
        _require(c.get("rowspan", "1") == "1" and c.get("colspan", "1") == "1")
    return [_text(c) for c in cells]


def _values(row, heading, *, index=False):
    name, *texts = _cells(row, ["th"] + ["td"] * 6)
    _require(name == heading)
    values = []
    for text in texts:
        _require(re.fullmatch(r"[-−]?[0-9]+\.[0-9]", text))
        value = Decimal(text.replace("−", "-"))
        _require(value > 0 if index else value >= -100)
        values.append(value if value else Decimal("0.0"))
    return tuple(values)


def _table(table, title, labels):
    rows = _one(table.find_all("tbody", recursive=False)).find_all("tr", recursive=False)
    heading = _one(rows[0].find_all(["th", "td"], recursive=False))
    _require(heading.name == "th" and _text(heading) == title
             and heading.get("colspan") == "7" and heading.get("rowspan", "1") == "1")
    _require(_cells(rows[1], ["th"] * 7) == ["", *labels])
    names = [_text(r.find(["th", "td"], recursive=False)) for r in rows[2:]]
    _require(names[0] == "Euro area" and names.count("Euro area") == names.count("EU") == 1)
    return rows[2:], names.index("EU")


def _news_cells(content, months):
    notes = _text(_one(content.select("section.highlighted")))
    for phrase in ("Euro area (EA21) includes ", "Total industry covers NACE rev.2 sections B to D + E36.",
                   "sold on the domestic market, excluding imports.",
                   "The figures are not calendar day or seasonally adjusted."):
        _require(notes.count(phrase) == 1)
    # Reject a second, contradictory definition alongside the expected one.
    for scope in ("Euro area (EA", "Total industry covers", "seasonally adjusted"):
        _require(notes.count(scope) == 1)
    labels = [f"{_MONTHS[int(p[5:]) - 1][:3]}-{p[2:4]}" for p in months]
    tables = content.find_all("table")
    _require(len(tables) == 6)
    data = {}
    for i, suffix in enumerate(("previous month", "same month of previous year")):
        title = _RATE_TITLE + suffix
        rows, eu = _table(tables[2 * i], title, labels)
        _require(eu >= 3 and _cells(rows[0], ["th"] + ["td"] * 6) == ["Euro area"] + [""] * 6)
        for j, name in enumerate(_SECTOR_ROWS):
            row = _one(r for r in rows[1:eu] if _text(r.find("th")) == name)
            _require(row is rows[j + 1])  # Directly under the euro-area heading.
            data[j, i + 1] = _values(row, name)
        # Repeated total in the country table is a check, never a fallback.
        countries, eu = _table(tables[2 * i + 1], title, labels)
        _require(eu == 1 and _values(countries[0], "Euro area") == data[0, i + 1])
    for j, name in enumerate(_SECTOR_ROWS):
        title = _INDEX_TITLE + name.lower() + " (base year 2021)"
        rows, eu = _table(tables[4 + j], title, labels)
        _require(eu == 1)
        data[j, 0] = _values(rows[0], "Euro area", index=True)
    return tuple(value for k in sorted(data) for value in data[k])


def parse_news(news: bytes, period: str, published: datetime) -> News:
    """Check release identity, period, deadlines and all six monthly columns before fetching data."""
    try:
        _require(type(news) is bytes and 0 < len(news) <= 4_000_000)
        months = _months(period)
        page = BeautifulSoup(news.decode("utf-8-sig"), "html.parser")
        due = _header(page, months, published)
        # A second set of release tables outside the primary container is ambiguous.
        _require(sum(_text(h).startswith((_RATE_TITLE, _INDEX_TITLE)) for h in page.find_all("th")) == 6)
        cells = _news_cells(_one(page.select("div.component-euind-content")), months)
        _require(len(cells) == 36)
        return News(due, cells)
    except (ValueError, TypeError, ArithmeticError, IndexError, AttributeError, RecursionError, AssertionError):
        raise ValueError("EU_PPI_NEWS") from None


def _unique(items):
    result = dict(items)
    _require(len(result) == len(items))
    return result


def _timestamp(text):
    _require(re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}"
                          r"(?:Z|[+-](?:(?:0[0-9]|1[0-3]):?[0-5][0-9]|14:?00))", text))
    _require(not text.endswith(("-0000", "-00:00")))
    iso = re.sub(r"([+-][0-9]{2})([0-9]{2})$", r"\1:\2", text.replace("Z", "+00:00"))
    return _moment(datetime.fromisoformat(iso))


def _identity(dataset, published, received, months):
    _require(dataset["version"] == "2.0" and dataset["class"] == "dataset"
             and dataset["label"] == "Producer prices in industry, domestic market - monthly data"
             and dataset["source"] == "ESTAT")
    ext = dataset["extension"]
    struct = ext["datastructure"]
    _require(ext["lang"] == "EN" and ext["id"] == struct["id"] == "STS_INPPD_M"
             and ext["agencyId"] == struct["agencyId"] == "ESTAT")
    annotations = ext["annotation"]

    def annotation(kind):
        return _one(a for a in annotations if a["type"] == kind)

    _require(annotation("SOURCE_INSTITUTIONS")["text"] == "Eurostat")
    updated = _timestamp(dataset["updated"])
    _require(published <= updated <= received)
    for name in ("UPDATE_DATA", "DISSEMINATION_TIMESTAMP_DATA"):
        _require(_timestamp(annotation(name)["date"]) == updated)
    # A planned timestamp is not an observation. Completed updates must already exist.
    kinds = {a["type"] for a in annotations}
    for name in ("CREATED", "UPDATE_STRUCTURE", "DISSEMINATION_TIMESTAMP_GLOBAL"):
        if name in kinds:
            _require(_timestamp(annotation(name)["date"]) <= (updated if name == "CREATED" else received))
    # Dataset-wide coverage may include a subsequent empty EA21 time slot.
    if "OBS_PERIOD_OVERALL_LATEST" in kinds:
        _require(_shift(annotation("OBS_PERIOD_OVERALL_LATEST")["title"], 0) >= months[-1])
    if "OBS_PERIOD_OVERALL_OLDEST" in kinds:
        _require(_shift(annotation("OBS_PERIOD_OVERALL_OLDEST")["title"], 0) <= months[0])


def _dimensions(dataset, months):
    sizes = dataset["size"]
    _require(dataset["id"] == list(_AXES) and set(dataset["dimension"]) == set(_AXES))
    _require(len(sizes) == len(_AXES) and all(type(n) is int and n > 0 for n in sizes))
    no_data = dataset["extension"].get("positions-with-no-data", {})
    _require(isinstance(no_data, dict) and set(no_data) <= set(_AXES))
    positions = {}
    for axis, size in zip(_AXES, sizes):
        category = dataset["dimension"][axis]["category"]
        mapping = category["index"]
        _require(len(mapping) == size and all(type(i) is int for i in mapping.values())
                 and set(mapping.values()) == set(range(size)))
        missing = no_data.get(axis, [])
        _require(type(missing) is list and all(type(i) is int and 0 <= i < size for i in missing))
        _require(set(category["label"]) == set(mapping))
        if axis == "time":
            ordered = sorted(mapping, key=mapping.get)
            _require(ordered == [_shift(ordered[0], offset) for offset in range(size)])
            expected = months
        elif axis == "nace_r2":
            # Historical broad response also contains an imputed series. It is
            # never part of the reconciliation, even when a requested cell is absent.
            _require(set(mapping) <= set(_SECTORS) | {_IGNORED})
            expected = _SECTORS
        elif axis == "unit":
            _require(set(mapping) == set(_UNITS))
            expected = _UNITS
        else:
            expected = (_FIXED[axis],)
            _require(set(mapping) == set(expected))
        for code in expected:
            _require(mapping[code] not in missing)
            _require(category["label"][code] == (code if axis == "time" else _LABELS[code]))
        positions[axis] = mapping
    return positions


def _sparse(values, length):
    if isinstance(values, list):
        _require(len(values) == length)
        return dict(enumerate(values))
    _require(isinstance(values, dict))
    _require(all(re.fullmatch(r"0|[1-9][0-9]*", key) and int(key) < length for key in values))
    return {int(key): value for key, value in values.items()}


def _api_cells(api, months, published, received):
    _require(type(api) is bytes and 0 < len(api) <= 850_000)
    dataset = json.loads(api.decode("utf-8-sig"), object_pairs_hook=_unique, parse_float=Decimal,
                         parse_constant=lambda _: _require(False))
    _identity(dataset, published, received, months)
    positions = _dimensions(dataset, months)
    n = prod(dataset["size"])
    values = _sparse(dataset["value"], n)
    status = _sparse(dataset.get("status", {}), n)
    times = positions["time"]
    result = []
    # The other four axes have been checked as singletons. JSON-stat uses
    # row-major offsets, with time varying fastest. Look up axes by identity.
    for sector in _SECTORS:
        for unit in _UNITS:
            base = (positions["nace_r2"][sector] * len(_UNITS) + positions["unit"][unit]) * len(times)
            for month in months:
                key = base + times[month]
                v = values[key]
                _require(type(v) in (int, Decimal) and status.get(key) in ("", None))
                result.append(Decimal(v))
            # The next period may already be indexed, but not populated.
            for index in range(times[months[-1]] + 1, len(times)):
                _require(values.get(base + index) is None)
    return tuple(result)


def normalize(news: bytes, api: bytes, period: str, published: datetime, received: datetime) -> dict:
    """Return only the matched last month within the publication's verified validity window."""
    release = parse_news(news, period, published)
    try:
        start, end = _moment(published), _moment(received)
        _require(start <= end < release.next_due_at)
    except (ValueError, TypeError, ArithmeticError):
        raise ValueError("EU_PPI_TIME") from None
    try:
        observed = _api_cells(api, _months(period), start, end)
    except (KeyError, ValueError, TypeError, ArithmeticError, IndexError, AttributeError, RecursionError):
        raise ValueError("EU_PPI_API") from None
    if observed != release.cells:
        raise ValueError("EU_PPI_MISMATCH")
    latest = [format(value, ".1f") for value in release.cells[5::6]]
    return {"next_due_at": release.next_due_at.isoformat(), "measures": [latest[:3], latest[3:]]}
