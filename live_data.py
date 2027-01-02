"""Public, normalized live observations. No credentials or raw responses on disk."""
import copy
import hashlib
import json
import math
import os
import re
import subprocess
import tempfile
from datetime import datetime, timedelta, timezone
from pathlib import Path
from contextvars import ContextVar

import requests as http
from source_contracts import held_factor_payload, publication_hold, us_cpi_annual_error, US_CPI_MISSING

MODEL = "CORE_V2_8_2026_09"
PATH = Path("live_core_data.json")
FACTORS = {"Geldpolitik": 35, "Inflation": 20, "Arbeitsmarkt": 20, "PMI": 20, "GDP": 5}
CURRENCIES = ("USD", "EUR", "GBP", "JPY", "CHF", "CAD", "AUD", "NZD")
_RENDER_INPUT = ContextVar("fx_live_detail_input", default=None)
_RENDER_DIRECTORY = ContextVar("fx_live_render_directory", default=None)
POLICY_RATE_DEFINITIONS = {
    "USD": {
        "instrument": "Federal Funds Target Range (Lower Bound)",
        "central_bank": "Federal Reserve"
    },
    "EUR": {
        "instrument": "ECB Deposit Facility Rate",
        "central_bank": "European Central Bank"
    },
    "GBP": {
        "instrument": "Bank of England Official Bank Rate",
        "central_bank": "Bank of England"
    },
    "CAD": {
        "instrument": "Target for the Overnight Rate",
        "central_bank": "Bank of Canada"
    },
    "CHF": {
        "instrument": "SNB Policy Rate",
        "central_bank": "Swiss National Bank"
    },
    "AUD": {
        "instrument": "Cash Rate Target",
        "central_bank": "Reserve Bank of Australia"
    },
    "NZD": {
        "instrument": "Official Cash Rate (OCR)",
        "central_bank": "Reserve Bank of New Zealand"
    },
    "JPY": {
        "instrument": "Short-Term Policy Interest Rate",
        "central_bank": "Bank of Japan"
    }
}

POLICY_VERIFICATION_MAX_AGE_DAYS = 7
POLICY_OFFICIAL_HOSTS = {
    "USD": {"api.stlouisfed.org", "fred.stlouisfed.org", "www.federalreserve.gov"},
    "EUR": {"data-api.ecb.europa.eu", "www.ecb.europa.eu"},
    "GBP": {"www.bankofengland.co.uk"},
    "JPY": {"www.boj.or.jp"},
    "CHF": {"data.snb.ch", "www.snb.ch"},
    "CAD": {"www.bankofcanada.ca"},
    "AUD": {"www.rba.gov.au"},
    "NZD": {"www.rbnz.govt.nz"},
}


STATCAN_PRODUCTS = {
    "Inflation": ("Consumer Price Index, monthly, not seasonally adjusted", "1810000401"),
    "Arbeitsmarkt": ("Labour force characteristics, monthly, seasonally adjusted and trend-cycle", "1410028701"),
    "GDP": ("Gross domestic product, expenditure-based, Canada, quarterly", "3610010401"),
}
OBS_FIELDS = {"yield_5y", "yield_10y", "yield_5y_id", "yield_10y_id", "curve_date", "value", "policy_rate", "yield_2y", "date", "source", "series_id", "frequency",
              "unit", "seasonal_adjustment", "reference_period", "published_at", "checked_at", "policy_verified_at",
              "next_due_at", "freshness", "m_last", "s_last", "m_ref", "s_ref", "m_src", "s_src"}
OBS_FIELDS.update({"comparison_period_status", "provider_status", "release_date_known", "reference_start", "reference_end", "period_label", "is_estimate", "source_url", "next_due_precision", "needs_hourly_check", "transformation", "publication_basis", "geography", "release_stage", "license", "redistribution_status", "source_title", "bls_release_period", "bls_release_url", "bls_embargo_ends_at", "bls_proof_source", "bls_first_observed_at", "bls_api_raw_value", "bls_fred_raw_value"})


_CURRENT = object()


def now_utc():
    return datetime.now(timezone.utc)


def timestamp(value):
    try:
        parsed = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
        return parsed.astimezone(timezone.utc) if parsed.tzinfo else None
    except (TypeError, ValueError, OverflowError):
        return None


def _check_instant(value):
    """Validate a supplied clock before using it for expiry or publication."""
    from datetime import datetime as instant
    if not isinstance(value, instant) or value.tzinfo is None:
        return None
    try:
        offset = value.utcoffset()
        if offset is None or abs(offset) > timedelta(hours=14) or offset % timedelta(minutes=1):
            return None
        utc = value.astimezone(timezone.utc)
        # Nonexistent wall times in a spring-forward gap do not round-trip.
        if utc.astimezone(value.tzinfo).replace(tzinfo=None) != value.replace(tzinfo=None):
            return None
        return utc
    except (TypeError, ValueError, OverflowError):
        return None


def checked_coverage(details):
    """Return a measured CORE weight, keeping unknown quality distinct from true zero."""
    from numbers import Real

    if not isinstance(details, dict):
        return None
    coverage = details.get("_completeness")
    if not isinstance(coverage, Real) or number(coverage) is None:
        return None
    missing = []
    actual = 0
    for factor, weight in FACTORS.items():
        # Older diagnostics omit null fields but must still list every missing factor.
        value = details.get(factor)
        if value is None:
            missing.append(factor)
        elif not isinstance(value, Real) or number(value) is None:
            return None
        else:
            actual += weight
    declared = details.get("_missing", [])
    if (coverage != actual or not isinstance(declared, list) or len(declared) != len(missing)
            or any(factor not in declared for factor in missing)):
        return None
    return actual


def _us_cpi_field(currency, factor, obs):
    return factor == "Inflation" and (currency == "USD" or (
        currency is None and isinstance(obs, dict)
        and (obs.get("series_id") == "CPIAUCNS" or obs.get("source") == "FRED / BLS")))


_JP_GDP_GAP = "Japanisches BIP oder ESRI-Veröffentlichung nicht bestätigt"


def _macro_gap(batch, currency, factor, now):
    """Fixed explanations only. A stale FRED month alone does not establish a missing base."""
    if (currency, factor) not in (("USD", "Inflation"), ("JPY", "GDP")):
        return None
    try:
        record = batch["currencies"][currency][factor]
        start = _strict_stamp(batch.get("last_attempt_at"))
        end = _strict_stamp(batch.get("completed_at"))
        if (start is None or end is None or not start <= end <= now
                or _strict_stamp(record.get("last_attempt_at")) != start
                or record.get("validation") != "UNVERIFIED" or record.get("score") is not None
                or record.get("last_error")):
            return None
        obs = record["observation"]
        if currency == "JPY":
            if obs.get("value") is None and obs.get("date") is None and obs.get("source") == "Cabinet Office ESRI":
                from official_macro import _JP_GDP_ERRORS
                if record.get("reason") == "Amtlicher Datenvertrag oder Veröffentlichungsstand nicht bestätigt":
                    return _JP_GDP_GAP
                return next((label for label in _JP_GDP_ERRORS if record.get("reason") == label), None)
            return None
        from official_bls import PINNED_DUES
        state = batch["bls_release_states"]["Inflation"]
        pins = PINNED_DUES["Inflation"]
        a, b = (_strict_stamp(pins[p]) for p in ("2026-10", "2026-11"))
        if (record.get("reason") == "FRED-Periode entspricht nicht der neuesten amtlichen BLS-Ausgabe"
                and obs.get("source") == "FRED / BLS" and obs.get("series_id") == "CPIAUCNS"
                and obs.get("date") == "2026-09-01" and obs.get("reference_period") == "2026-09"
                and obs.get("bls_release_period") in (None, "2026-09")
                and state.get("period") == "2026-10" and a <= start <= end < b
                and _strict_stamp(state.get("embargo_ends_at")) == a
                and _strict_stamp(state.get("next_due_at")) == b):
            return US_CPI_MISSING
    except (AttributeError, KeyError, TypeError, ValueError, OverflowError):
        return None
    return None


_AUD_CPI_REVERT = "Australien · Ältere Inflationsausgabe als bereits bestätigt"


def number(value):
    if isinstance(value, bool):
        return None
    try:
        val = float(value)
        return val if math.isfinite(val) else None
    except (TypeError, ValueError, OverflowError):
        return None


class StatCanCpiTableLocked(http.exceptions.RequestException):
    """WDS temporarily locked the CPI table before returning any observations."""


def temporary_source_outage(error):
    """Only confirmed temporary transport failures permit bounded cache reuse."""
    if isinstance(error, StatCanCpiTableLocked):
        return True
    if isinstance(error, http.exceptions.JSONDecodeError):
        return False
    if isinstance(error, http.exceptions.HTTPError):
        status = getattr(getattr(error, "response", None), "status_code", None)
        return type(status) is int and (status in (408, 425, 429) or 500 <= status < 600)
    if isinstance(error, http.exceptions.SSLError):
        return False
    if isinstance(error, (http.exceptions.Timeout, http.exceptions.ConnectionError,
                          http.exceptions.ChunkedEncodingError)):
        return True
    return (isinstance(error, http.exceptions.RequestException)
            and error.args == ("STATCAN_OFFICIAL_OUTAGE",))


def current_freshness(record, now, factor):
    """Age the displayed badge without treating time passing as a new check."""
    if not isinstance(record, dict) or record.get("freshness") not in ("FRESH", "AGING"):
        return "UNAVAILABLE"
    observation = record.get("observation")
    if not isinstance(observation, dict):
        return "UNAVAILABLE"
    try:
        reference = datetime.strptime(observation.get("date"), "%Y-%m-%d").date()
    except (TypeError, ValueError):
        return "UNAVAILABLE"
    quarterly = observation.get("frequency") == "quarterly"
    if factor in ("Inflation", "Arbeitsmarkt", "PMI") and not quarterly:
        import calendar
        reference = reference.replace(day=calendar.monthrange(reference.year, reference.month)[1])
    if factor == "Geldpolitik":
        fresh_days, max_days = 5, 15
    elif factor == "GDP" or (factor == "Arbeitsmarkt" and quarterly):
        fresh_days, max_days = 120, 180
    elif factor == "Inflation" and quarterly:
        fresh_days, max_days = 90, 180
    else:
        fresh_days, max_days = 45, 90
    age = (now.date() - reference).days
    if age < 0:
        return "UNAVAILABLE"
    # The PMI cache expires at the beginning of day 90 after month end.
    if age > max_days or (factor == "PMI" and age == max_days):
        return "STALE"
    return "AGING" if age > fresh_days or record["freshness"] == "AGING" else "FRESH"


def runtime_directory():
    """Instance-local cache location; computing the path creates no files."""
    identity = hashlib.sha256(str(Path.cwd().resolve()).encode()).hexdigest()[:16]
    return Path(tempfile.gettempdir()) / ("fx-dashboard-live-" + identity)


def _load_file(path):
    try:
        data = json.loads(Path(path).read_text())
        if not isinstance(data, dict) or data.get("model_version") != MODEL:
            return {}
        # Operational HICP replacement checkpoints are not completed data.
        if any(key in data for key in ("hicp_reservation", "hicp_discovery", "hicp_initializing")):
            raise RuntimeError("NEW_RELEASE_STATE_REQUIRES_UPDATED_COLLECTOR")
        # Local caches bypass shared bundle validation. Strip blocked values
        # and untrusted text without discarding other, independent factors.
        currencies = data.get("currencies", {})
        for currency, records in currencies.items() if isinstance(currencies, dict) else ():
            if not isinstance(records, dict):
                continue
            for factor, row in records.items():
                if held_factor_payload(currency, factor, row):
                    attempted = timestamp(row.get("last_attempt_at"))
                    records[factor] = _blocked_record(factor, publication_hold(currency, factor),
                                                      attempted.isoformat() if attempted else None)
        return data
    except (OSError, ValueError):
        return {}


def selected_live_directory():
    """Choose one completed dataset, never blend observations from two runs."""
    directory = Path.cwd()
    if os.environ.get("FX_COLLECTOR") == "1":
        return directory
    pinned = _RENDER_DIRECTORY.get()
    if pinned is not None:
        return pinned
    from shared_snapshot import current_shared_directory, bundled_snapshot_directory
    root = runtime_directory()
    shared = current_shared_directory(root)
    bundled = bundled_snapshot_directory(directory, root)
    directory = root / "unavailable-snapshot"
    now = _check_instant(now_utc())
    if now is None:
        return directory
    latest = None
    for candidate in (bundled, shared):
        if candidate is None:
            continue
        completed = _strict_stamp(_load_file(candidate / PATH).get("completed_at"))
        if completed is not None and completed <= now and (latest is None or completed > latest):
            directory, latest = candidate, completed
    return directory


def clear_render_directory():
    """A new Streamlit render may select a newly published generation."""
    _RENDER_DIRECTORY.set(None)
    _RENDER_INPUT.set(None)


def pin_render_directory():
    """All CORE, policy and operator reads in this render use one directory."""
    clear_render_directory()
    directory = selected_live_directory()
    _RENDER_DIRECTORY.set(directory)
    return directory


def load(path=PATH):
    path = Path(path)
    if path == PATH and os.environ.get("FX_COLLECTOR") != "1":
        directory = selected_live_directory()
        return _validated_view(_load_file(directory / PATH), directory)
    return _load_file(path)


def _strict_stamp(value):
    """Allow explicit ISO instants only. fromisoformat normalizes invalid offsets."""
    # The project requires an explicit known offset. Reject the unknown
    # local offset before datetime normalizes it to +00:00.
    if not isinstance(value, str) or value.endswith("-00:00") or not re.fullmatch(
            r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}(?::[0-9]{2}(?:[.][0-9]{1,6})?)?"
            r"(?:Z|[+-](?:(?:0[0-9]|1[0-3]):[0-5][0-9]|14:00))", value):
        return None
    if "." in value:
        value = re.sub(r"[.]([0-9]+)", lambda m: "." + m[1].ljust(6, "0"), value)
    return timestamp(value)


def _source_check_required(currency, factor):
    """Direct macro parsers stamp each reading. Other feeds use the factor clock."""
    return currency in CURRENCIES and (
        factor == "GDP"
        or (factor == "Arbeitsmarkt" and currency != "USD")
        or (factor == "Inflation" and currency in ("EUR", "CHF", "JPY", "AUD"))
    )


def _observation_known_by(observation, completed, currency=None, factor=None):
    """A missing source clock is allowed only for feeds without their own timestamp."""
    if not isinstance(observation, dict) or completed is None:
        return False
    if observation.get("checked_at") is None:
        return not _source_check_required(currency, factor)
    stamp = _strict_stamp(observation["checked_at"])
    return stamp is not None and stamp <= completed


def _source_check_matches(record, completed, currency, factor):
    observation = record.get("observation", {})
    if not _observation_known_by(observation, completed, currency, factor):
        return False
    if not _source_check_required(currency, factor):
        return True
    # A cached success may predate this run. Compare with its original
    # factor check, never the retry time or the time the page was opened.
    checked = _strict_stamp(record.get("checked_at"))
    return checked is not None and checked <= _strict_stamp(observation["checked_at"])


def _confirmed_check(record, now, batch=None, currency=None, factor=None):
    instant = _strict_stamp(record.get("checked_at"))
    if instant is None or instant > now:
        return None
    if isinstance(batch, dict) and "completed_at" in batch:
        end = _strict_stamp(batch["completed_at"])
        if (end is None or not instant <= end <= now
                or not _source_check_matches(record, end, currency, factor)):
            return None
    return instant


def _abs_window_matches(record, batch):
    """The collector stamps the factor first and the ABS observation during I/O."""
    observation = record.get("observation")
    if not isinstance(observation, dict) or not isinstance(batch, dict):
        return False
    start = _strict_stamp(batch.get("last_attempt_at"))
    end = _strict_stamp(batch.get("completed_at"))
    checked = _strict_stamp(record.get("checked_at"))
    attempted = _strict_stamp(record.get("last_attempt_at"))
    received = _strict_stamp(observation.get("checked_at"))
    if (None in (start, end, checked, attempted, received)
            or not checked <= received <= end or attempted != start or start > end):
        return False
    for field in ("published_at", "next_due_at"):
        outer, inner = record.get(field), observation.get(field)
        if outer is None and inner is None:
            continue
        if _strict_stamp(outer) is None or _strict_stamp(outer) != _strict_stamp(inner):
            return False
    published = _strict_stamp(observation.get("published_at"))
    if published is not None and published > received:
        return False
    if record.get("last_error") == "SOURCE_UNAVAILABLE":
        return received < start
    return record.get("last_error") is None and checked == start


def _abs_reuse_matches(previous, current):
    """Only attempt metadata may change when carrying an old check across an outage."""
    if not isinstance(previous, dict) or previous.get("validation") != "VALID":
        return False
    ignored = {"last_error", "last_attempt_at"}
    return all(current.get(k) == previous.get(k) for k in (set(previous) | set(current)) - ignored)


def _macro_validation_error(currency, factor, record, completed):
    """Recheck the original instrument and fixed score at the batch cut-off."""
    from pair_comparison import observation_reading
    if currency == "CHF" and factor == "Inflation" and not _swiss_hicp_contract(record):
        return "Schweizer HVPI oder Veröffentlichung nicht bestätigt"
    if (currency, factor) == ("USD", "Inflation"):
        error = us_cpi_annual_error(record.get("observation"))
        if error:
            return error
    reading = observation_reading(currency, factor, record.get("observation"), completed)
    if reading is None:
        return "Makroreihe, Quelle oder Bezugszeitraum nicht bestätigt"
    value = float(reading.value)
    if factor == "Inflation":
        expected = (value - 2.) * 50.
    elif factor == "Arbeitsmarkt":
        expected = (5. - value) / 3. * 100.
    else:
        expected = (value - 1.5) / 1.5 * 100.
    if not _score_matches(record, expected):
        return "CORE-Score passt nicht zur Makroreihe"
    return None


def _validated_view(data, directory):
    """Apply instrument and score checks to the selected batch, leaving the collector cache untouched."""
    batch = _bound_policy_deadlines(data, directory)
    completed = timestamp(batch.get("completed_at"))
    currencies = batch.get("currencies")
    if completed and isinstance(currencies, dict):
        for currency, records in currencies.items():
            if not isinstance(records, dict):
                continue
            for factor in ("Inflation", "Arbeitsmarkt", "GDP"):
                record = records.get(factor)
                if not isinstance(record, dict) or record.get("validation") != "VALID":
                    continue
                if currency == "AUD" and factor in ("GDP", "Arbeitsmarkt") and not _abs_window_matches(record, batch):
                    record.update(validation="UNVERIFIED", reason="ABS-Prüfzeiten passen nicht zum Datenlauf")
                    continue
                if not _source_check_matches(record, completed, currency, factor):
                    record.update(validation="UNVERIFIED", reason="Prüfzeit der Datenquelle fehlt oder ist ungültig")
                    continue
                error = _macro_validation_error(currency, factor, record, completed)
                if error:
                    record.update(validation="UNVERIFIED", reason=error)
    if "_treasury_not_found" in batch:
        batch = dict(batch)
        batch.pop("_treasury_not_found")
    if _treasury_not_found(batch, directory):
        # A view-only hint. Keep the original record and conflict locks intact.
        batch = dict(batch, _treasury_not_found=True)
    return _explain_bea_denial(batch, directory)


_TREASURY_UNVERIFIED = "Amtliche Treasury-Renditereihe widersprüchlich oder ungeprüft"
_TREASURY_NOT_FOUND = "US-Treasury hat die angeforderten Daten nicht gefunden (Status 404). Die Zweijahresrendite bleibt ungeprüft."


def _treasury_not_found(data, directory):
    """Distinguish one HTTP 404 from a quote conflict in the same completed run."""
    try:
        row = data["currencies"]["USD"]["Geldpolitik"]
        obs = row["observation"]
        if (row["validation"] != "UNVERIFIED" or row["reason"] != _TREASURY_UNVERIFIED
                or row["score"] is not None or row.get("last_error")
                or row["last_attempt_at"] != data["last_attempt_at"]
                or obs["source"] != "US Treasury: SOURCE_CONFLICT"
                or any(obs.get(k) is not None for k in ("date", "yield_2y", "series_id", "source_url"))):
            return False
        from shared_snapshot import _decode
        status = _decode((Path(directory) / "data_collection_status.json").read_bytes())
        core = status["components"]["live_core"]
        if any(core[k] != data[k] for k in ("completed_at", "status", "eligible_factors")):
            return False
        host = status["providers"]["home.treasury.gov"]
        outcomes = host["outcomes_this_run"]
        return (host["status"] == "HTTP_404" and type(host["requests_this_run"]) is int
                and host["requests_this_run"] == 1 and outcomes == {"HTTP_404": 1}
                and type(outcomes["HTTP_404"]) is int
                and timestamp(data["last_attempt_at"]) <= timestamp(host["last_attempt_at"])
                <= timestamp(host["last_checked_at"]) <= timestamp(data["completed_at"]))
    except (OSError, KeyError, TypeError, AttributeError, ValueError, RecursionError, OverflowError):
        return False


def _explain_bea_denial(data, directory):
    """Distinguish a refused public page from a failed GDP series check.

    Older batches collapsed both into UNVERIFIED. Project one fixed message
    only for a matching run and a single explicit refusal. Never retry,
    import a past GDP value or expose arbitrary provider messages.
    """
    try:
        gdp = data["currencies"]["USD"]["GDP"]
        if (gdp.get("score") is not None or gdp.get("validation") != "UNVERIFIED"
                or gdp["observation"].get("source") != "BEA"
                or gdp.get("reason") != "Amtlicher Datenvertrag oder Veröffentlichungsstand nicht bestätigt"):
            return data
        from shared_snapshot import _decode
        status = _decode((Path(directory) / "data_collection_status.json").read_bytes())
        core = status["components"]["live_core"]
        if (any(core[k] != data[k] for k in ("completed_at", "status", "eligible_factors"))
                or gdp["last_attempt_at"] != data["last_attempt_at"]):
            return data
        page = status["providers"]["www.bea.gov"]
        workbook = status["providers"]["apps.bea.gov"]
        if (page["status"] == "HTTP_403" and type(page["requests_this_run"]) is int
                and page["requests_this_run"] == 1 and page["outcomes_this_run"] == {"HTTP_403": 1}
                and workbook["requests_this_run"] == 0 and workbook["status"] == "NOT_REQUESTED"
                and timestamp(gdp["last_attempt_at"]) <= timestamp(page["last_checked_at"])
                <= timestamp(data["completed_at"])):
            gdp["reason"] = "BEA hat den Abruf abgelehnt (Status 403). Das US-BIP bleibt bis zur erfolgreichen Prüfung gesperrt."
    except (OSError, KeyError, TypeError, AttributeError, ValueError, RecursionError, OverflowError):
        pass
    return data


_CH_TIMEOUT = "Zeitüberschreitung beim Abruf des BFS-Katalogs auf opendata.swiss"
_HOURLY_EXPIRED = "Aktualität seit über einer Stunde unbestätigt"
_CH_TIMEOUT_EXPIRED = _HOURLY_EXPIRED + " · " + _CH_TIMEOUT


_CH_UNCONFIRMED = "Amtlicher Datenvertrag oder Veröffentlichungsstand nicht bestätigt"
_CH_CATALOG_REDIRECT = "BFS-Katalog auf opendata.swiss hat weitergeleitet. Die Quartalsdatei ist nicht bestätigt."


def _ch_labour_redirect(data, directory):
    """Match the single catalog request. Never read a redirect target or qualify a value."""
    try:
        row = data["currencies"]["CHF"]["Arbeitsmarkt"]
        obs = row["observation"]
        if (row.get("validation") != "UNVERIFIED" or row.get("reason") != _CH_UNCONFIRMED
                or row.get("last_error") or row.get("checked_at") is not None
                or row.get("score") is not None or obs.get("value") is not None
                or obs.get("source") != "UNAVAILABLE" or obs.get("frequency") != "quarterly"
                or obs.get("freshness") != "UNAVAILABLE" or row["last_attempt_at"] != data["last_attempt_at"]):
            return False
        from shared_snapshot import _decode
        status = _decode((Path(directory) / "data_collection_status.json").read_bytes())
        core = status["components"]["live_core"]
        provider = status["providers"]["opendata.swiss"]
        code = provider["status"]
        return (all(type(core[k]) is type(data[k]) and core[k] == data[k]
                    for k in ("completed_at", "status", "eligible_factors"))
                and code in ("HTTP_301", "HTTP_302", "HTTP_303", "HTTP_307", "HTTP_308")
                and type(provider["requests_this_run"]) is int and provider["requests_this_run"] == 1
                and provider["outcomes_this_run"] == {code: 1} and type(provider["outcomes_this_run"][code]) is int
                and _strict_stamp(data["last_attempt_at"]) <= _strict_stamp(provider["last_attempt_at"])
                <= _strict_stamp(provider["last_checked_at"]) <= _strict_stamp(provider["last_failure_at"])
                <= _strict_stamp(data["completed_at"]))
    except (OSError, KeyError, TypeError, AttributeError, ValueError, OverflowError, RecursionError):
        return False


