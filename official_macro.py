"""Keyless Eurostat live observations; never an as-of historical data service.

Definitions: https://ec.europa.eu/eurostat/cache/metadata/en/une_rt_m_esms.htm
and https://ec.europa.eu/eurostat/cache/metadata/en/namq_10_gdp_esms.htm
API: https://ec.europa.eu/eurostat/web/user-guides/data-browser/api-data-access/api-detailed-guidelines/api-statistics
EA21 is the current euro area (from 2026). API dataset update times are NOT
individual release dates. Their absence is deliberately represented by None.
"""
import calendar
import math
import re
from datetime import datetime, timezone

import requests

EUROSTAT_BASE = "https://ec.europa.eu/eurostat/api/dissemination/statistics/1.0/data/"
EUROSTAT_SPECS = {
    "Arbeitsmarkt": {
        "dataset": "une_rt_m",
        "filters": {"freq": "M", "s_adj": "SA", "age": "TOTAL", "unit": "PC_ACT", "sex": "T", "geo": "EA21"},
    },
    "GDP": {
        "dataset": "namq_10_gdp",
        "filters": {"freq": "Q", "unit": "CLV_PCH_SM", "s_adj": "SCA", "na_item": "B1GQ", "geo": "EA21"},
    },
}

# Both current UNE_RT_M and NAMQ_10_GDP structures reference OBS_FLAG 1.39.
# Codes are complete strings, not arbitrary combinations of their letters.
# https://ec.europa.eu/eurostat/api/dissemination/sdmx/2.1/codelist/ESTAT/OBS_FLAG/?compressed=false&format=TSV&lang=en
EUROSTAT_OBS_FLAGS = frozenset(
    "b bd bde bdep bdf bdn bdp bdu be bep bf bn bp bpu bu "
    "d de dep df dn dp dpu du e ep f n p pu u "
    "bdip bdi bdm bip bi bm dip di dm ip i m".split()
)
# Recognize missing/confidential markers only to retain empty historical cells.
# They must never authorize a numeric observation. CONF_STATUS 1.2 is C/N/P;
# c/z are legacy markers; ':' is the special not-available value.
# https://ec.europa.eu/eurostat/de/data/database
EUROSTAT_EMPTY_FLAGS = frozenset(("c", ":", "z", "C", "N", "P"))


def _eurostat_statuses(payload, cube_size):
    """Validate every status cell before observation selection.

    JSON-stat 2.0 permits string broadcasts, dense string/null arrays and
    sparse string objects. Its deprecated singleton string array is also a
    broadcast, never a status for position zero alone.
    https://json-stat.org/full/#status
    https://json-stat.org/format/schema/2.0/dataset.json
    """
    raw = payload.get("status", {})
    if isinstance(raw, str):
        statuses = [raw] * cube_size
        supplied = [raw]
    elif isinstance(raw, list):
        if len(raw) == 1 and cube_size != 1 and isinstance(raw[0], str):
            statuses = raw * cube_size
        elif len(raw) == cube_size:
            statuses = list(raw)
        else:
            raise ValueError("Invalid observation status shape")
        supplied = raw
        if any(status is not None and not isinstance(status, str) for status in supplied):
            raise ValueError("Invalid observation status type")
    elif isinstance(raw, dict):
        positions = {str(pos) for pos in range(cube_size)}
        if any(key not in positions for key in raw):
            raise ValueError("Invalid observation status positions")
        if any(not isinstance(status, str) for status in raw.values()):
            raise ValueError("Invalid observation status type")
        statuses = [raw.get(str(pos)) for pos in range(cube_size)]
        supplied = raw.values()
    else:
        raise ValueError("Invalid observation status type")
    if any(status not in (None, "") and status not in EUROSTAT_OBS_FLAGS
           and status not in EUROSTAT_EMPTY_FLAGS for status in supplied):
        raise ValueError("Unknown observation status")
    return statuses


_ABS_SERIES_NOTICES = {
    "csv_format": "Die ABS-Tabelle ist unlesbar oder enthält unvollständige Zeilen.",
    "csv_duplicate": "Die ABS-Tabelle enthält doppelte Spalten.",
    "csv_missing": "In der ABS-Tabelle fehlen Pflichtspalten.",
    "csv_extra": "Die ABS-Tabelle enthält noch nicht geprüfte Zusatzspalten.",
    "csv_metadata": "Reihenkennung und Ausgabedatum der ABS-Tabelle sind noch nicht zugeordnet.",
    "csv_id": "Die zusätzliche Reihenkennung der ABS-Tabelle ist noch nicht zugeordnet.",
    "csv_vintage": "Das zusätzliche Ausgabedatum der ABS-Tabelle ist noch nicht zugeordnet.",
    "csv_key": "Die ABS-Reihe entspricht nicht der vorgesehenen Abgrenzung.",
    "csv_unit": "Einheit oder Skalierung der ABS-Reihe weicht ab.",
    "csv_period": "Ein ABS-Zeitraum ist ungültig, doppelt oder noch nicht abgeschlossen.",
    "csv_number": "In der ABS-Reihe fehlt ein gültiger Zahlenwert.",
    "csv_precision": "Ein ABS-Wert lässt sich nicht verlustfrei speichern.",
    "csv_status": "Die ABS-Reihe enthält einen ungeklärten Beobachtungsstatus.",
    "csv_range": "Ein ABS-Wert liegt außerhalb des geprüften Bereichs.",
    "csv_empty": "Die ABS-Tabelle enthält keine Beobachtungen.",
    "csv_prior": "Der ABS-Reihe fehlt das passende Vorjahresquartal.",
    "csv_growth": "Die berechnete BIP-Jahresrate liegt außerhalb des geprüften Bereichs.",
    "csv_response": "Keine vollständige Antwort der vorgesehenen ABS-Datenquelle bestätigt.",
}


ABS_DIAGNOSTICS = {
    **{key: ("Invalid ABS series", label) for key, label in _ABS_SERIES_NOTICES.items()},
    "page_response": ("Invalid ABS release response", "Die Antwort der ABS-Veröffentlichungsseite ist nicht bestätigt."),
    "clock": ("Invalid ABS clock", "Die ABS-Prüfzeit ist nicht bestätigt."),
    "series": ("Invalid ABS series", "Die ABS-Datenreihe hat die Inhaltsprüfung nicht bestanden."),
    "series_newer": ("ABS API lags or conflicts with latest official release",
                     "Die ABS-Datenreihe nennt einen neueren Zeitraum als die Veröffentlichungsseite."),
    "page_newer": ("ABS API lags or conflicts with latest official release",
                   "Die ABS-Veröffentlichungsseite nennt einen neueren Zeitraum als die Datenreihe."),
    "page": ("Invalid ABS publication", "Die Angaben zur ABS-Veröffentlichung sind nicht eindeutig bestätigt."),
    "due": ("Scheduled ABS release not yet confirmed", "Die nächste ABS-Ausgabe ist fällig und noch nicht bestätigt."),
    "changed": ("ABS reading not confirmed", "Der Abgleich mit dem letzten ABS-Stand ist nicht möglich. Die Veröffentlichungsseite ist nicht erreichbar."),
    "inputs": ("ABS levels not confirmed", "Die ABS-Veröffentlichungsseite ist nicht erreichbar. Die beiden BIP-Quartalswerte können nicht mit der letzten Ausgabe abgeglichen werden."),
    "paused": ("ABS release page skipped", "Lokale Abrufpause für die ABS-Veröffentlichungsseite. Die Ausgabe bleibt unbestätigt."),
}


def _utc_now(now=None):
    now = now or datetime.now(timezone.utc)
    if now.tzinfo is None:
        raise ValueError("A timezone-aware check time is required")
    return now.astimezone(timezone.utc)


def _category_index(category):
    index = category.get("index")
    if isinstance(index, list):
        if len(set(index)) != len(index):
            raise ValueError("Duplicate categories")
        index = {name: pos for pos, name in enumerate(index)}
    if not isinstance(index, dict) or any(type(pos) is not int for pos in index.values()):
        raise ValueError("Invalid category index")
    if sorted(index.values()) != list(range(len(index))):
        raise ValueError("Conflicting category positions")
    return index


def _period_end(period, frequency):
    pattern = r"(\d{4})-(\d{2})" if frequency == "M" else r"(\d{4})-Q([1-4])"
    match = re.fullmatch(pattern, period)
    if not match:
        raise ValueError("Invalid reference period")
    year, subperiod = map(int, match.groups())
    month = subperiod if frequency == "M" else subperiod * 3
    return datetime(year, month, calendar.monthrange(year, month)[1], tzinfo=timezone.utc).date()


def parse_eurostat_observation(payload, category, *, now=None, geo="EA21"):
    """Return latest valid observation dict, or None when the selected series is empty.

    Rejects mismatched dimensions, wrong units, duplicate positions, future and
    non-finite values. Sparse null periods are not treated as new releases.
    Provisional/estimated official observations retain their provider status.
    """
    checked = _utc_now(now)
    spec = EUROSTAT_SPECS[category]
    if geo != "EA21" and not (geo == "CH" and category == "GDP"):
        raise ValueError("Eurostat geography not approved for factor")
    filters = dict(spec["filters"], geo=geo)
    if not isinstance(payload, dict) or payload.get("class") != "dataset" or payload.get("source") != "ESTAT":
        raise ValueError("Not a Eurostat dataset")
    if payload.get("extension", {}).get("id", "").lower() != spec["dataset"]:
        raise ValueError("Wrong dataset")
    if geo == "CH":
        # EFTA GDP is covered by Eurostat reuse terms, but third-party content
        # is excluded. Require the explicit source institution supplied by API.
        annotations = payload.get("extension", {}).get("annotation", [])
        institutions = [a.get("text") for a in annotations if isinstance(a, dict) and a.get("type") == "SOURCE_INSTITUTIONS"]
        if institutions != ["Eurostat"]:
            raise ValueError("Eurostat source institution not confirmed")
    ids, sizes = payload.get("id", []), payload.get("size", [])
    if (not isinstance(ids, list) or not isinstance(sizes, list)
            or any(not isinstance(name, str) for name in ids)
            or any(type(size) is not int or size < 0 for size in sizes)
            or len(ids) != len(set(ids)) or set(ids) != set(filters) | {"time"}
            or len(ids) != len(sizes)):
        raise ValueError("Ambiguous dimensions")
    dimensions = payload.get("dimension", {})
    for dimension, expected in filters.items():
        index = _category_index(dimensions[dimension]["category"])
        if index != {expected: 0} or sizes[ids.index(dimension)] != 1:
            raise ValueError("Wrong series dimension: " + dimension)
    times = _category_index(dimensions["time"]["category"])
    if sizes[ids.index("time")] != len(times):
        raise ValueError("Time dimension mismatch")
    values = payload.get("value", {})
    if isinstance(values, list):
        if len(values) != len(times):
            raise ValueError("Value shape mismatch")
        values = {str(pos): value for pos, value in enumerate(values)}
    if not isinstance(values, dict) or any(key not in {str(i) for i in range(len(times))} for key in values):
        raise ValueError("Invalid observation positions")
    statuses = _eurostat_statuses(payload, math.prod(sizes))
    observations = []
    for period, pos in times.items():
        date = _period_end(period, filters["freq"])
        raw = values.get(str(pos))
        if raw is None:
            continue
        if isinstance(raw, bool) or not isinstance(raw, (int, float)) or not math.isfinite(raw):
            raise ValueError("Invalid observation value")
        if date > checked.date():
            raise ValueError("Future reference period")
        if category == "Arbeitsmarkt" and not 0 <= raw <= 100:
            raise ValueError("Invalid unemployment percentage")
        if category == "GDP" and not -100 <= raw <= 200:
            raise ValueError("Invalid GDP growth")
        status = statuses[pos]
        if status in EUROSTAT_EMPTY_FLAGS or (status and "m" in status):
            raise ValueError("Confidential or unavailable observation")
        if status and "f" in status:
            raise ValueError("Forecast is not an observed macro value")
        observations.append((date, period, float(raw), status))
    if not observations:
        return None
    date, period, value, status = max(observations)
    return {
        "value": value, "reference_period": period, "date": date.isoformat(),
        "source": "Eurostat", "source_url": EUROSTAT_BASE + spec["dataset"],
        "series_id": spec["dataset"] + ":" + ".".join(filters.values()),
        "frequency": filters["freq"], "unit": filters["unit"],
        "seasonal_adjustment": filters["s_adj"], "geography": geo,
        "checked_at": checked.isoformat(), "published_at": None,
        "provider_status": status,
    }


