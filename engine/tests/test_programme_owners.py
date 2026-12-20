import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from categories import programme_core as core
from pipeline import publish_supabase as ps
from pipeline import programme_owners as owners_mod
from tests.liveness import live, pending  # noqa: E402

NOW = "2026-10-20T00:00:00Z"


def row(category, pid, url="https://gemfellowship.org/", name="GEM Fellowship Program"):
    return {"record_type": "programme", "category": category, "programme_id": pid, "programme_name": name,
            "official_url": url, "lifecycle": "open"}


class OwnerTests(unittest.TestCase):
    def test_owner_file_hides_other_category_row(self):
        rows = [row("scholarship", "scholarship-hub-gem-aaa")]
        n = core.hide_non_owned(rows, "scholarship", {"gemfellowship.org/": "fellowship"}, NOW)
        self.assertEqual(n, 1)
        self.assertEqual(rows[0]["hidden_reason"], "duplicate_other_category")
        self.assertFalse(live(rows[0]))

    def test_owner_row_and_unlisted_rows_kept(self):
        rows = [row("fellowship", "fellowship-gem"), row("scholarship", "s-other", url="https://x.org/y")]
        self.assertEqual(core.hide_non_owned(rows, "fellowship", {"gemfellowship.org/": "fellowship"}, NOW), 0)
        self.assertEqual(core.hide_non_owned(rows, "scholarship", {"gemfellowship.org/": "fellowship"}, NOW), 0)

    def test_default_priority(self):
        pick = core.choose_owner([row("grant", "g-1"), row("scholarship", "s-1"), row("research", "r-1")])
        self.assertEqual(pick, "scholarship")
        self.assertEqual(core.choose_owner([row("open-source-programmes", "o-1"), row("community", "c-1")]), "community")

    def test_hand_seed_beats_hub_seed(self):
        n = "Fulbright Foreign Student Program"  # name states no category
        pick = core.choose_owner([row("fellowship", "fellowship-x", name=n), row("scholarship", "scholarship-hub-x-abc123", name=n)])
        self.assertEqual(pick, "fellowship")

    def test_own_name_decides_first(self):
        n = "Knight-Hennessy Scholars"
        self.assertEqual(core.choose_owner([row("fellowship", "fellowship-kh", name=n), row("scholarship", "scholarship-hub-kh-1", name=n)]), "scholarship")
        g = "GEM Fellowship Program"
        self.assertEqual(core.choose_owner([row("scholarship", "scholarship-gem", name=g), row("fellowship", "fellowship-hub-gem-1", name=g)]), "fellowship")

    def test_internship_scheme_owned_by_internship_research_internship_by_research(self):
        niti = ("NITI Aayog Internship Scheme", "https://www.niti.gov.in/internship")
        mitacs = ("Mitacs Globalink Research Internship",
                  "https://www.mitacs.ca/our-programs/globalink-research-internship-students/")
        for (name, url), want in ((niti, "internship"), (mitacs, "research")):
            group = [row("research", "research-x", url=url, name=name),
                     row("internship", "internship-x", url=url, name=name)]
            self.assertEqual(core.choose_owner(group), want, name)
            self.assertEqual(core.choose_owner(list(reversed(group))), want, name)
            primary = core._primary_category(group[0])
            self.assertEqual([c for c, _ in core._PRIMARY_CATEGORY_KEYWORDS][primary], want, name)
            for r in group:
                r.pop("hidden_reason", None)
            self.assertEqual(core.dedupe_across_categories(group, NOW), 1)
            self.assertEqual([r["category"] for r in group if not r.get("duplicate_of")], [want], name)

    def test_internship_name_word_changes_no_owner_without_an_internship_row(self):
        n = "IIT Summer Internship"  # research vs fellowship: decided exactly as before
        self.assertEqual(core.choose_owner([row("fellowship", "f-1", name=n), row("research", "r-1", name=n)]),
                         "fellowship")
        group = [row("fellowship", "f-1", name=n, url="https://iit.ac.in/summer"),
                 row("research", "r-1", name=n, url="https://iit.ac.in/summer")]
        self.assertEqual(core.dedupe_across_categories(group, NOW), 1)
        self.assertEqual([r["category"] for r in group if not r.get("duplicate_of")], ["research"])

    def test_open_source_programme_name_owned_by_open_source(self):
        group = [row("fellowship", "fellowship-outreachy", "https://www.outreachy.org/", "Outreachy Internships"),
                 row("open-source-programmes", "outreachy", "https://www.outreachy.org/", "Outreachy")]
        self.assertEqual(core.choose_owner(group), "open-source-programmes")
        self.assertEqual(core.choose_owner(list(reversed(group))), "open-source-programmes")
        # Only categories the programme was found in can own it.
        self.assertEqual(core.choose_owner([row("fellowship", "f-1", name="Google Summer of Code"),
                                            row("grant", "g-1", name="Google Summer of Code")]), "fellowship")

    def test_bare_host_rows_group_when_the_names_agree(self):
        group = [row("fellowship", "fellowship-outreachy", "https://www.outreachy.org/", "Outreachy Internships"),
                 row("open-source-programmes", "outreachy", "https://www.outreachy.org/", "Outreachy")]
        groups = owners_mod.find_groups(group)
        self.assertEqual(len(groups), 1)
        self.assertEqual(owners_mod.build_owners(groups), {"outreachy.org/": "open-source-programmes"})

    def test_bare_host_rows_with_different_names_or_nouns_stay_apart(self):
        self.assertEqual(owners_mod.find_groups(
            [row("scholarship", "s-1", "https://google.org/", "Google Scholarship"),
             row("fellowship", "f-1", "https://google.org/", "Google Fellowship")]), [])
        self.assertEqual(owners_mod.find_groups(
            [row("scholarship", "s-1", "https://x.org/", "Alpha Scholarship"),
             row("fellowship", "f-1", "https://x.org/", "Beta Fellowship")]), [])

    def test_ambiguous_name_prefers_scholarship(self):
        n = "Fulbright Foreign Student Program"
        self.assertEqual(core.choose_owner([row("fellowship", "f-1", name=n), row("scholarship", "s-1", name=n)]), "scholarship")

    def test_hidden_row_not_served(self):
        rows = [row("scholarship", "s-1")]
        self.assertTrue(ps.is_serving(rows[0]))
        core.hide_non_owned(rows, "scholarship", {"gemfellowship.org/": "fellowship"}, NOW)
        self.assertFalse(ps.is_serving(rows[0]))
        self.assertFalse(ps.is_serving({**row("scholarship", "s-2"), "hidden_reason": "duplicate_other_category"}))

    def test_generator_groups_cross_category_only(self):
        rows = [row("scholarship", "s-1"), row("fellowship", "f-1"), row("grant", "g-1", url="https://z.org/a", name="Other")]
        groups = owners_mod.find_groups(rows)
        self.assertEqual(len(groups), 1)
        self.assertEqual(owners_mod.build_owners(groups), {"gemfellowship.org/": "fellowship"})


