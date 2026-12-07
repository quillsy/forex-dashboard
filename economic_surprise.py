"""Private, prospective economic-release journal. No providers or CORE imports."""
import fcntl
import hashlib
import ipaddress
import json
import math
import os
import re
import statistics
import tempfile
from datetime import date, datetime, timezone
from pathlib import Path
from urllib.parse import urlsplit

SCHEMA = "economic-surprise-research-v1"
CURRENCIES = ("USD", "EUR", "GBP", "JPY", "CHF", "CAD", "AUD", "NZD")
# Indicator IDs bind transformations and units; they are not source admission.
INDICATORS = {
    "cpi_yoy": ("Inflation YoY", "Inflation", "percent", 1),
    "core_cpi_yoy": ("Kerninflation YoY", "Inflation", "percent", 1),
    "unemployment_rate": ("Arbeitslosenquote", "Arbeitsmarkt", "percent", -1),
    "employment_change": ("Beschäftigungsänderung", "Arbeitsmarkt", "thousand_persons", 1),
    "gdp_qoq": ("Reales BIP QoQ", "Wachstum", "percent", 1),
    "gdp_qoq_annualized": ("Reales BIP QoQ annualisiert", "Wachstum", "percent", 1),
    "retail_sales_mom": ("Einzelhandelsumsatz MoM", "Wachstum", "percent", 1),
}
MIN_BASELINE = 12
MIN_GROUPS = 3
WINDOW_DAYS = 90
HALFLIFE_DAYS = 10
MAX_BYTES = 4_000_000


def _time(value):
    if not isinstance(value, str):
        raise ValueError("SURPRISE_TIME_INVALID")
    try:
        result = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        raise ValueError("SURPRISE_TIME_INVALID") from None
    if result.tzinfo is None or result.utcoffset() is None:
        raise ValueError("SURPRISE_TIME_INVALID")
    return result.astimezone(timezone.utc)


def _now(value=None):
    value = value if value is not None else datetime.now(timezone.utc)
    return _time(value.isoformat())


def _number(value):
    if type(value) not in (int, float) or abs(value) > 1e9 or not math.isfinite(value):
        raise ValueError("SURPRISE_NUMBER_INVALID")
    return value


def _text(value):
    if (not isinstance(value, str) or value != value.strip() or not re.search(r"\w", value)
            or not re.fullmatch(r"[\w .:/()%-]{1,80}", value)):
        raise ValueError("SURPRISE_DEFINITION_INVALID")
    return value


def _url(value):
    if not isinstance(value, str) or len(value) > 500 or re.search(r"\s|[<>\\]", value):
        raise ValueError("SURPRISE_SOURCE_INVALID")
    try:
        parts = urlsplit(value)
        valid = (parts.scheme == "https" and parts.hostname and "." in parts.hostname
                 and not parts.username and not parts.password and parts.port in (None, 443)
                 and not parts.query and not parts.fragment)
        try:
            ipaddress.ip_address(parts.hostname or "")
        except ValueError:
            pass
        else:
            valid = False
        if (parts.hostname or "").endswith((".local", ".internal", ".localhost")):
            valid = False
    except ValueError:
        valid = False
    if not valid or re.search(r"(?:api[_-]?key|token|secret|password|ghp_|github_pat_)", value, re.I):
        raise ValueError("SURPRISE_SOURCE_INVALID")
    return value


def _canonical(value):
    return json.dumps(value, sort_keys=True, ensure_ascii=True, separators=(",", ":"), allow_nan=False).encode()


def _digest(value):
    return hashlib.sha256(_canonical(value)).hexdigest()


def _consensus(data, captured):
    fields = {"currency", "indicator", "series_definition", "adjustment", "frequency", "period_start", "period_end",
              "scheduled_at", "poll", "consensus", "consensus_url"}
    if not isinstance(data, dict) or set(data) != fields:
        raise ValueError("SURPRISE_DEFINITION_INVALID")
    if data["currency"] not in CURRENCIES or data["indicator"] not in INDICATORS:
        raise ValueError("SURPRISE_DEFINITION_INVALID")
    if data["adjustment"] not in ("SA", "NSA") or data["frequency"] not in ("monthly", "quarterly", "rolling_3_months"):
        raise ValueError("SURPRISE_DEFINITION_INVALID")
    start, end = date.fromisoformat(data["period_start"]), date.fromisoformat(data["period_end"])
    scheduled = _time(data["scheduled_at"])
    if start.isoformat() != data["period_start"] or end.isoformat() != data["period_end"] or start > end or end > scheduled.date():
        raise ValueError("SURPRISE_PERIOD_INVALID")
    if captured >= scheduled:
        raise ValueError("SURPRISE_CONSENSUS_TOO_LATE")
    _text(data["poll"])
    _text(data["series_definition"])
    _number(data["consensus"])
    _url(data["consensus_url"])
    return dict(data, scheduled_at=scheduled.isoformat())


