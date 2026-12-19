import json
import os
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch

try:
    from engine.categories.hub_seeds import (
        _capped_candidates, _clean_seed_name, _default_hubs_path, _policy, _static_seeds,
        _is_github_list_url, _is_news_style_name, _seed_name_key, _seed_url_key,
        admit_candidate, admit_seeds, candidates_to_seeds, generate, merge_generated_seeds,
    )
    from engine.categories.research import harvest as research_harvest
    from engine.categories.research.harvest import (
        Candidate, FetchResult, parse_bare_urls, parse_csv_links, parse_document_links, parse_markdown_links,
    )
except ImportError:
    from categories.hub_seeds import (
        _capped_candidates, _clean_seed_name, _default_hubs_path, _policy, _static_seeds,
        _is_github_list_url, _is_news_style_name, _seed_name_key, _seed_url_key,
        admit_candidate, admit_seeds, candidates_to_seeds, generate, merge_generated_seeds,
    )
    from categories.research import harvest as research_harvest
    from categories.research.harvest import (
        Candidate, FetchResult, parse_bare_urls, parse_csv_links, parse_document_links, parse_markdown_links,
    )


class HubSeedsTests(unittest.TestCase):
    def candidate(self, name, url, count=1, anchor=None):
        return {
            "programme_name": name,
            "official_url": url,
            "official_evidence": {
                "source_hub": "https://hub.example/list",
                "anchor_text": anchor if anchor is not None else name,
                "corroborating_hubs": [],
                "source_count": count,
            },
        }

    def _seed(self, url, **extra):
        seed = {
            "source_id": "source-" + url.rsplit("/", 1)[-1],
            "programme_id": "programme-" + url.rsplit("/", 1)[-1],
            "programme_name": "Useful Fellowship",
            "organizer": "example.org",
            "official_url": url,
            "allowed_path_hints": ["program"],
            "check_cadence": "monthly",
        }
        seed.update(extra)
        return seed

    def test_static_fellowship_seeds_load_without_network(self):
        seeds = _static_seeds("fellowships")
        self.assertTrue(seeds)
        self.assertTrue(all(seed.get("official_url", "").startswith(("http://", "https://")) for seed in seeds))

    def test_generate_constructs_hub_fetcher_with_request_caps(self):
        hubs = [{
            "hub_id": "fellowship-hub",
            "url": "https://hub.example/fellowships",
            "category": "fellowships",
            "type": "hub",
            "added_at": "2026-10-10T00:00:00Z",
        }]
        with tempfile.TemporaryDirectory() as directory:
            hubs_path = Path(directory) / "hubs.json"
            output_path = Path(directory) / "fellowships.json"
            hubs_path.write_text(json.dumps(hubs), encoding="utf-8")
            observed = []

            def discover(hub_list, fetcher, **kwargs):
                observed.append(fetcher)
                return [], {hub_list[0]["hub_id"]: "failed"}, {hub_list[0]["hub_id"]: "capped"}, {hub_list[0]["hub_id"]: None}, 1, 0

            with patch.object(research_harvest, "discover_candidates", side_effect=discover):
                self.assertEqual(generate("fellowships", hubs_path, [], out_path=output_path), [])

        self.assertEqual(len(observed), 1)
        self.assertEqual(observed[0].request_cap, 400)
        self.assertEqual(observed[0].request_host_cap, 40)

    def test_merge_cleans_persisted_seed_names(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "grants.json"
            path.write_text(json.dumps([self._seed(
                "https://example.org/old",
                programme_name="**Old Software Grant**",
            )]), encoding="utf-8")
            produced = [self._seed(
                "https://example.org/new",
                programme_name="1 New Software Grant _global_, details",
            )]
            merged, _stats = merge_generated_seeds("grants", produced, path)
            self.assertEqual(
                {item["programme_name"] for item in merged},
                {"Old Software Grant", "New Software Grant"},
            )

    def test_fetcher_request_cap_stops_fetching(self):
        fetcher = research_harvest.Fetcher(request_cap=1)
        live = FetchResult("live", status=200, final_url="https://example.org/one", body="")

        def request_once(_url, _headers):
            fetcher.total_requests += 1
            return live

        with patch.object(fetcher, "_robots_allows", return_value=(True, "robots_allow")):
            with patch.object(fetcher, "_request_once", side_effect=request_once) as request_mock:
                self.assertEqual(fetcher.fetch("https://example.org/one").state, "live")
                capped = fetcher.fetch("https://example.org/two")

        self.assertEqual(request_mock.call_count, 1)
        self.assertEqual(capped.state, "failed")
        self.assertIn("HTTP request cap of 1 reached", capped.reason)

    def test_merge_new_seed_keeps_existing_entries(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "fellowships.json"
            existing = [self._seed("https://example.org/old-{}".format(index)) for index in range(3)]
            path.write_text(json.dumps(existing), encoding="utf-8")
            merged, stats = merge_generated_seeds(
                "fellowships", [self._seed("https://example.org/new")], path,
                raw_links=1, admitted=1, now="2026-10-10T00:00:00Z",
            )
            self.assertEqual(len(merged), 4)
            self.assertEqual(stats["new"], 1)
            self.assertEqual(stats["kept"], 3)

    def test_merge_refreshes_last_seen_and_preserves_first_seen(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "fellowships.json"
            url = "https://example.org/program"
            path.write_text(json.dumps([self._seed(
                url, first_seen="2026-01-01T00:00:00Z", last_seen="2026-09-01T00:00:00Z",
            )]), encoding="utf-8")
            merged, stats = merge_generated_seeds(
                "fellowships", [self._seed(url, programme_name="Updated Fellowship")], path,
                now="2026-10-10T00:00:00Z",
            )
            self.assertEqual(merged[0]["first_seen"], "2026-01-01T00:00:00Z")
            self.assertEqual(merged[0]["last_seen"], "2026-10-10T00:00:00Z")
            self.assertEqual(stats["refreshed"], 1)

    def test_generated_seed_is_refreshed_when_re_found_with_env_enabled(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "community.json"
            url = "https://refresh.example/community"
            path.write_text(json.dumps([self._seed(
                url, programme_name="Refresh Community", first_seen="2026-01-01T00:00:00Z",
                last_seen="2026-09-01T00:00:00Z",
            )]), encoding="utf-8")
            candidate = self.candidate("Refresh Community", url)
            with patch.dict("os.environ", {"XLAKE_GENERATED_SEEDS_DIR": directory}, clear=False):
                static = _static_seeds("community")
                produced = candidates_to_seeds("community", [candidate], static)
                merged, stats = merge_generated_seeds(
                    "community", produced, path, now="2026-10-10T00:00:00Z",
                )
            self.assertNotIn(url, {seed["official_url"] for seed in static})
            self.assertEqual(stats["admitted"], 1)
            self.assertEqual(stats["refreshed"], 1)
            self.assertEqual(merged[0]["last_seen"], "2026-10-10T00:00:00Z")

    def test_community_admission_rejects_generic_fellowship_signal(self):
        html = "<title>Dalberg Fellowship</title><h1>Dalberg Fellowship</h1><p>Apply for this fellowship in technology.</p>"
        ok, reason, _ = admit_candidate(html, "https://dalberg.example/fellowship", "community")
        self.assertFalse(ok)
        self.assertIn(reason, {"no_programme_signal", "no_name"})

    def test_grants_in_every_field_and_non_programme_pages(self):
        tech_grants = (
            "FUTO Grants", "Solana Foundation Grants", "Metamask Grants",
            "Zcash Community Grants", "Nebius research credits program",
            "Wikimedia Grants", "FOSS United Fellowships", "Django Fellowship Program", "CISCO Grant Program",
            "The Hope Funds for Cancer Research Fellowship",  # every field is admitted (owner decision 2026-12-19)
        )
        for name in tech_grants:
            html = (
                "<title>{}</title>"
                "<meta name=\"description\" content=\"A software and computing opportunity.\">"
                "<p>Applications are open for this grant supporting software development.</p>"
            ).format(name)
            with self.subTest(name=name):
                ok, reason, admitted_name = admit_candidate(
                    html, "https://example.org/{}".format(name.lower().replace(" ", "-")), "grants",
                )
                self.assertTrue(ok, reason)
                self.assertEqual(admitted_name, name)

        # Research grants / awards for institutions and PIs: the shared audience rule (core.audience), as in serving.
        for name in ("Lambda Research Grants", "Amazon Research Awards", "Internet Society Foundation Research Grants"):
            html = "<title>{}</title><p>Applications are open for this grant supporting software development.</p>"
            with self.subTest(name=name):
                ok, reason, _ = admit_candidate(html.format(name), "https://example.org/rg", "grants")
                self.assertEqual((ok, reason), (False, "audience_organisation"))
        rejected = (
            ("A database of ~700 funding schemes", "<title>{}</title><p>Applications are open for software.</p>"),
            ("All About Grants Podcasts", "<title>{}</title><p>Applications are open for software.</p>"),
            ("eBPF announces grant recipients", "<title>{}</title><p>Applications are open for software.</p>"),
        )
        for name, template in rejected:
            with self.subTest(name=name):
                ok, reason, _ = admit_candidate(
                    template.format(name), "https://example.org/grant", "grants",
                )
                self.assertFalse(ok)
                self.assertIn(reason, {"directory_page", "news_page"})

    def test_page_verified_grant_and_biomedical_seed_both_survive_merge(self):
        url = "https://futo.example/grants"
        html = (
            "<title>FUTO Grants</title>"
            "<p>Applications are open for software development and computing projects.</p>"
        )
        admitted, rejected = admit_seeds(
            "grants", [self._seed(url)],
            lambda _url: (200, url, html, ""),
            lambda _url: True,
        )
        self.assertEqual(rejected, [])
        self.assertEqual(len(admitted), 1)
        self.assertTrue(admitted[0]["tech_ok"])
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "grants.json"
            path.write_text(json.dumps([self._seed(
                "https://autism.example/research",
                programme_name="Autism Research Initiative",
            )]), encoding="utf-8")
            merged, stats = merge_generated_seeds(
                "grants", admitted, path, now="2026-10-10T00:00:00Z",
            )
        self.assertEqual(sorted(seed["programme_name"] for seed in merged),
                         ["Autism Research Initiative", "FUTO Grants"])
        self.assertEqual(stats["merge_dropped"], 0)

    def test_admitted_seed_takes_the_page_stated_organiser_over_its_host(self):
        url = "https://futo.org/grants"
        named = ('<title>FUTO Grants</title><meta property="og:site_name" content="FUTO">'
                 "<p>Applications are open for software development and computing projects.</p>")
        plain = named.replace('<meta property="og:site_name" content="FUTO">', "")
        for html, organiser in ((named, "FUTO"), (plain, "futo.org")):
            with self.subTest(organiser=organiser):
                admitted, _ = admit_seeds("grants", [self._seed(url, organizer="futo.org")],
                                          lambda _url, h=html: (200, url, h, ""), lambda _url: True)
                self.assertEqual(admitted[0]["organizer"], organiser)

    def test_grants_in_every_field_admitted_and_generic_lists_rejected(self):
        cases = (
            ("The Hope Funds for Cancer Research postdoctoral fellowship", True),
            ("Microsoft Research Faculty Fellowship Grant", False),
            ("Funding schemes and travel grant opportunities for postdocs", False),
            ("Sentry Open Source Grant", True),
            ("a16z Open Source AI Grant program", True),
        )
        for name, expected in cases:
            html = "<title>{}</title><h1>{}</h1><p>Applications are open.</p>".format(name, name)
            with self.subTest(name=name):
                ok, reason, admitted_name = admit_candidate(
                    html, "https://example.org/{}".format(name.lower().replace(" ", "-")), "grants",
                )
                self.assertEqual(ok, expected)
                if expected:
                    self.assertEqual(admitted_name, name)
                else:
                    self.assertIn(reason, {"directory_page", "no_name", "audience_faculty"})

    def test_merge_expires_seed_older_than_56_days(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "fellowships.json"
            now = datetime(2026, 10, 10, tzinfo=timezone.utc)
            old = (now - timedelta(days=60)).isoformat().replace("+00:00", "Z")
            path.write_text(json.dumps([self._seed("https://example.org/old", last_seen=old)]), encoding="utf-8")
            merged, stats = merge_generated_seeds(
                "fellowships", [], path, now=now,
            )
            self.assertEqual(merged, [])
            self.assertEqual(stats["expired"], 1)

    def test_merge_keeps_a_seed_its_own_page_still_confirms(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "fellowships.json"
            now = datetime(2026, 10, 10, tzinfo=timezone.utc)
            old = (now - timedelta(days=60)).isoformat().replace("+00:00", "Z")
            recent = (now - timedelta(days=3)).isoformat()
            path.write_text(json.dumps([
                dict(self._seed("https://example.org/confirmed", last_seen=old, programme_name="Alpha Fellowship"),
                     last_confirmed=recent),
                dict(self._seed("https://example.org/stale", last_seen=old, programme_name="Beta Fellowship"),
                     last_confirmed=(now - timedelta(days=70)).isoformat()),
            ]), encoding="utf-8")
            merged, stats = merge_generated_seeds("fellowships", [], path, now=now)
            self.assertEqual([m["official_url"] for m in merged], ["https://example.org/confirmed"])
            self.assertEqual(stats["expired"], 1)

    def test_merge_zero_successful_fetch_does_not_expire(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "fellowships.json"
            now = datetime(2026, 10, 10, tzinfo=timezone.utc)
            old = (now - timedelta(days=60)).isoformat().replace("+00:00", "Z")
            path.write_text(json.dumps([self._seed("https://example.org/old", last_seen=old)]), encoding="utf-8")
            merged, stats = merge_generated_seeds(
                "fellowships", [], path, successful_fetches=0, now=now,
            )
            self.assertEqual(len(merged), 1)
            self.assertEqual(stats["expired"], 0)

    def test_markdown_link_extraction(self):
        self.assertEqual(
            parse_markdown_links("[AI Fellowship](https://example.org/ai-fellowship)"),
            [("https://example.org/ai-fellowship", "AI Fellowship")],
        )
        self.assertIn(
            ("https://example.org/bare-fellowship", "Bare Fellowship"),
            parse_markdown_links("- Bare Fellowship https://example.org/bare-fellowship"),
        )

    def test_grant_candidates_reject_github_lists_and_awesome_names(self):
        candidates = [
            self.candidate("Awesome Developer Grants", "https://grants.example/awesome-list"),
            self.candidate("Open Source Grant", "https://github.com/example/awesome-grants"),
            self.candidate("Real Open Source Grant", "https://official.example/grant"),
        ]
        seeds = candidates_to_seeds("grants", candidates, [])
        self.assertEqual([seed["programme_name"] for seed in seeds], ["Real Open Source Grant"])
        self.assertTrue(_is_github_list_url("https://github.com/example/repo/blob/main/README.md"))
        self.assertTrue(_is_github_list_url("https://awesome.example/awesome-list"))

    def test_news_style_names_are_rejected_generically(self):
        for name in (
            "First recipients of GitHub Grants for Open Source have been announced!",
            "Announcing the Open Source Grant",
            "Introducing the Developer Grant",
            "Open Source Grants have been announced",
        ):
            with self.subTest(name=name):
                self.assertTrue(_is_news_style_name(name))
                ok, reason, _ = admit_candidate(
                    "<title>{}</title><p>Applications are open for software.</p>".format(name),
                    "https://official.example/grant", "grants",
                )
                self.assertFalse(ok)
                self.assertIn(reason, {"news_page", "no_name"})

    def test_seed_name_cleanup_strips_labels_and_dangling_parentheses(self):
        self.assertEqual(_clean_seed_name("Sequoia Open Source Fellowship URL"), "Sequoia Open Source Fellowship")
        # markdown-table rows scraped as one string: [date |] status | org/state | NAME | amount | ...
        self.assertEqual(_clean_seed_name("| Rolling (FAFSA ASAP) | | \u2705 **[OPEN]** | Nevada | Governor Guinn Millennium Scholarship | Up to $10,000 | NV resident"),
                         "Governor Guinn Millennium Scholarship")
        self.assertEqual(_clean_seed_name("Jul 5, 2026 | | \u2705 [OPEN] | Jane Street | FTTP \u2014 Deadline: Rolling | Paid | Students"),
                         "FTTP")
        # row that does not follow the shape, or whose name cell is the (clipped) last one, keeps the raw text
        self.assertIn("|", _clean_seed_name("Jul 9, 2026 | --- ## Rising Freshmen | Opportunities"))
        self.assertIn("|", _clean_seed_name("Oct 13, 2026 | | \u2705 [OPEN] | Org | Clipped Nam"))
        self.assertEqual(_clean_seed_name("Mozilla Technology Fund (MTF"), "Mozilla Technology Fund")
        self.assertEqual(
            _clean_seed_name("Faculty Early Career Development Program (CAREER"),
            "Faculty Early Career Development Program",
        )

    def test_seed_identities_ignore_requested_url_variants_and_name_punctuation(self):
        self.assertEqual(_seed_name_key("Open-Source Grant!"), _seed_name_key("open source grant"))
        self.assertEqual(
            _seed_url_key("HTTP://WWW.Example.org/program/?utm_source=x&cycle=2026"),
            _seed_url_key("https://example.org/program"),
        )

    def test_merge_deduplicates_name_or_url_using_earliest_first_seen(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "grants.json"
            path.write_text(json.dumps([
                self._seed(
                    "https://www.sequoiacap.com/oss",
                    programme_name="Sequoia Open Source Fellowship",
                    first_seen="2026-01-01T00:00:00Z",
                ),
                self._seed(
                    "https://other.example/duplicate?source=hub",
                    programme_name="Sequoia Open Source Fellowship URL",
                    first_seen="2026-02-01T00:00:00Z",
                ),
            ]), encoding="utf-8")
            merged, _stats = merge_generated_seeds(
                "grants", [], path, now="2026-10-10T00:00:00Z",
            )
        self.assertEqual(len(merged), 1)
        self.assertEqual(merged[0]["programme_name"], "Sequoia Open Source Fellowship")
        self.assertEqual(merged[0]["first_seen"], "2026-01-01T00:00:00Z")

        self.assertEqual(
            _clean_seed_name(
                "1 Swedish Institute Scholarships for Global Professionals ![#adff6e]( `Masters` Jan Swedish Institute Sweden"
            ),
            "Swedish Institute Scholarships for Global Professionals",
        )
        self.assertEqual(
            _clean_seed_name(
                "Sequoia Open Source Fellowship _agnostic_, global active Sequoia Capital (USA)"
            ),
            "Sequoia Open Source Fellowship",
        )

    def test_clean_seed_name_uses_link_cell_from_markdown_table_row(self):
        self.assertEqual(
            _clean_seed_name(
                "| status | [Sequoia Open Source Fellowship](https://sequoiacap.com/oss) | global |"
            ),
            "Sequoia Open Source Fellowship",
        )

    def test_html_anchor_in_markdown_table_extraction(self):
        markdown = "| Name | Link |\n| --- | --- |\n| <a href=\"https://example.org/table-fellowship\">Table Fellowship</a> | listed |"
        self.assertIn(
            ("https://example.org/table-fellowship", "Table Fellowship"),
            parse_markdown_links(markdown),
        )

    def test_csv_row_uses_name_as_title(self):
        csv_text = "name,url\nCSV Fellowship,https://example.org/csv-fellowship\n"
        self.assertEqual(
            parse_csv_links(csv_text),
            [("https://example.org/csv-fellowship", "CSV Fellowship")],
        )

    def test_extensionless_raw_markdown_and_headerless_csv(self):
        self.assertIn(
            ("https://example.org/raw-research", "Raw Research"),
            parse_document_links(
                "- Raw Research https://example.org/raw-research",
                "https://gist.githubusercontent.com/example/id/raw",
            ),
        )
        self.assertEqual(
            parse_csv_links("CSV Research,https://example.org/csv-research\n"),
            [("https://example.org/csv-research", "CSV Research")],
        )

    def test_csv_bare_url_extraction(self):
        links = parse_bare_urls(
            'Name, Link\n"Fellowship", https://example.org/fellowship/,\n'
            'Other, https://example.org/other).\n'
        )
        self.assertEqual(links, [
            ("https://example.org/fellowship/", ""),
            ("https://example.org/other", ""),
        ])

    def test_generic_and_short_anchors_are_dropped(self):
        candidates = [
            self.candidate("Apply now", "https://one.example/apply"),
            self.candidate("More", "https://two.example/more"),
            self.candidate("abc", "https://three.example/abc"),
            self.candidate("Good Fellowship", "https://four.example/program"),
        ]
        seeds = candidates_to_seeds("research", candidates, [])
        self.assertEqual([seed["programme_name"] for seed in seeds], ["Good Fellowship"])

    def test_social_and_aggregator_hosts_are_dropped(self):
        candidates = [
            self.candidate("Twitter Programme", "https://twitter.com/example/program"),
            self.candidate("Linked Programme", "https://www.linkedin.com/company/program"),
            self.candidate("Repository Programme", "https://github.com/org/repo"),
            self.candidate("Actual Programme", "https://program.example/apply"),
        ]
        seeds = candidates_to_seeds("research", candidates, [])
        self.assertEqual([seed["programme_name"] for seed in seeds], ["Actual Programme"])

    def test_tracking_params_fragment_and_existing_url_are_handled(self):
        candidate = self.candidate(
            "Tracked Fellowship",
            "HTTPS://WWW.Example.COM/path/?utm_source=x&fbclid=z&keep=yes#section",
        )
        existing = [{"official_url": "https://already.example/program"}]
        seeds = candidates_to_seeds(
            "research",
            [candidate, self.candidate("Duplicate", "https://already.example/program/?gclid=x")],
            existing,
        )
        self.assertEqual(len(seeds), 1)
        self.assertEqual(seeds[0]["official_url"], "https://www.example.com/path?keep=yes")
        self.assertEqual(seeds[0]["allowed_path_hints"], ["path"])

    def test_duplicate_keeps_higher_source_count(self):
        candidates = [
            self.candidate("Lower Name", "https://example.org/program?utm_medium=x", 1),
            self.candidate("Higher Name", "https://example.org/program", 4),
        ]
        seeds = candidates_to_seeds("research", candidates, [])
        self.assertEqual(len(seeds), 1)
        self.assertEqual(seeds[0]["programme_name"], "Higher Name")

    def test_per_host_cap_and_max_total(self):
        candidates = [
            self.candidate("Example One", "https://same.example/one", 10),
            self.candidate("Example Two", "https://same.example/two", 9),
            self.candidate("Example Three", "https://same.example/three", 8),
            self.candidate("Other One", "https://other.example/one", 7),
            self.candidate("Other Two", "https://other.example/two", 6),
        ]
        seeds = candidates_to_seeds("research", candidates, [], max_per_host=2, max_total=3)
        self.assertEqual(len(seeds), 3)
        self.assertLessEqual(sum("same.example" in seed["official_url"] for seed in seeds), 2)
        self.assertEqual(seeds[0]["programme_name"], "Example One")

    def test_ids_are_deterministic_and_schema_is_canonical(self):
        candidates = [
            self.candidate("Root Programme", "https://www.Root.Example/", 2),
            self.candidate("Path Programme", "https://path.example/a/b/c#x", 5),
        ]
        first = candidates_to_seeds("community", candidates, [])
        second = candidates_to_seeds("community", candidates, [])
        self.assertEqual(first, second)
        for seed in first:
            self.assertEqual(set(seed), {
                "source_id", "programme_id", "programme_name", "organizer",
                "official_url", "allowed_path_hints", "check_cadence",
            })
            self.assertTrue(all(seed[field] for field in (
                "source_id", "programme_id", "programme_name", "organizer",
                "official_url", "check_cadence",
            )))
            self.assertIsInstance(seed["allowed_path_hints"], list)
            self.assertTrue(all(isinstance(item, str) for item in seed["allowed_path_hints"]))
            self.assertTrue(seed["official_url"].startswith(("http://", "https://")))
        self.assertEqual(first[0]["allowed_path_hints"], ["a/b/c"])

    def test_max_total_is_hard_cap(self):
        candidates = [self.candidate("Programme {}".format(i), "https://{}.example/apply".format(i), 1) for i in range(10)]
        self.assertEqual(len(candidates_to_seeds("research", candidates, [], max_total=4)), 4)
    def test_new_category_seed_ids_and_static_registry_paths(self):
        for category, prefix in (
            ("fellowships", "hub-fellowships-"),
            ("scholarships", "hub-scholarships-"),
        ):
            seeds = candidates_to_seeds(
                category,
                [self.candidate("Useful {}".format(category), "https://official.example/{}/apply".format(category))],
                [],
            )
            self.assertEqual(len(seeds), 1)
            self.assertTrue(seeds[0]["source_id"].startswith(prefix))
            self.assertEqual(_default_hubs_path(category).name, {
                "fellowships": "fellowship_directories.json",
                "scholarships": "scholarship_directories.json",
            }[category])

    def test_directory_terms_do_not_change_research_policy(self):
        research_terms, _ = _policy("research")
        directory_terms, _ = _policy("fellowships")
        self.assertIsNone(research_terms.search("grant award scholarship"))
        self.assertIsNotNone(directory_terms.search("grant award scholarship program"))

    def test_wide_list_categories_read_every_link_of_a_hub_and_keep_every_seed(self):
        from categories import hub_seeds as module
        for category in ("fellowships", "scholarships", "grants", "research"):
            with self.subTest(category=category):
                self.assertEqual(module.run_limits(category), (400, 1500))
        for category in ("startup_founder", "community", "open_source"):
            with self.subTest(category=category):
                self.assertEqual(module.run_limits(category), (25, 200))

    def test_wide_list_hub_yields_more_than_25_seeds_in_one_run(self):
        hubs = [{"hub_id": "office", "url": "https://fellowships.university.example/list",
                 "category": "scholarships", "type": "hub", "added_at": "2026-12-19T00:00:00Z"}]
        found = [Candidate(
            "https://funder{}.example/scholarship".format(index),
            {"office": ("https://fellowships.university.example/list", "Funder {} Scholarship".format(index))},
        ) for index in range(60)]
        with tempfile.TemporaryDirectory() as directory:
            hubs_path = Path(directory) / "hubs.json"
            hubs_path.write_text(json.dumps(hubs), encoding="utf-8")
            with patch.object(research_harvest, "discover_candidates",
                              return_value=(found, {"office": "processed"}, {"office": "ok"}, {"office": 60}, 0, 0)):
                seeds = generate("scholarships", hubs_path, [], out_path=Path(directory) / "out.json")
        self.assertEqual(len(seeds), 60)
        self.assertTrue(all(seed["official_url"].startswith("https://funder") for seed in seeds))

    def test_university_host_directory_seed_needs_an_external_audience(self):
        from categories import hub_seeds as module

        class Reader:
            def __init__(self, pages):
                self.pages, self.read = pages, []

            def fetch(self, url, headers=None):
                self.read.append(url)
                body = self.pages.get(url)
                if body is None:
                    return FetchResult("failed", status=None, final_url=url, body="", reason="URLError")
                return FetchResult("live", status=200, final_url=url, body=body)

        external = "https://grad.other.edu/funding/visiting-fellowship"
        internal = "https://grad.other.edu/funding/dean-fellowship"
        silent = "https://research.other.edu/funding/summer-fellowship"
        unread = "https://www.other.edu/funding/travel-fellowship"
        funder = "https://www.funder.org/fellowship"
        reader = Reader({
            external: "<main><h1>Visiting Fellowship</h1><p>Open to applicants from any university. Apply by March 1.</p></main>",
            internal: "<main><h1>Dean Fellowship</h1><p>Open to currently enrolled students only. Apply by March 1.</p></main>",
            silent: "<main><h1>Summer Fellowship</h1><p>Apply by March 1.</p></main>",
        })
        seeds = [{"official_url": url} for url in (external, internal, silent, unread, funder)]
        kept, reasons = module.university_audience_gate("fellowships", seeds, reader)
        self.assertEqual([seed["official_url"] for seed in kept], [external, funder])
        self.assertEqual(reasons, {"audience_internal": 1, "audience_unknown": 1, "university_page_unread": 1})
        self.assertNotIn(funder, reader.read)
        # Research programmes on university hosts are what research lists link: no page read, all kept.
        kept, reasons = module.university_audience_gate("research", seeds, Reader({}))
        self.assertEqual(len(kept), 5)
        self.assertEqual(reasons, {})

    def test_university_gate_marks_entrants_and_refuses_members_lists_and_ambassadors(self):
        from categories import hub_seeds as module

        class Reader:
            def __init__(self, pages):
                self.pages = pages

            def fetch(self, url, headers=None):
                return FetchResult("live", status=200, final_url=url, body=self.pages[url])

        page = "<main><h1>{}</h1><p>{}</p></main>".format
        entrants = "https://www.example.edu/math/brenneman-scholarship"
        members = "https://www.example.edu/eng/stem-scholars"
        listing = "https://www.example.edu/math/scholarships"
        ambassadors = "https://www.example.edu/student-ambassadors"
        reader = Reader({
            entrants: page("Brenneman Math Scholarship", "Incoming freshmen majoring in math may apply by March 1."),
            members: page("STEM Scholars Award", "Current and incoming students may apply by March 1."),
            listing: page("Mathematics Department Scholarships", "Prospective students may apply by March 1 for "
                          "these awards."),
            ambassadors: page("Student Ambassadors", "Students lead campus tours. Apply by March 1."),
        })
        kept, reasons = module.university_audience_gate(
            "scholarships", [{"official_url": url} for url in (entrants, members, listing)], reader)
        self.assertEqual(kept, [{"official_url": entrants, "scope": "institution_entrants"}])
        self.assertEqual(reasons, {"audience_members": 1, "list_page": 1})
        kept, reasons = module.university_audience_gate("community", [{"official_url": ambassadors}], reader)
        self.assertEqual((kept, reasons), ([], {"audience_unknown": 1}))

    def test_directory_seed_takes_the_kind_its_name_names(self):
        from categories import hub_seeds as module
        self.assertEqual(module.kind_of("fellowships", "Critical Language Scholarship"), "scholarships")
        self.assertEqual(module.kind_of("fellowships", "Mayo Clinic Summer Undergraduate Research Fellowship"), "research")
        self.assertEqual(module.kind_of("fellowships", "Hertz Fellowship"), "fellowships")
        self.assertEqual(module.kind_of("fellowships", "Boren Awards"), "fellowships")
        self.assertEqual(module.kind_of("scholarships", "Ford Foundation Dissertation Fellowship"), "fellowships")
        self.assertEqual(module.kind_of("grants", "Wenner-Gren Dissertation Fieldwork Grant"), "grants")
        self.assertEqual(module.kind_of("grants", "Newcombe Doctoral Dissertation Fellowship"), "fellowships")
        # Research lists keep their seeds; community words never move a seed.
        self.assertEqual(module.kind_of("research", "Summer Research Fellowship"), "research")
        self.assertEqual(module.kind_of("research", "Amgen Scholarship"), "research")
        self.assertEqual(module.kind_of("fellowships", "Student Ambassador Program"), "fellowships")
        # An internship programme (its name names no other kind) is routed to internship_programmes.
        self.assertEqual(module.kind_of("fellowships", "Free Software Foundation Summer Internship Program"),
                         "internship_programmes")
        self.assertEqual(module.kind_of("scholarships", "Internship Program"), "internship_programmes")
        self.assertEqual(module.kind_of("grants", "OECD Internship Programme"), "internship_programmes")
        self.assertEqual(module.kind_of("scholarships", "Summer Internship Scholarship"), "scholarships")
        self.assertEqual(module.kind_of("fellowships", "Scholarship for study or internship abroad"), "scholarships")
        self.assertEqual(module.kind_of("fellowships", "Summer Research Internship"), "research")
        self.assertEqual(module.kind_of("fellowships", "Research Internship Program"), "research")
        self.assertEqual(module.kind_of("fellowships", "Internship Program Fellowship"), "fellowships")
        self.assertEqual(module.kind_of("research", "Summer Internship Program"), "research")
        self.assertEqual(module.kind_of("internship_programmes", "Summer Internship Program"), "internship_programmes")
        moved = module.recategorised({"source_id": "hub-fellowships-x-1", "programme_id": "fellowships-hub-x-1",
                                      "programme_name": "A Scholarship"}, "fellowships", "scholarships")
        self.assertEqual((moved["source_id"], moved["programme_id"]), ("hub-scholarships-x-1", "scholarships-hub-x-1"))

    def test_routed_seed_moves_to_its_category_file_and_leaves_the_list_category(self):
        hubs = [{"hub_id": "office", "url": "https://fellowships.university.example/list",
                 "category": "fellowships", "type": "hub", "added_at": "2026-12-19T00:00:00Z"}]
        found = [Candidate(url, {"office": ("https://fellowships.university.example/list", name)}) for url, name in (
            ("https://funder-a.example/fellowship", "Funder A Fellowship"),
            ("https://funder-b.example/scholarship", "Funder B Scholarship"),
        )]
        with tempfile.TemporaryDirectory() as directory:
            hubs_path = Path(directory) / "hubs.json"
            hubs_path.write_text(json.dumps(hubs), encoding="utf-8")
            own = Path(directory) / "fellowships.json"
            # An older run filed the scholarship as a fellowship.
            own.write_text(json.dumps([self._seed("https://funder-b.example/scholarship",
                                                  programme_name="Funder B Scholarship")]), encoding="utf-8")
            with patch.object(research_harvest, "discover_candidates",
                              return_value=(found, {"office": "processed"}, {"office": "ok"}, {"office": 2}, 0, 0)):
                seeds = generate("fellowships", hubs_path, [], out_path=own)
            moved = json.loads((Path(directory) / "scholarships.json").read_text(encoding="utf-8"))
        self.assertEqual([seed["official_url"] for seed in seeds], ["https://funder-a.example/fellowship"])
        self.assertEqual([seed["official_url"] for seed in moved], ["https://funder-b.example/scholarship"])
        self.assertTrue(moved[0]["programme_id"].startswith("scholarships-hub-"))

    def _carried_run(self, own_seeds, other_files=None, found=()):
        """One fellowships hub run whose list yields ``found`` (url, name) while the file holds ``own_seeds``."""
        hubs = [{"hub_id": "office", "url": "https://fellowships.university.example/list",
                 "category": "fellowships", "type": "hub", "added_at": "2026-12-19T00:00:00Z"}]
        candidates = [Candidate(url, {"office": ("https://fellowships.university.example/list", name)})
                      for url, name in found]
        with tempfile.TemporaryDirectory() as directory:
            folder = Path(directory)
            (folder / "hubs.json").write_text(json.dumps(hubs), encoding="utf-8")
            own = folder / "fellowships.json"
            own.write_text(json.dumps(own_seeds), encoding="utf-8")
            for stem, seeds in (other_files or {}).items():
                (folder / (stem + ".json")).write_text(json.dumps(seeds), encoding="utf-8")
            with patch.object(research_harvest, "discover_candidates", return_value=(
                    candidates, {"office": "processed"}, {"office": "ok"}, {"office": len(candidates)}, 0, 0)):
                generate("fellowships", folder / "hubs.json", [], out_path=own)
            return {path.stem: json.loads(path.read_text(encoding="utf-8"))
                    for path in folder.glob("*.json") if path.stem != "hubs"}

    def test_carried_over_seed_takes_the_kind_its_name_names(self):
        # Wooster: filed as a fellowship by a run before routing existed; this run does not list it again.
        wooster = self._seed("https://connect.wooster.edu/register", source_id="hub-fellowships-wooster-1",
                             programme_id="fellowships-hub-wooster-1",
                             programme_name="Presidential Scholarship - Incoming First-Year Students",
                             first_seen="2026-10-18T11:17:33Z", last_seen="2026-12-06T15:46:03Z")
        files = self._carried_run([wooster], found=[("https://funder-a.example/fellowship", "Funder A Fellowship")])
        self.assertEqual([s["official_url"] for s in files["fellowships"]], ["https://funder-a.example/fellowship"])
        moved = files["scholarships"]
        self.assertEqual([s["official_url"] for s in moved], ["https://connect.wooster.edu/register"])
        self.assertEqual((moved[0]["programme_id"], moved[0]["source_id"]),
                         ("scholarships-hub-wooster-1", "hub-scholarships-wooster-1"))
        # not seen by this run: it keeps its own dates (it ages out on its own schedule)
        self.assertEqual((moved[0]["first_seen"], moved[0]["last_seen"]), ("2026-10-18T11:17:33Z", "2026-12-06T15:46:03Z"))

    def test_carried_over_seed_with_an_ambiguous_or_own_kind_name_stays(self):
        from categories import hub_seeds as module
        keep = [self._seed("https://a.example/both", programme_name="Fellowship and Scholarship Program"),
                self._seed("https://b.example/surf", programme_name="Summer Research Fellowship"),
                self._seed("https://c.example/intern", programme_name="Summer Internship Scholarship"),
                self._seed("https://d.example/hertz", programme_name="Hertz Fellowship"),
                self._seed("https://e.example/boren", programme_name="Boren Awards")]
        self.assertEqual(module.carried_moves("fellowships", keep), {})
        # the run's own list categories only: research, startup, community ... files are never re-routed
        self.assertEqual(module.carried_moves("research", [self._seed("https://f.example/s",
                                                                      programme_name="Amgen Scholarship")]), {})
        # a seed already in the right file stays where it is
        self.assertEqual(module.carried_moves("scholarships", [self._seed("https://g.example/s",
                                                                          programme_name="Goldwater Scholarship")]), {})
        files = self._carried_run(keep)
        self.assertEqual(sorted(s["official_url"] for s in files["fellowships"]),
                         sorted(s["official_url"] for s in keep))
        self.assertNotIn("scholarships", files)

    def test_carried_internship_programme_moves_to_its_own_file(self):
        from categories import hub_seeds as module
        fsf = self._seed("https://www.fsf.org/volunteer/internships", source_id="hub-fellowships-fsf-1",
                         programme_id="fellowships-hub-fsf-1",
                         programme_name="Free Software Foundation Summer Internship Program")
        abroad = self._seed("https://a.example/abroad", programme_name="Scholarship for study or internship abroad")
        both = self._seed("https://c.example/both", programme_name="Research Internship Program")
        moves = module.carried_moves("fellowships", [fsf, abroad, both])
        # the scholarship that names internship moves by the existing scholarship rule, never as an internship
        self.assertEqual(sorted(moves), ["internship_programmes", "scholarships"])
        self.assertEqual([s["official_url"] for s in moves["scholarships"]], ["https://a.example/abroad"])
        # a research-internship name is not an internship programme: it keeps the existing research/stay rule
        self.assertNotIn("https://c.example/both", [s["official_url"] for s in moves["internship_programmes"]])
        files = self._carried_run([fsf, both])
        moved = files["internship_programmes"]
        self.assertEqual([s["official_url"] for s in moved], ["https://www.fsf.org/volunteer/internships"])
        self.assertEqual((moved[0]["programme_id"], moved[0]["source_id"]),
                         ("internship_programmes-hub-fsf-1", "hub-internship_programmes-fsf-1"))
        self.assertEqual([s["official_url"] for s in files["fellowships"]], ["https://c.example/both"])
        # a seed already in internship_programmes.json is never moved again
        self.assertEqual(module.carried_moves("internship_programmes", [fsf]), {})

    def test_carried_move_never_duplicates_a_seed_of_the_target_file(self):
        url = "https://funder-b.example/scholarship"
        carried = self._seed(url, programme_name="Funder B Scholarship", programme_id="fellowships-hub-b",
                             first_seen="2026-11-01T00:00:00Z", last_seen="2026-12-01T00:00:00Z")
        there = self._seed(url, programme_name="Funder B Scholarship", programme_id="scholarships-hub-b",
                           first_seen="2026-10-01T00:00:00Z", last_seen="2026-12-10T00:00:00Z")
        files = self._carried_run([carried], other_files={"scholarships": [there]})
        self.assertEqual(files["fellowships"], [])
        self.assertEqual([(s["official_url"], s["programme_id"]) for s in files["scholarships"]],
                         [(url, "scholarships-hub-b")])

    def test_carried_move_skips_a_seed_the_category_health_suppresses(self):
        from categories import hub_seeds as module
        dead = self._seed("https://dead.example/scholarship", programme_name="Dead Scholarship", dead_strikes=5)
        self.assertEqual(module.carried_moves("fellowships", [dead], health={}), {})
        alive = self._seed("https://alive.example/scholarship", programme_name="Alive Scholarship")
        self.assertEqual(list(module.carried_moves("fellowships", [alive], health={})), ["scholarships"])
        # this run's own seeds are placed by split_by_kind, never twice
        self.assertEqual(module.carried_moves("fellowships", [alive], keep_keys=[module._seed_key(alive)]), {})

    def test_github_hub_cap_is_150_and_other_hub_cap_is_25(self):
        def candidates(hub_id):
            return [Candidate(
                "https://official{}.example/fellowship".format(index),
                {hub_id: ("https://github.com/owner/list" if hub_id == "github" else "https://directory.example/list", "Fellowship {}".format(index))},
            ) for index in range(151)]

        github_hub = [{"hub_id": "github", "url": "https://github.com/owner/list"}]
        regular_hub = [{"hub_id": "regular", "url": "https://directory.example/list"}]
        self.assertEqual(len(_capped_candidates(candidates("github"), github_hub, 25)), 150)
        self.assertEqual(len(_capped_candidates(candidates("regular"), regular_hub, 25)), 25)

        fixtures = [
            ("https://example.org/blog/program", "url_pattern"),
            ("https://amazon.jobs/jobs/123", "url_pattern"),
            ("https://example.org/2023/07/program", "url_pattern"),
        ]
        for url, reason in fixtures:
            with self.subTest(url=url):
                ok, actual, _ = admit_candidate(
                    "<h1>Summer Fellowship</h1><p>Apply now</p>", url, "research"
                )
                self.assertFalse(ok)
                self.assertEqual(actual, reason)

    def test_admission_rejects_article_json_ld_and_meta(self):
        json_ld = '<script type="application/ld+json">{"@type":"JobPosting"}</script>'
        ok, reason, _ = admit_candidate(
            json_ld + "<h1>Engineering Internship</h1><p>Apply</p>",
            "https://example.org/internship", "research",
        )
        self.assertFalse(ok)
        self.assertEqual(reason, "article_or_job")
        ok, reason, _ = admit_candidate(
            '<meta property="og:type" content="article">'
            '<meta property="article:published_time" content="2026-03-01T10:00:00Z">'
            '<h1>Summer Fellowship</h1><p>Apply</p>',
            "https://example.org/fellowship", "research",
        )
        self.assertFalse(ok)
        self.assertEqual(reason, "article_or_job")

    def test_admission_og_article_without_publication_time_is_a_page(self):
        # A CMS default og:type on a standing programme page is not a news post.
        _ok, reason, _ = admit_candidate(
            '<meta property="og:type" content="article"><title>Summer Research Fellowship</title>'
            "<h1>Summer Research Fellowship</h1><p>Apply by March 1. Open to computer science students.</p>",
            "https://example.org/fellowship", "research",
        )
        self.assertNotEqual(reason, "article_or_job")

    def test_admission_rejects_generic_name(self):
        ok, reason, _ = admit_candidate(
            "<h1>Research</h1><p>Apply now</p>",
            "https://example.org/research", "research",
        )
        self.assertFalse(ok)
        self.assertEqual(reason, "no_name")

    def test_admission_programme_signal_can_come_from_h1_only(self):
        ok, reason, name = admit_candidate(
            "<title>ETH Zurich</title><h1>Doctoral Fellowship</h1>"
            "<p>Computer science research. Apply now</p>",
            "https://official.example/doctoral-opportunity", "fellowships",
        )
        self.assertTrue(ok)
        self.assertEqual(reason, "admitted")
        self.assertEqual(name, "Doctoral Fellowship")

    def test_admission_programme_signal_can_come_from_url_path_only(self):
        ok, reason, name = admit_candidate(
            "<title>ETH Zurich</title><h1>ETH Zurich</h1>"
            "<p>Computer science research. Apply now</p>",
            "https://official.example/phd-fellowship", "fellowships",
        )
        self.assertTrue(ok)
        self.assertEqual(reason, "admitted")
        self.assertEqual(name, "ETH Zurich")

    def test_admission_rejects_bare_organization_without_programme_signal(self):
        ok, reason, _ = admit_candidate(
            "<title>ETH Zurich</title><h1>ETH Zurich</h1>"
            "<p>Computer science research. Apply now</p>",
            "https://official.example/education", "fellowships",
        )
        self.assertFalse(ok)
        self.assertIn(reason, {"no_name", "no_programme_signal"})

    def test_admission_rejects_missing_application_signal(self):
        ok, reason, _ = admit_candidate(
            "<h1>Summer Fellowship</h1><p>About this computer science opportunity</p>",
            "https://example.org/fellowship", "research",
        )
        self.assertFalse(ok)
        self.assertEqual(reason, "no_application_signal")

    def test_admission_accepts_and_cleans_names(self):
        ok, reason, name = admit_candidate(
            "<title>MLH Fellowship | Major League Hacking</title>"
            "<p>Software engineering. Apply now</p>",
            "https://example.org/fellowship", "research",
        )
        self.assertTrue(ok)
        self.assertEqual(reason, "admitted")
        self.assertEqual(name, "MLH Fellowship")
        ok, reason, name = admit_candidate(
            "<h1>Founder Fuel - accelerator</h1><p>Technology startups. Apply</p>",
            "https://example.org/founder-fuel", "startup_founder",
        )
        self.assertTrue(ok)
        self.assertEqual(reason, "admitted")
        self.assertEqual(name, "Founder Fuel - accelerator")

    def test_admission_names_prefer_title_segments_over_slogans(self):
        fixtures = [
            (
                "<title>Oxygen Accelerator | Apply</title>"
                "<h1>EUR21,000 per team in exchange for 8% equity</h1>"
                "<p>Technology startups. Apply now</p>",
                "https://oxygen.example/program",
                "Oxygen Accelerator",
            ),
            (
                "<title>Founder Fuel | Canada's leading venture accelerator</title>"
                "<h1>We are Canada's leading venture accelerator</h1>"
                "<p>Technology startups. Apply</p>",
                "https://founderfuel.example/program",
                "Founder Fuel",
            ),
            (
                "<title>MLH Fellowship - Major League Hacking</title>"
                "<h1>Learn software engineering through open source projects.</h1>"
                "<p>Apply</p>",
                "https://mlh.example/fellowship",
                "MLH Fellowship",
            ),
            (
                "<title>Bhumi Fellowship | Two years. One Classroom. Influence Change.</title>"
                "<h1>Two years. One Classroom. Influence Change.</h1>"
                "<p>Software engineering. Apply</p>",
                "https://bhumi.example/fellowship",
                "Bhumi Fellowship",
            ),
            (
                "<title>Acerca de - 52 Parindey Fellowship</title>"
                "<h1>Acerca de</h1><p>Research fellowship. Apply</p>",
                "https://parindey.example/fellowship",
                "52 Parindey Fellowship",
            ),
            (
                "<title>Adivasi Awaaz Fellowship - For- Digital Storytelling</title>"
                "<h1>For- Digital Storytelling</h1><p>Apply</p>",
                "https://adivasi.example/fellowship",
                "Adivasi Awaaz Fellowship",
            ),
        ]
        for html, url, expected in fixtures:
            with self.subTest(url=url):
                ok, reason, name = admit_candidate(html, url, "research")
                self.assertTrue(ok)
                self.assertEqual(reason, "admitted")
                self.assertEqual(name, expected)

    def test_admission_uses_open_graph_candidates_in_order(self):
        ok, reason, name = admit_candidate(
            "<title>About | Apply</title>"
            '<meta property="og:site_name" content="Open Source Fellowship">'
            '<meta property="og:title" content="Open Source Fellowship | Apply">'
            "<h1>Welcome to our programme</h1><p>Apply now</p>",
            "https://opensource.example/fellowship", "open_source",
        )
        self.assertTrue(ok)
        self.assertEqual(reason, "admitted")
        self.assertEqual(name, "Open Source Fellowship")

    def test_admission_rejects_pages_with_only_slogans(self):
        ok, reason, name = admit_candidate(
            "<title>Two years. One Classroom. Influence Change.</title>"
            "<h1>Learn software engineering through open source projects.</h1>"
            "<p>Welcome to our site.</p>",
            "https://slogans.example/program", "research", "Welcome",
        )
        self.assertFalse(ok)
        self.assertEqual(reason, "no_name")
        self.assertEqual(name, "")

    def test_admission_admits_every_field_and_tech_is_a_signal_only(self):
        from categories.hub_seeds import page_tech_signal
        fixtures = [
            ("<title>Software Engineering Fellowship</title><p>Apply now</p>", True, True),
            ("<title>Arts Scholarship</title><p>Apply now</p>", True, False),
            ("<title>TOPS Louisiana Scholarship</title><p>Apply now</p>", True, False),
            ("<title>Assistant Professor Fellowship</title><p>Apply now</p>", False, False),
        ]
        for html, expected, tech in fixtures:
            with self.subTest(html=html):
                ok, reason, name = admit_candidate(html, "https://official.example/program", "scholarships")
                self.assertEqual(ok, expected, reason)
                if ok:
                    self.assertEqual(page_tech_signal(html, "scholarships", name), tech)
                else:
                    self.assertEqual(reason, "audience_faculty")

    def test_admission_form_hosts_have_positive_and_negative_cases(self):
        blocked = (
            "https://tally.so/r/example",
            "https://forms.gle/example",
            "https://docs.google.com/forms/d/e/example/viewform",
            "https://typeform.com/to/example",
            "https://airtable.com/app/example",
            "https://jotform.com/123",
            "https://surveymonkey.com/r/example",
            "https://linktr.ee/example",
        )
        for url in blocked:
            with self.subTest(url=url):
                ok, reason, _ = admit_candidate(
                    "<title>Software Fellowship</title><p>Apply now</p>", url, "research"
                )
                self.assertFalse(ok)
                self.assertEqual(reason, "blocked_form_host")
        ok, reason, _ = admit_candidate(
            "<title>Software Fellowship</title><p>Apply now</p>",
            "https://official.example/software-fellowship", "research",
        )
        self.assertTrue(ok)
        self.assertEqual(reason, "admitted")

    @patch("core.seed_filters._admission_today", return_value=datetime(2026, 6, 1).date())
    def test_admission_stale_year_has_past_and_current_or_future_cases(self, _today):
        fixtures = (
            ("<title>Summer Research Fellowship Program 2022</title><p>Apply now</p>", False),
            ("<title>Summer Research Fellowship Program 2026</title><p>Apply now</p>", True),
            ("<title>Summer Research Fellowship Program 2027</title><p>Apply now</p>", True),
            ("<title>Summer Research Fellowship 2022</title><p>Apply for 2026</p>", False),
        )
        for html, expected in fixtures:
            with self.subTest(html=html):
                ok, reason, _ = admit_candidate(
                    html, "https://official.example/summer-fellowship", "research"
                )
                self.assertEqual(ok, expected)
                if not expected:
                    self.assertEqual(reason, "stale_year")
        ok, reason, _ = admit_candidate(
            "<title>Summer Research Fellowship Program</title><p>Apply now</p>",
            "https://official.example/summer-fellowship-2025", "research",
        )
        self.assertFalse(ok)
        self.assertEqual(reason, "stale_year")

    def test_founding_year_is_not_a_cycle_year(self):
        from core import seed_filters as sf
        self.assertIsNone(sf._merge_seed_filter_reason(
            "scholarships", "SWE Example Memorial Scholarship (Est. 2008)",
            "https://swe.org/scholarships/example-memorial-scholarship-est-2008/"))
        self.assertIsNone(sf._merge_seed_filter_reason(
            "scholarships", "Example Foundation Scholarship, established in 1995", "https://x.example/s"))
        self.assertEqual(sf._merge_seed_filter_reason(
            "scholarships", "Example Scholarship 2023 (Est. 2008)", "https://x.example/s"), "stale_year")

    def _stale_on(self, today, title, url="https://x.example/programme", h1=""):
        from datetime import date
        from unittest import mock
        from core import seed_filters as sf
        with mock.patch.object(sf, "_admission_today", return_value=date.fromisoformat(today)):
            return sf._admission_is_stale_year(title, h1, url)

    def test_ended_season_of_current_year_is_stale(self):
        self.assertTrue(self._stale_on("2026-12-16", "Summer 2026 Internship Program"))
        self.assertTrue(self._stale_on("2026-12-16", "2026 Summer Internship Program"))
        self.assertFalse(self._stale_on("2026-05-01", "Summer 2026 Internship Program"))
        self.assertTrue(self._stale_on("2026-12-16", "Fall 2026 Fellowship"))
        self.assertTrue(self._stale_on("2026-12-16", "Autumn 2026 Fellowship"))
        self.assertTrue(self._stale_on("2026-06-01", "Spring 2026 Fellowship"))
        self.assertFalse(self._stale_on("2026-12-16", "Winter 2026 Fellowship"))
        self.assertFalse(self._stale_on("2026-12-16", "Summer 2027 Internship Program"))

    def test_ended_season_in_url_slug_and_h1_but_not_body(self):
        url = "https://x.example/summer-2026-internship-program"
        self.assertTrue(self._stale_on("2026-12-16", "Internship Program", url))
        self.assertFalse(self._stale_on("2026-05-01", "Internship Program", url))
        self.assertTrue(self._stale_on("2026-12-16", "Internship Program", h1="Summer 2026 Internship"))
        ok, reason, _ = admit_candidate(
            "<title>Internship Program</title><p>Our summer 2026 cohort has ended</p>",
            "https://official.example/internship-program", "research",
        )
        self.assertNotEqual(reason, "stale_year")

    def test_ended_month_cycle_is_stale_only_in_simple_forms(self):
        self.assertTrue(self._stale_on("2026-12-16", "March 2026 Intake"))
        self.assertFalse(self._stale_on("2026-02-01", "March 2026 Intake"))
        self.assertFalse(self._stale_on("2026-12-16", "March 2026 Programme"))
        self.assertTrue(self._stale_on("2026-12-16", "Programme", "https://x.example/march-2026"))
        self.assertFalse(self._stale_on("2026-12-16", "Programme", "https://x.example/december-2026"))

    def test_founding_year_not_read_as_season_year(self):
        self.assertFalse(self._stale_on("2026-12-16", "Summer Fellowship (Est. 2026)"))
        self.assertFalse(self._stale_on("2026-12-16", "Summer Fellowship", "https://x.example/summer-est-2026"))

    def test_admission_stale_year_uses_title_and_heading_not_body(self):
        ok, reason, _ = admit_candidate(
            "<title>Summer Research Fellowship Programme 2021</title>"
            "<h1>Summer Research Fellowship Programme</h1>"
            "<nav>Applications for 2026</nav><p>Apply now</p>",
            "https://official.example/summer-research-fellowship-2021", "research",
        )
        self.assertFalse(ok)
        self.assertEqual(reason, "stale_year")
        ok, reason, _ = admit_candidate(
            "<title>Summer Research Fellowship Programme 2021</title>"
            "<h1>Summer Research Fellowship Programme 2026</h1><p>Apply now</p>",
            "https://official.example/summer-research-fellowship-2021", "research",
        )
        self.assertFalse(ok)
        self.assertEqual(reason, "stale_year")

    def test_admission_programme_word_and_directory_cases(self):
        rejected = (
            "IISER-K Summer Research Programme 2025",
            "ETH Zurich",
            "Fellowship Finder",
        )
        for title in rejected:
            with self.subTest(title=title):
                ok, _reason, _ = admit_candidate(
                    "<title>{}</title><h1>{}</h1>"
                    "<p>Computer science research. Apply now</p>".format(title, title),
                    "https://official.example/{}".format(title.casefold().replace(" ", "-")),
                    "fellowships",
                )
                self.assertFalse(ok)

        admitted = (
            "NVIDIA Graduate Fellowship",
            "Thiel Fellowship",
            "Google PhD fellowship program",
            "GEM Fellowship",
            "ACM Doctoral Dissertation Award",
            "KDE Mentorship",
            "WorldQuant BRAIN",
            "GREAT Program",
        )
        for title in admitted:
            with self.subTest(title=title):
                page_evidence = (
                    "WorldQuant BRAIN is a research program for students. "
                    if title == "WorldQuant BRAIN" else ""
                )
                ok, reason, name = admit_candidate(
                    "<title>{}</title><h1>{}</h1><p>{}Computer science research. "
                    "Apply now</p>".format(title, title, page_evidence),
                    "https://official.example/{}".format(title.casefold().replace(" ", "-")),
                    "fellowships",
                )
                self.assertTrue(ok)
                self.assertEqual(reason, "admitted")
                self.assertEqual(name, title)

    def test_admission_rejects_exact_stale_form_and_ambassador_examples(self):
        fixtures = (
            ("Summer Research Fellowship Programme 2021", "https://official.example/program", "stale_year"),
            ("Facebook Fellowship 101 - Previous outline for basics for PhDs", "https://official.example/fellowship", "stale_year"),
            ("GHC Scholarships", "https://official.example/2019-student-academic/scholarships", "stale_year"),
            ("Codechef Representative Program", "https://official.example/representative-program", "ambassador"),
            ("Apple PhD fellowship in AI/ML", "https://official.example/apple-scholars-aiml-2024", "stale_year"),
            ("Dell Campus Ambassador", "https://official.example/campus-ambassador", "ambassador"),
            ("ServiceNow Campus Leaders — Deadline: Rolling Ambassador Program", "https://official.example/campus-leaders", "ambassador"),
            ("NSF Dristtributed Research Experiences for Undergraduates (DREU)", "https://jotform.com/242948236029866", "blocked_form_host"),
        )
        for title, url, expected_reason in fixtures:
            with self.subTest(title=title):
                ok, reason, _ = admit_candidate(
                    "<title>{}</title><p>Apply now</p>".format(title), url, "research",
                )
                self.assertFalse(ok)
                self.assertEqual(reason, expected_reason)

    def test_admission_form_host_checks_final_url(self):
        ok, reason, _ = admit_candidate(
            "<title>Software Fellowship</title><p>Apply now</p>",
            "https://official.example/software-fellowship", "research",
            effective_url="https://forms.gle/example",
        )
        self.assertFalse(ok)
        self.assertEqual(reason, "blocked_form_host")

    def test_admission_keeps_expected_technical_fellowships_and_scholarships(self):
        fixtures = (
            ("NVIDIA Graduate Fellowship", "https://nvidia.example/graduate-fellowships"),
            ("Google PhD Fellowship", "https://google.example/phd-fellowship"),
            ("Women Techmakers Scholarship by Google", "https://womentechmakers.example/scholars"),
        )
        for title, url in fixtures:
            with self.subTest(title=title):
                ok, reason, name = admit_candidate(
                    "<title>{}</title><p>Computer science research. Apply now</p>".format(title), url, "scholarships",
                )
                self.assertTrue(ok)
                self.assertEqual(reason, "admitted")
                self.assertEqual(name, title)

    def test_community_admits_developer_student_club_and_ambassador(self):
        ok, reason, name = admit_candidate(
            "<title>Google Developer Student Clubs Lead</title>"
            "<p>Developer community applications. Apply now</p>",
            "https://developers.google.com/community/gdsc",
            "community",
        )
        self.assertTrue(ok)
        self.assertEqual(reason, "admitted")
        self.assertEqual(name, "Google Developer Student Clubs Lead")

        ok, reason, _ = admit_candidate(
            "<title>Google Campus Ambassador</title><p>Computer science. Apply now</p>",
            "https://google.example/campus-ambassador",
            "fellowships",
        )
        self.assertFalse(ok)
        self.assertEqual(reason, "ambassador")
    def test_merge_skips_generated_seed_after_two_dead_strikes(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "research.json"
            dead = self._seed("https://example.org/dead", dead_strikes=2)
            path.write_text(json.dumps([dead]), encoding="utf-8")
            merged, stats = merge_generated_seeds(
                "research", [dead], path, now="2026-10-10T00:00:00Z",
            )
        self.assertEqual(merged, [])
        self.assertEqual(stats["dead_skipped"], 1)


class MarkdownTableRowTests(unittest.TestCase):
    def test_table_rows_split_into_cells_and_name_is_first_descriptive_cell(self):
        text = (
            "| Name | Link | Deadline |\n|---|---|---|\n"
            "| **Google PhD Fellowship** | https://research.google/programs-and-events/phd-fellowship/ | Oct 2026 |\n"
            "| NSF GRFP | [Apply](https://www.nsfgrfp.org/) | Oct 21 |\n"
            "| [Hertz Fellowship](https://www.hertzfoundation.org/the-fellowship/) | Dec 2026 |\n"
        )
        links = dict(research_harvest.parse_markdown_links(text))
        self.assertEqual(links["https://research.google/programs-and-events/phd-fellowship/"], "Google PhD Fellowship")
        self.assertEqual(links["https://www.nsfgrfp.org/"], "NSF GRFP")
        self.assertEqual(links["https://www.hertzfoundation.org/the-fellowship/"], "Hertz Fellowship")


try:
    from categories.hub_seeds import DIRECTORY_TERMS
except ImportError:
    from engine.categories.hub_seeds import DIRECTORY_TERMS


class UniversityAwardsHubTests(unittest.TestCase):
    FIXTURE = (
        "<ul><li><a href='https://www.marshallscholarship.org/'>Marshall Scholarship</a></li>"
        "<li><a href='https://www.rhodeshouse.ox.ac.uk/scholarships/the-rhodes-scholarship/'>Rhodes Scholarship</a></li>"
        "<li><a href='/about/staff'>Our staff</a></li>"
        "<li><a href='https://outlook.office365.com/book/x'>Schedule a meeting</a></li></ul>"
    )

    def test_university_listing_yields_external_official_candidates_only(self):
        hub = "https://honors.example.edu/awards/"
        found = [
            research_harvest.candidate_from_link(hub, href, anchor, candidate_terms=DIRECTORY_TERMS)
            for href, anchor in research_harvest.parse_html_links(self.FIXTURE)
        ]
        self.assertEqual([url for url in found if url], [
            "https://www.marshallscholarship.org/",
            "https://www.rhodeshouse.ox.ac.uk/scholarships/the-rhodes-scholarship/",
        ])

    def test_shipped_directory_files_load(self):
        root = Path(__file__).resolve().parents[1] / "categories"
        for category, name in (("fellowships", "fellowship_directories.json"), ("scholarships", "scholarship_directories.json")):
            hubs = research_harvest.load_hubs(root / category / name, category=category, max_hubs=200)
            self.assertTrue(hubs)
