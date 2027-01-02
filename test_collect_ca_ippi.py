"""Simulate publication and public source failures without any provider requests."""
import hashlib
import io
import json
import os
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager, redirect_stdout, redirect_stderr
from datetime import timedelta
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

import requests

import ca_ippi as ca
import collect_ca_ippi as collect
import collect_ppi as base
import test_ca_ippi_source as source

SECOND = timedelta(seconds=1)
EPS = timedelta(microseconds=1)
START = source.RELEASE + ca.RELEASE_WAIT


def feeds(released):
    metadata, points, info, table = source._fixture(released)
    return (source._encode(metadata), source._encode(points), source._zip(source._csv(table), source._csv(info)))


def provider(now):
    return dict(status="SUCCESS", last_attempt_at=(now - SECOND).isoformat(),
                last_checked_at=now.isoformat(), requests_this_run=6,
                requests_observed_utc_day=12, requests_uncertain_utc_day=0,
                requests_reserved_utc_day=12, counted_day_utc=now.date().isoformat(),
                outcomes_this_run={"SUCCESS": 6}, usage_complete=True, prior_usage_uncertain=False)


def store_status(folder, row):
    base.save(folder.parent / collect._STATUS, dict(last_run_timestamp=(ca.stamp(row["last_attempt_at"]) - SECOND).isoformat(),
                                         providers={collect.HOST: row}))


@contextmanager
def sandbox():
    with tempfile.TemporaryDirectory() as tmp:
        folder = Path(tmp) / "research_data"
        folder.mkdir()
        t = ca.WINDOWS[ca.FIRST][1] + timedelta(days=1)
        receipts = [dict(source=name, at=t.isoformat(), sha256=hashlib.sha256(name.encode()).hexdigest())
                    for name in ca.FEEDS + ("daily_table",)]
        item = ca.projection(ca.FIRST, None, receipts, ((970, 996, 1012), (801, 802, 803)), t)
        base.save(folder / ca.NAME, dict(projection=item, sha256=ca.digest(item)))
        base.save(folder / ca.JOURNAL, dict(product=ca.PRODUCT, period=None, started_at=None))
        store_status(folder, provider(START))
        with patch.object(ca, "INITIAL_DIGEST", ca.digest(item)):
            yield folder


def reply(index, body, *, status=200, **headers):
    response = requests.Response()
    response.url = collect._URLS[index]
    response.status_code = status
    response.headers.update({"Content-Type": "application/zip" if index == 2 else "application/json; charset=utf-8",
                             "Content-Length": str(len(body)), **headers})
    response._content = body
    response._content_consumed = True
    return response


