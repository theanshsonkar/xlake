"""Truth rules the lifecycle writers must keep (regressions found by the step-2 refactor).

1. A failed read never changes state: a closed row stays closed, and a removed
   row keeps its first death time.
2. A valid, unexpired hand verification settles the row (open -> live with no
   pending flag; closed -> closed); an expired one is never presented as open.
3. A row whose hidden_reason says it is not ours to serve is never served,
   whatever its flags; that rule lives in one place (lifecycle.withheld).
"""
import ast
import json
import os
import sys
import tempfile
import unittest

ENGINE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ENGINE)

from core import lifecycle as L  # noqa: E402
from categories import programme_core as P  # noqa: E402
from categories.hackathons import hackathons as H  # noqa: E402
from categories.open_source import contributions as C  # noqa: E402
from categories.internships import lists as LI  # noqa: E402
from pipeline import export_d1, publish_supabase as PS  # noqa: E402
from tests.liveness import lake, live, pending  # noqa: E402

NOW = "2026-11-20T00:00:00+00:00"
LAST_SEEN = "2026-11-10T00:00:00+00:00"  # past the 7-day reconfirm window, inside the stale window
DEAD = "2026-10-15T00:00:00+00:00"
CLOSED_FLAGS = {"is_live": False, "needs_confirmation": False, "went_dead_at": DEAD,
                "liveness_reason": "ended_or_removed"}


def _lake(rows):
    d = tempfile.mkdtemp()
    path = os.path.join(d, "lake.json")
    with open(path, "w") as f:
        json.dump(rows, f)
    return path


class NotReconfirmedTest(unittest.TestCase):
    def test_closed_row_is_a_no_op(self):
        r = lake(dict(CLOSED_FLAGS))
        self.assertEqual(L.not_reconfirmed(r, NOW), L.CLOSED)
        self.assertEqual(r, lake(dict(CLOSED_FLAGS)))
        self.assertEqual((r["lifecycle_at"], L.reason(r)), (DEAD, "ended_or_removed"))

    def test_live_row_needs_confirmation(self):
        r = lake({"is_live": True})
        self.assertEqual(L.not_reconfirmed(r, NOW), L.RECHECK_DUE)
        self.assertEqual(r.get("lifecycle_reason"), "not_reconfirmed")

    def test_unverified_row_stays_unverified(self):
        r = lake({"is_live": False, "needs_confirmation": True})
        self.assertEqual(L.not_reconfirmed(r, NOW), L.RECHECK_DUE)


class FailedReadKeepsClosedTest(unittest.TestCase):
    """Bug 1: the not_reconfirmed path revived closed rows as unverified (served)."""

    def _hack(self, **kw):
        r = {"record_type": "hackathon", "status": "open", "source": "devpost",
             "last_seen": LAST_SEEN, "last_checked_at": LAST_SEEN}
        r.update(kw)
        return r

    def test_hackathon_failed_source_keeps_closed_row_closed(self):
        rows = [self._hack(hackathon_id="closed", **CLOSED_FLAGS), self._hack(hackathon_id="live", is_live=True)]
        merged = {r["hackathon_id"]: r for r in H.merge_hackathons({}, [], lake_path=_lake(rows),
                                                                   now=NOW, today="2026-11-20")}
        self.assertEqual(L.infer(merged["closed"]), L.CLOSED)
        self.assertEqual(merged["closed"]["lifecycle_at"], DEAD)
        self.assertFalse(PS.is_serving(merged["closed"]))
        # Existing policy for live rows: unverified once past the reconfirm window.
        self.assertEqual(L.infer(merged["live"]), L.RECHECK_DUE)
        self.assertEqual(merged["live"].get("lifecycle_reason"), "not_reconfirmed")

    def test_hackathon_removed_row_keeps_first_death_time(self):
        rows = [self._hack(hackathon_id="gone", **CLOSED_FLAGS)]
        merged = H.merge_hackathons({}, ["devpost"], lake_path=_lake(rows), now=NOW, today="2026-11-20")
        self.assertEqual(merged[0]["lifecycle_at"], DEAD)
        self.assertEqual(merged[0].get("lifecycle_reason"), "ended_or_removed")

    def _contrib(self, **kw):
        r = {"record_type": "contribution", "repo": "owner/repo", "last_seen": LAST_SEEN, "updated_at": NOW}
        r.update(kw)
        return r

    def test_contribution_failed_repo_keeps_closed_row_closed(self):
        rows = [self._contrib(contribution_id="closed", **CLOSED_FLAGS)]
        merged = C.merge_contributions({}, set(), lake_path=_lake(rows), now=NOW)
        self.assertEqual(L.infer(merged[0]), L.CLOSED)
        self.assertEqual(merged[0]["lifecycle_at"], DEAD)

    def test_contribution_removed_row_keeps_first_death_time(self):
        rows = [self._contrib(contribution_id="gone", **CLOSED_FLAGS)]
        merged = C.merge_contributions({}, {"owner/repo"}, lake_path=_lake(rows), now=NOW)
        self.assertEqual(merged[0]["lifecycle_at"], DEAD)

    def _list_row(self, **kw):
        r = {"platform": LI.PLATFORM, "source_mechanism": "community-list",
             "url": "https://x.test/job", "last_seen": LAST_SEEN}
        r.update(kw)
        return r

    def test_lists_failed_fetch_keeps_closed_row_closed(self):
        path = _lake([self._list_row(**CLOSED_FLAGS)])
        counts = LI.merge_lists([], False, lake_path=path, now=NOW)
        with open(path) as f:
            row = json.load(f)[0]
        self.assertEqual(L.infer(row), L.CLOSED)
        self.assertEqual(row["lifecycle_at"], DEAD)
        self.assertEqual(counts["closed"], 0)

    def test_lists_delisted_row_keeps_first_death_time(self):
        path = _lake([self._list_row(**CLOSED_FLAGS)])
        LI.merge_lists([], True, lake_path=path, now=NOW)
        with open(path) as f:
            row = json.load(f)[0]
        self.assertEqual(row["lifecycle_at"], DEAD)
        self.assertEqual(row.get("lifecycle_reason"), "delisted")


