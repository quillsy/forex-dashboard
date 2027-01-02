"""UTC clocks for the independent research collectors. No CORE or HTTP dependencies."""
from datetime import datetime, timedelta, timezone
import re

SYSTEM_CLOCK = object()
_STAMP = re.compile(
    r'[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}(?::[0-9]{2}(?:\.[0-9]{1,6})?)?'
    r'(?:Z|[+-](?:0[0-9]|1[0-3]):[0-5][0-9]|[+-]14:00)'
)


def instant(value):
    """Reject missing offsets, nonexistent wall times and UTC conversion overflow."""
    try:
        if isinstance(value, datetime) and value.tzinfo is not None:
            offset = value.utcoffset()
            if offset is not None and abs(offset) <= timedelta(hours=14) and not offset % timedelta(minutes=1):
                utc = value.astimezone(timezone.utc)
                if utc.astimezone(value.tzinfo).replace(tzinfo=None) == value.replace(tzinfo=None):
                    return utc
    except (TypeError, ValueError, OverflowError):
        pass
    raise ValueError('Invalid research clock')


def stamp(value):
    """Validate the written offset before Python can normalize malformed minutes."""
    if not isinstance(value, str) or not _STAMP.fullmatch(value) or value.endswith('-00:00'):
        raise ValueError('Invalid research timestamp')
    # Python 3.10 accepts only three or six fractional digits. Pad validated
    # fractions on the right, preserving the exact instant across runtimes.
    if '.' in value:
        value = re.sub(r'[.]([0-9]+)', lambda match: '.' + match[1].ljust(6, '0'), value)
    try:
        return instant(datetime.fromisoformat(value.replace('Z', '+00:00')))
    except ValueError:
        raise ValueError('Invalid research timestamp') from None


def status_attempt(status, now, interval=None):
    """BIS, EC and niche status use the request start as the last success time."""
    attempted = stamp(status['last_attempt_at'])
    if attempted > instant(now):
        raise ValueError('Future attempt')
    success = status.get('last_success_at')
    if success is not None and stamp(success) > attempted:
        raise ValueError('Success later than request')
    if status.get('status') == 'success' and stamp(success) != attempted:
        raise ValueError('Success does not match request')
    if 'archive_confirmed_at' in status and stamp(status['archive_confirmed_at']) > now:
        raise ValueError('Future confirmation')
    if interval is not None and 'next_attempt_at' in status:
        if stamp(status['next_attempt_at']) != attempted + interval:
            raise ValueError('Incorrect collection interval')
    return attempted
