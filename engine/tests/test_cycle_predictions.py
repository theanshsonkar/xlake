"""core.cycles.settle_predictions: a closed recurring programme served as a predicted
next cycle (lifecycle CYCLE_PREDICTED / PREDICTION_EXPIRED) only on official evidence,
labelled as a prediction in every projection."""
import copy
import os
import sys
import unittest
from datetime import date

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from core import cycles, lifecycle as L  # noqa: E402
from pipeline import export_d1, publish_supabase as ps, rowshape  # noqa: E402

TODAY = date(2026, 11, 12)
NOW = "2026-11-12T03:00:00+00:00"
URL = "https://www.example-scholarship.org/apply"


def closed_row(**kw):
    """Closed by its deadline (reconcile), seen closing twice before, a year apart."""
    r = {"record_type": "programme", "programme_id": "p1", "category": "scholarship",
         "programme_name": "Example Scholarship", "official_url": URL,
         "programme_status": "closed", "deadline": "2026-01-15",
         "cycles": [{"opens": None, "deadline": "2024-01-15", "first_seen": "2024-01-01"},
                    {"opens": None, "deadline": "2025-01-15", "first_seen": "2025-01-01"}],
         "official_evidence": {"deadline": {"quote": "Applications close 15 January 2026.", "url": URL}},
         "lifecycle": L.CLOSED, "lifecycle_at": "2026-01-15", "lifecycle_reason": "deadline_passed",
         "hidden_reason": "closed_deadline_passed"}
    r.update(kw)
    return r


def pattern_row(**kw):
    """Closed, no history, but the official page states the yearly opening."""
    r = closed_row(cycles=[], deadline=None, official_evidence={},
                   opens_pattern={"month": 2, "day": 1, "url": URL,
                                  "quote": "Applications open every year on 1 February."})
    r.update(kw)
    return r


def run(rows, today=TODAY, now=NOW):
    return cycles.finalize(rows, today, now)["next_cycle"]