class SameCategoryAndCrossHostTests(unittest.TestCase):
    def test_same_category_same_host_similar_name_hidden(self):
        a = row("fellowship", "fellowship-thiel-fellowship", "https://thielfellowship.org/", "Thiel Fellowship")
        a["deadline"] = "2027-01-01"
        b = row("fellowship", "fellowship-thiel", "https://thielfellowship.org/apply", "The Thiel Fellowship Program")
        self.assertEqual(core.dedupe_within_category([a, b], NOW), 1)
        self.assertEqual(b["hidden_reason"], "duplicate_same_category")
        self.assertFalse(live(b))
        self.assertFalse(ps.is_serving(b))
        self.assertTrue(ps.is_serving(a))

    def test_same_category_prefers_hand_listed_over_hub(self):
        hub = row("grant", "grants-hub-x-aaa", "https://x.org/", "X Grant")
        seed = row("grant", "grant-x", "https://x.org/", "X Grant")
        core.dedupe_within_category([hub, seed], NOW)
        self.assertEqual(hub["hidden_reason"], "duplicate_same_category")
        self.assertFalse(seed.get("hidden_reason"))

    def test_hand_listed_homepage_row_is_not_the_copy_of_a_hub_page(self):
        seed = row("open-source-programmes", "outreachy", "https://www.outreachy.org/", "Outreachy")
        seed["application_url"] = "https://www.outreachy.org/apply/"
        guide = row("open-source-programmes", "open_source-hub-www-outreachy-org-docs-applicant-f2c9e3",
                    "https://www.outreachy.org/docs/applicant", "Read the Outreachy Applicant Guide")
        guide["application_url"] = "https://www.outreachy.org/apply/"
        self.assertEqual(core.dedupe_within_category([seed, guide], NOW), 0)
        self.assertFalse(seed.get("hidden_reason"))

    def test_hub_homepage_row_is_still_the_copy_of_a_page_row(self):
        hub = row("fellowship", "fellowships-hub-x-1", "https://x.org/", "X Fellowship")
        hub["application_url"] = "https://x.org/apply"
        page = row("fellowship", "fellowships-hub-x-2", "https://x.org/apply", "Apply")
        self.assertEqual(core.dedupe_within_category([hub, page], NOW), 1)
        self.assertEqual(hub["hidden_reason"], "duplicate_same_category")

    def test_release_hand_listed_row_hidden_as_copy_of_a_hub_row(self):
        seed = {**row("open-source-programmes", "outreachy", "https://www.outreachy.org/", "Outreachy"),
                "lifecycle": "closed", "lifecycle_reason": "deadline_passed",
                "hidden_reason": "duplicate_same_category", "duplicate_of": "open_source-hub-guide-1"}
        state_hid = {**row("fellowship", "fellowship-mats", "https://www.matsprogram.org/", "MATS Fellowship"),
                     "lifecycle": "closed", "lifecycle_reason": "duplicate_same_category",
                     "hidden_reason": "duplicate_same_category", "duplicate_of": "fellowship-hub-mats-1"}
        hub_hid = {**row("fellowship", "fellowship-hub-y-1", "https://y.org/", "Y"),
                   "hidden_reason": "duplicate_same_category", "duplicate_of": "fellowship-y"}
        self.assertEqual(core.release_hub_homepage_twins([seed, state_hid, hub_hid]), 1)
        self.assertIsNone(seed["hidden_reason"])
        self.assertNotIn("duplicate_of", seed)
        self.assertEqual(seed["lifecycle_reason"], "deadline_passed")  # its own state is untouched
        self.assertEqual(state_hid["hidden_reason"], "duplicate_same_category")  # the hide changed its state
        self.assertEqual(hub_hid["hidden_reason"], "duplicate_same_category")

    def test_near_name_same_host_not_merged(self):
        a = row("fellowship", "f-1", "https://research.google/phd-fellowship", "Google PhD Fellowship")
        b = row("fellowship", "f-2", "https://research.google/research-fellowship", "Google Research Fellowship")
        self.assertEqual(core.dedupe_within_category([a, b], NOW), 0)

    def test_level_variants_on_shared_page_not_merged(self):
        url = "https://scholarships.gov.in/All-Scholarships"
        a = row("scholarship", "s-1", url, "AICTE Pragati Scholarship (Technical Degree)")
        b = row("scholarship", "s-2", url, "AICTE Pragati Scholarship (Technical Diploma)")
        self.assertEqual(core.dedupe_within_category([a, b], NOW), 0)

    def test_same_apply_url_google_phd_hub_hidden(self):
        apply = "https://research.google/programs-and-events/phd-fellowship/#how-to-apply-2"
        a = row("fellowship", "fellowship-google-phd", "https://research.google/outreach/phd-fellowship/", "Google PhD Fellowship")
        b = row("fellowship", "fellowships-hub-ai-google-research-outreach-3dd877", "https://ai.google/research/outreach/phd-fellowship",
                "Google PhD Fellowship")
        a["application_url"] = b["application_url"] = apply
        self.assertEqual(core.dedupe_within_category([a, b], NOW), 1)
        self.assertEqual(b["hidden_reason"], "duplicate_same_category")
        self.assertFalse(a.get("hidden_reason"))

    def test_same_apply_url_different_names_not_merged(self):
        a = row("fellowship", "f-1", "https://x.org/a", "Alpha Fellowship")
        b = row("fellowship", "f-2", "https://y.org/b", "Zeta Residency")
        a["application_url"] = b["application_url"] = "https://z.org/apply"
        self.assertEqual(core.dedupe_within_category([a, b], NOW), 0)

    def test_same_apply_url_distinct_programmes_on_one_site_not_merged(self):
        # An organiser's site sends every programme to one apply page: its own distinct
        # programme pages stay separate (Maryland / New Hampshire Sea Grant, 2026-12-16).
        a = row("fellowship", "fellowship-maryland-sea-grant-state-science-policy-fellowship",
                "https://www.mdsg.umd.edu/topics/graduate-fellowships/state-science-policy-fellowship",
                "Maryland Sea Grant State Science Policy Fellowship")
        b = row("fellowship", "fellowship-maryland-sea-grant-law-and-policy-fellowship",
                "https://www.mdsg.umd.edu/topics/maryland-law-and-policy-fellowship",
                "Maryland Sea Grant Law and Policy Fellowship")
        a["application_url"] = b["application_url"] = "https://www.mdsg.umd.edu/start-funds-program-development"
        c = row("fellowship", "fellowship-new-hampshire-sea-grant-graduate-research-fellowship",
                "https://seagrant.unh.edu/fellowships/graduate-student-fellowships/nhsg-graduate-research-fellowship",
                "New Hampshire Sea Grant Graduate Research Fellowship")
        d = row("fellowship", "fellowship-new-hampshire-sea-grant-community-engaged-graduate-research-fellowship",
                "https://seagrant.unh.edu/fellowships/graduate-student-fellowships/nhsg-community-engaged-graduate-research-fellowship",
                "New Hampshire Sea Grant Community Engaged Graduate Research Fellowship")
        c["application_url"] = d["application_url"] = "https://www.unh.edu/admissions-aid/apply"
        b["programme_status"] = d["programme_status"] = "closed"
        self.assertEqual(core.dedupe_within_category([a, b, c, d], NOW), 0)
        self.assertTrue(all(not r.get("hidden_reason") for r in (a, b, c, d)))

    def test_same_apply_url_same_programme_two_pages_on_one_site_merged(self):
        # The same programme on two pages of one site (only a plural apart) still merges.
        a = row("scholarship", "s-1", "https://x.org/early-career-scholarship", "X Early Career Scholarship")
        b = row("scholarship", "s-2", "https://x.org/funding/early-career", "X Early Career Scholarships")
        a["application_url"] = b["application_url"] = "https://x.org/apply"
        self.assertEqual(core.dedupe_within_category([a, b], NOW), 1)

    def test_sibling_hosts_group_across_categories(self):
        a = row("fellowship", "f-mlh", "https://fellowship.mlh.io/", "MLH Fellowship")
        b = row("grant", "g-mlh", "https://fellowship.mlh.com/", "MLH Fellowship")
        self.assertEqual(len(owners_mod.find_groups([a, b])), 1)

    def test_different_host_same_name_different_organiser_not_grouped(self):
        a = row("fellowship", "f-gem", "https://gemfellowship.org/", "GEM Fellowship Program")
        a["organizer"] = "GEM Consortium"
        b = row("grant", "g-gem", "https://gem.coop/fellowship", "Gem Fellowship")
        b["organizer"] = "gem.coop"
        self.assertEqual(owners_mod.find_groups([a, b]), [])

    def test_different_host_same_organiser_strong_name_grouped(self):
        a = row("fellowship", "f-1", "https://a.example.org/x", "Aga Khan International Scholarship Programme")
        b = row("scholarship", "s-1", "https://b.example.com/y", "Aga Khan International Scholarship")
        a["organizer"] = b["organizer"] = "Aga Khan Foundation"
        self.assertEqual(len(owners_mod.find_groups([a, b])), 1)



