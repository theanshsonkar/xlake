"""One row per programme: organiser + programme-name twins, initials and acronyms, and the explicit winner
(rows served on 2026-12-19 named in comments)."""
import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from categories import programme_core as core  # noqa: E402
from core import name_match  # noqa: E402

NOW = "2026-12-19T20:00:00Z"


def row(pid, name, url, org=None, category="scholarship", **kw):
    r = {"record_type": "programme", "category": category, "programme_id": pid, "programme_name": name,
         "official_url": url, "organizer": org, "lifecycle": "open"}
    r.update(kw)
    return r


def hidden(rows):
    return {r["programme_id"]: r.get("duplicate_of") for r in rows if r.get("hidden_reason")}


class NameWordsTest(unittest.TestCase):
    def test_initials_fold(self):
        self.assertEqual(name_match.name_words("K.C. Mahindra Scholarships"), ["kc", "mahindra", "scholarship"])
        self.assertEqual(name_match.name_words("K C Mahindra Scholarships"), ["kc", "mahindra", "scholarship"])
        self.assertEqual(name_match.name_words("K. C. Mahindra Education Trust"),
                         name_match.name_words("K.C. Mahindra Education Trust"))

    def test_bracketed_acronym_stands_for_its_words(self):
        self.assertEqual(name_match.name_words("Legislative Assistants to Members of Parliament (LAMP) Fellowship"),
                         ["lamp", "fellowship"])
        self.assertEqual(name_match.name_words("Summer Medical and Research Training (SMART) Program"),
                         ["smart", "program"])
        # a bracket that is not the initials of the words before it is kept as it is
        self.assertEqual(name_match.name_words("Women in STEM (Canada) Award"), ["women", "stem", "canada", "award"])

    def test_years_dropped(self):
        self.assertEqual(name_match.name_words("2027 National Hearst Journalism Fellowship Program"),
                         ["national", "hearst", "journalism", "fellowship", "program"])


class SameCallPageTest(unittest.TestCase):
    def pair(self, second="Restack Open Call (2027-01R)", day="2027-01-03", url="https://nlnet.nl/restack"):
        rows = [row("a", "NLnet: Restack", "https://nlnet.nl/restack/", "NLnet Foundation", "grant", deadline="2027-01-03"),
                row("b", second, url, "Restack consortium", "grant", deadline=day)]
        core.dedupe_within_category(rows, NOW)
        return len(hidden(rows))

    def test_one_call_on_two_lists_is_one(self):
        self.assertEqual(self.pair(), 1)

    def test_another_deadline_name_or_page_stays_apart(self):
        self.assertEqual(self.pair(day="2027-06-01"), 0)
        self.assertEqual(self.pair(day=None), 0)
        self.assertEqual(self.pair(second="Commons Fund Open Call"), 0)
        self.assertEqual(self.pair(url="https://nlnet.nl/entrust"), 0)


