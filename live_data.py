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
from source_contracts import PUBLIC_RIGHTS_HOLDS

MODEL = "CORE_V2_8_2026_09"
PATH = Path("live_core_data.json")
FACTORS = {"Geldpolitik": 35, "Inflation": 20, "Arbeitsmarkt": 20, "PMI": 20, "GDP": 5}
CURRENCIES = ("USD", "EUR", "GBP", "JPY", "CHF", "CAD", "AUD", "NZD")
_RENDER_DIRECTORY = ContextVar("fx_live_render_directory", default=None)
STATCAN_PRODUCTS = {
    "Inflation": ("Consumer Price Index, monthly, not seasonally adjusted", "1810000401"),
    "Arbeitsmarkt": ("Labour force characteristics, monthly, seasonally adjusted and trend-cycle", "1410028701"),
    "GDP": ("Gross domestic product, expenditure-based, Canada, quarterly", "3610010401"),
}
OBS_FIELDS = {"value", "policy_rate", "yield_2y", "date", "source", "series_id", "frequency",
              "unit", "seasonal_adjustment", "reference_period", "published_at", "checked_at", "policy_verified_at",
              "next_due_at", "freshness", "m_last", "s_last", "m_ref", "s_ref", "m_src", "s_src"}
OBS_FIELDS.update({"comparison_period_status", "provider_status", "release_date_known", "reference_start", "reference_end", "period_label", "is_estimate", "source_url", "next_due_precision", "needs_hourly_check", "transformation", "publication_basis", "geography", "release_stage", "license", "redistribution_status", "source_title", "bls_release_period", "bls_release_url", "bls_embargo_ends_at", "bls_proof_source", "bls_first_observed_at", "bls_api_raw_value", "bls_fred_raw_value"})


def now_utc():
    return datetime.now(timezone.utc)


def timestamp(value):
    try:
        parsed = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
        return parsed.astimezone(timezone.utc) if parsed.tzinfo else None
    except (TypeError, ValueError):
        return None


def number(value):
    if isinstance(value, bool):
        return None
    try:
        val = float(value)
        return val if math.isfinite(val) else None
    except (TypeError, ValueError, OverflowError):
        return None


def temporary_source_outage(error):
    """Only confirmed temporary transport failures permit bounded cache reuse."""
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
    if age > max_days:
        return "STALE"
    return "AGING" if age > fresh_days or record["freshness"] == "AGING" else "FRESH"


def runtime_directory():
    """Instance-local cache location; computing the path creates no files."""
    identity = hashlib.sha256(str(Path.cwd().resolve()).encode()).hexdigest()[:16]
    return Path(tempfile.gettempdir()) / ("fx-dashboard-live-" + identity)


def _load_file(path):
    try:
        data = json.loads(Path(path).read_text())
        return data if isinstance(data, dict) and data.get("model_version") == MODEL else {}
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
    now = now_utc()
    latest = None
    for candidate in (bundled, shared):
        if candidate is None:
            continue
        completed = timestamp(_load_file(candidate / PATH).get("completed_at"))
        if completed is not None and completed <= now and (latest is None or completed > latest):
            directory, latest = candidate, completed
    return directory


def clear_render_directory():
    """A new Streamlit render may select a newly published generation."""
    _RENDER_DIRECTORY.set(None)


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
        return _bound_policy_deadlines(_load_file(directory / PATH), directory)
    return _load_file(path)


