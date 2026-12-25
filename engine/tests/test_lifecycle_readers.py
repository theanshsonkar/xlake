"""Readers decide liveness through core.lifecycle, over one stored field.

Three guards:

* ``ProjectionIdentityTest``: a varied set of pre-phase-4 lake rows (every record
  type x every legacy flag combination, with and without a stored ``lifecycle``) is
  read through ``lifecycle.migrate_rows`` and projected through ``is_serving``,
  ``map_row`` (Supabase), ``rowshape.to_standard``, ``export_d1.route`` (D1) and
  ``build_serving``. The expected output was generated from the code before the
  reader migration (step 3) and is stored in
  ``tests/fixtures/lifecycle_projection_golden.json``; the outputs equal it except
  for the explicitly listed phase-4 changes (``expected_projection``).
* ``StoredLifecycleConsistencyTest``: after every writer path (initial, transition,
  not_reconfirmed, close, merge, reconcile) a row holds one consistent stored state
  and no legacy key.
* ``ReaderArchitectureTest``: outside core/lifecycle.py no module reads a liveness
  field (the legacy flags or the stored lifecycle fields) directly.
"""
import ast
import contextlib
import copy
import io
import json
import os
import sys
import unittest
from datetime import date
from typing import Dict, List, Optional, Tuple

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from core import lifecycle  # noqa: E402
from pipeline import export_d1, rowshape  # noqa: E402
from pipeline import publish_supabase as ps  # noqa: E402

ENGINE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
GOLDEN = os.path.join(ENGINE, "tests", "fixtures", "lifecycle_projection_golden.json")

# Dates far from "today" so the stored expectation does not drift with the clock.
PAST, FUTURE = "2020-03-01", "2099-03-01"
CHECKED = "2026-11-12T10:00:00+00:00"

# (name, flags) for every liveness representation a reader can meet.
FLAG_VARIANTS: Tuple[Tuple[str, Dict], ...] = (
    ("live", {"is_live": True}),
    ("live_stale_nc", {"is_live": True, "needs_confirmation": True}),
    ("live_nc_false", {"is_live": True, "needs_confirmation": False}),
    ("unverified", {"is_live": False, "needs_confirmation": True,
                    "liveness_reason": "not_reconfirmed"}),
    ("unverified_no_is_live", {"needs_confirmation": True}),
    ("closed", {"is_live": False, "needs_confirmation": False, "went_dead_at": "2026-10-01T00:00:00+00:00",
                "closed_reason": "ended_or_removed", "closed_at": "2026-10-01T00:00:00+00:00"}),
    ("closed_no_nc", {"is_live": False}),
    ("is_live_none", {"is_live": None}),
    ("no_flags", {}),
    ("nc_false_only", {"needs_confirmation": False}),
)


def _job(i, **kw):
    r = {"platform": "greenhouse", "token": "acme", "job_id": str(i), "title": "Software Engineer",
         "company_name": "Acme", "url": "https://boards.greenhouse.io/acme/jobs/%d" % i,
         "last_seen": CHECKED, "location": "Bengaluru", "location_bucket": "india_located",
         "workplace": "hybrid", "posted_at": "2026-11-01T10:00:00Z", "surfaced": True,
         "description": "Build things."}
    r.update(kw)
    return r


def _internship(i, **kw):
    return _job(i, is_internship=True, title="Software Engineering Intern", level="intern", **kw)


def _prog(i, **kw):
    r = {"record_type": "programme", "category": "fellowship", "programme_id": "f%d" % i,
         "programme_name": "Test Fellowship %d" % i, "organizer": "Test Foundation",
         "official_url": "https://test%d.org/f" % i, "application_url": "https://test%d.org/apply" % i,
         "deadline": FUTURE, "programme_status": "open", "last_checked_at": CHECKED,
         "levels": ["undergraduate"], "funding": "$100,000 stipend", "location": "Berlin, Germany",
         "summary": "A funded fellowship for undergraduate researchers.",
         "official_evidence": {"programme_status": {"quote": "Applications open until 1 March 2099",
                                                    "url": "https://test%d.org/f" % i}}}
    r.update(kw)
    return r


def _hack(i, **kw):
    r = {"record_type": "hackathon", "category": "hackathons", "hackathon_id": "h%d" % i,
         "title": "Hack It %d" % i, "organizer": "Some University",
         "official_url": "https://hack%d.example/" % i, "registration_deadline": FUTURE + "T00:00:00Z",
         "is_online": True, "status": "open", "source": "devpost", "last_checked_at": CHECKED,
         "official_evidence": {"source": "devpost", "submission_period_dates": "Jul 16 - Mar 1"}}
    r.update(kw)
    return r


