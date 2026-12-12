import importlib
import json
import os
import re
import sys
from datetime import datetime, timezone
from pathlib import Path


LIVE_FALLBACK_KEYS = frozenset({"FRED_API_KEY", "ESTAT_APP_ID"})

_INCOMPLETE = "One or more collection components are incomplete; see components."
_CURRENCIES = ("USD", "EUR", "GBP", "JPY", "CHF", "CAD", "AUD", "NZD")
_STATES = ("SUCCESS", "PARTIAL", "FAILED")
_POLICY_STATES = ("🟢 VERIFIED", "🟢 VERIFIED_UNCHANGED", "🟡 LAST VERIFIED",
                  "🔴 OFFICIAL SOURCE UNAVAILABLE", "🔴 UNVERIFIED CHANGE",
                  "🔴 MANUAL OVERRIDE", "UNAVAILABLE")
_ISSUES = ("MISSING_COLLECTION_SUMMARY", "COMPONENT_FAILED", "INVALID_ENTRY_PRICE",
           "PRICE_HISTORY_UNAVAILABLE", "ENTRY_PRICE_DATE_UNAVAILABLE", "INVALID_OUTCOME_DATA",
           "INVALID_SNAPSHOT", "LIVE_COLLECTION_DISABLED", "CURRENCY_SNAPSHOT_FAILED",
           "ENTRY_PRICE_UNAVAILABLE", "ENTRY_PRICE_STALE", "PAIR_SNAPSHOT_FAILED")
_DAILY_FIELDS = ("last_daily_attempt_slot_utc", "last_daily_attempt_at",
                 "last_daily_completed_slot_utc", "last_daily_completed_at",
                 "last_provider_attempt_at")
_OUTCOME = re.compile(r"SUCCESS|TIMEOUT|TLS_ERROR|CONNECTION_ERROR|NETWORK_ERROR|HTTP_[1-5][0-9]{2}")
# Only named public data sources, not arbitrary client-specific hostnames.
# This publication list grants no access rights and does not enable collection.
_PUBLIC_HOSTS = frozenset("""
    api.beta.ons.gov.uk api.bls.gov api.e-stat.go.jp api.statistiken.bundesbank.de
    api.stlouisfed.org apps.bea.gov dam-api.bfs.admin.ch data-api.ecb.europa.eu
    data.api.abs.gov.au ec.europa.eu home.treasury.gov opendata.swiss statistik.admin.ch
    tradingeconomics.com www.abs.gov.au www.bankofcanada.ca www.bankofengland.co.uk
    www.bea.gov www.bfs.admin.ch www.boj.or.jp www.cftc.gov www.dol.gov www.e-stat.go.jp
    www.ecb.europa.eu www.esri.cao.go.jp www.federalreserve.gov www.mof.go.jp
    www.ons.gov.uk www.rba.gov.au www.rbnz.govt.nz www.snb.ch www.stat.go.jp
    www.stats.govt.nz www150.statcan.gc.ca www.bls.gov fred.stlouisfed.org
    data.snb.ch www.cao.go.jp www.statcan.gc.ca www.digital.go.jp www.seco.admin.ch
    api-v4.fcsapi.com api.stockdata.org api.worldbank.org eodhd.com www.alphavantage.co
""".split())

