# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""
Red-phase tests for content_key, upload_content_addressed, publish_pointer,
rollback, and unpublish (2c T1.4b-2, review-g1-cycle1 Critical).

Rollback refusals expect ValueError (D3: missing MANIFEST, another base,
missing object, mismatched sync_id); FakeTable evaluates attribute_not_exists(pk)
and syncId = :expected; FakeS3.get_object raises NoSuchKey for missing keys.
"""

from __future__ import annotations

import io
import os
import sys
import time

import pytest

_SCRIPTS_DIR = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
if _SCRIPTS_DIR not in sys.path:
    sys.path.insert(0, _SCRIPTS_DIR)

from generate_decoder_manifest import (
    GuardRefused,
    ObjectConflict,
    PointerRaced,
    content_key,
    publish_pointer,
    rollback,
    unpublish,
    upload_content_addressed,
)

# ---------------------------------------------------------------------------
# Test constants
# ---------------------------------------------------------------------------
BASE = "meridian-azimuth-v1"
HASH12 = "abc123def456"  # exactly 12 hex chars
SYNC_ID = f"meridian-azimuth-v1@{HASH12}"
OLD_HASH12 = "aabbcc112233"
OLD_SYNC_ID = f"meridian-azimuth-v1@{OLD_HASH12}"
S3_KEY = f"fwe-manifests/meridian-azimuth-v1/{HASH12}.bin"


def _proto_sync_id_bytes(sync_id: str) -> bytes:
    """Minimal valid DecoderManifest bytes: only field 1 (sync_id string) set.
    Protobuf field 1, wire type 2 (length-delimited): tag=0x0a, varint length, UTF-8 bytes.
    Works for sync_id lengths < 128 bytes (all practical sync_ids are ~32 chars).
    """
    encoded = sync_id.encode("utf-8")
    assert len(encoded) < 128, f"sync_id too long for single-byte varint: {sync_id!r}"
    return b"\x0a" + bytes([len(encoded)]) + encoded


# ---------------------------------------------------------------------------
# Fakes
# ---------------------------------------------------------------------------

class FakeGuard:
    def __init__(self, verdict: str):
        self.verdict = verdict


PASS_GUARD = FakeGuard("PASS")
STOP_GUARD = FakeGuard("STOP")


class FakeS3:
    """S3 fake: raises NoSuchKey ClientError for missing keys; supports 409 retry."""

    def __init__(self):
        self._store: dict[str, bytes] = {}
        self.put_calls: list[dict] = []
        self._conflict_on_next: bool = False  # simulate 409 ConditionalRequestConflict once

    def put_object(self, **kwargs):
        from botocore.exceptions import ClientError
        key = kwargs["Key"]
        body = kwargs["Body"]
        if_none_match = kwargs.get("IfNoneMatch")

        # Record ALL put attempts (including those that raise) so callers can assert call counts.
        self.put_calls.append(dict(kwargs))

        if self._conflict_on_next:
            self._conflict_on_next = False
            raise ClientError(
                {"Error": {"Code": "ConditionalRequestConflict", "Message": "Conflict"}},
                "PutObject",
            )
        if if_none_match == "*" and key in self._store:
            raise ClientError(
                {"Error": {"Code": "PreconditionFailed", "Message": "Precondition Failed"}},
                "PutObject",
            )
        self._store[key] = body

    def get_object(self, **kwargs):
        from botocore.exceptions import ClientError
        key = kwargs["Key"]
        if key not in self._store:
            raise ClientError(
                {"Error": {"Code": "NoSuchKey", "Message": "No such key"}},
                "GetObject",
            )
        return {"Body": io.BytesIO(self._store[key])}


class FakeTable:
    """DynamoDB table fake that evaluates attribute_not_exists(pk) and syncId = :expected.

    Raises ConditionalCheckFailedException when a condition fails.
    Supports _pre_put_hook and _pre_delete_hook callables for race testing.
    """

    def __init__(self, raise_on_next_put: bool = False):
        self.items: dict[tuple, dict] = {}
        self.put_calls: list[dict] = []
        self.delete_calls: list[dict] = []
        self._raise_on_next = raise_on_next_put
        self._pre_put_hook = None    # callable(table) called before condition eval in put_item
        self._pre_delete_hook = None # callable(table) called before condition eval in delete_item

    def _eval_condition(self, item_key: tuple, condition: str, eav: dict) -> bool:
        existing = self.items.get(item_key)
        cond = condition.strip()
        if cond == "attribute_not_exists(pk)":
            return existing is None
        if "syncId = :expected" in cond:
            if existing is None:
                return False
            return existing.get("syncId") == eav.get(":expected")
        if cond == "attribute_exists(syncId)":
            # M1-style wrong condition; evaluate honestly so races show up correctly
            return existing is not None and "syncId" in existing
        # Unknown condition: fail closed
        raise ValueError(f"FakeTable does not recognise condition: {cond!r}")

    def _ccf(self):
        from botocore.exceptions import ClientError
        raise ClientError(
            {"Error": {"Code": "ConditionalCheckFailedException", "Message": "Conditional check failed"}},
            "PutItem",
        )

    def put_item(self, **kwargs):
        if self._raise_on_next:
            self._raise_on_next = False
            self._ccf()
        if self._pre_put_hook is not None:
            self._pre_put_hook(self)
        item = kwargs.get("Item", {})
        pk = item.get("pk", "")
        sk = item.get("sk", "")
        condition = kwargs.get("ConditionExpression", "")
        eav = kwargs.get("ExpressionAttributeValues", {})
        if condition:
            if not self._eval_condition((pk, sk), condition, eav):
                self._ccf()
        self.items[(pk, sk)] = dict(item)
        self.put_calls.append(dict(kwargs))

    def delete_item(self, **kwargs):
        if self._pre_delete_hook is not None:
            self._pre_delete_hook(self)
        key = kwargs.get("Key", {})
        pk = key.get("pk", "")
        sk = key.get("sk", "")
        condition = kwargs.get("ConditionExpression", "")
        eav = kwargs.get("ExpressionAttributeValues", {})
        if condition:
            if not self._eval_condition((pk, sk), condition, eav):
                self._ccf()
        self.items.pop((pk, sk), None)
        self.delete_calls.append(dict(kwargs))

    def get_item(self, Key, **kwargs):
        pk = Key.get("pk", "")
        sk = Key.get("sk", "")
        it = self.items.get((pk, sk))
        return {"Item": it} if it else {}

    def query(self, **kwargs):
        return {"Items": list(self.items.values())}


def _pointer_table(base: str, sync_id: str) -> FakeTable:
    """FakeTable with an existing CURRENT_BUILD pointer for base."""
    t = FakeTable()
    t.items[(f"DECODER#{base}#1", "CURRENT_BUILD")] = {
        "pk": f"DECODER#{base}#1",
        "sk": "CURRENT_BUILD",
        "syncId": sync_id,
    }
    return t


def _publish_pointer_table(base: str, sync_id: str, s3_key: str, old_sync_id: str = None) -> FakeTable:
    """FakeTable set up for a successful publish_pointer call: has MANIFEST + optional pointer."""
    t = FakeTable()
    t.items[(f"DECODER#{sync_id}#1", "MANIFEST")] = {
        "pk": f"DECODER#{sync_id}#1",
        "sk": "MANIFEST",
        "decoderManifestName": base,
        "syncId": sync_id,
        "s3Key": s3_key,
    }
    if old_sync_id is not None:
        t.items[(f"DECODER#{base}#1", "CURRENT_BUILD")] = {
            "pk": f"DECODER#{base}#1",
            "sk": "CURRENT_BUILD",
            "syncId": old_sync_id,
        }
    return t


def _publish_s3(sync_id: str, s3_key: str) -> "FakeS3":
    """FakeS3 with the object at s3_key encoding sync_id."""
    s3 = FakeS3()
    s3._store[s3_key] = _proto_sync_id_bytes(sync_id)
    return s3


def _manifest_table(base: str, sync_id: str, s3_key: str = S3_KEY) -> FakeTable:
    """FakeTable with a MANIFEST item and an existing pointer for rollback tests."""
    t = FakeTable()
    t.items[(f"DECODER#{sync_id}#1", "MANIFEST")] = {
        "pk": f"DECODER#{sync_id}#1",
        "sk": "MANIFEST",
        "decoderManifestName": base,  # C2: derived from sync_id base, matches the passed base
        "syncId": sync_id,
        "s3Key": s3_key,
    }
    return t


def _full_rollback_table(base: str, sync_id: str, old_sync_id: str, s3_key: str = S3_KEY) -> FakeTable:
    """FakeTable with MANIFEST + existing pointer for positive rollback test."""
    t = _manifest_table(base, sync_id, s3_key)
    t.items[(f"DECODER#{base}#1", "CURRENT_BUILD")] = {
        "pk": f"DECODER#{base}#1",
        "sk": "CURRENT_BUILD",
        "syncId": old_sync_id,
    }
    return t


# ---------------------------------------------------------------------------
# MUST 1 — FakeTable evaluates conditions
# ---------------------------------------------------------------------------

def test_faketable_attribute_not_exists_fails_when_item_exists():
    """FakeTable raises ConditionalCheckFailedException for attribute_not_exists(pk) when item present."""
    from botocore.exceptions import ClientError
    t = FakeTable()
    t.items[("pk1", "sk1")] = {"pk": "pk1", "sk": "sk1", "syncId": "x"}
    with pytest.raises(ClientError) as exc:
        t.put_item(Item={"pk": "pk1", "sk": "sk1"}, ConditionExpression="attribute_not_exists(pk)")
    assert exc.value.response["Error"]["Code"] == "ConditionalCheckFailedException"


def test_faketable_attribute_not_exists_passes_when_item_absent():
    """FakeTable allows attribute_not_exists(pk) when the item does not exist."""
    t = FakeTable()
    t.put_item(Item={"pk": "new", "sk": "sk1"}, ConditionExpression="attribute_not_exists(pk)")
    assert ("new", "sk1") in t.items


def test_faketable_sync_id_expected_fails_when_mismatch():
    """FakeTable raises ConditionalCheckFailedException when syncId differs from :expected."""
    from botocore.exceptions import ClientError
    t = FakeTable()
    t.items[("pk1", "sk1")] = {"pk": "pk1", "sk": "sk1", "syncId": "current"}
    with pytest.raises(ClientError) as exc:
        t.put_item(
            Item={"pk": "pk1", "sk": "sk1"},
            ConditionExpression="syncId = :expected",
            ExpressionAttributeValues={":expected": "stale"},
        )
    assert exc.value.response["Error"]["Code"] == "ConditionalCheckFailedException"


def test_faketable_sync_id_expected_passes_when_matches():
    """FakeTable allows syncId = :expected when the value matches the stored item."""
    t = FakeTable()
    t.items[("pk1", "sk1")] = {"pk": "pk1", "sk": "sk1", "syncId": "correct"}
    t.put_item(
        Item={"pk": "pk1", "sk": "sk1", "syncId": "correct"},
        ConditionExpression="syncId = :expected",
        ExpressionAttributeValues={":expected": "correct"},
    )
    assert t.items[("pk1", "sk1")]["syncId"] == "correct"


def test_faketable_unconditional_write_recorded():
    """A put_item with no ConditionExpression is recorded without raising."""
    t = FakeTable()
    t.put_item(Item={"pk": "pk1", "sk": "sk1", "data": "v"})
    assert len(t.put_calls) == 1
    assert t.put_calls[0]["Item"]["data"] == "v"


# ---------------------------------------------------------------------------
# content_key
# ---------------------------------------------------------------------------

def test_content_key_format():
    """content_key splits on @ and builds fwe-manifests/{base}/{hash}.bin."""
    result = content_key("meridian-azimuth-v1@3f1c2a9b7e04")
    assert result == "fwe-manifests/meridian-azimuth-v1/3f1c2a9b7e04.bin"


def test_content_key_no_at_sign():
    """The returned key contains no @ character."""
    key = content_key("meridian-azimuth-v1@3f1c2a9b7e04")
    assert key is not None, "content_key must not return None"
    assert "@" not in key


def test_content_key_refuses_empty_base():
    """content_key raises ValueError when the base part is empty (Suggestion 3)."""
    with pytest.raises(ValueError, match="empty"):
        content_key("@3f1c2a9b7e04")


def test_content_key_refuses_base_with_slash():
    """content_key raises ValueError when the base contains '/' (Suggestion 3)."""
    with pytest.raises(ValueError, match="/"):
        content_key("foo/bar@3f1c2a9b7e04")


# ---------------------------------------------------------------------------
# upload_content_addressed
# ---------------------------------------------------------------------------

def test_upload_first_put_returns_written():
    s3 = FakeS3()
    assert upload_content_addressed(s3, "my-bucket", "fwe-manifests/base/abc123.bin", b"hello") == "written"


def test_upload_first_put_uses_if_none_match():
    s3 = FakeS3()
    upload_content_addressed(s3, "my-bucket", "fwe-manifests/base/abc123.bin", b"hello")
    assert s3.put_calls and s3.put_calls[0].get("IfNoneMatch") == "*"


def test_upload_same_bytes_returns_exists_equal():
    s3 = FakeS3()
    s3._store["fwe-manifests/base/abc123.bin"] = b"hello"
    assert upload_content_addressed(s3, "my-bucket", "fwe-manifests/base/abc123.bin", b"hello") == "exists-equal"


def test_upload_same_bytes_does_not_overwrite():
    s3 = FakeS3()
    s3._store["fwe-manifests/base/abc123.bin"] = b"hello"
    upload_content_addressed(s3, "my-bucket", "fwe-manifests/base/abc123.bin", b"hello")
    assert s3._store["fwe-manifests/base/abc123.bin"] == b"hello"


def test_upload_different_bytes_raises_object_conflict():
    s3 = FakeS3()
    s3._store["fwe-manifests/base/abc123.bin"] = b"hello"
    with pytest.raises(ObjectConflict):
        upload_content_addressed(s3, "my-bucket", "fwe-manifests/base/abc123.bin", b"world")


def test_upload_different_bytes_object_unchanged():
    s3 = FakeS3()
    s3._store["fwe-manifests/base/abc123.bin"] = b"original"
    with pytest.raises(ObjectConflict):
        upload_content_addressed(s3, "my-bucket", "fwe-manifests/base/abc123.bin", b"different")
    assert s3._store["fwe-manifests/base/abc123.bin"] == b"original"


# MUST 6a: FakeS3.get_object raises NoSuchKey for missing keys
def test_fake_s3_get_missing_key_raises_no_such_key():
    """FakeS3.get_object raises ClientError NoSuchKey for a key not in the store."""
    from botocore.exceptions import ClientError
    s3 = FakeS3()
    with pytest.raises(ClientError) as exc:
        s3.get_object(Key="missing/key.bin")
    assert exc.value.response["Error"]["Code"] == "NoSuchKey"


# MUST 6b: 409 ConditionalRequestConflict is retried once then succeeds
def test_upload_409_conflict_retried_once_then_succeeds():
    """A 409 ConditionalRequestConflict on the first put is retried; second put writes successfully."""
    s3 = FakeS3()
    s3._conflict_on_next = True
    result = upload_content_addressed(s3, "my-bucket", "fwe-manifests/base/abc123.bin", b"hello")
    assert result == "written"
    assert len(s3.put_calls) == 2, f"expected 2 put attempts (try + retry), got {len(s3.put_calls)}"


# ---------------------------------------------------------------------------
# MUST 2 — publish_pointer: exact key, values, conditions
# ---------------------------------------------------------------------------

def test_publish_pointer_first_publish_exact_key_and_values():
    """First publish writes exact pk=DECODER#<base>#1, sk=CURRENT_BUILD, correct syncId/s3Key/updatedBy/updatedAt."""
    table = _publish_pointer_table(BASE, SYNC_ID, S3_KEY)
    s3 = _publish_s3(SYNC_ID, S3_KEY)
    t0 = int(time.time())
    publish_pointer(table, BASE, SYNC_ID, S3_KEY, PASS_GUARD, s3=s3, bucket="my-bucket")
    t1 = int(time.time()) + 1
    assert table.put_calls, "expected put_item call"
    item = table.put_calls[-1]["Item"]
    assert item["pk"] == f"DECODER#{BASE}#1", f"wrong pk: {item.get('pk')!r}"
    assert item["sk"] == "CURRENT_BUILD"
    assert item["syncId"] == SYNC_ID, f"wrong syncId: {item.get('syncId')!r}"
    assert item["s3Key"] == S3_KEY, f"wrong s3Key: {item.get('s3Key')!r}"
    assert item.get("previousSyncId") is None, "first publish must not carry previousSyncId"
    assert item["updatedBy"] == "publish"
    updated_at = item.get("updatedAt", 0)
    assert t0 <= updated_at <= t1, f"updatedAt={updated_at} not near now ({t0}..{t1})"