def fetch_eurostat_observation(category, *, now=None, session=None, geo="EA21"):
    """Fetch a current EUR factor or Swiss GDP with one bounded public request.

    ``now`` is an injectable clock for testing, not a historical as-of query.
    Requests and validation failures propagate; callers must preserve a verified
    prior value without falsely refreshing its checked_at timestamp.
    """
    checked = _utc_now(now)
    spec = EUROSTAT_SPECS[category]
    if geo != "EA21" and not (geo == "CH" and category == "GDP"):
        raise ValueError("Eurostat geography not approved for factor")
    params = dict(spec["filters"], geo=geo, lang="EN", sinceTimePeriod=f"{checked.year - 1}-01" if category == "Arbeitsmarkt" else f"{checked.year - 1}-Q1")
    response = (session or requests).get(EUROSTAT_BASE + spec["dataset"], params=params, timeout=20)
    response.raise_for_status()
    return parse_eurostat_observation(response.json(), category, now=checked, geo=geo)


# ABS Data API is keyless. Definitions verified from the two dataflow codelists.
# Reuse: https://www.abs.gov.au/website-privacy-copyright-and-disclaimer (CC BY 4.0).
ABS_BASE = 'https://data.api.abs.gov.au/rest/data/'
ABS_SPECS = {
    'Arbeitsmarkt': {
        'flow': 'LF', 'key': 'M13.3.1599.20.AUS.M',
        'dimensions': {'MEASURE': 'M13', 'SEX': '3', 'AGE': '1599', 'TSEST': '20', 'REGION': 'AUS', 'FREQ': 'M'},
        'unit': 'PCT', 'multiplier': '0',
        'release': 'https://www.abs.gov.au/statistics/labour/employment-and-unemployment/labour-force-australia/latest-release',
        'title': 'Labour Force, Australia',
    },
    'GDP': {
        'flow': 'ANA_AGG', 'key': 'M1.GPM.20.AUS.Q',
        'dimensions': {'MEASURE': 'M1', 'DATA_ITEM': 'GPM', 'TSEST': '20', 'REGION': 'AUS', 'FREQ': 'Q'},
        'unit': 'AUD', 'multiplier': '6',
        'release': 'https://www.abs.gov.au/statistics/economy/national-accounts/australian-national-accounts-national-income-expenditure-and-product/latest-release',
        'title': 'Australian National Accounts: National Income, Expenditure and Product',
    },
}


def parse_abs_observation(content, category, *, now=None):
    """Validate a single exact ABS CSV series; GDP levels become matching-quarter YoY.

    Rows may be unordered. Missing/nonfinite latest rows must never fall back to
    an older observation. All supplied rows must satisfy the same unit contract.
    """
    import csv
    import io
    checked, spec = _utc_now(now), ABS_SPECS[category]
    reader = csv.DictReader(io.StringIO(content.lstrip('\ufeff')))
    required = {'DATAFLOW', 'TIME_PERIOD', 'OBS_VALUE', 'UNIT_MEASURE', 'UNIT_MULT', 'OBS_STATUS'} | set(spec['dimensions'])
    fields = reader.fieldnames or []
    if len(fields) != len(set(fields)) or not required <= set(fields):
        raise ValueError('Invalid ABS CSV columns')
    rows = {}
    for row in reader:
        if None in row or any(value is None for value in row.values()):
            raise ValueError('Malformed ABS CSV row')
        if row['DATAFLOW'] != f"ABS:{spec['flow']}(1.0.0)" or any(row[k] != v for k, v in spec['dimensions'].items()):
            raise ValueError('Wrong ABS series')
        if row['UNIT_MEASURE'] != spec['unit'] or row['UNIT_MULT'] != spec['multiplier']:
            raise ValueError('Wrong ABS unit')
        period = row['TIME_PERIOD']
        end = _period_end(period, spec['dimensions']['FREQ'])
        if end > checked.date() or period in rows:
            raise ValueError('Future or duplicate ABS period')
        try:
            value = float(row['OBS_VALUE'])
        except (ValueError, TypeError):
            raise ValueError('Missing ABS observation') from None
        if not math.isfinite(value) or row['OBS_STATUS'] not in ('', 'p', 'r'):
            raise ValueError('Invalid ABS observation')
        if (category == 'Arbeitsmarkt' and not 0 <= value <= 100) or (category == 'GDP' and value <= 0):
            raise ValueError('Out of range ABS observation')
        rows[period] = (end, value, row['OBS_STATUS'])
    if not rows:
        raise ValueError('Empty ABS series')
    period = max(rows)
    end, value, status = rows[period]
    if category == 'GDP':
        prior_period = str(int(period[:4]) - 1) + period[4:]
        if prior_period not in rows:
            raise ValueError('Missing matching ABS prior-year quarter')
        value = 100 * (value / rows[prior_period][1] - 1)
        if not -100 <= value <= 200:
            raise ValueError('Out of range ABS GDP growth')
        status = 'p' if 'p' in (status, rows[prior_period][2]) else status or rows[prior_period][2]
    return {
        'value': value, 'reference_period': period, 'date': end.isoformat(),
        'source': 'ABS', 'source_url': ABS_BASE + spec['flow'] + '/' + spec['key'],
        'series_id': spec['flow'] + ':' + spec['key'],
        'frequency': spec['dimensions']['FREQ'],
        'unit': 'percent YoY' if category == 'GDP' else 'percent of labour force',
        'seasonal_adjustment': 'SA', 'geography': 'AUS',
        'checked_at': checked.isoformat(), 'published_at': None, 'next_due_at': None,
        'provider_status': status or None,
        'reuse_terms': 'https://www.abs.gov.au/website-privacy-copyright-and-disclaimer',
        'transformation': '100 * (current / matching prior-year quarter - 1)' if category == 'GDP' else 'none',
    }


def _abs_schedule_time(html, category, release_date, reference_period):
    """Accept an exact due time only when the ABS series calendar agrees."""
    from bs4 import BeautifulSoup
    from datetime import timedelta
    soup = BeautifulSoup(html, 'html.parser')
    spec = ABS_SPECS[category]
    heading = soup.find('h1')
    if not heading or heading.get_text(' ', strip=True) != spec['title']:
        return None
    if category == 'Arbeitsmarkt':
        year, month = map(int, reference_period.split('-'))
        year, month = (year + 1, 1) if month == 12 else (year, month + 1)
    else:
        year, quarter = int(reference_period[:4]), int(reference_period[-1])
        year, month = (year + 1, 3) if quarter == 4 else (year, (quarter + 1) * 3)
    expected_label = f"{spec['title']}, {datetime(year, month, 1):%B %Y}"
    matches = []
    for row in soup.select('.view-content .views-row'):
        if not row.get_text(' ', strip=True).startswith(expected_label + ' Release date'):
            continue
        time = row.select_one('time.datetime[datetime]')
        if time is None:
            continue
        visible = re.fullmatch(r'(\d{1,2}/\d{1,2}/\d{4}) (\d{1,2}:\d{2}[ap]m) (AEST|AEDT)',
                               time.get_text(' ', strip=True))
        if visible is None:
            continue
        try:
            local = datetime.strptime(visible[1] + ' ' + visible[2], '%d/%m/%Y %I:%M%p').replace(
                tzinfo=timezone(timedelta(hours=10 if visible[3] == 'AEST' else 11)))
            declared = datetime.fromisoformat(time['datetime'].replace('Z', '+00:00'))
        except ValueError:
            continue
        if local.date() != release_date:
            continue
        if declared.tzinfo is None or declared.astimezone(timezone.utc) != local.astimezone(timezone.utc):
            return None
        matches.append(declared.astimezone(timezone.utc))
    return matches[0] if len(matches) == 1 else None


