"""Public, read-only projection of completed collector records for tab 12.

No source payload, arbitrary error text, user field, confidence estimate or
credential-bearing URL from the log belongs in HTML, CSV or JSON downloads.
"""
from copy import deepcopy
from datetime import date, datetime, timedelta, timezone
from functools import lru_cache
import hashlib
import json
import math
from pathlib import Path
import re

from live_data import (CURRENCIES, FACTORS, MODEL, _macro_validation_error, _provisional,
                       _yield_times, requires_hourly_check)
from source_contracts import publication_hold, us_cpi_annual_error


def _check(condition):
    if not condition:
        raise ValueError("Invalid history record")


def _number(value):
    _check(type(value) in (float, int) and math.isfinite(value))
    return value


def _same(value, expected):
    _check(math.isclose(_number(value), expected, rel_tol=0, abs_tol=1e-8))


def _timestamp(value):
    from live_data import _strict_stamp
    parsed = _strict_stamp(value)
    _check(parsed is not None)
    return parsed


def _core(record, currency):
    scores = record["factor_scores"]
    missing = [factor for factor in FACTORS if scores[factor] is None]
    _check(record["missing_factors"] == missing)
    available = {factor: weight for factor, weight in FACTORS.items() if factor not in missing}
    _check(not any(publication_hold(currency, factor) for factor in available))
    for factor, weight in FACTORS.items():
        _same(record["original_weights"][factor], weight)
        if factor in available:
            _check(abs(_number(scores[factor])) <= 100)
    coverage = sum(available.values())
    _same(record["data_quality"], coverage)
    weighted = sum(scores[factor] * weight for factor, weight in available.items())
    return weighted / coverage if coverage >= 50 else None


def _observation_time(observation, completed, checked, hourly):
    """Check the evidence available at capture, never against today's clock."""
    observed = date.fromisoformat(observation["date"])
    _check(observed.isoformat() == observation["date"] and observed <= completed.date())
    # Older records may have only the reference date and the shared batch times.
    # A release_date_known without a timezone is not a UTC timestamp.
    stamps = {}
    for field in ("published_at", "checked_at", "policy_verified_at",
                  "bls_first_observed_at", "bls_embargo_ends_at"):
        if observation.get(field) is not None:
            stamps[field] = _timestamp(observation[field])
            _check(stamps[field] <= completed)
    if "published_at" in stamps and "checked_at" in stamps:
        _check(stamps["published_at"] <= stamps["checked_at"])
    if observation.get("next_due_at") is not None:
        _check(checked < _timestamp(observation["next_due_at"]))
    if hourly:
        for field in ("checked_at", "policy_verified_at"):
            if field in stamps:
                _check(checked - stamps[field] < timedelta(hours=1))


def _weekdays(previous, end):
    """Upper bound on observed trading days in (previous, end]."""
    weeks, remaining = divmod((end - previous).days, 7)
    return 5 * weeks + sum((previous.weekday() + i) % 7 < 5
                            for i in range(1, remaining + 1))


def _check_estimate(code, factor, observation, score, completed, checked, verified):
    """Require the actual release evidence, never a display label by itself."""
    _check(factor in ("GDP", "Inflation", "Arbeitsmarkt"))
    observed_at = _timestamp(observation["checked_at"])
    _check(observed_at <= completed <= checked < observed_at + timedelta(hours=1))
    if verified is not None:
        _check(verified <= observed_at and checked < verified + timedelta(hours=1))
    reference = date.fromisoformat(observation["date"])
    _check(reference <= observed_at.date())
    payload = {"observation": observation, "score": score}
    _check(_macro_validation_error(code, factor, payload, observed_at) is None)
    flag = observation.get("provider_status")
    if (code, factor) == ("USD", "GDP"):
        _check(observation.get("is_estimate") is True and flag is None)
        _check(reference <= _timestamp(observation["published_at"]).date())
        _check(re.fullmatch(r"https://www\.bea\.gov/news/\d{4}/[a-z0-9-]*gdp[a-z0-9-]*",
                            observation["publication_basis"]))
    elif (code, factor) == ("JPY", "GDP"):
        _check(observation.get("is_estimate") is True and flag == "p")
        _check(reference <= date.fromisoformat(observation["release_date_known"]))
    elif observation.get("source") == "Eurostat":
        from official_macro import EUROSTAT_OBS_FLAGS
        _check(isinstance(flag, str) and flag in EUROSTAT_OBS_FLAGS and ("e" in flag or "p" in flag))
    else:
        # An additional publisher needs its own evidence rules.
        _check(False)


