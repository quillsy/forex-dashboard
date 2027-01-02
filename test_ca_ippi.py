"""Offline checks for Canada's paired IPPI release and reservation. No provider calls."""
from copy import deepcopy
from datetime import datetime, timedelta, timezone
from decimal import Decimal, Inexact, ROUND_DOWN, ROUND_HALF_UP, localcontext
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch
from zoneinfo import ZoneInfo

import ca_ippi as ip


UTC = timezone.utc
TICK = timedelta(microseconds=1)
WAIT = timedelta(minutes=15)
FIRST_FOLLOWUP = datetime(2027, 1, 21, 13, 30, tzinfo=UTC)
FEEDS = ("wds_definitions", "wds_levels", "monthly_csv")


def synthetic(period="2026-12", reserved=None):
    """Two artificial series. Every source has a distinct receipt."""
    reserved = reserved or ip.WINDOWS[period][1] + WAIT
    checks = [
        dict(source=source, at=(reserved + timedelta(seconds=i)).isoformat(),
             sha256=ip.digest([period, source]))
        for i, source in enumerate(FEEDS, 1)
    ]
    completed = reserved + timedelta(seconds=4)
    book = dict(product=18100265, period=period, started_at=reserved.isoformat())
    item = ip.projection(period, book["started_at"], checks, [[100, 80, 120], [100, 160, 80]], completed)
    return item, book, completed


