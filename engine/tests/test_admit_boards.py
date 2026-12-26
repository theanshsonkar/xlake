import os
import sys
import unittest
from types import SimpleNamespace

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from core import job_scope  # noqa: E402
from pipeline import admit_boards


def fake_result(platform, token, count=0, error=None, location="", postings=None):
    if postings is None:
        postings = [SimpleNamespace(location=location) for _ in range(count)] if count else []
    return SimpleNamespace(platform=platform, token=token, count=count,
                           error=error, postings=postings)


class FakeVerifier:
    def __init__(self, mapping):
        self.mapping = mapping
        self.calls = []

    def __call__(self, platform, token):
        self.calls.append((platform, token))
        spec = self.mapping.get((platform, token), {"count": 0})
        return fake_result(platform, token,
                           count=spec.get("count", 0),
                           error=spec.get("error"),
                           location=spec.get("location", ""),
                           postings=spec.get("postings"))


def _res(error=None, status=None, count=0):
    return SimpleNamespace(error=error, status=status, count=count, postings=[])


def _posts(*titles):
    return [SimpleNamespace(location="", title=t, meta={}) for t in titles]


class AdmitCapAndFilterTest(unittest.TestCase):
    def _run(self, caches, mapping, **kw):
        v = FakeVerifier(mapping)
        return admit_boards.run_admission(caches, [], list_board_fn=v, **kw), v

    def test_cap_respected(self):
        toks = ["a", "b", "c", "d"]
        mapping = {("lever", t): {"count": 1, "postings": _posts("Software Intern")}
                   for t in toks}
        res, v = self._run({"lever": toks}, mapping, max_admit=2,
                           require_tech_posting=True)
        self.assertEqual(len(res["admit_entries"]), 2)
        self.assertEqual(len(v.calls), 2)

    def test_non_early_career_not_admitted(self):
        mapping = {("lever", "x"): {"count": 1, "postings": _posts("Senior Associate, Tax")}}
        res, _ = self._run({"lever": ["x"]}, mapping, require_tech_posting=True)
        self.assertEqual(res["admit_entries"], [])
        self.assertEqual(res["report"]["lever"]["no_served_tech_posting"], 1)
        self.assertEqual(res["review_rows"], [])

    def test_non_tech_early_career_not_admitted(self):
        mapping = {("lever", "x"): {"count": 2, "postings": _posts("Sales Intern", "Marketing Intern")}}
        res, _ = self._run({"lever": ["x"]}, mapping, require_tech_posting=True)
        self.assertEqual(res["admit_entries"], [])
        self.assertEqual(res["report"]["lever"]["no_served_tech_posting"], 1)

    def test_one_tech_early_career_posting_is_enough(self):
        mapping = {("lever", "x"): {"count": 2, "postings": _posts("Sales Intern", "Software Engineer Intern")}}
        res, _ = self._run({"lever": ["x"]}, mapping, require_tech_posting=True)
        self.assertEqual(len(res["admit_entries"]), 1)

    def test_early_career_admitted(self):
        mapping = {("lever", "y"): {"count": 2,
                                    "postings": _posts("Staff Engineer", "Graduate Software Engineer")}}
        res, _ = self._run({"lever": ["y"]}, mapping, require_tech_posting=True)
        self.assertEqual(len(res["admit_entries"]), 1)


    def test_a_senior_tech_posting_is_enough_only_when_the_rollout_serves_it(self):
        mapping = {("lever", "s"): {"count": 1, "postings": _posts("Senior Backend Engineer")},
                   ("lever", "u"): {"count": 1, "postings": _posts("Backend Engineer")},
                   ("lever", "n"): {"count": 1, "postings": _posts("Senior Account Executive")}}
        with job_scope.using(job_scope.load()):
            res, _ = self._run({"lever": ["s", "u", "n"]}, mapping, require_tech_posting=True)
        self.assertEqual({e["token"] for e in res["admit_entries"]}, {"s", "u"})
        with job_scope.using(job_scope.OFF):
            res, _ = self._run({"lever": ["s", "u"]}, mapping, require_tech_posting=True)
        self.assertEqual(res["admit_entries"], [])

    def test_max_checks_caps_verifications(self):
        toks = ["a", "b", "c", "d"]
        mapping = {("lever", t): {"count": 1, "postings": _posts("Software Intern")}
                   for t in toks}
        _, v = self._run({"lever": toks}, mapping, max_checks=2, require_tech_posting=True)
        self.assertEqual([t for _, t in v.calls], ["a", "b"])

    def test_time_budget_defers_the_rest_per_platform(self):
        toks = ["a", "b", "c", "d"]
        mapping = {(p, t): {"count": 1, "postings": _posts("Software Intern")}
                   for p in ("lever", "ashby") for t in toks}
        ticks = iter(range(100))  # each clock() call advances one second
        res, v = self._run({"lever": toks, "ashby": toks}, mapping, require_tech_posting=True,
                           max_seconds_per_platform=3, clock=lambda: next(ticks))
        # Every platform gets its own budget: both are checked, neither to the end.
        for platform in ("ashby", "lever"):
            checked = [t for p, t in v.calls if p == platform]
            self.assertTrue(0 < len(checked) < len(toks), (platform, checked))
            self.assertEqual(res["report"][platform]["deferred"], len(toks) - len(checked))

    def test_step_summary_lists_reasons(self):
        import tempfile
        mapping = {("lever", "x"): {"count": 1, "postings": _posts("Senior Associate")},
                   ("lever", "z"): {"error": "http_404"}}
        res, _ = self._run({"lever": ["x", "z"]}, mapping, require_tech_posting=True)
        path = os.path.join(tempfile.mkdtemp(), "summary.md")
        admit_boards.write_step_summary(res, "WRITE", path)
        text = open(path).read()
        self.assertIn("no_served_tech_posting=1", text)
        self.assertIn("dead=1", text)


