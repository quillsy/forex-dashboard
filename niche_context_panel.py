"""Read-only research context display from verified local artifacts."""
from research_clock import SYSTEM_CLOCK, instant, stamp, status_attempt
import json
import hashlib
from datetime import datetime, timedelta, timezone
from pathlib import Path

from collect_niche_context import DATA_NAME, ECB_CSV_NAME, JOURNAL_NAME, STATUS_NAME, _digest, _history
from collect_research import read_archive_status
from niche_context import statcan_amount, validate_artifact
from research_panel import ContextGap, finished_read


def _failure_note(status):
    """Translate only known collection labels, never a provider response."""
    if status['status'] == 'attempt_started':
        return 'Für den letzten Abruf fehlt der Abschlussnachweis.'
    if status.get('error_code') == 'NICHE_ARCHIVE_INVALID':
        return 'Der gemeinsame Datenstand konnte nicht im Archiv bestätigt werden.'
    source = {'ECB_EST': 'EZB', 'STATCAN_DATA_1567083339': 'StatCan-Daten',
              'STATCAN_INFO_1567083339': 'StatCan-Metadaten'}.get(status.get('diagnostic_source'))
    label = source or 'Nischendaten'
    if status.get('error_code') == 'NICHE_REQUEST_FAILED':
        return label + ' · Die letzte Anfrage ist fehlgeschlagen.'
    if status.get('error_code') == 'NICHE_RESPONSE_INVALID':
        return label + ' · Die Antwort hat die Datenprüfung nicht bestanden.'
    return 'Der letzte Abruf konnte nicht bestätigt werden.'


def load_context(directory, *, now=SYSTEM_CLOCK):
    live = now is SYSTEM_CLOCK
    now = instant(datetime.now(timezone.utc) if live else now)
    directory = Path(directory)
    status = read_archive_status(directory / STATUS_NAME)
    if not status:
        raise ContextGap('Missing context status', 'Der Abrufnachweis für EZB und StatCan fehlt.')
    if (status.get('schema') != 'fx-niche-collection-v1'
            or status.get('status') not in ('success', 'failed', 'attempt_started')
            or status.get('mode') != 'research_only' or status.get('core_eligible') is not False
            or status.get('signal') is not None):
        raise ValueError('Invalid context status')
    status_attempt(status, now)
    if status['status'] != 'success':
        raise ContextGap('Context collection not successful', _failure_note(status))
    if status.get('error_code') is not None or type(status.get('archive_event_count')) is not int:
        raise ValueError('Inconsistent context success status')
    events = _history(directory / JOURNAL_NAME, status.get('archive_head'), now=now)
    if not events or len(events) != status.get('archive_event_count'):
        raise ValueError('Context journal missing')
    artifact = read_archive_status(directory / DATA_NAME)
    validate_artifact(artifact, now=now)
    raw_csv = (directory / ECB_CSV_NAME).read_bytes()
    if (hashlib.sha256(raw_csv).hexdigest() != artifact['ecb']['source_sha256']
            or raw_csv != artifact['ecb_raw_csv'].encode('utf-8')):
        raise ValueError('Raw ECB file differs from validated cache')
    if _digest(artifact) != events[-1]['state_hash']:
        raise ValueError('Current context differs from journal')
    if artifact['retrieved_at'] != status.get('last_success_at'):
        raise ValueError('Context status time mismatch')
    if live:
        now = finished_read(now, datetime.now(timezone.utc))
    if now - stamp(artifact['retrieved_at']) > timedelta(hours=48):
        raise ContextGap('Context cache stale', 'Der letzte bestätigte Abruf liegt mehr als 48 Stunden zurück.')
    return artifact, len(events)


def render_niche_context(st, directory):
    st.markdown('**G8 Nischendaten · Research-Kontext**')
    st.info('Deskriptive Kontextdaten. Keine CORE-Faktoren, Paar-Freigaben oder Trading-Signale; ein Prognosevorteil ist nicht belegt.')
    try:
        artifact, vintages = load_context(directory)
        amount = statcan_amount(artifact['statcan_energy']['observations'][-1]['value'])
        today = instant(datetime.now(timezone.utc)).date()
    except ContextGap as gap:
        st.warning(gap.explanation + ' Der gemeinsame Datenstand von EZB und StatCan bleibt ausgeblendet.')
        return
    except FileNotFoundError:
        st.warning('Der lokale EZB-Quellenbeleg fehlt. Der gemeinsame Datenstand bleibt ausgeblendet.')
        return
    except (OSError, ValueError, TypeError, KeyError, AttributeError, OverflowError, json.JSONDecodeError):
        st.warning('Prüfzeit, Quellenbelege oder Archiv von EZB und StatCan sind nicht bestätigt. Beide Werte bleiben ausgeblendet.')
        return
    ecb, statcan = artifact['ecb'], artifact['statcan_energy']
    st.caption(f"Letzter erfolgreicher Abruf: {artifact['retrieved_at']} · {vintages} archivierte Abrufe seit Start der Sammlung. Abruf ist kein Veröffentlichungszeitpunkt.")
    ecb_age = (today - datetime.fromisoformat(ecb['period']).date()).days
    if 0 <= ecb_age <= 7:
        banks = ecb['observations']['EST.B.EU000A2X2A25.NB']['value']
        volume = ecb['observations']['EST.B.EU000A2X2A25.TT']['value']
        st.write(f"EUR · €STR am {ecb['period']}: {banks} Banken mit gemeldeten Transaktionen vor Trimming; {volume} Mio. EUR nominales Transaktionsvolumen vor Trimming.")
        st.caption('Unveränderte ECB-Beobachtungswerte. Handelstag ist nicht Veröffentlichungstag; keine Liquiditäts- oder FX-Prognose.')
    else:
        st.warning('Die EZB-Beobachtung liegt außerhalb der letzten sieben Kalendertage. Die Werte bleiben ausgeblendet.')
    st.markdown('[Quelle: ECB-Statistik, €STR NB/TT](https://data.ecb.europa.eu/data/datasets/EST) · [Nutzungsbedingungen](https://www.ecb.europa.eu/stats/ecb_statistics/governance_and_quality_framework/html/usage_policy.ga.html)')
    st.caption(artifact['ecb_attribution'])
    statcan_age = (today - datetime.fromisoformat(statcan['period']).date()).days
    if 0 <= statcan_age <= 120:
        latest = statcan['observations'][-1]
        display_value = f"{amount:,}".replace(',', '.')
        st.write(f"CAD · Inländische Energieexporte in die USA, Referenzmonat {latest['period'][:7]}: {display_value} Tsd. CAD.")
        st.caption(f"Quelle meldet letzten Änderungs-/Releasezeitpunkt {latest['release_time_source_local']} (ohne Zeitzonenangabe; konservativ als UTC−05 plausibilisiert, keine rückwirkende Erstverfügbarkeit). Nominaler, unbereinigter Zollwert; Revisionen möglich. Exportwert bedeutet keinen unmittelbaren CAD-Kauf.")
    else:
        st.warning('Der Beginn des StatCan-Referenzmonats liegt außerhalb der letzten 120 Tage. Der Wert bleibt ausgeblendet.')
    st.markdown('[Quelle: Statistics Canada, Tabelle 12-10-0175-01, Vektor 1567083339](https://www150.statcan.gc.ca/t1/tbl1/en/tv.action?pid=1210017501) · [Open Licence](https://www.statcan.gc.ca/en/terms-conditions/open-licence)')
    st.caption(artifact['statcan_attribution'])
