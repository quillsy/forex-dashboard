"""Offline regression tests for CSV approval after transfer."""
from datetime import datetime, timedelta, timezone
from unittest import TestCase
from unittest.mock import patch

from fx_csv_transfer import Transfer, expires_at


class Handoff(TestCase):
    def setUp(self):
        self.now = datetime(2026, 12, 28, 6, 41, 40, 698119, tzinfo=timezone.utc)
        self.end = self.now + timedelta(seconds=4)
        self.blob = b'key,count\na,1\n'
        self.begin = dict(id='a' * 32, phase='begin')
        self.ack = dict(self.begin, phase='ack')
        self.transfer = Transfer(self.build, lambda: self.now)

    def build(self):
        expires_at(self.end)
        return self.blob

    def offer(self):
        reply = self.transfer.request(self.begin)
        self.assertEqual(reply['phase'], 'begin')
        self.assertEqual(set(reply), {'id', 'ms', 'phase'})
        return reply['ms']

    def held(self, event):
        self.assertEqual(self.transfer.request(event), {'phase': 'blocked'})

    def test_offer_expires_at_exact_cutoff(self):
        self.assertEqual(self.offer(), 4000)
        self.now = self.end
        self.held(self.ack)
        self.held(self.begin)

    def test_approval_is_short_lived_and_consumed(self):
        self.offer()
        self.now = self.end - timedelta(microseconds=1999)
        self.assertEqual(self.transfer.request(self.ack),
                         dict(id=self.ack['id'], phase='ack', ms=1, blob='a2V5LGNvdW50CmEsMQo='))
        self.held(self.ack)

    def test_too_little_time(self):
        self.now = self.end - timedelta(microseconds=999)
        self.held(self.begin)

    def test_generation_changed_without_data_change(self):
        self.offer()
        def changed(at):
            raise ValueError
        self.transfer.guard = changed
        self.held(self.ack)

    def test_changed_cells_even_at_same_count(self):
        self.offer()
        self.blob = b'key,count\nb,1\n'
        self.held(self.ack)

    def test_failure_after_prepare(self):
        self.offer()
        self.transfer.build = lambda: b'Exportstatus\nRetry\n'
        self.held(self.ack)

    def test_recheck_does_not_extend_original_deadline(self):
        self.offer()
        self.now = self.end
        self.end += timedelta(minutes=5)
        self.held(self.ack)

    def test_shorter_deadline_wins(self):
        self.offer()
        self.end = self.now + timedelta(milliseconds=400)
        self.assertEqual(self.transfer.request(self.ack)['ms'], 400)

    def test_rollback(self):
        self.offer()
        self.now -= timedelta(microseconds=1)
        self.held(self.ack)

    def test_monotonic_timeout(self):
        with patch('fx_csv_transfer.time.monotonic', return_value=2):
            self.offer()
        with patch('fx_csv_transfer.time.monotonic', return_value=32):
            self.held(self.ack)

    def test_reject_out_of_order_or_mismatched_response(self):
        self.held(self.ack)
        self.offer()
        self.held(dict(self.ack, id='b' * 32))
        self.held(self.ack)
        self.offer()
        self.held(dict(self.ack, ms=999999))

    def test_other_view_cannot_confirm(self):
        self.offer()
        another = Transfer(self.build, lambda: self.now)
        self.assertEqual(another.request(self.ack), {'phase': 'blocked'})

    def test_no_data_in_refusal(self):
        for value in (None, b'', b'Bad\n', b'k,k\n1,2\n', b'x,y\n1\n', b'\xff'):
            self.blob = value
            self.held(self.begin)

    def test_cancel_during_final_check(self):
        self.offer()
        def expire(at):
            self.now = self.end
        self.transfer.guard = expire
        self.held(self.ack)

    def test_collected_limits_are_per_request(self):
        def early():
            expires_at(self.now + timedelta(milliseconds=50))
            return self.build()
        other = Transfer(early, lambda: self.now)
        self.assertEqual(other.request(self.begin)['ms'], 50)
        self.assertEqual(self.offer(), 4000)


    def test_repeated_hour_cannot_extend_a_transfer(self):
        from zoneinfo import ZoneInfo
        zone = ZoneInfo("Europe/Berlin")
        first = datetime(2026, 10, 25, 2, 20, tzinfo=zone, fold=0)
        self.now = first
        self.end = first + timedelta(seconds=5)
        self.offer()
        self.now = first.replace(fold=1)
        self.held(self.ack)

    def test_skipped_hour_and_impossible_offsets_never_offer_bytes(self):
        from zoneinfo import ZoneInfo
        for instant in (datetime(2026, 3, 29, 2, 15, tzinfo=ZoneInfo("Europe/Berlin")),
                        self.now.replace(tzinfo=timezone(timedelta(hours=15))),
                        self.now.replace(tzinfo=timezone(timedelta(seconds=30)))):
            self.now = instant
            self.end = instant + timedelta(seconds=5)
            self.held(self.begin)

    def test_after_fall_back_one_real_second_is_still_one_second(self):
        from zoneinfo import ZoneInfo
        zone = ZoneInfo("Europe/Berlin")
        before = datetime(2026, 10, 25, 0, 59, 59, tzinfo=timezone.utc)
        self.now = before.astimezone(zone)
        self.end = before + timedelta(seconds=5)
        self.assertEqual(self.offer(), 5000)
        self.now = (before+timedelta(seconds=1)).astimezone(zone)
        reply = self.transfer.request(self.ack)
        self.assertEqual((reply["phase"], reply["ms"]), ("ack", 4000))


