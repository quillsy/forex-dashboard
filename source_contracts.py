"""Fail-closed contracts for FRED metadata checked against /fred/series.

Official metadata and titles verified 2026-09-07. No wildcard ID acceptance:
LRUNTTTTEZM156S, LRUNTTTTGBM156S, LRUNTTTTCHM156S and LRUNTTTTNZM156S
returned HTTP 400 and have no approved contract. Unknown or changed metadata
needs explicit review. Validity here does not establish observation freshness.

GDPC1 is a real level (SAAR): calculate YoY separately using matching quarters.
CPIAUCNS is an NSA price index: request/calculate pc1 separately, never score its
raw index as inflation. Source: https://fred.stlouisfed.org/docs/api/fred/series.html
"""


US_CPI_MISSING = "US-Jahresrate fehlt. Für Oktober 2025 liegt kein unbereinigter Verbraucherpreisindex vor."


def us_cpi_annual_error(observation, archive=None):
    """Check the US headline YoY field, never the monthly level or release calendar.

    BLS November 2025 CPI table 1, E7 and note. The October 2025 level
    is missing as the numerator in Oct 2025 and denominator in Oct 2026.
    An old-format observation may omit duplicate metadata, not contradict it.
    """
    from datetime import date
    from calendar import monthrange
    invalid = "US-Verbraucherpreisindex und Berichtsmonat widersprechen sich"
    if not isinstance(observation, dict):
        return invalid
    try:
        day = date.fromisoformat(observation.get("date"))
    except (ValueError, TypeError):
        return invalid
    period = day.isoformat()[:7]
    if period in ("2025-10", "2026-10"):
        return US_CPI_MISSING
    if (day.isoformat() != observation.get("date")
            or day.day not in (1, monthrange(day.year, day.month)[1])
            or observation.get("series_id") not in (None, "CPIAUCNS")
            or observation.get("bls_release_period") not in (None, period)
            or observation.get("reference_period") not in (None, period)
            or observation.get("frequency") not in (None, "monthly")
            or observation.get("seasonal_adjustment") not in (None, "NSA", "unadjusted")
            or observation.get("unit") not in (None, "annual percent change", "percent_yoy", "percent YoY")):
        return invalid
    if archive is not None:
        if not isinstance(archive, dict):
            return invalid
        for copy in (archive, archive.get("raw_values", {})):
            if (not isinstance(copy, dict)
                    or copy.get("cpi_series") not in (None, "CPIAUCNS")
                    or copy.get("cpi_dataset") not in (None, "CPIAUCNS")
                    or copy.get("cpi_frequency") not in (None, "monthly")
                    or copy.get("cpi_observation_date") not in (None, day.isoformat())):
                return invalid
    return None


def _contract(category, title, units, frequency, adjustment):
    return {"category": category, "title": title, "units": units,
            "frequency": frequency, "seasonal_adjustment": adjustment}


FRED_SERIES_CONTRACTS = {
    "UNRATE": _contract("Arbeitsmarkt", "Unemployment Rate", "Percent", "Monthly", "Seasonally Adjusted"),
    "GDPC1": _contract("GDP", "Real Gross Domestic Product", "Billions of Chained 2017 Dollars", "Quarterly", "Seasonally Adjusted Annual Rate"),
    "CPIAUCNS": _contract("Inflation", "Consumer Price Index for All Urban Consumers: All Items in U.S. City Average", "Index 1982-1984=100", "Monthly", "Not Seasonally Adjusted"),
    "DGS2": _contract("Geldpolitik", "Market Yield on U.S. Treasury Securities at 2-Year Constant Maturity, Quoted on an Investment Basis", "Percent", "Daily", "Not Seasonally Adjusted"),
}
for _code, _country in {"JP": "Japan", "CA": "Canada", "AU": "Australia"}.items():
    FRED_SERIES_CONTRACTS[f"LRUNTTTT{_code}M156S"] = _contract(
        "Arbeitsmarkt", f"Infra-Annual Labor Statistics: Unemployment Rate Total: 15 Years or over for {_country}",
        "Percent", "Monthly", "Seasonally Adjusted")
for _code, _country in {"JPN": "Japan", "CHE": "Switzerland", "CAN": "Canada", "AUS": "Australia", "NZL": "New Zealand"}.items():
    FRED_SERIES_CONTRACTS[f"{_code}GDPRQPSMEI"] = _contract(
        "GDP", f"National Accounts: GDP by Expenditure: Constant Prices: Gross Domestic Product: Total for {_country}",
        "Growth rate same period previous year", "Quarterly", "Seasonally Adjusted")


