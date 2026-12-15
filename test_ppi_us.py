"""Synthetic BLS v1 fixtures only. No observation here is market data."""
import unittest

from ppi_us import BLS_SERIES_IDS, parse_us_ppi, parse_us_ppi_variant


MONTH = "2026-01"


def _row(year, period, name, value, latest=False):
    row = {"year": year, "period": period, "periodName": name,
           "value": value, "footnotes": [{}]}
    if latest:
        row["latest"] = "true"
    return row


def _payload():
    series = []
    for sid, value in (("WPSFD4", "100.45"), ("WPUFD4", "105.7"),
                       ("WPSFD49104", "99.85"), ("WPUFD49104", "98.7")):
        rows = [_row("2026", "M01", "January", value, True),
                _row("2025", "M13", "Annual", "200"),
                _row("2025", "M12", "December", "100" if sid.startswith("WPS") else "110"),
                _row("2025", "M01", "January", "100" if sid.startswith("WPU") else "120")]
        series.append({"seriesID": sid, "data": rows})
    return {"status": "REQUEST_SUCCEEDED", "message": [], "Results": {"series": series}}


class PpiTests(unittest.TestCase):
    def test_exact_ids_sorted_by_role_not_response_order(self):
        payload = _payload()
        series = payload["Results"]["series"]
        self.assertEqual(BLS_SERIES_IDS, tuple(s["seriesID"] for s in series))
        series.reverse()
        for item in series:
            item["data"].reverse()
        result = parse_us_ppi(payload, MONTH)
        self.assertEqual(result["period"], MONTH)
        self.assertEqual(result["headline"], {
            "mom_pct": 0.5, "yoy_pct": 5.7, "preliminary": False,
            "mom_series_id": "WPSFD4", "yoy_series_id": "WPUFD4"})
        self.assertEqual(result["core"], {
            "mom_pct": -0.2, "yoy_pct": -1.3, "preliminary": False,
            "mom_series_id": "WPSFD49104", "yoy_series_id": "WPUFD49104"})

    def test_non_january_percent_change_uses_comparison_index(self):
        payload = _payload()
        for item in payload["Results"]["series"]:
            item["data"] = [_row("2026", "M03", "March", "150.00", True),
                            _row("2026", "M02", "February", "125"),
                            _row("2025", "M03", "March", "160")]
        result = parse_us_ppi(payload, "2026-03")
        self.assertEqual(result["headline"]["mom_pct"], 20.0)
        self.assertEqual(result["core"]["yoy_pct"], -6.3)

    def test_preliminary_on_current_or_comparison(self):
        for sid, index in ((0, 0), (0, 2), (1, 0), (1, 3)):
            payload = _payload()
            row = payload["Results"]["series"][sid]["data"][index]
            row["footnotes"] = [{"code": "P", "text": "Preliminary"}]
            result = parse_us_ppi(payload, MONTH)
            self.assertTrue(result["headline"]["preliminary"])
            self.assertFalse(result["core"]["preliminary"])

    def test_documented_v1_wrapper_without_latest_tags_still_checks_maximum(self):
        payload = _payload()
        payload["Results"] = [payload["Results"]]
        for series in payload["Results"][0]["series"]:
            for row in series["data"]:
                row.pop("latest", None)
        self.assertEqual(parse_us_ppi(payload, MONTH), parse_us_ppi(_payload(), MONTH))
        series["data"].append(_row("2026", "M02", "February", "123"))
        with self.assertRaises(ValueError):
            parse_us_ppi(payload, MONTH)

    def test_partial_pairs_do_not_mix_variants(self):
        for missing in range(4):
            payload = _payload()
            payload["Results"]["series"].pop(missing)
            broken, intact = ("headline", "core") if missing < 2 else ("core", "headline")
            with self.assertRaises(ValueError):
                parse_us_ppi(payload, MONTH)
            with self.assertRaises(ValueError):
                parse_us_ppi_variant(payload, MONTH, broken)
            self.assertEqual(set(parse_us_ppi_variant(payload, MONTH, intact)), {"period", intact})
        with self.assertRaises(ValueError):
            parse_us_ppi_variant(_payload(), MONTH, "other")

    def test_unknown_or_duplicate_series_rejected(self):
        for sid in ("WPSFD4", "WPUFD49102", "WPSFD4131", "WPSFD49104 ", None, []):
            payload = _payload()
            payload["Results"]["series"][2]["seriesID"] = sid
            with self.subTest(sid=sid), self.assertRaises(ValueError):
                parse_us_ppi(payload, MONTH)

    def test_stale_newer_duplicate_or_missing_baseline_rejected(self):
        for i in range(4):
            for case in ("stale", "future", "duplicate", "missing", "extra_latest"):
                payload = _payload()
                rows = payload["Results"]["series"][i]["data"]
                if case == "stale":
                    rows.pop(0)
                elif case == "future":
                    rows.append(_row("2026", "M02", "February", "100"))
                elif case == "duplicate":
                    rows.append(rows[2].copy())
                elif case == "missing":
                    rows.pop(3 if i % 2 else 2)
                else:
                    rows[-1]["latest"] = True
                with self.subTest(i=i, case=case), self.assertRaises(ValueError):
                    parse_us_ppi(payload, MONTH)

    def test_bad_release_or_required_month(self):
        for period in (None, "2026-1", "2026-13", "2026-00", "2026-02", "2025-12", 202601):
            with self.subTest(period=period), self.assertRaises(ValueError):
                parse_us_ppi(_payload(), period)
        for payload in (None, [], {}, {**_payload(), "message": ["warning"]},
                        {**_payload(), "status": "REQUEST_FAILED"}, {**_payload(), "Results": []}):
            with self.assertRaises(ValueError):
                parse_us_ppi(payload, MONTH)

    def test_reject_invalid_or_ambiguous_values(self):
        for raw in (0, True, None, "NaN", "inf", "1e9", "0.0", "-1", "100,5", "100%", " 1", "9" * 100):
            payload = _payload()
            payload["Results"]["series"][3]["data"][-1]["value"] = raw
            with self.subTest(raw=raw), self.assertRaises(ValueError):
                parse_us_ppi(payload, MONTH)

    def test_reject_bad_row_identity_or_footnotes(self):
        for changes in ({"periodName": "February"}, {"period": "Q01"}, {"year": 2026},
                        {"latest": 1}, {"latest": "false"}, {"latest": None},
                        {"footnotes": [{"code": "X"}]}, {"footnotes": None}):
            payload = _payload()
            payload["Results"]["series"][1]["data"][0].update(changes)
            with self.subTest(changes=changes), self.assertRaises(ValueError):
                parse_us_ppi(payload, MONTH)


