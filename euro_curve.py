"""Current German Federal securities. Separate research data, never CORE input."""
import csv
import io
import re
import sys
from datetime import date, datetime, time, timedelta, timezone
from zoneinfo import ZoneInfo

from research_clock import instant
from collect_ppi import (DATA, claim_once, read, record_reservation, request, require,
                         reservation_lock, save)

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


# Only the initial capture was made the following morning. Its start
# and finish are not interchangeable, nor a general next-day exemption.
_SEED_START = datetime(2026, 12, 16, 0, 11, 47, 930241, tzinfo=timezone.utc)
_SEED_FINISH = datetime(2026, 12, 16, 0, 11, 50, 61462, tzinfo=timezone.utc)


def _stamp(day, raw, now, *, reservation=False):
    from live_data import _strict_stamp
    now = instant(now)
    ref = date.fromisoformat(day)
    require(ref.isoformat() == day and ref.weekday() < 5)
    stamp = _strict_stamp(raw)
    require(stamp is not None and raw.endswith(("Z", "+00:00")) and stamp <= now)
    local = stamp.astimezone(BERLIN)
    seed = _SEED_START if reservation else _SEED_FINISH
    require(local.date() == ref and local.time() >= time(14, 15)
            or day == "2026-12-15" and stamp == seed)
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


class _DatedRates(dict):
    """Keep local generation evidence out of all exported numbers and labels."""
    def __init__(self, rates, checked, versions):
        super().__init__(rates)
        self.checked = checked
        self.versions = versions

    def confirmed_at(self):
        try:
            from ppi_export import _issue
            if (not DATA.is_symlink() and
                    self.versions == tuple(_issue(DATA / name)[1] for name in (ATTEMPT, FILE))):
                return self.checked
        except (ImportError, OSError):
            pass
        return None


def rates_for(day: str, now: datetime, *, live=False) -> dict[int, float]:
    """A retained prior day is readable for inspection only, never a live curve."""
    try:
        from ppi_export import _issue
        now = instant(now)
        require(not DATA.is_symlink())
        entry, journal = _issue(DATA / ATTEMPT)
        snapshot, version = _issue(DATA / FILE)
        require(journal and version and set(entry) == {"date", "started_at"})
        start = _stamp(entry["date"], entry["started_at"], now, reservation=True)
        rates = _rates(snapshot, day, now)
        end = _stamp(day, snapshot["retrieved_at"], now)
        if entry["date"] == day:
            require(start <= end < start + timedelta(minutes=15))
            require((start == _SEED_START) == (end == _SEED_FINISH))
        else:
            require(not live and day < entry["date"] and end <= start)
        result = _DatedRates(rates, now, (journal, version))
        require(result.confirmed_at() == now)
        return result if live else rates
    except (ValueError, KeyError, TypeError, AttributeError, ImportError, OverflowError, OSError):
        return {}


def _eligible_day(now):
    import live_data
    now = instant(now)
    local = now.astimezone(BERLIN)
    if local.weekday() >= 5 or local.time() < time(14, 15):
        return None
    day = local.date().isoformat()
    core = live_data.load(DATA.parent / "live_core_data.json")
    if core.get("status") not in ("SUCCESS", "PARTIAL"):
        return None
    record = core["currencies"]["EUR"]["Geldpolitik"]
    obs = record["observation"]
    completed = live_data._strict_stamp(core.get("completed_at"))
    if (completed and completed <= now and obs.get("date") == day and not record.get("last_error")
            and live_data._verified_2y("EUR", obs)
            and live_data.eligible(record, now, "Geldpolitik", "EUR", batch=core)[0]):
        return day
    return None


def _state(now):
    entry = read(DATA / ATTEMPT)
    require(set(entry) == {"date", "started_at"})
    start = _stamp(entry["date"], entry["started_at"], now, reservation=True)
    prior = read(DATA / FILE)
    _rates(prior, prior["date"], now)
    require(prior["date"] <= entry["date"])
    return entry["date"], start, prior["date"]


def reserve(now):
    with reservation_lock(DATA):
        return _reserve(instant(now))


def _reserve(now):
    day = _eligible_day(now)
    if not day or day <= _state(now)[0]:
        return False
    save(DATA / ATTEMPT, {"date": day, "started_at": now.astimezone(timezone.utc).isoformat()})
    record_reservation(DATA, "EUR", day, now)
    return True


def refresh(now, fetch=request, *, clock=None):
    """Only publish both legs after validation within the same reservation."""
    now = instant(now)
    require(clock is None or callable(clock))
    day, start, previous = reservation = _state(now)
    require(day == _eligible_day(now) and previous < day and timedelta(0) <= now - start < timedelta(minutes=15))
    result = {"date": day}
    checked = now
    claim_once(DATA, "EUR", day, start)
    def sample():
        nonlocal checked
        sampled = instant(datetime.now(timezone.utc) if clock is None else clock())
        require(checked <= sampled < start + timedelta(minutes=15))
        checked = sampled

    for years, (code, _) in SERIES.items():
        url = BASE + code[6:] + f"?format=csv&lang=en&startPeriod={day}&endPeriod={day}"
        require(_state(checked) == reservation and _eligible_day(checked) == day)
        sample()
        result[str(years)] = _parse(fetch(url, limit=16384), years, day)
        # An overdue first leg cannot authorize a second request. Never
        # backdate the completed curve to the start of its first request.
        sample()
        require(_state(checked) == reservation and _eligible_day(checked) == day)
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
