"""Optional collector-owned CFTC context. Importing/reading never fetches data.

The caller supplies the existing collector transport and serializes writers.
Annual ZIPs bootstrap history only; freshness always needs the current file and
the published schedule. A schedule match is not an actual publication timestamp.
"""
import csv
from datetime import date, datetime, timedelta, timezone
import hashlib
import io
import json
import os
from pathlib import Path
import re
import tempfile
import zipfile

from cot_freshness import (parse_cftc_release_calendar, expected_cot_report,
                           check_cot_freshness, _aware)


WEEKLY_URL = "https://www.cftc.gov/dea/newcot/deafut.txt"
CALENDAR_URL = "https://www.cftc.gov/MarketReports/CommitmentsofTraders/ReleaseSchedule/index.htm"
HISTORY_URL = "https://www.cftc.gov/files/dea/history/deacot{year}.zip"
LIVE_CODES = frozenset({"099741", "096742", "092741", "090741", "232741", "112741", "097741"})
_WEEKLY_MARKETS = {
    "099741": "EURO FX - CHICAGO MERCANTILE EXCHANGE",
    "096742": "BRITISH POUND - CHICAGO MERCANTILE EXCHANGE",
    "092741": "SWISS FRANC - CHICAGO MERCANTILE EXCHANGE",
    "090741": "CANADIAN DOLLAR - CHICAGO MERCANTILE EXCHANGE",
    "232741": "AUSTRALIAN DOLLAR - CHICAGO MERCANTILE EXCHANGE",
    "112741": "NZ DOLLAR - CHICAGO MERCANTILE EXCHANGE",
    "097741": "JAPANESE YEN - CHICAGO MERCANTILE EXCHANGE",
}
# CFTC Legacy Futures Only (6dca-aqww), verified 2027-01-02. These identifiers
# occur in the all-markets weekly file. They never qualify as FX observations.
# The dates are the first verified appearances in the December checks.
_OTHER_WEEKLY_MARKETS = {
    "ANT0F1": ("ANTHROPIC PERPETUAL - COINBASE DERIVATIVES, LLC", date(2026, 12, 21)),
    "NVDAF1": ("NVIDIA PERPETUAL - COINBASE DERIVATIVES, LLC", date(2026, 12, 21)),
    "SPCXF1": ("SPACEX PERPETUAL - COINBASE DERIVATIVES, LLC", date(2026, 12, 21)),
    "MU00F1": ("MICRON PERPETUAL - COINBASE DERIVATIVES, LLC", date(2026, 12, 28)),
}
_OTHER_WEEKLY_CODES = {name: code for code, (name, _) in _OTHER_WEEKLY_MARKETS.items()}
MAX_CALENDAR_BYTES = 200_000
MAX_FILE_BYTES = 100_000_000
MAX_ZIP_BYTES = 20_000_000
_FIELDS = frozenset({"schema_version", "report_type", "source", "fetched_at",
                     "calendar_checked_at", "last_attempt_at", "last_error",
                     "calendar_html", "weekly_as_of", "weekly_codes", "weekly_sha256", "records"})
_ERRORS = frozenset({"COT_ATTEMPT_IN_PROGRESS", "COT_CALENDAR_UNAVAILABLE", "COT_CALENDAR_INVALID",
                     "COT_WEEKLY_UNAVAILABLE", "COT_WEEKLY_INVALID", "COT_WEEKLY_NOT_CURRENT",
                     "COT_HISTORY_UNAVAILABLE", "COT_HISTORY_INVALID", "COT_RECORD_CONFLICT",
                     "COT_STATE_WRITE_FAILED"})


def market_name(code):
    """Expected label only. The USD index is not a live mapping for USD."""
    if code == "098662":
        return "USD INDEX - ICE FUTURES U.S."
    return _WEEKLY_MARKETS.get(code)


def matches_market_name(value, expected):
    """Allow ASCII case and spacing only for a verified CFTC label."""
    return (isinstance(value, str) and value.isascii()
            and " ".join(value.upper().split()) == expected)