def _abs_release_metadata(html, category, observation, checked, schedule_html=None):
    """Require API period to match the independently fetched official release.

    The matching ABS series calendar provides the exact future due time. If it
    cannot be validated, retain the conservative date-only blocking deadline.
    Hourly checks remain mandatory independently of the deadline.
    """
    from bs4 import BeautifulSoup
    from datetime import timedelta
    soup = BeautifulSoup(html, 'html.parser')
    spec = ABS_SPECS[category]
    heading = soup.find('h1')
    if not heading or heading.get_text(' ', strip=True) != spec['title']:
        raise ValueError('Wrong ABS release page')
    refs = soup.select('.field--name-field-abs-reference-period .field__item')
    if len(refs) != 1:
        raise ValueError('Missing ABS reference period')
    try:
        reference = datetime.strptime(refs[0].get_text(' ', strip=True), '%B %Y')
    except ValueError:
        raise ValueError('Invalid ABS release reference') from None
    if category == 'GDP' and reference.month % 3:
        raise ValueError('Invalid ABS release quarter')
    period = reference.strftime('%Y-%m') if category == 'Arbeitsmarkt' else f'{reference.year}-Q{reference.month // 3}'
    if observation['reference_period'] != period:
        raise ValueError('ABS API lags or conflicts with latest official release')
    publication = None
    release_date = None
    dates = soup.select('.logged-user-only.field--name-field-abs-release-date .field__item')
    if len(dates) > 1:
        raise ValueError('Ambiguous ABS publication time')
    if dates:
        value = dates[0].get_text(' ', strip=True)
        match = re.fullmatch(r'(\d{1,2}/\d{1,2}/\d{4}) (\d{1,2}:\d{2}[ap]m) (AEST|AEDT)', value)
        if not match:
            raise ValueError('Unrecognised ABS publication time')
        publication = datetime.strptime(match[1] + ' ' + match[2], '%d/%m/%Y %I:%M%p').replace(
            tzinfo=timezone(timedelta(hours=10 if match[3] == 'AEST' else 11))).astimezone(timezone.utc)
        release_date = datetime.strptime(match[1], '%d/%m/%Y').date()
        if publication > checked or publication.date() < _period_end(period, observation['frequency']):
            raise ValueError('Future or inconsistent ABS publication')
    else:
        # Date-only official release is valid metadata, but not an exact timestamp.
        release = soup.select('#release-date-section .field--name-dynamic-twig-fieldnode-release-or-orig-publish .field__item')
        if len(release) != 1:
            raise ValueError('Missing ABS publication date')
        release_date = datetime.strptime(release[0].get_text(strip=True), '%d/%m/%Y').date()
        if release_date > checked.date() or release_date < _period_end(period, observation['frequency']):
            raise ValueError('Future or inconsistent ABS publication date')
    next_dates = []
    for item in soup.select('li.future-release'):
        match = re.search(r'Next Release (\d{1,2}/\d{1,2}/\d{4})', item.get_text(' ', strip=True))
        if match:
            next_dates.append(datetime.strptime(match[1], '%d/%m/%Y').date())
    next_date = min(next_dates) if next_dates else None
    scheduled = (_abs_schedule_time(schedule_html, category, next_date, observation['reference_period'])
                 if next_date and schedule_html else None)
    # An unconfirmed release is due at its verified time, or conservatively at
    # the start of the Australian date when the exact time is unknown.
    from zoneinfo import ZoneInfo
    australian_today = checked.astimezone(ZoneInfo('Australia/Sydney')).date()
    if next_date and (scheduled <= checked if scheduled else next_date <= australian_today):
        raise ValueError('Scheduled ABS release not yet confirmed')
    next_due = scheduled or (datetime.combine(next_date, datetime.min.time(), tzinfo=ZoneInfo('Australia/Sydney'))
                             .astimezone(timezone.utc) if next_date else None)
    return {'published_at': publication.isoformat() if publication else None,
            'release_date_known': release_date.isoformat() if release_date else None,
            'next_release_date': next_date.isoformat() if next_date else None,
            'next_due_at': next_due.isoformat() if next_due else None,
            'next_due_precision': ('official_scheduled_time' if scheduled else 'date_only_start_of_AU_day') if next_due else None,
            'needs_hourly_check': True, 'release_url': spec['release']}


def fetch_abs_observation(category, *, now=None, session=None):
    """Keyless exact CSV, official release, and series calendar checks.

    No process cache: callers must recheck at least hourly. Series or release
    failures propagate; a calendar failure uses the conservative date-only
    deadline without promoting an old observation's checked_at timestamp.
    """
    checked, spec = _utc_now(now), ABS_SPECS[category]
    client = session or requests
    start = f'{checked.year - 2}-Q1' if category == 'GDP' else f'{checked.year - 1}-01'
    response = client.get(ABS_BASE + spec['flow'] + '/' + spec['key'],
                          params={'startPeriod': start, 'format': 'csv'}, timeout=20)
    response.raise_for_status()
    observation = parse_abs_observation(response.text, category, now=checked)
    release = client.get(spec['release'], timeout=20)
    release.raise_for_status()
    schedule_html = None
    try:
        schedule = client.get(spec['release'].removesuffix('/latest-release'), timeout=20)
        schedule.raise_for_status()
        schedule_html = schedule.text
    except requests.RequestException:
        # The existing date-only deadline remains safe when the calendar fails.
        pass
    observation.update(_abs_release_metadata(release.text, category, observation, checked, schedule_html))
    observation['frequency'] = 'monthly' if category == 'Arbeitsmarkt' else 'quarterly'
    return observation


STATCAN_BASE = 'https://www150.statcan.gc.ca/t1/wds/rest/'
STATCAN_LABOUR_COORD = '1.7.1.1.1.1.0.0.0.0'
STATCAN_LABOUR_TITLE = 'Canada;Unemployment rate;Total - Gender;15 years and over;Estimate;Seasonally adjusted'


def _statcan_response_json(response, client):
    """Distinguish StatCan's official HTTP-200 outage page from bad WDS JSON.

    Only the exact public outage notice is a source failure. Unknown HTML or
    malformed JSON remains a contract failure, so it cannot keep a prior value.
    """
    if response.status_code != 200:
        raise ValueError('STATCAN_INVALID_HTTP_STATUS')
    from collections.abc import Mapping
    headers = getattr(response, 'headers', None)
    content_type = headers.get('Content-Type', '') if isinstance(headers, Mapping) else ''
    body = getattr(response, 'text', None)
    if isinstance(content_type, str) and content_type.split(';', 1)[0].strip().lower() == 'text/html' and isinstance(body, str):
        title = re.search(r'<title\b[^>]*>(.*?)</title\s*>', body[:8192], re.I | re.S)
        normalized = re.sub(r'\s+', ' ', title.group(1)).strip().lower() if title else ''
        if normalized.startswith("statistics canada - we're sorry! the website is currently unavailable"):
            mark = getattr(client, 'note_official_outage', None)
            if callable(mark):
                mark('www150.statcan.gc.ca')
            raise requests.RequestException('STATCAN_OFFICIAL_OUTAGE')
    return response.json()


def _statcan_object(payload):
    if (not isinstance(payload, list) or len(payload) != 1 or not isinstance(payload[0], dict)
            or payload[0].get('status') != 'SUCCESS'):
        raise ValueError('Unsuccessful or ambiguous StatCan response')
    item = payload[0].get('object')
    if not isinstance(item, dict) or type(item.get('responseStatusCode')) is not int or item['responseStatusCode'] != 0:
        raise ValueError('Invalid StatCan response')
    return item


def _statcan_publication_time(raw):
    """Convert a WDS Toronto wall time only when it has one real UTC instant."""
    from zoneinfo import ZoneInfo
    if not isinstance(raw, str) or not re.fullmatch(r'\d{4}-\d{2}-\d{2}T\d{2}:\d{2}', raw):
        raise ValueError('Invalid StatCan release time')
    local = datetime.strptime(raw, '%Y-%m-%dT%H:%M')
    zone = ZoneInfo('America/Toronto')
    instants = set()
    for fold in (0, 1):
        candidate = local.replace(tzinfo=zone, fold=fold).astimezone(timezone.utc)
        if candidate.astimezone(zone).replace(tzinfo=None) == local:
            instants.add(candidate)
    if len(instants) != 1:
        raise ValueError('Invalid or ambiguous StatCan release time')
    return next(iter(instants))


STATCAN_CPI_COORD = '2.2.0.0.0.0.0.0.0.0'
STATCAN_CPI_TITLE = 'Canada;All-items'


def statcan_cpi_next_due(period):
    """Additional release deadline, never a replacement for hourly checking.

    Official 2026-2027 major economic release calendar, checked 2026-10-03:
    https://www150.statcan.gc.ca/n1/release-diffusion/2026-eng.pdf
    2027-2028 CPI and LFS schedules, checked 2027-01-02, pp. 1-2 and 4-6:
    https://www150.statcan.gc.ca/n1/release-diffusion/2027-eng.pdf
    The Daily publishes at 08:30 Eastern (America/Toronto):
    https://www150.statcan.gc.ca/n1/dai-quo/cal2-eng.htm
    Keys identify the latest observation; dates release the following month.
    Dates can change. Unknown calendar periods retain the hourly requirement.
    """
    release_days = {
        '2025-11': '2026-01-19', '2025-12': '2026-02-17',
        '2026-01': '2026-03-16', '2026-02': '2026-04-20',
        '2026-03': '2026-05-19', '2026-04': '2026-06-22',
        '2026-05': '2026-07-20', '2026-06': '2026-08-17',
        '2026-07': '2026-09-14', '2026-08': '2026-10-19',
        '2026-09': '2026-11-16', '2026-10': '2026-12-14',
        '2026-11': '2027-01-18', '2026-12': '2027-02-16',
        '2027-01': '2027-03-15', '2027-02': '2027-04-19',
        '2027-03': '2027-05-17', '2027-04': '2027-06-21',
        '2027-05': '2027-07-19', '2027-06': '2027-08-16',
        '2027-07': '2027-09-20', '2027-08': '2027-10-18',
        '2027-09': '2027-11-15', '2027-10': '2027-12-20',
        '2027-11': '2028-01-17', '2027-12': '2028-02-14',
        '2028-01': '2028-03-20',
    }
    day = release_days.get(period)
    return _statcan_publication_time(day + 'T08:30') if day is not None else None


