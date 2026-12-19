"""Daily data-health report over the SERVED Cloudflare D1 databases.

D1 (one database per category) is the serving store; Supabase is legacy and is
no longer read here. Read-only, aggregate SQL only (COUNT/SUM/GROUP-free scans,
one query per database plus one narrow aggregator-link probe) to keep D1 rows
read low.

Per category (the D1 database name: jobs, internships, ... open_source) it
reports served count (status open/upcoming/listed/recheck_due and not past deadline),
status split, deadline/logo coverage, rows closing within 7 days, past-deadline
rows still stored open (hidden by the API, closed on the next sync; reported
only), served rows linking to an aggregator host, and stale
``last_checked``. It compares served counts with the previous report in
``data/operations/health_history.json`` and checks, through the GitHub Actions
API, that every category workflow has succeeded recently. Exit code 1 (so the
workflow fails and GitHub notifies the owner) when:

* a database read failed (a failed read is a failure, never a zero),
* a category serves 0 rows,
* a category's served count dropped more than 30% against the previous report,
* any served row's url/apply_url is on an aggregator host (must be 0),
* a category workflow has no successful run in the last 48 hours,
* the benchmark coverage check could not run (a programme shard is missing/unreadable or the
  internships read failed): never reported as 0% coverage.

Coverage (``--shards-dir``, see ``pipeline/coverage.py``): what % of the region x category
must-have benchmark we serve, plus the gap list. Coverage below target is reported only (targets
are not agreed). The compact result is appended to the daily history snapshot under ``coverage``
({region: {category: [served, total, tracked]}}); ``live`` already holds the served count per
category, so the snapshot records the served baseline too.

Deadline audit (same ``--shards-dir``, see ``pipeline/deadline_audit.py``): % of served deadlines
backed by their own evidence quote, per category, with misparse classes and examples. Snapshot key
``deadline_audit`` ({category: [ok, checked]}). A missing/unreadable shard is a FAILED check (a
problem), never 100%; a low % is reported only.

Discovery (same ``--shards-dir``, see ``pipeline/discovery_stats.py``): per programme category, served,
tech, confirmed-with-deadline, new in 7 days and served by seed origin. Snapshot key ``discovery``
({"cats": {category: [served, tech, confirmed, new_7d, new_7d_tech]}, "origin": {origin: served},
"unread": [category]}). An unreadable shard is "unread", not 0, and not a problem; low numbers never fail the
job. ``--discovery-trend`` prints today vs 7 days ago from the committed history (no S3, no secrets).

History compatibility: entries are ``{"ts":..., "live": {category: count}}``.
Keys are now the D1 database names. Older entries used Supabase groups; they
are mapped by ``LEGACY_KEYS`` (contribution and open-source-programmes both
sum into ``open_source``) so the drop check compares like with like. A key
with no previous value is never a drop. Categories whose read failed are left
out of the new history entry, so their last good value stays the baseline.

Environment: ``CLOUDFLARE_API_TOKEN``, ``CLOUDFLARE_ACCOUNT_ID`` (same as the
category workflows), and for the freshness check ``GITHUB_TOKEN`` +
``GITHUB_REPOSITORY``.
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import urllib.error
import urllib.request
from datetime import date, datetime, timedelta, timezone

from core import aggregators, backends, ledger_report, write_ledger
from core.aggregators import AGGREGATOR_HOSTS
from core.paths import OPERATIONS_DIR
from pipeline import benchmark_seeds, coverage
from pipeline import deadline_audit
from pipeline import discovery_stats
from pipeline import export_d1
from pipeline import store, sync_d1

HISTORY_PATH = os.path.join(OPERATIONS_DIR, "health_history.json")
HISTORY_KEEP = 60
GENERATED_SEEDS_DIR = os.path.join(OPERATIONS_DIR, "generated_seeds")
DROP_THRESHOLD = 0.30
DROP_MIN_PREVIOUS = 10  # ignore noise on tiny categories
CLOSING_DAYS = 7
STALE_CHECK_DAYS = 14
RUN_MAX_AGE_HOURS = 48
AGG_SAMPLE_LIMIT = 5000
UA = "Mozilla/5.0 (xlake-health-report)"
# Stored D1 statuses the API serves: the live and pending states, plus the pre-split
# ``unverified`` a row not rewritten yet still holds (counted as recheck_due).
SERVED_STATUSES = ("open", "upcoming", "listed", "recheck_due", "unverified")

# D1 database name -> workflow files whose success is expected within 48h (the internships
# DB is written by the board sweep and by the internship programmes category).
CATEGORY_WORKFLOWS = {
    "jobs": ("sweep.yml",),
    "internships": ("sweep.yml", "internships-programmes.yml"),
    "hackathons": ("hackathons.yml",),
    "open_source": ("open-source.yml",),
    "fellowships": ("fellowships.yml",),
    "scholarships": ("scholarships.yml",),
    "grants": ("grants.yml",),
    "research": ("research.yml",),
    "startup": ("startup.yml",),
    "community": ("community.yml",),
}


def expected_workflows():
    """Every workflow file the freshness check expects, once each, sorted."""
    return sorted({w for files in CATEGORY_WORKFLOWS.values() for w in files})


# Old (Supabase-era) history key -> D1 category key.
LEGACY_KEYS = {
    "job": "jobs", "internship": "internships", "hackathon": "hackathons",
    "contribution": "open_source", "open-source-programmes": "open_source",
    "fellowship": "fellowships", "scholarship": "scholarships", "grant": "grants",
    "startup-founder": "startup",
}
# Fields that do not apply to a category are reported as n/a rather than 0%.
NOT_APPLICABLE = {"jobs": {"deadline"}, "internships": {"deadline"}, "open_source": {"deadline"}}


def _parse_date(value):
    try:
        return date.fromisoformat(str(value)[:10])
    except (TypeError, ValueError):
        return None


def _parse_ts(value):
    try:
        parsed = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except (TypeError, ValueError):
        return None
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)


# --------------------------------------------------------------------------- #
# D1 reads (pure SQL builders + a thin client wrapper)
# --------------------------------------------------------------------------- #
def _status_list():
    return ",".join("'%s'" % s for s in SERVED_STATUSES)


def metrics_sql(today, now):
    """One aggregate query: every metric from a single scan of ``opportunities``."""
    t = today.isoformat()
    end = (today + timedelta(days=CLOSING_DAYS)).isoformat()
    cutoff = (now - timedelta(days=STALE_CHECK_DAYS)).isoformat(timespec="seconds")
    served = "status IN ({}) AND (deadline IS NULL OR deadline >= '{}')".format(_status_list(), t)
    return (
        "SELECT "
        "SUM(CASE WHEN {s} THEN 1 ELSE 0 END) AS served, "
        "SUM(CASE WHEN {s} AND status='open' THEN 1 ELSE 0 END) AS open_n, "
        "SUM(CASE WHEN {s} AND status='listed' THEN 1 ELSE 0 END) AS listed_n, "
        "SUM(CASE WHEN {s} AND status IN ('recheck_due','unverified') THEN 1 ELSE 0 END) AS recheck_due_n, "
        "SUM(CASE WHEN {s} AND status='upcoming' THEN 1 ELSE 0 END) AS upcoming_n, "
        "SUM(CASE WHEN {s} AND deadline IS NOT NULL THEN 1 ELSE 0 END) AS with_deadline, "
        "SUM(CASE WHEN {s} AND logo IS NOT NULL AND logo != '' THEN 1 ELSE 0 END) AS with_logo, "
        "SUM(CASE WHEN {s} AND deadline IS NOT NULL AND deadline <= '{e}' THEN 1 ELSE 0 END) AS closing_7d, "
        "SUM(CASE WHEN status IN ('open','listed','recheck_due','unverified') AND deadline IS NOT NULL "
        "AND deadline < '{t}' "
        "THEN 1 ELSE 0 END) AS past_deadline_pending, "
        "SUM(CASE WHEN {s} AND (last_checked IS NULL OR last_checked < '{c}') THEN 1 ELSE 0 END) AS stale "
        "FROM opportunities"
    ).format(s="(" + served + ")", e=end, t=t, c=cutoff)


# D1 (SQLite) refuses expressions deeper than 100 terms; each host adds two LIKE terms.
AGG_HOSTS_PER_QUERY = 20


def aggregator_sql(today, hosts=AGGREGATOR_HOSTS, limit=AGG_SAMPLE_LIMIT):
    """Loose SQL pre-filter (substring) for one chunk of hosts; the exact host test
    happens in Python."""
    likes = []
    for h in hosts:
        likes.append("LOWER(url) LIKE '%{}%'".format(h.replace("'", "")))
        likes.append("LOWER(apply_url) LIKE '%{}%'".format(h.replace("'", "")))
    return ("SELECT url, apply_url, id FROM opportunities WHERE status IN ({}) "
            "AND (deadline IS NULL OR deadline >= '{}') AND ({}) LIMIT {}"
            ).format(_status_list(), today.isoformat(), " OR ".join(likes), limit)


def aggregator_sqls(today, hosts=AGGREGATOR_HOSTS, per_query=AGG_HOSTS_PER_QUERY):
    """The pre-filter split into queries under D1's expression-depth limit."""
    hosts = tuple(hosts)
    return [aggregator_sql(today, hosts[i:i + per_query]) for i in range(0, len(hosts), per_query)]