class FragmentDelivery(TestCase):
    def setUp(self):
        self.now = datetime(2026, 12, 28, 12, tzinfo=timezone.utc)
        self.end = self.now + timedelta(seconds=5)
        self.current = True
        self.begin = dict(id='b' * 32, phase='begin')
        self.ack = dict(self.begin, phase='ack')
        self.tx = Transfer(lambda: b'key,count\na,1\n', lambda: self.now, self.guard)

    def guard(self, at):
        if not self.current:
            raise ValueError
        expires_at(self.end)

    def queued(self, phase):
        if phase == 'ack':
            offer = self.tx.handoff(self.tx.request(self.begin))
            self.assertEqual(offer['phase'], 'begin')
        reply = self.tx.request(self.begin if phase == 'begin' else self.ack)
        self.assertEqual(reply['phase'], phase)
        return reply

    def reject(self, reply):
        self.assertEqual(self.tx.handoff(reply), {'phase': 'blocked'})
        self.assertIsNone(self.tx.pending)
        self.assertIsNone(self.tx.delivery)

    def test_change_during_encoding(self):
        def encode(raw):
            self.current = False
            return b'YQ=='
        self.assertNotIn('blob', self.tx.handoff(self.queued('begin')))
        with patch('fx_csv_transfer.base64.b64encode', side_effect=encode):
            self.assertEqual(self.tx.request(self.ack), {'phase': 'blocked'})
        self.assertIsNone(self.tx.pending)

    def test_changed_package_before_either_handoff(self):
        for phase in ('begin', 'ack'):
            reply = self.queued(phase)
            self.current = False
            self.reject(reply)
            self.current = True
            self.reject(reply)
            self.assertEqual(self.tx.request(self.ack), {'phase': 'blocked'})

    def test_remaining_time_and_offer_cannot_be_extended(self):
        reply = self.queued('begin')
        self.now += timedelta(seconds=1)
        self.end = self.now + timedelta(milliseconds=500)
        self.assertEqual(self.tx.handoff(reply)['ms'], 500)
        self.end += timedelta(minutes=1)
        ack = self.tx.request(self.ack)
        self.now += timedelta(milliseconds=200)
        self.assertEqual(self.tx.handoff(ack)['ms'], 300)
        self.reject(ack)

    def test_deadline_and_clock_rollback_in_queue(self):
        for phase in ('begin', 'ack'):
            for us in (-1, 4999001, 5000000):
                reply = self.queued(phase)
                self.now += timedelta(microseconds=us)
                self.reject(reply)
                self.now -= timedelta(microseconds=us)

    def test_monotonic_expiry_while_wall_clock_stops(self):
        with patch('fx_csv_transfer.time.monotonic', return_value=0):
            reply = self.queued('ack')
        with patch('fx_csv_transfer.time.monotonic', return_value=30):
            self.reject(reply)

    def test_handoff_cannot_substitute_response(self):
        self.reject(dict(self.queued('begin')))
        reply = self.queued('begin')
        reply['blob'] = 'YQ=='
        self.reject(reply)

    def test_ack_requires_delivered_offer(self):
        unsent = self.queued('begin')
        self.assertEqual(self.tx.request(self.ack), {'phase': 'blocked'})
        self.reject(unsent)
        self.assertEqual(self.tx.handoff(self.queued('ack'))['phase'], 'ack')

    def test_fragment_rechecks_after_component_registration(self):
        from types import SimpleNamespace
        from fx_csv_transfer import render
        for phase in ('begin', 'ack'):
            self.current = True
            calls = []
            def register(*args, **kwargs):
                if len(calls) == (1 if phase == 'begin' else 2):
                    self.current = False
                return lambda **kw: calls.append(kw)
            def fragment(fn):
                st.run = fn
                return fn
            st = SimpleNamespace(session_state={}, fragment=fragment,
                                 components=SimpleNamespace(v2=SimpleNamespace(component=register)))
            with patch.dict('sys.modules', streamlit=st), patch('live_data.now_utc', return_value=self.now):
                self.assertTrue(render(st, 'demo', self.tx.build, self.guard))
                for event in (self.begin, self.ack):
                    st.session_state[calls[-1]['key']] = {'request': event}
                    calls[-1]['on_request_change']()
                    st.run()
                    if event['phase'] == phase:
                        break
                    self.assertEqual(calls[-1]['data']['phase'], 'begin')
                self.assertEqual(calls[-1]['data'], {'phase': 'blocked', 'file': 'demo.csv'})