def _series(data):
    return tuple(data[k] for k in ("currency", "indicator", "series_definition", "adjustment", "frequency", "poll"))


def _identity(data):
    # One period per series: changing the schedule cannot bypass a frozen entry.
    return _digest([*_series(data), data["period_start"], data["period_end"]])


def _validate(document, now):
    if (not isinstance(document, dict) or set(document) != {"schema", "mode", "core_eligible", "events"}
            or document["schema"] != SCHEMA or document["mode"] != "research_only"
            or document["core_eligible"] is not False or not isinstance(document["events"], list)
            or len(document["events"]) > 5000):
        raise ValueError("SURPRISE_LEDGER_INVALID")
    previous, last_at, records = None, None, {}
    for seq, event in enumerate(document["events"], 1):
        if not isinstance(event, dict) or set(event) != {"seq", "previous", "at", "kind", "data", "sha256"}:
            raise ValueError("SURPRISE_LEDGER_INVALID")
        unsigned = {k: v for k, v in event.items() if k != "sha256"}
        if type(event["seq"]) is not int or event["seq"] != seq or event["previous"] != previous or event["sha256"] != _digest(unsigned):
            raise ValueError("SURPRISE_LEDGER_INVALID")
        at = _time(event["at"])
        if at > now or (last_at is not None and at < last_at):
            raise ValueError("SURPRISE_TIME_INVALID")
        data = event["data"]
        if event["kind"] == "consensus":
            clean = _consensus(data, at)
            key = _identity(clean)
            if key in records:
                raise ValueError("SURPRISE_DUPLICATE_CONSENSUS")
            records[key] = dict(clean, id=key, captured_at=at.isoformat(), first_release=None, revisions=[])
        elif event["kind"] in ("first_release", "revision"):
            if not isinstance(data, dict) or set(data) != {"id", "actual", "published_at", "actual_url"} or data["id"] not in records:
                raise ValueError("SURPRISE_RELEASE_INVALID")
            row = records[data["id"]]
            published = _time(data["published_at"])
            if not _time(row["captured_at"]) < published <= at or date.fromisoformat(row["period_end"]) > published.date():
                raise ValueError("SURPRISE_RELEASE_INVALID")
            _number(data["actual"])
            _url(data["actual_url"])
            release = dict(data, published_at=published.isoformat(), recorded_at=at.isoformat())
            if event["kind"] == "first_release":
                if row["first_release"] is not None:
                    raise ValueError("SURPRISE_DUPLICATE_RELEASE")
                row["first_release"] = release
            else:
                prior = row["revisions"][-1] if row["revisions"] else row["first_release"]
                if prior is None or published <= _time(prior["published_at"]):
                    raise ValueError("SURPRISE_RELEASE_INVALID")
                row["revisions"].append(release)
        else:
            raise ValueError("SURPRISE_LEDGER_INVALID")
        previous, last_at = event["sha256"], at
    return list(records.values())


