"""s3_version_md5.py: MD5 of one S3 object version's bytes (prompt 358, multipart ETags). Offline fake client."""
from __future__ import annotations

import hashlib
import io
import os
import sys

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

import s3_version_md5 as mod  # noqa: E402


class _S3:
    def __init__(self, data: bytes, fail: bool = False):
        self.data, self.fail, self.calls = data, fail, []

    def get_object(self, **kw):
        self.calls.append(kw)
        if self.fail:
            raise RuntimeError("AccessDenied")
        return {"Body": io.BytesIO(self.data)}


_ARGS = ["--bucket", "b", "--key", "jars/x.zip", "--version-id", "v1"]


def test_prints_md5_of_the_named_version(capsys):
    data = os.urandom(3 * mod.CHUNK + 17)   # several chunks
    s3 = _S3(data)
    assert mod.main(_ARGS, s3=s3) == 0
    assert capsys.readouterr().out.strip() == hashlib.md5(data).hexdigest()
    assert s3.calls == [{"Bucket": "b", "Key": "jars/x.zip", "VersionId": "v1"}]


def test_read_error_is_exit_1_with_nothing_on_stdout(capsys):
    assert mod.main(_ARGS, s3=_S3(b"", fail=True)) == 1
    assert capsys.readouterr().out == ""


def test_empty_or_missing_version_is_exit_1(capsys):
    assert mod.main(["--bucket", "b", "--key", "k", "--version-id", " "], s3=_S3(b"x")) == 1
    assert mod.main(["--bucket", "b", "--key", "k"], s3=_S3(b"x")) == 1
    assert capsys.readouterr().out == ""
