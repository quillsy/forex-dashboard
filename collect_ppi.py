"""Bounded producer price checks for the existing collector. No credentials or CORE writes."""
import io
import json
import math
import os
import re
import sys
import tempfile
from calendar import monthrange
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
from pathlib import Path
from zipfile import ZipFile

from ppi_international import ONS, OGL, BFS, CH_PACKAGES, DATA, FILES, SERIES, read, rows_for, window
from ppi_export import ATTEMPTS, ATTEMPT_LIMIT, RELEASE_WAIT, REPLIES, parse_ppi_json
from research_clock import instant, stamp as read_stamp
from ppi_us import BLS_API, BLS_SERIES_IDS, research_snapshot

REPORT = "https://www.bls.gov/news.release/ppi.htm"
CH_TITLE = "Produzenten- und Importpreisindex, Produzentenpreisindex (PPI), Detailergebnisse"
CH_EXCLUSION = ("2) Total ohne Rohstoffe sowie rohstoffnahe und schwankungsintensive Produktgruppen "
                "(insbesondere landwirtschaftliche Produkte, Fleisch, Mineralölprodukte, Metalle, Gas).")
MONTHS = "Jan. Feb. März April Mai Juni Juli Aug. Sept. Okt. Nov. Dez.".split()
MONTH_NAMES = "Januar Februar März April Mai Juni Juli August September Oktober November Dezember".split()
CONTACT = "https://forex-dashboard-kmqlvrxygvgvsvygpzqed6.streamlit.app/?embed=true&fx_contact=ppi"
UK_MONTHS = "January February March April May June July August September October November December".split()


def require(condition):
    if not condition:
        raise ValueError("PPI_VALIDATION")


def one(items):
    result, = items
    return result


def workbook(blob):
    import openpyxl
    with ZipFile(io.BytesIO(blob)) as archive:
        require(len(archive.infolist()) < 500 and sum(i.file_size for i in archive.infolist()) < 80_000_000)
    return openpyxl.load_workbook(io.BytesIO(blob), read_only=True, data_only=True, keep_links=False)


def positive(x):
    require(type(x) in (float, int) and math.isfinite(x) and 0 < x < 1000)
    return Decimal(str(x))


def rounded(x):
    return x.quantize(Decimal("0.1"), rounding=ROUND_HALF_UP)


def us_prices(payload, report, stamp):
    """Match both the exact series and all four rates against the BLS release."""
    from bs4 import BeautifulSoup

    def rate_matches(text, expected):
        # Compare the printed number before a float conversion can turn a
        # discrepancy into an apparent match, especially around zero.
        try:
            rate = Decimal(text)
        except InvalidOperation:
            return False
        return rate.is_finite() and rate == Decimal(str(expected))

    snapshot = research_snapshot(payload, stamp)
    date = datetime.strptime(snapshot["period"], "%Y-%m")
    month = "January February March April May June July August September October November December".split()[date.month-1]
    soup = BeautifulSoup(report, "html.parser")
    table = one(t for t in soup.select("table") if t.caption and t.caption.text.strip().startswith("Table 1."))
    require(f"[{month} {date.year}]" in table.caption.get_text(" ", strip=True))
    rows = [[c.get_text(" ", strip=True) for c in r.select("td,th")] for r in table.select("tr")]
    require("Unadjusted 12-month percent change" in " ".join(rows[0])
            and "Seasonally adjusted 1-month percent change" in " ".join(rows[0]))
    for key, code in (("headline", "4"), ("core", "49104")):
        row = one(r for r in rows if r[1:3] == ["FD", code])
        require(len(row) == 10 and rate_matches(row[4], snapshot[key]["yoy_pct"])
                and rate_matches(row[-1], snapshot[key]["mom_pct"]))
    require(len(rows_for("USD", snapshot, stamp)) == 2)
    return snapshot