def _contrib(i, **kw):
    r = {"record_type": "contribution", "category": "open-source", "contribution_id": "c%d" % i,
         "title": "Fix parser bug %d" % i, "repo": "a/b", "organizer": "a/b",
         "official_url": "https://github.com/a/b/issues/%d" % i, "language": "Python",
         "created_at": "2026-10-29T10:03:48Z", "updated_at": "2026-11-10T10:00:00Z", "last_seen": CHECKED,
         "official_evidence": {"title": {"quote": "Fix parser bug %d" % i,
                                         "url": "https://github.com/a/b/issues/%d" % i}}}
    r.update(kw)
    return r


BUILDERS = (("job", _job), ("internship", _internship), ("programme", _prog),
            ("hackathon", _hack), ("contribution", _contrib))


def legacy_infer(r: Dict) -> str:
    """lifecycle.infer before phase 4 (from the legacy flags, no ``today``): the
    golden rows were built with it, so they stay byte-identical."""
    if r.get("needs_confirmation") is True and r.get("is_live") is not True:
        return lifecycle.UNVERIFIED
    if r.get("is_live", True) is True:
        if r.get("programme_status") == "upcoming" or r.get("status") == "upcoming":
            return lifecycle.UPCOMING
        return lifecycle.OPEN
    return lifecycle.CLOSED


def projection_rows() -> List[Dict]:
    """Deterministic, varied pre-phase-4 lake rows (the same list every call)."""
    rows: List[Dict] = []
    i = 0
    for kind, build in BUILDERS:
        for name, flags in FLAG_VARIANTS:
            for stored in ("absent", "inferred", "upcoming"):
                i += 1
                r = build(i, **flags)
                r["_case"] = "%s/%s/lifecycle=%s" % (kind, name, stored)
                if stored == "inferred":
                    r["lifecycle"] = legacy_infer(r)
                elif stored == "upcoming":
                    # A stored state that differs from infer() only in open vs upcoming
                    # (a reconcile that saw a quote-dated future opening).
                    s = legacy_infer(r)
                    if s not in (lifecycle.OPEN, lifecycle.UPCOMING):
                        continue
                    r["lifecycle"] = lifecycle.UPCOMING if s == lifecycle.OPEN else lifecycle.OPEN
                rows.append(r)
    # Serving rules that interact with liveness.
    extras = [
        _prog(0, is_live=True, deadline=PAST),
        _prog(0, is_live=False, needs_confirmation=True, deadline=PAST),
        _prog(0, is_live=True, programme_status="upcoming", deadline=None),
        _prog(0, is_live=True, programme_status="closed", deadline=PAST),
        _prog(0, is_live=True, hidden_reason="duplicate_category"),
        _prog(0, is_live=True, hidden_reason="closed_deadline_passed"),
        _prog(0, is_live=True, opening_date=FUTURE, opens_quote_dated=True, deadline=None),
        _prog(0, is_live=True, application_url="https://unstop.com/p/x", official_url="https://unstop.com/p/x"),
        _prog(0, needs_confirmation=True, programme_status=None, deadline=None),
        _job(0, is_live=True, level="senior"),
        _job(0, is_live=True, is_duplicate=True),
        _job(0, is_live=True, deadline=PAST),
        _hack(0, is_live=True, registration_deadline=PAST),
        _hack(0, is_live=True, status="upcoming", registration_opens=FUTURE),
        _contrib(0, is_live=False, needs_confirmation=True, liveness_reason="stale_activity"),
    ]
    for n, r in enumerate(extras):
        i += 1
        key = {"programme": "programme_id", "hackathon": "hackathon_id",
               "contribution": "contribution_id"}.get(r.get("record_type"))
        if key:
            r[key] = "%s-x%d" % (r[key], i)
        else:
            r["url"] = r["url"] + "-x%d" % i
        r["_case"] = "extra/%d" % n
        rows.append(r)
    return rows


def _quiet(fn, *a, **kw):
    with contextlib.redirect_stdout(io.StringIO()):
        return fn(*a, **kw)


