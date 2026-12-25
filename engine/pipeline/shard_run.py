"""Stage / finalize one category shard around a collector run (used by CI).

    python3 -m pipeline.shard_run stage    --category hackathons [--from-full]
    python3 -m pipeline.shard_run finalize --category hackathons [--force]

stage: puts the shard's rows at data/lake/opportunities.json, the file every
collector already reads/writes, so collectors need no changes. If the shard
file is missing (first run), it is derived once from the full lake
(--from-full, expects data/lake/opportunities.json to be the full lake).

finalize: keeps only this shard's rows from opportunities.json, applies the
>50% drop guard against the staged row count, re-judges stored programme dates with
the current date rules (core/date_rejudge, no fetch), recovers official links for
aggregator-listed rows (pipeline/official_links, capped by
XLAKE_OFFICIAL_LINK_FETCHES), adds past cycles from archived official pages
(pipeline/archive_cycles, capped by XLAKE_ARCHIVE_LOOKUPS), names organisers known only by a host
(pipeline/org_names, capped by XLAKE_ORG_NAME_READS) - every fetching stage reads only for rows the
single-institution rule serves (``publish_supabase.single_institution``) - writes data/lake/shards/<cat>.json
and a markdown quality summary to stdout (and $GITHUB_STEP_SUMMARY). A job shard also
writes its twin index (core/dedupe.twin_index) to data/lake/twins/<cat>.json, which
the other job shards' sweeps read to hide a stale copy of a requisition served live
on another platform. A programme category shard writes its programme twin index
(core/dedupe.programme_twin_index) to data/lake/programme_twins/<cat>.json, which every
job sweep reads to hide a job posting of a served programme.
"""
from __future__ import annotations

import argparse
import json
import os
import sys
from datetime import datetime, timezone

from categories import stored_facts
from core import cycles, date_rejudge, dedupe, linkcheck, lifecycle, shards
from core import front_replace
from core.paths import (FRONT_READS_PATH, HIDDEN_PATH, LAKE_DIR, OPPORTUNITIES_PATH, PROGRAMME_TWINS_DIR,
                        TWINS_DIR)
from pipeline import archive_cycles, history, official_facts, official_links, org_names

PREV_COUNT = os.path.join(LAKE_DIR, "shards", ".prev_count")


def _pct(rows, pred):
    return "%d%%" % round(100.0 * sum(1 for r in rows if pred(r)) / len(rows)) if rows else "n/a"


def summary(cat, rows, prev):
    live = [r for r in rows if lifecycle.is_live_state(r)]
    ended = [r for r in rows if not lifecycle.is_live_state(r)]
    has = lambda *ks: (lambda r: any(r.get(k) not in (None, "", [], "not_stated", "needs_confirmation") for k in ks))
    if shards.is_job_shard(cat):
        jobs = [r for r in live if not r.get("is_duplicate")]
        lines = [
            "### %s shard" % cat,
            "| metric | value |", "|---|---|",
            "| rows (prev -> now) | %s -> %d |" % (prev if prev is not None else "new", len(rows)),
            "| live | %d |" % len(live),
            "| live duplicates (not served) | %d |" % (len(live) - len(jobs)),
            "| recheck due (served as check the official page) | %d |" % sum(1 for r in ended if lifecycle.is_recheck_due(r)),
            "| listed (no deadline stated) | %d |" % sum(1 for r in ended if lifecycle.is_listed(r)),
            "| closed | %d |" % sum(1 for r in ended if lifecycle.is_closed(r)),
        ]
        for label, keys in (("description", ("description",)), ("employment_type", ("employment_type",)),
                            ("workplace", ("workplace",)), ("salary", ("salary_min", "salary_text")),
                            ("posted_at", ("posted_at",)), ("deadline", ("deadline",)),
                            ("company_domain", ("company_domain",)), ("level", ("level",))):
            lines.append("| with %s (of live, non-dup) | %s |" % (label, _pct(jobs, has(*keys))))
        return "\n".join(lines)
    lines = [
        "### %s shard" % cat,
        "| metric | value |", "|---|---|",
        "| rows (prev -> now) | %s -> %d |" % (prev if prev is not None else "new", len(rows)),
        "| live | %d |" % len(live),
        "| ended | %d |" % len(ended),
        "| with deadline (of live) | %s |" % _pct(live, has("deadline", "registration_deadline")),
        "| with logo (of live) | %s |" % _pct(live, has("logo_url")),
        "| with description (of live) | %s |" % _pct(live, has("description")),
        "| with funding (of live) | %s |" % _pct(live, has("funding", "prize")),
    ]
    return "\n".join(lines)


def _served_predicted(rows) -> int:
    """Predicted next-cycle rows that pass the serving rule and quality gate (as D1 does)."""
    from pipeline import publish_supabase as ps
    return sum(1 for r in rows if lifecycle.is_predicted(r) and ps.is_serving(r) and not ps.quality_reason(r))


def _load_json(path, default):
    try:
        with open(path, encoding="utf-8") as fh:
            return json.load(fh)
    except (OSError, ValueError):
        return default