def _ch_labour_timeout(data, directory):
    """Explain one failed catalogue lookup without requalifying the saved ILO rate."""
    try:
        row = data["currencies"]["CHF"]["Arbeitsmarkt"]
        obs = row["observation"]
        if (row.get("last_error") != "SOURCE_UNAVAILABLE" or row.get("validation") != "VALID"
                or obs.get("series_id") != "BFS:ts-x-03.03.01.03b:P:SA:Q"
                or obs.get("source") != "BFS (Swiss Labour Force Survey, ILO)"
                or row["last_attempt_at"] != data["last_attempt_at"]):
            return False
        from shared_snapshot import _decode
        status = _decode((Path(directory) / "data_collection_status.json").read_bytes())
        core = status["components"]["live_core"]
        provider = status["providers"]["opendata.swiss"]
        return (all(core[k] == data[k] for k in ("completed_at", "status", "eligible_factors"))
                and provider["status"] == "NETWORK_ERROR"
                and type(provider["requests_this_run"]) is int and provider["requests_this_run"] == 1
                and provider["outcomes_this_run"] == {"TIMEOUT": 1}
                and type(provider["outcomes_this_run"]["TIMEOUT"]) is int
                and timestamp(row["checked_at"]) < timestamp(row["last_attempt_at"])
                <= timestamp(provider["last_attempt_at"]) <= timestamp(provider["last_failure_at"])
                <= timestamp(data["completed_at"]))
    except (OSError, KeyError, TypeError, AttributeError, ValueError, RecursionError, OverflowError):
        return False


def _policy_evidence_matches(currency, policy, verified, completed):
    """Check the two stored primary records before a policy rate can enter the pinned view."""
    from urllib.parse import urlsplit
    from zoneinfo import ZoneInfo
    try:
        instrument = POLICY_RATE_DEFINITIONS[currency]["instrument"]
        rate = number(policy.get("rate"))
        proofs = policy.get("verification_evidence")
        if (policy.get("currency") != currency or policy.get("instrument") != instrument
                or rate is None or not -10 <= rate <= 30
                or not isinstance(proofs, list) or len(proofs) != 2
                or verified is None or _strict_stamp(policy.get("verified_at")) != verified
                or (policy.get("verification_timestamp") is not None
                    and _strict_stamp(policy["verification_timestamp"]) != verified)):
            return False
        for key in ("last_verified_at", "last_attempt_at"):
            if policy.get(key) is not None:
                stamp = _strict_stamp(policy[key])
                if stamp is None or stamp > completed:
                    return False
        if verified > completed:
            return False
        today = completed.astimezone(ZoneInfo("Asia/Tokyo")).date() if currency == "JPY" else completed.date()
        for field in ("rate_effective_date", "last_policy_decision_date"):
            day = datetime.strptime(policy[field], "%Y-%m-%d").date()
            if day.isoformat() != policy[field] or day > today:
                return False
        links = set()
        for proof in proofs:
            url = proof["source_url"]
            parsed = urlsplit(url)
            retrieved = _strict_stamp(proof["retrieved_at"])
            if (parsed.scheme != "https" or parsed.hostname not in POLICY_OFFICIAL_HOSTS[currency]
                    or parsed.username is not None or parsed.password is not None or parsed.port not in (443, None)
                    or parsed.fragment or not parsed.path or url != url.strip()
                    or proof["currency"] != currency or proof["instrument"] != instrument
                    or number(proof["rate"]) is None or abs(number(proof["rate"]) - rate) > 1e-8
                    or ("valid_until" in proof and _strict_stamp(proof["valid_until"]) is None)
                    or retrieved is None or retrieved > completed
                    or completed - retrieved > timedelta(days=POLICY_VERIFICATION_MAX_AGE_DAYS)):
                return False
            links.add((parsed.hostname, parsed.path, parsed.query))
        return len(links) == 2
    except (AttributeError, TypeError, KeyError, ValueError, OverflowError):
        return False


_YIELD_GAPS = {
    "GBP": "Auswahl und Wechsel der zweijährigen Referenzanleihe ungeklärt",
    "CHF": "Die SNB-Spotkurve belegt keine zweijährige Schlussrendite",
    "AUD": "Die RBA veröffentlicht den interpolierten Zweijahrespunkt in F2 wöchentlich. Eine täglich bestätigte Referenzanleihe fehlt",
    "NZD": "Automatisierter Abruf und Originalreihe der Zweijahresrendite nicht bestätigt",
}
_RBNZ_HOLD = "RBNZ: Freigabe für automatisierten Zugriff fehlt; 2J-Rendite ebenfalls ungeprüft"
_YIELD_REASONS = (
    "Keine aktuell geprüfte 2J-Rendite mit passender Definition verfügbar",
    _RBNZ_HOLD,
    "Aktuelle Leitzinsprüfung fehlt", "Daten fehlen", "Ungültige Leitzins-Ablaufgrenze",
    "Leitzins-Belege ungültig oder angekündigter Zinswechsel fällig",
    "Leitzins-Aktualitätsbeleg fehlt oder ist widersprüchlich",
    "Tägliche 2J-Rendite und Quellenangaben nicht bestätigt",
    "Geldpolitik-Score passt nicht zu Leitzins und 2J-Rendite",
    "2J-Rendite älter als der letzte bestätigte Handelstag oder ungeprüft",
    _TREASURY_UNVERIFIED,
    "Treasury-Quelle vorübergehend nicht erreichbar",
    "Rendite-Metadatenquelle vorübergehend nicht erreichbar",
    "Rendite-Rohdaten oder Metadaten nicht bestätigt",
    "Amtliche Treasury-Ausgaben widersprechen sich für denselben Tag",
    "Zweijahresrendite nicht bestätigt. Weitere Laufzeiten widersprüchlich.",
    "Daten fehlen oder Berechnung nicht bestätigt",
    "Neu beobachteter Wert oder Referenzperiode ungeprüft",
    "Referenzperiode nicht eindeutig", "Zukünftige Referenzperiode",
)
_YIELD_FIELDS = frozenset((
    "source", "series_id", "source_url", "date", "reference_period", "frequency", "unit",
    "yield_2y", "yield_5y", "yield_10y", "yield_5y_id", "yield_10y_id", "curve_date",
    "policy_rate", "policy_verified_at", "checked_at", "published_at", "release_date_known",
    "next_due_at", "needs_hourly_check",
))


def _yield_times(currency, observation, completed):
    """Optional timestamps must already have been known at the batch cut-off."""
    for key in ("checked_at", "published_at", "policy_verified_at"):
        if observation.get(key) is not None:
            stamp = _strict_stamp(observation[key])
            if stamp is None or completed is None or stamp > completed:
                return False
    if observation.get("release_date_known") is not None:
        # Reuse the pair view's exact publisher-local day and source checks.
        from pair_comparison import observation_reading
        if completed is None or observation_reading(currency, "Geldpolitik", observation, completed) is None:
            return False
    return True


def _yield_metadata(currency, record, completed):
    """A yield row has no vendor title, arbitrary status label or free-form note."""
    obs = record.get("observation")
    if (not isinstance(obs, dict) or any(k not in _YIELD_FIELDS and v is not None for k, v in obs.items())
            or (record.get("reason") is not None and record["reason"] not in _YIELD_REASONS)
            or record.get("last_error") not in (None, "SOURCE_UNAVAILABLE", "POLICY_RECHECK_FAILED")
            or record.get("factor") not in (None, "Geldpolitik")
            or record.get("freshness") not in (None, "FRESH", "AGING", "UNAVAILABLE")
            or (obs.get("needs_hourly_check") is not None and type(obs["needs_hourly_check"]) is not bool)
            or any(obs.get(k) is not None and type(obs[k]) not in (float, int)
                   for k in ("policy_rate", "yield_2y"))
            or any(item.get(key) is not None and _strict_stamp(item[key]) is None for item, key in
                   ((record, "expires_at"), (record, "next_due_at"), (obs, "next_due_at")))
            or not _yield_times(currency, obs, completed)):
        return False
    if record.get("validation") == "VALID":
        return _supported_2y(currency, obs)
    # Older, blocked rows can omit the unit or URL. Allow the original
    # labels for diagnostics without qualifying these records as readings.
    source, series = _YIELD_SERIES.get(currency, (None, None))
    if obs.get("source") in (None, "") or (currency == "USD" and obs["source"] in (
            "US Treasury: SOURCE_CONFLICT", "US Treasury: SOURCE_UNAVAILABLE", "US Treasury: NO_CURRENT_YIELD")):
        if any(obs.get(k) is not None for k in ("source_url", "series_id", "date", "yield_2y")):
            return False
    elif not (obs["source"] == source or currency == "USD" and obs["source"] == source + " (TextView)"):
        return False
    return (obs.get("series_id") in (None, series) and obs.get("frequency") in (None, "daily")
            and obs.get("unit") in (None, "percent per annum")
            and obs.get("reference_period") in (None, obs.get("date"))
            and (obs.get("date") is None or _yield_frontier(currency, obs["date"], completed) is not None))


def _yield_for_display(currency, observation, valid):
    """Retain only verified provenance if a dated instrument has expired."""
    if not isinstance(observation, dict) or not _supported_2y(currency, observation):
        return {}
    fields = _YIELD_FIELDS if valid else ("source", "source_url", "date", "series_id", "frequency", "unit")
    return {k: observation[k] for k in fields if k in observation}


def _supported_2y(currency, observation):
    """Require the chart's precision for any live reading, never for a historical veto."""
    return (_bond_rate(currency, observation.get("yield_2y"))
            and _verified_2y(currency, observation))


def _verified_2y(currency, observation):
    """Match only the live collector's nominal two-year contracts and daily periods."""
    from official_yields import (JAPAN_MOF_CURRENT_URL, TREASURY_TEXTVIEW_URL,
                                 TREASURY_XML_URL, TREASURY_SOURCE, possible_yield_day)

    if (observation.get("frequency") != "daily" or observation.get("unit") != "percent per annum"
            or observation.get("reference_period") not in (None, observation.get("date"))):
        return False
    # Reapply the source parsers' limits when a daily observation is read
    # from storage. A clipped score cannot establish the validity of a rate.
    value = observation.get("yield_2y")
    minimum = 0 if currency == "USD" else -5
    if type(value) not in (int, float) or not minimum <= value <= 30:
        return False
    try:
        day = datetime.strptime(observation["date"], "%Y-%m-%d").date()
    except (KeyError, TypeError, ValueError):
        return False
    if day.isoformat() != observation["date"] or not possible_yield_day(currency, day):
        return False
    source = observation.get("source")
    series = observation.get("series_id")
    url = observation.get("source_url")
    if currency == "USD" and series == "BC_2YEAR (FRED equivalent DGS2)":
        return ((source == TREASURY_SOURCE and url == TREASURY_XML_URL + "?data=daily_treasury_yield_curve")
                or (source == TREASURY_SOURCE + " (TextView)"
                    and url == TREASURY_TEXTVIEW_URL + "?type=daily_treasury_yield_curve"))
    if currency == "EUR":
        return (source == "Bundesbank (Germany 2Y benchmark; BBSSY.D.REN.EUR.A610.000000WT0202.A)"
                and series in (None, "BBSSY.D.REN.EUR.A610.000000WT0202.A")
                and url == "https://api.statistiken.bundesbank.de/rest/data/BBSSY/D.REN.EUR.A610.000000WT0202.A")
    if currency == "JPY":
        return (source == "Japan MOF 2Y constant maturity" and series in (None, "2Y")
                and url == JAPAN_MOF_CURRENT_URL)
    return False


def _monetary_score_matches(record):
    # Recompute the fixed 50/50 policy and yield score solely for comparison.
    # No rounding or repair of stored values, even if a component is missing.
    observation = record["observation"]
    rate, bond = number(observation.get("policy_rate")), number(observation.get("yield_2y"))
    if rate is None or bond is None:
        return False
    expected = ((rate - 3.0) / 3.0 * 50.0) + ((bond - 3.0) / 3.0 * 50.0)
    return _score_matches(record, expected)


def _score_matches(record, expected):
    score = number(record.get("score"))
    return (score is not None and math.isfinite(expected)
            and math.isclose(score, max(-100., min(100., expected)), rel_tol=0., abs_tol=1e-8))


def _bound_policy_deadlines(data, directory):
    """Validate the pinned monetary inputs, their score and the original policy deadlines.

    These are view metadata from the same pinned policy proofs. No file, source
    timestamp, score or expiry is refreshed by loading a dataset.
    """
    try:
        policies = json.loads((Path(directory) / ".policy_rates_cache.json").read_text())
    except (OSError, ValueError):
        policies = {}
    currencies = data.get("currencies", {})
    for currency, records in (currencies.items() if isinstance(currencies, dict) else []):
        if not isinstance(records, dict):
            continue
        record = records.get("Geldpolitik", {})
        if not isinstance(record, dict) or record.get("validation") != "VALID":
            continue
        policy = policies.get(currency, {}) if isinstance(policies, dict) else {}
        policy = policy if isinstance(policy, dict) else {}
        verified = _strict_stamp(policy.get("verification_timestamp") or policy.get("verified_at")
                             or policy.get("last_verified_at"))
        completed = _strict_stamp(data.get("completed_at"))
        observation = record.get("observation", {})
        if not isinstance(observation, dict):
            record.update(validation="UNVERIFIED", reason="Leitzins-Aktualitätsbeleg fehlt oder ist widersprüchlich")
            continue
        # Inspect the original field before binding the separate policy cache.
        # A newer confirmation must not extend an existing observation.
        attached = observation.get("policy_verified_at")
        original = _strict_stamp(attached)
        if attached is not None and (original is None or completed is None or original > completed):
            record.update(validation="UNVERIFIED", reason="Leitzins-Aktualitätsbeleg fehlt oder ist widersprüchlich")
            continue
        proofs = policy.get("verification_evidence", [])
        limits = [_strict_stamp(value) for value in
                  (record.get("next_due_at"), observation.get("next_due_at")) if value is not None]
        if isinstance(proofs, list):
            limits.extend(_strict_stamp(p["valid_until"]) for p in proofs
                          if isinstance(p, dict) and "valid_until" in p)
        else:
            limits.append(None)
        status = policy.get("verification_status")
        if (verified is None or completed is None or verified > completed
                or policy.get("candidate_rate") is not None
                or status not in ("🟢 VERIFIED", "🟢 VERIFIED_UNCHANGED", "🟡 LAST VERIFIED")
                or not _policy_evidence_matches(currency, policy, verified, completed)
                or any(d is None for d in limits)
                or number(policy.get("rate")) is None
                or number(policy.get("rate")) != number(observation.get("policy_rate"))):
            record.update(validation="UNVERIFIED", reason="Leitzins-Aktualitätsbeleg fehlt oder ist widersprüchlich")
            continue
        if not _supported_2y(currency, observation):
            record.update(validation="UNVERIFIED", reason="Tägliche 2J-Rendite und Quellenangaben nicht bestätigt")
            continue
        if not _monetary_score_matches(record):
            record.update(validation="UNVERIFIED", reason="Geldpolitik-Score passt nicht zu Leitzins und 2J-Rendite")
            continue
        limits.extend(_strict_stamp(p["retrieved_at"]) + timedelta(days=POLICY_VERIFICATION_MAX_AGE_DAYS)
                      for p in proofs)
        if original is not None and original < verified:
            limits.append(original + timedelta(hours=1))
        deadline = min(limits + [verified + timedelta(hours=1)]).isoformat()
        record["next_due_at"] = deadline
        observation.update(next_due_at=deadline, policy_verified_at=verified.isoformat(), needs_hourly_check=True)
        # A fresh bond yield does not make the accompanying policy check
        # successful. Keep this marker confined to the pinned read model.
        if (status == "🟡 LAST VERIFIED" or policy.get("last_attempt_error")) and not record.get("last_error"):
            record["last_error"] = "POLICY_RECHECK_FAILED"
    return data


def save(data, path=PATH):
    path = Path(path)
    fd, temporary = tempfile.mkstemp(prefix=".live-core-", dir=path.parent)
    try:
        with os.fdopen(fd, "w") as stream:
            json.dump(data, stream, ensure_ascii=False, indent=2, allow_nan=False)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, path)
    finally:
        if os.path.exists(temporary):
            os.unlink(temporary)


BLS_ATTEMPT_FIELDS = tuple("bls_" + kind + "_" + state
                           for kind in ("pdf", "api") for state in ("attempts", "reservations"))


def read_bls_attempts(path):
    """Operational budgets are independent of a cache's model/completion."""
    try:
        value = json.loads(Path(path).read_text())
        if not isinstance(value, dict):
            raise ValueError("INVALID_BLS_ATTEMPTS")
        return {field: value[field] for field in BLS_ATTEMPT_FIELDS if field in value}
    except FileNotFoundError:
        return {}
    except (OSError, ValueError):
        # Corrupt state is not evidence of an unused budget.
        return {field: "INVALID" for field in BLS_ATTEMPT_FIELDS}


def merge_bls_attempts(data, *states):
    """Merge only attempt budgets, never observations or their timestamps."""
    for field in BLS_ATTEMPT_FIELDS:
        merged = {}
        for state in (data, *states):
            incoming = state.get(field, {})
            if not isinstance(incoming, dict):
                incoming = dict.fromkeys(("Inflation", "Arbeitsmarkt"), "INVALID")
            for factor in ("Inflation", "Arbeitsmarkt"):
                if factor not in incoming:
                    continue
                candidate, previous = _strict_stamp(incoming[factor]), _strict_stamp(merged.get(factor))
                if candidate is None or (factor in merged and previous is None):
                    merged[factor] = "INVALID"
                elif previous is None or candidate > previous:
                    merged[factor] = candidate.isoformat()
        data[field] = merged
    return data


def _bls_embargo(observation, published):
    # The legacy projector emitted null placeholders for missing fields.
    value = observation.get("bls_embargo_ends_at")
    if value is None and observation.get("bls_proof_source") is None:
        return published
    return value


def _bls_budget_marker(data, kind, factor, now):
    candidates = [data["bls_" + kind + "_" + state][factor]
                  for state in ("attempts", "reservations")
                  if factor in data["bls_" + kind + "_" + state]]
    parsed = [_strict_stamp(value) for value in candidates]
    invalid = any(value is None or value > now for value in parsed)
    return (None if invalid else max(parsed, default=None)), invalid


def _source_due(record, observation):
    """Neither copy of a release deadline may extend the other one."""
    outer = _strict_stamp(record.get("next_due_at"))
    inner = _strict_stamp(observation.get("next_due_at"))
    if ((outer is None and record.get("next_due_at") is not None)
            or (inner is None and observation.get("next_due_at") is not None)):
        return None
    bound = None
    if (record.get("factor") == "Arbeitsmarkt" and observation.get("source") == "ONS"
            and observation.get("series_id") == "MGSX/LMS" and not record.get("last_error")
            and outer is None and inner is None and observation.get("next_due_precision") is None):
        # Older snapshots lack the successor. A schedule for the exact
        # observed window may tighten a limit, never refresh a reading.
        from official_ons import LABOUR_URL, ons_labour_december_due
        checked = _strict_stamp(record.get("checked_at"))
        received = _strict_stamp(observation.get("checked_at"))
        vintage = observation.get("release_date_known")
        if (observation.get("source_url") == LABOUR_URL and checked and received and checked <= received
                and isinstance(vintage, str) and re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}", vintage)):
            try:
                day = datetime.strptime(vintage, "%Y-%m-%d").date()
                bound = ons_labour_december_due(day, checked, received, observation)
            except (TypeError, ValueError, OverflowError):
                return None
    if record.get("factor") == "Inflation" and observation.get("series_id") == "CPI/3.10001.10.50.M":
        from official_inflation import abs_cpi_cutoff
        day = observation.get("date")
        bound = abs_cpi_cutoff(day[:7]) if isinstance(day, str) else None
        floor = _read_frontier("Inflation", record.get("release_frontier"))
        if floor and (floor["source"], floor["series_id"]) == _AUD_CPI[1:] and floor["date"] == day:
            saved = _strict_stamp(floor["next_due_at"])
            if saved is not None and (bound is None or saved < bound):
                bound = saved
    if record.get("factor") == "Geldpolitik":
        verified = _strict_stamp(observation.get("policy_verified_at"))
        if verified is not None:
            try:
                bound = verified + timedelta(hours=1)
            except OverflowError:
                return None
    return min((v for v in (outer, inner, bound) if v is not None), default=None)


def eligible(record, now=_CURRENT, factor=None, currency=None, *, batch=None):
    """Check a record or, with its live batch, also verify the inflation contract.

    Standalone records are used to track release deadlines before assembly.
    A completed live snapshot must also prove the source and recomputed score.
    """
    return _source_record_check(record, now, factor, currency, batch, prior_day=False)


