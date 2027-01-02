"""Exact-date, descriptive comparisons. No source requests or score changes."""
from copy import deepcopy
from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import MagicMock, patch

import live_data
import yield_panel


NOW = datetime(2026, 12, 16, 18, tzinfo=timezone.utc)
WEEK = NOW - timedelta(days=7)
MONTH = NOW - timedelta(days=30)


def factor(code="USD", value=3.0):
    return {"Faktor": "Geldpolitik", "Währung": code, "Wert": value, "Status": "Verfügbar",
            "Veröffentlichungsstatus": "Geprüft", "Letzter Abruf": "Siehe Prüfzeit",
            "Quelle": "US Treasury" if code == "USD" else "Japan MOF 2Y constant maturity",
            "Referenzperiode": NOW.date().isoformat(), "Erfolgreich geprüft": NOW.isoformat(),
            "5Y (%)": 3.0, "10Y (%)": 3.2}


def history(weekly, monthly, code="USD"):
    return {(code, WEEK.date()): (weekly, WEEK), (code, MONTH.date()): (monthly, MONTH)}


class YieldDirectionTests(TestCase):
    def test_japan_expected_session_respects_0930_tokyo_and_year_end(self):
        note = yield_panel._japan_timing_note
        last = datetime(2026, 12, 25).date()
        january = datetime(2027, 1, 4, 0, 30, tzinfo=timezone.utc)
        self.assertIn("29.12.2026", note(last, january - timedelta(microseconds=1)))
        self.assertIn("30.12.2026", note(last, january))
        self.assertIn("30.12.2026", note(last, january.astimezone(timezone(timedelta(hours=-5)))))
        self.assertFalse(note(datetime(2026, 12, 30).date(), january))
        for observed, checked in ((None, january), (last, None), (last, january.replace(tzinfo=None)),
                                  (last, january.replace(year=2028)), (last, NOW),
                                  (datetime(2027, 1, 1).date(), january)):
            self.assertFalse(note(observed, checked))

    def test_japan_schedule_only_explains_a_checked_unchanged_source(self):
        check = datetime(2027, 1, 2, 14, 31, tzinfo=timezone.utc)
        row = factor("JPY")
        row.update({"Referenzperiode": "2026-12-25", "Erfolgreich geprüft": check.isoformat()})
        record = {"checked_at": check.isoformat(), "observation": {
            "date": row["Referenzperiode"], "yield_2y": row["Wert"], "source": row["Quelle"]}}
        batch = {"currencies": {"JPY": {"Geldpolitik": record}}}
        bonds = live_data.bond_table([row])
        yield_panel.prepare(bonds, [row], check)
        self.assertNotIn("Zeitplan", bonds[0]["Datenhinweis"])
        with patch.object(live_data, "eligible", return_value=(True, "")):
            yield_panel.prepare(bonds, [row], check, batch=batch)
            self.assertIn("29.12.2026", bonds[0]["Datenhinweis"])
            self.assertIn("nicht bestätigt", bonds[0]["Datenhinweis"])
            self.assertEqual(bonds[0]["Beobachtungstag"], "2026-12-25")
            record["last_error"] = "SOURCE_UNAVAILABLE"
            yield_panel.prepare(bonds, [row], check, batch=batch)
            self.assertNotIn("Zeitplan", bonds[0]["Datenhinweis"])
            record.pop("last_error")
            record["checked_at"] = NOW.isoformat()
            yield_panel.prepare(bonds, [row], check, batch=batch)
            self.assertNotIn("Zeitplan", bonds[0]["Datenhinweis"])
            self.assertEqual(bonds[0]["2Y Rendite"], "N/A")

    def test_partial_rollout_without_current_reader_suppresses_uncheckable_quotes(self):
        row = factor()
        bonds = live_data.bond_table([row])
        curves = yield_panel.prepare(bonds, [row], NOW)
        self.assertIn("USD", curves)
        old = SimpleNamespace(_RENDER_INPUT=live_data._RENDER_INPUT, now_utc=live_data.now_utc)
        with patch.dict("sys.modules", live_data=old):
            yield_panel.recheck_live(bonds, curves)
            self.assertFalse(curves)
            self.assertEqual(bonds[0]["2Y Rendite"], "N/A")
            fresh_bonds = live_data.bond_table([row])
            self.assertFalse(yield_panel.prepare_live(fresh_bonds, [row]))
            self.assertEqual(fresh_bonds[0]["2Y Rendite"], "N/A")
            self.assertIn("neu laden", fresh_bonds[0]["Datenhinweis"])
            ui = MagicMock()
            yield_panel._render_archive(ui, curves)
            ui.expander.assert_not_called()

    def test_new_year_gap_names_the_correct_market(self):
        closed = datetime(2027, 1, 1, tzinfo=timezone.utc).date()
        self.assertIn("USA", yield_panel._gap_reason("USD", closed, NOW, {}))
        self.assertIn("Japanischer", yield_panel._gap_reason("JPY", closed, NOW, {}))
        self.assertNotIn("Japanischer", yield_panel._gap_reason("EUR", closed, NOW, {}))

    def test_exact_week_and_calendar_month_without_a_forecast(self):
        for weekly, monthly, label in (
                (2.99, 2.98, "Über beiden Vergleichswerten"),
                (3.01, 3.02, "Unter beiden Vergleichswerten"),
                (3.0, 3.0, "Beide unverändert"),
                (3.0, 2.9, "Uneinheitlich"),
                (3.1, 2.9, "Uneinheitlich")):
            with self.subTest(weekly=weekly, monthly=monthly):
                row = factor()
                points = history(weekly, monthly)
                saved = deepcopy((row, points))
                bonds = live_data.bond_table([row])
                yield_panel.prepare(bonds, [row], NOW, points=points)
                self.assertEqual((row, points), saved)
                self.assertEqual(bonds[0]["Trend (2Y)"], label)
                self.assertEqual(bonds[0]["Vergleichstag 1W"], "2026-12-09")
                self.assertEqual(bonds[0]["Vergleichstag 1M"], "2026-11-16")
                if weekly == 3.0:
                    self.assertEqual(bonds[0]["Veränderung 1W (2Y)"], "0 BP")

    def test_japanese_precision_negative_yields_and_actual_zero(self):
        row = factor("JPY", 0.0)
        points = history(-0.001, -0.003, "JPY")
        bonds = live_data.bond_table([row], points)
        yield_panel.prepare(bonds, [row], NOW, points=points)
        self.assertEqual(bonds[0]["2Y Rendite"], "0,000 %")
        self.assertEqual(bonds[0]["Veränderung 1W (2Y)"], "+0,1 BP")
        self.assertEqual(bonds[0]["Trend (2Y)"], "Über beiden Vergleichswerten")

    def test_missing_late_or_invalid_comparison_revokes_previously_visible_direction(self):
        row = factor()
        points = history(2.99, 2.98)
        for bad in (None, (False, MONTH), (2.981, MONTH), (2.98, NOW + timedelta(seconds=1))):
            with self.subTest(bad=bad):
                bonds = live_data.bond_table([row], points)
                yield_panel.prepare(bonds, [row], NOW, points=points)
                self.assertNotEqual(bonds[0]["Trend (2Y)"], "N/A")
                changed = dict(points)
                changed[("USD", MONTH.date())] = bad
                changed[("USD", MONTH.date() + timedelta(days=1))] = (2.98, MONTH + timedelta(days=1))
                yield_panel.prepare(bonds, [row], NOW, points=changed)
                self.assertEqual(bonds[0]["Trend (2Y)"], "N/A")
                self.assertEqual(bonds[0]["Veränderung 1M (2Y)"], "N/A")
                self.assertEqual(bonds[0]["Vergleichstag 1M"], "—")
                self.assertEqual(bonds[0]["Veränderung 1W (2Y)"], "+1 BP")
                self.assertIn("1M offen", bonds[0]["Datenhinweis"])
                yield_panel.prepare(bonds, [row], NOW)
                self.assertEqual(bonds[0]["Veränderung 1W (2Y)"], "N/A")

    def test_changed_two_year_quote_cannot_survive_failed_refresh(self):
        row = factor()
        points = history(2.99, 2.98)
        bonds = live_data.bond_table([row], points)
        yield_panel.prepare(bonds, [row], NOW, points=points)
        row["Letzter Abruf"] = "Fehlgeschlagen; letzter geprüfter Wert"
        row["Wert"] = 3.01
        self.assertFalse(yield_panel.prepare(bonds, [row], NOW, points=points))
        for field in ("2Y Rendite", "5Y Rendite", "10Y Rendite", "Trend (2Y)",
                      "Veränderung 1W (2Y)", "Veränderung 1M (2Y)"):
            self.assertEqual(bonds[0][field], "N/A")
        self.assertIn("widerspricht", bonds[0]["Datenhinweis"])

    def test_unrepresentable_amount_cannot_produce_a_zero_or_slope(self):
        row = factor(value=0.001)
        bonds = live_data.bond_table([row])
        self.assertFalse(yield_panel.prepare(bonds, [row], NOW))
        self.assertEqual(bonds[0]["2Y Rendite"], "N/A")
        row = factor()
        row["5Y (%)"] = 0.001
        bonds = live_data.bond_table([row])
        self.assertFalse(yield_panel.prepare(bonds, [row], NOW))
        self.assertEqual(bonds[0]["5Y Rendite"], "N/A")
        self.assertIn("5Y für diesen Handelstag", bonds[0]["Datenhinweis"])
        self.assertEqual(bonds[0]["5Y minus 2Y"], "N/A")
        self.assertEqual(bonds[0]["10Y minus 2Y"], "+20 BP")

    def test_live_deadline_clears_the_direction_and_both_comparisons(self):
        row = factor()
        points = history(2.99, 2.98)
        bonds = live_data.bond_table([row], points)
        curves = yield_panel.prepare(bonds, [row], NOW, points=points)
        self.assertIn("USD", curves)
        with patch.object(live_data, "eligible", return_value=(False, "")):
            yield_panel.recheck_live(bonds, curves)
        self.assertEqual(curves, {})
        for field in ("Trend (2Y)", "Veränderung 1W (2Y)", "Veränderung 1M (2Y)"):
            self.assertEqual(bonds[0][field], "N/A")