# The pre-provider reservation runs with the standard library only.
_DATA_CODES = frozenset("""
    OK UNKNOWN OFFICIAL_OUTAGE_PAGE SOURCE_UNAVAILABLE KEY_MISSING UNSUPPORTED_CURRENCY
    NO_ELIGIBLE_OBSERVATION INVALID_JSON HTTP_ERROR SCHEMA_INVALID ESTAT_HTTP_INVALID
    ESTAT_RELEASE_UNAVAILABLE ESTAT_CALENDAR_UNAVAILABLE ABS_RELEASE_INDEX_UNAVAILABLE
    ESTAT_TIME_INVALID ESTAT_LATEST_VALUE_MISSING ESTAT_RELEASE_INVALID ESTAT_CALENDAR_INVALID
    ESTAT_RELEASE_CONFLICT ESTAT_API_RELEASE_LAG ESTAT_DUE_UNCONFIRMED ESTAT_INCOMPLETE_RESPONSE
    ESTAT_FAILURE ESTAT_TABLE_INVALID ESTAT_IDENTITY_INVALID ESTAT_UNIT_INVALID
    ESTAT_OBSERVATION_IDENTITY_INVALID ABS_DIMENSIONS_INVALID ABS_SERIES_COUNT_INVALID
    ABS_SERIES_KEY_INVALID ABS_SERIES_IDENTITY_INVALID ABS_UNIT_INVALID ABS_TIME_DIMENSION_INVALID
    CPI_PERIOD_INVALID CPI_VALUE_INVALID CPI_CONFLICT ABS_RELEASE_INDEX_INVALID
    ABS_API_RELEASE_LAG ABS_RELEASE_CONFLICT ABS_RELEASE_DUE_UNCONFIRMED
""".split())


def _read_document(path):
    """Distinguish first startup from a damaged reservation or budget ledger."""
    def unique(pairs):
        obj = dict(pairs)
        if len(obj) != len(pairs):
            raise ValueError("DUPLICATE_STATUS_FIELD")
        return obj

    try:
        if path.is_symlink():
            raise ValueError("INVALID_STATUS_FILE")
        data = json.loads(path.read_text(encoding="utf-8"), object_pairs_hook=unique)
        if not isinstance(data, dict):
            raise ValueError("INVALID_STATUS_FILE")
        return data
    except FileNotFoundError:
        return {}
    except (OSError, ValueError, RecursionError):
        raise ValueError("INVALID_STATUS_FILE") from None


def _time_field(value, *, day=False):
    # fromisoformat alone permits an arbitrary character as the date separator.
    pattern = r"[0-9]{4}-[0-9]{2}-[0-9]{2}"
    if not day:
        pattern += r"T[0-9]{2}:[0-9]{2}:[0-9]{2}(?:\.[0-9]{1,6})?(?:Z|\+00:00)"
    if type(value) is not str or not re.fullmatch(pattern, value):
        raise ValueError("INVALID_STATUS_TIME")
    try:
        datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        raise ValueError("INVALID_STATUS_TIME") from None
    return value


def _counts(row, fields):
    result = {}
    for field in fields:
        if field in row:
            if type(row[field]) is not int or row[field] < 0:
                raise ValueError("INVALID_STATUS_COUNT")
            result[field] = row[field]
    return result