def write_twin_index(cat: str, rows, now: str, twins_dir: str = TWINS_DIR,
                     front_reads_path: str = FRONT_READS_PATH) -> int:
    """Write this job shard's twin index; returns the number of records. The index also
    carries the shard's fresh employer career-site reads (core.front_replace): this run's
    (the sweep's ``front_reads_path``) over the previous index's."""
    idx = dedupe.twin_index(rows, now)
    os.makedirs(twins_dir, exist_ok=True)
    path = os.path.join(twins_dir, cat + ".json")
    previous = _load_json(path, {})
    idx["front_reads"] = front_replace.merged(
        previous.get("front_reads") if isinstance(previous, dict) else [],
        _load_json(front_reads_path, []),
        datetime.fromisoformat(now.replace("Z", "+00:00")))
    with open(path + ".tmp", "w", encoding="utf-8") as fh:
        json.dump(idx, fh, ensure_ascii=False)
    os.replace(path + ".tmp", path)
    print("twin index %s: %d rows with an employer requisition, %d employer career-site reads"
          % (cat, len(idx["rows"]), len(idx["front_reads"])))
    return len(idx["rows"])


def programme_twin_records(rows):
    """``{name, org, host, url, id}`` of this shard's served programmes (serving rule and quality gate, as
    D1 serves them), for ``dedupe.programme_twin_index``."""
    from core import aggregators
    from pipeline import publish_supabase as ps, rowshape
    out = []
    for r in rows:
        if ps.record_type(r) != "programme" or not ps.is_serving(r) or ps.quality_reason(r):
            continue
        url = rowshape.page_url(r)
        out.append({"name": r.get("programme_name") or r.get("title"), "org": rowshape.programme_org(r),
                    "host": aggregators.host_of(url or ""), "url": url, "id": ps.stable_id(r)})
    return out


def write_programme_twin_index(cat: str, rows, now: str, twins_dir: str = PROGRAMME_TWINS_DIR) -> int:
    """Write this programme shard's programme twin index; returns the number of records."""
    idx = dedupe.programme_twin_index(programme_twin_records(rows), now)
    os.makedirs(twins_dir, exist_ok=True)
    path = os.path.join(twins_dir, cat + ".json")
    with open(path + ".tmp", "w", encoding="utf-8") as fh:
        json.dump(idx, fh, ensure_ascii=False)
    os.replace(path + ".tmp", path)
    print("programme twin index %s: %d served programmes" % (cat, len(idx["rows"])))
    return len(idx["rows"])