# Exact historical spellings, independent of today's eligibility rules. Each
# output is a fixed description of the old hold, never text copied from a row.
_HOURLY = "Aktualität seit über einer Stunde unbestätigt"
_CONTRACT = "Amtlicher Datenvertrag oder Veröffentlichungsstand nicht bestätigt"
_UNCONFIRMED = "Reihe oder Veröffentlichungsstand nicht bestätigt"
_ARCHIVED_REASONS = (
    ("Geldpolitik", ("AUD", "CHF", "GBP"),
     "Keine aktuell geprüfte 2J-Rendite mit passender Definition verfügbar",
     "Passende Zweijahresrendite nicht bestätigt"),
    ("Geldpolitik", ("CHF", "EUR", "JPY", "USD"),
     "Aktuelle Leitzinsprüfung fehlt", "Leitzinsprüfung fehlte"),
    ("Geldpolitik", ("GBP",), "Auswahl und Wechsel der zweijährigen Referenzanleihe ungeklärt",
     "Auswahl und Wechsel der Referenzanleihe ungeklärt"),
    ("Geldpolitik", ("CHF",), "Die SNB-Spotkurve belegt keine zweijährige Schlussrendite",
     "Zweijährige Schlussrendite nicht belegt"),
    ("Geldpolitik", ("CAD",), "2J-Rendite: öffentliche Weiterverwendung der CanDeal/BoC-Reihe nicht geklärt",
     "Öffentliche Nutzung der Zweijahresrendite ungeklärt"),
    ("Geldpolitik", ("AUD",), "F2 erscheint wöchentlich. Berechnung der Zweijahresreihe ungeklärt",
     "Wöchentliche F2-Reihe, Berechnung des Zweijahreswerts ungeklärt"),
    ("Geldpolitik", ("AUD",), "Die RBA veröffentlicht den interpolierten Zweijahrespunkt in F2 wöchentlich. "
     "Eine täglich bestätigte Referenzanleihe fehlt", "Tägliche Zweijahresrendite nicht bestätigt"),
    ("Geldpolitik", ("NZD",), "RBNZ: Freigabe für automatisierten Zugriff fehlt; 2J-Rendite ebenfalls ungeprüft",
     "Automatischer Zugriff nicht freigegeben und Zweijahresrendite ungeprüft"),
    ("Geldpolitik", ("USD",), "Amtliche Treasury-Renditereihe widersprüchlich oder ungeprüft",
     "Treasury-Rendite widersprüchlich oder ungeprüft"),
    ("GDP", ("AUD", "CAD", "CHF"), _HOURLY, "Stündliche Bestätigung fehlte"),
    ("Arbeitsmarkt", ("AUD", "CHF"), _HOURLY, "Stündliche Bestätigung fehlte"),
    ("Inflation", ("CAD",), _HOURLY, "Stündliche Bestätigung fehlte"),
    ("GDP", ("AUD", "CAD", "JPY", "USD"), _CONTRACT, _UNCONFIRMED),
    ("Arbeitsmarkt", ("JPY",), _CONTRACT, _UNCONFIRMED),
    ("Inflation", ("CAD",), "Daten fehlen oder Berechnung nicht bestätigt",
     "Daten fehlten oder Berechnung nicht bestätigt"),
    ("Inflation", ("CHF",), "Amtlicher Inflations-Datenvertrag nicht bestätigt",
     "Amtliche Inflationsreihe nicht bestätigt"),
    ("Inflation", ("USD",), "FRED-Periode entspricht nicht der neuesten amtlichen BLS-Ausgabe",
     "FRED und amtliche Ausgabe betrafen unterschiedliche Zeiträume"),
    ("Inflation", ("JPY",), "Neue nationale CPI-Veröffentlichung fällig; neue Referenzperiode noch unbestätigt",
     "Neue Ausgabe fällig, Berichtsmonat unbestätigt"),
)