class EvidenceRuleTest(unittest.TestCase):
    def test_cycle_history_predicts(self):
        r = closed_row()
        s = run([r])
        self.assertEqual((s["predicted"], s["upcoming"]), (1, 1))
        self.assertTrue(L.is_predicted(r))
        self.assertEqual(L.state(r), L.UPCOMING)
        p = r["cycle_prediction"]
        self.assertEqual(p["status"], "predicted")
        self.assertEqual(p["basis"], "cycle_history")
        self.assertEqual(p["expected_deadline"], "2027-01-15")
        self.assertIsNone(p["expected_opens"])
        self.assertEqual(p["cycles_seen"], 3)
        self.assertEqual(p["evidence"], {"quote": "Applications close 15 January 2026.", "url": URL})
        self.assertEqual(p["based_on"], "2026-01-15")
        self.assertEqual(p["expires_after"], "2027-01-15")  # opening ~2026-12-16 + 30d, capped at the deadline
        # The closed cycle's deadline is history now; expected_* are served from the prediction.
        self.assertIsNone(r["deadline"])
        self.assertEqual(r["last_deadline"], "2026-01-15")
        self.assertEqual((r["expected_opens"], r["expected_deadline"]), (None, "2027-01-15"))
        self.assertIsNone(r["hidden_reason"])

    def test_history_dated_opening_moves_by_a_year(self):
        r = closed_row(cycles=[
            {"opens": None, "deadline": "2024-01-15", "first_seen": "x"},
            {"opens": "2024-12-01", "deadline": "2025-01-15", "first_seen": "x",
             "opens_quote": "Applications open 1 December 2024.", "opens_url": URL}])
        r["deadline"] = None
        r["last_deadline"] = "2025-01-15"
        r["cycles"].append({"opens": "2025-12-01", "deadline": "2026-01-15", "first_seen": "x",
                            "opens_quote": "Applications open 1 December 2025.", "opens_url": URL})
        run([r])
        p = r["cycle_prediction"]
        self.assertEqual((p["expected_opens"], p["expected_opens_precision"]), ("2026-12-01", "month"))
        self.assertEqual(p["evidence"]["quote"], "Applications open 1 December 2025.")
        self.assertEqual(r["expected_opens"], "2026-12-01")

    def test_one_cycle_alone_is_not_enough(self):
        r = closed_row(cycles=[])
        self.assertEqual(run([r])["predicted"], 0)
        self.assertEqual(L.state(r), L.CLOSED)
        self.assertNotIn("cycle_prediction", r)

    def test_official_statement_predicts(self):
        r = pattern_row()
        run([r])
        p = r["cycle_prediction"]
        self.assertTrue(L.is_predicted(r))
        self.assertEqual(p["basis"], "official_statement")
        self.assertEqual(p["expected_opens"], "2027-02-01")
        self.assertIsNone(p["expected_deadline"])
        self.assertEqual(p["evidence"]["quote"], "Applications open every year on 1 February.")
        self.assertEqual(p["expires_after"], "2027-03-03")

    def test_no_quote_no_prediction(self):
        r = closed_row(official_evidence={})
        run([r])
        self.assertFalse(L.is_predicted(r))

    def test_aggregator_never_evidence(self):
        agg = "https://unstop.com/scholarships/example"
        self.assertFalse(L.is_predicted(self._run(closed_row(official_url=agg))))
        r = pattern_row()
        r["opens_pattern"] = dict(r["opens_pattern"], url=agg)
        self.assertFalse(L.is_predicted(self._run(r)))

    def test_not_for_discontinued_withheld_duplicate_or_removed(self):
        for kw in ({"discontinued": True}, {"hidden_reason": "source_removed"},
                   {"is_duplicate": True}, {"lifecycle_reason": "ended_or_removed"},
                   {"record_type": "hackathon"}):
            self.assertFalse(L.is_predicted(self._run(closed_row(**kw))), kw)

    def test_only_closed_rows(self):
        for st in (L.OPEN, L.UNVERIFIED):
            r = closed_row(lifecycle=st, lifecycle_reason=None, deadline="2027-02-01")
            run([r])
            self.assertEqual(r["lifecycle"], st)
            self.assertNotIn("cycle_prediction", r)

    def test_opening_already_past_is_not_served(self):
        # Last opening 2025-11-01 -> expected 2026-11-01, before today: not "upcoming".
        r = closed_row()
        r["cycles"][-1].update(opens="2024-11-01", opens_quote="Opens 1 November 2024.", opens_url=URL)
        r["cycles"].append({"opens": "2025-11-01", "deadline": "2026-01-15", "first_seen": "x",
                            "opens_quote": "Opens 1 November 2025.", "opens_url": URL})
        run([r])
        self.assertFalse(L.is_predicted(r))

    def test_beyond_horizon_is_not_served(self):
        r = closed_row()
        pred = cycles.build_prediction(r, TODAY)
        self.assertIsNotNone(pred)
        far = dict(r, cycles=[{"opens": None, "deadline": d, "first_seen": "x"}
                              for d in ("2023-11-11", "2024-11-11", "2025-11-11")], deadline=None)
        # Next deadline 2026-11-11 already passed -> rolled to 2027-11-11 -> opening ~2027-10-12 (within 13 months).
        self.assertIsNotNone(cycles.build_prediction(far, TODAY))
        orig = cycles.PREDICT_HORIZON_DAYS
        try:
            cycles.PREDICT_HORIZON_DAYS = 200
            self.assertIsNone(cycles.build_prediction(far, TODAY))
        finally:
            cycles.PREDICT_HORIZON_DAYS = orig

    def test_prediction_never_vouches_for_itself(self):
        # One past cycle + a predicted upcoming state is not "the crawler judged it recurring".
        r = closed_row(cycles=[{"opens": None, "deadline": "2026-01-15", "first_seen": "x"}],
                       lifecycle=L.UPCOMING, lifecycle_basis=L.PREDICTED, deadline=None,
                       cycle_prediction={"status": "predicted"})
        self.assertIsNone(cycles.predict_next(r, TODAY))

    @staticmethod
    def _run(r):
        run([r])
        return r


