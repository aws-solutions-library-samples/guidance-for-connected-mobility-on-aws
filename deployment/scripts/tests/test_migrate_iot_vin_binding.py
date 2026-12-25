"""Tests for migrate_iot_vin_binding.py — T2.2b

Spec: .kiro/specs/2026-10-01-cms-iot-device-policy-vin-binding/tasks.md T2.2b

Cases covered:
  MIG1: Dry-run makes zero IoT write calls (asserted with botocore Stubber).
  MIG2: --apply sets vehicleId attribute, re-attaches EXCLUSIVE_THING, attaches scoped policy.
  MIG3: --apply refuses to start if two things share a vehicleId.
  MIG4: --verify calls verify_vehicle with broad policy in skip_policies; writes JSON.
  MIG5: --cutover detaches broad policy for things with passed=True, verified after apply.
  MIG6: --cutover without --results → non-zero exit (Mutant 1: cutover skips --results check).
  MIG7: --rollback re-attaches broad policy when policy already exists.
  MIG8: --rollback re-creates broad policy from doc file when policy is missing.
  MIG9: --apply is idempotent — no redundant calls when thing already migrated.
  MIG10: --cutover skips things whose verify predates their last apply.

Mutant results:
  Mutant 1 (cutover without results file): caught by MIG6.
  Mutant 2 (dry run issuing a write): caught by MIG1 via Stubber — any unexpected write
    call raises botocore.exceptions.StubResponseError, failing the test.

Style: pytest + botocore.stub.Stubber (MIG1) + unittest.mock (remainder).
No live AWS calls anywhere.
verify_vehicle is stubbed via sys.modules injection (lazy import in cmd_verify).

Run from repo root:
    cd deployment/scripts && python3 -m pytest tests/test_migrate_iot_vin_binding.py -v
"""
from __future__ import annotations

import json
import os
import sys
import tempfile
import time
import types
from collections import namedtuple
from unittest.mock import MagicMock, patch

import boto3
import pytest
from botocore.exceptions import ClientError
from botocore.stub import Stubber

# ── sys.path ──────────────────────────────────────────────────────────────
_SCRIPTS_DIR = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
if _SCRIPTS_DIR not in sys.path:
    sys.path.insert(0, _SCRIPTS_DIR)

import migrate_iot_vin_binding as mig  # noqa: E402

# ── Test constants (synthetic — no real VINs / vehicleIds) ───────────────
_STAGE = "staging"
_REGION = "us-west-2"
_ACCOUNT = "123456789012"

_THING_A = "VIN_TEST_AAAAAAAAA001"
_THING_B = "VIN_TEST_BBBBBBBBB002"
_VID_A = "VEH-TEST-001"
_VID_B = "VEH-TEST-002"
_CERT_A = f"arn:aws:iot:{_REGION}:{_ACCOUNT}:cert/cert-aaaa-0000-test"
_CERT_B = f"arn:aws:iot:{_REGION}:{_ACCOUNT}:cert/cert-bbbb-0000-test"

# Vehicle NamedTuple matching the interface in T2.2 (provided to the stub)
_Vehicle = namedtuple("Vehicle", ["thing_name", "vehicle_id"])


# ── ClientError factory ───────────────────────────────────────────────────

def _client_error(code: str, msg: str = "test error") -> ClientError:
    return ClientError({"Error": {"Code": code, "Message": msg}}, "TestOp")


# ── IoT MagicMock builder ─────────────────────────────────────────────────

def _make_iot_mock(
    *,
    cert_arn: str = _CERT_A,
    is_exclusive: bool = False,
    scoped_attached: bool = False,
    broad_attached: bool = True,
    vid_attribute: str | None = None,
    broad_policy_exists: bool = True,
) -> MagicMock:
    """Build a fully-configured IoT client MagicMock."""
    iot = MagicMock()

    # list_thing_principals → cert ARN
    iot.list_thing_principals.return_value = {"principals": [cert_arn]}

    # describe_thing → attributes
    iot.describe_thing.return_value = {
        "thingName": _THING_A,
        "attributes": ({"vehicleId": vid_attribute} if vid_attribute else {}),
    }

    # list_thing_principals_v2 → exclusivity
    principal_type = "EXCLUSIVE_THING" if is_exclusive else "NON_EXCLUSIVE_THING"
    iot.list_thing_principals_v2.return_value = {
        "thingPrincipalObjects": [
            {"principal": cert_arn, "thingPrincipalType": principal_type}
        ]
    }

    # list_principal_policies → attached policies
    policies = []
    if scoped_attached:
        # Apply attaches both CMS device policies (issue
        # 2026-12-17-device-policy-sim-client-ids-any-cert).
        policies.append({"policyName": mig.SCOPED_POLICY_NAME})
        policies.append({"policyName": mig.SIM_POLICY_NAME})
    if broad_attached:
        policies.append({"policyName": mig.BROAD_POLICY_NAME})
    iot.list_principal_policies.return_value = {"policies": policies}

    # get_policy
    if broad_policy_exists:
        iot.get_policy.return_value = {"policyName": mig.BROAD_POLICY_NAME}
    else:
        iot.get_policy.side_effect = _client_error("ResourceNotFoundException")

    # write-side methods (return empty dicts by default)
    iot.update_thing.return_value = {}
    iot.detach_thing_principal.return_value = {}
    iot.attach_thing_principal.return_value = {}
    iot.attach_principal_policy.return_value = {}
    iot.detach_principal_policy.return_value = {}
    iot.create_policy.return_value = {}

    # list_things
    iot.list_things.return_value = {
        "things": [{"thingName": _THING_A}, {"thingName": _THING_B}]
    }

    return iot


def _make_ddb_mock(vehicle_id: str = _VID_A) -> MagicMock:
    """Build a DynamoDB client MagicMock that resolves _THING_A → vehicle_id."""
    ddb = MagicMock()

    def _query(**kwargs):
        val = kwargs.get("ExpressionAttributeValues", {}).get(":v", {}).get("S", "")
        if val == _THING_A:
            return {"Items": [{"vehicleId": {"S": vehicle_id}}]}
        if val == _THING_B:
            return {"Items": [{"vehicleId": {"S": _VID_B}}]}
        return {"Items": []}

    ddb.query.side_effect = _query
    return ddb


# ── run() helper ──────────────────────────────────────────────────────────

def _run(
    iot_mock: MagicMock,
    ddb_mock: MagicMock,
    *,
    stage: str = _STAGE,
    things: list[str] | None = None,
    mode_apply: bool = False,
    mode_verify: bool = False,
    mode_cutover: bool = False,
    mode_rollback: bool = False,
    results_path: str | None = None,
    broad_policy_doc: str | None = None,
    post_cutover: bool = False,
    legacy_policy: str | None = None,
    allow_unpinned_doc: bool = False,
) -> int:
    """Patch boto3.Session and call mig.run() with a synthetic Namespace."""
    session_mock = MagicMock()
    session_mock.client.side_effect = lambda svc, **kw: (
        iot_mock if svc == "iot" else
        ddb_mock if svc == "dynamodb" else
        MagicMock()
    )

    args = MagicMock()
    args.stage = stage
    args.apply = mode_apply
    args.verify = mode_verify
    args.cutover = mode_cutover
    args.rollback = mode_rollback
    args.results = results_path
    args.post_cutover = post_cutover
    args.things = things
    args.region = _REGION
    args.profile = None
    args.broad_policy_doc = broad_policy_doc
    args.legacy_policy = legacy_policy if legacy_policy is not None else mig.BROAD_POLICY_NAME
    args.allow_unpinned_doc = allow_unpinned_doc

    with patch("migrate_iot_vin_binding.boto3") as mock_boto3:
        mock_boto3.Session.return_value = session_mock
        return mig.run(args)


