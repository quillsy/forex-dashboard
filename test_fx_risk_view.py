"""Offline contract of the desktop FX view, including the host display hook."""
from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime, timedelta, timezone
from hashlib import sha256
import html
import json
from pathlib import Path
import sys
import tempfile
from threading import current_thread, Event
from types import SimpleNamespace
import re
import unittest
from unittest.mock import Mock, MagicMock, patch

import requests

import ecb_daily
from ecb_reference import _reference_day
from fx_risk import context, ecb_input, panel, source

UTC = timezone.utc
DEC = datetime(2026, 12, 31, 16, 5, tzinfo=UTC)
FIRST = date(2026, 12, 31)
JAN = datetime(2027, 1, 4, 15, 0, tzinfo=UTC)
NEXT = date(2027, 1, 4)
ONE = (1., .825, 1.65, 1.8, 1.2, 1.5, .99, 150.)
NOTE = {"period": FIRST.isoformat(), "retrieved_at": DEC.isoformat(), "rates": {
    c: str(v) for c, v in zip(ecb_input.CCY[1:], ONE[1:], strict=True)}}


def report(when, **changes):
    return {"period": _reference_day(when), "retrieved_at": when.isoformat(),
            "rates": {**NOTE["rates"], **changes}}


def page():
    ui = MagicMock()
    ui.fragment.side_effect = lambda function: function
    ui.toggle.return_value = True
    ui.columns.return_value = [Mock() for _ in range(4)]
    return ui