class LiveRefresh(TestCase):
    def setUp(self):
        self.now = datetime(2026, 12, 31, 16, tzinfo=timezone.utc)
        timer = patch("fx_csv_transfer.time.monotonic", return_value=100)
        self.clock = timer.start()
        self.addCleanup(timer.stop)
        self.allowed = True
        self.builds = 0

    def guard(self, _at):
        if not self.allowed:
            raise ValueError

    def build(self):
        self.builds += 1
        return b'code,rows\nmock,2\n'

    def new(self):
        return Transfer(self.build, lambda: self.now, self.guard, live_end=130)

    def test_brief_start_pause_does_not_build_or_retry(self):
        for tick in (128.499, 128.5, 129.999, 130, 131):
            with self.subTest(tick=tick):
                tx = self.new()
                self.clock.return_value = tick
                before = self.builds
                offer = tx.handoff(tx.request(dict(id='b'*32, phase='begin', view=tx.view)))
                self.assertEqual(self.builds - before, int(tick < 128.5))
                self.assertNotIn('blob', offer)
                if tick >= 128.5:
                    self.assertEqual(offer, {'phase': 'blocked', 'refreshing': True})
                    self.assertIsNone(tx.pending)
                else:
                    self.assertEqual(offer['phase'], 'begin')
                    self.assertLessEqual(offer['ms'], 1501)

    def test_deadline_is_enforced_at_ack_and_handoff(self):
        for tick, delivered, allowed in ((129.9, 129.999, True), (130, 130, False),
                                         (129.9, 130, False), (130.1, 130.11, False)):
            with self.subTest(tick=tick, delivered=delivered):
                tx = self.new()
                begin = dict(id='b'*32, phase='begin', view=tx.view)
                self.clock.return_value = 128
                self.assertEqual(tx.handoff(tx.request(begin))['ms'], 2000)
                self.clock.return_value = tick
                reply = tx.request(dict(begin, phase='ack'))
                self.clock.return_value = delivered
                self.assertEqual('blob' in tx.handoff(reply), allowed)
                self.assertNotIn('blob', tx.handoff(reply))

    def test_queued_events_do_not_cross_render_or_session(self):
        old = self.new()
        original = dict(id='c'*32, phase='begin', view=old.view)
        self.assertEqual(old.handoff(old.request(original))['phase'], 'begin')
        new = self.new()
        self.assertNotEqual(old.view, new.view)
        for event in (original, dict(original, phase='ack'), dict(id='c'*32, phase='begin')):
            self.assertEqual(new.request(event), {'phase': 'blocked'})
        self.assertEqual(self.builds, 1)
        self.assertEqual(new.handoff(new.request(dict(original, view=new.view)))['phase'], 'begin')
        self.assertEqual(new.request(dict(original, phase='ack')), {'phase': 'blocked'})
        self.assertIsNone(new.pending)
        self.allowed = False
        self.assertEqual(old.request(dict(original, phase='ack')), {'phase': 'blocked'})

    def test_fragment_captures_its_own_bound_on_a_full_render(self):
        from types import SimpleNamespace
        import fx_csv_transfer as tx
        token = tx._LIVE_END.set(None)
        self.addCleanup(tx._LIVE_END.reset, token)
        calls = []
        st = SimpleNamespace(session_state={}, fragment=lambda fn: fn,
                             components=SimpleNamespace(v2=SimpleNamespace(
                                 component=lambda *a, **kw: lambda **args: calls.append(args))))
        with patch.dict('sys.modules', streamlit=st), patch('live_data.now_utc', return_value=self.now):
            tx.start_live_view()
            self.clock.return_value = 101
            tx.render(st, 'demo', self.build, self.guard)
            self.assertEqual(calls[-1]['data']['startMs'], 27500)
            self.clock.return_value = 130
            tx.start_live_view()
            tx.render(st, 'demo', self.build, self.guard)
            self.assertEqual(calls[-1]['data']['startMs'], 28500)
            self.assertNotEqual(calls[0]['data']['view'], calls[1]['data']['view'])
            self.assertFalse(st.session_state)
            self.assertEqual(self.builds, 0)