def _source_record_check(record, now, factor, currency, batch, *, prior_day):
    """Preserve the original source, score and time checks for legacy date vetoes."""
    now = _check_instant(now_utc() if now is _CURRENT else now)
    if now is None:
        return False, "Ungültige Prüfzeit"
    if not isinstance(record, dict):
        return False, "Daten fehlen oder sind nicht validiert"
    # Also applies to unverified placeholders, before any cached reason
    # or error detail is considered for display.
    rights_hold = publication_hold(currency, factor if factor is not None else record.get("factor"))
    if rights_hold:
        return False, rights_hold
    if "unresolved_hicp" in record:
        return False, _SWISS_UNKNOWN
    if "excluded_hicp_asset" in record:
        return False, _SWISS_INTERRUPTED
    if "pending_hicp_asset" in record:
        return False, _SWISS_PENDING
    monetary = (factor if factor is not None else record.get("factor")) == "Geldpolitik"
    if monetary and (record.get("validation") != "VALID" or number(record.get("score")) is None):
        reason = record.get("reason")
        if (currency == "USD" and reason == _TREASURY_UNVERIFIED and isinstance(batch, dict)
                and batch.get("_treasury_not_found") is True and record.get("validation") == "UNVERIFIED"
                and record.get("score") is None and isinstance(batch.get("currencies"), dict)
                and isinstance(batch["currencies"].get("USD"), dict)
                and batch["currencies"]["USD"].get("Geldpolitik") is record):
            return False, _TREASURY_NOT_FOUND
        if currency == "NZD" and reason == _RBNZ_HOLD:
            return False, _RBNZ_HOLD
        return False, _YIELD_GAPS.get(currency, reason if reason in _YIELD_REASONS else _YIELD_REASONS[0])
    if record.get("validation") != "VALID":
        # The generic privacy filter rejects "http" anywhere, including the
        # collector's fixed status label. Never echo provider text here.
        if (currency == "CAD" and factor == "Inflation"
                and record.get("validation") == "SOURCE_UNAVAILABLE"
                and record.get("reason") ==
                "Statistics Canada meldet die Inflationstabelle als vorübergehend gesperrt (HTTP 409)"):
            return False, "Statistics Canada meldet eine vorübergehende Sperre der Inflationstabelle (Status 409)."
        return False, _public_reason(record.get("reason")) or "Daten fehlen oder Quellenprüfung offen"
    if number(record.get("score")) is None:
        return False, _public_reason(record.get("reason")) or "Daten fehlen oder sind nicht validiert"
    observation = record.get("observation")
    if factor is not None and record.get("factor") != factor:
        return False, "Faktor-Zuordnung widersprüchlich"
    factor = factor if factor is not None else record.get("factor")
    if not isinstance(observation, dict) or factor not in FACTORS:
        return False, "Belegte Faktor-Beobachtung fehlt"
    if factor == "Inflation":
        if _us_cpi_field(currency, factor, observation):
            error = us_cpi_annual_error(observation)
            if error:
                return False, error
        if type(record["score"]) not in (int, float) or not -100 <= record["score"] <= 100:
            return False, "CORE-Score außerhalb des gültigen Bereichs"
        if batch is not None and (all(code in batch.get("currencies", {}) for code in CURRENCIES)
                                  or ("model_version" in batch and "eligible_factors" in batch)):
            completed = timestamp(batch.get("completed_at"))
            if completed is None or completed > now:
                return False, "Kein abgeschlossener Live-Datensatz"
            error = _macro_validation_error(currency, factor, record, completed)
            if error:
                return False, error
    # Missing provenance must not turn a daily yield into an unchecked
    # legacy value, including in batches supplied directly to the reader.
    if "treasury_comparison" in record:
        return False, "Früherer Treasury-Vergleich ist keine aktuelle Beobachtung"
    if "treasury_conflict" in record and (
            factor != "Geldpolitik" or currency not in (None, "USD") or not _treasury_dispute(record, now)):
        return False, "Widersprüchliche Treasury-Laufzeiten"
    if factor == "Geldpolitik" and currency is not None:
        cutoff = _strict_stamp(batch.get("completed_at")) if batch is not None else now
        if not _yield_times(currency, observation, cutoff):
            return False, "Zeitangaben der Zweijahresrendite nicht bestätigt"
        verify = _verified_2y if prior_day else _supported_2y
        if not verify(currency, observation):
            return False, "Zweijahresrendite passt nicht zum belegten Währungsvertrag"
        if not _monetary_score_matches(record):
            return False, "Geldpolitik-Score widerspricht Leitzins und Zweijahresrendite"
    values = ("policy_rate", "yield_2y") if factor == "Geldpolitik" else ("value",)
    if any(number(observation.get(key)) is None for key in values):
        return False, "Ungültiger Beobachtungswert"
    try:
        reference = datetime.strptime(observation.get("date"), "%Y-%m-%d").replace(tzinfo=timezone.utc)
    except (TypeError, ValueError):
        return False, "Referenzperiode fehlt"
    if factor == "PMI" and not _pmi_pair_matches(record, reference, now, currency, batch):
        return False, "PMI-Paar, Referenzmonat oder Berechnung nicht bestätigt"
    identity = (factor, observation.get("source"), observation.get("series_id"))
    if identity in _EA21_MONTHLY:
        if (currency not in (None, "EUR") or
                not _ea21_monthly_contract(record, identity, strict=record.get("release_frontier") is not None)):
            return False, "Eurostat: Monatsreihe oder Veröffentlichungstermin widersprüchlich"
    elif identity == _SWISS_HICP:
        if currency not in (None, "CHF") or not _swiss_hicp_contract(record):
            return False, "Schweizer HVPI oder Veröffentlichung nicht bestätigt"
    elif identity in _PERIOD_ONLY_FRONTIER_SERIES:
        if not _ea21_gdp_observation(observation):
            return False, "Eurostat-GDP: Originalreihe oder Quartalsdefinition widersprüchlich"
        if (record.get("next_due_at") is not None
                or observation.get("next_due_at") is not None
                or observation.get("next_due_precision") is not None):
            return False, "Eurostat-GDP: Veröffentlichungstermin nicht belegt"
    if currency == "USD" and factor in ("Inflation", "Arbeitsmarkt"):
        from official_bls import (PINNED_DUES, _api_url, _bls_pdf_url, _matches_schedule, _pdf_url,
                                  _raw_decimal, _successor, BlsInvalid)
        series = "CPIAUCNS" if factor == "Inflation" else "UNRATE"
        published = _strict_stamp(record.get("published_at"))
        due = _strict_stamp(record.get("next_due_at"))
        embargo = _strict_stamp(_bls_embargo(observation, record.get("published_at")))
        proof_url = observation.get("bls_release_url")
        api_proof = observation.get("bls_proof_source") == "BLS_API_V1"
        if (observation.get("series_id") != series
                or observation.get("bls_release_period") != reference.strftime("%Y-%m")
                or due is None or published is None or embargo is None
                or (observation.get("published_at") is not None and _strict_stamp(observation["published_at"]) != published)
                or (observation.get("next_due_at") is not None and _strict_stamp(observation["next_due_at"]) != due)):
            return False, "Amtlicher BLS-Veröffentlichungsstand oder nächste Fälligkeit fehlt"
        if api_proof:
            period = observation["bls_release_period"]
            first = _strict_stamp(observation.get("bls_first_observed_at"))
            planned = timestamp(PINNED_DUES[factor].get(period))
            next_due = timestamp(PINNED_DUES[factor].get(_successor(period)))
            try:
                matched = (_raw_decimal(observation.get("bls_api_raw_value"))
                           == _raw_decimal(observation.get("bls_fred_raw_value")))
                if factor == "Arbeitsmarkt":
                    matched = matched and _raw_decimal(observation.get("value")) == _raw_decimal(observation.get("bls_fred_raw_value"))
            except BlsInvalid:
                matched = False
            if (planned is None or next_due is None or embargo != planned
                    or due != next_due
                    or first is None or first != published or first > now
                    or not planned + timedelta(hours=24) <= first < next_due
                    or proof_url != _api_url(factor) or not matched
                    or observation.get("source") != ("FRED" if factor == "Arbeitsmarkt" else "FRED / BLS")):
                return False, "BLS-API-Beleg oder Rohwertvergleich ungültig"
        elif observation.get("bls_proof_source") == "BLS_PDF":
            period = observation["bls_release_period"]
            planned = timestamp(PINNED_DUES[factor].get(period))
            next_due = timestamp(PINNED_DUES[factor].get(_successor(period)))
            if (factor != "Arbeitsmarkt" or proof_url != _bls_pdf_url(factor)
                    or planned is None or next_due is None or embargo != planned
                    or published != embargo or due != next_due
                    or observation.get("source") != "FRED"):
                return False, "Amtlicher BLS-PDF-Beleg oder Veröffentlichungstermin ungültig"
        elif (observation.get("bls_proof_source") not in (None, "DOL_PDF")
              or embargo != published or proof_url != _pdf_url(factor, embargo)
              or not _matches_schedule(factor, observation["bls_release_period"], embargo, due)):
            return False, "Amtlicher BLS-Veröffentlichungsstand oder nächste Fälligkeit fehlt"
    from source_contracts import KNOWN_RELEASES, KNOWN_SOURCE_CONFLICTS, eurostat_period_floors, scheduled_releases
    conflict = KNOWN_SOURCE_CONFLICTS.get((currency, factor, reference.strftime("%Y-%m")))
    if conflict and now >= timestamp(conflict["confirmed_at"]):
        return False, conflict["reason"]
    release = KNOWN_RELEASES.get((currency, factor))
    if release and now >= timestamp(release.get("published_at") or release["confirmed_at"]):
        minimum = datetime.strptime(release["period_start"], "%Y-%m-%d").replace(tzinfo=timezone.utc)
        if reference < minimum:
            return False, "Neuere amtliche Referenzperiode veröffentlicht: " + release["label"]
    for scheduled in scheduled_releases(currency, factor):
        scheduled_due = timestamp(scheduled.get("due_at"))
        if scheduled_due is None:
            return False, "Amtlicher Veröffentlichungstermin nicht bestätigt"
        minimum = datetime.strptime(scheduled["minimum_period_start"], "%Y-%m-%d").replace(tzinfo=timezone.utc)
        if now >= scheduled_due:
            if reference < minimum:
                return False, "Neuere amtliche Referenzperiode fällig: " + scheduled.get("minimum_period_label", scheduled["minimum_period_start"][:7])
            if scheduled.get("requires_post_release_check"):
                release_check = timestamp(record.get("checked_at"))
                if release_check is None or release_check < scheduled_due:
                    return False, "Aktueller Stand seit dem amtlichen Veröffentlichungstermin nicht bestätigt"
        elif reference >= minimum:
            return False, "Amtliche Referenzperiode noch nicht fällig: " + scheduled.get("minimum_period_label", scheduled["minimum_period_start"][:7])
    if identity in _EA21_MONTHLY:
        # A calendar day can expire an older month, never qualify a value or
        # reject a newer fixed-composition observation delivered beforehand.
        for floor in reversed(eurostat_period_floors("EUR", factor)):
            if now >= timestamp(floor["due_at"]):
                if reference.date().isoformat() < floor["minimum_period_start"]:
                    return False, "Eurostat: aktueller EA21-Monat nicht bestätigt, mindestens " + floor["minimum_period_start"][:7] + " erforderlich"
                break
    if reference > now or record.get("freshness") not in ("FRESH", "AGING"):
        return False, "Referenzperiode oder Altersprüfung ungültig"
    if record.get("release_frontier") is not None:
        frontier = _read_frontier(factor, record["release_frontier"])
        if (frontier is None
                or (currency is not None and _READ_FRONTIER_SERIES.get(
                    (factor, frontier["source"], frontier["series_id"])) != currency)
                or (observation.get("source"), observation.get("series_id"))
                != (frontier["source"], frontier["series_id"])):
            return False, "Gespeicherter Veröffentlichungstermin oder Reihenbezug ungültig"
        old_reference = datetime.strptime(frontier["date"], "%Y-%m-%d").replace(tzinfo=timezone.utc)
        latest_reference = datetime.strptime(frontier["latest_date"], "%Y-%m-%d").replace(tzinfo=timezone.utc)
        if identity == _AUD_CPI and reference != latest_reference:
            return False, "Australien · Inflationsmonat und gespeicherter Stand widersprechen sich"
        if reference < latest_reference:
            return False, "Ältere Referenzperiode als bereits geprüft"
        frontier_due = timestamp(frontier["next_due_at"])
        if reference <= old_reference and frontier_due is not None and now >= frontier_due:
            if identity == _AUD_CPI:
                return False, _AUD_CPI_DUE
            return False, "Bekannte Folge-Veröffentlichung fällig; neue Referenzperiode nicht bestätigt"
    if any(record.get(field) is not None and _strict_stamp(record[field]) is None
           for field in ("published_at", "next_due_at", "checked_at", "expires_at")):
        return False, "Ungültige Zeitangabe"
    if isinstance(batch, dict) and "completed_at" in batch:
        end = _strict_stamp(batch["completed_at"])
        if end is None or end > now:
            return False, "Kein abgeschlossener Live-Datensatz"
    # During assembly the factor clock precedes the source read. The end
    # of its permissible window is only known once the batch is complete.
    if ((currency == "AUD" or observation.get("source") == "ABS") and factor in ("GDP", "Arbeitsmarkt")
            and batch is not None and not _abs_window_matches(record, batch)):
        return False, "ABS-Prüfzeiten passen nicht zum Datenlauf"
    checked = _confirmed_check(record, now, batch, currency, factor)
    if checked is None:
        return False, "Erfolgreiche Aktualitätsprüfung fehlt"
    if factor == "Geldpolitik":
        cutoff = _strict_stamp(batch.get("completed_at")) if batch is not None else now
        if cutoff is None or (record.get("published_at") is not None
                              and _strict_stamp(record["published_at"]) > cutoff):
            return False, "Veröffentlichung nach Abschluss der Prüfung"
        if observation.get("policy_verified_at") is not None:
            proof = _strict_stamp(observation["policy_verified_at"])
            if proof is None or proof > cutoff or now - proof >= timedelta(hours=1):
                return False, "Aktuelle Leitzinsprüfung fehlt"
        if reference > checked:
            return False, "Handelstag liegt nach der Renditeprüfung"
        # An expiry copied from another day cannot extend the 2Y contract.
        if now - reference >= timedelta(days=15):
            return False, "Altersgrenze der Zweijahresrendite überschritten"
    if currency == "GBP" and factor in ("Inflation", "GDP"):
        from official_ons import ons_live_release_metadata
        try:
            # Apply the original-series release floors even to legacy records
            # without cached deadlines, and after failed checks or restarts.
            ons_live_release_metadata(factor, observation, now=now, checked_at=checked)
        except ValueError as error:
            reason = {
                "ONS_FUTURE_RELEASE": "ONS: vor dem amtlichen Veröffentlichungstermin",
                "ONS_RELEASE_DUE": "ONS: fälliger Veröffentlichungs- oder Revisionsstand nicht bestätigt",
                "ONS_CHECK_TIME_INVALID": "ONS: erfolgreicher Abruf seit Veröffentlichung nicht bestätigt",
                "ONS_CHECK_BEFORE_RELEASE": "ONS: erfolgreicher Abruf seit Veröffentlichung nicht bestätigt",
                "ONS_Q2_REVISION_DUE": "ONS-Q2-Revision fällig; aktueller QNA-Stand nicht bestätigt",
                "ONS_Q3_REVISION_DUE": "ONS-Q3-Revision fällig; aktueller QNA-Stand nicht bestätigt",
            }.get(str(error), "ONS: Veröffentlichungsbeleg oder Reihenbezug ungültig")
            return False, reason
    if currency == "GBP" and factor == "Arbeitsmarkt":
        from official_ons import LABOUR_URL, LABOUR_2026_OCTOBER_DATE, LABOUR_2026_OCTOBER_DUE
        from zoneinfo import ZoneInfo
        vintage = observation.get("release_date_known")
        try:
            vintage_day = (datetime.strptime(vintage, "%Y-%m-%d").date()
                           if isinstance(vintage, str) and re.fullmatch(r"\d{4}-\d{2}-\d{2}", vintage)
                           else None)
        except ValueError:
            vintage_day = None
        if vintage is not None and vintage_day is None:
            return False, "ONS-Veröffentlichungsdatum ungültig"
        if vintage_day is not None and vintage_day > now.astimezone(ZoneInfo("Europe/London")).date():
            return False, "ONS-Arbeitsmarkt-Veröffentlichung liegt in der Zukunft"
        from official_ons import ons_labour_december_due
        try:
            # A later factor timestamp cannot move an old ONS read beyond
            # the official release. The collector can start just before a
            # boundary and complete just after it.
            source_checked = _strict_stamp(observation.get("checked_at"))
            if "checked_at" in observation and source_checked is None:
                raise ValueError("ONS_CHECK_TIME_INVALID")
            ons_labour_december_due(vintage_day, min(checked, source_checked or checked), now, observation)
        except ValueError:
            return False, "ONS-Arbeitsmarkt: aktueller LMS-Stand zur Veröffentlichung nicht bestätigt"
        new_vintage = vintage_day is not None and vintage_day.isoformat() >= LABOUR_2026_OCTOBER_DATE
        if now < LABOUR_2026_OCTOBER_DUE and new_vintage:
            return False, "ONS-Arbeitsmarkt vor dem amtlichen Veröffentlichungstermin"
        if now >= LABOUR_2026_OCTOBER_DUE and (not new_vintage
                or observation.get("source") != "ONS" or observation.get("series_id") != "MGSX/LMS"
                or observation.get("source_url") != LABOUR_URL or checked < LABOUR_2026_OCTOBER_DUE):
            return False, "ONS-Arbeitsmarkt-Veröffentlichung fällig; aktueller LMS-Stand nicht bestätigt"
    if currency == "GBP" and factor == "GDP":
        from official_ons import Q2_2026_END, Q2_2026_REVISION_DATE, Q2_2026_REVISION_DUE
        if reference.date().isoformat() <= Q2_2026_END:
            vintage = observation.get("release_date_known")
            try:
                vintage_day = (datetime.strptime(vintage, "%Y-%m-%d").date().isoformat()
                               if isinstance(vintage, str) and re.fullmatch(r"\d{4}-\d{2}-\d{2}", vintage)
                               else None)
            except ValueError:
                vintage_day = None
            if vintage is not None and vintage_day is None:
                return False, "ONS-Veröffentlichungsdatum ungültig"
            revised = (observation.get("source") == "ONS"
                       and observation.get("series_id") == "IHYR/QNA"
                       and observation.get("date") == Q2_2026_END
                       and observation.get("source_url") == "https://www.ons.gov.uk/economy/grossdomesticproductgdp/timeseries/ihyr/qna"
                       and vintage_day is not None and vintage_day >= Q2_2026_REVISION_DATE)
            if now < Q2_2026_REVISION_DUE and vintage_day is not None and vintage_day >= Q2_2026_REVISION_DATE:
                return False, "ONS-Q2-Revision vor dem amtlichen Veröffentlichungstermin"
            if now >= Q2_2026_REVISION_DUE and (not revised or checked < Q2_2026_REVISION_DUE):
                return False, "ONS-Q2-Revision fällig; aktueller QNA-Stand nicht bestätigt"
    published = _strict_stamp(record.get("published_at"))
    source_published = _strict_stamp(observation.get("published_at"))
    if any(observation.get(field) is not None and _strict_stamp(observation[field]) is None
           for field in ("published_at", "next_due_at", "checked_at")):
        return False, "Ungültige Zeitangabe der Quelle"
    if any(stamp is not None and stamp > now for stamp in (published, source_published)):
        return False, "Veröffentlichung liegt in der Zukunft"
    if currency == "AUD" and factor == "Inflation":
        from official_inflation import abs_cpi_cutoff
        limit = abs_cpi_cutoff(reference.strftime("%Y-%m"))
        if limit is not None and now >= limit:
            return False, _AUD_CPI_DUE
    due = _source_due(record, observation)
    expires = _strict_stamp(record.get("expires_at"))
    if expires is None or now >= expires:
        return False, "Altersgrenze überschritten"
    if due is not None:
        if now >= due:
            if identity == _AUD_CPI:
                return False, _AUD_CPI_DUE
            return False, "Neue Veröffentlichung oder Prüfung fällig"
    if (record.get("next_due_at") is None
            or requires_hourly_check(factor, observation)) and now - checked >= timedelta(hours=1):
        return False, "Aktualität seit über einer Stunde unbestätigt"
    return True, "Geprüft" if not record.get("last_error") else "Gespeicherte Daten gültig; Quelle gestört"


def strength_snapshot():
    """One generation and one evaluation instant for every currency in this view."""
    pinned = _RENDER_DIRECTORY.get() is not None and os.environ.get("FX_COLLECTOR") != "1"
    batch = _RENDER_INPUT.get() if pinned else None
    if batch is None:
        batch = load()
    at = _check_instant(now_utc())
    if at is None:
        return None, {}
    rows = {}
    for code in CURRENCIES:
        detail = details(code, now=at, data=batch)
        factors = {f: detail[f] for f in FACTORS if detail.get(f) is not None}
        weights = {f: FACTORS[f] / 100.0 for f in factors}
        coverage = sum(FACTORS[f] for f in factors)
        score = None
        if coverage >= 50:
            score = sum(value * weights[f] for f, value in factors.items()) / sum(weights.values())
        two_year = detail["_observations"].get("Geldpolitik", {})
        failed = (batch.get("currencies", {}).get(code, {}).get("Geldpolitik", {}).get("last_error")
                  if "Geldpolitik" in factors else None)
        rows[code] = {"score": score, "weight": coverage, "factors": factors,
                      "policy_retry_failed": failed == "POLICY_RECHECK_FAILED",
                      "yield_retry_failed": failed == "SOURCE_UNAVAILABLE",
                      "yield_day": two_year.get("date") if "Geldpolitik" in factors else None}
    return at, rows


def details(currency, now=_CURRENT, data=None):
    now = _check_instant(now_utc() if now is _CURRENT else now)
    if now is None:
        data = {}
    if data is None:
        # Only the read-only input is shared within a pinned render. Expiry,
        # eligibility, scores and the deep-copied output are evaluated anew.
        pinned = _RENDER_DIRECTORY.get() is not None and os.environ.get("FX_COLLECTOR") != "1"
        data = _RENDER_INPUT.get() if pinned else None
        if data is None:
            data = load()
            if pinned:
                _RENDER_INPUT.set(data)
    records = data.get("currencies", {}).get(currency, {})
    completed = _strict_stamp(data.get("completed_at"))
    result = {"BCI": None, "_observations": {}, "_freshness": {}, "_live_reasons": {}, "_display_status": {},
              "_blocking_reasons": {}, "_live_checked": completed is not None and completed <= now}
    for factor in FACTORS:
        record = records.get(factor, {})
        record = record if isinstance(record, dict) else {}
        if now is None:
            valid, reason = False, "Ungültige Prüfzeit"
        else:
            valid, reason = eligible(record, now, factor=factor, currency=currency, batch=data)
        if result["_live_checked"] and not valid:
            reason = _macro_gap(data, currency, factor, now) or reason
        if not result['_live_checked'] and valid:
            valid, reason = False, 'Kein abgeschlossener Live-Datensatz'
        result[factor] = number(record.get("score")) if valid else None
        result["_freshness"][factor] = current_freshness(record, now, factor) if valid else "UNAVAILABLE"
        observation = record.get("observation", {})
        if factor == "Geldpolitik":
            observation = _yield_for_display(currency, observation, valid)
        result["_observations"][factor] = ({} if publication_hold(currency, factor) else copy.deepcopy(observation))
        if valid:
            status = "Amtlich vorläufig" if _provisional(record["observation"]) else "Geprüft"
            if record.get("last_error"):
                status += (" · Leitzinsprüfung fehlgeschlagen" if record["last_error"] == "POLICY_RECHECK_FAILED"
                           else " · letzter Abruf fehlgeschlagen")
            result["_display_status"][factor] = status
        result["_live_reasons"][factor] = reason
        result["_blocking_reasons"][factor] = None if valid else reason
    result["_missing"] = [factor for factor in FACTORS if result[factor] is None]
    result["_completeness"] = sum(weight for factor, weight in FACTORS.items() if result[factor] is not None)
    return result


# The short text fields are labels, release metadata and series IDs. Public
# links (including the few permitted query strings) have separate rules below.
# Keep ordinary slashes in codes like MGSX/LMS and labels such as FRED / BLS.
_PRIVATE_METADATA = re.compile(
    r"http|://|[@?\\#]|%[0-9a-f]{2}|&[\w.-]+=|"
    r"(?:^|[\s:=(\x22'])/(?!\s)|(?:^|\W)(?:~|\.{1,2}|[a-z]:)/|"
    r"(?:key|token|password|passwd|secret|signature|cookie|authorization|auth|"
    r"credentials?|session[-_ ]?id|access[-_ ]?id|username|user[-_ ]?id|client[-_ ]?id)"
    r"[\x22']?\s*[:=]|\b(?:bearer|token|api[-_ ]?key|access[-_ ]?token)\s+\S|"
    r"\bbasic\s+[a-z0-9+/]{8,}={0,2}\s*$",
    re.IGNORECASE,
)


def _public_reason(value):
    if (isinstance(value, str) and len(value) <= 300 and value.isprintable()
            and not _PRIVATE_METADATA.search(value) and "://" not in value):
        return value
    return None


def _curve_projection(currency, observation):
    """Only representable quotes can be displayed or stored as readings."""
    if not _bond_rate(currency, observation.get("yield_2y")):
        return {}
    values = dict(observation)
    for key in ("yield_5y", "yield_10y"):
        if not _bond_rate(currency, values.get(key)):
            values.pop(key, None)
    return _nominal_curve(currency, values)


def _nominal_curve(currency, observation):
    """Also compare older unrepresentable quotes for same-day disagreements."""
    if (currency not in ("USD", "JPY") or not observation.get("curve_date")
            or observation["curve_date"] != observation.get("date")
            or not _verified_2y(currency, observation)):
        return {}
    result = {}
    for year in (5, 10):
        key = f"yield_{year}y"
        value = observation.get(key)
        expected = f"BC_{year}YEAR" if currency == "USD" else f"{year}Y"
        if (observation.get(key + "_id") == expected and type(value) in (float, int)
                and (0 if currency == "USD" else -5) <= value <= 30):
            result[key] = value
            result[key + "_id"] = expected
            result["curve_date"] = observation["date"]
    return result