class FreshnessTests(unittest.TestCase):
    def setUp(self):
        self.cache = source.Store()
        self.now = DEC
        self.get = Mock(return_value=b"fixture")
        self.builder = Mock(return_value="<article>ready</article>")
        self.mock = patch.object(ecb_input, "parse_ecb", return_value=((FIRST,), (ONE,)))
        self.parse = self.mock.start()
        self.addCleanup(self.mock.stop)

    def state(self, note=None):
        return self.cache.read(note, clock=lambda:self.now, fetch=self.get, build=self.builder)

    def test_calendar_matches_existing_dashboard(self):
        start = datetime(2023, 1, 1, tzinfo=UTC)
        for k in range(3653):
            for h in (13, 14, 15, 16):
                now = start + timedelta(days=k, hours=h)
                self.assertEqual(source.expected_day(now).isoformat(), _reference_day(now))
        with self.assertRaises(ValueError):
            source.expected_day(datetime(2027, 1, 1))

    def test_new_year_and_berlin_cutoff(self):
        self.assertEqual(source.expected_day(JAN - timedelta(microseconds=1)), FIRST)
        self.assertEqual(source.expected_day(JAN), NEXT)
        summer = datetime(2027, 7, 2, 14, 0, tzinfo=UTC)
        self.assertEqual(source.expected_day(summer), date(2027, 7, 2))
        self.assertEqual(source.expected_day(summer - timedelta(seconds=1)), date(2027, 7, 1))
        self.assertEqual(source.expected_day(datetime(2027, 3, 29, 21, tzinfo=UTC)), date(2027, 3, 25))

    def test_crosscheck_is_independent_and_late_conflict_blocks(self):
        initial = self.state()
        self.assertEqual(initial.status, "archive")
        self.assertEqual(self.state(NOTE).status, "compared")
        self.assertEqual(self.state(dict(NOTE, period="2026-12-30")).status, "archive")
        for code in ecb_input.CCY[1:]:
            self.now += timedelta(minutes=1)
            bad = report(self.now, **{code: "2.1234"})
            self.assertIsNone(self.state(bad).current)
            self.assertEqual(self.state(bad).status, "mismatch")
            self.assertIsNone(self.state().current)
            self.assertIsNone(self.state(dict(NOTE,period="2026-12-30")).current)
            self.assertIsNone(self.state(NOTE).current)
            self.assertIsNone(self.state().current)
        self.now += timedelta(minutes=1)
        self.assertEqual(self.state(report(self.now)).current, initial.current)
        self.assertIsNone(self.state(bad).current)
        self.assertEqual(self.state().current, initial.current)
        self.get.assert_called_once()
        self.builder.assert_called_once()

    def test_disputed_first_archive_requires_positive_confirmation(self):
        self.now += timedelta(minutes=5)
        conflict = report(self.now, USD="1.0")
        self.assertEqual(self.state(conflict).status,"mismatch")
        self.builder.assert_not_called()
        self.now += timedelta(minutes=31)
        self.assertIsNone(self.state(NOTE).current)
        self.assertIsNone(self.state(None).current)
        self.get.assert_called_once()
        self.assertEqual(self.state(report(self.now)).status,"compared")
        self.assertEqual(self.get.call_count,2)
        self.builder.assert_called_once()

    def test_equal_stamp_conflict_needs_newer_report_in_both_arrival_orders(self):
        conflict = report(DEC, USD="1.0")
        for first, second in ((NOTE, conflict), (conflict, NOTE)):
            self.cache = source.Store()
            self.now = DEC
            self.state(first)
            self.now += timedelta(minutes=31)
            for candidate in (second, NOTE, conflict, None):
                self.assertIsNone(self.state(candidate).current)
            self.assertEqual(self.state(report(self.now, USD="1.2000")).status, "compared")

    def test_conflict_cannot_be_cleared_by_an_invalid_timestamp(self):
        self.assertIsNone(self.state(report(DEC, GBP="0.5")).current)
        self.now += timedelta(hours=1)
        for stamp in (None, "bad", DEC.replace(tzinfo=None).isoformat(),
                      DEC.astimezone(timezone(timedelta(hours=1))).isoformat(),
                      (DEC-timedelta(days=1)).isoformat(), (self.now+timedelta(seconds=1)).isoformat()):
            self.assertIsNone(self.state(dict(NOTE, retrieved_at=stamp)).current)
            self.assertIsNone(self.state().current)
        self.get.assert_called_once()

    def test_dispute_follows_date_into_archive_until_corrected(self):
        for cached in (True, False):
            self.cache = source.Store()
            self.now = DEC
            if cached:
                self.assertIsNotNone(self.state().current)
            self.assertIsNone(self.state(report(DEC, GBP="0.5")).current)
            self.now = JAN
            self.parse.return_value = ((FIRST, NEXT), (ONE, ONE))
            blocked = self.state(report(JAN))
            self.assertEqual((blocked.status, blocked.conflict_day), ("history_mismatch", FIRST))
            self.assertIsNone(blocked.current)
            self.assertIsNone(blocked.previous)
            self.assertEqual(self.state().conflict_day, FIRST)
            self.now += timedelta(minutes=30)
            self.parse.return_value = ((NEXT,), (ONE,))
            self.assertEqual(self.state().status, "history_mismatch")
            self.now += timedelta(hours=2)
            corrected = (1., .5, *ONE[2:])
            self.parse.return_value = ((FIRST, NEXT), (corrected, ONE))
            self.assertEqual(self.state(report(JAN)).current.day, NEXT)
            self.parse.return_value = ((FIRST,), (ONE,))

    def test_equal_stamp_ambiguity_cannot_be_erased_by_day_change(self):
        self.state(NOTE)
        self.assertIsNone(self.state(report(DEC, GBP="0.5")).current)
        self.now = JAN
        self.parse.return_value = ((FIRST, NEXT), (ONE, ONE))
        blocked = self.state(report(JAN))
        self.assertIsNone(blocked.current)
        self.assertEqual((blocked.status, blocked.conflict_day), ("history_mismatch", FIRST))

    def test_shared_cache_and_next_day(self):
        with ThreadPoolExecutor(max_workers=8) as pool:
            states = list(pool.map(self.state, [NOTE]*32))
        self.assertEqual(len(set(states)), 1)
        self.assertEqual(states[0].current.day, FIRST)
        self.assertEqual(states[0].current.digest, sha256(b"fixture").hexdigest())
        self.now = JAN-timedelta(seconds=1)
        self.assertEqual(self.state().current.day,FIRST)
        self.get.assert_called_once()
        self.now = JAN
        self.parse.return_value = ((NEXT,), (ONE,))
        self.assertEqual(self.state().current.day, NEXT)
        self.assertEqual(self.get.call_count,2)
        self.assertEqual(self.builder.call_count,2)
        self.now = DEC
        self.assertEqual(self.state().status, "clock")
        self.assertIsNone(self.state().current)

    def test_new_date_hides_previous_result_and_limits_attempts(self):
        self.assertIsNotNone(self.state().current)
        self.now = JAN
        fail = self.state()
        self.assertIsNone(fail.current)
        self.assertEqual((fail.previous,fail.status), (FIRST, "delayed"))
        self.now += timedelta(minutes=29,seconds=59)
        self.assertIsNone(self.state().current)
        self.assertEqual(self.get.call_count,2)
        self.now += timedelta(seconds=1)
        self.assertIsNone(self.state().current)
        self.assertEqual(self.get.call_count,3)
        self.now += timedelta(minutes=119)
        self.assertIsNone(self.state().current)
        self.assertEqual(self.get.call_count,3)
        self.now += timedelta(minutes=1)
        self.assertIsNone(self.state().current)
        self.now += timedelta(hours=5)
        self.assertIsNone(self.state().current)
        self.assertEqual(self.get.call_count,4)
        self.builder.assert_called_once()

    def test_transport_timeout_then_later_success(self):
        self.get.side_effect = [TimeoutError("fixture"), b"verified"]
        self.assertEqual(self.state().status,"missing")
        self.assertIsNone(self.state().current)
        self.get.assert_called_once()
        self.now += timedelta(minutes=30)
        self.assertEqual(self.state(NOTE).current.day,FIRST)
        self.assertEqual(self.get.call_count,2)

    def test_retry_after_spans_holidays(self):
        delay = source.Delayed("Tue, 05 Jan 2027 10:00:00 GMT")
        self.get.side_effect = delay
        self.assertEqual(self.state().retry_at,delay.until)
        self.now = JAN
        self.assertEqual(self.state().status,"paused")
        self.get.assert_called_once()

    def test_no_partial_frames(self):
        self.parse.side_effect = ValueError
        self.assertEqual(self.state().status, "invalid")
        self.builder.assert_not_called()
        self.parse.side_effect = None
        self.now += timedelta(hours=1)
        self.assertIsNone(self.state(dict(NOTE, rates={})).current)
        self.builder.assert_not_called()
        self.now += timedelta(hours=2)
        self.builder.side_effect = RuntimeError
        result = self.state(NOTE)
        self.assertEqual(result.status, "calculation")
        self.assertIsNone(result.current)

    def test_rollover_during_fetch_or_computation(self):
        self.now = JAN-timedelta(seconds=2)
        def crosses_boundary():
            self.now = JAN
            return b"fixture"
        self.get.side_effect = crosses_boundary
        blocked = self.state()
        self.assertIsNone(blocked.current)
        self.assertEqual((blocked.status, blocked.due), ("clock", NEXT))
        self.builder.assert_not_called()
        self.get.side_effect = None
        self.now = JAN-timedelta(seconds=2)
        self.builder.side_effect = lambda *args: (crosses_boundary(), "page")[1]
        blocked = self.state()
        self.assertIsNone(blocked.current)
        self.assertEqual((blocked.status, blocked.due), ("clock", NEXT))
        self.builder.assert_called_once()
        self.builder.side_effect = None
        self.parse.return_value = ((NEXT,), (ONE,))
        self.assertEqual(self.state().current.day,NEXT)