def validate_statcan_cpi(series_payload, data_payload, cube_payload, *, now=None, require_current=True):
    """Validate the original monthly NSA CPI index before the existing YoY path.

    WDS code meanings: https://www.statcan.gc.ca/en/developers/wds/user-guide
    Preserve p/r symbols. Non-normal, suppressed or unknown status codes do
    not qualify. releaseTime is the current publication/revision, not a PIT
    vintage guarantee. No scaling or annual-rate transformation is added.
    Historical 300-month loaders disable only the additional current-release
    deadline; all series, period, status and publication checks remain intact.
    """
    checked = _utc_now(now)
    series, data, cube = map(_statcan_object, (series_payload, data_payload, cube_payload))
    for item in (series, data):
        expected = {'productId': 18100004, 'vectorId': 41690973, 'coordinate': STATCAN_CPI_COORD}
        if any(type(item.get(k)) is not type(v) or item[k] != v for k, v in expected.items()):
            raise ValueError('STATCAN_CPI_SERIES_MISMATCH')
    expected = {'SeriesTitleEn': STATCAN_CPI_TITLE, 'memberUomCode': 17,
                'frequencyCode': 6, 'scalarFactorCode': 0, 'decimals': 1, 'terminated': 0}
    if any(type(series.get(k)) is not type(v) or series[k] != v for k, v in expected.items()):
        raise ValueError('STATCAN_CPI_METADATA_MISMATCH')
    if (cube.get('productId') != '18100004' or type(cube.get('frequencyCode')) is not int
            or cube['frequencyCode'] != 6 or cube.get('archiveStatusCode') != '2'
            or cube.get('cubeTitleEn') != 'Consumer Price Index, monthly, not seasonally adjusted'):
        raise ValueError('STATCAN_CPI_CUBE_MISMATCH')
    dimensions = cube.get('dimension')
    if not isinstance(dimensions, list) or len(dimensions) != 2:
        raise ValueError('STATCAN_CPI_DIMENSIONS_INVALID')
    for pos, title, label in ((1, 'Geography', 'Canada'), (2, 'Products and product groups', 'All-items')):
        dims = [d for d in dimensions if isinstance(d, dict) and type(d.get('dimensionPositionId')) is int
                and d['dimensionPositionId'] == pos]
        if len(dims) != 1 or dims[0].get('dimensionNameEn') != title:
            raise ValueError('STATCAN_CPI_DIMENSIONS_INVALID')
        members = dims[0].get('member')
        if not isinstance(members, list):
            raise ValueError('STATCAN_CPI_MEMBER_INVALID')
        selected = [m for m in members if isinstance(m, dict) and type(m.get('memberId')) is int and m['memberId'] == 2]
        if (len(selected) != 1 or selected[0].get('memberNameEn') != label
                or type(selected[0].get('terminated')) is not int or selected[0]['terminated'] != 0
                or (pos == 2 and (type(selected[0].get('memberUomCode')) is not int
                                  or selected[0]['memberUomCode'] != 17))):
            raise ValueError('STATCAN_CPI_MEMBER_INVALID')

    def publication(raw):
        try:
            published = _statcan_publication_time(raw)
        except ValueError:
            raise ValueError('STATCAN_CPI_RELEASE_INVALID') from None
        if published > checked:
            raise ValueError('STATCAN_CPI_FUTURE_RELEASE')
        return published

    cube_release = publication(cube.get('releaseTime'))
    points = data.get('vectorDataPoint')
    if not isinstance(points, list) or not points:
        raise ValueError('STATCAN_CPI_VALUES_MISSING')
    validated, seen = [], {}
    for point in points:
        if not isinstance(point, dict):
            raise ValueError('STATCAN_CPI_POINT_INVALID')
        period = point.get('refPer')
        if not isinstance(period, str) or not re.fullmatch(r'\d{4}-(?:0[1-9]|1[0-2])-01', period):
            raise ValueError('STATCAN_CPI_PERIOD_INVALID')
        year, month = int(period[:4]), int(period[5:7])
        end = datetime(year, month, calendar.monthrange(year, month)[1]).date()
        if (period in seen or end > checked.date() or point.get('refPerRaw') != period
                or point.get('refPer2') != '' or point.get('refPerRaw2') != ''):
            raise ValueError('STATCAN_CPI_PERIOD_CONFLICT')
        expected = {'frequencyCode': 6, 'scalarFactorCode': 0, 'decimals': 1,
                    'statusCode': 0, 'securityLevelCode': 0}
        if any(type(point.get(k)) is not type(v) or point[k] != v for k, v in expected.items()):
            raise ValueError('STATCAN_CPI_POINT_METADATA_INVALID')
        symbol = point.get('symbolCode')
        if type(symbol) is not int or symbol not in (0, 1, 3):
            raise ValueError('STATCAN_CPI_SYMBOL_INVALID')
        value = point.get('value')
        if type(value) not in (int, float) or not math.isfinite(value) or value <= 0:
            raise ValueError('STATCAN_CPI_INDEX_INVALID')
        released = publication(point.get('releaseTime'))
        if released.date() < end or released > cube_release:
            raise ValueError('STATCAN_CPI_RELEASE_CONFLICT')
        seen[period] = released
        validated.append(dict(point, provider_status={0: None, 1: 'p', 3: 'r'}[symbol], is_estimate=symbol == 1))
    latest = max(seen)
    if latest != cube.get('cubeEndDate') or seen[latest] != cube_release:
        raise ValueError('STATCAN_CPI_VECTOR_RELEASE_LAG')
    latest_serial = int(latest[:4]) * 12 + int(latest[5:7]) - 1
    serials = {int(p[:4]) * 12 + int(p[5:7]) - 1 for p in seen}
    if not all(s in serials for s in range(latest_serial - 12, latest_serial + 1)):
        raise ValueError('STATCAN_CPI_COMPARISON_MONTH_MISSING')
    next_due = statcan_cpi_next_due(latest[:7])
    if require_current and next_due is not None and checked >= next_due:
        raise ValueError('STATCAN_CPI_RELEASE_OVERDUE')
    for point in validated:
        due = statcan_cpi_next_due(point['refPer'][:7])
        point.update(next_due_at=due.isoformat() if due is not None else None,
                     next_due_precision='timestamp' if due is not None else None,
                     needs_hourly_check=True)
    return validated


def statcan_labour_next_due(period):
    """Deadline for the month after this LFS observation, as for CPI above.

    StatCan 2026-2027 and 2027-2028 calendars, 08:30 Toronto. Outside the
    verified schedule, parse_statcan_labour retains the hourly check.
    """
    release_days = {
        '2026-07': '2026-09-04', '2026-08': '2026-10-09',
        '2026-09': '2026-11-06', '2026-10': '2026-12-04',
        '2026-11': '2027-01-08', '2026-12': '2027-02-05',
        '2027-01': '2027-03-12', '2027-02': '2027-04-09',
        '2027-03': '2027-05-07', '2027-04': '2027-06-04',
        '2027-05': '2027-07-09', '2027-06': '2027-08-06',
        '2027-07': '2027-09-10', '2027-08': '2027-10-08',
        '2027-09': '2027-11-05', '2027-10': '2027-12-03',
        '2027-11': '2028-01-07', '2027-12': '2028-02-04',
        '2028-01': '2028-03-10',
    }
    day = release_days.get(period)
    return _statcan_publication_time(day + 'T08:30') if day is not None else None


def parse_statcan_labour(series_payload, data_payload, cube_payload, *, now=None):
    """Exact national SA unemployment vector, cross-checked against latest cube.

    WDS releaseTime is the current publication/revision time, not a historical
    first-release timestamp. Canada national LFS excludes the territories.
    """
    from zoneinfo import ZoneInfo
    checked = _utc_now(now)
    series, data, cube = map(_statcan_object, (series_payload, data_payload, cube_payload))
    for item in (series, data):
        if (type(item.get('productId')) is not int or item['productId'] != 14100287
                or type(item.get('vectorId')) is not int or item['vectorId'] != 2062815
                or item.get('coordinate') != STATCAN_LABOUR_COORD):
            raise ValueError('Wrong StatCan labour series')
    expected = {'SeriesTitleEn': STATCAN_LABOUR_TITLE, 'memberUomCode': 239,
                'frequencyCode': 6, 'scalarFactorCode': 0, 'decimals': 1, 'terminated': 0}
    if any(type(series.get(k)) is not type(v) or series[k] != v for k, v in expected.items()):
        raise ValueError('Wrong StatCan labour metadata')
    if (str(cube.get('productId')) != '14100287' or cube.get('frequencyCode') != 6
            or cube.get('archiveStatusCode') != '2'
            or cube.get('cubeTitleEn') != 'Labour force characteristics, monthly, seasonally adjusted and trend-cycle'):
        raise ValueError('Wrong or inactive StatCan labour cube')
    # Validate the actual dimension members, not merely a title string.
    members = [(1, 'Geography', 1, 'Canada'), (2, 'Labour force characteristics', 7, 'Unemployment rate'),
               (3, 'Gender', 1, 'Total - Gender'), (4, 'Age group', 1, '15 years and over'),
               (5, 'Statistics', 1, 'Estimate'), (6, 'Data type', 1, 'Seasonally adjusted')]
    dimensions = cube.get('dimension', [])
    if not isinstance(dimensions, list) or len(dimensions) != 6:
        raise ValueError('Invalid StatCan cube dimensions')
    for position, title, code, label in members:
        dims = [d for d in dimensions if isinstance(d, dict) and d.get('dimensionPositionId') == position]
        if len(dims) != 1 or dims[0].get('dimensionNameEn') != title:
            raise ValueError('Conflicting StatCan dimension')
        selected = [m for m in dims[0].get('member', []) if isinstance(m, dict) and m.get('memberId') == code]
        if len(selected) != 1 or selected[0].get('memberNameEn') != label or selected[0].get('terminated') != 0:
            raise ValueError('Wrong StatCan dimension member')
        if position == 2 and selected[0].get('memberUomCode') != 239:
            raise ValueError('Wrong StatCan unemployment unit')

    def publication(raw):
        value = _statcan_publication_time(raw)
        if value > checked:
            raise ValueError('Future StatCan publication')
        return value

    cube_release = publication(cube.get('releaseTime'))
    points = data.get('vectorDataPoint')
    if not isinstance(points, list) or not points:
        raise ValueError('Empty StatCan labour observations')
    observations = {}
    for point in points:
        if not isinstance(point, dict):
            raise ValueError('Malformed StatCan observation')
        period = point.get('refPer')
        if not isinstance(period, str) or not re.fullmatch(r'\d{4}-\d{2}-01', period):
            raise ValueError('Invalid StatCan monthly period')
        end = _period_end(period[:7], 'M')
        if period in observations or end > checked.date():
            raise ValueError('Duplicate or future StatCan period')
        for key, expected_value in {'frequencyCode': 6, 'scalarFactorCode': 0, 'decimals': 1,
                                    'symbolCode': 0, 'statusCode': 0, 'securityLevelCode': 0}.items():
            if type(point.get(key)) is not int or point[key] != expected_value:
                raise ValueError('Invalid or unavailable StatCan observation')
        if point.get('refPer2', '') or point.get('refPerRaw2', '') or point.get('refPerRaw', period) != period:
            raise ValueError('Conflicting StatCan reference period')
        value = point.get('value')
        if isinstance(value, bool) or not isinstance(value, (float, int)) or not math.isfinite(value) or not 0 <= value <= 100:
            raise ValueError('Missing or invalid StatCan unemployment rate')
        published = publication(point.get('releaseTime'))
        if published.date() < end or published > cube_release:
            raise ValueError('Inconsistent StatCan release chronology')
        observations[period] = (float(value), end, published)
    period = max(observations)
    value, end, published = observations[period]
    if period != cube.get('cubeEndDate') or published != cube_release:
        raise ValueError('StatCan vector lags latest cube publication')
    due = statcan_labour_next_due(period[:7])
    if due is not None and checked >= due:
        raise ValueError('Scheduled StatCan labour release not confirmed')
    return {'value': value, 'date': end.isoformat(), 'reference_period': period[:7],
            'source': 'Statistics Canada', 'source_url': 'https://www150.statcan.gc.ca/t1/tbl1/en/tv.action?pid=1410028701',
            'series_id': 'v2062815', 'frequency': 'monthly', 'unit': 'percent of labour force',
            'seasonal_adjustment': 'SA', 'geography': 'Canada excluding territories',
            'published_at': published.isoformat(), 'publication_basis': 'current WDS publication/revision time',
            'release_date_known': published.astimezone(ZoneInfo('America/Toronto')).date().isoformat(),
            'checked_at': checked.isoformat(), 'next_due_at': due.isoformat() if due else None,
            'next_due_precision': 'official_0830_CA_Eastern' if due else None,
            'needs_hourly_check': due is None,
            'reuse_terms': 'https://www.statcan.gc.ca/en/terms-conditions/open-licence'}


