"""COT CSV export for a single verified view. This module never fetches a report."""
from datetime import datetime, time, timedelta, timezone
import hashlib
import json
from pathlib import Path
import re
import stat

import fx_csv_transfer as transfer

TABLES = frozenset(("fx_table_cot_main", "fx_table_cot_sidebar"))
COLUMNS = ("Währung", "Perzentil", "Bericht (As-of)", "Stichprobe", "Planmäßiger Termin",
           "Amtlicher Abruf", "Quelle", "Status / Warnung", "Netto (Kontrakte)",
           "Änderung zur Vorwoche", "Vorwoche (As-of)")
MANUAL_LABEL = "Manueller externer Kontext · nicht automatisch verifiziert"


def percentile_text(rank, mode):
    """Keep operator precision. Automatic ranks use the empirical distribution."""
    if type(rank) not in (int, float) or not 0 <= rank <= 100:
        return "N/A"
    if rank == 0:
        return "0.0%"
    text = f"{rank:.1f}"
    if mode == "manual" and float(text) != rank:
        text = str(rank)
    return text + "%"


def _generation():
    """Bind the same CORE publication and its companion COT source."""
    import live_data
    receipt = transfer.receipt()
    if not receipt:
        return None
    if re.fullmatch(r"[a-f0-9]{40}", receipt[0].name):
        return receipt, "revision"
    try:
        info = Path(live_data.__file__).with_name("cot_context.json").lstat()
        if stat.S_ISREG(info.st_mode):
            return receipt, (info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns)
    except OSError:
        pass
    return None


def _manual_stamp(data):
    if type(data) is not dict or "_store_error" in data:
        return None
    try:
        blob = json.dumps(data, sort_keys=True, separators=(",", ":"), allow_nan=False)
        return hashlib.sha256(blob.encode()).digest()
    except (ValueError, TypeError, RecursionError, OverflowError):
        return None


class View(list):
    """Keep local checks out of the table and out of Streamlit session data."""

    def __init__(self):
        super().__init__()
        self.generation = self.access = None
        self.private = False
        self.authorized = None

    def visible(self, private):
        try:
            return (self.private == bool(private) and callable(self.authorized)
                    and self.private == bool(self.authorized()))
        except Exception:
            return False

    def before_read(self, directory):
        generation = _generation()
        if generation and generation[0][0] == directory:
            self.generation = generation

    def bind_access(self, private, manual, authorized, read):
        self.authorized = authorized
        self.private = bool(private)
        if not private:
            self.access = lambda: not authorized()
            return
        expected = _manual_stamp(manual)

        def unchanged():
            return (expected is not None and authorized() and
                    _manual_stamp(read()) == expected and authorized())
        self.access = unchanged


def _utc(value):
    return value.astimezone(timezone.utc).isoformat(timespec="microseconds").replace("+00:00", "Z")


def _check_display(row, day):
    """Compare rendered fields to the underlying observation before export."""
    from cot_context import _day
    from cot_freshness import DUAL_AS_OF_START

    rank = row.get("percentile")
    if rank is not None and (type(rank) not in (int, float) or not 0 <= rank <= 100):
        raise ValueError
    if (row["Bericht (As-of)"] != day.isoformat()
            or row["Perzentil"] != percentile_text(rank, row["input_mode"])):
        raise ValueError
    if row["input_mode"] == "manual":
        if rank is None:
            raise ValueError
        return

    size, net = row.get("sample_size"), row.get("net_contracts")
    # The current observation is included in its own weak-CDF rank. Only a
    # manual percentile can actually be zero.
    if (type(size) is not int or not 1 <= size <= 156 or row["Stichprobe"] != str(size)
            or (size >= 5) != (rank is not None) or rank == 0
            or row["Planmäßiger Termin"] != row.get("scheduled_release_at")
            or row["Amtlicher Abruf"] != row.get("fetched_at")
            or type(net) is not int or abs(net) >= 2**53 or row["Netto (Kontrakte)"] != str(net)):
        raise ValueError
    previous, change = row.get("previous_as_of"), row.get("weekly_change")
    if previous is None:
        if change is not None:
            raise ValueError
        label = "N/A"
    else:
        prior = _day(previous)
        # Earlier reports can shift within a holiday week. From the cadence
        # change on, only consecutive observations on the same weekday count.
        gap = (day - prior).days - day.weekday() + prior.weekday()
        if (size < 2 or type(change) is not int or gap != 7
                or (day >= DUAL_AS_OF_START and
                    (prior < DUAL_AS_OF_START or prior.weekday() != day.weekday()))):
            raise ValueError
        label = format(change, "+d") if change else "0"
    if (row["Vorwoche (As-of)"] != (previous or "N/A")
            or row["Änderung zur Vorwoche"] != label):
        raise ValueError