class ArchivedCurveTests(TestCase):
    """Only dated, complete, internally consistent historical observations qualify."""

    def setUp(self):
        from official_yields import JAPAN_MOF_CURRENT_URL, TREASURY_SOURCE, TREASURY_XML_URL
        from test_signal_history import currency

        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = Path(tmp.name) / "live_signals.json"
        self.records, self.keys = {}, {}
        self.batch = dict(model_version=live_data.MODEL, status="PARTIAL", currencies={},
                          last_attempt_at=NOW.isoformat(), completed_at=NOW.isoformat(),
                          _treasury_not_found=True)
        for code in ("USD", "JPY"):
            day = WEEK.date().isoformat()
            key = self.keys[code] = f"CURR_{code}_{day}_{live_data.MODEL}"
            raw = self.records[key] = currency(tuple(f for f in live_data.FACTORS if f != "Geldpolitik"))
            raw.update(currency=code, date=day, collector_completed_at=WEEK.isoformat(),
                       eligibility_checked_at=(WEEK + timedelta(seconds=1)).isoformat(),
                       factor_checked_at={"Geldpolitik": WEEK.isoformat()})
            obs = raw["observations"]["Geldpolitik"]
            obs.pop("url")
            obs.update(date=day, curve_date=day, frequency="daily", unit="percent per annum",
                       needs_hourly_check=True, policy_verified_at=WEEK.isoformat(),
                       next_due_at=(WEEK + timedelta(hours=1)).isoformat(),
                       policy_rate=3.0, yield_2y=3.0, yield_5y=3.2, yield_10y=3.4)
            row = dict(validation="UNVERIFIED", score=None, last_attempt_at=NOW.isoformat(),
                       release_frontier=live_data._yield_frontier(code, day, NOW))
            if code == "USD":
                obs.update(source=TREASURY_SOURCE, series_id="BC_2YEAR (FRED equivalent DGS2)",
                           source_url=TREASURY_XML_URL + "?data=daily_treasury_yield_curve",
                           yield_5y_id="BC_5YEAR", yield_10y_id="BC_10YEAR")
                row.update(reason=live_data._TREASURY_UNVERIFIED,
                           observation={"source": "US Treasury: SOURCE_CONFLICT"},
                           treasury_comparison=live_data._treasury_comparison(obs))
            else:
                obs.update(source="Japan MOF 2Y constant maturity", source_url=JAPAN_MOF_CURRENT_URL,
                           yield_5y_id="5Y", yield_10y_id="10Y", yield_5y=-0.002, yield_10y=0.0)
                row.update(reason="Aktuelle Leitzinsprüfung fehlt",
                           observation={k: obs[k] for k in ("date", "source", "source_url", "frequency", "yield_2y")})
            self.batch["currencies"][code] = {"Geldpolitik": row}
        self.path.write_text(json.dumps(self.records))
        token = live_data._RENDER_INPUT.set(self.batch)
        self.addCleanup(live_data._RENDER_INPUT.reset, token)
        self.addCleanup(yield_panel._archive_projection.cache_clear)
        clock = patch.object(live_data, "now_utc", return_value=NOW)
        clock.start()
        self.addCleanup(clock.stop)
        archive_clock = patch("signal_history.datetime", wraps=datetime)
        archive_clock.start().now.return_value = NOW
        self.addCleanup(archive_clock.stop)

    def test_exact_pinned_day_no_live_chart_or_export_changes(self):
        live = {"EUR": ("2026-12-09", (2.0, 3.0, 4.0))}
        saved = deepcopy((live, self.batch))
        archived = yield_panel._archive_context(live, self.path)
        self.assertEqual(archived["USD"], (WEEK.date(), (3.0, 3.2, 3.4)))
        self.assertEqual(archived["JPY"], (WEEK.date(), (3.0, -0.002, 0.0)))
        self.assertEqual((live, self.batch), saved)
        self.assertEqual(set(yield_panel._archive_context({"USD": live["EUR"]}, self.path)), {"JPY"})
        self.assertEqual(yield_panel._archive_context(archived, self.path), {})
        self.assertEqual(self.path.read_text(), json.dumps(self.records))

    def test_source_dispute_or_missing_proof_cannot_be_filled_from_archive(self):
        for code, change in (
                ("USD", {"treasury_conflict": {"date": WEEK.date().isoformat(), "tenors": [5]}}),
                ("USD", {"observation": {"source": "US Treasury: SOURCE_UNAVAILABLE"}}),
                ("USD", {"observation": {"source": "US Treasury: SOURCE_CONFLICT", "yield_10y": 3.4}}),
                ("USD", {"treasury_comparison": {}}), ("USD", {"validation": "VALID"}),
                ("JPY", {"release_frontier": {}}), ("JPY", {"score": 0.0}),
                ("JPY", {"treasury_comparison": {}}),
                ("JPY", {"last_attempt_at": ""}), ("JPY", {"observation": {}})):
            row = self.batch["currencies"][code]["Geldpolitik"]
            with self.subTest(code=code, field=next(iter(change))), patch.dict(row, change):
                self.assertNotIn(code, yield_panel._archive_context({}, self.path))
        with patch.dict(self.batch, _treasury_not_found=False):
            self.assertNotIn("USD", yield_panel._archive_context({}, self.path))
        with patch.object(live_data, "publication_hold", return_value="held"):
            self.assertFalse(yield_panel._archive_context({}, self.path))
        with patch.object(live_data, "now_utc", return_value=NOW - timedelta(seconds=1)):
            self.assertFalse(yield_panel._archive_context({}, self.path))
        with patch.dict(self.batch["currencies"]["USD"]["Geldpolitik"]) as row:
            row.pop("score")
            self.assertNotIn("USD", yield_panel._archive_context({}, self.path))

    def test_incomplete_or_conflicting_repeat_removes_the_entire_curve(self):
        self.assertIn("JPY", yield_panel._archive_context({}, self.path))
        day = WEEK + timedelta(days=1)
        for change in ({"yield_5y": -0.003}, {"yield_10y": None}, {"yield_10y": False},
                       {"yield_5y_id": "10Y"}, {"source_url": "unverified"},
                       {"treasury_conflict": True}, {"unapproved_field": "ignored by old parser"},
                       {"curve_date": day.date().isoformat()}, {"policy_verified_at": ""},
                       {"yield_2y": None, "yield_5y": None, "yield_10y": None},
                       {"date": day.date().isoformat(), "curve_date": day.date().isoformat(), "yield_5y": None},
                       {"date": None, "curve_date": None}, {"needs_hourly_check": False},
                       {"next_due_at": day.isoformat()}, {"_display_status": "Gesperrt: ungültig"},
                       {"yield_10y": 0.0001}):
            duplicate = deepcopy(self.records[self.keys["JPY"]])
            duplicate.update(date=day.date().isoformat(), collector_completed_at=day.isoformat(),
                             eligibility_checked_at=day.isoformat(), factor_checked_at={"Geldpolitik": day.isoformat()})
            duplicate["observations"]["Geldpolitik"].update(
                policy_verified_at=day.isoformat(), next_due_at=(day + timedelta(hours=1)).isoformat())
            duplicate["observations"]["Geldpolitik"].update(change)
            key = f"CURR_JPY_{day.date().isoformat()}_{live_data.MODEL}"
            with self.subTest(change=change):
                self.path.write_text(json.dumps({**self.records, key: duplicate}))
                self.assertEqual(set(yield_panel._archive_context({}, self.path)), {"USD"})

    def test_identical_size_replacement_and_hold_during_archive_read_revoke_the_quote(self):
        from signal_history import _publication_holds
        self.assertIn("USD", yield_panel._archive_context({}, self.path))
        replacement = self.path.with_suffix(".new")
        self.records[self.keys["USD"]]["observations"]["Geldpolitik"]["yield_5y"] = 3.5
        replacement.write_text(json.dumps(self.records))
        self.assertEqual(replacement.stat().st_size, self.path.stat().st_size)
        replacement.replace(self.path)
        self.assertEqual(set(yield_panel._archive_context({}, self.path)), {"JPY"})
        holds = _publication_holds()
        with patch("signal_history._publication_holds", side_effect=[holds, holds | {("JPY", "Geldpolitik")}]):
            self.assertEqual(yield_panel._archive_context({}, self.path), {})

    def test_independent_comparison_is_required_and_partial_archive_never_fills_another_day(self):
        raw = self.records[self.keys["USD"]]
        raw["observations"]["Geldpolitik"]["yield_5y"] = 3.25
        self.path.write_text(json.dumps(self.records))
        self.assertNotIn("USD", yield_panel._archive_context({}, self.path))
        self.path.unlink()
        self.path.symlink_to("missing")
        self.assertFalse(yield_panel._archive_context({}, self.path))

    def test_archive_is_lazy_separate_and_never_renders_unsanitized_fields(self):
        ui = MagicMock()
        ui.expander.return_value.open = False
        with patch.object(yield_panel, "_archive_context") as read:
            yield_panel.render(ui, {})
            read.assert_not_called()
        ui.expander.return_value.open = True
        with patch.object(yield_panel, "__file__", str(self.path.with_name("yield_panel.py"))):
            yield_panel.render(ui, {})
        self.assertIn("Archiv", ui.expander.call_args.args[0])
        text = " ".join(call.args[0] for call in ui.markdown.call_args_list)
        for token in ("US Treasury", "Japan MOF", "09.12.2026", "0,000 %", "-0,002 %"):
            self.assertIn(token, text)
        self.assertNotIn("INTERNAL_FREE_TEXT", text)
        ui.download_button.assert_not_called()
        ui.plotly_chart.assert_not_called()
