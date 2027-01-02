"""Keyless official coupon-government yield readers.

The required two-year observation selects the date. Optional yield_5y and
yield_10y are percent per annum from that same row and inherit its source.
A missing or invalid optional field is omitted independently.
"""

import csv
from datetime import date, datetime, timezone
import io
import math
import re

import requests
from bs4 import BeautifulSoup


JAPAN_MOF_CURRENT_URL = (
    "https://www.mof.go.jp/english/policy/jgbs/reference/interest_rate/jgbcme.csv"
)

_CURVE_TENORS = (5, 10)
_ENGLISH_MONTHS = ("January February March April May June July August September "
                   "October November December").split()


def possible_yield_day(currency, day):
    """Exclude weekends and fixed New Year closures, not a full calendar."""
    # US nominal CMT (H.15). Only January 1 itself, no inferred substitute
    # holidays or early closes. https://www.federalreserve.gov/aboutthefed/k8.htm
    if currency == "USD" and (day.month, day.day) == (1, 1):
        return False
    # Bank of Japan: https://www.boj.or.jp/en/about/outline/holi.htm
    return day.weekday() < 5 and not (
        currency == "JPY" and (day.month, day.day) in {(12, 31), (1, 1), (1, 2), (1, 3)}
    )


def timed_rate_request(client, url, *, clock=None, **kwargs):
    """Sample both sides of a policy or bond transfer, including timed-out calls."""
    from live_data import _check_instant, now_utc
    from provider_transport import CollectorTransport
    read = now_utc if clock is None else clock

    def sample():
        try:
            stamp = _check_instant(read())
        except (OSError, OverflowError, TypeError, ValueError):
            stamp = None
        if stamp is None:
            raise ValueError("RATE_CLOCK_UNCONFIRMED")
        if isinstance(client, CollectorTransport):
            client.record_rate_time(stamp)
        return stamp

    start = sample()
    if isinstance(client, CollectorTransport):
        kwargs["rate_check"] = True
    try:
        return client.get(url, **kwargs)
    finally:
        if sample() < start:
            # Do not let a transport fallback hide a failed clock check.
            raise ValueError("RATE_CLOCK_UNCONFIRMED") from None


def validate_yield_response(response, endpoint, params=None):
    """Reject partial or redirected success before interpreting any quoted rates."""
    response.raise_for_status()
    expected = requests.Request("GET", endpoint, params=params).prepare().url
    if (response.status_code != 200 or response.history
            or not isinstance(response.url, str) or response.url != expected
            or any(name.lower() == "content-range" for name in response.headers)):
        raise ValueError("YIELD_RESPONSE_UNCONFIRMED")


_CURRENT = object()


def _market_date(value, code):
    """Allow an explicit calendar day or a qualified instant, never a prefix."""
    from live_data import _check_instant, _strict_stamp
    from pair_comparison import release_day
    if type(value) is date:
        return value
    if type(value) is str and re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}", value):
        try:
            return date.fromisoformat(value)
        except ValueError:
            raise ValueError("YIELD_DATE_INVALID") from None
    instant = _strict_stamp(value) if type(value) is str else _check_instant(value)
    if instant is None:
        raise ValueError("YIELD_DATE_INVALID")
    try:
        return release_day(code, instant)
    except OverflowError:
        raise ValueError("YIELD_DATE_INVALID") from None


def _bounds(target, now, code):
    # A fallback or a second month must use the same upper bound as the
    # first request, even when the response arrives after local midnight.
    check = datetime.now(timezone.utc) if now is _CURRENT else now
    today = _market_date(check, code)
    return today, min(today, _market_date(target, code))


def _mof_value(raw):
    raw = raw.strip()
    if raw in {"", "-", "--"}:
        return None
    # Match the three-decimal JGB display before a float can round or underflow.
    if not re.fullmatch(r"[+-]?[0-9]+(?:\.[0-9]{1,3}0*)?", raw):
        raise ValueError("MOF_OBSERVATION_INVALID")
    value = float(raw)
    if not math.isfinite(value) or not -5 <= value <= 30:
        raise ValueError("MOF_OBSERVATION_INVALID")
    return value


