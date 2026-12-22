# SPDX-License-Identifier: Apache-2.0
"""Live-verification-gate tests for retire_model.py.

These tests exist because the Group 4 cycle 1 Critical C1 would not have been
caught by the existing suite. The existing ``_FakeClients`` scaffold replaces
``update_item`` / ``delete_item`` / ``put_item`` with MagicMock side-effects —
the readonly_guard never participates. A real ``boto3.Session`` + a real
``botocore.Stubber`` are the only way to prove that:

* the guard installed in ``main()`` for ``--apply`` admits the three writes
  the phases + undo issue (UpdateItem, DeleteItem, PutItem);
* every other mutation (e.g. BatchWriteItem, CreateTable) is refused;
* the per-phase apply path issues the exact conditional write the spec
  pins.

Each Critical fix carries at least one mutation note stating which single-
line change to the production code would break the property, and which test
would then fail. Run those by hand before closing Group 4 cycle 2.

Mutation checks (do these before flipping Group 4 to [x]):

C1 (``--apply`` can write):
  retire_model._APPLY_WRITE_ALLOWLIST = frozenset()
  → test_apply_allowlist_admits_update_item: pytest.raises(ReadOnlyViolation)
    inside the ``update_item`` call. Original passes; mutant fails.

C2 (per-phase undo):
  Swap :new ↔ :old in _undo_p4's ExpressionAttributeValues.
  → test_undo_p4_sets_status_back_to_active: AssertionError on :new == ACTIVE.

W1 (--skip-vins):
  Change ``if vin in _skip`` to ``if vin in set()``.
  → test_phase_p1_skip_vins_excludes_from_stale_ref_fixes and
    test_phase_p1_skip_vins_excludes_from_moves: AssertionError on skipped list.
"""
from __future__ import annotations

import json
import os
import pathlib
import sys
import types
from unittest.mock import MagicMock, patch

import boto3
import pytest
from botocore.stub import Stubber

_HERE = os.path.dirname(os.path.abspath(__file__))
_SCRIPTS_DIR = os.path.abspath(os.path.join(_HERE, ".."))
_REPO_ROOT = os.path.abspath(os.path.join(_HERE, "..", "..", ".."))
for _p in (_REPO_ROOT, _SCRIPTS_DIR):
    if _p not in sys.path:
        sys.path.insert(0, _p)

import readonly_guard  # noqa: E402
import retire_model  # noqa: E402

REGION = "us-west-2"


# ---------------------------------------------------------------------------
# Reset the readonly_guard (process wrapper + default-session handler) around
# every test. Matches test_retire_model.py's fixture — some tests leave state
# behind.
# ---------------------------------------------------------------------------


def _nuke_guard() -> None:
    readonly_guard._uninstall_process_guard_for_tests()
    if boto3.DEFAULT_SESSION is not None:
        try:
            boto3.DEFAULT_SESSION.events.unregister(
                "before-call.*.*", readonly_guard._handler, unique_id="readonly-guard"
            )
        except Exception:
            pass


@pytest.fixture(autouse=True)
def _reset_guard():
    _nuke_guard()
    yield
    _nuke_guard()


# ---------------------------------------------------------------------------
# C1 fix — allowlist guard admits UpdateItem/DeleteItem/PutItem, refuses else
# ---------------------------------------------------------------------------


def test_apply_allowlist_admits_update_item():
    """Install the --apply allowlist guard (as main() does for --apply), then
    issue a real UpdateItem through a real boto3.Session + Stubber. The call
    must succeed.

    Regression for Group 4 cycle 1 C1: the previous _build_clients called
    readonly_guard.install(session), whose _handler refused every non-read
    on every client of this session. An UpdateItem would raise
    ReadOnlyViolation before Stubber's response could fire.
    """
    readonly_guard.install_allowlist_guard(retire_model._APPLY_WRITE_ALLOWLIST)
    client = boto3.Session(region_name=REGION).client(
        "dynamodb", region_name=REGION, endpoint_url="http://127.0.0.1:1"
    )
    with Stubber(client) as st:
        st.add_response(
            "update_item",
            {},
            {
                "TableName": "cms-test-storage-vehicles",
                "Key": {"vehicleId": {"S": "VIN1"}},
                "UpdateExpression": "SET modelManifestName = :new",
                "ConditionExpression": "modelManifestName = :old",
                "ExpressionAttributeValues": {
                    ":new": {"S": "MERIDIAN-MISTRAL"},
                    ":old": {"S": "CMS-FLEET-MODEL"},
                },
            },
        )
        resp = client.update_item(
            TableName="cms-test-storage-vehicles",
            Key={"vehicleId": {"S": "VIN1"}},
            UpdateExpression="SET modelManifestName = :new",
            ConditionExpression="modelManifestName = :old",
            ExpressionAttributeValues={
                ":new": {"S": "MERIDIAN-MISTRAL"},
                ":old": {"S": "CMS-FLEET-MODEL"},
            },
        )
        # Stubber returned the stubbed response ({}), so the guard admitted
        # the write. The only way we reach here is if the allowlist admitted
        # UpdateItem AND Stubber matched the parameters. That's the property
        # under test.
        assert resp is not None


def test_apply_allowlist_admits_delete_item():
    """P6 issues a conditional DeleteItem — must be admitted."""
    readonly_guard.install_allowlist_guard(retire_model._APPLY_WRITE_ALLOWLIST)
    client = boto3.Session(region_name=REGION).client(
        "dynamodb", region_name=REGION, endpoint_url="http://127.0.0.1:1"
    )
    with Stubber(client) as st:
        st.add_response(
            "delete_item",
            {},
            {
                "TableName": "cms-test-decoder-manifest",
                "Key": {"pk": {"S": "DECODER#cms-fleet-v3#1"},
                        "sk": {"S": "CURRENT_BUILD"}},
                "ConditionExpression": "syncId = :sid",
                "ExpressionAttributeValues": {":sid": {"S": "cms-fleet-v3@abc"}},
            },
        )
        client.delete_item(
            TableName="cms-test-decoder-manifest",
            Key={"pk": {"S": "DECODER#cms-fleet-v3#1"},
                 "sk": {"S": "CURRENT_BUILD"}},
            ConditionExpression="syncId = :sid",
            ExpressionAttributeValues={":sid": {"S": "cms-fleet-v3@abc"}},
        )


