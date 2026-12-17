"""search-log cap: newest runs stay, older runs spill to the JSONL archive (RC1-839)."""
import contextlib
import io
import json
import tempfile
import unittest
from pathlib import Path

import _fixtures  # noqa: F401  (path setup)
from _fixtures import write_data_dir
import pipeline


def _run_entry(i):
    return {"date": f"2026-01-{i:02d}", "counts": {"n": i}}


class AppendRunLogTests(unittest.TestCase):
    def setUp(self):
        self._orig_data = pipeline.DATA
        self._tmp = tempfile.TemporaryDirectory()
        pipeline.DATA = write_data_dir(self._tmp.name)
        self.archive = pipeline.DATA / "logs" / "search-log-archive.jsonl"

    def tearDown(self):
        pipeline.DATA = self._orig_data
        self._tmp.cleanup()

    def test_under_cap_appends_without_archiving(self):
        sl = {"schemaVersion": 1, "runs": [_run_entry(i) for i in range(1, 4)]}
        pipeline.append_run_log(sl, _run_entry(4))
        written = json.loads((pipeline.DATA / "search-log.json").read_text())
        self.assertEqual(len(written["runs"]), 4)
        self.assertEqual(written["runs"][-1]["date"], "2026-01-04")
        self.assertFalse(self.archive.exists())

    def test_over_cap_spills_oldest_to_archive(self):
        cap = pipeline.SEARCH_LOG_KEEP_RUNS
        sl = {"schemaVersion": 1, "runs": [_run_entry(i % 99) for i in range(cap + 2)]}
        first_kept = sl["runs"][3]
        pipeline.append_run_log(sl, {"date": "2026-12-17", "counts": {}})
        written = json.loads((pipeline.DATA / "search-log.json").read_text())
        self.assertEqual(len(written["runs"]), cap)
        self.assertEqual(written["runs"][0], first_kept)      # oldest kept, order intact
        self.assertEqual(written["runs"][-1]["date"], "2026-12-17")
        lines = self.archive.read_text().strip().splitlines()
        self.assertEqual(len(lines), 3)                        # the overflow, oldest first
        self.assertEqual(json.loads(lines[0]), _run_entry(0))

    def test_archive_appends_across_calls(self):
        cap = pipeline.SEARCH_LOG_KEEP_RUNS
        sl = {"schemaVersion": 1, "runs": [_run_entry(i % 99) for i in range(cap)]}
        pipeline.append_run_log(sl, {"date": "a", "counts": {}})
        pipeline.append_run_log(sl, {"date": "b", "counts": {}})
        lines = self.archive.read_text().strip().splitlines()
        self.assertEqual(len(lines), 2)                        # one spilled per call


class SourceHealthPrevRunsTests(unittest.TestCase):
    """report_source_health takes the already-loaded runs instead of re-reading disk."""

    def test_streak_counted_from_prev_runs(self):
        log = {"sources": [{"watchlist": "BadCo", "ats": "greenhouse", "slug": "badco",
                            "status": "error", "error": "HTTP 404"}]}
        prev = [{"sources": [{"watchlist": "BadCo", "ats": "greenhouse", "slug": "badco",
                              "status": "error", "error": "HTTP 404"}]}]
        with contextlib.redirect_stdout(io.StringIO()):
            pipeline.report_source_health(log, prev_runs=prev)
        self.assertEqual(log["sources"][0]["failStreak"], 2)