def _mof_curve(header, rows):
    """Same-day duplicate rows must agree for each optional tenor."""
    fields = {}
    for years in _CURVE_TENORS:
        label = f"{years}Y"
        if header.count(label) != 1:
            continue
        index = header.index(label)
        try:
            values = {_mof_value(row[index]) for row in rows}
        except ValueError:
            continue
        if len(values) == 1 and None not in values:
            fields[f"yield_{years}y"] = values.pop()
    return fields


def parse_japan_mof_2y(csv_text, target_date, now=_CURRENT):
    """Return latest eligible MOF 2Y coupon CMT observation, or None.

    MOF publishes the previous business day's closing yields at 09:30 JST.
    Observation dates are not publication timestamps. This parser deliberately
    does not infer a successful release time from a scheduled release time.
    Invalid schemas and conflicting duplicate observations fail closed.
    """
    return _japan_mof_coverage(csv_text, target_date, now)[0]


def _japan_mof_coverage(csv_text, target_date, now):
    """Return the unchanged quote and whether 2Y covers the greatest date in this file."""
    _, target = _bounds(target_date, now, "JPY")
    beyond_target = False
    try:
        rows = list(csv.reader(io.StringIO(csv_text.lstrip("\ufeff")), strict=True))
    except csv.Error as error:
        raise ValueError("MOF_SCHEMA_INVALID") from error
    if len(rows) < 2 or not rows[0]:
        raise ValueError("MOF_SCHEMA_INVALID")
    metadata = [cell.strip() for cell in rows[0]]
    if [cell for cell in metadata[1:] if cell] != ["(Unit : %)"]:
        raise ValueError("MOF_UNIT_INVALID")
    title = re.fullmatch(r"Interest Rate \(([A-Za-z]+) ([0-9]{4})\)", metadata[0])
    if not title or title[1] not in _ENGLISH_MONTHS or title[2] == "0000":
        raise ValueError("MOF_MONTH_INVALID")
    file_month = int(title[2]), _ENGLISH_MONTHS.index(title[1]) + 1
    header = [cell.strip() for cell in rows[1]]
    if header.count("Date") != 1 or header.count("2Y") != 1 or header[0] != "Date":
        raise ValueError("MOF_SERIES_INVALID")
    index = header.index("2Y")
    observations = {}
    curve_rows = {}
    for row in rows[2:]:
        if not row or not any(cell.strip() for cell in row):
            continue
        if not re.fullmatch(r"[0-9]{4}/[0-9]{1,2}/[0-9]{1,2}", row[0].strip()):
            # Only text-only footers may be skipped. A damaged observation
            # must not silently make an older yield look newly verified.
            if any(cell.strip() for cell in row[1:]) or re.match(r"[0-9]", row[0].strip()):
                raise ValueError("MOF_OBSERVATION_INVALID")
            continue
        year, month, day = map(int, row[0].strip().split("/"))
        # Bind the whole file to its caption, not the request month. The
        # previous month can still be current after a weekend or New Year.
        if (year, month) != file_month:
            raise ValueError("MOF_MONTH_INVALID")
        observed = date(year, month, day)
        if observed > target:
            beyond_target = True
            continue
        # Missing separators can move a neighbouring tenor into the 2Y field.
        if len(row) != len(header):
            raise ValueError("MOF_OBSERVATION_INVALID")
        value = _mof_value(row[index])
        if value is not None and not possible_yield_day("JPY", observed):
            raise ValueError("MOF_NONTRADING_DAY")
        if observed in observations and observations[observed] != value:
            raise ValueError("MOF_CONFLICTING_OBSERVATION")
        observations[observed] = value
        curve_rows.setdefault(observed, []).append(row)
    eligible = {day: value for day, value in observations.items() if value is not None}
    if not eligible:
        return None, None
    observed = max(eligible)
    quote = {
        "value": eligible[observed],
        "observation_date": observed.isoformat(),
        "source": "Japan MOF 2Y constant maturity",
        "series_id": "2Y",
        "unit": "percent_per_annum",
        "source_url": JAPAN_MOF_CURRENT_URL,
        **_mof_curve(header, curve_rows[observed]),
    }
    # Later rows were not validated if the requested cutoff excluded them.
    return quote, None if beyond_target else observed == max(observations)


