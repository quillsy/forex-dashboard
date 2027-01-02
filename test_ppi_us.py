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
                    dict(headline=snap["core"]), dict(period="2027-02"), dict(retrieved_at="oops"),
                    dict(retrieved_at="2027-02-13T14:00:00+00:60")):
            self.assertEqual(display_rows(dict(snap, **bad), now), [])
        for bad in (True, float("nan"), -100, "private", float("inf")):
            snap["core"]["yoy_pct"] = bad
            self.assertEqual(display_rows(snap, now), [])
        with self.assertRaises(ValueError):
            research_snapshot(payload, datetime.fromisoformat("2026-12-16T13:30:00+00:00"))



class NationalPpiTests(unittest.TestCase):
    def setUp(self):
        import collect_ppi as collect
        from datetime import datetime
        self.c = collect
        self.now = datetime.fromisoformat("2026-12-16T01:00:00+00:00")

    def snapshot(self, currency):
        swiss = currency == "CHF"
        snap = dict(period="2026-11" if swiss else "2026-10", retrieved_at=self.now.isoformat(),
                    license="OPEN-BY" if swiss else "OGL-3.0")
        if swiss:
            snap["package"] = "2026-0258"
        for k, sid in zip(("headline", "core"), self.c.SERIES[currency]):
            snap[k] = dict(series=sid, preliminary=not swiss, mom_pct=0.1, yoy_pct=-1.2)
        return snap

    def test_invalid_ppi_times_do_not_start_or_display(self):
        from unittest.mock import Mock
        for currency in self.c.FILES:
            fetch = Mock()
            for bad in (None, '', False, self.now.replace(tzinfo=None)):
                with self.assertRaises(ValueError):
                    self.c.collect(currency, bad, fetch)
                fetch.assert_not_called()
        for currency in ("CHF", "GBP"):
            original = self.snapshot(currency)
            for suffix in ("+00:60", "-00:00", "+15:00"):
                broken = dict(original, retrieved_at="2026-12-16T01:00:00" + suffix)
                self.assertEqual(self.c.rows_for(currency, broken, self.now), [])

    def reserve_uk(self, folder, start):
        c = self.c
        c.save(folder / c.FILES["GBP"], self.snapshot("GBP"))
        book = {k:dict(period="2026-11", started_at=start.isoformat()) for k in c.FILES}
        book["GBP"] = dict(period="2026-10", started_at=self.now.isoformat())
        c.save(folder / c.ATTEMPTS, book)
        self.assertEqual(c.reserve(folder, start), ["GBP"])
        return c.ledger(folder)

    def test_copied_month_without_local_reservation_does_not_fetch(self):
        from pathlib import Path
        from tempfile import TemporaryDirectory
        from shutil import copyfile
        from unittest.mock import Mock
        c = self.c
        start = self.now.replace(hour=7, minute=15)
        with TemporaryDirectory() as original, TemporaryDirectory() as copy:
            self.reserve_uk(Path(original), start)
            for name in (c.ATTEMPTS, c.FILES["GBP"]):
                copyfile(Path(original) / name, Path(copy) / name)
            self.assertEqual(c.reserve(Path(copy), start), [])
            fetch = Mock()
            with self.assertRaises(ValueError):
                c.refresh(Path(copy), "GBP", start, fetch, clock=lambda: start)
            fetch.assert_not_called()

    def test_local_proof_must_match_currency_period_and_start(self):
        from pathlib import Path
        from tempfile import TemporaryDirectory
        from unittest.mock import Mock
        c = self.c
        start = self.now.replace(hour=7, minute=15)
        for bad in ({"currency":"USD"}, {"period":"2026-10"}, {"started_at":self.now.isoformat()}, {"extra":0}):
            with TemporaryDirectory() as d:
                folder = Path(d)
                self.reserve_uk(folder, start)
                pending = c._pending(folder, "GBP")
                c.save(pending, dict(c.read(pending), **bad))
                fetch = Mock()
                with self.assertRaises(ValueError):
                    c.refresh(folder, "GBP", start, fetch, clock=lambda: start)
                fetch.assert_not_called()
                self.assertEqual(c.reserve(folder, start), [])

    def test_reservation_clock_and_completion_boundaries(self):
        from datetime import timedelta
        from pathlib import Path
        from tempfile import TemporaryDirectory
        from unittest.mock import Mock, patch
        c = self.c
        start = self.now.replace(hour=7, minute=15)
        limit = start + timedelta(minutes=15)
        valid = limit - timedelta(microseconds=1)
        with TemporaryDirectory() as d:
            folder = Path(d)
            path = folder / c.FILES["GBP"]
            c.save(path, self.snapshot("GBP"))
            before = path.read_bytes()
            book = {k:dict(period="2026-11", started_at=start.isoformat()) for k in c.FILES}
            book["GBP"]["started_at"] = "2026-12-16T08:15:00+00:60"
            c.save(folder / c.ATTEMPTS, book)
            fetch = Mock(return_value=b"fixture")
            with self.assertRaises(ValueError):
                c.refresh(folder, "GBP", start, fetch)
            fetch.assert_not_called()
            book = self.reserve_uk(folder, start)
            def parsed(*args):
                return dict(self.snapshot("GBP"), period="2026-11", retrieved_at=start.isoformat())
            with patch.object(c, "uk_asset", return_value="workbook"), patch.object(c, "uk_prices", parsed):
                for samples, calls in (([limit], 0), ([start, limit], 0), ([start, valid, limit], 1),
                                       ([start] * 3 + [limit], 1), ([start] * 4 + [limit], 2),
                                       ([start] * 5 + [limit], 2), ([None], 0), ([start, valid, start], 1)):
                    with TemporaryDirectory() as isolated:
                        case = Path(isolated)
                        self.assertEqual(self.reserve_uk(case, start), book)
                        fetch.reset_mock()
                        with self.assertRaises(ValueError):
                            c.refresh(case, "GBP", start, fetch, clock=iter(samples).__next__)
                        self.assertEqual(fetch.call_count, calls)
                        self.assertEqual((case / path.name).read_bytes(), before)
                        self.assertEqual(c.ledger(case), book)
                c.refresh(folder, "GBP", start, fetch, clock=lambda: valid)
                saved = c.read(path)
                self.assertEqual(saved["retrieved_at"], valid.isoformat())
                self.assertFalse(c.rows_for("GBP", saved, start))
                self.assertEqual(len(c.rows_for("GBP", saved, valid)), 2)

    def test_transport_requires_complete_and_matching_response(self):
        from unittest.mock import patch
        c = self.c
        with patch("requests.Session") as session:
            client = session.return_value.__enter__.return_value
            reply = client.request.return_value.__enter__.return_value
            reply.status_code, reply.history, reply.url = 200, [], c.ONS
            reply.iter_content.return_value = [b"a", b"b"]
            for headers in ({"content-range": "bytes 0-1/4"}, {"Content-Length": "3"},
                            {"Content-Length": "1"}, {"Content-Length": "2,2"},
                            {"Transfer-Encoding": "chunked", "Content-Length": "2"}):
                reply.headers = headers
                with self.assertRaises(ValueError):
                    c.request(c.ONS)
            reply.headers = {"Content-Length": "2"}
            self.assertEqual(c.request(c.ONS), b"ab")
            reply.url = c.ONS + "/other"
            with self.assertRaises(ValueError):
                c.request(c.ONS)

    def test_changed_reservation_or_previous_data_prevents_second_fetch(self):
        from pathlib import Path
        from tempfile import TemporaryDirectory
        from unittest.mock import Mock, patch
        from datetime import timedelta
        c = self.c
        start = self.now.replace(hour=7, minute=15)
        for changed in ("book", "data"):
            with TemporaryDirectory() as d:
                folder = Path(d)
                path = folder / c.FILES["GBP"]
                book = self.reserve_uk(folder, start)
                def change(*args, **kwargs):
                    if changed == "book":
                        book["GBP"]["started_at"] = (start + timedelta(seconds=1)).isoformat()
                        c.save(folder / c.ATTEMPTS, book)
                    else:
                        c.save(path, dict(self.snapshot("GBP"), period="2026-11"))
                    return b"fixture"
                fetch = Mock(side_effect=change)
                with patch.object(c, "uk_asset", return_value="workbook"), self.assertRaises(ValueError):
                    c.refresh(folder, "GBP", start, fetch, clock=lambda: start)
                fetch.assert_called_once()
                self.assertEqual(c.ledger(folder), book)
                self.assertEqual(c.read(path)["period"], "2026-11" if changed == "data" else "2026-10")

    def test_contact_uses_only_public_numeric_project_link(self):
        import re
        from unittest.mock import Mock
        from ppi_contact import render_contact
        ui = Mock()
        render_contact(ui)
        body = " ".join(call.args[0] for call in ui.mock_calls)
        self.assertIn("FXMacroResearch/1.0", body)
        self.assertIn("New issue", body)
        self.assertIn("Issues are public", body)
        self.assertNotIn("@", body)
        self.assertEqual(len(re.findall(r"https?://", body)), 1)
        self.assertRegex(body, r"\(https://api[.]github[.]com/repositories/[0-9]+\)")

    def test_expiry_including_daylight_saving(self):
        from datetime import datetime, timedelta
        for code, date in (("GBP", "2026-12-16T07:00:00+00:00"), ("CHF", "2027-01-19T07:30:00+00:00")):
            due = datetime.fromisoformat(date)
            rows = self.c.rows_for(code, self.snapshot(code), due - timedelta(seconds=1))
            self.assertEqual(len(rows), 2)
            self.assertIn("Lizenz", rows[1])
            self.assertFalse(self.c.rows_for(code, self.snapshot(code), due))
        now = datetime.fromisoformat("2027-05-01T10:00:00+00:00")
        self.assertEqual(self.c.window("GBP", now)[1].utcoffset(), timedelta(hours=1))
        self.assertEqual(self.c.window("CHF", now)[1].utcoffset(), timedelta(hours=2))
        self.assertIsNone(self.c.window("CHF", now.replace(year=2028)))

    def test_series_licence_and_dates(self):
        for code in ("GBP", "CHF"):
            snap = self.snapshot(code)
            self.assertEqual(len(self.c.rows_for(code, snap, self.now)), 2)
            for k, v in (("license", ""), ("retrieved_at", None), ("retrieved_at", "2027-01-01T00:00:00Z"),
                         ("period", "2026-09"), ("core", snap["headline"]), ("headline", {})):
                self.assertFalse(self.c.rows_for(code, dict(snap, **{k:v}), self.now))
            for k,v in (("series","9303_2"), ("preliminary",1), ("mom_pct",True), ("yoy_pct",float("nan")),
                        ("mom_pct",1.01), ("yoy_pct",101)):
                bad = dict(snap, core=dict(snap["core"], **{k:v}))
                self.assertFalse(self.c.rows_for(code, bad, self.now))
        self.assertFalse(self.c.rows_for("CHF", dict(snap, package="other"), self.now))

    def test_wrong_licence_or_link_stops_before_asset_download(self):
        import json
        items = []
        for is_sheet, ext in ((True, "xlsx"), (False, "pdf")):
            a = len(items)+1
            items.append(dict(ids=dict(gnp="2026-0258", damId=a),
                description=dict(titles=dict(main=self.c.CH_TITLE if is_sheet else "Produzenten- und Importpreisindex Bericht"),
                    bibliography=dict(period=("1.5.2003" if is_sheet else "1.11.2026")+"-30.11.2026"),
                    categorization=dict(termsOfUse=[dict(id=900004, code="OPEN-BY")], copyrights=[dict(level=1, code="BFS")])),
                bfs=dict(embargo="2026-12-15T07:30:00Z", provisional=False, lifecycleGroup="CURRENT",
                         articleModel=dict(code="TABL" if is_sheet else "MM")),
                links=[dict(rel="master", format=ext, href=self.c.BFS+f"assets/{a}/master")]))
        doc = json.dumps(dict(total=2,data=items))
        self.assertEqual(len(self.c.swiss_assets(json.loads(doc),self.now)),2)
        for old,new in (("OPEN-BY","restricted"),("900004","900005"),("2026-0258","2026-0257"),
                        ("CURRENT","NON_CURRENT"),("assets/2","assets/3"),("07:30","08:30")):
            calls = []
            def fake(url):
                calls.append(url)
                return doc.replace(old,new).encode()
            with self.assertRaises(ValueError):
                self.c.collect("CHF",self.now,fake)
            self.assertEqual(len(calls),1)

    def test_ons_workbook_uses_published_rates_and_rejects_conflicts(self):
        import io
        import openpyxl
        doc = openpyxl.Workbook()
        desc = doc.active
        desc.title = "Description"
        from datetime import datetime
        cover = doc.create_sheet("Cover sheet")
        cover.append(["Released:",datetime(2026,11,18)])
        cover.append(["Next release:",datetime(2026,12,16)])
        table = doc.create_sheet("Index")
        table.append(["Bulletin Period","Data Period","CDID","Index Value","Inflation Rate (1-month)",
                      "Inflation Rate (12-month)","Provisional Marker","Revision Marker","Publication Marker"])
        for sid,cd,sector in (("GB7S",6150333333,"C"), ("GBBV",6150333390,"C_XC10TC12_XC19")):
            desc.append([sid,cd,sector,"Headline - Output"])
            for p,x in (("2025-10",100),("2026-09",100),("2026-10",100.5)):
                table.append(["2026-10",p,sid,x,0.4,0.5,"P",None,None])
        def parse():
            buffer = io.BytesIO()
            doc.save(buffer)
            return self.c.uk_prices(buffer.getvalue(),self.now)
        self.assertEqual(parse()["core"]["mom_pct"],0.4)
        for cell, value in (("E7",0.9),("I7","C"),("G7",None),("A7","2026-09"),("B6","2026-10")):
            original = table[cell].value
            table[cell].value = value
            with self.assertRaises(ValueError):
                parse()
            table[cell].value = original
        cover["B2"] = datetime(2026,12,17)
        with self.assertRaises(ValueError):
            parse()
        cover["B2"] = datetime(2026,12,16)
        desc["D2"]="Headline - Input"
        with self.assertRaises(ValueError):
            parse()

    def test_monthly_attempt_is_reserved_once_and_failure_preserves_rates(self):
        from tempfile import TemporaryDirectory
        from datetime import datetime, timedelta
        from pathlib import Path
        c = self.c
        with TemporaryDirectory() as d:
            folder = Path(d)
            for code in ("USD","CHF"):
                c.save(folder/c.FILES[code],dict(period="2026-11"))
            c.save(folder/c.FILES["GBP"],dict(period="2026-11"))
            c.save(folder/c.ATTEMPTS,{k:dict(period="2026-11",started_at=self.now.replace(hour=9).isoformat()) for k in c.FILES})
            at = datetime.fromisoformat("2027-01-14T13:45:00+00:00")
            self.assertFalse(c.reserve(folder,at-timedelta(seconds=1)))
            self.assertEqual(c.reserve(folder,at),["USD"])
            def fail(*args,**kw):
                raise TimeoutError
            with self.assertRaises(TimeoutError):
                c.refresh(folder,"USD",at,fail,clock=lambda: at)
            self.assertEqual(c.read(folder/c.FILES["USD"]),dict(period="2026-11"))
            self.assertFalse(c.reserve(folder,at+timedelta(days=1)))
            with self.assertRaises(ValueError):
                c.refresh(folder,"USD",at+timedelta(days=1),fail)
            self.assertEqual(c.reserve(folder,at+timedelta(days=5)),["CHF"])

    def test_ons_listing_requires_dates_licence_and_unique_fixed_path(self):
        c = self.c
        now = self.now.replace(hour=9)
        path = ("/file?uri=" + c.ONS.removeprefix("https://www.ons.gov.uk")
                + "/december2008tonovember2026/ppistatisticsnov2026.xlsx")
        anchor = f'<a href="{path}">Workbook</a>'
        html = ('<p><b class="meta__term">Release date:</b> 16 December 2026</p>'
                '<p><b class="meta__term">Next release:</b> 20 January 2027</p>'
                f'<a href="{c.OGL}">Open Government Licence v3.0</a>' + anchor)
        self.assertEqual(c.uk_asset(html, now), "https://www.ons.gov.uk" + path)
        for bad in (html+anchor, html.replace(path, "//example.org"+path),
                    html.replace("nov2026","oct2026"), html.replace("16 December","15 December"),
                    html.replace("20 January","21 January"), html.replace("v3.0","v4.0"),
                    html.replace(c.OGL, "https://example.org/")):
            calls = []
            def fetch(url, **kw):
                calls.append(url)
                return bad
            with self.assertRaises(ValueError):
                c.collect("GBP", now, fetch)
            self.assertEqual(calls, [c.ONS])

    def test_ons_transport_identifies_project_without_credentials_or_redirects(self):
        from unittest.mock import patch
        from urllib.parse import urlparse
        c = self.c
        with patch("requests.Session") as session:
            client = session.return_value.__enter__.return_value
            client.headers = {"Authorization": "discard", "Cookie": "discard"}
            reply = client.request.return_value.__enter__.return_value
            for status in (301, 403, 429, 503):
                reply.status_code = status
                with self.assertRaises(ValueError):
                    c.request(c.ONS)
            self.assertEqual(client.request.call_count,4)
            self.assertIs(client.trust_env,False)
            self.assertEqual(client.headers, {"User-Agent": f"FXMacroResearch/1.0 (FX Dashboard +{c.CONTACT})"})
            self.assertNotIn("@",c.CONTACT)
            self.assertEqual(urlparse(c.CONTACT).query,"embed=true&fx_contact=ppi")
            self.assertFalse(client.request.call_args.kwargs["allow_redirects"])
            reply.status_code = 200
            reply.url, reply.history, reply.headers = c.ONS, [], {}
            reply.iter_content.return_value = [b"a", b"b"]
            with self.assertRaises(ValueError):
                c.request(c.ONS, limit=1)

    def test_gbp_reservation_waits_for_buffer_and_blocks_duplicate_after_failure(self):
        from pathlib import Path
        from tempfile import TemporaryDirectory
        from datetime import timedelta
        c = self.c
        start = self.now.replace(hour=7,minute=15)
        with TemporaryDirectory() as d:
            folder = Path(d)
            old = self.snapshot("GBP")
            c.save(folder/c.FILES["GBP"],old)
            c.save(folder/c.ATTEMPTS,{k:dict(period="2026-10" if k=="GBP" else "2026-11",
                   started_at=self.now.isoformat()) for k in c.FILES})
            self.assertFalse(c.reserve(folder,start-timedelta(seconds=1)))
            self.assertEqual(c.reserve(folder,start),["GBP"])
            with self.assertRaises(ValueError):
                c.refresh(folder,"GBP",start,lambda *a, **k:b"stale",clock=lambda: start)
            from unittest.mock import Mock
            retry = Mock()
            with self.assertRaises(ValueError):
                c.refresh(folder, "GBP", start, retry, clock=lambda: start)
            retry.assert_not_called()
            self.assertEqual(c.read(folder/c.FILES["GBP"]),old)
            self.assertFalse(c.reserve(folder,start+timedelta(days=1)))

    def test_gbp_reservation_reports_missing_or_inconsistent_baseline_only_on_stderr(self):
        from contextlib import redirect_stderr, redirect_stdout
        from datetime import datetime, timedelta
        from io import StringIO
        from pathlib import Path
        from tempfile import TemporaryDirectory
        from unittest.mock import patch

        c = self.c
        start = datetime.fromisoformat("2027-01-20T07:15:00+00:00")
        initial = dict(period="2026-11", started_at="2026-12-16T08:15:00+00:00")
        missing = "PPI_GBP_PREVIOUS_MISSING_OR_UNREADABLE"
        invalid = "PPI_GBP_PREVIOUS_MONTH_INVALID"
        ahead = "PPI_GBP_PREVIOUS_MONTH_AHEAD_OF_LEDGER"
        for raw, expected in (
                (None, missing), ("{", missing), ('{"period":"2026-11","period":"2026-11"}', missing),
                ("[]", invalid), ("{}", invalid), ('{"period":false}', invalid),
                ('{"period":"not-for-output"}', invalid), ('{"period":"2026-00"}', invalid),
                ('{"period":"2026-1"}', invalid), ('{"period":"2026-13"}', invalid),
                ('{"period":"0000-11"}', invalid), ('{"period":"2026-12"}', ahead),
                ('{"period":"2027-01"}', ahead)):
            with self.subTest(expected=expected), TemporaryDirectory() as d:
                folder = Path(d)
                settled = dict(period="2026-12", started_at="2027-01-19T13:45:00+00:00")
                c.save(folder / c.ATTEMPTS, {"GBP": initial, "USD": settled, "CHF": settled})
                if raw is not None:
                    (folder / c.FILES["GBP"]).write_text(raw, encoding="utf-8")
                with redirect_stderr(StringIO()) as err, redirect_stdout(StringIO()) as out, \
                        patch.object(c, "collect") as collect:
                    c.reserve(folder, start - timedelta(microseconds=1))
                    self.assertEqual(err.getvalue(), "")
                    self.assertEqual(c.reserve(folder, start), [])
                    collect.assert_not_called()
                self.assertEqual(out.getvalue(), "")
                self.assertEqual(err.getvalue(), expected + "\n")
                self.assertEqual(c.ledger(folder)["GBP"], initial)
                self.assertFalse(c._pending(folder, "GBP").exists())

    def test_bad_predecessor_skips_one_release_without_disabling_other_currencies(self):
        from contextlib import redirect_stderr, redirect_stdout
        from datetime import datetime
        from io import StringIO
        from pathlib import Path
        from tempfile import TemporaryDirectory

        c = self.c
        at = datetime.fromisoformat("2027-01-20T07:15:00+00:00")
        previous = dict(period="2026-11", started_at="2026-12-16T08:15:00+00:00")
        for currency in c.FILES:
            with self.subTest(currency=currency), TemporaryDirectory() as d:
                root = Path(d)
                c.save(root / c.ATTEMPTS, dict.fromkeys(c.FILES, previous))
                for code, name in c.FILES.items():
                    (root / name).write_text('["INVALID_RECORD"]' if currency == code else '{"period":"2026-11"}')
                with redirect_stderr(StringIO()) as err, redirect_stdout(StringIO()) as out:
                    self.assertCountEqual(c.reserve(root, at), set(c.FILES) - {currency})
                self.assertEqual(out.getvalue(), "")
                self.assertEqual(err.getvalue(), f"PPI_{currency}_PREVIOUS_MONTH_INVALID\n")
                self.assertEqual(c.ledger(root)[currency], previous)
                self.assertFalse(c._pending(root, currency).exists())

    def test_gbp_missing_baseline_does_not_block_other_countries_or_fail_recovery(self):
        from contextlib import redirect_stderr, redirect_stdout
        from datetime import datetime
        from io import StringIO
        from pathlib import Path
        from tempfile import TemporaryDirectory
        from unittest.mock import patch

        c = self.c
        at = datetime.fromisoformat("2027-01-20T07:15:00+00:00")
        initial = dict(period="2026-11", started_at="2026-12-16T08:15:00+00:00")
        with TemporaryDirectory() as d, patch.object(c, "collect") as collect:
            folder = Path(d)
            c.save(folder / c.ATTEMPTS, dict.fromkeys(c.FILES, initial))
            for currency in ("USD", "CHF"):
                c.save(folder / c.FILES[currency], dict(period="2026-11"))
            with redirect_stderr(StringIO()) as err, redirect_stdout(StringIO()) as out:
                self.assertCountEqual(c.reserve(folder, at), ["USD", "CHF"])
            self.assertEqual(out.getvalue(), "")
            self.assertEqual(err.getvalue(), "PPI_GBP_PREVIOUS_MISSING_OR_UNREADABLE\n")
            self.assertEqual(c.ledger(folder)["GBP"], initial)
            self.assertFalse(c._pending(folder, "GBP").exists())
            # November's attempted check failed. The verified October file can still be the prior issue.
            c.save(folder / c.FILES["GBP"], self.snapshot("GBP"))
            with redirect_stderr(StringIO()) as err:
                self.assertEqual(c.reserve(folder, at), ["GBP"])
                self.assertEqual(c.reserve(folder, at), [])
            self.assertEqual(err.getvalue(), "")
            collect.assert_not_called()

    def test_bls_report_conflict_blocks_entire_pair(self):
        from datetime import datetime
        now = datetime.fromisoformat("2027-02-13T14:00:00+00:00")
        payload = _payload()
        for series in payload["Results"]["series"]:
            for row in series["data"]:
                row["year"] = str(int(row["year"])+1)
        html = ('<table><caption>Table 1. Prices [January 2027]</caption>'
                '<tr><th>Unadjusted 12-month percent change</th><th>Seasonally adjusted 1-month percent change</th></tr>')
        for code, annual, monthly in (("4","5.7","0.5"),("49104","-1.3","-0.2")):
            cells = ("Title","FD",code,"",annual,"","","","",monthly)
            html += "<tr>"+"".join("<td>"+x+"</td>" for x in cells)+"</tr>"
        html += "</table>"
        self.assertEqual(self.c.us_prices(payload,html,now)["core"]["mom_pct"],-0.2)
        for k,v in (("49104","49116"),("5.7","5.6"),("January","February"),("Unadjusted","Other")):
            with self.assertRaises(ValueError):
                self.c.us_prices(payload,html.replace(k,v),now)

    def test_new_month_records_full_body_before_post_processing(self):
        from datetime import datetime, timedelta, timezone
        from pathlib import Path
        from tempfile import TemporaryDirectory
        from unittest.mock import patch
        from ppi_export import View
        from test_ppi_exports import sample
        c = self.c
        release = datetime(2027, 1, 20, 7, tzinfo=timezone.utc)
        reserved = release + timedelta(minutes=47)
        for currency in c.FILES:
            with self.subTest(currency=currency), TemporaryDirectory() as area:
                folder = Path(area)
                for name in c.FILES.values():
                    c.save(folder / name, {"period": "2026-11"})
                c.save(folder / c.ATTEMPTS, dict.fromkeys(c.FILES,
                       dict(period="2026-11", started_at="2026-12-16T08:15:00+00:00")))
                self.assertIn(currency, c.reserve(folder, reserved))
                replies = []
                clock = [reserved + timedelta(seconds=1)]

                def fetch(*args, **kwargs):
                    clock[0] += timedelta(seconds=2)
                    replies.append(clock[0])
                    return b"{}"

                def parse(*args):
                    clock[0] += timedelta(seconds=18)
                    sample_data, _ = sample(currency)
                    if currency == "CHF":
                        sample_data["package"] = c.CH_PACKAGES["2027-01-19"]
                    return dict(sample_data, period="2026-12")

                with patch.object(c, "us_prices", parse), patch.object(c, "uk_prices", parse), \
                        patch.object(c, "swiss_prices", parse), patch.object(c, "uk_asset", return_value="book"), \
                        patch.object(c, "swiss_assets", return_value=("book", "note")):
                    c.refresh(folder, currency, clock[0], fetch, clock=lambda: clock[0])
                self.assertEqual(len(replies), 3 if currency == "CHF" else 2)
                path = folder / c.FILES[currency]
                self.assertFalse(View(currency, path, replies[-1]).rows)
                view = View(currency, path, clock[0])
                self.assertEqual(len(view.rows), 2)
                self.assertEqual(view.received, replies[-1])
                self.assertEqual(view.retrieved - view.received, timedelta(seconds=18))
                self.assertNotIn(currency, c.reserve(folder, clock[0]))


if __name__ == "__main__":
    unittest.main()
