"""Architecture guard: only core/lifecycle.py writes the legacy liveness flags.

Every other module changes a row's liveness through ``lifecycle.transition`` (or
``lifecycle.initial`` for a freshly built record). The scan is offline and uses
``ast``. A write is: subscript assignment or ``del`` on a flag key; ``.update({...})`` / ``.update(flag=...)``; ``.setdefault(flag, ...)``;
``.pop(flag)``; ``.pop(name)`` or ``row[name] = ...`` inside a ``for name in``
loop over a literal that names a flag; ``dict(flag=...)``; and a dict literal
with a flag key whose value is a constant (a hand-built row or payload). Reads
(``row.get(flag)``, ``row[flag]`` in an expression, computed projections) are fine.

ALLOWLIST holds functions not migrated yet, each with its reason. The test also
fails when an allowlisted function no longer writes a flag, so the list only
shrinks.
"""
import ast
import os
import unittest
from typing import Dict, Iterator, List, Set, Tuple

ENGINE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
FLAGS = frozenset({"is_live", "needs_confirmation", "went_dead_at", "closed_reason",
                   "closed_at", "liveness_reason"})
OWNER = "core/lifecycle.py"
SKIP_DIRS = {"tests", "__pycache__", "node_modules", "data", "render", ".git"}

# "path::function" (top-level function or Class.method) -> why it is not migrated yet.
ALLOWLIST: Dict[str, str] = {
    "categories/programme_core.py::parse_programme":
        "bare 'applications are open' record sets needs_confirmation with no is_live key; "
        "golden parse snapshot pins that shape",
    "categories/programme_core.py::_follow_hops":
        "hop-promoted record carries needs_confirmation=not dated and no is_live key "
        "(same record shape as parse_programme)",
    "categories/programme_core.py::apply_verifications":
        "verified open/closed set is_live but leave needs_confirmation as is "
        "(SEEN_OPEN/SEEN_CLOSED would clear it for research/open-source/hackathon rows)",
    "categories/programme_core.py::retire_orphans":
        "seed-returns revive sets is_live=True without clearing needs_confirmation",
    "categories/programme_core.py::merge_programmes":
        "re-read live row keeps a stale needs_confirmation=True (visible in Supabase)",
    "categories/hackathons/hackathons.py::merge_hackathons":
        "keeps needs_confirmation=False keys (tests index them), re-stamps went_dead_at "
        "every run for removed rows, not_reconfirmed keeps went_dead_at",
    "categories/open_source/contributions.py::_reverify_rows":
        "gate closure re-stamps went_dead_at with checked_at and drops needs_confirmation",
    "categories/open_source/contributions.py::merge_contributions":
        "keeps needs_confirmation=False keys and went_dead_at on revive; protected gate "
        "closure restore; re-stamps removed rows every run",
    "categories/internships/lists.py::merge_lists":
        "delisted rows re-stamp went_dead_at every run and keep a pending needs_confirmation",
    "pipeline/read_url.py::_empty_record":
        "inspection-only CLI output (never stored); is_live mirrors the fetch state",
    "pipeline/publish_supabase.py::Supabase.retire":
        "legacy Supabase PATCH payload, not a lake row (file owned by the serving work)",
}


def _const_flag(node) -> str:
    if isinstance(node, ast.Constant) and node.value in FLAGS:
        return node.value
    return ""


def _flag_loop_names(tree: ast.AST) -> Dict[ast.For, str]:
    out = {}
    for node in ast.walk(tree):
        if (isinstance(node, ast.For) and isinstance(node.target, ast.Name)
                and isinstance(node.iter, (ast.Tuple, ast.List, ast.Set))
                and any(_const_flag(e) for e in node.iter.elts)):
            out[node] = node.target.id
    return out


def _writes_in(node: ast.AST, loop_names: Set[str]) -> Iterator[Tuple[int, str]]:
    def key_of(sub: ast.Subscript) -> str:
        if _const_flag(sub.slice):
            return sub.slice.value
        if isinstance(sub.slice, ast.Name) and sub.slice.id in loop_names:
            return "<loop:%s>" % sub.slice.id
        return ""

    # Augmented assignment is left out: ``counts["needs_confirmation"] += 1`` is a tally.
    if isinstance(node, (ast.Assign, ast.AnnAssign, ast.Delete)):
        targets = node.targets if isinstance(node, (ast.Assign, ast.Delete)) else [node.target]
        for t in targets:
            for sub in ast.walk(t):
                if isinstance(sub, ast.Subscript) and key_of(sub):
                    yield node.lineno, key_of(sub)
    elif isinstance(node, ast.Call):
        f = node.func
        if isinstance(f, ast.Attribute) and f.attr in ("update", "setdefault", "pop"):
            for kw in node.keywords:
                if kw.arg in FLAGS:
                    yield node.lineno, kw.arg
            if node.args:
                a = node.args[0]
                if f.attr == "update" and isinstance(a, ast.Dict):
                    for k in a.keys:
                        if _const_flag(k):
                            yield node.lineno, k.value
                elif f.attr in ("setdefault", "pop"):
                    if _const_flag(a):
                        yield node.lineno, a.value
                    elif isinstance(a, ast.Name) and a.id in loop_names:
                        yield node.lineno, "<loop:%s>" % a.id
        elif isinstance(f, ast.Name) and f.id == "dict":
            for kw in node.keywords:
                if kw.arg in FLAGS:
                    yield node.lineno, kw.arg
    elif isinstance(node, ast.Dict):
        for k, v in zip(node.keys, node.values):
            if _const_flag(k) and isinstance(v, ast.Constant):
                yield node.lineno, k.value