def test_publish_pointer_first_publish_uses_attribute_not_exists():
    """First publish uses attribute_not_exists(pk) in the condition and carries no :expected."""
    table = _publish_pointer_table(BASE, SYNC_ID, S3_KEY)
    s3 = _publish_s3(SYNC_ID, S3_KEY)
    publish_pointer(table, BASE, SYNC_ID, S3_KEY, PASS_GUARD, s3=s3, bucket="my-bucket")
    assert table.put_calls
    cond = table.put_calls[-1].get("ConditionExpression", "")
    assert "attribute_not_exists" in cond, f"expected attribute_not_exists in condition, got: {cond!r}"
    eav = table.put_calls[-1].get("ExpressionAttributeValues", {})
    assert ":expected" not in eav, f"first publish must not carry :expected, got eav={eav!r}"


def test_publish_pointer_second_publish_has_previous_sync_id_and_expected_condition():
    """Second publish records previousSyncId, passes :expected = old syncId, and stored pointer syncId == SYNC_ID."""
    table = _publish_pointer_table(BASE, SYNC_ID, S3_KEY, old_sync_id=OLD_SYNC_ID)
    s3 = _publish_s3(SYNC_ID, S3_KEY)
    publish_pointer(table, BASE, SYNC_ID, S3_KEY, PASS_GUARD, s3=s3, bucket="my-bucket")
    assert table.put_calls
    item = table.put_calls[-1]["Item"]
    assert item.get("previousSyncId") == OLD_SYNC_ID, f"previousSyncId missing or wrong: {item.get('previousSyncId')!r}"
    eav = table.put_calls[-1].get("ExpressionAttributeValues", {})
    assert eav.get(":expected") == OLD_SYNC_ID, f":expected must equal stored syncId {OLD_SYNC_ID!r}, got {eav!r}"
    stored = table.items.get((f"DECODER#{BASE}#1", "CURRENT_BUILD"), {})
    assert stored.get("syncId") == SYNC_ID, f"stored pointer syncId must be updated to {SYNC_ID!r}, got {stored.get('syncId')!r}"


