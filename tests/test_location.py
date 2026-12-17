"""Location rule: NYC-metro variants, upstate exclusion, US remote scope, hybrid."""
import unittest

import _fixtures  # noqa: F401
from _fixtures import make_profile
import pipeline


class LocationTests(unittest.TestCase):
    def setUp(self):
        self.p = make_profile()

    def _ok(self, location, remote_status="", remote_notes=""):
        role = {"location": location, "remoteStatus": remote_status, "remoteNotes": remote_notes}
        return pipeline.location_ok(role, self.p)[0]

    def test_nyc_metro_variants_included(self):
        for loc in ["New York", "New York City", "New York, NY", "NYC", "Manhattan",
                    "Brooklyn", "Queens, NY", "The Bronx", "Staten Island",
                    "Long Island City, NY", "Brooklyn, New York", "Greater New York"]:
            self.assertTrue(self._ok(loc), f"expected include for {loc!r}")

    def test_nyc_metro_with_onsite_or_hybrid_included(self):
        for loc in ["New York, NY (Onsite)", "Brooklyn - Hybrid", "Manhattan (in-office)"]:
            self.assertTrue(self._ok(loc), f"expected include for {loc!r}")

    def test_upstate_not_false_matched_by_ny_regex(self):
        for loc in ["albany, ny", "buffalo, ny", "rochester, ny", "syracuse, ny", "newark, nj"]:
            self.assertIsNone(pipeline.NY_METRO_RE.search(loc), f"{loc!r} wrongly matched NY metro")

    def test_upstate_onsite_excluded(self):
        for loc in ["Albany, NY (Onsite)", "Buffalo, NY - Hybrid", "Rochester, NY (in-office)"]:
            self.assertFalse(self._ok(loc), f"expected exclude for {loc!r}")

    def test_remote_us_included(self):
        for loc in ["Remote - US", "Remote, US", "Remote (United States)", "Remote - USA",
                    "Remote - North America", "Remote"]:
            self.assertTrue(self._ok(loc, remote_status="remote"), f"expected include for {loc!r}")

    def test_foreign_remote_excluded(self):
        for loc in ["Remote - Netherlands", "Remote - UK", "Remote - Germany", "Remote - India"]:
            ok, reason = pipeline.location_ok(
                {"location": loc, "remoteStatus": "remote", "remoteNotes": ""}, self.p)
            self.assertFalse(ok, f"expected exclude for {loc!r}")
            self.assertIn("locationNonUS", reason)

    def test_us_remote_with_foreign_city_kept(self):
        self.assertTrue(self._ok("US-Remote, London, England UK", remote_status="remote"))

    def test_gulf_asia_and_other_regions_excluded(self):
        # RC1-843: these reached the board because the tokens were missing.
        for loc in ["Dubai (Remote)", "Riyadh (Remote)", "Remote - Saudi Arabia",
                    "Doha, Qatar", "Bulgaria", "-REMOTE, BULGARIA-",
                    "Seoul, South Korea", "Taipei, Taiwan", "Bangkok, Thailand",
                    "Remote - Philippines", "Lagos, Nigeria", "Santiago, Chile",
                    "Istanbul, Turkey", "Cairo, Egypt"]:
            ok, reason = pipeline.location_ok(
                {"location": loc, "remoteStatus": "remote", "remoteNotes": ""}, self.p)
            self.assertFalse(ok, f"expected exclude for {loc!r}")
            self.assertIn("locationNonUS", reason)

    def test_us_signal_still_outranks_new_tokens(self):
        self.assertTrue(self._ok("Remote (San Francisco or Dubai)", remote_status="remote"))
        self.assertTrue(self._ok("Austin, TX or Riyadh (Remote)", remote_status="remote"))

    def test_hybrid_outside_metro_excluded(self):
        self.assertFalse(self._ok("Austin, TX (Hybrid)"))
        self.assertFalse(self._ok("Onsite San Francisco", remote_status="onsite"))

    def test_us_cities_not_flagged_nonus(self):
        for loc in ["Austin, TX", "San Francisco, CA", "Chicago, IL"]:
            # bare US city, no remote/hybrid keyword -> inclusive default (not a non-US exclusion)
            ok, reason = pipeline.location_ok(
                {"location": loc, "remoteStatus": "", "remoteNotes": ""}, self.p)
            self.assertTrue(ok)
            self.assertIsNone(reason)

    def test_nationwide_only_location_not_read_as_onsite(self):
        """RC1-586: LinkedIn renders a US-remote posting as a bare "United States"
        when its Remote filter established remoteness and there is no city. The
        cascade found no "remote" token, fell through to normalize()'s derived
        remoteStatus of "onsite", and rejected the role as locationHybrid --
        silently dropping 10 qualifying roles on 2026-10-31, Docker's Principal
        TPM, Forward Deployed Engineering (81%) among them."""
        for loc in ["United States", "united states", "US", "U.S.", "USA",
                    "United States of America", "Nationwide"]:
            ok, reason = pipeline.location_ok(
                {"location": loc, "remoteStatus": "onsite", "remoteNotes": ""}, self.p)
            self.assertTrue(ok, f"expected include for {loc!r} (got {reason})")

    def test_nationwide_only_with_explicit_onsite_note_still_excluded(self):
        """The scope string alone can't rule a role out, but an explicit
        arrangement in remoteNotes still does."""
        ok, reason = pipeline.location_ok(
            {"location": "United States", "remoteStatus": "onsite",
             "remoteNotes": "Hybrid, 3 days a week in our Austin office"}, self.p)
        self.assertFalse(ok)
        self.assertIn("locationHybrid", reason)

    def test_country_qualified_city_still_judged_on_the_city(self):
        """Only a location that is *nothing but* a nationwide scope gets the pass:
        "Milpitas, California, United States" is still an onsite posting."""
        ok, reason = pipeline.location_ok(
            {"location": "Milpitas, California, United States", "remoteStatus": "onsite",
             "remoteNotes": ""}, self.p)
        self.assertFalse(ok)
        self.assertIn("locationHybrid", reason)

    def _ok_role(self, title, location, remote_status="remote"):
        return pipeline.location_ok(
            {"title": title, "location": location,
             "remoteStatus": remote_status, "remoteNotes": ""}, self.p)

    def test_title_region_excluded_when_location_says_nothing(self):
        """RC1-587: "Senior Sales Engineer - UK" at location "Remote" satisfies the
        US-remote rule on the location field alone and reached the board three
        times (10-25, 10-30, 10-31). When the location names no place, the title
        is the only location signal there is."""
        for title, loc in [("Senior Sales Engineer - UK", "Remote"),
                           ("Solutions Architect, EMEA", "Remote (Remote)"),
                           ("Technical Program Manager, APAC", ""),
                           ("Delivery Lead - Germany", "Remote")]:
            ok, reason = self._ok_role(title, loc)
            self.assertFalse(ok, f"expected exclude for {title!r} @ {loc!r}")
            self.assertIn("locationNonUS", reason)

    def test_title_region_is_a_territory_when_the_location_names_a_place(self):
        """The same token in a title whose location names a real place is the book
        of accounts the seat covers, not where it sits. Reading the title
        unconditionally would have rejected all of these."""
        for title, loc in [
            ("Senior Solutions Engineer, Enterprise - LATAM", "New York, NY"),
            ("Forward Deployed, Asset Management (EMEA)", "New York City"),
            ("Sales Engineer, LATAM", "Remote - USA (Remote)"),
            ("Solutions Engineer, EMEA", "Austin, TX"),
        ]:
            ok, reason = self._ok_role(title, loc)
            self.assertTrue(ok, f"expected include for {title!r} @ {loc!r} ({reason})")

    def test_title_naming_both_us_and_foreign_regions_kept(self):
        self.assertTrue(self._ok_role("Solutions Engineer, US & EMEA", "Remote")[0])

    def test_new_england_is_not_england(self):
        """"england" matched inside "New England", which would have rejected
        Zscaler's "Senior Sales Engineer - Majors, New England" (RC1-587)."""
        self.assertIsNone(pipeline.NON_US_RE.search("new england"))
        self.assertIsNotNone(pipeline.NON_US_RE.search("london, england uk"))
        self.assertTrue(self._ok_role("Senior Sales Engineer - Majors, New England",
                                      "Remote - Maine, USA; Remote - Vermont, USA")[0])

    def test_canadian_provinces_are_out_of_scope(self):
        """A posting often names only the province: "Ontario - Remote" passed
        because just the cities and "canada" were listed (RC1-587)."""
        for loc in ["Ontario - Remote", "Remote - Quebec", "British Columbia",
                    "Alberta, Canada", "Nova Scotia"]:
            ok, reason = self._ok_role("Technical Program Manager", loc)
            self.assertFalse(ok, f"expected exclude for {loc!r}")
            self.assertIn("locationNonUS", reason)

    def test_ontario_california_is_not_canada(self):
        for loc in ["Ontario, CA", "Ontario, California", "Ontario, OR"]:
            self.assertIsNone(pipeline.NON_US_RE.search(loc.lower()),
                              f"{loc!r} wrongly matched non-US")

    def test_location_names_no_geography(self):
        for loc in ["", "Remote", "Remote (Remote)", "remote - remote", "Anywhere"]:
            self.assertTrue(pipeline._location_names_no_geography(loc), repr(loc))
        for loc in ["Remote - USA (Remote)", "New York, NY", "United States", "US",
                    "Ontario - Remote", "Remote - Maine, USA"]:
            self.assertFalse(pipeline._location_names_no_geography(loc), repr(loc))

    def test_metro_named_only_in_the_title(self):
        """RC1-588, mirror of RC1-587: SingleStore's "Forward Deployment Engineer-
        Greater NYC" names the metro in the title and nowhere else. A metro in the
        title is where the seat is, and it qualifies in any arrangement."""
        ok, reason = pipeline.location_ok(
            {"title": "Forward Deployment Engineer- Greater NYC",
             "location": "United States", "remoteStatus": "onsite", "remoteNotes": ""}, self.p)
        self.assertTrue(ok, reason)
        # also via the profile's own metro list, not just NY_METRO_RE
        ok, _ = pipeline.location_ok(
            {"title": "Sales Engineer - Brooklyn", "location": "Austin, TX (Hybrid)",
             "remoteStatus": "hybrid", "remoteNotes": ""}, self.p)
        self.assertTrue(ok)

    def test_stale_derived_status_does_not_outrank_a_remote_location(self):
        """remoteStatus is normally DERIVED from the location, so a stale
        derivation must not override the text it came from. SingleStore's req is
        stored as "United States (Remote)" with remoteStatus "onsite" -- derived
        in August from a bare "United States", then a cross-source merge replaced
        the location without re-deriving it (RC1-588)."""
        ok, reason = pipeline.location_ok(
            {"title": "Forward Deployment Engineer", "location": "United States (Remote)",
             "remoteStatus": "onsite", "remoteNotes": ""}, self.p)
        self.assertTrue(ok, reason)

    def test_a_city_location_is_still_onsite(self):
        """Narrow on purpose: normalize() derives "onsite" from any location
        naming a city, and that derivation is the ONLY onsite signal those roles
        carry. Ignoring remoteStatus outright would admit every one of them."""
        for loc in ["Milpitas, CA", "Austin, TX", "San Francisco, CA"]:
            ok, reason = pipeline.location_ok(
                {"title": "Solutions Engineer", "location": loc,
                 "remoteStatus": "onsite", "remoteNotes": ""}, self.p)
            self.assertFalse(ok, f"expected exclude for {loc!r}")
            self.assertIn("locationHybrid", reason)

    def test_a_remote_location_with_an_explicit_arrangement_note_still_excluded(self):
        """The override only discards the derived status. Arrangement language in
        remoteNotes is real information and still rules the role out."""
        ok, reason = pipeline.location_ok(
            {"title": "Solutions Engineer", "location": "Remote - Austin",
             "remoteStatus": "onsite", "remoteNotes": "Hybrid, 3 days a week in Austin"},
            self.p)
        self.assertFalse(ok)
        self.assertIn("locationHybrid", reason)

    def test_foreign_remote_still_excluded_despite_the_status_override(self):
        for loc in ["United Kingdom, London (Remote)", "Canada (Remote)"]:
            ok, reason = pipeline.location_ok(
                {"title": "Forward Deployed Engineer", "location": loc,
                 "remoteStatus": "onsite", "remoteNotes": ""}, self.p)
            self.assertFalse(ok, loc)
            self.assertIn("locationNonUS", reason)

    def test_us_state_or_city_is_a_us_signal_against_a_foreign_city(self):
        """RC1-589: US_RE knew country and region words but no US places, so a
        dual-site posting tripped the non-US rule on its foreign city while its US
        city went unseen. CoolIT's "Remote (San Francisco or Calgary)" TPM read as
        non-US, which is why RC1-587 added no Canadian cities."""
        for loc in ["Remote (San Francisco or Calgary)", "Remote - Austin, Texas or Toronto",
                    "Boston or London", "Remote - Illinois; Remote - Ontario"]:
            ok, reason = pipeline.location_ok(
                {"title": "Technical Program Manager", "location": loc,
                 "remoteStatus": "remote", "remoteNotes": ""}, self.p)
            self.assertTrue(ok, f"expected include for {loc!r} ({reason})")

    def test_foreign_only_locations_still_excluded(self):
        for loc in ["Remote - Toronto", "Remote (Calgary)", "London or Dublin"]:
            ok, reason = pipeline.location_ok(
                {"title": "Technical Program Manager", "location": loc,
                 "remoteStatus": "remote", "remoteNotes": ""}, self.p)
            self.assertFalse(ok, loc)
            self.assertIn("locationNonUS", reason)

    def test_two_letter_codes_are_not_us_signals(self):
        """"CA" is also Canada's country code and appears as one ("Montreal, QC,
        CA"), so postal abbreviations are deliberately not in US_RE."""
        self.assertIsNone(pipeline.US_RE.search("montreal, qc, ca"))

    def test_arrangement_stated_as_prose_still_excludes(self):
        """RC1-589: the check looked for the literal tokens hybrid/onsite/in-office,
        so an in-office requirement written out in prose read as fully remote."""
        for notes in ["3 days a week in the Austin office",
                      "2 days per week in our Chicago hub",
                      "Expected in the office Tuesdays and Thursdays"]:
            ok, reason = pipeline.location_ok(
                {"title": "Solutions Engineer", "location": "Remote - Austin",
                 "remoteStatus": "remote", "remoteNotes": notes}, self.p)
            self.assertFalse(ok, notes)
            self.assertIn("locationHybrid", reason)

    def test_prose_check_does_not_fire_on_a_plain_remote_role(self):
        for notes in ["Fully remote, work from anywhere in the US",
                      "We hold one offsite a year", ""]:
            ok, reason = pipeline.location_ok(
                {"title": "Solutions Engineer", "location": "Remote - US",
                 "remoteStatus": "remote", "remoteNotes": notes}, self.p)
            self.assertTrue(ok, f"{notes!r} ({reason})")

