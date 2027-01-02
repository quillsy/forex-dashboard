"""Descriptive comparisons, always independent of scores, weights and pair gates."""
from calendar import monthrange
from datetime import date
from decimal import Decimal
from html import escape
from typing import NamedTuple
from zoneinfo import ZoneInfo

import live_data as live
from release_calendar import SERIES, BERLIN
from official_yields import TREASURY_TEXTVIEW_URL, TREASURY_XML_URL, TREASURY_SOURCE
from shared_snapshot import FRONTIER_SERIES

# Explicit measurement identity. Previously unknown instruments stay unavailable.
CONTRACTS = {key: value[:2] for key, value in SERIES.items()}
CONTRACTS.update(FRONTIER_SERIES)
CONTRACTS.update({
    ("CHF", "Inflation"): ("BFS", "BFS:HICP:CH:_T:M:RCH_A"),
    ("CHF", "GDP"): ("Eurostat", "namq_10_gdp:Q.CLV_PCH_SM.SCA.B1GQ.CH"),
    ("JPY", "GDP"): ("Cabinet Office ESRI", "ESRI:GDP:Expenditure:Real:SA:2020:YoY"),
    ("USD", "Geldpolitik"): (TREASURY_SOURCE, "BC_2YEAR (FRED equivalent DGS2)"),
    ("EUR", "Geldpolitik"): ("Bundesbank (Germany 2Y benchmark; BBSSY.D.REN.EUR.A610.000000WT0202.A)", (None, "BBSSY.D.REN.EUR.A610.000000WT0202.A")),
    ("JPY", "Geldpolitik"): ("Japan MOF 2Y constant maturity", (None, "2Y")),
})
LABELS = {
    "Inflation": "Inflation zum Vorjahr",
    "Arbeitsmarkt": "Arbeitslosenquote",
    "GDP": "Reales BIP zum Vorjahresquartal",
    "Geldpolitik": "Staatsanleihen · 2 Jahre",
}


class Reading(NamedTuple):
    value: Decimal
    period: str
    measure: str
    provisional: bool


def _period(code, factor, obs):
    day = date.fromisoformat(obs["date"])
    frequency = obs["frequency"]
    last = monthrange(day.year, day.month)[1]
    if factor == "Geldpolitik":
        if frequency == "daily" and obs.get("reference_period") in (None, day.isoformat()):
            return day.isoformat()
        return None
    if factor == "Arbeitsmarkt" and code == "GBP":
        year, month = divmod(day.year * 12 + day.month - 3, 12)
        start = date(year, month + 1, 1)
        if (frequency == "rolling_three_month_monthly_release" and day.day == last
                and obs.get("reference_period") == f"{start}/{day}"):
            return f"{start:%Y-%m} – {day:%Y-%m}"
        return None
    quarterly = factor == "GDP" or code == "NZD" or (code == "CHF" and factor == "Arbeitsmarkt")
    if quarterly:
        if frequency not in ("Q", "quarterly") or day.month % 3 or day.day != last:
            return None
        period = f"{day.year}-Q{day.month // 3}"
    else:
        if frequency not in ("M", "monthly") or day.day not in (1, last):
            return None
        period = day.strftime("%Y-%m")
    published_period = obs.get("reference_period")
    if code == "USD" and factor == "Arbeitsmarkt" and published_period is None:
        published_period = obs.get("bls_release_period")
    return period if published_period == period else None


# These fields are emitted by the original series parsers. Some agencies
# publish a growth rate directly, others supply the two real GDP levels.
_REAL_SAAR_YOY = "100 * (current / matching prior-year quarter - 1); same-vintage real SAAR levels"
_GDP_BASIS = {
    "USD": ("percent YoY", "SAAR", "Same-vintage real SAAR level / same quarter previous year - 1"),
    "GBP": ("real GDP YoY percent", "SA", None),
    "EUR": ("CLV_PCH_SM", "SCA", None),
    "CHF": ("CLV_PCH_SM", "SCA", None),
    "JPY": ("percent YoY", "SA", _REAL_SAAR_YOY),
    "CAD": ("percent YoY", "SA", _REAL_SAAR_YOY),
    "AUD": ("percent YoY", "SA", "100 * (current / matching prior-year quarter - 1)"),
    "NZD": ("percent year-on-year", "SA", "100 * (same-vintage real SA expenditure GDP level / year-earlier level - 1)"),
}
_LABOUR_UNITS = {
    "EUR": "PC_ACT", "GBP": "percent labour force age 16+", "JPY": "percent of labour force age 15+",
    **dict.fromkeys(("USD", "CAD", "AUD", "CHF", "NZD"), "percent of labour force"),
}
_RELEASE_ZONES = {
    "USD": "America/New_York", "EUR": "Europe/Luxembourg", "GBP": "Europe/London",
    "JPY": "Asia/Tokyo", "CHF": "Europe/Zurich", "CAD": "America/Toronto",
    "AUD": "Australia/Sydney", "NZD": "Pacific/Auckland",
}