def test_publish_pointer_updated_by_default():
    table = _publish_pointer_table(BASE, SYNC_ID, S3_KEY)
    s3 = _publish_s3(SYNC_ID, S3_KEY)
    publish_pointer(table, BASE, SYNC_ID, S3_KEY, PASS_GUARD, s3=s3, bucket="my-bucket")
    assert table.put_calls, "expected put_item call"
    assert table.put_calls[-1]["Item"].get("updatedBy") == "publish"


def test_publish_pointer_guard_stop_raises_guard_refused():
    table = _publish_pointer_table(BASE, SYNC_ID, S3_KEY)
    s3 = _publish_s3(SYNC_ID, S3_KEY)
    with pytest.raises(GuardRefused):
        publish_pointer(table, BASE, SYNC_ID, S3_KEY, STOP_GUARD, s3=s3, bucket="my-bucket")
    assert not table.put_calls


# MUST 3 — racing: stored syncId changes between read and write → PointerRaced, item unchanged
def test_publish_pointer_racing_on_syncid_change_raises_pointer_raced():
    """PointerRaced is raised when stored syncId changes between get_item and put_item.

    We also seed an item at M1's wrong key (DECODER#{sync_id}#1) so that M1's
    attribute_exists(syncId) condition does NOT CCF due to a missing item — only a
    correct implementation using syncId = :expected catches the race.
    """
    table = _publish_pointer_table(BASE, SYNC_ID, S3_KEY, old_sync_id=OLD_SYNC_ID)
    s3 = _publish_s3(SYNC_ID, S3_KEY)
    # Seed item at the key M1 would write to, so M1's wrong condition attribute_exists(syncId)
    # evaluates True (item present) and does NOT raise CCF — the race must be what causes CCF.
    table.items[(f"DECODER#{SYNC_ID}#1", "CURRENT_BUILD")] = {
        "pk": f"DECODER#{SYNC_ID}#1",
        "sk": "CURRENT_BUILD",
        "syncId": "placeholder",
    }

    def _race_hook(t: FakeTable):
        # Simulate concurrent write: change stored syncId to different value before condition eval
        key = (f"DECODER#{BASE}#1", "CURRENT_BUILD")
        if key in t.items:
            updated = dict(t.items[key])
            updated["syncId"] = f"meridian-azimuth-v1@raced0000{OLD_HASH12}"
            t.items[key] = updated

    table._pre_put_hook = _race_hook
    with pytest.raises(PointerRaced):
        publish_pointer(table, BASE, SYNC_ID, S3_KEY, PASS_GUARD, s3=s3, bucket="my-bucket")
    # Item must not have been updated to the new SYNC_ID
    stored = table.items.get((f"DECODER#{BASE}#1", "CURRENT_BUILD"), {})
    assert stored.get("syncId") != SYNC_ID, "item must remain unchanged after a race"


