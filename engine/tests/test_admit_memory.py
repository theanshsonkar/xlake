"""pipeline.admit_boards: platforms side by side, one crashing, the cap, and check memory."""
import contextlib
import datetime
import io
import os
import sys
import tempfile
import threading
import unittest
from types import SimpleNamespace
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from core import board_access, board_checks  # noqa: E402
from pipeline import admit_boards  # noqa: E402

TODAY = datetime.date(2026, 12, 26)
PLATFORMS = ("ashby", "greenhouse", "lever")


def result(token, count=1, error=None, status=None, title="Software Intern"):
    postings = [SimpleNamespace(location="", title=title, meta={}) for _ in range(count)]
    return SimpleNamespace(token=token, count=count, error=error, status=status, postings=postings)


# token -> the read it gets
READS = {
    "good": {}, "good2": {}, "good3": {},
    "empty": {"count": 0},
    "dead": {"count": 0, "error": "http_404"},
    "blocked": {"count": 0, "error": "http_403"},
    "failed": {"count": 0, "error": "TimeoutError: slow"},
    "limited": {"count": 0, "error": "rate_limited_429", "status": 429},
    "notech": {"title": "Sales Intern"},
    "brightwave-staffing": {},
}


def verify(platform, token):
    return result(token, **READS[token])


def run(caches, list_board_fn=verify, **kw):
    kw.setdefault("require_tech_posting", True)
    kw.setdefault("today", TODAY)
    return admit_boards.run_admission(caches, [], list_board_fn=list_board_fn, **kw)


def untimed(res):
    for r in res["report"].values():
        r.pop("seconds")
    return res


def admitted(res):
    return [(e["platform"], e["token"]) for e in res["admit_entries"]]


CACHES = {p: list(READS) for p in PLATFORMS}


class ParallelTest(unittest.TestCase):
    def test_parallel_equals_sequential(self):
        self.assertEqual(untimed(run(CACHES, memory={})),
                         untimed(run(CACHES, memory={}, workers=3)))

    def test_platforms_overlap_and_merge_in_order_whatever_finishes_first(self):
        lever_done = threading.Event()

        def slow_ashby(platform, token):
            if platform == "ashby":
                self.assertTrue(lever_done.wait(5))  # only possible side by side
            else:
                lever_done.set()
            return result(token)

        res = run({"lever": ["good"], "ashby": ["good"]}, slow_ashby, workers=2)
        self.assertEqual(admitted(res), [("ashby", "good"), ("lever", "good")])
        self.assertEqual(list(res["report"]), ["ashby", "lever"])

    def test_one_platform_crashing_keeps_the_others(self):
        def crash(platform, token):
            if platform == "greenhouse" and token == "good2":
                raise KeyError("boom")
            return verify(platform, token)

        caches = {p: ["good", "good2", "good3"] for p in PLATFORMS}
        for workers in (1, 3):
            with contextlib.redirect_stdout(io.StringIO()) as out, contextlib.redirect_stderr(io.StringIO()):
                res = run(caches, crash, workers=workers)
            self.assertIn("greenhouse", out.getvalue())
            self.assertIn("KeyError", res["report"]["greenhouse"]["crashed"])
            self.assertEqual(res["report"]["lever"]["crashed"], "")
            self.assertEqual(len(admitted(res)), 7)  # greenhouse keeps the one read before the crash
            path = os.path.join(tempfile.mkdtemp(), "s.md")
            admit_boards.write_step_summary(res, "WRITE", path)
            with open(path) as fh:
                self.assertIn("**Platform failed:** greenhouse", fh.read())


class CapTest(unittest.TestCase):
    def test_total_cap_is_the_same_side_by_side(self):
        caches = {p: ["good", "good2", "good3"] for p in PLATFORMS}
        one = run(caches, max_admit=4, memory={})
        many = run(caches, max_admit=4, memory={}, workers=3)
        self.assertEqual(admitted(one), admitted(many))
        self.assertEqual(one["admit_rows"], many["admit_rows"])
        self.assertEqual(len(admitted(many)), 4)
        self.assertEqual(sum(r["admit"] for r in many["report"].values()), 4)
        self.assertEqual(sum(r["over_cap"] for r in many["report"].values()), 5)

    def test_boards_cut_by_the_cap_are_not_remembered(self):
        caches = {p: ["good", "good2"] for p in PLATFORMS}
        for workers in (1, 3):
            res = run(caches, max_admit=1, memory={}, workers=workers)
            self.assertEqual(set(res["checks"].values()), {board_checks.ADMITTED})
            self.assertEqual(board_checks.apply({}, res["checks"], TODAY), {})


class MemoryTest(unittest.TestCase):
    def test_outcomes_remembered_and_failures_not(self):
        # keka: one host per board, so the rate-limited one defers nothing else.
        res = run({"keka": list(READS)}, memory={})
        memory = board_checks.apply({}, res["checks"], TODAY)
        self.assertEqual({k: v["state"] for k, v in memory.items()}, {
            "keka:empty": "empty", "keka:dead": "dead", "keka:blocked": "blocked",
            "keka:notech": "no_tech", "keka:brightwave-staffing": "flagged"})

    def test_remembered_boards_are_skipped_even_when_hinted(self):
        calls = []

        def spy(platform, token):
            calls.append(token)
            return verify(platform, token)

        memory = {"lever:dead": {"state": "dead", "checked_at": TODAY.isoformat()}}
        res = run({"lever": ["dead", "good"]}, spy, memory=memory, max_checks=1,
                  hints={("lever", "dead"): {"source": "x"}})
        self.assertEqual(calls, ["good"])  # a skipped board spends no check
        self.assertEqual(res["report"]["lever"]["remembered"], 1)
        self.assertEqual(res["report"]["lever"]["checked"], 1)


class MainTest(unittest.TestCase):
    def _main(self, flags):
        d = tempfile.mkdtemp()
        paths = {n: os.path.join(d, n.lower() + ".json")
                 for n in ("REGISTRY_PATH", "REVIEW_PATH", "REJECTED_PATH", "PENDING_PATH", "CHECKS_PATH")}
        admit_boards._write_json(paths["REGISTRY_PATH"], [])
        board_checks.save(paths["CHECKS_PATH"], {"lever:good": {"state": "empty", "checked_at": "2000-01-01"}})
        caches = {"lever": ["good", "dead"]}
        with mock.patch.multiple(admit_boards, list_board=verify, _load_caches=lambda: dict(caches),
                                 resolve_display_name=lambda p, t: (None, "unresolved"), **paths), \
                mock.patch.object(board_access, "load", return_value={}), \
                mock.patch.dict(os.environ, {"GITHUB_STEP_SUMMARY": ""}), \
                contextlib.redirect_stdout(io.StringIO()) as out:
            self.assertEqual(admit_boards.main(flags), 0)
        return paths, out.getvalue()

    def test_dry_run_prints_and_writes_nothing(self):
        paths, out = self._main(["--workers", "2"])
        self.assertIn("remembered=0", out)
        self.assertIn("checks=2", out)
        self.assertEqual(list(board_checks.load(paths["CHECKS_PATH"])), ["lever:good"])
        self.assertFalse(os.path.exists(paths["REVIEW_PATH"]))

    def test_write_saves_memory_and_drops_admitted(self):
        paths, _out = self._main(["--write"])
        memory = board_checks.load(paths["CHECKS_PATH"])
        self.assertEqual({k: v["state"] for k, v in memory.items()}, {"lever:dead": "dead"})


if __name__ == "__main__":
    unittest.main()