class AdmitBoardsTest(unittest.TestCase):
    def _run(self, caches, registry, mapping):
        v = FakeVerifier(mapping)
        res = admit_boards.run_admission(caches, registry, list_board_fn=v)
        return res, v

    def test_clean_verified_admitted(self):
        caches = {"keka": ["alpha"]}
        mapping = {("keka", "alpha"): {"count": 12, "location": "Bengaluru"}}
        res, _ = self._run(caches, [], mapping)
        self.assertEqual(len(res["admit_entries"]), 1)
        e = res["admit_entries"][0]
        self.assertEqual(set(e), {"platform", "token", "company", "segment", "source", "evidence"})
        self.assertEqual(e["platform"], "keka")
        self.assertEqual(e["token"], "alpha")
        self.assertEqual(e["source"], "discovery")
        self.assertEqual(res["report"]["keka"]["admit"], 1)
        self.assertEqual(res["review_rows"], [])

    def test_empty_and_dead_dropped(self):
        caches = {"greenhouse": ["emptyco", "deadco"]}
        mapping = {
            ("greenhouse", "emptyco"): {"count": 0},
            ("greenhouse", "deadco"): {"error": "http_404"},
        }
        res, _ = self._run(caches, [], mapping)
        self.assertEqual(res["admit_entries"], [])
        r = res["report"]["greenhouse"]
        self.assertEqual((r["empty"], r["dead"], r["admit"]), (1, 1, 0))

    def test_outlier_count_flagged_not_admitted(self):
        caches = {"greenhouse": ["bigco"]}
        mapping = {("greenhouse", "bigco"): {"count": 500}}
        res, _ = self._run(caches, [], mapping)
        self.assertEqual(res["admit_entries"], [])
        self.assertEqual(len(res["review_rows"]), 1)
        self.assertIn("outlier", res["review_rows"][0]["reason"])
        self.assertEqual(res["report"]["greenhouse"]["flagged"], 1)

    def test_agency_name_flagged_not_admitted(self):
        caches = {"keka": ["brightwave-staffing"]}
        mapping = {("keka", "brightwave-staffing"): {"count": 10}}
        res, _ = self._run(caches, [], mapping)
        self.assertEqual(res["admit_entries"], [])
        self.assertEqual(len(res["review_rows"]), 1)
        self.assertIn("agency", res["review_rows"][0]["reason"])

    def test_workable_admits_and_custom_enrich_goes_to_pending(self):
        caches = {"workable": ["foo", "bar"]}
        mapping = {
            ("workable", "foo"): {"count": 2},
            ("workable", "bar"): {"count": 1},
        }
        res, v = self._run(caches, [], mapping)
        self.assertEqual([e["token"] for e in res["admit_entries"]], ["foo", "bar"])
        self.assertEqual(res["report"]["workable"]["policy"], "admit")
        self.assertEqual(res["pending_rows"], [])
        self.assertEqual(v.calls, [("workable", "foo"), ("workable", "bar")])

        enrich = admit_boards.run_admission(
            caches={"dummyx": ["t1"]}, registry=[], list_board_fn=v,
            policy={"dummyx": "enrich"},
        )
        self.assertEqual(enrich["admit_entries"], [])
        self.assertEqual(enrich["report"]["dummyx"]["pending"], 1)
        self.assertEqual(enrich["pending_rows"][0]["new_tokens"], 1)
        self.assertIn("lacks fields required for admission",
                      enrich["pending_rows"][0]["note"])

    def test_workable_empty_and_dead_dropped(self):
        caches = {"workable": ["emptyco", "deadco"]}
        mapping = {
            ("workable", "emptyco"): {"count": 0},
            ("workable", "deadco"): {"error": "http_404"},
        }
        res, _ = self._run(caches, [], mapping)
        self.assertEqual(res["admit_entries"], [])
        r = res["report"]["workable"]
        self.assertEqual((r["empty"], r["dead"], r["admit"]), (1, 1, 0))

    def test_workable_outlier_and_agency_flagged_not_admitted(self):
        caches = {"workable": ["hugeco", "brightwave-staffing"]}
        mapping = {
            ("workable", "hugeco"): {"count": admit_boards.OUTLIER_COUNT},
            ("workable", "brightwave-staffing"): {"count": 4},
        }
        res, _ = self._run(caches, [], mapping)
        self.assertEqual(res["admit_entries"], [])
        self.assertEqual(res["report"]["workable"]["flagged"], 2)
        reasons = {row["token"]: row["reason"] for row in res["review_rows"]}
        self.assertIn("outlier", reasons["hugeco"])
        self.assertIn("agency", reasons["brightwave-staffing"])

    def test_workable_idempotent_rerun(self):
        caches = {"workable": ["acme"]}
        mapping = {("workable", "acme"): {"count": 7}}
        res1, _ = self._run(caches, [], mapping)
        merged = admit_boards.merge_registry([], res1["admit_entries"])
        res2, v2 = self._run(caches, merged, mapping)
        self.assertEqual(res2["admit_entries"], [])
        self.assertNotIn(("workable", "acme"), v2.calls)
        merged2 = admit_boards.merge_registry(merged, res2["admit_entries"])
        self.assertEqual(len(merged2), 1)

    def test_zohorecruit_admitted(self):
        caches = {"zohorecruit": ["a", "b", "c"]}
        mapping = {
            ("zohorecruit", "a"): {"count": 1},
            ("zohorecruit", "b"): {"count": 1},
            ("zohorecruit", "c"): {"count": 1},
        }
        res, v = self._run(caches, [], mapping)
        self.assertEqual(len(res["admit_entries"]), 3)
        self.assertEqual(res["report"]["zohorecruit"]["policy"], "admit")
        self.assertEqual(v.calls, [("zohorecruit", "a"),
                                   ("zohorecruit", "b"),
                                   ("zohorecruit", "c")])
        self.assertEqual(res["report"]["zohorecruit"]["read"], 3)

    def test_existing_registry_tokens_skipped(self):
        caches = {"keka": ["alpha", "beta"]}
        registry = [{"platform": "keka", "token": "alpha", "company": "Alpha",
                     "segment": "x", "source": "manual", "evidence": "e"}]
        mapping = {("keka", "beta"): {"count": 5}}
        res, v = self._run(caches, registry, mapping)
        self.assertNotIn(("keka", "alpha"), v.calls)
        self.assertEqual(res["report"]["keka"]["deduped"], 1)
        self.assertEqual([e["token"] for e in res["admit_entries"]], ["beta"])

    def test_idempotent_rerun(self):
        caches = {"keka": ["alpha"]}
        mapping = {("keka", "alpha"): {"count": 7}}
        res1, _ = self._run(caches, [], mapping)
        merged = admit_boards.merge_registry([], res1["admit_entries"])
        res2, v2 = self._run(caches, merged, mapping)
        self.assertEqual(res2["admit_entries"], [])
        self.assertNotIn(("keka", "alpha"), v2.calls)
        merged2 = admit_boards.merge_registry(merged, res2["admit_entries"])
        self.assertEqual(len(merged2), 1)

    def test_existing_entries_preserved_on_merge(self):
        existing = [{"platform": "lever", "token": "palantir", "company": "Palantir",
                     "segment": "big_tech", "source": "resolver", "evidence": "x"}]
        new = [admit_boards.build_entry("keka", "alpha", "alpha", 9)]
        merged = admit_boards.merge_registry(existing, new)
        self.assertEqual(merged[0], existing[0])
        self.assertEqual(len(merged), 2)