def count_aggregator_rows(rows):
    """Exact test with the one official-first rule (organiser-run hosts such as
    fellowship.mlh.io are not aggregators)."""
    return sum(1 for r in rows if aggregators.is_aggregator_url(r.get("url") or "")
               or aggregators.is_aggregator_url(r.get("apply_url") or ""))


def _n(value):
    return int(value or 0)


def _pct(part, whole):
    return round(100.0 * part / whole, 1) if whole else 0.0


def category_metrics(name, row, aggregator_rows):
    """Turn the aggregate row into the report entry for one category."""
    served = _n(row.get("served"))
    na = NOT_APPLICABLE.get(name, set())
    return {
        "served": served,
        "live": served,  # history/drop key: served count
        "open": _n(row.get("open_n")),
        "listed": _n(row.get("listed_n")),
        "recheck_due": _n(row.get("recheck_due_n")),
        "upcoming": _n(row.get("upcoming_n")),
        "pct": {"deadline": None if "deadline" in na else _pct(_n(row.get("with_deadline")), served),
                "logo": _pct(_n(row.get("with_logo")), served)},
        "closing_7d": _n(row.get("closing_7d")),
        "past_deadline_pending": _n(row.get("past_deadline_pending")),
        "aggregator_links": count_aggregator_rows(aggregator_rows),
        "stale_last_checked": _n(row.get("stale")),
    }


