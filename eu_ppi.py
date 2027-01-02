"""Small public EA21 extract. Separate from CPI, CORE and the European surveys."""
import hashlib
import json
import re
from datetime import datetime, timezone
from decimal import Decimal
from zoneinfo import ZoneInfo

from ppi_export import ATTEMPT_LIMIT, RELEASE_WAIT, _issue
from research_clock import instant, stamp

NAME = "eu_ppi.json"
JOURNAL = "eu_ppi_attempt.json"
SERIES = ("B-E36", "B_C_X_MIG_NRG")
PRODUCT = "STS_INPPD_M"
LICENCE = "https://ec.europa.eu/eurostat/help/copyright-notice"
TABLE = "https://ec.europa.eu/eurostat/databrowser/view/sts_inppd_m/default/table?lang=en"
DOI = "https://doi.org/10.2908/STS_INPPD_M"
ZONE = ZoneInfo("Europe/Luxembourg")
FIRST = "2026-10"
INITIAL_DIGEST = "0674bd5394274a6d32213243dabf8405d5324e783f95480cf9332a0f46fe9e80"
# Confirmed on the title of the October release and in the STS issue-time policy.
INITIAL = datetime(2026, 12, 3, 10, tzinfo=timezone.utc)
NEXT = datetime(2027, 1, 7, 10, tzinfo=timezone.utc)
FEEDS = ("release", "statistics")


def _require(ok):
    if not ok:
        raise ValueError("EU_PPI_INVALID")


def digest(value):
    canonical = json.dumps(value, sort_keys=True, separators=(",", ":"), allow_nan=False)
    return hashlib.sha256(canonical.encode()).hexdigest()


def checked_stamp(value):
    at = stamp(value)
    _require(at.isoformat() == value)
    return at


def next_month(period, offset=1):
    _require(isinstance(period, str) and re.fullmatch(r"[0-9]{4}-(0[1-9]|1[0-2])", period))
    year, month = divmod(int(period[:4]) * 12 + int(period[5:]) - 1 + offset, 12)
    _require(1 <= year <= 9999)
    return f"{year:04d}-{month + 1:02d}"


def _release(period, time):
    # This series covers the month two months before the press release.
    # A release date has to come from a verified issue, never from that rule.
    local = instant(time).astimezone(ZONE)
    _require(local.strftime("%Y-%m") == next_month(period, 2)
             and local.weekday() < 5 and (local.hour, local.minute, local.second, local.microsecond) == (11, 0, 0, 0))
    if period in (FIRST, next_month(FIRST)):
        _require(time == (INITIAL if period == FIRST else NEXT))


def release_url(published):
    label = instant(published).astimezone(ZONE).strftime("%d%m%Y")
    return "https://ec.europa.eu/eurostat/en/web/products-euro-indicators/w/4-" + label + "-ap"


def _amount(raw, is_level):
    _require(isinstance(raw, str) and re.fullmatch(r"-?(?:0|[1-9][0-9]{0,8})[.][0-9]", raw) and raw != "-0.0")
    result = Decimal(raw)
    _require(result > (0 if is_level else -100))
    return result


def _parse(rows):
    _require(type(rows) is list and len(rows) == len(SERIES))
    _require(all(type(line) is list and len(line) == 3 for line in rows))
    return tuple(tuple(_amount(v, i == 0) for i, v in enumerate(line)) for line in rows)


def projection(period, published, due, reserved, receipts, measures, checked):
    access = checked_stamp(receipts[1]["at"]).date().isoformat()
    return dict(schema=1, dataset=PRODUCT, geo="EA21", market="PRC_PRR_DOM", adjustment="NSA",
                frequency="M", sectors=list(SERIES), units=["I21", "PCH_PRE", "PCH_SM"],
                period=period, published_at=instant(published).isoformat(), next_due_at=instant(due).isoformat(),
                news_url=release_url(published), doi=DOI, licence=LICENCE, reserved_at=reserved,
                receipts=receipts, measures=measures, checked_at=instant(checked).isoformat(),
                credit=f"Source: Eurostat, {TABLE}, {access}. Selection and German labels by the dashboard. "
                       "Eurostat is not responsible for this presentation.")


