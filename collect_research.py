"""Independent, once-daily research collection; never imports CORE or app code."""
from research_clock import SYSTEM_CLOCK, instant, stamp, status_attempt
import argparse
from datetime import datetime, timedelta, timezone
import fcntl
import json
import os
from pathlib import Path
import tempfile

import requests
from research_vintages import inspect_vintage, append_vintage, research_float
from bis_research import fetch, request_outcome, retry_deadline

DATA_NAME = 'bis_nz_policy.json'
SOURCE_ID = 'bis_nz_policy'
ARCHIVE_NAME = 'bis_nz_policy_vintages.json'
STATUS_NAME = 'status.json'


def atomic_json(path, value):
    path = Path(path)
    fd, temporary = tempfile.mkstemp(prefix='.' + path.name, dir=path.parent)
    try:
        with os.fdopen(fd, 'w') as stream:
            json.dump(value, stream, indent=2, allow_nan=False)
            stream.write('\n')
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, path)
    finally:
        if os.path.exists(temporary):
            os.unlink(temporary)


def read_json(path):
    try:
        value = json.loads(path.read_text())
        return value if isinstance(value, dict) else {}
    except (OSError, ValueError):
        return {}


def read_archive_status(path):
    """Missing is bootstrap; corrupt persisted status must not erase an archive anchor."""
    def unique_object(pairs):
        result = {}
        for key, value in pairs:
            if key in result:
                raise ValueError('Duplicate status field')
            result[key] = value
        return result
    try:
        raw = Path(path).read_text(encoding='utf-8')
    except FileNotFoundError:
        return {}
    value = json.loads(raw, object_pairs_hook=unique_object, parse_float=research_float,
                       parse_constant=lambda _: (_ for _ in ()).throw(ValueError('Invalid status constant')))
    if not isinstance(value, dict):
        raise ValueError('Invalid status envelope')
    return value


def timestamp(value):
    try:
        return stamp(value)
    except (TypeError, ValueError):
        return None


def validate_archive_confirmation(status, head):
    """An unchanged event hash cannot rule out a restored, older confirmation."""
    confirmed = timestamp(head.get('last_confirmed_at'))
    saved = timestamp(status.get('archive_confirmed_at'))
    if 'archive_confirmed_at' in status and (not saved or not confirmed or saved > confirmed):
        raise ValueError('Missing or rolled-back archive confirmation')
    return confirmed


def archive_guard(status, head, now, schema, interval):
    """Respect both the last attempt and the journal after partial recovery."""
    from research_vintages import _now
    now = instant(now)
    if now > instant(_now()):
        raise ValueError('Collection clock ahead of archive clock')
    if status.get('schema') == schema and schema in ('bis-research-collection-v1', 'ec-industry-research-collection-v1'):
        if 'next_attempt_at' not in status:
            raise ValueError('Missing collection deadline')
        status_attempt(status, now, interval)
    attempted = timestamp(status.get('last_attempt_at'))
    due = timestamp(status.get('next_attempt_at'))
    confirmed = validate_archive_confirmation(status, head)
    requested = timestamp(head.get('last_request_at'))
    # The v1 status may record a later successful *request* than the last
    # change. It is not proof that the final response was seen at that time.
    if status.get('schema') == schema:
        success = timestamp(status.get('last_success_at'))
        if (success and success > now) or (attempted and attempted > now):
            raise ValueError('Clock earlier than saved collector attempt')
    if confirmed and confirmed > now:
        raise ValueError('Clock earlier than saved confirmation')
    if schema == 'bis-research-collection-v1' and 'retry_after_at' in status:
        retry = timestamp(status['retry_after_at'])
        if (status.get('schema') != schema or status.get('status') != 'failed'
                or status.get('error_code') != 'BIS_REQUEST_FAILED'
                or status.get('request_outcome') not in ('HTTP_429', 'HTTP_503')
                or not retry or not due or retry <= due):
            raise ValueError('Invalid BIS cooldown')
        if now < retry:
            return {**status, 'collection_action': 'not_due'}
    if status.get('schema') == schema and attempted and now < attempted + interval:
        if due == attempted + interval and (not requested or requested <= attempted):
            return {**status, 'collection_action': 'not_due'}
        # An invalid deadline cannot shorten the normal wait.
        return {'status': 'skipped', 'mode': 'research_only', 'core_eligible': False,
                'collection_action': 'not_due'}
    if requested and now < requested + interval:
        # A retained journal is sufficient to suppress a duplicate request,
        # but it cannot prove that the latest artifact was also published.
        return {'status': 'skipped', 'mode': 'research_only', 'core_eligible': False,
                'collection_action': 'not_due'}
    return None


