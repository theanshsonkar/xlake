#!/usr/bin/env bash
# A run's folders between its jobs through private S3, instead of public workflow artifacts.
# One object per name, replaced by the next run, so storage does not grow. The run's id travels inside:
# another run's folder is never taken for this one's.
#
#   run_handoff.sh put  <group> <name> <dir>    pack, upload, read back and compare; a missing folder is not sent
#   run_handoff.sh get  <group> <name> <dir>    into a new folder; exit 44 when this run handed over none
#   run_handoff.sh gather <group> <parent> <name>...
#                                               get each into <parent>/<name>; one this run did not hand over is
#                                               a warning, a failed read is an error and exit 1
#
# Keys: handoff/<group>/<name>.tar.gz. Needs AWS_S3_BUCKET and GITHUB_RUN_ID.
set -euo pipefail

NOT_THIS_RUN=44
: "${AWS_S3_BUCKET:?AWS_S3_BUCKET is not set}" "${GITHUB_RUN_ID:?GITHUB_RUN_ID is not set}"
work=$(mktemp -d)
trap 'rm -rf "$work"' EXIT

url() { echo "s3://$AWS_S3_BUCKET/handoff/$1/$2.tar.gz"; }

put() {
  local dir=$3
  [ -d "$dir" ] || { echo "no $2 to hand over"; return 0; }
  mkdir -p "$work/pack"
  echo "$GITHUB_RUN_ID" > "$work/pack/RUN_ID"
  tar -czf "$work/out.tar.gz" -C "$work/pack" RUN_ID -C "$(cd "$(dirname "$dir")" && pwd)" \
    --transform "s|^$(basename "$dir")|files|" "$(basename "$dir")"
  aws s3 cp "$work/out.tar.gz" "$(url "$1" "$2")" --only-show-errors
  aws s3 cp "$(url "$1" "$2")" "$work/back.tar.gz" --only-show-errors
  cmp "$work/out.tar.gz" "$work/back.tar.gz"
  echo "handed over $2 ($(stat -c %s "$work/out.tar.gz") bytes)"
}

get() {
  local dir=$3 code=0
  [ ! -e "$dir" ] || { echo "already there: $dir" >&2; return 1; }
  aws s3api head-object --bucket "$AWS_S3_BUCKET" --key "handoff/$1/$2.tar.gz" --query ETag --output text \
    >/dev/null 2>"$work/head.err" || code=$?
  if [ "$code" != 0 ]; then
    grep -qE "\(404\)|Not Found" "$work/head.err" && return "$NOT_THIS_RUN"
    cat "$work/head.err" >&2
    return 1
  fi
  rm -rf "$work/in"; mkdir -p "$work/in"
  aws s3 cp "$(url "$1" "$2")" "$work/in.tar.gz" --only-show-errors || return 1
  tar -xzf "$work/in.tar.gz" -C "$work/in" || return 1
  local from
  from=$(cat "$work/in/RUN_ID" 2>/dev/null) || from=unknown
  if [ "$from" != "$GITHUB_RUN_ID" ]; then
    echo "refused $2: handed over by run $from, not by this run ($GITHUB_RUN_ID)" >&2
    return "$NOT_THIS_RUN"
  fi
  mkdir -p "$(dirname "$dir")" && mv "$work/in/files" "$dir" || return 1
  echo "took $2 ($(find "$dir" -type f | wc -l) files)"
}

gather() {
  local group=$1 parent=$2 name code failed=0
  shift 2
  for name in "$@"; do
    code=0
    get "$group" "$name" "$parent/$name" || code=$?
    if [ "$code" = "$NOT_THIS_RUN" ]; then
      echo "::warning::$name: not handed over by this run"
    elif [ "$code" != 0 ]; then
      echo "::error::$name: could not be read"; failed=1
    fi
  done
  return "$failed"
}

case "${1:-}:$#" in
  put:4) put "$2" "$3" "$4" ;;
  get:4) get "$2" "$3" "$4" ;;
  gather:[0-3]) echo "usage: run_handoff.sh gather <group> <parent> <name>..." >&2; exit 2 ;;
  gather:*) shift; gather "$@" ;;
  *) echo "usage: run_handoff.sh put|get <group> <name> <dir> | gather <group> <parent> <name>..." >&2; exit 2 ;;
esac