def fetch_japan_mof_2y(target_date, client=None, now=_CURRENT, timeout=15):
    """Fetch current-month data with an injectable requests-compatible client.

    No history endpoint is queried implicitly. Older target dates can therefore
    return None. Transport errors never expose response bodies or request URLs.
    """
    from provider_transport import CollectorTransport
    try:
        today, target = _bounds(target_date, now, "JPY")
        response = timed_rate_request(client or requests, JAPAN_MOF_CURRENT_URL, timeout=timeout, allow_redirects=False)
        validate_yield_response(response, JAPAN_MOF_CURRENT_URL)
        quote, complete = _japan_mof_coverage(response.text, target, today)
    except (requests.RequestException, ValueError, TypeError, AttributeError):
        return None
    if (complete is not None and isinstance(client, CollectorTransport)
            and getattr(client, "durable", False) is True):
        # File shape only, never a market-day, publication or freshness claim.
        try:
            print("Japan MOF CSV LATEST_DATE_HAS_2Y" if complete else "Japan MOF CSV LATER_DATE_NO_2Y")
        except (OSError, ValueError):
            pass
    return quote


TREASURY_XML_URL = 'https://home.treasury.gov/resource-center/data-chart-center/interest-rates/pages/xml'
TREASURY_TEXTVIEW_URL = 'https://home.treasury.gov/resource-center/data-chart-center/interest-rates/TextView'
TREASURY_SOURCE = 'US Treasury nominal 2Y constant maturity'


def _treasury_value(text):
    # float() alone silently accepts corrupted numbers such as "4.7_4".
    # Allow zero padding, never silently round below one basis point.
    if not re.fullmatch(r'[0-9]+(?:\.[0-9]{1,2}0*)?', (text or '').strip()):
        raise ValueError('TREASURY_OBSERVATION_INVALID')
    value = float(text)
    if not math.isfinite(value) or not 0 <= value <= 30:
        raise ValueError('TREASURY_OBSERVATION_INVALID')
    return value


def _treasury_sortable_header(table, requested_month):
    """Check the monthly caption, visible labels and sort keys together."""
    month = int(requested_month[4:])
    captions = table.find_all('caption', recursive=False)
    if not 1 <= month <= 12 or len(captions) != 1:
        raise ValueError('TREASURY_MONTH_INVALID')
    expected = f'Daily Treasury Par Yield Curve Rates - {_ENGLISH_MONTHS[month-1]} {requested_month[:4]}'
    if captions[0].get_text(' ', strip=True) != expected:
        raise ValueError('TREASURY_NOMINAL_TABLE_REQUIRED')
    heads = table.select('thead > tr')
    if len(heads) != 1 or table.find('tr') is not heads[0]:
        raise ValueError('TREASURY_TABLE_ROW_INVALID')
    labels = []
    for cell in heads[0].find_all(['th', 'td'], recursive=False):
        buttons = cell.find_all('button', recursive=False)
        if cell.name != 'th' or len(buttons) != 1:
            raise ValueError('TREASURY_TABLE_ROW_INVALID')
        key = buttons[0].get('data-dfu-sort-key')
        for indicator in buttons[0].select('span.dfu-textview__table-sort-indicator[aria-hidden="true"]'):
            if indicator.get_text(strip=True) not in ('↑', '↓', '↕'):
                raise ValueError('TREASURY_TABLE_ROW_INVALID')
            indicator.decompose()
        # Treasury spells out this one short tenor only in the sort key.
        label = '1.5 Mo' if key == '1.5 Month' else key
        if not label or cell.get_text(' ', strip=True) != label or label in labels:
            raise ValueError('TREASURY_TABLE_ROW_INVALID')
        labels.append(label)
    return labels


def _textview_curve(labels, cells):
    fields = {}
    for years in _CURVE_TENORS:
        label = f"{years} Yr"
        if labels.count(label) != 1:
            continue
        cell = cells[labels.index(label)]
        if cell.find(True) is not None or len(cell.contents) != 1:
            continue
        try:
            fields[f"yield_{years}y"] = _treasury_value(cell.get_text(strip=True))
        except ValueError:
            continue
    return fields