def _archive_notices(code, factor):
    if factor == "PMI":
        label = ("Nutzungsfreigabe für beide Original-Erhebungen noch nicht nachgewiesen"
                 if code in ("CHF", "NZD")
                 else "Anbieterfreigabe für automatisierten Abruf und öffentliche Nutzung fehlt")
        yield "PMI: " + label, label
    for field, codes, source, label in _ARCHIVED_REASONS:
        if factor == field and code in codes:
            yield source, label


def _archived_hold(code, factor, status):
    for source, label in _archive_notices(code, factor):
        if status == "Gesperrt: " + source:
            return "Gesperrt · " + label
    return "Gesperrt"


def archived_gap_labels(row):
    """Use only the closed labels of this projected currency and missing factor."""
    if (not isinstance(row, dict) or row.get("currency") not in CURRENCIES
            or not isinstance(row.get("missing_factors"), list)
            or not isinstance(row.get("observations"), dict)):
        return []
    labels = []
    code = row["currency"]
    for factor in FACTORS:
        observation = row["observations"].get(factor)
        if factor not in row["missing_factors"] or not isinstance(observation, dict):
            continue
        status = observation.get("_display_status")
        for _, label in _archive_notices(code, factor):
            if status == "Gesperrt · " + label:
                name = "BIP" if factor == "GDP" else factor
                if factor == "PMI":
                    label = ("Nutzung der Originalumfragen nicht bestätigt" if code in ("CHF", "NZD")
                             else "Freigabe für Abruf und Anzeige fehlte")
                labels.append(name + " · " + label)
                break
    return labels


def _currency(key, record, now):
    code = record["currency"]
    day = date.fromisoformat(record["date"]).isoformat()
    _check(code in CURRENCIES and key == f"CURR_{code}_{day}_{MODEL}")
    _check(record["type"] == "CURRENCY" and record["model_version"] == MODEL)
    completed = _timestamp(record["collector_completed_at"])
    checked = _timestamp(record["eligibility_checked_at"])
    _check(completed <= checked <= now and checked.date().isoformat() == day)
    value = _core(record, code)
    if value is None:
        _check(record["core_score"] is None and record["core_status"] == "INSUFFICIENT DATA")
    else:
        _same(record["core_score"], value)
        _check(record["core_status"] == "VALID")
    # Keep only closed vocabularies. Never forward free-form rejection text.
    missing = record["missing_factors"]
    checks = record.get("factor_checked_at")
    if "factor_checked_at" in record:
        _check(isinstance(checks, dict) and set(checks) == set(FACTORS).difference(missing))
    gaps, estimates = [], []
    blocked = {}
    for factor in FACTORS:
        observation = record["observations"][factor]
        _check(isinstance(observation, dict))
        status = observation["_display_status"]
        if factor in missing:
            _check(isinstance(status, str) and status.startswith("Gesperrt:"))
            blocked[factor] = {"_display_status": _archived_hold(code, factor, status)}
        else:
            if code == "USD" and factor == "Inflation":
                _check(us_cpi_annual_error(observation, record) is None)
            estimate = _provisional(observation)
            if status == "Amtlich vorläufig":
                _check(estimate and checks is not None)
            else:
                # Older writers labelled checked estimates as "Geprüft".
                _check(status == "Geprüft" and (not estimate or checks is None))
            hourly = requires_hourly_check(factor, observation)
            _observation_time(observation, completed, checked, hourly)
            verified = None
            if checks is not None:
                verified = _timestamp(checks[factor])
                _check(verified <= completed)
                if hourly or observation.get("next_due_at") is None:
                    _check(checked - verified < timedelta(hours=1))
            elif hourly and not (observation.get("checked_at") or observation.get("policy_verified_at")):
                gaps.append(factor)
            if factor == "Geldpolitik" and observation.get("release_date_known") is not None:
                # A later batch completion cannot make tomorrow's local release
                # available at an earlier individual check.
                _check(_yield_times(code, observation, verified or completed))
            if estimate:
                _check_estimate(code, factor, observation, record["factor_scores"][factor],
                                completed, checked, verified)
                estimates.append(factor)
    # The live writer never evaluates a market regime. Keep only its fixed
    # status, never an old market label, user text or a contradictory context.
    context = ("Context nicht geprüft" if record.get("regime") == "Context nicht geprüft"
               and all(record.get(name) is None for name in
                       ("correction_score", "trend_score", "surprise_score", "context_score")) else None)
    return {
        "currency": code, "date": day, "model_version": MODEL,
        **({"regime": context} if context is not None else {}),
        "collector_completed_at": completed.isoformat(), "eligibility_checked_at": checked.isoformat(),
        "hourly_without_timestamp": gaps, "provisional_factors": estimates,
        "core_score": record["core_score"], "core_status": record["core_status"],
        "data_quality": record["data_quality"], "missing_factors": missing,
        "observations": blocked,
        "factor_scores": {factor: record["factor_scores"][factor] for factor in FACTORS},
    }