def attempt(book, now):
    if book is None:
        return None
    _require(type(book) is dict and set(book) == {"dataset", "period", "published_at", "started_at"}
             and book["dataset"] == PRODUCT)
    p = book["period"]
    scheduled = checked_stamp(book["published_at"])
    _release(p, scheduled)
    start = checked_stamp(book["started_at"])
    _require(p > FIRST and scheduled + RELEASE_WAIT <= start <= instant(now)
             and start.astimezone(ZONE).strftime("%Y-%m") == next_month(p, 2))
    return p, scheduled, start


def validate(record, now, *, historical=False):
    """Treat the issue day, issue time, collection receipts and expiry as separate clocks."""
    current = instant(now)
    _require(type(record) is dict and set(record) == {"projection", "sha256"})
    item = record["projection"]
    _require(type(item) is dict and digest(item) == record["sha256"])
    period = item["period"]
    published = checked_stamp(item["published_at"])
    due = checked_stamp(item["next_due_at"])
    checked = checked_stamp(item["checked_at"])
    _release(period, published)
    _release(next_month(period), due)
    _require(period >= FIRST and published < due and checked < due and checked <= current)
    reserved = item["reserved_at"]
    receipts = item["receipts"]
    _require(type(receipts) is list and len(receipts) == len(FEEDS))
    if period == FIRST:
        _require(reserved is None and record["sha256"] == INITIAL_DIGEST)
        lower = published
    else:
        lower = checked_stamp(reserved)
        _require(published + RELEASE_WAIT <= lower and checked < lower + ATTEMPT_LIMIT)
    hashes = set()
    for name, receipt in zip(FEEDS, receipts):
        _require(type(receipt) is dict and set(receipt) == {"source", "at", "sha256"}
                 and receipt["source"] == name and isinstance(receipt["sha256"], str)
                 and re.fullmatch("[a-f0-9]{64}", receipt["sha256"]))
        hashes.add(receipt["sha256"])
        received = checked_stamp(receipt["at"])
        _require(lower <= received <= checked)
        lower = received
    _require(len(hashes) == len(FEEDS))
    rows = _parse(item["measures"])
    expected = projection(period, published, due, reserved, receipts, item["measures"], checked)
    _require(digest(expected) == record["sha256"])
    if not historical and current >= due:
        raise ValueError("EU_PPI_OUTDATED")
    return dict(period=period, published_at=published, next_due_at=due,
                received_at=received, checked_at=checked, rates=tuple(row[1:] for row in rows),
                levels=tuple(row[0] for row in rows), news_url=expected["news_url"], first=period == FIRST)


def read_view(path, now):
    try:
        current = instant(now)
    except ValueError:
        raise ValueError("EU_PPI_TIME") from None
    try:
        journal = path.with_name(JOURNAL)
        if not path.exists() or not journal.exists():
            raise ValueError("EU_PPI_MISSING")
        book, book_id = _issue(journal)
        record, version = _issue(path)
        view = validate(record, current)
        target = None if view["first"] else (view["period"], view["published_at"],
                                             checked_stamp(record["projection"]["reserved_at"]))
        _require(attempt(book, current) == target and version is not None and book_id is not None
                 and _issue(journal)[1] == book_id and _issue(path)[1] == version)
        return dict(view, generation=(version, book_id))
    except (OSError, KeyError, TypeError, IndexError, ValueError, RecursionError, OverflowError) as exc:
        if isinstance(exc, ValueError) and exc.args in (("EU_PPI_OUTDATED",), ("EU_PPI_MISSING",)):
            raise
        raise ValueError("EU_PPI_INVALID") from None
