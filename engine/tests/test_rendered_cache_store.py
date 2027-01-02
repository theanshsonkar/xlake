"""scripts/rendered_cache.sh (with the stand-in `aws` of test_lake_s3) and the workflows that use it."""
import os
import re
import shutil
import stat
import subprocess
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from test_lake_s3 import ENGINE, FAKE_AWS, WORKFLOWS  # noqa: E402

SCRIPT = os.path.join(ENGINE, "scripts", "rendered_cache.sh")


class RenderedCacheStore(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dir, self.s3 = tmp.name, os.path.join(tmp.name, "s3")
        os.makedirs(os.path.join(self.dir, "bin"))
        os.makedirs(self.s3)
        aws = os.path.join(self.dir, "bin", "aws")
        with open(aws, "w") as fh:
            fh.write(FAKE_AWS)
        os.chmod(aws, os.stat(aws).st_mode | stat.S_IXUSR)
        self.cache = os.path.join(self.dir, "cache")
        self.page("a", "one")
        self.page("b", "two")

    def page(self, name, text):
        os.makedirs(self.cache, exist_ok=True)
        with open(os.path.join(self.cache, name + ".json"), "w") as fh:
            fh.write(text)

    def run_script(self, command, folder=None, **env):
        full = dict(os.environ, PATH=os.path.join(self.dir, "bin") + ":" + os.environ["PATH"],
                    AWS_S3_BUCKET="bucket", FAKE_S3=self.s3, **env)
        return subprocess.run(["bash", SCRIPT, command, folder or self.cache], env=full,
                              capture_output=True, text=True)

    def fails(self, result, message):
        self.assertNotEqual(result.returncode, 0)
        self.assertIn(message, result.stdout + result.stderr)

    def test_a_saved_cache_matches_and_loads_whole(self):
        self.assertEqual(self.run_script("save").returncode, 0)
        self.assertEqual(self.run_script("same").returncode, 0)
        out = os.path.join(self.dir, "loaded")
        self.assertEqual(self.run_script("load", out).returncode, 0)
        self.assertEqual(sorted(os.listdir(out)), ["a.json", "b.json"])
        with open(os.path.join(out, "a.json")) as fh:
            self.assertEqual(fh.read(), "one")

    def test_saving_replaces_the_stored_copy(self):
        self.run_script("save")
        os.unlink(os.path.join(self.cache, "b.json"))
        self.assertEqual(self.run_script("save").returncode, 0)
        out = os.path.join(self.dir, "loaded")
        self.run_script("load", out)
        self.assertEqual(os.listdir(out), ["a.json"])

    def test_every_difference_fails(self):
        self.run_script("save")
        self.page("a", "changed")
        self.fails(self.run_script("same"), "differ")
        self.page("a", "one")
        self.page("c", "extra")
        self.fails(self.run_script("same"), "differ")
        os.unlink(os.path.join(self.cache, "c.json"))
        os.unlink(os.path.join(self.cache, "b.json"))
        self.fails(self.run_script("same"), "differ")

    def test_no_pages_is_a_failure(self):
        shutil.rmtree(self.cache)
        self.fails(self.run_script("save"), "no pages to store")
        os.makedirs(self.cache)
        self.fails(self.run_script("save"), "no pages to store")
        self.fails(self.run_script("same"), "no pages in")
        self.assertEqual(os.listdir(self.s3), [])

    def test_a_missing_or_unreadable_copy_fails_and_leaves_no_folder(self):
        out = os.path.join(self.dir, "loaded")
        self.fails(self.run_script("load", out), "not stored")
        self.fails(self.run_script("same"), "not stored")
        self.run_script("save")
        self.fails(self.run_script("load", out, FAKE_DENY="1"), "could not be read")
        self.fails(self.run_script("same", FAKE_DENY="1"), "could not be read")
        self.assertFalse(os.path.exists(out))

    def test_a_refused_write_fails(self):
        self.fails(self.run_script("save", FAKE_DENY_PUT="1"), "could not be stored")
        self.fails(self.run_script("save", LAKE_S3_READ_ONLY="1"), "could not be stored")


class Workflows(unittest.TestCase):
    def steps(self, name):
        with open(os.path.join(WORKFLOWS, name)) as fh:
            return re.split(r"\n      - ", fh.read())

    def step(self, workflow, command):
        found = [s for s in self.steps(workflow) if "rendered_cache.sh " + command in s]
        self.assertEqual(len(found), 1, (workflow, command))
        return found[0]

    def test_the_weekly_render_stores_after_the_commit_and_only_that_step_has_keys(self):
        steps = self.steps("rendered-pages.yml")
        store = self.step("rendered-pages.yml", "save")
        self.assertIn("!inputs.dry_run", store)
        self.assertNotIn("continue-on-error", store)
        self.assertGreater(steps.index(store), next(i for i, s in enumerate(steps) if "pipeline.commit_owned" in s))
        self.assertEqual([s for s in steps if "AWS_" in s], [store])

    def test_the_daily_check_compares_read_only(self):
        step = self.step("reads-check.yml", "same")
        self.assertIn('LAKE_S3_READ_ONLY: "1"', step)
        self.assertNotIn("continue-on-error", step)

    def test_category_runs_can_load_it_but_do_not_yet(self):
        step = self.step("_category.yml", "load")
        self.assertIn("env.RENDERED_FROM_S3 == 'true'", step)
        self.assertIn("XLAKE_RENDERED_CACHE=", step)
        self.assertNotIn("continue-on-error", step)
        self.assertIn("RENDERED_FROM_S3: 'false'", "".join(self.steps("_category.yml")))


if __name__ == "__main__":
    unittest.main()
