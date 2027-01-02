import os
import re
import io
import time
import itertools
import streamlit as st
import pandas as pd
import numpy as np
from provider_transport import load_dashboard_environment, transport as requests
import live_data
from pathlib import Path
from research_panel import render_research_panel, render_archive_summary
from economic_surprise_panel import render_surprise_research
from niche_context_panel import render_niche_context
from mof_context_panel import render_mof_context
from ec_industry_research import render_ec_industry
from datetime import datetime, timedelta
import plotly.express as px
import plotly.graph_objects as go

load_dashboard_environment(Path(__file__).resolve().parent)

CURRENT_MODEL_VERSION = "CORE_V2_8_2026_09"


def refresh_live_view_if_due(rendered_at, now=None):
    """Revalidate the whole displayed view; never fetch or alter CORE data here."""
    now = time.monotonic() if now is None else now
    if now - rendered_at >= 30:
        st.rerun()


# Set up page config
st.set_page_config(
    page_title="Institutional Forex Fundamental Dashboard",
    page_icon="⚖️",
    layout="wide",
    initial_sidebar_state="collapsed"
)

# Public contact for the ONS collector. Keep this view independent of market data.
if (os.environ.get("FX_COLLECTOR") != "1" and not getattr(st, "_mock_mode", False)
        and st.query_params.get("fx_contact") == "ppi"):
    from ppi_contact import render_contact
    render_contact(st)
    st.stop()

# ----------------- AUTOMATED VERIFIED G8 POLICY RATE ENGINE -----------------
import json

# UI instances copy one public collector batch; they never launch a provider
# collector. Pin before defining the policy path so every view uses that batch.
def prepare_live_snapshot():
    if os.environ.get("FX_COLLECTOR") == "1" or getattr(st, "_mock_mode", False):
        return {"outcome": "DISABLED"}
    from shared_snapshot import display_poll
    live_data.clear_render_directory()
    result = display_poll.poll()
    live_data.pin_render_directory()
    return result


LIVE_SNAPSHOT_REFRESH = prepare_live_snapshot()

POLICY_RATES_CACHE_FILE = str(live_data.selected_live_directory() / ".policy_rates_cache.json")

def find_current_rate_episode_start(observations, current_rate, default_effective_date=None):
    """Walk only the current uninterrupted episode; require an observed boundary."""
    records = {}
    for obs in observations or []:
        if isinstance(obs, dict):
            date = obs.get("date", obs.get("d"))
            value = next((obs[k] for k in ("value", "v", "rate") if k in obs and obs[k] is not None), None)
        elif isinstance(obs, (list, tuple)) and len(obs) >= 2:
            date, value = obs[:2]
        else:
            continue
        date = _policy_date(date)
        try:
            value = _policy_rate(value)
        except (TypeError, ValueError):
            continue
        if date:
            if date in records and abs(records[date] - value) > 1e-8:
                return None
            records[date] = value
    ordered = sorted(records.items())
    if not ordered or abs(ordered[-1][1] - float(current_rate)) > 1e-8:
        return None
    start = ordered[-1][0]
    for date, value in reversed(ordered):
        if abs(value - float(current_rate)) > 1e-8:
            return start
        start = date
    # A truncated constant history cannot establish when this episode began.
    return default_effective_date

POLICY_RATE_DEFINITIONS = live_data.POLICY_RATE_DEFINITIONS
POLICY_VERIFICATION_MAX_AGE_DAYS = live_data.POLICY_VERIFICATION_MAX_AGE_DAYS
POLICY_OFFICIAL_HOSTS = live_data.POLICY_OFFICIAL_HOSTS


def _policy_now():
    from datetime import timezone
    return datetime.now(timezone.utc)


def _policy_date(value):
    import re
    if value is None or not str(value).strip():
        return None
    value = str(value).strip()
    if re.fullmatch(r"\d{4}(?:-\d{2})?", value):
        return None  # A month/year cannot establish an exact effective date.
    try:
        if re.fullmatch(r"\d{4}-\d{2}-\d{2}", value):
            return datetime.fromisoformat(value).date().isoformat()
        if re.fullmatch(r"\d{2}\.\d{2}\.\d{4}", value):
            return datetime.strptime(value, "%d.%m.%Y").strftime("%Y-%m-%d")
        parsed = pd.to_datetime(value.replace("Sept.", "Sep").replace("Jun.", "Jun"), utc=True)
        return parsed.strftime("%Y-%m-%d") if not pd.isna(parsed) else None
    except (ValueError, TypeError, OverflowError):
        return None


def _policy_rate(value):
    import math
    if isinstance(value, bool):
        raise ValueError("INVALID_RATE")
    text = str(value).strip().replace("%", "").replace("−", "-")
    for fraction, decimal in {"¼": ".25", "½": ".5", "¾": ".75"}.items():
        text = text.replace(fraction, decimal)
    # Fed statements use mixed fractions, e.g. 3-1/2 to 3-3/4.
    import re
    mixed = re.fullmatch(r"(\d+)[\s‐‑–-]+(\d+)/(\d+)", text)
    number = (float(mixed[1]) + float(mixed[2]) / float(mixed[3])) if mixed else float(text)
    if not math.isfinite(number) or not -10 <= number <= 30:
        raise ValueError("INVALID_RATE")
    return number


def _policy_url_allowed(currency, url):
    from urllib.parse import urlsplit
    if not isinstance(url, str) or not url or any(c.isspace() or ord(c) < 32 for c in url):
        return False
    try:
        parsed = urlsplit(url)
        return bool(parsed.scheme == "https" and parsed.hostname in POLICY_OFFICIAL_HOSTS.get(currency, set())
                    and parsed.username is None and parsed.password is None and parsed.port in (None, 443)
                    and parsed.path and not parsed.fragment)
    except ValueError:
        return False


def _policy_request(currency, url, params=None):
    """Require the requested series or document before reading the response body."""
    from collections.abc import Mapping
    from requests import Request
    from official_yields import timed_rate_request
    if not _policy_url_allowed(currency, url):
        raise ValueError("UNAPPROVED_POLICY_SOURCE")
    headers = {"User-Agent": "ForexDashboard/2.6 official policy verification"} if currency == "GBP" else {}
    response = timed_rate_request(requests, url, clock=_policy_now, params=params, timeout=(5, 15),
                                  headers=headers, allow_redirects=False)
    status = getattr(response, "status_code", None)
    if type(status) is not int:
        raise ValueError("INVALID_POLICY_RESPONSE")
    response.raise_for_status()
    # Do not expose request parameters in exceptions or policy evidence.
    expected = Request("GET", url, params=params).prepare().url
    fields = getattr(response, "headers", None)
    if (status != 200 or getattr(response, "history", None) != []
            or getattr(response, "url", None) != expected or not isinstance(fields, Mapping)
            or any(not isinstance(k, str) or k.lower() == "content-range" for k in fields)):
        raise ValueError("INVALID_POLICY_RESPONSE")
    return response


def _policy_html(currency, url):
    from bs4 import BeautifulSoup
    soup = BeautifulSoup(_policy_request(currency, url).text, "html.parser")
    for node in soup(["script", "style", "nav", "header", "footer"]):
        node.decompose()
    return soup


def _policy_text(soup):
    return " ".join(soup.get_text(" ", strip=True).split())


def _policy_match_rate(text, patterns):
    import re
    for pattern in patterns:
        match = re.search(pattern, text, re.I)
        if match:
            return _policy_rate(match[1])
    raise ValueError("POLICY_INSTRUMENT_NOT_FOUND")


def _policy_published_date(soup):
    import re
    for node in soup.select('time[datetime], meta[property="article:published_time"], meta[name="date"]'):
        value = _policy_date(node.get("datetime") or node.get("content"))
        if value:
            return value
    for node in soup.select(".date, .published-date, .release-date"):
        value = _policy_date(node.get_text(" ", strip=True))
        if value:
            return value
    match = re.search(r"Published (?:on )?(\d{1,2}\s+[A-Za-z]+\s+20\d{2})", _policy_text(soup), re.I)
    return _policy_date(match[1]) if match else None


def _policy_evidence(currency, url, rate, **metadata):
    if not _policy_url_allowed(currency, url):
        raise ValueError("UNAPPROVED_POLICY_SOURCE")
    return dict(currency=currency, instrument=POLICY_RATE_DEFINITIONS[currency]["instrument"],
                source_url=url, rate=_policy_rate(rate), retrieved_at=_policy_now().isoformat(), **metadata)


def _policy_history_evidence(currency, url, observations):
    records = []
    today = _policy_now().date().isoformat()
    for date, value in observations:
        date = _policy_date(date)
        try:
            value = _policy_rate(value)
        except (TypeError, ValueError):
            continue
        if date and date <= today:
            records.append((date, value))
    records.sort()
    if not records:
        raise ValueError("EMPTY_POLICY_HISTORY")
    # A hold can inherit its effective date from the cache. Do not let that
    # fallback turn a contradictory history into a new confirmation.
    for (date, low), (other, high) in zip(records, records[1:]):
        if date == other and high - low > 1e-8:
            raise ValueError("POLICY_HISTORY_CONFLICT")
    rate = records[-1][1]
    effective = find_current_rate_episode_start(records, rate)
    previous = next((v for d, v in reversed(records) if abs(v - rate) > 1e-8), None)
    return _policy_evidence(currency, url, rate, rate_effective_date=effective,
                            previous_rate=previous, observation_date=records[-1][0])


def _policy_table_history(currency, url, soup, rate_column=1, ecb=False):
    records, linked_rows = [], []
    year = None
    for row in soup.find_all("tr"):
        cells = [x.get_text(" ", strip=True) for x in row.find_all(["td", "th"])]
        if not cells:
            continue
        date_text = cells[0]
        rate_index = rate_column
        if ecb:
            if len(cells) >= 6 and cells[0].isdigit() and len(cells[0]) == 4:
                year, date_text, rate_index = cells[0], cells[1], 2
            elif year and len(cells) >= 5:
                rate_index = 1
            else:
                continue
            date_text = date_text.replace(".", "") + " " + year
        elif not any(c.isalpha() for c in date_text) and not (len(date_text) >= 10 and "-" in date_text):
            continue
        date = _policy_date(date_text)
        if not date or date > _policy_now().date().isoformat() or len(cells) <= rate_index:
            continue
        try:
            value = _policy_rate(cells[rate_index])
        except (TypeError, ValueError):
            continue
        records.append((date, value))
        linked_rows.append((date, row))
    evidence = _policy_history_evidence(currency, url, records)
    return evidence, sorted(linked_rows, key=lambda item: item[0], reverse=True)


def _policy_latest_link(currency, base_url, soup, pattern):
    import re
    from urllib.parse import urljoin
    candidates = []
    for a in soup.find_all("a", href=True):
        url = urljoin(base_url, a["href"])
        match = re.search(pattern, url)
        if match and _policy_url_allowed(currency, url):
            raw_date = match[1]
            if len(raw_date) == 6:
                raw_date = "20" + raw_date
            date = _policy_date(raw_date)
            if date and date <= _policy_now().date().isoformat():
                candidates.append((date, url))
    if not candidates:
        raise ValueError("OFFICIAL_DECISION_NOT_FOUND")
    return max(candidates)


def _policy_pdf_text(currency, url):
    from pypdf import PdfReader
    return " ".join(" ".join(page.extract_text() or "" for page in PdfReader(io.BytesIO(_policy_request(currency, url).content)).pages).split())



def _policy_ecb_pending(text, decision, table_soup, current, api_available):
    """Verify an announced rate against its exact future effective table row."""
    import re
    from datetime import datetime, timezone
    from zoneinfo import ZoneInfo
    match = re.search(r'deposit facility.{0,180}?(?:at|to|be)\s+(\d+(?:\.\d+)?)\s*%.{0,160}?with effect from (\d{1,2} [A-Za-z]+ 20\d{2})', text, re.I)
    if not match:
        raise ValueError('ECB_DECISION_TABLE_CONFLICT')
    rate, effective = _policy_rate(match[1]), _policy_date(match[2])
    now = _policy_now()
    if not effective or decision > effective:
        raise ValueError('ECB_EFFECTIVE_DATE_INVALID')
    cutoff = datetime.fromisoformat(effective).replace(tzinfo=ZoneInfo('Europe/Berlin')).astimezone(timezone.utc)
    if now >= cutoff or not api_available:
        raise ValueError('ECB_CURRENT_RATE_UNCONFIRMED')
    rows, year = [], None
    for row in table_soup.find_all('tr'):
        cells = [c.get_text(' ', strip=True) for c in row.find_all(['td','th'])]
        if len(cells) >= 6 and cells[0].isdigit() and len(cells[0]) == 4:
            year, date_text, value = cells[0], cells[1], cells[2]
        elif year and len(cells) >= 5:
            date_text, value = cells[0], cells[1]
        else:
            continue
        date = _policy_date(date_text.replace('.', '')+' '+year)
        if date == effective:
            rows.append(_policy_rate(value))
    if len(rows) != 1 or abs(rows[0]-rate) > 1e-8 or abs(current-rate) < 1e-8:
        raise ValueError('ECB_PENDING_TABLE_CONFLICT')
    return {'announced_rate': rate, 'announced_effective_date': effective,
            'valid_until': cutoff.isoformat(), 'deadline_basis': 'ECB date-only effective date; conservative start of Frankfurt day'}


def _policy_boj_latest_decision():
    """Use the preceding year only after an empty or confirmed-404 current index."""
    import re
    from requests import HTTPError
    from urllib.parse import urljoin
    from zoneinfo import ZoneInfo
    today = _policy_now().astimezone(ZoneInfo("Asia/Tokyo")).date()
    indexes = {}
    for year in (today.year, today.year - 1):
        index = f"https://www.boj.or.jp/en/mopo/mpmdeci/mpr_{year}/index.htm"
        try:
            soup = _policy_html("JPY", index)
        except HTTPError as exc:
            response = exc.response
            if (year != today.year or response is None or response.status_code != 404
                    or getattr(response, "history", None) != []
                    or any(not isinstance(k, str) or k.lower() in ("location", "retry-after", "content-range")
                           for k in response.headers)):
                raise
            if response.url != index and not (
                    response.url == "https://www.boj.or.jp"
                    and getattr(response, "_boj_missing_index_year", None) == str(year)):
                raise
            indexes[index] = None
            continue
        indexes[index] = soup
        candidates = []
        for anchor in soup.find_all("a", href=True):
            url = urljoin(index, anchor["href"])
            match = re.search(r"/k(\d{6})a\.pdf$", url)
            if not match or not _policy_url_allowed("JPY", url):
                continue
            date = _policy_date("20" + match[1])
            if not date or not date.startswith(str(year)):
                raise ValueError("BOJ_DECISION_INDEX_DATE_CONFLICT")
            if date <= today.isoformat():
                candidates.append((date, url))
        if candidates:
            decision, statement = max(candidates)
            return index, soup, decision, statement, indexes
        heading = soup.find("h1")
        if heading is None or heading.get_text(" ", strip=True) != f"Monetary Policy Releases {year}":
            raise ValueError("BOJ_DECISION_INDEX_UNRECOGNIZED")
    raise ValueError("OFFICIAL_DECISION_NOT_FOUND")


def _policy_boj_change_links(index, soup, decision, indexes=None):
    """Search at most three official year indexes, only as far as needed."""
    import re
    from urllib.parse import urljoin
    from zoneinfo import ZoneInfo
    current_year = _policy_now().astimezone(ZoneInfo("Asia/Tokyo")).year
    indexes = dict(indexes or {})
    indexes[index] = soup
    for year in range(current_year, current_year - 3, -1):
        year_index = f"https://www.boj.or.jp/en/mopo/mpmdeci/mpr_{year}/index.htm"
        year_soup = indexes[year_index] if year_index in indexes else _policy_html("JPY", year_index)
        if year_soup is None:  # Current-year 404 already verified by decision discovery.
            continue
        links = set()
        for a in year_soup.find_all("a", href=True):
            if "Change in the Guideline for Money Market Operations" not in a.get_text(" ", strip=True) or "Reference" in a.get_text():
                continue
            candidate = urljoin(year_index, a["href"])
            match = re.search(r"/k(\d{6})a\.pdf$", candidate)
            date = _policy_date("20" + match[1]) if match else None
            if date and date.startswith(str(year)) and date <= decision:
                links.add(candidate)
        yield from sorted(links, reverse=True)


def _policy_boj_terms_revision(text):
    """Read the last revision date of the consolidated deposit-facility terms."""
    import re
    preamble = re.split(r"\b1\.\s*Purpose\b", text, maxsplit=1, flags=re.I)[0]
    dates = [_policy_date(value) for value in re.findall(r"[A-Za-z]+\s+\d{1,2},\s+20\d{2}", preamble)]
    return max(dates) if dates else None


def _policy_boj_current_guideline(soup):
    """Read the current overnight policy guideline, not adjacent deposit/loan rates."""
    import re
    text = _policy_text(soup)
    pattern = (r"\bGuideline\s+The Bank will encourage the uncollateralized\s+"
               r"overnight call rate to remain at around\s+([+-]?\d+(?:\.\d+)?)\s+percent\b")
    matches = re.findall(pattern, text, re.I)
    if len(matches) != 1:
        raise ValueError("BOJ_CURRENT_GUIDELINE_UNCONFIRMED")
    return _policy_rate(matches[0])


def _policy_deposit_rows(payload):
    """Read exactly one SDMX time series. Index keys cannot alias another day."""
    import re
    try:
        datasets = payload["dataSets"]
        dimensions = payload["structure"]["dimensions"]
        if not isinstance(datasets, list) or len(datasets) != 1:
            raise ValueError
        series = datasets[0]["series"]
        time = dimensions["observation"]
        if (not isinstance(series, dict) or len(series) != 1 or not isinstance(time, list)
                or len(time) != 1 or time[0].get("id", "TIME_PERIOD") != "TIME_PERIOD"):
            raise ValueError
        key, entry = next(iter(series.items()))
        if not re.fullmatch(r"0(?::0)*", key):
            raise ValueError
        # Some archived responses only carry the time dimension. If the
        # series dimensions are present they must identify the deposit rate.
        if "series" in dimensions:
            axes = dimensions["series"]
            target = ("B", "U2", "EUR", "4F", "KR", "DFR", "LEV")
            if (not isinstance(axes, list) or len(axes) != len(target) or len(key.split(":")) != len(target)
                    or any(len(axis["values"]) != 1 or axis["values"][0]["id"] != expected
                           for axis, expected in zip(axes, target))):
                raise ValueError
        periods = time[0]["values"]
        obs = entry["observations"]
        if (not isinstance(periods, list) or not periods or not isinstance(obs, dict)
                or len(obs) != len(periods)):
            raise ValueError
        rows, seen = [], set()
        for i, period in enumerate(periods):
            day = period["id"]
            cell = obs[str(i)]
            if (type(day) is not str or day in seen or not re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}", day)
                    or not _policy_date(day) or not isinstance(cell, list) or not cell
                    or type(cell[0]) not in (int, float)):
                raise ValueError
            seen.add(day)
            rows.append((day, _policy_rate(cell[0])))
        return rows
    except (AttributeError, IndexError, KeyError, TypeError, ValueError, OverflowError):
        raise ValueError("INVALID_POLICY_SERIES") from None


def _policy_ecb_error(step, exc):
    """Report only the operation and a bounded category, never response text."""
    from requests import exceptions as errors
    if isinstance(exc, errors.HTTPError):
        status = getattr(getattr(exc, "response", None), "status_code", None)
        reason = f"HTTP_{status}" if type(status) is int and 400 <= status <= 599 else "HTTP"
    elif isinstance(exc, errors.JSONDecodeError):
        reason = "CONTENT"
    elif isinstance(exc, errors.Timeout):
        reason = "TIMEOUT"
    elif isinstance(exc, errors.RequestException):
        reason = "TRANSPORT"
    elif type(exc) is ValueError and exc.args == ("RATE_CLOCK_UNCONFIRMED",):
        reason = "CLOCK"
    elif type(exc) is ValueError and exc.args == ("ECB_CURRENT_RATE_UNCONFIRMED",):
        reason = "CURRENT"
    elif isinstance(exc, (ValueError, KeyError, TypeError, IndexError)):
        reason = "CONTENT"
    else:
        reason = "FAILED"
    return f"ECB_{step}_{reason}"


def _policy_ecb_message(error):
    """Decode only codes created by the collector. No arbitrary cache strings."""
    import re
    if type(error) is not str or len(error) > 40:
        return None
    steps = {"API": "Einlagenzins-API", "TABLE": "Zinstabelle", "INDEX": "Beschlussübersicht",
             "YEAR": "Jahresübersicht", "DECISION": "Zinsbeschluss", "PENDING": "angekündigte Änderung"}
    causes = {"HTTP": "HTTP-Fehler", "TIMEOUT": "Zeitüberschreitung", "TRANSPORT": "Abruf fehlgeschlagen",
              "CONTENT": "Angaben nicht bestätigt", "CLOCK": "Prüfzeit ungültig",
              "CURRENT": "aktuell gültiger Satz ungeklärt", "FAILED": "Prüfung fehlgeschlagen"}
    prefix, _, detail = error.partition("_")
    step, _, cause = detail.partition("_")
    if prefix != "ECB" or step not in steps:
        return None
    label = causes.get(cause)
    if re.fullmatch(r"HTTP_[45][0-9]{2}", cause):
        label = f"HTTP {int(cause[-3:])}"
    return f"EZB · {steps[step]} · {label}" if label else None


def fetch_official_policy_rate_live(currency, fred_key=None):
    """Fetch two independent official documents. No inferred or default rates."""
    import re
    from urllib.parse import urljoin
    number = r"([+-]?\d+(?:\.\d+|[¼½¾]|[\s‐‑–-]+\d+/\d+)?)"
    evidence = []
    ecb_step = None
    try:
        if currency == "USD":
            url = "https://api.stlouisfed.org/fred/series/observations"
            if fred_key:
                data = _policy_request(currency, url, {"series_id": "DFEDTARL", "api_key": fred_key, "file_type": "json", "observation_start": "2000-01-01"}).json()
                rows = [(x["date"], x["value"]) for x in data.get("observations", [])]
            else:
                csv_url = "https://fred.stlouisfed.org/graph/graph.csv?id=DFEDTARL"
                frame = pd.read_csv(io.StringIO(_policy_request(currency, csv_url).text))
                rows = list(zip(frame.iloc[:, 0], frame["DFEDTARL"]))
            evidence.append(_policy_history_evidence(currency, "https://fred.stlouisfed.org/series/DFEDTARL", rows))
            index = "https://www.federalreserve.gov/monetarypolicy/fomccalendars.htm"
            decision, statement = _policy_latest_link(currency, index, _policy_html(currency, index), r"monetary(\d{8})a\.htm$")
            text = _policy_text(_policy_html(currency, statement))
            match = re.search(r"target range for the federal funds rate.{0,90}?" + number + r"\s+to\s+" + number + r"\s+(?:percent|per cent)", text, re.I)
            if not match:
                raise ValueError("FED_TARGET_RANGE_NOT_FOUND")
            lower, upper = _policy_rate(match[1]), _policy_rate(match[2])
            if not lower < upper <= lower + 1:
                raise ValueError("FED_TARGET_RANGE_INVALID")
            evidence.append(_policy_evidence(currency, statement, lower, upper_bound=upper, last_policy_decision_date=decision))

        elif currency == "EUR":
            ecb_step = "API"
            url = "https://data-api.ecb.europa.eu/service/data/FM/B.U2.EUR.4F.KR.DFR.LEV"
            from requests.exceptions import RequestException, HTTPError
            try:
                api_response = _policy_request(currency, url, {"startPeriod": "1999-01-01", "format": "jsondata"})
            except HTTPError:
                raise
            except RequestException:
                # A transport outage may use the two existing official documents.
                # Parse outside this handler: malformed/conflicting API data must fail.
                api_response = None
            if api_response is not None:
                payload = api_response.json()
                evidence.append(_policy_history_evidence(currency, url, _policy_deposit_rows(payload)))
            url2 = "https://www.ecb.europa.eu/stats/policy_and_exchange_rates/key_ecb_interest_rates/html/index.en.html"
            ecb_step = "TABLE"
            table_soup = _policy_html(currency, url2)
            secondary, _ = _policy_table_history(currency, url2, table_soup, ecb=True)
            # The decision index explicitly advertises its public year snippets.
            index = "https://www.ecb.europa.eu/press/govcdec/mopo/html/index.en.html"
            ecb_step = "INDEX"
            index_soup = _policy_html(currency, index)
            snippets = index_soup.select_one("[data-snippets]")
            if snippets:
                ecb_step = "YEAR"
                year_soup = _policy_html(currency, urljoin(index, snippets["data-snippets"].split(",")[0]))
            else:
                year_soup = index_soup
            decision, statement = _policy_latest_link(currency, index, year_soup, r"ecb\.mp(\d{6})~[^/]+\.en\.html$")
            ecb_step = "DECISION"
            text = _policy_text(_policy_html(currency, statement))
            value = _policy_match_rate(text, [r"deposit facility.{0,180}?(?:at|to|be)\s+" + number + r"\s*%"])
            if abs(value - secondary["rate"]) > 1e-8:
                ecb_step = "PENDING"
                pending = _policy_ecb_pending(text, decision, table_soup, secondary["rate"], api_response is not None)
                secondary.update(pending)
            secondary["last_policy_decision_date"] = decision
            secondary["decision_source"] = statement
            if api_response is None:
                evidence.append(secondary)
                evidence.append(_policy_evidence(currency, statement, value, last_policy_decision_date=decision))
            else:
                evidence.append(secondary)

        elif currency == "GBP":
            primary_url = "https://www.bankofengland.co.uk/boeapps/database/Bank-Rate.asp"
            primary, _ = _policy_table_history(currency, primary_url, _policy_html(currency, primary_url))
            evidence.append(primary)
            url = "https://www.bankofengland.co.uk/monetary-policy/the-interest-rate-bank-rate"
            soup = _policy_html(currency, url)
            rate = _policy_match_rate(_policy_text(soup), [r"Current Bank Rate\s*" + number + r"\s*%"])
            evidence.append(_policy_evidence(currency, url, rate, last_policy_decision_date=_policy_published_date(soup)))

        elif currency == "CAD":
            url = "https://www.bankofcanada.ca/valet/observations/V39079/json"
            data = _policy_request(currency, url, {"start_date": "2000-01-01"}).json()
            evidence.append(_policy_history_evidence(currency, url, [(x["d"], x.get("V39079", {}).get("v")) for x in data.get("observations", [])]))
            index = "https://www.bankofcanada.ca/core-functions/monetary-policy/key-interest-rate/"
            decision, url2 = _policy_latest_link(currency, index, _policy_html(currency, index), r"fad-press-release-(\d{4}-\d{2}-\d{2})/")
            text = _policy_text(_policy_html(currency, url2))
            rate = _policy_match_rate(text, [r"target for the overnight rate.{0,90}?(?:at|to)\s+" + number + r"\s*%"])
            evidence.append(_policy_evidence(currency, url2, rate, last_policy_decision_date=decision))

        elif currency == "CHF":
            # The monthly cube does not identify the exact effective day.
            url = "https://www.snb.ch/en/the-snb/mandates-goals/statistics/statistics-pub/current_interest_exchange_rates"
            text = _policy_text(_policy_html(currency, url))
            match = re.search(r"SNB policy rate\s+" + number + r"\s*%\s+valid from\s+(\d{2}\.\d{2}\.\d{4})", text, re.I)
            if not match:
                raise ValueError("SNB_DATED_POLICY_RATE_NOT_FOUND")
            evidence.append(_policy_evidence(currency, url, match[1], rate_effective_date=_policy_date(match[2])))
            index = "https://www.snb.ch/en/the-snb/mandates-goals/monetary-policy/decisions"
            decision, url2 = _policy_latest_link(currency, index, _policy_html(currency, index), r"/pre_(\d{8})(?:_\d+)?$")
            text = _policy_text(_policy_html(currency, url2))
            rate = _policy_match_rate(text, [r"SNB policy rate.{0,100}?(?:at|to)\s+" + number + r"\s*%"])
            evidence.append(_policy_evidence(currency, url2, rate, last_policy_decision_date=decision))

        elif currency in {"AUD", "NZD"}:
            url = "https://www.rba.gov.au/statistics/cash-rate/" if currency == "AUD" else "https://www.rbnz.govt.nz/monetary-policy/monetary-policy-decisions"
            soup = _policy_html(currency, url)
            primary, rows = _policy_table_history(currency, url, soup, rate_column=2 if currency == "AUD" else 1)
            evidence.append(primary)
            latest_date, row = rows[0]
            link = next((a for a in row.find_all("a", href=True) if a.get_text(" ", strip=True).lower() in {"statement", "media release"}), None)
            if link is None:
                raise ValueError("OFFICIAL_DECISION_NOT_FOUND")
            url2 = urljoin(url, link["href"])
            decision_soup = _policy_html(currency, url2)
            text = _policy_text(decision_soup)
            pattern = r"cash rate target.{0,100}?(?:at|to)\s+" if currency == "AUD" else r"(?:official cash rate(?:\s*\(OCR\))?|OCR).{0,100}?(?:at|to)\s+"
            rate = _policy_match_rate(text, [pattern + number + r"\s*(?:%|per cent|percent)"])
            decision = _policy_published_date(decision_soup)
            if not decision and currency == "NZD":
                # RBNZ's primary table explicitly lists the OCR announcement date.
                decision = latest_date
            if not decision and currency == "AUD" and "following day" in _policy_text(soup):
                # RBA explicitly defines table dates as effective on the day after the decision.
                decision = (pd.Timestamp(latest_date) - pd.Timedelta(days=1)).strftime("%Y-%m-%d")
            evidence.append(_policy_evidence(currency, url2, rate, last_policy_decision_date=decision))

        elif currency == "JPY":
            from datetime import datetime, timezone
            from zoneinfo import ZoneInfo
            url = "https://www.boj.or.jp/en/mopo/measures/term_cond/yoryo36.htm"
            terms_text = _policy_text(_policy_html(currency, url))
            rate = _policy_match_rate(terms_text, [r"4\. Interest Rate\s+The interest rate shall be\s+" + number + r"\s+percent"])
            primary = _policy_evidence(currency, url, rate)
            index, soup, decision, statement, indexes = _policy_boj_latest_decision()
            text = _policy_pdf_text(currency, statement)
            call_rate_pattern = r"uncollateralized\s+o\s*vernight\s+call\s+rate.{0,70}?around\s+" + number + r"\s+percent"
            latest_rate = _policy_match_rate(text, [call_rate_pattern])
            secondary = _policy_evidence(currency, statement, latest_rate, last_policy_decision_date=decision)
            effective_pattern = r"new guideline.{0,50}?effective from\s+([A-Za-z]+\s+\d{1,2},?\s+20\d{2})"
            pending = None
            latest_effective = re.search(effective_pattern, text, re.I)
            if latest_effective:
                effective = _policy_date(latest_effective[1])
                if not effective or effective < decision:
                    raise ValueError("BOJ_EFFECTIVE_DATE_INVALID")
                cutoff = datetime.fromisoformat(effective).replace(tzinfo=ZoneInfo("Asia/Tokyo")).astimezone(timezone.utc)
                if _policy_now() < cutoff:
                    if abs(latest_rate - rate) < 1e-8:
                        raise ValueError("BOJ_FUTURE_RATE_NOT_CURRENT")
                    pending = dict(announced_rate=latest_rate, announced_effective_date=effective,
                                   valid_until=cutoff.isoformat(), decision_source=statement,
                                   deadline_basis="BOJ date-only effective date; conservative start of Tokyo day")
            if abs(latest_rate - rate) > 1e-8 and pending is None:
                # The BOJ sometimes updates its current homepage before the
                # consolidated deposit-facility terms. Require that the latter
                # predates the decision and that the actual overnight guideline
                # on the homepage agrees with the decision. The change document
                # below must still prove the effective date has passed.
                terms_revision = _policy_boj_terms_revision(terms_text)
                if not terms_revision or terms_revision >= decision:
                    evidence.extend((primary, secondary))
                    raise ValueError("BOJ_CURRENT_RATE_CONFLICT")
                home = "https://www.boj.or.jp/en/"
                homepage_rate = _policy_boj_current_guideline(_policy_html(currency, home))
                if abs(homepage_rate - latest_rate) > 1e-8:
                    evidence.extend((_policy_evidence(currency, home, homepage_rate), secondary))
                    raise ValueError("BOJ_CURRENT_RATE_CONFLICT")
                old_terms_rate = rate
                rate = homepage_rate
                primary = _policy_evidence(currency, home, rate,
                                           superseded_terms_source=url,
                                           superseded_terms_rate=old_terms_rate,
                                           superseded_terms_revision_date=terms_revision)
            # Find the latest explicit rate-changing statement, not the latest hold.
            for change_url in _policy_boj_change_links(index, soup, decision, indexes):
                change_text = text if change_url == statement else _policy_pdf_text(currency, change_url)
                changed_rate = _policy_match_rate(change_text, [call_rate_pattern])
                effective_match = re.search(effective_pattern, change_text, re.I)
                if not effective_match:
                    raise ValueError("BOJ_CHANGE_EFFECTIVE_DATE_MISSING")
                change_effective = _policy_date(effective_match[1])
                change_cutoff = datetime.fromisoformat(change_effective).replace(tzinfo=ZoneInfo("Asia/Tokyo")).astimezone(timezone.utc)
                if _policy_now() < change_cutoff:
                    continue
                if abs(changed_rate - rate) > 1e-8:
                    evidence.extend((primary, _policy_evidence(currency, change_url, changed_rate)))
                    raise ValueError("BOJ_CURRENT_EPISODE_CONFLICT")
                primary["rate_effective_date"] = change_effective
                primary["effective_date_source"] = change_url
                if pending:
                    # Re-read the still-effective decision as the second current
                    # proof; the latest announcement is metadata, not today's rate.
                    secondary = _policy_evidence(currency, change_url, changed_rate,
                        last_policy_decision_date=decision, **pending)
                break
            if "rate_effective_date" not in primary:
                raise ValueError("BOJ_CURRENT_EPISODE_NOT_FOUND")
            evidence.append(primary)
            evidence.append(secondary)
        else:
            raise ValueError("UNSUPPORTED_CURRENCY")
        return {"evidence": evidence}
    except Exception as exc:
        # Never propagate URLs/request objects or secrets into logs/cache/UI.
        if type(exc) is ValueError and exc.args == ("POLICY_HISTORY_CONFLICT",):
            return {"evidence": evidence, "error": "POLICY_HISTORY_CONFLICT"}
        if ecb_step is not None:
            return {"evidence": evidence, "error": _policy_ecb_error(ecb_step, exc)}
        return {"evidence": evidence, "error": type(exc).__name__}


def _policy_timestamp(value):
    """Policy proofs use offset-aware ISO times. Never assume a local time zone."""
    stamp = live_data._strict_stamp(value)
    if stamp is None:
        raise ValueError("POLICY_TIMESTAMP_INVALID")
    return stamp


def _policy_proofs_valid(obj, check_age=True):
    try:
        instant = live_data._check_instant(_policy_now())
        if instant is None:
            return False
        currency, rate = obj["currency"], _policy_rate(obj["rate"])
        verified = _policy_timestamp(obj.get("verified_at"))
        if verified is None or pd.isna(verified):
            return False
        verified_age = (instant - verified).total_seconds()
        if verified_age < 0 or (check_age and verified_age > POLICY_VERIFICATION_MAX_AGE_DAYS * 86400):
            return False
        proofs = obj.get("verification_evidence", [])
        if (not isinstance(proofs, list) or len(proofs) != 2
                or any(not isinstance(p, dict) for p in proofs)
                or len({p.get("source_url") for p in proofs}) != 2):
            return False
        for proof in proofs:
            if (proof.get("currency") != currency or proof.get("instrument") != POLICY_RATE_DEFINITIONS[currency]["instrument"]
                    or not _policy_url_allowed(currency, proof.get("source_url", "")) or abs(_policy_rate(proof["rate"]) - rate) > 1e-8):
                return False
            if "valid_until" in proof:
                deadline = _policy_timestamp(proof["valid_until"])
                if pd.isna(deadline) or instant >= deadline:
                    return False
            checked = _policy_timestamp(proof["retrieved_at"])
            if pd.isna(checked):
                return False
            age = (instant - checked).total_seconds()
            if age < 0 or (check_age and age > POLICY_VERIFICATION_MAX_AGE_DAYS * 86400):
                return False
        effective = _policy_date(obj.get("rate_effective_date"))
        decision = _policy_date(obj.get("last_policy_decision_date"))
        today = instant.date().isoformat()
        if currency == "JPY":
            from zoneinfo import ZoneInfo
            today = instant.astimezone(ZoneInfo("Asia/Tokyo")).date().isoformat()
        return bool(effective and decision and effective == obj["rate_effective_date"]
                    and decision == obj["last_policy_decision_date"] and effective <= today and decision <= today)
    except (AttributeError, OSError, KeyError, TypeError, ValueError, OverflowError):
        return False


def policy_rate_is_usable(obj):
    if not isinstance(obj, dict):
        return False
    status = obj.get("verification_status", "")
    if status == "🔴 MANUAL OVERRIDE":
        # Only the explicitly activated session override may bypass source verification.
        try:
            _policy_rate(obj.get("rate"))
        except (TypeError, ValueError):
            return False
        return operator_is_authorized() and bool(st.session_state.get("emergency_manual_rates_override", False))
    return (obj.get("candidate_rate") is None
            and status in {"🟢 VERIFIED", "🟢 VERIFIED_UNCHANGED", "🟡 LAST VERIFIED"}
            and _policy_proofs_valid(obj))


def load_policy_rates_cache():
    try:
        with open(POLICY_RATES_CACHE_FILE, "r", encoding="utf-8") as f:
            cache = json.load(f)
            return cache if isinstance(cache, dict) else {}
    except (OSError, ValueError):
        return {}


def save_policy_rates_cache(cache_dict):
    if os.environ.get("FX_COLLECTOR") != "1":
        raise RuntimeError("POLICY_CACHE_COLLECTOR_ONLY")
    import tempfile
    directory = os.path.dirname(os.path.abspath(POLICY_RATES_CACHE_FILE))
    temporary = None
    try:
        with tempfile.NamedTemporaryFile("w", dir=directory, delete=False, encoding="utf-8") as f:
            temporary = f.name
            json.dump(cache_dict, f, indent=2, ensure_ascii=False, allow_nan=False)
            f.flush()
            os.fsync(f.fileno())
        os.replace(temporary, POLICY_RATES_CACHE_FILE)
    finally:
        if temporary and os.path.exists(temporary):
            os.unlink(temporary)


def _policy_empty(currency):
    definition = POLICY_RATE_DEFINITIONS[currency]
    return dict(currency=currency, rate=None, previous_rate=None, upper_bound=None,
                instrument=definition["instrument"], central_bank=definition["central_bank"],
                rate_effective_date=None, last_policy_decision_date=None, verified_at=None,
                primary_source=None, secondary_source=None, verification_evidence=[],
                verification_status="🔴 OFFICIAL SOURCE UNAVAILABLE")


def get_verified_policy_rate(currency):
    """Read-only canonical interface; legacy defaults cannot create verification."""
    if currency not in POLICY_RATE_DEFINITIONS:
        raise ValueError("UNSUPPORTED_CURRENCY")
    if operator_is_authorized() and st.session_state.get("emergency_manual_rates_override", False):
        value = st.session_state.get(f"manual_rate_{currency}")
        if value is not None:
            obj = _policy_empty(currency)
            obj.update(rate=_policy_rate(value), previous_rate=st.session_state.get(f"manual_rate_{currency}_prev"),
                       primary_source="MANUAL OVERRIDE", secondary_source="USER EMERGENCY INPUT",
                       verification_status="🔴 MANUAL OVERRIDE")
            return obj
    return _policy_from_cache(currency)


def _policy_from_cache(currency):
    """The official table and its CSV never read manual rate fields."""
    cached = load_policy_rates_cache().get(currency)
    obj = _policy_empty(currency)
    if isinstance(cached, dict):
        obj.update(cached)
    obj["currency"] = currency
    if not _policy_proofs_valid(obj, check_age=False):
        # Legacy labels/defaults are not evidence of a previous verification.
        obj = _policy_empty(currency)
    for field in ("rate", "previous_rate", "upper_bound"):
        try:
            obj[field] = _policy_rate(obj.get(field))
        except (TypeError, ValueError):
            obj[field] = None
    if obj.get("candidate_rate") is not None:
        obj["verification_status"] = "🔴 UNVERIFIED CHANGE"
    if not policy_rate_is_usable(obj) and obj.get("verification_status") != "🔴 UNVERIFIED CHANGE":
        obj["verification_status"] = "🔴 OFFICIAL SOURCE UNAVAILABLE"
    return obj


def _policy_live_display(obj):
    """Project live eligibility without changing the cached policy evidence."""
    display = dict(obj) if isinstance(obj, dict) else {}
    if display.get("verification_status") == "🔴 MANUAL OVERRIDE" and policy_rate_is_usable(display):
        return display
    display["last_verified_rate"] = None
    status = display.get("verification_status", "🔴 OFFICIAL SOURCE UNAVAILABLE")
    try:
        now = _policy_now()
        verified = pd.Timestamp(display.get("verified_at"))
        if pd.isna(verified) or verified.tzinfo is None or verified > now:
            raise ValueError("INVALID_POLICY_TIME")
        # Match the pinned CORE proof contract before presenting a rate as
        # verified, even in the history column of the official table.
        proof_time = live_data.timestamp(display.get("verification_timestamp") or display.get("verified_at"))
        if not live_data._policy_evidence_matches(display.get("currency"), display, proof_time, now):
            raise ValueError("INVALID_POLICY_EVIDENCE")
        display["last_verified_rate"] = display.get("rate")
        deadline = verified + timedelta(hours=1)
        for proof in display.get("verification_evidence", []):
            retrieved = pd.Timestamp(proof.get("retrieved_at"))
            if pd.isna(retrieved) or retrieved.tzinfo is None or retrieved > now:
                raise ValueError("INVALID_POLICY_TIME")
            if "valid_until" in proof:
                until = pd.Timestamp(proof["valid_until"])
                if pd.isna(until) or until.tzinfo is None:
                    raise ValueError("INVALID_POLICY_TIME")
                deadline = min(deadline, until)
        if now >= deadline:
            if status in {"🟢 VERIFIED", "🟢 VERIFIED_UNCHANGED", "🟡 LAST VERIFIED"}:
                status = "🔴 LIVE CHECK DUE"
        elif policy_rate_is_usable(display):
            return display
        elif status in {"🟢 VERIFIED", "🟢 VERIFIED_UNCHANGED", "🟡 LAST VERIFIED"}:
            status = "🔴 OFFICIAL SOURCE UNAVAILABLE"
    except (TypeError, ValueError, OverflowError, AttributeError):
        status = "🔴 OFFICIAL SOURCE UNAVAILABLE"
    display.update(rate=None, previous_rate=None, verification_status=status)
    return display


def _policy_official_display(currency, cached, reason=""):
    """Project an official rate separately from the combined monetary score."""
    if (not isinstance(cached, dict) or cached.get("currency") != currency
            or cached.get("verification_status") == "🔴 MANUAL OVERRIDE"):
        cached = _policy_empty(currency)
    display = _policy_live_display(cached)
    status = display.get("verification_status")
    if display.get("rate") is not None:
        label = ("Letzte Bestätigung noch gültig. Neue Prüfung fehlgeschlagen."
                 if status == "🟡 LAST VERIFIED" else "Leitzins amtlich bestätigt.")
    elif status == "🔴 LIVE CHECK DUE":
        label = "Leitzinsprüfung fällig. Die letzte Bestätigung ist abgelaufen."
    elif status == "🔴 UNVERIFIED CHANGE":
        label = "Mögliche Zinsänderung noch nicht bestätigt."
    elif currency == "NZD":
        label = ("OCR unbestätigt. Freigabe für den automatischen RBNZ-Abruf fehlt."
                 if reason and reason == getattr(live_data, "_RBNZ_HOLD", None)
                 else "OCR unbestätigt. Der automatische RBNZ-Abruf erfordert eine Freigabe.")
    else:
        label = "Aktuelle amtliche Leitzinsbelege fehlen oder sind widersprüchlich."
    if currency == "EUR" and status in ("🟡 LAST VERIFIED", "🔴 LIVE CHECK DUE", "🔴 OFFICIAL SOURCE UNAVAILABLE"):
        message = _policy_ecb_message(cached.get("last_attempt_error"))
        if message:
            attempted = live_data._strict_stamp(cached.get("last_attempt_at"))
            verified = live_data._strict_stamp(cached.get("verified_at"))
            now = live_data._check_instant(_policy_now())
            if (attempted and now and attempted <= now
                    and (cached.get("verified_at") is None or (verified and verified <= attempted))):
                label += " " + message + "."
    display["live_status"] = label
    return display


def get_all_verified_policy_rates():
    return {currency: _policy_from_cache(currency) for currency in POLICY_RATE_DEFINITIONS}


def _policy_fetch_window(currency, fred_key, start):
    """A fresh confirmation must be supported by this attempt's two receipts."""
    result = fetch_official_policy_rate_live(currency, fred_key)
    if not isinstance(result, dict):
        return {"error": "INCOMPLETE_OFFICIAL_VERIFICATION", "evidence": []}
    proofs = result.get("evidence", [])
    if not isinstance(proofs, list) or not all(isinstance(p, dict) for p in proofs):
        return {"error": "INCOMPLETE_OFFICIAL_VERIFICATION", "evidence": []}
    if result.get("error") or len(proofs) != 2:
        return result
    try:
        finish = live_data._check_instant(_policy_now())
        first, second = (_policy_timestamp(p["retrieved_at"]) for p in proofs)
        # When a BOJ statement supersedes the terms page, the homepage
        # replacing the first proof was actually read after the statement.
        if (currency == "JPY" and proofs[0].get("source_url") == "https://www.boj.or.jp/en/"
                and proofs[0].get("superseded_terms_source") ==
                "https://www.boj.or.jp/en/mopo/measures/term_cond/yoryo36.htm"):
            first, second = second, first
        if finish is not None and start <= first <= second <= finish < start + timedelta(hours=1):
            return result
    except (AttributeError, KeyError, OSError, TypeError, ValueError, OverflowError):
        pass
    return {"error": "POLICY_CLOCK_UNCONFIRMED", "evidence": proofs}


def refresh_all_verified_policy_rates(fred_key=None):
    """Only two agreeing, dated official proofs may activate a candidate rate."""
    if os.environ.get("FX_COLLECTOR") != "1":
        return get_all_verified_policy_rates()
    import fcntl
    lock_path = POLICY_RATES_CACHE_FILE + ".lock"
    with open(lock_path, "a", encoding="utf-8") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        cache = load_policy_rates_cache()
        for currency in POLICY_RATE_DEFINITIONS:
            existing = cache.get(currency)
            old = dict(existing) if isinstance(existing, dict) else _policy_empty(currency)
            if not _policy_proofs_valid(old, check_age=False):
                old = _policy_empty(currency)
            try:
                checked = live_data._check_instant(_policy_now())
            except (OSError, OverflowError, TypeError, ValueError):
                checked = None
            if checked is None:
                # A failed clock cannot support a new confirmation or a request.
                continue
            now = checked.isoformat()
            # Refresh before the next collector interval reaches the CORE proof deadline.
            try:
                verified = pd.Timestamp(old.get("verified_at"))
                recent = (not pd.isna(verified) and verified.tzinfo is not None and
                          0 <= (checked - verified).total_seconds() < 1800)
                for proof in old.get("verification_evidence", []):
                    retrieved = pd.Timestamp(proof.get("retrieved_at"))
                    if pd.isna(retrieved) or retrieved.tzinfo is None or retrieved > checked:
                        recent = False
                    if "valid_until" in proof:
                        deadline = pd.Timestamp(proof["valid_until"])
                        if (pd.isna(deadline) or deadline.tzinfo is None or
                                deadline <= checked + timedelta(minutes=30)):
                            recent = False
            except (TypeError, ValueError, OverflowError):
                recent = False
            if recent and policy_rate_is_usable(old):
                continue
            result = _policy_fetch_window(currency, fred_key, checked)
            proofs = result.get("evidence", []) if isinstance(result, dict) else []
            candidate = _policy_empty(currency)
            if len(proofs) == 2 and not result.get("error"):
                first, second = proofs
                candidate.update(rate=first.get("rate"), previous_rate=first.get("previous_rate"),
                    upper_bound=second.get("upper_bound"), rate_effective_date=first.get("rate_effective_date"),
                    last_policy_decision_date=second.get("last_policy_decision_date"), verified_at=now,
                    primary_source=first.get("source_url"), secondary_source=second.get("source_url"),
                    verification_evidence=proofs, verification_status="🟢 VERIFIED")
                if _policy_proofs_valid(old, check_age=False) and old.get("rate") == candidate.get("rate"):
                    # A hold preserves the validated episode and preceding different rate.
                    candidate["rate_effective_date"] = old["rate_effective_date"]
                    candidate["previous_rate"] = old.get("previous_rate")
                if _policy_proofs_valid(candidate):
                    unchanged = old.get("rate") == candidate["rate"] and _policy_proofs_valid(old, check_age=False)
                    candidate["verification_status"] = "🟢 VERIFIED_UNCHANGED" if unchanged else "🟢 VERIFIED"
                    if not unchanged and _policy_proofs_valid(old, check_age=False):
                        candidate["previous_rate"] = old["rate"]
                    candidate["last_attempt_at"] = now
                    cache[currency] = candidate
                    continue
            changed = any(p.get("rate") != old.get("rate") for p in proofs)
            conflicting = len(proofs) == 2 and proofs[0].get("rate") != proofs[1].get("rate")
            old["last_attempt_at"] = now
            old["last_attempt_error"] = (result or {}).get("error", "INCOMPLETE_OFFICIAL_VERIFICATION")
            # Once a change is disputed, only a fully verified candidate
            # above can clear it. A timeout or one agreeing source cannot.
            if (changed or conflicting or old["last_attempt_error"] == "POLICY_HISTORY_CONFLICT"
                    or old.get("verification_status") == "🔴 UNVERIFIED CHANGE"
                    or old.get("candidate_rate") is not None):
                old["verification_status"] = "🔴 UNVERIFIED CHANGE"
                if changed:
                    old["candidate_rate"] = next(p.get("rate") for p in proofs if p.get("rate") != old.get("rate"))
            else:
                old["verification_status"] = "🟡 LAST VERIFIED" if _policy_proofs_valid(old) else "🔴 OFFICIAL SOURCE UNAVAILABLE"
            # Preserve verified_at, original evidence and last accepted rate on failure.
            cache[currency] = old
        save_policy_rates_cache(cache)
        return cache


# ----------------- Dashboard appearance -----------------
from dashboard_ui import CSS as DASHBOARD_CSS, render_header, render_table, render_chart, plain_text, format_policy_rate
st.markdown(DASHBOARD_CSS, unsafe_allow_html=True)

# ----------------- Load API Keys from Env & Secrets -----------------
def load_api_key(name, alt_names=None):
    """
    Central, secure resolver for API keys across Streamlit Cloud (st.secrets),
    local development (.env / os.environ), and GitHub Actions CI (env variables).
    Never prints, logs, or leaks secrets into exception messages or tracebacks.
    """
    from provider_transport import credential_key_blocked
    candidates = [name]
    if alt_names:
        candidates.extend(alt_names)
    # Block the provider, not merely one spelling of its secret name. This
    # covers direct UI requests that do not use the collector transport.
    if any(credential_key_blocked(candidate) for candidate in candidates):
        return None
    if os.environ.get("FX_FALLBACK_MODE") == "1":
        from run_data_collection import LIVE_FALLBACK_KEYS
        return next((os.environ[key].strip() for key in candidates
                     if key in LIVE_FALLBACK_KEYS and os.environ.get(key, "").strip()), None)
        
    for key_name in candidates:
        val = os.getenv(key_name)
        if val and isinstance(val, str) and val.strip():
            return val.strip()
        try:
            if hasattr(st, "secrets"):
                val = st.secrets.get(key_name) or st.secrets.get(key_name.lower())
                if val and isinstance(val, str) and val.strip():
                    return val.strip()
        except Exception:
            pass
    return None

def fcs_credential_status():
    from provider_transport import credential_key_blocked
    if credential_key_blocked("FCS_API_KEY"):
        return "Gesperrt: Schlüsselrotation noch nicht bestätigt"
    return ("Schlüssel vorhanden (Verbindung ungeprüft)" if FCS_KEY
            else "Nicht konfiguriert")

def operator_is_authorized():
    from operator_access import authorized
    return authorized(st.session_state, load_api_key("DASHBOARD_OPERATOR_PASSWORD"))


def submit_operator_login():
    from operator_access import submit
    submit(st.session_state, load_api_key("DASHBOARD_OPERATOR_PASSWORD"))


def logout_operator():
    from operator_access import logout
    logout(st.session_state)


def clear_operator_cache():
    if operator_is_authorized():
        st.cache_data.clear()


def get_estat_app_id():
    """
    Central resolver for Japan e-Stat Application ID (ESTAT_APP_ID).
    Returns the sanitized secret string if configured, otherwise None.
    """
    return load_api_key("ESTAT_APP_ID")

FRED_KEY = load_api_key("FRED_API_KEY")
FCS_KEY = load_api_key("FCS_API_KEY")
ESTAT_APP_ID = get_estat_app_id()
# Keep the historical bond ledger separate from the disabled provider.
EODHD_KEY = None


# ----------------- Constants & Configuration -----------------
CURRENCIES = {
    "USD": {"name": "US Dollar", "flag": "🇺🇸", "country": "United States", "wb_code": "USA"},
    "EUR": {"name": "Euro", "flag": "🇪🇺", "country": "Euro area", "wb_code": "EMU"},
    "GBP": {"name": "British Pound", "flag": "🇬🇧", "country": "United Kingdom", "wb_code": "GBR"},
    "CHF": {"name": "Swiss Franc", "flag": "🇨🇭", "country": "Switzerland", "wb_code": "CHE"},
    "CAD": {"name": "Canadian Dollar", "flag": "🇨🇦", "country": "Canada", "wb_code": "CAN"},
    "AUD": {"name": "Australian Dollar", "flag": "🇦🇺", "country": "Australia", "wb_code": "AUS"},
    "NZD": {"name": "New Zealand Dollar", "flag": "🇳🇿", "country": "New Zealand", "wb_code": "NZL"},
    "JPY": {"name": "Japanese Yen", "flag": "🇯🇵", "country": "Japan", "wb_code": "JPN"}
}

# ----------------- 1. LIVE DATA FETCHING FUNCTIONS -----------------
def fetch_fred_live(series_id, key, units=None):
    url = f"https://api.stlouisfed.org/fred/series/observations?series_id={series_id}&api_key={key}&file_type=json&observation_start=2015-01-01"
    if units:
        url += f"&units={units}"
    r = requests.get(url, timeout=8)
    r.raise_for_status()
    obs = r.json().get("observations", [])
    parsed = []
    for o in obs:
        if o["value"] != ".":
            parsed.append({"date": o["date"], "value": float(o["value"])})
    df = pd.DataFrame(parsed)
    df["date"] = pd.to_datetime(df["date"])
    return df.sort_values("date").reset_index(drop=True)



def fetch_finnhub_live(pair, key):
    symbol = f"OANDA:{pair.replace('/', '_')}"
    url = f"https://finnhub.io/api/v1/stock/recommendation?symbol={symbol}&token={key}"
    r = requests.get(url, timeout=8)
    r.raise_for_status()
    res = r.json()
    if not isinstance(res, list) or len(res) == 0:
        raise ValueError(f"No Finnhub recommendations for symbol {symbol}")
    
    latest = res[0]
    buy = int(latest.get("buy") or 0)
    hold = int(latest.get("hold") or 0)
    sell = int(latest.get("sell") or 0)
    strong_buy = int(latest.get("strongBuy") or 0)
    strong_sell = int(latest.get("strongSell") or 0)
    
    target_mean = 1.0
    target_high = 1.0
    target_low = 1.0
    try:
        url_target = f"https://finnhub.io/api/v1/stock/price-target?symbol={symbol}&token={key}"
        rt = requests.get(url_target, timeout=5)
        if rt.status_code == 200:
            target_data = rt.json()
            target_mean = float(target_data.get("targetMean") or 1.0)
            target_high = float(target_data.get("targetHigh") or 1.0)
            target_low = float(target_data.get("targetLow") or 1.0)
    except Exception:
        pass
        
    history = []
    for item in res[:5]:
        history.append({
            "date": item.get("period") or "",
            "firm": "Finnhub Consensus",
            "rating": f"Buy: {item.get('buy')}, Hold: {item.get('hold')}, Sell: {item.get('sell')}",
            "target": target_mean
        })
        
    return {
        "buy": buy + strong_buy,
        "hold": hold,
        "sell": sell + strong_sell,
        "strongBuy": strong_buy,
        "buy_only": buy,
        "strongSell": strong_sell,
        "sell_only": sell,
        "target_high": target_high,
        "target_low": target_low,
        "target_mean": target_mean,
        "history": history
    }


def fetch_fcs_history_live(pair, key):
    """Read FCS v4 daily candles; reject another pair, interval or invalid OHLC."""
    symbol = pair.replace("/", "").upper()
    if len(symbol) != 6 or not symbol.isalpha() or not key:
        raise ValueError("FCS_INVALID_REQUEST")
    response = requests.get("https://api-v4.fcsapi.com/forex/history",
                            params={"symbol": symbol, "period": "1D", "access_key": key}, timeout=8)
    if response.status_code != 200:
        raise ValueError(f"FCS_HTTP_{response.status_code}")
    payload = response.json()
    if payload.get("status") is not True:
        raise ValueError("FCS_HISTORY_UNAVAILABLE")
    info = payload.get("info", {})
    identifiers = [info.get("symbol"), info.get("profile", {}).get("symbol"), info.get("ticker")]
    identifiers = [str(value).rsplit(":", 1)[-1].replace("/", "").upper() for value in identifiers if value]
    if not identifiers or any(value != symbol for value in identifiers) or str(info.get("period", "")).upper() != "1D":
        raise ValueError("FCS_SERIES_MISMATCH")
    candles = payload.get("response", {})
    if isinstance(candles, dict):
        candles = list(candles.values())
    if not isinstance(candles, list):
        raise ValueError("FCS_INVALID_CANDLES")
    parsed = []
    now = pd.Timestamp.now(tz="UTC").tz_localize(None)
    for candle in candles:
        if not isinstance(candle, dict):
            continue
        values = {name: finite_number(candle.get(field))
                  for name, field in (("open", "o"), ("high", "h"), ("low", "l"), ("close", "c"))}
        if any(value is None or value <= 0 for value in values.values()):
            continue
        if values["low"] > min(values["open"], values["close"]) or values["high"] < max(values["open"], values["close"]):
            continue
        timestamp = finite_number(candle.get("t"))
        if timestamp is not None:
            date = pd.to_datetime(timestamp, unit="s", utc=True, errors="coerce").tz_localize(None)
        else:
            raw_date = candle.get("date") or candle.get("tm")
            if not isinstance(raw_date, str) or not raw_date.strip():
                continue
            date = pd.to_datetime(raw_date, utc=True, errors="coerce").tz_localize(None)
        if pd.notna(date) and date <= now:
            parsed.append({"date": date, **values})
    if not parsed:
        raise ValueError("FCS_NO_VALID_CANDLES")
    frame = pd.DataFrame(parsed).sort_values("date").drop_duplicates().reset_index(drop=True)
    if frame["date"].dt.normalize().duplicated().any():
        raise ValueError("FCS_CONFLICTING_DAILY_CANDLES")
    return frame


def fetch_stockdata_live(pair, key):
    if not key:
        raise ValueError("API-Key nicht konfiguriert")
        
    symbol_raw = pair.replace("/", "")
    base_curr, quote_curr = pair.split("/") if "/" in pair else (pair[:3], pair[3:])
    
    urls_to_try = [
        f"https://api.stockdata.org/v1/news/all?language=en&symbols={symbol_raw}&api_token={key}",
        f"https://api.stockdata.org/v1/news/all?language=en&search={base_curr}%20{quote_curr}&api_token={key}",
        f"https://api.stockdata.org/v1/news/all?language=en&search={pair}&api_token={key}"
    ]
    
    last_error = None
    articles = []
    
    for url in urls_to_try:
        try:
            r = requests.get(url, timeout=8)
            if r.status_code == 401 or r.status_code == 403:
                raise ValueError("API-Key ungültig")
            elif r.status_code == 429:
                raise ValueError("API Rate Limit erreicht")
            elif r.status_code >= 500:
                raise ValueError("API momentan nicht erreichbar")
            r.raise_for_status()
            
            res = r.json()
            if "error" in res:
                err_msg = str(res["error"].get("message", res["error"]))
                if "invalid" in err_msg.lower() or "token" in err_msg.lower():
                    raise ValueError("API-Key ungültig")
                elif "rate" in err_msg.lower() or "limit" in err_msg.lower():
                    raise ValueError("API Rate Limit erreicht")
                else:
                    raise ValueError(f"API Fehler: {err_msg}")
                    
            articles = res.get("data", [])
            if articles:
                break
        except requests.exceptions.RequestException as req_err:
            if hasattr(req_err, 'response') and req_err.response is not None:
                st_code = req_err.response.status_code
                if st_code == 401 or st_code == 403:
                    raise ValueError("API-Key ungültig")
                elif st_code == 429:
                    raise ValueError("API Rate Limit erreicht")
                elif st_code >= 500:
                    raise ValueError("API momentan nicht erreichbar")
            last_error = req_err

    if not articles:
        if last_error:
            raise last_error
        raise ValueError("Keine aktuellen Nachrichten für dieses Paar gefunden")
        
    scores = []
    symbol_raw = pair.replace("/", "").upper()
    for art in articles:
        found_entity = False
        entities = art.get("entities", [])
        for ent in entities:
            ent_sym = str(ent.get("symbol", "")).upper()
            if ent_sym == symbol_raw:
                s_val = ent.get("sentiment_score")
                if s_val is not None:
                    scores.append(float(s_val))
                    found_entity = True
                    break
        if not found_entity:
            if "sentiment_score" in art and art["sentiment_score"] is not None:
                scores.append(float(art["sentiment_score"]))
                
    if not scores:
        raise ValueError("Keine Sentiment-Bewertung in Nachrichten vorhanden")
        
    avg_score = float(sum(scores) / len(scores))
    scaled_sentiment = avg_score * 10.0
    return float(np.clip(scaled_sentiment, -10.0, 10.0))

def fetch_worldbank_live(country_code, indicator):
    # Auto-translate ZG to ZS for unemployment to get live data from World Bank
    if indicator == "SL.UEM.TOTL.ZG":
        indicator = "SL.UEM.TOTL.ZS"
    url = f"https://api.worldbank.org/v2/country/{country_code}/indicator/{indicator}?format=json&date=2015:2026"
    r = requests.get(url, timeout=8)
    r.raise_for_status()
    res = r.json()
    if len(res) < 2 or not isinstance(res[1], list):
        raise ValueError("World Bank data format invalid")
    parsed = []
    for item in res[1]:
        val = item.get("value")
        date_str = item.get("date")
        if val is not None:
            parsed.append({"date": f"{date_str}-12-31", "value": float(val)})
    df = pd.DataFrame(parsed)
    df["date"] = pd.to_datetime(df["date"])
    return df.sort_values("date").reset_index(drop=True)


EODHD_EVENTS_CACHE_FILE = ".eodhd_events_cache.json"

def load_eodhd_events_cache():
    if os.path.exists(EODHD_EVENTS_CACHE_FILE):
        try:
            with open(EODHD_EVENTS_CACHE_FILE, "r", encoding="utf-8") as f:
                return json.load(f)
        except Exception:
            return []
    return []

def save_eodhd_events_cache(events_list):
    sanitized = []
    for ev in events_list:
        if isinstance(ev, dict):
            sanitized.append({
                "date": str(ev.get("date", "")),
                "country": str(ev.get("country", "")),
                "name": str(ev.get("name", "")),
                "actual": ev.get("actual"),
                "previous": ev.get("previous"),
                "estimate": ev.get("estimate"),
                "change_percentage": ev.get("change_percentage")
            })
    _atomic_eodhd_json(EODHD_EVENTS_CACHE_FILE, sanitized)


def get_eodhd_batched_economic_events(api_key, start_date=None, end_date=None):
    """Dashboard reads never spend EODHD quota; only the collector refreshes."""
    return load_eodhd_events_cache()


def get_eodhd_pmi_fallback(country_code, indicator_keyword, api_key):
    """Keep legacy callers on the same hold as the paired PMI reader.

    The event cache has no verified survey identity, reference month or
    release stage. A calendar match cannot supply a final PMI component.
    """
    return None


def get_eodhd_pmi_historical(country_code, indicator_keyword, target_date, api_key):
    """No historical PMI vintage can be reconstructed from event dates.

    Even a same-day event with a timestamp does not prove when its value
    was first available, or that later revisions have been excluded.
    """
    return None


def get_all_pmi_data_historical(fred_key, eodhd_key, target_date):
    """No licensed point-in-time pair of original PMI releases is available."""
    return {}


def get_all_pmi_data(fred_key, eodhd_key, target_date=None):
    """Apply the PMI hold to every date, including the previous two days.

    A current country list cannot reconstruct an earlier release. Unverified
    event caches and series aliases cannot establish either original survey.
    Stored observations are independently validated by the history reader.
    """
    return {}


@st.cache_data(ttl=604800) # 1 week
def get_imf_data(indicator):
    url = f"https://www.imf.org/external/datamapper/api/v1/{indicator}"
    try:
        response = requests.get(url, timeout=15)
        if response.status_code == 200:
            return response.json()
    except Exception:
        pass
    return None

def get_latest_imf_value(curr, indicator):
    mapping = {
        "USD": ["USA"],
        "EUR": ["EUR", "EMU", "U2", "DEU"],
        "GBP": ["GBR"],
        "CHF": ["CHE"],
        "CAD": ["CAN"],
        "AUD": ["AUS"],
        "NZD": ["NZL"],
        "JPY": ["JPN"]
    }
    candidates = mapping.get(curr, [curr])
    data = get_imf_data(indicator)
    if not data:
        return None
    try:
        indicator_data = data.get("values", {}).get(indicator, {})
        for code in candidates:
            values_dict = indicator_data.get(code, {})
            if values_dict:
                years = [int(yr) for yr in values_dict.keys() if yr.isdigit()]
                if years:
                    latest_year = str(max(years))
                    val = values_dict[latest_year]
                    if val is not None:
                        return val
    except Exception:
        pass
    return None

def format_imf_indicator(base, quote, indicator):
    base_val = get_latest_imf_value(base, indicator)
    quote_val = get_latest_imf_value(quote, indicator)
    base_str = f"{base_val:.1f}%" if base_val is not None else "N/A"
    quote_str = f"{quote_val:.1f}%" if quote_val is not None else "N/A"
    return f"{base_str} / {quote_str}"



def get_latest_worldbank_trade_balance(country_code):
    try:
        df, _, _ = get_worldbank_data(country_code, "NE.RSB.GNFS.ZS")
        if df is not None and not df.empty:
            return df.iloc[-1]["value"]
    except Exception:
        pass
    return None

@st.cache_data(ttl=86400) # 1 day
def get_oecd_cli_data():
    url = "https://sdmx.oecd.org/public/rest/data/OECD.SDD.STES,DSD_STES@DF_CLI/?format=csv"
    try:
        response = requests.get(url, timeout=20)
        if response.status_code == 200:
            df = pd.read_csv(io.StringIO(response.text))
            return df
    except Exception:
        pass
    return None

def get_latest_oecd_cli(curr):
    mapping = {
        "USD": "USA",
        "EUR": "EA20",
        "GBP": "GBR",
        "CHF": "CHE",
        "CAD": "CAN",
        "AUD": "AUS",
        "NZD": "NZL",
        "JPY": "JPN"
    }
    country_code = mapping.get(curr)
    if not country_code:
        return None
        
    df = get_oecd_cli_data()
    if df is None or df.empty:
        return None
        
    try:
        df_m = df[(df["FREQ"] == "M") & (df["REF_AREA"] == country_code)]
        if df_m.empty and curr == "EUR":
            df_m = df[(df["FREQ"] == "M") & (df["REF_AREA"] == "EA19")]
            
        if df_m.empty:
            return None
            
        # Try indicators in order of preference: LI (CLI), BCICP (BCI proxy), CCICP (CCI proxy)
        for indicator in ["LI", "BCICP", "CCICP"]:
            df_ind = df_m[df_m["MEASURE"] == indicator]
            if not df_ind.empty:
                latest = df_ind.sort_values("TIME_PERIOD").iloc[-1]
                val = float(latest["OBS_VALUE"])
                if not pd.isna(val):
                    return val, latest["TIME_PERIOD"]
    except Exception:
        pass
    return None


# ----------------- 2. CACHED API LOADERS (Zero-Overlap & TTLs) -----------------
def is_data_valid(val, is_live):
    if val is None:
        return False
    if isinstance(val, pd.DataFrame) and val.empty:
        return False
    if not is_live:
        return False
    return True

# ----------------- 2. CACHED API LOADERS (Zero-Overlap & TTLs) -----------------
@st.cache_data(ttl=86400, show_spinner=False)
def get_ons_cpi_data(*, propagate_transport=False):
    """
    Fetches the Consumer Price Index (CPI) 12-month rate (series D7G7) from the ONS timeseries API.
    Returns: (df, last_update_time, is_live)
             df has columns: 'date' (pd.Timestamp), 'value' (float) and 'release_date' (pd.Timestamp)
    """
    try:
        url = "https://www.ons.gov.uk/economy/inflationandpriceindices/timeseries/d7g7/mm23/data"
        res = requests.get(url, timeout=15)
        if res.status_code != 200:
            if res.status_code >= 400:
                res.raise_for_status()
            raise ValueError(f"ONS HTTP Error {res.status_code}")
        
        data = res.json()
        from official_ons import validate_ons_cpi, ons_live_release_metadata
        months = validate_ons_cpi(data)
            
        records = []
        for m in months:
            # Parse observation date (e.g. '2026 JUL')
            try:
                obs_dt = pd.to_datetime(m["date"])
            except Exception:
                continue
                
            # Parse value
            try:
                val = float(m["value"])
            except ValueError:
                continue
                
            # Parse update/release date (e.g. '2026-08-18T23:00:00.000Z')
            release_dt = None
            is_pit_ltd = False
            if "updateDate" in m and m["updateDate"]:
                try:
                    raw_dt = pd.to_datetime(m["updateDate"]).tz_localize(None)
                    # 2015-10-12 is the global migration date
                    if raw_dt.strftime("%Y-%m-%d") == "2015-10-12":
                        release_dt = obs_dt + pd.offsets.MonthEnd(0) + pd.Timedelta(days=25)
                        is_pit_ltd = True
                    else:
                        release_dt = raw_dt
                except Exception:
                    pass
            
            # Fallback if release_date is missing
            if release_dt is None:
                release_dt = obs_dt + pd.offsets.MonthEnd(0) + pd.Timedelta(days=25)
                is_pit_ltd = True
                
            records.append({
                "date": obs_dt,
                "value": val,
                "release_date": release_dt,
                "is_pit_limited": is_pit_ltd
            })
            
        if not records:
            raise ValueError("No valid records parsed from ONS data")
            
        df = pd.DataFrame(records).sort_values("date").reset_index(drop=True)
        # Separate current release metadata from the historical row dates.
        # updateDate remains unchanged and is never used as publication proof.
        df.attrs["ons_live_release"] = ons_live_release_metadata("Inflation", {
            "date": df.iloc[-1]["date"].strftime("%Y-%m-%d"),
            "release_date_known": pd.Timestamp(data["description"]["releaseDate"]).tz_convert("Europe/London").date().isoformat(),
            "source": "ONS", "series_id": "D7G7", "source_url": url,
        })
        return df, datetime.now(), True
    except Exception as error:
        if propagate_transport and live_data.temporary_source_outage(error):
            raise
        return None, datetime.now(), False

@st.cache_data(ttl=86400, show_spinner=False)
def get_statcan_cpi_data(*, propagate_transport=False, latest_periods=300):
    """
    Fetches CPI index levels (series v41690973) from Statistics Canada WDS API.
    Returns: (df, last_update_time, is_live)
             df has columns: 'date' (pd.Timestamp), 'value' (float),
             'release_date' (pd.Timestamp) and 'is_pit_limited' (bool)
    """
    if type(latest_periods) is not int or latest_periods not in (13, 300):
        raise ValueError("STATCAN_CPI_WINDOW_INVALID")
    try:
        url = "https://www150.statcan.gc.ca/t1/wds/rest/getDataFromVectorsAndLatestNPeriods"
        res = requests.post(url, json=[{"vectorId": 41690973, "latestN": latest_periods}],
                            timeout=15, allow_redirects=False)
        # StatCan WDS documents 409 while a table is locked for updates.
        # Only the initial live vector call qualifies. A failed metadata
        # check after receiving observations must still revoke the score.
        if (propagate_transport and latest_periods == 13 and type(res.status_code) is int
                and res.status_code == 409 and res.url in (url, "https://www150.statcan.gc.ca")
                and not res.history):
            raise live_data.StatCanCpiTableLocked()
        if res.status_code != 200:
            if res.status_code >= 400:
                res.raise_for_status()
            raise ValueError(f"StatCan HTTP Error {res.status_code}")
        
        from official_macro import _statcan_response_json, validate_statcan_cpi, STATCAN_BASE
        data = _statcan_response_json(res, requests)
        metadata = []
        for method, body in (("getSeriesInfoFromVector", [{"vectorId": 41690973}]),
                             ("getCubeMetadata", [{"productId": 18100004}])):
            response = requests.post(STATCAN_BASE + method, json=body, timeout=15, allow_redirects=False)
            response.raise_for_status()
            metadata.append(_statcan_response_json(response, requests))
        vector_data = validate_statcan_cpi(metadata[0], data, metadata[1],
                                           require_current=(latest_periods == 13))
            
        records = []
        for dp in vector_data:
            try:
                obs_dt = pd.to_datetime(dp["refPer"])
                val = float(dp["value"])
                # StatCan releaseTime is e.g. '2026-08-17T08:30'
                release_dt = pd.to_datetime(dp["releaseTime"])
                if release_dt.tzinfo is None:
                    release_dt = release_dt.tz_localize("America/Toronto", ambiguous="raise", nonexistent="raise")
                release_dt = release_dt.tz_convert("UTC").tz_localize(None)
            except Exception:
                continue
                
            records.append({
                "date": obs_dt,
                "value": val,
                "release_date": release_dt,
                "is_pit_limited": False,
                "provider_status": dp["provider_status"],
                "is_estimate": dp["is_estimate"],
                "next_due_at": dp.get("next_due_at"),
                "next_due_precision": dp.get("next_due_precision"),
                "needs_hourly_check": dp.get("needs_hourly_check")
            })
            
        if not records:
            raise ValueError("No valid records parsed from StatCan data")
            
        df = pd.DataFrame(records).sort_values("date").reset_index(drop=True)
        return df, datetime.now(), True
    except Exception as error:
        if propagate_transport and live_data.temporary_source_outage(error):
            raise
        return None, datetime.now(), False


@st.cache_data(ttl=86400, show_spinner=False)
def get_abs_cpi_data():
    """
    Fetches Monthly Headline CPI YoY (3.10001.10.50.M) from the Australian Bureau of Statistics SDMX API.
    Returns: (df, last_update_time, is_live)
             df has columns: 'date' (pd.Timestamp), 'value' (float),
             'release_date' (pd.Timestamp) and 'is_pit_limited' (bool)
    """
    try:
        url = "https://data.api.abs.gov.au/rest/data/CPI/3.10001.10.50.M?lastNObservations=100"
        res = requests.get(url, headers={"Accept": "application/json"}, timeout=15)
        if res.status_code != 200:
            raise ValueError(f"ABS HTTP Error {res.status_code}")
            
        data = res.json()
        datasets = data.get("dataSets", [])
        if not datasets or not datasets[0].get("series"):
            raise ValueError("No series data found in ABS response")
            
        series_data = next(iter(datasets[0].get("series", {}).values()))
        obs = series_data.get("observations", {})
        if not obs:
            raise ValueError("No observations found in ABS response")
            
        time_periods = data.get("structure", {}).get("dimensions", {}).get("observation", [])[0].get("values", [])
        
        records = []
        for t_idx, obs_val in obs.items():
            try:
                t_str = time_periods[int(t_idx)].get("id")
                # Parse period (e.g. '2026-06') to day-1 of that month
                obs_dt = pd.to_datetime(t_str + "-01")
                val = float(obs_val[0])
                # Conservative release date approximation: MonthEnd + 30 days
                release_dt = obs_dt + pd.offsets.MonthEnd(0) + pd.Timedelta(days=30)
            except Exception:
                continue
                
            records.append({
                "date": obs_dt,
                "value": val,
                "release_date": release_dt,
                "is_pit_limited": True
            })
            
        if not records:
            raise ValueError("No valid records parsed from ABS data")
            
        df = pd.DataFrame(records).sort_values("date").reset_index(drop=True)
        return df, datetime.now(), True
    except Exception:
        return None, datetime.now(), False


@st.cache_data(ttl=86400, show_spinner=False)
def get_estat_cpi_data():
    """
    Fetches official Headline CPI YoY and Index level from Statistics Bureau of Japan via e-Stat API.
    Primary preferred: StatsDataId 0004052037 (2025-Base Consumer Price Index Basic figures (Monthly) All Japan)
    Fallback: StatsDataId 0003427113 (2020-Base Consumer Price Index Basic figures (Monthly) All Japan)
    Category: 0001 (All items / 総合)
    Area: 00000 (All Japan / 全国)
    cdTab=3: Direct Official YoY % (DIRECT_OFFICIAL)
    cdTab=1: Index level for cross-validation
    """
    app_id = get_estat_app_id()
    if not app_id:
        return None
        
    for stats_id, base_year in [("0004052037", "2025"), ("0003427113", "2020")]:
        try:
            headers = {"User-Agent": "Mozilla/5.0"}
            url_yoy = f"https://api.e-stat.go.jp/rest/3.0/app/json/getStatsData?appId={app_id}&statsDataId={stats_id}&cdCat01=0001&cdArea=00000&cdTab=3&limit=200"
            r_yoy = requests.get(url_yoy, headers=headers, timeout=15)
            if r_yoy.status_code != 200:
                continue
            data_yoy = r_yoy.json()
            values_yoy = data_yoy.get("GET_STATS_DATA", {}).get("STATISTICAL_DATA", {}).get("DATA_INF", {}).get("VALUE", [])

            url_idx = f"https://api.e-stat.go.jp/rest/3.0/app/json/getStatsData?appId={app_id}&statsDataId={stats_id}&cdCat01=0001&cdArea=00000&cdTab=1&limit=200"
            r_idx = requests.get(url_idx, headers=headers, timeout=15)
            if r_idx.status_code != 200:
                continue
            data_idx = r_idx.json()
            values_idx = data_idx.get("GET_STATS_DATA", {}).get("STATISTICAL_DATA", {}).get("DATA_INF", {}).get("VALUE", [])

            def parse_time(t_raw):
                if len(t_raw) == 10 and not t_raw.endswith("0000"):
                    return f"{t_raw[:4]}-{t_raw[6:8]}-01"
                return None

            records_yoy = {}
            for v in values_yoy:
                d_str = parse_time(v.get("@time", ""))
                val_str = v.get("$")
                if d_str and val_str is not None:
                    records_yoy[d_str] = float(val_str)

            records_idx = {}
            for v in values_idx:
                d_str = parse_time(v.get("@time", ""))
                val_str = v.get("$")
                if d_str and val_str is not None:
                    records_idx[d_str] = float(val_str)

            records = []
            all_dates = sorted(list(set(records_yoy.keys()) | set(records_idx.keys())))
            for d_str in all_dates:
                obs_dt = pd.to_datetime(d_str)
                direct_val = records_yoy.get(d_str)
                idx_val = records_idx.get(d_str)
                
                # Deterministic PIT release date rule: 3rd Friday of following month
                release_dt = obs_dt + pd.offsets.MonthEnd(0) + pd.offsets.Week(3, weekday=4)
                
                records.append({
                    "date": obs_dt,
                    "value": direct_val,
                    "index_level": idx_val,
                    "release_date": release_dt,
                    "base_year": base_year,
                    "stats_id": stats_id,
                    "is_pit_limited": True
                })

            if records:
                df = pd.DataFrame(records).sort_values("date").reset_index(drop=True)
                df["derived_yoy"] = (df["index_level"] / df["index_level"].shift(12) - 1.0) * 100.0
                return df, datetime.now(), True
        except Exception:
            continue
            
    return None, datetime.now(), False


def parse_statsnz_cpi_release(html, expected_period):
    """Read the published all-groups annual CPI, never an embedded local fixture."""
    import csv
    from bs4 import BeautifulSoup
    period = pd.Period(expected_period, freq="Q")
    expected_title = f"Consumers price index: {period.end_time.strftime('%B %Y')} quarter"
    candidates = []
    for tag in BeautifulSoup(html, "html.parser").select("[data-value]"):
        matching_release = False
        try:
            payload = json.loads(tag["data-value"])
            if not isinstance(payload, dict) or payload.get("Title") != expected_title:
                continue
            matching_release = True
            candidate_start = len(candidates)
            release = pd.Timestamp(payload["DateTaxonomyTerm"]["PublicationDate"])
            if pd.isna(release):
                return None
            taxonomy = payload["DateTaxonomyTerm"]
            if ("DisplayName" in taxonomy and taxonomy["DisplayName"] != expected_title) or (
                    "DateString" in taxonomy and
                    datetime.strptime(taxonomy["DateString"], "%d %B %Y").date() != release.date()):
                return None
            # Stats NZ publishes in New Zealand local time; keep a UTC-naive timestamp.
            release = release.tz_localize("Pacific/Auckland").tz_convert("UTC").tz_localize(None)
            if release > pd.Timestamp.now(tz="UTC").tz_localize(None) or release < period.end_time.normalize():
                return None
            next_period = period + 1
            next_title = f"Consumers price index: {next_period.end_time.strftime('%B %Y')} quarter"
            due_dates = []
            if "PageBlocks" in payload and not isinstance(payload["PageBlocks"], list):
                return None
            for block in payload.get("PageBlocks", []):
                if not isinstance(block, dict):
                    return None
                content = block.get("Content")
                announcement = (" ".join(BeautifulSoup(content, "html.parser").get_text(" ", strip=True).split())
                                if isinstance(content, str) and len(content) <= 5000 else None)
                if block.get("Title") != expected_title + " – next release date":
                    if announcement and announcement.startswith(f"Next release {next_title} "):
                        return None
                    continue
                if block.get("ClassName") != "TextBlock" or announcement is None:
                    return None
                prefix = f"Next release {next_title} will be released on "
                if not announcement.startswith(prefix) or not announcement.endswith("."):
                    return None
                try:
                    due_day = datetime.strptime(announcement[len(prefix):-1], "%d %B %Y").date()
                except ValueError:
                    return None
                if next_period.end_time.date() <= due_day <= (next_period.end_time + pd.Timedelta(days=90)).date():
                    due_dates.append(due_day)
                else:
                    return None
            unique_due_dates = set(due_dates)
            if len(unique_due_dates) > 1:
                return None
            next_due = (pd.Timestamp(next(iter(unique_due_dates))).tz_localize("Pacific/Auckland").tz_convert("UTC").isoformat()
                        if len(unique_due_dates) == 1 else None)
            for series in payload.get("FeaturedMedia", {}).get("SeriesData", []):
                rows = list(csv.reader(io.StringIO(series.get("GraphCsvData", "").lstrip("\ufeff"))))
                if not rows or rows[0][0] != "Quarter":
                    continue
                for row in rows[1:]:
                    if not row or row[0] != "CPI all groups (annual)":
                        continue
                    if len(row) != len(rows[0]):
                        return None
                    for label, raw in zip(rows[0][1:], row[1:]):
                        observed = pd.to_datetime(label.replace("Sept-", "Sep-"), format="%b-%y").to_period("Q")
                        value = finite_number(raw)
                        if observed == period:
                            if value is None or abs(value) > 25:
                                return None
                            result = {"date": period.end_time.normalize(), "value": value,
                                      "index_level": None, "derived_yoy": None,
                                      "release_date": release, "is_pit_limited": True,
                                      "source_title": expected_title}
                            if next_due:
                                result.update(next_due_at=next_due,
                                              next_due_precision="date_only_start_of_NZ_day")
                            candidates.append(result)
            if len(candidates) == candidate_start:
                return None
        except (ValueError, TypeError, KeyError, IndexError, AttributeError, csv.Error):
            if matching_release:
                return None
            continue
    # Repeated chart/payload copies may agree. Order must never resolve a
    # conflict in the value, publication time or confirmed release deadline.
    if not candidates or any(candidate != candidates[0] for candidate in candidates[1:]):
        return None
    return candidates[0]


@st.cache_data(ttl=3600, show_spinner=False)
def get_statsnz_cpi_data(*, propagate_transport=False):
    """Fetch the latest published quarter from Stats NZ without an API key.

    Release title, quarter, annual all-groups series and publication timestamp
    must agree. A successful API heartbeat is never proof of economic data.
    Only the observed release is returned; historical vintages are not invented.
    """
    completed = pd.Timestamp.now(tz="UTC").tz_localize(None).to_period("Q") - 1
    transient_failure = False
    unverified_newer_page = False
    for offset in range(3):
        period = completed - offset
        slug = period.end_time.strftime("%B-%Y").lower()
        url = f"https://www.stats.govt.nz/information-releases/consumers-price-index-{slug}-quarter/"
        try:
            response = requests.get(url, timeout=12)
            if response.status_code != 200:
                if response.status_code == 404:
                    continue
                if propagate_transport and response.status_code >= 400:
                    try:
                        response.raise_for_status()
                    except requests.exceptions.RequestException as error:
                        if live_data.temporary_source_outage(error):
                            transient_failure = True
                        else:
                            unverified_newer_page = True
                    else:
                        unverified_newer_page = True
                elif propagate_transport:
                    unverified_newer_page = True
                continue
            record = parse_statsnz_cpi_release(response.text, str(period))
            if record is not None:
                if propagate_transport and offset > 0:
                    due = live_data.timestamp(record.get("next_due_at"))
                    if due is None or due <= pd.Timestamp.now(tz="UTC").to_pydatetime():
                        unverified_newer_page = True
                        continue
                if propagate_transport and (transient_failure or unverified_newer_page):
                    # An older page cannot establish that an unchecked newer
                    # quarter has not been released.
                    continue
                record["source_url"] = url
                return pd.DataFrame([record]), datetime.now(), True
            unverified_newer_page = True
        except requests.RequestException as error:
            transient_failure |= live_data.temporary_source_outage(error)
            continue
    if propagate_transport and transient_failure and not unverified_newer_page:
        raise requests.exceptions.Timeout("STATS_NZ_CPI_TRANSPORT_UNAVAILABLE")
    return None, datetime.now(), False


@st.cache_data(ttl=86400, show_spinner=False)
def get_fred_data(series_id, key, units=None, *, propagate_transport=False):
    if not key:
        return None, datetime.now(), False
    try:
        df = fetch_fred_live(series_id, key, units=units)
        return df, datetime.now(), True
    except Exception as error:
        if propagate_transport and live_data.temporary_source_outage(error):
            raise
        return None, datetime.now(), False


@st.cache_data(ttl=21600, show_spinner=False)
def get_finnhub_data(pair, key):
    if "api_errors" not in st.session_state:
        st.session_state["api_errors"] = {}
    if not key:
        st.session_state["api_errors"]["Finnhub API"] = "API-Key nicht konfiguriert"
        return None, datetime.now(), False
    try:
        data = fetch_finnhub_live(pair, key)
        st.session_state["api_errors"]["Finnhub API"] = None
        return data, datetime.now(), True
    except Exception:
        st.session_state["api_errors"]["Finnhub API"] = "Datenabruf fehlgeschlagen"
        return None, datetime.now(), False


@st.cache_data(ttl=86400, show_spinner=False)
def get_fcs_history_data(pair, key):
    if not key:
        return None, datetime.now(), False
    try:
        df = fetch_fcs_history_live(pair, key)
        return df, datetime.now(), True
    except Exception:
        return None, datetime.now(), False

@st.cache_data(ttl=86400, show_spinner=False)
def get_fcs_correlation_data(key):
    if not key:
        return None, datetime.now(), False
    try:
        pairs = ["EUR/USD", "GBP/USD", "USD/JPY", "USD/CHF", "AUD/USD", "USD/CAD", "NZD/USD", "EUR/GBP"]
        prices = {}
        for p in pairs:
            df = fetch_fcs_history_live(p, key)
            if not df.empty:
                prices[p] = df.tail(30).set_index("date")["close"]
        if len(prices) == len(pairs):
            # Like the historical view, require five common observed dates.
            # Filling either side of a gap creates prices that were never quoted.
            rdf = pd.DataFrame(prices).dropna()
            if (len(rdf) < 5 or rdf.index.has_duplicates
                    or (rdf <= 0).any().any() or not np.isfinite(rdf.to_numpy()).all()):
                return None, datetime.now(), False
            corr = rdf.corr()
            if not np.isfinite(corr.to_numpy()).all():
                return None, datetime.now(), False
            return corr, datetime.now(), True
        else:
            raise ValueError("Failed to retrieve all pairs for correlation")
    except Exception:
        return None, datetime.now(), False

@st.cache_data(ttl=900, show_spinner=False)
def get_stockdata_sentiment(pair, key):
    if "api_errors" not in st.session_state:
        st.session_state["api_errors"] = {}
    if not key:
        status_msg = "🔴 StockData Sentiment: API-Key fehlt"
        st.session_state["api_errors"]["StockData Sentiment"] = "API-Key nicht in Streamlit Secrets konfiguriert"
        return None, datetime.now(), False, status_msg
    try:
        val = fetch_stockdata_live(pair, key)
        status_msg = "🟢 StockData Sentiment: Aktiv (API-Verbindung erfolgreich)"
        st.session_state["api_errors"]["StockData Sentiment"] = None
        return val, datetime.now(), True, status_msg
    except Exception as error:
        # Only pass on known local categories. Provider errors can contain request URLs.
        message = "Datenabruf fehlgeschlagen"
        if type(error) is ValueError and error.args in (
            ("API-Key ungültig",),
            ("API Rate Limit erreicht",),
            ("API momentan nicht erreichbar",),
            ("Keine aktuellen Nachrichten für dieses Paar gefunden",),
            ("Keine Sentiment-Bewertung in Nachrichten vorhanden",),
        ):
            message = error.args[0]
        st.session_state["api_errors"]["StockData Sentiment"] = message
        return None, datetime.now(), False, f"StockData Sentiment: {message}"

@st.cache_data(ttl=604800, show_spinner=False)
def get_worldbank_data(country_code, indicator):
    try:
        df = fetch_worldbank_live(country_code, indicator)
        return df, datetime.now(), True
    except Exception:
        return None, datetime.now(), False

def parse_worldbank_latest(wb_result):
    try:
        if wb_result is None:
            return None, None
        df, _, _ = wb_result
        if df is None or df.empty:
            return None, None
        latest_row = df.iloc[-1]
        val = latest_row["value"]
        dt = latest_row["date"]
        if hasattr(dt, "year"):
            year = str(dt.year)
        else:
            year = str(dt).split("-")[0]
        return val, year
    except Exception:
        return None, None

@st.cache_data(ttl=3600, show_spinner=False)
def get_ecb_rate_cached():
    url = "https://data-api.ecb.europa.eu/service/data/FM/D.U2.EUR.4F.KR.DFR.LEV?lastNObservations=2&format=jsondata"
    r = requests.get(url, headers={"Accept": "application/json"}, timeout=8)
    r.raise_for_status()
    res = r.json()
    series = res["dataSets"][0]["series"]
    series_key = list(series.keys())[0]
    obs = series[series_key]["observations"]
    sorted_keys = sorted(obs.keys(), key=int)
    latest_val = float(obs[sorted_keys[-1]][0])
    prev_val = float(obs[sorted_keys[-2]][0]) if len(sorted_keys) > 1 else latest_val
    bps_change = int((latest_val - prev_val) * 100)
    return latest_val, bps_change

@st.cache_data(ttl=3600, show_spinner=False)
def get_snb_rate_cached():
    url = "https://data.snb.ch/api/cube/snboffzisa/data/csv/en"
    r = requests.get(url, timeout=8)
    r.raise_for_status()
    lines = r.text.split("\n")
    data_lines = []
    start_reading = False
    for line in lines:
        line = line.strip()
        if not line:
            continue
        if line.startswith('"Date";'):
            start_reading = True
        if start_reading:
            data_lines.append(line)
    if not data_lines:
        raise ValueError("Could not find data in SNB CSV")
    
    df = pd.read_csv(io.StringIO("\n".join(data_lines)), sep=";")
    df_lz = df[df["D0"] == "LZ"].copy()
    if df_lz.empty:
        raise ValueError("LZ key not found in SNB data")
    
    df_lz = df_lz.sort_values("Date")
    latest_val = float(df_lz.iloc[-1]["Value"])
    prev_val = float(df_lz.iloc[-2]["Value"]) if len(df_lz) > 1 else latest_val
    bps_change = int((latest_val - prev_val) * 100)
    return latest_val, bps_change



# ----------------- HISTORICAL BACKTEST DATA HELPERS -----------------
@st.cache_data(ttl=86400, show_spinner=False)
def fetch_fred_history_full(series_id, target_date, key):
    if not key:
        return None
    try:
        target_date_str = pd.to_datetime(target_date).strftime("%Y-%m-%d")
        url = f"https://api.stlouisfed.org/fred/series/observations?series_id={series_id}&api_key={key}&file_type=json&observation_end={target_date_str}"
        r = requests.get(url, timeout=8)
        if r.status_code == 200:
            obs = r.json().get("observations", [])
            parsed = []
            for o in obs:
                if o["value"] != ".":
                    parsed.append({"date": pd.to_datetime(o["date"]), "value": float(o["value"])})
            if parsed:
                return pd.DataFrame(parsed)
    except Exception:
        pass
    # Fallback to full series fetching
    try:
        url_live = f"https://api.stlouisfed.org/fred/series/observations?series_id={series_id}&api_key={key}&file_type=json"
        r = requests.get(url_live, timeout=8)
        if r.status_code == 200:
            obs = r.json().get("observations", [])
            parsed = []
            for o in obs:
                if o["value"] != ".":
                    parsed.append({"date": pd.to_datetime(o["date"]), "value": float(o["value"])})
            if parsed:
                df = pd.DataFrame(parsed)
                target_dt = pd.to_datetime(target_date)
                return df[df["date"] <= target_dt]
    except Exception:
        pass
    return None

@st.cache_data(ttl=86400, show_spinner=False)
def get_fred_data_historical(series_id, target_date, fred_key=FRED_KEY):
    # A cached result could cross midnight before a date guard is run again.
    # These series require the release-aware BLS and BEA readers at all times.
    if series_id in ("UNRATE", "GDPC1"):
        return None, None, False
    if not fred_key:
        return None, None, False

    try:
        df, _, is_live = get_fred_data(series_id, fred_key)
        if df is not None and not df.empty:
            target_dt = pd.to_datetime(target_date)
            # Only a reference-date filter. It cannot establish release time.
            df_past = df[df["date"] <= target_dt]
            if not df_past.empty:
                closest_row = df_past.sort_values("date", ascending=False).iloc[0]
                return float(closest_row["value"]), closest_row["date"], is_live
    except Exception:
        pass

    return None, None, False


EODHD_BONDS_CACHE_FILE = ".eodhd_bonds_cache.json"
EODHD_STATUS_FILE = ".eodhd_status.json"
EODHD_DAILY_LIMIT = 20
EODHD_2Y_TICKERS = ["DE2Y.GBOND", "UK2Y.GBOND", "SW2Y.GBOND", "CA2Y.GBOND", "AU2Y.GBOND", "NZ2Y.GBOND", "JP2Y.GBOND"]
EODHD_5Y_TICKERS = ["DE5Y.GBOND", "UK5Y.GBOND", "CA5Y.GBOND", "AU5Y.GBOND", "NZ5Y.GBOND", "JP5Y.GBOND"]
_EODHD_STATUS_INFO = {"status": "⚪ EODHD NOT CHECKED", "code": None}


def _atomic_eodhd_json(path, data):
    import tempfile
    folder = os.path.dirname(os.path.abspath(path))
    descriptor, temporary = tempfile.mkstemp(prefix=".eodhd-", dir=folder)
    try:
        with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
            json.dump(data, handle, indent=2, ensure_ascii=False, allow_nan=False)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary, path)
    finally:
        if os.path.exists(temporary):
            os.unlink(temporary)


def _eodhd_utc_now():
    from datetime import timezone
    return datetime.now(timezone.utc)


def load_eodhd_status():
    try:
        with open(EODHD_STATUS_FILE, "r", encoding="utf-8") as handle:
            status = json.load(handle)
        return status if isinstance(status, dict) else {}
    except (OSError, ValueError):
        return {}


def save_eodhd_status(status_dict):
    _atomic_eodhd_json(EODHD_STATUS_FILE, status_dict)


def get_eodhd_status_label():
    persisted = load_eodhd_status()
    checked_day = persisted.get("day_utc", str(persisted.get("last_checked", ""))[:10])
    if checked_day and checked_day != _eodhd_utc_now().strftime("%Y-%m-%d"):
        return "🟡 EODHD CACHE – LAST CHECK " + checked_day
    return persisted.get("status", "⚪ EODHD NOT CHECKED")


def load_eodhd_bonds_cache():
    try:
        with open(EODHD_BONDS_CACHE_FILE, "r", encoding="utf-8") as handle:
            cache = json.load(handle)
        return cache if isinstance(cache, dict) else {}
    except (OSError, ValueError):
        return {}


def save_eodhd_bonds_cache(ticker, parsed_data):
    cache = load_eodhd_bonds_cache()
    history = sorted(parsed_data, key=lambda row: row["date"])
    cache[ticker] = {
        "ticker": ticker,
        "observation_date": history[-1]["date"] if history else None,
        "value": history[-1]["value"] if history else None,
        "fetched_at": _eodhd_utc_now().strftime("%Y-%m-%dT%H:%M:%SZ"),
        "source": "EODHD GBOND",
        "history": history
    }
    _atomic_eodhd_json(EODHD_BONDS_CACHE_FILE, cache)


def _parse_eodhd_bond_entry(cached_entry):
    if isinstance(cached_entry, dict):
        return cached_entry.get("history")
    return cached_entry if isinstance(cached_entry, list) else None


def get_eodhd_bond_data(ticker, api_key):
    """Read stored genuine yields, including with no local API key. Never fetch."""
    cached = load_eodhd_bonds_cache().get(ticker)
    history = _parse_eodhd_bond_entry(cached)
    if not history:
        return None
    try:
        df = pd.DataFrame(history)
        df["date"] = pd.to_datetime(df["date"], errors="coerce")
        df["value"] = pd.to_numeric(df["value"], errors="coerce")
        df = df[df["date"].notna() & np.isfinite(df["value"])].sort_values("date").reset_index(drop=True)
        if df.empty:
            return None
        df.attrs["source"] = "EODHD GBOND"
        df.attrs["fetched_at"] = cached.get("fetched_at") if isinstance(cached, dict) else None
        df.attrs["observation_date"] = df.iloc[-1]["date"].strftime("%Y-%m-%d")
        return df
    except (ValueError, TypeError, KeyError):
        return None


def _eodhd_daily_status(status, today):
    # Retain known legacy usage on the current day, never silently reset it.
    old_day = status.get("day_utc", str(status.get("last_checked", ""))[:10])
    if old_day != today:
        status = {}
    status.setdefault("calls", 0)
    status.setdefault("attempts", {})
    status["day_utc"] = today
    status["daily_limit"] = EODHD_DAILY_LIMIT
    return status


def _summarize_eodhd_status(status):
    attempts = status.get("attempts", {})
    results = [entry.get("result") for entry in attempts.values()]
    successes = sum(result == "SUCCESS" for result in results)
    failures = [result for result in results if result != "SUCCESS"]
    if "AUTH_FAILED" in results:
        label = "🔴 EODHD AUTH FAILED"
    elif "LIMIT_EXHAUSTED" in results or status.get("budget_exhausted"):
        label = "🟡 DAILY LIMIT EXHAUSTED"
    elif "NO_API_KEY" in results:
        label = "🔴 EODHD API KEY MISSING"
    elif failures:
        label = "🟡 EODHD DATA PARTIAL" if successes or "TRUNCATED" in results else "🔴 EODHD DATA UNAVAILABLE"
    elif len(results) == 14:
        label = "🟢 EODHD AVAILABLE"
    else:
        label = "⚪ EODHD COLLECTION INCOMPLETE"
    status["status"] = label
    status["success"] = len(results) == 14 and not failures and not status.get("budget_exhausted")
    status["collection_status"] = "SUCCESS" if status["success"] else ("PARTIAL" if successes or "TRUNCATED" in results else "FAILED")
    for stage, field in [("2y", "p1_2y_calls"), ("pmi", "p2_pmi_calls"), ("5y", "p3_5y_calls")]:
        status[field] = sum(entry.get("stage") == stage and entry.get("requested", False) for entry in attempts.values())
    return status


def prefetch_eodhd_production_data(api_key=EODHD_KEY):
    """Only EODHD writer: 7 true 2Y, one shared events call, then 6 true 5Y.

    The UTC daily ledger is reserved before each request (including timeouts).
    A same-day rerun reuses every recorded attempt and never retries it. The
    process lock covers both caches and ledger; Streamlit readers spend zero.
    """
    import fcntl
    import math
    resources = [(ticker, "2y") for ticker in EODHD_2Y_TICKERS]
    resources += [("economic-events", "pmi")]
    resources += [(ticker, "5y") for ticker in EODHD_5Y_TICKERS]
    with open(EODHD_STATUS_FILE + ".lock", "a", encoding="utf-8") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        status = _eodhd_daily_status(load_eodhd_status(), _eodhd_utc_now().strftime("%Y-%m-%d"))
        for resource, stage in resources:
            status = _eodhd_daily_status(status, _eodhd_utc_now().strftime("%Y-%m-%d"))
            if resource in status["attempts"]:
                if status["attempts"][resource].get("requested"):
                    continue
                # Installing a missing key does not retry a spent provider call.
                del status["attempts"][resource]
            if any(entry.get("result") in ("AUTH_FAILED", "LIMIT_EXHAUSTED", "NO_API_KEY") for entry in status["attempts"].values()):
                break
            if status["calls"] >= EODHD_DAILY_LIMIT:
                status["budget_exhausted"] = True
                break
            now = _eodhd_utc_now()
            entry = {"stage": stage, "requested": False, "checked_at": now.strftime("%Y-%m-%dT%H:%M:%SZ")}
            status["attempts"][resource] = entry
            if not api_key:
                entry["result"] = "NO_API_KEY"
                break
            # Persist the reservation first. A crash cannot spend this slot twice.
            entry.update({"requested": True, "result": "REQUEST_RESERVED"})
            status["calls"] += 1
            status["last_checked"] = entry["checked_at"]
            save_eodhd_status(_summarize_eodhd_status(status))
            try:
                if stage == "pmi":
                    start = (now - timedelta(days=120)).strftime("%Y-%m-%d")
                    end = now.strftime("%Y-%m-%d")
                    params = {"api_token": api_key, "from": start, "to": end, "limit": 1000}
                    response = requests.get("https://eodhd.com/api/economic-events", params=params, timeout=12)
                else:
                    params = {"api_token": api_key, "fmt": "json", "from": "2015-01-01"}
                    response = requests.get("https://eodhd.com/api/eod/" + resource, params=params, timeout=10)
                entry["http_status"] = response.status_code
                if response.status_code == 402:
                    entry["result"] = "LIMIT_EXHAUSTED"
                elif response.status_code in (401, 403):
                    entry["result"] = "AUTH_FAILED"
                elif response.status_code != 200:
                    entry["result"] = "SERVICE_ERROR"
                else:
                    data = response.json()
                    if not isinstance(data, list) or not data:
                        entry["result"] = "EMPTY_OR_INVALID_RESPONSE"
                    elif stage == "pmi":
                        events = [event for event in data if isinstance(event, dict) and event.get("date") and event.get("country") and event.get("name")]
                        if not events:
                            entry["result"] = "EMPTY_OR_INVALID_RESPONSE"
                        else:
                            save_eodhd_events_cache(events)
                            entry.update({"result": "TRUNCATED" if len(data) >= 1000 else "SUCCESS", "rows": len(events), "from": start, "to": end, "coverage_complete": len(data) < 1000})
                    else:
                        parsed = []
                        for row in data:
                            if not isinstance(row, dict) or not row.get("date") or row.get("close") is None:
                                continue
                            value = float(row["close"])
                            date = datetime.strptime(str(row["date"]), "%Y-%m-%d").strftime("%Y-%m-%d")
                            if math.isfinite(value) and date <= now.strftime("%Y-%m-%d"):
                                parsed.append({"date": date, "value": value})
                        if parsed:
                            save_eodhd_bonds_cache(resource, parsed)
                            latest_date = max(row["date"] for row in parsed)
                            age_days = (now.date() - datetime.strptime(latest_date, "%Y-%m-%d").date()).days
                            entry.update({"result": "SUCCESS" if age_days <= 15 else "STALE_DATA", "rows": len(parsed), "observation_date": latest_date})
                        else:
                            entry["result"] = "EMPTY_OR_INVALID_RESPONSE"
            except Exception as error:
                # Class names are diagnostic; URLs, tokens and payloads are not.
                entry.update({"result": "SERVICE_ERROR", "error_type": type(error).__name__})
            save_eodhd_status(_summarize_eodhd_status(status))
        status["last_checked"] = _eodhd_utc_now().strftime("%Y-%m-%dT%H:%M:%SZ")
        save_eodhd_status(_summarize_eodhd_status(status))
        return status


def get_eodhd_bond_historical(ticker, target_date, api_key=EODHD_KEY):
    df = get_eodhd_bond_data(ticker, api_key)
    if df is not None and not df.empty:
        target_dt = pd.to_datetime(target_date)
        df_past = df[df["date"] <= target_dt]
        if not df_past.empty:
            closest_row = df_past.sort_values("date", ascending=False).iloc[0]
            return float(closest_row["value"]), closest_row["date"], True
    return None, None, False

@st.cache_data(ttl=3600, show_spinner=False)
def get_official_2y_data(curr, target_date):
    """Two keyless official benchmark series; no alternate maturity or curve proxy."""
    import csv
    import re
    from source_contracts import publication_hold
    from official_yields import timed_rate_request, validate_yield_response
    if publication_hold(curr, "Geldpolitik"):
        return None
    try:
        target = pd.Timestamp(target_date).normalize()
        end = min(target, pd.Timestamp(datetime.now().date()))
        start = end - pd.Timedelta(days=30)
        records = []
        if curr == "EUR":
            series = "BBSSY.D.REN.EUR.A610.000000WT0202.A"
            endpoint = "https://api.statistiken.bundesbank.de/rest/data/BBSSY/D.REN.EUR.A610.000000WT0202.A"
            params = {"format": "csv", "lang": "en", "startPeriod": start.strftime("%Y-%m-%d"),
                      "endPeriod": end.strftime("%Y-%m-%d")}
            response = timed_rate_request(requests, endpoint, params=params, timeout=12, allow_redirects=False)
            validate_yield_response(response, endpoint, params)
            # Read raw rows before any padding or missing-value conversion.
            # A missing flags field is different from an explicitly empty one.
            reader = csv.reader(io.StringIO(response.text.lstrip("\ufeff")), strict=True)
            header = next(reader, [])
            if len(header) != 3 or header[1:] != [series, series + "_FLAGS"]:
                return None
            units, day_status = {}, {}
            for row in reader:
                if not row or not any(field.strip() for field in row):
                    continue
                key = row[0].strip()
                if key in ("unit", "unit multiplier"):
                    if len(row) < 2 or key in units:
                        return None
                    units[key] = row[1].strip()
                    continue
                if not key[:1].isdigit():
                    if records:
                        return None
                    continue
                if len(row) != 3 or datetime.strptime(key, "%Y-%m-%d").date().isoformat() != key:
                    return None
                if key > params["endPeriod"]:
                    continue
                # Do not drop a conflicting flag or missing copy before
                # checking duplicates. Either order must produce the same result.
                usable = not row[2].strip() and row[1].strip() not in ("", ".")
                if day_status.setdefault(key, usable) != usable:
                    return None
                if not usable:
                    continue
                records.append({"date": key, "value": row[1]})
            if units != {"unit": "PROZENT", "unit multiplier": "One"}:
                return None
            source = f"Bundesbank (Germany 2Y benchmark; {series})"
        elif curr == "CAD":
            series = "BD.CDN.2YR.DQ.YLD"
            endpoint = f"https://www.bankofcanada.ca/valet/observations/{series}/json"
            params = {"start_date": start.strftime("%Y-%m-%d"), "end_date": end.strftime("%Y-%m-%d")}
            response = timed_rate_request(requests, endpoint, params=params, timeout=12, allow_redirects=False)
            validate_yield_response(response, endpoint, params)
            payload = response.json()
            if not isinstance(payload, dict) or not isinstance(payload.get("seriesDetail"), dict):
                return None
            details = payload["seriesDetail"].get(series)
            observations = payload.get("observations")
            if not isinstance(details, dict) or not isinstance(observations, list):
                return None
            # The BoC changed this label's punctuation while retaining the
            # exact two-year benchmark series identifier and observations.
            if details.get("label") not in {
                    "Benchmark bond yield: 2 year", "Benchmark bond yield, 2-year"}:
                return None
            for row in observations:
                if not isinstance(row, dict) or not isinstance(row.get(series), dict):
                    return None
                day = row.get("d")
                if not isinstance(day, str) or datetime.strptime(day, "%Y-%m-%d").date().isoformat() != day:
                    return None
                value = row[series].get("v")
                if type(value) not in (str, int, float):
                    return None
                records.append({"date": day, "value": value})
            source = f"Bank of Canada (2Y benchmark; {series})"
        else:
            return None
        valid = []
        for row in records:
            raw = row["value"]
            # Reject nonzero digits below the displayed precision before converting to float.
            if isinstance(raw, str) and not re.fullmatch(r"[+-]?[0-9]+(?:\.[0-9]{1,2}0*)?", raw.strip()):
                return None
            value = finite_number(raw)
            date = pd.to_datetime(row["date"], errors="coerce")
            if value is None or not -5 <= value <= 30 or value != round(value, 2) or pd.isna(date):
                return None
            if date > end:
                continue
            if date.weekday() >= 5:
                return None
            valid.append({"date": date, "value": value})
        if not valid:
            return None
        frame = pd.DataFrame(valid).sort_values("date").reset_index(drop=True)
        # Conflicting records for an observation date must not be arbitrarily resolved.
        if frame.groupby("date")["value"].nunique().gt(1).any():
            return None
        frame = frame.drop_duplicates("date")
        frame.attrs["source"] = source
        return frame
    except (requests.RequestException, csv.Error, ValueError, TypeError, KeyError, IndexError, AttributeError):
        return None


def get_genuine_2y_yield_historical(curr, target_date, fred_key=FRED_KEY, eodhd_key=EODHD_KEY, curve=None):
    def selected(observation):
        if curve is not None:
            for year in (5, 10):
                field = f"yield_{year}y"
                if field in observation:
                    curve[field] = observation[field]
                    curve["curve_date"] = observation["observation_date"]
                    curve[field + "_id"] = f"BC_{year}YEAR" if curr == "USD" else f"{year}Y"
        return observation["value"], observation["observation_date"], observation["source"]

    from source_contracts import publication_hold
    if publication_hold(curr, "Geldpolitik"):
        return None, None, "UNAVAILABLE"
    if use_live_core_cache(target_date):
        detail = live_data.details(curr)
        observation = detail["_observations"].get("Geldpolitik", {})
        return (observation.get("yield_2y") if detail.get("Geldpolitik") is not None else None,
                observation.get("date"), observation.get("source", "UNAVAILABLE"))
    if curr in {"EUR", "CAD"}:
        official = get_official_2y_data(curr, target_date)
        if official is not None and not official.empty:
            row = official.iloc[-1]
            if observation_freshness(row["date"], target_date, 5, 15) in {"FRESH", "AGING"}:
                return float(row["value"]), row["date"], official.attrs["source"]
    if curr == "JPY" and pd.Timestamp(target_date).date() == datetime.now().date():
        from official_yields import fetch_japan_mof_2y
        observation = fetch_japan_mof_2y(target_date, client=requests)
        if (observation and observation.get("series_id") == "2Y"
                and observation_freshness(observation["observation_date"], target_date, 5, 15) in {"FRESH", "AGING"}):
            if curve is not None:
                curve["series_id"] = observation["series_id"]
            return selected(observation)
    if curr == "USD" and pd.Timestamp(target_date).date() == datetime.now().date():
        from official_yields import fetch_treasury_2y
        try:
            observation = fetch_treasury_2y(target_date, client=requests)
            if observation and observation_freshness(observation["observation_date"], target_date, 5, 15) in {"FRESH", "AGING"}:
                return selected(observation)
        except requests.exceptions.RequestException as error:
            return (None, None, "US Treasury: SOURCE_UNAVAILABLE" if live_data.temporary_source_outage(error)
                    else "US Treasury: SOURCE_CONFLICT")
        except Exception:
            return None, None, "US Treasury: SOURCE_CONFLICT"
        return None, None, "US Treasury: NO_CURRENT_YIELD"
    # Historical USD paths retain FRED DGS2.
    if curr == "USD":
        if fred_key:
            val, dt, is_live = get_fred_data_historical("DGS2", target_date, fred_key)
            if val is not None:
                return val, dt, "FRED"
    # A cached GBOND price does not establish a licensed, matching 2Y series.
    return None, None, ""


def get_genuine_5y_yield_historical(curr, target_date, fred_key=FRED_KEY, eodhd_key=EODHD_KEY):
    """Private historical context only. Never substitute unlicensed GBOND data."""
    if curr == "USD" and fred_key:
        value, observed, _ = get_fred_data_historical("DGS5", target_date, fred_key)
        if value is not None:
            return value, observed, "FRED (DGS5)"
    return None, None, "5Y YIELD UNAVAILABLE"


def get_yield_series(curr):
    if curr == "USD":
        df, _, is_live = get_fred_data("DGS2", FRED_KEY)
        return df
    # No approved 2Y history for the other currencies is stored here.
    return None


def get_yield_trends(curr, target_date=None):
    if use_live_core_cache(target_date):
        # Live trend history is not part of the validated collector snapshot.
        return {}
    if target_date is None:
        target_date = datetime.now()
    target_dt = pd.to_datetime(target_date)
    
    df = get_yield_series(curr)
    if df is not None and not df.empty:
        df_filtered = df[df["date"] <= target_dt].sort_values("date")
        if len(df_filtered) >= 1:
            val_now = float(df_filtered.iloc[-1]["value"])
            dt_now = df_filtered.iloc[-1]["date"]
            
            val_1w = float(df_filtered.iloc[-6]["value"]) if len(df_filtered) >= 6 else None
            val_1m = float(df_filtered.iloc[-21]["value"]) if len(df_filtered) >= 21 else None
            val_3m = float(df_filtered.iloc[-61]["value"]) if len(df_filtered) >= 61 else None
            
            chg_1w = val_now - val_1w if val_1w is not None else None
            chg_1m = val_now - val_1m if val_1m is not None else None
            chg_3m = val_now - val_3m if val_3m is not None else None
            
            return {
                "val_now": val_now, "dt_now": dt_now,
                "val_1w": val_1w, "chg_1w": chg_1w,
                "val_1m": val_1m, "chg_1m": chg_1m,
                "val_3m": val_3m, "chg_3m": chg_3m
            }
    return {}


@st.cache_data(ttl=86400, show_spinner=False)
def get_ecb_rate_historical(target_date):
    try:
        target_date_str = pd.to_datetime(target_date).strftime("%Y-%m-%d")
        url = f"https://data-api.ecb.europa.eu/service/data/FM/D.U2.EUR.4F.KR.MRR_FR.LEV?startPeriod={target_date_str}&endPeriod={target_date_str}&format=jsondata"
        headers = {
            "Accept": "application/json",
            "User-Agent": "Mozilla/5.0"
        }
        r = requests.get(url, headers=headers, timeout=8)
        if r.status_code == 200:
            res = r.json()
            series = res["dataSets"][0]["series"]
            if series:
                series_key = list(series.keys())[0]
                obs = series[series_key]["observations"]
                if obs:
                    val = float(list(obs.values())[0][0])
                    return val, pd.to_datetime(target_date_str)
    except Exception:
        pass

    # Fallback to querying series up to target date using endPeriod
    try:
        target_date_str = pd.to_datetime(target_date).strftime("%Y-%m-%d")
        url = f"https://data-api.ecb.europa.eu/service/data/FM/D.U2.EUR.4F.KR.MRR_FR.LEV?endPeriod={target_date_str}&format=jsondata"
        headers = {
            "Accept": "application/json",
            "User-Agent": "Mozilla/5.0"
        }
        r = requests.get(url, headers=headers, timeout=10)
        if r.status_code == 200:
            res = r.json()
            series = res["dataSets"][0]["series"]
            if series:
                series_key = list(series.keys())[0]
                obs = series[series_key]["observations"]
                
                dimensions = res["structure"]["dimensions"]["observation"]
                time_dim = next(dim for dim in dimensions if dim["id"] == "TIME_PERIOD")
                time_values = [v["id"] for v in time_dim["values"]]
                
                parsed = []
                for idx_str, val_list in obs.items():
                    idx = int(idx_str)
                    date_str = time_values[idx]
                    parsed.append((pd.to_datetime(date_str), float(val_list[0])))
                if parsed:
                    parsed.sort(key=lambda x: x[0])
                    return parsed[-1][1], parsed[-1][0]
    except Exception:
        pass
        
    return None, None

@st.cache_data(ttl=86400, show_spinner=False)
def get_boc_rate_historical_cached():
    # Try OVERNIGHT_DAILY, V39079, V122514
    for series in ["OVERNIGHT_DAILY", "V39079", "V122514"]:
        try:
            url = f"https://www.bankofcanada.ca/valet/observations/{series}"
            r = requests.get(url, timeout=10)
            if r.status_code == 200:
                data = r.json()
                obs = data.get("observations", [])
                parsed = []
                for o in obs:
                    date_str = o.get("d")
                    series_data = o.get(series)
                    if series_data and "v" in series_data:
                        val = float(series_data["v"])
                        parsed.append((pd.to_datetime(date_str), val))
                if parsed:
                    df = pd.DataFrame(parsed, columns=["date", "value"]).sort_values("date").reset_index(drop=True)
                    return df
        except Exception:
            pass
    return None

def get_boc_rate_historical(target_date):
    df = get_boc_rate_historical_cached()
    if df is not None and not df.empty:
        target_dt = pd.to_datetime(target_date)
        df_past = df[df["date"] <= target_dt]
        if not df_past.empty:
            closest = df_past.sort_values("date", ascending=False).iloc[0]
            return float(closest["value"]), "Bank of Canada API"
            
    # Fallback to FRED IRSTCI01CAM156N
    val_fred, dt_fred, _ = get_fred_data_historical("IRSTCI01CAM156N", target_date)
    if val_fred is not None:
        return val_fred, "FRED (IRSTCI01CAM156N)"
        
    return None, "Keine Daten verfügbar"

@st.cache_data(ttl=86400, show_spinner=False)
def get_snb_rate_historical(target_date):
    try:
        url = "https://data.snb.ch/api/cube/snboffzisa/data/csv/en"
        headers = {
            "User-Agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36"
        }
        r = requests.get(url, headers=headers, timeout=8)
        r.raise_for_status()
        lines = r.text.split("\n")
        data_lines = []
        start_reading = False
        for line in lines:
            line = line.strip()
            if not line:
                continue
            if line.lower().startswith('"date";') or line.lower().startswith('date;'):
                start_reading = True
            if start_reading:
                data_lines.append(line)
        if not data_lines:
            raise ValueError("Could not find data in SNB CSV")
        
        df = pd.read_csv(io.StringIO("\n".join(data_lines)), sep=";")
        df_lz = df[df["D0"] == "LZ"].copy()
        if df_lz.empty:
            raise ValueError("LZ key not found in SNB data")
        
        df_lz["parsed_date"] = pd.to_datetime(df_lz["Date"], format="%Y-%m")
        df_lz = df_lz.dropna(subset=["Value"])
        df_lz = df_lz.sort_values("parsed_date")
        
        target_dt = pd.to_datetime(target_date)
        df_lz_past = df_lz[df_lz["parsed_date"] <= target_dt]
        if not df_lz_past.empty:
            closest = df_lz_past.sort_values("parsed_date", ascending=False).iloc[0]
            return float(closest["Value"]), closest["parsed_date"]
    except Exception:
        pass
    return None, None

@st.cache_data(ttl=86400, show_spinner=False)
def get_worldbank_data_historical_cached(country_code, indicator):
    if country_code == "EMU":
        country_code = "DEU"
    try:
        # Auto-translate ZG to ZS for unemployment
        ind_code = "SL.UEM.TOTL.ZS" if indicator == "SL.UEM.TOTL.ZG" else indicator
        url = f"https://api.worldbank.org/v2/country/{country_code}/indicator/{ind_code}?format=json&per_page=1000"
        r = requests.get(url, timeout=10)
        r.raise_for_status()
        res = r.json()
        if len(res) >= 2 and isinstance(res[1], list):
            parsed = []
            for item in res[1]:
                val = item.get("value")
                date_str = item.get("date")
                if val is not None:
                    parsed.append({"date": f"{date_str}-12-31", "value": float(val)})
            if parsed:
                df = pd.DataFrame(parsed)
                df["date"] = pd.to_datetime(df["date"])
                return df.sort_values("date").reset_index(drop=True), True
    except Exception:
        pass
    return None, False

def get_worldbank_data_historical(country_code, indicator, target_date):
    if country_code == "EMU":
        country_code = "DEU"
    df, is_live = get_worldbank_data_historical_cached(country_code, indicator)
    if df is not None and not df.empty:
        target_year = pd.to_datetime(target_date).year
        df = df.copy()
        df["year"] = df["date"].dt.year
        df_filtered = df[df["year"] <= target_year]
        if not df_filtered.empty:
            latest_row = df_filtered.sort_values("year").iloc[-1]
            return float(latest_row["value"]), latest_row["date"], is_live
    return None, None, False

def get_historical_oecd_cli(curr, target_date):
    mapping = {
        "USD": "USA",
        "EUR": "EA20",
        "GBP": "GBR",
        "CHF": "CHE",
        "CAD": "CAN",
        "AUD": "AUS",
        "NZD": "NZL",
        "JPY": "JPN"
    }
    country_code = mapping.get(curr)
    if not country_code:
        return None
        
    df = get_oecd_cli_data()
    df_m = None
    if df is not None and not df.empty:
        try:
            df_m = df[(df["FREQ"] == "M") & (df["REF_AREA"] == country_code)]
            if df_m.empty and curr == "EUR":
                df_m = df[(df["FREQ"] == "M") & (df["REF_AREA"] == "EA19")]
        except Exception:
            pass

    if df_m is not None and not df_m.empty:
        try:
            target_dt = pd.to_datetime(target_date)
            for indicator in ["LI", "BCICP", "CCICP"]:
                df_ind = df_m[df_m["MEASURE"] == indicator].copy()
                if not df_ind.empty:
                    df_ind["parsed_date"] = pd.to_datetime(df_ind["TIME_PERIOD"], errors="coerce")
                    df_ind = df_ind.dropna(subset=["parsed_date"])
                    df_filtered = df_ind[df_ind["parsed_date"] <= target_dt]
                    if not df_filtered.empty:
                        latest = df_filtered.sort_values("parsed_date").iloc[-1]
                        val = float(latest["OBS_VALUE"])
                        if not pd.isna(val):
                            return val, latest["TIME_PERIOD"]
        except Exception:
            pass

    return None

def get_country_rate_historical(country_code, target_date):
    map_code = {
        "USA": "USD", "USD": "USD", "US": "USD",
        "EMU": "EUR", "EUR": "EUR", "EU": "EUR",
        "CHE": "CHF", "CHF": "CHF", "CH": "CHF",
        "GBR": "GBP", "GBP": "GBP", "UK": "GBP",
        "JPN": "JPY", "JPY": "JPY", "JP": "JPY",
        "AUS": "AUD", "AUD": "AUD", "AU": "AUD",
        "CAN": "CAD", "CAD": "CAD", "CA": "CAD",
        "NZL": "NZD", "NZD": "NZD", "NZ": "NZD"
    }
    curr = map_code.get(country_code, country_code)
    
    if curr == "USD":
        val, dt, _ = get_fred_data_historical("FEDFUNDS", target_date)
        if val is not None:
            return val, "FRED (FEDFUNDS)"
            
    elif curr == "EUR":
        val, _ = get_ecb_rate_historical(target_date)
        if val is not None:
            return val, "ECB API"
            
    elif curr == "CHF":
        val, _ = get_snb_rate_historical(target_date)
        if val is not None:
            return val, "SNB API"
            
    elif curr == "GBP":
        val, dt, _ = get_fred_data_historical("IRSTCI01GBM156N", target_date)
        if val is not None:
            return val, "FRED (IRSTCI01GBM156N)"
            
    elif curr == "JPY":
        val, dt, _ = get_fred_data_historical("IRSTCI01JPM156N", target_date)
        if val is not None:
            return val, "FRED (IRSTCI01JPM156N)"
            
    elif curr == "AUD":
        val, dt, _ = get_fred_data_historical("IRSTCI01AUM156N", target_date)
        if val is not None:
            return val, "FRED (IRSTCI01AUM156N)"
            
    elif curr == "NZD":
        val, dt, _ = get_fred_data_historical("IRSTCI01NZM156N", target_date)
        if val is not None:
            return val, "FRED (IRSTCI01NZM156N)"
            
    elif curr == "CAD":
        val, src = get_boc_rate_historical(target_date)
        if val is not None:
            return val, src
            
    return None, "Keine Daten verfügbar"



@st.cache_data(ttl=86400, show_spinner=False)
def get_historical_commodities(target_date, key=FRED_KEY):
    res = {}
    
    # 1. Gold and Silver from timeseries API
    try:
        target_dt = pd.to_datetime(target_date)
        start_dt = target_dt - timedelta(days=5)
        start_str = start_dt.strftime("%Y-%m-%d")
        
        url = "https://currencyapi.vitalmedx.com/api/v1/timeseries"
        params = {
            "start_date": start_str,
            "end_date": target_date,
            "base": "USD",
            "symbols": "XAU,XAG"
        }
        r = requests.get(url, params=params, timeout=10)
        if r.status_code == 200:
            data = r.json()
            rates_dict = data.get("data", {}).get("rates", {})
            sorted_dates = sorted(rates_dict.keys())
            
            # Gold
            gold_vals = []
            for d in sorted_dates:
                val = rates_dict[d].get("XAU")
                if val and val > 0:
                    gold_vals.append((d, 1.0 / val))
            if gold_vals:
                res["gold"] = gold_vals[-1][1]
                if len(gold_vals) >= 2:
                    res["gold_chg"] = ((gold_vals[-1][1] - gold_vals[-2][1]) / gold_vals[-2][1]) * 100
                else:
                    res["gold_chg"] = 0.0
            else:
                res["gold"] = None
                res["gold_chg"] = 0.0
                
            # Silver
            silver_vals = []
            for d in sorted_dates:
                val = rates_dict[d].get("XAG")
                if val and val > 0:
                    silver_vals.append((d, 1.0 / val))
            if silver_vals:
                res["silver"] = silver_vals[-1][1]
                if len(silver_vals) >= 2:
                    res["silver_chg"] = ((silver_vals[-1][1] - silver_vals[-2][1]) / silver_vals[-2][1]) * 100
                else:
                    res["silver_chg"] = 0.0
            else:
                res["silver"] = None
                res["silver_chg"] = 0.0
    except Exception:
        res["gold"] = None
        res["gold_chg"] = 0.0
        res["silver"] = None
        res["silver_chg"] = 0.0

    # 2. WTI, Brent, VIX from FRED
    if key:
        series_map = {
            "wti": "DCOILWTICO",
            "brent": "DCOILBRENTEU",
            "vix": "VIXCLS"
        }
        for name, series_id in series_map.items():
            val, dt, _ = get_fred_data_historical(series_id, target_date, key)
            if val is not None:
                df = fetch_fred_history_full(series_id, target_date, key)
                chg_pct = 0.0
                if df is not None and len(df) >= 2:
                    df = df.sort_values("date")
                    last_val = df.iloc[-1]["value"]
                    prev_val = df.iloc[-2]["value"]
                    if prev_val != 0:
                        chg_pct = ((last_val - prev_val) / prev_val) * 100
                res[name] = val
                res[name + "_chg"] = chg_pct
            else:
                res[name] = None
                res[name + "_chg"] = 0.0
    else:
        res["wti"] = None
        res["wti_chg"] = 0.0
        res["brent"] = None
        res["brent_chg"] = 0.0
        res["vix"] = None
        res["vix_chg"] = 0.0
        
    return res

def get_historical_labor_data(target_date, key=FRED_KEY):
    if not key:
        return None
        
    series_map = {
        "nfp": "PAYEMS",
        "wage": "CES0500000003",
        "part": "CIVPART"
    }
    
    res = {}
    for name, series_id in series_map.items():
        val, dt, _ = get_fred_data_historical(series_id, target_date, key)
        if val is not None:
            df = fetch_fred_history_full(series_id, target_date, key)
            chg = 0.0
            if df is not None and len(df) >= 2:
                df = df.sort_values("date")
                last_val = df.iloc[-1]["value"]
                prev_val = df.iloc[-2]["value"]
                chg = last_val - prev_val
            res[name] = val
            res[name + "_chg"] = chg
        else:
            res[name] = None
            res[name + "_chg"] = None
            
    if all(res[name] is None for name in series_map.keys()):
        return None
    return res


@st.cache_data(ttl=86400, show_spinner=False)
def get_fcs_history_data_historical(pair, target_date, key=FCS_KEY):
    if not key:
        return None, False
    try:
        df = fetch_fcs_history_live(pair, key)
        if df is not None and not df.empty:
            target_dt = pd.to_datetime(target_date)
            df_filtered = df[df["date"] <= target_dt]
            if not df_filtered.empty:
                return df_filtered, True
    except Exception:
        pass
    return None, False

@st.cache_data(ttl=86400, show_spinner=False)
def get_historical_correlation_matrix(target_date):
    try:
        target_dt = pd.Timestamp(target_date)
        if pd.isna(target_dt) or target_dt.tzinfo is not None or target_dt > pd.Timestamp.now():
            return None, False
        start_dt = target_dt - timedelta(days=30)
    except (ValueError, TypeError, OverflowError):
        return None, False

    start_str = start_dt.strftime("%Y-%m-%d")
    end_str = target_dt.strftime("%Y-%m-%d")
    
    url = "https://currencyapi.vitalmedx.com/api/v1/timeseries"
    params = {
        "start_date": start_str,
        "end_date": end_str,
        "base": "USD",
        "symbols": "EUR,GBP,JPY,CHF,CAD,AUD,NZD"
    }
    try:
        r = requests.get(url, params=params, timeout=12)
        if r.status_code == 200:
            data = r.json()
            if data.get("success") and "data" in data:
                rates_dict = data["data"].get("rates", {})
                
                daily_rates = []
                for date_str, val_dict in rates_dict.items():
                    observed = pd.to_datetime(date_str, format="%Y-%m-%d")
                    if not start_dt <= observed <= target_dt:
                        return None, False
                    row = {"date": observed}
                    for sym, val in val_dict.items():
                        if val is not None:
                            row[sym] = float(val)
                    daily_rates.append(row)
                    
                df_raw = pd.DataFrame(daily_rates).sort_values("date").reset_index(drop=True)
                
                required = ["EUR", "GBP", "JPY", "CHF", "CAD", "AUD", "NZD"]
                if not df_raw.empty and all(col in df_raw.columns for col in required):
                    df_raw = df_raw.dropna(subset=required)
                    
                    if (df_raw["date"].duplicated().any() or (df_raw[required] <= 0).any().any()
                            or not np.isfinite(df_raw[required].to_numpy()).all()):
                        return None, False
                    if len(df_raw) >= 5:
                        df_pairs = pd.DataFrame()
                        df_pairs["EUR/USD"] = 1.0 / df_raw["EUR"]
                        df_pairs["GBP/USD"] = 1.0 / df_raw["GBP"]
                        df_pairs["USD/JPY"] = df_raw["JPY"]
                        df_pairs["USD/CHF"] = df_raw["CHF"]
                        df_pairs["AUD/USD"] = 1.0 / df_raw["AUD"]
                        df_pairs["USD/CAD"] = df_raw["CAD"]
                        df_pairs["NZD/USD"] = 1.0 / df_raw["NZD"]
                        df_pairs["EUR/GBP"] = df_raw["GBP"] / df_raw["EUR"]
                        
                        corr = df_pairs.corr(method="pearson")
                        if not np.isfinite(corr.to_numpy()).all():
                            return None, False
                        return corr, True
    except Exception:
        pass
    return None, False



def get_historical_imf_value(curr, indicator, target_date):
    try:
        target_year = pd.to_datetime(target_date).year
        mapping = {
            "USD": ["USA"],
            "EUR": ["EUR", "EMU", "U2", "DEU"],
            "GBP": ["GBR"],
            "CHF": ["CHE"],
            "CAD": ["CAN"],
            "AUD": ["AUS"],
            "NZD": ["NZL"],
            "JPY": ["JPN"]
        }
        candidates = mapping.get(curr, [curr])
        data = get_imf_data(indicator)
        if not data:
            return None
        indicator_data = data.get("values", {}).get(indicator, {})
        for code in candidates:
            values_dict = indicator_data.get(code, {})
            if values_dict:
                years = [int(yr) for yr in values_dict.keys() if yr.isdigit()]
                if years:
                    valid_years = [y for y in years if y <= target_year]
                    if not valid_years:
                        best_year = min(years)
                    else:
                        best_year = max(valid_years)
                    val = values_dict[str(best_year)]
                    if val is not None:
                        return float(val)
    except Exception:
        pass
    return None

def get_ciss_index(target_date=None):
    try:
        if target_date is None:
            url = "https://data-api.ecb.europa.eu/service/data/CISS/D.U2.Z0Z.4F.EC.SS_CI.IDX?lastNObservations=5&format=jsondata"
        else:
            dt_str = pd.to_datetime(target_date).strftime("%Y-%m-%d")
            url = f"https://data-api.ecb.europa.eu/service/data/CISS/D.U2.Z0Z.4F.EC.SS_CI.IDX?endPeriod={dt_str}&lastNObservations=5&format=jsondata"
            
        r = requests.get(url, headers={"Accept": "application/json"}, timeout=8)
        if r.status_code == 200:
            res = r.json()
            series = res["dataSets"][0]["series"]
            if series:
                series_key = list(series.keys())[0]
                obs = series[series_key]["observations"]
                sorted_keys = sorted(obs.keys(), key=int)
                if sorted_keys:
                    latest_val = float(obs[sorted_keys[-1]][0])
                    if latest_val is None:
                        return 0.0
                    return float(np.clip((0.2 - latest_val) / 0.3 * 5.0, -5.0, 5.0))
    except Exception:
        return 0.0
    return 0.0

def get_house_price_index(target_date=None):
    try:
        url = "https://landregistry.data.gov.uk/landregistry/query"
        query = """
        prefix ukhpi: <http://landregistry.data.gov.uk/def/ukhpi/>
        select ?date ?hpi where {
          ?item ukhpi:refRegion <http://landregistry.data.gov.uk/id/region/united-kingdom> ;
                ukhpi:refMonth ?date ;
                ukhpi:housePriceIndex ?hpi .
        } order by desc(?date) limit 6
        """
        r = requests.post(url, data={"query": query}, headers={"Accept": "application/sparql-results+json"}, timeout=8)
        if r.status_code == 200:
            res = r.json()
            bindings = res.get("results", {}).get("bindings", [])
            data = []
            for b in bindings:
                d_str = b.get("date", {}).get("value")
                h_val = float(b.get("hpi", {}).get("value"))
                data.append({"date": d_str, "hpi": h_val})
            
            if data:
                data = sorted(data, key=lambda x: x["date"])
                if target_date is not None:
                    target_month = pd.to_datetime(target_date).strftime("%Y-%m")
                    valid_data = [x for x in data if x["date"] <= target_month]
                else:
                    valid_data = data
                    
                if len(valid_data) >= 2:
                    latest_hpi = valid_data[-1]["hpi"]
                    prev_hpi = valid_data[-2]["hpi"]
                    if latest_hpi is None or prev_hpi is None or prev_hpi == 0:
                        return 0.0
                    growth = (latest_hpi - prev_hpi) / prev_hpi * 100.0
                    return float(np.clip(growth / 0.5 * 2.0, -2.0, 2.0))
    except Exception:
        return 0.0
    return 0.0

def get_china_pmi_fred(target_date=None):
    """No verified historical China PMI level is available for this correction."""
    # A centered change between -5 and 5 cannot be compared to an index of 50.
    return None


def get_oil_price(target_date=None):
    """No qualified dated USD price for the historical level comparison."""
    # The former clipped three-month return could never reach a USD threshold.
    return None


def get_milk_price(target_date=None):
    """A broad agricultural raw-materials index cannot establish a milk price."""
    return None


def get_trade_balance(target_date=None):
    try:
        if ESTAT_APP_ID:
            try:
                url = f"https://api.e-stat.go.jp/rest/3.0/app/json/getStatsData?appId={ESTAT_APP_ID}&statsDataId=0003444800&limit=10"
                r = requests.get(url, timeout=8)
                if r.status_code == 200:
                    data = r.json()
                    values = data.get("GET_STATS_DATA", {}).get("STATISTICAL_DATA", {}).get("DATA_INF", {}).get("VALUE", [])
                    if values:
                        latest_val = float(values[-1].get("$"))
                        if latest_val is not None:
                            return float(np.clip(latest_val / 1e12 * 5.0, -5.0, 5.0))
            except Exception:
                pass
                
        fred_key = FRED_KEY
        if target_date is None:
            dt_str = datetime.now().strftime("%Y-%m-%d")
        else:
            dt_str = pd.to_datetime(target_date).strftime("%Y-%m-%d")
            
        val, _, _ = get_fred_data_historical("XTNTVA01JPM667S", dt_str, fred_key)
        if val is None:
            return 0.0
        return float(np.clip(val / 5000.0 * 5.0, -5.0, 5.0))
    except Exception:
        return 0.0

YIELD_SERIES = {
    "USD": "DGS2",
    "EUR": "IRLTLT01EZM156N",
    "GBP": "IRLTLT01GBM156N",
    "JPY": "IRLTLT01JPM156N",
    "CHF": "IRLTLT01CHM156N",
    "CAD": "IRLTLT01CAM156N",
    "AUD": "IRLTLT01AUM156N",
    "NZD": "IRLTLT01NZM156N"
}

YIELD_2Y_SERIES = {
    "USD": "DGS2",
    "EUR": "DE2Y.GBOND",
    "GBP": "UK2Y.GBOND",
    "JPY": "JP2Y.GBOND",
    "CHF": "SW2Y.GBOND",
    "CAD": "CA2Y.GBOND",
    "AUD": "AU2Y.GBOND",
    "NZD": "NZ2Y.GBOND"
}

YIELD_5Y_SERIES = {
    "USD": "DGS5",
    "EUR": "DE5Y.GBOND",
    "GBP": "UK5Y.GBOND",
    "JPY": "JP5Y.GBOND",
    "CHF": None,
    "CAD": "CA5Y.GBOND",
    "AUD": "AU5Y.GBOND",
    "NZD": "NZ5Y.GBOND"
}

YIELD_10Y_SERIES = {
    "USD": "DGS10",
    "EUR": "IRLTLT01EZM156N",
    "GBP": "IRLTLT01GBM156N",
    "JPY": "IRLTLT01JPM156N",
    "CHF": "IRLTLT01CHM156N",
    "CAD": "IRLTLT01CAM156N",
    "AUD": "IRLTLT01AUM156N",
    "NZD": "IRLTLT01NZM156N"
}

CPI_SERIES = {
    "USD": "CPIAUCNS",
    "EUR": "CP0000EZ19M086NEST",
    "GBP": "GBRCPIALLMINMEI",
    "JPY": "JPNCPIALLMINMEI",
    "CHF": "CP0000CHM086NEST",
    "CAD": "CPALTT01CAM657N",
    "AUD": "AUSCPIALLQINMEI",
    "NZD": "NZLCPIALLQINMEI"
}

OECD_INFLATION_EXP_SERIES = {
    "USD": "CSINFT02USM460S",
    "EUR": "CSINFT02EZM460S",
    "GBP": None,
    "JPY": None,
    "CHF": None,
    "CAD": None,
    "AUD": "CSINFT02AUM460S",
    "NZD": None
}

UNEMP_SERIES = {
    "USD": "UNRATE",
    "EUR": "LRUNTTTTEZM156S",
    "GBP": "LRUNTTTTGBM156S",
    "JPY": "LRUNTTTTJPM156S",
    "CHF": "LRUNTTTTCHM156S",
    "CAD": "LRUNTTTTCAM156S",
    "AUD": "LRUNTTTTAUM156S",
    "NZD": "LRUNTTTTNZM156S"
}

def get_unemp_rate_value(curr, target_date=None):
    """Use the same release and vintage checks as the labour factor."""
    return get_macro_observation_details(curr, "Arbeitsmarkt", target_date).get("value")


def get_live_labour_display_row(curr, info, target_date=None):
    observation = get_macro_observation_details(curr, "Arbeitsmarkt", target_date)
    value = finite_number(observation.get("value"))
    return {
        "Währung": f"{curr}",
        "Arbeitslosenquote": f"{value:.2f}%" if value is not None else "N/A",
        "Quelle": observation.get("source") or "Nicht verfügbar",
        "Referenzperiode": observation.get("reference_period") or observation.get("date") or "Unbekannt",
        "Messzeitraum": observation.get("period_label") or observation.get("frequency") or "Unbekannt",
        "Aktualität": observation.get("freshness") or "UNAVAILABLE",
        "Status": "Nicht verfügbar" if value is None else "🟢 Normal" if value < 6.0 else "🟡 Erhöht",
    }


GDP_SERIES = {
    "USD": "GDPC1",
    "EUR": "CLVMEURSCAB1GQEZ",
    "GBP": "UKNGDPM",
    "JPY": "JPNGDPRQPSMEI",
    "CHF": "CHEGDPRQPSMEI",
    "CAD": "CANGDPRQPSMEI",
    "AUD": "AUSGDPRQPSMEI",
    "NZD": "NZLGDPRQPSMEI"
}

def get_vix_value(target_date=None):
    """No live VIX feed. Only an observed historical VIXCLS close can be used."""
    from datetime import date
    from math import isfinite
    if target_date is None or use_live_core_cache(target_date):
        return None
    try:
        requested = date.fromisoformat(str(target_date)[:10])
        val, observed, verified = get_fred_data_historical("VIXCLS", target_date, FRED_KEY)
        if (verified is not True or type(val) not in (int, float) or not isfinite(val) or val <= 0
                or observed is None or date.fromisoformat(str(observed)[:10]) != requested):
            return None
        return float(val)
    except Exception:
        return None


def explain_currency_score_bullets(curr: str, target_date=None) -> list:
    bullets = []
    try:
        details = compute_currency_details(curr, target_date)
        gp = details.get("Geldpolitik", 0)
        inf = details.get("Inflation", 0)
        lab = details.get("Arbeitsmarkt", 0)
        pmi = details.get("PMI", 0)
        gdp = details.get("GDP", 0)
        
        if gp is not None and gp > 15:
            bullets.append("+ Hohe Renditen & steigende Zinserwartungen")
        elif gp is not None and gp < -15:
            bullets.append("- Niedrige Renditen & sinkende Zinserwartungen")
            
        if inf is not None and inf > 15:
            bullets.append("+ Erhöhter Inflationsdruck über dem Target")
        elif inf is not None and inf < -15:
            bullets.append("- Niedriger Inflationsdruck")
            
        if lab is not None and lab > 15:
            bullets.append("+ Starker & robuster Arbeitsmarkt")
        elif lab is not None and lab < -15:
            bullets.append("- Schwacher Arbeitsmarkt")
            
        if pmi is not None and pmi > 15:
            bullets.append("+ PMI-Frühindikatoren signalisieren Expansion")
        elif pmi is not None and pmi < -15:
            bullets.append("- PMI-Frühindikatoren signalisieren Kontraktion")
            
        if gdp is not None and gdp > 15:
            bullets.append("+ Robustes Wirtschaftswachstum (GDP)")
        elif gdp is not None and gdp < -15:
            bullets.append("- Schwaches Wirtschaftswachstum (GDP)")
    except Exception:
        pass
    if not bullets:
        bullets.append("⚪ Keine belastbare fundamentale Tendenz aus den verfügbaren Faktoren")
    return bullets

@st.cache_data(ttl=1800, show_spinner=False)
def get_current_official_cpi(curr):
    try:
        if curr == "CHF":
            from official_hicp import fetch_swiss_hicp
            return fetch_swiss_hicp(session=requests)
        if curr == "EUR":
            from official_hicp import fetch_hicp
            return fetch_hicp(session=requests, geo="EA21")
        if curr in ("JPY", "AUD"):
            from official_inflation import fetch_official_cpi
            diagnostics = {}
            result = fetch_official_cpi(curr, client=requests, estat_key=ESTAT_APP_ID, diagnostics=diagnostics)
            usage = getattr(requests, "usage", None)
            if isinstance(usage, dict):
                host = "api.e-stat.go.jp" if curr == "JPY" else "data.api.abs.gov.au"
                item = usage.setdefault(host, {"requests_this_run": 0, "status": "NOT_REQUESTED",
                    "remaining": None, "limit": None, "reset_at": None, "budget_evidence": "unknown"})
                item["data_status"] = diagnostics.get("code", "UNKNOWN")
                item["provider_response_status"] = diagnostics.get("provider_status")
            if curr == "AUD" and result is None:
                outage = diagnostics.get("code") in ("HTTP_ERROR", "ABS_RELEASE_INDEX_UNAVAILABLE")
                return {"value": None, "date": None, "source": "Australian Bureau of Statistics",
                        "series_id": "CPI/3.10001.10.50.M",
                        "_validation": "SOURCE_UNAVAILABLE" if outage else "UNVERIFIED",
                        "_reason": "ABS-CPI-Quelle vorübergehend nicht erreichbar" if outage
                                   else "ABS-CPI-Daten oder amtlicher Veröffentlichungsstand nicht bestätigt"}
            if curr == "JPY" and result is None:
                outage = diagnostics.get("code") in (
                    "HTTP_ERROR", "ESTAT_RELEASE_UNAVAILABLE", "ESTAT_CALENDAR_UNAVAILABLE")
                return {"value": None, "date": None, "source": "Statistics Japan e-Stat",
                        "series_id": "0004052037",
                        "_validation": "SOURCE_UNAVAILABLE" if outage else "UNVERIFIED",
                        "_reason": "Japan-CPI-Quelle vorübergehend nicht erreichbar" if outage
                                   else "Nationale Japan-CPI-Daten oder Veröffentlichungsstand nicht bestätigt"}
            return result
    except requests.exceptions.JSONDecodeError:
        validation = "UNVERIFIED"
    except requests.exceptions.RequestException as error:
        validation = "SOURCE_UNAVAILABLE" if live_data.temporary_source_outage(error) else "UNVERIFIED"
    except Exception:
        validation = "UNVERIFIED"
    else:
        return None
    return {"value": None, "date": None,
            "source": {"CHF": "BFS", "EUR": "Eurostat", "JPY": "Statistics Japan e-Stat", "AUD": "ABS"}.get(curr, "Amtliche Quelle"),
            "series_id": None, "_validation": validation,
            "_reason": "Amtlicher Inflations-Datenvertrag nicht bestätigt" if validation == "UNVERIFIED" else "Amtliche Inflationsquelle vorübergehend nicht erreichbar"}


def get_cpi_yoy_details(curr: str, target_date=None, official_observation=None):
    if use_live_core_cache(target_date):
        detail = live_data.details(curr)
        observation = detail["_observations"].get("Inflation", {})
        return (observation.get("value") if detail.get("Inflation") is not None else None,
                observation.get("date"), "HICP_YOY" if curr in ("EUR", "CHF") else "CPI_YOY", observation.get("source", "UNAVAILABLE"),
                observation.get("series_id"), detail["_freshness"].get("Inflation", "UNAVAILABLE"))
    # FRED labels the reference month, not when this vintage became available.
    # The legacy EUR index also covers EA19 instead of the live EA21 geography.
    # Do not let unproven historical values or an annual fallback enter CORE.
    if curr in ("USD", "EUR") and target_date is not None and pd.Timestamp(target_date).date() != datetime.now().date():
        return None, None, "HICP_YOY" if curr == "EUR" else "CPI_YOY", "UNAVAILABLE", None, "PIT_UNAVAILABLE"
    collector_current = (os.environ.get("FX_COLLECTOR") == "1" and
                         (target_date is None or pd.Timestamp(target_date).date() == datetime.now().date()))
    if curr in ("EUR", "CHF", "JPY", "AUD") and (target_date is None or pd.Timestamp(target_date).date() == datetime.now().date()):
        observation = official_observation if official_observation is not None else get_current_official_cpi(curr)
        if not observation:
            return None, None, "CPI_YOY", "UNAVAILABLE", None, "UNAVAILABLE"
        if observation.get("_validation") == "SOURCE_UNAVAILABLE":
            return (None, None, "CPI_YOY", observation["source"], observation["series_id"], "SOURCE_UNAVAILABLE")
        if observation.get("_validation") == "UNVERIFIED":
            return (None, observation["date"], "CPI_YOY", observation["source"],
                    observation["series_id"], "UNAVAILABLE")
        status = observation_freshness(observation["date"], datetime.now(), 45, 90, monthly=True)
        return (observation["value"] if status in ("FRESH", "AGING") else None,
                observation["date"], "HICP_YOY" if curr in ("EUR", "CHF") else "CPI_YOY",
                observation["source"], observation["series_id"], status)
    try:
        fred_key = FRED_KEY
        if target_date is None:
            dt_str = datetime.now().strftime("%Y-%m-%d")
        else:
            dt_str = pd.to_datetime(target_date).strftime("%Y-%m-%d")
            
        series_id = CPI_SERIES.get(curr)
        metric_type = "CPI_YOY"
        source = "FRED"
        
        # Switzerland uses Eurostat HICP CP0000CHM086NEST
        if curr == "CHF":
            series_id = "CP0000CHM086NEST"
            metric_type = "HICP_YOY"
            source = "Eurostat HICP"
            
        # GBP uses ONS API (D7G7 series)
        if curr == "GBP":
            metric_type = "CPI_YOY"
            source = "ONS"
            series_id = "D7G7"
            
            try:
                res_ons = get_ons_cpi_data(propagate_transport=collector_current)
            except requests.exceptions.RequestException as error:
                status = "SOURCE_UNAVAILABLE" if live_data.temporary_source_outage(error) else "UNAVAILABLE"
                return None, None, metric_type, source, series_id, status
            if res_ons is not None:
                df, _, is_live = res_ons
                if df is not None and not df.empty:
                    target_dt = (pd.Timestamp.now(tz="UTC").tz_localize(None) if dt_str == datetime.now().strftime("%Y-%m-%d") else pd.to_datetime(dt_str))
                    df_filtered = df[(df["date"] <= target_dt) & (df["release_date"] <= target_dt)].sort_values("date")
                    if not df_filtered.empty:
                        obs_row = df_filtered.iloc[-1]
                        obs_date = obs_row["date"]
                        val = obs_row["value"]
                        
                        ref_end = obs_date + pd.offsets.MonthEnd(0)
                        days_diff = max(0, (target_dt - ref_end).days)
                        threshold = 90
                        if days_diff <= threshold / 2:
                            freshness = "🟢 FRESH"
                        elif days_diff <= threshold:
                            freshness = "🟡 AGING"
                        else:
                            freshness = "🔴 STALE"
                            
                        is_ltd = obs_row.get("is_pit_limited", False)
                        actual_source = "ONS (PIT_LIMITED)" if is_ltd else "ONS"
                        actual_freshness = f"{freshness} (PIT_LIMITED)" if is_ltd else freshness
                        
                        if days_diff > threshold:
                            return None, obs_date.strftime("%Y-%m-%d"), metric_type, actual_source, series_id, actual_freshness
                            
                        if val is not None and pd.notna(val):
                            if abs(val) <= 25.0:
                                return float(val), obs_date.strftime("%Y-%m-%d"), metric_type, actual_source, series_id, actual_freshness
                            else:
                                return None, obs_date.strftime("%Y-%m-%d"), metric_type, actual_source, series_id, "🔴 DATA VALIDATION FAILED"
                        else:
                            return None, obs_date.strftime("%Y-%m-%d"), metric_type, actual_source, series_id, actual_freshness
            return None, None, metric_type, "ONS", series_id, "🔴 UNAVAILABLE"
            
        # CAD uses Statistics Canada API
        if curr == "CAD":
            metric_type = "CPI_YOY"
            source = "Statistics Canada"
            series_id = "v41690973"
            
            try:
                res_statcan = get_statcan_cpi_data(propagate_transport=collector_current,
                                                    latest_periods=13 if collector_current else 300)
            except live_data.StatCanCpiTableLocked:
                return None, None, metric_type, source, series_id, "STATCAN_CPI_LOCKED"
            except requests.exceptions.RequestException as error:
                status = "SOURCE_UNAVAILABLE" if live_data.temporary_source_outage(error) else "UNAVAILABLE"
                return None, None, metric_type, source, series_id, status
            if res_statcan is not None:
                df, _, is_live = res_statcan
                if df is not None and not df.empty:
                    target_dt = (pd.Timestamp.now(tz="UTC").tz_localize(None) if dt_str == datetime.now().strftime("%Y-%m-%d") else pd.to_datetime(dt_str))
                    df_filtered = df[(df["date"] <= target_dt) & (df["release_date"] <= target_dt)].sort_values("date")
                    if not df_filtered.empty:
                        obs_row = df_filtered.iloc[-1]
                        obs_date = obs_row["date"]
                        
                        # Find row 12 months ago to calculate YoY
                        target_prev = obs_date - pd.DateOffset(months=12)
                        prev_rows = df_filtered[df_filtered["date"] == target_prev]
                        if not prev_rows.empty:
                            prev_row = prev_rows.iloc[0]
                            val = float((obs_row["value"] / prev_row["value"] - 1) * 100)
                            
                            ref_end = obs_date + pd.offsets.MonthEnd(0)
                            days_diff = max(0, (target_dt - ref_end).days)
                            threshold = 90
                            if days_diff <= threshold / 2:
                                freshness = "🟢 FRESH"
                            elif days_diff <= threshold:
                                freshness = "🟡 AGING"
                            else:
                                freshness = "🔴 STALE"
                                
                            is_ltd = obs_row.get("is_pit_limited", False)
                            actual_source = "Statistics Canada (PIT_LIMITED)" if is_ltd else "Statistics Canada"
                            actual_freshness = f"{freshness} (PIT_LIMITED)" if is_ltd else freshness
                            
                            if days_diff <= threshold:
                                if val is not None and pd.notna(val):
                                    if abs(val) <= 25.0:
                                        return val, obs_date.strftime("%Y-%m-%d"), metric_type, actual_source, series_id, actual_freshness
                                    else:
                                        return None, obs_date.strftime("%Y-%m-%d"), metric_type, actual_source, series_id, "🔴 DATA VALIDATION FAILED"
                                else:
                                    return None, obs_date.strftime("%Y-%m-%d"), metric_type, actual_source, series_id, actual_freshness

            # If StatCan failed or is empty, only allow historical fallback if target date is > 90 days ago
            target_dt = (pd.Timestamp.now(tz="UTC").tz_localize(None) if dt_str == datetime.now().strftime("%Y-%m-%d") else pd.to_datetime(dt_str))
            is_historical = (datetime.now() - target_dt).days > 90
            if is_historical:
                series_id = "CPALTT01CAM657N"
                source = "FRED"
            else:
                return None, None, metric_type, "Statistics Canada", series_id, "🔴 UNAVAILABLE"

        # AUD uses ABS API
        if curr == "AUD":
            metric_type = "CPI_YOY"
            source = "ABS"
            series_id = "3.10001.10.50.M"
            
            res_abs = get_abs_cpi_data()
            if res_abs is not None:
                df, _, is_live = res_abs
                if df is not None and not df.empty:
                    target_dt = (pd.Timestamp.now(tz="UTC").tz_localize(None) if dt_str == datetime.now().strftime("%Y-%m-%d") else pd.to_datetime(dt_str))
                    df_filtered = df[(df["date"] <= target_dt) & (df["release_date"] <= target_dt)].sort_values("date")
                    if not df_filtered.empty:
                        obs_row = df_filtered.iloc[-1]
                        obs_date = obs_row["date"]
                        val = obs_row["value"]
                        
                        ref_end = obs_date + pd.offsets.MonthEnd(0)
                        days_diff = max(0, (target_dt - ref_end).days)
                        threshold = 90
                        if days_diff <= threshold / 2:
                            freshness = "🟢 FRESH"
                        elif days_diff <= threshold:
                            freshness = "🟡 AGING"
                        else:
                            freshness = "🔴 STALE"
                            
                        is_ltd = obs_row.get("is_pit_limited", False)
                        actual_source = "ABS (PIT_LIMITED)" if is_ltd else "ABS"
                        actual_freshness = f"{freshness} (PIT_LIMITED)" if is_ltd else freshness
                        
                        if days_diff <= threshold:
                            if val is not None and pd.notna(val):
                                if abs(val) <= 25.0:
                                    return float(val), obs_date.strftime("%Y-%m-%d"), metric_type, actual_source, series_id, actual_freshness
                                else:
                                    return None, obs_date.strftime("%Y-%m-%d"), metric_type, actual_source, series_id, "🔴 DATA VALIDATION FAILED"
                            else:
                                return None, obs_date.strftime("%Y-%m-%d"), metric_type, actual_source, series_id, actual_freshness
            # If ABS failed or is empty, only allow historical fallback if target date is > 90 days ago
            target_dt = (pd.Timestamp.now(tz="UTC").tz_localize(None) if dt_str == datetime.now().strftime("%Y-%m-%d") else pd.to_datetime(dt_str))
            is_historical = (datetime.now() - target_dt).days > 90
            if is_historical:
                series_id = "AUSCPIALLQINMEI"
                source = "FRED"
            else:
                return None, None, metric_type, "ABS", series_id, "🔴 UNAVAILABLE"

        # JPY uses Statistics Bureau of Japan e-Stat API
        if curr == "JPY":
            metric_type = "CPI_YOY"
            source = "e-Stat"
            series_id = "0001"
            
            res_estat = get_estat_cpi_data()
            if res_estat is not None:
                df, _, is_live = res_estat
                if df is not None and not df.empty:
                    target_dt = (pd.Timestamp.now(tz="UTC").tz_localize(None) if dt_str == datetime.now().strftime("%Y-%m-%d") else pd.to_datetime(dt_str))
                    df_filtered = df[(df["date"] <= target_dt) & (df["release_date"] <= target_dt)].sort_values("date")
                    if not df_filtered.empty:
                        obs_row = df_filtered.iloc[-1]
                        obs_date = obs_row["date"]
                        val = obs_row["value"]
                        
                        ref_end = obs_date + pd.offsets.MonthEnd(0)
                        days_diff = max(0, (target_dt - ref_end).days)
                        threshold = 90
                        if days_diff <= threshold / 2:
                            freshness = "🟢 FRESH"
                        elif days_diff <= threshold:
                            freshness = "🟡 AGING"
                        else:
                            freshness = "🔴 STALE"
                            
                        is_ltd = obs_row.get("is_pit_limited", True)
                        actual_source = "e-Stat (PIT_LIMITED)" if is_ltd else "e-Stat"
                        actual_freshness = f"{freshness} (PIT_LIMITED)" if is_ltd else freshness
                        
                        if days_diff <= threshold:
                            if val is not None and pd.notna(val):
                                if abs(val) <= 25.0:
                                    return float(val), obs_date.strftime("%Y-%m-%d"), metric_type, actual_source, series_id, actual_freshness
                                else:
                                    return None, obs_date.strftime("%Y-%m-%d"), metric_type, actual_source, series_id, "🔴 DATA VALIDATION FAILED"
                            else:
                                return None, obs_date.strftime("%Y-%m-%d"), metric_type, actual_source, series_id, actual_freshness

            # If e-Stat failed or is empty, only allow historical fallback if target date is > 90 days ago
            target_dt = (pd.Timestamp.now(tz="UTC").tz_localize(None) if dt_str == datetime.now().strftime("%Y-%m-%d") else pd.to_datetime(dt_str))
            is_historical = (datetime.now() - target_dt).days > 90
            if is_historical:
                series_id = "JPNCPIALLMINMEI"
                source = "FRED"
            else:
                return None, None, metric_type, "e-Stat", series_id, "🔴 UNAVAILABLE"

        # NZD uses Stats NZ (Tatauranga Aotearoa) API
        if curr == "NZD":
            metric_type = "CPI_YOY"
            source = "Stats NZ"
            series_id = "CPIQ.SE9A"
            
            try:
                res_statsnz = get_statsnz_cpi_data(propagate_transport=collector_current)
            except requests.exceptions.RequestException as error:
                status = "SOURCE_UNAVAILABLE" if live_data.temporary_source_outage(error) else "UNAVAILABLE"
                return None, None, metric_type, source, series_id, status
            if res_statsnz is not None:
                df, _, is_live = res_statsnz
                if df is not None and not df.empty:
                    target_dt = (pd.Timestamp.now(tz="UTC").tz_localize(None) if dt_str == datetime.now().strftime("%Y-%m-%d") else pd.to_datetime(dt_str))
                    df_filtered = df[(df["date"] <= target_dt) & (df["release_date"] <= target_dt)].sort_values("date")
                    if not df_filtered.empty:
                        obs_row = df_filtered.iloc[-1]
                        obs_date = obs_row["date"]
                        val = obs_row["value"]
                        
                        ref_end = obs_date + pd.offsets.QuarterEnd(0)
                        days_diff = max(0, (target_dt - ref_end).days)
                        threshold = 180
                        if days_diff <= threshold / 2:
                            freshness = "🟢 FRESH"
                        elif days_diff <= threshold:
                            freshness = "🟡 AGING"
                        else:
                            freshness = "🔴 STALE"
                            
                        is_ltd = obs_row.get("is_pit_limited", True)
                        actual_source = "Stats NZ (PIT_LIMITED)" if is_ltd else "Stats NZ"
                        actual_freshness = f"{freshness} (PIT_LIMITED)" if is_ltd else freshness
                        
                        if days_diff <= threshold:
                            if val is not None and pd.notna(val):
                                if abs(val) <= 25.0:
                                    return float(val), obs_date.strftime("%Y-%m-%d"), metric_type, actual_source, series_id, actual_freshness
                                else:
                                    return None, obs_date.strftime("%Y-%m-%d"), metric_type, actual_source, series_id, "🔴 DATA VALIDATION FAILED"
                            else:
                                return None, obs_date.strftime("%Y-%m-%d"), metric_type, actual_source, series_id, actual_freshness

            # If Stats NZ failed or is empty, only allow historical fallback if target date is > 180 days ago
            target_dt = (pd.Timestamp.now(tz="UTC").tz_localize(None) if dt_str == datetime.now().strftime("%Y-%m-%d") else pd.to_datetime(dt_str))
            is_historical = (datetime.now() - target_dt).days > 180
            if is_historical:
                series_id = "NZLCPIALLMINMEI"
                source = "FRED"
            else:
                return None, None, metric_type, "Stats NZ", series_id, "🔴 UNAVAILABLE"
            
        if series_id and fred_key:
            units_param = "pc1" if curr == "USD" else None
            try:
                df, _, is_live = get_fred_data(series_id, fred_key, units=units_param,
                                               propagate_transport=collector_current and curr == "USD")
            except requests.exceptions.RequestException as error:
                status = "SOURCE_UNAVAILABLE" if live_data.temporary_source_outage(error) else "UNAVAILABLE"
                return None, None, metric_type, source, series_id, status
            if df is not None and not df.empty:
                if not is_live:
                    pass
                else:
                    target_dt = (pd.Timestamp.now(tz="UTC").tz_localize(None) if dt_str == datetime.now().strftime("%Y-%m-%d") else pd.to_datetime(dt_str))
                    df_filtered = df[df["date"] <= target_dt].sort_values("date")
                    
                    if not df_filtered.empty:
                        obs_date = df_filtered.iloc[-1]["date"]
                        # The historical NZD FRED fallback is monthly, unlike Stats NZ.
                        is_quarterly = "Q" in series_id
                        threshold = 180 if is_quarterly else 90
                        
                        ref_end = obs_date if is_quarterly else (obs_date + pd.offsets.MonthEnd(0))
                        days_diff = max(0, (target_dt - ref_end).days)
                        
                        # Determine freshness
                        if days_diff <= threshold / 2:
                            freshness = "🟢 FRESH"
                        elif days_diff <= threshold:
                            freshness = "🟡 AGING"
                        else:
                            freshness = "🔴 STALE"
                            
                        # If stale, do NOT return value
                        if days_diff > threshold:
                            return None, obs_date.strftime("%Y-%m-%d"), metric_type, source, series_id, freshness
                            
                        val = None
                        if curr == "USD":
                            raw_pc1 = df_filtered.iloc[-1]["value"]
                            val = round(float(raw_pc1), 1)
                            source = "FRED / BLS"
                        elif series_id in ["CPALTT01CHM657N", "CPALTT01CAM657N"]:
                            # Twelve monthly changes must cover the exact year without gaps.
                            periods = df_filtered["date"].dt.to_period("M")
                            window = periods >= periods.iloc[-1] - 11
                            changes = [finite_number(v) for v in df_filtered.loc[window, "value"]]
                            if (len(changes) != 12 or periods[window].duplicated().any()
                                    or any(v is None or v <= -100 for v in changes)):
                                return None, obs_date.strftime("%Y-%m-%d"), metric_type, source, series_id, "UNAVAILABLE"
                            val = (np.prod(1.0 + np.asarray(changes) / 100.0) - 1.0) * 100.0
                        else:
                            # Missing rows must never shift the comparison to a different period.
                            periods = df_filtered["date"].dt.to_period("Q" if is_quarterly else "M")
                            current = periods.iloc[-1]
                            previous = current - (4 if is_quarterly else 12)
                            base = df_filtered.loc[periods == previous, "value"]
                            if len(base) != 1 or (periods == current).sum() != 1:
                                return None, obs_date.strftime("%Y-%m-%d"), metric_type, source, series_id, "UNAVAILABLE"
                            denominator = finite_number(base.iloc[0])
                            numerator = finite_number(df_filtered.iloc[-1]["value"])
                            if denominator is None or denominator <= 0 or numerator is None or numerator <= 0:
                                return None, obs_date.strftime("%Y-%m-%d"), metric_type, source, series_id, "UNAVAILABLE"
                            val = (numerator / denominator - 1.0) * 100.0
                            
                        if val is not None and pd.notna(val):
                            if abs(val) <= 25.0:
                                return float(val), obs_date.strftime("%Y-%m-%d"), metric_type, source, series_id, freshness
                            else:
                                return None, obs_date.strftime("%Y-%m-%d"), metric_type, source, series_id, "🔴 DATA VALIDATION FAILED"
                        else:
                            return None, obs_date.strftime("%Y-%m-%d"), metric_type, source, series_id, freshness
    except Exception:
        pass
        
    try:
        # Fallback to World Bank only for historical research (>365 days ago)
        if target_date is not None:
            target_dt = pd.to_datetime(target_date)
            is_historical = (datetime.now() - target_dt).days > 365
            if is_historical:
                code = CURRENCIES[curr]["wb_code"]
                val, act_dt, is_live = get_worldbank_data_historical(code, "FP.CPI.TOTL.ZG", target_date)
                if val is not None:
                    if is_live:
                        days_diff = (target_dt - pd.to_datetime(act_dt)).days
                        if days_diff <= 365 * 2:
                            if abs(val) <= 25.0:
                                return float(val), pd.to_datetime(act_dt).strftime("%Y-%m-%d"), "HISTORICAL_ANNUAL", "World Bank (Historical)", "FP.CPI.TOTL.ZG", "🟢 HISTORICAL"
    except Exception:
        pass
        
        
    return None, None, "CPI_YOY", "UNAVAILABLE", "NONE", "🔴 UNAVAILABLE"

def get_cpi_yoy_value(curr: str, target_date=None):
    val, _, _, _, _, _ = get_cpi_yoy_details(curr, target_date)
    return val

def finite_number(value):
    """Return a finite numeric value, preserving unavailable data as None."""
    try:
        if isinstance(value, (bool, np.bool_)):
            return None
        number = float(value)
        return number if np.isfinite(number) else None
    except (TypeError, ValueError, OverflowError):
        return None


def normalized_freshness(status):
    """Read freshness independently of decorative badges and PIT annotations."""
    text = str(status or "").upper()
    for flag in ("UNAVAILABLE", "FAILED", "STALE", "AGING", "FRESH"):
        if flag in text:
            return flag
    return "UNAVAILABLE"


def observation_freshness(reference, target_date, fresh_days, max_days, monthly=False, *, with_period=False):
    """Missing/future references cannot certify current data.

    Monthly period labels use period end for age, without allowing a future
    reference month. PMI uses the existing monthly labour limits: 45/90 days.
    These are data-eligibility limits, not changes to CORE scoring weights.
    With a required period, return (status, YYYY-MM) and never infer a month
    from incomplete labels such as a year alone or a relative date.
    """
    unavailable = ("UNAVAILABLE", None) if with_period else "UNAVAILABLE"
    try:
        if reference is None or isinstance(reference, (int, float, np.number, np.bool_)):
            return unavailable
        if isinstance(reference, str):
            if not reference.strip():
                return unavailable
            parsed = None
            for fmt in ("%b/%y", "%b/%Y", "%b %Y", "%Y-%m", "%m/%Y", "%Y-%m-%d"):
                try:
                    parsed = datetime.strptime(reference.strip(), fmt)
                    break
                except ValueError:
                    continue
            if with_period and parsed is None:
                return unavailable
            reference = parsed if parsed is not None else reference
        observed = pd.to_datetime(reference)
        target = pd.to_datetime(target_date)
        if not isinstance(observed, pd.Timestamp) or not isinstance(target, pd.Timestamp) or observed > target:
            return unavailable
        age_reference = observed + pd.offsets.MonthEnd(0) if monthly else observed
        age = max(0, (target - age_reference).days)
        status = "FRESH" if age <= fresh_days else "AGING" if age <= max_days else "STALE"
        return (status, observed.strftime("%Y-%m")) if with_period else status
    except (TypeError, ValueError, OverflowError):
        return unavailable


def get_macro_observation_details(curr, category, target_date=None, *, research_frame=None):
    """Read live labour/GDP. Past reference dates do not prove availability.

    A supplied offline frame is solely for studying retrospective arithmetic.
    It cannot provide a score, trigger a provider request or change live data.
    """
    historical = target_date is not None and pd.Timestamp(target_date).date() != datetime.now().date()
    if historical and research_frame is None:
        return {"value": None, "date": None, "source": "UNAVAILABLE", "series_id": None,
                "freshness": "PIT_UNAVAILABLE", "_validation": "UNVERIFIED",
                "_reason": "Zum Stichtag fehlt ein geprüfter Veröffentlichungsstand."}
    if not historical and research_frame is not None:
        raise ValueError("Retrospective input cannot replace live data")
    if use_live_core_cache(target_date):
        detail = live_data.details(curr)
        observation = dict(detail["_observations"].get(category, {}))
        observation["value"] = observation.get("value") if detail.get(category) is not None else None
        observation["freshness"] = detail["_freshness"].get(category, "UNAVAILABLE")
        observation.setdefault("date", None)
        observation.setdefault("source", "UNAVAILABLE")
        return observation
    target_dt = pd.to_datetime(target_date) if target_date is not None else pd.Timestamp(datetime.now().date())
    if (curr in ("AUD", "JPY", "CAD") or (curr in ("USD", "NZD") and category == "GDP")) and (target_date is None or pd.Timestamp(target_date).date() == datetime.now().date()):
        from official_macro import fetch_abs_observation, fetch_statcan_labour, fetch_statcan_gdp, fetch_japan_gdp, fetch_bea_gdp, fetch_nz_gdp
        from official_quarterly_labour import fetch_japan_labour
        validation = "UNVERIFIED"
        reason = "Amtlicher Datenvertrag oder Veröffentlichungsstand nicht bestätigt"
        try:
            result = (fetch_abs_observation(category, session=requests) if curr == "AUD"
                      else (fetch_statcan_labour if category == "Arbeitsmarkt" else fetch_statcan_gdp)(session=requests) if curr == "CAD"
                      else fetch_bea_gdp(session=requests) if curr == "USD"
                      else fetch_nz_gdp(session=requests) if curr == "NZD"
                      else fetch_japan_gdp(session=requests) if category == "GDP"
                      else fetch_japan_labour(session=requests))
            if result:
                result["freshness"] = observation_freshness(result["date"], target_dt,
                    45 if category == "Arbeitsmarkt" else 120,
                    90 if category == "Arbeitsmarkt" else 180, monthly=category == "Arbeitsmarkt")
                if result["freshness"] not in ("FRESH", "AGING"):
                    result["value"] = None
                return result
        except requests.exceptions.JSONDecodeError:
            validation = "UNVERIFIED"
        except requests.exceptions.RequestException as error:
            validation = "SOURCE_UNAVAILABLE" if live_data.temporary_source_outage(error) else "UNVERIFIED"
        except Exception as error:
            if (curr == "NZD" and category == "GDP" and type(error) is ValueError
                    and error.args == ("NZ_GDP_NEW_RELEASE_DUE",)):
                reason = "Bisherige BIP-Ausgabe abgelaufen. Neue Veröffentlichung noch nicht geprüft."
        return {"value": None, "date": None, "source": {"NZD": "Stats NZ GDP expenditure", "USD": "BEA", "AUD": "ABS", "CAD": "Statistics Canada", "JPY": "Cabinet Office ESRI" if category == "GDP" else "Statistics Bureau of Japan"}[curr],
                "series_id": None, "frequency": "monthly" if category == "Arbeitsmarkt" else "quarterly",
                "freshness": "UNAVAILABLE", "_validation": validation,
                "_reason": reason if validation == "UNVERIFIED" else "Amtliche Quelle vorübergehend nicht erreichbar"}
    if curr == "GBP" and (target_date is None or pd.Timestamp(target_date).date() == datetime.now().date()):
        from official_ons import fetch_ons_gdp, fetch_ons_labour
        validation = "UNVERIFIED"
        try:
            result = (fetch_ons_gdp if category == "GDP" else fetch_ons_labour)(session=requests)
            if result:
                result["freshness"] = observation_freshness(result["date"], target_dt, 45 if category == "Arbeitsmarkt" else 120,
                    90 if category == "Arbeitsmarkt" else 180, monthly=category == "Arbeitsmarkt")
                if category == "Arbeitsmarkt":
                    result["period_label"] = "Rollierende 3-Monats-Quote"
                if result["freshness"] not in ("FRESH", "AGING"):
                    result["value"] = None
                return result
        except requests.exceptions.JSONDecodeError:
            pass
        except requests.exceptions.RequestException as error:
            validation = "SOURCE_UNAVAILABLE" if live_data.temporary_source_outage(error) else "UNVERIFIED"
        except Exception:
            pass
        return {"value": None, "date": None, "source": "ONS", "series_id": None,
                "frequency": "quarterly" if category == "GDP" else "rolling_three_month_monthly_release", "freshness": "UNAVAILABLE",
                "_validation": validation,
                "_reason": "ONS-Datenvertrag oder Veröffentlichungsstand nicht bestätigt" if validation == "UNVERIFIED"
                           else "ONS-Quelle vorübergehend nicht erreichbar"}
    if (curr == "EUR" or (curr == "CHF" and category == "GDP")) and (target_date is None or pd.Timestamp(target_date).date() == datetime.now().date()):
        from official_macro import fetch_eurostat_observation
        validation = "UNVERIFIED"
        try:
            result = fetch_eurostat_observation(category, geo="CH" if curr == "CHF" else "EA21", session=requests)
            if result:
                result["freshness"] = observation_freshness(result["date"], target_dt, 45 if category == "Arbeitsmarkt" else 120,
                    90 if category == "Arbeitsmarkt" else 180, monthly=category == "Arbeitsmarkt")
                if result["freshness"] not in ("FRESH", "AGING"):
                    result["value"] = None
                return result
        except requests.exceptions.JSONDecodeError:
            validation = "UNVERIFIED"
        except requests.exceptions.RequestException as error:
            validation = "SOURCE_UNAVAILABLE" if live_data.temporary_source_outage(error) else "UNVERIFIED"
        except Exception:
            validation = "UNVERIFIED"
        return {"value": None, "date": None, "source": "Eurostat", "series_id": None,
                "frequency": "monthly" if category == "Arbeitsmarkt" else "quarterly", "freshness": "UNAVAILABLE", "_validation": validation,
                "_reason": "Amtlicher Datenvertrag oder Veröffentlichungsstand nicht bestätigt" if validation == "UNVERIFIED" else "Amtliche Quelle vorübergehend nicht erreichbar"}
    if category == "Arbeitsmarkt" and curr in ("CHF", "NZD") and (target_date is None or pd.Timestamp(target_date).date() == datetime.now().date()):
        from official_quarterly_labour import fetch_quarterly_labour
        validation = "UNVERIFIED"
        try:
            result = fetch_quarterly_labour(curr, session=requests)
            if result:
                result["freshness"] = observation_freshness(result["date"], target_dt, 120, 180, monthly=False)
                result["period_label"] = "Saisonbereinigte Quartalsquote"
                if result["freshness"] not in ("FRESH", "AGING"):
                    result["value"] = None
                return result
        except requests.exceptions.JSONDecodeError:
            pass
        except requests.exceptions.RequestException as error:
            validation = "SOURCE_UNAVAILABLE" if live_data.temporary_source_outage(error) else "UNVERIFIED"
        except Exception:
            pass
        return {"value": None, "date": None, "source": "UNAVAILABLE", "series_id": None,
                "frequency": "quarterly", "freshness": "UNAVAILABLE", "_validation": validation,
                "_reason": "Amtlicher Datenvertrag oder Veröffentlichungsstand nicht bestätigt" if validation == "UNVERIFIED"
                           else "Amtliche Quelle vorübergehend nicht erreichbar"}
    series_id = (UNEMP_SERIES if category == "Arbeitsmarkt" else GDP_SERIES).get(curr)
    result = {"value": None, "date": None, "source": "UNAVAILABLE", "series_id": series_id,
              "freshness": "UNAVAILABLE", "frequency": "monthly" if category == "Arbeitsmarkt" else "quarterly"}
    try:
        if historical:
            df, is_live = research_frame, False
            result.update(freshness="PIT_UNAVAILABLE", retrospective_value=None,
                          reference_freshness="UNAVAILABLE")
        else:
            df, _, is_live = get_fred_data(series_id, FRED_KEY)
        if df is not None and not df.empty and (historical or is_live):
            frame = df.copy()
            frame["date"] = pd.to_datetime(frame["date"], errors="coerce")
            frame["value"] = pd.to_numeric(frame["value"], errors="coerce")
            frame = frame[frame["date"] <= target_dt].sort_values("date").drop_duplicates("date", keep="last")
            if not frame.empty:
                observed = frame.iloc[-1]["date"]
                value = frame.iloc[-1]["value"]
                if category == "GDP" and series_id == "GDPC1":
                    # Match the same quarter a year earlier; missing quarters
                    # must not silently turn a four-row change into YoY.
                    previous = frame[frame["date"] == observed - pd.DateOffset(years=1)]
                    prior = finite_number(previous.iloc[-1]["value"]) if not previous.empty else None
                    value = (float(value) / prior - 1.0) * 100.0 if prior not in (None, 0.0) else None
                value = finite_number(value)
                is_live_date = target_date is None or pd.Timestamp(target_date).date() == datetime.now().date()
                age_observed = observed + pd.offsets.QuarterEnd(0) if category == "GDP" and is_live_date else observed
                freshness = observation_freshness(age_observed, target_dt, 45 if category == "Arbeitsmarkt" else 120,
                                                  90 if category == "Arbeitsmarkt" else 180,
                                                  monthly=category == "Arbeitsmarkt")
                valid_range = value is not None and (0 <= value <= 25 if category == "Arbeitsmarkt" else abs(value) <= 25)
                if historical:
                    result.update(date=observed.strftime("%Y-%m-%d"), source="Offline",
                                  reference_freshness=freshness if valid_range else "FAILED")
                    if valid_range and freshness in ("FRESH", "AGING"):
                        result["retrospective_value"] = value
                    return result
                result.update(date=age_observed.strftime("%Y-%m-%d"), source="FRED",
                              freshness=freshness if valid_range else "FAILED")
                if curr == "USD" and category == "Arbeitsmarkt" and series_id == "UNRATE" and is_live:
                    result["source_url"] = "https://fred.stlouisfed.org/series/UNRATE"
                if valid_range and freshness in ("FRESH", "AGING"):
                    result["value"] = value
                return result
    except Exception:
        result["freshness"] = "UNAVAILABLE"

    return result


def get_unemployment_value(curr: str, target_date=None):
    return get_macro_observation_details(curr, "Arbeitsmarkt", target_date)["value"]


def get_gdp_yoy_value(curr: str, target_date=None):
    return get_macro_observation_details(curr, "GDP", target_date)["value"]


def _pmi_observation(curr, target_date=None):
    """Only score the two original indices together for one evidenced month."""
    from pair_comparison import release_day
    unavailable = {"value": None, "freshness": "UNAVAILABLE"}
    if curr not in live_data.CURRENCIES:
        return unavailable
    try:
        # Date-only evaluations refer to the start of the UTC day. Preserve
        # precise instants for local month-end and UTC expiry checks.
        instant = pd.Timestamp(live_data.now_utc() if target_date is None else target_date)
        if pd.isna(instant) or isinstance(target_date, (int, float, np.number)):
            return unavailable
        instant = instant.tz_localize("UTC") if instant.tzinfo is None else instant.tz_convert("UTC")
        target = instant.tz_localize(None)
        local_month = release_day(curr, instant).strftime("%Y-%m")
    except (TypeError, ValueError, OverflowError):
        return unavailable
    data = get_all_pmi_data(FRED_KEY, EODHD_KEY, target_date=target_date) or {}
    supplied_pair = data.get(curr) if isinstance(data, dict) else None
    row = dict(supplied_pair) if isinstance(supplied_pair, dict) else {}
    # Only the normalized pair may enter this calculation. Event metadata
    # must not be discarded to turn a raw, preliminary or future release
    # into a usable monthly pair. No provider adapter is currently approved.
    fields = {"m_last", "s_last", "m_ref", "s_ref", "m_prev", "s_prev",
              "m_src", "s_src", "m_freshness", "s_freshness", "freshness",
              "date", "value", "unit", "frequency", "source", "series_id"}
    if (row.keys() - fields or row.get("frequency", "monthly") != "monthly"
            or row.get("unit", "index") != "index"):
        row = {}
    periods = set()
    statuses = []
    for component in ("m", "s"):
        field = f"{component}_last"
        raw = row.get(field)
        value = finite_number(raw) if np.isscalar(raw) and not np.iscomplexobj(raw) else None
        status, period = observation_freshness(
            row.get(f"{component}_ref"), target, 45, 90, monthly=True, with_period=True)
        flag = f"{component}_freshness"
        # A month still in progress cannot be inferred to be final.
        if period and (period >= local_month or period >= target.strftime("%Y-%m")):
            status = "UNAVAILABLE"
        if flag in row and row[flag] != status:
            status = "UNAVAILABLE"
        row[flag] = status
        row[field] = value if value is not None and 0 < value <= 100 else None
        periods.add(period)
        statuses.append(status)

    if "date" in row:
        _, period = observation_freshness(row["date"], target, 45, 90, monthly=True, with_period=True)
        periods.add(period)
    m, s = row["m_last"], row["s_last"]
    status = "STALE" if "STALE" in statuses else "UNAVAILABLE"
    mean = None
    if (m is not None and s is not None and len(periods) == 1 and None not in periods
            and all(flag in ("FRESH", "AGING") for flag in statuses)):
        expected = "AGING" if "AGING" in statuses else "FRESH"
        average = (m + s) / 2
        supplied = finite_number(row.get("value", average))
        if (row.get("freshness", expected) == expected and supplied is not None
                and abs(supplied - average) <= 1e-10):
            status, mean = expected, average
    if mean is not None and not live_data.pmi_sources_present(row):
        status, mean = "UNAVAILABLE", None
    if mean is not None:
        # Keep the reference period separate from any publication timestamp.
        month = next(iter(periods)) + "-01"
        row.update(date=month, m_ref=month, s_ref=month, frequency="monthly", unit="index")
        # Use the same exclusive month-end cutoff as the stored pair, even
        # when the caller supplied a month label with a time of day.
        status = live_data.current_freshness(
            {"freshness": status, "observation": row}, target, "PMI")
        if status in ("FRESH", "AGING"):
            row.update(freshness=status, value=mean)
            return {k: v for k, v in row.items() if k not in ("m_prev", "s_prev")}
    # Retain no individual sector reading or provider text for a rejected pair.
    return {"value": None, "freshness": status}


def get_composite_pmi_score(curr: str, target_date=None):
    """Calculates the composite PMI score (Mfg + Svc average) for a given currency."""
    try:
        row = _pmi_observation(curr, target_date)
        if row["value"] is not None:
            return row["value"], row["m_last"], row["s_last"], row.get("m_src") or "N/A"
    except Exception:
        pass
    return None, None, None, "N/A"

def get_series_trend_points(series_id: str, target_date=None, reverse=False):
    if use_live_core_cache(target_date):
        # A current UI rerun must not request an unverified FRED series.
        return None
    try:
        fred_key = FRED_KEY
        if target_date is None:
            target_dt = datetime.now()
        else:
            target_dt = pd.to_datetime(target_date)
            if (target_dt.date() != datetime.now().date()
                    and (series_id in UNEMP_SERIES.values() or series_id in GDP_SERIES.values())):
                return None
            
        df, _, _ = get_fred_data(series_id, fred_key)
        if df is not None and not df.empty:
            df_filtered = df[df["date"] <= target_dt].sort_values("date")
            if not df_filtered.empty:
                obs_date = df_filtered.iloc[-1]["date"]
                days_diff = (target_dt - obs_date).days
                is_q = ("Q" in series_id or "q" in series_id)
                threshold = 180 if is_q else 90
                if "IRLTLT" in series_id or "TB3MS" in series_id or "FEDFUNDS" in series_id:
                    threshold = 15
                if days_diff > threshold:
                    return 0.0
                    
                if len(df_filtered) >= 3:
                    v1 = float(df_filtered.iloc[-3]["value"])
                    v2 = float(df_filtered.iloc[-2]["value"])
                    v3 = float(df_filtered.iloc[-1]["value"])
                    
                    if v1 < v2 < v3:
                        return -15.0 if reverse else 15.0
                    elif v1 > v2 > v3:
                        return 15.0 if reverse else -15.0
    except Exception:
        pass
    return 0.0

def parse_numeric_calendar_value(val_str):
    if val_str is None:
        return None
    s = str(val_str).strip().upper()
    if s == "" or s == "-" or s == "N/A" or s == "NONE":
        return None
    multiplier = 1.0
    if "K" in s:
        multiplier = 1000.0
        s = s.replace("K", "")
    elif "M" in s:
        multiplier = 1000000.0
        s = s.replace("M", "")
    elif "B" in s:
        multiplier = 1000000000.0
        s = s.replace("B", "")
    elif "T" in s:
        multiplier = 1000000000000.0
        s = s.replace("T", "")
    s = s.replace("%", "").replace("$", "").replace(",", "").strip()
    try:
        return float(s) * multiplier
    except ValueError:
        return None

def get_surprise_points(curr: str, category: str, target_date=None) -> float:
    """The legacy event list proves neither release time nor prior consensus.

    Keep the existing zero contribution even if an old session supplies a
    calendar. Research observations are evaluated separately from CORE.
    """
    return 0.0


def detect_market_regime(curr: str, target_date=None) -> str:
    from math import isfinite
    from numbers import Real
    unknown = "Unbekannt (Kontext unvollständig)"

    def valid(value):
        return isinstance(value, Real) and not isinstance(value, bool) and isfinite(value)

    try:
        vix = get_vix_value(target_date)
        if not valid(vix) or vix <= 0:
            return "Unbekannt (VIX nicht geprüft)"
        if vix > 22.0:
            return "Risk-Off"
        elif vix < 14.0:
            return "Risk-On"
            
        cpi = get_cpi_yoy_value(curr, target_date)
        if not valid(cpi):
            return unknown
        if cpi > 3.0:
            return "Inflation"
            
        fred_key = FRED_KEY
        if target_date is None:
            dt_str = datetime.now().strftime("%Y-%m-%d")
        else:
            dt_str = pd.to_datetime(target_date).strftime("%Y-%m-%d")
            
        pmi_avg = _pmi_observation(curr, target_date)["value"]
        if not valid(pmi_avg):
            return unknown
        gdp = get_gdp_yoy_value(curr, target_date)
        if not valid(gdp):
            return unknown
        if pmi_avg < 50.0 and gdp < 1.0:
            return "Growth"
            
        yield_val, observed, confirmed = get_fred_data_historical(YIELD_SERIES[curr], dt_str, fred_key)
        if (confirmed is not True or not valid(yield_val) or observed is None
                or pd.Timestamp(observed).date().isoformat() != dt_str):
            return unknown
        if yield_val > 4.0:
            return "Monetary Policy"
            
        unrate = get_unemployment_value(curr, target_date)
        if not valid(unrate):
            return unknown
        if unrate < 4.0:
            return "Labour Market"
            
    except Exception:
        return unknown
    return "Normal"

def compute_macro_momentum(curr: str, target_date=None) -> float:
    if target_date is not None and pd.Timestamp(target_date).date() != datetime.now().date():
        return 0.0  # No adjustment from later revisions.
    try:
        dt_str = (pd.to_datetime(target_date) if target_date is not None else datetime.now()).strftime("%Y-%m-%d")
        # A manufacturer-only "previous" field cannot establish the previous
        # month's paired survey, its publication time or its vintage.
        unemp_trend = get_series_trend_points(UNEMP_SERIES.get(curr, "UNRATE"), dt_str, reverse=True)
        gdp_trend = get_series_trend_points(GDP_SERIES.get(curr, "GDPC1"), dt_str)
        
        momentum_score = 0.0
        if unemp_trend > 0:
            momentum_score += 1.0
        elif unemp_trend < 0:
            momentum_score -= 1.0
            
        if gdp_trend > 0:
            momentum_score += 1.0
        elif gdp_trend < 0:
            momentum_score -= 1.0
            
        return np.clip(momentum_score, -2.5, 2.5)
    except Exception:
        return 0.0

def compute_correction_score(curr: str, target_date=None) -> float:
    corr = 0.0
    dt_str = pd.to_datetime(target_date).strftime("%Y-%m-%d") if target_date else datetime.now().strftime("%Y-%m-%d")
    
    # 1. COT Percentile correction
    try:
        cot_val = get_latest_cot_percentile(curr, dt_str)
        if cot_val > 80.0:
            corr -= 2.0
        elif cot_val < 20.0:
            corr += 2.0
        elif cot_val > 60.0:
            corr += 1.5
        elif cot_val < 40.0:
            corr -= 1.5
    except Exception:
        pass
        
    # 2. Risk-On / Risk-Off correction
    try:
        vix = get_vix_value(dt_str)
        if vix is not None and vix > 22.0:
            if curr in ["USD", "CHF", "JPY"]:
                corr += 3.0
            else:
                corr -= 3.0
        elif vix is not None and vix < 14.0:
            if curr in ["USD", "CHF", "JPY"]:
                corr -= 2.0
            else:
                corr += 3.0
    except Exception:
        pass
        
    # 3. Commodity Score correction
    try:
        if curr == "CAD":
            oil_price = get_oil_price(dt_str)
            if oil_price > 75.0:
                corr += 2.0
            else:
                corr -= 2.0
        elif curr == "NZD":
            milk = get_milk_price(dt_str)
            if milk > 0.0:
                corr += 1.5
        elif curr == "AUD":
            cn_pmi = get_china_pmi_fred(dt_str)
            if cn_pmi > 50.0:
                corr += 2.0
            else:
                corr -= 2.0
    except Exception:
        pass
        
    # 4. Macro Momentum correction
    corr += compute_macro_momentum(curr, target_date)
    
    return np.clip(corr, -10.0, 10.0)

def get_bci_value(curr: str, target_date=None) -> dict:
    fred_key = FRED_KEY
    if target_date is None:
        dt_str = datetime.now().strftime("%Y-%m-%d")
    else:
        dt_str = pd.to_datetime(target_date).strftime("%Y-%m-%d")
        
    bci_map_02 = {
        "USD": "BSCICP02USM460S",
        "EUR": "BSCICP02EZM460S",
        "GBP": "BSCICP02GBM460S",
        "CHF": "BSCICP02CHM460S"
    }
    bci_map_03 = {
        "JPY": "BSCICP03JPM665S",
        "AUD": "BSCICP03AUM665S",
        "NZD": "BSCICP03NZM665S"
    }
    
    val = None
    source = "FRED"
    ref_date = dt_str
    
    if curr in bci_map_02:
        series_id = bci_map_02[curr]
        val, dt, _ = get_fred_data_historical(series_id, dt_str, fred_key)
        if val is not None:
            val = 50.0 + float(val)
            ref_date = dt.strftime("%Y-%m-%d") if isinstance(dt, datetime) else str(dt) if dt else None
            source = f"FRED ({series_id})"
    elif curr in bci_map_03:
        series_id = bci_map_03[curr]
        val, dt, _ = get_fred_data_historical(series_id, dt_str, fred_key)
        if val is not None:
            val = 50.0 + (float(val) - 100.0) * 10.0
            ref_date = dt.strftime("%Y-%m-%d") if isinstance(dt, datetime) else str(dt) if dt else None
            source = f"FRED ({series_id})"
            
    if val is None:
        return None
    return {
        "value": val,
        "date": ref_date,
        "source": source
    }

CORE_FACTOR_WEIGHTS = {"Geldpolitik": 35.0, "Inflation": 20.0, "Arbeitsmarkt": 20.0, "PMI": 20.0, "GDP": 5.0}


def use_live_core_cache(target_date=None):
    live_date = target_date is None or pd.Timestamp(target_date).date() == datetime.now().date()
    return live_date and (os.environ.get("FX_COLLECTOR") != "1" or os.environ.get("FX_READ_CORE_CACHE") == "1")


def live_core_observation_for_display(details, factor):
    """Keep provenance visible, but never present a blocked observation as usable."""
    raw = details.get("_observations", {}).get(factor, {})
    observation = dict(raw) if isinstance(raw, dict) else {}
    if details.get(factor) is None:
        for key in ("value", "policy_rate", "yield_2y", "yield_5y", "yield_10y"):
            observation[key] = None
        reason = details.get("_blocking_reasons", {}).get(factor) or "CORE-Faktor nicht freigegeben"
        observation["_display_status"] = f"Gesperrt: {reason}"
    else:
        observation["_display_status"] = details.get("_display_status", {}).get(factor, "Geprüft")
    return observation


def compute_currency_details(curr: str, target_date=None, include_context=True, factors_to_refresh=None) -> dict:
    """Evaluate requested factors; default callers retain all CORE calculations."""
    requested_factors = set(CORE_FACTOR_WEIGHTS if factors_to_refresh is None else factors_to_refresh)
    if use_live_core_cache(target_date):
        return live_data.details(curr)
    dt_str = pd.to_datetime(target_date).strftime("%Y-%m-%d") if target_date is not None else datetime.now().strftime("%Y-%m-%d")
    scores = {factor: None for factor in CORE_FACTOR_WEIGHTS}
    freshness = {factor: "UNAVAILABLE" for factor in CORE_FACTOR_WEIGHTS}
    observations = {}

    # Today's policy decision must never be paired with a past bond yield.
    if 'Geldpolitik' in requested_factors and pd.Timestamp(dt_str).date() != datetime.now().date():
        freshness["Geldpolitik"] = "PIT_UNAVAILABLE"
        observations["Geldpolitik"] = {"policy_rate": None, "yield_2y": None, "date": None,
                                       "source": "UNAVAILABLE", "_validation": "UNVERIFIED",
                                       "_reason": "Zum Stichtag fehlt ein geprüftes Zins- und Renditepaar."}
    elif 'Geldpolitik' in requested_factors:
        try:
            policy = get_verified_policy_rate(curr)
            policy_rate = finite_number(policy.get("rate")) if policy_rate_is_usable(policy) else None
            curve = {}
            yield_2y, observed, source = get_genuine_2y_yield_historical(curr, dt_str, FRED_KEY, EODHD_KEY, curve)
            yield_2y = finite_number(yield_2y)
            freshness["Geldpolitik"] = observation_freshness(observed, dt_str, 5, 15) if policy_rate is not None and yield_2y is not None else "UNAVAILABLE"
            observations["Geldpolitik"] = {**curve, "policy_rate": policy_rate, "yield_2y": yield_2y, "date": str(observed) if observed is not None else None, "source": source}
            if source in {"US Treasury nominal 2Y constant maturity",
                          "US Treasury nominal 2Y constant maturity (TextView)"}:
                observations["Geldpolitik"].update(series_id="BC_2YEAR (FRED equivalent DGS2)",
                    source_url=("https://home.treasury.gov/resource-center/data-chart-center/interest-rates/TextView?type=daily_treasury_yield_curve"
                        if source.endswith("(TextView)") else
                        "https://home.treasury.gov/resource-center/data-chart-center/interest-rates/pages/xml?data=daily_treasury_yield_curve"))
            elif curr == "EUR" and source == "Bundesbank (Germany 2Y benchmark; BBSSY.D.REN.EUR.A610.000000WT0202.A)":
                observations["Geldpolitik"]["source_url"] = "https://api.statistiken.bundesbank.de/rest/data/BBSSY/D.REN.EUR.A610.000000WT0202.A"
            elif curr == "CAD" and source == "Bank of Canada (2Y benchmark; BD.CDN.2YR.DQ.YLD)":
                observations["Geldpolitik"]["source_url"] = "https://www.bankofcanada.ca/valet/observations/BD.CDN.2YR.DQ.YLD/json"
            elif curr == "JPY" and source == "Japan MOF 2Y constant maturity":
                observations["Geldpolitik"]["source_url"] = "https://www.mof.go.jp/english/policy/jgbs/reference/interest_rate/jgbcme.csv"
            if freshness["Geldpolitik"] in ("FRESH", "AGING"):
                gp_nominal_score = (policy_rate - 3.0) / 3.0 * 100.0
                gp_market_score = (yield_2y - 3.0) / 3.0 * 100.0
                scores["Geldpolitik"] = float(np.clip(0.50 * gp_nominal_score + 0.50 * gp_market_score, -100.0, 100.0))
        except Exception:
            freshness["Geldpolitik"] = "UNAVAILABLE"

    if 'Inflation' in requested_factors:
        try:
            current_official = (get_current_official_cpi(curr) if curr in ("AUD", "JPY") and
                            pd.Timestamp(dt_str).date() == datetime.now().date() else None)
            cpi, observed, metric_type, source, series_id, status = (
                get_cpi_yoy_details(curr, dt_str, official_observation=current_official)
                if current_official is not None else get_cpi_yoy_details(curr, dt_str))
            cpi = finite_number(cpi)
            freshness["Inflation"] = status
            observations["Inflation"] = {"value": cpi, "date": observed, "source": source, "series_id": series_id}
            if curr == "USD" and source == "FRED / BLS" and series_id == "CPIAUCNS":
                observations["Inflation"]["source_url"] = "https://fred.stlouisfed.org/series/CPIAUCNS"
            if curr == "CAD" and status == "STATCAN_CPI_LOCKED":
                freshness["Inflation"] = "UNAVAILABLE"
                # Older readers reject any reason containing the URL prefix "http".
                observations["Inflation"].update(_validation="SOURCE_UNAVAILABLE",
                    _reason="Statistics Canada meldet eine vorübergehende Sperre der Inflationstabelle (Status 409).")
            elif status == "SOURCE_UNAVAILABLE":
                observations["Inflation"].update(_validation="SOURCE_UNAVAILABLE",
                                                  _reason="Inflationsquelle vorübergehend nicht erreichbar")
            if pd.Timestamp(dt_str).date() == datetime.now().date():
                observations["Inflation"].update({"frequency": "quarterly" if curr == "NZD" else "monthly",
                    "unit": "annual percent change", "seasonal_adjustment": "NSA"})
                if observed is not None:
                    period = pd.Timestamp(observed)
                    observations["Inflation"]["reference_period"] = f"{period.year}-Q{(period.month - 1) // 3 + 1}" if curr == "NZD" else period.strftime("%Y-%m")
            if curr in ("EUR", "CHF", "JPY", "AUD") and pd.Timestamp(dt_str).date() == datetime.now().date():
                official = current_official if curr in ("AUD", "JPY") else get_current_official_cpi(curr)
                if official:
                    observations["Inflation"].update(official)
            if curr in ("NZD", "GBP", "CAD") and observed is not None:
                loader = {"NZD": get_statsnz_cpi_data, "GBP": get_ons_cpi_data, "CAD": get_statcan_cpi_data}[curr]
                collector_current = (os.environ.get("FX_COLLECTOR") == "1" and
                                     pd.Timestamp(dt_str).date() == datetime.now().date())
                loader_options = {"propagate_transport": collector_current}
                if curr == "CAD":
                    loader_options["latest_periods"] = 13 if collector_current else 300
                release_frame, _, _ = loader(**loader_options)
                if release_frame is not None:
                    matching = release_frame[release_frame["date"] == pd.Timestamp(observed)]
                    if not matching.empty:
                        release = matching.iloc[-1]
                        if curr == "GBP" and series_id == "D7G7":
                            observations["Inflation"]["source_url"] = "https://www.ons.gov.uk/economy/inflationandpriceindices/timeseries/d7g7/mm23/data"
                        if curr == "CAD" and series_id == "v41690973":
                            observations["Inflation"]["source_url"] = "https://www150.statcan.gc.ca/t1/tbl1/en/tv.action?pid=1810000401"
                            prior_month = release_frame[release_frame["date"] == pd.Timestamp(observed) - pd.DateOffset(months=12)]
                            comparison = prior_month.iloc[0] if not prior_month.empty else {}
                            # pandas can represent an absent string flag as NaN;
                            # its truthiness must not hide a comparison-month flag.
                            flags = [flag if isinstance(flag, str) and flag in ("p", "r") else None
                                     for flag in (release.get("provider_status"), comparison.get("provider_status"))]
                            observations["Inflation"].update(
                                provider_status=(flags[0] or
                                                 (str(flags[1]) + " (Vergleichsmonat)" if flags[1] else None)),
                                comparison_period_status=flags[1],
                                is_estimate=any(flag == "p" for flag in flags))
                        if curr in ("NZD", "CAD"):
                            for field in ("next_due_at", "next_due_precision", "source_url", "source_title"):
                                if isinstance(release.get(field), str):
                                    observations["Inflation"][field] = release[field]
                            if curr == "CAD" and isinstance(release.get("needs_hourly_check"), (bool, np.bool_)) and bool(release["needs_hourly_check"]):
                                observations["Inflation"]["needs_hourly_check"] = True
                        if curr == "GBP":
                            # ONS updateDate is a series-maintenance timestamp, not
                            # proof of the bulletin's actual release time.
                            observations["Inflation"]["publication_basis"] = (
                                "ONS-Veröffentlichungszeit nicht aus updateDate abgeleitet")
                            if collector_current:
                                observations["Inflation"].update(release_frame.attrs.get("ons_live_release", {}))
                        elif not release.get("is_pit_limited", True) and pd.notna(release.get("release_date")):
                            published = pd.Timestamp(release["release_date"])
                            published = published.tz_localize("UTC") if published.tzinfo is None else published.tz_convert("UTC")
                            observations["Inflation"]["published_at"] = published.isoformat()
            if cpi is not None and normalized_freshness(status) in ("FRESH", "AGING"):
                scores["Inflation"] = float(np.clip((cpi - 2.0) * 50.0, -100.0, 100.0))
        except Exception:
            freshness["Inflation"] = "UNAVAILABLE"

    if 'Arbeitsmarkt' in requested_factors:
        try:
            labour = get_macro_observation_details(curr, "Arbeitsmarkt", dt_str)
            observations["Arbeitsmarkt"] = labour
            freshness["Arbeitsmarkt"] = labour["freshness"]
            value = finite_number(labour.get("value"))
            if value is not None and normalized_freshness(labour["freshness"]) in ("FRESH", "AGING") and labour.get("frequency") != "annual":
                scores["Arbeitsmarkt"] = float(np.clip((5.0 - value) / 3.0 * 100.0, -100.0, 100.0))
        except Exception:
            freshness["Arbeitsmarkt"] = "UNAVAILABLE"

    if 'PMI' in requested_factors:
        try:
            pmi = _pmi_observation(curr, target_date)
            observations["PMI"] = pmi
            freshness["PMI"] = pmi["freshness"]
            if pmi["value"] is not None:
                scores["PMI"] = float(np.clip((pmi["value"] - 50.0) / 10.0 * 100.0, -100.0, 100.0))
        except Exception:
            freshness["PMI"] = "UNAVAILABLE"

    if 'GDP' in requested_factors:
        try:
            gdp = get_macro_observation_details(curr, "GDP", dt_str)
            observations["GDP"] = gdp
            freshness["GDP"] = gdp["freshness"]
            value = finite_number(gdp.get("value"))
            if value is not None and normalized_freshness(gdp["freshness"]) in ("FRESH", "AGING") and gdp.get("frequency") != "annual":
                scores["GDP"] = float(np.clip((value - 1.5) / 1.5 * 100.0, -100.0, 100.0))
        except Exception:
            freshness["GDP"] = "UNAVAILABLE"

    try:
        bci = get_bci_value(curr, dt_str) if include_context else None
        scores["BCI"] = finite_number(bci.get("value")) if bci else None
    except Exception:
        scores["BCI"] = None
    scores["_missing"] = [factor for factor in CORE_FACTOR_WEIGHTS if finite_number(scores[factor]) is None]
    scores["_completeness"] = sum(weight for factor, weight in CORE_FACTOR_WEIGHTS.items() if factor not in scores["_missing"])
    scores["_freshness"] = freshness
    scores["_observations"] = observations
    return scores


def compute_currency_professional_score_and_regime(curr: str, target_date=None):
    return compute_currency_professional_score_and_regime_custom(curr, None, target_date)


def compute_currency_professional_score_and_regime_custom(curr: str, weights: dict = None, target_date=None):
    # Signature retained for callers; frozen live weights cannot be promoted or
    # changed through session state, custom dictionaries or context parameters.
    weights = CORE_FACTOR_WEIGHTS
    scores = compute_currency_details(curr, target_date)
    missing = set(scores.get("_missing", []))
    for factor in CORE_FACTOR_WEIGHTS:
        if finite_number(scores.get(factor)) is None:
            scores[factor] = None
            missing.add(factor)
    scores["_missing"] = [factor for factor in CORE_FACTOR_WEIGHTS if factor in missing]
    scores["_completeness"] = sum(weight for factor, weight in CORE_FACTOR_WEIGHTS.items() if factor not in missing)
    # Context-only additions can never enter BASE CORE, even in custom research.
    active = {factor: (scores[factor], weights.get(factor, default) / 100.0)
              for factor, default in CORE_FACTOR_WEIGHTS.items() if factor not in missing}
    total_weight = sum(weight for value, weight in active.values())
    core_score = sum(value * weight for value, weight in active.values()) / total_weight if total_weight > 0 else None

    if use_live_core_cache(target_date):
        scores["_context_status"] = "NOT_COLLECTED"
        scores["_diagnostic_partial_score"] = core_score
        scores["_core_status"] = "VALID" if total_weight >= .5 else "INSUFFICIENT DATA"
        core_score = core_score if total_weight >= .5 else None
        return core_score, "Context nicht geprüft", core_score, 0.0, scores

    dt_str = pd.to_datetime(target_date).strftime("%Y-%m-%d") if target_date is not None else datetime.now().strftime("%Y-%m-%d")
    series = {"Geldpolitik": YIELD_2Y_SERIES.get(curr), "Inflation": CPI_SERIES.get(curr),
              "Arbeitsmarkt": UNEMP_SERIES.get(curr), "GDP": GDP_SERIES.get(curr)}
    trends, surprises = {}, {}
    for factor in CORE_FACTOR_WEIGHTS:
        trends[factor] = 0.0
        surprises[factor] = 0.0
        # Manufacturing employment, confidence and generic growth surprises
        # do not provide a history of matched manufacturing and service PMIs.
        if factor not in missing and factor != "PMI":
            try:
                trends[factor] = finite_number(get_series_trend_points(series[factor], dt_str, reverse=factor == "Arbeitsmarkt")) or 0.0
            except Exception:
                pass
            if factor != "GDP":
                try:
                    surprises[factor] = finite_number(get_surprise_points(curr, factor, dt_str)) or 0.0
                except Exception:
                    pass
    trend_score = sum(trends[factor] * weight for factor, (_, weight) in active.items()) / total_weight if total_weight > 0 else 0.0
    surprise_score = sum(surprises[factor] * weight for factor, (_, weight) in active.items()) / total_weight if total_weight > 0 else 0.0
    try:
        corr_score = (finite_number(compute_correction_score(curr, target_date)) or 0.0) * weights.get("Correction", 100.0) / 100.0
    except Exception:
        corr_score = 0.0
    try:
        regime = detect_market_regime(curr, target_date)
    except Exception:
        regime = "Unbekannt (Kontext unvollständig)"

    scores["_diagnostic_partial_score"] = core_score
    if scores["_completeness"] < 50.0 or core_score is None:
        core_score = None
        final_score = None
        trend_score = surprise_score = 0.0
        scores["_core_status"] = "INSUFFICIENT DATA"
    else:
        final_score = float(np.clip(core_score + trend_score + surprise_score + corr_score, -100.0, 100.0))
        scores["_core_status"] = "VALID"
    scores["_trend_score"] = trend_score
    scores["_surprise_score"] = surprise_score
    scores["_trend_details"] = dict(zip(("gp_trend", "cpi_trend", "lab_trend", "pmi_trend", "gdp_trend"), trends.values()))
    scores["_surprise_details"] = dict(zip(("gp_surprise", "cpi_surprise", "lab_surprise", "pmi_surprise"), (surprises[k] for k in list(CORE_FACTOR_WEIGHTS)[:4])))
    # Missing factor scores stay None in UI, charts and persisted snapshots.
    return final_score, regime, core_score, corr_score, scores


def compute_currency_score_historical(curr: str, target_date) -> float:
    try:
        final_score, _, _, _, _ = compute_currency_professional_score_and_regime(curr, target_date)
        if final_score is None:
            return None
        mapped_score = (final_score + 100.0) / 2.0
        return float(mapped_score)
    except Exception:
        return None


def load_backtest_decisions():
    file_path = "backtest_decisions.json"
    if os.path.exists(file_path):
        try:
            with open(file_path, "r", encoding="utf-8") as f:
                return json.load(f)
        except Exception:
            pass
    return []


def save_backtest_decision(decision):
    file_path = "backtest_decisions.json"
    decisions = load_backtest_decisions()
    decisions.append(decision)
    try:
        with open(file_path, "w", encoding="utf-8") as f:
            json.dump(decisions, f, indent=4, ensure_ascii=False)
    except Exception:
        pass
    return decisions


# ----------------- Helper Functions -----------------
def calculate_smas(df):
    if len(df) >= 50:
        df["SMA_50"] = df["close"].rolling(window=50).mean()
    else:
        df["SMA_50"] = np.nan
    if len(df) >= 200:
        df["SMA_200"] = df["close"].rolling(window=200).mean()
    else:
        df["SMA_200"] = np.nan
    return df

def format_freshness(timestamp):
    elapsed = datetime.now() - timestamp
    secs = int(elapsed.total_seconds())
    if secs < 60:
        return f"vor {secs}s"
    mins = secs // 60
    return f"vor {mins}m {secs % 60}s"

def get_default_query(base, quote):
    return f"{base} {quote} forex OR central bank OR interest OR inflation OR GDP"

def deduplicate_articles(articles):
    seen_urls = set()
    seen_titles = set()
    unique_articles = []
    for art in articles:
        url = art.get("url")
        if url:
            url_norm = url.replace("https://", "").replace("http://", "").rstrip("/")
        else:
            url_norm = ""
            
        title = art.get("title", "").strip().lower()
        for suffix in [" - reuters", " - bloomberg", " - cnbc", " - marketwatch", " | reuters", " | bloomberg", " | cnbc"]:
            if title.endswith(suffix):
                title = title[:-len(suffix)].strip()
                
        title_clean = "".join(c for c in title if c.isalnum())
        title_trunc = title_clean[:100]
        
        if not title_trunc:
            continue
            
        if url_norm in seen_urls or title_trunc in seen_titles:
            continue
            
        if url_norm:
            seen_urls.add(url_norm)
        seen_titles.add(title_trunc)
        unique_articles.append(art)
    return unique_articles

def categorize_article(art):
    title_desc = f"{art.get('title', '')} {art.get('description', '')}".lower()
    trade_keywords = ["export", "import", "trade", "handel", "zoll", "tariffs", "lieferkette", "supply chain", "bilanz", "freihandel"]
    if any(kw in title_desc for kw in trade_keywords):
        return "🚢 Import & Export"
        
    rates_keywords = ["fed", "fomc", "leitzins", "zins", "interest", "ecb", "ezb", "rate", "central bank", "zentralbank", "powell", "lagarde", "geldpolitik"]
    if any(kw in title_desc for kw in rates_keywords):
        return "🏦 Geldpolitik & Zinsen"
        
    country_keywords = ["usa", "us-dollar", "america", "eurozone", "deutsch", "germany", "schweiz", "swiss", "kanada", "canada", "australi", "neuseeland", "new zealand", "japan", "england", "britain", "uk ", "gbp"]
    if any(kw in title_desc for kw in country_keywords):
        return "🌍 Länder-Analysen"
        
    return "📊 Sonstige Makro-News"

def get_country_rate(country_code, fred_key, *, live_display=False):
    # Mapping country codes to currencies
    map_code = {
        "USA": "USD",
        "EMU": "EUR",
        "GBR": "GBP",
        "JPN": "JPY",
        "CHE": "CHF",
        "AUS": "AUD",
        "CAN": "CAD",
        "NZL": "NZD"
    }
    curr = map_code.get(country_code, country_code)
    pol_obj = get_verified_policy_rate(curr)
    if live_display:
        pol_obj = _policy_live_display(pol_obj)
    if not policy_rate_is_usable(pol_obj):
        return None, None, pol_obj.get("verification_status", "UNAVAILABLE")
    val = pol_obj.get("rate")
    prev_val = pol_obj.get("previous_rate", val)
    bps_change = round((val - prev_val) * 100) if (val is not None and prev_val is not None) else None
    return val, bps_change, pol_obj.get("primary_source", "Verified Central Bank")

# Compute economic score for one currency
def compute_currency_score(curr, fred_key):
    try:
        final_score, _, _, _, _ = compute_currency_professional_score_and_regime(curr, None)
        if final_score is None:
            return None
        mapped_score = (final_score + 100.0) / 2.0
        return float(mapped_score)
    except Exception:
        return None


COT_SYMBOLS = {
    "EUR": "098662",
    "GBP": "096742",
    "CHF": "092741",
    "CAD": "090741",
    "AUD": "232741",
    "NZD": "112741",
    "JPY": "097741"
}

# CFTC legacy futures report: EURO FX is 099741; 098662 is USD INDEX.
# Verified separately for the live view: https://www.cftc.gov/dea/newcot/deafut.txt
# Historical COT_SYMBOLS and historical calculation paths remain unchanged.
LIVE_COT_SYMBOLS = {
    "EUR": "099741", "GBP": "096742", "CHF": "092741", "CAD": "090741",
    "AUD": "232741", "NZD": "112741", "JPY": "097741"
}

@st.cache_data(ttl=86400, show_spinner=False)
def load_cot_year_cached(year):
    try:
        import cot_reports as cot
        df = cot.cot_year(year, cot_report_type='legacy_fut')
        if os.path.exists("annual.txt"):
            try:
                os.remove("annual.txt")
            except Exception:
                pass
        return df
    except Exception:
        return None

def get_cot_signal(symbol_code, target_date):
    try:
        target_dt = pd.to_datetime(target_date)
        y = target_dt.year
        
        # Load 3 years of COT data (current year + 3 previous years)
        dfs = []
        for offset in range(4):
            df_y = load_cot_year_cached(y - offset)
            if df_y is not None and not df_y.empty:
                dfs.append(df_y)
                
        if not dfs:
            return 50.0
            
        df = pd.concat(dfs, ignore_index=True)
        df.columns = df.columns.str.strip()
        
        code_col = "CFTC Contract Market Code" if "CFTC Contract Market Code" in df.columns else "CFTC_Contract_Market_Code"
        if code_col not in df.columns:
            return 50.0
            
        df[code_col] = df[code_col].astype(str).str.strip()
        df[code_col] = df[code_col].apply(lambda x: x.zfill(6) if x.isdigit() else x)
        
        symbol_code_std = str(symbol_code).strip().zfill(6)
        df_filtered = df[df[code_col] == symbol_code_std].copy()
        
        if df_filtered.empty:
            return 50.0
            
        date_col = "As of Date in Form YYYY-MM-DD" if "As of Date in Form YYYY-MM-DD" in df_filtered.columns else "As of Date in Form YYMMDD"
        if date_col == "As of Date in Form YYYY-MM-DD":
            df_filtered["parsed_date"] = pd.to_datetime(df_filtered[date_col], errors="coerce")
        else:
            df_filtered["parsed_date"] = pd.to_datetime(df_filtered[date_col], format="%y%m%d", errors="coerce")
            
        df_filtered = df_filtered.dropna(subset=["parsed_date"])
        df_filtered = df_filtered[df_filtered["parsed_date"] <= target_dt]
        if df_filtered.empty:
            return 50.0
            
        df_filtered = df_filtered.sort_values("parsed_date")
        # Keep last 156 observations (3 years of weekly reports)
        df_filtered = df_filtered.tail(156)
        if len(df_filtered) < 5:
            return 50.0
            
        long_col = "Noncommercial Positions-Long (All)"
        short_col = "Noncommercial Positions-Short (All)"
        
        df_filtered[long_col] = pd.to_numeric(df_filtered[long_col], errors="coerce").fillna(0.0)
        df_filtered[short_col] = pd.to_numeric(df_filtered[short_col], errors="coerce").fillna(0.0)
        
        df_filtered["net_pos"] = df_filtered[long_col] - df_filtered[short_col]
        
        net_positions = df_filtered["net_pos"].values
        current_net = net_positions[-1]
        
        # Calculate percentile rank
        count_less_or_equal = np.sum(net_positions <= current_net)
        percentile_rank = (count_less_or_equal / len(net_positions)) * 100.0
        
        return percentile_rank
    except Exception:
        return 50.0

def load_manual_cot():
    file_path = "manual_cot.json"
    if not os.path.exists(file_path):
        return {}
    try:
        with open(file_path, "r", encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return {}

def _live_cot_now(now=None):
    from cot_freshness import _aware
    instant = pd.Timestamp.now(tz="UTC") if now is None else now
    return pd.Timestamp(_aware(instant))


def _live_cot_result(now, status="UNAVAILABLE", reason="Keine COT-Daten verfügbar.", input_mode="automatic"):
    return {"percentile": None, "status": status, "reason": reason, "as_of": None,
            "sample_size": 0, "source": "CFTC Legacy Futures-only · Noncommercial",
            "fetched_at": None, "scheduled_release_at": None,
            "input_mode": input_mode, "checked_at": now.isoformat() if now is not None else None}


def _live_cot_number(value, *, percentile=False):
    if isinstance(value, (bool, np.bool_)):
        return None
    if isinstance(value, str):
        value = value.strip()
        pattern = r"[+-]?[0-9]+(?:[.,][0-9]+)?" if percentile else r"[+-]?[0-9]+"
        if not re.fullmatch(pattern, value):
            return None
        value = value.replace(",", ".")
    try:
        number = float(value)
        return number if np.isfinite(number) else None
    except (TypeError, ValueError, OverflowError):
        return None


def _live_cot_contract_code(value):
    if isinstance(value, str):
        text = value.strip()
        if text.isascii() and text.isdigit() and len(text) <= 6:
            return text.zfill(6)
        return None
    number = _live_cot_number(value)
    return str(int(number)).zfill(6) if number is not None and number.is_integer() and 0 <= number <= 999999 else None


def _live_cot_report_date(value, short_format=False):
    if short_format:
        if not isinstance(value, str):
            number = _live_cot_number(value)
            value = str(int(number)).zfill(6) if number is not None and number.is_integer() else ""
        text = value.strip()
        if len(text) != 6 or not text.isascii() or not text.isdigit():
            return pd.NaT
        return pd.to_datetime(text, format="%y%m%d", errors="coerce", utc=True)
    if isinstance(value, (datetime, pd.Timestamp)):
        parsed = pd.to_datetime(value, errors="coerce", utc=True)
        return parsed.normalize() if pd.notna(parsed) else pd.NaT
    if not isinstance(value, str) or len(value.strip()) != 10:
        return pd.NaT
    return pd.to_datetime(value.strip(), format="%Y-%m-%d", errors="coerce", utc=True)


def _live_cot_source_reference(value):
    from publication_guard import safe_manual_reference
    reference = value.strip() if isinstance(value, str) else None
    if not safe_manual_reference(reference):
        raise ValueError("Bitte einen öffentlichen HTTPS-Link ohne private Angaben, Zugangsdaten, Query oder Fragment verwenden.")
    return reference


def _live_cot_manual_details(entry, now):
    result = _live_cot_result(now, "INVALID", "Manueller COT-Eintrag ist ungültig.", "manual")
    result["source"] = "Manueller externer Kontext · nicht automatisch verifiziert"
    if not isinstance(entry, dict):
        return result
    percentile = _live_cot_number(entry.get("percentile"), percentile=True)
    if percentile is None or not 0 <= percentile <= 100:
        result["reason"] = "Manuelles Perzentil fehlt oder liegt nicht endlich zwischen 0 und 100."
        return result
    raw_date = entry.get("date")
    parsed_date = _live_cot_report_date(raw_date)
    if pd.isna(parsed_date) or not isinstance(raw_date, str) or parsed_date.strftime("%Y-%m-%d") != raw_date:
        result["reason"] = "Manuelles Berichtsdatum muss ein gültiges YYYY-MM-DD sein."
        return result
    age = (now.normalize() - parsed_date).days
    if age < 0:
        result["reason"] = "Manuelles Berichtsdatum liegt in der Zukunft."
        return result
    result["as_of"] = parsed_date.strftime("%Y-%m-%d")
    if age > 10:
        result.update(status="STALE", reason="Manuelles Berichtsdatum ist älter als zehn Kalendertage.")
        return result
    if "net_position" in entry:
        net = _live_cot_number(entry["net_position"])
        if net is None or not net.is_integer():
            result["reason"] = "Manuelle Netto-Kontrakte müssen eine endliche ganze Zahl sein."
            return result
    if "position" in entry and entry["position"] not in ("Bullish", "Bearish", "Neutral"):
        result["reason"] = "Manuelle Positionierung ist ungültig."
        return result
    try:
        reference = _live_cot_source_reference(entry.get("source_reference"))
    except ValueError:
        result["reason"] = "Manuelle Herkunft fehlt oder ist kein zulässiger HTTPS-Quellenlink."
        return result
    result.update(percentile=percentile, status="VALID",
                  reason="Manueller externer Kontext; Quelle und Perzentil nicht automatisch verifiziert.",
                  source=result["source"] + ": " + reference)
    return result


def parse_live_cot_frames(symbol_code, frames, now):
    """Validate live legacy-futures positioning without changing historical COT logic."""
    from datetime import timezone
    try:
        # Legacy offline frame callers supply naive UTC. The live boundary
        # validates explicit zoned clocks before this parser is reached.
        if isinstance(now, datetime) and now.tzinfo is None:
            now = now.replace(tzinfo=timezone.utc)
        if now is None:
            raise ValueError("Missing frame time")
        checked = _live_cot_now(now)
    except (TypeError, ValueError, OverflowError):
        return _live_cot_result(None, "INVALID", "COT-Prüfzeit ist ungültig.")
    result = _live_cot_result(checked)
    code = _live_cot_contract_code(symbol_code)
    if code is None:
        result.update(status="INVALID", reason="COT-Kontraktkennung ist ungültig.")
        return result
    result["contract_code"] = code
    selected_frames = []
    long_col, short_col = "Noncommercial Positions-Long (All)", "Noncommercial Positions-Short (All)"
    try:
        for frame in frames or []:
            if frame is None or isinstance(frame, pd.DataFrame) and frame.empty:
                continue
            if not isinstance(frame, pd.DataFrame):
                result.update(status="INVALID", reason="COT-Datenformat ist ungültig.")
                return result
            frame = frame.copy()
            frame.columns = frame.columns.astype(str).str.strip()
            if frame.columns.duplicated().any():
                result.update(status="INVALID", reason="COT-Spalten sind widersprüchlich oder doppelt.")
                return result
            code_col = next((column for column in ("CFTC Contract Market Code", "CFTC_Contract_Market_Code")
                             if column in frame.columns), None)
            if code_col is None:
                result.update(status="INVALID", reason="COT-Kontraktspalte fehlt.")
                return result
            code_aliases = [column for column in ("CFTC Contract Market Code", "CFTC_Contract_Market_Code")
                            if column in frame.columns]
            if len(code_aliases) == 2:
                first_codes, second_codes = [frame[column].map(_live_cot_contract_code) for column in code_aliases]
                relevant = (first_codes == code) | (second_codes == code)
                if (first_codes[relevant] != second_codes[relevant]).any():
                    result.update(status="INVALID", reason="COT-Kontraktspalten widersprechen sich.")
                    return result
            matching = frame[frame[code_col].map(_live_cot_contract_code) == code].copy()
            if matching.empty:
                continue
            from cot_context import market_name, matches_market_name
            expected_market = market_name(code)
            for column in ("Market and Exchange Names", "Market_and_Exchange_Names"):
                if expected_market and column in matching:
                    if not matching[column].map(lambda value: matches_market_name(value, expected_market)).all():
                        result.update(status="INVALID", reason="COT-Kontraktkennung und amtlicher Marktname widersprechen sich.")
                        return result
            date_col = next((column for column in ("As of Date in Form YYYY-MM-DD", "As of Date in Form YYMMDD")
                             if column in matching.columns), None)
            if date_col is None or long_col not in matching or short_col not in matching:
                result.update(status="INVALID", reason="COT-Berichtsdatum oder Long-/Short-Pflichtspalten fehlen.")
                return result
            dates = matching[date_col]
            if date_col.endswith("YYYY-MM-DD") and all(isinstance(d, str) and len(d) == 10 for d in dates):
                matching["as_of"] = pd.to_datetime(dates, format="%Y-%m-%d", errors="coerce", utc=True)
            else:
                matching["as_of"] = dates.map(
                    lambda value: _live_cot_report_date(value, date_col == "As of Date in Form YYMMDD"))
            if "As of Date in Form YYYY-MM-DD" in matching and "As of Date in Form YYMMDD" in matching:
                second_dates = matching["As of Date in Form YYMMDD"].map(
                    lambda value: _live_cot_report_date(value, True))
                if second_dates.isna().any() or (matching["as_of"] != second_dates).any():
                    result.update(status="INVALID", reason="COT-Berichtsdatumsspalten widersprechen sich.")
                    return result
            if matching["as_of"].isna().any():
                result.update(status="INVALID", reason="COT-Berichtsdatum ist nicht gültig auswertbar.")
                return result
            for original, alias, normalized in ((long_col, "NonComm_Positions_Long_All", "long"),
                                                (short_col, "NonComm_Positions_Short_All", "short")):
                matching[normalized] = matching[original].map(_live_cot_number)
                if alias in matching:
                    other = matching[alias].map(_live_cot_number)
                    if other.isna().any() or (matching[normalized] != other).any():
                        result.update(status="INVALID", reason="COT-Positionsspalten widersprechen sich.")
                        return result
                matching[normalized] = matching[normalized].map(
                    lambda value: value if pd.notna(value) and 0 <= value < 2**53 and float(value).is_integer() else np.nan)
            selected_frames.append(matching[["as_of", "long", "short"]])
        if not selected_frames:
            result["reason"] = "Für diesen COT-Kontrakt sind keine Berichte verfügbar."
            return result
        selected = pd.concat(selected_frames, ignore_index=True).sort_values("as_of")
        latest = selected["as_of"].max()
        age = (checked.normalize() - latest).days
        if age < 0:
            result.update(status="INVALID", reason="Der neueste COT-Bericht liegt in der Zukunft.")
            return result
        result["as_of"] = latest.strftime("%Y-%m-%d")
        if age > 10:
            result.update(status="STALE", reason="COT-Berichtsdatum ist älter als zehn Kalendertage.")
            return result
        if selected.loc[selected["as_of"] == latest, ["long", "short"]].isna().any().any():
            result.update(status="INVALID", reason="Neueste COT-Position ist fehlend oder keine zulässige Kontraktzahl.")
            return result
        duplicates = selected[selected.duplicated("as_of", keep=False)]
        if not duplicates.empty:
            if (duplicates[["long", "short"]].isna().any().any()
                    or duplicates.drop_duplicates().duplicated("as_of").any()):
                result.update(status="INVALID", reason="Widersprüchliche COT-Berichte für denselben Kontrakt und Berichtstag.")
                return result
        sample = selected.dropna(subset=["long", "short"]).drop_duplicates("as_of").tail(156)
        # From the first Monday of the twice-weekly schedule, Monday and
        # Wednesday are distinct series. Never roll Tuesday history into them.
        from cot_freshness import DUAL_AS_OF_START
        switch = pd.Timestamp(DUAL_AS_OF_START, tz="UTC")
        twice_weekly = latest >= switch
        if twice_weekly:
            if latest.weekday() not in (0, 2):
                result.update(status="INVALID", reason="COT-Stichtag passt nicht zum neuen Berichtsrhythmus.")
                return result
            sample = sample[(sample["as_of"] >= switch) &
                            (sample["as_of"].dt.day_of_week == latest.weekday())]
        result["sample_size"] = len(sample)
        if not twice_weekly and len(sample) < 5:
            result["reason"] = "Weniger als fünf gültige eindeutige COT-Berichte verfügbar."
            return result
        # Reports may shift by a day on holidays. Compare calendar weeks,
        # including across New Year, without bridging a missing report.
        weeks = [stamp.date() - timedelta(days=stamp.weekday()) for stamp in sample["as_of"]]
        if len(set(weeks)) != len(weeks):
            result.update(status="INVALID", reason="Mehrere COT-Stichtage in derselben Kalenderwoche.")
            return result
        net = sample["long"] - sample["short"]
        current = int(net.iloc[-1])
        adjacent = len(weeks) > 1 and weeks[-1] - weeks[-2] == timedelta(weeks=1)
        result.update(net_contracts=current,
                      long_change=int(sample["long"].iloc[-1]) - int(sample["long"].iloc[-2]) if adjacent else None,
                      short_change=int(sample["short"].iloc[-1]) - int(sample["short"].iloc[-2]) if adjacent else None,
                      weekly_change=current - int(net.iloc[-2]) if adjacent else None,
                      previous_as_of=sample["as_of"].iloc[-2].strftime("%Y-%m-%d") if adjacent else None,
                      missing_weeks=(weeks[-1] - weeks[0]).days // 7 + 1 - len(weeks),
                      percentile=float((net <= current).sum() / len(net) * 100.0) if len(net) >= 5 else None,
                      status="VALID", reason="Berichtsdatum zulässig; Veröffentlichungszeit nicht geprüft.")
        return result
    except Exception:
        result.update(status="INVALID", reason="COT-Daten konnten nicht gültig verarbeitet werden.")
        return result


from shared_snapshot import display_context


@display_context
def load_live_cot_context(revision):
    """Read a collector artifact; never contact CFTC from a UI instance."""
    from cot_reader import snapshot_reader
    reader = snapshot_reader()
    checked = _live_cot_now().to_pydatetime()
    if revision == "bundled":
        return reader.read_context(Path(__file__).with_name("cot_context.json"), now=checked)
    if not isinstance(revision, str) or re.fullmatch(r"[0-9a-f]{40}", revision) is None:
        return None
    import requests as github_http
    from shared_snapshot import _get, _decode, _time, _atomic, Limited, context_url
    cooldown = live_data.runtime_directory() / "cot-reader-cooldown.json"
    try:
        if cooldown.exists():
            state = _decode(cooldown.read_bytes())
            if set(state) != {"retry_after_at"} or _time(state["retry_after_at"]) > checked:
                return None
    except Exception:
        return None
    client = github_http.Session()
    client.trust_env = False
    client.auth = None
    client.headers.clear()
    client.headers.update({"User-Agent": "fx-cot-snapshot", "Accept": "application/json"})
    client.mount("https://", github_http.adapters.HTTPAdapter(max_retries=0))
    try:
        raw = _get(client, context_url(client, revision, "cot_context.json"), checked,
                   time.monotonic() + 20)
        return reader.decode_context(raw, now=checked)
    except Limited as error:
        try:
            cooldown.parent.mkdir(parents=True, exist_ok=True)
            _atomic(cooldown, {"retry_after_at": error.until.isoformat()})
        except Exception:
            pass
        return None
    except Exception:
        return None
    finally:
        client.close()


@display_context
def load_daily_reference(revision):
    from ecb_daily import pinned_bulletin
    return pinned_bulletin(revision, live_data.runtime_directory(), live_data.now_utc())


def collect_live_cot_context():
    """Called only by the existing locked central collector."""
    from cot_context import collect_context
    return collect_context(requests)


def _live_cot_inputs(now=None, *, export_view=None):
    """Use one end-of-read instant across all currencies. Explicit times are replays."""
    invalid = (None, [], {}, None)
    try:
        started = _live_cot_now(now)
    except (TypeError, ValueError, OverflowError):
        return invalid
    context, frames = None, []
    try:
        directory = live_data.selected_live_directory()
        if export_view is not None:
            export_view.before_read(directory)
        revision = directory.name if re.fullmatch(r"[0-9a-f]{40}", directory.name) else "bundled"
        context = load_live_cot_context(revision)
        if isinstance(context, dict) and context.get("records"):
            frame = pd.DataFrame(context["records"]).rename(columns={
                "code": "CFTC Contract Market Code", "as_of": "As of Date in Form YYYY-MM-DD",
                "long": "Noncommercial Positions-Long (All)",
                "short": "Noncommercial Positions-Short (All)"})
            frames.append(frame)
    except Exception:
        context = None
    try:
        central_done = _live_cot_now() if now is None else started
        if central_done < started:
            return invalid
    except (TypeError, ValueError, OverflowError):
        return invalid
    try:
        private = operator_is_authorized()
        manual = load_live_manual_cot() if private else {}
    except Exception:
        private = True
        manual = {"_store_error": True}
    if export_view is not None:
        export_view.bind_access(private, manual, operator_is_authorized, load_live_manual_cot)
    try:
        checked = _live_cot_now() if now is None else started
        if checked < central_done:
            return invalid
    except (TypeError, ValueError, OverflowError):
        return invalid
    return checked, frames, manual if isinstance(manual, dict) else {"_store_error": True}, context


def _live_cot_publication(result, context, now):
    """Require a recent current-file receipt matching the official release plan."""
    if result["status"] != "VALID" or result.get("input_mode") == "manual":
        return result
    try:
        from cot_freshness import parse_cftc_release_calendar, check_cot_freshness
        if not isinstance(context, dict) or context.get("last_error"):
            raise ValueError("COT_RECEIPT_UNAVAILABLE")
        from cot_context import _timestamp
        fetched = _timestamp(context["fetched_at"])
        if fetched > now.to_pydatetime() or _timestamp(context["calendar_checked_at"]) != fetched:
            raise ValueError("COT_CALENDAR_CHECK_DIFFERS_FROM_WEEKLY_RECEIPT")
        result["fetched_at"] = context["fetched_at"]
        calendar = parse_cftc_release_calendar(context["calendar_html"])
        if not calendar.covers_cadence(now.to_pydatetime()):
            raise ValueError("COT_CALENDAR_CADENCE_UNCONFIRMED")
        if result.get("contract_code") not in context["weekly_codes"]:
            raise ValueError("COT_CONTRACT_NOT_IN_CURRENT_REPORT")
        if result["as_of"] != context["weekly_as_of"]:
            raise ValueError("COT_HISTORY_DIFFERS_FROM_CURRENT_REPORT")
        check = check_cot_freshness(result["as_of"], calendar,
                                    now=now.to_pydatetime(), fetched_at=fetched)
        result["scheduled_release_at"] = check.get("scheduled_release_at")
        result["_cot_next"] = check.get("next_scheduled_release_at")
        if check["status"] != "MATCHES_SCHEDULE":
            result.update(percentile=None,
                          status="STALE" if check["status"] == "STALE" else "UNAVAILABLE",
                          reason=("COT-Bericht oder letzte erfolgreiche amtliche Prüfung ist überfällig."
                                  if check["status"] == "STALE" else
                                  "CFTC-Kalender, Berichtsdatum oder Abrufzeit nicht gültig bestätigt."))
        else:
            result["reason"] = "Mit erwartetem planmäßigem CFTC-Bericht abgeglichen. Tatsächliche Veröffentlichungszeit unbekannt."
            if result["percentile"] is None:
                result["reason"] += " Für ein Perzentil fehlen noch vergleichbare Stichtage am selben Wochentag."
                sample = result.get("sample_size")
                if type(sample) is int and 0 <= sample < 5:
                    result["reason"] += f" Bisher liegen {sample} von 5 benötigten Berichten vor."
    except Exception:
        result.update(percentile=None, status="UNAVAILABLE",
                      reason="Aktueller amtlicher COT-Bericht oder Veröffentlichungskalender nicht geprüft.")
    return result


def _live_cot_select(curr, frames, manual, now, context=None):
    if curr not in ("USD", "EUR", "GBP", "JPY", "CHF", "CAD", "AUD", "NZD"):
        return _live_cot_result(now, "INVALID", "Währung ist nicht für den COT-Kontext vorgesehen.")
    rejected = None
    manual_result = None
    store_error = bool(manual.get("_store_error"))
    if store_error:
        rejected = "Manuelle COT-Ablage ist nicht lesbar oder ungültig; manuelle Werte werden nicht verwendet."
    elif curr in manual:
        manual_result = _live_cot_manual_details(manual[curr], now)
        if manual_result["status"] == "VALID":
            return manual_result
        rejected = manual_result["reason"]
    code = LIVE_COT_SYMBOLS.get(curr)
    if code:
        result = _live_cot_publication(parse_live_cot_frames(code, frames, now), context, now)
        if isinstance(context, dict) and context.get("last_error") == "COT_CALENDAR_INVALID":
            result.update(status="UNAVAILABLE", percentile=None,
                          reason="Der CFTC-Terminplan ist noch nicht bestätigt. Alte Positionen bleiben gesperrt.")
        if isinstance(context, dict) and context.get("last_error") == "COT_WEEKLY_NOT_CURRENT":
            result.update(status="UNAVAILABLE", percentile=None,
                          reason="Der Stichtag der CFTC-Datei passt noch nicht zum angekündigten Bericht.")
        if isinstance(context, dict) and context.get("last_error") == "COT_WEEKLY_INVALID":
            result.update(status="UNAVAILABLE", percentile=None,
                          reason="Die wöchentliche CFTC-Datei hat die Datenprüfung nicht bestanden.")
        if result["status"] != "VALID":
            for key in ("net_contracts", "weekly_change", "long_change", "short_change", "previous_as_of", "missing_weeks"):
                result.pop(key, None)
    else:
        result = _live_cot_result(now, reason="Keine automatische COT-Kontraktzuordnung für diese Währung.")
        result["source"] = "Keine automatische COT-Quelle zugeordnet"
    if rejected:
        if manual_result is not None and result["status"] == "UNAVAILABLE":
            manual_result["reason"] = "Manueller Eintrag abgelehnt: " + rejected + " Keine gültigen amtlichen Ersatzdaten. " + result["reason"]
            return manual_result
        prefix = ("Warnung: " if store_error else "Manueller Eintrag abgelehnt: ") + rejected
        result["reason"] = prefix + (" Amtlicher Abruf verwendet. " if result["status"] == "VALID" else " ") + result["reason"]
    return result


def get_live_cot_details(curr, now=None):
    checked, frames, manual, context = _live_cot_inputs(now)
    if checked is None:
        return _live_cot_result(None, "INVALID", "COT-Prüfzeit ist ungültig.")
    return _live_cot_select(curr, frames, manual, checked, context)


def get_live_cot_rows(now=None):
    """Build one shared eight-currency view after the central and manual reads."""
    from cot_export import View, percentile_text
    rows = View()
    checked, frames, manual, context = _live_cot_inputs(now, export_view=rows)
    for curr in ("USD", "EUR", "GBP", "JPY", "CHF", "CAD", "AUD", "NZD"):
        details = (_live_cot_select(curr, frames, manual, checked, context) if checked is not None
                   else _live_cot_result(None, "INVALID", "COT-Prüfzeit ist ungültig."))
        percentile = details["percentile"]
        net = details.get("net_contracts")
        change = details.get("weekly_change")
        status = {"VALID": "Berichtsdatum zulässig", "STALE": "Veraltet", "INVALID": "Ungültig",
                  "UNAVAILABLE": "Nicht verfügbar"}[details["status"]]
        reason = details["reason"]
        if details.get("missing_weeks"):
            reason += f" Fehlende Wochen in der Stichprobe: {details['missing_weeks']}."
        if net is not None and change is None:
            reason += " Kein gültiger Bericht für die Vorwoche am vergleichbaren Stichtag."
        if details["input_mode"] == "manual" and details["status"] == "VALID":
            reason += " Aus der manuellen Angabe werden keine amtlichen Kontraktzahlen oder Wochenänderungen abgeleitet."
        rows.append(dict(details, currency=curr, **{
            "Währung": curr, "Perzentil": percentile_text(percentile, details["input_mode"]),
            "Bericht (As-of)": details["as_of"] or "N/A",
            "Netto (Kontrakte)": str(net) if net is not None else "N/A",
            "Änderung zur Vorwoche": ("N/A" if change is None else format(change, "+d") if change else "0"),
            "Vorwoche (As-of)": details.get("previous_as_of") or "N/A",
            "Stichprobe": ("Manuell" if details["input_mode"] == "manual" else
                           "N/A" if details["status"] != "VALID" and not details.get("sample_size")
                           else str(details["sample_size"])),
            "Planmäßiger Termin": details.get("scheduled_release_at") or "N/A",
            "Amtlicher Abruf": details.get("fetched_at") or "N/A",
            "Quelle": ("Manueller externer Kontext · nicht automatisch verifiziert"
                       if details["input_mode"] == "manual" else details["source"]),
            "Status / Warnung": status + " · " + reason}))
    return rows


def _live_cot_reject_json_constant(value):
    raise ValueError("Ungültige JSON-Zahl.")


def _live_cot_json_object(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("Doppelte JSON-Schlüssel.")
        result[key] = value
    return result


def _live_cot_store_path():
    """The tracked legacy file is read-only and never a write destination."""
    for path in (".manual_cot.private.json", "manual_cot.json"):
        if os.path.islink(path):
            raise ValueError("Manuelle COT-Ablage ist nicht verfügbar.")
        if os.path.exists(path):
            return path
    return ".manual_cot.private.json"


def load_live_manual_cot():
    """Only operators may load manual data, including any legacy fallback."""
    if not operator_is_authorized():
        return {}
    file_path = _live_cot_store_path()
    if not os.path.exists(file_path):
        return {}
    message = "Manuelle COT-Ablage ist nicht lesbar oder ungültig."
    try:
        with open(file_path, "r", encoding="utf-8") as source:
            data = json.load(source, parse_constant=_live_cot_reject_json_constant,
                             object_pairs_hook=_live_cot_json_object)
    except (OSError, ValueError):
        raise ValueError(message) from None
    if not isinstance(data, dict):
        raise ValueError(message)
    return data


def save_manual_cot_entry(curr, position, net_pos, percentile, date_str, source_reference=None):
    if not operator_is_authorized():
        raise PermissionError("OPERATOR_ACCESS_REQUIRED")
    if curr not in ("USD", "EUR", "GBP", "JPY", "CHF", "CAD", "AUD", "NZD") or position not in ("Bullish", "Bearish", "Neutral"):
        raise ValueError("Währung oder Positionierung ist ungültig.")
    net = _live_cot_number(net_pos)
    if net is None or not net.is_integer():
        raise ValueError("Netto-Kontrakte müssen eine endliche ganze Zahl sein.")
    reference = _live_cot_source_reference(source_reference)
    entry = {"position": position, "net_position": int(net), "percentile": percentile,
             "date": date_str, "source_reference": reference}
    checked = _live_cot_manual_details(entry, _live_cot_now())
    if checked["status"] != "VALID":
        raise ValueError(checked["reason"])
    entry["percentile"] = checked["percentile"]
    file_path = ".manual_cot.private.json"
    existing_path = _live_cot_store_path()
    if os.path.exists(existing_path):
        try:
            with open(existing_path, "r", encoding="utf-8") as existing:
                cot_data = json.load(existing, parse_constant=_live_cot_reject_json_constant,
                                     object_pairs_hook=_live_cot_json_object)
        except (OSError, ValueError):
            raise ValueError("Bestehende COT-Datei ist nicht lesbar oder ungültig; sie bleibt unverändert.") from None
        if not isinstance(cot_data, dict):
            raise ValueError("Bestehende COT-Datei hat kein gültiges Objektformat; sie bleibt unverändert.")
    else:
        cot_data = {}
    cot_data[curr] = entry
    temporary_path = None
    try:
        import tempfile
        serialized = json.dumps(cot_data, indent=4, allow_nan=False)
        with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=os.path.dirname(os.path.abspath(file_path)),
                                         prefix=".manual_cot.", suffix=".tmp", delete=False) as temporary:
            temporary_path = temporary.name
            temporary.write(serialized)
            temporary.flush()
            os.fsync(temporary.fileno())
        os.replace(temporary_path, file_path)
    except (OSError, TypeError, ValueError):
        raise ValueError("COT-Eintrag konnte nicht gespeichert werden; bestehende Daten bleiben unverändert.") from None
    finally:
        if temporary_path is not None:
            try:
                os.remove(temporary_path)
            except OSError:
                pass

def check_demo_active():
    """Compatibility for the frozen historical COT routine. Never use simulated data."""
    return False


def get_latest_cot_percentile(curr, target_date=None):
    # Check manual COT input first
    manual_data = load_manual_cot()
    if curr in manual_data:
        entry = manual_data[curr]
        return float(entry.get("percentile", 50.0))
        
    if not target_date:
        target_date = datetime.now().strftime("%Y-%m-%d")
    code = COT_SYMBOLS.get(curr)
    if not code:
        return None
        
    val = get_cot_signal(code, target_date)
    if val == 50.0 and not check_demo_active():
        return None
    return val

# ----------------- UI RENDERERS -----------------
def render_bias_box(signal_val, base_curr, quote_curr, base_total_score, quote_total_score, sig):
    """Renders the Divergence Trading Bias banner with dynamic G8 quantitative signaling."""
    from dashboard_ui import signed_score
    sig_val_str = signed_score(signal_val, missing="N/A")
    if sig == "INSUFFICIENT DATA" or sig_val_str == "N/A":
        sig_val_str = "N/A"
        bg_color = "rgba(132, 142, 156, 0.05)"
        border_color = "var(--fx-muted)"
        text_color = "var(--fx-muted)"
        title = f"INSUFFICIENT FUNDAMENTAL DATA ({base_curr}/{quote_curr})"
        desc = f"Paar-Signale erfordern 100% CORE-Abdeckung bei beiden Währungen ({base_curr} und {quote_curr}). Mindestens eine Seite ist unvollständig; das Signal bleibt gesperrt."
        badge = "INSUFFICIENT DATA"
    elif sig == "SB":
        bg_color = "rgba(16, 185, 129, 0.08)"
        border_color = "var(--fx-good)"
        text_color = "var(--fx-good)"
        title = f"STARKER BUY-BIAS (STRONG BUY für {base_curr}/{quote_curr})"
        desc = f"Die makroökonomische Divergenz spricht deutlich für den {base_curr} (Signal-Wert: {sig_val_str}). Suche primär nach bullishen Einstiegen (SMC / FVG) im Chart."
        badge = "STRONG BUY"
    elif sig == "MB":
        bg_color = "rgba(226, 177, 60, 0.05)"
        border_color = "var(--fx-amber)"
        text_color = "var(--fx-amber)"
        title = f"MITTLERER BUY-BIAS (MID BUY für {base_curr}/{quote_curr})"
        desc = f"Milder fundamentaler Vorteil für {base_curr} (Signal-Wert: {sig_val_str}). Nutze charttechnische Bestätigung vor Einstiegen."
        badge = "MID BUY"
    elif sig == "NT":
        bg_color = "rgba(132, 142, 156, 0.05)"
        border_color = "var(--fx-muted)"
        text_color = "var(--fx-muted)"
        title = f"NEUTRAL / NO TRADE ({base_curr}/{quote_curr})"
        desc = f"Keine signifikante fundamentale Divergenz zwischen {base_curr} und {quote_curr} (Signal-Wert: {sig_val_str}). Seitwärtsbewegung wahrscheinlich. Neutraler Bias."
        badge = "NEUTRAL"
    elif sig == "MS":
        bg_color = "rgba(226, 177, 60, 0.05)"
        border_color = "var(--fx-amber)"
        text_color = "var(--fx-amber)"
        title = f"MITTLERER SELL-BIAS (MID SELL für {base_curr}/{quote_curr})"
        desc = f"Milder fundamentaler Vorteil für {quote_curr} (Signal-Wert: {sig_val_str}). Suche nach charttechnischen Bestätigungen für Short-Setups."
        badge = "MID SELL"
    elif sig == "SS":
        bg_color = "rgba(16, 185, 129, 0.08)"
        border_color = "var(--fx-good)"
        text_color = "var(--fx-good)"
        title = f"STARKER SELL-BIAS (STRONG SELL für {base_curr}/{quote_curr})"
        desc = f"Die makroökonomische Divergenz spricht deutlich für den {quote_curr} (Signal-Wert: {sig_val_str}). Suche primär nach bearishen Einstiegen im Chart."
        badge = "STRONG SELL"
    else:
        bg_color = "rgba(132, 142, 156, 0.05)"
        border_color = "var(--fx-muted)"
        text_color = "var(--fx-muted)"
        sig_val_str = "N/A"
        title = "BERECHNUNGSFEHLER"
        desc = "Unzureichende Daten zur Bestimmung des Biases."
        badge = "ERR"

    html_content = f"""
    <div class="fx-bias" style="
        background-color: var(--fx-surface);
        border: 1px solid {border_color};
        border-radius: 4px;
        padding: 20px 24px;
        margin: 10px 0 0px 0;
    ">
        <div style="display: flex; justify-content: space-between; align-items: center; margin-bottom: 10px;">
            <span style="
                font-size: 0.75rem;
                font-weight: 600;
                text-transform: uppercase;
                letter-spacing: 1.2px;
                color: var(--fx-muted);
            ">{base_curr}/{quote_curr} Fundamental-Signal: {sig_val_str}</span>
            <span style="
                background-color: color-mix(in srgb, {border_color} 10%, transparent);
                color: {text_color};
                border: 1px solid {border_color};
                font-weight: 500;
                font-size: 0.7rem;
                padding: 2px 10px;
                border-radius: 4px;
                text-transform: uppercase;
            ">{badge}</span>
        </div>
        <h2 style="
            color: {text_color};
            margin: 0 0 6px 0;
            font-size: 1.5rem;
            font-weight: 600;
            letter-spacing: -0.3px;
        ">{title}</h2>
        <p style="
            color: var(--fx-muted);
            margin: 0;
            font-size: 0.95rem;
            line-height: 1.45;
        ">{desc}</p>
    </div>
    """
    st.markdown("".join(line.strip() for line in html_content.splitlines()), unsafe_allow_html=True)

def format_score(value, digits=1):
    from dashboard_ui import signed_score
    return signed_score(finite_number(value), digits=digits, missing="N/A")


def currency_coverage_caption(details):
    coverage = finite_number(details.get("_completeness")) if isinstance(details, dict) else None
    if coverage is None or not 0 <= coverage <= 100:
        return "CORE-Abdeckung ungeprüft."
    label = f"Geprüft sind {coverage:g} % des CORE-Gewichts. "
    if coverage < 50:
        return label + "Für einen Einzel-Score sind mindestens 50 % erforderlich."
    if coverage < 100:
        return label + "Einzel-Score ab 50 %. Für ein Paar-Signal müssen beide Währungen 100 % erreichen."
    return label + "Ein Paar-Signal erfordert 100 % auf beiden Seiten."


def currency_snapshot_history_row(snapshot_id, snapshot):
    """Display saved currency provenance without requalifying or modifying it."""
    snapshot = snapshot if isinstance(snapshot, dict) else {}
    meta = snapshot.get("metadata")
    meta = meta if isinstance(meta, dict) else {}
    factors = snapshot.get("factors")
    if not isinstance(factors, dict) or not factors:
        factors = snapshot.get("factor_scores")
    factors = factors if isinstance(factors, dict) else {}

    def text(value):
        return value.strip() if isinstance(value, str) and value.strip() else "Unbekannt"

    quality = finite_number(snapshot.get("data_quality"))
    quality = quality if quality is not None and 0 <= quality <= 100 else None
    missing = snapshot.get("missing_factors")
    missing_known = isinstance(missing, list) and all(
        isinstance(factor, str) and factor.strip() for factor in missing)
    observations = snapshot.get("observations")
    observations = observations if isinstance(observations, dict) else {}
    reasons = []
    if missing_known:
        for factor in missing:
            observation = observations.get(factor)
            reason = observation.get("_display_status") if isinstance(observation, dict) else None
            reasons.append(f"{factor}: {text(reason) if reason else 'Grund nicht gespeichert'}")

    from dashboard_ui import signed_score
    score = snapshot.get("core_score") if "core_score" in snapshot else snapshot.get("score")
    estimates = snapshot.get("provisional_factors")
    known_estimates = [factor for factor in ("Inflation", "Arbeitsmarkt", "GDP")
                       if isinstance(estimates, list) and factor in estimates]
    row = {
        "Snapshot ID": snapshot_id,
        "Datum": text(meta.get("date") or snapshot.get("date")),
        "Währung": text(meta.get("currency") or snapshot.get("currency")),
        "BASE CORE": signed_score(finite_number(score), missing="N/A"),
        "CORE-Abdeckung (gespeichert)": f"{quality:g}%" if quality is not None else "Unbekannt",
        "Einzelstatus (gespeichert)": text(snapshot.get("core_status")),
        "Amtlich vorläufig": ", ".join(known_estimates) or (
            "Keine Kennzeichnung" if estimates == [] else "Unbekannt"),
        "Fehlende Faktoren": ", ".join(missing) if missing_known and missing else "Keine laut Aufzeichnung" if missing_known else "Unbekannt",
        "Sperrhinweise (gespeichert)": "; ".join(reasons) if reasons else "Keine laut Aufzeichnung" if missing_known else "Unbekannt",
        "Modellversion": text(snapshot.get("model_version") or meta.get("model_version")),
        "Collectorabschluss (gespeichert)": text(snapshot.get("collector_completed_at")),
        "Freigabeprüfung (gespeichert)": text(snapshot.get("eligibility_checked_at")),
        "Regime": "Context nicht geprüft" if snapshot.get("regime") == "Context nicht geprüft" else "Unbekannt",
    }
    for factor, weight in (("Geldpolitik", 35), ("Inflation", 20),
                           ("Arbeitsmarkt", 20), ("PMI", 20), ("GDP", 5)):
        row[f"{factor} ({weight}%)"] = signed_score(finite_number(factors.get(factor)), missing="N/A")
    from history_analysis import archived_inflation_time
    supplemental_check = archived_inflation_time(snapshot)
    row["Inflationsprüfung aus Altbestand (UTC)"] = (
        supplemental_check.isoformat() if supplemental_check is not None else "—")
    return row


def render_metric_card(title, val_str, source_text, is_live):
    live_class = "source-tag-live" if is_live else ""
    card_html = f"""
    <div class="metric-card-custom">
        <span class="metric-label">{title}</span>
        <div class="metric-value">{val_str}</div>
        <div class="source-tag {live_class}">Quelle: {source_text}</div>
    </div>
    """
    st.markdown(card_html, unsafe_allow_html=True)

def render_articles_grid(articles_list):
    if not articles_list:
        st.info("Keine Artikel in dieser Kategorie vorhanden.")
        return
        
    cols = st.columns(3)
    for idx, art in enumerate(articles_list):
        col_idx = idx % 3
        with cols[col_idx]:
            # Prepare pubdate
            pub_date_str = ""
            if art['publishedAt']:
                try:
                    dt = pd.to_datetime(art['publishedAt'])
                    pub_date_str = dt.strftime('%d.%m.%Y %H:%M')
                except:
                    pub_date_str = str(art['publishedAt'])
            
            # Image tag
            fallback_img = "https://images.unsplash.com/photo-1611974789855-9c2a0a7236a3?w=500&auto=format&fit=crop&q=80"
            img_html = ""
            if art.get('urlToImage'):
                img_html = f'<img src="{art["urlToImage"]}" referrerpolicy="no-referrer" onerror="this.onerror=null; this.src=\'{fallback_img}\';" style="width:100%; height:130px; object-fit:cover; border-radius:6px; margin-bottom:10px; border: 1px solid var(--fx-line);">'
            else:
                img_html = f'<div style="width:100%; height:130px; background-color:var(--fx-surface); border-radius:6px; margin-bottom:10px; display:flex; justify-content:center; align-items:center; border: 1px solid var(--fx-line);"><span style="font-size:1rem;">News</span></div>'
                
            desc_str = art.get('description', '')
            if not desc_str:
                desc_str = "Keine Kurzbeschreibung verfügbar. Bitte folge dem Link, um den vollständigen Artikel zu lesen."
            if len(desc_str) > 200:
                desc_str = desc_str[:197] + "..."
                
            st.markdown(f"""
            <div class="news-card">
                <div>
                    {img_html}
                    <a class="news-title" href="{art['url']}" target="_blank">{art['title']}</a>
                    <div class="news-meta">Quelle: <strong>{art['source']}</strong> | {pub_date_str}</div>
                    <p class="news-desc">{desc_str}</p>
                </div>
                <div style="border-top:1px solid var(--fx-line); padding-top:8px; margin-top:8px; display:flex; justify-content:space-between; align-items:center;">
                    <span style="font-size:0.68rem; color:var(--fx-muted); background-color:var(--fx-line); padding:2px 6px; border-radius:3px;">{art.get('api', 'News')}</span>
                    <a href="{art['url']}" target="_blank" style="font-size:0.75rem; color:var(--fx-text); text-decoration:none; font-weight:600;">Lesen ↗</a>
                </div>
            </div>
            """, unsafe_allow_html=True)


def pair_core_is_complete(details):
    """V2.8: five complete factors AND current collector validation."""
    from live_data import checked_coverage
    return checked_coverage(details) == 100 and details.get("_live_checked") is True


def get_pair_signal_and_badge(base, quote, model_weights=None):
    """
    Canonical pair fundamental divergence function based strictly on BASE CORE.
    divergence = base_core_score - quote_core_score
    
    Thresholds:
    >= +50.0        => STRONG BUY (SB)
    +20.0 to <+50.0 => MID BUY (MB)
    >-20.0 to <+20.0 => NEUTRAL (NT)
    >-50.0 to <=-20.0 => MID SELL (MS)
    <= -50.0        => STRONG SELL (SS)
    """
    if use_live_core_cache():
        # A pair must use one collector dataset and one eligibility timestamp.
        # Separate currency reads can straddle an atomic collector replacement.
        dataset = live_data.load()
        checked_now = live_data.now_utc()
        b_details = live_data.details(base, now=checked_now, data=dataset)
        q_details = live_data.details(quote, now=checked_now, data=dataset)
        if not pair_core_is_complete(b_details) or not pair_core_is_complete(q_details):
            return "INSUFFICIENT FUNDAMENTAL DATA", "#8b949e", None, "INSUFFICIENT DATA"
        total_weight = sum(CORE_FACTOR_WEIGHTS.values())
        b_core, q_core = [sum(details[factor] * weight for factor, weight in CORE_FACTOR_WEIGHTS.items()) / total_weight
                          for details in (b_details, q_details)]
    elif model_weights is not None:
        _, _, b_core, _, b_details = compute_currency_professional_score_and_regime_custom(base, model_weights)
        _, _, q_core, _, q_details = compute_currency_professional_score_and_regime_custom(quote, model_weights)
    else:
        _, _, b_core, _, b_details = compute_currency_professional_score_and_regime(base)
        _, _, q_core, _, q_details = compute_currency_professional_score_and_regime(quote)
    
    if finite_number(b_core) is None or finite_number(q_core) is None or not pair_core_is_complete(b_details) or not pair_core_is_complete(q_details):
        return "INSUFFICIENT FUNDAMENTAL DATA", "#8b949e", None, "INSUFFICIENT DATA"
        
    divergence = float(b_core - q_core)
    
    if divergence >= 50.0:
        s = "SB"
        b = "STRONG BUY"
        c = "#10b981"
    elif 20.0 <= divergence < 50.0:
        s = "MB"
        b = "MID BUY"
        c = "#34d399"
    elif -20.0 < divergence < 20.0:
        s = "NT"
        b = "NEUTRAL"
        c = "#8b949e"
    elif -50.0 < divergence <= -20.0:
        s = "MS"
        b = "MID SELL"
        c = "#f87171"
    else:
        s = "SS"
        b = "STRONG SELL"
        c = "#ef4444"
        
    return b, c, divergence, s

def get_historical_indicator_values(series_id, dt_str, fred_key):
    try:
        val_now, _, _ = get_fred_data_historical(series_id, dt_str, fred_key)
        dt_1m = (pd.to_datetime(dt_str) - timedelta(days=30)).strftime("%Y-%m-%d")
        val_1m, _, _ = get_fred_data_historical(series_id, dt_1m, fred_key)
        dt_3m = (pd.to_datetime(dt_str) - timedelta(days=90)).strftime("%Y-%m-%d")
        val_3m, _, _ = get_fred_data_historical(series_id, dt_3m, fred_key)
        dt_6m = (pd.to_datetime(dt_str) - timedelta(days=180)).strftime("%Y-%m-%d")
        val_6m, _, _ = get_fred_data_historical(series_id, dt_6m, fred_key)
        return val_now, val_1m, val_3m, val_6m
    except Exception:
        return None, None, None, None

# ----------------- 3. SIDEBAR CONFIGURATION -----------------
invalid_pair = False
base_curr = "USD"
quote_curr = "EUR"
selected_pair = "USD/EUR"
cot_live_rows = None

if not getattr(st, "_mock_mode", False):
    with st.sidebar:
        st.title("Analyse-Einstellungen")
        st.markdown("### Währungspaar")
        choices = list(CURRENCIES)
        for side, default in (("base", "USD"), ("quote", "EUR")):
            key = "sidebar_" + side
            if st.session_state.get(key) not in choices:
                preferred = st.query_params.get("fx_" + side)
                st.session_state[key] = preferred if preferred in choices else default

        def sync_pair_side(source, target):
            st.session_state[target] = st.session_state[source]

        base_curr = st.selectbox("Basiswährung (Base)", choices, key="sidebar_base",
                                 on_change=sync_pair_side, args=("sidebar_base", "pair_div_base"))
        quote_curr = st.selectbox("Quote-Währung (Quote)", choices, key="sidebar_quote",
                                  on_change=sync_pair_side, args=("sidebar_quote", "pair_div_quote"))
        selected_pair = f"{base_curr}/{quote_curr}"
        
        invalid_pair = (base_curr == quote_curr)
        if invalid_pair:
            st.error('Basis- und Quote-Währung dürfen nicht identisch sein.')
            
        with st.expander('Betreiberzugang', expanded=False):
            from operator_access import configured
            if operator_is_authorized():
                st.caption("Als Betreiber angemeldet")
                st.button("Abmelden", key="operator_logout", on_click=logout_operator)
            elif configured(load_api_key("DASHBOARD_OPERATOR_PASSWORD")):
                with st.form("operator_login", clear_on_submit=True):
                    st.text_input("Betreiber-Passwort", type="password", key="operator_password")
                    st.form_submit_button("Anmelden", key="operator_login_submit", on_click=submit_operator_login)
                if st.session_state.pop("_operator_denied", False):
                    st.error("Anmeldung fehlgeschlagen.")
            else:
                st.caption("Bearbeitungsfunktionen sind gesperrt. Betreiberzugang ist nicht eingerichtet.")
        st.button('System-Cache leeren', on_click=clear_operator_cache, disabled=not operator_is_authorized())

        st.markdown("---")
        st.markdown("### Verifizierte Leitzinsen")
        st.caption("Automatisch verifizierte Leitzinssätze (Official Central-Bank Sources):")
        
        import fx_csv_transfer as policy_csv
        policy_generation = policy_csv.receipt()
        rates_obj = get_all_verified_policy_rates()
        policy_views = {}
        table_rows = []
        for c in ["USD", "EUR", "GBP", "JPY", "CHF", "CAD", "AUD", "NZD"]:
            pol = rates_obj.get(c, {})
            if use_live_core_cache():
                pol = _policy_official_display(c, pol)
                policy_views[c] = pol
            last_rate = pol.get("last_verified_rate", pol.get("rate"))
            r_val = pol.get("rate")
            p_val = pol.get("previous_rate", r_val)
            stat = pol.get("verification_status", "🔴 OFFICIAL SOURCE UNAVAILABLE")
            table_rows.append({
                "Currency": c,
                "Central Bank": pol.get("central_bank", "Central Bank"),
                "Policy Instrument": pol.get("instrument", "Policy Rate"),
                ("Aktueller Live-Zins" if use_live_core_cache() else "Rate (siehe Status)"): format_policy_rate(r_val),
                "Zuletzt belegte Rate": format_policy_rate(last_rate),
                "Previous Rate": format_policy_rate(p_val),
                "Rate Effective": pol.get("rate_effective_date", "N/A"),
                "Last Decision": pol.get("last_policy_decision_date", "N/A"),
                "Verification Status": stat,
                "Last Verified": pol.get("verified_at", "N/A"),
                "Source": pol.get("primary_source", "Central Bank"),
                "Leitzinsstatus": pol.get("live_status", stat)
            })
        if hasattr(policy_csv, "bind_policy"):
            policy_csv.bind_policy(policy_views, live_data.now_utc(), policy_generation)
        # The sidebar already has guarded downloads before the 30 s timer below.
        if hasattr(policy_csv, "start_live_view"):
            policy_csv.start_live_view()
        render_table(st, pd.DataFrame(table_rows), hide_index=True, title='Verifizierte Leitzinsen', key="fx_table_policy", defer_download=operator_is_authorized(), display_columns=(0, 3, 11))

        if st.button('Gemeinsamen Datensatz neu anzeigen'):
            st.rerun()
        st.caption("Offizielle Leitzinsen werden ausschließlich vom zentralen Collector geprüft. Die gemeinsame Ablage wird höchstens alle fünf Minuten abgerufen.")

        with st.expander('Manuelle Leitzinsansicht', expanded=False):
            st.caption("Nur für das Zinsdiagramm dieser Sitzung. Die amtliche Tabelle, ihr CSV-Export "
                       "und der Live-CORE verwenden weiterhin die zentral geprüften Daten.")
            emergency_on = st.checkbox("Manuelle Eingaben aktivieren", value=False,
                                       key="emergency_manual_rates_override", disabled=not operator_is_authorized())
            if emergency_on and operator_is_authorized():
                st.caption("Leere Felder behalten den amtlichen Status. Für einen Nullzins ausdrücklich 0 eingeben.")
                for code in ("EUR", "USD", "GBP", "JPY", "CHF", "CAD", "AUD", "NZD"):
                    bank = POLICY_RATE_DEFINITIONS[code]["central_bank"]
                    st.number_input(f"{bank} ({code}) %", min_value=-5.0 if code in ("JPY", "CHF") else 0.0,
                                    max_value=15.0, key=f"manual_rate_{code}", value=None, step=0.05,
                                    placeholder="Keine manuelle Eingabe")

        with st.expander('COT-Status', expanded=False):
            cot_live_rows = get_live_cot_rows()
            usable_count = sum(row["status"] == "VALID" for row in cot_live_rows)
            st.write(f"**Berichtsdatum zulässig:** {usable_count}/8 Währungen")
            st.caption("As-of ist der Positionsstichtag. Die CFTC nennt den planmäßigen Termin. Die tatsächliche Veröffentlichungszeit ist unbekannt. Netto und Abruf stehen in den Details. Ein Perzentil erfordert mindestens fünf vergleichbare Berichte.")
            render_table(st, pd.DataFrame(cot_live_rows)[[
                "Währung", "Perzentil", "Bericht (As-of)", "Stichprobe", "Planmäßiger Termin", "Amtlicher Abruf", "Quelle", "Status / Warnung",
                "Netto (Kontrakte)", "Änderung zur Vorwoche", "Vorwoche (As-of)"]], hide_index=True, title='COT-Status', key="fx_table_cot_sidebar", cot_rows=cot_live_rows, defer_download=operator_is_authorized(), display_columns=(0, 1, 7))
    
        if operator_is_authorized():
            with st.expander('API-Konfiguration', expanded=False):
                st.caption("Schlüssel vorhanden bedeutet nur konfiguriert. Verbindung, Nutzungsrechte und verbleibendes Kontingent werden damit nicht bestätigt.")
                for key_name, configured in (
                    ("FRED_API_KEY", FRED_KEY),
                    ("ESTAT_APP_ID", ESTAT_APP_ID),
                ):
                    st.write(f"{key_name}: {'Konfiguriert, Verbindung ungeprüft' if configured else 'Nicht konfiguriert'}")
                st.write("EODHD · Abruf deaktiviert. Kostenloser Zugriff auf die benötigten Reihen ist nicht belegt.")

            with st.expander("Zugangsdaten sicher hinterlegen", expanded=False):
                st.caption("Für die Anzeige der geprüften Daten braucht der Browser keine API-Schlüssel. "
                           "Zugangsdaten für die Datensammlung gehören in die geschützte Konfiguration des Collectors. "
                           "Zugangsdaten für die App nur lokal in .env oder in Streamlit Secrets speichern.")
            
        st.caption("Automatische Nachrichtenabfragen sind deaktiviert. Amtliche Termine stehen im Kalender.")
    
    # ----------------- 5. HEADER SECTION -----------------
    render_header(st, base_curr, quote_curr)
    st.title("Fundamentaler Überblick")
    # A full rerun rechecks every badge/table against the current clock and cache.
    # The timestamp belongs to this render, so the initial fragment call cannot
    # create a rerun loop. No provider requests are made by the timer itself.
    @st.fragment(run_every=30)
    def revalidate_open_live_view(rendered_at):
        refresh_live_view_if_due(rendered_at)

    revalidate_open_live_view(time.monotonic())
    # Changing notices must not shift the tab group's position in the
    # page tree on refresh, including the first click after a sync failure.
    with st.container(key="fx_current_status"):
        sync_status = LIVE_SNAPSHOT_REFRESH.get("outcome")
        if sync_status == "PENDING":
            # Only check the local completion event. Pin the new generation on
            # a full rerun so the policy, CORE and operator views stay together.
            @st.fragment(run_every=2)
            def finish_snapshot_poll(started):
                from shared_snapshot import display_poll
                if time.monotonic() - started >= 1 and not display_poll.pending():
                    st.rerun()

            finish_snapshot_poll(time.monotonic())
            st.caption("Aktualisierung läuft. Die angezeigten Daten behalten ihre bisherigen Prüfzeiten und Sperrfristen.")
        elif sync_status == "UPDATED":
            st.caption("Gemeinsamer Collector-Datensatz übernommen. Abruf- und Prüfzeiten der Quellen bleiben unverändert.")
        elif sync_status in ("RATE_LIMITED", "UNAVAILABLE", "INVALID_STATE",
                              "TLS_ERROR", "TIMEOUT", "CONNECTION_ERROR"):
            message = {
                "RATE_LIMITED": "Die Datenquelle hat den Zugriff begrenzt. Die App wartet bis zur nächsten zulässigen Abfrage.",
                "INVALID_STATE": "Der lokale Aktualisierungsstand ist nicht verlässlich prüfbar.",
                "TLS_ERROR": "Die sichere Verbindung zur Projektquelle ist fehlgeschlagen (TLS).",
                "TIMEOUT": "Zeitüberschreitung beim Abruf des gemeinsamen Datensatzes.",
                "CONNECTION_ERROR": "Die Verbindung zur Projektquelle ist fehlgeschlagen.",
                "UNAVAILABLE": "Der gemeinsame Datensatz konnte nicht aktualisiert werden.",
            }[sync_status]
            st.warning(message + " Für gespeicherte Werte gelten weiterhin die ursprünglichen Prüffristen. "
                       "Abgelaufene Werte sind gesperrt.")
        # A running Streamlit worker may still have the previous module loaded.
        policy_options = {}
        if getattr(live_data, "SUPPORTS_OFFICIAL_POLICY_DISPLAY", False):
            policy_options["official_policy"] = lambda code, reason: _policy_official_display(
                code, rates_obj.get(code), reason)
        factor_rows = live_data.render_status(
            st, operator_is_authorized(), base_curr, quote_curr, return_rows=True, **policy_options)

        if invalid_pair:
            st.error('**Ungültiges Währungspaar ausgewählt:** Basis- und Kurswährung müssen unterschiedlich sein. Bitte wählen Sie zwei verschiedene G8-Währungen in der Seitenleiste aus (z. B. USD/EUR).')
        else:
            base_details_raw = compute_currency_details(base_curr, None)
            quote_details_raw = compute_currency_details(quote_curr, None)
            base_comp = live_data.checked_coverage(base_details_raw)
            quote_comp = live_data.checked_coverage(quote_details_raw)
            if base_comp != 100 or quote_comp != 100:
                lines = []
                for code, coverage, details in ((base_curr, base_comp, base_details_raw),
                                                (quote_curr, quote_comp, quote_details_raw)):
                    if coverage is None:
                        lines.append(f"{code} · Abdeckung ungeprüft")
                    else:
                        missing = ", ".join(details.get("_missing", []))
                        lines.append(f"{code} · {coverage}% des CORE-Gewichts" +
                                     (f" · Es fehlen {missing}" if missing else ""))
                st.warning("  \n".join(lines) + "  \nDie Abdeckung ist keine Trefferwahrscheinlichkeit.")
            st.caption(f"Modell {CURRENT_MODEL_VERSION}: Paar-Signale nur bei 100% CORE-Abdeckung beider Währungen. Einzelwährungsanalysen bleiben ab 50% sichtbar.")

# ----------------- 6. TABS MODULES -----------------

def get_yield_details(curr, series_map=None, fred_key=None):
    if series_map is None:
        series_map = YIELD_2Y_SERIES
    if fred_key is None:
        fred_key = FRED_KEY
    is_2y = (series_map == YIELD_2Y_SERIES)
    is_5y = (series_map == YIELD_5Y_SERIES)

    if use_live_core_cache() and not is_2y:
        # Only the validated 2Y observation is available in the live cache.
        return None
    
    if is_2y:
        from source_contracts import publication_hold
        if publication_hold(curr, "Geldpolitik"):
            return None
        series = {
            ("USD", "FRED"): "DGS2",
            ("USD", "US Treasury nominal 2Y constant maturity"): "BC_2YEAR",
            ("USD", "US Treasury nominal 2Y constant maturity (TextView)"): "BC_2YEAR",
            ("EUR", "Bundesbank (Germany 2Y benchmark; BBSSY.D.REN.EUR.A610.000000WT0202.A)"):
                "BBSSY.D.REN.EUR.A610.000000WT0202.A",
            ("JPY", "Japan MOF 2Y constant maturity"): "2Y",
            ("CAD", "Bank of Canada (2Y benchmark; BD.CDN.2YR.DQ.YLD)"): "BD.CDN.2YR.DQ.YLD",
        }
        if use_live_core_cache():
            detail = live_data.details(curr)
            observation = detail.get("_observations", {}).get("Geldpolitik", {})
            value = finite_number(observation.get("yield_2y"))
            if detail.get("Geldpolitik") is None or value is None:
                return None
            source = observation.get("source") or "UNAVAILABLE"
            return {"value": value, "chg_1w": None, "chg_1m": None, "trend": "N/A",
                    "series_id": observation.get("series_id") or series.get((curr, source)),
                    "source": source, "date": observation.get("date")}

        def read(day):
            return get_genuine_2y_yield_historical(curr, day, fred_key, EODHD_KEY)
    elif is_5y:
        series = {("USD", "FRED (DGS5)"): "DGS5"}

        def read(day):
            return get_genuine_5y_yield_historical(curr, day, fred_key, EODHD_KEY)
    elif series_map == YIELD_10Y_SERIES and series_map.get(curr) and fred_key:
        series = {(curr, "FRED"): series_map[curr]}

        def read(day):
            value, observed, _ = get_fred_data_historical(series_map[curr], day, fred_key)
            return value, observed, "FRED"
    else:
        return None

    today = datetime.now().date()
    value, observed, source = read(today.isoformat())
    identifier = series.get((curr, source))
    if finite_number(value) is None or observed is None or not identifier:
        return None
    day = pd.to_datetime(observed, errors="coerce").date()
    if pd.isna(day) or day > today:
        return None

    def change(days):
        as_of = day - timedelta(days=days)
        prior, prior_day, prior_source = read(as_of.isoformat())
        if prior_source != source or finite_number(prior) is None or prior_day is None:
            return None
        previous_day = pd.to_datetime(prior_day, errors="coerce").date()
        if pd.isna(previous_day) or previous_day > as_of:
            return None
        return float(value) - float(prior)

    week = change(7)
    return {"value": value, "chg_1w": week, "chg_1m": change(30),
            "trend": "N/A" if week is None else "▲" if week > 0 else "▼" if week < 0 else "▬",
            "series_id": identifier, "source": source, "date": day.isoformat()}


def get_forward_rates_data(curr, target_date=None):
    """An overnight policy rate and a two-year bond cannot establish a 1y1y forward.

    Keep the legacy interface closed until a same-date pair of 1Y and 2Y
    discount factors with matching conventions and vintage is available.
    """
    return {"policy_rate": None, "y2_yield": None, "ois_rate": None,
            "implied_forward": None, "expected_change": None,
            "date": None, "source": "UNAVAILABLE"}


def get_forward_rate_signal(base, quote, target_date=None):
    return "N/A", None, "Keine geprüften Terminzinssätze"


def get_historical_forward_rates(curr, days=180, step=30):
    return pd.DataFrame(columns=["Datum", "2Y Yield", "Implied Forward", "Policy Rate"])


def get_inflation_expectations_data(curr, target_date=None):
    if target_date is None:
        dt_str = datetime.now().strftime("%Y-%m-%d")
    else:
        try:
            dt_str = pd.to_datetime(target_date).strftime("%Y-%m-%d")
        except Exception:
            dt_str = datetime.now().strftime("%Y-%m-%d")
            
    cpi_val, obs_date_cur, metric_type, source, series_id, freshness = get_cpi_yoy_details(curr, dt_str)

    if use_live_core_cache(target_date):
        return {"actual_cpi": cpi_val, "cpi_trend": None,
                "oecd_expectation": None, "market_breakeven": None,
                "date": dt_str, "source": source}
    
    cpi_trend = None
    if cpi_val is not None:
        lookback_days = 95 if curr in ["NZD"] else 35
        dt_prev = (pd.to_datetime(dt_str) - timedelta(days=lookback_days)).strftime("%Y-%m-%d")
        cpi_prev, obs_date_prev, _, _, _, _ = get_cpi_yoy_details(curr, dt_prev)
        if (cpi_prev is None or obs_date_prev == obs_date_cur) and lookback_days < 95:
            dt_prev = (pd.to_datetime(dt_str) - timedelta(days=90)).strftime("%Y-%m-%d")
            cpi_prev, obs_date_prev, _, _, _, _ = get_cpi_yoy_details(curr, dt_prev)
            
        # Only compute trend if obs dates are different (prevents false 0.00% trends on same data)
        if cpi_prev is not None and obs_date_prev != obs_date_cur:
            cpi_trend = round(cpi_val - cpi_prev, 2)
            
    fred_key = FRED_KEY
    expect_id = OECD_INFLATION_EXP_SERIES.get(curr)
    expect_val = None
    if expect_id and fred_key:
        try:
            expect_val, _, _ = get_fred_data_historical(expect_id, dt_str, fred_key)
        except Exception:
            pass
            
    breakeven_val = None
    if curr == "USD" and fred_key:
        try:
            breakeven_val, _, _ = get_fred_data_historical("T10YIE", dt_str, fred_key)
        except Exception:
            pass
            
    return {
        "actual_cpi": cpi_val,
        "cpi_trend": cpi_trend,
        "oecd_expectation": expect_val,
        "market_breakeven": breakeven_val,
        "date": dt_str,
        "source": source
    }

def get_inflation_expectation_signal(base, quote, target_date=None):
    ed_base = get_inflation_expectations_data(base, target_date)
    ed_quote = get_inflation_expectations_data(quote, target_date)
    
    exp_b = finite_number(ed_base.get("oecd_expectation")) if isinstance(ed_base, dict) else None
    exp_q = finite_number(ed_quote.get("oecd_expectation")) if isinstance(ed_quote, dict) else None
    
    if exp_b is None or exp_q is None:
        return "N/A", None, "Für den Vergleich fehlen geprüfte Inflationserwartungen."
        
    diff = exp_b - exp_q
    
    if diff >= 1.0:
        sig = "Strong Inflationary 🔴🔴 (Base expects higher inflation)"
    elif 0.3 <= diff < 1.0:
        sig = "Inflationary 🔴"
    elif -0.3 < diff < 0.3:
        sig = "Neutral 🟡"
    elif -1.0 < diff <= -0.3:
        sig = "Disinflationary 🟢"
    else:
        sig = "Strong Disinflationary 🟢🟢 (Base expects lower inflation)"
        
    return sig, diff, f"{exp_b:.2f} vs {exp_q:.2f}"

def get_historical_inflation_expectations(curr, days=365, step=30):
    series_data = []
    end_date = datetime.now()
    for d in range(days, -1, -step):
        t_date = end_date - timedelta(days=d)
        t_date_str = t_date.strftime("%Y-%m-%d")
        try:
            ed = get_inflation_expectations_data(curr, t_date_str)
            if ed["oecd_expectation"] is not None:
                series_data.append({
                    "Datum": t_date,
                    "CPI": ed["actual_cpi"],
                    "Expectation": ed["oecd_expectation"],
                    "Breakeven": ed["market_breakeven"]
                })
        except Exception:
            pass
    return pd.DataFrame(series_data)

def load_live_signals():
    """Read stored evidence verbatim; a damaged file must never become an empty log."""
    file_path = "live_signals.json"
    if not os.path.exists(file_path):
        return {}
    with open(file_path, "r", encoding="utf-8") as f:
        signals = json.load(f)
    if not isinstance(signals, dict):
        raise ValueError("INVALID_LIVE_SIGNALS_DOCUMENT")
    return signals


def save_live_signals(signals):
    """Atomically replace the log and surface write failures to the collector."""
    import tempfile
    file_path = "live_signals.json"
    temp_path = None
    try:
        with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=".",
                                         prefix=".live_signals_", suffix=".tmp",
                                         delete=False) as f:
            temp_path = f.name
            json.dump(signals, f, indent=4, ensure_ascii=False, allow_nan=False)
            f.flush()
            os.fsync(f.fileno())
        os.replace(temp_path, file_path)
    finally:
        if temp_path and os.path.exists(temp_path):
            os.unlink(temp_path)


def _live_snapshot_weights():
    # Stored provenance must match the frozen BASE calculation, regardless of UI state.
    return {"Geldpolitik": 35.0, "Inflation": 20.0, "Arbeitsmarkt": 20.0,
            "PMI": 20.0, "GDP": 5.0, "ForwardRates": 0.0,
            "InflationExpectations": 0.0, "EconomicSurprises": 0.0,
            "BCI": 0.0, "Correction": 100.0}


def _live_run_summary():
    return {"status": "SUCCESS", "attempted": 0, "written": 0, "updated": 0,
            "skipped": 0, "errors": 0, "issues": []}


def _finish_live_summary(summary):
    if (summary["errors"] and summary["errors"] == summary["attempted"]
            and not summary["written"] and not summary["updated"]):
        summary["status"] = "FAILED"
    elif any(issue.get("severity", "warning") != "info" for issue in summary["issues"]):
        summary["status"] = "PARTIAL"
    return summary


def _live_positive_price(value):
    try:
        return not isinstance(value, bool) and bool(np.isfinite(float(value))) and float(value) > 0.0
    except (TypeError, ValueError, OverflowError):
        return False


def _live_price_history(df, today_str):
    """Keep observed daily bars in order without filling gaps or inventing prices."""
    if df is None or df.empty or not {"date", "close"}.issubset(df.columns):
        raise ValueError("PRICE_HISTORY_UNAVAILABLE")
    history = df.copy()
    history["date"] = pd.to_datetime(history["date"], errors="coerce", utc=True)
    if history["date"].isna().any():
        raise ValueError("INVALID_PRICE_DATE")
    history["date_str"] = history["date"].dt.strftime("%Y-%m-%d")
    history = history[(history["date_str"] <= today_str) & (history["date"].dt.day_of_week < 5)]
    if history["date_str"].duplicated().any():
        raise ValueError("DUPLICATE_DAILY_PRICE_BAR")
    return history.sort_values("date").reset_index(drop=True)


def compute_checklist_snapshot(model_weights):
    from live_data import checked_coverage
    checklist = []
    pairs = ["EUR/USD", "GBP/USD", "USD/JPY", "USD/CHF", "AUD/USD", "USD/CAD", "NZD/USD", "EUR/GBP", "EUR/JPY", "GBP/JPY"]
    for pair in pairs:
        base, quote = pair.split("/")
        try:
            badge, _, divergence, code = get_pair_signal_and_badge(base, quote, model_weights)
            _, b_reg, _, _, b_details = compute_currency_professional_score_and_regime_custom(base, model_weights)
            _, _, _, _, q_details = compute_currency_professional_score_and_regime_custom(quote, model_weights)
            
            b_comp = checked_coverage(b_details)
            q_comp = checked_coverage(q_details)
            dq = (b_comp + q_comp) / 2.0 if None not in (b_comp, q_comp) else None
            
            if divergence is None or dq != 100:
                sig_text = "INSUFFICIENT DATA"
                sig_strength = "N/A"
                diff_val = None
                conf = None
            else:
                sig_text = badge
                sig_strength = "STARK" if abs(divergence) >= 50.0 else "MITTEL" if abs(divergence) >= 20.0 else "SCHWACH"
                diff_val = round(divergence, 1)
                conf = None  # Magnitude is not a calibrated success probability.
                
            checklist.append({
                "pair": pair,
                "signal": sig_text,
                "signal_strength": sig_strength,
                "divergence": diff_val,
                "confidence": conf,
                "data_quality": dq,
                "regime": b_reg
            })
        except Exception:
            pass
    return checklist

def save_live_signal_snapshot(selected_pair, base_curr, quote_curr, base_score, quote_score, signal_value, badge, latest_close, entry_price_date=None, snapshot_date=None):
    model_name = "CORE v1 - Baseline"
    model_weights = _live_snapshot_weights()

    today_str = snapshot_date or datetime.now().strftime("%Y-%m-%d")
    signals = load_live_signals()
    snapshot_id = f"PAIR_{selected_pair.replace('/', '')}_{today_str}_{CURRENT_MODEL_VERSION}"
    # A rerun must never rewrite the signal, entry, or completed outcomes of this day.
    if snapshot_id in signals:
        return False
    for s_data in signals.values():
        if not isinstance(s_data, dict):
            continue
        meta = s_data.get("metadata") or {}
        if not isinstance(meta, dict):
            continue
        if (meta.get("pair") == selected_pair and meta.get("date") == today_str
                and meta.get("model_version") == CURRENT_MODEL_VERSION):
            return False
    if not _live_positive_price(latest_close):
        raise ValueError("INVALID_ENTRY_PRICE")
    if entry_price_date != today_str:
        raise ValueError("ENTRY_PRICE_DATE_MISMATCH")
    if any(finite_number(v) is None for v in [base_score, quote_score, signal_value]):
        raise ValueError("INSUFFICIENT_CORE_DATA")

    # Both currencies and their scores must describe one checked collector run.
    dataset = live_data.load()
    checked_now = live_data.now_utc()
    base_details_raw = live_data.details(base_curr, now=checked_now, data=dataset)
    quote_details_raw = live_data.details(quote_curr, now=checked_now, data=dataset)
    if not pair_core_is_complete(base_details_raw) or not pair_core_is_complete(quote_details_raw):
        raise ValueError("PAIR_REQUIRES_COMPLETE_CORE")
    factors = ("Geldpolitik", "Inflation", "Arbeitsmarkt", "PMI", "GDP")
    total_weight = sum(model_weights[factor] / 100.0 for factor in factors)
    checked_scores = [sum(details[factor] * (model_weights[factor] / 100.0) for factor in factors) / total_weight
                      for details in (base_details_raw, quote_details_raw)]
    checked_divergence = checked_scores[0] - checked_scores[1]
    checked_badge = ("STRONG BUY" if checked_divergence >= 50.0 else
                     "MID BUY" if checked_divergence >= 20.0 else
                     "NEUTRAL" if checked_divergence > -20.0 else
                     "MID SELL" if checked_divergence > -50.0 else "STRONG SELL")
    if (any(not np.isclose(float(given), actual, rtol=0.0, atol=1e-9)
            for given, actual in zip((base_score, quote_score, signal_value), (*checked_scores, checked_divergence)))
            or badge != checked_badge):
        raise ValueError("PAIR_SNAPSHOT_SIGNAL_MISMATCH")
    base_score, quote_score = checked_scores
    signal_value, badge = checked_divergence, checked_badge
    checklist_copy = compute_checklist_snapshot(model_weights)
    
    def get_effective_weights(details, w):
        av_factors = {}
        for k in ["Geldpolitik", "Inflation", "Arbeitsmarkt", "PMI", "GDP"]:
            if details.get(k) is not None:
                av_factors[k] = w.get(k, 0.0)
        if w.get("BCI", 0.0) > 0.0 and details.get("BCI") is not None:
            av_factors["BCI"] = w.get("BCI", 0.0)
        total_w = sum(av_factors.values())
        eff = {}
        for k, v in av_factors.items():
            eff[k] = (v / total_w * 100.0) if total_w > 0 else 0.0
        return eff
        
    base_eff_weights = get_effective_weights(base_details_raw, model_weights)
    quote_eff_weights = get_effective_weights(quote_details_raw, model_weights)
    
    # This collector batch contains no verified VIX, oil or milk observation.
    # Historical transforms may return zero for missing inputs.
    snapshot = {
        "metadata": {
            "snapshot_id": snapshot_id,
            "date": today_str,
            "entry_price_date": entry_price_date,
            "collector_completed_at": dataset.get("completed_at"),
            "eligibility_checked_at": checked_now.isoformat(),
            "time": datetime.now().strftime("%H:%M:%S"),
            "timezone": str(datetime.now().astimezone().tzinfo),
            "pair": selected_pair,
            "base_currency": base_curr,
            "quote_currency": quote_curr,
            "core_model_name": model_name,
            "core_model_weights": model_weights,
            "model_version": CURRENT_MODEL_VERSION,
            "app_version": "v1.0"
        },
        "pair_signal": {
            "base_core": float(base_score),
            "quote_core": float(quote_score),
            "divergence": float(signal_value),
            "final_score": float(signal_value),
            "signal": badge,
            "signal_strength": "STARK" if abs(signal_value) >= 50.0 else "MITTEL" if abs(signal_value) >= 20.0 else "SCHWACH",
            "confidence": None,  # Score magnitude is not a calibrated success probability.
            "regime": "Context nicht geprüft",
            "risk_on_off": "Unbekannt (VIX nicht geprüft)",
            "data_quality": (base_details_raw["_completeness"] + quote_details_raw["_completeness"]) / 2.0
        },
        "base_currency_details": {
            "total_core_score": float(base_score),
            "factor_scores": {k: float(v) if v is not None else None for k, v in base_details_raw.items() if not k.startswith("_")},
            "original_weights": model_weights,
            "effective_weights": base_eff_weights,
            "data_quality": base_details_raw["_completeness"],
            "missing_factors": base_details_raw.get("_missing", []),
            "data_quality_status": "🟢 VALID"
        },
        "quote_currency_details": {
            "total_core_score": float(quote_score),
            "factor_scores": {k: float(v) if v is not None else None for k, v in quote_details_raw.items() if not k.startswith("_")},
            "original_weights": model_weights,
            "effective_weights": quote_eff_weights,
            "data_quality": quote_details_raw["_completeness"],
            "missing_factors": quote_details_raw.get("_missing", []),
            "data_quality_status": "🟢 VALID"
        },
        "market_context": {
            "vix": None,
            "oil": None,
            "milk": None
        },
        "checklist_snapshot": checklist_copy,
        "outcome_status": "OPEN",
        "entry_price": float(latest_close),
        "outcomes": {
            str(n): {
                "exit_price": None,
                "exit_date": None,
                "return_pct": None,
                "directional_return_pct": None,
                "status": None,
                "mfe": None,
                "mae": None
            } for n in [1, 3, 5, 10, 15, 20]
        }
    }
    
    signals[snapshot_id] = snapshot
    save_live_signals(signals)
    return True

def update_open_outcomes():
    """Append observed outcomes only; never repair historical signals or entry prices."""
    signals = load_live_signals()
    summary = _live_run_summary()
    changed = False
    today_str = datetime.now().strftime("%Y-%m-%d")
    histories = {}
    for s_id, s_data in signals.items():
        if isinstance(s_data, dict) and (s_id.startswith("CURR_") or s_data.get("type") == "CURRENCY"):
            continue
        if isinstance(s_data, dict) and s_data.get("outcome_status", "OPEN") != "OPEN":
            continue
        summary["attempted"] += 1
        try:
            if not isinstance(s_data, dict):
                raise ValueError("INVALID_SNAPSHOT")
            meta = s_data.get("metadata") or {}
            if meta.get("type") == "currency":
                summary["attempted"] -= 1
                continue
            entry_price = s_data.get("entry_price")
            if not _live_positive_price(entry_price):
                s_data["outcome_status"] = "INVALID"
                s_data["outcome_error"] = "INVALID_ENTRY_PRICE"
                changed = True
                summary["errors"] += 1
                summary["issues"].append({"item": s_id, "reason": "INVALID_ENTRY_PRICE", "severity": "error"})
                continue
            entry_price = float(entry_price)
            pair = meta.get("pair")
            if not pair:
                raise ValueError("MISSING_PAIR")
            if pair not in histories:
                try:
                    df, _, observed = get_fcs_history_data(pair, FCS_KEY)
                    if not observed:
                        raise ValueError("PRICE_HISTORY_UNAVAILABLE")
                    histories[pair] = _live_price_history(df, today_str)
                except Exception:
                    histories[pair] = None
            df = histories[pair]
            if df is None or df.empty:
                summary["skipped"] += 1
                summary["issues"].append({"item": s_id, "reason": "PRICE_HISTORY_UNAVAILABLE", "severity": "warning"})
                continue
            entry_date = meta.get("entry_price_date") or meta.get("date")
            matches = df.index[df["date_str"] == entry_date]
            if not len(matches):
                # No next-date fallback: that would silently move the original entry.
                summary["skipped"] += 1
                summary["issues"].append({"item": s_id, "reason": "ENTRY_PRICE_DATE_UNAVAILABLE", "severity": "warning"})
                continue
            idx = int(matches[0])
            badge = str(s_data.get("pair_signal", {}).get("signal", ""))
            direction = "LONG" if "BUY" in badge else "SHORT" if "SELL" in badge else None
            outcomes = s_data.get("outcomes")
            if not isinstance(outcomes, dict) or not outcomes:
                raise ValueError("INVALID_OUTCOMES")
            # A corrected feed can insert/remove bars or change an old close.
            # Do not combine new outcomes with a different observation sequence.
            conflict = False
            for n_str, saved in outcomes.items():
                if not isinstance(saved, dict) or saved.get("exit_date") is None:
                    continue
                if n_str not in {"1", "3", "5", "10", "15", "20"}:
                    raise ValueError("INVALID_OUTCOME_HORIZON")
                previous_idx = idx + int(n_str)
                if previous_idx >= len(df):
                    conflict = True
                    break
                bar = df.iloc[previous_idx]
                if (saved["exit_date"] != bar["date_str"] or not _live_positive_price(saved.get("exit_price"))
                        or not _live_positive_price(bar["close"])
                        or float(saved["exit_price"]) != float(bar["close"])):
                    conflict = True
                    break
            if conflict:
                summary["skipped"] += 1
                summary["issues"].append({"item": s_id, "reason": "PRICE_HISTORY_CONFLICT", "severity": "warning"})
                continue
            row_updated = False
            row_errors = False
            for n_str, out_data in outcomes.items():
                try:
                    n = int(n_str)
                    if n not in [1, 3, 5, 10, 15, 20] or not isinstance(out_data, dict):
                        raise ValueError("INVALID_OUTCOME_HORIZON")
                    if out_data.get("exit_price") is not None:
                        continue
                    target_idx = idx + n
                    if target_idx >= len(df):
                        continue
                    exit_row = df.iloc[target_idx]
                    exit_price = exit_row["close"]
                    if not _live_positive_price(exit_price):
                        raise ValueError("INVALID_EXIT_PRICE")
                    exit_price = float(exit_price)
                    raw_ret = (exit_price - entry_price) / entry_price * 100.0
                    if not np.isfinite(raw_ret):
                        raise ValueError("INVALID_OUTCOME_RETURN")
                    dir_ret = raw_ret if direction == "LONG" else -raw_ret if direction == "SHORT" else None
                    max_fav = max_adv = None
                    if direction:
                        max_fav = max_adv = 0.0
                        for _, bar in df.iloc[idx + 1:target_idx + 1].iterrows():
                            high, low = bar.get("high"), bar.get("low")
                            close = bar.get("close")
                            if not all(_live_positive_price(v) for v in (high, low, close)):
                                raise ValueError("INVALID_OUTCOME_PRICE_BAR")
                            high, low, close = float(high), float(low), float(close)
                            if not low <= close <= high:
                                raise ValueError("INVALID_OUTCOME_PRICE_BAR")
                            fav = (high - entry_price) / entry_price * 100.0 if direction == "LONG" else (entry_price - low) / entry_price * 100.0
                            adv = (low - entry_price) / entry_price * 100.0 if direction == "LONG" else (entry_price - high) / entry_price * 100.0
                            if not np.isfinite(fav) or not np.isfinite(adv):
                                raise ValueError("INVALID_OUTCOME_RETURN")
                            max_fav, max_adv = max(max_fav, fav), min(max_adv, adv)
                    out_data.update({
                        "exit_price": exit_price, "exit_date": exit_row["date_str"],
                        "return_pct": round(raw_ret, 3),
                        "directional_return_pct": round(dir_ret, 3) if dir_ret is not None else None,
                        "status": ("CORRECT" if dir_ret > 0 else "WRONG" if dir_ret < 0 else "NEUTRAL") if dir_ret is not None else "NO_TRADE",
                        "mfe": round(max_fav, 3) if max_fav is not None else None,
                        "mae": round(max_adv, 3) if max_adv is not None else None,
                    })
                    row_updated = changed = True
                except Exception:
                    row_errors = True
                    summary["issues"].append({"item": s_id, "reason": "INVALID_OUTCOME_DATA", "horizon": str(n_str), "severity": "error"})
            if row_errors:
                summary["errors"] += 1
            if all(isinstance(o, dict) and o.get("exit_price") is not None for o in outcomes.values()) and not row_errors:
                s_data["outcome_status"] = "COMPLETED"
                row_updated = changed = True
            if row_updated:
                summary["updated"] += 1
            elif not row_errors:
                summary["skipped"] += 1
        except Exception:
            summary["errors"] += 1
            summary["issues"].append({"item": s_id, "reason": "INVALID_SNAPSHOT", "severity": "error"})
    if changed:
        save_live_signals(signals)
    return _finish_live_summary(summary)


def save_currency_snapshot(curr, total_score, core_score, corr_score, regime, details, model_weights, today_str):
    from live_data import checked_coverage
    details = details or {}
    live_mode = use_live_core_cache(today_str)
    if not live_mode and today_str != datetime.now().date().isoformat():
        # Never manufacture a past snapshot from today's raw observations.
        raise ValueError("CURRENCY_REQUIRES_HISTORICAL_BATCH")
    if live_mode:
        if details.get('_live_checked') is not True:
            raise ValueError('CURRENCY_REQUIRES_COMPLETED_LIVE_BATCH')
        dataset = live_data.load()
        checked_now = live_data.now_utc()
        details = live_data.details(curr, now=checked_now, data=dataset)
        if details.get('_live_checked') is not True:
            raise ValueError('CURRENCY_REQUIRES_COMPLETED_LIVE_BATCH')
        # Check scored inputs before eligibility filtering can hide a malformed batch.
        for factor, row in dataset.get('currencies', {}).get(curr, {}).items():
            if (factor in CORE_FACTOR_WEIGHTS and isinstance(row, dict)
                    and row.get('validation') == 'VALID' and row.get('score') is not None
                    and isinstance(row.get('observation'), dict)
                    and live_data._confirmed_check(row, checked_now, dataset, curr, factor) is None):
                raise ValueError('CURRENCY_INVALID_FACTOR_CHECK')
    signals = load_live_signals()
    snap_id = f"CURR_{curr}_{today_str}_{CURRENT_MODEL_VERSION}"
    if snap_id in signals:
        return False
    coverage = checked_coverage(details)
    if coverage is None:
        raise ValueError("CURRENCY_UNVERIFIED_COVERAGE")
    model_weights = _live_snapshot_weights()
    if live_mode:
        # Scores and raw observations must describe this one batch at this time.
        active = {factor: (details[factor], model_weights[factor] / 100.0)
                  for factor in CORE_FACTOR_WEIGHTS if details.get(factor) is not None}
        total_weight = sum(weight for _, weight in active.values())
        diagnostic = sum(value * weight for value, weight in active.values()) / total_weight if total_weight > 0 else None
        details['_diagnostic_partial_score'] = diagnostic
        core_score = diagnostic if total_weight >= .5 else None
        total_score, corr_score, regime = core_score, None, 'Context nicht geprüft'
        details['_trend_score'] = details['_surprise_score'] = None
        observations = {factor: live_core_observation_for_display(details, factor) for factor in CORE_FACTOR_WEIGHTS}
    
    eff_weights = {}
    if details and "_completeness" in details:
        active_factors = [k for k in ["Geldpolitik", "Inflation", "Arbeitsmarkt", "PMI", "GDP"] if k not in details.get("_missing", [])]
        tot_w = sum(model_weights.get(k, 0.0) for k in active_factors)
        if tot_w > 0:
            eff_weights = {k: round(model_weights.get(k, 0.0) / tot_w * 100.0, 1) for k in active_factors}
            
    if live_mode:
        cpi = observations['Inflation']
        cpi_val, obs_date = cpi.get('value'), cpi.get('date')
        metric_type = 'HICP_YOY' if curr in ('EUR', 'CHF') else 'CPI_YOY'
        source, series_id = cpi.get('source', 'UNAVAILABLE'), cpi.get('series_id')
        freshness = details.get('_freshness', {}).get('Inflation', 'UNAVAILABLE')
        cpi_dataset_val = series_id
        inflation_record = dataset.get('currencies', {}).get(curr, {}).get('Inflation', {})
        published = live_data.timestamp(inflation_record.get('published_at')) if isinstance(inflation_record, dict) else None
        cpi_release_date_val = cpi.get('release_date_known') or (published.date().isoformat() if published else None)
        cpi_method_val = cpi.get('transformation')
        c_trend, c_trend_str, cpi_pit_status_val = None, 'N/A', 'PIT_LIMITED'
    else:
        cpi_val, obs_date, metric_type, source, series_id, freshness = get_cpi_yoy_details(curr, today_str)
        inf_data = get_inflation_expectations_data(curr, today_str)
        c_trend = inf_data.get("cpi_trend")
        c_trend_str = "↑ RISING" if (c_trend is not None and c_trend > 0.05) else "↓ FALLING" if (c_trend is not None and c_trend < -0.05) else "→ STABLE" if c_trend is not None else "N/A"

        # Dynamic CPI release date, dataset, metric calculation, and PIT status resolution
        cpi_dataset_val = series_id
        cpi_release_date_val = obs_date
        if curr == "JPY":
            res_j = get_estat_cpi_data()
            stats_id_used = "0004052037"
            if res_j is not None and res_j[0] is not None and not res_j[0].empty:
                stats_id_used = res_j[0].iloc[-1].get("stats_id", "0004052037")
                rel_dt = res_j[0].iloc[-1].get("release_date")
                if rel_dt is not None:
                    cpi_release_date_val = pd.to_datetime(rel_dt).strftime("%Y-%m-%d")
            cpi_dataset_val = stats_id_used
        elif curr == "NZD":
            cpi_dataset_val = "CS_ECONOMY / CAT_PRICE_INDEXES"
            res_n = get_statsnz_cpi_data()
            if res_n is not None and res_n[0] is not None and not res_n[0].empty:
                rel_dt = res_n[0].iloc[-1].get("release_date")
                if rel_dt is not None:
                    cpi_release_date_val = pd.to_datetime(rel_dt).strftime("%Y-%m-%d")
        elif curr == "CAD":
            cpi_dataset_val = "v41690973"
        elif curr == "AUD":
            cpi_dataset_val = "3.10001.10.50.M"
        elif curr == "GBP":
            cpi_dataset_val = "D7G7"
        elif curr == "USD":
            cpi_dataset_val = "CPIAUCNS"

        if curr == "USD":
            cpi_method_val = "DIRECT_FRED_PC1"
        elif curr in ["GBP", "AUD", "JPY", "NZD"]:
            cpi_method_val = "DIRECT_OFFICIAL"
        else:
            cpi_method_val = "DERIVED_FROM_INDEX"

        cpi_pit_status_val = "PIT_STRICT" if "PIT_STRICT" in str(freshness) else "PIT_LIMITED"

    # Get raw values for saving
    pol_meta = {} if live_mode else get_verified_policy_rate(curr)
    raw_values = {
        "policy_rate": observations['Geldpolitik'].get('policy_rate') if live_mode else pol_meta.get("rate"),
        "policy_rate_previous": pol_meta.get("previous_rate"),
        "policy_rate_instrument": pol_meta.get("instrument"),
        "policy_rate_effective_date": pol_meta.get("rate_effective_date"),
        "policy_rate_last_decision_date": pol_meta.get("last_policy_decision_date"),
        "policy_rate_verified_at": pol_meta.get("verified_at"),
        "policy_rate_primary_source": pol_meta.get("primary_source"),
        "policy_rate_secondary_source": pol_meta.get("secondary_source"),
        "policy_rate_verification_status": pol_meta.get("verification_status", pol_meta.get("status")),
        "policy_rate_verification_evidence": None if live_mode else pol_meta.get("verification_evidence", []),
        "yield_2y": observations['Geldpolitik'].get('yield_2y') if live_mode else (float(get_genuine_2y_yield_historical(curr, today_str)[0]) if get_genuine_2y_yield_historical(curr, today_str)[0] is not None else None),
        "yield_5y": None if live_mode else (float(get_genuine_5y_yield_historical(curr, today_str)[0]) if get_genuine_5y_yield_historical(curr, today_str)[0] is not None else None),
        "cpi_yoy": cpi_val,
        "unrate": observations['Arbeitsmarkt'].get('value') if live_mode else get_unemployment_value(curr, today_str),
        "gdp_yoy": observations['GDP'].get('value') if live_mode else get_gdp_yoy_value(curr, today_str),
        
        # CPI Snapshot metadata
        "cpi_value": cpi_val,
        "cpi_metric_type": metric_type,
        "cpi_source": source,
        "cpi_dataset": cpi_dataset_val,
        "cpi_series": series_id,
        "cpi_geography": cpi.get('geography') if live_mode else ("00000" if curr == "JPY" else "National" if curr in ["NZD", "AUD", "CAD", "GBP"] else curr),
        "cpi_observation_date": obs_date,
        "cpi_release_date": cpi_release_date_val,
        "cpi_frequency": cpi.get('frequency') if live_mode else ("quarterly" if curr == "NZD" else "monthly"),
        "cpi_freshness": freshness,
        "cpi_change_pp": c_trend,
        "cpi_trend": c_trend_str,
        "cpi_pit_status": cpi_pit_status_val,
        "metric_calculation": cpi_method_val
    }

    snapshot = {
        "type": "CURRENCY",
        "currency": curr,
        "date": today_str,
        "time": datetime.now().strftime("%H:%M:%S"),
        "model_version": CURRENT_MODEL_VERSION,
        "schema_version": "2.0",
        "total_score": float(total_score) if total_score is not None else None,
        "core_score": float(core_score) if core_score is not None else None,
        "core_status": "INSUFFICIENT DATA" if (core_score is None or coverage < 50.0) else "VALID",
        "diagnostic_partial_score": float(details.get("_diagnostic_partial_score", 0.0)) if (details and "_diagnostic_partial_score" in details and details["_diagnostic_partial_score"] is not None) else None,
        "correction_score": float(corr_score) if corr_score is not None else None,
        "trend_score": finite_number(details.get("_trend_score")),
        "surprise_score": finite_number(details.get("_surprise_score")),
        "regime": regime,
        "factor_scores": {k: float(v) if v is not None else None for k, v in details.items() if not k.startswith("_")},
        "original_weights": model_weights,
        "effective_weights": eff_weights,
        "data_quality": coverage,
        "missing_factors": details.get("_missing", []) if details else [],
        "freshness": details.get("_freshness", {}) if details else {},
        "raw_values": raw_values,
        "trend_details": details.get("_trend_details", {}) if details else {},
        "surprise_details": details.get("_surprise_details", {}) if details else {},
        
        # Root level V2.2 snapshot keys
        "cpi_value": cpi_val,
        "cpi_metric_type": metric_type,
        "cpi_source": source,
        "cpi_series": series_id,
        "cpi_observation_date": obs_date,
        "cpi_release_date": cpi_release_date_val,
        "cpi_freshness": freshness,
        "cpi_change_pp": c_trend,
        "cpi_trend": c_trend_str
    }
    if live_mode:
        snapshot['collector_completed_at'] = dataset.get('completed_at')
        snapshot['eligibility_checked_at'] = checked_now.isoformat()
        snapshot['observations'] = observations
        # A reused factor retains the last successful collector check. Neither
        # this snapshot's clock nor the latest attempt can certify that value.
        snapshot['factor_checked_at'] = {}
        for factor in active:
            record = dataset['currencies'][curr][factor]
            verified = live_data.timestamp(record.get('checked_at'))
            if verified is None or verified > live_data.timestamp(dataset['completed_at']):
                raise ValueError('CURRENCY_INVALID_FACTOR_CHECK')
            snapshot['factor_checked_at'][factor] = verified.isoformat()
    signals[snap_id] = snapshot
    save_live_signals(signals)
    return True

def save_all_g10_live_snapshots():
    model_weights = _live_snapshot_weights()
    today_str = datetime.now().strftime("%Y-%m-%d")
    
    summary = _live_run_summary()
    summary["currencies"] = _live_run_summary()
    summary["pairs"] = _live_run_summary()
    if getattr(st, "_mock_mode", False):
        summary["issues"].append({"item": "collector", "reason": "LIVE_COLLECTION_DISABLED", "severity": "warning"})
        return _finish_live_summary(summary)

    for curr in CURRENCIES.keys():
        child = summary["currencies"]
        child["attempted"] += 1
        try:
            c_score, c_reg, c_core, c_corr, c_details = compute_currency_professional_score_and_regime_custom(curr, model_weights)
            written = save_currency_snapshot(curr, c_score, c_core, c_corr, c_reg, c_details, model_weights, today_str)
            child["written" if written else "skipped"] += 1
        except Exception:
            child["errors"] += 1
            child["issues"].append({"item": curr, "reason": "CURRENCY_SNAPSHOT_FAILED", "severity": "error"})

    pairs = ["EUR/USD", "GBP/USD", "USD/JPY", "USD/CHF", "AUD/USD", "USD/CAD", "NZD/USD", "EUR/GBP", "EUR/JPY", "GBP/JPY"]
    for pair in pairs:
        child = summary["pairs"]
        child["attempted"] += 1
        try:
            snapshot_id = f"PAIR_{pair.replace('/', '')}_{today_str}_{CURRENT_MODEL_VERSION}"
            if snapshot_id in load_live_signals() or pd.Timestamp(today_str).day_of_week >= 5:
                child["skipped"] += 1
                continue
            base, quote = pair.split("/")
            _, _, b_core, _, _ = compute_currency_professional_score_and_regime_custom(base, model_weights)
            _, _, q_core, _, _ = compute_currency_professional_score_and_regime_custom(quote, model_weights)
            badge, _, divergence, _ = get_pair_signal_and_badge(base, quote, model_weights)
            if divergence is None or b_core is None or q_core is None:
                child["skipped"] += 1
                continue
            df, _, observed = get_fcs_history_data(pair, FCS_KEY)
            if not observed or df is None or df.empty:
                child["skipped"] += 1
                child["issues"].append({"item": pair, "reason": "ENTRY_PRICE_UNAVAILABLE", "severity": "warning"})
                continue
            history = _live_price_history(df, today_str)
            if history.empty or history.iloc[-1]["date_str"] != today_str:
                child["skipped"] += 1
                child["issues"].append({"item": pair, "reason": "ENTRY_PRICE_STALE", "severity": "warning"})
                continue
            latest = history.iloc[-1]
            written = save_live_signal_snapshot(pair, base, quote, b_core, q_core, divergence, badge,
                                                latest["close"], entry_price_date=latest["date_str"], snapshot_date=today_str)
            child["written" if written else "skipped"] += 1
        except Exception:
            child["errors"] += 1
            child["issues"].append({"item": pair, "reason": "PAIR_SNAPSHOT_FAILED", "severity": "error"})
    for name in ("currencies", "pairs"):
        child = _finish_live_summary(summary[name])
        for key in ("attempted", "written", "updated", "skipped", "errors"):
            summary[key] += child[key]
        summary["issues"].extend(child["issues"])
    return _finish_live_summary(summary)

# Daily G10 snapshots & outcome updates are automatically executed by the GitHub Actions workflow scheduler

if not getattr(st, "_mock_mode", False):
    tab1, tab2, tab3, tab4, tab5, tab6, tab7, tab8, tab9, tab10, tab11, tab12, tab13 = st.tabs([
        "Währungsstärke",
        "CORE-Details",
        "Zinsen & Anleihen",
        "Inflation",
        "Arbeitsmarkt",
        "PMI",
        "BIP",
        "Marktkontext",
        "News-Termine",
        "Paaranalyse",
        "Positionierung",
        "Signalhistorie & Ergebnisse",
        "Research & Modelle"
    ], key="fx_main_views")
    
    # ----------------- TAB 1: CURRENCY STRENGTH OVERVIEW -----------------
    with tab1, st.container():
        st.header("Währungsstärke")
        vix = get_vix_value()
        cpi_us = get_cpi_yoy_value("USD") if vix is not None else None
        gdp_us = get_gdp_yoy_value("USD") if vix is not None else None
        
        if vix is None:
            global_regime = "Unbekannt · VIX nicht geprüft"
        elif vix > 22.0:
            global_regime = "Risk-Off 🛡️"
        elif cpi_us is None or gdp_us is None:
            global_regime = "Unbekannt · US-Inflation oder BIP fehlt"
        elif vix < 14.0 and (gdp_us is not None and gdp_us > 1.5):
            global_regime = "Risk-On / Growth 🚀"
        elif (cpi_us is not None and cpi_us > 3.0) and (gdp_us is not None and gdp_us < 1.0):
            global_regime = "Stagflation ⚠️"
        else:
            global_regime = "Normales Marktregime 🟡"
            
        import dashboard_ui
        def render_market():
            st.metric("Globale Marktphase", plain_text(f"{global_regime} (VIX: {vix:.1f})" if vix is not None else global_regime))

        if hasattr(dashboard_ui, "render_strength") and hasattr(live_data, "strength_snapshot"):
            dashboard_ui.render_strength(st, render_market)
        else:
            st.info("Währungsübersicht wird aktualisiert. Bitte die Seite neu laden.")
        st.markdown("---")
    
    # ----------------- TAB 2: FUNDAMENTAL SCORE & DEEP-DIVE -----------------
    # During a rolling update the running server may still have the previous
    # table schema in memory. Keep the primary quotes usable in that case.
    bond_rows = live_data.bond_table(factor_rows)
    archived_yields = None
    try:
        from signal_history import load_yield_points
    except ImportError:
        load_yield_points = None
    if load_yield_points is not None and hasattr(live_data, "_bond_changes"):
        try:
            archived_yields = load_yield_points(Path(__file__).with_name("live_signals.json"))
            bond_rows = live_data.bond_table(factor_rows, archived_yields)
        except (OSError, ValueError, RecursionError):
            pass
    for bond in bond_rows:
        bond.setdefault("Vergleichstag 1W", "—")
        bond.setdefault("Vergleichstag 1M", "—")

    import yield_panel
    # A pinned directory with a missing batch is a failed live load. Only
    # stand-alone unpinned tables use the compatibility presentation.
    pinned_bonds = (hasattr(yield_panel, "prepare_live") and hasattr(live_data, "_RENDER_INPUT")
                    and (live_data._RENDER_INPUT.get() is not None
                         or live_data._RENDER_DIRECTORY.get() is not None))
    if pinned_bonds:
        active_curves = yield_panel.prepare_live(bond_rows, factor_rows, points=archived_yields)
    elif hasattr(yield_panel, "_gap_reason") and hasattr(live_data, "_archive_rate"):
        active_curves = yield_panel.prepare(bond_rows, factor_rows, points=archived_yields)
    else:
        active_curves = yield_panel.prepare(bond_rows, factor_rows)
    with tab2, st.container():
        st.header("CORE-Details")
        st.caption("Detaillierte Aufschlüsselung der makroökonomischen Faktoren, Berechnungsformeln und Zeitreihen für jede der 8 G8-Währungen.")
        
        sel_curr_fund = st.selectbox("Wähle eine Währung zur Tiefenanalyse:", list(CURRENCIES.keys()), index=0, key="deepdive_curr_sel")
        f_score_d, reg_d, core_d, corr_d, cats_d = compute_currency_professional_score_and_regime(sel_curr_fund)
        details_f = cats_d
        
        st.write(f"### Detaillierte Kennzahlen für {sel_curr_fund} ({CURRENCIES[sel_curr_fund]['name']})")
        st.caption(currency_coverage_caption(details_f))
        
        # A reloaded app can briefly share a worker with the previous data reader.
        gap_labels = getattr(live_data, "factor_gap_labels", None)
        def explain_gaps(code, scores):
            if not callable(gap_labels) or not use_live_core_cache():
                return {}
            return gap_labels(factor_rows, code, scores)

        detail_notes = explain_gaps(sel_curr_fund, cats_d)
        col_fd1, col_fd2, col_fd3, col_fd4, col_fd5 = st.columns(5)
        with col_fd1:
            st.metric("Geldpolitik (35%)", f"{format_score(cats_d.get('Geldpolitik'))}")
            if "Geldpolitik" in detail_notes:
                st.caption(detail_notes["Geldpolitik"])
        with col_fd2:
            st.metric("Inflation (20%)", f"{format_score(cats_d.get('Inflation'))}")
            if "Inflation" in detail_notes:
                st.caption(detail_notes["Inflation"])
        with col_fd3:
            st.metric("Arbeitsmarkt (20%)", f"{format_score(cats_d.get('Arbeitsmarkt'))}")
            if "Arbeitsmarkt" in detail_notes:
                st.caption(detail_notes["Arbeitsmarkt"])
        with col_fd4:
            st.metric("PMI (20%)", f"{format_score(cats_d.get('PMI'))}")
            if "PMI" in detail_notes:
                st.caption(detail_notes["PMI"])
        with col_fd5:
            st.metric("GDP (5%)", f"{format_score(cats_d.get('GDP'))}")
            if "GDP" in detail_notes:
                st.caption(detail_notes["GDP"])
            
        st.write("")
        
        # Keep the factor values readable in a full-width flow.
        col_deep1, col_deep2 = st.container(), st.container()
        with col_deep1, st.container():
            st.subheader("Rohdaten & Indikatoren")
            observations = details_f.get("_observations", {})
            live_metrics = use_live_core_cache()
            if live_metrics:
                observations = {factor: live_core_observation_for_display(details_f, factor)
                                for factor in CORE_FACTOR_WEIGHTS}
                st.caption("N/A bedeutet, dass ein geprüfter Wert fehlt. Die Statuszeile nennt den Grund. "
                           "Quelle und Bezugsdatum können sich noch auf einen älteren Stand beziehen.")
            rate_val = observations.get("Geldpolitik", {}).get("policy_rate")
            y2_val = observations.get("Geldpolitik", {}).get("yield_2y")
            cpi_val = observations.get("Inflation", {}).get("value")
            unemp_val = observations.get("Arbeitsmarkt", {}).get("value")
            pmi_val = observations.get("PMI", {}).get("value")
            gdp_val = observations.get("GDP", {}).get("value")

            from dashboard_ui import format_macro_rate
            raw_metrics = [
                {"Kategorie": "Zentralbank Leitzins", "Wert": format_policy_rate(rate_val), "Modell-Score": f"{format_score(cats_d.get('Geldpolitik'))} (Blended)"},
                {"Kategorie": "2Y Sovereign Yield", "Wert": f"{y2_val:.3f}%" if y2_val is not None else "N/A", "Modell-Score": f"{format_score(cats_d.get('Geldpolitik'))} (Blended)"},
                {"Kategorie": live_data.inflation_index(sel_curr_fund) + " zum Vorjahr", "Wert": format_macro_rate(cpi_val, compact=True), "Modell-Score": f"{format_score(cats_d.get('Inflation'))}"},
                {"Kategorie": "Arbeitslosenquote", "Wert": format_macro_rate(unemp_val, compact=True), "Modell-Score": f"{format_score(cats_d.get('Arbeitsmarkt'))}"},
                {"Kategorie": "PMI Einkaufsmanagerindex", "Wert": f"{pmi_val:.1f}" if pmi_val is not None else "N/A", "Modell-Score": f"{format_score(cats_d.get('PMI'))}"},
                {"Kategorie": "Reales BIP-Wachstum (YoY)", "Wert": format_macro_rate(gdp_val, compact=True), "Modell-Score": f"{format_score(cats_d.get('GDP'))}"}
            ]
            for row, factor in zip(raw_metrics, ("Geldpolitik", "Geldpolitik", "Inflation", "Arbeitsmarkt", "PMI", "GDP")):
                observation = observations.get(factor, {})
                row["Quelle"] = observation.get("source") or "N/A"
                row["Bezugsdatum"] = str(observation.get("date") or "N/A")
                row["Status"] = observation.get("_display_status") or "Historische Berechnung"
                # Freshness of the monetary observation refers to the bond quote.
                # The policy rate has its own check and is displayed separately.
                if (live_metrics and row is not raw_metrics[0] and row["Wert"] != "N/A"
                        and details_f.get("_freshness", {}).get(factor) == "AGING"):
                    row["Status"] += " · Älterer Stand"
                if factor == "PMI":
                    row["Quelle"] = " / ".join(str(observation.get(f"{c}_src") or "N/A") for c in ("m", "s"))
                    row["Bezugsdatum"] = " / ".join(str(observation.get(f"{c}_ref") or "N/A") for c in ("m", "s"))
            # The monetary factor stores the 2Y observation; do not attribute
            # that source/date to the independently verified policy rate.
            raw_metrics[0]["Quelle"] = "Verified Policy Rate Center"
            raw_metrics[0]["Bezugsdatum"] = "Siehe Policy Rate Center"
            if live_metrics:
                from dashboard_ui import policy_indicator
                policy_view = _policy_official_display(
                    sel_curr_fund, rates_obj.get(sel_curr_fund),
                    details_f.get("_blocking_reasons", {}).get("Geldpolitik"))
                raw_metrics[0].update(policy_indicator(
                    policy_view, POLICY_RATE_DEFINITIONS[sel_curr_fund], rate_val,
                    format_score(cats_d.get("Geldpolitik")) if y2_val is not None else None))
                if pmi_val is None:
                    raw_metrics[4].update({"Quelle": "Originalreihen gesperrt", "Bezugsdatum": "—"})
                if y2_val is None:
                    raw_metrics[1]["Modell-Score"] = "Geldpolitik gesperrt"
                elif raw_metrics[0]["Modell-Score"] != "Kein Einzel-Score":
                    raw_metrics[1]["Modell-Score"] = f"{format_score(cats_d.get('Geldpolitik'))} (mit Leitzins)"
                else:
                    raw_metrics[1]["Modell-Score"] = "Kein gemeinsamer Zinsnachweis"
            render_table(st, pd.DataFrame(raw_metrics)[["Kategorie", "Wert", "Status", "Modell-Score", "Quelle", "Bezugsdatum"]],
                         hide_index=True, use_container_width=True, title='Rohdaten & Indikatoren', key="fx_table_raw_core",
                         policy_currency=sel_curr_fund if live_metrics else None, layout="records")
    
            st.subheader("Trend & Momentum")
            if use_live_core_cache():
                st.caption("Die Änderungen der Zweijahresrendite stehen in Basispunkten (BP). "
                           "Die Vergleichstage findest du unter Renditen & Laufzeiten. Fehlende Werte bleiben offen.")
                if pinned_bonds and hasattr(yield_panel, "recheck_live"):
                    yield_panel.recheck_live(bond_rows, active_curves)
                current_bond = next((r for r in bond_rows if r["Währung"] == sel_curr_fund), {})
                trend_metrics = []
                for horizon in ("1W", "1M"):
                    label = f"Veränderung {horizon} (2Y)"
                    trend_metrics.append({"Faktor": label, "Wert": current_bond.get(label, "N/A"),
                                          "Vergleichstag": current_bond.get("Vergleichstag " + horizon, "—"),
                                          "Währung": sel_curr_fund,
                                          "Beobachtungstag": current_bond.get("Beobachtungstag", "—"),
                                          "Status (2Y)": current_bond.get("Status (2Y)", "Gesperrt"),
                                          "Datenhinweis": current_bond.get("Datenhinweis", "Keine bestätigte Rendite.")})
                st.caption(current_bond.get("Datenhinweis", ""))
                st.caption("Weitere Trendpunkte und die Modellkorrektur werden im Live-Betrieb nicht berechnet.")
            else:
                y_trends = get_yield_trends(sel_curr_fund)
                cpi_trend_pts = get_series_trend_points(CPI_SERIES.get(sel_curr_fund, "CPIAUCSL"), datetime.now().strftime("%Y-%m-%d"))
                unemp_trend_pts = get_series_trend_points(UNEMP_SERIES.get(sel_curr_fund, "UNRATE"), datetime.now().strftime("%Y-%m-%d"), reverse=True)
                # Employment and business survey proxies cannot substantiate a PMI trend.
                pmi_trend_pts = None
                gdp_trend_pts = get_series_trend_points(GDP_SERIES.get(sel_curr_fund, "GDPC1"), datetime.now().strftime("%Y-%m-%d"))

                trend_metrics = [
                    {"Faktor": "2Y Sovereign Yield (1W Change)", "Wert": f"{y_trends.get('chg_1w', 0.0):+.3f}%" if y_trends.get('chg_1w') is not None else "N/A"},
                    {"Faktor": "2Y Sovereign Yield (1M Change)", "Wert": f"{y_trends.get('chg_1m', 0.0):+.3f}%" if y_trends.get('chg_1m') is not None else "N/A"},
                    {"Faktor": "2Y Sovereign Yield (3M Change)", "Wert": f"{y_trends.get('chg_3m', 0.0):+.3f}%" if y_trends.get('chg_3m') is not None else "N/A"},
                    {"Faktor": "Inflation (CPI Trend Points)", "Wert": f"{cpi_trend_pts:+.1f} pts" if cpi_trend_pts is not None else "N/A"},
                    {"Faktor": "Arbeitsmarkt (Unemp Trend Points)", "Wert": f"{unemp_trend_pts:+.1f} pts" if unemp_trend_pts is not None else "N/A"},
                    {"Faktor": "PMI Trend Points", "Wert": f"{pmi_trend_pts:+.1f} pts" if pmi_trend_pts is not None else "N/A"},
                    {"Faktor": "GDP Trend Points", "Wert": f"{gdp_trend_pts:+.1f} pts" if gdp_trend_pts is not None else "N/A"},
                    {"Faktor": "Gesamte Trend-Korrektur (Trend Score)", "Wert": f"{details_f['_trend_score']:+.2f}" if details_f.get('_trend_score') is not None and details_f.get('_context_status') != "NOT_COLLECTED" else "N/A"}
                ]
            render_table(st, pd.DataFrame(trend_metrics), hide_index=True, use_container_width=True, title='Trend & Momentum', key="fx_table_trends", layout="records")
            
        with col_deep2, st.expander("Modell, Gewichtung & Kontext", expanded=False):
            st.subheader("Modell & Gewichtung")
            f_score_str = format_score(f_score_d)
            core_str = format_score(core_d)
            score_label = "Score (nur CORE; Context nicht geprüft)" if details_f.get("_context_status") == "NOT_COLLECTED" else "Gesamt-Score (Final Score)"
            st.write(f"- **{score_label}:** `{f_score_str}`")
            st.write(f"- **BASE CORE Score:** `{core_str}`")
            context_checked = details_f.get("_context_status") != "NOT_COLLECTED"
            if context_checked:
                st.write(f"- **Trend-Faktoren (Trend Score):** `{format_score(details_f.get('_trend_score'))}`")
                st.write(f"- **Surprise-Faktoren (Surprise Score):** `{format_score(details_f.get('_surprise_score'))}`")
                st.write(f"- **Positionierungs- & Context-Score:** `{format_score(corr_d)}`")
            else:
                st.caption("Das Live-Modell berechnet keine Zusatzpunkte für Trend, Überraschungen oder Positionierung. "
                           "Renditeänderungen und COT-Berichte dienen der Einordnung.")
            st.write(f"- **Markt-Regime:** `{plain_text(reg_d)}`")
            st.write(f"- **Model Version:** `{CURRENT_MODEL_VERSION}` (Schema: `2.0`)")
            
            st.subheader("Aktualität & Datenqualität")
            coverage = finite_number(details_f.get("_completeness"))
            coverage_label = f"{coverage:g}%" if coverage is not None and 0 <= coverage <= 100 else "Ungeprüft"
            st.write(f"- **Gewichtete CORE-Abdeckung:** `{coverage_label}`")
            freshness_map = details_f.get("_freshness", {})
            for factor, status in freshness_map.items():
                badge_color = "🟢" if normalized_freshness(status) == "FRESH" else "🟡" if normalized_freshness(status) == "AGING" else "🔴"
                st.write(f"- **{factor} Freshness:** `{plain_text(status)}`")
                
            if details_f.get("_missing"):
                st.warning(f" Fehlende/Stale Faktoren: {', '.join(details_f.get('_missing'))}")
            elif (coverage != 100 or any(finite_number(details_f.get(factor)) is None
                                         or normalized_freshness(freshness_map.get(factor)) not in ("FRESH", "AGING")
                                         for factor in CORE_FACTOR_WEIGHTS)):
                st.warning("Die vollständige Prüfung aller CORE-Faktoren ist nicht belegt.")
            elif any(normalized_freshness(status) == "AGING" for status in freshness_map.values()):
                st.warning('Alle CORE-Faktoren verfügbar; einzelne Beobachtungen sind AGING. Die Datumsangaben oben beachten.')
            else:
                st.success('Alle CORE-Faktoren vollständig und innerhalb ihrer Aktualitätsgrenzen.')
    
            st.subheader("Ergänzender Kontext")
            if use_live_core_cache():
                if pinned_bonds and hasattr(yield_panel, "recheck_live"):
                    yield_panel.recheck_live(bond_rows, active_curves)
                curve_labels = ("5Y Rendite", "10Y Rendite", "5Y minus 2Y", "10Y minus 5Y", "10Y minus 2Y")
                for label in curve_labels:
                    value = current_bond.get(label)
                    if value not in (None, "", "N/A", "—"):
                        st.write(f"- **{label}** · `{value}`")
                if any(current_bond.get(label) in (None, "", "N/A", "—") for label in curve_labels):
                    st.caption("Renditekurve unvollständig. Für fehlende Laufzeiten und Abstände "
                               "liegen keine gemeinsam geprüften Tageswerte vor. Details unter „Renditen & Laufzeiten“.")
                if sel_curr_fund == "EUR" and "EUR" in active_curves:
                    st.caption("Source: Deutsche Bundesbank. Deutsche Referenzpapiere. Abstände selbst berechnet.")
                if current_bond.get("Beobachtungstag") not in (None, "", "N/A", "—"):
                    st.caption("Beobachtungstag " + current_bond["Beobachtungstag"] + " · Ohne Einfluss auf CORE")
            else:
                y5_det = get_yield_details(sel_curr_fund, YIELD_5Y_SERIES, FRED_KEY)
                y5_val = y5_det.get("value") if y5_det else None
                st.write(f"- **5Y Rendite** · `{y5_val:.3f}%`" if y5_val is not None else "- **5Y Rendite** · `N/A`")
            oecd_exp = get_inflation_expectations_data(sel_curr_fund)
            oecd_val = oecd_exp.get("oecd_expectation") if oecd_exp else None
            
            if oecd_val is not None:
                st.write(f"- **OECD-Inflationserwartung** · `{oecd_val:.2f}%`")
            else:
                st.caption("Für die OECD-Inflationserwartung fehlt eine geprüfte Reihe im Live-Datensatz.")
    
    # ----------------- TAB 3: INTEREST RATES & 2Y YIELDS -----------------
    with tab3, st.container():
        st.header("Zinsen & Staatsanleihen")
        st.caption("Leitzinsen und Staatsanleihen der acht Währungen. Ein bestätigter Leitzins bleibt auch bei fehlender Zweijahresrendite sichtbar.")
        if use_live_core_cache():
            st.caption("Für CORE zählen der Leitzins und die Zweijahresrendite. Längere Laufzeiten dienen der Einordnung.")
        
        rates_data = {}
        for curr, info in CURRENCIES.items():
            r_val, bps_chg, src = get_country_rate(info["wb_code"], FRED_KEY, live_display=use_live_core_cache())
            rates_data[curr] = {
                "rate": r_val,
                "bps_change": bps_chg,
                "source": src
            }
            
        df_rates_plot = pd.DataFrame([
            {"Zentralbank": curr, "Zinssatz": data["rate"],
             "Change": data["bps_change"], "Quelle": data["source"]}
            for curr, data in rates_data.items()
        ])
        manual_policy_display = df_rates_plot["Quelle"].eq("MANUAL OVERRIDE").any()
        if manual_policy_display:
            manual_codes = df_rates_plot.loc[df_rates_plot["Quelle"].eq("MANUAL OVERRIDE"), "Zentralbank"]
            st.warning("Manuelle Leitzinsen im Diagramm für " + ", ".join(manual_codes) + ". "
                       "Der Live-CORE verwendet weiterhin ausschließlich den zentral geprüften Datensatz.")
        
        fig_rates_g8 = go.Figure()
        fig_rates_g8.add_trace(go.Bar(
            x=df_rates_plot["Zentralbank"],
            y=df_rates_plot["Zinssatz"],
            marker_color=[('#606973' if st.context.theme.type == 'light' else '#a4a8ae') if finite_number(r) is None else ('#397863' if st.context.theme.type == 'light' else '#81b8a4') if r > 4.0 else ('#8b6a2f' if st.context.theme.type == 'light' else '#d2b37d') if r > 1.5 else ('#ab4f4a' if st.context.theme.type == 'light' else '#d18c89') for r in df_rates_plot["Zinssatz"]],
            text=[format_policy_rate(r) for r in df_rates_plot["Zinssatz"]],
            textposition='auto',
            customdata=df_rates_plot["Quelle"],
            hovertemplate="<b>%{x}</b><br>Zinssatz · %{text}<extra></extra>",
            name="Zinssatz"
        ))
        fig_rates_g8.update_layout(
            title=("<b>Leitzinsansicht · manuelle Werte enthalten</b>" if manual_policy_display
                   else "<b>Zentralbank-Leitzinsen der G8</b>"),
            paper_bgcolor='rgba(0,0,0,0)',
            plot_bgcolor='rgba(0,0,0,0)',
            font=dict(family="Arial, Helvetica, sans-serif", color="#363b42" if st.context.theme.type == "light" else "#d9dde1", size=12),
            xaxis=dict(showgrid=False, tickangle=0, linecolor="rgba(128,128,128,0.2)"),
            yaxis=dict(showgrid=True, gridcolor='rgba(128,128,128,0.12)', linecolor="rgba(128,128,128,0.2)"),
            height=300,
            margin=dict(l=10, r=10, t=40, b=10)
        )
        render_chart(st, fig_rates_g8, use_container_width=True)
        if df_rates_plot["Zinssatz"].isna().any():
            st.caption("Für nicht bestätigte Leitzinsen wird kein Balken angezeigt. Gründe stehen in der Seitenleiste unter „Verifizierte Leitzinsen“.")
        
        st.subheader("Renditen & Laufzeiten")
        if pinned_bonds and hasattr(yield_panel, "recheck_live"):
            yield_panel.recheck_live(bond_rows, active_curves)
        yield_panel.render(st, active_curves)
        # Keep older card templates readable during a rolling release.
        st.markdown('<style>section[aria-label="Renditen & Laufzeiten"] .fx-record-facts > div:has(.fx-unavailable)'
                    '{display:none}</style>', unsafe_allow_html=True)
        st.caption("Änderung der Zweijahresrendite in Basispunkten (BP). 100 BP entsprechen einem Prozentpunkt. "
                   "Verglichen wird mit dem Stand genau sieben Tage oder einen Kalendermonat zuvor, "
                   "bei kürzeren Monaten mit dem Monatsende. Fehlt für den Vergleichstag ein geprüfter Archivwert, "
                   "bleibt die Änderung offen. Die Vergleiche fließen nicht in den CORE-Score ein.")
        st.caption("Bei N/A nennt die jeweilige Karte den Grund. Die Differenzen vergleichen Laufzeiten desselben Marktes und Stichtags.")
        bond_display = (0, 3, 1, 12, 4, 5, 16, 17, 6, 7, 13, 8, 14, 9, 18, 10)
        if bond_rows and "Alter der Rendite" in bond_rows[0]:
            st.caption("Das Alter zählt Kalendertage vom Beobachtungstag bis zum angegebenen Datum am Markt. "
                       "Die Prüfzeit des Faktors kann später liegen. Sie belegt keine genaue Veröffentlichungszeit.")
            bond_display = (0, 3, 1, 12, 19, 20, 21, *bond_display[4:])
        if pinned_bonds and hasattr(yield_panel, "recheck_live"):
            yield_panel.recheck_live(bond_rows, active_curves)
        render_table(st, bond_rows, title="Renditen & Laufzeiten",
                     key="fx_table_bonds", display_columns=bond_display)
        with st.expander("Zweijahresrenditen bei den Herausgebern prüfen"):
            st.caption("Die Links öffnen externe Quellen. Für den Geldpolitik-Score sind Leitzins und "
                       "passende nominale Zweijahresrendite erforderlich. Die Links lösen keinen Import aus.")
            st.markdown("**CAD** · [Bank of Canada](https://www.bankofcanada.ca/rates/interest-rates/lookup-bond-yields/) "
                        "· Tägliche Benchmark V39051. Die Rechte für die öffentliche Weiterverwendung sind offen.")
            st.markdown("**GBP** · [UK Debt Management Office](https://www.dmo.gov.uk/data/gilt-market/historical-prices-and-yields/) "
                        "· Einzelne Gilts sind dokumentiert. Die Auswahl der Zweijahresanleihe und der Wechsel zum Folgetitel sind offen.")
            st.markdown("**CHF** · [Schweizerische Nationalbank](https://data.snb.ch/en/topics/ziredev/cube/rendeiduebd) "
                        "· Die geschätzten Spotzinsen haben eine andere Berechnungsgrundlage als die gesuchte Schlussrendite.")
            st.markdown("**AUD** · [Reserve Bank of Australia](https://www.rba.gov.au/statistics/tables/) "
                        "· Tabelle F2 enthält Tageswerte und erscheint wöchentlich. Die Vergleichbarkeit der Berechnung ist offen.")
            st.markdown("**NZD** · [Reserve Bank of New Zealand](https://www.rbnz.govt.nz/statistics/series/exchange-and-interest-rates/wholesale-interest-rates) "
                        "· Für Tabelle B2 fehlen die Bestätigung der genauen Schlussreihe und der erlaubte automatische Zugriff.")

    # ----------------- TAB 4: INFLATION / CPI -----------------
    with tab4, st.container():
        st.header("Inflation")
        st.caption("Änderung zum Vorjahr. Eurozone und Schweiz verwenden den harmonisierten "
                   "Verbraucherpreisindex (HVPI), die übrigen Länder den nationalen Index (VPI). "
                   "Neuseeland veröffentlicht Quartalswerte. Die Bezugszeiträume können abweichen.")
        render_table(st, live_data.inflation_table(factor_rows), title='Inflation', key="fx_table_inflation")
        from ppi_us import render_us_ppi
        from ppi_international import render_national_ppi
        ppi_now = live_data.now_utc()
        render_us_ppi(st, ppi_now)
        render_national_ppi(st, ppi_now)

    # ----------------- TAB 5: LABOUR MARKET -----------------
    with tab5, st.container():
        st.header("Arbeitsmarkt")
        st.caption("Arbeitslosenquoten nach nationaler Definition. Die Bezugszeiträume können abweichen. "
                   "Die Einordnung verwendet 6 % als Schwelle und ist keine amtliche Bewertung.")
        unemp_rows = live_data.macro_table(factor_rows, "Arbeitsmarkt")
        render_table(st, pd.DataFrame(unemp_rows), hide_index=True, use_container_width=True, title='Arbeitsmarkt', key="fx_table_labour")
    
    # ----------------- TAB 6: PMI (MANUFACTURING & SERVICES) -----------------
    with tab6, st.container():
        st.header("Einkaufsmanagerindizes")
        st.caption("Werte über 50 zeigen eine Zunahme gegenüber dem Vormonat, Werte unter 50 einen Rückgang. Bei 50 bleibt die Aktivität unverändert.")

        st.info("Für den PMI müssen beide saisonbereinigten Originalreihen für denselben Berichtsmonat vorliegen. "
                "Die endgültigen Ausgaben und die Nutzungsrechte müssen bestätigt sein. "
                "Ein Gesamtindex über beide Branchen ersetzt keine der beiden Reihen.")
        required_surveys = {
            "USD": "ISM Manufacturing PMI und ISM Services PMI",
            "EUR": "S&P Global Eurozone Manufacturing und Services Business Activity",
            "GBP": "S&P Global UK Manufacturing und Services Business Activity",
            "JPY": "S&P Global Japan Manufacturing und Services Business Activity",
            "CHF": "procure.ch / UBS Industrie- und Dienstleistungs-PMI",
            "CAD": "S&P Global Canada Manufacturing und Services Business Activity",
            "AUD": "S&P Global Australia Manufacturing und Services Business Activity",
            "NZD": "BNZ / BusinessNZ Manufacturing PMI und Services PSI",
        }
        survey_notes = {
            "USD": "Der vollständige ISM Services PMI zählt. Business Activity ist hier nur ein Teilindex.",
            "CHF": "Beide saisonbereinigten Branchenindizes stehen im selben Bericht.",
            "NZD": "PMI und PSI erscheinen getrennt. Erst die zweite Ausgabe vervollständigt den Monat.",
        }
        sp_note = "Für Dienstleistungen zählt der Services Business Activity Index, auch im Composite-Bericht."
        pmi_rows = []
        for row in factor_rows:
            if row["Faktor"] != "PMI":
                continue
            curr = row["Währung"]
            pmi_rows.append({"Währung": curr,
                             "Status": row["Status"],
                             "Benötigte Originalreihen": required_surveys[curr],
                             "Auswahl der Reihen": survey_notes.get(curr, sp_note),
                             "Grund": row["Grund"] if row["Status"] == "Gesperrt" else "—"})
        render_table(st, pd.DataFrame(pmi_rows), hide_index=True, title="PMI-Datenstatus", key="fx_table_pmi_status")
        with st.expander("PMI-Originalberichte öffnen"):
            st.caption("Die Herausgeber zeigen die Berichte auf ihren eigenen Seiten. "
                       "Die Links übertragen keine Werte in den Score. Prüfe jeweils den Berichtsmonat und den endgültigen Stand.")
            st.markdown("**USD** · [ISM Manufacturing und Services](https://www.ismworld.org/supply-management-news-and-reports/reports/ism-pmi-reports/) "
                        "· Eine Anmeldung kann erforderlich sein.")
            st.markdown("**CHF** · [procure.ch für Industrie und Dienstleistungen](https://www.procure.ch/verband/service/pmi-industriedienstleistung)")
            st.markdown("**NZD** · BusinessNZ · [Industrie (PMI)](https://businessnz.org.nz/pmi) "
                        "· [Dienstleistungen (PSI)](https://businessnz.org.nz/psi)")
            st.markdown("**S&P Global · Archiv für November 2026**")
            st.caption("Für den Euroraum steht der Services Business Activity Index im Composite-Bericht. "
                       "Der Gesamtwert des Composite umfasst beide Branchen.")
            publisher = "https://www.pmi.spglobal.com/Public/Home"
            for region, manufacturing, services in (
                ("EUR · Euroraum", "b5607d94a38440ef93eac2f5ccac6923", "491cbaa7d0284285b3de98ca289c577a"),
                ("GBP · Großbritannien", "a97de0368eb24384a9258ea14ed42516", "8cae309c69e04043b2f3145dc1daefdb"),
                ("JPY · Japan", "4dd8e136c1c042e79f6d34b0471a0979", "9b9dc478a5294306a1c6210020f3ccdf"),
                ("CAD · Kanada", "9d8ff42372f546d6a61c6546562feac6", "1eefd1ed25b74a5ab5c4e8fcff9e9e2e"),
                ("AUD · Australien", "2c8abd9fd32349fcabadeb4107ccbfc4", "f879f5548b0245ba9734daeea2996309"),
            ):
                st.markdown(f"**{region}** · [Industrie]({publisher}/PressRelease/{manufacturing}) "
                            f"· [Dienstleistungen]({publisher}/PressRelease/{services})")

    # ----------------- TAB 7: GDP GROWTH -----------------
    with tab7, st.container():
        st.header("Reales Wirtschaftswachstum")
        st.caption("Veränderung zum Vorjahresquartal. Die Klassifikation verwendet die Schwellen "
                   "0,5 % und 2 % und ist keine amtliche Bewertung.")
        gdp_rows = live_data.macro_table(factor_rows, "GDP")
        render_table(st, pd.DataFrame(gdp_rows), hide_index=True, use_container_width=True, title='Reales BIP', key="fx_table_gdp")
    
    # ----------------- TAB 8: MARKET REGIME & MACRO FACTORS -----------------
    with tab8, st.container():
        st.header("Marktkontext")
        from ecb_daily import render_daily
        render_daily(st, lambda: load_daily_reference(live_data.selected_live_directory().name))
        if operator_is_authorized():
            from ecb_reference import render_reference
            render_reference(st, operator_authorized=True)
        st.caption("Globales Marktregime, Volatilität (VIX), Rohstoffeinflüsse und strukturelle Makrokorrekturen (Leistungsbilanz & Staatsverschuldung).")
        
        vix = get_vix_value()
        cpi_us = get_cpi_yoy_value("USD") if vix is not None else None
        gdp_us = get_gdp_yoy_value("USD") if vix is not None else None
        
        if vix is None:
            current_regime = "Unbekannt · VIX nicht geprüft"
            regime_desc = "Für den VIX liegt kein zentral geprüfter Live-Wert vor. Eine Risikoeinstufung wird deshalb nicht angezeigt."
        elif vix > 22.0:
            current_regime = "Risk-Off 🛡️"
            regime_desc = "Erhöhte Volatilität und Risikoaversion. Sichere Häfen (USD, CHF, JPY) tendieren zur Stärke."
        elif cpi_us is None or gdp_us is None:
            current_regime = "Unbekannt · US-Inflation oder BIP fehlt"
            regime_desc = "Für die Einordnung fehlen bestätigte US-Makrodaten."
        elif vix < 14.0 and (gdp_us is not None and gdp_us > 1.5):
            current_regime = "Risk-On / Inflationary Growth 🚀"
            regime_desc = "Risikobereitschaft am Markt ist hoch. Wachstums- und Rohstoffwährungen (AUD, NZD, CAD) sind gefragt."
        elif (cpi_us is not None and cpi_us > 3.0) and (gdp_us is not None and gdp_us < 1.0):
            current_regime = "Stagflation ⚠️"
            regime_desc = "Hohe Inflation bei stagnierendem Wirtschaftswachstum. Schwieriges Umfeld für Risikoanlagen."
        else:
            current_regime = "Normales Marktregime 🟡"
            regime_desc = "Standard-Marktumfeld ohne extreme Risikoverteilungen."
            
        col_reg1, col_reg2 = st.columns([1, 2])
        with col_reg1:
            st.metric("Aktueller VIX Index", f"{vix:.2f}" if vix is not None else "Nicht verfügbar")
            st.metric("Regime-Einstufung", plain_text(current_regime))
        with col_reg2:
            st.markdown("### Einordnung der Marktphase")
            st.write(regime_desc)
            
        st.write("")
        st.subheader("Rohstoffkontext · AUD, CAD, NZD")
        if use_live_core_cache():
            st.caption("Die Tabelle zeigt feste Währungstypen. Eine aktuelle Sensitivität gegenüber Öl, Kupfer "
                       "oder Agrarpreisen wird im Live-Modell nicht gemessen. Der Korrekturfaktor bleibt deshalb offen.")
        else:
            st.caption("Korrekturfaktoren für rohstoffgebundene G8-Währungen (Öl, Kupfer, Milch/Agrar).")
        
        com_rows = []
        for c in ["AUD", "CAD", "NZD", "USD", "EUR", "GBP", "JPY", "CHF"]:
            c_score, _, _, corr_val, c_details = compute_currency_professional_score_and_regime(c)
            com_rows.append({
                "Währung": f"{c}",
                "Struktur-Korrekturfaktor": ("N/A" if c_details.get("_context_status") == "NOT_COLLECTED"
                                            else format_score(corr_val)),
                "Typ": "Rohstoffwährung" if c in ["AUD", "CAD", "NZD"] else "Sicherer Hafen" if c in ["USD", "CHF", "JPY"] else "Standard"
            })
        render_table(st, pd.DataFrame(com_rows), hide_index=True, use_container_width=True,
                     title='Rohstoffkontext', key="fx_table_context",
                     display_columns=(0, 2) if use_live_core_cache() else None)
    
    # ----------------- TAB 9: OFFICIAL RELEASES AND NEWS -----------------
    with tab9, st.container():
        st.header("Wirtschaftskalender & News")
        swing_snapshot = None
        try:
            from calendar_panel import render_release_calendar
        except ModuleNotFoundError as error:
            if error.name not in ("calendar_panel", "calendar_view"):
                raise
            st.info("Der Kalender wird aktualisiert. Bitte die Seite in Kürze neu laden.")
        else:
            swing_snapshot = render_release_calendar(st, base_curr, quote_curr)
        st.subheader("Weitere Ereignisse prüfen")
        st.markdown("Weitere Zinsentscheidungen, Reden und kurzfristige Meldungen können fehlen. "
                    "Prüfen Sie vor einer Entscheidung die Originalquellen und den "
                    "[externen Wirtschaftskalender von Forex Factory](https://www.forexfactory.com/calendar).")
        st.caption("Kalender und Meldungen haben keinen Einfluss auf den CORE-Score.")

    # ----------------- TAB 10: FX PAIR DIVERGENCE ANALYZER -----------------
    with tab10, st.container():
        st.header("Paaranalyse")
        st.caption("Paar-Signale erfordern 100% CORE-Abdeckung beider Währungen. Vollständigkeit ist keine Garantie für Datenrichtigkeit oder Handelserfolg.")
        
        col_pa1, col_pa2 = st.columns(2)
        for key, value in (("pair_div_base", base_curr), ("pair_div_quote", quote_curr)):
            if st.session_state.get(key) != value:
                st.session_state[key] = value
        with col_pa1:
            base_sel = st.selectbox("Basis-Währung (Base)", choices, key="pair_div_base",
                                    on_change=sync_pair_side, args=("pair_div_base", "sidebar_base"))
        with col_pa2:
            quote_sel = st.selectbox("Quote-Währung (Quote)", choices, key="pair_div_quote",
                                     on_change=sync_pair_side, args=("pair_div_quote", "sidebar_quote"))

        if base_sel == quote_sel:
            st.warning('Bitte wählen Sie zwei unterschiedliche Währungen aus.')
        else:
            b_score, b_reg, b_core, b_corr, b_details = compute_currency_professional_score_and_regime(base_sel)
            q_score, q_reg, q_core, q_corr, q_details = compute_currency_professional_score_and_regime(quote_sel)
            
            b_score_str = format_score(b_score)
            q_score_str = format_score(q_score)
            badge_name, badge_color, sig_val, s_code = get_pair_signal_and_badge(base_sel, quote_sel)
            
            st.write(f"### Paar-Divergenz: {base_sel} vs {quote_sel}")
            render_bias_box(sig_val, base_sel, quote_sel, b_core, q_core, s_code)
            if s_code == "INSUFFICIENT DATA":
                blocked_rows = []
                for currency, details in ((base_sel, b_details), (quote_sel, q_details)):
                    if details.get("_live_checked") is False:
                        blocked_rows.append({"Währung": currency, "Faktor": "Datensatz",
                                             "Sperrgrund": "Kein abgeschlossener Live-Datensatz"})
                    reasons = details.get("_blocking_reasons", {})
                    reasons = reasons if isinstance(reasons, dict) else {}
                    for factor in CORE_FACTOR_WEIGHTS:
                        if finite_number(details.get(factor)) is None:
                            reason = str(reasons.get(factor) or "CORE-Faktor nicht freigegeben")
                            if reason.startswith(f"{factor}:"):
                                reason = reason[len(factor) + 1:].strip()
                            blocked_rows.append({"Währung": currency, "Faktor": factor,
                                                 "Sperrgrund": reason})
                st.subheader("Sperrgründe für dieses Paar")
                if blocked_rows:
                    render_table(st, blocked_rows, hide_index=True, use_container_width=True, title='Sperrgründe für dieses Paar', key="fx_table_pair_blocks")
                else:
                    st.caption("Die CORE-Freigabe wurde beim Lesen neu bewertet. Bitte die Ansicht aktualisieren.")
            
            if swing_snapshot:
                try:
                    from swing_review import render_swing
                except ModuleNotFoundError as error:
                    if error.name != "swing_review":
                        raise
                    st.info("Das Thesenblatt wird aktualisiert. Bitte die Seite in Kürze neu laden.")
                else:
                    render_swing(st, swing_snapshot, base_sel, quote_sel, cot_live_rows)
            else:
                st.caption("Swing-Beobachtung wartet auf einen geprüften Kalenderstand.")
            from pair_comparison import render_pair_comparison
            render_pair_comparison(st, base_sel, quote_sel)
            col_pb1, col_pb2 = st.columns(2)
            with col_pb1:
                st.subheader(f"{base_sel} Faktoren")
                st.metric("BASE CORE Score", format_score(b_core),
                          delta=None if b_details.get("_context_status") == "NOT_COLLECTED" else f"Regime: {b_reg}")
                st.caption(currency_coverage_caption(b_details))
                pair_notes = explain_gaps(base_sel, b_details)
                b_score_label = "Score (nur CORE; Context nicht geprüft)" if b_details.get("_context_status") == "NOT_COLLECTED" else "Gesamt/Kontext-Score"
                st.write(f"- {b_score_label}: `{b_score_str}`")
                st.write(f"- Geldpolitik: `{format_score(b_details.get('Geldpolitik'))}`"
                         + (" · " + pair_notes["Geldpolitik"] if "Geldpolitik" in pair_notes else ""))
                st.write(f"- Inflation: `{format_score(b_details.get('Inflation'))}`"
                         + (" · " + pair_notes["Inflation"] if "Inflation" in pair_notes else ""))
                st.write(f"- Arbeitsmarkt: `{format_score(b_details.get('Arbeitsmarkt'))}`"
                         + (" · " + pair_notes["Arbeitsmarkt"] if "Arbeitsmarkt" in pair_notes else ""))
                st.write(f"- PMI: `{format_score(b_details.get('PMI'))}`"
                         + (" · " + pair_notes["PMI"] if "PMI" in pair_notes else ""))
                st.write(f"- GDP: `{format_score(b_details.get('GDP'))}`"
                         + (" · " + pair_notes["GDP"] if "GDP" in pair_notes else ""))
            with col_pb2:
                st.subheader(f"{quote_sel} Faktoren")
                st.metric("QUOTE CORE Score", format_score(q_core),
                          delta=None if q_details.get("_context_status") == "NOT_COLLECTED" else f"Regime: {q_reg}")
                st.caption(currency_coverage_caption(q_details))
                pair_notes = explain_gaps(quote_sel, q_details)
                q_score_label = "Score (nur CORE; Context nicht geprüft)" if q_details.get("_context_status") == "NOT_COLLECTED" else "Gesamt/Kontext-Score"
                st.write(f"- {q_score_label}: `{q_score_str}`")
                st.write(f"- Geldpolitik: `{format_score(q_details.get('Geldpolitik'))}`"
                         + (" · " + pair_notes["Geldpolitik"] if "Geldpolitik" in pair_notes else ""))
                st.write(f"- Inflation: `{format_score(q_details.get('Inflation'))}`"
                         + (" · " + pair_notes["Inflation"] if "Inflation" in pair_notes else ""))
                st.write(f"- Arbeitsmarkt: `{format_score(q_details.get('Arbeitsmarkt'))}`"
                         + (" · " + pair_notes["Arbeitsmarkt"] if "Arbeitsmarkt" in pair_notes else ""))
                st.write(f"- PMI: `{format_score(q_details.get('PMI'))}`"
                         + (" · " + pair_notes["PMI"] if "PMI" in pair_notes else ""))
                st.write(f"- GDP: `{format_score(q_details.get('GDP'))}`"
                         + (" · " + pair_notes["GDP"] if "GDP" in pair_notes else ""))
    
    # ----------------- TAB 11: POSITIONING (COT) -----------------
    def render_cme_context_links():
        st.subheader("Ergänzende CME-Analysen")
        st.caption("Externe CME-Analysen; ggf. ist ein kostenloses Konto erforderlich. Die Links führen zu CME-Webseiten. Kein Datenimport und keine Daten- oder Lizenzfreigabe.")
        for label, url in (
            ("FedWatch: Zinserwartungen", "https://www.cmegroup.com/markets/interest-rates/cme-fedwatch-tool"),
            ("FX-Volumen und Open Interest", "https://www.cmegroup.com/market-data/browse-data/fx-volume.html"),
            ("FX-Märkte und CVOL", "https://www.cmegroup.com/markets/fx"),
            ("COT-Analyse: QuikStrike", "https://www.cmegroup.com/tools-information/quikstrike/commitment-of-traders.html?pid=350"),
        ):
            st.markdown(f"[{label}]({url})")

    with tab11, st.container():
        st.header("Positionierung · COT")
        st.caption("COT-Kontext: As-of ist der Positionsstichtag. Der Datenstatus wird mit dem erwarteten planmäßigen CFTC-Bericht abgeglichen. Die tatsächliche Veröffentlichungszeit bleibt unbekannt.")
        st.caption("Ab dem 14. Dezember 2026 vergleichen wir Montage nur mit Montagen und Mittwoche nur mit Mittwochen. "
                   "Die Wochenänderung setzt den Stichtag genau sieben Tage zuvor voraus. Ein Perzentil erfordert mindestens fünf vergleichbare Berichte.")
        
        st.caption("Die automatische Stichprobe zählt vergleichbare Berichte aus den letzten 156 gespeicherten "
                   "Meldungen je Kontrakt. Bei zwei Meldungen pro Woche sind das meist bis zu 78 je Wochentag.")
        st.write("**Netto** ist die Zahl der Long- minus Short-Kontrakte der nichtkommerziellen Händler. "
                 "Die **Wochenänderung** zeigt die Differenz zur Vorwoche in Kontrakten.")
        st.caption("Das Perzentil zeigt, in wie viel Prozent der Berichte die Nettoposition kleiner oder gleich "
                   "dem aktuellen Wert war. Ein hoher Rang ist auch bei negativer Nettoposition möglich. "
                   "COT dient als Kontext und fließt nicht in den CORE-Score ein.")
        
        if operator_is_authorized():
            with st.expander('Manuelle COT-Daten eingeben / aktualisieren'):
                st.caption("Manuelle Einträge sind nur für Betreiber sichtbar und werden lokal gespeichert. Nur öffentliche Quellen ohne personenbezogene Angaben eintragen. Die Angaben sind nicht automatisch verifiziert.")
                m_curr = st.selectbox("Währung", list(CURRENCIES.keys()), index=None, key="cot_m_curr_new")
                m_pos = st.selectbox("Positionierung", ["Bullish", "Bearish", "Neutral"], index=None, key="cot_m_pos_new")
                m_net = st.number_input("Netto-Kontrakte", value=None, step=1, key="cot_m_net_new")
                m_perc = st.number_input("Perzentil (%)", min_value=0.0, max_value=100.0, value=None, step=0.1, key="cot_m_perc_new")
                cot_today = _live_cot_now().date()
                m_date = st.date_input("Berichtsdatum (As-of)", value=None, min_value=cot_today - timedelta(days=10), max_value=cot_today, key="cot_m_date_new")
                m_source = st.text_input("Herkunft (öffentlicher HTTPS-Link ohne Zugangsdaten):", max_chars=500, key="cot_m_source_new")

                complete_cot = bool(m_source.strip()) and all(field is not None for field in
                                                              (m_curr, m_pos, m_net, m_perc, m_date))
                if st.button('Manuellen COT-Eintrag speichern', key="save_m_cot_btn_new",
                             disabled=not complete_cot) and complete_cot and operator_is_authorized():
                    try:
                        save_manual_cot_entry(m_curr, m_pos, m_net, m_perc, m_date.strftime("%Y-%m-%d"), source_reference=m_source)
                    except ValueError as error:
                        st.error(str(error))
                    else:
                        st.success(f"Manueller externer COT-Kontext für {m_curr} gespeichert.")
                        st.rerun()

        st.subheader("COT-Perzentile & Datenstatus")
        if cot_live_rows is None:
            cot_live_rows = get_live_cot_rows()
        render_table(st, pd.DataFrame(cot_live_rows)[[
            "Währung", "Perzentil", "Bericht (As-of)", "Stichprobe", "Planmäßiger Termin", "Amtlicher Abruf", "Quelle", "Status / Warnung",
                "Netto (Kontrakte)", "Änderung zur Vorwoche", "Vorwoche (As-of)"]],
            hide_index=True, use_container_width=True, title='COT-Perzentile', key="fx_table_cot_main", cot_rows=cot_live_rows, defer_download=operator_is_authorized(), display_columns=(0, 1, 8, 9, 2, 10, 3, 7))

        render_cme_context_links()
    
    # ----------------- TAB 12: LIVE SIGNAL HISTORY & OUTCOMES -----------------
    with tab12, st.container():
        from signal_history import load_public_history

        st.header("Signalhistorie & Ergebnisse")
        st.caption("Gespeicherte Währungsstände und Paarergebnisse aus dem aktuellen Modell. "
                   "Die Historie gibt den damaligen Stand wieder. Sie enthält keine Prognose der Trefferquote.")
        try:
            currency_records, pair_rows, excluded = load_public_history(Path(__file__).with_name("live_signals.json"))
        except (OSError, ValueError, RecursionError):
            st.warning("Die Signalhistorie konnte nicht sicher gelesen werden. Anzeige und Export der Historie sind gesperrt.")
        else:
            currency_rows = [currency_snapshot_history_row(key, record) for key, record in currency_records]
            completed = sum(row["Status"] == "COMPLETED" for row in pair_rows)
            col_currencies, col_completed, col_open = st.columns(3)
            col_currencies.metric("Währungsstände", str(len(currency_rows)))
            col_completed.metric("Abgeschlossene Paare", str(completed))
            col_open.metric("Offene Paare", str(len(pair_rows) - completed))
            if excluded["currency"] or excluded["pair"] or excluded["unknown"]:
                st.caption(f"Von Anzeige und Export ausgeschlossen sind {excluded['currency']} Währungsstände, "
                           f"{excluded['pair']} Paare und {excluded['unknown']} sonstige Einträge. "
                           "Gründe sind ältere Modellversionen, fehlende Nachweise oder widersprüchliche Angaben.")
            matched = sum("archived_inflation_check" in record for _, record in currency_records)
            if matched:
                st.caption(f"Für {matched} ältere Inflationswerte wurde die Prüfzeit aus dem "
                           "zugehörigen Sammellauf bestätigt. Tabelle, Export und Zeitvergleich zeigen diese Zeiten. "
                           "Ein Strich in der Zusatzspalte bedeutet, dass kein solcher Archivbeleg vorliegt.")
            gaps = sum(len(record["hourly_without_timestamp"]) for _, record in currency_records)
            if gaps:
                st.caption(f"Bei {gaps} älteren Faktorwerten fehlt die eigene Prüfzeit. "
                           "Die stündliche Kontrolle lässt sich dafür im Archiv nicht einzeln nachweisen.")
            hist_sub1, hist_sub2, hist_sub3 = st.tabs(["Währungsstände", "Paarergebnisse", "Export"])
            with hist_sub1:
                st.subheader("Gespeicherte Währungsstände")
                st.caption("VALID bezeichnet einen damaligen Einzelwert ab 50 % CORE-Abdeckung. "
                           "Ein Paar erfordert 100 % auf beiden Seiten. Die Zeitangaben sind in UTC.")
                if any(row.get("provisional_factors") for _, row in currency_records):
                    st.caption("Amtlich vorläufige Zahlen sind in der Tabelle und im Export gekennzeichnet. "
                               "Spätere Revisionen ersetzen diese historischen Stände nicht.")
                if currency_rows:
                    render_table(st, currency_rows, title="Währungsstände", key="fx_table_currency_history",
                                 primary_columns=("Währung", "BASE CORE"))
                else:
                    st.info("Keine Währungsstände mit vollständigem Prüfnachweis verfügbar.")
            with hist_sub2:
                st.subheader("Paarhistorie")
                if excluded["invalid_entry"]:
                    st.warning(f"{excluded['invalid_entry']} Paaraufzeichnungen mit ungültigem Einstiegskurs "
                               "wurden ausgeschlossen. Daraus lassen sich keine Renditen ableiten.")
                if pair_rows:
                    st.caption("Renditen beziehen sich auf die Signalrichtung nach der angegebenen Anzahl "
                               "beobachteter Handelstage. Neutrale Signale haben keine Handelsrendite.")
                    render_table(st, pair_rows, title="Paarergebnisse", key="fx_table_pair_history",
                                 primary_columns=("FX-Paar", "Signal"))
                else:
                    from history_analysis import pair_history_gap
                    st.info(pair_history_gap(currency_records))
            with hist_sub3:
                st.subheader("Datenexport")
                st.caption("Der Export enthält die öffentlichen Tabellen aller Seiten. Rohdaten, interne Hinweise "
                           "und ausgeschlossene Aufzeichnungen bleiben außen vor.")
                if currency_rows or pair_rows:
                    st.download_button(
                        label="Öffentliche Historie als JSON",
                        data=json.dumps({"currencies": currency_rows, "pairs": pair_rows},
                                        ensure_ascii=False, allow_nan=False),
                        file_name="fx_historie.json", mime="application/json",
                        key="btn_export_json_history", on_click="ignore",
                    )
                else:
                    st.info("Keine freigegebenen Einträge für den Export.")

    # ----------------- TAB 13: BACKTESTING & MODEL LAB -----------------
    with tab13, st.container():
        st.header("Research & Modelle")
        st.caption("Vergleich gespeicherter Beobachtungen, Modellgewichte und Quellen. Historische Vergleiche sind keine Handelssimulation.")

        lab1, lab2, lab3, lab4, lab5, lab6 = st.tabs([
            "Zeitvergleich",
            "Modell-Baseline",
            "Quellenforschung",
            "Paarergebnisse",
            "Laufprotokoll",
            "Datenbetrieb"
        ])
        
        with lab1:
            from history_analysis import render_history_comparison
            render_history_comparison(st, base_curr, quote_curr)

        with lab2:
            st.subheader("CORE-Baseline")
            st.caption("Die produktive Methodik ist eingefroren. Eigene Modelle können hier noch nicht erstellt oder aktiviert werden.")
            for factor, weight in CORE_FACTOR_WEIGHTS.items():
                st.write(f"- **{factor}:** {weight:.1f}%")
            st.write(f"Modellversion: `{CURRENT_MODEL_VERSION}`")

        with lab3:
            st.subheader("Quellenforschung")
            with st.container():
                render_surprise_research(st, Path(__file__).resolve().parent, operator_is_authorized())
            with st.container():
                render_research_panel(st, Path(__file__).resolve().parent / "research_data" / "bis_nz_policy.json")
                render_archive_summary(st, Path(__file__).resolve().parent / "research_data", "bis_nz_policy")
            with st.container():
                render_ec_industry(st, Path(__file__).resolve().parent / "research_data" / "ec_industry.json")
                render_archive_summary(st, Path(__file__).resolve().parent / "research_data", "ec_industry")
            with st.container():
                render_niche_context(st, Path(__file__).resolve().parent / "research_data")
            with st.container():
                render_mof_context(st, Path(__file__).resolve().parent / "research_data")
            st.caption("Der Zeitvergleich nutzt ausschließlich archivierte Stände. Eine nachträgliche Rekonstruktion historischer Signale findet nicht statt.")

        with lab4:
            from history_analysis import render_forward_status
            render_forward_status(st, base_curr, quote_curr)

        with lab5:
            from collection_log import render_collection_log
            render_collection_log(st)

        with lab6:
            if operator_is_authorized():
                st.subheader("Technischer Datenbetrieb")
                st.caption("Konfiguration der Datenquellen. Ein vorhandener API-Schlüssel bestätigt keine erfolgreiche Datenabfrage.")

                api_health = [
                    {"API / Datenquelle": "FRED API (St. Louis Fed)", "Status": "Schlüssel vorhanden (Verbindung ungeprüft)" if FRED_KEY else "Nicht konfiguriert"},
                    {"API / Datenquelle": "EODHD Macro / Bonds API", "Status": "Deaktiviert · keine bestätigte kostenlose Nutzung"},
                    {"API / Datenquelle": "FCS Price Data API", "Status": fcs_credential_status()},
                    {"API / Datenquelle": "World Bank Indicator API", "Status": "Öffentliche Quelle (Verbindung ungeprüft)"},
                    {"API / Datenquelle": "OECD Consumer Expectations", "Status": "Öffentliche Quelle (Verbindung ungeprüft)"}
                ]
                render_table(st, pd.DataFrame(api_health), hide_index=True, use_container_width=True, title='Anbieterstatus', key="fx_table_api_status")
                st.caption('News-APIs (Finnhub, NewsAPI, StockData, Benzinga News) sind dauerhaft deaktiviert (0% Einfluss auf Fundamentalanalyse).')
            else:
                st.info("Technische Anbieterinformationen sind im geschützten Betreiberzugang verfügbar. Aktuelle Werte, Quellen und Sperrgründe stehen oben im Live-Datenstatus.")
