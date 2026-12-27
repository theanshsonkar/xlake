"""scripts/lake_s3.sh (with a stand-in `aws`) and the workflows' use of it."""
import glob
import gzip
import json
import os
import re
import stat
import subprocess
import tempfile
import unittest

ENGINE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SCRIPT = os.path.join(ENGINE, "scripts", "lake_s3.sh")
WORKFLOWS = os.path.join(ENGINE, "..", ".github", "workflows")

# The bucket is a folder ($FAKE_S3); FAKE_DENY makes every call fail as a refused one, FAKE_DENY_PUT only uploads.
FAKE_AWS = r"""#!/usr/bin/env bash
[ -n "${FAKE_DENY:-}" ] && { echo "An error occurred (403) when calling: Forbidden" >&2; exit 254; }
if [ "$1 $2" = "s3api head-object" ]; then
  [ -f "$FAKE_S3/$6" ] || { echo "An error occurred (404) when calling the HeadObject operation: Not Found" >&2; exit 254; }
  md5sum < "$FAKE_S3/$6" | cut -d' ' -f1
  exit 0
fi
if [ "$1 $2" = "s3api list-objects-v2" ]; then
  keys=$(cd "$FAKE_S3" && find . -type f | sed 's|^./||' | sort | awk -v p="$6" 'index($0, p) == 1')
  echo "${keys:-None}"
  exit 0
fi
src=${3/#s3:\/\/bucket/$FAKE_S3}; dst=${4/#s3:\/\/bucket/$FAKE_S3}
[ -n "${FAKE_DENY_PUT:-}" ] && [ "$dst" != "$4" ] && { echo "upload failed" >&2; exit 1; }
case " $* " in *" --recursive "*) [ ! -d "$src" ] || { mkdir -p "$dst"; cp -r "$src/." "$dst"; }; exit 0 ;; esac
[ -n "${FAKE_PUT_LOG:-}" ] && [ "$dst" != "$4" ] && echo "${dst#"$FAKE_S3/"}" >> "$FAKE_PUT_LOG"
if [ -n "${FAKE_DENY_KEY:-}" ] && [ "$dst" = "$FAKE_S3/$FAKE_DENY_KEY" ]; then echo "upload failed" >&2; exit 1; fi
mkdir -p "$(dirname "$dst")"; cp "$src" "$dst"
"""