def _textview_rows(rows, header_at, index):
    """Keep the Date through 2 Yr prefix positional, including the header."""
    # A legacy table can have a grouping row above its column labels.
    if any(row.select_one('[rowspan]') for row in rows[:header_at]):
        raise ValueError('TREASURY_TABLE_ROW_INVALID')
    simple = True
    body = []
    occupied = [0] * len(rows)
    for pos in range(header_at, len(rows)):
        cells = rows[pos].find_all(['th', 'td'], recursive=False)
        if not cells:
            continue
        # A span here can put another maturity at the raw 2 Yr index even
        # when the number of cells still matches. Check every source row.
        if len(cells) <= index or any(cell.has_attr('colspan') or cell.has_attr('rowspan')
                                      for cell in cells[:index + 1]):
            raise ValueError('TREASURY_TABLE_ROW_INVALID')
        # Spans strictly to the right cannot shift 2 Yr. Account for them
        # when a row has fewer physical cells, but omit optional tenors.
        width = len(cells) + occupied[pos]
        for cell in cells[index + 1:]:
            if not (cell.has_attr('colspan') or cell.has_attr('rowspan')):
                continue
            simple = False
            cols, height = cell.get('colspan', '1'), cell.get('rowspan', '1')
            if not all(re.fullmatch(r'[1-9][0-9]{0,2}', value) for value in (cols, height)):
                raise ValueError('TREASURY_TABLE_ROW_INVALID')
            width += int(cols) - 1
            for other in range(pos + 1, min(pos + int(height), len(rows))):
                if rows[other].parent is not rows[pos].parent:
                    break
                occupied[other] += int(cols)
        if pos == header_at:
            count, header_width = len(cells), width
        elif len(cells) != count and width != header_width:
            raise ValueError('TREASURY_TABLE_ROW_INVALID')
        else:
            body.append(cells)
    return body, simple


def parse_treasury_textview_2y(html_text, target_date, month, now=_CURRENT):
    """Anchor on the official nominal par-CMT table's exact 2 Yr column.

    This is a second representation of Treasury's daily yield-curve data, not a
    different bond, maturity, or estimator. HTML structure/identity drift fails
    closed. The page's update date is not an observation publication timestamp.
    """
    today, target = _bounds(target_date, now, "USD")
    requested_month = str(month)
    if not re.fullmatch(r'\d{6}', requested_month):
        raise ValueError('TREASURY_MONTH_INVALID')
    soup = BeautifulSoup(html_text, 'html.parser')
    matches = []
    for table in soup.find_all('table'):
        if table.has_attr('data-dfu-textview-table'):
            labels = _treasury_sortable_header(table, requested_month)
            matches.append((table.find_all('tr'), [(0, labels)]))
            continue
        heading = table.find_previous(re.compile(r'^h[1-6]$'))
        if heading is None or heading.get_text(' ', strip=True) != 'Daily Treasury Par Yield Curve Rates':
            continue
        rows = table.find_all('tr')
        headers = []
        for position, row in enumerate(rows):
            cells = row.find_all(['th', 'td'], recursive=False)
            labels = [' '.join(cell.get_text(' ', strip=True).split()) for cell in cells]
            if labels.count('Date') == 1 and labels.count('2 Yr') == 1:
                headers.append((position, labels))
        if headers:
            matches.append((rows, headers))
    if len(matches) != 1 or len(matches[0][1]) != 1:
        raise ValueError('TREASURY_NOMINAL_TABLE_REQUIRED')
    rows, headers = matches[0]
    header_at, labels = headers[0]
    if not labels or labels[0] != 'Date' or labels.count('2 Yr') != 1:
        raise ValueError('TREASURY_2YEAR_REQUIRED')
    index = labels.index('2 Yr')
    observations = {}
    curve_rows = {}
    body, simple_layout = _textview_rows(rows, header_at, index)
    for cells in body:
        raw_date = cells[0].get_text(' ', strip=True)
        if not re.fullmatch(r'\d{2}/\d{2}/\d{4}', raw_date):
            raise ValueError('TREASURY_DATE_INVALID')
        observed = datetime.strptime(raw_date, '%m/%d/%Y').date()
        if observed > today or observed in observations:
            raise ValueError('TREASURY_FUTURE_OR_DUPLICATE_DATE')
        if not possible_yield_day("USD", observed):
            raise ValueError('TREASURY_NONTRADING_DAY')
        if observed.strftime('%Y%m') != requested_month:
            raise ValueError('TREASURY_WRONG_REQUESTED_MONTH')
        raw_value = cells[index].get_text(' ', strip=True)
        observations[observed] = _treasury_value(raw_value)
        curve_rows[observed] = cells
    eligible = {day: value for day, value in observations.items() if day <= target}
    if not eligible:
        return None
    observed = max(eligible)
    curve = _textview_curve(labels, curve_rows[observed]) if simple_layout else {}
    return {'value': eligible[observed], 'observation_date': observed.isoformat(),
            'source': TREASURY_SOURCE + ' (TextView)', 'series_id': 'BC_2YEAR',
            'equivalent_series_id': 'DGS2', 'unit': 'percent_per_annum',
            'source_url': TREASURY_TEXTVIEW_URL + '?type=daily_treasury_yield_curve',
            'published_at': None, **curve}


