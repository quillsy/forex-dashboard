"""Qualified public context series; no CORE or signal dependencies."""
from research_clock import SYSTEM_CLOCK, instant, stamp
import csv
import hashlib
import io
import json
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation

import requests

ECB_URL = ('https://data-api.ecb.europa.eu/service/data/EST/'
           'B.EU000A2X2A25.TT+NB?lastNObservations=45&format=csvdata')
STATCAN_URL = 'https://www150.statcan.gc.ca/t1/wds/rest/getDataFromVectorsAndLatestNPeriods'
STATCAN_INFO_URL = 'https://www150.statcan.gc.ca/t1/wds/rest/getSeriesInfoFromVector'
STATCAN_MONTHS = 15
STATCAN_BODY = [{'vectorId': 1567083339, 'latestN': STATCAN_MONTHS}]
STATCAN_INFO_BODY = [{'vectorId': 1567083339}]
ECB_KEYS = {'EST.B.EU000A2X2A25.NB': ('NB', '_Z', '0'),
            'EST.B.EU000A2X2A25.TT': ('TT', 'EUR', '6')}
STATCAN_PRODUCT = 12100175
STATCAN_COORDINATE = '1.2.3.2.0.0.0.0.0.0'
STATCAN_VECTOR = 1567083339
STATCAN_TITLE = 'Canada;Domestic export;Energy products;United States'


def _time(value):
    return stamp(value)


def _day(value):
    if not isinstance(value, str):
        raise ValueError('Invalid day')
    result = date.fromisoformat(value)
    if result.isoformat() != value:
        raise ValueError('Noncanonical day')
    return result


def _digest(content):
    return hashlib.sha256(content).hexdigest()