# Keep the raise_on_next_put test as well
def test_publish_pointer_conditional_check_failed_raises_pointer_raced():
    """ConditionalCheckFailedException from FakeTable is converted to PointerRaced."""
    table = _publish_pointer_table(BASE, SYNC_ID, S3_KEY)
    s3 = _publish_s3(SYNC_ID, S3_KEY)
    table._raise_on_next = True
    with pytest.raises(PointerRaced):
        publish_pointer(table, BASE, SYNC_ID, S3_KEY, PASS_GUARD, s3=s3, bucket="my-bucket")


# ---------------------------------------------------------------------------
# MUST 4 — rollback positive: pointer moves, updatedBy="rollback", previousSyncId set
# ---------------------------------------------------------------------------

def test_rollback_positive_moves_pointer_with_updated_by_rollback():
    """Valid MANIFEST + object + existing pointer: rollback moves pointer with correct pk/sk/s3Key/condition/syncIds."""
    table = _full_rollback_table(BASE, SYNC_ID, OLD_SYNC_ID)
    s3 = FakeS3()
    s3._store[S3_KEY] = _proto_sync_id_bytes(SYNC_ID)
    rollback(table, s3, "my-bucket", BASE, SYNC_ID, PASS_GUARD)
    assert table.put_calls, "expected put_item call for the pointer"
    item = table.put_calls[-1]["Item"]
    assert item["pk"] == f"DECODER#{BASE}#1", f"wrong pk: {item.get('pk')!r}"
    assert item["sk"] == "CURRENT_BUILD", f"wrong sk: {item.get('sk')!r}"
    assert item.get("s3Key") == S3_KEY, f"s3Key must be {S3_KEY!r}, got {item.get('s3Key')!r}"
    assert item.get("updatedBy") == "rollback", f"updatedBy must be 'rollback', got {item.get('updatedBy')!r}"
    assert item.get("syncId") == SYNC_ID, f"syncId must be {SYNC_ID!r}"
    assert item.get("previousSyncId") == OLD_SYNC_ID, f"previousSyncId must be old pointer syncId {OLD_SYNC_ID!r}"
    cond = table.put_calls[-1].get("ConditionExpression", "")
    assert "syncId = :expected" in cond, f"condition must include 'syncId = :expected', got: {cond!r}"
    eav = table.put_calls[-1].get("ExpressionAttributeValues", {})
    assert eav.get(":expected") == OLD_SYNC_ID, f":expected must be {OLD_SYNC_ID!r}, got {eav!r}"


# ---------------------------------------------------------------------------
# MUST 5 — rollback refusals: each has valid S3+MANIFEST; only the named property refuses
# Rollback validation failures raise ValueError (not GuardRefused/PointerRaced).
# ---------------------------------------------------------------------------

def test_rollback_refuses_missing_manifest_zero_writes():
    """rollback raises ValueError when MANIFEST snapshot is absent; zero writes; pointer unchanged."""
    table = _full_rollback_table(BASE, SYNC_ID, OLD_SYNC_ID)
    # Break exactly one property: remove MANIFEST; pointer + valid object remain.
    del table.items[(f"DECODER#{SYNC_ID}#1", "MANIFEST")]
    s3 = FakeS3()
    s3._store[S3_KEY] = _proto_sync_id_bytes(SYNC_ID)
    with pytest.raises(ValueError):
        rollback(table, s3, "my-bucket", BASE, SYNC_ID, PASS_GUARD)
    assert not table.put_calls, "zero writes on missing MANIFEST"
    stored = table.items.get((f"DECODER#{BASE}#1", "CURRENT_BUILD"), {})
    assert stored.get("syncId") == OLD_SYNC_ID, "pointer must remain unchanged"


def test_rollback_refuses_another_base_zero_writes():
    """rollback raises ValueError when MANIFEST names a different base; zero writes; pointer unchanged."""
    table = _full_rollback_table(BASE, SYNC_ID, OLD_SYNC_ID)
    # Break exactly one property: change MANIFEST's decoderManifestName to another base.
    table.items[(f"DECODER#{SYNC_ID}#1", "MANIFEST")]["decoderManifestName"] = "cms-fleet-v3"
    s3 = FakeS3()
    s3._store[S3_KEY] = _proto_sync_id_bytes(SYNC_ID)
    with pytest.raises(ValueError):
        rollback(table, s3, "my-bucket", BASE, SYNC_ID, PASS_GUARD)
    assert not table.put_calls, "zero writes when MANIFEST names another base"
    stored = table.items.get((f"DECODER#{BASE}#1", "CURRENT_BUILD"), {})
    assert stored.get("syncId") == OLD_SYNC_ID, "pointer must remain unchanged"


def test_rollback_refuses_missing_object_zero_writes():
    """rollback raises ValueError when S3 object for the target syncId is absent; zero writes; pointer unchanged."""
    table = _full_rollback_table(BASE, SYNC_ID, OLD_SYNC_ID)
    # Break exactly one property: S3 object absent (FakeS3 empty).
    s3 = FakeS3()
    with pytest.raises(ValueError):
        rollback(table, s3, "my-bucket", BASE, SYNC_ID, PASS_GUARD)
    assert not table.put_calls, "zero writes on missing S3 object"
    stored = table.items.get((f"DECODER#{BASE}#1", "CURRENT_BUILD"), {})
    assert stored.get("syncId") == OLD_SYNC_ID, "pointer must remain unchanged"


def test_rollback_refuses_mismatched_object_sync_id_zero_writes():
    """rollback raises ValueError when S3 object parses to a different sync_id; zero writes; pointer unchanged."""
    table = _full_rollback_table(BASE, SYNC_ID, OLD_SYNC_ID)
    s3 = FakeS3()
    # Break exactly one property: object present but encodes a wrong sync_id.
    s3._store[S3_KEY] = _proto_sync_id_bytes("meridian-azimuth-v1@wrongwrongwrong1")
    with pytest.raises(ValueError):
        rollback(table, s3, "my-bucket", BASE, SYNC_ID, PASS_GUARD)
    assert not table.put_calls, "zero writes when object sync_id mismatches"
    stored = table.items.get((f"DECODER#{BASE}#1", "CURRENT_BUILD"), {})
    assert stored.get("syncId") == OLD_SYNC_ID, "pointer must remain unchanged"


