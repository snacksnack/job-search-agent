"""RC1-886: internships, and "remote" roles closed to the user's home state.

Wordings are taken from live JDs, including the ones that must keep passing.
"""
import unittest

from _fixtures import make_profile
import pipeline

TAIL = " We value curiosity, ownership and clear writing across every team."


def _role(jd, location="USA (Remote)"):
    return {"title": "Forward Deployed Engineer", "location": location,
            "fullDescription": jd + TAIL}


class Internships(unittest.TestCase):
    def test_internship_beats_always_include(self):
        for title in ("Summer Internship: Solutions Engineer",
                      "Solutions Engineer Intern",
                      "Technical Program Manager, Interns"):
            self.assertEqual(pipeline.title_decision(title, make_profile()),
                             (False, "titleMismatch: Internship"), title)

    def test_words_that_only_start_with_intern(self):
        for title in ("Technical Program Manager, Internal Tools",
                      "Solutions Engineer, International"):
            self.assertTrue(pipeline.title_decision(title, make_profile())[0], title)


class StateLists(unittest.TestCase):
    def setUp(self):
        self.profile = make_profile()
        self.profile["preferences"]["locationRule"]["homeState"] = "NY"

    def ok(self, jd, **kw):
        return pipeline.description_ok(_role(jd, **kw), self.profile)[0]

    def test_home_state_missing(self):
        self.assertFalse(self.ok(
            "Permitted to reside in the following states, pending approval from the Human "
            "Resources Department: Arizona, Connecticut, Florida, Georgia, Texas, Virginia."))
        self.assertFalse(self.ok(
            "Must be based in one of the following states: GA, TN, FL, NC, SC."))

    def test_home_state_listed_by_name_or_code_in_escaped_html(self):
        self.assertTrue(self.ok(
            "&lt;p&gt;able to hire in the following states:&lt;br&gt;AL, NJ, NY, NC, WA&lt;/p&gt;"))
        self.assertTrue(self.ok("This role may be based remotely out of these states: "
                                "Arizona, New Jersey, New York, North Carolina."))

    def test_exclusion_list_is_inverted(self):
        self.assertFalse(self.ok(
            "We are not able to hire in the following states: California, New York, Hawaii."))
        self.assertTrue(self.ok(
            "We are not able to hire in the following states: Alaska, Hawaii."))

    def test_pay_disclosure_list_is_ignored(self):
        self.assertTrue(self.ok("This salary range applies to candidates residing in the "
                                "following states: California, Colorado, Washington."))

    def test_truncated_list_is_not_judged(self):
        role = _role("")
        role["fullDescription"] = "Must reside in one of the following states: Alabama, Arizona"
        self.assertTrue(pipeline.description_ok(role, self.profile)[0])

    def test_metro_role_and_unset_home_state_pass(self):
        jd = "Must reside in one of the following states: Texas, Florida."
        self.assertTrue(self.ok(jd, location="New York, NY (Hybrid)"))
        self.assertTrue(pipeline.description_ok(_role(jd), make_profile())[0])


if __name__ == "__main__":
    unittest.main()
