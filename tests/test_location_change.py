"""RC1-843: a re-seen posting cannot hand a stored role an out-of-scope location.

Two paths. A sibling posting (same slug id, urls that can't prove it's the same
posting) with a different location must not overwrite the stored role at all.
The stored posting itself genuinely changing location (same url) is adopted, but
the role is re-tested against the location rule and evicted to archive.json when
it no longer qualifies — unless the user decided on it or saved it.
"""
import contextlib
import io
import json
import tempfile
import unittest

import _fixtures  # noqa: F401
from _fixtures import make_profile, write_data_dir
import pipeline


def _gh_payload(title, url, location, content="<p>Drive cross-functional delivery.</p>"):
    return {"jobs": [{
        "id": 9, "title": title, "absolute_url": url,
        "updated_at": pipeline.TODAY + "T10:00:00Z",
        "location": {"name": location}, "content": content,
    }]}


def _role(**over):
    role = {
        "id": "acme-senior-technical-program-manager",
        "company": "Acme", "title": "Senior Technical Program Manager",
        "url": "https://job-boards.greenhouse.io/acme/jobs/9",
        "atsUrl": "https://job-boards.greenhouse.io/acme/jobs/9", "sourceUrl": "",
        "location": "New York, NY", "remoteStatus": "onsite",
        "matchPercent": 84, "foundDate": pipeline.TODAY,
        "fullDescription": "Drive cross-functional delivery.",
        "skillMatch": {"matched": ["delivery"], "gaps": [], "rationale": "cached"},
    }
    role.update(over)
    return role