def _now(value=None):
    value = datetime.now(timezone.utc) if value is None else value
    try:
        return _aware(value)
    except ValueError:
        raise ValueError("COT_INVALID_TIME") from None


def _timestamp(value):
    """The collector stores explicit UTC instants at most to microseconds."""
    if type(value) is not str or not re.fullmatch(
            r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}"
            r"(?:[.][0-9]{1,6})?(?:Z|[+]00:00)", value):
        raise ValueError("COT_INVALID_TIME")
    # Older Python releases accept only 3 or 6 fractional digits.
    value = re.sub(r"[.]([0-9]+)", lambda m: "." + m[1].ljust(6, "0"), value)
    return _now(datetime.fromisoformat(value.replace("Z", "+00:00")))


def _day(value):
    if isinstance(value, str) and re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}", value):
        try:
            return date.fromisoformat(value)
        except ValueError:
            pass
    raise ValueError("COT_INVALID_DATE")


def _integer(value):
    # Keep the same lossless integer range as parse_live_cot_frames. A bad
    # gross position must not silently disappear from the ranked sample.
    if isinstance(value, str):
        digits = value.strip()
        if not re.fullmatch(r"[0-9]+", digits):
            raise ValueError("COT_INVALID_POSITION")
        digits = digits.lstrip("0") or "0"
        if len(digits) > 16:
            raise ValueError("COT_INVALID_POSITION")
        value = int(digits)
    if type(value) is int and 0 <= value < 2**53:
        return value
    raise ValueError("COT_INVALID_POSITION")


def _merge(records, now):
    unique = {}
    for row in records:
        if not isinstance(row, dict) or set(row) != {"code", "as_of", "long", "short"}:
            raise ValueError("COT_RECORD_CONFLICT")
        if row["code"] not in LIVE_CODES or _day(row["as_of"]) > now.date():
            raise ValueError("COT_RECORD_CONFLICT")
        # Snapshot numbers are integers, including real zero, never bool/NaN.
        if type(row["long"]) is not int or type(row["short"]) is not int:
            raise ValueError("COT_RECORD_CONFLICT")
        values = (_integer(row["long"]), _integer(row["short"]))
        key = (row["code"], row["as_of"])
        if key in unique and unique[key] != values:
            raise ValueError("COT_RECORD_CONFLICT")
        unique[key] = values
    result = []
    for code in sorted(LIVE_CODES):
        keys = sorted(key for key in unique if key[0] == code)[-156:]
        result.extend({"code": code, "as_of": key[1], "long": unique[key][0], "short": unique[key][1]}
                      for key in keys)
    return result


def _json(raw):
    def object_pairs(pairs):
        obj = {}
        for key, value in pairs:
            if key in obj:
                raise ValueError("COT_DUPLICATE_JSON")
            obj[key] = value
        return obj
    def constant(_):
        raise ValueError("COT_INVALID_NUMBER")
    return json.loads(raw, object_pairs_hook=object_pairs, parse_constant=constant)


def _public_calendar(calendar):
    """Keep the existing reader format, encoding only verified release dates."""
    if calendar.dual:
        html = calendar.public_html()
        if parse_cftc_release_calendar(html) != calendar:
            raise ValueError("COT_CALENDAR_INVALID")
        return html
    months = ('January February March April May June July August September '
              'October November December').split()
    parts = ['<p>Commitments of Traders schedule, 3:30 p.m. Eastern</p>']
    for year in calendar.years:
        parts.append(f'<h3>{year} Release Schedule</h3><table><tr><th>Month</th><th>Dates</th></tr>')
        for month, name in enumerate(months, 1):
            days = [str(d.day) + ('*' if d.weekday() != 4 else '') for d in calendar.releases
                    if d.year == year and d.month == month]
            parts.append(f'<tr><th>{name}</th><td>{", ".join(days)}</td></tr>')
        parts.append('</table>')
    html = ''.join(parts)
    if parse_cftc_release_calendar(html) != calendar:
        raise ValueError("COT_CALENDAR_INVALID")
    return html