class CheckTime(TestCase):
    """The check is renewed by the producer separately for each delivery phase."""

    cot = 'Downloadprüfung (UTC)'
    ppi = 'Stand geprüft (UTC)'
    routes = {
        'fx_table_cot_main': cot, 'fx_table_cot_sidebar': cot,
        'fx_table_us_ppi': ppi, 'fx_table_ppi_gbp': ppi, 'fx_table_ppi_chf': ppi,
    }

    def setUp(self):
        self.now = datetime(2026, 12, 28, 6, 41, 40, 698119, tzinfo=timezone.utc)
        self.begin = dict(id='b' * 32, phase='begin')
        self.ack = dict(self.begin, phase='ack')

    def make(self, key):
        return Transfer(lambda: self.blob, lambda: self.now, key=key)

    def stamp(self, column):
        text = self.now.isoformat(timespec='microseconds')
        return text.replace('+00:00', 'Z') if column == self.cot else text

    def csv(self, column, value, second=None):
        other = value if second is None else second
        return (f'Code,Auswertung (UTC),Notiz,{column}\n'
                f'a,2026-01-02T00:00:00Z,"one,\ntwo",{value}\n'
                f'b,,,{other}\n').encode('utf-8-sig')

    def rejected(self, bad):
        for key, column in self.routes.items():
            for phase in ('begin', 'ack'):
                with self.subTest(key=key, phase=phase):
                    tx = self.make(key)
                    if phase == 'ack':
                        self.blob = self.csv(column, self.stamp(column))
                        self.assertEqual(tx.request(self.begin)['phase'], 'begin')
                    self.blob = bad(column, self.stamp(column))
                    self.assertEqual(tx.request(dict(self.begin, phase=phase)), {'phase': 'blocked'})
                    self.assertEqual(tx.request(self.ack), {'phase': 'blocked'})

    def test_fresh_check_on_every_route(self):
        for key, column in self.routes.items():
            with self.subTest(key=key):
                tx = self.make(key)
                self.blob = self.csv(column, self.stamp(column))
                self.assertEqual(tx.request(self.begin)['phase'], 'begin')
                self.now += timedelta(seconds=1)
                self.blob = self.csv(column, self.stamp(column))
                self.assertEqual(tx.request(self.ack)['phase'], 'ack')

    def test_invalid_times_rejected_on_either_request(self):
        for invalid in ('', ' ', 'N/A', 'NaT', '2026-02-29T00:00:00.000000Z',
                        '2026-12-28T06:41:40.698119', '2026-12-28T07:41:40.698119+01:00',
                        '2026-12-28T06:41:40.6981190Z', '2026-12-28T06:41:40.698119Z '):
            with self.subTest(invalid=invalid):
                self.rejected(lambda c, v: self.csv(c, invalid))

    def test_missing_extra_or_wrong_clock(self):
        self.rejected(lambda c, v: b'Code,Value\na,1\n')
        self.rejected(lambda c, v: self.csv(self.cot if c == self.ppi else self.ppi, v))
        self.rejected(lambda c, v: f'Code,{c},{c}\na,{v},{v}\n'.encode())
        self.rejected(lambda c, v: f'Code,{self.cot},{self.ppi}\na,{v},{v}\n'.encode())
        self.blob = self.csv(self.cot, self.stamp(self.cot))
        self.assertEqual(self.make('fx_overview_export').request(self.begin), {'phase': 'blocked'})

    def test_invalid_second_row(self):
        self.rejected(lambda c, v: self.csv(c, v, ''))

    def test_clocks_must_match_even_inside_one_valid_window(self):
        for key, column in self.routes.items():
            tx = self.make(key)
            first = self.stamp(column)
            def build():
                self.now += timedelta(microseconds=1)
                return self.csv(column, first, self.stamp(column))
            tx.build = build
            self.assertEqual(tx.request(self.begin), {'phase': 'blocked'})

    def test_outside_each_request_even_by_one_microsecond(self):
        for delta in (-1, 1):
            t = self.now + timedelta(microseconds=delta)
            self.rejected(lambda c, v: self.csv(c, t.isoformat(timespec='microseconds')))

    def test_previous_offer_time_is_not_a_new_check(self):
        for key, column in self.routes.items():
            tx = self.make(key)
            self.blob = self.csv(column, self.stamp(column))
            self.assertEqual(tx.request(self.begin)['phase'], 'begin')
            self.now += timedelta(microseconds=1)
            self.assertEqual(tx.request(self.ack), {'phase': 'blocked'})

    def test_other_time_still_compared_and_newlines_preserved(self):
        for old, new in ((b'2026-01-02', b'2026-01-03'), (b'\ntwo', b'\nthree')):
            for key, column in self.routes.items():
                tx = self.make(key)
                self.blob = self.csv(column, self.stamp(column))
                self.assertEqual(tx.request(self.begin)['phase'], 'begin')
                self.blob = self.blob.replace(old, new)
                self.assertEqual(tx.request(self.ack), {'phase': 'blocked'})

    def test_no_empty_records_or_clock_only_exports(self):
        self.rejected(lambda c, v: f'Code,{c}\n ,{v}\n'.encode())
        self.rejected(lambda c, v: f',{c}\na,{v}\n'.encode())
        self.blob = (f'{self.cot},{self.ppi}\n'
                     f'{self.stamp(self.cot)},{self.stamp(self.ppi)}\n').encode()
        self.assertEqual(self.make(None).request(self.begin), {'phase': 'blocked'})

    def test_subsecond_and_leap_day_rollover(self):
        for start in (datetime(2028, 2, 28, 23, 59, 59, 950000, tzinfo=timezone.utc),
                      datetime(2028, 2, 29, 23, 59, 59, 950000, tzinfo=timezone.utc),
                      datetime(2028, 2, 29, 12, 0, 0, 100000, tzinfo=timezone.utc)):
            for key, column in self.routes.items():
                self.now = start
                tx = self.make(key)
                self.blob = self.csv(column, self.stamp(column))
                self.assertEqual(tx.request(self.begin)['phase'], 'begin')
                self.now += timedelta(milliseconds=100)
                self.blob = self.csv(column, self.stamp(column))
                self.assertEqual(tx.request(self.ack)['phase'], 'ack')

    def test_ack_clock_cannot_roll_back_one_microsecond(self):
        for key, column in self.routes.items():
            tx = self.make(key)
            self.blob = self.csv(column, self.stamp(column))
            self.assertEqual(tx.request(self.begin)['phase'], 'begin')
            self.now -= timedelta(microseconds=1)
            self.blob = self.csv(column, self.stamp(column))
            self.assertEqual(tx.request(self.ack), {'phase': 'blocked'})


