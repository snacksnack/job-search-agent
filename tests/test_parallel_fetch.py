"""parallel_fetch and the parallelized sweep: order kept, failures isolated (RC1-837)."""
import contextlib
import io
import json
import tempfile
import threading
import unittest
import urllib.error
from pathlib import Path

import _fixtures  # noqa: F401  (path setup)
from _fixtures import write_data_dir
import pipeline


def _quiet(fn, *args, **kwargs):
    with contextlib.redirect_stdout(io.StringIO()):
        return fn(*args, **kwargs)


class ParallelFetchTests(unittest.TestCase):
    def test_results_come_back_in_input_order(self):
        items = list(range(50))
        self.assertEqual(pipeline.parallel_fetch(items, lambda i: i * 2),
                         [i * 2 for i in items])

    def test_actually_runs_on_worker_threads(self):
        names = set()
        barrier = threading.Barrier(2, timeout=5)

        def fetch(i):
            names.add(threading.current_thread().name)
            barrier.wait()      # forces two fetches to overlap in time
            return i

        pipeline.parallel_fetch([1, 2], fetch)
        self.assertEqual(len(names), 2)

    def test_single_item_stays_on_the_calling_thread(self):
        names = []
        pipeline.parallel_fetch([1], lambda i: names.append(threading.current_thread().name))
        self.assertEqual(names, [threading.current_thread().name])


class ParallelSweepTests(unittest.TestCase):
    """A failing board in the parallel sweep stays isolated, in order, explainable."""

    def setUp(self):
        self._orig_data = pipeline.DATA
        self._orig_http = pipeline.http_get_json
        self._tmp = tempfile.TemporaryDirectory()
        search = {"schemaVersion": 2, "searches": [], "watchlist": [
            {"company": "Acme", "ats": "greenhouse", "slug": "acme"},
            {"company": "BadCo", "ats": "greenhouse", "slug": "badco"},
            {"company": "Beta", "ats": "greenhouse", "slug": "beta"},
        ]}
        pipeline.DATA = write_data_dir(self._tmp.name, search=search)

        def fake_http(url, timeout=20):
            if "badco" in url:
                raise urllib.error.HTTPError(url, 404, "not found", None, None)
            slug = "acme" if "acme" in url else "beta"
            return {"jobs": [{"id": 1, "title": "Senior Technical Program Manager",
                              "absolute_url": f"https://job-boards.greenhouse.io/{slug}/jobs/1",
                              "updated_at": pipeline.TODAY + "T10:00:00Z",
                              "location": {"name": "Remote - US"},
                              "content": "<p>Drive cross-functional delivery.</p>"}]}

        pipeline.http_get_json = fake_http

    def tearDown(self):
        pipeline.DATA = self._orig_data
        pipeline.http_get_json = self._orig_http
        self._tmp.cleanup()

    def test_failure_is_isolated_and_log_order_is_stable(self):
        log = {"sources": []}
        search = json.loads((pipeline.DATA / "search.json").read_text())
        candidates, live_boards = pipeline.gather_candidates(search, log)
        self.assertEqual([s["watchlist"] for s in log["sources"]],
                         ["Acme", "BadCo", "Beta"])          # input order preserved
        self.assertEqual([s["status"] for s in log["sources"]],
                         ["ok", "error", "ok"])
        self.assertEqual(log["sources"][1]["error"], "HTTP 404")
        self.assertEqual({c[0]["company"] for c in candidates}, {"Acme", "Beta"})
        self.assertNotIn("BadCo", live_boards)               # failed fetch never diffs