def decode_context(raw, now=None):
    """Validate the public snapshot allowlist; never infer publication or fetch.

    Failed attempts are readable states too, with preserved old records and an
    explicit error. Callers must not use that state as a successful fresh check.
    """
    try:
        checked = _now(now)
        if isinstance(raw, (str, bytes)):
            if len(raw) > 2_000_000:
                return None
            raw = _json(raw)
        if not isinstance(raw, dict) or set(raw) != _FIELDS:
            return None
        if (type(raw["schema_version"]) is not int or raw["schema_version"] != 1
                or raw["report_type"] != "legacy_fut" or raw["source"] != WEEKLY_URL
                or raw["last_error"] is not None and raw["last_error"] not in _ERRORS):
            return None
        attempt = _timestamp(raw["last_attempt_at"])
        if attempt > checked:
            return None
        for field in ("fetched_at", "calendar_checked_at"):
            if raw[field] is not None and _timestamp(raw[field]) > attempt:
                return None
        if (raw["fetched_at"] is None) != (raw["calendar_checked_at"] is None):
            return None
        if (raw["fetched_at"] is not None
                and _timestamp(raw["fetched_at"]) != _timestamp(raw["calendar_checked_at"])):
            return None
        html = raw["calendar_html"]
        if not isinstance(html, str) or len(html.encode("utf-8")) > MAX_CALENDAR_BYTES:
            return None
        records = raw["records"]
        if not isinstance(records, list) or len(records) > 7 * 156:
            return None
        normalized = _merge(records, checked)
        if len(normalized) != len(records):
            return None
        codes = raw["weekly_codes"]
        if (not isinstance(codes, list) or any(not isinstance(c, str) or c not in LIVE_CODES for c in codes)
                or len(codes) != len(set(codes))):
            return None
        if records:
            current = _day(raw["weekly_as_of"])
            if (not codes or not html or raw["fetched_at"] is None or raw["calendar_checked_at"] is None
                    or current > _timestamp(raw["fetched_at"]).date()
                    or not isinstance(raw["weekly_sha256"], str)
                    or not re.fullmatch(r"[0-9a-f]{64}", raw["weekly_sha256"])):
                return None
            if any(not any(r["code"] == code and r["as_of"] == current.isoformat() for r in records) for code in codes):
                return None
            if any(_day(r["as_of"]) > current for r in records):
                return None
            # Legacy snapshots can contain an entire third-party page. Never
            # copy its arbitrary text into a new reservation or later failure.
            raw = dict(raw, calendar_html=_public_calendar(parse_cftc_release_calendar(html)))
        elif (raw["last_error"] is None or raw["weekly_as_of"] is not None or codes
              or raw["weekly_sha256"] is not None or raw["fetched_at"] is not None
              or raw["calendar_checked_at"] is not None or html):
            return None
        return {key: (normalized if key == "records" else list(codes) if key == "weekly_codes" else raw[key])
                for key in _FIELDS}
    except (ValueError, TypeError, KeyError, OverflowError, UnicodeError):
        return None


def _read_state(path, now):
    """Distinguish a missing optional file from an existing unusable state.

    A damaged/future-dated cooldown record must never authorize a new bootstrap
    or be silently replaced. The collector lock serializes concurrent writers.
    """
    try:
        with Path(path).open("rb") as handle:
            raw = handle.read(2_000_001)
    except FileNotFoundError:
        # A dangling symlink is an existing unusable state, not a missing file.
        return None, "COT_STATE_READ_ERROR" if os.path.lexists(path) else None
    except OSError:
        return None, "COT_STATE_READ_ERROR"
    state = decode_context(raw, now)
    return state, None if state is not None else "COT_STATE_INVALID"


def read_context(path="cot_context.json", now=None):
    """Read only this local optional file; invalid/missing state is unavailable."""
    return _read_state(path, now)[0]


def _write(path, state):
    temporary = None
    try:
        target = Path(path)
        with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=target.parent,
                                         prefix=".cot-context-", delete=False) as handle:
            temporary = handle.name
            json.dump(state, handle, ensure_ascii=False, allow_nan=False, sort_keys=True)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary, target)
    finally:
        if temporary is not None:
            try:
                os.unlink(temporary)
            except FileNotFoundError:
                pass