class SameSiteTwinTest(unittest.TestCase):
    def test_kc_mahindra_initials_and_index_page(self):
        # programme:scholarship-kc-mahindra and programme:scholarship-k-c-mahindra-scholarships-for-post-graduate-studie
        a = row("scholarship-kc-mahindra", "K.C. Mahindra Scholarships for Post-Graduate Studies Abroad",
                "https://www.kcmet.org/", "K.C. Mahindra Education Trust", last_confirmed_at=None)
        b = row("scholarship-k-c-mahindra-scholarships-for-post-graduate-studie",
                "K C Mahindra Scholarships for Post-Graduate Studies Abroad", "https://www.kcmet.org/index.aspx",
                "K. C. Mahindra Education Trust")
        self.assertTrue(core.same_organiser(a, b))
        self.assertEqual(core.dedupe_within_category([a, b], NOW), 1)
        self.assertEqual(len(hidden([a, b])), 1)

    def test_narotam_two_pages_one_programme(self):
        a = row("scholarship-narotam-sekhsaria-pg", "Narotam Sekhsaria Foundation Postgraduate Scholarship",
                "https://pg.nsfoundation.co.in/final-call/", "Narotam Sekhsaria Foundation", deadline="2027-03-15")
        b = row("scholarship-in-narotam-sekhsaria-foundation-postgraduate-scholarship",
                "Narotam Sekhsaria Foundation Postgraduate Scholarship", "https://pg.nsfoundation.co.in/application-process/",
                "Narotam Sekhsaria Foundation", deadline="2027-03-15")
        other = row("scholarship-narotam", "Narotam Sekhsaria Foundation Scholarship", "https://www.nsfoundation.co.in/",
                    "Narotam Sekhsaria Foundation")
        self.assertEqual(core.dedupe_within_category([a, b, other], NOW), 1)
        self.assertNotIn("scholarship-narotam", hidden([a, b, other]))  # no level word: not the PG scheme's twin

    def test_two_programmes_of_one_site_stay(self):
        # Mitacs Accelerate (internships) and Mitacs Accelerate Fellowship are two programmes
        a = row("research-mitacs-accelerate", "Mitacs Accelerate", "https://www.mitacs.ca/our-programs/accelerate/",
                "Mitacs", category="research")
        b = row("research-mitacs-accelerate-fellowship", "Mitacs Accelerate Fellowship",
                "https://www.mitacs.ca/our-programs/accelerate-fellowship/", "Mitacs", category="research")
        self.assertEqual(core.dedupe_within_category([a, b], NOW), 0)

    def test_edinburgh_school_scheme_and_cdt_track_stay(self):
        # The School of Informatics scheme and the CDT in ML Systems track (Home students only) are two rows
        a = row("research-cc-informatics-ed-ac-uk-8aa976ac", "Undergraduate Research Experience Scheme",
                "https://informatics.ed.ac.uk/study-with-us/our-degrees/postgraduate-research-and-cdts/"
                "undergraduate-research-experience-scheme", "School of Informatics", category="research")
        b = row("research-edinburgh-cdt-in-machine-learning-systems-undergraduate-research-experience",
                "Edinburgh CDT in Machine Learning Systems Undergraduate Research Experience",
                "https://informatics.ed.ac.uk/cdt-in-machine-learning-systems/ug-research-experience",
                "University of Edinburgh", category="research")
        self.assertEqual(core.dedupe_within_category([a, b], NOW), 0)