class WhyNotTest(unittest.TestCase):
    """settle_predictions reports, per closed programme row left closed, the first failing gate."""

    def test_breakdown(self):
        rows = [closed_row(programme_id="a", cycles=[]),                       # one_cycle (its own deadline)
                closed_row(programme_id="b", cycles=[], deadline=None),        # no_history
                closed_row(programme_id="c", cycles=[                          # history_spacing
                    {"opens": None, "deadline": "2025-03-01", "first_seen": "x"},
                    {"opens": None, "deadline": "2025-07-01", "first_seen": "x"}]),
                closed_row(programme_id="d", lifecycle_reason="source_removed"),
                closed_row(programme_id="e", official_url="https://unstop.com/x"),
                closed_row(programme_id="f", official_evidence={}),            # no_quote
                closed_row(programme_id="g", discontinued=True),
                closed_row(programme_id="h"),                                  # predicted
                closed_row(programme_id="i", lifecycle=L.OPEN, lifecycle_reason=None, deadline="2027-02-01"),
                {"record_type": "job"}]
        s = run(rows)
        self.assertEqual(s["predicted"], 1)
        self.assertEqual(s["why_not"], {
            "one_cycle": 1, "no_history": 1, "history_spacing": 1,
            "reason_not_predictable:source_removed": 1, "aggregator": 1, "no_quote": 1, "discontinued": 1})
        self.assertEqual(cycles.why_not_text({"b": 1, "a": 1, "c": 3}, top=2), "c=3 a=1")
        self.assertEqual(cycles.why_not_text({}), "none")

    def test_expired_before(self):
        r = pattern_row()
        run([r])
        run([r], date(2027, 3, 4))
        self.assertEqual(run([r], date(2027, 3, 5))["why_not"], {"expired_before": 1})


class PredictionLifeTest(unittest.TestCase):
    def test_idempotent_kept(self):
        r = closed_row()
        run([r])
        before = copy.deepcopy(r)
        s = run([r], date(2026, 11, 20), "2026-11-20T03:00:00+00:00")
        self.assertEqual((s["kept"], s["predicted"]), (1, 0))
        self.assertEqual(r["lifecycle_at"], before["lifecycle_at"])
        self.assertEqual(r["cycle_prediction"], before["cycle_prediction"])

    def test_reconcile_keeps_prediction(self):
        r = closed_row()
        run([r])
        L.reconcile([r], date(2026, 11, 20), "2026-11-20T03:00:00+00:00")
        self.assertTrue(L.is_predicted(r))

    def test_expires_when_unseen(self):
        r = pattern_row()
        run([r])
        s = run([r], date(2027, 3, 4), "2027-03-04T03:00:00+00:00")
        self.assertEqual(s["expired"], 1)
        self.assertEqual(L.state(r), L.CLOSED)
        self.assertEqual(L.reason(r), "prediction_expired")
        self.assertEqual(r["cycle_prediction"]["status"], "expired")
        # Not made again for the next year from the same evidence.
        s = run([r], date(2027, 3, 5), "2027-03-05T03:00:00+00:00")
        self.assertEqual(s["predicted"], 0)
        self.assertEqual(L.state(r), L.CLOSED)

    def test_still_served_inside_grace(self):
        r = pattern_row()
        run([r])
        s = run([r], date(2027, 3, 3), "2027-03-03T03:00:00+00:00")
        self.assertEqual(s["kept"], 1)

    def test_new_cycle_after_expiry_allows_a_new_prediction(self):
        r = closed_row()
        run([r])
        run([r], date(2027, 1, 16))  # expected deadline passed unseen
        self.assertEqual(r["cycle_prediction"]["status"], "expired")
        # A later read saw the 2027 cycle close (deadline recorded), so history moved on.
        r["deadline"] = "2027-01-20"
        L.transition(r, L.SEEN_CLOSED, "2027-02-01T00:00:00+00:00")
        r["lifecycle_reason"] = "unknown"
        s = run([r], date(2027, 2, 1), "2027-02-01T03:00:00+00:00")
        self.assertEqual(s["predicted"], 1)
        self.assertEqual(r["cycle_prediction"]["based_on"], "2027-01-20")

    def test_seen_open_supersedes(self):
        r = pattern_row()
        run([r])
        r["programme_status"] = "open"
        r["deadline"] = "2027-03-01"
        L.transition(r, L.SEEN_OPEN, "2027-02-02T00:00:00+00:00")
        s = run([r], date(2027, 2, 2))
        self.assertEqual(L.state(r), L.OPEN)
        self.assertNotIn("cycle_prediction", r)
        self.assertEqual(s["upcoming"], 0)

    @staticmethod
    def _closed_read(r, when, last_deadline="2026-01-15"):
        """What merge_programmes does for a page read that still says closed."""
        r.update(programme_status="closed", deadline=None, last_deadline=last_deadline)
        L.transition(r, L.SEEN_CLOSED, when)

    def test_closed_reads_before_opening_leave_row_byte_identical(self):
        r = closed_row()
        run([r])
        snap = copy.deepcopy(r)
        for day in (13, 20):  # two consecutive runs, each with a closed read
            self._closed_read(r, "2026-11-%dT02:00:00+00:00" % day)
            L.reconcile([r], date(2026, 11, day), "2026-11-%dT03:00:00+00:00" % day)
            s = run([r], date(2026, 11, day), "2026-11-%dT03:00:00+00:00" % day)
            self.assertEqual((s["kept"], s["predicted"]), (1, 0))
            self.assertEqual(r, snap)  # no lifecycle_at / predicted_on change

    def test_closed_read_with_newer_cycle_is_rejudged(self):
        r = closed_row()
        run([r])
        self._closed_read(r, "2026-11-20T02:00:00+00:00", last_deadline="2026-11-01")
        self.assertEqual(L.state(r), L.CLOSED)  # newer closed cycle: the read counts
        L.reconcile([r], date(2026, 11, 20), "2026-11-20T03:00:00+00:00")
        s = run([r], date(2026, 11, 20), "2026-11-20T03:00:00+00:00")
        self.assertEqual(s["predicted"], 0)  # 2025-01 -> 2026-01 -> 2026-11 is not yearly
        self.assertEqual(L.state(r), L.CLOSED)
        self.assertNotIn("cycle_prediction", r)

    def test_settle_is_idempotent(self):
        rows = [closed_row(), pattern_row(programme_id="p2"), closed_row(programme_id="p3", cycles=[]),
                closed_row(programme_id="p4", lifecycle=L.OPEN, lifecycle_reason=None, deadline="2027-02-01")]
        for day in (TODAY, date(2027, 3, 4)):  # predicts, then expires p2
            now = day.isoformat() + "T03:00:00+00:00"
            run(rows, day, now)
            snap = copy.deepcopy(rows)
            run(rows, day, now)
            self.assertEqual(rows, snap, day)
            cycles.settle_predictions(rows, day, now)
            self.assertEqual(rows, snap, day)

    def test_seen_closed_after_expected_opening_expires(self):
        r = pattern_row()
        run([r])
        L.transition(r, L.SEEN_CLOSED, "2027-02-10T00:00:00+00:00")
        s = run([r], date(2027, 2, 10), "2027-02-10T03:00:00+00:00")
        self.assertEqual(s["expired"], 1)
        self.assertEqual(L.state(r), L.CLOSED)
        self.assertEqual(r["cycle_prediction"]["status"], "expired")

    def test_withdrawn_when_no_longer_eligible(self):
        r = closed_row()
        run([r])
        r["discontinued"] = True
        s = run([r], date(2026, 11, 13))
        self.assertEqual(s["withdrawn"], 1)
        self.assertEqual(L.reason(r), "prediction_withdrawn")


