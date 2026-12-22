"""core.front_replace: an employer's own careers site stands in for its blocked board. A stale
row of a blocked board is closed as not_on_employer_site only when the careers site's complete
read of the row's country no longer lists its requisition; every other case keeps it served."""
import json
import os
import sys
import tempfile
import unittest
from datetime import datetime, timezone
from types import SimpleNamespace

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from core import dedupe, front_replace as fr, lifecycle, retire  # noqa: E402
from pipeline import shard_run  # noqa: E402

WD = "acme.wd5.myworkdayjobs.com|acme|Acme_Careers"
BOARD = ("workday", WD)
FRONT = "phenom:careers.acme.com|us/en"
READ_AT = "2026-12-19T06:00:00+00:00"
NOW = "2026-12-19T07:00:00+00:00"


def wd_row(req, location="Austin, TX, United States", last_seen="2026-12-01T00:00:00+00:00"):
    r = {"platform": "workday", "token": WD, "job_id": req, "title": "Software Engineer I",
         "location": location, "url": "https://acme.wd5.myworkdayjobs.com/x/job/{}".format(req),
         "last_seen": last_seen, "company_domain": "acme.com"}
    lifecycle.initial(r, lifecycle.OPEN, "2026-12-01T00:00:00+00:00")
    lifecycle.transition(r, lifecycle.CONFIRMATION_EXPIRED, "2026-12-09T00:00:00+00:00",
                         reason=lifecycle.NOT_CONFIRMED_RECENTLY)
    return r


def posting(req, scopes=("US",)):
    return SimpleNamespace(meta={"requisition": req, "read_scopes": list(scopes)})


def front_read(listed=("R1", "R2", "R3"), scopes=("US",), read_at=READ_AT):
    rec = fr.record(FRONT, ["workday:" + WD.replace("Acme_Careers", "ACME_CAREERS")], read_at,
                    frozenset(scopes), [posting(x) for x in listed])
    return fr.by_board([rec])


class RecordTest(unittest.TestCase):
    def test_record_lists_requisitions_of_the_complete_scopes_only(self):
        rec = fr.record(FRONT, ["workday:" + WD], READ_AT, frozenset({"US"}),
                        [posting("R1"), posting("R9", ("IN",)), posting("R5", ("US", "IN"))])
        self.assertEqual(rec["requisitions"], ["r1", "r5"])
        self.assertEqual(rec["fronts"], ["workday:" + WD.lower()])

    def test_a_read_that_covered_nothing_only_says_what_it_listed(self):
        self.assertIsNone(fr.record(FRONT, ["workday:" + WD], READ_AT, frozenset(), []))
        rec = fr.record(FRONT, ["workday:" + WD], READ_AT, frozenset(), [posting("R1")])
        self.assertEqual((rec["scopes"], rec["requisitions"]), ([], ["r1"]))


class AbsentTest(unittest.TestCase):
    def judge(self, rows, reads=None, blocked=(BOARD,)):
        return fr.absent(rows, front_read() if reads is None else reads, set(blocked),
                         dedupe.requisition_of)

    def rows(self, extra):
        return [wd_row("R1"), wd_row("R2"), wd_row("R3")] + extra

    def test_absent_requisition_of_a_blocked_board_in_a_complete_country_is_gone(self):
        gone = wd_row("R7")
        self.assertIn(id(gone), self.judge(self.rows([gone])))

    def test_listed_requisitions_are_not_gone(self):
        rows = self.rows([])
        self.assertEqual(self.judge(rows), {})

    def test_readable_board_is_never_judged(self):
        self.assertEqual(self.judge(self.rows([wd_row("R7")]), blocked=()), {})

    def test_country_not_read_completely_is_not_judged(self):
        india = wd_row("R7", location="Bengaluru, Karnataka, India")
        self.assertEqual(self.judge(self.rows([india])), {})

    def test_row_confirmed_after_the_read_is_not_judged(self):
        late = wd_row("R7", last_seen="2026-12-19T06:30:00+00:00")
        self.assertEqual(self.judge(self.rows([late])), {})

    def test_row_without_a_requisition_is_not_judged(self):
        r = wd_row("R7")
        r["url"] = "https://acme.wd5.myworkdayjobs.com/x/job/no-id"
        self.assertEqual(self.judge(self.rows([r])), {})

    def test_too_few_shared_requisitions_judge_nothing(self):
        gone = wd_row("R7")
        reads = front_read(listed=("R1", "R2", "X9"))  # only 2 of the board's requisitions
        self.assertEqual(self.judge(self.rows([gone]), reads=reads), {})