class Collection(unittest.TestCase):
    def setUp(self):
        self.payload = feeds(source.RELEASE)

    def test_calendar_transition_and_repeated_runs(self):
        with sandbox() as folder:
            self.assertFalse(collect.reserve(folder, START - EPS))
            self.assertFalse(collect.reserve(folder, ca.WINDOWS[ca.FIRST][1]))
            for period, opened, due in list(ca.WINDOWS.values())[1:]:
                with self.subTest(period=period):
                    now = opened + ca.RELEASE_WAIT
                    store_status(folder, provider(now))
                    self.assertTrue(collect.reserve(folder, now))
                    self.assertFalse(collect.reserve(folder, now))
                    bodies, calls, tick = feeds(opened), [], [now]

                    def obtain(i, guard):
                        calls.append(i)
                        tick[0] += SECOND
                        guard()
                        return bodies[i]

                    collect.refresh(folder, now, obtain, clock=lambda: tick[0])
                    self.assertEqual(calls, [0, 1, 2])
                    self.assertFalse(collect.reserve(folder, tick[0]))
                    result = ca.read_view(folder / ca.NAME, due - EPS)
                    self.assertEqual(result["period"], period)
                    self.assertEqual(result["received_at"], now + 2 * SECOND)
                    self.assertEqual(result["checked_at"], now + 3 * SECOND)
                    self.assertEqual(result["rates"], ca.changes([list(r) for r in source.EXPECTED]))
                    with self.assertRaises(ValueError):
                        ca.read_view(folder / ca.NAME, due)
                    with self.assertRaises((OSError, ValueError)):
                        collect.refresh(folder, now + 4*SECOND, obtain, clock=lambda: now + 4*SECOND)
                    self.assertEqual(calls, [0, 1, 2])
            self.assertFalse(collect.reserve(folder, due + ca.RELEASE_WAIT))

    def test_corrupt_previous_journal_and_budget_block_reservation(self):
        for file in (ca.NAME, ca.JOURNAL, "../" + collect._STATUS):
            for invalid in ("", "{}", '{"period":"2027-01","period":"2026-12"}', None):
                with self.subTest(file=file), sandbox() as folder:
                    target = folder / file
                    if invalid is None:
                        target.unlink()
                    else:
                        target.write_text(invalid)
                    with self.assertRaises((ValueError, KeyError, TypeError)):
                        collect.reserve(folder, START)
                    self.assertFalse(base._pending(folder, "CAD").exists())
        for fields in (dict(retry_after_at=(START + EPS).isoformat()), dict(status="PROVIDER_COOLDOWN"),
                       dict(last_checked_at=(START + EPS).isoformat()), dict(requests_this_run=78),
                       dict(last_checked_at=(START - ca.ATTEMPT_LIMIT).isoformat()),
                       dict(outcomes_this_run={"HTTP_429": 1}), dict(last_checked_at=""),
                       dict(requests_this_run=0), dict(requests_this_run=7),
                       dict(remaining=0, limit=9), dict(last_failure_at=(START+EPS).isoformat()),
                       dict(requests_observed_utc_day=1,requests_reserved_utc_day=1),
                       dict(data_status="OFFICIAL_OUTAGE_PAGE", data_status_at=START.isoformat()),
                       dict(last_attempt_at=(START + 3*SECOND).isoformat())):
            with sandbox() as folder:
                store_status(folder, dict(provider(START), **fields))
                with self.assertRaises(ValueError):
                    collect.reserve(folder, START)
                self.assertFalse(base._pending(folder, "CAD").exists())

    def test_no_retry_after_interruption_but_next_issue_allowed(self):
        for index in range(3):
            for failed in (None, b"", b"bad", b"x"*(collect._LIMITS[index]+1)):
                with sandbox() as folder:
                    record = (folder / ca.NAME).read_bytes()
                    self.assertTrue(collect.reserve(folder, START))
                    calls = []

                    def fetch(i, tick):
                        calls.append(i)
                        if i != index:
                            return self.payload[i]
                        if failed is None:
                            raise TimeoutError
                        return failed

                    with self.assertRaises((OSError, ValueError)):
                        collect.refresh(folder, START, fetch, clock=lambda: START)
                    self.assertFalse(collect.reserve(folder, START))
                    with self.assertRaises((ValueError, OSError)):
                        collect.refresh(folder, START, fetch, clock=lambda: START)
                    self.assertEqual(calls, list(range(index+1)))
                    self.assertEqual((folder / ca.NAME).read_bytes(), record)
                    later = ca.WINDOWS["2027-01"][1]
                    store_status(folder, provider(later + ca.RELEASE_WAIT))
                    self.assertTrue(collect.reserve(folder, later + ca.RELEASE_WAIT))

    def test_invalid_times_and_changed_files_during_each_transfer(self):
        for idx in range(3):
            for bad in (None, "", START.replace(tzinfo=None), START-EPS, START+ca.ATTEMPT_LIMIT,
                        ca.NAME, ca.JOURNAL):
                with sandbox() as folder:
                    collect.reserve(folder, START)
                    calls, clock = [], [START]

                    def obtain(i, guard):
                        calls.append(i)
                        if i == idx:
                            if bad in (ca.NAME, ca.JOURNAL):
                                path = folder / bad
                                base.save(path, json.loads(path.read_bytes()))
                            else:
                                clock[0] = bad
                        return self.payload[i]

                    with self.assertRaises(ValueError):
                        collect.refresh(folder, START, obtain, clock=lambda: clock[0])
                    self.assertEqual(calls, list(range(idx+1)))
                    self.assertEqual(json.loads((folder / ca.NAME).read_bytes())["projection"]["period"], ca.FIRST)

    def test_expiry_during_final_disk_check(self):
        for change in (ca.ATTEMPT_LIMIT-EPS, ca.ATTEMPT_LIMIT):
            with sandbox() as folder:
                collect.reserve(folder, START)
                clock = [START]

                def last_disk_check(_):
                    clock[0] = START + change

                with patch("publication_guard.validate_outputs", last_disk_check):
                    if change == ca.ATTEMPT_LIMIT:
                        with self.assertRaises(ValueError):
                            collect.refresh(folder, START, lambda i, _: self.payload[i], clock=lambda: clock[0])
                    else:
                        collect.refresh(folder, START, lambda i, _: self.payload[i], clock=lambda: clock[0])
                expected = "2026-12" if change < ca.ATTEMPT_LIMIT else ca.FIRST
                self.assertEqual(json.loads((folder / ca.NAME).read_bytes())["projection"]["period"], expected)

    def test_fresh_checkout_cannot_replay_or_start_unpublished(self):
        with sandbox() as folder, patch("requests.Session") as network:
            collect.reserve(folder, START)
            with patch.dict(os.environ, {"FX_COLLECTOR": "1"}), patch.object(
                    collect.transfer.subprocess, "run", side_effect=OSError):
                with self.assertRaises(OSError):
                    collect.refresh(folder, START, clock=lambda: START)
            base._pending(folder, "CAD").unlink()
            with patch.object(collect, "_published"):
                with self.assertRaises((ValueError, OSError)):
                    collect.refresh(folder, START, clock=lambda: START)
            network.assert_not_called()

    def test_provider_replacement_during_git_confirmation_stops_before_claim(self):
        with sandbox() as folder, patch("requests.Session") as network:
            collect.reserve(folder, START)
            with patch.object(collect, "_published", side_effect=lambda f: store_status(f, provider(START))):
                with self.assertRaises(ValueError):
                    collect.refresh(folder, START, clock=lambda: START)
            self.assertTrue(base._pending(folder, "CAD").is_file())
            network.assert_not_called()

    def test_competing_processes_consume_only_one_reservation(self):
        with sandbox() as folder, ThreadPoolExecutor(max_workers=4) as threads:
            self.assertEqual(sum(threads.map(lambda _: collect.reserve(folder, START), range(4))), 1)
            calls = []

            def obtain(i, guard):
                calls.append(i)
                return self.payload[i]

            def refresh(_):
                try:
                    collect.refresh(folder, START, obtain, clock=lambda: START)
                    return 1
                except (ValueError, OSError):
                    return 0

            self.assertEqual(sum(threads.map(refresh, range(4))), 1)
            self.assertEqual(calls, [0, 1, 2])

    def test_response_boundaries(self):
        for i, body in enumerate(self.payload):
            self.assertEqual(collect._body(reply(i,body),i,lambda: START), body)
            for bad in ({"status": 206}, {"Content-Type": "text/html"}, {"Content-Encoding":"gzip"},
                        {"Content-Range":"x"}, {"Location":"x"}, {"Transfer-Encoding":"chunked"},
                        {"Content-Length":"1"}, {"Retry-After":"30"}, {"Content-Length": "-4"}):
                with self.assertRaises(ValueError):
                    collect._body(reply(i,body,**bad),i,lambda: START)
            for attr, value in (("url", collect._URLS[i]+"/"), ("history", [1])):
                response = reply(i,body)
                setattr(response,attr,value)
                with self.assertRaises(ValueError):
                    collect._body(response,i,lambda: START)

    def test_transport_gate_and_retry_after(self):
        for pause in (False, True):
            with sandbox() as folder, patch.dict(os.environ, {"FX_COLLECTOR":"1"}), patch(
                    "requests.Session") as sessions, patch.object(collect, "_published"):
                collect.reserve(folder, START)
                session = sessions.return_value.__enter__.return_value
                options = {"status": 429, "Retry-After": "7200"} if pause else {}
                session.post.side_effect = [reply(0,self.payload[0]), reply(1,self.payload[1],**options)]
                session.get.return_value = reply(2,self.payload[2])
                if pause:
                    with self.assertRaises(ValueError):
                        collect.refresh(folder, START, clock=lambda: START)
                else:
                    collect.refresh(folder, START, clock=lambda: START)
                self.assertFalse(session.trust_env)
                self.assertEqual(session.post.call_count, 2)
                self.assertEqual(session.get.call_count, 0 if pause else 1)
                for i, (_, args, kwargs) in enumerate(session.post.mock_calls + session.get.mock_calls):
                    self.assertEqual(args, (collect._URLS[i],))
                    self.assertFalse(kwargs["allow_redirects"])
                    self.assertNotIn("auth", kwargs)
                    self.assertTrue(kwargs["stream"])
                    self.assertEqual(kwargs.get("json"), None if i == 2 else [
                        dict(vectorId=v, **({"latestN": 14} if i == 1 else {})) for v in ca.VECTORS])
                state = json.loads((folder.parent / collect._STATUS).read_bytes())
                from run_data_collection import _public_status
                self.assertEqual(_public_status(state),state)
                row = state["providers"][collect.HOST]
                self.assertEqual(row["requests_this_run"], 8 if pause else 9)
                self.assertEqual(row["requests_observed_utc_day"], 14 if pause else 15)
                if pause:
                    self.assertEqual(ca.stamp(row["retry_after_at"]), START + timedelta(hours=2))

    def test_intervening_provider_file_change_stops_remaining_requests(self):
        for index in range(3):
            for change in ("missing", "empty", "equal", "blocked", "different provider"):
                with self.subTest(index=index, change=change), sandbox() as folder, patch.dict(
                        os.environ, {"FX_COLLECTOR": "1"}), patch("requests.Session") as sessions, patch.object(
                        collect, "_published"):
                    self.assertTrue(collect.reserve(folder, START))
                    old = (folder / ca.NAME).read_bytes()
                    path = folder.parent / collect._STATUS
                    session = sessions.return_value.__enter__.return_value
                    responses = [reply(j, content) for j, content in enumerate(self.payload)]
                    changed = []
                    calls = []

                    def disrupt(_):
                        status = json.loads(path.read_bytes())
                        if change == "missing":
                            path.unlink()
                        else:
                            if change == "empty":
                                status = {}
                            elif change == "blocked":
                                status["providers"][collect.HOST]["status"] = "HTTP_429"
                            elif change == "different provider":
                                status["providers"]["www.boj.or.jp"] = provider(START)
                            base.save(path, status)
                        changed.append(path.read_bytes() if path.exists() else None)
                        yield self.payload[index]

                    responses[index].iter_content = disrupt

                    def transfer(url, **options):
                        calls.append(url)
                        return responses[len(calls)-1]

                    session.post.side_effect = session.get.side_effect = transfer
                    with self.assertRaises((ValueError, KeyError)):
                        collect.refresh(folder, START, clock=lambda: START)
                    self.assertEqual(len(calls), index+1)
                    self.assertEqual(changed, [path.read_bytes() if path.exists() else None])
                    self.assertTrue(old == (folder / ca.NAME).read_bytes())

    def test_no_read_after_late_headers_or_redirect(self):
        for status in (200, 302, 307):
            with self.subTest(status=status), sandbox() as folder, patch.dict(
                    os.environ, {"FX_COLLECTOR": "1"}), patch.object(collect, "_published"):
                collect.reserve(folder, START)
                clock = [START]
                response = reply(0,self.payload[0],status=status)
                if status != 200:
                    response.headers["Location"] = collect._URLS[1]
                response._content = False
                response._content_consumed = False
                response.raw = io.BytesIO(self.payload[0])
                reads = []

                def refuse_body(*args, **kwargs):
                    reads.append(True)
                    raise AssertionError("Unexpected body read")

                def headers(request, **kwargs):
                    response.request = request
                    if status == 200:
                        clock[0] = START + ca.ATTEMPT_LIMIT
                    return response

                response.iter_content = refuse_body
                # A session-local adapter, never a request to an external site.
                class OfflineAdapter(requests.adapters.BaseAdapter):
                    def send(self, request, **kwargs):
                        return headers(request, **kwargs)

                    def close(self):
                        pass

                original = requests.Session

                def fake():
                    session = original()
                    session.mount("https://", OfflineAdapter())
                    return session

                with patch("requests.Session", side_effect=fake), self.assertRaises((requests.RequestException, ValueError)):
                    collect.refresh(folder, START, clock=lambda: clock[0])
                self.assertEqual(reads, [])
                self.assertTrue(response.raw.closed)
                self.assertEqual(json.loads((folder / ca.NAME).read_bytes())["projection"]["period"], ca.FIRST)

    def test_expiry_after_durable_reservation_is_before_http(self):
        from provider_transport import CollectorTransport
        original = CollectorTransport._persist_usage
        clock = [START]

        def slow(transport, *args, **kwargs):
            original(transport,*args,**kwargs)
            clock[0] = START + ca.ATTEMPT_LIMIT

        with sandbox() as folder, patch.dict(os.environ, {"FX_COLLECTOR": "1"}), patch(
                "requests.Session") as sessions, patch.object(collect, "_published"), patch.object(
                CollectorTransport, "_persist_usage", slow):
            self.assertTrue(collect.reserve(folder, START))
            with self.assertRaises(ValueError):
                collect.refresh(folder, START, clock=lambda: clock[0])
            session = sessions.return_value.__enter__.return_value
            session.post.assert_not_called()
            session.get.assert_not_called()

    def test_http_success_with_a_broken_body_is_not_a_completed_observation(self):
        with sandbox() as folder, patch.dict(os.environ, {"FX_COLLECTOR": "1"}), patch(
                "requests.Session") as sessions, patch.object(collect, "_published"):
            self.assertTrue(collect.reserve(folder, START))
            session = sessions.return_value.__enter__.return_value
            raw = reply(0,self.payload[0])
            raw.iter_content = lambda _: iter([self.payload[0][:-1]])
            session.post.return_value = raw
            with self.assertRaises(requests.RequestException):
                collect.refresh(folder, START, clock=lambda: START)
            self.assertEqual(session.post.call_count,1)
            session.get.assert_not_called()
            row = json.loads((folder.parent / collect._STATUS).read_bytes())["providers"][collect.HOST]
            self.assertEqual(row["outcomes_this_run"], {"SUCCESS":6, "NETWORK_ERROR":1})
            self.assertEqual(row["requests_observed_utc_day"], 13)
            self.assertEqual(row["requests_uncertain_utc_day"], 0)

    def test_cli_errors_do_not_expose_provider_text_or_cancel_other_currencies(self):
        with patch.object(base, "reserve", return_value=["USD"]), patch.object(
                collect, "reserve", side_effect=ValueError("private-test-only")), patch(
                "sys.argv", ["collect_ppi.py", "reserve"]), redirect_stdout(io.StringIO()) as out, redirect_stderr(
                io.StringIO()) as err:
            base.main()
            self.assertEqual(out.getvalue(), "USD\n")
            self.assertNotIn("private-test-only",err.getvalue())
        with patch.object(base, "refresh") as other, patch.object(
                collect, "refresh", side_effect=ValueError("private-test-only")), patch(
                "sys.argv", ["collect_ppi.py", "refresh", "CAD", "GBP"]), redirect_stderr(io.StringIO()) as err:
            with self.assertRaises(SystemExit):
                base.main()
            self.assertNotIn("private-test-only",err.getvalue())
            other.assert_called_once()
