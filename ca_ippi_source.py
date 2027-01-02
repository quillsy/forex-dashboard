"""One Statistics Canada IPPI edition. No I/O, rate calculation or CORE signal.

The caller supplies the scheduled release and completion of the WDS data body.
WDS symbol 0 and blank CSV fields do not establish finality. The second series
excludes energy and petroleum products. It is not a national core index.
"""
import csv
from datetime import datetime
import io
import json
import re
import stat
import struct
import zipfile
import zlib
from zoneinfo import ZoneInfo

from research_clock import instant

_ZONE = ZoneInfo("America/Toronto")
_FIRST = 1230995983
_TITLES = (
    ("Total, Industrial product price index (IPPI)", "Total, Indice des prix des produits industriels (IPPI)"),
    ("Total Industrial product price index (IPPI), excluding energy and petroleum products",
     "Total d'Indice des prix des produits industriels (IPPI), excluant les produits énergétiques et du pétrole"),
)
_SYMBOLS = {0: "", 1: "p", 3: "r"}
_FILES = {"18100265.csv": 4_000_000, "18100265_MetaData.csv": 32_768}
_NAPCS = "North American Product Classification System (NAPCS)"
_HEADER = ["REF_DATE", "GEO", "DGUID", _NAPCS, "UOM", "UOM_ID", "SCALAR_FACTOR", "SCALAR_ID",
           "VECTOR", "COORDINATE", "VALUE", "STATUS", "SYMBOL", "TERMINATED", "DECIMALS"]


def _check(ok):
    if not ok:
        raise ValueError


def _fields(row, **expected):
    _check(type(row) is dict and row.keys() == expected.keys())
    for name, value in expected.items():
        _check(type(row[name]) is type(value) and row[name] == value)


def _unique(items):
    result = dict(items)
    _check(len(items) == len(result))
    return result


class _Tenths(int):
    """Distinguish JSON decimal levels from integer metadata codes."""


def _level(text):
    _check(re.fullmatch(r"(?:0|[1-9][0-9]{0,12})\.[0-9]", text))
    value = _Tenths(text.replace(".", ""))
    _check(value > 0)
    return value


def _integer(text):
    _check(len(text) <= 10 and text.isascii() and text.isdigit())
    return int(text)


def _wds(raw, descriptions):
    _check(type(raw) is bytes and 0 < len(raw) <= 65_536)
    data = json.loads(raw.decode("utf-8-sig"), object_pairs_hook=_unique,
                      parse_int=_integer, parse_float=_level, parse_constant=_integer)
    _check(type(data) is list and len(data) == 2)
    result = {}
    for pair in data:
        _check(type(pair) is dict and set(pair) == {"status", "object"} and pair["status"] == "SUCCESS")
        obj = pair["object"]
        vector = obj["vectorId"]
        _check(type(vector) is int and vector in (_FIRST, _FIRST + 1) and vector not in result)
        i = vector - _FIRST
        expected = dict(responseStatusCode=0, productId=18100265, vectorId=vector,
                        coordinate=f"1.{i + 1}" + ".0" * 8)
        if descriptions:
            en, fr = _TITLES[i]
            expected.update(frequencyCode=6, scalarFactorCode=0, decimals=1, terminated=0,
                            SeriesTitleEn="Canada;" + en, SeriesTitleFr="Canada;" + fr, memberUomCode=403)
        result[vector] = None if descriptions else obj.pop("vectorDataPoint")
        _fields(obj, **expected)
    return result


def _series(rows, months, publication):
    _check(type(rows) is list and len(rows) == 14)
    times, values = [], []
    for row, month in zip(rows, months):
        stamp, code, value = (row.pop(k) for k in ("releaseTime", "symbolCode", "value"))
        _fields(row, refPer=month+"-01", refPerRaw=month+"-01", refPer2="", refPerRaw2="",
                decimals=1, scalarFactorCode=0, statusCode=0, securityLevelCode=0, frequencyCode=6)
        _check(type(code) is int and code in _SYMBOLS and type(value) is _Tenths)
        _check(re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}", stamp))
        wall = datetime.fromisoformat(stamp).replace(tzinfo=_ZONE)
        utc = instant(wall)
        _check(instant(wall.replace(fold=1)) == utc and month < stamp[:7] and utc <= publication)
        times.append(utc)
        values.append((int(value), _SYMBOLS[code]))
    _check(times[-1] == publication)
    return times, values