class DownloadTests(unittest.TestCase):
    def setUp(self):
        client = patch.object(requests,'Session')
        self.http = client.start().return_value.__enter__.return_value
        self.addCleanup(client.stop)
        self.response = self.http.get.return_value.__enter__.return_value
        self.response.status_code = 200
        self.response.url = source.ARCHIVE
        self.response.headers = {}
        self.buffer = b"PK\x03\x04" + bytes(31)
        self.response.iter_content.return_value = [self.buffer]

    def test_exact_target_single_call_no_credentials(self):
        self.assertEqual(source.download(),self.buffer)
        self.http.get.assert_called_once_with("https://www.ecb.europa.eu/stats/eurofxref/eurofxref-hist.zip",
                                               stream=True,allow_redirects=False,timeout=(5,12))
        self.assertIs(self.http.trust_env,False)
        self.http.headers.clear.assert_called_once()
        self.assertEqual(set(self.http.headers.update.call_args.args[0]),{"Accept","Accept-Encoding","User-Agent"})

    def test_reject_incomplete_or_misaddressed_download(self):
        for status in (301,302,307,403,429,500,503):
            self.response.status_code = status
            with self.assertRaises((ValueError,source.Delayed)):
                source.download()
        self.response.status_code = 200
        for headers in ({"Content-Encoding":"gzip"},{"Content-Length":"4000000"},{"Content-Length":"24"}):
            self.response.headers = headers
            with self.assertRaises(ValueError):
                source.download()
        self.response.headers = {}
        self.response.url = "https://example.invalid/"
        with self.assertRaises(ValueError):
            source.download()
        self.response.url = source.ARCHIVE
        for chunk in (b"unavailable",self.buffer+bytes(ecb_input.MAX_ARCHIVE_BYTES)):
            self.response.iter_content.return_value = [chunk]
            with self.assertRaises(ValueError):
                source.download()


