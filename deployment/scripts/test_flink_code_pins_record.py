"""flink_code_pins_record.py: which object version an unpinned app is recorded at (CMS v0.6.1 S8 step 4).

A stage's shared JAR key is uploaded by the Flink stack's BucketDeployment, which uses a multipart upload for a JAR
this size, so no version's ETag equals the app's CodeMD5. Before this, `make flink-code-pins-record` refused those
apps ("pin it by hand") on every new stage and every upgrade from v0.6.0. Fake AWS clients; the live run against
staging is in the spec's decisions.md
(.kiro/specs/2026-12-21-flink-code-pins/, 2026-12-21 23:40Z).
"""
import hashlib
import sys
from datetime import datetime, timedelta
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import flink_code_pins_record as rec  # noqa: E402

BUCKET, KEY = "jar-bucket", "jars/cms-telemetry-processor-1.0.0.zip"
T0 = datetime(2026, 12, 1)


def _md5(b: bytes) -> str:
    return hashlib.md5(b).hexdigest()  # noqa: S324


class _Body:
    def __init__(self, data):
        self.data = data

    def read(self, n):
        out, self.data = self.data[:n], self.data[n:]
        return out


class FakeKda:
    def __init__(self, apps):
        self.apps = apps  # name -> (version or None, md5)

    def list_applications(self, **kw):
        return {"ApplicationSummaries": [{"ApplicationName": n} for n in self.apps]}

    def describe_application(self, ApplicationName):
        version, md5 = self.apps[ApplicationName]
        loc = {"BucketARN": f"arn:aws:s3:::{BUCKET}", "FileKey": KEY, **({"ObjectVersion": version} if version else {})}
        return {"ApplicationDetail": {"ApplicationConfigurationDescription": {
            "ApplicationCodeConfigurationDescription": {"CodeContentDescription": {
                "S3ApplicationCodeLocationDescription": loc, "CodeMD5": md5}}}}}


class FakeS3:
    def __init__(self, objs):
        # objs: list of (version_id, bytes, etag-or-None); index 0 is the oldest. etag None = multipart.
        self.objs, self.gets = objs, []

    def get_paginator(self, name):
        assert name == "list_object_versions"
        outer = self

        class P:
            def paginate(self, Bucket, Prefix):
                vs = [{"Key": KEY, "VersionId": vid, "LastModified": T0 + timedelta(hours=i),
                       "ETag": f'"{etag or _md5(data)[:30] + "-5"}"'} for i, (vid, data, etag) in enumerate(outer.objs)]
                vs.append({"Key": KEY + ".other", "VersionId": "x", "LastModified": T0, "ETag": '"y"'})
                return [{"Versions": vs}]
        return P()

    def get_object(self, Bucket, Key, VersionId):
        self.gets.append(VersionId)
        return {"Body": _Body(next(d for v, d, _ in self.objs if v == VersionId))}


def test_single_part_etag_is_used_without_download():
    s3 = FakeS3([("v1", b"a", _md5(b"a")), ("v2", b"b", _md5(b"b"))])
    apps, errors = rec.record(FakeKda({"app": (None, _md5(b"a"))}), s3, BUCKET)
    assert (apps["app"]["version"], errors, s3.gets) == ("v1", [], [])


def test_multipart_versions_are_hashed_newest_first_until_one_matches():
    s3 = FakeS3([("v1", b"a", None), ("v2", b"b", None), ("v3", b"c", None)])
    apps, errors = rec.record(FakeKda({"app": (None, _md5(b"b"))}), s3, BUCKET)
    assert errors == [] and apps["app"] == {"key": KEY, "version": "v2", "md5": _md5(b"b")}
    assert s3.gets == ["v3", "v2"]  # stops at the match, v1 never downloaded


def test_a_version_another_app_runs_is_hashed_first():
    s3 = FakeS3([("v1", b"a", None), ("v2", b"a", None), ("v3", b"c", None)])
    kda = FakeKda({"pinned": ("v1", _md5(b"a")), "unpinned": (None, _md5(b"a"))})
    apps, errors = rec.record(kda, s3, BUCKET)
    assert errors == [] and apps["unpinned"]["version"] == "v1" and s3.gets == ["v1"]


def test_each_version_is_downloaded_once_across_apps():
    s3 = FakeS3([("v1", b"a", None), ("v2", b"b", None)])
    apps, errors = rec.record(FakeKda({"x": (None, _md5(b"a")), "y": (None, _md5(b"a"))}), s3, BUCKET)
    assert errors == [] and apps["x"]["version"] == apps["y"]["version"] == "v1"
    assert sorted(s3.gets) == ["v1", "v2"]


def test_no_matching_bytes_is_refused():
    s3 = FakeS3([("v1", b"a", None)])
    apps, errors = rec.record(FakeKda({"app": (None, _md5(b"z"))}), s3, BUCKET)
    assert apps == {} and len(errors) == 1 and "pin it by hand" in errors[0]


def test_downloads_are_capped_per_key(monkeypatch):
    monkeypatch.setattr(rec, "MAX_HASHED", 2)
    s3 = FakeS3([("v1", b"a", None), ("v2", b"b", None), ("v3", b"c", None)])
    apps, errors = rec.record(FakeKda({"app": (None, _md5(b"a"))}), s3, BUCKET)
    assert apps == {} and errors and s3.gets == ["v3", "v2"]


def test_hash_covers_every_chunk():
    """Security c1 S2: versions that differ only after the first 1 MiB must not match."""
    head = b"x" * (1 << 20)
    s3 = FakeS3([("v1", head + b"old", None), ("v2", head + b"new", None)])
    apps, errors = rec.record(FakeKda({"app": (None, _md5(head + b"old"))}), s3, BUCKET)
    assert errors == [] and apps["app"]["version"] == "v1" and s3.gets == ["v2", "v1"]