def project(rows: List[Dict]) -> Dict:
    """Every serving projection of ``rows`` as plain JSON values. The rows are the
    pre-phase-4 lake shape, so they enter through ``lifecycle.migrate_rows`` as one
    lake file does."""
    rows = lifecycle.migrate_rows(copy.deepcopy(rows))
    per_row = {}
    for r in rows:
        clean = {k: v for k, v in r.items() if k != "_case"}
        per_row[r["_case"]] = {
            "is_serving": ps.is_serving(dict(clean)),
            "map_row": json.dumps(ps.map_row(dict(clean)), sort_keys=False, default=str),
            "to_standard": json.dumps(rowshape.to_standard(dict(clean)), sort_keys=False, default=str),
        }
    clean_rows = [{k: v for k, v in r.items() if k != "_case"} for r in rows]
    report: Dict = {}
    routed = _quiet(export_d1.route, [dict(r) for r in clean_rows], report)
    dropped: Dict = {}
    served = _quiet(ps.build_serving, [dict(r) for r in clean_rows], None, (), dropped)
    return {
        "rows": per_row,
        "d1_route": json.dumps(routed, sort_keys=True, default=str),
        "d1_report": json.dumps({k: dict(v) for k, v in report.items()}, sort_keys=True),
        "supabase_build_serving": json.dumps(served, sort_keys=False, default=str),
        "supabase_dropped": json.dumps(dropped, sort_keys=True),
    }


# Phase 4 (single lifecycle field): the ONLY projection outputs that differ from the
# stored pre-phase-4 golden. Whether each row is served is unchanged.
#  * PENDING_ON_LIVE: is_live=True with a stale needs_confirmation=True. The legacy
#    readers already said "open" (state() and servable()); only the copied Supabase
#    needs_confirmation column was True. It is now derived from the state: False.
#  * NO_VERDICT_STAMPED: no flag verdict, but the old finalize stamped
#    lifecycle="upcoming" on the row. Never served before or after; the stamp is
#    dropped as "no verdict", so its (unserved) standard status reads "open".
PENDING_ON_LIVE = "/live_stale_nc/"
NO_VERDICT_STAMPED = ("/no_flags/lifecycle=upcoming", "/nc_false_only/lifecycle=upcoming")


def _patched(payload: str, **changes) -> str:
    d = json.loads(payload)
    d.update(changes)
    return json.dumps(d, sort_keys=False, default=str)


# Row shape v2, additive (2026-12-09): ``eligibility`` gains the applicant-country
# verdict (``core.applicant_countries``) right after ``countries``. No fixture row carries
# a citizenship quote, so every row reads ``unknown``; nothing else changes.
APPLICANT_DEFAULTS = (("countries_mode", "unknown"), ("countries_except", []),
                      ("country_groups", []), ("countries_proof", None))


def _with_applicants(elig: Dict) -> Dict:
    out: Dict = {}
    for k, v in elig.items():
        out[k] = v
        if k == "countries":
            out.update(APPLICANT_DEFAULTS)
    return out


# Programme logos (2026-12-13): a programme with no usable logo (none stored, a share banner or an
# aggregator's) shows its organiser site's icon; jobs and internships keep their own rule.
JOB_TYPES = ("job", "internship")


def _with_site_icon(rec: Dict) -> None:
    if rec.get("type") not in JOB_TYPES and not rec.get("logo"):
        rec["logo"] = rowshape.programme_logo({}, rec.get("url"))


# Role facts (core.roles) of the fixture posting: "Software Engineer" in Bengaluru, an
# internship's level is its seniority "intern" (the eligibility level mirrors it).
FIXTURE_ROLE = {"family": "sde_general", "city": "Bengaluru"}


def _with_role_facts(rec: Dict, as_json: bool = False) -> Dict:
    """Insert family/city after workplace (None outside jobs); an internship gains level ["intern"]."""
    job = rec.get("type") in JOB_TYPES
    out: Dict = {}
    for k, v in rec.items():
        out[k] = v
        if k == "workplace":
            out.update({c: (FIXTURE_ROLE[c] if job else None) for c in FIXTURE_ROLE})
    if rec.get("type") == "internship":
        out["level"] = export_d1._json(["intern"]) if as_json else ["intern"]
        el = json.loads(out["eligibility"]) if as_json else out["eligibility"]
        el["level"] = ["intern"]
        out["eligibility"] = export_d1._json(el) if as_json else el
    return out


