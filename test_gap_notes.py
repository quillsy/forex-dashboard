"""Check timestamps and display. No network, historical inputs or source credentials."""
import copy
import csv
from datetime import datetime, timezone
import io
import unittest
from unittest.mock import MagicMock, patch

import live_data as live


class ExpiryNoticeTests(unittest.TestCase):
    def setUp(self):
        from test_live_release_integrity import swiss_record
        self.at = datetime(2026, 12, 7, 10, tzinfo=timezone.utc)
        self.batch = {"completed_at": self.at.isoformat(),
                      "currencies": {"CHF": {"Inflation": swiss_record(self.at)}}}
        self.rows = [{"Währung": "CHF", "Faktor": "Inflation", "Status": "Verfügbar"}]

    def notice(self, when, base="CHF", quote="EUR"):
        return live._expiry_notice(self.batch, self.rows, when, base, quote)

    def test_exact_five_minute_boundary_and_timezone(self):
        from datetime import timedelta
        from zoneinfo import ZoneInfo
        at = self.at + timedelta(minutes=55)
        self.assertIsNone(self.notice(at - timedelta(microseconds=1)))
        before = copy.deepcopy(self.batch)
        msg = self.notice(at)
        self.assertIn("von 1/40 auf 0/40", msg)
        self.assertIn("CHF · Inflation", msg)
        self.assertEqual(self.notice(at.astimezone(ZoneInfo("Europe/Berlin"))), msg)
        self.assertEqual(self.batch, before)

    def test_invalid_or_incomplete_timing_does_not_predict_expiry(self):
        from datetime import timedelta
        for wrong in (None, "", self.at.replace(tzinfo=None), self.at - timedelta(seconds=1),
                      datetime.max.replace(tzinfo=timezone.utc)):
            self.assertIsNone(self.notice(wrong))
        self.batch["completed_at"] = ""
        self.assertIsNone(self.notice(self.at + timedelta(minutes=55)))

    def test_no_blocked_or_unselected_factor_appears_in_pair_text(self):
        from datetime import timedelta
        now = self.at + timedelta(minutes=55)
        self.rows.append({"Währung": "USD", "Faktor": "PMI", "Status": "Gesperrt"})
        msg = self.notice(now, "USD", "EUR")
        self.assertNotIn("CHF", msg)
        self.assertNotIn("PMI", msg)
        self.assertNotIn("Paar", msg)
        self.assertIn("von 1/40 auf 0/40", msg)
        self.rows[0]["Status"] = "Gesperrt"
        self.assertIsNone(self.notice(now))

    def test_dashboard_removes_notice_when_record_expires(self):
        from datetime import timedelta
        from test_table_support import render_status_for_test
        for offset, count in ((54, 0), (55, 1), (60, 0)):
            st = MagicMock()
            with patch.object(live, "load", return_value=self.batch), \
                    patch.object(live, "now_utc", return_value=self.at + timedelta(minutes=offset)), \
                    patch.object(live, "checkout_revision", return_value={"head": None, "tracked_sources_match": None}):
                rows = render_status_for_test(st, base="USD", quote="CHF", return_rows=True)
            notes = [c.args[0] for c in st.warning.call_args_list if "Ohne Aktualisierung" in c.args[0]]
            self.assertEqual(len(notes), count)
            if count:
                self.assertIn("CHF · Inflation", notes[0])
            self.assertEqual(sum(r["Status"] == "Verfügbar" for r in rows), int(offset < 60))

    def test_swiss_hourly_gap_reaches_overview_requirements_and_csv_only_after_expiry(self):
        from datetime import timedelta
        from test_table_support import render_status_for_test
        due = self.at + timedelta(hours=1)
        for failed in (False, True):
            batch = copy.deepcopy(self.batch)
            if failed:
                retried = (self.at + timedelta(minutes=30)).isoformat()
                batch["completed_at"] = retried
                rows = batch["currencies"]["CHF"]
                rows["Inflation"] = live.build_record("Inflation", None, {}, None, retried,
                    previous=rows["Inflation"], validation="SOURCE_UNAVAILABLE", currency="CHF")
            before = copy.deepcopy(batch)
            for when in (due - timedelta(microseconds=1), due):
                ui = MagicMock()
                with patch.object(live, "load", return_value=batch), patch.object(live, "now_utc", return_value=when), \
                        patch.object(live, "checkout_revision", return_value={"head": None, "tracked_sources_match": None}), \
                        patch("fx_csv_transfer.receipt", return_value=None):
                    rendered = render_status_for_test(ui, return_rows=True)
                item, = [r for r in rendered if (r["Währung"], r["Faktor"]) == ("CHF", "Inflation")]
                blob, = [c.kwargs["data"] for c in ui.download_button.call_args_list
                         if c.kwargs.get("key") == "fx_overview_export_csv"]
                exported, = [r for r in csv.DictReader(io.StringIO(blob.decode("utf-8-sig"))) if r["Währung"] == "CHF"]
                note = live._overview_gap(item)
                if when < due:
                    self.assertIsNone(note)
                    self.assertIsNotNone(item["Wert"])
                    self.assertNotIn("Stündliche Bestätigung", exported["Sperrhinweise (bei Auswertung)"])
                    continue
                self.assertIsNone(item["Wert"])
                self.assertEqual(exported["Inflation (% zum Vorjahr)"], "—")
                self.assertIn("Schweizer HVPI · Stündliche Bestätigung fehlt", note)
                self.assertEqual("Abruf fehlgeschlagen" in note, failed)
                self.assertIn(note, exported["Sperrhinweise (bei Auswertung)"])
                self.assertTrue(any(note in c.args[0] for c in ui.markdown.call_args_list))
                self.assertTrue(any("Schweizer HVPI erneut" in r.get("Was zur Freigabe fehlt", "")
                                    for c in ui.table_inputs.call_args_list for r in c.args[0] if r.get("Währung") == "CHF"))
            self.assertEqual(batch, before)


