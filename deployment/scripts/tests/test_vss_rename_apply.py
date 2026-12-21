# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""Tests for vss_rename.py --apply mode.

Spec: .kiro/specs/2026-12-07-vss-6-1-signal-alignment spec D7 step 3,
D8 "Precondition", task T3.1 (Group 3B --apply bullet).

All tests use fake DDB/STS clients or botocore.stub.Stubber; no real AWS calls.
No MagicMock.

Mutation proof (run from /tmp/vss-apply-mutants/):
1. Delete the backup AVAILABLE poll → test_apply_backup_timeout_exits_2 fails
2. Replace conditional UpdateItem with whole-row PutItem → test_apply_uses_conditional_update_preserving_other_fields fails
3. Skip Delete in TransactWriteItems (Put-only) → test_apply_transact_write_is_delete_plus_put fails
4. Drop sha256 from transcript → test_transcript_sha256_present_and_matches_content fails
5. Install readonly_guard on --apply path → test_apply_is_not_under_readonly_guard fails
"""
from __future__ import annotations

import hashlib
import json
import os
import sys
import types

import boto3
import pytest
from botocore.exceptions import ClientError

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

import readonly_guard  # noqa: E402
import vss_rename  # noqa: E402

# ---------------------------------------------------------------------------
# Autouse: tear down process guard after every test
# ---------------------------------------------------------------------------


@pytest.fixture(autouse=True)
def _reset_process_guard():
    yield
    readonly_guard._uninstall_process_guard_for_tests()
    boto3.DEFAULT_SESSION = None


# ---------------------------------------------------------------------------
# DynamoDB wire-format helpers
# ---------------------------------------------------------------------------

def _s(val: str) -> dict:
    return {"S": val}


def _n(val: str) -> dict:
    return {"N": str(val)}


_STAGE = "staging"
_REGION = "us-west-2"
_PARTITION = "cms-fleet-v3"
_OLD_FQN = "Vehicle.Speed"
_NEW_FQN = "Vehicle.CMS.Speed"
_SIGNAL_ID = 42
_SIGNAL_GROUP = "speed_group"
_SIGNAL_NAME = "Speed"
_BACKUP_ARN = "arn:aws:dynamodb:us-west-2:123456789012:table/cms-staging-decoder-manifest/backup/01000000"
_PRINCIPAL = "arn:aws:iam::123456789012:user/test-user"

# Simple by_id with one rename entry
_SIMPLE_BY_ID = {
    str(_SIGNAL_ID): {"old": _OLD_FQN, "new": _NEW_FQN},
}

# by_id with one unchanged entry (old == new) — should produce no UpdateItem
_UNCHANGED_BY_ID = {
    str(_SIGNAL_ID): {"old": _OLD_FQN, "new": _OLD_FQN},
}

# by_id with one retired entry
_RETIRED_BY_ID = {
    "3": {"old": "Vehicle.ADAS.CC.Active", "new": "Vehicle.ADAS.CC.IsActive", "retired_to": "107"},
}


def _decoder_item_wire(partition: str, fqn: str, signal_id: int) -> dict:
    """Return a SIGNAL_DECODER# item in DynamoDB wire format."""
    return {
        "pk": _s(f"DECODER#{partition}#1"),
        "sk": _s(f"SIGNAL_DECODER#{fqn}"),
        "fullyQualifiedName": _s(fqn),
        "signalId": _n(signal_id),
    }


def _catalog_item_wire(
    signal_group: str, signal_name: str, signal_id: int, vss_path: str
) -> dict:
    """Return a catalog row in DynamoDB wire format."""
    return {
        "signal_group": _s(signal_group),
        "signal_name": _s(signal_name),
        "signal_id": _n(signal_id),
        "vss_path": _s(vss_path),
        "data_type": _s("FLOAT"),
        "some_operator_field": _s("do-not-overwrite"),
    }


def _simple_scan_data(stage: str = _STAGE) -> dict[str, list[dict]]:
    """One renamed signal in catalog + one decoder item in cms-fleet-v3."""
    s = stage
    return {
        f"cms-{s}-signal-catalog": [
            _catalog_item_wire(_SIGNAL_GROUP, _SIGNAL_NAME, _SIGNAL_ID, _OLD_FQN)
        ],
        f"cms-{s}-decoder-manifest": [
            _decoder_item_wire(_PARTITION, _OLD_FQN, _SIGNAL_ID)
        ],
        f"cms-{s}-model-manifest": [],
        f"cms-{s}-storage-vehicles": [],
    }


# ---------------------------------------------------------------------------
# Fake scope / report
# ---------------------------------------------------------------------------


class _FakeScope:
    def __init__(self, bases: set | None = None):
        self.bases_in_scope: set = bases if bases is not None else {_PARTITION}
        self.bases_out_of_scope: set = set()
        self.named_missing: dict = {}
        self.snapshots: set = set()


def _make_report(ok: bool, findings=None, scope=None):
    r = types.SimpleNamespace()
    r.ok = ok
    r.findings = findings or []
    r.state = "pre-rename" if ok else "mixed"
    r.counts = {"old": 1, "new": 0}
    r.scope = scope if scope is not None else _FakeScope()
    return r


def _pass_report():
    return _make_report(ok=True)


def _fail_report():
    return _make_report(
        ok=False,
        findings=[
            types.SimpleNamespace(
                __str__=lambda self: "catalog: signal_id=42 mixed"
            )
        ],
    )


def _precondition_mod(report):
    return types.SimpleNamespace(
        run_all=lambda *a, **kw: report,
        partition_name=lambda pk: pk.split("#", 2)[1],
    )


# ---------------------------------------------------------------------------
# Fake clients
# ---------------------------------------------------------------------------


class _FakeDDBClient:
    """Fake DynamoDB client for --apply tests."""

    def __init__(
        self,
        items_by_table: dict[str, list[dict]],
        *,
        backup_initial_status: str = "AVAILABLE",
        backup_describe_sequence: list[str] | None = None,
        create_backup_error: ClientError | None = None,
        conditional_fail_names: set[str] | None = None,  # signal_name values → ConditionalCheck failure
    ):
        self._items = items_by_table
        self._backup_initial = backup_initial_status
        self._describe_seq = list(backup_describe_sequence or ["AVAILABLE"])
        self._describe_idx = 0
        self._create_backup_error = create_backup_error
        self._cond_fail = conditional_fail_names or set()

        self.update_item_calls: list[dict] = []
        self.transact_write_calls: list[dict] = []
        self.put_item_calls: list[dict] = []

    def scan(self, TableName: str, **kwargs) -> dict:
        items = self._items.get(TableName, [])
        return {"Items": items, "Count": len(items)}

    def describe_table(self, TableName: str) -> dict:
        return {
            "Table": {
                "TableArn": f"arn:aws:dynamodb:us-west-2:123456789012:table/{TableName}",
                "TableName": TableName,
            }
        }

    def get_resource_policy(self, ResourceArn: str) -> dict:
        raise ClientError(
            {"Error": {"Code": "PolicyNotFoundException", "Message": "no policy"}},
            "GetResourcePolicy",
        )

    def create_backup(self, TableName: str, BackupName: str) -> dict:
        if self._create_backup_error is not None:
            raise self._create_backup_error
        return {
            "BackupDetails": {
                "BackupArn": _BACKUP_ARN,
                "BackupStatus": self._backup_initial,
            }
        }

    def describe_backup(self, BackupArn: str) -> dict:
        idx = min(self._describe_idx, len(self._describe_seq) - 1)
        status = self._describe_seq[idx]
        self._describe_idx += 1
        return {
            "BackupDescription": {
                "BackupDetails": {"BackupStatus": status}
            }
        }

    def update_item(self, **kwargs) -> dict:
        self.update_item_calls.append(kwargs)
        # Check if this signal_name should fail the condition
        key = kwargs.get("Key", {})
        name = (key.get("signal_name") or {}).get("S", "")
        if name in self._cond_fail:
            raise ClientError(
                {
                    "Error": {
                        "Code": "ConditionalCheckFailedException",
                        "Message": "condition not met",
                    }
                },
                "UpdateItem",
            )
        return {}

    def put_item(self, **kwargs) -> dict:
        self.put_item_calls.append(kwargs)
        return {}

    def transact_write_items(self, **kwargs) -> dict:
        self.transact_write_calls.append(kwargs)
        return {}


class _FakeSTSClient:
    def get_caller_identity(self) -> dict:
        return {
            "Arn": _PRINCIPAL,
            "UserId": "AIDAXYZ123",
            "Account": "123456789012",
        }


class _FakeSession:
    def __init__(self, ddb: _FakeDDBClient, sts: _FakeSTSClient | None = None):
        self._ddb = ddb
        self._sts = sts or _FakeSTSClient()

    def client(self, service_name: str, **kwargs):
        if service_name == "dynamodb":
            return self._ddb
        if service_name == "sts":
            return self._sts
        raise ValueError(f"unexpected service: {service_name!r}")


# ---------------------------------------------------------------------------
# Convenience: build a patched vss_rename run
# ---------------------------------------------------------------------------


