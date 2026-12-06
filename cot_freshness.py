"""Pure CFTC *scheduled* release checks; no fetches or publication observations.

Caller must obtain the HTML from the official CFTC ReleaseSchedule/index.htm.
A matching report date is evidence against the published plan, not proof of an
actual publication time, absence of revisions, or availability of every market.
"""
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta, timezone
from html.parser import HTMLParser
import math
import re
from zoneinfo import ZoneInfo


NEW_YORK = ZoneInfo("America/New_York")
_MONTHS = {name.lower(): number for number, name in enumerate(
    ("January", "February", "March", "April", "May", "June", "July", "August",
     "September", "October", "November", "December"), 1)}
_YEAR = re.compile(r"\b(20\d{2})\s+Release\s+Schedule\b", re.I)


def _aware(value):
    if not isinstance(value, datetime) or value.tzinfo is None:
        raise ValueError("An aware datetime is required")
    try:
        if value.utcoffset() is None or not math.isfinite(value.timestamp()):
            raise ValueError("Invalid datetime")
        return value.astimezone(timezone.utc)
    except (ValueError, TypeError, OverflowError, OSError):
        raise ValueError("Invalid datetime") from None


def _previous_tuesday(day):
    # Strictly earlier, including when a holiday moves a release to Tuesday.
    return day - timedelta(days=(day.weekday() - 1) % 7 or 7)


@dataclass(frozen=True)
class ReleaseCalendar:
    """Annual calendar tables and their planned NY 15:30 release instants.

    Structural checks cannot prove a table's trailing dates are complete.
    Expectations therefore also require an explicit following release anchor.
    """
    years: tuple[int, ...]
    releases: tuple[datetime, ...]

    def __post_init__(self):
        if (not self.years or tuple(sorted(set(self.years))) != self.years
                or any(type(year) is not int or not 2000 <= year <= 2099 for year in self.years)
                or self.years != tuple(range(self.years[0], self.years[-1] + 1))):
            raise ValueError("Calendar years must be consecutive and unique")
        normalized = tuple(_aware(value).astimezone(NEW_YORK) for value in self.releases)
        if not normalized or normalized != tuple(sorted(set(normalized))):
            raise ValueError("Calendar releases must be unique and ordered")
        if any(value.year not in self.years or value.time() != time(15, 30)
               or value.weekday() > 4 for value in normalized):
            raise ValueError("Invalid scheduled release")
        for year in self.years:
            entries = [value for value in normalized if value.year == year]
            if (not 50 <= len(entries) <= 54
                    or {value.month for value in entries} != set(range(1, 13))
                    or entries[0].day > 10 or entries[-1].day < 22):
                raise ValueError("Incomplete annual release calendar")
        expected = [_previous_tuesday(value.date()) for value in normalized]
        if any(later - earlier != timedelta(days=7)
               for earlier, later in zip(expected, expected[1:])):
            raise ValueError("Missing or ambiguous weekly as-of sequence")
        object.__setattr__(self, "releases", normalized)


@dataclass(frozen=True)
class ReleaseExpectation:
    status: str
    reason: str
    expected_as_of: date | None = None
    scheduled_release_at: datetime | None = None
    next_scheduled_release_at: datetime | None = None


