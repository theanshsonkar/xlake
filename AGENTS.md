# AGENTS.md — Xlake engine

Rules for any AI working in this repo. `CLAUDE.md` has the 11 core rules; this file explains how to apply them.
How the engine is built: `engine/ARCHITECTURE.md`.

Private design docs and plans live in `../xlake-frontend/notes/` (read `ORCHESTRATION.md`, which starts
with what is active now and lists known traps, then `README.md`, `DECISIONS.md`, and the current phase in `ROADMAP.md`). Never copy plans, audits, strategy or known weaknesses into this public repo.

## How to work

### Build cleanly (rule 2)
- Fit new work into the existing modules. If it does not fit naturally, stop before coding and propose the refactor.
- Keep pure logic (in `core/`) apart from I/O (fetching, S3, Turso, D1, Supabase). Pure code gets offline unit tests.
- Fix rules, never individual rows. No per-site code: a new source type is a rule or a word list.

### Explicit state machines (rule 3)
- When status lives in several loose flags (for example `is_live`, `needs_confirmation`, `programme_status`,
  `went_dead_at`), move toward one explicit state field with one transition function and a test per transition.
- Judge every change by UX (people using the data), DX (people changing the code) and AX (AI agents using the
  data and the code). Don't break anything on the way: migrate in steps, keep old fields until readers move.

### Orchestration (rule 4)
- The main model (Opus) plans and reviews. Subagents do the coding, reading and checking.
- Up to 5 subagents at once, Sonnet or Haiku, effort medium: Sonnet for coding and checking, Haiku for simple
  reading, searching and summarising. Goal, task board and roles: `../xlake-frontend/notes/ORCHESTRATION.md`.
- A good default split: one agent writes the code, one writes or runs the tests, one reviews the diff.
- The main model reads every diff and the test result before anything is pushed.

### What you may do without asking (rule 6)
- Read, plan, code, test. Change CI and workflows.
- Change shared engine code (`core/`, `adapters/`, `pipeline/`) and trust logic, with tests. Say so in the commit.
- Change the board registry (`engine/data/operations/registry.json`), with a reason in the commit.
- Live runs: always dry-run first, report keep/retire counts per category, then run live. Be careful with
  `retire_force`: use it only when the dry-run shows the drop is real.

### Stop and ask the user first
- Deleting data, or files that hold data.
- Anything public-facing: directory listings, switching xlake.site to another site, deploying `next/`.
- Sending any email or message to anyone (agents only draft).
- Spending money or moving to a paid plan.
- When the clean way needs a refactor you were not asked for (rule 2).

### Fast feedback (rule 7)
- Never wait hours to learn if a change works. Prefer offline tests, fixtures, `pipeline.read_url URL` on one page,
  and small dry-runs (`-f dry_run=true`, a `limit`, one platform leg) before full runs.
- Keep CI fast on free GitHub Actions: cache what can be cached, split long jobs into matrix legs, run quick checks
  before slow ones.

## Guardrails
- Never fabricate opportunities, sources, dates or eligibility. Every row needs an official source URL and evidence from that page.
- A failed, blocked or partial read is not a closure. Only a successful read updates liveness.
- A source returning 0 rows, or a sharp drop, is treated as failed.
- Never bypass bot protection or robots.txt. Be polite (delays, caps).
- Never access or republish LinkedIn or Naukri. Never show a full description; link to the official source.
- Never create a second database for a category. The canonical lake lives in S3; Turso (and legacy Supabase) are serving projections; D1 (`xlake-community`) holds keys, usage, Offices, the write ledger, crawled pages and the community category.
- On divergence use `git pull --rebase` to keep the daily bot's data commits. Never `merge -s ours`, never force-push.

## Layout
- `engine/core/` shared code · `engine/adapters/` source integrations · `engine/pipeline/` run scripts
  (`python3 -m pipeline.<name>` from `engine/`) · `engine/crawler/` general crawler · `engine/categories/<category>/`
  category code · `engine/render/` JS page renderer · `engine/data/` local working data (lake files are not committed).
