"""Canadian IPPI, an independent research table. No network or CORE inputs."""
import hashlib
import json
import re
from datetime import datetime, timezone
from decimal import Decimal
from zoneinfo import ZoneInfo

from ppi_export import ATTEMPT_LIMIT, RELEASE_WAIT, _issue
from research_clock import instant, stamp

NAME = "ca_ippi.json"
JOURNAL = "ca_ippi_attempt.json"
PRODUCT = 18100265
VECTORS = (1230995983, 1230995984)
SOURCE = "https://doi.org/10.25318/1810026501-eng"
LICENCE = "https://www.statcan.gc.ca/en/terms-conditions/open-licence"
TITLE = "Industrial product price index, by major product group, monthly"
# First issue: https://www150.statcan.gc.ca/n1/daily-quotidien/261217/dq261217b-eng.htm
# Successors: https://www150.statcan.gc.ca/n1/release-diffusion/2027-eng.pdf#page=2
# Publication times: https://www.statcan.gc.ca/en/developers/wds/user-guide
# No extrapolation past the last known release.
_DATES = (
    ("2026-11", "2026-12-17"), ("2026-12", "2027-01-21"),
    ("2027-01", "2027-02-18"), ("2027-02", "2027-03-18"),
    ("2027-03", "2027-04-22"), ("2027-04", "2027-05-20"),
    ("2027-05", "2027-06-24"), ("2027-06", "2027-07-21"),
    ("2027-07", "2027-08-19"), ("2027-08", "2027-09-24"),
    ("2027-09", "2027-10-21"), ("2027-10", "2027-11-18"),
    ("2027-11", "2027-12-21"), ("2027-12", "2028-01-20"),
    ("2028-01", "2028-02-24"), ("2028-02", "2028-03-23"),
)
_RELEASES = tuple(
    (month, datetime.fromisoformat(day + "T08:30").replace(
        tzinfo=ZoneInfo("America/Toronto")).astimezone(timezone.utc))
    for month, day in _DATES
)
WINDOWS = {p: (p, start, end) for (p, start), (_, end) in zip(_RELEASES, _RELEASES[1:])}
FIRST = _DATES[0][0]
# Pinned, individually reconciled historical issue. It was never a scheduled job.
INITIAL_DIGEST = "09dcac5c9abcbd41a86b5e7f76e671fef7950b912f51b9a5f958d3bee7a039d5"
FEEDS = ("wds_definitions", "wds_levels", "monthly_csv")


def window(now):
    current = instant(now)
    return next((v for v in WINDOWS.values() if v[1] <= current < v[2]), None)


def _require(test):
    if not test:
        raise ValueError("IPPI_INVALID")


def digest(value):
    raw = json.dumps(value, sort_keys=True, separators=(",", ":"), allow_nan=False)
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def checked_stamp(text):
    result = stamp(text)
    _require(text == result.isoformat())
    return result


def _rate(value, base):
    # Half away from zero in tenths of a percent, independently of float precision.
    numerator = (value - base) * 1000
    tenths = (2 * abs(numerator) + base) // (2 * base)
    return Decimal(f"{-tenths if numerator < 0 else tenths}e-1")


def changes(indices):
    _require(type(indices) is list and len(indices) == 2)
    result = []
    for row in indices:
        _require(type(row) is list and len(row) == 3 and
                 all(type(v) is int and 0 < v <= 10000000 for v in row))
        year, previous, current = row
        result.append((_rate(current, previous), _rate(current, year)))
    return tuple(result)


def credit(period):
    return (f'Source: Statistics Canada, {TITLE}, {period}. Reproduced and distributed on an '
            '"as is" basis with the permission of Statistics Canada.')


def projection(period, reserved, receipts, levels, checked):
    """Project only the three required observations for each of two series."""
    return dict(schema=1, product=PRODUCT, vectors=list(VECTORS), period=period,
                basis="2020-01=100", geography="Canada", adjustment="NSA",
                source=SOURCE, licence=LICENCE, credit=credit(period),
                unit="index tenths", order=["year_ago", "previous", "current"],
                indices=[list(row) for row in levels], reserved_at=reserved,
                receipts=receipts, checked_at=instant(checked).isoformat())


