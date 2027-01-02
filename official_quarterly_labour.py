"""Official, keyless quarterly SA unemployment observations for NZ and Switzerland.

Only current-release metadata is asserted, never historical vintage availability.
Age limits and signal eligibility belong to the caller. Transport is injectable.
"""
import calendar
import csv
import hashlib
import html
import io
import json
import math
import re
from datetime import datetime, timezone
from html.parser import HTMLParser
from zoneinfo import ZoneInfo

import requests

NZ_BASE = 'https://www.stats.govt.nz/information-releases/'
# Official CKAN Action API, direct host specified by the publisher.
# https://handbook.opendata.swiss/de/content/nutzen/api-nutzen.html
CH_CATALOG = 'https://ckan.opendata.swiss/api/3/action/package_search'
CH_TITLE = ('Erwerbslosenquote gemäss ILO nach Geschlecht, Nationalität und Altersgruppen, '
            'brutto- und saisonbereinigte Werte. Durchschnittliche Quartalswerte')
CH_TABLE = 'https://www.bfs.admin.ch/asset/de/ts-x-03.03.01.03b'
CH_RIGHTS = 'https://opendata.swiss/terms-of-use#terms_by'
MONTHS = {name: i for i, name in enumerate(calendar.month_name) if name}


_SYSTEM_CLOCK = object()


def _now(now):
    from live_data import _check_instant
    checked = _check_instant(datetime.now(timezone.utc) if now is _SYSTEM_CLOCK else now)
    if checked is None:
        raise ValueError('LABOUR_CHECK_TIME_REQUIRES_TIMEZONE')
    return checked


def _end(year, quarter):
    month = quarter * 3
    return datetime(year, month, calendar.monthrange(year, month)[1]).date()


def _rate(raw):
    if isinstance(raw, bool):
        raise ValueError('LABOUR_RATE_INVALID')
    value = float(raw)
    if not math.isfinite(value) or not 0 <= value <= 25:
        raise ValueError('LABOUR_RATE_INVALID')
    return value


def _timestamp(raw):
    value = datetime.fromisoformat(str(raw).replace('Z', '+00:00'))
    if value.tzinfo is None:
        raise ValueError('LABOUR_PUBLICATION_TIMEZONE_MISSING')
    return value.astimezone(timezone.utc)


