"""core.lifecycle.transition: one test per (state, event) pair of the table, plus
migrate (each legacy shape -> its state; idempotent; strips the legacy keys)."""
import copy
import os
import sys
import unittest
from datetime import date

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from core import lifecycle as L  # noqa: E402

NOW = "2026-11-12T10:00:00+00:00"
OLD = "2026-10-01T00:00:00+00:00"
FRESH = "2026-11-10T10:00:00+00:00"  # a successful read 2 days before NOW (inside every window)
LEGACY = set(L.LEGACY_KEYS)


def row_in(state):
    base = {"record_type": "programme", "programme_id": "p1", "deadline": "2026-11-01",
            "lifecycle": state, "lifecycle_at": OLD}
    if state == L.OPEN:
        base.update(programme_status="open")
    elif state == L.UPCOMING:
        base.update(programme_status="upcoming", deadline=None)
    elif state == L.LISTED:
        base.update(programme_status=None, last_checked_at=FRESH)
    elif state == L.RECHECK_DUE:
        base.update(programme_status="needs_confirmation", lifecycle_reason="old", last_checked_at=OLD)
    else:
        base.update(programme_status="closed", lifecycle_reason="old")
    assert L.infer(base) == state
    return base


REASON = {L.SEEN_CLOSED: "ended", L.NEEDS_CONFIRMATION: "not_reconfirmed",
          L.HIDDEN: "duplicate_same_category", L.WITHDRAWN: "source_removed"}


def check(t, r, state, want, at, reason):
    """The stored single field and its metadata."""
    t.assertEqual(state, want)
    t.assertEqual(r["lifecycle"], want)
    t.assertEqual(L.state(r), want)
    t.assertEqual(r["lifecycle_at"], at)
    t.assertEqual(r.get("lifecycle_reason"), reason)
    t.assertFalse(LEGACY & set(r))


def expect(t, src, event, r, state):
    """The table, written out per event so each generated test states its outcome."""
    if event == L.READ_FAILED:
        t.assertEqual(state, src)
        t.assertEqual(r, row_in(src))  # nothing written
        return
    # lifecycle_at moves only on a state change.
    moved = lambda new: OLD if new == src else NOW  # noqa: E731
    if event == L.SEEN_OPEN:
        want = L.UPCOMING if src == L.UPCOMING else L.OPEN
        check(t, r, state, want, moved(want), None)
    elif event == L.SEEN_CLOSED:
        check(t, r, state, L.CLOSED, moved(L.CLOSED), "ended")
        t.assertEqual(r["programme_status"], row_in(src)["programme_status"])  # status is the caller's
    elif event == L.DEADLINE_PASSED:
        check(t, r, state, L.CLOSED, "2026-11-01", "deadline_passed")  # dies on its deadline date
        t.assertEqual(r["programme_status"], "closed")
        t.assertEqual(r["hidden_reason"], "closed_deadline_passed")
    elif event == L.NEEDS_CONFIRMATION:
        # With a reason the facts are in doubt: recheck_due with it, from every state.
        check(t, r, state, L.RECHECK_DUE, moved(L.RECHECK_DUE), "not_reconfirmed")
    elif event == L.CONFIRMATION_EXPIRED:
        if src in (L.OPEN, L.LISTED):
            check(t, r, state, L.RECHECK_DUE, NOW, L.NOT_CONFIRMED_RECENTLY)
        else:  # upcoming, recheck_due and closed rows are left as they are
            t.assertEqual(state, src)
            t.assertEqual(r, row_in(src))
    elif event == L.HIDDEN:
        # A closed row keeps its first reason; a row it closes takes the hidden_reason.
        check(t, r, state, L.CLOSED, moved(L.CLOSED), "old" if src == L.CLOSED else "duplicate_same_category")
        t.assertEqual(r["hidden_reason"], "duplicate_same_category")
    elif event == L.WITHDRAWN:
        t.assertEqual(r["hidden_reason"], "source_removed")
        if src == L.RECHECK_DUE:
            check(t, r, state, L.RECHECK_DUE, OLD, "old")  # a pending confirmation stays pending
        elif src == L.LISTED:
            check(t, r, state, L.LISTED, OLD, None)
        elif src == L.CLOSED:
            check(t, r, state, L.CLOSED, OLD, "old")
        else:
            check(t, r, state, L.CLOSED, NOW, "source_removed")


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


