"""pipeline/restore_shard against a stand-in bucket."""
import contextlib
import gzip
import io
import json
import os
import re
import unittest
from unittest import mock

from core import lake_copies, shards
from pipeline import restore_shard
from tests.fake_bucket import FakeBucket

OLD, LATER = "20261226T050000Z", "20261227T050000Z"
LAKE = "lake/shards/community.json"


def rows(*ids, title="t", category="community"):
    return [{"record_type": "programme", "category": category, "programme_id": i, "title": title} for i in ids]


def packed(data):
    return gzip.compress(json.dumps(data).encode())


def jobs(*ids):
    return [{"platform": "lever", "url": "https://jobs.lever.co/x/%s" % i, "title": "t"} for i in ids]


class Restore(FakeBucket):
    def setUp(self):
        super().setUp()
        self.put(LAKE, packed(rows("a", "b", title="new") + rows("c")))
        self.put("archive/shards/community-%s.json.gz" % OLD, packed(rows("a", "b", "d")))

    def run_it(self, *args, shard="community"):
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            code = restore_shard.main([shard, *args])
        return code, out.getvalue()

    def code(self, stamp=OLD, shard="community"):
        out = self.run_it("--backup", stamp, shard=shard)[1]
        return re.search(r"exact restore: (\w+)", out)[1]

    def before_restore(self, name="community"):
        return [k for k in self.tree() if k.startswith(lake_copies.BEFORE_RESTORE + name + "-")]

    def refused(self, *args, says, shard="community"):
        before = self.tree()
        code, out = self.run_it(*args, shard=shard)
        self.assertEqual(code, 1, out)
        self.assertIn(says, out)
        self.assertEqual(self.tree(), before)

    def test_no_backup_lists_the_copies(self):
        self.put("archive/shards/community-%s.json.gz" % LATER, packed(rows("a")))
        code, out = self.run_it()
        self.assertEqual((code, [line.split()[0] for line in out.splitlines()]), (0, [OLD, LATER]))

    def test_practice_shows_the_change_and_writes_nothing(self):
        before = self.tree()
        code, out = self.run_it("--backup", OLD)
        self.assertEqual(code, 0)
        self.assertIn("would come back 1, would leave the lake 1, would change 2, same 0", out)
        self.assertIn("PRACTICE: nothing was written", out)
        self.assertEqual((self.tree(), self.puts()), (before, []))

    def test_real_restore_saves_the_current_data_first_and_deletes_nothing(self):
        before, code = self.tree(), self.code()
        self.assertEqual(self.run_it("--backup", OLD, "--execute", code)[0], 0)
        after = self.tree()
        (kept,) = self.before_restore()
        self.assertEqual(after[kept], before[LAKE])
        self.assertEqual(json.loads(gzip.decompress(after[LAKE])), rows("a", "b", "d"))
        self.assertEqual({k: v for k, v in after.items() if k not in (LAKE, kept)},
                         {k: v for k, v in before.items() if k != LAKE})
        self.assertEqual(self.puts(), [kept, LAKE])

    def test_a_restore_can_be_undone_from_the_copy_it_kept(self):
        self.run_it("--backup", OLD, "--execute", self.code())
        (kept,) = self.before_restore()
        stamp = lake_copies.parse(kept).stamp
        with mock.patch.object(restore_shard, "datetime") as clock:
            clock.now.return_value.strftime.return_value = "20270101T000000Z"
            self.assertEqual(self.run_it("--backup", stamp, "--execute", self.code(stamp))[0], 0)
        self.assertEqual(json.loads(gzip.decompress(self.tree()[LAKE])), rows("a", "b", title="new") + rows("c"))

    def test_on_a_copy_the_lake_and_the_archive_stay_as_they_were(self):
        before = self.tree()
        code, out = self.run_it("--backup", OLD, "--copy")
        self.assertEqual(code, 0, out)
        after = self.tree()
        self.assertEqual({k: after[k] for k in before}, before)
        self.assertTrue(self.puts() and all(k.startswith("restore-copy/") for k in self.puts()))
        restored = next(v for k, v in after.items() if k.startswith("restore-copy/") and k.endswith(LAKE))
        self.assertEqual(json.loads(gzip.decompress(restored)), rows("a", "b", "d"))

    def test_refuses_a_wrong_or_outdated_code(self):
        code = self.code()
        self.refused("--backup", OLD, "--execute", "yes", says="code does not match")
        self.refused("--backup", OLD, "--execute", "", says="code does not match")
        self.put(LAKE, packed(rows("a")))
        self.refused("--backup", OLD, "--execute", code, says="code does not match")

    def test_refuses_an_unusable_copy(self):
        for data, says in ((packed(rows("a"))[:-9], "cannot be used"), (packed([]), "is empty"),
                           (packed({"a": 1}), "cannot be used"), (packed(rows("a", category="grant")), "another shard")):
            self.put("archive/shards/community-%s.json.gz" % LATER, data)
            self.refused("--backup", LATER, says=says)
        self.refused("--backup", "20200101T000000Z", says="no copy of community")

    def test_a_damaged_current_file_can_be_replaced_and_is_kept_as_it_was(self):
        damaged = packed(rows("a"))[:-9]
        self.put(LAKE, damaged)
        self.assertIn("the file now is damaged", self.run_it("--backup", OLD)[1])
        self.assertEqual(self.run_it("--backup", OLD, "--execute", self.code())[0], 0)
        self.assertEqual(self.tree()[self.before_restore()[0]], damaged)

    def test_a_refused_read_stops_it(self):
        os.environ["FAKE_DENY"] = "1"
        self.refused("--backup", OLD, says="REFUSED, the lake was not changed")

    def test_no_kept_copy_no_write(self):
        code = self.code()
        os.environ["FAKE_DENY_PUT"] = "1"
        self.refused("--backup", OLD, "--execute", code, says="REFUSED, the lake was not changed")

    def test_a_failed_write_says_how_to_go_back(self):
        code = self.code()
        os.environ["FAKE_DENY_KEY"] = LAKE
        rc, out = self.run_it("--backup", OLD, "--execute", code)
        self.assertEqual(rc, 1)
        self.assertIn("STOPPED PART WAY", out)
        self.assertIn(lake_copies.parse(self.before_restore()[0]).stamp, out.split("--backup")[1])

    def test_a_live_run_that_writes_meanwhile_is_never_overwritten(self):
        code, copy = self.code(), restore_shard.lake_store.copy

        def copy_then_live_run(*keys):
            copy(*keys)
            self.put(LAKE, packed(rows("live")))
        with mock.patch.object(restore_shard.lake_store, "copy", copy_then_live_run):
            rc, out = self.run_it("--backup", OLD, "--execute", code)
        self.assertEqual(rc, 1)
        self.assertIn("changed while this ran", out)
        self.assertEqual(json.loads(gzip.decompress(self.tree()[LAKE])), rows("live"))

    def test_a_job_shard_restores_both_files_of_the_same_time(self):
        self.put("lake/shards/jobs-lever.json", packed(jobs(1)))
        self.put("lake/shards/jobs-lever.hidden.json", packed(jobs(2)))
        self.put("archive/shards/jobs-lever-%s.json.gz" % OLD, packed(jobs(1, 3)))
        self.refused("--backup", OLD, says="has no jobs-lever.hidden file", shard="jobs-lever")
        self.put("archive/shards/jobs-lever.hidden-%s.json.gz" % OLD, packed([]))
        code = self.code(shard="jobs-lever")
        self.assertEqual(self.run_it("--backup", OLD, "--execute", code, shard="jobs-lever")[0], 0)
        tree = self.tree()
        self.assertEqual(json.loads(gzip.decompress(tree["lake/shards/jobs-lever.json"])), jobs(1, 3))
        self.assertEqual(json.loads(gzip.decompress(tree["lake/shards/jobs-lever.hidden.json"])), [])
        self.assertEqual(len(self.before_restore("jobs-lever") + self.before_restore("jobs-lever.hidden")), 2)


class Workflow(unittest.TestCase):
    def test_every_shard_is_offered(self):
        with open(os.path.join(os.path.dirname(__file__), "..", "..", ".github", "workflows", "restore-shard.yml")) as fh:
            options = re.search(r"options: \[(hackathons[^\]]*)\]", fh.read())[1].split(", ")
        self.assertEqual(sorted(options), sorted(shards.ALL_SHARDS))


if __name__ == "__main__":
    unittest.main()