# ── MIG1: Dry-run — Stubber proves zero writes ─────────────────────────────

def test_mig1_dry_run_zero_write_calls_stubber():
    """MIG1: Dry run must make zero IoT write calls — asserted with botocore Stubber.

    A Stubber is activated on a real (but fake-credentialled) boto3 IoT client.
    Only the four read calls the dry-run is expected to make are queued.
    If the implementation issues any un-queued write call (update_thing,
    detach_thing_principal, attach_thing_principal, attach_principal_policy),
    Stubber raises StubResponseError and the test fails.

    Mutant 2 — "dry run issuing a write" — is caught here: removing any
    `if not dry_run:` guard in _apply_thing triggers StubResponseError.
    """
    # Create a real IoT client with fake credentials so Stubber can attach
    real_iot = boto3.client(
        "iot",
        region_name=_REGION,
        aws_access_key_id="testing",
        aws_secret_access_key="testing",
        aws_session_token="testing",
    )

    # DDB is not IoT — a plain MagicMock is fine
    ddb_mock = _make_ddb_mock()

    with Stubber(real_iot) as stubber:
        # Queue exactly the four READ calls cmd_apply makes in dry_run=True mode
        # for a thing that has not yet been migrated.

        # 1. _get_cert_arn → list_thing_principals
        stubber.add_response(
            "list_thing_principals",
            {"principals": [_CERT_A]},
            expected_params={"thingName": _THING_A},
        )
        # 2. _get_thing_attribute (check if vehicleId already set) → describe_thing
        stubber.add_response(
            "describe_thing",
            {"thingName": _THING_A, "attributes": {}, "version": 1},
            expected_params={"thingName": _THING_A},
        )
        # 3. _is_exclusive → list_thing_principals_v2
        stubber.add_response(
            "list_thing_principals_v2",
            {
                "thingPrincipalObjects": [
                    {"principal": _CERT_A, "thingPrincipalType": "NON_EXCLUSIVE_THING"}
                ]
            },
            expected_params={"thingName": _THING_A},
        )
        # 4. _is_policy_attached (scoped, then sim) → list_principal_policies
        for _ in (mig.SCOPED_POLICY_NAME, mig.SIM_POLICY_NAME):
            stubber.add_response(
                "list_principal_policies",
                {"policies": [{"policyName": mig.BROAD_POLICY_NAME}]},
                expected_params={"principal": _CERT_A},
            )

        # No write calls queued — any attempt by the implementation raises StubResponseError.

        session_mock = MagicMock()
        session_mock.client.side_effect = lambda svc, **kw: (
            real_iot if svc == "iot" else ddb_mock
        )
        args = MagicMock()
        args.stage = _STAGE
        args.apply = False
        args.verify = False
        args.cutover = False
        args.rollback = False
        args.results = None
        args.things = [_THING_A]
        args.region = _REGION
        args.profile = None
        args.broad_policy_doc = None

        with patch("migrate_iot_vin_binding.boto3") as mock_boto3:
            mock_boto3.Session.return_value = session_mock
            rc = mig.run(args)

        # All queued read responses must have been consumed
        stubber.assert_no_pending_responses()

    assert rc == 0, f"Expected exit 0 for dry-run, got {rc}"


# ── MIG2: --apply writes attribute, re-attaches EXCLUSIVE, attaches scoped ─

def test_mig2_apply_full_path():
    """MIG2: --apply on an un-migrated thing executes all three write operations.

    Asserts:
      - update_thing called with vehicleId attribute
      - detach_thing_principal called (remove NON_EXCLUSIVE attachment)
      - attach_thing_principal called with thingPrincipalType=EXCLUSIVE_THING
      - attach_principal_policy called with SCOPED_POLICY_NAME, then SIM_POLICY_NAME
    """
    iot = _make_iot_mock(
        cert_arn=_CERT_A,
        is_exclusive=False,
        scoped_attached=False,
        broad_attached=True,
        vid_attribute=None,  # vehicleId not yet set on the thing
    )
    ddb = _make_ddb_mock(_VID_A)

    rc = _run(iot, ddb, mode_apply=True, things=[_THING_A])

    assert rc == 0, f"Expected exit 0, got {rc}"

    iot.update_thing.assert_called_once_with(
        thingName=_THING_A,
        attributePayload={"attributes": {"vehicleId": _VID_A}, "merge": True},
    )
    iot.detach_thing_principal.assert_called_once_with(
        thingName=_THING_A, principal=_CERT_A
    )
    iot.attach_thing_principal.assert_called_once_with(
        thingName=_THING_A,
        principal=_CERT_A,
        thingPrincipalType="EXCLUSIVE_THING",
    )
    assert [c.kwargs for c in iot.attach_principal_policy.call_args_list] == [
        {"policyName": mig.SCOPED_POLICY_NAME, "principal": _CERT_A},
        {"policyName": mig.SIM_POLICY_NAME, "principal": _CERT_A},
    ]


# ── MIG3: --apply refuses on duplicate vehicleIds ─────────────────────────

def test_mig3_apply_refuses_duplicate_vehicle_ids():
    """MIG3: --apply refuses to start when two things map to the same vehicleId.

    Acceptance: rc != 0 and zero write calls.
    """
    iot = _make_iot_mock()
    # Both THING_A and THING_B resolve to the same vehicleId
    ddb = MagicMock()
    ddb.query.return_value = {"Items": [{"vehicleId": {"S": _VID_A}}]}  # same for all

    rc = _run(iot, ddb, mode_apply=True, things=[_THING_A, _THING_B])

    assert rc != 0, "Expected non-zero exit when things share vehicleId"
    iot.update_thing.assert_not_called()
    iot.detach_thing_principal.assert_not_called()
    iot.attach_thing_principal.assert_not_called()
    iot.attach_principal_policy.assert_not_called()


# ── MIG4: --verify calls verify_vehicle with broad in skip_policies ────────