def validate_fred_metadata(payload, series_id, category):
    """Return bool for one exact original-unit /fred/series JSON response.

    Require the singular ``seriess`` API container; conflicting/duplicate rows,
    missing identity, wrong factor, frequency, unit or adjustment return False.
    This function never makes requests or includes provider payloads in errors.
    """
    if not isinstance(series_id, str) or not isinstance(category, str):
        return False
    contract = FRED_SERIES_CONTRACTS.get(series_id)
    if not contract or contract["category"] != category or not isinstance(payload, dict):
        return False
    rows = payload.get("seriess")
    if not isinstance(rows, list) or len(rows) != 1 or not isinstance(rows[0], dict):
        return False
    row = rows[0]
    if row.get("id") != series_id:
        return False
    if not all(row.get(field) == expected for field, expected in contract.items() if field != "category"):
        return False
    # Short labels are optional, but if supplied they must agree with full labels.
    expected_short = {
        "frequency_short": {"Daily": "D", "Monthly": "M", "Quarterly": "Q"}[contract["frequency"]],
        "seasonal_adjustment_short": {"Seasonally Adjusted": "SA", "Not Seasonally Adjusted": "NSA", "Seasonally Adjusted Annual Rate": "SAAR"}[contract["seasonal_adjustment"]],
    }
    return all(field not in row or row[field] == expected for field, expected in expected_short.items())


# Confirmed official releases: a successful mirror fetch cannot make an older
# reference period current again. These are minimum known periods, NOT a
# complete release calendar and never a substitute for ongoing source checks.
KNOWN_RELEASES = {
    ("AUD", "GDP"): {
        "period_start": "2026-04-01", "published_at": "2026-09-02T01:30:00+00:00",
        "label": "2026-Q2",
        "source": "https://www.abs.gov.au/statistics/economy/national-accounts/australian-national-accounts-national-income-expenditure-and-product/jun-2026",
    },
    ("AUD", "Arbeitsmarkt"): {
        "period_start": "2026-07-01", "published_at": "2026-08-20T01:30:00+00:00",
        "label": "2026-07",
        "source": "https://www.abs.gov.au/statistics/labour/employment-and-unemployment/labour-force-australia/jul-2026",
    },
}

# Only the publication date is evidenced for these releases. The guard becomes
# effective at this audit's observation time; do not invent publication times
# or use this audit as historical intraday knowledge.
KNOWN_RELEASES.update({
    ("JPY", "GDP"): {"period_start": "2026-04-01", "label": "2026-Q2",
        "release_date_known": "2026-08-17", "confirmed_at": "2026-09-08T09:39:42+00:00",
        "source": "https://www.esri.cao.go.jp/en/news/index.html"},
    ("JPY", "Arbeitsmarkt"): {"period_start": "2026-07-01", "label": "2026-07",
        "release_date_known": "2026-08-28", "confirmed_at": "2026-09-08T09:39:42+00:00",
        "source": "https://www.stat.go.jp/english/data/roudou/result.html"},
    ("CHF", "GDP"): {"period_start": "2026-04-01", "label": "2026-Q2",
        "release_date_known": "2026-09-03", "confirmed_at": "2026-09-08T09:39:42+00:00",
        "source": "https://www.seco.admin.ch/en/gross-domestic-product"},
})

KNOWN_RELEASES[("CAD", "Arbeitsmarkt")] = {
    "period_start": "2026-08-01", "label": "2026-08",
    "published_at": "2026-09-04T12:30:00+00:00",
    "source": "https://www150.statcan.gc.ca/n1/daily-quotidien/260904/dq260904a-eng.htm",
    "time_basis": "08:30 Eastern official rule; https://www.statcan.gc.ca/en/bcp/daily-key-data-tables",
}

# Exact fixed-EA21, total, seasonally adjusted unemployment observation read
# from une_rt_m on 2 October. This is an observation-time floor, not an
# invented publication hour or the calendar's changing-composition headline.
KNOWN_RELEASES[("EUR", "Arbeitsmarkt")] = {
    "period_start": "2026-08-01", "label": "2026-08 (EA21)",
    "confirmed_at": "2026-10-02T23:51:01.459554+00:00",
    "source": "https://ec.europa.eu/eurostat/api/dissemination/statistics/1.0/data/une_rt_m?freq=M&s_adj=SA&age=TOTAL&unit=PC_ACT&sex=T&geo=EA21&lang=EN&sinceTimePeriod=2025-01",
}