class ProjectionTest(unittest.TestCase):
    def setUp(self):
        self.r = closed_row(title="Example Scholarship", organizer="Example Foundation",
                            opening_date="2025-11-01", opens_quote_dated=True)
        run([self.r])

    def test_rowshape_labels_the_prediction(self):
        s = rowshape.to_standard(self.r)
        self.assertEqual(s["status"], "upcoming")
        self.assertIsNone(s["deadline"])
        self.assertIsNone(s["opens"])  # last cycle's opening is not served as the next one
        self.assertEqual(s["last_deadline"], "2026-01-15")
        self.assertTrue(s["next_cycle"].startswith("Predicted: next cycle closes around January 2027"))
        self.assertEqual(s["proof"], {"quote": "Applications close 15 January 2026.", "url": URL,
                                      "kind": "next_cycle_prediction"})
        self.assertEqual(len(s), len(rowshape.FIELDS))

    def test_d1_record(self):
        rec = export_d1.to_record(self.r)
        self.assertEqual((rec["status"], rec["expected_deadline"], rec["proof_kind"]),
                         ("upcoming", "2027-01-15", "next_cycle_prediction"))

    def test_supabase_projection(self):
        self.assertTrue(ps.is_serving(self.r))
        m = ps.map_row(self.r)["extra"]
        self.assertEqual(m["programme_status"], "upcoming")
        self.assertEqual(m["deadline_basis"], "predicted_cycle")
        self.assertTrue(m["next_cycle_hint"].startswith("Predicted:"))
        self.assertEqual(L.legacy_columns(self.r), (True, False))

    def test_closed_row_without_evidence_still_not_served(self):
        r = closed_row(official_evidence={})
        run([r])
        self.assertFalse(ps.is_serving(r))


if __name__ == "__main__":
    unittest.main()
