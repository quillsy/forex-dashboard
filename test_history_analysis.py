"""Offline regression tests for the two archive-only views."""
from copy import deepcopy
from unittest import TestCase
from unittest.mock import MagicMock, patch

import history_analysis as analysis
from signal_history import public_history
from test_signal_history import CURR, DAY, NOW, PAIR, PRIVATE, currency, pair


def archived(code, day, value=0, missing=("PMI",)):
    record = currency(missing)
    record.update(currency=code, date=day)
    for field in ("collector_completed_at", "eligibility_checked_at"):
        record[field] = record[field].replace(DAY, day)
    record["factor_scores"] = {name: None if old is None else value
                               for name, old in record["factor_scores"].items()}
    if record["core_score"] is not None:
        record["core_score"] = value
    return {CURR.replace("USD", code).replace(DAY, day): record}


def screen():
    ui = MagicMock()
    ui.columns.return_value = (ui.left, ui.right)
    ui.selectbox.side_effect = lambda _label, options, **kwargs: options[0]
    return ui


class ArchiveAnalysisTests(TestCase):
    def test_change_needs_same_currency_model_factor_set_and_two_distinct_batches(self):
        current = currency(("PMI", "Arbeitsmarkt"))
        prior = currency(("PMI", "Arbeitsmarkt"))
        prior.update(date="2026-10-30", collector_completed_at="2026-10-30T21:00:00+00:00")
        self.assertEqual(analysis._comparison(current, prior), (0, None))
        for field, altered in (("currency", "EUR"), ("model_version", "other"),
                               ("missing_factors", ["PMI", "Inflation"]),
                               ("collector_completed_at", current["collector_completed_at"]),
                               ("date", current["date"]), ("core_score", None)):
            with self.subTest(field=field):
                change, reason = analysis._comparison(current, {**prior, field: altered})
                self.assertIsNone(change)
                self.assertTrue(reason)
        self.assertIsNone(analysis._comparison(current, None)[0])

    def test_no_jump_over_factor_change_no_direction_from_incomplete_stand(self):
        records = {**archived("USD", DAY, 10), **archived("USD", "2026-10-30", 0, ("Geldpolitik", "PMI")),
                   **archived("USD", "2026-10-29", 20), **archived("EUR", DAY, 0),
                   **archived("EUR", "2026-10-29", 0)}
        history = public_history(records, NOW)
        copy = deepcopy(history)
        ui = screen()
        with patch.object(analysis, "load_public_history", return_value=history):
            analysis.render_history_comparison(ui, "USD", "EUR")
        self.assertIsNone(ui.left.metric.call_args.kwargs["delta"])
        self.assertIn("geändert", str(ui.left.mock_calls))
        self.assertIn("30.10.2026", str(ui.left.mock_calls))
        self.assertEqual(ui.right.metric.call_args.kwargs["delta"], "+0,00 Punkte")
        self.assertIn("29.10.2026", str(ui.right.mock_calls))
        self.assertNotIn(PRIVATE, str(ui.mock_calls))
        self.assertEqual(history, copy)

    def test_missing_hourly_check_is_attached_to_the_correct_comparison_date(self):
        records = archived("USD", "2026-10-30")
        prior = next(iter(records.values()))
        prior["observations"]["Inflation"]["needs_hourly_check"] = True
        records.update(archived("USD", DAY))
        records.update(archived("EUR", DAY))
        ui = screen()
        with patch.object(analysis, "load_public_history", return_value=public_history(records, NOW)):
            analysis.render_history_comparison(ui, "USD", "EUR")
        self.assertIn("30.10.2026 · Einzelne Prüfzeit fehlt für Inflation", str(ui.left.mock_calls))
        self.assertNotIn("Prüfzeit", str(ui.right.mock_calls))

    def test_comparison_marks_estimate_and_does_not_mix_release_status(self):
        records = {**archived("USD", DAY), **archived("USD", "2026-10-30"), **archived("EUR", DAY)}
        history = public_history(records, NOW)
        latest = next(r for _, r in history[0] if r["date"] == DAY and r["currency"] == "USD")
        latest["provisional_factors"] = ["GDP"]
        ui = screen()
        with patch.object(analysis, "load_public_history", return_value=history):
            analysis.render_history_comparison(ui, "USD", "EUR")
            analysis.render_forward_status(ui, "USD", "EUR")
        self.assertIsNone(ui.left.metric.call_args.kwargs["delta"])
        self.assertIn("02.11.2026 · Amtlich vorläufig · GDP", str(ui.left.mock_calls))
        self.assertNotIn("vorläufig", str(ui.right.mock_calls))
        self.assertIn("USD · Amtlich vorläufig · GDP", str(ui.caption.mock_calls))

    def test_missing_date_does_not_fill_forward_or_fabricate_score(self):
        records = {**archived("USD", DAY, 0, ("Geldpolitik", "PMI")),
                   **archived("EUR", "2026-10-30", 3)}
        ui = screen()
        with patch.object(analysis, "load_public_history", return_value=public_history(records, NOW)):
            analysis.render_history_comparison(ui, "USD", "EUR")
        self.assertEqual(ui.left.metric.call_args.args[1], "N/A")
        self.assertIn("Archiv am 02.11.2026", ui.left.metric.call_args.args[0])
        self.assertIn("unter 50 %", str(ui.left.caption.mock_calls))
        self.assertIsNone(ui.left.metric.call_args.kwargs["delta"])
        ui.right.metric.assert_not_called()
        ui.right.info.assert_called_once()

    def test_pair_gap_distinguishes_matching_batches_from_unrelated_scores(self):
        self.assertIn("fehlen", analysis.pair_history_gap([]))
        rows = public_history({**archived("USD", DAY), **archived("EUR", DAY, 0,
                               ("Geldpolitik", "PMI"))}, NOW)[0]
        self.assertEqual(len(rows), 2)
        original = deepcopy(rows)
        reason = analysis.pair_history_gap(rows)
        self.assertIn("PMI", reason)
        self.assertNotIn("Geldpolitik", reason)
        self.assertIn("100 %", reason)
        self.assertNotIn(PRIVATE, reason)
        self.assertEqual(rows, original)
        complete = [(key, dict(row, core_score=0, data_quality=100, missing_factors=[]))
                    for key, row in rows]
        self.assertIn("Einstiegskurs", analysis.pair_history_gap(complete))
        self.assertIn("nie zwei", analysis.pair_history_gap(complete[:1] * 2))
        complete[1][1]["collector_completed_at"] = "2026-11-02T18:17:00+00:00"
        self.assertIn("nie zwei", analysis.pair_history_gap(complete))

    def test_actual_streamlit_selectbox_can_move_between_archived_dates(self):
        from streamlit.testing.v1 import AppTest
        records = {**archived("USD", DAY, 0), **archived("USD", "2026-10-30", -1),
                   **archived("EUR", DAY, 0), **archived("EUR", "2026-10-30", 2)}
        source = ("import streamlit as st\nfrom history_analysis import render_history_comparison, render_forward_status\n"
                  "render_history_comparison(st, 'USD', 'EUR')\nrender_forward_status(st, 'USD', 'EUR')")
        with patch.object(analysis, "load_public_history", return_value=public_history(records, NOW)):
            app = AppTest.from_string(source).run()
            self.assertFalse(app.exception)
            self.assertEqual([m.delta for m in app.metric], ["+1,00 Punkte", "-2,00 Punkte"])
            app.selectbox[0].set_value("2026-10-30").run()
            self.assertFalse(app.exception)
            self.assertEqual([m.delta for m in app.metric], ["", ""])
            self.assertEqual([m.value for m in app.metric], ["-1,00", "+2,00"])
            self.assertFalse(app.get("download_button"))

    def test_forward_status_filters_order_and_separates_horizons_zero_and_neutral(self):
        partial = pair(completed=False)
        partial["outcomes"]["1"].update(exit_price=100, exit_date="2026-11-03",
                                        return_pct=0, directional_return_pct=0, status="NEUTRAL")
        # Synthetic future release applies only to these test records.
        with patch("signal_history.publication_hold", return_value=None):
            rows = [public_history({PAIR: example}, NOW)[1][0] for example in (partial, pair(), pair(0))]
        rows.append({**rows[1], "FX-Paar": "USD/EUR"})
        ui = screen()
        with patch.object(analysis, "load_public_history", return_value=([], rows, {})):
            analysis.render_forward_status(ui, "EUR", "USD")
        self.assertIn("3 Aufzeichnungen, davon 1 neutral", str(ui.caption.call_args_list))
        self.assertIn("1 vollständig erfasst · 1 noch offen", str(ui.write.call_args))
        self.assertIn("2 ausgewertet · 0 offen", ui.left.write.call_args_list[0].args[0])
        self.assertIn("1 ausgewertet · 1 offen", ui.left.write.call_args_list[1].args[0])
        self.assertEqual(len(ui.right.write.call_args_list), 3)
        self.assertNotIn(PRIVATE, str(ui.mock_calls))

    def test_archive_exclusions_are_not_attributed_to_selected_pair(self):
        records = {**archived("USD", DAY), PAIR: {**pair(), "outcome_status": "INVALID",
                                                  "outcome_error": "INVALID_ENTRY_PRICE"}}
        ui = screen()
        with patch.object(analysis, "load_public_history", return_value=public_history(records, NOW)):
            analysis.render_forward_status(ui, "USD", "JPY")
        self.assertIn("USD/JPY", str(ui.info.call_args))
        self.assertIn("gesamten Archiv", str(ui.caption.call_args))
        self.assertIn("Fehlend PMI", str(ui.caption.call_args_list))
        ui.columns.assert_not_called()

    def test_neutral_only_and_empty_history(self):
        with patch("signal_history.publication_hold", return_value=None):
            history = public_history({PAIR: pair(direction=0)}, NOW)
        ui = screen()
        with patch.object(analysis, "load_public_history", return_value=history):
            analysis.render_forward_status(ui, "EUR", "USD")
            self.assertIn("neutrale", str(ui.info.call_args))
            analysis.render_history_comparison(ui, "EUR", "USD")
            self.assertIn("fehlen", str(ui.info.call_args))
        ui.columns.assert_not_called()

    def test_invalid_selection_and_file_failure_do_not_echo_content(self):
        for render in (analysis.render_history_comparison, analysis.render_forward_status):
            ui = screen()
            with patch.object(analysis, "load_public_history", side_effect=ValueError(PRIVATE)) as load:
                render(ui, PRIVATE, "USD")
                render(ui, "EUR", "EUR")
                load.assert_not_called()
                render(ui, "EUR", "USD")
            self.assertNotIn(PRIVATE, str(ui.mock_calls))
            ui.warning.assert_called_once()
            ui.columns.assert_not_called()