def _archive(raw):
    """Two plain, bounded members only, with no prefixes, hidden gaps or trailers."""
    _check(type(raw) is bytes and 22 < len(raw) <= 1_000_000)
    end = struct.unpack("<4s4H2IH", raw[-22:])
    _check(end[:5] == (b"PK\x05\x06", 0, 0, 2, 2) and end[-1] == 0)
    _check(end[5] == sum(46 + len(k) for k in _FILES) and end[5] + end[6] + 22 == len(raw))
    result, offset = {}, 0
    with zipfile.ZipFile(io.BytesIO(raw)) as z:
        for i in sorted(z.infolist(), key=lambda entry: entry.header_offset):
            name = i.orig_filename
            _check(name in _FILES and name not in result and 0 < i.file_size <= _FILES[name])
            _check(not i.extra and not i.comment and not i.volume and i.header_offset == offset and not i.external_attr & 16
                   and stat.S_IFMT(i.external_attr >> 16) in (0, stat.S_IFREG))
            _check(i.compress_type in (0, 8) and i.flag_bits & ~0x808 == 0)
            h = struct.unpack_from("<4s5H3I2H", raw, offset)
            _check(h[0] == b"PK\x03\x04" and h[2:4] == (i.flag_bits, i.compress_type)
                   and h[-2:] == (len(name), 0) and raw[offset+30:offset+30+len(name)] == name.encode())
            offset += 30 + len(name)
            content = raw[offset:offset + i.compress_size]
            offset += i.compress_size
            sizes = i.CRC, i.compress_size, i.file_size
            if i.flag_bits & 8:
                _check(h[6:9] == (0, 0, 0) and raw[offset:offset+16] == struct.pack("<4s3I", b"PK\x07\x08", *sizes))
                offset += 16
            else:
                _check(h[6:9] == sizes)
            if i.compress_type == 8:
                decoder = zlib.decompressobj(-15)
                content = decoder.decompress(content, i.file_size + 1)
                _check(decoder.eof and not decoder.unused_data and not decoder.unconsumed_tail)
            _check(len(content) == i.file_size and zlib.crc32(content) == i.CRC)
            result[name] = content.decode("utf-8-sig")
    _check(result.keys() == _FILES.keys() and offset == end[6])
    return result


def _members(text, period):
    # The publisher quotes the NAPCS link inside its second note without
    # CSV-escaping the HTML attributes. Restrict the exception to that link.
    lines = text.splitlines()
    _check(len(lines) == 62 and lines[59].startswith('2,"'))
    link = ('<a href="https://www.statcan.gc.ca/en/subjects/standard/napcs/2022/index" '
            'rel="external noopener noreferrer" target="_blank">')
    lines[59] = lines[59].replace(link, "<a>", 1)
    rows = list(csv.reader(lines, strict=True))
    _check(len(rows) == 62 and rows[0] == ["Cube Title", "Product Id", "CANSIM Id", "URL", "Cube Notes",
           "Archive Status", "Frequency", "Start Reference Period", "End Reference Period", "Total number of dimensions"])
    product = ["Industrial product price index, by major product group, monthly", "18100265", "",
               "https://www150.statcan.gc.ca/t1/tbl1/en/tv.action?pid=1810026501", "1;2",
               "CURRENT - a cube available to the public and that is current", "Monthly", "1956-01-01", period+"-01", "2"]
    _check(rows[1] in (product, product+[""]) and all(not rows[i] for i in (2, 6, 33, 50, 53, 56, 60)))
    _check(rows[3:6] == [["Dimension ID", "Dimension name", "Dimension Notes", "Dimension Definitions"],
                         ["1", "Geography", "", ""], ["2", _NAPCS, "", ""]])
    _check(rows[7] == ["Dimension ID", "Member Name", "Classification Code", "Member ID", "Parent Member ID",
                       "Terminated", "Member Notes", "Member Definitions"])
    _check(rows[8] == ["1", "Canada", "[11124]", "1", "", "", "", ""])
    labels, titles, codes = {}, set(), set()
    for idx, row in enumerate(rows[9:33], 1):
        dim, name, code, member, parent, terminated, note, definition = row
        _check(dim == "2" and member == str(idx) and parent == ("" if idx == 1 else "1")
               and not (terminated or note or definition) and name and name == " ".join(name.split())
               and name.casefold() not in titles)
        if idx <= 2:
            _check(name == _TITLES[idx-1][0] and not code)
        else:
            _check(re.fullmatch(r"\[P[0-9]{2}\]", code) and code not in codes)
        titles.add(name.casefold())
        codes.add(code)
        labels[f"v{_FIRST+idx-1}"] = (f"1.{idx}", (name+" "+code).strip())
    _check(rows[34:36] == [["Symbol Legend"], ["Description", "Symbol"]])
    _check(all(len(r) == 3 and r[0] and not r[2] for r in rows[36:50]))
    _check([r[1] for r in rows[36:50]] == ["..", "<LOD", "0s", "A", "B", "C", "D", "E", "F", "...", "p", "r", "x", "t"])
    _check(rows[46:48] == [["preliminary", "p", ""], ["revised", "r", ""]])
    _check(rows[51:53] == [["Survey Code", "Survey Name"], ["2318", "Industrial Product Price Index"]])
    _check(rows[54:56] == [["Subject Code", "Subject Name"], ["18", "Prices and price indexes"]])
    _check(rows[57] == ["Note ID", "Note"] and all(len(rows[i]) == 2 and rows[i][0] == str(i-57) for i in (58, 59)))
    _check("January 1956" in rows[58][1] and all(marker in rows[59][1] for marker in
           ("September 20, 2024", "2019 production values", "July 2024", "NAPCS", "2022 Version 1.0")))
    _check(rows[61] == ["Correction ID", "Correction Date", "Correction Note"])
    return labels