def test_mig4_verify_calls_verify_vehicle_writes_results():
    """MIG4: --verify calls verify_vehicle with broad policy in skip_policies.

    verify_vehicle is imported lazily inside cmd_verify; it is stubbed by
    injecting a fake module into sys.modules before the call.

    Asserts:
      - verify_vehicle called once for THING_A
      - skip_policies=[BROAD_POLICY_NAME] in that call
      - results JSON written with passed=True for THING_A
    """
    iot = _make_iot_mock(vid_attribute=_VID_A, is_exclusive=True)

    # Build a fake iot_vin_binding_verify module
    mock_vv_module = types.ModuleType("iot_vin_binding_verify")
    mock_vv_module.Vehicle = _Vehicle
    _mock_verify = MagicMock(
        return_value={
            "thing": _THING_A,
            "passed": True,
            "exclusive": True,
            "rows": [],
        }
    )
    mock_vv_module.verify_vehicle = _mock_verify

    with tempfile.NamedTemporaryFile(
        suffix=".json", delete=False, mode="w"
    ) as results_fh:
        results_path = results_fh.name

    try:
        with patch.dict(sys.modules, {"iot_vin_binding_verify": mock_vv_module}):
            rc = _run(
                iot,
                MagicMock(),
                mode_verify=True,
                things=[_THING_A, _THING_B],
                results_path=results_path,
            )

        assert rc == 0, f"Expected exit 0 for verify, got {rc}"

        # verify_vehicle must have been called for THING_A
        assert _mock_verify.call_count >= 1, "verify_vehicle should have been called"
        # Check that skip_policies=[BROAD_POLICY_NAME] was passed
        first_call_kwargs = _mock_verify.call_args_list[0][1]
        assert first_call_kwargs.get("skip_policies") == [mig.BROAD_POLICY_NAME], (
            f"Expected skip_policies=[{mig.BROAD_POLICY_NAME!r}], "
            f"got {first_call_kwargs.get('skip_policies')!r}"
        )

        # Results file must contain THING_A with passed=True
        with open(results_path, encoding="utf-8") as fh:
            data = json.load(fh)
        assert _THING_A in data, f"Results missing entry for {_THING_A!r}"
        assert data[_THING_A]["passed"] is True, (
            f"Expected passed=True for {_THING_A!r}"
        )
        assert "verified_at" in data[_THING_A], "Results must contain verified_at"
    finally:
        if os.path.exists(results_path):
            os.unlink(results_path)


# ── MIG5: --cutover detaches broad policy for passing things ───────────────

def test_mig5_cutover_detaches_broad_for_passing_things():
    """MIG5: --cutover detaches broad policy for THING_A (passed=True, verified after apply).

    Asserts:
      - detach_principal_policy called with BROAD_POLICY_NAME and CERT_A
      - rc == 0
    """
    # Results file: THING_A has passed=True, verified after apply
    now = time.time()
    state = {
        _THING_A: {
            "passed": True,
            "applied_at": now - 10.0,
            "verified_at": now - 1.0,
            "cert_arn": _CERT_A,
        }
    }
    iot = _make_iot_mock(
        cert_arn=_CERT_A, broad_attached=True, scoped_attached=True, is_exclusive=True,
    )

    with tempfile.NamedTemporaryFile(
        suffix=".json", delete=False, mode="w"
    ) as fh:
        json.dump(state, fh)
        results_path = fh.name

    try:
        rc = _run(
            iot,
            MagicMock(),
            mode_cutover=True,
            things=[_THING_A],
            results_path=results_path,
        )
    finally:
        if os.path.exists(results_path):
            os.unlink(results_path)

    assert rc == 0, f"Expected exit 0 for cutover, got {rc}"
    iot.detach_principal_policy.assert_called_once_with(
        policyName=mig.BROAD_POLICY_NAME, principal=_CERT_A
    )


# ── MIG6: --cutover without --results → error (Mutant 1) ─────────────────

def test_mig6_cutover_without_results_file_is_error():
    """MIG6: --cutover without --results argument exits non-zero immediately.

    This is Mutant 1: a version of cmd_cutover that skips the --results check
    would proceed and return 0 (no things to cut over from empty state).
    The correct implementation returns 1 before any IoT call.

    Asserts:
      - rc != 0
      - No IoT calls made
    """
    iot = _make_iot_mock()

    rc = _run(iot, MagicMock(), mode_cutover=True, results_path=None)

    assert rc != 0, "Expected non-zero exit when --cutover used without --results"
    iot.list_thing_principals.assert_not_called()
    iot.detach_principal_policy.assert_not_called()


# ── MIG7: --rollback re-attaches broad policy ─────────────────────────────

def test_mig7_rollback_reattaches_broad_policy():
    """MIG7: --rollback attaches the broad policy when it is currently detached.

    Asserts:
      - attach_principal_policy called with BROAD_POLICY_NAME and CERT_A
      - rc == 0
    """
    iot = _make_iot_mock(
        cert_arn=_CERT_A,
        broad_attached=False,    # broad NOT attached — needs re-attach
        scoped_attached=True,
        broad_policy_exists=True,
    )

    rc = _run(iot, MagicMock(), mode_rollback=True, things=[_THING_A])

    assert rc == 0, f"Expected exit 0 for rollback, got {rc}"
    iot.attach_principal_policy.assert_called_once_with(
        policyName=mig.BROAD_POLICY_NAME, principal=_CERT_A
    )


# ── MIG8: --rollback re-creates broad policy from doc when missing ─────────

def test_mig8_rollback_recreates_policy_from_doc():
    """MIG8: When the broad policy is missing, --rollback re-creates it from
    the committed document file (T3.3 records this before retirement).

    Asserts:
      - create_policy called with BROAD_POLICY_NAME
      - attach_principal_policy called after creation
      - rc == 0
    """
    iot = _make_iot_mock(
        cert_arn=_CERT_A,
        broad_attached=False,
        scoped_attached=True,
        broad_policy_exists=False,  # policy does not exist
    )

    broad_doc_content = json.dumps({"Version": "2012-10-17", "Statement": [
        {"Effect": "Allow", "Action": ["iot:Connect"], "Resource": ["arn:aws:iot:*:*:client/*"]}
    ]})

    with tempfile.NamedTemporaryFile(
        suffix=".json", delete=False, mode="w"
    ) as fh:
        fh.write(broad_doc_content)
        doc_path = fh.name

    try:
        rc = _run(
            iot,
            MagicMock(),
            mode_rollback=True,
            things=[_THING_A],
            broad_policy_doc=doc_path,
            allow_unpinned_doc=True,
        )
    finally:
        if os.path.exists(doc_path):
            os.unlink(doc_path)

    assert rc == 0, f"Expected exit 0 for rollback with re-create, got {rc}"
    iot.create_policy.assert_called_once_with(
        policyName=mig.BROAD_POLICY_NAME,
        policyDocument=broad_doc_content,
    )
    iot.attach_principal_policy.assert_called_once_with(
        policyName=mig.BROAD_POLICY_NAME, principal=_CERT_A
    )


# ── MIG9: --apply is idempotent when thing is already fully migrated ───────

def test_mig9_apply_idempotent_when_already_migrated():
    """MIG9: --apply makes no write calls when the thing is already migrated.

    "Already migrated" means:
      - vehicleId attribute already set correctly
      - cert is already EXCLUSIVE_THING
      - CMS-Vehicle-IoT-Policy-Scoped is already attached

    Asserts:
      - update_thing NOT called
      - detach_thing_principal NOT called
      - attach_thing_principal NOT called
      - attach_principal_policy NOT called
      - rc == 0
    """
    iot = _make_iot_mock(
        cert_arn=_CERT_A,
        is_exclusive=True,       # already exclusive
        scoped_attached=True,    # scoped policy already attached
        broad_attached=True,
        vid_attribute=_VID_A,    # vehicleId already set
    )
    ddb = _make_ddb_mock(_VID_A)

    rc = _run(iot, ddb, mode_apply=True, things=[_THING_A])

    assert rc == 0, f"Expected exit 0 for idempotent apply, got {rc}"
    iot.update_thing.assert_not_called()
    iot.detach_thing_principal.assert_not_called()
    iot.attach_thing_principal.assert_not_called()
    iot.attach_principal_policy.assert_not_called()
    iot.detach_principal_policy.assert_not_called()  # review Group 2 W22: a re-run never cuts over


