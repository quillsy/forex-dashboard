"""Offline validation of ECB EXR daily references, for information only.

The caller must supply the source CSV and a documented retrieval time.
No fetching, cross-rate calculation, CORE input or signal generation here.
"""
import csv
import hashlib
import io
import re
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from zoneinfo import ZoneInfo

from dateutil.easter import easter


CURRENCIES = ('USD', 'GBP', 'JPY', 'CHF', 'CAD', 'AUD', 'NZD')
ECB_URL = ('https://data-api.ecb.europa.eu/service/data/EXR/D.'
           + '+'.join(CURRENCIES) + '.EUR.SP00.A?lastNObservations=1&format=csvdata')
SOURCE_PAGE = ('https://www.ecb.europa.eu/stats/policy_and_exchange_rates/'
               'euro_reference_exchange_rates/html/index.en.html')
USAGE_POLICY = ('https://www.ecb.europa.eu/stats/ecb_statistics/'
                'governance_and_quality_framework/html/usage_policy.en.html')
_FIXED = {'FREQ': 'D', 'CURRENCY_DENOM': 'EUR', 'EXR_TYPE': 'SP00', 'EXR_SUFFIX': 'A',
          'OBS_STATUS': 'A', 'OBS_CONF': 'F', 'UNIT_MULT': '0'}
_REQUIRED = set(_FIXED) | {'KEY', 'CURRENCY', 'TIME_PERIOD', 'OBS_VALUE', 'UNIT', 'DECIMALS'}


def _reference_instant(value):
    """Use one unambiguous UTC timeline for cutoffs and elapsed times."""
    from research_clock import instant
    utc = instant(value)
    if utc.year < 2002:
        raise ValueError('Invalid ECB reference time')
    try:
        utc.astimezone(ZoneInfo('Europe/Berlin'))
    except OverflowError:
        raise ValueError('Invalid ECB reference time') from None
    return utc


def _reference_day(instant):
    """16:00 Frankfurt time is a conservative display cutoff, not proof of release."""
    local = instant.astimezone(ZoneInfo('Europe/Berlin'))
    day = local.date()
    if local.hour < 16:
        day -= timedelta(days=1)
    # TARGET closures, https://www.ecb.europa.eu/ecb/contacts/working-hours/html/index.en.html
    while (day.weekday() >= 5 or (day.month, day.day) in {(1, 1), (5, 1), (12, 25), (12, 26)}
           or (day - easter(day.year)).days in {-2, 1}):
        day -= timedelta(days=1)
    return day.isoformat()


def parse_reference_csv(content: bytes, *, retrieved_at: datetime, now: datetime) -> dict:
    """Require one current ECB reference for each foreign currency, per EUR.

    Pass both timestamps on each read, including cache reads. Stale data never
    become current merely because an old response was downloaded again.
    """
    if not isinstance(content, bytes) or len(content) > 65_536 or b'\x00' in content:
        raise ValueError('Invalid ECB reference payload')
    retrieved = _reference_instant(retrieved_at)
    now = _reference_instant(now)
    period = _reference_day(now)
    if retrieved > now or _reference_day(retrieved) != period:
        raise ValueError('ECB retrieval outside current reference window')

    rates = {}
    try:
        reader = csv.DictReader(io.StringIO(content.decode('utf-8-sig'), newline=''), strict=True)
        columns = reader.fieldnames or []
        if (not _REQUIRED.issubset(columns) or len(columns) != len(set(columns))
                or any(not re.fullmatch(r'[A-Z][A-Z_0-9]*', c) for c in columns)):
            raise ValueError('Unexpected ECB reference columns')
        for row in reader:
            if None in row or None in row.values():
                raise ValueError('Malformed ECB reference row')
            currency = row['CURRENCY']
            if (currency not in CURRENCIES or currency in rates
                    or row['KEY'] != f'EXR.D.{currency}.EUR.SP00.A'
                    or row['TIME_PERIOD'] != period or row['UNIT'] != currency
                    or any(row[k] != v for k, v in _FIXED.items())):
                raise ValueError('Unexpected ECB reference series, date or status')
            value = row['OBS_VALUE']
            if (not re.fullmatch(r'(?:0|[1-9][0-9]{0,5})(?:\.[0-9]{1,8})?', value)
                    or Decimal(value) <= 0 or not re.fullmatch('[0-8]', row['DECIMALS'])
                    or len(value.partition('.')[2]) > int(row['DECIMALS'])):
                raise ValueError('Invalid ECB reference value or precision')
            rates[currency] = value
    except (UnicodeDecodeError, csv.Error):
        raise ValueError('Unreadable ECB reference CSV') from None
    if len(rates) != len(CURRENCIES):
        raise ValueError('Incomplete ECB reference day')
    return {'period': period, 'retrieved_at': retrieved.isoformat(),
            'rates': {c: rates[c] for c in CURRENCIES},
            'source_url': ECB_URL, 'source_sha256': hashlib.sha256(content).hexdigest(),
            'core_eligible': False, 'signal': None}


