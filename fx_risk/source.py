"""Single public ECB archive. No credentials, persistent files or scheduled tasks."""
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
from email.utils import parsedate_to_datetime
from hashlib import sha256
from threading import Lock, Thread
from time import monotonic
from zoneinfo import ZoneInfo

from . import ecb_input

ARCHIVE = "https://www.ecb.europa.eu/stats/eurofxref/eurofxref-hist.zip"
FRANKFURT = ZoneInfo("Europe/Berlin")
MAX_ATTEMPTS = 3
BACKOFF = (timedelta(minutes=30), timedelta(hours=2))


def now_utc():
    return datetime.now(timezone.utc)


def expected_day(instant):
    """16:00 Frankfurt is a check threshold, not evidence that rates were published."""
    if instant.utcoffset() is None:
        raise ValueError("Zeitzone fehlt")
    local = instant.astimezone(FRANKFURT)
    day = local.date() - timedelta(days=int(local.hour < 16))
    for _ in range(10):
        if ecb_input.is_publication_day(day):
            return day
        day -= timedelta(days=1)
    raise ValueError("Referenztag unklar")


class Delayed(Exception):
    """A provider-specified pause can only make the local wait longer."""
    def __init__(self, value):
        self.until = None
        try:
            if value and value.isascii() and value.isdigit():
                self.until = now_utc() + timedelta(seconds=int(value))
            elif value:
                self.until = parsedate_to_datetime(value).astimezone(timezone.utc)
        except (OverflowError, TypeError, ValueError):
            self.until = None


def download():
    """One bounded GET. Never follow redirects, forward a session or retry here."""
    import requests

    deadline = monotonic() + 22
    with requests.Session() as client:
        client.trust_env = False
        client.headers.clear()
        client.headers.update({"Accept": "application/zip,application/octet-stream",
                               "Accept-Encoding": "identity", "User-Agent": "FX-reference-analysis/1"})
        with client.get(ARCHIVE, stream=True, allow_redirects=False, timeout=(5, 12)) as response:
            if response.status_code in (429, 503):
                raise Delayed(response.headers.get("Retry-After"))
            if (response.status_code != 200 or response.url != ARCHIVE
                    or response.headers.get("Content-Encoding", "identity").lower() != "identity"):
                raise ValueError("Archiv nicht bestätigt")
            size = response.headers.get("Content-Length")
            if size is not None and not 22 <= int(size) <= ecb_input.MAX_ARCHIVE_BYTES:
                raise ValueError("Ungewöhnliche Archivgröße")
            data = bytearray()
            for chunk in response.iter_content(chunk_size=32_768):
                if monotonic() > deadline or len(data) + len(chunk) > ecb_input.MAX_ARCHIVE_BYTES:
                    raise ValueError("Archivgrenze")
                data.extend(chunk)
            if (size is not None and len(data) != int(size)) or not data.startswith(b"PK\x03\x04"):
                raise ValueError("Archiv nicht vollständig")
    return bytes(data)


@dataclass(frozen=True)
class Snapshot:
    day: date
    fetched: datetime
    digest: str
    frame: str


@dataclass(frozen=True)
class View:
    due: date
    current: Snapshot | None
    status: str
    retry_at: datetime | None = None
    previous: date | None = None
    exhausted: bool = False
    conflict_day: date | None = None


def _mark(values):
    """Compare the seven quoted rates in fixed order, ignoring trailing zeroes."""
    numbers = tuple(Decimal(str(x)) for x in values)
    if len(numbers) != len(ecb_input.CCY) - 1 or any(
            not x.is_finite() or x <= 0 for x in numbers):
        raise ValueError("Tageskurse unvollständig")
    return sha256("|".join(str(x.normalize()) for x in numbers).encode("ascii")).digest()


@dataclass(frozen=True)
class _Report:
    received: datetime
    mark: bytes | None  # Equal timestamps with conflicting values have no winner.


