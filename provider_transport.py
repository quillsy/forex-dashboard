"""Collector-only HTTP with run deduplication and secret-free usage telemetry."""
import hashlib
import json
import os
from datetime import datetime, timedelta, timezone
from email.utils import parsedate_to_datetime
from pathlib import Path
import re
from urllib.parse import parse_qsl, urlparse

import requests as http
from urllib3.exceptions import ReadTimeoutError


# Fixed public labels only. The shared snapshot retains the existing TIMEOUT
# category, so operators can diagnose stalled sources without exporting errors.
_TIMEOUT_LABELS = {
    "opendata.swiss": "CH_CATALOG",
    "ckan.opendata.swiss": "CH_CATALOG",
    "dam-api.bfs.admin.ch": "CH_FILE",
    "www150.statcan.gc.ca": "STATCAN",
    "data-api.ecb.europa.eu": "ECB_API",
    "data.api.abs.gov.au": "ABS",
    "home.treasury.gov": "TREASURY",
    "api.statistiken.bundesbank.de": "BUNDESBANK",
    "www.mof.go.jp": "JP_MOF",
}


def swiss_asset_get(client, url, *, operation, timeout):
    """Distinguish two publications sharing the same file host. Never send the label."""
    options = {"timeout": timeout, "allow_redirects": False}
    if isinstance(client, CollectorTransport):
        options["swiss_operation"] = operation
    return client.get(url, **options)


def _timeout_label(parsed, method, options, swiss_operation=None):
    """Identify known public operations without printing request material."""
    host = parsed.hostname
    if host == "dam-api.bfs.admin.ch" and method == "get" and type(swiss_operation) is str:
        if re.fullmatch(r"/hub/api/dam/assets/[0-9]+/master", parsed.path):
            if swiss_operation == "labour":
                return "CH_LABOUR_FILE"
            if swiss_operation == "hicp":
                return "CH_HICP_FILE"
        if swiss_operation == "hicp" and re.fullmatch(r"/hub/api/dam/assets/[0-9]+", parsed.path):
            return "CH_HICP_METADATA"
    if (host == "data-api.ecb.europa.eu" and method == "get"
            and parsed.path == "/service/data/FM/B.U2.EUR.4F.KR.DFR.LEV"):
        return "ECB_DEPOSIT_RATE"
    if host == "www150.statcan.gc.ca" and method == "post":
        body = options.get("json")
        if type(body) is list and len(body) == 1 and type(body[0]) is dict:
            row = body[0]
            vector, product = row.get("vectorId"), row.get("productId")
            group = None
            if type(vector) is int and vector == 41690973 and product is None:
                group = "CPI"
            elif type(product) is int and vector is None:
                group = {18100004: "CPI", 36100104: "GDP", 14100287: "LABOUR"}.get(product)
            operation = {
                "/t1/wds/rest/getDataFromVectorsAndLatestNPeriods": "VALUES",
                "/t1/wds/rest/getDataFromCubePidCoordAndLatestNPeriods": "VALUES",
                "/t1/wds/rest/getSeriesInfoFromVector": "SERIES",
                "/t1/wds/rest/getSeriesInfoFromCubePidCoord": "SERIES",
                "/t1/wds/rest/getCubeMetadata": "TABLE",
            }.get(parsed.path)
            if group and operation:
                return "STATCAN_" + group + "_" + operation
    return _TIMEOUT_LABELS[host]


COMPROMISED_PROVIDER_HOSTS = frozenset({
    "fcsapi.com", "alphavantage.co", "benzinga.com",
    "financialmodelingprep.com", "stockdata.org",
})
_CREDENTIAL_HOSTS = {
    **dict.fromkeys(("ALPHA_VANTAGE_API_KEY", "AV_API_KEY", "AV_KEY"), "www.alphavantage.co"),
    **dict.fromkeys(("BENZINGA_API_KEY", "BENZINGA_KEY"), "api.benzinga.com"),
    **dict.fromkeys(("FCS_API_KEY", "FCS_KEY"), "api-v4.fcsapi.com"),
    **dict.fromkeys(("FMP_API_KEY", "FMP_KEY"), "financialmodelingprep.com"),
    **dict.fromkeys(("STOCKDATA_API_KEY", "STOCKDATA_KEY", "STOCKDATA_TOKEN",
                     "STOCK_DATA_API_KEY", "STOCKDATA_API_TOKEN", "STOCK_DATA_KEY"), "api.stockdata.org"),
}