def _public_provider(row):
    """Drop untrusted prose, but never silently discard quota or retry state."""
    if not isinstance(row, dict):
        raise ValueError("INVALID_PROVIDER_STATUS")
    clean = _counts(row, ("requests_this_run", "requests_observed_utc_day",
                          "requests_reserved_utc_day", "requests_uncertain_utc_day"))
    for field in ("limit", "remaining"):
        if field in row:
            clean[field] = None if row[field] is None else _counts(row, (field,))[field]
    for field in ("usage_complete", "prior_usage_uncertain"):
        if field in row:
            if type(row[field]) is not bool:
                raise ValueError("INVALID_PROVIDER_BUDGET")
            clean[field] = row[field]
    if "counted_day_utc" in row:
        clean["counted_day_utc"] = _time_field(row["counted_day_utc"], day=True)
    observed = clean.get("requests_observed_utc_day", 0)
    pending = clean.get("requests_uncertain_utc_day", 0)
    reserved = clean.get("requests_reserved_utc_day", observed)
    if (reserved != observed + pending or (reserved and "counted_day_utc" not in clean)
            or (row.get("status") == "REQUEST_RESERVED" and not pending)
            or ((pending or clean.get("prior_usage_uncertain")) and clean.get("usage_complete") is not False)
            or (clean.get("usage_complete") is False and not (pending or clean.get("prior_usage_uncertain")))):
        raise ValueError("INVALID_PROVIDER_BUDGET")
    for field in ("last_attempt_at", "last_checked_at", "last_failure_at", "reset_at",
                  "retry_after_at", "data_status_at"):
        if field in row:
            clean[field] = None if row[field] is None else _time_field(row[field])
    if "budget_evidence" in row:
        clean["budget_evidence"] = "unknown"
    if "status" in row:
        status = row["status"]
        allowed = ("NOT_CHECKED", "NOT_REQUESTED", "REQUEST_RESERVED", "SOURCE_UNAVAILABLE",
                   "PROVIDER_COOLDOWN", "RUN_SAFETY_LIMIT")
        clean["status"] = status if type(status) is str and (
            status in allowed or _OUTCOME.fullmatch(status)) else "UNKNOWN"
    if "outcomes_this_run" in row:
        outcomes = row["outcomes_this_run"]
        if not isinstance(outcomes, dict):
            raise ValueError("INVALID_PROVIDER_OUTCOMES")
        clean["outcomes_this_run"] = _counts(outcomes, (
            key for key in outcomes if type(key) is str and _OUTCOME.fullmatch(key)))
    if "provider_response_status" in row:
        code = row["provider_response_status"]
        clean["provider_response_status"] = code if type(code) is int and 0 <= code <= 9999 else None
    if "data_status" in row:
        code = row["data_status"]
        clean["data_status"] = code if type(code) is str and code in _DATA_CODES else "UNKNOWN"
    return clean


def _public_providers(providers):
    if not isinstance(providers, dict):
        raise ValueError("INVALID_PROVIDER_STATUS")
    clean = {}
    for host, row in providers.items():
        if host not in _PUBLIC_HOSTS:
            raise ValueError("INVALID_PROVIDER_HOST")
        clean[host] = _public_provider(row)
    return clean


def _check_ledger(previous, current):
    """The final reload must retain earlier reservations, even across a crash."""
    for host, old in previous.items():
        if host not in current:
            raise ValueError("MISSING_PROVIDER_LEDGER")
        new = current[host]
        if old.get("retry_after_at"):
            deadline = datetime.fromisoformat(old["retry_after_at"].replace("Z", "+00:00"))
            if deadline > datetime.now(timezone.utc) and (
                    not new.get("retry_after_at") or
                    datetime.fromisoformat(new["retry_after_at"].replace("Z", "+00:00")) < deadline):
                raise ValueError("LOST_PROVIDER_COOLDOWN")
        if old.get("prior_usage_uncertain") and not new.get("prior_usage_uncertain"):
            raise ValueError("LOST_PROVIDER_UNCERTAINTY")
        if "counted_day_utc" not in old:
            continue
        if new.get("counted_day_utc", "") < old["counted_day_utc"]:
            raise ValueError("LOST_PROVIDER_DAY")
        if new["counted_day_utc"] != old["counted_day_utc"]:
            if ((old.get("requests_uncertain_utc_day") or old.get("usage_complete") is False)
                    and not new.get("prior_usage_uncertain")):
                raise ValueError("LOST_PROVIDER_UNCERTAINTY")
            continue
        for field in ("requests_observed_utc_day", "requests_reserved_utc_day", "requests_uncertain_utc_day"):
            if new.get(field, 0) < old.get(field, 0):
                raise ValueError("LOST_PROVIDER_ATTEMPT")


def _public_issue(issue):
    if not isinstance(issue, dict):
        return {"reason": "COMPONENT_FAILED"}
    reason = issue.get("reason")
    clean = {"reason": reason if reason in _ISSUES else "COMPONENT_FAILED"}
    if issue.get("severity") in ("error", "warning", "info"):
        clean["severity"] = issue["severity"]
    if issue.get("horizon") in ("1", "3", "5", "10", "15", "20"):
        clean["horizon"] = issue["horizon"]
    item = issue.get("item")
    if type(item) is str and (item in _CURRENCIES or item == "collector" or
                              (len(item) == 7 and item[3] == "/" and item[:3] in _CURRENCIES
                               and item[4:] in _CURRENCIES)):
        clean["item"] = item
    return clean


