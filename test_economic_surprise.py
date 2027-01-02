"""Offline chronology, persistence, isolation and real Streamlit interaction tests."""
import json
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch

import economic_surprise as es

NOW = datetime(2026, 12, 7, 9, tzinfo=timezone.utc)


def consensus(release, *, indicator="cpi_yoy", value=2.0):
    return dict(currency="USD", indicator=indicator, series_definition="Synthetic series", adjustment="NSA", frequency="monthly",
                period_start=(release.date() - timedelta(days=30)).isoformat(),
                period_end=(release.date() - timedelta(days=2)).isoformat(),
                scheduled_at=release.isoformat(), poll="Test poll synthetic",
                consensus=value, consensus_url="https://example.org/poll")


def add_pair(path, release, error=0.1, *, indicator="cpi_yoy", late=0):
    c = consensus(release, indicator=indicator)
    es.append_event(path, "consensus", c, authorized=True, now=release - timedelta(days=1))
    row_id = es._identity(c)
    es.append_event(path, "first_release", dict(id=row_id, actual=c["consensus"] + error,
                    published_at=release.isoformat(), actual_url="https://example.org/release"),
                    authorized=True, now=release + timedelta(minutes=late))
    return row_id


class SurpriseTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.path = Path(self.tmp.name) / ".economic_surprise_ledger.json"

    def read(self):
        return es.read_ledger(self.path, now=NOW)

    def populated(self, indicator="cpi_yoy", zero=False):
        for i in range(18):
            add_pair(self.path, NOW - timedelta(days=28 * (17 - i) + 1),
                     error=0.0 if zero else ((i % 5) - 2) * 0.1, indicator=indicator)
        return self.read()

    def test_missing_is_empty_not_zero_and_denies_writes_without_operator(self):
        result = es.analyse(self.read(), now=NOW)
        self.assertTrue(all(s["value"] is None for s in result["summaries"]))
        with self.assertRaises(ValueError):
            es.append_event(self.path, "consensus", consensus(NOW + timedelta(days=1)))
        self.assertFalse(self.path.exists())

    def test_timestamp_cutoff_future_release_naive_and_zero_are_distinct(self):
        c = consensus(NOW)
        for at in (NOW, NOW + timedelta(seconds=1)):
            with self.assertRaises(ValueError):
                es.append_event(self.path, "consensus", c, authorized=True, now=at)
        for bad in (None, float("nan"), float("inf"), "0", True):
            with self.assertRaises(ValueError):
                es.append_event(self.path, "consensus", dict(consensus(NOW + timedelta(days=1)), consensus=bad), authorized=True, now=NOW)
        c = consensus(NOW + timedelta(days=1), value=0)
        es.append_event(self.path, "consensus", c, authorized=True, now=NOW)
        row_id = es._identity(c)
        before = self.path.read_bytes()
        for published in (NOW.isoformat(), (NOW + timedelta(days=2)).isoformat(), "2026-12-07T10:00:00"):
            with self.assertRaises(ValueError):
                es.append_event(self.path, "first_release", dict(id=row_id, actual=0, published_at=published,
                                actual_url="https://example.org/release"), authorized=True, now=NOW + timedelta(days=1))
            self.assertEqual(self.path.read_bytes(), before)

    def test_replay_and_schedule_change_cannot_overwrite_frozen_consensus(self):
        c = consensus(NOW + timedelta(days=1))
        es.append_event(self.path, "consensus", c, authorized=True, now=NOW)
        before = self.path.read_bytes()
        for changed in (c, dict(c, consensus=3), dict(c, scheduled_at=(NOW + timedelta(days=2)).isoformat())):
            with self.assertRaises(ValueError):
                es.append_event(self.path, "consensus", changed, authorized=True, now=NOW + timedelta(seconds=1))
            self.assertEqual(self.path.read_bytes(), before)

    def test_revisions_are_kept_without_changing_original_surprise(self):
        release = NOW - timedelta(days=2)
        key = add_pair(self.path, release, error=0)
        es.append_event(self.path, "revision", dict(id=key, actual=8, published_at=(release + timedelta(days=1)).isoformat(),
                        actual_url="https://example.org/revision"), authorized=True, now=NOW)
        row = es.analyse(self.read(), now=NOW)["records"][0]
        self.assertEqual(row["raw"], 0)
        self.assertEqual(row["revision_count"], 1)
        self.assertIsNone(row["z"])
        old = es.analyse(self.read(), now=release + timedelta(hours=1))["records"][0]
        self.assertEqual(old["revisions"], [])
        self.assertEqual(old["revision_count"], 0)
        with self.assertRaises(ValueError):
            es.append_event(self.path, "first_release", dict(id=key, actual=8, published_at=NOW.isoformat(),
                            actual_url="https://example.org/release"), authorized=True, now=NOW)

    def test_duplicates_unknown_fields_corruption_and_atomic_write_failure(self):
        add_pair(self.path, NOW - timedelta(days=1))
        before = self.path.read_bytes()
        with patch.object(es.os, "replace", side_effect=OSError("PRIVATE_ERROR")):
            with self.assertRaises(OSError):
                es.append_event(self.path, "consensus", consensus(NOW + timedelta(days=1)), authorized=True, now=NOW)
        self.assertEqual(before, self.path.read_bytes())
        self.assertEqual(list(self.path.parent.glob(".surprise-*")), [])
        broken = self.read()
        broken["events"][0]["data"]["consensus"] = 9
        for text in ("{", '{"schema":1,"schema":2}', json.dumps(broken), '{"events":[]}'):
            self.path.write_text(text)
            with self.assertRaises(ValueError):
                self.read()

    def test_urls_reject_credentials_queries_and_private_error_echo(self):
        for url in ("http://example.org", "https://user:pass@example.org", "https://example.org/?key=abc",
                    "https://example.org/#token", "https://localhost", "https://example.org/secret/abc",
                    "https://127.0.0.1/", "https://192.168.1.1/", "https://server.local/"):
            with self.assertRaises(ValueError):
                es.append_event(self.path, "consensus", dict(consensus(NOW + timedelta(days=1)), consensus_url=url), authorized=True, now=NOW)
        self.assertFalse(self.path.exists())

    def test_hidden_contacts_and_credentials_do_not_enter_private_journal(self):
        release = NOW + timedelta(days=1)
        for field, value in (("poll", "Demo%2540example.invalid"), ("series_definition", "Bearer demo"),
                             ("poll", "sk-" + "a" * 34),
                             ("consensus_url", "https://example.org/report/qa%2540example.invalid"),
                             ("consensus_url", "https://example.org/access%255Ftoken/sample"),
                             ("consensus_url", "https://example.org/report%3Fkey%3Ddemo"),
                             ("consensus_url", "https://example.org/report%2523private"),
                             ("consensus_url", "https://server.local./report")):
            with self.subTest(field=field), self.assertRaises(ValueError) as caught:
                es.append_event(self.path, "consensus", {**consensus(release), field: value},
                                authorized=True, now=NOW)
            self.assertNotIn(value, str(caught.exception))
            self.assertFalse(self.path.exists())

    def test_invalid_actual_source_leaves_accepted_consensus_unchanged(self):
        c = dict(consensus(NOW), consensus_url="https://example.org/reports/Release%20Notes-2026.pdf")
        es.append_event(self.path, "consensus", c, authorized=True, now=NOW - timedelta(days=1))
        first = self.path.read_bytes()
        with self.assertRaisesRegex(ValueError, "^SURPRISE_SOURCE_INVALID$"):
            es.append_event(self.path, "first_release", dict(id=es._identity(c), actual=0,
                            published_at=NOW.isoformat(), actual_url="https://example.org/r/qa%40example.invalid"),
                            authorized=True, now=NOW)
        self.assertEqual(self.path.read_bytes(), first)

    def test_simultaneous_duplicate_submission_cannot_lose_or_replace_an_event(self):
        from concurrent.futures import ThreadPoolExecutor
        c = consensus(NOW + timedelta(days=1))
        def append_once(_):
            try:
                es.append_event(self.path, "consensus", c, authorized=True, now=NOW)
                return "saved"
            except ValueError:
                return "duplicate"
        with ThreadPoolExecutor(max_workers=2) as pool:
            outcomes = list(pool.map(append_once, range(2)))
        self.assertEqual(sorted(outcomes), ["duplicate", "saved"])
        self.assertEqual(len(self.read()["events"]), 1)

    def test_symlink_and_invalid_mode_never_qualify(self):
        add_pair(self.path, NOW - timedelta(days=1))
        doc = self.read()
        doc["core_eligible"] = True
        with self.assertRaises(ValueError):
            es.analyse(doc, now=NOW)
        target = self.path.with_name("other.json")
        target.write_bytes(self.path.read_bytes())
        self.path.unlink()
        self.path.symlink_to(target)
        with self.assertRaises(ValueError):
            self.read()
        with self.assertRaises(ValueError):
            es.append_event(self.path, "consensus", consensus(NOW + timedelta(days=1)), authorized=True, now=NOW)

    def test_baseline_requires_past_errors_same_definition_and_nonzero_scale(self):
        result = es.analyse(self.populated(), now=NOW)
        rows = result["records"]
        self.assertTrue(all(r["z"] is None for r in rows[:12]))
        self.assertEqual(rows[12]["baseline_count"], 12)
        self.assertIsNotNone(rows[12]["z"])
        self.assertLessEqual(abs(rows[-1]["z"]), 3)
        self.assertIsNotNone(next(s for s in result["summaries"] if s["currency"] == "USD" and s["category"] == "Inflation")["value"])
        self.path.unlink()
        result = es.analyse(self.populated(zero=True), now=NOW)
        self.assertTrue(all(r["z"] is None for r in result["records"]))
        self.assertTrue(all(s["value"] is None for s in result["summaries"]))

    def test_constant_decimal_errors_do_not_create_standardized_surprises(self):
        for currency in es.CURRENCIES:
            path = self.path.with_name(currency + ".json")
            for i in range(18):
                release = NOW - timedelta(days=28 * (17 - i) + 1)
                expected, actual = ((2.0, 2.1), (0.9, 1.0), (-0.3, -0.2))[i % 3]
                c = dict(consensus(release, value=expected), currency=currency)
                es.append_event(path, "consensus", c, authorized=True, now=release - timedelta(days=1))
                es.append_event(path, "first_release", dict(id=es._identity(c), actual=actual,
                                published_at=release.isoformat(), actual_url="https://example.org/release"),
                                authorized=True, now=release)
            result = es.analyse(es.read_ledger(path, now=NOW), now=NOW)
            rows = result["records"]
            self.assertEqual(len(rows), 18)
            self.assertTrue(all(r["raw"] == 0.1 and r["z"] is None for r in rows))
            self.assertTrue(all(r["scale"] == 0.0 for r in rows[12:]))
            self.assertTrue(all(s["value"] is None for s in result["summaries"]))

    def test_journal_rejects_normalized_or_ambiguous_offsets(self):
        for bad in ("+01:60", "+14:01", "-00:00", "+15:00", "+00:00:20"):
            with self.assertRaises(ValueError):
                es._time("2026-12-07T08:00:00" + bad)
        self.assertEqual(es._time("2026-12-07T10:00:00.1+01:00"), NOW.replace(microsecond=100000))
        for bad in ("", NOW.replace(tzinfo=None), False):
            with self.assertRaises(ValueError):
                es._now(bad)

    def test_future_captures_and_late_recorded_history_do_not_enter_past_baseline(self):
        doc = self.populated()
        historical = es.analyse(doc, now=NOW - timedelta(days=29))
        self.assertEqual(len(historical["records"]), 17)
        self.assertEqual(len(historical["pending"]), 0)
        # A previous release entered after the current publication is not known at that publication.
        self.path.unlink()
        release = NOW - timedelta(days=100)
        add_pair(self.path, release, late=2000)
        row = es.analyse(self.read(), now=release + timedelta(hours=1))
        self.assertEqual(row["records"], [])
        self.assertEqual(len(row["pending"]), 1)
        self.assertIsNone(row["pending"][0]["first_release"])

    def test_unemployment_direction_and_expiry_are_separate_from_inflation(self):
        result = es.analyse(self.populated(indicator="unemployment_rate"), now=NOW)
        latest = result["records"][-2]
        self.assertLess(latest["raw"], 0)
        self.assertGreater(latest["z"], 0)
        later = es.analyse(self.read(), now=NOW + timedelta(days=100))
        self.assertTrue(all(s["value"] is None for s in later["summaries"]))

    def test_same_release_group_is_averaged_and_zone_aliases_normalized(self):
        for i in range(18):
            release = NOW - timedelta(days=28 * (17 - i) + 1)
            if i != 17:
                add_pair(self.path, release, error=((i % 5) - 2) * 0.1)
                continue
            headline, core = consensus(release), consensus(release, indicator="core_cpi_yoy")
            for c in (headline, core):
                es.append_event(self.path, "consensus", c, authorized=True, now=release - timedelta(days=1))
            for c in (headline, core):
                # Same instant with a different UTC offset must still be one group.
                time = release.isoformat() if c is headline else release.astimezone(timezone(timedelta(hours=1))).isoformat()
                es.append_event(self.path, "first_release", dict(id=es._identity(c), actual=2.1, published_at=time,
                                actual_url="https://example.org/release"), authorized=True, now=release)
        result = es.analyse(self.read(), now=NOW)
        summary = next(s for s in result["summaries"] if s["currency"] == "USD" and s["category"] == "Inflation")
        self.assertEqual(summary["recorded_groups"], 4)
        self.assertEqual(summary["standardized_groups"], 3)
        self.assertIsNone(summary["value"], "incomplete recorded release group must not silently disappear")

    def test_scale_does_not_mix_poll_frequency_adjustment_or_transform(self):
        self.populated()
        c = consensus(NOW + timedelta(days=2), indicator="gdp_qoq_annualized")
        c["frequency"] = "quarterly"
        es.append_event(self.path, "consensus", c, authorized=True, now=NOW)
        row_id = es._identity(c)
        es.append_event(self.path, "first_release", dict(id=row_id, actual=3,
                        published_at=(NOW + timedelta(days=2)).isoformat(), actual_url="https://example.org/gdp"),
                        authorized=True, now=NOW + timedelta(days=2))
        row = es.analyse(es.read_ledger(self.path, now=NOW + timedelta(days=2)), now=NOW + timedelta(days=2))["records"][-1]
        self.assertEqual(row["baseline_count"], 0)
        self.assertIsNone(row["z"])

    def test_exact_definition_controls_units_and_baseline_identity(self):
        c = consensus(NOW + timedelta(days=1))
        for field, value in (("poll", "Other poll"), ("adjustment", "SA"),
                             ("frequency", "quarterly"), ("series_definition", "Other original series"),
                             ("indicator", "core_cpi_yoy"), ("currency", "EUR")):
            self.assertNotEqual(es._series(c), es._series(dict(c, **{field: value})))
        for changed in (dict(c, unit="basis_points"), dict(c, poll=" "), dict(c, adjustment="UNKNOWN"),
                        dict(c, frequency="daily"), dict(c, period_end="2030-01-01")):
            with self.assertRaises(ValueError):
                es.append_event(self.path, "consensus", changed, authorized=True, now=NOW)
        self.assertFalse(self.path.exists())

    def test_actual_selector_distinguishes_transform_adjustment_and_frequency(self):
        from streamlit.testing.v1 import AppTest
        release = datetime.now(timezone.utc) - timedelta(days=1)
        c = dict(consensus(release, indicator="gdp_qoq"), frequency="quarterly",
                 period_start=f"{release.year - 1}-10-01", period_end=f"{release.year - 1}-12-31")
        series = [c, dict(c, adjustment="SA"), dict(c, frequency="rolling_3_months"),
                  dict(c, indicator="gdp_qoq_annualized")]
        for item in series:
            es.append_event(self.path, "consensus", item, authorized=True, now=release - timedelta(days=1))
        code = ('import streamlit as st\nfrom economic_surprise_panel import render_surprise_research\n'
                f'render_surprise_research(st, {self.tmp.name!r}, True)')
        app = AppTest.from_string(code).run()
        selector = app.selectbox(key="surprise_release_id")
        self.assertEqual(len(set(selector.options)), len(series))
        for item, label in zip(series, selector.options):
            self.assertIn(es.INDICATORS[item["indicator"]][0], label)
            self.assertIn(" · " + item["adjustment"] + " · ", label)
            self.assertIn("vierteljährlich" if item["frequency"] == "quarterly" else "gleitende drei Monate", label)
            self.assertNotIn(item["consensus_url"], label)
        selected = es._identity(series[1])
        selector.select(selected)
        app.number_input(key="surprise_actual_value").set_value(0)
        app.text_input(key="surprise_published").set_value(release.isoformat())
        app.text_input(key="surprise_actual_source").set_value("https://example.org/release")
        app.checkbox(key="surprise_actual_confirm").check()
        next(b for b in app.button if b.label == "Veröffentlichung dokumentieren").click().run()
        self.assertEqual(len(app.exception), 0)
        result = es.analyse(es.read_ledger(self.path))
        self.assertEqual([r["id"] for r in result["records"]], [selected])
        self.assertEqual(len(result["pending"]), 3)

    def test_actual_form_and_populated_chart_render_without_network(self):
        from streamlit.testing.v1 import AppTest
        release = datetime.now(timezone.utc) - timedelta(days=1)
        c = consensus(release)
        es.append_event(self.path, "consensus", c, authorized=True, now=release - timedelta(days=1))
        code = ('import streamlit as st\nfrom economic_surprise_panel import render_surprise_research\n'
                f'render_surprise_research(st, {self.tmp.name!r}, True)')
        app = AppTest.from_string(code).run()
        app.number_input(key="surprise_actual_value").set_value(0)
        app.text_input(key="surprise_published").set_value(release.isoformat())
        app.text_input(key="surprise_actual_source").set_value("https://example.org/release")
        app.checkbox(key="surprise_actual_confirm").check()
        next(b for b in app.button if b.label == "Veröffentlichung dokumentieren").click().run()
        self.assertEqual(len(app.exception), 0)
        result = es.analyse(es.read_ledger(self.path))
        self.assertEqual(result["records"][0]["actual"], 0)
        self.assertEqual(result["records"][0]["raw"], -2)
        self.assertEqual([m.value for m in app.metric], ["N/A"] * 3)
        self.path.unlink()
        self.populated()
        app.run()
        self.assertEqual(len(app.exception), 0)
        chart = app.get("plotly_chart")[0].proto
        layout = json.loads(chart.spec)["layout"]
        self.assertFalse(layout["dragmode"])
        self.assertTrue(layout["xaxis"]["fixedrange"])
        self.assertNotIn("0.10000000000000009", str([m.value for m in app.markdown]))
        self.path.write_text("PRIVATE_BROKEN_LEDGER_DO_NOT_ECHO")
        app.run()
        self.assertEqual(len(app.exception), 0)
        self.assertTrue(app.error)
        self.assertNotIn("PRIVATE_BROKEN", str([m.value for m in app.markdown]))

    def test_operator_only_real_streamlit_panel_and_prospective_form(self):
        from streamlit.testing.v1 import AppTest
        public = AppTest.from_string('import streamlit as st\nfrom economic_surprise_panel import render_surprise_research\n'
                                    f'render_surprise_research(st, {self.tmp.name!r}, False)').run()
        self.assertEqual(len(public.exception), 0)
        self.assertEqual(len(public.metric), 0)
        self.assertEqual(len(public.text_input), 0)
        code = ('import streamlit as st\nfrom economic_surprise_panel import render_surprise_research\n'
                f'render_surprise_research(st, {self.tmp.name!r}, True)')
        app = AppTest.from_string(code).run()
        self.assertEqual(len(app.exception), 0)
        self.assertEqual([m.value for m in app.metric], ["N/A"] * 3)
        future = datetime.now(timezone.utc) + timedelta(days=3)
        values = {"surprise_period_start": (future.date() - timedelta(days=30)).isoformat(),
                  "surprise_period_end": (future.date() - timedelta(days=5)).isoformat(),
                  "surprise_scheduled": future.isoformat(), "surprise_poll": "Synthetic test",
                  "surprise_definition": "Synthetic series",
                  "surprise_consensus_source": "https://example.org/poll"}
        for key, value in values.items():
            app.text_input(key=key).set_value(value)
        app.number_input(key="surprise_consensus_value").set_value(0)
        app.checkbox(key="surprise_consensus_confirm").check()
        next(b for b in app.button if b.label == "Erwartung einfrieren").click().run()
        self.assertEqual(len(app.exception), 0)
        doc = es.read_ledger(self.path)
        self.assertEqual(doc["events"][0]["data"]["consensus"], 0)
        self.assertEqual(len(doc["events"]), 1)
        # Public branch must not even read a private populated journal.
        with patch("economic_surprise_panel.read_ledger", side_effect=AssertionError("PRIVATE_READ")):
            public.run()
        self.assertEqual(len(public.exception), 0)


if __name__ == "__main__":
    unittest.main()
