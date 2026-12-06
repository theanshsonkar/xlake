"""core.lifecycle.transition: one test per (state, event) pair of the table."""
import copy
import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from core import lifecycle as L  # noqa: E402

NOW = "2026-11-12T10:00:00+00:00"
OLD = "2026-10-01T00:00:00+00:00"
STAMPS = ("went_dead_at", "liveness_reason", "closed_reason", "closed_at")


def row_in(state):
    base = {"record_type": "programme", "programme_id": "p1", "deadline": "2026-11-01"}
    if state == L.OPEN:
        base.update(is_live=True, programme_status="open")
    elif state == L.UPCOMING:
        base.update(is_live=True, programme_status="upcoming", deadline=None)
    elif state == L.UNVERIFIED:
        base.update(is_live=False, needs_confirmation=True, programme_status="needs_confirmation")
    else:
        base.update(is_live=False, needs_confirmation=False, programme_status="closed",
                    went_dead_at=OLD, liveness_reason="old", closed_reason="old", closed_at=OLD)
    assert L.infer(base) == state
    return base


REASON = {L.SEEN_CLOSED: "ended", L.NEEDS_CONFIRMATION: "not_reconfirmed",
          L.HIDDEN: "duplicate_same_category", L.WITHDRAWN: "source_removed"}


def check_live(t, r, state, want):
    t.assertEqual(state, want)
    t.assertIs(r["is_live"], True)
    t.assertNotIn("needs_confirmation", r)
    for k in STAMPS:
        t.assertNotIn(k, r)


def check_closed(t, r, state, src, dead_at):
    t.assertEqual(state, L.CLOSED)
    t.assertIs(r["is_live"], False)
    t.assertIs(r["needs_confirmation"], False)
    t.assertEqual(r["went_dead_at"], dead_at)


def check_unverified(t, r, state):
    t.assertEqual(state, L.UNVERIFIED)
    t.assertIs(r["is_live"], False)
    t.assertIs(r["needs_confirmation"], True)
    for k in ("went_dead_at", "closed_reason", "closed_at"):
        t.assertNotIn(k, r)


def expect(t, src, event, r, state):
    """The table, written out per event so each generated test states its outcome."""
    if event == L.READ_FAILED:
        t.assertEqual(state, src)
        t.assertEqual(r, row_in(src))  # nothing written, not even lifecycle
        return
    t.assertEqual(r["lifecycle"], state)
    t.assertEqual(L.infer(r), state)  # flags and lifecycle agree
    kept = OLD if src == L.CLOSED else NOW
    if event == L.SEEN_OPEN:
        check_live(t, r, state, L.UPCOMING if src == L.UPCOMING else L.OPEN)
    elif event == L.SEEN_CLOSED:
        check_closed(t, r, state, src, kept)
        t.assertEqual((r["liveness_reason"], r["closed_reason"], r["closed_at"]), ("ended", "ended", kept))
        t.assertEqual(r["programme_status"], row_in(src)["programme_status"])  # status is the caller's
    elif event == L.DEADLINE_PASSED:
        check_closed(t, r, state, src, "2026-11-01")  # dies on its deadline date
        t.assertEqual(r["closed_reason"], "deadline_passed")
        t.assertEqual(r["programme_status"], "closed")
        t.assertEqual(r["hidden_reason"], "closed_deadline_passed")
    elif event == L.NEEDS_CONFIRMATION:
        check_unverified(t, r, state)
        t.assertEqual(r["liveness_reason"], "not_reconfirmed")
    elif event == L.HIDDEN:
        check_closed(t, r, state, src, kept)
        t.assertEqual(r["hidden_reason"], "duplicate_same_category")
    elif event == L.WITHDRAWN:
        t.assertEqual(r["hidden_reason"], "source_removed")
        if src == L.UNVERIFIED:
            check_unverified(t, r, state)  # a pending confirmation stays pending
        else:
            check_closed(t, r, state, src, kept)


class TransitionTableTest(unittest.TestCase):
    def test_table_is_complete(self):
        for s in L.STATES:
            for e in L.EVENTS:
                self.assertIn((s, e), L.TRANSITIONS)

    def test_disallowed_upcoming_deadline_passed_raises_and_writes_nothing(self):
        r = row_in(L.UPCOMING)
        with self.assertRaises(L.InvalidTransition):
            L.transition(r, L.DEADLINE_PASSED, NOW)
        self.assertEqual(r, row_in(L.UPCOMING))
        self.assertIsNone(L.TRANSITIONS[(L.UPCOMING, L.DEADLINE_PASSED)])


def _make(src, event):
    def test(self):
        r = row_in(src)
        state = L.transition(r, event, NOW, reason=REASON.get(event))
        expect(self, src, event, r, state)
    return test


