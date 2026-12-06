#!/usr/bin/env bash
# PreToolUse(Bash) gate: before any `git push`, run the checks for the files being pushed.
# Exit 0 = allow, exit 2 = block (stderr is shown to the model).
set -u
DIR="${CLAUDE_PROJECT_DIR:-$(pwd)}"
INPUT="$(cat)"
CMD="$(printf '%s' "$INPUT" | python3 -c 'import json,sys
try: print(json.load(sys.stdin).get("tool_input",{}).get("command",""))
except Exception: print("")')"
case "$CMD" in *"git push"*) ;; *) exit 0 ;; esac

# Work out which repo the push is for: a `git -C <path>` or `cd <path> &&` in the command, else the project dir.
REPO="$(printf '%s' "$CMD" | python3 -c 'import re,sys
c=sys.stdin.read()
m=re.search(r"git\s+-C\s+(\S+)",c) or re.search(r"cd\s+(\S+)\s*&&",c)
print(m.group(1).strip("\"'"'"'") if m else "")')"
[ -n "$REPO" ] || REPO="$DIR"
cd "$REPO" 2>/dev/null || exit 0
git rev-parse --is-inside-work-tree >/dev/null 2>&1 || exit 0
ROOT="$(git rev-parse --show-toplevel)"
cd "$ROOT" || exit 0

CHANGED="$(git diff --name-only '@{u}..HEAD' 2>/dev/null || git diff --name-only origin/main..HEAD 2>/dev/null || true)"
[ -n "$CHANGED" ] || exit 0

CODE="$(printf '%s\n' "$CHANGED" | grep -Ev '(\.md$|^\.claude/)' || true)"
if [ -z "$CODE" ]; then
  echo "pre-push: docs-only push, checks skipped." >&2
  exit 0
fi

fail() { echo "pre-push BLOCKED: $1. Fix it, then push again." >&2; exit 2; }
need_modules() { [ -d "$1/node_modules" ] || fail "node_modules missing; run npm ci in $1 first"; }

if [ -d "$ROOT/engine/tests" ]; then
  # Engine repo
  if printf '%s\n' "$CODE" | grep -q '^engine/'; then
    (cd "$ROOT/engine" && python3 -m unittest discover -s tests -q) >&2 || fail "engine unit tests failed"
  fi
else
  # Frontend repo: checks by changed folder
  if printf '%s\n' "$CODE" | grep -q '^mcp/'; then
    need_modules "$ROOT/mcp"
    (cd "$ROOT/mcp" && npx tsc --noEmit && npm test) >&2 || fail "mcp type check or tests failed"
  fi
  if printf '%s\n' "$CODE" | grep -q '^next/'; then
    need_modules "$ROOT/next"
    (cd "$ROOT/next" && npx tsc --noEmit && npm test) >&2 || fail "next type check or tests failed"
  fi
  if printf '%s\n' "$CODE" | grep -Ev '^(mcp|next|notes)/' | grep -q .; then
    need_modules "$ROOT"
    (cd "$ROOT" && npm run build && npm test) >&2 || fail "root build or tests failed"
  fi
fi
exit 0