class GapNoteTests(unittest.TestCase):
    def test_swiss_interruption_is_explained_only_for_blocked_inflation(self):
        for reason in (live._SWISS_UNKNOWN, live._SWISS_INTERRUPTED, live._SWISS_PENDING):
            row = self.row("CHF", "Inflation", reason, "Keine bestätigte Prüfung")
            self.assertEqual(live._overview_gap(row), reason)
            for extra in ({"Grund": reason + " extra"}, {"Währung": "EUR"}, {"Faktor": "GDP"},
                          {"Wert": 0.0}, {"Status": "Verfügbar"}):
                self.assertIsNone(live._overview_gap(dict(row, **extra)))

    def row(self, code, factor, reason, attempt):
        return {"Status":"Gesperrt", "Währung":code, "Faktor":factor, "Wert":None,
                "Grund":reason, "Letzter Abruf":attempt}

    def test_missing_indicator_notes_match_the_currency_and_never_repeat_untrusted_text(self):
        for code in live.CURRENCIES:
            for factor in ("PMI", "Geldpolitik"):
                hold = live.publication_hold(code, factor)
                reason = hold or live._YIELD_GAPS.get(code)
                if reason is None:
                    continue
                row = self.row(code, factor, reason, "Abruf gesperrt" if hold else "Keine geprüfte 2J-Reihe")
                scores = {name: 0. for name in live.FACTORS}
                scores.update(_live_checked=True, _blocking_reasons={factor: reason})
                self.assertEqual(live.factor_gap_labels([row], code, scores), {})
                scores[factor] = None
                original = copy.deepcopy(row)
                note = live.factor_gap_labels([row], code, scores)
                self.assertEqual(note, {factor: live._overview_gap(row)})
                self.assertIsNotNone(note[factor])
                self.assertEqual(original, row)
                for rows in (None, [], [None], [row, row], [dict(row, Wert=0)],
                             [dict(row, Währung="andere")], [dict(row, Faktor="andere")],
                             [dict(row, Grund="private")], [dict(row, Status="Verfügbar")]):
                    self.assertEqual(live.factor_gap_labels(rows, code, scores),
                                     {factor: "Aktueller Nachweis fehlt"})

    def test_gap_labels_recheck_reason_and_ignore_unknown_or_expired_inputs(self):
        factor = "GDP"
        reason = "Amtliche Quelle vorübergehend nicht erreichbar"
        row = self.row("AUD", factor, reason, "Keine bestätigte Prüfung")
        scores = {k: 0 for k in live.FACTORS}
        scores.update(_live_checked=True, _blocking_reasons={factor:reason}, GDP=float("nan"))
        self.assertEqual(live.factor_gap_labels([row], "AUD", scores),
                         {factor: "Quelle vorübergehend nicht erreichbar"})
        self.assertEqual(live.factor_gap_labels([row], "GBP", scores),
                         {factor: "Aktueller Nachweis fehlt"})
        for invalid in (None, "private", ["not text"], {}):
            scores["_blocking_reasons"] = {factor: invalid}
            for data in ([dict(row, Grund=invalid)], [row]):
                self.assertEqual(live.factor_gap_labels(data, "AUD", scores),
                                 {factor: "Aktueller Nachweis fehlt"})
        scores["_live_checked"] = False
        self.assertEqual(live.factor_gap_labels([row], "AUD", scores),
                         {factor: "Kein bestätigter Datenlauf"})
        self.assertFalse(live.factor_gap_labels([row], "AUD", {}))
        self.assertFalse(live.factor_gap_labels([row], None, scores))

    def test_only_matched_empty_blocked_cells_get_a_note(self):
        for c in live.CURRENCIES:
            for f in ("Geldpolitik","PMI"):
                hold = live.publication_hold(c, f)
                reason = hold or live._YIELD_GAPS.get(c)
                row = self.row(c, f, reason, "Abruf gesperrt" if hold else "Keine geprüfte 2J-Reihe")
                self.assertEqual(bool(live._overview_gap(row)), bool(reason))
                for bad in (dict(Status="Verfügbar"), dict(Wert=0), dict(Grund="untrusted"),
                            {"Letzter Abruf":"untrusted"}, dict(Währung="invalid")):
                    self.assertIsNone(live._overview_gap({**row, **bad}))
                del row["Wert"]
                self.assertIsNone(live._overview_gap(row))

    def test_only_fixed_policy_expiry_text_reaches_the_overview(self):
        row = self.row("JPY", "Geldpolitik", "Aktuelle Leitzinsprüfung fehlt", "Siehe Prüfzeit")
        self.assertIn("Leitzinsprüfung fehlt", live._overview_gap(row))
        self.assertIsNone(live._overview_gap(dict(row, Grund=row["Grund"] + " extra")))
        self.assertIsNone(live._overview_gap(dict(row, Wert=0)))
        self.assertIsNone(live._overview_gap(dict(row, Währung="CAD")))

    def test_unconfirmed_policy_change_uses_only_the_known_display_label(self):
        row = self.row("USD", "Geldpolitik", "Aktuelle Leitzinsprüfung fehlt", "Siehe Prüfzeit")
        row["Leitzinsstatus"] = "Mögliche Zinsänderung noch nicht bestätigt."
        self.assertIn("Mögliche Zinsänderung", live._overview_gap(row))
        row["Leitzinsstatus"] += " extra"
        self.assertEqual(live._overview_gap(row), "2J · Aktuelle Leitzinsprüfung fehlt")

    def test_bls_notes_require_a_matching_blocked_us_macro_row(self):
        for factor in ("Inflation", "Arbeitsmarkt"):
            for reason, fragment in (
                ("Aktuelle amtliche BLS-Ausgabe nicht bestätigt", "BLS-Ausgabe unbestätigt"),
                ("BLS-API-Tageslimit für diesen Faktor erreicht", "Tageslimit"),
                ("BLS-PDF-Versuchsmarke ungültig", "Abrufversuch"),
                ("BLS-API-Versuchszähler ungültig", "Zähler"),
                ("BLS- und FRED-Rohwert für denselben Monat nicht bestätigt", "Abgleich"),
                ("BLS-API-Referenzperiode entspricht nicht dem Kalender", "Berichtsmonat"),
            ):
                with self.subTest(factor=factor, reason=reason):
                    row = self.row("USD", factor, reason, "Keine bestätigte Prüfung")
                    self.assertIn(fragment, live._overview_gap(row))
                    self.assertTrue(live._gap_requirement(row).startswith(factor + " · "))
                    for changes in (dict(Währung="CAD"), dict(Faktor="GDP"), dict(Wert=0),
                                    dict(Status="Verfügbar"), dict(Grund=reason + " extra"),
                                    dict(Grund=[reason]), {"Letzter Abruf": "Siehe Prüfzeit"}):
                        invalid = {**row, **changes}
                        self.assertIsNone(live._overview_gap(invalid))
                        requirement = live._gap_requirement(invalid) or ""
                        self.assertNotIn("BLS", requirement)
                        self.assertNotIn("extra", requirement)

    def test_bls_deadline_blocks_both_us_series_without_claiming_an_outage(self):
        from datetime import timedelta
        import test_official_bls as bls
        for factor in ("Arbeitsmarkt", "Inflation"):
            due = bls.states()[factor]["next_due_at"]
            deadline = datetime.fromisoformat(due)
            record = bls.BlsCollectorTests().record(factor, bls.NOW, due)
            self.assertTrue(live.eligible(record, deadline - timedelta(microseconds=1), factor, "USD")[0])
            valid, reason = live.eligible(record, deadline, factor, "USD")
            self.assertFalse(valid)
            row = self.row("USD", factor, reason, "Siehe Prüfzeit")
            self.assertEqual(live._overview_gap(row), factor + " · US-Prüffrist erreicht")
            self.assertIn("Vorjahresbasis" if factor == "Inflation" else "Arbeitslosenquote",
                          live._gap_requirement(row))
            self.assertIsNone(live._overview_gap({**row, "Letzter Abruf": "Keine bestätigte Prüfung"}))

    def test_bls_calendar_and_waiting_period_reach_the_correct_overview_and_csv_rows(self):
        import test_official_bls as bls
        from test_table_support import render_status_for_test
        collector = bls.BlsCollectorTests()
        errors = {"Inflation": bls.BlsInvalid("BLS_API_SCHEDULE_UNKNOWN"),
                  "Arbeitsmarkt": bls.BlsInvalid("BLS_API_WAIT_24H")}
        observations = {f: collector.record(f, bls.NOW, bls.states()[f]["next_due_at"])["observation"]
                        for f in errors}
        collector.run_collector(errors, observations)
        data, ui = collector.last_dataset, MagicMock()
        before = copy.deepcopy(data)
        with patch.object(live, "load", return_value=data), patch.object(live, "now_utc", return_value=bls.NOW), \
                patch.object(live, "checkout_revision", return_value={"tracked_sources_match": None, "head": None}), \
                patch("fx_csv_transfer.receipt", return_value=None):
            rows = render_status_for_test(ui, return_rows=True)
        self.assertEqual(data, before)
        blob, = [c.kwargs["data"] for c in ui.download_button.call_args_list
                 if c.kwargs.get("key") == "fx_overview_export_csv"]
        exported, = [r for r in csv.DictReader(io.StringIO(blob.decode("utf-8-sig"))) if r["Währung"] == "USD"]
        requirements, = [r["Was zur Freigabe fehlt"] for c in ui.table_inputs.call_args_list
                         for r in c.args[0] if r.get("Währung") == "USD" and "Was zur Freigabe fehlt" in r]
        for factor, hint, needed in (("Inflation", "BLS-Termin", "Plantermin und Folgetermin"),
                                     ("Arbeitsmarkt", "24 Stunden", "24-Stunden-Frist")):
            row, = [r for r in rows if r["Währung"] == "USD" and r["Faktor"] == factor]
            self.assertIsNone(row["Wert"])
            self.assertIsNone(data["currencies"]["USD"][factor]["score"])
            note, requirement = live._overview_gap(row), live._gap_requirement(row)
            self.assertIn(hint, note)
            self.assertIn(needed, requirement)
            self.assertTrue(any(note in c.args[0] for c in ui.markdown.call_args_list))
            self.assertIn(note, exported["Sperrhinweise (bei Auswertung)"])
            self.assertIn(requirement, requirements)

    def test_expired_vs_unconfirmed_without_guessing_http_cause(self):
        labour = self.row("AUD","Arbeitsmarkt","Aktualität seit über einer Stunde unbestätigt",
                          "Fehlgeschlagen · Vorwert gesperrt")
        self.assertIsNone(live._overview_gap(labour))
        labour["Aktualitätsprüfung fällig"] = "Fällig seit 2026-01-01"
        self.assertIn("abgelaufen", live._overview_gap(labour))
        gdp = self.row("AUD","GDP","Amtlicher Datenvertrag oder Veröffentlichungsstand nicht bestätigt",
                       "Keine bestätigte Prüfung")
        self.assertEqual(live._overview_gap(gdp), "BIP nicht bestätigt")
        for r in (labour, gdp):
            self.assertNotIn("503",live._overview_gap(r))
            self.assertIsNone(live._overview_gap(dict(r,Grund="HTTP 503")))
            self.assertIsNone(live._overview_gap(dict(r,Währung="NZD")))

    def test_hourly_notes_require_the_confirmed_clock_source_and_matching_deadline(self):
        from pair_comparison import CONTRACTS
        reason = "Aktualität seit über einer Stunde unbestätigt"
        deadline = "Fällig seit 2026-12-07T11:00:00+00:00 (stündliche Prüfung)"
        macro = ("Inflation", "Arbeitsmarkt", "GDP")
        for code, factors in (("USD", ("GDP",)), ("JPY", ("GDP",)), ("CAD", ("Inflation", "GDP")),
                              ("EUR", macro), ("GBP", macro), ("CHF", macro)):
            for factor in factors:
                with self.subTest(code=code, factor=factor):
                    row = self.row(code, factor, reason, "Siehe Prüfzeit")
                    row.update({"Aktualität": "UNAVAILABLE", "Quelle": CONTRACTS[code, factor][0],
                                "Erfolgreich geprüft": "2026-12-07T10:00:00Z", "Aktualitätsprüfung fällig": deadline})
                    note = live._overview_gap(row)
                    self.assertIn("Stündliche Bestätigung fehlt", note)
                    self.assertNotIn("fehlgeschlagen", note)
                    self.assertIn("prüfen" if (code, factor) == ("CHF", "Inflation") else "wiederholen",
                                  live._gap_requirement(row))
                    self.assertIn("Abruf fehlgeschlagen", live._overview_gap(
                        {**row, "Letzter Abruf": "Fehlgeschlagen · Vorwert gesperrt"}))
                    for changes in (dict(Wert=0.), dict(Status="Verfügbar"), dict(Grund=reason + " extra"),
                                    dict(Quelle="andere"), dict(Aktualität="FRESH"), dict(Faktor="PMI"),
                                    {"Erfolgreich geprüft": ""}, {"Erfolgreich geprüft": "9999-12-31T23:59:59Z"},
                                    {"Letzter Abruf": "Keine bestätigte Prüfung"},
                                    {"Aktualitätsprüfung fällig": deadline.replace("11:00", "11:01")},
                                    {"Aktualitätsprüfung fällig": deadline.replace("Fällig seit", "Ab")},
                                    {"Aktualitätsprüfung fällig": deadline.replace("stündliche Prüfung", "Quellenfrist")}):
                        self.assertIsNone(live._overview_gap({**row, **changes}))

    def test_overview_and_download_agree_without_claiming_a_missing_check(self):
        now = datetime(2026,12,30,12,tzinfo=timezone.utc)
        data = {"completed_at":now.isoformat(), "currencies":{
            c:{"Geldpolitik":{"observation":{},"reason":live._RBNZ_HOLD if c=="NZD" else None}}
            for c in live.CURRENCIES}}
        data["currencies"]["AUD"]["GDP"] = {"observation":{}, "reason":
            "Amtlicher Datenvertrag oder Veröffentlichungsstand nicht bestätigt"}
        old = copy.deepcopy(data)
        ui = MagicMock()
        with patch.object(live,"load",return_value=data), patch.object(live,"now_utc",return_value=now), \
                patch.object(live,"checkout_revision",return_value={"tracked_sources_match":None,"head":None}):
            rows = live.render_status(ui,return_rows=True)
        self.assertEqual(old,data)
        self.assertEqual(len(rows),40)
        self.assertTrue(all(r["Wert"] is None and r["Status"]=="Gesperrt" for r in rows))
        self.assertFalse(any(r["Letzter Abruf"]=="Siehe Prüfzeit" for r in rows))
        markup = "".join(str(call.args[0]) for call in ui.markdown.call_args_list)
        blob, = [c.kwargs["data"] for c in ui.download_button.call_args_list
                 if c.kwargs.get("key")=="fx_overview_export_csv"]
        csvrows = list(csv.DictReader(io.StringIO(blob.decode("utf-8-sig"))))
        self.assertEqual(len(csvrows),8)
        self.assertEqual(markup.count("PMI-Nutzungsfreigabe offen"),8)
        for item in csvrows:
            self.assertEqual(item["PMI (Index)"],"—")
            self.assertEqual(item["2J-Rendite (%)"],"—")
            hints = item["Sperrhinweise (bei Auswertung)"]
            self.assertIn("PMI-Nutzungsfreigabe offen",hints)
            for row in rows:
                if row["Währung"] == item["Währung"] and (note := live._overview_gap(row)):
                    self.assertIn(note,hints)
                    self.assertIn(note,markup)

    def test_confirmed_check_rejects_invalid_and_post_batch_times(self):
        import shared_snapshot as snapshot
        end = "2026-01-02T03:04:05"
        now = datetime(2026, 1, 2, 3, 5, tzinfo=timezone.utc)
        batch = {"completed_at":end + "Z"}
        for bad in (None, "", 1, " ", end, end + "-00:00", end + "+00:60",
                    end.replace("T", "?") + "Z", end + ".0000001Z",
                    end + "Z ", "2026-02-29T11:00:00Z", end + "+14:01"):
            with self.subTest(value=bad):
                self.assertIsNone(live._confirmed_check({"checked_at":bad}, now, batch))
                with self.assertRaises((ValueError, OverflowError)):
                    snapshot._time(bad)
        for width in range(1, 7):
            stamp = end + "." + "0" * width + "Z"
            self.assertEqual(live._confirmed_check({"checked_at":stamp}, now, batch),
                             snapshot._time(stamp))
        self.assertIsNone(live._confirmed_check({"checked_at":end+".000001Z"},now,batch))
        self.assertIsNotNone(live._confirmed_check({"checked_at":"2026-01-02T04:04:05+01:00"},now,batch))
        self.assertIsNone(live._confirmed_check({"checked_at":end+"Z"},now,{"completed_at":""}))

    def test_scored_observation_with_bad_check_cannot_be_saved_as_partial(self):
        from test_completed_live_batch import NOW, batch, writer, write_batch, fixture_bond
        from datetime import timedelta
        for invalid in (None, "", " ", NOW.isoformat().replace("T", "?"),
                        NOW.isoformat().replace("+00:00", "-00:00"),
                        (NOW + timedelta(microseconds=1)).isoformat()):
            with self.subTest(stamp=invalid), patch.object(live, "_verified_2y", fixture_bond):
                data = batch(NOW.isoformat())
                data["currencies"]["CHF"]["Inflation"]["checked_at"] = invalid
                self.assertIsNone(live.details("CHF", now=NOW, data=data)["Inflation"])
                ns = writer()
                with self.assertRaisesRegex(ValueError, "CURRENCY_INVALID_FACTOR_CHECK"):
                    write_batch(ns, data)
                ns["save_live_signals"].assert_not_called()


