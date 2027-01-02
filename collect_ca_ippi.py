"""One three-response Canadian IPPI check per issue in the existing PPI job.

Never collect from the dashboard. The manual initial issue has no automatic
reservation. A new job must first publish its reservation and holds a local,
one-use marker. A failed check cannot reopen it or extend the previous issue.
"""
import hashlib
import os
import re
import subprocess
from datetime import datetime, timezone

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


def _status_file(path):
    from run_data_collection import _read_document, _public_status
    from ppi_export import _file_version
    require(path.is_file() and not path.is_symlink() and path.stat().st_size <= 2_000_000)
    version = _file_version(path.lstat(), limit=2_000_000)
    status = _read_document(path)
    require(_public_status(status) == status and _file_version(path.lstat(), limit=2_000_000) == version)
    return status, version


def _provider(folder, now):
    """Continue this run's public accounting without bypassing a host pause."""
    status, version = _status_file(folder.parent / _STATUS)
    info = status["providers"][HOST]
    deadline = info.get("retry_after_at")
    completed = stamp(info["last_checked_at"])
    attempted = stamp(info["last_attempt_at"])
    count = info["requests_this_run"]
    began = stamp(status["last_run_timestamp"])
    # This public feed declares no authenticated account quota. Do not
    # infer access or reset an unexpected reported allowance.
    require(info.get("remaining") is None and info.get("limit") is None
            and info.get("budget_evidence", "unknown") == "unknown"
            and (info.get("data_status") != "OFFICIAL_OUTAGE_PAGE"
                 or stamp(info["data_status_at"]) < completed)
            and (deadline is None or stamp(deadline) <= now)
            and info["status"] == "SUCCESS"
            and began <= attempted <= completed <= now
            and (info.get("last_failure_at") is None or stamp(info["last_failure_at"]) <= completed)
            and (began.date() != attempted.date() or count <= info["requests_observed_utc_day"])
            and now - completed < ca.ATTEMPT_LIMIT and attempted - began < ca.ATTEMPT_LIMIT
            and info["counted_day_utc"] == attempted.date().isoformat()
            and info["usage_complete"] is True and info["prior_usage_uncertain"] is False
            and info["requests_uncertain_utc_day"] == 0
            and info["requests_observed_utc_day"] == info["requests_reserved_utc_day"] > 0
            and 0 < count <= 80 - len(ca.FEEDS)
            and info["outcomes_this_run"].get("SUCCESS", 0) > 0
            and count == sum(info["outcomes_this_run"].values())
            and not any(info["outcomes_this_run"].get(k)
                        for k in ("HTTP_401", "HTTP_403", "HTTP_429", "HTTP_503")))
    return status, version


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
    """Read only local refs after the workflow's successful push. Never fetch here."""
    require(os.environ.get("FX_COLLECTOR") == "1" and folder.name == "research_data")
    files = ("research_data/" + ca.JOURNAL, "research_data/" + ca.NAME, _STATUS)
    tracked = [("cat-file", "-e", "HEAD:" + file) for file in files]
    diff = ("diff", "--quiet", "--no-ext-diff", "HEAD")
    for args in (*tracked, (*diff, "refs/remotes/origin/main", "--", *files), (*diff, "--", *files)):
        subprocess.run(["git", *args], cwd=folder.parent, check=True, timeout=5,
                       stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                       env={**os.environ, "GIT_ALLOW_PROTOCOL": "file", "GIT_TERMINAL_PROMPT": "0"})


def _body(reply, index, tick):
    require(reply.status_code == 200 and not reply.history and reply.url == _URLS[index])
    headers = {k.lower(): v for k, v in reply.headers.items()}
    require(not {"content-range", "location", "retry-after"}.intersection(headers)
            and headers.get("content-encoding", "identity").lower() == "identity"
            and headers.get("content-type", "").split(";")[0].strip().lower() in _MIME[index])
    size = headers.get("content-length")
    if size is not None:
        require(re.fullmatch(r"[0-9]{1,12}", size) and 0 < int(size) <= _LIMITS[index]
                and "transfer-encoding" not in headers)
    elif "transfer-encoding" in headers:
        require(headers["transfer-encoding"].strip().lower() == "chunked")
    tick()
    body = bytearray()
    for chunk in reply.iter_content(16384):
        tick()
        require(type(chunk) is bytes and len(body) + len(chunk) <= _LIMITS[index])
        body.extend(chunk)
    require(body and (size is None or len(body) == int(size)))
    return bytes(body)


def _client(folder, now, clock, guard):
    """Use bounded streams while retaining the main collector's counts and pauses."""
    from copy import deepcopy
    from provider_transport import CollectorTransport
    import requests

    path = folder.parent / _STATUS
    state, version = _provider(folder, now)

    def verify():
        require(_status_file(path) == (state, version))

    class GuardedTransport(CollectorTransport):
        # The main transport is the ONLY writer of provider status. Reject any
        # intervening edit, including another host, rather than recreating it.
        def _persist_usage(self, host, **kwargs):
            nonlocal state, version
            require(host == HOST)
            verify()
            super()._persist_usage(host, **kwargs)
            prior = state["providers"][host]
            prior.update(deepcopy(self.usage[host]))
            if host not in self.retry_after:
                prior.pop("retry_after_at", None)
            actual, version = _status_file(path)
            require(actual == state)

    transport = GuardedTransport(status_path=path, clock=clock, durable=True)
    transport.usage[HOST] = deepcopy(state["providers"][HOST])

    def reject_redirect(reply, *args, **kwargs):
        # Even with redirects disabled, requests may consume the body while
        # preparing Response.next. Reject redirects before that preparation.
        if 300 <= reply.status_code < 400:
            reply.close()
            raise requests.RequestException("IPPI_REDIRECT_REFUSED")

    def fetch(index, tick):
        options = dict(stream=True, allow_redirects=False, timeout=(5, 25))
        if index < 2:
            args = {"latestN": 14} if index else {}
            options["json"] = [dict(vectorId=v, **args) for v in ca.VECTORS]
        with requests.Session() as session:
            session.trust_env = False
            session.headers.clear()
            session.hooks["response"].append(reject_redirect)
            session.headers.update({"User-Agent": "FXMacroResearch/1.0", "Accept-Encoding": "identity"})

            def transfer(url, **kwargs):
                # Recheck after the durable request reservation, immediately
                # before networking. Only a complete body counts as a success.
                guard()
                method = session.post if index < 2 else session.get
                with method(url, **kwargs) as reply:
                    if reply.status_code >= 400:
                        return reply  # Transport still accounts for any Retry-After.
                    try:
                        fetch.body = _body(reply, index, tick)
                        fetch.received = tick()
                    except ValueError:
                        raise requests.RequestException("IPPI_TRANSFER_INCOMPLETE") from None
                    return reply

            from types import SimpleNamespace
            transport.client = SimpleNamespace(post=transfer, get=transfer)
            fetch.body, fetch.received = None, None
            response = transport.request("post" if index < 2 else "get", _URLS[index],
                                         before_request=tick, **options)
            require(response.status_code == 200 and fetch.body)
            verify()
            return fetch.body

    fetch.verify = verify
    return fetch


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