def read_category(client, name, today, now):
    title = sync_d1.db_title(name)
    rows, _ = client.query(title, metrics_sql(today, now))
    if not rows:
        raise sync_d1.D1Error("empty aggregate result")
    agg_rows = {}
    for sql in aggregator_sqls(today):
        part, _ = client.query(title, sql)
        for r in part:  # a row can match hosts in two chunks
            agg_rows[r.get("id") or (r.get("url"), r.get("apply_url"))] = r
    return category_metrics(name, rows[0], list(agg_rows.values()))


def collect(client, today, now, names=export_d1.DB_NAMES):
    """-> (metrics, failures). A failed read is recorded in failures, never as 0."""
    metrics, failures = {}, {}
    for name in names:
        try:
            metrics[name] = read_category(client, name, today, now)
        except Exception as error:  # noqa: BLE001 - any read problem is a failed category
            failures[name] = str(error)[:300]
    return metrics, failures


def internships_sql(today):
    """The one coverage read of D1 internships: matching columns of served rows only."""
    return ("SELECT title, org, url, apply_url FROM opportunities WHERE status IN ({}) "
            "AND (deadline IS NULL OR deadline >= '{}')").format(_status_list(), today.isoformat())


class CoverageFailed(Exception):
    pass


def _read_shard(shards_dir, name):
    """-> (rows, '') or ([], why): a missing, unreadable or empty shard is a failed read."""
    paths = [os.path.join(shards_dir, f) for f in (name + ".json", name.replace("_", "-") + ".json")]
    if not any(os.path.exists(p) for p in paths):
        return [], "shard {} not found in {}".format(name, shards_dir)
    try:
        rows = coverage.load_category(shards_dir, name)
    except Exception as error:  # noqa: BLE001
        return [], "shard {} unreadable: {}".format(name, str(error)[:200])
    if not rows:
        return [], "shard {} has 0 rows".format(name)
    return rows, ""


