"""Bounded transfers for licensed PPI releases in the existing collector job."""
import os
import re
import subprocess
from urllib.parse import urlsplit

from collect_ppi import require
from ppi_export import ATTEMPT_LIMIT
from research_clock import stamp

_STATUS = "data_collection_status.json"


def _status_file(path):
    from run_data_collection import _read_document, _public_status
    from ppi_export import _file_version
    require(path.is_file() and not path.is_symlink() and path.stat().st_size <= 2_000_000)
    version = _file_version(path.lstat(), limit=2_000_000)
    status = _read_document(path)
    require(_public_status(status) == status and _file_version(path.lstat(), limit=2_000_000) == version)
    return status, version


def provider(folder, now, host, responses):
    """Continue this run's public accounting without bypassing a host pause."""
    status, version = _status_file(folder.parent / _STATUS)
    info = status["providers"][host]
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
            and now - completed < ATTEMPT_LIMIT and attempted - began < ATTEMPT_LIMIT
            and info["counted_day_utc"] == attempted.date().isoformat()
            and info["usage_complete"] is True and info["prior_usage_uncertain"] is False
            and info["requests_uncertain_utc_day"] == 0
            and info["requests_observed_utc_day"] == info["requests_reserved_utc_day"] > 0
            and 0 < count <= 80 - responses
            and info["outcomes_this_run"].get("SUCCESS", 0) > 0
            and count == sum(info["outcomes_this_run"].values())
            and not any(info["outcomes_this_run"].get(k)
                        for k in ("HTTP_401", "HTTP_403", "HTTP_429", "HTTP_503")))
    return status, version


def published(folder, journal, name):
    """Read only local refs after the workflow's successful push. Never fetch here."""
    require(os.environ.get("FX_COLLECTOR") == "1" and folder.name == "research_data")
    files = ("research_data/" + journal, "research_data/" + name, _STATUS)
    tracked = [("cat-file", "-e", "HEAD:" + file) for file in files]
    diff = ("diff", "--quiet", "--no-ext-diff", "HEAD")
    for args in (*tracked, (*diff, "refs/remotes/origin/main", "--", *files), (*diff, "--", *files)):
        subprocess.run(["git", *args], cwd=folder.parent, check=True, timeout=5,
                       stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                       env={**os.environ, "GIT_ALLOW_PROTOCOL": "file", "GIT_TERMINAL_PROMPT": "0"})


def body(reply, index, tick, urls, media, limits):
    require(reply.status_code == 200 and not reply.history and reply.url == urls[index])
    headers = {k.lower(): v for k, v in reply.headers.items()}
    require(not {"content-range", "location", "retry-after"}.intersection(headers)
            and headers.get("content-encoding", "identity").lower() == "identity"
            and headers.get("content-type", "").split(";")[0].strip().lower() in media[index])
    size = headers.get("content-length")
    if size is not None:
        require(re.fullmatch(r"[0-9]{1,12}", size) and 0 < int(size) <= limits[index]
                and "transfer-encoding" not in headers)
    elif "transfer-encoding" in headers:
        require(headers["transfer-encoding"].strip().lower() == "chunked")
    tick()
    body = bytearray()
    for chunk in reply.iter_content(16384):
        tick()
        require(type(chunk) is bytes and len(body) + len(chunk) <= limits[index])
        body.extend(chunk)
    require(body and (size is None or len(body) == int(size)))
    return bytes(body)


def client(folder, now, clock, guard, *, origin, urls, reader, posts=()):
    """Use bounded streams while retaining the main collector's counts and pauses."""
    from copy import deepcopy
    from provider_transport import CollectorTransport
    import requests

    require(origin in ("www150.statcan.gc.ca", "ec.europa.eu") and urls and len(posts) <= len(urls))
    for url in urls:
        target = urlsplit(url)
        require(target.scheme == "https" and target.netloc == origin and not target.fragment)
    path = folder.parent / _STATUS
    state, version = provider(folder, now, origin, len(urls))

    def verify():
        require(_status_file(path) == (state, version))

    class GuardedTransport(CollectorTransport):
        # The main transport is the ONLY writer of provider status. Reject any
        # intervening edit, including another host, rather than recreating it.
        def _persist_usage(self, host, **kwargs):
            nonlocal state, version
            require(host == origin)
            verify()
            super()._persist_usage(host, **kwargs)
            prior = state["providers"][host]
            prior.update(deepcopy(self.usage[host]))
            if host not in self.retry_after:
                prior.pop("retry_after_at", None)
            actual, version = _status_file(path)
            require(actual == state)

    transport = GuardedTransport(status_path=path, clock=clock, durable=True)
    transport.usage[origin] = deepcopy(state["providers"][origin])

    def reject_redirect(reply, *args, **kwargs):
        # Even with redirects disabled, requests may consume the body while
        # preparing Response.next. Reject redirects before that preparation.
        if 300 <= reply.status_code < 400:
            reply.close()
            raise requests.RequestException("PPI_REDIRECT_REFUSED")

    def fetch(index, tick):
        options = dict(stream=True, allow_redirects=False, timeout=(5, 25))
        require(type(index) is int and 0 <= index < len(urls))
        if index < len(posts):
            options["json"] = posts[index]
        with requests.Session() as session:
            session.trust_env = False
            session.headers.clear()
            session.hooks["response"].append(reject_redirect)
            session.headers.update({"User-Agent": "FXMacroResearch/1.0", "Accept-Encoding": "identity"})

            def transfer(url, **kwargs):
                # Recheck after the durable request reservation, immediately
                # before networking. Only a complete body counts as a success.
                guard()
                method = session.post if index < len(posts) else session.get
                with method(url, **kwargs) as reply:
                    if reply.status_code >= 400:
                        return reply  # Transport still accounts for any Retry-After.
                    try:
                        fetch.body = reader(reply, index, tick)
                        fetch.received = tick()
                    except ValueError:
                        raise requests.RequestException("PPI_TRANSFER_INCOMPLETE") from None
                    return reply

            from types import SimpleNamespace
            transport.client = SimpleNamespace(post=transfer, get=transfer)
            fetch.body, fetch.received = None, None
            response = transport.request("post" if index < len(posts) else "get", urls[index],
                                         before_request=tick, **options)
            require(response.status_code == 200 and fetch.body)
            verify()
            return fetch.body

    fetch.verify = verify
    return fetch
