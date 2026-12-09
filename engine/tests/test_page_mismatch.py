"""Rows whose facts belong to another programme: the official page is about a differently
named programme (core.page_subject), a hub seed duplicating a hand-listed programme on the
same site (programme_core.hide_hub_duplicates), and one partner country's eligibility on a
multi-country page (core.page_sections). Positives come from served rows that showed
another programme's facts; negatives are served rows that must stay served."""
import contextlib
import io
import json
import os
import sys
import tempfile
import unittest
from datetime import datetime, timezone
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from categories import programme_core as core  # noqa: E402
from categories import programme_enrich as enrich  # noqa: E402
from core import lifecycle, name_match, page_sections, page_subject  # noqa: E402
from pipeline import publish_supabase as ps  # noqa: E402

NOW = "2026-12-09T00:00:00+00:00"


def subject(title="", h1="", final_url=None):
    out = {"title": title, "h1": h1}
    if final_url:
        out["final_url"] = final_url
    return out


def row(name, url, subj=None, **extra):
    r = {"record_type": "programme", "category": "fellowship", "programme_id": extra.pop("pid", "p-" + name[:10]),
         "programme_name": name, "organizer": extra.pop("organizer", name), "official_url": url,
         "source_kind": "official", "lifecycle": "open", "lifecycle_at": NOW}
    if subj is not None:
        r[page_subject.FIELD] = subj
    r.update(extra)
    return r


ATLAS = row("Atlas Corps", "https://www.atlascorps.org/", subject(
    "Robertson Foundation Global Governance Leadership Lab | Cultural Vistas",
    "RFG Global Governance Leadership Lab",
    "https://culturalvistas.org/our-programs/internships-fellowships/robertson-foundation-global-governance-leadership-lab"))


class NameMatch(unittest.TestCase):
    def test_typo_is_the_same_word(self):
        self.assertTrue(name_match.same_word("gloablink", "globalink"))
        self.assertTrue(name_match.same_word("fellowhsip", "fellowship"))

    def test_short_words_and_numbers_must_be_equal(self):
        self.assertFalse(name_match.same_word("mit", "mis"))
        self.assertFalse(name_match.same_word("2026", "2027"))

    def test_plural_fold_keeps_atlas(self):
        self.assertEqual(name_match.tokens("The Atlas Fellows Programs"), ["atlas", "fellow", "program"])

    def test_covers(self):
        self.assertTrue(name_match.covers(["mitacs", "gloablink"], ["mitacs", "globalink", "research", "internship"]))
        self.assertFalse(name_match.covers([], ["a"]))


class PageSubjectCapture(unittest.TestCase):
    def test_title_h1_and_redirect(self):
        html = "<html><head><title>RFG Lab | Cultural Vistas</title></head><body><h1>RFG Global Lab</h1></body></html>"
        self.assertEqual(page_subject.capture(html, "https://culturalvistas.org/x", "https://www.atlascorps.org/"),
                         {"title": "RFG Lab | Cultural Vistas", "h1": "RFG Global Lab", "final_url": "https://culturalvistas.org/x"})

    def test_same_url_is_not_a_redirect(self):
        out = page_subject.capture("<title>A</title>", "https://atlascorps.org", "https://www.atlascorps.org/")
        self.assertNotIn("final_url", out)

    def test_page_without_headline_records_nothing(self):
        self.assertIsNone(page_subject.capture("<p>text</p>", None, "https://a.org/"))


