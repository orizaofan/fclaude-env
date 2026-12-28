import asyncio
import os
import sys
import tempfile
from unittest.mock import patch
import unittest
from pathlib import Path
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from gateway.view_budget import WebHistoryBudget


class Cache:
    def __init__(self, flows):
        self.flows = flows
        self.batch_sizes = []

    def resolve(self, spec):
        assert spec == "@all"
        return list(self.flows)

    def remove(self, flows):
        self.batch_sizes.append(len(flows))
        for flow in flows:
            self.flows.remove(flow)


def record(i, size=0, **attrs):
    return SimpleNamespace(**dict(dict(id=i, live=False, marked=False, intercepted=False, killable=False,
                                      request=SimpleNamespace(raw_content=bytes(size))), **attrs))


class BudgetTests(unittest.TestCase):
    def test_limit_excludes_live_intercepted_and_marked(self):
        items = [record(i, **{key: True}) for i, key in enumerate(("live", "marked", "intercepted", "killable"))]
        cache = Cache(items + [record(i) for i in range(4, 21)])
        budget = WebHistoryBudget()
        budget.max_entries = 3
        self.assertEqual(budget.trim(cache), 14)
        self.assertEqual(cache.batch_sizes, [1] * 14)
        self.assertEqual([f.id for f in cache.flows], [0, 1, 2, 3, 18, 19, 20])
        self.assertEqual(budget.trim(cache), 0)
        self.assertEqual(cache.batch_sizes, [1] * 14)

    def test_payload_budget_and_large_upload(self):
        budget = WebHistoryBudget()
        budget.max_bytes = 12
        cache = Cache([record(1, 1), record(2, 20), record(3, 3, response=SimpleNamespace(raw_content=b"abc")),
                       record(4, 2, websocket=SimpleNamespace(messages=[SimpleNamespace(content=b"test")]))])
        self.assertEqual(budget.trim(cache), 2)
        self.assertEqual([f.id for f in cache.flows], [3, 4])

    def test_null_messages_and_content_are_safe(self):
        flow = record(1, 3, messages=None, websocket=SimpleNamespace(messages=[SimpleNamespace(content=None), SimpleNamespace(content=b"ab")]))
        self.assertEqual(WebHistoryBudget.payload_size(flow), 5)

    def test_timer_stops_on_unload(self):
        async def run():
            budget = WebHistoryBudget()
            budget._schedule(Cache([]))
            handle = budget._timer
            budget.done()
            self.assertTrue(handle.cancelled())
            budget._schedule(Cache([]))
            self.assertIsNone(budget._timer)
        asyncio.run(run())

    def test_no_bulk_alerts_with_real_view(self):
        from mitmproxy import http
        from mitmproxy.addons.view import View

        view = View()
        for _ in range(5):
            flow = http.HTTPFlow(None, None)
            flow.request = http.Request.make("GET", "https://example.invalid/")
            flow.response = http.Response.make(200, b"abc")
            flow.live = False
            view.add([flow])
        budget = WebHistoryBudget()
        budget.max_entries = 2
        with self.assertNoLogs(level="INFO"):
            self.assertEqual(budget.trim(view), 3)
        self.assertEqual(view.store_count(), 2)

    def test_builtin_budget_wins_over_legacy_mounts(self):
        import importlib

        addons_dir = str(Path(__file__).resolve().parents[1] / "addons")
        with tempfile.TemporaryDirectory() as td, patch.object(sys, "path", [addons_dir, *sys.path]), \
                patch.dict(os.environ, FCLAUDE_PRIVATE_ADDONS_DIR=td), patch.dict(sys.modules):
            sys.modules.pop("gateway_addons", None)
            gateway = importlib.import_module("gateway_addons")

            def assert_builtin(loaded):
                budgets = [a for a in loaded if getattr(a, "name", None) == WebHistoryBudget.name]
                self.assertEqual(len(budgets), 1)
                self.assertIs(type(budgets[0]), gateway.WebHistoryBudget)

            assert_builtin(gateway.addons)
            # Stale code at the old installation path must never execute.
            (Path(td) / "view_budget.py").write_text("raise RuntimeError('obsolete copy')\n")
            assert_builtin(gateway.build_addons(td))
            (Path(td) / "renamed.py").write_text(
                "class LegacyBudget:\n"
                "    name = 'prism_web_history_budget'\n"
                "class Extra:\n"
                "    name = 'unrelated'\n"
                "addons.extend([LegacyBudget(), Extra()])\n"
            )
            loaded = gateway.build_addons(td)
            assert_builtin(loaded)
            self.assertEqual(sum(getattr(a, "name", None) == "unrelated" for a in loaded), 1)
