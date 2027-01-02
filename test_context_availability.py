"""Offline status and precision checks with synthetic collector responses."""
import json
from copy import deepcopy
from datetime import datetime, timedelta
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch

import economic_surprise_panel as surprise
import mof_context_panel as mof
import niche_context
import niche_context_panel as niche
from research_clock import stamp, status_attempt
import research_panel
import test_mof_context as jp
import test_niche_context as fx
from test_research_panel import FakeStreamlit


class ResearchClockTests(TestCase):
    def test_fractional_seconds_keep_exact_time_for_all_supported_precisions(self):
        for size in range(1, 7):
            digits = "123456"[:size]
            expected = fx.NOW.replace(microsecond=int(digits.ljust(6, "0")))
            utc = f"2026-09-22T22:30:00.{digits}Z"
            local = f"2026-09-23T00:30:00.{digits}+02:00"
            with self.subTest(digits=digits):
                self.assertEqual(stamp(utc), expected)
                self.assertEqual(stamp(local), expected)
                status = dict(status="success", last_attempt_at=utc, last_success_at=local)
                self.assertEqual(status_attempt(status, expected), expected)
                with self.assertRaises(ValueError):
                    status_attempt(status, expected - timedelta(microseconds=1))

    def test_no_truncation_or_normalization_of_invalid_fraction_and_offset(self):
        for suffix in (".Z", ".0000001Z", ".1Z ", ".1-00:00", ".1+00:60", ".12-14:01",
                       ".1", ".1e-2Z", ",1Z", ".１２Z", ".1.2Z"):
            with self.subTest(suffix=suffix), self.assertRaises(ValueError):
                stamp("2026-09-22T22:30:00" + suffix)


class StatcanTests(TestCase):
    def test_integer_count_with_actual_zero_but_no_subunit_rounding(self):
        body = json.dumps(fx.STATCAN)
        for token in ("0", "0.0", "0e0", "123", "123.00"):
            raw = body.replace("16070458.0", token, 1).encode()
            result = niche_context.parse_statcan(raw, fx.NOW.isoformat())
            self.assertEqual(result["observations"][0]["value"], float(token))
            json.dumps(result, allow_nan=False)
        for token in ("false", "null", "-1", "0.4", "1.5", "1e-500",
                      "1.00000000000000001", "10000000000", "1e400"):
            raw = body.replace("16070458.0", token, 1).encode()
            with self.subTest(token=token), self.assertRaises(ValueError):
                niche_context.parse_statcan(raw, fx.NOW.isoformat())

    def test_wrong_units_precision_or_status_fail_in_data_and_metadata(self):
        for field, value in (("decimals", False), ("decimals", 1), ("scalarFactorCode", 0),
                             ("frequencyCode", 3), ("statusCode", False)):
            body = deepcopy(fx.STATCAN)
            body[0]["object"]["vectorDataPoint"][-1][field] = value
            with self.subTest(field=field), self.assertRaises(ValueError):
                niche_context.parse_statcan(json.dumps(body).encode(), fx.NOW.isoformat())
        for field, value in (("memberUomCode", 0), ("decimals", False), ("decimals", 1),
                             ("scalarFactorCode", 1), ("responseStatusCode", False)):
            body = deepcopy(fx.STATCAN_INFO)
            body[0]["object"][field] = value
            with self.subTest(field=field), self.assertRaises(ValueError):
                niche_context.parse_statcan_info(json.dumps(body).encode())

    def test_cache_applies_source_precision_and_month_sequence(self):
        artifact = niche_context.fetch(session=fx.Session(), now=fx.NOW)
        for edit in (lambda rows: rows.pop(0),
                     lambda rows: rows[0].update(period="2024-01-01"),
                     lambda rows: rows[2].update(period="2025-07-02"),
                     lambda rows: rows[-1].update(value=0.1),
                     lambda rows: rows[-1].update(value=-1),
                     lambda rows: rows[-1].update(value=False)):
            copy = deepcopy(artifact)
            edit(copy["statcan_energy"]["observations"])
            with self.assertRaises(ValueError):
                niche_context.validate_artifact(copy, now=fx.NOW)

    def test_actual_zero_rendered_and_fractional_refresh_never_published(self):
        with TemporaryDirectory() as directory:
            data = deepcopy(fx.STATCAN)
            data[0]["object"]["vectorDataPoint"][-1]["value"] = 0.0
            first = fx.collect(directory, now=fx.NOW, session=fx.Session(energy=data))
            self.assertEqual(first["status"], "success")
            ui = FakeStreamlit()
            with patch.object(niche, "datetime", wraps=datetime) as clock:
                clock.now.return_value = fx.NOW
                niche.render_niche_context(ui, directory)
            self.assertIn("0 Tsd. CAD", str(ui.messages))
            data[0]["object"]["vectorDataPoint"][-1]["value"] = 0.4
            later = fx.NOW + timedelta(days=1)
            failed = fx.collect(directory, now=later, session=fx.Session(energy=data))
            self.assertEqual(failed["status"], "failed")
            self.assertEqual(failed["archive_event_count"], first["archive_event_count"])
            ui = FakeStreamlit()
            with patch.object(niche, "datetime", wraps=datetime) as clock:
                clock.now.return_value = later
                niche.render_niche_context(ui, directory)
            self.assertIn("StatCan-Daten", str(ui.messages))
            self.assertIn("Datenprüfung", str(ui.messages))
            self.assertNotIn("Tsd. CAD", str(ui.messages))