def _run_apply(
    monkeypatch,
    argv: list[str],
    *,
    report=None,
    by_id: dict | None = None,
    scan_data: dict | None = None,
    ddb: _FakeDDBClient | None = None,
    sts: _FakeSTSClient | None = None,
    extra_kwargs: dict | None = None,
    seed_items: list | None = None,
):
    """Patch precondition + by_id + the catalog seed, build a fake session, call main().

    seed_items defaults to [] (no seed target: the pre-D10 rename-only plan); the D10 tests pass rows.
    """
    report = report if report is not None else _pass_report()
    by_id = by_id if by_id is not None else _SIMPLE_BY_ID
    scan_data = scan_data if scan_data is not None else _simple_scan_data()
    ddb = ddb if ddb is not None else _FakeDDBClient(scan_data)

    monkeypatch.setattr(vss_rename, "_vss_precondition_mod", _precondition_mod(report))
    monkeypatch.setattr(
        vss_rename._vss_paths, "load_renames_by_id", lambda *a, **kw: by_id
    )
    monkeypatch.setattr(vss_rename, "_load_seed_items", lambda *a, **kw: list(seed_items or []))

    session = _FakeSession(ddb, sts)
    kwargs = dict(extra_kwargs or {})
    # Default to immediate backup timeout for fast tests unless overridden
    kwargs.setdefault("_backup_timeout", 0)
    kwargs.setdefault("_backup_sleep", 0)
    return vss_rename.main(argv, session=session, **kwargs), ddb


# ---------------------------------------------------------------------------
# T1: dry run exits 0, writes nothing
# ---------------------------------------------------------------------------


def test_apply_dry_run_exits_0_writes_nothing(monkeypatch):
    """Dry run (no --yes): exits 0 and makes no write calls."""
    rc, ddb = _run_apply(
        monkeypatch,
        ["--apply", "--stage", _STAGE, "--region", _REGION],
    )
    assert rc == 0
    assert ddb.update_item_calls == [], "UpdateItem must not be called in dry run"
    assert ddb.transact_write_calls == [], "TransactWriteItems must not be called in dry run"
    assert ddb.put_item_calls == [], "PutItem must not be called in dry run"


# ---------------------------------------------------------------------------
# T2: --yes with precondition FAIL exits 2
# ---------------------------------------------------------------------------


def test_apply_yes_precondition_fail_exits_2(monkeypatch):
    """Precondition FAIL must refuse --yes and exit 2 (not 1)."""
    rc, ddb = _run_apply(
        monkeypatch,
        ["--apply", "--yes", "--stage", _STAGE, "--region", _REGION],
        report=_fail_report(),
    )
    assert rc == 2
    assert ddb.update_item_calls == []
    assert ddb.transact_write_calls == []


# ---------------------------------------------------------------------------
# T3: missing --stage exits 2
# ---------------------------------------------------------------------------


def test_apply_missing_stage_exits_2(monkeypatch):
    """--apply without --stage must exit 2 without creating any client."""
    called = []

    class _Tracker:
        def client(self, name, **kw):
            called.append(name)
            raise AssertionError("client must not be created")

    rc = vss_rename.main(["--apply", "--region", _REGION], session=_Tracker())
    assert rc == 2
    assert called == []


# ---------------------------------------------------------------------------
# T4: CreateBackup ClientError exits 2
# ---------------------------------------------------------------------------


def test_apply_backup_create_fails_exits_2(monkeypatch):
    """CreateBackup ClientError must abort --apply with exit 2."""
    err = ClientError(
        {"Error": {"Code": "LimitExceededException", "Message": "too many"}},
        "CreateBackup",
    )
    ddb = _FakeDDBClient(_simple_scan_data(), create_backup_error=err)
    rc, _ = _run_apply(
        monkeypatch,
        ["--apply", "--yes", "--stage", _STAGE, "--region", _REGION],
        ddb=ddb,
    )
    assert rc == 2


# ---------------------------------------------------------------------------
# T5: backup never reaches AVAILABLE → timeout → exit 2
#
# Mutation proof: deleting the AVAILABLE poll in _create_backup_and_wait
# so it returns backup_arn immediately (skipping the while-loop check)
# means the function returns a valid ARN even when status stays CREATING.
# In that case --apply proceeds past the gate → rc == 0 → THIS TEST FAILS.
# ---------------------------------------------------------------------------


def test_apply_backup_timeout_exits_2(monkeypatch):
    """Backup that stays CREATING for all polls must cause exit 2."""
    # Initial status CREATING; every describe_backup call returns CREATING too.
    ddb = _FakeDDBClient(
        _simple_scan_data(),
        backup_initial_status="CREATING",
        backup_describe_sequence=["CREATING", "CREATING", "CREATING"],
    )
    # _backup_timeout=0 collapses the deadline immediately → no polls succeed.
    rc, _ = _run_apply(
        monkeypatch,
        ["--apply", "--yes", "--stage", _STAGE, "--region", _REGION],
        ddb=ddb,
        extra_kwargs={"_backup_timeout": 0, "_backup_sleep": 0},
    )
    assert rc == 2


# ---------------------------------------------------------------------------
# T6: backup CREATING then AVAILABLE → proceeds to writes
# ---------------------------------------------------------------------------


def test_apply_backup_creating_then_available(monkeypatch, tmp_path):
    """Backup that becomes AVAILABLE on first poll must let --apply proceed."""
    ddb = _FakeDDBClient(
        _simple_scan_data(),
        backup_initial_status="CREATING",
        backup_describe_sequence=["AVAILABLE"],
    )
    transcript = str(tmp_path / "t.json")
    rc, _ = _run_apply(
        monkeypatch,
        ["--apply", "--yes", "--stage", _STAGE, "--region", _REGION, "--transcript", transcript],
        ddb=ddb,
        extra_kwargs={"_backup_timeout": 60, "_backup_sleep": 0},
    )
    assert rc == 0
    assert ddb.update_item_calls, "UpdateItem must be called after AVAILABLE backup"


# ---------------------------------------------------------------------------
# T7: a single rename: catalog UpdateItem with conditional expression
# ---------------------------------------------------------------------------


def test_apply_single_rename_catalog_conditional_update(monkeypatch, tmp_path):
    """One rename: UpdateItem is called once with the right condition + expression."""
    transcript = str(tmp_path / "t.json")
    rc, ddb = _run_apply(
        monkeypatch,
        ["--apply", "--yes", "--stage", _STAGE, "--region", _REGION, "--transcript", transcript],
    )
    assert rc == 0
    assert len(ddb.update_item_calls) == 1, "exactly one UpdateItem for one rename"
    call = ddb.update_item_calls[0]
    assert call["TableName"] == f"cms-{_STAGE}-signal-catalog"
    assert call["ConditionExpression"] == "vss_path = :old", "must use conditional expression"
    assert call["UpdateExpression"] == "SET vss_path = :new", "must only SET vss_path"
    assert call["ExpressionAttributeValues"][":old"] == {"S": _OLD_FQN}
    assert call["ExpressionAttributeValues"][":new"] == {"S": _NEW_FQN}


# ---------------------------------------------------------------------------
# T8: conditional failure on catalog UpdateItem → finding + exit 1
# ---------------------------------------------------------------------------


def test_apply_conditional_failure_catalog_exits_1(monkeypatch, tmp_path):
    """ConditionalCheckFailedException → collected as finding → exit 1 (not 2)."""
    ddb = _FakeDDBClient(
        _simple_scan_data(), conditional_fail_names={_SIGNAL_NAME}
    )
    transcript = str(tmp_path / "t.json")
    rc, _ = _run_apply(
        monkeypatch,
        ["--apply", "--yes", "--stage", _STAGE, "--region", _REGION, "--transcript", transcript],
        ddb=ddb,
    )
    assert rc == 1, "conditional failure must exit 1 (a finding), not 2 (a hard error)"


# ---------------------------------------------------------------------------
# T9: TransactWriteItems has exactly one Delete + one Put per changed FQN
#
# Mutation proof: skip the Delete in the loop (Put-only) → the TransactItems
# list has only Put entries → this assertion fails.
# ---------------------------------------------------------------------------


def test_apply_transact_write_is_delete_plus_put(monkeypatch, tmp_path):
    """Each changed decoder FQN must produce one Delete + one Put in TransactWriteItems."""
    transcript = str(tmp_path / "t.json")
    rc, ddb = _run_apply(
        monkeypatch,
        ["--apply", "--yes", "--stage", _STAGE, "--region", _REGION, "--transcript", transcript],
    )
    assert rc == 0
    assert len(ddb.transact_write_calls) == 1, "one TransactWriteItems call per partition"
    transact_items = ddb.transact_write_calls[0]["TransactItems"]
    deletes = [i for i in transact_items if "Delete" in i]
    puts = [i for i in transact_items if "Put" in i]
    assert len(deletes) == 1, "must have exactly one Delete"
    assert len(puts) == 1, "must have exactly one Put"
    # Delete targets old sk
    assert deletes[0]["Delete"]["Key"]["sk"] == {"S": f"SIGNAL_DECODER#{_OLD_FQN}"}
    # Put targets new sk
    put_item = puts[0]["Put"]["Item"]
    assert put_item["sk"] == {"S": f"SIGNAL_DECODER#{_NEW_FQN}"}
    assert put_item["fullyQualifiedName"] == {"S": _NEW_FQN}


# ---------------------------------------------------------------------------
# T10: UpdateItem is conditional — NEVER a whole-row PutItem
#
# Mutation proof: replace ddb.update_item(...) with ddb.put_item(TableName=..., Item=...)
# → update_item_calls is empty, put_item_calls is non-empty → assertion fails.
# ---------------------------------------------------------------------------


def test_apply_uses_conditional_update_preserving_other_fields(monkeypatch, tmp_path):
    """--apply must use conditional UpdateItem, not PutItem, to preserve operator edits."""
    transcript = str(tmp_path / "t.json")
    rc, ddb = _run_apply(
        monkeypatch,
        ["--apply", "--yes", "--stage", _STAGE, "--region", _REGION, "--transcript", transcript],
    )
    assert rc == 0
    assert ddb.update_item_calls, "UpdateItem must be called"
    assert ddb.put_item_calls == [], "PutItem must NEVER be called on the catalog"
    # UpdateExpression must only SET vss_path — not rewrite the whole row
    for call in ddb.update_item_calls:
        assert "SET vss_path" in call["UpdateExpression"]
        assert "some_operator_field" not in call.get("UpdateExpression", "")
        assert call.get("ConditionExpression") is not None, "ConditionExpression must be present"


