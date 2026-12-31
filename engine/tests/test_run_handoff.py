"""scripts/run_handoff.sh (with the stand-in `aws` of test_lake_s3) and crawl.yml's use of it."""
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

SCRIPT = os.path.join(ENGINE, "scripts", "run_handoff.sh")


class RunHandoff(unittest.TestCase):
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
        self.parent = os.path.join(self.dir, "artifacts")
        self.folder("leg-0", {"pages.jsonl": "a\n", "frontier/0.jsonl": "b\n"})

    def folder(self, name, files):
        for file, text in files.items():
            path = os.path.join(self.parent, name, file)
            os.makedirs(os.path.dirname(path), exist_ok=True)
            with open(path, "w") as fh:
                fh.write(text)
        return os.path.join(self.parent, name)

    def run_script(self, *args, run="1", **env):
        full = dict(os.environ, PATH=os.path.join(self.dir, "bin") + ":" + os.environ["PATH"],
                    AWS_S3_BUCKET="bucket", FAKE_S3=self.s3, GITHUB_RUN_ID=run, **env)
        return subprocess.run(["bash", SCRIPT, *args], env=full, capture_output=True, text=True)

    def put(self, name="leg-0", **kw):
        return self.run_script("put", "crawl", name, os.path.join(self.parent, name), **kw).returncode

    def same(self, *names, **kw):
        return self.run_script("same", "crawl", self.parent, *(names or ["leg-0"]), **kw)

    def test_what_was_handed_over_comes_back_whole(self):
        self.assertEqual(self.put(), 0)
        out = os.path.join(self.dir, "new", "leg-0")
        self.assertEqual(self.run_script("get", "crawl", "leg-0", out).returncode, 0)
        with open(os.path.join(out, "frontier", "0.jsonl")) as fh:
            self.assertEqual(fh.read(), "b\n")
        self.assertEqual(sorted(os.listdir(out)), ["frontier", "pages.jsonl"])
        self.assertIn("2 files match", self.same().stdout)

    def test_get_never_writes_into_an_existing_folder(self):
        self.put()
        self.assertEqual(self.run_script("get", "crawl", "leg-0", os.path.join(self.parent, "leg-0")).returncode, 1)

    def test_another_runs_folder_is_not_taken(self):
        self.put(run="1")
        out = os.path.join(self.dir, "out")
        self.assertEqual(self.run_script("get", "crawl", "leg-0", out, run="2").returncode, 44)
        self.assertFalse(os.path.exists(out))
        self.assertEqual(self.same(run="2").returncode, 1)

    def test_a_leg_that_made_nothing_is_missing_in_both_places(self):
        self.assertEqual(self.put("leg-1"), 0)
        result = self.same("leg-0", "leg-1")
        self.assertEqual(result.returncode, 1)  # leg-0 was never sent
        self.put()
        result = self.same("leg-0", "leg-1")
        self.assertEqual((result.returncode, "leg-1: in neither place" in result.stdout), (0, True))

    def test_every_difference_fails(self):
        self.put()
        self.folder("leg-0", {"pages.jsonl": "changed\n"})
        self.assertEqual(self.same().returncode, 1)
        self.folder("leg-0", {"pages.jsonl": "a\n", "extra.txt": "x"})
        self.assertEqual(self.same().returncode, 1)
        shutil.rmtree(os.path.join(self.parent, "leg-0"))
        self.assertEqual(self.same().returncode, 1)

    def test_one_failure_does_not_hide_the_others(self):
        self.folder("leg-1", {"a": "1"})
        self.put("leg-1")
        result = self.same("leg-0", "leg-1")
        self.assertEqual(result.returncode, 1)
        self.assertIn("leg-1: 1 files match", result.stdout)

    def test_a_refused_read_or_write_fails(self):
        self.assertNotEqual(self.put(FAKE_DENY_PUT="1"), 0)
        self.put()
        result = self.same(FAKE_DENY="1")
        self.assertEqual(result.returncode, 1)
        self.assertIn("could not be read", result.stdout)

    def test_wrong_use_is_refused(self):
        for args in ([], ["put", "crawl", "x"], ["same", "crawl", "x"], ["delete", "a", "b", "c"]):
            self.assertEqual(self.run_script(*args).returncode, 2, args)


class CrawlWorkflow(unittest.TestCase):
    def setUp(self):
        with open(os.path.join(WORKFLOWS, "crawl.yml")) as fh:
            self.text = fh.read()

    def test_every_artifact_is_also_handed_over_and_compared(self):
        sent = set(re.findall(r"run_handoff\.sh put crawl \"?([\w$-]+)", self.text))
        self.assertEqual(sent, {"crawl-seeds", "crawl-leg-$PART", "crawl-result"})
        self.assertIn("run_handoff.sh same crawl", self.text)

    def test_steps_that_read_web_pages_have_no_storage_keys(self):
        for step in re.split(r"\n      - ", self.text):
            if "pipeline.crawl " in step or "pipeline.crawl_merge" in step:
                self.assertNotIn("AWS_", step)
        self.assertNotIn("AWS_", self.text.split("\njobs:")[0])


if __name__ == "__main__":
    unittest.main()
