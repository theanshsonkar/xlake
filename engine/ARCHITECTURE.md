# Engine architecture

How the Xlake engine is built. Facts only. Python 3.12, standard library only.
Run everything from `engine/`: `python3 -m pipeline.<name>`.

## Packages
| Package | What it does |
|---|---|
| `core/` | Shared, mostly pure logic. Fetching and politeness (`webfetch`, `robots`, `cache`, `rendered`); text and dates (`pagetext`, `opportunity_text`, `jobmeta`, `filters`); quality and trust (`quality`, `serving_quality`, `aggregators`, `official_link`, `linkcheck`, `retire`, `lifecycle`, `recheck`, `cycles`, `tiering`, `dedupe`); storage helpers (`shards`, `paths`); discovery helpers (`discovery`, `seed_filters`, `unstop_facts`). |
| `adapters/` | `boards.py`: one reader per job-board platform (Greenhouse, Lever, Ashby, Workable, Workday, SmartRecruiters, Personio, Recruitee, Keka, Amazon, Eightfold, SuccessFactors, Zoho, Darwinbox, Unstop as discovery). Full enumeration; errors are returned, never raised. `extractors.py`: role extraction from careers pages (fixture extractor offline). |
| `pipeline/` | Run scripts: `sweep` (job boards), `read_pages`, `read_url` (inspect one URL), `publish_supabase`, `sync_d1`, `sync_pages_d1`, `export_d1`, `rowshape` (standard row), registry tools (`resolve`, `resolve_companies`, `enumerate_boards`, `admit_boards`), crawl tools (`crawl`, `crawl_merge`, `crawl_review`), reports and checks (`run_checks`, `health_report`, `scorecard`, `coverage`, `shape_report`), shard tools (`shard_run`, `split_lake`, `official_links`), programme tools (`find_programmes`, `programme_owners`, `backfill_cycles`, `opening_dryrun`), `build_fixtures`. |
| `crawler/` | General crawler with memory between runs: `frontier` → `fetch` → `extract` → `score` → `store`, with `doors` (sitemaps, Common Crawl), `boards` (job boards it finds), `funding` (dated funding events), `pagerow`, `urls`. Driven by `run.py`. |
| `categories/` | One folder per category (`fellowships`, `scholarships`, `grants`, `research`, `hackathons`, `internships`, `open_source`, `startup_founder`, `community`) with its seeds, directories and hub lists. Shared: `programme_core.py`, `programme_enrich.py`, `hub_seeds.py`, `stem.py`. |
| `render/` | Node + Playwright script (`render_pages.mjs`) for JavaScript-heavy pages; output cached for the readers. |
| `tools/` | One-off maintenance scripts. |
| `data/` | Working data: `operations/` (registry, observations, verifications, run state), `crawler/` (seeds, deny lists), `benchmarks/`, `measure/`, `raw/` (private recordings), `serving_rules.json`, `official_link_rules.json`. Lake files are not committed. |

## Data flow
1. **Sources:** job-board APIs, official programme pages, directories and hubs, the general crawler, aggregators (discovery only).
2. **Collect:** the sweep (jobs), category collectors (programmes, hackathons, open source) or the crawler (pages).
3. **Merge:** the category shard is restored from S3, new reads are merged, then the shard is finalised (`shard_run finalize`: official-link recovery, lifecycle reconcile, cycles, link quality; dedupe and quality gates at serving).
4. **Store:** the shard is written back to S3 (canonical lake).
5. **Serve:** changed rows sync to Cloudflare D1 (`sync_d1`; crawler pages via `sync_pages_d1`). Categories also publish to the legacy Supabase `opportunities` table (`publish_supabase`); jobs publish there only when `SUPABASE_PUBLISH_JOBS` is on. Live D1 writes are switched by repo variables (`D1_SYNC_LIVE`, `D1_SYNC_LIVE_JOBS`); otherwise they run as a plan. A job shard writes its internships DB first, then jobs, within the per-leg write budget (reads are unchanged).
6. **Commit:** the bot commits operational files (`engine/data/operations/…`) back to git. Lake files are never committed.