def attempt(book, now):
    """None is the explicit unstarted journal, never a fallback for a missing one."""
    current = instant(now)
    _require(type(book) is dict and set(book) == {"product", "period", "started_at"})
    _require(type(book["product"]) is int and book["product"] == PRODUCT)
    if book["period"] is None and book["started_at"] is None:
        return None
    period = book["period"]
    _require(type(period) is str and period in WINDOWS and period != FIRST)
    _, start, end = WINDOWS[period]
    when = checked_stamp(book["started_at"])
    _require(start + RELEASE_WAIT <= when < end and when <= current)
    return period, when


def validate(record, now, *, historical=False):
    """Verify one bounded issue, including the acquisition sequence and the issue clocks."""
    current = instant(now)
    _require(type(historical) is bool)
    _require(type(record) is dict and set(record) == {"projection", "sha256"})
    item = record["projection"]
    _require(type(item) is dict and record["sha256"] == digest(item))
    period = item["period"]
    _require(type(period) is str and period in WINDOWS)
    _, start, due = WINDOWS[period]
    checked = checked_stamp(item["checked_at"])
    reserved = item["reserved_at"]
    receipts = item["receipts"]
    levels = item["indices"]
    rates = changes(levels)
    expected = projection(period, reserved, receipts, levels, checked)
    _require(digest(expected) == record["sha256"])
    if period == FIRST:
        _require(reserved is None and record["sha256"] == INITIAL_DIGEST)
        earliest = start
        latest = due
        feeds = FEEDS + ("daily_table",)
    else:
        earliest = checked_stamp(reserved)
        _require(earliest >= start + RELEASE_WAIT)
        latest = min(due, earliest + ATTEMPT_LIMIT)
        feeds = FEEDS
    _require(type(receipts) is list and len(receipts) == len(feeds))
    last = earliest
    hashes = set()
    for name, receipt in zip(feeds, receipts):
        _require(type(receipt) is dict and set(receipt) == {"source", "at", "sha256"})
        _require(receipt["source"] == name and isinstance(receipt["sha256"], str)
                 and re.fullmatch("[0-9a-f]{64}", receipt["sha256"]))
        hashes.add(receipt["sha256"])
        received = checked_stamp(receipt["at"])
        _require(last <= received <= checked)
        last = received
    _require(len(hashes) == len(feeds) and checked < latest and checked <= current)
    if not historical and current >= due:
        raise ValueError("IPPI_OUTDATED")
    return dict(period=period, published_at=start, received_at=checked_stamp(receipts[1]["at"]),
                checked_at=checked, next_due_at=due, rates=rates)


def read_view(path, now):
    """Bind the on-screen rates and any download to the same checked file pair."""
    try:
        current = instant(now)
    except ValueError:
        raise ValueError("IPPI_TIME") from None
    slot = window(current)
    if slot is None:
        raise ValueError("IPPI_UNSCHEDULED")
    try:
        journal = path.with_name(JOURNAL)
        if not path.exists() or not journal.exists():
            raise ValueError("IPPI_MISSING")
        book, book_id = _issue(journal)
        record, version = _issue(path)
        view = validate(record, current)
        reservation = attempt(book, current)
        target = (None if view["period"] == FIRST else
                  (view["period"], checked_stamp(record["projection"]["reserved_at"])))
        _require(reservation == target and slot[0] == view["period"])
        _require(version is not None and book_id is not None
                 and _issue(journal)[1] == book_id and _issue(path)[1] == version)
        return dict(view, generation=(version, book_id))
    except (ValueError, KeyError, TypeError, OSError, AttributeError, OverflowError, RecursionError) as exc:
        if isinstance(exc, ValueError) and exc.args in (("IPPI_OUTDATED",), ("IPPI_MISSING",)):
            raise
        raise ValueError("IPPI_INVALID") from None