class ResearchDisplayTests(unittest.TestCase):
    def test_schedule_both_sides_and_dst(self):
        from datetime import datetime
        from ppi_us import release_window
        from zoneinfo import ZoneInfo
        self.assertIsNone(release_window(datetime(2026, 12, 16)))
        self.assertIsNone(release_window(datetime.fromisoformat("2027-12-15T13:30:00+00:00")))
        self.assertEqual(release_window(datetime.fromisoformat("2026-12-15T13:29:59+00:00"))[0], "2026-10")
        self.assertEqual(release_window(datetime.fromisoformat("2026-12-15T13:30:00+00:00"))[0], "2026-11")
        window = release_window(datetime.fromisoformat("2027-11-01T10:00:00+00:00"))
        self.assertEqual(window[2].astimezone(ZoneInfo("Europe/Berlin")).strftime("%Y-%m-%d %H:%M"), "2027-11-12 14:30")

    def test_two_visible_rows_expire_together_and_ignore_untrusted_fields(self):
        from datetime import datetime, timedelta
        from ppi_us import display_rows, research_snapshot
        now = datetime.fromisoformat("2027-02-13T14:00:00+00:00")
        payload = _payload()
        for series in payload["Results"]["series"]:
            for row in series["data"]:
                row["year"] = str(int(row["year"]) + 1)
        snap = research_snapshot(payload, now)
        rows = display_rows(snap, now)
        self.assertEqual([x["Index"] for x in rows], ["Headline PPI", "Core PPI"])
        self.assertEqual(rows[1]["Zum Vorjahr (unbereinigt)"], "-1,3 %")
        self.assertEqual(display_rows(snap, now - timedelta(seconds=1)), [])
        self.assertEqual(display_rows(snap, datetime.fromisoformat("2027-03-12T13:30:00+00:00")), [])
        for bad in (dict(source="elsewhere"), dict(retrieved_at="2027-01-27T14:00:00+00:00"),
                    dict(headline=snap["core"]), dict(period="2027-02"), dict(retrieved_at="oops")):
            self.assertEqual(display_rows(dict(snap, **bad), now), [])
        for bad in (True, float("nan"), -100, "private", float("inf")):
            snap["core"]["yoy_pct"] = bad
            self.assertEqual(display_rows(snap, now), [])
        with self.assertRaises(ValueError):
            research_snapshot(payload, datetime.fromisoformat("2026-12-16T13:30:00+00:00"))


if __name__ == "__main__":
    unittest.main()