def _component_state(row):
    status = row.get("collection_status", row.get("status"))
    return status if status in _STATES else "FAILED"


def _public_component(name, row):
    if not isinstance(row, dict):
        return {"status": "FAILED"}
    clean = {"status": _component_state(row)}
    if name == "policy_rates":
        states = row.get("currencies", {})
        clean["currencies"] = {key: status if status in _POLICY_STATES else "UNAVAILABLE"
                               for key, status in states.items() if key in _CURRENCIES}
    elif name == "live_core":
        clean.update(_counts(row, ("eligible_factors", "total_factors")))
        if "completed_at" in row:
            clean["completed_at"] = _time_field(row["completed_at"])
    else:
        clean.update(_counts(row, ("attempted", "written", "updated", "skipped", "errors")))
        if "issues" in row:
            clean["issues"] = [_public_issue(issue) for issue in row["issues"]]
        if name in ("snapshots", "outcomes"):
            for child in ("currencies", "pairs"):
                if child in row:
                    clean[child] = _public_component(child, row[child])
    return clean


def _public_error(value):
    return value if value in (None, _INCOMPLETE) else "COLLECTION_FAILED"


def _public_status(status):
    """Only reconstruct documented fields. Never serialize component payloads."""
    result = _counts(status, ("total_successful_runs", "total_partial_runs", "total_failed_runs"))
    if "last_run_timestamp" in status:
        result["last_run_timestamp"] = _time_field(status["last_run_timestamp"])
    if "last_run_status" in status:
        result["last_run_status"] = status["last_run_status"] if status["last_run_status"] in _STATES else "FAILED"
    if "last_run_error" in status:
        result["last_run_error"] = _public_error(status["last_run_error"])
    if status.get("mode") in ("live", "daily"):
        result["mode"] = status["mode"]
    if "history" in status:
        result["history"] = [{"timestamp": _time_field(row["timestamp"]),
                              "status": _component_state(row), "error": _public_error(row.get("error"))}
                             for row in status["history"][-50:]]
    if "components" in status:
        result["components"] = {name: _public_component(name, row)
                                for name, row in status["components"].items()
                                if name in ("policy_rates", "live_core", "snapshots", "outcomes")}
    if "providers" in status:
        result["providers"] = _public_providers(status["providers"])
    return result


def _public_markers(marker):
    return {key: None if value is None else _time_field(value)
            for key, value in marker.items() if key in _DAILY_FIELDS}


def validate_public_status_files():
    """Final no-write guard for the workflow's always-run publication step."""
    try:
        for name, project in (("data_collection_status.json", _public_status),
                              ("daily_collection_status.json", _public_markers)):
            doc = _read_document(Path(name))
            if project(doc) != doc:
                raise ValueError("UNSAFE_COLLECTION_STATUS")
    except (KeyError, ValueError, TypeError, AttributeError, RecursionError):
        raise ValueError("UNSAFE_COLLECTION_STATUS") from None


def _fallback_state(path, state):
    """Persist only operational fields, never subprocess output or credentials."""
    import tempfile
    descriptor, temporary = tempfile.mkstemp(prefix=".state-", dir=path.parent)
    try:
        with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
            json.dump(state, handle, allow_nan=False)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary, path)
    finally:
        if os.path.exists(temporary):
            os.unlink(temporary)


