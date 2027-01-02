"""scripts/run_handoff.sh (with the stand-in `aws` of test_lake_s3) and crawl.yml's use of it."""
import os
import re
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

    def get(self, name="leg-0", **kw):
        return self.run_script("get", "crawl", name, os.path.join(self.dir, "out", name), **kw)

    def gather(self, *names, **kw):
        return self.run_script("gather", "crawl", os.path.join(self.dir, "out"), *names, **kw)

    def taken(self):
        out = os.path.join(self.dir, "out")
        return sorted(os.listdir(out)) if os.path.isdir(out) else []

    def test_what_was_handed_over_comes_back_whole(self):
        self.assertEqual(self.put(), 0)
        result = self.get()
        self.assertEqual(result.returncode, 0)
        self.assertIn("took leg-0 (2 files)", result.stdout)
        out = os.path.join(self.dir, "out", "leg-0")
        with open(os.path.join(out, "frontier", "0.jsonl")) as fh:
            self.assertEqual(fh.read(), "b\n")
        self.assertEqual(sorted(os.listdir(out)), ["frontier", "pages.jsonl"])

    def test_get_never_writes_into_an_existing_folder(self):
        self.put()
        self.assertEqual(self.run_script("get", "crawl", "leg-0", os.path.join(self.parent, "leg-0")).returncode, 1)

    def test_an_earlier_runs_folder_is_refused(self):
        self.put(run="1")
        result = self.get(run="2")
        self.assertEqual(result.returncode, 44)
        self.assertIn("handed over by run 1, not by this run (2)", result.stderr)
        self.assertEqual(self.taken(), [])

    def test_a_run_replaces_the_earlier_runs_folder(self):
        self.put(run="1")
        self.folder("leg-0", {"pages.jsonl": "new\n"})
        self.put(run="2")
        self.assertEqual(self.get(run="2").returncode, 0)
        with open(os.path.join(self.dir, "out", "leg-0", "pages.jsonl")) as fh:
            self.assertEqual(fh.read(), "new\n")

    def test_a_missing_or_old_leg_is_a_warning_and_the_others_are_taken(self):
        self.put(run="2")
        self.folder("leg-1", {"a": "1"})
        self.put("leg-1", run="1")
        result = self.gather("leg-0", "leg-1", "leg-2", run="2")
        self.assertEqual(result.returncode, 0)
        self.assertIn("::warning::leg-1: not handed over by this run", result.stdout)
        self.assertIn("::warning::leg-2: not handed over by this run", result.stdout)
        self.assertEqual(self.taken(), ["leg-0"])

    def test_a_refused_read_or_write_fails(self):
        self.assertNotEqual(self.put(FAKE_DENY_PUT="1"), 0)
        self.put()
        result = self.gather("leg-0", FAKE_DENY="1")
        self.assertEqual(result.returncode, 1)
        self.assertIn("::error::leg-0: could not be read", result.stdout)
        self.assertNotEqual(self.get(FAKE_DENY="1").returncode, 0)
        self.assertEqual(self.taken(), [])

    def test_wrong_use_is_refused(self):
        for args in ([], ["put", "crawl", "x"], ["gather", "crawl", "x"], ["delete", "a", "b", "c"]):
            self.assertEqual(self.run_script(*args).returncode, 2, args)


class CrawlWorkflow(unittest.TestCase):
    def setUp(self):
        with open(os.path.join(WORKFLOWS, "crawl.yml")) as fh:
            self.text = fh.read()
        self.steps = re.split(r"\n      - ", self.text)

    def test_folders_move_only_through_private_storage(self):
        self.assertNotIn("actions/upload-artifact", self.text)
        self.assertNotIn("actions/download-artifact", self.text)
        sent = set(re.findall(r"run_handoff\.sh put crawl \"?([\w$-]+)", self.text))
        self.assertEqual(sent, {"crawl-seeds", "crawl-leg-$PART", "crawl-result"})
        self.assertEqual(re.findall(r"run_handoff\.sh get crawl ([\w-]+)", self.text),
                         ["crawl-seeds", "crawl-seeds", "crawl-result"])
        legs = " ".join("crawl-leg-{}".format(i) for i in range(8))
        self.assertIn("run_handoff.sh gather crawl out/legs " + legs, self.text)
        self.assertIn("--in out/seeds out/legs/crawl-leg-{0..7} ", self.text)

    def test_a_failed_save_fails_its_job(self):
        saves = [step for step in self.steps if "run_handoff.sh put" in step]
        self.assertEqual(len(saves), 3)
        for step in saves:
            self.assertNotIn("continue-on-error", step)

    def test_the_memory_moves_on_only_after_the_result_is_saved(self):
        self.assertLess(self.text.index('put crawl "crawl-result"'), self.text.index("name: Save crawler memory"))

    def test_only_the_copy_steps_have_storage_keys(self):
        for step in self.steps:
            if "AWS_ACCESS" in step:
                self.assertTrue("run_handoff.sh" in step or "name: Archive run to S3" in step, step)
                self.assertNotIn("python3", step)
        self.assertNotIn("AWS_", self.text.split("\njobs:")[0])


if __name__ == "__main__":
    unittest.main()