class COTExport(TestCase):
    def setUp(self):
        from pathlib import Path
        import pandas as pd
        from cot_export import COLUMNS, prepare
        from test_live_cot_validation import functions_namespace, frame, snapshot, manual
        from test_cot_freshness import page
        self.ns = ns = functions_namespace(real_publication=True)
        self.now = datetime(2026, 12, 4, 21, 39, 55, tzinfo=timezone.utc)
        self.end = self.now + timedelta(seconds=5, microseconds=1)
        self.private = True
        self.folder = Path("a" * 40)
        self.gen = ((self.folder, (1,)), "revision")
        self.manual = {"USD": dict(manual(0), date="2026-12-01",
                                  source_reference="https://example.org/first-report")}
        ns["operator_is_authorized"] = lambda: self.private
        ns["load_live_manual_cot"].side_effect = lambda: self.manual
        ctx = snapshot(frame(end="2026-12-01"))
        ctx.update(calendar_html=page(), fetched_at="2026-12-04T20:40:00Z",
                   calendar_checked_at="2026-12-04T20:40:00Z")
        ns["load_live_cot_context"].return_value = ctx
        for binding, fn in (("live_data.now_utc", lambda: self.now), ("cot_export._generation", lambda: self.gen)):
            mock = patch(binding, side_effect=fn)
            mock.start()
            self.addCleanup(mock.stop)
        self.rows = ns["get_live_cot_rows"](self.now)
        self.frame = pd.DataFrame(self.rows)[list(COLUMNS)]
        self.build, self.guard = prepare(self.frame, self.rows, True)
        self.begin = dict(id="d" * 32, phase="begin")
        self.ack = dict(self.begin, phase="ack")

    def offer(self, key="fx_table_cot_main"):
        tx = Transfer(self.build, lambda: self.now, self.guard, key=key)
        reply = tx.handoff(tx.request(self.begin))
        self.assertEqual(reply["phase"], "begin")
        self.assertEqual(reply["ms"], 5000)
        return tx, reply

    def test_both_routes_include_clock_and_omit_manual_reference(self):
        import base64, csv, io
        for key in ("fx_table_cot_main", "fx_table_cot_sidebar"):
            tx, offer = self.offer(key)
            self.assertNotIn("blob", offer)
            confirmed = tx.handoff(tx.request(self.ack))
            self.assertEqual(confirmed["phase"], "ack")
            text = base64.b64decode(confirmed["blob"]).decode("utf-8-sig")
            self.assertNotIn("example.org", text)
            rows = {r["Währung"]: r for r in csv.DictReader(io.StringIO(text))}
            self.assertEqual(len(rows), 8)
            self.assertEqual(rows["USD"]["Perzentil"], "0.0%")
            self.assertEqual(rows["GBP"]["Perzentil"], "50.0%")
            self.assertEqual(rows["GBP"]["Gesperrt ab (UTC)"], "2026-12-04T21:40:00.000001Z")
            self.assertTrue(all(r["Downloadprüfung (UTC)"] for r in rows.values()))
            self.assertEqual(tx.request(self.ack), {"phase": "blocked"})
        self.ns["load_live_cot_context"].assert_called_once()

    def test_ack_after_expiry_cannot_finish(self):
        tx, _ = self.offer()
        ack = tx.request(self.ack)
        self.now = self.end
        self.assertEqual(tx.handoff(ack), {"phase": "blocked"})

    def test_changed_manual_origin_alone_blocks(self):
        tx, _ = self.offer()
        self.manual["USD"]["source_reference"] = "https://example.org/new-report"
        self.assertEqual(tx.request(self.ack), {"phase": "blocked"})

    def test_operator_logout_and_generation_change(self):
        tx, _ = self.offer()
        self.private = False
        self.assertFalse(self.rows.visible(False))
        self.assertEqual(tx.request(self.ack), {"phase": "blocked"})
        self.private = True
        tx, _ = self.offer()
        self.gen = ((self.folder, (2,)), "revision")
        self.assertEqual(tx.request(self.ack), {"phase": "blocked"})

    def test_missing_proof_cannot_fall_back_to_static_csv(self):
        from dashboard_ui import render_csv
        from unittest.mock import MagicMock
        ui = MagicMock()
        render_csv(ui, self.frame, key="fx_table_cot_sidebar")
        ui.download_button.assert_not_called()
        ui.warning.assert_called_once()

    def test_table_change_or_missing_release_anchor_blocks(self):
        from cot_export import prepare
        changed = self.frame.copy()
        changed.loc[0, "Perzentil"] = "50.0%"
        with self.assertRaises(ValueError):
            prepare(changed, self.rows, True)
        next(row for row in self.rows if row["currency"] == "GBP")["_cot_next"] = None
        with self.assertRaises(ValueError):
            prepare(self.frame, self.rows, True)

    def test_future_receipt_in_cached_context_is_not_displayed(self):
        self.now = datetime(2026, 12, 4, 20, 39, 59, 999999, tzinfo=timezone.utc)
        rows = self.ns["get_live_cot_rows"](self.now)
        row = next(r for r in rows if r["currency"] == "GBP")
        self.assertNotEqual(row["status"], "VALID")
        self.assertEqual((row["Amtlicher Abruf"], row["Perzentil"]), ("N/A", "N/A"))

    def test_future_manual_day_is_withheld(self):
        self.manual["USD"]["date"] = "2026-12-05"
        row = self.ns["get_live_cot_rows"](self.now)[0]
        self.assertNotEqual(row["status"], "VALID")
        self.assertEqual((row["Bericht (As-of)"], row["Perzentil"]), ("N/A", "N/A"))

    def test_manual_percentile_preserves_decimal_not_program_syntax(self):
        for value, label in (("8,5", "8.5%"), ("8.5", "8.5%"), ("1_0", "N/A"),
                             ("2e1", "N/A"), ("0,5.1", "N/A"), ("100,1", "N/A")):
            self.manual["USD"]["percentile"] = value
            self.assertEqual(self.ns["get_live_cot_rows"](self.now)[0]["Perzentil"], label)
