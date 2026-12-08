"""pipeline.audit_reread: audit-wrong served rows are re-read first, within a cap, on a clean signal."""
import contextlib
import io
import json
import os
import sys
import tempfile
import unittest
from datetime import date, datetime, timezone
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from categories import programme_core as core  # noqa: E402
from pipeline import audit_reread as ar  # noqa: E402
from tests.test_deadline_audit import row  # noqa: E402

TODAY = date(2026, 12, 7)
GOOD = ("2027-01-29", "Application Deadline: January 29, 2027.")
EVENT = ("2027-03-20", "Applications due Jan 14 - Work: Jan 23 - Mar 20.")  # event_date_as_deadline
OPENING = ("2027-01-25", "Terms and Deadlines: Spring 2027: Starts January 25th, 2027.")  # opening_date_as_deadline


def prow(pid, case, **extra):
    deadline, quote = case
    return row(deadline, quote, name=pid, programme_id=pid, official_url="https://{}.org/".format(pid), **extra)


def seed(pid):
    return {"programme_id": pid, "official_url": "https://{}.org/".format(pid)}


def resolve(s):
    return s["programme_id"]


class Plan(unittest.TestCase):
    def test_only_served_wrong_rows(self):
        rows = [prow("a", GOOD), prow("b", EVENT), prow("c", OPENING)]
        self.assertEqual(ar.plan(rows, TODAY)["due"], {"b": "event_date_as_deadline", "c": "opening_date_as_deadline"})

    def test_hand_verified_excluded_but_reported(self):
        p = ar.plan([prow("a", EVENT, manually_verified=True), prow("b", EVENT)], TODAY)
        self.assertEqual(p["due"], {"b": "event_date_as_deadline"})
        self.assertEqual(p["hand_verified"], {"a": "event_date_as_deadline"})

    def test_row_without_deadline_not_planned(self):
        self.assertEqual(ar.plan([prow("a", (None, "x"))], TODAY), {"due": {}, "hand_verified": {}})


class Queue(unittest.TestCase):
    def setUp(self):
        self.seeds = [seed(p) for p in "abcde"]
        self.plan = {"due": {"d": "event_date_as_deadline", "c": "year_rolled", "x": "ambiguous"}, "hand_verified": {}}

    def test_audit_due_first_sorted_then_cadence_in_order(self):
        cadence = [self.seeds[0], self.seeds[1], self.seeds[2]]  # a, b, c
        ordered, reads, no_seed = ar.queue(cadence, self.seeds, resolve, self.plan, 10)
        self.assertEqual([s["programme_id"] for s in ordered], ["d", "c", "a", "b"])  # event < year_rolled; c not duplicated
        self.assertEqual(reads, {"https://d.org/": ("d", "event_date_as_deadline"),
                                 "https://c.org/": ("c", "year_rolled")})
        self.assertEqual(no_seed, 1)  # "x" has no seed

    def test_cap_limits_extras_not_cadence_due(self):
        cadence = [self.seeds[2]]  # c already due
        ordered, reads, _ = ar.queue(cadence, self.seeds, resolve, self.plan, 0)
        self.assertEqual([s["programme_id"] for s in ordered], ["c"])  # d stays on cadence; c still read
        self.assertEqual(list(reads), ["https://c.org/"])
        ordered, reads, _ = ar.queue([], self.seeds, resolve, self.plan, 1)
        self.assertEqual([s["programme_id"] for s in ordered], ["d"])
        self.assertEqual(len(ordered), 1)

    def test_empty_plan_changes_nothing(self):
        cadence = [self.seeds[1], self.seeds[0]]
        ordered, reads, no_seed = ar.queue(cadence, self.seeds, resolve, {"due": {}, "hand_verified": {}}, 5)
        self.assertEqual(ordered, cadence)
        self.assertEqual((reads, no_seed), ({}, 0))

    def test_limit_env(self):
        old = os.environ.get(ar.LIMIT_ENV)
        try:
            os.environ[ar.LIMIT_ENV] = "3"
            self.assertEqual(ar.limit_from_env(), 3)
            os.environ[ar.LIMIT_ENV] = "junk"
            self.assertEqual(ar.limit_from_env(), ar.DEFAULT_LIMIT)
        finally:
            os.environ.pop(ar.LIMIT_ENV, None)
            if old is not None:
                os.environ[ar.LIMIT_ENV] = old