class LakeS3(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dir, self.s3 = tmp.name, os.path.join(tmp.name, "s3")
        os.makedirs(os.path.join(self.dir, "bin"))
        os.makedirs(self.s3)
        aws = os.path.join(self.dir, "bin", "aws")
        with open(aws, "w") as fh:
            fh.write(FAKE_AWS)
        os.chmod(aws, os.stat(aws).st_mode | stat.S_IXUSR)
        self.file = os.path.join(self.dir, "lake", "x.json")
        self.rows = json.dumps([{"title": "Prix d’été", "n": i} for i in range(500)], ensure_ascii=False).encode()

    def run_script(self, *args, **env):
        full = dict(os.environ, PATH=os.path.join(self.dir, "bin") + ":" + os.environ["PATH"],
                    AWS_S3_BUCKET="bucket", FAKE_S3=self.s3, **env)
        return subprocess.run(["bash", SCRIPT, *args], env=full, capture_output=True, text=True).returncode

    def put(self, key, data):
        path = os.path.join(self.s3, key)
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "wb") as fh:
            fh.write(data)

    def read(self, path):
        with open(path, "rb") as fh:
            return fh.read()

    def local(self, data):
        os.makedirs(os.path.dirname(self.file), exist_ok=True)
        with open(self.file, "wb") as fh:
            fh.write(data)

    def test_save_then_get_gives_the_same_bytes_at_every_key(self):
        self.local(self.rows)
        self.assertEqual(self.run_script("save", self.file, "lake/x.json", "archive/x-1.json.gz"), 0)
        for key in ("lake/x.json", "archive/x-1.json.gz"):
            stored = self.read(os.path.join(self.s3, key))
            self.assertLess(len(stored), len(self.rows))
            self.assertEqual(gzip.decompress(stored), self.rows)
        os.remove(self.file)
        self.assertEqual(self.run_script("get", "lake/x.json", self.file), 0)
        self.assertEqual(self.read(self.file), self.rows)

    def test_a_plain_object_still_loads(self):
        self.put("lake/x.json", self.rows)
        self.assertEqual(self.run_script("get", "lake/x.json", self.file), 0)
        self.assertEqual(self.read(self.file), self.rows)

    def test_missing_is_44_and_a_refused_read_is_not(self):
        self.assertEqual(self.run_script("get", "lake/x.json", self.file), 44)
        self.assertEqual(self.run_script("get", "lake/x.json", self.file, FAKE_DENY="1"), 1)
        self.assertFalse(os.path.exists(self.file))

    def test_a_damaged_or_empty_object_fails_and_leaves_the_file_alone(self):
        self.local(b"[1]")
        for data in (gzip.compress(self.rows)[:-40], b""):
            self.put("lake/x.json", data)
            self.assertEqual(self.run_script("get", "lake/x.json", self.file), 45)
            self.assertEqual(self.read(self.file), b"[1]")
            self.assertEqual(os.listdir(os.path.dirname(self.file)), ["x.json"])

    def test_nothing_to_save_and_a_failed_upload_fail(self):
        self.assertEqual(self.run_script("save", self.file, "lake/x.json"), 1)
        self.local(b"")
        self.assertEqual(self.run_script("save", self.file, "lake/x.json"), 1)
        self.local(self.rows)
        self.assertEqual(self.run_script("save", self.file, "lake/x.json", FAKE_DENY_PUT="1"), 1)
        self.assertEqual(os.listdir(self.s3), [])

    def test_copy_is_exact_and_never_over_an_existing_object(self):
        damaged = gzip.compress(self.rows)[:-40]  # a copy keeps what is there, readable or not
        self.put("lake/x.json", damaged)
        self.assertEqual(self.run_script("copy", "lake/x.json", "archive/x-1.json.gz"), 0)
        self.assertEqual(self.read(os.path.join(self.s3, "archive/x-1.json.gz")), damaged)
        self.put("lake/x.json", b"new")
        self.assertEqual(self.run_script("copy", "lake/x.json", "archive/x-1.json.gz"), 1)
        self.assertEqual(self.read(os.path.join(self.s3, "archive/x-1.json.gz")), damaged)
        self.assertNotEqual(self.run_script("copy", "lake/none.json", "archive/x-2.json.gz"), 0)

    def test_etag_tells_missing_from_refused(self):
        self.put("lake/x.json", b"[1]")
        self.assertEqual(self.run_script("etag", "lake/x.json"), 0)
        self.assertEqual(self.run_script("etag", "lake/y.json"), 44)
        self.assertEqual(self.run_script("etag", "lake/y.json", FAKE_DENY="1"), 1)

    def test_wrong_use_is_refused(self):
        for args in ((), ("get", "k"), ("save",), ("save", self.file), ("drop", "a", "b")):
            self.assertEqual(self.run_script(*args), 2, args)


class WorkflowsUseIt(unittest.TestCase):
    def test_no_workflow_copies_a_shard_or_the_full_lake_directly(self):
        direct = re.compile(r"aws s3 cp [^\n]*s3://\$AWS_S3_BUCKET/(?:lake/shards/|archive/shards/|lake/opportunities\.json|lake/hidden\.json|\$KEY)")
        for path in glob.glob(os.path.join(WORKFLOWS, "*.yml")):
            with open(path, encoding="utf-8") as fh:
                self.assertIsNone(direct.search(fh.read()), os.path.basename(path))


if __name__ == "__main__":
    unittest.main()
