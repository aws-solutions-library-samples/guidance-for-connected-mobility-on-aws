"""flink_code_check.py (spec 2026-12-21-flink-code-pins): verdicts per app, refusal, allow-list, verify-live.

Fake AWS reads (the Live class); the live run against staging is in the spec's decisions.md.
Mutations recorded there: drop an app's ObjectVersion in the planned template → CODE-CHANGE refused; make
RESTART-SAME-CODE compare key only → the "other version, other bytes" case passes and the test fails.
"""
import copy
import json
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent))
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import flink_code_check as fc  # noqa: E402
from stacks import flink_code_pins  # noqa: E402

STACK = "cms-x-flink"
BUCKET = "jar-bucket"
KEY = flink_code_pins.SHARED_JAR_KEY
MD5_A, MD5_B, MD5_C = "a" * 32, "b" * 32, "c" * 32


class FakeLive:
    def __init__(self, apps=None, objects=None, deployed=None, exports=None, contents=None):
        self.apps = apps or {}            # name -> {bucket,key,version,md5}
        self.objects = objects or {}      # (key, version|None) -> etag; None key = newest
        self.contents = contents or {}    # (key, version|None) -> MD5 of the bytes (a download); absent = unknown
        self.downloads = []
        self.deployed = deployed          # template dict or None
        self.exports = exports or {"cms-x-flink-jar-bucket": BUCKET, "cms-x-flink-jar-s3-key": KEY}

    def export(self, name):
        if name not in self.exports:
            raise fc.Unresolvable(f"no export {name}")
        return self.exports[name]

    def physical_id(self, stack, lid):
        assert lid == "JarBucket"
        return BUCKET

    def deployed_template(self, stack):
        return self.deployed

    def app_code(self, name):
        return self.apps.get(name)

    def etag(self, bucket, key, version):
        assert bucket == BUCKET
        return self.objects.get((key, version))

    def object_md5(self, bucket, key, version):
        assert bucket == BUCKET
        self.downloads.append((key, version))
        return self.contents.get((key, version))


def _app(name, key=KEY, version=None, bucket_arn=None):
    loc = {"BucketARN": bucket_arn or {"Fn::GetAtt": ["JarBucket", "Arn"]}, "FileKey": key}
    if version:
        loc["ObjectVersion"] = version
    return {"Type": fc.APP_TYPE, "Properties": {
        "ApplicationName": name, "RuntimeEnvironment": "FLINK-1_18",
        "ApplicationConfiguration": {"ApplicationCodeConfiguration": {
            "CodeContent": {"S3ContentLocation": loc}, "CodeContentType": "ZIPFILE"}}}}


def _assembly(tmp_path, resources, jar_bytes=None):
    tpl = {"Resources": resources}
    (tmp_path / f"{STACK}.template.json").write_text(json.dumps(tpl))
    if jar_bytes is not None:
        d = tmp_path / "asset.abc123"
        d.mkdir()
        (d / fc.JAR_NAME).write_bytes(jar_bytes)
        tpl["Resources"]["Deploy"] = {"Type": fc.BUCKET_DEPLOYMENT_TYPE, "Properties": {}}
        (tmp_path / f"{STACK}.template.json").write_text(json.dumps(tpl))
    return tmp_path


def _live_app(version, md5, key=KEY):
    return {"bucket": BUCKET, "key": key, "version": version, "md5": md5}


def _one(results):
    assert len(results) == 1
    return results[0]


def test_pinned_same_bytes_is_restart_same_code(tmp_path):
    asm = _assembly(tmp_path, {"A": _app("a", version="v2")})
    live = FakeLive(apps={"a": _live_app(None, MD5_A)}, objects={(KEY, "v2"): MD5_A}, deployed={"Resources": {}})
    r = _one(fc.check_stack(asm, STACK, live, set()))
    assert (r.verdict, r.refused) == ("RESTART-SAME-CODE", False)


def test_pinned_other_bytes_is_refused(tmp_path):
    asm = _assembly(tmp_path, {"A": _app("a", version="v2")})
    live = FakeLive(apps={"a": _live_app("v1", MD5_A)}, objects={(KEY, "v2"): MD5_B}, deployed={"Resources": {}})
    r = _one(fc.check_stack(asm, STACK, live, set()))
    assert (r.verdict, r.refused) == ("CODE-CHANGE", True)