def collect_coverage(client, shards_dir, today, bench_dir=coverage.BENCH_DIR, reads=None):
    """-> (results, percentages, failed {category: why}). A category whose input cannot be read
    (missing/empty shard, failed D1 read) is left out and named in ``failed``: it never looks
    like 0% coverage, and it does not hide the categories that could be read. Raises
    CoverageFailed when there are no benchmark items or no category could be read."""
    items = coverage.load_benchmarks(bench_dir)
    if not items:
        raise CoverageFailed("no benchmark items found")
    cats = sorted({i["category"] for i in items})
    rows_by_cat, failed = {}, {}
    for cat in cats:
        if cat in coverage.ROWS_FROM_D1:
            try:
                rows, _ = client.query(sync_d1.db_title(cat), internships_sql(today))
            except Exception as error:  # noqa: BLE001
                failed[cat] = "D1 {} read failed: {}".format(cat, str(error)[:200])
                continue
            rows_by_cat[cat] = rows
            continue
        rows, why = _read_shard(shards_dir, cat)
        if why:
            failed[cat] = why
            continue
        rows_by_cat[cat] = rows
    # A D1 category's explanation shard: unreadable is a failure, but D1 still decides served.
    for shard in coverage.explain_shards(rows_by_cat):
        rows, why = _read_shard(shards_dir, shard)
        if why:
            failed[shard] = why
            continue
        rows_by_cat[shard] = rows
    if not rows_by_cat:
        raise CoverageFailed("; ".join(failed.values()) or "no category readable")
    results = coverage.evaluate([i for i in items if i["category"] in rows_by_cat], rows_by_cat, today,
                                reads=reads)
    return results, coverage.percentages(results), failed


def normalize_live(live):
    """Map a history ``live`` dict (old or new keys) to D1 category keys (summing merges)."""
    out = {}
    for key, value in (live or {}).items():
        if not isinstance(value, int):
            continue
        new = LEGACY_KEYS.get(key, key)
        out[new] = out.get(new, 0) + value
    return out


def previous_live(history):
    """Latest known served count per category across history (like with like)."""
    merged = {}
    for entry in history or []:
        merged.update(normalize_live((entry or {}).get("live")))
    return merged


def detect_drops(current, previous, threshold=DROP_THRESHOLD, min_previous=DROP_MIN_PREVIOUS, skip=()):
    """Categories whose live count fell by more than ``threshold`` vs the last report.

    ``skip``: categories whose read failed (reported separately, not as a drop).
    A category with no previous value is never a drop.
    """
    drops = []
    for name, prev_live in (previous or {}).items():
        if name in skip or not isinstance(prev_live, int) or prev_live < min_previous:
            continue
        now_live = (current.get(name) or {}).get("live", 0)
        if now_live < prev_live * (1 - threshold):
            drops.append({"category": name, "previous": prev_live, "current": now_live,
                          "drop_pct": round(100.0 * (prev_live - now_live) / prev_live, 1)})
    return drops


class RunReadFailed(str):
    """A workflow's runs could not be read: a failed check, never "no success"."""


def check_workflow_freshness(runs_by_workflow, now=None, max_age_hours=RUN_MAX_AGE_HOURS):
    """``runs_by_workflow``: workflow file -> ISO time of last success, None (no success
    found) or RunReadFailed (the read failed; reported by ``evaluate`` instead)."""
    now = now or datetime.now(timezone.utc)
    stale = []
    for workflow, finished in sorted(runs_by_workflow.items()):
        if isinstance(finished, RunReadFailed):
            continue
        ts = _parse_ts(finished) if finished else None
        if ts is None or now - ts > timedelta(hours=max_age_hours):
            stale.append({"workflow": workflow, "last_success": finished})
    return stale