RESEARCH = P.ProgrammeConfig(category="research", opportunity_type="research", source_registry=(),
                             observations_path="", verifications_path="")
EVIDENCE = {"status": {"quote": "Applications are open", "url": "https://o.test/"}}


def _verification(status, **kw):
    v = {"programme_id": "v1", "programme_status": status, "official_url": "https://o.test/",
         "official_evidence": EVIDENCE, "verified_at": NOW}
    v.update(kw)
    return v


def _unverified_row(**kw):
    r = {"record_type": "programme", "category": "research", "programme_id": "v1",
         "official_url": "https://o.test/", "is_live": False, "needs_confirmation": True}
    r.update(kw)
    return lake(r)


class HandVerificationIsAuthoritativeTest(unittest.TestCase):
    """Bug 2: verified rows kept a stale needs_confirmation=True."""

    def test_verified_open_clears_stale_needs_confirmation(self):
        row = P.apply_verifications([_unverified_row()], [_verification("open")], NOW, config=RESEARCH)[0]
        self.assertEqual(L.infer(row), L.OPEN)
        self.assertFalse(pending(row))

    def test_verified_closed_closes_an_unverified_row(self):
        row = P.apply_verifications([_unverified_row()], [_verification("closed")], NOW, config=RESEARCH)[0]
        self.assertEqual(L.infer(row), L.CLOSED)
        self.assertFalse(PS.is_serving(row))

    def test_verified_closed_keeps_first_death_time(self):
        row = _unverified_row(is_live=False, needs_confirmation=False, went_dead_at=DEAD)
        row = P.apply_verifications([row], [_verification("closed")], NOW, config=RESEARCH)[0]
        self.assertEqual(row["lifecycle_at"], DEAD)

    def test_verified_open_past_deadline_is_not_revived(self):
        row = P.apply_verifications([_unverified_row()], [_verification("open", deadline="2026-11-01",
                                    official_evidence=dict(EVIDENCE, deadline=EVIDENCE["status"]))],
                                    NOW, config=RESEARCH)[0]
        self.assertNotEqual(L.infer(row), L.OPEN)

    def test_expired_verification_needs_confirmation(self):
        row = P.apply_verifications([_unverified_row(is_live=True, needs_confirmation=None)],
                                    [_verification("open", recheck_after="2026-11-01")], NOW, config=RESEARCH)[0]
        self.assertEqual(L.infer(row), L.RECHECK_DUE)
        self.assertEqual(row["verification_flag"], "verification_expired")

    def test_hackathon_verified_open_clears_stale_flag(self):
        row = {"record_type": "hackathon", "hackathon_id": "https://o.test/", "programme_id": "v1",
               "official_url": "https://o.test/", "is_live": False, "needs_confirmation": True}
        row = H.apply_verifications([lake(row)], [_verification("open")], NOW)[0]
        self.assertEqual(L.infer(row), L.OPEN)