def _seed_fallback_status(source, destination):
    """Preserve budgets; caller holds the destination's collector write lock."""
    import re
    import live_data
    def read(path):
        try:
            value = json.loads(path.read_text())
        except FileNotFoundError:
            return {}
        except (OSError, ValueError):
            raise ValueError("INVALID_PROVIDER_STATUS") from None
        if not isinstance(value, dict) or not isinstance(value.get("providers", {}), dict):
            raise ValueError("INVALID_PROVIDER_STATUS")
        return value
    local, remote = read(destination), read(source)
    providers = local.get("providers")
    if providers is None:
        providers = {}
    incoming = remote.get("providers", {})
    for host, info in (incoming.items() if isinstance(incoming, dict) else []):
        if not isinstance(host, str) or not re.fullmatch(r"[a-z0-9.-]+", host):
            continue
        if not isinstance(info, dict):
            raise ValueError("INVALID_PROVIDER_STATUS")
        if info.get("retry_after_at") is not None and live_data.timestamp(info["retry_after_at"]) is None:
            raise ValueError("INVALID_PROVIDER_STATUS")
        deadline = live_data.timestamp(info.get("retry_after_at"))
        old = providers.get(host, {})
        if not isinstance(old, dict):
            raise ValueError("INVALID_PROVIDER_STATUS")
        if old.get("retry_after_at") is not None and live_data.timestamp(old["retry_after_at"]) is None:
            raise ValueError("INVALID_PROVIDER_STATUS")
        previous = live_data.timestamp(old.get("retry_after_at"))
        if deadline and (previous is None or deadline > previous):
            providers[host] = dict(old, retry_after_at=deadline.isoformat())
    local["providers"] = providers
    _fallback_state(destination, local)


def _seed_fallback_live(source, destination):
    """Use one observation batch while retaining later local budget marks."""
    import live_data
    incoming = live_data._load_file(source)
    if not incoming:
        return
    live_data.merge_bls_attempts(incoming, live_data.read_bls_attempts(destination))
    live_data.save(incoming, destination)


def maybe_start_live_fallback(keys=None):
    """Retired compatibility entry point; UI provider collection is disabled.

    Live views consume the commit-pinned public central collector batch via
    shared_snapshot. This function never reads keys, seeds budgets or launches
    subprocesses, including when invoked by older integrations.
    """
    return "disabled"


def load_status():
    defaults = {
        "last_run_timestamp": "N/A", "last_run_status": "N/A",
        "last_run_error": None, "total_successful_runs": 0,
        "total_partial_runs": 0, "total_failed_runs": 0, "history": []
    }
    data = _read_document(Path("data_collection_status.json"))
    if "providers" in data:
        data["providers"] = _public_providers(data["providers"])
    defaults.update(data)
    return defaults


def save_status(status):
    import tempfile
    try:
        status = _public_status(status)
        _check_ledger(load_status().get("providers", {}), status.get("providers", {}))
    except (KeyError, ValueError, TypeError, AttributeError, RecursionError):
        raise ValueError("INVALID_COLLECTION_STATUS") from None
    descriptor, temporary = tempfile.mkstemp(prefix=".collection-", dir=".")
    try:
        with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
            json.dump(status, handle, indent=2, ensure_ascii=False, allow_nan=False)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary, "data_collection_status.json")
    finally:
        if os.path.exists(temporary):
            os.unlink(temporary)


def import_collection_app():
    """Skip the existing UI/network guards during import, then enable capture."""
    import streamlit as st
    previous_mock_mode = getattr(st, "_mock_mode", False)
    st._mock_mode = True
    try:
        st.session_state["active_live_model_weights"] = None
        st.session_state["demo_mode_chk"] = False
        return importlib.import_module("app")
    finally:
        st._mock_mode = previous_mock_mode


def _policy_summary(rates):
    states = {currency: rate.get("verification_status", rate.get("status", "UNAVAILABLE"))
              for currency, rate in rates.items() if isinstance(rate, dict)}
    verified = sum(state in ("🟢 VERIFIED", "🟢 VERIFIED_UNCHANGED") for state in states.values())
    status = "SUCCESS" if len(states) == 8 and verified == 8 else ("PARTIAL" if verified else "FAILED")
    return {"status": status, "currencies": states}


def _run_component(call):
    try:
        result = call()
        if not isinstance(result, dict):
            return {"status": "FAILED", "issues": [{"reason": "MISSING_COLLECTION_SUMMARY"}]}
        return result
    except Exception:
        return {"status": "FAILED", "issues": [{"reason": "COMPONENT_FAILED"}]}