def test_rollback_guard_stop_raises_guard_refused():
    """GuardRefused is raised when guard.verdict == 'STOP', before any write."""
    table = _manifest_table(BASE, SYNC_ID)
    s3 = FakeS3()
    s3._store[S3_KEY] = _proto_sync_id_bytes(SYNC_ID)
    with pytest.raises(GuardRefused):
        rollback(table, s3, "my-bucket", BASE, SYNC_ID, STOP_GUARD)
    assert not table.put_calls


def test_rollback_race_pointer_raced():
    """PointerRaced when stored syncId changes between read and write (_pre_put_hook); item unchanged."""
    table = _full_rollback_table(BASE, SYNC_ID, OLD_SYNC_ID)
    s3 = FakeS3()
    s3._store[S3_KEY] = _proto_sync_id_bytes(SYNC_ID)

    def _race_hook(t: FakeTable):
        key = (f"DECODER#{BASE}#1", "CURRENT_BUILD")
        if key in t.items:
            updated = dict(t.items[key])
            updated["syncId"] = "meridian-azimuth-v1@raced0000000000"
            t.items[key] = updated

    table._pre_put_hook = _race_hook
    with pytest.raises(PointerRaced):
        rollback(table, s3, "my-bucket", BASE, SYNC_ID, PASS_GUARD)
    stored = table.items.get((f"DECODER#{BASE}#1", "CURRENT_BUILD"), {})
    assert stored.get("syncId") != SYNC_ID, "item must remain unchanged after a rollback race"


# ---------------------------------------------------------------------------
# MUST 7 — unpublish: conditional delete with :expected = stored syncId; racing → PointerRaced
# ---------------------------------------------------------------------------

def test_unpublish_condition_uses_expected_equal_to_stored_sync_id():
    """unpublish delete_item carries :expected = the stored pointer's syncId in ExpressionAttributeValues."""
    table = _pointer_table(BASE, OLD_SYNC_ID)
    unpublish(table, BASE, PASS_GUARD)
    assert table.delete_calls, "expected delete_item call"
    eav = table.delete_calls[-1].get("ExpressionAttributeValues", {})
    assert eav.get(":expected") == OLD_SYNC_ID, (
        f":expected must equal stored syncId {OLD_SYNC_ID!r}, got {eav!r}"
    )


def test_unpublish_deletes_conditional_on_current_sync_id():
    """unpublish issues a delete_item conditional on the current syncId."""
    table = _pointer_table(BASE, OLD_SYNC_ID)
    unpublish(table, BASE, PASS_GUARD)
    assert table.delete_calls
    cond = table.delete_calls[-1].get("ConditionExpression", "")
    assert "syncId" in cond, f"condition must reference syncId, got: {cond!r}"


def test_unpublish_racing_raises_pointer_raced():
    """PointerRaced is raised when stored syncId changes between get_item and delete_item."""
    table = _pointer_table(BASE, OLD_SYNC_ID)

    def _race_hook(t: FakeTable):
        key = (f"DECODER#{BASE}#1", "CURRENT_BUILD")
        if key in t.items:
            updated = dict(t.items[key])
            updated["syncId"] = "meridian-azimuth-v1@raced0000000000"
            t.items[key] = updated

    table._pre_delete_hook = _race_hook
    with pytest.raises(PointerRaced):
        unpublish(table, BASE, PASS_GUARD)


def test_unpublish_guard_stop_raises_guard_refused():
    """GuardRefused is raised before any write when guard.verdict == 'STOP'."""
    table = FakeTable()
    with pytest.raises(GuardRefused):
        unpublish(table, BASE, STOP_GUARD)
    assert not table.delete_calls and not table.put_calls


def test_unpublish_refuses_baseline_base():
    """unpublish raises ValueError when base == DECODER_NAME (Suggestion 3 / n5).

    Removing the baseline pointer would break all legacy cars.
    """
    table = FakeTable()
    # Plant a pointer so the absence check can't mask the refusal
    table.items[("DECODER#cms-fleet-v3#1", "CURRENT_BUILD")] = {
        "pk": "DECODER#cms-fleet-v3#1",
        "sk": "CURRENT_BUILD",
        "syncId": SYNC_ID,
    }
    with pytest.raises(ValueError, match="baseline"):
        unpublish(table, "cms-fleet-v3", PASS_GUARD)
    assert not table.delete_calls


# ---------------------------------------------------------------------------
# W5 — 409→412 retry goes through the same 412 branch; both puts carry IfNoneMatch="*"
# ---------------------------------------------------------------------------

def test_upload_409_then_412_equal_bytes_returns_exists_equal():
    """409 on first put, 412 on retry with equal bytes → 'exists-equal' (W5)."""
    import io as _io
    from botocore.exceptions import ClientError

    class _S3_409_then_412_equal:
        def __init__(self):
            self.n = 0
            self.put_calls = []

        def put_object(self, **kw):
            self.put_calls.append(dict(kw))
            self.n += 1
            code = "ConditionalRequestConflict" if self.n == 1 else "PreconditionFailed"
            raise ClientError({"Error": {"Code": code, "Message": ""}}, "PutObject")

        def get_object(self, **kw):
            return {"Body": _io.BytesIO(b"same")}

    s3 = _S3_409_then_412_equal()
    result = upload_content_addressed(s3, "b", "k", b"same")
    assert result == "exists-equal", f"expected 'exists-equal', got {result!r}"


def test_upload_both_puts_carry_if_none_match_star():
    """Both the initial put and the 409 retry carry IfNoneMatch='*' (catches mut6)."""
    import io as _io
    from botocore.exceptions import ClientError

    class _S3_409_then_ok:
        def __init__(self):
            self.calls = []
            self.n = 0

        def put_object(self, **kw):
            self.calls.append(dict(kw))
            self.n += 1
            if self.n == 1:
                raise ClientError(
                    {"Error": {"Code": "ConditionalRequestConflict", "Message": ""}},
                    "PutObject",
                )
            # Second call succeeds

    s3 = _S3_409_then_ok()
    upload_content_addressed(s3, "b", "k", b"data")
    assert len(s3.calls) == 2, f"expected 2 put calls, got {len(s3.calls)}"
    for i, call in enumerate(s3.calls):
        assert call.get("IfNoneMatch") == "*", (
            f"put call {i} missing IfNoneMatch='*': {call!r} — mut6 not caught"
        )


# ---------------------------------------------------------------------------
# C2 — write_version_snapshot uses sync_id base; rollback also checks sync_id prefix
# ---------------------------------------------------------------------------

