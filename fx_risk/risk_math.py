"""Compute a single FX risk snapshot in memory, without I/O.

Use aggregate(dates, quotes) with verified, calendar-complete common ECB observations.
Quotes are units of each CCY per euro, ordered by CCY. Data source, calendar and
freshness checks belong at the ingestion boundary. Results contain no raw rates.
"""
from datetime import date
from itertools import combinations
from math import sqrt

import numpy as np
from numpy.lib.stride_tricks import sliding_window_view

CCY = ("EUR", "GBP", "AUD", "NZD", "USD", "CAD", "CHF", "JPY")
LOOKBACK = 1000
PATHS = 10000
STEPS = 60
SEED = 270102
PERCENTILES = np.array([.05, .25, .50, .75, .95])
PERIODS = (15, 30, 60, 90)
MIX_WINDOWS = (20, 60, 120, 252)
SPOT = tuple(a + b for a, b in combinations(CCY, 2))
SCOPE = SPOT + CCY
BINS = np.arange(-3, 3.0001, .2).round(2)


def check(ok, msg):
    if not ok:
        raise ValueError(msg)


def transform(dates, quotes):
    """Reject malformed observations even after source and calendar checks."""
    check(len(dates) >= LOOKBACK + 1 and
          all(type(d) is date and d.weekday() < 5 for d in dates) and
          all(0 < (b - a).days <= 7 for a, b in zip(dates, dates[1:])),
          "Ungültige oder unvollständige Referenztage")
    q = np.asarray(quotes)
    check(q.shape == (len(dates), len(CCY)) and q.dtype.kind == "f"
          and q.dtype.itemsize == 8 and np.isfinite(q).all()
          and (q > 0).all() and (q[:, 0] == 1).all(),
          "Wechselkurse nicht auf gemeinsame Basis normiert")
    return -np.diff(np.log(q), axis=0)


def weights(code):
    """Value in numeraire B of A, or A relative to the other seven."""
    a, b = code[:3], code[3:]
    check(a in CCY and (not b or b in CCY and b != a), "Unbekanntes Instrument")
    w = np.full(8, -1 / 7) if not b else np.zeros(8)
    w[CCY.index(a)] = 1.
    if b:
        w[CCY.index(b)] = -1.
    return w


def view(x, code):
    if len(code) == 6:
        return x[..., CCY.index(code[:3])] - x[..., CCY.index(code[3:])]
    a = x[..., CCY.index(code)]
    return (8 * a - x.sum(axis=-1)) / 7


def realized(r):
    # Percentage points, historical volatility only.
    v20 = np.std(sliding_window_view(r[-776:], 20), axis=-1, ddof=1) * (100 * sqrt(252))
    v60 = np.std(sliding_window_view(r[-311:], 60), axis=-1, ddof=1) * (100 * sqrt(252))
    check(v20.shape == (757,) and v60.shape == (252,), "Verlauf zu kurz")
    check(np.isfinite(v20).all() and np.isfinite(v60).all()
          and v20.min() > 0 and v60.min() > 0, "Konstante oder ungültige Reihe")
    below = int(np.sum(v20[:-1] <= v20[-1]))
    limits = np.quantile(v20[:-1], [.2, .5, .8])
    return {"a": v20[-252:].round(5).tolist(), "b": v60.round(5).tolist(),
            "percentile": round(100 * below / 756, 5), "below": below,
            "state": 0 if v20[-1] < limits[0] else 2 if v20[-1] > limits[-1] else 1,
            "bands": limits.round(5).tolist()}


def risk(r, dates):
    """Simple losses in percent of the initial marked value."""
    loss = -100 * np.expm1(r)
    check(len(dates) == len(loss) + 1 and len(loss) >= LOOKBACK
          and np.isfinite(loss).all(), "Verlustreihe ungültig")
    tail = np.sort(loss[-LOOKBACK:])
    out = {}
    for confidence in (95, 99):
        n = LOOKBACK * (100 - confidence) // 100
        out[confidence] = [round(float(tail[-n - 1]), 8), round(float(tail[-n:].mean()), 8)]
    worst = int(np.argmax(loss))
    out["worst"] = [round(float(loss[worst]), 8),
                    dates[worst].isoformat(), dates[worst + 1].isoformat()]
    out["recent"] = round(float(tail[-1]), 8)
    out["freq"] = np.bincount(np.searchsorted(BINS, tail, side="right"),
                              minlength=len(BINS) + 1).tolist()
    check(sum(out["freq"]) == LOOKBACK, "Histogramm unvollständig")
    return out