def main(argv=None) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("action", choices=["stage", "finalize"])
    ap.add_argument("--category", required=True, choices=list(shards.ALL_SHARDS))
    ap.add_argument("--from-full", action="store_true")
    ap.add_argument("--force", action="store_true", help="bypass drop guard")
    args = ap.parse_args(argv)
    cat = args.category

    if args.action == "stage":
        rows = shards.load_shard(cat)
        if rows is None:
            if not args.from_full or not os.path.exists(OPPORTUNITIES_PATH):
                print("ERROR: shard %s missing; restore it or pass --from-full "
                      "with the full lake at %s" % (cat, OPPORTUNITIES_PATH), file=sys.stderr)
                return 2
            full = shards.read_rows(OPPORTUNITIES_PATH)
            rows = shards.split_rows(full)[cat]
            print("derived shard %s from full lake: %d rows" % (cat, len(rows)))
            if shards.is_job_shard(cat) and os.path.exists(HIDDEN_PATH):
                hid = [r for r in shards.read_rows(HIDDEN_PATH)
                       if shards.shard_of(r) == cat]
                shards.save_shard_hidden(cat, hid)
                print("derived hidden companion: %d rows" % len(hid))
        os.makedirs(LAKE_DIR, exist_ok=True)
        with open(OPPORTUNITIES_PATH, "w", encoding="utf-8") as fh:
            json.dump(rows, fh, ensure_ascii=False)
        with open(PREV_COUNT, "w") as fh:
            fh.write(str(len(rows)))
        if shards.is_job_shard(cat):
            # The sweep keeps rejected rows in hidden.json; stage this shard's.
            hp = shards.hidden_path(cat)
            hid = shards.read_rows(hp) if os.path.exists(hp) else []
            with open(HIDDEN_PATH, "w", encoding="utf-8") as fh:
                json.dump(hid, fh, ensure_ascii=False)
        print("staged %s: %d rows" % (cat, len(rows)))
        return 0

    rows = shards.read_rows(OPPORTUNITIES_PATH)
    mine = [r for r in rows if shards.shard_of(r) == cat]
    foreign = len(rows) - len(mine)
    if foreign:
        print("note: dropped %d non-%s rows from working file" % (foreign, cat))
    prev = int(open(PREV_COUNT).read()) if os.path.exists(PREV_COUNT) else None
    err = shards.drop_guard(prev if prev is not None else 0, len(mine), args.force)
    now = datetime.now(timezone.utc)
    # The fetching stages read only for rows that can be served: a row the single-institution rule leaves
    # unserved (publish_supabase.single_institution) is not, so no read is spent on it. Offline stages see every row.
    from pipeline import publish_supabase as ps
    fetchable = [r for r in mine if not ps.single_institution(r)]
    # Official links for aggregator-listed rows (find, confirm, record; capped and polite). The
    # restored shard (still on disk until save_shard) carries earlier outcomes forward.
    ol = official_links.recover(fetchable, cat, now=now, previous=shards.load_shard(cat) or [])
    # Official quotes for the facts hackathon rows state (dates, prize, place, eligibility), read
    # from the official page just set (capped and polite; applied every run without a fetch).
    of = official_facts.run(fetchable, cat, now=now)
    # Stored dates judged with the current date rules (no fetch), before reconcile closes passed ones.
    rj = date_rejudge.rejudge_dates(mine, now.date(), now.isoformat(timespec="seconds"))
    rl = date_rejudge.rejudge_last_deadlines(mine, now.date(), now.isoformat(timespec="seconds"))
    ro = date_rejudge.rejudge_openings(mine, now.date(), now.isoformat(timespec="seconds"))
    so = date_rejudge.rejudge_stated_openings(mine, now.date())
    lc = lifecycle.reconcile(mine, now.date(), now.isoformat(timespec="seconds"))
    # Past cycles from archived copies of official pages (history only; capped and polite),
    # so the next-cycle prediction below can see a second cycle.
    ar = archive_cycles.run(fetchable, cat, now=now)
    # Organiser names for rows known only by a host, from the organiser's own homepage (capped, polite,
    # one read per host across categories; applied every run without a fetch).
    on = org_names.run(fetchable, cat, now=now)
    cy = cycles.finalize(mine, now.date(), now.isoformat(timespec="seconds"))
    sf = stored_facts.rejudge(mine)  # last: a composed summary states the final dates
    lq = linkcheck.annotate(mine, now.isoformat(timespec="seconds"))
    nc = dict(cy["next_cycle"], served_upcoming=_served_predicted(mine))
    text = summary(cat, mine, prev) + "\n" + date_rejudge.summary_line(cat, rj) + "\n" + date_rejudge.last_summary_line(cat, rl) + "\n" + date_rejudge.openings_summary_line(cat, ro) + "\n" + date_rejudge.stated_summary_line(cat, so) + "\n" + stored_facts.summary_line(cat, sf) + (
        "\nlifecycle: open=%(open)d upcoming=%(upcoming)d listed=%(listed)d recheck_due=%(recheck_due)d "
        "closed=%(closed)d no_verdict=%(no_verdict)d "
        "deadline_closed=%(deadline_closed)d deadline_unparsed=%(deadline_unparsed)d "
        "confirmation_expired=%(expired)d relisted=%(relisted)d no_confirmation=%(no_confirmation)d" % lc) + (
        "\ncycles: rows_with_history=%(rows_with_history)d changed=%(changed)d "
        "predicted=%(predicted)d overdue=%(overdue)d" % cy) + (
        "\nnext_cycle: predicted=%(predicted)d served_upcoming=%(served_upcoming)d "
        "expired=%(expired)d withdrawn=%(withdrawn)d (predicted_upcoming=%(upcoming)d)" % nc
        + "\nnext_cycle why_not: " + cycles.why_not_text(nc["why_not"])) + "\n" + official_links.summary_line(cat, ol) + "\n" + official_facts.summary_line(cat, of) + "\n" + archive_cycles.summary_line(cat, ar) + "\n" + org_names.summary_line(cat, on)
    for _l in cy.get("overdue_lines", []):
        text += "\n" + _l
    if lq["checked"]:
        text += ("\nlink quality %s: checked=%d ok=%d (%d%%) homepage=%d aggregator=%d dead=%d vacancy=%d" % (
            cat, lq["checked"], lq["ok"], round(100 * lq["ok"] / lq["checked"]),
            lq["homepage"], lq["aggregator"], lq["dead"], lq["vacancy"]))
    try:
        from pipeline import coverage as _cov
        cov_line = _cov.summary_line(cat, mine)
        if cov_line:
            text += "\n" + cov_line
    except Exception as e:  # never fail finalize on a report line
        text += "\nWARNING: coverage line failed: %s" % e
    print(text)
    if os.environ.get("GITHUB_STEP_SUMMARY"):
        with open(os.environ["GITHUB_STEP_SUMMARY"], "a") as fh:
            fh.write(text + "\n")
    if err:
        print("ERROR: " + err, file=sys.stderr)
        return 3
    # Changed facts against the restored shard, which is still on disk until save_shard.
    history.save_changes(cat, lambda: shards.load_shard(cat), mine, now)
    shards.save_shard(cat, mine)
    if shards.is_job_shard(cat):
        write_twin_index(cat, mine, now.isoformat(timespec="seconds"))
    else:
        write_programme_twin_index(cat, mine, now.isoformat(timespec="seconds"))
    if shards.is_job_shard(cat) and os.path.exists(HIDDEN_PATH):
        hid = [r for r in shards.read_rows(HIDDEN_PATH)
               if shards.shard_of(r) == cat]
        shards.save_shard_hidden(cat, hid)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