# ---------------------------------------------------------------------------
# T11: transcript sha256 is present and matches catalog_before + decoder_before
#
# Mutation proof: drop 'sha256' from the transcript dict →
# transcript["sha256"] KeyError → THIS TEST FAILS.
# ---------------------------------------------------------------------------


def test_transcript_sha256_present_and_matches_content(monkeypatch, tmp_path):
    """Transcript sha256 must be present and equal sha256(catalog_before+decoder_before)."""
    transcript_path = str(tmp_path / "t.json")
    rc, _ = _run_apply(
        monkeypatch,
        ["--apply", "--yes", "--stage", _STAGE, "--region", _REGION,
         "--transcript", transcript_path],
    )
    assert rc == 0

    with open(transcript_path) as fh:
        data = json.load(fh)

    # sha256 must exist
    assert "sha256" in data, "transcript must contain sha256"

    # Recompute: sha256 of sorted-keys JSON of {catalog_before, decoder_before, decoder_after}
    # (decoder_after, the items --apply writes, joined the hashed before-image with D10's decoder merges)
    expected_payload = json.dumps(
        {
            "catalog_before": data["catalog_before"],
            "decoder_before": data["decoder_before"],
            "decoder_after": data["decoder_after"],
            # review g3d2 W: sha256_version 2 binds the stage, region and backup to the digest
            "stage": data["stage"],
            "region": data["region"],
            "backup_arn": data["backup_arn"],
        },
        sort_keys=True,
        default=str,
    ).encode()
    expected = hashlib.sha256(expected_payload).hexdigest()
    assert data["sha256"] == expected, "sha256 must match catalog_before + decoder_before"


# ---------------------------------------------------------------------------
# T12: transcript records principal from STS
# ---------------------------------------------------------------------------


def test_transcript_principal_recorded(monkeypatch, tmp_path):
    """Principal from sts:GetCallerIdentity must be written to transcript."""
    transcript_path = str(tmp_path / "t.json")
    rc, _ = _run_apply(
        monkeypatch,
        ["--apply", "--yes", "--stage", _STAGE, "--region", _REGION,
         "--transcript", transcript_path],
    )
    assert rc == 0

    with open(transcript_path) as fh:
        data = json.load(fh)

    assert "principal" in data
    assert data["principal"] == _PRINCIPAL, "principal must come from STS GetCallerIdentity"


# ---------------------------------------------------------------------------
# T13: --apply does NOT install readonly_guard
#
# Mutation proof: add readonly_guard.install_process_guard() inside _apply_mode →
# readonly_guard.process_guard_installed() returns True → assertion fails.
# ---------------------------------------------------------------------------


def test_apply_is_not_under_readonly_guard(monkeypatch, tmp_path):
    """--apply must NOT install the read-only process guard."""
    assert not readonly_guard.process_guard_installed(), "guard must be off before run"

    transcript_path = str(tmp_path / "t.json")
    rc, _ = _run_apply(
        monkeypatch,
        ["--apply", "--yes", "--stage", _STAGE, "--region", _REGION,
         "--transcript", transcript_path],
    )
    assert rc == 0
    assert not readonly_guard.process_guard_installed(), (
        "read-only guard must NOT be installed on the --apply path"
    )


# ---------------------------------------------------------------------------
# T14: entries where old == new produce no UpdateItem
# ---------------------------------------------------------------------------


def test_apply_same_path_entries_not_updated(monkeypatch, tmp_path):
    """Entries in by_id where old == new must not trigger any UpdateItem."""
    transcript_path = str(tmp_path / "t.json")
    rc, ddb = _run_apply(
        monkeypatch,
        ["--apply", "--yes", "--stage", _STAGE, "--region", _REGION,
         "--transcript", transcript_path],
        by_id=_UNCHANGED_BY_ID,
    )
    assert rc == 0
    assert ddb.update_item_calls == [], "no UpdateItem for unchanged paths"
    assert ddb.transact_write_calls == [], "no TransactWriteItems for unchanged paths"


# ---------------------------------------------------------------------------
# T15: transcript contains all required top-level keys
# ---------------------------------------------------------------------------


def test_transcript_schema(monkeypatch, tmp_path):
    """Transcript JSON must contain started_at, principal, stage, region, backup_arn,
    catalog_before, decoder_before, sha256."""
    transcript_path = str(tmp_path / "t.json")
    rc, _ = _run_apply(
        monkeypatch,
        ["--apply", "--yes", "--stage", _STAGE, "--region", _REGION,
         "--transcript", transcript_path],
    )
    assert rc == 0

    with open(transcript_path) as fh:
        data = json.load(fh)

    required_keys = {
        "started_at", "principal", "stage", "region",
        "backup_arn", "catalog_before", "decoder_before", "sha256",
    }
    missing = required_keys - data.keys()
    assert not missing, f"transcript missing keys: {missing}"

    assert data["stage"] == _STAGE
    assert data["region"] == _REGION
    assert data["backup_arn"] == _BACKUP_ARN
    assert isinstance(data["catalog_before"], list)
    assert isinstance(data["decoder_before"], list)
    # catalog_before entry
    cb = data["catalog_before"][0]
    assert cb["signal_id"] == str(_SIGNAL_ID)
    assert cb["old_path"] == _OLD_FQN


# ===========================================================================
# D10/D9 catalog attributes (spec D7 step 3, D10; Group 3D.2a D2.4)
#
# --apply brings each live catalog row to signal_catalog_seed.json for vss_rename.D10_ATTRS: one UpdateItem
# per row, SET/REMOVE of every changed attribute, each conditional on its before-value; rows the table lacks
# (default OBD block, D9) by PutItem with attribute_not_exists(signal_name). A stateful fake evaluates the
# expressions (tests/_vss_catalog_fake.py).
#
# Mutation proofs (2026-12-10, run in place and restored):
# 1. update_args() drops the condition on signal_id
#    -> test_d10_retired_row_update_and_conditions and test_d10_signal_id_changed_since_before_image_reported fail.
# 2. whole-row PutItem of the seed row instead of UpdateItem on an existing row
#    -> test_d10_operator_edited_description_survives and test_d10_retired_row_update_and_conditions fail.
# ===========================================================================

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from _vss_catalog_fake import FakeSession, StatefulCatalogDDB  # noqa: E402

_OLD_TIRE = "Vehicle.Chassis.Axle.Row1.Wheel.Left.Tire.PressureOld"
_NEW_TIRE = "Vehicle.Chassis.Axle.Row1.Wheel.Left.Tire.Pressure"


def _retired_live_wire() -> dict:
    """A live row whose ID (50) D10 retires to 196: pre-D10 shape, with an operator-edited description."""
    return {
        "signal_group": _s("tires"),
        "signal_name": _s("TirePressureFL_legacy"),
        "signal_id": _n(50),
        "vss_path": _s(_OLD_TIRE),
        "data_type": _s("FLOAT64"),
        "min_value": _n(0),
        "max_value": _n(1000),
        "json_field": _s("tiresFLPressure"),
        "alternate_json_fields": {"L": [_s("tire_fl_old")]},
        "description": _s("operator edit: keep me"),
        "status": _s("active"),
    }


def _seed_items(*rows):
    """Seed rows as JSON (strings for Number fields, like signal_catalog_seed.json) -> snapshot_item."""
    ssc = vss_rename._seed_module()
    return [ssc.snapshot_item(r) for r in rows]


_RETIRED_SEED = {
    "signal_group": "tires", "signal_name": "TirePressureFL_legacy", "signal_id": "196",
    "alias_of_signal_id": "196", "vss_path": _NEW_TIRE, "data_type": "float", "unit": "kPa",
    "min_value": "0", "max_value": "1500", "json_field": "tiresFLPressure", "alternate_json_fields": [],
    "description": "seed text", "status": "active",
}
_CANONICAL_SEED = {
    "signal_group": "tires", "signal_name": "TirePressureFL", "signal_id": "196", "vss_path": _NEW_TIRE,
    "data_type": "float", "unit": "kPa", "min_value": "0", "max_value": "1500", "json_field": "tire_fl",
    "emit_json_field": "tire_fl", "status": "active",
}
_OBD_SEED = {
    "signal_group": "obd", "signal_name": "OBD_EngineLoad", "signal_id": "2001",
    "vss_path": "Vehicle.OBD.EngineLoad", "data_type": "float", "unit": "percent", "min_value": "0",
    "max_value": "100", "source": "fwe-obd", "status": "active",
}
_D10_BY_ID = {
    "50": {"old": _OLD_TIRE, "new": _NEW_TIRE, "retired_to": "196"},
    "196": {"old": _OLD_TIRE + "Canon", "new": _NEW_TIRE},
}


def _canonical_live_wire() -> dict:
    return {
        "signal_group": _s("tires"), "signal_name": _s("TirePressureFL"), "signal_id": _n(196),
        "vss_path": _s(_OLD_TIRE + "Canon"), "data_type": _s("float"), "unit": _s("kPa"),
        "min_value": _n(0), "max_value": _n(1500), "json_field": _s("tire_fl"), "status": _s("active"),
    }


def _d10_ddb() -> StatefulCatalogDDB:
    return StatefulCatalogDDB(
        _STAGE, [_retired_live_wire(), _canonical_live_wire()],
        {f"cms-{_STAGE}-decoder-manifest": [], f"cms-{_STAGE}-model-manifest": [],
         f"cms-{_STAGE}-storage-vehicles": []},
    )


