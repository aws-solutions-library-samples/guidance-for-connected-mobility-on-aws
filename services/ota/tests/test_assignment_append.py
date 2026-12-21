# SPDX-License-Identifier: Apache-2.0
"""``S3Assignments.append`` is a conditional read-modify-write (review "Late joiners can drop out")."""
from __future__ import annotations

import hashlib
import io
import json

import pytest
from botocore.exceptions import ClientError

from services.ota import cohort

KEY = "ota/assignments/camp-1/wave-1.json"


def _precondition_failed():
    return ClientError({"Error": {"Code": "PreconditionFailed"},
                        "ResponseMetadata": {"HTTPStatusCode": 412}}, "PutObject")


class _ConditionalS3:
    """S3 fake honouring ``IfMatch``/``IfNoneMatch``. ``before_put`` runs between a caller's read and its write,
    standing in for a concurrent writer; ``always_412`` makes every conditional put fail."""

    def __init__(self):
        self.objects: dict[str, bytes] = {}
        self.puts: list[dict] = []
        self.before_put = []          # callables, one popped per put
        self.always_412 = False

    @staticmethod
    def _etag(body: bytes) -> str:
        return '"' + hashlib.md5(body).hexdigest() + '"'  # noqa: S324 (S3 ETag shape, not security)

    def raw_put(self, key: str, vins: list[str]) -> None:
        self.objects[key] = json.dumps(vins).encode("utf-8")

    def put_object(self, *, Bucket, Key, Body, ContentType, IfMatch=None, IfNoneMatch=None):  # noqa: N803
        if self.before_put:
            self.before_put.pop(0)(self)
        self.puts.append({"Key": Key, "IfMatch": IfMatch, "IfNoneMatch": IfNoneMatch})
        if self.always_412:
            raise _precondition_failed()
        if IfNoneMatch == "*" and Key in self.objects:
            raise _precondition_failed()
        if IfMatch is not None and (Key not in self.objects or self._etag(self.objects[Key]) != IfMatch):
            raise _precondition_failed()
        self.objects[Key] = bytes(Body)

    def get_object(self, *, Bucket, Key):  # noqa: N803
        if Key not in self.objects:
            raise ClientError({"Error": {"Code": "NoSuchKey"}}, "GetObject")
        body = self.objects[Key]
        return {"Body": io.BytesIO(body), "ETag": self._etag(body)}


def _stored(s3) -> list[str]:
    return json.loads(s3.objects[KEY])


def test_concurrent_append_between_read_and_write_both_land():
    s3 = _ConditionalS3()
    s3.raw_put(KEY, ["MER00000000000101"])
    store = cohort.S3Assignments(s3, "bucket")
    other = cohort.S3Assignments(s3, "bucket")
    # Another append writes after this one read: this one's IfMatch now names a stale ETag.
    s3.before_put.append(lambda _s3: other.append("camp-1", 1, ["MER00000000000103"]))
    store.append("camp-1", 1, ["MER00000000000102"])
    assert _stored(s3) == ["MER00000000000101", "MER00000000000103", "MER00000000000102"]
    assert s3.puts[0]["IfMatch"] is not None and s3.puts[0]["IfNoneMatch"] is None


def test_create_race_retries_as_update():
    s3 = _ConditionalS3()
    store = cohort.S3Assignments(s3, "bucket")
    s3.before_put.append(lambda s: s.raw_put(KEY, ["MER00000000000105"]))
    store.append("camp-1", 1, ["MER00000000000104"])
    assert s3.puts[0]["IfNoneMatch"] == "*"           # first attempt: create
    assert s3.puts[-1]["IfMatch"] is not None         # retry: update over the racer's object
    assert _stored(s3) == ["MER00000000000105", "MER00000000000104"]


def test_six_consecutive_412s_raise_and_five_then_success_lands():
    s3 = _ConditionalS3()
    s3.raw_put(KEY, ["MER00000000000101"])
    store = cohort.S3Assignments(s3, "bucket")
    s3.always_412 = True
    with pytest.raises(cohort.CohortRefused) as e:
        store.append("camp-1", 1, ["MER00000000000102"])
    assert e.value.code == "ASSIGNMENT_CONTENDED"
    assert len(s3.puts) == 6
    assert _stored(s3) == ["MER00000000000101"]

    s3.always_412, s3.puts = False, []
    for i in range(5):
        s3.before_put.append(lambda s, i=i: s.raw_put(KEY, ["MER00000000000101", f"MER0000000000020{i}"]))
    store.append("camp-1", 1, ["MER00000000000102"])
    assert len(s3.puts) == 6
    assert _stored(s3) == ["MER00000000000101", "MER00000000000204", "MER00000000000102"]


def test_duplicates_not_added_twice_and_existing_order_kept():
    """New VINs go after the stored list, so the approved prefix is never reordered (review G5 cycle 3 W1)."""
    s3 = _ConditionalS3()
    s3.raw_put(KEY, ["MER00000000000101", "MER00000000000103"])
    store = cohort.S3Assignments(s3, "bucket")
    store.append("camp-1", 1, ["MER00000000000103", "MER00000000000104", "MER00000000000102", "MER00000000000102"])
    assert _stored(s3) == ["MER00000000000101", "MER00000000000103", "MER00000000000102", "MER00000000000104"]
    s3.puts = []
    store.append("camp-1", 1, ["MER00000000000101"])  # nothing new: no write
    assert s3.puts == []


def test_single_append_encoding_equals_write_once_encoding():
    vins = ["MER00000000000102", "MER00000000000101"]
    a, b = _ConditionalS3(), _ConditionalS3()
    cohort.S3Assignments(a, "bucket").append("camp-1", 1, vins)
    cohort.S3Assignments(b, "bucket").put_once("camp-1", 1, cohort.split_waves(vins, [{"wave": 1, "size": 2}])[0])
    assert a.objects[KEY] == b.objects[KEY]


class _DeniedS3:
    """S3 without s3:ListBucket answers a missing key 403 AccessDenied (SDV T8.5 live, 2026-12-16)."""

    def __init__(self):
        self.puts = 0

    def get_object(self, *, Bucket, Key):  # noqa: N803
        raise ClientError({"Error": {"Code": "AccessDenied"}, "ResponseMetadata": {"HTTPStatusCode": 403}},
                          "GetObject")

    def put_object(self, **kw):
        self.puts += 1


@pytest.mark.parametrize("read", ["append", "vins", "remainder"])
def test_a_denied_read_is_never_taken_as_missing(read):
    """Fail closed: AccessDenied propagates; it is not "no wave file yet" (the API role's ListBucket makes a real
    missing key 404). Adding AccessDenied to the missing-codes would turn a denied read into an empty wave."""
    s3 = _DeniedS3()
    a = cohort.S3Assignments(s3, "b")
    call = {"append": lambda: a.append("c1", 1, ["V1"]), "vins": lambda: a.vins("c1", 1),
            "remainder": lambda: a.remainder("c1")}[read]
    with pytest.raises(ClientError) as e:
        call()
    assert e.value.response["Error"]["Code"] == "AccessDenied" and s3.puts == 0