def evaluate(metrics, previous_live, workflow_runs, now=None, failures=None):
    problems = []
    failures = failures or {}
    for name, error in sorted(failures.items()):
        problems.append("D1 read FAILED for {}: {}".format(name, error))
    for name, m in sorted(metrics.items()):
        if m["served"] == 0:
            problems.append("{} serves 0 rows (treated as a failed read)".format(name))
    for drop in detect_drops(metrics, previous_live, skip=failures):
        problems.append("live count drop {category}: {previous} -> {current} (-{drop_pct}%)".format(**drop))
    for name, m in sorted(metrics.items()):
        # Rows still stored open/listed/recheck_due after their deadline are NOT served: every API read
        # path hides deadline < today. They close on the category's next sync, so this count is
        # reported (markdown + JSON) but is not a problem.
        if m.get("aggregator_links", 0) > 0:
            problems.append("served rows linking to an aggregator host in {}: {}".format(
                name, m["aggregator_links"]))
    for workflow, value in sorted((workflow_runs or {}).items()):
        if isinstance(value, RunReadFailed):
            problems.append("workflow run check FAILED for {}: {}".format(workflow, value))
    for item in check_workflow_freshness(workflow_runs, now):
        problems.append("workflow {workflow} has no success in {h}h (last: {last_success})".format(
            h=RUN_MAX_AGE_HOURS, **item))
    return problems


LEDGER_DAYS = 2  # today so far and yesterday (a full day)


def collect_ledger(client, now, days=LEDGER_DAYS):
    """-> ([(day, ledger_report.summarize)] oldest first, why). Reads the write ledger (one small read per
    day, in xlake-community). Reported only: an unreadable ledger is a note, never a problem."""
    out = []
    try:
        query = lambda sql, params: client.query(write_ledger.DB, sql, params)[0]  # noqa: E731
        for back in range(days - 1, -1, -1):
            day = write_ledger.utc_day(now - timedelta(days=back))
            out.append((day, ledger_report.summarize(write_ledger.read_day(query, day),
                                                     write_ledger.turso_cap_from_env())))
    except Exception as error:  # a missing table is an empty ledger; anything else is only reported
        if "no such table" in str(error).lower():
            return [(write_ledger.utc_day(now - timedelta(days=back)), ledger_report.summarize({}))
                    for back in range(days - 1, -1, -1)], None
        return [], str(error)[:160]
    return out, None


def render_markdown(metrics, problems, generated_at, failures=None, coverage_md=None, deadline_md=None,
                    discovery_md=None, ledger_md=None):
    def pct(v):
        return "n/a" if v is None else "{:.0f}%".format(v)
    lines = ["# Data health (D1)", "", "Generated {}".format(generated_at), ""]
    lines.append("**Status: {}**".format("FAIL" if problems else "OK"))
    for p in problems:
        lines.append("- {}".format(p))
    lines += ["", "| category | served | open | listed | recheck due | upcoming | deadline | logo "
              "| closing 7d | past-deadline | aggregator links | stale >14d |",
              "|---|--:|--:|--:|--:|--:|--:|--:|--:|--:|--:|--:|"]
    for name in sorted(metrics):
        m = metrics[name]
        p = m["pct"]
        lines.append("| {} | {} | {} | {} | {} | {} | {} | {} | {} | {} | {} | {} |".format(
            name, m["served"], m["open"], m["listed"], m["recheck_due"], m["upcoming"], pct(p["deadline"]),
            pct(p["logo"]), m["closing_7d"], m["past_deadline_pending"], m["aggregator_links"],
            m["stale_last_checked"]))
    for name in sorted(failures or {}):
        lines.append("| {} | READ FAILED | | | | | | | | | | |".format(name))
    if coverage_md:
        lines += ["", coverage_md.replace("# Coverage benchmark", "## Coverage benchmark", 1)]
    if deadline_md:
        lines += ["", deadline_md.replace("# Deadline audit", "## Deadline audit", 1).replace("\n### ", "\n#### ")]
    if discovery_md:
        lines += ["", discovery_md.replace("# Programme discovery", "## Programme discovery", 1)]
    if ledger_md:
        lines += ["", "## Write budget (rows written per UTC day, from the write ledger)", "", ledger_md]
    return "\n".join(lines) + "\n"