class ReviewProcessingTest(unittest.TestCase):
    def test_admit_approved_adds_registry_and_clears_review(self):
        review = [{
            "platform": "greenhouse", "token": "good", "company": "good",
            "count": 300, "reason": "outlier_count>=200",
        }]

        def fake_list_board(platform, token):
            return fake_result(platform, token, count=300)

        res = admit_boards.process_review(
            [("greenhouse", "good")], [], review, [], [],
            list_board_fn=fake_list_board,
            resolve_fn=lambda platform, token: ("Good Co", "resolved"),
        )

        self.assertEqual(len(res["new_registry"]), 1)
        entry = res["new_registry"][0]
        self.assertEqual((entry["platform"], entry["token"]),
                         ("greenhouse", "good"))
        self.assertEqual(entry["source"], "discovery")
        self.assertIn("approved from review", entry["evidence"])
        self.assertEqual(entry["company"], "Good Co")
        self.assertEqual(res["new_review"], [])
        self.assertEqual(len(res["admitted"]), 1)

    def test_reject_moves_to_rejected_and_skipped_by_future_admission(self):
        review = [{
            "platform": "workable", "token": "bad-agency",
            "company": "bad-agency", "count": 500,
            "reason": "agency_pattern",
        }]
        res = admit_boards.process_review(
            [], [("workable", "bad-agency")], review, [], []
        )
        self.assertEqual(
            {(r["platform"], r["token"]) for r in res["new_rejected"]},
            {("workable", "bad-agency")},
        )
        self.assertEqual(res["new_review"], [])

        verifier = FakeVerifier({
            ("workable", "bad-agency"): {"count": 500},
            ("workable", "ok"): {"count": 3},
        })
        future = admit_boards.run_admission(
            {"workable": ["bad-agency", "ok"]}, [],
            list_board_fn=verifier,
            rejected={("workable", "bad-agency")},
        )
        self.assertNotIn(("workable", "bad-agency"), verifier.calls)
        self.assertNotIn(
            "bad-agency", [e["token"] for e in future["admit_entries"]]
        )
        self.assertNotIn(
            "bad-agency", [r["token"] for r in future["review_rows"]]
        )
        self.assertIn("ok", [e["token"] for e in future["admit_entries"]])

    def test_held_tokens_stay(self):
        held = {"platform": "keka", "token": "held", "company": "Held",
                "count": 4, "reason": "manual_review"}
        res = admit_boards.process_review([], [], [held], [], [])
        self.assertEqual(res["new_review"], [held])
        self.assertEqual(res["held"], [("keka", "held")])

    def test_idempotent(self):
        review = [
            {"platform": "greenhouse", "token": "good", "company": "good",
             "count": 300, "reason": "outlier_count>=200"},
            {"platform": "workable", "token": "bad", "company": "bad",
             "count": 500, "reason": "agency_pattern"},
            {"platform": "keka", "token": "held", "company": "held",
             "count": 5, "reason": "manual_review"},
        ]
        admit_keys = [("greenhouse", "good")]
        reject_keys = [("workable", "bad")]

        def fake_list_board(platform, token):
            return fake_result(platform, token, count=300)

        first = admit_boards.process_review(
            admit_keys, reject_keys, review, [], [],
            list_board_fn=fake_list_board,
            resolve_fn=lambda platform, token: ("Resolved", "resolved"),
        )
        second = admit_boards.process_review(
            admit_keys, reject_keys, first["new_review"],
            first["new_registry"], first["new_rejected"],
            list_board_fn=fake_list_board,
            resolve_fn=lambda platform, token: ("Resolved", "resolved"),
        )
        self.assertEqual(second["admitted"], [])
        self.assertTrue(second["already_admitted"])
        self.assertEqual(second["rejected_added"], [])
        self.assertTrue(second["already_rejected"])
        self.assertEqual(len(second["new_review"]), len(first["new_review"]))