# Disallowed pairs, and the prediction events (their own tests in PredictionTransitionTest).
_SPECIAL = {(L.UPCOMING, L.DEADLINE_PASSED)} | {
    (st, ev) for st in L.STATES for ev in (L.CYCLE_PREDICTED, L.PREDICTION_EXPIRED)}

for _s in L.STATES:
    for _e in L.EVENTS:
        if (_s, _e) in _SPECIAL:
            continue
        setattr(TransitionTableTest, "test_%s__%s" % (_s, _e), _make(_s, _e))


def predicted_row():
    """A closed recurring programme whose next cycle was predicted (closed -> upcoming)."""
    r = row_in(L.CLOSED)
    r.update(deadline=None, last_deadline="2026-11-01", hidden_reason="closed_deadline_passed",
             cycle_prediction={"status": "predicted", "expected_opens": "2027-09-01"})
    L.transition(r, L.CYCLE_PREDICTED, NOW)
    return r


class PredictionTransitionTest(unittest.TestCase):
    """CYCLE_PREDICTED / PREDICTION_EXPIRED: one test per (state, event) pair, plus how
    the other events treat a predicted row."""

    def test_closed__cycle_predicted(self):
        r = predicted_row()
        self.assertEqual(r["lifecycle"], L.UPCOMING)
        self.assertEqual(r["lifecycle_basis"], L.PREDICTED)
        self.assertEqual(r["lifecycle_at"], NOW)
        self.assertNotIn("lifecycle_reason", r)
        self.assertIsNone(r["hidden_reason"])  # a liveness hidden_reason is stale on a live row
        self.assertTrue(L.is_predicted(r))
        self.assertTrue(L.servable(r))
        self.assertEqual(L.legacy_columns(r), (True, False))

    def test_closed__cycle_predicted_without_prediction_raises(self):
        r = row_in(L.CLOSED)
        with self.assertRaises(L.InvalidTransition):
            L.transition(r, L.CYCLE_PREDICTED, NOW)
        self.assertEqual(r, row_in(L.CLOSED))

    def test_no_verdict__cycle_predicted_raises(self):
        r = {"record_type": "programme", "cycle_prediction": {"status": "predicted"}}
        with self.assertRaises(L.InvalidTransition):
            L.transition(r, L.CYCLE_PREDICTED, NOW)

    def test_upcoming__cycle_predicted_is_a_no_op(self):
        r = row_in(L.UPCOMING)
        self.assertEqual(L.transition(r, L.CYCLE_PREDICTED, NOW), L.UPCOMING)
        self.assertEqual(r, row_in(L.UPCOMING))
        self.assertFalse(L.is_predicted(r))  # an observed upcoming row is not a prediction

    def test_open_and_pending__cycle_predicted_raise(self):
        for src in (L.OPEN, L.LISTED, L.RECHECK_DUE):
            r = row_in(src)
            r["cycle_prediction"] = {"status": "predicted"}
            with self.assertRaises(L.InvalidTransition, msg=src):
                L.transition(r, L.CYCLE_PREDICTED, NOW)

    def test_predicted_upcoming__prediction_expired(self):
        r = predicted_row()
        self.assertEqual(L.transition(r, L.PREDICTION_EXPIRED, "2027-10-02T00:00:00+00:00"), L.CLOSED)
        check(self, r, L.CLOSED, L.CLOSED, "2027-10-02T00:00:00+00:00", "prediction_expired")
        self.assertNotIn("lifecycle_basis", r)

    def test_predicted_upcoming__prediction_withdrawn_reason(self):
        r = predicted_row()
        L.transition(r, L.PREDICTION_EXPIRED, NOW, reason="prediction_withdrawn")
        self.assertEqual(L.reason(r), "prediction_withdrawn")

    def test_observed_upcoming__prediction_expired_raises(self):
        r = row_in(L.UPCOMING)
        with self.assertRaises(L.InvalidTransition):
            L.transition(r, L.PREDICTION_EXPIRED, NOW)
        self.assertEqual(r, row_in(L.UPCOMING))

    def test_closed__prediction_expired_is_a_no_op(self):
        r = row_in(L.CLOSED)
        self.assertEqual(L.transition(r, L.PREDICTION_EXPIRED, NOW), L.CLOSED)
        self.assertEqual(r, row_in(L.CLOSED))

    def test_open_and_pending__prediction_expired_raise(self):
        for src in (L.OPEN, L.LISTED, L.RECHECK_DUE):
            with self.assertRaises(L.InvalidTransition, msg=src):
                L.transition(row_in(src), L.PREDICTION_EXPIRED, NOW)

    def test_predicted__seen_open_overrides(self):
        r = predicted_row()
        r["programme_status"] = "open"  # the page now shows it open
        self.assertEqual(L.transition(r, L.SEEN_OPEN, "2027-09-02T00:00:00+00:00"), L.OPEN)
        self.assertNotIn("lifecycle_basis", r)
        self.assertFalse(L.is_predicted(r))

    def test_predicted__seen_closed_with_newer_cycle_closes(self):
        r = predicted_row()  # last_deadline 2026-11-01 is newer than based_on (none)
        self.assertEqual(L.transition(r, L.SEEN_CLOSED, NOW), L.CLOSED)
        self.assertNotIn("lifecycle_basis", r)

    def test_predicted__seen_closed_before_opening_is_a_no_op(self):
        r = predicted_row()
        r["cycle_prediction"]["based_on"] = "2026-11-01"
        before = copy.deepcopy(r)
        self.assertEqual(L.PREDICTED_OVERRIDES[L.SEEN_CLOSED], L.SAME)
        self.assertEqual(L.transition(r, L.SEEN_CLOSED, "2027-08-31T00:00:00+00:00"), L.UPCOMING)
        self.assertEqual(r, before)  # marker, lifecycle_at and reason kept

    def test_predicted__seen_closed_on_or_after_opening_closes(self):
        r = predicted_row()
        r["cycle_prediction"]["based_on"] = "2026-11-01"
        self.assertEqual(L.transition(r, L.SEEN_CLOSED, "2027-09-01T00:00:00+00:00"), L.CLOSED)
        self.assertNotIn("lifecycle_basis", r)

    def test_predicted__removal_events_still_end_it(self):
        for event, reason in ((L.WITHDRAWN, "source_removed"), (L.HIDDEN, "duplicate_same_category")):
            r = predicted_row()
            r["cycle_prediction"]["based_on"] = "2026-11-01"
            self.assertEqual(L.transition(r, event, NOW, reason=reason), L.CLOSED, event)
            self.assertNotIn("lifecycle_basis", r)

    def test_predicted__read_failed_keeps_prediction(self):
        r = predicted_row()
        before = copy.deepcopy(r)
        self.assertEqual(L.transition(r, L.READ_FAILED, NOW), L.UPCOMING)
        self.assertEqual(r, before)

    def test_predicted__not_reconfirmed_keeps_prediction(self):
        r = predicted_row()
        before = copy.deepcopy(r)
        self.assertEqual(L.not_reconfirmed(r, NOW), L.UPCOMING)
        self.assertEqual(r, before)

    def test_predicted__needs_confirmation_drops_basis(self):
        r = predicted_row()
        self.assertEqual(L.transition(r, L.NEEDS_CONFIRMATION, NOW, reason="x"), L.RECHECK_DUE)
        self.assertNotIn("lifecycle_basis", r)

    def test_predicted__deadline_passed_raises(self):
        r = predicted_row()
        r["deadline"] = "2026-11-01"
        with self.assertRaises(L.InvalidTransition):
            L.transition(r, L.DEADLINE_PASSED, NOW)

    def test_predicted_survives_reconcile(self):
        r = predicted_row()
        r["programme_status"] = "closed"
        L.reconcile([r], date(2026, 12, 1), "2026-12-01T00:00:00+00:00")
        self.assertTrue(L.is_predicted(r))
        self.assertEqual(r["lifecycle_at"], NOW)

    def test_initial_drops_basis(self):
        r = predicted_row()
        L.initial(r, L.CLOSED)
        self.assertNotIn("lifecycle_basis", r)


