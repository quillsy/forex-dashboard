"""Offline checks for accidental browser and telemetry disclosure."""

import ast
from configparser import ConfigParser
from datetime import datetime
import json
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

import requests

import live_data
import shared_snapshot
from provider_transport import CollectorTransport
from test_shared_snapshot import Client, NOW, fixture


ROOT = Path(__file__).parent
CANARY = "synthetic-private-marker"


class PublicPrivacyTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        # Exercise the actual wrappers without importing the app or loading keys.
        tree = ast.parse((ROOT / "app.py").read_text(encoding="utf-8"))
        cls.inputs = [n for n in ast.walk(tree) if isinstance(n, ast.Call)
                      and isinstance(n.func, ast.Attribute) and n.func.attr == "text_input"]
        wrappers = [f for f in tree.body if isinstance(f, ast.FunctionDef)
                    and f.name in {"get_finnhub_data", "get_stockdata_sentiment"}]
        for func in wrappers:
            func.decorator_list = []
        cls.code = compile(ast.Module(body=wrappers, type_ignores=[]), "app.py", "exec")

    def setUp(self):
        self.state = {}
        self.ns = dict(st=SimpleNamespace(session_state=self.state), datetime=datetime,
                       fetch_finnhub_live=Mock(), fetch_stockdata_live=Mock())
        exec(self.code, self.ns)

    def test_ui_masks_exceptions_and_disables_usage_reporting(self):
        # These two literal settings also parse with Python 3.10's stdlib.
        config = ConfigParser()
        config.read(ROOT / ".streamlit" / "config.toml", encoding="utf-8")
        self.assertEqual(config["client"]["showErrorDetails"].strip('"'), "none")
        self.assertFalse(config.getboolean("browser", "gatherUsageStats"))

    def test_old_entry_point_only_displays_a_static_notice(self):
        # Fail before execution if the retired app starts reading provider
        # configuration, constructing widgets or serving synthetic data again.
        tree = ast.parse((ROOT / "app_zero_overlap.py").read_text(encoding="utf-8"))
        calls = [node for node in ast.walk(tree) if isinstance(node, ast.Call)]
        self.assertEqual(len(calls), 1)
        self.assertEqual(ast.unparse(calls[0].func), "st.info")
        self.assertIsInstance(calls[0].args[0], ast.Constant)
        self.assertIn("app.py", calls[0].args[0].value)

    def test_password_fields_never_receive_a_server_default(self):
        passwords = 0
        for field in self.inputs:
            kwargs = {kw.arg: kw.value for kw in field.keywords}
            if getattr(kwargs.get("type"), "value", None) == "password":
                passwords += 1
                self.assertEqual(len(field.args), 1)
                self.assertNotIn(None, kwargs)
                if "value" in kwargs:
                    self.assertIsInstance(kwargs["value"], ast.Constant)
                    self.assertIn(kwargs["value"].value, (None, ""))
        self.assertGreater(passwords, 0)

    def test_provider_error_details_stay_out_of_status_and_session(self):
        for wrapper, fetcher in (("get_finnhub_data", "fetch_finnhub_live"),
                                 ("get_stockdata_sentiment", "fetch_stockdata_live")):
            for exc in (requests.RequestException("https://example.invalid/?key=" + CANARY),
                        ValueError("API Rate Limit erreicht /private/" + CANARY)):
                with self.subTest(wrapper=wrapper, error_type=type(exc).__name__):
                    self.ns[fetcher].side_effect = exc
                    result = self.ns[wrapper]("EUR/USD", CANARY)
                    self.assertIsNone(result[0])
                    self.assertIs(result[2], False)
                    self.assertNotIn(CANARY, repr((result, self.state)))
                    self.assertNotIn("example.invalid", repr((result, self.state)))

    def test_safe_error_category_and_genuine_zero_still_work(self):
        fetch = self.ns["fetch_stockdata_live"]
        fetch.side_effect = ValueError("API Rate Limit erreicht")
        wrapper = self.ns["get_stockdata_sentiment"]
        self.assertIn("Rate Limit", wrapper("EUR/USD", CANARY)[3])
        fetch.side_effect = None
        fetch.return_value = 0.0
        result = wrapper("EUR/USD", CANARY)
        self.assertEqual(result[0], 0.0)
        self.assertIs(result[2], True)
        self.assertIsNone(self.state["api_errors"]["StockData Sentiment"])

    def test_metadata_filters_private_text_even_inside_permitted_fields(self):
        private_labels = (
            "/home/" + CANARY, "cache: /Users/" + CANARY, "~/data/" + CANARY,
            "../" + CANARY, "C:\\Users\\" + CANARY, "C:/Users/" + CANARY,
            "contact " + CANARY + "@example.invalid", "Authorization: Basic " + CANARY,
            "Bearer " + CANARY, "access_token : " + CANARY, "api-key " + CANARY,
            "Token " + CANARY, "username: " + CANARY, "client_id=" + CANARY,
            "cookie=" + CANARY, 'password": "' + CANARY, "source?key=" + CANARY,
            "source%3Fkey%3D" + CANARY, "ftp://example.invalid/" + CANARY,
            "source\n" + CANARY, "source#" + CANARY, "source&account=" + CANARY,
        )
        for field in ("source", "source_title", "publication_basis", "series_id"):
            for idx, label in enumerate(private_labels):
                with self.subTest(field=field, case=idx):
                    projected = live_data.public_observation({field: label, "value": 0.0})
                    self.assertNotIn(field, projected)
                    self.assertEqual(projected["value"], 0.0)

    def test_official_link_and_series_codes_survive_both_checks(self):
        labels = {"source": "FRED / BLS", "series_id": "MGSX/LMS",
                  "source_title": "Value added at basic prices"}
        projected = live_data.public_observation(labels)
        for key, value in labels.items():
            self.assertEqual(projected[key], value)
        observation = {
            "source": "StatCan",
            "unit": "percent of labour force age 15+",
            "source_url": "https://www150.statcan.gc.ca/t1/tbl1/en/tv.action?pid=1410028701",
        }
        projection = live_data.public_observation(observation)
        for key, value in observation.items():
            self.assertEqual(projection[key], value)
        docs = fixture()
        docs[shared_snapshot.FILES[0]]["currencies"]["CAD"]["Arbeitsmarkt"]["observation"] = observation
        shared_snapshot._validate(docs, NOW)

    def test_private_metadata_is_rejected_before_render_or_cache_write(self):
        for field, private in (("source_title", "/home/" + CANARY),
                               ("publication_basis", "access_token: " + CANARY),
                               ("source_url", "https://fred.stlouisfed.org/series/UNRATE?" + CANARY)):
            with self.subTest(field=field), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                docs = fixture()
                docs[shared_snapshot.FILES[0]]["currencies"]["USD"]["Inflation"]["observation"][field] = private
                with self.assertRaises(shared_snapshot.Invalid):
                    shared_snapshot._validate(docs, NOW)
                runtime = root / "runtime"
                for name, doc in docs.items():
                    (root / name).write_text(json.dumps(doc), encoding="utf-8")
                self.assertIsNone(shared_snapshot.bundled_snapshot_directory(root, runtime))
                result = shared_snapshot.refresh_shared_snapshot(now=NOW, root=runtime, client=Client(docs))
                self.assertNotEqual(result["outcome"], "UPDATED")
                self.assertNotIn(CANARY, repr(result))
                for path in runtime.rglob("*"):
                    if path.is_file():
                        self.assertNotIn(CANARY.encode(), path.read_bytes())

    def test_durable_status_and_http_errors_exclude_request_and_response_details(self):
        client = Mock()
        response = requests.Response()
        response.status_code = 403
        response._content = CANARY.encode()
        response.headers["X-Debug"] = CANARY
        response.url = "https://example.invalid/" + CANARY
        client.get.return_value = response
        with tempfile.TemporaryDirectory() as tmp, patch.dict("os.environ", {"FX_COLLECTOR": "1"}):
            path = Path(tmp) / "status.json"
            transport = CollectorTransport(client=client, status_path=path, durable=True)
            result = transport.get(response.url, params={"key": CANARY},
                                   headers={"Authorization": CANARY})
            client.get.assert_called_once()
            status = path.read_text(encoding="utf-8")
            self.assertEqual(json.loads(status)["providers"]["example.invalid"]["status"], "HTTP_403")
            self.assertEqual(result.status_code, 403)
            self.assertNotIn(CANARY, repr((status, transport.usage, result.url,
                                          result.text, result.headers)))