def fetch_statcan_labour(*, now=None, session=None):
    """Three keyless requests: exact series, latest values, latest cube metadata.

    No cache/retry. HTTP errors (including locked-for-update 409) propagate and
    never refresh previous observations. WDS read requests use POST JSON bodies.
    """
    checked, client = _utc_now(now), session or requests
    identity = {'productId': 14100287, 'coordinate': STATCAN_LABOUR_COORD}
    payloads = []
    for method, body in [('getSeriesInfoFromCubePidCoord', [identity]),
                         ('getDataFromCubePidCoordAndLatestNPeriods', [dict(identity, latestN=3)]),
                         ('getCubeMetadata', [{'productId': 14100287}])]:
        response = client.post(STATCAN_BASE + method, json=body, timeout=20, allow_redirects=False)
        response.raise_for_status()
        payloads.append(_statcan_response_json(response, client))
    return parse_statcan_labour(*payloads, now=checked)


"""Official Japan GDP live source.

Official source: Cabinet Office ESRI quarterly GDP, expenditure approach.
Rights checked 2026-09-08: https://www.cao.go.jp/en/notice-e.html
Numerical data are freely reusable; cite Cabinet Office and mark calculated YoY
as our calculation. General content terms permit commercial reuse/CC BY 4.0.
"""
import calendar
import csv
import io
import math
import re
from datetime import datetime, timezone
from urllib.parse import urljoin, urlsplit
from zoneinfo import ZoneInfo

import requests
from bs4 import BeautifulSoup

JP_GDP_LATEST = 'https://www.esri.cao.go.jp/en/sna/sokuhou/sokuhou_top.html'
JP_GDP_RIGHTS = 'https://www.cao.go.jp/en/notice-e.html'
_JP_GDP_QUARTERS = {'Jan.-Mar.': 1, 'Apr.-Jun.': 2, 'Jul.-Sep.': 3, 'Oct.-Dec.': 4}


def _jp_gdp_now(now):
    checked = now or datetime.now(timezone.utc)
    if not isinstance(checked, datetime) or checked.tzinfo is None:
        raise ValueError('JP_GDP_CHECK_TIME_INVALID')
    return checked.astimezone(timezone.utc)


def _jp_gdp_url(base, href):
    url = urljoin(base, href)
    parts = urlsplit(url)
    if (parts.scheme != 'https' or parts.netloc != 'www.esri.cao.go.jp'
            or parts.query or parts.fragment or '/..' in parts.path):
        raise ValueError('JP_GDP_SOURCE_URL_INVALID')
    return url


def _jp_gdp_menu_path(menu_url):
    _jp_gdp_url(JP_GDP_LATEST, menu_url)
    # ESRI's first preliminary releases can use qeYYQ without _1;
    # the second preliminary release still has _2 (verified 2026 archive).
    path = re.fullmatch(r'https://www\.esri\.cao\.go\.jp/en/sna/data/sokuhou/files/(\d{4})/qe(\d{2})([1-4])(?:_([12]))?/gdemenuea\.html', menu_url)
    if not path or int(path[1]) % 100 != int(path[2]):
        raise ValueError('JP_GDP_MENU_PATH_INVALID')
    return path


def discover_japan_gdp_menu(content):
    soup = BeautifulSoup(content, 'html.parser')
    heading = soup.find('h1')
    if not heading or heading.get_text(' ', strip=True) != 'Quarterly Estimates of GDP':
        raise ValueError('JP_GDP_INDEX_IDENTITY_INVALID')
    links = [_jp_gdp_url(JP_GDP_LATEST, a['href']) for a in soup.find_all('a', href=True)
             if a.get_text(' ', strip=True) == 'Time series table']
    if len(links) != 1:
        raise ValueError('JP_GDP_LATEST_MENU_AMBIGUOUS')
    _jp_gdp_menu_path(links[0])
    return links[0]


def parse_japan_gdp_menu(content, menu_url):
    path = _jp_gdp_menu_path(menu_url)
    soup = BeautifulSoup(content, 'html.parser')
    heading = soup.find('h1')
    title = heading.get_text(' ', strip=True) if heading else ''
    match = re.fullmatch(r'(Jan\.-Mar\.|Apr\.-Jun\.|Jul\.-Sep\.|Oct\.-Dec\.)(\d{4}) \(The (1st|2nd) preliminary\)', title)
    if not match or (int(match[2]), _JP_GDP_QUARTERS[match[1]], match[3][0]) != (int(path[1]), int(path[3]), path[4] or '1'):
        raise ValueError('JP_GDP_MENU_IDENTITY_INVALID')
    release_dir = f'qe{path[2]}{path[3]}' + (f'_{path[4]}' if path[4] else '')
    suffix = f'{path[2]}{path[3]}{match[3][0]}'
    expected = f'https://www.esri.cao.go.jp/jp/sna/data/data_list/sokuhou/files/{path[1]}/{release_dir}/tables/gaku-jk{suffix}.csv'
    links = []
    for a in soup.find_all('a', href=True):
        if re.fullmatch(r'Real, Seasonally Adjusted Series \(csv:[0-9]+KB\)', a.get_text(' ', strip=True)):
            link = _jp_gdp_url(menu_url, a['href'])
            if link == expected:
                links.append(link)
    if len(links) != 1:
        raise ValueError('JP_GDP_LEVEL_CSV_AMBIGUOUS')
    return {'reference_period': f'{path[1]}-Q{path[3]}', 'release_stage': match[3],
            'source_url': links[0], 'release_url': menu_url,
            'archive_url': f'https://www.esri.cao.go.jp/en/sna/data/sokuhou/files/{path[1]}/toukei_{path[1]}.html'}


def parse_japan_gdp_release(content, metadata, *, now=None):
    checked = _jp_gdp_now(now)
    soup = BeautifulSoup(content, 'html.parser')
    heading = soup.find('h1')
    year = metadata['reference_period'][:4]
    release_path = _jp_gdp_menu_path(metadata['release_url'])
    if (not heading or heading.get_text(' ', strip=True) != f'Quarterly Estimates of GDP - Release Archive - {year}'
            or metadata['reference_period'] != f'{release_path[1]}-Q{release_path[3]}'
            or metadata['release_stage'] != ('2nd' if release_path[4] == '2' else '1st')
            or metadata['archive_url'] != f'https://www.esri.cao.go.jp/en/sna/data/sokuhou/files/{year}/toukei_{year}.html'):
        raise ValueError('JP_GDP_ARCHIVE_IDENTITY_INVALID')
    releases = []
    for row in soup.find_all('tr'):
        cells = row.find_all(['td', 'th'], recursive=False)
        for a in row.find_all('a', href=True):
            # Only time-series menu links participate. Other archive material
            # may also bear the official release title (e.g. a summary PDF).
            # Recognize the menu basename even for an invalid path/query, so
            # a changed menu variant cannot silently disappear from the gate.
            target_path = re.split(r'[?#]', a['href'], maxsplit=1)[0]
            if target_path.rsplit('/', 1)[-1] != 'gdemenuea.html':
                continue
            label = a.get_text(' ', strip=True)
            release_label = label.startswith('Quarterly Estimates of GDP for ')
            link = _jp_gdp_url(metadata['archive_url'], a['href'])
            path = _jp_gdp_menu_path(link)
            if len(cells) < 2 or path[1] != year:
                raise ValueError('JP_GDP_ARCHIVE_SCHEMA_INVALID')
            # A suffixless path does not independently encode the release
            # stage. Bind it to the explicit first-preliminary archive label.
            # For old suffixed paths retain the path binding and also check
            # full official release labels whenever supplied.
            if not path[4] or release_label:
                identity = re.fullmatch(r'Quarterly Estimates of GDP for (Jan\.-Mar\.|Apr\.-Jun\.|Jul\.-Sep\.|Oct\.-Dec\.)(\d{4}) \(The (First|Second) preliminary Estimates\)', label)
                if (not identity or (identity[2], _JP_GDP_QUARTERS[identity[1]], identity[3])
                        != (path[1], int(path[3]), 'Second' if path[4] == '2' else 'First')):
                    raise ValueError('JP_GDP_ARCHIVE_RELEASE_IDENTITY_INVALID')
            try:
                day = datetime.strptime(cells[0].get_text(' ', strip=True), '%b %d, %Y').date()
            except ValueError:
                raise ValueError('JP_GDP_RELEASE_DATE_INVALID') from None
            releases.append((day, link))
    matches = [day for day, link in releases if link == metadata['release_url']]
    if (len(matches) != 1 or not releases or matches[0] != max(day for day, link in releases)
            or sum(day == matches[0] for day, link in releases) != 1):
        raise ValueError('JP_GDP_RELEASE_NOT_LATEST')
    day = matches[0]
    if day > checked.astimezone(ZoneInfo('Asia/Tokyo')).date():
        raise ValueError('JP_GDP_FUTURE_RELEASE')
    return {'release_date_known': day.isoformat(), 'published_at': None,
            'next_due_at': None, 'needs_hourly_check': True}