def credential_rotation_required(host):
    """Operator acknowledgement is configuration, not proof of provider revocation."""
    host = host.strip().lower()
    root = next((root for root in COMPROMISED_PROVIDER_HOSTS
                 if host == root or host.endswith("." + root)), None)
    rotated = {item.strip().lower() for item in
               os.environ.get("FX_ROTATED_PROVIDER_HOSTS", "").split(",")}
    return bool(root and host not in rotated and root not in rotated)


def credential_key_blocked(name):
    host = _CREDENTIAL_HOSTS.get(name.upper())
    return bool(host and credential_rotation_required(host))


def load_dashboard_environment(folder):
    """Import only documented settings from this project's local file."""
    if (os.environ.get("FX_FALLBACK_MODE") == "1"
            or os.environ.get("PYTHON_DOTENV_DISABLED", "").lower() in {"1", "true", "t", "yes", "y", "on"}):
        return
    path = Path(folder) / ".env"
    if not path.is_file() or path.is_symlink():
        return
    from dotenv import dotenv_values
    # Keep local settings literal. Do not copy unrelated environment variables
    # into credentials or let a local file switch the UI into collector mode.
    settings = dotenv_values(path, interpolate=False)
    for name in ("FX_ROTATED_PROVIDER_HOSTS", "FX_RBNZ_AUTOMATION_APPROVED",
                 "FRED_API_KEY", "ESTAT_APP_ID", "FCS_API_KEY", "DASHBOARD_OPERATOR_PASSWORD"):
        if name == "DASHBOARD_OPERATOR_PASSWORD" and os.environ.get("FX_COLLECTOR") == "1":
            continue
        value = settings.get(name)
        if value and "${" not in value and not credential_key_blocked(name):
            os.environ.setdefault(name, value)


def provider_day_counts(info, day):
    """Local UTC-day counts; older interrupted usage stays explicitly unknown."""
    same_day = info.get("counted_day_utc") == day
    prior_uncertain = (info.get("prior_usage_uncertain") is True
                       or (not same_day and info.get("usage_complete") is False))

    def count(field, default=0):
        value = info.get(field, default) if same_day else 0
        return value if type(value) is int and value >= 0 else None

    observed = count("requests_observed_utc_day")
    uncertain = count("requests_uncertain_utc_day")
    reserved = count("requests_reserved_utc_day", observed)
    return {"counted_day_utc": day, "requests_observed_utc_day": observed,
            "requests_reserved_utc_day": reserved, "requests_uncertain_utc_day": uncertain,
            "prior_usage_uncertain": prior_uncertain,
            "usage_complete": (not prior_uncertain and uncertain == 0
                               and observed is not None and reserved is not None)}


def _private_request(parsed, options):
    """Recognize credential fields used by the collectors without logging values."""
    if options.get("auth") or options.get("cookies"):
        return True
    # A POST redirect may resend the full original payload, including registration keys.
    if options.get("data") is not None or options.get("json") is not None:
        return True
    for fields in (parse_qsl(parsed.query, keep_blank_values=True),
                   options.get("params"), options.get("headers")):
        if not fields:
            continue
        if isinstance(fields, dict):
            names = fields.keys()
        elif isinstance(fields, (tuple, list)):
            names = (item[0] for item in fields)
        else:
            return True
        for key in names:
            normalized = re.sub("[^a-z0-9]", "", str(key).lower())
            if normalized.endswith(("key", "token", "authorization", "cookie", "appid", "secret", "password")):
                return True
    return False


class AbsSeriesPause(http.RequestException):
    """Fixed operation tag for a locally skipped ABS data request."""
    def __init__(self, factor):
        super().__init__("PROVIDER_COOLDOWN")
        self.factor = factor


def _cooldown_error(method, url, private):
    if not private and method == "get" and type(url) is str:
        # Match the two published, keyless index paths exactly. No query,
        # request options or response text may become part of a diagnostic.
        if url == "https://data.api.abs.gov.au/rest/data/LF/M13.3.1599.20.AUS.M":
            return AbsSeriesPause("Arbeitsmarkt")
        if url == "https://data.api.abs.gov.au/rest/data/ANA_AGG/M1.GPM.20.AUS.Q":
            return AbsSeriesPause("GDP")
    return http.RequestException("PROVIDER_COOLDOWN")