class ExpiredVerificationInPostprocessTest(unittest.TestCase):
    """Category _postprocess put an expired verification's 'open' back and served it."""

    def _check(self, module, config, pid):
        seed = module.SOURCE_BY_ID[pid]
        row = {"record_type": "programme", "category": config.category, "programme_id": pid,
               "official_url": seed["official_url"], "lifecycle": "open"}
        ver = {"programme_id": pid, "programme_status": "open", "official_url": seed["official_url"],
               "official_evidence": {"status": {"quote": "Applications open", "url": seed["official_url"]}},
               "verified_at": "2026-01-01T00:00:00+00:00", "recheck_after": "2026-06-01"}
        out = [r for r in module.apply_verifications([row], [ver], NOW) if r.get("programme_id") == pid][0]
        self.assertEqual(L.infer(out), L.RECHECK_DUE, module.__name__)
        self.assertEqual(out["verification_flag"], "verification_expired")

    def test_startup_founder(self):
        from categories.startup_founder import programmes as m
        self._check(m, m.STARTUP_FOUNDER_CONFIG, next(iter(m.SOURCE_BY_ID)))

    def test_community(self):
        from categories.community import programmes as m
        self._check(m, m.COMMUNITY_CONFIG, next(iter(m.SOURCE_BY_ID)))

    def test_fellowship(self):
        from categories.fellowships import fellowships as m
        self._check(m, m.FELLOWSHIP_CONFIG, next(iter(m.SOURCE_BY_ID)))


def _prog(**kw):
    r = {"record_type": "programme", "category": "fellowship", "programme_id": "f1",
         "programme_name": "Test Fellowship", "organizer": "Test Foundation",
         "official_url": "https://test.org/f", "application_url": "https://test.org/apply",
         "is_live": True, "last_checked_at": "2026-11-12T08:00:00+00:00"}
    r.update(kw)
    return lake(r)


class WithheldRowsNeverServedTest(unittest.TestCase):
    """Bug 3: source_removed / duplicate_category rows with a pending flag were served."""

    def test_every_withheld_reason_with_any_flags(self):
        for reason in sorted(L.NOT_SERVED_HIDDEN):
            for flags in ({"is_live": False, "needs_confirmation": True}, {"is_live": True}):
                row = _prog(hidden_reason=reason, **flags)
                self.assertTrue(L.withheld(row))
                self.assertFalse(PS.is_serving(row), (reason, flags))

    def test_liveness_reasons_do_not_withhold(self):
        for reason in L._LIVENESS_HIDDEN + (None,):
            self.assertTrue(PS.is_serving(_prog(hidden_reason=reason)), reason)

    def test_d1_export_drops_withheld_rows(self):
        def served(row):
            return sum(len(v) for v in export_d1.route([row]).values())
        self.assertEqual(served(_prog(lifecycle="open")), 1)
        self.assertEqual(served(_prog(lifecycle="unverified", is_live=False, needs_confirmation=True,
                                      hidden_reason="source_removed")), 0)

    def test_every_hidden_reason_written_is_classified(self):
        """Each constant hidden_reason the engine writes through WITHDRAWN/HIDDEN or a
        direct assignment is either a liveness reason or a never-served reason."""
        found = set()
        for root, dirs, files in os.walk(ENGINE):
            dirs[:] = [d for d in dirs if d not in ("tests", "__pycache__", "node_modules", "data", "render")]
            for name in files:
                if not name.endswith(".py") or name.startswith("test_"):
                    continue
                with open(os.path.join(root, name), encoding="utf-8") as f:
                    tree = ast.parse(f.read())
                for node in ast.walk(tree):
                    if isinstance(node, ast.Call) and getattr(node.func, "attr", "") == "transition" \
                            and len(node.args) >= 2 and getattr(node.args[1], "attr", "") in ("HIDDEN", "WITHDRAWN"):
                        for kw in node.keywords:
                            if kw.arg == "reason" and isinstance(kw.value, ast.Constant):
                                found.add(kw.value.value)
                    if isinstance(node, ast.Assign) and isinstance(node.value, ast.Constant) \
                            and isinstance(node.value.value, str):
                        for t in node.targets:
                            if isinstance(t, ast.Subscript) and isinstance(t.slice, ast.Constant) \
                                    and t.slice.value == "hidden_reason":
                                found.add(node.value.value)
        self.assertTrue(found)
        self.assertEqual(found - L.NOT_SERVED_HIDDEN - set(L._LIVENESS_HIDDEN), set())


