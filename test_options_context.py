"""Offline status/journal isolation and real Streamlit integration tests."""
import ast
from datetime import datetime, timedelta, timezone
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock, patch

import economic_surprise as es
from options_context import render_private_options_status


class OptionsContextTests(unittest.TestCase):
    def test_literal_operator_gate_precedes_every_reader_and_ui_call(self):
        for flag in (False, None, 0, 1, 'yes'):
            ui, reader = Mock(), Mock()
            render_private_options_status(ui, reader, operator_authorized=flag)
            self.assertEqual(ui.mock_calls, [])
            self.assertEqual(reader.mock_calls, [])

    def test_unconfigured_status_has_no_reader_or_fake_values(self):
        ui = Mock()
        self.assertIsNone(render_private_options_status(ui, operator_authorized=True))
        ui.caption.assert_called_once()
        self.assertIn('noch kein HTTPS-Relay verbunden', ui.caption.call_args.args[0])
        ui.metric.assert_not_called()
        ui.warning.assert_not_called()

    def test_quarantine_and_generic_errors_never_expose_private_details(self):
        for error, expected in ((ValueError('source_quarantined'), 'Optionsquelle gesperrt'),
                                (RuntimeError('PRIVATE_SECRET_DO_NOT_ECHO /private/path'), 'nicht verlässlich')):
            ui, reader = Mock(), Mock()
            reader.read.side_effect = error
            render_private_options_status(ui, reader, operator_authorized=True)
            reader.read.assert_called_once_with(operator_authorized=True)
            text = ui.warning.call_args.args[0]
            self.assertIn(expected, text)
            self.assertNotIn('PRIVATE_SECRET', text)
            self.assertNotIn('/private/path', text)

    def test_none_response_does_not_claim_a_received_snapshot(self):
        ui, reader = Mock(), Mock()
        reader.read.return_value = None
        render_private_options_status(ui, reader, operator_authorized=True)
        ui.warning.assert_called_once()
        ui.caption.assert_not_called()

    def test_response_is_not_displayed_exported_cached_returned_or_qualified(self):
        ui, reader = Mock(), Mock()
        reader.read.return_value = {'token': 'PRIVATE_PAYLOAD_DO_NOT_ECHO', 'iv': 0.21, 'price': 123}
        result = render_private_options_status(ui, reader, operator_authorized=True)
        self.assertIsNone(result)
        self.assertNotIn('PRIVATE_PAYLOAD', str(ui.mock_calls))
        self.assertNotIn('123', str(ui.mock_calls))
        self.assertIn('gesperrt', ui.caption.call_args.args[0])
        ui.metric.assert_not_called()
        ui.download_button.assert_not_called()

    def test_public_panel_reads_neither_journal_nor_options(self):
        from streamlit.testing.v1 import AppTest
        code = ('import streamlit as st\nfrom economic_surprise_panel import render_surprise_research\n'
                'class Reader:\n def read(self, **kw): raise AssertionError("PRIVATE_READ")\n'
                'render_surprise_research(st, "/not-used-private-directory", False, Reader())')
        with patch('economic_surprise_panel.read_ledger', side_effect=AssertionError('PRIVATE_JOURNAL_READ')):
            app = AppTest.from_string(code).run()
        self.assertFalse(app.exception)
        self.assertFalse(app.error)
        self.assertFalse(app.metric)
        self.assertFalse(app.text_input)
        self.assertFalse(app.get('download_button'))
        self.assertNotIn('CME:', str([m.value for m in app.markdown]))
        self.assertNotIn('HTTPS-Relay', str([m.value for m in app.caption]))

    def panel(self, directory, reader='None'):
        from streamlit.testing.v1 import AppTest
        code = ('import streamlit as st\nfrom economic_surprise_panel import render_surprise_research\n'
                'class BadReader:\n def read(self, **kw): raise RuntimeError("PRIVATE_OPTIONS_ERROR")\n'
                f'render_surprise_research(st, {str(directory)!r}, True, {reader})')
        return AppTest.from_string(code).run()

    def test_corrupt_journal_keeps_options_links_and_status_visible_once(self):
        with tempfile.TemporaryDirectory() as name:
            path = Path(name) / '.economic_surprise_ledger.json'
            path.write_text('PRIVATE_BROKEN_JOURNAL')
            before = path.read_bytes()
            app = self.panel(name)
            self.assertFalse(app.exception)
            self.assertTrue(app.error)
            markup = '\n'.join(m.value for m in app.markdown)
            self.assertEqual(markup.count('Optionskontext · Quellenprüfung'), 1)
            self.assertIn('CME: FX-Volumen und Open Interest', markup)
            self.assertTrue(any('noch kein HTTPS-Relay' in c.value for c in app.caption))
            self.assertNotIn('PRIVATE_BROKEN', markup)
            self.assertFalse(app.text_input)
            self.assertEqual(path.read_bytes(), before)

    def test_options_failure_does_not_disable_empty_manual_surprise_forms(self):
        with tempfile.TemporaryDirectory() as name:
            app = self.panel(name, 'BadReader()')
            self.assertFalse(app.exception)
            self.assertTrue(any('nicht verlässlich' in w.value for w in app.warning))
            self.assertEqual([m.value for m in app.metric], ['N/A'] * 3)
            self.assertTrue(app.text_input(key='surprise_definition'))
            self.assertTrue(app.get('download_button'))
            self.assertFalse((Path(name) / '.economic_surprise_ledger.json').exists())
            displayed = str([m.value for m in app.markdown] + [m.value for m in app.warning])
            self.assertNotIn('PRIVATE_OPTIONS_ERROR', displayed)

    def test_documented_zero_surprise_remains_zero_with_options_failure(self):
        from test_economic_surprise import consensus
        with tempfile.TemporaryDirectory() as name:
            path = Path(name) / '.economic_surprise_ledger.json'
            release = datetime.now(timezone.utc) - timedelta(days=1)
            c = consensus(release, value=0)
            es.append_event(path, 'consensus', c, authorized=True, now=release - timedelta(days=1))
            es.append_event(path, 'first_release', dict(id=es._identity(c), actual=0,
                published_at=release.isoformat(), actual_url='https://example.org/release'),
                authorized=True, now=release)
            before = path.read_bytes()
            app = self.panel(name, 'BadReader()')
            self.assertFalse(app.exception)
            self.assertEqual([m.value for m in app.metric], ['N/A'] * 3)
            markup = '\n'.join(m.value for m in app.markdown)
            self.assertIn('0.0000', markup)
            self.assertEqual(es.analyse(es.read_ledger(path))['records'][0]['raw'], 0)
            self.assertEqual(path.read_bytes(), before)

    def test_existing_app_uses_operator_gate_without_enabling_a_reader(self):
        tree = ast.parse(Path(__file__).with_name('app.py').read_text())
        calls = [node for node in ast.walk(tree) if isinstance(node, ast.Call)
                 and isinstance(node.func, ast.Name) and node.func.id == 'render_surprise_research']
        self.assertEqual(len(calls), 1)
        self.assertEqual(len(calls[0].args), 3)
        self.assertEqual(calls[0].keywords, [])
        gate = calls[0].args[2]
        self.assertIsInstance(gate, ast.Call)
        self.assertEqual(gate.func.id, 'operator_is_authorized')


if __name__ == '__main__':
    unittest.main()