class OrganiserTitleTwinTest(unittest.TestCase):
    def test_prs_lamp_on_two_sites(self):
        # programme:fellowship-prs-lamp (prsindia.org) and fellowships-bench-www-lampfellowship-org-fd6f76
        a = row("fellowship-prs-lamp", "PRS Legislative Research LAMP Fellowship", "https://prsindia.org/lamp",
                "PRS Legislative Research", category="fellowship", deadline="2026-12-19")
        b = row("fellowships-bench-www-lampfellowship-org-fd6f76", "LAMP Fellowship", "https://www.lampfellowship.org/",
                "PRS Legislative Research", category="fellowship")
        self.assertTrue(core.same_organiser_programme(a, b))
        self.assertEqual(core.dedupe_within_category([a, b], NOW), 1)
        self.assertEqual(hidden([a, b]), {"fellowships-bench-www-lampfellowship-org-fd6f76": "fellowship-prs-lamp"})

    def test_prs_lamp_hub_page_spelled_out(self):
        # fellowships-hub-prsindia-org-lamp-role-of-a-lamp-a2d154: the acronym spelled out on the same site
        a = row("fellowship-prs-lamp", "PRS Legislative Research LAMP Fellowship", "https://prsindia.org/lamp",
                "PRS Legislative Research", category="fellowship", deadline="2026-12-19")
        hub = row("fellowships-hub-prsindia-org-lamp-role-of-a-lamp-a2d154",
                  "Legislative Assistants to Members of Parliament (LAMP) Fellowship",
                  "https://prsindia.org/lamp/role-of-a-lamp", "PRS Legislative Research", category="fellowship",
                  deadline="2026-12-19")
        rows = [a, hub]
        core.dedupe_within_category(rows, NOW)
        core.hide_hub_duplicates(rows, NOW)
        self.assertEqual(hidden(rows), {"fellowships-hub-prsindia-org-lamp-role-of-a-lamp-a2d154": "fellowship-prs-lamp"})

    def test_prs_lamp_hub_page_that_states_only_its_host(self):
        # The hub seed as stored: organizer "prsindia.org" (a host, not a name). The page is on the curated row's site.
        a = row("fellowship-prs-lamp", "PRS Legislative Research LAMP Fellowship", "https://prsindia.org/lamp",
                "PRS Legislative Research", category="fellowship", deadline="2026-12-19")
        hub = row("fellowships-hub-prsindia-org-lamp-role-of-a-lamp-a2d154",
                  "Legislative Assistants to Members of Parliament (LAMP) Fellowship",
                  "https://prsindia.org/lamp/role-of-a-lamp", "prsindia.org", category="fellowship",
                  deadline="2026-12-19")
        rows = [a, hub]
        core.hide_hub_duplicates(rows, NOW)
        self.assertEqual(hidden(rows), {"fellowships-hub-prsindia-org-lamp-role-of-a-lamp-a2d154": "fellowship-prs-lamp"})

    def test_hub_page_of_another_programme_of_the_organiser_stays(self):
        # fellowships-hub-www-microsoft-com-en-us-research-7d4d7a is the global PhD Fellowship, not the India one
        india = row("fellowships-bench-www-microsoft-com-320f9d", "Microsoft Research India PhD Fellowship",
                    "https://www.microsoft.com/en-us/research/lab/microsoft-research-india/", "Microsoft Research India",
                    category="fellowship")
        hub = row("fellowships-hub-www-microsoft-com-en-us-research-7d4d7a", "Microsoft Research PhD Fellowship Program",
                  "https://www.microsoft.com/en-us/research/academic-program/phd-fellowship", "Microsoft Research",
                  category="fellowship")
        self.assertIsNone(core.hub_curated_twin(hub, [india]))
        # research-hub-www-mdanderson-org-...: the umbrella "Summer Research Program" page is not one programme
        spcr = row("research-md-anderson-summer-program-in-cancer-research", "MD Anderson: Summer Program in Cancer Research",
                   "https://www.mdanderson.org/education-training/research-training/summer-research-programs/programs/"
                   "summer-program-in-cancer-research.html", "MD Anderson Cancer Center", category="research")
        umbrella = row("research-hub-www-mdanderson-org-education-training-degrees-programs-9a69ec",
                       "Summer Research Program", "https://www.mdanderson.org/education-training/degrees-programs/"
                       "summer-research-programs.html", "UT MD Anderson", category="research")
        self.assertIsNone(core.hub_curated_twin(umbrella, [spcr]))

    def test_amazon_future_engineer_india(self):
        a = row("scholarship-amazon-future-engineer-scholarship-india", "Amazon Future Engineer Scholarship India",
                "https://www.aboutamazon.in/news/community/amazon-future-engineer-scholarships-women-engineers", "Amazon")
        b = row("scholarship-in-amazon-future-engineer-india", "Amazon Future Engineer India",
                "https://www.amazonfutureengineer.in/", "Amazon")
        us = row("scholarships-bench-www-amazonfutureengineer-com-e61949", "Amazon Future Engineer Scholarship",
                 "https://www.amazonfutureengineer.com/scholarships", "Amazon")
        rows = [a, b, us]
        self.assertEqual(core.dedupe_within_category(rows, NOW), 1)
        # the programme's own site serves, not the news page about it
        self.assertEqual(hidden(rows), {a["programme_id"]: b["programme_id"]})
        self.assertNotIn(us["programme_id"], hidden(rows))  # the US scholarship names no India: another programme

    def test_empty_or_host_organiser_never_merges_by_name(self):
        a = row("s-a", "Merit Scholarship", "https://a.edu/merit", None)
        b = row("s-b", "Merit Scholarship", "https://b.edu/merit", None)
        c = row("s-c", "Merit Scholarship", "https://c.edu/merit", "c.edu")
        d = row("s-d", "Merit Scholarship", "https://d.edu/merit", "c.edu")
        self.assertEqual(core.dedupe_within_category([a, b, c, d], NOW), 0)

    def test_different_award_kinds_stay(self):
        # Georgia HOPE Grant and HOPE Scholarship (Georgia) are two programmes
        a = row("scholarship-georgia-hope-grant", "Georgia HOPE Grant", "https://www.gafutures.org/hope-grant",
                "Georgia Student Finance Commission")
        b = row("scholarship-us-ga-hope", "HOPE Scholarship (Georgia)", "https://www.georgia.gov/hope-scholarship",
                "Georgia Student Finance Commission")
        self.assertFalse(core.same_organiser_programme(a, b))
        self.assertEqual(core.dedupe_within_category([a, b], NOW), 0)

    def test_different_deadlines_or_levels_stay(self):
        a = row("s-1", "Acme Global Scholarship", "https://acme.org/s", "Acme Foundation", deadline="2027-01-10")
        b = row("s-2", "Acme Global Scholarship", "https://acme.edu/s", "Acme Foundation", deadline="2027-06-10")
        self.assertEqual(core.dedupe_within_category([a, b], NOW), 0)
        c = row("s-3", "Acme Undergraduate Scholarship", "https://acme.org/u", "Acme Foundation")
        d = row("s-4", "Acme Postgraduate Scholarship", "https://acme.edu/p", "Acme Foundation")
        self.assertEqual(core.dedupe_within_category([c, d], NOW), 0)

    def test_rows_of_one_listing_never_merge(self):
        a = row("s-l1", "Acme Award", "https://acme.org/a", "Acme", listing_id="nsp")
        b = row("s-l2", "Acme Award", "https://acme.gov/a", "Acme", listing_id="nsp")
        self.assertEqual(core.dedupe_within_category([a, b], NOW), 0)