class LocationChangeTests(unittest.TestCase):
    def setUp(self):
        self._orig_data = pipeline.DATA
        self._orig_http = pipeline.http_get_json
        self._tmp = tempfile.TemporaryDirectory()
        self.search = {"schemaVersion": 2, "searches": [],
                       "watchlist": [{"company": "Acme", "ats": "greenhouse", "slug": "acme"}]}

    def tearDown(self):
        pipeline.DATA = self._orig_data
        pipeline.http_get_json = self._orig_http
        self._tmp.cleanup()

    def _run(self, *, role, payload, state=None):
        jobs = {"schemaVersion": 2, "roles": [role], "meta": {}}
        pipeline.DATA = write_data_dir(self._tmp.name, jobs=jobs, state=state,
                                       search=self.search)
        pipeline.http_get_json = lambda url, **kw: payload
        with contextlib.redirect_stdout(io.StringIO()):
            pipeline.run(dry_run=False, max_age_days=365)
        board = json.loads((pipeline.DATA / "jobs.json").read_text())["roles"]
        arch_path = pipeline.DATA / "archive.json"
        archived = (json.loads(arch_path.read_text())["roles"]
                    if arch_path.exists() else [])
        return board, archived

    def test_same_posting_moving_abroad_is_evicted(self):
        # The stored posting itself (identical url) now reads "Tokyo": the change
        # is adopted, the role fails the location rule, and it leaves the board
        # for the archive with its cached assessment intact.
        payload = _gh_payload("Senior Technical Program Manager",
                              "https://job-boards.greenhouse.io/acme/jobs/9", "Tokyo")
        board, archived = self._run(role=_role(), payload=payload)
        self.assertEqual(board, [])
        self.assertEqual(len(archived), 1)
        self.assertIn("locationNonUS", archived[0]["archivedReason"])
        self.assertIn("location changed on re-seen posting", archived[0]["archivedReason"])
        self.assertEqual(archived[0]["skillMatch"]["rationale"], "cached")
        rejects = (pipeline.DATA / "logs" / f"rejects-{pipeline.TODAY}.jsonl")
        self.assertIn("locationNonUS", rejects.read_text())

    def test_sibling_posting_cannot_overwrite_the_stored_location(self):
        # Same slug id, but the stored role has no url to prove identity and the
        # incoming posting names a different place: it is a sibling listing
        # (Braze's Tokyo TAM vs the NYC TAM row), so the stored role keeps its
        # location and stays on the board.
        payload = _gh_payload("Senior Technical Program Manager",
                              "https://job-boards.greenhouse.io/acme/jobs/9", "Tokyo")
        board, archived = self._run(role=_role(url="", atsUrl=""), payload=payload)
        self.assertEqual(len(board), 1)
        self.assertEqual(board[0]["location"], "New York, NY")
        self.assertEqual(archived, [])

    def test_decided_role_is_never_evicted(self):
        state = {"schemaVersion": 1,
                 "jobs": {"acme-senior-technical-program-manager": {"status": "applied"}}}
        payload = _gh_payload("Senior Technical Program Manager",
                              "https://job-boards.greenhouse.io/acme/jobs/9", "Tokyo")
        board, archived = self._run(role=_role(), payload=payload, state=state)
        self.assertEqual(len(board), 1)
        self.assertEqual(board[0]["location"], "Tokyo")   # data updated...
        self.assertEqual(archived, [])                    # ...but never evicted

    def test_user_saved_role_is_never_evicted(self):
        payload = _gh_payload("Senior Technical Program Manager",
                              "https://job-boards.greenhouse.io/acme/jobs/9", "Tokyo")
        board, archived = self._run(role=_role(userSaved=True), payload=payload)
        self.assertEqual(len(board), 1)
        self.assertEqual(archived, [])

    def test_archived_role_is_not_readmitted_by_the_sweep(self):
        # RC1-843: refilter archived the role on its enriched content; the
        # posting is still live and the fresh payload is thinner. The sweep must
        # not wave it back onto the board.
        archived = _role(location="Tokyo", archivedReason="locationNonUS: outside US remote scope",
                         archivedDate=pipeline.TODAY)
        payload = _gh_payload("Senior Technical Program Manager",
                              "https://job-boards.greenhouse.io/acme/jobs/9",
                              "Remote - US")   # thin fresh copy WOULD pass the cascade
        jobs = {"schemaVersion": 2, "roles": [], "meta": {}}
        pipeline.DATA = write_data_dir(self._tmp.name, jobs=jobs, search=self.search)
        (pipeline.DATA / "archive.json").write_text(json.dumps(
            {"schemaVersion": 1, "roles": [archived], "meta": {}}))
        pipeline.http_get_json = lambda url, **kw: payload
        with contextlib.redirect_stdout(io.StringIO()):
            pipeline.run(dry_run=False, max_age_days=365)
        board = json.loads((pipeline.DATA / "jobs.json").read_text())["roles"]
        self.assertEqual(board, [])
        rejects = (pipeline.DATA / "logs" / f"rejects-{pipeline.TODAY}.jsonl").read_text()
        self.assertIn("archivedDuplicate", rejects)
        self.assertIn("locationNonUS", rejects)   # the detail names the old reason

    def test_user_save_overrides_the_archive(self):
        # The user deliberately saving an archived role is a decision, like the
        # cascade override trusted sources already get.
        profile = make_profile()
        profile.setdefault("matching", {})["trustedSources"] = ["linkedinSaved"]
        archived = _role(location="Tokyo", archivedReason="locationNonUS: outside US remote scope")
        jobs = {"schemaVersion": 2, "roles": [], "meta": {}}
        pipeline.DATA = write_data_dir(self._tmp.name, jobs=jobs, profile=profile,
                                       search={"schemaVersion": 2, "searches": [],
                                               "watchlist": []})
        (pipeline.DATA / "archive.json").write_text(json.dumps(
            {"schemaVersion": 1, "roles": [archived], "meta": {}}))
        inbox = pipeline.DATA / "inbox"
        inbox.mkdir(exist_ok=True)
        (inbox / "linkedin-test.json").write_text(json.dumps([{
            "title": "Senior Technical Program Manager", "company": "Acme",
            "url": "https://job-boards.greenhouse.io/acme/jobs/9",
            "location": "New York, NY", "source": "linkedinSaved"}]))
        with contextlib.redirect_stdout(io.StringIO()):
            pipeline.run(dry_run=False, max_age_days=365)
        board = json.loads((pipeline.DATA / "jobs.json").read_text())["roles"]
        self.assertEqual(len(board), 1)
        self.assertTrue(board[0].get("userSaved"))

    def test_domestic_location_change_is_kept_and_rescored(self):
        payload = _gh_payload("Senior Technical Program Manager",
                              "https://job-boards.greenhouse.io/acme/jobs/9",
                              "Remote - US")
        board, archived = self._run(role=_role(), payload=payload)
        self.assertEqual(len(board), 1)
        self.assertEqual(board[0]["location"], "Remote - US")
        self.assertEqual(archived, [])


if __name__ == "__main__":
    unittest.main()
