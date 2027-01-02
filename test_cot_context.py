"""Synthetic offline collector snapshots, never observed CFTC positions.

Calendar fixtures are shared with the pure parser tests. No SDK or app import;
all provider responses are supplied by the strict fake client below.
"""
import copy
import csv
from datetime import date, datetime, timedelta, timezone
import io
import json
from pathlib import Path
import socket
import tempfile
import unittest
from unittest.mock import patch
import zipfile

import requests

import cot_context as cot
from test_cot_freshness import annual_table, page


NOW = datetime(2026, 12, 4, 20, 45, tzinfo=timezone.utc)
CODE = "096742"
HEADER = ["CFTC Contract Market Code", "As of Date in Form YYYY-MM-DD",
          "Noncommercial Positions-Long (All)", "Noncommercial Positions-Short (All)"]


def csv_body(rows, headers=HEADER):
    stream = io.StringIO()
    writer = csv.writer(stream)
    writer.writerow(headers)
    writer.writerows(rows)
    return stream.getvalue().encode()


def archive(body, name="annual.txt"):
    stream = io.BytesIO()
    with zipfile.ZipFile(stream, "w", zipfile.ZIP_DEFLATED) as z:
        z.writestr(name, body)
    return stream.getvalue()


class Response:
    def __init__(self, content, url, status=200):
        self.content, self.url, self.status_code = content, url, status

    def raise_for_status(self):
        if self.status_code >= 400:
            raise RuntimeError("PRIVATE_HTTP_BODY_NOT_FOR_PUBLIC_STATE")

    def iter_content(self, chunk_size):
        for start in range(0, len(self.content), chunk_size):
            yield self.content[start:start + chunk_size]

    def close(self):
        pass


class Client:
    def __init__(self, as_of="2026-12-01"):
        self.calls = []
        weekly = csv_body([[CODE, as_of, 0, 0]])
        self.responses = {cot.CALENDAR_URL: page().encode(), cot.WEEKLY_URL: weekly}
        for year in range(2026, 2022, -1):
            # Six synthetic historical Tuesdays per archive, not actual values.
            end = date(year, 10, 20)
            end -= timedelta(days=(end.weekday() - 1) % 7)
            rows = [[CODE, (end - timedelta(weeks=i)).isoformat(), i, 0] for i in range(6)]
            self.responses[cot.HISTORY_URL.format(year=year)] = archive(csv_body(rows))

    def get(self, url, **kwargs):
        self.calls.append(url)
        assert kwargs == {"timeout": 30, "allow_redirects": False, "stream": True}
        result = self.responses[url]  # No guessed provider URL can pass.
        if isinstance(result, Exception):
            raise result
        return result if isinstance(result, Response) else Response(result, url)


class SnapshotTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory(prefix="cot-context-offline-")
        self.addCleanup(self.directory.cleanup)
        self.path = Path(self.directory.name) / "cot_context.json"
        self.guards = []
        self.network_attempts = 0
        def blocked(*args, **kwargs):
            self.network_attempts += 1
            raise AssertionError("OFFLINE_NETWORK_ATTEMPT")
        for target, attribute in [(requests.adapters.HTTPAdapter, "send"), (socket, "create_connection"),
                                  (socket.socket, "connect"), (socket.socket, "connect_ex"),
                                  (socket, "getaddrinfo")]:
            guard = patch.object(target, attribute, side_effect=blocked)
            guard.start()
            self.addCleanup(guard.stop)
        self.addCleanup(lambda: self.assertEqual(self.network_attempts, 0, "even caught network attempts fail"))
        self.client = Client()

    def collect(self, now=NOW, client=None):
        return cot.collect_context(client or self.client, now, self.path)

    def snapshot(self, now=NOW):
        return cot.read_context(self.path, now)

    def seed(self):
        self.assertEqual(self.collect()["status"], "UPDATED")
        return self.snapshot()

    def test_bootstrap_exact_sources_public_shape_and_zero_positions(self):
        snapshot = self.seed()
        self.assertEqual(self.client.calls, [cot.CALENDAR_URL, cot.WEEKLY_URL] +
                         [cot.HISTORY_URL.format(year=y) for y in range(2026, 2022, -1)])
        self.assertEqual(snapshot["weekly_codes"], [CODE])
        self.assertEqual(snapshot["weekly_as_of"], "2026-12-01")
        self.assertEqual(snapshot["report_type"], "legacy_fut")
        self.assertEqual(snapshot["fetched_at"], NOW.isoformat())
        self.assertIsNone(snapshot["last_error"])
        self.assertNotIn("published_at", snapshot)
        self.assertEqual(snapshot["records"][-1], dict(code=CODE, as_of="2026-12-01", long=0, short=0))
        self.assertEqual({f.name for f in self.path.parent.iterdir()}, {"cot_context.json"})

    def test_success_30_minute_cooldown_survives_new_client_without_advancing_fetch(self):
        before = self.seed()
        other = Client()
        result = self.collect(NOW + timedelta(minutes=29), other)
        self.assertEqual(result["status"], "COOLDOWN")
        self.assertEqual(other.calls, [])
        self.assertEqual(self.snapshot(NOW + timedelta(minutes=29)), before)
        self.assertEqual(self.collect(NOW + timedelta(minutes=30), other)["status"], "UPDATED")
        self.assertEqual(other.calls, [cot.CALENDAR_URL, cot.WEEKLY_URL])

    def test_success_after_59_minutes_refreshes_but_failure_has_full_hour_backoff(self):
        self.seed()
        successful = Client()
        self.assertEqual(self.collect(NOW + timedelta(minutes=59), successful)["status"], "UPDATED")
        self.assertEqual(successful.calls, [cot.CALENDAR_URL, cot.WEEKLY_URL])
        failed_at = NOW + timedelta(minutes=89)
        failing = Client()
        failing.responses[cot.WEEKLY_URL] = RuntimeError("synthetic CFTC failure")
        self.assertEqual(self.collect(failed_at, failing)["status"], "ERROR")
        other = Client()
        self.assertEqual(self.collect(failed_at + timedelta(minutes=59), other),
                         {"status": "COOLDOWN", "reason": "COT_WEEKLY_UNAVAILABLE"})
        self.assertEqual(other.calls, [])

    def test_new_planned_boundary_forces_one_refresh_inside_hour(self):
        earlier = NOW.replace(minute=20)
        self.assertEqual(self.collect(earlier, Client("2026-11-24"))["status"], "UPDATED")
        other = Client()
        after = NOW.replace(minute=35)
        self.assertEqual(self.collect(after, other)["status"], "UPDATED")
        self.assertEqual(other.calls, [cot.CALENDAR_URL, cot.WEEKLY_URL])
        third = Client()
        self.assertEqual(self.collect(after + timedelta(minutes=1), third)["status"], "COOLDOWN")
        self.assertEqual(third.calls, [])

    def test_january_bootstrap_uses_validated_weekly_year_not_unpublished_new_year(self):
        # The last weekly-only year boundary precedes the December 2026 transition.
        self.client = Client("2025-12-23")
        self.client.responses[cot.CALENDAR_URL] = page(annual_table(2025), annual_table(2026)).encode()
        self.client.responses[cot.HISTORY_URL.format(year=2022)] = archive(csv_body([[CODE, "2022-10-18", 1, 0]]))
        january = datetime(2026, 1, 1, 20, 45, tzinfo=timezone.utc)
        self.assertEqual(self.collect(january)["status"], "UPDATED")
        self.assertEqual(self.client.calls, [cot.CALENDAR_URL, cot.WEEKLY_URL] +
                         [cot.HISTORY_URL.format(year=y) for y in range(2025, 2021, -1)])
        self.assertNotIn(cot.HISTORY_URL.format(year=2026), self.client.calls)
        self.assertEqual(self.snapshot(january)["weekly_as_of"], "2025-12-23")

    def test_new_schedule_preserves_two_distinct_days_and_blocks_old_cadence(self):
        import cot_freshness as cf
        cal = cf.ReleaseCalendar((2026,2027), cf._DUAL_DATES, dual=True)
        self.seed()
        start = datetime(2026,12,16,20,30,tzinfo=timezone.utc)
        old = Client("2026-12-08")
        self.assertEqual(self.collect(start, old)["reason"],"COT_CALENDAR_INVALID")
        self.assertEqual(old.calls,[cot.CALENDAR_URL])
        for offset,day in ((0,"2026-12-14"),(2,"2026-12-16")):
            at = start + timedelta(days=offset, hours=1)
            client = Client(day)
            client.responses[cot.CALENDAR_URL] = ("<p>unrelated</p>"+cal.public_html()).encode()
            self.assertEqual(self.collect(at,client)["status"],"UPDATED")
            self.assertEqual(client.calls,[cot.CALENDAR_URL, cot.WEEKLY_URL])
            raw = self.snapshot(at)
            self.assertEqual(raw["weekly_as_of"], day)
            self.assertNotIn("unrelated",raw["calendar_html"])
        self.assertEqual([r["as_of"] for r in raw["records"]][-2:],["2026-12-14","2026-12-16"])


    def test_failed_attempt_preserves_old_data_and_success_timestamps_but_is_visible(self):
        before = self.seed()
        self.client.responses[cot.WEEKLY_URL] = RuntimeError("PRIVATE_SECRET_BODY")
        later = NOW + timedelta(hours=1)
        self.assertEqual(self.collect(later), {"status": "ERROR", "reason": "COT_WEEKLY_UNAVAILABLE"})
        saved = self.snapshot(later)
        for key in ("records", "fetched_at", "calendar_checked_at", "weekly_as_of", "weekly_codes"):
            self.assertEqual(saved[key], before[key])
        self.assertEqual(saved["last_error"], "COT_WEEKLY_UNAVAILABLE")
        self.assertEqual(saved["last_attempt_at"], later.isoformat())
        self.assertNotIn("PRIVATE", self.path.read_text())
        other = Client()
        self.assertEqual(self.collect(later + timedelta(minutes=5), other)["status"], "COOLDOWN")
        self.assertEqual(other.calls, [])

    def test_first_failure_is_durable_and_readable_without_invented_records(self):
        self.client.responses[cot.CALENDAR_URL] = RuntimeError("PRIVATE")
        self.assertEqual(self.collect()["status"], "ERROR")
        state = self.snapshot()
        self.assertEqual(state["records"], [])
        self.assertIsNone(state["fetched_at"])
        self.assertEqual(state["last_error"], "COT_CALENDAR_UNAVAILABLE")
        other = Client()
        self.assertEqual(self.collect(NOW + timedelta(minutes=2), other)["status"], "COOLDOWN")
        self.assertEqual(other.calls, [])

    def test_obsolete_weekly_does_not_pass_recent_annual_age_tolerance(self):
        self.assertEqual(self.collect(client=Client("2026-11-24")),
                         {"status": "ERROR", "reason": "COT_WEEKLY_NOT_CURRENT"})
        self.assertEqual(self.snapshot()["records"], [])
        self.assertEqual(len(self.client.calls), 0)

    def test_schema_or_html_errors_and_future_weekly_never_become_success(self):
        for body in (b"<html>Access Denied</html>", b"code,long,short\n096742,0,0",
                     csv_body([[CODE, "2026-12-08", 0, 0]]),
                     csv_body([[CODE, "2026-12-01", "", 0]]),
                     csv_body([[CODE, "2026-12-01", "NaN", 0]])):
            with self.subTest(body=body[:20]):
                self.path.unlink(missing_ok=True)
                self.client.responses[cot.WEEKLY_URL] = body
                self.assertEqual(self.collect()["status"], "ERROR")
                self.assertEqual(self.snapshot()["records"], [])

    def test_identical_duplicates_deduplicate_but_conflict_is_never_keep_last(self):
        same = [CODE, "2026-12-01", 0, 0]
        self.client.responses[cot.WEEKLY_URL] = csv_body([same, same])
        snap = self.seed()
        self.assertEqual(sum(r["as_of"] == "2026-12-01" for r in snap["records"]), 1)
        # A conflicting annual snapshot/current-file observation remains invalid.
        self.client.responses[cot.WEEKLY_URL] = csv_body([[CODE, "2026-12-01", 1, 0]])
        later = NOW + timedelta(hours=1)
        self.assertEqual(self.collect(later)["reason"], "COT_RECORD_CONFLICT")
        self.assertEqual(self.snapshot(later)["records"], snap["records"])

    def test_no_more_than_156_unique_records_and_no_usd_proxy(self):
        for year in range(2026, 2022, -1):
            start = date(year, 1, 1)
            start += timedelta(days=(1 - start.weekday()) % 7)
            dates = [start + timedelta(weeks=i) for i in range(53)]
            rows = [[CODE, d.isoformat(), 0, 0] for d in dates
                    if d.year == year and d <= date(2026, 11, 24)]
            rows += [["098662", rows[-1][1], 999, 0]]
            self.client.responses[cot.HISTORY_URL.format(year=year)] = archive(csv_body(rows))
        snap = self.seed()
        self.assertEqual(len(snap["records"]), 156)
        self.assertEqual({r["code"] for r in snap["records"]}, {CODE})
        self.assertNotIn("098662", cot.LIVE_CODES)

    def test_current_membership_does_not_inherit_missing_contract_from_annual(self):
        rows = [["092741", "2026-12-01", 0, 0], [CODE, "2026-10-20", 0, 0]]
        self.client.responses[cot.HISTORY_URL.format(year=2026)] = archive(csv_body(rows))
        snap = self.seed()
        self.assertIn("092741", {r["code"] for r in snap["records"]})
        self.assertEqual(snap["weekly_codes"], [CODE])

    def test_annual_zip_only_reads_exact_bounded_member_never_extracts(self):
        self.client.responses[cot.HISTORY_URL.format(year=2026)] = archive(b"secret", "../annual.txt")
        with patch.object(zipfile.ZipFile, "extractall", side_effect=AssertionError("never extract")):
            self.assertEqual(self.collect()["reason"], "COT_HISTORY_INVALID")
        self.assertEqual({f.name for f in self.path.parent.iterdir()}, {"cot_context.json"})
        self.path.unlink()
        self.client.responses[cot.HISTORY_URL.format(year=2026)] = archive(csv_body([[CODE, "2025-12-30", 0, 0]]))
        self.assertEqual(self.collect()["reason"], "COT_HISTORY_INVALID")

    def test_alias_dates_and_codes_must_agree_and_codes_retain_leading_zero(self):
        header = HEADER + ["CFTC_Contract_Market_Code", "As of Date in Form YYMMDD"]
        self.client.responses[cot.WEEKLY_URL] = csv_body([[CODE, "2026-12-01", 0, 0, CODE, "261201"]], header)
        self.seed()
        self.path.unlink()
        self.client.responses[cot.WEEKLY_URL] = csv_body([[CODE, "2026-12-01", 0, 0, CODE, "261124"]], header)
        self.assertEqual(self.collect()["reason"], "COT_WEEKLY_INVALID")

    def test_reader_allowlist_duplicates_numbers_dates_and_record_cap_are_strict(self):
        original = self.seed()
        for field, value in [("report_type", "legacy_futopt"), ("private_secret", "LEAK"),
                             ("last_error", "PRIVATE"), ("weekly_codes", ["098662"]),
                             ("last_attempt_at", "2026-12-04T20:45:00"),
                             ("fetched_at", "2026-12-04T20:45:00+01:00")]:
            bad = copy.deepcopy(original); bad[field] = value
            self.assertIsNone(cot.decode_context(bad, NOW))
        for value in (True, None, float("nan"), -1, 0.5):
            bad = copy.deepcopy(original); bad["records"][0]["long"] = value
            self.assertIsNone(cot.decode_context(bad, NOW))
        raw = json.dumps(original)
        self.assertIsNone(cot.decode_context(raw[:-1] + ',"schema_version":1}', NOW))
        self.assertIsNone(cot.decode_context(raw.replace('"long": 5', '"long": NaN'), NOW))
        bad = copy.deepcopy(original); bad["records"] *= 100
        self.assertIsNone(cot.decode_context(bad, NOW))

    def test_invalid_calendar_and_redirect_are_fixed_failures(self):
        self.client.responses[cot.CALENDAR_URL] = b"<html>Unavailable</html>"
        self.assertEqual(self.collect()["reason"], "COT_CALENDAR_INVALID")
        self.path.unlink()
        self.client.responses[cot.CALENDAR_URL] = Response(page().encode(), "https://other.invalid/private", 302)
        self.assertEqual(self.collect()["reason"], "COT_CALENDAR_UNAVAILABLE")

    def test_euro_market_name_and_alias_conflicts_are_rejected_before_public_normalizing(self):
        headers = HEADER + ["Market and Exchange Names", "Market_and_Exchange_Names"]
        correct = "EURO FX - CHICAGO MERCANTILE EXCHANGE"
        for names, accepted in [([correct, correct.lower()], True),
                                ([correct, "USD INDEX - ICE FUTURES U.S."], False)]:
            self.path.unlink(missing_ok=True)
            self.client.responses[cot.WEEKLY_URL] = csv_body([["099741", "2026-12-01", 0, 0] + names], headers)
            result = self.collect()
            self.assertEqual(result["status"], "UPDATED" if accepted else "ERROR")
            if accepted:
                self.assertEqual(self.snapshot()["weekly_codes"], ["099741"])

    def test_stream_limit_stops_reading_and_closes_without_using_eager_content(self):
        class Streaming(Response):
            def __init__(self):
                self.url, self.status_code, self.chunks, self.closed = cot.CALENDAR_URL, 200, 0, False

            @property
            def content(self):
                raise AssertionError("eager content access")

            def iter_content(self, chunk_size):
                for _ in range(100):
                    self.chunks += 1
                    yield b"x" * 20

            def close(self):
                self.closed = True

        response = Streaming()
        self.client.responses[cot.CALENDAR_URL] = response
        with self.assertRaises(ValueError):
            cot._get(self.client, cot.CALENDAR_URL, 30)
        self.assertEqual(response.chunks, 2)
        self.assertTrue(response.closed)

    def test_atomic_write_failure_prevents_provider_attempt_and_preserves_bytes(self):
        self.seed(); before = self.path.read_bytes(); other = Client()
        with patch("cot_context.os.replace", side_effect=OSError("PRIVATE_PATH")):
            self.assertEqual(self.collect(NOW + timedelta(hours=1), other)["reason"], "COT_STATE_WRITE_FAILED")
        self.assertEqual(other.calls, [])
        self.assertEqual(self.path.read_bytes(), before)
        self.assertEqual({f.name for f in self.path.parent.iterdir()}, {"cot_context.json"})

    def test_read_and_decode_never_use_client_or_network(self):
        snap = self.seed()
        self.assertEqual(cot.decode_context(json.dumps(snap).encode(), NOW), snap)
        self.assertIsNone(cot.read_context(self.path.with_name("absent.json"), NOW))
        self.path.write_bytes(b"{broken")
        self.assertIsNone(self.snapshot())

    def test_existing_corrupt_or_future_cooldown_state_never_bootstraps_or_overwrites(self):
        snapshot = self.seed()
        future = copy.deepcopy(snapshot)
        future["last_attempt_at"] = (NOW + timedelta(minutes=10)).isoformat()
        for raw in (b"{broken", json.dumps(future).encode()):
            with self.subTest(raw=raw[:25]):
                self.path.write_bytes(raw)
                other = Client()
                self.assertEqual(self.collect(NOW + timedelta(minutes=1), other),
                                 {"status": "ERROR", "reason": "COT_STATE_INVALID"})
                self.assertEqual(other.calls, [])
                self.assertEqual(self.path.read_bytes(), raw)

    def test_existing_unreadable_state_never_requests_or_overwrites(self):
        self.seed()
        original = self.path.read_bytes()
        other = Client()
        with patch.object(Path, "open", side_effect=PermissionError("PRIVATE_PATH")):
            self.assertEqual(self.collect(NOW + timedelta(hours=1), other),
                             {"status": "ERROR", "reason": "COT_STATE_READ_ERROR"})
        self.assertEqual(other.calls, [])
        self.assertEqual(self.path.read_bytes(), original)

    def test_fresh_weekly_with_old_calendar_timestamp_is_invalid_even_on_retained_failure(self):
        snapshot = self.seed()
        snapshot["calendar_checked_at"] = (NOW - timedelta(days=30)).isoformat()
        for error in (None, "COT_WEEKLY_UNAVAILABLE"):
            with self.subTest(error=error):
                snapshot["last_error"] = error
                self.assertIsNone(cot.decode_context(snapshot, NOW))
        # Equivalent UTC spellings represent the same original successful check.
        snapshot["calendar_checked_at"] = NOW.isoformat().replace("+00:00", "Z")
        self.assertIsNotNone(cot.decode_context(snapshot, NOW))


    def test_strict_utc_receipts_consistent_across_python_versions(self):
        value = self.seed()
        for field in ("last_attempt_at", "fetched_at", "calendar_checked_at"):
            for suffix in ("-00:00", "+00:00:00", ".0000001Z", "+00", ""):
                with self.subTest(field=field, suffix=suffix):
                    self.assertIsNone(cot.decode_context(
                        dict(value, **{field: "2026-12-04T20:45:00" + suffix}), NOW))
        for fraction in ("1", "12", "123", "1234", "12345", "123456"):
            self.assertEqual(cot._timestamp("2026-12-04T20:45:00." + fraction + "Z"),
                             NOW.replace(microsecond=int(fraction.ljust(6, "0"))))

    def test_invalid_instants_prevent_initial_request_and_state_creation(self):
        from zoneinfo import ZoneInfo
        for bad in (NOW.replace(tzinfo=None), NOW.astimezone(timezone(timedelta(hours=15))),
                    NOW.astimezone(timezone(timedelta(seconds=1))),
                    datetime(2026, 3, 29, 2, 30, tzinfo=ZoneInfo("Europe/Berlin"))):
            client = Client()
            self.assertEqual(self.collect(bad, client), {"status": "ERROR", "reason": "COT_INVALID_TIME"})
            self.assertEqual(client.calls, [])
            self.assertFalse(self.path.exists())

    def test_both_real_autumn_hours_remain_distinct(self):
        from zoneinfo import ZoneInfo
        repeated = datetime(2026, 10, 25, 2, 30, tzinfo=ZoneInfo("Europe/Berlin"))
        self.assertEqual(cot._now(repeated.replace(fold=1)) - cot._now(repeated), timedelta(hours=1))


if __name__ == "__main__":
    unittest.main()
