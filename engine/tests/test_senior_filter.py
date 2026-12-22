import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from core import job_scope  # noqa: E402
from pipeline.publish_supabase import is_serving  # noqa: E402


def setUpModule():
    # The serving rule with the job-level rollout off (core.job_scope; test_job_scope has the other side).
    setting = job_scope.using(job_scope.OFF)
    setting.__enter__()
    unittest.addModuleCleanup(setting.__exit__, None, None, None)


def job(**kw):
    r = {"url": "https://boards.test/j/1", "title": "Engineer", "lifecycle": "open"}
    r.update(kw)
    return r


class SeniorFilterTest(unittest.TestCase):
    def test_senior_jobs_not_served(self):
        self.assertFalse(is_serving(job(level="senior")))
        self.assertFalse(is_serving(job(stage_resolved="senior")))

    def test_early_and_unknown_jobs_still_served(self):
        self.assertTrue(is_serving(job()))
        self.assertTrue(is_serving(job(level="entry", stage_resolved="early")))

    def test_served_seniority_above_mid_not_served(self):
        # job:ee65c35be07643b3e7ff, job:c7bea6f42f7efba4a4f7: served with no/lead_staff level before.
        for title in ("Princ Engr-Technology Strategy", "Member of Technical Staff - AI Training Data",
                      "Staff Software Engineer", "Engineering Manager", "Director of Engineering",
                      "Sr Software Engineer"):
            self.assertFalse(is_serving(job(title=title)), title)
        for title in ("Member of Technical Staff - New Grad", "Software Engineer I", "Associate Software Engineer",
                      "Software Engineer", "Product Manager", "Engineer II", "Data Analyst"):
            self.assertTrue(is_serving(job(title=title)), title)

    def test_internships_and_programmes_never_filtered(self):
        self.assertTrue(is_serving(job(is_internship=True, level="senior")))
        self.assertTrue(is_serving(job(record_type="programme", level="senior")))


if __name__ == "__main__":
    unittest.main()