class QueryUrlLosesTest(unittest.TestCase):
    def test_plain_link_beats_query_link(self):
        a = row("startup-founder", "startup_founder-hub-fi-co-9541ee", "http://fi.co/?target=toronto", "Founder Institute")
        b = row("startup-founder", "startup_founder-hub-fi-co-4b4c62", "http://fi.co/", "The Founder Institute")
        b["application_url"] = "https://fi.co/join"
        self.assertEqual(core.dedupe_within_category([a, b], NOW), 1)
        self.assertEqual(a["hidden_reason"], "duplicate_same_category")
        self.assertFalse(b.get("hidden_reason"))


class SamePageFamilyTest(unittest.TestCase):
    def test_city_chapters_are_separate_opportunities(self):
        self.assertFalse(core._same_page_family("s/denver", "s/seattle"))
        self.assertFalse(core._same_page_family("", "s/seattle"))  # homepage vs a city cohort

    def test_generic_tails_are_the_same_page(self):
        self.assertTrue(core._same_page_family("", "apply"))
        self.assertTrue(core._same_page_family("fellowship", "fellowship/how-to-apply"))
        self.assertTrue(core._same_page_family("programs/fund", "programs/fund"))
        self.assertFalse(core._same_page_family("programs/fund", "programs/fund-2027"))


