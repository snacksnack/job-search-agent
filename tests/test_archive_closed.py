"""Long-closed undecided roles move to archive.json; jobs.json writes compact (RC1-842)."""
import contextlib
import datetime
import io
import json
import tempfile
import unittest
from pathlib import Path

import _fixtures  # noqa: F401  (path setup)
from _fixtures import make_profile, write_data_dir
import pipeline


def _quiet(fn, *args, **kwargs):
    with contextlib.redirect_stdout(io.StringIO()):
        return fn(*args, **kwargs)


def _role(rid, **over):
    r = {"id": rid, "company": f"Co-{rid}", "title": "Senior Technical Program Manager",
         "url": f"https://example.com/{rid}", "atsUrl": "", "sourceUrl": "",
         "location": "Remote - US", "matchPercent": 70, "foundDate": pipeline.TODAY,
         "fullDescription": "Drive cross-functional delivery."}
    r.update(over)
    return r


class ArchiveLongClosedTests(unittest.TestCase):
    def setUp(self):
        self._orig_data = pipeline.DATA
        self._tmp = tempfile.TemporaryDirectory()
        today = datetime.date.fromisoformat(pipeline.TODAY)
        self.long_ago = (today - datetime.timedelta(
            days=pipeline.ARCHIVE_CLOSED_AFTER_DAYS + 30)).isoformat()
        yesterday = (today - datetime.timedelta(days=1)).isoformat()
        jobs = {"schemaVersion": 2, "roles": [
            _role("a-old", closed=True, closedDate=self.long_ago,
                  skillMatch={"matched": ["Python"], "assessedBy": "sonnet"}),
            _role("b-decided", closed=True, closedDate=self.long_ago),
            _role("c-recent", closed=True, closedDate=yesterday),
            _role("d-open"),
        ], "meta": {}}
        state = {"schemaVersion": 1, "jobs": {"b-decided": {"status": "applied"}}}
        pipeline.DATA = write_data_dir(self._tmp.name, jobs=jobs, state=state)

    def tearDown(self):
        pipeline.DATA = self._orig_data
        self._tmp.cleanup()

    def _board_ids(self):
        return {r["id"] for r in json.loads(
            (pipeline.DATA / "jobs.json").read_text())["roles"]}

    def test_only_long_closed_undecided_roles_are_archived(self):
        _quiet(pipeline.run, dry_run=False, max_age_days=1)
        self.assertEqual(self._board_ids(), {"b-decided", "c-recent", "d-open"})
        archived = json.loads((pipeline.DATA / "archive.json").read_text())["roles"]
        self.assertEqual([r["id"] for r in archived], ["a-old"])
        self.assertTrue(archived[0]["archivedReason"].startswith("archivedClosed"))
        # the cached assessment travels with the role -- never deleted
        self.assertEqual(archived[0]["skillMatch"]["assessedBy"], "sonnet")

    def test_the_eviction_is_explainable_from_the_rejects_log(self):
        _quiet(pipeline.run, dry_run=False, max_age_days=1)
        path = pipeline.DATA / "logs" / f"rejects-{pipeline.TODAY}.jsonl"
        lines = [json.loads(x) for x in path.read_text().splitlines()]
        self.assertIn(("a-old", "archivedClosed"),
                      [(x["id"], x["reason"]) for x in lines])

    def test_dry_run_archives_nothing(self):
        before = (pipeline.DATA / "jobs.json").read_text()
        _quiet(pipeline.run, dry_run=True, max_age_days=1)
        self.assertEqual((pipeline.DATA / "jobs.json").read_text(), before)
        self.assertFalse((pipeline.DATA / "archive.json").exists())


class WriteJobsTests(unittest.TestCase):
    def setUp(self):
        self._orig_data = pipeline.DATA
        self._tmp = tempfile.TemporaryDirectory()
        pipeline.DATA = write_data_dir(self._tmp.name)

    def tearDown(self):
        pipeline.DATA = self._orig_data
        self._tmp.cleanup()

    def test_compact_write_roundtrips_and_counts(self):
        jobs = {"schemaVersion": 2, "roles": [_role("r1"), _role("r2")], "meta": {}}
        pipeline.write_jobs(jobs)
        text = (pipeline.DATA / "jobs.json").read_text()
        self.assertNotIn("\n  ", text)                 # no indent whitespace
        loaded = json.loads(text)
        self.assertEqual(len(loaded["roles"]), 2)
        self.assertEqual(loaded["meta"]["totalRoles"], 2)


class TitlePrepCacheTests(unittest.TestCase):
    def test_same_content_reuses_prep_and_edits_invalidate(self):
        profile = make_profile()
        first = pipeline._title_prep(profile)
        self.assertIs(first, pipeline._title_prep(profile))
        profile["matching"].setdefault("alwaysIncludeTitles", []).append("Deployment Lead")
        second = pipeline._title_prep(profile)
        self.assertIsNot(first, second)
        self.assertIn("deployment lead", second["always"])
        ok, reason = pipeline.title_decision("Deployment Lead, EMEA", profile)
        self.assertTrue(ok)
