"""backup_sources: gzipped snapshots, unchanged files skipped, pruning (RC1-841)."""
import contextlib
import gzip
import io
import json
import tempfile
import unittest
from pathlib import Path

import _fixtures  # noqa: F401  (path setup)
from _fixtures import write_data_dir
import pipeline


def _quiet(fn, *args, **kwargs):
    with contextlib.redirect_stdout(io.StringIO()):
        return fn(*args, **kwargs)


class BackupSourcesTests(unittest.TestCase):
    def setUp(self):
        self._orig_data = pipeline.DATA
        self._tmp = tempfile.TemporaryDirectory()
        pipeline.DATA = write_data_dir(self._tmp.name)
        self.backups = pipeline.DATA / "backups"

    def tearDown(self):
        pipeline.DATA = self._orig_data
        self._tmp.cleanup()

    def _snaps(self, stem):
        return sorted(list(self.backups.glob(f"{stem}-*.json"))
                      + list(self.backups.glob(f"{stem}-*.json.gz")), key=lambda p: p.name)

    def test_first_backup_writes_gzip_roundtrip(self):
        saved = _quiet(pipeline.backup_sources)
        self.assertIn("jobs.json", saved)
        snaps = self._snaps("jobs")
        self.assertEqual(len(snaps), 1)
        self.assertTrue(snaps[0].name.endswith(".json.gz"))
        with gzip.open(snaps[0], "rb") as f:
            self.assertEqual(f.read(), (pipeline.DATA / "jobs.json").read_bytes())

    def test_unchanged_files_are_skipped_on_the_next_run(self):
        _quiet(pipeline.backup_sources)
        saved = _quiet(pipeline.backup_sources)
        self.assertEqual(saved, [])
        self.assertEqual(len(self._snaps("jobs")), 1)

    def test_changed_file_gets_a_fresh_snapshot(self):
        _quiet(pipeline.backup_sources)
        (pipeline.DATA / "jobs.json").write_text(
            json.dumps({"schemaVersion": 2, "roles": [{"id": "x"}], "meta": {}}),
            encoding="utf-8")
        saved = _quiet(pipeline.backup_sources)
        self.assertEqual(saved, ["jobs.json"])
        newest = self._snaps("jobs")[-1]
        with gzip.open(newest, "rb") as f:
            self.assertEqual(f.read(), (pipeline.DATA / "jobs.json").read_bytes())

    def test_legacy_plain_snapshot_still_counts_as_unchanged(self):
        self.backups.mkdir()
        legacy = self.backups / "jobs-20200101-000000.json"
        legacy.write_bytes((pipeline.DATA / "jobs.json").read_bytes())
        saved = _quiet(pipeline.backup_sources)
        self.assertNotIn("jobs.json", saved)
        self.assertEqual(self._snaps("jobs"), [legacy])   # no new .gz

    def test_prune_keeps_only_the_newest(self):
        self.backups.mkdir()
        for i in range(5):
            (self.backups / f"jobs-2020010{i}-000000.json").write_text(f"old{i}")
        _quiet(pipeline.backup_sources, keep=3)
        snaps = self._snaps("jobs")
        self.assertEqual(len(snaps), 3)
        self.assertTrue(snaps[-1].name.endswith(".json.gz"))  # newest is this run's
        self.assertEqual(snaps[0].name, "jobs-20200103-000000.json")