def test_apply_allowlist_admits_put_item():
    """P6 undo issues a PutItem restoring the deleted pointer."""
    readonly_guard.install_allowlist_guard(retire_model._APPLY_WRITE_ALLOWLIST)
    client = boto3.Session(region_name=REGION).client(
        "dynamodb", region_name=REGION, endpoint_url="http://127.0.0.1:1"
    )
    with Stubber(client) as st:
        st.add_response(
            "put_item",
            {},
            {
                "TableName": "cms-test-decoder-manifest",
                "Item": {"pk": {"S": "DECODER#cms-fleet-v3#1"},
                         "sk": {"S": "CURRENT_BUILD"},
                         "syncId": {"S": "cms-fleet-v3@abc"}},
                "ConditionExpression": "attribute_not_exists(pk) AND attribute_not_exists(sk)",
            },
        )
        client.put_item(
            TableName="cms-test-decoder-manifest",
            Item={"pk": {"S": "DECODER#cms-fleet-v3#1"},
                  "sk": {"S": "CURRENT_BUILD"},
                  "syncId": {"S": "cms-fleet-v3@abc"}},
            ConditionExpression="attribute_not_exists(pk) AND attribute_not_exists(sk)",
        )


def test_apply_allowlist_refuses_batch_write_item():
    """Every mutation outside the allowlist raises ReadOnlyViolation.
    BatchWriteItem would be the natural mistake for a performance-minded
    engineer moving many cars — the phases don't use it, so the guard
    refuses it unconditionally.
    """
    readonly_guard.install_allowlist_guard(retire_model._APPLY_WRITE_ALLOWLIST)
    client = boto3.Session(region_name=REGION).client(
        "dynamodb", region_name=REGION, endpoint_url="http://127.0.0.1:1"
    )
    with pytest.raises(readonly_guard.ReadOnlyViolation) as excinfo:
        client.batch_write_item(
            RequestItems={
                "cms-test-storage-vehicles": [
                    {"PutRequest": {"Item": {"vehicleId": {"S": "VIN1"}}}}
                ]
            }
        )
    assert "BatchWriteItem" in str(excinfo.value)
    assert "apply guard refused" in str(excinfo.value)


def test_apply_allowlist_refuses_create_table():
    """A CreateTable call would break the production DB; must be refused."""
    readonly_guard.install_allowlist_guard(retire_model._APPLY_WRITE_ALLOWLIST)
    client = boto3.Session(region_name=REGION).client(
        "dynamodb", region_name=REGION, endpoint_url="http://127.0.0.1:1"
    )
    with pytest.raises(readonly_guard.ReadOnlyViolation):
        client.create_table(
            TableName="cms-test-new-table",
            KeySchema=[{"AttributeName": "id", "KeyType": "HASH"}],
            AttributeDefinitions=[{"AttributeName": "id", "AttributeType": "S"}],
            BillingMode="PAY_PER_REQUEST",
        )


def test_build_clients_installs_no_guard_in_apply():
    """_build_clients is a pure constructor now — it must install no
    session-level readonly_guard. If a regression re-adds
    ``readonly_guard.install(session)`` back into _build_clients, writes
    through the built session's clients will raise ReadOnlyViolation with
    the "dry run refused ..." message even under the allowlist guard,
    because the session's ``before-call.*.*`` handler fires inside the
    allowlist-wrapped ``_make_api_call``'s delegate.

    Test flow:
      1. Install the allowlist guard (as main() does for --apply).
      2. Call _build_clients (as main() does next).
      3. Take the built vehicles Table's underlying client, Stub it, and
         issue an UpdateItem through the Table.
      4. If _build_clients installs no session handler: the UpdateItem
         is admitted by the allowlist, passes through to Stubber, returns.
      5. If _build_clients had installed install(session): the session's
         handler raises ReadOnlyViolation("dry run refused ...") inside
         the allowlist delegate, before Stubber can respond.

    Review cycle 2 S1/S4: previous version of this test unregistered the
    readonly-guard handler before probing, which erased the very regression
    surface the test promised to pin. Replaced with a direct probe through
    clients["vehicles"] that does not touch session.events.
    """
    readonly_guard.install_allowlist_guard(retire_model._APPLY_WRITE_ALLOWLIST)
    clients = retire_model._build_clients("test", REGION)
    # Share the Table's underlying client with Stubber. The Table built by
    # _build_clients shares its resource's client; we don't rebuild it.
    vehicles_client = clients["vehicles"].meta.client
    stubber = Stubber(vehicles_client)
    stubber.add_response(
        "update_item",
        {},
        {
            "TableName": "cms-test-storage-vehicles",
            "Key": {"vehicleId": "VIN1"},
            "UpdateExpression": "SET modelManifestName = :new",
            "ExpressionAttributeValues": {":new": "MERIDIAN-MISTRAL"},
        },
    )
    with stubber:
        # If a regression had re-added install(session) into _build_clients,
        # this call would raise ReadOnlyViolation("dry run refused ...")
        # before Stubber could match. The property under test is: no raise.
        resp = clients["vehicles"].update_item(
            Key={"vehicleId": "VIN1"},
            UpdateExpression="SET modelManifestName = :new",
            ExpressionAttributeValues={":new": "MERIDIAN-MISTRAL"},
        )
    assert resp is not None


def test_main_apply_installs_allowlist_guard_before_clients():
    """main() --apply must install the process-wide allowlist guard BEFORE
    _build_clients runs. Verified by recording the guard state at the time
    _build_clients is called.
    """
    captured: dict = {"wrapped": None}

    def _snapshot_build_clients(stage: str, region: str):
        import botocore.client
        captured["wrapped"] = getattr(
            botocore.client.BaseClient._make_api_call, "_cms_readonly_guard", False
        )
        return {}

    # main() will go on to call undo_from_before_image("/dev/null"), which
    # raises JSONDecodeError once it reads the empty file. That's fine — the
    # snapshot is taken before the dispatch to undo, so we assert the
    # snapshot regardless.
    with patch.object(retire_model, "_build_clients", side_effect=_snapshot_build_clients):
        try:
            retire_model.main(["--undo", "/dev/null", "--apply", "--stage", "test"])
        except json.JSONDecodeError:
            pass
    assert captured["wrapped"] is True


def test_main_check_installs_process_guard_before_clients():
    """main() without --apply installs the full read-only process guard."""
    captured: dict = {"wrapped": None}

    def _snapshot_build_clients(stage: str, region: str):
        import botocore.client
        captured["wrapped"] = getattr(
            botocore.client.BaseClient._make_api_call, "_cms_readonly_guard", False
        )
        return {}

    with patch.object(retire_model, "_build_clients", side_effect=_snapshot_build_clients):
        try:
            retire_model.main(["--undo", "/dev/null", "--stage", "test"])
        except json.JSONDecodeError:
            pass
    assert captured["wrapped"] is True


# ---------------------------------------------------------------------------
# C2 fix — per-phase undo through real Stubbed clients
# ---------------------------------------------------------------------------


