"""Public issue validation uses a synthetic successor and no provider access."""
from copy import deepcopy
from datetime import datetime, timedelta, timezone
from decimal import Decimal
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

import eu_ppi as eu

LATER = datetime(2027, 2, 4, 10, tzinfo=timezone.utc)
START = eu.NEXT + eu.RELEASE_WAIT
MICRO = timedelta(microseconds=1)


def issue():
    book = dict(dataset=eu.PRODUCT, period="2026-11", published_at=eu.NEXT.isoformat(),
                started_at=START.isoformat())
    replies = [dict(source=feed, at=(START + timedelta(seconds=i + 1)).isoformat(), sha256=str(i) * 64)
               for i, feed in enumerate(eu.FEEDS)]
    projection = eu.projection("2026-11", eu.NEXT, LATER, START.isoformat(), replies,
                               [["92.7", "-0.2", "0.0"], ["107.4", "0.1", "3.5"]], START + timedelta(seconds=3))
    return dict(projection=projection, sha256=eu.digest(projection)), book


class IssueValidation(unittest.TestCase):
    def setUp(self):
        area = tempfile.TemporaryDirectory()
        self.addCleanup(area.cleanup)
        self.path = Path(area.name) / eu.NAME
        self.journal = self.path.with_name(eu.JOURNAL)
        self.packet, self.book = issue()
        self.checked = START + timedelta(seconds=3)
        self.store()

    def store(self):
        self.packet["sha256"] = eu.digest(self.packet["projection"])
        self.path.write_text(json.dumps(self.packet), encoding="utf-8")
        self.journal.write_text(json.dumps(self.book), encoding="utf-8")

    def denied(self, at=None):
        with self.assertRaises(ValueError):
            eu.read_view(self.path, self.checked if at is None else at)

    def test_exact_issue_and_expiry(self):
        entry = eu.read_view(self.path, self.checked)
        self.assertEqual(entry["rates"], ((Decimal("-0.2"), Decimal("0.0")), (Decimal("0.1"), Decimal("3.5"))))
        self.assertEqual(entry["levels"], (Decimal("92.7"), Decimal("107.4")))
        self.assertEqual(entry["received_at"], self.checked - timedelta(seconds=1))
        self.assertEqual(entry, eu.read_view(self.path, LATER - MICRO))
        self.denied(self.checked - MICRO)
        with self.assertRaisesRegex(ValueError, "EU_PPI_OUTDATED"):
            eu.read_view(self.path, LATER)
        self.assertEqual(eu.validate(self.packet, LATER, historical=True)["next_due_at"], LATER)
        for t in (None, "", 2, self.checked.replace(tzinfo=None)):
            with self.assertRaisesRegex(ValueError, "EU_PPI_TIME"):
                eu.read_view(self.path, t)

    def test_wrong_sector_source_or_issue_cannot_hide_behind_fresh_digest(self):
        for k, v in (("schema", True), ("dataset", "STS_INPP_M"), ("geo", "EA20"),
                     ("market", "PRC_PRR"), ("adjustment", "SCA"), ("frequency", "Q"),
                     ("sectors", list(reversed(eu.SERIES))), ("units", ["I15", "PCH_PRE", "PCH_SM"]),
                     ("news_url", eu.release_url(eu.INITIAL)), ("credit", ""), ("licence", ""),
                     ("doi", ""), ("period", "2026-10"), ("extra", None),
                     ("published_at", (eu.NEXT + timedelta(days=1)).isoformat()),
                     ("next_due_at", (LATER + MICRO).isoformat()),
                     ("next_due_at", (LATER + timedelta(days=2)).isoformat()),
                     ("next_due_at", (LATER + timedelta(days=35)).isoformat()),
                     ("next_due_at", "2027-02-04T11:00:00+00:60"),
                     ("reserved_at", (START - MICRO).isoformat()), ("reserved_at", None)):
            with self.subTest(field=k):
                self.packet, self.book = issue()
                self.packet["projection"][k] = v
                self.store()
                self.denied()

    def test_no_inferred_zero_no_extra_precision_no_unproven_series(self):
        for item, k, v in ((0, 0, "0.0"), (0, 1, None), (1, 0, "01.3"), (0, 2, "0.00"),
                           (0, 2, "1e-500"), (1, 2, 0.1), (0, 2, "-0.0"), (1, 0, True),
                           (0, 1, "-100.1"), (1, 2, "NaN"), (1, 1, "0"), (0, 0, "10.0 ")):
            self.packet, self.book = issue()
            self.packet["projection"]["measures"][item][k] = v
            self.store()
            self.denied()
        for malformed in ([], [[], []], [[0] * 3] * 3, 0, {"bad": 1}):
            self.packet["projection"]["measures"] = malformed
            self.store()
            self.denied()

    def test_receipt_identity_and_exact_completion_deadline(self):
        for key, value in (("source", "release"), ("at", START.isoformat()),
                           ("at", (self.checked + MICRO).isoformat()), ("at", ""), ("at", None),
                           ("sha256", "0" * 64), ("sha256", "g" * 64), ("unknown", "bad")):
            self.packet, self.book = issue()
            self.packet["projection"]["receipts"][1][key] = value
            self.store()
            self.denied()
        self.packet, self.book = issue()
        boundary = START + eu.ATTEMPT_LIMIT
        self.packet["projection"]["checked_at"] = (boundary - MICRO).isoformat()
        self.store()
        eu.read_view(self.path, boundary)
        self.packet["projection"]["checked_at"] = boundary.isoformat()
        self.store()
        self.denied(boundary)

    def test_local_replacement_missing_ledger_and_ambiguous_values(self):
        book, _ = eu._issue(self.journal)
        for item in (None, {}, dict(book, period="2027-01"), dict(book, started_at=START.date().isoformat()),
                     dict(book, dataset=""), dict(book, started_at=(START + MICRO).isoformat())):
            self.book = item
            self.store()
            self.denied()
        self.packet, self.book = issue()
        for path in (self.path, self.journal):
            self.store()
            path.unlink()
            self.denied()
            for body in ('{"x":0,"x":1}', " ", "[]", "nan", "0" * 8193):
                path.write_text(body, encoding="utf-8")
                self.denied()
            self.store()
            read = eu._issue
            seen = set()

            def replace(p):
                if p == path and p in seen:
                    tmp = p.with_suffix(".other")
                    tmp.write_bytes(p.read_bytes())
                    tmp.replace(p)
                seen.add(p)
                return read(p)

            with patch.object(eu, "_issue", side_effect=replace):
                self.denied()
        self.store()
        original = deepcopy(self.packet)
        original["projection"]["measures"][0][1] = "0.0"
        self.path.write_text(json.dumps(original), encoding="utf-8")
        self.denied()

    def test_month_end_and_summer_calendar_use_luxembourg(self):
        self.assertEqual(eu.next_month("2026-12"), "2027-01")
        summer = datetime(2027, 7, 5, 9, tzinfo=timezone.utc)
        eu._release("2027-05", summer)
        with self.assertRaises(ValueError):
            eu._release("2027-05", summer + timedelta(hours=1))
        for bad in (None, "2026-00", "2026-13", "2027-1", "2027-1.0", "9999-12"):
            with self.assertRaises(ValueError):
                eu.next_month(bad)
