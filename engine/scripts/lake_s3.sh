#!/usr/bin/env bash
# Lake files (shards and their hidden companions) between S3 and disk: the one way workflows read and write them.
# In S3 they are gzip under their usual .json key; on disk they are plain JSON. A plain object still loads.
#
#   lake_s3.sh get  <key> <file>        exit 0 loaded, 44 no such object, 45 there but damaged, else a failed read
#   lake_s3.sh save <file> <key>...     compress once, check the copy equals the file, then upload it to every key
#   lake_s3.sh list <prefix>            one key per line
#   lake_s3.sh etag <key>               the object's fingerprint; exit 44 no such object
#   lake_s3.sh copy <key> <new key>     byte-for-byte copy inside the bucket, checked; never over an existing object
#   lake_s3.sh folder <prefix> <dir>    download every object under a prefix as it is
#
# With LAKE_S3_READ_ONLY=1, save and copy refuse before they touch S3 (jobs that only need to read).
#
# <file> is replaced only by a complete, checked download. Compress and upload are separate steps on purpose: a broken
# pipe into `aws s3 cp -` can leave a short object that still looks valid. Needs AWS_S3_BUCKET.
set -euo pipefail

NOT_FOUND=44
DAMAGED=45
: "${AWS_S3_BUCKET:?AWS_S3_BUCKET is not set}"
work=$(mktemp -d)
trap 'rm -rf "$work"' EXIT

# etag <key>: prints it; NOT_FOUND only for a real 404, so a refused read is never taken for a missing object.
etag() {
  if ! aws s3api head-object --bucket "$AWS_S3_BUCKET" --key "$1" --query ETag --output text 2>"$work/head.err"; then
    grep -qE "\(404\)|Not Found" "$work/head.err" && return "$NOT_FOUND"
    cat "$work/head.err" >&2
    return 1
  fi
}

get() {
  local key=$1 file=$2
  etag "$key" >/dev/null || return $?
  mkdir -p "$(dirname "$file")"
  local part="$file.part"
  aws s3 cp "s3://$AWS_S3_BUCKET/$key" "$work/object" --only-show-errors || return 1
  [ -s "$work/object" ] || { echo "empty object: $key" >&2; return "$DAMAGED"; }
  if [ "$(head -c 2 "$work/object" | od -An -tx1 | tr -d ' \n')" = "1f8b" ]; then
    gzip -dc "$work/object" > "$part" || { rm -f "$part"; echo "damaged gzip: $key" >&2; return "$DAMAGED"; }
  else
    mv "$work/object" "$part"
  fi
  mv "$part" "$file"
  echo "loaded $key ($(stat -c %s "$file") bytes)"
}

save() {
  local file=$1 key
  shift
  [ -s "$file" ] || { echo "nothing to save: $file" >&2; return 1; }
  gzip -n -6 -c "$file" > "$work/copy.gz" || return 1
  gzip -dc "$work/copy.gz" | cmp - "$file" || { echo "compressed copy differs: $file" >&2; return 1; }
  for key in "$@"; do
    aws s3 cp "$work/copy.gz" "s3://$AWS_S3_BUCKET/$key" --content-type application/json --content-encoding gzip \
      --only-show-errors || return 1
    echo "saved $key ($(stat -c %s "$file") -> $(stat -c %s "$work/copy.gz") bytes)"
  done
}

list() {
  aws s3api list-objects-v2 --bucket "$AWS_S3_BUCKET" --prefix "$1" --query 'Contents[].[Key]' --output text > "$work/keys" || return 1
  grep -vx "None" "$work/keys" || true
}

copy() {
  local from=$1 to=$2 code=0
  etag "$to" >/dev/null || code=$?
  [ "$code" = 0 ] && { echo "already there, not replaced: $to" >&2; return 1; }
  [ "$code" = "$NOT_FOUND" ] || return 1
  aws s3 cp "s3://$AWS_S3_BUCKET/$from" "s3://$AWS_S3_BUCKET/$to" --copy-props metadata-directive --only-show-errors || return 1
  aws s3 cp "s3://$AWS_S3_BUCKET/$from" "$work/from" --only-show-errors || return 1
  aws s3 cp "s3://$AWS_S3_BUCKET/$to" "$work/to" --only-show-errors || return 1
  cmp "$work/from" "$work/to" || { echo "copy differs: $to" >&2; return 1; }
  echo "copied $from -> $to ($(stat -c %s "$work/to") bytes)"
}

folder() {
  mkdir -p "$2"
  aws s3 cp "s3://$AWS_S3_BUCKET/$1" "$2" --recursive --only-show-errors
}

case "${LAKE_S3_READ_ONLY:-}:${1:-}" in
  1:save | 1:copy) echo "read only: $1 refused" >&2; exit 3 ;;
esac

case "${1:-}:$#" in
  get:3) get "$2" "$3" ;;
  list:2) list "$2" ;;
  etag:2) etag "$2" ;;
  copy:3) copy "$2" "$3" ;;
  folder:3) folder "$2" "$3" ;;
  save:0 | save:1 | save:2) echo "usage: lake_s3.sh save <file> <key>..." >&2; exit 2 ;;
  save:*) shift; save "$@" ;;
  *) echo "usage: lake_s3.sh get <key> <file> | save <file> <key>... | list <prefix> | etag <key> | copy <key> <new key> | folder <prefix> <dir>" >&2; exit 2 ;;
esac