class WorkableNameResolutionTest(unittest.TestCase):
    def test_widget_name_is_authoritative(self):
        calls = []

        def fake(url, want_json=True, **kw):
            calls.append(url)
            self.assertTrue(url.startswith("https://apply.workable.com/api/v1/widget/accounts/"))
            return 200, {"name": "Acme Corp"}, None

        self.assertEqual(
            admit_boards.resolve_display_name("workable", "acme", request_fn=fake),
            ("Acme Corp", "workable-widget"),
        )
        self.assertEqual(len(calls), 1)

    def test_accounts_endpoint_is_fallback(self):
        calls = []

        def fake(url, want_json=True, **kw):
            calls.append(url)
            if "api/v1/widget/accounts/" in url:
                return 503, None, "http_503"
            self.assertTrue(url.startswith("https://www.workable.com/api/accounts/"))
            return 200, {"name": "Beta Inc"}, None

        self.assertEqual(
            admit_boards.resolve_display_name("workable", "beta", request_fn=fake),
            ("Beta Inc", "workable-accounts"),
        )
        self.assertEqual(len(calls), 2)

    def test_failed_name_requests_only_use_clean_token_fallback(self):
        calls = []

        def fake(url, want_json=True, **kw):
            calls.append(url)
            return 404, None, "http_404"

        self.assertEqual(
            admit_boards.resolve_display_name(
                "workable", "mystery-company", request_fn=fake
            ),
            ("Mystery Company", "fallback-token"),
        )
        self.assertEqual(len(calls), 2)

    def test_refresh_display_names_resolves_workable_entry(self):
        token = "acme"
        registry = [admit_boards.build_entry("workable", token, token, 1)]
        calls = []

        def fake(platform, resolved_token):
            calls.append((platform, resolved_token))
            return "Acme Corp", "workable-widget"

        rows = admit_boards.refresh_display_names(registry, resolve_fn=fake)

        self.assertEqual(calls, [("workable", token)])
        self.assertEqual(registry[0]["company"], "Acme Corp")
        self.assertEqual(rows[0]["kind"], "workable-widget")