def _get(client, url, limit):
    response = client.get(url, timeout=30, allow_redirects=False, stream=True)
    try:
        response.raise_for_status()
        # Never follow a redirect to another source, even inside a cached client.
        if (getattr(response, "url", None) != url or getattr(response, "status_code", None) != 200
                or getattr(response, "history", ())):
            raise ValueError("COT_SOURCE_REDIRECT")
        # A partial response can end exactly at a CSV row boundary. A
        # syntactically valid prefix cannot prove the weekly market set.
        headers = {k.lower(): v for k, v in getattr(response, "headers", {}).items()}
        if "content-range" in headers:
            raise ValueError("COT_PARTIAL_RESPONSE")
        length = headers.get("content-length")
        if (length is not None and not headers.get("transfer-encoding")
                and headers.get("content-encoding", "identity").lower() == "identity"):
            if not re.fullmatch(r"[0-9]+", length) or not 0 < int(length) <= limit:
                raise ValueError("COT_RESPONSE_SIZE")
            length = int(length)
        else:
            # iter_content yields decoded bytes, not the compressed wire size.
            length = None
        body = bytearray()
        for chunk in response.iter_content(chunk_size=65_536):
            if not isinstance(chunk, bytes):
                raise ValueError("COT_RESPONSE_SIZE")
            if len(body) + len(chunk) > limit:
                raise ValueError("COT_RESPONSE_SIZE")
            body.extend(chunk)
        if not body or (length is not None and len(body) != length):
            raise ValueError("COT_RESPONSE_SIZE")
        return bytes(body)
    finally:
        response.close()


def _weekly_positional_records(text, now):
    """Only deafut.txt: documented Legacy positions 1/2/3/4 and 9/10.

    The selected prefix is known; no fixed full-row width is asserted. Keep
    quoted fields intact and reject ragged/truncated rows rather than infer
    positions from values or supply missing positions as zero.
    """
    records, width = [], None
    other_day = None
    try:
        for row in csv.reader(io.StringIO(text), strict=True):
            if width is None:
                width = len(row)
            if len(row) != width or len(row) < 10:
                raise ValueError("COT_WEEKLY_COLUMNS")
            code = row[3].strip()
            # All markets include alphanumeric IDs (1170E1) and consolidated
            # equity indices (13874+, 20974+, 12460+, CFTC notice 2023-05-05).
            # The plus is literal. Only the exact seven FX codes qualify below.
            market = " ".join(row[0].upper().split())
            if code in _OTHER_WEEKLY_MARKETS:
                name, earliest = _OTHER_WEEKLY_MARKETS[code]
                if not matches_market_name(row[0], name):
                    raise ValueError("COT_INVALID_CONTRACT_FX" if market in _WEEKLY_MARKETS.values()
                                     else "COT_INVALID_CONTRACT_PREFIX")
                as_of = _day(row[2].strip())
                if (as_of < earliest or row[1].strip() != as_of.strftime("%y%m%d")
                        or (other_day is not None and as_of != other_day)):
                    raise ValueError("COT_DATE_CONFLICT")
                other_day = as_of
                continue
            if market in _OTHER_WEEKLY_CODES:
                raise ValueError("COT_MARKET_CONFLICT_UNEXPECTED_CODE")
            if not re.fullmatch(r"[0-9][0-9A-Z]{5}|[0-9]{5}\+", code):
                if market in _WEEKLY_MARKETS.values():
                    raise ValueError("COT_INVALID_CONTRACT_FX")
                if len(code) != 6:
                    raise ValueError("COT_INVALID_CONTRACT_WIDTH")
                if re.fullmatch(r"[A-Z][0-9A-Z]{5}", code):
                    raise ValueError("COT_INVALID_CONTRACT_PREFIX")
                raise ValueError("COT_INVALID_CONTRACT_CHARACTERS")
            if code not in LIVE_CODES:
                if market in _WEEKLY_MARKETS.values():
                    raise ValueError("COT_MARKET_CONFLICT_UNEXPECTED_CODE")
                continue
            if not matches_market_name(row[0], _WEEKLY_MARKETS[code]):
                raise ValueError("COT_MARKET_CONFLICT")
            short_date = row[1].strip()
            as_of = _day(row[2].strip())
            if (not re.fullmatch(r"[0-9]{6}", short_date)
                    or short_date != as_of.strftime("%y%m%d")):
                raise ValueError("COT_DATE_CONFLICT")
            records.append(dict(code=code, as_of=as_of.isoformat(),
                                long=_integer(row[8]), short=_integer(row[9])))
    except csv.Error:
        raise ValueError("COT_INVALID_CSV") from None
    if not records:
        raise ValueError("COT_NO_LIVE_CODES")
    if other_day is not None and any(r["as_of"] != other_day.isoformat() for r in records):
        raise ValueError("COT_WEEKLY_MIXED_DATES")
    return _merge(records, now)