# ── MIG10: --cutover skips things whose verify predates apply ──────────────

def test_mig10_cutover_skips_when_verify_predates_apply():
    """MIG10: --cutover skips a thing whose verified_at <= applied_at (stale verify).

    Acceptance: no detach call made, rc == 0.
    """
    now = time.time()
    state = {
        _THING_A: {
            "passed": True,
            "applied_at": now - 1.0,    # apply ran recently
            "verified_at": now - 10.0,  # verify ran BEFORE the last apply
        }
    }
    iot = _make_iot_mock(cert_arn=_CERT_A, broad_attached=True)

    with tempfile.NamedTemporaryFile(
        suffix=".json", delete=False, mode="w"
    ) as fh:
        json.dump(state, fh)
        results_path = fh.name

    try:
        rc = _run(
            iot,
            MagicMock(),
            mode_cutover=True,
            things=[_THING_A],
            results_path=results_path,
        )
    finally:
        if os.path.exists(results_path):
            os.unlink(results_path)

    assert rc == 0, f"Expected exit 0, got {rc}"
    iot.detach_principal_policy.assert_not_called()


# ── --help smoke test ─────────────────────────────────────────────────────

def test_help_exits_zero():
    """Verify that --help produces valid output and exits 0."""
    import subprocess

    result = subprocess.run(
        [sys.executable, os.path.join(_SCRIPTS_DIR, "migrate_iot_vin_binding.py"), "--help"],
        capture_output=True,
        text=True,
    )
    assert result.returncode == 0, f"--help exited {result.returncode}:\n{result.stderr}"
    assert "--stage" in result.stdout
    assert "--apply" in result.stdout
    assert "--verify" in result.stdout
    assert "--cutover" in result.stdout
    assert "--rollback" in result.stdout
    assert "--results" in result.stdout


def test_mig11_post_cutover_verify_skips_nothing_checks_every_pair_and_keeps_gate():
    """MIG11 (T3.2 Accept 6): --verify --post-cutover passes skip_policies=[] for
    every other vehicle, and records post_cutover_* without touching the
    pre-cutover ``passed``/``verified_at`` that --cutover reads."""
    iot = _make_iot_mock(vid_attribute=_VID_A, is_exclusive=True)
    mock_vv_module = types.ModuleType("iot_vin_binding_verify")
    mock_vv_module.Vehicle = _Vehicle
    calls = []

    def _fake_verify(**kw):
        calls.append(kw)
        return {"thing": kw["a"].thing_name, "passed": False, "exclusive": True, "rows": []}

    mock_vv_module.verify_vehicle = _fake_verify
    third = _THING_B + "X"
    with tempfile.NamedTemporaryFile(suffix=".json", delete=False, mode="w") as fh:
        json.dump({_THING_A: {"passed": True, "verified_at": 1.0}}, fh)
        results_path = fh.name
    try:
        with patch.dict(sys.modules, {"iot_vin_binding_verify": mock_vv_module}):
            rc = _run(
                iot, MagicMock(), mode_verify=True, post_cutover=True,
                things=[_THING_A, _THING_B, third], results_path=results_path,
            )
        saved = json.load(open(results_path))
    finally:
        os.unlink(results_path)
    a_calls = [c for c in calls if c["a"].thing_name == _THING_A]
    assert {c["b"].thing_name for c in a_calls} == {_THING_B, third}
    assert all(c["skip_policies"] == [] for c in calls)
    assert rc != 0
    assert saved[_THING_A]["passed"] is True and saved[_THING_A]["verified_at"] == 1.0
    assert saved[_THING_A]["post_cutover_passed"] is False


def test_mig12_verify_fails_closed_when_sts_fails():
    """MIG12: --verify returns non-zero instead of verifying against a made-up account."""
    iot = _make_iot_mock(vid_attribute=_VID_A, is_exclusive=True)
    session_sts = MagicMock()
    session_sts.get_caller_identity.side_effect = RuntimeError("no creds")
    mock_vv_module = types.ModuleType("iot_vin_binding_verify")
    mock_vv_module.Vehicle = _Vehicle
    mock_vv_module.verify_vehicle = MagicMock()
    with patch.dict(sys.modules, {"iot_vin_binding_verify": mock_vv_module}), \
         patch.object(mig.boto3, "Session") as sess:
        sess.return_value.client.side_effect = lambda svc, **kw: (
            iot if svc == "iot" else session_sts if svc == "sts" else MagicMock()
        )
        args = MagicMock()
        args.stage = _STAGE; args.apply = False; args.verify = True; args.cutover = False
        args.rollback = False; args.results = None; args.post_cutover = False
        args.things = [_THING_A, _THING_B]; args.region = _REGION; args.profile = None
        args.broad_policy_doc = None
        rc = mig.run(args)
    assert rc != 0
    mock_vv_module.verify_vehicle.assert_not_called()


# ── Fix Group G2-1 (review Group 2 C4, W14–W17) ─────────────────────────────


def _cutover_with(state_a: dict, **mock_kw) -> tuple[int, MagicMock, dict]:
    kw = dict(cert_arn=_CERT_A, broad_attached=True, scoped_attached=True, is_exclusive=True)
    kw.update(mock_kw)
    iot = _make_iot_mock(**kw)
    with tempfile.NamedTemporaryFile(suffix=".json", delete=False, mode="w") as fh:
        json.dump({_THING_A: state_a}, fh)
        path = fh.name
    try:
        rc = _run(iot, MagicMock(), mode_cutover=True, things=[_THING_A], results_path=path)
        saved = json.load(open(path))
    finally:
        os.unlink(path)
    return rc, iot, saved


def _good_entry() -> dict:
    now = time.time()
    return {"passed": True, "applied_at": now - 10.0, "verified_at": now - 1.0, "cert_arn": _CERT_A}


def test_g2f1_cutover_records_cut_over_entry():
    rc, iot, saved = _cutover_with(_good_entry())
    assert rc == 0
    iot.detach_principal_policy.assert_called_once_with(policyName=mig.BROAD_POLICY_NAME, principal=_CERT_A)
    assert saved[_THING_A]["cut_over_cert_arn"] == _CERT_A and saved[_THING_A]["cut_over_at"]


@pytest.mark.parametrize(
    "change",
    ["failed_verify", "no_applied_at", "verify_before_apply", "other_cert",
     "scoped_missing", "not_exclusive"],
)
def test_g2f1_cutover_refuses_unless_every_condition_holds(change):
    """C4/W15: each condition on its own blocks the detach."""
    entry = _good_entry()
    mock_kw = {}
    if change == "failed_verify":
        entry["passed"] = False
    elif change == "no_applied_at":
        entry.pop("applied_at")
    elif change == "verify_before_apply":
        entry["verified_at"] = entry["applied_at"] - 5.0
    elif change == "other_cert":
        entry["cert_arn"] = _CERT_B
    elif change == "scoped_missing":
        mock_kw["scoped_attached"] = False
    elif change == "not_exclusive":
        mock_kw["is_exclusive"] = False
    _, iot, saved = _cutover_with(entry, **mock_kw)
    iot.detach_principal_policy.assert_not_called()
    assert "cut_over_at" not in saved[_THING_A]