def parse_japan_gdp_csv(content, metadata, *, now=None):
    """Matching-year-quarter ratio of real SAAR levels from one current vintage."""
    checked = _jp_gdp_now(now)
    try:
        text = content.decode('cp932')
    except (UnicodeDecodeError, AttributeError):
        raise ValueError('JP_GDP_CSV_ENCODING_INVALID') from None
    rows = list(csv.reader(io.StringIO(text)))
    if (len(rows) < 8 or len(rows[1]) != 33 or len(rows[5]) != 33
            or rows[0][0] != '実質季節調整系列'
            or rows[1][0] != 'Real, Seasonally Adjusted Series'
            or rows[1][29] != '(Billions of Chained (2020) Yen)'
            or rows[2][1] != '国内総生産(支出側)'
            or rows[5][1] != 'GDP(Expenditure Approach)'):
        raise ValueError('JP_GDP_SERIES_IDENTITY_INVALID')
    levels = {}
    year = None
    previous_serial = None
    footnotes = False
    for row in rows[7:]:
        if not row or not any(value.strip() for value in row):
            continue
        if row[0].startswith('＊'):
            footnotes = True
            continue
        match = re.fullmatch(r'(?:(\d{4})/\s*)?(1-\s*3\.|4-\s*6\.|7-\s*9\.|10-\s*12\.)', row[0].strip())
        if not match or footnotes or len(row) != 33:
            raise ValueError('JP_GDP_PERIOD_SCHEMA_INVALID')
        start_month = int(match[2].split('-')[0])
        quarter = (start_month + 2) // 3
        if match[1]:
            if quarter != 1:
                raise ValueError('JP_GDP_YEAR_LABEL_INVALID')
            year = int(match[1])
        if year is None:
            raise ValueError('JP_GDP_YEAR_MISSING')
        serial = year * 4 + quarter - 1
        if previous_serial is not None and serial != previous_serial + 1:
            raise ValueError('JP_GDP_QUARTER_GAP_OR_DUPLICATE')
        previous_serial = serial
        period = f'{year}-Q{quarter}'
        value = row[1].strip()
        if not re.fullmatch(r'(?:\d{1,3}(?:,\d{3})+|\d+)(?:\.\d+)?', value):
            raise ValueError('JP_GDP_LEVEL_INVALID')
        level = float(value.replace(',', ''))
        if not math.isfinite(level) or level <= 0:
            raise ValueError('JP_GDP_LEVEL_INVALID')
        levels[period] = level
    if '＊年率で表示している。' not in text:
        raise ValueError('JP_GDP_SAAR_METADATA_MISSING')
    period = metadata['reference_period']
    if not levels or max(levels) != period:
        raise ValueError('JP_GDP_CSV_RELEASE_PERIOD_CONFLICT')
    year, quarter = int(period[:4]), int(period[-1])
    previous = f'{year - 1}-Q{quarter}'
    if previous not in levels:
        raise ValueError('JP_GDP_MATCHING_PRIOR_QUARTER_MISSING')
    month = quarter * 3
    end = datetime(year, month, calendar.monthrange(year, month)[1]).date()
    released = datetime.fromisoformat(metadata['release_date_known']).date()
    if end >= released or released > checked.astimezone(ZoneInfo('Asia/Tokyo')).date():
        raise ValueError('JP_GDP_PERIOD_RELEASE_INVALID')
    value = 100 * (levels[period] / levels[previous] - 1)
    if not math.isfinite(value) or not -100 < value <= 200:
        raise ValueError('JP_GDP_GROWTH_INVALID')
    return {'value': value, 'date': end.isoformat(), 'reference_period': period,
            'unit': 'percent YoY', 'frequency': 'quarterly', 'seasonal_adjustment': 'SA',
            'source': 'Cabinet Office ESRI', 'source_url': metadata['source_url'],
            'series_id': 'ESRI:GDP:Expenditure:Real:SA:2020:YoY',
            'release_date_known': metadata['release_date_known'], 'published_at': None,
            'release_stage': metadata['release_stage'], 'provider_status': 'p', 'is_estimate': True,
            'checked_at': checked.isoformat(),
            'next_due_at': None, 'needs_hourly_check': True,
            'transformation': '100 * (current / matching prior-year quarter - 1); same-vintage real SAAR levels',
            'reuse_terms': JP_GDP_RIGHTS}


def fetch_japan_gdp(*, now=None, session=None):
    """Discover the current release every run; four keyless bounded requests."""
    checked = _jp_gdp_now(now)
    client = session or requests
    def get(url):
        _jp_gdp_url(JP_GDP_LATEST, url)
        response = client.get(url, timeout=20)
        response.raise_for_status()
        if isinstance(response.url, str) and response.url != url:
            raise ValueError('JP_GDP_UNEXPECTED_REDIRECT')
        if len(response.content) > 2_000_000:
            raise ValueError('JP_GDP_RESPONSE_TOO_LARGE')
        return response.content
    menu_url = discover_japan_gdp_menu(get(JP_GDP_LATEST))
    metadata = parse_japan_gdp_menu(get(menu_url), menu_url)
    metadata.update(parse_japan_gdp_release(get(metadata['archive_url']), metadata, now=checked))
    return parse_japan_gdp_csv(get(metadata['source_url']), metadata, now=checked)


STATCAN_GDP_COORD = '1.1.1.30.0.0.0.0.0.0'
STATCAN_GDP_TITLE = 'Canada;Chained (2017) dollars;Seasonally adjusted at annual rates;Gross domestic product at market prices'


