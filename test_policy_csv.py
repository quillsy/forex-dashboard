"""Independent central bank rates must expire even when 2Y is already blocked."""
from datetime import datetime, timedelta, timezone
from unittest import TestCase
from unittest.mock import MagicMock, patch

import dashboard_ui as ui
import fx_csv_transfer as tx
import live_data as live
from test_shared_snapshot import fixture


T = datetime(2026, 12, 16, 18, tzinfo=timezone.utc)
POLICY, SOURCES, RAW = 'fx_table_policy', 'fx_table_source_details', 'fx_table_raw_core'


def rate(code, verified):
    values = dict(currency=code, rate=0.0, instrument=live.POLICY_RATE_DEFINITIONS[code]['instrument'])
    host = sorted(live.POLICY_OFFICIAL_HOSTS[code])[0]
    day = verified.date().isoformat()
    return dict(**values, verified_at=verified.isoformat(), verification_status='🟢 VERIFIED',
                rate_effective_date=day, last_policy_decision_date=day,
                verification_evidence=[dict(**values, retrieved_at=verified.isoformat(),
                                            source_url=f'https://{host}/fixture-{i}') for i in (1, 2)])


class PolicyTransfers(TestCase):
    def setUp(self):
        for slot in (tx._CORE, tx._POLICY):
            self.addCleanup(slot.reset, slot.set(None))
        current = patch.object(tx, 'receipt', return_value='stable')
        self.receipt = current.start()
        self.addCleanup(current.stop)
        self.now = T
        self.views = {c: {'rate': None} for c in live.CURRENCIES}
        self.views['CHF'] = rate('CHF', T - timedelta(seconds=3599))
        rows = [{'Währung': c, 'Faktor': f, 'Status': 'Gesperrt'}
                for c in live.CURRENCIES for f in live.FACTORS]
        tx.bind_core(fixture(T)['live_core_data.json'], rows, T, 'stable')

    def transfer(self, key, code='CHF'):
        tx.bind_policy(self.views, T, 'stable')
        guard = tx.core_guard(key, policy_currency=code)
        return tx.Transfer(lambda: b'kind,rate\npolicy,0.00%\n', lambda: self.now, guard, key=key)

    @staticmethod
    def request(transfer, phase='begin'):
        return transfer.request(dict(id='a' * 32, phase=phase))

    def test_expired_zero_rate_blocks_new_request_ack_and_final_handoff(self):
        for key in (POLICY, SOURCES, RAW):
            for point in ('begin', 'ack', 'handoff'):
                with self.subTest(key=key, point=point):
                    self.now = T
                    transfer = self.transfer(key)
                    if point != 'begin':
                        offer = transfer.handoff(self.request(transfer))
                        self.assertEqual(offer['ms'], 1000)
                    if point == 'handoff':
                        response = self.request(transfer, 'ack')
                        self.assertIn('blob', response)
                    self.now += timedelta(seconds=1)
                    if point != 'handoff':
                        response = self.request(transfer, point)
                    self.assertEqual(transfer.handoff(response), {'phase': 'blocked'})

    def test_earlier_proof_cutoffs_and_unrelated_currency(self):
        self.views['CAD'] = rate('CAD', T)
        proof = self.views['CHF']['verification_evidence'][1]
        proof['valid_until'] = (T + timedelta(milliseconds=700)).isoformat()
        self.assertEqual(self.request(self.transfer(POLICY))['ms'], 700)
        proof['retrieved_at'] = (T - timedelta(days=live.POLICY_VERIFICATION_MAX_AGE_DAYS)
                                 + timedelta(milliseconds=200)).isoformat()
        self.assertEqual(self.request(self.transfer(SOURCES))['ms'], 200)
        for key in (RAW, 'fx_table_inflation'):
            transfer = self.transfer(key, 'CAD')
            self.now = T + timedelta(seconds=2)
            for phase in ('begin', 'ack'):
                self.assertEqual(transfer.handoff(self.request(transfer, phase))['phase'], phase)

    def test_rebinding_cannot_extend_existing_transfer_or_reuse_failed_projection(self):
        old = self.transfer(POLICY)
        self.views['CHF'] = rate('CHF', T)
        fresh = self.transfer(POLICY)
        self.now = T + timedelta(seconds=1)
        self.assertEqual(self.request(old), {'phase': 'blocked'})
        self.assertEqual(fresh.handoff(self.request(fresh))['phase'], 'begin')
        self.views['CHF']['verification_evidence'][1]['valid_until'] = ''
        self.assertEqual(self.request(self.transfer(POLICY)), {'phase': 'blocked'})
        self.receipt.return_value = 'replaced'
        self.assertEqual(self.request(fresh), {'phase': 'blocked'})

    def test_invalid_inputs_and_old_widget_cannot_bypass_guard(self):
        self.assertIn(POLICY, tx.CORE_TABLES)
        for at, generation in ((None, 'stable'), (T.replace(tzinfo=None), 'stable'), (T, None)):
            tx.bind_policy(self.views, at, generation)
            with self.assertRaises(ValueError):
                tx.core_guard(POLICY)(T)
        tx.bind_policy(self.views, T, 'stable')
        with self.assertRaises(ValueError):
            tx.core_guard(RAW)(T)
        with self.assertRaises(ValueError):
            tx.core_guard(POLICY)(T - timedelta(microseconds=1))
        for bad in (dict(verification_status='🔴 MANUAL OVERRIDE'), dict(candidate_rate=0.0),
                    dict(verified_at=''), dict(verification_evidence=[])):
            self.views['CHF'] = {**rate('CHF', T), **bad}
            self.assertEqual(self.request(self.transfer(POLICY)), {'phase': 'blocked'})

    def test_protected_table_never_falls_back_to_static_or_callable_download(self):
        for key in (POLICY, SOURCES, RAW):
            screen = MagicMock()
            with patch.object(tx, 'render', return_value=False) as render:
                ui.render_table(screen, [{'Wert': '0.00%'}], key=key, policy_currency='CHF')
                render.assert_called_once()
                screen.download_button.assert_not_called()