def test_g2f1_apply_never_detaches_the_broad_policy():
    iot = _make_iot_mock(cert_arn=_CERT_A, is_exclusive=False, broad_attached=True)
    rc = _run(iot, _make_ddb_mock(), mode_apply=True, things=[_THING_A])
    assert rc == 0
    iot.detach_principal_policy.assert_not_called()


def test_g2f1_rollback_defaults_to_recorded_cut_over_entries_only():
    """W17: without --things/--all, rollback touches only certificates recorded as cut over."""
    iot = _make_iot_mock(cert_arn=_CERT_A, broad_attached=False)
    state = {
        _THING_A: {**_good_entry(), "cut_over_at": time.time(), "cut_over_cert_arn": _CERT_A},
        _THING_B: {"passed": True},  # never cut over
    }
    with tempfile.NamedTemporaryFile(suffix=".json", delete=False, mode="w") as fh:
        json.dump(state, fh)
        path = fh.name
    try:
        rc = _run(iot, MagicMock(), mode_rollback=True, things=None, results_path=path)
    finally:
        os.unlink(path)
    assert rc == 0
    iot.attach_principal_policy.assert_called_once_with(policyName=mig.BROAD_POLICY_NAME, principal=_CERT_A)


def test_g2f1_rollback_refuses_without_a_scope():
    iot = _make_iot_mock(cert_arn=_CERT_A, broad_attached=False)
    rc = _run(iot, MagicMock(), mode_rollback=True, things=None, results_path=None)
    assert rc != 0
    iot.attach_principal_policy.assert_not_called()


def test_g2f2_thing_with_two_certificates_is_refused_everywhere():
    """W16: a thing with two certificates is never applied, verified or cut over."""
    iot = _make_iot_mock(cert_arn=_CERT_A, is_exclusive=False)
    iot.list_thing_principals.return_value = {"principals": [_CERT_A, _CERT_B]}
    rc = _run(iot, _make_ddb_mock(), mode_apply=True, things=[_THING_A])
    assert rc != 0
    iot.detach_thing_principal.assert_not_called()
    iot.attach_principal_policy.assert_not_called()
    rc, iot2, saved = _cutover_with(_good_entry())
    # sanity: the same entry cuts over when there is one certificate
    assert rc == 0


def test_g2f2_certificate_listing_follows_pagination():
    iot = _make_iot_mock(cert_arn=_CERT_A)
    iot.list_thing_principals.side_effect = [
        {"principals": [_CERT_A], "nextToken": "t1"},
        {"principals": [_CERT_B]},
    ]
    assert mig._get_cert_arn(iot, _THING_A) is None  # two certificates across pages


def test_g2f2_reattach_retries_after_async_detach(monkeypatch):
    monkeypatch.setattr(mig, "_sleep", lambda s: None)
    iot = _make_iot_mock(cert_arn=_CERT_A, is_exclusive=False)
    iot.attach_thing_principal.side_effect = [
        _client_error("InvalidRequestException", "Principal already has a Thing attached"),
        _client_error("InvalidRequestException", "Principal already has a Thing attached"),
        {},
    ]
    rc = _run(iot, _make_ddb_mock(), mode_apply=True, things=[_THING_A])
    assert rc == 0
    assert iot.attach_thing_principal.call_args.kwargs["thingPrincipalType"] == "EXCLUSIVE_THING"
    assert iot.attach_thing_principal.call_count == 3


def test_g2f2_failed_reattach_restores_non_exclusive_and_records_failure(monkeypatch):
    monkeypatch.setattr(mig, "_sleep", lambda s: None)
    iot = _make_iot_mock(cert_arn=_CERT_A, is_exclusive=False)
    n_excl = len(mig._REATTACH_DELAYS) + 1
    iot.attach_thing_principal.side_effect = (
        [_client_error("InvalidRequestException")] * n_excl + [{}]
    )
    with tempfile.NamedTemporaryFile(suffix=".json", delete=False, mode="w") as fh:
        fh.write("{}")
        path = fh.name
    try:
        rc = _run(iot, _make_ddb_mock(), mode_apply=True, things=[_THING_A], results_path=path)
        saved = json.load(open(path))
    finally:
        os.unlink(path)
    assert rc != 0
    last = iot.attach_thing_principal.call_args.kwargs
    assert last["thingPrincipalType"] == "NON_EXCLUSIVE_THING" and last["principal"] == _CERT_A
    iot.attach_principal_policy.assert_not_called()
    assert "apply_error" in saved[_THING_A] and "applied_at" not in saved[_THING_A]


# ── Group 2 review cycle 2 (W20, W22, W23) ───────────────────────────────────


def _results_file(state: dict) -> str:
    with tempfile.NamedTemporaryFile(suffix=".json", delete=False, mode="w") as fh:
        json.dump(state, fh)
        return fh.name


def _two_cert_iot(**kw) -> MagicMock:
    iot = _make_iot_mock(cert_arn=_CERT_A, **kw)
    iot.list_thing_principals.return_value = {"principals": [_CERT_A, _CERT_B]}
    return iot


def test_w20_verify_skip_invalidates_an_older_passing_entry():
    """A thing this run couldn't verify (vehicleId missing) loses its old pass,
    so --cutover cannot act on it."""
    iot = _make_iot_mock(cert_arn=_CERT_A, vid_attribute=None, is_exclusive=True)
    mock_vv = types.ModuleType("iot_vin_binding_verify")
    mock_vv.Vehicle = _Vehicle
    mock_vv.verify_vehicle = MagicMock()
    path = _results_file({_THING_A: {**_good_entry()}})
    try:
        with patch.dict(sys.modules, {"iot_vin_binding_verify": mock_vv}):
            _run(iot, MagicMock(), mode_verify=True, things=[_THING_A, _THING_B], results_path=path)
        saved = json.load(open(path))
        iot2 = _make_iot_mock(cert_arn=_CERT_A, broad_attached=True, scoped_attached=True, is_exclusive=True)
        _run(iot2, MagicMock(), mode_cutover=True, things=[_THING_A], results_path=path)
    finally:
        os.unlink(path)
    assert saved[_THING_A]["passed"] is False and "verify_error" in saved[_THING_A]
    iot2.detach_principal_policy.assert_not_called()


def test_w20_verify_saves_each_result_before_a_later_thing_aborts():
    iot = _make_iot_mock(cert_arn=_CERT_A, vid_attribute=_VID_A, is_exclusive=True)
    mock_vv = types.ModuleType("iot_vin_binding_verify")
    mock_vv.Vehicle = _Vehicle
    mock_vv.verify_vehicle = MagicMock(side_effect=[
        {"passed": False, "exclusive": True, "rows": []},
        RuntimeError("abort"),
    ])
    path = _results_file({_THING_A: {**_good_entry()}, _THING_B: {**_good_entry()}})
    try:
        with patch.dict(sys.modules, {"iot_vin_binding_verify": mock_vv}):
            rc = _run(iot, MagicMock(), mode_verify=True, things=[_THING_A, _THING_B], results_path=path)
        saved = json.load(open(path))
    finally:
        os.unlink(path)
    assert rc != 0
    assert saved[_THING_A]["passed"] is False  # this run's FAIL was saved
    # A verify that raised (throttling, network) is a failed verify, not a kept old pass.
    assert saved[_THING_B]["passed"] is False and "verify raised" in saved[_THING_B]["verify_error"]