## Row shape
`pipeline/rowshape.py` maps any raw row to one fixed 26-field view:
`id, type, title, org, logo, url, apply_url, status, deadline, opens, posted_at, last_deadline, next_cycle,
eligibility, level, skills, location, country, workplace, funding, funding_amount, currency, duration,
cost_to_apply, proof, last_checked`.
Required: `id, type, title, org, url, proof, last_checked`. Text values are capped at 300 characters, emails and
phones are scrubbed, `org`/`logo` are never a job board, descriptions are never emitted, dates are `YYYY-MM-DD`.
`url`/`apply_url` are never an aggregator link (`core/aggregators.official_first`, the one aggregator list): an
aggregator link is replaced by the row's official link, and a row with only aggregator links is not served
(`aggregator_only`; it stays in the lake, and `sync_d1` removes it from D1). A site found on an aggregator listing
(`official_site`) is a candidate, not a link, until `core/official_link.confirm` passes on its page.

Removal guards (`core/removal_guard.py`, used by `sync_d1` deletes and `publish_supabase` soft-retires) are a
backstop against a sharp drop in what is served. A removal is `rule` (still in the shard, withheld by a serving or
quality rule: `aggregator_only`, duplicates, quality-gate reasons), `hidden_already` (a liveness reason from
`core/lifecycle` and the store already hides the row: D1 status not served or deadline passed; Supabase retired
columns or deadline passed), `newly_unserved` (a liveness reason, still served) or `missing` (gone from the shard).
Rule and hidden_already removals are always applied; newly_unserved + missing are skipped when they exceed the
ratio (D1 30%, Supabase 50%) of the owned rows the store serves minus the rule removals. Plans print
`present=N (rule: reason=n, ...; hidden_already: n) newly_unserved=K (reason=k) missing=M guarded=G`.

Raw lake rows carry more fields, for example `lifecycle`, `lifecycle_at`, `lifecycle_reason`, `programme_status`, `source_kind`,
`listed_on`, `link_fail_count`, `cycles`, `first_seen`, `last_checked_at`.

