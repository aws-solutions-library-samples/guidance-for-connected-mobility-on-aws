# SPDX-License-Identifier: Apache-2.0
"""Cohort resolution at campaign start, bound to the approval (spec Design "Cohort membership", D26 C2.1, D27 W1).

request_start resolves the cohort into a write-once VIN-to-wave assignment and binds the request hash to the
per-wave Merkle roots; approve_start refuses, with nothing signed, if the assignment no longer has those roots.
"""
from __future__ import annotations

import io
import json

import pytest
from botocore.exceptions import ClientError

from services.ota import approvals as ap
from services.ota import cohort, merkle, ota_pb2
from services.ota import transitions as t
from services.ota.tests.fakes import signed_messages
from services.ota.tests.fakes import OPERATOR_A, OPERATOR_B, FakeCohortSource, FakeScanTable, campaign_row

W1 = ["MER00000000000101", "MER00000000000102"]
W2 = ["MER00000000000201", "MER00000000000202", "MER00000000000203"]


def _requested(deps):
    deps.campaigns.seed(campaign_row("CREATED"))
    return t.request_start(deps, OPERATOR_A, "camp-1")


def _signed_wave_auth(deps) -> ota_pb2.WaveAuthorization:
    signed = deps.campaigns.item(campaignId="camp-1")["authorizations"]["1"]["authorizationBytes"]
    return ota_pb2.WaveAuthorization.FromString(signed)


def test_unseeded_campaign_starts_and_wave_1_is_signed_over_the_resolved_root(deps):
    assert deps.assignments.waves == {}
    req = _requested(deps)
    assert deps.assignments.vins("camp-1", 1) == W1 and deps.assignments.vins("camp-1", 2) == W2
    roots = {"1": merkle.merkle_root(W1), "2": merkle.merkle_root(W2)}
    assert req["waveRoots"] == roots
    stored = deps.campaigns.item(campaignId="camp-1")["startRequest"]
    assert stored["waveRoots"] == roots
    assert deps.assignments.remainder("camp-1") == []   # the registry fills the waves exactly
    assert stored["remainderRoot"] == cohort.EMPTY_REMAINDER_ROOT
    assert stored["contentHash"] == ap.campaign_start_hash(campaign_row("CREATED"), roots,
                                                           cohort.EMPTY_REMAINDER_ROOT, stored["waveCounts"])
    assert stored["contentHash"] != ap.campaign_start_hash(campaign_row("CREATED"), roots, None), \
        "remainderRoot must be inside the start hash"
    assert deps.cohort_source.calls == [campaign_row("CREATED")["cohort"]]
    t.approve_start(deps, OPERATOR_B, "camp-1")
    assert deps.campaigns.item(campaignId="camp-1")["status"] == t.CAMPAIGN_RUNNING
    assert _signed_wave_auth(deps).vin_merkle_root == bytes.fromhex(roots["1"])


def test_assignment_changed_between_request_and_approval_is_refused_with_nothing_signed(deps):
    _requested(deps)
    before = deps.campaigns.item(campaignId="camp-1")
    writes = len(deps.campaigns.writes)
    deps.assignments.waves[("camp-1", 1)] = W1 + ["MER00000000000999"]
    with pytest.raises(cohort.CohortRefused) as e:
        t.approve_start(deps, OPERATOR_B, "camp-1")
    assert e.value.code == "ASSIGNMENT_CHANGED"
    assert signed_messages(deps) == []
    assert deps.campaigns.item(campaignId="camp-1") == before
    assert len(deps.campaigns.writes) == writes
    assert deps.control.records == []


def test_later_wave_changed_is_refused_too(deps):
    _requested(deps)
    deps.assignments.waves[("camp-1", 2)] = W2[:2]
    with pytest.raises(cohort.CohortRefused) as e:
        t.approve_start(deps, OPERATOR_B, "camp-1")
    assert e.value.code == "ASSIGNMENT_CHANGED"
    assert signed_messages(deps) == []
    assert deps.campaigns.item(campaignId="camp-1")["status"] == t.CAMPAIGN_START_REQUESTED


def test_assignment_and_stored_roots_both_rewritten_is_refused_by_the_request_hash(deps):
    """waveRoots is inside the hashed content, so rewriting the stored roots to match a swapped assignment
    breaks the approval binding (C2.1)."""
    _requested(deps)
    swapped = ["MER00000000000901", "MER00000000000902"]
    deps.assignments.waves[("camp-1", 1)] = swapped
    row = deps.campaigns.item(campaignId="camp-1")
    row["startRequest"]["waveRoots"] = dict(row["startRequest"]["waveRoots"], **{"1": merkle.merkle_root(swapped)})
    deps.campaigns.seed(row)
    with pytest.raises(ap.ApprovalRefused) as e:
        t.approve_start(deps, OPERATOR_B, "camp-1")
    assert e.value.code == "CONTENT_CHANGED"
    assert signed_messages(deps) == []
    assert deps.campaigns.item(campaignId="camp-1")["status"] == t.CAMPAIGN_START_REQUESTED


def test_start_hash_covers_wave_roots():
    row = campaign_row("CREATED")
    assert ap.campaign_start_hash(row, {"1": "aa" * 32}) != ap.campaign_start_hash(row, {"1": "bb" * 32})
    assert ap.campaign_start_hash(row, {"1": "aa" * 32}) != ap.campaign_content_hash(row)


def test_vins_beyond_the_wave_sizes_are_not_in_the_campaign(deps):
    deps.cohort_source.vins_list = W1 + W2 + ["MER00000000000301"]
    _requested(deps)
    assert deps.assignments.vins("camp-1", 1) == W1 and deps.assignments.vins("camp-1", 2) == W2
    assert ("camp-1", 3) not in deps.assignments.waves