def _run_d10(monkeypatch, tmp_path, ddb, *, yes=True, seed=None):
    monkeypatch.setattr(vss_rename, "_vss_precondition_mod", _precondition_mod(_pass_report()))
    monkeypatch.setattr(vss_rename._vss_paths, "load_renames_by_id", lambda *a, **kw: _D10_BY_ID)
    items = _seed_items(*(seed if seed is not None else (_RETIRED_SEED, _CANONICAL_SEED, _OBD_SEED)))
    monkeypatch.setattr(vss_rename, "_load_seed_items", lambda *a, **kw: items)
    argv = ["--apply", "--stage", _STAGE, "--region", _REGION, "--transcript", str(tmp_path / "t.json")]
    if yes:
        argv.append("--yes")
    return vss_rename.main(argv, session=FakeSession(ddb), _backup_timeout=0, _backup_sleep=0)


def _call_for(ddb, name):
    calls = [c for c in ddb.update_item_calls if c["Key"]["signal_name"]["S"] == name]
    assert len(calls) == 1, f"exactly one UpdateItem for {name}"
    return calls[0]


def _clauses(call):
    """Condition clauses with #names and :tokens resolved, as (attr, wire-or-None)."""
    names, values = call["ExpressionAttributeNames"], call["ExpressionAttributeValues"]
    out = {}
    for clause in call["ConditionExpression"].split(" AND "):
        if clause.startswith("attribute_not_exists("):
            ref = clause[len("attribute_not_exists("):-1]
            out[names.get(ref, ref)] = None
        else:
            ref, tok = clause.split(" = ")
            out[names.get(ref, ref)] = values[tok]
    return out


def test_d10_retired_row_update_and_conditions(monkeypatch, tmp_path):
    """A retired row: one UpdateItem sets signal_id, alias_of_signal_id, unit, range, type, path and the
    trimmed alternate_json_fields, each conditional on its before-value (or attribute_not_exists)."""
    ddb = _d10_ddb()
    rc = _run_d10(monkeypatch, tmp_path, ddb)
    assert rc == 0
    call = _call_for(ddb, "TirePressureFL_legacy")
    assert _clauses(call) == {
        "vss_path": _s(_OLD_TIRE),
        "signal_id": _n(50),
        "alias_of_signal_id": None,
        "unit": None,
        "data_type": _s("FLOAT64"),
        "max_value": _n(1000),
        "alternate_json_fields": {"L": [_s("tire_fl_old")]},
    }
    row = ddb.row("tires", "TirePressureFL_legacy")
    assert row["signal_id"] == _n(196), "signal_id is a DDB Number, as snapshot_item types it"
    assert row["alias_of_signal_id"] == _s("196")
    assert row["vss_path"] == _s(_NEW_TIRE)
    assert row["unit"] == _s("kPa")
    assert row["max_value"] == _n(1500) and row["min_value"] == _n(0)
    assert row["data_type"] == _s("float")
    assert row["alternate_json_fields"] == {"L": []}
    assert not [c for c in ddb.put_item_calls if c["Item"]["signal_name"]["S"] == "TirePressureFL_legacy"]


def test_d10_operator_edited_description_survives(monkeypatch, tmp_path, capsys):
    """description isn't a D10 attribute: the live value is kept and the difference listed as a finding."""
    ddb = _d10_ddb()
    rc = _run_d10(monkeypatch, tmp_path, ddb)
    assert rc == 0
    row = ddb.row("tires", "TirePressureFL_legacy")
    assert row["description"] == _s("operator edit: keep me")
    for call in ddb.update_item_calls:
        assert "description" not in call["UpdateExpression"]
        assert "description" not in call["ExpressionAttributeNames"].values()
    out = capsys.readouterr().out
    assert "FINDING (not written): catalog: tires/TirePressureFL_legacy: description differs" in out


def test_d10_canonical_gets_emit_json_field(monkeypatch, tmp_path):
    """The canonical row takes emit_json_field (absent before -> attribute_not_exists) and its new path."""
    ddb = _d10_ddb()
    assert _run_d10(monkeypatch, tmp_path, ddb) == 0
    call = _call_for(ddb, "TirePressureFL")
    assert _clauses(call) == {"vss_path": _s(_OLD_TIRE + "Canon"), "emit_json_field": None}
    assert ddb.row("tires", "TirePressureFL")["emit_json_field"] == _s("tire_fl")


def test_d10_new_obd_row_put_with_attribute_not_exists(monkeypatch, tmp_path):
    """A default OBD block row the table lacks is put once, conditional on attribute_not_exists(signal_name),
    with Number-typed signal_id/range."""
    ddb = _d10_ddb()
    assert _run_d10(monkeypatch, tmp_path, ddb) == 0
    assert len(ddb.put_item_calls) == 1
    put = ddb.put_item_calls[0]
    assert put["ConditionExpression"] == "attribute_not_exists(signal_name)"
    assert put["Item"]["signal_name"] == _s("OBD_EngineLoad")
    assert put["Item"]["signal_id"] == _n(2001)
    assert put["Item"]["max_value"] == _n(100)
    assert ddb.row("obd", "OBD_EngineLoad") is not None


def test_d10_signal_id_changed_since_before_image_reported(monkeypatch, tmp_path, capsys):
    """A row whose signal_id changed after the before-image fails its condition: not written, reported, rc 1."""
    ddb = _d10_ddb()

    def edit(fake):
        fake.store[("tires", "TirePressureFL_legacy")]["signal_id"] = _n(51)

    ddb.before_first_write = edit
    rc = _run_d10(monkeypatch, tmp_path, ddb)
    assert rc == 1
    row = ddb.row("tires", "TirePressureFL_legacy")
    assert row["signal_id"] == _n(51) and row["vss_path"] == _s(_OLD_TIRE), "row left as the operator wrote it"
    assert "TirePressureFL_legacy signal_id='50': one of" in capsys.readouterr().out


def test_d10_unit_changed_since_before_image_reported(monkeypatch, tmp_path, capsys):
    """An attribute absent in the before-image and written since (unit) fails attribute_not_exists."""
    ddb = _d10_ddb()
    ddb.before_first_write = lambda f: f.store[("tires", "TirePressureFL_legacy")].update(unit=_s("psi"))
    assert _run_d10(monkeypatch, tmp_path, ddb) == 1
    assert ddb.row("tires", "TirePressureFL_legacy")["unit"] == _s("psi")
    assert "conditional check failed; row not written" in capsys.readouterr().out


def test_d10_transcript_records_before_values(monkeypatch, tmp_path):
    """The before-image holds every changed attribute's before-value (wire) and each created row."""
    ddb = _d10_ddb()
    assert _run_d10(monkeypatch, tmp_path, ddb) == 0
    data = json.loads((tmp_path / "t.json").read_text())
    by_name = {c["signal_name"]: c for c in data["catalog_before"]}
    attrs = by_name["TirePressureFL_legacy"]["attrs"]
    assert attrs["signal_id"] == {"before": {"N": "50"}, "after": {"N": "196"}}
    assert attrs["alias_of_signal_id"] == {"after": {"S": "196"}}
    assert attrs["max_value"]["before"] == {"N": "1000"}
    assert by_name["OBD_EngineLoad"]["op"] == "create"
    assert data["sha256"] == hashlib.sha256(json.dumps(
        {"catalog_before": data["catalog_before"], "decoder_before": data["decoder_before"],
         "decoder_after": data["decoder_after"], "stage": data["stage"], "region": data["region"],
         "backup_arn": data["backup_arn"]},
        sort_keys=True, default=str).encode()).hexdigest()


def test_d10_dry_run_lists_attribute_changes_counted(monkeypatch, tmp_path, capsys):
    """The dry run lists per-attribute counts, each row's changes and the created rows; writes nothing."""
    ddb = _d10_ddb()
    assert _run_d10(monkeypatch, tmp_path, ddb, yes=False) == 0
    out = capsys.readouterr().out
    assert ddb.update_item_calls == [] and ddb.put_item_calls == []
    assert "catalog changes (2 row(s)):" in out
    assert "    signal_id: 1 row(s)" in out
    assert "    vss_path: 2 row(s)" in out
    assert "      signal_id: 50 -> 196" in out
    assert "      alias_of_signal_id: absent -> '196'" in out
    assert "catalog rows created (1 row(s)): source=fwe-obd: 1" in out


def test_d10_seed_path_conflicting_with_renames_refused(monkeypatch, tmp_path):
    """A seed path that disagrees with the renames map for the row's live ID refuses --apply (exit 2)."""
    ddb = _d10_ddb()
    bad = dict(_RETIRED_SEED, vss_path="Vehicle.Somewhere.Else")
    rc = _run_d10(monkeypatch, tmp_path, ddb, seed=(bad, _CANONICAL_SEED))
    assert rc == 2
    assert ddb.update_item_calls == [] and ddb.put_item_calls == []


def test_d10_rerun_after_apply_writes_nothing(monkeypatch, tmp_path):
    """Idempotent: a second --apply on the applied table plans no catalog write."""
    ddb = _d10_ddb()
    assert _run_d10(monkeypatch, tmp_path, ddb) == 0
    ddb.update_item_calls.clear()
    ddb.put_item_calls.clear()
    (tmp_path / "rerun").mkdir()       # a new transcript path: --apply refuses an existing one (review g3d2 S2)
    assert _run_d10(monkeypatch, tmp_path / "rerun", ddb) == 0
    assert ddb.update_item_calls == [] and ddb.put_item_calls == []


def test_d10_real_seed_loads_and_passes_check():
    """The shipped seed loads through seed_signal_catalog's D10 check, with Number fields as Decimal."""
    from decimal import Decimal

    items = vss_rename._load_seed_items()
    assert len(items) > 500
    assert all(isinstance(i["signal_id"], Decimal) for i in items)
    assert all(isinstance(i["alias_of_signal_id"], str) for i in items if "alias_of_signal_id" in i)