class RetireTest(unittest.TestCase):
    def test_retire_closes_with_a_named_reason_and_a_read_reopens(self):
        rows = [wd_row("R1"), wd_row("R2"), wd_row("R3"), wd_row("R7")]
        stats = retire.apply(rows, set(), {}, {BOARD}, {BOARD}, NOW,
                             failures={BOARD: "cluster_exhausted_challenge"},
                             front_reads=front_read(), blocked={BOARD},
                             requisition_of=dedupe.requisition_of)
        gone = rows[3]
        self.assertEqual(stats[fr.NOT_ON_EMPLOYER_SITE], 1)
        self.assertTrue(lifecycle.is_closed(gone))
        self.assertEqual(lifecycle.reason(gone), fr.NOT_ON_EMPLOYER_SITE)
        self.assertEqual(gone["closed_by_front"], FRONT)
        for r in rows[:3]:  # on the careers site: confirmed by its read
            self.assertTrue(lifecycle.is_live_state(r))
            self.assertEqual((r["last_seen"], r["confirmed_by_front"]), (READ_AT, FRONT))
            self.assertNotIn("read_blocked", r)
        self.assertEqual(stats["confirmed_by_front"], 3)
        lifecycle.transition(gone, lifecycle.SEEN_OPEN, NOW)  # the board lists it again
        self.assertTrue(lifecycle.is_live_state(gone))

    def test_without_front_reads_retire_is_unchanged(self):
        rows = [wd_row("R7")]
        stats = retire.apply(rows, set(), {}, {BOARD}, {BOARD}, NOW,
                             failures={BOARD: "cluster_exhausted_challenge"})
        self.assertEqual(stats[fr.NOT_ON_EMPLOYER_SITE], 0)
        self.assertTrue(lifecycle.is_recheck_due(rows[0]))


class ConfirmTest(unittest.TestCase):
    def apply(self, rows, reads, blocked=(BOARD,)):
        return retire.apply(rows, set(), {}, {BOARD}, {BOARD}, NOW, front_reads=reads,
                            blocked=set(blocked), requisition_of=dedupe.requisition_of)

    def rows(self):
        return [wd_row("R1"), wd_row("R2"), wd_row("R3"), wd_row("R7")]

    def test_a_partial_read_confirms_what_it_lists_and_closes_nothing(self):
        rows = self.rows()
        stats = self.apply(rows, front_read(scopes=()))
        self.assertEqual((stats["confirmed_by_front"], stats[fr.NOT_ON_EMPLOYER_SITE]), (3, 0))
        self.assertTrue(lifecycle.is_recheck_due(rows[3]))

    def test_a_readable_board_is_not_confirmed_by_its_front(self):
        rows = self.rows()
        self.assertEqual(self.apply(rows, front_read(), blocked=())["confirmed_by_front"], 0)

    def test_an_older_read_confirms_nothing(self):
        rows = self.rows()
        reads = front_read(read_at="2026-11-30T00:00:00+00:00")
        self.assertEqual(self.apply(rows, reads)["confirmed_by_front"], 0)

    def test_a_row_closed_as_not_on_the_site_reopens_when_listed_again(self):
        rows = self.rows()
        self.apply(rows, front_read())
        self.assertTrue(lifecycle.is_closed(rows[3]))
        later = "2026-12-20T06:00:00+00:00"
        self.apply(rows, front_read(listed=("R1", "R2", "R3", "R7"), read_at=later))
        self.assertTrue(lifecycle.is_live_state(rows[3]))
        self.assertNotIn("closed_by_front", rows[3])

    def test_the_confirmed_board_row_keeps_serving_and_the_site_copy_is_its_duplicate(self):
        rows = self.rows()[:3]
        for r in rows:
            r["title"] = "Engineer {}".format(r["job_id"])  # three jobs, not one repeated
        self.apply(rows, front_read())
        mine = rows[0]
        copy = {"platform": "careersite", "token": "careers.acme.com", "job_id": "R1",
                "requisition": "R1", "company_domain": "acme.com", "title": "Software Engineer I",
                "location": "Austin, TX", "url": "https://careers.acme.com/job/a/1",
                "last_seen": NOW, "is_duplicate": False}
        lifecycle.initial(copy, lifecycle.OPEN, NOW)
        peer = dedupe.twin_index([copy])["rows"]
        dedupe.mark_duplicates(rows, peers=peer)
        self.assertFalse(mine["is_duplicate"])
        dedupe.mark_duplicates([copy], peers=dedupe.twin_index(rows)["rows"])
        self.assertTrue(copy["is_duplicate"])


class TransportTest(unittest.TestCase):
    def test_fresh_keeps_the_newest_read_per_front_and_drops_old_ones(self):
        now = datetime(2026, 12, 19, 12, tzinfo=timezone.utc)
        recs = [{"front": "a", "read_at": "2026-12-18T00:00:00+00:00", "fronts": []},
                {"front": "a", "read_at": "2026-12-19T00:00:00+00:00", "fronts": []},
                {"front": "b", "read_at": "2026-12-10T00:00:00+00:00", "fronts": []}]
        out = fr.fresh(recs, now)
        self.assertEqual([(r["front"], r["read_at"][:10]) for r in out], [("a", "2026-12-19")])

    def test_twin_index_carries_front_reads_and_other_shards_load_them(self):
        with tempfile.TemporaryDirectory() as td:
            twins = os.path.join(td, "twins")
            pending = os.path.join(td, "front_reads.json")
            now = datetime.now(timezone.utc).isoformat(timespec="seconds")
            rec = fr.record(FRONT, ["workday:" + WD], now, frozenset({"US"}), [posting("R1")])
            fr.save_pending(pending, [rec])
            shard_run.write_twin_index("jobs-other", [], now, twins_dir=twins,
                                       front_reads_path=pending)
            fr.save_pending(pending, [])  # next run did not read the front: the read is kept
            shard_run.write_twin_index("jobs-other", [], now, twins_dir=twins,
                                       front_reads_path=pending)
            with open(os.path.join(twins, "jobs-other.json")) as fh:
                self.assertEqual(len(json.load(fh)["front_reads"]), 1)
            self.assertEqual(len(fr.load(twins, "jobs-workday")), 1)
            self.assertEqual(fr.load(twins, "jobs-other"), [])


if __name__ == "__main__":
    unittest.main()
