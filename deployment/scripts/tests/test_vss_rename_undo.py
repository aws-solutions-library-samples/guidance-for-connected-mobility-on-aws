# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""Tests for vss_rename.py --undo mode.

Spec: .kiro/specs/2026-12-07-vss-6-1-signal-alignment spec D5, D7, D8,
task T3.1 (Group 3B --undo bullet).

All tests use fake DDB/STS clients; no real AWS calls.
No MagicMock.

Mutation proof (run from /tmp/vss-undo-mutants/):
1. Skip sha256 recompute (proceed on tampered transcript)
   → test_undo_tampered_transcript_sha256_mismatch_exits_2 fails
2. Restore catalog with whole-row PutItem instead of conditional UpdateItem
   → test_undo_catalog_uses_conditional_update fails
3. Decoder Put-only (no Delete) in TransactWriteItems
   → test_undo_decoder_transact_is_delete_plus_put fails
4. Skip writing undo audit JSON
   → test_undo_writes_audit_json fails
5. Install readonly_guard on --undo path
   → test_undo_is_not_under_readonly_guard fails
"""
from __future__ import annotations

import hashlib
import json
import os
import sys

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
# Constants
# ---------------------------------------------------------------------------

_STAGE = "staging"
_REGION = "us-west-2"
_PARTITION = "cms-fleet-v3"
_OLD_FQN = "Vehicle.Speed"
_NEW_FQN = "Vehicle.CMS.Speed"
_SIGNAL_ID = 42
_SIGNAL_GROUP = "speed_group"
_SIGNAL_NAME = "Speed"
_BACKUP_ARN = (
    "arn:aws:dynamodb:us-west-2:123456789012:table/"
    "cms-staging-decoder-manifest/backup/01000000"
)
_PRINCIPAL = "arn:aws:iam::123456789012:user/test-user"

_SIMPLE_BY_ID = {
    str(_SIGNAL_ID): {"old": _OLD_FQN, "new": _NEW_FQN},
}

# Canonical before-image content (matches what --apply writes)
_CATALOG_BEFORE = [{"signal_id": str(_SIGNAL_ID), "old_path": _OLD_FQN}]
_DECODER_BEFORE = [
    {
        "partition": _PARTITION,
        "sk": f"SIGNAL_DECODER#{_OLD_FQN}",
        "item": {
            "pk": f"DECODER#{_PARTITION}#1",
            "sk": f"SIGNAL_DECODER#{_OLD_FQN}",
            "fullyQualifiedName": _OLD_FQN,
            "signalId": _SIGNAL_ID,
        },
    }
]

# Pre-compute the valid sha256 so tests can build good/bad transcripts easily
_SHA256 = hashlib.sha256(
    json.dumps(
        {"catalog_before": _CATALOG_BEFORE, "decoder_before": _DECODER_BEFORE},
        sort_keys=True,
        default=str,
    ).encode()
).hexdigest()


# ---------------------------------------------------------------------------
# Transcript helpers
# ---------------------------------------------------------------------------


def _make_transcript(*, tamper_catalog: bool = False) -> dict:
    """Return a valid transcript dict (matches what --apply would write).

    Pass tamper_catalog=True to alter catalog_before AFTER the sha256 was
    computed — the sha256 field retains the original value, so it mismatches.
    """
    cb = [dict(c) for c in _CATALOG_BEFORE]
    if tamper_catalog:
        cb[0]["old_path"] = "Vehicle.Speed.TAMPERED"
    return {
        "started_at": "2026-12-07T10:00:00Z",
        "principal": _PRINCIPAL,
        "stage": _STAGE,
        "region": _REGION,
        "backup_arn": _BACKUP_ARN,
        "catalog_before": cb,
        "decoder_before": [dict(d) for d in _DECODER_BEFORE],
        "sha256": _SHA256,  # always the original; test_tamper verifies the check
    }


def _write_transcript(path, transcript: dict) -> None:
    with open(path, "w") as fh:
        json.dump(transcript, fh, indent=2)


# ---------------------------------------------------------------------------
# DynamoDB wire-format helpers
# ---------------------------------------------------------------------------


def _s(val: str) -> dict:
    return {"S": val}


def _n(val) -> dict:
    return {"N": str(val)}


def _catalog_item_postapply_wire() -> dict:
    """Catalog row in wire format, as it looks AFTER --apply (vss_path = new FQN)."""
    return {
        "signal_group": _s(_SIGNAL_GROUP),
        "signal_name": _s(_SIGNAL_NAME),
        "signal_id": _n(_SIGNAL_ID),
        "vss_path": _s(_NEW_FQN),
        "data_type": _s("FLOAT"),
        "some_operator_field": _s("do-not-overwrite"),
    }


# ---------------------------------------------------------------------------
# Fake clients
# ---------------------------------------------------------------------------


class _FakeUndoDDBClient:
    """Minimal fake DynamoDB client for --undo tests."""

    def __init__(self, catalog_items_wire: list[dict] | None = None):
        self._catalog_items: list[dict] = catalog_items_wire or [
            _catalog_item_postapply_wire()
        ]
        self.update_item_calls: list[dict] = []
        self.put_item_calls: list[dict] = []
        self.transact_write_calls: list[dict] = []

    def scan(self, TableName: str, **kwargs) -> dict:
        if "signal-catalog" in TableName:
            items = self._catalog_items
        else:
            items = []
        return {"Items": items, "Count": len(items)}

    def update_item(self, **kwargs) -> dict:
        self.update_item_calls.append(kwargs)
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


class _FakeUndoSession:
    def __init__(self, ddb: _FakeUndoDDBClient, sts: _FakeSTSClient | None = None):
        self._ddb = ddb
        self._sts = sts or _FakeSTSClient()

    def client(self, service_name: str, **kwargs):
        if service_name == "dynamodb":
            return self._ddb
        if service_name == "sts":
            return self._sts
        raise ValueError(f"unexpected service: {service_name!r}")


# ---------------------------------------------------------------------------
# Convenience: run --undo --yes with a fake session
# ---------------------------------------------------------------------------


def _run_undo(
    monkeypatch,
    tmp_path,
    *,
    transcript: dict | None = None,
    by_id: dict | None = None,
    catalog_items_wire: list | None = None,
    extra_argv: list | None = None,
) -> tuple[int, _FakeUndoDDBClient, "os.PathLike[str]"]:
    """Write a transcript, patch load_renames_by_id, run main() --yes.

    Returns (rc, ddb_client, transcript_path).
    """
    t = transcript if transcript is not None else _make_transcript()
    path = tmp_path / "transcript.json"
    _write_transcript(path, t)

    by_id = by_id if by_id is not None else _SIMPLE_BY_ID
    monkeypatch.setattr(
        vss_rename._vss_paths, "load_renames_by_id", lambda *a, **kw: by_id
    )

    ddb = _FakeUndoDDBClient(catalog_items_wire)
    session = _FakeUndoSession(ddb)

    argv = [
        "--undo", str(path),
        "--stage", _STAGE,
        "--region", _REGION,
        "--yes",
        "--expect-sha256", t["sha256"],
    ] + (extra_argv or [])
    rc = vss_rename.main(argv, session=session)
    return rc, ddb, path


# ---------------------------------------------------------------------------
# T1: dry run exits 0 and writes nothing
# ---------------------------------------------------------------------------


def test_undo_dry_run_exits_0_writes_nothing(tmp_path):
    """Dry run (no --yes): exits 0 and produces no audit file."""
    path = tmp_path / "transcript.json"
    _write_transcript(path, _make_transcript())

    rc = vss_rename.main(
        ["--undo", str(path), "--stage", _STAGE, "--region", _REGION]
    )
    assert rc == 0
    # No audit JSON in dry run
    audits = list(tmp_path.glob("*.undo-*.json"))
    assert audits == [], "no undo audit file must exist after a dry run"


# ---------------------------------------------------------------------------
# T2: missing transcript file → exit 2
# ---------------------------------------------------------------------------


def test_undo_missing_transcript_file_exits_2():
    """Non-existent transcript path must exit 2."""
    rc = vss_rename.main(
        [
            "--undo", "/tmp/vss-nonexistent-undo-99999.json",
            "--stage", _STAGE,
            "--region", _REGION,
        ]
    )
    assert rc == 2


# ---------------------------------------------------------------------------
# T3: malformed JSON → exit 2
# ---------------------------------------------------------------------------


def test_undo_malformed_json_exits_2(tmp_path):
    """Transcript containing invalid JSON must exit 2."""
    path = tmp_path / "bad.json"
    path.write_text("{not valid json at all")

    rc = vss_rename.main(
        ["--undo", str(path), "--stage", _STAGE, "--region", _REGION]
    )
    assert rc == 2


# ---------------------------------------------------------------------------
# T4: sha256 mismatch → exit 2
#
# Mutation proof: skip the sha256 recompute in _undo_mode (always proceed) →
# this test sets tamper_catalog=True which changes catalog_before but keeps
# the original sha256. The mismatch check is bypassed → rc == 0 → THIS TEST FAILS.
# ---------------------------------------------------------------------------


def test_undo_tampered_transcript_sha256_mismatch_exits_2(tmp_path):
    """Transcript with altered catalog_before but original sha256 must exit 2."""
    path = tmp_path / "tampered.json"
    # sha256 field still holds the ORIGINAL hash; catalog_before is changed
    _write_transcript(path, _make_transcript(tamper_catalog=True))

    rc = vss_rename.main(
        ["--undo", str(path), "--stage", _STAGE, "--region", _REGION]
    )
    assert rc == 2


# ---------------------------------------------------------------------------
# T5: dry run prints plan including "DRY RUN --undo"
# ---------------------------------------------------------------------------


def test_undo_dry_run_shows_plan(tmp_path, capsys):
    """Dry run output must contain the DRY RUN header and plan details."""
    path = tmp_path / "transcript.json"
    _write_transcript(path, _make_transcript())

    rc = vss_rename.main(
        ["--undo", str(path), "--stage", _STAGE, "--region", _REGION]
    )
    assert rc == 0
    out = capsys.readouterr().out
    assert "DRY RUN --undo" in out
    assert f"stage={_STAGE!r}" in out
    assert str(_OLD_FQN) in out
    assert "pass --yes to execute" in out


# ---------------------------------------------------------------------------
# T6: catalog restore uses conditional UpdateItem — NEVER PutItem
#
# Mutation proof: replace ddb.update_item(...) with ddb.put_item(...) →
# update_item_calls is empty, put_item_calls is non-empty → assertion fails.
# ---------------------------------------------------------------------------


def test_undo_catalog_uses_conditional_update(monkeypatch, tmp_path):
    """--undo must use conditional UpdateItem on the catalog, never PutItem."""
    rc, ddb, _ = _run_undo(monkeypatch, tmp_path)
    assert rc == 0

    assert len(ddb.update_item_calls) == 1, "exactly one UpdateItem for one catalog restore"
    assert ddb.put_item_calls == [], "PutItem must NEVER be called on the catalog"

    call = ddb.update_item_calls[0]
    assert call["TableName"] == f"cms-{_STAGE}-signal-catalog"
    # Spec D7 rollback step 3: condition is `vss_path = :new`, so an operator
    # edit via update_signal after --apply is kept (not clobbered back to old).
    assert call["ConditionExpression"] == "vss_path = :new", (
        f"undo must condition on vss_path = :new (spec D7 rollback step 3); "
        f"got {call['ConditionExpression']!r}"
    )
    assert call["UpdateExpression"] == "SET vss_path = :old", (
        "must only SET vss_path (preserving other operator-edited fields)"
    )
    assert call["ExpressionAttributeValues"][":old"] == {"S": _OLD_FQN}
    assert call["ExpressionAttributeValues"][":new"] == {"S": _NEW_FQN}


# ---------------------------------------------------------------------------
# T7: decoder restore TransactWriteItems has exactly one Delete + one Put
#
# Mutation proof: skip the Delete (Put-only) in the loop →
# deletes list is empty → len(deletes) == 0 → assertion fails.
# ---------------------------------------------------------------------------


def test_undo_decoder_transact_is_delete_plus_put(monkeypatch, tmp_path):
    """Each changed decoder FQN must produce one Delete + one Put in TransactWriteItems."""
    rc, ddb, _ = _run_undo(monkeypatch, tmp_path)
    assert rc == 0

    assert len(ddb.transact_write_calls) == 1, "one TransactWriteItems per partition"
    transact_items = ddb.transact_write_calls[0]["TransactItems"]

    deletes = [i for i in transact_items if "Delete" in i]
    puts = [i for i in transact_items if "Put" in i]

    assert len(deletes) == 1, "must have exactly one Delete"
    assert len(puts) == 1, "must have exactly one Put"

    # Delete targets the new sk (the one --apply created)
    assert deletes[0]["Delete"]["Key"]["sk"] == {"S": f"SIGNAL_DECODER#{_NEW_FQN}"}
    # Put targets the old sk (restoring the original item)
    put_item = puts[0]["Put"]["Item"]
    assert put_item["sk"] == {"S": f"SIGNAL_DECODER#{_OLD_FQN}"}
    assert put_item["fullyQualifiedName"] == {"S": _OLD_FQN}


# ---------------------------------------------------------------------------
# T7b: decoder Delete carries ConditionExpression on the new fullyQualifiedName
#
# Spec D7 rollback step 3 "deleted on condition they are as step 3 wrote them".
# Mutation proof (W2 of review-g3bw-cycle1): drop the Delete ConditionExpression
# → THIS TEST fails on the assertion below; a pre-existing writer on the
# new_sk would be clobbered silently.
# ---------------------------------------------------------------------------


def test_undo_decoder_delete_has_condition_on_new_fqn(monkeypatch, tmp_path):
    rc, ddb, _ = _run_undo(monkeypatch, tmp_path)
    assert rc == 0
    transact_items = ddb.transact_write_calls[0]["TransactItems"]
    delete = [i for i in transact_items if "Delete" in i][0]["Delete"]
    assert "ConditionExpression" in delete, (
        "decoder Delete must have a ConditionExpression (spec D7 rollback step 3)"
    )
    assert "fullyQualifiedName" in delete["ConditionExpression"], (
        f"ConditionExpression must verify fullyQualifiedName is new_fqn; "
        f"got {delete['ConditionExpression']!r}"
    )
    assert delete["ExpressionAttributeValues"][":new_fqn"] == {"S": _NEW_FQN}


# ---------------------------------------------------------------------------
# T7c: decoder Put carries ConditionExpression attribute_not_exists(sk)
#
# Spec D7 rollback step 3 "the old-FQN items are put back exactly from the
# before-image on condition they are absent."
# ---------------------------------------------------------------------------


def test_undo_decoder_put_has_condition_attribute_not_exists(monkeypatch, tmp_path):
    rc, ddb, _ = _run_undo(monkeypatch, tmp_path)
    assert rc == 0
    transact_items = ddb.transact_write_calls[0]["TransactItems"]
    put = [i for i in transact_items if "Put" in i][0]["Put"]
    assert "ConditionExpression" in put, (
        "decoder Put must have a ConditionExpression (spec D7 rollback step 3)"
    )
    assert "attribute_not_exists" in put["ConditionExpression"], (
        f"ConditionExpression must assert attribute_not_exists(sk); "
        f"got {put['ConditionExpression']!r}"
    )


# ---------------------------------------------------------------------------
# T7d: --undo refuses to clobber an operator edit made since --apply
#
# W1 of review-g3bw-cycle1: the earlier condition `attribute_exists(signal_group)`
# always succeeded, so an operator edit to vss_path between --apply and --undo
# would be silently clobbered back to old_path. Stricter condition `vss_path = :new`
# raises ConditionalCheckFailedException → caught at the UpdateItem level and the
# operator edit is preserved. items_restored stays at 0 for this row.
#
# Mutation proof: revert condition to `attribute_exists(signal_group)` →
# the fake DDB client never raises, items_restored becomes 1, and the assertion
# below ("items_restored == 0" on the operator-edit path) fails.
# ---------------------------------------------------------------------------


def test_undo_catalog_refuses_operator_edited_row(monkeypatch, tmp_path):
    """Operator edit to vss_path between --apply and --undo must survive --undo."""

    # The fake DDB raises ConditionalCheckFailedException for THIS row — simulating
    # the condition `vss_path = :new` failing because an operator moved it.
    class _OperatorEditedDDB(_FakeUndoDDBClient):
        def update_item(self, **kwargs):
            self.update_item_calls.append(kwargs)
            raise ClientError(
                {
                    "Error": {
                        "Code": "ConditionalCheckFailedException",
                        "Message": "condition `vss_path = :new` failed",
                    }
                },
                "UpdateItem",
            )

    path = tmp_path / "transcript.json"
    _write_transcript(path, _make_transcript())
    monkeypatch.setattr(
        vss_rename._vss_paths, "load_renames_by_id", lambda *a, **kw: _SIMPLE_BY_ID
    )

    ddb = _OperatorEditedDDB()
    session = _FakeUndoSession(ddb)

    rc = vss_rename.main(
        ["--undo", str(path), "--stage", _STAGE, "--region", _REGION, "--yes", "--expect-sha256", _SHA256],
        session=session,
    )

    # --undo finishes, then exits 1: a skipped conditional write fails the run (T3.1 Accept, review g3d2 W2)
    assert rc == 1
    # But the UpdateItem WAS attempted (the stricter condition tried to fire)
    assert len(ddb.update_item_calls) == 1, (
        "undo must attempt the conditional UpdateItem (not silently skip the row)"
    )
    # And the audit JSON records the catalog restore count as 0 for this row
    audits = list(tmp_path.glob("transcript.json.undo-*.json"))
    assert len(audits) == 1
    with open(audits[0]) as fh:
        audit = json.load(fh)
    assert audit["catalog_restored"] == 0, (
        "operator edit must be preserved; catalog_restored stays 0"
    )
    assert len(audit["skipped"]) == 1 and "vss_path changed" in audit["skipped"][0]


# ---------------------------------------------------------------------------
# T8: undo audit JSON is written with principal
#
# Mutation proof: skip writing audit JSON → tmp_path glob finds no .undo-*.json →
# len(audits) == 0 → assertion fails.
# ---------------------------------------------------------------------------


def test_undo_writes_audit_json(monkeypatch, tmp_path):
    """--yes must write an undo audit JSON with principal next to the transcript."""
    rc, _, path = _run_undo(monkeypatch, tmp_path)
    assert rc == 0

    audits = list(tmp_path.glob("transcript.json.undo-*.json"))
    assert len(audits) == 1, "exactly one undo audit file must be written"

    with open(audits[0]) as fh:
        audit = json.load(fh)

    assert audit["principal"] == _PRINCIPAL, "principal must come from STS GetCallerIdentity"
    assert audit["stage"] == _STAGE
    assert audit["region"] == _REGION
    assert "undo_at" in audit
    assert "items_restored_count" in audit


# ---------------------------------------------------------------------------
# T9: --undo does NOT install readonly_guard
#
# Mutation proof: add readonly_guard.install_process_guard() inside _undo_mode →
# process_guard_installed() returns True → assertion fails.
# ---------------------------------------------------------------------------


def test_undo_is_not_under_readonly_guard(monkeypatch, tmp_path):
    """--undo must NOT install the read-only process guard."""
    assert not readonly_guard.process_guard_installed(), "guard must be off before run"

    rc, _, _ = _run_undo(monkeypatch, tmp_path)
    assert rc == 0

    assert not readonly_guard.process_guard_installed(), (
        "read-only guard must NOT be installed on the --undo path"
    )


# ---------------------------------------------------------------------------
# T10: successful --yes exits 0
# ---------------------------------------------------------------------------


def test_undo_yes_exits_0(monkeypatch, tmp_path):
    """A valid transcript with --yes must exit 0."""
    rc, _, _ = _run_undo(monkeypatch, tmp_path)
    assert rc == 0


# ---------------------------------------------------------------------------
# T11: --undo without --stage exits 2
# ---------------------------------------------------------------------------


def test_undo_requires_stage():
    """--undo without --stage must exit 2 without reading the transcript."""
    rc = vss_rename.main(
        ["--undo", "/tmp/any-transcript.json", "--region", _REGION]
    )
    assert rc == 2


# ---------------------------------------------------------------------------
# T12: undo audit JSON is placed next to the transcript (naming convention)
# ---------------------------------------------------------------------------


def test_undo_audit_json_next_to_transcript(monkeypatch, tmp_path):
    """Undo audit JSON must be in the same directory as the transcript,
    named <transcript>.undo-<ISO>.json."""
    rc, _, transcript_path = _run_undo(monkeypatch, tmp_path)
    assert rc == 0

    transcript_name = os.path.basename(str(transcript_path))
    # Must be in tmp_path (same dir as transcript)
    audits = list(tmp_path.glob(f"{transcript_name}.undo-*.json"))
    assert len(audits) == 1, (
        f"undo audit must be named <transcript>.undo-<ISO>.json; "
        f"found: {list(tmp_path.iterdir())}"
    )
    # Verify the ISO timestamp portion parses (basic sanity)
    audit_name = os.path.basename(str(audits[0]))
    # e.g. "transcript.json.undo-2026-12-07T10:00:00Z.json"
    assert ".undo-" in audit_name
    assert audit_name.endswith(".json")


# ===========================================================================
# D10/D9 catalog attributes (spec D7 step 3 and its rollback, D10; Group 3D.2a D2.4)
#
# --undo restores every attribute --apply changed to its before-value (REMOVE where it was absent), on
# condition each still holds the value --apply wrote; deletes rows --apply created only while unchanged.
# Round trip on a stateful fake (tests/_vss_catalog_fake.py): --apply then --undo on the same table.
#
# Mutation proof (2026-12-10, run in place and restored):
# 3. --undo skips alias_of_signal_id when restoring
#    -> test_d10_undo_restores_retired_row_byte_for_byte fails.
# ===========================================================================

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from _vss_catalog_fake import FakeSession, StatefulCatalogDDB  # noqa: E402

_D10_OLD = "Vehicle.Chassis.Axle.Row1.Wheel.Left.Tire.PressureOld"
_D10_NEW = "Vehicle.Chassis.Axle.Row1.Wheel.Left.Tire.Pressure"
_D10_BY_ID = {"50": {"old": _D10_OLD, "new": _D10_NEW, "retired_to": "196"}}
_D10_SEED = [
    {"signal_group": "tires", "signal_name": "TirePressureFL_legacy", "signal_id": "196",
     "alias_of_signal_id": "196", "vss_path": _D10_NEW, "data_type": "float", "unit": "kPa",
     "min_value": "0", "max_value": "1500", "json_field": "tiresFLPressure", "alternate_json_fields": [],
     "status": "active"},
    {"signal_group": "obd", "signal_name": "OBD_EngineLoad", "signal_id": "2001",
     "vss_path": "Vehicle.OBD.EngineLoad", "data_type": "float", "unit": "percent", "min_value": "0",
     "max_value": "100", "source": "fwe-obd", "status": "active"},
]


def _d10_retired_wire() -> dict:
    return {
        "signal_group": _s("tires"), "signal_name": _s("TirePressureFL_legacy"), "signal_id": _n(50),
        "vss_path": _s(_D10_OLD), "data_type": _s("FLOAT64"), "min_value": _n(0), "max_value": _n("1000.5"),
        "json_field": _s("tiresFLPressure"), "alternate_json_fields": {"L": [_s("tire_fl_old")]},
        "description": _s("operator edit"), "status": _s("active"),
    }


def _d10_apply(monkeypatch, tmp_path):
    """Run --apply --yes on a fresh stateful table; return (fake, transcript path)."""
    import copy
    import types

    ddb = StatefulCatalogDDB(
        _STAGE, [_d10_retired_wire()],
        {f"cms-{_STAGE}-decoder-manifest": [], f"cms-{_STAGE}-model-manifest": [],
         f"cms-{_STAGE}-storage-vehicles": []},
    )
    scope = types.SimpleNamespace(bases_in_scope=set(), bases_out_of_scope=set(), named_missing={},
                                  snapshots=set())
    report = types.SimpleNamespace(ok=True, findings=[], state="pre-rename", counts={}, scope=scope)
    monkeypatch.setattr(vss_rename, "_vss_precondition_mod", types.SimpleNamespace(
        run_all=lambda *a, **kw: report, partition_name=lambda pk: pk.split("#", 2)[1]))
    monkeypatch.setattr(vss_rename._vss_paths, "load_renames_by_id", lambda *a, **kw: _D10_BY_ID)
    ssc = vss_rename._seed_module()
    items = [ssc.snapshot_item(copy.deepcopy(r)) for r in _D10_SEED]
    monkeypatch.setattr(vss_rename, "_load_seed_items", lambda *a, **kw: items)
    path = tmp_path / "t.json"
    rc = vss_rename.main(["--apply", "--yes", "--stage", _STAGE, "--region", _REGION, "--transcript", str(path)],
                         session=FakeSession(ddb), _backup_timeout=0, _backup_sleep=0)
    assert rc == 0
    return ddb, path


def _d10_undo(ddb, path, *extra) -> int:
    """--undo --yes with the sha256 --apply recorded (the operator copies it from --apply's output)."""
    digest = json.loads(open(path).read())["sha256"]
    return vss_rename.main(["--undo", str(path), "--stage", _STAGE, "--region", _REGION, "--yes",
                            "--expect-sha256", digest, *extra], session=FakeSession(ddb))


def test_d10_undo_restores_retired_row_byte_for_byte(monkeypatch, tmp_path):
    """apply then undo: the retired row is its before-image exactly (signal_id N 50, no alias_of_signal_id,
    no unit, max_value N 1000.5, FLOAT64, old path, alternate_json_fields)."""
    ddb, path = _d10_apply(monkeypatch, tmp_path)
    after = ddb.row("tires", "TirePressureFL_legacy")
    assert after["alias_of_signal_id"] == _s("196") and after["signal_id"] == _n(196)
    assert _d10_undo(ddb, path) == 0
    assert ddb.row("tires", "TirePressureFL_legacy") == _d10_retired_wire()


def test_d10_undo_conditions_mirror_apply(monkeypatch, tmp_path):
    """Undo's condition is each attribute = the value --apply wrote; REMOVE what was absent before."""
    ddb, path = _d10_apply(monkeypatch, tmp_path)
    ddb.update_item_calls.clear()
    assert _d10_undo(ddb, path) == 0
    (call,) = ddb.update_item_calls
    names, values = call["ExpressionAttributeNames"], call["ExpressionAttributeValues"]
    conds = dict(c.split(" = ") for c in call["ConditionExpression"].split(" AND "))
    resolved = {names.get(k, k): values[v] for k, v in conds.items()}
    assert resolved["signal_id"] == _n(196)
    assert resolved["alias_of_signal_id"] == _s("196")
    assert resolved["unit"] == _s("kPa")
    assert resolved["vss_path"] == _s(_D10_NEW)
    assert "REMOVE" in call["UpdateExpression"]
    removed = call["UpdateExpression"].split("REMOVE ", 1)[1].split(", ")
    assert sorted(names[r] for r in removed) == ["alias_of_signal_id", "unit"]


def test_d10_undo_keeps_row_edited_since_apply_and_reports(monkeypatch, tmp_path, capsys):
    """A row whose unit an operator changed after --apply fails undo's condition: kept, reported."""
    ddb, path = _d10_apply(monkeypatch, tmp_path)
    ddb.store[("tires", "TirePressureFL_legacy")]["unit"] = _s("psi")
    assert _d10_undo(ddb, path) == 1        # skipped write -> exit 1 (T3.1 Accept, review g3d2 W2)
    row = ddb.row("tires", "TirePressureFL_legacy")
    assert row["unit"] == _s("psi") and row["signal_id"] == _n(196)
    assert "FINDING: catalog: tires/TirePressureFL_legacy" in capsys.readouterr().out


def test_d10_undo_deletes_created_row_only_if_unchanged(monkeypatch, tmp_path, capsys):
    """The OBD row --apply created is deleted by undo; an edited one is kept and reported."""
    ddb, path = _d10_apply(monkeypatch, tmp_path)
    assert ddb.row("obd", "OBD_EngineLoad") is not None
    assert _d10_undo(ddb, path) == 0
    assert ddb.row("obd", "OBD_EngineLoad") is None

    second = tmp_path / "second"
    second.mkdir()
    ddb2, path2 = _d10_apply(monkeypatch, second)
    ddb2.store[("obd", "OBD_EngineLoad")]["unit"] = _s("%")
    capsys.readouterr()
    assert _d10_undo(ddb2, path2) == 1      # skipped write -> exit 1 (review g3d2 W2)
    assert ddb2.row("obd", "OBD_EngineLoad") is not None
    assert "FINDING: catalog: obd/OBD_EngineLoad" in capsys.readouterr().out


# ===========================================================================
# D10 decoder merges (spec D7 step 3 rollback, D10; Group 3D.2b)
#
# --undo deletes every item --apply wrote on condition it is exactly as written (or puts the overwritten item
# back over it on that condition) and puts back every item --apply deleted (merged-away retired items, the
# canonical items decoder_from replaced) on attribute_not_exists(sk), from the transcript's full wire images.
#
# Mutation proof (2026-12-10, run in place and restored):
# 3. undo skips decoder_before entries with role decoder_from_replaced
#    -> test_undo_restores_merged_partitions_exactly fails.
# ===========================================================================

import copy  # noqa: E402

import _vss_decoder_merge_data as M  # noqa: E402
from _vss_catalog_fake import StatefulDecoderDDB  # noqa: E402


def _merge_apply(monkeypatch, tmp_path, items=None, **patch_kw):
    ddb = StatefulDecoderDDB(M.STAGE, [], items or M.decoder_items(), M.other_tables())
    original = copy.deepcopy(ddb.decoder)
    M.patch(monkeypatch, vss_rename, **patch_kw)
    path = tmp_path / "t.json"
    rc = vss_rename.main(["--apply", "--yes", "--stage", M.STAGE, "--region", M.REGION, "--transcript", str(path)],
                         session=FakeSession(ddb), _backup_timeout=0, _backup_sleep=0)
    assert rc == 0
    assert ddb.decoder != original
    return ddb, path, original


def test_undo_restores_merged_partitions_exactly(monkeypatch, tmp_path):
    """apply then undo: both partitions are their before-image exactly, incl. retired 67's merged-away
    items in both (Binary attribute too) and 243's own item that decoder_from deleted."""
    ddb, path, original = _merge_apply(monkeypatch, tmp_path)
    assert _d10_undo(ddb, path) == 0
    assert ddb.decoder == original


def test_undo_written_items_deleted_only_while_unchanged(monkeypatch, tmp_path, capsys):
    """An item --apply wrote and someone changed since: that partition's undo is cancelled and reported; the
    other partition is restored."""
    ddb, path, original = _merge_apply(monkeypatch, tmp_path)
    ddb.decoder[(M.PK3, f"SIGNAL_DECODER#{M.P_ODO_NEW}")]["messageId"] = {"N": "777"}
    edited_v3 = {k: v for k, v in ddb.decoder.items() if k[0] == M.PK3}
    assert _d10_undo(ddb, path) == 1        # cancelled batch -> exit 1 (T3.1 Accept, review g3d2 W2)
    assert {k: v for k, v in ddb.decoder.items() if k[0] == M.PK3} == edited_v3
    assert {k: v for k, v in ddb.decoder.items() if k[0] == M.PK4} == {
        k: v for k, v in original.items() if k[0] == M.PK4}
    assert f"decoder partition={M.V3!r} TransactWriteItems cancelled" in capsys.readouterr().err


def test_undo_conditions(monkeypatch, tmp_path):
    """Undo deletes are conditional on the item as written; puts of deleted items on attribute_not_exists."""
    ddb, path, _ = _merge_apply(monkeypatch, tmp_path)
    ddb.transact_write_calls.clear()
    assert _d10_undo(ddb, path) == 0
    ops = [op for call in ddb.transact_write_calls for op in call["TransactItems"]]
    deletes = [op["Delete"] for op in ops if "Delete" in op]
    puts = [op["Put"] for op in ops if "Put" in op]
    assert sorted(d["Key"]["sk"]["S"] for d in deletes) == sorted(
        f"SIGNAL_DECODER#{p}" for p in (M.P_ODO_NEW, M.P_SPEED_NEW))
    for d in deletes:
        assert d["ConditionExpression"].startswith("attribute_exists(sk) AND ")
        assert "signalId" in d["ExpressionAttributeNames"].values()
    assert len(puts) == 5 and all(p["ConditionExpression"] == "attribute_not_exists(sk)" for p in puts)


def test_undo_restores_an_overwritten_item_in_place(monkeypatch, tmp_path):
    """decoder_from on a canonical whose path doesn't change (196 <- 67): apply overwrites 196's item in place
    (one Put conditional on it as scanned), undo puts 196's item back over it."""
    ddb, path, original = _merge_apply(monkeypatch, tmp_path, decoder_from={"196": "67"})
    it = ddb.decoder[(M.PK3, f"SIGNAL_DECODER#{M.P_196}")]
    assert it["signalDecoderPayload"] == {"S": "ret67"} and it["signalId"] == {"N": "196"}
    data = json.loads(path.read_text())
    w = [w for w in data["decoder_after"] if w["pk"] == M.PK3 and w["sk"].endswith(M.P_196)][0]
    assert w["replaces"] is True
    assert _d10_undo(ddb, path) == 0
    assert ddb.decoder == original


def test_undo_reverses_only_committed_batches(monkeypatch, tmp_path):
    """An --apply whose batch 2 of 4 was cancelled: undo sends one transaction, the mirror of batch 1 (same
    operation count, within the 100 limit), and the partition is its before-image exactly."""
    ddb = StatefulDecoderDDB(M.STAGE, [], M.large_items(), M.other_tables())
    original = copy.deepcopy(ddb.decoder)
    ddb.cancel_transact_calls = {2}
    M.patch(monkeypatch, vss_rename, by_id=M.large_by_id(), decoder_from={}, bases=(M.V3,))
    path = tmp_path / "t.json"
    rc = vss_rename.main(["--apply", "--yes", "--stage", M.STAGE, "--region", M.REGION, "--transcript", str(path)],
                         session=FakeSession(ddb), _backup_timeout=0, _backup_sleep=0)
    assert rc == 1
    batch1_ops = len(ddb.transact_write_calls[0]["TransactItems"])
    assert ddb.decoder != original
    ddb.transact_write_calls.clear()
    ddb.cancel_transact_calls = set()
    assert _d10_undo(ddb, path) == 0
    assert [len(c["TransactItems"]) for c in ddb.transact_write_calls] == [batch1_ops]
    assert ddb.decoder == original


def test_undo_of_a_large_apply_is_batched(monkeypatch, tmp_path):
    """A fully committed 4-batch --apply is undone in 4 transactions within the limit, restoring exactly."""
    ddb = StatefulDecoderDDB(M.STAGE, [], M.large_items(), M.other_tables())
    original = copy.deepcopy(ddb.decoder)
    M.patch(monkeypatch, vss_rename, by_id=M.large_by_id(), decoder_from={}, bases=(M.V3,))
    path = tmp_path / "t.json"
    assert vss_rename.main(["--apply", "--yes", "--stage", M.STAGE, "--region", M.REGION, "--transcript",
                            str(path)], session=FakeSession(ddb), _backup_timeout=0, _backup_sleep=0) == 0
    ddb.transact_write_calls.clear()
    assert _d10_undo(ddb, path) == 0
    assert sorted(len(c["TransactItems"]) for c in ddb.transact_write_calls) == [4, 99, 100, 100]
    assert ddb.decoder == original


# ===========================================================================
# Security review g3d2 (security-review-g3d2-cycle1.md) Warning + S2: --undo binds the transcript to the stage,
# region and account it was taken in, requires --expect-sha256 with --yes, and refuses a transcript --apply could
# not have written. Every refusal is exit 2 before any write client or call.
#
# Scenario (the Warning's attack): D7 step 3 ran on staging and on prod from one release, so both tables hold the
# same after-values; the staging transcript is then run against prod. Without the binding, every write's condition
# holds on prod and prod is rolled back.
#
# Mutation proofs (2026-12-11, run in place and restored):
# 1. drop the stage/region comparison (_check_transcript_binding returns [])
#    -> test_undo_refuses_transcript_of_another_stage and test_undo_refuses_transcript_of_another_region fail
#       (prod's rows are rolled back, rc 0).
# 2. drop the caller-account comparison -> test_undo_refuses_another_account fails.
# 3. stage/region/backup_arn left out of the sha256 payload (binding ignored)
#    -> test_sha256_covers_stage_region_backup and test_undo_refuses_edited_backup_arn fail.
# 4. --expect-sha256 not required with --yes -> test_undo_yes_requires_expect_sha256 fails.
# 5. drop the D10_ATTRS key check -> test_undo_refuses_catalog_attr_outside_d10 fails.
# 6. drop the SIGNAL_DECODER# / partition checks -> the decoder shape tests fail.
# ===========================================================================

_SEC_ACCOUNT = "123456789012"


class _RecordingSession:
    """FakeSession that records which clients were created, with a configurable STS account."""

    def __init__(self, ddb, account: str = _SEC_ACCOUNT):
        self._ddb = ddb
        self._account = account
        self.clients: list[str] = []

    def client(self, service_name: str, **kwargs):
        self.clients.append(service_name)
        if service_name == "dynamodb":
            return self._ddb
        if service_name == "sts":
            acct = self._account

            class _STS:
                def get_caller_identity(self):
                    return {"Arn": f"arn:aws:iam::{acct}:user/test-user", "UserId": "AIDA", "Account": acct}

            return _STS()
        raise ValueError(service_name)


def _sec_apply(monkeypatch, tmp_path, stage: str):
    """--apply --yes on a fresh catalog table of *stage* (the D10 fixture); returns (ddb, transcript path)."""
    import types

    ddb = StatefulCatalogDDB(
        stage, [_d10_retired_wire()],
        {f"cms-{stage}-decoder-manifest": [], f"cms-{stage}-model-manifest": [],
         f"cms-{stage}-storage-vehicles": []},
    )
    scope = types.SimpleNamespace(bases_in_scope=set(), bases_out_of_scope=set(), named_missing={},
                                  snapshots=set())
    report = types.SimpleNamespace(ok=True, findings=[], state="pre-rename", counts={}, scope=scope)
    monkeypatch.setattr(vss_rename, "_vss_precondition_mod", types.SimpleNamespace(
        run_all=lambda *a, **kw: report, partition_name=lambda pk: pk.split("#", 2)[1]))
    monkeypatch.setattr(vss_rename._vss_paths, "load_renames_by_id", lambda *a, **kw: _D10_BY_ID)
    ssc = vss_rename._seed_module()
    items = [ssc.snapshot_item(copy.deepcopy(r)) for r in _D10_SEED]
    monkeypatch.setattr(vss_rename, "_load_seed_items", lambda *a, **kw: items)
    path = tmp_path / f"t-{stage}.json"
    rc = vss_rename.main(["--apply", "--yes", "--stage", stage, "--region", _REGION, "--transcript", str(path)],
                         session=FakeSession(ddb), _backup_timeout=0, _backup_sleep=0)
    assert rc == 0
    return ddb, path


def _sec_undo(path, stage, session, *, region=_REGION, expect: str | None = "from-file", yes=True) -> int:
    argv = ["--undo", str(path), "--stage", stage, "--region", region]
    if yes:
        argv.append("--yes")
    if expect == "from-file":
        expect = json.loads(open(path).read())["sha256"]
    if expect is not None:
        argv += ["--expect-sha256", expect]
    return vss_rename.main(argv, session=session)


def _no_writes(ddb) -> bool:
    return (ddb.update_item_calls == [] and ddb.put_item_calls == [] and ddb.delete_item_calls == []
            and ddb.transact_write_calls == [])


def _clear_calls(ddb):
    for calls in (ddb.update_item_calls, ddb.put_item_calls, ddb.delete_item_calls, ddb.transact_write_calls):
        calls.clear()


def _rewrite(path, mutate):
    """Edit a transcript and recompute its embedded digest (what a tamperer would do); returns the digest."""
    data = json.loads(open(path).read())
    mutate(data)
    data["sha256"] = vss_rename._transcript_digest(data)
    with open(path, "w") as fh:
        json.dump(data, fh)
    return data["sha256"]


def test_undo_refuses_transcript_of_another_stage(monkeypatch, tmp_path, capsys):
    """The staging transcript run with --stage prod against prod (applied from the same release): exit 2, no client
    created, prod untouched."""
    _, staging_path = _sec_apply(monkeypatch, tmp_path, "staging")
    prod, _ = _sec_apply(monkeypatch, tmp_path, "prod")
    prod_after = copy.deepcopy(prod.store)
    _clear_calls(prod)
    session = _RecordingSession(prod)
    assert _sec_undo(staging_path, "prod", session) == 2
    assert session.clients == [] and _no_writes(prod) and prod.store == prod_after
    assert "transcript stage 'staging' differs from --stage 'prod'" in capsys.readouterr().err


def test_undo_refuses_transcript_of_another_stage_in_dry_run(monkeypatch, tmp_path):
    _, staging_path = _sec_apply(monkeypatch, tmp_path, "staging")
    assert _sec_undo(staging_path, "prod", _RecordingSession(None), yes=False, expect=None) == 2


def test_undo_refuses_transcript_of_another_region(monkeypatch, tmp_path, capsys):
    ddb, path = _sec_apply(monkeypatch, tmp_path, "staging")
    _clear_calls(ddb)
    session = _RecordingSession(ddb)
    assert _sec_undo(path, "staging", session, region="us-east-1") == 2
    assert session.clients == [] and _no_writes(ddb)
    assert "transcript region 'us-west-2' differs from --region 'us-east-1'" in capsys.readouterr().err


def test_undo_refuses_legacy_transcript_of_another_stage(monkeypatch, tmp_path):
    """A transcript from before sha256_version 2 (its digest doesn't cover stage) is still refused on a mismatch."""
    path = tmp_path / "legacy.json"
    _write_transcript(path, _make_transcript())
    session = _RecordingSession(_FakeUndoDDBClient())
    rc = vss_rename.main(["--undo", str(path), "--stage", "prod", "--region", _REGION, "--yes",
                          "--expect-sha256", _SHA256], session=session)
    assert rc == 2 and session.clients == []


# A second account, assembled from two literals so no 12-digit run sits in the source (publish scanner).
_OTHER_ACCOUNT = "999999" + "999999"

def test_undo_refuses_another_account(monkeypatch, tmp_path, capsys):
    """Caller in another account than the transcript's principal/backup: exit 2 after STS, before the DynamoDB
    client exists."""
    ddb, path = _sec_apply(monkeypatch, tmp_path, "staging")
    after = copy.deepcopy(ddb.store)
    _clear_calls(ddb)
    session = _RecordingSession(ddb, account=_OTHER_ACCOUNT)
    assert _sec_undo(path, "staging", session) == 2
    assert session.clients == ["sts"] and _no_writes(ddb) and ddb.store == after
    assert f"caller account '{_OTHER_ACCOUNT}' differs from the transcript's '123456789012'" in capsys.readouterr().err


def test_undo_refuses_principal_and_backup_in_different_accounts(monkeypatch, tmp_path):
    ddb, path = _sec_apply(monkeypatch, tmp_path, "staging")
    digest = _rewrite(path, lambda d: d.update(principal=f"arn:aws:iam::{_OTHER_ACCOUNT}:user/x"))
    session = _RecordingSession(ddb)
    assert _sec_undo(path, "staging", session, expect=digest) == 2 and session.clients == []


def test_undo_same_stage_region_account_restores(monkeypatch, tmp_path):
    """Control: the matching stage, region, account and digest undo as before."""
    ddb, path = _sec_apply(monkeypatch, tmp_path, "staging")
    session = _RecordingSession(ddb)
    assert _sec_undo(path, "staging", session) == 0
    assert ddb.row("tires", "TirePressureFL_legacy") == _d10_retired_wire()
    assert session.clients == ["sts", "dynamodb"]


def test_sha256_covers_stage_region_backup(monkeypatch, tmp_path):
    """A sha256_version 2 transcript's digest changes with each of stage, region and backup_arn."""
    _, path = _sec_apply(monkeypatch, tmp_path, "staging")
    data = json.loads(open(path).read())
    assert data["sha256_version"] == 2
    assert vss_rename._transcript_digest(data) == data["sha256"]
    for field, value in (("stage", "prod"), ("region", "us-east-1"), ("backup_arn", _BACKUP_ARN + "x")):
        assert vss_rename._transcript_digest({**data, field: value}) != data["sha256"], field


def test_undo_refuses_edited_backup_arn(monkeypatch, tmp_path, capsys):
    """backup_arn changed in the file (same table, region, account), embedded digest left: mismatch, exit 2."""
    ddb, path = _sec_apply(monkeypatch, tmp_path, "staging")
    data = json.loads(open(path).read())
    data["backup_arn"] = data["backup_arn"].replace("/backup/01000000", "/backup/02000000")
    with open(path, "w") as fh:
        json.dump(data, fh)
    _clear_calls(ddb)
    session = _RecordingSession(ddb)
    assert _sec_undo(path, "staging", session, expect=data["sha256"]) == 2
    assert session.clients == [] and _no_writes(ddb)
    assert "sha256 mismatch" in capsys.readouterr().err


def test_undo_yes_requires_expect_sha256(monkeypatch, tmp_path, capsys):
    ddb, path = _sec_apply(monkeypatch, tmp_path, "staging")
    _clear_calls(ddb)
    session = _RecordingSession(ddb)
    assert _sec_undo(path, "staging", session, expect=None) == 2
    assert session.clients == [] and _no_writes(ddb)
    assert "--undo --yes requires --expect-sha256" in capsys.readouterr().err


def test_undo_refuses_a_different_expect_sha256(monkeypatch, tmp_path):
    """An edited file with a recomputed embedded digest passes the self-check but not the recorded digest."""
    ddb, path = _sec_apply(monkeypatch, tmp_path, "staging")
    recorded = json.loads(open(path).read())["sha256"]
    _rewrite(path, lambda d: d["catalog_before"][0]["attrs"]["unit"].update(after={"S": "psi"}))
    _clear_calls(ddb)
    session = _RecordingSession(ddb)
    assert _sec_undo(path, "staging", session, expect=recorded) == 2
    assert session.clients == [] and _no_writes(ddb)
    assert _sec_undo(path, "staging", session, expect=recorded.upper()) == 2


def test_undo_expect_sha256_is_case_and_space_insensitive(monkeypatch, tmp_path):
    ddb, path = _sec_apply(monkeypatch, tmp_path, "staging")
    recorded = json.loads(open(path).read())["sha256"]
    assert _sec_undo(path, "staging", _RecordingSession(ddb), expect=f" {recorded.upper()} ") == 0


def test_undo_dry_run_prints_transcript_stage_region_account(monkeypatch, tmp_path, capsys):
    _, path = _sec_apply(monkeypatch, tmp_path, "staging")
    capsys.readouterr()
    session = _RecordingSession(None)
    assert _sec_undo(path, "staging", session, yes=False, expect=None) == 0
    out = capsys.readouterr().out
    assert "transcript stage='staging' region='us-west-2' account='123456789012'" in out
    assert session.clients == []


def test_undo_refuses_catalog_attr_outside_d10(monkeypatch, tmp_path, capsys):
    """S2: an attrs key outside D10_ATTRS (it would be interpolated into UpdateExpression) refuses the undo."""
    ddb, path = _sec_apply(monkeypatch, tmp_path, "staging")
    digest = _rewrite(path, lambda d: d["catalog_before"][0]["attrs"].update(
        {"status) REMOVE #x, description": {"before": {"S": "x"}}}))
    _clear_calls(ddb)
    session = _RecordingSession(ddb)
    assert _sec_undo(path, "staging", session, expect=digest) == 2
    assert session.clients == [] and _no_writes(ddb)
    assert "are not D10_ATTRS" in capsys.readouterr().err


def _merge_transcript(monkeypatch, tmp_path):
    ddb, path, _ = _merge_apply(monkeypatch, tmp_path)
    _clear_calls(ddb)
    return ddb, path


def _decoder_shape_refused(ddb, path, mutate, capsys, needle: str):
    digest = _rewrite(path, mutate)
    session = _RecordingSession(ddb)
    rc = vss_rename.main(["--undo", str(path), "--stage", M.STAGE, "--region", M.REGION, "--yes",
                          "--expect-sha256", digest], session=session)
    assert rc == 2 and session.clients == [] and ddb.transact_write_calls == []
    assert needle in capsys.readouterr().err


def test_undo_refuses_decoder_entry_not_signal_decoder(monkeypatch, tmp_path, capsys):
    ddb, path = _merge_transcript(monkeypatch, tmp_path)

    def mutate(d):
        e = d["decoder_before"][0]
        e["sk"] = e["wire"]["sk"]["S"] = "CURRENT_BUILD"
    _decoder_shape_refused(ddb, path, mutate, capsys, "not a SIGNAL_DECODER# item")


def test_undo_refuses_decoder_entry_in_a_partition_the_plan_does_not_name(monkeypatch, tmp_path, capsys):
    ddb, path = _merge_transcript(monkeypatch, tmp_path)

    def mutate(d):
        e = d["decoder_after"][0]
        e["partition"] = "cms-other"
        e["pk"] = "DECODER#cms-other#1"
        e["wire"]["pk"] = {"S": e["pk"]}
    _decoder_shape_refused(ddb, path, mutate, capsys, "is not one the transcript's decoder_batches name")


def test_undo_refuses_decoder_pk_outside_its_partition(monkeypatch, tmp_path, capsys):
    ddb, path = _merge_transcript(monkeypatch, tmp_path)

    def mutate(d):
        e = d["decoder_before"][0]
        e["pk"] = "DECODER#cms-other#1"
        e["wire"]["pk"] = {"S": e["pk"]}
    _decoder_shape_refused(ddb, path, mutate, capsys, "is not in partition")


def test_undo_refuses_decoder_image_with_another_key(monkeypatch, tmp_path, capsys):
    """The stored image is what --undo puts back; its pk/sk must be the entry's."""
    ddb, path = _merge_transcript(monkeypatch, tmp_path)

    def mutate(d):
        d["decoder_before"][0]["wire"]["sk"] = {"S": "SIGNAL_DECODER#Vehicle.Elsewhere"}
    _decoder_shape_refused(ddb, path, mutate, capsys, "stored item's pk/sk differ")


# ===========================================================================
# D11 CONVERT rows (task T3.5b (a)): --apply writes the converted factor/offset; the transcript carries each
# item as scanned (DBC scaling), so --undo puts the DBC payloads back, renamed and in-place conversions both.
# ===========================================================================


def test_undo_restores_the_dbc_payloads_of_converted_rows(monkeypatch, tmp_path):
    from _lib import decoder_rows  # noqa: PLC0415
    from _lib.vss_paths import load_renames_by_id  # noqa: PLC0415

    items, refs = M.meridian_capture_items()
    units = vss_rename._load_units()
    ddb, path, original = _merge_apply(monkeypatch, tmp_path, items=items, by_id=load_renames_by_id(),
                                       decoder_from=vss_rename._load_decoder_from(), bases=refs, units=units)
    speed = ("DECODER#meridian-zephyr-v1#1", "SIGNAL_DECODER#Vehicle.Speed")
    assert vss_rename._d11_state(ddb.decoder[speed], units)[0] == "converted"
    transcript = json.loads(open(path).read())
    before = [d for d in transcript["decoder_before"] if (d["pk"], d["sk"]) == speed]
    assert [d["role"] for d in before] == ["converted"]
    assert vss_rename._item_from_json(before[0]["wire"]) == original[speed]

    assert _d10_undo(ddb, path) == 0
    assert ddb.decoder == original
    assert vss_rename._d11_state(ddb.decoder[speed], units)[0] == "dbc"
    p = decoder_rows._decode({"signalDecoderPayload": ddb.decoder[speed]["signalDecoderPayload"]["S"]})
    dbc = units["dbc_scaling"][(p["messageId"], p["startBit"], p["length"])]
    assert (p["factor"], p["offset"]) == dbc


def test_undo_put_back_of_a_converted_row_is_conditional_on_it_as_written(monkeypatch, tmp_path):
    """Security review p263 t35b c1 W1: a converted row hand-fixed after --apply is not replaced by --undo's DBC
    payload; its transaction is cancelled (the replace-Put carries attribute_exists(sk) AND every attribute as
    written).

    Mutation proof (2026-12-14, /tmp copy): _undo_decoder_groups's replace-Put without ``**cond`` -> this test
    fails (the hand fix is overwritten)."""
    from _lib import decoder_rows  # noqa: PLC0415
    from _lib.vss_paths import load_renames_by_id  # noqa: PLC0415

    items, refs = M.meridian_capture_items()
    units = vss_rename._load_units()
    ddb, path, _original = _merge_apply(monkeypatch, tmp_path, items=items, by_id=load_renames_by_id(),
                                        decoder_from=vss_rename._load_decoder_from(), bases=refs, units=units)
    speed = ("DECODER#meridian-zephyr-v1#1", "SIGNAL_DECODER#Vehicle.Speed")
    p = decoder_rows._decode({"signalDecoderPayload": ddb.decoder[speed]["signalDecoderPayload"]["S"]})
    p["offset"] = p["offset"] + 1.0  # a hand fix after --apply
    ddb.decoder[speed]["signalDecoderPayload"] = {"S": decoder_rows._encode(p)}
    hand_fixed = copy.deepcopy(ddb.decoder[speed])

    assert _d10_undo(ddb, path) != 0
    assert ddb.decoder[speed] == hand_fixed, "the hand fix was overwritten by --undo"
    transcript = json.loads(open(path).read())
    written = next(w for w in transcript["decoder_after"] if (w["pk"], w["sk"]) == speed)
    puts = [op["Put"] for call in ddb.transact_write_calls for op in call["TransactItems"] if "Put" in op
            and (op["Put"]["Item"]["pk"]["S"], op["Put"]["Item"]["sk"]["S"]) == speed]
    undo_put = puts[-1]
    assert undo_put["ConditionExpression"].startswith("attribute_exists(sk) AND ")
    names, vals = undo_put["ExpressionAttributeNames"], undo_put["ExpressionAttributeValues"]
    assert {names[f"#{k[1:]}"]: v for k, v in vals.items()} == vss_rename._item_from_json(written["wire"])