# ===========================================================================
# D10 decoder merges (spec D7 step 3, D10 "What follows a retired ID or field" and decoder_from; Group 3D.2b)
#
# Per in-scope partition, every old-FQN item is deleted (conditional on being as scanned) and one item per new
# FQN is written (attribute_not_exists(sk)) with signalId = the canonical ID. A stateful fake applies the
# transactions atomically (tests/_vss_catalog_fake.py StatefulDecoderDDB).
#
# Mutation proofs (2026-12-10, run in place and restored):
# 1. merge off: plan_decoder also writes each retired candidate's own item at the new FQN
#    -> test_merge_keeps_canonical_decoder_and_deletes_retired and test_decoder_from_swaps_in_the_retired_decoder
#       fail (the plan refuses: 2 writes on one key).
# 4. (review g3d2 F3, 2026-12-10) a lone retired item renumbered again (plan_decoder: winner = ret[0] when
#    len(ret) == 1 and no item of the canonical)
#    -> test_retired_only_partition_is_merged_away, test_merge_transaction_conditions,
#       test_merge_transcript_records_every_deleted_item_in_full, test_merge_dry_run_lists_per_partition_kinds
#       and test_plan_decoder_matches_merge_capture_rows_per_meridian_model (test_retire_model_rows_parity.py) fail.
# 2. decoder_from ignored (src = None) -> test_decoder_from_swaps_in_the_retired_decoder fails.
# 3. undo skips the canonical items decoder_from deleted -> test_undo_restores_merged_partitions_exactly
#    (test_vss_rename_undo.py) fails.
# ===========================================================================

import copy  # noqa: E402

import _vss_decoder_merge_data as M  # noqa: E402
from _vss_catalog_fake import StatefulDecoderDDB  # noqa: E402


def _merge_ddb() -> StatefulDecoderDDB:
    return StatefulDecoderDDB(M.STAGE, [], M.decoder_items(), M.other_tables())


def _run_merge(monkeypatch, tmp_path, ddb, *, yes=True, **patch_kw):
    M.patch(monkeypatch, vss_rename, **patch_kw)
    argv = ["--apply", "--stage", M.STAGE, "--region", M.REGION, "--transcript", str(tmp_path / "t.json")]
    if yes:
        argv.append("--yes")
    return vss_rename.main(argv, session=FakeSession(ddb), _backup_timeout=0, _backup_sleep=0)


def _payload(it):
    return it.get("signalDecoderPayload", {}).get("S")


def test_merge_keeps_canonical_decoder_and_deletes_retired(monkeypatch, tmp_path):
    """A partition holding 196 and retired 67 (whose old path renames onto 196's): one item at 196's path,
    196's decoding attributes and ID; 67's item deleted."""
    ddb = _merge_ddb()
    canon_before = ddb.partition(M.PK3)[f"SIGNAL_DECODER#{M.P_196}"]
    assert _run_merge(monkeypatch, tmp_path, ddb) == 0
    v3 = ddb.partition(M.PK3)
    assert f"SIGNAL_DECODER#{M.P_FL_OLD}" not in v3
    assert v3[f"SIGNAL_DECODER#{M.P_196}"] == canon_before, "196's item untouched, retired 67 dropped"
    assert [i for i in v3.values() if i.get("signalId") == {"N": "67"}] == []
    # the plain rename beside it
    assert f"SIGNAL_DECODER#{M.P_SPEED_OLD}" not in v3
    assert _payload(v3[f"SIGNAL_DECODER#{M.P_SPEED_NEW}"]) == "speed"
    assert v3["SIGNAL_DECODER#Vehicle.Untouched"]["signalDecoderPayload"] == {"S": "untouched"}


def test_retired_only_partition_is_merged_away(monkeypatch, tmp_path):
    """A partition holding only retired 67 (no item of 196): 67's item is deleted and nothing is written for 196
    (review g3d2 F3: the model writers don't give such a model 196)."""
    ddb = _merge_ddb()
    assert _run_merge(monkeypatch, tmp_path, ddb) == 0
    assert ddb.partition(M.PK4) == {}


def test_retired_only_partition_renumbers_the_decoder_from_source(monkeypatch, tmp_path):
    """decoder_from 196 <- 67 and a partition holding only 67: 67's item is renumbered to 196 at 196's path,
    its own decoding attributes kept."""
    ddb = _merge_ddb()
    assert _run_merge(monkeypatch, tmp_path, ddb, decoder_from={"196": "67"}) == 0
    v4 = ddb.partition(M.PK4)
    assert sorted(v4) == [f"SIGNAL_DECODER#{M.P_196}"]
    it = v4[f"SIGNAL_DECODER#{M.P_196}"]
    assert it["signalId"] == {"N": "196"}
    assert it["fullyQualifiedName"] == {"S": M.P_196}
    assert _payload(it) == "v4-ret67" and it["messageId"] == {"N": "701"}


def test_decoder_from_swaps_in_the_retired_decoder(monkeypatch, tmp_path):
    """decoder_from 243 <- 61: the item at 243's new path carries 61's decoding attributes (frame 258) with ID
    243; 243's own item (frame 424) and 61's old item are deleted."""
    ddb = _merge_ddb()
    assert _run_merge(monkeypatch, tmp_path, ddb) == 0
    v3 = ddb.partition(M.PK3)
    assert f"SIGNAL_DECODER#{M.P_243_OLD}" not in v3
    assert f"SIGNAL_DECODER#{M.P_61_OLD}" not in v3
    it = v3[f"SIGNAL_DECODER#{M.P_ODO_NEW}"]
    assert it["signalId"] == {"N": "243"}
    assert _payload(it) == "ret61-frame258" and it["messageId"] == {"N": "258"}
    assert [i for i in v3.values() if _payload(i) == "own243-frame424"] == []


def test_without_decoder_from_the_canonical_decoder_wins(monkeypatch, tmp_path):
    """The same partition with no decoder_from entry keeps 243's own decoder (D10's general rule)."""
    ddb = _merge_ddb()
    assert _run_merge(monkeypatch, tmp_path, ddb, decoder_from={}) == 0
    it = ddb.partition(M.PK3)[f"SIGNAL_DECODER#{M.P_ODO_NEW}"]
    assert it["signalId"] == {"N": "243"} and _payload(it) == "own243-frame424"


def test_merge_transaction_conditions(monkeypatch, tmp_path):
    """Deletes are conditional on the item as scanned (every attribute); new items on attribute_not_exists(sk)."""
    ddb = _merge_ddb()
    assert _run_merge(monkeypatch, tmp_path, ddb) == 0
    ops = [op for call in ddb.transact_write_calls for op in call["TransactItems"]]
    deletes = [op["Delete"] for op in ops if "Delete" in op]
    puts = [op["Put"] for op in ops if "Put" in op]
    assert len(ddb.transact_write_calls) == 2, "one transaction per partition"
    assert len(deletes) == 5 and len(puts) == 2
    for d in deletes:
        cond = d["ConditionExpression"]
        assert cond.startswith("attribute_exists(sk) AND ")
        assert set(d["ExpressionAttributeNames"].values()) >= {"pk", "sk", "signalId", "signalDecoderPayload"}
    assert all(p["ConditionExpression"] == "attribute_not_exists(sk)" for p in puts)


def test_merge_delete_condition_fails_when_item_changed_since_scan(monkeypatch, tmp_path, capsys):
    """An item edited after the scan cancels its partition's transaction: nothing in it written, rc 1."""
    ddb = _merge_ddb()
    before = ddb.partition(M.PK3)

    def edit(fake):
        fake.decoder[(M.PK3, f"SIGNAL_DECODER#{M.P_61_OLD}")]["messageId"] = {"N": "999"}
        before[f"SIGNAL_DECODER#{M.P_61_OLD}"]["messageId"] = {"N": "999"}

    ddb.before_first_transact = edit
    assert _run_merge(monkeypatch, tmp_path, ddb) == 1
    assert ddb.partition(M.PK3) == before
    assert "TransactWriteItems cancelled" in capsys.readouterr().out


def test_merge_transcript_records_every_deleted_item_in_full(monkeypatch, tmp_path):
    """decoder_before holds each deleted item in full (wire, Binary as base64), incl. the canonical item
    decoder_from deletes; decoder_after what was written; both in the sha256."""
    ddb = _merge_ddb()
    assert _run_merge(monkeypatch, tmp_path, ddb) == 0
    data = json.loads((tmp_path / "t.json").read_text())
    roles = sorted((d["partition"], d["sk"].split("#", 1)[1], d["role"]) for d in data["decoder_before"])
    assert roles == sorted([
        (M.V3, M.P_FL_OLD, "merged_away"),
        (M.V3, M.P_243_OLD, "decoder_from_replaced"),
        (M.V3, M.P_61_OLD, "decoder_from_source"),
        (M.V3, M.P_SPEED_OLD, "renamed"),
        (M.V4, M.P_FL_OLD, "merged_away"),
    ])
    own243 = [d for d in data["decoder_before"] if d["role"] == "decoder_from_replaced"][0]
    assert own243["wire"] == M.item(M.PK3, M.P_243_OLD, 243, "own243-frame424", message_id=424)
    ret67 = [d for d in data["decoder_before"] if d["role"] == "merged_away" and d["partition"] == M.V3][0]
    assert ret67["wire"]["rawFrame"] == {"B": "AAH/"}
    assert sorted((w["partition"], w["sk"].split("#", 1)[1]) for w in data["decoder_after"]) == sorted([
        (M.V3, M.P_ODO_NEW), (M.V3, M.P_SPEED_NEW)])
    assert data["sha256"] == vss_rename._transcript_sha256(
        data["catalog_before"], data["decoder_before"], data["decoder_after"], data)


