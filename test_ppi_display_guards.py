"""Synthetic, local PPI observations only. Never query external services."""
from datetime import timedelta
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import MagicMock, Mock, patch

import collect_ppi as collect
import dashboard_ui
import ppi_international as national
import ppi_us
from ppi_export import TABLES, View, parse_ppi_json
from test_ppi_exports import sample


class PpiDisplayGuards(TestCase):
    def setUp(self):
        area = TemporaryDirectory()
        self.addCleanup(area.cleanup)
        self.data = Path(area.name) / "research_data"
        self.data.mkdir()

    def prepare(self, currency):
        snapshot, now = sample(currency)
        path = self.data / national.FILES[currency]
        path.write_text(json.dumps(snapshot))
        return snapshot, now, path

    def test_panels_do_not_render_an_issue_expired_during_load(self):
        for currency in TABLES.values():
            with self.subTest(currency=currency):
                _, now, path = self.prepare(currency)
                due = national.window(currency, now)[2]
                ui = MagicMock()
                with patch.object(national, "DATA", self.data), \
                        patch.object(ppi_us, "__file__", str(self.data.parent / "ppi_us.py")), \
                        patch("live_data.now_utc", return_value=due), \
                        patch("dashboard_ui.render_table") as table:
                    panel = ppi_us.render_us_ppi if currency == "USD" else national.render_national_ppi
                    panel(ui, due - timedelta(microseconds=1))
                table.assert_not_called()
                ui.warning.assert_called_once()
                path.unlink()

    def test_expiry_clock_rollback_and_correction_during_export_hide_table(self):
        for key, currency in TABLES.items():
            for change in ("expire", "rollback", "correction", "invalid", "current"):
                with self.subTest(currency=currency, change=change):
                    snapshot, now, path = self.prepare(currency)
                    view = View(currency, path, now)
                    ui = MagicMock()
                    ui.text_input.return_value = ""
                    ui.selectbox.return_value = -1
                    ui.checkbox.return_value = False
                    with patch("live_data.now_utc", return_value=now) as clock:
                        def during_export(*args, **kwargs):
                            if change == "expire":
                                clock.return_value = view.due
                            elif change == "rollback":
                                clock.return_value = now - timedelta(microseconds=1)
                            elif change == "invalid":
                                clock.return_value = None
                            elif change == "correction":
                                snapshot["headline"]["mom_pct"] += 1
                                path.write_text(json.dumps(snapshot))
                            else:
                                clock.return_value = view.due - timedelta(microseconds=1)

                        with patch.object(dashboard_ui, "render_csv", side_effect=during_export) as send:
                            dashboard_ui.render_table(ui, view.rows, key=key, ppi_view=view)
                    send.assert_called_once()
                    self.assertEqual(ui.markdown.called, change == "current")
                    self.assertEqual(ui.warning.called, change != "current")

    def test_receipt_must_survive_formatting_and_detail_selection(self):
        for key, currency in TABLES.items():
            for step in ("list", "detail"):
                for event in ("expire", "rollback", "replace", "current"):
                    with self.subTest(key=key, step=step, event=event):
                        _, now, path = self.prepare(currency)
                        view = View(currency, path, now)
                        ui = MagicMock()
                        ui.text_input.return_value = ""
                        original = dashboard_ui._record_markup

                        def change():
                            if event == "replace":
                                updated = path.with_suffix(".updated")
                                updated.write_bytes(path.read_bytes())
                                updated.replace(path)
                            elif event == "expire":
                                clock.return_value = view.due
                            elif event == "rollback":
                                clock.return_value = now - timedelta(microseconds=1)

                        def markup(*args):
                            text = original(*args)
                            if step == "list":
                                change()
                            return text

                        def select(label, options, **kwargs):
                            if step == "detail" and "_details_" in kwargs["key"]:
                                change()
                            return options[0]

                        ui.selectbox.side_effect = select
                        with patch("live_data.now_utc", return_value=now) as clock, \
                                patch.object(dashboard_ui, "render_csv"), \
                                patch.object(dashboard_ui, "_record_markup", markup):
                            dashboard_ui.render_table(ui, view.rows, key=key, ppi_view=view)
                        self.assertEqual(ui.markdown.call_count, 2 if event == "current" else int(step == "detail"))
                        self.assertEqual(ui.warning.called, event != "current")

    def test_unbound_or_mismatched_table_cannot_offer_prices(self):
        for key, currency in TABLES.items():
            _, now, path = self.prepare(currency)
            view = View(currency, path, now)
            for supplied, rows in ((None, view.rows), (view, view.rows[::-1]), (view, view.rows[:1])):
                ui = MagicMock()
                with patch("live_data.now_utc", return_value=now), patch("dashboard_ui.render_csv") as send:
                    dashboard_ui.render_table(ui, rows, key=key, ppi_view=supplied)
                ui.markdown.assert_not_called()
                send.assert_not_called()
                ui.warning.assert_called_once()

    def test_recheck_after_file_read_and_before_display(self):
        for currency in TABLES.values():
            _, now, path = self.prepare(currency)
            view = View(currency, path, now)
            with patch("live_data.now_utc", side_effect=[now, view.due]):
                self.assertFalse(view.visible())
            view.rows[0]["Monat"] = "altered"
            with patch("live_data.now_utc", return_value=now):
                self.assertFalse(view.visible())
            with self.assertRaises(ValueError):
                view.guard(now)

    def test_missing_data_notice_does_not_repeat_untrusted_file_fields(self):
        for currency in TABLES.values():
            data, now, path = self.prepare(currency)
            for values, expected in (({"period": "untrusted"}, "Berichtsmonat"),
                                     ({"retrieved_at": "untrusted"}, "Prüfzeit"),
                                     ({"core": "untrusted"}, "Gesamt- und Kernrate")):
                path.write_text(json.dumps(dict(data, **values)))
                view = View(currency, path, now)
                self.assertFalse(view.rows)
                self.assertIn(expected, view.notice)
                self.assertNotIn("untrusted", view.notice)
            path.unlink()
            self.assertIn("PPI-Datei", View(currency, path, now).notice)
            self.assertIn("Prüfzeit", View(currency, path, None).notice)
            self.assertIn("Veröffentlichungskalender", View(currency, path, now.replace(year=2021)).notice)