def _treasury_transport_failure(exc):
    if isinstance(exc, (requests.Timeout, requests.ConnectionError)):
        return True
    if isinstance(exc, requests.HTTPError):
        status = getattr(getattr(exc, 'response', None), 'status_code', None)
        return status in (408, 429) or isinstance(status, int) and 500 <= status <= 599
    return False


def _fetch_treasury_textview_2y(target, month, client, now, timeout):
    params = {'type': 'daily_treasury_yield_curve', 'field_tdr_date_value_month': month.strftime('%Y%m')}
    response = timed_rate_request(client, TREASURY_TEXTVIEW_URL, params=params, timeout=timeout, allow_redirects=False)
    validate_yield_response(response, TREASURY_TEXTVIEW_URL, params)
    return parse_treasury_textview_2y(response.text, target, month.strftime('%Y%m'), now=now)


def _xml_curve(properties, ns):
    fields = {}
    for years in _CURVE_TENORS:
        nodes = properties.findall(f'd:BC_{years}YEAR', ns)
        if len(nodes) != 1:
            continue
        node = nodes[0]
        if (len(node) or node.get('{'+ns['m']+'}null') not in (None, 'false', '0')
                or node.get('{'+ns['m']+'}type') != 'Edm.Double'):
            continue
        try:
            fields[f"yield_{years}y"] = _treasury_value(node.text)
        except ValueError:
            continue
    return fields


