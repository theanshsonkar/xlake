"""pipeline.commit_owned against real git clones of a local bare origin (offline, temp dirs)."""
import contextlib
import io
import json
import os
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from core import file_owners as fo  # noqa: E402
from pipeline import commit_owned as co  # noqa: E402

SEEDS = fo.OPS + "generated_seeds/fellowships.json"
LIST = fo.OPS + "generated_seeds/list_fellowships.json"
OBS = fo.OPS + "fellowship_programmes_observations.json"
HEALTH = fo.OPS + "seed_health/fellowships.json"
REGISTRY = fo.OPS + "registry.json"
# A clean git: no user or system config (hooks, signing, default branch) leaks into the test.
GIT_ENV = {"GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_NOSYSTEM": "1", "GIT_TERMINAL_PROMPT": "0"}


def _git(cwd, *args):
    return subprocess.run(("git", "-c", "user.name=t", "-c", "user.email=t@example.invalid") + args,
                          cwd=cwd, check=True, capture_output=True).stdout.decode()


def _seeds(n, tag):
    return json.dumps([{"official_url": "https://x.example/{}".format(i), "tag": tag} for i in range(n)])


class CommitOwnedTests(unittest.TestCase):
    def setUp(self):
        self._env = patch.dict(os.environ, GIT_ENV)
        self._env.start()
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp = self._tmp.name
        self.origin = os.path.join(self.tmp, "origin.git")
        _git(self.tmp, "init", "--quiet", "--bare", "-b", "main", self.origin)
        setup = os.path.join(self.tmp, "setup")
        _git(self.tmp, "clone", "--quiet", self.origin, setup)  # empty origin: no branch yet
        self.write(setup, {SEEDS: _seeds(348, "old"), LIST: _seeds(5, "old"), OBS: "{}", REGISTRY: "{}"})
        _git(setup, "add", "-A")
        _git(setup, "commit", "--quiet", "-m", "init")
        _git(setup, "push", "--quiet", "origin", "HEAD:main")

    def tearDown(self):
        self._tmp.cleanup()
        self._env.stop()

    def clone(self, name):
        path = os.path.join(self.tmp, name)
        _git(self.tmp, "clone", "--quiet", "-b", "main", self.origin, path)
        return path

    @staticmethod
    def write(clone, files):
        for rel, text in files.items():
            full = os.path.join(clone, rel)
            os.makedirs(os.path.dirname(full), exist_ok=True)
            with open(full, "w") as fh:
                fh.write(text)

    def on_origin(self, rel):
        result = subprocess.run(("git", "--git-dir", self.origin, "show", "main:" + rel), capture_output=True)
        return result.stdout.decode() if result.returncode == 0 else None

    def run_owned(self, clone, owner, category=None, git=None, **kwargs):
        sleeps = []
        out = io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(io.StringIO()):
            code = co.commit_owned(git or co.Git(clone), fo.owner(owner, category), owner + ": test", sleep=sleeps.append,
                                   **kwargs)
        return code, out.getvalue(), sleeps

    def _hub_run(self, hub):
        self.write(hub, {SEEDS: _seeds(882, "fresh")})
        return self.run_owned(hub, "hub-seeds")

    def _category_run(self, cat):
        # The old bug: the category run also rewrote its (stale) copy of the hub seed file.
        self.write(cat, {OBS: '{"run": "category"}', HEALTH: '{"https://x.example/1": {"dead_strikes": 1}}',
                         SEEDS: _seeds(348, "stale-with-strikes")})
        return self.run_owned(cat, "category", "fellowships")

    def test_category_run_that_checked_out_earlier_keeps_the_fresh_hub_seeds(self):
        hub, cat = self.clone("hub"), self.clone("cat")  # both check out before hub-seeds pushes
        self.assertEqual(self._hub_run(hub)[0], 0)
        code, log, _ = self._category_run(cat)
        self.assertEqual(code, 0)
        self.assertEqual(self.on_origin(SEEDS), _seeds(882, "fresh"))
        self.assertEqual(self.on_origin(OBS), '{"run": "category"}')
        self.assertIn("dead_strikes", self.on_origin(HEALTH))
        self.assertIn(SEEDS, log)  # the left-out seed file is named in a warning

    def test_reverse_order_both_land(self):
        hub, cat = self.clone("hub"), self.clone("cat")
        self.assertEqual(self._category_run(cat)[0], 0)
        self.assertEqual(self._hub_run(hub)[0], 0)
        self.assertEqual(self.on_origin(SEEDS), _seeds(882, "fresh"))
        self.assertEqual(self.on_origin(OBS), '{"run": "category"}')

    def test_hub_seeds_never_puts_back_an_older_list_file(self):
        hub, lists = self.clone("hub"), self.clone("lists")
        self.write(lists, {LIST: _seeds(40, "new")})
        self.assertEqual(self.run_owned(lists, "list-leads")[0], 0)
        self.write(hub, {LIST: _seeds(5, "hub-copy")})  # even a local change to a file it does not own
        self.assertEqual(self._hub_run(hub)[0], 0)
        self.assertEqual(self.on_origin(LIST), _seeds(40, "new"))
        self.assertEqual(self.on_origin(SEEDS), _seeds(882, "fresh"))

    def test_rejected_push_is_retried_on_the_new_origin(self):
        cat, other = self.clone("cat"), self.clone("other")
        outer = self

        class RacingGit(co.Git):
            pushes = 0

            def push(self, ref):
                RacingGit.pushes += 1
                if RacingGit.pushes == 1:  # another writer lands between our fetch and our push
                    outer.write(other, {REGISTRY: '{"boards": 1}'})
                    outer.assertEqual(outer.run_owned(other, "discovery-refresh")[0], 0)
                return super().push(ref)

        self.write(cat, {OBS: '{"run": "category"}'})
        code, log, sleeps = self.run_owned(cat, "category", "fellowships", git=RacingGit(cat))
        self.assertEqual(code, 0)
        self.assertEqual(RacingGit.pushes, 2)
        self.assertEqual(len(sleeps), 1)
        self.assertIn("pushed on attempt 2", log)
        self.assertEqual(self.on_origin(REGISTRY), '{"boards": 1}')
        self.assertEqual(self.on_origin(OBS), '{"run": "category"}')

    def test_hand_edit_to_the_registry_during_a_run_is_merged_not_replaced(self):
        setup = self.clone("seed")
        lines = ["line {}".format(i) for i in range(20)]
        self.write(setup, {REGISTRY: "\n".join(lines) + "\n"})
        _git(setup, "commit", "--quiet", "-am", "registry"); _git(setup, "push", "--quiet", "origin", "HEAD:main")
        run, hand = self.clone("run"), self.clone("hand")
        self.write(hand, {REGISTRY: "\n".join(["hand edit"] + lines[1:]) + "\n"})
        _git(hand, "commit", "--quiet", "-am", "hand"); _git(hand, "push", "--quiet", "origin", "HEAD:main")
        self.write(run, {REGISTRY: "\n".join(lines[:-1] + ["run edit"]) + "\n"})
        code, log, _ = self.run_owned(run, "discovery-refresh")
        self.assertEqual(code, 0, log)
        self.assertEqual(self.on_origin(REGISTRY), "\n".join(["hand edit"] + lines[1:-1] + ["run edit"]) + "\n")

    def test_conflicting_hand_edit_fails_and_commits_nothing(self):
        run, hand = self.clone("run"), self.clone("hand")
        self.write(hand, {REGISTRY: '{"hand": 1}'})
        _git(hand, "commit", "--quiet", "-am", "hand"); _git(hand, "push", "--quiet", "origin", "HEAD:main")
        self.write(run, {REGISTRY: '{"run": 1}'})
        code, log, _ = self.run_owned(run, "discovery-refresh")
        self.assertEqual(code, 1)
        self.assertEqual(self.on_origin(REGISTRY), '{"hand": 1}')

    def test_nothing_changed_is_a_clean_exit(self):
        cat = self.clone("cat")
        head = _git(self.origin, "rev-parse", "main")
        code, log, _ = self.run_owned(cat, "category", "fellowships")
        self.assertEqual(code, 0)
        self.assertIn("nothing to commit", log)
        self.assertEqual(_git(self.origin, "rev-parse", "main"), head)

    def test_explicit_path_it_does_not_own_is_refused(self):
        hub = self.clone("hub")
        self.write(hub, {SEEDS: _seeds(1, "x"), LIST: _seeds(1, "x")})
        code, log, _ = self.run_owned(hub, "hub-seeds", paths=[SEEDS, LIST])
        self.assertEqual(code, 2)
        self.assertIn("refused", log)
        self.assertEqual(self.on_origin(LIST), _seeds(5, "old"))

    def test_runs_from_the_engine_directory_like_the_workflows(self):
        hub = self.clone("hub")
        self.write(hub, {SEEDS: _seeds(882, "fresh")})
        code = self.run_owned(hub, "hub-seeds", git=co.Git(os.path.join(hub, "engine")))[0]
        self.assertEqual(code, 0)
        self.assertEqual(self.on_origin(SEEDS), _seeds(882, "fresh"))

    def test_contact_addresses_are_never_committed(self):
        clone = self.clone("a")
        self.write(clone, {OBS: '{"quote": "Ask\\njane@uni.edu"}'})
        self.assertEqual(self.run_owned(clone, "category", "fellowships")[0], 0)
        self.assertEqual(self.on_origin(OBS), '{"quote": "Ask\\n[removed]"}')

    def test_bot_identity_and_message(self):
        hub = self.clone("hub")
        self._hub_run(hub)
        self.assertEqual(_git(self.origin, "log", "-1", "--format=%an <%ae>|%s", "main").strip(),
                         "opportunity-lake-bot <bot@users.noreply.github.com>|hub-seeds: test")

    def test_parse_status(self):
        self.assertEqual(co.parse_status(" M a\0?? b\0D  c\0R  d\0e\0"),
                         [("modified", "a"), ("added", "b"), ("deleted", "c"), ("deleted", "e"), ("added", "d")])


if __name__ == "__main__":
    unittest.main()