def test_s4_verify_one_canary_uses_another_known_thing_as_b():
    """Review Group 2 Cycle 3 Suggestion 4: --verify --things CANARY must still
    find a second vehicle for the DENIED rows."""
    iot = _make_iot_mock(cert_arn=_CERT_A, vid_attribute=_VID_A, is_exclusive=True)
    mock_vv = types.ModuleType("iot_vin_binding_verify")
    mock_vv.Vehicle = _Vehicle
    mock_vv.verify_vehicle = MagicMock(return_value={"passed": True, "exclusive": True, "rows": []})
    path = _results_file({})
    try:
        with patch.dict(sys.modules, {"iot_vin_binding_verify": mock_vv}):
            rc = _run(iot, MagicMock(), mode_verify=True, things=[_THING_A], results_path=path)
        saved = json.load(open(path))
    finally:
        os.unlink(path)
    assert rc == 0 and saved[_THING_A]["passed"] is True
    assert mock_vv.verify_vehicle.call_args.kwargs["b"].thing_name == _THING_B


def test_s2_cutover_never_records_done_when_the_policy_read_fails():
    """Cycle 3 Suggestion 2: if reading the attached policies fails, cutover
    reports an error and records nothing. (Since security review T3.3 the cutover
    reads the attached policies once, paged, before every check that uses them.)"""
    iot = _make_iot_mock(cert_arn=_CERT_A, broad_attached=True, scoped_attached=True, is_exclusive=True)
    iot.list_principal_policies.side_effect = _client_error("ThrottlingException")
    path = _results_file({_THING_A: _good_entry()})
    try:
        rc = _run(iot, MagicMock(), mode_cutover=True, things=[_THING_A], results_path=path)
        saved = json.load(open(path))
    finally:
        os.unlink(path)
    assert rc != 0
    iot.detach_principal_policy.assert_not_called()
    assert "cut_over_at" not in saved[_THING_A]


def test_s3_results_are_written_atomically(tmp_path):
    path = tmp_path / "r.json"
    path.write_text('{"keep": 1}')
    mig._save_results(str(path), {"new": 2})
    assert json.loads(path.read_text()) == {"new": 2}
    assert not list(tmp_path.glob("r.json.tmp-*"))


def test_w22_two_certificates_refused_by_verify():
    iot = _two_cert_iot(vid_attribute=_VID_A, is_exclusive=True)
    mock_vv = types.ModuleType("iot_vin_binding_verify")
    mock_vv.Vehicle = _Vehicle
    mock_vv.verify_vehicle = MagicMock(return_value={"passed": True, "exclusive": True, "rows": []})
    path = _results_file({})
    try:
        with patch.dict(sys.modules, {"iot_vin_binding_verify": mock_vv}):
            rc = _run(iot, MagicMock(), mode_verify=True, things=[_THING_A, _THING_B], results_path=path)
        saved = json.load(open(path))
    finally:
        os.unlink(path)
    assert rc != 0
    mock_vv.verify_vehicle.assert_not_called()
    assert saved[_THING_A]["passed"] is False


def test_w22_two_certificates_refused_by_cutover():
    iot = _two_cert_iot(broad_attached=True, scoped_attached=True, is_exclusive=True)
    path = _results_file({_THING_A: _good_entry()})
    try:
        rc = _run(iot, MagicMock(), mode_cutover=True, things=[_THING_A], results_path=path)
    finally:
        os.unlink(path)
    assert rc != 0
    iot.detach_principal_policy.assert_not_called()


def test_w22_w23_two_certificates_refused_by_explicit_rollback_and_counted_as_error():
    iot = _two_cert_iot(broad_attached=False)
    rc = _run(iot, MagicMock(), mode_rollback=True, things=[_THING_A], results_path=None)
    assert rc != 0
    iot.attach_principal_policy.assert_not_called()


def test_w22_apply_saves_after_each_thing():
    """An abort on the second thing leaves the first thing's applied_at on disk."""
    iot = _make_iot_mock(cert_arn=_CERT_A, is_exclusive=True, scoped_attached=True, vid_attribute=_VID_A)
    calls = {"n": 0}
    real = iot.describe_thing.return_value

    def _describe(**kw):
        calls["n"] += 1
        if kw.get("thingName") == _THING_B:
            raise RuntimeError("abort on second thing")
        return real

    iot.describe_thing.side_effect = _describe
    path = _results_file({})
    try:
        with pytest.raises(RuntimeError):
            _run(iot, _make_ddb_mock(), mode_apply=True, things=[_THING_A, _THING_B], results_path=path)
        saved = json.load(open(path))
    finally:
        os.unlink(path)
    assert saved.get(_THING_A, {}).get("applied_at")


def test_w22_rollback_never_detaches_the_scoped_policy():
    iot = _make_iot_mock(cert_arn=_CERT_A, broad_attached=False, scoped_attached=True)
    path = _results_file({_THING_A: {**_good_entry(), "cut_over_at": 1.0, "cut_over_cert_arn": _CERT_A}})
    try:
        rc = _run(iot, MagicMock(), mode_rollback=True, things=None, results_path=path)
    finally:
        os.unlink(path)
    assert rc == 0
    iot.detach_principal_policy.assert_not_called()


def test_s3_a_failed_write_leaves_the_previous_results_intact(tmp_path):
    """The cut-over records must survive an interrupted save."""
    path = tmp_path / "r.json"
    path.write_text('{"keep": 1}')
    with patch.object(mig.json, "dump", side_effect=OSError("disk full")):
        with pytest.raises(OSError):
            mig._save_results(str(path), {"new": 2})
    assert json.loads(path.read_text()) == {"keep": 1}


@pytest.fixture(autouse=True)
def _offline_aws_env(monkeypatch):
    """These tests never call AWS. A shell AWS_PROFILE that names a missing
    profile makes boto3 fail while building clients (review Group 2 Cycle 3),
    so clear it and supply dummy credentials for every test in this file."""
    monkeypatch.delenv("AWS_PROFILE", raising=False)
    monkeypatch.setenv("AWS_ACCESS_KEY_ID", "testing")
    monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", "testing")
    monkeypatch.setenv("AWS_DEFAULT_REGION", "us-west-2")



@pytest.mark.parametrize("content", [
    "not json",
    json.dumps({"Version": "2008-10-17", "Statement": [{"Effect": "Allow", "Action": "iot:*", "Resource": "*"}]}),
    json.dumps({"Version": "2012-10-17", "Statement": []}),
    json.dumps({"Version": "2012-10-17", "Statement": [{"Effect": "Deny", "Action": "iot:*", "Resource": "*"}]}),
])
def test_rollback_refuses_an_invalid_broad_policy_document(content, tmp_path):
    """Security review Group 2 S2: --broad-policy-doc becomes a trusted policy;
    refuse anything that isn't a plausible IoT Allow-only document."""
    doc = tmp_path / "broad.json"
    doc.write_text(content)
    iot = _make_iot_mock(cert_arn=_CERT_A, broad_attached=False, broad_policy_exists=False)
    rc = _run(iot, MagicMock(), mode_rollback=True, things=[_THING_A], broad_policy_doc=str(doc))
    assert rc != 0
    iot.create_policy.assert_not_called()



# ── T3.3: --legacy-policy cms-device-policy (VEH-MICH-001's move) ────────────
# Review T3.3 cycle 2 W1: --cutover/--rollback could only handle
# CMS-Vehicle-IoT-Policy, so VEH-MICH-001 (on cms-device-policy) had no tool-backed
# move or rollback.

