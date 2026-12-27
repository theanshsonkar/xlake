# CLAUDE.md — Xlake engine

Read this whole file first. It is short on purpose. Then read `AGENTS.md`.

## Core rules (the same in every Xlake repo)
1. **Read order:** CLAUDE.md → AGENTS.md → private notes in `xlake-frontend/notes/`: `ORCHESTRATION.md` (starts with what is active now), `README.md`, `DECISIONS.md`, `ROADMAP.md` current phase. Settled decisions in DECISIONS.md are not reopened unless the user asks. Record new decisions there with date and reason.
2. **Build cleanly.** "Always build code cleanly, modularly, and with proper architecture and separation of concerns. Never simply bolt on a feature because I asked for it. If you can't find an easy way to build it naturally, and you'd recommend a refactor to make the whole thing clean, stop your work ahead of time and say so."
3. **Explicit state machines.** "Find all of the implicit state machines in my app. Make the best decision that will elevate all three: the user experience (UX), developer experience (DX), and agent experience (AX) always, without breaking anything." Standing rule: status tracked by several loose flags becomes one explicit state field with defined transitions and a test per transition.
4. **Orchestration:** the main model (Opus) plans and reviews every change before it is pushed; up to 5 subagents at once do the coding, reading and checking (Sonnet or Haiku, effort medium). Goal, task board and roles: `xlake-frontend/notes/ORCHESTRATION.md`, read it first in every session and after every context summary, and keep it up to date.
5. **Truth rules:** official-first (aggregators are discovery only, never the apply link, org or logo). Every fact has an official source and evidence. Never fabricate. A failed, blocked or partial read never closes or retires anything. A source returning 0 rows, or a sharp drop, is a failure. Respect robots.txt and bot protection; use polite delays. Never LinkedIn or Naukri. Never store personal emails or phones. Facts plus a neutral summary of 300 characters or less.
6. **Allowed without asking:** read, plan, code, test; live runs (always dry-run first and report keep/retire counts per category, then run live); board registry changes; shared engine and trust-logic changes (with tests, noted in the commit, and in DECISIONS.md if it is a decision); CI and workflow changes. **Ask the user first:** deleting data or files that hold data; public-facing launches (directory listings, switching xlake.site, deploying `next/`); sending any email or message (agents only draft); spending money or paid plans.
7. **Fast feedback:** never wait hours or days to learn if something works. Keep CI fast on free GitHub Actions: offline unit tests, caching, split/matrix jobs, small dry-run previews, quick checks before full runs.
8. **Git:** work directly on `main`. Every commit is authored and committed as the owner, **Ansh Sonkar** (identity in `xlake-frontend/notes/README.md`; set it with `git config user.name` / `user.email` before committing), with no AI co-author lines. Tests must pass before every push (a pre-push hook enforces this). `git pull --rebase origin main` before pushing. Never force-push. Never `merge -s ours` (it throws away the daily bot's data commits).
9. **Plans stay private:** strategy, plans, audits and known weaknesses live only in the private notes, never in this public repo.
10. **Talk plainly and briefly** to the user; they often read on a phone.
11. **No dead ends; make the warehouse real.** Judge every step by what users get: opportunities that are served, correct, and used by AIs, search engines, colleges and builders. Code written, or a score against our own lists, is not the goal. If three steps in a row give small gains, stop that line, write down why, and move to the next biggest gap or the next phase.

## This repo
- The data engine behind xlake.site. Python 3.12, standard library only, deterministic crawling and parsing: no LLM and no LLM API keys, by decision. The old page-reader step in `sweep.yml` is dormant code that skips without an `XLAKE_LLM_API_KEY`: do not set one or build on it.
- S3 holds the canonical lake (one shard per category). Turso serves the 9 opportunity databases (list: `engine/config/turso_dbs.txt`); the Cloudflare D1 database `xlake-community` holds API keys, usage, Offices, the write ledger, crawled pages and the community category. Supabase (`opportunities` table) is the legacy serving projection.
- How it is built: `engine/ARCHITECTURE.md`.
- Tests (offline): `cd engine && python3 -m unittest discover -s tests`
- Category workflows: `hackathons` (every 6h); `fellowships`, `scholarships`, `research` (twice daily); `grants`, `open-source`, `startup`, `community`, `internships-programmes` (daily). Dispatch: `gh workflow run <name>.yml -R theanshsonkar/xlake -f dry_run=true|false` (the default is false, a live run). For a rule or quality change use the read-only preview instead: `gh workflow run preview.yml -R theanshsonkar/xlake --ref <branch> -f category=<shard>|all` (push the change to a side branch first; previews are safe there, live runs go from `main` only). All workflows: the table in `engine/ARCHITECTURE.md`.
- Jobs and internships: `sweep.yml` (matrix legs, `-f platform=<leg>|all`). Only ONE sweep run at a time: a new dispatch waits for the running one, and a newer dispatch cancels the one waiting.
- General crawler: `crawl.yml` (every 6h).

## Data rules
- Store the organiser's official page and real application link. Aggregators (Unstop, Devpost, …) are discovery sources, recorded in `source_kind` / `listed_on`.
- A company or organiser name or logo is never an aggregator or job board.
- Don't copy long descriptions: facts plus a neutral 1–2 sentence summary (≤ 300 chars).
- Past-deadline rows are not served unless they are `upcoming` (next cycle).
- Never store personal emails or phones of organisers or users.
