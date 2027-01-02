"""Recompute rolling volatility phases and one-step historical VaR exceptions."""
from decimal import Decimal
from fractions import Fraction
from itertools import combinations
from math import sqrt

import numpy as np
from numpy.lib.stride_tricks import sliding_window_view

if __package__:
    from . import risk_math as rm
else:
    import risk_math as rm


PHASE_DAYS = 60
REFERENCE = 756
REVIEW_DAYS = 252
GAP = 2
NEEDED = rm.LOOKBACK + GAP + REVIEW_DAYS + 1
LEVELS = (95, 99)


def _phases(r):
    # The 20-step value on each date is excluded from its own comparison set.
    size = 19 + REFERENCE + PHASE_DAYS
    values = np.std(sliding_window_view(r[-size:], 20), axis=-1,
                    ddof=1) * (100 * sqrt(252))
    rm.check(np.isfinite(values).all() and (values > 0).all(), "Phasenverlauf ungültig")
    windows = sliding_window_view(values, REFERENCE + 1)
    lo, hi = np.quantile(windows[:, :-1], [.2, .8], axis=1)
    now = windows[:, -1]
    result = np.where(now < lo, 0, np.where(now > hi, 2, 1)).tolist()
    rm.check(len(result) == PHASE_DAYS and result[-1] == rm.realized(r)["state"],
             "Phasenverlauf inkonsistent")
    return result


def _loss_order(numerator, denominator):
    """Integer ranks of simple losses. Exact ties receive the same rank."""
    losses = [Fraction(d - n, d) for n, d in zip(numerator, denominator, strict=True)]
    order = sorted(range(len(losses)), key=losses.__getitem__)
    ranks = np.empty(len(order), dtype=np.int32)
    previous = None
    rank = 0
    for i in order:
        if previous != losses[i]:
            rank += 1
            previous = losses[i]
        ranks[i] = rank
    return ranks


def _orders(q):
    # Recover the quoted decimal ratios. Python integers avoid overflow in cross
    # products. The common decimal scale cancels from every return ratio.
    decimals = [Decimal(str(v)) for v in q.ravel().tolist()]
    scale = max(-x.as_tuple().exponent for x in decimals)
    units = np.asarray([int(x.scaleb(scale)) for x in decimals], dtype=object).reshape(q.shape)
    old, new = units[:-1], units[1:]
    for i, j in combinations(range(len(rm.CCY)), 2):
        direct = _loss_order(new[:, j] * old[:, i], old[:, j] * new[:, i])
        yield rm.CCY[i] + rm.CCY[j], direct
        # Inverting a positive price reverses the order without breaking ties.
        yield rm.CCY[j] + rm.CCY[i], -direct
    # The seventh power of a positive basket return ratio preserves its ordering.
    # This permits exact comparisons without taking an approximate seventh root.
    a, b = old.prod(axis=1), new.prod(axis=1)
    for i, code in enumerate(rm.CCY):
        yield code, _loss_order(b * old[:, i]**8, a * new[:, i]**8)


def _hits(ranks):
    # A loss strictly exceeds rank k iff at least k earlier losses are smaller.
    # For D -> D+1 use changes D-1002 through D-3, ending at observation D-2.
    history = sliding_window_view(ranks, rm.LOOKBACK)[:REVIEW_DAYS]
    actual = ranks[rm.LOOKBACK + GAP:]
    smaller = (history < actual[:, None]).sum(axis=1)
    return np.stack([smaller >= (level * rm.LOOKBACK // 100) for level in LEVELS])


def _totals(hit):
    per_day = hit.sum(axis=1)
    previous, current = hit[:-1], hit[1:]

    def follow(mask):
        return [int((current & mask).sum()), int(mask.sum())]

    return [int(hit.sum()), int(hit.size), int(per_day.max()), int((per_day > 0).sum()),
            follow(previous), follow(~previous)]


def review(dates, quotes):
    """Return fields to merge into risk_math.aggregate for the very same archive."""
    rm.check(len(dates) >= NEEDED, "Zu wenige gemeinsame Tage für den Rücktest")
    x = rm.transform(dates, quotes)
    phases = {code: _phases(rm.view(x, code)) for code in rm.SCOPE}
    tests = {code: _hits(ranks) for code, ranks in _orders(np.asarray(quotes[-NEEDED:]))}
    standard = np.stack([tests[code] for code in rm.SPOT], axis=-1)
    return {
        "phases": phases,
        "exceptions": {code: hits.sum(axis=1).tolist() for code, hits in tests.items()},
        "breaches": {level: _totals(standard[i]) for i, level in enumerate(LEVELS)},
        "reviewStart": dates[-REVIEW_DAYS-1].isoformat(),
        "reviewEnd": dates[-1].isoformat(),
        "reviewN": REVIEW_DAYS,
    }
