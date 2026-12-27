"""core/history_check (rules) and pipeline/history_check (against a stand-in bucket)."""
import contextlib
import gzip
import io
import json
import os
import unittest
from datetime import date, datetime, timedelta, timezone

from core import history_check as check
from core import lake_copies
from core.shards import ALL_SHARDS, is_job_shard
from pipeline import history_check
from tests.fake_bucket import FakeBucket

DAY = date(2026, 12, 30)
RUN = datetime(2026, 12, 30, 5, 0, 0, tzinfo=timezone.utc)
JOB, CATEGORY = "jobs-lever", "community"


def boards(n=10, state="complete"):
    return [{"day": "2026-12-30", "board": str(i), "state": state} for i in range(n)]


def file(kind, shard, records=(), at=RUN):
    return check.File(kind, shard, at, None if records is None else list(records))


def copy(shard, at=RUN + timedelta(minutes=2)):
    return lake_copies.Copy(lake_copies.RUNS, shard, False, at.strftime(lake_copies.STAMP))


class Rules(unittest.TestCase):
    def one(self, shard, files, copies, day=DAY):
        return next(r for r in check.check_day(day, files, copies) if r.shard == shard)

    def test_saved_also_when_nothing_changed(self):
        self.assertEqual(self.one(CATEGORY, [file("changes", CATEGORY)], [copy(CATEGORY)]).state, check.SAVED)
        r = self.one(JOB, [file("boards", JOB, boards()), file("changes", JOB)], [copy(JOB)])
        self.assertEqual((r.state, r.boards, r.why), (check.SAVED, 10, []))

    def test_no_file_is_missing_with_or_without_a_run(self):
        self.assertEqual(self.one(CATEGORY, [], [copy(CATEGORY)]).state, check.MISSING)
        self.assertEqual(self.one(CATEGORY, [], []).state, check.MISSING)
        self.assertEqual(self.one(JOB, [file("changes", JOB)], [copy(JOB)]).state, check.MISSING)

    def test_a_lost_run_is_found_beside_a_saved_one(self):
        later = RUN + timedelta(hours=6)
        r = self.one(CATEGORY, [file("changes", CATEGORY)], [copy(CATEGORY), copy(CATEGORY, later)])
        self.assertEqual((r.state, r.why), (check.INCOMPLETE, ["the run saved at 11:00 UTC has no changes file"]))
        files = [file("changes", CATEGORY), file("changes", CATEGORY, at=later)]
        self.assertEqual(self.one(CATEGORY, files, [copy(CATEGORY), copy(CATEGORY, later)]).state, check.SAVED)

    def test_a_run_over_midnight_belongs_to_the_day_it_wrote_in(self):
        before = datetime(2026, 12, 29, 23, 59, 50, tzinfo=timezone.utc)
        files = [file("changes", CATEGORY, at=before), file("changes", CATEGORY)]
        copies = [copy(CATEGORY, before + timedelta(seconds=20)), copy(CATEGORY)]
        self.assertEqual(self.one(CATEGORY, files, copies).state, check.SAVED)

    def test_an_unreadable_file_or_a_day_without_a_board_read_is_incomplete(self):
        self.assertEqual(self.one(CATEGORY, [file("changes", CATEGORY, None)], [copy(CATEGORY)]).state, check.INCOMPLETE)
        r = self.one(JOB, [file("boards", JOB, boards(state="failed")), file("changes", JOB)], [copy(JOB)])
        self.assertEqual((r.state, r.why), (check.INCOMPLETE, ["no board was read"]))

    def test_a_sharp_drop_of_boards_is_incomplete(self):
        old = file("boards", JOB, boards(100), RUN - timedelta(days=1))
        for n, state in ((49, check.INCOMPLETE), (50, check.SAVED)):
            files = [old, file("boards", JOB, boards(n)), file("changes", JOB)]
            self.assertEqual(self.one(JOB, files, [copy(JOB)]).state, state)

    def test_before_empty_files_a_missing_changes_file_proves_nothing(self):
        day = date(2026, 12, 27)
        self.assertEqual(self.one(CATEGORY, [], [], day).state, check.UNPROVEN)
        self.assertEqual(self.one(JOB, [], [], day).state, check.MISSING)  # boards files were always written

    def test_yesterday_is_the_utc_day(self):
        india = timezone(timedelta(hours=5, minutes=30))
        self.assertEqual(check.last_full_day(datetime(2026, 12, 31, 3, 0, tzinfo=india)), date(2026, 12, 29))


class Run(FakeBucket):
    def fill(self, skip=()):
        for shard in ALL_SHARDS:
            for kind in check.kinds_of(shard):
                if (kind, shard) not in skip:
                    text = "".join(json.dumps(r) + "\n" for r in (boards() if kind == "boards" else []))
                    self.put("history/{}/day=2026-12-30/{}-050000.jsonl.gz".format(kind, shard), gzip.compress(text.encode()))
            self.put("archive/shards/{}-20261230T050200Z.json.gz".format(shard), b"x")
            if is_job_shard(shard):
                self.put("archive/shards/{}.hidden-20261230T050200Z.json.gz".format(shard), b"x")

    def check(self, day="2026-12-30"):
        out = io.StringIO()
        before = self.tree()
        with contextlib.redirect_stdout(out):
            code = history_check.main(["--day", day])
        self.assertEqual(self.tree(), before)  # read-only
        return code, out.getvalue()

    def test_a_whole_day_passes(self):
        self.fill()
        code, out = self.check()
        self.assertEqual(code, 0, out)
        self.assertIn("saved for 18 of 18 shards", out)

    def test_one_lost_file_fails_and_is_named(self):
        self.fill(skip={("boards", "jobs-keka")})
        code, out = self.check()
        self.assertEqual(code, 1)
        self.assertIn("::error::history of 2026-12-30 is NOT complete: jobs-keka missing (no boards file)", out)

    def test_a_cut_off_file_fails(self):
        self.fill()
        self.put("history/boards/day=2026-12-30/jobs-keka-050000.jsonl.gz", gzip.compress(b'{"day":"2026-12-30"}\n' * 50)[:-9])
        code, out = self.check()
        self.assertEqual(code, 1)
        self.assertIn("cannot be read", out)

    def test_a_day_with_nothing_fails(self):
        self.assertEqual(self.check("2027-01-05")[0], 1)

    def test_a_refused_read_is_not_a_missing_day(self):
        self.fill()
        os.environ["FAKE_DENY"] = "1"
        code, out = self.check()
        self.assertEqual(code, 2)
        self.assertIn("NOT CHECKED", out)


if __name__ == "__main__":
    unittest.main()