def _unique_object(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError('Duplicate JSON field')
        result[key] = value
    return result


def _json(content):
    # Validate decimal tokens before a float conversion could round a fraction
    # to an integer, or turn a tiny positive amount into a false zero.
    try:
        return json.loads(content, object_pairs_hook=_unique_object, parse_float=Decimal,
                          parse_constant=lambda _: (_ for _ in ()).throw(ValueError('Nonfinite JSON constant')))
    except InvalidOperation:
        raise ValueError('Invalid StatCan number') from None


def _matches(item, expected):
    return all(not isinstance(item.get(key), bool) and item.get(key) == value
               for key, value in expected.items())


def statcan_amount(value):
    """Whole thousands of CAD, as required by scalarFactorCode=3 and decimals=0."""
    if (type(value) not in (int, float, Decimal)
            or isinstance(value, Decimal) and not value.is_finite()
            or not 0 <= value < 10_000_000_000 or value != int(value)):
        raise ValueError('Invalid StatCan value')
    return int(value)


def _statcan_point(period, value, release, previous, retrieved):
    """Same monthly window, units and precision for network and archived data."""
    if period.day != 1 or period > retrieved.date():
        raise ValueError('Invalid StatCan month')
    if previous and (period.year - previous.year) * 12 + period.month - previous.month != 1:
        raise ValueError('Missing StatCan month')
    statcan_amount(value)
    if not isinstance(release, str) or len(release) != 16:
        raise ValueError('Missing StatCan release provenance')
    release_local = datetime.fromisoformat(release)
    if (release_local.tzinfo is not None or release_local.date() < period
            or release_local.replace(tzinfo=timezone(-timedelta(hours=5))) > retrieved):
        raise ValueError('Future or invalid StatCan source time')


def parse_ecb(content, retrieved_at):
    """Preserve original ECB values and metadata; never manufacture a release time."""
    retrieved = _time(retrieved_at)
    if len(content) > 2_000_000:
        raise ValueError('Oversize ECB response')
    reader = csv.DictReader(io.StringIO(content.decode('utf-8-sig')))
    required = {'KEY', 'FREQ', 'BENCHMARK_ITEM', 'DATA_TYPE_EST', 'TIME_PERIOD',
                'OBS_VALUE', 'OBS_STATUS', 'UNIT_MEASURE', 'UNIT_MULT', 'TITLE', 'TITLE_COMPL'}
    if (reader.fieldnames is None or not required.issubset(reader.fieldnames)
            or any(not field for field in reader.fieldnames)
            or len(reader.fieldnames) != len(set(reader.fieldnames))):
        raise ValueError('ECB columns changed')
    observations = {key: {} for key in ECB_KEYS}
    for row in reader:
        if None in row or any(value is None for value in row.values()):
            raise ValueError('Malformed ECB CSV row')
        key = row['KEY']
        if key not in ECB_KEYS:
            raise ValueError('Unknown ECB series')
        data_type, unit, multiplier = ECB_KEYS[key]
        if (row['FREQ'] != 'B' or row['BENCHMARK_ITEM'] != 'EU000A2X2A25'
                or row['DATA_TYPE_EST'] != data_type or row['UNIT_MEASURE'] != unit
                or row['UNIT_MULT'] != multiplier or row['OBS_STATUS'] != 'A'
                or not row['TITLE'] or not row['TITLE_COMPL']):
            raise ValueError('ECB definition or status changed')
        period = _day(row['TIME_PERIOD'])
        if period > retrieved.date() or period.isoformat() in observations[key]:
            raise ValueError('Future or duplicate ECB day')
        raw = row['OBS_VALUE']
        if not raw or not raw.isdigit() or not 0 < int(raw) < 1_000_000:
            raise ValueError('Invalid ECB observation')
        observations[key][period.isoformat()] = {
            'value': raw, 'unit': unit, 'unit_multiplier': multiplier,
            'title': row['TITLE'], 'title_complete': row['TITLE_COMPL']}
    common = sorted(set.intersection(*(set(items) for items in observations.values())))
    if any(len(items) != 45 for items in observations.values()) or not common:
        raise ValueError('Incomplete ECB response window')
    period = common[-1]
    return {'period': period, 'observations': {key: observations[key][period] for key in ECB_KEYS},
            'retrieved_at': retrieved.isoformat(), 'source_url': ECB_URL,
            'source_sha256': _digest(content)}


def parse_statcan(content, retrieved_at):
    retrieved = _time(retrieved_at)
    if len(content) > 100_000:
        raise ValueError('Oversize StatCan response')
    data = _json(content)
    if (not isinstance(data, list) or len(data) != 1 or not isinstance(data[0], dict)
            or data[0].get('status') != 'SUCCESS'):
        raise ValueError('Unexpected StatCan response')
    item = data[0].get('object')
    if not isinstance(item, dict):
        raise ValueError('Unexpected StatCan series object')
    if not _matches(item, {'responseStatusCode': 0, 'productId': STATCAN_PRODUCT,
                           'coordinate': STATCAN_COORDINATE, 'vectorId': STATCAN_VECTOR}):
        raise ValueError('StatCan series identity changed')
    points = item.get('vectorDataPoint')
    if not isinstance(points, list) or len(points) != STATCAN_MONTHS:
        raise ValueError('Invalid StatCan window')
    observations, previous = [], None
    for point in points:
        if not isinstance(point, dict):
            raise ValueError('Invalid StatCan data point')
        period = _day(point['refPer'])
        if not _matches(point, {'scalarFactorCode': 3, 'frequencyCode': 6, 'decimals': 0,
                                'statusCode': 0, 'securityLevelCode': 0, 'symbolCode': 0}):
            raise ValueError('StatCan dimension, status or chronology changed')
        value = point.get('value')
        release = point.get('releaseTime')
        _statcan_point(period, value, release, previous, retrieved)
        if isinstance(value, Decimal):
            value = float(value)  # Keep the existing JSON archive representation.
        observations.append({'period': period.isoformat(), 'value': value,
                             'release_time_source_local': release})
        previous = period
    return {'period': observations[-1]['period'], 'observations': observations,
            'retrieved_at': retrieved.isoformat(), 'source_url': STATCAN_URL,
            'source_sha256': _digest(content)}


def parse_statcan_info(content):
    if len(content) > 10_000:
        raise ValueError('Oversize StatCan metadata')
    data = _json(content)
    if (not isinstance(data, list) or len(data) != 1 or not isinstance(data[0], dict)
            or data[0].get('status') != 'SUCCESS'):
        raise ValueError('Unexpected StatCan metadata')
    item = data[0].get('object')
    if not isinstance(item, dict):
        raise ValueError('Unexpected StatCan metadata object')
    expected = {'responseStatusCode': 0, 'productId': STATCAN_PRODUCT,
                'coordinate': STATCAN_COORDINATE, 'vectorId': STATCAN_VECTOR,
                'frequencyCode': 6, 'scalarFactorCode': 3, 'decimals': 0,
                'terminated': 0, 'SeriesTitleEn': STATCAN_TITLE, 'memberUomCode': 81}
    if not _matches(item, expected):
        raise ValueError('StatCan series metadata changed')
    return STATCAN_TITLE


def _record_diagnostic(diagnostics, source, stage):
    if diagnostics is not None:
        diagnostics.update(diagnostic_source=source, diagnostic_stage=stage)


def fetch(session=None, now=SYSTEM_CLOCK, *, diagnostics=None):
    now = instant(datetime.now(timezone.utc) if now is SYSTEM_CLOCK else now)
    session = session or requests.Session()
    retrieved_at = now.astimezone(timezone.utc).isoformat()
    headers = {'User-Agent': 'FXContextResearch/1.0 (official data, once daily)'}
    _record_diagnostic(diagnostics, 'ECB_EST', 'HTTP_REQUEST')
    ecb = session.get(ECB_URL, timeout=30, headers=headers)
    ecb.raise_for_status()
    _record_diagnostic(diagnostics, 'ECB_EST', 'CONTENT_TYPE')
    if 'csv' not in ecb.headers.get('Content-Type', '').lower():
        raise ValueError('Unexpected ECB content type')
    _record_diagnostic(diagnostics, 'ECB_EST', 'PARSE')
    ecb_result = parse_ecb(ecb.content, retrieved_at)
    _record_diagnostic(diagnostics, 'STATCAN_DATA_1567083339', 'HTTP_REQUEST')
    statcan = session.post(STATCAN_URL, json=STATCAN_BODY, timeout=30, headers=headers)
    statcan.raise_for_status()
    _record_diagnostic(diagnostics, 'STATCAN_DATA_1567083339', 'CONTENT_TYPE')
    if 'json' not in statcan.headers.get('Content-Type', '').lower():
        raise ValueError('Unexpected StatCan content type')
    _record_diagnostic(diagnostics, 'STATCAN_DATA_1567083339', 'PARSE')
    statcan_result = parse_statcan(statcan.content, retrieved_at)
    _record_diagnostic(diagnostics, 'STATCAN_INFO_1567083339', 'HTTP_REQUEST')
    statcan_info = session.post(STATCAN_INFO_URL, json=STATCAN_INFO_BODY, timeout=30, headers=headers)
    statcan_info.raise_for_status()
    _record_diagnostic(diagnostics, 'STATCAN_INFO_1567083339', 'CONTENT_TYPE')
    if 'json' not in statcan_info.headers.get('Content-Type', '').lower():
        raise ValueError('Unexpected StatCan metadata content type')
    _record_diagnostic(diagnostics, 'STATCAN_INFO_1567083339', 'PARSE')
    statcan_title = parse_statcan_info(statcan_info.content)
    _record_diagnostic(diagnostics, 'UNKNOWN', 'UNKNOWN')
    reference_date = statcan_result['period']
    return {'schema': 'fx-niche-context-v1', 'mode': 'research_only', 'core_eligible': False,
            'signal': None, 'retrieved_at': retrieved_at, 'ecb': ecb_result,
            'ecb_raw_csv': ecb.content.decode('utf-8'), 'statcan_energy': statcan_result,
            'ecb_attribution': 'Source: ECB statistics.',
            'statcan_series_title': statcan_title,
            'statcan_attribution': ('Adapted from Statistics Canada, International merchandise trade by '
                                    'province, commodity, and Principal Trading Partners, '
                                    + reference_date + '. This does not constitute an endorsement '
                                    'by Statistics Canada of this product.')}


def validate_artifact(artifact, now=SYSTEM_CLOCK):
    now = instant(datetime.now(timezone.utc) if now is SYSTEM_CLOCK else now)
    retrieved = _time(artifact['retrieved_at'])
    if retrieved > now.astimezone(timezone.utc):
        raise ValueError('Future retrieval')
    if (artifact.get('schema') != 'fx-niche-context-v1' or artifact.get('mode') != 'research_only'
            or artifact.get('core_eligible') is not False or artifact.get('signal') is not None):
        raise ValueError('Unqualified context artifact')
    ecb, statcan = artifact['ecb'], artifact['statcan_energy']
    if artifact.get('ecb_attribution') != 'Source: ECB statistics.':
        raise ValueError('Missing ECB attribution')
    if artifact.get('statcan_series_title') != STATCAN_TITLE:
        raise ValueError('StatCan cached description changed')
    expected_attribution = ('Adapted from Statistics Canada, International merchandise trade by '
                            'province, commodity, and Principal Trading Partners, '
                            + statcan['period'] + '. This does not constitute an endorsement '
                            'by Statistics Canada of this product.')
    if artifact.get('statcan_attribution') != expected_attribution:
        raise ValueError('Missing StatCan attribution')
    if (not isinstance(artifact.get('ecb_raw_csv'), str)
            or parse_ecb(artifact['ecb_raw_csv'].encode('utf-8'), artifact['retrieved_at']) != ecb):
        raise ValueError('ECB raw cache differs from validated observation')
    if (ecb['source_url'] != ECB_URL or statcan['source_url'] != STATCAN_URL
            or ecb['retrieved_at'] != artifact['retrieved_at']
            or statcan['retrieved_at'] != artifact['retrieved_at']):
        raise ValueError('Source identity mismatch')
    for item in (ecb, statcan):
        if len(item['source_sha256']) != 64 or _day(item['period']) > retrieved.date():
            raise ValueError('Invalid provenance')
    if set(ecb['observations']) != set(ECB_KEYS):
        raise ValueError('ECB series missing')
    for key, (_, unit, multiplier) in ECB_KEYS.items():
        value = ecb['observations'][key]
        if (value['unit'] != unit or value['unit_multiplier'] != multiplier
                or not str(value['value']).isdigit()
                or not 0 < int(value['value']) < 1_000_000
                or not value['title'] or not value['title_complete']):
            raise ValueError('ECB cached value changed')
    points = statcan['observations']
    if not isinstance(points, list) or len(points) != STATCAN_MONTHS or points[-1]['period'] != statcan['period']:
        raise ValueError('StatCan observations missing')
    previous = None
    for point in points:
        period = _day(point['period'])
        _statcan_point(period, point['value'], point['release_time_source_local'], previous, retrieved)
        previous = period
    return artifact
