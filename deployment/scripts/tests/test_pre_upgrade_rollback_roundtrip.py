# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""Round trip: the rollback target pre_upgrade_manifest_snapshots.py records is one rollback() accepts.

Every other test of the pre-upgrade script fakes ``generate_decoder_manifest.main``. Here the REAL ``main
--snapshot-only`` runs in-process (protoc compiles the proto) against moto DynamoDB and S3; the
three DDB row loaders are patched to fixed CAN rows and ``_flink_bucket`` to the moto bucket. Then
``generate_decoder_manifest.rollback`` moves ``CURRENT_BUILD`` to each recorded ID (review p286 c2 W2).

Case A (v0.5.x, no pointer): rollback writes a first pointer, no ``previousSyncId``.
Case B (after step 4.9, a VSS pointer exists): rollback moves it back; ``previousSyncId`` is the VSS pointer.

The fixed rows carry a conversion-table signal ID (64) at DBC scaling, so the real ``vss_units_marker`` gives no
``vssUnits`` (not patched).
"""
from __future__ import annotations

import json
import os
import sys
import types

import boto3
import pytest
from moto import mock_aws

_SCRIPTS_DIR = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
if _SCRIPTS_DIR not in sys.path:
    sys.path.insert(0, _SCRIPTS_DIR)

import generate_decoder_manifest as gdm  # noqa: E402
import pre_upgrade_manifest_snapshots as pums  # noqa: E402

_STAGE = "staging"
_REGION = "us-west-2"
_PROFILE = "moto-roundtrip"
_BUCKET = "cms-staging-flink-jar-roundtrip"
_TABLE = f"cms-{_STAGE}-decoder-manifest"
_REFS = ["meridian-rt-a-v1", "meridian-rt-b-v1"]

# (fqn, signal_id, interface_id, can_params): the loader tuple shape (can_rows_from_items).
# Signal 64 has a conversion (conversions-6.1.json); frame 256 bits 32..43 is DBC factor 0.1 offset -40, so the
# row is at DBC scaling (not VSS units).
_CAN_ROWS = {
    "meridian-rt-a-v1": [
        ("Vehicle.Powertrain.CombustionEngine.ECT", 64, "1",
         {"messageId": 256, "startBit": 32, "length": 12, "factor": 0.1, "offset": -40.0}),
    ],
    "meridian-rt-b-v1": [
        ("Vehicle.Powertrain.CombustionEngine.ECT", 64, "1",
         {"messageId": 256, "startBit": 32, "length": 12, "factor": 0.1, "offset": -40.0}),
        ("Vehicle.Speed", 1, "1", {"messageId": 256, "startBit": 16, "length": 16, "factor": 1.0, "offset": 0.0}),
    ],
}

_PASS = types.SimpleNamespace(verdict="PASS", report_md="")


@pytest.fixture
def aws(tmp_path, monkeypatch):
    """moto DDB table + S3 bucket (_flink_bucket patched to it); a named profile boto3.Session accepts."""
    config = tmp_path / "aws-config"
    config.write_text(f"[profile {_PROFILE}]\nregion = {_REGION}\n")
    creds = tmp_path / "aws-credentials"
    creds.write_text(f"[{_PROFILE}]\naws_access_key_id = testing\naws_secret_access_key = testing\n")
    monkeypatch.setenv("AWS_CONFIG_FILE", str(config))
    monkeypatch.setenv("AWS_SHARED_CREDENTIALS_FILE", str(creds))
    monkeypatch.setenv("AWS_PROFILE", _PROFILE)

    monkeypatch.setattr(gdm, "load_can_signals_from_ddb", lambda s, st, r, m: list(_CAN_ROWS[m]))
    monkeypatch.setattr(gdm, "load_obd_signals_from_ddb", lambda s, st, r, m: [])
    monkeypatch.setattr(gdm, "load_custom_signals_from_ddb", lambda s, st, r, m: [])
    # moto's CloudFormation backend imports openapi_spec_validator, which this venv lacks, so the
    # cms-staging-flink stack lookup is patched to the bucket instead (stage/region still checked).
    def _flink_bucket(session, stage, region):
        assert (stage, region) == (_STAGE, _REGION)
        return _BUCKET
    monkeypatch.setattr(gdm, "_flink_bucket", _flink_bucket)

    with mock_aws():
        session = boto3.Session(profile_name=_PROFILE, region_name=_REGION)
        ddb = session.resource("dynamodb", region_name=_REGION)
        table = ddb.create_table(
            TableName=_TABLE,
            KeySchema=[{"AttributeName": "pk", "KeyType": "HASH"}, {"AttributeName": "sk", "KeyType": "RANGE"}],
            AttributeDefinitions=[{"AttributeName": "pk", "AttributeType": "S"},
                                  {"AttributeName": "sk", "AttributeType": "S"}],
            BillingMode="PAY_PER_REQUEST",
        )
        s3 = session.client("s3", region_name=_REGION)
        s3.create_bucket(Bucket=_BUCKET, CreateBucketConfiguration={"LocationConstraint": _REGION})
        # The partitions' rows exist (the loaders above are patched, but the pre-upgrade script probes for a row).
        for ref, rows in _CAN_ROWS.items():
            for fqn, *_rest in rows:
                table.put_item(Item={"pk": f"DECODER#{ref}#1", "sk": f"SIGNAL_DECODER#{fqn}"})
        yield types.SimpleNamespace(session=session, table=table, s3=s3)


def _models_yaml(tmp_path) -> str:
    path = tmp_path / "models.yaml"
    path.write_text("models:\n" + "".join(
        f"  model-{i}:\n    decoderManifestRef: {ref}\n" for i, ref in enumerate(_REFS)))
    return str(path)


def _record(tmp_path) -> dict:
    """Run the pre-upgrade script with the REAL generate_decoder_manifest.main; return the record."""
    out = tmp_path / "rollback-record.json"
    rc = pums.main(["--stage", _STAGE, "--region", _REGION, "--profile", _PROFILE, "--out", str(out),
                    "--models-yaml", _models_yaml(tmp_path)], gdm_main=gdm.main)
    assert rc == 0, f"pre_upgrade_manifest_snapshots exited {rc}"
    record = json.loads(out.read_text())
    assert [m["ref"] for m in record["models"]] == _REFS
    assert all(m["source"] == "snapshot" for m in record["models"])
    return record


def _manifest(table, sync_id) -> dict:
    return table.get_item(Key={"pk": f"DECODER#{sync_id}#1", "sk": "MANIFEST"}, ConsistentRead=True)["Item"]


def _pointer(table, ref) -> dict | None:
    return table.get_item(Key={"pk": f"DECODER#{ref}#1", "sk": "CURRENT_BUILD"}, ConsistentRead=True).get("Item")


def test_case_a_no_pointer_round_trip(aws, tmp_path):
    record = _record(tmp_path)
    for m in record["models"]:
        ref, sync_id = m["ref"], m["rollback_sync_id"]
        item = _manifest(aws.table, sync_id)
        assert item["s3Key"] == gdm.content_key(sync_id)
        assert "vssUnits" not in item, f"{sync_id}: snapshot of DBC-scaled rows must carry no vssUnits"
        assert _pointer(aws.table, ref) is None, "the snapshot must not write a pointer"

        gdm.rollback(aws.table, aws.s3, _BUCKET, ref, sync_id, _PASS)

        ptr = _pointer(aws.table, ref)
        assert ptr["syncId"] == sync_id
        assert ptr["s3Key"] == item["s3Key"]
        assert "previousSyncId" not in ptr


def test_case_b_vss_pointer_rolled_back(aws, tmp_path):
    record = _record(tmp_path)
    ref, sync_id = record["models"][0]["ref"], record["models"][0]["rollback_sync_id"]
    vss_sync = f"{ref}@vss0123456789"
    aws.table.put_item(Item={"pk": f"DECODER#{ref}#1", "sk": "CURRENT_BUILD", "syncId": vss_sync,
                             "s3Key": f"fwe-manifests/{ref}/vss.bin"})

    gdm.rollback(aws.table, aws.s3, _BUCKET, ref, sync_id, _PASS)

    ptr = _pointer(aws.table, ref)
    assert ptr["syncId"] == sync_id
    assert ptr["previousSyncId"] == vss_sync
    assert "vssUnits" not in _manifest(aws.table, sync_id)


def test_altered_record_id_refused_by_rollback(aws, tmp_path):
    """One hex digit changed in the recorded ID: rollback() refuses, nothing written (M2's shape, permanently)."""
    record = _record(tmp_path)
    ref, sync_id = record["models"][0]["ref"], record["models"][0]["rollback_sync_id"]
    last = sync_id[-1]
    altered = sync_id[:-1] + ("0" if last != "0" else "1")
    with pytest.raises(ValueError):
        gdm.rollback(aws.table, aws.s3, _BUCKET, ref, altered, _PASS)
    assert _pointer(aws.table, ref) is None


def test_empty_partition_recorded_without_target_and_nothing_written(aws, tmp_path):
    """v0.5.x shape (prompt 358): a Meridian ref with no pointer and no SIGNAL_DECODER# row. The real
    --snapshot-only would build a DTC-only manifest marked vssUnits; the script records no target instead and
    writes nothing for that ref, while the other refs still get their snapshots."""
    path = tmp_path / "models.yaml"
    path.write_text("models:\n" + "".join(
        f"  model-{i}:\n    decoderManifestRef: {ref}\n" for i, ref in enumerate(_REFS + ["meridian-empty-v1"])))
    out = tmp_path / "rec.json"
    before = {(i["pk"], i["sk"]) for i in aws.table.scan()["Items"]}
    rc = pums.main(["--stage", _STAGE, "--region", _REGION, "--profile", _PROFILE, "--out", str(out),
                    "--models-yaml", str(path)], gdm_main=gdm.main)
    assert rc == 0
    models = {m["ref"]: m for m in json.loads(out.read_text())["models"]}
    assert models["meridian-empty-v1"]["rollback_sync_id"] is None
    assert models["meridian-empty-v1"]["source"] == "none"
    assert all(models[r]["source"] == "snapshot" for r in _REFS)
    after = {(i["pk"], i["sk"]) for i in aws.table.scan()["Items"]}
    assert not [k for k in after - before if "meridian-empty-v1" in k[0]], "nothing written for the empty ref"
    keys = [o["Key"] for o in aws.s3.list_objects_v2(Bucket=_BUCKET).get("Contents", [])]
    assert not [k for k in keys if "meridian-empty-v1" in k]