def parse_treasury_2y(xml_text, target_date, now=_CURRENT, *, requested_month=None):
    """Direct nominal Treasury CMT, the underlying definition of FRED DGS2.

    FRED DGS2 links H.15 note 9 and Treasury methodology; H.15 note 9 identifies
    these yields as Treasury-interpolated nominal CMTs. Unit: percent per annum.
    Evidence: https://fred.stlouisfed.org/series/DGS2 and
    https://www.federalreserve.gov/releases/h15/ (nominal CMT footnote 9).
    Feed updated is NOT an observation publication time and is never used as one.
    """
    today, target = _bounds(target_date, now, "USD")
    import xml.etree.ElementTree as ET
    if '<!DOCTYPE' in xml_text.upper() or '<!ENTITY' in xml_text.upper():
        raise ValueError('TREASURY_UNSAFE_XML')
    root = ET.fromstring(xml_text)
    ns = {'a': 'http://www.w3.org/2005/Atom', 'd': 'http://schemas.microsoft.com/ado/2007/08/dataservices',
          'm': 'http://schemas.microsoft.com/ado/2007/08/dataservices/metadata'}
    if root.tag != '{'+ns['a']+'}feed' or root.findtext('a:title', namespaces=ns) != 'DailyTreasuryYieldCurveRateData':
        raise ValueError('TREASURY_NOMINAL_FEED_REQUIRED')
    if root.findall('a:link[@rel="next"]', ns):
        raise ValueError('TREASURY_INCOMPLETE_PAGINATED_FEED')
    observations = {}
    curve_rows = {}
    for entry in root.findall('a:entry', ns):
        categories = entry.findall('a:category', ns)
        if len(categories) != 1 or categories[0].get('term') != 'TreasuryDataWarehouseModel.DailyTreasuryYieldCurveRateDatum':
            raise ValueError('TREASURY_SERIES_INVALID')
        properties = entry.findall('a:content/m:properties', ns)
        if len(properties) != 1:
            raise ValueError('TREASURY_PROPERTIES_INVALID')
        dates, values = properties[0].findall('d:NEW_DATE', ns), properties[0].findall('d:BC_2YEAR', ns)
        if len(dates) != 1 or len(values) != 1:
            raise ValueError('TREASURY_2YEAR_REQUIRED')
        stamp, node = dates[0], values[0]
        # ElementTree .text stops at a nested element. A prefix such as
        # "4" in a damaged 4.37 field must never become a valid rate.
        null_attr = '{'+ns['m']+'}null'
        if any(len(field) or field.get(null_attr) not in (None, 'false', '0')
               for field in (stamp, node)):
            raise ValueError('TREASURY_OBSERVATION_UNAVAILABLE')
        if stamp.get('{'+ns['m']+'}type') != 'Edm.DateTime' or not re.fullmatch(r'\d{4}-\d{2}-\d{2}T00:00:00', stamp.text or ''):
            raise ValueError('TREASURY_DATE_INVALID')
        observed = date.fromisoformat(stamp.text[:10])
        if observed > today or observed in observations:
            raise ValueError('TREASURY_FUTURE_OR_DUPLICATE_DATE')
        if not possible_yield_day("USD", observed):
            raise ValueError('TREASURY_NONTRADING_DAY')
        if requested_month is not None and observed.strftime('%Y%m') != requested_month:
            raise ValueError('TREASURY_WRONG_REQUESTED_MONTH')
        if node.get('{'+ns['m']+'}type') != 'Edm.Double':
            raise ValueError('TREASURY_OBSERVATION_UNAVAILABLE')
        observations[observed] = _treasury_value(node.text)
        curve_rows[observed] = properties[0]
    eligible = {day: value for day,value in observations.items() if day <= target}
    if not eligible:
        return None
    observed = max(eligible)
    return {'value': eligible[observed], 'observation_date': observed.isoformat(),
            'source': 'US Treasury nominal 2Y constant maturity', 'series_id': 'BC_2YEAR',
            'equivalent_series_id': 'DGS2', 'unit': 'percent_per_annum',
            'source_url': TREASURY_XML_URL + '?data=daily_treasury_yield_curve',
            'published_at': None, **_xml_curve(curve_rows[observed], ns)}


def fetch_treasury_2y(target_date, client=None, now=_CURRENT, timeout=20):
    """Use Treasury XML; try its official TextView only on transport failure.

    At month boundaries weekends/holidays may precede the first observation.
    Invalid or null XML observations raise, never trigger HTML or older-month
    fallback. A TextView schema/value conflict also raises and fails closed.
    """
    from datetime import timedelta
    today, target = _bounds(target_date, now, "USD")
    # Before the first possible close, a new monthly file may not exist yet.
    # Select the month before making any request. A 404 is still terminal.
    latest = target
    while not possible_yield_day("USD", latest):
        if latest == date.min:
            return None
        latest -= timedelta(days=1)
    before_first_session = latest.month != target.month
    month = latest.replace(day=1)
    transport = client or requests
    for attempt in range(2):
        try:
            params = {'data': 'daily_treasury_yield_curve', 'field_tdr_date_value_month': month.strftime('%Y%m')}
            response = timed_rate_request(transport, TREASURY_XML_URL, params=params, timeout=timeout, allow_redirects=False)
            validate_yield_response(response, TREASURY_XML_URL, params)
        except requests.RequestException as exc:
            if not _treasury_transport_failure(exc):
                raise
            result = _fetch_treasury_textview_2y(target, month, transport, today, timeout)
        else:
            result = parse_treasury_2y(response.text, target, now=today,
                                       requested_month=month.strftime('%Y%m'))
        if result is not None:
            if result['observation_date'][:7] != month.strftime('%Y-%m'):
                raise ValueError('TREASURY_WRONG_REQUESTED_MONTH')
            # A partial previous month cannot establish the latest close.
            if before_first_session and result['observation_date'] != latest.isoformat():
                return None
            return result
        if before_first_session or attempt or target.day > 5 or month == date.min:
            # Only a validated empty current month in the first five days
            # permits a second month. Never step back two months.
            return None
        month = (month - timedelta(days=1)).replace(day=1)
    return None