class CanadianIppi(TestCase):
    def setUp(self):
        area = TemporaryDirectory()
        self.addCleanup(area.cleanup)
        self.path = Path(area.name) / ip.NAME
        self.journal = self.path.with_name(ip.JOURNAL)

    def store(self, item, book):
        self.path.write_text(json.dumps(dict(projection=item, sha256=ip.digest(item))), encoding="utf-8")
        self.journal.write_text(json.dumps(book), encoding="utf-8")

    def denied(self, now, reason="IPPI_INVALID"):
        with self.assertRaisesRegex(ValueError, "^" + reason + "$"):
            ip.read_view(self.path, now)

    def test_published_issue_is_pinned_and_reconciles_without_fixture_copy(self):
        path = Path(__file__).with_name("research_data") / ip.NAME
        record = json.loads(path.read_bytes())
        item = record["projection"]
        checked = ip.checked_stamp(item["checked_at"])
        current = ip.validate(record, checked)
        self.assertTrue(current["checked_at"] == checked)
        # Compare independently using decimal percentages, without logging any levels.
        for indices, rates in zip(item["indices"], current["rates"]):
            with localcontext() as ctx:
                ctx.prec = 40
                expected = tuple((Decimal((indices[2] - base) * 100) / Decimal(base))
                                 .quantize(Decimal("0.1"), rounding=ROUND_HALF_UP) for base in indices[1::-1])
            self.assertTrue(expected == rates)
        self.assertTrue(current["received_at"] == ip.checked_stamp(item["receipts"][1]["at"]))
        # A later reservation may legitimately exist before the successor is published.
        journal = json.loads(path.with_name(ip.JOURNAL).read_bytes())
        if journal["period"] in (None, item["period"]):
            self.assertTrue(ip.read_view(path, checked)["rates"] == current["rates"])
        else:
            self.assertGreater(journal["period"], item["period"])
            self.assertIsNotNone(ip.attempt(journal, ip.checked_stamp(journal["started_at"])))
            with self.assertRaisesRegex(ValueError, "^IPPI_OUTDATED$"):
                ip.read_view(path, current["next_due_at"])
        if item["period"] == ip.FIRST:
            self.assertTrue(record["sha256"] == ip.INITIAL_DIGEST)
            self.assertIsNone(item["reserved_at"])
            self.assertTrue([r["source"] for r in item["receipts"]] == [*FEEDS, "daily_table"])
            # Changing even one initial observation cannot be authorised by rehashing it.
            item["indices"][0][0] += 1
            record["sha256"] = ip.digest(item)
            with self.assertRaisesRegex(ValueError, "^IPPI_INVALID$"):
                ip.validate(record, checked)

    def test_toronto_dates_and_all_bounded_successors(self):
        for period, utc in (("2026-12", FIRST_FOLLOWUP), ("2027-02", datetime(2027, 3, 18, 12, 30, tzinfo=UTC)),
                            ("2027-10", datetime(2027, 11, 18, 13, 30, tzinfo=UTC))):
            self.assertEqual(ip.WINDOWS[period][1], utc)
        self.assertEqual(ip.WINDOWS[ip.FIRST][2], FIRST_FOLLOWUP)
        self.denied(ip.WINDOWS[ip.FIRST][1] - TICK, "IPPI_UNSCHEDULED")
        for period, slot in ip.WINDOWS.items():
            _, start, due = slot
            with self.subTest(period=period):
                self.assertEqual(ip.window(start), slot)
                self.assertEqual(ip.window(due - TICK), slot)
                self.assertNotEqual(ip.window(due), slot)
                if period == ip.FIRST:
                    continue
                item, book, checked = synthetic(period)
                self.store(item, book)
                self.denied(checked - TICK)
                view = ip.read_view(self.path, checked)
                self.assertEqual(view["rates"], ((50, 20), (-50, -20)))
                self.assertEqual(view["received_at"], start + WAIT + timedelta(seconds=2))
                self.assertEqual(view["checked_at"], checked)
                self.assertEqual(ip.read_view(self.path, due - TICK), view)
                self.denied(due, "IPPI_OUTDATED" if ip.window(due) else "IPPI_UNSCHEDULED")
                record = json.loads(self.path.read_bytes())
                with self.assertRaisesRegex(ValueError, "^IPPI_OUTDATED$"):
                    ip.validate(record, due)
                self.assertEqual(ip.validate(record, due, historical=True)["period"], period)

    def test_rereads_normalize_runtime_clocks_but_reject_noncanonical_storage(self):
        for period in ("2026-12", "2027-02", "2027-09"):
            item, book, checked = synthetic(period)
            self.store(item, book)
            baseline = ip.read_view(self.path, checked)
            for zone in ("America/Toronto", "Europe/Berlin", "Asia/Kathmandu", "Pacific/Kiritimati"):
                local = checked.astimezone(ZoneInfo(zone))
                self.assertEqual(ip.read_view(self.path, local), baseline)
                self.assertEqual(ip.window(local), ip.window(checked))
                self.assertEqual(ip.attempt(book, local), ip.attempt(book, checked))
                rebuilt = ip.projection(period, item["reserved_at"], item["receipts"], item["indices"], local)
                self.assertEqual(rebuilt["checked_at"], checked.isoformat())
                with self.assertRaises(ValueError):
                    ip.checked_stamp(local.isoformat())
        for fold in (0, 1):
            repeated = datetime(2027, 11, 7, 1, 30, tzinfo=ZoneInfo("America/Toronto"), fold=fold)
            self.assertEqual(ip.read_view(self.path, repeated), baseline)

    def test_invalid_runtime_clocks_never_reach_a_file_or_an_empty_journal(self):
        empty = dict(product=18100265, period=None, started_at=None)
        self.assertIsNone(ip.attempt(empty, FIRST_FOLLOWUP))
        for bad in (None, False, 0, "", " ", FIRST_FOLLOWUP.replace(tzinfo=None),
                    datetime(2027, 3, 14, 2, 30, tzinfo=ZoneInfo("America/Toronto")),
                    FIRST_FOLLOWUP.astimezone(timezone(timedelta(hours=15)))):
            with patch.object(ip, "_issue", side_effect=AssertionError):
                self.denied(bad, "IPPI_TIME")
            with self.assertRaises(ValueError):
                ip.attempt(empty, bad)

    def test_only_explicit_historical_mode_bypasses_the_display_cutoff(self):
        item, _, checked = synthetic()
        record = dict(projection=item, sha256=ip.digest(item))
        due = ip.WINDOWS[item["period"]][2]
        for mode in (None, 0, 1, "false", "true", [], {}):
            with self.assertRaises(ValueError):
                ip.validate(record, due, historical=mode)
        with self.assertRaises(ValueError):
            ip.validate(record, checked - TICK, historical=True)
        for key in ("reserved_at", "checked_at"):
            rewritten = dict(item)
            rewritten[key] = ip.checked_stamp(item[key]).astimezone(ZoneInfo("Europe/Berlin")).isoformat()
            with self.assertRaises(ValueError):
                ip.validate(dict(projection=rewritten, sha256=ip.digest(rewritten)), due, historical=True)

    def test_equivalent_offsets_on_disk_are_not_a_second_canonical_form(self):
        item, book, checked = synthetic()
        def eastern(text):
            return ip.checked_stamp(text).astimezone(ZoneInfo("America/Toronto")).isoformat()
        self.store(item, dict(book, started_at=eastern(book["started_at"])))
        self.denied(checked)
        for entry in ("reserved_at", "checked_at"):
            self.store(dict(item, **{entry: eastern(item[entry])}), book)
            self.denied(checked)
        for index in range(len(FEEDS)):
            altered = deepcopy(item)
            receipt = altered["receipts"][index]
            receipt["at"] = eastern(receipt["at"])
            self.store(altered, book)
            self.denied(checked)

    def test_bad_stored_clocks_across_all_sources_and_reservation(self):
        item, book, checked = synthetic()
        for text in (None, False, 0, "", " ", "2027-01-21", "2027-01-21T13:45:00",
                     "2027-01-21T13:45:00Z", "2027-01-21T13:45:00-00:00", "2027-01-21T13:45:00+00:60",
                     "2027-01-21T13:45:00.0000001+00:00", "2027-02-29T13:45:00+00:00"):
            for key in ("checked_at", "reserved_at"):
                self.store(dict(item, **{key: text}), book)
                self.denied(checked)
            for i in range(len(FEEDS)):
                altered = deepcopy(item)
                altered["receipts"][i]["at"] = text
                self.store(altered, book)
                self.denied(checked)
            self.store(item, dict(book, started_at=text))
            self.denied(checked)

    def test_neither_wait_nor_collection_window_can_be_bypassed(self):
        start = FIRST_FOLLOWUP + WAIT
        self.store(*synthetic(reserved=start - TICK)[:2])
        self.denied(start + WAIT)
        item, book, _ = synthetic(reserved=start)
        for limit in (start + WAIT, ip.WINDOWS["2026-12"][2]):
            if limit != start + WAIT:
                item, book, _ = synthetic(reserved=limit - timedelta(seconds=8))
            item["checked_at"] = (limit - TICK).isoformat()
            self.store(item, book)
            self.assertEqual(ip.read_view(self.path, limit - TICK)["checked_at"], limit - TICK)
            item["checked_at"] = limit.isoformat()
            self.store(item, book)
            self.denied(limit)
        item, book, now = synthetic()
        for index, bad in ((0, start - TICK), (1, start), (2, now + TICK)):
            altered = deepcopy(item)
            altered["receipts"][index]["at"] = bad.isoformat()
            self.store(altered, book)
            self.denied(now + timedelta(seconds=1))
        with self.assertRaises(ValueError):
            ip.attempt(book, start - TICK)

    def test_each_receipt_must_be_distinct_ordered_and_bound(self):
        item, book, now = synthetic()
        feeds = item["receipts"]
        for invalid in (None, {}, [], feeds[:2], feeds[::-1], feeds + [feeds[0]]):
            self.store(dict(item, receipts=invalid), book)
            self.denied(now)
        for i in range(3):
            for fields in ({"source": "other"}, {"extra": True}, {"sha256": None},
                           {"sha256": "a" * 63}, {"sha256": "A" * 64},
                           {"sha256": feeds[(i + 1) % 3]["sha256"]}):
                altered = deepcopy(item)
                altered["receipts"][i].update(fields)
                self.store(altered, book)
                self.denied(now)

    def test_digest_schema_metadata_and_empty_or_mismatched_reservation(self):
        item, book, now = synthetic()
        for key, bad in (("schema", True), ("product", 18100266), ("period", "2026-11"),
                         ("vectors", item["vectors"][::-1]), ("geography", "Other"), ("adjustment", "SA"),
                         ("basis", "2020=100"), ("unit", "percent"), ("order", item["order"][::-1]),
                         ("source", "elsewhere"), ("licence", ""), ("credit", "altered"), ("extra", True)):
            self.store(dict(item, **{key: bad}), book)
            self.denied(now)
        for key in item:
            self.store({k: v for k, v in item.items() if k != key}, book)
            self.denied(now)
        for altered in (None, {}, dict(book, extra=1), dict(book, product=True), dict(book, period=ip.FIRST),
                        dict(book, period=None, started_at=None), dict(book, started_at=now.isoformat()),
                        dict(book, period=None), dict(book, period="2027-01")):
            self.store(item, altered)
            self.denied(now)
        self.store(item, book)
        record = json.loads(self.path.read_bytes())
        record["projection"]["indices"][1][1] += 1
        self.path.write_text(json.dumps(record), encoding="utf-8")
        self.denied(now)

    def test_absolute_rounding_independent_of_decimal_context(self):
        for base, up, down, expected in ((400, 401, 399, "0.3"), (2000, 2001, 1999, "0.1"),
                                         (2001, 2002, 2000, "0.0"), (8, 9, 7, "12.5")):
            positive = Decimal(expected)
            negative = -positive
            with localcontext() as ctx:
                ctx.prec, ctx.rounding = 2, ROUND_DOWN
                ctx.traps[Inexact] = True
                rows = ip.changes([[base, base, up], [base, base, down]])
                self.assertEqual(rows, ((positive, positive), (negative, negative)))
                self.assertTrue(all(rate.as_tuple().exponent == -1 for row in rows for rate in row))
        self.assertEqual(ip.changes([[1, 1, 10_000_000]] * 2)[0][0], Decimal("999999900.0"))

    def test_reject_incomplete_pairs_and_non_integer_index_tenths(self):
        item, book, now = synthetic()
        levels = item["indices"]
        for bad in (None, {}, [], levels[:1], levels + [levels[0]], [levels[0][:2], levels[1]]):
            self.store(dict(item, indices=bad), book)
            self.denied(now)
        for i in range(2):
            for j in range(3):
                for invalid in (None, True, 0, -1, 10_000_001, "1.0", 1.0):
                    altered = deepcopy(item)
                    altered["indices"][i][j] = invalid
                    self.store(altered, book)
                    self.denied(now)

    def test_missing_corrupt_ambiguous_or_replaced_files_are_not_usable(self):
        item, book, now = synthetic()
        self.denied(now, "IPPI_MISSING")
        for target in (self.path, self.journal):
            self.store(item, book)
            valid_bytes = target.read_bytes()
            target.unlink()
            self.denied(now, "IPPI_MISSING")
            for bad in (b"", b"\xff", b"[]", b"{" + valid_bytes[1:-1] + b"," + valid_bytes[1:],
                        valid_bytes + b" " * 8192, b'{"a":1e-500}', b'{"a":NaN}'):
                target.write_bytes(bad)
                self.denied(now)
            target.write_bytes(valid_bytes)
            initial = ip.read_view(self.path, now)
            original = ip._issue
            replacement = target.with_suffix(".temporary")
            replacement.write_bytes(valid_bytes)

            def swap(path):
                result = original(path)
                if path == self.path and replacement.exists():
                    replacement.replace(target)
                return result

            with patch.object(ip, "_issue", side_effect=swap):
                self.denied(now)
            fresh = ip.read_view(self.path, now)
            self.assertEqual(fresh["rates"], initial["rates"])
            self.assertNotEqual(fresh["generation"], initial["generation"])
