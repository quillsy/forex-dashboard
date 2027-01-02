"""Small independent rolling-window checks for risk_review. All inputs are synthetic."""
from datetime import date, timedelta
from itertools import combinations
import json
import unittest

import numpy as np

from fx_risk import risk_math as rm, risk_review as rr


def sample():
    start = date(2020, 1, 1)
    days = tuple(d for d in (start + timedelta(days=k) for k in range(1890))
                 if d.weekday() < 5)
    draws = np.random.default_rng(4451).normal(0, .005, (len(days), 8))
    q = np.round(np.exp(draws.cumsum(axis=0)) * [1, .84, 1.5, 1.75, 1.1, 1.3, .92, 161], 5)
    q[:, 0] = 1.
    return days, q


def prices(q):
    for i, a in enumerate(rm.CCY):
        for j, b in enumerate(rm.CCY):
            if i != j:
                yield a + b, q[:, j] / q[:, i]
        crosses = np.delete(q, i, axis=1) / q[:, [i]]
        yield a, np.prod(crosses, axis=1)**(1/7)


def direct_test(price):
    """Sort actual simple losses, using explicit start and end points."""
    losses = 1 - price[1:] / price[:-1]
    result = []
    for d in range(len(price)-253, len(price)-1):
        history = np.sort(losses[d-1002:d-2])
        result.append((losses[d] > history[949], losses[d] > history[989]))
    return np.array(result, dtype=bool)


def direct_phases(price):
    changes = np.log(price[1:] / price[:-1])
    vol = [np.std(changes[end-20:end], ddof=1)
           for end in range(len(price)-816, len(price))]
    result = []
    for k in range(756, 816):
        previous = sorted(vol[k-756:k])
        # Linear quantiles .2 and .8 on 756 values sit on exact integer indices.
        result.append(0 if vol[k] < previous[151] else 2 if vol[k] > previous[604] else 1)
    return result


def direct_common(results, level):
    pairs = [a + b for a, b in combinations(rm.CCY, 2)]
    daily = [sum(int(results[code][day, level]) for code in pairs) for day in range(252)]
    follow = [[0, 0], [0, 0]]
    for code in pairs:
        flags = results[code][:, level]
        for j in range(1, 252):
            i = 0 if flags[j-1] else 1
            follow[i][0] += int(flags[j])
            follow[i][1] += 1
    return [sum(daily), 28*252, max(daily), sum(n > 0 for n in daily), *follow]


def verify(test, q, d):
    test.assertEqual(len(d["phases"]), 36)
    test.assertEqual(len(d["exceptions"]), 64)
    results = {}
    orders = dict(rr._orders(q[-1255:]))
    for code, px in prices(q):
        results[code] = direct_test(px)
        np.testing.assert_array_equal(rr._hits(orders[code]).T, results[code], err_msg=code)
        test.assertEqual(d["exceptions"][code], results[code].sum(axis=0).tolist(), code)
        if code in rm.SCOPE:
            test.assertEqual(d["phases"][code], direct_phases(px), code)
    for i, level in enumerate((95, 99)):
        test.assertEqual(d["breaches"][level], direct_common(results, i))
    json.dumps(d, allow_nan=False)


class RollingReviewTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.days, cls.q = sample()
        cls.result = rr.review(cls.days, cls.q)

    def test_independent_windows(self):
        verify(self, self.q, self.result)
        self.assertEqual(self.result["reviewStart"], self.days[-253].isoformat())
        self.assertEqual(self.result["reviewEnd"], self.days[-1].isoformat())
        self.assertEqual(self.result["reviewN"], 252)

    def test_minimum_and_prefix(self):
        self.assertEqual(rr.review(self.days[-1255:], self.q[-1255:]), self.result)
        with self.assertRaises(ValueError):
            rr.review(self.days[-1254:], self.q[-1254:])

    def test_unchanged_past(self):
        q = self.q.copy()
        q[-1, 4] *= .7
        altered = rr.review(self.days, q)
        for code in rm.SCOPE:
            self.assertEqual(altered["phases"][code][:-1], self.result["phases"][code][:-1])
        for code in self.result["exceptions"]:
            for level in range(2):
                previous = self.result["exceptions"][code][level]
                self.assertLessEqual(abs(previous - altered["exceptions"][code][level]), 1)
        self.assertNotEqual(altered["exceptions"], self.result["exceptions"])

    def test_gap_and_strict_thresholds(self):
        for level, rank in enumerate((950, 990)):
            ranks = np.ones(1254, dtype=int)
            ranks[1000:1002] = -9
            ranks[1000-(rank-1):1000] = 0
            self.assertFalse(rr._hits(ranks)[level, 0])
            ranks[1000-rank] = 0
            self.assertTrue(rr._hits(ranks)[level, 0])
            ranks[1000:1002] = 9
            self.assertTrue(rr._hits(ranks)[level, 0])
        self.assertFalse(rr._hits(np.ones(1254, dtype=int)).any())
        self.assertEqual(rr._totals(np.zeros((252, 28), dtype=bool)),
                         [0, 7056, 0, 0, [0, 0], [0, 7028]])

    def test_exact_ties(self):
        # Both intervals have exactly the same percentage change even though
        # their absolute levels differ and the decimals have binary tails.
        q = np.ones((4, 8))
        q[:, 4] = [.10, .09, 1.3, 1.17]
        orders = dict(rr._orders(q))
        for code in ("EURUSD", "USDEUR", "USD", "EUR"):
            ranks = orders[code]
            self.assertEqual(ranks[0], ranks[2])
        self.assertGreater(orders["EURUSD"][0], orders["EURUSD"][1])
        self.assertLess(orders["USDEUR"][0], orders["USDEUR"][1])


if __name__ == "__main__":
    unittest.main()