def test_snapshot_manifest_name_derived_from_manifest_name_not_decoder_name():
    """write_version_snapshot sets decoderManifestName from the sync_id base, not DECODER_NAME (C2).
    Mutant: hardcoded DECODER_NAME.
    """
    from generate_decoder_manifest import write_version_snapshot, DECODER_NAME, build_manifest

    class _SimpleDM:
        sync_id = SYNC_ID
        can_signals = []
        obd_pid_signals = []
        custom_decoding_signals = []

    t = FakeTable()
    write_version_snapshot(t, _SimpleDM(), [], write_pointer=False)
    manifest_item = t.items.get((f"DECODER#{SYNC_ID}#1", "MANIFEST"))
    assert manifest_item is not None, "MANIFEST item not found"
    dm_name = manifest_item.get("decoderManifestName")
    assert dm_name == BASE, (
        f"decoderManifestName should be {BASE!r} (sync_id base), got {dm_name!r}"
    )
    assert dm_name != DECODER_NAME, (
        f"decoderManifestName must NOT be DECODER_NAME ({DECODER_NAME!r}) for a meridian manifest"
    )


def test_rollback_refuses_when_sync_id_prefix_differs_from_base():
    """rollback raises ValueError when sync_id's own base prefix doesn't match the base argument (C2 fix).
    Mutant: stored-field check only (MANIFEST.decoderManifestName == base, but sync_id prefix != base).
    """
    # Set up: MANIFEST says decoderManifestName = "cms-fleet-v3" (matches base arg),
    # but sync_id = "meridian-azimuth-v1@..." whose prefix ("meridian-azimuth-v1") != base.
    sync_id_cross = SYNC_ID  # "meridian-azimuth-v1@..."
    base_arg = "cms-fleet-v3"
    table = FakeTable()
    table.items[(f"DECODER#{sync_id_cross}#1", "MANIFEST")] = {
        "pk": f"DECODER#{sync_id_cross}#1",
        "sk": "MANIFEST",
        "decoderManifestName": base_arg,  # deliberately matches base_arg
        "syncId": sync_id_cross,
        "s3Key": S3_KEY,
    }
    # Also add CURRENT_BUILD so rollback has an old pointer to compare
    table.items[(f"DECODER#{base_arg}#1", "CURRENT_BUILD")] = {
        "pk": f"DECODER#{base_arg}#1", "sk": "CURRENT_BUILD",
        "syncId": f"{base_arg}@b248b3ced138",
    }
    s3 = FakeS3()
    s3._store[S3_KEY] = _proto_sync_id_bytes(sync_id_cross)
    with pytest.raises(ValueError, match="base"):
        rollback(table, s3, "my-bucket", base_arg, sync_id_cross, PASS_GUARD)
    assert not table.put_calls, "zero writes on sync_id prefix mismatch"


# ---------------------------------------------------------------------------
# W6 — s3Key present on MANIFEST only when s3_key is passed to write_version_snapshot
# ---------------------------------------------------------------------------

def test_snapshot_no_s3key_when_not_passed():
    """write_version_snapshot writes no s3Key when s3_key parameter is not passed (W6).
    Mutant: s3Key always written.
    """
    from generate_decoder_manifest import write_version_snapshot

    class _DM:
        sync_id = SYNC_ID
        can_signals = []
        obd_pid_signals = []
        custom_decoding_signals = []

    t = FakeTable()
    write_version_snapshot(t, _DM(), [], write_pointer=False)
    manifest_item = t.items.get((f"DECODER#{SYNC_ID}#1", "MANIFEST"))
    assert manifest_item is not None
    assert "s3Key" not in manifest_item, (
        f"s3Key must NOT be in MANIFEST when no s3_key was passed, got: {manifest_item.get('s3Key')!r}"
    )


def test_snapshot_s3key_present_when_passed():
    """write_version_snapshot writes s3Key when s3_key parameter is explicitly passed (W6)."""
    from generate_decoder_manifest import write_version_snapshot

    class _DM:
        sync_id = SYNC_ID
        can_signals = []
        obd_pid_signals = []
        custom_decoding_signals = []

    t = FakeTable()
    write_version_snapshot(t, _DM(), [], write_pointer=False, s3_key=S3_KEY)
    manifest_item = t.items.get((f"DECODER#{SYNC_ID}#1", "MANIFEST"))
    assert manifest_item is not None
    assert manifest_item.get("s3Key") == S3_KEY


# ---------------------------------------------------------------------------
# W7 — publish_pointer pre-flight refusals (each ValueError, zero pointer writes)
# ---------------------------------------------------------------------------

def test_publish_pointer_refuses_missing_manifest():
    """publish_pointer raises ValueError when MANIFEST is absent (W7)."""
    table = FakeTable()  # empty: no MANIFEST
    s3 = _publish_s3(SYNC_ID, S3_KEY)
    with pytest.raises(ValueError):
        publish_pointer(table, BASE, SYNC_ID, S3_KEY, PASS_GUARD, s3=s3, bucket="my-bucket")
    assert not table.put_calls


def test_publish_pointer_refuses_sync_id_of_another_base():
    """publish_pointer raises ValueError when sync_id's base prefix != base arg (W7).

    Setup: MANIFEST's decoderManifestName = "cms-fleet-v3" (matches the base arg) so the
    stored-name check passes; only the sync_id-prefix check can fire.  With w7b applied
    (prefix check removed) no check raises and the pointer is written — test fails.
    Catch w7b.
    """
    # MANIFEST names "cms-fleet-v3" so the stored-name check passes
    table = _publish_pointer_table("cms-fleet-v3", SYNC_ID, S3_KEY)
    s3 = _publish_s3(SYNC_ID, S3_KEY)
    with pytest.raises(ValueError, match="has base"):
        publish_pointer(table, "cms-fleet-v3", SYNC_ID, S3_KEY, PASS_GUARD, s3=s3, bucket="my-bucket")
    assert not table.put_calls


def test_publish_pointer_refuses_manifest_no_s3_key():
    """publish_pointer raises ValueError when MANIFEST has no s3Key (n1).

    Every stage-1 snapshot and every default-path baseline build has no s3Key.
    The check must be 'is None', not 'is not None and mismatch'.
    """
    table = FakeTable()
    table.items[(f"DECODER#{SYNC_ID}#1", "MANIFEST")] = {
        "pk": f"DECODER#{SYNC_ID}#1",
        "sk": "MANIFEST",
        "decoderManifestName": BASE,
        "syncId": SYNC_ID,
        # deliberately no "s3Key"
    }
    s3 = _publish_s3(SYNC_ID, S3_KEY)
    with pytest.raises(ValueError, match="s3Key"):
        publish_pointer(table, BASE, SYNC_ID, S3_KEY, PASS_GUARD, s3=s3, bucket="my-bucket")
    assert not table.put_calls