def test_merge_dry_run_lists_per_partition_kinds(monkeypatch, tmp_path, capsys):
    """The dry run prints per partition: renamed, merged-away, renumbered, decoder_from swaps; writes nothing."""
    ddb = _merge_ddb()
    assert _run_merge(monkeypatch, tmp_path, ddb, yes=False) == 0
    out = capsys.readouterr().out
    assert ddb.transact_write_calls == []
    assert "decoder changes (5 item(s) deleted, 2 written, across 2 partition(s)):" in out
    assert f"    {M.V3}: renamed 1, merged-away 1, renumbered 0, decoder_from swaps 1" in out
    assert f"    {M.V4}: renamed 0, merged-away 1, renumbered 0, decoder_from swaps 0" in out
    assert f"merged-away: {M.P_FL_OLD!r} (signalId 67, retired to 196): dropped, 196's decoder kept at {M.P_196!r}" in out
    assert (f"merged-away: {M.P_FL_OLD!r} (signalId 67, retired to 196): no item of 196 in this partition; "
            "dropped") in out
    assert "      renumbered: " not in out
    assert (f"decoder_from: {M.P_ODO_NEW!r} as 243 takes 61's decoder from {M.P_61_OLD!r}; "
            f"243's own item {M.P_243_OLD!r} deleted") in out


def test_merge_refuses_two_items_of_one_id_on_one_sk(monkeypatch, tmp_path, capsys):
    """An item of ID 196 at an old path that renames onto 196's path, beside 196's own item: two items on one
    sk -> exit 2, nothing written (dry run refuses too)."""
    items = M.decoder_items() + [M.item(M.PK3, "Vehicle.Tires.FL.PressureDup", 196, "dup196")]
    by_id = dict(M.BY_ID, **{"9196": {"old": "Vehicle.Tires.FL.PressureDup", "new": M.P_196}})
    for yes in (False, True):
        ddb = StatefulDecoderDDB(M.STAGE, [], items, M.other_tables())
        before = copy.deepcopy(ddb.decoder)
        assert _run_merge(monkeypatch, tmp_path, ddb, yes=yes, by_id=by_id) == 2
        assert ddb.transact_write_calls == [] and ddb.decoder == before
        assert not (tmp_path / "t.json").exists()
    assert f"two items of ID 196 land on {M.P_196!r}" in capsys.readouterr().err


def test_merge_drops_two_retired_items_without_their_canonical(monkeypatch, tmp_path, capsys):
    """Retired 7 and 27 land on 139's path in a partition without 139 (an EV model's 53/260 of 250): both
    dropped, nothing written for 139, no refusal (review g3d2 F3)."""
    items = M.decoder_items() + [M.item(M.PK4, M.P_7_OLD, 7, "h7"), M.item(M.PK4, M.P_27_OLD, 27, "h27")]
    ddb = StatefulDecoderDDB(M.STAGE, [], items, M.other_tables())
    assert _run_merge(monkeypatch, tmp_path, ddb) == 0
    assert ddb.partition(M.PK4) == {}
    data = json.loads((tmp_path / "t.json").read_text())
    assert sorted((d["sk"].split("#", 1)[1], d["role"]) for d in data["decoder_before"] if d["partition"] == M.V4) \
        == sorted([(M.P_FL_OLD, "merged_away"), (M.P_7_OLD, "merged_away"), (M.P_27_OLD, "merged_away")])
    assert [w for w in data["decoder_after"] if w["partition"] == M.V4] == []
    assert "no item of 139" not in capsys.readouterr().err


def test_merge_refuses_one_id_on_two_fqns(monkeypatch, tmp_path, capsys):
    """An untouched item already carrying 243 at a third path: writing 243 at its new path would leave 243 on
    two FQNs -> exit 2."""
    items = M.decoder_items() + [M.item(M.PK3, "Vehicle.Elsewhere.Odometer", 243, "stray243")]
    ddb = StatefulDecoderDDB(M.STAGE, [], items, M.other_tables())
    assert _run_merge(monkeypatch, tmp_path, ddb) == 2
    assert ddb.transact_write_calls == []
    assert "ID 243 would be on 2 FQNs" in capsys.readouterr().err


def test_merge_rerun_after_apply_writes_nothing(monkeypatch, tmp_path):
    """Idempotent: a second --apply plans no decoder write."""
    ddb = _merge_ddb()
    assert _run_merge(monkeypatch, tmp_path, ddb) == 0
    after = copy.deepcopy(ddb.decoder)
    ddb.transact_write_calls.clear()
    (tmp_path / "rerun").mkdir()       # a new transcript path: --apply refuses an existing one (review g3d2 S2)
    assert _run_merge(monkeypatch, tmp_path / "rerun", ddb) == 0
    assert ddb.transact_write_calls == [] and ddb.decoder == after


def test_merge_partition_out_of_scope_not_written(monkeypatch, tmp_path):
    """Partitions outside D8's scope keep their items."""
    ddb = _merge_ddb()
    before4 = ddb.partition(M.PK4)
    assert _run_merge(monkeypatch, tmp_path, ddb, bases=(M.V3,)) == 0
    assert ddb.partition(M.PK4) == before4


def test_merge_on_the_shipped_renames_and_cleanup_files():
    """plan_decoder on the shipped renames-by-id and decoder_from: the fixture partition plans without refusal,
    and decoder_from's sources are retired to their canonical."""
    from _lib import vss_paths  # noqa: PLC0415

    by_id = vss_paths.load_renames_by_id(vss_rename._BY_ID_PATH)
    decoder_from = vss_rename._load_decoder_from()
    assert decoder_from == {"257": "50", "243": "61"}
    for canon, src in decoder_from.items():
        assert by_id[src].get("retired_to") == canon
        assert by_id[src]["new"] == by_id[canon]["new"]
    plan = vss_rename.plan_decoder(M.decoder_items(), {M.V3, M.V4}, by_id, decoder_from,
                                   lambda pk: pk.split("#", 2)[1])
    assert plan["refusals"] == []
    odo = [w for w in plan["written"] if w["sk"] == f"SIGNAL_DECODER#{M.P_ODO_NEW}"][0]
    assert odo["wire"]["signalId"] == {"N": "243"} and odo["wire"]["messageId"] == {"N": "258"}


# ===========================================================================
# TransactWriteItems limit (Group 3D.2b; DynamoDB API Reference TransactWriteItems: at most 100 TransactItems)
#
# Each partition's target groups (the deletes and the write landing on one new FQN) are packed into batches of
# at most 100 operations, a group never split; batches run in order, the transcript records each one's status,
# a failed batch stops the run. The fake raises ValidationException over 100 (StatefulDecoderDDB).
#
# Mutation proofs (2026-12-10, run in place and restored):
# 1. one transaction per partition (_pack_batches returns every group in one batch)
#    -> test_large_partition_applies_in_batches_within_limit fails (the fake raises ValidationException, rc 2),
#       as do test_failed_batch_stops_the_run_and_leaves_earlier_batches and
#       test_undo_reverses_only_committed_batches (test_vss_rename_undo.py).
# 2. a target group split across a boundary (_batch_plan chunks the flat op list every 100)
#    -> test_large_partition_applies_in_batches_within_limit fails ("split across" assertion).
# ===========================================================================


def _large_ddb() -> StatefulDecoderDDB:
    return StatefulDecoderDDB(M.STAGE, [], M.large_items(), M.other_tables())


def _assert_partition_consistent(part: dict):
    """No ID on two FQNs, and every item's sk matches its fullyQualifiedName."""
    by_id: dict = {}
    for sk, it in part.items():
        if not sk.startswith("SIGNAL_DECODER#"):
            continue
        assert it["fullyQualifiedName"]["S"] == sk.split("#", 1)[1]
        by_id.setdefault(it["signalId"]["N"], []).append(sk)
    assert {i: sks for i, sks in by_id.items() if len(sks) > 1} == {}


def test_large_partition_applies_in_batches_within_limit(monkeypatch, tmp_path):
    """152 changed items in one partition (150 renames, one 3-operation merge): 4 transactions of at most 100
    operations, no target group across two, all committed and recorded in the transcript."""
    ddb = _large_ddb()
    by_id = M.large_by_id()
    assert _run_merge(monkeypatch, tmp_path, ddb, by_id=by_id, decoder_from={}, bases=(M.V3,)) == 0
    calls = [c["TransactItems"] for c in ddb.transact_write_calls]
    assert all(len(c) <= 100 for c in calls)
    seen: dict = {}
    for n, ops in enumerate(calls):
        for op in ops:
            t = M.op_target(op, by_id)
            assert seen.setdefault(t, n) == n, f"target group {t} split across transactions {seen[t]} and {n}"
    assert len(seen) == M.LARGE_N + 1
    assert [len(c) for c in calls] == [99, 100, 100, 4]
    v3 = ddb.partition(M.PK3)
    assert not [sk for sk in v3 if "SynOld" in sk]
    assert len([sk for sk in v3 if "SynNew" in sk]) == M.LARGE_N + 1
    merged = v3[f"SIGNAL_DECODER#{M.P_MERGE_NEW}"]
    assert merged["signalId"] == {"N": "2000"} and _payload(merged) == "canon2000"
    _assert_partition_consistent(v3)
    data = json.loads((tmp_path / "t.json").read_text())
    assert [(b["partition"], b["batch"], b["of"], b["ops"], b["status"]) for b in data["decoder_batches"]] == [
        (M.V3, 1, 4, 99, "committed"), (M.V3, 2, 4, 100, "committed"),
        (M.V3, 3, 4, 100, "committed"), (M.V3, 4, 4, 4, "committed")]