class CrossCategoryOwnerTest(unittest.TestCase):
    def test_one_programme_in_two_categories_is_one_group(self):
        from pipeline import programme_owners
        # programme:internship_programmes-bench-careers-cern-1776c2 and programme:research-cern-technical-student
        a = row("internship_programmes-bench-careers-cern-1776c2", "CERN Technical Student Programme",
                "https://careers.cern/technical-student", "CERN", category="internship")
        b = row("research-cern-technical-student", "CERN Technical Student Programme",
                "https://home.cern/students/technical-student", "CERN", category="research")
        c = row("research-pnnl-internships", "PNNL Internships", "https://www.pnnl.gov/internships",
                "Pacific Northwest National Laboratory", category="research")
        d = row("internship-pnnl-business-intern", "PNNL Business Internship Program",
                "https://www.pnnl.gov/business-internships", "Pacific Northwest National Laboratory",
                category="internship")
        groups = programme_owners.find_groups([a, b, c, d])
        self.assertEqual([sorted(r["programme_id"] for r in g) for g in groups],
                         [sorted([a["programme_id"], b["programme_id"]])])


class TwinWinnerTest(unittest.TestCase):
    def test_hand_listed_beats_generated(self):
        hub = row("scholarships-hub-x-aaa", "X Scholarship", "https://x.org/s", "X", last_confirmed_at="2026-12-19")
        bench = row("scholarships-bench-x-bbb", "X Scholarship", "https://x.org/s", "X")
        seed = row("scholarship-x", "X Scholarship", "https://x.org/s", "X")
        self.assertIs(core.twin_winner([hub, bench, seed]), seed)

    def test_confirmed_then_evidence_then_older(self):
        old = row("scholarship-b", "X", "https://x.org/", "X", first_seen="2026-01-01T00:00:00Z")
        new = row("scholarship-a", "X", "https://x.org/", "X", first_seen="2026-06-01T00:00:00Z")
        self.assertIs(core.twin_winner([new, old]), old)  # older first_seen, not the id
        ev = dict(new, official_evidence={"deadline": {"quote": "Apply by 1 May"}})
        self.assertIs(core.twin_winner([old, ev]), ev)
        from core import lifecycle
        key = lifecycle.CONFIRMED_BY.get("programme", lifecycle.CONFIRMED_BY_DEFAULT)
        confirmed = dict(old, programme_id="scholarship-c", **{key: "2026-12-19T06:00:00+00:00"})
        self.assertIs(core.twin_winner([ev, confirmed]), confirmed)


