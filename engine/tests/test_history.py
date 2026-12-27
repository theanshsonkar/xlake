import contextlib
import copy
import glob
import gzip
import io
import json
import os
import tempfile
import unittest
from datetime import datetime, timezone
from unittest import mock

from adapters.boards import BoardResult, Posting
from core import history
from pipeline import history as history_files
from pipeline import sweep
from pipeline.publish_supabase import stable_id

NOW = datetime(2026, 12, 25, 1, 0, 0, tzinfo=timezone.utc)
ENTRY = {"platform": "greenhouse", "token": "acme", "company": "Acme", "company_domain": "acme.com"}


def posting(job_id, title, location="Bengaluru, India", token="acme", **meta):
    return Posting("greenhouse", token, job_id, title, location,
                   "https://boards.greenhouse.io/{}/jobs/{}".format(token, job_id), meta=meta)


def read(postings, **kw):
    return BoardResult("greenhouse", "acme", postings=postings, **kw)


class SweepDays(unittest.TestCase):
    """The real sweep and merge over made-up board reads in a temporary lake."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        d = self.tmp.name
        self.jobs = os.path.join(d, "jobs.json")
        registry = os.path.join(d, "registry.json")
        with open(registry, "w") as fh:
            json.dump([ENTRY], fh)
        patches = [mock.patch.object(sweep, "DATA", d), mock.patch.object(sweep, "OUT_JOBS", self.jobs),
                   mock.patch.object(sweep, "OUT_HIDDEN", os.path.join(d, "hidden.json")),
                   mock.patch.object(sweep, "OUT_RUNS", os.path.join(d, "runs.jsonl")),
                   mock.patch.object(sweep, "REGISTRY", registry),
                   mock.patch.object(sweep.board_access, "load", return_value={}),
                   mock.patch.object(sweep.tiering, "save_tier_state"),
                   mock.patch.dict(os.environ, {"XLAKE_SWEEP_ALL": "1"})]
        for p in patches:
            p.start()
            self.addCleanup(p.stop)

    def day(self, result, entries=None, **kw):
        with mock.patch.object(sweep, "list_board", return_value=result), \
                contextlib.redirect_stdout(io.StringIO()):
            sweep.sweep([ENTRY] if entries is None else entries, workers=1, **kw)
        files = sorted(glob.glob(os.path.join(self.tmp.name, "lake", "history", "boards", "*", "*.gz")))
        with gzip.open(files[-1], "rt") as fh:
            records = [json.loads(line) for line in fh]
        for f in files:
            os.remove(f)
        return records[0]

    def rows(self):
        with open(self.jobs) as fh:
            return json.load(fh)

    def test_counts_every_listed_posting_before_the_filter(self):
        rec = self.day(read([posting("1", "Software Engineer Intern"),
                             posting("2", "Senior Staff Software Engineer"),
                             posting("3", "Director of Sales", "Berlin, Germany")]))
        self.assertEqual(("complete", 3, "Acme"), (rec["state"], rec["listed"], rec["company"]))
        self.assertLess(len(self.rows()), 3)
        self.assertEqual(3, sum(r[-1] for r in rec["roles"]))
        self.assertIn("IN", {r[3] for r in rec["roles"]})
        self.assertNotIn("description", json.dumps(rec))

    def test_partial_and_failed_reads_are_never_zero_jobs(self):
        rec = self.day(read([posting("1", "Software Engineer")], error="HTTP 500 on page 2"))
        self.assertEqual(("partial", 1), (rec["state"], rec["listed"]))
        rec = self.day(read([], error="HTTP 500"))
        self.assertEqual("failed", rec["state"])
        self.assertNotIn("listed", rec)
        self.assertNotIn("roles", rec)
        rec = self.day(read([posting("1", "Software Engineer")], reported_total=40))
        self.assertEqual("partial", rec["state"])

    def test_a_clean_empty_board_is_empty(self):
        rec = self.day(read([]))
        self.assertEqual(("empty", 0), (rec["state"], rec["listed"]))

    def test_board_not_due_or_rotated_out_has_no_count(self):
        rec = self.day(read([]), entries=[], rotated_out=[ENTRY])
        self.assertEqual("not_due", rec["state"])
        self.assertNotIn("listed", rec)

    def test_a_posting_that_moves_city_is_one_change_and_counts_follow(self):
        one = self.day(read([posting("1", "Software Engineer")]))
        before = self.rows()
        two = self.day(read([posting("1", "Software Engineer", "Pune, India")]))
        out = history.changes(before, self.rows(), "2026-12-26", "t", stable_id)
        self.assertEqual([("place", "Bengaluru, India", "Pune, India")],
                         [(c["field"], c["old"]["location"], c["new"]["location"]) for c in out])
        self.assertEqual(["Bengaluru", "Pune"], [one["roles"][0][4], two["roles"][0][4]])

    def test_a_renamed_company_keeps_one_series_and_is_no_posting_edit(self):
        one = self.day(read([posting("1", "Software Engineer")]))
        before = self.rows()
        renamed = dict(ENTRY, company="Acme Labs")
        two = self.day(read([posting("1", "Software Engineer")]), entries=[renamed])
        self.assertEqual(one["board"], two["board"])
        self.assertEqual(("Acme", "Acme Labs"), (one["company"], two["company"]))
        self.assertEqual([], history.changes(before, self.rows(), "d", "t", stable_id))

    def test_a_history_fault_never_stops_the_sweep(self):
        with mock.patch.object(history_files, "write", side_effect=OSError("disk full")), \
                mock.patch.object(sweep, "list_board", return_value=read([posting("1", "Software Engineer")])), \
                contextlib.redirect_stdout(io.StringIO()) as out:
            report = sweep.sweep([ENTRY], workers=1)
        self.assertEqual(1, report["kept_total"])
        self.assertIn("::warning::history boards all not written", out.getvalue())
        with mock.patch.object(history.roles, "family_of", side_effect=ValueError):
            rec = self.day(read([posting("1", "Software Engineer")]))
        self.assertEqual("complete", rec["state"])


class SameDayTwice(unittest.TestCase):
    def test_second_run_writes_a_new_file_and_never_hides_the_better_read(self):
        with tempfile.TemporaryDirectory() as root, contextlib.redirect_stdout(io.StringIO()):
            for hour, state in ((1, "complete"), (2, "not_due")):
                tally = history.Tally()
                tally.board(ENTRY, state=state)
                history_files.save_boards(tally, "jobs-greenhouse", NOW.replace(hour=hour), root)
            records = []
            files = glob.glob(os.path.join(root, "boards", "day=2026-12-25", "*.gz"))
            for f in files:
                with gzip.open(f, "rt") as fh:
                    records += [json.loads(line) for line in fh]
        self.assertEqual(2, len(files))
        self.assertEqual(["complete"], [r["state"] for r in history.collapse_day(records).values()])

    def test_later_read_wins_among_equals(self):
        a = {"day": "d", "board": "b", "state": "complete", "at": "1", "listed": 2}
        b = dict(a, state="empty", at="2", listed=0)
        self.assertIs(b, history.collapse_day([a, b])[("d", "b")])

    def test_unchanged_rows_give_no_change(self):
        row = {"platform": "greenhouse", "token": "a", "job_id": "1", "title": "x", "location": "Pune"}
        self.assertEqual([], history.changes([row], [dict(row)], "d", "t", stable_id))


class ReadStates(unittest.TestCase):
    def test_not_read(self):
        self.assertEqual("deferred", history.read_state("budget spent"))
        self.assertEqual("failed", history.read_state("HTTP 429"))

    def test_scoped_read(self):
        result = read([posting("1", "x")], scopes={"US": "complete", "IN": "failed"})
        self.assertEqual("partial", history.read_state(None, result, result.coverage()))
        result = read([posting("1", "x")], scopes={"US": "complete", "IN": "complete"})
        self.assertEqual("complete", history.read_state(None, result, result.coverage()))


def job(**kw):
    return dict({"platform": "greenhouse", "token": "acme", "job_id": "1", "url": "https://x/1",
                 "title": "Engineer", "location": "Pune", "lifecycle": "open"}, **kw)


def programme(**kw):
    return dict({"record_type": "programme", "programme_id": "p", "lifecycle": "open",
                 "deadline": "2027-01-10", "last_checked_at": "2026-12-24",
                 "official_evidence": {"deadline": {"quote": "Apply by 10 January 2027"}}}, **kw)


def diff(old, new):
    return history.changes([old], [new], "d", "t", stable_id)


class JobChanges(unittest.TestCase):
    def test_each_field(self):
        old = job(level="entry", salary_min=10, salary_currency="USD")
        new = job(title="Senior Engineer", level="senior", salary_min=20, salary_currency="USD")
        self.assertEqual({"title": "Engineer", "level": "entry",
                          "pay": {"salary_min": 10, "salary_currency": "USD"}},
                         {c["field"]: c["old"] for c in diff(old, new)})

    def test_first_fill_is_not_an_edit(self):
        self.assertEqual([], diff(job(), job(level="entry", salary_min=10, workplace="remote")))

    def test_pay_text_rewording_with_the_same_numbers_is_not_an_edit(self):
        self.assertEqual([], diff(job(salary_min=10, salary_text="$10"), job(salary_min=10, salary_text="USD 10")))

    def test_first_read_of_the_posting_page_is_not_an_edit(self):
        self.assertEqual([], diff(job(title="slug title"), job(title="Page Title", page_read=True)))

    def test_closed_posting_is_left_out(self):
        self.assertEqual([], diff(job(lifecycle="closed"), job(title="Other")))


class ProgrammeChanges(unittest.TestCase):
    def test_deadline_with_both_quotes(self):
        new = programme(deadline="2027-02-01", last_checked_at="2026-12-25",
                        official_evidence={"deadline": {"quote": "Apply by 1 February 2027"}})
        (c,) = diff(programme(), new)
        self.assertEqual(("deadline", "2027-01-10", "2027-02-01"), (c["field"], c["old"], c["new"]))
        self.assertEqual(("Apply by 10 January 2027", "Apply by 1 February 2027"), (c["old_quote"], c["new_quote"]))
        self.assertNotIn("reparse", c)

    def test_same_quote_is_marked_as_our_reparse(self):
        (c,) = diff(programme(), programme(deadline="2027-01-11"))
        self.assertTrue(c["reparse"])

    def test_opens_amount_eligibility_status(self):
        new = programme(opening_date="2026-12-01", funding="$5,000", eligibility="Open to students",
                        lifecycle="closed")
        self.assertEqual({"opens", "amount", "eligibility", "status"}, {c["field"] for c in diff(programme(), new)})

    def test_reopening_a_closed_programme_is_kept(self):
        self.assertEqual(["status"], [c["field"] for c in diff(programme(lifecycle="closed"), programme())])

    def test_value_vanishing_without_a_fresh_read_is_not_a_change(self):
        self.assertEqual([], diff(programme(), programme(deadline=None)))
        self.assertEqual([], diff(programme(), programme(deadline=None, lifecycle="recheck_due",
                                                         last_checked_at="2026-12-25")))
        self.assertEqual(["deadline"], [c["field"] for c in
                         diff(programme(), programme(deadline=None, last_checked_at="2026-12-25"))])

    def test_contacts_are_removed(self):
        new = programme(eligibility="Write to jane@uni.edu or +91 98765 43210, award $1,000,000 by 2027-01-10")
        (c,) = diff(programme(), new)
        self.assertEqual("Write to [removed] or [removed], award $1,000,000 by 2027-01-10", c["new"])


class SaveChanges(unittest.TestCase):
    def test_a_run_without_changes_leaves_an_empty_file(self):
        with tempfile.TemporaryDirectory() as root:
            history_files.save_changes("community", lambda: [job()], [job()], NOW, root)
            (path,) = glob.glob(os.path.join(root, "changes", "day=*", "community-*.jsonl.gz"))
            with gzip.open(path, "rt") as fh:
                self.assertEqual(fh.read(), "")

    def test_writes_and_reports_and_never_raises(self):
        with tempfile.TemporaryDirectory() as root, contextlib.redirect_stdout(io.StringIO()) as out:
            history_files.save_changes("jobs-lever", lambda: [job()], [job(title="New")], NOW, root)
            self.assertEqual(1, len(glob.glob(os.path.join(root, "changes", "day=2026-12-25", "*.gz"))))
            history_files.save_changes("jobs-lever", lambda: None, [], NOW, root)

            def broken():
                raise ValueError("bad shard")
            history_files.save_changes("jobs-lever", broken, [], NOW, root)
        self.assertIn("title=1", out.getvalue())
        self.assertIn("::warning::", out.getvalue())
        self.assertNotIn("New", out.getvalue())


if __name__ == "__main__":
    unittest.main()