def test_failed_batch_stops_the_run_and_leaves_earlier_batches(monkeypatch, tmp_path, capsys):
    """Batch 2 cancelled: batch 1 stays committed, batches 3-4 are not sent, exit 1 naming partition and batch;
    the partition is consistent (every target group whole)."""
    ddb = _large_ddb()
    by_id = M.large_by_id()
    original = ddb.partition(M.PK3)
    ddb.cancel_transact_calls = {2}
    assert _run_merge(monkeypatch, tmp_path, ddb, by_id=by_id, decoder_from={}, bases=(M.V3,)) == 1
    assert len(ddb.transact_write_calls) == 2, "batches after the failed one are not sent"
    batch1 = {M.op_target(op, by_id) for op in ddb.transact_write_calls[0]["TransactItems"]}
    v3 = ddb.partition(M.PK3)
    for target in batch1:
        assert target in v3
    expected_unchanged = {sk: it for sk, it in original.items()
                          if "SynOld" not in sk or "SIGNAL_DECODER#" + {e["old"]: e["new"] for e in by_id.values()}[
                              sk.split("#", 1)[1]] not in batch1}
    assert {sk: v3[sk] for sk in expected_unchanged} == expected_unchanged
    assert len(v3) == len(original) - (len(batch1) + 1) + len(batch1)  # batch 1: 2 merged into 1, the rest 1:1
    _assert_partition_consistent(v3)
    out = capsys.readouterr().out
    assert f"partition={M.V3!r} TransactWriteItems cancelled at batch 2/4" in out
    assert "2 later batch(es) not sent" in out
    data = json.loads((tmp_path / "t.json").read_text())
    assert [b["status"] for b in data["decoder_batches"]] == ["committed", "failed", "pending", "pending"]


# ===========================================================================
# Review g3d2 S3/S4: dry-run findings (reported, nothing refused)
# ===========================================================================

def test_dry_run_reports_decoder_from_canonical_decoded_only_from_its_own_item(monkeypatch, tmp_path, capsys):
    """S3: a partition holding 243 and no 61 item keeps 243's own decoder (the one decoder_from avoids): a FINDING
    in the dry run and the transcript; the partition holding both is not reported. Mutant: finding loop removed
    -> FAILs."""
    items = M.decoder_items() + [M.item(M.PK4, M.P_243_OLD, 243, "v4-own243", message_id=424)]
    ddb = StatefulDecoderDDB(M.STAGE, [], items, M.other_tables())
    assert _run_merge(monkeypatch, tmp_path, ddb, yes=False) == 0
    out = capsys.readouterr().out
    want = (f"FINDING: decoder: {M.PK4}: decodes 243 only from its own item {M.P_243_OLD!r} "
            "(no 61 item, which decoder_from names): 243's own decoder kept")
    assert want in out
    assert f"decoder: {M.PK3}: decodes 243" not in out
    ddb = StatefulDecoderDDB(M.STAGE, [], items, M.other_tables())
    assert _run_merge(monkeypatch, tmp_path, ddb) == 0
    data = json.loads((tmp_path / "t.json").read_text())
    assert [f for f in data["findings"] if f.startswith("decoder:")] == [want[len("FINDING: "):]]


def test_dry_run_reports_live_row_outside_the_seed_on_a_retired_id(monkeypatch, tmp_path, capsys):
    """S4: a live row not in the seed whose signal_id is retired (50 -> 196) keeps it and is reported. Mutant:
    the retired_to check removed -> FAILs."""
    stray = {"signal_group": _s("misc"), "signal_name": _s("StrayTire"), "signal_id": _n(50),
             "vss_path": _s(_OLD_TIRE), "data_type": _s("float")}
    ddb = StatefulCatalogDDB(
        _STAGE, [_retired_live_wire(), _canonical_live_wire(), stray],
        {f"cms-{_STAGE}-decoder-manifest": [], f"cms-{_STAGE}-model-manifest": [],
         f"cms-{_STAGE}-storage-vehicles": []},
    )
    assert _run_d10(monkeypatch, tmp_path, ddb, yes=False) == 0
    out = capsys.readouterr().out
    assert ("FINDING: catalog: misc/StrayTire signal_id=50: a row outside the seed on retired ID 50 "
            "(retired to 196); kept") in out
    assert "TirePressureFL_legacy signal_id=50: a row outside" not in out    # in the seed: not reported


# ===========================================================================
# Security review g3d2 S2 + Warning item 5: the transcript is created exclusively (O_CREAT|O_EXCL, mode 0600, an
# existing file or symlink refused) and rewritten in place for batch status only while it is still the file this
# run created; the default name carries the stage.
#
# Mutation proofs (2026-12-11, run in place and restored):
# 1. _TranscriptFile.create opens with open(path, "w") -> test_apply_refuses_existing_transcript and
#    test_apply_refuses_symlinked_transcript fail (and the mode test).
# 2. default name without the stage -> test_apply_default_transcript_name_carries_stage fails.
# ===========================================================================

import os as _os  # noqa: E402
import stat as _stat  # noqa: E402


def test_apply_refuses_existing_transcript(monkeypatch, tmp_path, capsys):
    ddb = _merge_ddb()
    before = copy.deepcopy(ddb.decoder)
    (tmp_path / "t.json").write_text("someone else's file")
    assert _run_merge(monkeypatch, tmp_path, ddb) == 2
    assert ddb.transact_write_calls == [] and ddb.decoder == before
    assert (tmp_path / "t.json").read_text() == "someone else's file"
    assert "already exists" in capsys.readouterr().err


def test_apply_refuses_symlinked_transcript(monkeypatch, tmp_path):
    target = tmp_path / "elsewhere.json"
    _os.symlink(target, tmp_path / "t.json")          # dangling symlink at the transcript path
    ddb = _merge_ddb()
    assert _run_merge(monkeypatch, tmp_path, ddb) == 2
    assert ddb.transact_write_calls == [] and not target.exists()


def test_apply_transcript_mode_0600_and_batch_status_updated(monkeypatch, tmp_path):
    ddb = _merge_ddb()
    assert _run_merge(monkeypatch, tmp_path, ddb) == 0
    path = tmp_path / "t.json"
    assert _stat.S_IMODE(_os.stat(path).st_mode) == 0o600
    data = json.loads(path.read_text())
    assert data["decoder_batches"] and all(b["status"] == "committed" for b in data["decoder_batches"])


def test_apply_default_transcript_name_carries_stage(monkeypatch, tmp_path):
    monkeypatch.setattr(vss_rename, "_TRANSCRIPT_DIR", str(tmp_path))
    M.patch(monkeypatch, vss_rename)
    rc = vss_rename.main(["--apply", "--yes", "--stage", M.STAGE, "--region", M.REGION],
                         session=FakeSession(_merge_ddb()), _backup_timeout=0, _backup_sleep=0)
    assert rc == 0
    (name,) = [p.name for p in tmp_path.iterdir()]
    assert name.startswith(f"vss-rename-apply-{M.STAGE}-") and name.endswith(".json")


def test_transcript_update_refuses_a_replaced_file(tmp_path):
    """update() writes only to the file create() made: a file swapped in at the path is refused."""
    path = tmp_path / "t.json"
    tf = vss_rename._TranscriptFile(str(path))
    tf.create({"a": 1})
    tf.update({"a": 2})
    assert json.loads(path.read_text()) == {"a": 2}
    (tmp_path / "other.json").write_text("{}")
    _os.replace(tmp_path / "other.json", path)
    with pytest.raises(OSError):
        tf.update({"a": 3})
    assert path.read_text() == "{}"


# ===========================================================================
# D11 CONVERT rows (spec D7 step 3 "the converted factor and offset for a CONVERT row (D11)", task T3.5b (a),
# issue 2026-12-14-vss-publish-unconverted-rows-and-guard-retired-ids). plan_decoder writes each CAN item whose
# canonical ID has a conversion, at DBC scaling, with converted_scaling in its payload (only factor/offset
# change), leaves converted items alone, and refuses a partition that would not end fully converted. Fixture:
# the staging Meridian partitions captured 2026-12-09 (pre-rename, pre-p258).
#
# Mutation proof (2026-12-14, run in place and restored): plan_decoder's in-place conversion skips one row
# (``if sk.endswith("#Vehicle.Speed"): continue`` before _d11_convert)
#    -> every partition refused "would end mixed (D11): ... not converted dbc ['66']": all four plan tests here
#       fail, and --apply exits 2 (test_d11_apply_writes_converted_payloads, and
#       test_undo_restores_the_dbc_payloads_of_converted_rows in test_vss_rename_undo.py).
# ===========================================================================

from _lib import decoder_rows as _decoder_rows  # noqa: E402
from _lib.vss_paths import load_renames_by_id as _load_renames_by_id  # noqa: E402
from _lib.vss_paths import merge_capture_rows as _merge_capture_rows  # noqa: E402


def _d11_plan(items, refs, units=None):
    return vss_rename.plan_decoder(
        items, set(refs), _load_renames_by_id(), vss_rename._load_decoder_from(), lambda pk: pk.split("#", 2)[1],
        units=units if units is not None else vss_rename._load_units(),
    )


def _end_state(items, plan) -> dict:
    """{(pk, sk): wire item} after the plan's deletes and writes."""
    out = {(i["pk"]["S"], i["sk"]["S"]): i for i in items}
    for d in plan["deleted"]:
        out.pop((d["pk"], d["sk"]), None)
    for w in plan["written"]:
        out[(w["pk"], w["sk"])] = vss_rename._item_from_json(w["wire"])
    return out


def _decoded(wire_item):
    if "signalDecoderPayload" not in wire_item:
        return None
    return _decoder_rows._decode({"signalDecoderPayload": wire_item["signalDecoderPayload"]["S"]})