class WorkdayNameResolutionTest(unittest.TestCase):
    TOKEN = "clemson.wd12.myworkdayjobs.com|clemson|Clemson_Careers"

    def fake(self, names):
        calls = []

        def request(url, body=None, want_json=True, **kw):
            calls.append(url)
            if not want_json:  # the careers site page: a generic title naming no employer
                return 200, '<meta property="og:title" content="Careers"/>', None
            if url.endswith("/jobs"):
                self.assertIsNotNone(body)
                return 200, {"jobPostings": [{"externalPath": "/job/x/%d" % i} for i in range(len(names) + 2)]}, None
            i = int(url.rsplit("/", 1)[-1])
            return 200, {"hiringOrganization": {"name": names[i] if i < len(names) else "", "url": ""}}, None
        request.calls = calls
        return request

    def test_hiring_organisation_is_the_name(self):
        # job:b99c495d0e4f6f5977bb was served with org "clemson.wd12.myworkdayjobs.com|clemson|Clemson_Car"
        fake = self.fake(["CLEMU Clemson University"] * 3)
        self.assertEqual(admit_boards.resolve_display_name("workday", self.TOKEN, request_fn=fake),
                         ("Clemson University", "workday-hiring-org"))
        self.assertEqual(len(fake.calls), 1 + admit_boards.WORKDAY_NAME_SAMPLE)
        self.assertTrue(fake.calls[0].startswith("https://clemson.wd12.myworkdayjobs.com/wday/cxs/clemson/Clemson_Careers"))

    def test_no_majority_or_no_name_stays_unresolved(self):
        # amadeus.wd502...|amadeus|jobs states no hiring organisation: never a token-derived name.
        self.assertEqual(admit_boards.resolve_display_name("workday", "amadeus.wd502.myworkdayjobs.com|amadeus|jobs",
                                                           request_fn=self.fake(["", "", ""])), (None, "unresolved"))
        self.assertEqual(admit_boards.resolve_display_name("workday", self.TOKEN,
                                                           request_fn=self.fake(["A Corp", "B GmbH", "C Ltd"])),
                         (None, "unresolved"))
        self.assertEqual(admit_boards.resolve_display_name("workday", self.TOKEN,
                                                           request_fn=self.fake(["Burkert USA Corporation",
                                                                                 "Burkert USA Corporation",
                                                                                 "Bürkert GmbH & Co. KG"]))[0],
                         "Burkert USA Corporation")

    def test_site_title_naming_the_tenant_when_no_hiring_organisation(self):
        token = "arlingtontx.wd503.myworkdayjobs.com|arlingtontx|cityofarlingtoncareers"

        def request(url, body=None, want_json=True, **kw):
            if not want_json:
                self.assertEqual(url, "https://arlingtontx.wd503.myworkdayjobs.com/cityofarlingtoncareers/")
                return 200, '<meta property="og:title" content="City of Arlington"/>', None
            if url.endswith("/jobs"):
                return 200, {"jobPostings": [{"externalPath": "/job/x/0"}]}, None
            return 200, {"hiringOrganization": {"name": ""}}, None
        self.assertEqual(admit_boards.resolve_display_name("workday", token, request_fn=request),
                         ("City of Arlington", "workday-site-title"))

        def other(url, body=None, want_json=True, **kw):
            if not want_json:  # a title naming no part of the tenant is not taken
                return 200, '<meta property="og:title" content="Global Travel Group"/>', None
            return request(url, body, want_json)
        self.assertEqual(admit_boards.resolve_display_name("workday", token, request_fn=other), (None, "unresolved"))

    def test_listing_failure_is_unresolved(self):
        def fail(url, body=None, **kw):
            return 503, None, "http_503"
        self.assertEqual(admit_boards.resolve_display_name("workday", self.TOKEN, request_fn=fail),
                         (None, "unresolved"))

    def test_refresh_replaces_token_company(self):
        registry = [{"platform": "workday", "token": self.TOKEN, "company": self.TOKEN, "segment": "unclassified",
                     "source": "discovery", "evidence": "x"}]
        admit_boards.refresh_display_names(registry, resolve_fn=lambda p, t: ("Clemson University",
                                                                                "workday-hiring-org"))
        self.assertEqual((registry[0]["company"], registry[0]["name_source"]),
                         ("Clemson University", "workday-hiring-org"))


