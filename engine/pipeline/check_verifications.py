"""Check hand-verification records against their live official pages (read-only).

Usage: python3 -m pipeline.check_verifications <verifications.json> [--ids id1,id2]

For each record prints: valid / invalid reason, reconfirmed yes/no, flags, every evidence
quote NOT found on the page it cites (same normalisation as the engine's re-check), and the
benchmark item(s) the resulting row would match (``coverage.match``). Uses the same polite fetch as
the run's re-check (``webfetch.fetch_page``, PDF evidence read as text); each URL is fetched once.
Exit code 1 when any checked record is invalid, not reconfirmed, or matches no benchmark item.
"""
import argparse
import os
import sys

if __package__ in (None, ""):
    sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from categories import programme_core as pc  # noqa: E402
from pipeline import coverage  # noqa: E402


def select(records, ids=None):
    wanted = set(ids or ())
    return [r for r in records if not wanted or (isinstance(r, dict) and r.get("programme_id") in wanted)]


def missing_quotes(rec, read):
    """[(evidence key, url, why)] for each evidence quote not found on the page it cites.
    ``read(url) -> (status, html)``."""
    out = []
    evidence = rec.get("official_evidence")
    for key, entry in (evidence.items() if isinstance(evidence, dict) else ()):
        if not isinstance(entry, dict):
            continue
        quote, url = pc._recheck_quote(entry.get("quote", "")), str(entry.get("url") or "").strip()
        status, html = read(url) if url else (None, "")
        if status is None or not 200 <= status < 300 or not (html or "").strip():
            out.append((key, url, "page not read (status {})".format(status)))
        elif quote not in pc._recheck_body(html):
            out.append((key, url, "quote not on page: " + entry.get("quote", "")))
    return out


def benchmark_matches(rec, items):
    """Benchmark items a row built from this record would match (same logic as coverage)."""
    row = {"programme_name": rec.get("programme_name") or rec.get("title") or rec.get("name") or "",
           "official_url": rec.get("official_url"), "application_url": rec.get("application_url")}
    return [i["name"] for i in items if coverage.match(i, [row])]


def check(records, fetch, items):
    """One report dict per record. ``fetch(url) -> (status, final, html, err)``."""
    pages = {}

    def cached(url):
        if url not in pages:
            try:
                pages[url] = fetch(url)
            except Exception as exc:  # a failed read is a result, not a crash
                pages[url] = (None, url, "", str(exc))
        return pages[url]

    def read(url):
        status, _final, html, _err = cached(url)
        return status, html

    recheck = pc.recheck_official_urls(records, fetch=cached)
    reports = []
    for rec in records:
        pid = rec.get("programme_id") if isinstance(rec, dict) else None
        valid, reason = pc.validate_verification(rec)
        reports.append({
            "programme_id": pid, "valid": valid, "reason": reason,
            "reconfirmed": pid in recheck.reconfirmed, "flag": recheck.flags.get(pid),
            "missing": missing_quotes(rec, read) if valid else [],
            "official_status": read(rec["official_url"])[0] if valid and rec.get("official_url") else None,
            "matches": benchmark_matches(rec, items) if valid else [],
        })
    return reports


def render(report):
    lines = ["{}: {}".format(report["programme_id"], "valid" if report["valid"] else "INVALID " + report["reason"]),
             "  official page HTTP {}  reconfirmed: {}  flag: {}".format(
                 report["official_status"], "yes" if report["reconfirmed"] else "no", report["flag"] or "none")]
    lines += ["  MISSING [{}] {} -> {}".format(k, u, why) for k, u, why in report["missing"]]
    lines.append("  benchmark match: " + (", ".join(report["matches"]) or "NONE (does not close any gap)"))
    return "\n".join(lines)


def main(argv=None, fetch=None):
    ap = argparse.ArgumentParser(prog="python3 -m pipeline.check_verifications")
    ap.add_argument("path")
    ap.add_argument("--ids", help="comma-separated programme_ids")
    args = ap.parse_args(argv)
    records = select(pc.load_verifications(args.path), args.ids.split(",") if args.ids else None)
    if fetch is None:
        # The engine's own recheck fetch (reads a PDF evidence page as text), so a record the
        # run would reconfirm is not reported as missing here.
        fetch = pc._recheck_fetch_default
    reports = check(records, fetch, coverage.load_benchmarks())
    for report in reports:
        print(render(report))
    bad = [r for r in reports if not (r["valid"] and r["reconfirmed"] and r["matches"] and not r["missing"])]
    print("checked={} ok={} not_ok={}".format(len(reports), len(reports) - len(bad), len(bad)))
    return 1 if bad else 0


if __name__ == "__main__":
    sys.exit(main())