class PrivateRedirectTests(unittest.TestCase):
    @patch.dict("os.environ", {"FX_COLLECTOR": "1"})
    def test_no_follow_or_disclosure_on_requests_containing_credentials(self):
        for suffix, options in [
            ("?api_key=" + CANARY, {}), ("?appId=" + CANARY, {}),
            ("", {"headers": {"token": CANARY}}),
            ("", {"params": {"api_token": CANARY}}),
            ("", {"headers": {"Ocp-Apim-Subscription-Key": CANARY}}),
            ("", {"data": json.dumps({"registrationkey": CANARY})}),
        ]:
            with self.subTest(field=tuple(options)):
                client = Mock()
                response = requests.Response()
                response.status_code = 307
                response.headers["Location"] = "https://example.invalid/" + CANARY
                client.get.return_value = response
                transport = CollectorTransport(client=client)
                with self.assertRaisesRegex(requests.RequestException, "PROVIDER_REDIRECT_REFUSED") as exc:
                    transport.get("https://official.example/data" + suffix, allow_redirects=True, **options)
                self.assertIs(client.get.call_args.kwargs["allow_redirects"], False)
                self.assertNotIn(CANARY, repr((exc.exception, transport.usage)))
                self.assertEqual(client.get.call_count, 1)

    @patch.dict("os.environ", {"FX_COLLECTOR": "1"})
    def test_credentials_cannot_be_sent_over_unverified_transport(self):
        client = Mock()
        transport = CollectorTransport(client=client)
        for url, options in [("http://official.example/data", {}),
                             ("https://official.example/data", {"verify": False}),
                             ("https://user@example.invalid", {})]:
            with self.assertRaises(requests.RequestException):
                transport.get(url, headers={"token": CANARY}, **options)
        client.get.assert_not_called()