def _fixture_tech(rec: Dict) -> Optional[int]:
    """The ``tech`` column of a fixture record (core.tech_field): hackathons are tech by nature, these
    programme fixtures ("Test Fellowship 0") name no tech word, postings carry none."""
    if str(rec["id"]).startswith("job:") or rec["type"] == "open_source" and not str(rec["id"]).startswith("programme:"):
        return None
    return 1 if rec["type"] in ("hackathon", "open_source") else 0


def _split_unverified(rec: Dict, row: Dict) -> Dict:
    """The listed / recheck_due split (2026-12-18): a stored ``unverified`` status becomes the
    migrated row's state, and the two served columns follow the row (``last_confirmed``,
    ``recheck_reason``; core.lifecycle). These fixture rows were last confirmed on CHECKED,
    long before the clock, so every pending one is recheck_due, not_confirmed_recently."""
    if rec.get("status") == lifecycle.UNVERIFIED:
        rec["status"] = lifecycle.state(row)
        assert rec["status"] == lifecycle.RECHECK_DUE, rec["status"]
    rec["last_confirmed"] = lifecycle.last_confirmed(row)
    rec["recheck_reason"] = lifecycle.recheck_reason(row)
    return rec


def _with_audience(rec: Dict, row: Dict, as_json: bool = False) -> Dict:
    """The audience columns (2026-12-19) of a stored record: set on programme and hackathon rows, null otherwise.
    Appended last, as ``to_standard`` and ``export_d1.COLUMNS`` list them. A programme or hackathon ``level`` is
    the one its words prove (``core.level_proof``): these fixtures' stored levels have none."""
    from pipeline import rowshape
    record_type = ps.record_type(row)
    if record_type not in ("programme", "hackathon"):
        rec.update(rowshape.audience_fields(row, record_type, rec.get("title")))
        return rec
    fields = rowshape.prove_level(row, record_type, rec.get("title"), rowshape._level_of(row.get("levels")))
    level = fields.pop("level")
    elig = json.loads(rec["eligibility"]) if as_json else rec["eligibility"]
    elig["level"] = level
    rec["level"] = export_d1._json(level) if as_json else level
    rec["eligibility"] = export_d1._json(elig) if as_json else elig
    rec.update(fields)
    return rec


def _with_proven_deadline(out: Dict, key: str = "") -> Dict:
    """A programme's deadline no quote writes is not served (the fixtures' past date), and a hackathon's date
    text is quoted as the source's own labelled field (kind source_fields)."""
    if out.get("type") in ("job", "internship"):
        return out
    quoted = (out.get("proof_quote") if key else (out.get("proof") or {}).get("quote")) or ""
    if out.get("deadline") == PAST and "2099" in quoted:
        out["deadline"] = None
    labelled = "Submission period: Jul 16 - Mar 1"
    if key and out.get("proof_quote") == "Jul 16 - Mar 1":
        out.update(proof_quote=labelled, proof_kind="source_fields")
    elif not key and (out.get("proof") or {}).get("quote") == "Jul 16 - Mar 1":
        out["proof"].update(quote=labelled, kind="source_fields")
    return out


def upgrade_golden(golden: Dict) -> Dict:
    """The stored golden with the additive eligibility keys of row shape v2, site-icon logos,
    the role facts of jobs and internships, the D1 ``topics`` column (none of these
    fixture rows holds eligibility text, a description or themes, so it is null), ``tech``,
    the D1 ``scope`` column (2026-12-20; no fixture row is limited to one institution: null),
    ``pay`` (no fixture posting states it: null), ``company_tags`` (no fixture company is labelled)
    and the listed / recheck_due split (``_split_unverified``)."""
    g = copy.deepcopy(golden)
    migrated = lifecycle.migrate_rows(copy.deepcopy(projection_rows()))
    by_case = {r["_case"]: r for r in migrated}
    by_id: Dict = {}
    for r in migrated:
        by_id.setdefault(ps.stable_id(r), r)
    for case, out in g["rows"].items():
        std = json.loads(out["to_standard"])
        std["eligibility"] = _with_applicants(std["eligibility"])
        _with_site_icon(std)
        std = _with_audience(_split_unverified(_with_role_facts(std), by_case[case]), by_case[case])
        out["to_standard"] = json.dumps(_with_proven_deadline(std), sort_keys=False, default=str)
    routed = json.loads(g["d1_route"])
    for name, records in routed.items():
        for i, rec in enumerate(records):
            rec["eligibility"] = export_d1._json(_with_applicants(json.loads(rec["eligibility"])))
            _with_site_icon(rec)
            records[i] = _with_audience(_split_unverified(dict(_with_role_facts(rec, as_json=True), topics=None,
                                                               tech=_fixture_tech(rec), scope=None, pay=None,
                                                               company_tags=None),
                                                          by_id[rec["id"]]),
                                        by_id[rec["id"]], as_json=True)
            _with_proven_deadline(records[i], "d1")
    g["d1_route"] = json.dumps(routed, sort_keys=True, default=str)
    report = json.loads(g["d1_report"])
    for name, records in routed.items():
        if name in report and any(rec["tech"] is not None for rec in records):
            report[name]["served_tech"] = sum(1 for rec in records if rec["tech"] == 1)
    g["d1_report"] = json.dumps(report, sort_keys=True, default=str)
    return g