def uk_asset(page, stamp):
    """Match the ONS licence, dated listing and exact path. Never follow a supplied URL."""
    from bs4 import BeautifulSoup
    period, start, end = window("GBP", stamp)
    year, m = map(int, period.split("-"))
    month = UK_MONTHS[m-1].lower()
    soup = BeautifulSoup(page, "html.parser")
    meta = [node.parent.get_text(" ", strip=True) for node in soup.select(".meta__term")]
    for title, day in (("Release date:", start), ("Next release:", end)):
        value = one(x for x in meta if x.startswith(title))
        require(value == f"{title} {day.day} {UK_MONTHS[day.month-1]} {day.year}")
    links = soup.select("a[href]")
    require(any(a["href"] in (OGL, OGL.replace("https:", "http:"))
                and a.get_text(" ", strip=True) == "Open Government Licence v3.0" for a in links))
    origin = "https://www.ons.gov.uk"
    path = ("/file?uri=" + ONS.removeprefix(origin) + f"/december2008to{month}{year}/"
            f"ppistatistics{month[:3]}{year}.xlsx")
    listings = [a["href"] for a in links if a["href"].startswith("/file?uri=" + ONS.removeprefix(origin) + "/")]
    require(listings and listings[0] == path and listings.count(path) == 1)
    return origin + path


def uk_prices(blob, stamp):
    """Verify both national series in the same ONS bulletin."""
    period, start, end = window("GBP", stamp)
    result = dict(period=period, retrieved_at=stamp.isoformat(), license="OGL-3.0")
    doc = workbook(blob)
    try:
        cover = list(doc["Cover sheet"].values)
        for label, day in (("Released:", start), ("Next release:", end)):
            date = one(r[1] for r in cover if r[0] == label)
            require(isinstance(date, datetime) and date.date() == day.date())
        labels = list(doc["Description"].values)
        rows = list(doc["Index"].values)
        require(rows[0][:9] == ("Bulletin Period", "Data Period", "CDID", "Index Value",
                "Inflation Rate (1-month)", "Inflation Rate (12-month)", "Provisional Marker",
                "Revision Marker", "Publication Marker"))
        for key, sid, code, sector in (("headline", "GB7S", 6150333333, "C"),
                                       ("core", "GBBV", 6150333390, "C_XC10TC12_XC19")):
            desc = one(r for r in labels if r[0] == sid)
            require(desc[1:4] == (code, sector, "Headline - Output"))
            selected = [r for r in rows if r[2] == sid]
            require(all(r[0] == period and r[1] <= period for r in selected))
            row = one(r for r in selected if r[1] == period)
            require(row[6:9] == ("P", None, None))
            current = positive(row[3])
            ref = datetime.fromisoformat(period + "-01")
            prior = [(ref - timedelta(days=1)).strftime("%Y-%m"), f"{ref.year-1}-{ref.month:02}"]
            for rate, month in zip(row[4:6], prior):
                prev = one(r for r in selected if r[1] == month)
                require(prev[8] is None and type(rate) in (int, float))
                # ONS computes rates at higher precision than its published indices.
                base = positive(prev[3])
                actual = Decimal(str(rate))
                require((current - Decimal(".05")) * 100 / (base + Decimal(".05")) - 100 - Decimal(".05")
                        <= actual <= (current + Decimal(".05")) * 100 / (base - Decimal(".05")) - 100 + Decimal(".05"))
            result[key] = dict(series=sid, mom_pct=row[4], yoy_pct=row[5], preliminary=True)
    finally:
        doc.close()
    require(len(rows_for("GBP", result, stamp)) == 2)
    return result


def swiss_assets(catalog, stamp, *, historical=False):
    period, start, _ = window("CHF", stamp)
    y, m = map(int, period.split("-"))
    end = f"{monthrange(y,m)[1]}.{m}.{y}"
    items = catalog["data"]
    require(len(items) == catalog["total"] and 2 <= len(items) <= 100)
    sheet = one(x for x in items if x["description"]["titles"]["main"] == CH_TITLE)
    press = one(x for x in items if x["bfs"]["articleModel"]["code"] == "MM"
                and x["description"]["titles"]["main"].startswith("Produzenten- und Importpreisindex "))
    assets = []
    for item, ext, beginning in ((sheet, "xlsx", "1.5.2003"), (press, "pdf", f"1.{m}.{y}")):
        desc = item["description"]
        rules = desc["categorization"]
        license_info = one(rules["termsOfUse"])
        require(license_info["code"] == "OPEN-BY" and license_info["id"] == 900004
                and [x["code"] for x in rules["copyrights"] if x.get("level") == 1] == ["BFS"])
        require(item["ids"]["gnp"] == CH_PACKAGES[start.date().isoformat()]
                and desc["bibliography"]["period"] == beginning + "-" + end)
        bfs = item["bfs"]
        require(read_stamp(bfs["embargo"]) == start
                and bfs["provisional"] is False
                and (bfs["lifecycleGroup"] == "CURRENT" or
                     (historical is True and bfs["lifecycleGroup"] == "NON_CURRENT")))
        source = one(l for l in item["links"] if l["rel"] == "master")
        asset = item["ids"]["damId"]
        require(type(asset) is int and asset > 0 and source["format"] == ext
                and source["href"] == BFS + f"assets/{asset}/master")
        assets.append(source["href"])
    return assets