def test_publish_pointer_refuses_manifest_naming_another_base():
    """publish_pointer raises ValueError when MANIFEST.decoderManifestName != base arg (W7)."""
    table = _publish_pointer_table(BASE, SYNC_ID, S3_KEY)
    # Corrupt the MANIFEST's decoderManifestName
    table.items[(f"DECODER#{SYNC_ID}#1", "MANIFEST")]["decoderManifestName"] = "cms-fleet-v3"
    s3 = _publish_s3(SYNC_ID, S3_KEY)
    with pytest.raises(ValueError):
        publish_pointer(table, BASE, SYNC_ID, S3_KEY, PASS_GUARD, s3=s3, bucket="my-bucket")
    assert not table.put_calls


def test_publish_pointer_refuses_s3_key_mismatch():
    """publish_pointer raises ValueError when s3_key != MANIFEST.s3Key (W7)."""
    table = _publish_pointer_table(BASE, SYNC_ID, S3_KEY)
    wrong_key = "fwe-manifests/meridian-azimuth-v1/000000000000.bin"
    s3 = _publish_s3(SYNC_ID, wrong_key)
    with pytest.raises(ValueError):
        publish_pointer(table, BASE, SYNC_ID, wrong_key, PASS_GUARD, s3=s3, bucket="my-bucket")
    assert not table.put_calls


def test_publish_pointer_refuses_missing_object():
    """publish_pointer raises ValueError when S3 object is missing (W7)."""
    table = _publish_pointer_table(BASE, SYNC_ID, S3_KEY)
    s3 = FakeS3()  # empty store: object missing
    with pytest.raises(ValueError):
        publish_pointer(table, BASE, SYNC_ID, S3_KEY, PASS_GUARD, s3=s3, bucket="my-bucket")
    assert not table.put_calls


def test_publish_pointer_refuses_object_parsing_to_another_sync_id():
    """publish_pointer raises ValueError when S3 object parses to a different sync_id (W7)."""
    table = _publish_pointer_table(BASE, SYNC_ID, S3_KEY)
    s3 = FakeS3()
    s3._store[S3_KEY] = _proto_sync_id_bytes(OLD_SYNC_ID)  # object has wrong sync_id
    with pytest.raises(ValueError):
        publish_pointer(table, BASE, SYNC_ID, S3_KEY, PASS_GUARD, s3=s3, bucket="my-bucket")
    assert not table.put_calls


# ---------------------------------------------------------------------------
# C1 — main() refuses --manifest <meridian> without a safe mode flag
# ---------------------------------------------------------------------------

def test_main_refuses_non_baseline_manifest_without_mode_flag_exit_2():
    """main() with --manifest <meridian> and no mode flag exits 2 before building any client (C1).
    Mutant: refusal removed.
    """
    import generate_decoder_manifest as gdm
    from unittest.mock import MagicMock, patch

    session_built = []

    def _fake_session(**kw):
        session_built.append(True)
        return MagicMock()

    with patch("boto3.Session", side_effect=_fake_session):
        rc = gdm.main(["--stage", "test", "--region", "us-west-2",
                       "--manifest", "meridian-azimuth-v1"])
    assert rc == 2, f"expected exit 2, got {rc}"
    assert not session_built, "boto3.Session must NOT be called before the refusal"


def test_main_refuses_non_baseline_manifest_with_publish_pointer(tmp_path):
    """main() with --manifest <meridian> --publish-pointer is now ALLOWED (T3.2b/MUST 4).
    C1 no longer blocks --publish-pointer; boto3.Session IS created and pointer is written.
    """
    import io
    import generate_decoder_manifest as gdm
    from unittest.mock import MagicMock, patch
    import fwe_manifest_move_guard as _fmg

    session_built = []
    _s3_store: dict = {}

    def _put(**kw):
        _s3_store[kw["Key"]] = kw.get("Body", b"")
        return {"VersionId": "v1"}

    def _get(**kw):
        return {"Body": io.BytesIO(_s3_store.get(kw.get("Key", ""), b""))}

    def _fake_session(**kw):
        session_built.append(True)
        m = MagicMock()
        # Tracking table: stores items in memory so publish_pointer() pre-flight passes.
        _items: dict = {}

        def _ddb_put(**kw2):
            item = kw2.get("Item", {})
            _items[(item.get("pk", ""), item.get("sk", ""))] = dict(item)

        def _ddb_get(Key=None, **kw2):
            it = _items.get((Key.get("pk", ""), Key.get("sk", ""))) if Key else None
            return {"Item": it} if it else {}

        fake_table = MagicMock()
        fake_table.put_item.side_effect = _ddb_put
        fake_table.get_item.side_effect = _ddb_get
        m.resource.return_value.Table.return_value = fake_table
        mock_s3 = MagicMock()
        mock_s3.put_object.side_effect = _put
        mock_s3.get_object.side_effect = _get
        mock_cfn = MagicMock()
        mock_cfn.describe_stacks.return_value = {
            "Stacks": [{"Outputs": [
                {"OutputKey": "FlinkJarBucketOutput", "OutputValue": "fake-bucket"}
            ]}]
        }
        m.client.side_effect = lambda svc, **kw2: mock_cfn if svc == "cloudformation" else mock_s3
        return m

    old = getattr(_fmg, "run_guard_for_move", None)
    _fmg.run_guard_for_move = lambda *a, **kw: type("R", (), {"verdict": "PASS", "report_md": ""})()
    # Monkeypatch DDB loaders so they don't need real DDB tables.
    _orig_can = gdm.load_can_signals_from_ddb
    _orig_cust = gdm.load_custom_signals_from_ddb
    _orig_obd = gdm.load_obd_signals_from_ddb
    gdm.load_can_signals_from_ddb = lambda s, st, r, m=None: []
    gdm.load_custom_signals_from_ddb = lambda s, st, r, m=None: []
    gdm.load_obd_signals_from_ddb = lambda s, st, r, m=None: []
    try:
        with patch("boto3.Session", side_effect=_fake_session):
            rc = gdm.main(["--stage", "test", "--region", "us-west-2",
                           "--manifest", "meridian-azimuth-v1", "--publish-pointer",
                           "--out", str(tmp_path / "dm.bin")])
        assert session_built, "C1 must no longer block --publish-pointer; boto3.Session should be called"
        # Exit 0 means guard passed and pointer was written
        assert rc == 0, f"expected exit 0 (C1 no longer blocks, guard PASS), got {rc}"
    finally:
        gdm.load_can_signals_from_ddb = _orig_can
        gdm.load_custom_signals_from_ddb = _orig_cust
        gdm.load_obd_signals_from_ddb = _orig_obd
        if old is None:
            try:
                del _fmg.run_guard_for_move
            except AttributeError:
                pass
        else:
            _fmg.run_guard_for_move = old


def test_main_refuses_non_baseline_manifest_with_backfill_string_ids():
    """main() with --manifest <meridian> --backfill-string-ids exits 2 before any client (C1)."""
    import generate_decoder_manifest as gdm
    from unittest.mock import MagicMock, patch

    session_built = []

    def _fake_session(**kw):
        session_built.append(True)
        return MagicMock()

    with patch("boto3.Session", side_effect=_fake_session):
        rc = gdm.main(["--stage", "test", "--region", "us-west-2",
                       "--manifest", "meridian-azimuth-v1", "--backfill-string-ids"])
    assert rc == 2, f"expected exit 2, got {rc}"
    assert not session_built