class Settle(unittest.TestCase):
    def test_counts_and_failed_read_changes_nothing(self):
        plan = {"due": {"a": "event_date_as_deadline", "b": "event_date_as_deadline", "c": "year_rolled"},
                "hand_verified": {"h": "ambiguous", "i": "ambiguous"}}
        reads = {"https://a.org/": ("a", "event_date_as_deadline"), "https://b.org/": ("b", "event_date_as_deadline"),
                 "https://c.org/": ("c", "year_rolled")}
        after = [prow("a", GOOD), prow("b", EVENT), prow("c", EVENT)]  # a fixed, b still wrong, c not read
        counts = ar.settle(plan, reads, {"https://a.org/", "https://b.org/"}, after, TODAY)
        self.assertEqual(counts, {"due": 3, "read": 2, "fixed": 1, "still_wrong": 1, "hand_verified": 2})
        self.assertEqual(ar.log_line("grants", counts, 4),
                         "audit_reread grants: due=3 read=2 fixed=1 still_wrong=1 hand_verified=2 no_seed=4")

    def test_row_no_longer_served_counts_as_fixed(self):
        reads = {"https://a.org/": ("a", "year_rolled")}
        counts = ar.settle({"due": {"a": "year_rolled"}, "hand_verified": {}}, reads, {"https://a.org/"}, [], TODAY)
        self.assertEqual((counts["read"], counts["fixed"], counts["still_wrong"]), (1, 1, 0))

    def test_no_reads_all_failed(self):
        reads = {"https://a.org/": ("a", "year_rolled")}
        counts = ar.settle({"due": {"a": "year_rolled"}, "hand_verified": {}}, reads, set(), [prow("a", EVENT)], TODAY)
        self.assertEqual((counts["due"], counts["read"], counts["fixed"], counts["still_wrong"]), (1, 0, 0, 0))


class DueSeedsIntegration(unittest.TestCase):
    """programme_core._due_seeds: audit-wrong served rows jump a recheck cadence they would otherwise wait on."""

    def test_wrong_row_first_hand_verified_left_on_cadence(self):
        now = datetime(2026, 12, 7, 12, 0, tzinfo=timezone.utc)
        recent = "2026-12-06T12:00:00+00:00"  # read yesterday, deadline far: weekly cadence, not due
        rows = [prow("good", GOOD, last_checked_at=recent), prow("bad", EVENT, last_checked_at=recent),
                prow("hv", EVENT, last_checked_at=recent, manually_verified=True)]
        seeds = [dict(seed(p), source_id=p, programme_name=p, organizer="o") for p in ("good", "bad", "hv")]
        cfg = core.ProgrammeConfig("fellowship", "fellowship", seeds, "", "")
        with tempfile.TemporaryDirectory() as d, contextlib.redirect_stdout(io.StringIO()):
            lake = os.path.join(d, "l.json")
            with open(lake, "w") as f:
                json.dump(rows, f)
            due, reads, plan = core._due_seeds(cfg, lake, now)
        self.assertEqual([s["programme_id"] for s in due], ["bad"])
        self.assertEqual(reads, {"https://bad.org/": ("bad", "event_date_as_deadline")})
        self.assertEqual(sorted(plan["hand_verified"]), ["hv"])


class CollectLogLine(unittest.TestCase):
    def _collect(self, fetch):
        recent = datetime.now(timezone.utc).isoformat()
        rows = [prow("bad", EVENT, last_checked_at=recent, programme_status="open")]
        seeds = [dict(seed("bad"), source_id="bad", programme_name="bad", organizer="o")]
        cfg = core.ProgrammeConfig("fellowship", "fellowship", seeds, "", "")
        out = io.StringIO()
        with tempfile.TemporaryDirectory() as d, contextlib.redirect_stdout(out), \
                mock.patch.object(core, "load_verifications", return_value=[]), \
                mock.patch.object(core, "recheck_official_urls", return_value=core.NO_RECHECK), \
                mock.patch("categories.programme_core.robots.allowed", return_value=(True, "ok")):
            lake = os.path.join(d, "l.json")
            with open(lake, "w") as f:
                json.dump(rows, f)
            core.collect(cfg, fetch=fetch, lake_path=lake, observations_path=os.path.join(d, "o.json"))
            with open(lake) as f:
                after = json.load(f)
        line = [x for x in out.getvalue().splitlines() if x.startswith("audit_reread")]
        return line, after

    def test_failed_read_is_due_not_read_and_row_unchanged(self):
        def fetch(url):
            raise RuntimeError("HTTP 503")
        line, after = self._collect(fetch)
        self.assertEqual(line, ["audit_reread fellowship: due=1 read=0 fixed=0 still_wrong=0 hand_verified=0 no_seed=0"])
        self.assertEqual(after[0]["deadline"], EVENT[0])


if __name__ == "__main__":
    unittest.main()