class PageSubjectMismatch(unittest.TestCase):
    def test_atlas_corps_page_is_another_programme(self):
        self.assertEqual(page_subject.mismatch(ATLAS), page_subject.REASON)

    def test_scholarship_portal_page_of_another_scholarship(self):
        r = row("Potter College Creative Arts Scholarship — Incoming Freshman",
                "https://lander.academicworks.com/opportunities/9920",
                subject("Nahn Joo Chang Scholarship - Lander Foundation Scholarships"))
        self.assertEqual(page_subject.mismatch(r), page_subject.REASON)

    def test_redirect_to_another_programme(self):
        r = row("Quantitative Research Summer Internship", "https://websim.worldquantchallenge.com/en/cms/wqc/summerprograms/india",
                subject("Consultant Program for Quant Researchers | WorldQuant BRAIN",
                        "Could you be a BRAIN Research Consultant?", "https://worldquantbrain.com/consultant"))
        self.assertEqual(page_subject.mismatch(r), page_subject.REASON)

    def test_page_naming_the_programme_is_kept(self):
        r = row("Mitacs Globalink Research Internship", "https://www.mitacs.ca/our-programs/globalink-research-internship-students/",
                subject("Embark on a Global Research Journey with Globalink Internship", "Globalink Research Internship: Students"))
        self.assertIsNone(page_subject.mismatch(r))

    def test_acronyms_are_the_programme(self):
        yseali = row("YSEALI Professional Fellows Program", "https://asean.usmission.gov/yseali/",
                     subject("Young Southeast Asian Leaders Initiative - U.S. Mission to ASEAN", "U.S. Mission to ASEAN"))
        iitb = row("IIT Bombay Research Internship", "https://www.ircc.iitb.ac.in/IRCC-Webpage/IITBInternship/",
                   subject("IITB Internship"))
        self.assertIsNone(page_subject.mismatch(yseali))
        self.assertIsNone(page_subject.mismatch(iitb))

    def test_word_stem_names_the_programme(self):
        # "Postdoc" in the name, "Postdoctoral Programme" on the page: the same programme family.
        eipod = row("EMBL Interdisciplinary Postdoc (EIPOD)", "https://www.embl.org/about/info/postdoctoral-programme/",
                    subject("Postdoctoral Programme – Join a dynamic research community of more than 1,000 scientists",
                            "Postdoctoral Programme"))
        self.assertIsNone(page_subject.mismatch(eipod))
        # Stems shorter than 6 letters do not count: "Leader" is not the "Leadership Lab".
        self.assertEqual(page_subject.mismatch(ATLAS), page_subject.REASON)

    def test_run_together_name(self):
        r = row("Golden Key Scholarships", "https://www.goldenkey.org/scholarships",
                subject("Scholarships – GoldenKey", "Honor Society Scholarships for Academics, Leadership & Service"))
        self.assertIsNone(page_subject.mismatch(r))

    def test_renamed_programme_on_its_own_url_is_kept(self):
        mitchell = row("Mitchell Scholarship", "https://www.us-irelandalliance.org/mitchellscholarship",
                       subject("The US-Ireland Alliance Scholarship | US-Ireland Alliance", "The US-Ireland Alliance Scholarship"))
        holland = row("Holland Scholarship", "https://www.studyinholland.nl/finances/holland-scholarship",
                      subject("NL Scholarship | Study in NL", "NL Scholarship", "https://www.studyinnl.org/finances/nl-scholarship"))
        self.assertIsNone(page_subject.mismatch(mitchell))
        self.assertIsNone(page_subject.mismatch(holland))

    def test_generic_or_site_headlines_name_no_programme(self):
        for title, h1 in (("Scholarship Search", "Scholarship Search"),
                          ("Fellowships & Funding | Office of the Vice Provost", "Fellowships & Funding"),
                          ("Presidential Hall - Montana State University Scholarships", ""),
                          ("Sign In - Bowling Green State University Scholarships", "Welcome!"),
                          ("Program Catalog", "Program Catalog"),
                          ("International Scholarships & Study Abroad Programs | IIE", "Find a Scholarship or Program"),
                          ("Youth Scholarships - VFW", "Youth Scholarships"),
                          ("Luddy School of Informatics, Computing, and Engineering", "Luddy School of Informatics")):
            with self.subTest(title=title):
                r = row("Voice of Democracy Scholarship", "https://example.org/x", subject(title, h1))
                self.assertIsNone(page_subject.mismatch(r))

    def test_hand_verified_listing_and_unread_rows_are_not_judged(self):
        self.assertIsNone(page_subject.mismatch(dict(ATLAS, manually_verified=True)))
        self.assertIsNone(page_subject.mismatch(dict(ATLAS, listing_id="nsp")))
        self.assertIsNone(page_subject.mismatch(dict(ATLAS, page_subject=None)))
        self.assertIsNone(page_subject.mismatch(row("Atlas Corps", "https://www.atlascorps.org/")))

    def test_serving_gate_withholds_with_the_reason(self):
        self.assertEqual(ps.quality_reason(ATLAS), page_subject.REASON)
        self.assertEqual(ps.unserved_reason(ATLAS), page_subject.REASON)
        self.assertEqual(ps.build_serving([ATLAS]), [])
        kept = dict(ATLAS, page_subject=subject("Atlas Corps Fellowship | Atlas Corps", "Atlas Corps"))
        self.assertIsNone(ps.quality_reason(kept))