def public_observation(observation):
    """Strict field projection; only allowlisted public source URLs persist."""
    result = {}
    for currency in ("USD", "JPY"):
        result.update(_curve_projection(currency, observation))
    for key in OBS_FIELDS:
        value = observation.get(key)
        if key in ("yield_5y", "yield_10y", "yield_5y_id", "yield_10y_id", "curve_date"):
            # Never expand the public string projection for optional curve fields.
            continue
        if key == "bls_release_url":
            if isinstance(value, str) and (re.fullmatch(
                    r"https://www\.dol\.gov/newsroom/economicdata/(?:empsit|cpi)_\d{8}\.pdf", value)
                    or value in ("https://api.bls.gov/publicAPI/v1/timeseries/data/LNS14000000",
                                 "https://api.bls.gov/publicAPI/v1/timeseries/data/CUUR0000SA0",
                                 "https://www.bls.gov/news.release/pdf/empsit.pdf")):
                result[key] = value
            continue
        if key == "publication_basis" and isinstance(value, str) and re.fullmatch(
                r"https://www\.bea\.gov/news/\d{4}/[a-z0-9-]*gdp[a-z0-9-]*", value):
            result[key] = value
            continue
        if key == "source_url":
            official_links = {
                "https://www.ons.gov.uk/economy/grossdomesticproductgdp/timeseries/ihyr/pn2",
                "https://www.ons.gov.uk/economy/grossdomesticproductgdp/timeseries/ihyr/qna",
                "https://api.beta.ons.gov.uk/v1/data?uri=/economy/grossdomesticproductgdp/timeseries/ihyr/pn2",
                "https://ec.europa.eu/eurostat/api/dissemination/statistics/1.0/data/namq_10_gdp",
                "https://ec.europa.eu/eurostat/api/dissemination/statistics/1.0/data/prc_hicp_minr",
                "https://ec.europa.eu/eurostat/api/dissemination/statistics/1.0/data/une_rt_m",
                "https://www.ons.gov.uk/employmentandlabourmarket/peoplenotinwork/unemployment/timeseries/mgsx/lms/data",
                "https://www.ons.gov.uk/economy/inflationandpriceindices/timeseries/d7g7/mm23/data",
                "https://data.api.abs.gov.au/rest/data/CPI/3.10001.10.50.M",
                "https://api.statistiken.bundesbank.de/rest/data/BBSSY/D.REN.EUR.A610.000000WT0202.A",
                "https://www.bankofcanada.ca/valet/observations/BD.CDN.2YR.DQ.YLD/json",
                "https://fred.stlouisfed.org/series/CPIAUCNS",
                "https://fred.stlouisfed.org/series/UNRATE",
                "https://www.mof.go.jp/english/policy/jgbs/reference/interest_rate/jgbcme.csv",
                "https://www.e-stat.go.jp/en/stat-search/database?layout=dataset&statdisp_id=0004052037",
                "https://www150.statcan.gc.ca/t1/tbl1/en/tv.action?pid=1810000401",
                "https://apps.bea.gov/national/Release/XLS/Survey/Section1All_xls.xlsx",
                "https://home.treasury.gov/resource-center/data-chart-center/interest-rates/pages/xml?data=daily_treasury_yield_curve",
                "https://home.treasury.gov/resource-center/data-chart-center/interest-rates/TextView?type=daily_treasury_yield_curve",
                "https://www150.statcan.gc.ca/t1/tbl1/en/tv.action?pid=1410028701",
                "https://www150.statcan.gc.ca/t1/tbl1/en/tv.action?pid=3610010401",
                "https://data.api.abs.gov.au/rest/data/LF/M13.3.1599.20.AUS.M",
                "https://data.api.abs.gov.au/rest/data/ANA_AGG/M1.GPM.20.AUS.Q",
                "https://www.e-stat.go.jp/en/stat-search/file-download?fileKind=0&statInfId=000031831358",
            }
            if isinstance(value, str) and re.fullmatch(r"https://www\.bea\.gov/news/\d{4}/[a-z0-9-]*gdp[a-z0-9-]*", value):
                result[key] = value
                continue
            if isinstance(value, str) and re.fullmatch(r"https://dam-api\.bfs\.admin\.ch/hub/api/dam/assets/[1-9]\d*/master", value):
                result[key] = value
                continue
            esri_path = re.fullmatch(
                r"https://www\.esri\.cao\.go\.jp/jp/sna/data/data_list/sokuhou/files/(\d{4})/qe(\d{2})([1-4])(?:_([12]))?/tables/gaku-jk\2\3([12])\.csv",
                value) if isinstance(value, str) else None
            if esri_path:
                # First preliminary releases may omit _1 in the directory,
                # but the exact GDP filename still ends with stage 1.
                stage = esri_path[4] or "1"
                if (int(esri_path[1]) > 0 and int(esri_path[1]) % 100 == int(esri_path[2])
                        and esri_path[5] == stage
                        and observation.get("series_id") in (None, "ESRI:GDP:Expenditure:Real:SA:2020:YoY")
                        and observation.get("reference_period") in (None, f"{esri_path[1]}-Q{esri_path[3]}")
                        and observation.get("release_stage") in (None, "1st" if stage == "1" else "2nd")):
                    result[key] = value
                continue
            if isinstance(value, str) and value in official_links:
                result[key] = value
                continue
            if isinstance(value, str) and len(value) <= 400 and re.fullmatch(
                r"https://(?:www\.stats\.govt\.nz/information-releases/(?:labour-market-statistics-[a-z]+|gross-domestic-product-(?:march|june|september|december)|consumers-price-index-(?:march|june|september|december))-\d{4}-quarter/?|opendata\.swiss/(?:en/)?dataset/erwerbslosenquote-gemass-ilo-[a-z0-9-]+/?)", value):
                result[key] = value
            continue
        if value is None or isinstance(value, (bool, int, float)):
            result[key] = value if value is None or isinstance(value, bool) else number(value)
        elif (isinstance(value, str) and len(value) <= 180 and value.isprintable()
              and not _PRIVATE_METADATA.search(value)):
            result[key] = value
    return result


# Learn a month floor only from complete observations of the exact fixed EA21
# series. The HICP calendar, when known, is checked separately from this floor.
_EA21_MONTHLY = {
    ("Inflation", "Eurostat", "prc_hicp_minr:M.RCH_A.TOTAL.EA21"): {
        "unit": "annual percent change", "frequency": "monthly", "seasonal_adjustment": "NSA",
        "source_url": "https://ec.europa.eu/eurostat/api/dissemination/statistics/1.0/data/prc_hicp_minr"},
    ("Arbeitsmarkt", "Eurostat", "une_rt_m:M.SA.TOTAL.PC_ACT.T.EA21"): {
        "unit": "PC_ACT", "frequency": "M", "seasonal_adjustment": "SA", "geography": "EA21",
        "source_url": "https://ec.europa.eu/eurostat/api/dissemination/statistics/1.0/data/une_rt_m"},
}


def _ea21_monthly_contract(record, identity, *, strict):
    """Partial legacy observations may be read, but cannot establish a floor."""
    import calendar
    from source_contracts import scheduled_releases
    obs = record["observation"]
    try:
        day = datetime.strptime(obs.get("date"), "%Y-%m-%d").date()
    except (TypeError, ValueError):
        return False
    if (day.day != calendar.monthrange(day.year, day.month)[1]
            or obs["date"] != day.isoformat() or obs.get("geography") not in (None, "EA21")):
        return False
    period = day.isoformat()[:7]
    fields = dict(_EA21_MONTHLY[identity], reference_period=period)
    if any(obs.get(k) != v for k, v in fields.items() if strict or obs.get(k) is not None):
        return False
    schedule = next((s for s in scheduled_releases("EUR", identity[0])
                     if s["previous_period"] == period), {})
    return (all(due in (None, schedule.get("due_at"))
                for due in (record.get("next_due_at"), obs.get("next_due_at")))
            and obs.get("next_due_precision") in (None, schedule.get("next_due_precision")))


_AUD_CPI = ("Inflation", "Australian Bureau of Statistics headline CPI YoY", "CPI/3.10001.10.50.M")
_AUD_CPI_DUE = "Australien · Nächste Inflationsausgabe noch nicht bestätigt"
_SWISS_HICP = ("Inflation", "BFS", "BFS:HICP:CH:_T:M:RCH_A")


def _swiss_publication(day, stamp):
    from zoneinfo import ZoneInfo
    try:
        return stamp is not None and day < stamp.astimezone(ZoneInfo("Europe/Zurich")).date()
    except (ValueError, OverflowError):
        return False


_SWISS_UNKNOWN = "Schweizer HVPI · Erstauswahl nach Abbruch ungeklärt"
_SWISS_INTERRUPTED = "Schweizer HVPI · Dateiwechsel nach Abbruch ungeklärt"
_SWISS_PENDING = "Schweizer HVPI · neue Datei noch nicht bestätigt"


def _swiss_asset_id(value):
    return isinstance(value, str) and re.fullmatch(r"[1-9][0-9]{0,17}", value) is not None


def _swiss_hicp_contract(record):
    """Match the original Swiss monthly issue, independently of EA release dates."""
    from calendar import monthrange
    from official_hicp import BFS_ASSET_BASE, swiss_hicp_title_matches
    obs = record.get("observation")
    if not isinstance(obs, dict):
        return False
    try:
        day = datetime.strptime(obs.get("date"), "%Y-%m-%d").date()
    except (ValueError, TypeError):
        return False
    published = _strict_stamp(obs.get("published_at"))
    checked = _strict_stamp(obs.get("checked_at"))
    url = obs.get("source_url")
    value = number(obs.get("value"))
    floor = record.get("release_frontier")
    return ((obs.get("source"), obs.get("series_id")) == _SWISS_HICP[1:]
            and day.isoformat() == obs["date"] and day.day == monthrange(day.year, day.month)[1]
            and obs.get("reference_period") == obs["date"][:7]
            and (floor is None or (isinstance(floor, dict) and floor.get("latest_date") == obs["date"]))
            and swiss_hicp_title_matches(obs.get("source_title"))
            and isinstance(url, str) and re.fullmatch(re.escape(BFS_ASSET_BASE) + r"[1-9][0-9]*/master", url) is not None
            and obs.get("license") == "OPEN-BY" and obs.get("redistribution_status") == "permitted_with_attribution"
            and obs.get("frequency") == "monthly" and obs.get("unit") == "annual percent change"
            and obs.get("seasonal_adjustment") == "NSA" and type(obs.get("is_estimate")) is bool
            and record.get("next_due_at") is None and obs.get("next_due_at") is None
            and obs.get("next_due_precision") is None
            and published is not None and published == _strict_stamp(record.get("published_at"))
            and checked is not None and published <= checked
            and _swiss_publication(day, published)
            and (floor is None or published == _strict_stamp(floor.get("published_at")))
            and value is not None and -25 <= value <= 25 and _score_matches(record, (value - 2.) * 50.))


# Exact period-based surveys; revision-only series deliberately stay separate.
_RELEASE_FRONTIER_SERIES = {
    **dict.fromkeys(_EA21_MONTHLY, "EUR"),
    ("Arbeitsmarkt", "ABS", "LF:M13.3.1599.20.AUS.M"): "AUD",
    ("GDP", "ABS", "ANA_AGG:M1.GPM.20.AUS.Q"): "AUD",
    ("Arbeitsmarkt", "Stats NZ", "HLFS:unemployment_rate:Total:SA:Q"): "NZD",
    ("GDP", "Stats NZ GDP expenditure", "SNEQ.SG02RSC00B15"): "NZD",
    ("GDP", "Eurostat", "namq_10_gdp:Q.CLV_PCH_SM.SCA.B1GQ.EA21"): "EUR",
}

# The EA21 APIs supply no publication calendar. Keep observed period floors
# without inventing release times or duplicating the separate HICP calendar.
_PERIOD_ONLY_FRONTIER_SERIES = {
    *_EA21_MONTHLY,
    ("GDP", "Eurostat", "namq_10_gdp:Q.CLV_PCH_SM.SCA.B1GQ.EA21"),
}


# These original series require a new check even with a known release date.
# A missing or false cache flag cannot turn off the source's own rule.
_HOURLY_SERIES = frozenset({
    _SWISS_HICP,
    *_PERIOD_ONLY_FRONTIER_SERIES,
    ("Inflation", "Statistics Canada", "v41690973"),
    ("GDP", "Statistics Canada", "v62305752"),
    ("GDP", "BEA", "BEA:T10106-Q:A191RX:YoY"),
    ("Inflation", "ONS", "D7G7"),
    ("Arbeitsmarkt", "ONS", "MGSX/LMS"),
    ("GDP", "ONS", "IHYR/PN2"),
    ("Arbeitsmarkt", "ABS", "LF:M13.3.1599.20.AUS.M"),
    ("GDP", "ABS", "ANA_AGG:M1.GPM.20.AUS.Q"),
    ("Arbeitsmarkt", "BFS (Swiss Labour Force Survey, ILO)", "BFS:ts-x-03.03.01.03b:P:SA:Q"),
    ("GDP", "Cabinet Office ESRI", "ESRI:GDP:Expenditure:Real:SA:2020:YoY"),
})


def requires_hourly_check(factor, observation):
    """A source contract and an explicit flag can each require a shorter deadline."""
    if observation.get("needs_hourly_check") is True:
        return True
    identity = (factor, observation.get("source"), observation.get("series_id"))
    return all(isinstance(part, str) for part in identity) and identity in _HOURLY_SERIES


def _ea21_gdp_observation(observation):
    """Bind the learned quarter floor to the existing original API contract."""
    fields = {"source": "Eurostat", "series_id": "namq_10_gdp:Q.CLV_PCH_SM.SCA.B1GQ.EA21",
              "source_url": "https://ec.europa.eu/eurostat/api/dissemination/statistics/1.0/data/namq_10_gdp",
              "unit": "CLV_PCH_SM", "frequency": "Q", "seasonal_adjustment": "SCA", "geography": "EA21"}
    if any(observation.get(key) != value for key, value in fields.items()):
        return False
    try:
        day = datetime.strptime(observation.get("date"), "%Y-%m-%d").date()
        import calendar
        return (day.month in (3, 6, 9, 12) and day.day == calendar.monthrange(day.year, day.month)[1]
                and observation.get("reference_period") == f"{day.year}-Q{day.month // 3}")
    except (TypeError, ValueError):
        return False


def _release_frontier(factor, candidate):
    """Strict public projection of an already observed release frontier."""
    if not isinstance(candidate, dict):
        return None
    identity = (factor, candidate.get("source"), candidate.get("series_id"))
    due = timestamp(candidate.get("next_due_at"))
    try:
        reference = datetime.strptime(candidate.get("date"), "%Y-%m-%d").date()
        latest = datetime.strptime(candidate.get("latest_date", candidate.get("date")), "%Y-%m-%d").date()
    except (TypeError, ValueError):
        return None
    period_only = identity in _PERIOD_ONLY_FRONTIER_SERIES
    if (identity not in _RELEASE_FRONTIER_SERIES or latest < reference
            or (due is None and not period_only)
            or (candidate.get("next_due_at") is not None and due is None)):
        return None
    precision = candidate.get("next_due_precision")
    if period_only:
        import calendar
        if (any((identity not in _EA21_MONTHLY and day.month not in (3, 6, 9, 12))
                or day.day != calendar.monthrange(day.year, day.month)[1]
                for day in (reference, latest))
                or candidate.get("next_due_at") is not None or precision is not None):
            return None
    return {"source": identity[1], "series_id": identity[2], "date": reference.isoformat(),
            "latest_date": latest.isoformat(),
            "next_due_at": due.isoformat() if due is not None else None,
            "next_due_precision": precision if precision in (
                "official_scheduled_time", "date_only_start_of_NZ_day", "date_only_start_of_AU_day") else None}


# Reader-only support. The collector still uses _release_frontier and
# _RELEASE_FRONTIER_SERIES, so it cannot emit these new public fields.
_READ_FRONTIER_SERIES = {**_RELEASE_FRONTIER_SERIES, _AUD_CPI: "AUD", _SWISS_HICP: "CHF"}


def _read_frontier(factor, candidate):
    if not isinstance(candidate, dict):
        return None
    identity = (factor, candidate.get("source"), candidate.get("series_id"))
    if identity not in (_AUD_CPI, _SWISS_HICP):
        return _release_frontier(factor, candidate)
    import calendar
    try:
        day = datetime.strptime(candidate.get("date"), "%Y-%m-%d").date()
    except (TypeError, ValueError):
        return None
    if (candidate.get("date") != day.isoformat() or candidate.get("latest_date", day.isoformat()) != day.isoformat()
            or candidate.get("next_due_precision") is not None):
        return None
    floor = dict(source=identity[1], series_id=identity[2], date=day.isoformat(),
                 latest_date=day.isoformat(), next_due_at=None, next_due_precision=None)
    if identity == _AUD_CPI:
        if day.day != 1:
            return None
        if candidate.get("next_due_at") is not None:
            due = _strict_stamp(candidate["next_due_at"])
            if due is None or due.second or due.microsecond or due.date() <= day:
                return None
            floor["next_due_at"] = due.isoformat()
    else:
        published = _strict_stamp(candidate.get("published_at"))
        if (day.day != calendar.monthrange(day.year, day.month)[1] or candidate.get("next_due_at") is not None
                or not _swiss_publication(day, published)):
            return None
        floor["published_at"] = published.isoformat()
    return floor


def _observed_frontier(factor, observation):
    if (factor, observation.get("source"), observation.get("series_id")) in _EA21_MONTHLY:
        observation = dict(observation, next_due_at=None, next_due_precision=None)
    return _release_frontier(factor, observation)


_PMI_FIELDS = frozenset("date m_ref s_ref m_last s_last m_src s_src value frequency unit freshness "
                        "source series_id published_at next_due_at needs_hourly_check".split())


def _public_pmi_fields(obs):
    """Reject unprojectable fields before writing and on direct cache reads."""
    for key, value in obs.items():
        if key not in OBS_FIELDS:
            return False
        if value is not None and (key not in _PMI_FIELDS or type(value) not in (str, int, float, bool)):
            return False
    public = public_observation(obs)
    return all(v is None or public.get(k) == v for k, v in obs.items())


def pmi_sources_present(obs):
    """Check sector labels, without treating them as proof of publication rights."""
    missing = {"", "N/A", "NA", "NONE", "UNAVAILABLE", "UNKNOWN", "NULL", "NAN", "-", "—"}
    labels = {key: obs.get(key) for key in ("m_src", "s_src")}
    return (all(type(v) is str and v.strip().upper() not in missing for v in labels.values())
            and _public_pmi_fields(labels))


def _pmi_pair_matches(record, reference, now, currency, batch):
    """Recheck the stored pair independently of the collector and any cached total."""
    obs = record["observation"]
    month = reference.date().isoformat()
    checked = timestamp(record.get("checked_at"))
    if (not _public_pmi_fields(obs) or reference.day != 1
            or any(obs.get(key) != month for key in ("date", "m_ref", "s_ref"))
            or obs.get("frequency") != "monthly" or obs.get("unit") != "index"
            or checked is None or checked > now or reference > checked):
        return False
    status = record.get("freshness")
    if (status not in ("FRESH", "AGING") or obs.get("freshness") not in (None, status)
            or current_freshness(record, checked, "PMI") != status
            or current_freshness(record, now, "PMI") not in ("FRESH", "AGING")):
        return False
    # A month-end freshness badge does not establish a completed local month.
    # Recheck the same boundary for a cached publication and its confirmation.
    from pair_comparison import release_day
    try:
        if release_day(currency, checked).replace(day=1) <= reference.date():
            return False
        if batch is not None:
            completed = timestamp(batch.get("completed_at"))
            if completed is None or not checked <= completed <= now:
                return False
        if record.get("published_at") is not None or obs.get("published_at") is not None:
            published = timestamp(obs.get("published_at"))
            if (published is None or published != timestamp(record.get("published_at"))
                    or published > checked or release_day(currency, published).replace(day=1) <= reference.date()):
                return False
    except (KeyError, TypeError, AttributeError, ValueError, OverflowError):
        return False
    if not pmi_sources_present(obs):
        return False
    m, s, mean = (obs.get(k) for k in ("m_last", "s_last", "value"))
    if (any(type(v) not in (int, float) or not 0 < v <= 100 for v in (m, s, mean))
            or type(record.get("score")) not in (int, float)):
        return False
    expected = (m + s) / 2
    return (math.isclose(mean, expected, rel_tol=0., abs_tol=1e-10)
            and _score_matches(record, (expected - 50.) * 10.))


def build_record(factor, score, observation, freshness, checked_at, previous=None, validation="VALID", reason=None, *, currency=None):
    """Keep release knowledge independent of unsuccessful observation checks."""
    if factor == "PMI":
        checked = timestamp(checked_at)
        if checked is None:
            raise ValueError("UTC_CHECK_TIME_REQUIRED")
        hold = publication_hold(currency, factor)
        blocked = _blocked_record(factor, hold or "PMI-Paar nicht bestätigt", checked_at)
        if hold or not isinstance(observation, dict):
            return blocked
        if validation == "SOURCE_UNAVAILABLE":
            # Only a pure transport outage can reuse an eligible pair. Even
            # a single new component, source or period invalidates fallback.
            defaults = {"frequency": "monthly", "unit": "index"}
            if (score is not None or any(v is not None and v != defaults.get(k) for k, v in observation.items())
                    or not eligible(previous, checked, factor=factor, currency=currency)[0]):
                return blocked
        else:
            observation = dict(observation)
            if (validation != "VALID" or type(score) not in (int, float)
                    or freshness not in ("FRESH", "AGING")
                    or any(observation.pop(k, freshness) != freshness for k in ("m_freshness", "s_freshness"))
                    or not _public_pmi_fields(observation)):
                return blocked
        record = _build_record(factor, score, observation, freshness, checked_at, previous, validation)
        record.pop("reason", None)
        return record if eligible(record, checked, factor=factor, currency=currency)[0] else blocked
    record = _build_record(factor, score, observation, freshness, checked_at,
                           previous, validation, reason)
    # Reject an unrepresentable source quote locally, before a VALID claim
    # could cause the receiving snapshot validator to reject the whole batch.
    if (factor == "Geldpolitik" and currency in _YIELD_SERIES and record.get("validation") == "VALID"
            and not _bond_rate(currency, record["observation"].get("yield_2y"))):
        return _blocked_record(factor, "Tägliche 2J-Rendite und Quellenangaben nicht bestätigt", checked_at)
    frontier = None
    if isinstance(previous, dict):
        frontier = _release_frontier(factor, previous.get("release_frontier"))
        if frontier is None:
            # Upgrade a legacy valid record without changing its timestamps.
            old = previous.get("observation")
            if previous.get("validation") == "VALID" and isinstance(old, dict):
                old = dict(old)
                dues = [timestamp(value) for value in
                        (previous.get("next_due_at"), old.get("next_due_at"))]
                known = min((value for value in dues if value is not None), default=None)
                old_identity = (factor, old.get("source"), old.get("series_id"))
                old_checked = timestamp(previous.get("checked_at"))
                qualified_period = (old_identity in _PERIOD_ONLY_FRONTIER_SERIES
                                    and old_checked is not None
                                    and old_checked <= timestamp(checked_at)
                                    and (old_identity not in _EA21_MONTHLY or
                                         _ea21_monthly_contract(previous, old_identity, strict=True))
                                    and eligible(previous, old_checked, factor=factor,
                                                 currency=_RELEASE_FRONTIER_SERIES[old_identity])[0])
                if (known is not None and old_identity not in _PERIOD_ONLY_FRONTIER_SERIES) or qualified_period:
                    old["next_due_at"] = known.isoformat() if known is not None else None
                    frontier = _observed_frontier(factor, old)
    current = record.get("observation", {})
    identity = (factor, current.get("source"), current.get("series_id"))
    checked = timestamp(checked_at)
    valid = (record.get("validation") == "VALID"
             and identity in _RELEASE_FRONTIER_SERIES
             and (identity not in _EA21_MONTHLY or _ea21_monthly_contract(record, identity, strict=True))
             and eligible(record, checked, factor=factor,
                          currency=_RELEASE_FRONTIER_SERIES[identity])[0])
    if frontier is not None:
        old_identity = (factor, frontier["source"], frontier["series_id"])
        # A successor satisfies the old deadline, but never erases its period floor.
        if valid and identity == old_identity and current["date"] > frontier["date"]:
            latest = max(frontier["latest_date"], current["date"])
            if current["date"] >= frontier["latest_date"]:
                frontier = _observed_frontier(factor, current) or frontier
            frontier["latest_date"] = latest
        elif (record.get("validation") == "VALID" and identity == old_identity
              and identity not in _PERIOD_ONLY_FRONTIER_SERIES):
            due = timestamp(current.get("next_due_at"))
            known = timestamp(frontier["next_due_at"])
            if known is not None and (current.get("next_due_at") is None or (due is not None and due > known)):
                current = dict(current)
                current.update(next_due_at=frontier["next_due_at"],
                               next_due_precision=frontier["next_due_precision"],
                               needs_hourly_check=True)
                record.update(observation=current, next_due_at=frontier["next_due_at"])
            elif due is not None and (known is None or due < known):
                latest = frontier["latest_date"]
                frontier = _release_frontier(factor, current)
                frontier["latest_date"] = max(latest, frontier["latest_date"])
    elif valid:
        frontier = _observed_frontier(factor, current)
    if frontier is not None:
        record["release_frontier"] = frontier
    return record


def _build_record(factor, score, observation, freshness, checked_at, previous=None, validation="VALID", reason=None):
    checked = timestamp(checked_at)
    if checked is None:
        raise ValueError("UTC_CHECK_TIME_REQUIRED")
    valid_score = number(score)
    # An unsuccessful check must not advance the last good check timestamp.
    if valid_score is None or validation != "VALID":
        prior_observation = previous.get("observation", {}) if isinstance(previous, dict) else {}
        prior_observation = prior_observation if isinstance(prior_observation, dict) else {}
        prior_score = number(previous.get("score")) if isinstance(previous, dict) else None
        newly_observed = ((valid_score is not None and
                           (valid_score != prior_score or observation.get("date") is None or
                            any(observation.get(key) != prior_observation.get(key)
                                for key in ("series_id", "source")))) or
                          (observation.get("date") is not None and
                           observation.get("date") != prior_observation.get("date")) or
                          any(number(observation.get(key)) is not None and
                              number(observation.get(key)) != number(prior_observation.get(key))
                              for key in ("value", "policy_rate", "yield_2y")))
        if (isinstance(previous, dict) and previous.get("validation") == "VALID"
                and number(previous.get("score")) is not None
                and validation == "SOURCE_UNAVAILABLE" and not newly_observed):
            record = {key: copy.deepcopy(previous.get(key)) for key in
                      ("factor", "score", "validation", "reason", "freshness", "checked_at", "published_at", "next_due_at", "expires_at")}
            record["observation"] = public_observation(previous.get("observation", {}))
            record["last_error"] = "SOURCE_UNAVAILABLE"
            record["last_attempt_at"] = checked_at
            return record
        # A missing score alone does not prove a transport outage. In
        # particular, a disappeared 2Y yield or a swallowed parser error must
        # revoke the old score instead of being relabelled SOURCE_UNAVAILABLE.
        return {"score": None, "validation": "UNVERIFIED" if validation == "VALID" or newly_observed else validation,
                "reason": "Neu beobachteter Wert oder Referenzperiode ungeprüft" if newly_observed and validation == "SOURCE_UNAVAILABLE"
                          else reason or "Daten fehlen oder Berechnung nicht bestätigt",
                "last_attempt_at": checked_at, "observation": public_observation(observation)}
    observed = observation.get("date")
    try:
        # Source parsers provide ISO reference dates. Preserve their semantics.
        reference = datetime.fromisoformat(str(observed)[:10]).replace(tzinfo=timezone.utc)
    except (TypeError, ValueError):
        return {"score": None, "validation": "UNVERIFIED", "reason": "Referenzperiode nicht eindeutig",
                "observation": public_observation(observation), "last_attempt_at": checked_at}
    if reference > checked:
        return {"score": None, "validation": "FAILED", "reason": "Zukünftige Referenzperiode"}
    # Match the existing maximum ages, and never extend them with a fetch.
    if factor in ("Inflation", "Arbeitsmarkt", "PMI"):
        import calendar
        reference = reference.replace(day=calendar.monthrange(reference.year, reference.month)[1])
    max_days = 15 if factor == "Geldpolitik" else 180 if factor == "GDP" or observation.get("frequency") == "quarterly" else 90
    freshness = "AGING" if "AGING" in str(freshness) else "FRESH" if "FRESH" in str(freshness) else "UNAVAILABLE"
    return {"factor": factor, "score": valid_score, "validation": "VALID", "freshness": freshness,
            "checked_at": checked_at, "last_attempt_at": checked_at,
            "published_at": observation.get("published_at"),
            "next_due_at": observation.get("next_due_at"),
            "expires_at": (reference + timedelta(days=max_days)).isoformat(),
            "observation": public_observation(observation)}