for _s in L.STATES:
    for _e in L.EVENTS:
        if (_s, _e) == (L.UPCOMING, L.DEADLINE_PASSED):
            continue  # disallowed: tested above
        setattr(TransitionTableTest, "test_%s__%s" % (_s, _e), _make(_s, _e))


class TransitionDetailTest(unittest.TestCase):
    def test_read_failed_never_closes_a_live_row(self):
        r = row_in(L.OPEN)
        self.assertEqual(L.transition(r, L.READ_FAILED, NOW), L.OPEN)
        self.assertIs(r["is_live"], True)

    def test_withdrawn_keeps_pending_confirmation_on_live_row(self):
        r = {"is_live": True, "needs_confirmation": True}
        self.assertEqual(L.transition(r, L.WITHDRAWN, NOW), L.UNVERIFIED)
        self.assertIs(r["needs_confirmation"], True)

    def test_hidden_keeps_first_reason(self):
        r = dict(row_in(L.OPEN), hidden_reason="duplicate_other_category")
        L.transition(r, L.HIDDEN, NOW, reason="closed_deadline_passed")
        self.assertEqual(r["hidden_reason"], "duplicate_other_category")

    def test_hidden_needs_reason(self):
        with self.assertRaises(ValueError):
            L.transition(row_in(L.OPEN), L.HIDDEN, NOW)

    def test_unknown_event(self):
        with self.assertRaises(ValueError):
            L.transition(row_in(L.OPEN), "gone", NOW)

    def test_closing_without_now_keeps_or_omits_stamp(self):
        r = row_in(L.OPEN)
        L.transition(r, L.SEEN_CLOSED)
        self.assertNotIn("went_dead_at", r)
        self.assertNotIn("closed_reason", r)  # no reason: reconcile fills it
        r = dict(row_in(L.OPEN), went_dead_at=OLD)
        L.transition(r, L.SEEN_CLOSED)
        self.assertEqual(r["went_dead_at"], OLD)

    def test_seen_open_upcoming_by_opening_date_with_today(self):
        from datetime import date
        r = {"record_type": "programme", "is_live": False, "opening_date": "2027-01-10",
             "opens_quote_dated": True}
        self.assertEqual(L.transition(r, L.SEEN_OPEN, today=date(2026, 12, 1)), L.UPCOMING)

    def test_needs_confirmation_without_reason_drops_liveness_reason(self):
        r = row_in(L.CLOSED)
        L.transition(r, L.NEEDS_CONFIRMATION)
        self.assertNotIn("liveness_reason", r)


class CloseAndInitialTest(unittest.TestCase):
    def test_close_other_reason_marks_programme_closed(self):
        r = row_in(L.OPEN)
        L.close(r, NOW, "absent_from_board")
        self.assertEqual((r["lifecycle"], r["programme_status"], r["closed_reason"], r["went_dead_at"]),
                         (L.CLOSED, "closed", "absent_from_board", NOW))
        self.assertNotIn("hidden_reason", r)

    def test_close_keeps_upcoming_status(self):
        r = {"record_type": "programme", "is_live": True, "programme_status": "upcoming"}
        L.close(r, NOW, "absent_from_board")
        self.assertEqual(r["programme_status"], "upcoming")
        self.assertIs(r["is_live"], False)

    def test_close_deadline_passed(self):
        r = row_in(L.OPEN)
        L.close(r, NOW, "deadline_passed")
        self.assertEqual(r["went_dead_at"], "2026-11-01")
        self.assertEqual(r["hidden_reason"], "closed_deadline_passed")

    def test_initial_states(self):
        for state, flags in ((L.OPEN, {"is_live": True}), (L.UPCOMING, {"is_live": True}),
                             (L.UNVERIFIED, {"is_live": False, "needs_confirmation": True}),
                             (L.CLOSED, {"is_live": False, "needs_confirmation": False})):
            rec = {"needs_confirmation": True} if state in (L.OPEN, L.UPCOMING) else {}
            if state == L.UPCOMING:
                rec["programme_status"] = "upcoming"
            got = L.initial(rec, state)
            self.assertEqual(got, state)
            for k, v in flags.items():
                self.assertIs(rec[k], v)
            if state in (L.OPEN, L.UPCOMING):
                self.assertNotIn("needs_confirmation", rec)
            self.assertEqual(rec["lifecycle"], state)  # every writer stamps lifecycle (step 3)
        with self.assertRaises(ValueError):
            L.initial({}, "gone")

    def test_transition_does_not_share_state(self):
        a = row_in(L.OPEN)
        b = copy.deepcopy(a)
        L.transition(a, L.HIDDEN, NOW, reason="x")
        self.assertEqual(b, row_in(L.OPEN))


if __name__ == "__main__":
    unittest.main()