class NoVerdictTest(unittest.TestCase):
    """A row no writer has decided: never served, live for the retire steps."""

    def test_no_verdict_reads(self):
        r = {"record_type": "programme", "programme_status": "open"}
        self.assertFalse(L.has_verdict(r))
        self.assertFalse(L.servable(r))
        self.assertEqual(L.state(r), L.OPEN)
        self.assertEqual(L.legacy_columns(r), (False, False))

    def test_first_transition_records_a_verdict(self):
        for event, want in ((L.SEEN_OPEN, L.OPEN), (L.SEEN_CLOSED, L.CLOSED),
                            (L.NEEDS_CONFIRMATION, L.RECHECK_DUE), (L.WITHDRAWN, L.CLOSED)):
            r = {"record_type": "programme"}
            self.assertEqual(L.transition(r, event, NOW), want, event)
            self.assertEqual((r["lifecycle"], r["lifecycle_at"]), (want, NOW), event)

    def test_read_failed_leaves_no_verdict(self):
        r = {"record_type": "programme"}
        L.transition(r, L.READ_FAILED, NOW)
        self.assertEqual(r, {"record_type": "programme"})

    def test_reconcile_keeps_no_verdict_unless_deadline_passed(self):
        a = {"record_type": "programme", "deadline": "2099-01-01"}
        b = {"record_type": "programme", "deadline": "2020-01-01"}
        st = L.reconcile([a, b], date(2026, 11, 12), NOW)
        self.assertNotIn("lifecycle", a)
        self.assertEqual((b["lifecycle"], b["lifecycle_reason"]), (L.CLOSED, "deadline_passed"))
        self.assertEqual((st["no_verdict"], st[L.CLOSED]), (1, 1))