class SameNamedProgrammeTest(unittest.TestCase):
    """One organiser's programme named two ways (research, open-source rows served on 2026-12-20)."""
    SLIDEROOM = "https://broadinstitute.slideroom.com/#/permalink/program/91898"

    def broad(self):
        # programme:research-hub-www-broadinstitute-org-bsrp-broad-summer-research-program-bs-636c11,
        # programme:research-list-hub-broad-students-broad-summer-research-program-bsrp-aeb2d52a and
        # programme:research-bench-www-broadinstitute-org-49a692 (SRPG, another programme of the institute)
        kw = dict(category="research", deadline="2027-01-10", application_url=self.SLIDEROOM)
        bsrp = row("research-hub-broad-bsrp", "Broad Summer Research Program",
                   "https://www.broadinstitute.org/bsrp/broad-summer-research-program-bsrp", "Broad Institute", **kw)
        bsrp_acronym = row("research-list-hub-broad-bsrp", "Broad Summer Research Program (BSRP)",
                           "https://www.broadinstitute.org/node/505", "Broad Institute of MIT and Harvard",
                           listing_id="broad-students", **kw)
        srpg = row("research-bench-broad", "Broad Institute Summer Research Program in Genomics (SRPG)",
                   "https://www.broadinstitute.org/bsrp", "Broad Institute", **kw)
        return bsrp, bsrp_acronym, srpg

    def test_spelled_name_words_drop_the_acronym(self):
        self.assertEqual(name_match.spelled_name_words("Broad Summer Research Program (BSRP)"),
                         ["broad", "summer", "research", "program"])
        self.assertEqual(name_match.name_words("Broad Summer Research Program (BSRP)"), ["bsrp"])

    def test_broad_bsrp_pair_merges_and_srpg_stays(self):
        bsrp, bsrp_acronym, srpg = self.broad()
        self.assertTrue(core.same_named_programme(bsrp, bsrp_acronym))
        self.assertFalse(core.same_named_programme(bsrp, srpg))  # "in Genomics" / SRPG is another programme
        self.assertFalse(core.same_named_programme(bsrp_acronym, srpg))
        rows = [srpg, bsrp, bsrp_acronym]
        self.assertEqual(core.dedupe_within_category(rows, NOW), 1)
        self.assertEqual(hidden(rows), {"research-list-hub-broad-bsrp": "research-hub-broad-bsrp"})
        self.assertIsNone(srpg.get("hidden_reason"))

    def test_leading_organiser_name_dropped(self):
        a = row("research-a", "Broad Summer Research Program", "https://www.broadinstitute.org/a", "Broad Institute",
                category="research")
        b = row("research-b", "Summer Research Program", "https://other-host.org/b", "Broad Institute",
                category="research")
        self.assertTrue(core.same_named_programme(a, b))

    def test_lfx_mentorship_on_two_hosts_of_one_site(self):
        # programme:lfx-mentorship and programme:lfx-mentorship-programme
        a = row("lfx-mentorship", "LFX Mentorship", "https://lfx.linuxfoundation.org/tools/mentorship",
                "The Linux Foundation", category="open-source-programmes")
        b = row("lfx-mentorship-programme", "LFX Mentorship", "https://mentorship.linuxfoundation.org/",
                "Linux Foundation", category="open-source-programmes")
        guide = row("open_source-hub-docs-linuxfoundation-org-lfx-mentorship-fd94c6", "LFX Mentorship Apply",
                    "https://docs.linuxfoundation.org/lfx/mentorship/mentor-guide", "Linux Foundation Documentation",
                    category="open-source-programmes", deadline="2027-05-31")
        self.assertTrue(core.same_named_programme(a, b))
        self.assertFalse(core.same_named_programme(a, guide))  # "apply" is a word of its own
        rows = [a, b, guide]
        self.assertEqual(core.dedupe_within_category(rows, NOW), 1)
        self.assertEqual(set(hidden(rows)), {"lfx-mentorship-programme"})

    def test_year_and_edition_words_do_not_count(self):
        a = row("s-a", "Acme Robotics Fellowship 2027", "https://acme.org/f", "Acme Trust", category="fellowship")
        b = row("s-b", "Acme Robotics Fellowship 5th Edition", "https://acme-fellows.org/", "Acme Trust",
                category="fellowship")
        self.assertTrue(core.same_named_programme(a, b))

    def test_what_tells_two_programmes_apart(self):
        base = row("s-a", "Acme Robotics Fellowship", "https://acme.org/f", "Acme Trust", category="fellowship",
                   deadline="2027-02-01")
        cases = {
            "a word of its own": dict(programme_name="Acme Robotics Fellowship in Genomics"),
            "a level word": dict(programme_name="Acme Robotics Postgraduate Fellowship"),
            "a city": dict(programme_name="Acme Robotics Fellowship Seattle"),
            "another award": dict(programme_name="Acme Robotics Prize"),
            "an award against none": dict(programme_name="Acme Robotics"),
            "another deadline": dict(deadline="2027-05-01"),
            "another organiser": dict(organizer="Acme Foundation"),
            "no organiser": dict(organizer=None),
            "a host as organiser": dict(organizer="acme.org"),
            "one listing": dict(listing_id="L"),
            "another year in a path of one site": dict(official_url="https://acme.org/2026/f"),
            "deadlines agree but a path of one site names another year": dict(official_url="https://acme.org/f-2026"),
        }
        for why, kw in cases.items():
            other = dict(base, programme_id="s-b", **{"official_url": "https://acme-fellows.org/", **kw})
            first = dict(base, listing_id="L") if why == "one listing" else base
            self.assertFalse(core.same_named_programme(first, other), why)
        self.assertTrue(core.same_named_programme(base, dict(base, programme_id="s-b",
                                                             official_url="https://acme-fellows.org/")))

    def test_organiser_extending_the_other_only_on_one_site_and_word_for_word(self):
        # NIH Clinical Center's own internship is not the NIH-wide one: the leading organiser name counts here.
        cc = row("r-cc", "NIH Clinical Center Summer Internship", "https://www.cc.nih.gov/training",
                 "NIH Clinical Center", category="research")
        sip = row("r-sip", "NIH Summer Internship Program (SIP)", "https://www.training.nih.gov/programs/sip", "NIH",
                  category="research")
        self.assertFalse(core.same_named_programme(cc, sip))
        far = dict(sip, programme_id="r-far", programme_name="NIH Clinical Center Summer Internship",
                   official_url="https://nih-cc-intern.org/")
        self.assertFalse(core.same_named_programme(cc, far))  # extended organiser on another site
        near = dict(far, official_url="https://www.nih.gov/cc-intern")
        self.assertTrue(core.same_named_programme(cc, near))

    def test_name_that_is_only_the_organiser_has_no_form(self):
        a = row("fi-seattle", "Founder Institute", "https://fi.co/s/seattle", "Founder Institute", category="startup")
        self.assertEqual(core.programme_name_forms(a), frozenset())
        self.assertFalse(core.same_named_programme(a, dict(a, programme_id="fi-denver",
                                                           official_url="https://fi.co/s/denver")))


if __name__ == "__main__":
    unittest.main()