def release_day(code, instant):
    """Calendar day at the release venue. Unscoped internal checks use UTC."""
    return instant.astimezone(ZoneInfo("UTC" if code is None else _RELEASE_ZONES[code])).date()


def _measure(code, factor, obs):
    adjustment = obs.get("seasonal_adjustment")
    unit = obs.get("unit")
    if factor == "Geldpolitik" and live._verified_2y(code, obs):
        return {"EUR": "Bundesschatzanweisung", "JPY": "JGB", "USD": "Treasury"}[code]
    if factor == "Inflation" and unit in ("annual percent change", "percent_yoy") and adjustment in ("NSA", "unadjusted"):
        return "HVPI" if code in ("EUR", "CHF") else "VPI"
    if factor == "GDP" and (unit, adjustment, obs.get("transformation")) == _GDP_BASIS.get(code):
        if adjustment == "SAAR":
            return "saisonbereinigt · Basis SAAR"
        return "saisonbereinigt" if adjustment == "SA" else "saison- und kalenderbereinigt"
    if (factor == "Arbeitsmarkt" and adjustment == "SA" and unit == _LABOUR_UNITS.get(code)
            and obs.get("transformation") in (None, "none")):
        return "saisonbereinigt"
    return None


def _matches_link(code, factor, obs):
    # The normalized public link must belong to this particular time series.
    url = live.public_observation(obs).get("source_url")
    if not url:
        return False
    if factor == "Geldpolitik":
        if code == "USD":
            return url == {TREASURY_SOURCE: TREASURY_XML_URL + "?data=daily_treasury_yield_curve",
                           TREASURY_SOURCE + " (TextView)": TREASURY_TEXTVIEW_URL + "?type=daily_treasury_yield_curve"}.get(obs.get("source"))
        return url.startswith({"EUR": "https://api.statistiken.bundesbank.de/rest/data/BBSSY/",
                               "JPY": "https://www.mof.go.jp/"}[code])
    if code == "CAD":
        return url.endswith("?pid=" + live.STATCAN_PRODUCTS[factor][1])
    if code == "AUD":
        return url.endswith("/" + obs["series_id"].replace(":", "/"))
    if code == "USD":
        return (url.endswith("/Section1All_xls.xlsx") if factor == "GDP"
                else url == "https://fred.stlouisfed.org/series/" + obs["series_id"])
    if code == "EUR" or (code == "CHF" and factor == "GDP"):
        return url.endswith("/" + obs["series_id"].split(":")[0])
    if code == "GBP":
        series = {"Inflation": "d7g7/mm23", "Arbeitsmarkt": "mgsx/lms"}.get(factor, obs["series_id"].lower())
        return ("/timeseries/" + series) in url
    if code == "JPY":
        return {"GDP": "esri.cao.go.jp/", "Arbeitsmarkt": "statInfId=000031831358",
                "Inflation": "statdisp_id=0004052037"}[factor] in url
    if code == "NZD":
        return ("/information-releases/" + {"GDP": "gross-domestic-product-", "Arbeitsmarkt":
                "labour-market-statistics-", "Inflation": "consumers-price-index-"}[factor]) in url
    return code == "CHF" and url.startswith("https://dam-api.bfs.admin.ch/" if factor == "Inflation"
                                            else "https://opendata.swiss/")


def observation_reading(code, factor, obs, completed):
    """Check a single instrument independently of the comparison and its stricter pair gates."""
    try:
        if (code, factor) == ("USD", "Inflation") and live.us_cpi_annual_error(obs):
            return None
        source, series = CONTRACTS[code, factor]
        if code == "USD" and factor == "Geldpolitik" and obs.get("source") == TREASURY_SOURCE + " (TextView)":
            source = TREASURY_SOURCE + " (TextView)"
        allowed = series if isinstance(series, tuple) else (series,)
        if (obs.get("source") != source or obs.get("series_id") not in allowed
                or not _matches_link(code, factor, obs)
                or not live._observation_known_by(obs, completed, code, factor)
                or (obs.get("published_at") is not None
                    and not live._strict_stamp(obs["published_at"]) <= completed)):
            return None
        # Day-only releases use the publisher's date, even across UTC midnight.
        release = obs.get("release_date_known")
        if release is not None:
            day = date.fromisoformat(release)
            if day.isoformat() != release or day > release_day(code, completed):
                return None
            if factor == "Geldpolitik" and day < date.fromisoformat(obs["date"]):
                return None
        measure, period = _measure(code, factor, obs), _period(code, factor, obs)
        value = obs["yield_2y" if factor == "Geldpolitik" else "value"]
        if not measure or not period or type(value) not in (int, float) or live.number(value) is None:
            return None
        return Reading(Decimal(str(value)), period, measure, live._provisional(obs))
    except (ValueError, KeyError, TypeError, AttributeError, OverflowError):
        return None


