#!/usr/bin/env bash
# The rendered-page cache (render/render_pages.mjs, read by core/rendered) as one file in private S3.
# S3 is reached only through lake_s3.sh, which gzips: the object is a tar.gz of the folder.
#
#   rendered_cache.sh save <dir>    store the folder and check the stored copy equals it
#   rendered_cache.sh same <dir>    the stored copy and the folder hold the same files
#   rendered_cache.sh load <dir>    the stored copy into a new folder, for XLAKE_RENDERED_CACHE
#
# core/rendered treats a missing page as "not rendered", so every command here fails on a cache that is
# missing, unreadable or holds no pages. Needs AWS_S3_BUCKET.
set -euo pipefail

KEY=lake/rendered_cache.tar.gz
LAKE_S3="$(cd "$(dirname "$0")" && pwd)/lake_s3.sh"
work=$(mktemp -d)
trap 'rm -rf "$work"' EXIT

fail() { echo "::error::rendered cache: $*"; exit 1; }

pages() { find "$1" -maxdepth 1 -type f -name '*.json' | wc -l; }

has_pages() { [ -d "$1" ] && [ "$(pages "$1")" -gt 0 ]; }

load() {
  local dir=$1 code=0
  [ ! -e "$dir" ] || fail "already there: $dir"
  bash "$LAKE_S3" get "$KEY" "$work/cache.tar" || code=$?
  [ "$code" != 44 ] || fail "not stored: $KEY"
  [ "$code" = 0 ] || fail "could not be read: $KEY"
  mkdir -p "$work/files"
  tar -xf "$work/cache.tar" -C "$work/files" || fail "damaged archive: $KEY"
  has_pages "$work/files" || fail "the stored copy holds no pages"
  mkdir -p "$(dirname "$dir")"
  mv "$work/files" "$dir"
  echo "rendered cache: $(pages "$dir") pages"
}

same() {
  local dir=$1
  has_pages "$dir" || fail "no pages in $dir"
  load "$work/stored"
  diff -rq "$dir" "$work/stored" || fail "the stored copy and $dir differ"
  echo "rendered cache: stored copy and $dir match"
}

save() {
  local dir=$1
  has_pages "$dir" || fail "no pages to store in $dir"
  tar -cf "$work/new.tar" -C "$dir" .
  bash "$LAKE_S3" save "$work/new.tar" "$KEY" || fail "could not be stored: $KEY"
  same "$dir"
}

case "${1:-}:$#" in
  save:2) save "$2" ;;
  same:2) same "$2" ;;
  load:2) load "$2" ;;
  *) echo "usage: rendered_cache.sh save|same|load <dir>" >&2; exit 2 ;;
esac