def _deadline(row, start):
    from cot_context import _day
    from live_data import _strict_stamp
    day = _day(row.get("as_of"))
    end = datetime.combine(day, time.min, tzinfo=timezone.utc) + timedelta(days=11)
    if day > start.date():
        raise ValueError
    _check_display(row, day)
    if row["input_mode"] == "automatic":
        planned = _strict_stamp(row["scheduled_release_at"])
        fetched = _strict_stamp(row["fetched_at"])
        upcoming = _strict_stamp(row.get("_cot_next"))
        if not (planned and fetched and upcoming and planned <= fetched <= start < upcoming):
            raise ValueError
        # The report is allowed through the exact one-hour boundary.
        end = min(end, upcoming, fetched + timedelta(hours=1, microseconds=1))
    if end <= start:
        raise ValueError
    return end


def prepare(frame, rows, private):
    """Freeze only displayed export fields. Manual links never enter a file."""
    import live_data as live
    from dashboard_ui import table_csv
    if (not isinstance(rows, View) or not rows.generation or not callable(rows.access)
            or rows.private != bool(private) or tuple(frame.columns) != COLUMNS
            or len(rows) != len(live.CURRENCIES) or len(frame) != len(rows)):
        raise ValueError
    generation, access = rows.generation, rows.access
    frozen = frame.to_dict("records")
    starts, deadlines = set(), []
    for code, row, item in zip(live.CURRENCIES, rows, frozen):
        if (row["currency"] != code or item["Währung"] != code or
                item != {col: row[col] for col in COLUMNS}):
            raise ValueError
        start = live._strict_stamp(row.get("checked_at"))
        if not start or row.get("input_mode") not in ("manual", "automatic"):
            raise ValueError
        starts.add(start)
        if row["input_mode"] == "manual":
            if not private:
                raise ValueError
            item["Quelle"] = MANUAL_LABEL
        elif item["Quelle"] not in ("CFTC Legacy Futures-only · Noncommercial",
                                    "Keine automatische COT-Quelle zugeordnet"):
            raise ValueError
        if row["status"] == "VALID":
            until = _deadline(row, start)
            deadlines.append(until)
            item["Gesperrt ab (UTC)"] = _utc(until)
        else:
            for field in ("Perzentil", "Netto (Kontrakte)", "Änderung zur Vorwoche", "Vorwoche (As-of)"):
                item[field] = "N/A"
            # A rejected report can stop before the sample is built. Its
            # default zero is not a measurement of the available history.
            if row["input_mode"] == "automatic" and not row.get("sample_size"):
                item["Stichprobe"] = "N/A"
            item["Gesperrt ab (UTC)"] = ""
        item["Ansicht geprüft (UTC)"] = _utc(start)
        item["Zeitbasis des Abrufs"] = "Prüfbeginn, kein Empfangsnachweis" if row["fetched_at"] else ""
        item["Bestätigte Veröffentlichung (UTC)"] = ""
        item["Erster Empfang (UTC)"] = ""
    if len(starts) != 1:
        raise ValueError
    start = starts.pop()

    def guard(now):
        if now < start or not access() or generation != _generation():
            raise ValueError
        if deadlines:
            end = min(deadlines)
            if now >= end:
                raise ValueError
            transfer.expires_at(end)

    def build():
        now = transfer._instant(live.now_utc())
        guard(now)
        return table_csv([dict(item, **{"Downloadprüfung (UTC)": _utc(now)}) for item in frozen])

    return build, guard