def test_planned_change_is_allowed(tmp_path):
    asm = _assembly(tmp_path, {"A": _app("a", version="v2")})
    live = FakeLive(apps={"a": _live_app("v1", MD5_A)}, objects={(KEY, "v2"): MD5_B}, deployed={"Resources": {}})
    r = _one(fc.check_stack(asm, STACK, live, {"a"}))
    assert (r.verdict, r.refused) == ("CODE-CHANGE", False)


def test_multipart_same_key_and_version_is_same_code(tmp_path):
    asm = _assembly(tmp_path, {"A": _app("a", version="v1")})
    live = FakeLive(apps={"a": _live_app("v1", MD5_A)}, objects={(KEY, "v1"): "913495c3b95f2f8e8c2dd42dacd139ca-5"},
                    deployed={"Resources": {}})
    assert _one(fc.check_stack(asm, STACK, live, set())).verdict == "RESTART-SAME-CODE"


def test_multipart_other_version_is_refused(tmp_path):
    asm = _assembly(tmp_path, {"A": _app("a", version="v2")})
    live = FakeLive(apps={"a": _live_app("v1", MD5_A)}, objects={(KEY, "v2"): "913495c3b95f2f8e8c2dd42dacd139ca-5"},
                    deployed={"Resources": {}})
    assert _one(fc.check_stack(asm, STACK, live, set())).refused


def test_same_version_other_key_is_refused(tmp_path):
    """Key and version must both match for a multipart object; a version ID alone says nothing across keys."""
    asm = _assembly(tmp_path, {"A": _app("a", version="v1")})
    live = FakeLive(apps={"a": _live_app("v1", MD5_A, key="jars/other.zip")},
                    objects={(KEY, "v1"): "913495c3b95f2f8e8c2dd42dacd139ca-5"}, deployed={"Resources": {}})
    assert _one(fc.check_stack(asm, STACK, live, set())).refused


def test_missing_pinned_version_is_refused_even_if_allowed(tmp_path):
    asm = _assembly(tmp_path, {"A": _app("a", version="gone")})
    live = FakeLive(apps={"a": _live_app("v1", MD5_A)}, deployed={"Resources": {}})
    r = _one(fc.check_stack(asm, STACK, live, {"a"}))
    assert (r.verdict, r.refused) == ("REFUSE", True)


def test_unchanged_properties_are_not_updated(tmp_path):
    res = {"A": _app("a")}  # unpinned, and newest has other bytes: still fine, CloudFormation won't touch it
    asm = _assembly(tmp_path, copy.deepcopy(res))
    live = FakeLive(apps={"a": _live_app(None, MD5_A)}, objects={(KEY, None): MD5_B}, deployed={"Resources": res})
    r = _one(fc.check_stack(asm, STACK, live, set()))
    assert (r.verdict, r.refused) == ("NOT-UPDATED", False)


def test_dropped_pin_is_refused(tmp_path):
    """The mutation the prompt names: one app's ObjectVersion gone from the plan → the check fails."""
    deployed = {"Resources": {"A": _app("a", version="v1")}}
    asm = _assembly(tmp_path, {"A": _app("a")})
    live = FakeLive(apps={"a": _live_app("v1", MD5_A)}, objects={(KEY, None): MD5_B}, deployed=deployed)
    assert _one(fc.check_stack(asm, STACK, live, set())).refused


def test_unpinned_needs_upload_and_newest_both_live(tmp_path):
    """Review c1 W1: an unpinned app gets the newest when it updates, which is this deploy's upload only if the upload
    runs and finishes first; both must be the live bytes."""
    import hashlib
    jar = b"jar bytes"
    md5 = hashlib.md5(jar).hexdigest()  # noqa: S324
    asm = _assembly(tmp_path, {"A": _app("a")}, jar_bytes=jar)
    live = FakeLive(apps={"a": _live_app(None, md5)}, objects={(KEY, None): md5}, deployed={"Resources": {}})
    assert _one(fc.check_stack(asm, STACK, live, set())).verdict == "RESTART-SAME-CODE"
    live.objects[(KEY, None)] = MD5_B          # upload = live, newest other bytes → refused
    assert _one(fc.check_stack(asm, STACK, live, set())).refused
    live.objects[(KEY, None)] = md5
    live.apps["a"]["md5"] = MD5_C              # newest = upload, both other than live → refused
    assert _one(fc.check_stack(asm, STACK, live, set())).refused
    live.objects[(KEY, None)] = MD5_C          # newest = live, but this deploy uploads other bytes first → refused
    assert _one(fc.check_stack(asm, STACK, live, set())).refused