def _bound_policy_deadlines(data, directory):
    """Read-time cap also protects batches written before the collector fix.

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
        verified = timestamp(policy.get("verification_timestamp") or policy.get("verified_at")
                             or policy.get("last_verified_at"))
        completed = timestamp(data.get("completed_at"))
        observation = record.get("observation", {})
        if not isinstance(observation, dict):
            record.update(validation="UNVERIFIED", reason="Leitzins-Aktualitätsbeleg fehlt oder ist widersprüchlich")
            continue
        proofs = policy.get("verification_evidence", [])
        limits = [timestamp(value) for value in
                  (record.get("next_due_at"), observation.get("next_due_at")) if value is not None]
        if isinstance(proofs, list):
            limits.extend(timestamp(p["valid_until"]) for p in proofs
                          if isinstance(p, dict) and "valid_until" in p)
        else:
            limits.append(None)
        if (verified is None or completed is None or verified > completed
                or any(d is None for d in limits)
                or number(policy.get("rate")) is None
                or number(policy.get("rate")) != number(observation.get("policy_rate"))):
            record.update(validation="UNVERIFIED", reason="Leitzins-Aktualitätsbeleg fehlt oder ist widersprüchlich")
            continue
        deadline = min(limits + [verified + timedelta(hours=1)]).isoformat()
        record["next_due_at"] = deadline
        observation.update(next_due_at=deadline, policy_verified_at=verified.isoformat(), needs_hourly_check=True)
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
                candidate, previous = timestamp(incoming[factor]), timestamp(merged.get(factor))
                if candidate is None or (factor in merged and previous is None):
                    merged[factor] = "INVALID"
                elif previous is None or candidate > previous:
                    merged[factor] = candidate.isoformat()
        data[field] = merged
    return data


def _bls_budget_marker(data, kind, factor, now):
    candidates = [data["bls_" + kind + "_" + state][factor]
                  for state in ("attempts", "reservations")
                  if factor in data["bls_" + kind + "_" + state]]
    parsed = [timestamp(value) for value in candidates]
    invalid = any(value is None or value > now for value in parsed)
    return (None if invalid else max(parsed, default=None)), invalid


def eligible(record, now=None, factor=None, currency=None):
    now = now or now_utc()
    if not isinstance(record, dict):
        return False, "Daten fehlen oder sind nicht validiert"
    if record.get("validation") != "VALID":
        return False, record.get("reason") or "Daten fehlen oder Quellenprüfung offen"
    if number(record.get("score")) is None:
        return False, record.get("reason") or "Daten fehlen oder sind nicht validiert"
    observation = record.get("observation")
    if factor is not None and record.get("factor") != factor:
        return False, "Faktor-Zuordnung widersprüchlich"
    factor = factor if factor is not None else record.get("factor")
    if not isinstance(observation, dict) or factor not in FACTORS:
        return False, "Belegte Faktor-Beobachtung fehlt"
    values = ("policy_rate", "yield_2y") if factor == "Geldpolitik" else ("value",)
    if any(number(observation.get(key)) is None for key in values):
        return False, "Ungültiger Beobachtungswert"
    try:
        reference = datetime.strptime(observation.get("date"), "%Y-%m-%d").replace(tzinfo=timezone.utc)
    except (TypeError, ValueError):
        return False, "Referenzperiode fehlt"
    identity = (factor, observation.get("source"), observation.get("series_id"))
    if identity == _JAPAN_CPI_FRONTIER:
        if ((currency is not None and currency != "JPY")
                or _japan_cpi_record_frontier(record, factor, now) is None):
            return False, "Japan-CPI: Originalreihe oder Veröffentlichungsbeleg widersprüchlich"
    if identity in _PERIOD_ONLY_FRONTIER_SERIES:
        if not _ea21_gdp_observation(observation):
            return False, "Eurostat-GDP: Originalreihe oder Quartalsdefinition widersprüchlich"
        if (record.get("next_due_at") is not None
                or observation.get("next_due_at") is not None
                or observation.get("next_due_precision") is not None):
            return False, "Eurostat-GDP: Veröffentlichungstermin nicht belegt"
    if currency == "USD" and factor in ("Inflation", "Arbeitsmarkt"):
        from official_bls import PINNED_DUES, _api_url, _bls_pdf_url, _pdf_url, _raw_decimal, _successor, BlsInvalid
        series = "CPIAUCNS" if factor == "Inflation" else "UNRATE"
        published = timestamp(record.get("published_at"))
        embargo = timestamp(observation.get("bls_embargo_ends_at")) if observation.get("bls_embargo_ends_at") else published
        proof_url = observation.get("bls_release_url")
        api_proof = observation.get("bls_proof_source") == "BLS_API_V1"
        if (observation.get("series_id") != series
                or observation.get("bls_release_period") != reference.strftime("%Y-%m")
                or timestamp(record.get("next_due_at")) is None
                or published is None or embargo is None):
            return False, "Amtlicher BLS-Veröffentlichungsstand oder nächste Fälligkeit fehlt"
        if api_proof:
            period = observation["bls_release_period"]
            first = timestamp(observation.get("bls_first_observed_at"))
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
                    or timestamp(record.get("next_due_at")) != next_due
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
                    or published != embargo or timestamp(record.get("next_due_at")) != next_due
                    or observation.get("source") != "FRED"):
                return False, "Amtlicher BLS-PDF-Beleg oder Veröffentlichungstermin ungültig"
        elif (observation.get("bls_proof_source") not in (None, "DOL_PDF")
              or embargo != published or proof_url != _pdf_url(factor, embargo)):
            return False, "Amtlicher BLS-Veröffentlichungsstand oder nächste Fälligkeit fehlt"
    from source_contracts import KNOWN_RELEASES, KNOWN_SOURCE_CONFLICTS, scheduled_releases
    rights_hold = PUBLIC_RIGHTS_HOLDS.get((currency, factor))
    if rights_hold:
        return False, rights_hold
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
    if reference > now or record.get("freshness") not in ("FRESH", "AGING"):
        return False, "Referenzperiode oder Altersprüfung ungültig"
    if record.get("release_frontier") is not None:
        frontier = _release_frontier(factor, record["release_frontier"])
        if (frontier is None
                or (currency is not None and _RELEASE_FRONTIER_SERIES.get(
                    (factor, frontier["source"], frontier["series_id"])) != currency)
                or (observation.get("source"), observation.get("series_id"))
                != (frontier["source"], frontier["series_id"])):
            return False, "Gespeicherter Veröffentlichungstermin oder Reihenbezug ungültig"
        old_reference = datetime.strptime(frontier["date"], "%Y-%m-%d").replace(tzinfo=timezone.utc)
        latest_reference = datetime.strptime(frontier["latest_date"], "%Y-%m-%d").replace(tzinfo=timezone.utc)
        if reference < latest_reference:
            return False, "Ältere Referenzperiode als bereits geprüft"
        frontier_due = timestamp(frontier["next_due_at"])
        if reference <= old_reference and frontier_due is not None and now >= frontier_due:
            return False, "Bekannte Folge-Veröffentlichung fällig; neue Referenzperiode nicht bestätigt"
    if any(record.get(field) is not None and timestamp(record[field]) is None
           for field in ("published_at", "next_due_at", "checked_at", "expires_at")):
        return False, "Ungültige Zeitangabe"
    checked = timestamp(record.get("checked_at"))
    if checked is None or checked > now:
        return False, "Erfolgreiche Aktualitätsprüfung fehlt"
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
    published = timestamp(record.get("published_at"))
    if published and published > now:
        return False, "Veröffentlichung liegt in der Zukunft"
    due = timestamp(record.get("next_due_at"))
    expires = timestamp(record.get("expires_at"))
    if expires is None or now >= expires:
        return False, "Altersgrenze überschritten"
    if due is not None:
        if now >= due:
            return False, "Neue Veröffentlichung oder Prüfung fällig"
    if (identity in _PERIOD_ONLY_FRONTIER_SERIES or due is None
            or observation.get("needs_hourly_check") is True) and now - checked >= timedelta(hours=1):
        return False, "Aktualität seit über einer Stunde unbestätigt"
    return True, "Geprüft" if not record.get("last_error") else "Gespeicherte Daten gültig; Quelle gestört"


def details(currency, now=None, data=None):
    now = now or now_utc()
    data = load() if data is None else data
    records = data.get("currencies", {}).get(currency, {})
    completed = timestamp(data.get("completed_at"))
    result = {"BCI": None, "_observations": {}, "_freshness": {}, "_live_reasons": {},
              "_blocking_reasons": {}, "_live_checked": completed is not None and completed <= now}
    for factor in FACTORS:
        record = records.get(factor, {})
        record = record if isinstance(record, dict) else {}
        valid, reason = eligible(record, now, factor=factor, currency=currency)
        if not result['_live_checked'] and valid:
            valid, reason = False, 'Kein abgeschlossener Live-Datensatz'
        if valid and (currency, factor) == ("JPY", "Inflation") and _japan_cpi_confirmation_after(record, completed):
            valid, reason = False, "Japan-CPI: Bestätigung nach Abschluss des Live-Datensatzes"
        result[factor] = number(record.get("score")) if valid else None
        result["_freshness"][factor] = current_freshness(record, now, factor) if valid else "UNAVAILABLE"
        result["_observations"][factor] = copy.deepcopy(record.get("observation", {}))
        result["_live_reasons"][factor] = reason
        result["_blocking_reasons"][factor] = None if valid else reason
    result["_missing"] = [factor for factor in FACTORS if result[factor] is None]
    result["_completeness"] = sum(weight for factor, weight in FACTORS.items() if result[factor] is not None)
    return result


def public_observation(observation):
    """Strict field projection; only allowlisted public source URLs persist."""
    result = {}
    for key in OBS_FIELDS:
        value = observation.get(key)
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
        elif isinstance(value, str) and len(value) <= 180 and not any(x in value.lower() for x in ("http", "token=", "key=", "bearer ")):
            result[key] = value
    return result


# Readers accept the JPY frontier before any upgraded writer is deployed.
# Keep the existing writer contract separate during the reader-first rollout.
_JAPAN_CPI_FRONTIER = ("Inflation", "Statistics Japan e-Stat 2025-base headline CPI YoY", "0004052037")
_WRITABLE_RELEASE_FRONTIER_SERIES = {
    ("Arbeitsmarkt", "ABS", "LF:M13.3.1599.20.AUS.M"): "AUD",
    ("GDP", "ABS", "ANA_AGG:M1.GPM.20.AUS.Q"): "AUD",
    ("Arbeitsmarkt", "Stats NZ", "HLFS:unemployment_rate:Total:SA:Q"): "NZD",
    ("GDP", "Stats NZ GDP expenditure", "SNEQ.SG02RSC00B15"): "NZD",
    ("GDP", "Eurostat", "namq_10_gdp:Q.CLV_PCH_SM.SCA.B1GQ.EA21"): "EUR",
}
_RELEASE_FRONTIER_SERIES = {**_WRITABLE_RELEASE_FRONTIER_SERIES, _JAPAN_CPI_FRONTIER: "JPY"}

# The original EA21 series supplies observations without a confirmed release
# calendar. Keep its observed quarter floor without inventing a release time.
_PERIOD_ONLY_FRONTIER_SERIES = {
    ("GDP", "Eurostat", "namq_10_gdp:Q.CLV_PCH_SM.SCA.B1GQ.EA21"),
}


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


def _japan_cpi_due_precision(due, precision):
    if precision is None:
        return True  # An older known UTC deadline may lack a precision label.
    if due is None or not isinstance(precision, str):
        return False
    from zoneinfo import ZoneInfo
    expected = {"date_only_start_of_JP_day": (0, 0), "official_scheduled_time": (8, 30)}.get(precision)
    local = due.astimezone(ZoneInfo("Asia/Tokyo"))
    return (local.hour, local.minute) == expected and local.second == local.microsecond == 0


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
    japan_cpi = identity == _JAPAN_CPI_FRONTIER
    if (identity not in _RELEASE_FRONTIER_SERIES or latest < reference
            or (due is None and not (period_only or japan_cpi))
            or (candidate.get("next_due_at") is not None and due is None)):
        return None
    precision = candidate.get("next_due_precision")
    if japan_cpi:
        from zoneinfo import ZoneInfo
        if (reference.day != 1 or reference != latest or not _japan_cpi_due_precision(due, precision)
                or (due is not None and due.astimezone(ZoneInfo("Asia/Tokyo")).date().replace(day=1) <= reference)):
            return None
    if period_only:
        import calendar
        if (any(day.month not in (3, 6, 9, 12) or day.day != calendar.monthrange(day.year, day.month)[1]
                for day in (reference, latest))
                or candidate.get("next_due_at") is not None or precision is not None):
            return None
    return {"source": identity[1], "series_id": identity[2], "date": reference.isoformat(),
            "latest_date": latest.isoformat(),
            "next_due_at": due.isoformat() if due is not None else None,
            "next_due_precision": precision if japan_cpi or precision in (
                "official_scheduled_time", "date_only_start_of_NZ_day", "date_only_start_of_AU_day") else None}


def _japan_cpi_observation_frontier(factor, observation, now=None):
    """Require the identity and public metadata of the original CPI proof."""
    if (not isinstance(observation, dict)
            or (factor, observation.get("source"), observation.get("series_id")) != _JAPAN_CPI_FRONTIER):
        return None
    candidate = _release_frontier(factor, observation)
    value = number(observation.get("value"))
    observed_at = timestamp(observation.get("checked_at"))
    if (candidate is None
            or observation.get("reference_period") != candidate["date"][:7]
            or observation.get("source_url") != "https://www.e-stat.go.jp/en/stat-search/database?layout=dataset&statdisp_id=0004052037"
            or observation.get("unit") != "percent_yoy" or observation.get("frequency") != "monthly"
            or observation.get("seasonal_adjustment") != "unadjusted"
            or observed_at is None or value is None or not -25 <= value <= 25):
        return None
    try:
        released = datetime.strptime(observation.get("release_date_known"), "%Y-%m-%d").date()
    except (TypeError, ValueError):
        return None
    from official_inflation import _japan_cpi_scheduled_at
    from zoneinfo import ZoneInfo
    release_at = _japan_cpi_scheduled_at(released.isoformat())
    due = timestamp(candidate["next_due_at"])
    if (released.isoformat() != observation.get("release_date_known")
            or candidate["date"][:7] >= released.strftime("%Y-%m") or release_at > observed_at
            or (now is not None and observed_at > now)
            or (due is not None and released >= due.astimezone(ZoneInfo("Asia/Tokyo")).date())):
        return None
    return candidate


def _japan_cpi_record_frontier(record, factor, now=None):
    candidate = _japan_cpi_observation_frontier(factor, record.get("observation"), now)
    return (candidate if candidate is not None
            and timestamp(record.get("next_due_at")) == timestamp(candidate["next_due_at"]) else None)


def _japan_cpi_confirmation_after(record, bound):
    """A later confirmation cannot be attributed to an older batch."""
    observation = record.get("observation") if isinstance(record, dict) else None
    if (bound is None or not isinstance(observation, dict)
            or ("Inflation", observation.get("source"), observation.get("series_id")) != _JAPAN_CPI_FRONTIER):
        return False
    confirmed = timestamp(observation.get("checked_at"))
    return confirmed is not None and confirmed > bound


def japan_cpi_reader_proof(data, now=None):
    """Exercise both loaded readers on a genuine legacy proof, without writes."""
    now = now or now_utc()
    try:
        completed = timestamp(data.get("completed_at"))
        record = data["currencies"]["JPY"]["Inflation"]
        checked = timestamp(record.get("checked_at"))
        confirmed = timestamp(record["observation"].get("checked_at"))
        if (data.get("model_version") != MODEL or completed is None or completed > now or checked is None or confirmed is None
                or max(checked, confirmed) > completed or record.get("release_frontier") is not None):
            return None
        proof_at = max(checked, confirmed)
        frontier = _japan_cpi_record_frontier(record, "Inflation", proof_at)
        if (frontier is None or frontier["next_due_at"] is None or frontier["next_due_precision"] is None
                or not eligible(record, proof_at, "Inflation", "JPY")[0]):
            return None
        # The actual record stays untouched. Exercise a B-shaped copy at its
        # own real proof time, not as a claim that the rate is current today.
        probe = copy.deepcopy(record)
        probe["release_frontier"] = frontier
        if not eligible(probe, proof_at, "Inflation", "JPY")[0]:
            return None
        probe["observation"]["reference_period"] = None
        if eligible(probe, proof_at, "Inflation", "JPY")[0]:
            return None
        probe["observation"]["reference_period"] = record["observation"]["reference_period"]
        probe["next_due_at"] = None
        probe["observation"].update(next_due_at=None, next_due_precision=None)
        if eligible(probe, timestamp(frontier["next_due_at"]), "Inflation", "JPY") != (
                False, "Bekannte Folge-Veröffentlichung fällig; neue Referenzperiode nicht bestätigt"):
            return None
        import shared_snapshot
        from official_inflation import _japan_cpi_scheduled_at
        shared_snapshot._validate_frontier(frontier, "JPY", "Inflation", completed)
        impossible = dict(frontier, next_due_at=_japan_cpi_scheduled_at(frontier["date"]).isoformat(),
                          next_due_precision="official_scheduled_time")
        try:
            shared_snapshot._validate_frontier(impossible, "JPY", "Inflation", completed)
        except shared_snapshot.Invalid:
            pass
        else:
            return None
        return {"reader_checked_at": now.astimezone(timezone.utc).isoformat(),
                "source_verified_at": confirmed.isoformat(), "completed_at": completed.isoformat(),
                "period": frontier["date"][:7]}
    except (AttributeError, ImportError, KeyError, TypeError, ValueError, OverflowError):
        return None


def build_record(factor, score, observation, freshness, checked_at, previous=None, validation="VALID", reason=None):
    """Keep release knowledge independent of unsuccessful observation checks."""
    record = _build_record(factor, score, observation, freshness, checked_at,
                           previous, validation, reason)
    frontier = None
    if isinstance(previous, dict):
        frontier = _release_frontier(factor, previous.get("release_frontier"))
        if frontier is not None and (factor, frontier["source"], frontier["series_id"]) == _JAPAN_CPI_FRONTIER:
            # Never learn or advance JPY release metadata in this old writer.
            # A pre-existing qualified packet's frontier is read-only here.
            record["release_frontier"] = frontier
            return record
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
                                    and eligible(previous, old_checked, factor=factor,
                                                 currency=_RELEASE_FRONTIER_SERIES[old_identity])[0])
                if (old_identity in _WRITABLE_RELEASE_FRONTIER_SERIES
                        and ((known is not None and old_identity not in _PERIOD_ONLY_FRONTIER_SERIES) or qualified_period)):
                    old["next_due_at"] = known.isoformat() if known is not None else None
                    frontier = _release_frontier(factor, old)
    current = record.get("observation", {})
    identity = (factor, current.get("source"), current.get("series_id"))
    checked = timestamp(checked_at)
    valid = (record.get("validation") == "VALID"
             and identity in _WRITABLE_RELEASE_FRONTIER_SERIES
             and eligible(record, checked, factor=factor,
                          currency=_RELEASE_FRONTIER_SERIES[identity])[0])
    if frontier is not None:
        old_identity = (factor, frontier["source"], frontier["series_id"])
        # A successor satisfies the old deadline, but never erases its period floor.
        if valid and identity == old_identity and current["date"] > frontier["date"]:
            latest = max(frontier["latest_date"], current["date"])
            if current["date"] >= frontier["latest_date"]:
                frontier = _release_frontier(factor, current) or frontier
            frontier["latest_date"] = latest
        elif record.get("validation") == "VALID" and identity == old_identity:
            due = timestamp(current.get("next_due_at"))
            known = timestamp(frontier["next_due_at"])
            if known is not None and (current.get("next_due_at") is None or (due is not None and due > known)):
                current = dict(current)
                current.update(next_due_at=frontier["next_due_at"],
                               next_due_precision=frontier["next_due_precision"],
                               needs_hourly_check=True)
                record.update(observation=current, next_due_at=frontier["next_due_at"])
            elif (due is not None and (known is None or due < known)
                  and (valid or identity not in _PERIOD_ONLY_FRONTIER_SERIES)):
                latest = frontier["latest_date"]
                frontier = _release_frontier(factor, current)
                frontier["latest_date"] = max(latest, frontier["latest_date"])
    elif valid:
        frontier = _release_frontier(factor, current)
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
    if not isinstance(record, dict):
        return False
    observation = record.get("observation")
    if not isinstance(observation, dict) or observation.get("needs_hourly_check") is True:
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


def collect(app, path=PATH):
    """One cold collector run; only individually qualified observations publish."""
    from source_contracts import validate_fred_metadata
    from official_bls import BlsInvalid, REPORTS, _raw_decimal, fetch_release_state
    from provider_transport import CollectorTransport
    previous = load(path)
    checked_at = now_utc().isoformat()
    data = {"model_version": MODEL, "last_attempt_at": checked_at, "currencies": {}}
    metadata = {}
    session = app.requests if isinstance(getattr(app, "requests", None), CollectorTransport) else http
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
            {"period": confirmed_period, "embargo_ends_at": prior_obs.get("bls_embargo_ends_at") or prior.get("published_at"),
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
            if (currency, factor) in PUBLIC_RIGHTS_HOLDS:
                continue
            prior = prior_records.get(factor)
            if not record_not_due(prior, currency, factor, now_utc()):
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
                          if factor not in retained and (currency, factor) not in PUBLIC_RIGHTS_HOLDS)
        raw = app.compute_currency_details(currency, include_context=False,
                                          factors_to_refresh=requested) if requested else {}
        data["currencies"][currency] = {}
        for factor in FACTORS:
            rights_hold = PUBLIC_RIGHTS_HOLDS.get((currency, factor))
            if rights_hold:
                # Do not request, score or republish a third-party yield while
                # its public reuse rights are unresolved, even from old cache.
                data["currencies"][currency][factor] = {
                    "factor": factor, "score": None, "validation": "UNVERIFIED",
                    "reason": rights_hold, "last_attempt_at": checked_at,
                    "observation": {},
                }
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
                    if now_utc() >= timestamp(state["next_due_at"]):
                        validation, reason = "UNVERIFIED", "Neue BLS-Veröffentlichung fällig; Folgeperiode nicht bestätigt"
            if factor == "PMI":
                validation, reason = "UNVERIFIED", "PMI: Survey-Identität und öffentliche Nutzungsrechte noch nicht bestätigt"
                if currency in ("USD", "EUR", "GBP", "JPY", "CAD", "AUD"):
                    reason = "PMI: Anbieterfreigabe für automatisierten Abruf und öffentliche Nutzung fehlt"
                else:
                    reason = "PMI: Nutzungsfreigabe für beide Original-Erhebungen noch nicht nachgewiesen"
            elif factor in ("Arbeitsmarkt", "GDP") and currency not in ("EUR", "GBP") and not (factor == "Arbeitsmarkt" and currency in ("CHF", "NZD", "JPY", "CAD")) and currency not in ("AUD", "JPY", "CAD") and not (factor == "GDP" and currency in ("CHF", "USD", "NZD")):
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
                        validation, reason = "UNVERIFIED", "Amtliche Treasury-Renditereihe widersprüchlich oder ungeprüft"
                    elif source.endswith("SOURCE_UNAVAILABLE"):
                        validation, reason = "SOURCE_UNAVAILABLE", "Treasury-Quelle vorübergehend nicht erreichbar"
                elif currency == "USD":
                    contract = fred_contract("DGS2", factor)
                    if contract is not True:
                        validation = "SOURCE_UNAVAILABLE" if contract is None and validation == "VALID" and number(raw.get(factor)) is not None else "UNVERIFIED"
                        reason = "Rendite-Metadatenquelle vorübergehend nicht erreichbar" if validation == "SOURCE_UNAVAILABLE" else "Rendite-Rohdaten oder Metadaten nicht bestätigt"
                if currency == "USD" and source.startswith("US Treasury"):
                    old = prior_records.get(factor)
                    old_obs = old.get("observation", {}) if isinstance(old, dict) else {}
                    official_urls = {
                        "https://home.treasury.gov/resource-center/data-chart-center/interest-rates/pages/xml?data=daily_treasury_yield_curve",
                        "https://home.treasury.gov/resource-center/data-chart-center/interest-rates/TextView?type=daily_treasury_yield_curve",
                    }
                    if (isinstance(old_obs, dict) and old_obs.get("source_url") in official_urls
                            and observation.get("source_url") in official_urls
                            and old_obs.get("source_url") != observation.get("source_url")
                            and old_obs.get("date") == observation.get("date")
                            and number(old_obs.get("yield_2y")) is not None
                            and number(observation.get("yield_2y")) is not None
                            and number(old_obs["yield_2y"]) != number(observation["yield_2y"])):
                        validation, reason = "UNVERIFIED", "Amtliche Treasury-Ausgaben widersprechen sich für denselben Tag"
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
                policy_now = now_utc()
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
                    validation, reason = "UNVERIFIED", "RBNZ: Freigabe für automatisierten Zugriff fehlt; 2J-Rendite ebenfalls ungeprüft"
                elif validation == "VALID" and number(observation.get("yield_2y")) is None:
                    reason = "Keine aktuell geprüfte 2J-Rendite mit passender Definition verfügbar"
            if validation == "VALID":
                observation.setdefault("unit", "percent per annum" if factor == "Geldpolitik" else "percent YoY" if factor in ("Inflation", "GDP") else "percent of labour force")
                if factor in ("Arbeitsmarkt", "GDP"):
                    observation.setdefault("seasonal_adjustment", "SA")
                elif factor == "Inflation":
                    observation.setdefault("seasonal_adjustment", "NSA")
            record = build_record(factor, raw.get(factor), observation,
                raw.get("_freshness", {}).get(factor, "UNAVAILABLE"), checked_at,
                previous.get("currencies", {}).get(currency, {}).get(factor), validation, reason)
            data["currencies"][currency][factor] = record
    counts = [eligible(record, factor=factor, currency=currency)[0]
              for currency, records in data["currencies"].items() for factor, record in records.items()]
    data["eligible_factors"] = sum(counts)
    data["status"] = "SUCCESS" if all(counts) else "PARTIAL" if any(counts) else "FAILED"
    data["completed_at"] = now_utc().isoformat()
    save(data, path)
    return {"status": data["status"], "eligible_factors": sum(counts), "total_factors": 40,
            "completed_at": data["completed_at"]}


def _freshness_check_label(record, observation, now):
    """Display the earliest existing freshness boundary, without qualifying data."""
    checked = timestamp(record.get("checked_at"))
    expires = timestamp(record.get("expires_at"))
    due = timestamp(record.get("next_due_at"))
    if (checked is None or checked > now or expires is None
            or (record.get("next_due_at") is not None and due is None)):
        return "Nicht bestätigt"
    deadlines = [(expires, "Altersgrenze; neuerer Wert erforderlich")]
    if due is not None:
        deadlines.append((due, "Quellenfrist"))
    if due is None or observation.get("needs_hourly_check") is True:
        deadlines.append((checked + timedelta(hours=1), "stündliche Prüfung"))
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


def render_status(st, authorized=False, base="USD", quote="EUR"):
    data = load()
    checked = timestamp(data.get("completed_at"))
    now = now_utc()
    completed = checked is not None and checked <= now
    st.caption("LIVE-ANALYSE · G8 · Fundamentaler Horizont: 1–2 Wochen")
    if not completed:
        st.error("Noch kein geprüfter Live-Datensatz vorhanden. Paar-Signale sind gesperrt.")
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
            valid, reason = eligible(record, now, factor=factor, currency=currency)
            if not completed and valid:
                valid, reason = False, "Kein abgeschlossener Live-Datensatz"
            if valid and (currency, factor) == ("JPY", "Inflation") and _japan_cpi_confirmation_after(record, checked):
                valid, reason = False, "Japan-CPI: Bestätigung nach Abschluss des Live-Datensatzes"
            observation = record.get("observation", {})
            rights_hold = (currency, factor) in PUBLIC_RIGHTS_HOLDS
            bls_embargo = (observation.get("bls_embargo_ends_at") or record.get("published_at")
                           if currency == "USD" and factor in ("Inflation", "Arbeitsmarkt")
                           and observation.get("bls_release_url") else None)
            bls_api_first = (observation.get("bls_first_observed_at")
                             if observation.get("bls_proof_source") == "BLS_API_V1" else None)
            next_source_date = record.get("next_due_at") if timestamp(record.get("next_due_at")) else "Unbekannt"
            day_start_labels = {"date_only_start_of_NZ_day": "Neuseeland", "date_only_start_of_JP_day": "Japan",
                                "date_only_start_of_AU_day": "Australien", "date_only_start_of_CA_Eastern_day": "Kanada (Eastern Time)",
                                "date_only_start_of_EU_day": "Luxemburg"}
            if next_source_date != "Unbekannt" and observation.get("next_due_precision") in day_start_labels:
                next_source_date += (" (vorsorglich ab Tagesbeginn " + day_start_labels[observation["next_due_precision"]]
                                     + "; Veröffentlichungsuhrzeit unbekannt)")
            rows.append({"Währung": currency, "Faktor": factor,
                         "Status": "Verfügbar" if valid else "Gesperrt", "Grund": reason,
                         "Aktualität": current_freshness(record, now, factor) if valid else "UNAVAILABLE",
                         "Letzter Abruf": ("Fehlgeschlagen; letzter geprüfter Wert" if number(record.get("score")) is not None else "Fehlgeschlagen; kein geprüfter Wert") if record.get("last_error") else "Siehe Prüfzeit",
                         "Wert": None if not valid or rights_hold else observation.get("yield_2y") if factor == "Geldpolitik" else observation.get("value"),
                         "Leitzins (%)": observation.get("policy_rate") if valid and factor == "Geldpolitik" else None,
                         "Referenzperiode": observation.get("reference_period") or observation.get("date"),
                         "Quelle": observation.get("source"), "Datensatz": observation.get("source_title"), "Einheit": observation.get("unit"),
                         "Quellenlink": public_observation(observation).get("source_url"),
                         "Amtlicher Veröffentlichungsbeleg": public_observation(observation).get("bls_release_url"),
                         "Prüfbasis": observation.get("publication_basis"),
                         "Messzeitraum": observation.get("period_label") or observation.get("frequency"),
                         "Veröffentlichungsstatus": "Amtlich vorläufig" if observation.get("is_estimate") is True or any(flag in str(observation.get("provider_status") or "").split() for flag in ("e", "p")) else observation.get("provider_status") or "Keine Vorläufigkeitskennzeichnung gemeldet",
                         "Veröffentlicht": ((str(bls_api_first) + " (erster BLS-API-Abruf; tatsächliche Veröffentlichungszeit unbekannt)")
                                           if bls_api_first else (str(bls_embargo) + " (Embargo-Ende; Uploadzeit unbekannt)")
                                           if bls_embargo else record.get("published_at")
                                           or (str(observation["release_date_known"]) + " (Uhrzeit unbekannt)" if observation.get("release_date_known") else "Unbekannt")),
                         "Erfolgreich geprüft": record.get("checked_at") or "Nicht bestätigt",
                         "Leitzins erfolgreich geprüft": observation.get("policy_verified_at") if factor == "Geldpolitik" else None,
                         "Nächster Quellentermin": next_source_date,
                         "Aktualitätsprüfung fällig": _freshness_check_label(record, observation, now)})
    available = sum(row["Status"] == "Verfügbar" for row in rows)
    retained = sum(row["Status"] == "Verfügbar" and row["Letzter Abruf"] == "Fehlgeschlagen; letzter geprüfter Wert" for row in rows)
    st.caption(f"Aktuell zulässig: {available}/40 CORE-Faktoren · davon {retained} nach fehlgeschlagenem Abruf aus dem geprüften Zwischenspeicher · {40 - available} gesperrt.")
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
            item[label] = f"{value:.2f} · {row['Referenzperiode']}" if row["Status"] == "Verfügbar" and value is not None else "—"
            if item[label] != "—" and row["Veröffentlichungsstatus"] == "Amtlich vorläufig":
                item[label] += " (vorläufig)"
            if item[label] != "—" and factor == "Inflation" and currency in ("EUR", "CHF"):
                item[label] += " · HICP · EA21 fix" if currency == "EUR" else " · HICP"
        overview.append(item)
    from dashboard_ui import render_overview, render_table, render_csv
    render_overview(st, overview, rows, base, quote)
    with st.expander("Fundamentaldaten · CSV-Export", expanded=False):
        render_csv(st, overview, key="fx_overview_export")
    st.caption("Wert · Referenzperiode. Einzelne geprüfte Daten bleiben unabhängig von der Paar-Freigabe sichtbar. — bedeutet fehlend, ungeprüft oder aktuell nicht freigegeben. Arbeitsmarkt-Messzeiträume und Quellen stehen unten; die britische Quote misst drei Monate, CHF und NZD ein Quartal. Keine Handelssignale aus dieser Tabelle ableiten.")
    st.caption("This product uses the FRED® API but is not endorsed or certified by the Federal Reserve Bank of St. Louis.")
    st.caption("Nutzungsbedingungen dieser Anwendung: Mit der Nutzung stimmen Nutzer den "
               "[FRED® API Terms of Use](https://fred.stlouisfed.org/docs/api/terms_of_use.html) zu. "
               "Rechte an einzelnen, über FRED abgerufenen Datenreihen sind getrennt zu prüfen.")
    with st.expander("Datenstatus und Quellen · alle 40 CORE-Faktoren", expanded=False):
        weights = "/".join(str(weight) for weight in FACTORS.values())
        st.caption(f"Die Gesamtzahl zählt geprüfte Faktoren; die CORE-Abdeckung je Währung summiert deren Modellgewichte ({weights}). Beides ist keine Trefferwahrscheinlichkeit. Kontext und historische Detailansichten können unvollständig sein; der Live-Datenstatus unten ist maßgeblich.")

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
            for row in rows:
                if row["Währung"] != currency or row["Status"] != "Gesperrt":
                    continue
                prefix = f"{row['Faktor']}:"
                reason = str(row["Grund"]).strip()
                reasons.append(reason if reason.startswith(prefix) else f"{prefix} {reason}")
            if reasons:
                blocked.append({"Währung": currency, "Sperrgründe": "; ".join(reasons)})
        if blocked:
            render_table(st, blocked, hide_index=True, use_container_width=True, title='Sperrgründe je Währung', key="fx_table_currency_blocks")
        else:
            st.caption("Alle 40 Faktoren sind aktuell freigegeben.")
    if authorized:
        with st.expander("Anbieter und Anfragebudget", expanded=False):
            reader_proof = japan_cpi_reader_proof(data, now)
            if reader_proof is None:
                st.caption("Japanische Inflation · Die Vorab-Leseprüfung benötigt eine geeignete Charge im bisherigen Format. "
                           "Nach der Umstellung auf das neue Format entfällt sie.")
            else:
                st.caption("Japanische Inflation · Vorab-Leseprüfung für die einmalige Umstellung auf das neue Format bestanden."
                           + " · Leseprüfung (UTC): " + reader_proof["reader_checked_at"]
                           + " · Ursprüngliche amtliche Prüfung (UTC): " + reader_proof["source_verified_at"]
                           + " · Berichtsmonat " + reader_proof["period"] + " · Frühere Datencharge: " + reader_proof["completed_at"]
                           + " · Keine neue Quellenprüfung oder Signal-Freigabe.")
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