class PublicationGuardTests(unittest.TestCase):
    def test_only_active_provider_keys_are_requested(self):
        import run_data_collection
        import re
        code = (ROOT / 'app.py').read_text()
        names = {node.args[0].value for node in ast.walk(ast.parse(code))
                 if isinstance(node, ast.Call) and isinstance(node.func, ast.Name)
                 and node.func.id == 'load_api_key'}
        active = {'FRED_API_KEY', 'ESTAT_APP_ID', 'FCS_API_KEY'}
        self.assertEqual(names, active | {'DASHBOARD_OPERATOR_PASSWORD'})
        self.assertEqual(run_data_collection.LIVE_FALLBACK_KEYS, active - {'FCS_API_KEY'})
        workflow = (ROOT / '.github/workflows/live_data_collection.yml').read_text()
        self.assertEqual(set(re.findall(r'secrets\.([A-Z_]+)', workflow)), active)
        template = (ROOT / '.env.example').read_text()
        self.assertEqual(set(re.findall(r'^([A-Z_]+)=$', template, re.M)), names)
        self.assertNotIn('load_dotenv(', code)

    def test_local_configuration_is_explicit_and_never_overrides_environment(self):
        import os
        from provider_transport import load_dashboard_environment
        with tempfile.TemporaryDirectory() as work, patch.dict(os.environ, {'FRED_API_KEY':'current'}, clear=True):
            folder = Path(work) / 'dashboard'
            folder.mkdir()
            (folder.parent / '.env').write_text('ESTAT_APP_ID=parent\n')
            load_dashboard_environment(folder)
            self.assertNotIn('ESTAT_APP_ID', os.environ)
            (folder / '.env').write_text('ESTAT_APP_ID=local\nFRED_API_KEY=other\n'
                'EXTRA=test\nFX_COLLECTOR=1\nNEWSAPI_KEY=old\nFCS_API_KEY=unconfirmed\n'
                'DASHBOARD_OPERATOR_PASSWORD=operator\n')
            load_dashboard_environment(folder)
            self.assertEqual(dict(os.environ), {'ESTAT_APP_ID':'local','FRED_API_KEY':'current',
                                                'DASHBOARD_OPERATOR_PASSWORD':'operator'})

    def test_local_file_never_expands_unrelated_values_into_credentials(self):
        import os
        from provider_transport import load_dashboard_environment
        with tempfile.TemporaryDirectory() as work, patch.dict(os.environ, {'UNRELATED':'private-test'}, clear=True):
            folder = Path(work)
            (folder / '.env').write_text('ESTAT_APP_ID=${UNRELATED}\nDASHBOARD_OPERATOR_PASSWORD=${UNRELATED}\n')
            load_dashboard_environment(folder)
            self.assertEqual(dict(os.environ), {'UNRELATED':'private-test'})
            (folder / '.env').rename(folder / 'other')
            (folder / 'other').write_text('ESTAT_APP_ID=external\n')
            (folder / '.env').symlink_to(folder / 'other')
            load_dashboard_environment(folder)
            self.assertEqual(dict(os.environ), {'UNRELATED':'private-test'})

    def test_local_access_respects_disabled_and_collector_modes(self):
        import os
        from provider_transport import load_dashboard_environment
        with tempfile.TemporaryDirectory() as work:
            folder = Path(work)
            (folder / '.env').write_text('ESTAT_APP_ID=local\nDASHBOARD_OPERATOR_PASSWORD=operator\n'
                'FCS_API_KEY=example\nFX_ROTATED_PROVIDER_HOSTS=fcsapi.com\n')
            for option in ('FX_FALLBACK_MODE', 'PYTHON_DOTENV_DISABLED'):
                with patch.dict(os.environ, {option:'1'}, clear=True):
                    load_dashboard_environment(folder)
                    self.assertEqual(dict(os.environ), {option:'1'})
            with patch.dict(os.environ, {'FX_COLLECTOR':'1'}, clear=True):
                load_dashboard_environment(folder)
                self.assertNotIn('DASHBOARD_OPERATOR_PASSWORD', os.environ)
                self.assertEqual(os.environ['FCS_API_KEY'], 'example')
                self.assertEqual(os.environ['ESTAT_APP_ID'], 'local')

    def test_inactive_bond_feed_receives_no_key_and_is_not_staged(self):
        source = (ROOT / "app.py").read_text()
        tree = ast.parse(source)
        assignments = [node for node in tree.body if isinstance(node, ast.Assign)
                       and any(isinstance(t, ast.Name) and t.id == "EODHD_KEY" for t in node.targets)]
        self.assertEqual(len(assignments), 1)
        self.assertIsInstance(assignments[0].value, ast.Constant)
        self.assertIsNone(assignments[0].value.value)
        self.assertNotIn("EODHD_API_KEY", source)
        self.assertNotIn("EODHD_API_KEY", (ROOT / ".env.example").read_text())
        workflow = (ROOT / ".github/workflows/live_data_collection.yml").read_text()
        self.assertNotIn("eodhd", workflow.lower())
        ignored = (ROOT / ".gitignore").read_text().splitlines()
        for name in (".eodhd_events_cache.json", ".eodhd_bonds_cache.json"):
            self.assertIn(name, ignored)
        collector = ast.parse((ROOT / "run_data_collection.py").read_text())
        main = next(n for n in collector.body if isinstance(n, ast.FunctionDef) and n.name == "main")
        self.assertFalse(any(isinstance(n, ast.Attribute) and n.attr == "prefetch_eodhd_production_data"
                             for n in ast.walk(main)))

    def test_decoded_and_nested_secrets_are_rejected_without_echo(self):
        from publication_guard import validate_outputs
        with tempfile.TemporaryDirectory() as folder:
            out = Path(folder) / "output.json"
            for value in ({"metadata": [{"api_key": CANARY}]},
                          {"key": CANARY}, {"url": "https://example.invalid/?access%255ftoken%253d" + CANARY},
                          {"Authorization": "Basic " + CANARY}, {"debug": "/home/" + CANARY},
                          {"debug": "C:\\Users\\" + CANARY}, {"details": CANARY + "@example.invalid"},
                          {"note": "https://user:" + CANARY + "@example.invalid/"},
                          {"note": "https://example.invalid/?appId=" + CANARY},
                          {"note": "https://example.invalid/?key=" + CANARY}):
                out.write_text(json.dumps(value), encoding="utf-8")
                with self.assertRaisesRegex(ValueError, "^PUBLICATION_CHECK_FAILED$"):
                    validate_outputs([out])

    def test_duplicate_fields_csv_and_unknown_types_fail_closed(self):
        from publication_guard import validate_outputs
        with tempfile.TemporaryDirectory() as folder:
            for name, raw in (("x.json", '{"v":"\\u0040","v":"ok"}'),
                              ("x.json", '{"v":"\\u0040example.invalid"}'),
                              ("x.json", "{"), ("x.txt", "ok"),
                              ("x.csv", "a,b\n1,contact%40example.invalid")):
                out = Path(folder) / name
                out.write_text(raw, encoding="utf-8")
                with self.assertRaisesRegex(ValueError, "^PUBLICATION_CHECK_FAILED$"):
                    validate_outputs([out])
            out = Path(folder) / "other.json"
            out.symlink_to(Path(folder) / "absent")
            with self.assertRaisesRegex(ValueError, "^PUBLICATION_CHECK_FAILED$"):
                validate_outputs([out])

    def test_every_publish_step_checks_the_same_files_it_stages(self):
        from publication_guard import validate_outputs
        for workflow in ("live_data_collection", "niche_context"):
            text = (ROOT / ".github/workflows" / (workflow + ".yml")).read_text()
            guard = 'python -B publication_guard.py "$@"'
            self.assertEqual(text.count(guard), 1)
            self.assertLess(text.index(guard), text.index('for file in "$@"; do'))
            self.assertLess(text.index('for file in "$@"; do'), text.index('git add -- "$file"'))
            files = text.split("set -- ", 1)[1].splitlines()[0].split()
            validate_outputs([ROOT / file for file in files])
            if workflow == "live_data_collection":
                self.assertLess(text.index("publication_guard.py daily_collection_status.json"),
                                text.index("git add -- daily_collection_status.json"))
                self.assertIn("live_core_data.json", files)
                self.assertIn("live_signals.json", files)
            else:
                self.assertIn("research_data/niche_ecb_est.csv", files)