def test_rollback_exposure(tmp_path, capsys):
    """An app whose deployed (pre-deploy) location holds other bytes is listed: a rollback would load them."""
    deployed = {"Resources": {"A": _app("a"), "B": _app("b", version="v3")}}
    asm = _assembly(tmp_path, {"A": _app("a", version="v1"), "B": _app("b", version="v3", key="jars/b.zip")})
    live = FakeLive(apps={"a": _live_app("v1", MD5_A), "b": _live_app("v3", MD5_C)},
                    objects={(KEY, "v1"): MD5_A, (KEY, None): MD5_B, ("jars/b.zip", "v3"): MD5_C, (KEY, "v3"): MD5_C},
                    deployed=deployed)
    res = {r.app: r for r in fc.check_stack(asm, STACK, live, set())}
    assert res["a"].rollback.startswith("DIFFERENT") and res["b"].rollback == "same"
    args = ["--assembly", str(asm), "--stack", STACK, "--region", "us-west-2"]
    assert fc.main(args, live_factory=lambda: live) == 0  # informational, not a refusal
    out = capsys.readouterr().out
    assert "ROLLBACK-EXPOSURE  a:" in out and "ROLLBACK-EXPOSURE  b:" not in out


def test_unpinned_imported_key_uses_newest(tmp_path):
    app = _app("a", key={"Fn::ImportValue": "cms-x-flink-jar-s3-key"},
               bucket_arn={"Fn::Join": ["", ["arn:aws:s3:::", {"Fn::ImportValue": "cms-x-flink-jar-bucket"}]]})
    asm = _assembly(tmp_path, {"A": app})
    live = FakeLive(apps={"a": _live_app(None, MD5_A)}, objects={(KEY, None): MD5_A}, deployed={"Resources": {}})
    assert _one(fc.check_stack(asm, STACK, live, set())).verdict == "RESTART-SAME-CODE"
    live.objects[(KEY, None)] = MD5_B
    assert _one(fc.check_stack(asm, STACK, live, set())).refused


def test_new_app_passes(tmp_path):
    asm = _assembly(tmp_path, {"A": _app("a")})
    assert _one(fc.check_stack(asm, STACK, FakeLive(deployed=None), set())).verdict == "NEW"


def test_unresolvable_location_is_refused(tmp_path):
    asm = _assembly(tmp_path, {"A": _app("a", key={"Fn::Sub": "x"})})
    live = FakeLive(apps={"a": _live_app("v1", MD5_A)}, deployed={"Resources": {}})
    assert _one(fc.check_stack(asm, STACK, live, set())).verdict == "REFUSE"


def test_main_exit_codes(tmp_path, capsys):
    asm = _assembly(tmp_path, {"A": _app("a", version="v2"), "B": _app("b", version="v3")})
    live = FakeLive(apps={"a": _live_app("v1", MD5_A), "b": _live_app("v3", MD5_C)},
                    objects={(KEY, "v2"): MD5_B, (KEY, "v3"): MD5_C}, deployed={"Resources": {}})
    args = ["--assembly", str(asm), "--stack", STACK, "--region", "us-west-2"]
    assert fc.main(args, live_factory=lambda: live) == 1
    assert "REFUSED: 1 app(s)" in capsys.readouterr().out
    assert fc.main(args + ["--allow-change", "a"], live_factory=lambda: live) == 0
    out = capsys.readouterr().out
    assert "restarts (2): a, b" in out and "PASS" in out
    assert fc.main(args + ["--allow-change", "a,typo"], live_factory=lambda: live) == 1