class TransitionDetailTest(unittest.TestCase):
    def test_read_failed_never_closes_a_live_row(self):
        r = row_in(L.OPEN)
        self.assertEqual(L.transition(r, L.READ_FAILED, NOW), L.OPEN)
        self.assertEqual(r["lifecycle"], L.OPEN)

    def test_withdrawn_closes_a_live_row(self):
        r = row_in(L.OPEN)
        self.assertEqual(L.transition(r, L.WITHDRAWN, NOW), L.CLOSED)
        self.assertEqual(L.reason(r), None)  # no reason given: reconcile fills it at finalize

    def test_hidden_keeps_first_reason(self):
        r = dict(row_in(L.OPEN), hidden_reason="duplicate_other_category")
        L.transition(r, L.HIDDEN, NOW, reason="closed_deadline_passed")
        self.assertEqual(r["hidden_reason"], "duplicate_other_category")
        self.assertEqual(L.reason(r), "duplicate_other_category")

    def test_hidden_needs_reason(self):
        with self.assertRaises(ValueError):
            L.transition(row_in(L.OPEN), L.HIDDEN, NOW)

    def test_unknown_event(self):
        with self.assertRaises(ValueError):
            L.transition(row_in(L.OPEN), "gone", NOW)

    def test_closing_without_now(self):
        r = row_in(L.OPEN)
        L.transition(r, L.SEEN_CLOSED)
        self.assertIsNone(r["lifecycle_at"])  # no clock: not known
        self.assertNotIn("lifecycle_reason", r)  # no reason: reconcile fills it
        r = row_in(L.CLOSED)
        L.transition(r, L.SEEN_CLOSED)
        self.assertEqual((r["lifecycle_at"], r["lifecycle_reason"]), (OLD, "old"))

    def test_same_state_fills_a_missing_time(self):
        r = dict(row_in(L.CLOSED), lifecycle_at=None)
        L.transition(r, L.SEEN_CLOSED, NOW)
        self.assertEqual(r["lifecycle_at"], NOW)

    def test_seen_open_upcoming_by_opening_date_with_today(self):
        r = {"record_type": "programme", "lifecycle": "closed", "opening_date": "2027-01-10",
             "opens_quote_dated": True}
        self.assertEqual(L.transition(r, L.SEEN_OPEN, today=date(2026, 12, 1)), L.UPCOMING)

    def test_needs_confirmation_without_reason_recently_confirmed_is_listed(self):
        r = row_in(L.RECHECK_DUE)
        r["last_checked_at"] = FRESH
        self.assertEqual(L.transition(r, L.NEEDS_CONFIRMATION, NOW), L.LISTED)
        self.assertNotIn("lifecycle_reason", r)
        self.assertEqual(r["lifecycle_at"], NOW)

    def test_needs_confirmation_without_reason_not_recently_confirmed_is_recheck_due(self):
        r = row_in(L.OPEN)
        r["last_checked_at"] = OLD
        self.assertEqual(L.transition(r, L.NEEDS_CONFIRMATION, NOW), L.RECHECK_DUE)
        self.assertEqual(r["lifecycle_reason"], L.NOT_CONFIRMED_RECENTLY)

    def test_needs_confirmation_without_reason_and_no_confirmation_is_recheck_due(self):
        r = {"record_type": "programme"}
        self.assertEqual(L.transition(r, L.NEEDS_CONFIRMATION, NOW), L.RECHECK_DUE)
        self.assertEqual(r["lifecycle_reason"], L.NOT_CONFIRMED_RECENTLY)

    def test_needs_confirmation_carries_the_read_failure(self):
        r = row_in(L.LISTED)
        r.update(last_checked_at=OLD, read_blocked="http_403")
        self.assertEqual(L.transition(r, L.NEEDS_CONFIRMATION, NOW), L.RECHECK_DUE)
        self.assertEqual(r["lifecycle_reason"], L.BLOCKED)
        r = row_in(L.LISTED)
        r.update(last_checked_at=OLD, link_fail_count=1)
        L.transition(r, L.NEEDS_CONFIRMATION, NOW)
        self.assertEqual(r["lifecycle_reason"], L.SITE_UNREACHABLE)

    def test_reopened_row_drops_reason(self):
        r = row_in(L.CLOSED)
        L.transition(r, L.SEEN_OPEN, NOW)
        self.assertNotIn("lifecycle_reason", r)