def _utcnow():
    return datetime.now(timezone.utc)


def render_reference(ui, operator_authorized):
    """One-render inspection of operator-supplied public CSV. No file or cache writes."""
    if operator_authorized is not True:
        return
    with ui.expander('EZB-Referenzkurse · CSV prüfen'):
        ui.caption('Nur zur Information. Die Referenzkurse fließen weder in CORE noch in Handelssignale ein.')
        ui.markdown(f'[Quelle · EZB-Statistik]({SOURCE_PAGE}) · [Nutzungsbedingungen]({USAGE_POLICY})')
        ui.caption('Nur den öffentlichen CSV-Text der sieben EXR-Tagesreihen je Euro einfügen. '
                   'Keine Dateipfade, privaten Daten oder Schlüssel eingeben. Die App prüft die Eingabe '
                   'auf dem Server in dieser Sitzung und legt keine Datei an.')
        # clear_on_submit resets the browser. Discard the server widget values
        # before re-creating the form, including on rejected submissions.
        submitted = ui.session_state.get('ecb_reference_submit') is True
        raw = ui.session_state.pop('ecb_reference_csv', '')
        stamp = ui.session_state.pop('ecb_reference_time', '')
        confirmed = ui.session_state.pop('ecb_reference_confirm', False)
        with ui.form('ecb_reference_check', clear_on_submit=True):
            ui.text_area('CSV-Inhalt einschließlich Kopfzeile', max_chars=65536,
                         key='ecb_reference_csv')
            ui.text_input('Dokumentierter Abrufzeitpunkt mit Zeitzone',
                          placeholder='JJJJ-MM-TTThh:mm:ss+01:00', max_chars=32,
                          key='ecb_reference_time')
            ui.checkbox('Ich habe die unveränderte EZB-Quelle und die Abrufzeit geprüft.',
                        key='ecb_reference_confirm')
            ui.form_submit_button('Referenzkurse prüfen', key='ecb_reference_submit')
        if not submitted:
            return
        if confirmed is not True or not isinstance(raw, str) or not raw or not stamp:
            ui.warning('CSV, dokumentierte Abrufzeit und Bestätigung sind erforderlich.')
            return
        try:
            if (not re.fullmatch(r'[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}'
                                 r'(?:Z|[+-](?:0[0-9]|1[0-3]):[0-5][0-9]|[+-]14:00)', stamp)
                    or stamp.endswith('-00:00')):
                raise ValueError
            retrieved = datetime.fromisoformat(stamp.replace('Z', '+00:00'))
            result = parse_reference_csv(raw.encode('utf-8'), retrieved_at=retrieved, now=_utcnow())
        except (ValueError, TypeError, OverflowError):
            ui.warning('Keine Anzeige. Prüfen Sie EXR-Format, sieben vollständige Reihen, '
                       'aktuellen TARGET-Tag und Abrufzeit mit Zeitzone.')
            return
        ui.caption(f"Referenztag {result['period']} · Vom Betreiber angegebener Abruf "
                   f"{retrieved.astimezone(timezone.utc):%d.%m.%Y %H:%M:%S UTC}. "
                   "Format und Zeitfenster geprüft. Herkunft und Kurswerte wurden nicht online bestätigt.")
        ui.markdown('| Währung | Einheiten für 1 EUR |\n|---|---:|\n' + '\n'.join(
            f'| {currency} | {value} |' for currency, value in result['rates'].items()))