def record_not_due(record, currency, factor, now):
    """Reuse only qualified observations with a known future release deadline."""
    if not isinstance(record, dict) or publication_hold(currency, factor):
        return False
    observation = record.get("observation")
    if not isinstance(observation, dict) or requires_hourly_check(factor, observation):
        return False
    due = timestamp(record.get("next_due_at"))
    return due is not None and due > now and eligible(record, now, factor=factor, currency=currency)[0]


def _fred_raw_for_bls(app, factor, observation, period):
    """Read the original FRED index for CPI; its pc1 score stays untouched."""
    from official_bls import BlsInvalid, _raw_decimal
    try:
        observed = datetime.strptime(str(observation.get("date"))[:10], "%Y-%m-%d")
    except (TypeError, ValueError) as exc:
        raise BlsInvalid("BLS_FRED_PERIOD_MISMATCH") from exc
    if observed.strftime("%Y-%m") != period:
        raise BlsInvalid("BLS_FRED_PERIOD_MISMATCH")
    if factor == "Arbeitsmarkt":
        if observation.get("source") != "FRED":
            raise BlsInvalid("BLS_FRED_SOURCE_INVALID")
        return str(_raw_decimal(observation.get("value")))
    if observation.get("source") != "FRED / BLS" or not app.FRED_KEY:
        raise BlsInvalid("BLS_FRED_SOURCE_INVALID")
    frame, _, is_live = app.get_fred_data("CPIAUCNS", app.FRED_KEY, propagate_transport=True)
    if is_live is not True or frame is None or not hasattr(frame, "columns") or not {"date", "value"}.issubset(frame.columns):
        raise BlsInvalid("BLS_FRED_RAW_UNAVAILABLE")
    matches = [(date, value) for date, value in zip(frame["date"], frame["value"])
               if str(date)[:7] == period]
    if len(matches) != 1:
        raise BlsInvalid("BLS_FRED_RAW_PERIOD_INVALID")
    return str(_raw_decimal(matches[0][1]))


def _blocked_record(factor, reason, attempted_at):
    return {"factor": factor, "score": None, "validation": "UNVERIFIED",
            "reason": reason, "last_attempt_at": attempted_at, "observation": {}}


# A failed update may retain a confirmed observation day, never a new
# publication time. Both Treasury transports represent the same instrument.
_YIELD_SERIES = {
    "USD": ("US Treasury nominal 2Y constant maturity", "BC_2YEAR (FRED equivalent DGS2)"),
    "EUR": ("Bundesbank (Germany 2Y benchmark; BBSSY.D.REN.EUR.A610.000000WT0202.A)",
            "BBSSY.D.REN.EUR.A610.000000WT0202.A"),
    "JPY": ("Japan MOF 2Y constant maturity", "2Y"),
}


def _yield_frontier(currency, day, now):
    from official_yields import possible_yield_day
    if currency not in _YIELD_SERIES or not isinstance(day, str):
        return None
    try:
        observed = datetime.strptime(day, "%Y-%m-%d").date()
    except ValueError:
        return None
    if day != observed.isoformat() or observed > now.date() or not possible_yield_day(currency, observed):
        return None
    source, series = _YIELD_SERIES[currency]
    return dict(source=source, series_id=series, date=day, latest_date=day,
                next_due_at=None, next_due_precision=None)


def _protect_yield_day(currency, record, prior, checked_at):
    """Do not certify a partial feed that lost a previously confirmed trading day."""
    if currency not in _YIELD_SERIES or not isinstance(prior, dict):
        return record
    now = timestamp(checked_at)
    old = prior.get("observation")
    if prior.get("validation") == "VALID":
        checked = timestamp(prior.get("checked_at"))
        if (checked is None or checked > now or not isinstance(old, dict)
                or not _source_record_check(prior, checked, "Geldpolitik", currency, None, prior_day=True)[0]):
            return record
        # A legacy rate outside the display grid can still veto a rollback.
        # Only its date survives. It never becomes an eligible observation.
        floor = _yield_frontier(currency, old["date"], checked)
    else:
        saved = prior.get("release_frontier")
        if not isinstance(saved, dict) or prior.get("score") is not None:
            return record
        floor = _yield_frontier(currency, saved.get("date"), now)
        if saved != floor:
            return record
    if floor is None:
        return record
    if record.get("validation") == "VALID":
        current = record["observation"]
        if (_supported_2y(currency, current) and _monetary_score_matches(record)
                and current["date"] >= floor["date"]):
            return record
        record = _blocked_record("Geldpolitik", "2J-Rendite älter als der letzte bestätigte Handelstag oder ungeprüft",
                                 checked_at)
    record["release_frontier"] = floor
    return record


def _treasury_dispute(record, now):
    """Validate a conflict marker. It holds a day and maturities, never quotes."""
    marker = record.get("treasury_conflict")
    if not isinstance(marker, dict) or set(marker) != {"date", "tenors"}:
        return None
    years = marker["tenors"]
    if (not _yield_frontier("USD", marker["date"], now)
            or not isinstance(years, list) or not years or len(years) > 3
            or any(type(y) is not int or y not in (2, 5, 10) for y in years)
            or years != sorted(set(years))):
        return None
    obs = record.get("observation")
    if not isinstance(obs, dict):
        return None
    if record.get("validation") == "VALID":
        if (2 in years or obs.get("date") != marker["date"] or not _verified_2y("USD", obs)
                or any(f"yield_{y}y" in obs or f"yield_{y}y_id" in obs for y in years)):
            return None
    elif (record.get("score") is not None or obs
          or record.get("release_frontier") != _yield_frontier("USD", marker["date"], now)):
        return None
    return marker


def _treasury_comparison(obs):
    """Compare only official same-day quotes, independently of policy checks."""
    from official_yields import TREASURY_TEXTVIEW_URL, TREASURY_XML_URL
    if not isinstance(obs, dict):
        return None
    urls = {TREASURY_XML_URL + "?data=daily_treasury_yield_curve": "XML",
            TREASURY_TEXTVIEW_URL + "?type=daily_treasury_yield_curve": "TextView"}
    url = obs.get("source_url")
    if (not isinstance(url, str) or url not in urls or number(obs.get("yield_2y")) is None
            or not isinstance(obs.get("date"), str)):
        return None
    values = {"yield_2y": obs["yield_2y"], **_nominal_curve("USD", obs)}
    # Retain equality information across failed runs, never a fallback value.
    return {"date": obs["date"], "format": urls[url],
            **{key: hashlib.sha256(float(value).hex().encode()).hexdigest()
               for key, value in values.items() if key in ("yield_2y", "yield_5y", "yield_10y")}}


def _valid_treasury_comparison(record, now):
    check = record.get("treasury_comparison")
    if (not isinstance(check, dict) or set(check) - {"date", "format", "yield_2y", "yield_5y", "yield_10y"}
            or check.get("format") not in ("XML", "TextView") or "yield_2y" not in check
            or "treasury_conflict" in record or record.get("validation") == "VALID"
            or record.get("score") is not None):
        return False
    floor = _yield_frontier("USD", check.get("date"), now)
    return (floor is not None and record.get("release_frontier") == floor
            and all(isinstance(check[key], str) and re.fullmatch(r"[a-f0-9]{64}", check[key])
                    for key in check if key.startswith("yield_")))


def _protect_treasury_quotes(record, prior, checked_at, incoming):
    """A repeated fallback format is not an independent confirmation.

    Keep a conflicting tenor off the dashboard for the disputed day. On a
    failed fetch retain the day but never give the old quote a new deadline.
    """
    if not isinstance(prior, dict):
        return record
    now = timestamp(checked_at)
    marker = _treasury_dispute(prior, now)
    old = (prior["treasury_comparison"] if _valid_treasury_comparison(prior, now)
           else _treasury_comparison(prior.get("observation")))
    obs = record.get("observation")
    verified = (record.get("validation") == "VALID" and isinstance(obs, dict)
                and _supported_2y("USD", obs) and _monetary_score_matches(record))
    if marker and verified and obs["date"] > marker["date"]:
        return record
    years = set(marker["tenors"]) if marker else set()
    # The collector normally adds the unit only after the policy check passes.
    quote = {"unit": "percent per annum", **incoming}
    current = (_treasury_comparison(quote) if _supported_2y("USD", quote)
               and _yield_frontier("USD", quote.get("date"), now) else None)
    if old and current and old["date"] == current["date"] and old["format"] != current["format"]:
        for year in (2, 5, 10):
            key = f"yield_{year}y"
            if key in old and key in current and old[key] != current[key]:
                years.add(year)
    if not years:
        if old and not verified:
            candidate = dict(record, treasury_comparison=old)
            if _valid_treasury_comparison(candidate, now):
                return candidate
        return record
    day = marker["date"] if marker else current["date"]
    if 2 in years or not verified or obs["date"] != day:
        reason = ("Amtliche Treasury-Ausgaben widersprechen sich für denselben Tag" if 2 in years
                  else "Zweijahresrendite nicht bestätigt. Weitere Laufzeiten widersprüchlich.")
        record = _blocked_record("Geldpolitik", reason, checked_at)
        record["release_frontier"] = _yield_frontier("USD", day, now)
    else:
        for year in years:
            obs.pop(f"yield_{year}y", None)
            obs.pop(f"yield_{year}y_id", None)
        if "yield_5y" not in obs and "yield_10y" not in obs:
            obs.pop("curve_date", None)
    record["treasury_conflict"] = {"date": day, "tenors": sorted(years)}
    return record


def collect(app, path=PATH):
    """One cold collector run; only individually qualified observations publish."""
    from source_contracts import validate_fred_metadata
    from official_bls import BlsInvalid, REPORTS, _raw_decimal, fetch_release_state
    from provider_transport import CollectorTransport
    session = app.requests if isinstance(getattr(app, "requests", None), CollectorTransport) else http
    previous = load(path)
    last_clock = None

    def checked_clock():
        nonlocal last_clock
        instant = _check_instant(now_utc())
        if instant is None or (last_clock is not None and instant < last_clock):
            raise ValueError("INVALID_COLLECTION_CLOCK")
        if isinstance(session, CollectorTransport):
            # A decision document or yield reply may have been received after
            # the previous collector sample. Never save a batch before it.
            if session.rate_clock_floor is not None and instant < session.rate_clock_floor:
                raise ValueError("INVALID_COLLECTION_CLOCK")
            session.rate_clock_floor = instant
        last_clock = instant
        return instant

    # This deployment can read the successor format but cannot preserve
    # its locks while collecting. Stop before any source read or checkpoint.
    if any({"release_frontier", "pending_hicp_asset", "excluded_hicp_asset", "unresolved_hicp"}
           .intersection(previous.get("currencies", {}).get(code, {}).get("Inflation", {}))
           for code in ("AUD", "CHF")):
        raise RuntimeError("NEW_RELEASE_STATE_REQUIRES_UPDATED_COLLECTOR")
    checked_at = checked_clock().isoformat()
    data = {"model_version": MODEL, "last_attempt_at": checked_at, "currencies": {}}
    metadata = {}
    durable = isinstance(session, CollectorTransport) and session.durable
    operational = copy.deepcopy(previous)
    operational.setdefault("model_version", MODEL)
    merge_bls_attempts(operational, read_bls_attempts(path) if durable else {})
    merge_bls_attempts(data, operational)

    def record_bls_attempt(factor, kind, reserved, at):
        nonlocal operational
        staged = copy.deepcopy(operational)
        reservation = staged["bls_" + kind + "_reservations"]
        if reserved:
            reservation[factor] = at.isoformat()
        else:
            staged["bls_" + kind + "_attempts"][factor] = at.isoformat()
            if timestamp(reservation.get(factor)) == at:
                reservation.pop(factor, None)
        try:
            # Keep the old completed batch and checked observations exactly as
            # they are. A reservation is never a completed/verified dataset.
            save(staged, path)
        except (OSError, ValueError, TypeError):
            raise http.RequestException("BLS_ATTEMPT_PERSISTENCE_FAILED") from None
        operational = staged
        for field in BLS_ATTEMPT_FIELDS:
            data[field] = copy.deepcopy(staged[field])

    data["bls_provider_status"] = {}
    prior_release_states = previous.get("bls_release_states", {})
    prior_release_states = prior_release_states if isinstance(prior_release_states, dict) else {}
    data["bls_release_states"] = {}
    bls_states = {}
    for factor in REPORTS if "USD" in CURRENCIES else ():
        if factor not in FACTORS:
            continue
        prior = previous.get("currencies", {}).get("USD", {}).get(factor, {})
        prior = prior if isinstance(prior, dict) else {}
        prior_obs = prior.get("observation", {})
        prior_obs = prior_obs if isinstance(prior_obs, dict) else {}
        verified_state = prior_release_states.get(factor)
        verified_state = verified_state if isinstance(verified_state, dict) else {}
        confirmed_period = verified_state.get("period") or (prior_obs.get("bls_release_period")
            if prior.get("validation") == "VALID" else None)
        previous_state = (verified_state if verified_state else
            {"period": confirmed_period, "embargo_ends_at": _bls_embargo(prior_obs, prior.get("published_at")),
             "next_due_at": prior.get("next_due_at"), "release_url": prior_obs.get("bls_release_url"),
             "proof_source": prior_obs.get("bls_proof_source")})
        diagnostic = {}
        last_pdf, pdf_blocked = _bls_budget_marker(data, "pdf", factor, timestamp(checked_at))
        last_api, api_blocked = _bls_budget_marker(data, "api", factor, timestamp(checked_at))
        try:
            state = fetch_release_state(
                factor, session=session,
                now=timestamp(checked_at), previous_state=previous_state,
                last_pdf_attempt=last_pdf, last_api_attempt=last_api,
                pdf_budget_blocked=pdf_blocked, api_budget_blocked=api_blocked,
                diagnostics=diagnostic,
                attempt_recorder=(lambda kind, reserved, at: record_bls_attempt(factor, kind, reserved, at))
                                 if durable else None)
            bls_states[factor] = {"state": state}
            data["bls_provider_status"][factor] = {
                "dol": diagnostic.get("pdf_status", "NOT_REQUESTED"),
                "bls_pdf": diagnostic.get("bls_pdf_status", "NOT_REQUESTED"),
                "api_v1": diagnostic.get("api_status", "NOT_REQUESTED"),
                "proof": state.get("proof_source", "DOL_PDF")}
            if state.get("proof_source") != "BLS_API_V1":
                data["bls_release_states"][factor] = state
        except http.exceptions.RequestException as error:
            temporary = temporary_source_outage(error) or error.args == ("PROVIDER_COOLDOWN",)
            prior_due = timestamp(prior.get("next_due_at"))
            due_or_unknown = (prior.get("validation") == "VALID" and
                              prior_due is not None and timestamp(checked_at) >= prior_due)
            unknown_due = prior.get("validation") == "VALID" and prior_due is None
            bls_states[factor] = {
                "validation": "SOURCE_UNAVAILABLE" if temporary and not (due_or_unknown or unknown_due) else "UNVERIFIED",
                "reason": ("BLS-Folgeausgabe fällig; amtliche Veröffentlichung nicht bestätigt"
                           if due_or_unknown else "BLS-Termin/Beleg unbekannt"
                           if unknown_due else "BLS-Veröffentlichungsquelle vorübergehend nicht erreichbar"
                           if temporary else "BLS-Veröffentlichungsquelle nicht bestätigt"),
            }
            data["bls_provider_status"][factor] = {
                "dol": diagnostic.get("pdf_status", "TRANSPORT_ERROR"),
                "bls_pdf": diagnostic.get("bls_pdf_status", "NOT_REQUESTED"),
                "api_v1": diagnostic.get("api_status", "NOT_REQUESTED"), "proof": "UNVERIFIED"}
        except (BlsInvalid, ValueError, TypeError, KeyError) as error:
            reason = {
                "BLS_PDF_RELEASE_DATE_UNKNOWN": "Amtlicher BLS-Veröffentlichungstermin für die aktuelle Ausgabe unbekannt",
                "BLS_PDF_RELEASE_NOT_CURRENT": "Aktuelle amtliche BLS-Ausgabe nicht bestätigt",
                "BLS_PDF_RECHECK_COOLDOWN": "Nächste amtliche BLS-Ausgabe wird innerhalb einer Stunde erneut geprüft",
                "BLS_PDF_ATTEMPT_STATE_INVALID": "BLS-PDF-Versuchsmarke ungültig",
                "BLS_API_WAIT_24H": "BLS-API-Fallback erst 24 Stunden nach geplantem Termin zulässig",
                "BLS_API_DAILY_LIMIT": "BLS-API-Tageslimit für diesen Faktor erreicht",
                "BLS_API_ATTEMPT_STATE_INVALID": "BLS-API-Versuchszähler ungültig",
                "BLS_API_SCHEDULE_UNKNOWN": "BLS-Termin/Beleg unbekannt",
                "BLS_API_PERIOD_MISMATCH": "BLS-API-Referenzperiode entspricht nicht dem Kalender",
            }.get(str(error), "BLS-Kalender oder veröffentlichte Ausgabe nicht eindeutig")
            bls_states[factor] = {"validation": "UNVERIFIED", "reason": reason}
            data["bls_provider_status"][factor] = {
                "dol": diagnostic.get("pdf_status", "NOT_REQUESTED"),
                "bls_pdf": diagnostic.get("bls_pdf_status", "NOT_REQUESTED"),
                "api_v1": diagnostic.get("api_status", "NOT_REQUESTED"),
                "proof": str(error) if isinstance(error, BlsInvalid) else "BLS_ERROR"}
        finally:
            if diagnostic.get("pdf_attempted") and not durable:
                data["bls_pdf_attempts"][factor] = checked_at
            if diagnostic.get("api_attempted") and not durable:
                data["bls_api_attempts"][factor] = checked_at
            if factor not in data["bls_release_states"] and verified_state:
                data["bls_release_states"][factor] = verified_state

    def fred_contract(series, category):
        if not series:
            return False
        if not app.FRED_KEY:
            return False
        try:
            if series not in metadata:
                response = app.requests.get("https://api.stlouisfed.org/fred/series",
                    params={"series_id": series, "api_key": app.FRED_KEY, "file_type": "json"}, timeout=12)
                response.raise_for_status()
                metadata[series] = response.json()
        except (ValueError, TypeError):
            # Invalid JSON is a contract failure, not a confirmed transport outage.
            return False
        except http.exceptions.RequestException as error:
            return None if temporary_source_outage(error) else False
        except Exception:
            return False
        # A transport failure cannot prove a definition conflict.
        return validate_fred_metadata(metadata[series], series, category)

    for currency in CURRENCIES:
        prior_records = previous.get("currencies", {}).get(currency, {})
        prior_records = prior_records if isinstance(prior_records, dict) else {}
        retained = {}
        for factor in FACTORS:
            prior = prior_records.get(factor)
            if not record_not_due(prior, currency, factor, checked_clock()):
                continue
            if currency == "USD" and factor in bls_states:
                check = bls_states[factor]
                state = check.get("state")
                if state is not None:
                    prior_obs = prior.get("observation", {})
                    if (prior_obs.get("bls_release_period") != state["period"]
                            or prior.get("next_due_at") != state["next_due_at"]):
                        continue
                elif check["validation"] != "SOURCE_UNAVAILABLE":
                    continue
            retained[factor] = copy.deepcopy(prior)
        requested = tuple(factor for factor in FACTORS
                          if factor not in retained and not publication_hold(currency, factor))
        raw = app.compute_currency_details(currency, include_context=False,
                                          factors_to_refresh=requested) if requested else {}
        data["currencies"][currency] = {}
        for factor in FACTORS:
            rights_hold = publication_hold(currency, factor)
            if rights_hold:
                data["currencies"][currency][factor] = _blocked_record(factor, rights_hold, checked_at)
                continue
            if factor in retained:
                # Keep every timestamp and status exactly as last verified.
                data["currencies"][currency][factor] = retained[factor]
                continue
            observation = dict(raw.get("_observations", {}).get(factor, {}))
            if observation.get("date") is not None:
                observation["date"] = str(observation["date"])[:10]
            observation.setdefault("published_at", None)
            observation.setdefault("frequency", "daily" if factor == "Geldpolitik" else "quarterly" if factor == "GDP" or (factor == "Inflation" and currency == "NZD") else "monthly")
            validation = observation.pop("_validation", "VALID")
            reason = observation.pop("_reason", None)
            if currency == "USD" and factor in bls_states:
                check = bls_states[factor]
                state = check.get("state")
                old = prior_records.get(factor, {})
                old_obs = old.get("observation", {}) if isinstance(old, dict) else {}
                old_obs = old_obs if isinstance(old_obs, dict) else {}
                if state is None:
                    validation, reason = check["validation"], check["reason"]
                elif old_obs.get("bls_release_period") not in (None, state["period"]) and validation == "SOURCE_UNAVAILABLE":
                    validation, reason = "UNVERIFIED", "Neuere amtliche BLS-Referenzperiode veröffentlicht"
                elif observation.get("date") is not None:
                    observed_period = str(observation["date"])[:7]
                    expected_series = REPORTS[factor]["series_id"]
                    if (observation.get("series_id") != expected_series
                            or observed_period != state["period"]):
                        validation, reason = "UNVERIFIED", "FRED-Periode entspricht nicht der neuesten amtlichen BLS-Ausgabe"
                    elif state.get("proof_source") == "BLS_API_V1":
                        try:
                            fred_raw = _fred_raw_for_bls(app, factor, observation, state["period"])
                            if _raw_decimal(fred_raw) != _raw_decimal(state["raw_value"]):
                                raise BlsInvalid("BLS_FRED_RAW_MISMATCH")
                        except (BlsInvalid, http.exceptions.RequestException, ValueError, TypeError):
                            validation, reason = "UNVERIFIED", "BLS- und FRED-Rohwert für denselben Monat nicht bestätigt"
                            data["bls_provider_status"][factor]["proof"] = "BLS_FRED_RAW_MISMATCH_OR_UNAVAILABLE"
                        else:
                            state["fred_raw_value"] = fred_raw
                            data["bls_release_states"][factor] = state
                            observation.update(bls_release_period=state["period"],
                                               bls_release_url=state["release_url"],
                                               bls_embargo_ends_at=state["embargo_ends_at"],
                                               bls_proof_source="BLS_API_V1",
                                               bls_first_observed_at=state["first_observed_at"],
                                               bls_api_raw_value=state["raw_value"],
                                               bls_fred_raw_value=fred_raw,
                                               published_at=state["first_observed_at"],
                                               next_due_at=state["next_due_at"],
                                               provider_status="BLS API v1; FRED-Rohwert abgeglichen",
                                               publication_basis="Amtliche BLS-API-v1-Beobachtung erstmals beim Abruf gesehen; Kalendertermin ist keine tatsächliche Veröffentlichungszeit")
                    else:
                        observation.update(bls_release_period=state["period"],
                                           bls_release_url=state.get("release_url"),
                                           bls_embargo_ends_at=state["embargo_ends_at"],
                                           bls_proof_source=state.get("proof_source", "DOL_PDF"),
                                           published_at=state["embargo_ends_at"],
                                           next_due_at=state["next_due_at"],
                                           provider_status="Amtlicher BLS-PDF-Veröffentlichungsbeleg" if state.get("proof_source") == "BLS_PDF" else "Amtlicher DOL-PDF-Veröffentlichungsbeleg",
                                           publication_basis="Amtliche DOL/BLS-Mitteilung: Berichtsmonat, Embargo-Ende als früheste Freigabe und geplanter Folgetermin; tatsächliche Verfügbarkeit erst bei Prüfung bestätigt")
                    if checked_clock() >= timestamp(state["next_due_at"]):
                        validation, reason = "UNVERIFIED", "Neue BLS-Veröffentlichung fällig; Folgeperiode nicht bestätigt"
            if factor in ("Arbeitsmarkt", "GDP") and currency not in ("EUR", "GBP") and not (factor == "Arbeitsmarkt" and currency in ("CHF", "NZD", "JPY", "CAD")) and currency not in ("AUD", "JPY", "CAD") and not (factor == "GDP" and currency in ("CHF", "USD", "NZD")):
                contract = fred_contract(observation.get("series_id"), factor)
                if contract is not True:
                    validation = "SOURCE_UNAVAILABLE" if contract is None and validation == "VALID" and number(raw.get(factor)) is not None else "UNVERIFIED"
                    reason = "Metadatenquelle vorübergehend nicht erreichbar" if validation == "SOURCE_UNAVAILABLE" else "Amtliche Daten oder Serien-Metadaten nicht bestätigt"
            elif factor == "Inflation" and currency == "USD":
                contract = fred_contract("CPIAUCNS", factor)
                if contract is not True:
                    validation = "SOURCE_UNAVAILABLE" if contract is None and validation == "VALID" and number(raw.get(factor)) is not None else "UNVERIFIED"
                    reason = "CPI-Metadatenquelle vorübergehend nicht erreichbar" if validation == "SOURCE_UNAVAILABLE" else "CPI-Rohdaten oder Metadaten nicht bestätigt"
            elif factor == "Geldpolitik":
                source = observation.get("source") or ""
                if "EODHD" in source:
                    validation, reason = "UNVERIFIED", "Aktualität der gespeicherten Rendite nicht erneut bestätigt"
                elif currency == "USD" and source.startswith("US Treasury"):
                    if source.endswith("SOURCE_CONFLICT"):
                        validation, reason = "UNVERIFIED", _TREASURY_UNVERIFIED
                    elif source.endswith("SOURCE_UNAVAILABLE"):
                        validation, reason = "SOURCE_UNAVAILABLE", "Treasury-Quelle vorübergehend nicht erreichbar"
                elif currency == "USD":
                    contract = fred_contract("DGS2", factor)
                    if contract is not True:
                        validation = "SOURCE_UNAVAILABLE" if contract is None and validation == "VALID" and number(raw.get(factor)) is not None else "UNVERIFIED"
                        reason = "Rendite-Metadatenquelle vorübergehend nicht erreichbar" if validation == "SOURCE_UNAVAILABLE" else "Rendite-Rohdaten oder Metadaten nicht bestätigt"
                # The cached policy proof keeps its own clock; a yield refresh cannot extend it.
                policy = app.get_verified_policy_rate(currency)
                proofs = policy.get("verification_evidence", [])
                deadlines = [timestamp(p.get("valid_until")) for p in proofs
                             if isinstance(p, dict) and "valid_until" in p] if isinstance(proofs, list) else []
                existing_due = timestamp(observation.get("next_due_at"))
                if observation.get("next_due_at") is not None and existing_due is None:
                    validation, reason = "UNVERIFIED", "Ungültige Leitzins-Ablaufgrenze"
                if any(d is None for d in deadlines):
                    validation, reason = "UNVERIFIED", "Ungültige Leitzins-Ablaufgrenze"
                if not app.policy_rate_is_usable(policy):
                    validation, reason = "UNVERIFIED", "Leitzins-Belege ungültig oder angekündigter Zinswechsel fällig"
                verified = policy.get("verification_timestamp") or policy.get("verified_at")
                if verified is None:
                    verified = policy.get("last_verified_at")
                verified_at = timestamp(verified)
                policy_now = checked_clock()
                if verified_at is None or verified_at > policy_now or policy_now - verified_at >= timedelta(hours=1):
                    validation, reason = "UNVERIFIED", "Aktuelle Leitzinsprüfung fehlt"
                else:
                    observation["policy_verified_at"] = verified_at.isoformat()
                    limits = [verified_at + timedelta(hours=1)]
                    limits.extend(d for d in deadlines if d is not None)
                    if existing_due is not None:
                        limits.append(existing_due)
                    observation["next_due_at"] = min(limits).isoformat()
                    observation["needs_hourly_check"] = True
                if currency == "NZD" and os.environ.get("FX_RBNZ_AUTOMATION_APPROVED") != "1":
                    validation, reason = "UNVERIFIED", _RBNZ_HOLD
                elif validation == "VALID" and number(observation.get("yield_2y")) is None:
                    reason = "Keine aktuell geprüfte 2J-Rendite mit passender Definition verfügbar"
            if validation == "VALID":
                observation.setdefault("unit", "percent per annum" if factor == "Geldpolitik"
                                       else "percent YoY" if factor in ("Inflation", "GDP")
                                       else "index" if factor == "PMI" else "percent of labour force")
                if factor in ("Arbeitsmarkt", "GDP"):
                    observation.setdefault("seasonal_adjustment", "SA")
                elif factor == "Inflation":
                    observation.setdefault("seasonal_adjustment", "NSA")
            record = build_record(factor, raw.get(factor), observation,
                raw.get("_freshness", {}).get(factor, "UNAVAILABLE"), checked_at,
                previous.get("currencies", {}).get(currency, {}).get(factor), validation, reason, currency=currency)
            if factor == "Geldpolitik":
                record = _protect_yield_day(currency, record, prior_records.get(factor), checked_at)
                if currency == "USD":
                    record = _protect_treasury_quotes(record, prior_records.get(factor), checked_at, observation)
            data["currencies"][currency][factor] = record
    # Snapshot validation recomputes every count at completed_at. Use one
    # instant even if a source deadline falls between two factor checks.
    completed = checked_clock()
    counts = [eligible(record, completed, factor=factor, currency=currency)[0]
              for currency, records in data["currencies"].items() for factor, record in records.items()]
    data["eligible_factors"] = sum(counts)
    data["status"] = "SUCCESS" if all(counts) else "PARTIAL" if any(counts) else "FAILED"
    data["completed_at"] = completed.isoformat()
    save(data, path)
    return {"status": data["status"], "eligible_factors": sum(counts), "total_factors": 40,
            "completed_at": data["completed_at"]}


