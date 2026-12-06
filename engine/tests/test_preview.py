import io
import json
import os
import sys
import tempfile
import unittest
from contextlib import redirect_stdout
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from core import shards  # noqa: E402
from pipeline import preview  # noqa: E402


def prog(i, **kw):
    r = {"record_type": "programme", "category": "fellowship", "programme_id": "f%d" % i,
         "programme_name": "Test Fellowship %d" % i, "organizer": "Test Foundation %d" % i,
         "official_url": "https://test%d.org/f" % i, "application_url": "https://test%d.org/apply" % i,
         "is_live": True, "last_checked_at": "2026-11-12T08:00:00+00:00"}
    r.update(kw)
    return r


class FakeD1:
    """Records every statement; empty database (so every served row is an insert)."""

    def __init__(self):
        self.statements = []

    def query(self, db, sql, params=None):
        self.statements.append(sql)
        return [], 0


class FakeSupabase:
    WRITES = ("upsert", "patch", "retire", "delete", "insert", "post")

    def __init__(self, existing=()):
        self.existing = set(existing)
        self.calls = []

    def fetch_all_ids(self, scopes=None):
        self.calls.append("fetch_all_ids")
        return set(self.existing)

    def fetch_job_ids(self, shard):
        self.calls.append("fetch_job_ids")
        return set(self.existing)

    def fetch_foreign_programmes(self, categories):
        self.calls.append("fetch_foreign_programmes")
        return []


class PreviewTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.sdir = os.path.join(self.tmp.name, "shards")
        shards.save_shard("fellowships", [prog(1), prog(2), prog(3, is_live=False)], self.sdir)

    def test_counts_and_read_only(self):
        d1, sb = FakeD1(), FakeSupabase(existing={"programme:gone"})
        res = preview.run(["fellowships"], self.sdir, d1, "", sb, "", 3)[0]
        self.assertEqual(res["rows"], 3)
        self.assertEqual(res["supabase"]["would_upsert"], 2)
        self.assertEqual(res["supabase"]["existing"], 1)
        self.assertEqual(res["supabase"]["would_retire"], 1)
        self.assertEqual(res["d1"]["status"], "ok")
        self.assertEqual(sum(p["insert"] for p in res["d1"]["plan"]), 2)
        self.assertTrue(d1.statements)
        self.assertTrue(all(s.lstrip().upper().startswith("SELECT") for s in d1.statements))
        self.assertTrue(all(c.startswith("fetch_") for c in sb.calls))

    def test_retire_and_delete_split_shown(self):
        from pipeline import publish_supabase as ps
        closed = ps.stable_id(prog(3, is_live=False))
        sb = FakeSupabase(existing={"programme:gone", closed})
        res = preview.run(["fellowships"], self.sdir, FakeD1(), "", sb, "", 3)[0]
        self.assertEqual(res["supabase"]["would_retire"], 2)
        # the closed row is still served in the store (set of ids: nothing read says hidden)
        self.assertRegex(res["supabase"]["retire_split"],
                         r"^present=0 \(rule: none; hidden_already: 0\) newly_unserved=1 \(\w+=1\) missing=1 guarded=0$")
        text = "\n".join(preview.render_text([res]))
        self.assertIn("would-retire=2 [present=0", text)
        self.assertIn("[present=0 (rule: none; hidden_already: 0) newly_unserved=0 missing=0 guarded=0]", text)

    def test_read_only_wrappers_refuse_writes(self):
        ro = preview.ReadOnlyD1(FakeD1())
        with self.assertRaises(RuntimeError):
            ro.query("db", "DELETE FROM opportunities")
        with self.assertRaises(RuntimeError):
            ro.query("db", "ALTER TABLE opportunities ADD COLUMN src TEXT;")
        wrapped = preview.ReadOnlySupabase(FakeSupabase())
        for name in FakeSupabase.WRITES:
            self.assertFalse(hasattr(wrapped, name))

    def test_missing_credentials_skip_with_note(self):
        res = preview.run(["fellowships"], self.sdir, None, "no token", None, "no sb", 3)[0]
        self.assertEqual(res["d1"]["status"], "skipped")
        self.assertEqual(res["d1"]["plan"], [])
        self.assertIn("no token", res["d1"]["note"])
        self.assertEqual(res["supabase"]["status"], "skipped")
        self.assertIsNone(res["supabase"]["would_retire"])
        self.assertEqual(res["supabase"]["would_upsert"], 2)
        self.assertTrue(preview.render_text([res]))
        self.assertIn("fellowships", preview.render_markdown([res]))

    def test_client_error_is_reported_not_raised(self):
        class Boom(FakeD1):
            def query(self, db, sql, params=None):
                raise RuntimeError("down")
        res = preview.run(["fellowships"], self.sdir, Boom(), "", None, "x", 3)[0]
        self.assertEqual(res["d1"]["status"], "error")
        self.assertIn("down", res["d1"]["note"])

    def test_missing_shard(self):
        res = preview.run(["grants"], self.sdir, None, "", None, "", 3)[0]
        self.assertIsNone(res["rows"])
        self.assertIn("not found", res["note"])

    def test_main_writes_json_and_summary_only_locally(self):
        out = os.path.join(self.tmp.name, "out")
        summ = os.path.join(self.tmp.name, "summary.md")
        env = {"GITHUB_STEP_SUMMARY": summ, "CLOUDFLARE_API_TOKEN": "", "SUPABASE_URL": "",
               "SUPABASE_SERVICE_KEY": ""}
        with mock.patch.dict(os.environ, env), redirect_stdout(io.StringIO()) as buf:
            rc = preview.main(["--shard", "fellowships", "--shards-dir", self.sdir, "--out-dir", out])
        self.assertEqual(rc, 0)
        data = json.load(open(os.path.join(out, "preview.json")))
        self.assertEqual(data[0]["shard"], "fellowships")
        self.assertIn("Serving preview", open(summ).read())
        self.assertIn("would-upsert=2", buf.getvalue())

    def test_all_uses_present_shards_and_fails_when_none(self):
        out = os.path.join(self.tmp.name, "o2")
        with mock.patch.dict(os.environ, {"CLOUDFLARE_API_TOKEN": "", "SUPABASE_URL": ""}), \
                redirect_stdout(io.StringIO()):
            self.assertEqual(preview.main(["--all", "--shards-dir", self.sdir, "--out-dir", out]), 0)
            empty = os.path.join(self.tmp.name, "empty")
            self.assertEqual(preview.main(["--all", "--shards-dir", empty, "--out-dir", out]), 1)


if __name__ == "__main__":
    unittest.main()