class CollectStoresPageSubject(unittest.TestCase):
    HTML = ("<html><head><title>RFG Global Governance Leadership Lab | Cultural Vistas</title></head><body>"
            "<h1>RFG Global Governance Leadership Lab</h1><p>This fellowship program is fully funded.</p>"
            "<p>Applications open November 19, 2026. Application deadline: January 8, 2027.</p></body></html>")

    def _collect(self, fetch, rows=()):
        seeds = [{"programme_id": "atlas", "official_url": "https://www.atlascorps.org/", "source_id": "atlas",
                  "programme_name": "Atlas Corps", "organizer": "Atlas Corps"}]
        cfg = core.ProgrammeConfig("fellowship", "fellowship", seeds, "", "")
        with tempfile.TemporaryDirectory() as d, contextlib.redirect_stdout(io.StringIO()), \
                mock.patch.object(core, "load_verifications", return_value=[]), \
                mock.patch.object(core, "recheck_official_urls", return_value=core.NO_RECHECK), \
                mock.patch("categories.programme_core.robots.allowed", return_value=(True, "ok")):
            lake = os.path.join(d, "l.json")
            with open(lake, "w") as f:
                json.dump(list(rows), f)
            core.collect(cfg, fetch=fetch, lake_path=lake, observations_path=os.path.join(d, "o.json"),
                         checked_at=datetime(2026, 12, 9, tzinfo=timezone.utc))
            with open(lake) as f:
                return {r["programme_id"]: r for r in json.load(f)}

    def test_good_read_records_the_headline_and_final_url(self):
        after = self._collect(lambda url: (self.HTML, "https://culturalvistas.org/rfg-lab"))
        subj = after["atlas"][page_subject.FIELD]
        self.assertEqual(subj["h1"], "RFG Global Governance Leadership Lab")
        self.assertEqual(subj["final_url"], "https://culturalvistas.org/rfg-lab")
        self.assertEqual(page_subject.mismatch(after["atlas"]), page_subject.REASON)

    def test_failed_read_keeps_the_last_good_subject(self):
        old = dict(ATLAS, programme_id="atlas", page_subject=subject("Atlas Corps", "Atlas Corps"))

        def fetch(url):
            raise RuntimeError("HTTP 503")
        after = self._collect(fetch, [old])
        self.assertEqual(after["atlas"][page_subject.FIELD], subject("Atlas Corps", "Atlas Corps"))
        self.assertEqual(lifecycle.state(after["atlas"]), "open")


def research(pid, name, url, **extra):
    return row(name, url, pid=pid, category="research", organizer="Mitacs", **extra)


GRI = research("research-mitacs-globalink-research-internship", "Mitacs Globalink Research Internship",
               "https://www.mitacs.ca/our-programs/globalink-research-internship-students/", manually_verified=True,
               lifecycle="upcoming")
GRA = research("research-mitacs-globalink-research-award", "Mitacs Globalink Research Award",
               "https://www.mitacs.ca/our-programs/globalink-research-award/", lifecycle="closed",
               hidden_reason="duplicate_other_category")