def parse_statcan_gdp(series_payload, data_payload, cube_payload, *, now=None):
    """Real expenditure GDP YoY from five contiguous current-vintage SAAR levels.

    Same definition as CANGDPRQPSMEI (real expenditure GDP, SA, YoY), sourced
    directly from StatCan. Annual-rate scaling cancels in the YoY ratio.
    releaseTime records the current publication/revision, not original vintage.
    """
    from zoneinfo import ZoneInfo
    checked = _utc_now(now)
    series, data, cube = map(_statcan_object, (series_payload, data_payload, cube_payload))
    for item in (series, data):
        if (type(item.get('productId')) is not int or item['productId'] != 36100104
                or type(item.get('vectorId')) is not int or item['vectorId'] != 62305752
                or item.get('coordinate') != STATCAN_GDP_COORD):
            raise ValueError('Wrong StatCan GDP series')
    expected = {'SeriesTitleEn': STATCAN_GDP_TITLE, 'memberUomCode': 81,
                'frequencyCode': 9, 'scalarFactorCode': 6, 'decimals': 0, 'terminated': 0}
    if any(type(series.get(k)) is not type(v) or series[k] != v for k, v in expected.items()):
        raise ValueError('Wrong StatCan GDP metadata')
    if (str(cube.get('productId')) != '36100104' or cube.get('frequencyCode') != 9
            or cube.get('archiveStatusCode') != '2'
            or cube.get('cubeTitleEn') != 'Gross domestic product, expenditure-based, Canada, quarterly'):
        raise ValueError('Wrong or inactive StatCan GDP cube')
    # Validate the actual dimension members, not merely a title string.
    members = [(1, 'Geography', 1, 'Canada'), (2, 'Prices', 1, 'Chained (2017) dollars'),
               (3, 'Seasonal adjustment', 1, 'Seasonally adjusted at annual rates'),
               (4, 'Estimates', 30, 'Gross domestic product at market prices')]
    dimensions = cube.get('dimension', [])
    if not isinstance(dimensions, list) or len(dimensions) != 4:
        raise ValueError('Invalid StatCan cube dimensions')
    for position, title, code, label in members:
        dims = [d for d in dimensions if isinstance(d, dict) and d.get('dimensionPositionId') == position]
        if len(dims) != 1 or dims[0].get('dimensionNameEn') != title:
            raise ValueError('Conflicting StatCan dimension')
        selected = [m for m in dims[0].get('member', []) if isinstance(m, dict) and m.get('memberId') == code]
        if len(selected) != 1 or selected[0].get('memberNameEn') != label or selected[0].get('terminated') != 0:
            raise ValueError('Wrong StatCan dimension member')
        if position == 2 and selected[0].get('memberUomCode') != 81:
            raise ValueError('Wrong StatCan GDP unit')

    def publication(raw):
        value = _statcan_publication_time(raw)
        if value > checked:
            raise ValueError('Future StatCan publication')
        return value

    cube_release = publication(cube.get('releaseTime'))
    points = data.get('vectorDataPoint')
    if not isinstance(points, list) or len(points) != 5:
        raise ValueError('Empty StatCan GDP observations')
    observations = {}
    for point in points:
        if not isinstance(point, dict):
            raise ValueError('Malformed StatCan observation')
        period = point.get('refPer')
        if not isinstance(period, str) or not re.fullmatch(r'\d{4}-(?:01|04|07|10)-01', period):
            raise ValueError('Invalid StatCan monthly period')
        quarter = (int(period[5:7]) + 2) // 3
        end = _period_end(f'{period[:4]}-Q{quarter}', 'Q')
        if period in observations or end > checked.date():
            raise ValueError('Duplicate or future StatCan period')
        for key, expected_value in {'frequencyCode': 9, 'scalarFactorCode': 6, 'decimals': 0,
                                    'symbolCode': 0, 'statusCode': 0, 'securityLevelCode': 0}.items():
            if type(point.get(key)) is not int or point[key] != expected_value:
                raise ValueError('Invalid or unavailable StatCan observation')
        if point.get('refPer2', '') or point.get('refPerRaw2', '') or point.get('refPerRaw') != f'{period[:4]}-{quarter * 3:02d}-01':
            raise ValueError('Conflicting StatCan reference period')
        value = point.get('value')
        if isinstance(value, bool) or not isinstance(value, (float, int)) or not math.isfinite(value) or value <= 0:
            raise ValueError('Missing or invalid StatCan GDP rate')
        published = publication(point.get('releaseTime'))
        if published.date() < end or published > cube_release:
            raise ValueError('Inconsistent StatCan release chronology')
        observations[period] = (float(value), end, published)
    period = max(observations)
    level, end, published = observations[period]
    if period != cube.get('cubeEndDate') or published != cube_release:
        raise ValueError('StatCan vector lags latest cube publication')
    ordered = sorted(observations)
    serial = [int(p[:4]) * 4 + (int(p[5:7]) - 1) // 3 for p in ordered]
    if any(b != a + 1 for a, b in zip(serial, serial[1:])) or serial[-1] - serial[0] != 4:
        raise ValueError('Missing matching prior-year quarter or noncontiguous GDP series')
    baseline = observations[ordered[0]][0]
    value = 100 * (level / baseline - 1)
    if not math.isfinite(value) or not -100 < value <= 200:
        raise ValueError('Invalid StatCan GDP growth')
    quarter = (int(period[5:7]) + 2) // 3
    # Official 2026-2027 release calendar, verified 2026-09-08, pp.1-2:
    # https://www150.statcan.gc.ca/n1/en/release-diffusion/2026-eng.pdf
    # 2027–28, income and expenditure (not monthly GDP by industry), p. 2
    # https://www150.statcan.gc.ca/n1/release-diffusion/2027-eng.pdf
    # Keys are starts of the last available quarter. Preserve the earlier
    # Toronto midnight block regardless of the planned 08:30 announcement.
    release_days = {
        '2026-04-01': '2026-11-30', '2026-07-01': '2027-03-01',
        '2026-10-01': '2027-05-28', '2027-01-01': '2027-08-31',
        '2027-04-01': '2027-11-30', '2027-07-01': '2028-02-29',
    }
    next_day = release_days.get(period)
    due = (datetime.strptime(next_day, '%Y-%m-%d').replace(tzinfo=ZoneInfo('America/Toronto'))
           .astimezone(timezone.utc) if next_day else None)
    if due is not None and checked >= due:
        raise ValueError('Scheduled StatCan GDP release not confirmed')
    return {'value': value, 'date': end.isoformat(), 'reference_period': f'{period[:4]}-Q{quarter}',
            'source': 'Statistics Canada', 'source_title': 'Gross domestic product, expenditure-based, Canada, quarterly',
            'source_url': 'https://www150.statcan.gc.ca/t1/tbl1/en/tv.action?pid=3610010401',
            'series_id': 'v62305752', 'frequency': 'quarterly', 'unit': 'percent YoY',
            'seasonal_adjustment': 'SA', 'geography': 'Canada',
            'published_at': published.isoformat(), 'publication_basis': 'current WDS publication/revision time',
            'release_date_known': published.astimezone(ZoneInfo('America/Toronto')).date().isoformat(),
            'checked_at': checked.isoformat(), 'next_due_at': due.isoformat() if due else None,
            'next_due_precision': 'date_only_start_of_CA_Eastern_day' if due else None,
            'needs_hourly_check': True,
            'transformation': '100 * (current / matching prior-year quarter - 1); same-vintage real SAAR levels',
            'reuse_terms': 'https://www.statcan.gc.ca/en/terms-conditions/open-licence'}


def fetch_statcan_gdp(*, now=None, session=None):
    """Three keyless requests: exact series, latest values, latest cube metadata.

    No cache/retry. HTTP errors (including locked-for-update 409) propagate and
    never refresh previous observations. WDS read requests use POST JSON bodies.
    """
    checked, client = _utc_now(now), session or requests
    identity = {'productId': 36100104, 'coordinate': STATCAN_GDP_COORD}
    payloads = []
    for method, body in [('getSeriesInfoFromCubePidCoord', [identity]),
                         ('getDataFromCubePidCoordAndLatestNPeriods', [dict(identity, latestN=5)]),
                         ('getCubeMetadata', [{'productId': 36100104}])]:
        response = client.post(STATCAN_BASE + method, json=body, timeout=20, allow_redirects=False)
        response.raise_for_status()
        try:
            payloads.append(_statcan_response_json(response, client))
        except ValueError as exc:
            raise ValueError('STATCAN_GDP_JSON_INVALID') from exc
    return parse_statcan_gdp(*payloads, now=checked)


"""Proposal for official_macro.py: BEA real GDP YoY with release-vintage checks."""
from datetime import datetime, timezone
from html.parser import HTMLParser
from io import BytesIO
from urllib.parse import urljoin, urlparse
from zoneinfo import ZoneInfo
import calendar
import math
import re
import openpyxl
import requests

BEA_GDP_PAGE = 'https://www.bea.gov/data/gdp/gross-domestic-product'
BEA_GDP_WORKBOOK = 'https://apps.bea.gov/national/Release/XLS/Survey/Section1All_xls.xlsx'


class _BeaHTML(HTMLParser):
    def __init__(self, html):
        super().__init__()
        self.parts, self.links, self.active = [], [], None
        self.feed(html)
    def handle_starttag(self, tag, attrs):
        if tag == 'a':
            self.active = [dict(attrs).get('href', ''), []]
    def handle_endtag(self, tag):
        if tag == 'a' and self.active is not None:
            self.links.append((self.active[0], ' '.join(self.active[1]).strip()))
            self.active = None
    def handle_data(self, data):
        self.parts.append(data)
        if self.active is not None:
            self.active[1].append(data.strip())
    @property
    def text(self):
        return re.sub(r'\s+', ' ', ' '.join(self.parts)).strip()


def discover_bea_gdp_release(html):
    candidates = {urljoin(BEA_GDP_PAGE, href) for href, text in _BeaHTML(html).links
                  if text == 'Current Release' and not href.startswith('#')}
    if len(candidates) != 1:
        raise ValueError('BEA_RELEASE_DISCOVERY_INVALID')
    url = candidates.pop()
    parsed = urlparse(url)
    if parsed.scheme != 'https' or parsed.netloc != 'www.bea.gov' or not re.fullmatch(r'/news/\d{4}/[a-z0-9-]*gdp[a-z0-9-]*', parsed.path) or parsed.query or parsed.fragment:
        raise ValueError('BEA_RELEASE_URL_INVALID')
    return url


def _bea_now(now):
    if isinstance(now, str):
        now = datetime.fromisoformat(now.replace('Z', '+00:00'))
    now = now or datetime.now(timezone.utc)
    return now.replace(tzinfo=timezone.utc) if now.tzinfo is None else now.astimezone(timezone.utc)


def _bea_release_time(date_text, clock, meridiem, abbreviation):
    parsed = datetime.strptime(date_text + ' ' + clock + ' ' + meridiem.replace('.', '').upper(), '%B %d, %Y %I:%M %p')
    local = parsed.replace(tzinfo=ZoneInfo('America/New_York'))
    if local.tzname() != abbreviation:
        raise ValueError('BEA_RELEASE_TIMEZONE_CONFLICT')
    return local.astimezone(timezone.utc)


def parse_bea_gdp_release(html, *, now=None):
    checked = _bea_now(now)
    text = _BeaHTML(html).text
    pub = re.findall(r'EMBARGOED UNTIL RELEASE AT (\d{1,2}:\d{2}) (a\.m\.|p\.m\.) (EDT|EST), [A-Za-z]+, ([A-Za-z]+ \d{1,2}, \d{4})', text)
    due = re.findall(r'Next release: ([A-Za-z]+ \d{1,2}, \d{4}), at (\d{1,2}:\d{2}) (a\.m\.|p\.m\.) (EDT|EST)', text)
    headline = re.findall(r'Real gross domestic product \(GDP\s*\) (increased|decreased) at an annual rate of ([0-9]+(?:\.[0-9]+)?) percent in the (first|second|third|fourth) quarter of (\d{4})', text)
    if len(pub) != 1 or len(due) != 1 or len(headline) != 1:
        raise ValueError('BEA_RELEASE_SCHEMA_INVALID')
    clock, meridiem, abbreviation, day = pub[0]
    published = _bea_release_time(day, clock, meridiem, abbreviation)
    day, clock, meridiem, abbreviation = due[0]
    next_due = _bea_release_time(day, clock, meridiem, abbreviation)
    if published > checked or not published < next_due or checked >= next_due:
        raise ValueError('BEA_RELEASE_NOT_CURRENT')
    direction, rate, ordinal, year = headline[0]
    quarter = ['first', 'second', 'third', 'fourth'].index(ordinal) + 1
    if datetime(int(year), quarter * 3, calendar.monthrange(int(year), quarter * 3)[1], tzinfo=timezone.utc) > published:
        raise ValueError('BEA_RELEASE_FUTURE_QUARTER')
    stages = set(re.findall(r'according to the (advance|second|third) estimate', text, re.IGNORECASE))
    if len(stages) > 1:
        raise ValueError('BEA_RELEASE_STAGE_CONFLICT')
    stage = next(iter(stages)).lower() if stages else None
    return {'release_stage': stage, 'period': f'{year}Q{quarter}', 'published_at': published.isoformat(),
            'next_due_at': next_due.isoformat(), 'annualized_qoq': float(rate) * (-1 if direction == 'decreased' else 1)}


def parse_bea_gdp(content, release, *, now=None):
    checked = _bea_now(now)
    try:
        book = openpyxl.load_workbook(BytesIO(content), read_only=True, data_only=True)
        try:
            sheet = book['T10106-Q']
            rows = list(sheet.iter_rows(values_only=True))
        finally:
            book.close()
        if (rows[0][0] != 'Table 1.1.6. Real Gross Domestic Product, Chained Dollars'
                or rows[1][0] != '[Millions of chained (2017) dollars] Seasonally adjusted at annual rates'
                or rows[3][0] != 'Bureau of Economic Analysis'):
            raise ValueError('BEA_GDP_UNIT_OR_TABLE_INVALID')
        pubdate = datetime.strptime(rows[4][0], 'Data published %B %d, %Y').date()
        published = datetime.fromisoformat(release['published_at'])
        due = datetime.fromisoformat(release['next_due_at'])
        if pubdate != published.astimezone(ZoneInfo('America/New_York')).date():
            raise ValueError('BEA_GDP_VINTAGE_CONFLICT')
        if published > checked or checked >= due:
            raise ValueError('BEA_RELEASE_NOT_CURRENT')
        headers = list(rows[7][3:])
        while headers and headers[-1] is None:
            headers.pop()
        if not headers or any(not isinstance(x, str) or not re.fullmatch(r'\d{4}Q[1-4]', x) for x in headers):
            raise ValueError('BEA_GDP_QUARTERS_INVALID')
        serial = [int(x[:4]) * 4 + int(x[-1]) for x in headers]
        if any(b != a + 1 for a, b in zip(serial, serial[1:])) or headers[-1] != release['period']:
            raise ValueError('BEA_GDP_QUARTERS_INVALID')
        matches = [row for row in rows[8:] if len(row) > 2 and row[2] == 'A191RX']
        if len(matches) != 1 or str(matches[0][1]).strip() != 'Gross domestic product':
            raise ValueError('BEA_GDP_SERIES_INVALID')
        row = matches[0]
        values = dict(zip(headers, row[3:3 + len(headers)]))
        current = headers[-1]
        year, q = int(current[:4]), int(current[-1])
        required = [current, f'{year - 1}Q{q}', f'{year}Q{q-1}' if q > 1 else f'{year-1}Q4']
        nums = [values.get(period) for period in required]
        if any(type(x) not in (int, float) or not math.isfinite(x) or x <= 0 for x in nums):
            raise ValueError('BEA_GDP_LEVEL_INVALID')
        value = (nums[0] / nums[1] - 1) * 100
        headline = ((nums[0] / nums[2]) ** 4 - 1) * 100
        if abs(headline - release['annualized_qoq']) > 0.05001:
            raise ValueError('BEA_GDP_HEADLINE_CONFLICT')
        if not -25 <= value <= 25:
            raise ValueError('BEA_GDP_YOY_INVALID')
        date = f'{year}-{q*3:02d}-{calendar.monthrange(year, q*3)[1]}'
        return {'value': value, 'date': date, 'reference_period': f'{year}-Q{q}',
                'source': 'BEA', 'source_url': BEA_GDP_WORKBOOK, 'series_id': 'BEA:T10106-Q:A191RX:YoY',
                'frequency': 'quarterly', 'unit': 'percent YoY', 'seasonal_adjustment': 'SAAR',
                'published_at': release['published_at'], 'checked_at': checked.isoformat(),
                'next_due_at': release['next_due_at'], 'needs_hourly_check': True,
                'transformation': 'Same-vintage real SAAR level / same quarter previous year - 1',
                'release_stage': release.get('release_stage'),
                'is_estimate': True,
                'license': 'Public domain; source attribution requested'}
    except (KeyError, IndexError, TypeError, AttributeError) as exc:
        raise ValueError('BEA_GDP_SCHEMA_INVALID') from exc


def fetch_bea_gdp(*, now=None, session=None):
    client = session or requests
    checked = _bea_now(now)
    def get(url):
        response = client.get(url, timeout=30)
        response.raise_for_status()
        return response
    release_url = discover_bea_gdp_release(get(BEA_GDP_PAGE).text)
    release = parse_bea_gdp_release(get(release_url).text, now=checked)
    result = parse_bea_gdp(get(BEA_GDP_WORKBOOK).content, release, now=checked)
    result['publication_basis'] = release_url
    return result


# Stats NZ: exact GDP(E), real SA levels → same-vintage YoY.
# CC BY 4.0: https://www.stats.govt.nz/about-us/copyright/
# Due-aware central collector retains this observation until announced release/age
# expiry. Unscheduled revisions between checks are not guaranteed to be detected.
from official_quarterly_labour import _PageData, _text

NZ_GDP_BASE = 'https://www.stats.govt.nz'
NZ_GDP_TOPIC = NZ_GDP_BASE + '/topics/gross-domestic-product/'
NZ_GDP_SERIES = 'SNEQ.SG02RSC00B15'
NZ_GDP_TITLE = re.compile(r'Gross domestic product: (March|June|September|December) (\d{4}) quarter')
NZ_GDP_MONTHS = {calendar.month_name[i]: i for i in (3, 6, 9, 12)}
NZ_GDP_HEADER = 'Series_reference,Period,Data_value,STATUS,UNITS,MAGNITUDE,Subject,Group,Series_title_1,Series_title_2,Series_title_3,Series_title_4,Series_title_5'.split(',')

def _nz_gdp_walk(x):
    if isinstance(x, dict):
        yield x
        for value in x.values(): yield from _nz_gdp_walk(value)
    elif isinstance(x, list):
        for value in x: yield from _nz_gdp_walk(value)

def _nz_gdp_documents(text):
    p = _PageData(); p.feed(text)
    return p.documents

def _nz_gdp_utc(now):
    now = now or datetime.now(timezone.utc)
    if now.tzinfo is None: raise ValueError('NZ_GDP_TIMEZONE_REQUIRED')
    return now.astimezone(timezone.utc)

def _nz_gdp_identity(title):
    match = NZ_GDP_TITLE.fullmatch(title)
    if not match: raise ValueError('NZ_GDP_RELEASE_IDENTITY')
    month, year = NZ_GDP_MONTHS[match[1]], int(match[2])
    return year, month

def _nz_gdp_path(year, month):
    return f'/information-releases/gross-domestic-product-{calendar.month_name[month].lower()}-{year}-quarter/'

def discover_nz_gdp_release(topic):
    candidates = set()
    for document in _nz_gdp_documents(topic):
        for item in _nz_gdp_walk(document):
            if not NZ_GDP_TITLE.fullmatch(str(item.get('Title', ''))): continue
            year, month = _nz_gdp_identity(item['Title'])
            path = item.get('PageLink', item.get('Link'))
            if path != _nz_gdp_path(year, month): raise ValueError('NZ_GDP_RELEASE_LINK_CONFLICT')
            candidates.add((year, month, NZ_GDP_BASE + path))
    if not candidates: raise ValueError('NZ_GDP_RELEASE_MISSING')
    return max(candidates)

def _nz_gdp_release_metadata(page, year, month, now):
    expected = f'Gross domestic product: {calendar.month_name[month]} {year} quarter'
    releases = [x for x in _nz_gdp_documents(page) if x.get('Title') == expected]
    if len(releases) != 1: raise ValueError('NZ_GDP_RELEASE_IDENTITY')
    release = releases[0]
    pub = datetime.strptime(release['DateTaxonomyTerm']['PublicationDate'], '%Y-%m-%d %H:%M:%S').replace(tzinfo=ZoneInfo('Pacific/Auckland'))
    end = datetime(year, month, calendar.monthrange(year, month)[1]).date()
    if pub.astimezone(timezone.utc) > now or pub.date() < end: raise ValueError('NZ_GDP_PUBLICATION_INVALID')
    filename = f'gross-domestic-product-{calendar.month_name[month].lower()}-{year}-quarter.csv'
    expected_path = f'/assets/Uploads/Gross-domestic-product/Gross-domestic-product-{calendar.month_name[month]}-{year}-quarter/Download-data/{filename}'
    urls = set()
    for item in _nz_gdp_walk(release):
        if item.get('FileName') == filename:
            if item.get('DocumentExtension') != 'csv' or item.get('DocumentLink') != expected_path:
                raise ValueError('NZ_GDP_CSV_LINK_CONFLICT')
            urls.add(NZ_GDP_BASE + expected_path)
    if len(urls) != 1: raise ValueError('NZ_GDP_CSV_MISSING')
    body = re.sub(r'\s+', ' ', _text(release))
    pattern = r'Gross domestic product: (March|June|September|December) (\d{4}) quarter\s+will be released on\s+(\d{1,2}) ([A-Za-z]+) (\d{4})'
    dues = set()
    for m, y, d, dm, dy in re.findall(pattern, body):
        next_serial = int(y) * 4 + NZ_GDP_MONTHS[m] // 3 - 1
        if next_serial != year * 4 + month // 3: raise ValueError('NZ_GDP_NEXT_PERIOD_CONFLICT')
        due_month = list(calendar.month_name).index(dm)
        due = datetime(int(dy), due_month, int(d), tzinfo=ZoneInfo('Pacific/Auckland'))
        next_end = datetime(int(y), NZ_GDP_MONTHS[m], calendar.monthrange(int(y), NZ_GDP_MONTHS[m])[1]).date()
        if due.date() < next_end or due <= pub: raise ValueError('NZ_GDP_NEXT_RELEASE_INVALID')
        dues.add(due.astimezone(timezone.utc))
    if len(dues) > 1: raise ValueError('NZ_GDP_NEXT_RELEASE_CONFLICT')
    due = next(iter(dues)) if dues else None
    if due is not None and now >= due: raise ValueError('NZ_GDP_NEW_RELEASE_DUE')
    return pub.astimezone(timezone.utc), due, next(iter(urls)), end

def parse_nz_gdp(content, page, *, year, month, now=None):
    checked = _nz_gdp_utc(now)
    pub, due, csv_url, end = _nz_gdp_release_metadata(page, year, month, checked)
    if isinstance(content, bytes): content = content.decode('utf-8-sig')
    reader = csv.DictReader(io.StringIO(content.lstrip('\ufeff')))
    if reader.fieldnames != NZ_GDP_HEADER: raise ValueError('NZ_GDP_SCHEMA_INVALID')
    levels = {}
    statuses = {}
    serial = year * 4 + month // 3 - 1
    for row in reader:
        if row['Series_reference'] != NZ_GDP_SERIES: continue
        if (row['Group'] != 'Series, GDP(E), Chain volume, Seasonally adjusted, Total'
            or row['Series_title_1'] != 'Gross Domestic Product - expenditure measure'
            or row['UNITS'] != 'Dollars' or row['MAGNITUDE'] != '6'
            or row['Subject'] != 'National Accounts - SNA 2008 - SNE'
            or any(row[x] for x in NZ_GDP_HEADER[-4:])): raise ValueError('NZ_GDP_DEFINITION_INVALID')
        m = re.fullmatch(r'(\d{4})\.(03|06|09|12)', row['Period'])
        if not m: raise ValueError('NZ_GDP_PERIOD_INVALID')
        period = int(m[1]) * 4 + int(m[2]) // 3 - 1
        if period in levels or period > serial: raise ValueError('NZ_GDP_PERIOD_CONFLICT')
        if row['STATUS'] not in ('FINAL', 'REVISED'): raise ValueError('NZ_GDP_STATUS_UNSUPPORTED')
        value = float(row['Data_value'])
        if not math.isfinite(value) or value <= 0: raise ValueError('NZ_GDP_LEVEL_INVALID')
        levels[period] = value
        statuses[period] = row['STATUS']
    if not all(p in levels for p in range(serial - 4, serial + 1)): raise ValueError('NZ_GDP_QUARTER_MISSING')
    return {'value': (levels[serial] / levels[serial - 4] - 1) * 100,
            'date': end.isoformat(), 'reference_period': f'{year}-Q{month // 3}',
            'source': 'Stats NZ GDP expenditure', 'source_url': NZ_GDP_BASE + _nz_gdp_path(year, month),
            'series_id': NZ_GDP_SERIES, 'unit': 'percent year-on-year', 'frequency': 'quarterly',
            'seasonal_adjustment': 'SA', 'checked_at': checked.isoformat(),
            'published_at': pub.isoformat(), 'next_due_at': due.isoformat() if due else None,
            'next_due_precision': 'date_only_start_of_NZ_day' if due else None,
            'transformation': '100 * (same-vintage real SA expenditure GDP level / year-earlier level - 1)',
            'provider_status': statuses[serial], 'comparison_period_status': statuses[serial - 4], 'license': 'CC BY 4.0; Stats NZ', 'redistribution_status': 'Public numeric data; attribution required',
            'source_title': 'Real GDP, expenditure measure, seasonally adjusted; same-release YoY', 'needs_hourly_check': due is None}

def fetch_nz_gdp(*, now=None, session=None):
    checked = _nz_gdp_utc(now); transport = session or requests
    def get(url):
        r = transport.get(url, timeout=30); r.raise_for_status(); return r.text
    year, month, url = discover_nz_gdp_release(get(NZ_GDP_TOPIC))
    page = get(url)
    _, _, csv_url, _ = _nz_gdp_release_metadata(page, year, month, checked)
    return parse_nz_gdp(get(csv_url), page, year=year, month=month, now=checked)


_JP_GDP_ERRORS = {
    "ESRI-Ausgabenverweis nicht eindeutig": (
        "JP_GDP_MENU_PATH_INVALID", "JP_GDP_LATEST_MENU_AMBIGUOUS", "JP_GDP_INDEX_IDENTITY_INVALID",
        "JP_GDP_MENU_IDENTITY_INVALID", "JP_GDP_SOURCE_URL_INVALID", "JP_GDP_UNEXPECTED_REDIRECT"),
    "ESRI-Veröffentlichung nicht bestätigt": (
        "JP_GDP_ARCHIVE_IDENTITY_INVALID", "JP_GDP_ARCHIVE_RELEASE_IDENTITY_INVALID",
        "JP_GDP_ARCHIVE_SCHEMA_INVALID", "JP_GDP_FUTURE_RELEASE", "JP_GDP_RELEASE_DATE_INVALID",
        "JP_GDP_RELEASE_NOT_LATEST", "JP_GDP_PERIOD_RELEASE_INVALID"),
    "ESRI-Datentabelle nicht bestätigt": (
        "JP_GDP_LEVEL_CSV_AMBIGUOUS", "JP_GDP_CSV_ENCODING_INVALID", "JP_GDP_CSV_RELEASE_PERIOD_CONFLICT",
        "JP_GDP_LEVEL_INVALID", "JP_GDP_PERIOD_SCHEMA_INVALID", "JP_GDP_QUARTER_GAP_OR_DUPLICATE",
        "JP_GDP_SAAR_METADATA_MISSING", "JP_GDP_SERIES_IDENTITY_INVALID", "JP_GDP_YEAR_LABEL_INVALID",
        "JP_GDP_YEAR_MISSING", "JP_GDP_GROWTH_INVALID"),
    "ESRI-Vorjahresquartal fehlt": ("JP_GDP_MATCHING_PRIOR_QUARTER_MISSING",),
    "ESRI-Prüfzeit ungültig": ("JP_GDP_CHECK_TIME_INVALID",),
    "ESRI-Datei zu groß": ("JP_GDP_RESPONSE_TOO_LARGE",),
}