class AustraliaTests(unittest.TestCase):
    def setUp(self):
        def at(n):
            return f"2026-10-21T09:00:{n:02}Z"
        self.at = at
        self.summary = dict(completed_at=at(9), eligible_factors=25, status="PARTIAL")
        self.data = dict(self.summary, last_attempt_at=at(2), currencies={"AUD":{
            "Arbeitsmarkt": dict(validation="VALID", last_error="SOURCE_UNAVAILABLE", checked_at=at(0),
                                 last_attempt_at=at(2), observation={"source":"ABS"}),
            "GDP": dict(validation="UNVERIFIED", score=None, last_attempt_at=at(2), observation={"source":"ABS"}),
            "Inflation": dict(validation="VALID", last_attempt_at=at(1))}})
        self.failed = dict(status="HTTP_503", requests_this_run=1, outcomes_this_run={"HTTP_503":1},
                           last_attempt_at=at(3), last_checked_at=at(4), last_failure_at=at(5))
        self.skipped = dict(status="NOT_REQUESTED", requests_this_run=0, outcomes_this_run={},
                            last_attempt_at=at(0), last_checked_at=at(1), last_failure_at=None)
        self.success = dict(status="SUCCESS", requests_this_run=2, outcomes_this_run={"SUCCESS":2},
                            last_attempt_at=at(6), last_checked_at=at(7), last_failure_at=None)

    def report(self, api, web):
        return dict(components={"live_core":self.summary},
                    providers={"data.api.abs.gov.au":api, "www.abs.gov.au":web})

    def test_api_and_page_failure_have_distinct_messages_without_reassigning_a_score(self):
        before = copy.deepcopy(self.data)
        first = live._abs_notice(self.data, self.report(self.failed, self.skipped))
        second = live._abs_notice(self.data, self.report(self.success, self.failed))
        self.assertIn("nicht abgerufen", first)
        self.assertIn("zweimal erfolgreich", second)
        for msg in (first, second):
            self.assertIn("503", msg)
            self.assertNotIn("BIP", msg)
            self.assertNotIn("Arbeitsmarkt", msg)
        self.assertEqual(self.data, before)

    def test_no_assumption_on_missing_or_inconsistent_evidence(self):
        for bad in (dict(status="SUCCESS"),dict(requests_this_run=True),dict(last_checked_at=self.at(1)),
                    dict(last_failure_at=self.at(10)),dict(last_attempt_at=self.at(4).replace("Z","-00:00")),
                    dict(retry_after_at=self.at(8)),dict(outcomes_this_run={"HTTP_503":True}),
                    dict(outcomes_this_run={"HTTP_503":1,"SUCCESS":1}),dict(last_checked_at="")):
            failed = {**self.failed, **bad}
            self.assertIsNone(live._abs_notice(self.data, self.report(failed, self.skipped)))
            self.assertIsNone(live._abs_notice(self.data, self.report(self.success, failed)))
        for bad in (dict(last_checked_at=self.at(4)),dict(last_attempt_at=""),dict(requests_this_run=False)):
            self.assertIsNone(live._abs_notice(self.data, self.report(self.failed, {**self.skipped, **bad})))
        for bad in (dict(completed_at=self.at(8)),dict(eligible_factors=24),dict(status="FAILED")):
            self.assertIsNone(live._abs_notice({**self.data, **bad}, self.report(self.failed,self.skipped)))

    def test_changed_generation_and_invalid_document_are_ignored(self):
        from pathlib import Path
        import tempfile, json
        with tempfile.TemporaryDirectory() as root:
            generation = (Path(root), ())
            path = Path(root) / "data_collection_status.json"
            with patch("fx_csv_transfer.receipt", return_value=generation) as receipt:
                for raw in (b"",b'{"k":1,"k":2}',b"[]",b"{}"):
                    path.write_bytes(raw)
                    self.assertIsNone(live._abs_run_notice(self.data, generation))
                path.write_text(json.dumps(self.report(self.failed,self.skipped)))
                self.assertIn("503", live._abs_run_notice(self.data,generation))
                receipt.return_value = None
                self.assertIsNone(live._abs_run_notice(self.data, generation))

    def test_only_confirmed_local_pauses_get_the_short_label(self):
        row = dict(Währung="AUD", Faktor="GDP", Status="Gesperrt", Grund=live.ABS_SERIES_PAUSED,
                   Wert=None, **{"Letzter Abruf":"Keine bestätigte Prüfung"})
        self.assertIn("lokaler Pause",live._overview_gap(row))
        for bad in (dict(Währung="USD"), dict(Grund="PROVIDER_COOLDOWN"),dict(Wert=0)):
            self.assertIsNone(live._overview_gap({**row, **bad}))

    def test_local_pause_is_typed_only_for_exact_public_series(self):
        from provider_transport import CollectorTransport, AbsSeriesPause
        from official_macro import ABS_BASE, ABS_SPECS
        from datetime import timedelta
        from pathlib import Path
        import tempfile, requests
        clock = datetime(2026,10,21,9,tzinfo=timezone.utc)
        with tempfile.TemporaryDirectory() as root, patch.dict("os.environ",FX_COLLECTOR="1"):
            for durable_deadline in (False, True):
                client = MagicMock()
                tx = CollectorTransport(client, Path(root)/"unused",clock=lambda:clock)
                host = "data.api.abs.gov.au"
                if durable_deadline:
                    tx.retry_after[host] = clock + timedelta(seconds=1)
                else:
                    tx.cooldown.add(host)
                for category,spec in ABS_SPECS.items():
                    url = ABS_BASE + spec["flow"] + "/" + spec["key"]
                    with self.assertRaises(AbsSeriesPause) as result:
                        tx.get(url, params={"format":"csv"})
                    self.assertEqual(result.exception.factor,category)
                    self.assertEqual(result.exception.args, ("PROVIDER_COOLDOWN",))
                    self.assertFalse(live.temporary_source_outage(result.exception))
                    for route, opts in ((url+"?other",{}),(url,{"auth":True}),(url+"/",{})):
                        with self.assertRaises(requests.RequestException) as generic:
                            tx.get(route, **opts)
                        self.assertNotIsInstance(generic.exception,AbsSeriesPause)
                client.get.assert_not_called()
                self.assertEqual(tx.usage[host]["requests_this_run"],0)