KNOWN_RELEASES[("USD", "Geldpolitik")] = {
    "period_start": "2026-09-04", "label": "2026-09-04",
    "confirmed_at": "2026-09-08T10:00:12+00:00",
    "source": "https://home.treasury.gov/resource-center/data-chart-center/interest-rates/pages/xml?data=daily_treasury_yield_curve&field_tdr_date_value_month=202609",
}

# Only same-definition, same-period disagreements belong here. Eurostat's fixed
# EA21 series and the changing-composition EA press release are distinct series,
# not conflicting sources. See HICP_RESOLUTION_2026_09.md for the correction.
KNOWN_SOURCE_CONFLICTS = {}

# The Bank of Canada's 2Y benchmark names CanDeal DNA as a joint source.
# BoC's general reuse permission excludes third-party content unless reuse is
# expressly allowed. Neither the BoC notes nor CanDeal's publication notice
# establishes permission for this public dashboard or its derived CORE score.
# Keep this availability hold until the exact use is licensed or a genuinely
# equivalent, rights-cleared series is verified. This does not change weights.
# https://www.bankofcanada.ca/rates/interest-rates/lookup-bond-yields/notes-on-canadian-bond-yields/
# https://www.bankofcanada.ca/terms/
# https://www.candeal.com/en/news/bank-canada-selects-candeal-data-analytics-dna-reference-pricing-service-its-pricing-source
PUBLIC_RIGHTS_HOLDS = {
    ("CAD", "Geldpolitik"):
        "2J-Rendite: öffentliche Weiterverwendung der CanDeal/BoC-Reihe nicht geklärt",
}


def publication_hold(currency, factor):
    """Source restrictions applied before collector I/O and at snapshot import."""
    if factor == "PMI":
        if currency in ("CHF", "NZD"):
            return "PMI: Nutzungsfreigabe für beide Original-Erhebungen noch nicht nachgewiesen"
        return "PMI: Anbieterfreigabe für automatisierten Abruf und öffentliche Nutzung fehlt"
    return PUBLIC_RIGHTS_HOLDS.get((currency, factor))


_LEGACY_PMI_HOLD = "PMI: Survey-Identität und öffentliche Nutzungsrechte noch nicht bestätigt"
_HOLD_FIELDS = frozenset(("factor", "validation", "reason", "last_attempt_at", "observation"))


def _hold_attempt_valid(value):
    """Only collector UTC timestamps, including the legacy Z spelling."""
    import re
    from datetime import datetime

    if not isinstance(value, str) or not re.fullmatch(
            r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}(?:\.[0-9]{1,6})?(?:Z|\+00:00)", value):
        return False
    try:
        datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return False
    return True


def held_factor_payload(currency, factor, record):
    """Reject data or free text in a factor subject to a publication hold.

    The collector writes an empty placeholder. Older PMI rows carried a monthly
    frequency and nullable fields. CAD policy rates live in a separate document.
    """
    hold = publication_hold(currency, factor)
    if not hold or not isinstance(record, dict):
        return False
    if (record.get("factor") not in (None, factor)
            or record.get("validation") not in (None, "UNVERIFIED", "SOURCE_UNAVAILABLE", "FAILED")
            or (record.get("last_attempt_at") is not None and not _hold_attempt_valid(record["last_attempt_at"]))
            or any(value is not None and key not in _HOLD_FIELDS for key, value in record.items())):
        return True
    observation = record.get("observation", {})
    if not isinstance(observation, dict):
        return True
    monthly = factor == "PMI" and observation.get("frequency") == "monthly"
    if any(value is not None and not (monthly and key == "frequency")
           for key, value in observation.items()):
        return True
    reason = record.get("reason")
    return reason not in (None, hold) and not (monthly and reason == _LEGACY_PMI_HOLD)


def held_pmi_payload(currency, record):
    """Compatibility for callers checking only the survey placeholder."""
    return held_factor_payload(currency, "PMI", record)


KNOWN_RELEASES[("CHF", "Inflation")] = {
    "period_start": "2026-08-01", "label": "2026-08 (HICP/HVPI)",
    "published_at": "2026-09-03T06:30:00+00:00",
    "source": "https://dam-api.bfs.admin.ch/hub/api/dam/assets/36835032/master",
}

