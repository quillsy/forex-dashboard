"""Public, read-only view of the collection history from the same pinned batch."""
from datetime import timedelta
import json
from zoneinfo import ZoneInfo
import live_data

LABELS = {'SUCCESS': 'Vollständig', 'PARTIAL': 'Teilweise', 'FAILED': 'Fehlgeschlagen'}


def public_runs(status, batch, now):
    """Return no raw errors, operator status, request details or other free text."""
    try:
        completed = live_data.timestamp(batch['completed_at'])
        summary = status['components']['live_core']
        if (completed is None or completed > now or batch['model_version'] != live_data.MODEL
                or summary['completed_at'] != batch['completed_at']
                or summary['status'] != batch['status']
                or summary['eligible_factors'] != batch['eligible_factors']
                or summary['total_factors'] != 40):
            return []
        rows = []
        for record in status['history']:
            stamp = live_data.timestamp(record['timestamp'])
            if stamp is None or stamp > completed or (rows and stamp <= rows[-1][0]):
                return []
            rows.append((stamp, LABELS[record['status']]))
        if (not rows or rows[-1][0] != live_data.timestamp(status['last_run_timestamp'])
                or rows[-1][1] != LABELS[status['last_run_status']]):
            return []
        return rows[-50:][::-1]
    except (KeyError, TypeError, ValueError, OverflowError):
        return []


def render_collection_log(ui):
    from dashboard_ui import render_table
    ui.subheader('Protokoll der Datenläufe')
    try:
        path = live_data.selected_live_directory() / 'data_collection_status.json'
        status = json.loads(path.read_text(encoding='utf-8'))
    except (OSError, ValueError):
        status = None
    now = live_data.now_utc()
    rows = public_runs(status, live_data.load(), now)
    if not rows:
        ui.info('Für den angezeigten Datenstand liegt kein passendes Laufprotokoll vor.')
        return
    local = ZoneInfo('Europe/Berlin')
    ui.caption(f'Die letzten {len(rows)} protokollierten Läufe · Startzeiten in Berlin. '
               'Teilweise bedeutet, dass einzelne Bestandteile fehlen. '
               'Die aktuelle Freigabe jedes Faktors steht im Überblick.')
    if now - rows[0][0] >= timedelta(hours=1):
        ui.warning('Der jüngste protokollierte Start liegt mindestens eine Stunde zurück.')
    for column, label in zip(ui.columns(3), LABELS.values()):
        column.metric(label, sum(entry == label for _, entry in rows))
    display = [{'Start in Berlin': stamp.astimezone(local).strftime('%d.%m.%Y %H:%M:%S %Z'),
                'Laufstatus': state, 'Start in UTC': stamp.isoformat()} for stamp, state in rows]
    render_table(ui, display, title='Datenläufe', key='fx_collection_runs',
                 display_columns=(0, 1), page_size=8)