HUB = research("research-hub-www-mitacs-ca-en-programs-de62ed", "MITACS Gloablink",
               "https://www.mitacs.ca/en/programs/globalink/globalink-research-internship")


class HubDuplicates(unittest.TestCase):
    def _rows(self, *rows):
        return [json.loads(json.dumps(r)) for r in rows]

    def test_typo_hub_seed_is_withheld_as_duplicate_of_the_curated_row(self):
        rows = self._rows(GRI, GRA, HUB)
        with contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(core.hide_hub_duplicates(rows, NOW), 1)
        hub = rows[2]
        self.assertEqual(hub["hidden_reason"], "duplicate_same_category")
        self.assertEqual(hub["duplicate_of"], GRI["programme_id"])
        self.assertTrue(lifecycle.withheld(hub))
        self.assertFalse(ps.is_serving(hub))
        self.assertIsNone(rows[0].get("hidden_reason"))

    def test_same_name_other_url_variant_word_on_hub_path(self):
        curated = row("NVIDIA Graduate Fellowship", "https://research.nvidia.com/graduate-fellowships", pid="fellowship-nvidia-graduate",
                      lifecycle="upcoming")
        hub = row("NVIDIA Fellowship", "https://www.nvidia.com/en-us/research/graduate-fellowships",
                  pid="fellowships-hub-www-nvidia-com-bd2095", lifecycle="upcoming")
        self.assertEqual(core.hub_curated_twin(hub, [curated]), curated)

    def test_ambiguous_or_unsupported_matches_stay_served(self):
        award_live = dict(GRA, hidden_reason=None, lifecycle="open")
        # The hub URL path names the internship, not the award: still exactly one twin.
        self.assertEqual(core.hub_curated_twin(HUB, [GRI, award_live]), GRI)
        # A hub URL that names neither leaves two candidates: ambiguous, kept.
        bare = dict(HUB, official_url="https://www.mitacs.ca/en/globalink")
        self.assertIsNone(core.hub_curated_twin(bare, [dict(GRI, programme_name="Mitacs Globalink Internship"),
                                                       dict(award_live, programme_name="Mitacs Globalink Award",
                                                            official_url="https://www.mitacs.ca/en/globalink-award")]))

    def test_other_host_track_or_level_is_not_a_duplicate(self):
        other_host = dict(HUB, official_url="https://mitacs.org/en/programs/globalink/globalink-research-internship")
        self.assertIsNone(core.hub_curated_twin(other_host, [GRI]))
        india = row("Rhodes Scholarship for India", "https://www.rhodeshouse.ox.ac.uk/scholarships/india/", pid="rhodes-india")
        hub = row("Rhodes Scholarship", "https://www.rhodeshouse.ox.ac.uk/scholarships/the-rhodes-scholarship/", pid="hub-rhodes")
        self.assertIsNone(core.hub_curated_twin(hub, [india]))
        pg = row("Example Postgraduate Scholarship", "https://example.org/pg/", pid="ex-pg")
        hub_ug = row("Example Scholarship", "https://example.org/scholarships/", pid="hub-ex")
        self.assertIsNone(core.hub_curated_twin(hub_ug, [pg]))
        one_word = dict(HUB, programme_name="Globalink")
        self.assertIsNone(core.hub_curated_twin(one_word, [GRI]))

    def test_closed_curated_row_never_hides_a_live_hub_row(self):
        closed = dict(GRI, lifecycle="closed")
        rows = self._rows(closed, HUB)
        with contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(core.hide_hub_duplicates(rows, NOW), 0)
        self.assertIsNone(rows[1].get("hidden_reason"))

    def test_closed_hand_verified_row_hides_its_unverified_hub_copy(self):
        # Schwarzman: the hand record says closed; a dateless hub copy must not keep serving it.
        curated = row("Schwarzman Scholars", "https://www.schwarzmanscholars.org/admissions/", pid="scholarship-schwarzman",
                      lifecycle="closed", hidden_reason="closed_deadline_passed", manually_verified=True)
        hub = row("Schwarzman Scholarship", "https://www.schwarzmanscholars.org/",
                  pid="scholarships-hub-www-schwarzmanscholars-org-cf9de8", lifecycle="unverified")
        rows = self._rows(curated, hub)
        with contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(core.hide_hub_duplicates(rows, NOW), 1)
        self.assertEqual(rows[1]["hidden_reason"], "duplicate_same_category")
        self.assertEqual(rows[1]["duplicate_of"], "scholarship-schwarzman")

    def test_curated_rows_are_never_hidden_by_this_pass(self):
        rows = self._rows(GRI, dict(GRI, programme_id="research-mitacs-gri-2", programme_name="Mitacs Globalink"))
        with contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(core.hide_hub_duplicates(rows, NOW), 0)