def _reading(code, factor, batch, completed, now):
    try:
        record = batch["currencies"][code][factor]
        if ((code, factor) not in CONTRACTS or live.publication_hold(code, factor)
                or record.get("last_error")
                or not live.eligible(record, now, factor, code,
                                     batch=batch if factor == "Geldpolitik" or (
                                         code == "AUD" and factor in ("GDP", "Arbeitsmarkt")) else None)[0]
                or live.current_freshness(record, now, factor) not in ("FRESH", "AGING")
                or not live._strict_stamp(record["checked_at"]) <= completed
                or not live._source_check_matches(record, completed, code, factor)):
            return None
        return observation_reading(code, factor, record["observation"], completed)
    except (ValueError, KeyError, TypeError, AttributeError, OverflowError):
        return None


# Membership is explicit so that adding a new single-country yield cannot
# accidentally authorize comparing it with all existing rate series.
_YIELD_BASES = {
    "USD": ("Treasury", "constant"),
    "JPY": ("JGB", "constant"),
    "EUR": ("Bundesschatzanweisung", "benchmark"),
}


def _yield_block(base, quote, left, right):
    if not left or not right:
        missing = [c for c, obs in ((base, left), (quote, right)) if not obs]
        return "2J-Prüfung offen · " + " und ".join(missing)
    reasons = []
    if left.period != right.period:
        days = (date.fromisoformat(left.period) - date.fromisoformat(right.period)).days
        earlier = quote if days > 0 else base
        age = "1 Kalendertag" if abs(days) == 1 else f"{abs(days)} Kalendertage"
        reasons.append(f"{earlier} liegt {age} zurück")
    a, b = _YIELD_BASES.get(base), _YIELD_BASES.get(quote)
    if not a or not b or a[0] != left.measure or b[0] != right.measure:
        reasons.append("Renditebasis ungeklärt")
    elif a[1] != b[1]:
        reasons.append("Andere Renditebasis")
    return " · ".join(reasons)


def comparison(batch, base, quote, now):
    """Return no trade recommendation, historical substitute or blended snapshot."""
    now = live._check_instant(now)
    if now is None:
        return None, []
    try:
        completed = live._strict_stamp(batch["completed_at"])
        if (base == quote or base not in live.CURRENCIES or quote not in live.CURRENCIES
                or batch["model_version"] != live.MODEL or batch["status"] not in ("PARTIAL", "SUCCESS")
                or not live._strict_stamp(batch["last_attempt_at"]) <= completed <= now
                or type(batch["eligible_factors"]) is not int or not 1 <= batch["eligible_factors"] <= 40
                or (batch["status"] == "SUCCESS") != (batch["eligible_factors"] == 40)
                or set(batch["currencies"]) != set(live.CURRENCIES)):
            return None, []
    except (ValueError, KeyError, TypeError, AttributeError, OverflowError):
        return None, []
    rows = []
    for factor, label in LABELS.items():
        left, right = (_reading(c, factor, batch, completed, now) for c in (base, quote))
        delta = None
        if factor == "Geldpolitik":
            reason = _yield_block(base, quote, left, right)
            if not reason:
                delta = left.value - right.value
        elif not left or not right:
            reason = "Daten fehlen"
        elif left.period != right.period:
            reason = "Andere Zeiträume"
        elif factor == "Arbeitsmarkt":
            reason = "Nationale Definitionen"
        elif left.measure != right.measure:
            reason = "Andere Messbasis"
        else:
            delta = left.value - right.value
            reason = ""
        rows.append((label, left, right, delta, reason))
    return completed, rows


def _decimal(value, signed=False):
    # Display precision must not turn a real, small spread into a zero spread.
    if value and abs(value) < Decimal("0.001"):
        return format(value, "+.3g" if signed else ".3g").replace(".", ",")
    if not value:
        value = abs(value)
    text = format(value, "+.3f" if signed else ".3f").replace(".", ",")
    return text[:-1] if text.endswith("0") else text