def collect(app):
    components = {}
    components["policy_rates"] = _run_component(lambda: _policy_summary(app.refresh_all_verified_policy_rates(fred_key=app.FRED_KEY)))
    components["eodhd"] = _run_component(app.prefetch_eodhd_production_data)
    components["snapshots"] = _run_component(app.save_all_g10_live_snapshots)
    components["outcomes"] = _run_component(app.update_open_outcomes)
    states = [component.get("collection_status", component.get("status", "FAILED")) for component in components.values()]
    overall = "SUCCESS" if all(state == "SUCCESS" for state in states) else ("FAILED" if all(state == "FAILED" for state in states) else "PARTIAL")
    return overall, components


def update_daily_markers(timestamp, components, live_only, path=Path("daily_collection_status.json"), finished_at=None,
                         reserve_provider_attempt=False):
    """Persist the pre-provider reservation and daily snapshot lifecycle."""
    if live_only and not reserve_provider_attempt:
        return
    existing = _public_markers(_read_document(path))
    marker = {field: existing.get(field) for field in _DAILY_FIELDS}
    _time_field(timestamp)
    if reserve_provider_attempt:
        marker["last_provider_attempt_at"] = timestamp
    if live_only:
        _fallback_state(path, marker)
        return
    started = datetime.fromisoformat(timestamp.replace("Z", "+00:00"))
    slot = started.replace(hour=22, minute=0, second=0, microsecond=0)
    if started < slot:
        from datetime import timedelta
        slot -= timedelta(days=1)
    slot_utc = slot.strftime("%Y-%m-%dT%H:%M:%S.000Z")
    marker["last_daily_attempt_slot_utc"] = slot_utc
    marker["last_daily_attempt_at"] = timestamp
    live_core_state = components.get("live_core", {}).get("collection_status",
                    components.get("live_core", {}).get("status"))
    if live_core_state in ("SUCCESS", "PARTIAL") and all(
           components.get(name, {}).get("collection_status",
                components.get(name, {}).get("status")) == "SUCCESS"
           for name in ("snapshots", "outcomes")):
        marker["last_daily_completed_slot_utc"] = slot_utc
        marker["last_daily_completed_at"] = _time_field(
            finished_at or datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"))
    _fallback_state(path, marker)


def collection_exit_code(overall, components, live_only):
    """Separate a completed partial dataset from a failed collection job."""
    if overall == "SUCCESS":
        return 0

    def state(name):
        component = components.get(name, {})
        return component.get("collection_status", component.get("status", "FAILED")) if isinstance(component, dict) else "FAILED"

    if state("live_core") not in ("SUCCESS", "PARTIAL"):
        return 1
    if live_only:
        return 0
    # A partial CORE/policy dataset is already blocked factor by factor in the
    # published cache. Missing snapshots or a crashed component are job errors.
    completed_daily = (state("policy_rates") in ("SUCCESS", "PARTIAL")
                       and state("snapshots") == "SUCCESS"
                       and state("outcomes") == "SUCCESS")
    return 0 if completed_daily else 1


def main():
    import fcntl
    import live_data
    from provider_transport import CollectorTransport, provider_day_counts
    os.environ["FX_COLLECTOR"] = "1"
    os.environ.pop("FX_READ_CORE_CACHE", None)
    live_only = "--live-only" in sys.argv
    with open(".data_collection.lock", "a", encoding="utf-8") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            print("Data collection already running; no duplicate collection started.")
            return 1
        timestamp = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        # Write the daily attempt before any provider request. The workflow's
        # always-run commit step can then retain it after a collector crash.
        update_daily_markers(timestamp, {}, live_only)
        prior = {}
        try:
            app = import_collection_app()
            if not isinstance(app.requests, CollectorTransport):
                raise RuntimeError("DURABLE_COLLECTOR_TRANSPORT_REQUIRED")
            try:
                # Never turn invalid operational metadata into a fresh quota.
                prior = load_status().get("providers", {})
            except ValueError:
                app.requests.persistence_failed = True
                raise
            app.requests.enable_durable_usage()
            components = {}
            components["policy_rates"] = _run_component(lambda: _policy_summary(app.refresh_all_verified_policy_rates(fred_key=app.FRED_KEY)))
            # EODHD's limited daily budget is handled by its persisted collector.
            # Do not spend it every 30 minutes on unlicensed event datasets.
            components["live_core"] = _run_component(lambda: live_data.collect(app))
            # COT is an optional positioning context, not a CORE component.
            # Its own artifact retains failures without affecting pair gates.
            cot_collector = getattr(app, "collect_live_cot_context", None)
            if callable(cot_collector):
                try:
                    cot_result = cot_collector()
                    cot_state = cot_result.get("status") if isinstance(cot_result, dict) else "ERROR"
                    print("COT context:", cot_state if cot_state in {"UPDATED", "COOLDOWN", "ERROR"} else "ERROR")
                except Exception:
                    print("COT context: ERROR")
            os.environ["FX_READ_CORE_CACHE"] = "1"
            if not live_only:
                components["snapshots"] = _run_component(app.save_all_g10_live_snapshots)
                components["outcomes"] = _run_component(app.update_open_outcomes)
            states = [_component_state(v) for v in components.values()]
            overall = "SUCCESS" if all(v == "SUCCESS" for v in states) else "FAILED" if all(v == "FAILED" for v in states) else "PARTIAL"
            error = None if overall == "SUCCESS" else _INCOMPLETE
        except Exception:
            overall, components, error = "FAILED", {}, "COLLECTION_FAILED"
        if ("app" in locals() and isinstance(app.requests, CollectorTransport)
                and app.requests.persistence_failed):
            # Do not replace an unreadable/failed operational ledger with the
            # loader's defaults and thereby grant a fresh provider budget.
            print("Data collection: FAILED (PROVIDER_ATTEMPT_PERSISTENCE_FAILED)")
            return 1
        # Request reservations/outcomes were already saved during I/O. Reload
        # them instead of adding this run's counters a second time or replacing
        # its confirmed cooldown with the status from before collection.
        try:
            status = load_status()
            _check_ledger(prior, status.get("providers", {}))
        except ValueError:
            print("Data collection: FAILED (INVALID_PROVIDER_STATUS)")
            return 1
        status.update({"last_run_timestamp": timestamp, "last_run_status": overall,
                       "last_run_error": error, "components": components})
        status["mode"] = "live" if live_only else "daily"
        # Preserve these across subsequent live-only runs. The attempt marker
        # prevents duplicate provider requests; completion remains distinct.
        update_daily_markers(timestamp, components, live_only)
        if "app" in locals() and isinstance(app.requests, CollectorTransport):
            old_providers = status.get("providers", {})
            day = datetime.now(timezone.utc).date().isoformat()
            providers = {}
            for host, old in old_providers.items():
                combined = dict(old, requests_this_run=0, outcomes_this_run={}, last_failure_at=None, status="NOT_REQUESTED")
                combined.update(app.requests.usage.get(host, {}))
                combined.update(provider_day_counts(combined, day))
                providers[host] = combined
            for host, usage in app.requests.usage.items():
                if host not in providers:
                    providers[host] = dict(usage, **provider_day_counts(usage, day))
            status["providers"] = providers
        counter = {"SUCCESS": "total_successful_runs", "PARTIAL": "total_partial_runs", "FAILED": "total_failed_runs"}[overall]
        status[counter] = status.get(counter, 0) + 1
        status["history"] = (status.get("history", []) + [{"timestamp": timestamp, "status": overall, "error": error}])[-50:]
        save_status(status)
        print("Data collection:", overall)
        for name, result in components.items():
            print(name + ":", _component_state(result))
        return collection_exit_code(overall, components, live_only)


if __name__ == "__main__":
    sys.exit(main())
