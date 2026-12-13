"""Every programme category shard is registered in each list that names the categories."""
import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from categories import programme_core as core  # noqa: E402
from core import linkcheck, serving_quality, shards  # noqa: E402
from pipeline import coverage, export_d1, health_report, rowshape  # noqa: E402


def programme_categories():
    """{shard: programme category} for every shard that holds programme rows."""
    return {name: cat for name, scopes in shards.SHARD_SCOPES.items()
            for rtype, cat in scopes if rtype == "programme"}


class CategoryRegistryTest(unittest.TestCase):
    def test_every_programme_category_is_registered_everywhere(self):
        lists = {
            "rowshape._PROGRAMME_TYPES": set(rowshape._PROGRAMME_TYPES),
            "programme_core.PROGRAMME_CATEGORIES": set(core.PROGRAMME_CATEGORIES),
            "programme_core.OWNER_CATEGORY_PRIORITY": set(core.OWNER_CATEGORY_PRIORITY),
            "linkcheck.PROGRAMME_CATEGORIES": set(linkcheck.PROGRAMME_CATEGORIES),
            "serving_quality._CATEGORY_PRIORITY": set(serving_quality._CATEGORY_PRIORITY),
        }
        for shard, category in programme_categories().items():
            for name, members in lists.items():
                self.assertIn(category, members, "%s (shard %s) missing from %s" % (category, shard, name))
            db = export_d1._TYPE_DB.get(rowshape._PROGRAMME_TYPES[category])
            self.assertIn(db, export_d1.DB_NAMES, shard)
            self.assertIn(db, health_report.CATEGORY_WORKFLOWS, shard)
            self.assertIn(shard, coverage.CATEGORIES, shard)  # deadline audit reads every programme shard

    def test_internship_programmes_serve_into_the_internships_db(self):
        self.assertEqual(shards.SHARD_SCOPES["internship_programmes"], [("programme", "internship")])
        row = {"record_type": "programme", "category": "internship", "opportunity_type": "internship_programme"}
        self.assertEqual(shards.shard_of(row), "internship_programmes")
        self.assertEqual(rowshape._type_of(row), "internship")
        self.assertEqual(export_d1._TYPE_DB["internship"], "internships")
        self.assertIn("internships-programmes.yml", health_report.CATEGORY_WORKFLOWS["internships"])
        self.assertIn("sweep.yml", health_report.CATEGORY_WORKFLOWS["internships"])


WORKFLOWS = os.path.join(os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))),
                         ".github", "workflows")


def workflow(name):
    with open(os.path.join(WORKFLOWS, name), encoding="utf-8") as handle:
        return handle.read()


class WorkflowRegistryTest(unittest.TestCase):
    def test_every_programme_shard_is_wired_into_the_category_workflows(self):
        category, dispatcher, health = workflow("_category.yml"), workflow("categories.yml"), workflow("data-health.yml")
        loop = next(line for line in health.splitlines() if "for CAT in" in line).replace(";", " ").split()
        for shard in programme_categories():
            self.assertIn("            %s)" % shard, category, shard)  # collector case
            self.assertIn("          - %s\n" % shard, dispatcher, shard)  # dispatch option
            self.assertIn('"%s":' % shard, dispatcher, shard)  # timeout
            self.assertIn(shard, loop, shard)  # coverage download

    def test_reference_sync_runs_for_every_reference_category(self):
        # _category.yml asks the engine (reference_doc.CATEGORY_DB) instead of listing categories.
        from pipeline import reference_doc
        category = workflow("_category.yml")
        self.assertIn('python3 -m pipeline.sync_ref_d1 --list-categories | grep -qx "$CAT"', category)
        self.assertEqual(category.count("steps.ref.outputs.is_ref == 'true'"), 2)  # live + dry-run sync
        self.assertIn('if [ "${{ steps.ref.outputs.is_ref }}" = "true" ]; then', category)  # slug restore
        self.assertNotIn('"scholarships","fellowships"', category)
        self.assertEqual(category.count('pipeline.sync_ref_d1 --shard "$CAT"'), 3)
        for shard in reference_doc.CATEGORIES:
            self.assertIn("uses: ./.github/workflows/_category.yml", workflow(
                {"internship_programmes": "internships-programmes.yml"}.get(shard, shard.replace("_", "-") + ".yml")))

    def test_internship_programmes_workflow(self):
        from pipeline import run_checks
        self.assertIn("internships-programmes", run_checks.WORKFLOW_FILES)
        text = workflow("internships-programmes.yml")
        self.assertIn("category: internship_programmes", text)
        self.assertIn("d1_max_internship_writes: 1000", text)
        self.assertIn("timeout: 25", text)
        category = workflow("_category.yml")
        self.assertIn("if: ${{ inputs.category != 'internship_programmes' }}", category)  # no Supabase publish
        self.assertEqual(category.count('--max-internship-writes "${{ inputs.d1_max_internship_writes }}"'), 3)


class CareersHostTest(unittest.TestCase):
    def test_careers_and_jobs_hosts_are_official_for_internships(self):
        for url in ("https://careers.un.org/internships", "https://careers.cern/technical-student",
                    "https://jobs.ilo.org/internship"):
            ok, why = core.programme_title_ok("UN Internship Programme", url, "internship")
            self.assertTrue(ok, (url, why))

    def test_ats_hosts_stay_rejected_for_internships(self):
        for url in ("https://boards.greenhouse.io/acme/jobs/1", "https://acme.wd1.myworkdayjobs.com/x",
                    "https://www.linkedin.com/jobs/view/1"):
            self.assertEqual(core.programme_title_ok("Summer Internship Programme", url, "internship"),
                             (False, "job_board_host"), url)

    def test_careers_host_rule_kept_for_other_categories(self):
        for category in ("research", "fellowship", "scholarship"):
            self.assertEqual(core.programme_title_ok("Summer Research Programme", "https://careers.cern/x", category),
                             (False, "job_board_host"), category)

    def test_internship_nouns(self):
        for title in ("MEA Internship", "EC Blue Book Traineeship", "Goldman Sachs Summer Analyst",
                      "CERN Technical Student", "ESA Young Graduate Trainee", "RBI Summer Placement"):
            self.assertTrue(core.programme_title_ok(title, "https://example.org/p", "internship")[0], title)
        self.assertFalse(core.programme_title_ok("MEA Internship", "https://example.org/p", "fellowship")[0])


if __name__ == "__main__":
    unittest.main()
