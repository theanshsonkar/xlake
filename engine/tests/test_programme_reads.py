"""Programme reads in the repo, in both places, and private (core/programme_reads, pipeline/programme_reads_store)."""
import contextlib
import gzip
import io
import json
import os
import random
import subprocess
import tempfile
import unittest
from unittest import mock

from core import programme_reads as pr
from pipeline import lake_store, source_reads
from pipeline import programme_reads_store as store
from tests.fake_bucket import FakeBucket

CAT = "community"


def read(source, day, result="failed", reason="http_403", url=None):
    return {"source_id": source, "official_url": url or "https://{}.org/p".format(source),
            "checked_at": "2026-12-{:02d}T00:00:00+00:00".format(day), "result": result, "reason": reason}


class TestCompact(unittest.TestCase):
    def test_same_answers_as_all_reads_also_after_later_ones(self):
        rnd = random.Random(7)
        for _ in range(60):
            reads = [read("s%d" % rnd.randrange(6), rnd.randrange(1, 9), rnd.choice(["failed", "actionable", "skipped"]),
                          rnd.choice(["http_403", "http_404", "timeout", "whatever"]),
                          "https://a.org/%d%s" % (rnd.randrange(6), rnd.choice(["", "/", "](junk"])))
                     for _ in range(40)]
            small = source_reads.compact(source_reads.compact(reads[:25]) + reads[25:])
            self.assertEqual(source_reads.index(small), source_reads.index(reads))
            self.assertLess(len(small), len(reads))


class Case(FakeBucket):
    def setUp(self):
        super().setUp()
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.ops = os.path.join(tmp.name, "operations")
        os.makedirs(self.ops)
        for target, name, value in ((pr, "OPERATIONS_DIR", self.ops), (source_reads, "OPERATIONS_DIR", self.ops),
                                    (pr, "RUN_DIR", os.path.join(tmp.name, "run")),
                                    (pr, "LATEST_DIR", os.path.join(tmp.name, "latest"))):
            patch = mock.patch.object(target, name, value)
            patch.start()
            self.addCleanup(patch.stop)
        self.stage(pr.BOTH)
        self.clock = 0

    def stage(self, stage):
        patch = mock.patch.dict(pr.STAGE, {c: stage if c == CAT else pr.REPO for c in pr.FILES}, clear=True)
        patch.start()
        self.addCleanup(patch.stop)

    def collect(self, *reads):
        """One category run: the collector's part, on a fresh machine."""
        if os.path.exists(pr.run_path(CAT)):
            os.unlink(pr.run_path(CAT))
        pr.record(pr.repo_path(CAT), list(reads))

    def save(self, dry_run=False):
        self.clock += 1
        return store.save(CAT, "20991228T{:06d}Z".format(self.clock), dry_run)

    def objects(self, kind):
        return {k: json.loads(gzip.decompress(v)) for k, v in self.tree().items() if "/%s" % kind in k}


class TestRecord(Case):
    def test_each_stage_writes_its_own_places(self):
        for stage, repo, run in ((pr.REPO, 1, None), (pr.BOTH, 2, 1), (pr.PRIVATE, 2, 1)):
            self.stage(stage)
            self.collect(read("a", 1))
            self.assertEqual(len(pr.read_list(pr.repo_path(CAT))), repo, stage)
            self.assertEqual(os.path.exists(pr.run_path(CAT)) and len(pr.read_list(pr.run_path(CAT))) or None, run, stage)

    def test_a_file_elsewhere_is_only_appended(self):
        path = os.path.join(self.s3, pr.FILES[CAT])
        pr.record(path, [read("a", 1)])
        pr.record(path, [read("b", 1)])
        self.assertEqual(len(pr.read_list(path)), 2)
        self.assertFalse(os.path.exists(pr.run_path(CAT)))

    def test_a_damaged_file_is_never_replaced(self):
        with open(pr.repo_path(CAT), "w") as fh:
            fh.write("[{")
        with self.assertRaises(ValueError):
            self.collect(read("a", 1))
        with open(pr.repo_path(CAT)) as fh:
            self.assertEqual(fh.read(), "[{")