class ResearchAvailabilityTests(TestCase):
    def test_expiry_during_read_and_clock_rollback_hide_values(self):
        for panel, fixture, ttl, text in (
                (niche, fx, timedelta(hours=48), "48 Stunden"),
                (mof, jp, timedelta(days=7), "sieben Tage")):
            with self.subTest(panel=panel.__name__), TemporaryDirectory() as directory:
                fixture.collect(directory, now=fixture.NOW, session=fixture.Session())
                last = fixture.NOW + ttl
                self.assertTrue(panel.load_context(directory, now=last))
                for completed in (last + timedelta(microseconds=1), fixture.NOW):
                    with patch.object(panel, "datetime", wraps=datetime) as clock:
                        clock.now.side_effect = (last, completed)
                        ui = FakeStreamlit()
                        render = mof.render_mof_context if panel is mof else niche.render_niche_context
                        render(ui, directory)
                    self.assertNotIn("write", [name for name, _ in ui.messages])
                    self.assertIn(text if completed > last else "Prüfzeit", str(ui.messages))

    def test_context_failure_missing_or_corrupt_evidence_explained_without_leaks(self):
        for panel, fixture, render in ((mof, jp, mof.render_mof_context),
                                       (niche, fx, niche.render_niche_context)):
            with self.subTest(panel=panel.__name__), TemporaryDirectory() as directory:
                ui = FakeStreamlit()
                render(ui, directory)
                self.assertIn("Abrufnachweis", str(ui.messages))
                fixture.collect(directory, now=fixture.NOW, session=fixture.Session(fail=True))
                ui = FakeStreamlit()
                render(ui, directory)
                self.assertIn("Anfrage", str(ui.messages))
                self.assertNotIn("secret-bearing", str(ui.messages))
                Path(directory, panel.STATUS_NAME).write_text("PRIVATE_MALFORMED")
                ui = FakeStreamlit()
                render(ui, directory)
                self.assertIn("Archiv", str(ui.messages))
                self.assertNotIn("PRIVATE_MALFORMED", str(ui.messages))
                self.assertNotIn("write", [name for name, _ in ui.messages])

    def test_source_age_can_block_a_recent_mof_refresh(self):
        with TemporaryDirectory() as directory:
            later = jp.NOW + timedelta(days=22)
            jp.collect(directory, now=later, session=jp.Session())
            ui = FakeStreamlit()
            with patch.object(mof, "datetime", wraps=datetime) as clock:
                clock.now.return_value = later
                mof.render_mof_context(ui, directory)
            self.assertIn("21 Tage", str(ui.messages))
            self.assertNotIn("write", [name for name, _ in ui.messages])

    def test_collection_success_with_boolean_count_or_failure_code_is_not_trusted(self):
        with TemporaryDirectory() as directory:
            status = fx.collect(directory, now=fx.NOW, session=fx.Session())
            for bad in (dict(archive_event_count=True), dict(error_code="NICHE_REQUEST_FAILED")):
                Path(directory, fx.STATUS_NAME).write_text(json.dumps({**status, **bad}))
                with self.assertRaises(ValueError):
                    niche.load_context(directory, now=fx.NOW)

    def test_bis_attempt_failure_reasons_are_fixed_and_sanitized(self):
        with TemporaryDirectory() as directory:
            for reason, note in (("BIS_REQUEST_FAILED", "Anfrage an die BIS"),
                                 ("BIS_RESPONSE_INVALID", "BIS-Antwort"),
                                 ("RESEARCH_ARCHIVE_INVALID", "BIS-Archivs"),
                                 ("PRIVATE_UNKNOWN", "fehlgeschlagen")):
                status = dict(schema="bis-research-collection-v1", mode="research_only",
                              core_eligible=False, status="failed", last_attempt_at=fx.NOW.isoformat(),
                              error_code=reason)
                Path(directory, "status.json").write_text(json.dumps(status))
                ui = FakeStreamlit()
                research_panel.render_research_panel(ui, Path(directory, "bis_nz_policy.json"))
                self.assertEqual(ui.metrics, [])
                self.assertIn(note, str(ui.messages))
                self.assertNotIn("PRIVATE_UNKNOWN", str(ui.messages))


class SurpriseAvailabilityTests(TestCase):
    def test_nonzero_values_are_not_formatted_as_a_neutral_result(self):
        self.assertEqual(surprise._standardized({"z": 0.0001}), "+0.0001 σ")
        self.assertEqual(surprise._standardized({"z": -0.003}), "-0.003 σ")
        self.assertEqual(surprise._standardized({"z": -0.0}), "+0.00 σ")
        self.assertNotEqual(surprise._display_number(0.00001, 4), "0.0000")
        self.assertEqual(surprise._display_number(0.10000000000000009, 4, signed=True), "+0.1000")

    def test_genuine_zero_is_distinct_from_short_history_and_zero_variance(self):
        self.assertEqual(surprise._standardized({"z": 0.0}), "+0.00 σ")
        self.assertIn("0 von 12", surprise._standardized({"z": None, "baseline_count": 0}))
        self.assertIn("Keine Streuung", surprise._standardized({"z": None, "baseline_count": 12}))

    def test_group_gap_mentions_the_actual_condition(self):
        note = lambda total, valid: surprise._coverage_note(
            {"recorded_groups": total, "standardized_groups": valid})
        self.assertIn("Kein Erstwert", note(0, 0))
        self.assertNotIn("0/0", note(0, 0))
        self.assertIn("Mindestens 3", note(2, 2))
        self.assertIn("Streuung", note(4, 3))
        self.assertNotIn("Streuung", note(4, 4))