class OutcomeClassTest(unittest.TestCase):
    def test_classes(self):
        c = admit_boards.classify_check
        self.assertEqual(c(_res(count=3)), "ok")
        self.assertEqual(c(_res(count=0)), "empty")
        self.assertEqual(c(_res("http_404", 404)), "dead")
        self.assertEqual(c(_res("http_410", 410)), "dead")
        self.assertEqual(c(_res("http_403", 403)), "blocked")
        self.assertEqual(c(_res("rate_limited_429", 429)), "blocked")
        self.assertEqual(c(_res("platform_robots_disallowed")), "blocked")
        self.assertEqual(c(_res("robots_disallow")), "blocked")
        self.assertEqual(c(_res("unsupported_platform")), "blocked")
        self.assertEqual(c(_res("http_500", 500)), "read_failed")
        self.assertEqual(c(_res("unexpected_shape", 200)), "read_failed")
        self.assertEqual(c(_res("URLError: timed out")), "read_failed")


class BlockedAndStreakTest(unittest.TestCase):
    def _run(self, caches, mapping, **kw):
        v = FakeVerifier(mapping)
        return admit_boards.run_admission(caches, [], list_board_fn=v, **kw), v

    def test_refused_platform_skipped_without_checks(self):
        toks = ["a", "b", "c"]
        res, v = self._run({"smartrecruiters": toks}, {},
                           refused_fn=lambda p: "platform_robots_disallowed")
        self.assertEqual(v.calls, [])
        r = res["report"]["smartrecruiters"]
        self.assertEqual((r["blocked"], r["dead"], r["failed"]), (3, 0, 0))

    def test_default_refusal_knows_smartrecruiters(self):
        os.environ.pop("LAKE_IGNORE_ROBOTS", None)
        self.assertEqual(admit_boards.platform_refusal("smartrecruiters"),
                         "platform_robots_disallowed")
        self.assertEqual(admit_boards.platform_refusal("nope"), "unsupported_platform")
        self.assertIsNone(admit_boards.platform_refusal("greenhouse"))

    def test_blocked_and_failed_not_dead(self):
        mapping = {("greenhouse", "a"): {"error": "http_403"},
                   ("greenhouse", "b"): {"error": "http_500"},
                   ("greenhouse", "c"): {"error": "http_404"}}
        res, _ = self._run({"greenhouse": ["a", "b", "c"]}, mapping,
                           refused_fn=lambda p: None)
        r = res["report"]["greenhouse"]
        self.assertEqual((r["blocked"], r["failed"], r["dead"]), (1, 1, 1))

    def test_consecutive_failures_defer_rest(self):
        toks = ["t%d" % i for i in range(10)]
        mapping = {("greenhouse", t): {"error": "http_403"} for t in toks}
        res, v = self._run({"greenhouse": toks}, mapping, refused_fn=lambda p: None,
                           max_consecutive_failures=5)
        r = res["report"]["greenhouse"]
        self.assertEqual(len(v.calls), 5)
        self.assertEqual((r["blocked"], r["deferred"], r["dead"]), (5, 5, 0))

    def test_success_resets_streak(self):
        toks = ["a", "b", "c", "d", "e"]
        mapping = {("greenhouse", "a"): {"error": "http_500"},
                   ("greenhouse", "b"): {"error": "http_500"},
                   ("greenhouse", "c"): {"count": 0},
                   ("greenhouse", "d"): {"error": "http_500"},
                   ("greenhouse", "e"): {"error": "http_500"}}
        res, v = self._run({"greenhouse": toks}, mapping, refused_fn=lambda p: None,
                           max_consecutive_failures=3)
        r = res["report"]["greenhouse"]
        self.assertEqual(len(v.calls), 5)
        self.assertEqual((r["failed"], r["deferred"], r["empty"]), (4, 0, 1))

    def test_private_careers_page_does_not_stop_the_platform(self):
        # A Keka board whose company made its careers page private is blocked,
        # but says nothing about the next board: no streak, no deferral.
        toks = ["p%d" % i for i in range(6)] + ["ok"]
        mapping = {("keka", t): {"error": "careers_private"} for t in toks[:-1]}
        mapping[("keka", "ok")] = {"count": 0}
        res, v = self._run({"keka": toks}, mapping, refused_fn=lambda p: None,
                           max_consecutive_failures=3)
        r = res["report"]["keka"]
        self.assertEqual(len(v.calls), 7)
        self.assertEqual(r["deferred"], 0)
        self.assertEqual(r["empty"], 1)
        self.assertEqual(r["blocked"] + r["failed"], 6)

    def test_private_careers_page_is_blocked(self):
        self.assertEqual(admit_boards.classify_check(_res("careers_private", 403)),
                         "blocked")


