"""reenrich skips roles whose boards the sweep just fetched (RC1-836)."""
import contextlib
import io
import json
import tempfile
import unittest
import urllib.error
from pathlib import Path

import _fixtures  # noqa: F401  (path setup)
from _fixtures import write_data_dir
import pipeline


def _quiet(fn, *args, **kwargs):
    with contextlib.redirect_stdout(io.StringIO()):
        return fn(*args, **kwargs)


class ReenrichSkipsSweptBoardsTests(unittest.TestCase):
    def setUp(self):
        self._orig_data = pipeline.DATA
        self._orig_enrich = pipeline.enrich_from_ats
        self._tmp = tempfile.TemporaryDirectory()
        jobs = {"schemaVersion": 2, "roles": [
            {"id": "acme-tpm", "company": "Acme", "title": "Senior Technical Program Manager",
             "url": "https://job-boards.greenhouse.io/acme/jobs/9",
             "atsUrl": "https://job-boards.greenhouse.io/acme/jobs/9", "sourceUrl": "",
             "location": "Remote - US", "matchPercent": 50, "foundDate": pipeline.TODAY,
             "fullDescription": "thin snippet"},
            {"id": "srco-se", "company": "SrCo", "title": "Solutions Engineer",
             "url": "https://jobs.smartrecruiters.com/SrCo/743999000111",
             "atsUrl": "https://jobs.smartrecruiters.com/SrCo/743999000111", "sourceUrl": "",
             "location": "New York, NY", "matchPercent": 60, "foundDate": pipeline.TODAY,
             "fullDescription": ""},
        ], "meta": {}}
        pipeline.DATA = write_data_dir(self._tmp.name, jobs=jobs)
        self.enriched_urls = []

        def fake_enrich(url, **kw):
            self.enriched_urls.append(url)
            return {"title": "x", "location": "Remote - US", "url": url,
                    "description": "Deploy with customers. Python, APIs.",
                    "postedDate": pipeline.TODAY, "salaryMin": None, "salaryMax": None}

        pipeline.enrich_from_ats = fake_enrich

    def tearDown(self):
        pipeline.DATA = self._orig_data
        pipeline.enrich_from_ats = self._orig_enrich
        self._tmp.cleanup()

    def test_swept_full_jd_board_is_skipped(self):
        swept = {("greenhouse", "acme"), ("smartrecruiters", "srco")}
        _quiet(pipeline.reenrich, dry_run=True, swept=swept)
        # Greenhouse role skipped (sweep carried its full JD); SmartRecruiters
        # role still enriched (its sweep row is list-only).
        self.assertEqual(self.enriched_urls,
                         ["https://jobs.smartrecruiters.com/SrCo/743999000111"])

    def test_no_swept_set_means_full_reenrich(self):
        _quiet(pipeline.reenrich, dry_run=True)
        self.assertEqual(len(self.enriched_urls), 2)

    def test_unswept_board_is_still_enriched(self):
        _quiet(pipeline.reenrich, dry_run=True, swept={("greenhouse", "otherco")})
        self.assertEqual(len(self.enriched_urls), 2)


class RunFillsSweptTests(unittest.TestCase):
    """run() reports the successfully swept boards; failed fetches stay out."""

    def setUp(self):
        self._orig_data = pipeline.DATA
        self._orig_http = pipeline.http_get_json
        self._tmp = tempfile.TemporaryDirectory()
        search = {"schemaVersion": 2, "searches": [], "watchlist": [
            {"company": "Acme", "ats": "greenhouse", "slug": "acme"},
            {"company": "BadCo", "ats": "greenhouse", "slug": "badco"},
        ]}
        pipeline.DATA = write_data_dir(self._tmp.name, search=search)

        def fake_http(url, timeout=20):
            if "badco" in url:
                raise urllib.error.HTTPError(url, 404, "not found", None, None)
            return {"jobs": [{"id": 1, "title": "Senior Technical Program Manager",
                              "absolute_url": "https://job-boards.greenhouse.io/acme/jobs/1",
                              "updated_at": pipeline.TODAY + "T10:00:00Z",
                              "location": {"name": "Remote - US"},
                              "content": "<p>Drive cross-functional delivery.</p>"}]}

        pipeline.http_get_json = fake_http

    def tearDown(self):
        pipeline.DATA = self._orig_data
        pipeline.http_get_json = self._orig_http
        self._tmp.cleanup()

    def test_only_successful_boards_are_reported_swept(self):
        swept = set()
        _quiet(pipeline.run, dry_run=True, max_age_days=1, swept=swept)
        self.assertEqual(swept, {("greenhouse", "acme")})