class OperatorSessionTests(unittest.TestCase):
    def test_submit_consumes_password_and_only_authorizes_submitting_session(self):
        import operator_access as access
        expected = CANARY + "-ä"
        for supplied in (None, True, "", "wrong", expected):
            state = {"operator_authorized":True, "operator_password":supplied}
            self.assertFalse(access.authorized(state, expected))
            access.submit(state, expected)
            self.assertNotIn("operator_password", state)
            self.assertNotIn(expected, repr(state))
            self.assertEqual(access.authorized(state, expected), supplied == expected)
            self.assertFalse(access.authorized({}, expected))
        first = state[access._PROOF]
        other = {"operator_password":expected}
        access.submit(other, expected)
        self.assertNotEqual(first, other[access._PROOF])
        access.logout(state)
        self.assertFalse(access.authorized(state, expected))
        self.assertTrue(access.authorized(other, expected))

    def test_malformed_proof_rotation_and_logout_revoke_private_controls(self):
        import operator_access as access
        for invalid in (False, True, {}, (b"",), (bytes(32),bytes(32)), (None, CANARY)):
            self.assertFalse(access.authorized({access._PROOF:invalid}, CANARY))
        for replacement in (None, "", "short", CANARY+"-rotated"):
            state = {"operator_password":CANARY, "sidebar_base":"EUR"}
            access.submit(state, CANARY)
            self.assertTrue(access.authorized(state, CANARY))
            state.update(manual_rate_CAD=0, emergency_manual_rates_override=True,
                         ecb_reference_csv="sensitive", surprise_poll="sensitive", cot_m_source_new="sensitive")
            self.assertFalse(access.authorized(state, replacement))
            self.assertEqual(state, {"sidebar_base":"EUR"})
            self.assertFalse(access.authorized(state, CANARY))
        for disabled in (None, "", "short"):
            state = {"operator_password":disabled}
            access.submit(state, disabled)
            self.assertFalse(access.authorized(state, disabled))

    def test_cache_clear_rechecks_authorization_in_callback(self):
        import operator_access as access
        tree = ast.parse((ROOT / "app.py").read_text())
        nodes = [n for n in tree.body if isinstance(n, ast.FunctionDef)
                 and n.name in ("operator_is_authorized", "clear_operator_cache")]
        clear = Mock()
        state = {"operator_password":CANARY}
        ns = dict(st=SimpleNamespace(session_state=state,cache_data=SimpleNamespace(clear=clear)),
                  load_api_key=lambda name:CANARY)
        exec(compile(ast.Module(body=nodes,type_ignores=[]), "<cache-control>", "exec"), ns)
        ns["clear_operator_cache"]()
        clear.assert_not_called()
        access.submit(state,CANARY)
        ns["clear_operator_cache"]()
        clear.assert_called_once_with()
        access.logout(state)
        ns["clear_operator_cache"]()
        clear.assert_called_once_with()


if __name__ == "__main__":
    unittest.main()