def _pair(key, record, now):
    status = record["outcome_status"]
    _check(status in ("OPEN", "COMPLETED"))
    meta = record["metadata"]
    base, quote = meta["base_currency"], meta["quote_currency"]
    _check(base in CURRENCIES and quote in CURRENCIES and base != quote)
    pair = f"{base}/{quote}"
    day = date.fromisoformat(meta["date"])
    completed = _timestamp(meta["collector_completed_at"])
    checked = _timestamp(meta["eligibility_checked_at"])
    _check(completed <= checked <= now and checked.date() == day)
    _check(meta["entry_price_date"] == day.isoformat() and day.weekday() < 5)
    _check(meta["model_version"] == MODEL and meta["pair"] == pair)
    _check(key == meta["snapshot_id"] == f"PAIR_{base}{quote}_{day}_{MODEL}")
    entry = _number(record["entry_price"])
    _check(entry > 0)
    signal = record["pair_signal"]
    for side, code in (("base", base), ("quote", quote)):
        info = record[side + "_currency_details"]
        _check(info["data_quality"] == 100)
        core = _core(info, code)
        _same(info["total_core_score"], core)
        _same(signal[side + "_core"], core)
    delta = signal["base_core"] - signal["quote_core"]
    _same(signal["divergence"], delta)
    label = ("STRONG BUY" if delta >= 50 else "MID BUY" if delta >= 20 else
             "NEUTRAL" if delta > -20 else "MID SELL" if delta > -50 else "STRONG SELL")
    _check(signal["signal"] == label and signal["data_quality"] == 100)
    direction = 0 if label == "NEUTRAL" else 1 if delta > 0 else -1
    from dashboard_ui import signed_score
    row = {"Datum": day.isoformat(), "FX-Paar": pair, "Signal": label,
           "Divergenz": signed_score(delta), "Status": status, "Modellversion": MODEL,
           "Collectorabschluss (gespeichert)": completed.isoformat(),
           "Freigabeprüfung (gespeichert)": checked.isoformat()}
    previous, previous_horizon = day, 0
    pending = False
    for horizon in (1, 3, 5, 10, 15, 20):
        outcome = record["outcomes"][str(horizon)]
        result = outcome["directional_return_pct"]
        if outcome["exit_price"] is None:
            _check(result is None and outcome["exit_date"] is None and outcome["status"] is None
                   and outcome["return_pct"] is None)
            pending = True
            formatted = "Offen" if direction else "Kein Trade"
        else:
            end = date.fromisoformat(outcome["exit_date"])
            price = _number(outcome["exit_price"])
            _check(not pending and previous < end <= now.date() and price > 0 and end.weekday() < 5)
            # A holiday or a missing bar can lengthen the interval. A weekend
            # cannot supply missing observations between two recorded exits.
            _check(_weekdays(previous, end) >= horizon - previous_horizon)
            previous, previous_horizon = end, horizon
            raw_return = (price - entry) / entry * 100
            _same(outcome["return_pct"], round(raw_return, 3))
            if direction:
                expected = direction * raw_return
                _same(result, round(expected, 3))
                _check(outcome["status"] == ("CORRECT" if expected > 0 else "WRONG" if expected < 0 else "NEUTRAL"))
                # The stored percentage is rounded. Only the two verified
                # prices retain the sign of a movement smaller than this unit.
                shown = expected if round(expected, 3) == 0 else result
                formatted = signed_score(shown, digits=3) + "%"
            else:
                _check(result is None and outcome["status"] == "NO_TRADE")
                formatted = "Kein Trade"
        row[f"Rendite {horizon}T"] = formatted
    _check(pending == (status == "OPEN"))
    return row