class Store:
    """One archive per active process and reference day, shared across sessions.

    No raw archive or rate rows are retained. The latest verified bulletin is
    ordered by its original retrieval timestamp, not by browser visit order.
    An unresolved comparison follows its date into the next full archive.
    """
    def __init__(self):
        self._lock = Lock()
        self._last = self._last_mark = self._report = None
        self._disputed = False
        self._history = {}
        self._conflict_day = None
        self._attempt_day = self._retry = self._hold = None
        self._attempts = 0
        self._reason = "missing"

    def _observe(self, bulletin, due, now):
        """Only accept the canonical UTC stamp supplied by ecb_daily.decode_current."""
        if bulletin is None or bulletin.get("period") != due.isoformat():
            return False
        stamp = datetime.fromisoformat(bulletin["retrieved_at"])
        if (stamp.utcoffset() is None or stamp > now or expected_day(stamp) != due
                or bulletin["retrieved_at"] != stamp.astimezone(timezone.utc).isoformat()):
            raise ValueError("Ungültige Zeit der Tagesmeldung")
        rates = bulletin["rates"]
        if set(rates) != set(ecb_input.CCY[1:]):
            raise ValueError("Unvollständige Tagesmeldung")
        mark = _mark(rates[c] for c in ecb_input.CCY[1:])
        if self._report and stamp < self._report.received:
            if mark != self._report.mark:
                # This old session cannot overrule newer evidence in either direction.
                raise ValueError("Überholte Tagesmeldung")
            return True
        if self._report and stamp == self._report.received and mark != self._report.mark:
            self._report = _Report(stamp, None)
            self._disputed = True
            return False
        self._report = _Report(stamp, mark)
        return True

    def read(self, bulletin=None, *, clock=now_utc, fetch=None, build=None, require_report=False):
        with self._lock:
            now = clock()
            due = expected_day(now)
            previous = self._last.day if self._last else None
            if ((previous is not None and (previous > due or now < self._last.fetched))
                    or (self._attempt_day is not None and due < self._attempt_day)
                    or (self._report and now < self._report.received)):
                return View(due, None, "clock")
            if self._attempt_day != due:
                if self._disputed:
                    # Bound even an extended series of conflicts. Never evict
                    # an unresolved observation to make room for a new one.
                    if len(self._history) >= 8:
                        return View(due, None, "history_mismatch", conflict_day=min(self._history))
                    self._history[self._attempt_day] = self._report.mark
                self._report = self._conflict_day = None
                self._disputed = False
                self._attempt_day, self._attempts, self._retry = due, 0, None
            if previous in self._history:
                previous = None
            try:
                supplied = self._observe(bulletin, due, now)
            except (TypeError, KeyError, ValueError, ArithmeticError, AttributeError):
                return View(due, None, "mismatch")
            if previous == due:
                return self._checked(due, supplied)
            if self._disputed and not supplied:
                return View(due, None, "mismatch", previous=previous)
            if self._hold and now < self._hold:
                return View(due, None, "paused", self._hold, previous)
            if self._attempts >= MAX_ATTEMPTS or (self._retry and now < self._retry):
                return View(due, None, self._reason, self._retry, previous,
                            self._attempts >= MAX_ATTEMPTS, self._conflict_day)
            if require_report:
                start = clock()
                if start < now or expected_day(start) != due:
                    return View(expected_day(start), None, "clock")
                if not supplied:
                    return View(due, None, "bulletin")
            if fetch is None:
                return View(due, None, "needed" if supplied else "bulletin", previous=previous)
            self._attempts += 1
            self._reason = "missing"
            self._conflict_day = None
            try:
                payload = fetch()
                fetched = clock()
                if fetched < now or expected_day(fetched) != due:
                    return View(expected_day(fetched), None, "clock", previous=previous)
                self._reason = "invalid"
                dates, rows = ecb_input.parse_ecb(payload, as_of=fetched.astimezone(FRANKFURT).date())
                if dates[-1] != due:
                    self._reason = "delayed" if dates[-1] < due else "early"
                    raise ValueError("Abweichender Referenztag")
                # No partial update. A disagreed bulletin is never presented as confirmed.
                latest = _mark(rows[-1][1:])
                conflict = self._report is not None and self._report.mark != latest
                if conflict:
                    self._disputed = True
                for day, expected in self._history.items():
                    if (expected is None or day not in dates
                            or _mark(rows[dates.index(day)][1:]) != expected):
                        self._reason = "history_mismatch"
                        self._conflict_day = day
                        raise ValueError("Abweichende frühere Tagesmeldung")
                if conflict:
                    self._reason = "mismatch"
                    raise ValueError("Tagesvergleich abweichend")
                if build is None:
                    from .panel import build_frame
                    build = build_frame
                self._reason = "calculation"
                frame = build(dates, rows)
                if not isinstance(frame, str) or not frame:
                    raise ValueError("Kein Ergebnis")
                ready = clock()
                if ready < fetched or expected_day(ready) != due:
                    return View(expected_day(ready), None, "clock", previous=previous)
                self._last = Snapshot(due, fetched, sha256(payload).hexdigest(), frame)
                self._last_mark = latest
                self._history.clear()
                return self._checked(due, supplied)
            except Delayed as error:
                self._reason = "paused"
                self._hold = error.until
            except Exception:
                # No provider response, URL parameters, or server error on the page.
                pass
            self._retry = (clock() + BACKOFF[self._attempts - 1]
                           if self._attempts < MAX_ATTEMPTS else None)
            if self._retry and self._hold:
                self._retry = max(self._retry, self._hold)
            return View(due, None, self._reason, self._retry, previous,
                        self._attempts >= MAX_ATTEMPTS, self._conflict_day)

    def _checked(self, due, supplied):
        self._disputed = self._report is not None and self._report.mark != self._last_mark
        if self._disputed:
            return View(due, None, "mismatch")
        return View(due, self._last, "compared" if supplied else "archive")