class TestSaveAndCheck(Case):
    def test_first_copy_then_runs_rebuild_the_repo_file(self):
        self.collect(read("old", 1))
        self.collect(read("a", 2))
        self.assertIn("whole copy of 2 reads", self.save())
        self.collect(read("a", 3, "actionable"), read("b", 3))
        self.assertIn("2 reads this run", self.save())
        self.assertEqual(len(self.objects("whole")), 1)
        self.assertEqual([len(v) for v in self.objects("runs").values()], [2])
        self.assertIn("4 reads match", store.check(CAT))

    def test_dry_run_writes_nothing(self):
        self.collect(read("a", 1))
        self.save(dry_run=True)
        self.assertEqual(self.tree(), {})
        self.save()
        before = self.tree()
        self.collect(read("b", 2))
        self.assertIn("nothing written", self.save(dry_run=True))
        self.assertEqual(self.tree(), before)

    def test_a_run_that_was_not_saved_is_found_and_a_new_whole_copy_mends_it(self):
        self.collect(read("a", 1))
        self.save()
        self.collect(read("a", 2))  # committed, never saved to S3
        with self.assertRaises(store.Differs):
            store.check(CAT)
        self.collect(read("b", 3))
        with self.assertRaises(store.Differs):
            self.save()
        self.assertEqual(len(self.objects("runs")), 0)
        store.save_whole(CAT, "20991229T000000Z", False)
        self.assertIn("3 reads match", store.check(CAT))

    def test_check_finds_a_changed_run_and_a_stale_latest(self):
        self.collect(read("a", 1))
        self.save()
        self.collect(read("a", 2))
        self.save()
        run, = self.objects("runs")
        good = self.tree()
        self.put(run, gzip.compress(json.dumps([read("a", 2, reason="http_404")]).encode()))
        with self.assertRaises(store.Differs):
            store.check(CAT)
        self.put(run, good[run])
        store.check(CAT)
        self.put(store.key(CAT, "latest"), gzip.compress(json.dumps([read("a", 1)]).encode()))
        with self.assertRaises(store.Differs):
            store.check(CAT)

    def test_a_missing_latest_or_unreadable_s3_never_overwrites(self):
        self.collect(read("a", 1))
        self.save()
        self.collect(read("b", 2))
        os.unlink(os.path.join(self.s3, store.key(CAT, "latest")))
        before = self.tree()
        with self.assertRaises(lake_store.StoreError):
            self.save()
        with mock.patch.object(lake_store, "list_keys", side_effect=lake_store.StoreError("AccessDenied")):
            with self.assertRaises(lake_store.StoreError):
                self.save()
        self.assertEqual(self.tree(), before)

    def test_contact_addresses_are_not_stored_and_not_a_difference(self):
        self.collect(read("a", 1, reason="http_403 write to jo@uni.edu"))
        self.save()
        self.collect(read("b", 2, reason="http_403 write to jo@uni.edu"))
        self.save()
        self.assertNotIn("jo@uni.edu", json.dumps([self.objects("whole"), self.objects("runs"), self.objects("latest")]))
        store.check(CAT)

    def test_exit_codes_and_second_look(self):
        with contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(store.main(["check"]), 1)  # no copy yet
            self.collect(read("a", 1))
            self.assertEqual(store.main(["save", "--category", CAT]), 0)
            self.assertEqual(store.main(["check"]), 0)
            self.collect(read("a", 2))
            self.assertEqual(store.main(["check"]), 1)
            looked = []
            failed = store.check_all(5, sleep=looked.append, refresh=lambda: self.save())
        self.assertEqual((failed, looked), ({}, [5]))


class TestPrivate(Case):
    def test_readers_use_s3_and_answer_the_same(self):
        self.collect(read("a", 1), read("b", 1, "actionable"))
        self.save()
        before = source_reads.Reads(self.ops).of(CAT, source_id="a")
        self.stage(pr.PRIVATE)
        os.unlink(pr.repo_path(CAT))
        with self.assertRaises(OSError):  # not downloaded: an error, never "no reads known"
            source_reads.Reads(self.ops).of(CAT, source_id="a")
        store.fetch(CAT)
        self.assertEqual(source_reads.Reads(self.ops).of(CAT, source_id="a"), before)
        self.collect(read("a", 5, "actionable"))
        self.assertFalse(os.path.exists(pr.repo_path(CAT)))
        self.save()
        self.assertIn("3 reads match", store.check(CAT))
        store.fetch(CAT)
        self.assertEqual(source_reads.Reads(self.ops).of(CAT, source_id="a")["state"], "ok")

    def test_private_without_a_copy_fails(self):
        self.stage(pr.PRIVATE)
        self.collect(read("a", 1))
        for work in (self.save, lambda: store.check(CAT), lambda: store.fetch(CAT)):
            with self.assertRaises(lake_store.StoreError):
                work()

    def test_read_only_job_cannot_write(self):
        self.collect(read("a", 1))
        with mock.patch.dict(os.environ, {"LAKE_S3_READ_ONLY": "1"}):
            with self.assertRaises(lake_store.StoreError):
                self.save()
            done = subprocess.run(["bash", lake_store.SCRIPT, "copy", "a", "b"], capture_output=True, text=True)
        self.assertEqual((done.returncode, self.tree()), (3, {}))


if __name__ == "__main__":
    unittest.main()
