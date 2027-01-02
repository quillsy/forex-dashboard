"""One Eurostat release plus one API response, inside the existing PPI run."""
from datetime import datetime, timezone
import hashlib

import eu_ppi as eu
import ppi_transport as transfer
from collect_ppi import claim_once, record_reservation, require, reservation_lock, save
from ppi_export import _issue
from research_clock import instant

HOST = "ec.europa.eu"
# The EUR daily yield curve already owns the unsuffixed, day-level marker.
MARKER = "EURPPI"
_LIMITS = (2_000_000, 500_000)
_MEDIA = ({"text/html"}, {"application/json", "application/json-stat", "application/json-stat+json"})


def _previous(folder, now):
    record, generation = _issue(folder / eu.NAME)
    ledger, ledger_id = _issue(folder / eu.JOURNAL)
    require(generation is not None and ledger_id is not None)
    view = eu.validate(record, now, historical=True)
    attempt = eu.attempt(ledger, now)
    prior = view["period"]
    if attempt is None:
        require(view["first"])
    else:
        period, published, reserved = attempt
        if prior == period:
            require(not view["first"] and view["published_at"] == published
                    and record["projection"]["reserved_at"] == reserved.isoformat())
        else:
            require(eu.next_month(prior) == period and view["next_due_at"] == published
                    and view["checked_at"] < reserved)
    return view, attempt, (generation, ledger_id)


def reserve(folder, now):
    """No refresh unless the previous publication supplies an explicit successor."""
    now = instant(now)
    with reservation_lock(folder):
        view, prior, identity = _previous(folder, now)
        published = view["next_due_at"]
        period = eu.next_month(view["period"])
        if (now < published + eu.RELEASE_WAIT or prior is not None and prior[0] >= period
                or now.astimezone(eu.ZONE).strftime("%Y-%m") != eu.next_month(period, 2)):
            return False
        transfer.provider(folder, now, HOST, len(eu.FEEDS))
        entry = dict(dataset=eu.PRODUCT, period=period, published_at=published.isoformat(),
                     started_at=now.isoformat())
        require(eu.attempt(entry, now) == (period, published, now))
        require(_previous(folder, now)[2] == identity)
        save(folder / eu.JOURNAL, entry)
        record_reservation(folder, MARKER, period, now)
        return True


def refresh(folder, now, fetch=None, *, clock=None):
    """Use a fresh complete response for each check. A failed transfer is never replayed."""
    import eu_ppi_source as source

    last = instant(now)
    if clock is None:
        clock = lambda: datetime.now(timezone.utc)
    require(callable(clock))
    view, attempt, identity = _previous(folder, last)
    require(attempt is not None)
    period, published, start = attempt
    limit = start + eu.ATTEMPT_LIMIT
    require(period == eu.next_month(view["period"]) and start <= last < limit)
    urls = source.news_url(published), source.api_url(period)
    require(urls[0] == eu.release_url(published))
    verify = lambda: None
    automatic = fetch is None

    def observed():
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
        require((_issue(folder / eu.NAME)[1], _issue(folder / eu.JOURNAL)[1]) == identity)
        return tick()

    def reader(reply, index, tick):
        return transfer.body(reply, index, tick, urls, _MEDIA, _LIMITS)

    if automatic:
        fetch = transfer.client(folder, guard(), observed, guard, origin=HOST, urls=urls, reader=reader)
        verify = fetch.verify
        transfer.published(folder, eu.JOURNAL, eu.NAME)
    require(callable(fetch))
    guard()
    claim_once(folder, MARKER, period, start)
    receipts, bodies = [], []
    for index, name in enumerate(eu.FEEDS):
        guard()
        raw = fetch(index, tick)
        at = instant(fetch.received) if automatic else tick()
        require(type(raw) is bytes and 0 < len(raw) <= _LIMITS[index])
        receipts.append(dict(source=name, at=at.isoformat(), sha256=hashlib.sha256(raw).hexdigest()))
        bodies.append(raw)
        guard()
        if index == 0:
            due = instant(source.parse_news(raw, period, published).next_due_at)
            eu._release(eu.next_month(period), due)
            limit = min(limit, due)
    parsed = source.normalize(*bodies, period, published, at)
    require(eu.checked_stamp(parsed["next_due_at"]) == due)
    checked = guard()
    item = eu.projection(period, published, due, start.isoformat(), receipts, parsed["measures"], checked)
    record = dict(projection=item, sha256=eu.digest(item))
    eu.validate(record, checked)
    with reservation_lock(folder):
        guard()
        save(folder / eu.NAME, record, before_replace=guard)