def _build_stubbed_clients_dict(service_table_pairs):
    """Build a clients dict whose DDB tables are backed by the same Stubber-
    wrapped client. Returns (clients_dict, stubber, dynamodb_client).

    service_table_pairs: list of logical names in the retire_model clients dict
    ("vehicles", "campaigns", etc.) — each maps to a DynamoDB.Table built
    off the same resource.
    """
    session = boto3.Session(region_name=REGION)
    client = session.client(
        "dynamodb", region_name=REGION, endpoint_url="http://127.0.0.1:1"
    )
    stubber = Stubber(client)
    resource = session.resource(
        "dynamodb", region_name=REGION, endpoint_url="http://127.0.0.1:1"
    )
    # Share the stubbed client under the resource so all table ops go through it.
    resource.meta.client = client

    clients = {"session": session, "ddb": resource, "logs": session.client("logs")}
    for logical, table_name in service_table_pairs.items():
        clients[logical] = resource.Table(table_name)
    clients["_stage"] = "test"
    return clients, stubber, client


def test_undo_p2_sets_decoder_manifest_id_back(tmp_path):
    """P2's forward write REMOVED decoderManifestId; undo SETs it back,
    conditioned on attribute_not_exists (no one has re-set it).

    Mutation: swap "SET decoderManifestId = :old" to "REMOVE decoderManifestId"
    in _undo_p2 — this test's stub expectation on UpdateExpression fails.
    """
    before = tmp_path / "P2-CMS-FLEET-MODEL-before.json"
    before.write_text(json.dumps({
        "phase": "P2",
        "touched_before": [
            {"key": {"campaignId": "cms-fleet-gps-10s-VINX"},
             "decoderManifestId": "cms-fleet-v3", "state": "RUNNING"},
        ],
        "retired_refs": ["cms-fleet-v3"],
    }))
    readonly_guard.install_allowlist_guard(retire_model._APPLY_WRITE_ALLOWLIST)
    clients, stubber, _ = _build_stubbed_clients_dict({
        "campaigns": "cms-test-campaigns",
    })
    stubber.add_response(
        "update_item",
        {},
        {
            "TableName": "cms-test-campaigns",
            "Key": {"campaignId": "cms-fleet-gps-10s-VINX"},
            "UpdateExpression": "SET decoderManifestId = :old",
            "ConditionExpression": "attribute_not_exists(decoderManifestId)",
            "ExpressionAttributeValues": {":old": "cms-fleet-v3"},
        },
    )
    with stubber:
        result = retire_model.undo_from_before_image(clients, str(before), apply=True)
    assert result["phase"] == "P2"
    assert result["restored"] == 1


def test_undo_p3_restores_applicable_models(tmp_path):
    before = tmp_path / "P3-CMS-FLEET-MODEL-before.json"
    before.write_text(json.dumps({
        "phase": "P3",
        "touched_before": [
            {"key": {"event_id": "maintenance.x"},
             "applicableModels": ["MISTRAL"],
             "applicableModelsUpdatedAt": "2026-01-01T00:00:00Z",
             "has_am": True, "has_at": True},
        ],
    }))
    readonly_guard.install_allowlist_guard(retire_model._APPLY_WRITE_ALLOWLIST)
    clients, stubber, _ = _build_stubbed_clients_dict({
        "event_catalog": "cms-test-event-catalog",
    })
    stubber.add_response(
        "update_item",
        {},
        {
            "TableName": "cms-test-event-catalog",
            "Key": {"event_id": "maintenance.x"},
            "UpdateExpression": "SET applicableModels = :am, applicableModelsUpdatedAt = :at",
            "ConditionExpression": (
                "attribute_not_exists(applicableModels) AND "
                "attribute_not_exists(applicableModelsUpdatedAt)"
            ),
            "ExpressionAttributeValues": {
                ":am": ["MISTRAL"],
                ":at": "2026-01-01T00:00:00Z",
            },
        },
    )
    with stubber:
        result = retire_model.undo_from_before_image(clients, str(before), apply=True)
    assert result["restored"] == 1


def test_undo_p4_sets_status_back_to_active(tmp_path):
    """P4 set status ACTIVE → RETIRED; undo must set it back to ACTIVE.

    Mutation: swap :new ↔ :old in _undo_p4 so undo writes status=RETIRED
    conditioned on status=ACTIVE. This test's stub fails because the
    expected UpdateItem parameters don't match.
    """
    before = tmp_path / "P4-CMS-FLEET-MODEL-before.json"
    before.write_text(json.dumps({
        "phase": "P4",
        "touched_before": [
            {"pk": "MODEL#CMS-FLEET-MODEL", "sk": "MODEL#CMS-FLEET-MODEL",
             "status": "ACTIVE", "modelManifestVersion": "1"},
        ],
    }))
    readonly_guard.install_allowlist_guard(retire_model._APPLY_WRITE_ALLOWLIST)
    clients, stubber, _ = _build_stubbed_clients_dict({
        "model_manifest": "cms-test-model-manifest",
    })
    stubber.add_response(
        "update_item",
        {},
        {
            "TableName": "cms-test-model-manifest",
            "Key": {"pk": "MODEL#CMS-FLEET-MODEL",
                    "sk": "MODEL#CMS-FLEET-MODEL"},
            "UpdateExpression": "SET #st = :new",
            "ConditionExpression": "#st = :old",
            "ExpressionAttributeNames": {"#st": "status"},
            "ExpressionAttributeValues": {":new": "ACTIVE", ":old": "RETIRED"},
        },
    )
    with stubber:
        result = retire_model.undo_from_before_image(clients, str(before), apply=True)
    assert result["restored"] == 1


def test_undo_p5_sets_status_back(tmp_path):
    before = tmp_path / "P5-CMS-FLEET-MODEL-before.json"
    before.write_text(json.dumps({
        "phase": "P5",
        "touched_before": [
            {"ref": "cms-fleet-v3", "present": True, "status": "ACTIVE"},
        ],
    }))
    readonly_guard.install_allowlist_guard(retire_model._APPLY_WRITE_ALLOWLIST)
    clients, stubber, _ = _build_stubbed_clients_dict({
        "decoder_manifest": "cms-test-decoder-manifest",
    })
    stubber.add_response(
        "update_item",
        {},
        {
            "TableName": "cms-test-decoder-manifest",
            "Key": {"pk": "DECODER#cms-fleet-v3#1", "sk": "DECODER#cms-fleet-v3"},
            "UpdateExpression": "SET #st = :new",
            "ConditionExpression": "#st = :cur",
            "ExpressionAttributeNames": {"#st": "status"},
            "ExpressionAttributeValues": {":new": "ACTIVE", ":cur": "RETIRED"},
        },
    )
    with stubber:
        result = retire_model.undo_from_before_image(clients, str(before), apply=True)
    assert result["restored"] == 1