# Eurostat confirms the *date*, not a publication hour, of the September 2026
# EA21 flash HICP. Midnight in Europe/Luxembourg is the conservative deadline:
# an August reading must not be requalified by a lagging API after that point.
# Keep earlier transitions when adding later dates: replacing the old floor
# would let a lagging old API period become eligible before the new deadline.
# https://ec.europa.eu/eurostat/en/web/products-euro-indicators/w/2-17092026-ap
SCHEDULED_RELEASES = {
    # BFS confirmed the planned SAKE Q3 release and this table on 12 October.
    # 08:30 Europe/Zurich = 07:30 UTC in November. This is a publication
    # deadline, not a promise of simultaneous CSV availability or a grace period.
    ("CHF", "Arbeitsmarkt"): {
        "previous_period": "2026-Q2",
        "minimum_period_start": "2026-07-01",
        "minimum_period_label": "2026-Q3",
        "requires_post_release_check": True,
        "release_date_known": "2026-11-12",
        "due_at": "2026-11-12T07:30:00+00:00",
        "next_due_precision": "publisher_correspondence_planned_time",
        "source": "https://www.bfs.admin.ch/asset/de/ts-x-03.03.01.03b",
    },
    ("EUR", "Inflation"): {
        "previous_period": "2026-08",
        "minimum_period_start": "2026-09-01",
        "release_date_known": "2026-10-02",
        "due_at": "2026-10-01T22:00:00+00:00",
        "next_due_precision": "date_only_start_of_EU_day",
        "following_releases": [{
            "previous_period": "2026-09",
            "minimum_period_start": "2026-10-01",
            "release_date_known": "2026-11-04",
            # Luxembourg is back on CET. This is a conservative local-day
            # deadline, not an evidenced publication hour or API delivery SLA.
            "due_at": "2026-11-03T23:00:00+00:00",
            "next_due_precision": "date_only_start_of_EU_day",
            "source": "https://ec.europa.eu/eurostat/en/web/products-euro-indicators/w/2-02102026-ap",
            "calendar_source": "https://ec.europa.eu/eurostat/news/release-calendar?start=1793574000000&type=dayGridWeek",
        }],
    },
}


def scheduled_releases(currency, factor):
    """Return every confirmed transition without discarding earlier floors."""
    first = SCHEDULED_RELEASES.get((currency, factor))
    return (first, *first.get("following_releases", ())) if first else ()


# The calendar's visible Europe/Luxembourg day headings and HTML data-date
# agree. The hidden accessibility text can be one day earlier. These dates
# concern the general releases, not guaranteed EA21 API arrival timestamps.
# Unlike scheduled_releases, they ONLY prevent stale months after the date.
# The 17 December HICP publication concerns November again, not a new month.
_EUROSTAT_DECEMBER = "https://ec.europa.eu/eurostat/news/release-calendar?start=1795993200000&type=listWeek"
_EUROSTAT_JANUARY = "https://ec.europa.eu/eurostat/news/release-calendar?start=1799017200000&type=listWeek"


def _month_floor(previous, minimum, local_day, calendar_url):
    from datetime import datetime, timezone
    from zoneinfo import ZoneInfo

    start = datetime.fromisoformat(local_day).replace(tzinfo=ZoneInfo("Europe/Luxembourg"))
    return {"previous_period": previous, "minimum_period_start": minimum + "-01",
            "release_date_known": local_day, "due_at": start.astimezone(timezone.utc).isoformat(),
            "next_due_precision": "date_only_start_of_EU_day", "source": calendar_url}


EUROSTAT_PERIOD_FLOORS = {
    ("EUR", "Inflation"): (
        _month_floor("2026-10", "2026-11", "2026-12-01", _EUROSTAT_DECEMBER),
        _month_floor("2026-11", "2026-12", "2027-01-06", _EUROSTAT_JANUARY),
    ),
    ("EUR", "Arbeitsmarkt"): (
        _month_floor("2026-09", "2026-10", "2026-12-02", _EUROSTAT_DECEMBER),
        _month_floor("2026-10", "2026-11", "2027-01-07", _EUROSTAT_JANUARY),
    ),
}


def eurostat_period_floors(currency, factor):
    """Conservative month transitions, ordered from earliest to latest."""
    return EUROSTAT_PERIOD_FLOORS.get((currency, factor), ())