def test_verify_live(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv(flink_code_pins.PINS_DIR_ENV, str(tmp_path))
    (tmp_path / "x-us-west-2.json").write_text(json.dumps({"apps": {
        "a": {"key": KEY, "version": "v1", "md5": MD5_A}, "b": {"key": KEY, "version": "v2", "md5": MD5_B}}}))
    live = FakeLive(apps={"a": _live_app("v1", MD5_A), "b": _live_app("v2", MD5_B)})
    args = ["--verify-live", "--stage", "x", "--region", "us-west-2"]
    assert fc.main(args, live_factory=lambda: live) == 0
    live.apps["b"] = _live_app(None, MD5_B)  # same bytes but unpinned live: the pin isn't what runs
    assert fc.main(args, live_factory=lambda: live) == 1
    assert "DIFF b" in capsys.readouterr().out


def test_rollback_unknown_when_the_jar_upload_changes(tmp_path):
    """Review c2 S1: a rolled-back BucketDeployment re-uploads the previous asset, so an unpinned deployed location's
    rollback bytes are unknown; an app pinned to its own key still sees the stack's upload."""
    jar = b"new jar"
    asm = _assembly(tmp_path, {"A": _app("a", version="v1", key="jars/a.zip")}, jar_bytes=jar)
    deployed = {"Resources": {"A": _app("a")}}  # no Deploy resource deployed yet → the upload changes
    live = FakeLive(apps={"a": _live_app("v1", MD5_A, key="jars/a.zip")},
                    objects={("jars/a.zip", "v1"): MD5_A, (KEY, None): MD5_A}, deployed=deployed)
    r = _one(fc.check_stack(asm, STACK, live, set()))
    assert r.verdict == "RESTART-SAME-CODE" and r.rollback.startswith("UNKNOWN")
    # Same BucketDeployment deployed: the upload still lands on the shared key and differs from live → DIFFERENT.
    deployed["Resources"]["Deploy"] = {"Type": fc.BUCKET_DEPLOYMENT_TYPE, "Properties": {}}
    r = _one(fc.check_stack(asm, STACK, live, set()))
    assert r.rollback.startswith("DIFFERENT"), r.rollback


MULTIPART = "582a881e0f8f7d1a3c4b5e6f708192a3-5"


def test_fresh_stage_unpinned_multipart_newest_with_live_bytes_is_same_code(tmp_path):
    """S8 step 4: a stage with no pins file whose shared key's newest is a multipart upload. Its ETag is not an MD5,
    so the check downloads and hashes it; the same bytes as live is a restart, not a refusal."""
    asm = _assembly(tmp_path, {"A": _app("a")})
    live = FakeLive(apps={"a": _live_app(None, MD5_A)}, objects={(KEY, None): MULTIPART},
                    contents={(KEY, None): MD5_A}, deployed={"Resources": {}})
    r = _one(fc.check_stack(asm, STACK, live, set()))
    assert (r.verdict, r.refused) == ("RESTART-SAME-CODE", False)
    assert live.downloads == [(KEY, None)] * len(live.downloads) and live.downloads


def test_unpinned_multipart_newest_with_other_bytes_is_refused(tmp_path):
    asm = _assembly(tmp_path, {"A": _app("a")})
    live = FakeLive(apps={"a": _live_app(None, MD5_A)}, objects={(KEY, None): MULTIPART},
                    contents={(KEY, None): MD5_B}, deployed={"Resources": {}})
    assert _one(fc.check_stack(asm, STACK, live, set())).refused


def test_unpinned_multipart_newest_still_needs_the_upload_to_be_live(tmp_path):
    asm = _assembly(tmp_path, {"A": _app("a")}, jar_bytes=b"rebuilt jar")
    live = FakeLive(apps={"a": _live_app(None, MD5_A)}, objects={(KEY, None): MULTIPART},
                    contents={(KEY, None): MD5_A}, deployed={"Resources": {}})
    assert _one(fc.check_stack(asm, STACK, live, set())).refused


def test_pinned_multipart_other_version_with_live_bytes_is_same_code(tmp_path):
    asm = _assembly(tmp_path, {"A": _app("a", version="v2")})
    live = FakeLive(apps={"a": _live_app("v1", MD5_A)}, objects={(KEY, "v2"): MULTIPART},
                    contents={(KEY, "v2"): MD5_A}, deployed={"Resources": {}})
    assert _one(fc.check_stack(asm, STACK, live, set())).verdict == "RESTART-SAME-CODE"


def test_matching_etag_needs_no_download(tmp_path):
    asm = _assembly(tmp_path, {"A": _app("a", version="v2")})
    live = FakeLive(apps={"a": _live_app(None, MD5_A)}, objects={(KEY, "v2"): MD5_A}, deployed={"Resources": {}})
    assert _one(fc.check_stack(asm, STACK, live, set())).verdict == "RESTART-SAME-CODE"
    assert live.downloads == []


def test_rollback_same_when_multipart_newest_holds_live_bytes(tmp_path):
    deployed = {"Resources": {"A": _app("a")}}
    asm = _assembly(tmp_path, {"A": _app("a", version="v1")})
    live = FakeLive(apps={"a": _live_app("v1", MD5_A)}, objects={(KEY, "v1"): MD5_A, (KEY, None): MULTIPART},
                    contents={(KEY, None): MD5_A}, deployed=deployed)
    assert _one(fc.check_stack(asm, STACK, live, set())).rollback == "same"
    live.contents[(KEY, None)] = MD5_B
    assert _one(fc.check_stack(asm, STACK, live, set())).rollback.startswith("DIFFERENT")


class _Body:
    def __init__(self, data):
        self.data = data

    def read(self, n):
        out, self.data = self.data[:n], self.data[n:]
        return out


class _S3:
    """Real Live.object_md5 against a stubbed S3: newest resolved by HEAD's VersionId, hashed, cached."""

    class exceptions:
        ClientError = Exception

    def __init__(self, blobs, head_version="v9"):
        self.blobs, self.gets, self.head_version = blobs, [], head_version

    def head_object(self, Bucket, Key, VersionId=None):
        return {"VersionId": self.head_version, "ETag": '"x-2"'} if self.head_version else {"ETag": '"x-2"'}

    def get_object(self, Bucket, Key, VersionId=None):
        self.gets.append(VersionId)
        return {"Body": _Body(self.blobs[VersionId])}


def _real_live(s3):
    live = fc.Live.__new__(fc.Live)
    live._md5_cache = {}
    live.s3 = s3
    return live


def test_live_object_md5_hashes_the_head_version_once():
    import hashlib
    live = _real_live(_S3({"v9": b"x" * (3 << 20)}))
    want = hashlib.md5(b"x" * (3 << 20)).hexdigest()  # noqa: S324
    assert live.object_md5(BUCKET, KEY, None) == want
    assert live.object_md5(BUCKET, KEY, "v9") == want
    assert live.s3.gets == ["v9"]


def test_live_object_md5_hashes_each_version_separately():
    """Review c1 W3: one version's hash must never answer for another (cache keyed by version)."""
    import hashlib
    live = _real_live(_S3({"v1": b"one", "v2": b"two"}))
    assert live.object_md5(BUCKET, KEY, "v1") == hashlib.md5(b"one").hexdigest()  # noqa: S324
    assert live.object_md5(BUCKET, KEY, "v2") == hashlib.md5(b"two").hexdigest()  # noqa: S324
    assert live.s3.gets == ["v1", "v2"]


def test_live_object_md5_downloads_the_null_version_by_id():
    """Review c1 W2: a pinned "null" version is fetched as that version, never as the newest."""
    import hashlib
    live = _real_live(_S3({"null": b"old", None: b"newest"}))
    assert live.object_md5(BUCKET, KEY, "null") == hashlib.md5(b"old").hexdigest()  # noqa: S324
    assert live.s3.gets == ["null"]


def test_live_object_md5_refuses_newest_without_a_version_id():
    """Review c1 S2: an unversioned bucket gives no version to hash by, so the bytes aren't judged."""
    live = _real_live(_S3({None: b"x"}, head_version=None))
    assert live.object_md5(BUCKET, KEY, None) is None and live.s3.gets == []


def test_md5_differing_only_in_the_last_character_is_a_code_change(tmp_path):
    """Security c1 S2: the downloaded MD5 must equal CodeMD5 in full."""
    asm = _assembly(tmp_path, {"A": _app("a")})
    live = FakeLive(apps={"a": _live_app(None, MD5_A)}, objects={(KEY, None): MULTIPART},
                    contents={(KEY, None): MD5_A[:-1] + "b"}, deployed={"Resources": {}})
    assert _one(fc.check_stack(asm, STACK, live, set())).refused


def test_live_object_md5_hashes_past_the_first_chunk():
    import hashlib
    blob = b"y" * (1 << 20) + b"tail"
    live = _real_live(_S3({"v1": blob}))
    assert live.object_md5(BUCKET, KEY, "v1") == hashlib.md5(blob).hexdigest()  # noqa: S324