class ArchiveService:
    """A single on-demand server task, separate from the display and the CORE collector.

    No timer and no queue. Readers of an in-progress archive see a waiting state.
    Only a confirmed bulletin for the due day can initiate the one-off task.
    """
    def __init__(self, *, clock=now_utc, fetch=download, build=None):
        self._gate = Lock()
        self._worker = None
        self._running = False
        self._pending = []
        self._store = Store()
        self._clock = clock
        self._fetch = fetch
        self._build = build

    def read(self, bulletin, *, wait=4.0):
        with self._gate:
            now = self._clock()
            due = expected_day(now)
            if not bulletin or bulletin.get("period") != due.isoformat():
                return View(due, None, "bulletin")
            if self._running:
                # A second render may already have a newer confirmed bulletin.
                # Retain at most two conflicting reports for the latest instant.
                stamp = datetime.fromisoformat(bulletin["retrieved_at"])
                last = (datetime.fromisoformat(self._pending[0]["retrieved_at"])
                        if self._pending else None)
                if last is None or stamp > last:
                    self._pending = [bulletin]
                elif (stamp == last and len(self._pending) == 1
                      and self._pending[0]["rates"] != bulletin["rates"]):
                    self._pending.append(bulletin)
                return View(due, None, "checking")
            cached = self._store.read(bulletin, clock=self._clock)
            if cached.status != "needed":
                return cached
            result = []

            def prepare():
                try:
                    result.append(self._store.read(bulletin, clock=self._clock,
                                                   fetch=self._fetch, build=self._build, require_report=True))
                except Exception:
                    result.append(View(due, None, "missing"))
                finally:
                    with self._gate:
                        try:
                            for update in self._pending:
                                self._store.read(update, clock=self._clock)
                        finally:
                            self._pending.clear()
                            self._running = False

            self._worker = task = Thread(target=prepare, name="daily-reference", daemon=True)
            self._running = True
            try:
                task.start()
            except RuntimeError:
                self._running = False
                return View(due, None, "missing")
        task.join(timeout=wait)
        if task.is_alive():
            return View(due, None, "checking")
        # No previously returned frame can overrule a newer report from a parallel session.
        with self._gate:
            if task is not self._worker:
                return View(due, None, "checking")
            if result and result[0].current is None:
                return result[0]
            return self._store.read(bulletin, clock=self._clock)


SERVICE = ArchiveService()
