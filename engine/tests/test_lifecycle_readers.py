"""Step 3 of the status migration: readers decide liveness through core.lifecycle.

Three guards:

* ``ProjectionIdentityTest``: a varied set of lake rows (every record type x every
  flag combination, with and without a stored ``lifecycle``) is projected through
  ``is_serving``, ``map_row`` (Supabase), ``rowshape.to_standard``,
  ``export_d1.route`` (D1) and ``build_serving``. The expected output was generated
  from the code BEFORE readers moved to ``lifecycle.state`` and is stored in
  ``tests/fixtures/lifecycle_projection_golden.json``: serving payloads stay
  byte-for-byte the same. Regenerate on purpose with XLAKE_REGEN_PROJECTION=1.
* ``StoredLifecycleConsistencyTest``: after every writer path (initial, transition,
  not_reconfirmed, close, reconcile) a row's stored ``lifecycle`` equals
  ``infer(row)``, so readers can trust the field.
* ``ReaderArchitectureTest``: outside core/lifecycle.py and an explicit, shrinking
  allowlist, no module reads ``is_live`` / ``needs_confirmation`` directly.
"""
import ast
import contextlib
import io
import json
import os
import sys
import unittest
from datetime import date
from typing import Dict, List, Tuple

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


def projection_rows() -> List[Dict]:
    """Deterministic, varied lake rows (the same list every call)."""
    rows: List[Dict] = []
    i = 0
    for kind, build in BUILDERS:
        for name, flags in FLAG_VARIANTS:
            for stored in ("absent", "inferred", "upcoming"):
                i += 1
                r = build(i, **flags)
                r["_case"] = "%s/%s/lifecycle=%s" % (kind, name, stored)
                if stored == "inferred":
                    r["lifecycle"] = lifecycle.infer(r)
                elif stored == "upcoming":
                    # A stored state that differs from infer() only in open vs upcoming
                    # (a reconcile that saw a quote-dated future opening).
                    s = lifecycle.infer(r)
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
    """Every serving projection of ``rows`` as plain JSON values."""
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
    routed = _quiet(export_d1.route, [dict(r) for r in clean_rows], date(2026, 11, 14), report)
    dropped: Dict = {}
    served = _quiet(ps.build_serving, [dict(r) for r in clean_rows], None, (), dropped)
    return {
        "rows": per_row,
        "d1_route": json.dumps(routed, sort_keys=True, default=str),
        "d1_report": json.dumps({k: dict(v) for k, v in report.items()}, sort_keys=True),
        "supabase_build_serving": json.dumps(served, sort_keys=False, default=str),
        "supabase_dropped": json.dumps(dropped, sort_keys=True),
    }


class ProjectionIdentityTest(unittest.TestCase):
    """D1 / Supabase output is unchanged by the reader migration."""

    @classmethod
    def setUpClass(cls):
        if os.environ.get("XLAKE_REGEN_PROJECTION") == "1":
            with open(GOLDEN, "w", encoding="utf-8") as handle:
                json.dump(project(projection_rows()), handle, indent=1, sort_keys=True)
                handle.write("\n")
        with open(GOLDEN, encoding="utf-8") as handle:
            cls.golden = json.load(handle)
        cls.actual = project(projection_rows())

    def test_fixture_is_varied(self):
        cases = self.golden["rows"]
        self.assertGreater(len(cases), 100)
        served = sum(1 for v in cases.values() if v["is_serving"])
        self.assertTrue(20 < served < len(cases) - 20, served)

    def test_per_row_projections_identical(self):
        self.assertEqual(sorted(self.actual["rows"]), sorted(self.golden["rows"]))
        for case, want in self.golden["rows"].items():
            self.assertEqual(self.actual["rows"][case], want, case)

    def test_d1_route_identical(self):
        self.assertEqual(self.actual["d1_route"], self.golden["d1_route"])
        self.assertEqual(self.actual["d1_report"], self.golden["d1_report"])

    def test_supabase_build_serving_identical(self):
        self.assertEqual(self.actual["supabase_build_serving"], self.golden["supabase_build_serving"])
        self.assertEqual(self.actual["supabase_dropped"], self.golden["supabase_dropped"])