def _named_rows(reader, columns):
    # A CSV library must not infer an index from an extra leading value.
    try:
        for cells in reader:
            if len(cells) != len(columns):
                raise ValueError("COT_ROW_WIDTH")
            yield dict(zip(columns, cells))
    except csv.Error:
        raise ValueError("COT_INVALID_CSV") from None


def _csv_records(body, now, *, weekly=False):
    if not isinstance(body, bytes) or not 0 < len(body) <= MAX_FILE_BYTES:
        raise ValueError("COT_INVALID_CSV")
    text = body.decode("utf-8-sig")
    if text.lstrip().startswith("<"):
        raise ValueError("COT_INVALID_CSV")
    try:
        reader = csv.reader(io.StringIO(text), strict=True)
        header = next(reader)
    except (csv.Error, StopIteration):
        raise ValueError("COT_INVALID_CSV") from None
    clean = [name.strip() for name in header]
    aliases = {
        "code": ("CFTC Contract Market Code", "CFTC_Contract_Market_Code"),
        "iso": ("As of Date in Form YYYY-MM-DD", "As_of_Date_In_Form_YYYY-MM-DD"),
        "shortdate": ("As of Date in Form YYMMDD", "As_of_Date_In_Form_YYMMDD"),
        "long": ("Noncommercial Positions-Long (All)", "NonComm_Positions_Long_All"),
        "short": ("Noncommercial Positions-Short (All)", "NonComm_Positions_Short_All"),
    }
    present = {key: [col for col in names if col in clean] for key, names in aliases.items()}
    complete = all(present[k] for k in ("code", "long", "short")) and (present["iso"] or present["shortdate"])
    known_headers = {name for names in aliases.values() for name in names}
    known_headers.update(("Market and Exchange Names", "Market_and_Exchange_Names"))
    if weekly is True and not complete and not known_headers.intersection(clean):
        return _weekly_positional_records(text, now)
    if len(set(clean)) != len(clean):
        raise ValueError("COT_DUPLICATE_COLUMNS")
    if not complete:
        raise ValueError("COT_MISSING_COLUMNS")
    records = []
    for row in _named_rows(reader, clean):
        codes = [row[col].strip().zfill(6) for col in present["code"]]
        if not any(code in LIVE_CODES for code in codes):
            # A tracked FX name must not disappear as an unrelated market
            # just because the ID was shifted or damaged.
            if any(col in row and " ".join(row[col].upper().split()) in _WEEKLY_MARKETS.values()
                   for col in ("Market and Exchange Names", "Market_and_Exchange_Names")):
                raise ValueError("COT_MARKET_CONFLICT_UNEXPECTED_CODE")
            continue
        if len(set(codes)) != 1:
            raise ValueError("COT_CONTRACT_CONFLICT")
        for col in ("Market and Exchange Names", "Market_and_Exchange_Names"):
            if col in row and not matches_market_name(row[col], _WEEKLY_MARKETS[codes[0]]):
                raise ValueError("COT_MARKET_CONFLICT")
        days = [_day(row[col].strip()) for col in present["iso"]]
        for col in present["shortdate"]:
            value = row[col].strip()
            if not re.fullmatch(r"[0-9]{6}", value):
                raise ValueError("COT_INVALID_DATE")
            try:
                days.append(datetime.strptime(value, "%y%m%d").date())
            except ValueError:
                raise ValueError("COT_INVALID_DATE") from None
        if len(set(days)) != 1:
            raise ValueError("COT_DATE_CONFLICT")
        values = {}
        for key in ("long", "short"):
            parsed = [_integer(row[col]) for col in present[key]]
            if len(set(parsed)) != 1:
                raise ValueError("COT_POSITION_CONFLICT")
            values[key] = parsed[0]
        records.append(dict(code=codes[0], as_of=days[0].isoformat(), **values))
    if not records:
        raise ValueError("COT_NO_LIVE_CODES")
    return _merge(records, now)