def expected_projection(golden: Dict) -> Dict:
    """The stored golden with the listed phase-4 changes applied."""
    want = copy.deepcopy(golden)
    pending_ids = set()
    raw = {r["_case"]: r for r in projection_rows()}
    for case, out in want["rows"].items():
        if PENDING_ON_LIVE in case:
            out["map_row"] = _patched(out["map_row"], needs_confirmation=False)
            pending_ids.add(ps.stable_id(raw[case]))
        if case.endswith(NO_VERDICT_STAMPED):
            assert not out["is_serving"], case
            out["to_standard"] = _patched(out["to_standard"], status="open")
    served = json.loads(want["supabase_build_serving"])
    for m in served:
        if m["id"] in pending_ids:
            m["needs_confirmation"] = False
    want["supabase_build_serving"] = json.dumps(served, sort_keys=False, default=str)
    return want


class ProjectionIdentityTest(unittest.TestCase):
    """D1 / Supabase output of pre-phase-4 lake rows, read through migrate, equals the
    stored golden except for the listed changes."""

    @classmethod
    def setUpClass(cls):
        with open(GOLDEN, encoding="utf-8") as handle:
            cls.golden = upgrade_golden(json.load(handle))
        cls.want = expected_projection(cls.golden)
        cls.actual = project(projection_rows())

    def test_fixture_is_varied(self):
        cases = self.golden["rows"]
        self.assertGreater(len(cases), 100)
        served = sum(1 for v in cases.values() if v["is_serving"])
        self.assertTrue(20 < served < len(cases) - 20, served)

    def test_changed_cases_are_exactly_the_listed_shapes(self):
        changed = sorted(c for c in self.golden["rows"] if self.golden["rows"][c] != self.want["rows"][c])
        self.assertEqual(len(changed), 25, changed)  # 15 pending-on-live + 10 no-verdict stamps
        for c in changed:
            self.assertEqual(self.golden["rows"][c]["is_serving"], self.want["rows"][c]["is_serving"], c)

    def test_per_row_projections(self):
        self.assertEqual(sorted(self.actual["rows"]), sorted(self.want["rows"]))
        for case, want in self.want["rows"].items():
            self.assertEqual(self.actual["rows"][case], want, case)

    def test_d1_route_identical(self):
        self.assertEqual(self.actual["d1_route"], self.golden["d1_route"])
        self.assertEqual(self.actual["d1_report"], self.golden["d1_report"])

    def test_supabase_build_serving(self):
        self.assertEqual(self.actual["supabase_build_serving"], self.want["supabase_build_serving"])
        self.assertEqual(self.actual["supabase_dropped"], self.golden["supabase_dropped"])

    def test_migrated_rows_carry_no_legacy_key(self):
        for r in lifecycle.migrate_rows(copy.deepcopy(projection_rows())):
            self.assertFalse(LEGACY_KEYS & set(r), r["_case"])


# --- Stored lifecycle consistency -------------------------------------------

NOW = "2026-11-14T00:00:00+00:00"
TODAY = date(2026, 11, 14)


def _consistent(test, row, where, today=None):
    """The stored state is the single source: state() returns it, infer() agrees
    (with the writer's ``today``), no legacy key is written, and the metadata is
    present (lifecycle_at always; lifecycle_reason never on a live row)."""
    test.assertIn(row.get("lifecycle"), lifecycle.STATES, where)
    test.assertEqual(row["lifecycle"], lifecycle.infer(row, today), where)
    test.assertEqual(lifecycle.state(row), row["lifecycle"], where)
    test.assertIn("lifecycle_at", row, where)
    if row["lifecycle"] in lifecycle.LIVE_STATES:
        test.assertNotIn("lifecycle_reason", row, where)
    test.assertFalse(LEGACY_KEYS & set(row), where)