def test_undo_p5_removes_status_when_old_was_absent(tmp_path):
    """A record whose status was absent before P5 → undo REMOVEs it."""
    before = tmp_path / "P5-CMS-FLEET-MODEL-before.json"
    before.write_text(json.dumps({
        "phase": "P5",
        "touched_before": [
            {"ref": "cms-fleet-v4", "present": True, "status": None},
        ],
    }))
    readonly_guard.install_allowlist_guard(retire_model._APPLY_WRITE_ALLOWLIST)
    clients, stubber, _ = _build_stubbed_clients_dict({
        "decoder_manifest": "cms-test-decoder-manifest",
    })
    stubber.add_response(
        "update_item",
        {},
        {
            "TableName": "cms-test-decoder-manifest",
            "Key": {"pk": "DECODER#cms-fleet-v4#1", "sk": "DECODER#cms-fleet-v4"},
            "UpdateExpression": "REMOVE #st",
            "ConditionExpression": "#st = :cur",
            "ExpressionAttributeNames": {"#st": "status"},
            "ExpressionAttributeValues": {":cur": "RETIRED"},
        },
    )
    with stubber:
        result = retire_model.undo_from_before_image(clients, str(before), apply=True)
    assert result["restored"] == 1


def test_undo_p6_puts_pointer_back(tmp_path):
    """P6 deleted the CURRENT_BUILD pointer; undo PUT s the saved item back."""
    before = tmp_path / "P6-CMS-FLEET-MODEL-before.json"
    before.write_text(json.dumps({
        "phase": "P6",
        "touched_before": [
            {"ref": "cms-fleet-v3", "pk": "DECODER#cms-fleet-v3#1", "sk": "CURRENT_BUILD",
             "item": {"pk": "DECODER#cms-fleet-v3#1", "sk": "CURRENT_BUILD",
                      "syncId": "cms-fleet-v3@abc", "s3Key": "snap.bin"}},
        ],
    }))
    readonly_guard.install_allowlist_guard(retire_model._APPLY_WRITE_ALLOWLIST)
    clients, stubber, _ = _build_stubbed_clients_dict({
        "decoder_manifest": "cms-test-decoder-manifest",
    })
    stubber.add_response(
        "put_item",
        {},
        {
            "TableName": "cms-test-decoder-manifest",
            "Item": {"pk": "DECODER#cms-fleet-v3#1",
                     "sk": "CURRENT_BUILD",
                     "syncId": "cms-fleet-v3@abc",
                     "s3Key": "snap.bin"},
            "ConditionExpression": "attribute_not_exists(pk) AND attribute_not_exists(sk)",
        },
    )
    with stubber:
        result = retire_model.undo_from_before_image(clients, str(before), apply=True)
    assert result["restored"] == 1


def test_undo_p1_restores_stale_ref_fix(tmp_path):
    """P1's stale_ref_fixes_before entries carry the car's modelManifestName
    (W3 fix). Undo SETs the old ref back, conditioned on the car still naming
    that model.
    """
    before = tmp_path / "P1-CMS-FLEET-MODEL-before.json"
    before.write_text(json.dumps({
        "phase": "P1",
        "moved_before": [],
        "stale_ref_fixes_before": [
            {"vin": "MRDN0000002000004", "decoderManifestRef": "cms-fleet-v3",
             "modelManifestName": "MERIDIAN-AZIMUTH"},
        ],
    }))
    readonly_guard.install_allowlist_guard(retire_model._APPLY_WRITE_ALLOWLIST)
    clients, stubber, _ = _build_stubbed_clients_dict({
        "vehicles": "cms-test-storage-vehicles",
    })
    stubber.add_response(
        "update_item",
        {},
        {
            "TableName": "cms-test-storage-vehicles",
            "Key": {"vehicleId": "MRDN0000002000004"},
            "UpdateExpression": "SET decoderManifestRef = :oldRef",
            "ConditionExpression": "modelManifestName = :mdl",
            "ExpressionAttributeValues": {
                ":oldRef": "cms-fleet-v3",
                ":mdl": "MERIDIAN-AZIMUTH",
            },
        },
    )
    with stubber:
        result = retire_model.undo_from_before_image(clients, str(before), apply=True)
    assert result["restored"] == 1


def test_undo_refuses_unknown_phase(tmp_path):
    """A before-image whose payload has no ``phase`` field AND whose filename
    doesn't start with P<N>- raises RetireError — fail-closed rather than
    silently writing nothing (the pre-fix behaviour for P2-P6)."""
    bad = tmp_path / "mystery-before.json"
    bad.write_text(json.dumps({"moved_before": []}))
    with pytest.raises(retire_model.RetireError, match="cannot determine phase"):
        retire_model.undo_from_before_image({}, str(bad), apply=True)


def test_undo_infers_phase_from_filename_when_payload_lacks_it(tmp_path):
    """Backward compat: before-images written before the ``phase`` field was
    added still work when the filename starts with ``P<N>-``.
    """
    # Build a MagicMock-backed clients dict for this backward-compat test.
    mock_clients = {
        "vehicles": MagicMock(),
    }
    before = tmp_path / "P1-CMS-FLEET-MODEL-before.json"
    before.write_text(json.dumps({
        "moved_before": [{"vehicleId": "VIN1", "modelManifestName": "CMS-FLEET-MODEL"}],
    }))
    # No allowlist guard installed — we're just checking the dispatch works.
    result = retire_model.undo_from_before_image(mock_clients, str(before), apply=True)
    assert result["phase"] == "P1"
    assert mock_clients["vehicles"].update_item.call_count == 1


# ---------------------------------------------------------------------------
# W1 — --skip-vins exclusion
# ---------------------------------------------------------------------------


def _make_fake_clients_for_p1_skip():
    """Build a minimal _FakeClients-style dict for phase_p1 skip tests.
    Reuses the per-table MagicMock pattern from test_retire_model.py.
    """
    tables = {
        "cms-test-storage-vehicles": MagicMock(),
        "cms-test-model-manifest": MagicMock(),
        "cms-test-decoder-manifest": MagicMock(),
        "cms-test-campaigns": MagicMock(),
        "cms-test-event-catalog": MagicMock(),
        "cms-test-vehicle-campaign-status": MagicMock(),
        "cms-test-signal-catalog": MagicMock(),
    }
    return tables


def _load_signal_catalog_rows():
    """Minimal signal catalog for the move-guard evaluate() call."""
    # Mirror the shape from test_retire_model.py's _signal_catalog_rows.
    return [
        {"signal_id": 45, "signal_group": "safety"},
        {"signal_id": 66, "signal_group": "safety"},
        {"signal_id": 248, "signal_group": "powertrain"},
        {"signal_id": 269, "signal_group": "ev_charging"},
    ]


