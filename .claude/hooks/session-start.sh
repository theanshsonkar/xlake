#!/usr/bin/env bash
# Prints the Xlake core rules and the current phase into the session context.
set -u
DIR="${CLAUDE_PROJECT_DIR:-$(pwd)}"
ROADMAP_CANDIDATES=("$DIR/notes/ROADMAP.md" "$DIR/../xlake-frontend/notes/ROADMAP.md")
cat <<'RULES'
XLAKE CORE RULES (full text in CLAUDE.md; follow them every turn):
1. Read CLAUDE.md -> AGENTS.md -> notes/ORCHESTRATION.md (active now, traps), README.md, DECISIONS.md, ROADMAP.md. Don't reopen settled decisions; log new ones with date + reason.
2. Build cleanly and modularly. Never bolt on. If a clean build needs a refactor, stop first and say so.
3. Make implicit state machines explicit (one state field, defined transitions, test per transition). Improve UX, DX and AX without breaking anything.
4. Opus plans and reviews; up to 5 subagents at once (Sonnet/Haiku), effort medium; review every diff before push.
5. Truth: official sources + evidence, never fabricate, failed read never closes, 0 rows = failure, robots.txt, no LinkedIn/Naukri, no personal contacts, <=300-char summaries.
6. Allowed: code, tests, live runs (dry-run first, report counts), registry, trust logic, CI. Ask first: deleting data, public launches, sending messages, spending money.
7. Fast feedback: offline tests, small dry-runs, keep CI fast and cached.
8. Work on main; commit as Ansh Sonkar (no AI co-authors); tests pass before push (hook enforces); pull --rebase; never force-push or merge -s ours.
9. Plans, strategy, audits, weaknesses only in private notes, never in the public repo.
10. Talk to the user plainly and briefly.
11. No dead ends: judge steps by what users get; three small gains in a row -> stop that line, write down why, move on.
RULES
for f in "${ROADMAP_CANDIDATES[@]}"; do
  if [ -f "$f" ]; then
    phase=$(grep -m1 -i "Current phase:" "$f" 2>/dev/null || true)
    echo "${phase:-Current phase: (not set in ROADMAP.md)}"
    exit 0
  fi
done
echo "Current phase: unknown (private notes repo xlake-frontend not attached; read it before planning)."
exit 0