def _policy_check_limit(record, due):
    # The collector stores the earliest limit, including verification + 1h.
    # This alone cannot establish a separate publisher event. Read only the
    # matching clock after expiry, when the display projection omits it.
    raw = record.get("observation")
    if record.get("factor") != "Geldpolitik" or due is None or not isinstance(raw, dict):
        return False
    verified = _strict_stamp(raw.get("policy_verified_at"))
    return verified is not None and due - verified == timedelta(hours=1)


def _freshness_check_label(record, observation, now):
    """Display the earliest existing freshness boundary, without qualifying data."""
    checked = _strict_stamp(record.get("checked_at"))
    expires = _strict_stamp(record.get("expires_at"))
    due = _source_due(record, observation)
    if (checked is None or checked > now or expires is None
            or any(item.get("next_due_at") is not None and _strict_stamp(item["next_due_at"]) is None
                   for item in (record, observation))):
        return "Nicht bestätigt"
    deadlines = [(expires, "Altersgrenze; neuerer Wert erforderlich")]
    policy_check = _policy_check_limit(record, due)
    if due is not None:
        deadlines.append((due, "stündliche Leitzinsprüfung" if policy_check else "Quellenfrist"))
    if record.get("next_due_at") is None or requires_hourly_check(record.get("factor"), observation):
        hourly = checked + timedelta(hours=1)
        if not policy_check or hourly != due:
            deadlines.append((hourly, "stündliche Prüfung"))
    deadline = min(at for at, _ in deadlines)
    reasons = " / ".join(reason for at, reason in deadlines if at == deadline)
    prefix = "Fällig seit " if now >= deadline else "Ab "
    return prefix + deadline.isoformat() + " (" + reasons + ")"


def checkout_revision():
    """Read local checkout metadata only; never certify loaded code or data."""
    unknown = {"head": None, "tracked_sources_match": None}
    try:
        root = Path(__file__).resolve().parent
        if not (root / ".git").exists():
            return unknown
        env = {key: value for key, value in os.environ.items() if not key.startswith("GIT_")}
        env.update(GIT_NO_LAZY_FETCH="1", GIT_OPTIONAL_LOCKS="0", GIT_TERMINAL_PROMPT="0")

        def git(*args):
            return subprocess.run(
                ["git", "-c", "core.fsmonitor=false", *args], cwd=root, env=env,
                shell=False, capture_output=True, text=True, timeout=2,
            )

        top = git("rev-parse", "--show-toplevel")
        top_path = Path(top.stdout.strip())
        if top.returncode != 0 or not top_path.is_absolute() or top_path.resolve() != root:
            return unknown
        first = git("rev-parse", "--verify", "HEAD^{commit}")
        head = first.stdout.strip()
        if first.returncode != 0 or not re.fullmatch(r"[0-9a-f]{40}", head):
            return unknown
        diff = git("diff", "--quiet", "--no-ext-diff", "--no-textconv", head,
                   "--", "*.py", "requirements.txt")
        last = git("rev-parse", "--verify", "HEAD^{commit}")
        if last.returncode != 0 or last.stdout.strip() != head:
            return unknown
        return {"head": head, "tracked_sources_match":
                True if diff.returncode == 0 else False if diff.returncode == 1 else None}
    except (OSError, ValueError, subprocess.SubprocessError):
        return unknown


def _provisional(observation):
    status = str(observation.get("provider_status") or "")
    if observation.get("is_estimate") is True or {"e", "p"}.intersection(status.split()):
        return True
    # Eurostat also encodes multiple flags as one code, e.g. ep or bp.
    if observation.get("source") == "Eurostat":
        from official_macro import EUROSTAT_OBS_FLAGS
        return status in EUROSTAT_OBS_FLAGS and ("e" in status or "p" in status)
    return False


SUPPORTS_OFFICIAL_POLICY_DISPLAY = True


ABS_SERIES_PAUSED = "Lokale Abrufpause für die ABS-Datenreihe. In diesem Versuch wurde keine Anfrage gesendet."


def _abs_previous_plan(data, factor, now):
    """Show an earlier ABS plan only for a failed attempt without current data."""
    from zoneinfo import ZoneInfo
    from official_macro import _period_end
    from release_calendar import AU_DAY, BERLIN, DAY_ZONES, SCHEDULED
    from shared_snapshot import _time, _validate_frontier
    if factor not in ("GDP", "Arbeitsmarkt"):
        return None
    try:
        now = _check_instant(now)
        start, end = _time(data["last_attempt_at"]), _time(data["completed_at"])
        record = data["currencies"]["AUD"][factor]
        obs = record["observation"]
        if (now is None or data["model_version"] != MODEL or data["status"] != "PARTIAL"
                or not start <= end <= now or end - start > timedelta(hours=24)
                or _time(record["last_attempt_at"]) != start or record.get("factor", factor) != factor
                or record["validation"] not in ("UNVERIFIED", "SOURCE_UNAVAILABLE", "FAILED")
                or record["score"] is not None or any(record.get(k) is not None for k in
                    ("checked_at", "published_at", "next_due_at", "expires_at"))):
            return None
        plan = record["release_frontier"]
        _validate_frontier(plan, "AUD", factor, end)
        due = _time(plan["next_due_at"])
        day = datetime.strptime(plan["date"], "%Y-%m-%d").date()
        quarter = factor == "GDP"
        period = f"{day.year}-Q{day.month // 3}" if quarter else day.strftime("%Y-%m")
        if (plan["latest_date"] != plan["date"] or _period_end(period, "Q" if quarter else "M") != day
                or due <= now or due.second or due.microsecond
                or obs.get("source") != plan["source"] or obs.get("series_id") not in (None, plan["series_id"])
                or obs.get("frequency") not in (("quarterly", "Q") if quarter else ("monthly", "M"))
                or any(v is not None for k, v in obs.items()
                       if k not in ("source", "series_id", "frequency", "freshness"))):
            return None
        if plan["next_due_precision"] == SCHEDULED:
            when = f"{due.astimezone(BERLIN):%d.%m.%Y um %H:%M} Uhr (Berlin)"
        elif plan["next_due_precision"] == AU_DAY:
            local = due.astimezone(ZoneInfo(DAY_ZONES[AU_DAY][0]))
            if local.hour or local.minute:
                return None
            when = f"{local:%d.%m.%Y} (Sydney, ohne Uhrzeit)"
        else:
            return None
        label = "BIP" if quarter else "Arbeitsmarkt"
        return (f"Australien · {label} · Früher bestätigter ABS-Plantermin für die Folgeausgabe "
                f"nach {period} · {when}. Der Termin ist aktuell unbestätigt. Der Wert bleibt gesperrt.")
    except (AttributeError, KeyError, TypeError, ValueError, OverflowError):
        return None


def _abs_notice(data, status):
    """Explain a matched collection run, never attribute a host error to a series."""
    try:
        summary = status["components"]["live_core"]
        start, end = (_strict_stamp(data[k]) for k in ("last_attempt_at", "completed_at"))
        count = data["eligible_factors"]
        if (type(count) is not int or not 0 <= count <= 40 or type(summary["eligible_factors"]) is not int
                or data["status"] != "PARTIAL" or not start or not end or start >= end
                or any(summary[k] != data[k] for k in ("completed_at", "status", "eligible_factors"))):
            return None
        aud = data["currencies"]["AUD"]
        jobs, gdp, cpi = (aud[k] for k in ("Arbeitsmarkt", "GDP", "Inflation"))
        if (jobs["validation"] != "VALID" or jobs["last_error"] != "SOURCE_UNAVAILABLE"
                or jobs["observation"]["source"] != "ABS" or gdp["observation"]["source"] != "ABS"
                or gdp["validation"] != "UNVERIFIED" or gdp["score"] is not None or gdp.get("last_error")
                or cpi["validation"] != "VALID" or cpi.get("last_error")
                or not _strict_stamp(cpi["last_attempt_at"]) < start
                or not _strict_stamp(jobs["checked_at"]) < start
                or any(row["last_attempt_at"] != data["last_attempt_at"] for row in (jobs, gdp))):
            return None
        api, web = (status["providers"][host] for host in ("data.api.abs.gov.au", "www.abs.gov.au"))

        def matches(row, outcome, total):
            expected = {outcome: total} if total else {}
            return (row["status"] == outcome and type(row["requests_this_run"]) is int
                    and row["requests_this_run"] == total and row["outcomes_this_run"] == expected
                    and (not total or type(row["outcomes_this_run"][outcome]) is int)
                    and row.get("retry_after_at") is None
                    and (outcome == "HTTP_503" or row.get("last_failure_at") is None))

        attempt, checked = (_strict_stamp(api[k]) for k in ("last_attempt_at", "last_checked_at"))
        if (matches(api, "HTTP_503", 1) and matches(web, "NOT_REQUESTED", 0)
                and ((web.get("last_attempt_at") is None and web.get("last_checked_at") is None)
                     or _strict_stamp(web["last_attempt_at"]) <= _strict_stamp(web["last_checked_at"]) < start)
                and start <= attempt <= checked <= _strict_stamp(api["last_failure_at"]) <= end):
            return ("Australien · Im letzten Datenlauf meldete die ABS-Datenbank einen Fehler (Status 503). "
                    "Die Veröffentlichungsseite wurde in diesem Lauf nicht abgerufen.")
        if (matches(api, "SUCCESS", 2) and matches(web, "HTTP_503", 1)
                and start <= _strict_stamp(web["last_attempt_at"]) <= _strict_stamp(web["last_checked_at"])
                <= _strict_stamp(web["last_failure_at"]) <= attempt <= checked <= end):
            return ("Australien · Die ABS-Datenbank antwortete im letzten Datenlauf zweimal erfolgreich. "
                    "Die Veröffentlichungsseite meldete einen Fehler (Status 503). "
                    "Damit fehlt die Bestätigung der Ausgabe.")
    except (KeyError, TypeError, AttributeError, ValueError, OverflowError):
        pass
    return None


def _abs_run_notice(data, generation):
    from fx_csv_transfer import receipt
    from shared_snapshot import _decode, MAX_BYTES
    try:
        if not generation or not data["currencies"]["AUD"]["Arbeitsmarkt"].get("last_error"):
            return None
        path = Path(generation[0]) / "data_collection_status.json"
        if path.is_symlink() or not path.is_file():
            return None
        with path.open("rb") as stream:
            status = _decode(stream.read(MAX_BYTES + 1))
        message = _abs_notice(data, status)
        if message and generation == receipt():
            return message
    except (OSError, KeyError, TypeError, IndexError, AttributeError, ValueError, RecursionError, OverflowError):
        pass
    return None


def _overview_gap(row):
    """Fixed display text only. Never copy a provider message or qualify a value."""
    if (not isinstance(row, dict) or row.get("Status") != "Gesperrt"
            or "Wert" not in row or row["Wert"] is not None):
        return None
    code, factor = row.get("Währung"), row.get("Faktor")
    if type(code) is not str or code not in CURRENCIES or type(factor) is not str or factor not in FACTORS:
        return None
    reason, attempt = row.get("Grund"), row.get("Letzter Abruf")
    hold = publication_hold(code, factor)
    if hold and reason == hold and attempt == "Abruf gesperrt":
        if factor == "PMI":
            return "PMI-Nutzungsfreigabe offen"
        if code == "CAD" and factor == "Geldpolitik":
            return "Öffentliche Nutzung der 2J-Reihe ungeklärt"
    if code == "CHF" and factor == "Inflation":
        for message in (_SWISS_UNKNOWN, _SWISS_INTERRUPTED, _SWISS_PENDING):
            if reason == message:
                return message
    if (factor == "Geldpolitik" and code in _YIELD_SERIES
            and reason in ("Aktuelle Leitzinsprüfung fehlt",
                           "Aktuelle Leitzinsprüfung fehlt · Leitzinsprüfung fehlgeschlagen")):
        if row.get("Leitzinsstatus") == "Mögliche Zinsänderung noch nicht bestätigt.":
            return "2J · Mögliche Zinsänderung unbestätigt"
        return "2J · Aktuelle Leitzinsprüfung fehlt"
    if factor == "Geldpolitik" and attempt == "Keine geprüfte 2J-Reihe":
        if code == "NZD" and reason == _RBNZ_HOLD:
            return "Abruffreigabe offen · 2J-Reihe ungeprüft"
        if code in _YIELD_GAPS and reason == _YIELD_GAPS[code]:
            return {"GBP": "Auswahl der 2J-Referenzanleihe offen",
                    "CHF": "2J-Schlussrendite nicht belegt",
                    "AUD": "Tägliche 2J-Reihe nicht bestätigt",
                    "NZD": "Abruf und 2J-Reihe ungeklärt"}.get(code)
    if code == "USD" and factor in ("Arbeitsmarkt", "Inflation") and type(reason) is str:
        if (reason == "Neue Veröffentlichung oder Prüfung fällig"
                and attempt in ("Siehe Prüfzeit", "Fehlgeschlagen · Vorwert gesperrt")):
            return factor + " · US-Prüffrist erreicht"
        if attempt == "Keine bestätigte Prüfung":
            # A missing release is distinct from a delay or a limit on the alternate API.
            message = {
                "BLS-Termin/Beleg unbekannt": "BLS-Termin oder Beleg fehlt",
                "Amtlicher BLS-Veröffentlichungstermin für die aktuelle Ausgabe unbekannt": "BLS-Termin unbestätigt",
                "Aktuelle amtliche BLS-Ausgabe nicht bestätigt": "BLS-Ausgabe unbestätigt",
                "BLS-Folgeausgabe fällig; amtliche Veröffentlichung nicht bestätigt": "Neue BLS-Ausgabe unbestätigt",
                "Neue BLS-Veröffentlichung fällig; Folgeperiode nicht bestätigt": "Neuer BLS-Berichtsmonat unbestätigt",
                "Nächste amtliche BLS-Ausgabe wird innerhalb einer Stunde erneut geprüft": "Prüfpause für den BLS-Bericht",
                "BLS-Veröffentlichungsquelle vorübergehend nicht erreichbar": "BLS-Bericht vorübergehend nicht erreichbar",
                "BLS-Veröffentlichungsquelle nicht bestätigt": "Quelle des BLS-Berichts unbestätigt",
                "BLS-Kalender oder veröffentlichte Ausgabe nicht eindeutig": "BLS-Kalender oder Ausgabe uneindeutig",
                "BLS-PDF-Versuchsmarke ungültig": "Letzter Abrufversuch des BLS-Berichts ungeklärt",
                "BLS-API-Fallback erst 24 Stunden nach geplantem Termin zulässig": "BLS-Ersatzabruf frühestens 24 Stunden nach Plantermin",
                "BLS-API-Tageslimit für diesen Faktor erreicht": "BLS-Ersatzabruf im letzten Lauf durch Tageslimit gesperrt",
                "BLS-API-Versuchszähler ungültig": "Zähler für BLS-Ersatzabrufe ungültig",
                "BLS-API-Referenzperiode entspricht nicht dem Kalender": "Berichtsmonat der BLS-API unbestätigt",
                "Neuere amtliche BLS-Referenzperiode veröffentlicht": "Neuer BLS-Berichtsmonat liegt vor",
                "FRED-Periode entspricht nicht der neuesten amtlichen BLS-Ausgabe": "FRED-Reihe oder Berichtsmonat passt nicht zum BLS-Bericht",
                "BLS- und FRED-Rohwert für denselben Monat nicht bestätigt": "Abgleich von BLS und FRED offen",
            }.get(reason)
            if message:
                return factor + " · " + message
    if attempt == "Keine bestätigte Prüfung":
        if (code, factor) == ("USD", "Geldpolitik"):
            if reason == _TREASURY_NOT_FOUND:
                return "2J · US-Treasury meldet 404"
            if reason == _TREASURY_UNVERIFIED:
                return "2J · Treasury-Reihe nicht bestätigt"
        if (code, factor) == ("USD", "Inflation") and reason == US_CPI_MISSING:
            return "US-Jahresrate · Oktoberindex 2025 fehlt"
        if (code, factor) == ("JPY", "GDP"):
            from official_macro import _JP_GDP_ERRORS
            if reason == _JP_GDP_GAP:
                return "BIP · ESRI-Nachweis fehlt"
            return next(("BIP · " + label for label in _JP_GDP_ERRORS if reason == label), None)
    if code == "AUD":
        if type(reason) is not str:
            return None
        if factor == "Inflation" and reason == "Aktualität seit über einer Stunde unbestätigt":
            return "Inflation · Stündliche Bestätigung fehlt"
        if factor == "Inflation" and reason == _AUD_CPI_DUE:
            return "Inflation · Prüffrist abgelaufen, neue Ausgabe unbestätigt"
        if factor == "Inflation" and reason == "ABS-CPI-API liefert eine ältere Referenzperiode als die amtliche Veröffentlichung":
            return "Inflation · API liegt hinter der amtlichen Ausgabe"
        if factor == "Inflation" and reason == "ABS-CPI-Daten oder amtlicher Veröffentlichungsstand nicht bestätigt":
            return "Inflation · Daten oder amtliche Ausgabe nicht bestätigt"
        if factor == "Inflation" and reason == _AUD_CPI_REVERT:
            return "Inflation · Rücksprung auf älteren Berichtsmonat gesperrt"
        if factor == "Inflation" and reason == "Australien · Inflationsmonat und gespeicherter Stand widersprechen sich":
            return "Inflation · Berichtsmonat weicht vom bestätigten Stand ab"
        if factor == "Inflation" and attempt == "Keine bestätigte Prüfung":
            if reason == "ABS-CPI-API und amtliche Veröffentlichungsseite widersprechen sich":
                return "Inflation · API und amtliche Ausgabe nennen unterschiedliche Monate"
            if reason == "Australien · Inflationsausgabe ungeprüft":
                return "Inflation · Ausgabe nicht bestätigt"
            if reason == "ABS-CPI-Quelle vorübergehend nicht erreichbar":
                return "Inflation · Quelle vorübergehend nicht erreichbar"
        if factor not in ("Arbeitsmarkt", "GDP"):
            return None
        label = "BIP" if factor == "GDP" else "Arbeitsmarkt"
        if reason == "Bekannte Folge-Veröffentlichung fällig; neue Referenzperiode nicht bestätigt":
            return label + " · Folgeausgabe fällig, neuer Stand unbestätigt"
        if reason == "ABS-Prüfzeiten passen nicht zum Datenlauf":
            return label + " · Prüfzeiten passen nicht zum Datenlauf"
        if attempt == "Keine bestätigte Prüfung":
            from official_macro import ABS_DIAGNOSTICS
            for stage, (_, message) in ABS_DIAGNOSTICS.items():
                if (reason == message and (stage not in ("inputs", "csv_prior", "csv_growth") or factor == "GDP")
                        and (stage != "changed" or factor == "Arbeitsmarkt")):
                    return label + " · " + message
            if reason == ABS_SERIES_PAUSED:
                return label + " · Abruf wegen lokaler Pause ausgelassen"
            if reason == "Amtliche Quelle vorübergehend nicht erreichbar":
                return label + " · Quelle vorübergehend nicht erreichbar"
            if reason == "Amtlicher Datenvertrag oder Veröffentlichungsstand nicht bestätigt":
                return label + " nicht bestätigt"
        if (attempt == "Fehlgeschlagen · Vorwert gesperrt"
                and reason == "Aktualität seit über einer Stunde unbestätigt"
                and str(row.get("Aktualitätsprüfung fällig", "")).startswith("Fällig seit ")):
            return label + " · Prüffrist abgelaufen, Abruf fehlgeschlagen"
    if (code == "CHF" and factor == "Arbeitsmarkt" and reason == _CH_CATALOG_REDIRECT
            and attempt == "Keine bestätigte Prüfung"):
        return "Arbeitsmarkt · BFS-Katalog hat weitergeleitet, Quartalsdatei nicht bestätigt"
    swiss_timeout = (code == "CHF" and factor == "Arbeitsmarkt"
                     and attempt == "Fehlgeschlagen · Vorwert gesperrt"
                     and reason == _CH_TIMEOUT_EXPIRED)
    if (factor in ("Inflation", "Arbeitsmarkt", "GDP")
            and (reason == _HOURLY_EXPIRED or swiss_timeout)
            and attempt in ("Siehe Prüfzeit", "Fehlgeschlagen · Vorwert gesperrt")
            and row.get("Aktualität") == "UNAVAILABLE"):
        # A missed recheck alone proves neither an outage nor a new release.
        from pair_comparison import CONTRACTS
        contract = CONTRACTS.get((code, factor))
        checked = _strict_stamp(row.get("Erfolgreich geprüft"))
        if not contract or row.get("Quelle") != contract[0] or checked is None:
            return None
        try:
            due = (checked + timedelta(hours=1)).isoformat()
        except OverflowError:
            return None
        if row.get("Aktualitätsprüfung fällig") != f"Fällig seit {due} (stündliche Prüfung)":
            return None
        if swiss_timeout:
            return "Arbeitsmarkt · Zeitüberschreitung beim BFS-Katalog, Prüffrist abgelaufen"
        label = "BIP" if factor == "GDP" else factor
        if (code, factor) == ("CHF", "Inflation"):
            label = "Schweizer HVPI"
        failed = " · Abruf fehlgeschlagen" if attempt == "Fehlgeschlagen · Vorwert gesperrt" else ""
        return label + " · Stündliche Bestätigung fehlt" + failed
    return None