def _golden_records() -> List[Dict]:
    """Parse records pinned by the golden snapshot (the shape parse_programme emits)."""
    path = os.path.join(ENGINE, "tests", "fixtures", "opportunity_text_golden.json")
    with open(path, encoding="utf-8") as handle:
        snap = json.load(handle)
    return [v["record"] for v in snap["parse_programme"].values() if v.get("record")]


class StoredLifecycleConsistencyTest(unittest.TestCase):
    """Every writer path leaves one consistent stored state, so readers can trust it."""

    def _rows(self):
        rows = [{k: v for k, v in r.items() if k != "_case"}
                for r in lifecycle.migrate_rows(copy.deepcopy(projection_rows()))]
        return rows + _golden_records()

    def test_golden_parse_records(self):
        records = _golden_records()
        self.assertGreater(len(records), 20)
        for r in records:
            self.assertFalse(LEGACY_KEYS & set(r), r.get("programme_id"))
            if "lifecycle" in r:  # stamped by initial(); unstamped ones have no verdict
                _consistent(self, r, r.get("programme_id"))

    def test_initial(self):
        for st in lifecycle.STATES:
            for r in self._rows():
                r = dict(r)
                if st == lifecycle.UPCOMING:
                    r["programme_status"] = "upcoming"
                lifecycle.initial(r, st)
                _consistent(self, r, (st, r.get("programme_id")))

    def test_every_transition(self):
        for event in lifecycle.EVENTS:
            for before in self._rows():
                r = dict(before)
                try:
                    lifecycle.transition(r, event, NOW, reason="test_reason", today=TODAY)
                except lifecycle.InvalidTransition:
                    continue
                if event == lifecycle.READ_FAILED:
                    self.assertEqual(r, before)  # a no-op writes nothing
                    continue
                _consistent(self, r, (event, r.get("programme_id") or r.get("url")), TODAY)

    def test_close_and_not_reconfirmed(self):
        for r in self._rows():
            for fn in (lambda x: lifecycle.close(x, NOW, "ended_or_removed"),
                       lambda x: lifecycle.close(x, NOW, "deadline_passed"),
                       lambda x: lifecycle.not_reconfirmed(x, NOW)):
                x = dict(r)
                try:
                    fn(x)
                except lifecycle.InvalidTransition:  # upcoming rows have no deadline to pass
                    self.assertEqual(lifecycle.infer(x), lifecycle.UPCOMING)
                    continue
                if "lifecycle" in x:
                    _consistent(self, x, x.get("programme_id"))
                else:  # not_reconfirmed on a closed row is READ_FAILED: nothing written
                    self.assertEqual(lifecycle.infer(x), lifecycle.CLOSED)

    def test_merge_programmes_then_reconcile(self):
        """The collector write path: golden parse records merged into a pre-phase-4
        lake file that holds rows in every legacy state, then finalize's reconcile."""
        import tempfile
        from categories import programme_core as pc
        records = []
        for n, r in enumerate(_golden_records()):
            r = dict(r)
            r["programme_id"] = "%s-%d" % (r["programme_id"], n)
            records.append(r)
        lake = []
        for n, r in enumerate(records[::2]):
            old = lifecycle.without_state(r)
            old.update(FLAG_VARIANTS[n % len(FLAG_VARIANTS)][1])
            if n % 3 == 0:
                old["lifecycle"] = legacy_infer(old)
            lake.append(old)
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "lake.json")
            with open(path, "w", encoding="utf-8") as handle:
                json.dump(lake, handle)
            merged = _quiet(pc.merge_programmes, records, [], path, os.path.join(tmp, "obs.json"), NOW)
        self.assertEqual(len(merged), len(records))
        # A row the merge left untouched (an uncertain read never overturns a confirmed
        # row) keeps what migrate gave it; every row carries no legacy key.
        stamped = [r for r in merged if "lifecycle" in r]
        self.assertGreater(len(stamped), len(merged) // 2)
        for r in stamped:
            _consistent(self, r, r.get("programme_id"))
        for r in merged:
            self.assertFalse(LEGACY_KEYS & set(r), r.get("programme_id"))
            self.assertNotIn("status_dated", r, r.get("programme_id"))
        lifecycle.reconcile(merged, TODAY, NOW)
        for r in merged:
            if "lifecycle" in r:
                _consistent(self, r, r.get("programme_id"), TODAY)

    def test_reconcile(self):
        rows = [dict(r) for r in self._rows()]
        lifecycle.reconcile(rows, TODAY, NOW)
        for r in rows:
            if "lifecycle" in r:
                _consistent(self, r, r.get("programme_id") or r.get("url"), TODAY)
            else:
                self.assertTrue(lifecycle.is_live_state(r))  # no verdict, not closed by a deadline
                self.assertFalse(lifecycle.servable(r))


class ReaderApiTest(unittest.TestCase):
    """The reader API over the single stored field."""

    def test_servable_is_the_legacy_serving_rule_after_migrate(self):
        for r in projection_rows():
            legacy = r.get("is_live") is True or r.get("needs_confirmation") is True
            self.assertEqual(lifecycle.servable(lifecycle.migrate_rows([r, {"is_live": True}])[0]),
                             legacy, r["_case"])

    def test_state_is_the_stored_field(self):
        self.assertEqual(lifecycle.state({"lifecycle": "upcoming"}), "upcoming")
        self.assertEqual(lifecycle.state({"lifecycle": "closed"}), "closed")
        self.assertEqual(lifecycle.state({}), "open")  # no verdict: live by default
        self.assertEqual(lifecycle.state({"programme_status": "upcoming"}), "upcoming")
        self.assertEqual(lifecycle.state({"lifecycle": "bogus"}), "open")

    def test_predicates(self):
        live, unv, closed = {"lifecycle": "open"}, {"lifecycle": "unverified"}, {"lifecycle": "closed"}
        self.assertEqual([lifecycle.is_live_state(r) for r in (live, unv, closed, {})], [True, False, False, True])
        self.assertEqual([lifecycle.is_unverified(r) for r in (live, unv, closed)], [False, True, False])
        self.assertEqual([lifecycle.is_closed(r) for r in (live, unv, closed)], [False, False, True])
        self.assertEqual([lifecycle.is_active(r) for r in (live, unv, closed, {})], [True, True, False, True])
        self.assertEqual([lifecycle.servable(r) for r in (live, unv, closed, {})], [True, True, False, False])
        self.assertEqual([lifecycle.pending_confirmation(r) for r in (live, unv, closed, {})],
                         [False, True, False, False])
        self.assertEqual([lifecycle.has_verdict(r) for r in ({}, live, closed)], [False, True, True])
        self.assertEqual(lifecycle.reason({"lifecycle": "closed", "lifecycle_reason": "x"}), "x")

    def test_legacy_columns(self):
        cols = lifecycle.legacy_columns
        self.assertEqual(cols({}), (False, False))  # no verdict
        self.assertEqual(cols({"lifecycle": "open"}), (True, False))
        self.assertEqual(cols({"lifecycle": "upcoming"}), (True, False))
        self.assertEqual(cols({"lifecycle": "unverified"}), (False, True))
        self.assertEqual(cols({"lifecycle": "closed"}), (False, False))
        self.assertEqual(lifecycle.RETIRED_COLUMNS, {"is_live": False, "needs_confirmation": False})

    def test_without_state_keeps_state_out(self):
        rec = {"a": 1, "lifecycle": "open", "lifecycle_at": NOW, "lifecycle_reason": "x", "status_dated": False}
        self.assertEqual(lifecycle.without_state(rec), {"a": 1})


# --- Reader architecture guard -----------------------------------------------

LEGACY_KEYS = frozenset({"is_live", "needs_confirmation", "went_dead_at", "liveness_reason",
                         "closed_reason", "closed_at"})
READ_FLAGS = LEGACY_KEYS | {"lifecycle", "lifecycle_at", "lifecycle_reason", "lifecycle_basis"}
OWNER = "core/lifecycle.py"
SKIP_DIRS = {"tests", "__pycache__", "node_modules", "data", "render", ".git"}

# "path::function" -> why it may read a liveness field directly. Empty since phase 4:
# the Supabase columns come from lifecycle.legacy_columns / is_pending_projection.
READER_ALLOWLIST: Dict[str, str] = {}
# Inside core/lifecycle.py, the functions that may read a legacy key: the migration
# and the legacy Supabase projections (payload columns, not lake rows).
OWNER_LEGACY_READERS = frozenset({"_legacy_state", "migrate", "is_pending_projection"})


def flag_reads(source: str) -> List[Tuple[str, int, str]]:
    """[(function, line, flag)] for every read of a liveness field (READ_FLAGS):
    ``x.get(flag)``, ``x[flag]`` in an expression, ``flag in x`` / ``flag not in x``."""
    tree = ast.parse(source)
    out: List[Tuple[str, int, str]] = []

    def const(node):
        return node.value if isinstance(node, ast.Constant) and node.value in READ_FLAGS else ""

    def reads_in(node):
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) \
                and node.func.attr == "get" and node.args and const(node.args[0]):
            yield const(node.args[0])
        elif isinstance(node, ast.Subscript) and isinstance(node.ctx, ast.Load) and const(node.slice):
            yield const(node.slice)
        elif isinstance(node, ast.Compare) and const(node.left) \
                and any(isinstance(op, (ast.In, ast.NotIn)) for op in node.ops):
            yield const(node.left)

    def visit(node, scope):
        for child in ast.iter_child_nodes(node):
            child_scope = scope
            if isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                child_scope = child.name if scope == "<module>" else (
                    "%s.%s" % (scope, child.name) if isinstance(node, ast.ClassDef) else scope)
            for flag in reads_in(child):
                out.append((child_scope, child.lineno, flag))
            visit(child, child_scope)

    visit(tree, "<module>")
    return out


