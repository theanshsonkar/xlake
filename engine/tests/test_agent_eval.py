import json
import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from core import agent_eval  # noqa: E402
from pipeline import agent_eval as runner  # noqa: E402

TODAY = "2026-12-18"


def row(**kw):
    r = {"id": "programme:x", "type": "research", "title": "REU Computer Science", "org": "Example University",
         "status": "open", "deadline": "2027-02-01", "country": "US",
         "url": "https://cs.example.edu/reu", "apply_url": "https://cs.example.edu/reu/apply"}
    r.update(kw)
    return r


Q = {"id": "q1", "cat": "research", "region": "US", "style": "search", "tool": "search", "args": {},
     "need": {"types": ["research"], "country": "US", "terms_any": ["computer", "reu"]}}


class Faults(unittest.TestCase):
    def test_good_row_has_no_faults(self):
        self.assertEqual(agent_eval.row_faults(row(), Q["need"], TODAY), [])

    def test_aggregator_and_missing_link(self):
        self.assertIn("aggregator_link", agent_eval.row_faults(row(apply_url="https://unstop.com/x"), Q["need"], TODAY))
        self.assertIn("no_official_link", agent_eval.row_faults(row(apply_url=None, url=None), Q["need"], TODAY))

    def test_past_deadline_served_open(self):
        self.assertIn("past_deadline_open", agent_eval.row_faults(row(deadline="2026-11-01"), Q["need"], TODAY))
        self.assertNotIn("past_deadline_open",
                         agent_eval.row_faults(row(deadline="2026-11-01", status="upcoming"), Q["need"], TODAY))

    def test_site_admissions_link_is_generic(self):
        r = row(url="https://www.csi.cuny.edu/academics/cs/reu", apply_url="https://www.csi.cuny.edu/admissions/applying-csi")
        self.assertIn("generic_link", agent_eval.row_faults(r, Q["need"], TODAY))

    def test_off_type_country_topic(self):
        f = agent_eval.row_faults(row(type="grant", country="GB", title="Travel Grant"), Q["need"], TODAY)
        self.assertEqual({"off_type", "off_country", "off_topic"} & set(f), {"off_type", "off_country", "off_topic"})

    def test_short_terms_match_whole_words(self):
        need = {"terms_any": ["ai"]}
        self.assertIn("off_topic", agent_eval.row_faults(row(title="Daily Fellowship", org="Main"), need, TODAY))
        self.assertNotIn("off_topic", agent_eval.row_faults(row(title="AI Fellowship"), need, TODAY))


class Verdicts(unittest.TestCase):
    def test_pass_and_fail(self):
        ok = agent_eval.score_answer(Q, {"results": [row(), row(id="b", title="REU Computing Systems")]}, TODAY)
        self.assertTrue(ok["pass"])
        bad = agent_eval.score_answer(Q, {"results": [row(), row(deadline="2026-01-01")]}, TODAY)
        self.assertFalse(bad["pass"])
        self.assertEqual(bad["wrong"], 1)

    def test_empty_and_error(self):
        self.assertTrue(agent_eval.score_answer(Q, {"results": []}, TODAY)["empty"])
        self.assertFalse(agent_eval.score_answer(Q, None, TODAY)["pass"])

    def test_duplicates_in_top_results(self):
        v = agent_eval.score_answer(Q, {"results": [row(), row(id="b")]}, TODAY)
        self.assertIn("duplicate", v["rows"][1]["faults"])

    def test_summary_groups(self):
        v = [agent_eval.score_answer(Q, {"results": [row()]}, TODAY)]
        s = agent_eval.summarise([Q], v)
        self.assertEqual(s["overall"]["pass"], 1.0)
        self.assertIn("research", s["cat"])
        self.assertIn("US", s["region"])


class Fixture(unittest.TestCase):
    def test_queries_are_well_formed(self):
        qs = runner.load_queries()
        self.assertGreaterEqual(len(qs), 120)
        self.assertEqual(len({q["id"] for q in qs}), len(qs))
        tools = {"search", "deadlines", "opening_soon"}
        for q in qs:
            self.assertIn(q["tool"], tools, q["id"])
            self.assertIn(q["region"], ("US", "global", "IN"), q["id"])
            json.dumps(q["args"])
            self.assertIsInstance(q.get("need"), dict, q["id"])


if __name__ == "__main__":
    unittest.main()