def _annual(body, now, year):
    with zipfile.ZipFile(io.BytesIO(body)) as archive:
        info = archive.getinfo("annual.txt")
        if info.file_size > MAX_FILE_BYTES or info.file_size <= 0 or info.is_dir():
            raise ValueError("COT_ANNUAL_SIZE")
        if len([item for item in archive.infolist() if item.filename == "annual.txt"]) != 1:
            raise ValueError("COT_ANNUAL_DUPLICATE")
        records = _csv_records(archive.read("annual.txt"), now)
        if any(_day(row["as_of"]).year != year for row in records):
            raise ValueError("COT_ANNUAL_YEAR")
        return records


def _initial(now):
    return dict(schema_version=1, report_type="legacy_fut", source=WEEKLY_URL,
                fetched_at=None, calendar_checked_at=None, last_attempt_at=now.isoformat(),
                last_error="COT_ATTEMPT_IN_PROGRESS", calendar_html="", weekly_as_of=None,
                weekly_codes=[], weekly_sha256=None, records=[])


def _weekly_diagnostic(exc):
    """Fixed log vocabulary. No input, exception text or response fragments."""
    if isinstance(exc, UnicodeDecodeError):
        return "ENCODING"
    groups = {
        "CSV": ("COT_INVALID_CSV",),
        "LAYOUT": ("COT_WEEKLY_COLUMNS", "COT_ROW_WIDTH", "COT_DUPLICATE_COLUMNS", "COT_MISSING_COLUMNS"),
        "FX_CODE_FORMAT": ("COT_INVALID_CONTRACT_FX",),
        "OTHER_CODE_WIDTH": ("COT_INVALID_CONTRACT_WIDTH",),
        "OTHER_CODE_PREFIX": ("COT_INVALID_CONTRACT_PREFIX",),
        "OTHER_CODE_CHARACTERS": ("COT_INVALID_CONTRACT_CHARACTERS",),
        "CODE_COLUMNS_DISAGREE": ("COT_CONTRACT_CONFLICT",),
        "FX_NAME_UNEXPECTED_CODE": ("COT_MARKET_CONFLICT_UNEXPECTED_CODE",),
        "FX_CODE_UNEXPECTED_NAME": ("COT_MARKET_CONFLICT",),
        "COVERAGE": ("COT_NO_LIVE_CODES",),
        "DATE": ("COT_DATE_CONFLICT", "COT_WEEKLY_MIXED_DATES", "COT_INVALID_DATE"),
        "POSITIONS": ("COT_INVALID_POSITION", "COT_POSITION_CONFLICT"),
        "CONFLICT": ("COT_RECORD_CONFLICT",),
    }
    if type(exc) is ValueError and len(exc.args) == 1 and type(exc.args[0]) is str:
        for label, reasons in groups.items():
            if exc.args[0] in reasons:
                return label
    return "UNKNOWN"


