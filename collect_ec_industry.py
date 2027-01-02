"""Independent hourly EC industry research collection; never grants CORE eligibility."""
from research_clock import SYSTEM_CLOCK, instant
import argparse
from datetime import datetime, timedelta, timezone
import fcntl
import json
from pathlib import Path

import requests
from research_vintages import inspect_vintage, append_vintage
from collect_research import atomic_json, read_archive_status, timestamp, archive_guard
from ec_industry_research import fetch

DATA_NAME = 'ec_industry.json'
SOURCE_ID = 'ec_industry'
ARCHIVE_NAME = 'ec_industry_vintages.json'
STATUS_NAME = 'ec_industry_status.json'
LOCK_NAME = '.ec_industry_collection.lock'


def collect(output_dir, *, now=SYSTEM_CLOCK, session=None, clock=None):
    if clock is None:
        clock = lambda: datetime.now(timezone.utc)
    if not callable(clock):
        raise ValueError('Invalid collection clock')
    now = instant(clock() if now is SYSTEM_CLOCK else now)
    output_dir = Path(output_dir)
    output_dir.mkdir(parents=True, exist_ok=True)
    with (output_dir / LOCK_NAME).open('a') as lock:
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
            'schema': 'ec-industry-research-collection-v1', 'mode': 'research_only',
            'core_eligible': False, 'status': 'attempt_started',
            'last_attempt_at': now.isoformat(),
            'next_attempt_at': (now + timedelta(hours=1)).isoformat(),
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
            skip = archive_guard(previous, head, now, state['schema'], timedelta(hours=1))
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
            if (not isinstance(result, dict) or result.get('mode') != 'research_only'
                    or result.get('core_eligible') is not False):
                raise ValueError('Invalid research envelope')
            # Validate JSON before replacing a previously usable public artifact.
            json.dumps(result, allow_nan=False)
        except requests.RequestException:
            state.update(status='failed', error_code='EC_INDUSTRY_REQUEST_FAILED')
        except (ValueError, KeyError, TypeError, OverflowError):
            state.update(status='failed', error_code='EC_INDUSTRY_RESPONSE_INVALID')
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