# --------------------------------------------------------------------------- #
# IO
# --------------------------------------------------------------------------- #
def _http_json(url, headers):
    req = urllib.request.Request(url, headers=dict(headers, **{"User-Agent": UA}))
    with urllib.request.urlopen(req, timeout=60) as response:
        return json.load(response)


RUN_PAGES = 5  # 100 runs a page; stop early once every workflow is found or runs are too old


def _http_detail(error):
    detail = str(error)
    if isinstance(error, urllib.error.HTTPError):
        try:
            detail += " " + error.read(300).decode("utf-8", "replace")
        except Exception:  # noqa: BLE001
            pass
    return detail[:300]


def fetch_workflow_runs(repo, token, workflows, fetch=_http_json, now=None, max_age_hours=RUN_MAX_AGE_HOURS):
    """workflow file -> ISO ``updated_at`` of the latest successful run on main, None when
    none in the window, or RunReadFailed for every workflow when the runs can't be read.
    One paged listing of the repo's successful runs (not one call per workflow): the
    GITHUB_TOKEN rate limit is per repository and shared with every other workflow."""
    headers = {"Accept": "application/vnd.github+json", "Authorization": "Bearer " + token}
    now = now or datetime.now(timezone.utc)
    since = (now - timedelta(hours=max_age_hours)).strftime("%Y-%m-%dT%H:%M:%SZ")
    wanted = set(workflows)
    result = {w: None for w in wanted}
    for page in range(1, RUN_PAGES + 1):
        url = ("https://api.github.com/repos/{}/actions/runs?status=success&branch=main"
               "&created=%3E%3D{}&per_page=100&page={}").format(repo, since, page)
        try:
            runs = fetch(url, headers).get("workflow_runs") or []
        except Exception as error:  # noqa: BLE001 - an unreadable listing is a failed check
            detail = _http_detail(error)
            print("warning: could not read workflow runs: {}".format(detail), file=sys.stderr)
            return {w: RunReadFailed(detail) for w in wanted}
        for run in runs:  # newest first
            name = os.path.basename(run.get("path") or "")
            if name in wanted and result[name] is None:
                result[name] = run.get("updated_at")
        if len(runs) < 100 or all(result.values()):
            break
    return result


def load_history(path=HISTORY_PATH):
    try:
        with open(path) as handle:
            data = json.load(handle)
        return data if isinstance(data, list) else []
    except (OSError, ValueError):
        return []


def save_history(history, snapshot, path=HISTORY_PATH):
    history = (history + [snapshot])[-HISTORY_KEEP:]
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w") as handle:
        json.dump(history, handle, indent=1)
        handle.write("\n")