## Liveness and trust components
| Module | Role |
|---|---|
| `core/retire.py` | Retires a job only when its board was read cleanly and the job is gone, or its board left the registry and it is unconfirmed for 21 days. A failed, partial or truncated read never retires. |
| `core/lifecycle.py` | Owns the one stored status field per row: `lifecycle` (`open`, `upcoming`, `unverified`, `closed`) with `lifecycle_at` (when the state last changed; the deadline for a deadline close) and `lifecycle_reason` (never on a live row). A row without `lifecycle` has no verdict and is never served. `transition(row, event)` is the only writer: a table maps (state, event) to the new state; `read_failed` is a no-op (`not_reconfirmed` applies it to closed rows a failed source did not return); `withdrawn` closes a live row and leaves an unverified row unverified. `cycle_predicted` moves a closed row to upcoming with `lifecycle_basis: predicted` (it needs a stored `cycle_prediction`; open/unverified raise); `prediction_expired` closes a predicted row (`lifecycle_reason` prediction_expired or prediction_withdrawn; a closed row stays closed; open, unverified or an observed upcoming row raise). Every other state-writing event drops `lifecycle_basis`, so a read overrides a prediction (`seen_open` always; `seen_closed` only on or after the expected opening or with a newer closed cycle, else it is a no-op that writes nothing); `read_failed` and `not_reconfirmed` keep it. `is_predicted(row)` is the reader. `initial` stamps a new parse record; `reconcile` runs at finalise and closes open/unverified rows whose ISO deadline has passed. `withheld(row)` is the one rule for rows whose `hidden_reason` says another row, category or nobody backs them (`NOT_SERVED_HIDDEN`): never served (`publish_supabase.is_serving`, used by every projection). Readers use `state(row)` and its predicates (`is_live_state`, `is_unverified`, `is_closed`, `is_active`, `servable`, `pending_confirmation` = unverified, `reason`). The Supabase `is_live` / `needs_confirmation` columns are derived by `legacy_columns(row)`. `programme_status` is not liveness: it records what the official page said (open, upcoming, closed, non_actionable); a parse record's `status_dated` says whether that status came with a date. Rows written before the single field carried flags (`is_live`, `needs_confirmation`) and dead stamps (`went_dead_at`, `liveness_reason`, `closed_reason`, `closed_at`); `migrate(row)` / `migrate_rows(rows)` map them to the single field on every lake load (`shards.read_rows` and the D1, Supabase and preview entry points) and drop the legacy keys; it is idempotent. `tests/test_lifecycle_writers.py` and `tests/test_lifecycle_readers.py` fail on any other read or write of these keys, and the readers test pins the D1/Supabase output against a stored golden. |
| `categories/programme_core.py` (hand verifications) | `data/operations/*_verifications.json` are human records (never edited by runs). Each run `recheck_official_urls` re-reads every record's official page and evidence pages (polite fetch) and returns a `RecheckResult`: `flags` (HTTP 404/410, or a `recheck_quote` page that lost all its quotes) and `reconfirmed` (official page and every evidence page read with HTTP 2xx and every quote found on the page it cites). `apply_verifications` treats a record as expired when `recheck_after` has passed and it was not reconfirmed in this run; a reconfirmed row carries `reconfirmed_at` and `verification_basis: auto_reconfirmed` (else `manual`). Nothing carries over: a run that cannot read the pages expires it again. Deadlines still close rows. Each collector logs `verification_summary category=… total valid expired reconfirmed still_expired flagged invalid`. |
| `core/official_link.py` + `pipeline/official_links.py` | Recovers official links for rows found on an aggregator. `core/official_link` (pure) extracts candidates from a listing (anchors, JSON-LD, meta; aggregator hosts from `core/aggregators`, other excluded hosts and word lists in `data/official_link_rules.json`), ranks them by organiser / declared domain / event-domain match, and `confirm`s a candidate page only when it names the opportunity (distinctive title tokens, fixed threshold) and the organiser; evidence is a quote of at most 300 characters, the URL and any stated deadline. `pipeline/official_links.recover` runs in every `shard_run finalize` (cap `XLAKE_OFFICIAL_LINK_FETCHES`, default 60 fetches per shard per run, robots respected): carries earlier records forward by listing URL, demotes an unconfirmed `official_site` that was served as `official_url`, re-applies confirmed records without fetching, and checks due rows (never-checked rows before retries, then stored candidate first, then nearest deadline; at most 2 candidate pages per row). A domain that refuses us (HTTP 429 once, or 403 twice with no good read in the run) is blocked for the rest of the run like robots: its rows are not fetched (`host_blocked`, record unchanged); nothing is bypassed. The record is `official_link` {`outcome`: confirmed, not_confirmed, no_candidate, fetch_failed, robots_blocked; `url`, `quote`, `listing`, `checked_at`, `retry_after`; for fetch_failed also `fail_count`, `reason`}; fetch_failed backs off 1 day, doubling per consecutive failure up to 30 days; the others are retried after 30 days. Confirmed rows get `official_url` and `source_kind: official`; the aggregator stays in `listed_on`. It never writes liveness. Logs `official_link category=… candidates=… confirmed=… not_confirmed=… no_candidate=… fetch_failed=… robots_blocked=… skipped_until=… retry_backoff=… deferred=… host_blocked=… … fail_hosts=<top 3 domain:count(reason)> blocked_hosts=…`. |
| `core/recheck.py` | When a programme seed is due again: daily if the deadline is within 14 days or unknown, weekly if farther or upcoming, monthly if closed. |
| `core/linkcheck.py` | Flags homepage, aggregator, vacancy and dead links (`link_dead` after two consecutive definite failures blocks serving). |
| `core/serving_quality.py` | Serving gate for non-job rows: title, seniority, hackathon and grant gates, plus dedupe. |
| `core/cycles.py` | Keeps up to 10 past cycles per recurring programme and predicts the next one when spacing is about a year. `settle_predictions` (in `finalize`, run clock, no fetches) serves a closed programme as a predicted next cycle only on official evidence: `cycle_history` (at least two past cycles about a year apart plus a quote from the official page) or `official_statement` (`opens_pattern`, a quoted "opens every year in …" sentence). Never from an aggregator URL, a withheld, duplicate or `discontinued` row, or a row closed for removal. Stored as `cycle_prediction` {status predicted/expired/withdrawn, basis, expected_opens, expected_opens_precision, expected_deadline, cycles_seen, evidence {quote, url}, based_on, predicted_on, expires_after}. Served only while the expected opening (expected_opens, else expected_deadline − 30 days) is after the run date and within 395 days; expires 30 days after it (or at the expected deadline) unless a page shows it live; a page still closed on or after the expected opening expires it; an ended prediction is not repeated until a newer past cycle is seen. The closed cycle's deadline moves to `last_deadline`. Projection: status `upcoming`, `expected_opens`/`expected_deadline` (D1), `next_cycle` "Predicted: …", `opens` null, proof = the evidence with `kind: next_cycle_prediction`; Supabase `programme_status: upcoming`, `deadline_basis: predicted_cycle`. Finalize prints `next_cycle: predicted= served_upcoming= expired= withdrawn=` and `next_cycle why_not:` (closed rows left closed, per first failing gate of `cycles.judge`: aggregator, withheld, duplicate, discontinued, deadline_ahead, no_history, one_cycle, history_spacing, no_quote, opening_past, beyond_horizon; plus `reason_not_predictable:<reason>` and `expired_before`). |