_DEVICE_POLICY = "cms-device-policy"


def _device_policy_mock(**kw) -> MagicMock:
    iot = _make_iot_mock(**kw)
    iot.list_principal_policies.return_value = {"policies": [
        {"policyName": mig.SCOPED_POLICY_NAME}, {"policyName": mig.SIM_POLICY_NAME},
        {"policyName": _DEVICE_POLICY}]}
    return iot


def test_t33_cutover_detaches_the_selected_legacy_policy_and_records_it():
    iot = _device_policy_mock(cert_arn=_CERT_A, scoped_attached=True, is_exclusive=True)
    with tempfile.NamedTemporaryFile(suffix=".json", delete=False, mode="w") as fh:
        json.dump({_THING_A: _good_entry()}, fh)
        path = fh.name
    try:
        rc = _run(iot, MagicMock(), mode_cutover=True, things=[_THING_A], results_path=path,
                  legacy_policy=_DEVICE_POLICY)
        saved = json.load(open(path))
    finally:
        os.unlink(path)
    assert rc == 0
    iot.detach_principal_policy.assert_called_once_with(policyName=_DEVICE_POLICY, principal=_CERT_A)
    assert saved[_THING_A]["cut_over_policy"] == _DEVICE_POLICY


def test_t33_default_cutover_still_targets_only_the_broad_policy():
    iot = _device_policy_mock(cert_arn=_CERT_A, scoped_attached=True, is_exclusive=True)
    with tempfile.NamedTemporaryFile(suffix=".json", delete=False, mode="w") as fh:
        json.dump({_THING_A: _good_entry()}, fh)
        path = fh.name
    try:
        _run(iot, MagicMock(), mode_cutover=True, things=[_THING_A], results_path=path)
    finally:
        os.unlink(path)
    iot.detach_principal_policy.assert_not_called()


def test_t33_pre_cutover_verify_skips_the_selected_legacy_policy():
    iot = _make_iot_mock(vid_attribute=_VID_A, is_exclusive=True)
    mock_vv_module = types.ModuleType("iot_vin_binding_verify")
    mock_vv_module.Vehicle = _Vehicle
    calls = []

    def _fake_verify(**kw):
        calls.append(kw)
        return {"thing": kw["a"].thing_name, "passed": True, "exclusive": True, "rows": []}

    mock_vv_module.verify_vehicle = _fake_verify
    with patch.dict(sys.modules, {"iot_vin_binding_verify": mock_vv_module}):
        _run(iot, MagicMock(), mode_verify=True, things=[_THING_A, _THING_B],
             legacy_policy=_DEVICE_POLICY)
    assert calls and all(c["skip_policies"] == [_DEVICE_POLICY] for c in calls)


def test_t33_rollback_recreates_the_device_policy_from_its_document(tmp_path):
    iot = _device_policy_mock(cert_arn=_CERT_A, scoped_attached=True)
    iot.list_principal_policies.return_value = {"policies": [{"policyName": mig.SCOPED_POLICY_NAME}]}
    iot.get_policy.side_effect = _client_error("ResourceNotFoundException")
    doc = json.dumps({"Version": "2012-10-17", "Statement": [
        {"Effect": "Allow", "Action": "iot:Connect", "Resource": "*"}]})
    p = tmp_path / "legacy-policy-cms-device-policy.json"
    p.write_text(doc)
    rc = _run(iot, MagicMock(), mode_rollback=True, things=[_THING_A], broad_policy_doc=str(p),
              legacy_policy=_DEVICE_POLICY, allow_unpinned_doc=True)
    assert rc == 0
    iot.get_policy.assert_called_with(policyName=_DEVICE_POLICY)
    iot.create_policy.assert_called_once_with(policyName=_DEVICE_POLICY, policyDocument=doc)
    iot.attach_principal_policy.assert_called_once_with(policyName=_DEVICE_POLICY, principal=_CERT_A)


def test_t33_recorded_rollback_acts_only_on_entries_cut_over_from_that_policy():
    iot = _make_iot_mock(cert_arn=_CERT_A, broad_attached=False)
    iot.list_principal_policies.return_value = {"policies": [{"policyName": mig.SCOPED_POLICY_NAME}]}
    now = time.time()
    state = {
        _THING_A: {**_good_entry(), "cut_over_at": now, "cut_over_cert_arn": _CERT_A,
                   "cut_over_policy": _DEVICE_POLICY},
        _THING_B: {**_good_entry(), "cut_over_at": now, "cut_over_cert_arn": _CERT_B},  # broad, pre-T3.3
    }
    with tempfile.NamedTemporaryFile(suffix=".json", delete=False, mode="w") as fh:
        json.dump(state, fh)
        path = fh.name
    try:
        rc = _run(iot, MagicMock(), mode_rollback=True, things=None, results_path=path,
                  legacy_policy=_DEVICE_POLICY)
    finally:
        os.unlink(path)
    assert rc == 0
    iot.attach_principal_policy.assert_called_once_with(policyName=_DEVICE_POLICY, principal=_CERT_A)


def test_t33_unknown_legacy_policy_is_refused_before_any_call():
    iot = _make_iot_mock()
    rc = _run(iot, _make_ddb_mock(), mode_apply=True, things=[_THING_A],
              legacy_policy="CMS-Vehicle-IoT-Policy-Scoped")
    assert rc != 0
    iot.update_thing.assert_not_called()
    iot.attach_principal_policy.assert_not_called()
    iot.detach_principal_policy.assert_not_called()



# ── Review T3.3 cycle 3 W1: --cutover never rewrites or invents a cut-over ────

def _cutover_state(state: dict, iot: MagicMock, **run_kw) -> tuple[int, dict]:
    with tempfile.NamedTemporaryFile(suffix=".json", delete=False, mode="w") as fh:
        json.dump(state, fh)
        path = fh.name
    try:
        rc = _run(iot, MagicMock(), mode_cutover=True, results_path=path, **run_kw)
        saved = json.load(open(path))
    finally:
        os.unlink(path)
    return rc, saved


def test_c3_cutover_leaves_an_existing_cut_over_record_unchanged():
    """A T3.2 vehicle already cut over from the broad policy keeps its record when
    the cms-device-policy cutover runs over the same results file."""
    iot = _make_iot_mock(cert_arn=_CERT_A, broad_attached=False, scoped_attached=True, is_exclusive=True)
    recorded = {**_good_entry(), "cut_over_at": 123.0, "cut_over_cert_arn": _CERT_A}
    rc, saved = _cutover_state({_THING_A: recorded}, iot, things=[_THING_A], legacy_policy=_DEVICE_POLICY)
    assert rc == 0
    assert saved[_THING_A]["cut_over_at"] == 123.0
    assert "cut_over_policy" not in saved[_THING_A]
    iot.detach_principal_policy.assert_not_called()


def test_c3_cutover_with_the_wrong_legacy_policy_records_nothing_and_fails():
    """Forgetting --legacy-policy on VEH-MICH-001: the broad policy is not attached but
    cms-device-policy is. Nothing is detached, no cut-over is recorded, exit non-zero."""
    iot = _device_policy_mock(cert_arn=_CERT_A, scoped_attached=True, is_exclusive=True)
    rc, saved = _cutover_state({_THING_A: _good_entry()}, iot, things=[_THING_A])
    assert rc != 0
    iot.detach_principal_policy.assert_not_called()
    assert "cut_over_at" not in saved[_THING_A]