class CloseAndInitialTest(unittest.TestCase):
    def test_close_other_reason_marks_programme_closed(self):
        r = row_in(L.OPEN)
        L.close(r, NOW, "absent_from_board")
        self.assertEqual((r["lifecycle"], r["programme_status"], r["lifecycle_reason"], r["lifecycle_at"]),
                         (L.CLOSED, "closed", "absent_from_board", NOW))
        self.assertNotIn("hidden_reason", r)

    def test_close_keeps_upcoming_status(self):
        r = {"record_type": "programme", "lifecycle": "upcoming", "programme_status": "upcoming"}
        L.close(r, NOW, "absent_from_board")
        self.assertEqual(r["programme_status"], "upcoming")
        self.assertEqual(r["lifecycle"], L.CLOSED)

    def test_close_deadline_passed(self):
        r = row_in(L.OPEN)
        L.close(r, NOW, "deadline_passed")
        self.assertEqual(r["lifecycle_at"], "2026-11-01")
        self.assertEqual(r["hidden_reason"], "closed_deadline_passed")

    def test_initial_states(self):
        for state in L.STATES:
            rec = {"lifecycle_reason": "stale"}
            if state == L.UPCOMING:
                rec["programme_status"] = "upcoming"
            self.assertEqual(L.initial(rec, state, NOW), state)
            self.assertEqual(rec, {**rec, "lifecycle": state, "lifecycle_at": NOW})
            self.assertNotIn("lifecycle_reason", rec)
        self.assertEqual(L.initial({}, L.UPCOMING), L.OPEN)  # open vs upcoming from the facts
        with self.assertRaises(ValueError):
            L.initial({}, "gone")

    def test_transition_does_not_share_state(self):
        a = row_in(L.OPEN)
        b = copy.deepcopy(a)
        L.transition(a, L.HIDDEN, NOW, reason="x")
        self.assertEqual(b, row_in(L.OPEN))


# --- migrate ------------------------------------------------------------------