def main(argv=None, client=None):
    ap = argparse.ArgumentParser()
    ap.add_argument("--json-out", default="health_report.json")
    ap.add_argument("--summary-out", default=os.environ.get("GITHUB_STEP_SUMMARY"))
    ap.add_argument("--history", default=HISTORY_PATH)
    ap.add_argument("--no-history-write", action="store_true")
    ap.add_argument("--shards-dir", help="directory with the programme shards: adds the benchmark coverage check")
    ap.add_argument("--bench-dir", default=coverage.BENCH_DIR)
    ap.add_argument("--discovery-trend", action="store_true",
                    help="print the programme discovery trend from the committed history and exit")
    ap.add_argument("--skip-workflows", action="store_true",
                    help="skip the GitHub Actions freshness check (local runs)")
    args = ap.parse_args(argv)
    if args.discovery_trend:
        print(discovery_stats.render_trend(load_history(args.history)), end="")
        return 0

    if client is None:
        # The serving store per DB (pipeline.store): D1, or Turso for XLAKE_TURSO_DBS.
        try:
            client = store.client_from_env()
        except backends.ConfigError as error:
            print("ERROR: {}".format(error), file=sys.stderr)
            return 2
        if client is None:
            print("ERROR: CLOUDFLARE_API_TOKEN (and CLOUDFLARE_ACCOUNT_ID) or TURSO_TOKEN are required",
                  file=sys.stderr)
            return 2
    now = datetime.now(timezone.utc)
    metrics, failures = collect(client, now.date(), now)

    history = load_history(args.history)
    previous = previous_live(history)
    token, repo = os.environ.get("GITHUB_TOKEN"), os.environ.get("GITHUB_REPOSITORY")
    if args.skip_workflows or not (token and repo):
        runs = {}
        print("note: workflow freshness check skipped", file=sys.stderr)
    else:
        runs = fetch_workflow_runs(repo, token, expected_workflows())
    problems = evaluate(metrics, previous, runs, now, failures)
    cov_results = cov_pcts = None
    cov_md = None
    if args.shards_dir:
        try:
            cov_results, cov_pcts, cov_failed = collect_coverage(client, args.shards_dir, now.date(),
                                                                 args.bench_dir, benchmark_seeds.item_reader())
            cov_md = coverage.render_markdown(cov_results, cov_pcts)
            for why in cov_failed.values():
                problems.append("coverage check FAILED: {}".format(why))
        except CoverageFailed as error:
            problems.append("coverage check FAILED: {}".format(error))
    else:
        print("note: coverage check skipped (no --shards-dir)", file=sys.stderr)
    audit = audit_failed = deadline_md = None
    if args.shards_dir:
        audit, audit_failed = deadline_audit.run(args.shards_dir, now.date(), bench_dir=args.bench_dir)
        deadline_md = deadline_audit.render_markdown(audit, audit_failed)
        for why in audit_failed.values():
            problems.append("deadline audit FAILED: {}".format(why))

    disc = disc_unread = discovery_md = None
    if args.shards_dir:
        origins = discovery_stats.load_seed_origins(GENERATED_SEEDS_DIR)
        disc, disc_unread = discovery_stats.run(args.shards_dir, now.date(), origins, _read_shard)
        discovery_md = discovery_stats.render_markdown(disc, disc_unread)

    ledger_days, ledger_why = collect_ledger(client, now)
    ledger_md = ledger_report.render(ledger_days) if ledger_days else (
        "write ledger unreadable: {}\n".format(ledger_why) if ledger_why else None)

    generated = now.isoformat(timespec="seconds")
    report = {"generated_at": generated, "problems": problems, "metrics": metrics,
              "failed_reads": failures, "workflow_last_success": runs}
    if cov_pcts is not None:
        report["coverage"] = {"percentages": cov_pcts, "results": cov_results}
    if audit is not None:
        report["deadline_audit"] = deadline_audit.summary(audit, audit_failed)
    if disc is not None:
        report["discovery"] = discovery_stats.summary(disc, disc_unread)
    if ledger_days:
        report["ledger"] = {day: ledger_report.compact(summary) for day, summary in ledger_days}
    with open(args.json_out, "w") as handle:
        json.dump(report, handle, indent=1)
    markdown = render_markdown(metrics, problems, generated, failures, cov_md, deadline_md, discovery_md, ledger_md)
    print(markdown)
    if args.summary_out:
        with open(args.summary_out, "a") as handle:
            handle.write(markdown)
    if not args.no_history_write and metrics:
        # Only categories read successfully; failed ones keep their last good baseline.
        snapshot = {"ts": generated, "live": {k: v["live"] for k, v in metrics.items()}}
        if cov_pcts is not None:
            snapshot["coverage"] = coverage.compact(cov_pcts)
        if audit:
            snapshot["deadline_audit"] = deadline_audit.compact(audit)
        if disc:
            snapshot["discovery"] = discovery_stats.compact(disc, disc_unread)
        if ledger_days:
            snapshot["ledger"] = {day: ledger_report.compact(summary) for day, summary in ledger_days}
        save_history(history, snapshot, args.history)
    return 1 if problems else 0


if __name__ == "__main__":
    raise SystemExit(main())