def test_main_refuses_non_baseline_manifest_check_plus_backfill():
    """main() with --manifest <meridian> --check <file> --backfill-string-ids exits 2 (C1 / Suggestion 1).

    --backfill-string-ids is an unsafe write; presence of --check does not make it safe.
    Catch P1.
    """
    import generate_decoder_manifest as gdm
    from unittest.mock import MagicMock, patch
    import tempfile, os

    session_built = []

    def _fake_session(**kw):
        session_built.append(True)
        return MagicMock()

    with tempfile.NamedTemporaryFile(delete=False, suffix=".bin") as f:
        ref_path = f.name
    try:
        with patch("boto3.Session", side_effect=_fake_session):
            rc = gdm.main(["--stage", "test", "--region", "us-west-2",
                           "--manifest", "meridian-azimuth-v1",
                           "--check", ref_path,
                           "--backfill-string-ids"])
        assert rc == 2, f"expected exit 2, got {rc}"
        assert not session_built, "boto3.Session must NOT be called before the refusal"
    finally:
        os.unlink(ref_path)


def test_main_allows_non_baseline_manifest_with_snapshot_only(tmp_path, monkeypatch):
    """main() with --manifest <meridian> --snapshot-only is allowed (C1)."""
    import generate_decoder_manifest as gdm

    _make_simple = lambda n: [(f"V.S.{i}", i, "1", {"messageId": i * 10, "isBigEndian": False,
        "isSigned": False, "startBit": 0, "offset": 0.0, "factor": 1.0, "length": 8})
        for i in range(1, n + 1)]
    monkeypatch.setattr(gdm, "load_can_signals_from_ddb", lambda s, st, r, m=None: _make_simple(2))
    monkeypatch.setattr(gdm, "load_custom_signals_from_ddb", lambda s, st, r, m=None: [])
    monkeypatch.setattr(gdm, "load_obd_signals_from_ddb", lambda s, st, r, m=None: [])
    from unittest.mock import MagicMock, patch
    table = FakeTable()
    mock_session = MagicMock()
    mock_session.resource.return_value.Table.return_value = table
    mock_cfn = MagicMock()
    mock_cfn.describe_stacks.return_value = {"Stacks": [{"Outputs": [
        {"OutputKey": "FlinkJarBucketOutput", "OutputValue": "fake-bucket"}]}]}
    mock_s3 = MagicMock()
    mock_session.client.side_effect = lambda svc, **kw: mock_cfn if svc == "cloudformation" else mock_s3
    out = str(tmp_path / "out.bin")
    with patch("boto3.Session", return_value=mock_session):
        rc = gdm.main(["--stage", "test", "--region", "us-west-2",
                       "--manifest", "meridian-azimuth-v1", "--snapshot-only", "--out", out])
    assert rc == 0, f"expected exit 0, got {rc}"
    # Suggestion 2 / n2: no CURRENT_BUILD for the baseline on a non-baseline snapshot
    sks = {sk for (_pk, sk) in table.items}
    assert "CURRENT_BUILD" not in sks, (
        f"--snapshot-only on a non-baseline manifest must not write baseline CURRENT_BUILD; got sks={sks}"
    )
    # No write to fwe-config/
    for call in mock_s3.put_object.call_args_list:
        key = call[1].get("Key", "") or (call[0][0] if call[0] else "")
        assert not key.startswith("fwe-config/"), f"must not write to fwe-config/ in --snapshot-only; got {key!r}"


def test_main_allows_non_baseline_manifest_with_dry_run(tmp_path, monkeypatch):
    """main() with --manifest <meridian> --dry-run is allowed (C1)."""
    import generate_decoder_manifest as gdm
    _make_simple = lambda n: [(f"V.S.{i}", i, "1", {"messageId": i * 10, "isBigEndian": False,
        "isSigned": False, "startBit": 0, "offset": 0.0, "factor": 1.0, "length": 8})
        for i in range(1, n + 1)]
    monkeypatch.setattr(gdm, "load_can_signals_from_ddb", lambda s, st, r, m=None: _make_simple(2))
    monkeypatch.setattr(gdm, "load_custom_signals_from_ddb", lambda s, st, r, m=None: [])
    monkeypatch.setattr(gdm, "load_obd_signals_from_ddb", lambda s, st, r, m=None: [])
    from unittest.mock import MagicMock, patch
    table = FakeTable()
    mock_session = MagicMock()
    mock_session.resource.return_value.Table.return_value = table
    mock_cfn = MagicMock()
    mock_cfn.describe_stacks.return_value = {"Stacks": [{"Outputs": [
        {"OutputKey": "FlinkJarBucketOutput", "OutputValue": "fake-bucket"}]}]}
    mock_s3 = MagicMock()
    mock_session.client.side_effect = lambda svc, **kw: mock_cfn if svc == "cloudformation" else mock_s3
    out = str(tmp_path / "out.bin")
    with patch("boto3.Session", return_value=mock_session):
        rc = gdm.main(["--stage", "test", "--region", "us-west-2",
                       "--manifest", "meridian-azimuth-v1", "--dry-run", "--out", out])
    assert rc == 0, f"expected exit 0, got {rc}"
    # Suggestion 2 / n2: no CURRENT_BUILD and no fwe-config/ write in --dry-run
    sks = {sk for (_pk, sk) in table.items}
    assert "CURRENT_BUILD" not in sks, (
        f"--dry-run on a non-baseline manifest must not write baseline CURRENT_BUILD; got sks={sks}"
    )
    for call in mock_s3.put_object.call_args_list:
        key = call[1].get("Key", "") or (call[0][0] if call[0] else "")
        assert not key.startswith("fwe-config/"), f"must not write to fwe-config/ in --dry-run; got {key!r}"
    # A dry run is read-only (review g2 cycle 3 Suggestion 1; mutant mut12 writes the snapshot and the object).
    assert not table.items, f"--dry-run must write no DynamoDB item, got {sorted(table.items)}"
    mock_s3.put_object.assert_not_called()


@pytest.mark.parametrize("bad", ["..@0123456789ab", "a\nb@0123456789ab", "a b@0123456789ab", "base%2F@0123456789ab"])
def test_content_key_refuses_unsafe_base_characters(bad):
    """Security review g2 Suggestion: only [A-Za-z0-9._-] bases, no dot-only base."""
    with pytest.raises(ValueError):
        content_key(bad)


def test_content_key_accepts_real_manifest_names():
    assert content_key("meridian-azimuth-v1@0123456789ab") == "fwe-manifests/meridian-azimuth-v1/0123456789ab.bin"
    assert content_key("cms-fleet-v3@b248b3ced138") == "fwe-manifests/cms-fleet-v3/b248b3ced138.bin"