if __name__ == "__main__":
    unittest.main()


class SameProgrammeTwoRowsTest(unittest.TestCase):
    """scholarships: programme:scholarship-in-amazon-future-engineer-india / scholarships-bench-www-amazonfutureengineer-in-5bbf2d
    (same page, names an award noun apart) and programme:scholarship-narotam-sekhsaria-pg /
    scholarship-in-narotam-sekhsaria-foundation-postgraduate-scholarship (same name, organiser and deadline, two
    pages of the site)."""

    def test_names_an_award_noun_apart_on_one_page_merge(self):
        url = "https://www.amazonfutureengineer.in/"
        a = row("scholarship", "scholarship-in-amazon-future-engineer-india", url, "Amazon Future Engineer India")
        b = row("scholarship", "scholarships-bench-www-amazonfutureengineer-in-5bbf2d", url,
                "Amazon Future Engineer India Scholarship")
        a["application_url"] = b["application_url"] = url
        self.assertEqual(core.dedupe_within_category([a, b], NOW), 1)
        self.assertEqual(sum(1 for r in (a, b) if r.get("hidden_reason") == "duplicate_same_category"), 1)

    def narotam(self, pid, path, **kw):
        r = row("scholarship", pid, "https://pg.nsfoundation.co.in/" + path,
                "Narotam Sekhsaria Foundation Postgraduate Scholarship")
        r.update(organizer="Narotam Sekhsaria Foundation", deadline="2027-03-15",
                 application_url="https://pg.nsfoundation.co.in/" + path)
        r.update(kw)
        return r

    def test_same_programme_two_pages_merge(self):
        a = self.narotam("scholarship-narotam-sekhsaria-pg", "final-call/")
        b = self.narotam("scholarship-in-narotam-sekhsaria-foundation-postgraduate-scholarship", "application-process/")
        self.assertEqual(core.dedupe_within_category([a, b], NOW), 1)
        loser = a if a.get("hidden_reason") else b
        self.assertEqual(loser["duplicate_of"], (b if loser is a else a)["programme_id"])

    def test_two_pages_differing_in_deadline_organiser_or_year_stay_apart(self):
        for kw_b, path_b in (({"deadline": "2026-03-15"}, "application-process/"),
                             ({"organizer": "nsfoundation.co.in"}, "application-process/"),
                             ({}, "2026/application-process/")):
            a = self.narotam("a", "2027/final-call/" if path_b.startswith("2026") else "final-call/")
            b = self.narotam("b", path_b, **kw_b)
            self.assertEqual(core.dedupe_within_category([a, b], NOW), 0, (kw_b, path_b))

    def test_one_page_without_a_deadline_is_still_the_same_named_programme(self):
        # Same organiser and the same name on two pages of the site, one stating no deadline: nothing tells
        # them apart, so they are one programme (same_named_programme), not by the page rule.
        a = self.narotam("a", "final-call/")
        b = self.narotam("b", "application-process/", deadline=None)
        self.assertTrue(core.same_named_programme(a, b))
        self.assertEqual(core.dedupe_within_category([a, b], NOW), 1)
        self.assertEqual(b["duplicate_of"], "a")  # the row that states a deadline keeps serving

    def test_generic_names_on_two_pages_stay_apart(self):
        a = row("startup-founder", "fi-seattle", "https://fi.co/s/seattle", "Founder Institute")
        b = row("startup-founder", "fi-denver", "https://fi.co/s/denver", "Founder Institute")
        for r in (a, b):
            r.update(organizer="Founder Institute", deadline="2027-01-10")
        self.assertEqual(core.dedupe_within_category([a, b], NOW), 0)
        c = row("fellowship", "c", "https://x.org/summer", "X Foundation Summer Fellowship")
        d = row("fellowship", "d", "https://x.org/winter", "X Foundation Winter Fellowship")
        for r in (c, d):
            r.update(organizer="X Foundation", deadline="2027-01-10")
        self.assertEqual(core.dedupe_within_category([c, d], NOW), 0)
