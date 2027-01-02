"""One three-response Canadian IPPI check per issue in the existing PPI job.

Never collect from the dashboard. The manual initial issue has no automatic
reservation. A new job must first publish its reservation and holds a local,
one-use marker. A failed check cannot reopen it or extend the previous issue.
"""
import hashlib
from datetime import datetime, timezone

import ppi_transport as transfer
import ca_ippi as ca
import ca_ippi_source as source
from collect_ppi import claim_once, record_reservation, require, reservation_lock, save
from ppi_export import _issue
from research_clock import instant, stamp

HOST = "www150.statcan.gc.ca"
_WDS = "https://" + HOST + "/t1/wds/rest/"
_URLS = (_WDS + "getSeriesInfoFromVector", _WDS + "getDataFromVectorsAndLatestNPeriods",
         "https://" + HOST + "/n1/tbl/csv/18100265-eng.zip")
_MIME = ({"application/json"}, {"application/json"},
         {"application/zip", "application/x-zip-compressed", "application/octet-stream", "binary/octet-stream"})
_LIMITS = (65536, 65536, 1_000_000)
_STATUS = "data_collection_status.json"


def _previous(folder, now):
    record, version = _issue(folder / ca.NAME)
    book, ledger = _issue(folder / ca.JOURNAL)
    require(version is not None and ledger is not None)
    data = ca.validate(record, now, historical=True)
    attempt = ca.attempt(book, now)
    prior = data["period"]
    if attempt is None:
        require(prior == ca.FIRST)
    else:
        period, start = attempt
        require(prior <= period)
        if prior == period:
            require(record["projection"]["reserved_at"] == start.isoformat())
        else:
            require(data["checked_at"] < start)
    return prior, attempt, (version, ledger)


def _provider(folder, now):
    return transfer.provider(folder, now, HOST, len(ca.FEEDS))


def reserve(folder, now):
    now = instant(now)
    slot = ca.window(now)
    if not slot or slot[0] == ca.FIRST or now < slot[1] + ca.RELEASE_WAIT:
        return False
    period = slot[0]
    with reservation_lock(folder):
        prior, previous, identity = _previous(folder, now)
        if prior >= period or (previous and previous[0] >= period):
            return False
        _provider(folder, now)
        entry = dict(product=ca.PRODUCT, period=period, started_at=now.isoformat())
        require(ca.attempt(entry, now) == (period, now))
        require(_previous(folder, now)[2] == identity)
        save(folder / ca.JOURNAL, entry)
        record_reservation(folder, "CAD", period, now)
        return True


def _published(folder):
    transfer.published(folder, ca.JOURNAL, ca.NAME)


def _body(reply, index, tick):
    return transfer.body(reply, index, tick, _URLS, _MIME, _LIMITS)


def _client(folder, now, clock, guard):
    posts = ([dict(vectorId=v) for v in ca.VECTORS], [dict(vectorId=v, latestN=14) for v in ca.VECTORS])
    return transfer.client(folder, now, clock, guard, origin=HOST, urls=_URLS, reader=_body, posts=posts)


def refresh(folder, now, fetch=None, *, clock=None):
    """Bind the final file to one release, the unchanged file pair and the full responses."""
    last = instant(now)
    if clock is None:
        clock = lambda: datetime.now(timezone.utc)
    require(callable(clock))
    prior, attempt, identity = _previous(folder, last)
    require(attempt is not None)
    period, start = attempt
    _, publication, due = ca.WINDOWS[period]
    limit = min(due, start + ca.ATTEMPT_LIMIT)
    require(prior < period and start <= last < limit)

    verify = lambda: None
    automated = fetch is None

    def observed():
        # A late error still carries a provider pause. Record the response
        # clock and let the next data guard reject a late observation.
        nonlocal last
        at = instant(clock())
        require(at >= last)
        last = at
        return at

    def tick(sample=None):
        at = observed() if sample is None else instant(sample)
        require(last <= at < limit)
        return at

    def guard():
        verify()
        require((_issue(folder / ca.NAME)[1], _issue(folder / ca.JOURNAL)[1]) == identity)
        return tick()

    if fetch is None:
        fetch = _client(folder, guard(), observed, guard)
        verify = fetch.verify
        _published(folder)
    require(callable(fetch))
    guard()
    claim_once(folder, "CAD", period, start)
    receipts, bodies = [], []
    for index, name in enumerate(ca.FEEDS):
        guard()
        raw = fetch(index, tick)
        at = fetch.received if automated else tick()
        require(type(raw) is bytes and 0 < len(raw) <= _LIMITS[index])
        receipts.append(dict(source=name, at=at.isoformat(), sha256=hashlib.sha256(raw).hexdigest()))
        bodies.append(raw)
        guard()
        if index == 0:
            source.check_definitions(raw)
        elif index == 1:
            source.check_series(raw, period, publication, at)
    response = ca.checked_stamp(receipts[1]["at"])
    levels = source.normalize(*bodies, period, publication, response)
    checked = guard()
    item = ca.projection(period, start.isoformat(), receipts, levels, checked)
    record = dict(projection=item, sha256=ca.digest(item))
    ca.validate(record, checked)
    with reservation_lock(folder):
        guard()
        save(folder / ca.NAME, record, before_replace=guard)