Lifecycle transitions (`core/lifecycle.TRANSITIONS`; "live" = open or upcoming from the row's facts, "—" = no-op, "raise" = `InvalidTransition`):

| from \ event | seen_open | seen_closed | deadline_passed | needs_confirmation | hidden | withdrawn | read_failed | cycle_predicted | prediction_expired |
|---|---|---|---|---|---|---|---|---|---|
| open | live | closed | closed | unverified | closed | closed | — | raise | raise |
| upcoming | live | closed | raise | unverified | closed | closed | — | — | closed if predicted, else raise |
| unverified | live | closed | closed | unverified | closed | unverified | — | raise | raise |
| closed | live | closed | closed | unverified | closed | closed | — | upcoming (predicted) | — |
| upcoming, predicted (`PREDICTED_OVERRIDES`) | live | — while the read agrees (before the expected opening, no closed-cycle deadline newer than `based_on`); else closed | raise | unverified | closed | closed | — | — | closed |
| `core/tiering.py` | How often each job board is swept, from what it produced: hot 6h, warm 3 days, cold weekly (unmeasured boards start cold), dormant monthly (8 clean sweeps, never one qualifying early-career role; back to hot when one appears), dead never (set by the resolver). `tier_for(history)` is the one function; boards are never deleted. |

## Workflows (`.github/workflows/`, times UTC)
| Workflow | When | What |
|---|---|---|
| `_category.yml` | reusable | restore shard → collect → finalise → S3 → publish/sync → commit operational files |
| `hackathons.yml` | every 6h (`7 */6 * * *`) | hackathons category |
| `fellowships.yml` / `scholarships.yml` / `grants.yml` / `research.yml` | daily 03:11 / 03:26 / 03:41 / 03:56 | programme categories |
| `open-source.yml` / `startup.yml` / `community.yml` | daily 04:11 / 04:26 / 04:41 | programme categories |
| `categories.yml` | manual | run all categories |
| `sweep.yml` | daily 01:17 (board sweep), 02:37 (page reader) | job boards, matrix by platform; one run at a time |
| `crawl.yml` | 02:23, 08:23, 14:23, 20:23 | general crawler |
| `data-health.yml` | daily 07:37 | health report, fails on problems |
| `checks.yml` | manual and dated one-off runs | SLO checks (`run_checks`) |
| `hub-seeds.yml` | Sundays 06:17 | generate seeds from hubs |
| `rendered-pages.yml` | Mondays 05:23 | render JavaScript pages |
| `discovery-refresh.yml` | Saturdays 03:43 and manual | board discovery: refresh names and Common Crawl leads (cached monthly), admit crawler + Common Crawl boards through `admit_boards` (verified live, early-career role required, cap 150 per run), summary in the job summary; manual dispatch can run `dry` |
| `migrate-shards.yml`, `diagnose-fellowships.yml` | manual | shard migration, diagnostics |

## Tests
Offline unit tests in `engine/tests/`: `python3 -m unittest discover -s tests` (from `engine/`).
`python3 -m pipeline.build_fixtures check` checks the recorded fixtures.

## Coverage benchmark
`data/benchmarks/<region>.json` (india, us, international) lists must-have programmes per category. `pipeline/coverage.py` gives each item one gap class: served, missing, hidden (aggregator_only), blocked (last official read 403/429/robots; `read_blocked` row label set in `programme_core.merge_programmes`), stale, wrong (`wrong:link|dates|no_deadline`), closed, withheld (other quality gate). Coverage % per region x category (core: scholarships, fellowships, research). `health_report --shards-dir` adds it to the daily report and appends compact numbers to the `coverage` key of the health-history snapshot; a missing shard is a failed check, low coverage never fails the job. Internships are matched against served D1 rows (one SELECT).
`pipeline/benchmark_seeds.py` turns benchmark items no seed covers into `generated_seeds/benchmark_<category>.json` (read by `programme_core.load_generated_seeds` like hub and finder seeds, `seed_origin: benchmark`, no cycle hints). It skips covered items, dead links, discontinued programmes and bare homepages of shared or big-organisation domains (`needs_deep_link`, printed for a manual deep link). Deterministic; `--check` fails if the files would change.