def collect_context(client, now=None, path="cot_context.json"):
    """Restart-durable checks: success after 30 minutes, failed attempts after 1h.

    This fits the collector cadence without extending the 1h UI freshness limit.
    The published planned boundary may force one earlier attempt.
    An error never advances successful fetch/calendar timestamps or replaces
    old records; fixed error codes never expose a provider body or exception.
    """
    try:
        checked = _now(now)
    except (ValueError, TypeError, OverflowError):
        return {"status": "ERROR", "reason": "COT_INVALID_TIME"}
    previous, state_error = _read_state(path, checked)
    if state_error is not None:
        return {"status": "ERROR", "reason": state_error}
    if previous is not None:
        attempt = _timestamp(previous["last_attempt_at"])
        crossed = False
        try:
            plan = expected_cot_report(parse_cftc_release_calendar(previous["calendar_html"]), now=checked)
            crossed = plan.scheduled_release_at is not None and attempt < plan.scheduled_release_at <= checked
        except ValueError:
            pass
        cooldown = timedelta(hours=1) if previous["last_error"] else timedelta(minutes=30)
        if checked - attempt < cooldown and not crossed:
            return {"status": "COOLDOWN", "reason": previous["last_error"] or "COT_SUCCESS_CHECK_COOLDOWN"}
    state = dict(previous) if previous is not None else _initial(checked)
    state.update(last_attempt_at=checked.isoformat(), last_error="COT_ATTEMPT_IN_PROGRESS")
    try:
        _write(path, state)  # Reserve before network; interrupted attempts also cool down.
    except (OSError, ValueError, TypeError):
        return {"status": "ERROR", "reason": "COT_STATE_WRITE_FAILED"}
    error = "COT_CALENDAR_UNAVAILABLE"
    try:
        html = _get(client, CALENDAR_URL, MAX_CALENDAR_BYTES).decode("utf-8-sig")
        error = "COT_CALENDAR_INVALID"
        calendar = parse_cftc_release_calendar(html)
        if not calendar.covers_cadence(checked) or expected_cot_report(calendar, now=checked).status != "EXPECTED":
            raise ValueError("COT_CALENDAR_UNVERIFIED")
        error = "COT_WEEKLY_UNAVAILABLE"
        body = _get(client, WEEKLY_URL, MAX_FILE_BYTES)
        error = "COT_WEEKLY_INVALID"
        weekly = _csv_records(body, checked, weekly=True)
        days = {row["as_of"] for row in weekly}
        if len(days) != 1:
            raise ValueError("COT_WEEKLY_MIXED_DATES")
        weekly_as_of = next(iter(days))
        error = "COT_WEEKLY_NOT_CURRENT"
        if check_cot_freshness(weekly_as_of, calendar, now=checked, fetched_at=checked)["status"] != "MATCHES_SCHEDULE":
            raise ValueError("COT_WEEKLY_NOT_CURRENT")
        history = previous["records"] if previous else []
        if not history:
            # Before January's first release the latest report can still belong
            # to December; do not request an unpublished new-year archive.
            report_year = _day(weekly_as_of).year
            for year in range(report_year, report_year - 4, -1):
                error = "COT_HISTORY_UNAVAILABLE"
                archive = _get(client, HISTORY_URL.format(year=year), MAX_ZIP_BYTES)
                error = "COT_HISTORY_INVALID"
                history = history + _annual(archive, checked, year)
        error = "COT_RECORD_CONFLICT"
        records = _merge(history + weekly, checked)
        candidate = dict(schema_version=1, report_type="legacy_fut", source=WEEKLY_URL,
                         fetched_at=checked.isoformat(), calendar_checked_at=checked.isoformat(),
                         last_attempt_at=checked.isoformat(), last_error=None, calendar_html=_public_calendar(calendar),
                         weekly_as_of=weekly_as_of, weekly_codes=sorted({r["code"] for r in weekly}),
                         weekly_sha256=hashlib.sha256(body).hexdigest(), records=records)
        if decode_context(candidate, checked) is None:
            raise ValueError("COT_INVALID_SNAPSHOT")
        error = "COT_STATE_WRITE_FAILED"
        _write(path, candidate)
        return {"status": "UPDATED", "reason": "COT_SCHEDULE_MATCH_OBSERVED"}
    except Exception as exc:
        # The transport owns request telemetry. Public state contains only our
        # fixed stage code, including for unexpected parser/client failures.
        state["last_error"] = error
        try:
            _write(path, state)
        except (OSError, ValueError, TypeError):
            error = "COT_STATE_WRITE_FAILED"
        if error == "COT_WEEKLY_INVALID":
            print("COT weekly validation:", _weekly_diagnostic(exc))
        return {"status": "ERROR", "reason": error}