def _unique_pairs(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("SURPRISE_LEDGER_INVALID")
        result[key] = value
    return result


def read_ledger(path, *, now=None):
    path = Path(path)
    if path.is_symlink():
        raise ValueError("SURPRISE_LEDGER_INVALID")
    if not path.exists():
        return {"schema": SCHEMA, "mode": "research_only", "core_eligible": False, "events": []}
    if path.stat().st_size > MAX_BYTES:
        raise ValueError("SURPRISE_LEDGER_INVALID")
    try:
        document = json.loads(path.read_text(encoding="utf-8"), object_pairs_hook=_unique_pairs)
        _validate(document, _now(now))
    except (OSError, UnicodeError, TypeError, KeyError, OverflowError, ValueError, RecursionError):
        raise ValueError("SURPRISE_LEDGER_INVALID") from None
    return document


def append_event(path, kind, data, *, authorized=False, now=None):
    """Append under a process lock; no backdating argument is exposed in the UI."""
    if authorized is not True:
        raise ValueError("SURPRISE_OPERATOR_REQUIRED")
    path, checked = Path(path), _now(now)
    lock_path = path.with_name(path.name + ".lock")
    if path.is_symlink() or lock_path.is_symlink():
        raise ValueError("SURPRISE_LEDGER_INVALID")
    with os.fdopen(os.open(lock_path, os.O_CREAT | os.O_RDWR, 0o600), "a+") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        document = read_ledger(path, now=checked)
        # Reject replays instead of overwriting any earlier consensus or release.
        event = dict(seq=len(document["events"]) + 1,
                     previous=document["events"][-1]["sha256"] if document["events"] else None,
                     at=checked.isoformat(), kind=kind, data=data)
        event["sha256"] = _digest(event)
        document["events"].append(event)
        _validate(document, checked)
        payload = _canonical(document)
        if len(payload) > MAX_BYTES:
            raise ValueError("SURPRISE_LEDGER_INVALID")
        temporary = None
        try:
            fd, temporary = tempfile.mkstemp(prefix=".surprise-", dir=path.parent)
            with os.fdopen(fd, "wb") as handle:
                handle.write(payload)
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(temporary, path)
        finally:
            if temporary and os.path.exists(temporary):
                os.unlink(temporary)
    return event["sha256"]


def analyse(document, *, now=None):
    """Prospective errors only; future records cannot enter historical baselines."""
    checked = _now(now)
    # Validate today's ledger, then apply the as-of cut (including capture times).
    _validate(document, max(checked, _now()))
    visible = dict(document, events=[e for e in document["events"] if _time(e["at"]) <= checked])
    records = _validate(visible, checked)
    released = [r for r in records if r["first_release"] is not None
                and _time(r["first_release"]["recorded_at"]) <= checked]
    output = []
    for row in sorted(released, key=lambda r: (r["first_release"]["published_at"], r["id"])):
        release = row["first_release"]
        publication = _time(release["published_at"])
        past = [r for r in released if _series(r) == _series(row)
                and _time(r["first_release"]["recorded_at"]) < publication
                and _time(r["first_release"]["published_at"]) < publication]
        past.sort(key=lambda r: r["first_release"]["published_at"])
        errors = [r["first_release"]["actual"] - r["consensus"] for r in past[-36:]]
        scale = statistics.stdev(errors) if len(errors) >= MIN_BASELINE else None
        raw = release["actual"] - row["consensus"]
        z = None if scale is None or scale <= 0 else max(-3.0, min(3.0, raw / scale * INDICATORS[row["indicator"]][3]))
        output.append(dict(row, actual=release["actual"], published_at=release["published_at"],
                           recorded_at=release["recorded_at"], raw=raw, z=z, baseline_count=len(errors),
                           scale=scale, category=INDICATORS[row["indicator"]][1],
                           revision_count=sum(_time(r["recorded_at"]) <= checked for r in row["revisions"])))
    summaries = []
    for currency in CURRENCIES:
        for category in ("Wachstum", "Arbeitsmarkt", "Inflation"):
            window = [r for r in output if r["currency"] == currency and r["category"] == category
                      and 0 <= (checked - _time(r["published_at"])).total_seconds() / 86400 <= WINDOW_DAYS]
            groups = {}
            for row in window:
                # One vote per publication, not one vote per headline/core cell.
                groups.setdefault(row["published_at"], []).append(row)
            complete = [group for group in groups.values() if all(r["z"] is not None for r in group)]
            terms = [statistics.mean(r["z"] for r in group) * 2 ** (
                -(checked - _time(group[0]["published_at"])).total_seconds() / 86400 / HALFLIFE_DAYS)
                for group in complete]
            # Never silently publish a partial index when recorded groups lack scale.
            value = statistics.mean(terms) if len(complete) >= MIN_GROUPS and len(complete) == len(groups) else None
            summaries.append(dict(currency=currency, category=category, value=value,
                                  recorded_groups=len(groups), standardized_groups=len(complete),
                                  last_published_at=max(groups) if groups else None))
    return dict(mode="research_only", core_eligible=False, as_of=checked.isoformat(),
                records=output, summaries=summaries,
                pending=[r for r in records if _time(r["captured_at"]) <= checked
                         and (r["first_release"] is None or _time(r["first_release"]["recorded_at"]) > checked)])