class PpiInputGuards(TestCase):
    def test_published_us_rates_are_compared_before_float_rounding(self):
        from test_ppi_us import _payload
        payload = _payload()
        for series in payload["Results"]["series"]:
            for row in series["data"]:
                row["year"] = str(int(row["year"]) + 1)
        payload["Results"]["series"][0]["data"][0]["value"] = "100.0"
        _, now = sample("USD")
        report = ("<table><caption>Table 1. Prices [January 2027]</caption>"
                  "<tr><th>Unadjusted 12-month percent change</th>"
                  "<th>Seasonally adjusted 1-month percent change</th></tr>")
        for code, annual, monthly in (("4", "5.7", "0.0"), ("49104", "-1.3", "-.2")):
            cells = ("Title", "FD", code, "", annual, "", "", "", "", monthly)
            report += "<tr>" + "".join(f"<td>{x}</td>" for x in cells) + "</tr>"
        report += "</table>"
        self.assertEqual(collect.us_prices(payload, report, now)["headline"]["mom_pct"], 0)
        for old, new in (("0.0", "1e-500"), ("0.0", "-1e-500"), ("5.7", "5.70000000000000001"),
                         ("5.7", "NaN"), ("5.7", "unknown")):
            with self.subTest(value=new), self.assertRaises(ValueError):
                collect.us_prices(payload, report.replace(old, new), now)

    def test_duplicate_and_nonfinite_provider_fields_stop_before_second_fetch(self):
        for currency in ("USD", "CHF"):
            _, now = sample(currency)
            for raw in (b'{"status":"FAILED","status":"REQUEST_SUCCEEDED"}',
                        b'{"license":{"code":"unknown","code":"OPEN-BY"}}',
                        b'{"field":NaN}', b'{"field":Infinity}', b'{"field":1e9999}',
                        b'{"field":1e-500}', b'{"field":-1.0E-500}'):
                with self.subTest(currency=currency, raw=raw):
                    with self.assertRaisesRegex(ValueError, "PPI_DUPLICATE_FIELD|PPI_INVALID_NUMBER"):
                        parse_ppi_json(raw)
                    fetch = Mock(return_value=raw)
                    with self.assertRaisesRegex(ValueError, "PPI_DUPLICATE_FIELD|PPI_INVALID_NUMBER"):
                        collect.collect(currency, now, fetch)
                    fetch.assert_called_once()

    def test_previous_file_and_ledger_use_same_number_rules_as_display(self):
        with TemporaryDirectory() as area:
            path = Path(area) / "check.json"
            for raw in ('{"key":1,"key":2}', '{"value":-Infinity}', '{"value":1e9999}', '{"value":1e-500}'):
                path.write_text(raw)
                self.assertIsNone(national.read(path))
            path.write_text('{"value":-0.1}')
            self.assertEqual(national.read(path), {"value": -0.1})

    def test_only_real_zeroes_can_appear_as_zero_rates(self):
        with TemporaryDirectory() as area:
            path = Path(area) / "prices.json"
            for currency in TABLES.values():
                snapshot, now = sample(currency)
                snapshot["core"]["mom_pct"] = "numeric"
                for token in ("1e-500", "-1.0E-500", "0e-500", "-0.00E+500", "0", "0.0"):
                    with self.subTest(currency=currency, token=token):
                        path.write_text(json.dumps(snapshot).replace('"numeric"', token))
                        rows = View(currency, path, now).rows
                        self.assertEqual(len(rows), 0 if token in ("1e-500", "-1.0E-500") else 2)