def _gap_requirement(row):
    """Public release requirements, derived only from the same unavailable row."""
    if not isinstance(row, dict):
        return None
    currency, factor = row.get("Währung"), row.get("Faktor")
    if (type(currency) is not str or currency not in CURRENCIES or type(factor) is not str
            or factor not in FACTORS or row.get("Status") != "Gesperrt"
            or "Wert" not in row or row["Wert"] is not None):
        return None
    label = "BIP" if factor == "GDP" else factor
    note = _overview_gap(row)
    if not note:
        return f"{label} · Erneute Prüfung der Originalquelle erforderlich"
    reason = row.get("Grund")
    if (currency, factor) == ("CHF", "Arbeitsmarkt") and reason in (_CH_TIMEOUT_EXPIRED, _CH_CATALOG_REDIRECT):
        return "Arbeitsmarkt · BFS-Katalog und amtliche Quartalsdatei erneut prüfen"
    if (currency != "AUD" and factor in ("Inflation", "Arbeitsmarkt", "GDP")
            and reason == "Aktualität seit über einer Stunde unbestätigt"):
        if (currency, factor) == ("CHF", "Inflation"):
            return "Inflation · Schweizer HVPI erneut beim Bundesamt für Statistik prüfen"
        return f"{label} · Stündliche Prüfung bei der Originalquelle wiederholen"
    if currency == "USD" and factor in ("Arbeitsmarkt", "Inflation") and reason != US_CPI_MISSING:
        if reason in ("BLS-Termin/Beleg unbekannt", "Amtlicher BLS-Veröffentlichungstermin für die aktuelle Ausgabe unbekannt"):
            return f"{label} · BLS-Bericht prüfen. Für den Ersatzabruf müssen Plantermin und Folgetermin belegt sein"
        if reason == "BLS-API-Fallback erst 24 Stunden nach geplantem Termin zulässig":
            return f"{label} · BLS-Bericht prüfen. Für den Ersatzabruf die 24-Stunden-Frist abwarten"
        if reason == "BLS-API-Tageslimit für diesen Faktor erreicht":
            return f"{label} · BLS-Bericht und Tageslimit für erneuten Ersatzabruf prüfen"
        if reason in ("BLS-PDF-Versuchsmarke ungültig", "BLS-API-Versuchszähler ungültig"):
            return f"{label} · Protokoll der BLS-Abrufversuche vor dem nächsten Versuch prüfen"
        if reason == "BLS- und FRED-Rohwert für denselben Monat nicht bestätigt":
            return f"{label} · Übereinstimmung der BLS- und FRED-Werte für denselben Monat bestätigen"
        if factor == "Inflation":
            return "Inflation · Aktuellen US-Berichtsmonat, BLS-Folgetermin und Vorjahresbasis der CPI-Jahresrate bestätigen"
        return "Arbeitsmarkt · US-Arbeitslosenquote und Berichtsmonat mit der aktuellen BLS-Ausgabe abgleichen"
    if factor == "PMI":
        return "PMI · Nutzungsrechte und zwei geprüfte Branchenwerte für denselben Monat"
    if factor == "Geldpolitik":
        if row.get("Grund") in ("Aktuelle Leitzinsprüfung fehlt",
                                "Aktuelle Leitzinsprüfung fehlt · Leitzinsprüfung fehlgeschlagen"):
            return "Geldpolitik · Leitzins erneut amtlich bestätigen und gemeinsam mit der Rendite prüfen"
        requirements = {
            "USD": "Gültige Treasury-Antwort mit der nominalen Zweijahresrendite",
            "GBP": "Referenzanleihe und Wechsel zum nächsten Titel eindeutig zuordnen",
            "CHF": "Originalreihe der zweijährigen Schlussrendite belegen",
            "CAD": "Weiterverwendung und Abgleich der Benchmarkreihe klären",
            "AUD": "Täglich veröffentlichte Zweijahresrendite mit eindeutiger Anleihezuordnung belegen",
            "NZD": "Automatischen Zugriff und genaue Zweijahresreihe bestätigen",
        }
        if currency in requirements:
            return "Geldpolitik · " + requirements[currency]
    if row.get("Letzter Abruf") == "Fehlgeschlagen · Vorwert gesperrt":
        return f"{label} · Abgelaufenen Wert durch eine aktuelle Quellenprüfung bestätigen"
    return f"{label} · Daten und Veröffentlichungsstand der amtlichen Ausgabe abgleichen"


def factor_gap_labels(rows, currency, details):
    """Explain only absent live scores, using the same assessment as the status table."""
    if (type(currency) is not str or currency not in CURRENCIES
            or not isinstance(details, dict) or "_live_checked" not in details):
        return {}
    rows = rows if isinstance(rows, (list, tuple)) else ()
    reasons = details.get("_blocking_reasons")
    reasons = reasons if isinstance(reasons, dict) else {}
    labels = {}
    for factor in FACTORS:
        if number(details.get(factor)) is not None:
            continue
        if details.get("_live_checked") is not True:
            labels[factor] = "Kein bestätigter Datenlauf"
            continue
        labels[factor] = "Aktueller Nachweis fehlt"
        matches = [row for row in rows if isinstance(row, dict)
                   and row.get("Währung") == currency and row.get("Faktor") == factor]
        reason = reasons.get(factor)
        if len(matches) != 1 or type(reason) is not str:
            continue
        row_reason = matches[0].get("Grund")
        # Only independently confirmed catalog diagnostics may refine this reason.
        if reason != row_reason and not (
                (currency, factor) == ("CHF", "Arbeitsmarkt")
                and ((reason == _HOURLY_EXPIRED and row_reason == _CH_TIMEOUT_EXPIRED)
                     or (reason == _CH_UNCONFIRMED and row_reason == _CH_CATALOG_REDIRECT))):
            continue
        # The table accepts only known reason/attempt combinations. Do not echo raw text.
        note = _overview_gap(matches[0])
        if note:
            label = "BIP" if factor == "GDP" else factor
            labels[factor] = note.removeprefix(label + " · ")
    return labels


def _pair_coverage_note(rows, base, quote):
    """Describe the intersection of eligible factors in the same rendered snapshot."""
    if base not in CURRENCIES or quote not in CURRENCIES or base == quote:
        return None
    statuses = {}
    for row in rows:
        code, factor = row.get("Währung"), row.get("Faktor")
        if code not in (base, quote) or factor not in FACTORS:
            continue
        key = code, factor
        if key in statuses:
            return None
        statuses[key] = row.get("Status") == "Verfügbar"
    gaps = []
    weight = 0
    for factor, points in FACTORS.items():
        missing = [code for code in (base, quote) if not statuses.get((code, factor))]
        if missing:
            label = "BIP" if factor == "GDP" else factor
            gaps.append(f"{label} ({'beide' if len(missing) == 2 else missing[0]})")
        else:
            weight += points
    count = len(FACTORS) - len(gaps)
    note = (f"{base}/{quote} · {count} von {len(FACTORS)} Faktoren auf beiden Seiten verfügbar "
            f"({weight} % des CORE-Gewichts).")
    if gaps:
        note += " Es fehlen " + ", ".join(gaps) + "." if len(gaps) > 1 else f" Es fehlt {gaps[0]}."
    return note + " Berichtszeiträume können abweichen. Die Paarfreigabe wird separat geprüft."


def _expiry_notice(data, rows, now, base, quote):
    """Project the displayed factors through one poll interval, without I/O."""
    from shared_snapshot import POLL_SECONDS
    instant = _check_instant(now)
    completed = _strict_stamp(data.get("completed_at"))
    if instant is None or completed is None or completed > instant:
        return None
    try:
        horizon = instant + timedelta(seconds=POLL_SECONDS)
    except OverflowError:
        return None
    active = {(r["Währung"], r["Faktor"]) for r in rows if r.get("Status") == "Verfügbar"
              and r.get("Währung") in CURRENCIES and r.get("Faktor") in FACTORS}
    ending = {}
    for currency in CURRENCIES:
        for factor in FACTORS:
            if (currency, factor) not in active:
                continue
            record = data["currencies"][currency][factor]
            if not eligible(record, horizon, factor, currency, batch=data)[0]:
                ending.setdefault(currency, []).append("BIP" if factor == "GDP" else factor)
    if not ending:
        return None
    remaining = len(active) - sum(map(len, ending.values()))
    note = (f"Ohne Aktualisierung sinkt die Abdeckung in den nächsten {POLL_SECONDS // 60} Minuten "
            f"von {len(active)}/40 auf {remaining}/40.")
    pair = [code + " · " + ", ".join(factors) for code, factors in ending.items()
            if code in (base, quote)]
    if pair:
        note += " Betroffen im gewählten Paar · " + " und ".join(pair) + "."
    return note


def _swiss_recovery_notice(data):
    """Distinguish a recovery receipt from a successful central source refresh."""
    try:
        row = data["currencies"]["CHF"]["Inflation"]
        if row.get("validation") != "UNVERIFIED" or not any(field in row for field in (
                "pending_hicp_asset", "excluded_hicp_asset", "unresolved_hicp")):
            return False
        from shared_snapshot import _decode, MAX_BYTES
        path = selected_live_directory() / "data_collection_status.json"
        if path.is_symlink() or not path.is_file():
            return False
        with path.open("rb") as stream:
            status = _decode(stream.read(MAX_BYTES + 1))
        core = status["components"]["live_core"]
        return (status.get("last_run_error") == "COLLECTION_FAILED"
                and status.get("last_run_timestamp") == data["last_attempt_at"]
                and all(core[field] == data[field] for field in ("completed_at", "eligible_factors", "status")))
    except (OSError, KeyError, TypeError, ValueError, AttributeError, RecursionError, OverflowError):
        return False