class DisplayTests(unittest.TestCase):
    def test_disabled_avoids_fetch(self):
        ui = page()
        ui.toggle.return_value = False
        with patch.object(context,"current",side_effect=AssertionError) as get:
            panel.show_panel(ui,NOTE)
        get.assert_not_called()
        ui.iframe.assert_not_called()
        ui.warning.assert_not_called()

    def test_host_render_preserves_existing_rates(self):
        ui = page()
        old = {**NOTE,"retrieved_at":DEC.isoformat()}
        with patch.object(ecb_daily,"read_current",return_value=old), patch.object(panel,"show_panel") as show:
            ecb_daily.render_daily(ui)
        show.assert_called_once_with(ui,old,None)
        self.assertEqual(sum(m.metric.call_count for m in ui.columns.return_value),7)
        ui.warning.assert_not_called()

    def test_host_handles_module_failure(self):
        ui=page()
        with patch.object(ecb_daily,"read_current",return_value=None), \
                patch.object(panel,"show_panel",side_effect=RuntimeError("test-only-error")):
            ecb_daily.render_daily(ui)
        ui.info.assert_called_once()
        ui.warning.assert_called_once()
        self.assertNotIn("test-only-error",str(ui.warning.call_args))
        ui.iframe.assert_not_called()

    def test_scope_and_integrity(self):
        frame=panel._container(panel.document({"numbers":[1,2.1]}))
        self.assertIn('sandbox="allow-scripts"',frame)
        self.assertIn('referrerpolicy="no-referrer"',frame)
        text=html.unescape(re.search(r'srcdoc="([^"]+)"',frame)[1])
        self.assertIn("connect-src 'none'",text)
        self.assertNotIn("allow-same-origin",frame)
        self.assertNotIn("https:",text)
        self.assertNotIn("http:",text)
        with patch.dict(panel.ASSETS,{"model.js":"0"*64}),self.assertRaises(ValueError):
            panel.document({})
        for payload in ("</script>", "https://example.invalid", float('nan'),float('inf')):
            with self.assertRaises(ValueError):
                panel.document({"test":payload})

    def test_failure_does_not_render_old_output(self):
        for reason in (*panel._CAUSE,"unknown"):
            ui=page()
            with patch.object(context,"current",return_value=source.View(NEXT,None,reason,previous=FIRST)):
                panel.show_panel(ui,None)
            ui.iframe.assert_not_called()
            output = ui.info if reason in ("bulletin","checking","revision") else ui.warning
            output.assert_called_once()
            self.assertIn("04.01.2027",str(output.call_args))

    def test_display_updates_success(self):
        ui=page()
        live=source.Snapshot(FIRST,DEC,"0"*64,"verified")
        with patch.object(context,"current",return_value=source.View(FIRST,live,"compared")):
            panel.show_panel(ui,NOTE)
        ui.iframe.assert_called_once_with("verified",width="stretch",height="content")
        self.assertIn("7 von 7",str(ui.caption.call_args))


