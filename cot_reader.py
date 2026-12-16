"""Keep the optional COT reader and publication schedule compatible on hot updates."""
from importlib import reload
from threading import Lock

_reader_lock = Lock()


def snapshot_reader():
    # A running dashboard may still have the weekly-only parser in memory.
    # Reload in dependency order, before any session reads the new format.
    import cot_context
    import cot_freshness

    with _reader_lock:
        if not hasattr(cot_freshness.ReleaseCalendar, "covers_cadence"):
            reload(cot_freshness)
        if cot_context.parse_cftc_release_calendar is not cot_freshness.parse_cftc_release_calendar:
            reload(cot_context)
        if (not hasattr(cot_freshness.ReleaseCalendar, "covers_cadence")
                or cot_context.parse_cftc_release_calendar is not cot_freshness.parse_cftc_release_calendar):
            raise RuntimeError("COT_READER_INCOMPATIBLE")
        return cot_context