def render_status(st, authorized=False, base="USD", quote="EUR", *, return_rows=False, official_policy=None):
    from fx_csv_transfer import bind_core, receipt
    generation = receipt()
    data = load()
    if _RENDER_DIRECTORY.get() is not None and os.environ.get("FX_COLLECTOR") != "1":
        _RENDER_INPUT.set(data)
    checked = _strict_stamp(data.get("completed_at"))
    now = _check_instant(now_utc())
    if now is None:
        # Invalidate any previous handoff before stopping the Streamlit render.
        _RENDER_INPUT.set({})
        bind_core({}, [], None, None)
        st.error("Ungültige Prüfzeit. Live-Ansicht und CORE-Exporte sind gesperrt.")
        st.stop()
        return [] if return_rows else None
    completed = checked is not None and checked <= now
    st.caption("LIVE-ANALYSE · G8 · Fundamentaler Horizont: 1–2 Wochen")
    if not completed:
        st.error("Noch kein geprüfter Live-Datensatz vorhanden. Paar-Signale sind gesperrt.")
    elif _swiss_recovery_notice(data):
        st.warning("Wiederherstellung nach abgebrochenem Abruf am " + checked.strftime("%d.%m.%Y um %H:%M UTC")
                   + ". Der Schweizer HVPI bleibt gesperrt. Alle anderen Werte behalten ihre bisherigen Prüfzeiten und Fristen.")
    elif now - checked >= timedelta(hours=1):
        age_minutes = int((now - checked).total_seconds() // 60)
        st.warning("Letzter abgeschlossener Datenabruf: " + checked.strftime("%d.%m.%Y %H:%M UTC")
                   + f" · Alter: {age_minutes} Minuten. Die Aktualität wird je Faktor geprüft; abgelaufene Freigaben sind gesperrt.")
    else:
        st.caption("Zentraler Datenabruf: " + checked.strftime("%d.%m.%Y %H:%M UTC") + " · Ziel: neue Veröffentlichungen binnen einer Stunde berücksichtigen.")
    rows = []
    for currency in CURRENCIES:
        for factor in FACTORS:
            record = data.get("currencies", {}).get(currency, {}).get(factor, {})
            record = record if isinstance(record, dict) else {}
            valid, reason = eligible(record, now, factor=factor, currency=currency, batch=data)
            if completed and not valid:
                reason = _macro_gap(data, currency, factor, now) or reason
            if not completed and valid:
                valid, reason = False, "Kein abgeschlossener Live-Datensatz"
            if factor == "Geldpolitik" and record.get("last_error") == "POLICY_RECHECK_FAILED":
                if valid:
                    from zoneinfo import ZoneInfo
                    cutoff = min(t for t in (timestamp(record.get("next_due_at")), timestamp(record["expires_at"]),
                                             timestamp(record["checked_at"]) + timedelta(hours=1)) if t is not None)
                    berlin = cutoff.astimezone(ZoneInfo("Europe/Berlin"))
                    reason = ("Leitzinsprüfung fehlgeschlagen. Letzte Bestätigung gültig bis "
                              f"{berlin:%d.%m.%Y um %H:%M:%S} Uhr (Berlin).")
                else:
                    reason += " · Leitzinsprüfung fehlgeschlagen"
            if (currency == "CHF" and factor == "Arbeitsmarkt" and completed and not valid
                    and reason == _CH_UNCONFIRMED and _ch_labour_redirect(data, selected_live_directory())):
                reason = _CH_CATALOG_REDIRECT
            if (currency == "CHF" and factor == "Arbeitsmarkt" and completed
                    and record.get("last_error") and _ch_labour_timeout(data, selected_live_directory())):
                reason = _CH_TIMEOUT if valid else reason + " · " + _CH_TIMEOUT
                if valid and not record.get("next_due_at"):
                    from zoneinfo import ZoneInfo
                    cutoff = min(timestamp(record["checked_at"]) + timedelta(hours=1),
                                 timestamp(record["expires_at"])).astimezone(ZoneInfo("Europe/Berlin"))
                    reason += f" · Prüfung spätestens am {cutoff:%d.%m.%Y um %H:%M:%S} Uhr (Berlin) fällig"
            rights_hold = publication_hold(currency, factor)
            if rights_hold:
                valid, reason = False, rights_hold
                record = _blocked_record(factor, rights_hold, record.get("last_attempt_at"))
            observation = record.get("observation", {})
            if factor == "Geldpolitik":
                observation = _yield_for_display(currency, observation, valid)
                # In-memory inputs may not have passed the snapshot reader.
                # Never echo an unparseable diagnostic as a timestamp.
                published = _strict_stamp(record.get("published_at"))
                if not completed or published is None or published > checked:
                    record = {**record, "published_at": None}
                # A verified policy check can predate the current yield check.
                proof = _strict_stamp(observation.get("policy_verified_at"))
                if not completed or proof is None or proof > checked:
                    observation = {**observation, "policy_verified_at": None}
            # A rejected check must not reappear as a successful timestamp or deadline.
            confirmed = completed and _confirmed_check(record, now, data, currency, factor) is not None
            if not confirmed:
                record = {**record, "checked_at": None}
            bls_embargo = (observation.get("bls_embargo_ends_at") or record.get("published_at")
                           if currency == "USD" and factor in ("Inflation", "Arbeitsmarkt")
                           and observation.get("bls_release_url") else None)
            bls_api_first = (observation.get("bls_first_observed_at")
                             if observation.get("bls_proof_source") == "BLS_API_V1" else None)
            source_due = _source_due(record, observation)
            if (currency, factor) == ("AUD", "Inflation") and source_due:
                from official_inflation import abs_cpi_cutoff
                bound = abs_cpi_cutoff(observation.get("reference_period"))
                if (source_due <= now or _strict_stamp(record.get("next_due_at")) != source_due
                        or _strict_stamp(observation.get("next_due_at")) != source_due
                        or (bound is not None and source_due != bound)):
                    source_due = None
            next_source_date = source_due.isoformat() if source_due else "Unbekannt"
            day_start_labels = {"date_only_start_of_NZ_day": "Neuseeland", "date_only_start_of_JP_day": "Japan",
                                "date_only_start_of_AU_day": "Australien", "date_only_start_of_CA_Eastern_day": "Kanada (Eastern Time)",
                                "date_only_start_of_EU_day": "Luxemburg"}
            if (currency == "AUD" and factor in ("GDP", "Arbeitsmarkt") and not valid
                    and source_due is not None and source_due <= now):
                next_source_date = "Kein neuer Quellentermin bestätigt"
            elif _policy_check_limit(record, source_due):
                next_source_date = "Kein separater Quellentermin belegt"
            elif next_source_date != "Unbekannt" and observation.get("next_due_precision") in day_start_labels:
                day_label = day_start_labels[observation["next_due_precision"]]
                next_source_date += f" (Prüffrist ab Tagesbeginn in {day_label}, keine Uhrzeit im Datensatz)"
            curve = (_curve_projection(currency, observation)
                     if valid and not rights_hold and factor == "Geldpolitik" and not record.get("last_error") else {})
            rows.append({"Währung": currency, "Faktor": factor,
                         "5Y (%)": curve.get("yield_5y"), "10Y (%)": curve.get("yield_10y"),
                         "Status": "Verfügbar" if valid else "Gesperrt", "Grund": reason,
                         "Aktualität": current_freshness(record, now, factor) if valid else "UNAVAILABLE",
                         "Letzter Abruf": ("Abruf gesperrt" if rights_hold else
                                          "Keine geprüfte 2J-Reihe" if factor == "Geldpolitik"
                                          and currency in _YIELD_GAPS and not record.get("last_error")
                                          and not valid and completed and not confirmed else
                                          "Keine bestätigte Prüfung" if not record.get("last_error")
                                          and not confirmed else
                                          "Siehe Prüfzeit" if not record.get("last_error") else
                                          "Fehlgeschlagen · Vorwert gesperrt" if not valid and number(record.get("score")) is not None else
                                          "Fehlgeschlagen; letzter geprüfter Wert" if number(record.get("score")) is not None
                                          else "Fehlgeschlagen; kein geprüfter Wert"),
                         "Wert": None if not valid or rights_hold else observation.get("yield_2y") if factor == "Geldpolitik" else observation.get("value"),
                         "Leitzins (%)": observation.get("policy_rate") if valid and factor == "Geldpolitik" else None,
                         "Referenzperiode": observation.get("reference_period") or observation.get("date"),
                         "Quelle": observation.get("source"), "Datensatz": observation.get("source_title"), "Einheit": observation.get("unit"),
                         "Quellenlink": public_observation(observation).get("source_url"),
                         "Amtlicher Veröffentlichungsbeleg": public_observation(observation).get("bls_release_url"),
                         "Prüfbasis": observation.get("publication_basis"),
                         "Messzeitraum": observation.get("period_label") or observation.get("frequency"),
                         "Veröffentlichungsstatus": "Amtlich vorläufig" if _provisional(observation) else observation.get("provider_status") or "Keine Vorläufigkeitskennzeichnung gemeldet",
                         "Veröffentlicht": ((str(bls_api_first) + " (erster BLS-API-Abruf; tatsächliche Veröffentlichungszeit unbekannt)")
                                           if bls_api_first else (str(bls_embargo) + " (Embargo-Ende; Uploadzeit unbekannt)")
                                           if bls_embargo else record.get("published_at")
                                           or (str(observation["release_date_known"]) + " (Uhrzeit unbekannt)" if observation.get("release_date_known") else "Unbekannt")),
                         "Erfolgreich geprüft": record.get("checked_at") or "Nicht bestätigt",
                         "Leitzins erfolgreich geprüft": observation.get("policy_verified_at") if factor == "Geldpolitik" else None,
                         "Nächster Quellentermin": next_source_date,
                         "Aktualitätsprüfung fällig": _freshness_check_label(record, observation, now)})
            if factor == "Geldpolitik" and official_policy is not None:
                # A blocked yield must not hide an independently verified policy
                # rate. Never lift the rate from the blocked CORE observation.
                row = rows[-1]
                if valid:
                    row["Leitzinsstatus"] = (
                        "Leitzinsprüfung fehlgeschlagen. Letzte Bestätigung noch gültig."
                        if record.get("last_error") == "POLICY_RECHECK_FAILED"
                        else "Im Geldpolitik-Faktor bestätigt.")
                elif completed:
                    policy = official_policy(currency, reason)
                    verified = timestamp(policy.get("verified_at"))
                    rate = number(policy.get("rate"))
                    row["Leitzinsstatus"] = policy["live_status"]
                    if rate is not None:
                        if verified is not None and verified <= checked and now < verified + timedelta(hours=1):
                            row["Leitzins (%)"] = rate
                            row["Leitzins erfolgreich geprüft"] = policy["verified_at"]
                        else:
                            row["Leitzinsstatus"] = "Keine gültige Leitzinsprüfung für diesen Datensatz."
                else:
                    row["Leitzinsstatus"] = "Kein abgeschlossener Live-Datensatz."
    available = sum(row["Status"] == "Verfügbar" for row in rows)
    retained = sum(row["Status"] == "Verfügbar" and row["Letzter Abruf"] == "Fehlgeschlagen; letzter geprüfter Wert" for row in rows)
    st.caption(f"Aktuell zulässig: {available}/40 CORE-Faktoren · davon {retained} nach fehlgeschlagenem Abruf aus dem geprüften Zwischenspeicher · {40 - available} gesperrt.")
    if completed:
        coverage = _pair_coverage_note(rows, base, quote)
        if coverage:
            st.caption(coverage)
        expiry = _expiry_notice(data, rows, now, base, quote)
        if expiry:
            st.warning(expiry)
        notice = _abs_run_notice(data, generation)
        if notice:
            st.caption(notice)
    if any(row.get("observation", {}).get("bls_proof_source") == "BLS_API_V1"
           for row in data.get("currencies", {}).get("USD", {}).values() if isinstance(row, dict)):
        st.caption("BLS API v1: Quelle U.S. Bureau of Labor Statistics; Abrufdatum steht beim Einzelwert. "
                   "Kalendertermin und erster API-Abruf belegen keine genaue Veröffentlichungszeit. "
                   "BLS.gov cannot vouch for the data or analyses derived from these data after the data have been retrieved from BLS.gov. "
                   "[BLS API Terms of Service, geprüft am 27.09.2026](https://www.bls.gov/developers/termsOfService.htm).")
    if any(row.get("observation", {}).get("bls_proof_source") == "BLS_PDF"
           for row in data.get("currencies", {}).get("USD", {}).values() if isinstance(row, dict)):
        st.caption("BLS-PDF: Veröffentlichungsbeleg der U.S. Bureau of Labor Statistics; "
                   "der CORE-Wert stammt weiterhin aus der angegebenen FRED-Reihe. "
                   "Embargo-Ende und tatsächlicher Abruf bleiben getrennt. "
                   "[BLS Copyright Information, geprüft am 02.10.2026](https://www.bls.gov/opub/copyright-information.htm).")
    if retained:
        st.warning("Einzelne Quellen konnten zuletzt nicht bestätigt werden. Ihre gespeicherten Werte bleiben nur innerhalb der bestehenden Freigabefrist nutzbar; Details stehen in der Quellentabelle.")

    overview = []
    labels = {"Geldpolitik": "2J-Rendite (%)", "Inflation": "Inflation (% zum Vorjahr)",
              "Arbeitsmarkt": "Arbeitslosenquote (%)", "PMI": "PMI (Index)", "GDP": "Reales GDP (% zum Vorjahr)"}
    for currency in CURRENCIES:
        valid_rows = [row for row in rows if row["Währung"] == currency and row["Status"] == "Verfügbar"]
        item = {"Währung": currency, "Faktoren": f"{len(valid_rows)}/{len(FACTORS)}",
                "Gewichtete CORE-Abdeckung": f"{sum(FACTORS[row['Faktor']] for row in valid_rows)}%"}
        for factor, label in labels.items():
            row = next(row for row in rows if row["Währung"] == currency and row["Faktor"] == factor)
            value = number(row["Wert"])
            precision = 3 if factor == "Geldpolitik" and currency == "JPY" else 2
            item[label] = f"{value:.{precision}f} · {row['Referenzperiode']}" if row["Status"] == "Verfügbar" and value is not None else "—"
            if item[label] != "—" and row["Veröffentlichungsstatus"] == "Amtlich vorläufig":
                item[label] += " (vorläufig)"
            if item[label] != "—" and factor == "Geldpolitik" and row.get("Aktualität") == "AGING":
                item[label] += " · Älterer Stand"
            if item[label] != "—" and factor == "Inflation" and currency in ("EUR", "CHF"):
                item[label] += " · HICP · EA21 fix" if currency == "EUR" else " · HICP"
        overview.append(item)
    from dashboard_ui import render_overview, render_table, render_csv
    bind_core(data, rows, now, generation)
    render_overview(st, overview, rows, base, quote)
    with st.expander("Fundamentaldaten · CSV-Export", expanded=False):
        export = {item["Währung"]: item.copy() for item in overview}
        for row in rows:
            if row["Status"] == "Verfügbar" and row["Letzter Abruf"] == "Fehlgeschlagen; letzter geprüfter Wert":
                export[row["Währung"]][labels[row["Faktor"]]] += " · " + _display_value(row)[1]
        for code, item in export.items():
            item["Sperrhinweise (bei Auswertung)"] = " · ".join(
                note for row in rows if row["Währung"] == code and (note := _overview_gap(row)))
        render_csv(st, list(export.values()), key="fx_overview_export")
    st.caption("Wert · Referenzperiode. Einzelne geprüfte Daten bleiben unabhängig von der Paar-Freigabe sichtbar. — bedeutet fehlend, ungeprüft oder aktuell nicht freigegeben. Arbeitsmarkt-Messzeiträume und Quellen stehen unten; die britische Quote misst drei Monate, CHF und NZD ein Quartal. Keine Handelssignale aus dieser Tabelle ableiten.")
    st.caption("This product uses the FRED® API but is not endorsed or certified by the Federal Reserve Bank of St. Louis.")
    st.caption("Nutzungsbedingungen dieser Anwendung: Mit der Nutzung stimmen Nutzer den "
               "[FRED® API Terms of Use](https://fred.stlouisfed.org/docs/api/terms_of_use.html) zu. "
               "Rechte an einzelnen, über FRED abgerufenen Datenreihen sind getrennt zu prüfen.")
    with st.expander("Datenstatus und Quellen · alle 40 CORE-Faktoren", expanded=False):
        weights = "/".join(str(weight) for weight in FACTORS.values())
        st.caption(f"Die Gesamtzahl zählt geprüfte Faktoren; die CORE-Abdeckung je Währung summiert deren Modellgewichte ({weights}). Beides ist keine Trefferwahrscheinlichkeit. Kontext und historische Detailansichten können unvollständig sein; der Live-Datenstatus unten ist maßgeblich.")

        # On rolling deployments the old snapshot reader may still be loaded.
        import shared_snapshot
        confirm = getattr(shared_snapshot, "confirmed_inflation_months", None)
        months = confirm(data, now) if completed and callable(confirm) else None
        if months:
            st.caption(f"Inflation · Vergleichsbasis für die nächste Ausgabe · "
                       f"Australien {months[0]} · Schweiz {months[1]}. "
                       "Die beiden Indizes haben unterschiedliche Bezugszeiträume."
                       if months[0] != months[1] else
                       f"Inflation · Vergleichsbasis für die nächste Ausgabe · "
                       f"Australien und Schweiz {months[0]}.")

        revision = checkout_revision()
        source_match = revision["tracked_sources_match"]
        match_label = "übereinstimmend" if source_match is True else "abweichend" if source_match is False else "unbekannt"
        st.caption("Git-HEAD des Quellcheckouts: " + (revision["head"] or "unbekannt")
                   + " · Versionierte Python-Dateien und requirements.txt: " + match_label + ".")
        st.caption("Lokaler Git-Abgleich zum Anzeigezeitpunkt; kein Nachweis des bereits geladenen "
                   "Prozesscodes, zusätzlicher Dateien oder installierter Pakete. Die Datencharge steht oben; "
                   "dieser Abgleich ändert keine Daten- oder Signal-Freigabe.")
        st.caption("Quellentermine können neue Veröffentlichungen oder bereits angekündigte wirksame Änderungen betreffen. "
                   "Die Aktualitätsprüfung kann früher fällig sein.")
        for factor in ("GDP", "Arbeitsmarkt"):
            plan = _abs_previous_plan(data, factor, now)
            if plan:
                st.caption(plan)
        render_table(st, rows, hide_index=True, use_container_width=True, title='Datenstatus und Quellen', key="fx_table_source_details", primary_columns=("Faktor", "Wert"))
        st.caption("This service uses API functions from e-Stat, however its contents are not guaranteed by government. "
                   "[e-Stat credit](https://www.e-stat.go.jp/api/en/api-info/credit/)")
        for factor, (title, table_id) in STATCAN_PRODUCTS.items():
            row = next(row for row in rows if row["Währung"] == "CAD" and row["Faktor"] == factor)
            period = str(row["Referenzperiode"] or "")
            if (not str(row["Quelle"] or "").startswith("Statistics Canada")
                    or number(row["Wert"]) is None
                    or not re.fullmatch(r"\d{4}-(?:\d{2}(?:-\d{2})?|Q[1-4])", period)):
                continue
            st.caption(f'Source: Statistics Canada, {title}, {period}. Reproduced and distributed on an "as is" basis with the permission of Statistics Canada.')
            st.caption(f'Adapted from Statistics Canada, {title}, {period}. This does not constitute an endorsement by Statistics Canada of this product. '
                       f'[Original table](https://www150.statcan.gc.ca/t1/tbl1/en/tv.action?pid={table_id}) · '
                       '[Open Licence](https://www.statcan.gc.ca/en/terms-conditions/open-licence)')
        st.caption("Quelle der angezeigten australischen CPI-, Arbeitsmarkt- und GDP-Daten: "
                   "Australian Bureau of Statistics (ABS), © Commonwealth of Australia; "
                   "[CC BY 4.0](https://www.abs.gov.au/website-privacy-copyright-and-disclaimer). "
                   "CORE-Scores und etwaige Wachstumsraten sind eigene, auf ABS-Daten basierende Berechnungen. "
                   "Originalreihen und Referenzperioden stehen in der Quellentabelle.")
        st.caption("This work is based on/includes Stats NZ’s data which are licensed by Stats NZ for reuse "
                   "under the Creative Commons Attribution 4.0 International licence. "
                   "[Stats NZ copyright](https://www.stats.govt.nz/about-us/copyright/). "
                   "CORE-Scores und etwaige Wachstumsraten sind eigene Berechnungen; "
                   "Originalveröffentlichungen und Referenzperioden stehen in der Quellentabelle.")
        st.caption("Eurostat-Daten: Quelle Eurostat, Abrufzeit siehe Tabelle. CORE-Scores sind eigene Berechnungen; Eurostat ist für diese Berechnungen nicht verantwortlich.")
        st.caption("Schweizer HICP/HVPI: Bundesamt für Statistik (BFS), Datensatztitel und Originaldatei siehe Quellentabelle; Nutzung mit Quellenangabe (OPEN-BY). Scores sind eigene Berechnungen.")
        st.caption("Quartals-Arbeitsmarkt: Bundesamt für Statistik, Erwerbslosenquote gemäss ILO ([Nutzung mit Quellenangabe](https://opendata.swiss/terms-of-use#terms_by)). Originalquellen stehen in der Tabelle. Scores und Darstellungsänderungen sind eigene Berechnungen.")
    with st.expander("Sperrgründe je Währung", expanded=False):
        blocked = []
        for currency in CURRENCIES:
            reasons = []
            requirements = []
            for row in rows:
                if row["Währung"] != currency or row["Status"] != "Gesperrt":
                    continue
                prefix = f"{row['Faktor']}:"
                reason = str(row["Grund"]).strip()
                reasons.append(reason if reason.startswith(prefix) else f"{prefix} {reason}")
                if completed and (requirement := _gap_requirement(row)):
                    requirements.append(requirement)
            if reasons:
                blocked.append({"Währung": currency, "Sperrgründe": "\n".join(reasons),
                                "Was zur Freigabe fehlt": "\n".join(requirements) if completed
                                else "Ein abgeschlossener und geprüfter Datenlauf"})
        if blocked:
            render_table(st, blocked, hide_index=True, use_container_width=True, title='Sperrgründe je Währung', key="fx_table_currency_blocks")
        else:
            st.caption("Alle 40 Faktoren sind aktuell freigegeben.")
    if authorized:
        with st.expander("Anbieter und Anfragebudget", expanded=False):
            try:
                status = json.loads((selected_live_directory() / "data_collection_status.json").read_text())
            except (OSError, ValueError):
                status = {}
            providers = status.get("providers", {}) if isinstance(status, dict) else {}
            providers = providers if isinstance(providers, dict) else {}
            today = now.date().isoformat()
            provider_rows = []
            for host, item in providers.items():
                item = item if isinstance(item, dict) else {}
                day = item.get("counted_day_utc")
                valid_day = (isinstance(day, str) and re.fullmatch(r"\d{4}-\d{2}-\d{2}", day)
                             and timestamp(day + "T00:00:00+00:00") is not None)
                same_day = bool(valid_day and day == today)
                counts = {}
                for field in ("requests_observed_utc_day", "requests_reserved_utc_day", "requests_uncertain_utc_day"):
                    value = item.get(field)
                    counts[field] = value if same_day and type(value) is int and value >= 0 else "Unbekannt"
                observed, reserved, uncertain = counts.values()
                known_counts = all(type(value) is int for value in counts.values())
                prior_uncertain = item.get("prior_usage_uncertain")
                if not same_day or not known_counts:
                    completeness = "Unbekannt"
                elif (reserved != observed + uncertain or uncertain > 0 or prior_uncertain is True
                      or item.get("usage_complete") is False):
                    completeness = "Unvollständig"
                elif item.get("usage_complete") is True and prior_uncertain is False:
                    completeness = "Vollständig (lokal)"
                else:
                    completeness = "Unbekannt"
                content_at = timestamp(item.get("data_status_at"))
                provider_rows.append({"Anbieter": host, "Letzter Abrufstatus": item.get("status"),
                                      "Ergebnisse im letzten Lauf": json.dumps(item.get("outcomes_this_run", {}), sort_keys=True),
                                      "Letzter Versuch": item.get("last_attempt_at") or "Unbekannt",
                                      "Fehlerzeit im letzten Lauf": item.get("last_failure_at") or "Keiner dokumentiert",
                                      "Letzte Inhaltsmeldung": item.get("data_status") or "Keine dokumentiert",
                                      "Zeitpunkt der Inhaltsmeldung": (content_at.isoformat() if content_at else
                                                                       "Unbekannt" if item.get("data_status") else "—"),
                                      "Anbieter-Wartezeit bis": item.get("retry_after_at") or "Keine bestätigt",
                                      "Anfragen im letzten Lauf": item.get("requests_this_run"),
                                      "Zählertag (UTC)": day if valid_day else "Unbekannt",
                                      "Heute lokal abgeschlossen (UTC)": observed,
                                      "Heute lokal reserviert (UTC)": reserved,
                                      "Heute unbestätigt (UTC)": uncertain,
                                      "Lokale Zählervollständigkeit": completeness,
                                      "Frühere Nutzung unbestätigt": ("Ja" if prior_uncertain is True else "Nein"
                                                                      if same_day and prior_uncertain is False else "Unbekannt"),
                                      "Restkontingent": "Unbekannt",
                                      "Limit": "25 Anfragen/Tag (BLS API v1 ohne Registrierung)" if host == "api.bls.gov" else "Unbekannt",
                                      "Rücksetzung": "Unbekannt",
                                      "Nachweis": "BLS API FAQ; Restbudget nicht bestätigt" if host == "api.bls.gov" else "Lokal gezählte Abrufe; kein bestätigtes Anbieter-Restbudget"})
            render_table(st, provider_rows, hide_index=True, use_container_width=True, title='Anbieter & Kontingente', key="fx_table_provider_budget")
            st.caption("Die letzte Inhaltsmeldung kann aus einem früheren Lauf stammen und bezieht sich auf einen einzelnen Abruf. "
                       "Ohne gespeicherten Zeitpunkt bleibt ihr Alter unbekannt. Ein erfolgreicher HTTP-Abruf bestätigt keine gültigen Fachdaten.")
            st.caption("Anbieter-Reservierungen sind kumulativ und enthalten abgeschlossene sowie unbestätigte Versuche; "
                       "die drei Zähler werden nicht addiert. Lokal abgeschlossen bezeichnet ein gespeichertes Ende eines Abrufversuchs, "
                       "auch bei Fehlern; kein erfolgreicher Datenabruf und kein bestätigter Verbrauch beim Anbieter. "
                       "Ohne heutigen gültigen Zählertag bleiben aktuelle Tageszahlen unbekannt.")
            api_states, marker_notes = {}, []
            for kind, label in (("attempts", "Versuch"), ("reservations", "Reservierung")):
                markers = data.get("bls_api_" + kind)
                known = isinstance(markers, dict)
                current, older, invalid = set(), set(), False
                if not known:
                    marker_notes.append(label + ": Feld fehlt oder ist ungültig")
                for factor in ("Arbeitsmarkt", "Inflation"):
                    if not known or factor not in markers:
                        continue
                    try:
                        at = timestamp(markers[factor])
                    except OverflowError:
                        at = None
                    if at is None or at > now:
                        marker_notes.append(factor + " (" + label + ": " + ("ungültig" if at is None else "zukünftig") + ")")
                        invalid = True
                    else:
                        (current if at.date() == now.date() else older).add(factor)
                api_states[kind] = {"current": current, "older": older, "known": known and not invalid}

            def factor_count(factors, known):
                count = str(len(factors)) + (" Faktor" if len(factors) == 1 else " Faktoren")
                return count if known else "Unbekannt" + (" (" + count + " bestätigt)" if factors else "")

            attempts, reservations = api_states["attempts"], api_states["reservations"]
            used_factors = attempts["current"] | reservations["current"]
            known_union = attempts["known"] and reservations["known"]
            daily_factors = (f"{len(used_factors)}/2 Faktoren" if known_union else "Unbekannt"
                             + (f" ({len(used_factors)}/2 Faktoren bestätigt)" if used_factors else ""))
            st.caption("BLS API v1 · heutiger UTC-Tag: abgeschlossene API-Versuche: "
                       + factor_count(attempts["current"], attempts["known"])
                       + "; offene Reservierungen heute: " + factor_count(reservations["current"], reservations["known"])
                       + "; Faktoren mit Versuch oder Reservierung: " + daily_factors + " (jeder Faktor einmal). "
                       + "Ältere offene Reservierungen: " + factor_count(reservations["older"], reservations["known"])
                       + (" (" + ", ".join(sorted(reservations["older"])) + ")" if reservations["older"] else "") + ". "
                       + "Unklare Marken: " + ("; ".join(marker_notes) if marker_notes else "Keine dokumentiert") + ". "
                       "Höchstens ein API-Versuch je Faktor/UTC-Tag, insgesamt höchstens zwei. "
                       "Das offizielle Limit ohne Registrierung beträgt 25 Anfragen/Tag; das Restbudget ist unbekannt. "
                       "Reservierungen werden vor dem Abruf und Versuche nach dessen Ende lokal gespeichert; "
                       "sie sind unabhängig vom Abschluss eines Collector-Laufs. Die Angaben betreffen die ausgewählte lokale Speicherung; "
                       "sie garantieren keine Übernahme nach einem GitHub-Prozessabbruch. "
                       "[BLS API FAQ](https://www.bls.gov/developers/api_FAQs.htm).")
            st.caption("Andere Anwendungen können denselben Schlüssel verwenden. Lokale Zähler sind daher kein Nachweis des gesamten Kontoverbrauchs.")
    # Reuse the status projection: one eligibility decision per displayed
    # observation, including the same deadline, outage state and vintage.
    return rows if return_rows else inflation_table(rows)


def inflation_index(code):
    return {"EUR": "HVPI · EA21", "CHF": "HVPI"}.get(code, "VPI")


def _display_value(row):
    """One eligibility result for the overview, factor tabs and their CSVs."""
    value = number(row["Wert"]) if row["Status"] == "Verfügbar" else None
    if value is None:
        return None, "Gesperrt · " + str(row.get("Grund") or "Aktuelle Bestätigung fehlt")
    status = "Amtlich vorläufig" if row["Veröffentlichungsstatus"] == "Amtlich vorläufig" else "Geprüft"
    if row["Letzter Abruf"] == "Fehlgeschlagen; letzter geprüfter Wert":
        if (row.get("Faktor") == "Geldpolitik"
                and str(row.get("Grund", "")).startswith("Leitzinsprüfung fehlgeschlagen.")):
            return value, status + " · " + row["Grund"]
        status += " · letzter Abruf fehlgeschlagen"
        if (row.get("Währung") == "CHF" and row.get("Faktor") == "Arbeitsmarkt"
                and str(row.get("Grund", "")).startswith(_CH_TIMEOUT)):
            status += " · " + row["Grund"]
    return value, status


def _bond_rate(code, value):
    return (type(value) in (float, int) and (0 if code == "USD" else -5) <= value <= 30
            and value == round(value, 3 if code == "JPY" else 2))


def _archive_rate(code, target, prior, checked):
    """Validate an exact-day point against the quote clock, never the later policy check."""
    from pair_comparison import release_day
    from official_yields import possible_yield_day
    if (not possible_yield_day(code, target) or not isinstance(prior, tuple) or len(prior) != 2
            or not _bond_rate(code, prior[0]) or type(prior[1]) is not datetime):
        return None
    try:
        if prior[1].utcoffset() is None:
            return None
        receipt = prior[1].astimezone(timezone.utc)
        if (receipt <= checked and 0 <= (receipt.date() - target).days < 15
                and target <= release_day(code, receipt)):
            return prior[0]
    except (ValueError, TypeError, OverflowError):
        return None


def _bond_changes(row, value, points):
    """Exact calendar comparisons in basis points. Never substitute a nearby trading day."""
    from datetime import date
    from decimal import Decimal

    code = row["Währung"]
    missing = ("N/A", "N/A", "—", "—")
    checked = _strict_stamp(row.get("Erfolgreich geprüft"))
    if (checked is None or not isinstance(points, dict) or code not in ("USD", "EUR", "JPY")
            or not _bond_rate(code, value) or publication_hold(code, "Geldpolitik")):
        return missing
    try:
        day = date.fromisoformat(row["Referenzperiode"])
        from pair_comparison import release_day
        from official_yields import possible_yield_day
        if (row["Referenzperiode"] != day.isoformat() or not possible_yield_day(code, day)
                or not 0 <= (checked.date() - day).days < 15 or day > release_day(code, checked)):
            return missing
        month_end = day.replace(day=1) - timedelta(days=1)
        month = month_end.replace(day=min(day.day, month_end.day))
        week = day - timedelta(days=7)
    except (ValueError, TypeError, OverflowError):
        return missing

    def change(target):
        prior = _archive_rate(code, target, points.get((code, target)), checked)
        if prior is None:
            return "N/A", "—"
        delta = (Decimal(str(value)) - Decimal(str(prior))) * 100
        label = "0" if not delta else format(delta.normalize(), "+f").replace(".", ",")
        return label + " BP", target.isoformat()

    weekly, week_date = change(week)
    monthly, month_date = change(month)
    return weekly, monthly, week_date, month_date


def _tenor_status(row):
    return "Geprüft · Älterer Stand" if row.get("Aktualität") == "AGING" else "Geprüft"


def bond_table(rows, points=None):
    """Keep live eligibility separate from optional archived comparisons."""
    result = []
    for row in rows:
        if row["Faktor"] != "Geldpolitik":
            continue
        value, status = _display_value(row)
        if value is not None and not _bond_rate(row["Währung"], row["Wert"]):
            value, status = None, "Gesperrt · Zweijahresrendite nicht bestätigt"
        precision = 3 if row["Währung"] == "JPY" else 2
        weekly, monthly, week_date, month_date = _bond_changes(row, value, points)
        from decimal import Decimal
        def tenor(year):
            rate = row.get(f"{year}Y (%)")
            if (value is not None and row["Währung"] in ("USD", "JPY")
                    and _bond_rate(row["Währung"], rate)):
                return rate
        five, ten = tenor(5), tenor(10)
        if value is not None and row.get("Aktualität") == "AGING":
            status += " · Älterer Stand"
        slope = "N/A"
        if ten is not None:
            bp = (Decimal(str(ten)) - Decimal(str(value))) * 100
            slope = (format(bp.normalize(), "+f").replace(".", ",") if bp else "0") + " BP"
        issuer = {"USD": "US Treasury", "JPY": "Japan MOF"}.get(row["Währung"])
        result.append({
            "Währung": row["Währung"], "Status (2Y)": status, "Status (5Y)": _tenor_status(row) if five is not None else "Nicht verfügbar",
            "2Y Rendite": f"{value:.{precision}f} %".replace(".", ",") if value is not None else "N/A",
            "5Y Rendite": f"{five:.{precision}f} %".replace(".", ",") if five is not None else "N/A",
            "10Y Rendite": f"{ten:.{precision}f} %".replace(".", ",") if ten is not None else "N/A",
            "10Y minus 2Y": slope,
            "Veränderung 1W (2Y)": weekly, "Veränderung 1M (2Y)": monthly, "Trend (2Y)": "N/A",
            "Quelle 2Y": row["Quelle"] or "—", "Quelle 5Y": issuer if five is not None else "N/A",
            "Beobachtungstag": row["Referenzperiode"] if value is not None else "—",
            "Vergleichstag 1W": week_date, "Vergleichstag 1M": month_date,
            "Quelle 10Y": issuer if ten is not None else "N/A",
        })
    return result


def macro_table(rows, factor):
    from dashboard_ui import format_macro_rate
    label = {"GDP": "Reales BIP-Wachstum (YoY)", "Arbeitsmarkt": "Arbeitslosenquote"}[factor]
    result = []
    for row in rows:
        if row["Faktor"] != factor:
            continue
        value, status = _display_value(row)
        item = {"Währung": row["Währung"],
                label: format_macro_rate(value),
                "Status": status,
                "Referenzperiode": row["Referenzperiode"] if value is not None else "—"}
        if factor == "Arbeitsmarkt":
            period = row["Messzeitraum"]
            item["Messzeitraum"] = {"M": "Monat", "monthly": "Monat"}.get(period, period) if value is not None else "—"
            item["Einordnung"] = "—" if value is None else "Normal" if value < 6.0 else "Erhöht"
        else:
            item["Klassifikation"] = ("—" if value is None else "Starkes Wachstum" if value > 2.0
                                      else "Moderat" if value > 0.5 else "Schwäche")
        item.update(Quelle=row["Quelle"], Aktualität=row["Aktualität"])
        result.append(item)
    return result


def inflation_table(rows):
    from dashboard_ui import format_macro_rate
    result = []
    for row in rows:
        if row["Faktor"] != "Inflation":
            continue
        code = row["Währung"]
        value, status = _display_value(row)
        result.append({"Währung": code,
                       "Zum Vorjahr": format_macro_rate(value),
                       "Index": inflation_index(code),
                       "Bezugszeitraum": row["Referenzperiode"] if value is not None else "—",
                       "Status": status,
                       "Quelle": row["Quelle"]})
    return result