def swiss_prices(blob, pdf, stamp):
    from pypdf import PdfReader
    period, start, _ = window("CHF", stamp)
    year, m = map(int, period.split("-"))
    result = dict(period=period, package=CH_PACKAGES[start.date().isoformat()],
                  retrieved_at=stamp.isoformat(), license="OPEN-BY")
    doc = workbook(blob)
    try:
        rows = list(doc["INDEX_m"].values)
    finally:
        doc.close()
    require(rows[3][0] == "<PPI_DET>" and rows[6][0] == "<BAS2025_KURZ>")
    dates = [f"{MONTHS[i%12]} {2003+i//12}" for i in range(4, (year-2003)*12+m)]
    require(list(rows[7][15:]) == dates)
    require(one(r for r in rows if r[0] == "<KOMMPPI_2>")[3] == CH_EXCLUSION)
    pages = PdfReader(io.BytesIO(pdf)).pages
    require(0 < len(pages) <= 15)
    note = "\n".join(p.extract_text(extraction_mode="layout") for p in pages[:5])
    lines = [" ".join(s.split()) for s in note.splitlines()]
    require(lines.count(f"Statistische Kennzahlen im {MONTH_NAMES[m-1]} {year}") == 1)
    first = one(i for i,s in enumerate(lines) if s.startswith("Produzentenpreisindex: Total "))
    last = one(i for i,s in enumerate(lines) if s.startswith("Importpreisindex: Total "))
    core = one(s for s in lines[first+1:last] if s.startswith("Kerninflation "))
    for name, tag, weight, text, sid in (
        ("headline", "<PPI_TOT>", "100,0000", lines[first], "PPI_TOT"),
        ("core", "<CORE INFL2>", "91,1261", core, "9301_2"),
    ):
        row = one(r for r in rows if r[0] == tag)
        require(name != "core" or row[2] == sid)
        require(abs(positive(row[14]) - Decimal(weight.replace(",", "."))) < Decimal("1e-10")
                and row[15+dates.index("Dez. 2025")] == 100)
        fields = text.split()
        require(fields[-5] == weight)
        current = positive(row[-1])
        values = [rounded(current)] + [rounded((current / positive(row[-i]) - 1)*100) for i in (2, 13)]
        require(values == [Decimal(fields[i].replace(",", ".")) for i in (-4, -3, -1)])
        result[name] = dict(series=sid, mom_pct=float(values[1]), yoy_pct=float(values[2]), preliminary=False)
    require(len(rows_for("CHF", result, stamp)) == 2)
    return result


def request(url, *, post=False, limit=4_000_000):
    """Fixed public origins only. No credentials, redirects, retries or error bodies."""
    import requests
    with requests.Session() as session:
        session.trust_env = False
        session.headers.clear()
        agent = "FXMacroResearch/1.0"
        if url.startswith("https://www.ons.gov.uk/"):
            require(not post)
            agent += f" (FX Dashboard +{CONTACT})"
        session.headers["User-Agent"] = agent
        with session.request("POST" if post else "GET", url, stream=True,
                             json={"seriesid": list(BLS_SERIES_IDS)} if post else None,
                             timeout=(5, 15), allow_redirects=False) as response:
            expected = requests.Request("POST" if post else "GET", url).prepare().url
            require(response.status_code == 200 and not response.history and response.url == expected)
            fields = {name.lower(): value for name, value in response.headers.items()}
            require("content-range" not in fields)
            length = fields.get("content-length")
            if length is not None:
                require(isinstance(length, str) and re.fullmatch(r"[0-9]{1,12}", length))
                require("transfer-encoding" not in fields and 0 < int(length) <= limit)
            result = bytearray()
            for chunk in response.iter_content(16384):
                result.extend(chunk)
                require(len(result) <= limit)
            require(result)
            if length is not None and fields.get("content-encoding", "identity").lower() == "identity":
                require(len(result) == int(length))
            return bytes(result)