class BoardWordTest(unittest.TestCase):
    def greenhouse(self, name):
        return admit_boards.resolve_display_name(
            "greenhouse", "rubrik", request_fn=lambda url, **kw: (200, {"name": name}, None))

    def test_job_board_suffix_is_not_the_company(self):
        self.assertEqual(self.greenhouse("Rubrik Job Board"), ("Rubrik", "greenhouse-api"))
        self.assertEqual(self.greenhouse("Acme - Careers Board"), ("Acme", "greenhouse-api"))
        self.assertEqual(self.greenhouse("Stripe"), ("Stripe", "greenhouse-api"))
        self.assertEqual(self.greenhouse("Job Board"), (None, "unresolved"))  # a page title with no name
        self.assertEqual(self.greenhouse("Student Program Job Board"), (None, "unresolved"))


class OracleEightfoldNameTest(unittest.TestCase):
    ORACLE = "fa-evlj-saasfaprod1.fa.ocs.oraclecloud.com|CX_1001"

    def oracle(self, site_name, number="CX_1001"):
        calls = []

        def request(url, **kw):
            calls.append(url)
            return 200, {"items": [{"SiteName": site_name, "SiteNumber": number}]}, None
        return admit_boards.resolve_display_name("oracle", self.ORACLE, request_fn=request), calls

    def test_oracle_site_name_is_the_name(self):
        # ~49 rows served with org "fa-evlj-saasfaprod1.fa.ocs.oraclecloud.com|CX_1001": the site states "IOM"
        (name, calls) = self.oracle("IOM")
        self.assertEqual(name, ("IOM", "oracle-site-name"))
        self.assertTrue(calls[0].startswith("https://fa-evlj-saasfaprod1.fa.ocs.oraclecloud.com/hcmRestApi/"))
        self.assertIn("SiteNumber=CX_1001", calls[0])

    def test_oracle_generic_or_key_site_name_is_unresolved(self):
        for raw in ("External Career Site", "Careers", "CX_1001", "fa-evlj-saasfaprod1.fa.ocs.oraclecloud.com", ""):
            self.assertEqual(self.oracle(raw)[0], (None, "unresolved"), raw)
        self.assertEqual(self.oracle("IOM", number="CX_1")[0], (None, "unresolved"))  # another site's name

    def test_eightfold_careers_page_names_the_employer(self):
        page = "<html><head><title> Careers at Albemarle </title></head></html>"
        got = admit_boards.resolve_display_name("eightfold", "albemarle|albemarle.com",
                                                request_fn=lambda url, **kw: (200, page, None))
        self.assertEqual(got, ("Albemarle", "eightfold-title"))
        page = '<meta property="og:site_name" content="Amdocs"><title>Jobs</title>'
        got = admit_boards.resolve_display_name("eightfold", "amdocs|amdocs.com",
                                                request_fn=lambda url, **kw: (200, page, None))
        self.assertEqual(got, ("Amdocs", "eightfold-site-name"))
        got = admit_boards.resolve_display_name("eightfold", "amdocs|amdocs.com",
                                                request_fn=lambda url, **kw: (200, "<title>Careers</title>", None))
        self.assertEqual(got, (None, "unresolved"))

    def test_platforms_refreshed(self):
        self.assertIn("oracle", admit_boards.NAME_PLATFORMS)
        self.assertIn("eightfold", admit_boards.NAME_PLATFORMS)