class _ScheduleHTML(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.text = []
        self.heading = None
        self.heading_text = []
        self.year = None
        self.tables = []
        self.rows = None
        self.row = None
        self.cell = None
        self.depth = 0
        self.ignored = 0

    def handle_starttag(self, tag, attrs):
        if tag in ("script", "style"):
            self.ignored += 1
        if self.ignored:
            return
        if re.fullmatch(r"h[1-6]", tag):
            self.heading, self.heading_text = tag, []
        if tag == "table":
            self.depth += 1
            if self.depth > 1:
                raise ValueError("Nested schedule tables are not supported")
            self.rows = []
        elif self.depth and tag == "tr":
            if self.row is not None:
                raise ValueError("Malformed table row")
            self.row = []
        elif self.depth and tag in ("th", "td"):
            if self.row is None or self.cell is not None:
                raise ValueError("Malformed table cell")
            self.cell = []
        elif tag == "br" and self.cell is not None:
            self.cell.append(" ")

    def handle_endtag(self, tag):
        if tag in ("script", "style") and self.ignored:
            self.ignored -= 1
            return
        if self.ignored:
            return
        if tag == self.heading:
            match = _YEAR.search(" ".join(self.heading_text))
            # Clear on unrelated headings so an old year cannot leak forward.
            self.year = int(match[1]) if match else None
            self.heading = None
        if self.depth and tag in ("th", "td") and self.cell is not None:
            self.row.append(" ".join("".join(self.cell).split()))
            self.cell = None
        elif self.depth and tag == "tr":
            if self.cell is not None or self.row is None:
                raise ValueError("Malformed table row")
            self.rows.append(self.row)
            self.row = None
        elif tag == "table" and self.depth:
            if self.row is not None or self.cell is not None:
                raise ValueError("Malformed schedule table")
            self.tables.append((self.year, self.rows))
            self.depth = 0
            self.rows = None

    def handle_data(self, data):
        if self.ignored:
            return
        self.text.append(data)
        if self.heading is not None:
            self.heading_text.append(data)
        if self.cell is not None:
            self.cell.append(data)


def parse_cftc_release_calendar(html: str) -> ReleaseCalendar:
    """Parse structurally valid annual Month/Dates tables, or raise ValueError.

    HTML source identity is the caller's responsibility. Unexpected layouts,
    partial calendars, conflicting years and interior missing weeks are never
    replaced with inferred Fridays. Trailing completeness is not guaranteed by
    parsing: expected_cot_report additionally requires a following plan anchor.
    Asterisks permit documented holiday shifts.
    """
    if not isinstance(html, str) or not html.strip() or len(html) > 2_000_000:
        raise ValueError("Missing or oversized calendar HTML")
    parser = _ScheduleHTML()
    parser.feed(html)
    parser.close()
    text = " ".join(" ".join(parser.text).split()).lower()
    if (parser.depth or "commitments of traders" not in text
            or "eastern" not in text
            or not re.search(r"\b3:30\s*p\.?\s*m\.?", text)):
        raise ValueError("Unknown CFTC calendar format or release time")
    years, releases = [], []
    for year, rows in parser.tables:
        if not rows or [value.lower() for value in rows[0]] != ["month", "dates"]:
            continue
        if year is None or year in years:
            raise ValueError("Missing or ambiguous schedule year")
        if len(rows) != 13:
            raise ValueError("Annual calendar must contain all twelve months")
        years.append(year)
        for month, cells in enumerate(rows[1:], 1):
            if len(cells) < 2 or _MONTHS.get(cells[0].lower()) != month:
                raise ValueError("Missing, repeated or reordered month")
            raw = " ".join(cells[1:])
            pattern = r"(?<!\d)(\d{1,2})\s*(\*)?(?!\d)"
            tokens = list(re.finditer(pattern, raw))
            if not 3 <= len(tokens) <= 6 or re.sub(pattern, "", raw).strip(" ,;|\t\n"):
                raise ValueError("Unknown release-date cell")
            previous = 0
            for token in tokens:
                day = int(token[1])
                if day <= previous:
                    raise ValueError("Duplicate or unordered scheduled date")
                try:
                    value = datetime.combine(date(year, month, day), time(15, 30), NEW_YORK)
                except ValueError:
                    raise ValueError("Impossible scheduled date") from None
                if value.weekday() > 4 or (value.weekday() != 4 and not token[2]):
                    raise ValueError("Undocumented release-date shift")
                releases.append(value)
                previous = day
    return ReleaseCalendar(tuple(years), tuple(releases))


def expected_cot_report(calendar: ReleaseCalendar, *, now: datetime) -> ReleaseExpectation:
    """Return a due planned Tuesday bracketed by explicit release entries.

    Never extrapolate after the last listed release, even within its calendar
    year. A following annual table can provide the next explicit anchor.
    Neither planned instant establishes an actual publication time.
    """
    try:
        checked = _aware(now)
        if not isinstance(calendar, ReleaseCalendar):
            raise ValueError("Unknown calendar")
        if checked.astimezone(NEW_YORK).year not in calendar.years:
            raise ValueError("Calendar does not cover the current New York year")
        due = [value for value in calendar.releases if value <= checked]
        upcoming = next((value for value in calendar.releases if value > checked), None)
        if not due:
            return ReleaseExpectation("UNVERIFIED", "No preceding scheduled release in calendar",
                                      next_scheduled_release_at=upcoming)
        if upcoming is None:
            return ReleaseExpectation("UNVERIFIED", "No following scheduled release anchor in calendar")
        release = due[-1]
        return ReleaseExpectation("EXPECTED", "Expected from tentative CFTC schedule only",
                                  _previous_tuesday(release.date()), release, upcoming)
    except (ValueError, TypeError, OverflowError):
        return ReleaseExpectation("UNVERIFIED", "Invalid time or expired/unknown release calendar")


def check_cot_freshness(report_as_of: date | str, calendar: ReleaseCalendar, *,
                        now: datetime, fetched_at: datetime | None = None,
                        max_fetch_age: timedelta = timedelta(hours=1)) -> dict:
    """Compare a current-file date to the schedule with explicit fetch provenance.

    MATCHES_SCHEDULE is deliberately not called 'published' or 'latest verified'.
    A ten-day date tolerance or an old annual cache cannot satisfy this check.
    """
    result = {"status": "UNVERIFIED", "reason": "Calendar or fetch provenance unavailable",
              "expected_as_of": None, "scheduled_release_at": None,
              "next_scheduled_release_at": None, "actual_published_at": None,
              "publication_time_verified": False}
    expectation = expected_cot_report(calendar, now=now)
    for field in ("expected_as_of", "scheduled_release_at", "next_scheduled_release_at"):
        value = getattr(expectation, field)
        result[field] = value.isoformat() if value is not None else None
    if expectation.status != "EXPECTED":
        result["reason"] = expectation.reason
        return result
    try:
        if type(report_as_of) is str and re.fullmatch(r"\d{4}-\d{2}-\d{2}", report_as_of):
            report_as_of = date.fromisoformat(report_as_of)
        if type(report_as_of) is not date or report_as_of.weekday() != 1:
            raise ValueError("Invalid Tuesday as-of")
        checked = _aware(now)
        if report_as_of > expectation.expected_as_of:
            raise ValueError("As-of later than due scheduled report")
        if report_as_of < expectation.expected_as_of:
            result.update(status="STALE", reason="Report is older than the latest due scheduled Tuesday")
            return result
        if fetched_at is None:
            return result
        fetched = _aware(fetched_at)
        if (not isinstance(max_fetch_age, timedelta) or not timedelta(0) < max_fetch_age <= timedelta(hours=1)
                or fetched > checked):
            raise ValueError("Invalid fetch time or freshness policy")
        if fetched < expectation.scheduled_release_at:
            result.update(status="STALE", reason="Snapshot was fetched before the due planned release")
        elif checked - fetched > max_fetch_age:
            result.update(status="STALE", reason="Current-file snapshot exceeds freshness limit")
        else:
            result.update(status="MATCHES_SCHEDULE", reason="Freshly fetched as-of matches tentative schedule; actual publication time unverified")
    except (ValueError, TypeError, OverflowError):
        result.update(status="INVALID", reason="Invalid report date, fetch timestamp or freshness policy")
    return result
