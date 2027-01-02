"""Exercise the actual COT UI and CME renderer offline, without importing app."""
import ast
from datetime import datetime, timedelta, timezone
from pathlib import Path
import re
from types import SimpleNamespace
import unittest
from unittest.mock import MagicMock, Mock, patch


TREE = ast.parse(Path(__file__).with_name("app.py").read_text())
EXPECTED_LINKS = {
    "FedWatch: Zinserwartungen": "https://www.cmegroup.com/markets/interest-rates/cme-fedwatch-tool",
    "FX-Volumen und Open Interest": "https://www.cmegroup.com/market-data/browse-data/fx-volume.html",
    "FX-Märkte und CVOL": "https://www.cmegroup.com/markets/fx",
    "COT-Analyse: QuikStrike": "https://www.cmegroup.com/tools-information/quikstrike/commitment-of-traders.html?pid=350",
}


def load_renderer(ui):
    renderer = next(node for node in ast.walk(TREE)
                    if isinstance(node, ast.FunctionDef)
                    and node.name == "render_cme_context_links")
    namespace = {"st": ui}
    exec(compile(ast.Module(body=[renderer], type_ignores=[]),
                 "<isolated-cme-renderer>", "exec"), namespace)
    return namespace["render_cme_context_links"]


class CMEContextLinksTests(unittest.TestCase):
    def setUp(self):
        # Fail on network use even if the isolated UI acquires an accidental import.
        for target in ("socket.socket", "socket.create_connection",
                       "socket.getaddrinfo", "urllib.request.urlopen"):
            guard = patch(target, side_effect=AssertionError("offline UI: no network"))
            guard.start()
            self.addCleanup(guard.stop)

    def assert_links(self, ui):
        calls = ui.markdown.call_args_list
        self.assertEqual(len(calls), 4)
        rendered = {}
        for call in calls:
            self.assertEqual(call.kwargs, {})
            self.assertEqual(len(call.args), 1)
            match = re.fullmatch(r"\[([^\]]+)\]\((https://[^\s]+)\)", call.args[0])
            self.assertIsNotNone(match, "CME context must use plain links, not embeds")
            rendered[match.group(1)] = match.group(2)
        self.assertEqual(rendered, EXPECTED_LINKS)

    def test_renderer_only_emits_plain_links_and_access_notice(self):
        ui = Mock(spec=["subheader", "caption", "markdown"])
        load_renderer(ui)()
        self.assert_links(ui)
        ui.subheader.assert_called_once_with("Ergänzende CME-Analysen")
        notice = ui.caption.call_args.args[0]
        self.assertIn("Externe CME-Analysen", notice)
        self.assertIn("ggf. ist ein kostenloses Konto erforderlich", notice)
        self.assertIn("Kein Datenimport", notice)
        self.assertIn("keine Daten- oder Lizenzfreigabe", notice)

    def test_actual_cot_tab_renders_links_with_cached_rows_and_honest_caption(self):
        tab = next(node for node in ast.walk(TREE) if isinstance(node, ast.With)
                   and any(isinstance(item.context_expr, ast.Name)
                           and item.context_expr.id == "tab11" for item in node.items))
        ui = MagicMock()
        ui.selectbox.side_effect = lambda label, choices, **kwargs: choices[0]
        ui.button.return_value = False
        table = Mock()
        cached_frame = MagicMock()
        cached_frame.__getitem__.return_value = cached_frame
        dataframe = Mock(return_value=cached_frame)
        rows = [{
            "Währung": "JPY", "Perzentil": "52.0%",
            "Bericht (As-of)": "2026-12-01", "Stichprobe": 156,
            "Planmäßiger Termin": "2026-12-04 20:30 UTC",
            "Amtlicher Abruf": "2026-12-05 08:00 UTC",
            "Quelle": "CFTC Legacy (synthetische Testzeile)",
            "Status / Warnung": "Mit erwartetem Bericht abgeglichen", "status": "VALID",
        }]
        columns = ["Währung", "Perzentil", "Bericht (As-of)", "Stichprobe",
                   "Planmäßiger Termin", "Amtlicher Abruf", "Quelle", "Status / Warnung",
                   "Netto (Kontrakte)", "Änderung zur Vorwoche", "Vorwoche (As-of)"]
        provider = Mock(side_effect=AssertionError("cached COT must not fetch data"))
        namespace = {
            "st": ui, "tab11": MagicMock(),
            "render_cme_context_links": load_renderer(ui),
            "CURRENCIES": {"JPY": {}},
            "_live_cot_now": lambda: datetime(2026, 12, 6, tzinfo=timezone.utc),
            "timedelta": timedelta,
            "operator_is_authorized": lambda: False,
            "cot_live_rows": rows, "get_live_cot_rows": provider,
            "pd": SimpleNamespace(DataFrame=dataframe),
            "render_table": table,
        }
        exec(compile(ast.Module(body=[tab], type_ignores=[]),
                     "<isolated-cot-tab>", "exec"), namespace)
        self.assert_links(ui)
        provider.assert_not_called()
        table.assert_called_once()
        dataframe.assert_called_once_with(rows)
        cached_frame.__getitem__.assert_called_once_with(columns)
        self.assertEqual(table.call_args.kwargs["display_columns"], (0, 1, 8, 9, 2, 10, 3, 7))
        captions = [call.args[0] for call in ui.caption.call_args_list]
        cot_caption = next(text for text in captions if text.startswith("COT-Kontext:"))
        self.assertIn("erwarteten planmäßigen CFTC-Bericht", cot_caption)
        self.assertIn("tatsächliche Veröffentlichungszeit bleibt unbekannt", cot_caption)
        self.assertNotIn("100%", cot_caption)
        self.assertNotIn("TradingView", " ".join(str(call) for call in ui.mock_calls))

        sidebar = next(node for node in ast.walk(TREE) if isinstance(node, ast.With)
                       and any(isinstance(item.context_expr, ast.Call)
                               and item.context_expr.args
                               and isinstance(item.context_expr.args[0], ast.Constant)
                               and item.context_expr.args[0].value == "COT-Status"
                               for item in node.items))
        table.reset_mock()
        dataframe.reset_mock()
        cached_frame.reset_mock()
        namespace["get_live_cot_rows"] = Mock(return_value=rows)
        exec(compile(ast.Module(body=[sidebar], type_ignores=[]),
                     "<isolated-cot-sidebar>", "exec"), namespace)
        dataframe.assert_called_once_with(rows)
        cached_frame.__getitem__.assert_called_once_with(columns)
        table.assert_called_once()
        sidebar_columns = table.call_args.kwargs["display_columns"]
        self.assertEqual([columns[i] for i in sidebar_columns],
                         ["Währung", "Perzentil", "Status / Warnung"])


if __name__ == "__main__":
    unittest.main()