def test_phase_p1_skip_vins_excludes_from_stale_ref_fixes(tmp_path):
    """A VIN listed in --skip-vins must NOT appear in stale_ref_fixes.

    Mutation: replace the stale-ref skip check with ``if vin in set():`` and
    confirm this assertion fails.
    """
    tables = _make_fake_clients_for_p1_skip()
    # Models
    tables["cms-test-model-manifest"].scan.return_value = {"Items": [
        {"pk": "MODEL#CMS-FLEET-MODEL", "sk": "MODEL#CMS-FLEET-MODEL",
         "status": "ACTIVE", "decoderManifestRef": "cms-fleet-v3",
         "modelManifestVersion": "1"},
        {"pk": "MODEL#MERIDIAN-AZIMUTH", "sk": "MODEL#MERIDIAN-AZIMUTH",
         "status": "ACTIVE", "decoderManifestRef": "meridian-azimuth-v1",
         "modelManifestVersion": "1", "powertrain": "HYBRID"},
    ]}
    # Decoder CURRENT_BUILD pointers
    tables["cms-test-decoder-manifest"].scan.return_value = {
        "Items": [
            {"pk": "DECODER#cms-fleet-v3#1", "sk": "CURRENT_BUILD",
             "syncId": "cms-fleet-v3@abc", "s3Key": "snap1.bin"},
            {"pk": "DECODER#meridian-azimuth-v1#1", "sk": "CURRENT_BUILD",
             "syncId": "meridian-azimuth-v1@def", "s3Key": "snap2.bin"},
        ],
    }
    # Vehicles: one soak car on another model with a stale ref
    tables["cms-test-storage-vehicles"].scan.return_value = {"Items": [
        {"vehicleId": "MRDN0000000000009", "modelManifestName": "MERIDIAN-AZIMUTH",
         "decoderManifestRef": "cms-fleet-v3",
         "dataSource": "vehicle-telemetry", "fuelType": "hybrid"},
    ]}
    tables["cms-test-signal-catalog"].scan.return_value = {"Items": _load_signal_catalog_rows()}
    tables["cms-test-decoder-manifest"].get_item.return_value = {"Item": {"signalIds": set()}}

    clients = {
        "session": None, "ddb": None, "logs": MagicMock(),
        "vehicles": tables["cms-test-storage-vehicles"],
        "model_manifest": tables["cms-test-model-manifest"],
        "decoder_manifest": tables["cms-test-decoder-manifest"],
        "campaigns": tables["cms-test-campaigns"],
        "event_catalog": tables["cms-test-event-catalog"],
        "campaign_status": tables["cms-test-vehicle-campaign-status"],
        "signal_catalog": tables["cms-test-signal-catalog"],
        "_stage": "test",
    }

    args = types.SimpleNamespace(stage="test", region=REGION)
    result = retire_model.phase_p1(
        clients, args, "CMS-FLEET-MODEL",
        mapping={},
        out_dir=str(tmp_path),
        apply=False,
        skip_vins={"MRDN0000000000009"},
    )
    # The soak car must NOT be in stale_ref_fixes
    assert all(f["vin"] != "MRDN0000000000009" for f in result["stale_ref_fixes"]), result
    # It must appear in "skipped" with the stale-ref reason
    skipped_vins = {s["vin"]: s for s in result.get("skipped", [])}
    assert "MRDN0000000000009" in skipped_vins
    assert "stale-ref" in skipped_vins["MRDN0000000000009"]["reason"]


def test_phase_p1_skip_vins_excludes_from_moves(tmp_path):
    """A VIN listed in --skip-vins is also excluded from mapping-driven moves.

    If a mapping accidentally lists the soak VIN, the write must not be built.
    """
    tables = _make_fake_clients_for_p1_skip()
    tables["cms-test-model-manifest"].scan.return_value = {"Items": [
        {"pk": "MODEL#CMS-FLEET-MODEL", "sk": "MODEL#CMS-FLEET-MODEL",
         "status": "ACTIVE", "decoderManifestRef": "cms-fleet-v3",
         "modelManifestVersion": "1"},
        {"pk": "MODEL#MERIDIAN-MISTRAL", "sk": "MODEL#MERIDIAN-MISTRAL",
         "status": "ACTIVE", "decoderManifestRef": "meridian-mistral-v1",
         "modelManifestVersion": "1", "powertrain": "ICE_GASOLINE"},
    ]}
    tables["cms-test-decoder-manifest"].scan.return_value = {"Items": [
        {"pk": "DECODER#cms-fleet-v3#1", "sk": "CURRENT_BUILD",
         "syncId": "cms-fleet-v3@abc", "s3Key": "snap1.bin"},
        {"pk": "DECODER#meridian-mistral-v1#1", "sk": "CURRENT_BUILD",
         "syncId": "meridian-mistral-v1@def", "s3Key": "snap2.bin"},
    ]}
    tables["cms-test-storage-vehicles"].scan.return_value = {"Items": [
        {"vehicleId": "MRDN0000000000009", "modelManifestName": "CMS-FLEET-MODEL",
         "dataSource": "vehicle-telemetry", "fuelType": "gasoline"},
    ]}
    tables["cms-test-signal-catalog"].scan.return_value = {"Items": _load_signal_catalog_rows()}
    tables["cms-test-decoder-manifest"].get_item.return_value = {"Item": {"signalIds": set()}}

    clients = {
        "session": None, "ddb": None, "logs": MagicMock(),
        "vehicles": tables["cms-test-storage-vehicles"],
        "model_manifest": tables["cms-test-model-manifest"],
        "decoder_manifest": tables["cms-test-decoder-manifest"],
        "campaigns": tables["cms-test-campaigns"],
        "event_catalog": tables["cms-test-event-catalog"],
        "campaign_status": tables["cms-test-vehicle-campaign-status"],
        "signal_catalog": tables["cms-test-signal-catalog"],
        "_stage": "test",
    }

    args = types.SimpleNamespace(stage="test", region=REGION)
    result = retire_model.phase_p1(
        clients, args, "CMS-FLEET-MODEL",
        mapping={"MRDN0000000000009": {"modelManifestName": "MERIDIAN-MISTRAL"}},
        out_dir=str(tmp_path),
        apply=False,
        skip_vins={"MRDN0000000000009"},
    )
    # No "moved" entry, no "refused" entry (we didn't get to the mapping lookup)
    assert all(m["vin"] != "MRDN0000000000009" for m in result["moved"])
    skipped_vins = {s["vin"]: s for s in result.get("skipped", [])}
    assert "MRDN0000000000009" in skipped_vins
    assert "moved" in skipped_vins["MRDN0000000000009"]["reason"]
    assert result["write_count"] == 0