class CollectorTransport:
    RequestException = http.RequestException
    exceptions = http.exceptions

    def __init__(self, client=None, status_path="data_collection_status.json", clock=None,
                 durable=False):
        self.client = client or http
        self.clock = clock or (lambda: datetime.now(timezone.utc))
        self.status_path = Path(status_path).resolve()
        # Importing the UI, or constructing a transport in an offline test,
        # never enables writes to the production status file.
        self.durable = durable is True
        self.persistence_failed = False
        # Process-local time of the latest policy or yield observation.
        # This is not a successful check and must not extend any data deadline.
        self.rate_clock_floor = None
        self.responses = {}
        self.usage = {}
        self.cooldown = set()
        self.retry_after = {}
        self._restore_retry_after()

    def _restore_retry_after(self):
        try:
            providers = json.loads(self.status_path.read_text()).get("providers", {})
            for host, info in providers.items():
                if not isinstance(host, str) or not re.fullmatch(r"[a-z0-9.-]+", host) or not isinstance(info, dict):
                    continue
                deadline = self._deadline(info.get("retry_after_at"))
                if (deadline and deadline > self.clock()
                        and deadline > self.retry_after.get(host, datetime.min.replace(tzinfo=timezone.utc))):
                    self.retry_after[host] = deadline
        except (OSError, ValueError, TypeError, AttributeError):
            pass

    def enable_durable_usage(self):
        """Called by the locked collector before its first provider request."""
        if any(item.get("requests_this_run", 0) for item in self.usage.values()):
            raise RuntimeError("PROVIDER_ATTEMPT_ALREADY_STARTED")
        self.durable = True
        self._restore_retry_after()

    def _persist_usage(self, host, *, reserved=False, completed=False, at=None):
        """Reserve before I/O; a returned client call is separate evidence.

        An interrupted reservation remains uncertain. Neither a reservation
        nor a returned HTTP response confirms the provider's consumed quota.
        The collector's process lock serializes writers to this local file.
        """
        if not self.durable:
            return
        import tempfile
        temporary = None
        try:
            try:
                status = json.loads(self.status_path.read_text())
            except FileNotFoundError:
                status = {}
            if not isinstance(status, dict) or not isinstance(status.get("providers", {}), dict):
                raise ValueError("INVALID_PROVIDER_STATUS")
            providers = status.setdefault("providers", {})
            old = providers.get(host, {})
            if not isinstance(old, dict):
                raise ValueError("INVALID_PROVIDER_STATUS")
            if old.get("retry_after_at") is not None and self._deadline(old["retry_after_at"]) is None:
                raise ValueError("INVALID_PROVIDER_STATUS")
            day = (at or self.clock()).astimezone(timezone.utc).date().isoformat()
            counts = provider_day_counts(old, day)
            observed = counts["requests_observed_utc_day"]
            uncertain = counts["requests_uncertain_utc_day"]
            reservations = counts["requests_reserved_utc_day"]
            if reserved:
                uncertain = uncertain + 1 if uncertain is not None else None
                reservations = reservations + 1 if reservations is not None else None
            if completed:
                observed = observed + 1 if observed is not None else None
                uncertain = max(0, uncertain - 1) if uncertain is not None else None
            usage = self.usage[host]
            usage.update(counted_day_utc=day, requests_observed_utc_day=observed,
                         requests_reserved_utc_day=reservations,
                         requests_uncertain_utc_day=uncertain,
                         prior_usage_uncertain=counts["prior_usage_uncertain"],
                         usage_complete=(not counts["prior_usage_uncertain"] and uncertain == 0
                                         and observed is not None and reservations is not None))
            provider = dict(old, **usage)
            if host not in self.retry_after:
                provider.pop("retry_after_at", None)
            providers[host] = provider
            descriptor, temporary = tempfile.mkstemp(prefix=".provider-", dir=self.status_path.parent)
            with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
                json.dump(status, handle, ensure_ascii=False, indent=2, allow_nan=False)
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(temporary, self.status_path)
        except (OSError, ValueError, TypeError):
            # No attempt without a durable reservation; no private paths or
            # exception text are exposed to an official-source fallback.
            self.persistence_failed = True
            raise http.RequestException("PROVIDER_ATTEMPT_PERSISTENCE_FAILED") from None
        finally:
            try:
                if temporary is not None and os.path.exists(temporary):
                    os.unlink(temporary)
            except OSError:
                pass

    @staticmethod
    def _deadline(raw):
        try:
            if not isinstance(raw, str):
                return None
            value = datetime.fromisoformat(raw.replace("Z", "+00:00"))
            return value.astimezone(timezone.utc) if value.tzinfo is not None else None
        except (ValueError, OverflowError):
            return None

    def _parse_retry_after(self, raw):
        if not isinstance(raw, str):
            return None
        try:
            raw = raw.strip()
            if re.fullmatch(r"[0-9]{1,10}", raw):
                return self.clock() + timedelta(seconds=int(raw))
            deadline = parsedate_to_datetime(raw)
            if deadline.tzinfo is None:
                return None
            deadline = deadline.astimezone(timezone.utc)
            return deadline if deadline > self.clock() else None
        except (ValueError, TypeError, OverflowError):
            return None

    def _record_outcome(self, usage, category):
        # Fixed categories only; never exception messages, URLs or payloads.
        outcomes = usage["outcomes_this_run"]
        outcomes[category] = outcomes.get(category, 0) + 1
        if category != "SUCCESS":
            usage["last_failure_at"] = self.clock().isoformat()

    def note_official_outage(self, host):
        """Record a recognized provider outage hidden behind an HTTP 200 page."""
        if host != "www150.statcan.gc.ca":
            return
        usage = self.usage.get(host)
        if isinstance(usage, dict):
            # HTTP outcome remains recorded as SUCCESS; this is the separately
            # validated content status shown to the operator.
            usage["status"] = "SOURCE_UNAVAILABLE"
            usage["data_status"] = "OFFICIAL_OUTAGE_PAGE"
            usage["data_status_at"] = self.clock().isoformat()
            usage["last_failure_at"] = usage["data_status_at"]
            self._persist_usage(host)

    def record_rate_time(self, stamp):
        from live_data import _check_instant
        instant = _check_instant(stamp)
        if instant is None or (self.rate_clock_floor is not None and instant < self.rate_clock_floor):
            raise ValueError("RATE_CLOCK_UNCONFIRMED")
        self.rate_clock_floor = instant

    def get(self, url, **kwargs):
        return self.request("get", url, **kwargs)

    def post(self, url, **kwargs):
        return self.request("post", url, **kwargs)

    def request(self, method, url, *, before_request=None, after_request=None, rate_check=False,
                swiss_operation=None, **kwargs):
        if os.environ.get("FX_COLLECTOR") != "1":
            raise http.RequestException("LIVE_DATA_IS_COLLECTED_CENTRALLY")
        parsed = urlparse(url)
        host = parsed.hostname
        if not host or parsed.scheme != "https" or parsed.username is not None:
            raise http.RequestException("INVALID_PROVIDER_ORIGIN")
        if host == "ckan.opendata.swiss":
            from official_quarterly_labour import CH_CATALOG
            if (method != "get" or url != CH_CATALOG or kwargs.get("allow_redirects") is not False
                    or _private_request(parsed, kwargs)):
                raise http.RequestException("INVALID_PROVIDER_ORIGIN")
            # The public portal and its documented CKAN service are one
            # provider. Preserve existing counters and Retry-After deadlines.
            host = "opendata.swiss"
        private = _private_request(parsed, kwargs)
        if private:
            if "verify" in kwargs and not kwargs["verify"]:
                raise http.RequestException("PROVIDER_TLS_REQUIRED")
            kwargs["allow_redirects"] = False
        if (host == "rbnz.govt.nz" or host.endswith(".rbnz.govt.nz")) and os.environ.get("FX_RBNZ_AUTOMATION_APPROVED") != "1":
            raise http.RequestException("PROVIDER_AUTOMATION_PERMISSION_REQUIRED")
        if credential_rotation_required(host):
            raise http.RequestException("CREDENTIAL_ROTATION_REQUIRED")
        # No raw URLs, parameters, tokens, response bodies or credential hashes
        # are exported. Hashes exist only within this process for deduplication.
        identity = hashlib.sha256(json.dumps([method, url, kwargs], sort_keys=True, default=str).encode()).hexdigest()
        if identity in self.responses:
            result = self.responses[identity]
            if result is None:
                raise http.RequestException("PROVIDER_REQUEST_FAILED")
            return result
        if self.durable:
            self._restore_retry_after()
        usage = self.usage.setdefault(host, {"requests_this_run": 0, "status": "NOT_CHECKED",
                                           "remaining": None, "limit": None, "reset_at": None,
                                           "budget_evidence": "unknown", "outcomes_this_run": {}})
        deadline = self.retry_after.get(host)
        if deadline and deadline > self.clock():
            usage.update(status="PROVIDER_COOLDOWN", retry_after_at=deadline.isoformat())
            raise _cooldown_error(method, url, private)
        if deadline:
            self.retry_after.pop(host, None)
            usage.pop("retry_after_at", None)
        if host in self.cooldown:
            raise _cooldown_error(method, url, private)
        if usage["requests_this_run"] >= 80:
            usage["status"] = "RUN_SAFETY_LIMIT"
            self.cooldown.add(host)
            raise http.RequestException("RUN_SAFETY_LIMIT")
        attempted_at = self.clock()
        if rate_check:
            self.record_rate_time(attempted_at)
        if before_request is not None:
            before_request(attempted_at)
        usage["last_attempt_at"] = attempted_at.isoformat()
        usage["status"] = "REQUEST_RESERVED"
        self._persist_usage(host, reserved=True, at=attempted_at)
        usage["requests_this_run"] += 1
        self.responses[identity] = None
        try:
            response = getattr(self.client, method)(url, **kwargs)
        except http.RequestException as error:
            usage["status"] = "NETWORK_ERROR"
            category = ("TLS_ERROR" if isinstance(error, http.exceptions.SSLError) else
                        "TIMEOUT" if isinstance(error, http.exceptions.Timeout) else
                        "CONNECTION_ERROR" if isinstance(error, http.exceptions.ConnectionError) else
                        "NETWORK_ERROR")
            self._record_outcome(usage, category)
            self._persist_usage(host, completed=True, at=attempted_at)
            if after_request is not None:
                after_request(attempted_at)
            # Preserve only safe transient categories for a bounded same-series
            # alternate transport. Never carry request/response objects or URLs.
            if isinstance(error, http.exceptions.SSLError):
                raise http.RequestException("PROVIDER_REQUEST_FAILED") from None
            # Requests wraps a timeout while consuming the body as a
            # ConnectionError. Keep that public category and all retry rules.
            body_timeout = (type(error) is http.exceptions.ConnectionError
                            and len(error.args) == 1 and isinstance(error.args[0], ReadTimeoutError))
            if (self.durable and host in _TIMEOUT_LABELS
                    and (body_timeout or isinstance(error, http.exceptions.Timeout))):
                phase = ("CONNECT" if isinstance(error, http.exceptions.ConnectTimeout) else
                         "READ" if body_timeout or isinstance(error, http.exceptions.ReadTimeout) else "UNSPECIFIED")
                try:
                    print("Provider timeout", _timeout_label(parsed, method, kwargs, swiss_operation), phase)
                except (OSError, ValueError):
                    pass  # A closed log must not change provider failure handling.
            if isinstance(error, http.exceptions.Timeout):
                raise http.exceptions.Timeout("PROVIDER_REQUEST_FAILED") from None
            if isinstance(error, http.exceptions.ConnectionError):
                raise http.exceptions.ConnectionError("PROVIDER_REQUEST_FAILED") from None
            raise http.RequestException("PROVIDER_REQUEST_FAILED") from None
        received = self.clock()
        usage["last_checked_at"] = received.isoformat()
        usage["status"] = "SUCCESS" if 200 <= response.status_code < 300 else "HTTP_" + str(response.status_code)
        self._record_outcome(usage, usage["status"])
        if response.status_code in (429, 503):
            deadline = self._parse_retry_after(response.headers.get("Retry-After"))
            if deadline:
                self.retry_after[host] = deadline
                usage["retry_after_at"] = deadline.isoformat()
            else:
                self.cooldown.add(host)
        if response.status_code in (401, 403):
            self.cooldown.add(host)
        # In particular, retain a confirmed Retry-After before the caller
        # parses a payload or reaches the collector's final save_status.
        self._persist_usage(host, completed=True, at=attempted_at)
        if after_request is not None:
            after_request(attempted_at)
        # Preserve provider cooldowns even when a clock sample is inconsistent.
        if rate_check:
            self.record_rate_time(received)
        if response.status_code >= 400 or (private and 300 <= response.status_code < 400):
            # Neither provider bodies nor redirect locations belong in UI errors.
            clean = http.Response()
            clean.status_code = response.status_code
            clean._content = b""
            clean.url = "https://" + host
            # Keep the verified year only. A host-level 404 alone cannot prove
            # that the BOJ's new calendar has not been published yet.
            if (host == "www.boj.or.jp" and method == "get" and rate_check and not private
                    and response.status_code == 404 and kwargs.get("allow_redirects") is False
                    and not kwargs.get("params") and getattr(response, "history", None) == []
                    and getattr(response, "url", None) == url
                    and isinstance(getattr(response, "headers", None), (dict, http.structures.CaseInsensitiveDict))
                    and not any(not isinstance(k, str) or k.lower() in ("location", "retry-after", "content-range")
                                for k in response.headers)):
                index = re.fullmatch(r"https://www[.]boj[.]or[.]jp/en/mopo/mpmdeci/mpr_([0-9]{4})/index[.]htm", url)
                if index:
                    clean._boj_missing_index_year = index[1]
            if response.status_code < 400:
                raise http.RequestException("PROVIDER_REDIRECT_REFUSED")
            response = clean
        self.responses[identity] = response
        return response


transport = CollectorTransport()