_POLICY_RETRY_NOTE = "Leitzinsprüfung fehlgeschlagen. Vorwert noch für die Einzelwertung gültig."


def _gap_note(batch, code, factor, now):
    """Keep arbitrary stored failure text out of both cells and HTML attributes."""
    note = live._macro_gap(batch, code, factor, now)
    if note:
        return note
    bond = factor == "Geldpolitik"
    if bond and live.publication_hold(code, factor):
        return "Öffentliche Nutzung der 2J-Reihe ungeklärt"
    try:
        record = batch["currencies"][code][factor]
        valid, reason = live.eligible(record, now, factor, code, batch=batch)
        if valid and bond and record.get("last_error") == "POLICY_RECHECK_FAILED":
            return _POLICY_RETRY_NOTE
        if reason in ("Aktuelle Leitzinsprüfung fehlt", "Altersgrenze der Zweijahresrendite überschritten",
                      "Altersgrenze überschritten", "Aktualität seit über einer Stunde unbestätigt",
                      "Neue Veröffentlichung oder Prüfung fällig", "Erfolgreiche Aktualitätsprüfung fehlt",
                      "Amtlicher Datenvertrag oder Veröffentlichungsstand nicht bestätigt"):
            return reason
        if (code == "AUD" and factor in ("Arbeitsmarkt", "GDP")
                and reason == "Bekannte Folge-Veröffentlichung fällig; neue Referenzperiode nicht bestätigt"):
            return "Folgeausgabe fällig, neuer Stand unbestätigt"
        if bond and reason in (live._TREASURY_UNVERIFIED, live._TREASURY_NOT_FOUND, live._RBNZ_HOLD):
            return reason
        if record.get("last_error"):
            return "Letzte Quellenprüfung fehlgeschlagen. Der Vergleich bleibt offen."
    except (ValueError, KeyError, TypeError, AttributeError, OverflowError):
        pass
    if bond:
        return live._YIELD_GAPS.get(code, "Rendite oder Leitzins nicht aktuell bestätigt")
    return "Kein geprüfter Wert für den Vergleich"


def render_pair_comparison(ui, base, quote):
    batch, now = live.load(), live.now_utc()
    completed, rows = comparison(batch, base, quote, now)
    if not rows:
        if base != quote and base in live.CURRENCIES and quote in live.CURRENCIES:
            ui.caption("Für den Makrovergleich fehlt ein abgeschlossener Datenlauf mit gültiger Prüfzeit.")
        return
    ui.subheader("Makrodaten im Vergleich")
    ui.caption(f"Datenlauf {completed.astimezone(BERLIN):%d.%m.%Y um %H:%M} Uhr · Berlin. "
               f"Differenz in Prozentpunkten für {base} minus {quote}, vor Rundung berechnet. "
               "Nur gleich abgegrenzte Werte werden verrechnet. Kein Handelssignal.")
    def cell(code, reading, factor, note):
        if not reading:
            content = '—<small>' + escape(note) + '</small>'
        else:
            marker = ' · vorläufig' if reading.provisional else ''
            if live.current_freshness(batch["currencies"][code][factor], now, factor) == "AGING":
                marker += ' · älterer Stand'
            content = (f'{_decimal(reading.value)} %<small>{escape(reading.period)}{marker}</small>'
                       f'<small>{escape(reading.measure)}</small>')
        return f'<div><dt>{code}</dt><dd>{content}</dd></div>'
    cards = []
    for factor, (label, left, right, delta, reason) in zip(LABELS, rows):
        notes = {code: _gap_note(batch, code, factor, now) if reading is None else ""
                 for code, reading in ((base, left), (quote, right))}
        result = escape(reason)
        if _POLICY_RETRY_NOTE in notes.values():
            result = "Vergleich gesperrt"
        if delta is not None:
            result = _decimal(delta, True) + ' Pp.'
            if left.provisional or right.provisional:
                result += ' · vorläufig'
        cards.append(f'<article class="fx-record"><header><h4>{label}</h4>'
                     f'<div class="fx-record-primary"><span>Differenz</span><strong>{result}</strong></div></header>'
                     f'<dl class="fx-record-facts">{cell(base, left, factor, notes[base])}'
                     f'{cell(quote, right, factor, notes[quote])}</dl></article>')
    ui.markdown('<section class="fx-record-list fx-macro-pair" aria-label="Makrodaten im Vergleich">'
                + ''.join(cards) + '</section>', unsafe_allow_html=True)