def test_phase_p1_skip_vins_no_update_item_under_apply(tmp_path):
    """Under --apply, no update_item call is made for a skipped VIN.

    Mutation: swap the skip check to ``if vin in set():``; phase_p1 then
    enters the mapping path and attempts a write (which would fail under
    the allowlist guard as a non-matching table, but this test asserts the
    update_item mock is NEVER called for the skipped VIN).
    """
    tables = _make_fake_clients_for_p1_skip()
    tables["cms-test-model-manifest"].scan.return_value = {"Items": [
        {"pk": "MODEL#CMS-FLEET-MODEL", "sk": "MODEL#CMS-FLEET-MODEL",
         "status": "ACTIVE", "decoderManifestRef": "cms-fleet-v3",
         "modelManifestVersion": "1"},
        {"pk": "MODEL#MERIDIAN-AZIMUTH", "sk": "MODEL#MERIDIAN-AZIMUTH",
         "status": "ACTIVE", "decoderManifestRef": "meridian-azimuth-v1",
         "modelManifestVersion": "1", "powertrain": "HYBRID"},
    ]}
    tables["cms-test-decoder-manifest"].scan.return_value = {"Items": [
        {"pk": "DECODER#cms-fleet-v3#1", "sk": "CURRENT_BUILD",
         "syncId": "cms-fleet-v3@abc", "s3Key": "snap1.bin"},
        {"pk": "DECODER#meridian-azimuth-v1#1", "sk": "CURRENT_BUILD",
         "syncId": "meridian-azimuth-v1@def", "s3Key": "snap2.bin"},
    ]}
    tables["cms-test-storage-vehicles"].scan.return_value = {"Items": [
        {"vehicleId": "MRDN0000000000009", "modelManifestName": "MERIDIAN-AZIMUTH",
         "decoderManifestRef": "cms-fleet-v3",
         "dataSource": "vehicle-telemetry", "fuelType": "hybrid"},
    ]}
    tables["cms-test-signal-catalog"].scan.return_value = {"Items": _load_signal_catalog_rows()}
    tables["cms-test-decoder-manifest"].get_item.return_value = {"Item": {"signalIds": set()}}

    clients = {
        "session": None, "ddb": None, "logs": MagicMock(),
        "vehicles": tables["cms-test-storage-vehicles"],
        "model_manifest": tables["cms-test-model-manifest"],
        "decoder_manifest": tables["cms-test-decoder-manifest"],
        "campaigns": tables["cms-test-campaigns"],
        "event_catalog": tables["cms-test-event-catalog"],
        "campaign_status": tables["cms-test-vehicle-campaign-status"],
        "signal_catalog": tables["cms-test-signal-catalog"],
        "_stage": "test",
    }

    args = types.SimpleNamespace(stage="test", region=REGION)
    retire_model.phase_p1(
        clients, args, "CMS-FLEET-MODEL",
        mapping={},
        out_dir=str(tmp_path),
        apply=True,
        skip_vins={"MRDN0000000000009"},
    )
    # The vehicles table's update_item must NOT have been called at all —
    # the soak car was excluded from both moved and stale_ref_fixes.
    assert tables["cms-test-storage-vehicles"].update_item.call_count == 0


def test_load_skip_vins_handles_comments_and_blanks(tmp_path):
    """load_skip_vins (alias for load_accepted_vins) accepts the same format."""
    p = tmp_path / "skip.txt"
    p.write_text("# soak car\nMRDN0000000000009\n\n  MRDN0000000000015  # Marcus\n")
    out = retire_model.load_skip_vins(str(p))
    assert out == {"MRDN0000000000009", "MRDN0000000000015"}


def test_load_skip_vins_none_returns_empty():
    assert retire_model.load_skip_vins(None) == set()


# ---------------------------------------------------------------------------
# W3 — P1 stale-ref before-image records modelManifestName
# ---------------------------------------------------------------------------


def test_p1_stale_ref_before_image_includes_model_manifest_name(tmp_path):
    """The stale-ref before-image entries must include ``modelManifestName``
    so --undo can condition its restore on the car still naming that model.
    """
    tables = _make_fake_clients_for_p1_skip()
    tables["cms-test-model-manifest"].scan.return_value = {"Items": [
        {"pk": "MODEL#CMS-FLEET-MODEL", "sk": "MODEL#CMS-FLEET-MODEL",
         "status": "ACTIVE", "decoderManifestRef": "cms-fleet-v3",
         "modelManifestVersion": "1"},
        {"pk": "MODEL#MERIDIAN-AZIMUTH", "sk": "MODEL#MERIDIAN-AZIMUTH",
         "status": "ACTIVE", "decoderManifestRef": "meridian-azimuth-v1",
         "modelManifestVersion": "1", "powertrain": "HYBRID"},
    ]}
    tables["cms-test-decoder-manifest"].scan.return_value = {"Items": [
        {"pk": "DECODER#cms-fleet-v3#1", "sk": "CURRENT_BUILD",
         "syncId": "cms-fleet-v3@abc", "s3Key": "snap1.bin"},
        {"pk": "DECODER#meridian-azimuth-v1#1", "sk": "CURRENT_BUILD",
         "syncId": "meridian-azimuth-v1@def", "s3Key": "snap2.bin"},
    ]}
    tables["cms-test-storage-vehicles"].scan.return_value = {"Items": [
        {"vehicleId": "MRDN0000002000004", "modelManifestName": "MERIDIAN-AZIMUTH",
         "decoderManifestRef": "cms-fleet-v3",
         "dataSource": "vehicle-telemetry", "fuelType": "hybrid"},
    ]}
    tables["cms-test-signal-catalog"].scan.return_value = {"Items": _load_signal_catalog_rows()}
    tables["cms-test-decoder-manifest"].get_item.return_value = {"Item": {"signalIds": set()}}

    clients = {
        "session": None, "ddb": None, "logs": MagicMock(),
        "vehicles": tables["cms-test-storage-vehicles"],
        "model_manifest": tables["cms-test-model-manifest"],
        "decoder_manifest": tables["cms-test-decoder-manifest"],
        "campaigns": tables["cms-test-campaigns"],
        "event_catalog": tables["cms-test-event-catalog"],
        "campaign_status": tables["cms-test-vehicle-campaign-status"],
        "signal_catalog": tables["cms-test-signal-catalog"],
        "_stage": "test",
    }
    args = types.SimpleNamespace(stage="test", region=REGION)
    result = retire_model.phase_p1(
        clients, args, "CMS-FLEET-MODEL", mapping={}, out_dir=str(tmp_path), apply=False,
    )
    bpath = pathlib.Path(result["before_image"])
    payload = json.loads(bpath.read_text())
    assert payload["phase"] == "P1"
    assert len(payload["stale_ref_fixes_before"]) == 1
    entry = payload["stale_ref_fixes_before"][0]
    assert entry["vin"] == "MRDN0000002000004"
    assert entry["decoderManifestRef"] == "cms-fleet-v3"
    assert entry["modelManifestName"] == "MERIDIAN-AZIMUTH"