DEAD = "2026-10-01T00:00:00+00:00"
# (legacy row, expected stored fields after migrate; None = no verdict)
LEGACY_SHAPES = (
    ({"is_live": True}, {"lifecycle": "open", "lifecycle_at": None}),
    ({"is_live": True, "programme_status": "upcoming"}, {"lifecycle": "upcoming", "lifecycle_at": None}),
    ({"is_live": True, "lifecycle": "upcoming"}, {"lifecycle": "upcoming", "lifecycle_at": None}),
    # Pending on a live row: the legacy readers said open (the behaviour change is WITHDRAWN).
    ({"is_live": True, "needs_confirmation": True}, {"lifecycle": "open", "lifecycle_at": None}),
    ({"is_live": True, "went_dead_at": DEAD, "liveness_reason": "x"}, {"lifecycle": "open", "lifecycle_at": None}),
    ({"is_live": False, "needs_confirmation": True, "liveness_reason": "not_reconfirmed"},
     {"lifecycle": "recheck_due", "lifecycle_at": None, "lifecycle_reason": "not_reconfirmed"}),
    # Pending with no confirmation on record: nothing shows a recent read, so recheck_due.
    ({"needs_confirmation": True}, {"lifecycle": "recheck_due", "lifecycle_at": None,
                                    "lifecycle_reason": "not_confirmed_recently"}),
    ({"is_live": False, "needs_confirmation": False, "went_dead_at": DEAD, "liveness_reason": "a",
      "closed_reason": "b", "closed_at": "2026-10-02"},
     {"lifecycle": "closed", "lifecycle_at": DEAD, "lifecycle_reason": "b"}),
    ({"is_live": False, "closed_at": "2026-10-02", "liveness_reason": "a"},
     {"lifecycle": "closed", "lifecycle_at": "2026-10-02", "lifecycle_reason": "a"}),
    ({"is_live": False}, {"lifecycle": "closed", "lifecycle_at": None}),
    ({"is_live": None}, {"lifecycle": "closed", "lifecycle_at": None}),
    # The flags win over a contradicting stored lifecycle (as state() did).
    ({"is_live": True, "lifecycle": "closed"}, {"lifecycle": "open", "lifecycle_at": None}),
    ({"is_live": False, "lifecycle": "open"}, {"lifecycle": "closed", "lifecycle_at": None}),
    ({"needs_confirmation": True, "lifecycle": "open"}, {"lifecycle": "recheck_due", "lifecycle_at": None,
                                                         "lifecycle_reason": "not_confirmed_recently"}),
    # No flag verdict: no verdict, whatever was stamped.
    ({"needs_confirmation": False}, None),
    ({"needs_confirmation": False, "lifecycle": "open"}, None),
)


class MigrateTest(unittest.TestCase):
    def test_each_legacy_shape(self):
        for legacy, want in LEGACY_SHAPES:
            row = dict(legacy, title="t", programme_status=legacy.get("programme_status", "open"))
            L.migrate(row, today=date(2026, 11, 12))
            got = {k: row[k] for k in L.LIFECYCLE_KEYS if k in row}
            self.assertEqual(got, want or {}, legacy)
            self.assertFalse(LEGACY & set(row), legacy)
            self.assertEqual(row["title"], "t")  # facts untouched
            self.assertEqual(L.servable(row), legacy.get("is_live") is True
                             or legacy.get("needs_confirmation") is True, legacy)

    def test_idempotent(self):
        for legacy, _ in LEGACY_SHAPES:
            once = L.migrate(dict(legacy), today=date(2026, 11, 12))
            twice = L.migrate(copy.deepcopy(once), legacy_file=True, today=date(2026, 11, 12))
            self.assertEqual(once, twice, legacy)

    def test_phase4_row_untouched(self):
        for row in ({"lifecycle": "open", "lifecycle_at": NOW}, {"lifecycle": "open"},
                    {"title": "no verdict"}):
            self.assertEqual(L.migrate(dict(row)), row)

    def test_legacy_file_drops_a_stamp_without_flags(self):
        """The old finalize stamped lifecycle on rows with no flag verdict (never
        served). In a pre-phase-4 file such a row has no verdict; a phase-4 file is
        trusted as written."""
        stamped = {"title": "a", "lifecycle": "open"}
        legacy_file = L.migrate_rows([dict(stamped), {"is_live": True}])
        self.assertNotIn("lifecycle", legacy_file[0])
        self.assertFalse(L.servable(legacy_file[0]))
        self.assertEqual(legacy_file[1]["lifecycle"], "open")
        phase4 = L.migrate_rows([dict(stamped), {"lifecycle": "closed", "lifecycle_at": None}])
        self.assertEqual(phase4[0], stamped)
        # A phase-4 row (it has lifecycle_at) inside a legacy file is kept.
        mixed = L.migrate_rows([{"lifecycle": "closed", "lifecycle_at": NOW}, {"is_live": True}])
        self.assertEqual(mixed[0], {"lifecycle": "closed", "lifecycle_at": NOW})

    def test_today_splits_open_and_upcoming_for_unstamped_rows(self):
        row = {"record_type": "programme", "is_live": True, "opening_date": "2027-01-10",
               "opens_quote_dated": True}
        self.assertEqual(L.migrate(dict(row), today=date(2026, 12, 1))["lifecycle"], L.UPCOMING)
        self.assertEqual(L.migrate(dict(row), today=date(2027, 2, 1))["lifecycle"], L.OPEN)

    def test_non_dict_entries_kept(self):
        self.assertEqual(L.migrate_rows([1, None, "x"]), [1, None, "x"])


if __name__ == "__main__":
    unittest.main()