def public_history(records, now):
    """Reject an invalid document, isolate unusable records, preserve the original."""
    _check(isinstance(records, dict))
    currencies, pairs = [], []
    excluded = {"currency": 0, "pair": 0, "invalid_entry": 0, "unknown": 0}
    for key, record in records.items():
        legacy_pair = isinstance(record, dict) and "pair_signal" in record
        kind = ("currency" if key.startswith("CURR_") else
                "pair" if key.startswith("PAIR_") or legacy_pair else "unknown")
        try:
            if kind == "currency":
                currencies.append((key, _currency(key, record, now)))
            elif kind == "pair":
                pairs.append(_pair(key, record, now))
            else:
                excluded["unknown"] += 1
        except (KeyError, ValueError, TypeError, OverflowError):
            excluded[kind] += 1
            if (kind == "pair" and isinstance(record, dict)
                    and record.get("outcome_error") == "INVALID_ENTRY_PRICE"):
                excluded["invalid_entry"] += 1
    currencies.sort(key=lambda item: item[1]["date"], reverse=True)
    pairs.sort(key=lambda row: row["Datum"], reverse=True)
    return currencies, pairs, excluded


def _unique(items):
    result = dict(items)
    _check(len(items) == len(result))
    return result


# Only collector timestamps and fingerprints of the exact archived records.
# This supplement can annotate a validated row, never admit an excluded one.
_CHECKS_FILE = Path(__file__).with_name("research_data") / "legacy_inflation_checks.json"
_CHECKS_SHA256 = "b06ec5a20f2729b025df599be62d52af9ba02dea9f1dcbd7660fbabea7c88cac"


def _legacy_checks(path, expected=_CHECKS_SHA256):
    try:
        if path.is_symlink() or path.stat().st_size > 16384:
            return {}
        raw = path.read_bytes()
        if hashlib.sha256(raw).hexdigest() != expected:
            return {}
        return json.loads(raw, object_pairs_hook=_unique)
    except (OSError, ValueError):
        return {}


def _annotate_checks(rows, records, clocks):
    for key, row in rows:
        gaps = row["hourly_without_timestamp"]
        if "Inflation" not in gaps or row["currency"] not in ("GBP", "CAD"):
            continue
        try:
            canonical = json.dumps(records[key], sort_keys=True, separators=(",", ":"), allow_nan=False)
            stamp = _timestamp(clocks[hashlib.sha256(canonical.encode()).hexdigest()])
            if (stamp <= _timestamp(row["collector_completed_at"])
                    and _timestamp(row["eligibility_checked_at"]) - stamp < timedelta(hours=1)):
                row["archived_inflation_check"] = stamp.isoformat()
                gaps.remove("Inflation")
        except (KeyError, ValueError, TypeError, OverflowError):
            continue


# Only fingerprints and original collector check times. These rows predate
# factor_checked_at. Never infer a yield check time from a policy check.
_YIELD_CHECKS = _CHECKS_FILE.with_name("legacy_yield_checks.json")
_YIELD_SHA256 = "e428308d93faf67a09335ac999b621fceb7254473ddb8999c06a519980f0af3b"