# ---------------------------------------------------------------------------
# W4 — ReadOnlyViolation message under --apply names the apply guard, not
# "dry run". Already covered implicitly by the apply tests above, but pin it
# explicitly.
# ---------------------------------------------------------------------------


def test_apply_guard_error_message_does_not_say_dry_run():
    """When --apply refuses a mutation, the error message must not say
    'dry run' (that would mislead the operator into thinking they forgot
    --apply)."""
    readonly_guard.install_allowlist_guard(retire_model._APPLY_WRITE_ALLOWLIST)
    client = boto3.Session(region_name=REGION).client(
        "dynamodb", region_name=REGION, endpoint_url="http://127.0.0.1:1"
    )
    with pytest.raises(readonly_guard.ReadOnlyViolation) as excinfo:
        client.batch_write_item(RequestItems={})
    msg = str(excinfo.value)
    assert "dry run" not in msg.lower(), msg
    assert "apply guard" in msg



# ---------------------------------------------------------------------------
# W2 — list 6 log-group lookup errors are recorded and fail-closed
# ---------------------------------------------------------------------------


def _make_check_report_clients(log_filter_side_effect=None):
    """Build a minimal clients dict that exercises check_report down through
    list 6. Uses MagicMock tables; this is NOT a live-verification test of
    the guard — it's a correctness test of fail-closed behaviour."""
    tables = _make_fake_clients_for_p1_skip()
    tables["cms-test-model-manifest"].scan.return_value = {"Items": [
        {"pk": "MODEL#CMS-FLEET-MODEL", "sk": "MODEL#CMS-FLEET-MODEL",
         "status": "ACTIVE", "decoderManifestRef": "cms-fleet-v3",
         "modelManifestVersion": "1"},
    ]}
    tables["cms-test-decoder-manifest"].scan.return_value = {"Items": [
        {"pk": "DECODER#cms-fleet-v3#1", "sk": "CURRENT_BUILD",
         "syncId": "cms-fleet-v3@abc", "s3Key": "snap.bin"},
    ]}
    tables["cms-test-storage-vehicles"].scan.return_value = {"Items": []}
    for k in ("cms-test-campaigns", "cms-test-event-catalog",
              "cms-test-vehicle-campaign-status"):
        tables[k].scan.return_value = {"Items": []}
    logs = MagicMock()
    if log_filter_side_effect is not None:
        logs.filter_log_events.side_effect = log_filter_side_effect
    else:
        logs.filter_log_events.return_value = {"events": []}
    return {
        "session": None, "ddb": None, "logs": logs,
        "vehicles": tables["cms-test-storage-vehicles"],
        "model_manifest": tables["cms-test-model-manifest"],
        "decoder_manifest": tables["cms-test-decoder-manifest"],
        "campaigns": tables["cms-test-campaigns"],
        "event_catalog": tables["cms-test-event-catalog"],
        "campaign_status": tables["cms-test-vehicle-campaign-status"],
        "signal_catalog": tables["cms-test-signal-catalog"],
        "_stage": "test",
    }


def test_check_report_list6_lookup_error_is_recorded_and_fails_closed():
    """When filter_log_events raises (e.g. ResourceNotFoundException because
    the log group name was wrong), the error is recorded in list6_lookup_errors
    and the exit code is 2 (non-empty) — not silently swallowed.

    Regression for Group 4 cycle 1 W2: the previous code's
    ``except Exception: continue`` hid this entire class of failure.
    """
    clients = _make_check_report_clients(
        log_filter_side_effect=Exception("ResourceNotFoundException: log group not found")
    )
    report = retire_model.check_report(clients, "CMS-FLEET-MODEL", accepted_vins=set())
    assert "list6_lookup_errors" in report
    assert len(report["list6_lookup_errors"]) >= 1
    assert "ResourceNotFoundException" in report["list6_lookup_errors"][0]["error"]
    assert report["exit_code"] == 2


def test_check_report_list6_clean_when_no_lookup_error():
    """Baseline: when filter_log_events returns zero events and nothing else
    is dirty, the exit code is 0 and list6_lookup_errors is absent.
    Uses a model name with no row and no cars, so lists 1/3 are empty too."""
    clients = _make_check_report_clients(log_filter_side_effect=None)
    report = retire_model.check_report(clients, "MODEL-NOT-IN-FIXTURE", accepted_vins=set())
    assert report.get("list6_lookup_errors") is None
    # Other lists are all empty per the fixture.
    assert report["exit_code"] == 0



def test_check_report_list6_status_scan_error_is_recorded_and_fails_closed():
    """A failure from ``scan_recent_sync_status`` on the campaign_status
    table is recorded in list6_status_scan_error and drives exit_code=2.
    Symmetric with the log-group fail-closed path (W2). Pins the
    ``or report.get("list6_status_scan_error")`` branch of the non_empty
    check that the W2 fix added alongside the log-group branch.
    """
    tables = _make_fake_clients_for_p1_skip()
    tables["cms-test-model-manifest"].scan.return_value = {"Items": []}
    tables["cms-test-decoder-manifest"].scan.return_value = {"Items": []}
    tables["cms-test-storage-vehicles"].scan.return_value = {"Items": []}
    tables["cms-test-campaigns"].scan.return_value = {"Items": []}
    tables["cms-test-event-catalog"].scan.return_value = {"Items": []}
    # The W2-covered path uses .scan on campaign_status; make it raise.
    tables["cms-test-vehicle-campaign-status"].scan.side_effect = Exception(
        "ResourceNotFoundException: campaign-status table absent"
    )
    logs = MagicMock()
    logs.filter_log_events.return_value = {"events": []}
    clients = {
        "session": None, "ddb": None, "logs": logs,
        "vehicles": tables["cms-test-storage-vehicles"],
        "model_manifest": tables["cms-test-model-manifest"],
        "decoder_manifest": tables["cms-test-decoder-manifest"],
        "campaigns": tables["cms-test-campaigns"],
        "event_catalog": tables["cms-test-event-catalog"],
        "campaign_status": tables["cms-test-vehicle-campaign-status"],
        "signal_catalog": tables["cms-test-signal-catalog"],
        "_stage": "test",
    }
    report = retire_model.check_report(clients, "MODEL-NOT-IN-FIXTURE", accepted_vins=set())
    assert "list6_status_scan_error" in report
    assert "ResourceNotFoundException" in report["list6_status_scan_error"]
    assert report["exit_code"] == 2



