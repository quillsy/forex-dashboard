"""Offline EUR collector tests. Only the two public seed files are read from disk."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager, redirect_stderr, redirect_stdout
from datetime import datetime, timedelta, timezone
import hashlib
import io
import json
import os
from pathlib import Path
import shutil
import tempfile
import unittest
from unittest.mock import patch

import requests

import collect_eu_ppi as collect
import collect_ppi as base
import eu_ppi as eu
import eu_ppi_source as source
import ppi_transport as transfer
import test_eu_ppi_source as synthetic

EPS = timedelta(microseconds=1)
SECOND = timedelta(seconds=1)
# Test-only successor dates. No extrapolation of a production release.
PREVIOUS = eu.next_month(eu.FIRST)
PERIOD = eu.next_month(PREVIOUS)
PUBLISHED = datetime(2027, 2, 4, 10, tzinfo=timezone.utc)
DUE = datetime(2027, 3, 4, 10, tzinfo=timezone.utc)
SUMMER = datetime(2027, 4, 8, 9, tzinfo=timezone.utc)
START = PUBLISHED + eu.RELEASE_WAIT
END = START + eu.ATTEMPT_LIMIT
URLS = (source.news_url(PUBLISHED), source.api_url(PERIOD))


def feeds(period, published, due):
    """Retarget the synthetic source fixture. Use the actual parsers for both stages."""
    months = [eu.next_month(period, i) for i in range(-5, 2)]

    def month(key):
        return source._MONTHS[int(key[5:]) - 1]

    def date(at):
        return f"{at.day} {source._MONTHS[at.month-1]} {at.year}"

    article = synthetic._article().decode()
    article = article.replace("19032031", published.strftime("%d%m%Y"))
    article = article.replace("19 March 2031", date(published)).replace("17 April 2031", date(due))
    article = article.replace("February 2031 compared with January 2031", " compared with ".join(
        f"{month(m)} {m[:4]}" for m in (months[5], months[4])))
    for old, new in zip(synthetic.MONTHS, months):
        article = article.replace(month(old)[:3] + "-" + old[2:4], month(new)[:3] + "-" + new[2:4])
    api = synthetic._data(reversed_axes=True)
    api["dimension"]["time"] = synthetic._axis({m: m for m in months})
    api["updated"] = (published + SECOND).isoformat()
    for entry in api["extension"]["annotation"]:
        if "date" in entry:
            entry["date"] = api["updated"]
    return article.encode(), synthetic._bytes(api)


def status(folder, now=START, **changes):
    prior = dict(status="SUCCESS", last_attempt_at=(now - SECOND).isoformat(),
                 last_checked_at=now.isoformat(), requests_this_run=6,
                 requests_observed_utc_day=12, requests_uncertain_utc_day=0,
                 requests_reserved_utc_day=12, counted_day_utc=now.date().isoformat(),
                 outcomes_this_run={"SUCCESS": 6}, usage_complete=True, prior_usage_uncertain=False)
    base.save(folder.parent / transfer._STATUS,
              dict(last_run_timestamp=(now - 2*SECOND).isoformat(), providers={collect.HOST: dict(prior, **changes)}))


def read(path):
    return json.loads(path.read_bytes())


def provider(folder):
    from run_data_collection import _public_status
    state = read(folder.parent / transfer._STATUS)
    if _public_status(state) != state:
        raise AssertionError("Invalid status")
    return state["providers"][collect.HOST]


@contextmanager
def sandbox(*, public=False):
    with tempfile.TemporaryDirectory() as temp:
        folder = Path(temp) / "research_data"
        folder.mkdir()
        if public:
            for name in (eu.NAME, eu.JOURNAL):
                shutil.copyfile(Path(__file__).with_name("research_data") / name, folder / name)
        else:
            # Remain repeatable even after the first real update replaces the initial issue.
            reserved = eu.NEXT + eu.RELEASE_WAIT
            replies = feeds(PREVIOUS, eu.NEXT, PUBLISHED)
            receipts = [dict(source=name, at=reserved.isoformat(), sha256=hashlib.sha256(raw).hexdigest())
                        for name, raw in zip(eu.FEEDS, replies)]
            item = eu.projection(PREVIOUS, eu.NEXT, PUBLISHED, reserved.isoformat(), receipts,
                                 synthetic.EXPECTED["measures"], reserved)
            base.save(folder / eu.NAME, dict(projection=item, sha256=eu.digest(item)))
            base.save(folder / eu.JOURNAL, dict(dataset=eu.PRODUCT, period=PREVIOUS,
                                               published_at=eu.NEXT.isoformat(), started_at=reserved.isoformat()))
        status(folder)
        yield folder


def reply(index, body, code=200, **headers):
    response = requests.Response()
    response.url = URLS[index]
    response.status_code = code
    mime = ("text/html", "application/json-stat+json")[index]
    response.headers.update({"Content-Type": mime + "; charset=UTF-8", "Content-Length": str(len(body)), **headers})
    response._content = body
    response._content_consumed = True
    return response


@contextmanager
def automatic():
    """Run real stream validation and provider accounting, never an actual Git or HTTP operation."""
    with patch.dict(os.environ, {"FX_COLLECTOR": "1"}), patch.object(transfer.subprocess, "run") as git, \
            patch("requests.Session") as sessions:
        yield sessions.return_value.__enter__.return_value, git


class EuroCollector(unittest.TestCase):
    def setUp(self):
        self.payload = feeds(PERIOD, PUBLISHED, DUE)

    def test_public_seed_is_verified_and_never_edited_in_place(self):
        with sandbox(public=True) as folder:
            item = read(folder / eu.NAME)
            at = eu.checked_stamp(item["projection"]["checked_at"])
            view = eu.validate(item, at)
            self.assertEqual(item["sha256"], eu.digest(item["projection"]))
            if view["first"]:
                self.assertEqual(item["sha256"], eu.INITIAL_DIGEST)
            book = read(folder / eu.JOURNAL)
            if book is not None:
                # A published reservation may legitimately outlive a failed transfer.
                current = max(at, eu.checked_stamp(book["started_at"]))
                self.assertEqual(collect._previous(folder, current)[0], view)
                self.assertFalse(collect.reserve(folder, current))
                return
            self.assertTrue(view["first"])
            self.assertEqual(eu.read_view(folder / eu.NAME, eu.NEXT - EPS)["period"], eu.FIRST)
            with self.assertRaisesRegex(ValueError, "EU_PPI_OUTDATED"):
                eu.read_view(folder / eu.NAME, eu.NEXT)
            start = eu.NEXT + eu.RELEASE_WAIT
            status(folder, start)
            self.assertFalse(collect.reserve(folder, start - EPS))
            self.assertTrue(collect.reserve(folder, start))
            bodies = feeds(PREVIOUS, eu.NEXT, PUBLISHED)
            collect.refresh(folder, start, lambda i, tick: bodies[i], clock=lambda: start)
            self.assertEqual(eu.read_view(folder / eu.NAME, start)["period"], PREVIOUS)

    def test_two_receipts_month_and_dst_transition_are_bound_to_actual_release(self):
        with sandbox() as folder:
            for period, published, due in ((PERIOD, PUBLISHED, DUE), (eu.next_month(PERIOD), DUE, SUMMER)):
                start = published + eu.RELEASE_WAIT
                status(folder, start)
                self.assertFalse(collect.reserve(folder, published))
                self.assertFalse(collect.reserve(folder, start - EPS))
                self.assertTrue(collect.reserve(folder, start))
                self.assertFalse(collect.reserve(folder, start))
                replies = feeds(period, published, due)
                clock, calls = [start], []

                def obtain(index, tick):
                    calls.append(index)
                    clock[0] += SECOND
                    tick()
                    return replies[index]

                collect.refresh(folder, start, obtain, clock=lambda: clock[0])
                self.assertEqual(calls, [0, 1])
                view = eu.read_view(folder / eu.NAME, due - EPS)
                self.assertEqual((view["period"], view["received_at"], view["next_due_at"]),
                                 (period, start + 2*SECOND, due))
                item = read(folder / eu.NAME)["projection"]
                self.assertEqual(item["measures"], synthetic.EXPECTED["measures"])
                for i, receipt in enumerate(item["receipts"]):
                    self.assertEqual(receipt["at"], (start + (i+1)*SECOND).isoformat())
                    self.assertEqual(receipt["sha256"], hashlib.sha256(replies[i]).hexdigest())
                with self.assertRaisesRegex(ValueError, "EU_PPI_OUTDATED"):
                    eu.read_view(folder / eu.NAME, due)
                self.assertFalse(collect.reserve(folder, clock[0]))

    def test_published_reservation_precedes_both_gets_and_uses_the_same_provider_budget(self):
        with sandbox() as folder, automatic() as (session, git):
            status(folder, requests_this_run=78, outcomes_this_run={"SUCCESS": 78},
                   requests_observed_utc_day=78, requests_reserved_utc_day=78,
                   retry_after_at=START.isoformat())
            self.assertTrue(collect.reserve(folder, START))
            calls = []
            clock = [START]

            def obtain(url, **options):
                index = len(calls)
                self.assertEqual(git.call_count, 5)
                self.assertFalse(base._pending(folder, collect.MARKER).exists())
                self.assertEqual(provider(folder)["requests_uncertain_utc_day"], 1)
                self.assertTrue(options["stream"])
                self.assertFalse(options["allow_redirects"])
                self.assertNotIn("auth", options)
                self.assertNotIn("json", options)
                self.assertFalse(session.trust_env)
                calls.append(url)
                clock[0] += SECOND
                return reply(index, self.payload[index])

            session.get.side_effect = obtain
            collect.refresh(folder, START, clock=lambda: clock[0])
            self.assertEqual(calls, list(URLS))
            session.post.assert_not_called()
            self.assertEqual([x.args[0][1] for x in git.call_args_list], ["cat-file"] * 3 + ["diff", "diff"])
            self.assertIn("refs/remotes/origin/main", git.call_args_list[3].args[0])
            for name in ("research_data/" + eu.JOURNAL, "research_data/" + eu.NAME, transfer._STATUS):
                self.assertIn(name, git.call_args_list[3].args[0])
                self.assertIn(name, git.call_args_list[4].args[0])
            state = provider(folder)
            self.assertEqual(state["outcomes_this_run"], {"SUCCESS": 80})
            self.assertEqual((state["requests_this_run"], state["requests_observed_utc_day"],
                              state["requests_reserved_utc_day"], state["requests_uncertain_utc_day"]),
                             (80, 80, 80, 0))
            self.assertNotIn("retry_after_at", state)
            self.assertEqual(eu.read_view(folder / eu.NAME, clock[0])["received_at"], START + 2*SECOND)
            with self.assertRaises(ValueError):
                collect.refresh(folder, clock[0], clock=lambda: clock[0])
            self.assertEqual(len(calls), 2)

    def test_unpublished_reservation_or_other_checkout_cannot_start(self):
        for case in ("untracked", "remote", "local", "new checkout", "status replaced", "too late"):
            with self.subTest(case=case), sandbox() as folder, automatic() as (session, git):
                self.assertTrue(collect.reserve(folder, START))
                clock = [START]
                pending = base._pending(folder, collect.MARKER)
                if case == "new checkout":
                    pending.unlink()
                elif case == "status replaced":
                    git.side_effect = lambda *a, **k: status(folder)
                elif case == "too late":
                    git.side_effect = lambda *a, **k: clock.__setitem__(0, END)
                else:
                    index = {"untracked": 0, "remote": 3, "local": 4}[case]
                    git.side_effect = [None] * index + [OSError()]
                with self.assertRaises((ValueError, OSError)):
                    collect.refresh(folder, START, clock=lambda: clock[0])
                self.assertEqual(pending.exists(), case != "new checkout")
                session.get.assert_not_called()
                self.assertFalse(collect.reserve(folder, clock[0]))

    def test_pause_unknown_budget_stale_or_damaged_provider_do_not_claim(self):
        for fields in ({"retry_after_at": (START + EPS).isoformat()},
                       {"last_checked_at": (START + EPS).isoformat()}, {"last_checked_at": ""},
                       {"remaining": 1, "limit": 4}, {"budget_evidence": "headers"},
                       {"usage_complete": False}, {"prior_usage_uncertain": True},
                       {"requests_observed_utc_day": 11, "requests_uncertain_utc_day": 1},
                       {"requests_this_run": 79, "outcomes_this_run": {"SUCCESS": 79},
                        "requests_observed_utc_day": 79, "requests_reserved_utc_day": 79},
                       {"requests_this_run": 7}, {"status": "PROVIDER_COOLDOWN"},
                       {"outcomes_this_run": {"SUCCESS": 5, "HTTP_429": 1}},
                       {"data_status": "OFFICIAL_OUTAGE_PAGE", "data_status_at": START.isoformat()}):
            with self.subTest(fields=tuple(fields)), sandbox() as folder:
                prior = (folder / eu.JOURNAL).read_bytes()
                status(folder, **fields)
                with self.assertRaises(ValueError):
                    collect.reserve(folder, START)
                self.assertFalse(base._pending(folder, collect.MARKER).exists())
                self.assertTrue((folder / eu.JOURNAL).read_bytes() == prior)
        with sandbox() as folder:
            status(folder, START - eu.ATTEMPT_LIMIT)
            with self.assertRaises(ValueError):
                collect.reserve(folder, START)

    def test_remote_retry_after_at_either_stage_is_persisted_without_replay(self):
        for which, code in ((0, 429), (1, 429), (1, 503)):
            with self.subTest(which=which, code=code), sandbox() as folder, automatic() as (session, _):
                initial = (folder / eu.NAME).read_bytes()
                self.assertTrue(collect.reserve(folder, START))
                responses = [reply(i, body) for i, body in enumerate(self.payload)]
                responses[which] = reply(which, b"not displayed", code, **{"Retry-After": "7200"})
                session.get.side_effect = responses
                with self.assertRaises((requests.RequestException, ValueError)):
                    collect.refresh(folder, START, clock=lambda: START)
                state = provider(folder)
                self.assertEqual(eu.stamp(state["retry_after_at"]), START + timedelta(hours=2))
                self.assertEqual(state["outcomes_this_run"], {"SUCCESS": 6 + which, "HTTP_" + str(code): 1})
                self.assertEqual(state["requests_observed_utc_day"], 13 + which)
                self.assertEqual(state["requests_uncertain_utc_day"], 0)
                with self.assertRaises(ValueError):
                    collect.refresh(folder, START, clock=lambda: START)
                self.assertFalse(collect.reserve(folder, START + timedelta(hours=3)))
                self.assertEqual(session.get.call_count, which + 1)
                self.assertTrue((folder / eu.NAME).read_bytes() == initial)

    def test_failed_release_or_second_response_cannot_publish_or_infer_next_month(self):
        altered = json.loads(self.payload[1])
        altered["value"]["0"] += 1
        for stage, failed, error in ((0, b"not a bulletin", "EU_PPI_NEWS"),
                                     (0, feeds(PERIOD, PUBLISHED, SUMMER)[0], "EU_PPI_INVALID"),
                                     (1, b"not a dataset", "EU_PPI_API"),
                                     (1, synthetic._bytes(altered), "EU_PPI_MISMATCH")):
            with self.subTest(error=error), sandbox() as folder:
                self.assertTrue(collect.reserve(folder, START))
                original = (folder / eu.NAME).read_bytes()
                calls = []

                def obtain(index, tick):
                    calls.append(index)
                    return failed if index == stage else self.payload[index]

                with self.assertRaisesRegex(ValueError, error):
                    collect.refresh(folder, START, obtain, clock=lambda: START)
                with self.assertRaises((ValueError, OSError)):
                    collect.refresh(folder, START, obtain, clock=lambda: START)
                self.assertEqual(calls, list(range(stage+1)))
                self.assertTrue((folder / eu.NAME).read_bytes() == original)
                with self.assertRaisesRegex(ValueError, "EU_PPI_OUTDATED"):
                    eu.read_view(folder / eu.NAME, START)
                status(folder, DUE + eu.RELEASE_WAIT)
                self.assertFalse(collect.reserve(folder, DUE + eu.RELEASE_WAIT))

    def test_concurrent_monthly_consumers_do_not_touch_the_daily_curve(self):
        day = START.date().isoformat()
        with sandbox() as folder, ThreadPoolExecutor(max_workers=4) as threads:
            base.record_reservation(folder, "EUR", day, START)
            daily = base._pending(folder, "EUR")
            proof = daily.read_bytes()
            self.assertEqual(sum(threads.map(lambda _: collect.reserve(folder, START), range(4))), 1)
            self.assertEqual(collect.MARKER, "EURPPI")
            self.assertTrue(daily.read_bytes() == proof)
            calls = []

            def obtain(i, tick):
                calls.append(i)
                return self.payload[i]

            def use(_):
                try:
                    collect.refresh(folder, START, obtain, clock=lambda: START)
                    return 1
                except (OSError, ValueError):
                    return 0

            self.assertEqual(sum(threads.map(use, range(4))), 1)
            self.assertEqual(calls, [0, 1])
            self.assertTrue(daily.read_bytes() == proof)
            base.claim_once(folder, "EUR", day, START)
            self.assertTrue((folder / f".attempt-EUR-{day}.used").is_file())
            self.assertTrue((folder / f".attempt-EURPPI-{PERIOD}.used").is_file())
            # Recreating a ready marker must not replay even an unsuccessful claim.
            base.record_reservation(folder, collect.MARKER, PERIOD, START)
            with self.assertRaises(ValueError):
                base.claim_once(folder, collect.MARKER, PERIOD, START)

    def test_bad_clock_file_change_and_late_start_never_publish(self):
        for index in (0, 1):
            for bad in (None, False, "", START.replace(tzinfo=None), START-EPS, END, eu.JOURNAL, eu.NAME):
                with self.subTest(stage=index, bad=bad), sandbox() as folder:
                    self.assertTrue(collect.reserve(folder, START))
                    calls, clock = [], [START]

                    def obtain(i, tick):
                        calls.append(i)
                        if i == index:
                            if bad in (eu.JOURNAL, eu.NAME):
                                base.save(folder / bad, read(folder / bad))
                            else:
                                clock[0] = bad
                        return self.payload[i]

                    with self.assertRaises(ValueError):
                        collect.refresh(folder, START, obtain, clock=lambda: clock[0])
                    self.assertEqual(calls, list(range(index+1)))
                    self.assertEqual(read(folder / eu.NAME)["projection"]["period"], PREVIOUS)
        with sandbox() as folder, automatic() as (session, _):
            self.assertTrue(collect.reserve(folder, START))
            for bad in (START-EPS, END, None, False, ""):
                with self.assertRaises(ValueError):
                    collect.refresh(folder, bad, clock=lambda: START)
            session.get.assert_not_called()

    def test_expiry_during_transfer_counts_only_complete_bodies_and_never_resumes(self):
        for stage in (0, 1):
            for problem in ("late", "truncated", "timeout"):
                with self.subTest(stage=stage, problem=problem), sandbox() as folder, automatic() as (session, _):
                    self.assertTrue(collect.reserve(folder, START))
                    clock, consumed = [START], []
                    responses = [reply(i, body) for i, body in enumerate(self.payload)]

                    def chunks(_):
                        yield self.payload[stage][:1]
                        if problem == "timeout":
                            raise requests.ReadTimeout("internal-only")
                        if problem == "late":
                            clock[0] = END
                            yield self.payload[stage][1:]
                            consumed.append("reached after expiry")

                    responses[stage].iter_content = chunks
                    session.get.side_effect = responses
                    with self.assertRaises(requests.RequestException):
                        collect.refresh(folder, START, clock=lambda: clock[0])
                    self.assertFalse(consumed)
                    row = provider(folder)
                    label = "TIMEOUT" if problem == "timeout" else "NETWORK_ERROR"
                    self.assertEqual(row["outcomes_this_run"], {"SUCCESS": 6+stage, label: 1})
                    self.assertEqual(row["requests_observed_utc_day"], 13+stage)
                    self.assertEqual(row["requests_uncertain_utc_day"], 0)
                    self.assertNotIn("internal-only", json.dumps(row))
                    self.assertEqual(read(folder / eu.NAME)["projection"]["period"], PREVIOUS)
                    with self.assertRaises((ValueError, OSError)):
                        collect.refresh(folder, clock[0], clock=lambda: clock[0])
                    self.assertEqual(session.get.call_count, stage+1)

    def test_persistent_debit_is_rechecked_before_network_and_before_atomic_replace(self):
        from provider_transport import CollectorTransport
        original = CollectorTransport._persist_usage
        for stage in (0, 1):
            with self.subTest(stage=stage), sandbox() as folder, automatic() as (session, _):
                self.assertTrue(collect.reserve(folder, START))
                clock = [START]
                session.get.side_effect = [reply(i, raw) for i, raw in enumerate(self.payload)]

                def slow(transport, host, **kwargs):
                    original(transport, host, **kwargs)
                    if kwargs.get("reserved") and session.get.call_count == stage:
                        clock[0] = END

                with patch.object(CollectorTransport, "_persist_usage", slow), self.assertRaises(ValueError):
                    collect.refresh(folder, START, clock=lambda: clock[0])
                self.assertEqual(session.get.call_count, stage)
                self.assertEqual(provider(folder)["requests_uncertain_utc_day"], 1)
                self.assertEqual(read(folder / eu.NAME)["projection"]["period"], PREVIOUS)
        for close in (END-EPS, END):
            with sandbox() as folder:
                self.assertTrue(collect.reserve(folder, START))
                clock = [START]
                with patch("publication_guard.validate_outputs", side_effect=lambda _: clock.__setitem__(0, close)):
                    if close == END:
                        with self.assertRaises(ValueError):
                            collect.refresh(folder, START, lambda i, _: self.payload[i], clock=lambda: clock[0])
                    else:
                        collect.refresh(folder, START, lambda i, _: self.payload[i], clock=lambda: clock[0])
                self.assertEqual(read(folder / eu.NAME)["projection"]["period"], PREVIOUS if close == END else PERIOD)
                self.assertFalse(list(folder.glob(".ppi-*.json")))

    def test_provider_replacement_even_with_equal_contents_halts_both_stages(self):
        for stage in (0, 1):
            for missing in (True, False):
                with self.subTest(stage=stage, missing=missing), sandbox() as folder, automatic() as (session, _):
                    self.assertTrue(collect.reserve(folder, START))
                    path = folder.parent / transfer._STATUS
                    responses = [reply(i, raw) for i, raw in enumerate(self.payload)]
                    changed = []

                    def chunks(_):
                        state = read(path)
                        if missing:
                            path.unlink()
                        else:
                            base.save(path, state)
                        changed.append(None if missing else path.read_bytes())
                        yield self.payload[stage]

                    responses[stage].iter_content = chunks
                    session.get.side_effect = responses
                    with self.assertRaises((ValueError, KeyError)):
                        collect.refresh(folder, START, clock=lambda: START)
                    self.assertEqual(session.get.call_count, stage+1)
                    self.assertTrue(changed == [path.read_bytes() if path.exists() else None])
                    self.assertEqual(read(folder / eu.NAME)["projection"]["period"], PREVIOUS)

    def test_missing_corrupt_or_contradictory_history_never_grants_new_requests(self):
        for name in (eu.NAME, eu.JOURNAL):
            for bad in (None, b"", b"null", b'{"period":1,"period":2}', b"{}"):
                with self.subTest(name=name, bad=bad), sandbox() as folder:
                    if bad is None:
                        (folder / name).unlink()
                    else:
                        (folder / name).write_bytes(bad)
                    with self.assertRaises((ValueError, KeyError)):
                        collect.reserve(folder, START)
                    self.assertFalse(base._pending(folder, collect.MARKER).exists())
        with sandbox() as folder:
            entry = read(folder / eu.JOURNAL)
            entry["started_at"] = (eu.checked_stamp(entry["started_at"]) + EPS).isoformat()
            base.save(folder / eu.JOURNAL, entry)
            with self.assertRaises(ValueError):
                collect.reserve(folder, START)

    def test_streams_refuse_redirect_wrong_origin_mime_and_ambiguous_length(self):
        urls, media, sizes = URLS, collect._MEDIA, collect._LIMITS
        for i, body in enumerate(self.payload):
            options = ({"Content-Type": "application/json" if i == 0 else "text/html"},
                       {"Content-Encoding": "gzip"}, {"Content-Range": "bytes 0-5/6"},
                       {"Content-Length": "1"}, {"Transfer-Encoding": "chunked"},
                       {"Content-Length": str(sizes[i]+1)}, {"Location": urls[1-i]},
                       {"Retry-After": "60"}, {"code": 302}, {"code": 206})
            for bad in options:
                with self.subTest(index=i, field=tuple(bad)), self.assertRaises(ValueError):
                    transfer.body(reply(i, body, **bad), i, lambda: START, urls, media, sizes)
            wrong = reply(i, body)
            wrong.url = urls[1-i]
            with self.assertRaises(ValueError):
                transfer.body(wrong, i, lambda: START, urls, media, sizes)

    def test_cli_sanitizes_second_stage_failure_and_continues_the_other_markets(self):
        with patch.object(base, "reserve", return_value=["USD"]), patch(
                "collect_ca_ippi.reserve", return_value=True), patch.object(
                collect, "reserve", return_value=True), patch(
                "sys.argv", ["collect_ppi.py", "reserve"]), redirect_stdout(io.StringIO()) as out:
            base.main()
            self.assertEqual(out.getvalue(), "USD CAD EUR\n")
        with patch.object(collect, "refresh", side_effect=ValueError("internal-test-only")), patch.object(
                base, "refresh") as other, patch("sys.argv", ["collect_ppi.py", "refresh", "EUR", "GBP"]), \
                redirect_stderr(io.StringIO()) as err, redirect_stdout(io.StringIO()) as out:
            with self.assertRaises(SystemExit) as exc:
                base.main()
            self.assertEqual(exc.exception.code, 1)
            other.assert_called_once()
            self.assertEqual(other.call_args.args[1], "GBP")
            self.assertEqual(out.getvalue(), "")
            self.assertIn("EUR", err.getvalue())
            self.assertNotIn("internal-test-only", err.getvalue())


if __name__ == "__main__":
    unittest.main()