def _cross_check(files, months, values):
    labels = _members(files["18100265_MetaData.csv"], months[-1])
    rows = csv.reader(io.StringIO(files["18100265.csv"], newline=""), strict=True)
    _check(next(rows) == _HEADER)
    expected = {(f"v{_FIRST+i}", month): point for i, series in enumerate(values)
                for month, point in zip(months, series)}
    # The complete extract is ordered by month and member. Independent
    # products can have historical gaps but never share a member or row.
    previous = ("", "")
    for row in rows:
        month, geo, dguid, title, unit, uid, scale, sid, vector, coord, raw, status, symbol, end, dp = row
        _check(re.fullmatch(r"[0-9]{4}-(?:0[1-9]|1[0-2])", month) and "1956-01" <= month <= months[-1])
        _check((geo, dguid, unit, uid, scale, sid, end, dp) ==
               ("Canada", "2021A000011124", "Index, 202001=100", "403", "units", "0", "", "1"))
        key = vector, month
        _check(labels[vector] == (coord, title) and previous < (month, vector) and symbol in ("", "p", "r"))
        previous = month, vector
        if status:
            _check(coord not in ("1.1", "1.2") and status in ("..", "F") and not raw and not symbol)
        else:
            level = _level(raw)
            if coord in ("1.1", "1.2") and month >= months[0]:
                _check(expected.pop(key) == (level, symbol))
    _check(not expected)


def check_definitions(metadata):
    """Stop before requesting observations if the series definitions have changed."""
    try:
        _wds(metadata, True)
    except Exception:
        raise ValueError("CA_IPPI_SOURCE_INVALID") from None


def check_series(points, period, publication, received):
    """Validate all 28 WDS positions before requesting the full table."""
    try:
        release = instant(publication)
        local = release.astimezone(_ZONE)
        _check(release <= instant(received) and local.weekday() < 5
               and (local.hour, local.minute, local.second, local.microsecond) == (8, 30, 0, 0))
        end = local.year * 12 + local.month - 1
        months = [f"{i//12:04d}-{i%12+1:02d}" for i in range(end-14, end)]
        _check(type(period) is str and period == months[-1])
        data = _wds(points, False)
        t1, first = _series(data[_FIRST], months, release)
        t2, second = _series(data[_FIRST+1], months, release)
        _check(t1 == t2)
        return months, (first, second)
    except Exception:
        raise ValueError("CA_IPPI_SOURCE_INVALID") from None


def normalize(metadata: bytes, points: bytes, archive: bytes, period: str,
              publication: datetime, received: datetime) -> tuple[tuple[int, int, int], tuple[int, int, int]]:
    """Return tenths in (year ago, prior month, current month) order, overall first."""
    try:
        check_definitions(metadata)
        months, (first, second) = check_series(points, period, publication, received)
        _cross_check(_archive(archive), months, (first, second))
        return tuple(tuple(series[i][0] for i in (1, 12, 13)) for series in (first, second))
    except Exception:
        pass
    raise ValueError("CA_IPPI_SOURCE_INVALID")