def covariance(x, n):
    check(x.shape == (n, 8), "Zeitfenster unvollständig")
    # FX factor covariance in square percentage points. Cross log changes are contrasts.
    m = np.cov(100 * (x - x.mean(axis=1, keepdims=True)), rowvar=False, ddof=1)
    check(np.isfinite(m).all() and np.linalg.matrix_rank(m, tol=1e-10) == 7
          and np.linalg.eigvalsh(m)[0] > -1e-10, "Unplausible Wechselkursdimension")
    return m.round(12).tolist()


def shared_quote(x, n):
    # Simple returns measured in the same quote, not log changes for portfolio addition.
    out = {}
    for i, unit in enumerate(CCY):
        returns = np.expm1(x - x[:, [i]])
        m = np.cov(returns, rowvar=False, ddof=1) * 252 * 10000
        check(len(returns) == n and np.isfinite(m).all()
              and np.linalg.eigvalsh(m)[0] > -1e-9, "Fehlerhafte Einzelrisiken")
        out[unit] = m.round(9).tolist()
    return out


def scenario_bands(x, block):
    """Common starts preserve cross rates. Carry each path across 10-step slices."""
    check(block in (1, 5) and x.shape == (LOOKBACK, 8)
          and np.isfinite(x).all(), "Falsche Blockvorgabe")
    n = len(x) - block + 1
    # Explicit generator and type keep the scenario draw stable across platforms.
    rng = np.random.Generator(np.random.PCG64(SEED))
    starts = rng.integers(0, n, size=(PATHS, STEPS // block), dtype=np.int64)
    center = np.array([x[k:k+n].mean(axis=0) for k in range(block)])
    size = 10
    offsets = np.arange(block)
    center = np.tile(center, (size // block, 1))[:, None, :]
    bands = {s: np.empty((len(PERCENTILES), STEPS)) for s in SCOPE}
    carry = np.zeros((PATHS, 8))
    for k in range(0, STEPS, size):
        first = starts[:, k // block:(k + size) // block]
        idx = (first[:, :, None] + offsets).reshape(PATHS, size).T
        draws = x[idx]
        draws -= center
        draws[0] += carry
        np.cumsum(draws, axis=0, out=draws)
        carry[:] = draws[-1]
        check(np.allclose(view(draws, "EURUSD") - view(draws, "GBPUSD"),
                          view(draws, "EURGBP"), rtol=0, atol=2e-15),
              "Dreiecksbeziehung")
        total = draws.sum(axis=-1)
        for code in SCOPE:
            series = (view(draws, code) if code in SPOT
                      else (8 * draws[..., CCY.index(code)] - total) / 7)
            # Every series here is a new array. Quantiles may reorder its paths.
            bands[code][:, k:k+size] = np.quantile(
                series, PERCENTILES, axis=-1, overwrite_input=True)
        del draws
    out = {}
    for code, z in bands.items():
        check(np.isfinite(z).all() and (np.diff(z, axis=0) >= 0).all(),
              "Ungültige Szenariobänder")
        out[code] = z.round(9).tolist()
    return out


def aggregate(dates, quotes):
    x = transform(dates, quotes)
    package = {
        "ccy": CCY, "dates": [d.isoformat() for d in dates[-252:]],
        "first": dates[0].isoformat(), "last": dates[-1].isoformat(),
        "n": len(dates), "anchor": dates[-LOOKBACK - 1].isoformat(),
        "bins": BINS.tolist(), "corr": {}, "mix": {},
        "days": {}, "vol": {}, "loss": {}, "mc": {},
    }
    for n in sorted(set(PERIODS + MIX_WINDOWS)):
        package["days"][n] = [d.isoformat() for d in
                              (dates[-2 * n - 1], dates[-n - 1], dates[-1])]
    for n in PERIODS:
        package["corr"][n] = [covariance(x[-n:], n), covariance(x[-2*n:-n], n)]
    for n in MIX_WINDOWS:
        package["mix"][n] = shared_quote(x[-n:], n)
    for code in SCOPE:
        a = view(x, code)
        check(np.allclose(a, x @ weights(code), rtol=0, atol=1e-14), "Währungsvektor")
        package["vol"][code] = realized(a)
        package["loss"][code] = risk(a, dates)
        if len(code) == 6:
            inv = code[3:] + code[:3]
            package["loss"][inv] = risk(-a, dates)
    for block in (5, 1):
        package["mc"][block] = scenario_bands(x[-LOOKBACK:], block)
    return package