@pytest.mark.parametrize("registry", [[], W1])
def test_empty_wave_refuses_the_request_with_nothing_written(deps, registry):
    deps.cohort_source.vins_list = registry
    deps.campaigns.seed(campaign_row("CREATED"))
    with pytest.raises(cohort.CohortRefused) as e:
        t.request_start(deps, OPERATOR_A, "camp-1")
    assert e.value.code == "EMPTY_WAVE"
    assert deps.assignments.waves == {}
    assert deps.campaigns.writes == []


def test_no_cohort_source_refuses_the_request(deps):
    deps.cohort_source = None
    deps.campaigns.seed(campaign_row("CREATED"))
    with pytest.raises(cohort.CohortRefused) as e:
        t.request_start(deps, OPERATOR_A, "camp-1")
    assert e.value.code == "NO_COHORT_SOURCE"
    assert deps.campaigns.writes == [] and deps.assignments.waves == {}


def test_request_refused_when_an_assignment_with_different_content_exists(deps):
    """W5 (review G5 cycle 2): while the row is CREATED a stale assignment (an earlier request's) is overwritten;
    once the row has left CREATED a write with different content is refused ASSIGNMENT_FROZEN, nothing written."""
    deps.assignments.append("camp-1", 1, ["MER00000000000999"])
    deps.campaigns.seed(campaign_row("CREATED"))
    req = t.request_start(deps, OPERATOR_A, "camp-1")
    assert deps.assignments.vins("camp-1", 1) == W1, "the stale assignment is overwritten while CREATED"
    assert req["waveRoots"]["1"] == merkle.merkle_root(W1)
    assert deps.campaigns.item(campaignId="camp-1")["status"] == t.CAMPAIGN_START_REQUESTED
    with pytest.raises(cohort.CohortRefused) as e:
        cohort.write_assignments(deps, "camp-1", [["MER00000000000999"], W2], ["MER00000000000998"])
    assert e.value.code == "ASSIGNMENT_FROZEN"
    assert deps.assignments.vins("camp-1", 1) == W1 and deps.assignments.vins("camp-1", 2) == W2
    assert deps.assignments.remainder("camp-1") == []


# ── registry pagination ──────────────────────────────────────────────────────


def test_registry_scan_follows_every_page():
    table = FakeScanTable([[{"vin": "MER00000000000003"}], [{"vin": "MER00000000000001"}],
                           [{"vin": "MER00000000000002"}, {"noVin": True}]])
    vins = cohort.DynamoCohortSource(table).vins({"model": "meridian-m1"})
    assert sorted(vins) == ["MER00000000000001", "MER00000000000002", "MER00000000000003"]
    assert len(table.calls) == 3
    assert "ExclusiveStartKey" not in table.calls[0]
    assert [c["ExclusiveStartKey"] for c in table.calls[1:]] == [{"page": 1}, {"page": 2}]
    first = table.calls[0]
    assert first["ExpressionAttributeValues"] == {":m": "meridian-m1"}
    assert set(first["ExpressionAttributeNames"].values()) >= {"modelManifestName"}


def test_registry_explicit_vins_restrict_the_match():
    table = FakeScanTable([[{"vin": "MER00000000000001"}], [{"vin": "MER00000000000002"}]])
    vins = cohort.DynamoCohortSource(table).vins({"model": "meridian-m1", "vins": ["MER00000000000002"]})
    assert vins == ["MER00000000000002"]


def test_resolution_over_a_paged_registry_assigns_every_page(deps):
    pages = [[{"vin": v}] for v in reversed(W1 + W2)]
    deps.cohort_source = cohort.DynamoCohortSource(FakeScanTable(pages))
    _requested(deps)
    assert deps.assignments.vins("camp-1", 1) == W1 and deps.assignments.vins("camp-1", 2) == W2


# ── S3 write-once ────────────────────────────────────────────────────────────


class _FakeS3:
    def __init__(self):
        self.objects: dict[str, bytes] = {}
        self.puts: list[dict] = []

    def put_object(self, *, Bucket, Key, Body, ContentType, IfNoneMatch=None):  # noqa: N803
        self.puts.append({"Key": Key, "IfNoneMatch": IfNoneMatch})
        if IfNoneMatch == "*" and Key in self.objects:
            raise ClientError({"Error": {"Code": "PreconditionFailed"},
                               "ResponseMetadata": {"HTTPStatusCode": 412}}, "PutObject")
        self.objects[Key] = bytes(Body)

    def get_object(self, *, Bucket, Key):  # noqa: N803
        if Key not in self.objects:
            raise ClientError({"Error": {"Code": "NoSuchKey"}}, "GetObject")
        return {"Body": io.BytesIO(self.objects[Key])}


def test_s3_assignment_write_once_accepts_equal_and_refuses_different_content():
    s3 = _FakeS3()
    store = cohort.S3Assignments(s3, "bucket")
    store.put_once("camp-1", 1, W1)
    assert s3.puts[0] == {"Key": "ota/assignments/camp-1/wave-1.json", "IfNoneMatch": "*"}
    store.put_once("camp-1", 1, W1)                       # 412, identical content: success
    with pytest.raises(cohort.CohortRefused) as e:
        store.put_once("camp-1", 1, W1[:1])
    assert e.value.code == "ASSIGNMENT_CONFLICT"
    assert json.loads(s3.objects["ota/assignments/camp-1/wave-1.json"]) == W1
    assert store.vins("camp-1", 2) == []


def test_fake_cohort_source_default_matches_seeded_assignments():
    """Existing tests seed W1/W2 directly; the fixture's registry must resolve to the same split."""
    assert cohort.split_waves(FakeCohortSource().vins({}), campaign_row("CREATED")["waves"]) == [W1, W2]