class _PageData(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.documents = []

    def handle_starttag(self, tag, attrs):
        value = dict(attrs).get('data-value')
        if value is not None:
            try:
                document = json.loads(value)
            except (ValueError, TypeError):
                return
            if isinstance(document, dict):
                self.documents.append(document)


def _text(value):
    if isinstance(value, str):
        return re.sub(r'<[^>]+>', ' ', html.unescape(value))
    if isinstance(value, dict):
        return ' '.join(_text(x) for x in value.values())
    if isinstance(value, list):
        return ' '.join(_text(x) for x in value)
    return ''


def parse_nz_labour(page, *, year, quarter, now=_SYSTEM_CLOCK, source_url=None):
    """Parse exact release graph, keeping the total SA survey separate from sexes."""
    checked = _now(now)
    if quarter not in (1, 2, 3, 4):
        raise ValueError('NZ_LABOUR_QUARTER_INVALID')
    period_end = _end(year, quarter)
    if period_end > checked.date():
        raise ValueError('NZ_LABOUR_FUTURE_PERIOD')
    title = f'Labour market statistics: {calendar.month_name[quarter * 3]} {year} quarter'
    parser = _PageData()
    parser.feed(page)
    releases = [x for x in parser.documents if x.get('Title') == title]
    if len(releases) != 1:
        raise ValueError('NZ_LABOUR_RELEASE_IDENTITY_INVALID')
    release = releases[0]
    publication = datetime.strptime(release['DateTaxonomyTerm']['PublicationDate'], '%Y-%m-%d %H:%M:%S')
    publication = publication.replace(tzinfo=ZoneInfo('Pacific/Auckland')).astimezone(timezone.utc)
    if publication > checked or publication.astimezone(ZoneInfo('Pacific/Auckland')).date() < period_end:
        raise ValueError('NZ_LABOUR_PUBLICATION_INVALID')
    media = release.get('FeaturedMedia', {})
    heading = media.get('GraphHeading', '')
    if not re.fullmatch(r'Unemployment rate by sex, seasonally adjusted, [A-Za-z]+ \d{4}[–-]'
                        + re.escape(f'{calendar.month_name[quarter * 3]} {year} quarters'), heading):
        raise ValueError('NZ_LABOUR_SURVEY_IDENTITY_INVALID')
    values = []
    for group in media.get('SeriesData', []):
        rows = list(csv.reader(io.StringIO(group.get('GraphCsvData', ''))))
        if not rows or rows[0][0] != 'Quarter':
            raise ValueError('NZ_LABOUR_CSV_HEADER_INVALID')
        headers = rows[0][1:]
        if len(headers) != len(set(headers)):
            raise ValueError('NZ_LABOUR_DUPLICATE_PERIOD')
        periods = []
        for column in headers:
            match = re.fullmatch(r'(Mar|Jun|Sep|Sept|Dec)-(\d{2})', column)
            if not match:
                raise ValueError('NZ_LABOUR_PERIOD_INVALID')
            q = {'Mar': 1, 'Jun': 2, 'Sep': 3, 'Sept': 3, 'Dec': 4}[match[1]]
            # StatsNZ graph uses two-digit years. Resolve relative to the release.
            y = (year // 100) * 100 + int(match[2])
            if y > year + 1:
                y -= 100
            end = _end(y, q)
            if end > period_end:
                raise ValueError('NZ_LABOUR_FUTURE_GRAPH_PERIOD')
            periods.append(end)
        if len(periods) != len(set(periods)):
            raise ValueError('NZ_LABOUR_DUPLICATE_PERIOD')
        if not periods or max(periods) != period_end:
            raise ValueError('NZ_LABOUR_LATEST_PERIOD_MISSING')
        totals = [row for row in rows[1:] if row and row[0] == 'Total']
        if len(totals) != 1 or len(totals[0]) != len(rows[0]):
            raise ValueError('NZ_LABOUR_TOTAL_INVALID')
        values.append(_rate(totals[0][1 + periods.index(period_end)]))
    if not values or len(set(values)) != 1:
        raise ValueError('NZ_LABOUR_VALUE_CONFLICT')
    due_dates = set()
    body = re.sub(r'\s+', ' ', _text(release))
    pattern = (r'Labour market statistics: (March|June|September|December) (\d{4}) quarter'
               r'\s+will be released on\s+(\d{1,2}) ([A-Za-z]+) (\d{4})')
    for month, next_year, day, due_month, due_year in re.findall(pattern, body):
        next_end = _end(int(next_year), MONTHS[month] // 3)
        if next_end <= period_end:
            continue
        due = datetime(int(due_year), MONTHS[due_month], int(day), tzinfo=ZoneInfo('Pacific/Auckland'))
        if due.date() < next_end or due <= publication:
            raise ValueError('NZ_LABOUR_NEXT_RELEASE_INVALID')
        due_dates.add(due.astimezone(timezone.utc))
    if len(due_dates) > 1:
        raise ValueError('NZ_LABOUR_NEXT_RELEASE_CONFLICT')
    return {'value': values[0], 'date': period_end.isoformat(),
            'reference_period': f'{year}-Q{quarter}', 'unit': 'percent of labour force',
            'frequency': 'quarterly', 'seasonal_adjustment': 'SA', 'source': 'Stats NZ',
            'source_url': source_url or NZ_BASE + f'labour-market-statistics-{calendar.month_name[quarter * 3].lower()}-{year}-quarter/',
            'series_id': 'HLFS:unemployment_rate:Total:SA:Q', 'checked_at': checked.isoformat(),
            'published_at': publication.isoformat(),
            'next_due_at': next(iter(due_dates)).isoformat() if due_dates else None,
            'next_due_precision': 'date_only_start_of_NZ_day' if due_dates else None,
            'reuse_terms': 'https://creativecommons.org/licenses/by/4.0/'}


def fetch_nz_labour(*, now=_SYSTEM_CLOCK, session=None):
    """Probe last completed quarter first; only genuine 404 permits older release."""
    checked = _now(now)
    local = checked.astimezone(ZoneInfo('Pacific/Auckland'))
    serial = local.year * 4 + (local.month - 1) // 3 - 1
    transport = session or requests
    for offset in range(3):
        year, q0 = divmod(serial - offset, 4)
        quarter = q0 + 1
        url = NZ_BASE + f'labour-market-statistics-{calendar.month_name[quarter * 3].lower()}-{year}-quarter/'
        response = transport.get(url, timeout=20)
        if response.status_code == 404:
            continue
        response.raise_for_status()
        return parse_nz_labour(response.text, year=year, quarter=quarter, now=checked, source_url=url)
    return None


def select_ch_labour_resources(payload, *, now=_SYSTEM_CLOCK):
    """Keep the original three-field public projection, without resource hashes."""
    return [row for row, _ in _ch_resources(payload, _now(now))]


def _ch_resources(payload, checked, *, wire=False):
    """Bind the latest published issue to a public BFS resource before downloading it."""
    if not isinstance(payload, dict) or not isinstance(payload.get('result'), dict):
        raise ValueError('CH_LABOUR_CATALOG_INVALID')
    result = payload['result']
    packages = result.get('results')
    if (payload.get('success') is not True or not isinstance(packages, list)
            or type(result.get('count')) is not int or result['count'] != len(packages) or len(packages) > 100
            or not all(isinstance(p, dict) for p in packages)):
        raise ValueError('CH_LABOUR_CATALOG_INCOMPLETE')
    # Old, projected metadata lacks the CKAN envelope. Never downgrade a
    # complete response to it, even if a newer package has missing fields.
    full = wire or 'help' in payload or any('id' in p for p in packages)

    def matches(row, **expected):
        return isinstance(row, dict) and all(
            type(row.get(k)) is type(v) and row[k] == v
            for k, v in expected.items() if full or k in row)

    def linked(parent, child, key):
        if not full and key not in child:
            return True
        identifier = parent.get('id')
        return isinstance(identifier, str) and bool(identifier.strip()) and child.get(key) == identifier

    candidates = {}
    for package in packages:
        title = package.get('title')
        if not isinstance(title, dict) or title.get('de') != CH_TITLE:
            if package.get('url') == CH_TABLE or (full and not package.get('url')):
                raise ValueError('CH_LABOUR_TITLE_INVALID')
            continue
        org = package.get('organization')
        if (not matches(package, url=CH_TABLE, private=False, state='active')
                or not matches(org, state='active', is_organization=True)
                or org.get('name') != 'bundesamt-fur-statistik-bfs'
                or not linked(org, package, 'owner_org')):
            raise ValueError('CH_LABOUR_PUBLISHER_INVALID')
        if full or 'publisher' in package:
            publisher = package.get('publisher')
            if (not isinstance(publisher, dict) or publisher.get('url') != 'https://www.bfs.admin.ch/'
                    or not isinstance(publisher.get('name'), dict)
                    or publisher['name'].get('de') != 'Bundesamt für Statistik'):
                raise ValueError('CH_LABOUR_PUBLISHER_INVALID')
        slug = package.get('name')
        if not isinstance(slug, str) or not re.fullmatch(r'[a-z0-9-]+', slug):
            raise ValueError('CH_LABOUR_DATASET_URL_INVALID')
        dataset_url = 'https://opendata.swiss/dataset/' + slug
        release = _timestamp(package.get('issued')) if full or 'issued' in package else None
        resources = package.get('resources')
        if not isinstance(resources, list) or not all(isinstance(r, dict) for r in resources):
            raise ValueError('CH_LABOUR_RESOURCE_INVALID')
        # A newer matching publication with no usable CSV must block an
        # older issue. Non-CSV siblings are not evidence of availability.
        files = [r for r in resources if str(r.get('format', '')).upper() == 'CSV']
        if not files:
            raise ValueError('CH_LABOUR_CSV_MISSING')
        for resource in files:
            url = resource.get('url')
            if (resource.get('rights') != CH_RIGHTS or not isinstance(url, str)
                    or not re.fullmatch(r'https://dam-api\.bfs\.admin\.ch/hub/api/dam/assets/[0-9]+/master', url)
                    or not matches(resource, state='active', license=CH_RIGHTS, download_url=url, media_type='text/csv')
                    or not linked(package, resource, 'package_id')):
                raise ValueError('CH_LABOUR_RESOURCE_INVALID')
            checksum = resource.get('hash')
            if (full or 'hash' in resource) and (
                    not isinstance(checksum, str) or not re.fullmatch('[a-f0-9]{32}', checksum)):
                raise ValueError('CH_LABOUR_HASH_INVALID')
            issued = _timestamp(resource.get('issued'))
            if release is not None and release != issued:
                raise ValueError('CH_LABOUR_RELEASE_CONFLICT')
            if issued > checked:
                continue
            key = issued, url, dataset_url
            if key in candidates and candidates[key] != checksum:
                raise ValueError('CH_LABOUR_HASH_CONFLICT')
            candidates[key] = checksum
    latest = max((key[0] for key in candidates), default=None)
    return [({'issued': issued.isoformat(), 'url': url, 'source_url': dataset_url}, candidates[issued, url, dataset_url])
            for issued, url, dataset_url in sorted(candidates) if issued == latest]


def parse_ch_labour(content, *, published_at, source_url, now=_SYSTEM_CLOCK):
    checked = _now(now)
    published = _timestamp(published_at)
    if published > checked:
        raise ValueError('CH_LABOUR_FUTURE_PUBLICATION')
    text = content.decode('utf-8-sig') if isinstance(content, bytes) else content.lstrip('\ufeff')
    reader = csv.DictReader(io.StringIO(text))
    required = {'INDICATORS_HRCHY', 'INDICATORS_DE', 'SEASON_D', 'DETAILS_DE', 'PERIOD', 'FREQ', 'MEASURE_DE', 'VALUE', 'STATUS'}
    if not reader.fieldnames or not required.issubset(reader.fieldnames) or len(reader.fieldnames) != len(set(reader.fieldnames)):
        raise ValueError('CH_LABOUR_CSV_HEADER_INVALID')
    values = {}
    for row in reader:
        if row.get('INDICATORS_HRCHY') != 'P' or row.get('SEASON_D') != 'saisonbereinigte':
            continue
        if any(row.get(k) != v for k, v in {'INDICATORS_DE': 'TOTAL', 'DETAILS_DE': 'Total', 'FREQ': 'Q',
                                           'MEASURE_DE': 'Durchschnittliche Quartalswerte', 'STATUS': 'A'}.items()):
            raise ValueError('CH_LABOUR_TOTAL_METADATA_INVALID')
        match = re.fullmatch(r'(\d{4})-Q([1-4])', row.get('PERIOD', ''))
        if not match:
            raise ValueError('CH_LABOUR_PERIOD_INVALID')
        year, quarter = map(int, match.groups())
        end = _end(year, quarter)
        if end > checked.date() or end > published.date():
            raise ValueError('CH_LABOUR_FUTURE_PERIOD')
        value = _rate(row['VALUE'])
        if end in values and values[end] != value:
            raise ValueError('CH_LABOUR_VALUE_CONFLICT')
        values[end] = value
    if not values:
        raise ValueError('CH_LABOUR_TOTAL_MISSING')
    end = max(values)
    from source_contracts import scheduled_releases
    next_due = None
    precision = None
    for release in scheduled_releases('CHF', 'Arbeitsmarkt'):
        due = _timestamp(release['due_at'])
        minimum = datetime.fromisoformat(release['minimum_period_start']).date()
        if checked >= due and end < minimum:
            raise ValueError('CH_LABOUR_RELEASE_DUE')
        if checked < due:
            if end >= minimum:
                raise ValueError('CH_LABOUR_BEFORE_PLANNED_RELEASE')
            if next_due is None or due < next_due:
                next_due, precision = due, release['next_due_precision']
    return {'value': values[end], 'date': end.isoformat(), 'reference_period': f'{end.year}-Q{end.month // 3}',
            'unit': 'percent of labour force', 'frequency': 'quarterly', 'seasonal_adjustment': 'SA',
            'source': 'BFS (Swiss Labour Force Survey, ILO)', 'source_url': source_url,
            'series_id': 'BFS:ts-x-03.03.01.03b:P:SA:Q', 'checked_at': checked.isoformat(),
            'published_at': published.isoformat(),
            'next_due_at': next_due.isoformat() if next_due else None,
            'next_due_precision': precision, 'needs_hourly_check': True, 'reuse_terms': CH_RIGHTS}


def _check_ch_response(response, expected):
    response.raise_for_status()
    if (type(response.status_code) is not int or response.status_code != 200
            or response.url != expected or response.history
            or any(name.lower() == 'content-range' for name in response.headers)):
        raise ValueError('CH_LABOUR_RESPONSE_INVALID')


def fetch_ch_labour(*, now=_SYSTEM_CLOCK, session=None):
    from provider_transport import swiss_asset_get
    checked = _now(now)
    transport = session or requests
    params = {'q': '"Erwerbslosenquote gemäss ILO nach Geschlecht, Nationalität und Altersgruppen"', 'rows': 100}
    expected = requests.Request('GET', CH_CATALOG, params=params).prepare().url
    # Give a slow catalogue response more time within this single request.
    # The asset timeout and the one-hour freshness limit are independent.
    response = transport.get(CH_CATALOG, params=params, timeout=(20, 30), allow_redirects=False)
    _check_ch_response(response, expected)
    # A real CKAN body is never a sparse, pre-parsed metadata projection.
    def unique(fields):
        row = dict(fields)
        if len(row) != len(fields):
            raise ValueError('CH_LABOUR_CATALOG_AMBIGUOUS')
        return row

    raw = getattr(response, 'content', None)
    payload = json.loads(raw, object_pairs_hook=unique) if raw else response.json()
    resources = _ch_resources(payload, checked, wire=bool(raw))
    observations = []
    for resource, checksum in resources:
        response = swiss_asset_get(transport, resource['url'], timeout=20, operation='labour')
        _check_ch_response(response, resource['url'])
        body = response.content
        # CKAN reports this legacy checksum to identify the exact CSV bytes.
        if checksum is not None and hashlib.md5(body, usedforsecurity=False).hexdigest() != checksum:
            raise ValueError('CH_LABOUR_HASH_MISMATCH')
        observations.append(parse_ch_labour(body, published_at=resource['issued'],
                                            source_url=resource['source_url'], now=checked))
    if not observations:
        return None
    if len({(x['reference_period'], x['value']) for x in observations}) != 1:
        raise ValueError('CH_LABOUR_RELEASE_CONFLICT')
    return observations[0]


def fetch_quarterly_labour(currency, *, now=_SYSTEM_CLOCK, session=None):
    """Common collector entrypoint; no currencies or definitions are substituted."""
    if currency == 'NZD':
        result = fetch_nz_labour(now=now, session=session)
    elif currency == 'CHF':
        result = fetch_ch_labour(now=now, session=session)
    else:
        raise ValueError('QUARTERLY_LABOUR_CURRENCY_NOT_SUPPORTED')
    if result is not None:
        result['period_label'] = 'Saisonbereinigte Quartalsquote'
    return result


JP_LABOUR_FILE = 'https://www.e-stat.go.jp/en/stat-search/file-download?fileKind=0&statInfId=000031831358'
JP_LABOUR_METADATA = 'https://www.e-stat.go.jp/en/stat-search/files?stat_infid=000031831358'
JP_LABOUR_RESULTS = 'https://www.stat.go.jp/english/data/roudou/result.html'
JP_LABOUR_CALENDAR = 'https://www.stat.go.jp/english/data/roudou/1543.html'
JP_LABOUR_RIGHTS = 'https://www.stat.go.jp/english/info/riyou.html'
# Exact normalized headers of the existing 1-a-1 workbook, verified 2026-10-03.
# The title and SA label are repeated above both groups of observation columns.
JP_LABOUR_TITLE = ('Historical data 1 a-1 Major items (Labour force, Employed person, '
                   'Employee, Unemployed person, Not in labour force, Unemployment rate) '
                   '- Whole Japan, Monthly Data')
JP_LABOUR_SA_LABEL = '季節調整値 Seasonally adjusted series'
JP_LABOUR_NOTE_TEXTS = frozenset(('「※注_Notes」シートを参照',
                                'Please refer to "※注_Notes" the sheet.'))


def _jp_space(value):
    return re.sub(r'\s+', ' ', str(value or '')).strip()


def parse_japan_labour_metadata(metadata_html, calendar_html, *, now=_SYSTEM_CLOCK):
    """Bind the release to the existing e-Stat file, then check its calendar.

    The overview no longer states its monthly period or publication date.
    e-Stat's date and time has no verified timezone here: retain only its date,
    never promote the displayed clock to an observed publication timestamp.
    """
    from bs4 import BeautifulSoup
    from urllib.parse import parse_qsl, urljoin, urlsplit
    page = BeautifulSoup(metadata_html, 'html.parser')
    headings = [x for x in page.select('th.stat-resource_item')
                if _jp_space(x.get_text(' ', strip=True)) == 'Statistics code']
    if len(headings) != 1 or headings[0].find_parent('table') is None:
        raise ValueError('JP_LABOUR_METADATA_AMBIGUOUS')
    fields = {}
    for tr in headings[0].find_parent('table').find_all('tr'):
        cells = tr.find_all(['td', 'th'], recursive=False)
        if len(cells) < 2 or 'stat-resource_item' not in cells[0].get('class', []):
            continue
        key = _jp_space(cells[0].get_text(' ', strip=True))
        if key in fields:
            raise ValueError('JP_LABOUR_METADATA_AMBIGUOUS')
        fields[key] = _jp_space(cells[1].get_text(' ', strip=True))
    expected = {
        'Statistics name': 'Labour Force Survey',
        'Statistics code': '00200531',
        'Dataset category0': 'Labour force survey (Public documents, Historical data)',
        'Dataset category1': 'Historical data',
        'Dataset category2': 'Basic tabulation',
        'Table number': '1-a-1',
        'Table category1': '[Monthly figures - Results of whole Japan] Seasonally adjusted series and Original series',
        'Statistical table name': 'Major items (Labour force, Employed person, Employee, Unemployed person, Not in labour force, Unemployment rate)',
        'Publisher': 'Ministry of Internal Affairs and Communications',
        'Tabulation area': 'Nationwide',
    }
    if any(fields.get(key) != value for key, value in expected.items()):
        raise ValueError('JP_LABOUR_METADATA_IDENTITY_INVALID')
    downloads = page.select('a.stat-download_icon_top[href]')
    if len(downloads) != 1:
        raise ValueError('JP_LABOUR_METADATA_DOWNLOAD_AMBIGUOUS')
    link = urlsplit(urljoin(JP_LABOUR_METADATA, downloads[0]['href']))
    approved = urlsplit(JP_LABOUR_FILE)
    if ((link.scheme, link.netloc, link.path) != (approved.scheme, approved.netloc, approved.path)
            or link.fragment or sorted(parse_qsl(link.query, keep_blank_values=True))
            != sorted(parse_qsl(approved.query))):
        raise ValueError('JP_LABOUR_METADATA_DOWNLOAD_MISMATCH')
    match = re.fullmatch(r'(\d{4}) ([A-Za-z]{3})\.', fields.get('Survey date', ''))
    months = {name[:3]: number for name, number in MONTHS.items()}
    if not match or match[2] not in months:
        raise ValueError('JP_LABOUR_METADATA_PERIOD_INVALID')
    year, month = int(match[1]), months[match[2]]
    try:
        released = datetime.strptime(fields.get('Published date and time', ''), '%Y-%m-%d %H:%M').date()
        end = datetime(year, month, calendar.monthrange(year, month)[1]).date()
    except ValueError as exc:
        raise ValueError('JP_LABOUR_METADATA_PUBLICATION_INVALID') from exc
    if released <= end:
        raise ValueError('JP_LABOUR_METADATA_PUBLICATION_INVALID')
    result = _japan_labour_calendar(f'{year:04d}-{month:02d}', released, calendar_html, now=now)
    result['publication_basis'] = ('Amtliche e-Stat-Metadaten derselben Datei; Referenzmonat und '
                                   'Veröffentlichungsdatum mit unabhängigem amtlichem Kalender abgeglichen')
    return result


def parse_japan_labour_release(results_html, calendar_html, *, now=_SYSTEM_CLOCK):
    """Validate the published monthly period against the independent release calendar.

    Calendar dates are not observed publication times. Conservatively expire at
    the next release's start of day in Japan, explicitly labelled as date-only.
    """
    from bs4 import BeautifulSoup
    checked = _now(now)
    releases = []
    for tr in BeautifulSoup(results_html, 'html.parser').find_all('tr'):
        cells = [_jp_space(x.get_text(' ', strip=True)) for x in tr.find_all(['td', 'th'], recursive=False)]
        if cells and cells[0] == 'Monthly':
            if len(cells) < 2:
                raise ValueError('JP_LABOUR_RELEASE_INVALID')
            match = re.fullmatch(r'- ([A-Za-z]+) (\d{4}) - \(Released on ([A-Za-z]+) (\d{1,2}), (\d{4})\) Main results', cells[1])
            if not match:
                raise ValueError('JP_LABOUR_RELEASE_INVALID')
            month, year, release_month, day, release_year = match.groups()
            period = f'{int(year):04d}-{MONTHS[month]:02d}'
            released = datetime(int(release_year), MONTHS[release_month], int(day)).date()
            releases.append((period, released))
    if len(releases) != 1:
        raise ValueError('JP_LABOUR_RELEASE_IDENTITY_INVALID')
    period, released = releases[0]
    return _japan_labour_calendar(period, released, calendar_html, now=checked)


def _japan_labour_calendar(period, released, calendar_html, *, now=_SYSTEM_CLOCK):
    """Both release formats must agree with the independent official calendar."""
    from bs4 import BeautifulSoup
    checked = _now(now)
    local_day = checked.astimezone(ZoneInfo('Asia/Tokyo')).date()
    if released > local_day:
        raise ValueError('JP_LABOUR_FUTURE_RELEASE')
    schedule = {}
    year = None
    for tr in BeautifulSoup(calendar_html, 'html.parser').find_all('tr'):
        cells = [_jp_space(x.get_text(' ', strip=True)) for x in tr.find_all(['td', 'th'], recursive=False)]
        if len(cells) != 4 or cells[0] == 'Reference month':
            continue
        match = re.match(r'(?:(\d{4}) )?([A-Za-z]+)(?:,|$)', cells[0])
        due_match = re.fullmatch(r'([A-Za-z]+) (\d{1,2})(?:, (\d{4}))?', cells[1])
        if not match or not due_match or match[2] not in MONTHS or due_match[1] not in MONTHS:
            raise ValueError('JP_LABOUR_CALENDAR_INVALID')
        if match[1]:
            year = int(match[1])
        if year is None:
            raise ValueError('JP_LABOUR_CALENDAR_YEAR_MISSING')
        month = MONTHS[match[2]]
        due_year = int(due_match[3]) if due_match[3] else year
        due = datetime(due_year, MONTHS[due_match[1]], int(due_match[2])).date()
        end = datetime(year, month, calendar.monthrange(year, month)[1]).date()
        key = f'{year:04d}-{month:02d}'
        if due <= end or key in schedule:
            raise ValueError('JP_LABOUR_CALENDAR_CONFLICT')
        schedule[key] = due
    if schedule.get(period) != released:
        raise ValueError('JP_LABOUR_RELEASE_CALENDAR_CONFLICT')
    ordered_dates = [schedule[p] for p in sorted(schedule)]
    if any(later < earlier for earlier, later in zip(ordered_dates, ordered_dates[1:])):
        raise ValueError('JP_LABOUR_CALENDAR_CONFLICT')
    newer = [(p, d) for p, d in schedule.items() if p > period]
    if not newer:
        raise ValueError('JP_LABOUR_NEXT_RELEASE_UNKNOWN')
    next_period, next_day = min(newer)
    y, m = map(int, period.split('-'))
    serial = y * 12 + m
    expected_y, expected_m0 = divmod(serial, 12)
    if next_period != f'{expected_y:04d}-{expected_m0 + 1:02d}':
        raise ValueError('JP_LABOUR_CALENDAR_GAP')
    if any(day <= local_day for _, day in newer):
        raise ValueError('JP_LABOUR_NEW_RELEASE_DUE')
    return {'reference_period': period, 'release_date_known': released.isoformat(),
            'next_due_at': datetime.combine(next_day, datetime.min.time(), ZoneInfo('Asia/Tokyo')).astimezone(timezone.utc).isoformat()}


def parse_japan_labour(content, release, *, now=_SYSTEM_CLOCK):
    """Read official historical 1-a-1 SA both-sexes rate; reject incomplete periods."""
    from openpyxl import load_workbook
    checked = _now(now)
    workbook = load_workbook(io.BytesIO(content), read_only=True, data_only=True)
    try:
        if '季節調整値' not in workbook.sheetnames:
            raise ValueError('JP_LABOUR_SA_SHEET_MISSING')
        rows = list(workbook['季節調整値'].iter_rows(values_only=True))
    finally:
        workbook.close()
    if len(rows) < 11 or len(rows[6]) != 22:
        raise ValueError('JP_LABOUR_SCHEMA_INVALID')
    if (any(_jp_space(rows[1][column]) != JP_LABOUR_TITLE for column in (4, 13)) or
            any(_jp_space(rows[4][column]) != JP_LABOUR_SA_LABEL for column in (4, 13)) or
            _jp_space(rows[6][19]) != 'Unemployment rate (percent)' or
            _jp_space(rows[8][19]) != 'Both sexes'):
        raise ValueError('JP_LABOUR_SERIES_IDENTITY_INVALID')
    values = {}
    year, last_month = None, None
    for row in rows[10:]:
        month_match = re.fullmatch(r'(\d{1,2})月', _jp_space(row[1]))
        if not month_match:
            def empty(cell):
                return cell is None or (isinstance(cell, str) and not cell.strip())
            if all(empty(cell) for cell in row):
                continue
            # The two original trailing Notes rows contain only identical
            # E/N references; A/B and every observation column are empty.
            # A malformed rate is still data, not permission to skip a row.
            note = _jp_space(row[4])
            if (note in JP_LABOUR_NOTE_TEXTS and _jp_space(row[13]) == note and
                    all(empty(cell) for column, cell in enumerate(row) if column not in (4, 13))):
                continue
            raise ValueError('JP_LABOUR_UNRECOGNIZED_DATA_PERIOD')
        month = int(month_match[1])
        if not 1 <= month <= 12:
            raise ValueError('JP_LABOUR_MONTH_INVALID')
        label = _jp_space(row[0])
        if label == '※注_Notes':
            label = ''  # Official note marker, not a year reset.
        explicit_year = None
        if re.fullmatch(r'\d{4}', label):
            explicit_year = int(label)
        elif label:
            era = re.fullmatch(r'(昭和|平成|令和)\s*(\d+|元)年', label)
            if not era:
                raise ValueError('JP_LABOUR_YEAR_INVALID')
            explicit_year = {'昭和': 1925, '平成': 1988, '令和': 2018}[era[1]] + (1 if era[2] == '元' else int(era[2]))
        if year is None:
            if explicit_year is None:
                raise ValueError('JP_LABOUR_YEAR_MISSING')
            year = explicit_year
        else:
            expected_year = year + (1 if last_month == 12 and month == 1 else 0)
            if month != last_month % 12 + 1 or (explicit_year is not None and explicit_year != expected_year):
                raise ValueError('JP_LABOUR_PERIOD_SEQUENCE_INVALID')
            year = expected_year
        last_month = month
        if row[19] is None:
            continue
        period = f'{year:04d}-{month:02d}'
        if period > release['reference_period']:
            raise ValueError('JP_LABOUR_UNCONFIRMED_PERIOD')
        values[period] = _rate(row[19])
    if not values or max(values) != release['reference_period']:
        raise ValueError('JP_LABOUR_LATEST_PERIOD_MISSING')
    period = max(values)
    year, month = map(int, period.split('-'))
    end = datetime(year, month, calendar.monthrange(year, month)[1]).date()
    release_day = datetime.fromisoformat(release['release_date_known']).date()
    due = _timestamp(release['next_due_at'])
    if end >= release_day or release_day > checked.astimezone(ZoneInfo('Asia/Tokyo')).date() or due <= checked:
        raise ValueError('JP_LABOUR_RELEASE_TIME_INVALID')
    return {'value': values[period], 'date': end.isoformat(), 'reference_period': period,
            'unit': 'percent of labour force age 15+', 'frequency': 'monthly',
            'seasonal_adjustment': 'SA', 'source': 'Statistics Bureau of Japan (Labour Force Survey)',
            'source_url': JP_LABOUR_FILE, 'series_id': 'Historical1-a-1:unemployment_rate:BothSexes:SA:M',
            'checked_at': checked.isoformat(), 'published_at': None,
            'release_date_known': release['release_date_known'], 'next_due_at': release['next_due_at'],
            'next_due_precision': 'date_only_start_of_JP_day', 'reuse_terms': JP_LABOUR_RIGHTS,
            'publication_basis': release.get('publication_basis')}


def fetch_japan_labour(*, now=_SYSTEM_CLOCK, session=None):
    checked = _now(now)
    transport = session or requests
    pages = []
    for url in (JP_LABOUR_METADATA, JP_LABOUR_CALENDAR):
        response = transport.get(url, timeout=20)
        response.raise_for_status()
        pages.append(response.text)
    release = parse_japan_labour_metadata(*pages, now=checked)
    response = transport.get(JP_LABOUR_FILE, timeout=20)
    response.raise_for_status()
    return parse_japan_labour(response.content, release, now=checked)