# --- Stored lifecycle consistency -------------------------------------------

NOW = "2026-11-14T00:00:00+00:00"
TODAY = date(2026, 11, 14)


def _consistent(test, row, where, today=None):
    """Stored lifecycle == infer (with the writer's ``today``), and state() returns it."""
    test.assertIn("lifecycle", row, where)
    test.assertEqual(row["lifecycle"], lifecycle.infer(row, today), where)
    test.assertEqual(lifecycle.state(row), row["lifecycle"], where)
    test.assertEqual(lifecycle.state(row, today), row["lifecycle"], where)


def _golden_records() -> List[Dict]:
    """Parse records pinned by the golden snapshot (the shape parse_programme emits)."""
    path = os.path.join(ENGINE, "tests", "fixtures", "opportunity_text_golden.json")
    with open(path, encoding="utf-8") as handle:
        snap = json.load(handle)
    return [v["record"] for v in snap["parse_programme"].values() if v.get("record")]


class StoredLifecycleConsistencyTest(unittest.TestCase):
    """Every writer path leaves ``lifecycle == infer(row)``, so readers can trust it."""

    def _rows(self):
        rows = [{k: v for k, v in r.items() if k not in ("_case", "lifecycle")}
                for r in projection_rows()]
        return rows + _golden_records()

    def test_golden_parse_records(self):
        records = _golden_records()
        self.assertGreater(len(records), 20)
        for r in records:
            if "lifecycle" in r:  # stamped by initial(); unstamped ones are inferred
                _consistent(self, r, r.get("programme_id"))
            self.assertEqual(lifecycle.state(r), lifecycle.infer(r))

    def test_initial(self):
        for st in lifecycle.STATES:
            for r in self._rows():
                r = dict(r)
                if st == lifecycle.UPCOMING:
                    r["programme_status"] = "upcoming"
                lifecycle.initial(r, st)
                _consistent(self, r, (st, r.get("programme_id")))

    def test_parse_confidence(self):
        for dated in (True, False):
            for r in _golden_records():
                r = dict(r)
                lifecycle.parse_confidence(r, dated)
                self.assertIs(r["needs_confirmation"], not dated)
                if "lifecycle" in r:
                    _consistent(self, r, r.get("programme_id"))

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
        """The collector write path: golden parse records merged into a lake that
        already holds rows in every state, then finalize's reconcile."""
        import tempfile
        from categories import programme_core as pc
        records = []
        for n, r in enumerate(_golden_records()):
            r = dict(r)
            r["programme_id"] = "%s-%d" % (r["programme_id"], n)
            records.append(r)
        lake = []
        for n, r in enumerate(records[::2]):
            old = dict(r)
            old.pop("lifecycle", None)
            old.update(FLAG_VARIANTS[n % len(FLAG_VARIANTS)][1])
            if n % 3 == 0:
                old["lifecycle"] = lifecycle.infer(old)
            lake.append(old)
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "lake.json")
            with open(path, "w", encoding="utf-8") as handle:
                json.dump(lake, handle)
            merged = _quiet(pc.merge_programmes, records, [], path, os.path.join(tmp, "obs.json"), NOW)
        self.assertEqual(len(merged), len(records))
        # A row the merge left untouched (an uncertain read never overturns a confirmed
        # row) keeps what it had; every row a writer touched carries a consistent stamp.
        stamped = [r for r in merged if "lifecycle" in r]
        self.assertGreater(len(stamped), len(merged) // 2)
        for r in stamped:
            _consistent(self, r, r.get("programme_id"))
        for r in merged:
            self.assertEqual(lifecycle.state(r), lifecycle.infer(r), r.get("programme_id"))
        lifecycle.reconcile(merged, TODAY, NOW)
        for r in merged:
            _consistent(self, r, r.get("programme_id"), TODAY)

    def test_reconcile(self):
        rows = [dict(r) for r in self._rows()]
        lifecycle.reconcile(rows, TODAY, NOW)
        for r in rows:
            _consistent(self, r, r.get("programme_id") or r.get("url"), TODAY)


class ReaderApiTest(unittest.TestCase):
    """The reader API matches the legacy flag readings it replaced."""

    def test_servable_is_the_legacy_serving_rule(self):
        for r in projection_rows():
            legacy = r.get("is_live") is True or r.get("needs_confirmation") is True
            self.assertEqual(lifecycle.servable(r), legacy, r["_case"])

    def test_state_prefers_a_consistent_stored_lifecycle(self):
        self.assertEqual(lifecycle.state({"is_live": True, "lifecycle": "upcoming"}), "upcoming")
        self.assertEqual(lifecycle.state({"is_live": True}), "open")
        # A stored state with no flags to contradict it (the step-4 row shape).
        self.assertEqual(lifecycle.state({"lifecycle": "closed"}), "closed")
        # The flags win when they contradict it (no writer produces such a row).
        self.assertEqual(lifecycle.state({"is_live": True, "lifecycle": "closed"}), "open")
        self.assertEqual(lifecycle.state({"is_live": False, "lifecycle": "open"}), "closed")
        self.assertEqual(lifecycle.state({"needs_confirmation": True, "lifecycle": "open"}), "unverified")
        self.assertEqual(lifecycle.state({"is_live": True, "lifecycle": "bogus"}), "open")

    def test_predicates(self):
        live, unv, closed = {"is_live": True}, {"is_live": False, "needs_confirmation": True}, {"is_live": False}
        self.assertEqual([lifecycle.is_live_state(r) for r in (live, unv, closed, {})], [True, False, False, True])
        self.assertEqual([lifecycle.is_unverified(r) for r in (live, unv, closed)], [False, True, False])
        self.assertEqual([lifecycle.is_closed(r) for r in (live, unv, closed)], [False, False, True])
        self.assertEqual([lifecycle.is_active(r) for r in (live, unv, closed, {})], [True, True, False, True])
        self.assertEqual([lifecycle.servable(r) for r in (live, unv, closed, {})], [True, True, False, False])
        self.assertTrue(lifecycle.pending_confirmation({"is_live": True, "needs_confirmation": True}))
        self.assertEqual([lifecycle.has_verdict(r) for r in ({}, {"lifecycle": "open"}, closed)],
                         [False, True, True])

    def test_legacy_columns(self):
        self.assertEqual(lifecycle.legacy_columns({}), {"is_live": False, "needs_confirmation": False})
        self.assertEqual(lifecycle.legacy_columns({"is_live": True, "needs_confirmation": True}),
                         {"is_live": True, "needs_confirmation": True})
        self.assertEqual(lifecycle.RETIRED_COLUMNS, {"is_live": False, "needs_confirmation": False})

    def test_without_flags_keeps_state_out(self):
        self.assertEqual(lifecycle.without_flags({"a": 1, "is_live": True, "lifecycle": "open"}), {"a": 1})


# --- Reader architecture guard -----------------------------------------------

READ_FLAGS = frozenset({"is_live", "needs_confirmation"})
OWNER = "core/lifecycle.py"
SKIP_DIRS = {"tests", "__pycache__", "node_modules", "data", "render", ".git"}

# "path::function" -> why it may read a liveness flag. Only projection copies.
READER_ALLOWLIST: Dict[str, str] = {
    "pipeline/publish_supabase.py::map_row":
        "copies lifecycle.legacy_columns(r) into the legacy Supabase is_live/needs_confirmation "
        "columns (a projection payload, key order pinned by the projection golden)",
    "pipeline/publish_supabase.py::summarize":
        "tallies the needs_confirmation column of already-projected Supabase payloads, not lake rows",
}


def flag_reads(source: str) -> List[Tuple[str, int, str]]:
    """[(function, line, flag)] for every read of is_live / needs_confirmation:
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