def collect(currency, stamp, fetch=request):
    stamp = instant(stamp)
    require(window(currency, stamp))
    if currency == "USD":
        payload = parse_ppi_json(fetch(BLS_API, post=True))
        return us_prices(payload, fetch(REPORT), stamp)
    if currency == "GBP":
        url = uk_asset(fetch(ONS, limit=1_000_000), stamp)
        return uk_prices(fetch(url, limit=8_000_000), stamp)
    require(currency == "CHF")
    _, start, _ = window("CHF", stamp)
    url = BFS + "packages/" + CH_PACKAGES[start.date().isoformat()] + "/assets/de"
    book, note = swiss_assets(parse_ppi_json(fetch(url)), stamp)
    return swiss_prices(fetch(book), fetch(note), stamp)


def save(path, obj, *, before_replace=None):
    from publication_guard import validate_outputs
    require(not path.is_symlink())
    with tempfile.NamedTemporaryFile(mode="w", dir=path.parent, prefix=".ppi-", suffix=".json",
                                     encoding="utf-8", delete=False) as output:
        tmp = Path(output.name)
        try:
            json.dump(obj, output, allow_nan=False, sort_keys=True, indent=2)
            output.write("\n")
            output.flush()
            os.fsync(output.fileno())
            output.close()
            validate_outputs([tmp])
            if before_replace is not None:
                before_replace()
            os.replace(tmp, path)
        finally:
            tmp.unlink(missing_ok=True)


def ledger(folder):
    attempts = read(folder / ATTEMPTS)
    require(type(attempts) is dict and set(attempts) == set(FILES))
    for key, entry in attempts.items():
        require(set(entry) == {"period", "started_at"})
        start = read_stamp(entry["started_at"])
        interval = window(key, start)
        require(interval and interval[0] == entry["period"])
    return attempts


@contextmanager
def reservation_lock(folder):
    """Serialize ledger changes in the POSIX collection directory."""
    import fcntl
    directory = os.open(folder, os.O_RDONLY | os.O_DIRECTORY)
    try:
        fcntl.flock(directory, fcntl.LOCK_EX)
        yield
    finally:
        os.close(directory)


def _proof(currency, period, start):
    return {"currency": currency, "period": period, "started_at": instant(start).isoformat()}


def _pending(folder, currency):
    require(currency in FILES or currency in ("EUR", "CAD", "EURPPI"))
    return folder / f".attempt-{currency}.ready.json"


def record_reservation(folder, currency, period, start):
    # This local file never travels with the public ledger. A checkout of the
    # already reserved month must not be able to start a second request.
    save(_pending(folder, currency), _proof(currency, period, start))


def reserve(folder, now):
    with reservation_lock(folder):
        return _reserve(folder, now)


def _predecessor_issue(snapshot, reserved_month):
    """Diagnose the local baseline without exposing its contents or retrying."""
    if snapshot is None:
        return "PREVIOUS_MISSING_OR_UNREADABLE"
    month = snapshot.get("period") if isinstance(snapshot, dict) else None
    if (not isinstance(month, str)
            or not re.fullmatch(r"(?!0000)[0-9]{4}-(?:0[1-9]|1[0-2])", month)):
        return "PREVIOUS_MONTH_INVALID"
    # A failed attempt can leave an older snapshot, never a later one.
    if month > reserved_month:
        return "PREVIOUS_MONTH_AHEAD_OF_LEDGER"
    return None


def _reserve(folder, now):
    """At most one new monthly attempt per automated source, after a publication buffer."""
    now = instant(now)
    attempts = ledger(folder)
    due = []
    for currency in attempts:
        schedule = window(currency, now)
        if not schedule:
            continue
        period, start, _ = schedule
        if attempts[currency]["period"] >= period or now < start + RELEASE_WAIT:
            continue
        existing = read(folder / FILES[currency])
        issue = _predecessor_issue(existing, attempts[currency]["period"])
        if issue:
            # Only known codes are logged. The workflow consumes stdout as a currency list.
            print(f"PPI_{currency}_{issue}", file=sys.stderr)
            continue
        attempts[currency] = {"period": period, "started_at": now.isoformat()}
        due.append(currency)
    if due:
        save(folder / ATTEMPTS, attempts)
        for currency in due:
            record_reservation(folder, currency, attempts[currency]["period"], now)
    return due


