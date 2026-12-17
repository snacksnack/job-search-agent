"""serve.py parsed-JSON cache: reparse only when the file changes (RC1-838)."""
import json
import tempfile
import unittest
from pathlib import Path

import _fixtures  # noqa: F401  (path setup)
import serve


class JsonCacheTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        data = Path(self._tmp.name) / "data"
        data.mkdir(parents=True)
        self.jobs_path = data / "jobs.json"
        self.jobs_path.write_text(json.dumps({"roles": [{"id": "r1"}]}), encoding="utf-8")
        self._orig = serve.JOBS_PATH
        serve.JOBS_PATH = self.jobs_path
        self.cache = serve._JsonCache(lambda: serve.JOBS_PATH, {"roles": []})

    def tearDown(self):
        serve.JOBS_PATH = self._orig
        self._tmp.cleanup()

    def test_unchanged_file_returns_the_same_parse(self):
        self.assertIs(self.cache.get(), self.cache.get())

    def test_reloads_after_an_atomic_write(self):
        self.cache.get()
        serve.atomic_write_json(self.jobs_path, {"roles": [{"id": "r2"}]})
        self.assertEqual(self.cache.get()["roles"][0]["id"], "r2")

    def test_missing_file_returns_default(self):
        serve.JOBS_PATH = self.jobs_path.with_name("absent.json")
        self.assertEqual(self.cache.get(), {"roles": []})

    def test_repointed_path_invalidates(self):
        self.cache.get()
        other = self.jobs_path.with_name("other.json")
        other.write_text(json.dumps({"roles": [{"id": "rX"}]}), encoding="utf-8")
        serve.JOBS_PATH = other
        self.assertEqual(self.cache.get()["roles"][0]["id"], "rX")


class EnqueueUsesCacheTests(unittest.TestCase):
    """_enqueue's role lookup goes through the cache and sees fresh writes."""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        data = Path(self._tmp.name) / "data"
        data.mkdir(parents=True)
        serve.atomic_write_json(data / "jobs.json", {"roles": [
            {"id": "r1", "company": "Acme", "title": "Technical Program Manager",
             "atsUrl": "https://job-boards.greenhouse.io/acme/jobs/1"},
        ]})
        self._orig = (serve.JOBS_PATH, serve.QUEUE_PREP_PATH)
        serve.JOBS_PATH = data / "jobs.json"
        serve.QUEUE_PREP_PATH = data / "queue" / "interview-prep.json"

    def tearDown(self):
        serve.JOBS_PATH, serve.QUEUE_PREP_PATH = self._orig
        self._tmp.cleanup()

    def test_enqueue_sees_role_added_after_first_read(self):
        serve.queue_interview_prep("r1")            # primes the cache
        jobs = json.loads(serve.JOBS_PATH.read_text())
        jobs["roles"].append({"id": "r2", "company": "Beta",
                              "title": "Solutions Engineer", "atsUrl": "https://x"})
        serve.atomic_write_json(serve.JOBS_PATH, jobs)
        n = serve.queue_interview_prep("r2")        # mtime changed -> reparse
        self.assertEqual(n, 2)