def test_d11_plan_converts_every_convert_row_of_the_pre_conversion_partitions():
    """Each partition ends with every conversion-ID CAN item converted, and every item's decoded payload is what
    the seed writes for it (merge_capture_rows of the captured rows, converted by canonical ID): only
    factor/offset changed. Both paths: a renamed CONVERT item (55 -> EOP) and one converted in place (66)."""
    items, refs = M.meridian_capture_items()
    units = vss_rename._load_units()
    plan = _d11_plan(items, refs, units)
    assert plan["refusals"] == []
    end = _end_state(items, plan)
    with open(M.CAPTURE_PATH) as fh:
        fx = json.load(fh)
    for _name, entry in sorted(fx["models"].items()):
        pk = f"DECODER#{entry['ref']}#1"
        part = {sk: it for (p, sk), it in end.items() if p == pk}
        states = [vss_rename._d11_state(it, units)[0] for it in part.values()]
        assert states.count("converted") >= 20, (pk, states.count("converted"))
        assert set(states) <= {None, "converted"}, pk
        assert len(plan["partitions"][entry["ref"]]["converted"]) == states.count("converted")
        sks = set(entry["sks"])
        want = {}
        for r in _merge_capture_rows([r for r in fx["baseline_rows"] if r["sk"] in sks]):
            p = _decoder_rows._decode(r)
            conv = _decoder_rows.conversion_for(r["signalId"], units["conversions"], units["retired"])
            if conv is not None and r.get("signalDecoderType") == "CAN_SIGNAL_DECODER":
                p["factor"], p["offset"] = _decoder_rows.converted_scaling(p["factor"], p["offset"], *conv)
            want[r["sk"]] = p
        assert {sk: _decoded(it) for sk, it in part.items()} == want, pk
    roles = {(d["role"], d["sk"].split("#", 1)[1]) for d in plan["deleted"]}
    assert ("converted", "Vehicle.Speed") in roles
    eop = [w for w in plan["written"] if w["sk"] == "SIGNAL_DECODER#Vehicle.Powertrain.CombustionEngine.EOP"]
    assert eop and all(not w["replaces"] for w in eop)
    assert all(vss_rename._d11_state(vss_rename._item_from_json(w["wire"]), units)[0] == "converted" for w in eop)


def test_d11_already_converted_partitions_write_nothing():
    """A re-run on the converted, renamed end state (what p258 left on staging) plans no write."""
    items, refs = M.meridian_capture_items()
    end = list(_end_state(items, _d11_plan(items, refs)).values())
    plan = _d11_plan(end, refs)
    assert plan["refusals"] == []
    assert plan["written"] == [] and plan["deleted"] == []


def test_d11_partition_that_would_end_mixed_is_refused():
    """One conversion-ID item at neither the DBC's nor the converted scaling: its partition can only end mixed,
    so it is refused (nothing may be written); the other partitions are not."""
    items, refs = M.meridian_capture_items()
    target = next(i for i in items if i["pk"]["S"] == "DECODER#meridian-zephyr-v1#1"
                  and i["sk"]["S"] == "SIGNAL_DECODER#Vehicle.Speed")
    p = _decoded(target)
    p["factor"] = p["factor"] * 1.5
    target["signalDecoderPayload"] = {"S": _decoder_rows._encode(p)}
    plan = _d11_plan(items, refs)
    assert len(plan["refusals"]) == 1, plan["refusals"]
    assert "DECODER#meridian-zephyr-v1#1: would end mixed (D11)" in plan["refusals"][0]
    assert "unknown ['66']" in plan["refusals"][0]


def test_d11_dbc_scaling_off_by_more_than_1e12_is_refused():
    """p258's rule: the live scaling is the DBC's (rel tol 1e-12) before it is converted."""
    items, refs = M.meridian_capture_items()
    target = next(i for i in items if i["pk"]["S"] == "DECODER#meridian-zephyr-v1#1"
                  and i["sk"]["S"] == "SIGNAL_DECODER#Vehicle.Speed")
    p = _decoded(target)
    p["factor"] = p["factor"] * (1 + 1e-10)
    target["signalDecoderPayload"] = {"S": _decoder_rows._encode(p)}
    plan = _d11_plan(items, refs)
    assert any("meridian-zephyr-v1" in r and "to 1e-12" in r for r in plan["refusals"]), plan["refusals"]


def test_d11_apply_writes_converted_payloads(monkeypatch, tmp_path):
    """--apply --yes on the captured partitions: the table ends converted, every conversion-ID CAN item."""
    items, refs = M.meridian_capture_items()
    units = vss_rename._load_units()
    ddb = StatefulDecoderDDB(M.STAGE, [], items, M.other_tables())
    rc = _run_merge(monkeypatch, tmp_path, ddb, by_id=_load_renames_by_id(),
                    decoder_from=vss_rename._load_decoder_from(), bases=refs, units=units)
    assert rc == 0
    states = [vss_rename._d11_state(it, units)[0] for it in ddb.decoder.values()]
    assert "dbc" not in states and states.count("converted") >= 7 * 20


# --- W2 (review p263 t35b c1): the ``unconverted`` (DBC-less bits) end state is refused, not only ``unknown``.
# Mutation proof (2026-12-14, in place and restored): the end-state check accepting ``unconverted``
# (``if s not in ("converted", "unconverted")``) -> both tests below fail (no refusal for the partition).

def test_d11_partition_missing_its_decoder_from_sources_is_refused_unconverted():
    """The capture minus zephyr's decoder_from source items (50, 61): 243 and 257 keep their own items, at bits
    the DBC lacks, beside converted rows. Refused, naming the bits and the missing source (S2)."""
    items, refs = M.meridian_capture_items()
    decoder_from = vss_rename._load_decoder_from()
    srcs = {str(v) for v in decoder_from.values()}
    assert srcs == {"50", "61"}, decoder_from
    zephyr = "DECODER#meridian-zephyr-v1#1"
    kept = [i for i in items if not (i["pk"]["S"] == zephyr and str(vss_rename._wire_id(i)) in srcs)]
    assert len(kept) < len(items)
    plan = _d11_plan(kept, refs)
    assert len(plan["refusals"]) == 1, plan["refusals"]
    r = plan["refusals"][0]
    assert f"decoder: {zephyr}: would end mixed (D11)" in r
    assert "unconverted ['243', '257'] at bits the DBC lacks" in r
    assert "no decoder_from source item for 243, 257" in r
    assert any(zephyr in f and "decodes 243 only from its own item" in f for f in plan["findings"])


def test_d11_partition_with_only_dbc_less_conversion_rows_is_refused_not_converted():
    """A partition whose only conversion-ID CAN row sits at bits the DBC lacks: vss_units_marker would publish it
    unmarked (DBC units), which is not "fully converted", so it is refused (review c1 open question 1)."""
    items, refs = M.meridian_capture_items()
    units = vss_rename._load_units()
    zephyr = "DECODER#meridian-zephyr-v1#1"
    speed = next(i for i in items if i["pk"]["S"] == zephyr and i["sk"]["S"] == "SIGNAL_DECODER#Vehicle.Speed")
    p = _decoded(speed)
    p["messageId"] = 0x7FE  # no DBC message at this ID
    assert (int(p["messageId"]), int(p["startBit"]), int(p["length"])) not in units["dbc_scaling"]
    speed["signalDecoderPayload"] = {"S": _decoder_rows._encode(p)}
    assert vss_rename._d11_state(speed, units)[0] == "unconverted"
    plan = _d11_plan([speed], ("meridian-zephyr-v1",), units)
    assert plan["refusals"] == [
        f"decoder: {zephyr}: would end not converted (D11): converted 0, not converted "
        f"unconverted ['66'] at bits the DBC lacks"
    ]


# --- Security review p263 t35b c1 W1: the in-place conversion's Put is conditional on the item as scanned.
# Mutation proof (2026-12-14, /tmp copy): _apply_decoder_groups without
# ``put.update(_item_equals_condition(before ...))`` (an unconditional replace-Put) -> this test fails (the hand
# edit is overwritten with the converted DBC payload).

def _hand_edit_speed(fake, pk="DECODER#meridian-zephyr-v1#1"):
    key = (pk, "SIGNAL_DECODER#Vehicle.Speed")
    p = _decoded(fake.decoder[key])
    p["factor"] = p["factor"] * 2  # an operator's hand fix, made after the scan
    fake.decoder[key]["signalDecoderPayload"] = {"S": _decoder_rows._encode(p)}
    return key, copy.deepcopy(fake.decoder[key])


def test_d11_in_place_put_is_conditional_on_the_item_as_scanned(monkeypatch, tmp_path):
    """A converted-in-place row edited between the scan and --apply's write: its transaction is cancelled and the
    edit is kept (the replace-Put carries attribute_exists(sk) AND every attribute as scanned)."""
    items, refs = M.meridian_capture_items()
    units = vss_rename._load_units()
    ddb = StatefulDecoderDDB(M.STAGE, [], items, M.other_tables())
    edited: dict = {}

    def edit(fake):
        key, item = _hand_edit_speed(fake)
        edited[key] = item

    ddb.before_first_transact = edit
    rc = _run_merge(monkeypatch, tmp_path, ddb, by_id=_load_renames_by_id(),
                    decoder_from=vss_rename._load_decoder_from(), bases=refs, units=units)
    assert rc == 1
    (key, item), = edited.items()
    assert ddb.decoder[key] == item, "the hand edit was overwritten"
    puts = [op["Put"] for call in ddb.transact_write_calls for op in call["TransactItems"] if "Put" in op
            and (op["Put"]["Item"]["pk"]["S"], op["Put"]["Item"]["sk"]["S"]) == key]
    assert len(puts) == 1 and puts[0]["ConditionExpression"].startswith("attribute_exists(sk) AND ")
    names = puts[0]["ExpressionAttributeNames"]
    vals = puts[0]["ExpressionAttributeValues"]
    scanned = next(i for i in items if (i["pk"]["S"], i["sk"]["S"]) == key)
    assert {names[f"#{k[1:]}"]: v for k, v in vals.items()} == scanned