class OnlyPlatformsTest(unittest.TestCase):
    CACHES = {"greenhouse": ["a"], "ashby": ["b"], "workday": ["c"]}

    def test_named_platforms_only(self):
        self.assertEqual(admit_boards.only_platforms(self.CACHES, "greenhouse, ashby,lever"),
                         {"greenhouse": ["a"], "ashby": ["b"]})

    def test_none_named_keeps_every_platform(self):
        self.assertEqual(admit_boards.only_platforms(self.CACHES, ""), self.CACHES)
        self.assertEqual(admit_boards.only_platforms(self.CACHES, None), self.CACHES)


class SameBoardInAnotherCase(unittest.TestCase):
    def test_never_admitted_twice(self):
        ok = {"count": 1, "postings": _posts("Software Intern")}
        v = FakeVerifier({("ashby", t): ok for t in ("Acme", "acme", "Beta", "beta", "gamma")})
        res = admit_boards.run_admission(
            {"ashby": ["acme", "Beta", "beta", "gamma"]},
            [{"platform": "ashby", "token": "Acme", "company": "Acme"}],
            list_board_fn=v, require_tech_posting=True)
        self.assertEqual([e["token"] for e in res["admit_entries"]], ["Beta", "gamma"])
        self.assertEqual(v.calls, [("ashby", "Beta"), ("ashby", "gamma")])


class NamesAndFeeds(unittest.TestCase):
    def _run(self, names):
        ok = {"count": 1, "postings": _posts("Software Intern")}
        v = FakeVerifier({("greenhouse", t): ok for t in names})
        return admit_boards.run_admission(
            {"greenhouse": list(names)}, [], list_board_fn=v, require_tech_posting=True,
            name_fn=lambda p, t: admit_boards.resolve_display_name(
                p, t, lambda _url: (200, {"name": names[t]}, None) if names[t] else (404, None, "http_404")))

    def test_admitted_under_the_name_the_board_states(self):
        res = self._run({"acme": "Acme Robotics", "beta": None})
        self.assertEqual([(e["company"], e.get("name_source")) for e in res["admit_entries"]],
                         [("Acme Robotics", "greenhouse-api"), ("beta", None)])

    def test_feed_and_internal_boards_go_to_review(self):
        res = self._run({"acme-linkedin": "Acme", "acmesocial": "Acme - Indeed", "x1": "CO Internal Job Board"})
        self.assertEqual(res["admit_entries"], [])
        self.assertEqual([r["reason"] for r in res["review_rows"]],
                         ["feed_board_pattern", "feed_board_pattern", "restricted_board_pattern"])

    def test_a_reviewed_name_is_never_replaced(self):
        entry = {"platform": "oracle", "token": "h|CX_1", "company": "Mayo Clinic", "source": "discovery",
                 "name_source": admit_boards.REVIEWED_NAME}
        admit_boards.refresh_display_names([entry], resolve_fn=lambda *_: ("Mayo Career Site US", "oracle-site-name"))
        self.assertEqual(entry["company"], "Mayo Clinic")


class RestrictedBoards(unittest.TestCase):
    def test_boards_named_for_staff_or_trials(self):
        for token in ("acmeinternal", "acme-private", "acme_sandbox", "test-acme",
                      "acme.wd1.myworkdayjobs.com|acme|Internal", "acmeinternalcareers"):
            self.assertTrue(admit_boards.is_restricted_board(token), token)

    def test_ordinary_names_pass(self):
        for token in ("sandboxaq", "democracy-alliance", "testnisc", "internalmedicine",
                      "acmeprivatelimited", "latest", "acme.wd1.myworkdayjobs.com|acme|External", "", None):
            self.assertFalse(admit_boards.is_restricted_board(token), token)


if __name__ == "__main__":
    unittest.main()
