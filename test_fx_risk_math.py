"""Offline regression tests with synthetic common weekdays. No rate files required."""
from datetime import date, datetime, timedelta
from itertools import combinations
import json
import unittest

import numpy as np

from fx_risk import risk_math as rm


def sample():
    start = date(2020, 1, 1)
    days = tuple(d for d in (start + timedelta(days=k) for k in range(1640))
                 if d.weekday() < 5)
    draws = np.random.default_rng(41391).normal(0, .003, size=(len(days), 8))
    draws[:, 0] = 0
    q = np.exp(draws.cumsum(axis=0))
    q[-1, 4] *= .93
    return days, q


def use_rates(q, i, j=None):
    if j is not None:
        return q[:, j] / q[:, i]
    return np.prod(np.delete(q, i, axis=1), axis=1) ** (1 / 7) / q[:, i]


def quantile_sorted(a, p):
    i = p * (len(a) - 1)
    k = int(i)
    return a[k] + (i - k) * (a[k + 1] - a[k])


class SnapshotTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.days, cls.q = sample()
        cls.saved = cls.q.copy()
        cls.before = rm.aggregate(cls.days[:-1], cls.q[:-1])
        cls.result = rm.aggregate(cls.days, cls.q)

    def test_rollover(self):
        d = self.result
        self.assertEqual(d["ccy"], ("EUR", "GBP", "AUD", "NZD", "USD", "CAD", "CHF", "JPY"))
        self.assertEqual(set(d), {"ccy", "dates", "first", "last", "n", "anchor", "bins",
                                  "corr", "mix", "days", "vol", "loss", "mc"})
        self.assertEqual(d["dates"], [dt.isoformat() for dt in self.days[-252:]])
        self.assertEqual(d["n"], len(self.days))
        self.assertEqual(d["first"], self.days[0].isoformat())
        self.assertEqual(d["last"], self.days[-1].isoformat())
        self.assertEqual(d["anchor"], self.days[-1001].isoformat())
        self.assertEqual(tuple(d["corr"]), (15, 30, 60, 90))
        self.assertEqual(tuple(d["mix"]), (20, 60, 120, 252))
        for n in (15, 20, 30, 60, 90, 120, 252):
            self.assertEqual(d["days"][n],
                             [self.days[j].isoformat() for j in (-2*n-1, -n-1, -1)])
        self.assertEqual(len(d["vol"]), 36)
        self.assertEqual(len(d["loss"]), 64)
        self.assertEqual(d["dates"][:-1], self.before["dates"][1:])
        for key in ("corr", "mix", "vol", "loss", "mc"):
            self.assertNotEqual(d[key], self.before[key])
        self.assertGreater(d["vol"]["EURUSD"]["state"],
                           self.before["vol"]["EURUSD"]["state"])
        self.assertEqual(d["loss"]["EURUSD"]["worst"][1:], d["dates"][-2:])
        np.testing.assert_array_equal(self.saved, self.q)
        json.dumps(d, allow_nan=False)

    def test_cross_rates_and_baskets(self):
        c = self.result["ccy"]
        entries = [*combinations(range(8), 2), *((i, None) for i in range(8))]
        contrasts, returns = [], []
        for i, j in entries:
            px = use_rates(self.q, i, j)
            r = np.log(px[1:] / px[:-1])
            returns.append(r)
            weights = np.full(8, -1/7) if j is None else np.zeros(8)
            weights[i] = 1
            if j is not None:
                weights[j] = -1
            contrasts.append(weights)
            name = c[i] if j is None else c[i] + c[j]
            vol = self.result["vol"][name]
            for k, key in ((20, "a"), (60, "b")):
                direct = np.std(r[-k:], ddof=1) * 100 * np.sqrt(252)
                self.assertAlmostEqual(direct, vol[key][-1], delta=5.1e-6)
            history = np.array([np.std(r[end-20:end], ddof=1)
                                for end in range(len(r)-756, len(r))])
            current = np.std(r[-20:], ddof=1)
            lo, hi = np.quantile(history, [.2, .8])
            self.assertEqual(vol["state"], 0 if current < lo else 2 if current > hi else 1)
            self.assertEqual(vol["below"], int(np.sum(history <= current)))
            for key, value in [(name, px)] + ([(c[j] + c[i], 1 / px)] if j is not None else []):
                loss = 100 * (1 - value[1:] / value[:-1])
                ordered = sorted(loss[-1000:], reverse=True)
                output = self.result["loss"][key]
                for level, cut in ((95, 50), (99, 10)):
                    expected = [ordered[cut], sum(ordered[:cut]) / cut]
                    np.testing.assert_allclose(output[level], expected, atol=5.1e-9, rtol=0)
                self.assertEqual(sum(output["freq"]), 1000)
                self.assertAlmostEqual(output["worst"][0], max(loss), delta=5.1e-9)
        w, r = np.array(contrasts), np.array(returns)
        for k, matrices in self.result["corr"].items():
            for matrix, window in zip(matrices, (r[:, -k:], r[:, -2*k:-k]), strict=True):
                cov = w @ np.array(matrix) @ w.T
                scale = np.sqrt(np.diag(cov))
                np.testing.assert_allclose(cov / scale[:, None] / scale[None, :],
                                           np.corrcoef(window), atol=1e-8, rtol=0)

    def test_common_quote_mixture(self):
        for size, by_unit in self.result["mix"].items():
            for i, unit in enumerate(self.result["ccy"]):
                rates = self.q[-size-1:]
                prices = rates[:, [i]] / rates
                changes = prices[1:] / prices[:-1] - 1
                residuals = changes - changes.mean(axis=0)
                direct = (252 * 10000 / (size - 1)) * (residuals.T @ residuals)
                np.testing.assert_allclose(by_unit[unit], direct, atol=6e-10, rtol=0)

    def test_scenario_segments_and_percentiles(self):
        # Independent 60-step simulation for a pair, an inverse and a basket.
        # Check both sides of each 10-step memory boundary and all other horizons.
        for block in (1, 5):
            n = 1001 - block
            starts = np.random.default_rng(270102).integers(0, n, size=(10000, 60 // block))
            indices = (starts[:, :, None] + np.arange(block)).reshape(10000, 60)
            for i, j, name, inverted in ((0, 4, "EURUSD", False), (7, 2, "AUDJPY", True),
                                         (4, None, "USD", False)):
                prices = use_rates(self.q[-1001:], i, j)
                r = np.log(prices[1:] / prices[:-1])
                mean = np.tile([r[k:k+n].mean() for k in range(block)], 60 // block)
                ordered = np.sort((r[indices] - mean).cumsum(axis=1), axis=0)
                reference = [quantile_sorted(ordered, p) for p in (.05, .25, .5, .75, .95)]
                result = np.array(self.result["mc"][block][name])
                if inverted:
                    result = -result[::-1]
                np.testing.assert_allclose(reference, result, atol=5.1e-10, rtol=0)

    def test_limits_and_ties(self):
        dates, rates = self.days[-1001:], self.q[-1001:]
        self.assertEqual(rm.transform(dates, rates).shape, (1000, 8))
        for days, q in (
            (dates[1:], rates[1:]), (dates[::-1], rates),
            ((dates[1], *dates[1:]), rates), ((datetime(2020, 8, 24), *dates[1:]), rates),
            ((dates[0]-timedelta(days=14), *dates[1:]), rates),
            ((date(2019, 12, 29), *dates[1:]), rates), (dates, rates[:, :-1]),
            (dates, rates.astype(np.float32)), (dates, rates[:, ::-1]),
        ):
            with self.assertRaises(ValueError):
                rm.transform(days, q)
        for i, value in ((1, 0), (0, 2), (7, -1), (6, np.nan), (4, np.inf)):
            q = rates.copy()
            q[1, i] = value
            with self.assertRaises(ValueError):
                rm.transform(dates, q)
        with self.assertRaises(ValueError):
            rm.aggregate(dates, np.ones_like(rates))
        with self.assertRaises(ValueError):
            rm.scenario_bands(np.zeros((1000, 8)), 4)
        sample_loss = np.array([0.] * 950 + [.05] * 48 + [.10] * 2)
        tied = rm.risk(np.log1p(-sample_loss), dates)
        self.assertEqual(tied[95], [0, 5.2])
        self.assertEqual(tied[99], [5, 6])


if __name__ == "__main__":
    unittest.main()