class SeenOpenClearsStaleFlagTest(unittest.TestCase):
    def _orphan(self, **kw):
        r = {"record_type": "programme", "category": "grant", "programme_id": "r",
             "official_url": "https://r.test/", "is_live": False, "hidden_reason": "source_removed"}
        r.update(kw)
        return lake(r)

    def test_revive_of_withdrawn_open_row_is_live_without_flag(self):
        row = self._orphan(went_dead_at=DEAD, closed_reason="source_removed", programme_status="open")
        P.retire_orphans("grant", ["https://r.test/"], [row], NOW)
        self.assertEqual(L.infer(row), L.OPEN)
        self.assertIsNone(row["hidden_reason"])
        self.assertFalse(pending(row))

    def test_revive_keeps_unverified_row_unverified(self):
        row = self._orphan(needs_confirmation=True)
        P.retire_orphans("grant", ["https://r.test/"], [row], NOW)
        self.assertEqual(L.infer(row), L.RECHECK_DUE)  # was is_live=True with needs_confirmation=True
        self.assertIsNone(row["hidden_reason"])

    def test_revive_keeps_row_a_read_closed(self):
        row = self._orphan(programme_status="closed", went_dead_at=DEAD, closed_reason="ended")
        P.retire_orphans("grant", ["https://r.test/"], [row], NOW)
        self.assertEqual(L.infer(row), L.CLOSED)

    def test_withdrawn_row_is_relisted_by_a_confirming_read_when_its_seed_is_back(self):
        """retired (source_removed) -> listed: the seed is regenerated, its page is read and shows the programme."""
        url = "https://fellowship.example.org/"
        old = {"record_type": "programme", "category": "community", "programme_id": "c-f", "programme_name": "F Fellowship",
               "official_url": url, "lifecycle": "recheck_due", "lifecycle_reason": "not_confirmed_recently",
               "lifecycle_at": DEAD, "hidden_reason": "source_removed", "last_checked_at": DEAD}
        record = {"record_type": "programme", "category": "community", "programme_id": "c-f", "programme_name": "F Fellowship",
                  "official_url": url, "programme_status": None, "deadline": None, "last_checked_at": NOW,
                  "official_evidence": {"official_page": {"quote": "The F Fellowship is a two-year programme.", "url": url}}}
        L.initial(record, L.LISTED)
        d = tempfile.mkdtemp()
        merged = P.merge_programmes([record], [{"programme_id": "c-f", "official_url": url, "state": "needs_confirmation",
                                                "result": "non_actionable", "checked_at": NOW}],
                                    lake_path=_lake([old]), observations_path=os.path.join(d, "o.json"), now=NOW)
        P.retire_orphans("community", [url], merged, NOW, ["c-f"])
        row = [r for r in merged if r.get("programme_id") == "c-f"][0]
        self.assertEqual(L.state(row), L.LISTED)
        self.assertIsNone(row["hidden_reason"])
        self.assertIsNone(PS.unserved_reason(row))

    def test_withdrawn_row_stays_hidden_while_its_seed_is_gone(self):
        url = "https://fellowship.example.org/"
        row = self._orphan(official_url=url, lifecycle="recheck_due", lifecycle_reason="not_confirmed_recently",
                           lifecycle_at=DEAD)
        P.retire_orphans("grant", ["https://other.test/"], [row, self._orphan(programme_id="k", official_url="https://other.test/",
                                                                               hidden_reason=None)], NOW)
        self.assertEqual(row["hidden_reason"], "source_removed")
        self.assertIsNotNone(PS.unserved_reason(row))

    def _same_page(self, **new):
        old = self._orphan(programme_id="old", hidden_reason=None, is_live=True, programme_status="open")
        return old, self._orphan(**dict(dict(programme_id="new", official_url="http://www.r.test", hidden_reason=None,
                                             is_live=True, programme_status="open"), **new))

    def test_row_whose_page_now_has_another_entry_is_withdrawn_and_stays_so(self):
        old, new = self._same_page()
        others = [self._orphan(programme_id="o%d" % i, official_url="https://o%d.test/" % i, hidden_reason=None) for i in range(2)]
        for _ in range(2):  # the next run must not bring it back
            P.retire_orphans("grant", ["https://r.test/"], [old, new] + others, NOW, ["new", "o0", "o1"])
            self.assertEqual(old["hidden_reason"], "source_removed")
            self.assertIsNone(new["hidden_reason"])

    def test_a_programme_never_disappears_with_nothing_in_its_place(self):
        for state in (dict(hidden_reason="closed_deadline_passed"), dict(programme_status="closed", is_live=False)):
            old, new = self._same_page(**state)
            others = [self._orphan(programme_id="o%d" % i, official_url="https://o%d.test/" % i, hidden_reason=None) for i in range(2)]
            P.retire_orphans("grant", ["https://r.test/"], [old, new] + others, NOW, ["new", "o0", "o1"])
            self.assertIsNone(old["hidden_reason"], state)

    def test_withdrawn_row_does_not_return_when_the_other_entry_closes(self):
        old, new = self._same_page(programme_status="closed", is_live=False)
        old["hidden_reason"] = "source_removed"
        P.retire_orphans("grant", ["https://r.test/"], [old, new], NOW, ["new"])
        self.assertEqual(old["hidden_reason"], "source_removed")

    def test_a_link_met_while_reading_another_programme_keeps_a_row_but_never_revives_one(self):
        def rows(hidden):
            return [self._orphan(hidden_reason=hidden, is_live=True, programme_status="open")] + [
                self._orphan(programme_id="o%d" % i, official_url="https://o%d.test/" % i, hidden_reason=None) for i in range(2)]
        seeds, ids = ["https://o0.test/", "https://o1.test/"], ["o0", "o1"]
        kept, gone = rows(None), rows("source_removed")
        P.retire_orphans("grant", seeds, kept, NOW, ids, ["https://r.test/"])
        P.retire_orphans("grant", seeds, gone, NOW, ids, ["https://r.test/"])
        self.assertEqual((kept[0]["hidden_reason"], gone[0]["hidden_reason"]), (None, "source_removed"))

    def test_a_page_a_review_rejected_goes_whatever_it_links_to(self):
        row = self._orphan(hidden_reason=None, is_live=True, programme_status="open", official_evidence={"p": {"quote": "q", "url": "https://o0.test/"}})
        others = [self._orphan(programme_id="o%d" % i, official_url="https://o%d.test/" % i, hidden_reason=None) for i in range(2)]
        seeds, ids = ["https://o0.test/", "https://o1.test/"], ["o0", "o1"]
        P.retire_orphans("grant", seeds, [row] + others, NOW, ids)
        self.assertIsNone(row["hidden_reason"])
        P.retire_orphans("grant", seeds, [row] + others, NOW, ids, rejected_urls=["https://r.test/", "https://o0.test/"])
        self.assertEqual(row["hidden_reason"], "source_removed")
        self.assertIsNone(others[0]["hidden_reason"])  # its own entry is a current source

    def test_two_current_entries_of_one_page_both_stay(self):
        old, new = self._same_page()
        P.retire_orphans("grant", ["https://r.test/"], [old, new], NOW, ["old", "new"])
        self.assertEqual((old["hidden_reason"], new["hidden_reason"]), (None, None))

    def test_row_is_kept_while_the_other_entry_is_hidden_as_its_copy(self):
        old, new = self._same_page(hidden_reason="duplicate_same_category")
        P.retire_orphans("grant", ["https://r.test/"], [old, new], NOW, ["new"])
        self.assertIsNone(old["hidden_reason"])

    def test_merge_programmes_reread_live_row_clears_stale_flag(self):
        old = {"record_type": "programme", "programme_id": "p1", "official_url": "https://p.test/",
               "is_live": True, "needs_confirmation": True, "programme_status": "open"}
        record = {"record_type": "programme", "programme_id": "p1", "official_url": "https://p.test/",
                  "programme_status": "open"}
        d = tempfile.mkdtemp()
        merged = P.merge_programmes([record], [], lake_path=_lake([old]),
                                    observations_path=os.path.join(d, "o.json"), now=NOW)
        row = [r for r in merged if r.get("programme_id") == "p1"][0]
        self.assertIs(live(row), True)
        self.assertFalse(pending(row))


if __name__ == "__main__":
    unittest.main()
