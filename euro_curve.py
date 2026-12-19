"""Current German Federal securities. Separate research data, never CORE input."""
import csv
import io
import re
import sys
from datetime import date, datetime, time, timedelta, timezone
from zoneinfo import ZoneInfo

from collect_ppi import DATA, read, request, require, save

BERLIN = ZoneInfo("Europe/Berlin")
FILE = "de_curve.json"
ATTEMPT = "de_curve_attempt.json"
SERIES = {
    5: ("BBSSY.D.REN.EUR.A620.000000WT0505.A", "Daily yield of the current five-year Federal notes"),
    10: ("BBSSY.D.REN.EUR.A630.000000WT1010.A", "Daily yield of the current 10 year federal bond"),
}
BASE = "https://api.statistiken.bundesbank.de/rest/data/BBSSY/"


def _parse(blob, years, day):
    code, label = SERIES[years]
    rows = list(csv.reader(io.StringIO(blob.decode("utf-8-sig")), strict=True))
    require(len(rows) == 10 and rows[0] == ["", code, code + "_FLAGS"])
    expected = {"": label, "Comment (in english)": "", "Decimals": "2",
                "Time format code": "P1D", "category": "ZRWR", "unit": "PROZENT",
                "unit multiplier": "One"}
    for key, value, flag in rows[1:-1]:
        require(not flag)
        if key == "last update":
            stamp = datetime.strptime(value, "%Y-%m-%d %H:%M:%S")
            require(stamp.strftime("%Y-%m-%d %H:%M:%S") == value and value[:10] == day)
        else:
            require(key in expected and expected.pop(key) == value)
    require(not expected)
    observed, value, flag = rows[-1]
    require(observed == day and not flag and re.fullmatch(r"-?[0-9]{1,2}\.[0-9]{2}", value))
    require(-5 <= float(value) <= 30)
    return {"series": code, "rate": float(value)}


def _stamp(day, raw, now):
    ref = date.fromisoformat(day)
    require(ref.isoformat() == day and ref.weekday() < 5 and now.utcoffset() is not None)
    stamp = datetime.fromisoformat(raw)
    require(stamp.utcoffset() == timedelta(0) and stamp <= now)
    local = stamp.astimezone(BERLIN)
    require(local.date() == ref and local.time() >= time(14, 15)
            or day == "2026-12-15" and local.date() == date(2026, 12, 16))
    return stamp


def _rates(snapshot, day, now):
    require(set(snapshot) == {"date", "retrieved_at", "5", "10"} and snapshot["date"] == day)
    _stamp(day, snapshot["retrieved_at"], now)
    result = {}
    for year, (code, _) in SERIES.items():
        row = snapshot[str(year)]
        require(set(row) == {"series", "rate"} and row["series"] == code)
        rate = row["rate"]
        require(type(rate) in (float, int) and -5 <= rate <= 30 and round(rate, 2) == rate)
        result[year] = float(rate)
    return result


def rates_for(day: str, now: datetime) -> dict[int, float]:
    """The caller supplies the day of its verified EUR 2Y observation."""
    try:
        return _rates(read(DATA / FILE), day, now)
    except (ValueError, KeyError, TypeError, AttributeError, OverflowError, OSError):
        return {}


def _eligible_day(now):
    import live_data
    require(now.utcoffset() is not None)
    local = now.astimezone(BERLIN)
    if local.weekday() >= 5 or local.time() < time(14, 15):
        return None
    day = local.date().isoformat()
    core = live_data.load(DATA.parent / "live_core_data.json")
    if core.get("status") not in ("SUCCESS", "PARTIAL"):
        return None
    record = core["currencies"]["EUR"]["Geldpolitik"]
    obs = record["observation"]
    completed = live_data.timestamp(core.get("completed_at"))
    if (completed and completed <= now and obs.get("date") == day and not record.get("last_error")
            and live_data._verified_2y("EUR", obs)
            and live_data.eligible(record, now, "Geldpolitik", "EUR")[0]):
        return day
    return None


def _state(now):
    entry = read(DATA / ATTEMPT)
    require(set(entry) == {"date", "started_at"})
    start = _stamp(entry["date"], entry["started_at"], now)
    prior = read(DATA / FILE)
    _rates(prior, prior["date"], now)
    require(prior["date"] <= entry["date"])
    return entry["date"], start, prior["date"]


def reserve(now):
    day = _eligible_day(now)
    if not day or day <= _state(now)[0]:
        return False
    save(DATA / ATTEMPT, {"date": day, "started_at": now.astimezone(timezone.utc).isoformat()})
    return True


def refresh(now, fetch=request, *, clock=None):
    """Only publish both legs after validation within the same reservation."""
    day, start, previous = reservation = _state(now)
    require(day == _eligible_day(now) and previous < day and timedelta(0) <= now - start < timedelta(minutes=15))
    result = {"date": day}
    checked = now.astimezone(timezone.utc)
    for years, (code, _) in SERIES.items():
        url = BASE + code[6:] + f"?format=csv&lang=en&startPeriod={day}&endPeriod={day}"
        result[str(years)] = _parse(fetch(url, limit=16384), years, day)
        # An overdue first leg cannot authorize a second request. Never
        # backdate the completed curve to the start of its first request.
        finished = datetime.now(timezone.utc) if clock is None else clock()
        require(isinstance(finished, datetime) and finished.utcoffset() is not None)
        finished = finished.astimezone(timezone.utc)
        require(checked <= finished < start + timedelta(minutes=15))
        require(_state(finished) == reservation and _eligible_day(finished) == day)
        checked = finished
    result["retrieved_at"] = checked.isoformat()
    _rates(result, day, checked)
    save(DATA / FILE, result)


if __name__ == "__main__":
    try:
        now = datetime.now(timezone.utc)
        if sys.argv[1:] == ["reserve"]:
            print("EUR" if reserve(now) else "")
        else:
            require(sys.argv[1:] == ["refresh"])
            refresh(now)
    except Exception:
        sys.exit("German curve unavailable. No new rates published.")