def signed_note(**updates):
    raw = dict(NOTE, source=ecb_daily.PUBLICATION, source_sha256="b"*64)
    raw.update(updates)
    return dict(raw, checksum=ecb_daily._checksum(raw))


class ContextTests(unittest.TestCase):
    def setUp(self):
        self.shared = ("shared", "1"*40)
        self.bundled = ("bundled", "2"*64)
        self.note = signed_note()
        self.pinned = Mock(return_value=json.dumps(self.note).encode())
        self.snap = source.Snapshot(FIRST, DEC, "0"*64, "ready")
        self.reply = source.View(FIRST, self.snap, "compared")
        self.service = patch.object(source.SERVICE, "read", return_value=self.reply)
        self.acquire = self.service.start()
        self.addCleanup(self.service.stop)

    def visit(self, *, clock=lambda:DEC, version=None):
        return context.current(self.note, self.pinned, version or self.shared, clock=clock)

    def test_only_host_snapshot_directories(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            data = SimpleNamespace(runtime_directory=lambda:root, selected_live_directory=Mock())
            with patch.dict(sys.modules, {"live_data":data}):
                for kind, token in [self.shared, self.bundled]:
                    folder = root/(kind+"-snapshots")/token
                    folder.mkdir(parents=True)
                    data.selected_live_directory.return_value = folder
                    self.assertEqual(context.selected(), (kind,token))
                for folder in (root/"shared-snapshots"/("1"*64), root/"bundled-snapshots"/("2"*40),
                               root/"unavailable-snapshot", root/("a"*40)):
                    folder.mkdir(exist_ok=True)
                    data.selected_live_directory.return_value = folder
                    self.assertIsNone(context.selected())

    def test_missing_bulletin_or_snapshot_never_opens_archive(self):
        self.assertEqual(context.current(None,self.pinned,self.shared,clock=lambda:DEC).status,"bulletin")
        for version in (None, self.bundled, ("shared","4"*40)):
            with patch.object(context, "selected",return_value=version):
                self.assertEqual(self.visit().status, "revision")
        self.acquire.assert_not_called()
        self.pinned.assert_not_called()

    def test_pin_must_match_local_even_with_seven_positive_rates(self):
        changed = signed_note(rates={**self.note["rates"],"USD":"1.5555"})
        with patch.object(context, "selected",return_value=self.shared):
            for bad in (None,b'{}',json.dumps(changed).encode(),json.dumps(dict(self.note,checksum="f"*64)).encode()):
                self.pinned.return_value=bad
                self.assertEqual(self.visit().status, "revision")
        self.acquire.assert_not_called()

    def test_virtual_bundle_rechecked_without_remote_fallback(self):
        with patch.object(context,"selected",return_value=self.bundled), \
                patch.object(ecb_daily,"read_current",side_effect=[self.note,self.note,self.note,None]):
            self.assertEqual(self.visit(version=self.bundled).current,self.snap)
            self.assertIsNone(self.visit(version=self.bundled).current)
        self.pinned.assert_not_called()

    def test_expired_or_replaced_after_prepare(self):
        with patch.object(context, "selected",return_value=self.shared):
            self.assertEqual(self.visit(),self.reply)
            self.assertEqual(self.pinned.call_count,2)
            self.pinned.side_effect=[json.dumps(self.note).encode(),None]
            self.assertIsNone(self.visit().current)
            self.pinned.side_effect=None
            self.assertEqual(self.visit(clock=Mock(side_effect=[DEC,JAN])).status,"clock")
            self.acquire.return_value=source.View(FIRST,self.snap,"archive")
            self.assertIsNone(self.visit().current)
        with patch.object(context,"selected",side_effect=[self.shared,self.shared,self.bundled]):
            self.assertIsNone(self.visit().current)

    def test_panel_rechecks_pinned_report_including_same_day_cache(self):
        self.acquire.return_value=source.View(FIRST,None,"mismatch")
        with patch.object(context, "selected",return_value=self.shared):
            self.assertEqual(self.visit().status,"mismatch")
            self.assertIsNone(self.visit().current)
        self.assertEqual(self.pinned.call_count,2)


class ServiceTests(unittest.TestCase):
    def setUp(self):
        self.builder=Mock(return_value="frame")
        self.parser=patch.object(ecb_input, "parse_ecb",return_value=((FIRST,), (ONE,)))
        self.parse=self.parser.start()
        self.addCleanup(self.parser.stop)

    def test_background_read_is_bounded_and_shared(self):
        entered,finish=Event(),Event()
        threads=[]
        def fetch():
            threads.append(current_thread())
            entered.set()
            finish.wait(3)
            return b"buffer"
        hub=source.ArchiveService(clock=lambda:DEC,fetch=fetch,build=self.builder)
        self.assertEqual(hub.read(None).status,"bulletin")
        self.assertEqual(hub.read(dict(NOTE,period="2026-12-30")).status,"bulletin")
        self.assertFalse(threads)
        try:
            self.assertEqual(hub.read(NOTE,wait=.02).status,"checking")
            self.assertTrue(entered.wait(2))
            with ThreadPoolExecutor(max_workers=8) as pool:
                self.assertEqual({x.status for x in pool.map(hub.read,[NOTE]*16)},{"checking"})
        finally:
            finish.set()
            hub._worker.join(3)
        for _ in range(10):
            self.assertEqual(hub.read(NOTE).status,"compared")
        self.assertNotEqual(threads,[current_thread()])
        self.assertEqual(len(threads),1)
        self.builder.assert_called_once()
        self.assertIsNone(hub.read(None).current)
        self.assertIsNone(hub.read(report(DEC,USD="1.001")).current)

    def test_service_preserves_backoff_and_time_limit(self):
        now=DEC
        fetch=Mock(side_effect=[TimeoutError,b"buffer"])
        hub=source.ArchiveService(clock=lambda:now,fetch=fetch,build=self.builder)
        self.assertIsNone(hub.read(NOTE).current)
        self.assertIsNone(hub.read(NOTE).current)
        self.assertEqual(fetch.call_count,1)
        now+=timedelta(minutes=30)
        self.assertEqual(hub.read(NOTE).status,"compared")
        self.assertEqual(fetch.call_count,2)
        now=JAN
        self.assertEqual(hub.read(NOTE).status,"bulletin")
        self.assertEqual(fetch.call_count,2)

    def test_conflict_during_preparation_prevents_older_view(self):
        for lag in (0, 60):
            now=DEC+timedelta(seconds=lag)
            later=report(now,USD="1.135")
            entered,finish=Event(),Event()
            def fetch():
                entered.set()
                finish.wait(3)
                return b"fixture"
            hub=source.ArchiveService(clock=lambda:now,fetch=fetch,build=self.builder)
            with ThreadPoolExecutor(max_workers=1) as pool:
                prior=pool.submit(hub.read, NOTE)
                try:
                    self.assertTrue(entered.wait(2))
                    self.assertEqual(hub.read(later).status,"checking")
                    self.assertEqual(hub.read(NOTE).status,"checking")
                finally:
                    finish.set()
                self.assertIsNone(prior.result(timeout=3).current)
            self.assertIsNone(hub.read(NOTE).current)
            self.assertIsNone(hub.read(later).current)
            now+=timedelta(minutes=1)
            self.assertEqual(hub.read(report(now)).status,"compared")

    def test_rollover_between_reservation_and_worker_does_not_fetch(self):
        fetch=Mock(return_value=b"fixture")
        hub=source.ArchiveService(clock=Mock(side_effect=[DEC,DEC,JAN,JAN]),fetch=fetch,build=self.builder)
        self.assertIsNone(hub.read(NOTE).current)
        fetch.assert_not_called()

    def test_cutoff_during_last_revision_check(self):
        v=("shared","e"*40)
        note=signed_note()
        frame=source.Snapshot(FIRST,DEC,"0"*64,"verified")
        with patch.object(context,"selected",return_value=v),patch.object(
                source.SERVICE,"read",return_value=source.View(FIRST,frame,"compared")):
            result=context.current(note,lambda:json.dumps(note).encode(),v,
                                   clock=Mock(side_effect=[DEC,DEC,JAN]))
        self.assertEqual(result.status,"clock")
        self.assertIsNone(result.current)