def test_c3_cutover_does_not_record_while_another_legacy_policy_is_attached():
    iot = _make_iot_mock(cert_arn=_CERT_A, scoped_attached=True, is_exclusive=True)
    iot.list_principal_policies.return_value = {"policies": [
        {"policyName": mig.SCOPED_POLICY_NAME}, {"policyName": mig.SIM_POLICY_NAME},
        {"policyName": mig.BROAD_POLICY_NAME}, {"policyName": _DEVICE_POLICY}]}
    rc, saved = _cutover_state({_THING_A: _good_entry()}, iot, things=[_THING_A], legacy_policy=_DEVICE_POLICY)
    assert rc != 0
    assert "cut_over_at" not in saved[_THING_A]


def test_c3_cutover_with_no_legacy_policy_attached_records_once():
    """The idempotent path still records a cut-over when nothing legacy is attached and
    there is no record yet (a re-run after a crash between detach and save)."""
    iot = _make_iot_mock(cert_arn=_CERT_A, broad_attached=False, scoped_attached=True, is_exclusive=True)
    rc, saved = _cutover_state({_THING_A: _good_entry()}, iot, things=[_THING_A])
    assert rc == 0
    assert saved[_THING_A]["cut_over_cert_arn"] == _CERT_A
    iot.detach_principal_policy.assert_not_called()


def test_c3_rollback_does_not_attach_a_policy_that_is_already_attached():
    iot = _make_iot_mock(cert_arn=_CERT_A, broad_attached=True)
    rc = _run(iot, MagicMock(), mode_rollback=True, things=[_THING_A])
    assert rc == 0
    iot.attach_principal_policy.assert_not_called()



# ── Security review T3.3: paged policy reads; pinned rollback documents ───────

_SPEC = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "..", "..",
                                     ".kiro", "specs", "2026-10-01-cms-iot-device-policy-vin-binding"))


def test_s33_cutover_sees_a_legacy_policy_on_the_second_page():
    iot = _make_iot_mock(cert_arn=_CERT_A, scoped_attached=True, is_exclusive=True)
    pages = {
        None: {"policies": [{"policyName": mig.SCOPED_POLICY_NAME}, {"policyName": mig.SIM_POLICY_NAME},
                            {"policyName": mig.BROAD_POLICY_NAME}],
               "nextMarker": "m1"},
        "m1": {"policies": [{"policyName": _DEVICE_POLICY}]},
    }
    iot.list_principal_policies.side_effect = lambda **kw: pages[kw.get("marker")]
    rc, saved = _cutover_state({_THING_A: _good_entry()}, iot, things=[_THING_A])
    assert rc != 0, "cms-device-policy on page 2 must block the cut-over record"
    assert "cut_over_at" not in saved[_THING_A]


def test_s33_policy_paging_refuses_a_repeated_marker():
    iot = _make_iot_mock(cert_arn=_CERT_A, scoped_attached=True, is_exclusive=True)
    iot.list_principal_policies.side_effect = lambda **kw: {"policies": [], "nextMarker": "same"}
    rc, saved = _cutover_state({_THING_A: _good_entry()}, iot, things=[_THING_A])
    assert rc != 0
    assert "cut_over_at" not in saved[_THING_A]
    assert iot.list_principal_policies.call_count <= 3


@pytest.mark.parametrize("policy,fname", [
    (mig.BROAD_POLICY_NAME, "legacy-policy-CMS-Vehicle-IoT-Policy.json"),
    (_DEVICE_POLICY, "legacy-policy-cms-device-policy.json"),
])
def test_s33_the_committed_document_is_accepted(policy, fname):
    path = os.path.join(_SPEC, fname)
    if not os.path.exists(path):
        pytest.skip("spec folder not present (public mirror)")
    iot = _make_iot_mock(cert_arn=_CERT_A, broad_attached=False)
    iot.list_principal_policies.return_value = {"policies": [{"policyName": mig.SCOPED_POLICY_NAME}]}
    iot.get_policy.side_effect = _client_error("ResourceNotFoundException")
    rc = _run(iot, MagicMock(), mode_rollback=True, things=[_THING_A], broad_policy_doc=path,
              legacy_policy=policy)
    assert rc == 0
    iot.create_policy.assert_called_once()
    assert iot.create_policy.call_args.kwargs["policyName"] == policy


def test_s33_an_unpinned_document_is_refused_without_the_opt_out(tmp_path):
    doc = tmp_path / "doc.json"
    doc.write_text(json.dumps({"Version": "2012-10-17", "Statement": [
        {"Effect": "Allow", "NotAction": [], "Resource": "*"}]}))
    iot = _make_iot_mock(cert_arn=_CERT_A, broad_attached=False)
    iot.get_policy.side_effect = _client_error("ResourceNotFoundException")
    rc = _run(iot, MagicMock(), mode_rollback=True, things=[_THING_A], broad_policy_doc=str(doc))
    assert rc != 0
    iot.create_policy.assert_not_called()
    iot.attach_principal_policy.assert_not_called()


def test_s33_the_other_policys_document_is_refused():
    path = os.path.join(_SPEC, "legacy-policy-CMS-Vehicle-IoT-Policy.json")
    if not os.path.exists(path):
        pytest.skip("spec folder not present (public mirror)")
    iot = _make_iot_mock(cert_arn=_CERT_A, broad_attached=False)
    iot.get_policy.side_effect = _client_error("ResourceNotFoundException")
    rc = _run(iot, MagicMock(), mode_rollback=True, things=[_THING_A], broad_policy_doc=path,
              legacy_policy=_DEVICE_POLICY)
    assert rc != 0
    iot.create_policy.assert_not_called()


# ── Sim policy (issue 2026-12-17-device-policy-sim-client-ids-any-cert) ───────

def test_cutover_skips_a_cert_without_the_sim_policy():
    """Detaching the broad policy from a cert that lacks CMS-Vehicle-IoT-Policy-Sim
    would cut off its simulators; the cut-over is skipped and nothing recorded."""
    iot = _make_iot_mock(cert_arn=_CERT_A, scoped_attached=True, is_exclusive=True)
    iot.list_principal_policies.return_value = {"policies": [
        {"policyName": mig.SCOPED_POLICY_NAME}, {"policyName": mig.BROAD_POLICY_NAME}]}
    rc, saved = _cutover_state({_THING_A: _good_entry()}, iot, things=[_THING_A])
    iot.detach_principal_policy.assert_not_called()
    assert "cut_over_at" not in saved[_THING_A]


def test_verify_passes_sim_clients_true():
    iot = _make_iot_mock(vid_attribute=_VID_A, is_exclusive=True)
    mock_vv_module = types.ModuleType("iot_vin_binding_verify")
    mock_vv_module.Vehicle = _Vehicle
    calls = []

    def _fake_verify(**kw):
        calls.append(kw)
        return {"thing": kw["a"].thing_name, "passed": True, "exclusive": True, "rows": []}

    mock_vv_module.verify_vehicle = _fake_verify
    with patch.dict(sys.modules, {"iot_vin_binding_verify": mock_vv_module}):
        _run(iot, MagicMock(), mode_verify=True, things=[_THING_A, _THING_B])
    assert calls and all(c["sim_clients"] is True for c in calls)