def flag_writes(source: str) -> List[Tuple[str, int, str]]:
    """[(function, line, flag)] for every flag write in ``source``."""
    tree = ast.parse(source)
    loops = _flag_loop_names(tree)
    out: List[Tuple[str, int, str]] = []

    def visit(node: ast.AST, scope: str, loop_names: Set[str]) -> None:
        for child in ast.iter_child_nodes(node):
            child_scope = scope
            if isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                child_scope = child.name if scope == "<module>" else (
                    "%s.%s" % (scope, child.name) if isinstance(node, ast.ClassDef) else scope)
            names = loop_names | ({loops[child]} if child in loops else set())
            for line, flag in _writes_in(child, names):
                out.append((child_scope, line, flag))
            visit(child, child_scope, names)

    visit(tree, "<module>", set())
    return out


def scan_engine() -> Dict[str, List[Tuple[int, str]]]:
    """{"path::function": [(line, flag)]} for writers outside core/lifecycle.py."""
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
            for func, line, flag in flag_writes(source):
                found.setdefault("%s::%s" % (rel, func), []).append((line, flag))
    return found


class LifecycleWritersTest(unittest.TestCase):
    def test_only_lifecycle_writes_liveness_flags(self):
        found = scan_engine()
        new = {k: v for k, v in found.items() if k not in ALLOWLIST}
        self.assertFalse(new, "write liveness flags through core.lifecycle.transition(), "
                              "not directly: {}".format(new))

    def test_allowlist_only_shrinks(self):
        found = scan_engine()
        stale = sorted(k for k in ALLOWLIST if k not in found)
        self.assertFalse(stale, "no longer writes flags; remove from ALLOWLIST: {}".format(stale))

    def test_allowlist_entries_have_reasons(self):
        for key, reason in ALLOWLIST.items():
            self.assertIn("::", key)
            self.assertTrue(reason.strip(), key)


class DetectorTest(unittest.TestCase):
    """The scanner itself: each write form is caught, reads are not."""

    def _flags(self, src):
        return sorted({flag for _, _, flag in flag_writes(src)})

    def test_write_forms(self):
        cases = {
            "def f(r):\n    r['is_live'] = True\n": ["is_live"],
            "def f(r):\n    r['is_live'], r['needs_confirmation'] = False, False\n":
                ["is_live", "needs_confirmation"],
            "def f(r):\n    del r['went_dead_at']\n": ["went_dead_at"],
            "def f(r):\n    r.update({'closed_at': 1})\n": ["closed_at"],
            "def f(r):\n    r.update(closed_reason='x')\n": ["closed_reason"],
            "def f(r):\n    r.setdefault('went_dead_at', 1)\n": ["went_dead_at"],
            "def f(r):\n    r.pop('liveness_reason', None)\n": ["liveness_reason"],
            "def f(r):\n    for k in ('went_dead_at', 'x'):\n        r.pop(k, None)\n": ["<loop:k>"],
            "def f():\n    return dict(is_live=True)\n": ["is_live"],
            "def f():\n    return {'is_live': False, 'a': 1}\n": ["is_live"],
        }
        for src, want in cases.items():
            self.assertEqual(self._flags(src), want, src)

    def test_reads_are_not_writes(self):
        for src in (
            "def f(r):\n    return r.get('is_live') or r['needs_confirmation']\n",
            "def f(r):\n    x = r['is_live']\n",
            "def f(r):\n    return {'needs_confirmation': bool(r.get('needs_confirmation'))}\n",
            "def f(r):\n    r['programme_status'] = 'closed'\n",
        ):
            self.assertEqual(self._flags(src), [], src)

    def test_scope_names(self):
        src = "class C:\n    def m(self, r):\n        r['is_live'] = 1\n" \
              "def g(r):\n    def inner():\n        r['is_live'] = 1\n"
        self.assertEqual(sorted({s for s, _, _ in flag_writes(src)}), ["C.m", "g"])


if __name__ == "__main__":
    unittest.main()