TAIWAN = "Eligible applicants: Applicants must be Taiwanese citizens enrolled full-time in an undergraduate program at a Taiwanese University."


def multi_country(sections, extra=""):
    body = "".join("<details><summary><strong>{}</strong> - 2027 Cohort Eligibility</summary><p>{}</p></details>".format(c, t)
                   for c, t in sections)
    return "<html><body><h1>Globalink Research Internship</h1>{}{}</body></html>".format(body, extra)


class CountrySections(unittest.TestCase):
    PAGE = multi_country([("India", "Applicants must be Indian citizens enrolled at an Indian university."),
                          ("Mexico", "Open to students at Mexican universities."),
                          ("Taiwan", TAIWAN)],
                         "<h2>Eligibility</h2><p>Applicants must be enrolled full-time in an undergraduate degree.</p>")

    def test_one_countrys_section_on_a_multi_country_page(self):
        self.assertEqual(page_sections.section_country(self.PAGE, TAIWAN), "TW")

    def test_a_general_sentence_is_kept(self):
        self.assertIsNone(page_sections.section_country(
            self.PAGE, "Applicants must be enrolled full-time in an undergraduate degree."))

    def test_quote_not_naming_its_section_country_is_kept(self):
        self.assertIsNone(page_sections.section_country(self.PAGE, "Open to students at Mexican universities and others."))
        page = multi_country([("India", "x"), ("Mexico", "y"), ("Taiwan", "Students in any discipline may apply to the programme.")])
        self.assertIsNone(page_sections.section_country(page, "Students in any discipline may apply to the programme."))

    def test_two_countries_are_not_a_multi_country_page(self):
        page = multi_country([("India", "x"), ("Taiwan", TAIWAN)])
        self.assertIsNone(page_sections.section_country(page, TAIWAN))

    def test_single_country_page_keeps_its_rule(self):
        html = "<html><body><h1>Fulbright-Nehru</h1><h2>Eligibility</h2><p>Applicants must be Indian citizens.</p></body></html>"
        self.assertIsNone(page_sections.section_country(html, "Applicants must be Indian citizens."))

    def test_enrichment_drops_the_section_eligibility(self):
        page = multi_country([("India", "Applicants must be Indian citizens enrolled at an Indian university."),
                              ("Mexico", "Applicants must be Mexican citizens at a Mexican university."),
                              ("Taiwan", TAIWAN)])
        text = " ".join(["Globalink Research Internship.", "Applicants must be Indian citizens enrolled at an Indian university.",
                         "Applicants must be Mexican citizens at a Mexican university.", TAIWAN])
        out = enrich.enrich_fields(page, text, "https://www.mitacs.ca/x")
        self.assertNotIn("Taiwanese", str(out.get("eligibility")))
        self.assertNotIn("Indian citizens", str(out.get("eligibility")))
        single = "<html><body><h2>Eligibility</h2><p>{}</p></body></html>".format(TAIWAN)
        self.assertIn("Taiwanese", enrich.enrich_fields(single, TAIWAN, "https://example.org/x").get("eligibility", ""))


if __name__ == "__main__":
    unittest.main()