def scan_readers() -> Dict[str, List[Tuple[int, str]]]:
    found: Dict[str, List[Tuple[int, str]]] = {}
    for root, dirs, files in os.walk(ENGINE):
        dirs[:] = sorted(d for d in dirs if d not in SKIP_DIRS)
        for name in sorted(files):
            if not name.endswith(".py") or name.startswith("test_"):
                continue
            path = os.path.join(root, name)
            rel = os.path.relpath(path, ENGINE).replace(os.sep, "/")
            if rel == OWNER:
                continue
            with open(path, encoding="utf-8") as handle:
                source = handle.read()
            for func, line, flag in flag_reads(source):
                found.setdefault("%s::%s" % (rel, func), []).append((line, flag))
    return found


class ReaderArchitectureTest(unittest.TestCase):
    def test_only_lifecycle_reads_liveness_flags(self):
        new = {k: v for k, v in scan_readers().items() if k not in READER_ALLOWLIST}
        self.assertFalse(new, "decide liveness with core.lifecycle (state, is_live_state, "
                              "is_unverified, is_closed, is_active, servable, pending_confirmation), "
                              "not by reading the flags: {}".format(new))

    def test_inside_lifecycle_only_migrate_reads_legacy_keys(self):
        with open(os.path.join(ENGINE, OWNER), encoding="utf-8") as handle:
            reads = flag_reads(handle.read())
        bad = sorted({(f, flag) for f, _, flag in reads
                      if flag in LEGACY_KEYS and f not in OWNER_LEGACY_READERS})
        self.assertFalse(bad, "only lifecycle.migrate reads the legacy keys on a row: {}".format(bad))

    def test_allowlist_only_shrinks(self):
        found = scan_readers()
        stale = sorted(k for k in READER_ALLOWLIST if k not in found)
        self.assertFalse(stale, "no longer reads flags; remove from READER_ALLOWLIST: {}".format(stale))

    def test_allowlist_entries_have_reasons(self):
        for key, reason in READER_ALLOWLIST.items():
            self.assertIn("::", key)
            self.assertTrue(reason.strip(), key)

    def test_detector(self):
        def flags(src):
            return sorted({f for _, _, f in flag_reads(src)})
        for src, want in {
            "def f(r):\n    return r.get('is_live')\n": ["is_live"],
            "def f(r):\n    return r.get('needs_confirmation', False)\n": ["needs_confirmation"],
            "def f(r):\n    return r['is_live'] is True\n": ["is_live"],
            "def f(r):\n    return 'is_live' not in r\n": ["is_live"],
            "def f(r):\n    r['is_live'] = True\n": [],  # a write (test_lifecycle_writers)
            "def f(r):\n    return r.get('programme_status') == 'needs_confirmation'\n": [],
            "def f(r):\n    return r.get('x') in (None, 'needs_confirmation')\n": [],
            "def f(r):\n    return lifecycle.servable(r)\n": [],
        }.items():
            self.assertEqual(flags(src), want, src)


if __name__ == "__main__":
    unittest.main()
