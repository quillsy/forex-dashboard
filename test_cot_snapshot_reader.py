"""Exercise the actual UI snapshot reader with only synthetic local artifacts."""
import ast
import copy
from datetime import timedelta
import json
from pathlib import Path
import re
import socket
import tempfile
import time
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

import pandas as pd
import requests
import shared_snapshot
from test_cot_context import Client, NOW
from cot_context import collect_context


class SnapshotReaderTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory(prefix="cot-reader-offline-")
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name)
        self.path = self.root / "cot_context.json"
        result = collect_context(Client(), NOW, self.path)
        self.assertEqual(result["status"], "UPDATED")
        self.raw = self.path.read_bytes()
        tree = ast.parse(Path(__file__).with_name("app.py").read_text())
        node = copy.deepcopy(next(n for n in tree.body if isinstance(n, ast.FunctionDef)
                                  and n.name == "load_live_cot_context"))
        node.decorator_list = []
        self.ns = {"_live_cot_now": lambda: pd.Timestamp(NOW), "re": re, "Path": Path,
                   "time": time, "__file__": str(self.root / "app.py"),
                   "live_data": SimpleNamespace(runtime_directory=lambda: self.root)}
        exec(compile(ast.Module(body=[node], type_ignores=[]), "<actual-cot-reader>", "exec"), self.ns)
        for owner, name in ((requests.adapters.HTTPAdapter, "send"), (socket, "getaddrinfo"),
                            (socket.socket, "connect"), (socket, "create_connection")):
            guard = patch.object(owner, name, side_effect=AssertionError("OFFLINE_NETWORK_ATTEMPT"))
            guard.start()
            self.addCleanup(guard.stop)
        self.session = Mock(headers={})

    @patch.object(shared_snapshot, "_public_raw_base", None)
    def test_selected_commit_is_the_only_remote_source(self):
        with patch.object(requests, "Session", return_value=self.session), \
             patch.object(shared_snapshot, "_get", return_value=self.raw) as get:
            result = self.ns["load_live_cot_context"]("a" * 40)
        self.assertEqual(result["weekly_as_of"], "2026-12-01")
        self.assertEqual(get.call_args.args[1], shared_snapshot.PROJECT_API + "/contents/cot_context.json?ref=" + "a" * 40)
        self.assertFalse(self.session.trust_env)
        self.session.mount.assert_called_once()
        self.session.close.assert_called_once()

    def test_invalid_revision_never_becomes_a_remote_url(self):
        with patch.object(requests, "Session") as session, patch.object(shared_snapshot, "_get") as get:
            for value in (None, "main", "../private", "https://example.invalid", "b" * 41):
                self.assertIsNone(self.ns["load_live_cot_context"](value))
        session.assert_not_called()
        get.assert_not_called()

    def test_bundled_artifact_is_validated_without_network(self):
        with patch.object(requests, "Session") as session:
            self.assertEqual(self.ns["load_live_cot_context"]("bundled")["weekly_as_of"], "2026-12-01")
            self.path.write_text('{"arbitrary":"not an official snapshot"}')
            self.assertIsNone(self.ns["load_live_cot_context"]("bundled"))
        session.assert_not_called()

    def test_retry_after_survives_reader_restarts_and_different_commits(self):
        with patch.object(requests, "Session", return_value=self.session), \
             patch.object(shared_snapshot, "_get", side_effect=shared_snapshot.Limited(NOW + timedelta(hours=1))) as get:
            self.assertIsNone(self.ns["load_live_cot_context"]("a" * 40))
            self.assertIsNone(self.ns["load_live_cot_context"]("b" * 40))
        self.assertEqual(get.call_count, 1)
        marker = json.loads((self.root / "cot-reader-cooldown.json").read_text())
        self.assertEqual(set(marker), {"retry_after_at"})


if __name__ == "__main__":
    unittest.main()
