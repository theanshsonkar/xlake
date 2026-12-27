"""A test case with a folder as the S3 bucket and the stand-in ``aws`` of test_lake_s3 on the PATH."""
import os
import tempfile
import unittest
from unittest import mock

from tests.test_lake_s3 import FAKE_AWS


class FakeBucket(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.s3 = os.path.join(tmp.name, "s3")
        self.put_log = os.path.join(tmp.name, "puts")
        os.makedirs(self.s3)
        aws = os.path.join(tmp.name, "bin", "aws")
        os.makedirs(os.path.dirname(aws))
        with open(aws, "w") as fh:
            fh.write(FAKE_AWS)
        os.chmod(aws, 0o755)
        env = mock.patch.dict(os.environ, {"PATH": os.path.dirname(aws) + ":" + os.environ["PATH"],
                                           "AWS_S3_BUCKET": "bucket", "FAKE_S3": self.s3, "FAKE_PUT_LOG": self.put_log})
        env.start()
        self.addCleanup(env.stop)
        os.environ.pop("GITHUB_STEP_SUMMARY", None)

    def put(self, key, data):
        path = os.path.join(self.s3, key)
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "wb") as fh:
            fh.write(data)

    def tree(self):
        """{key: bytes} of the whole bucket."""
        out = {}
        for folder, _, names in os.walk(self.s3):
            for name in names:
                path = os.path.join(folder, name)
                with open(path, "rb") as fh:
                    out[os.path.relpath(path, self.s3)] = fh.read()
        return out

    def puts(self):
        if not os.path.exists(self.put_log):
            return []
        with open(self.put_log) as fh:
            return fh.read().split()