def _yield_points(rows, records, clocks):
    """Project only validated nominal two-year observations for descriptive changes."""
    from live_data import _monetary_score_matches, _verified_2y

    points = {}
    for key, row in rows:
        code = row["currency"]
        if code not in ("USD", "EUR", "JPY") or "Geldpolitik" in row["missing_factors"]:
            continue
        try:
            raw = records[key]
            obs = raw["observations"]["Geldpolitik"]
            _check(_verified_2y(code, obs) and obs.get("is_estimate") in (False, None))
            value = _number(obs["yield_2y"])
            _number(obs["policy_rate"])
            _check(_monetary_score_matches({"observation": obs, "score": row["factor_scores"]["Geldpolitik"]}))
            captured = _timestamp(row["eligibility_checked_at"])
            if "factor_checked_at" in raw:
                verified = _timestamp(raw["factor_checked_at"]["Geldpolitik"])
            else:
                canonical = json.dumps(raw, sort_keys=True, separators=(",", ":"), allow_nan=False)
                verified = _timestamp(clocks[hashlib.sha256(canonical.encode()).hexdigest()])
            completed = _timestamp(row["collector_completed_at"])
            _check(verified <= completed <= captured < verified + timedelta(hours=1))
            _check(_yield_times(code, obs, verified))
            day = date.fromisoformat(obs["date"])
            _check(day <= verified.date() and day.weekday() < 5 and (captured.date() - day).days < 15)
            identity = (code, day)
            # Multiple captures of a single observation must agree. A conflict
            # stays blocked, even if a later record repeats one of the values.
            previous = points.get(identity, (value, captured))
            points[identity] = ((value, min(previous[1], captured))
                                if previous is not None and previous[0] == value else None)
        except (KeyError, ValueError, TypeError, OverflowError):
            continue
    return {key: value for key, value in points.items() if value is not None}


def _revision(path):
    stat = path.stat()
    return stat.st_dev, stat.st_ino, stat.st_size, stat.st_mtime_ns, stat.st_ctime_ns


def _publication_holds():
    # A pair may depend on a currency absent from the single-currency rows.
    return frozenset((code, factor) for code in CURRENCIES for factor in FACTORS
                     if publication_hold(code, factor))


@lru_cache(maxsize=2)
def _load(path, revision, holds):
    # The collector writes atomically. Cache only the public projection and
    # invalidate on replacement, even for equal-length files.
    with path.open(encoding="utf-8") as file:
        records = json.load(file, object_pairs_hook=_unique)
    _check(_revision(path) == revision)
    result = public_history(records, datetime.now(timezone.utc))
    _annotate_checks(result[0], records, _legacy_checks(_CHECKS_FILE))
    points = _yield_points(result[0], records, _legacy_checks(_YIELD_CHECKS, _YIELD_SHA256))
    _check(_publication_holds() == holds)
    return result, points


def _public_archive(path):
    path = Path(path)
    _check(not path.is_symlink())
    return _load(path, _revision(path), _publication_holds())


SUPPORTS_PAIR_HISTORY = True


def load_public_history(path, *, pair=None):
    """Revalidate the archive and copy only the public rows needed by this view.

    The exclusion counts describe the entire archive, even for a single pair.
    Reversing the quote direction must never substitute a different outcome.
    """
    if pair is not None:
        _check(type(pair) is tuple and len(pair) == 2 and
               all(type(code) is str and code in CURRENCIES for code in pair)
               and pair[0] != pair[1])
    currencies, pairs, excluded = _public_archive(path)[0]
    if pair is not None:
        currencies = [(key, row) for key, row in currencies if row["currency"] in pair]
        selected = "/".join(pair)
        pairs = [row for row in pairs if row["FX-Paar"] == selected]
    # Protect nested score and status structures shared by repeated renders.
    return deepcopy((currencies, pairs, excluded))


def load_yield_points(path):
    return dict(_public_archive(path)[1])
