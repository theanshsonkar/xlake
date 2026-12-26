#!/usr/bin/env bash
# Lake files (shards and their hidden companions) between S3 and disk: the one way workflows read and write them.
# In S3 they are gzip under their usual .json key; on disk they are plain JSON. A plain object still loads.
#
#   lake_s3.sh get  <key> <file>        exit 0 loaded, 44 no such object, anything else a failed read
#   lake_s3.sh save <file> <key>...     compress once, check the copy equals the file, then upload it to every key
#
# <file> is replaced only by a complete, checked download. Compress and upload are separate steps on purpose: a broken
# pipe into `aws s3 cp -` can leave a short object that still looks valid. Needs AWS_S3_BUCKET.
set -euo pipefail

NOT_FOUND=44
: "${AWS_S3_BUCKET:?AWS_S3_BUCKET is not set}"
work=$(mktemp -d)
trap 'rm -rf "$work"' EXIT

get() {
  local key=$1 file=$2
  if ! aws s3api head-object --bucket "$AWS_S3_BUCKET" --key "$key" >/dev/null 2>"$work/head.err"; then
    grep -qE "\(404\)|Not Found" "$work/head.err" && return "$NOT_FOUND"
    cat "$work/head.err" >&2
    return 1
  fi
  mkdir -p "$(dirname "$file")"
  local part="$file.part"
  aws s3 cp "s3://$AWS_S3_BUCKET/$key" "$work/object" --only-show-errors || return 1
  [ -s "$work/object" ] || { echo "empty object: $key" >&2; return 1; }
  if [ "$(head -c 2 "$work/object" | od -An -tx1 | tr -d ' \n')" = "1f8b" ]; then
    gzip -dc "$work/object" > "$part" || { rm -f "$part"; echo "damaged gzip: $key" >&2; return 1; }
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

case "${1:-}:$#" in
  get:3) get "$2" "$3" ;;
  save:0 | save:1 | save:2) echo "usage: lake_s3.sh save <file> <key>..." >&2; exit 2 ;;
  save:*) shift; save "$@" ;;
  *) echo "usage: lake_s3.sh get <key> <file> | save <file> <key>..." >&2; exit 2 ;;
esac
