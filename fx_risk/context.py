"""Bind an optional server-side analysis to the host's immutable daily context."""
import json
import re

import ecb_daily

from . import source


def selected():
    """Only the main application's pinned, verified data directories are eligible."""
    try:
        import live_data
        folder = live_data.selected_live_directory()
        root = live_data.runtime_directory()
        if folder.is_symlink() or folder.parent.is_symlink() or not folder.is_dir():
            return None
        if folder.parent == root / "shared-snapshots" and re.fullmatch("[a-f0-9]{40}", folder.name):
            return "shared", folder.name
        if folder.parent == root / "bundled-snapshots" and re.fullmatch("[a-f0-9]{64}", folder.name):
            return "bundled", folder.name
    except Exception:
        pass
    return None


def verified(displayed, fallback, version, now):
    """Match all seven fields to this render, both before and after the calculation."""
    if not version or not displayed or version != selected():
        return None
    original = ecb_daily.decode_current(json.dumps(displayed).encode("utf-8"), now)
    if original is None:
        return None
    if version[0] == "shared":
        # The host callback is already pinned and cached by commit. No unpinned fallback.
        if not callable(fallback):
            return None
        reference = ecb_daily.decode_current(fallback(), now)
    elif version[0] == "bundled":
        reference = ecb_daily.read_current(ecb_daily.PATH, now)
    else:
        return None
    if reference != original or selected() != version:
        return None
    return reference


def current(displayed, fallback, version, *, clock=None):
    """A missing or changed daily context never opens the archive or reveals old output."""
    clock = clock or source.now_utc
    now = clock()
    due = source.expected_day(now)
    if not displayed:
        return source.View(due, None, "bulletin")
    note = verified(displayed, fallback, version, now)
    if note is None:
        return source.View(due, None, "revision")
    view = source.SERVICE.read(note)
    if view.current is None:
        return view
    end = clock()
    if end < now or source.expected_day(end) != due or view.due != due or view.current.day != due:
        return source.View(source.expected_day(end), None, "clock")
    if (view.status != "compared" or view.current.fetched > end
            or verified(displayed, fallback, version, end) != note):
        return source.View(due, None, "revision")
    final = clock()
    if final < end or source.expected_day(final) != due:
        return source.View(source.expected_day(final), None, "clock")
    return view