def collect(output_dir, *, now=SYSTEM_CLOCK, session=None, clock=None):
    if clock is None:
        clock = lambda: datetime.now(timezone.utc)
    if not callable(clock):
        raise ValueError('Invalid collection clock')
    now = instant(clock() if now is SYSTEM_CLOCK else now)
    output_dir = Path(output_dir)
    output_dir.mkdir(parents=True, exist_ok=True)
    with (output_dir / '.collection.lock').open('a') as lock:
        try:
            fcntl.flock(lock.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return {'status': 'already_running', 'mode': 'research_only', 'core_eligible': False}
        status_path = output_dir / STATUS_NAME
        try:
            previous = read_archive_status(status_path)
            if status_path.exists() and not previous:
                raise ValueError('Empty collection status')
        except (OSError, ValueError, TypeError):
            # Preserve malformed bytes: overwriting could destroy a recoverable head.
            return {'status': 'failed', 'mode': 'research_only', 'core_eligible': False,
                    'error_code': 'RESEARCH_ARCHIVE_INVALID'}
        previous_success = timestamp(previous.get('last_success_at'))
        state = {
            'schema': 'bis-research-collection-v1', 'mode': 'research_only',
            'core_eligible': False, 'status': 'attempt_started',
            'last_attempt_at': now.isoformat(),
            'next_attempt_at': (now + timedelta(days=1)).isoformat(),
            'last_success_at': previous_success.isoformat() if previous_success and previous_success <= now else None,
            'error_code': None,
        }
        # Preserve the independently published anchor even during interrupted attempts.
        if 'archive_head' in previous:
            state['archive_head'] = previous['archive_head']
        if 'archive_event_count' in previous:
            state['archive_event_count'] = previous['archive_event_count']
        archive_path = output_dir / ARCHIVE_NAME
        anchor = previous.get('archive_head')
        try:
            if previous.get('archive_event_count', 0) and anchor is None:
                raise ValueError('Recorded archive is missing its anchor')
            head = inspect_vintage(archive_path, SOURCE_ID, anchor=anchor)
            skip = archive_guard(previous, head, now, state['schema'], timedelta(days=1))
            if skip:
                return skip
            if head.get('last_confirmed_at'):
                state['archive_confirmed_at'] = head['last_confirmed_at']
        except (ValueError, OSError, TypeError, KeyError, OverflowError):
            # A reversed clock may also make the last archived check look
            # future-dated. Never move the persisted attempt back on error.
            state.update(status='failed', error_code='RESEARCH_ARCHIVE_INVALID')
            return state
        # Persist before the network call: crashes must not produce an unbounded retry loop.
        atomic_json(status_path, state)
        try:
            result = fetch(session=session, now=now)
        except requests.RequestException as error:
            reason = request_outcome(error)
            state.update(status='failed', error_code='BIS_REQUEST_FAILED', request_outcome=reason)
            if reason in ('HTTP_429', 'HTTP_503'):
                try:
                    failed_at = instant(clock())
                    if failed_at < now:
                        raise ValueError('Invalid BIS receipt clock')
                    retry = retry_deadline(error, failed_at)
                    if retry and retry > now + timedelta(days=1):
                        state['retry_after_at'] = retry.isoformat()
                except (OSError, ValueError, TypeError, OverflowError):
                    # Preserve the reservation. A failed clock cannot confirm
                    # a requested wait or permit another network attempt.
                    state['retry_after_at'] = None
        except (ValueError, KeyError, TypeError, OverflowError):
            state.update(status='failed', error_code='BIS_RESPONSE_INVALID')
        else:
            try:
                # First availability is sampled only after successful fetch/validation.
                observed_at = instant(clock())
                if observed_at < now:
                    raise ValueError('Invalid post-fetch observation time')
                head = append_vintage(archive_path, SOURCE_ID, result, observed_at, anchor=anchor)
            except (ValueError, OSError, TypeError, KeyError, OverflowError):
                state.update(status='failed', error_code='RESEARCH_ARCHIVE_INVALID')
            else:
                # Journal first, latest artifact second, final anchored status last.
                # A crash here leaves a validated journal prefix for the next attempt.
                atomic_json(output_dir / DATA_NAME, result)
                state.update(status='success', last_success_at=now.isoformat(),
                             archive_confirmed_at=observed_at.astimezone(timezone.utc).isoformat(),
                             archive_head={key: head[key] for key in ('sequence', 'event_hash')},
                             archive_event_count=head['event_count'])
        atomic_json(status_path, state)
        return state


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--output-dir', type=Path, default=Path(__file__).parent / 'research_data')
    args = parser.parse_args()
    result = collect(args.output_dir)
    print(json.dumps({key: result.get(key) for key in ('status', 'collection_action', 'last_attempt_at', 'last_success_at', 'error_code')}))
    return 1 if result['status'] == 'failed' else 0


if __name__ == '__main__':
    raise SystemExit(main())