def claim_once(folder, currency, period, start):
    """Only the directory which made a new reservation may consume it."""
    pending = _pending(folder, currency)
    with reservation_lock(folder):
        require(read(pending) == _proof(currency, period, start))
        _consume(folder, currency, period, pending)


def _consume(folder, currency, period, pending):
    require(re.fullmatch(r"[0-9]{4}-[0-9]{2}" + (r"-[0-9]{2}" if currency == "EUR" else ""), period))
    marker = folder / f".attempt-{currency}-{period}.used"
    try:
        fd = os.open(marker, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
    except FileExistsError:
        raise ValueError("Reservation already used") from None
    os.close(fd)
    pending.unlink()
    if os.name == "posix":
        directory = os.open(folder, os.O_RDONLY | os.O_DIRECTORY)
        try:
            os.fsync(directory)
        finally:
            os.close(directory)


def refresh(folder, currency, now, fetch=request, *, clock=None):
    """Called only after the new reservation was committed and pushed successfully."""
    now = instant(now)
    if clock is None:
        clock = lambda: datetime.now(timezone.utc)
    require(callable(clock))
    attempt = ledger(folder)[currency]
    start = read_stamp(attempt["started_at"])
    period, released, _ = window(currency, now)
    require(instant(released) + RELEASE_WAIT <= start <= now < start + ATTEMPT_LIMIT
            and period == attempt["period"])
    path = folder / FILES[currency]
    old = read(path)
    require(_predecessor_issue(old, period) is None and old["period"] < period)
    claimed = False
    # The reservation must still be valid after each transfer and after parsing.
    last = now

    replies = []

    def checked_time(received=None):
        nonlocal last
        require(ledger(folder)[currency] == attempt and read(path) == old)
        sampled = instant(clock()) if received is None else received
        require(last <= sampled < start + ATTEMPT_LIMIT)
        schedule = window(currency, sampled)
        require(schedule and schedule[0] == period)
        last = sampled
        return sampled

    def guarded_fetch(*args, **kwargs):
        nonlocal claimed
        require(len(replies) < REPLIES[currency])
        checked_time()
        if not claimed:
            claim_once(folder, currency, period, start)
            claimed = True
            checked_time()
        response = fetch(*args, **kwargs)
        # Sample immediately after the complete body, before further parsing.
        received = instant(clock())
        require(type(response) is bytes and response)
        replies.append(checked_time(received).isoformat())
        return response

    updated = collect(currency, now, guarded_fetch)
    require(claimed and len(replies) == REPLIES[currency])
    completed = checked_time()
    updated["retrieved_at"] = completed.isoformat()
    updated["receipt"] = dict(currency=currency, period=period, reserved_at=start.isoformat(),
                              responses_at=replies, checked_at=completed.isoformat())
    require(updated["period"] == period and len(rows_for(currency, updated, completed)) == 2)
    save(path, updated)


def main():
    if len(sys.argv) == 2 and sys.argv[1] == "reserve":
        now = datetime.now(timezone.utc)
        due = list(reserve(DATA, now))
        try:
            from collect_ca_ippi import reserve as reserve_ca
            if reserve_ca(DATA, now):
                due.append("CAD")
        except Exception:
            print("CAD IPPI reservation unavailable.", file=sys.stderr)
        try:
            from collect_eu_ppi import reserve as reserve_eu
            if reserve_eu(DATA, now):
                due.append("EUR")
        except Exception:
            print("EUR PPI reservation unavailable.", file=sys.stderr)
        print(" ".join(due))
        return
    require(len(sys.argv) >= 3 and sys.argv[1] == "refresh")
    currencies = sys.argv[2:]
    require(len(set(currencies)) == len(currencies) and set(currencies) <= set(FILES) | {"CAD", "EUR"})
    success = True
    for currency in currencies:
        try:
            if currency == "CAD":
                from collect_ca_ippi import refresh as refresh_ca
                refresh_ca(DATA, datetime.now(timezone.utc))
            elif currency == "EUR":
                from collect_eu_ppi import refresh as refresh_eu
                refresh_eu(DATA, datetime.now(timezone.utc))
            else:
                refresh(DATA, currency, datetime.now(timezone.utc))
        except Exception:
            print(currency, "PPI update unavailable. Retained previous snapshot.", file=sys.stderr)
            success = False
    if not success:
        sys.exit(1)


if __name__ == "__main__":
    try:
        main()
    except Exception:
        sys.exit("PPI validation failed.")