class PairCoverageTests(unittest.TestCase):
    def setUp(self):
        self.rows = [{"Währung": code, "Faktor": factor, "Status": "Verfügbar"}
                     for code in ("EUR", "USD") for factor in live.FACTORS]

    def test_shared_missing_pmi_and_one_sided_yield(self):
        for row in self.rows:
            if row["Faktor"] == "PMI" or (row["Währung"], row["Faktor"]) == ("USD", "Geldpolitik"):
                row["Status"] = "Gesperrt"
        for a, b in (("USD", "EUR"), ("EUR", "USD")):
            note = live._pair_coverage_note(self.rows, a, b)
            self.assertIn(f"{a}/{b} · 3 von 5", note)
            self.assertIn("45 %", note)
            self.assertIn("Geldpolitik (USD), PMI (beide)", note)

    def test_different_gaps_are_not_averaged(self):
        rows = [r for r in self.rows if (r["Währung"], r["Faktor"]) not in
                {("USD", "GDP"), ("EUR", "Inflation")}]
        note = live._pair_coverage_note(rows, "USD", "EUR")
        self.assertIn("75 %", note)
        self.assertIn("Inflation (EUR), BIP (USD)", note)
        self.assertIn("0 %", live._pair_coverage_note([], "USD", "EUR"))

    def test_invalid_pair_or_duplicate_suppresses_summary(self):
        self.assertIsNone(live._pair_coverage_note(self.rows, "EUR", "EUR"))
        self.assertIsNone(live._pair_coverage_note(self.rows, "USD", "XXX"))
        self.assertIsNone(live._pair_coverage_note(self.rows * 2, "USD", "EUR"))

    def test_all_available_is_not_a_release_and_does_not_read_values(self):
        for row in self.rows:
            row.update(value=0, source="private-marker")
        note = live._pair_coverage_note(self.rows, "EUR", "USD")
        self.assertIn("100 %", note)
        self.assertIn("separat geprüft", note)
        self.assertNotIn("fehlt", note)
        self.assertNotIn("private-marker", note)