# ---------------------------------------------------------------------------
# Security review cycle 1 Warning — P1 moved undo pins ConditionExpression
# ---------------------------------------------------------------------------


def test_undo_p1_moved_pins_condition_expression(tmp_path):
    """P1 moved undo must issue UpdateItem with a ConditionExpression that
    pins idempotency / refuses clobbering a concurrent change.

    Regression for security review cycle 1 Warning: the pre-fix _undo_p1
    built cond_parts but never passed them to update_item — a second --undo
    would silently re-write the already-restored row, and (worse) a legitimate
    concurrent writer who moved the car onwards (e.g. CMS-FLEET-MODEL → MISTRAL
    → SIROCCO) would have their SIROCCO value silently overwritten by undo.

    Mutation: drop the ConditionExpression kwarg forwarding — this test's
    expected_params on 'ConditionExpression' fails to match, Stubber raises
    StubAssertionError inside the restorer's try/except, result['restored']
    stays at 0 and this assertion fails on
    'assert result["restored"] == 1'.
    """
    before = tmp_path / "P1-CMS-FLEET-MODEL-before.json"
    before.write_text(json.dumps({
        "phase": "P1",
        "moved_before": [
            {
                "vehicleId": "MRDN0000002000013",
                "modelManifestName": "CMS-FLEET-MODEL",
                "modelManifestVersion": "1",
                "decoderManifestRef": "cms-fleet-v3",
                "model": "Voyager",
                "name": "Meridian Voyager #001",
            },
        ],
    }))
    readonly_guard.install_allowlist_guard(retire_model._APPLY_WRITE_ALLOWLIST)
    clients, stubber, _ = _build_stubbed_clients_dict({
        "vehicles": "cms-test-storage-vehicles",
    })
    # Expected params: SET every attribute back AND condition on the
    # current value being absent OR different (i.e. not already matching
    # the before-image, which is what the forward P1 would have produced).
    expected_update = (
        "SET #modelManifestName = :modelManifestName, "
        "#modelManifestVersion = :modelManifestVersion, "
        "#decoderManifestRef = :decoderManifestRef, "
        "#model = :model, #name = :name"
    )
    expected_cond = (
        "attribute_not_exists(#modelManifestName) OR #modelManifestName <> :modelManifestName AND "
        "attribute_not_exists(#modelManifestVersion) OR #modelManifestVersion <> :modelManifestVersion AND "
        "attribute_not_exists(#decoderManifestRef) OR #decoderManifestRef <> :decoderManifestRef AND "
        "attribute_not_exists(#model) OR #model <> :model AND "
        "attribute_not_exists(#name) OR #name <> :name"
    )
    stubber.add_response(
        "update_item",
        {},
        {
            "TableName": "cms-test-storage-vehicles",
            "Key": {"vehicleId": "MRDN0000002000013"},
            "UpdateExpression": expected_update,
            "ConditionExpression": expected_cond,
            "ExpressionAttributeNames": {
                "#modelManifestName": "modelManifestName",
                "#modelManifestVersion": "modelManifestVersion",
                "#decoderManifestRef": "decoderManifestRef",
                "#model": "model",
                "#name": "name",
            },
            "ExpressionAttributeValues": {
                ":modelManifestName": "CMS-FLEET-MODEL",
                ":modelManifestVersion": "1",
                ":decoderManifestRef": "cms-fleet-v3",
                ":model": "Voyager",
                ":name": "Meridian Voyager #001",
            },
        },
    )
    with stubber:
        result = retire_model.undo_from_before_image(clients, str(before), apply=True)
    assert result["phase"] == "P1"
    assert result["restored"] == 1


def test_undo_p1_moved_absent_attrs_use_remove_without_condition_from_them(tmp_path):
    """When a before-image records an attribute as None (absent in the
    original row), the undo REMOVEs that attribute. The ConditionExpression
    covers only the SET attributes (we can't condition on 'was absent' and
    it's fine for REMOVE to be idempotent on its own).
    """
    before = tmp_path / "P1-CMS-FLEET-MODEL-before.json"
    before.write_text(json.dumps({
        "phase": "P1",
        "moved_before": [
            {
                "vehicleId": "VIN_ABS",
                "modelManifestName": "CMS-FLEET-MODEL",
                "decoderManifestRef": None,  # was absent
            },
        ],
    }))
    readonly_guard.install_allowlist_guard(retire_model._APPLY_WRITE_ALLOWLIST)
    clients, stubber, _ = _build_stubbed_clients_dict({
        "vehicles": "cms-test-storage-vehicles",
    })
    stubber.add_response(
        "update_item",
        {},
        {
            "TableName": "cms-test-storage-vehicles",
            "Key": {"vehicleId": "VIN_ABS"},
            "UpdateExpression": (
                "SET #modelManifestName = :modelManifestName REMOVE #decoderManifestRef"
            ),
            "ConditionExpression": (
                "attribute_not_exists(#modelManifestName) OR #modelManifestName <> :modelManifestName"
            ),
            "ExpressionAttributeNames": {
                "#modelManifestName": "modelManifestName",
                "#decoderManifestRef": "decoderManifestRef",
            },
            "ExpressionAttributeValues": {":modelManifestName": "CMS-FLEET-MODEL"},
        },
    )
    with stubber:
        result = retire_model.undo_from_before_image(clients, str(before), apply=True)
    assert result["restored"] == 1


def test_undo_p1_moved_refuses_when_row_already_matches_before_image(tmp_path):
    """If a concurrent writer already restored the row (post-forward state
    no longer present), the undo condition should refuse — restored stays 0
    and the operator sees the row in 'skipped'.

    Simulated by having Stubber return ConditionalCheckFailedException.
    """
    before = tmp_path / "P1-CMS-FLEET-MODEL-before.json"
    before.write_text(json.dumps({
        "phase": "P1",
        "moved_before": [
            {
                "vehicleId": "VIN_CONCUR",
                "modelManifestName": "CMS-FLEET-MODEL",
            },
        ],
    }))
    readonly_guard.install_allowlist_guard(retire_model._APPLY_WRITE_ALLOWLIST)
    clients, stubber, _ = _build_stubbed_clients_dict({
        "vehicles": "cms-test-storage-vehicles",
    })
    stubber.add_client_error(
        "update_item",
        service_error_code="ConditionalCheckFailedException",
        service_message="row already matches before-image",
        http_status_code=400,
    )
    with stubber:
        result = retire_model.undo_from_before_image(clients, str(before), apply=True)
    # The condition refused → try/except caught → row lands in skipped
    assert result["restored"] == 0
    assert len(result["skipped"]) == 1
    assert result["skipped"][0]["vin"] == "VIN_CONCUR"
    assert "ConditionalCheckFailed" in result["skipped"][0]["error"]
