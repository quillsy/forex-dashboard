"""Fail-closed display of verified, independent MoF research context."""
from research_clock import SYSTEM_CLOCK, instant, stamp
import hashlib
import json
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

from collect_mof_context import DATA_NAME, JOURNAL_NAME, RAW_NAME, STATUS_NAME, _history, validate_status
from collect_niche_context import _digest
from collect_research import read_archive_status
from mof_context import parse_mof, validate_artifact
from research_panel import ContextGap, finished_read


def load_context(directory, *, now=SYSTEM_CLOCK):
    live = now is SYSTEM_CLOCK
    now = instant(datetime.now(timezone.utc) if live else now)
    directory = Path(directory)
    status = read_archive_status(directory / STATUS_NAME)
    if not status:
        raise ContextGap('Missing MoF status', 'Der Abrufnachweis für die japanischen Wertpapierflüsse fehlt.')
    validate_status(status, now=now)
    if status['status'] != 'success':
        if status['status'] == 'attempt_started':
            reason = 'Für den letzten MoF-Abruf fehlt der Abschlussnachweis.'
        elif status['error_code'] == 'MOF_REQUEST_FAILED':
            reason = 'Die letzte Anfrage an das japanische Finanzministerium ist fehlgeschlagen.'
        else:
            reason = 'Die MoF-Antwort oder der Archivnachweis hat die Prüfung nicht bestanden.'
        raise ContextGap('MoF collection not successful', reason)
    events = _history(directory / JOURNAL_NAME, status.get('archive_head'), now=now)
    if not events or len(events) != status.get('archive_event_count'):
        raise ValueError('MoF history missing')
    artifact = read_archive_status(directory / DATA_NAME)
    validate_artifact(artifact, now=now)
    raw = (directory / RAW_NAME).read_bytes()
    if (hashlib.sha256(raw).hexdigest() != artifact['source_sha256']
            or parse_mof(raw, artifact['first_observed_at']) != artifact
            or _digest(artifact) != events[-1]['state_hash']
            or status.get('source_sha256') != artifact['source_sha256']):
        raise ValueError('MoF cache and archive disagree')
    if live:
        now = finished_read(now, datetime.now(timezone.utc))
    refreshed = stamp(status['last_success_at'])
    if refreshed < stamp(artifact['first_observed_at']):
        raise ValueError('MoF retrieval predates first observation')
    if now - refreshed > timedelta(days=7):
        raise ContextGap('MoF retrieval stale', 'Der letzte bestätigte MoF-Abruf liegt mehr als sieben Tage zurück.')
    update = date.fromisoformat(artifact['source_update_date'])
    week_end = date.fromisoformat(artifact['observations'][-1]['week_end'])
    if (now.date() - update > timedelta(days=21)
            or now.date() - week_end > timedelta(days=21)):
        raise ContextGap('MoF source stale', 'Das MoF-Quelldatum oder die letzte Berichtswoche liegt mehr als 21 Tage zurück.')
    return artifact, status, events


def render_mof_context(st, directory):
    st.markdown('**JPY · Japanische Wertpapierflüsse (MoF, Research-Kontext)**')
    st.info('Wöchentliche, von bestimmten großen Berichterstattern gemeldete Wertpapierabschlüsse; keine gemessenen Devisenkäufe, kein Prognosevorteil, kein CORE-Faktor oder Handelssignal.')
    try:
        artifact, status, events = load_context(directory)
    except ContextGap as gap:
        st.warning(gap.explanation + ' Die Wertpapierflüsse bleiben ausgeblendet.')
        return
    except FileNotFoundError:
        st.warning('Der lokale MoF-Quellenbeleg fehlt. Die Wertpapierflüsse bleiben ausgeblendet.')
        return
    except (OSError, ValueError, TypeError, KeyError, AttributeError, OverflowError, json.JSONDecodeError):
        st.warning('Prüfzeit, Quellenbeleg oder MoF-Archiv sind nicht bestätigt. Die Wertpapierflüsse bleiben ausgeblendet.')
        return
    latest = artifact['observations'][-1]
    assets = f"{latest['values'][10]:,}".replace(',', '.')
    liabilities = f"{latest['values'][21]:,}".replace(',', '.')
    st.write(f"Woche {latest['week_start']} bis {latest['week_end']} · Nettoerwerb japanischer Anleger im Ausland: {assets}; Nettoerwerb ausländischer Anleger in Japan: {liabilities}. Einheit: 100 Mio. JPY.")
    st.caption('Positiv bedeutet Nettoerwerb, negativ Nettoveräußerung; die beiden Seiten werden nicht saldiert oder in FX-Käufe umgerechnet.')
    st.caption(f"Quellkopf aktualisiert: {artifact['source_update_date']} (kein punktgenauer Veröffentlichungszeitpunkt). Eigener erster Nachweis dieses Dateistands: {artifact['first_observed_at']}; letzter erfolgreicher Abruf: {status['last_success_at']}.")
    last_revisions = events[-1]['revision_week_ends']
    st.caption(f"{len(events)} prospektive Dateistände seit Beginn der Sammlung; im letzten neuen Stand {len(last_revisions)} geänderte überlappende Wochen. Vorherige Erstveröffentlichungen sind unbekannt. Rundungsabweichung bis 1 in der Quelldatei möglich; Fondsklassifikation und Netto-Vorzeichen änderten sich 2014.")
    st.markdown('[Amtliche MoF-Wochenreihe (CSV)](https://www.mof.go.jp/policy/international_policy/reference/itn_transactions_in_securities/week.csv) · [MoF-Nutzungsbedingungen](https://www.mof.go.jp/about_mof/notice/index.html) · [PDL 1.0, maßgebliches japanisches Original](https://www.digital.go.jp/assets/contents/node/basic_page/field_ref_resources/f7fde41d-ffca-4b2a-9b25-94b8a701a037/24afdf33/20240705_resources_data_outline_05.pdf)')
    st.caption('Quelle: Ministry of Finance, Japan, International Transactions in Securities (Weekly). Auswahl und deutsche Beschreibung durch G8 FX Dashboard bearbeitet; keine Billigung durch das Ministerium.')