class NormalizeRemoteStatusTests(unittest.TestCase):
    """normalize() derives remoteStatus from the location string when a source
    doesn't supply one. A country name is an eligibility scope, not a worksite."""

    def test_nationwide_only_location_is_unknown_not_onsite(self):
        for loc in ["United States", "USA", "Nationwide"]:
            role = pipeline.normalize({"title": "TPM", "company": "X", "location": loc},
                                      "linkedinKeyword")
            self.assertEqual(role["remoteStatus"], "unknown", loc)

    def test_city_location_is_still_onsite(self):
        role = pipeline.normalize({"title": "TPM", "company": "X", "location": "Milpitas, CA"},
                                  "linkedinKeyword")
        self.assertEqual(role["remoteStatus"], "onsite")

    def test_explicit_tokens_still_win(self):
        for loc, expected in [("Remote - United States", "remote"),
                              ("United States (Hybrid)", "hybrid"),
                              ("", "unknown")]:
            role = pipeline.normalize({"title": "TPM", "company": "X", "location": loc},
                                      "linkedinKeyword")
            self.assertEqual(role["remoteStatus"], expected, loc)

class MergeRederivesRemoteStatusTests(unittest.TestCase):
    """RC1-589: apply_content_change updated a role's location but left the
    remoteStatus that had been DERIVED from the old one, stranding a contradiction
    on the role. This is the cause behind the SingleStore req in RC1-588."""

    def test_location_change_adopts_the_incoming_derived_status(self):
        ex = {"id": "r", "title": "Forward Deployment Engineer", "location": "United States",
              "remoteStatus": "onsite", "fullDescription": "x" * 400}
        inc = pipeline.normalize({"title": "Forward Deployment Engineer", "company": "SingleStore",
                                  "location": "United States (Remote)"}, "linkedinKeyword")
        changed, _ = pipeline.apply_content_change(ex, inc)
        self.assertTrue(changed)
        self.assertEqual(ex["location"], "United States (Remote)")
        self.assertEqual(ex["remoteStatus"], "remote")

    def test_unchanged_location_leaves_the_status_alone(self):
        ex = {"id": "r", "title": "TPM", "location": "Remote - US", "remoteStatus": "remote",
              "fullDescription": "x" * 400}
        inc = {"title": "TPM", "location": "Remote - US", "remoteStatus": "onsite"}
        changed, _ = pipeline.apply_content_change(ex, inc)
        self.assertFalse(changed)
        self.assertEqual(ex["remoteStatus"], "remote")


if __name__ == "__main__":
    unittest.main()
